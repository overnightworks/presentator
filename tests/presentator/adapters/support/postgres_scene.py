"""The sign-in scene over the Postgres identity stores and the real agent front."""

from sqlalchemy import Engine, text
from webauth.ports import AuditSink

from presentator.adapters.postgres.accounts import PostgresSubjectUserStore
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from tests.support.instance_settings import an_agent_front
from tests.support.scene_stores import SceneStores, StoredTable, StoresBuild
from tests.support.sign_in_scene import A_PLAIN_SCENE, Scene, SceneWiring, a_scene

_COUNTS = {
    "users": text("SELECT count(*) FROM users"),
    "sessions": text("SELECT count(*) FROM sessions"),
}


class PostgresRows:
    """The rows of the identity tables, read as the database holds them."""

    def __init__(self, engine: Engine) -> None:
        """Read the tables the engine reaches."""
        self._engine = engine

    def stored_sessions(self) -> dict[str, str | None]:
        """The refresh token of every session row by its stored key."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                text("SELECT id_hash, refresh_token FROM sessions")
            )
            return {row.id_hash: row.refresh_token for row in rows}

    def refresh_tokens(self) -> list[str | None]:
        return list(self.stored_sessions().values())

    def id_tokens(self) -> list[str | None]:
        """The ID token of every session row, as the row holds it."""
        with self._engine.connect() as connection:
            return list(
                connection.execute(text("SELECT id_token FROM sessions")).scalars()
            )

    def count(self, table: StoredTable) -> int:
        with self._engine.connect() as connection:
            return int(connection.execute(_COUNTS[table]).scalar_one())


def postgres_stores(engine: Engine) -> StoresBuild:
    def build(audit: AuditSink) -> SceneStores:
        return SceneStores(
            users=PostgresSubjectUserStore(engine),
            sessions=PostgresSessions(engine),
            transaction=PostgresIdentityWrites(engine, audit),
            rows=PostgresRows(engine),
            agent=an_agent_front(),
        )

    return build


def a_postgres_scene(engine: Engine, wiring: SceneWiring = A_PLAIN_SCENE) -> Scene:
    """The scene whose stores are the database's, behind the host's real agent front."""
    return a_scene(wiring, stores=postgres_stores(engine))
