"""Team/Infra-mode storage skeleton: PostgreSQL + pgvector + Chinese BM25 + RLS."""

from datetime import datetime

from memohub.models import MemoryItem, MemorySource, RequestContext, UserProfile
from memohub.storage.base import StorageRepository


class PostgresRepository(StorageRepository):
    """Single-stack PostgreSQL repository enforcing tenant RLS & 4-tier memory ACL."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    async def init_schema(self) -> None:
        # TODO(Week 1): Alembic migrations + pgvector HNSW + pg_jieba/tsvector + RLS policies
        raise NotImplementedError("PostgresRepository schema migration scheduled for MVP Week 1.")

    async def save_source(self, ctx: RequestContext, source: MemorySource) -> MemorySource:
        raise NotImplementedError

    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        raise NotImplementedError

    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        raise NotImplementedError

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        raise NotImplementedError

    async def save_profile(self, ctx: RequestContext, profile: UserProfile) -> UserProfile:
        raise NotImplementedError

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
        raise NotImplementedError

    async def list_by_uri(
        self, ctx: RequestContext, space_id: str, uri_prefix: str
    ) -> list[MemoryItem]:
        raise NotImplementedError

    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        raise NotImplementedError
