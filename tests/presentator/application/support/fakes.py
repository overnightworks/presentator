"""In-memory stands-in for the ports, so the use cases run pure."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final, override

if TYPE_CHECKING:
    from collections.abc import Iterable


from webauth.ports import AccountEvent, AccountKind
from webauth.single_process_stores import (
    SingleProcessAccountStore,
    SingleProcessSessionStore,
    StoredAccount,
    StoredSession,
)

from presentator.contracts.decks import (
    RECENT_SOURCE_RUNS,
    Build,
    BuildAttempt,
    ConnectionCheckResult,
    Deck,
    DeckFolder,
    DeployKeyDraft,
    Source,
    SourcePoll,
    SourceRun,
    SourceRunFailure,
    SourceWrite,
    UnplacedBuildError,
)
from presentator.contracts.models import Role, User
from presentator.contracts.preferences import InstanceSettings, PersonPreferences

# How long one thread waits for another before a test calls the run stuck.
PATIENCE: Final = timedelta(seconds=5)
# What a poll that does not name its own commit or failure carries instead:
# most tests only care about the folders a source carries, never these two.
_A_FETCHED_COMMIT: Final = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"
_AN_UNNAMED_FAILURE: Final = SourceRunFailure.UNREACHABLE
# What Check connection finds when no test says otherwise: the form's own
# happy path, so a test unrelated to the probe itself never has to arrange it.
A_REACHABLE_CHECK: Final = ConnectionCheckResult(
    failure=None,
    commit=_A_FETCHED_COMMIT[:7],
    detail=None,
)


class FakeAccounts(SingleProcessAccountStore):
    """webauth's single-process accounts, which can also end one as a delete does."""

    def erase(self, user_id: str) -> None:
        """Drop the account and, as the foreign key does, every session it holds."""
        with self._tables.guard:
            self._tables.accounts.pop(user_id, None)
            self._tables.remove_sessions_of(user_id)

    def held(self) -> dict[str, StoredAccount]:
        with self._tables.guard:
            return dict(self._tables.accounts)


def _lobby_user(account: StoredAccount) -> User:
    return User(id=account.id, username=account.username, role=Role(account.role))


@dataclass(frozen=True, slots=True)
class FakeUserStore:
    """presentator's own identity operations over webauth's single-process accounts."""

    accounts: FakeAccounts = field(default_factory=FakeAccounts)

    def add(self, user: User) -> None:
        self.accounts.create_for_subject(
            user.id, user.username, user.role.value, AccountKind.PERSON
        )

    def get(self, user_id: str) -> User | None:
        account = self.accounts.get(user_id)
        return None if account is None else _lobby_user(account)

    def held(self) -> dict[str, User]:
        return {
            user_id: _lobby_user(account)
            for user_id, account in self.accounts.held().items()
        }

    def delete_account(self, user_id: str) -> None:
        self.accounts.erase(user_id)


@dataclass(frozen=True, slots=True)
class FakePersonDirectory:
    """Accounts found by username; only a person's answers, as the real table does."""

    accounts: tuple[StoredAccount, ...] = ()

    def person_id_named(self, username: str) -> str | None:
        for account in self.accounts:
            if account.username == username and account.kind is AccountKind.PERSON:
                return account.id
        return None


class CountedSessions(SingleProcessSessionStore):
    """webauth's single-process sessions, counting the reads and renewals made."""

    loads = 0
    touches = 0

    @override
    def load(self, session_id: str) -> StoredSession | None:
        self.loads += 1
        return super().load(session_id)

    @override
    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        self.touches += 1
        return super().touch(session_id, expires_at=expires_at)


@dataclass(frozen=True)
class FakePeople:
    """Who may sign in and the sessions they hold, over one clock."""

    users: FakeUserStore
    sessions: CountedSessions
    clock: FrozenClock


@dataclass
class FrozenClock:
    """A clock only a test moves."""

    instant: datetime

    def now(self) -> datetime:
        return self.instant

    def advance(self, by: timedelta) -> None:
        self.instant += by


@dataclass
class FakeInstanceSettingsStore:
    """The one row of instance defaults, in memory."""

    saved: InstanceSettings | None = None

    def read(self) -> InstanceSettings | None:
        return self.saved

    def write(self, settings: InstanceSettings) -> None:
        self.saved = settings


@dataclass
class FakePersonPreferencesStore:
    """One entry per person who chose something of their own."""

    chosen: dict[str, PersonPreferences] = field(
        default_factory=dict[str, PersonPreferences],
    )

    def read(self, user_id: str) -> PersonPreferences | None:
        return self.chosen.get(user_id)

    def write(self, user_id: str, preferences: PersonPreferences) -> None:
        self.chosen[user_id] = preferences

    def delete(self, user_id: str) -> int:
        return int(self.chosen.pop(user_id, None) is not None)


@dataclass
class FakeSourceStore:
    """The sources an instance has."""

    sources: list[Source] = field(default_factory=list[Source])
    hashes: dict[str, bytes] = field(default_factory=dict[str, bytes])
    secrets: dict[str, str] = field(default_factory=dict[str, str])
    key_drafts: FakeDeployKeyDrafts | None = None
    minted: int = 0

    def add(self, write: SourceWrite) -> Source | None:
        if any(
            source.name == write.name or source.url == write.url
            for source in self.sources
        ):
            return None
        self.minted += 1
        stored = Source(
            id=f"added-{self.minted}",
            name=write.name,
            url=write.url,
            ref=write.ref,
            owner_id=write.owner_id,
            public_key=write.public_key,
            folder=write.folder,
        )
        self.sources.append(stored)
        self.hashes[write.name] = write.hook_secret_hash
        self.secrets[stored.id] = write.access_secret
        return stored

    def add_from_draft(
        self, write: SourceWrite, *, draft_id: str, prover_id: str
    ) -> Source | None:
        if self.key_drafts is None:
            return None
        draft = self.key_drafts.drafts.get(prover_id)
        if draft is None or draft.id != draft_id:
            return None
        stored = self.add(write)
        if stored is not None:
            self.key_drafts.bind(draft_id, owner_id=prover_id)
        return stored

    def hook_secret_hash(self, name: str) -> bytes | None:
        return self.hashes.get(name)

    def put_credential(self, source_id: str, secret: str) -> None:
        self.secrets[source_id] = secret

    def renew_deploy_key(self, source_id: str) -> bool:
        source = next(
            (source for source in self.sources if source.id == source_id), None
        )
        if source is None:
            return False
        self.minted += 1
        self.sources = [
            replace(
                existing,
                public_key=(
                    f"ssh-ed25519 AAAAtestkey{self.minted} presentator"
                    if existing.id == source_id
                    else existing.public_key
                ),
            )
            for existing in self.sources
        ]
        return True

    def put_hook_secret_hash(self, name: str, digest: bytes) -> bool:
        if not any(source.name == name for source in self.sources):
            return False
        self.hashes[name] = digest
        return True

    def all(self) -> tuple[Source, ...]:
        return tuple(self.sources)

    def remove(self, source_id: str) -> None:
        gone = next(
            (source for source in self.sources if source.id == source_id),
            None,
        )
        self.sources = [source for source in self.sources if source.id != source_id]
        if gone is not None:
            self.hashes.pop(gone.name, None)
        self.secrets.pop(source_id, None)


@dataclass
class RecordingAudit:
    """The audit lines a sign-in wrote."""

    events: list[AccountEvent] = field(default_factory=list[AccountEvent])

    def account_event(self, event: AccountEvent) -> None:
        self.events.append(event)


@dataclass
class FakeWebhookSecrets:
    """Hands out scenario secrets in a fixed order and remembers each one.

    Fixed-width counters keep every value distinct and none a substring of
    another, so a test can search an answer or a log for each of them.
    """

    handed_out: list[str] = field(default_factory=list[str])

    def new_secret(self) -> str:
        secret = f"scenario-webhook-secret-handed-out-number-{len(self.handed_out):04d}"
        self.handed_out.append(secret)
        return secret


@dataclass
class FakeDeployKeyDrafts:
    """One admin's own unbound draft keypair at a time, the way the table is."""

    drafts: dict[str, DeployKeyDraft] = field(default_factory=dict[str, DeployKeyDraft])
    minted: int = 0
    private_keys: list[str] = field(default_factory=list[str])

    def unconsumed_for(
        self,
        owner_id: str,
        *,
        newer_than: datetime,
    ) -> DeployKeyDraft | None:
        draft = self.drafts.get(owner_id)
        return draft if draft is not None and draft.created_at >= newer_than else None

    def mint(self, owner_id: str, *, at: datetime) -> DeployKeyDraft:
        self.minted += 1
        draft = DeployKeyDraft(
            id=f"draft-{self.minted}",
            owner_id=owner_id,
            public_key=f"ssh-ed25519 AAAAtestkey{self.minted} presentator",
            private_key=f"-----BEGIN OPENSSH PRIVATE KEY-----\ntest-{self.minted}",
            created_at=at,
        )
        self.drafts[owner_id] = draft
        self.private_keys.append(draft.private_key)
        return draft

    def get_or_mint(
        self,
        owner_id: str,
        *,
        newer_than: datetime,
        at: datetime,
    ) -> DeployKeyDraft:
        existing = self.unconsumed_for(owner_id, newer_than=newer_than)
        return existing if existing is not None else self.mint(owner_id, at=at)

    def bind(self, draft_id: str, *, owner_id: str) -> DeployKeyDraft | None:
        draft = self.drafts.get(owner_id)
        if draft is None or draft.id != draft_id:
            return None
        del self.drafts[owner_id]
        return draft

    def sweep(self, *, older_than: datetime) -> None:
        self.drafts = {
            owner: draft
            for owner, draft in self.drafts.items()
            if draft.created_at >= older_than
        }

    def count_for_owner(self, owner_id: str) -> int:
        return int(owner_id in self.drafts)

    def remove_for_owner(self, owner_id: str) -> int:
        return int(self.drafts.pop(owner_id, None) is not None)


@dataclass
class FakeSourceRunStore:
    """Every run recorded so far, in the order it arrived."""

    recorded: list[SourceRun] = field(default_factory=list[SourceRun])

    def record(self, run: SourceRun) -> None:
        self.recorded.append(run)

    def newest(self, source_id: str) -> SourceRun | None:
        for run in reversed(self.recorded):
            if run.source_id == source_id:
                return run
        return None

    def recent(self, source_id: str) -> tuple[SourceRun, ...]:
        found = [run for run in reversed(self.recorded) if run.source_id == source_id]
        return tuple(found[:RECENT_SOURCE_RUNS])

    def remove_for_source(self, source_id: str) -> None:
        self.recorded = [run for run in self.recorded if run.source_id != source_id]


@dataclass
class FakeConnectionChecker:
    """Answers the one canned result a test wired, whatever it was asked."""

    answer: ConnectionCheckResult = A_REACHABLE_CHECK

    def check(self, *, url: str, ref: str, secret: str) -> ConnectionCheckResult:
        return self.answer


@dataclass
class ConnectionCheckerThatMustNotRun(FakeConnectionChecker):
    """Fails a test if an operation unexpectedly probes a remote."""

    def check(self, *, url: str, ref: str, secret: str) -> ConnectionCheckResult:
        raise AssertionError


@dataclass
class FakeDeckFolders:
    """What each source carries, or nothing where one cannot be read.

    A poll's commit and failure are controlled per source only where a test
    cares about the run they are recorded into; every other test only arranges
    `carried`.
    """

    carried: dict[str, tuple[DeckFolder, ...] | None] = field(
        default_factory=dict[str, tuple[DeckFolder, ...] | None],
    )
    commits: dict[str, str] = field(default_factory=dict[str, str])
    failures: dict[str, SourceRunFailure] = field(
        default_factory=dict[str, SourceRunFailure],
    )

    forgotten: list[str] = field(default_factory=list[str])
    # A source whose mirror this fake refuses to let go of, the way a real one
    # left on a filesystem that refuses the delete would.
    stuck: frozenset[str] = frozenset()

    def folders(self, source: Source) -> SourcePoll:
        found = self.carried.get(source.id, ())
        if found is None:
            return SourcePoll(
                folders=None,
                commit=None,
                failure=self.failures.get(source.id, _AN_UNNAMED_FAILURE),
            )
        return SourcePoll(
            folders=found,
            commit=self.commits.get(source.id, _A_FETCHED_COMMIT),
            failure=None,
        )

    def forget(self, source: Source) -> PurePosixPath | None:
        self.forgotten.append(source.id)
        if source.id in self.stuck:
            return self.mirror_of(source.id)
        self.carried.pop(source.id, None)
        return None

    def forget_all_but(self, sources: Iterable[Source]) -> None:
        del sources

    def mirror_of(self, source_id: str) -> PurePosixPath:
        """Where this fake says a source's mirror stands, relative to the volume."""
        return PurePosixPath("mirrors", f"{source_id}.git")


@dataclass
class DeckFoldersThatMustNotRun(FakeDeckFolders):
    """Fails a test if an operation unexpectedly fetches or refreshes a source."""

    def folders(self, source: Source) -> SourcePoll:
        raise AssertionError


@dataclass
class FakeDeckStore:
    """Deck rows in a dictionary, keyed by slug the way the table is."""

    kept: dict[str, Deck] = field(default_factory=dict[str, Deck])
    # Each marked slug and the instant a pass first missed its folder.
    removed: dict[str, datetime] = field(default_factory=dict[str, datetime])
    # The slugs whose stored run reads as no single name.
    unplaced: set[str] = field(default_factory=set[str])

    def put(self, deck: Deck) -> bool:
        standing = self.kept.get(deck.slug)
        if standing is not None and standing.source_id != deck.source_id:
            return False
        # What a build wrote is the build's alone, the way the deck table's own
        # upsert leaves those columns untouched.
        self.kept[deck.slug] = replace(
            deck,
            build=None if standing is None else standing.build,
            attempt=None if standing is None else standing.attempt,
        )
        return True

    def put_build(self, slug: str, build: Build) -> None:
        self.kept[slug] = replace(self.kept[slug], build=build, attempt=None)

    def lose_run(self, slug: str) -> None:
        """Make that deck's stored run no single name, the way a corrupted row is."""
        self.unplaced.add(slug)

    def put_attempt(self, slug: str, attempt: BuildAttempt | None) -> None:
        self.kept[slug] = replace(self.kept[slug], attempt=attempt)

    def get(self, slug: str) -> Deck | None:
        return None if slug in self.removed else self._read(self.kept.get(slug))

    def all(self) -> tuple[Deck, ...]:
        return tuple(
            self._read(deck)
            for slug, deck in self.kept.items()
            if slug not in self.removed
        )

    def _read[Read: Deck | None](self, deck: Read) -> Read:
        if deck is not None and deck.slug in self.unplaced:
            raise UnplacedBuildError(deck.source_id)
        return deck

    def mark_removed_except(
        self,
        present: frozenset[str],
        *,
        source_id: str,
        at: datetime,
    ) -> None:
        for slug, deck in self.kept.items():
            if deck.source_id != source_id:
                continue
            if slug in present:
                self.removed.pop(slug, None)
            else:
                self.removed.setdefault(slug, at)

    def remove_marked_before(self, source_id: str, *, before: datetime) -> int:
        gone = [
            slug
            for slug, marked in self.removed.items()
            if marked <= before and self.kept[slug].source_id == source_id
        ]
        for slug in gone:
            del self.kept[slug]
            del self.removed[slug]
        return len(gone)

    def for_source(self, source_id: str) -> tuple[Deck, ...]:
        return tuple(
            self._read(deck)
            for deck in self.kept.values()
            if deck.source_id == source_id
        )

    def remove_for_source(self, source_id: str) -> None:
        for deck in self.for_source(source_id):
            del self.kept[deck.slug]
            self.removed.pop(deck.slug, None)


@dataclass
class HeldGate:
    """A gate a test opens and closes, so overlapping calls are visible."""

    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    calls: int = 0
    at_once: int = 0
    inside: int = 0
    counting: threading.Lock = field(default_factory=threading.Lock)

    def pass_through(self) -> None:
        with self.counting:
            self.calls += 1
            self.inside += 1
            self.at_once = max(self.at_once, self.inside)
        self.entered.set()
        self.release.wait(PATIENCE.total_seconds())
        with self.counting:
            self.inside -= 1


@dataclass
class HeldDeckFolders(HeldGate):
    """A mirror read a test opens and closes, so overlapping reads are visible.

    Every read waits for the test to release it, and the double counts how many
    were inside at the same time.
    """

    found: tuple[DeckFolder, ...] = ()

    @property
    def reads(self) -> int:
        return self.calls

    def folders(self, source: Source) -> SourcePoll:
        self.pass_through()
        return SourcePoll(folders=self.found, commit=_A_FETCHED_COMMIT, failure=None)

    def forget(self, source: Source) -> PurePosixPath | None:
        del source
        return None

    def forget_all_but(self, sources: Iterable[Source]) -> None:
        del sources


def split_after_terminators(text: str) -> tuple[str, ...]:
    return tuple(part for part in re.split(r"(?<=[.!?])\s+", text) if part)
