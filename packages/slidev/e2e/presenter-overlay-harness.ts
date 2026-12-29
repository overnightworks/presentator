import { createHash, randomUUID } from 'node:crypto'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { copyFile, mkdir, mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { extname, join, normalize, resolve } from 'node:path'
import type { Duplex } from 'node:stream'
import { fileURLToPath } from 'node:url'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

import { chromium, type Browser, type BrowserContext, type Page } from 'playwright-chromium'
import { HopClose } from 'overnightworks-speech-browser'
import { afterAll, afterEach, beforeAll, beforeEach, expect, vi } from 'vitest'

import type { components } from '../copresenter/talk-frames'
import { words as germanWords } from '../words/de'
import { words as englishWords } from '../words/en'
import { closeFrame, frame, Opcode, takeClientFrames } from './websocket-frames'
import { createMediaObservation, installMediaFakes, type Fakes, type MediaObservation } from './media-fakes'

const run = promisify(execFile)
const repositoryRoot = fileURLToPath(new URL('../../..', import.meta.url))
const slidevRoot = join(repositoryRoot, 'packages/slidev')
export const addonRootDirectory = slidevRoot
// The generated words by language: a case reads the word of the language it serves by key.
export const wordsOf = { de: germanWords, en: englishWords }
const exampleDeckDirectory = join(repositoryRoot, 'docs/examples/copresenter-deck')
const addonFixtureDeck = fileURLToPath(new URL('./fixtures/addon-fixture.md', import.meta.url))
const providedBuild = process.env.PRESENTER_RETURN_BUILD_DIR
const evidenceDirectory = process.env.PRESENTER_RETURN_EVIDENCE_DIR
// Where the instrumented deck's counters go for `pnpm coverage:merge`.
const browserCoverageDirectory = join(repositoryRoot, 'reports/slidev-browser-coverage')
const wav = 'UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA='
type DownFrame = components['schemas']['DownFrame']
type UpFrame = components['schemas']['UpFrame']
type AudioFrame = components['schemas']['AudioFrame']
type ErrorFrame = components['schemas']['ErrorFrame']

let buildDirectory = providedBuild ?? ''
let server: Server
let productionSecurityHeaders: Record<string, string> = {}
type CspViolation = { directive: string; blockedUri: string }
let cspViolations: CspViolation[] = []
const hearingSockets = new Set<Duplex>()

// What a test sets for its scenario; every test starts from these values.
function createScenario() {
  return {
    // The address of each talk socket opened, in order.
    talkAddresses: [] as TalkAddress[],
    // What the overlay sent up, in order, and the talk it sent it on.
    upFrames: [] as { talk: number, frame: UpFrame }[],
    // The deck's language, and apart from it the presenter's account language.
    whoLanguage: 'de' as 'de' | 'en',
    interfaceLanguage: 'en' as 'de' | 'en',
    // While set, `/who` answers only once it has settled.
    whoGate: null as Promise<void> | null,
    // How `/who` answers its nth request (from 0 since the test began): it fails, or names another account language.
    whoRequests: 0,
    whoScript: [] as { fails?: boolean, interfaceLanguage?: 'de' | 'en' }[],
    hearingMode: 'ready' as 'ready' | 'not-ready' | 'refused-on-open' | 'fails-after-capture' | 'unreachable' | 'who-fails' | 'who-not-found',
    // Whether the fake talk sends a finished line and a sound as soon as it opens, and the language it reports for each line.
    heardOnConnect: true,
    heardLanguage: 'de' as 'de' | 'en',
    media: createMediaObservation(),
  }
}

// What a test reads or sets while the fake server runs; each test file that
// imports this harness gets its own state and its own server.
export const state = {
  origin: '',
  hearingOpened: 0,
  hearingClosed: 0,
  ...createScenario(),
}

const endedByServer = new WeakSet<Duplex>()

function mimeType(pathname: string) {
  return {
    '.css': 'text/css',
    '.html': 'text/html',
    '.js': 'text/javascript',
    '.json': 'application/json',
    '.svg': 'image/svg+xml',
  }[extname(pathname)] ?? 'application/octet-stream'
}

// What `SecurityHeadersPolicy` really sends in production on the talk host,
// where a talk runs: the policy `presentator.api.talk.talk_content_security_policy`
// builds, read through this one bridge call and never hand-copied here, so
// a changed policy fails this test's own build rather than silently drifting
// from what a browser reaching the real deployment gets.
const PYTHON_SECURITY_HEADERS_SCRIPT = `
import json
from presentator.api.talk import talk_content_security_policy
print(json.dumps({"content-security-policy": talk_content_security_policy()}))
`

async function loadProductionSecurityHeaders(): Promise<Record<string, string>> {
  const { stdout } = await run('uv', ['run', 'python', '-c', PYTHON_SECURITY_HEADERS_SCRIPT], {
    cwd: repositoryRoot,
  })
  return JSON.parse(stdout) as Record<string, string>
}

export async function saveEvidence(page: Page, name: string) {
  if (!evidenceDirectory) return
  await page.screenshot({ path: join(evidenceDirectory, name), fullPage: true })
}

// A deck folder outside the repository and the toolchain that holds only the
// fixture's `slides.md`: the overlay reaches it by the addon's name, never by
// a copy.
export async function stageAddonDeck(fixtureDeck = addonFixtureDeck): Promise<string> {
  const deckDirectory = await mkdtemp(join(tmpdir(), 'presenter-addon-deck-'))
  await copyFile(fixtureDeck, join(deckDirectory, 'slides.md'))
  return deckDirectory
}

// Builds the staged deck the way the build worker does: `slidev build` run
// from the toolchain project, the deck folder staged outside it.
export async function buildStagedDeck(deckDirectory: string, outDirectory: string, base = '/') {
  await run(
    'pnpm',
    ['exec', 'slidev', 'build', join(deckDirectory, 'slides.md'), '--out', outDirectory, '--base', base],
    { cwd: slidevRoot },
  )
}

export async function buildAddonDeck(base = '/', fixtureDeck?: string): Promise<string> {
  const deckDirectory = await stageAddonDeck(fixtureDeck)
  const outDirectory = await mkdtemp(join(tmpdir(), 'presenter-addon-build-'))
  try {
    await buildStagedDeck(deckDirectory, outDirectory, base)
  } finally {
    await rm(deckDirectory, { recursive: true, force: true })
  }
  return outDirectory
}

export async function serveFile(directory: string, pathname: string, response: ServerResponse, extraHeaders = productionSecurityHeaders) {
  const requested = normalize(resolve(directory, `.${pathname}`))
  const candidate = requested.startsWith(`${directory}/`) ? requested : ''
  try {
    const info = candidate ? await stat(candidate) : null
    if (info?.isFile()) {
      response.writeHead(200, { 'content-type': mimeType(candidate), ...extraHeaders })
      response.end(await readFile(candidate))
      return
    }
  } catch {
    // The SPA fallback below owns client-side routes.
  }
  response.writeHead(200, { 'content-type': 'text/html', ...extraHeaders })
  response.end(await readFile(join(directory, 'index.html')))
}

// A page that tears down resets its upgraded socket, and the server's own
// answer to the close frame then writes to a peer that is already gone: both
// are expected and would otherwise surface as an unhandled `error` that fails
// the whole run. Any other socket error is kept for the shared `afterEach` to
// judge.
const socketErrors: Error[] = []
const peerGoneCodes = new Set(['ECONNRESET', 'EPIPE'])

function recordUnexpectedSocketErrors(socket: Duplex) {
  socket.on('error', (error: NodeJS.ErrnoException) => {
    if (!peerGoneCodes.has(error.code ?? '')) socketErrors.push(error)
  })
}

function websocketAcceptKey(key: string) {
  return createHash('sha1').update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest('base64')
}

function sendJson(response: ServerResponse, status: number, body: object) {
  response.writeHead(status, { 'content-type': 'application/json' })
  response.end(JSON.stringify(body))
}

async function listenLoopback(httpServer: Server, name: string): Promise<string> {
  await new Promise<void>((resolveListen) => httpServer.listen(0, '127.0.0.1', resolveListen))
  const address = httpServer.address()
  if (!address || typeof address === 'string') {
    throw new Error(`${name} did not bind a TCP port`)
  }
  return `http://127.0.0.1:${address.port}`
}

type TalkAddress = { deck: string | null, language: string | null }

function acceptTalkUpgrade(request: IncomingMessage, socket: Duplex): TalkAddress | null {
  const key = request.headers['sec-websocket-key']
  const url = new URL(request.url ?? '/', 'http://presenter.test')
  if (url.pathname !== '/copresenter/talk' || typeof key !== 'string') {
    socket.destroy()
    return null
  }
  socket.write(
    'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
    + `Sec-WebSocket-Accept: ${websocketAcceptKey(key)}\r\n\r\n`,
  )
  recordUnexpectedSocketErrors(socket)
  return { deck: url.searchParams.get('deck'), language: url.searchParams.get('language') }
}

type MountedDeck = { directory: string, basePath: string }

type OverlayDeckOptions = {
  basePath?: string
  alsoServing?: MountedDeck[]
  onTalk?: (address: TalkAddress) => void
  onWho?: (deck: string | null) => void
}

type OverlayDeckRouteConfig = {
  directory: string
  decks: MountedDeck[]
  onWho: (deck: string | null) => void
}

function matchMountedDeck(decks: MountedDeck[], pathname: string): { directory: string, pathname: string } | null {
  // Vite writes the base percent-encoded into scripts but raw into the HTML.
  for (const deck of decks) {
    const prefix = [deck.basePath, deck.basePath.replaceAll('%25', '%')]
      .find((base) => base && pathname.startsWith(base))
    if (prefix) return { directory: deck.directory, pathname: pathname.slice(prefix.length) || '/' }
  }
  return null
}

async function handleOverlayDeckRequest(
  request: IncomingMessage,
  response: ServerResponse,
  config: OverlayDeckRouteConfig,
) {
  const url = new URL(request.url ?? '/', 'http://presenter.test')
  if (url.pathname === '/copresenter/who') {
    config.onWho(url.searchParams.get('deck'))
    sendJson(response, 200, {
      language: 'de',
      interface_language: 'en',
      speech: { hearing: { ready: true } },
    })
    return
  }
  const matched = matchMountedDeck(config.decks, url.pathname)
  await serveFile(matched?.directory ?? config.directory, matched?.pathname ?? url.pathname, response)
}

// `closeAllConnections` does not reach an upgraded (WebSocket) connection
// (Node's own documented behaviour), so a server's `close()` never calls back
// until its tracked sockets are destroyed.
async function closeWithSockets(closing: Server, sockets: Iterable<Duplex>) {
  for (const socket of sockets) socket.destroy()
  closing.closeAllConnections()
  await new Promise<void>((resolve, reject) => closing.close((error) => (error ? reject(error) : resolve())))
}

// The minimal server the addon-deck proof needs: the static build plus
// the two routes the switch calls before it ever reaches the capture (`/who`,
// then the talk socket the capture opens). It only reports the address a talk
// was opened at, and there are no observation beacons.
// `basePath` serves the build below the folder a deck lives in.
export async function createOverlayDeckServer(
  directory: string,
  { basePath = '', alsoServing = [], onTalk = () => undefined, onWho = () => undefined }: OverlayDeckOptions = {},
) {
  const sockets = new Set<Duplex>()
  const decks: MountedDeck[] = [{ directory, basePath }, ...alsoServing]
  const deckServer = createServer((request, response) =>
    handleOverlayDeckRequest(request, response, { directory, decks, onWho }))
  deckServer.on('upgrade', (request, socket) => {
    const address = acceptTalkUpgrade(request, socket)
    if (!address) return
    onTalk(address)
    sockets.add(socket)
    socket.on('close', () => sockets.delete(socket))
  })
  const origin = await listenLoopback(deckServer, 'overlay deck server')
  return { origin, close: () => closeWithSockets(deckServer, sockets) }
}

async function handleWhoRequest(response: ServerResponse) {
  await state.whoGate
  const scripted = state.whoScript[state.whoRequests++] ?? {}
  if (state.hearingMode === 'who-not-found') {
    sendJson(response, 404, { detail: 'Not found' })
    return
  }
  if (scripted.fails || state.hearingMode === 'who-fails') {
    sendJson(response, 500, { detail: 'Co-presenter failed' })
    return
  }
  if (state.hearingMode === 'unreachable') {
    sendJson(response, 503, { detail: 'Co-presenter unavailable' })
    return
  }
  sendJson(response, 200, {
    language: state.whoLanguage,
    interface_language: scripted.interfaceLanguage ?? state.interfaceLanguage,
    speech: { hearing: { ready: state.hearingMode !== 'not-ready' } },
  })
}

const OBSERVATION_FLAGS: Record<string, keyof MediaObservation> = {
  '/observations/microphone-opened': 'microphoneOpened',
  '/observations/track-stopped': 'trackStopped',
  '/observations/playback-started': 'playbackStarted',
  '/observations/playback-paused': 'playbackPaused',
}

function handleObservationRequest(pathname: string, response: ServerResponse) {
  const flag = OBSERVATION_FLAGS[pathname]
  if (flag) state.media[flag] = true
  response.writeHead(204)
  response.end()
}

async function handleTestServerRequest(request: IncomingMessage, response: ServerResponse) {
  const url = new URL(request.url ?? '/', 'http://presenter.test')
  if (url.pathname === '/copresenter/who') {
    await handleWhoRequest(response)
    return
  }
  if (request.method === 'POST' && url.pathname.startsWith('/observations/')) {
    handleObservationRequest(url.pathname, response)
    return
  }
  await serveFile(buildDirectory, url.pathname, response)
}

// Records what the overlay sends up the socket and answers its close frame.
function trackTalkSocket(socket: Duplex, talk: number) {
  hearingSockets.add(socket)
  let closed = false
  let pending: Buffer = Buffer.alloc(0)
  socket.on('data', (data: Buffer) => {
    const { frames, rest } = takeClientFrames(Buffer.concat([pending, data]))
    pending = rest
    for (const { opcode, payload } of frames) {
      if (opcode === Opcode.TEXT) state.upFrames.push({ talk, frame: JSON.parse(payload.toString('utf8')) as UpFrame })
      // The side that closes first sends the only close frame; the other answers it.
      if (opcode !== Opcode.CLOSE) continue
      if (endedByServer.has(socket)) socket.end()
      else socket.end(closeFrame(HopClose.NORMAL))
    }
  })
  socket.on('close', () => {
    if (closed) return
    closed = true
    hearingSockets.delete(socket)
    state.hearingClosed += 1
  })
}

function writeFrame(socket: Duplex, down: DownFrame) {
  socket.write(frame(JSON.stringify(down)))
}

export function heardFrame(text: string, final = true): DownFrame {
  return { kind: 'heard', text, final, language: final ? state.heardLanguage : null }
}

export function audioFrame(id: number, text = 'The handoff slows down at review.'): AudioFrame {
  return { kind: 'audio', id, text, wav_b64: wav, ai_generated: true }
}

export function errorFrame(reason?: NonNullable<ErrorFrame['reason']>, retry_after_s?: number): ErrorFrame {
  return { kind: 'error', message: 'the answer could not be spoken', reason, retry_after_s }
}

function handleTalkUpgrade(request: IncomingMessage, socket: Duplex) {
  const address = acceptTalkUpgrade(request, socket)
  if (!address) return
  state.talkAddresses.push(address)
  trackTalkSocket(socket, ++state.hearingOpened)
  if (state.hearingMode === 'ready' && state.heardOnConnect) {
    writeFrame(socket, heardFrame('Where does the handoff slow down?'))
    writeFrame(socket, audioFrame(1))
  }
  if (state.hearingMode === 'refused-on-open') socket.write(closeFrame(HopClose.BUSY))
}

async function startServer() {
  server = createServer(handleTestServerRequest)
  server.on('upgrade', handleTalkUpgrade)
  state.origin = await listenLoopback(server, 'test server')
}

// What the overlay shows of its own state on its root: whether it is on, captures or speaks.
export async function overlayFlag(page: Page, name: 'on' | 'capturing' | 'speaking') {
  return await page.locator('.copresenter').getAttribute(`data-${name}`) === 'true'
}

// The server sends a frame to every open talk.
export function sendDown(down: DownFrame) {
  for (const socket of hearingSockets) writeFrame(socket, down)
}

// A finished line; one that is not final only shows as heard and, as on the
// real wire, names no language.
export function sendHeard(text: string, final = true) {
  sendDown(heardFrame(text, final))
}

// What the overlay sent up of one kind, in order; `talk` narrows it to one socket's.
export function sentUp<Kind extends UpFrame['kind']>(kind: Kind, talk?: number) {
  return state.upFrames
    .filter((sent) => talk === undefined || sent.talk === talk)
    .map((sent) => sent.frame)
    .filter((sent): sent is Extract<UpFrame, { kind: Kind }> => sent.kind === kind)
}

let markers = 0
// The overlay reads its frames in order, so once it shows this line it has
// handled every frame sent before.
export async function delivered(page: Page) {
  const marker = `delivered ${++markers}`
  sendHeard(marker, false)
  await page.locator('.copresenter .heard').filter({ hasText: marker }).waitFor({ state: 'visible' })
}

// How many sounds were ever started, and how many sound now: a held one is
// started and silent, a stopped one is gone.
export const soundsStarted = (page: Page) =>
  page.evaluate(() => (window as unknown as { __fakes: Fakes }).__fakes.started)
export const soundsAudible = (page: Page) =>
  page.evaluate(() => (window as unknown as { __fakes: Fakes }).__fakes.played.filter((source) => source.context.state === 'running').length)
export const endPlayback = (page: Page) =>
  page.evaluate(() => (window as unknown as { __fakes: Fakes }).__fakes.endPlayback())
export const setFakes = (page: Page, fakes: Partial<Pick<Fakes, 'microphone' | 'worklet' | 'playback' | 'audioContext'>>) =>
  page.evaluate((patch) => Object.assign((window as unknown as { __fakes: Fakes }).__fakes, patch), fakes)

// The server ends every open hearing with a close code, as it does when a
// session ends (orderly) or a hearing fails (any other code).
export function endHearings(code: number) {
  for (const socket of hearingSockets) {
    endedByServer.add(socket)
    socket.write(closeFrame(code))
  }
}

// Records every violation for the shared `afterEach` to judge: none is
// tolerated, so a page this built talk
// serves never silently drifts from what `script-src 'self'` and the rest of
// the production policy actually admit.
export async function installCspGuard(page: Page) {
  await page.exposeFunction('__reportCspViolation', (directive: string, blockedUri: string) => {
    cspViolations.push({ directive, blockedUri })
  })
  await page.addInitScript(() => {
    document.addEventListener('securitypolicyviolation', (event) => {
      const reportViolation = (window as unknown as {
        __reportCspViolation: (directive: string, blockedUri: string) => void
      }).__reportCspViolation
      // `effectiveDirective` is the spec-recommended field (CSP3): unlike the
      // legacy `violatedDirective`, it never carries the matched source list,
      // so it compares equal to a bare directive name like 'img-src'.
      reportViolation(event.effectiveDirective, event.blockedURI)
    })
  })
}

async function saveCoverage(coverage: string | null) {
  if (!coverage) return
  await mkdir(browserCoverageDirectory, { recursive: true })
  await writeFile(join(browserCoverageDirectory, `${randomUUID()}.json`), coverage)
}

function readCoverage(page: Page) {
  return page.evaluate(() => {
    const counters = (window as unknown as { __coverage__?: object }).__coverage__
    return counters ? JSON.stringify(counters) : null
  })
}

// The instrumented deck counts in `window.__coverage__`, which each page load
// starts afresh: a document reports its counters as it leaves, and the pages
// still open report theirs through `closeBrowser`. A production build has no
// counters and writes nothing.
export async function installCoverageReport(page: Page) {
  await page.exposeFunction('__reportCoverage', saveCoverage)
  await page.addInitScript(() => {
    addEventListener('pagehide', () => {
      const counters = (window as unknown as { __coverage__?: object }).__coverage__
      const report = (window as unknown as { __reportCoverage: (coverage: string) => void }).__reportCoverage
      if (counters) report(JSON.stringify(counters))
    })
  })
}

export function launchBrowser(args: string[] = []): Promise<Browser> {
  return chromium.launch({ headless: true, args })
}

// Saves the counters of every page still open, then closes the browser.
export async function closeBrowser(browser: Browser) {
  const pages = browser.contexts().flatMap((context) => context.pages())
  for (const page of pages) await saveCoverage(await readCoverage(page))
  await browser.close()
}

export async function openPresenterAt(
  base: string,
  path: string,
  width: number,
  prepare: (page: Page) => Promise<void> = async () => undefined,
  height = 900,
) {
  const browser = await launchBrowser()
  const page = await browser.newPage({ viewport: { width, height } })
  page.setDefaultTimeout(5_000)
  await installCspGuard(page)
  await installCoverageReport(page)
  await installMediaFakes(page)
  await prepare(page)
  await page.goto(`${base}${path}`, { waitUntil: 'domcontentloaded', timeout: 10_000 })
  return { browser, page }
}

// One browser context, so its pages share an origin's BroadcastChannel the way
// a presenter window and a projector window of one browser do.
export async function openRoomBrowser(colorScheme: 'light' | 'dark' = 'light', args: string[] = []) {
  const browser = await launchBrowser(args)
  const context = await browser.newContext({ colorScheme })
  return { browser, context }
}

// A room whose windows run on the page's clock: it flows like real time and a
// test moves it on with `advanceClock`.
export async function openClockedRoomBrowser(colorScheme: 'light' | 'dark' = 'light') {
  const room = await openRoomBrowser(colorScheme)
  await room.context.clock.install()
  return room
}

// Short enough that the other windows receive a heartbeat before their own
// clock runs past the expiry.
const CLOCK_STEP_MILLISECONDS = 500

// Runs the timers of every window of the context on by this long. A halted
// page never answers, so this cannot move a room while one is halted.
export async function advanceClock(context: BrowserContext, milliseconds: number) {
  for (let left = milliseconds; left > 0; left -= CLOCK_STEP_MILLISECONDS) {
    await context.clock.runFor(Math.min(left, CLOCK_STEP_MILLISECONDS))
  }
}

export async function openPageIn(
  context: BrowserContext,
  url: string,
  width: number,
  prepare: (page: Page) => Promise<void> = async () => undefined,
  height = 900,
) {
  const page = await context.newPage()
  await page.setViewportSize({ width, height })
  page.setDefaultTimeout(5_000)
  await installCspGuard(page)
  await installCoverageReport(page)
  await installMediaFakes(page)
  await prepare(page)
  await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 10_000 })
  return page
}

// Halts a page's script the way a crashed or frozen window stops: its timers
// stop and it fires no `pagehide`. (`Page.setWebLifecycleState` frozen does not
// stop a visible headless page.)
export async function freezePage(page: Page) {
  const session = await page.context().newCDPSession(page)
  await session.send('Debugger.enable')
  const paused = new Promise((resolve) => session.once('Debugger.paused', resolve))
  await session.send('Debugger.pause')
  await paused
  return async () => {
    await session.send('Debugger.resume')
    await session.send('Debugger.disable')
  }
}

export async function openPresenter(width: number, colorScheme: 'light' | 'dark' = 'light', height = 900) {
  return openPresenterAt(state.origin, '/presenter/1', width, (prepared) => prepared.emulateMedia({ colorScheme }), height)
}


// Registers the build, the fake server and the shared per-test checks in the
// test file that calls it.
export function registerOverlayHarness() {
  // A browser launch on a loaded machine outlasts vitest's 5 s default, and a timed-out test keeps running.
  vi.setConfig({ testTimeout: 30_000 })
  beforeAll(async () => {
    if (!providedBuild) {
      buildDirectory = await mkdtemp(join(tmpdir(), 'presenter-controls-'))
      await run(
        'pnpm',
        ['exec', 'slidev', 'build', join(exampleDeckDirectory, 'slides.md'), '--out', buildDirectory],
        { cwd: slidevRoot },
      )
    }
    productionSecurityHeaders = await loadProductionSecurityHeaders()
    await startServer()
  }, 60_000)

  afterAll(async () => {
    if (!providedBuild) await rm(buildDirectory, { recursive: true, force: true })
    await closeWithSockets(server, hearingSockets)
  })

  beforeEach(() => {
    cspViolations = []
    socketErrors.length = 0
    Object.assign(state, createScenario())
  })

  afterEach(() => {
    expect(cspViolations).toEqual([])
    expect(socketErrors).toEqual([])
  })
}
