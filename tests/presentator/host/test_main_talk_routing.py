"""The composition root wires each hostname to its own app, over the real stores."""

from http import HTTPStatus
from urllib.parse import urlsplit

import pytest
from sqlalchemy import Engine, text
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from webauth.config import installed_web_auth_config
from webauth.web_auth import IssuerCalls
from webauth_testing import FakeIssuer, session_cookies

from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.api.auth import START_SIGN_IN_PATH
from presentator.api.talk import TALK_PERMISSIONS_POLICY, talk_content_security_policy
from presentator.contracts.models import Role, User
from presentator.host import main
from presentator.host.config import load_settings
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    a_signed_in_session,
    hand_cookies_to,
)
from tests.support.people import seed_user
from tests.support.sign_in_support import the_query_of_signing_in
from tests.support.talk_support import A_DECK

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]

_LOBBY_HOST = str(urlsplit(A_BROWSERS_ADDRESS).hostname)
_JSON = {"accept": "application/json"}
_NOT_FOUND = HTTPStatus.NOT_FOUND
_ADMIN = User(id="id-of-felix", username="felix", role=Role.ADMIN)


@pytest.mark.usefixtures("environment", "served_database")
def test_the_composition_root_wires_the_talk_host_to_its_own_policy() -> None:
    settings = load_settings()
    router = main.served_by_host(main.build_instance(settings), settings)
    talk = TestClient(router, base_url=settings.talk_origin, follow_redirects=False)

    root = talk.get("/")
    from_the_lobby = talk.post(
        "/logout",
        headers={"origin": settings.public_origin, "sec-fetch-site": "same-site"},
    )
    from_the_talk_host = talk.post("/logout", headers={"origin": settings.talk_origin})

    assert root.status_code == HTTPStatus.SEE_OTHER
    assert root.headers["location"] == settings.public_origin
    assert root.headers["content-security-policy"] == talk_content_security_policy()
    assert root.headers["permissions-policy"] == TALK_PERMISSIONS_POLICY
    assert "microphone=(self)" in TALK_PERMISSIONS_POLICY
    assert from_the_lobby.status_code == HTTPStatus.FORBIDDEN
    assert from_the_talk_host.status_code != HTTPStatus.FORBIDDEN


@pytest.mark.usefixtures("environment", "served_database")
def test_the_composition_root_serves_the_copresenter_at_the_talk_host_only(
    engine: Engine,
) -> None:
    """CP-13."""
    settings = load_settings()
    instance = main.build_instance(settings)
    router = main.served_by_host(instance, settings)
    seed_user(engine, _ADMIN)
    session = a_signed_in_session(
        PostgresSessions(engine),
        installed_web_auth_config(instance.lobby),
        _ADMIN.id,
    )
    lobby = TestClient(router, base_url=settings.public_origin)
    talk = TestClient(router, base_url=settings.talk_origin)
    hand_cookies_to(lobby, session.cookies)
    hand_cookies_to(
        talk,
        session_cookies(session.session_id, installed_web_auth_config(instance.talk)),
    )
    hearing = f"wss://{_LOBBY_HOST}/copresenter/hear?language=de"
    talking = f"wss://{_LOBBY_HOST}/copresenter/talk?deck={A_DECK}&language=de"

    at_the_lobby = lobby.get("/copresenter/who", headers=_JSON)
    at_the_talk_host = talk.get("/copresenter/who", headers=_JSON)
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        lobby.websocket_connect(hearing, headers={"origin": settings.public_origin}),
    ):
        pytest.fail("the lobby accepted a hearing")
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        lobby.websocket_connect(talking, headers={"origin": settings.public_origin}),
    ):
        pytest.fail("the lobby accepted a talk")

    assert at_the_lobby.status_code == _NOT_FOUND
    assert at_the_talk_host.status_code == _NOT_FOUND
    assert at_the_lobby.json() == lobby.get("/no-such-route", headers=_JSON).json()
    assert at_the_talk_host.json() != at_the_lobby.json()


@pytest.mark.usefixtures("environment", "served_database")
def test_the_talk_hosts_sign_in_stores_no_id_token_while_the_lobbys_does(
    engine: Engine,
) -> None:
    """The lobby row keeps the ID token, talk row none."""
    settings = load_settings()
    issuer = FakeIssuer(issuer=settings.oidc_issuer, client_id=settings.realm.client_id)

    router = main.served_by_host(
        main.build_instance(
            settings,
            IssuerCalls(
                post_token_request=issuer.post_token_request,
                fetch_key_set=issuer.fetch_key_set,
            ),
        ),
        settings,
    )

    def stored_id_tokens() -> list[str | None]:
        with engine.connect() as connection:
            return list(
                connection.execute(text("SELECT id_token FROM sessions")).scalars()
            )

    def sign_in_at(origin: str) -> None:
        browser = TestClient(
            router,
            base_url=origin,
            follow_redirects=False,
            headers=A_BROWSERS_HEADERS,
        )
        started = browser.get(START_SIGN_IN_PATH).headers["location"]
        query = the_query_of_signing_in(
            issuer,
            started,
            subject="subject-1",
            groups=["/apps/presentator"],
            username="felix",
        )
        assert (
            browser.get(f"/auth/callback?{query}").status_code == HTTPStatus.SEE_OTHER
        )

    sign_in_at(settings.talk_origin)
    assert stored_id_tokens() == [None]

    sign_in_at(settings.public_origin)
    assert sorted(token is None for token in stored_id_tokens()) == [False, True]
