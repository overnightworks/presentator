// The AI switch: on, off, fail and the activation generation. It joins the
// hearing, the asking path and the answer's sound, and returns what the view
// shows.
import { useNav } from '@slidev/client'
import { onMounted, onUnmounted, ref, watch, type Ref } from 'vue'

import { useAccountLanguage } from '../controls-words'
import { publish } from '../room-notice'
import { sourceLanguage, type Language } from '../words'
import { useAnswerSound } from './answer-sound'
import { useAsking } from './asking'
import { faultLine, HEARING_NOT_READY, NO_HEARING, whoFaultLine } from './faults'
import { useHearing, type Transcript } from './hearing'
import { askWho, learnAccountLanguage } from './who'

// The host delivers this deck at `/deck/<slug>/`, so the base names its slug.
// Vite refuses a base with a raw `%`, so a folder `50%off` arrives as `50%25off`.
const DECK_SLUG = decodeURIComponent(
  import.meta.env.BASE_URL.split('/').findLast(Boolean) ?? '',
)

export function useSession() {
  const activation = useActivation(() => {
    asking.abort()
    hearing.release()
    sound.silence()
  })
  const { on, error, showFault, turnOff, fail } = activation

  const sound = useAnswerSound(showFault)
  const hearing = useHearing()
  const asking = useAsking({ deck: DECK_SLUG, nav: useNav(), sound, showFault })
  const room = useRoom(hearing.capturing, sound.playing)
  const transcript = useTranscript(asking.onFinal)

  function setOn(value: boolean) {
    if (value) void turnOn()
    else turnOff()
  }

  async function turnOn() {
    const isActive = activation.begin()
    transcript.clear()
    asking.reset()
    let hearingReady
    try {
      hearingReady = await room.readWhoAtSwitchOn()
    } catch (error_) {
      if (isActive()) showFault(whoFaultLine(error_))
      return
    }
    if (!isActive()) return
    if (!hearingReady) return fail(faultLine(HEARING_NOT_READY))
    await hearing.start({
      language: room.deckLanguage(),
      isActive,
      heard: transcript.onHeard,
      closed: turnOff,
      lost: () => fail(faultLine(NO_HEARING)),
    })
  }

  useSwitchedOffOnLeaving(turnOff, () => {
    sound.close()
    // Vue stops this component's watchers before onUnmounted runs.
    room.publishRoomFacts()
  })

  return {
    on,
    heard: transcript.heard,
    heardLanguage: transcript.heardLanguage,
    answer: asking.answer,
    answerLanguage: asking.answerLanguage,
    error,
    speaking: sound.speaking,
    capturing: hearing.capturing,
    setOn,
  }
}

// The switch and its fault line. Each switch on or off begins a new activation,
// so the late results of an older one say nothing.
function useActivation(stopWork: () => void) {
  const on = ref(false)
  const error = ref('')
  let activationGeneration = 0

  function showFault(line: string) {
    error.value = line
  }

  // Switches on and returns whether this activation still stands.
  function begin() {
    const generation = ++activationGeneration
    on.value = true
    error.value = ''
    return () => on.value && generation === activationGeneration
  }

  function end() {
    activationGeneration += 1
    stopWork()
  }

  function turnOff() {
    end()
    on.value = false
    error.value = ''
  }

  function fail(message: string) {
    end()
    on.value = true
    error.value = message
  }

  return { on, error, showFault, begin, turnOff, fail }
}

// The deck's language, which the server reports before the hearing opens. It
// drives the hearing request and the room facts; a question carries the
// language of its utterance, and the controls' words the account's.
function useRoom(capturing: Ref<boolean>, playing: Ref<boolean>) {
  let deckLanguage: Language = sourceLanguage

  function publishRoomFacts() {
    publish({ capturing: capturing.value, playing: playing.value, language: deckLanguage })
  }
  // Synchronous, so a window that turns off has said so when its handler returns.
  watch([capturing, playing], publishRoomFacts, { flush: 'sync' })

  // Takes the deck's and the account's language from `/who`, which a switch-off
  // meanwhile does not undo, and tells whether the hearing is ready.
  async function readWhoAtSwitchOn() {
    const report = await askWho(DECK_SLUG)
    deckLanguage = report.language
    await useAccountLanguage(report.interface_language)
    return report.speech?.hearing?.ready
  }

  return { publishRoomFacts, readWhoAtSwitchOn, deckLanguage: () => deckLanguage }
}

// The latest heard line, and each final one handed on to be asked.
function useTranscript(onFinal: ReturnType<typeof useAsking>['onFinal']) {
  const heard = ref('')
  // The language of the latest final transcript, the only kind that names one.
  const heardLanguage = ref('')

  function clear() {
    heard.value = ''
    heardLanguage.value = ''
  }

  function onHeard({ text, final, language, traceparent }: Transcript) {
    if (!text) return
    heard.value = text
    if (language) heardLanguage.value = language
    // A final transcript names its language.
    if (final) onFinal(text, language!, traceparent)
  }

  return { heard, heardLanguage, clear, onHeard }
}

function useSwitchedOffOnLeaving(turnOff: () => void, close: () => void) {
  onMounted(() => {
    window.addEventListener('pagehide', turnOff)
    void learnAccountLanguage(DECK_SLUG)
  })
  onUnmounted(() => {
    window.removeEventListener('pagehide', turnOff)
    turnOff()
    close()
  })
}
