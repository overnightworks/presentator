"""The identity stores a sign-in scene runs over, and the in-memory build of them."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, override

from pydantic import SecretStr
from webauth.ports import (
    AccountKind,
    AccountTheme,
    AuditSink,
    SessionRecordStore,
    SignInTransaction,
    SubjectUserStore,
)
from webauth.testing.single_process_stores import (
    SingleProcessAccountStore,
    SingleProcessSessionStore,
    SingleProcessSignInTransaction,
    StoredAccount,
    StoredSession,
)

from presentator.api.auth import AgentFront
from tests.support.lobby import A_PLAIN_AGENT_FRONT

type StoredTable = Literal["users", "sessions"]


class StoredRows(Protocol):
    """What the stores hold, read back for a test to assert on."""

    def count(self, table: StoredTable) -> int: ...

    def refresh_tokens(self) -> list[str | None]:
        """The refresh token of every session, as it is stored."""
        ...

    def id_tokens(self) -> list[str | None]:
        """The ID token of every session, as it is stored."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SceneStores:
    """The stores, the sign-in transaction over them and the agent front of a scene."""

    users: SubjectUserStore
    sessions: SessionRecordStore
    transaction: SignInTransaction
    rows: StoredRows
    agent: AgentFront


type StoresBuild = Callable[[AuditSink], SceneStores]
"""A build of the stores over the sink their sign-in entries flush audit events to."""


class _RememberingAccounts(SingleProcessAccountStore):
    """The accounts, remembering every subject one was made for."""

    def __init__(self) -> None:
        super().__init__()
        self.subjects: dict[str, None] = {}

    @override
    def create_for_subject(
        self, subject: str, username: str, role: str, kind: AccountKind
    ) -> StoredAccount:
        self.subjects[subject] = None
        return super().create_for_subject(subject, username, role, kind)


class _RememberingSessions(SingleProcessSessionStore):
    """The sessions, remembering every id one was made under."""

    def __init__(self, accounts: SingleProcessAccountStore) -> None:
        super().__init__(accounts)
        self.session_ids: dict[str, None] = {}

    @override
    def create(
        self,
        user_id: str,
        *,
        session_id: str,
        now: datetime,
        expires_at: datetime,
        refresh_token: SecretStr | None,
        id_token: SecretStr | None,
        account_language: str | None,
        account_theme: AccountTheme | None,
    ) -> StoredSession:
        self.session_ids[session_id] = None
        return super().create(
            user_id,
            session_id=session_id,
            now=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
            account_theme=account_theme,
        )


def revealed(token: SecretStr | None) -> str | None:
    return None if token is None else token.get_secret_value()


@dataclass(frozen=True, slots=True)
class InMemoryRows:
    """The rows read back through the stores' ports, over what they were made for."""

    accounts: _RememberingAccounts
    sessions: _RememberingSessions

    def held_sessions(self) -> list[StoredSession]:
        """Every session the stores still hold."""
        loaded = (
            self.sessions.load(session_id) for session_id in self.sessions.session_ids
        )
        return [session for session in loaded if session is not None]

    def held_accounts(self) -> list[StoredAccount]:
        """Every account the stores still hold."""
        made = (self.accounts.get(subject) for subject in self.accounts.subjects)
        return [account for account in made if account is not None]

    def count(self, table: StoredTable) -> int:
        if table == "users":
            return len(self.held_accounts())
        return len(self.held_sessions())

    def refresh_tokens(self) -> list[str | None]:
        return [revealed(session.refresh_token) for session in self.held_sessions()]

    def id_tokens(self) -> list[str | None]:
        return [revealed(session.id_token) for session in self.held_sessions()]


@dataclass(frozen=True, slots=True)
class InMemoryStores:
    """The stores of one process, and the rows held in them read back."""

    stores: SceneStores
    rows: InMemoryRows


def held_in_memory(audit: AuditSink) -> InMemoryStores:
    """The stores of one process; a sign-in entry rolls back and defers its audit."""
    accounts = _RememberingAccounts()
    sessions = _RememberingSessions(accounts)
    rows = InMemoryRows(accounts, sessions)
    return InMemoryStores(
        stores=SceneStores(
            users=accounts,
            sessions=sessions,
            transaction=SingleProcessSignInTransaction(sessions, audit=audit),
            rows=rows,
            agent=A_PLAIN_AGENT_FRONT,
        ),
        rows=rows,
    )


def in_memory_stores(audit: AuditSink) -> SceneStores:
    """The stores of one process, as a scene runs over them."""
    return held_in_memory(audit).stores
