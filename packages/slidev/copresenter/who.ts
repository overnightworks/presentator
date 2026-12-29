// The server's `/who` answer: which language the deck and the account speak,
// and whether the hearing is ready.
import { useAccountLanguage } from '../controls-words'
import type { Language } from '../words'

export const COPRESENTER = '/copresenter'

export type WhoReport = {
  language: Language
  interface_language: Language
  speech?: { hearing?: { ready?: boolean } }
}

export class WhoRefused extends Error {
  readonly status: number

  constructor(status: number) {
    super('co-presenter unavailable')
    this.status = status
  }
}

export async function askWho(deck: string): Promise<WhoReport> {
  const response = await fetch(`${COPRESENTER}/who?deck=${encodeURIComponent(deck)}`)
  if (!response.ok) throw new WhoRefused(response.status)
  return await response.json() as WhoReport
}

// The controls' language is the account's, which only `/who` knows, so it is
// asked once at start. Turning the AI on asks again and shows why it fails.
export async function learnAccountLanguage(deck: string): Promise<void> {
  try {
    await useAccountLanguage((await askWho(deck)).interface_language)
  } catch {
    // The switch still works; turning it on asks `/who` again and shows the fault.
  }
}
