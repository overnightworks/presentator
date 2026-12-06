"""The co-presenter drive over two real hosts and a faked issuer."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from agents.backend.fake_gateway import FakeGateway, completion
from sqlalchemy import text

from presentator.adapters.sentences import split_sentences
from presentator.adapters.session_access import SessionAccess
from presentator.agent.backend import GatewayAnswerer, copresenter_gateway
from presentator.api.copresenter import CoPresenterSurface
from presentator.application.copresenter import CoPresenterUse
from presentator.contracts.copresenter import (
    AccessRefusal,
    AskingPerson,
    RetryAfter,
    ShowSlide,
    SpeechTokens,
)
from presentator.contracts.decks import Source
from tests.presentator.agent.support.transports import HeldTransport, RefusingTransport
from tests.presentator.application.support.ask_leases import (
    FakeAskLimiter,
    FakeAskTicket,
)
from tests.presentator.application.support.fakes import (
    FakeDeckStore,
    FakeSourceStore,
)
from tests.support.copresenter_support import (
    A_SOURCE,
    AN_ANSWER_DEADLINE_SECONDS,
    ASK,
    SPOKEN_QUESTION,
    TALK_ORIGIN,
    NoTalks,
    PrivateFakes,
    a_use,
    the_admins_decks,
)
from tests.support.deck_text_support import A_DECK_TEXT
from tests.support.instance_settings import an_agent_config
from tests.support.lobby import (
    A_BROWSERS_HEADERS,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    AN_API_GROUP,
)
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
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
        PersonAccess,
    )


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


type Gateway = FakeGateway | HeldTransport | RefusingTransport


ACCESS: Final = "person-access-MARKER"


REFRESH: Final = "refresh-MARKER"


ROTATED: Final = "rotated-MARKER"


REPLY_BODY: Final = "reply-body-MARKER"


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
