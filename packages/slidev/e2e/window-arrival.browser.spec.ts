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

// A presenter and a slide window of one browser, the talk on the second slide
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

it.each(['/', '/1', '/2'])('DK-21: joins a slide window opened late at %s to the talk and moves no other window', async (address) => {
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

it.each(['/presenter/', '/presenter/1'])('DK-21: joins a presenter window opened again at %s to the slide window', async (address) => {
  await withTalk(async ({ presenter, slide, open }) => {
    await presenter.close()
    const visited = positionsVisitedBy(slide)

    const reopened = await open(address)
    await standsAt(reopened, '/presenter/2?clicks=2')
    await step(reopened)
    await standsAt(slide, '/2?clicks=3')

    expect(visited).toEqual(['/2?clicks=3'])
  })
})

it('DK-22: gives a new window the presenter window\'s position, not that of a slide window moved with its own keys', async () => {
  await withRoom(async (open) => {
    // the slide window opens first, so a new window hears its answer before the presenter's
    const slide = await open('/2')
    const presenter = await open('/presenter/')
    await standsAt(presenter, '/presenter/2')
    await step(presenter)
    await standsAt(slide, '/2?clicks=1')
    await step(slide, 'ArrowLeft')
    await standsAt(slide, '/2')

    const late = await open('/')

    await standsAt(late, '/2?clicks=1')
  })
})

it('DK-23: leads the other windows from a presenter window opened at a later slide', async () => {
  await withTalk(async ({ presenter, slide, open }) => {
    const jumped = await open('/presenter/3')

    await standsAt(slide, '/3')
    await standsAt(presenter, '/presenter/3')
    await standsAt(jumped, '/presenter/3')
  })
})

it.each([
  ['a presenter window', '/presenter/', '/presenter/2?clicks=1'],
  ['a second projector window', '/', '/2?clicks=1'],
])('DK-21: starts a window opened alone at its address and joins %s opened next to it', async (_, address, position) => {
  await withRoom(async (open) => {
    const alone = await open('/2?clicks=1')
    const visited = positionsVisitedBy(alone)

    // A window answers only once it has arrived, so joining it proves it has.
    const next = await open(address)
    await standsAt(next, position)

    expect(visited).toEqual([])
  })
})

// The strokes drawn on the slide a window shows.
function strokesOn(window: Page) {
  // the drawing layer's own paths: a presenter's pointer is a path in the slide window too
  return window.locator('#slide-content svg.absolute.w-full > path >> visible=true').count()
}

async function drawStroke(window: Page) {
  await window.bringToFront()
  await window.getByTitle('Show drawing toolbar').click()
  const slide = (await window.locator('#slide-content').boundingBox())!
  await window.mouse.move(slide.x + slide.width / 4, slide.y + slide.height / 2)
  await window.mouse.down()
  await window.mouse.move(slide.x + slide.width / 2, slide.y + slide.height / 2, { steps: 5 })
  await window.mouse.up()
}

it('DK-21: keeps the windows and drawings of two talks with the same title apart', async () => {
  await withTalk(async ({ presenter, slide, open }) => {
    const other = await open(`${OTHER_TALK}/2`)
    const otherPresenter = await open(`${OTHER_TALK}/presenter/`)

    // the other presenter leaves its own address only on an answer, so it has arrived
    await standsAt(otherPresenter, `${OTHER_TALK}/presenter/2`)
    await step(otherPresenter)
    await standsAt(other, `${OTHER_TALK}/2?clicks=1`)
    await standsAt(presenter, '/presenter/2?clicks=2')
    await standsAt(slide, '/2?clicks=2')

    await drawStroke(presenter)
    await expect.poll(() => strokesOn(slide)).toBe(1)
    // messages arrive in order, so a window that follows this step has had the stroke too
    await step(otherPresenter)
    await standsAt(other, `${OTHER_TALK}/2?clicks=2`)

    expect(await strokesOn(other)).toBe(0)
  })
})
