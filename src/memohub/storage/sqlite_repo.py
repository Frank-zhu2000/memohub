"""Personal-mode storage skeleton: single-process SQLite + sqlite-vec + FTS5."""

from datetime import datetime
from pathlib import Path

from memohub.models import MemoryItem, MemorySource, MemoryStatus, RequestContext, UserProfile
from memohub.storage.base import StorageRepository


class SqliteRepository(StorageRepository):
    """MVP skeleton (in-memory dict placeholder until Week 1 SQLite + sqlite-vec DDL lands)."""

    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path)
        self._sources: dict[str, MemorySource] = {}
        self._items: dict[str, MemoryItem] = {}
        self._profiles: dict[tuple[str, str], UserProfile] = {}

    async def init_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # TODO(Week 1): initialize SQLite tables + sqlite-vec virtual table + jieba FTS5

    async def save_source(self, ctx: RequestContext, source: MemorySource) -> MemorySource:
        self._sources[source.id] = source
        return source

    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        self._items[item.id] = item
        return item

    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        item = self._items.get(memory_id)
        if not item or item.tenant_id != ctx.tenant_id:
            return False
        item.valid_to = valid_to
        item.expired_at = valid_to
        item.status = MemoryStatus.INVALIDATED
        item.version += 1
        return True

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        return self._profiles.get((space_id, subject_id))

    async def save_profile(self, ctx: RequestContext, profile: UserProfile) -> UserProfile:
        self._profiles[(profile.space_id, profile.subject_id)] = profile
        return profile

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
        # TODO(Week 2): sqlite-vec cosine + FTS5 BM25 RRF fusion + 4-tier ACL filter
        results: list[MemoryItem] = []
        for item in self._items.values():
            if item.tenant_id != ctx.tenant_id or item.space_id != space_id:
                continue
            if as_of is None and item.status != MemoryStatus.ACTIVE:
                continue
            if uri_prefix and not item.uri_path.startswith(uri_prefix):
                continue
            results.append(item)
        return results[:top_k]

    async def list_by_uri(
        self, ctx: RequestContext, space_id: str, uri_prefix: str
    ) -> list[MemoryItem]:
        return [
            item
            for item in self._items.values()
            if item.tenant_id == ctx.tenant_id
            and item.space_id == space_id
            and item.status == MemoryStatus.ACTIVE
            and item.uri_path.startswith(uri_prefix)
        ]

    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        deleted_items = [
            k
            for k, v in self._items.items()
            if v.tenant_id == ctx.tenant_id
            and v.user_id == subject_id
            and (space_id is None or v.space_id == space_id)
        ]
        for k in deleted_items:
            del self._items[k]

        deleted_profiles = [
            k
            for k in self._profiles
            if k[1] == subject_id and (space_id is None or k[0] == space_id)
        ]
        for k in deleted_profiles:
            del self._profiles[k]

        return {"items": len(deleted_items), "profiles": len(deleted_profiles), "sources": 0}
