// The one player of the answer's sound and the one sound in hand: played, held,
// gone on with, stopped, and reported up the socket that brought it.
import { createPlayer, type Playback, type Player } from 'overnightworks-speech-browser'
import { ref } from 'vue'

import { faultLine, NO_SPEECH } from './faults'
import { holdPlaceMs } from './hold-place'
import type { components } from './talk-frames'

type Frames = components['schemas']
export type Report = (frame: Frames['UpFrame']) => void

type Handed = { id: number, bytes: ArrayBuffer, report: Report, player: Player }
type Sound = Handed & { playback: Playback, started: boolean, held: boolean }

function startPlayer() {
  try {
    return createPlayer()
  } catch {
    return null
  }
}

// Holds the sound where the pause says, and reports the place once it is held.
function pauseAsAsked(
  sound: Sound,
  { stops_ms, plays_out_from_ms }: Frames['PauseFrame'],
  hold: (seconds: number) => void,
) {
  const playedMs = sound.playback.playedSeconds() * 1000
  // Nothing of it was heard: it is held before its first word.
  if (playedMs === 0) {
    sound.player.pause()
    return hold(0)
  }
  const placeMs = holdPlaceMs(playedMs, stops_ms, plays_out_from_ms)
  if (placeMs === null) return
  void sound.player.pauseAt(sound.playback, placeMs / 1000).then((outcome) => {
    // A sound that ended first is told by its `played`, and an overtaken hold by what overtook it.
    if (outcome.kind === 'held') hold(outcome.playedSeconds)
  })
}

// The one sound in hand: played from its start, held, gone on with, and
// reported when it ends by itself.
function useSoundInHand(reportPlayed: (sound: Sound, end: Frames['SoundEnd']) => void) {
  // `speaking` is true while a sound is in hand.
  const speaking = ref(false)
  // The sound in hand has started and is not held, which the room can observe.
  const playing = ref(false)
  // The server sends the next sound only after this one's report, or after its stop.
  let inHand: Sound | null = null

  function observe() {
    speaking.value = inHand !== null
    playing.value = inHand !== null && inHand.started && !inHand.held
  }

  // Takes the sound in hand and plays it from its start.
  function play({ id, bytes, report, player }: Handed) {
    const playback = player.play(bytes)
    const sound: Sound = { id, bytes, report, player, playback, started: false, held: false }
    inHand = sound
    observe()
    void playback.started.then(({ kind }) => {
      if (kind !== 'playing' || inHand !== sound) return
      sound.started = true
      observe()
    })
    void playback.ended.then(({ kind }) => {
      if (inHand !== sound) return
      forget()
      // A sound the overlay stops leaves the hand first, so no stopped one ends here.
      reportPlayed(sound, kind === 'failed' || kind === 'refused' ? kind : 'ended')
    })
  }

  function hold(sound: Sound, seconds: number) {
    sound.held = true
    observe()
    sound.report({ kind: 'paused', id: sound.id, at_ms: Math.round(seconds * 1000) })
  }

  function goOn(sound: Sound) {
    sound.held = false
    observe()
  }

  function forget() {
    inHand = null
    observe()
  }

  const inHandAs = (id: number) => (inHand?.id === id ? inHand : null)

  return { speaking, playing, play, hold, goOn, forget, inHandAs }
}

export function useAnswerSound(showFault: (line: string) => void) {
  const hand = useSoundInHand(reportPlayed)
  let player: Player | null = null

  // Every sound the server does not stop is reported exactly once, which it waits for without a time limit.
  function reportPlayed({ id, report }: Pick<Handed, 'id' | 'report'>, end: Frames['SoundEnd']) {
    if (end !== 'ended') showFault(faultLine(NO_SPEECH))
    report({ kind: 'played', id, end })
  }

  function take({ id, wav_b64 }: Frames['AudioFrame'], report: Report) {
    player ??= startPlayer()
    if (!player) return reportPlayed({ id, report }, 'failed')
    // A hold or a stop may have left the player held.
    player.resume()
    const bytes = Uint8Array.from(atob(wav_b64), (c) => c.codePointAt(0)!).buffer
    hand.play({ id, bytes, report, player })
  }

  function pause(frame: Frames['PauseFrame']) {
    const sound = hand.inHandAs(frame.id)
    if (sound) pauseAsAsked(sound, frame, (seconds) => hand.hold(sound, seconds))
  }

  function resume({ id, from_start }: Frames['ResumeFrame']) {
    const sound = hand.inHandAs(id)
    if (!sound) return
    if (from_start) {
      sound.player.stop()
      hand.play(sound)
    } else {
      hand.goOn(sound)
    }
    sound.player.resume()
  }

  // Cuts the sound in hand if the server names it, and tells whether it did.
  function stop({ id }: Frames['StopFrame']) {
    if (!hand.inHandAs(id)) return false
    silence()
    return true
  }

  // Cuts and forgets the sound in hand; nothing of it is reported.
  function silence() {
    player?.stop()
    hand.forget()
  }

  function close() {
    player?.close()
    player = null
  }

  return { speaking: hand.speaking, playing: hand.playing, take, pause, resume, stop, silence, close }
}
