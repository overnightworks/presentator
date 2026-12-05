"""Fixtures the worker's host tests share."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.presentator.adapters.support.build_support import (
    A_TOOLCHAIN_THAT_BUILDS,
    with_the_toolchain,
)
from tests.presentator.host.support.app_requests import AT
from tests.presentator.host.support.sealed_snapshot import stage_sealed_root
from tests.support.git_remote import GitRemote
from tests.support.worker_support import CLIENTS


@pytest.fixture
def sealed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return stage_sealed_root(tmp_path, monkeypatch)


@pytest.fixture
def remote_with_a_deck_that_builds(
    environment: pytest.MonkeyPatch, tmp_path: Path, remote: GitRemote
) -> GitRemote:
    """The remote with the example deck committed, on a machine whose build succeeds."""
    with_the_toolchain(environment, tmp_path, A_TOOLCHAIN_THAT_BUILDS)
    remote.commit_example_deck(at=AT)
    return remote


@pytest.fixture(autouse=True)
def logging_undone_after_main(json_logging: None) -> None:
    """Every `main()` a host test runs configures the process's logging."""
    del json_logging


@pytest.fixture(autouse=True)
def clients_closed_with_the_test() -> Iterator[None]:
    yield
    CLIENTS.close()
