"""A lobby over a chosen `DeckOwners`, for the Sources writes and their denials."""

from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Final, cast

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine

from presentator.api.hooks import hook_address
from presentator.application.source_onboarding import RESERVED_SOURCE_NAME
from presentator.contracts.decks import ConnectionCheckResult, Source
from presentator.ports.decks import (
    DeckStore,
    DeployKeyDrafts,
    SourceRuns,
    SourceStore,
    WebhookSecrets,
)
from tests.presentator.application.support.fakes import (
    ConnectionCheckerThatMustNotRun,
    DeckFoldersThatMustNotRun,
    FakeConnectionChecker,
    FakeDeployKeyDrafts,
    FakeSourceStore,
    FakeWebhookSecrets,
    FrozenClock,
)
from tests.support.deck_owners import DeckOwners
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    NEIGHBOUR,
    NOW,
    GivenDecks,
    Lobby,
    SessionsOnly,
    SigningIn,
    a_crowd,
    a_decks,
)
from tests.support.lobby import (
    ADMIN as ADMIN_PERSON,
)
from tests.support.lobby_app import a_browser_at, a_lobby_app
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
from tests.support.sign_in_support import (
    MEMBER,
    Scene,
    SceneWiring,
    a_bearer,
    a_scene,
)

ACCESS = "/api/sources/{name}/access"
WEBHOOK_RENEWAL = "/api/sources/{name}/webhook-secret"
PAGE = "/api/sources/{name}"
FETCH = "/api/sources/{name}/fetch"
REMOVAL = "/api/sources/{name}/removal"
LIST = "/api/sources"
PROBLEM = "application/problem+json"
ASKING_FOR_JSON = {"accept": "application/json"}
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
OWN_ORIGIN = {"sec-fetch-site": "same-site", "origin": "https://testserver"}
HAL = "hal-client"
NEW = f"/api/sources/{RESERVED_SOURCE_NAME}"
KEY_DRAFT = f"{NEW}/key-draft"
CHECK = f"{NEW}/check"
KIND = f"{NEW}/kind"
A_SOURCE_NAME = "talks"
SENT = "the-token-this-scenario-sends"
HTTPS = "https://git.example.invalid/talks.git"


class PortThatMustNotRun:
    """Stands in for a port; any use of it fails the test that arranged it."""

    def __getattr__(self, name: str) -> object:
        """Fail with the name of the member somebody reached for."""
        raise AssertionError(name)


def decks_over(store: FakeSourceStore) -> DeckOwners:
    """The deck use cases over this source store and fakes elsewhere."""
    return a_decks(GivenDecks(), FrozenClock(instant=NOW)).with_ports(sources=store)


def decks_that_must_not_run() -> DeckOwners:
    """Deck use cases whose every port fails the test that touches it."""
    return decks_over(FakeSourceStore()).with_ports(
        sources=cast("SourceStore", PortThatMustNotRun()),
        key_drafts=cast("DeployKeyDrafts", PortThatMustNotRun()),
        folders=DeckFoldersThatMustNotRun(),
        store=cast("DeckStore", PortThatMustNotRun()),
        source_runs=cast("SourceRuns", PortThatMustNotRun()),
        checker=ConnectionCheckerThatMustNotRun(),
        webhook_secrets=cast("WebhookSecrets", PortThatMustNotRun()),
    )


def a_source_store(*sources: Source, secret: str | None = None) -> FakeSourceStore:
    """The store carrying these sources, each with the given access secret."""
    return FakeSourceStore(
        sources=list(sources),
        secrets={} if secret is None else {source.id: secret for source in sources},
    )


def a_lobby_over(decks: DeckOwners, *, headers: dict[str, str] | None = None) -> Lobby:
    """A lobby over exactly these deck use cases, nobody signed in yet."""
    people = a_crowd()
    app, _ = a_lobby_app(
        people=people,
        signing_in=SigningIn(
            sessions=people.sessions,
            transaction=SessionsOnly(people.sessions),
            decks=decks,
        ),
    )
    return a_browser_at(
        app,
        people=people,
        base_url=A_BROWSERS_ADDRESS,
        headers=A_BROWSERS_HEADERS if headers is None else headers,
    )


def an_admin_over(decks: DeckOwners, *, headers: dict[str, str] | None = None) -> Lobby:
    lobby = a_lobby_over(decks, headers=headers)
    lobby.sign_in()
    return lobby


def a_member_over(decks: DeckOwners) -> Lobby:
    lobby = a_lobby_over(decks)
    lobby.sign_in(username=NEIGHBOUR)
    return lobby


def an_admin_cookie_instance(decks: DeckOwners, store: FakeSourceStore) -> Instance:
    """The signed-in admin browser, reaching the lobby by its session cookie."""
    return Instance(an_admin_over(decks).client, store, {}, ADMIN_PERSON)


def an_admin_bearer_instance(
    decks: DeckOwners, store: FakeSourceStore, engine: Engine
) -> Instance:
    """An admin reaching the lobby by a bearer alone, with no cookie."""
    scene = a_scene(engine, SceneWiring(token_clients=frozenset({HAL}), decks=decks))
    return Instance(
        a_client_with_no_header_of_its_own(scene),
        store,
        an_admins_bearer(scene),
        BEARER_PERSON,
    )


def a_scene_that_must_not_run(engine: Engine) -> Scene:
    """A lobby with a bearer client whose every deck port fails the test."""
    return a_scene(
        engine,
        SceneWiring(token_clients=frozenset({HAL}), decks=decks_that_must_not_run()),
    )


def whole_answers_of(instance: Instance, name: str) -> str:
    """Everything the Sources data says about the instance's sources."""
    headers = {**instance.headers, **ASKING_FOR_JSON}
    answers = (
        instance.client.get(LIST, headers=headers),
        instance.client.get(PAGE.format(name=name), headers=headers),
    )
    for answer in answers:
        assert answer.status_code == HTTPStatus.OK
        assert_no_store(answer)
    return "".join(answer.text for answer in answers)


def without_raising(lobby: Lobby) -> TestClient:
    """The signed-in browser, answering a server error instead of raising it."""
    return TestClient(
        lobby.served,
        base_url=str(lobby.client.base_url),
        follow_redirects=False,
        headers=dict(lobby.client.headers),
        cookies=lobby.client.cookies,
        raise_server_exceptions=False,
    )


BEARER_PERSON: Final = "a-person"


def renew(
    client: TestClient,
    name: str,
    body: object,
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    """Post this JSON document to the source's renewal."""
    return client.post(ACCESS.format(name=name), json=body, headers=headers)


def renew_webhook(
    client: TestClient,
    name: str,
    headers: dict[str, str] | None = None,
    *,
    content: str | None = None,
    body: object = None,
) -> Response:
    """Post to the source's webhook-secret renewal; it reads no body of its own.

    Every answer, whatever it is, must not be stored by a cache.
    """
    answer = client.post(
        WEBHOOK_RENEWAL.format(name=name), headers=headers, content=content, json=body
    )
    assert_no_store(answer)
    return answer


def preview_removal(
    client: TestClient, name: str, headers: dict[str, str] | None = None
) -> Response:
    """Ask what removing the source would take; every answer is `no-store`."""
    answer = client.get(REMOVAL.format(name=name), headers=headers)
    assert_no_store(answer)
    return answer


def remove(
    client: TestClient,
    name: str,
    *,
    deck_count: int,
    run_count: int,
    headers: dict[str, str] | None = None,
) -> Response:
    """Remove the source with the counts the caller confirmed."""
    answer = client.delete(
        PAGE.format(name=name),
        params={"deck_count": deck_count, "run_count": run_count},
        headers=headers,
    )
    assert_no_store(answer)
    return answer


def a_client_with_no_header_of_its_own(scene: Scene) -> TestClient:
    """Reaches the scene's lobby with nothing but what the test adds per request."""
    return TestClient(
        scene.lobby.served, base_url=A_BROWSERS_ADDRESS, follow_redirects=False
    )


def an_admins_bearer(scene: Scene) -> dict[str, str]:
    """The headers of an admin's access token for the hal token client."""
    return a_bearer(
        scene, subject=BEARER_PERSON, groups=ADMIN_GROUPS, authorized_party=HAL
    )


def a_members_bearer(scene: Scene) -> dict[str, str]:
    """The headers of a plain member's access token for the hal token client."""
    return a_bearer(scene, subject=BEARER_PERSON, groups=MEMBER, authorized_party=HAL)


def a_members_bearer_beside_an_admin_cookie(
    scene: Scene,
) -> tuple[TestClient, dict[str, str]]:
    """An admin's cookie session and the headers of a member's bearer beside it."""
    browser = scene.browser()
    scene.sign_in(browser, groups=ADMIN_GROUPS)
    return browser, {**a_members_bearer(scene), **SAME_ORIGIN}


def assert_no_store(answer: Response) -> None:
    assert answer.headers["cache-control"] == "no-store"


def assert_nothing_returned(answer: Response, *secrets: str) -> None:
    """No answer, in its body or its headers, carries any of these values."""
    shown = answer.text + str(answer.headers)
    for each in secrets:
        assert each not in shown


def assert_validation_answer(answer: Response, *sent: str) -> None:
    """The framework's 422 shape, never repeating what the request carried."""
    assert answer.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert_no_store(answer)
    assert all(
        set(fault) == {"loc", "msg", "type"} for fault in answer.json()["detail"]
    )
    assert_nothing_returned(answer, *sent)


def assert_problem(answer: Response, status: HTTPStatus, *secrets: str) -> None:
    assert answer.status_code == status
    assert answer.headers["content-type"] == PROBLEM
    assert_no_store(answer)
    assert_nothing_returned(answer, *secrets)


@dataclass(frozen=True, slots=True)
class Instance:
    """A client over a store the test reads back."""

    client: TestClient
    store: FakeSourceStore
    headers: dict[str, str]
    person_id: str

    def renew(self, name: str, body: object) -> Response:
        return renew(self.client, name, body, headers=self.headers)


@dataclass
class RecordingChecker(FakeConnectionChecker):
    """A connection checker that remembers each address and secret it was asked."""

    asked: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def check(self, *, url: str, ref: str, secret: str) -> ConnectionCheckResult:
        self.asked.append((url, secret))
        return self.answer


@dataclass(frozen=True, slots=True)
class World:
    """The deck use cases an admin's requests reach, and what they can be read from."""

    decks: DeckOwners
    clock: FrozenClock
    checker: RecordingChecker
    store: FakeSourceStore
    drafts: FakeDeployKeyDrafts
    webhook_secrets: FakeWebhookSecrets


def a_world(checker: RecordingChecker | None = None) -> World:
    drafts = FakeDeployKeyDrafts()
    store = FakeSourceStore(key_drafts=drafts)
    clock = FrozenClock(instant=decks_over(store).refresh.clock.now())
    recording = RecordingChecker() if checker is None else checker
    webhook_secrets = FakeWebhookSecrets()
    decks = decks_over(store).with_ports(
        checker=recording,
        clock=clock,
        key_drafts=drafts,
        webhook_secrets=webhook_secrets,
    )
    return World(decks, clock, recording, store, drafts, webhook_secrets)


def _cookie(world: World, _engine: Engine) -> Instance:
    return an_admin_cookie_instance(world.decks, world.store)


def _bearer(world: World, engine: Engine) -> Instance:
    return an_admin_bearer_instance(world.decks, world.store, engine)


type AdminReach = Callable[[World, Engine], Instance]

AN_ADMIN_BY_COOKIE_AND_BEARER: Final = pytest.mark.parametrize(
    "reach", [_cookie, _bearer], ids=["cookie", "bearer"]
)


def checked_body(**changes: object) -> dict[str, object]:
    """A check or create request for an HTTPS source, with these fields changed."""
    return {
        "url": HTTPS,
        "secret": SENT,
        "key_draft_id": None,
    } | changes


def draft(client: TestClient, headers: dict[str, str] | None = None) -> Response:
    return client.post(KEY_DRAFT, headers=headers)


def kind(
    client: TestClient,
    headers: dict[str, str] | None = None,
    *,
    url: str = HTTPS,
) -> Response:
    return client.post(KIND, json={"url": url}, headers=headers)


def check(client: TestClient, headers: dict[str, str] | None = None) -> Response:
    return client.post(CHECK, json=checked_body(), headers=headers)


def a_passed_check(
    client: TestClient,
    changes: dict[str, object] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    """The body of a source whose Check this client has passed, fingerprint included."""
    body = checked_body(
        **{"name": A_SOURCE_NAME} | ({} if changes is None else changes)
    )
    body["fingerprint"] = client.post(CHECK, json=body, headers=headers).json()[
        "fingerprint"
    ]
    return body


def a_created_source(
    client: TestClient,
    changes: dict[str, object] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> str:
    """Create the source through the API; the webhook secret it came with."""
    body = a_passed_check(client, changes, headers=headers)
    answer = client.post(LIST, json=body, headers=headers)
    assert answer.status_code == HTTPStatus.CREATED
    return answer.json()["webhook_secret"]


def calling_hook(client: TestClient, name: str, *, offered: str) -> Response:
    """Call the source's hook with this secret; no answer may be stored by a cache."""
    answer = client.post(
        hook_address(name), headers={"authorization": f"Bearer {offered}"}
    )
    assert_no_store(answer)
    return answer
