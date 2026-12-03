"""In-memory stands-in for the ports, so the use cases run pure."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


from pydantic import SecretStr
from webauth.ports import AccountKind, SessionSummary

from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.decks import (
    RECENT_SOURCE_RUNS,
    Artefacts,
    Build,
    BuildAttempt,
    BuildFailure,
    BuildFailureReason,
    BuildRun,
    ConnectionCheckResult,
    Deck,
    DeckFolder,
    DeployKeyDraft,
    RunLeft,
    Source,
    SourcePoll,
    SourceRun,
    SourceRunFailure,
    SourceWrite,
    ToolchainIdentity,
    ToolchainUnavailable,
    UnplacedBuildError,
)
from presentator.contracts.models import User
from presentator.contracts.people import SessionExport, SessionSecretsHeld
from presentator.contracts.preferences import InstanceSettings, PersonPreferences
from tests.support.people import a_session_id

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


@dataclass
class FakeUserStore:
    """The people who may sign in, keyed by id the way the real table is."""

    users: dict[str, User] = field(default_factory=dict[str, User])

    def get(self, user_id: str) -> User | None:
        return self.users.get(user_id)

    def delete_account(self, user_id: str) -> None:
        self.users.pop(user_id, None)


@dataclass(frozen=True, slots=True)
class FakeAccount:
    """A person's account as `webauth` reads it: the lobby's `User` plus a kind."""

    id: str
    username: str
    role: str
    kind: AccountKind = AccountKind.PERSON

    @classmethod
    def of(cls, user: User) -> FakeAccount:
        return cls(id=user.id, username=user.username, role=user.role.value)


@dataclass(frozen=True, slots=True)
class FakePersonDirectory:
    """Accounts found by username; only a person's answers, as the real table does."""

    accounts: tuple[FakeAccount, ...] = ()

    def person_id_named(self, username: str) -> str | None:
        for account in self.accounts:
            if account.username == username and account.kind is AccountKind.PERSON:
                return account.id
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class FakeSession:
    """One session row, as the fake store keeps it."""

    id: str
    user: FakeAccount
    created_at: datetime
    expires_at: datetime
    refresh_token: SecretStr | None
    id_token: SecretStr | None
    account_language: str | None


@dataclass
class FakeSessionRecordStore:
    """Session rows in a dictionary, joined to the accounts like the real table."""

    users: FakeUserStore
    rows: dict[str, FakeSession] = field(default_factory=dict[str, FakeSession])
    loads: int = 0
    touches: int = 0

    def create(  # noqa: PLR0913 - the webauth port fixes this signature
        self,
        user_id: str,
        *,
        session_id: str,
        now: datetime,
        expires_at: datetime,
        refresh_token: SecretStr | None,
        id_token: SecretStr | None,
        account_language: str | None,
    ) -> FakeSession:
        if session_id in self.rows:
            message = "a session with that id is already stored"
            raise ValueError(message)
        session = FakeSession(
            id=session_id,
            user=FakeAccount.of(self.users.users[user_id]),
            created_at=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
        )
        self.rows[session.id] = session
        return session

    def load(self, session_id: str) -> FakeSession | None:
        self.loads += 1
        session = self.rows.get(session_id)
        account = None if session is None else self.users.get(session.user.id)
        return (
            None
            if session is None or account is None
            else replace(session, user=FakeAccount.of(account))
        )

    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        self.touches += 1
        if session_id not in self.rows:
            return False
        self.rows[session_id] = replace(self.rows[session_id], expires_at=expires_at)
        return True

    def replace_refresh_token(
        self,
        session_id: str,
        *,
        refresh_token: SecretStr,
    ) -> bool:
        if session_id not in self.rows:
            return False
        self.rows[session_id] = replace(
            self.rows[session_id], refresh_token=refresh_token
        )
        return True

    def delete(self, session_id: str) -> None:
        self.rows.pop(session_id, None)

    def delete_for_user(self, user_id: str) -> int:
        owned = [
            session_id
            for session_id, session in self.rows.items()
            if session.user.id == user_id
        ]
        for session_id in owned:
            del self.rows[session_id]
        return len(owned)

    def sessions_of(self, user_id: str) -> tuple[SessionExport, ...]:
        return tuple(
            SessionExport(
                created_at=session.created_at,
                expires_at=session.expires_at,
                account_language=session.account_language,
            )
            for session in self.rows.values()
            if session.user.id == user_id
        )

    def secrets_held(self, user_id: str) -> SessionSecretsHeld:
        owned = [
            session for session in self.rows.values() if session.user.id == user_id
        ]
        return SessionSecretsHeld(
            refresh_tokens=sum(session.refresh_token is not None for session in owned),
            id_tokens=sum(session.id_token is not None for session in owned),
        )

    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        owned = sorted(
            (session for session in self.rows.values() if session.user.id == user_id),
            key=lambda session: (session.created_at, session.id),
        )
        return tuple(
            SessionSummary(
                started_at=session.created_at,
                expires_at=session.expires_at,
                account_language=session.account_language,
                holds_refresh_token=session.refresh_token is not None,
                holds_id_token=session.id_token is not None,
            )
            for session in owned
        )

    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        owned = sorted(
            (session for session in self.rows.values() if session.user.id == user_id),
            key=lambda session: (session.created_at, session.id),
            reverse=True,
        )
        for session in owned[keep_newest:]:
            del self.rows[session.id]


@dataclass(frozen=True)
class FakePeople:
    """Who may sign in and the sessions they hold, over one clock."""

    users: FakeUserStore
    sessions: FakeSessionRecordStore
    clock: FrozenClock

    def open_session_for(
        self, person: User, *, account_language: str | None = None
    ) -> str:
        """Seed the person and one live session of theirs, and return its id."""
        self.users.users[person.id] = person
        now = self.clock.now()
        return self.sessions.create(
            person.id,
            session_id=a_session_id(),
            now=now,
            expires_at=now + SESSION_LIFETIME,
            refresh_token=None,
            id_token=SecretStr("an-id-token"),
            account_language=account_language,
        ).id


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
class HeldDeckFolders:
    """A mirror read a test opens and closes, so overlapping reads are visible.

    Every read waits for the test to release it, and the double counts how many
    were inside at the same time.
    """

    found: tuple[DeckFolder, ...] = ()
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    reads: int = 0
    at_once: int = 0
    inside: int = 0
    counting: threading.Lock = field(default_factory=threading.Lock)

    def folders(self, source: Source) -> SourcePoll:
        self._enter()
        self.entered.set()
        self.release.wait(PATIENCE.total_seconds())
        with self.counting:
            self.inside -= 1
        return SourcePoll(folders=self.found, commit=_A_FETCHED_COMMIT, failure=None)

    def forget(self, source: Source) -> PurePosixPath | None:
        del source
        return None

    def forget_all_but(self, sources: Iterable[Source]) -> None:
        del sources

    def _enter(self) -> None:
        with self.counting:
            self.reads += 1
            self.inside += 1
            self.at_once = max(self.at_once, self.inside)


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
