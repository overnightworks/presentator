"""Taking sources in, building their decks, and removing a source with them.

Which source is taken in and built next, who may run that at all, and what a
removal deletes in what order are decided here; git, SQL, and the build
toolchain stay outside.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from threading import RLock

from presentator.application import build_retention, deck_builds
from presentator.application.deck_builds import DeckBuilds, TakenIn
from presentator.application.deck_take_in import take_in
from presentator.application.source_removal import (
    SourceRemovalRefused,
    SourceRemovalStale,
    refusal_of,
)
from presentator.application.source_state import shown_run, source_named
from presentator.contracts.decks import (
    DRAFT_MAX_AGE,
    Deck,
    Source,
    SourceFetch,
    SourcePoll,
    SourceRemoval,
    SourceRun,
    SourceRunOutcome,
)
from presentator.ports.clock import Clock
from presentator.ports.decks import (
    BuildRunner,
    DeckFolders,
    DeckStore,
    DeployKeyDrafts,
    RefreshOwnership,
    RefreshOwnershipLostError,
    SourceRuns,
    SourceStore,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceRefresh:
    """The one owner of refreshing and removing sources, one run at a time."""

    sources: SourceStore
    key_drafts: DeployKeyDrafts
    folders: DeckFolders
    store: DeckStore
    builder: BuildRunner
    source_runs: SourceRuns
    clock: Clock
    # Which process refreshes and removes, across every process of the instance.
    ownership: RefreshOwnership
    # How often the schedule asks for a refresh: a source another process took in
    # within this time is not taken in again.
    poll_interval: timedelta
    # The one lock of this process over `ownership`: its one connection to the
    # other processes serves a single user at a time, so every refresh, removal
    # and erasure of a person goes through this object and no other lock.
    one_at_a_time: RLock
    builds: DeckBuilds = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Construct the build walk once, from the collaborators this instance holds."""
        object.__setattr__(
            self,
            "builds",
            DeckBuilds(
                store=self.store,
                builder=self.builder,
                clock=self.clock,
                toolchain_is_present=self.ownership.toolchain_is_present,
            ),
        )

    def is_idle(self) -> bool:
        """Whether no refresh or removal of this process holds the lock now."""
        if not self.one_at_a_time.acquire(blocking=False):
            return False
        self.one_at_a_time.release()
        return True

    @contextmanager
    def held_for(self, wait: timedelta) -> Generator[bool]:
        """Hold the lock, waiting up to `wait`, and yield whether it is held.

        Nothing is held when it yields False. The lock is released when the
        block ends, also when it raised.
        """
        if not self.one_at_a_time.acquire(timeout=wait.total_seconds()):
            yield False
            return
        try:
            yield True
        finally:
            self.one_at_a_time.release()

    def refresh(self) -> None:
        """Take the sources in and build what changed, one refresh at a time.

        The schedule calls this. A further request while one runs, in this
        process or in another, is already served by it, so a flood of them pulls
        once rather than once each, and the builds of one refresh follow one
        another instead of competing for the machine.
        """
        self._run_one_at_a_time(self._take_in_and_build, busy=None)

    def refresh_named(self, name: str) -> SourceFetch | None:
        """Take that one source in, build what changed and say what that was.

        A name nobody stored, or one removed before the lock is taken, answers
        None. A refresh already running, here or in another process, holds the
        lock, so this call does nothing and answers a fetch without a run, which
        is not "nothing new".
        """
        if source_named(self.sources, name) is None:
            return None
        return self._run_one_at_a_time(
            partial(self._take_in_and_build_named, name),
            busy=SourceFetch(run=None, decks_built=0, builds_failed=0, decks_removed=0),
        )

    def removal(self, name: str) -> SourceRemoval | None:
        """What removing that source would take with it, or nothing if unknown.

        Read-only: nothing changes until a person confirmed it (R1).
        """
        source = source_named(self.sources, name)
        if source is None:
            return None
        return self._preview_of(source, self.store.for_source(source.id))

    def remove_source(
        self,
        name: str,
        *,
        expected_deck_count: int,
        expected_run_count: int,
    ) -> SourceRemoval | SourceRemovalRefused | SourceRemovalStale | None:
        """Delete that source, its decks, its runs, and everything they built.

        Waits for a refresh under way, in this process or another, so nothing of this
        source is still building when its directories go (R1); a refresh that outlasts
        the build bound raises `RefreshOwnershipTimedOutError` and deletes nothing. The
        whole removal runs fenced: a process that lost the refresh meanwhile raises
        `RefreshOwnershipLostError` before it deletes a file, and none takes the refresh
        over until the removal ended. It first replaces a lost link to the other
        processes. Name and counts are read inside the lock: a source removed meanwhile
        is unknown, and changed counts are handed back rather than deleted under a
        number nobody confirmed. Disk and store go first: if the mirror or a run
        survives, no row is deleted and the refusal names what stayed, so the source
        stays taken rather than a leftover becoming an address a later add reopens with
        a new secret (R3); a clean disk frees the URL (R2).
        """
        with self.one_at_a_time:
            self.ownership.recover()
            with self.ownership.hold(), self.ownership.fenced():
                source = source_named(self.sources, name)
                if source is None:
                    return None
                carried = self.store.for_source(source.id)
                preview = self._preview_of(source, carried)
                if (
                    preview.deck_count != expected_deck_count
                    or preview.run_count != expected_run_count
                ):
                    return SourceRemovalStale(current=preview)
                left = refusal_of(
                    self.folders.forget(source),
                    build_retention.builds_removed(self.builder, carried),
                )
                if left is not None:
                    return left
                self.store.remove_for_source(source.id)
                self.source_runs.remove_for_source(source.id)
                self.sources.remove(source.id)
        return preview

    def _preview_of(self, source: Source, carried: tuple[Deck, ...]) -> SourceRemoval:
        """What removing this source would take with it, over decks already read.

        `recent` is every run the source has, the table keeping no more per
        source. `carried` is every deck this source ever carried, marked removed
        or not: the set a removal deletes (`DeckStore.for_source`).
        """
        return SourceRemoval(
            name=source.name,
            deck_count=len(carried),
            run_count=len(self.source_runs.recent(source.id)),
        )

    def _run_one_at_a_time[Answer](
        self, work: Callable[[], Answer], *, busy: Answer
    ) -> Answer:
        """Run that work, or answer `busy` while another refresh holds the lock.

        The lock of this process is taken first, so the one connection to the other
        processes is never used by two refreshes at once; a lost one is then replaced,
        not left for the next tick. Every turn drops the mirrors on this disk no source
        row names; a process turned away by another drops the build copies no row names.
        """
        if not self.one_at_a_time.acquire(blocking=False):
            return busy
        try:
            self.folders.forget_all_but(self.sources.all())
            self.ownership.recover()
            with self.ownership.try_hold() as held:
                if held:
                    return self._work_as_holder(work, busy=busy)
                # Nothing builds in this process while it holds its own lock.
                build_retention.drop_unnamed_copies(
                    self.builder, self.sources, self.store
                )
                return busy
        finally:
            self.one_at_a_time.release()

    def _work_as_holder[Answer](
        self, work: Callable[[], Answer], *, busy: Answer
    ) -> Answer:
        """Run the work and the sweep; answer `busy` once another process took over."""
        try:
            answer = work()
            with self.ownership.fenced():
                build_retention.sweep(self.builder, self.sources, self.store)
        except RefreshOwnershipLostError:
            deck_builds.log_refresh_ownership_lost()
            return busy
        return answer

    def _take_in_and_build(self) -> None:
        """Sweep drafts nobody bound, then walk the sources one by one.

        A source is taken in and built before the next one is read, so a
        refresh costs its sources' pull bounds one after another instead of
        opening as many pulls at once as the instance has sources. A source
        taken in within the poll interval waits for the next one.
        """
        self.key_drafts.sweep(older_than=self.clock.now() - DRAFT_MAX_AGE)
        building = True
        fetches: list[SourceFetch] = []
        for source in self.sources.all():
            if self._polled_recently(source):
                continue
            taken_in = self._take_in_and_count(source, building=building)
            building = taken_in.still_building
            fetches.append(taken_in.fetch)
        deck_builds.log_refresh(fetches)

    def _polled_recently(self, source: Source) -> bool:
        """Whether that source's newest run is younger than the poll interval."""
        newest = self.source_runs.newest(source.id)
        return newest is not None and self.clock.now() - newest.at < self.poll_interval

    def _take_in_and_build_named(self, name: str) -> SourceFetch | None:
        """Take that source in, read again now that nobody can remove it."""
        source = source_named(self.sources, name)
        if source is None:
            return None
        fetch = self._take_in_and_count(source).fetch
        deck_builds.log_refresh([fetch])
        return fetch

    def _take_in_and_count(self, source: Source, *, building: bool = True) -> TakenIn:
        """Take that source in, build it, count that, say if building goes on."""
        carried_before = self._visible_slugs(source)
        at = self.clock.now()
        poll = self.folders.folders(source)
        run = self._record_run(source, poll, at)
        if poll.folders is not None:
            take_in(self.store, source, poll.folders, at)
        walk = self.builds.build_what_changed(source, building=building)
        fetch = SourceFetch(
            run=shown_run(run),
            decks_built=sum(walk.delivered),
            builds_failed=len(walk.delivered) - sum(walk.delivered),
            decks_removed=len(carried_before - self._visible_slugs(source)),
        )
        return TakenIn(fetch=fetch, still_building=walk.still_building)

    def _visible_slugs(self, source: Source) -> frozenset[str]:
        """The slugs of the decks that source carries and the lobby lists."""
        return frozenset(
            deck.slug for deck in self.store.all() if deck.source_id == source.id
        )

    def _record_run(self, source: Source, poll: SourcePoll, at: datetime) -> SourceRun:
        """Record what the poll found or failed to as the source's newest run."""
        run = SourceRun(
            source_id=source.id,
            at=at,
            outcome=(
                SourceRunOutcome.FAILURE
                if poll.folders is None
                else SourceRunOutcome.SUCCESS
            ),
            commit=poll.commit,
            reason=poll.failure,
        )
        self.source_runs.record(run)
        return run
