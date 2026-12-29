// The AI switch: on, off, fail and the activation generation. It joins the
// hearing, the asking path and the answer's sound, and returns what the view
// shows.
import { useNav } from '@slidev/client'
import { onMounted, onUnmounted, ref, watch } from 'vue'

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
  const on = ref(false)
  const heard = ref('')
  // The language of the latest final transcript, the only kind that names one.
  const heardLanguage = ref('')
  const error = ref('')
  const showFault = (line: string) => { error.value = line }

  const sound = useAnswerSound(showFault)
  const hearing = useHearing()
  const asking = useAsking({ deck: DECK_SLUG, nav: useNav(), sound, showFault })

  // The deck's language, which the server reports before the hearing opens. It
  // drives the hearing request and the room facts; a question carries the
  // language of its utterance, and the controls' words the account's.
  let deckLanguage: Language = sourceLanguage
  let activationGeneration = 0

  function publishRoomFacts() {
    publish({
      capturing: hearing.capturing.value,
      playing: sound.playing.value,
      language: deckLanguage,
    })
  }
  // Synchronous, so a window that turns off has said so when its handler returns.
  watch([hearing.capturing, sound.playing], publishRoomFacts, { flush: 'sync' })

  function stillActive(generation: number) {
    return on.value && generation === activationGeneration
  }

  function setOn(value: boolean) {
    if (value) void turnOn()
    else turnOff()
  }

  async function turnOn() {
    const generation = ++activationGeneration
    on.value = true
    error.value = ''
    heard.value = ''
    heardLanguage.value = ''
    asking.reset()
    let hearingReady
    let fault = null
    try {
      hearingReady = await readWhoAtSwitchOn()
    } catch (error_) {
      fault = error_
    }
    if (!stillActive(generation)) return
    if (fault) {
      error.value = whoFaultLine(fault)
      return
    }
    if (hearingReady) {
      await hearing.start({
        language: deckLanguage,
        isActive: () => stillActive(generation),
        heard: onHeard,
        closed: turnOff,
        lost: () => fail(faultLine(NO_HEARING)),
      })
      return
    }
    fail(faultLine(HEARING_NOT_READY))
  }

  // Takes the deck's and the account's language from `/who`, which a switch-off
  // meanwhile does not undo, and tells whether the hearing is ready.
  async function readWhoAtSwitchOn() {
    const report = await askWho(DECK_SLUG)
    deckLanguage = report.language
    await useAccountLanguage(report.interface_language)
    return report.speech?.hearing?.ready
  }

  function turnOff() {
    stopWork()
    on.value = false
    error.value = ''
  }

  function fail(message: string) {
    stopWork()
    on.value = true
    error.value = message
  }

  function stopWork() {
    activationGeneration += 1
    asking.abort()
    hearing.release()
    sound.silence()
  }

  function onHeard({ text, final, language, traceparent }: Transcript) {
    if (!text) return
    heard.value = text
    if (language) heardLanguage.value = language
    // A final transcript names its language.
    if (final) asking.onFinal(text, language!, traceparent)
  }

  onMounted(() => {
    window.addEventListener('pagehide', turnOff)
    void learnAccountLanguage(DECK_SLUG)
  })
  onUnmounted(() => {
    window.removeEventListener('pagehide', turnOff)
    turnOff()
    sound.close()
    // Vue stops this component's watchers before onUnmounted runs.
    publishRoomFacts()
  })

  return {
    on,
    heard,
    heardLanguage,
    answer: asking.answer,
    answerLanguage: asking.answerLanguage,
    error,
    speaking: sound.speaking,
    capturing: hearing.capturing,
    setOn,
  }
}
