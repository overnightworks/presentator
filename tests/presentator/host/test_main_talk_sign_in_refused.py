"""A talk sign-in the account store refuses ends at the lobby's refusal route."""

from http import HTTPStatus

import pytest
from sqlalchemy import Engine, text
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME

from presentator.contracts.models import Role, User
from presentator.host.config import load_settings
from tests.presentator.host.support.talk_sign_in import (
    an_instance_with_a_fake_issuer,
    signed_in_at,
)
from tests.support.people import seed_user

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]

_HOLDER = User(id="id-of-felix", username="felix", role=Role.ADMIN)


@pytest.mark.usefixtures("environment", "served_database")
def test_a_taken_username_sends_the_talk_sign_in_to_the_refusal_route_with_no_session(
    engine: Engine,
) -> None:
    settings = load_settings()
    router, issuer = an_instance_with_a_fake_issuer(settings)
    seed_user(engine, _HOLDER)

    answer = signed_in_at(router, issuer, settings.talk_origin, _HOLDER.username)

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
