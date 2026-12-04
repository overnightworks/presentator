"""A toolchain stand-in on PATH and the build adapter over it, for the build tests."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from presentator.adapters.build_cache import BuildCache
from presentator.adapters.builds import DeckToolchain, HostToolchain, SlidevBuilds
from presentator.adapters.decks import SourceMirrors
from presentator.contracts.decks import (
    Artefacts,
    BuildFailure,
    Source,
    ToolchainIdentity,
    ToolchainUnavailable,
)
from tests.presentator.adapters.support.credentials_support import OpenCredentials
from tests.presentator.application.support.build_runner_fake import THE_TOOLCHAIN
from tests.support.git_remote import with_the_program
from tests.support.log_lines import LoggedText, LogLine
from tests.support.mirror_support import PinsInMemory
from tests.support.run_objects import A_CACHE_BOUND, DirectoryRunObjects

A_GENEROUS_BOUND = timedelta(seconds=30)

# Bigger than the few bytes a stand-in writes, so only the test about the bound
# ever meets it.
A_TALK_THIS_BIG_IS_FINE = 64

TOOLCHAIN_PROGRAM = "pnpm"


FINDS_ITS_OUTPUT = """#!/bin/sh
set -eu
out=""
while [ $# -gt 0 ]; do
    case "$1" in
        --out|--output) out="$2"; shift 2;;
        *) shift;;
    esac
done
"""


A_TOOLCHAIN_THAT_BUILDS = (
    FINDS_ITS_OUTPUT
    + """case "$out" in
    *.pdf) printf '%%PDF-1.7' > "$out";;
    *) mkdir -p "$out"; printf 'a talk' > "$out/index.html";;
esac
"""
)


def on_this_machine(
    tmp_path: Path,
    *,
    bound: timedelta = A_GENEROUS_BOUND,
) -> HostToolchain:
    """The toolchain a development run builds with: a project on this machine."""
    project = tmp_path / "slidev"
    project.mkdir(exist_ok=True)
    return HostToolchain(project=project, bound=bound)


def builds_under(
    tmp_path: Path,
    *,
    toolchain: DeckToolchain,
    identity: ToolchainIdentity = THE_TOOLCHAIN,
    output_megabytes: int = A_TALK_THIS_BIG_IS_FINE,
) -> SlidevBuilds:
    return SlidevBuilds(
        cache=BuildCache(
            root=tmp_path / "builds",
            store=DirectoryRunObjects(tmp_path / "store"),
            bound_bytes=A_CACHE_BOUND,
        ),
        identity=identity,
        toolchain=toolchain,
        mirrors=SourceMirrors(
            directory=tmp_path / "mirrors",
            credentials=OpenCredentials(),
            pull_timeout=A_GENEROUS_BOUND,
            host_keys=PinsInMemory(),
        ),
        output_megabytes=output_megabytes,
    )


def builds_ready_for(
    tmp_path: Path,
    source: Source,
    *,
    toolchain: DeckToolchain | None = None,
    output_megabytes: int = A_TALK_THIS_BIG_IS_FINE,
    accounted_every: timedelta | None = None,
) -> SlidevBuilds:
    """The adapter with the source already mirrored, as a take-in leaves it.

    `accounted_every` shortens the interval of the default toolchain on this
    machine, so it cannot come with a `toolchain` of the caller's own.
    """
    assert toolchain is None or accounted_every is None
    on_machine = on_this_machine(tmp_path)
    if accounted_every is not None:
        on_machine = replace(on_machine, accounted_every=accounted_every)
    builds = builds_under(
        tmp_path,
        toolchain=toolchain if toolchain is not None else on_machine,
        output_megabytes=output_megabytes,
    )
    mirror = builds.mirrors.of(source)
    assert mirror is not None
    assert mirror.connect().revision is not None
    return builds


def what_it_built(
    built: Artefacts | BuildFailure | ToolchainUnavailable,
) -> Artefacts:
    """What the build left, for a test that has already said it expects a talk."""
    assert isinstance(built, Artefacts)
    return built


def with_the_toolchain(
    machine: pytest.MonkeyPatch,
    tmp_path: Path,
    script: str,
) -> None:
    """Put a `pnpm` this test wrote on PATH, for a build on this machine."""
    with_the_program(machine, tmp_path, TOOLCHAIN_PROGRAM, script)


def lines_of(logged: LoggedText, event: str) -> list[LogLine]:
    """The lines of one event a build has written so far."""
    return [one for one in logged.lines if one["event"] == event]


def the_error_line(logged: LoggedText) -> LogLine:
    """The one line at error level a build's fault left, wherever it stopped."""
    (line,) = [one for one in logged.lines if one["level"] == "error"]
    return line
