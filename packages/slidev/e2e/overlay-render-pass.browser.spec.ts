import { assertRenderPass, standardSizes } from 'overnightworks-design/testing'
import type { Page } from 'playwright-chromium'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { templates } from '../words/templates'
import {
  closeBrowser,
  openPageIn,
  openPresenter,
  openRoomBrowser,
  registerOverlayHarness,
  sendHeard,
  state,
  wordsOf,
} from './presenter-overlay-harness'

registerOverlayHarness()
vi.setConfig({ testTimeout: 90_000 })

// The render pass: every overlay surface that shows words, in each catalog
// language, at the kit's standard sizes.
const LANGUAGES = ['de', 'en'] as const
const CASES = LANGUAGES.flatMap((language) => standardSizes.map(({ width, height }) => ({ language, width, height })))
type Language = (typeof LANGUAGES)[number]

const otherLanguage = (language: Language): Language => (language === 'de' ? 'en' : 'de')

const scenarioDefaults = {
  answerMode: state.answerMode,
  errorEvent: state.errorEvent,
  whoLanguage: state.whoLanguage,
  heardOnConnect: state.heardOnConnect,
}
afterEach(() => { Object.assign(state, scenarioDefaults) })

// The heard and answer lines show what a person said and what the agent answered, in the utterance's language.
const USER_CONTENT = ['.line']
const CONTROLS_ROOT = '.copresenter'
const NOTICE_ROOT = '.room-notice'

// The text of one overlay root that leaves the root or the window sideways: the overlay sits fixed
// over a slide, so its words must stay inside its own box and the window, which the render pass,
// measuring content against its own box, does not see.
function textLeavingPlacement(selector: string): string[] {
  const root = document.querySelector(selector)
  if (!root) throw new Error(`no overlay root ${selector}`)
  const rootBox = root.getBoundingClientRect()
  const leaving: string[] = []
  for (const element of [root, ...root.querySelectorAll('*')]) {
    const hasText = [...element.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && (node.textContent ?? '').trim() !== '')
    const visible = element.getClientRects().length > 0 && getComputedStyle(element).visibility === 'visible'
    if (!hasText || !visible) continue
    const box = element.getBoundingClientRect()
    if (box.left < Math.max(rootBox.left, 0) - 0.5 || box.right > Math.min(rootBox.right, window.innerWidth) + 0.5) {
      leaving.push(`${element.tagName.toLowerCase()}: ${box.left}..${box.right} leaves ${rootBox.left}..${rootBox.right}`)
    }
  }
  return leaving
}

async function expectRendersWell(page: Page, root: string, language: Language, expectedWord: string) {
  await assertRenderPass(page, { language, keys: Object.keys(wordsOf[language]), words: templates, userContent: USER_CONTENT, root })
  const shown = await page.locator(root).evaluate((element) => [
    (element as HTMLElement).innerText,
    element.getAttribute('aria-label') ?? '',
    element.getAttribute('title') ?? '',
  ].join('\n'))
  expect(shown, `the root shows its own language's word: ${expectedWord}`).toContain(expectedWord)
  expect(await page.evaluate(textLeavingPlacement, root), 'text outside its root or the window').toEqual([])
}

// The controls follow the account's language; the deck's is the other one,
// so that a room notice or a control in the wrong language shows.
async function inControls(language: Language, width: number, height: number, expectedWord: string, show: (page: Page) => Promise<void>) {
  state.interfaceLanguage = language
  state.whoLanguage = otherLanguage(language)
  const { browser, page } = await openPresenter(width, 'light', height)
  try {
    await page.locator(`${CONTROLS_ROOT}[aria-label]`).waitFor({ state: 'visible' })
    await show(page)
    await expectRendersWell(page, CONTROLS_ROOT, language, expectedWord)
  } finally {
    await closeBrowser(browser)
  }
}

const switchOn = (page: Page, language: Language) =>
  page.getByRole('switch', { name: wordsOf[language]['controls.switch'] }).click()

describe('the overlay render pass', () => {
  it.each(CASES)('shows the idle controls in $language at $width px without cut-off or unworded text', async ({ language, width, height }) => {
    await inControls(language, width, height, wordsOf[language]['controls.presenterOff'], async () => undefined)
  })

  it.each(CASES)('shows the listening panel in $language at $width px without cut-off or unworded text', async ({ language, width, height }) => {
    await inControls(language, width, height, wordsOf[language]['controls.presenterOn'], async (page) => {
      await switchOn(page, language)
      await page.locator(`${CONTROLS_ROOT} .panel .heard`).waitFor({ state: 'visible' })
    })
  })

  it('marks the heard and answer lines with the utterance language when the controls speak another', async () => {
    state.answerMode = 'moves-slide'
    state.interfaceLanguage = 'en'
    state.whoLanguage = 'de'
    state.heardLanguage = 'de'
    const { browser, page } = await openPresenter(1440)
    try {
      await page.locator(`${CONTROLS_ROOT}[aria-label]`).waitFor({ state: 'visible' })
      await switchOn(page, 'en')
      const lines = page.locator(`${CONTROLS_ROOT} .panel .line`)
      await page.locator(`${CONTROLS_ROOT} .panel .answer`).waitFor({ state: 'visible' })
      expect(await lines.evaluateAll((elements) => elements.map((element) => element.getAttribute('lang')))).toEqual(['de', 'de'])
      sendHeard('And the next step', false)
      await page.locator(`${CONTROLS_ROOT} .panel .heard`).filter({ hasText: 'And the next step' }).waitFor({ state: 'visible' })
      expect(await lines.evaluateAll((elements) => elements.map((element) => element.getAttribute('lang')))).toEqual(['de', 'de'])
      expect(await page.locator(CONTROLS_ROOT).getAttribute('lang')).toBe('en')
    } finally {
      await closeBrowser(browser)
    }
  })

  it.each(CASES)('shows a fault with a number in $language at $width px without cut-off or unworded text', async ({ language, width, height }) => {
    state.answerMode = 'error-event'
    state.errorEvent = { reason: 'busy', retry_after_s: 7 }
    await inControls(language, width, height, wordsOf[language]['controls.busyIn']({ seconds: '7' }), async (page) => {
      await switchOn(page, language)
      const fault = page.locator(`${CONTROLS_ROOT} .fault`)
      await fault.waitFor({ state: 'visible' })
      expect(await fault.textContent()).toBe(wordsOf[language]['controls.busyIn']({ seconds: '7' }))
    })
  })

  // The room notice follows the deck's language, which the presenter's
  // account language differs from.
  const NOTICES = [
    { notice: 'band', projected: true, heardOnConnect: false },
    { notice: 'listening', projected: false, heardOnConnect: false },
    { notice: 'answering', projected: false, heardOnConnect: true },
  ] as const
  it.each(NOTICES.flatMap((notice) => CASES.map((shown) => ({ ...notice, ...shown }))))(
    'shows the $notice room notice in $language at $width px without cut-off or unworded text',
    async ({ notice, projected, heardOnConnect, language, width, height }) => {
      state.whoLanguage = language
      state.interfaceLanguage = otherLanguage(language)
      state.heardOnConnect = heardOnConnect
      const { browser, context } = await openRoomBrowser()
      try {
        const presenter = await openPageIn(context, `${state.origin}/presenter/1`, width, undefined, height)
        const projector = await openPageIn(context, `${state.origin}/1`, width, undefined, height)
        await switchOn(presenter, otherLanguage(language))
        const window = projected ? projector : presenter
        await window.locator(`[data-room-notice="${notice}"]`).waitFor({ state: 'visible', timeout: 15_000 })
        await expectRendersWell(window, NOTICE_ROOT, language, wordsOf[language][`roomNotice.${notice}`])
      } finally {
        await closeBrowser(browser)
      }
    },
  )
})
