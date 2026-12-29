"""The co-presenter drive over two real hosts and a faked issuer."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from agents.backend.fake_gateway import FakeGateway, completion

from presentator.api.copresenter import CoPresenterSurface
from presentator.api.health import Stopping
from presentator.application.copresenter import CoPresenterUse
from presentator.contracts.copresenter import (
    TALK_DRAIN_SECONDS,
    AccessRefusal,
    AskingPerson,
    CoPresenterReadiness,
    CoPresenterUnavailableError,
    RetryAfter,
    ShowSlide,
    SpeechTokens,
    SpokenSound,
)
from presentator.contracts.decks import Source
from presentator.host.config import Settings
from presentator.host.copresenter_surface import SurfaceOwners, copresenter_surface
from tests.presentator.agent.support.transports import HeldTransport, RefusingTransport
from tests.presentator.application.support.ask_leases import (
    FakeAskLimiter,
    FakeAskTicket,
)
from tests.presentator.application.support.fakes import (
    FakeDeckStore,
    FakeSourceStore,
)
from tests.support.copresenter_support import A_SOURCE, ASK, SPOKEN_QUESTION
from tests.support.deck_text_support import A_DECK_TEXT, FakeDeckTexts
from tests.support.instance_settings import a_settings
from tests.support.lobby import (
    A_BROWSERS_HEADERS,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    AN_API_GROUP,
)
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
from tests.support.sign_in_support import grant_types, hands_out_the_refresh_token
from tests.support.speech_answers import a_speech_service
from tests.support.talk_support import A_DECK as A_TALKED_DECK
from tests.support.talk_support import A, Hosts, SurfaceFactory, two_hosts

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Mapping,
    )
    from datetime import timedelta

    from fastapi.testclient import TestClient
    from httpx2 import Response
    from speech_client.testing import FakeSpeechService
    from webauth.oidc import TokenRequest
    from webauth.ports import SessionRecordStore
    from webauth.web_auth import WebAuth

    from presentator.api.copresenter import Delay
    from presentator.ports.copresenter import (
        AgentAnswers,
        AskLimiter,
        DeckTexts,
        Hearing,
        HearingSocket,
        PersonAccess,
        Speaking,
    )
    from presentator.ports.copresenter import SpeechHearing as SpeechHearingPort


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


@dataclass(frozen=True)
class LeaseOf:
    """The one limiter a test holds, as the lease the composition asks for."""

    limiter: AskLimiter

    def ask_limiter(self, *, lasts: timedelta) -> AskLimiter:
        """The limiter itself, whatever the lease would last."""
        del lasts
        return self.limiter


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


class WitnessedSpeaking:
    """The real speaking, keeping every error it lets out for the leak check."""

    def __init__(self, speaking: Speaking, errors: list[BaseException]) -> None:
        """Wrap this speaking."""
        self._speaking = speaking
        self._errors = errors

    async def speak(
        self, text: str, language: str, tokens: SpeechTokens
    ) -> SpokenSound:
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


def witnessed(
    surface: CoPresenterSurface, errors: list[BaseException]
) -> CoPresenterSurface:
    """The composed surface, each port that reaches a person or the service watched."""
    use = surface.use
    return replace(
        surface,
        use=replace(
            use,
            answers=WitnessedAnswers(use.answers, errors),
            speech=WitnessedSpeech(use.speech, errors),
            speaking=WitnessedSpeaking(use.speaking, errors),
            person_access=WitnessedAccess(use.person_access, errors),
        ),
    )


def unchanged(use: CoPresenterUse) -> CoPresenterUse:
    """A use with none of its adapters stood in for."""
    return use


@dataclass(frozen=True, kw_only=True)
class SurfaceFakes:
    """What a test passes `copresenter_surface` at the call site."""

    settings: Settings
    gateway: Gateway
    limiter: AskLimiter
    delay: Delay
    errors: list[BaseException]
    stopping: Stopping = field(default_factory=Stopping)
    sources: list[Source] = field(default_factory=lambda: [A_SOURCE])
    texts: DeckTexts = field(default_factory=FakeDeckTexts)
    stand_in: Callable[[CoPresenterUse], CoPresenterUse] = unchanged
    """Replaces composed adapters, for the instance a test keeps stalled or short."""


def settings_over(
    speech_origin: str,
    *,
    drain_seconds: float = TALK_DRAIN_SECONDS,
    speech_scope: str = A_SPEECH_SCOPE,
) -> Settings:
    """The instance's settings, speaking to this origin."""
    settings = a_settings()
    return settings.model_copy(
        update={
            "speech_service": speech_origin,
            "talk_drain_seconds": drain_seconds,
            "realm": settings.realm.model_copy(update={"speech_scope": speech_scope}),
        }
    )


def a_surface_factory(fakes: SurfaceFakes) -> SurfaceFactory:
    """The talk host's surface, composed by `copresenter_surface` over these fakes."""

    def surface(
        store: FakeDeckStore, sessions: SessionRecordStore, auth: WebAuth
    ) -> CoPresenterSurface:
        built = copresenter_surface(
            fakes.settings,
            SurfaceOwners(
                sessions=sessions,
                decks=store,
                sources=FakeSourceStore(sources=fakes.sources),
                web_auth=auth,
                texts=fakes.texts,
                ask_leases=LeaseOf(fakes.limiter),
                stopping=fakes.stopping,
            ),
            gateway_transport=fakes.gateway,
            delay=fakes.delay,
        )
        composed = replace(built.surface, use=fakes.stand_in(built.surface.use))
        return witnessed(composed, fakes.errors)

    return surface


@dataclass
class Run:
    """One ask by a signed-in admin, and everything that could have seen it."""

    response: Response
    hosts: Hosts
    gateway: Gateway
    service: FakeSpeechService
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
    for session in hosts.held.held_sessions():
        hosts.stores.sessions.delete(session.id)


def the_session_ends_during_the_grant(hosts: Hosts) -> None:
    hosts.issuer.before_exchange = lambda _request: delete_the_sessions(hosts)


def at_the_refresh(hosts: Hosts, number: int, act: Callable[[Hosts], None]) -> None:
    """Run `act` inside the refresh grant of this 1-based number, counted from now."""
    refreshes = 0

    def hook(request: TokenRequest) -> None:
        nonlocal refreshes
        if request.form["grant_type"] == "refresh_token":
            refreshes += 1
            if refreshes == number:
                act(hosts)

    hosts.issuer.before_exchange = hook


def at_the_second_refresh(hosts: Hosts, act: Callable[[Hosts], None]) -> None:
    """Run `act` inside the second refresh grant, as a reopening's token read."""
    at_the_refresh(hosts, _SECOND_REFRESH, act)


def the_session_ends_at_the_reopening(hosts: Hosts) -> None:
    at_the_second_refresh(hosts, delete_the_sessions)


def the_token_endpoint_goes_down(hosts: Hosts) -> None:
    hosts.issuer.token_endpoint_down = True


def the_token_thread_fails(hosts: Hosts) -> None:
    def fail(_request: TokenRequest) -> None:
        raise RuntimeError(ACCESS)

    hosts.issuer.before_exchange = fail


def the_sso_session_ends(hosts: Hosts) -> None:
    """The issuer refuses every refresh token from now on as `invalid_grant`."""
    hosts.issuer.end_sso_session()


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
    service: Callable[[], FakeSpeechService] = a_speech_service
    body: Mapping[str, object] = field(default_factory=lambda: dict(THE_ASKED_DECK))
    sources: list[Source] | None = None
    arrange: Callable[[Hosts], None] = nothing_happens
    headers: Mapping[str, str] = field(default_factory=dict[str, str])


def arrange_the_issuer(hosts: Hosts, scenario: Scenario) -> None:
    hosts.issuer.refresh_answer_members["access_token"] = ACCESS
    hosts.issuer.refresh_answer_members["refresh_token"] = ROTATED
    hands_out_the_refresh_token(hosts.issuer, scenario.refresh_token)
    scenario.arrange(hosts)


def drive(scenario: Scenario = Scenario()) -> Run:
    """Sign an admin in at the talk host, then ask once."""
    gateway = scenario.gateway()
    service = scenario.service()
    limiter = RecordingLimiter()
    hosts_made: list[Hosts] = []
    errors: list[BaseException] = []

    async def wait(seconds: float) -> None:
        if scenario.delay is None:
            await asyncio.sleep(seconds)
        else:
            await scenario.delay(gateway, hosts_made[0], seconds)

    with service:
        hosts = two_hosts(
            copresenter=a_surface_factory(
                SurfaceFakes(
                    settings=settings_over(service.origin),
                    gateway=gateway,
                    limiter=limiter,
                    delay=wait,
                    errors=errors,
                    sources=scenario.sources or [A_SOURCE],
                    texts=scenario.texts or FakeDeckTexts(),
                )
            )
        )
        hosts_made.append(hosts)
        talk, grants_before, response, logged = sign_in_and_ask(hosts, scenario)
    return Run(
        response,
        hosts,
        gateway,
        service,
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
