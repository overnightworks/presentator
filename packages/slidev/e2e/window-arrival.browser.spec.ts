import { rm } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

import type { BrowserContext, Page } from 'playwright-chromium'
import { afterAll, beforeAll, expect, it, vi } from 'vitest'

import {
  buildAddonDeck,
  closeBrowser,
  createOverlayDeckServer,
  openPageIn,
  openRoomBrowser,
  registerOverlayHarness,
} from './presenter-overlay-harness'

registerOverlayHarness()
vi.setConfig({ testTimeout: 90_000 })

const deckFixture = fileURLToPath(new URL('./fixtures/two-window-deck.md', import.meta.url))
// Slidev lets a slide window on a loopback name lead the other windows, so the
// deck is served under another name, as the talk host is.
const TALK_HOST = 'talk.test'

// A second talk on the same host: the same deck, built for another address.
const OTHER_TALK = '/other-talk'

let buildDirectory = ''
let otherBuildDirectory = ''
let deck: Awaited<ReturnType<typeof createOverlayDeckServer>>
let talkOrigin = ''

beforeAll(async () => {
  buildDirectory = await buildAddonDeck('/', deckFixture)
  otherBuildDirectory = await buildAddonDeck(`${OTHER_TALK}/`, deckFixture)
  deck = await createOverlayDeckServer(buildDirectory, {
    alsoServing: [{ directory: otherBuildDirectory, basePath: OTHER_TALK }],
  })
  talkOrigin = `http://${TALK_HOST}:${new URL(deck.origin).port}`
}, 120_000)

afterAll(async () => {
  await deck.close()
  await rm(buildDirectory, { recursive: true, force: true })
  await rm(otherBuildDirectory, { recursive: true, force: true })
})

// The slide and the click a window stands on, as its address names them.
function positionOf(address: string) {
  const url = new URL(address)
  return `${url.pathname}${url.search}`
}

async function shown(window: Page) {
  await window.locator('#slide-content h1 >> visible=true').first().waitFor()
}

// DK-21. A presenter and a slide window of one browser, the talk on the second slide
// with two of its clicks shown, and the ways a case opens a further window.
async function withTalk(scenario: (talk: {
  presenter: Page
  slide: Page
  open: (path: string) => Promise<Page>
}) => Promise<void>) {
  await withRoom(async (open) => {
    const presenter = await open('/presenter/1')
    const slide = await open('/1')
    for (const position of ['/2', '/2?clicks=1', '/2?clicks=2']) {
      await step(presenter)
      await expect.poll(() => positionOf(slide.url())).toBe(position)
    }
    await scenario({ presenter, slide, open })
  })
}

async function withRoom(scenario: (open: (path: string) => Promise<Page>) => Promise<void>) {
  const { browser, context } = await openRoomBrowser('light', [
    `--host-resolver-rules=MAP ${TALK_HOST} 127.0.0.1`,
    `--unsafely-treat-insecure-origin-as-secure=${talkOrigin}`,
  ])
  try {
    await scenario(path => openWindow(context, path))
  }
  finally {
    await closeBrowser(browser)
  }
}

async function openWindow(context: BrowserContext, path: string) {
  const window = await openPageIn(context, `${talkOrigin}${path}`, 1024)
  await shown(window)
  return window
}

async function step(window: Page, key = 'ArrowRight') {
  await window.bringToFront()
  await window.keyboard.press(key)
}

// Every position the window takes from here on.
function positionsVisitedBy(window: Page) {
  const visited: string[] = []
  window.on('framenavigated', frame => visited.push(positionOf(frame.url())))
  return visited
}

async function standsAt(window: Page, position: string) {
  await expect.poll(() => positionOf(window.url())).toBe(position)
}

it('keeps the slide window on the slide and clicks of a presenter window that reloads', async () => {
  await withTalk(async ({ presenter, slide }) => {
    const visited = positionsVisitedBy(slide)

    await presenter.reload()
    await shown(presenter)
    // Messages between two windows arrive in the order they were sent, so once
    // the slide window follows this step it has seen all the reload sent.
    await step(presenter)
    await standsAt(slide, '/2?clicks=3')

    expect(visited).toEqual(['/2?clicks=3'])
  })
})

it.each(['/', '/1', '/2'])('joins a slide window opened late at %s to the talk and moves no other window', async (address) => {
  await withTalk(async ({ presenter, slide, open }) => {
    const presenterVisited = positionsVisitedBy(presenter)
    const slideVisited = positionsVisitedBy(slide)

    const late = await open(address)
    await standsAt(late, '/2?clicks=2')
    await step(presenter)
    await standsAt(slide, '/2?clicks=3')
    await standsAt(late, '/2?clicks=3')

    expect(presenterVisited).toEqual(['/presenter/2?clicks=3'])
    expect(slideVisited).toEqual(['/2?clicks=3'])
  })
})

it('joins a presenter window opened again at the bare presenter address to the slide window', async () => {
  await withTalk(async ({ presenter, slide, open }) => {
    await presenter.close()
    const visited = positionsVisitedBy(slide)

    const reopened = await open('/presenter/')
    await standsAt(reopened, '/presenter/2?clicks=2')
    await step(reopened)
    await standsAt(slide, '/2?clicks=3')

    expect(visited).toEqual(['/2?clicks=3'])
  })
})

it('gives a new window the presenter window\'s position, not that of a slide window moved with its own keys', async () => {
  await withTalk(async ({ slide, open }) => {
    await step(slide, 'ArrowLeft')
    await standsAt(slide, '/2?clicks=1')

    const late = await open('/')

    await standsAt(late, '/2?clicks=2')
  })
})

it('leads the other windows from a presenter window opened at a later slide', async () => {
  await withTalk(async ({ presenter, slide, open }) => {
    const jumped = await open('/presenter/3')

    await standsAt(slide, '/3')
    await standsAt(presenter, '/presenter/3')
    await standsAt(jumped, '/presenter/3')
  })
})

it('starts a window opened alone at its address', async () => {
  await withRoom(async (open) => {
    const alone = await open('/2?clicks=1')
    const visited = positionsVisitedBy(alone)

    // A window answers only once it has arrived, so joining it proves it has.
    const presenter = await open('/presenter/')
    await standsAt(presenter, '/presenter/2?clicks=1')

    expect(visited).toEqual([])
  })
})

it('starts a window of another talk with the same title at its address', async () => {
  await withTalk(async ({ open }) => {
    const other = await open(`${OTHER_TALK}/1`)

    // A window answers only once it has arrived, so joining it proves it has.
    const presenter = await open(`${OTHER_TALK}/presenter/`)
    await standsAt(presenter, `${OTHER_TALK}/presenter/1`)

    expect(positionOf(other.url())).toBe(`${OTHER_TALK}/1`)
  })
})
