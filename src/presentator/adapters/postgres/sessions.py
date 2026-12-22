"""The sessions of this product on Postgres, stored through webauth's extra."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import override

from pydantic import SecretStr
from sqlalchemy import Connection, Engine
from webauth.ports import (
    AccountTheme,
    SessionRecord,
    SessionRecordStore,
    SessionSummary,
)
from webauth.postgres import (
    PostgresSessionStore,
    database_errors_as_store_errors,
    delete_expired,
)

from presentator.adapters.postgres.accounts import PostgresSubjectUserStore
from presentator.adapters.postgres.session_schema import SESSIONS


@dataclass(frozen=True, slots=True)
class PostgresSessions(SessionRecordStore):
    """The `sessions` table behind webauth's `SessionRecordStore` and the records.

    Every call is one transaction of its own, which the extra's store runs on.
    A database failure raises the extra's `SessionStoreError`, an unreachable
    database its `StoreUnavailableError`, which webauth answers 503. Instants are
    `timestamptz`, read and written as aware datetimes. The refresh token and
    the ID token sit in plain text in the session's row and leave with it; the
    row holds the SHA-256 digest of the session's id, never the id.
    """

    engine: Engine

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
    ) -> SessionRecord:
        """Open the session `session_id`, created at `now`, until `expires_at`."""
        with self._store() as store:
            return store.create(
                user_id,
                session_id=session_id,
                now=now,
                expires_at=expires_at,
                refresh_token=refresh_token,
                id_token=id_token,
                account_language=account_language,
                account_theme=account_theme,
            )

    def load(self, session_id: str) -> SessionRecord | None:
        """Read the row a cookie points at with its account; no account, no session."""
        with self._store() as store:
            return store.load(session_id)

    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        """Renew the row only while it still stands; a deleted session stays gone."""
        with self._store() as store:
            return store.touch(session_id, expires_at=expires_at)

    def replace_refresh_token(
        self,
        session_id: str,
        *,
        refresh_token: SecretStr,
    ) -> bool:
        """Replace the token only while the row stands; a deleted session stays gone."""
        with self._store() as store:
            return store.replace_refresh_token(session_id, refresh_token=refresh_token)

    def replace_account_theme(
        self,
        session_id: str,
        *,
        account_theme: AccountTheme | None,
    ) -> bool:
        """Replace the theme only while the row stands; a deleted session stays gone."""
        with self._store() as store:
            return store.replace_account_theme(session_id, account_theme=account_theme)

    def delete(self, session_id: str) -> None:
        """Delete the row, so logging out cannot be undone with the old cookie."""
        with self._store() as store:
            store.delete(session_id)

    def delete_for_user(self, user_id: str) -> int:
        """End every session of one account."""
        with self._store() as store:
            return store.delete_for_user(user_id)

    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        """What each session of one account says about itself, oldest first."""
        with self._store() as store:
            return store.summaries_for_user(user_id)

    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        """End all but the `keep_newest` newest sessions by creation."""
        with self._store() as store:
            store.prune_overflow(user_id, keep_newest)

    def delete_expired(self, at: datetime) -> int:
        """Delete every session that ended before `at`, read in whole seconds."""
        with self._connection() as connection:
            return delete_expired(connection, SESSIONS, at)

    @contextmanager
    def _connection(self) -> Generator[Connection]:
        with database_errors_as_store_errors(), self.engine.begin() as connection:
            yield connection

    @contextmanager
    def _store(self) -> Generator[PostgresSessionStore]:
        with self._connection() as connection:
            yield PostgresSessionStore(
                connection,
                PostgresSubjectUserStore(self.engine, connection),
                SESSIONS,
            )
