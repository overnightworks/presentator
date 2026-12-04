"""The Postgres identity stores: taken names, deleted accounts, and the sign-in lock."""

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, text
from webauth.ports import (
    AccountEvent,
    AccountEventKind,
    AccountKind,
    AuditSink,
    UsernameTakenError,
)

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.identity import StoredAccount
from presentator.adapters.postgres.accounts import PostgresSubjectUserStore
from presentator.adapters.postgres.locks import SIGN_IN_ENTRY_KEY
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.contracts.models import Role, User
from tests.support.postgres import engine_on

_NOON = datetime(2026, 11, 14, 12, 0, 0, 123456, tzinfo=UTC)
_AN_EVENT = AccountEvent(
    kind=AccountEventKind.BACKCHANNEL_LOGOUT, actor_id=None, subject_id="subject-1"
)
_TRY_SIGN_IN_LOCK = text("SELECT pg_try_advisory_xact_lock(:key)")
# pg_locks spans the server, where other tests wait on locks in databases of
# their own; a one-integer lock shows its key as classid and objid, objsubid 1.
_AWAITED_SIGN_IN_LOCKS = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
    " AND database = (SELECT oid FROM pg_database"
    " WHERE datname = current_database())"
    " AND objsubid = 1"
    " AND (classid::bigint << 32) | objid::bigint = :key"
)
_PATIENCE_SECONDS = 10


class _RefusedError(Exception):
    pass


def _postgres_writes(stores: _Stores, sink: AuditSink) -> PostgresIdentityWrites:
    return PostgresIdentityWrites(stores.writes.engine, sink)


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[AccountEvent] = []

    def account_event(self, event: AccountEvent) -> None:
        self.events.append(event)


class _LockProbingSink(_RecordingSink):
    """Records, for each event, whether another connection could take the lock."""

    def __init__(self, other_engine: Engine) -> None:
        super().__init__()
        self.other_engine = other_engine
        self.lock_free_when_delivered: list[bool] = []

    def account_event(self, event: AccountEvent) -> None:
        super().account_event(event)
        self.lock_free_when_delivered.append(_sign_in_lock_is_free(self.other_engine))


def _sign_in_lock_is_free(other_engine: Engine) -> bool:
    with other_engine.begin() as other_connection:
        return bool(
            other_connection.execute(
                _TRY_SIGN_IN_LOCK, {"key": SIGN_IN_ENTRY_KEY}
            ).scalar_one()
        )


@dataclass(frozen=True, slots=True)
class _Stores:
    """The stores over a database of this test's own."""

    accounts: PostgresSubjectUserStore
    sessions: PostgresSessions
    writes: PostgresIdentityWrites


def _postgres_stores(database_url: str) -> Iterator[_Stores]:
    engine = engine_on(database_url)
    try:
        yield _Stores(
            accounts=PostgresSubjectUserStore(engine),
            sessions=PostgresSessions(engine),
            writes=PostgresIdentityWrites(engine, LoggingAuditSink()),
        )
    finally:
        engine.dispose()


@pytest.fixture
def stores(database_url: str) -> Iterator[_Stores]:
    yield from _postgres_stores(database_url)


def test_a_taken_username_is_refused_and_the_entry_stays_usable(
    stores: _Stores,
) -> None:
    stores.accounts.create_for_subject(
        "holder", "taken-name", Role.USER.value, AccountKind.PERSON
    )

    with stores.writes() as entry:
        with pytest.raises(UsernameTakenError):
            entry.accounts.create_for_subject(
                "latecomer", "taken-name", Role.USER.value, AccountKind.PERSON
            )
        entry.accounts.create_for_subject(
            "latecomer", "free-name", Role.USER.value, AccountKind.PERSON
        )

    assert stores.accounts.get("latecomer") is not None
    assert stores.writes.get("holder") is not None


@pytest.mark.parametrize(
    ("asked", "answered"),
    [
        ("anna", "id-of-anna"),
        ("Anna", None),
        ("nobody", None),
        ("a-gateway-agent", None),
    ],
    ids=["a person", "another case", "an unknown name", "an agent"],
)
def test_only_a_person_answers_to_the_username_it_signs_in_under(
    stores: _Stores, asked: str, answered: str | None
) -> None:
    stores.accounts.create_for_subject(
        "id-of-anna", "anna", Role.USER.value, AccountKind.PERSON
    )
    stores.accounts.create_for_subject(
        "id-of-agent", "a-gateway-agent", Role.USER.value, AccountKind.AGENT
    )

    assert stores.writes.person_id_named(asked) == answered


def test_a_subject_that_exists_is_not_reported_as_a_taken_username(
    stores: _Stores,
) -> None:
    stores.accounts.create_for_subject(
        "holder", "name", Role.USER.value, AccountKind.PERSON
    )

    with pytest.raises(Exception) as refused:  # noqa: PT011 - the store's own error type is the adapter's
        stores.accounts.create_for_subject(
            "holder", "name", Role.USER.value, AccountKind.PERSON
        )

    assert not isinstance(refused.value, UsernameTakenError)


def test_deleting_an_account_ends_its_sessions_and_leaves_the_others(
    stores: _Stores,
) -> None:
    """PE-1: the account and its sessions go; another account stays untouched."""
    created: dict[str, StoredAccount] = {}
    for subject in ("leaver", "stayer"):
        created[subject] = stores.accounts.create_for_subject(
            subject, subject, Role.USER.value, AccountKind.PERSON
        )
        stores.sessions.create(
            subject,
            session_id=f"{subject}-session",
            now=_NOON,
            expires_at=_NOON + timedelta(hours=1),
            refresh_token=None,
            id_token=None,
            account_language=None,
        )

    stores.writes.delete_account("leaver")

    assert stores.writes.get("leaver") is None
    assert stores.sessions.load("leaver-session") is None
    assert stores.writes.get("stayer") == User(
        id=created["stayer"].id, username="stayer", role=Role.USER
    )
    assert stores.sessions.load("stayer-session") is not None


def _until_the_sign_in_lock_is_awaited(other_engine: Engine) -> None:
    deadline = time.monotonic() + _PATIENCE_SECONDS
    with other_engine.connect() as connection:
        while not connection.execute(
            _AWAITED_SIGN_IN_LOCKS, {"key": SIGN_IN_ENTRY_KEY}
        ).scalar_one():
            assert time.monotonic() < deadline, "nobody waits for the sign-in lock"
            connection.rollback()


def test_deleting_an_account_cannot_split_a_sign_in_that_has_read_the_account(
    stores: _Stores, database_url: str
) -> None:
    """PE-1: an in-flight code exchange leaves no session of a gone account."""
    stores.accounts.create_for_subject(
        "leaver", "leaver", Role.USER.value, AccountKind.PERSON
    )
    deletion = threading.Thread(target=stores.writes.delete_account, args=("leaver",))
    other_engine = engine_on(database_url)
    try:
        with stores.writes() as entry:
            assert entry.accounts.get("leaver") is not None
            deletion.start()
            _until_the_sign_in_lock_is_awaited(other_engine)
            entry.sessions.create(
                "leaver",
                session_id="leaver-session",
                now=_NOON,
                expires_at=_NOON + timedelta(hours=1),
                refresh_token=None,
                id_token=None,
                account_language=None,
            )
    finally:
        deletion.join(timeout=_PATIENCE_SECONDS)
        other_engine.dispose()

    assert stores.writes.get("leaver") is None
    assert stores.sessions.load("leaver-session") is None


def test_an_entry_still_holds_the_sign_in_lock_while_its_events_reach_the_sink(
    stores: _Stores, database_url: str
) -> None:
    other_engine = engine_on(database_url)
    sink = _LockProbingSink(other_engine)
    writes = _postgres_writes(stores, sink)
    try:
        with writes() as entry:
            entry.audit.account_event(_AN_EVENT)
    finally:
        other_engine.dispose()

    assert sink.events == [_AN_EVENT]
    assert sink.lock_free_when_delivered == [False]


def _enter_and_raise(writes: PostgresIdentityWrites) -> None:
    with writes() as entry:
        entry.accounts.create_for_subject(
            "rolled-back", "rolled-back", Role.USER.value, AccountKind.PERSON
        )
        entry.sessions.create(
            "rolled-back",
            session_id="rolled-back-session",
            now=_NOON,
            expires_at=_NOON + timedelta(hours=1),
            refresh_token=None,
            id_token=None,
            account_language=None,
        )
        entry.audit.account_event(_AN_EVENT)
        raise _RefusedError


def test_an_entry_that_raises_rolls_back_drops_its_events_and_frees_the_lock(
    stores: _Stores, database_url: str
) -> None:
    sink = _RecordingSink()
    writes = _postgres_writes(stores, sink)

    with pytest.raises(_RefusedError):
        _enter_and_raise(writes)

    assert writes.get("rolled-back") is None
    assert stores.sessions.load("rolled-back-session") is None
    assert sink.events == []
    other_engine = engine_on(database_url)
    try:
        assert _sign_in_lock_is_free(other_engine)
    finally:
        other_engine.dispose()


def test_asking_for_an_unknown_account_creates_none(stores: _Stores) -> None:
    assert stores.writes.get("nobody-at-all") is None
    with stores.writes.engine.connect() as connection:
        found = connection.execute(
            text("SELECT id FROM users WHERE id = :id"), {"id": "nobody-at-all"}
        )
        assert found.all() == []
