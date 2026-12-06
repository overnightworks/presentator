"""Both hosts of one instance over one database, as a browser reaches them."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Final

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import SecretStr
from sqlalchemy import Engine, text
from starlette.types import ASGIApp, Message, Scope
from webauth.config import WebAuthConfig, installed_web_auth_config
from webauth.proxies import TrustedProxies
from webauth.web_auth import WebAuth
from webauth_testing import FakeIssuer

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.api.auth import START_SIGN_IN_PATH
from presentator.api.copresenter import CoPresenterSurface, OpenTalks
from presentator.api.talk import TalkParts, create_talk
from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.models import Role, User
from presentator.host.main import Instance, served_by_host
from presentator.host.polling import ChoreCode, Schedule
from tests.presentator.application.support.fakes import FakeDeckStore, FrozenClock
from tests.support.deck_owners import DeckOwners
from tests.support.instance_settings import a_settings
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
    a_talk_auth,
    an_issuer_calls,
    hand_over_session_cookies,
    put_a_built_deck,
)
from tests.support.lobby_app import a_lobby_app
from tests.support.people import a_session_id, seed_user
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
    """The lobby and the talk host behind the router, over one database."""

    router: ASGIApp
    lobby: FastAPI
    talk: FastAPI
    lobby_config: WebAuthConfig
    talk_config: WebAuthConfig
    issuer: FakeIssuer
    workload_refusals: WorkloadRefusals
    database: Engine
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
        hand_over_session_cookies(
            client,
            self.session_of(person),
            self.talk_config if address == A_TALK_ADDRESS else self.lobby_config,
        )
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
        with self.database.connect() as connection:
            person = connection.execute(
                text("SELECT id FROM users WHERE username = :username"),
                {"username": username},
            ).scalar_one()
        put_a_built_deck(self.store, slug=A_DECK, owner_id=person)

    def session_count(self) -> int:
        """How many session rows the one table holds."""
        with self.database.connect() as connection:
            return int(
                connection.execute(text("SELECT count(*) FROM sessions")).scalar_one()
            )

    def session_of(self, person: User) -> str:
        """The id of a new live session row of this person."""
        seed_user(self.database, person)
        now = self.clock.now()
        return (
            PostgresSessions(self.database)
            .create(
                person.id,
                session_id=a_session_id(),
                now=now,
                expires_at=now + SESSION_LIFETIME,
                refresh_token=None,
                id_token=SecretStr("an-id-token"),
                account_language=None,
            )
            .id
        )


type SurfaceFactory = Callable[
    [FakeDeckStore, PostgresSessions, WebAuth], CoPresenterSurface
]


def _talk_over(
    sessions: PostgresSessions,
    decks: DeckOwners,
    decks_store: FakeDeckStore,
    web_auth: WebAuth,
    copresenter: SurfaceFactory | None,
) -> tuple[FastAPI, OpenTalks]:
    """The talk host, its co-presenter surface made over this instance's store.

    The registry is the one the surface's talks register in.
    """
    surface = (
        None if copresenter is None else copresenter(decks_store, sessions, web_auth)
    )
    talk = create_talk(
        TalkParts(
            sessions=sessions,
            catalog=decks.catalog,
            web_auth=web_auth,
            lobby_origin=A_BROWSERS_ADDRESS,
            copresenter=surface,
        )
    )
    return talk, OpenTalks() if surface is None else surface.open_talks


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
    database: Engine,
    *,
    realm: str = AN_ISSUER,
    given: GivenDecks | None = None,
    copresenter: SurfaceFactory | None = None,
    speech_scope: str = A_SPEECH_SCOPE,
) -> Hosts:
    """Both hosts over real identity tables, a fake issuer and one set of decks.

    Without `given`, `a-deck` is A's and `b-deck` is B's; `no-deck` belongs to
    nobody. A given deck side is used instead, its store included. The
    co-presenter surface is made over this instance's own store, sessions and
    talk-host sign-in.
    """
    people = a_crowd()
    clock = people.clock
    decks, decks_store = _decks_over_a_store(given, clock)
    sessions = PostgresSessions(database)
    issuer = an_issuer(clock)
    workload_refusals = WorkloadRefusals(issuer)
    transaction = PostgresIdentityWrites(database, LoggingAuditSink())
    issuer_calls = an_issuer_calls(
        post_token_request=workload_refusals.post_token_request,
        fetch_key_set=issuer.fetch_key_set,
    )
    lobby, _ = a_lobby_app(
        people=people,
        signing_in=SigningIn(
            sessions=sessions,
            transaction=transaction,
            issuer_calls=issuer_calls,
            client=a_client(issuer=realm, speech_scope=speech_scope),
            decks=decks,
        ),
    )
    talk_auth = a_talk_auth(
        clock,
        sessions=sessions,
        transaction=transaction,
        issuer_calls=issuer_calls,
        client=a_client(origin=A_TALK_ADDRESS, issuer=realm, speech_scope=speech_scope),
    )
    talk, open_talks = _talk_over(
        PostgresSessions(database), decks, decks_store, talk_auth, copresenter
    )
    return Hosts(
        router=_served_by_host(lobby, talk, open_talks),
        lobby=lobby,
        talk=talk,
        lobby_config=installed_web_auth_config(lobby),
        talk_config=talk_auth.config,
        issuer=issuer,
        workload_refusals=workload_refusals,
        database=database,
        clock=clock,
        store=decks_store,
    )


def _served_by_host(lobby: FastAPI, talk: FastAPI, open_talks: OpenTalks) -> ASGIApp:
    """The host's router over both apps, with chores that never run."""
    return served_by_host(
        Instance(
            lobby=lobby,
            talk=talk,
            trusted_proxies=TrustedProxies.parse(""),
            poller=_never(ChoreCode.SOURCE_POLL),
            session_sweep=_never(ChoreCode.SESSION_SWEEP),
            open_talks=open_talks,
        ),
        a_settings(),
    )


def _never(chore_code: ChoreCode) -> Schedule:
    """A schedule of that chore that no test lives long enough to see run."""
    return Schedule(
        chore=lambda: None, chore_code=chore_code, interval=timedelta(days=1)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    """What an app answered at the ASGI door: the status and the headers."""

    status: int
    headers: dict[str, str]


async def answer(app: ASGIApp, scope: Scope) -> Answer:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(
        message for message in sent if message["type"] == "http.response.start"
    )
    return Answer(
        status=start["status"],
        headers={name.decode(): value.decode() for name, value in start["headers"]},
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


def a_talk_host(engine: Engine, given: GivenDecks) -> TestClient:
    """A browser signed in at the talk host of an instance with these decks."""
    return two_hosts(engine, given=given).signed_in_at(A_TALK_ADDRESS)
