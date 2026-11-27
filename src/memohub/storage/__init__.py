"""Dual-mode Storage Repository package (Personal SQLite <-> Team/Infra PostgreSQL)."""

from typing import TYPE_CHECKING, Any

from memohub.storage.base import StorageRepository

if TYPE_CHECKING:
    from memohub.storage.postgres_repo import PostgresRepository
    from memohub.storage.sqlite_repo import SqliteRepository

__all__ = ["StorageRepository", "SqliteRepository", "PostgresRepository"]


def __getattr__(name: str) -> Any:
    if name == "SqliteRepository":
        from memohub.storage.sqlite_repo import SqliteRepository

        return SqliteRepository
    if name == "PostgresRepository":
        from memohub.storage.postgres_repo import PostgresRepository

        return PostgresRepository
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
