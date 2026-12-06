"""The co-presenter talk host with its real speech adapters against the fake service."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

from logline.testing import configured
from speech_client.outcomes import PastDeadline
from starlette.websockets import WebSocketDisconnect

from presentator.adapters.sentences import split_sentences
from presentator.adapters.session_access import SessionAccess
from presentator.adapters.speech import (
    SpeechHearing,
    SpeechSpeaking,
)
from presentator.agent.backend import GatewayAnswerer, copresenter_gateway
from presentator.agent.voice_loop import VoiceLoopTalks
from presentator.api.copresenter import CoPresenterSurface
from presentator.api.health import Stopping
from presentator.application.copresenter import CoPresenterUse
from presentator.contracts.copresenter import (
    SpeechTokens,
)
from tests.presentator.application.support.fakes import FakeSourceStore
from tests.support.copresenter_hosts import (
    A_DECK_WORDS,
    ACCESS,
    API_MEMBER_GROUPS,
    REFRESH,
    ROTATED,
    THE_ASKED_DECK,
    Gateway,
    RecordingLimiter,
    RecordingLogs,
    Run,
    WitnessedAccess,
    WitnessedAnswers,
    a_good_gateway,
    nothing_happens,
)
from tests.support.copresenter_support import (
    A_SOURCE,
    AN_ANSWER_DEADLINE_SECONDS,
    HEARING,
    SPOKEN_QUESTION,
    ManualDeadline,
    PrivateFakes,
    drop_every_message,
)
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.failing_hearing import hearing_failing_on
from tests.support.instance_settings import an_agent_config, the_speech_voices
from tests.support.leak_support import everything_shown
from tests.support.lobby import A_BROWSERS_HEADERS, A_SPEECH_SCOPE, A_TALK_ADDRESS
from tests.support.scene_stores import revealed
from tests.support.sign_in_support import (
    grant_types,
    hands_out_the_refresh_token,
    the_package_refusal_description,
)
from tests.support.speech_service import (
    PLANTED,
    FakeSpeechService,
    Served,
    a_loopback_server,
    a_served_origin,
)
from tests.support.talk_support import A, Hosts, two_hosts

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Generator,
        Mapping,
        Sequence,
    )

    from fastapi.testclient import TestClient
    from httpx2 import Response
    from starlette.types import Message, Scope
    from webauth.ports import SessionRecordStore
    from webauth.web_auth import WebAuth

    from presentator.contracts.copresenter import (
        CoPresenterReadiness,
        CoPresenterUnavailableError,
    )
    from presentator.ports.copresenter import Hearing, HearingSocket, Speaking
    from presentator.ports.copresenter import SpeechHearing as SpeechHearingPort
    from tests.presentator.application.support.fakes import FakeDeckStore

# The HTTP clients stay as logline's `configure` leaves them: it caps them below
# the INFO lines that carry a response's headers.
_WIDE_OPEN_LOGGERS = (
    "presentator",
    "webauth",
    "agents",
    "speech_client",
    "websockets",
    "wsproto",
)
WORKLOAD = "workload-token-MARKER"
THREAD_WAIT_SECONDS: Final = 10
DRAIN_SECONDS: Final = 7.0
ORIGIN: Final = {"origin": A_TALK_ADDRESS}
ANSWER_SENTENCES: Final = ("Antwort-MARKER eins.", "Antwort-MARKER zwei.")
HEARD_WORDS: Final = ("gehoert-MARKER-eins", "gehoert-MARKER-zwei")
_ANSWER_EVENTS: Final = frozenset({"text", "sentence", "audio", "done"})
_SSE_EVENT: Final = re.compile(
    r"^event: (?P<name>\w+)\ndata: (?P<data>.*)$", re.MULTILINE
)
_REFRESH_COLUMN: Final = "refresh_token"
_ACCOUNT_ID_COLUMN: Final = "account_id"
_A_JWT_STARTS: Final = "eyJ"


@dataclass(frozen=True, kw_only=True)
class SpeechScenario:
    """What differs from a good instance: one factor at a time."""

    gateway: Callable[[], Gateway] = a_good_gateway
    service: FakeSpeechService = field(default_factory=FakeSpeechService)
    refresh_token: str | None = REFRESH
    arrange: Callable[[Hosts], None] = nothing_happens
    peer: Served | None = None
    bounded_calls_stall: bool = False
    speech_scope: str = A_SPEECH_SCOPE
    limiter: Callable[[], RecordingLimiter] = RecordingLimiter
    texts: FakeDeckTexts = field(default_factory=FakeDeckTexts)
    hearing_seconds: tuple[float, float] | None = None
    """The hearing's deadline and opening bound, when a scenario shortens them."""
    hearing_fails_on_line: int | None = None
    """The hearing raises an unexpected error instead of handing on this line."""
    drain_seconds: float = DRAIN_SECONDS
    """How long a stopping pod lets a decision run, on the instance's clock."""


@dataclass(kw_only=True)
class SpeechInstance:
    """A signed-in admin's talk browser and everything that could see the use."""

    hosts: Hosts
    talk: TestClient
    service: FakeSpeechService
    gateway: Gateway
    limiter: RecordingLimiter
    deadline: ManualDeadline
    stopping: Stopping
    drain_seconds: float
    grants_before: list[str]
    errors: list[BaseException] = field(default_factory=list[BaseException])

    def run_of(self, response: Response, logged: list[logging.LogRecord]) -> Run:
        return Run(
            response,
            self.hosts,
            self.gateway,
            PrivateFakes(),
            self.talk,
            self.limiter,
            logged,
            self.grants_before,
            self.errors,
        )


def _past_deadline(*_args: object, **_kwargs: object) -> PastDeadline:
    return PastDeadline()


class WitnessedSpeaking:
    """The real speaking, keeping every error it lets out for the leak check."""

    def __init__(self, speaking: Speaking, errors: list[BaseException]) -> None:
        """Wrap this speaking."""
        self._speaking = speaking
        self._errors = errors

    async def speak(self, text: str, language: str, tokens: SpeechTokens) -> bytes:
        try:
            return await self._speaking.speak(text, language, tokens)
        except BaseException as error:
            self._errors.append(error)
            raise


class WitnessedSpeech:
    """The real hearing and readiness, keeping every error they let out."""

    def __init__(self, speech: SpeechHearingPort, errors: list[BaseException]) -> None:
        """Wrap this hearing."""
        self._speech = speech
        self._errors = errors

    async def readiness(self) -> CoPresenterReadiness:
        try:
            return await self._speech.readiness()
        except BaseException as error:
            self._errors.append(error)
            raise

    async def relay(self, hearing: Hearing) -> None:
        try:
            await self._speech.relay(hearing)
        except BaseException as error:
            self._errors.append(error)
            raise

    async def refuse(
        self, browser: HearingSocket, unavailable: CoPresenterUnavailableError
    ) -> None:
        try:
            await self._speech.refuse(browser, unavailable)
        except BaseException as error:
            self._errors.append(error)
            raise


def _real_speech_adapters(
    origin: str, scenario: SpeechScenario
) -> tuple[SpeechHearing, SpeechSpeaking]:
    if scenario.bounded_calls_stall:
        return (
            SpeechHearing(
                origin, voices=the_speech_voices(), bounded_health_fetch=_past_deadline
            ),
            SpeechSpeaking(
                origin, voices=the_speech_voices(), bounded_speak=_past_deadline
            ),
        )
    if scenario.hearing_seconds is not None:
        deadline, opening = scenario.hearing_seconds
        return (
            SpeechHearing(
                origin,
                voices=the_speech_voices(),
                hearing_deadline_seconds=deadline,
                opening_seconds=opening,
            ),
            SpeechSpeaking(origin, voices=the_speech_voices()),
        )
    return (
        SpeechHearing(origin, voices=the_speech_voices()),
        SpeechSpeaking(origin, voices=the_speech_voices()),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _Witnesses:
    """What an instance's surface lets a test see or hold back."""

    gateway: Gateway
    limiter: RecordingLimiter
    deadline: ManualDeadline
    errors: list[BaseException]
    stopping: Stopping


def a_surface_over(
    adapters: tuple[SpeechHearingPort, SpeechSpeaking],
    scenario: SpeechScenario,
    witnesses: _Witnesses,
) -> Callable[[FakeDeckStore, SessionRecordStore, WebAuth], CoPresenterSurface]:
    """The talk host's surface over the real speech adapters and session access."""
    hearing, speaking = adapters
    gateway = witnesses.gateway
    errors = witnesses.errors

    def surface(
        store: FakeDeckStore, sessions: SessionRecordStore, auth: WebAuth
    ) -> CoPresenterSurface:
        return CoPresenterSurface(
            use=CoPresenterUse(
                answers=WitnessedAnswers(
                    GatewayAnswerer(
                        copresenter_gateway(an_agent_config(), transport=gateway),
                        auth.relying_party,
                    ),
                    errors,
                ),
                speech=WitnessedSpeech(hearing, errors),
                decks=store,
                sources=FakeSourceStore(sources=[A_SOURCE]),
                texts=scenario.texts,
                boundaries=split_sentences,
                speaking=WitnessedSpeaking(speaking, errors),
                talks=VoiceLoopTalks(
                    copresenter_gateway(an_agent_config(), transport=gateway),
                    auth.relying_party,
                ),
                person_access=WitnessedAccess(
                    SessionAccess(
                        auth.relying_party,
                        sessions,
                        auth.config,
                        speech_scope=scenario.speech_scope,
                    ),
                    errors,
                ),
            ),
            limiter=witnesses.limiter,
            browser_origin=A_TALK_ADDRESS,
            deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
            delay=witnesses.deadline.wait,
            stopping=witnesses.stopping,
            drain_seconds=scenario.drain_seconds,
        )

    return surface


@contextmanager
def a_speech_instance(
    scenario: SpeechScenario | None = None,
) -> Generator[SpeechInstance]:
    """Sign an admin in at the talk host, over the fake service, for the block."""
    scenario = scenario or SpeechScenario()
    limiter = scenario.limiter()
    deadline = ManualDeadline()
    stopping = Stopping()
    gateway = scenario.gateway()
    errors: list[BaseException] = []
    serving = scenario.peer or (lambda: a_loopback_server(scenario.service.app()))
    with a_served_origin(serving) as origin:
        hearing, speaking = _real_speech_adapters(origin, scenario)
        hosts = two_hosts(
            copresenter=a_surface_over(
                (
                    hearing_failing_on(hearing, scenario.hearing_fails_on_line),
                    speaking,
                ),
                scenario,
                _Witnesses(
                    gateway=gateway,
                    limiter=limiter,
                    deadline=deadline,
                    errors=errors,
                    stopping=stopping,
                ),
            ),
            speech_scope=scenario.speech_scope,
        )
        hosts.issuer.refresh_answer_members["access_token"] = ACCESS
        hosts.issuer.refresh_answer_members["refresh_token"] = ROTATED
        hosts.issuer.workload_answer_members["access_token"] = WORKLOAD
        hands_out_the_refresh_token(hosts.issuer, scenario.refresh_token)
        talk = hosts.browser(A_TALK_ADDRESS, headers=A_BROWSERS_HEADERS)
        hosts.sign_in(talk, A_TALK_ADDRESS, subject=A.id, groups=API_MEMBER_GROUPS)
        scenario.arrange(hosts)
        yield SpeechInstance(
            hosts=hosts,
            talk=talk,
            service=scenario.service,
            gateway=gateway,
            limiter=limiter,
            deadline=deadline,
            stopping=stopping,
            drain_seconds=scenario.drain_seconds,
            grants_before=grant_types(hosts.issuer),
            errors=errors,
        )


@contextmanager
def recorded_logs() -> Generator[list[logging.LogRecord]]:
    """Every record raised in the block, the host's logging at DEBUG."""
    with recording_logs() as logs:
        yield logs.records


@contextmanager
def recording_logs() -> Generator[RecordingLogs]:
    """The handler recording every record raised in the block, logging at DEBUG."""
    logs = RecordingLogs()
    root = logging.getLogger()
    named = [logging.getLogger(name) for name in _WIDE_OPEN_LOGGERS]
    levels = [logger.level for logger in named]
    with configured("presentator"):
        root.addHandler(logs)
        root.setLevel(logging.DEBUG)
        for logger in named:
            logger.setLevel(logging.DEBUG)
        try:
            yield logs
        finally:
            for logger, level in zip(named, levels, strict=True):
                logger.setLevel(level)


def ask_over(
    instance: SpeechInstance, body: Mapping[str, object] = THE_ASKED_DECK
) -> Run:
    """One ask with every logger at DEBUG."""
    with recorded_logs() as logged:
        response = instance.talk.post("/copresenter/ask", json=body)
    return instance.run_of(response, logged)


@dataclass(frozen=True)
class Heard:
    """What one hearing showed the browser and the logs, until its socket closed."""

    frames: list[dict[str, object]]
    closed_with: int
    reason: str
    logged: list[logging.LogRecord]


def hear_and_record(
    instance: SpeechInstance,
    *,
    url: str = HEARING,
    audio: Sequence[bytes] = (b"first",),
) -> Heard:
    """One hearing until the server closes it; every frame and every log record."""
    frames: list[dict[str, object]] = []
    with (
        recorded_logs() as logged,
        instance.talk.websocket_connect(url, headers=ORIGIN) as socket,
    ):
        for pcm in audio:
            socket.send_bytes(pcm)
        while True:
            try:
                frames.append(socket.receive_json())
            except WebSocketDisconnect as closed:
                return Heard(frames, closed.code, closed.reason, list(logged))


def _every_marker(instance: SpeechInstance) -> tuple[str, ...]:
    """What no surface may show but where the contract says a value belongs."""
    return (
        ACCESS,
        WORKLOAD,
        REFRESH,
        ROTATED,
        *instance.hosts.issuer.issued_id_tokens,
        "Bearer ",
        _A_JWT_STARTS,
        A.id,
        *API_MEMBER_GROUPS,
        str(SPOKEN_QUESTION["said"]),
        *A_DECK_WORDS,
        PLANTED,
        the_package_refusal_description(),
    )


def _absent(text: str, markers: Sequence[str]) -> None:
    for marker in markers:
        assert marker not in text


def without_the_lines_sub(
    logged: Sequence[logging.LogRecord],
) -> list[logging.LogRecord]:
    """The records, a line without its `sub` where it is the person's id."""
    return [_without_its_sub(record) for record in logged]


def _without_its_sub(record: logging.LogRecord) -> logging.LogRecord:
    carried = cast("object", record.msg)
    if not isinstance(carried, dict):
        return record
    line = cast("dict[str, object]", carried)
    if line.get("sub") != A.id:
        return record
    shown = copy.copy(record)
    shown.msg = {key: value for key, value in line.items() if key != "sub"}
    # A handler that formatted the record left the line's text in `message`.
    shown.message = shown.getMessage()
    return shown


def _sse_events(text: str) -> list[tuple[str, str]]:
    return [
        (event["name"], json.dumps(json.loads(event["data"]), ensure_ascii=False))
        for event in _SSE_EVENT.finditer(text)
    ]


def _assert_the_body_keeps_the_answer_to_its_events(
    body: str, markers: Sequence[str]
) -> None:
    """The whole body shows no marker; only answer events may carry the sentences."""
    never_exempt = (*markers, *HEARD_WORDS)
    _absent(body, never_exempt)
    _absent(
        _SSE_EVENT.sub(
            lambda event: "" if event["name"] in _ANSWER_EVENTS else event[0], body
        ),
        ANSWER_SENTENCES,
    )
    for name, data in _sse_events(body):
        _absent(
            data,
            never_exempt
            if name in _ANSWER_EVENTS
            else (*never_exempt, *ANSWER_SENTENCES),
        )


def stored_session_rows(hosts: Hosts) -> list[dict[str, object]]:
    """Every stored session row, by column name."""
    return [
        {
            "id": session.id,
            "account_id": session.user.id,
            "created_at": session.created_at,
            "expires_at": session.expires_at,
            "refresh_token": revealed(session.refresh_token),
            "id_token": revealed(session.id_token),
            "account_language": session.account_language,
        }
        for session in hosts.held.held_sessions()
    ]


def _assert_rows_keep_only_their_own_values(
    hosts: Hosts, markers: Sequence[str]
) -> None:
    """A row's values show no marker, but for each column's own contract value."""
    belonging = {
        _REFRESH_COLUMN: {REFRESH, ROTATED},
        _ACCOUNT_ID_COLUMN: {A.id},
    }
    for row in stored_session_rows(hosts):
        for column, value in row.items():
            for marker in markers:
                if marker in belonging.get(column, ()):
                    continue
                assert marker not in str(value), (column, marker)


def assert_nothing_shows(
    instance: SpeechInstance,
    logged: Sequence[logging.LogRecord],
    *,
    response: Response | None = None,
    frames: Sequence[Mapping[str, object]] = (),
    texts: Sequence[str] = (),
) -> None:
    """No marker in a log, a caught error, the browser or a stored row.

    `texts` are more places the browser or a reader sees whole: close reasons
    and the lines the hearing wrote.
    """
    markers = _every_marker(instance)
    words = (*ANSWER_SENTENCES, *HEARD_WORDS)
    _absent(
        everything_shown(without_the_lines_sub(logged), instance.errors),
        (*markers, *words),
    )
    _assert_rows_keep_only_their_own_values(instance.hosts, (*markers, *words))
    if response is not None:
        _absent("\n".join(response.headers.values()), (*markers, *words))
        _assert_the_body_keeps_the_answer_to_its_events(response.text, markers)
    for frame in frames:
        text = json.dumps(frame, ensure_ascii=False)
        _absent(text, (*markers, *(w for w in words if w not in HEARD_WORDS)))
    for text in texts:
        _absent(text, (*markers, *words))


def who_over(instance: SpeechInstance) -> tuple[Response, list[logging.LogRecord]]:
    """One `/who` read with every logger at DEBUG."""
    with recorded_logs() as logged:
        response = instance.talk.get("/copresenter/who", params={"deck": "a-deck"})
    return response, list(logged)


def _cookie_header(instance: SpeechInstance) -> bytes:
    return "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in instance.talk.cookies.jar
    ).encode()


def _asked_scope(instance: SpeechInstance) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": urlsplit(A_TALK_ADDRESS).scheme,
        "path": "/copresenter/ask",
        "raw_path": b"/copresenter/ask",
        "query_string": b"",
        "headers": [
            (b"host", urlsplit(A_TALK_ADDRESS).netloc.encode()),
            (b"content-type", b"application/json"),
            *(
                (name.lower().encode(), value.encode())
                for name, value in A_BROWSERS_HEADERS.items()
            ),
            (b"cookie", _cookie_header(instance)),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "state": {},
    }


async def ask_and_leave_at_the_first_speak(
    instance: SpeechInstance, arrived: threading.Event, release: threading.Event
) -> None:
    messages: list[Message] = [
        {"type": "http.request", "body": json.dumps(THE_ASKED_DECK).encode()}
    ]

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await asyncio.to_thread(arrived.wait, THREAD_WAIT_SECONDS)
        return {"type": "http.disconnect"}

    await asyncio.wait_for(
        instance.hosts.router(_asked_scope(instance), receive, drop_every_message),
        timeout=THREAD_WAIT_SECONDS,
    )
    release.set()
