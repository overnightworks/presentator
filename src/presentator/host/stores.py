"""The Postgres stores this instance opens, and the Redis that readiness shares.

Composition only: it names the adapter behind each store port, as the composition
root does.
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.identity import TokenIdentifierFactory
from presentator.adapters.postgres.deck_store import PostgresDeckStore
from presentator.adapters.postgres.engine import create_database_engine
from presentator.adapters.postgres.host_keys import PostgresHostKeyPins
from presentator.adapters.postgres.key_drafts import PostgresSourceKeyDrafts
from presentator.adapters.postgres.migrate import (
    RefusalReason,
    database_is_ready,
    migration_history,
    serving_refusal,
)
from presentator.adapters.postgres.preferences import (
    PostgresInstanceSettingsStore,
    PostgresPersonPreferencesStore,
)
from presentator.adapters.postgres.refresh_owner import PostgresRefreshOwnership
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.adapters.postgres.source_runs import PostgresSourceRunStore
from presentator.adapters.postgres.sources import (
    PostgresSourceCredentials,
    PostgresSourceStore,
)
from presentator.adapters.secrets import secret_box
from presentator.adapters.shared_redis import SharedRedis
from presentator.api.health import Readiness
from presentator.contracts.decks import ToolchainIdentity
from presentator.host.config import Settings
from presentator.host.deck_toolchain import build_bound_of
from presentator.host.store_connection import (
    StoreFailure,
    StoreKind,
    timed_connection,
)
from presentator.ports.decks import (
    DeckStore,
    DeployKeyDrafts,
    RefreshOwnership,
    SourceRuns,
    SourceStore,
)
from presentator.ports.preferences import (
    InstanceSettingsStore,
    PersonPreferencesStore,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Stores:
    """The adapter behind every store port, all of one database."""

    sources: SourceStore
    key_drafts: DeployKeyDrafts
    deck_store: DeckStore
    source_runs: SourceRuns
    refresh_ownership: RefreshOwnership
    credentials: PostgresSourceCredentials
    host_keys: PostgresHostKeyPins
    sessions: PostgresSessions
    identity_writes: PostgresIdentityWrites
    instance_settings: InstanceSettingsStore
    person_preferences: PersonPreferencesStore
    readiness: Readiness
    close: Callable[[], None]


def open_stores(
    settings: Settings,
    migrations_directory: Path,
    toolchain: ToolchainIdentity,
    redis: SharedRedis,
) -> Stores:
    """The stores, ready only while Redis answers too and closed with its client."""
    return _with_redis(_stores(settings, migrations_directory, toolchain), redis)


def _with_redis(stores: Stores, redis: SharedRedis) -> Stores:
    """The stores, ready only while Redis answers too and closed with its client."""
    database_ready = stores.readiness

    def ready() -> bool:
        return database_ready() and redis.is_ready()

    return copy.replace(
        stores,
        readiness=ready,
        close=partial(_closed_in_turn, stores.close, redis.close),
    )


def _stores(
    settings: Settings, migrations_directory: Path, toolchain: ToolchainIdentity
) -> Stores:
    """The stores over the one engine this process opens; serve creates no table.

    Every statement on that engine ends within the settings' statement timeout;
    every wait for the refresh, within the build bound.
    """
    # One box for both directions: what the store writes down is what the
    # resolver opens at the pull, and neither picks its own key.
    box = secret_box(settings.secret_key.get_secret_value())
    identifiers = TokenIdentifierFactory()
    statement_timeout = timedelta(seconds=settings.database_statement_timeout_seconds)
    history = migration_history(migrations_directory)
    database = settings.postgres
    engine = create_database_engine(
        database.url, database.password, statement_timeout=statement_timeout
    )
    with timed_connection(StoreKind.POSTGRES) as step:
        refusal = serving_refusal(engine, history)
        if refusal is not None:
            if refusal.reason is RefusalReason.NOT_ANSWERING:
                step.fail(StoreFailure.NOT_ANSWERING)
            else:
                step.refuse(refusal.reason)
    if refusal is not None:
        engine.dispose()
        raise refusal
    ownership = PostgresRefreshOwnership(
        engine,
        toolchain=toolchain,
        lock_timeout=build_bound_of(settings),
        statement_timeout=statement_timeout,
    )
    return Stores(
        sources=PostgresSourceStore(
            engine=engine, identifiers=identifiers, box=box, fence=ownership
        ),
        key_drafts=PostgresSourceKeyDrafts(
            engine=engine, identifiers=identifiers, box=box
        ),
        deck_store=PostgresDeckStore(engine=engine, fence=ownership),
        source_runs=PostgresSourceRunStore(engine=engine, fence=ownership),
        refresh_ownership=ownership,
        credentials=PostgresSourceCredentials(engine=engine, box=box),
        host_keys=PostgresHostKeyPins(engine=engine),
        sessions=PostgresSessions(engine),
        identity_writes=PostgresIdentityWrites(engine, LoggingAuditSink()),
        instance_settings=PostgresInstanceSettingsStore(engine),
        person_preferences=PostgresPersonPreferencesStore(engine),
        readiness=partial(database_is_ready, engine, history),
        close=partial(_closed_in_turn, ownership.close, engine.dispose),
    )


def _closed_in_turn(first: Callable[[], None], then: Callable[[], None]) -> None:
    """Close the first, and the then even where the first fails."""
    try:
        first()
    finally:
        then()
