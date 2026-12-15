"""With the database URL set the instance serves from Postgres and creates no table."""

from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from logline.testing import LogStream, configured
from sqlalchemy import inspect, text

from presentator.adapters.postgres.migrate import DatabaseRefusedError
from presentator.host import main
from presentator.host.config import load_settings
from tests.support.lobby import A_BROWSERS_ADDRESS, A_BROWSERS_HEADERS, A_TALK_ADDRESS
from tests.support.postgres import NO_DATABASE_HERE, engine_on, point_at
from tests.support.redis import relay_in_front_of

pytestmark = pytest.mark.integration


def test_an_empty_database_is_refused_at_start_and_left_without_a_table(
    environment: pytest.MonkeyPatch, unmigrated_database_url: str, tmp_path: Path
) -> None:
    point_at(environment, unmigrated_database_url, tmp_path)

    with pytest.raises(DatabaseRefusedError) as refused:
        main.build_instance(load_settings())

    assert refused.value.reason == "no_revision"
    engine = engine_on(unmigrated_database_url)
    try:
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_a_database_that_does_not_answer_ends_the_starts_connection_step_failed(
    environment: pytest.MonkeyPatch,
    redis_url: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    point_at(environment, NO_DATABASE_HERE, tmp_path)
    environment.setenv("PRESENTATOR_REDIS_URL", redis_url)

    with configured("test"), pytest.raises(SystemExit):
        main.main([])
    logged = LogStream(capsys.readouterr().out)

    (connection,) = [
        one
        for one in logged.all()
        if one["event"] == "store_connection.ended" and one["kind"] == "postgres"
    ]
    assert (connection["outcome"], connection["reason"]) == ("failed", "not_answering")


@pytest.mark.parametrize("address", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_health_is_ok_while_the_database_may_be_served_and_unavailable_when_not(
    environment: pytest.MonkeyPatch,
    database_url: str,
    redis_url: str,
    tmp_path: Path,
    address: str,
) -> None:
    point_at(environment, database_url, tmp_path)
    environment.setenv("PRESENTATOR_REDIS_URL", redis_url)
    settings = load_settings()
    instance = main.build_instance(settings)
    browser = TestClient(
        main.served_by_host(instance, settings),
        base_url=address,
        headers=A_BROWSERS_HEADERS,
    )
    engine = engine_on(database_url)
    try:
        before = browser.get("/health").status_code
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM alembic_version"))
        after = browser.get("/health")
    finally:
        engine.dispose()
        instance.close()

    assert before == HTTPStatus.OK
    assert after.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert after.json() == {"status": "unavailable"}


@pytest.mark.parametrize("address", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_health_is_unavailable_while_redis_cannot_be_reached(
    environment: pytest.MonkeyPatch,
    database_url: str,
    redis_url: str,
    tmp_path: Path,
    address: str,
) -> None:
    point_at(environment, database_url, tmp_path)
    with relay_in_front_of(redis_url) as redis:
        environment.setenv("PRESENTATOR_REDIS_URL", redis.url)
        settings = load_settings()
        instance = main.build_instance(settings)
        browser = TestClient(
            main.served_by_host(instance, settings),
            base_url=address,
            headers=A_BROWSERS_HEADERS,
        )
        try:
            before = browser.get("/health").status_code
            redis.sever()
            after = browser.get("/health")
        finally:
            instance.close()

    assert before == HTTPStatus.OK
    assert after.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert after.json() == {"status": "unavailable"}
