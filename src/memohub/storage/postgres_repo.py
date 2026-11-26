"""Team/Infra-mode storage skeleton: PostgreSQL + pgvector + Chinese BM25 + RLS."""

from datetime import datetime

from memohub.models import (
    AclEntry,
    ExtractStatus,
    MemoryItem,
    MemoryRevision,
    MemorySource,
    RequestContext,
    SpaceRecord,
    UserProfile,
)
from memohub.storage.base import StorageRepository


class PostgresRepository(StorageRepository):
    """Single-stack PostgreSQL repository enforcing tenant RLS & 4-tier memory ACL."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    async def init_schema(self) -> None:
        # TODO(Week 1 Task 5): pgvector HNSW + simple GIN + FORCE RLS policies
        raise NotImplementedError("PostgresRepository schema migration scheduled for MVP Week 1.")

    async def close(self) -> None:
        raise NotImplementedError

    async def ensure_space(self, ctx: RequestContext, space: SpaceRecord) -> SpaceRecord:
        raise NotImplementedError

    async def grant_acl(self, ctx: RequestContext, entry: AclEntry) -> AclEntry:
        raise NotImplementedError

    async def save_source(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        raise NotImplementedError

    async def claim_pending_sources(
        self, tenant_id: str, space_id: str, subject_id: str, limit: int = 20
    ) -> list[MemorySource]:
        raise NotImplementedError

    async def mark_sources_status(
        self, source_ids: list[str], status: ExtractStatus
    ) -> None:
        raise NotImplementedError

    async def list_active_memories_for_subject(
        self, ctx: RequestContext, space_id: str, subject_id: str, limit: int = 50
    ) -> list[MemoryItem]:
        raise NotImplementedError

    async def find_active_by_hash(
        self, ctx: RequestContext, space_id: str, subject_id: str, content_hash: str
    ) -> MemoryItem | None:
        raise NotImplementedError

    async def reinforce_memory(
        self, ctx: RequestContext, memory_id: str, source_ids: list[str]
    ) -> MemoryItem | None:
        raise NotImplementedError

    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        raise NotImplementedError

    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        raise NotImplementedError

    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        raise NotImplementedError

    async def get_revisions(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemoryRevision]:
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
        self,
        ctx: RequestContext,
        space_id: str,
        uri_prefix: str,
        as_of: datetime | None = None,
    ) -> list[MemoryItem]:
        raise NotImplementedError

    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        raise NotImplementedError
