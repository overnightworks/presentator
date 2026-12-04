"""An admin drafts a deploy key and checks a source address through the JSON API."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus

import pytest
from httpx2 import Response
from sqlalchemy import Engine

from presentator.api.problems import PROBLEM_MEDIA_TYPE
from presentator.application.decks import DRAFT_MAX_AGE, SourceRefusal
from presentator.contracts.decks import (
    ConnectionCheckResult,
    SourceRun,
    SourceRunFailure,
    SourceRunOutcome,
)
from presentator.contracts.models import Role
from tests.presentator.api.support.source_api_support import (
    AN_ADMIN_BY_COOKIE_AND_BEARER,
    ASKING_FOR_JSON,
    BEARER_PERSON,
    CHECK,
    HAL,
    HTTPS,
    KEY_DRAFT,
    KIND,
    LIST,
    NEW,
    SAME_ORIGIN,
    SENT,
    AdminReach,
    RecordingChecker,
    World,
    a_client_with_no_header_of_its_own,
    a_lobby_over,
    a_member_over,
    a_scene_that_must_not_run,
    a_world,
    an_admin_over,
    assert_no_store,
    assert_nothing_returned,
    assert_problem,
    assert_validation_answer,
    check,
    checked_body,
    decks_that_must_not_run,
    draft,
    kind,
    without_raising,
)
from tests.presentator.application.support.fakes import A_REACHABLE_CHECK
from tests.support.lobby import ADMIN, SOURCE_ID, Lobby, a_configured_source
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
from tests.support.sign_in_support import MEMBER, Scene, a_bearer

_SSH = "git@git.example.invalid:talks.git"
_USER_PART = "https://user:pw@git.example.invalid/talks.git"
_REFUSED_TYPE = "tag:hallucinai.de,2026-09-08:presentator/problems/source-refused"
_GIT_SAID = "git said something of its own"
_COMMIT = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"


class _CheckerThatBreaks(RecordingChecker):
    def check(self, *, url: str, ref: str, secret: str) -> ConnectionCheckResult:
        raise RuntimeError(secret)


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_scene_that_must_not_run(engine)


_ROUTES = pytest.mark.parametrize(
    "send", [draft, check, kind], ids=["key-draft", "check", "kind"]
)
_NOT_SENT_BY_THE_SAME_ORIGIN = pytest.mark.parametrize(
    "headers",
    [
        pytest.param(
            {"sec-fetch-site": "cross-site", "origin": "https://testserver"},
            id="cross-site",
        ),
        pytest.param(
            {"sec-fetch-site": "same-site", "origin": "https://elsewhere.invalid"},
            id="same-site-with-a-foreign-origin",
        ),
        pytest.param({}, id="no-claim-at-all"),
    ],
)


# 1
@_ROUTES
def test_a_signed_out_caller_meets_webauths_answer_not_a_problem(
    send: Callable[..., Response],
) -> None:
    lobby = a_lobby_over(decks_that_must_not_run())

    asking_json = send(lobby.client, ASKING_FOR_JSON)
    asking_html = send(lobby.client, None)

    assert asking_json.status_code == HTTPStatus.UNAUTHORIZED
    assert asking_html.status_code == HTTPStatus.FOUND
    for answer in (asking_json, asking_html):
        assert answer.headers.get("content-type") != PROBLEM_MEDIA_TYPE
        assert_no_store(answer)
        assert_nothing_returned(answer, SENT)


# 2
@_ROUTES
def test_a_member_is_refused_with_a_problem(send: Callable[..., Response]) -> None:
    lobby = a_member_over(decks_that_must_not_run())

    assert_problem(send(lobby.client), HTTPStatus.FORBIDDEN, SENT)


# 3
@_ROUTES
def test_a_members_bearer_is_refused_with_a_problem(
    scene: Scene, send: Callable[..., Response]
) -> None:
    answer = send(
        a_client_with_no_header_of_its_own(scene),
        a_bearer(scene, subject=BEARER_PERSON, groups=MEMBER, authorized_party=HAL),
    )

    assert_problem(answer, HTTPStatus.FORBIDDEN, SENT)


# 4
@_ROUTES
def test_a_members_bearer_beside_an_admin_cookie_carries_the_members_rights(
    scene: Scene, send: Callable[..., Response]
) -> None:
    browser = scene.browser()
    scene.sign_in(browser, groups=ADMIN_GROUPS)

    answer = send(
        browser,
        {
            **a_bearer(
                scene, subject=BEARER_PERSON, groups=MEMBER, authorized_party=HAL
            ),
            **SAME_ORIGIN,
        },
    )

    assert_problem(answer, HTTPStatus.FORBIDDEN, SENT)


# 5
@_ROUTES
def test_an_invalid_bearer_beside_an_admin_cookie_is_refused(
    scene: Scene, send: Callable[..., Response]
) -> None:
    browser = scene.browser()
    scene.sign_in(browser, groups=ADMIN_GROUPS)

    answer = send(browser, {"authorization": "Bearer nonsense", **SAME_ORIGIN})

    assert answer.status_code == HTTPStatus.UNAUTHORIZED
    assert 'error="invalid_token"' in answer.headers["www-authenticate"]
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


# 6, 7
@_ROUTES
@_NOT_SENT_BY_THE_SAME_ORIGIN
def test_the_origin_check_refuses_these_writes_before_any_port_is_touched(
    send: Callable[..., Response], headers: dict[str, str]
) -> None:
    lobby = an_admin_over(decks_that_must_not_run(), headers={"accept": "text/html"})

    answer = send(lobby.client, headers)

    assert answer.status_code == HTTPStatus.FORBIDDEN
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


# 8
@_ROUTES
def test_a_same_site_write_with_the_own_origin_is_taken(
    send: Callable[..., Response],
) -> None:
    lobby = an_admin_over(a_world().decks, headers={"accept": "text/html"})

    answer = send(
        lobby.client,
        {"sec-fetch-site": "same-site", "origin": "https://testserver"},
    )

    assert answer.status_code == HTTPStatus.OK
    assert_no_store(answer)


# 9, 10
@AN_ADMIN_BY_COOKIE_AND_BEARER
def test_an_admin_drafts_a_key_and_the_private_half_is_in_no_answer(
    reach: AdminReach, engine: Engine
) -> None:
    world = a_world()
    instance = reach(world, engine)

    answer = draft(instance.client, instance.headers)

    (stored,) = world.drafts.drafts.values()
    assert answer.status_code == HTTPStatus.OK
    assert answer.json() == {"id": stored.id, "public_key": stored.public_key}
    assert stored.owner_id == instance.person_id
    assert_no_store(answer)
    assert_nothing_returned(answer, stored.private_key)


# 11
def test_a_draft_is_reused_until_it_is_older_than_the_limit() -> None:
    world = a_world()
    client = an_admin_over(world.decks).client

    first = draft(client)
    again = draft(client)
    world.clock.advance(DRAFT_MAX_AGE + timedelta(seconds=1))
    later = draft(client)

    assert again.json() == first.json()
    assert later.json()["id"] != first.json()["id"]
    for answer in (first, again, later):
        assert_no_store(answer)


# 12
def test_two_admins_each_get_their_own_draft() -> None:
    world = a_world()
    first = an_admin_over(world.decks)
    second = first.another_browser()
    second.sign_in(username="second-admin", role=Role.ADMIN)

    mine = draft(first.client)
    theirs = draft(second.client)

    assert mine.json()["id"] != theirs.json()["id"]
    assert_no_store(mine)
    assert_no_store(theirs)
    assert set(world.drafts.drafts) == {ADMIN, "id-of-second-admin"}


# 13
@AN_ADMIN_BY_COOKIE_AND_BEARER
def test_a_reachable_https_check_hands_the_token_to_the_checker_and_back_to_nobody(
    reach: AdminReach, engine: Engine
) -> None:
    world = a_world()
    instance = reach(world, engine)

    answer = check(instance.client, instance.headers)

    body = answer.json()
    assert answer.status_code == HTTPStatus.OK
    assert body["failure"] is None
    assert body["commit"] == A_REACHABLE_CHECK.commit
    assert body["fingerprint"]
    assert world.checker.asked == [(HTTPS, SENT)]
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


# 14
@pytest.mark.parametrize("failure", list(SourceRunFailure))
def test_an_unreachable_check_answers_its_failure_and_no_fingerprint(
    failure: SourceRunFailure,
) -> None:
    found = ConnectionCheckResult(failure=failure, commit=None, detail=_GIT_SAID)
    world = a_world(RecordingChecker(answer=found))

    answer = check(an_admin_over(world.decks).client)

    assert answer.status_code == HTTPStatus.OK
    assert {
        key: answer.json()[key]
        for key in ("failure", "commit", "detail", "fingerprint")
    } == {
        "failure": failure,
        "commit": None,
        "detail": _GIT_SAID if failure is SourceRunFailure.FAILED else None,
        "fingerprint": None,
    }
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


@pytest.mark.parametrize("failure", [None, *SourceRunFailure])
def test_a_check_says_the_state_a_run_with_the_same_failure_lists_as(
    failure: SourceRunFailure | None,
) -> None:
    found = ConnectionCheckResult(
        failure=failure,
        commit=None if failure else _COMMIT,
        detail=None,
        fingerprint=None if failure else "proof",
    )
    world = a_world(RecordingChecker(answer=found))
    world.store.sources.append(a_configured_source(HTTPS))
    world.decks.source_runs.record(
        SourceRun(
            source_id=SOURCE_ID,
            at=world.clock.now(),
            outcome=SourceRunOutcome.SUCCESS
            if failure is None
            else SourceRunOutcome.FAILURE,
            commit=_COMMIT if failure is None else None,
            reason=failure,
        )
    )
    client = an_admin_over(world.decks).client

    listed_state = client.get(LIST, headers=ASKING_FOR_JSON).json()["sources"][0][
        "state"
    ]
    checked_state = check(client).json()["state"]

    assert checked_state == listed_state


# 15
def test_an_ssh_check_probes_with_the_admins_own_draft_and_never_shows_it() -> None:
    world = a_world()
    client = an_admin_over(world.decks).client
    drafted = draft(client).json()
    (stored,) = world.drafts.drafts.values()

    answer = client.post(
        CHECK,
        json=checked_body(url=_SSH, secret=None, key_draft_id=drafted["id"]),
    )

    assert answer.json()["failure"] is None
    assert world.checker.asked == [(_SSH, stored.private_key)]
    assert_no_store(answer)
    assert_nothing_returned(answer, stored.private_key)


@pytest.mark.parametrize("which", ["foreign", "stale"])
def test_an_ssh_check_with_a_foreign_or_stale_draft_is_refused_unprobed(
    which: str,
) -> None:
    world = a_world()
    admin = an_admin_over(world.decks)
    client = admin.client
    drafted = draft(client).json()
    other = admin.another_browser()
    other.sign_in(username="second-admin", role=Role.ADMIN)
    sent = draft(other.client).json()["id"] if which == "foreign" else drafted["id"]
    if which == "stale":
        world.clock.advance(DRAFT_MAX_AGE + timedelta(seconds=1))

    answer = client.post(
        CHECK,
        json=checked_body(url=_SSH, secret=None, key_draft_id=sent),
    )

    assert answer.status_code == HTTPStatus.OK
    assert answer.json()["failure"] == SourceRunFailure.REFUSED
    assert answer.json()["fingerprint"] is None
    assert world.checker.asked == []
    assert_no_store(answer)


# 16
@pytest.mark.parametrize(
    "body",
    [
        checked_body(url=_USER_PART),
        checked_body(url="http://git.example.invalid/talks.git"),
        checked_body(url="ftp://git.example.invalid/talks.git"),
        checked_body(url="   "),
    ],
    ids=["user-part", "plain-http", "ftp", "blank"],
)
def test_an_address_naming_no_access_is_a_typed_source_refused_problem(
    body: dict[str, object],
) -> None:
    world = a_world()

    answer = an_admin_over(world.decks).client.post(CHECK, json=body)

    assert_problem(answer, HTTPStatus.UNPROCESSABLE_ENTITY, SENT, "pw")
    problem = answer.json()
    assert problem["reason"] == SourceRefusal.UNKNOWN_ACCESS
    assert problem["title"] == HTTPStatus.UNPROCESSABLE_ENTITY.phrase
    assert problem["status"] == answer.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert problem["type"] == _REFUSED_TYPE
    assert world.checker.asked == []


# 17
@pytest.mark.parametrize(
    "body",
    [
        {"secret": SENT},
        checked_body(secret=12345),
    ],
    ids=["url-missing", "secret-a-number"],
)
def test_a_malformed_check_is_the_validation_answer_without_what_was_sent(
    body: dict[str, object],
) -> None:
    lobby = an_admin_over(decks_that_must_not_run())

    answer = lobby.client.post(CHECK, json=body)

    assert_validation_answer(answer, SENT, "12345")


# 18
@pytest.mark.parametrize("path", [KEY_DRAFT, CHECK, KIND])
def test_a_method_the_routes_do_not_offer_is_the_frameworks_405(path: str) -> None:
    lobby = an_admin_over(decks_that_must_not_run())

    answer = lobby.client.get(path, headers=SAME_ORIGIN)

    assert answer.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert_no_store(answer)


def test_the_reserved_name_is_no_source_page() -> None:
    lobby = an_admin_over(a_world().decks)

    answer = lobby.client.get(NEW, headers=ASKING_FOR_JSON)

    assert_problem(answer, HTTPStatus.NOT_FOUND)


# 22
@pytest.mark.parametrize(
    ("url", "access"),
    [
        (HTTPS, "https-token"),
        (f"  {HTTPS}  ", "https-token"),
        (_SSH, "ssh-deploy-key"),
        ("ssh://git@git.example.invalid/talks.git", "ssh-deploy-key"),
        ("/srv/decks", None),
        ("file:///srv/decks", None),
        ("http://git.example.invalid/talks.git", None),
        ("ftp://git.example.invalid/talks.git", None),
        (_USER_PART, None),
        ("https://git.example.invalid/a\nb", None),
        ("", None),
        ("   ", None),
    ],
    ids=[
        "https",
        "padded-https",
        "scp",
        "ssh-scheme",
        "bare-path",
        "file-scheme",
        "plain-http",
        "ftp",
        "user-part",
        "control-character",
        "empty",
        "blank",
    ],
)
def test_the_kind_route_answers_the_access_the_address_names_without_an_error(
    url: str, access: str | None
) -> None:
    lobby = an_admin_over(decks_that_must_not_run())

    answer = kind(lobby.client, url=url)

    assert answer.status_code == HTTPStatus.OK
    assert answer.json() == {"access": access}
    assert_no_store(answer)


def test_the_kind_route_ignores_what_else_the_request_carries() -> None:
    lobby = an_admin_over(decks_that_must_not_run())

    answer = lobby.client.post(
        KIND, json={"url": _SSH, "access": "https-token", "secret": SENT}
    )

    assert answer.json() == {"access": "ssh-deploy-key"}
    assert_nothing_returned(answer, SENT)


def test_the_kind_route_never_echoes_the_address_it_was_given() -> None:
    lobby = an_admin_over(decks_that_must_not_run())

    answer = kind(lobby.client, url=_USER_PART)

    assert answer.json() == {"access": None}
    assert_nothing_returned(answer, "user:pw", "pw")


# 19
_SECRET_NUMBER = 7391825


@dataclass(frozen=True, slots=True)
class _Logged:
    send: Callable[[World, Lobby], Response]
    status: HTTPStatus
    found: ConnectionCheckResult = A_REACHABLE_CHECK


def _ssh_body(draft_id: str) -> dict[str, object]:
    return checked_body(url=_SSH, secret=None, key_draft_id=draft_id)


def _own_draft_check(_world: World, lobby: Lobby) -> Response:
    drafted = draft(lobby.client).json()
    return lobby.client.post(CHECK, json=_ssh_body(drafted["id"]))


def _foreign_draft_check(_world: World, lobby: Lobby) -> Response:
    other = lobby.another_browser()
    other.sign_in(username="second-admin", role=Role.ADMIN)
    theirs = draft(other.client).json()
    return lobby.client.post(CHECK, json=_ssh_body(theirs["id"]))


def _stale_draft_check(world: World, lobby: Lobby) -> Response:
    drafted = draft(lobby.client).json()
    world.clock.advance(DRAFT_MAX_AGE + timedelta(seconds=1))
    return lobby.client.post(CHECK, json=_ssh_body(drafted["id"]))


def _expired_draft(world: World, lobby: Lobby) -> Response:
    draft(lobby.client)
    world.clock.advance(DRAFT_MAX_AGE + timedelta(seconds=1))
    return draft(lobby.client)


def _second_admins_draft(_world: World, lobby: Lobby) -> Response:
    other = lobby.another_browser()
    other.sign_in(username="second-admin", role=Role.ADMIN)
    draft(lobby.client)
    return draft(other.client)


def _posting(**changes: object) -> Callable[[World, Lobby], Response]:
    return lambda _world, lobby: lobby.client.post(CHECK, json=checked_body(**changes))


_LOGGED = {
    "10 draft": _Logged(lambda _w, lobby: draft(lobby.client), HTTPStatus.OK),
    "11 reused": _Logged(
        lambda _w, lobby: (draft(lobby.client), draft(lobby.client))[1], HTTPStatus.OK
    ),
    "11 expired": _Logged(_expired_draft, HTTPStatus.OK),
    "12 two admins": _Logged(_second_admins_draft, HTTPStatus.OK),
    "13 reachable": _Logged(_posting(), HTTPStatus.OK),
    "22 kind of https": _Logged(lambda _w, lobby: kind(lobby.client), HTTPStatus.OK),
    **{
        f"14 {failure.value}": _Logged(
            _posting(),
            HTTPStatus.OK,
            ConnectionCheckResult(failure=failure, commit=None, detail=_GIT_SAID),
        )
        for failure in SourceRunFailure
    },
    "15 own draft": _Logged(_own_draft_check, HTTPStatus.OK),
    "15 foreign draft": _Logged(_foreign_draft_check, HTTPStatus.OK),
    "15 stale draft": _Logged(_stale_draft_check, HTTPStatus.OK),
    "16 user part": _Logged(_posting(url=_USER_PART), HTTPStatus.UNPROCESSABLE_ENTITY),
    "17 missing url": _Logged(
        lambda _w, lobby: lobby.client.post(CHECK, json={"secret": SENT}),
        HTTPStatus.UNPROCESSABLE_ENTITY,
    ),
    "22 kind without an address": _Logged(
        lambda _w, lobby: lobby.client.post(KIND, json={"url": 7}),
        HTTPStatus.UNPROCESSABLE_ENTITY,
    ),
    "22 kind of a user part": _Logged(
        lambda _w, lobby: kind(lobby.client, url=_USER_PART), HTTPStatus.OK
    ),
    "17 number": _Logged(
        _posting(secret=_SECRET_NUMBER), HTTPStatus.UNPROCESSABLE_ENTITY
    ),
}


@pytest.mark.parametrize("logged", _LOGGED.values(), ids=_LOGGED.keys())
def test_no_log_record_carries_the_token_or_a_private_half(
    logged: _Logged,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = a_world(RecordingChecker(answer=logged.found))
    lobby = an_admin_over(world.decks)

    with caplog.at_level(logging.DEBUG):
        answer = logged.send(world, lobby)

    assert answer.status_code == logged.status
    assert_no_store(answer)
    assert caplog.records
    for value in (SENT, _USER_PART, "user:pw", str(_SECRET_NUMBER)):
        assert value not in caplog.text
    for private_key in world.drafts.private_keys:
        assert private_key not in caplog.text


# 20
def test_a_checker_that_raises_is_the_plain_server_error_without_the_token() -> None:
    world = a_world(_CheckerThatBreaks())
    lobby = an_admin_over(world.decks)

    answer = without_raising(lobby).post(CHECK, json=checked_body())

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert answer.headers["content-type"] != PROBLEM_MEDIA_TYPE
    assert_no_store(answer)
    assert_nothing_returned(answer, SENT)


# 21
def test_the_generated_spec_types_the_refusal_and_both_forbidden_answers() -> None:
    spec = an_admin_over(decks_that_must_not_run()).app.openapi()
    check = spec["paths"][CHECK]["post"]["responses"]
    refused = check["422"]["content"][PROBLEM_MEDIA_TYPE]["schema"]

    assert set(check["422"]["content"]) == {PROBLEM_MEDIA_TYPE, "application/json"}
    assert refused["properties"]["reason"]["enum"] == [r.value for r in SourceRefusal]
    assert refused["properties"]["type"]["const"] == _REFUSED_TYPE
    assert {"type", "title", "status", "reason"} <= set(refused["required"])
    for path in (KEY_DRAFT, CHECK, KIND):
        forbidden = spec["paths"][path]["post"]["responses"]["403"]
        assert set(forbidden["content"]) == {PROBLEM_MEDIA_TYPE}
