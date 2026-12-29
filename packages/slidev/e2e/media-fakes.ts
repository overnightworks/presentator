import type { Page } from 'playwright-chromium'

// What the fake microphone and speaker report back to the test.
export type MediaObservation = {
  microphoneOpened: boolean
  trackStopped: boolean
  playbackStarted: boolean
  playbackPaused: boolean
}

export function createMediaObservation(): MediaObservation {
  return {
    microphoneOpened: false,
    trackStopped: false,
    playbackStarted: false,
    playbackPaused: false,
  }
}

// What a test sets on the page before it switches the AI on.
export type Fakes = {
  microphone: 'ready' | 'pending' | 'denied'
  worklet: 'ready' | 'failing'
  playback: 'resolve' | 'pending' | 'rejected' | 'on-cue'
  // Whether the browser lets the page create an AudioContext from now on, and
  // whether one created `blocked` may start.
  audioContext: 'ready' | 'refused' | 'blocked'
  // The sources started and not stopped; one sounds while its context runs.
  played: { onended: (() => void) | null, context: { state: string } }[]
  // How many sources were ever started.
  started: number
  // Lets the decode that waits on cue finish, or fail.
  releaseDecode: () => void
  failDecode: () => void
  releaseMicrophone: () => void
  endPlayback: () => void
  report: (event: string) => void
}

type PlaybackMethods = Pick<AudioContext, 'decodeAudioData' | 'createBufferSource'>
type GraphMethods = Pick<AudioContext, 'createMediaStreamSource' | 'createGain' | 'createConstantSource'>

// The fakes are installed as separate init scripts, which run in order and share
// the page's `__fakes`, so each browser-side function stays small.
export async function installMediaFakes(page: Page) {
  await page.addInitScript(installControls)
  await page.addInitScript(installMicrophone)
  await page.addInitScript(installPlayback)
  await page.addInitScript(installAudioGraph)
  await page.addInitScript(installAudioContext)
  await page.addInitScript(installSpeechRecognition)
}

function installControls() {
  const fakes: Fakes = {
    microphone: 'ready',
    worklet: 'ready',
    playback: 'resolve',
    audioContext: 'ready',
    played: [],
    started: 0,
    releaseDecode: () => {},
    failDecode: () => {},
    releaseMicrophone: () => {},
    endPlayback: () => fakes.played.splice(0).forEach((source) => source.onended?.()),
    report: (event) => {
      navigator.sendBeacon(`/observations/${event}`)
    },
  }
  Object.assign(window, { __fakes: fakes })
}

function installMicrophone() {
  const fakes = (window as unknown as { __fakes: Fakes }).__fakes
  const newTrack = () => ({
    readyState: 'live',
    addEventListener() {},
    removeEventListener() {},
    stop() {
      this.readyState = 'ended'
      fakes.report('track-stopped')
    },
  })
  const microphones = window as unknown as { __microphonesRequested: number }
  microphones.__microphonesRequested = 0
  Object.defineProperty(navigator, 'mediaDevices', {
    value: {
      getUserMedia: async () => {
        microphones.__microphonesRequested += 1
        if (fakes.microphone === 'denied') throw new DOMException('denied', 'NotAllowedError')
        if (fakes.microphone === 'pending') {
          await new Promise<void>((release) => { fakes.releaseMicrophone = release })
        }
        fakes.report('microphone-opened')
        const track = newTrack()
        return { getTracks: () => [track], getAudioTracks: () => [track] }
      },
    },
    configurable: true,
  })
}

// The decode and playback methods of the fake AudioContext, published as `__fakePlayback`.
function installPlayback() {
  const fakes = (window as unknown as { __fakes: Fakes }).__fakes
  const undecodable = () => new DOMException('undecodable', 'EncodingError')
  const methods = {
    decodeAudioData() {
      if (fakes.playback === 'pending') return new Promise<object>(() => undefined)
      if (fakes.playback === 'rejected') return Promise.reject(undecodable())
      if (fakes.playback === 'on-cue') {
        return new Promise<object>((resolve, reject) => {
          fakes.releaseDecode = () => resolve({ duration: 1 })
          fakes.failDecode = () => reject(undecodable())
        })
      }
      return Promise.resolve({ duration: 1 })
    },
    createBufferSource(this: { state: string }) {
      const source = {
        context: this,
        onended: null as (() => void) | null,
        connect: () => undefined,
        start() {
          fakes.started += 1
          fakes.played.push(source)
          fakes.report('playback-started')
        },
        stop() {
          const index = fakes.played.indexOf(source)
          if (index >= 0) fakes.played.splice(index, 1)
          fakes.report('playback-paused')
          // A stopped AudioBufferSourceNode fires `ended`, which the player waits for.
          queueMicrotask(() => source.onended?.())
        },
      }
      return source
    },
  }
  Object.assign(window, { __fakePlayback: methods })
}

// The nodes of the capture's media graph: the context's methods, published as
// `__fakeGraph`, and the stream and worklet node the capture builds itself.
function installAudioGraph() {
  const methods = {
    createMediaStreamSource() { return { connect: () => undefined, disconnect: () => undefined } },
    createGain() {
      const gain = {
        value: 1,
        cancelScheduledValues: () => gain,
        setValueAtTime: () => gain,
        linearRampToValueAtTime: () => gain,
      }
      return { gain, connect: () => undefined }
    },
    createConstantSource() { return { offset: { value: 0 }, connect: () => undefined, start: () => undefined } },
  }
  Object.assign(window, { __fakeGraph: methods })
  window.MediaStream = class {} as unknown as typeof MediaStream
  window.AudioWorkletNode = class {
    port = { onmessage: null }
    disconnect() {}
  } as unknown as typeof AudioWorkletNode
}

function installAudioContext() {
  const fakes = (window as unknown as { __fakes: Fakes }).__fakes
  const playback = (window as unknown as { __fakePlayback: PlaybackMethods }).__fakePlayback
  const graph = (window as unknown as { __fakeGraph: GraphMethods }).__fakeGraph
  const RealAudioContext = window.AudioContext
  const contextOrigin = performance.now()
  class FakeContext {
    constructor() {
      if (fakes.audioContext === 'refused') throw new DOMException('no audio output', 'NotSupportedError')
      if (fakes.audioContext === 'blocked') void this.suspend()
    }
    state = 'running'
    sampleRate = 48000
    baseLatency = 0
    suspendedAt: number | null = null
    suspendedMilliseconds = 0
    // The clock stands while the context is suspended, as a real one does.
    get currentTime() {
      return ((this.suspendedAt ?? performance.now()) - contextOrigin - this.suspendedMilliseconds) / 1000
    }
    suspend() {
      this.suspendedAt ??= performance.now()
      this.state = 'suspended'
      return Promise.resolve()
    }
    resume() {
      if (fakes.audioContext === 'blocked') return Promise.reject(new DOMException('may not start', 'NotAllowedError'))
      if (this.suspendedAt !== null) this.suspendedMilliseconds += performance.now() - this.suspendedAt
      this.suspendedAt = null
      this.state = 'running'
      return Promise.resolve()
    }
    audioWorklet = {
      // Real, not faked: this is the one call the page's own CSP governs
      // (`script-src 'self'`), so delegating to a real, unconnected
      // `AudioContext`'s real `audioWorklet` proves the same-origin URL the
      // component names actually loads under that policy. Everything past
      // this point stays fake, because the component's own media graph
      // never has to be real for these tests to drive it.
      addModule: (moduleUrl: string) => (fakes.worklet === 'failing'
        ? Promise.reject(new Error('worklet failed to load'))
        : new RealAudioContext().audioWorklet.addModule(moduleUrl)),
    }
    destination = {}
    createMediaStreamSource = graph.createMediaStreamSource
    createGain = graph.createGain
    createConstantSource = graph.createConstantSource
    decodeAudioData = playback.decodeAudioData
    createBufferSource = playback.createBufferSource
    addEventListener() {}
    removeEventListener() {}
    close() { return Promise.resolve() }
  }
  window.AudioContext = FakeContext as unknown as typeof AudioContext
}

function installSpeechRecognition() {
  const counter = window as unknown as { __speechRecognitionsBuilt: number }
  counter.__speechRecognitionsBuilt = 0
  class CountedSpeechRecognition {
    constructor() { counter.__speechRecognitionsBuilt += 1 }
    start() {}
    stop() {}
  }
  Object.assign(window, {
    SpeechRecognition: CountedSpeechRecognition,
    webkitSpeechRecognition: CountedSpeechRecognition,
  })
}
