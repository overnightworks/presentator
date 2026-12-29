import { describe, expect, it } from 'vitest'

import type { components } from '../copresenter/talk-frames'
import {
  boxesIntersect,
  contrastRatio,
  expectFaultWordClearOfControls,
  expectPanelCoversNoSlidevControl,
  readBarBackground,
  readPaintedColours,
} from './presenter-bar-measures'
import {
  closeBrowser,
  delivered,
  endHearings,
  errorFrame,
  openPresenter,
  registerOverlayHarness,
  saveEvidence,
  sendDown,
  sendHeard,
  sentUp,
  state,
  wordsOf,
} from './presenter-overlay-harness'

registerOverlayHarness()

const en = wordsOf.en
type Language = keyof typeof wordsOf
type Reason = components['schemas']['AnswerStopReason']
const QUESTION = 'Where does the handoff slow down?'

async function switchOnIn(page: Awaited<ReturnType<typeof openPresenter>>['page'], language: Language) {
  const ai = page.getByRole('switch', { name: wordsOf[language]['controls.switch'] })
  await ai.waitFor({ state: 'visible', timeout: 2_000 })
  const talksBefore = state.hearingOpened
  await ai.click({ timeout: 2_000 })
  await expect.poll(() => sentUp('shown', talksBefore + 1)).toHaveLength(1)
  return ai
}

describe('co-presenter refusals', () => {
  const plainFaults = ['notEnabled', 'signInAgain', 'noAnswer', 'budgetUsedUp', 'busySoon'] as const
  type Fault = (typeof plainFaults)[number] | { busyIn: string }
  const wordOf = (language: Language, fault: Fault) =>
    typeof fault === 'string'
      ? wordsOf[language][`controls.${fault}`]
      : wordsOf[language]['controls.busyIn']({ seconds: fault.busyIn })
  const refusals: [string, Reason | undefined, number | undefined, Fault, number[]][] = [
    ['not-enabled reason', 'not-enabled', undefined, 'notEnabled', [1024, 390]],
    ['sign-in-again reason', 'sign-in-again', undefined, 'signInAgain', [1024, 390]],
    ['error without a reason', undefined, undefined, 'noAnswer', [1024]],
    // A server newer than the built deck may name a reason its overlay does not know.
    ['reason this overlay does not know', 'a-newer-reason' as Reason, undefined, 'noAnswer', [1024]],
    ['busy gateway naming 7 s', 'busy', 7, { busyIn: '7' }, [1024, 390]],
    ['busy gateway naming no wait', 'busy', undefined, 'busySoon', [1024]],
    ['busy gateway naming zero', 'busy', 0, 'busySoon', [1024]],
    ['busy gateway naming a negative wait', 'busy', -3, 'busySoon', [1024]],
    ['spent budget', 'budget-spent', undefined, 'budgetUsedUp', [1024, 390]],
  ]
  // A German account is driven at 390 px only, where the longer German words must stand whole.
  const accounts: [string, Language, number[] | undefined][] = [
    ['English account', 'en', undefined],
    ['German account', 'de', [390]],
  ]
  it.each(accounts.flatMap(([account, language, onlyWidths]) =>
    refusals.map(([situation, reason, retryAfter, fault, widths]) =>
      [`${account}, ${situation}`, language, reason, retryAfter, fault, onlyWidths ?? widths] as const)),
  )('CP-6: shows only its own words for the %s', async (_situation, language, reason, retryAfter, fault, widths) => {
    const line = wordOf(language, fault)
    state.heardOnConnect = false
    state.interfaceLanguage = language
    for (const width of widths) {
      const { browser, page } = await openPresenter(width)
      try {
        const ai = await switchOnIn(page, language)
        sendHeard(QUESTION)
        sendDown(errorFrame(reason, retryAfter))
        await page.getByText(line, { exact: true }).waitFor({ state: 'visible', timeout: 5_000 })
        const otherLines = plainFaults.map((key) => wordsOf[language][`controls.${key}`]).filter((other) => other !== line)
        for (const other of otherLines) expect(await page.getByText(other, { exact: true }).count()).toBe(0)
        // The busy sentence, whatever number it names, shows exactly when this case raises it.
        const anyBusyIn = new RegExp(`^${wordOf(language, { busyIn: '0' }).replace('0', String.raw`\d+`)}$`)
        expect(await page.getByText(anyBusyIn).count()).toBe(typeof fault === 'string' ? 0 : 1)
        expect(await page.getByText('the answer could not be spoken').count()).toBe(0)
        expect(page.url()).toBe(`${state.origin}/presenter/1`)
        expect(await ai.getAttribute('aria-checked')).toBe('true')
        const { homeBox, aiBox, faultBox } = await expectFaultWordClearOfControls(
          page,
          width,
          ai,
          page.getByText(line, { exact: true }),
        )
        const panelBox = await page.locator('.copresenter .panel').boundingBox()
        expect(Math.abs((faultBox.y + faultBox.height / 2) - (aiBox.y + aiBox.height / 2))).toBeLessThan(aiBox.height)
        const painted = await readPaintedColours(page)
        expect(painted.track[1], 'the track stays green').toBeGreaterThan(Math.max(painted.track[0], painted.track[2]) + 20)
        expect(contrastRatio(painted.fault!, await readBarBackground(page)), 'the word reads on the bar').toBeGreaterThanOrEqual(4.5)
        expect(panelBox!.x + panelBox!.width).toBeLessThanOrEqual(width)
        expect(boxesIntersect(homeBox!, panelBox!)).toBe(false)
        expect(boxesIntersect(aiBox!, panelBox!)).toBe(false)
        await expectPanelCoversNoSlidevControl(page)
        await saveEvidence(page, `presenter-refusal-${language}-${line.replace(/\W+/g, '-')}-${width}.png`)
      } finally {
        await closeBrowser(browser)
      }
    }
  })

  it('CP-6: keeps the refusal line over a line that is not finished and clears it at the next finished one', async () => {
    state.heardOnConnect = false
    const { browser, page } = await openPresenter(1024)
    try {
      await switchOnIn(page, 'en')
      sendHeard(QUESTION)
      sendDown(errorFrame())
      const noAnswer = page.getByText(en['controls.noAnswer'], { exact: true })
      await noAnswer.waitFor({ state: 'visible', timeout: 5_000 })
      await delivered(page)
      expect(await noAnswer.isVisible()).toBe(true)
      sendHeard('And again?')
      await expect.poll(() => noAnswer.count()).toBe(0)
    } finally {
      await closeBrowser(browser)
    }
  })

  it.each([
    ['sign-in-again', 1008, 'signInAgain'],
    ['busy', 4429, 'busySoon'],
  ] as const)('CP-7: keeps the word of the %s error when the close %i follows it', async (reason, code, fault) => {
    state.heardOnConnect = false
    const { browser, page } = await openPresenter(1024)
    try {
      await switchOnIn(page, 'en')
      sendDown(errorFrame(reason))
      endHearings(code)
      await expect.poll(() => state.media.trackStopped).toBe(true)
      expect(await page.getByText(en[`controls.${fault}`], { exact: true }).count()).toBe(1)
      expect(await page.getByText(en['controls.noHearing'], { exact: true }).count()).toBe(0)
    } finally {
      await closeBrowser(browser)
    }
  })
})
