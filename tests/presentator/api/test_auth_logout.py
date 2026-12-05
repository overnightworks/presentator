"""Logging out ends the session and answers the page that ends Keycloak's too."""

import re
from dataclasses import dataclass, replace
from datetime import datetime
from html import unescape
from http import HTTPStatus
from http.cookies import SimpleCookie
from typing import override
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.ports import SessionRecord, SessionRecordStore, SessionSummary

from presentator.api.auth import LOGIN_PATH, LOGOUT_PATH
from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.words import SOURCE_LANGUAGE, Language, text
from presentator.host.oidc import oidc_client_config
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_CLIENT_CREDENTIAL,
    a_preferences,
    a_settings,
    hand_over_session_cookies,
)
from tests.support.people import a_session_id
from tests.support.sign_in_support import Scene, SceneWiring, TransactionDouble, a_scene

_A_FORM = {"content-type": "application/x-www-form-urlencoded"}
_END_SESSION = oidc_client_config(
    a_settings(), SecretStr(A_CLIENT_CREDENTIAL), origin=A_BROWSERS_ADDRESS
)
_HIDDEN_FIELD = re.compile(r'<input type="hidden" name="([^"]+)" value="([^"]*)">')


@dataclass
class Breakdown:
    """Whether the disk behind the double has failed yet; the sign-in comes first."""

    now: bool = False


@dataclass(frozen=True)
class SessionsThatBreakOnDelete(SessionRecordStore):
    """The real session store, whose delete raises once the breakdown has begun."""

    real: SessionRecordStore
    breakdown: Breakdown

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

    def load(self, session_id: str) -> SessionRecord | None:
        return self.real.load(session_id)

    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        return self.real.touch(session_id, expires_at=expires_at)

    def replace_refresh_token(
        self, session_id: str, *, refresh_token: SecretStr
    ) -> bool:
        return self.real.replace_refresh_token(session_id, refresh_token=refresh_token)

    def delete(self, session_id: str) -> None:
        if self.breakdown.now:
            message = "disk I/O error"
            raise OperationalError(None, None, Exception(message))
        self.real.delete(session_id)

    def delete_for_user(self, user_id: str) -> int:
        return self.real.delete_for_user(user_id)

    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        return self.real.summaries_for_user(user_id)

    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        self.real.prune_overflow(user_id, keep_newest)


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_scene(engine)


def _posted_fields(page: str) -> dict[str, str]:
    """The hidden fields of the page's one form, as a browser would post them."""
    return {name: unescape(value) for name, value in _HIDDEN_FIELD.findall(page)}


def _cleared_paths(set_cookie_headers: list[str]) -> dict[str, str]:
    """Each cookie a logout deleted with Max-Age=0, by exact name, to its path."""
    deletions: dict[str, str] = {}
    for header in set_cookie_headers:
        for name, morsel in SimpleCookie(header).items():
            assert morsel["max-age"] == "0"
            assert name not in deletions
            deletions[name] = morsel["path"]
    return deletions


def _directives(policy: str) -> dict[str, str]:
    return dict(part.strip().split(" ", 1) for part in policy.split(";"))


def test_logging_out_answers_the_page_that_posts_the_stored_hint_to_the_issuer(
    scene: Scene,
) -> None:
    """SI-3: the page posts the stored hint and the row is gone."""
    scene.sign_in()
    (stored,) = scene.stored_id_tokens()

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert answer.status_code == HTTPStatus.OK
    assert "location" not in answer.headers
    assert answer.headers["cache-control"] == "no-store"
    assert f'action="{_END_SESSION.end_session_endpoint}"' in answer.text
    assert _posted_fields(answer.text) == {
        "client_id": _END_SESSION.client_id,
        "post_logout_redirect_uri": _END_SESSION.post_logout_redirect_uri,
        "id_token_hint": stored,
    }
    assert scene.count("sessions") == 0
    assert _cleared_paths(answer.headers.get_list("set-cookie")) == {
        DEFAULT_SESSION_COOKIE_NAME: "/",
    }


def _arrange_no_hint(scene: Scene, arrangement: str) -> None:
    scene.sign_in()
    match arrangement:
        case "no-session-cookie":
            del scene.lobby.client.cookies[DEFAULT_SESSION_COOKIE_NAME]
        case "row-gone":
            _in_the_database(scene, "DELETE FROM sessions")
        case _:
            _in_the_database(scene, "UPDATE sessions SET id_token = NULL")


def _in_the_database(scene: Scene, statement: str) -> None:
    with scene.engine.begin() as connection:
        connection.exec_driver_sql(statement)


@pytest.mark.parametrize("arrangement", ["no-session-cookie", "row-gone", "no-token"])
def test_a_logout_with_no_stored_hint_posts_only_the_client_and_the_return_address(
    scene: Scene, arrangement: str
) -> None:
    """With no stored hint the page has no `id_token_hint`."""
    _arrange_no_hint(scene, arrangement)

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert answer.status_code == HTTPStatus.OK
    assert _posted_fields(answer.text) == {
        "client_id": _END_SESSION.client_id,
        "post_logout_redirect_uri": _END_SESSION.post_logout_redirect_uri,
    }
    assert urlsplit(_END_SESSION.post_logout_redirect_uri).path == LOGIN_PATH


def test_the_logout_page_brings_its_own_policy_naming_the_issuer(
    scene: Scene,
) -> None:
    """The page carries webauth's policy naming the issuer."""
    scene.sign_in()

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    directives = _directives(answer.headers["content-security-policy"])
    assert directives["script-src"].startswith("'sha256-")
    endpoint = urlsplit(_END_SESSION.end_session_endpoint)
    assert f"{endpoint.scheme}://{endpoint.netloc}" in directives["form-action"]
    assert A_BROWSERS_ADDRESS in directives["form-action"]
    assert "'self'" not in directives["form-action"]


def test_the_fallback_button_is_worded_in_the_catalog_source_without_other_hints(
    scene: Scene,
) -> None:
    """The button reads `logout.button` of the catalog source when nothing names one."""
    scene.sign_in()

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert (
        f'<button type="submit">{text(SOURCE_LANGUAGE, "logout.button")}</button>'
        in answer.text
    )


def test_the_logout_page_carries_the_browsers_language_as_its_lang_and_its_button(
    engine: Engine,
) -> None:
    scene = a_scene(engine, SceneWiring(preferences=a_preferences()))
    scene.sign_in()

    answer = scene.lobby.client.post(
        LOGOUT_PATH, headers={**_A_FORM, "accept-language": "en"}
    )

    assert re.search(r"<html[^>]*\blang=\"en\"", answer.text)
    assert (
        f'<button type="submit">{text("en", "logout.button")}</button>' in answer.text
    )


@pytest.mark.parametrize(
    ("account", "spoken"), [("en", "en"), ("en-GB", "en"), ("fr", SOURCE_LANGUAGE)]
)
def test_the_logout_page_follows_the_account_language_where_a_catalog_has_it(
    engine: Engine, account: str, spoken: Language
) -> None:
    scene = a_scene(engine, SceneWiring(preferences=a_preferences()))
    scene.sign_in()
    scene.sessions.delete_for_user("subject-1")
    session = scene.sessions.create(
        "subject-1",
        session_id=a_session_id(),
        now=scene.clock.now(),
        expires_at=scene.clock.now() + SESSION_LIFETIME,
        refresh_token=None,
        id_token=SecretStr("an-id-token"),
        account_language=account,
    )
    hand_over_session_cookies(scene.lobby.client, session.id, scene.config)

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert re.search(rf'<html[^>]*\blang="{spoken}"', answer.text)
    assert (
        f'<button type="submit">{text(spoken, "logout.button")}</button>' in answer.text
    )


def test_the_session_cookie_of_a_logged_out_browser_cannot_come_back(
    scene: Scene,
) -> None:
    scene.sign_in()
    cookie = scene.lobby.client.cookies[DEFAULT_SESSION_COOKIE_NAME]

    scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    scene.lobby.client.cookies.set(DEFAULT_SESSION_COOKIE_NAME, cookie)
    assert scene.lobby.client.get("/").status_code == HTTPStatus.FOUND


def test_a_logout_form_without_a_token_from_this_origin_is_accepted(
    scene: Scene,
) -> None:
    scene.sign_in()

    accepted = scene.lobby.client.post(
        LOGOUT_PATH,
        headers={**_A_FORM, "origin": scene.lobby.own_origin()},
    )

    assert accepted.status_code == HTTPStatus.OK
    assert scene.count("sessions") == 0


def test_a_stale_csrf_cookie_of_the_removed_token_layer_does_not_block_a_logout(
    scene: Scene,
) -> None:
    """The removed second cookie is ignored at logout."""
    scene.sign_in()
    scene.lobby.client.cookies.set("__Host-csrf_token", "stale")

    accepted = scene.lobby.client.post(
        LOGOUT_PATH,
        headers={**_A_FORM, "origin": scene.lobby.own_origin()},
    )

    assert accepted.status_code == HTTPStatus.OK
    assert scene.count("sessions") == 0


@pytest.mark.parametrize(
    ("headers", "sends_fetch_site"),
    [
        pytest.param(
            {"origin": "https://another.example", "sec-fetch-site": "cross-site"},
            True,
            id="foreign-origin",
        ),
        pytest.param({"sec-fetch-site": "cross-site"}, True, id="cross-site-fetch"),
        pytest.param(
            {"origin": "https://another.example"},
            False,
            id="foreign-origin-without-fetch-site",
        ),
    ],
)
def test_a_logout_form_another_site_submitted_deletes_nothing_and_goes_nowhere(
    scene: Scene,
    headers: dict[str, str],
    *,
    sends_fetch_site: bool,
) -> None:
    scene.sign_in()
    if not sends_fetch_site:
        del scene.lobby.client.headers["sec-fetch-site"]

    refused = scene.lobby.client.post(LOGOUT_PATH, headers={**_A_FORM, **headers})

    assert refused.status_code == HTTPStatus.FORBIDDEN
    assert "location" not in refused.headers
    assert scene.count("sessions") == 1


@pytest.mark.parametrize("signed_in", [True, False], ids=["signed-in", "signed-out"])
def test_a_logout_form_with_no_origin_signal_deletes_nothing_and_goes_nowhere(
    scene: Scene,
    *,
    signed_in: bool,
) -> None:
    if signed_in:
        scene.sign_in()
    del scene.lobby.client.headers["sec-fetch-site"]

    refused = scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert refused.status_code == HTTPStatus.FORBIDDEN
    assert "location" not in refused.headers
    assert scene.count("sessions") == (1 if signed_in else 0)


def test_a_logout_enters_the_transaction_once_on_a_worker_thread(
    engine: Engine,
) -> None:
    double = TransactionDouble()
    scene = a_scene(engine, SceneWiring(transaction=double.around))
    scene.sign_in()
    double.log.clear()

    scene.lobby.client.post(LOGOUT_PATH, headers=_A_FORM)

    assert [step for step, _ in double.log] == ["entered", "left"]
    assert double.log[0] == ("entered", False)


def test_a_store_failure_in_the_logout_answers_503_clears_no_cookie_and_keeps_the_row(
    engine: Engine,
) -> None:
    breakdown = Breakdown()
    double = TransactionDouble(
        through=lambda stores: replace(
            stores, sessions=SessionsThatBreakOnDelete(stores.sessions, breakdown)
        )
    )
    scene = a_scene(engine, SceneWiring(transaction=double.around))
    browser = scene.browser(raise_server_exceptions=False)
    scene.sign_in(browser)
    breakdown.now = True

    failed = browser.post(LOGOUT_PATH, headers=_A_FORM)

    assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert failed.headers.get_list("set-cookie") == []
    assert scene.count("sessions") == 1
    breakdown.now = False
    assert browser.post(LOGOUT_PATH, headers=_A_FORM).status_code == HTTPStatus.OK
    assert scene.count("sessions") == 0


def test_every_other_answer_of_the_lobby_lets_a_form_go_to_this_origin_only(
    scene: Scene,
) -> None:
    """Every other answer's `form-action` is this origin only."""
    answer = scene.lobby.client.get("/login")

    directives = _directives(answer.headers["content-security-policy"])
    assert directives["form-action"] == "'self'"


def test_a_logout_by_get_is_no_logout(scene: Scene) -> None:
    """`GET /logout` is no logout and the row stays."""
    scene.sign_in()

    answer = scene.lobby.client.get(LOGOUT_PATH)

    assert answer.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert scene.count("sessions") == 1
