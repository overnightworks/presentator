"""The co-presenter talk host's shared fakes, values and builders."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, TypedDict, Unpack

from agents.backend.fake_gateway import FakeGateway, completion
from speech_client.relay import HopClose
from sqlalchemy import text

from presentator.adapters.sentences import split_sentences
from presentator.adapters.session_access import SessionAccess
from presentator.agent.backend import GatewayAnswerer, copresenter_gateway
from presentator.api.copresenter import CHECK_INTERVAL_SECONDS, CoPresenterSurface
from presentator.api.health import never_stopping
from presentator.application.copresenter import CoPresenterUse
from presentator.contracts.copresenter import (
    AccessRefusal,
    AskedDeck,
    AskingPerson,
    CoPresenterReadiness,
    CoPresenterUnavailableError,
    DeckText,
    HearingTranscript,
    RetryAfter,
    ShowSlide,
    SlideText,
    SpeechTokens,
)
from presentator.contracts.decks import Source
from presentator.ports.copresenter import AskLimiter
from tests.presentator.agent.support.transports import HeldTransport, RefusingTransport
from tests.presentator.application.support.ask_leases import (
    FakeAskLimiter,
    FakeAskTicket,
)
from tests.presentator.application.support.fakes import (
    FakeDeckStore,
    FakeSourceStore,
    FakeUserStore,
    FrozenClock,
)
from tests.support.deck_page_support import a_build, a_deck_store
from tests.support.deck_text_support import A_DECK_TEXT, FakeDeckTexts
from tests.support.instance_settings import an_agent_config
from tests.support.lobby import (
    A_BROWSERS_HEADERS,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    A_TALK_SOCKET_ADDRESS,
    ADMIN,
    AN_API_GROUP,
    SOURCE_ID,
    Lobby,
    a_crowd,
)
from tests.support.lobby_app import a_browser_at, a_talk_app
from tests.support.sign_in_support import grant_types, hands_out_the_refresh_token
from tests.support.talk_support import A_DECK as A_TALKED_DECK
from tests.support.talk_support import A, Hosts, two_hosts

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Mapping,
    )

    from fastapi.testclient import TestClient
    from httpx2 import Response
    from sqlalchemy import Engine
    from webauth.oidc import TokenRequest
    from webauth.web_auth import WebAuth

    from presentator.adapters.postgres.sessions import PostgresSessions
    from presentator.ports.copresenter import (
        AgentAnswers,
        DeckTexts,
        Hearing,
        HearingSocket,
        PersonAccess,
        Talk,
    )

TALK_ORIGIN = A_TALK_ADDRESS
AN_ANSWER_DEADLINE_SECONDS = 30.0
A_DECK = "kundenfeedback"
QUESTION = {"said": "Was ist wichtig?", "slide": 2, "language": "de", "deck": A_DECK}
ASK = "/copresenter/ask"
SPOKEN_QUESTION = {"said": "Was ist wichtig?", "slide": 1, "language": "de"}
A_SOURCE = Source(id=SOURCE_ID, name="s", url="u", ref="main", owner_id=ADMIN)


def the_admins_decks() -> FakeDeckStore:
    return a_deck_store(slug=A_DECK, built=a_build())


def a_deck_text_over_the_clients_bound() -> DeckText:
    """The asked deck's words, followed by a slide too large for the client."""
    return replace(
        A_DECK_TEXT,
        slides=(
            *A_DECK_TEXT.slides,
            SlideText(number=3, title="Lang", body="x" * 5_000_000, notes=""),
        ),
    )


ASKED = AskedDeck(deck=the_admins_decks().kept[A_DECK], source=A_SOURCE)


HEARING = f"{A_TALK_SOCKET_ADDRESS}/copresenter/hear?language=de"
POLICY_VIOLATION = 1008
SERVICE_RESTART = 1012
INTERNAL_ERROR = 1011


@dataclass
class RecordingHearing:
    """What a relayed hearing took from the browser and what the service answers."""

    frames: list[bytes] = field(default_factory=list[bytes])
    closed: int = 0
    events: list[HearingTranscript | RuntimeError | None] = field(
        default_factory=lambda: [
            HearingTranscript(text="gehört", final=True, language="de")
        ]
    )


@dataclass
class RecordingSpeech:
    """The speech service's hearing side: readiness and one relayed hearing."""

    readiness_calls: int = 0
    hearing_opens: int = 0
    refusals: int = 0
    relaying: threading.Event = field(default_factory=threading.Event)
    hearing: RecordingHearing = field(default_factory=RecordingHearing)
    readiness_unavailable: bool = False
    local_hearing_ready: bool = True
    heard_with: list[SpeechTokens] = field(default_factory=list[SpeechTokens])

    async def readiness(self) -> CoPresenterReadiness:
        self.readiness_calls += 1
        if self.readiness_unavailable:
            raise CoPresenterUnavailableError
        return CoPresenterReadiness(
            local_hearing_ready=self.local_hearing_ready,
        )

    async def relay(self, hearing: Hearing) -> None:
        """Take frames, answer each with the next event, and end as the relay does."""
        assert hearing.language == "de"
        self.heard_with.append(await hearing.tokens())
        self.hearing_opens += 1
        self.relaying.set()
        try:
            while await self._answered_one_frame(
                hearing.browser, hearing.ended, hearing.heard
            ):
                pass
        finally:
            self.hearing.closed += 1

    async def _answered_one_frame(
        self,
        browser: HearingSocket,
        ended: asyncio.Event,
        heard: Callable[[HearingTranscript], Awaitable[None]],
    ) -> bool:
        message = asyncio.ensure_future(browser.receive())
        stop = asyncio.ensure_future(ended.wait())
        try:
            await asyncio.wait({message, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in (message, stop):
                pending.cancel()
            await asyncio.gather(message, stop, return_exceptions=True)
        if stop.done() and not stop.cancelled():
            await browser.close(HopClose.NORMAL)
            return False
        received = message.result()
        if received["type"] == "websocket.disconnect":
            return False
        frame = received.get("bytes")
        if not isinstance(frame, bytes):
            await browser.close(HopClose.TEXT_FRAME)
            return False
        self.hearing.frames.append(frame)
        return await self._reply(browser, heard)

    async def _reply(
        self,
        browser: HearingSocket,
        heard: Callable[[HearingTranscript], Awaitable[None]],
    ) -> bool:
        if not self.hearing.events:
            return True
        event = self.hearing.events.pop(0)
        if isinstance(event, RuntimeError):
            raise event
        if event is None:
            await browser.close(HopClose.SERVICE_FAILED)
            return False
        await heard(event)
        return True

    async def refuse(
        self, browser: HearingSocket, unavailable: CoPresenterUnavailableError
    ) -> None:
        self.refusals += 1
        await browser.close(HopClose.SERVICE_FAILED)


@dataclass
class RecordingAnswers:
    """The gateway's text, behind the real application use case."""

    messages: list[str] = field(default_factory=list[str])
    persons: list[AskingPerson] = field(default_factory=list[AskingPerson])
    exits: int = 0
    hold: bool = False
    unavailable: BaseException | None = None
    deltas: list[str] = field(default_factory=lambda: ["Eine Antwort."])
    busy_events: int | None = None
    event_hook: Callable[[int], None] | None = None
    generated_events: int = 0
    reader_closed: bool = False
    reader_closed_before_context_exit: bool = False

    def answer(
        self, *, message: str, person: AskingPerson
    ) -> AbstractAsyncContextManager[AsyncIterator[str]]:
        @asynccontextmanager
        async def operation() -> AsyncGenerator[AsyncIterator[str]]:
            self.messages.append(message)
            self.persons.append(person)
            if self.unavailable is not None:
                raise self.unavailable

            async def texts() -> AsyncIterator[str]:
                try:
                    if self.busy_events is not None:
                        for index in range(self.busy_events):
                            if self.event_hook is not None:
                                self.event_hook(index)
                            self.generated_events += 1
                            yield f"Antwort {index} "
                            await asyncio.sleep(0)
                        return
                    for delta in self.deltas:
                        yield delta
                        if self.hold:
                            await asyncio.Future()
                finally:
                    self.reader_closed = True

            try:
                yield texts()
            finally:
                self.reader_closed_before_context_exit = self.reader_closed
                self.exits += 1

        return operation()


@dataclass
class FakeSpeaking:
    """Speaks every sentence as the same WAV header, and remembers what it spoke."""

    spoken: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    fails_at: int | None = None
    spoken_with: list[SpeechTokens] = field(default_factory=list[SpeechTokens])

    async def speak(self, text: str, language: str, tokens: SpeechTokens) -> bytes:
        self.spoken_with.append(tokens)
        if self.fails_at == len(self.spoken):
            raise CoPresenterUnavailableError
        self.spoken.append((text, language))
        return b"RIFF"


@dataclass
class FakePersonAccess:
    """Gives every session the groups of the API group, or refuses it."""

    refusal: AccessRefusal | None = None
    unavailable: bool = False
    raises: BaseException | None = None
    sessions: list[str] = field(default_factory=list[str])

    async def groups_of(self, session_id: str) -> frozenset[str] | AccessRefusal:
        self.sessions.append(session_id)
        if self.raises is not None:
            raise self.raises
        if self.unavailable:
            raise CoPresenterUnavailableError
        return self.refusal or frozenset({AN_API_GROUP})

    async def speech_tokens_of(self, session_id: str) -> SpeechTokens | AccessRefusal:
        self.sessions.append(session_id)
        if self.unavailable:
            raise CoPresenterUnavailableError
        return self.refusal or SpeechTokens(person="a-person", workload="a-workload")


@dataclass(kw_only=True)
class PrivateFakes:
    """One fake for each port the use case reaches through."""

    answers: RecordingAnswers = field(default_factory=RecordingAnswers)
    speech: RecordingSpeech = field(default_factory=RecordingSpeech)
    speaking: FakeSpeaking = field(default_factory=FakeSpeaking)
    person_access: FakePersonAccess = field(default_factory=FakePersonAccess)
    texts: FakeDeckTexts = field(default_factory=FakeDeckTexts)


class NoTalks:
    """The talks of a use whose test drives no talk: asked to run one, it fails."""

    async def run(self, talk: Talk) -> None:
        message = f"no talk runs here: {talk.session_id}"
        raise AssertionError(message)


def a_use(fakes: PrivateFakes, decks: FakeDeckStore) -> CoPresenterUse:
    sources = FakeSourceStore(sources=[A_SOURCE])
    return CoPresenterUse(
        answers=fakes.answers,
        speech=fakes.speech,
        decks=decks,
        sources=sources,
        texts=fakes.texts,
        boundaries=split_sentences,
        speaking=fakes.speaking,
        person_access=fakes.person_access,
        talks=NoTalks(),
    )


class _SurfaceKnobs(TypedDict, total=False):
    """What a scenario varies of the surface the talk host serves."""

    delay: Callable[[float], Awaitable[None]]
    limiter: AskLimiter | None
    deadline_seconds: float
    stopping: Callable[[], bool]
    browser_origin: str


def a_copresenter_talk_host(
    *,
    users: FakeUserStore | None = None,
    decks: FakeDeckStore | None = None,
    **knobs: Unpack[_SurfaceKnobs],
) -> tuple[Lobby, PrivateFakes, FrozenClock]:
    private = PrivateFakes()
    people = a_crowd(users)
    app = a_talk_app(
        people=people,
        copresenter=CoPresenterSurface(
            use=a_use(private, decks or the_admins_decks()),
            limiter=knobs.get("limiter") or FakeAskLimiter(),
            browser_origin=knobs.get("browser_origin", TALK_ORIGIN),
            deadline_seconds=knobs.get("deadline_seconds", AN_ANSWER_DEADLINE_SECONDS),
            delay=knobs.get("delay", asyncio.sleep),
            stopping=knobs.get("stopping", never_stopping),
        ),
    )
    browser = a_browser_at(
        app,
        people=people,
        base_url=A_TALK_ADDRESS,
        headers=A_BROWSERS_HEADERS,
    )
    return browser, private, people.clock


def two_hosts_with_a_copresenter(
    engine: Engine, delay: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> tuple[Hosts, PrivateFakes]:
    """Both hosts, the talk host serving the co-presenter over private fakes."""
    private = PrivateFakes()
    surface = CoPresenterSurface(
        use=a_use(private, the_admins_decks()),
        limiter=FakeAskLimiter(),
        browser_origin=TALK_ORIGIN,
        deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
        delay=delay,
    )
    hosts = two_hosts(engine, copresenter=lambda _store, _sessions, _auth: surface)
    return hosts, private


def ask(client: TestClient, body: Mapping[str, object] = QUESTION) -> Response:
    return client.post("/copresenter/ask", json=body)


def who(
    client: TestClient,
    deck: str | None = A_DECK,
    *,
    headers: Mapping[str, str] | None = None,
) -> Response:
    params = {} if deck is None else {"deck": deck}
    return client.get("/copresenter/who", params=params, headers=headers)


@dataclass
class ManualDeadline:
    """A deadline released from the test without sleeping or resetting it."""

    started: threading.Event = field(default_factory=threading.Event)
    _checks: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None], float]] = (
        field(
            default_factory=list[
                tuple[asyncio.AbstractEventLoop, asyncio.Future[None], float]
            ]
        )
    )
    _waiting: threading.Condition = field(default_factory=threading.Condition)

    async def wait(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        check = loop.create_future()
        with self._waiting:
            self._checks.append((loop, check, seconds))
            self.started.set()
            self._waiting.notify_all()
        await asyncio.shield(check)

    def waiting(self, seconds: float, *, timeout: float = 10) -> None:
        """Return once a wait of this length is waiting."""
        with self._waiting:
            assert self._waiting.wait_for(
                lambda: any(wait[2] == seconds for wait in self._checks), timeout
            )

    def release(self, seconds: float) -> None:
        """Release every wait of this length, once one is waiting."""
        self.waiting(seconds)
        with self._waiting:
            released = [wait for wait in self._checks if wait[2] == seconds]
            self._checks = [wait for wait in self._checks if wait[2] != seconds]
        for loop, check, _seconds in released:
            loop.call_soon_threadsafe(_complete, check)

    def release_check(self) -> None:
        """Release every session check that waits."""
        self.release(CHECK_INTERVAL_SECONDS)

    def release_first(self) -> None:
        with self._waiting:
            loop, check, _seconds = self._checks.pop(0)
        loop.call_soon_threadsafe(_complete, check)


def _complete(check: asyncio.Future[None]) -> None:
    if not check.done():
        check.set_result(None)


type Gateway = FakeGateway | HeldTransport | RefusingTransport

ACCESS: Final = "person-access-MARKER"
REFRESH: Final = "refresh-MARKER"
ROTATED: Final = "rotated-MARKER"
REPLY_BODY: Final = "reply-body-MARKER"
ADMIN_GROUPS: Final = ["/apps/presentator", "/apps/presentator/admin"]
API_MEMBER_GROUPS: Final = [*ADMIN_GROUPS, AN_API_GROUP]
THE_ASKED_DECK: Final = {**SPOKEN_QUESTION, "deck": A_TALKED_DECK}
TWO_SENTENCES: Final = "Erster Satz. Zweiter Satz."
_SECOND_REFRESH: Final = 2


def a_good_gateway() -> Gateway:
    return FakeGateway(completion("Ein Satz. Noch einer."))


class RecordingLimiter(FakeAskLimiter):
    """The limiter in memory, remembering which sessions asked it for a ticket."""

    def __init__(self) -> None:
        """Start with no session having asked."""
        super().__init__()
        self.session_ids: list[str] = []

    async def admit(self, session_id: str) -> FakeAskTicket | RetryAfter:
        self.session_ids.append(session_id)
        return await super().admit(session_id)


class RecordingLogs(logging.Handler):
    """Every record any logger raises while an ask runs."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        super().__init__(logging.NOTSET)
        self.records: list[logging.LogRecord] = []
        self._recorded = threading.Condition()

    def emit(self, record: logging.LogRecord) -> None:
        with self._recorded:
            self.records.append(record)
            self._recorded.notify_all()

    def wait_for(self, message: str, timeout: float) -> bool:
        """Whether a record with this message is raised within the timeout."""
        with self._recorded:
            return self._recorded.wait_for(
                lambda: any(record.getMessage() == message for record in self.records),
                timeout,
            )


class WitnessedAnswers:
    """The real answerer, keeping every error it lets out for the leak check."""

    def __init__(self, answers: AgentAnswers, errors: list[BaseException]) -> None:
        """Wrap these answers."""
        self._answers = answers
        self._errors = errors

    @asynccontextmanager
    async def answer(
        self, *, message: str, person: AskingPerson
    ) -> AsyncGenerator[AsyncIterator[str | ShowSlide]]:
        try:
            async with self._answers.answer(message=message, person=person) as events:
                yield events
        except BaseException as error:
            self._errors.append(error)
            raise


class WitnessedAccess:
    """The real group read, keeping every error it lets out for the leak check."""

    def __init__(self, access: PersonAccess, errors: list[BaseException]) -> None:
        """Wrap this access."""
        self._access = access
        self._errors = errors

    async def groups_of(self, session_id: str) -> frozenset[str] | AccessRefusal:
        try:
            return await self._access.groups_of(session_id)
        except BaseException as error:
            self._errors.append(error)
            raise

    async def speech_tokens_of(self, session_id: str) -> SpeechTokens | AccessRefusal:
        try:
            return await self._access.speech_tokens_of(session_id)
        except BaseException as error:
            self._errors.append(error)
            raise


@dataclass
class Run:
    """One ask by a signed-in admin, and everything that could have seen it."""

    response: Response
    hosts: Hosts
    gateway: Gateway
    fakes: PrivateFakes
    talk: TestClient
    limiter: RecordingLimiter
    logged: list[logging.LogRecord]
    grants_before: list[str] = field(default_factory=list[str])
    errors: list[BaseException] = field(default_factory=list[BaseException])

    @property
    def events(self) -> list[str]:
        return re.findall(r"^event: (\w+)$", self.response.text, re.MULTILINE)

    @property
    def grants_since_sign_in(self) -> list[str]:
        return grant_types(self.hosts.issuer)[len(self.grants_before) :]

    def error_payload(self) -> dict[str, str]:
        (payload,) = re.findall(
            r"^event: error\ndata: (.*)$", self.response.text, re.MULTILINE
        )
        return json.loads(payload)


def a_gateway_error(error_type: str) -> bytes:
    """A gateway reply body that names its error type."""
    return json.dumps({"error": {"type": error_type, "code": "422"}}).encode()


def delete_the_sessions(hosts: Hosts) -> None:
    with hosts.database.begin() as connection:
        connection.execute(text("DELETE FROM sessions"))


def the_session_ends_during_the_grant(hosts: Hosts) -> None:
    hosts.issuer.before_exchange = lambda _request: delete_the_sessions(hosts)


def at_the_second_refresh(hosts: Hosts, act: Callable[[Hosts], None]) -> None:
    """Run `act` inside the second refresh grant, as a reopening's token read."""
    refreshes = 0

    def hook(request: TokenRequest) -> None:
        nonlocal refreshes
        if request.form["grant_type"] == "refresh_token":
            refreshes += 1
            if refreshes == _SECOND_REFRESH:
                act(hosts)

    hosts.issuer.before_exchange = hook


def the_session_ends_at_the_reopening(hosts: Hosts) -> None:
    at_the_second_refresh(hosts, delete_the_sessions)


def the_token_endpoint_goes_down(hosts: Hosts) -> None:
    hosts.issuer.token_endpoint_down = True


def the_token_thread_fails(hosts: Hosts) -> None:
    def fail(_request: TokenRequest) -> None:
        raise RuntimeError(ACCESS)

    hosts.issuer.before_exchange = fail


def the_refresh_token_is_revoked(hosts: Hosts) -> None:
    del hosts.issuer.refresh_tokens[REFRESH]


def nothing_happens(_hosts: Hosts) -> None:
    return None


@dataclass(frozen=True, kw_only=True)
class Scenario:
    """What differs from the happy path: one factor at a time."""

    gateway: Callable[[], Gateway] = a_good_gateway
    refresh_token: str | None = REFRESH
    groups: list[str] = field(default_factory=lambda: list(API_MEMBER_GROUPS))
    before_ask: Callable[[Hosts], None] = nothing_happens
    texts: DeckTexts | None = None
    delay: Callable[[Gateway, Hosts, float], Awaitable[None]] | None = None
    body: Mapping[str, object] = field(default_factory=lambda: dict(THE_ASKED_DECK))
    sources: list[Source] | None = None
    arrange: Callable[[Hosts], None] = nothing_happens
    speaking_fails_at: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict[str, str])


def _access_over(auth: WebAuth, sessions: PostgresSessions) -> SessionAccess:
    return SessionAccess(
        auth.relying_party,
        sessions,
        auth.config,
        speech_scope=A_SPEECH_SCOPE,
    )


def the_fakes_of(scenario: Scenario) -> PrivateFakes:
    fakes = PrivateFakes()
    fakes.speaking.fails_at = scenario.speaking_fails_at
    return fakes


def arrange_the_issuer(hosts: Hosts, scenario: Scenario) -> None:
    hosts.issuer.refresh_answer_members["access_token"] = ACCESS
    hosts.issuer.refresh_answer_members["refresh_token"] = ROTATED
    hands_out_the_refresh_token(hosts.issuer, scenario.refresh_token)
    scenario.arrange(hosts)


def drive(engine: Engine, scenario: Scenario = Scenario()) -> Run:
    """Sign an admin in at the talk host, then ask once."""
    gateway = scenario.gateway()
    limiter = RecordingLimiter()
    fakes = the_fakes_of(scenario)
    hosts_made: list[Hosts] = []
    errors: list[BaseException] = []

    async def wait(seconds: float) -> None:
        if scenario.delay is None:
            await asyncio.sleep(seconds)
        else:
            await scenario.delay(gateway, hosts_made[0], seconds)

    def surface(
        store: FakeDeckStore, sessions: PostgresSessions, auth: WebAuth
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
                speech=fakes.speech,
                decks=store,
                sources=FakeSourceStore(sources=scenario.sources or [A_SOURCE]),
                texts=scenario.texts or fakes.texts,
                boundaries=split_sentences,
                speaking=fakes.speaking,
                person_access=WitnessedAccess(_access_over(auth, sessions), errors),
                talks=NoTalks(),
            ),
            limiter=limiter,
            browser_origin=A_TALK_ADDRESS,
            deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
            delay=wait,
        )

    hosts = two_hosts(engine, copresenter=surface)
    hosts_made.append(hosts)
    talk, grants_before, response, logged = sign_in_and_ask(hosts, scenario)
    return Run(
        response,
        hosts,
        gateway,
        fakes,
        talk,
        limiter,
        logged,
        grants_before,
        errors,
    )


def sign_in_and_ask(
    hosts: Hosts, scenario: Scenario
) -> tuple[TestClient, list[str], Response, list[logging.LogRecord]]:
    """Arrange the issuer, sign the admin in at the talk host and ask once."""
    arrange_the_issuer(hosts, scenario)
    talk = hosts.browser(A_TALK_ADDRESS, headers=A_BROWSERS_HEADERS)
    hosts.sign_in(talk, A_TALK_ADDRESS, subject=A.id, groups=scenario.groups)
    grants_before = grant_types(hosts.issuer)
    scenario.before_ask(hosts)
    response, logged = ask_recording_logs(talk, scenario)
    return talk, grants_before, response, logged


def ask_recording_logs(
    talk: TestClient, scenario: Scenario
) -> tuple[Response, list[logging.LogRecord]]:
    """One ask with every logger at DEBUG; the response and each record raised."""
    logs = RecordingLogs()
    root = logging.getLogger()
    level = root.level
    root.addHandler(logs)
    root.setLevel(logging.DEBUG)
    try:
        response = ask_as_asked(talk, scenario.body, scenario.headers)
    finally:
        root.removeHandler(logs)
        root.setLevel(level)
    return response, logs.records


def ask_as_asked(
    talk: TestClient,
    body: Mapping[str, object] = THE_ASKED_DECK,
    headers: Mapping[str, str] | None = None,
) -> Response:
    return talk.post(ASK, json=body, headers=headers)


A_DECK_WORDS: Final = tuple(
    word for slide in A_DECK_TEXT.slides for word in (slide.body, slide.notes) if word
)
