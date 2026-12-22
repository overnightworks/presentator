"""The lobby app's page: which address answers it, in whose look, under which policy."""

import re
from http import HTTPStatus
from typing import Final

import pytest

from presentator.contracts.preferences import PersonPreferences, ThemeChoice
from presentator.contracts.words import SOURCE_LANGUAGE
from tests.presentator.application.support.fakes import FakePersonPreferencesStore
from tests.support.lobby import A_LOBBY_ASSET, ADMIN, Lobby, theme_on_the_page
from tests.support.lobby_app import a_lobby

_A_HASH_SOURCE: Final = re.compile(r"'sha256-[A-Za-z0-9+/]{43}='")


def _directives(policy: str) -> dict[str, list[str]]:
    named = (part.split() for part in policy.split(";") if part.strip())
    return {name: sources for name, *sources in named}


def _is_the_lobby_app(answer_text: str) -> bool:
    return A_LOBBY_ASSET in answer_text


def test_the_signed_out_login_loads_the_lobby_app(lobby: Lobby) -> None:
    answer = lobby.client.get("/login")

    assert answer.status_code == HTTPStatus.OK
    assert _is_the_lobby_app(answer.text)
    assert f'lang="{SOURCE_LANGUAGE}"' in answer.text


def test_the_query_of_a_refusal_address_cannot_choose_its_status(lobby: Lobby) -> None:
    answer = lobby.client.get("/login/no-access?status_code=200")

    assert answer.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    ("chosen", "on_the_page"),
    [
        (ThemeChoice.DARK, "dark"),
        (ThemeChoice.LIGHT, "light"),
        (ThemeChoice.FOLLOW_SYSTEM, None),
    ],
)
def test_the_lobby_app_opens_in_the_readers_own_theme(
    chosen: ThemeChoice, on_the_page: str | None
) -> None:
    """LB-2."""
    lobby = a_lobby(
        person_preferences=FakePersonPreferencesStore(
            chosen={ADMIN: PersonPreferences(theme=chosen)}
        )
    )
    lobby.sign_in()

    page = lobby.client.get("/an-address-the-app-decides").text

    assert theme_on_the_page(page) == on_the_page


def test_an_address_no_route_claims_loads_the_lobby_app_for_a_signed_in_reader(
    signed_in_lobby: Lobby,
) -> None:
    answer = signed_in_lobby.client.get("/an-address-the-app-decides")

    assert answer.status_code == HTTPStatus.OK
    assert _is_the_lobby_app(answer.text)


def test_account_is_an_address_no_route_claims_and_loads_the_lobby_app(
    signed_in_lobby: Lobby,
) -> None:
    answer = signed_in_lobby.client.get("/account")

    assert answer.status_code == HTTPStatus.OK
    assert _is_the_lobby_app(answer.text)
    assert "<form" not in answer.text


@pytest.mark.parametrize("path", ["/account", "/theme"])
def test_a_post_to_a_retired_form_address_is_the_frameworks_not_found(
    signed_in_lobby: Lobby, path: str
) -> None:
    answer = signed_in_lobby.client.post(
        path, data={"language": "de", "theme": ThemeChoice.DARK.value}
    )

    assert answer.status_code == HTTPStatus.NOT_FOUND
    assert signed_in_lobby.client.get("/api/account").json() == {
        "theme": ThemeChoice.FOLLOW_SYSTEM.value
    }


@pytest.mark.parametrize(
    "path",
    [
        "/api/no-such-route",
        "/_app/no-such-asset.js",
        "/auth/no-such-step",
        "/setup",
    ],
)
def test_an_excluded_address_stays_the_frameworks_not_found(
    signed_in_lobby: Lobby, path: str
) -> None:
    answer = signed_in_lobby.client.get(path)

    assert answer.status_code == HTTPStatus.NOT_FOUND
    assert not _is_the_lobby_app(answer.text)


def test_a_json_caller_at_an_unclaimed_address_gets_the_frameworks_not_found(
    signed_in_lobby: Lobby,
) -> None:
    answer = signed_in_lobby.client.get(
        "/an-address-the-app-decides", headers={"accept": "application/json"}
    )

    assert answer.status_code == HTTPStatus.NOT_FOUND
    assert not _is_the_lobby_app(answer.text)


def test_the_lobby_apps_assets_load_without_signing_in(lobby: Lobby) -> None:
    answer = lobby.client.get(A_LOBBY_ASSET)

    assert answer.status_code == HTTPStatus.OK


def test_the_policy_admits_the_built_bootstrap_and_no_other_inline_script(
    lobby: Lobby,
) -> None:
    policy = lobby.client.get("/login").headers["content-security-policy"]

    own_origin, bootstrap = _directives(policy)["script-src"]
    assert own_origin == "'self'"
    assert _A_HASH_SOURCE.fullmatch(bootstrap)


def test_the_policy_blocks_every_frame_in_and_of_the_lobby(lobby: Lobby) -> None:
    policy = _directives(lobby.client.get("/login").headers["content-security-policy"])

    assert policy["frame-src"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'none'"]


def test_the_policy_admits_one_style_attribute_by_its_hash_and_no_inline_style(
    lobby: Lobby,
) -> None:
    """LB-6."""
    policy = lobby.client.get("/login").headers["content-security-policy"]

    own_origin, attributes, announcer = _directives(policy)["style-src"]
    assert (own_origin, attributes) == ("'self'", "'unsafe-hashes'")
    assert _A_HASH_SOURCE.fullmatch(announcer)
