"""The tokens of a sign-in in the sessions table, and what a failing table leaks."""

from http import HTTPStatus

import pytest
from sqlalchemy import Engine, text
from webauth.postgres import SessionStoreError

from tests.presentator.adapters.support.postgres_scene import (
    PostgresRows,
    a_postgres_scene,
)
from tests.support.leak_support import everything_shown
from tests.support.sign_in_scene import Scene, SceneWiring
from tests.support.sign_in_support import hands_out_the_refresh_token
from tests.support.token_leak_support import (
    A_MARKER,
    logging_everything,
    recording_the_id_tokens,
    the_id_tokens_and_their_claims,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def issued_id_tokens() -> list[str]:
    """Every ID token the issuer's token endpoint hands out, as it is handed out."""
    return []


@pytest.fixture
def scene(engine: Engine, issued_id_tokens: list[str]) -> Scene:
    return a_postgres_scene(
        engine, SceneWiring(token_requests=recording_the_id_tokens(issued_id_tokens))
    )


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    return logging_everything(caplog)


def test_a_sign_in_over_an_older_session_replaces_its_row_and_its_token(
    scene: Scene,
    engine: Engine,
) -> None:
    browser = scene.browser()
    hands_out_the_refresh_token(scene.issuer, "rt-OLD")
    scene.sign_in(browser)
    (old_key,) = PostgresRows(engine).stored_sessions()
    hands_out_the_refresh_token(scene.issuer, "rt-NEW")

    scene.sign_in(browser)

    sessions = PostgresRows(engine).stored_sessions()
    assert old_key not in sessions
    assert list(sessions.values()) == ["rt-NEW"]


def test_a_store_failure_holding_the_token_leaks_it_to_no_error_and_no_log(
    scene: Scene, engine: Engine, log: pytest.LogCaptureFixture
) -> None:
    hands_out_the_refresh_token(scene.issuer, A_MARKER)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    with pytest.raises(SessionStoreError) as failure:
        scene.sign_in()

    assert A_MARKER not in everything_shown(errors=[failure.value])
    assert A_MARKER not in everything_shown(log.records)


def test_a_store_failure_holding_the_token_answers_500_without_it(
    scene: Scene,
    engine: Engine,
) -> None:
    hands_out_the_refresh_token(scene.issuer, A_MARKER)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    answer = scene.sign_in(scene.browser(raise_server_exceptions=False))

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert A_MARKER not in answer.text + str(answer.headers)


def test_a_store_failure_holding_the_id_token_leaks_it_to_no_error_and_no_log(
    scene: Scene,
    engine: Engine,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    with pytest.raises(SessionStoreError) as failure:
        scene.sign_in()
    answer = scene.sign_in(scene.browser(raise_server_exceptions=False))

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    for secret in the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in everything_shown(errors=[failure.value])
        assert secret not in answer.text + str(answer.headers)
        assert secret not in everything_shown(log.records)
