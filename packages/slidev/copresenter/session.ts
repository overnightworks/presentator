// The AI switch: on, off, fail and the activation generation. It joins the
// talk, the answer's sound and the deck's slide, and returns what the view
// shows.
import { useNav } from '@slidev/client'
import { onMounted, onUnmounted, ref, watch, type Ref } from 'vue'

import { useAccountLanguage } from '../controls-words'
import { publish } from '../room-notice'
import { sourceLanguage, type Language } from '../words'
import { useAnswerSound, type Report } from './answer-sound'
import { errorFrameLine, faultLine, HEARING_NOT_READY, NO_HEARING, whoFaultLine } from './faults'
import { useHearing } from './hearing'
import type { components } from './talk-frames'
import { askWho, learnAccountLanguage } from './who'

// The host delivers this deck at `/deck/<slug>/`, so the base names its slug.
// Vite refuses a base with a raw `%`, so a folder `50%off` arrives as `50%25off`.
const DECK_SLUG = decodeURIComponent(
  import.meta.env.BASE_URL.split('/').findLast(Boolean) ?? '',
)

type Frames = components['schemas']

export function useSession() {
  const activation = useActivation(() => {
    hearing.release()
    sound.silence()
  })
  const { on, error, showFault, turnOff, fail } = activation

  const sound = useAnswerSound(showFault)
  const hearing = useHearing()
  const room = useRoom(hearing.capturing, sound.playing)
  const transcript = useTranscript()
  const slide = useShownSlide(useNav(), hearing.send)
  const received = frameHandler(activation, sound, transcript, slide.show)

  function toggle() {
    if (on.value) turnOff()
    else void turnOn()
  }

  async function turnOn() {
    const isActive = activation.begin()
    transcript.clear()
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
      deck: DECK_SLUG,
      language: room.deckLanguage(),
      isActive,
      streaming: slide.report,
      received,
      restarting: sound.silence,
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
    answer: transcript.answer,
    answerLanguage: transcript.answerLanguage,
    error,
    speaking: sound.speaking,
    capturing: hearing.capturing,
    toggle,
  }
}

// The switch and its fault line. Each switch on or off begins a new activation,
// so the late results of an older one say nothing.
function useActivation(stopWork: () => void) {
  const on = ref(false)
  const error = ref('')
  let activationGeneration = 0

  // The first fault since the last finished line stays: what follows it, a
  // reasonless error or a close, says less.
  function showFault(line: string) {
    error.value ||= line
  }

  function clearFault() {
    error.value = ''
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
    showFault(message)
  }

  return { on, error, showFault, clearFault, begin, turnOff, fail }
}

// The deck's language, which the server reports before the hearing opens. It
// drives the talk's hearing and the room facts; the panel's lines carry the
// language of what was heard, and the controls' words the account's.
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

// What the panel writes: the latest heard line and the answer's sentences.
function useTranscript() {
  const heard = ref('')
  // The language of the latest finished line, the only kind that names one.
  const heardLanguage = ref('')
  const answer = ref('')
  // No sound names its language, so an answer takes the one heard when it began.
  const answerLanguage = ref('')
  // The answer's sound was cut, so the next sentence begins another answer.
  let cut = false

  function clear() {
    heard.value = ''
    heardLanguage.value = ''
    answer.value = ''
  }

  function hear(text: string, language: string | null) {
    heard.value = text
    if (language) heardLanguage.value = language
  }

  function say(sentence: string) {
    const before = cut ? '' : answer.value
    cut = false
    if (!before) answerLanguage.value = heardLanguage.value
    answer.value = before ? `${before} ${sentence}` : sentence
  }

  return {
    heard,
    heardLanguage,
    answer,
    answerLanguage,
    clear,
    hear,
    say,
    clearAnswer: () => { answer.value = '' },
    cutAnswer: () => { cut = true },
  }
}

// What each frame of the talk does. A kind this overlay does not know does nothing.
function frameHandler(
  { turnOff, showFault, clearFault }: ReturnType<typeof useActivation>,
  sound: ReturnType<typeof useAnswerSound>,
  transcript: ReturnType<typeof useTranscript>,
  showSlide: (number: number) => Promise<void>,
) {
  function onHeard({ text, final, language }: Frames['HeardFrame']) {
    if (!text) return
    transcript.hear(text, language)
    if (!final) return
    clearFault()
    // A line over an answer, such as "Mhm.", leaves its text.
    if (!sound.speaking.value) transcript.clearAnswer()
  }

  return (frame: Frames['DownFrame'], report: Report) => {
    switch (frame.kind) {
      case 'heard':
        return onHeard(frame)
      case 'audio':
        transcript.say(frame.text)
        return sound.take(frame, report)
      case 'pause':
        return sound.pause(frame)
      case 'resume':
        return sound.resume(frame)
      case 'stop':
        if (sound.stop(frame)) transcript.cutAnswer()
        return
      case 'slide':
        return void showSlide(frame.number)
      case 'error':
        return frame.reason === 'session-ended'
          ? turnOff()
          : showFault(errorFrameLine(frame.reason, frame.retry_after_s))
    }
  }
}

// The slide the deck shows: moved as the model asks, and told to the server.
function useShownSlide(
  { go, total, currentSlideNo }: ReturnType<typeof useNav>,
  send: (frame: Frames['ShownFrame']) => void,
) {
  const report = () => send({ kind: 'shown', slide: currentSlideNo.value })
  watch(currentSlideNo, report)

  async function show(number: number) {
    const before = currentSlideNo.value
    try {
      // Slidev's `go` does not check the range.
      if (number >= 1 && number <= total.value) await go(number)
    } finally {
      // A move reports itself through the watch; without one the server still
      // has to hear which slide is shown.
      if (currentSlideNo.value === before) report()
    }
  }

  return { report, show }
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
