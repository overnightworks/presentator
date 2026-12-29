// The one player of the answer's sound: what is handed over, what plays,
// silence and close.
import { createPlayer, type Playback, type Player } from 'overnightworks-speech-browser'
import { ref } from 'vue'

import { faultLine, NO_SPEECH } from './faults'

export function useAnswerSound(showFault: (line: string) => void) {
  // `speaking` is true while a sound handed to the player has not ended.
  const speaking = ref(false)
  // An answer's audio is playing, which the room can observe.
  const playing = ref(false)
  let player: Player | null = null
  // The sounds handed to the player that have not ended.
  const handedOver = new Set<Playback>()
  // The sound the player is playing now; `playing` follows it, so a queued sound that ends first leaves it on.
  let playingSound: Playback | null = null

  function enqueueWav(b64: string) {
    player ??= startPlayer()
    if (!player) return
    const bytes = Uint8Array.from(atob(b64), (c) => c.codePointAt(0)!)
    const playback = player.play(bytes.buffer)
    handedOver.add(playback)
    speaking.value = true
    void playback.started.then((start) => {
      if (start.kind === 'playing' && handedOver.has(playback)) {
        playingSound = playback
        playing.value = true
      }
    })
    void playback.ended.then((end) => {
      if (!handedOver.delete(playback)) return
      if (playingSound === playback) {
        playingSound = null
        playing.value = false
      }
      speaking.value = handedOver.size > 0
      if (end.kind === 'failed' || end.kind === 'refused') showFault(faultLine(NO_SPEECH))
    })
  }

  function startPlayer() {
    try {
      return createPlayer()
    } catch {
      showFault(faultLine(NO_SPEECH))
      return null
    }
  }

  function silence() {
    handedOver.clear()
    playingSound = null
    player?.stop()
    speaking.value = false
    playing.value = false
  }

  function close() {
    player?.close()
    player = null
  }

  return { speaking, playing, enqueueWav, silence, close }
}
