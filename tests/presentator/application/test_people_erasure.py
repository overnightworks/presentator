"""Erasing a person: everything they own goes, nothing of anyone else."""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from threading import RLock

import pytest

from presentator.contracts.decks import (
    BuildRun,
    Source,
    SourceRun,
    source_key_of,
)
from presentator.contracts.models import Role, User
from presentator.contracts.people import (
    KindCounts,
    PersonKind,
    PersonRemains,
    RemainingDirectory,
)
from tests.presentator.application.support.decks_support import (
    DecksFakes,
    a_folder,
)
from tests.presentator.application.support.fakes import (
    PATIENCE,
    FakeDeckFolders,
    FakeSourceRunStore,
    FakeSourceStore,
)
from tests.presentator.application.support.person_instance_support import (
    ANOTHER,
    THE_PERSON,
    Instance,
    an_instance,
)
from tests.support.people import erased


def counts(outcome: KindCounts | PersonRemains) -> dict[PersonKind, int]:
    assert not isinstance(outcome, PersonRemains)
    return dict(outcome)


def lock_is_free(instance: Instance) -> bool:
    """Whether another thread can take the lock; the lock is re-entrant."""
    taken: list[bool] = []

    def try_the_lock() -> None:
        lock = instance.decks.refresh.one_at_a_time
        taken.append(lock.acquire(blocking=False))
        if taken[-1]:
            lock.release()

    thread = threading.Thread(target=try_the_lock)
    thread.start()
    thread.join()
    return taken[0]


@contextmanager
def another_thread_holding(lock: RLock) -> Generator[None]:
    """A refresh under way: some other thread holds the one lock until released."""
    acquired = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with lock:
            acquired.set()
            release.wait(PATIENCE.total_seconds())

    thread = threading.Thread(target=hold)
    thread.start()
    acquired.wait(PATIENCE.total_seconds())
    try:
        yield
    finally:
        release.set()
        thread.join()


_EVERY_KIND_OF_THE_PERSON = {
    PersonKind.ACCOUNT: 1,
    PersonKind.PREFERENCES: 1,
    PersonKind.KEY_DRAFT: 1,
    PersonKind.SOURCES: 2,
    PersonKind.DECKS: 2,
    PersonKind.RUNS: 2,
    PersonKind.MIRRORS: 2,
    PersonKind.BUILDS: 2,
}
_NOTHING = dict.fromkeys(_EVERY_KIND_OF_THE_PERSON, 0)


def test_a_real_run_removes_every_kind_of_row_and_reports_what_went() -> None:
    """PE-1: a real run removes every kind of row and reports each kind's count."""
    instance = an_instance()

    outcome = erased(instance.people, THE_PERSON.id)

    assert counts(outcome) == _EVERY_KIND_OF_THE_PERSON
    assert instance.users.get(THE_PERSON.id) is None
    assert instance.preferences.read(THE_PERSON.id) is None
    assert instance.fakes.key_drafts.count_for_owner(THE_PERSON.id) == 0
    assert [source.owner_id for source in instance.decks.refresh.sources.all()] == [
        ANOTHER.id,
    ]
    assert [deck.owner_id for deck in instance.fakes.store.kept.values()] == [
        ANOTHER.id,
    ]
    assert {run.source_id for run in instance.fakes.source_runs.recorded} == {
        "notes-id",
    }
    assert instance.folders.forgotten == ["decks-id", "talks-id"]
    assert (
        len(instance.fakes.builder.removed)
        == _EVERY_KIND_OF_THE_PERSON[PersonKind.BUILDS]
    )


def test_a_real_run_leaves_a_second_persons_rows_alone() -> None:
    """PE-1: the erasure takes only the named person's rows."""
    instance = an_instance()
    anothers_before = (
        instance.users.get(ANOTHER.id),
        instance.preferences.read(ANOTHER.id),
        instance.fakes.key_drafts.count_for_owner(ANOTHER.id),
    )

    erased(instance.people, THE_PERSON.id)

    assert anothers_before == (
        instance.users.get(ANOTHER.id),
        instance.preferences.read(ANOTHER.id),
        instance.fakes.key_drafts.count_for_owner(ANOTHER.id),
    )
    assert "notes-id" not in instance.folders.forgotten


def test_a_dry_run_reports_the_real_runs_counts_and_changes_nothing() -> None:
    """PE-2: the dry run lists the real run's counts and changes nothing."""
    instance = an_instance()
    before = instance.state()

    dry = instance.people.census(THE_PERSON.id)

    assert instance.state() == before
    assert counts(dry) == _EVERY_KIND_OF_THE_PERSON
    real = erased(instance.people, THE_PERSON.id)
    assert real == dry


def test_a_second_run_finds_nothing_left_to_remove() -> None:
    """PE-3: a repeated erasure is idempotent and answers zero."""
    instance = an_instance()
    erased(instance.people, THE_PERSON.id)

    again = erased(instance.people, THE_PERSON.id)

    assert counts(again) == _NOTHING


def test_an_unknown_subject_answers_zero_and_creates_nothing() -> None:
    """PE-3: an unknown subject answers zero counts and creates no row."""
    instance = an_instance()
    before = instance.state()

    dry = instance.people.census("nobody-at-all")
    real = erased(instance.people, "nobody-at-all")

    assert counts(dry) == _NOTHING
    assert counts(real) == _NOTHING
    assert instance.state() == before
    assert instance.users.get("nobody-at-all") is None


def test_a_person_owning_no_source_is_erased_without_waiting_for_a_refresh() -> None:
    """PE-1: a person without a source has no lock to take."""
    instance = an_instance()
    sourceless = User(id="sourceless", username="sam", role=Role.USER)
    instance.users.add(sourceless)

    with another_thread_holding(instance.decks.refresh.one_at_a_time):
        dry = instance.people.census(sourceless.id)
        real = erased(instance.people, sourceless.id)

    assert counts(dry) == {**_NOTHING, PersonKind.ACCOUNT: 1}
    assert real == dry
    assert instance.users.get(sourceless.id) is None


def test_a_refresh_under_way_makes_stop_work_answer_running_and_hold_nothing() -> None:
    """PE-6: a refresh under way is yielded as running work and nothing is kept."""
    instance = an_instance()
    before = instance.state()

    with (
        another_thread_holding(instance.decks.refresh.one_at_a_time),
        instance.people.stop_work(THE_PERSON.id) as running,
    ):
        assert running == {PersonKind.RUNNING_WORK: 1}
    assert instance.state() == before
    assert lock_is_free(instance)


def test_the_lock_is_held_inside_stop_work_and_free_after_it() -> None:
    """PE-6: the refresh lock is taken for the erasure and released at the exit."""
    instance = an_instance()

    with instance.people.stop_work(THE_PERSON.id) as running:
        assert not running
        assert not lock_is_free(instance)

    assert lock_is_free(instance)


def test_the_lock_is_free_after_erase_raises() -> None:
    """PE-6: a failing erasure releases the refresh lock."""
    instance = an_instance()
    (deck,) = instance.fakes.store.for_source("decks-id")
    instance.fakes.store.lose_run(deck.slug)

    with (
        pytest.raises(RuntimeError, match=source_key_of("decks-id")),
        instance.people.stop_work(THE_PERSON.id),
    ):
        instance.people.erase(THE_PERSON.id)

    assert lock_is_free(instance)


def test_a_dry_run_lists_a_refresh_under_way_as_running_work() -> None:
    """PE-6: a dry run never waits and lists a running refresh as running work."""
    instance = an_instance()

    with another_thread_holding(instance.decks.refresh.one_at_a_time):
        outcome = instance.people.census(THE_PERSON.id)

    assert counts(outcome) == {
        **_EVERY_KIND_OF_THE_PERSON,
        PersonKind.RUNNING_WORK: 1,
    }


def test_an_unknown_subjects_dry_run_does_not_list_running_work() -> None:
    """PE-6: an unknown subject owns nothing, so no running work is listed."""
    instance = an_instance()

    with another_thread_holding(instance.decks.refresh.one_at_a_time):
        outcome = instance.people.census("nobody-at-all")

    assert counts(outcome) == _NOTHING


def _runs_of(instance: Instance, source_id: str) -> frozenset[BuildRun]:
    return frozenset(
        deck.build.run
        for deck in instance.fakes.store.for_source(source_id)
        if deck.build is not None
    )


def _owned_source_ids(instance: Instance) -> set[str]:
    return {
        source.id
        for source in instance.decks.refresh.sources.all()
        if source.owner_id == THE_PERSON.id
    }


def test_every_directory_one_source_left_is_listed_once_by_its_kind() -> None:
    """PE-13: a stuck mirror and two stuck builds are three entries."""
    stuck = FakeDeckFolders(stuck=frozenset({"talks-id"}))
    instance = an_instance(folders=stuck)
    talk_decks = (a_folder("talks-deck"), a_folder("talks-more"))
    stuck.carried["talks-id"] = talk_decks
    instance.decks.refresh.refresh()
    builder = instance.fakes.builder
    builder.stuck = _runs_of(instance, "talks-id")
    assert len(builder.stuck) == len(talk_decks)

    outcome = erased(instance.people, THE_PERSON.id)

    assert isinstance(outcome, PersonRemains)
    assert len(outcome.directories) == 1 + len(talk_decks)
    assert set(outcome.directories) == {
        RemainingDirectory(kind=PersonKind.MIRRORS, path=stuck.mirror_of("talks-id")),
        *(
            RemainingDirectory(kind=PersonKind.BUILDS, path=builder.directory_of(run))
            for run in builder.stuck
        ),
    }
    assert instance.users.get(THE_PERSON.id) is not None
    assert _owned_source_ids(instance) == {"talks-id"}
    assert len(instance.fakes.store.for_source("talks-id")) == len(talk_decks)


def test_every_stuck_source_is_listed_in_one_answer() -> None:
    """PE-11: two stuck sources are both listed; neither loses a row."""
    stuck = FakeDeckFolders(stuck=frozenset({"decks-id", "talks-id"}))
    instance = an_instance(folders=stuck)

    outcome = erased(instance.people, THE_PERSON.id)

    assert isinstance(outcome, PersonRemains)
    assert outcome.directories == tuple(
        RemainingDirectory(kind=PersonKind.MIRRORS, path=stuck.mirror_of(source_id))
        for source_id in ("decks-id", "talks-id")
    )
    assert _owned_source_ids(instance) == {"decks-id", "talks-id"}
    assert instance.fakes.store.for_source("decks-id")
    assert instance.fakes.store.for_source("talks-id")


def test_a_stuck_source_does_not_keep_the_others_and_a_repeat_finishes() -> None:
    """PE-11: the removable source goes, the stuck one and the account stay."""
    stuck = FakeDeckFolders(stuck=frozenset({"talks-id"}))
    instance = an_instance(folders=stuck)

    outcome = erased(instance.people, THE_PERSON.id)

    assert isinstance(outcome, PersonRemains)
    assert _owned_source_ids(instance) == {"talks-id"}
    assert instance.fakes.store.for_source("decks-id") == ()
    assert "decks-id" not in stuck.carried
    assert instance.fakes.store.for_source("talks-id")
    assert instance.users.get(THE_PERSON.id) is not None
    stuck.stuck = frozenset()
    assert not isinstance(erased(instance.people, THE_PERSON.id), PersonRemains)
    assert instance.users.get(THE_PERSON.id) is None
    assert counts(instance.people.census(THE_PERSON.id)) == _NOTHING


def test_a_leftover_counts_only_what_this_attempt_removed() -> None:
    """PE-12: the account and the stuck source count zero, the rest what went."""
    stuck = FakeDeckFolders(stuck=frozenset({"talks-id"}))
    instance = an_instance(folders=stuck)

    outcome = erased(instance.people, THE_PERSON.id)

    assert isinstance(outcome, PersonRemains)
    assert dict(outcome.removed) == {
        PersonKind.ACCOUNT: 0,
        PersonKind.PREFERENCES: 1,
        PersonKind.KEY_DRAFT: 1,
        PersonKind.SOURCES: 1,
        PersonKind.DECKS: 1,
        PersonKind.RUNS: 1,
        PersonKind.MIRRORS: 1,
        PersonKind.BUILDS: 1,
    }


def test_a_build_no_run_owns_fails_loud_after_the_other_sources_went() -> None:
    """PE-15: the erasure goes on, keeps the account, then names the source's key."""
    instance = an_instance()
    store = instance.fakes.store
    (deck,) = store.for_source("decks-id")
    decks_runs = _runs_of(instance, "decks-id")
    talks_runs = _runs_of(instance, "talks-id")
    store.lose_run(deck.slug)

    with pytest.raises(RuntimeError, match=source_key_of("decks-id")) as raised:
        erased(instance.people, THE_PERSON.id)

    assert "decks" not in str(raised.value)
    assert _owned_source_ids(instance) == {"decks-id"}
    assert store.kept[deck.slug]
    assert store.for_source("talks-id") == ()
    assert decks_runs <= instance.fakes.builder.on_disk
    assert talks_runs
    assert not talks_runs & instance.fakes.builder.on_disk
    assert instance.users.get(THE_PERSON.id) is not None


@dataclass
class _FoldersThatWatchTheRows(FakeDeckFolders):
    """Records what still stood in the database when a mirror was removed."""

    watch: Callable[[], tuple[object, ...]] = field(default=lambda: ())
    seen: list[tuple[object, ...]] = field(default_factory=list[tuple[object, ...]])

    def forget(self, source: Source) -> PurePosixPath | None:
        self.seen.append(self.watch())
        return super().forget(source)


def test_files_go_before_the_rows_that_name_them() -> None:
    """PE-8: files before rows, so a repeat finds what a failure left."""
    folders = _FoldersThatWatchTheRows()
    instance = an_instance(folders=folders)
    folders.watch = lambda: (
        instance.users.get(THE_PERSON.id) is not None,
        len(instance.fakes.store.for_source("decks-id")),
        len(instance.decks.refresh.sources.all()),
    )

    erased(instance.people, THE_PERSON.id)

    assert folders.seen[0] == (True, 1, 3)


@dataclass
class _RunsThatGrowWhenRead(FakeSourceRunStore):
    """A count that moves between the read that confirmed it and the removal."""

    def recent(self, source_id: str) -> tuple[SourceRun, ...]:
        found = super().recent(source_id)
        self.recorded.append(self.recorded[0])
        return found


def test_a_count_that_moves_under_the_hold_fails_loud_instead_of_skipping() -> None:
    """PE-1: a count that moves under the hold fails loud, never skips."""
    runs = _RunsThatGrowWhenRead()
    instance = an_instance(fakes=DecksFakes(source_runs=runs))

    message = f"^source {source_key_of('talks-id')} changed under the refresh lock$"
    with pytest.raises(RuntimeError, match=message):
        erased(instance.people, THE_PERSON.id)

    assert instance.users.get(THE_PERSON.id) is not None


@dataclass
class _SourcesThatVanishAfterTheFirstListing(FakeSourceStore):
    """A source removed by someone else between the listing and the count."""

    listings_left: int = 1000

    def all(self) -> tuple[Source, ...]:
        if self.listings_left == 0:
            return ()
        self.listings_left -= 1
        return super().all()


def test_a_source_that_vanishes_before_it_is_counted_fails_loud() -> None:
    """PE-1: a source that vanishes between listing and counting fails loud."""
    sources = _SourcesThatVanishAfterTheFirstListing()
    instance = an_instance(source_store=sources)
    sources.listings_left = 1

    key = source_key_of("decks-id")
    message = f"^source {key} vanished while the person was counted$"
    with pytest.raises(RuntimeError, match=message):
        instance.people.census(THE_PERSON.id)
