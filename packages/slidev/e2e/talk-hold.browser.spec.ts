import type { Page } from 'playwright-chromium'
import { describe, expect, it } from 'vitest'

import type { components } from '../copresenter/talk-frames'
import type { Fakes } from './media-fakes'
import {
  audioFrame,
  closeBrowser,
  delivered,
  endHearings,
  endPlayback,
  errorFrame,
  openClockedRoomBrowser,
  openPageIn,
  overlayFlag,
  registerOverlayHarness,
  sendDown,
  sendHeard,
  sentUp,
  setFakes,
  soundsAudible,
  soundsStarted,
  state,
  wordsOf,
} from './presenter-overlay-harness'

registerOverlayHarness()

const en = wordsOf.en
const SERVICE_RESTART = 1012
const QUESTION = 'Where does the handoff slow down?'

const aiSwitch = (page: Page) => page.getByRole('switch', { name: en['controls.switch'] })

// The AI on, on a clock that stands until a case moves it, so that a sound's
// place is exact. A fake sound is one second long and ends only when told.
async function inTalk(run: (page: Page) => Promise<void>) {
  state.heardOnConnect = false
  const { browser, context } = await openClockedRoomBrowser()
  try {
    const page = await openPageIn(context, `${state.origin}/presenter/1`, 1024)
    await aiSwitch(page).click()
    await expect.poll(() => sentUp('shown')).toHaveLength(1)
    await context.clock.pauseAt(await page.evaluate(() => Date.now()) + 1000)
    await run(page)
  } finally {
    await closeBrowser(browser)
  }
}

const advance = (page: Page, milliseconds: number) => page.clock.runFor(milliseconds)

async function play(page: Page, id: number, text?: string) {
  const before = await soundsStarted(page)
  sendDown(audioFrame(id, text))
  await expect.poll(() => soundsStarted(page)).toBe(before + 1)
}

async function pause(page: Page, stops_ms: number[], plays_out_from_ms: number | null = null, id = 1) {
  sendDown({ kind: 'pause', id, stops_ms, plays_out_from_ms })
  await delivered(page)
}

async function resume(page: Page, from_start = false, id = 1) {
  sendDown({ kind: 'resume', id, from_start })
  await delivered(page)
}

// Long enough for any place of a one-second sound to be reached.
const PAST_THE_SOUND = 1500

// Holds the first sound, 200 ms into it, at the word end at 400 ms.
async function holdTheFirstSound(page: Page) {
  await play(page, 1)
  await advance(page, 200)
  await pause(page, [400, 800])
  await advance(page, 500)
  await expect.poll(() => sentUp('paused')).toEqual([{ kind: 'paused', id: 1, at_ms: 400 }])
}

const lastPlace = () => sentUp('paused').at(-1)?.at_ms
const answerLine = (page: Page) => page.locator('.copresenter .answer')
const answerText = async (page: Page) => (await answerLine(page).allTextContents()).join('').trim()
const ended = (id: number): components['schemas']['PlayedFrame'] => ({ kind: 'played', id, end: 'ended' })

describe('talking over an answer', () => {
  it('CP-17: keeps the sound and the written answer while a finished "Mhm." brings no pause', () => inTalk(async (page) => {
    sendHeard(QUESTION)
    await play(page, 1, 'At review.')
    await advance(page, 200)
    sendHeard('Mhm.')
    await delivered(page)
    expect(await soundsAudible(page)).toBe(1)
    expect(await overlayFlag(page, 'speaking')).toBe(true)
    expect(await answerText(page)).toBe('At review.')
    expect(state.upFrames.filter((sent) => sent.frame.kind !== 'shown')).toEqual([])
  }))

  it('CP-17: stops at the end of the word and reports that place', () => inTalk(async (page) => {
    await play(page, 1)
    await advance(page, 200)
    await pause(page, [400, 800])
    await advance(page, 150)
    await delivered(page)
    expect(sentUp('paused'), 'the word is not over yet').toEqual([])
    expect(await soundsAudible(page)).toBe(1)
    await advance(page, 100)
    await expect.poll(() => sentUp('paused')).toEqual([{ kind: 'paused', id: 1, at_ms: 400 }])
    expect(await soundsAudible(page)).toBe(0)
  }))

  it.each([
    ['without word marks', []],
    ['when no stop is left', [100]],
  ])('CP-17: stops at once %s and reports the place', (_situation, stops) => inTalk(async (page) => {
    await play(page, 1)
    await advance(page, 200)
    await pause(page, stops)
    await advance(page, 100)
    await expect.poll(() => sentUp('paused')).toHaveLength(1)
    expect(lastPlace()).toBeGreaterThan(150)
    expect(lastPlace()).toBeLessThan(250)
    expect(await soundsAudible(page)).toBe(0)
  }))

  it('CP-17: plays a sound to its end when the pause arrives past its play-out place', () => inTalk(async (page) => {
    await play(page, 1)
    await advance(page, 200)
    await pause(page, [400], 100)
    await advance(page, 600)
    await delivered(page)
    expect(await soundsAudible(page)).toBe(1)
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toEqual([ended(1)])
    expect(sentUp('paused')).toEqual([])
  }))

  it('CP-17: holds a sound that has not started at once at place 0, also with a play-out place of 0', () => inTalk(async (page) => {
    await setFakes(page, { playback: 'on-cue' })
    sendDown(audioFrame(1))
    await pause(page, [400], 0)
    await expect.poll(() => sentUp('paused')).toEqual([{ kind: 'paused', id: 1, at_ms: 0 }])
    await page.evaluate(() => (window as unknown as { __fakes: Fakes }).__fakes.releaseDecode())
    await advance(page, 500)
    await delivered(page)
    expect(await soundsStarted(page), 'held before its first word').toBe(0)
    await resume(page)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toEqual([ended(1)])
  }))

  it('CP-17: reports a held sound that cannot be decoded once, as failed, with "No speech", and plays the next', () => inTalk(async (page) => {
    await setFakes(page, { playback: 'on-cue' })
    sendDown(audioFrame(1))
    await pause(page, [400])
    await expect.poll(() => sentUp('paused')).toEqual([{ kind: 'paused', id: 1, at_ms: 0 }])
    await page.evaluate(() => (window as unknown as { __fakes: Fakes }).__fakes.failDecode())
    const failed: components['schemas']['PlayedFrame'] = { kind: 'played', id: 1, end: 'failed' }
    await expect.poll(() => sentUp('played')).toEqual([failed])
    await page.getByText(en['controls.noSpeech'], { exact: true }).waitFor({ state: 'visible' })
    await setFakes(page, { playback: 'resolve' })
    await play(page, 2)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toEqual([failed, ended(2)])
  }))

  it('CP-17: goes on at the place it holds', () => inTalk(async (page) => {
    await holdTheFirstSound(page)
    await resume(page)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await advance(page, 100)
    await pause(page, [200, 600])
    await advance(page, 500)
    await expect.poll(lastPlace).toBe(600)
    expect(await soundsStarted(page)).toBe(1)
  }))

  it('CP-17: plays the same sound again from its start when told, and reports it played once', () => inTalk(async (page) => {
    await holdTheFirstSound(page)
    await resume(page, true)
    await expect.poll(() => soundsStarted(page)).toBe(2)
    await advance(page, 100)
    await pause(page, [200, 600])
    await advance(page, 500)
    await expect.poll(lastPlace).toBe(200)
    await resume(page)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toEqual([ended(1)])
  }))

  it('CP-17: plays the next sound after a stop of a held one, which it reports nothing of', () => inTalk(async (page) => {
    await holdTheFirstSound(page)
    sendDown({ kind: 'stop', id: 1 })
    await play(page, 2)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toEqual([ended(2)])
  }))

  it.each([
    ['reaches the page after the sound ended', async (page: Page) => {
      await endPlayback(page)
      await pause(page, [1000])
    }],
    ['waits for a word end the sound ends before', async (page: Page) => {
      await pause(page, [1000])
      await endPlayback(page)
    }],
  ])('reports only that a sound played when the pause %s', (_situation, cross) => inTalk(async (page) => {
    await play(page, 1)
    await advance(page, 200)
    await cross(page)
    await advance(page, PAST_THE_SOUND)
    await expect.poll(() => sentUp('played')).toEqual([ended(1)])
    await play(page, 2)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    expect(sentUp('paused')).toEqual([])
  }))

  it('leaves the sound in hand alone for a frame that names another or a kind it does not know', () => inTalk(async (page) => {
    await holdTheFirstSound(page)
    await resume(page, false, 9)
    sendDown({ kind: 'stop', id: 9 })
    sendDown({ kind: 'a-newer-kind' } as unknown as components['schemas']['DownFrame'])
    await delivered(page)
    await advance(page, 500)
    expect(await soundsAudible(page)).toBe(0)
    await resume(page)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await pause(page, [], null, 9)
    sendDown({ kind: 'stop', id: 9 })
    await delivered(page)
    await advance(page, 100)
    expect(await soundsAudible(page)).toBe(1)
    expect(await soundsStarted(page)).toBe(1)
    expect(sentUp('paused')).toHaveLength(1)
  }))

  it.each(['playing', 'held'])('CP-14: falls silent and frees the microphone within one second, with no word, when the session ends while a sound is %s', (situation) => inTalk(async (page) => {
    if (situation === 'held') await holdTheFirstSound(page)
    else await play(page, 1)
    sendDown(errorFrame('session-ended'))
    await expect.poll(() => aiSwitch(page).getAttribute('aria-checked'), { timeout: 1_000 }).toBe('false')
    await expect.poll(() => state.media.trackStopped, { timeout: 1_000 }).toBe(true)
    // The page's clock stands, so a silence left to a timer has not happened.
    // A held sound is inaudible either way: `speaking` shows it left the hand.
    await expect.poll(() => overlayFlag(page, 'speaking'), { timeout: 1_000 }).toBe(false)
    expect(await soundsAudible(page)).toBe(0)
    await advance(page, PAST_THE_SOUND)
    expect(await soundsAudible(page)).toBe(0)
    expect(await soundsStarted(page)).toBe(1)
    expect(await page.locator('.copresenter .fault').count()).toBe(0)
    expect(sentUp('played')).toEqual([])
  }))

  it('CP-15: frees the microphone when switched off in a hold, and the next answer after switching on sounds', () => inTalk(async (page) => {
    await holdTheFirstSound(page)
    await aiSwitch(page).click()
    await expect.poll(() => state.media.trackStopped, { timeout: 1_000 }).toBe(true)
    await aiSwitch(page).click()
    await expect.poll(() => sentUp('shown')).toHaveLength(2)
    await play(page, 1)
    await expect.poll(() => soundsAudible(page)).toBe(1)
  }))

  it.each(['playing', 'held'])('CP-16: drops the sound that is %s when the server restarts, reopens without a word and plays the next answer', (situation) => inTalk(async (page) => {
    if (situation === 'held') await holdTheFirstSound(page)
    else await play(page, 1)
    const reportsBefore = state.upFrames.filter((sent) => sent.frame.kind !== 'shown').length
    endHearings(SERVICE_RESTART)
    await expect.poll(() => sentUp('shown', state.hearingOpened)).toEqual([{ kind: 'shown', slide: 1 }])
    await expect.poll(() => state.talkAddresses.length).toBe(2)
    await expect.poll(() => soundsAudible(page)).toBe(0)
    await play(page, 1)
    await expect.poll(() => soundsAudible(page)).toBe(1)
    await resume(page, false, 9)
    await endPlayback(page)
    await expect.poll(() => sentUp('played', state.hearingOpened)).toEqual([ended(1)])
    expect(state.upFrames.filter((sent) => sent.frame.kind !== 'shown')).toHaveLength(reportsBefore + 1)
    expect(await soundsStarted(page)).toBe(2)
    expect(await page.locator('.copresenter .fault').count()).toBe(0)
  }))
})

describe('what the panel writes of a talk', () => {
  it('CP-6: keeps "No speech" over the reasonless error that follows, until the next finished line', () => inTalk(async (page) => {
    sendHeard(QUESTION)
    await setFakes(page, { playback: 'rejected' })
    sendDown(audioFrame(1))
    const noSpeech = page.getByText(en['controls.noSpeech'], { exact: true })
    await noSpeech.waitFor({ state: 'visible' })
    sendDown(errorFrame())
    await delivered(page)
    expect(await noSpeech.isVisible()).toBe(true)
    expect(await page.getByText(en['controls.noAnswer'], { exact: true }).count()).toBe(0)
    sendHeard('And the next one?')
    await delivered(page)
    expect(await noSpeech.count()).toBe(0)
  }))

  it('adds each sentence to one answer, and begins afresh after a line no sound is in hand for and after a stop', () => inTalk(async (page) => {
    sendHeard(QUESTION)
    await play(page, 1, 'At review.')
    await endPlayback(page)
    await play(page, 2, 'It waits there.')
    await expect.poll(() => answerText(page)).toBe('At review. It waits there.')
    await endPlayback(page)
    await expect.poll(() => sentUp('played')).toHaveLength(2)

    state.heardLanguage = 'en'
    sendHeard('And why is that?')
    await delivered(page)
    expect(await answerLine(page).count()).toBe(0)
    await play(page, 3, 'Nobody owns it.')
    expect(await answerText(page)).toBe('Nobody owns it.')
    expect(await answerLine(page).getAttribute('lang')).toBe('en')

    state.heardLanguage = 'de'
    sendHeard('Nein, ich meine die Übergabe.')
    await delivered(page)
    expect(await answerText(page)).toBe('Nobody owns it.')
    expect(await answerLine(page).getAttribute('lang')).toBe('en')
    sendDown({ kind: 'stop', id: 3 })
    await delivered(page)
    expect(await answerText(page), 'the text stays until a next sentence comes').toBe('Nobody owns it.')
    await play(page, 4, 'Die Übergabe dauert.')
    expect(await answerText(page)).toBe('Die Übergabe dauert.')
    expect(await answerLine(page).getAttribute('lang')).toBe('de')
  }))

})
