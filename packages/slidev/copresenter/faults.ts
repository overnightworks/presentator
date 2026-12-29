// Which catalog word a failure shows. The overlay shows only the catalog's
// words, never a message the server sent.
import { currentWords } from '../controls-words'
import type { Words } from '../words/de'
import type { components } from './talk-frames'
import { WhoRefused } from './who'

type ErrorFrame = components['schemas']['ErrorFrame']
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
// The server's `detail` values are compared as data, never shown.
const SIGN_IN_AGAIN_DETAILS = new Set(['Sign in again', 'Not authenticated'])

export function faultLine(key: PlainWord): string {
  return currentWords()[key]
}

export function whoFaultLine(fault: unknown): string {
  return faultLine(fault instanceof WhoRefused && fault.status === 503 ? VOICE_OFFLINE : UNREACHABLE)
}

export async function refusalLine(response: Response): Promise<string> {
  if (response.status !== 401) return faultLine(NO_ANSWER)
  try {
    const body = await response.json()
    return faultLine(SIGN_IN_AGAIN_DETAILS.has(body?.detail) ? SIGN_IN_AGAIN : NO_ANSWER)
  } catch {
    return faultLine(NO_ANSWER)
  }
}

function busyLine(waitSeconds: number | undefined): string {
  const named = typeof waitSeconds === 'number' && Number.isFinite(waitSeconds) && waitSeconds > 0
  return named ? currentWords()['controls.busyIn']({ seconds: String(Math.ceil(waitSeconds)) }) : faultLine(BUSY_SOON)
}

export function errorEventLine(data: Pick<ErrorFrame, 'reason' | 'retry_after_s'> | null): string {
  switch (data?.reason) {
    case 'not-enabled':
      return faultLine(NOT_ENABLED)
    case 'busy':
      return busyLine(data.retry_after_s)
    case 'budget-spent':
      return faultLine(BUDGET_USED_UP)
    case 'session-ended':
      return ''
    default:
      return faultLine(NO_ANSWER)
  }
}
