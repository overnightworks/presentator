"""A fake build runner and toolchain theme set, so the decks run without a toolchain."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Final

from presentator.contracts.decks import (
    Artefacts,
    Build,
    BuildFailure,
    BuildFailureReason,
    BuildRun,
    Deck,
    RunLeft,
    Source,
    ToolchainIdentity,
    ToolchainUnavailable,
)

if TYPE_CHECKING:
    from collections.abc import Callable


# Where a fake build writes, standing in for the root an instance keeps builds
# under; no test touches these paths, because the runner is the boundary the
# filesystem lives behind.
BUILDS_ROOT: Final = Path("/var/lib/presentator/builds")

# The toolchain a fake build runner builds under until a test moves it.
THE_TOOLCHAIN: Final = ToolchainIdentity("0" * 64)


@dataclass
class FakeBuildRunner:
    """A build that answers with paths instead of running a toolchain.

    It can fail the way a broken deck does, with or without words, the way the
    real one refuses a deck that wrote its own output path, and the way it
    fails a build the store did not take.
    """

    root: Path = BUILDS_ROOT
    fails: bool = False
    says: str | None = None
    # The way a build worker that does not answer ends a build before any step.
    unavailable: bool = False
    writes_outside_the_root: bool = False
    built: list[str] = field(default_factory=list[str])
    from_source: dict[str, str] = field(default_factory=dict[str, str])
    while_building: Callable[[Deck], None] | None = None
    removed: list[BuildRun] = field(default_factory=list[BuildRun])
    # A run this fake refuses to let go of, the way a real one a
    # deck's own code closed behind it would.
    stuck: frozenset[BuildRun] = frozenset()
    # The runs on disk: one per build, plus whatever a test lays down.
    on_disk: set[BuildRun] = field(default_factory=set[BuildRun])
    # Whether listing the root breaks off, the way an unreadable one does.
    listing_fails: bool = False
    # The toolchain this runner builds under now; a test moves it the way a
    # release that changes the toolchain does.
    identity: ToolchainIdentity = THE_TOOLCHAIN
    # Whether the store takes what a build left, the way one that is down does not.
    store_answers: bool = True
    # A run's talk and PDF where a test laid them down outside the root.
    served: dict[BuildRun, Artefacts] = field(default_factory=dict[BuildRun, Artefacts])

    def toolchain_identity(self) -> ToolchainIdentity:
        return self.identity

    def build(
        self, deck: Deck, *, source: Source
    ) -> Artefacts | BuildFailure | ToolchainUnavailable:
        self.built.append(deck.slug)
        self.from_source[deck.slug] = source.id
        if self.while_building is not None:
            self.while_building(deck)
        if self.unavailable:
            return ToolchainUnavailable()
        if self.fails:
            return BuildFailure.said(self.says)
        # Holding and keeping are the real adapter's concern; here they only fail.
        if self.writes_outside_the_root:
            return BuildFailure.without_words()
        if not self.store_answers:
            return BuildFailure(reason=BuildFailureReason.STORE)
        run = BuildRun(f"run-{len(self.built)}")
        self.on_disk.add(run)
        return _artefacts_of(run, under=self.root)

    def kept(self, build: Build) -> Artefacts | None:
        # Fetching is the real adapter's concern; a run here is where it was laid.
        return self.served.get(build.run) or _artefacts_of(build.run, under=self.root)

    def read(self, written: Path) -> BinaryIO | None:
        # Links are the real adapter's concern and are proven against it.
        return written.open("rb") if written.is_file() else None

    def runs(self) -> frozenset[BuildRun] | None:
        return None if self.listing_fails else frozenset(self.on_disk)

    def drop_copies_except(self, runs: frozenset[BuildRun]) -> None:
        # One set stands for the store and the disk; only a sweep empties it.
        del runs

    def remove(self, run: BuildRun) -> RunLeft | None:
        self.removed.append(run)
        stuck = run in self.stuck
        if not stuck:
            self.on_disk.discard(run)
        if not stuck and self.store_answers:
            return None
        return RunLeft(
            directory=self.directory_of(run) if stuck else None,
            in_store=not self.store_answers,
        )

    def directory_of(self, run: BuildRun) -> PurePosixPath:
        """Where this fake says a run stands, relative to the volume."""
        return PurePosixPath(self.root.name, run.name)


def _artefacts_of(run: BuildRun, *, under: Path) -> Artefacts:
    """Where a fake build of that run writes its talk and PDF under that root."""
    written = under / run.name / "out"
    return Artefacts(directory=written / "talk", pdf=written / "deck.pdf")


# What most tests need from the toolchain set, without naming a real one.
DEFAULT_THEME_SET: Final = ("default",)


@dataclass
class FakeToolchainThemes:
    """A toolchain theme set a test names, standing in for `package.json`."""

    names_to_return: tuple[str, ...] | None = DEFAULT_THEME_SET

    def names(self) -> tuple[str, ...] | None:
        return self.names_to_return
