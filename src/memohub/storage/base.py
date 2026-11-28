"""Abstract StorageRepository defining the single-core dual-profile contract."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime
from typing import Any

from memohub.models import (
    AclEntry,
    ExtractStatus,
    MemoryItem,
    MemoryRevision,
    MemorySlot,
    MemorySource,
    RecallFilters,
    RequestContext,
    SlotSchemaSpec,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)


def validate_slot_write_preconditions(ctx: RequestContext, slot: MemorySlot) -> None:
    """Verify tenant, PRIVATE subject, and AGENT caller identity before slot mutation."""
    if slot.tenant_id != ctx.tenant_id:
        raise PermissionError("Cross-tenant slot write denied")
    if slot.visibility == Visibility.PRIVATE and slot.subject_id != ctx.user_id:
        raise PermissionError("Cannot write another user's private slot")
    if slot.visibility == Visibility.AGENT and slot.agent_id != ctx.agent_id:
        raise PermissionError("Cannot write another agent's slot")


def eval_space_write_access(
    ctx: RequestContext, space_id: str, space_row: Any | None
) -> bool:
    """Evaluate space write authorization from SQL-fetched space + write ACL row."""
    if space_row is None:
        if space_id.startswith("personal:"):
            return space_id == f"personal:{ctx.user_id}"
        return True
    if space_row["kind"] == SpaceKind.PERSONAL.value:
        return bool(space_row["owner_id"] == ctx.user_id)
    return (
        ("admin" in ctx.roles)
        or (space_row["owner_id"] == ctx.user_id)
        or bool(space_row["has_write_acl"])
    )


def eval_profile_write_access(
    ctx: RequestContext, profile: UserProfile, space_row: Any | None
) -> bool:
    """Evaluate profile write authorization from SQL-fetched space + write ACL row."""
    if space_row is not None:
        if space_row["kind"] == SpaceKind.PERSONAL.value:
            return bool(
                ctx.user_id == profile.subject_id and space_row["owner_id"] == ctx.user_id
            )
        return (
            ctx.user_id == profile.subject_id
            or ("admin" in ctx.roles)
            or (space_row["owner_id"] == ctx.user_id)
            or bool(space_row["has_write_acl"])
        )
    if profile.space_id == "personal" or profile.space_id.startswith("personal:"):
        return ctx.user_id == profile.subject_id and (
            profile.space_id == "personal" or profile.space_id == f"personal:{ctx.user_id}"
        )
    return ctx.user_id == profile.subject_id or ("admin" in ctx.roles)


def eval_acl_manage_access(
    ctx: RequestContext, space_id: str, space_row: Any | None
) -> bool:
    """Evaluate ACL management (grant/list) authorization from SQL-fetched space row."""
    is_admin = "admin" in ctx.roles
    if space_row is None:
        if space_id == "personal" or space_id.startswith("personal:"):
            return space_id == f"personal:{ctx.user_id}" or (
                space_id == "personal" and is_admin
            )
        return is_admin
    if space_row["kind"] == SpaceKind.PERSONAL.value:
        return bool(space_row["owner_id"] == ctx.user_id)
    return is_admin or bool(space_row["owner_id"] == ctx.user_id)


def eval_subject_erase_access(
    ctx: RequestContext,
    space_id: str | None,
    subject_id: str,
    space_row: Any | None = None,
) -> bool:
    """Evaluate subject erasure authorization across personal and shared spaces."""
    if space_id is not None:
        if space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value:
            return bool(ctx.user_id == subject_id and space_row["owner_id"] == ctx.user_id)
        if space_id == "personal" or space_id.startswith("personal:"):
            expected_owner = (
                space_id.split(":", 1)[1] if space_id.startswith("personal:") else subject_id
            )
            return bool(ctx.user_id == subject_id and ctx.user_id == expected_owner)
    return bool(ctx.user_id == subject_id or "admin" in ctx.roles)


def build_erase_space_filter(
    table_name: str,
    space_id: str | None,
    *,
    exclude_personal: bool,
    pg: bool,
) -> str:
    """Build SQL WHERE space predicate for cascade_erase_subject."""
    if space_id is not None:
        placeholder = "%s" if pg else "?"
        return f" AND {table_name}.space_id = {placeholder}"
    if not exclude_personal:
        return ""
    prefix_expr = (
        f"LEFT({table_name}.space_id, 9)" if pg else f"substr({table_name}.space_id, 1, 9)"
    )
    return (
        f" AND {table_name}.space_id != 'personal'"
        f" AND {prefix_expr} != 'personal:'"
        f" AND NOT EXISTS ("
        f"SELECT 1 FROM spaces sp "
        f"WHERE sp.tenant_id = {table_name}.tenant_id "
        f"AND sp.id = {table_name}.space_id "
        f"AND sp.kind = 'personal'"
        f")"
    )


def recall_filters_are_empty(filters: RecallFilters | None) -> bool:
    """Return True if RecallFilters specifies an empty fact_types or visibilities allowlist."""
    if filters is None:
        return False
    return (filters.fact_types is not None and not filters.fact_types) or (
        filters.visibilities is not None and not filters.visibilities
    )


def build_recall_filter_sql(
    filters: RecallFilters | None, *, pg: bool
) -> tuple[list[str], list[Any]]:
    """Build SQL-pushed WHERE predicates and parameters for RecallFilters."""
    if filters is None:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []
    placeholder = "%s" if pg else "?"
    for col, enums in (
        ("m.fact_type", filters.fact_types),
        ("m.visibility", filters.visibilities),
    ):
        if enums is None:
            continue
        vals = list(dict.fromkeys(e.value for e in enums))
        if not vals:
            clauses.append("1 = 0")
            continue
        if pg:
            clauses.append(f"{col} = ANY(%s)")
            params.append(vals)
        else:
            placeholders = ",".join("?" for _ in vals)
            clauses.append(f"{col} IN ({placeholders})")
            params.extend(vals)
    if filters.min_confidence is not None:
        clauses.append(f"m.confidence >= {placeholder}")
        params.append(float(filters.min_confidence))
    if filters.user_id is not None:
        clauses.append(f"m.user_id = {placeholder}")
        params.append(filters.user_id)
    if filters.agent_id is not None:
        clauses.append(f"m.agent_id = {placeholder}")
        params.append(filters.agent_id)
    return clauses, params


class StorageRepository(ABC):
    """Unified DB-as-Source-of-Truth interface shared by SQLite (Personal) & PG (Team/Infra)."""

    @abstractmethod
    async def init_schema(self) -> None:
        """Create core tables, vector index, FTS index, and (for PG) tenant RLS policies."""

    @abstractmethod
    async def close(self) -> None:
        """Release underlying connections/pools cleanly."""

    @abstractmethod
    async def ensure_space(self, ctx: RequestContext, space: SpaceRecord) -> SpaceRecord:
        """Create space record if absent and return stored record."""

    @abstractmethod
    async def get_space(self, ctx: RequestContext, space_id: str) -> SpaceRecord | None:
        """Fetch space metadata for tenant/space if it exists."""

    @abstractmethod
    async def can_write_space(self, ctx: RequestContext, space_id: str) -> bool:
        """Check whether caller is authorized to write/retain into space_id via SQL ACL."""

    @abstractmethod
    async def grant_acl(self, ctx: RequestContext, entry: AclEntry) -> AclEntry:
        """Insert or update an explicit ACL grant for a space/URI prefix."""

    @abstractmethod
    async def list_acl(self, ctx: RequestContext, space_id: str) -> list[AclEntry]:
        """List explicit ACL grants for a space (enforcing admin or space-owner access)."""

    @abstractmethod
    async def save_source(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        """Persist immutable L0 source idempotently by (tenant, space, subject, content_hash)."""

    @abstractmethod
    async def save_source_by_external_ref(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        """Persist immutable L0 source idempotently by (tenant, space, kind, external_ref)."""

    @abstractmethod
    async def claim_pending_sources(
        self, tenant_id: str, space_id: str, subject_id: str, limit: int = 20
    ) -> list[MemorySource]:
        """Atomically claim pending L0 sources for Per-User Buffer batch extraction."""

    @abstractmethod
    async def mark_sources_status(
        self,
        source_ids: list[str],
        status: ExtractStatus,
        tenant_id: str | None = None,
    ) -> None:
        """Update extraction status on processed L0 sources."""

    @abstractmethod
    async def list_active_memories_for_subject(
        self, ctx: RequestContext, space_id: str, subject_id: str, limit: int = 50
    ) -> list[MemoryItem]:
        """Return currently active memories for UUID->int prompt mapping."""

    @abstractmethod
    async def find_active_by_hash(
        self, ctx: RequestContext, space_id: str, subject_id: str, content_hash: str
    ) -> MemoryItem | None:
        """Lookup active L1 fact by normalized content MD5 hash for dedup."""

    @abstractmethod
    async def reinforce_memory(
        self, ctx: RequestContext, memory_id: str, source_ids: list[str]
    ) -> MemoryItem | None:
        """Increment proof_count, append provenance links, and bump version."""

    @abstractmethod
    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        """Transactionally persist L1 fact, vector index, FTS index, provenance, and revision."""

    @abstractmethod
    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        """Bi-temporal soft invalidation (sets valid_to & expired_at without hard deletion)."""

    @abstractmethod
    async def get_memory(self, ctx: RequestContext, memory_id: str) -> MemoryItem | None:
        """Fetch a non-deleted memory item by ID (enforcing tenant isolation and 4-tier ACL)."""

    @abstractmethod
    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        """Return L0 source records supporting a memory item (enforcing ACL)."""

    @abstractmethod
    async def get_revisions(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemoryRevision]:
        """Return revision audit history for a memory item."""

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
        filters: RecallFilters | None = None,
    ) -> list[MemoryItem]:
        """SQL-pushed ACL, RecallFilters & bi-temporal Vector + Chinese BM25 RRF retrieval."""

    @abstractmethod
    async def list_by_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri_prefix: str,
        as_of: datetime | None = None,
    ) -> list[MemoryItem]:
        """List memories under a mem:// virtual directory prefix (ACL & bi-temporal filtered)."""

    @abstractmethod
    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        """Transactionally cascade delete L0 sources, L1 facts, vectors, FTS, and profiles."""

    @abstractmethod
    async def upsert_slot(
        self,
        ctx: RequestContext,
        slot: MemorySlot,
        *,
        expected_version: int | None = None,
        reason: str = "",
    ) -> MemorySlot:
        """Transactionally upsert a bi-temporal structured slot with optional CAS check."""

    @abstractmethod
    async def get_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        slot_key: str,
        *,
        as_of: datetime | None = None,
    ) -> MemorySlot | None:
        """Fetch a structured slot by key (enforcing tenant, 4-tier SQL ACL, and as_of)."""

    @abstractmethod
    async def list_slots(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        subject_id: str | None = None,
        prefix: str | None = None,
        as_of: datetime | None = None,
    ) -> list[MemorySlot]:
        """List structured slots in a space (enforcing tenant, 4-tier SQL ACL, and as_of)."""

    @abstractmethod
    async def invalidate_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        slot_key: str,
        valid_to: datetime,
        *,
        expected_version: int | None = None,
        reason: str = "",
    ) -> bool:
        """Bi-temporal soft invalidation of an active structured slot with optional CAS check."""

    @abstractmethod
    async def save_event_and_slots(
        self,
        ctx: RequestContext,
        space: SpaceRecord,
        source: MemorySource,
        slots: list[MemorySlot],
        *,
        reason: str = "",
        schema_validator: Callable[[MemorySlot, SlotSchemaSpec | None], None] | None = None,
    ) -> tuple[MemorySource, bool, list[MemorySlot]]:
        """Atomically persist L0 external-ref source and upsert all event slots in one tx."""
