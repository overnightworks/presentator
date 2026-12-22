"""`GET /api/session` tells a page who reads, in which language and theme."""

from datetime import timedelta
from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient
from webauth.ports import AccountTheme

from presentator.api.auth import LOGOUT_PATH, START_SIGN_IN_PATH
from presentator.api.session_api import SessionView
from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.models import Role, User
from presentator.contracts.preferences import PersonPreferences, ThemeChoice
from presentator.contracts.words import SOURCE_LANGUAGE
from tests.presentator.application.support.fakes import FakePersonPreferencesStore
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    A_TALK_ADDRESS,
    AN_ISSUER,
    NEIGHBOUR,
    USERNAME,
    Lobby,
    a_crowd,
    a_preferences,
    a_signed_in_session,
    account_id_of,
    hand_cookies_to,
    theme_on_the_page,
)
from tests.support.lobby_app import (
    a_browser_at,
    a_lobby,
    a_lobby_app,
    a_lobby_that_claims_no_origin_of_its_own,
)
from tests.support.sign_in_scene import Scene, a_bearer
from tests.support.sign_in_support import ADMIN, MEMBER

_SESSION = "/api/session"
_JSON = {"accept": "application/json"}
_HAL = "hal-client"
_SUBJECT = "keycloak-subject-of-a-member"


def a_lobby_speaking(*, account: str | None = None, signed_in: bool = True) -> Lobby:
    """A lobby with its reader's account language, when the reader is signed in."""
    people = a_crowd()
    app, _ = a_lobby_app(people=people, preferences=a_preferences())
    lobby = a_browser_at(
        app, people=people, base_url=A_BROWSERS_ADDRESS, headers=A_BROWSERS_HEADERS
    )
    if signed_in:
        person = User(id="id-of-a-person", username=USERNAME, role=Role.USER)
        people.users.add(person)
        session = a_signed_in_session(
            people.sessions, lobby.config, person.id, account_language=account
        )
        hand_cookies_to(lobby.client, session.cookies)
    return lobby


def _asking_in(browser: str | None) -> dict[str, str]:
    return {} if browser is None else {"accept-language": browser}


def choose(lobby: Lobby, *, theme: ThemeChoice) -> None:
    lobby.client.put("/api/account", json={"theme": theme.value})


def test_a_signed_out_caller_gets_the_source_language_and_no_person() -> None:
    lobby = a_lobby()

    answer = lobby.client.get(_SESSION)

    assert answer.status_code == HTTPStatus.OK
    assert answer.headers["cache-control"] == "no-store"
    view = SessionView.model_validate(answer.json())
    assert view.person is None
    assert view.theme == ThemeChoice.FOLLOW_SYSTEM
    assert view.language == SOURCE_LANGUAGE
    assert view.sign_in.start == START_SIGN_IN_PATH
    assert view.sign_in.logout == LOGOUT_PATH
    assert view.sign_in.talk_start == f"{A_TALK_ADDRESS}{START_SIGN_IN_PATH}"


@pytest.mark.parametrize("signed_in", [False, True])
def test_the_session_names_the_central_account_at_the_configured_issuer(
    *, signed_in: bool
) -> None:
    lobby = a_lobby()
    if signed_in:
        lobby.sign_in()

    body = lobby.client.get(_SESSION).json()

    assert body["sign_in"] == {
        "start": START_SIGN_IN_PATH,
        "logout": LOGOUT_PATH,
        "talk_start": f"{A_TALK_ADDRESS}{START_SIGN_IN_PATH}",
        "account_console_url": f"{AN_ISSUER}/account",
    }
    assert set(body) == {"person", "theme", "language", "sign_in"}


def test_a_persons_own_theme_wins_and_no_language_at_all_reads_the_catalog_source() -> (
    None
):
    admin = a_lobby()
    admin.sign_in()
    member = admin.another_browser()
    member.sign_in(username=NEIGHBOUR)
    choose(member, theme=ThemeChoice.DARK)

    body = member.client.get(_SESSION).json()

    assert body["person"] == {"username": NEIGHBOUR, "role": "user"}
    assert body["theme"] == "dark"
    assert body["language"] == SOURCE_LANGUAGE


@pytest.mark.parametrize(
    ("chosen", "claimed", "on_the_page"),
    [
        (ThemeChoice.DARK, AccountTheme.LIGHT, "dark"),
        (ThemeChoice.LIGHT, AccountTheme.DARK, "light"),
        (ThemeChoice.FOLLOW_SYSTEM, AccountTheme.DARK, None),
    ],
    ids=["chosen dark stands", "chosen light stands", "follow system stands"],
)
def test_a_persons_own_theme_wins_over_the_opposite_one_of_their_sign_in(
    scene: Scene,
    chosen: ThemeChoice,
    claimed: AccountTheme,
    on_the_page: str | None,
) -> None:
    """LB-2."""
    scene.sign_in()
    choose(scene.lobby, theme=chosen)

    scene.issuer.subject_claims["subject-1"]["theme"] = claimed.value
    scene.sign_in()

    session = scene.sessions.load(scene.session_id_of())
    assert session is not None
    assert session.account_theme is claimed
    assert scene.lobby.client.get(_SESSION).json()["theme"] == chosen.value
    page = scene.lobby.client.get("/an-address-the-app-decides").text
    assert theme_on_the_page(page) == on_the_page


def test_an_admin_is_told_apart_by_role() -> None:
    lobby = a_lobby()
    lobby.sign_in()

    assert lobby.client.get(_SESSION).json()["person"] == {
        "username": USERNAME,
        "role": "admin",
    }


@pytest.mark.parametrize(
    ("account", "browser", "spoken"),
    [
        ("en", "de", "en"),
        ("de", "en", "de"),
        ("de-AT", "en", "de"),
        ("fr", "en", "en"),
        ("en", None, "en"),
        (None, "en", "en"),
        (None, "de", "de"),
        (None, "fr", SOURCE_LANGUAGE),
        (None, None, SOURCE_LANGUAGE),
    ],
    ids=[
        "account-beats-browser",
        "account-german-beats-english-browser",
        "region-of-an-offered-account-language",
        "unoffered-account-falls-to-browser",
        "account-without-browser",
        "browser-english-without-account",
        "browser-german-without-account",
        "unoffered-browser-reads-source",
        "neither-reads-source",
    ],
)
def test_the_language_is_the_accounts_else_the_browsers_else_the_catalog_source(
    account: str | None, browser: str | None, spoken: str
) -> None:
    """LB-1."""
    lobby = a_lobby_speaking(account=account)

    answer = lobby.client.get(_SESSION, headers=_asking_in(browser))

    assert answer.status_code == HTTPStatus.OK
    assert answer.json()["language"] == spoken


@pytest.mark.parametrize(
    ("browser", "spoken"),
    [("en", "en"), ("de", "de"), ("fr", SOURCE_LANGUAGE), (None, SOURCE_LANGUAGE)],
)
def test_a_signed_out_caller_reads_in_the_browsers_language(
    browser: str | None, spoken: str
) -> None:
    lobby = a_lobby_speaking(signed_in=False)

    answer = lobby.client.get(_SESSION, headers=_asking_in(browser))

    assert answer.json()["language"] == spoken


def test_the_lobby_shells_html_lang_follows_the_account_language() -> None:
    lobby = a_lobby_speaking(account="en")

    page = lobby.client.get("/an-address-the-app-decides").text

    assert 'lang="en"' in page


def test_the_lobby_shells_html_lang_follows_the_browser_without_an_account() -> None:
    lobby = a_lobby_speaking(account=None)

    page = lobby.client.get(
        "/an-address-the-app-decides", headers=_asking_in("en")
    ).text

    assert 'lang="en"' in page


@pytest.mark.parametrize("cookie", ["forged", "ended", "expired"])
def test_an_unknown_ended_or_expired_session_is_nobody_not_an_error(
    cookie: str,
) -> None:
    lobby = a_lobby()
    lobby.sign_in()
    if cookie == "ended":
        lobby.people.sessions.delete_for_user(account_id_of(USERNAME))
    elif cookie == "expired":
        lobby.clock.advance(SESSION_LIFETIME + timedelta(seconds=1))
    else:
        lobby.client.cookies.set(lobby.config.session_cookie_name, cookie)

    answer = lobby.client.get(_SESSION)

    assert answer.status_code == HTTPStatus.OK
    assert answer.json()["person"] is None


class _UnreadablePersonPreferences(FakePersonPreferencesStore):
    def read(self, user_id: str) -> PersonPreferences | None:
        message = f"preference store unavailable for {user_id}"
        raise RuntimeError(message)


def test_a_preference_store_that_fails_is_an_error_never_a_default() -> None:
    lobby = a_lobby(person_preferences=_UnreadablePersonPreferences())
    lobby.sign_in()
    quiet = TestClient(
        lobby.served,
        base_url=str(lobby.client.base_url),
        follow_redirects=False,
        headers=dict(lobby.client.headers),
        raise_server_exceptions=False,
    )
    quiet.cookies.update(lobby.client.cookies)

    answer = quiet.get(_SESSION)

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


def test_a_post_without_provenance_is_refused_by_the_origin_check() -> None:
    lobby = a_lobby_that_claims_no_origin_of_its_own()

    answer = lobby.client.post(_SESSION)

    assert answer.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    ("groups", "role"), [(MEMBER, "user"), (ADMIN, "admin")], ids=["user", "admin"]
)
def test_a_persons_bearer_alone_is_that_person_with_the_role_in_the_token(
    scene: Scene, groups: list[str], role: str
) -> None:
    program = scene.browser()

    answer = program.get(
        _SESSION,
        headers={
            **a_bearer(scene, subject=_SUBJECT, groups=groups, authorized_party=_HAL),
        },
    )

    assert answer.status_code == HTTPStatus.OK
    assert answer.json()["person"]["role"] == role


def test_a_bearer_wins_over_another_persons_cookie_and_keeps_its_own_overrides(
    scene: Scene,
) -> None:
    browser = scene.browser()
    scene.sign_in(browser, subject="the-cookies-person", username="cookie-person")
    owner = scene.browser()
    scene.sign_in(owner, subject=_SUBJECT, username="token-person")
    owner.put("/api/account", json={"theme": "dark"})

    answer = browser.get(
        _SESSION,
        headers={
            **a_bearer(scene, subject=_SUBJECT, groups=MEMBER, authorized_party=_HAL),
        },
    )

    body = answer.json()
    assert body["person"]["username"] == "token-person"
    assert body["theme"] == "dark"


def test_an_invalid_bearer_beside_a_valid_cookie_is_refused_not_the_cookies_person(
    scene: Scene,
) -> None:
    browser = scene.browser()
    scene.sign_in(browser)

    answer = browser.get(
        _SESSION, headers={"authorization": "Bearer nonsense", **_JSON}
    )

    assert answer.status_code == HTTPStatus.UNAUTHORIZED
    assert 'error="invalid_token"' in answer.headers["www-authenticate"]
