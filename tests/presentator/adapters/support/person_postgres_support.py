"""Two people's rows over real Postgres and real mirror and build directories."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

from pydantic import SecretStr
from sqlalchemy import (
    Connection,
    Engine,
    Text,
    any_,
    cast,
    column,
    func,
    literal,
    select,
    text,
)
from sqlalchemy import table as sql_table
from sqlalchemy.dialects.postgresql import ARRAY

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.build_cache import BuildCache
from presentator.adapters.builds import HostToolchain, SlidevBuilds
from presentator.adapters.decks import MirroredDeckFolders, SourceMirrors
from presentator.adapters.identity import TokenIdentifierFactory
from presentator.adapters.postgres.deck_store import PostgresDeckStore
from presentator.adapters.postgres.preferences import PostgresPersonPreferencesStore
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.adapters.postgres.source_runs import PostgresSourceRunStore
from presentator.adapters.postgres.sources import PostgresSourceStore
from presentator.adapters.secrets import TokenWebhookSecrets, secret_box
from presentator.application.people import People
from presentator.contracts.decks import (
    Build,
    BuildRun,
    Deck,
    Source,
    SourceRun,
    SourceRunOutcome,
    SourceWrite,
    run_name_holding,
)
from presentator.contracts.models import Role, User
from presentator.contracts.preferences import PersonPreferences, ThemeChoice
from presentator.ports.decks import DeployKeyDrafts
from tests.presentator.adapters.support.credentials_support import OpenCredentials
from tests.presentator.adapters.support.key_draft_support import (
    INSTANCE_KEY,
    a_key_drafts_store,
)
from tests.presentator.application.support.build_runner_fake import (
    THE_TOOLCHAIN,
    FakeToolchainThemes,
)
from tests.presentator.application.support.fakes import (
    FakeConnectionChecker,
    FakePersonDirectory,
    FrozenClock,
)
from tests.presentator.application.support.refresh_ownership_fake import (
    FakeRefreshOwnership,
)
from tests.support.deck_owners import DeckOwners, DeckPorts, deck_owners_over
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.mirror_support import PinsInMemory
from tests.support.people import a_session_id, seed_user
from tests.support.postgres import NO_FENCE, engine_on
from tests.support.run_objects import A_CACHE_BOUND, DirectoryRunObjects

_ACCOUNTS = "users"
_NOW = datetime(2026, 1, 15, 9, tzinfo=UTC)
THE_PERSON = User(id="the-person", username="pia", role=Role.ADMIN)
ANOTHER = User(id="another-person", username="ben", role=Role.USER)
_A_BOUND = timedelta(seconds=30)
WHAT_THE_GIT_HOST_EXPECTS = "the read-only words only this test made up"
_COMMIT = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"


@dataclass
class PostgresInstance:
    """A Postgres database and the directories beside it, holding two people's rows."""

    engine: Engine

    mirrors: SourceMirrors
    builds: Path
    decks: DeckOwners
    people: People
    kept_by: dict[str, tuple[Source, Path, Path]]
    store: DirectoryRunObjects

    def mirror_of(self, owner: User) -> Path:
        return self.kept_by[owner.id][1]

    def build_of(self, owner: User) -> Path:
        return self.kept_by[owner.id][2]

    def stored(self, owner: User) -> bool:
        """Whether the store still holds the run of that person's build."""
        names = self.store.names()
        assert names is not None
        return run_name_holding(self.build_of(owner)) in names


@dataclass(frozen=True)
class Stores:
    """Every store two people's rows are written through and erased from."""

    seed_user: Callable[[User], None]
    sources: PostgresSourceStore
    decks: PostgresDeckStore
    runs: PostgresSourceRunStore
    key_drafts: DeployKeyDrafts
    accounts: PostgresIdentityWrites
    sessions: PostgresSessions
    preferences: PostgresPersonPreferencesStore


def _seed_person(
    person: User,
    stores: Stores,
    mirrors: SourceMirrors,
    builds: Path,
) -> tuple[Source, Path, Path]:
    stores.seed_user(person)
    stores.sessions.create(
        person.id,
        session_id=a_session_id(),
        now=_NOW,
        expires_at=_NOW + timedelta(hours=1),
        refresh_token=SecretStr("a-refresh-token"),
        id_token=SecretStr("an-id-token"),
        account_language=None,
        account_theme=None,
    )
    stores.preferences.write(person.id, PersonPreferences(theme=ThemeChoice.DARK))
    stores.key_drafts.mint(person.id, at=_NOW)
    source = stores.sources.add(
        SourceWrite(
            name=f"{person.username}-decks",
            url=f"git@example.invalid:{person.username}.git",
            ref="main",
            owner_id=person.id,
            access_secret=WHAT_THE_GIT_HOST_EXPECTS,
            hook_secret_hash=b"\x11" * 32,
            public_key=None,
        ),
    )
    assert source is not None
    mirror_directory = mirrors.of(source)
    assert mirror_directory is not None
    mirror = mirror_directory.directory
    mirror.mkdir(parents=True)
    (mirror / "HEAD").write_text("ref: refs/heads/main")
    build = builds / f"{person.username}-run" / "out" / "talk"
    build.mkdir(parents=True)
    (build / "index.html").write_text("a talk")
    (build.parent / "deck.pdf").write_bytes(b"%PDF-1.7")
    _seed_deck(stores, person, source, build)
    return source, mirror, build


def _seed_deck(stores: Stores, person: User, source: Source, build: Path) -> None:
    slug = f"{person.username}-talk"
    assert stores.decks.put(
        Deck(
            slug=slug,
            title="A talk",
            changed_at=_NOW,
            owner_id=person.id,
            source_id=source.id,
            commit=_COMMIT,
            build=None,
            attempt=None,
        ),
    )
    stores.decks.put_build(
        slug,
        Build(
            run=BuildRun(run_name_holding(build)),
            commit=_COMMIT,
            built_at=_NOW,
            toolchain=None,
        ),
    )
    stores.runs.record(
        SourceRun(
            source_id=source.id,
            at=_NOW,
            outcome=SourceRunOutcome.SUCCESS,
            commit=_COMMIT,
            reason=None,
        ),
    )


def _decks_application(
    stores: Stores,
    mirrors: SourceMirrors,
    cache: BuildCache,
    tmp_path: Path,
) -> DeckOwners:
    return deck_owners_over(
        DeckPorts(
            sources=stores.sources,
            key_drafts=stores.key_drafts,
            members=FakePersonDirectory(),
            folders=MirroredDeckFolders(mirrors=mirrors),
            store=stores.decks,
            builder=SlidevBuilds(
                cache=cache,
                identity=THE_TOOLCHAIN,
                toolchain=HostToolchain(project=tmp_path, bound=_A_BOUND),
                mirrors=mirrors,
                output_megabytes=1,
            ),
            source_runs=stores.runs,
            checker=FakeConnectionChecker(),
            texts=FakeDeckTexts(),
            toolchain_themes=FakeToolchainThemes(),
            clock=FrozenClock(instant=_NOW),
            ownership=FakeRefreshOwnership(),
            poll_interval=timedelta(0),
            fingerprint_key=b"a fingerprint key of some length",
            webhook_secrets=TokenWebhookSecrets(),
        )
    )


def _instance_with_both_people(
    engine: Engine, stores: Stores, tmp_path: Path
) -> PostgresInstance:
    """Each person has an account, a session, preferences, a draft and a source.

    The source carries a deck with a build, a run, a mirror and a build
    directory on disk, kept in the store.
    """
    mirrors = SourceMirrors(
        directory=tmp_path / "mirrors",
        credentials=OpenCredentials(),
        pull_timeout=_A_BOUND,
        host_keys=PinsInMemory(),
    )
    builds = tmp_path / "builds"
    kept_by = {
        person.id: _seed_person(person, stores, mirrors, builds)
        for person in (THE_PERSON, ANOTHER)
    }
    store = DirectoryRunObjects(tmp_path / "store")
    cache = BuildCache(root=builds, store=store, bound_bytes=A_CACHE_BOUND)
    for _, _, build in kept_by.values():
        assert cache.keep(run_name_holding(build))
    decks = _decks_application(stores, mirrors, cache, tmp_path)
    return PostgresInstance(
        engine=engine,
        mirrors=mirrors,
        builds=builds,
        decks=decks,
        people=People(
            refresh=decks.refresh,
            sources=decks.ports.sources,
            store=decks.ports.store,
            source_runs=decks.ports.source_runs,
            accounts=stores.accounts,
            preferences=stores.preferences,
            key_drafts=stores.key_drafts,
        ),
        kept_by=kept_by,
        store=store,
    )


def _stores_over(engine: Engine) -> Stores:
    return Stores(
        seed_user=partial(seed_user, engine),
        sources=PostgresSourceStore(
            engine=engine,
            identifiers=TokenIdentifierFactory(),
            box=secret_box(INSTANCE_KEY),
            fence=NO_FENCE,
        ),
        decks=PostgresDeckStore(engine=engine, fence=NO_FENCE),
        runs=PostgresSourceRunStore(engine=engine, fence=NO_FENCE),
        key_drafts=a_key_drafts_store(engine),
        accounts=PostgresIdentityWrites(engine, LoggingAuditSink()),
        sessions=PostgresSessions(engine),
        preferences=PostgresPersonPreferencesStore(engine),
    )


@contextmanager
def an_instance_with_both_people_on_postgres(
    tmp_path: Path, database_url: str
) -> Generator[PostgresInstance]:
    """Both people's rows in a migrated database, and the directories beside it."""
    engine = engine_on(database_url)
    try:
        yield _instance_with_both_people(engine, _stores_over(engine), tmp_path)
    finally:
        engine.dispose()


# Finding, by the schema's own foreign keys, every row a person owns.

_FOREIGN_KEYS = text(
    "SELECT child.relname, child_column.attname, parent.relname, parent_column.attname"
    " FROM pg_constraint link"
    " JOIN pg_class child ON child.oid = link.conrelid"
    " JOIN pg_class parent ON parent.oid = link.confrelid"
    " JOIN pg_attribute child_column ON child_column.attrelid = link.conrelid"
    "  AND child_column.attnum = link.conkey[1]"
    " JOIN pg_attribute parent_column ON parent_column.attrelid = link.confrelid"
    "  AND parent_column.attnum = link.confkey[1]"
    " WHERE link.contype = 'f' AND child.relnamespace = 'public'::regnamespace"
)
_PRIMARY_KEYS = text(
    "SELECT class.relname, key_column.attname"
    " FROM pg_constraint key"
    " JOIN pg_class class ON class.oid = key.conrelid"
    " JOIN pg_attribute key_column ON key_column.attrelid = key.conrelid"
    "  AND key_column.attnum = key.conkey[1]"
    " WHERE key.contype = 'p' AND class.relnamespace = 'public'::regnamespace"
)
_COLUMNS_NAMING_AN_ACCOUNT = text(
    "SELECT DISTINCT table_name FROM information_schema.columns"
    " WHERE table_schema = 'public' AND column_name IN ('user_id', 'owner_id')"
)


class ForeignKey(NamedTuple):
    """A single-column reference of one table's column to another table's column."""

    child: str
    column: str
    parent: str
    target: str


def _foreign_keys(connection: Connection) -> list[ForeignKey]:
    return [ForeignKey(*row) for row in connection.execute(_FOREIGN_KEYS)]


def tables_reaching_accounts(connection: Connection) -> set[str]:
    """Every table that references `users`, or names a `user_id` or `owner_id`."""
    references = _foreign_keys(connection)
    reached = {_ACCOUNTS} | {
        name for (name,) in connection.execute(_COLUMNS_NAMING_AN_ACCOUNT)
    }
    grew = True
    while grew:
        grew = False
        for link in references:
            if link.child not in reached and link.parent in reached:
                reached.add(link.child)
                grew = True
    return reached


def owned_row_keys(connection: Connection, person_id: str) -> dict[str, set[str]]:
    """Per table that reaches `users`, the primary keys the person owns.

    Taken before an erasure, these name rows that stay findable after their
    parents are gone, so an orphan is still counted.
    """
    reaching = tables_reaching_accounts(connection)
    keys = dict(connection.execute(_PRIMARY_KEYS).all())
    links = [
        link
        for link in _foreign_keys(connection)
        if link.child in reaching and link.parent in reaching
    ]
    owned: dict[str, set[str]] = {table: set() for table in reaching}
    owned[_ACCOUNTS] = {
        account
        for (account,) in connection.execute(
            text("SELECT id FROM users WHERE id = :person_id"), {"person_id": person_id}
        )
    }
    grew = True
    while grew:
        grew = False
        for link in links:
            found = _following(connection, link, owned[link.parent], keys)
            if not found <= owned[link.child]:
                owned[link.child] |= found
                grew = True
    return owned


def _following(
    connection: Connection,
    link: ForeignKey,
    parent_keys: set[str],
    keys: dict[str, str],
) -> set[str]:
    child = sql_table(link.child, column(keys[link.child]), column(link.column))
    parent = sql_table(link.parent, column(link.target), column(keys[link.parent]))
    parents_of_the_keys = select(cast(parent.c[link.target], Text)).where(
        cast(parent.c[keys[link.parent]], Text)
        == any_(literal(sorted(parent_keys), ARRAY(Text)))
    )
    query = select(cast(child.c[keys[link.child]], Text)).where(
        cast(child.c[link.column], Text).in_(parents_of_the_keys)
    )
    return {found for (found,) in connection.execute(query)}


def rows_still_there(
    connection: Connection, owned: dict[str, set[str]]
) -> dict[str, int]:
    """Per table, how many of the previously owned primary keys still exist."""
    keys = dict(connection.execute(_PRIMARY_KEYS).all())
    return {
        table: connection.execute(
            select(func.count())
            .select_from(sql_table(table, column(keys[table])))
            .where(
                cast(column(keys[table]), Text)
                == any_(literal(sorted(ids), ARRAY(Text)))
            )
        ).scalar_one()
        for table, ids in owned.items()
    }
