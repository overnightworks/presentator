"""The connection check a source's address gets before any deck is read."""

from pathlib import Path

import pytest

from presentator.adapters.decks import MirroredConnectionChecker
from presentator.contracts.decks import SourceRunFailure
from tests.support.deck_source_support import (
    A_GENEROUS_BOUND,
    PUSHED_AT,
    mirrors_under,
)
from tests.support.git_remote import MAIN_BRANCH, GitRemote

pytestmark = pytest.mark.integration


def a_checker(
    directory: Path = Path("/nowhere-a-test-names-mirrors"),
) -> MirroredConnectionChecker:
    return MirroredConnectionChecker(
        check_timeout=A_GENEROUS_BOUND,
        known_hosts=mirrors_under(directory).known_hosts,
    )


def test_an_unreachable_check_names_its_own_failure_without_a_commit() -> None:
    checked = a_checker().check(
        url="https://host.example.invalid/repo.git",
        ref=MAIN_BRANCH,
        secret="",
    )

    assert checked.failure is SourceRunFailure.UNREACHABLE
    assert checked.commit is None


def test_an_ssh_key_on_an_scp_address_with_a_scheme_in_its_path_is_not_refused(
    tmp_path: Path,
) -> None:
    deploy_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest"

    checked = a_checker(tmp_path).check(
        url="git@host.example.invalid:team/a://b.git",
        ref=MAIN_BRANCH,
        secret=deploy_key,
    )

    assert checked.failure is not SourceRunFailure.REFUSED


def test_a_reachable_check_answers_the_full_commit(remote: GitRemote) -> None:
    remote.commit_example_deck(at=PUSHED_AT)

    checked = a_checker().check(url=remote.url, ref=MAIN_BRANCH, secret="")

    assert checked.failure is None
    assert checked.commit == remote.head


def test_a_check_of_an_access_kind_it_does_not_probe_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown address is refused outright, never handed to git at all.

    Nothing this checker probes should ever run `git` against one; a PATH
    with no git on it proves that: a
    call that reached `subprocess.run` would raise `GitUnavailableError`
    instead of answering refused.
    """
    monkeypatch.setenv("PATH", "")

    checked = a_checker().check(
        url="git://host.example.invalid/repo.git",
        ref=MAIN_BRANCH,
        secret="",
    )

    assert checked.failure is SourceRunFailure.REFUSED
    assert checked.commit is None
