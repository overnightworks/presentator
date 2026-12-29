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

export function useAnswerSound(showFault: (line: string) => void) {
  // `speaking` is true while a sound is in hand.
  const speaking = ref(false)
  // The sound in hand has started and is not held, which the room can observe.
  const playing = ref(false)
  let player: Player | null = null
  // The server sends the next sound only after this one's report, or after its stop.
  let inHand: Sound | null = null

  function observe() {
    speaking.value = inHand !== null
    playing.value = inHand !== null && inHand.started && !inHand.held
  }

  // Every sound the server does not stop is reported exactly once, which it waits for without a time limit.
  function reportPlayed({ id, report }: Pick<Handed, 'id' | 'report'>, end: Frames['SoundEnd']) {
    if (end !== 'ended') showFault(faultLine(NO_SPEECH))
    report({ kind: 'played', id, end })
  }

  function startPlayer() {
    try {
      return createPlayer()
    } catch {
      return null
    }
  }

  function take({ id, wav_b64 }: Frames['AudioFrame'], report: Report) {
    player ??= startPlayer()
    if (!player) return reportPlayed({ id, report }, 'failed')
    // A hold or a stop may have left the player held.
    player.resume()
    const bytes = Uint8Array.from(atob(wav_b64), (c) => c.codePointAt(0)!).buffer
    play({ id, bytes, report, player })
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
      inHand = null
      observe()
      // A sound the overlay stops leaves the hand first, so no stopped one ends here.
      reportPlayed(sound, kind === 'failed' || kind === 'refused' ? kind : 'ended')
    })
  }

  const inHandAs = (id: number) => (inHand?.id === id ? inHand : null)

  function hold(sound: Sound, seconds: number) {
    sound.held = true
    observe()
    sound.report({ kind: 'paused', id: sound.id, at_ms: Math.round(seconds * 1000) })
  }

  function pause({ id, stops_ms, plays_out_from_ms }: Frames['PauseFrame']) {
    const sound = inHandAs(id)
    if (!sound) return
    const playedMs = sound.playback.playedSeconds() * 1000
    // Nothing of it was heard: it is held before its first word.
    if (playedMs === 0) {
      sound.player.pause()
      return hold(sound, 0)
    }
    const placeMs = holdPlaceMs(playedMs, stops_ms, plays_out_from_ms)
    if (placeMs === null) return
    void sound.player.pauseAt(sound.playback, placeMs / 1000).then((outcome) => {
      // A sound that ended first is told by its `played`, and an overtaken hold by what overtook it.
      if (outcome.kind === 'held') hold(sound, outcome.playedSeconds)
    })
  }

  function resume({ id, from_start }: Frames['ResumeFrame']) {
    const sound = inHandAs(id)
    if (!sound) return
    if (from_start) {
      sound.player.stop()
      play(sound)
    } else {
      sound.held = false
      observe()
    }
    sound.player.resume()
  }

  // Cuts the sound in hand if the server names it, and tells whether it did.
  function stop({ id }: Frames['StopFrame']) {
    if (!inHandAs(id)) return false
    silence()
    return true
  }

  // Cuts and forgets the sound in hand; nothing of it is reported.
  function silence() {
    inHand = null
    player?.stop()
    observe()
  }

  function close() {
    player?.close()
    player = null
  }

  return { speaking, playing, take, pause, resume, stop, silence, close }
}
