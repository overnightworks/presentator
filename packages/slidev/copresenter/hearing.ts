// The microphone and its one talk socket: open, reopen after a restart, end,
// and hand each frame over with the way back up the socket that brought it.
import { HopClose, startCapture, type Capture, type CaptureEnd } from 'overnightworks-speech-browser'
// `no-inline`: the file is under Vite's inline limit, and a `data:` URL would
// break the production CSP.
import WORKLET_URL from 'overnightworks-speech-browser/capture-worklet.js?url&no-inline'
import { ref } from 'vue'

import type { Language } from '../words'
import type { Report } from './answer-sound'
import type { components } from './talk-frames'
import { COPRESENTER } from './who'

// WebSocket close code 1012: the server is restarting and another one serves.
const SERVICE_RESTART = 1012

type Frames = components['schemas']

// Whose talk it is, and what it is told.
export type Listener = {
  deck: string
  language: Language
  // False once the switch went off or on again; a connection then says nothing.
  isActive: () => boolean
  // The talk streams, at first and after each reopening.
  streaming: () => void
  received: (frame: Frames['DownFrame'], report: Report) => void
  // The server restarts: what this socket sent is over, and another one opens.
  restarting: () => void
  // The server closed the talk in order.
  closed: () => void
  lost: () => void
}

// Echo cancellation and noise suppression stay on: nothing else on this page
// keeps the co-presenter's own voice out of what is heard.
function openMicrophone() {
  return navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
  })
}

// Says nothing once the capture has ended, so a frame never goes up another socket.
function sendUp(capture: Capture, frame: Frames['UpFrame']) {
  capture.send(JSON.stringify(frame))
}

function captureFor(stream: MediaStream, listener: Listener) {
  const running: Capture = startCapture({
    stream,
    // `http:` becomes `ws:`, `https:` becomes `wss:`.
    hopUrl: `${window.location.origin.replace(/^http/, 'ws')}${COPRESENTER}/talk?deck=${encodeURIComponent(listener.deck)}&language=${listener.language}`,
    workletUrl: WORKLET_URL,
    // The capture hands over no message after it ends, and the server sends
    // each frame as a JSON text message.
    onMessage: (data) => listener.received(
      JSON.parse(String(data)) as Frames['DownFrame'],
      (frame) => sendUp(running, frame),
    ),
  })
  return running
}

export function useHearing() {
  // The capture is streaming the microphone, which the room can observe.
  const capturing = ref(false)
  let mediaStream: MediaStream | null = null
  let capture: Capture | null = null

  async function start(listener: Listener) {
    try {
      const stream = await openMicrophone()
      if (!listener.isActive()) {
        stopStream(stream)
        return
      }
      mediaStream = stream
      await open(stream, listener)
    } catch {
      if (listener.isActive()) listener.lost()
    }
  }

  // One talk connection on the microphone the switch holds. The same URL
  // serves a reconnect, which the platform routes to any ready pod.
  async function open(stream: MediaStream, listener: Listener) {
    const running = captureFor(stream, listener)
    capture = running
    void running.ended.then((end) => ended(end, stream, listener))
    if (await running.started === 'streaming' && listener.isActive() && capture === running) {
      capturing.value = true
      listener.streaming()
    }
  }

  // The one place that says what a lost talk shows: nothing for the server's
  // orderly close, nothing but a new connection for a pod that restarts (the
  // sentence being heard is lost), "No hearing" for every other end.
  function ended(end: CaptureEnd, stream: MediaStream, listener: Listener) {
    if (!listener.isActive()) return
    if (end.kind === 'socket' && end.code === SERVICE_RESTART) {
      capturing.value = false
      listener.restarting()
      void open(stream, listener)
    } else if (end.kind === 'hop' && end.close === HopClose.NORMAL) listener.closed()
    else listener.lost()
  }

  // Sends a frame up the talk that is open now.
  function send(frame: Frames['UpFrame']) {
    if (capture) sendUp(capture, frame)
  }

  function stopStream(stream: MediaStream) {
    if (mediaStream === stream) mediaStream = null
    for (const track of stream.getTracks()) track.stop()
  }

  function release() {
    capturing.value = false
    if (capture) {
      capture.stop()
      capture = null
    }
    if (mediaStream) stopStream(mediaStream)
  }

  return { capturing, start, send, release }
}
