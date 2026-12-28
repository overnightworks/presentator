"""Which program a captured run and a start in an own session run, and its bound."""

import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path

import pytest

from presentator_gitmirror.processes import run_captured, start_in_own_session

pytestmark = pytest.mark.integration

type Said = Callable[[Sequence[str], Mapping[str, str]], bytes]


def a_program(directory: Path, name: str, script: str) -> Path:
    directory.mkdir()
    program = directory / name
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    return program


def said_by_a_captured_run(argv: Sequence[str], env: Mapping[str, str]) -> bytes:
    return run_captured(argv, env=env).stderr


def said_by_a_start_in_its_own_session(
    argv: Sequence[str], env: Mapping[str, str]
) -> bytes:
    reading, writing = os.pipe()
    with os.fdopen(reading, "rb") as printed:
        try:
            process = start_in_own_session(argv, env=env, cwd=Path("/"), stderr=writing)
        finally:
            os.close(writing)
        with process:
            return printed.read()


with_either_start = pytest.mark.parametrize(
    "said",
    [said_by_a_captured_run, said_by_a_start_in_its_own_session],
    ids=["captured", "own-session"],
)


@with_either_start
def test_the_childs_path_decides_which_program_runs(
    said: Said, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parents = a_program(tmp_path / "parents", "greet", "echo parents >&2")
    childs = a_program(tmp_path / "childs", "greet", "echo childs >&2")
    monkeypatch.setenv("PATH", str(parents.parent))

    assert said(("greet",), {"PATH": str(childs.parent)}) == b"childs\n"


@with_either_start
def test_an_absolute_path_is_taken_as_it_is(said: Said, tmp_path: Path) -> None:
    program = a_program(tmp_path / "bin", "greet", "echo absolute >&2")

    assert said((str(program),), {"PATH": ""}) == b"absolute\n"


@with_either_start
def test_an_absolute_path_that_cannot_run_is_not_reported_as_missing(
    said: Said, tmp_path: Path
) -> None:
    program = a_program(tmp_path / "bin", "greet", "echo absolute >&2")
    program.chmod(0o644)

    with pytest.raises(PermissionError):
        said((str(program),), {"PATH": ""})


@with_either_start
def test_a_name_the_childs_path_does_not_hold_starts_nothing(
    said: Said, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started = tmp_path / "started"
    parents = a_program(tmp_path / "parents", "greet", f": > '{started}'")
    monkeypatch.setenv("PATH", str(parents.parent))

    with pytest.raises(FileNotFoundError, match="greet"):
        said(("greet",), {"PATH": str(tmp_path / "empty")})

    assert not started.exists()


@with_either_start
def test_a_variable_the_caller_did_not_state_does_not_reach_the_child(
    said: Said, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PARENT_ONLY", "inherited")

    assert said(("/bin/sh", "-c", 'echo "${PARENT_ONLY-unset}" >&2'), {}) == b"unset\n"


def test_a_captured_run_past_its_bound_is_ended() -> None:
    sleeps = (sys.executable, "-c", "import time; time.sleep(60)")
    bound = timedelta(milliseconds=200).total_seconds()

    with pytest.raises(subprocess.TimeoutExpired):
        run_captured(sleeps, env={}, timeout=bound)
