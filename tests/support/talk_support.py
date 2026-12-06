"""Both hosts of one instance over one set of stores, as a browser reaches them."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Final
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from starlette.routing import Router
from starlette.types import ASGIApp, Scope
from webauth.config import WebAuthConfig, installed_web_auth_config
from webauth.ports import AccountKind, SessionRecordStore
from webauth.proxies import TrustedProxies
from webauth.web_auth import WebAuth
from webauth_testing import FakeIssuer

from presentator.api.auth import START_SIGN_IN_PATH
from presentator.api.copresenter import CoPresenterSurface
from presentator.api.host_routing import HostedApp, routed_by_host
from presentator.api.talk import TalkParts, create_talk
from presentator.contracts.models import Role, User
from tests.presentator.application.support.fakes import (
    FakeDeckStore,
    FrozenClock,
    RecordingAudit,
)
from tests.support.deck_owners import DeckOwners
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    ADMIN,
    AN_ISSUER,
    NO_DECKS,
    GivenDecks,
    SigningIn,
    a_client,
    a_crowd,
    a_decks,
    a_signed_in_session,
    a_talk_auth,
    an_issuer_calls,
    hand_cookies_to,
    put_a_built_deck,
)
from tests.support.lobby_app import Answer, a_lobby_app, answer
from tests.support.scene_stores import InMemoryRows, SceneStores, held_in_memory
from tests.support.sign_in_support import (
    WorkloadRefusals,
    an_issuer,
    the_query_of_signing_in,
)

ONLY_THIS_TEST_WROTE_IT: Final = "the secret beside the build directory"
A_DECK: Final = "a-deck"
B_DECK: Final = "b-deck"
NO_DECK: Final = "no-deck"
A: Final = User(id=ADMIN, username="felix", role=Role.ADMIN)
B: Final = User(id="id-of-anna", username="anna", role=Role.USER)
# A browser asking for a page, with no claim about where it came from.
A_BROWSER_ASKING_FOR_A_PAGE: Final = {"accept": "text/html"}
MEMBER: Final = ["/apps/presentator"]


def cookie_header(client: TestClient) -> str:
    """The `Cookie` header of everything this browser holds."""
    return "; ".join(f"{name}={value}" for name, value in client.cookies.items())


@dataclass(frozen=True, slots=True, kw_only=True)
class Hosts:
    """The lobby and the talk host behind the router, over one set of stores."""

    router: ASGIApp
    lobby: FastAPI
    talk: FastAPI
    lobby_config: WebAuthConfig
    talk_config: WebAuthConfig
    issuer: FakeIssuer
    workload_refusals: WorkloadRefusals
    stores: SceneStores
    held: InMemoryRows
    clock: FrozenClock
    store: FakeDeckStore

    def browser(
        self, address: str, *, headers: dict[str, str] | None = None
    ) -> TestClient:
        """A browser with cookies of its own at one host, redirects not followed."""
        return TestClient(
            self.router,
            base_url=address,
            follow_redirects=False,
            headers=A_BROWSER_ASKING_FOR_A_PAGE if headers is None else headers,
        )

    def signed_in_at(
        self,
        address: str,
        person: User = A,
        *,
        headers: dict[str, str] | None = None,
    ) -> TestClient:
        """A browser holding a live session of this person at that host."""
        client = self.browser(address, headers=headers)
        self.stores.users.create_for_subject(
            person.id, person.username, person.role.value, AccountKind.PERSON
        )
        session = a_signed_in_session(
            self.stores.sessions,
            self.talk_config if address == A_TALK_ADDRESS else self.lobby_config,
            person.id,
        )
        hand_cookies_to(client, session.cookies)
        return client

    def browser_with_the_cookies_of(
        self, signed_in: TestClient, address: str
    ) -> TestClient:
        """A fresh browser at another address, sent the cookies of a signed-in one."""
        return self.browser(
            address,
            headers={**A_BROWSER_ASKING_FOR_A_PAGE, "cookie": cookie_header(signed_in)},
        )

    def sign_in(
        self,
        client: TestClient,
        address: str,
        *,
        subject: str = "subject-1",
        groups: list[str] | None = None,
        next_path: str | None = None,
    ) -> Response:
        """A person signs in at the issuer through this host and the browser returns."""
        started = client.get(
            f"{address}{START_SIGN_IN_PATH}",
            params={} if next_path is None else {"next": next_path},
        )
        query = the_query_of_signing_in(
            self.issuer,
            started.headers["location"],
            subject=subject,
            groups=MEMBER if groups is None else groups,
            username=A.username,
        )
        return client.get(f"{address}/auth/callback?{query}")

    def give_a_deck_to(self, username: str) -> None:
        """Hand `a-deck` to the person the account store knows by this name."""
        (person,) = (
            account.id
            for account in self.held.held_accounts()
            if account.username == username
        )
        put_a_built_deck(self.store, slug=A_DECK, owner_id=person)

    def session_count(self) -> int:
        """How many sessions the stores hold."""
        return self.held.count("sessions")


type SurfaceFactory = Callable[
    [FakeDeckStore, SessionRecordStore, WebAuth], CoPresenterSurface
]


def _talk_over(
    sessions: SessionRecordStore,
    decks: DeckOwners,
    decks_store: FakeDeckStore,
    web_auth: WebAuth,
    copresenter: SurfaceFactory | None,
) -> FastAPI:
    """The talk host, its co-presenter surface made over this instance's store."""
    surface = (
        None if copresenter is None else copresenter(decks_store, sessions, web_auth)
    )
    return create_talk(
        TalkParts(
            sessions=sessions,
            catalog=decks.catalog,
            web_auth=web_auth,
            lobby_origin=A_BROWSERS_ADDRESS,
            copresenter=surface,
        )
    )


def _decks_over_a_store(
    given: GivenDecks | None, clock: FrozenClock
) -> tuple[DeckOwners, FakeDeckStore]:
    """The decks and the store beneath them, A's and B's unless given."""
    store = FakeDeckStore() if given is None or given.store is None else given.store
    if given is None:
        put_a_built_deck(store, slug=A_DECK, owner_id=A.id)
        put_a_built_deck(store, slug=B_DECK, owner_id=B.id)
    decks = a_decks(replace(NO_DECKS if given is None else given, store=store), clock)
    return decks, store


def two_hosts(
    *,
    realm: str = AN_ISSUER,
    given: GivenDecks | None = None,
    copresenter: SurfaceFactory | None = None,
    speech_scope: str = A_SPEECH_SCOPE,
) -> Hosts:
    """Both hosts over one set of in-memory stores, a fake issuer and one set of decks.

    Without `given`, `a-deck` is A's and `b-deck` is B's; `no-deck` belongs to
    nobody. A given deck side is used instead, its store included. The
    co-presenter surface is made over this instance's own store, sessions and
    talk-host sign-in.
    """
    people = a_crowd()
    clock = people.clock
    decks, decks_store = _decks_over_a_store(given, clock)
    held = held_in_memory(RecordingAudit())
    stores = held.stores
    issuer = an_issuer(clock)
    workload_refusals = WorkloadRefusals(issuer)
    issuer_calls = an_issuer_calls(
        post_token_request=workload_refusals.post_token_request,
        fetch_key_set=issuer.fetch_key_set,
    )
    lobby, _ = a_lobby_app(
        people=people,
        signing_in=SigningIn(
            sessions=stores.sessions,
            transaction=stores.transaction,
            issuer_calls=issuer_calls,
            client=a_client(issuer=realm, speech_scope=speech_scope),
            decks=decks,
        ),
    )
    talk_auth = a_talk_auth(
        clock,
        sessions=stores.sessions,
        transaction=stores.transaction,
        issuer_calls=issuer_calls,
        client=a_client(origin=A_TALK_ADDRESS, issuer=realm, speech_scope=speech_scope),
    )
    talk = _talk_over(stores.sessions, decks, decks_store, talk_auth, copresenter)
    return Hosts(
        router=_served_by_host(lobby, talk),
        lobby=lobby,
        talk=talk,
        lobby_config=installed_web_auth_config(lobby),
        talk_config=talk_auth.config,
        issuer=issuer,
        workload_refusals=workload_refusals,
        stores=stores,
        held=held.rows,
        clock=clock,
        store=decks_store,
    )


def _served_by_host(lobby: FastAPI, talk: FastAPI) -> ASGIApp:
    """The api's router over both apps, the lobby's own lifespan entered."""

    @asynccontextmanager
    async def lifespan(_: Router) -> AsyncGenerator[None]:
        async with lobby.router.lifespan_context(lobby):
            yield

    return routed_by_host(
        lobby=HostedApp(str(urlsplit(A_BROWSERS_ADDRESS).hostname), lobby),
        talk=HostedApp(str(urlsplit(A_TALK_ADDRESS).hostname), talk),
        trusted_proxies=TrustedProxies.parse(""),
        lifespan=lifespan,
    )


def ask_at_the_door(
    app: ASGIApp,
    *,
    hosts: tuple[str, ...],
    path: str,
    cookie: str | None = None,
) -> Answer:
    """Send a GET into an app with exactly these `Host` headers, none or several.

    The client libraries always send one; a scope with none or two is what a
    parser that let it through would hand an app.
    """
    headers = [(b"host", host.encode()) for host in hosts]
    headers.append((b"accept", b"text/html"))
    if cookie is not None:
        headers.append((b"cookie", cookie.encode()))
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "root_path": "",
    }
    return asyncio.run(answer(app, scope))


def cookies_without_values(response: Response) -> list[str]:
    """Every `Set-Cookie` entry, its name and attributes kept, its random value not."""
    return [
        f"{name}=<value>{attributes}"
        for name, attributes in (
            (entry.split("=", 1)[0], ";" + entry.partition(";")[2])
            for entry in response.headers.get_list("set-cookie")
        )
    ]


def a_talk_host(given: GivenDecks) -> TestClient:
    """A browser signed in at the talk host of an instance with these decks."""
    return two_hosts(given=given).signed_in_at(A_TALK_ADDRESS)
