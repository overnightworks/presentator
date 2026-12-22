"""The lobby and talk apps a test drives, over the fakes of `tests.support.lobby`."""

from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Message, Scope
from webauth.config import installed_web_auth_config
from webauth.proxies import TrustedProxies
from webauth.web_auth import web_auth_front

from presentator.api.auth import (
    LobbyParts,
    LobbyPrivate,
    PeopleAccess,
    create_lobby,
    lobby_page_shell,
)
from presentator.api.copresenter import CoPresenterSurface
from presentator.api.talk import TalkParts, create_talk
from presentator.application.preferences import Preferences
from presentator.ports.preferences import PersonPreferencesStore
from tests.presentator.application.support.fakes import (
    FakePeople,
    FakeUserStore,
    FrozenClock,
)
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    A_TALK_ADDRESS,
    NEIGHBOUR,
    NO_DECKS,
    GivenDecks,
    Lobby,
    SessionsOnly,
    SigningIn,
    a_crowd,
    a_decks,
    a_lobby_auth,
    a_preferences,
    a_talk_auth,
)


def behind_the_front(app: FastAPI, *, trusted_proxies: str = "") -> ASGIApp:
    """`app` served the way the host serves it: behind webauth's front.

    An app built for the shared front fails its first request served bare, so
    a test that drives one alone puts it behind its own front; a host router
    takes the bare app and puts its own front around both.
    """
    return web_auth_front(app, trusted_proxies=TrustedProxies.parse(trusted_proxies))


def a_lobby_app(
    *,
    people: FakePeople | None = None,
    preferences: Preferences | None = None,
    given: GivenDecks = NO_DECKS,
    signing_in: SigningIn | None = None,
    admin_people: PeopleAccess | None = None,
) -> tuple[FastAPI, FrozenClock]:
    """The whole lobby wiring, so a test that needs two clients shares one app.

    The app is built for the shared front, as the host builds it: a browser
    reaches it through `behind_the_front`.
    """
    crowd = a_crowd() if people is None else people
    clock = crowd.clock
    signing = signing_in or SigningIn(
        sessions=crowd.sessions, transaction=SessionsOnly(crowd.sessions)
    )
    decks = a_decks(given, clock) if signing.decks is None else signing.decks
    kept = a_preferences() if preferences is None else preferences
    shell = lobby_page_shell(signing.lobby_build, kept)
    lobby = create_lobby(
        LobbyParts(
            catalog=decks.catalog,
            refresh=decks.refresh,
            onboarding=decks.onboarding,
            preferences=kept,
            web_auth=a_lobby_auth(clock, signing, shell=shell),
            talk_origin=A_TALK_ADDRESS,
            private=LobbyPrivate(admin_people=admin_people),
            agent=signing.agent,
            own_decks=decks.own_decks,
            shell=shell,
        )
    )
    return lobby, clock


def a_talk_app(
    *,
    people: FakePeople,
    copresenter: CoPresenterSurface | None = None,
) -> FastAPI:
    """The whole talk host over the lobby's people, with the co-presenter it serves."""
    clock = people.clock
    web_auth = a_talk_auth(
        clock,
        sessions=people.sessions,
        transaction=SessionsOnly(people.sessions),
    )
    return create_talk(
        TalkParts(
            sessions=people.sessions,
            catalog=a_decks(NO_DECKS, clock).catalog,
            web_auth=web_auth,
            lobby_origin=A_BROWSERS_ADDRESS,
            copresenter=copresenter,
        )
    )


def a_browser_at(
    app: FastAPI,
    *,
    people: FakePeople,
    base_url: str,
    headers: dict[str, str],
    trusted_proxies: str = "",
) -> Lobby:
    """A browser at an app built over `people`, with nobody signed in yet.

    The browser reaches the app through its front, which believes the
    `trusted_proxies` network.
    """
    served = behind_the_front(app, trusted_proxies=trusted_proxies)
    return Lobby(
        app=app,
        served=served,
        client=TestClient(
            served,
            base_url=base_url,
            follow_redirects=False,
            headers=headers,
        ),
        clock=people.clock,
        people=people,
        config=installed_web_auth_config(app),
    )


def a_lobby(
    *,
    users: FakeUserStore | None = None,
    given: GivenDecks = NO_DECKS,
    person_preferences: PersonPreferencesStore | None = None,
) -> Lobby:
    """The whole lobby, with in-memory stores behind every port."""
    people = a_crowd(users)
    app, _ = a_lobby_app(
        people=people,
        preferences=a_preferences(people=person_preferences),
        given=given,
    )
    return a_browser_at(
        app,
        people=people,
        base_url=A_BROWSERS_ADDRESS,
        headers=A_BROWSERS_HEADERS,
    )


def a_lobby_that_claims_no_origin_of_its_own() -> Lobby:
    """A browser old enough to omit Sec-Fetch-Site, for a test that names its own.

    `a_lobby`'s client already claims `Sec-Fetch-Site: same-origin` so most
    tests never have to; a test proving what an absent or a foreign claim
    does needs a client that makes no claim of its own to be overridden.
    """
    people = a_crowd()
    app, _ = a_lobby_app(people=people)
    return a_browser_at(
        app,
        people=people,
        base_url=A_BROWSERS_ADDRESS,
        headers={"accept": "text/html"},
    )


def a_signed_in_lobby(given: GivenDecks = NO_DECKS) -> TestClient:
    """The same lobby with its admin's session open."""
    lobby = a_lobby(given=given)
    lobby.sign_in()
    return lobby.client


def an_admins_lobby() -> Lobby:
    """The lobby with its admin signed in."""
    lobby = a_lobby()
    lobby.sign_in()
    return lobby


def a_members_lobby() -> Lobby:
    """The lobby with an ordinary member signed in."""
    lobby = a_lobby()
    lobby.sign_in(username=NEIGHBOUR)
    return lobby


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
