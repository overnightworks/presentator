"""A logout of a session whose stored hint is gone shows the page without one."""

from http import HTTPStatus
from urllib.parse import urlsplit

import pytest
from sqlalchemy import Engine
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME

from presentator.api.auth import LOGIN_PATH, LOGOUT_PATH
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.logout_page import A_FORM, END_SESSION, posted_fields
from tests.support.sign_in_scene import Scene

pytestmark = pytest.mark.integration


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_postgres_scene(engine)


def _arrange_no_hint(scene: Scene, engine: Engine, arrangement: str) -> None:
    scene.sign_in()
    match arrangement:
        case "no-session-cookie":
            del scene.lobby.client.cookies[DEFAULT_SESSION_COOKIE_NAME]
        case "row-gone":
            _in_the_database(engine, "DELETE FROM sessions")
        case _:
            _in_the_database(engine, "UPDATE sessions SET id_token = NULL")


def _in_the_database(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(statement)


@pytest.mark.parametrize("arrangement", ["no-session-cookie", "row-gone", "no-token"])
def test_a_logout_with_no_stored_hint_posts_only_the_client_and_the_return_address(
    scene: Scene, engine: Engine, arrangement: str
) -> None:
    """With no stored hint the page has no `id_token_hint`."""
    _arrange_no_hint(scene, engine, arrangement)

    answer = scene.lobby.client.post(LOGOUT_PATH, headers=A_FORM)

    assert answer.status_code == HTTPStatus.OK
    assert posted_fields(answer.text) == {
        "client_id": END_SESSION.client_id,
        "post_logout_redirect_uri": END_SESSION.post_logout_redirect_uri,
    }
    assert urlsplit(END_SESSION.post_logout_redirect_uri).path == LOGIN_PATH
