"""The sessions table is the shape webauth's Postgres extra publishes, and only that."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, Text, literal_column, select, text
from sqlalchemy import table as sql_table
from sqlalchemy.schema import SchemaItem
from webauth.postgres import stored_key

from presentator.adapters.postgres.migrate import migrate
from presentator.adapters.postgres.session_schema import SESSIONS
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.contracts.models import Role, User
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.people import a_session_id, seed_user
from tests.support.postgres import database_at

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 1, 15, 9, tzinfo=UTC)
_THE_PERSON = User(id="the-person", username="pia", role=Role.USER)
_ANOTHER = User(id="another-person", username="ben", role=Role.USER)
_KEPT_TABLES = ("users", "host_key_pins")
_THE_OLD_SHAPE = (
    "INSERT INTO sessions (id, user_id, created_at, expires_at, refresh_token)"
    " VALUES ('old-session-id', 'u1', now(), now() + interval '1 hour', 'rt')"
)
_A_LIVE_SESSION = "the-id-a-cookie-has-held-since-before-the-theme"
_A_LIVE_SESSION_ROW = text(
    "INSERT INTO sessions (id_hash, account_id, created_at, expires_at,"
    " refresh_token, id_token, account_language)"
    " VALUES (:id_hash, 'u1', now(), now() + interval '1 hour', 'rt', 'it', 'de')"
)
_AN_ADA_ROW = "INSERT INTO users (id, username, role) VALUES ('u1', 'ada', 'admin')"


def _only_the_sessions_table(
    item: SchemaItem,
    name: str | None,
    type_: str,
    *_reflected_and_compared: object,
) -> bool:
    if type_ == "table":
        return name == SESSIONS.name
    return getattr(item, "table", SESSIONS).name == SESSIONS.name


@pytest.fixture
def database_before_the_extra() -> Iterator[Engine]:
    """A database one revision before the extra's table, holding a live session."""
    with database_at(
        "0004",
        rows=(
            _AN_ADA_ROW,
            (
                "INSERT INTO host_key_pins (host, public_key)"
                " VALUES ('git.example', 'ssh-ed25519 A')"
            ),
            _THE_OLD_SHAPE,
        ),
    ) as engine:
        yield engine


@pytest.fixture
def database_before_the_theme_column() -> Iterator[Engine]:
    """A database one revision before `account_theme`, holding a live session."""
    with database_at("0006", rows=(_AN_ADA_ROW,)) as engine:
        with engine.begin() as connection:
            connection.execute(
                _A_LIVE_SESSION_ROW, {"id_hash": stored_key(_A_LIVE_SESSION)}
            )
        yield engine


def _rows_of(
    engine: Engine, tables: tuple[str, ...]
) -> dict[str, list[tuple[object, ...]]]:
    with engine.connect() as connection:
        return {
            table: [
                tuple(row)
                for row in connection.execute(
                    select(literal_column("*", Text)).select_from(sql_table(table))
                )
            ]
            for table in tables
        }


def test_the_migrated_sessions_table_equals_the_one_the_extra_publishes(
    engine: Engine,
) -> None:
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection,
            opts={
                "include_object": _only_the_sessions_table,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        difference = compare_metadata(context, SESSIONS.metadata)

    assert difference == []


def test_no_session_row_holds_the_id_of_a_live_cookie(engine: Engine) -> None:
    scene = a_postgres_scene(engine)
    browser = scene.browser()
    scene.sign_in(browser)

    session_id = scene.session_id_of(browser)

    with engine.connect() as connection:
        stored = (
            connection.execute(text("SELECT id_hash FROM sessions")).scalars().all()
        )
    assert stored == [stored_key(session_id)]


def test_migrating_over_live_sessions_ends_every_one_and_keeps_every_other_row(
    database_before_the_extra: Engine,
) -> None:
    kept_before = _rows_of(database_before_the_extra, _KEPT_TABLES)

    migrate(database_before_the_extra)

    assert _rows_of(database_before_the_extra, ("sessions",)) == {"sessions": []}
    assert _rows_of(database_before_the_extra, _KEPT_TABLES) == kept_before


def test_a_session_from_before_the_theme_column_stays_signed_in_with_no_theme(
    database_before_the_theme_column: Engine,
) -> None:
    engine = database_before_the_theme_column
    before = _rows_of(engine, ("sessions",))["sessions"]

    migrate(engine)
    migrated = _rows_of(engine, ("sessions",))
    migrate(engine)

    assert migrated == {"sessions": [(*row, None) for row in before]}
    assert _rows_of(engine, ("sessions",)) == migrated
    record = PostgresSessions(engine).load(_A_LIVE_SESSION)
    assert record is not None
    assert (record.user.id, record.account_theme) == ("u1", None)


def test_removing_a_users_row_takes_its_sessions_and_leaves_another_accounts(
    engine: Engine,
) -> None:
    """PE-1: the sessions go with the person and no other account's do."""
    sessions = PostgresSessions(engine)
    for person in (_THE_PERSON, _ANOTHER):
        seed_user(engine, person)
        sessions.create(
            person.id,
            session_id=a_session_id(),
            now=_NOW,
            expires_at=_NOW + timedelta(hours=1),
            refresh_token=None,
            id_token=None,
            account_language=None,
            account_theme=None,
        )

    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM users WHERE id = :id"), {"id": _THE_PERSON.id}
        )

    assert sessions.summaries_for_user(_THE_PERSON.id) == ()
    assert len(sessions.summaries_for_user(_ANOTHER.id)) == 1
