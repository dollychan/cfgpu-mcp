"""TaskRepository — pluggable persistence for task state.

The single source of truth for task records, abstracted so the storage backend
is selected by a URL scheme (see ``create_task_repository``):

- ``sqlite:///path``        → SqliteTaskRepository  (single instance / stdio / CLI)
- ``postgresql://...``      → PostgresTaskRepository (multi-instance HTTP; TODO)

The interface mirrors the free functions in ``client/db.py`` minus the leading
``db`` argument; SqliteTaskRepository simply delegates to them.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from urllib.parse import urlparse

import aiosqlite

from cfgpu_mcp.client import db as db_ops
from cfgpu_mcp.client.migrations import ensure_schema


class TaskRepository(ABC):
    @abstractmethod
    async def insert_task(
        self, task_id: str, adapter_id: str, status: str, payload: dict,
        *, model_used: str | None = None,
    ) -> bool:
        """Insert a task row; return False (writing nothing) if the id already exists.

        The conflict is not an error: with the caller's ``request_id`` as the primary
        key it *is* the duplicate-submission signal, and swallowing it here is what
        keeps a replayed call from being billed twice.
        """

    @abstractmethod
    async def update_task(
        self, task_id: str, status: str, result: dict | None = None, error: str | None = None,
        *, upstream_task_id: str | None = None, payload: dict | None = None,
    ) -> None: ...

    @abstractmethod
    async def get_task(self, task_id: str) -> dict | None:
        """By primary key, falling back to ``upstream_task_id`` on a miss."""

    @abstractmethod
    async def list_running_tasks(self) -> list[dict]: ...

    @abstractmethod
    async def list_stale_tasks(
        self, statuses: tuple[str, ...], updated_before: float, *, limit: int = 100,
    ) -> list[dict]:
        """Rows in one of ``statuses`` untouched since ``updated_before``, oldest first.

        The sweeper's read (``task_sweeper.py``). Bounded by ``limit`` so one pass over a
        large backlog cannot hold a connection for long; the next pass takes the rest.
        """

    @abstractmethod
    async def fail_if_unchanged(
        self, task_id: str, *, status: str, updated_at: float, error: str, payload: dict,
    ) -> bool:
        """Mark the row ``failed`` only if it is still exactly as it was read.

        Compare-and-set on ``(status, updated_at)``: a dispatch that wrote its verdict
        between the sweeper's read and this write wins, and so does another instance's
        sweeper that got there first. Returns whether this call wrote the row.
        """

    @abstractmethod
    async def close(self) -> None: ...


class SqliteTaskRepository(TaskRepository):
    """SQLite-backed repository. Wraps an aiosqlite connection.

    Construct via ``await SqliteTaskRepository.connect(url)`` for production, or
    pass an existing connection directly (tests / in-memory DBs).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._db = conn

    @classmethod
    async def connect(cls, url: str) -> "SqliteTaskRepository":
        # Migrations first: for a file-backed database Alembic owns the schema, and it
        # has to have run before the first statement touches the table. It is a no-op
        # for `:memory:`, which open_db creates at head itself — see client/migrations.
        await ensure_schema(url)
        # open_db normalizes the path (~ expansion, parent mkdir, :memory: passthrough).
        return cls(await db_ops.open_db(_sqlite_path(url)))

    async def insert_task(
        self, task_id: str, adapter_id: str, status: str, payload: dict,
        *, model_used: str | None = None,
    ) -> bool:
        return await db_ops.insert_task(
            self._db, task_id, adapter_id, status, payload, model_used=model_used
        )

    async def update_task(
        self, task_id: str, status: str, result: dict | None = None, error: str | None = None,
        *, upstream_task_id: str | None = None, payload: dict | None = None,
    ) -> None:
        await db_ops.update_task(
            self._db, task_id, status, result=result, error=error,
            upstream_task_id=upstream_task_id, payload=payload,
        )

    async def get_task(self, task_id: str) -> dict | None:
        return await db_ops.get_task(self._db, task_id)

    async def list_stale_tasks(
        self, statuses: tuple[str, ...], updated_before: float, *, limit: int = 100,
    ) -> list[dict]:
        return await db_ops.list_stale_tasks(self._db, statuses, updated_before, limit=limit)

    async def fail_if_unchanged(
        self, task_id: str, *, status: str, updated_at: float, error: str, payload: dict,
    ) -> bool:
        return await db_ops.fail_if_unchanged(
            self._db, task_id, status=status, updated_at=updated_at, error=error, payload=payload,
        )

    async def list_running_tasks(self) -> list[dict]:
        return await db_ops.list_running_tasks(self._db)

    async def close(self) -> None:
        await self._db.close()


def _sqlite_path(url: str) -> str:
    """Extract a filesystem path from a ``sqlite://`` URL.

    ``sqlite:///~/.cfgpu/tasks.db`` → ``~/.cfgpu/tasks.db`` (home-relative)
    ``sqlite:////abs/path``         → ``/abs/path``        (absolute)
    ``sqlite:///:memory:``          → ``:memory:``
    A bare path with no scheme is returned as-is.

    Stripping exactly one leading slash yields the right path for both the
    3-slash (home-relative) and 4-slash (absolute) forms; open_db's expanduser
    handles ``~``.
    """
    if "://" not in url:
        return url
    rest = url[len("sqlite://"):]
    return rest[1:] if rest.startswith("/") else rest


async def create_task_repository(url: str, *, pool_min: int = 1, pool_max: int = 10) -> TaskRepository:
    """Instantiate the repository backend named by the URL scheme.

    ``pool_min`` / ``pool_max`` apply to the Postgres connection pool; SQLite
    ignores them.
    """
    scheme = urlparse(url).scheme or "sqlite"
    if scheme == "sqlite":
        return await SqliteTaskRepository.connect(url)
    if scheme.startswith("postgres"):
        from cfgpu_mcp.client.postgres_repo import PostgresTaskRepository

        return await PostgresTaskRepository.connect(url, pool_min=pool_min, pool_max=pool_max)
    raise ValueError(f"unsupported task_db scheme: {scheme!r} (url={url!r})")
