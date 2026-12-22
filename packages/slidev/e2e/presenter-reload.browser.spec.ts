import { rm } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

import type { Page } from 'playwright-chromium'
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

let buildDirectory = ''
let deck: Awaited<ReturnType<typeof createOverlayDeckServer>>
let talkOrigin = ''

beforeAll(async () => {
  buildDirectory = await buildAddonDeck('/', deckFixture)
  deck = await createOverlayDeckServer(buildDirectory)
  talkOrigin = `http://${TALK_HOST}:${new URL(deck.origin).port}`
}, 60_000)

afterAll(async () => {
  for (const socket of deck.sockets) socket.destroy()
  deck.server.closeAllConnections()
  await new Promise((resolve) => deck.server.close(resolve))
  await rm(buildDirectory, { recursive: true, force: true })
})

// The slide and the click a window stands on, as its address names them.
function positionOf(address: string) {
  const url = new URL(address)
  return `${url.pathname}${url.search}`
}

async function shown(window: Page) {
  await window.locator('#slide-content h1 >> visible=true').waitFor()
}

it('keeps the slide window on the slide and clicks of a presenter window that reloads', async () => {
  const { browser, context } = await openRoomBrowser('light', [
    `--host-resolver-rules=MAP ${TALK_HOST} 127.0.0.1`,
    `--unsafely-treat-insecure-origin-as-secure=${talkOrigin}`,
  ])
  try {
    const presenter = await openPageIn(context, `${talkOrigin}/presenter/1`, 1024)
    const slide = await openPageIn(context, `${talkOrigin}/1`, 1024)
    await shown(presenter)
    await shown(slide)
    for (const position of ['/2', '/2?clicks=1', '/2?clicks=2']) {
      await presenter.bringToFront()
      await presenter.keyboard.press('ArrowRight')
      await expect.poll(() => positionOf(slide.url())).toBe(position)
    }
    const visited: string[] = []
    slide.on('framenavigated', (frame) => visited.push(positionOf(frame.url())))

    await presenter.reload()
    await shown(presenter)
    // Messages between two windows arrive in the order they were sent, so once
    // the slide window follows this step it has seen all the reload sent.
    await presenter.keyboard.press('ArrowRight')
    await expect.poll(() => positionOf(slide.url())).toBe('/2?clicks=3')

    expect(visited).toEqual(['/2?clicks=3'])
  }
  finally {
    await closeBrowser(browser)
  }
})
