"""The sign-in scene: a lobby over identity stores, in memory unless a test says."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response as BrowserAnswer
from webauth.config import WebAuthConfig
from webauth.oidc import OidcRelyingParty, TokenRequestPost
from webauth.ports import (
    AuditSink,
    SessionRecordStore,
    SignInTransaction,
    SubjectUserStore,
)
from webauth_testing import FakeIssuer

from presentator.api.auth import START_SIGN_IN_PATH, PeopleAccess
from presentator.application.preferences import Preferences
from tests.presentator.application.support.fakes import (
    FakePeople,
    FrozenClock,
    RecordingAudit,
)
from tests.presentator.application.support.person_instance_support import an_instance
from tests.support.deck_owners import DeckOwners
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
from tests.support.scene_stores import (
    StoredRows,
    StoredTable,
    StoresBuild,
    in_memory_stores,
)
from tests.support.sign_in_support import (
    MEMBER,
    AccessTokenClaims,
    WorkloadRefusals,
    an_access_token,
    an_issuer,
    the_query_of_signing_in,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Scene:
    """A lobby that signs people in through a fake issuer, over identity stores."""

    lobby: Lobby
    issuer: FakeIssuer
    workload_refusals: WorkloadRefusals
    users: SubjectUserStore
    audit: RecordingAudit
    sessions: SessionRecordStore
    rows: StoredRows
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

    def stored_id_tokens(self) -> list[str | None]:
        """The ID token of every session, as the store holds it."""
        return self.rows.id_tokens()

    def stored_tokens(self) -> list[str | None]:
        return self.rows.refresh_tokens()

    def count(self, table: StoredTable) -> int:
        return self.rows.count(table)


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

    transaction: Callable[[SignInTransaction], SignInTransaction] = lambda real: real
    audit: Callable[[RecordingAudit], AuditSink] = lambda recording: recording
    realm: str = AN_ISSUER
    token_requests: Callable[[TokenRequestPost], TokenRequestPost] = lambda real: real
    token_clients: frozenset[str] = frozenset()
    decks: DeckOwners | None = None
    preferences: Preferences | None = None


A_PLAIN_SCENE = SceneWiring()


def a_scene(
    wiring: SceneWiring = A_PLAIN_SCENE, *, stores: StoresBuild = in_memory_stores
) -> Scene:
    people = a_crowd()
    issuer = an_issuer(people.clock)
    workload_refusals = WorkloadRefusals(issuer)
    recording = RecordingAudit()
    built = stores(wiring.audit(recording))
    issuer_calls = an_issuer_calls(
        post_token_request=wiring.token_requests(workload_refusals.post_token_request),
        fetch_key_set=issuer.fetch_key_set,
    )
    signing_in = SigningIn(
        sessions=built.sessions,
        transaction=wiring.transaction(built.transaction),
        issuer_calls=issuer_calls,
        client=a_client(issuer=wiring.realm),
        decks=wiring.decks,
        agent=built.agent,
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
        users=built.users,
        audit=recording,
        sessions=built.sessions,
        rows=built.rows,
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
