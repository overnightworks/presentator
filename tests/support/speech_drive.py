"""The co-presenter talk host with its real speech adapters against the fake service."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

from logline.testing import configured
from speech_client.outcomes import PastDeadline
from speech_client.testing import wait_until
from starlette.websockets import WebSocketDisconnect

from presentator.adapters.speech import (
    SpeechHearing,
    SpeechSpeaking,
)
from presentator.api.health import Stopping
from presentator.application.copresenter import CoPresenterUse
from tests.presentator.adapters.support.serving import RawPeer, a_served_origin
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
    SurfaceFakes,
    a_good_gateway,
    a_surface_factory,
    at_the_refresh,
    nothing_happens,
    settings_over,
)
from tests.support.copresenter_support import (
    HEARING,
    SPOKEN_QUESTION,
    ManualDeadline,
    drop_every_message,
)
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.failing_hearing import hearing_failing_on
from tests.support.instance_settings import the_speech_voices
from tests.support.leak_support import PLANTED, everything_shown
from tests.support.lobby import A_BROWSERS_HEADERS, A_SPEECH_SCOPE, A_TALK_ADDRESS
from tests.support.scene_stores import revealed
from tests.support.sign_in_support import (
    grant_types,
    hands_out_the_refresh_token,
    the_package_refusal_description,
)
from tests.support.speech_answers import a_speech_service, an_origin_of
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
    from speech_client.testing import FakeSpeechService, ServedSession
    from starlette.types import Message, Scope

    from tests.presentator.adapters.support.serving import Served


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
FIRST_AUDIO: Final = b"first."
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


def wait_for(condition: Callable[[], object]) -> None:
    """Wait until the condition holds, as long as a thread of a test may take."""
    wait_until(condition, timeout_seconds=THREAD_WAIT_SECONDS)


def the_session_of(service: FakeSpeechService) -> ServedSession:
    """The first session the service accepts, once it does."""
    wait_for(lambda: service.sessions)
    return service.sessions[0]


def client_events(service: FakeSpeechService) -> list[dict[str, object]]:
    """Every event the clients sent so far, session by session, in order."""
    return [
        json.loads(frame) for session in service.sessions for frame in session.frames
    ]


def wait_for_client_events(
    service: FakeSpeechService, count: int
) -> list[dict[str, object]]:
    """The events the clients sent, once there are at least `count` of them."""
    wait_for(lambda: len(client_events(service)) >= count)
    return client_events(service)


def appended_audio(service: FakeSpeechService) -> list[bytes]:
    """The audio the clients appended, in order."""
    return [
        base64.b64decode(str(event["audio"]))
        for event in client_events(service)
        if event["type"] == "input_audio_buffer.append"
    ]


@dataclass(frozen=True, kw_only=True)
class SpeechScenario:
    """What differs from a good instance: one factor at a time."""

    gateway: Callable[[], Gateway] = a_good_gateway
    service: FakeSpeechService = field(default_factory=a_speech_service)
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


def scenario_over(
    service: FakeSpeechService | RawPeer,
    gateway: Callable[[], Gateway] = a_good_gateway,
) -> SpeechScenario:
    """The scenario whose speech service is the fake, or whose peer is the raw one."""
    if isinstance(service, RawPeer):
        return SpeechScenario(gateway=gateway, peer=service.serving)
    return SpeechScenario(gateway=gateway, service=service)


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
            self.service,
            self.talk,
            self.limiter,
            logged,
            self.grants_before,
            self.errors,
        )


def _past_deadline(*_args: object, **_kwargs: object) -> PastDeadline:
    return PastDeadline()


def _speaking_past_its_deadline(
    *_args: object, **_kwargs: object
) -> Generator[PastDeadline]:
    yield _past_deadline()


def _stand_in_for(
    origin: str, scenario: SpeechScenario
) -> Callable[[CoPresenterUse], CoPresenterUse]:
    """The adapters a scenario stalls or shortens, and a hearing that breaks."""
    voices = the_speech_voices()

    def stand_in(use: CoPresenterUse) -> CoPresenterUse:
        if scenario.bounded_calls_stall:
            use = replace(
                use,
                speech=SpeechHearing(
                    origin, voices=voices, bounded_health_fetch=_past_deadline
                ),
                speaking=SpeechSpeaking(
                    origin, voices=voices, bounded_speak=_speaking_past_its_deadline
                ),
            )
        elif scenario.hearing_seconds is not None:
            deadline, opening = scenario.hearing_seconds
            use = replace(
                use,
                speech=SpeechHearing(
                    origin,
                    voices=voices,
                    hearing_deadline_seconds=deadline,
                    opening_seconds=opening,
                ),
            )
        return replace(
            use, speech=hearing_failing_on(use.speech, scenario.hearing_fails_on_line)
        )

    return stand_in


@contextmanager
def _origin_of(scenario: SpeechScenario) -> Generator[str]:
    """The origin the scenario's peer or else its fake service is served at."""
    if scenario.peer is None:
        with an_origin_of(scenario.service) as origin:
            yield origin
    else:
        with a_served_origin(scenario.peer) as origin:
            yield origin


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
    with _origin_of(scenario) as origin:
        hosts = two_hosts(
            copresenter=a_surface_factory(
                SurfaceFakes(
                    settings=settings_over(
                        origin,
                        drain_seconds=scenario.drain_seconds,
                        speech_scope=scenario.speech_scope,
                    ),
                    gateway=gateway,
                    limiter=limiter,
                    delay=deadline.wait,
                    errors=errors,
                    stopping=stopping,
                    texts=scenario.texts,
                    stand_in=_stand_in_for(origin, scenario),
                )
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
    audio: Sequence[bytes] = (FIRST_AUDIO,),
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
            "account_theme": session.account_theme,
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


def _browser_scope(
    instance: SpeechInstance, path: str, headers: Mapping[str, str]
) -> Scope:
    """The scope the signed-in browser's request of `path` reaches the host with."""
    return {
        "http_version": "1.1",
        "scheme": urlsplit(A_TALK_ADDRESS).scheme,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"host", urlsplit(A_TALK_ADDRESS).netloc.encode()),
            *(
                (name.lower().encode(), value.encode())
                for name, value in {**A_BROWSERS_HEADERS, **headers}.items()
            ),
            (b"cookie", _cookie_header(instance)),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "state": {},
    }


def _asked_scope(instance: SpeechInstance) -> Scope:
    asked = {"content-type": "application/json"}
    return {
        **_browser_scope(instance, "/copresenter/ask", asked),
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "method": "POST",
    }


async def talk_and_leave_during_the_first_read(
    instance: SpeechInstance, *, deck: str
) -> None:
    """Open a talk and leave while its first token read is in the refresh grant.

    The host learns of it as ASGI 2.4 tells it: a send after the leave raises
    OSError. Returns once the talk's route has.
    """
    left = threading.Event()
    at_the_refresh(instance.hosts, 1, lambda _hosts: left.set())
    messages: list[Message] = [{"type": "websocket.connect"}]

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await asyncio.to_thread(left.wait, THREAD_WAIT_SECONDS)
        return {"type": "websocket.disconnect", "code": 1001}

    async def send(_message: Message) -> None:
        if left.is_set():
            raise OSError

    scope: Scope = {
        **_browser_scope(instance, "/copresenter/talk", ORIGIN),
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "scheme": "wss",
        "query_string": f"deck={deck}&language=de".encode(),
        "subprotocols": [],
    }
    await asyncio.wait_for(
        instance.hosts.router(scope, receive, send), timeout=THREAD_WAIT_SECONDS
    )
    assert left.is_set(), "the talk never read its tokens"


async def ask_and_leave_at_the_first_speak(instance: SpeechInstance) -> None:
    """Ask, leave once the service holds the first speak, then let it go."""
    messages: list[Message] = [
        {"type": "http.request", "body": json.dumps(THE_ASKED_DECK).encode()}
    ]

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await asyncio.to_thread(wait_for, lambda: instance.service.speech_requests)
        return {"type": "http.disconnect"}

    await asyncio.wait_for(
        instance.hosts.router(_asked_scope(instance), receive, drop_every_message),
        timeout=THREAD_WAIT_SECONDS,
    )
    instance.service.release()
