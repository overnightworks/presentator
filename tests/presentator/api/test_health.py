"""Both hosts answer `GET /health` to anyone, touching no session."""

from http import HTTPStatus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from presentator.api.auth import START_SIGN_IN_PATH
from presentator.api.health import Stopping, add_health_route, always_ready
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    A_TALK_ADDRESS,
    a_crowd,
)
from tests.support.lobby_app import a_browser_at, a_lobby_app
from tests.support.talk_support import two_hosts

pytestmark = pytest.mark.imports_adapter

_HOSTS = [A_BROWSERS_ADDRESS, A_TALK_ADDRESS]


@pytest.mark.parametrize("address", _HOSTS)
def test_a_signed_out_reader_gets_the_fixed_ok_body_at_each_host(
    engine: Engine, address: str
) -> None:
    """A signed-out reader gets 200 and the fixed body at each host."""
    answer = two_hosts(engine).browser(address).get("/health")

    assert answer.status_code == HTTPStatus.OK
    assert answer.headers["content-type"] == "application/json"
    assert answer.json() == {"status": "ok"}


@pytest.mark.parametrize("address", _HOSTS)
def test_the_answer_sets_no_cookie(engine: Engine, address: str) -> None:
    """The answer sets no cookie."""
    answer = two_hosts(engine).browser(address).get("/health")

    assert "set-cookie" not in answer.headers


@pytest.mark.parametrize("address", _HOSTS)
@pytest.mark.parametrize("method", ["HEAD", "POST"])
def test_only_a_get_is_answered(engine: Engine, address: str, method: str) -> None:
    """Only GET is answered."""
    client = two_hosts(engine).browser(address)

    answer = client.request(
        method, "/health", headers={"sec-fetch-site": "same-origin"}
    )

    assert answer.status_code == HTTPStatus.METHOD_NOT_ALLOWED


@pytest.mark.parametrize("address", _HOSTS)
def test_an_address_below_health_is_still_gated(engine: Engine, address: str) -> None:
    """No web route other than `/health` is public."""
    answer = two_hosts(engine).browser(address).get("/health/more")

    assert answer.status_code == HTTPStatus.FOUND
    assert answer.headers["location"].startswith(f"{START_SIGN_IN_PATH}?next=")


def test_an_unknown_host_gets_not_found(engine: Engine) -> None:
    """An unknown host gets 404."""
    answer = two_hosts(engine).browser("https://other.example").get("/health")

    assert answer.status_code == HTTPStatus.NOT_FOUND


def test_the_lobby_reads_no_session_store_to_answer() -> None:
    """The route reads no session store."""
    people = a_crowd()
    app, _clock = a_lobby_app(people=people)
    lobby = a_browser_at(
        app, people=people, base_url=A_BROWSERS_ADDRESS, headers=A_BROWSERS_HEADERS
    )
    lobby.sign_in()

    answer = lobby.client.get("/health")

    assert answer.status_code == HTTPStatus.OK
    assert (people.sessions.loads, people.sessions.touches) == (0, 0)


def test_an_instance_that_is_not_ready_answers_unavailable_with_a_fixed_body() -> None:
    """The refusal says nothing of why."""
    app = FastAPI()
    add_health_route(app, readiness=lambda: False)

    answer = TestClient(app).get("/health")

    assert answer.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert answer.json() == {"status": "unavailable"}


def test_readiness_is_asked_on_every_request() -> None:
    """An instance that becomes ready is answered 200 without a restart."""
    states = iter([False, True])
    app = FastAPI()
    add_health_route(app, readiness=lambda: next(states))
    client = TestClient(app)

    statuses = [client.get("/health").status_code for _ in range(2)]

    assert statuses == [HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.OK]


def test_an_instance_that_has_begun_to_stop_answers_unavailable_though_ready() -> None:
    """A stop turns the answer from 200 to 503 and never back."""
    stopping = Stopping()
    app = FastAPI()
    add_health_route(app, readiness=stopping.unready(always_ready))
    client = TestClient(app)

    before = client.get("/health").status_code
    stopping.begin()
    after = [client.get("/health").status_code for _ in range(2)]

    assert [before, *after] == [HTTPStatus.OK, *[HTTPStatus.SERVICE_UNAVAILABLE] * 2]
