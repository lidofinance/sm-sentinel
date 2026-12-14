"""Runtime-owned async database and explicit transaction boundaries."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, event, inspect
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from sentinel.module_types import ModuleType

# Leave room for non-list parameters even on builds with a 999 variable limit.
SQL_CHUNK = 900
MIGRATIONS_PATH = Path(__file__).resolve().parents[1] / "migrations"


class RuntimeIdentityMismatch(RuntimeError):
    """Stored state belongs to another installation or requires explicit adoption."""


@dataclass(frozen=True, slots=True)
class RuntimeIdentity:
    chain_id: int
    module_address: str
    module_type: ModuleType

    def __post_init__(self) -> None:
        if isinstance(self.chain_id, bool) or self.chain_id <= 0 or not self.module_address:
            raise ValueError("Invalid chain or module identity")
        object.__setattr__(self, "module_address", self.module_address.lower())


def configure_sqlite(engine: AsyncEngine) -> None:
    """Explicit BEGIN works across Python 3.11+ and includes DDL/savepoints."""

    @event.listens_for(engine.sync_engine, "connect")
    def connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.execute("PRAGMA foreign_keys=ON")
        # Keep sorter spills, statement journals, and temp tables in memory: containers may run
        # with a read-only root and no writable /tmp. The database and WAL stay on disk.
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def begin(connection: Connection) -> None:
        # Acquire the writer reservation BEFORE any quota/dedup reads.
        mode = (
            "BEGIN IMMEDIATE" if connection.get_execution_options().get("sqlite_write") else "BEGIN"
        )
        connection.exec_driver_sql(mode)


def upgrade_schema(connection: Connection, identity: RuntimeIdentity, bot_id: int) -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_PATH))
    config.attributes.update(connection=connection, identity=identity, bot_id=bot_id)
    command.upgrade(config, "head")


class SentinelDatabase:
    def __init__(self, path: Path, identity: RuntimeIdentity) -> None:
        self.path = path
        self.identity = identity
        self._engine: AsyncEngine | None = None
        self._sessions: async_sessionmaker[AsyncSession] | None = None

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("Sentinel database is not open")
        return self._engine

    async def open(self, bot_id: int) -> None:
        """Check the existing owner before running transactional schema and data upgrades."""
        if self._engine is not None:
            raise RuntimeError("Sentinel database is already open")
        if type(bot_id) is not int or bot_id <= 0:
            raise ValueError("Expected a positive Telegram bot ID")
        self._engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(self.path)),
            connect_args={"timeout": 5},
        )
        configure_sqlite(self.engine)
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        try:
            async with self.transaction() as session:
                connection = await session.connection()
                await connection.run_sync(self._check_identity, bot_id)
                await connection.run_sync(upgrade_schema, self.identity, bot_id)
        except BaseException:
            await self.close()
            raise

    def _check_identity(self, connection: Connection, bot_id: int) -> None:
        tables = inspect(connection).get_table_names()
        if "runtime_identity" not in tables:
            if tables:
                raise RuntimeIdentityMismatch("Sentinel database has no runtime identity")
            return
        # Read the pre-migration schema. Older revisions have no bot_id column.
        row = (
            connection.exec_driver_sql("SELECT * FROM runtime_identity WHERE id = 1")
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or row["chain_id"] != str(self.identity.chain_id)
            or row["module_address"] != self.identity.module_address
            or row["module_type"] != self.identity.module_type.value
        ):
            raise RuntimeIdentityMismatch("Sentinel database belongs to another runtime")
        if "bot_id" in row and row["bot_id"] != bot_id:
            raise RuntimeIdentityMismatch("Sentinel database belongs to another Telegram bot")

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """One session per operation/task; close read transactions before external I/O."""
        if self._sessions is None:
            raise RuntimeError("Sentinel database is not open")
        async with self._sessions() as session:
            yield session

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """Pass this session to every participating repository for one atomic write.

        Use session.begin_nested() explicitly for a recoverable inner savepoint.
        Never perform Telegram/RPC calls while holding the transaction.
        """
        async with self.session() as session, session.begin():
            options: dict[str, object] = {"sqlite_write": True}
            await session.connection(execution_options=options)
            yield session

    async def close(self) -> None:
        self._sessions = None
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
