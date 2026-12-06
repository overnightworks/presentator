"""A talk sign-in the account store refuses ends at the lobby's refusal route."""

from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.web_auth import IssuerCalls
from webauth_testing import FakeIssuer

from presentator.api.auth import START_SIGN_IN_PATH
from presentator.contracts.models import Role, User
from presentator.host import main
from presentator.host.config import load_settings
from tests.support.lobby import A_BROWSERS_HEADERS
from tests.support.people import seed_user
from tests.support.sign_in_support import the_query_of_signing_in

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]

_HOLDER = User(id="id-of-felix", username="felix", role=Role.ADMIN)


@pytest.mark.usefixtures("environment", "served_database")
def test_a_taken_username_sends_the_talk_sign_in_to_the_refusal_route_with_no_session(
    engine: Engine,
) -> None:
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
    seed_user(engine, _HOLDER)
    browser = TestClient(
        router,
        base_url=settings.talk_origin,
        follow_redirects=False,
        headers=A_BROWSERS_HEADERS,
    )
    started = browser.get(START_SIGN_IN_PATH).headers["location"]
    query = the_query_of_signing_in(
        issuer,
        started,
        subject="subject-1",
        groups=["/apps/presentator"],
        username=_HOLDER.username,
    )

    answer = browser.get(f"/auth/callback?{query}")

    cookies = answer.headers.get_list("set-cookie")
    pending = [c for c in cookies if "oidc_pending" in c]
    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert (
        answer.headers["location"]
        == f"{settings.public_origin}/login/talk/login-failed"
    )
    assert not any(c.startswith(f"{DEFAULT_SESSION_COOKIE_NAME}=") for c in cookies)
    assert len(pending) == 1
    assert "max-age=0" in pending[0].lower()
    with engine.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM sessions")).scalar_one() == 0
        )
