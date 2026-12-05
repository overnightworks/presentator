"""Shared arrangement for the sign-in tests: a lobby, a fake issuer, real stores."""

import asyncio
import json
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache, partial
from http import HTTPStatus
from typing import Literal, override

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response as BrowserAnswer
from pydantic import SecretStr
from sqlalchemy import Engine, text
from webauth.config import WebAuthConfig
from webauth.oidc import (
    OidcRelyingParty,
    TokenEndpointAnswer,
    TokenRequest,
    TokenRequestPost,
)
from webauth.ports import (
    AccountEvent,
    AuditSink,
    SessionRecord,
    SessionRecordStore,
    SessionSummary,
    SignInStores,
    SignInTransaction,
)
from webauth_testing import ABSENT, FakeIssuer

from presentator.adapters.postgres.accounts import PostgresSubjectUserStore
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.api.auth import PeopleAccess
from presentator.application.preferences import Preferences
from presentator.ports.copresenter import DeckTexts
from tests.presentator.application.support.fakes import FakePeople, FrozenClock
from tests.presentator.application.support.person_instance_support import an_instance
from tests.support.deck_owners import DeckOwners
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    A_CLIENT_ID,
    AN_ISSUER,
    Lobby,
    NoSignInTransaction,
    SigningIn,
    a_client,
    a_crowd,
    a_relying_party,
    an_admin_people,
    an_issuer_calls,
)
from tests.support.lobby_app import a_browser_at, a_lobby_app

MEMBER = ["/apps/presentator"]
ADMIN = ["/apps/presentator", "/apps/presentator/admin"]
_COUNTS = {
    "users": text("SELECT count(*) FROM users"),
    "sessions": text("SELECT count(*) FROM sessions"),
}
_ACCESS_TOKEN_LIFETIME_SECONDS = 300
CLIENT_CREDENTIALS = "client_credentials"


class WorkloadRefusals:
    """The token endpoint of a scene: the package issuer and refusals it cannot give.

    A workload grant the package refuses itself (`service_accounts_enabled` off)
    needs nothing here; a refusal of another kind, with a description of the
    test's own, is set with `refuse`.
    """

    def __init__(self, issuer: FakeIssuer) -> None:
        """Wrap `issuer`; no workload grant is refused until a test says so."""
        self._issuer = issuer
        self._refusal: tuple[str, str] | None = None

    def refuse(self, error: str, description: str) -> None:
        """Answer every later workload grant with 400, `error` and `description`."""
        self._refusal = (error, description)

    def post_token_request(self, request: TokenRequest) -> TokenEndpointAnswer:
        answer = self._issuer.post_token_request(request)
        if self._refusal is None or request.form["grant_type"] != CLIENT_CREDENTIALS:
            return answer
        error, description = self._refusal
        document = {"error": error, "error_description": description}
        return TokenEndpointAnswer(
            HTTPStatus.BAD_REQUEST, json.dumps(document).encode()
        )


def refusing_workload_grants_as_the_package_does(issuer: FakeIssuer) -> None:
    """Make the issuer refuse every later workload grant as the realm does."""
    issuer.service_accounts_enabled = False


@cache
def the_package_refusal_description() -> str:
    """The `error_description` the package's issuer gives a refused workload grant."""
    issuer = FakeIssuer(issuer=AN_ISSUER, client_id=A_CLIENT_ID, clock=lambda: 0.0)
    refusing_workload_grants_as_the_package_does(issuer)
    request = TokenRequest(
        url=AN_ISSUER,
        form={"grant_type": CLIENT_CREDENTIALS},
        authorization=SecretStr(""),
    )
    document = json.loads(issuer.post_token_request(request).body)
    return str(document["error_description"])


def an_issuer(clock: FrozenClock) -> FakeIssuer:
    """The issuer of the lobby's realm, issuing at the instant `clock` reads."""
    issuer = FakeIssuer(
        issuer=AN_ISSUER,
        client_id=A_CLIENT_ID,
        clock=lambda: clock.now().timestamp(),
    )
    # A workload token with no expiry is never reused, so every opening of a
    # hearing asks the issuer again.
    issuer.workload_answer_members["expires_in"] = ABSENT
    return issuer


def the_query_of_signing_in(
    issuer: FakeIssuer,
    authorization_url: str,
    *,
    subject: str,
    groups: list[str],
    username: str | None,
) -> str:
    """What the issuer sends the browser back with, after `subject` signs in."""
    return issuer.authorize(
        authorization_url,
        subject=subject,
        claims=_the_claims_of_signing_in(groups, username),
    )


def knows_the_person_signed_in_elsewhere(
    issuer: FakeIssuer,
    refresh_token: str,
    *,
    subject: str,
    groups: list[str],
    username: str | None,
) -> None:
    """Make the issuer renew `refresh_token` for `subject` as a sign-in would."""
    issuer.refresh_tokens[refresh_token] = subject
    issuer.subject_claims[subject] = _the_claims_of_signing_in(groups, username)


def _the_claims_of_signing_in(
    groups: list[str], username: str | None
) -> dict[str, object]:
    return {
        "groups": groups,
        "preferred_username": ABSENT if username is None else username,
    }


def hands_out_the_refresh_token(issuer: FakeIssuer, refresh_token: str | None) -> None:
    """Answer every later code exchange with this refresh token, or with none."""
    issuer.code_answer_members["refresh_token"] = (
        ABSENT if refresh_token is None else refresh_token
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AccessTokenClaims:
    """What an access token states, as a client other than the realm's own holds it.

    It is issued by `realm` to `authorized_party` and names `audience`
    (`client_id` by default). `agent` is the owner's subject and the name an
    own-account agent's token states about itself.
    """

    subject: str
    groups: list[str]
    authorized_party: str
    realm: str = AN_ISSUER
    client_id: str = A_CLIENT_ID
    audience: str | None = None
    scope: str | None = None
    agent: tuple[str, str] | None = None


def an_access_token(issuer: FakeIssuer, now: datetime, token: AccessTokenClaims) -> str:
    """An access token issued at `now` stating `token`."""
    issued_at = int(now.timestamp())
    claims: dict[str, object] = {
        "iss": token.realm,
        "aud": token.client_id if token.audience is None else token.audience,
        "azp": token.authorized_party,
        "sub": token.subject,
        "iat": issued_at,
        "exp": issued_at + _ACCESS_TOKEN_LIFETIME_SECONDS,
        "groups": token.groups,
    }
    if token.scope is not None:
        claims["scope"] = token.scope
    if token.agent is not None:
        claims["agent_owner"], claims["agent_name"] = token.agent
    return issuer.sign(claims, header={"typ": "at+jwt"})


def a_logout_token(
    issuer: FakeIssuer, now: datetime, subject: str, *, seconds_ago: int = 0
) -> str:
    """A Logout Token for `subject` issued `seconds_ago` before `now`."""
    return issuer.logout_token(
        subject, claims={"iat": int(now.timestamp()) - seconds_ago}
    )


def grant_types(issuer: FakeIssuer) -> list[str]:
    """The grant type of every request the token endpoint has answered, in order."""
    return [request.form["grant_type"] for request in issuer.requests]


def workload_scopes(issuer: FakeIssuer) -> list[str]:
    """The scope of every workload grant the token endpoint has answered."""
    return [
        request.form["scope"]
        for request in issuer.requests
        if request.form["grant_type"] == CLIENT_CREDENTIALS
    ]


def on_an_event_loop() -> bool:
    """Whether the caller runs on an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@dataclass
class RecordingAudit:
    """The audit lines a sign-in wrote."""

    events: list[AccountEvent] = field(default_factory=list[AccountEvent])

    def account_event(self, event: AccountEvent) -> None:
        self.events.append(event)


@dataclass(frozen=True)
class SessionsAround(SessionRecordStore):
    """The real session store; a subclass overrides the one call a test breaks."""

    real: SessionRecordStore

    @override
    def create(
        self,
        user_id: str,
        *,
        session_id: str,
        now: datetime,
        expires_at: datetime,
        refresh_token: SecretStr | None,
        id_token: SecretStr | None,
        account_language: str | None,
    ) -> SessionRecord:
        return self.real.create(
            user_id,
            session_id=session_id,
            now=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
        )

    @override
    def load(self, session_id: str) -> SessionRecord | None:
        return self.real.load(session_id)

    @override
    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        return self.real.touch(session_id, expires_at=expires_at)

    @override
    def replace_refresh_token(
        self, session_id: str, *, refresh_token: SecretStr
    ) -> bool:
        return self.real.replace_refresh_token(session_id, refresh_token=refresh_token)

    @override
    def delete(self, session_id: str) -> None:
        self.real.delete(session_id)

    @override
    def delete_for_user(self, user_id: str) -> int:
        return self.real.delete_for_user(user_id)

    @override
    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        return self.real.summaries_for_user(user_id)

    @override
    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        self.real.prune_overflow(user_id, keep_newest)


@dataclass(frozen=True, slots=True, kw_only=True)
class Scene:
    """A lobby that signs people in through a fake issuer, over real stores."""

    lobby: Lobby
    issuer: FakeIssuer
    workload_refusals: WorkloadRefusals
    engine: Engine
    users: PostgresSubjectUserStore
    audit: RecordingAudit
    sessions: PostgresSessions
    relying_party: OidcRelyingParty
    config: WebAuthConfig
    clock: FrozenClock
    lobby_for_a_host: Callable[[], FastAPI]
    """Another app over the same stores, for `served_by_host` to front."""

    def browser(self, *, raise_server_exceptions: bool = True) -> TestClient:
        return TestClient(
            self.lobby.served,
            base_url=A_BROWSERS_ADDRESS,
            follow_redirects=False,
            headers=A_BROWSERS_HEADERS,
            raise_server_exceptions=raise_server_exceptions,
        )

    def begin(self, browser: TestClient, next_path: str | None = None) -> str:
        """Start the sign-in and return the issuer's authorization address."""
        params = {} if next_path is None else {"next": next_path}
        return browser.get("/login/oidc", params=params).headers["location"]

    def sign_in(
        self,
        browser: TestClient | None = None,
        *,
        subject: str = "subject-1",
        groups: list[str] | None = None,
        username: str | None = "felix",
        next_path: str | None = None,
    ) -> BrowserAnswer:
        """A person signs in at the issuer and the browser comes back."""
        client = browser or self.lobby.client
        query = the_query_of_signing_in(
            self.issuer,
            self.begin(client, next_path),
            subject=subject,
            groups=MEMBER if groups is None else groups,
            username=username,
        )
        return client.get(f"/auth/callback?{query}")

    def session_id_of(self, browser: TestClient | None = None) -> str:
        """The id of the session the browser holds, read from its signed cookie."""
        cookie = (browser or self.lobby.client).cookies[self.config.session_cookie_name]
        return cookie.rsplit(".", 1)[0]

    def stored_sessions(self) -> dict[str, str | None]:
        """The refresh token of every session row by its stored key."""
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("SELECT id_hash, refresh_token FROM sessions")
            )
            return {row.id_hash: row.refresh_token for row in rows}

    def stored_id_tokens(self) -> list[str | None]:
        """The ID token of every session row, as the row holds it."""
        with self.engine.connect() as connection:
            return list(
                connection.execute(text("SELECT id_token FROM sessions")).scalars()
            )

    def stored_tokens(self) -> list[str | None]:
        return list(self.stored_sessions().values())

    def count(self, table: Literal["users", "sessions"]) -> int:
        with self.engine.connect() as connection:
            return int(connection.execute(_COUNTS[table]).scalar_one())


def _admin_of(token_clients: frozenset[str]) -> PeopleAccess | None:
    """The people route, served only while a token client is named."""
    if not token_clients:
        return None
    return an_admin_people(an_instance().people, clients=token_clients)


def _browser_at_the_lobby(app: FastAPI, people: FakePeople) -> Lobby:
    return a_browser_at(
        app, people=people, base_url=A_BROWSERS_ADDRESS, headers=A_BROWSERS_HEADERS
    )


def a_bearer(
    scene: Scene, *, subject: str, groups: list[str], authorized_party: str
) -> dict[str, str]:
    """The headers of a person's access token for a token client, asking for JSON."""
    minted = an_access_token(
        scene.issuer,
        scene.clock.now(),
        AccessTokenClaims(
            subject=subject,
            groups=groups,
            authorized_party=authorized_party,
            audience=None,
        ),
    )
    return {"authorization": f"Bearer {minted}", "accept": "application/json"}


@dataclass(frozen=True, slots=True, kw_only=True)
class SceneWiring:
    """The parts a scene replaces: sign-in seams, the realm, token clients, apps."""

    transaction: Callable[[PostgresIdentityWrites], SignInTransaction] = lambda real: (
        real
    )
    audit: Callable[[RecordingAudit], AuditSink] = lambda recording: recording
    realm: str = AN_ISSUER
    token_requests: Callable[[TokenRequestPost], TokenRequestPost] = lambda real: real
    token_clients: frozenset[str] = frozenset()
    decks: DeckOwners | None = None
    preferences: Preferences | None = None
    texts: DeckTexts | None = None


_PLAIN_SCENE = SceneWiring()


def a_scene(engine: Engine, wiring: SceneWiring = _PLAIN_SCENE) -> Scene:
    people = a_crowd()
    issuer = an_issuer(people.clock)
    workload_refusals = WorkloadRefusals(issuer)
    users = PostgresSubjectUserStore(engine)
    recording = RecordingAudit()
    writes = PostgresIdentityWrites(engine, wiring.audit(recording))
    sessions = PostgresSessions(engine)
    issuer_calls = an_issuer_calls(
        post_token_request=wiring.token_requests(workload_refusals.post_token_request),
        fetch_key_set=issuer.fetch_key_set,
    )
    signing_in = SigningIn(
        sessions=sessions,
        transaction=wiring.transaction(writes),
        issuer_calls=issuer_calls,
        client=a_client(issuer=wiring.realm),
        decks=wiring.decks,
        texts=wiring.texts,
    )
    lobby_over_the_stores = partial(
        a_lobby_app,
        people=people,
        preferences=wiring.preferences,
        signing_in=signing_in,
        admin_people=_admin_of(wiring.token_clients),
    )
    lobby = _browser_at_the_lobby(lobby_over_the_stores()[0], people)
    return Scene(
        lobby=lobby,
        issuer=issuer,
        workload_refusals=workload_refusals,
        engine=engine,
        users=users,
        audit=recording,
        sessions=sessions,
        relying_party=a_relying_party(
            people.clock,
            post_token_request=issuer_calls.post_token_request,
            fetch_key_set=issuer_calls.fetch_key_set,
            issuer=wiring.realm,
        ),
        config=lobby.config,
        clock=people.clock,
        lobby_for_a_host=lambda: lobby_over_the_stores()[0],
    )


def cookie_names(answer: BrowserAnswer) -> list[str]:
    return [cookie.split("=", 1)[0] for cookie in answer.headers.get_list("set-cookie")]


@dataclass
class ContentionSignalingLock:
    """A real re-entrant lock that says each time a taker found it held.

    `contended` is set at the first such taker, `held_up` gains one permit for
    every taker, so a test waits for as many takers as it started.
    """

    contended: threading.Event = field(default_factory=threading.Event)
    held_up: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))
    _real: threading.RLock = field(default_factory=threading.RLock)

    def __enter__(self) -> bool:
        """Take the lock, announcing first when it was already held."""
        return self.acquire()

    def __exit__(self, *_exception: object) -> None:
        """Let go of the lock."""
        self._real.release()

    def acquire(self, *, blocking: bool = True) -> bool:
        """Take the lock; a taker that finds it held announces itself, then waits."""
        if self._real.acquire(blocking=False):
            return True
        if not blocking:
            return False
        self.contended.set()
        self.held_up.release()
        return self._real.acquire()

    def release(self) -> None:
        """Let go of the lock."""
        self._real.release()


@dataclass
class TransactionDouble:
    """The real transaction, watched: when it is entered and left, what it hands out.

    `around` is what `a_scene` takes, so the test keeps the double it reads.
    """

    real: SignInTransaction = field(default_factory=NoSignInTransaction)
    log: list[tuple[str, object]] = field(default_factory=list[tuple[str, object]])
    inside: Callable[[], None] = lambda: None
    through: Callable[[SignInStores], SignInStores] = lambda stores: stores
    sessions_seen: Callable[[], int] = lambda: 0

    def around(self, real: SignInTransaction) -> TransactionDouble:
        self.real = real
        return self

    @contextmanager
    def __call__(self) -> Generator[SignInStores]:
        self.log.append(("entered", on_an_event_loop()))
        with self.real() as stores:
            self.inside()
            yield self.through(stores)
        self.log.append(("left", self.sessions_seen()))
