"""The sign-in scene: a lobby over Postgres stores and the host's real agent front."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response as BrowserAnswer
from sqlalchemy import Engine, text
from webauth.config import WebAuthConfig
from webauth.oidc import OidcRelyingParty, TokenRequestPost
from webauth.ports import AuditSink, SignInTransaction
from webauth_testing import FakeIssuer

from presentator.adapters.postgres.accounts import PostgresSubjectUserStore
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.api.auth import START_SIGN_IN_PATH, PeopleAccess
from presentator.application.preferences import Preferences
from tests.presentator.application.support.fakes import (
    FakePeople,
    FrozenClock,
    RecordingAudit,
)
from tests.presentator.application.support.person_instance_support import an_instance
from tests.support.deck_owners import DeckOwners
from tests.support.instance_settings import an_agent_front
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    AN_ISSUER,
    Lobby,
    SigningIn,
    a_client,
    a_crowd,
    a_relying_party,
    an_admin_people,
    an_issuer_calls,
)
from tests.support.lobby_app import a_browser_at, a_lobby_app
from tests.support.sign_in_support import (
    MEMBER,
    AccessTokenClaims,
    WorkloadRefusals,
    an_access_token,
    an_issuer,
    the_query_of_signing_in,
)

_COUNTS = {
    "users": text("SELECT count(*) FROM users"),
    "sessions": text("SELECT count(*) FROM sessions"),
}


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
        return browser.get(START_SIGN_IN_PATH, params=params).headers["location"]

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
        agent=an_agent_front(),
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
