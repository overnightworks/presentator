"""A person's data: shown, counted and erased, the files of their sources first.

The refresh lock is taken before webauth's sign-in lock and no adapter takes
it, so the two locks cannot invert.
"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from presentator.application.decks import Decks
from presentator.application.source_removal import (
    SourceRemovalRefused,
    SourceRemovalStale,
)
from presentator.contracts.decks import (
    Deck,
    Source,
    SourceRemoval,
    SourceRun,
    UnplacedBuildError,
)
from presentator.contracts.people import (
    DeckExport,
    KeyDraftExport,
    KindCounts,
    PersonData,
    PersonExport,
    PersonKind,
    PersonRemains,
    RemainingDirectory,
    RunExport,
    SourceExport,
)
from presentator.ports.decks import DeployKeyDrafts
from presentator.ports.identity import PersonAccounts
from presentator.ports.preferences import PersonPreferencesStore

REFRESH_LOCK_WAIT: Final = timedelta(seconds=60)
_NO_AGE_LIMIT: Final = datetime.min.replace(tzinfo=UTC)
_RUNNING: Final[KindCounts] = {PersonKind.RUNNING_WORK: 1}
_CLEAR: Final[KindCounts] = {}


@dataclass(frozen=True, slots=True, kw_only=True)
class People:
    """The one use case that shows, counts and takes away everything a person owns."""

    decks: Decks
    accounts: PersonAccounts
    preferences: PersonPreferencesStore
    key_drafts: DeployKeyDrafts
    lock_wait: timedelta = REFRESH_LOCK_WAIT

    def census(self, subject: str) -> KindCounts:
        """Count what the person owns, running work included; never waits.

        A refresh that holds the lock is listed as running work, but only for a
        person who owns a source. Nothing changes, and no account is made.
        """
        owned = self._sources_of(subject)
        counted = self._census(subject, owned)
        if owned and not self._refresh_is_idle():
            return {**counted, **_RUNNING}
        return counted

    @contextmanager
    def stop_work(self, subject: str) -> Generator[KindCounts]:
        """Hold the refresh lock for the person and yield the work still running.

        Waits up to `lock_wait`; a person who owns no source never waits and
        holds nothing. When the lock stays held, the running work is yielded,
        nothing is held and the caller deletes nothing. The lock is released
        when the block ends, also when it raised.
        """
        if not self._sources_of(subject):
            yield _CLEAR
            return
        lock = self.decks.one_at_a_time
        if not lock.acquire(timeout=self.lock_wait.total_seconds()):
            yield _RUNNING
            return
        try:
            yield _CLEAR
        finally:
            lock.release()

    def erase(self, subject: str) -> KindCounts | PersonRemains:
        """Remove the person, files before rows, the account last.

        The account stays unless every directory went, so a repeat can finish.
        The sources are read again, as the caller's `stop_work` read them
        before it took the lock.
        """
        outcome = self._erased_owned(subject, self._sources_of(subject))
        if not isinstance(outcome, PersonRemains):
            self.accounts.delete_account(subject)
        return outcome

    def export(self, subject: str) -> PersonExport:
        """Show what the person owns and count each secret kind left out.

        Only reads: an unknown subject answers empty and no account is made.
        Secrets are counted, never read into the result.
        """
        owned = self._sources_of(subject)
        draft = self._draft_of(subject)
        data = PersonData(
            account=self.accounts.get(subject),
            preferences=self.preferences.read(subject),
            key_draft=draft,
            sources=tuple(self._exported(source) for source in owned),
        )
        withheld = {
            PersonKind.SOURCE_CREDENTIAL: len(owned),
            PersonKind.HOOK_SECRET_HASH: self._hook_hashes_among(owned),
            PersonKind.KEY_DRAFT_PRIVATE_KEY: self.key_drafts.count_for_owner(subject),
        }
        return PersonExport(
            data=data,
            secrets_withheld={kind: count for kind, count in withheld.items() if count},
        )

    def _draft_of(self, subject: str) -> KeyDraftExport | None:
        draft = self.key_drafts.unconsumed_for(subject, newer_than=_NO_AGE_LIMIT)
        if draft is not None:
            return KeyDraftExport(
                public_key=draft.public_key, created_at=draft.created_at
            )
        if self.key_drafts.count_for_owner(subject):
            return KeyDraftExport(public_key=None, created_at=None)
        return None

    def _hook_hashes_among(self, owned: tuple[Source, ...]) -> int:
        sources = self.decks.sources
        return sum(
            sources.hook_secret_hash(source.name) is not None for source in owned
        )

    def _exported(self, source: Source) -> SourceExport:
        return SourceExport(
            name=source.name,
            url=source.url,
            ref=source.ref,
            folder=source.folder,
            public_key=source.public_key,
            decks=tuple(
                _deck_export(deck) for deck in self.decks.store.for_source(source.id)
            ),
            runs=tuple(
                _run_export(run) for run in self.decks.source_runs.recent(source.id)
            ),
        )

    def _refresh_is_idle(self) -> bool:
        lock = self.decks.one_at_a_time
        if not lock.acquire(blocking=False):
            return False
        lock.release()
        return True

    def _erased_owned(
        self, subject: str, owned: tuple[Source, ...]
    ) -> KindCounts | PersonRemains:
        placed, unplaced = self._placed(owned)
        census = self._census(subject, placed)
        self.preferences.delete(subject)
        self.key_drafts.remove_for_owner(subject)
        refusals = self._every_source_removed(placed)
        if unplaced:
            named = ", ".join(unplaced)
            message = f"source {named} has a build no run can be placed for"
            raise RuntimeError(message)
        if not refusals:
            return census
        remaining = self._census(subject, self._sources_of(subject))
        return PersonRemains(
            removed=_removed_between(census, remaining),
            directories=tuple(
                left for refused in refusals for left in _directories_of(refused)
            ),
        )

    def _placed(
        self, owned: tuple[Source, ...]
    ) -> tuple[tuple[Source, ...], tuple[str, ...]]:
        """The sources whose rows read, and the ids of those that do not.

        A stored build no run can be placed for has no directory to name, so
        its source stays and the erasure fails loud once every other was tried.
        """
        placed: list[Source] = []
        unplaced: list[str] = []
        for source in owned:
            try:
                self.decks.store.for_source(source.id)
            except UnplacedBuildError:
                unplaced.append(source.id)
            else:
                placed.append(source)
        return tuple(placed), tuple(unplaced)

    def _every_source_removed(
        self, owned: tuple[Source, ...]
    ) -> tuple[SourceRemovalRefused, ...]:
        """Try every source, then say why each that stayed did; none stops another."""
        attempts = [self._removed(source) for source in owned]
        return tuple(refused for refused in attempts if refused is not None)

    def _removed(self, source: Source) -> SourceRemovalRefused | None:
        confirmed = self._removal_of(source)
        outcome = self.decks.remove_source(
            source.name,
            expected_deck_count=confirmed.deck_count,
            expected_run_count=confirmed.run_count,
        )
        if isinstance(outcome, SourceRemovalRefused):
            return outcome
        if outcome is None or isinstance(outcome, SourceRemovalStale):
            message = f"source {source.name} changed under the refresh lock"
            raise RuntimeError(message)
        return None

    def _removal_of(self, source: Source) -> SourceRemoval:
        removal = self.decks.removal(source.name)
        if removal is None:
            message = f"source {source.name} vanished while the person was counted"
            raise RuntimeError(message)
        return removal

    def _sources_of(self, subject: str) -> tuple[Source, ...]:
        return tuple(
            source for source in self.decks.sources.all() if source.owner_id == subject
        )

    def _census(self, subject: str, owned: tuple[Source, ...]) -> KindCounts:
        removals = [self._removal_of(source) for source in owned]
        carried = [self.decks.store.for_source(source.id) for source in owned]
        return {
            PersonKind.ACCOUNT: int(self.accounts.get(subject) is not None),
            PersonKind.PREFERENCES: int(self.preferences.read(subject) is not None),
            PersonKind.KEY_DRAFT: self.key_drafts.count_for_owner(subject),
            PersonKind.SOURCES: len(owned),
            PersonKind.DECKS: sum(len(decks) for decks in carried),
            PersonKind.RUNS: sum(removal.run_count for removal in removals),
            PersonKind.MIRRORS: len(owned),
            PersonKind.BUILDS: sum(
                deck.build is not None for decks in carried for deck in decks
            ),
        }


def _directories_of(refused: SourceRemovalRefused) -> list[RemainingDirectory]:
    mirrors = [] if refused.mirror is None else [refused.mirror]
    return [
        *(RemainingDirectory(kind=PersonKind.MIRRORS, path=path) for path in mirrors),
        *(
            RemainingDirectory(kind=PersonKind.BUILDS, path=path)
            for path in refused.builds
        ),
    ]


def _removed_between(before: KindCounts, after: KindCounts) -> KindCounts:
    """What went between two censuses of the same kinds, kind by kind."""
    return {kind: count - after[kind] for kind, count in before.items()}


def _deck_export(deck: Deck) -> DeckExport:
    return DeckExport(
        slug=deck.slug,
        title=deck.title,
        changed_at=deck.changed_at,
        commit=deck.commit,
        built_commit=None if deck.build is None else deck.build.commit,
    )


def _run_export(run: SourceRun) -> RunExport:
    return RunExport(
        at=run.at, outcome=run.outcome, commit=run.commit, reason=run.reason
    )
