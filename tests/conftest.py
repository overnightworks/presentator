"""The fixtures every layer shares."""

import logging
import os
import socket
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
import uvicorn
from logline.testing import LogStream, captured, configured
from sqlalchemy import Engine

from presentator.api.health import Stopping
from presentator.host import main
from presentator.host.lifecycle import StopLine
from tests.support.git_remote import (
    GitRemote,
    a_remote,
    reading_fixture_remotes,
)
from tests.support.instance_settings import (
    A_GATEWAY_KEY_FILE,
    A_GATEWAY_ORIGIN,
    A_SPEECH_SERVICE,
    configure_oidc,
    configure_secret_key,
)
from tests.support.lobby import A_BROWSERS_ADDRESS, INSTANCE_KEY, LOBBY_BUILD
from tests.support.object_store import (
    ObjectStore,
    emptied_store,
    no_object_store_environment,
    the_bucket_alone,
)
from tests.support.postgres import (
    NO_DATABASE_HERE,
    created_database,
    engine_on,
    migrated_template,
    point_at,
)
from tests.support.redis import NOTHING_LISTENS_HERE, emptied_database_url
from tests.support.token_leak_support import logging_everything
from tests.support.two_processes import held_ports
from tests.support.worker_support import (
    KEY,
    WAIT_SECONDS,
    listening_socket,
)


@pytest.fixture
def json_logging() -> Iterator[None]:
    """Undo the logging a test's in-process `main()` configures, as it was before.

    `main()` also caps alembic's logger, which logline's undo does not know.
    """
    alembic = logging.getLogger("alembic")
    level = alembic.level
    with configured("test"):
        yield
    alembic.setLevel(level)


@pytest.fixture
def captured_log() -> Iterator[LogStream]:
    """The lines logline writes while a test runs, read as they come."""
    with captured("test") as stream:
        yield stream


class _ServerThatOnlyReturns:
    def __init__(
        self,
        config: uvicorn.Config,
        stopping: Stopping,
        stop_line: StopLine,
        talks_closed: Callable[[], Awaitable[None]],
    ) -> None:
        del config, stopping, stop_line, talks_closed

    async def serve(self) -> None:
        return None


@pytest.fixture
def main_without_serving(
    environment: pytest.MonkeyPatch, served_database: str
) -> Callable[[], None]:
    """`main()` over a database of its own, with a server that returns at once."""
    del served_database
    environment.setattr(main, "StoppingServer", _ServerThatOnlyReturns)
    return partial(main.main, [])


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitRemote:
    """An empty bare repository with a working tree that pushes into it."""
    reading_fixture_remotes(monkeypatch)
    return a_remote(tmp_path, "remote")


@pytest.fixture
def another_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitRemote:
    """A second one, for what two sources of one instance do to one another."""
    reading_fixture_remotes(monkeypatch)
    return a_remote(tmp_path, "another-remote")


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    """A listening socket for the worker's phases, closed at teardown."""
    with listening_socket() as listening:
        listening.settimeout(WAIT_SECONDS)
        yield listening


@pytest.fixture
def connection() -> Iterator[socket.socket]:
    """The controller's end of an accepted connection, with its client kept open."""
    controller_end, client = socket.socketpair()
    controller_end.settimeout(WAIT_SECONDS)
    client.settimeout(WAIT_SECONDS)
    with closing(controller_end), closing(client):
        yield controller_end


@pytest.fixture
def volume(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    before = os.umask(0)
    os.umask(before)
    directory = tmp_path_factory.mktemp("v")
    directory.chmod(0o700)
    (directory / "key").write_bytes(KEY)
    with held_ports(1) as (port,):
        (directory / "port").write_text(str(port))
        yield directory
    os.umask(before)


@pytest.fixture
def wire() -> Iterator[tuple[socket.socket, socket.socket]]:
    """A connected socket pair whose every wait is bounded."""
    reading_end, writing_end = socket.socketpair()
    reading_end.settimeout(WAIT_SECONDS)
    writing_end.settimeout(WAIT_SECONDS)
    with closing(reading_end), closing(writing_end):
        yield reading_end, writing_end


@pytest.fixture
def deck(tmp_path: Path) -> Iterator[int]:
    """An open descriptor on an empty scratch deck, closed at the end."""
    (tmp_path / "deck").mkdir()
    descriptor = os.open(tmp_path / "deck", os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@pytest.fixture
def bare_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> pytest.MonkeyPatch:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PRESENTATOR_SECRET_KEY_FILE", raising=False)
    # Nothing listens at this database; the tests that serve name their own.
    point_at(monkeypatch, NO_DATABASE_HERE, tmp_path)
    monkeypatch.setenv("PRESENTATOR_LOBBY_BUILD", str(LOBBY_BUILD))
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    (toolchain / "package.json").write_text("{}")
    monkeypatch.setenv("PRESENTATOR_TOOLCHAIN", str(toolchain))
    monkeypatch.setenv("PRESENTATOR_PUBLIC_ORIGIN", A_BROWSERS_ADDRESS)
    monkeypatch.setenv("PRESENTATOR_REDIS_URL", NOTHING_LISTENS_HERE)
    # The tests that reach the object store name its bucket and its Garage.
    monkeypatch.setenv("PRESENTATOR_S3_BUCKET", "no-bucket-here")
    for name, value in no_object_store_environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    configure_oidc(monkeypatch, tmp_path)
    monkeypatch.setenv("PRESENTATOR_AGENT__GATEWAY__ORIGIN", A_GATEWAY_ORIGIN)
    monkeypatch.setenv("PRESENTATOR_AGENT__GATEWAY__KEY_FILE", str(A_GATEWAY_KEY_FILE))
    monkeypatch.setenv("PRESENTATOR_SPEECH_SERVICE", A_SPEECH_SERVICE)
    # These tests are about the lobby this root composes, not about where a
    # deck's code runs; the development run is what asks nothing of the build
    # worker, whose default the tests about the sandbox say so themselves.
    monkeypatch.setenv("PRESENTATOR_BUILD_RUNNER", "host")
    return monkeypatch


@pytest.fixture
def environment(
    bare_environment: pytest.MonkeyPatch, tmp_path: Path
) -> pytest.MonkeyPatch:
    configure_secret_key(bare_environment, tmp_path, INSTANCE_KEY)
    return bare_environment


@pytest.fixture
def object_store(bare_environment: pytest.MonkeyPatch) -> Iterator[ObjectStore]:
    """The test run's Garage for every instance this test starts, its bucket emptied."""
    with the_bucket_alone():
        yield emptied_store(bare_environment)


@pytest.fixture(scope="session")
def postgres_template() -> Iterator[str]:
    """The name of a migrated database, created by the first test that asks."""
    with migrated_template() as name:
        yield name


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    return logging_everything(caplog)


@pytest.fixture
def database_url(postgres_template: str) -> Iterator[str]:
    """A migrated database of this test's own."""
    with created_database(postgres_template) as url:
        yield url


@pytest.fixture
def engine(database_url: str) -> Iterator[Engine]:
    """An engine on this test's own database, disposed at teardown."""
    each = engine_on(database_url)
    try:
        yield each
    finally:
        each.dispose()


@pytest.fixture
def served_database(
    bare_environment: pytest.MonkeyPatch, database_url: str, tmp_path: Path
) -> Iterator[str]:
    """An instance that serves from a migrated database of this test's own.

    Every instance the composition root builds in the test is closed before the
    database is dropped; one left to the garbage collector warns in a later test.
    """
    point_at(bare_environment, database_url, tmp_path)
    built: list[main.Instance] = []
    bare_environment.setattr(
        main, "build_instance", _keeping(main.build_instance, built)
    )
    yield database_url
    for instance in reversed(built):
        instance.close()


def _keeping[**Arguments](
    build: Callable[Arguments, main.Instance], built: list[main.Instance]
) -> Callable[Arguments, main.Instance]:
    def keeping(*args: Arguments.args, **kwargs: Arguments.kwargs) -> main.Instance:
        instance = build(*args, **kwargs)
        built.append(instance)
        return instance

    return keeping


@pytest.fixture
def unmigrated_database_url() -> Iterator[str]:
    """An empty database of this test's own."""
    with created_database() as url:
        yield url


@pytest.fixture
def redis_url() -> str:
    """The URL of a Redis database of this worker's own, emptied for this test."""
    return emptied_database_url()


@pytest.fixture
def redis_environment(
    bare_environment: pytest.MonkeyPatch, redis_url: str
) -> pytest.MonkeyPatch:
    """An instance that spends its request budgets in a Redis of this test's own."""
    bare_environment.setenv("PRESENTATOR_REDIS_URL", redis_url)
    return bare_environment
