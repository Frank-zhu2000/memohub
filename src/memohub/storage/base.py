"""Abstract StorageRepository defining the single-core dual-profile contract."""

from abc import ABC, abstractmethod
from datetime import datetime

from memohub.models import MemoryItem, MemorySource, RequestContext, UserProfile


class StorageRepository(ABC):
    """Unified DB-as-Source-of-Truth interface shared by SQLite (Personal) & PG (Team/Infra)."""

    @abstractmethod
    async def init_schema(self) -> None:
        """Create core tables, vector index, and (for PG) tenant RLS policies."""

    @abstractmethod
    async def save_source(self, ctx: RequestContext, source: MemorySource) -> MemorySource:
        """Persist immutable L0 conversation/event source."""

    @abstractmethod
    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        """Insert/update L1 fact with vector & Chinese BM25 index."""

    @abstractmethod
    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        """Bi-temporal soft invalidation (sets valid_to & expired_at without hard deletion)."""

    @abstractmethod
    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        """Fast-path (~50ms) read of Static + Dynamic dual-layer profile."""

    @abstractmethod
    async def save_profile(self, ctx: RequestContext, profile: UserProfile) -> UserProfile:
        """Persist updated Static + Dynamic profile."""

    @abstractmethod
    async def hybrid_search(
        self,
        ctx: RequestContext,
        space_id: str,
        query: str,
        query_embedding: list[float],
        as_of: datetime | None = None,
        uri_prefix: str | None = None,
        top_k: int = 10,
    ) -> list[MemoryItem]:
        """ACL-filtered & bi-temporal-filtered Vector + Chinese BM25 RRF retrieval."""

    @abstractmethod
    async def list_by_uri(
        self, ctx: RequestContext, space_id: str, uri_prefix: str
    ) -> list[MemoryItem]:
        """List active memories under a mem:// virtual directory prefix."""

    @abstractmethod
    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        """Cascade delete L0 sources, L1 facts, embeddings, and profiles for a subject."""
