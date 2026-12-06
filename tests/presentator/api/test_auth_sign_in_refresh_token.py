"""The refresh token a sign-in stores with its session, and where it never shows."""

import json
import logging
from http import HTTPStatus

import pytest
from sqlalchemy import Engine, text
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.oidc import TokenEndpointAnswer, TokenRequest, TokenRequestPost
from webauth.postgres import SessionStoreError

from presentator.api.auth import LOGOUT_PATH
from tests.support.leak_support import everything_shown
from tests.support.sign_in_scene import Scene, SceneWiring, a_scene
from tests.support.sign_in_support import cookie_names, hands_out_the_refresh_token

pytestmark = pytest.mark.imports_adapter

_MARKER = "rt-MARKER"
_LOGGERS = ("uvicorn.error", "webauth", "presentator")


@pytest.fixture
def issued_id_tokens() -> list[str]:
    """Every ID token the issuer's token endpoint hands out, as it is handed out."""
    return []


@pytest.fixture
def scene(engine: Engine, issued_id_tokens: list[str]) -> Scene:
    def recording(answer_the_request: TokenRequestPost) -> TokenRequestPost:
        def record(request: TokenRequest) -> TokenEndpointAnswer:
            answer = answer_the_request(request)
            id_token = json.loads(answer.body).get("id_token")
            if id_token is not None:
                issued_id_tokens.append(id_token)
            return answer

        return record

    return a_scene(engine, SceneWiring(token_requests=recording))


def test_the_sign_ins_refresh_token_is_stored_with_its_session(scene: Scene) -> None:
    """SI-6: the sign ins refresh token is stored with its session."""
    hands_out_the_refresh_token(scene.issuer, _MARKER)

    scene.sign_in()

    assert scene.stored_tokens() == [_MARKER]


def test_a_sign_in_without_a_refresh_token_succeeds_and_stores_none(
    scene: Scene,
) -> None:
    hands_out_the_refresh_token(scene.issuer, None)

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert scene.stored_tokens() == [None]


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("rt\x01control", id="control character"),
        pytest.param("rt-MARKERé", id="non-ascii letter"),
    ],
)
def test_a_refresh_token_outside_printable_ascii_fails_the_login_with_no_session(
    scene: Scene, token: str
) -> None:
    hands_out_the_refresh_token(scene.issuer, token)

    page = scene.sign_in()

    assert page.status_code == HTTPStatus.SEE_OTHER
    assert page.headers["location"] == "/login/login-failed"
    assert scene.count("sessions") == 0
    assert DEFAULT_SESSION_COOKIE_NAME not in " ".join(cookie_names(page))


def test_a_refresh_token_with_a_space_is_printable_ascii_and_is_stored(
    scene: Scene,
) -> None:
    hands_out_the_refresh_token(scene.issuer, "rt with space")

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert scene.stored_tokens() == ["rt with space"]


def test_a_sign_in_over_an_older_session_replaces_its_row_and_its_token(
    scene: Scene,
) -> None:
    browser = scene.browser()
    hands_out_the_refresh_token(scene.issuer, "rt-OLD")
    scene.sign_in(browser)
    (old_key,) = scene.stored_sessions()
    hands_out_the_refresh_token(scene.issuer, "rt-NEW")

    scene.sign_in(browser)

    sessions = scene.stored_sessions()
    assert old_key not in sessions
    assert list(sessions.values()) == ["rt-NEW"]


def test_logging_out_deletes_the_session_row_with_its_token(scene: Scene) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER)
    scene.sign_in()

    scene.lobby.client.post(LOGOUT_PATH)

    assert scene.stored_tokens() == []


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Every record of the loggers a sign-in can reach, at DEBUG."""
    caplog.set_level(logging.DEBUG)
    for name in _LOGGERS:
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


def test_a_sign_in_that_stores_the_token_leaks_it_to_neither_page_nor_log(
    scene: Scene, log: pytest.LogCaptureFixture
) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER)

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert scene.stored_tokens() == [_MARKER]
    assert _MARKER not in answer.text + str(answer.headers)
    assert _MARKER not in everything_shown(log.records)


def test_a_refused_refresh_token_leaks_to_neither_page_nor_log(
    scene: Scene, log: pytest.LogCaptureFixture
) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER + "é")

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == "/login/login-failed"
    assert _MARKER not in answer.text + str(answer.headers)
    assert _MARKER not in everything_shown(log.records)


def test_a_store_failure_holding_the_token_leaks_it_to_no_error_and_no_log(
    scene: Scene, log: pytest.LogCaptureFixture
) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER)
    with scene.engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    with pytest.raises(SessionStoreError) as failure:
        scene.sign_in()

    assert _MARKER not in everything_shown(errors=[failure.value])
    assert _MARKER not in everything_shown(log.records)


def test_a_store_failure_holding_the_token_answers_500_without_it(
    scene: Scene,
) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER)
    with scene.engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    answer = scene.sign_in(scene.browser(raise_server_exceptions=False))

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert _MARKER not in answer.text + str(answer.headers)


def _the_id_tokens_and_their_claims(tokens: list[str]) -> list[str]:
    assert tokens
    return [*tokens, *(token.split(".")[1] for token in tokens)]


def test_a_sign_in_that_stores_the_id_token_leaks_it_to_neither_page_nor_log(
    scene: Scene,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    answer = scene.sign_in()

    (stored,) = scene.stored_id_tokens()
    assert stored in issued_id_tokens
    for secret in _the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in answer.text + str(answer.headers)
        assert secret not in everything_shown(log.records)


def test_a_store_failure_holding_the_id_token_leaks_it_to_no_error_and_no_log(
    scene: Scene,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    with scene.engine.begin() as connection:
        connection.execute(text("DROP TABLE sessions"))

    with pytest.raises(SessionStoreError) as failure:
        scene.sign_in()
    answer = scene.sign_in(scene.browser(raise_server_exceptions=False))

    assert answer.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    for secret in _the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in everything_shown(errors=[failure.value])
        assert secret not in answer.text + str(answer.headers)
        assert secret not in everything_shown(log.records)


def test_a_refused_sign_in_leaks_the_id_token_to_neither_page_nor_log(
    scene: Scene,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    hands_out_the_refresh_token(scene.issuer, _MARKER + "é")

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    for secret in _the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in answer.text + str(answer.headers)
        assert secret not in everything_shown(log.records)


def test_a_logout_leaks_the_id_token_to_no_log(
    scene: Scene,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    """Logout; its page posts the hint to the issuer by design."""
    scene.sign_in()

    logged_out = scene.lobby.client.post(LOGOUT_PATH)

    assert logged_out.status_code == HTTPStatus.OK
    assert scene.count("sessions") == 0
    for secret in _the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in everything_shown(log.records)


def test_a_refused_logout_leaks_the_id_token_to_neither_page_nor_log(
    scene: Scene,
    log: pytest.LogCaptureFixture,
    issued_id_tokens: list[str],
) -> None:
    scene.sign_in()

    refused = scene.lobby.client.post(
        LOGOUT_PATH,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://another.example",
            "sec-fetch-site": "cross-site",
        },
    )

    assert refused.status_code == HTTPStatus.FORBIDDEN
    assert scene.count("sessions") == 1
    for secret in _the_id_tokens_and_their_claims(issued_id_tokens):
        assert secret not in refused.text + str(refused.headers)
        assert secret not in everything_shown(log.records)
