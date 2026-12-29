// The microphone and its one hearing connection: open, reopen after a restart,
// end, and hand each message over.
import { HopClose, startCapture, type Capture, type CaptureEnd } from 'overnightworks-speech-browser'
// `no-inline`: the file is under Vite's inline limit, and a `data:` URL would
// break the production CSP.
import WORKLET_URL from 'overnightworks-speech-browser/capture-worklet.js?url&no-inline'
import { ref } from 'vue'

import type { Language } from '../words'
import { COPRESENTER } from './who'

// WebSocket close code 1012: the server is restarting and another one serves.
const SERVICE_RESTART = 1012

export type Transcript = { text: string, final: boolean, language?: Language, traceparent?: string }

// Whose hearing it is, and what it is told.
export type Listener = {
  language: Language
  // False once the switch went off or on again; a connection then says nothing.
  isActive: () => boolean
  heard: (transcript: Transcript) => void
  // The server closed the hearing in order.
  closed: () => void
  lost: () => void
}

// Echo cancellation and noise suppression stay on as a second layer and are not
// relied on: the room's speakers are not the browser's loopback. The transcript
// filter isEcho of the asking path is the first layer.
function openMicrophone() {
  return navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
  })
}

function captureFor(stream: MediaStream, listener: Listener) {
  return startCapture({
    stream,
    // `http:` becomes `ws:`, `https:` becomes `wss:`.
    hopUrl: `${window.location.origin.replace(/^http/, 'ws')}${COPRESENTER}/hear?language=${listener.language}`,
    workletUrl: WORKLET_URL,
    // The capture hands over no message after it ends, and the server sends
    // each transcript as a JSON text message.
    onMessage: (data) => listener.heard(JSON.parse(String(data)) as Transcript),
  })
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

  // One hearing connection on the microphone the switch holds. The same URL
  // serves a reconnect, which the platform routes to any ready pod.
  async function open(stream: MediaStream, listener: Listener) {
    const running = captureFor(stream, listener)
    capture = running
    void running.ended.then((end) => ended(end, stream, listener))
    if (await running.started === 'streaming' && listener.isActive() && capture === running) {
      capturing.value = true
    }
  }

  // The one place that says what a lost hearing shows: nothing for the server's
  // orderly close, nothing but a new connection for a pod that restarts (the
  // sentence being heard is lost), "No hearing" for every other end.
  function ended(end: CaptureEnd, stream: MediaStream, listener: Listener) {
    if (!listener.isActive()) return
    if (end.kind === 'socket' && end.code === SERVICE_RESTART) {
      capturing.value = false
      void open(stream, listener)
    } else if (end.kind === 'hop' && end.close === HopClose.NORMAL) listener.closed()
    else listener.lost()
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

  return { capturing, start, release }
}
