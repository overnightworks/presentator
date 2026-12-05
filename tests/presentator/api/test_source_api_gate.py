"""Only an admin reaches a Sources route: every route meets the same gate."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine

from presentator.api.problems import PROBLEM_MEDIA_TYPE
from tests.presentator.api.support.source_api_support import (
    A_SOURCE_NAME,
    ASKING_FOR_JSON,
    FETCH,
    HTTPS,
    LIST,
    PAGE,
    SAME_ORIGIN,
    SENT,
    a_client_with_no_header_of_its_own,
    a_lobby_over,
    a_member_over,
    a_members_bearer,
    a_members_bearer_beside_an_admin_cookie,
    a_passed_check,
    a_scene_that_must_not_run,
    a_source_store,
    a_world,
    an_admin_over,
    assert_no_store,
    assert_nothing_returned,
    assert_problem,
    check,
    checked_body,
    decks_over,
    decks_that_must_not_run,
    draft,
    kind,
    preview_removal,
    remove,
    renew,
    renew_webhook,
)
from tests.support.lobby import a_configured_source
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
from tests.support.sign_in_support import Scene

_NAME = A_SOURCE_NAME
_OWN_ORIGIN = {"sec-fetch-site": "same-site", "origin": "https://testserver"}
_A_PAGE = {"accept": "text/html"}
_THE_OLD_ACCESS = "the-access-this-scenario-replaces"

type Headers = dict[str, str] | None
type Send = Callable[[TestClient, str, Headers], Response]


@dataclass(frozen=True, slots=True)
class SourceRoute:
    """A Sources route: how its request is sent, and which cases it answers here.

    `own_origin_write` runs the scenario of an admin's same-site write with the
    own origin and asserts that the route takes it; a read has none.
    `one_segment_name` is False where the name case stays beside its route.
    """

    id: str
    send: Send
    one_segment_name: bool = False
    own_origin_write: Callable[[], None] | None = None


def _taken_by_a_world(
    send: Callable[[TestClient, Headers], Response],
) -> Callable[[], None]:
    def taken() -> None:
        lobby = an_admin_over(a_world().decks, headers=_A_PAGE)

        answer = send(lobby.client, _OWN_ORIGIN)

        assert answer.status_code == HTTPStatus.OK
        assert_no_store(answer)

    return taken


def _create_taken() -> None:
    world = a_world()
    lobby = an_admin_over(world.decks, headers=_A_PAGE)
    body = a_passed_check(lobby.client, headers=_OWN_ORIGIN)

    answer = lobby.client.post(LIST, json=body, headers=_OWN_ORIGIN)

    assert answer.status_code == HTTPStatus.CREATED
    assert_no_store(answer)
    assert [source.name for source in world.store.sources] == [_NAME]


def _access_taken() -> None:
    source = replace(a_configured_source(HTTPS), name=_NAME)
    store = a_source_store(source, secret=_THE_OLD_ACCESS)
    lobby = an_admin_over(decks_over(store), headers=_A_PAGE)

    answer = renew(lobby.client, _NAME, {"secret": SENT}, headers=_OWN_ORIGIN)

    assert answer.status_code == HTTPStatus.NO_CONTENT
    assert_no_store(answer)
    assert store.secrets == {source.id: SENT}


def _create_body() -> dict[str, object]:
    return checked_body(name=_NAME, fingerprint="")


# The webhook renewal keeps its same-site and name cases in its own module, where
# a watcher over the whole drive checks that no minted secret is logged or
# answered; the removal keeps its same-site case beside the stocked shelf it
# needs to confirm the counts.
_ROUTES = (
    SourceRoute(
        "list",
        lambda client, _name, headers: client.get(LIST, headers=headers),
    ),
    SourceRoute(
        "page",
        lambda client, name, headers: client.get(
            PAGE.format(name=name), headers=headers
        ),
        one_segment_name=True,
    ),
    SourceRoute(
        "fetch",
        lambda client, name, headers: client.post(
            FETCH.format(name=name), headers=headers
        ),
        one_segment_name=True,
    ),
    SourceRoute(
        "create",
        lambda client, _name, headers: client.post(
            LIST, json=_create_body(), headers=headers
        ),
        own_origin_write=_create_taken,
    ),
    SourceRoute(
        "key-draft",
        lambda client, _name, headers: draft(client, headers),
        own_origin_write=_taken_by_a_world(draft),
    ),
    SourceRoute(
        "check",
        lambda client, _name, headers: check(client, headers),
        own_origin_write=_taken_by_a_world(check),
    ),
    SourceRoute(
        "kind",
        lambda client, _name, headers: kind(client, headers),
        own_origin_write=_taken_by_a_world(kind),
    ),
    SourceRoute(
        "access",
        lambda client, name, headers: renew(
            client, name, {"secret": SENT}, headers=headers
        ),
        one_segment_name=True,
        own_origin_write=_access_taken,
    ),
    SourceRoute(
        "webhook-secret",
        renew_webhook,
    ),
    SourceRoute(
        "removal-preview",
        preview_removal,
        one_segment_name=True,
    ),
    SourceRoute(
        "removal-delete",
        lambda client, name, headers: remove(
            client, name, deck_count=1, run_count=1, headers=headers
        ),
        one_segment_name=True,
    ),
)


def _over(routes: tuple[SourceRoute, ...]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        "route", [pytest.param(route, id=route.id) for route in routes]
    )


_EVERY_ROUTE = _over(_ROUTES)
_ROUTES_WITH_A_NAME = _over(tuple(r for r in _ROUTES if r.one_segment_name))
_ROUTES_TAKING_A_WRITE = _over(tuple(r for r in _ROUTES if r.own_origin_write))


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_scene_that_must_not_run(engine)


# Cells: access 1, check 1, create 1, removal 1, webhook 1.
@_EVERY_ROUTE
def test_a_signed_out_caller_meets_webauths_answer_not_a_problem(
    route: SourceRoute,
) -> None:
    lobby = a_lobby_over(decks_that_must_not_run())

    asking_json = route.send(lobby.client, _NAME, ASKING_FOR_JSON)
    asking_html = route.send(lobby.client, _NAME, None)

    assert asking_json.status_code == HTTPStatus.UNAUTHORIZED
    assert asking_html.status_code == HTTPStatus.FOUND
    for answer in (asking_json, asking_html):
        assert answer.headers.get("content-type") != PROBLEM_MEDIA_TYPE
        assert_no_store(answer)
        assert_nothing_returned(answer, SENT)


# Cells: check 2, create 2, removal 2, webhook 2.
@_EVERY_ROUTE
def test_a_member_is_refused_with_a_problem(route: SourceRoute) -> None:
    """SR-5: only admins create sources; no Sources route is open to a member."""
    lobby = a_member_over(decks_that_must_not_run())

    assert_problem(route.send(lobby.client, _NAME, None), HTTPStatus.FORBIDDEN, SENT)


# Cells: access 5, check 3, create 3, removal 3, webhook 3.
@_EVERY_ROUTE
def test_a_members_bearer_is_refused_with_a_problem(
    scene: Scene, route: SourceRoute
) -> None:
    answer = route.send(
        a_client_with_no_header_of_its_own(scene), _NAME, a_members_bearer(scene)
    )

    assert_problem(answer, HTTPStatus.FORBIDDEN, SENT)


# Cells: access 6, check 4, create 4, removal 4, webhook 4.
@_EVERY_ROUTE
def test_a_members_bearer_beside_an_admin_cookie_carries_the_members_rights(
    scene: Scene, route: SourceRoute
) -> None:
    browser, headers = a_members_bearer_beside_an_admin_cookie(scene)

    answer = route.send(browser, _NAME, headers)

    assert_problem(answer, HTTPStatus.FORBIDDEN, SENT)


# Cells: access 7, check 5, create 5, removal 5, webhook 5.
@_EVERY_ROUTE
def test_an_invalid_bearer_beside_an_admin_cookie_is_refused(
    scene: Scene, route: SourceRoute
) -> None:
    browser = scene.browser()
    scene.sign_in(browser, groups=ADMIN_GROUPS)

    answer = route.send(
        browser, _NAME, {"authorization": "Bearer nonsense", **SAME_ORIGIN}
    )

    assert answer.status_code == HTTPStatus.UNAUTHORIZED
    assert 'error="invalid_token"' in answer.headers["www-authenticate"]
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


# Cells: access 19, 20, 21, check 8, create 7.
@_ROUTES_TAKING_A_WRITE
def test_a_same_site_write_with_the_own_origin_is_taken(route: SourceRoute) -> None:
    assert route.own_origin_write
    route.own_origin_write()


# Cells: access 17, removal 18.
@_ROUTES_WITH_A_NAME
def test_a_name_that_is_not_one_segment_is_the_frameworks_404(
    route: SourceRoute,
) -> None:
    client = an_admin_over(decks_that_must_not_run()).client

    answer = route.send(client, "a/b", None)

    assert answer.status_code == HTTPStatus.NOT_FOUND
    assert answer.headers["content-type"] != PROBLEM_MEDIA_TYPE
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)
