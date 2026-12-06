"""Logging out ends the session and answers the page that ends Keycloak's too."""

import re
from http import HTTPStatus
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import pytest
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME

from presentator.api.auth import LOGIN_PATH, LOGOUT_PATH
from presentator.contracts.words import SOURCE_LANGUAGE, Language, text
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    a_preferences,
    a_signed_in_session,
    hand_cookies_to,
)
from tests.support.logout_page import A_FORM, END_SESSION, posted_fields
from tests.support.sign_in_scene import Scene, SceneWiring, a_scene
from tests.support.sign_in_support import TransactionDouble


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

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert answer.status_code == HTTPStatus.OK
    assert "location" not in answer.headers
    assert answer.headers["cache-control"] == "no-store"
    assert f'action="{END_SESSION.end_session_endpoint}"' in answer.text
    assert posted_fields(answer.text) == {
        "client_id": END_SESSION.client_id,
        "post_logout_redirect_uri": END_SESSION.post_logout_redirect_uri,
        "id_token_hint": stored,
    }
    assert scene.count("sessions") == 0
    assert _cleared_paths(answer.headers.get_list("set-cookie")) == {
        DEFAULT_SESSION_COOKIE_NAME: "/",
    }


def test_a_logout_without_a_session_cookie_posts_only_the_client_and_the_return_address(
    scene: Scene,
) -> None:
    """With no stored hint the page has no `id_token_hint`."""
    scene.sign_in()
    del scene.lobby.client.cookies[DEFAULT_SESSION_COOKIE_NAME]

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert answer.status_code == HTTPStatus.OK
    assert posted_fields(answer.text) == {
        "client_id": END_SESSION.client_id,
        "post_logout_redirect_uri": END_SESSION.post_logout_redirect_uri,
    }
    assert urlsplit(END_SESSION.post_logout_redirect_uri).path == LOGIN_PATH


def test_the_logout_page_brings_its_own_policy_naming_the_issuer(
    scene: Scene,
) -> None:
    """The page carries webauth's policy naming the issuer."""
    scene.sign_in()

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    directives = _directives(answer.headers["content-security-policy"])
    assert directives["script-src"].startswith("'sha256-")
    endpoint = urlsplit(END_SESSION.end_session_endpoint)
    assert f"{endpoint.scheme}://{endpoint.netloc}" in directives["form-action"]
    assert A_BROWSERS_ADDRESS in directives["form-action"]
    assert "'self'" not in directives["form-action"]


def test_the_fallback_button_is_worded_in_the_catalog_source_without_other_hints(
    scene: Scene,
) -> None:
    """The button reads `logout.button` of the catalog source when nothing names one."""
    scene.sign_in()

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert (
        f'<button type="submit">{text(SOURCE_LANGUAGE, "logout.button")}</button>'
        in answer.text
    )


def test_the_logout_page_carries_the_browsers_language_as_its_lang_and_its_button() -> (
    None
):
    scene = a_scene(SceneWiring(preferences=a_preferences()))
    scene.sign_in()

    answer = scene.lobby.client.post(
        LOGOUT_PATH, headers={**A_FORM, "accept-language": "en"}
    )

    assert re.search(r"<html[^>]*\blang=\"en\"", answer.text)
    assert (
        f'<button type="submit">{text("en", "logout.button")}</button>' in answer.text
    )


@pytest.mark.parametrize(
    ("account", "spoken"), [("en", "en"), ("en-GB", "en"), ("fr", SOURCE_LANGUAGE)]
)
def test_the_logout_page_follows_the_account_language_where_a_catalog_has_it(
    account: str, spoken: Language
) -> None:
    scene = a_scene(SceneWiring(preferences=a_preferences()))
    scene.sign_in()
    scene.sessions.delete_for_user("subject-1")
    session = a_signed_in_session(
        scene.sessions, scene.config, "subject-1", account_language=account
    )
    hand_cookies_to(scene.lobby.client, session.cookies)

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert re.search(rf'<html[^>]*\blang="{spoken}"', answer.text)
    assert (
        f'<button type="submit">{text(spoken, "logout.button")}</button>' in answer.text
    )


def test_the_session_cookie_of_a_logged_out_browser_cannot_come_back(
    scene: Scene,
) -> None:
    scene.sign_in()
    cookie = scene.lobby.client.cookies[DEFAULT_SESSION_COOKIE_NAME]

    scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    scene.lobby.client.cookies.set(DEFAULT_SESSION_COOKIE_NAME, cookie)
    assert scene.lobby.client.get("/").status_code == HTTPStatus.FOUND


def test_a_logout_form_without_a_token_from_this_origin_is_accepted(
    scene: Scene,
) -> None:
    scene.sign_in()

    accepted = scene.lobby.client.post(
        LOGOUT_PATH,
        headers={**A_FORM, "origin": scene.lobby.own_origin()},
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
        headers={**A_FORM, "origin": scene.lobby.own_origin()},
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

    refused = scene.lobby.client.post(LOGOUT_PATH, headers={**A_FORM, **headers})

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

    refused = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert refused.status_code == HTTPStatus.FORBIDDEN
    assert "location" not in refused.headers
    assert scene.count("sessions") == (1 if signed_in else 0)


def test_a_logout_enters_the_transaction_once_on_a_worker_thread() -> None:
    double = TransactionDouble()
    scene = a_scene(SceneWiring(transaction=double.around))
    scene.sign_in()
    double.log.clear()

    scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert [step for step, _ in double.log] == ["entered", "left"]
    assert double.log[0] == ("entered", False)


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
