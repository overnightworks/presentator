import { rm } from 'node:fs/promises'

import { HopClose } from 'overnightworks-speech-browser'
import type { BrowserContext, Page } from 'playwright-chromium'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { words as wordsDe } from '../words/de'
import { words as wordsEn } from '../words/en'
import type { Fakes } from './media-fakes'
import {
  advanceClock,
  audioFrame,
  buildAddonDeck,
  closeBrowser,
  createOverlayDeckServer,
  endHearings,
  endPlayback,
  errorFrame,
  freezePage,
  openClockedRoomBrowser,
  openPageIn,
  overlayFlag,
  openRoomBrowser,
  registerOverlayHarness,
  saveEvidence,
  sendDown,
  sendHeard,
  sentUp,
  setFakes,
  state,
  wordsOf,
} from './presenter-overlay-harness'

registerOverlayHarness()
vi.setConfig({ testTimeout: 90_000 })

// The sentences and the pill words, as the overlay's catalogs hold them.
const BANNER = { de: wordsDe['roomNotice.band'], en: wordsEn['roomNotice.band'] }
// Providers the notice must never name; it points to the privacy notice instead.
const PROVIDER_NAMES = /openai|anthropic|claude|gemini|google|mistral|azure|microsoft|amazon|bedrock|cohere|llama/i
const PILL = {
  de: { listening: wordsDe['roomNotice.listening'], answering: wordsDe['roomNotice.answering'] },
  en: { listening: wordsEn['roomNotice.listening'], answering: wordsEn['roomNotice.answering'] },
}

type Notice = { phase: string, text: string } | null
type TimelineEntry = { at: number, phase: string | null }
type Probed = Window & { __fakes: Fakes, __timeline: TimelineEntry[], __roomMessages: { phase: string, at: number }[] }

const scenarioDefaults = {
  whoLanguage: state.whoLanguage,
  hearingMode: state.hearingMode,
  heardOnConnect: state.heardOnConnect,
  heardLanguage: state.heardLanguage,
}
afterEach(() => { Object.assign(state, scenarioDefaults) })

const callFake = (page: Page, name: 'releaseMicrophone') =>
  page.evaluate((fake) => (window as unknown as Probed).__fakes[fake](), name)

const readNotice = (page: Page): Promise<Notice> => page.evaluate(() => {
  const element = document.querySelector('[data-room-notice]')
  return element ? { phase: element.getAttribute('data-room-notice')!, text: element.textContent! } : null
})

// Records every change of the notice in the DOM, so a notice that shows for
// one frame is seen where a 50 ms poll would miss it.
async function recordNotice(page: Page) {
  await page.evaluate(() => {
    const timeline: TimelineEntry[] = []
    const note = () => {
      const phase = document.querySelector('[data-room-notice]')?.getAttribute('data-room-notice') ?? null
      if (timeline.at(-1)?.phase !== phase) timeline.push({ at: Date.now(), phase })
    }
    note()
    new MutationObserver(note).observe(document.documentElement, { childList: true, subtree: true, attributes: true })
    ;(window as unknown as Probed).__timeline = timeline
  })
}
const timelineOf = (page: Page) => page.evaluate(() => (window as unknown as Probed).__timeline)
const markTimeline = async (page: Page) => (await timelineOf(page)).length
async function phasesSince(page: Page, mark: number) {
  return (await timelineOf(page)).slice(mark).map((entry) => entry.phase).filter((phase) => phase !== null)
}

const switchOf = (presenter: Page) => presenter.getByRole('switch', { name: wordsEn['controls.switch'] })
// Slidev loads each view lazily, after the page has opened. A window has armed
// its notice timers once it shows its slide, and only then may the clock move.
const slideMounted = (page: Page) => page.locator('.slidev-slide-container').first().waitFor({ state: 'visible' })

type Room = { context: BrowserContext, presenter: Page, projector: Page }

// Keeps what a window receives from the other windows of the room.
async function recordRoomMessages(page: Page) {
  await page.addInitScript(() => {
    const log: { phase: string, at: number }[] = []
    ;(window as unknown as Probed).__roomMessages = log
    const RealChannel = window.BroadcastChannel
    window.BroadcastChannel = class extends RealChannel {
      constructor(name: string) {
        super(name)
        this.addEventListener('message', (event: MessageEvent<{ phase?: string }>) => {
          if (event.data?.phase) log.push({ phase: event.data.phase, at: Date.now() })
        })
      }
    }
  })
}
const roomMessagesOf = (page: Page) => page.evaluate(() => (window as unknown as Probed).__roomMessages)

type RoomOptions = {
  colorScheme?: 'light' | 'dark'
  presenterWidth?: number
  // False for a case that halts a window, which the page's clock cannot pass.
  clocked?: boolean
  prepareProjector?: (page: Page) => Promise<void>
}

async function inRoom(run: (room: Room) => Promise<void>, { colorScheme = 'light', presenterWidth = 1024, clocked = true, prepareProjector }: RoomOptions = {}) {
  const { browser, context } = await (clocked ? openClockedRoomBrowser : openRoomBrowser)(colorScheme)
  try {
    const presenter = await openPageIn(context, `${state.origin}/presenter/1`, presenterWidth)
    const projector = await openPageIn(context, `${state.origin}/1`, 1024, prepareProjector)
    await recordNotice(presenter)
    await recordNotice(projector)
    await switchOf(presenter).waitFor({ state: 'visible' })
    await slideMounted(projector)
    await run({ context, presenter, projector })
  } finally {
    await closeBrowser(browser)
  }
}

async function recordedProjector(context: BrowserContext) {
  const projector = await openPageIn(context, `${state.origin}/1`, 1024)
  await recordNotice(projector)
  return projector
}

async function switchOn(presenter: Page) {
  const ai = switchOf(presenter)
  await ai.waitFor({ state: 'visible', timeout: 2_000 })
  await ai.click({ timeout: 2_000 })
}
// A finished line and the first sentence of its answer, as the sound `id`.
function answer(line: string, id = 1) {
  sendHeard(line)
  sendDown(audioFrame(id))
}
const waitForCapture = (presenter: Page) =>
  expect.poll(() => overlayFlag(presenter, 'capturing'), { timeout: 5_000 }).toBe(true)
// The overlay asks for the microphone only after its account answer has arrived.
const waitForMicrophoneRequest = (presenter: Page) =>
  expect.poll(() => presenter.evaluate(
    () => (window as unknown as { __microphonesRequested: number }).__microphonesRequested,
  ), { timeout: 5_000 }).toBeGreaterThanOrEqual(1)
// The band lasts ten seconds on a window, then the pill takes over.
const BAND_SECONDS = 10
const advancePastBand = (context: BrowserContext) => advanceClock(context, (BAND_SECONDS + 1) * 1000)
const clockOf = (page: Page) => page.evaluate(() => Date.now())
const showsPhase = (page: Page, phase: string, text: string, timeout = 15_000) =>
  expect.poll(() => readNotice(page), { timeout, interval: 50 }).toEqual({ phase, text })
const showsBand = (page: Page, language: 'de' | 'en' = 'de', timeout = 5_000) =>
  showsPhase(page, 'band', BANNER[language], timeout)
const isEmpty = (page: Page, timeout: number) =>
  expect.poll(() => readNotice(page), { timeout, interval: 50 }).toBeNull()
// Sees the band first, so the clock runs past a band that has begun.
async function passBand(projector: Page) {
  await showsBand(projector)
  await advancePastBand(projector.context())
}

// What a window showed from its first notice on, a gap shown as null.
async function shownSinceFirstNotice(page: Page, from = 0) {
  const entries = (await timelineOf(page)).slice(from)
  return entries.slice(entries.findIndex((entry) => entry.phase !== null)).map((entry) => entry.phase)
}
const bandStartedAt = async (page: Page) => (await timelineOf(page)).find((entry) => entry.phase === 'band')!.at
const phaseStartedAt = async (page: Page, phase: string) => (await timelineOf(page)).find((entry) => entry.phase === phase)!.at

async function expectNothingFor(pages: Page[], milliseconds: number) {
  await advanceClock(pages[0]!.context(), milliseconds)
  for (const page of pages) expect(await phasesSince(page, 0)).toEqual([])
}

async function clearanceOf(pages: Page[], label: string) {
  const started = Date.now()
  for (const page of pages) await isEmpty(page, 2_500)
  const elapsed = Date.now() - started
  console.info(`${label}: both windows empty after ${elapsed} ms`)
  return elapsed
}

describe('the room notice', () => {
  it.each(['de', 'en'] as const)(
    'CP-9: the band for ten seconds, then the listening pill, then the answering pill in %s',
    async (language) => {
      state.whoLanguage = language
      state.heardOnConnect = false
      await inRoom(async ({ context, presenter, projector }) => {
        await switchOn(presenter)
        await waitForCapture(presenter)
        await showsBand(projector, language)
        await showsPhase(presenter, 'listening', PILL[language].listening)
        await saveEvidence(projector, `room-band-${language}-1024.png`)
        await saveEvidence(presenter, `room-presenter-listening-${language}.png`)
        await advancePastBand(context)
        await showsPhase(projector, 'listening', PILL[language].listening)
        const lasted = (await phaseStartedAt(projector, 'listening')) - (await bandStartedAt(projector))
        console.info(`band on the projector lasted ${lasted} ms in ${language}`)
        expect(lasted).toBeGreaterThanOrEqual(BAND_SECONDS * 1000 - 200)
        expect(lasted).toBeLessThanOrEqual(BAND_SECONDS * 1000 + 1_500)
        expect(await shownSinceFirstNotice(projector)).toEqual(['band', 'listening'])
        expect(await shownSinceFirstNotice(presenter)).toEqual(['listening'])
        await saveEvidence(projector, `room-listening-${language}-1024.png`)
        answer('Where does the handoff slow down?')
        await showsPhase(projector, 'answering', PILL[language].answering)
        await showsPhase(presenter, 'answering', PILL[language].answering)
        await saveEvidence(projector, `room-answering-${language}-1024.png`)
        await endPlayback(presenter)
        await showsPhase(projector, 'listening', PILL[language].listening)
        await showsPhase(presenter, 'listening', PILL[language].listening)
        expect(await switchOf(presenter).textContent()).toBe(wordsEn['controls.switch'])
      })
    },
  )

  it('CP-11: the band as the room sees it names no provider, in either language', async () => {
    for (const language of ['de', 'en'] as const) {
      state.whoLanguage = language
      state.heardOnConnect = false
      await inRoom(async ({ presenter, projector }) => {
        await switchOn(presenter)
        await showsBand(projector, language)
        const shown = (await readNotice(projector))!.text
        expect(shown.length).toBeGreaterThan(0)
        expect(shown).not.toMatch(PROVIDER_NAMES)
      })
    }
  })

  it.each([
    { deck: 'en', account: 'de', heard: 'de' },
    { deck: 'de', account: 'en', heard: 'en' },
  ] as const)('CP-10: a $account account presenting a $deck deck has controls in $account and the room notice in $deck, whatever language $heard the question is heard in', async ({ deck, account, heard }) => {
    state.whoLanguage = deck
    state.interfaceLanguage = account
    state.heardLanguage = heard
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      const ai = presenter.getByRole('switch', { name: wordsOf[account]['controls.switch'] })
      await ai.waitFor({ state: 'visible', timeout: 2_000 })
      await ai.click({ timeout: 2_000 })
      await showsBand(projector, deck)
      await showsPhase(presenter, 'listening', PILL[deck].listening)
      answer('Where does the handoff slow down?')
      await showsPhase(presenter, 'answering', PILL[deck].answering)
      expect(await presenter.getByRole('complementary', { name: wordsOf[account]['controls.presenterOn'] }).count()).toBe(1)
    })
  })

  it('CP-9: holds the band to its end when an answer plays during it', async () => {
    await inRoom(async ({ context, presenter, projector }) => {
      await switchOn(presenter)
      await showsPhase(presenter, 'answering', PILL.de.answering)
      await showsBand(projector)
      const answeringSince = await clockOf(projector)
      await advancePastBand(context)
      await showsPhase(projector, 'answering', PILL.de.answering)
      const bandEnd = await phaseStartedAt(projector, 'answering')
      expect(bandEnd - (await bandStartedAt(projector))).toBeGreaterThanOrEqual(BAND_SECONDS * 1000 - 200)
      expect(bandEnd).toBeGreaterThan(answeringSince)
      expect(await shownSinceFirstNotice(projector)).toEqual(['band', 'answering'])
      // The presenter's pill listens until the sound starts, so listening may come first;
      // the pill then reaches answering and holds it while the sound plays.
      const presenterShown = await shownSinceFirstNotice(presenter)
      expect(presenterShown.at(-1)).toBe('answering')
      expect(presenterShown.slice(0, -1).every((phase) => phase === 'listening')).toBe(true)
      await endPlayback(presenter)
      await showsPhase(projector, 'listening', PILL.de.listening)
      await showsPhase(presenter, 'listening', PILL.de.listening)
    })
  })

  it.each([
    ['a pending microphone permission', { microphone: 'pending' }, false],
    ['a denied microphone', { microphone: 'denied' }, true],
    ['a worklet that fails to load', { worklet: 'failing' }, true],
  ] as [string, Parameters<typeof setFakes>[1], boolean][])('CP-8: shows nothing for 4 s with %s', async (_situation, fakes, failsLoudly) => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await setFakes(presenter, fakes)
      await switchOn(presenter)
      await waitForMicrophoneRequest(presenter)
      const fault = presenter.getByText(wordsEn['controls.noHearing'])
      // The failure has happened before the clock moves, so the four seconds come after it.
      if (failsLoudly) await fault.waitFor({ state: 'visible' })
      await expectNothingFor([presenter, projector], 4_000)
      if (failsLoudly) expect(await fault.isVisible()).toBe(true)
    })
  })

  it.each(['/who', 'the microphone'] as const)('CP-8: shows nothing and opens no hearing once switched off while %s is pending', async (pending) => {
    state.heardOnConnect = false
    const hearingsBefore = state.hearingOpened
    let answerWho = () => {}
    if (pending === '/who') state.whoGate = new Promise<void>((resolve) => { answerWho = resolve })
    try {
      await inRoom(async ({ presenter, projector }) => {
        if (pending === 'the microphone') await setFakes(presenter, { microphone: 'pending' })
        await switchOn(presenter)
        if (pending === 'the microphone') await waitForMicrophoneRequest(presenter)
        const ai = switchOf(presenter)
        await ai.click({ timeout: 2_000 })
        expect(await ai.getAttribute('aria-checked')).toBe('false')
        if (pending === '/who') {
          const answered = presenter.waitForResponse((response) => new URL(response.url()).pathname === '/copresenter/who')
          answerWho()
          await (await answered).finished()
          await expect.poll(() => state.whoRequests).toBe(2)
        } else {
          await callFake(presenter, 'releaseMicrophone')
          await expect.poll(() => state.media.trackStopped).toBe(true)
        }
        await expectNothingFor([presenter, projector], 2_000)
        expect(state.hearingOpened).toBe(hearingsBefore)
        expect(await presenter.locator('.copresenter .fault').count()).toBe(0)
        expect(await ai.getAttribute('aria-checked')).toBe('false')
      })
    } finally {
      answerWho()
    }
  })

  it('CP-9: starts the band when the pending microphone is allowed and lasts ten seconds from then', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ context, presenter, projector }) => {
      await setFakes(presenter, { microphone: 'pending' })
      await switchOn(presenter)
      await waitForMicrophoneRequest(presenter)
      await advanceClock(context, 1_000)
      expect(await readNotice(projector)).toBeNull()
      await callFake(presenter, 'releaseMicrophone')
      const allowedAt = await clockOf(projector)
      await showsBand(projector)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      await advancePastBand(context)
      await showsPhase(projector, 'listening', PILL.de.listening)
      const sinceAllowed = (await phaseStartedAt(projector, 'listening')) - allowedAt
      console.info(`band lasted ${sinceAllowed} ms from the allowed microphone`)
      expect(sinceAllowed).toBeGreaterThanOrEqual(BAND_SECONDS * 1000 - 200)
      expect(sinceAllowed).toBeLessThanOrEqual(BAND_SECONDS * 1000 + 2_000)
    })
  })

  it.each([
    ['local hearing that is not ready', 'not-ready', wordsEn['controls.hearingNotReady']],
    ['speech that cannot be reached', 'unreachable', wordsEn['controls.voiceOffline']],
    ['a /who that fails', 'who-fails', wordsEn['controls.unreachable']],
    ['a /who that finds no deck', 'who-not-found', wordsEn['controls.unreachable']],
    ['a hearing the server refuses', 'refused-on-open', wordsEn['controls.noHearing']],
  ] as const)('CP-8: shows nothing for 4 s with %s', async (_situation, mode, failure) => {
    state.hearingMode = mode
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await presenter.getByText(failure, { exact: true }).waitFor({ state: 'visible' })
      await expectNothingFor([presenter, projector], 4_000)
    })
  })

  it.each([
    ['cannot start', 'pending'],
    ['cannot be decoded', 'rejected'],
  ] as const)('CP-9: shows the band and then the listening pill, never the answering pill, while the first answer %s', async (_situation, playback) => {
    await inRoom(async ({ presenter, projector }) => {
      await setFakes(presenter, { playback })
      await switchOn(presenter)
      if (playback === 'pending') await expect.poll(() => overlayFlag(presenter, 'speaking'), { timeout: 5_000 }).toBe(true)
      else await presenter.getByText(wordsEn['controls.noSpeech'], { exact: true }).waitFor({ state: 'visible' })
      await passBand(projector)
      await showsPhase(projector, 'listening', PILL.de.listening)
      await advanceClock(projector.context(), 1_500)
      expect(await shownSinceFirstNotice(projector)).toEqual(['band', 'listening'])
      expect(await shownSinceFirstNotice(presenter)).toEqual(['listening'])
    })
  })

  it.each([
    ['that cannot be decoded', { playback: 'rejected' }, 'failed'],
    ['the browser gives no audio output for', { audioContext: 'refused' }, 'failed'],
    ['the browser does not let play', { audioContext: 'blocked' }, 'refused'],
  ] as [string, Parameters<typeof setFakes>[1], 'failed' | 'refused'][])('CP-7: shows No speech, never the answering pill, and reports how the sound ended for a later answer %s, then answers the next line', async (_situation, fakes, end) => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await passBand(projector)
      await showsPhase(projector, 'listening', PILL.de.listening)
      await setFakes(presenter, fakes)
      const marks = [await markTimeline(presenter), await markTimeline(projector)]
      answer('Another question about the handoff')
      await presenter.getByText(wordsEn['controls.noSpeech'], { exact: true }).waitFor({ state: 'visible' })
      await expect.poll(() => sentUp('played')).toEqual([{ kind: 'played', id: 1, end }])
      await advanceClock(projector.context(), 1_500)
      expect(new Set(await phasesSince(projector, marks[1]!))).toEqual(new Set())
      expect(new Set(await phasesSince(presenter, marks[0]!))).toEqual(new Set())
      await showsPhase(projector, 'listening', PILL.de.listening)
      await setFakes(presenter, { playback: 'resolve', audioContext: 'ready' })
      answer('And the next one', 2)
      await showsPhase(projector, 'answering', PILL.de.answering)
    })
  })

  it('CP-9: says it listens while the answer is held and that it answers once it goes on', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await passBand(projector)
      answer('Where does the handoff slow down?')
      await showsPhase(projector, 'answering', PILL.de.answering)
      sendDown({ kind: 'pause', id: 1, stops_ms: [], plays_out_from_ms: null })
      await showsPhase(projector, 'listening', PILL.de.listening)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      sendDown({ kind: 'resume', id: 1, from_start: false })
      await showsPhase(projector, 'answering', PILL.de.answering)
      await showsPhase(presenter, 'answering', PILL.de.answering)
    })
  })

  it.each([
    ['not-enabled', wordsEn['controls.notEnabled']],
    ['sign-in-again', wordsEn['controls.signInAgain']],
    ['budget-spent', wordsEn['controls.budgetUsedUp']],
  ] as const)('CP-8: keeps the notice when the answer is refused (%s)', async (reason, line) => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await waitForCapture(presenter)
      sendHeard('Where does the handoff slow down?')
      sendDown(errorFrame(reason))
      await presenter.getByText(line, { exact: true }).waitFor({ state: 'visible' })
      await advanceClock(projector.context(), 1_500)
      await showsBand(projector)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      await advancePastBand(projector.context())
      await showsPhase(projector, 'listening', PILL.de.listening)
      expect(await shownSinceFirstNotice(projector)).toEqual(['band', 'listening'])

      answer('Answer this one')
      await showsPhase(projector, 'answering', PILL.de.answering)
      await endPlayback(presenter)
      await showsPhase(projector, 'listening', PILL.de.listening)
      const marks = [await markTimeline(presenter), await markTimeline(projector)]
      sendHeard('And this one')
      sendDown(errorFrame(reason))
      await presenter.getByText(line, { exact: true }).waitFor({ state: 'visible' })
      await advanceClock(projector.context(), 1_500)
      await showsPhase(projector, 'listening', PILL.de.listening)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      expect(await phasesSince(projector, marks[1]!)).toEqual([])
      expect(await phasesSince(presenter, marks[0]!)).toEqual([])
    })
  })

  it('CP-8: clears both windows, with no fault word, when the server ends the hearing in order', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      endHearings(HopClose.NORMAL)
      await clearanceOf([presenter, projector], 'the server ends the hearing in order')
      expect(await presenter.getByText(wordsEn['controls.noHearing'], { exact: true }).count()).toBe(0)
    })
  })

  it('CP-8: clears both windows when the hearing fails after the notice', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      endHearings(HopClose.SERVICE_FAILED)
      await clearanceOf([presenter, projector], 'the hearing fails after the notice')
      await presenter.getByText(wordsEn['controls.noHearing'], { exact: true }).waitFor({ state: 'visible' })
    })
  })

  it('CP-9: clears when the AI is switched off and shows the band again when it is switched on again', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await passBand(projector)
      await showsPhase(projector, 'listening', PILL.de.listening)
      await switchOf(presenter).click()
      await clearanceOf([presenter, projector], 'the AI is switched off')
      const marks = [await markTimeline(presenter), await markTimeline(projector)]
      await switchOn(presenter)
      await showsBand(projector)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      await advanceClock(projector.context(), 1_500)
      expect(new Set(await phasesSince(projector, marks[1]!))).toEqual(new Set(['band']))
      expect(new Set(await phasesSince(presenter, marks[0]!))).toEqual(new Set(['listening']))
      await advancePastBand(projector.context())
      await showsPhase(projector, 'listening', PILL.de.listening)
    })
  })

  it('CP-8: shows nothing when the AI is never switched on', async () => {
    await inRoom(async ({ presenter, projector }) => {
      await expectNothingFor([presenter, projector], 2_000)
      expect(await overlayFlag(presenter, 'on')).toBe(false)
      await saveEvidence(projector, 'room-off.png')
    })
  })

  it('CP-9: shows the band on a projector opened later for its first ten seconds, then the pill', async () => {
    state.heardOnConnect = false
    const { browser, context } = await openClockedRoomBrowser()
    try {
      const presenter = await openPageIn(context, `${state.origin}/presenter/1`, 1024)
      await switchOn(presenter)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      await advancePastBand(context)
      let opened = Date.now()
      const lateProjector = await recordedProjector(context)
      await showsBand(lateProjector, 'de', 2_500)
      console.info(`band on a late projector after ${Date.now() - opened} ms`)
      await advancePastBand(context)
      await showsPhase(lateProjector, 'listening', PILL.de.listening)
      expect(await shownSinceFirstNotice(lateProjector)).toEqual(['band', 'listening'])

      answer('First question')
      await showsPhase(presenter, 'answering', PILL.de.answering)
      opened = Date.now()
      const afterAnswerProjector = await recordedProjector(context)
      await showsBand(afterAnswerProjector, 'de', 2_500)
      console.info(`band on a projector opened during an answer after ${Date.now() - opened} ms`)
      await showsPhase(afterAnswerProjector, 'answering', PILL.de.answering)
    } finally {
      await closeBrowser(browser)
    }
  })

  it('Clears the projector by the OFF post when the presenter page closes', async () => {
    state.heardOnConnect = false
    const { browser, context } = await openRoomBrowser()
    try {
      const presenter = await openPageIn(context, `${state.origin}/presenter/1`, 1024)
      const projector = await openPageIn(context, `${state.origin}/1`, 1024, recordRoomMessages)
      await switchOn(presenter)
      await showsBand(projector)
      const closed = Date.now()
      await presenter.close()
      await isEmpty(projector, 2_500)
      console.info(`projector empty ${Date.now() - closed} ms after the presenter page closed`)
      const messages = await roomMessagesOf(projector)
      expect(messages.map((message) => message.phase)).toContain('off')
    } finally {
      await closeBrowser(browser)
    }
  })

  it('CP-9: expires on a frozen presenter by itself, writes nothing back and shows the band again after the resume', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      await showsPhase(presenter, 'listening', PILL.de.listening)
      const resume = await freezePage(presenter)
      const frozenAt = Date.now()
      await isEmpty(projector, 10_000)
      const expiredAfter = Date.now() - frozenAt
      console.info(`projector empty ${expiredAfter} ms after the presenter froze`)
      expect(expiredAfter).toBeLessThan(4_000)
      await resume()
      await presenter.evaluate(() => true)
      await showsBand(projector, 'de', 2_500)
      await showsPhase(projector, 'listening', PILL.de.listening)
      // Two heartbeats from here on: the resumed presenter's timers have run again.
      const received = (await roomMessagesOf(projector)).length
      await expect.poll(async () => (await roomMessagesOf(projector)).length, { timeout: 5_000 }).toBeGreaterThanOrEqual(received + 2)
      const entries = await timelineOf(presenter)
      const firstShown = entries.findIndex((entry) => entry.phase !== null)
      expect(entries.slice(firstShown).map((entry) => entry.phase)).not.toContain(null)
    }, { clocked: false, prepareProjector: recordRoomMessages })
  })

  it('CP-8: clears the projector by the teardown OFF when the presenter switches to Play Mode', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      await presenter.getByTitle('Play Mode', { exact: true }).click()
      await presenter.waitForURL(`${state.origin}/1`)
      await isEmpty(projector, 1_000)
      await advanceClock(projector.context(), 4_000)
      expect(await readNotice(projector)).toBeNull()
    })
  })

  it.each([
    ['/1?print', 'Hallo Co-Presenter'],
    ['/overview', 'Hallo Co-Presenter'],
    ['/notes', 'Begrüsse das Publikum'],
  ])('CP-8: shows no notice on %s', async (path, marker) => {
    state.heardOnConnect = false
    await inRoom(async ({ context, presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      const printed = await openPageIn(context, `${state.origin}${path}`, 1024)
      await printed.getByText(marker).first().waitFor({ state: 'attached' })
      await advanceClock(context, 2_500)
      expect(await printed.locator('[data-room-notice]').count()).toBe(0)
    })
  })

  it('CP-9: the band and the pill are no control, leave the slide where it is and stay within a fifth of it', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      const container = projector.locator('.slidev-slide-container').first()
      const boxBefore = await container.boundingBox()
      await switchOn(presenter)
      for (const [phase, text] of [['band', BANNER.de], ['listening', PILL.de.listening]] as const) {
        if (phase === 'listening') await advancePastBand(projector.context())
        await showsPhase(projector, phase, text)
        const notice = projector.locator('[data-room-notice]')
        expect(await notice.locator('button, a, input, [role]').count()).toBe(0)
        expect(await projector.getByRole('switch', { name: wordsEn['controls.switch'] }).count()).toBe(0)
        expect(await projector.getByRole('link', { name: wordsEn['controls.home'] }).count()).toBe(0)
        const noticeBox = (await notice.boundingBox())!
        const covered = await projector.evaluate(([x, y]) => (
          document.elementFromPoint(x!, y!)?.closest('[data-room-notice]') ?? null
        ) !== null, [noticeBox.x + noticeBox.width / 2, noticeBox.y + noticeBox.height / 2])
        expect(covered).toBe(false)
        const selectedText = await projector.evaluate(() => {
          getSelection()!.selectAllChildren(document.body)
          return getSelection()!.toString()
        })
        expect(selectedText).not.toContain(text)
        expect(await container.boundingBox()).toEqual(boxBefore)
        if (phase === 'band') expect(noticeBox.height).toBeLessThanOrEqual(boxBefore!.height / 5)
      }
    })
  })

  it.each(['de', 'en'] as const)('CP-9: sets the band in at most two lines in %s', async (language) => {
    state.whoLanguage = language
    state.heardOnConnect = false
    await inRoom(async ({ presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector, language)
      const lines = await projector.evaluate(() => {
        const range = document.createRange()
        range.selectNodeContents(document.querySelector('[data-room-notice="band"]')!)
        return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size
      })
      expect(lines).toBeLessThanOrEqual(2)
      await saveEvidence(projector, `room-band-lines-${language}.png`)
    })
  })

  it('inverts the colours of the band and the pill on a dark slide', async () => {
    state.heardOnConnect = false
    const luminanceOf = (page: Page) => page.evaluate(() => {
      const style = getComputedStyle(document.querySelector('[data-room-notice]')!)
      const lightness = (color: string) => {
        const [red = 0, green = 0, blue = 0] = color.match(/[\d.]+/g)!.map(Number)
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue
      }
      return { background: lightness(style.backgroundColor), text: lightness(style.color) }
    })
    const contrasts = {} as Record<string, { band: boolean, pill: boolean }>
    for (const scheme of ['light', 'dark'] as const) {
      await inRoom(async ({ presenter, projector }) => {
        await switchOn(presenter)
        await showsBand(projector)
        const band = await luminanceOf(projector)
        await showsPhase(presenter, 'listening', PILL.de.listening)
        const pill = await luminanceOf(presenter)
        contrasts[scheme] = { band: band.background > band.text, pill: pill.background > pill.text }
        await saveEvidence(projector, `room-band-${scheme}-1024.png`)
      }, { colorScheme: scheme })
    }
    expect(contrasts).toEqual({ light: { band: false, pill: false }, dark: { band: true, pill: true } })
  })

  it.each([1024, 390])('CP-9: shows the presenter preview the pill only and whole inside the preview at %ipx', async (width) => {
    state.heardOnConnect = false
    await inRoom(async ({ presenter }) => {
      await switchOn(presenter)
      const expectWholeInPreview = async (phase: string) => {
        await expect.poll(async () => (await readNotice(presenter))?.phase, { timeout: 5_000 }).toBe(phase)
        const previewBox = (await presenter.locator('.slidev-slide-container').first().boundingBox())!
        const noticeBox = (await presenter.locator('[data-room-notice]').boundingBox())!
        console.info(`${phase}: preview ${JSON.stringify(previewBox)}, notice ${JSON.stringify(noticeBox)}, viewport width ${width}`)
        expect(noticeBox.x).toBeGreaterThanOrEqual(previewBox.x - 1)
        expect(noticeBox.y).toBeGreaterThanOrEqual(previewBox.y - 1)
        expect(noticeBox.x + noticeBox.width).toBeLessThanOrEqual(previewBox.x + previewBox.width + 1)
        expect(noticeBox.y + noticeBox.height).toBeLessThanOrEqual(previewBox.y + previewBox.height + 1)
        await saveEvidence(presenter, `room-presenter-${phase}-${width}.png`)
      }
      await expectWholeInPreview('listening')
      answer('Question')
      await expectWholeInPreview('answering')
      await endPlayback(presenter)
      await expectWholeInPreview('listening')
      expect(await phasesSince(presenter, 0)).not.toContain('band')
    }, { presenterWidth: width })
  })

  it('A second presenter page that was never on does not clear the room', async () => {
    state.heardOnConnect = false
    await inRoom(async ({ context, presenter, projector }) => {
      await switchOn(presenter)
      await showsBand(projector)
      const second = await openPageIn(context, `${state.origin}/presenter/1`, 1024)
      await switchOf(second).waitFor({ state: 'visible' })
      await advanceClock(context, 1_000)
      await second.getByTitle('Play Mode', { exact: true }).click()
      await second.waitForURL(`${state.origin}/1`)
      await second.close()
      await advanceClock(context, 2_000)
      const entries = await timelineOf(projector)
      const firstShown = entries.findIndex((entry) => entry.phase !== null)
      expect(entries.slice(firstShown).map((entry) => entry.phase)).not.toContain(null)
      expect(['band', 'listening']).toContain((await readNotice(projector))?.phase)
    })
  })

  it('Two addon decks on one origin keep their notices apart', async () => {
    const directories = [await buildAddonDeck('/deck/a/'), await buildAddonDeck('/deck/50%25off/')]
    const { origin, close } = await createOverlayDeckServer(directories[0]!, {
      basePath: '/deck/a',
      alsoServing: [{ directory: directories[1]!, basePath: '/deck/50%25off' }],
    })
    const { browser, context } = await openClockedRoomBrowser()
    try {
      const presenterA = await openPageIn(context, `${origin}/deck/a/presenter/1`, 1024)
      const projectorA = await openPageIn(context, `${origin}/deck/a/1`, 1024)
      const projectorB = await openPageIn(context, `${origin}/deck/50%25off/1`, 1024)
      await recordNotice(projectorB)
      await slideMounted(projectorB)
      await switchOn(presenterA)
      await showsBand(projectorA)
      await showsPhase(presenterA, 'listening', PILL.de.listening)
      await advanceClock(context, 4_000)
      expect(await phasesSince(projectorB, 0)).toEqual([])
    } finally {
      await closeBrowser(browser)
      await close()
      await Promise.all(directories.map((directory) => rm(directory, { recursive: true, force: true })))
    }
  }, 180_000)
})
