// The asking path: each final transcript is asked on `/ask`, and the answer
// stream is shown, spoken and followed.
import type { useNav } from '@slidev/client'
import { ref } from 'vue'

import type { useAnswerSound } from './answer-sound'
import { errorEventLine, faultLine, NO_ANSWER, refusalLine } from './faults'
import type { components } from './talk-frames'
import { COPRESENTER } from './who'

type ErrorFrame = components['schemas']['ErrorFrame']
type EventData =
  Pick<ErrorFrame, 'reason' | 'retry_after_s'>
  & { text?: string, wav_b64?: string, number?: number }

export type Asking = {
  deck: string
  nav: ReturnType<typeof useNav>
  sound: ReturnType<typeof useAnswerSound>
  showFault: (line: string) => void
}

export function useAsking({ deck, nav, sound, showFault }: Asking) {
  // The language the question was asked in. The answer stream names no language
  // of its own, so the answer line takes the asked-in one.
  const answerLanguage = ref('')
  const stream = useAnswerStream({ nav, sound, showFault })
  let askAbort: AbortController | null = null

  function reset() {
    answerLanguage.value = ''
    stream.clear()
  }

  function abort() {
    askAbort?.abort()
    askAbort = null
  }

  function onFinal(text: string, askedLanguage: string, heardTraceparent: string | undefined) {
    if (isEcho(text, stream.spoken())) return
    void ask(text, askedLanguage, heardTraceparent)
  }

  async function ask(text: string, askedLanguage: string, heardTraceparent: string | undefined) {
    sound.silence()
    askAbort?.abort()
    const controller = new AbortController()
    askAbort = controller
    answerLanguage.value = askedLanguage
    showFault('')
    stream.clear()
    try {
      const response = await fetch(`${COPRESENTER}/ask`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          traceparent: turnTraceparent(heardTraceparent),
        },
        body: JSON.stringify({
          said: text,
          slide: nav.currentSlideNo.value,
          language: askedLanguage,
          deck,
        }),
        signal: controller.signal,
      })
      if (!response.ok) {
        showFault(await refusalLine(response))
        return
      }
      await readSse(response.body!, controller.signal, stream.apply)
    } catch (error_) {
      if ((error_ as Error).name === 'AbortError') return
      showFault(faultLine(NO_ANSWER))
    }
  }

  return { answer: stream.answer, answerLanguage, reset, abort, onFinal }
}

// What one answer stream says: its events are shown, spoken and followed.
function useAnswerStream({ nav: { go, total }, sound, showFault }: Omit<Asking, 'deck'>) {
  const answer = ref('')
  let spokenText = ''
  let unvoicedSentence = ''

  function clear() {
    answer.value = ''
    spokenText = ''
    unvoicedSentence = ''
  }

  // Applies one event and returns its kind.
  function apply(block: string) {
    const [, kind, dataLine] = SSE_EVENT.exec(block)!
    const data = JSON.parse(dataLine!) as EventData
    if (kind === 'text' && data.text) answer.value += data.text
    if (kind === 'sentence' && data.text) unvoicedSentence = data.text
    if (kind === 'audio' && data.wav_b64) {
      spokenText = `${spokenText} ${unvoicedSentence}`.trim()
      unvoicedSentence = ''
      sound.enqueueWav(data.wav_b64)
    }
    if (kind === 'done' && data.text) answer.value = data.text
    if (kind === 'error') applyErrorEvent(data)
    if (kind === 'slide' && isShownSlide(data.number)) void go(data.number)
    return kind!
  }

  // A session that ends (sign-out, expiry, a lost account) stops the answer's
  // playing and queued sound, and shows no word.
  function applyErrorEvent(data: EventData) {
    if (data?.reason === 'session-ended') sound.silence()
    showFault(errorEventLine(data))
  }

  // Slidev's `go` does not check the range, so an unknown slide stays unshown.
  function isShownSlide(number: number | undefined): number is number {
    return Number.isInteger(number) && number! >= 1 && number! <= total.value
  }

  return { answer, spoken: () => spokenText, clear, apply }
}

async function readSse(
  body: ReadableStream<Uint8Array>,
  signal: AbortSignal,
  apply: (block: string) => string,
) {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let ended = false
  while (!signal.aborted) {
    const { done, value } = await reader.read()
    if (done) {
      if (!ended) throw new Error('the answer stream closed before its final event')
      return
    }
    buffer += decoder.decode(value, { stream: true })
    const parts = buffer.split('\n\n')
    buffer = parts.pop() || ''
    for (const block of parts) ended = FINAL_EVENTS.has(apply(block)) || ended
  }
}

// An answer ends with a done or an error event; a stream that closes before
// either one is cut off, and the answer shows "No answer".
const FINAL_EVENTS = new Set(['done', 'error'])

// The server writes each event as one `event:` line and one `data:` line of
// JSON; a block it did not write throws, and the answer shows "No answer".
const SSE_EVENT = /^event: (\S+)\ndata: (.*)$/

function isEcho(text: string, spoken: string) {
  if (!spoken) return false
  const words = (value: string) => new Set(value.toLowerCase().split(/\s+/).filter((w) => w.length > 2))
  const a = words(text)
  const b = words(spoken)
  let overlap = 0
  for (const word of a) if (b.has(word)) overlap += 1
  // A text of short words only divides 0 by 0, and NaN is no echo.
  return overlap / a.size >= 0.5
}

// W3C Trace Context, read as logline's propagator reads it: version ff is
// invalid, version 00 has exactly four fields, a higher version is read by its
// first four, and an all-zero trace or parent id is invalid.
const TRACEPARENT = /^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(-.*)?$/
const ALL_ZERO = /^0+$/

function heardTrace(heardTraceparent: string | undefined) {
  const [, version, traceId, parentId, flags, rest] = TRACEPARENT.exec(heardTraceparent ?? '') ?? []
  if (!version || version === 'ff' || (version === '00' && rest !== undefined)) return null
  if (ALL_ZERO.test(traceId!) || ALL_ZERO.test(parentId!)) return null
  return { traceId, flags }
}

// One W3C trace per turn, so the turn's hearing, ask and answer lines share a
// trace_id: the heard turn's trace and flags when the hearing sent a valid one,
// else a new trace with flags 00. The value lives only in its ask, so a failed
// turn leaves none behind.
function turnTraceparent(heardTraceparent: string | undefined) {
  const { traceId, flags } = heardTrace(heardTraceparent) ?? { traceId: randomHex(16), flags: '00' }
  return `00-${traceId}-${randomHex(8)}-${flags}`
}

function randomHex(byteCount: number) {
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(byteCount))
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
}
