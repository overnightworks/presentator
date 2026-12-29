"""The co-presenter's talk socket: the model hears the whole talk and may answer.

The socket carries the person's microphone up with the browser's own messages and
the model's sound down. Every frame down goes through one queue, so frames never
interleave and the model's loop can send one without waiting.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import deque
from contextlib import suppress
from copy import replace
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, assert_never, cast

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from logline import StepTimer
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketState

from presentator.api.copresenter import (
    POLICY_VIOLATION,
    SERVICE_RESTART,
    SILENT_ANSWER,
    AnswerFailure,
    AnswerRefusal,
    SessionGuard,
    finish_tasks,
    observe_session_end,
    serve_hearing,
)
from presentator.api.copresenter_talk_frames import (
    ErrorFrame,
    HeardFrame,
    PausedFrame,
    PlayedFrame,
    ShownFrame,
    read_up_frame,
)
from presentator.api.copresenter_talk_sounds import TalkSounds
from presentator.api.session_api import language_of
from presentator.application.copresenter import Hearing, TalkStart
from presentator.contracts.copresenter import (
    AnswerStopReason,
    DecisionBegan,
    DecisionEnd,
    DecisionEnded,
    DecisionStopped,
    EchoDropped,
    HeardInTalk,
    HearingTranscript,
    HoldBegan,
    HoldEnded,
    HoldEnding,
    ShownSlide,
    TalkEvent,
    UnreadableTalkMessageError,
    VoiceChanged,
    stop_reason_of,
)
from presentator.contracts.words import Language

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from presentator.api.copresenter import Admission, CoPresenterSurface, SignedIn
    from presentator.api.copresenter_talk_frames import DownFrame
    from presentator.contracts.copresenter import (
        AskedDeck,
        CoPresenterUnavailableError,
        SpeechTokenSource,
    )

_log = logging.getLogger(__name__)
_TALK_PATH: Final = "/copresenter/talk"
_QUERY_KEYS: Final = frozenset({"deck", "language"})


class _DownFrames:
    """Every frame to the browser, in the order it was queued; one task sends them."""

    def __init__(self, socket: WebSocket) -> None:
        self._socket = socket
        self._queue = asyncio.Queue[dict[str, object]]()

    def send(self, frame: DownFrame) -> None:
        self._queue.put_nowait(frame.model_dump(mode="json"))

    async def drained(self) -> None:
        await self._queue.join()

    async def send_all(self) -> None:
        """Send each queued frame; a socket that is gone drops them."""
        while True:
            frame = await self._queue.get()
            with suppress(WebSocketDisconnect, RuntimeError):
                await self._socket.send_json(frame)
            self._queue.task_done()


class _TalkBrowser:
    """The browser's socket as the talk's hearing reads and closes it.

    A refused sign-in's frame is on the wire before the close; an outage and an
    ended session send none.
    """

    def __init__(self, socket: WebSocket, down: _DownFrames) -> None:
        self._socket = socket
        self._down = down
        self._refused = False

    async def receive(self) -> Mapping[str, object]:
        return await self._socket.receive()

    def token_read_failed(self, unavailable: CoPresenterUnavailableError) -> None:
        """Queue a refused sign-in's frame; the close waits for it, not the read."""
        reason = stop_reason_of(unavailable)
        if reason is AnswerStopReason.SIGN_IN_AGAIN:
            self._down.send(ErrorFrame(reason=reason))
            self._refused = True

    async def close(self, code: int) -> None:
        if self._refused:
            await self._down.drained()
            # A send that found the browser gone has closed the socket already, and
            # a second close would raise as a fault rather than as a leave.
            if self._socket.application_state is WebSocketState.DISCONNECTED:
                return
        await self._socket.close(code)


class _TalkHearing:
    """What the talk hears, and the slide the deck shows now.

    Finished lines and changes of the voice keep their order, so a line comes
    before the change that drops its voice. A slide the browser shows overwrites
    the one not yet read, so a browser that shows slides without pause never
    grows it.
    """

    def __init__(self) -> None:
        self._heard = deque[HearingTranscript | VoiceChanged]()
        self._slide: int | None = None
        self._ended = False
        self._draining = False
        self._moved = asyncio.Event()

    def hear(self, heard: HearingTranscript | VoiceChanged) -> None:
        if self._draining:
            return
        self._heard.append(heard)
        self._moved.set()

    def show(self, number: int) -> None:
        self._slide = number
        self._moved.set()

    def drain(self) -> None:
        """Yield no line and no voice from now on, but the end of the voice.

        What is unread is dropped and what comes is ignored. The voice ends, so a
        hold that waits for it goes on and its answer can finish.
        """
        self._heard.clear()
        self.hear(VoiceChanged(voices=()))
        self._draining = True

    def end(self) -> None:
        self._ended = True
        self._moved.set()

    def __aiter__(self) -> _TalkHearing:
        return self

    async def __anext__(self) -> HeardInTalk:
        while True:
            if self._slide is not None:
                number, self._slide = self._slide, None
                return ShownSlide(number=number)
            if self._heard:
                return self._heard.popleft()
            if self._ended:
                raise StopAsyncIteration
            self._moved.clear()
            await self._moved.wait()


class _Cut(StrEnum):
    """How the end of the talk cut a decision still open."""

    CANCELLED = "cancelled"
    SESSION_ENDED = "session_ended"


@dataclass(slots=True)
class _OpenDecision:
    step: StepTimer
    trace: contextvars.Context
    error_sent: bool = False


class _Decisions:
    """The `answer.ended` line of each answer and the `hold.ended` line of each hold.

    Both are written in the trace of the line that woke the answer.
    """

    def __init__(self, down: _DownFrames) -> None:
        self._down = down
        self._open: _OpenDecision | None = None
        self._hold: StepTimer | None = None
        self._idle = asyncio.Event()
        self._idle.set()

    async def idle(self) -> None:
        """Return once no decision is open."""
        await self._idle.wait()

    def __call__(self, event: TalkEvent) -> None:
        match event:
            case DecisionBegan():
                self._open = _OpenDecision(
                    StepTimer("answer.ended", _log), contextvars.copy_context()
                )
                self._idle.clear()
            case DecisionStopped():
                self._stopped(event)
            case DecisionEnded():
                self._ended(event)
            case EchoDropped():
                _log.info("echo.dropped")
            case HoldBegan():
                self._hold = self._decision().trace.run(StepTimer, "hold.ended", _log)
            case HoldEnded():
                self._end_hold(event.ending)
            case _:
                assert_never(event)

    def first_output(self) -> None:
        """Mark the first sound of the decision that is open."""
        self._decision().step.first_output()

    def cut(self, how: _Cut) -> None:
        """End the decision the talk's end cut, in the trace it began in."""
        if self._open is None:
            return
        self._end_hold(HoldEnding.CUT)
        decision, self._open = self._open, None
        self._idle.set()
        decision.trace.run(_end_cut, decision.step, how)

    def failed(self, error: BaseException) -> None:
        """End the decision the loop's failure cut; the line carries its type."""
        if self._open is None:
            return
        self._end_hold(HoldEnding.CUT)
        decision, self._open = self._open, None
        self._idle.set()
        decision.trace.run(_end_failed, decision.step, error)

    def _end_hold(self, ending: HoldEnding) -> None:
        """End the hold that stands, if one does, in the trace of its answer."""
        step, self._hold = self._hold, None
        if step is not None:
            self._decision().trace.run(_end_held, step, ending)

    def _decision(self) -> _OpenDecision:
        # The loop reports a decision's start before anything else of it.
        return cast("_OpenDecision", self._open)

    def _ended(self, event: DecisionEnded) -> None:
        step = self._decision().step
        match event.how:
            case DecisionEnd.SILENT:
                step.reason(SILENT_ANSWER)
                step.end()
            case DecisionEnd.UNSPOKEN:
                _mark_stopped(step, event.reason, AnswerFailure.UNSPOKEN)
                self._send_error(ErrorFrame(reason=event.reason))
                step.end()
            case DecisionEnd.SPOKE | DecisionEnd.NOTHING:
                step.end()
            case _:
                assert_never(event.how)
        self._open = None
        self._idle.set()

    def _stopped(self, event: DecisionStopped) -> None:
        _mark_stopped(self._decision().step, event.reason, AnswerFailure.UNAVAILABLE)
        self._send_error(
            ErrorFrame(reason=event.reason, retry_after_s=event.retry_after_s)
        )

    def _send_error(self, frame: ErrorFrame) -> None:
        """Send the open decision's one error frame; a later one of it is dropped."""
        decision = self._decision()
        if not decision.error_sent:
            decision.error_sent = True
            self._down.send(frame)


def _mark_stopped(
    step: StepTimer, reason: AnswerStopReason | None, failure: AnswerFailure
) -> None:
    """Mark a line refused for the named reason, or failed where none is named."""
    if reason is None:
        step.fail(failure)
        step.handled()
    else:
        step.refuse(reason.name.lower())


def _end_held(step: StepTimer, ending: HoldEnding) -> None:
    step.add(ending=ending.value)
    step.end()


def _end_cut(step: StepTimer, how: _Cut) -> None:
    match how:
        case _Cut.CANCELLED:
            step.end_cancelled()
        case _Cut.SESSION_ENDED:
            step.refuse(AnswerRefusal.SESSION_ENDED)
            step.end()
        case _:
            assert_never(how)


def _end_failed(step: StepTimer, error: BaseException) -> None:
    step.fail(AnswerFailure.UNEXPECTED)
    # The block's exit is what writes the error's type on the line.
    step.__exit__(type(error), error, error.__traceback__)


def _handler_of(browser: TalkSounds, hearing: _TalkHearing) -> Callable[[str], None]:
    def handle(text: str) -> None:
        frame = read_up_frame(text)
        match frame:
            case PlayedFrame():
                browser.played(frame.id, frame.end)
            case PausedFrame():
                browser.paused(frame.id, frame.at_ms)
            case ShownFrame():
                hearing.show(frame.slide)
            case _:
                assert_never(frame)

    return handle


def add_copresenter_talk_route(
    app: FastAPI,
    *,
    surface: CoPresenterSurface,
    admission: Admission,
) -> None:
    """Add the talk socket, which the model answers on, to the talk host."""
    guard = SessionGuard(admission=admission, delay=surface.delay)
    app.add_api_websocket_route(_TALK_PATH, _talk_route(surface, admission, guard))


def _talk_route(
    surface: CoPresenterSurface,
    admission: Admission,
    guard: SessionGuard,
) -> Callable[[WebSocket, str, str], Awaitable[None]]:
    async def _talk(socket: WebSocket, deck: str, language: str) -> None:
        if (
            socket.headers.get("origin") != surface.browser_origin
            or not _QUERY_KEYS.issuperset(socket.query_params)
            or any(len(socket.query_params.getlist(key)) > 1 for key in _QUERY_KEYS)
        ):
            await socket.close(code=POLICY_VIOLATION)
            return
        connection = admission(socket)
        if connection is None:
            await socket.close(code=POLICY_VIOLATION)
            return
        await socket.accept()
        if surface.stopping():
            await socket.close(code=SERVICE_RESTART)
            return
        asked = await run_in_threadpool(
            surface.use.asked_deck, deck, viewer=connection.user_id
        )
        if asked is None:
            await socket.close(code=POLICY_VIOLATION)
            return
        down = _DownFrames(socket)
        await _talk_lease(
            _Talk(
                socket=socket,
                down=down,
                browser=_TalkBrowser(socket, down),
                asked=asked,
                connection=connection,
                language=language,
                controls_language=language_of(socket),
            ),
            surface=surface,
            guard=guard,
        )

    return _talk


@dataclass(frozen=True, slots=True, kw_only=True)
class _Talk:
    """A talk that passed admission: its socket, deck, person and languages."""

    socket: WebSocket
    down: _DownFrames
    browser: _TalkBrowser
    asked: AskedDeck
    connection: SignedIn
    language: str
    controls_language: Language


async def _talk_lease(
    talk: _Talk,
    *,
    surface: CoPresenterSurface,
    guard: SessionGuard,
) -> None:
    async def talking(
        tokens: SpeechTokenSource, session_watch: asyncio.Task[None]
    ) -> None:
        await _talking(
            talk,
            tokens,
            surface=surface,
            guard=guard,
            session_watch=session_watch,
        )

    sender = asyncio.create_task(talk.down.send_all())
    try:
        await serve_hearing(
            talk.socket,
            session_id=talk.connection.session_id,
            use=replace(
                surface.use,
                token_read_failed=talk.browser.token_read_failed,
                refused_on=talk.browser,
            ),
            guard=guard,
            serve=talking,
        )
    finally:
        await finish_tasks((sender,))


def _heard_by(
    down: _DownFrames, hearing: _TalkHearing
) -> Callable[[HearingTranscript], Awaitable[None]]:
    async def heard(transcript: HearingTranscript) -> None:
        down.send(
            HeardFrame(
                text=transcript.text,
                final=transcript.final,
                language=transcript.language,
            )
        )
        if transcript.final:
            hearing.hear(transcript)

    return heard


def _relay_task(surface: CoPresenterSurface, hearing: Hearing) -> asyncio.Task[None]:
    """Start the relay that hears the browser through the speech service."""
    return asyncio.create_task(surface.use.relay_hearing(hearing))


def _talk_task(
    talk: _Talk,
    surface: CoPresenterSurface,
    browser: TalkSounds,
    hearing: _TalkHearing,
    decisions: _Decisions,
) -> asyncio.Task[None]:
    """Start the loop that decides each answer of `talk`."""
    return asyncio.create_task(
        surface.use.talk(
            TalkStart(
                asked=talk.asked,
                session_id=talk.connection.session_id,
                subject=talk.connection.user_id,
                role=talk.connection.person.role,
                controls_language=talk.controls_language,
                limiter=surface.limiter,
                browser=browser,
                hearing=hearing,
                report=decisions,
            )
        )
    )


async def _talking(
    talk: _Talk,
    tokens: SpeechTokenSource,
    *,
    surface: CoPresenterSurface,
    guard: SessionGuard,
    session_watch: asyncio.Task[None],
) -> None:
    """Hear and answer until the talk ends; a session end or pod stop, in order."""
    socket = talk.socket
    down = talk.down
    hearing = _TalkHearing()
    decisions = _Decisions(down)
    browser = TalkSounds(
        down.send, decisions.first_output, delay=surface.delay, moved=hearing.show
    )
    ended = asyncio.Event()
    relay = _relay_task(
        surface,
        Hearing(
            browser=talk.browser,
            language=talk.language,
            tokens=tokens,
            ended=ended,
            heard=_heard_by(down, hearing),
            text=_handler_of(browser, hearing),
            voice=hearing.hear,
        ),
    )
    talking = _talk_task(talk, surface, browser, hearing, decisions)
    drain = asyncio.create_task(_drained(surface, guard, hearing, decisions))
    with surface.open_talks.open():
        try:
            await asyncio.wait(
                {relay, talking, session_watch, drain},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if session_watch.done():
                await _session_ended(
                    _TalkTasks(
                        session_watch=session_watch, talking=talking, relay=relay
                    ),
                    decisions,
                    down=down,
                    ended=ended,
                )
            elif relay.done():
                await _relay_ended(socket, relay, talking, hearing, decisions)
            elif talking.done():
                await _loop_ended(talking, relay, decisions)
            else:
                await _drain_ended(socket, talking, relay, decisions, down=down)
        finally:
            await finish_tasks((talking, relay, drain))
            # Whatever ended the talk, end the decision still open, cancelled; a
            # path that already cut it leaves nothing open.
            decisions.cut(_Cut.CANCELLED)


async def _drained(
    surface: CoPresenterSurface,
    guard: SessionGuard,
    hearing: _TalkHearing,
    decisions: _Decisions,
) -> None:
    """Return once the stop has begun and no decision runs, or at the drain's limit."""
    while not surface.stopping():
        await guard.wait()
    hearing.drain()
    limit = asyncio.create_task(_limit_passed(surface))
    idle = asyncio.create_task(decisions.idle())
    try:
        await asyncio.wait({limit, idle}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        await finish_tasks((limit, idle))


@dataclass(frozen=True, slots=True, kw_only=True)
class _TalkTasks:
    """The tasks of one talk: the session watch, the model's loop and the hearing."""

    session_watch: asyncio.Task[None]
    talking: asyncio.Task[None]
    relay: asyncio.Task[None]


async def _session_ended(
    tasks: _TalkTasks,
    decisions: _Decisions,
    *,
    down: _DownFrames,
    ended: asyncio.Event,
) -> None:
    """The session ended: stop the model, tell the browser, let the hop close."""
    observe_session_end(tasks.session_watch)
    await _cut_talk(tasks.talking, decisions, _Cut.SESSION_ENDED)
    down.send(ErrorFrame(reason=AnswerStopReason.SESSION_ENDED))
    await down.drained()
    ended.set()
    await tasks.relay


async def _limit_passed(surface: CoPresenterSurface) -> None:
    await surface.delay(surface.drain_seconds)


async def _drain_ended(
    socket: WebSocket,
    talking: asyncio.Task[None],
    relay: asyncio.Task[None],
    decisions: _Decisions,
    *,
    down: _DownFrames,
) -> None:
    """The pod's stop has drained: cut a decision past its limit, then close 1012."""
    await _cut_talk(talking, decisions, _Cut.CANCELLED)
    # The hearing ends cancelled, not as a browser that left, before the close.
    await finish_tasks((relay,))
    await down.drained()
    await socket.close(code=SERVICE_RESTART)


async def _cut_talk(
    talking: asyncio.Task[None], decisions: _Decisions, how: _Cut
) -> None:
    """End the model's loop now, with the lease free, and the decision it cut."""
    talking.cancel()
    await asyncio.wait({talking})
    decisions.cut(how)


async def _relay_ended(
    socket: WebSocket,
    relay: asyncio.Task[None],
    talking: asyncio.Task[None],
    hearing: _TalkHearing,
    decisions: _Decisions,
) -> None:
    """The hearing is over: the service closed, the browser left or it broke a rule."""
    try:
        await relay
    except UnreadableTalkMessageError:
        await _cut_talk(talking, decisions, _Cut.CANCELLED)
        await socket.close(code=POLICY_VIOLATION)
        return
    hearing.end()
    await talking


async def _loop_ended(
    talking: asyncio.Task[None], relay: asyncio.Task[None], decisions: _Decisions
) -> None:
    """The model's loop ended before the hearing did: it raised."""
    # The loop raised: that is why it ended before the hearing did.
    decisions.failed(cast("BaseException", talking.exception()))
    await finish_tasks((relay,))
    talking.result()
