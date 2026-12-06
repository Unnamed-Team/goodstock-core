from pathlib import Path

from alembic.config import Config as AlembicConfig
from sqlalchemy import Connection, event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from alembic import command


def build_sqlite_async_url(db_target: Path | str) -> str:
    raw = str(db_target)
    if raw == ":memory:":
        return "sqlite+aiosqlite:///:memory:"
    if raw.startswith("sqlite+"):
        return raw
    if raw.startswith("file:"):
        return f"sqlite+aiosqlite:///{raw}"
    return f"sqlite+aiosqlite:///{Path(raw).resolve().as_posix()}"


def _configure_sqlite_connection(dbapi_connection: object, _connection_record: object) -> None:
    execute = getattr(dbapi_connection, "execute", None)
    if callable(execute):
        execute("PRAGMA journal_mode=WAL;")
        execute("PRAGMA synchronous=NORMAL;")
        execute("PRAGMA foreign_keys=ON;")
        execute("PRAGMA busy_timeout=5000;")


def _ensure_legacy_columns(connection: Connection, table_names: set[str]) -> None:
    inspector = inspect(connection)
    if "inventory_state" in table_names:
        inv_cols = {col["name"] for col in inspector.get_columns("inventory_state")}
        if "backroom_stock" not in inv_cols:
            connection.execute(
                text(
                    "ALTER TABLE inventory_state "
                    "ADD COLUMN backroom_stock INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "active_cart_qty" not in inv_cols:
            connection.execute(
                text(
                    "ALTER TABLE inventory_state "
                    "ADD COLUMN active_cart_qty INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "misplaced_qty" not in inv_cols:
            connection.execute(
                text(
                    "ALTER TABLE inventory_state "
                    "ADD COLUMN misplaced_qty INTEGER NOT NULL DEFAULT 0"
                )
            )
    if "pending_removal_lots" in table_names:
        lot_cols = {col["name"] for col in inspector.get_columns("pending_removal_lots")}
        if "cart_id" not in lot_cols:
            connection.execute(text("ALTER TABLE pending_removal_lots ADD COLUMN cart_id TEXT"))
        if "lot_state" not in lot_cols:
            connection.execute(
                text(
                    "ALTER TABLE pending_removal_lots "
                    "ADD COLUMN lot_state TEXT NOT NULL DEFAULT 'IN_CART'"
                )
            )


def _run_migrations_sync(connection: Connection, db_url: str) -> None:
    alembic_dir = Path(__file__).resolve().parents[2] / "alembic"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", db_url)
    cfg.attributes["connection"] = connection

    inspector = inspect(connection)
    table_names = set(inspector.get_table_names())
    if "products" in table_names and "alembic_version" not in table_names:
        _ensure_legacy_columns(connection, table_names)
        command.stamp(cfg, "0001")

    command.upgrade(cfg, "head")


class DatabaseManager:
    def __init__(self, db_path: Path | str) -> None:
        self._db_target: str = str(db_path)
        self._db_url: str = build_sqlite_async_url(db_path)
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is None:
            raise RuntimeError("DatabaseManager is not initialized.")
        return self._session_factory

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("DatabaseManager is not initialized.")
        return self._engine

    async def initialize(self) -> None:
        if self._db_target != ":memory:" and not self._db_target.startswith("file:"):
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)

        if self._db_target == ":memory:":
            engine = create_async_engine(
                self._db_url,
                poolclass=StaticPool,
                connect_args={"check_same_thread": False},
            )
        else:
            engine = create_async_engine(
                self._db_url,
                connect_args={"check_same_thread": False},
            )

        event.listen(engine.sync_engine, "connect", _configure_sqlite_connection)
        self._engine = engine
        self._session_factory = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: _run_migrations_sync(sync_conn, self._db_url))

    def new_session(self) -> AsyncSession:
        return self.session_factory()

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None
