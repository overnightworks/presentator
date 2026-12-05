"""Authenticated browser routes for the private co-presenter."""

from __future__ import annotations

import asyncio
import json
import logging
from base64 import b64encode
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
)
from contextlib import AsyncExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol, assert_never

import anyio
from fastapi import APIRouter, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from logline import StepTimer
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from starlette.responses import Response

from presentator.api.failure_frames import failure_frames
from presentator.api.health import never_stopping
from presentator.api.session_api import language_of
from presentator.application.copresenter import Hearing
from presentator.application.spoken_answer import spoken_language
from presentator.contracts.copresenter import (
    TALK_DRAIN_SECONDS,
    AccessRefusal,
    AnswerEvent,
    AnswerStopReason,
    AnswerText,
    AskedDeck,
    Audio,
    BudgetSpentError,
    CoPresenterUnavailableError,
    Done,
    GatewayBusyError,
    HearingTranscript,
    NotEnabledError,
    Question,
    RetryAfter,
    Sentence,
    ShowSlide,
    SpeechTokenSource,
)
from presentator.contracts.decks import MAXIMUM_NAME_BYTES
from presentator.contracts.words import SOURCE_LANGUAGE, Language

if TYPE_CHECKING:
    from webauth.ports import SessionRecordStore

    from presentator.application.copresenter import (
        AskLimiter,
        AskTicket,
        CoPresenterUse,
        PreparedAsk,
    )
    from presentator.contracts.models import Role, User

CHECK_INTERVAL_SECONDS: Final = 0.5
POLICY_VIOLATION: Final = 1008
INTERNAL_ERROR: Final = 1011
SERVICE_RESTART: Final = 1012
GENERIC_ANSWER_FAILURE: Final = "the answer could not be spoken"
MAX_SAID_LENGTH: Final = 2_000

_log = logging.getLogger(__name__)


# The `reason` of an `answer.ended` line that is ok because the model kept silent.
SILENT_ANSWER: Final = "silent"


class AnswerFailure(StrEnum):
    """Why an `answer.ended` line is failed: the closed set of its `reason` codes.

    The hop that failed (the token, the speech call) wrote its own line, an error
    line unless it was a busy or cancelled step; this one carries only how the
    answer ended.
    """

    UNAVAILABLE = "unavailable"
    DEADLINE = "deadline"
    UNEXPECTED = "unexpected"
    UNSPOKEN = "unspoken"


class AnswerRefusal(StrEnum):
    """Why an `answer.ended` line is refused after the answer began."""

    SESSION_ENDED = "session_ended"


class SignedIn(Protocol):
    """The admission fact operation watchers retain."""

    @property
    def session_id(self) -> str:
        """The authoritative session id retained by an operation."""
        ...

    @property
    def user_id(self) -> str:
        """The account the session belongs to."""
        ...

    @property
    def person(self) -> User:
        """The account record the session belongs to."""
        ...


Admission = Callable[[HTTPConnection], SignedIn | None]
Delay = Callable[[float], Awaitable[None]]


class OpenTalks:
    """The talks open on this pod; a stop waits here until each has closed."""

    def __init__(self) -> None:
        """Start with no talk open."""
        self._open = set[asyncio.Event]()

    @contextmanager
    def open(self) -> Generator[None]:
        """Count a talk as open for the block."""
        closed = asyncio.Event()
        self._open.add(closed)
        try:
            yield
        finally:
            self._open.discard(closed)
            closed.set()

    async def closed(self) -> None:
        """Return once every talk open now has closed."""
        await asyncio.gather(*(each.wait() for each in tuple(self._open)))


@dataclass(frozen=True, slots=True, kw_only=True)
class CoPresenterSurface:
    """The use case and browser origin installed on the talk host.

    A stopping pod lets each open talk's running decision end, for at most
    `drain_seconds`, before its sockets close.
    """

    use: CoPresenterUse
    limiter: AskLimiter
    browser_origin: str
    deadline_seconds: float
    delay: Delay = asyncio.sleep
    stopping: Callable[[], bool] = never_stopping
    open_talks: OpenTalks = field(default_factory=OpenTalks)
    drain_seconds: float = TALK_DRAIN_SECONDS


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionGuard:
    """Whether a connection still belongs to its session, checked on a delay."""

    admission: Admission
    delay: Delay

    def same_session(self, connection: HTTPConnection, session_id: str) -> bool:
        """Whether the connection is still admitted as this session."""
        admitted = self.admission(connection)
        return admitted is not None and admitted.session_id == session_id

    async def wait(self) -> None:
        """Wait until the next check."""
        await self.delay(CHECK_INTERVAL_SECONDS)


class AskRequest(BaseModel, extra="forbid"):
    """The only browser fields a private answer may receive."""

    said: str = Field(min_length=1, max_length=MAX_SAID_LENGTH)
    slide: int = Field(ge=1)
    deck: str = Field(default="", max_length=MAXIMUM_NAME_BYTES)
    language: Language | None = None

    @field_validator("language", mode="before")
    @staticmethod
    def empty_language_is_no_language(value: object) -> object:
        """Treat the browser's empty language field as no language chosen."""
        return None if value == "" else value


def add_copresenter_routes(
    app: FastAPI,
    *,
    surface: CoPresenterSurface,
    admission: Admission,
    sessions: SessionRecordStore,
) -> None:
    """Add the exact signed-in co-presenter allowlist to the talk host."""
    router = APIRouter(prefix="/copresenter")
    guard = SessionGuard(admission=admission, delay=surface.delay)

    router.add_api_route(
        "/who",
        _who_route(
            surface.use,
            admission=admission,
            interface_language=lambda request: language_of(request, sessions),
        ),
        methods=["GET"],
    )
    router.add_api_route(
        "/ask",
        _ask_route(
            surface,
            admission=admission,
            guard=guard,
            interface_language=lambda request: language_of(request, sessions),
        ),
        methods=["POST"],
    )
    router.add_api_websocket_route("/hear", _hear_route(surface, admission, guard))
    app.include_router(router)


def _hear_route(
    surface: CoPresenterSurface, admission: Admission, guard: SessionGuard
) -> Callable[[WebSocket, str], Awaitable[None]]:
    async def _hear(socket: WebSocket, language: str = SOURCE_LANGUAGE) -> None:
        if (
            socket.headers.get("origin") != surface.browser_origin
            or any(key != "language" for key in socket.query_params)
            or len(socket.query_params.getlist("language")) > 1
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
        await _hearing_lease(
            socket,
            language=language,
            session_id=connection.session_id,
            use=surface.use,
            guard=guard,
        )

    return _hear


def _who_route(
    use: CoPresenterUse,
    *,
    admission: Admission,
    interface_language: Callable[[Request], Language],
) -> Callable[[Request, str], Awaitable[JSONResponse]]:
    async def _who(request: Request, deck: str = "") -> JSONResponse:
        connection = admission(request)
        if connection is None:
            return _not_authenticated()
        asked = await run_in_threadpool(use.asked_deck, deck, viewer=connection.user_id)
        if asked is None:
            return _deck_not_found()
        try:
            language = await use.deck_language(asked)
            ready = await use.readiness()
        except CoPresenterUnavailableError:
            return _unavailable()
        return JSONResponse(
            {
                "language": language,
                "interface_language": interface_language(request),
                "speech": {"hearing": {"ready": ready.local_hearing_ready}},
            },
        )

    return _who


@dataclass(frozen=True, slots=True, kw_only=True)
class _Ask:
    """A question that passed admission, with the deck it is about and its ticket."""

    asked: AskedDeck
    question: Question
    ticket: AskTicket
    subject: str
    role: Role
    deadline: float
    step: StepTimer


@dataclass(frozen=True, slots=True, kw_only=True)
class _AskAdmission:
    """Who may ask, and the language the person reads in when nothing was heard."""

    admission: Admission
    interface_language: Callable[[Request], Language]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Begun:
    """A question as it arrives: the time it has to be answered and its answer line."""

    deadline: float
    step: StepTimer


async def _admitted(
    surface: CoPresenterSurface,
    admission: _AskAdmission,
    request: Request,
    question: AskRequest,
    begun: _Begun,
) -> _Ask | Response:
    """Admit the question, ending its line if admission breaks.

    Who asks and which deck are read off the event loop; only a question that
    passed both takes the session's hold, on the loop.
    """
    with _ended_if_it_breaks(begun.step):
        looked_up = await run_in_threadpool(
            _looked_up, surface, admission, request, question, begun.step
        )
        if isinstance(looked_up, Response):
            return looked_up
        return await _with_the_sessions_hold(surface.limiter, looked_up, begun)


@contextmanager
def _ended_if_it_breaks(step: StepTimer) -> Generator[None]:
    """End an answer's line when what runs inside raises or is cancelled."""
    try:
        yield
    except Exception:
        step.fail(AnswerFailure.UNEXPECTED)
        step.end()
        raise
    except BaseException:
        step.end_cancelled()
        raise


def _ask_route(
    surface: CoPresenterSurface,
    *,
    admission: Admission,
    guard: SessionGuard,
    interface_language: Callable[[Request], Language],
) -> Callable[[Request, AskRequest], Awaitable[Response]]:
    ask_admission = _AskAdmission(
        admission=admission, interface_language=interface_language
    )

    async def _ask(request: Request, question: AskRequest) -> Response:
        if surface.stopping():
            return _unavailable()
        deadline = asyncio.get_running_loop().time() + surface.deadline_seconds
        begun = _Begun(deadline=deadline, step=StepTimer("answer.ended", _log))
        admitted = await _admitted(surface, ask_admission, request, question, begun)
        if isinstance(admitted, Response):
            return admitted
        streaming = False
        try:
            with _ended_if_it_breaks(admitted.step):
                prepared = await _prepare(surface.use, admitted)
                if isinstance(prepared, Response):
                    return _answer_ended_with(admitted.step, prepared)
                response = StreamingResponse(
                    _answer_events(
                        request,
                        ask=admitted,
                        prepared=prepared,
                        use=surface.use,
                        guard=guard,
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                    background=BackgroundTask(_released, admitted.ticket),
                )
            streaming = True
            return response
        finally:
            if not streaming:
                await _released(admitted.ticket)

    return _ask


def _answer_ended_with(step: StepTimer, response: Response) -> Response:
    """End the answer's line on a response sent instead of a stream."""
    reason = HTTPStatus(response.status_code).name.lower()
    if response.status_code == HTTPStatus.SERVICE_UNAVAILABLE:
        step.handled()
        step.fail(reason)
    else:
        step.refuse(reason)
    step.end()
    return response


@dataclass(frozen=True, slots=True, kw_only=True)
class _LookedUp:
    """A question whose asker and deck are known and which holds nothing yet."""

    connection: SignedIn
    asked: AskedDeck
    question: Question


def _looked_up(
    surface: CoPresenterSurface,
    admission: _AskAdmission,
    request: Request,
    question: AskRequest,
    step: StepTimer,
) -> _LookedUp | Response:
    connection = admission.admission(request)
    if connection is None:
        return _answer_ended_with(step, _not_authenticated())
    asked = surface.use.asked_deck(question.deck, viewer=connection.user_id)
    if asked is None:
        return _answer_ended_with(step, _deck_not_found())
    return _LookedUp(
        connection=connection,
        asked=asked,
        question=Question(
            said=question.said,
            slide=question.slide,
            language=spoken_language(
                question.language, lambda: admission.interface_language(request)
            ),
        ),
    )


async def _with_the_sessions_hold(
    limiter: AskLimiter, looked_up: _LookedUp, begun: _Begun
) -> _Ask | Response:
    session_id = looked_up.connection.session_id
    try:
        ticket = await limiter.admit(session_id)
    except CoPresenterUnavailableError:
        return _answer_ended_with(begun.step, _unavailable())
    if isinstance(ticket, RetryAfter):
        return _answer_ended_with(
            begun.step,
            JSONResponse(
                {"detail": "Too many questions"},
                HTTPStatus.TOO_MANY_REQUESTS,
                headers={"Retry-After": str(ticket.seconds)},
            ),
        )
    return _Ask(
        asked=looked_up.asked,
        question=looked_up.question,
        ticket=ticket,
        subject=looked_up.connection.user_id,
        role=looked_up.connection.person.role,
        deadline=begun.deadline,
        step=begun.step,
    )


async def _prepare(use: CoPresenterUse, ask: _Ask) -> PreparedAsk | Response:
    try:
        async with asyncio.timeout_at(ask.deadline):
            prepared = await use.prepare(
                ask.asked,
                session_id=ask.ticket.session_id,
                subject=ask.subject,
                role=ask.role,
            )
    except CoPresenterUnavailableError, TimeoutError:
        return _unavailable()
    if isinstance(prepared, AccessRefusal):
        return _access_refusal(prepared)
    return prepared


def _deck_not_found() -> JSONResponse:
    return JSONResponse({"detail": "Not found"}, HTTPStatus.NOT_FOUND)


def _unavailable() -> JSONResponse:
    return JSONResponse(
        {"detail": "Co-presenter unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE
    )


def _access_refusal(refusal: AccessRefusal) -> JSONResponse:
    match refusal:
        case AccessRefusal.SIGN_IN_AGAIN:
            return JSONResponse({"detail": "Sign in again"}, HTTPStatus.UNAUTHORIZED)
        case AccessRefusal.SESSION_ENDED:
            return _not_authenticated()
        case AccessRefusal.ISSUER_UNAVAILABLE:
            return _unavailable()
        case _:
            assert_never(refusal)


def _not_authenticated() -> JSONResponse:
    return JSONResponse({"detail": "Not authenticated"}, HTTPStatus.UNAUTHORIZED)


async def _released(ticket: AskTicket) -> None:
    # The shield lets the release finish when the browser's leaving cancels the
    # stream; a cancelled release would leave the hold to lapse.
    with anyio.CancelScope(shield=True):
        await ticket.release()


async def _answer_events(
    request: Request,
    *,
    ask: _Ask,
    prepared: PreparedAsk,
    use: CoPresenterUse,
    guard: SessionGuard,
) -> AsyncIterator[bytes]:
    step = ask.step
    loop = asyncio.get_running_loop()
    session_watch = asyncio.create_task(
        watch_session(request, session_id=ask.ticket.session_id, guard=guard)
    )
    try:
        async with step:
            try:
                async with AsyncExitStack() as opened:
                    async with asyncio.timeout_at(ask.deadline):
                        events = await opened.enter_async_context(
                            use.answer(prepared, ask.question)
                        )
                    next_event = asyncio.create_task(_next_answer_event(events))
                    try:
                        while True:
                            done, _pending = await asyncio.wait(
                                {next_event, session_watch},
                                timeout=max(ask.deadline - loop.time(), 0),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if session_watch in done:
                                observe_session_end(session_watch)
                                step.refuse(AnswerRefusal.SESSION_ENDED)
                                yield _error_sse(AnswerStopReason.SESSION_ENDED)
                                return
                            if next_event not in done or loop.time() >= ask.deadline:
                                raise TimeoutError
                            event = next_event.result()
                            if isinstance(event, Audio):
                                step.first_output()
                            yield _sse(event)
                            if isinstance(event, Done):
                                return
                            # A stalled send suspends the stream past the deadline;
                            # the lease expires with it, so no further event starts.
                            if loop.time() >= ask.deadline:
                                raise TimeoutError
                            next_event = asyncio.create_task(_next_answer_event(events))
                    finally:
                        await finish_tasks((next_event,))
            except (CoPresenterUnavailableError, TimeoutError) as stop:
                yield _stopped(step, stop)
    finally:
        await _released(ask.ticket)
        await finish_tasks((session_watch,))


async def _hearing_lease(
    socket: WebSocket,
    *,
    language: str,
    session_id: str,
    use: CoPresenterUse,
    guard: SessionGuard,
) -> None:
    async def relay(
        tokens: SpeechTokenSource, session_watch: asyncio.Task[None]
    ) -> None:
        await _relay(
            socket,
            language=language,
            tokens=tokens,
            use=use,
            session_watch=session_watch,
        )

    await serve_hearing(
        socket, session_id=session_id, use=use, guard=guard, serve=relay
    )


async def serve_hearing(
    socket: WebSocket,
    *,
    session_id: str,
    use: CoPresenterUse,
    guard: SessionGuard,
    serve: Callable[[SpeechTokenSource, asyncio.Task[None]], Awaitable[None]],
) -> None:
    """Watch the session, read the hearing's tokens, then serve until it ends.

    A failure nobody expects closes the socket 1011.
    """
    session_watch = asyncio.create_task(
        watch_session(socket, session_id=session_id, guard=guard)
    )
    try:
        tokens = await read_tokens(
            socket, session_id=session_id, use=use, session_watch=session_watch
        )
        if tokens is not None:
            await serve(tokens, session_watch)
    except WebSocketDisconnect:
        return
    except (RuntimeError, ExceptionGroup) as error:
        # A voice loop raises its unexpected failures inside an ExceptionGroup.
        _log_hearing_failure(error)
        with suppress(RuntimeError):
            await socket.close(code=INTERNAL_ERROR)
    finally:
        await finish_tasks((session_watch,))


def _log_hearing_failure(error: BaseException) -> None:
    """Log types and frames only: a traceback renders every message of the chain."""
    _log.error(
        "hearing.failed",
        extra={"error_type": type(error).__name__, "frames": failure_frames(error)},
    )


async def read_tokens(
    socket: WebSocket,
    *,
    session_id: str,
    use: CoPresenterUse,
    session_watch: asyncio.Task[None],
) -> SpeechTokenSource | None:
    """The session's tokens, or None once the socket has been closed instead."""
    read = asyncio.create_task(use.hearing_tokens(session_id))
    try:
        await asyncio.wait({read, session_watch}, return_when=asyncio.FIRST_COMPLETED)
        if not read.done():
            observe_session_end(session_watch)
            await socket.close(code=POLICY_VIOLATION)
            return None
        try:
            return read.result()
        except CoPresenterUnavailableError as unavailable:
            await use.refuse_hearing(socket, unavailable)
            return None
    finally:
        await finish_tasks((read,))


async def _relay(
    socket: WebSocket,
    *,
    language: str,
    tokens: SpeechTokenSource,
    use: CoPresenterUse,
    session_watch: asyncio.Task[None],
) -> None:
    """Hear until the hearing ends; a session end sets the signal that ends it."""
    ended = asyncio.Event()

    async def heard(transcript: HearingTranscript) -> None:
        await socket.send_json(
            {
                "text": transcript.text,
                "final": transcript.final,
                "language": transcript.language,
                "traceparent": transcript.traceparent,
            }
        )

    hearing = asyncio.create_task(
        use.relay_hearing(
            Hearing(
                browser=socket,
                language=language,
                tokens=tokens,
                ended=ended,
                heard=heard,
            )
        )
    )
    try:
        await asyncio.wait(
            {hearing, session_watch}, return_when=asyncio.FIRST_COMPLETED
        )
        if not hearing.done():
            observe_session_end(session_watch)
            ended.set()
        await hearing
    finally:
        await finish_tasks((hearing,))


async def watch_session(
    connection: HTTPConnection,
    *,
    session_id: str,
    guard: SessionGuard,
) -> None:
    """Return once the connection is no longer this session's."""
    while True:
        await guard.wait()
        if not guard.same_session(connection, session_id):
            return


def observe_session_end(session_watch: asyncio.Task[None]) -> None:
    """Retrieve the ended watch's result, so nothing is left unretrieved."""
    session_watch.exception()


async def _next_answer_event(events: AsyncIterator[AnswerEvent]) -> AnswerEvent:
    return await anext(events)


async def finish_tasks(tasks: Iterable[asyncio.Task[object]]) -> None:
    """Cancel what still runs, wait for every task and retrieve its failure."""
    owned = tuple(tasks)
    for task in owned:
        if not task.done():
            task.cancel()
    await asyncio.wait(owned)
    for task in owned:
        if not task.cancelled():
            task.exception()


def _sse(event: AnswerEvent) -> bytes:
    if isinstance(event, AnswerText):
        return _generated_sse("text", {"text": event.text})
    if isinstance(event, Sentence):
        return _generated_sse("sentence", {"text": event.text})
    if isinstance(event, Audio):
        return _generated_sse(
            "audio",
            {"text": event.text, "wav_b64": b64encode(event.wav).decode("ascii")},
        )
    if isinstance(event, ShowSlide):
        return _encoded_sse("slide", {"number": event.number})
    return _generated_sse("done", {"text": event.text})


def _generated_sse(event: str, payload: dict[str, object]) -> bytes:
    return _encoded_sse(event, {**payload, "ai_generated": True})


def _stopped(step: StepTimer, stop: Exception) -> bytes:
    """End the answer's line on the error that stopped it, and give its event."""
    match stop:
        case NotEnabledError():
            step.refuse(AnswerStopReason.NOT_ENABLED.name.lower())
            return _error_sse(AnswerStopReason.NOT_ENABLED)
        case GatewayBusyError():
            step.refuse(AnswerStopReason.BUSY.name.lower())
            return _error_sse(AnswerStopReason.BUSY, retry_after_s=stop.retry_after_s)
        case BudgetSpentError():
            step.refuse(AnswerStopReason.BUDGET_SPENT.name.lower())
            return _error_sse(AnswerStopReason.BUDGET_SPENT)
        case TimeoutError():
            step.fail(AnswerFailure.DEADLINE)
        case _:
            step.fail(AnswerFailure.UNAVAILABLE)
    step.handled()
    return _error_sse()


def _error_sse(
    reason: AnswerStopReason | None = None, *, retry_after_s: int | None = None
) -> bytes:
    payload: dict[str, object] = {"message": GENERIC_ANSWER_FAILURE}
    if reason is not None:
        payload["reason"] = reason.value
    if retry_after_s is not None:
        payload["retry_after_s"] = retry_after_s
    return _encoded_sse("error", payload)


def _encoded_sse(event: str, payload: dict[str, object]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode()
