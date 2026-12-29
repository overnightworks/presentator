// Which catalog word a failure shows. The overlay shows only the catalog's
// words, never a message the server sent.
import { currentWords } from '../controls-words'
import type { Words } from '../words/de'
import type { components } from './talk-frames'
import { WhoRefused } from './who'

// A session that ends turns the AI off without a word, so it has none here.
type WordedReason = Exclude<components['schemas']['AnswerStopReason'], 'session-ended'>
type PlainWord = { [Key in keyof Words]: Words[Key] extends string ? Key : never }[keyof Words]

export const NO_ANSWER = 'controls.noAnswer'
export const HEARING_NOT_READY = 'controls.hearingNotReady'
export const NO_HEARING = 'controls.noHearing'
export const NO_SPEECH = 'controls.noSpeech'
const NOT_ENABLED = 'controls.notEnabled'
const VOICE_OFFLINE = 'controls.voiceOffline'
const SIGN_IN_AGAIN = 'controls.signInAgain'
const BUSY_SOON = 'controls.busySoon'
const BUDGET_USED_UP = 'controls.budgetUsedUp'
const UNREACHABLE = 'controls.unreachable'

export function faultLine(key: PlainWord): string {
  return currentWords()[key]
}

export function whoFaultLine(fault: unknown): string {
  return faultLine(fault instanceof WhoRefused && fault.status === 503 ? VOICE_OFFLINE : UNREACHABLE)
}

function busyLine(waitSeconds: number | undefined): string {
  const named = waitSeconds !== undefined && waitSeconds > 0
  return named ? currentWords()['controls.busyIn']({ seconds: String(waitSeconds) }) : faultLine(BUSY_SOON)
}

export function errorFrameLine(reason: WordedReason | undefined, retryAfterSeconds: number | undefined): string {
  switch (reason) {
    case 'not-enabled':
      return faultLine(NOT_ENABLED)
    case 'sign-in-again':
      return faultLine(SIGN_IN_AGAIN)
    case 'busy':
      return busyLine(retryAfterSeconds)
    case 'budget-spent':
      return faultLine(BUDGET_USED_UP)
    default:
      return faultLine(NO_ANSWER)
  }
}
