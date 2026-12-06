"""Team/Infra-mode persistent storage: PostgreSQL + pgvector HNSW + simple GIN FTS + FORCE RLS."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from memohub.exceptions import ConflictError, EmbeddingDimensionError, InvalidInputError
from memohub.models import (
    AclEntry,
    AclPermission,
    AttachmentIngestMode,
    AttachmentModality,
    AttachmentParseStatus,
    AttachmentRecord,
    ColdArchiveBlob,
    ConnectorKind,
    ConnectorStatus,
    EntityAliasRecord,
    EntityRecord,
    ErasureRequestRecord,
    ErasureStatus,
    ExtractStatus,
    FactType,
    GrepCandidate,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryResource,
    MemoryRevision,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    MentalModelRecord,
    PostScanVerificationResult,
    RecallFilters,
    RequestContext,
    ResourceChunk,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    ScopedApiKeyRecord,
    SlotSchemaSpec,
    SlotValueType,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SubjectKeyStatus,
    SyncConnectorRecord,
    SyncCursorRecord,
    SyncCursorStatus,
    TagCountItem,
    TenantQuotaRecord,
    TenantResourceUsage,
    TenantUsageSummaryResponse,
    UsageBreakdownItem,
    UsageLedgerEntry,
    UsageOperation,
    UserProfile,
    Visibility,
    compute_subject_key_hash,
    normalize_tags,
    utc_now,
)
from memohub.storage.base import (
    StorageRepository,
    build_erase_space_filter,
    build_recall_filter_sql,
    build_resource_filter_sql,
    can_approve_review_item,
    compute_entity_owner_scope,
    eval_acl_manage_access,
    eval_profile_write_access,
    eval_review_approver_access,
    eval_space_write_access,
    eval_subject_erase_access,
    normalize_entity_name,
    normalize_restricted_uri_bucket,
    recall_filters_are_empty,
    validate_attachment_write_preconditions,
    validate_connector_write_preconditions,
    validate_resource_write_preconditions,
    validate_slot_write_preconditions,
)
from memohub.storage.tokenizer import build_pg_tsquery, tokenize_for_fts

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations" / "postgres"
_RRF_K = 60
_SOURCE_TENANT_CACHE_MAX = 50_000


def render_postgres_migration_sql(embedding_dim: int = 1024) -> str:
    """Validate embedding dimension and render PostgreSQL schema + FORCE RLS DDL."""
    if isinstance(embedding_dim, bool) or not isinstance(embedding_dim, int) or embedding_dim <= 0:
        raise ValueError(f"embedding_dim must be a positive integer, got {embedding_dim}")
    parts = [
        path.read_text(encoding="utf-8").strip()
        for path in sorted(_MIGRATIONS_DIR.glob("*.sql"))
    ]
    template = "\n\n".join(parts) + "\n"
    return template.replace("{{EMBEDDING_DIM}}", str(embedding_dim))


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return _ensure_utc(val)
    parsed = datetime.fromisoformat(str(val))
    return _ensure_utc(parsed)


def _parse_json(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    return json.loads(val)


def _acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    sql = f"""(
        (m.visibility = 'private' AND m.user_id = %s)
        OR (m.visibility = 'agent' AND m.agent_id = %s)
        OR (
            m.visibility = 'team' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id AND sp.owner_id = %s
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            m.visibility = 'restricted' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                      AND LEFT(m.uri_path, LENGTH(a.resource_uri_prefix)) = a.resource_uri_prefix
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        ctx.agent_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _source_acl_clause(ctx: RequestContext) -> tuple[str, list[Any]]:
    """Build 4-tier SQL READ ACL predicate for memory_sources s joined with memory_items m."""
    is_admin = 1 if "admin" in ctx.roles else 0
    personal_space_id = f"personal:{ctx.user_id}"
    src_uri_expr = (
        "CASE "
        "WHEN NULLIF(BTRIM(s.uri_hint), '') IS NULL THEN m.uri_path "
        "WHEN LEFT(LOWER(BTRIM(s.uri_hint)), 6) = 'mem://' THEN BTRIM(s.uri_hint) "
        "ELSE 'mem://' || LTRIM(BTRIM(s.uri_hint), '/') "
        "END"
    )
    uri_match_sql = _pg_uri_prefix_match_sql(src_uri_expr)
    sql = f"""(
        NOT EXISTS (
            SELECT 1 FROM spaces sp
            WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
              AND sp.kind = 'personal' AND sp.owner_id != %s
        )
        AND (
            EXISTS (
                SELECT 1 FROM spaces sp
                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
            )
            OR LEFT(s.space_id, 9) != 'personal:'
            OR s.space_id = %s
        )
        AND (
            (s.visibility = 'private' AND s.subject_id = %s)
            OR (s.visibility = 'agent' AND s.agent_id = %s)
            OR (
                s.visibility = 'team' AND (
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                              AND sp.kind = 'personal'
                        ) THEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                              AND sp.owner_id = %s
                        )
                        WHEN (
                            NOT EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                            )
                            AND LEFT(s.space_id, 9) = 'personal:'
                        ) THEN (s.space_id = %s)
                        ELSE (
                            %s = 1
                            OR EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                                  AND sp.owner_id = %s
                            )
                            OR EXISTS (
                                SELECT 1 FROM memory_acl a
                                WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                                  AND a.principal_id = %s
                                  AND a.permission IN ('read', 'write', 'admin')
                            )
                        )
                    END
                )
            )
            OR (
                s.visibility = 'restricted' AND (
                    %s = 1
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                          AND a.principal_id = %s
                          AND a.permission IN ('read', 'write', 'admin')
                          AND {uri_match_sql}
                    )
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        personal_space_id,
        ctx.user_id,
        ctx.agent_id,
        ctx.user_id,
        personal_space_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _temporal_clause(as_of: datetime | None) -> tuple[str, list[Any]]:
    if as_of is None:
        return "m.status = 'active' AND (m.valid_to IS NULL OR m.valid_to > %s)", [utc_now()]
    as_of_utc = _ensure_utc(as_of)
    return (
        "m.status != 'deleted' AND m.valid_from <= %s AND (m.valid_to IS NULL OR m.valid_to > %s)",
        [as_of_utc, as_of_utc],
    )


def _row_to_mental_model(row: dict[str, Any]) -> MentalModelRecord:
    raw_ids = row["source_memory_ids_json"]
    if isinstance(raw_ids, str):
        raw_ids = json.loads(raw_ids or "[]")
    source_ids = (
        [str(x) for x in raw_ids if isinstance(x, str)] if isinstance(raw_ids, list) else []
    )
    return MentalModelRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        slug=str(row["slug"]),
        title=str(row["title"]),
        topic_query=str(row["topic_query"]),
        visibility=Visibility(row["visibility"]),
        owner_scope=str(row["owner_scope"] or ""),
        user_id=str(row["user_id"] or ""),
        agent_id=str(row["agent_id"] or "default"),
        uri_path=str(row["uri_path"] or "mem://"),
        summary_md=str(row["summary_md"] or ""),
        source_memory_ids=source_ids,
        evidence_count=int(row["evidence_count"] or 0),
        version=int(row["version"] or 1),
        refreshed_at=_parse_dt(row["refreshed_at"]) or utc_now(),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_entity_alias(row: dict[str, Any]) -> EntityAliasRecord:
    return EntityAliasRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        visibility=Visibility(row["visibility"]),
        owner_scope=str(row["owner_scope"] or ""),
        user_id=str(row["user_id"] or ""),
        agent_id=str(row["agent_id"] or "default"),
        uri_path=str(row["uri_path"] or "mem://"),
        entity_id=str(row["entity_id"]),
        alias_name=str(row["alias_name"]),
        canonical_alias=str(row["canonical_alias"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _normalize_external_ref(external_ref: str | None) -> str | None:
    if external_ref is None:
        return None
    stripped = external_ref.strip()
    return stripped if stripped else None


def _slot_advisory_lock_key(
    tenant_id: str, space_id: str, subject_id: str, slot_key: str
) -> str:
    """Build a NUL-free, injective advisory lock key safe for psycopg3/PG TEXT."""
    return json.dumps(
        ["memohub:slot", tenant_id, space_id, subject_id, slot_key],
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _pg_uri_prefix_match_sql(uri_expr: str) -> str:
    return (
        "LENGTH(a.resource_uri_prefix) > 0 AND ("
        f"{uri_expr} = a.resource_uri_prefix "
        "OR ("
        "RIGHT(a.resource_uri_prefix, 1) = '/' "
        f"AND LEFT({uri_expr}, LENGTH(a.resource_uri_prefix)) = a.resource_uri_prefix"
        ") "
        "OR ("
        "RIGHT(a.resource_uri_prefix, 1) != '/' "
        f"AND LEFT({uri_expr}, LENGTH(a.resource_uri_prefix) + 1) "
        "= a.resource_uri_prefix || '/'"
        ")"
        ")"
    )


def _pg_entity_uri_prefix_match_sql(uri_expr: str) -> str:
    return (
        "LENGTH(a.resource_uri_prefix) > 0 AND ("
        f"{uri_expr} = a.resource_uri_prefix "
        "OR ("
        "RIGHT(a.resource_uri_prefix, 1) = '/' "
        f"AND ((RIGHT({uri_expr}, 1) != '/' AND {uri_expr} || '/' = a.resource_uri_prefix) "
        f"OR LEFT({uri_expr}, LENGTH(a.resource_uri_prefix)) = a.resource_uri_prefix)"
        ") "
        "OR ("
        "RIGHT(a.resource_uri_prefix, 1) != '/' "
        f"AND LEFT({uri_expr}, LENGTH(a.resource_uri_prefix) + 1) "
        "= a.resource_uri_prefix || '/'"
        ")"
        ")"
    )


def _pg_param_uri_prefix_sql(uri_expr: str, uri_prefix: str) -> tuple[str, list[Any]]:
    if uri_prefix.endswith("/"):
        return (
            f"({uri_expr} = %s OR LEFT({uri_expr}, LENGTH(%s)) = %s)",
            [uri_prefix, uri_prefix, uri_prefix],
        )
    prefix_slash = f"{uri_prefix}/"
    return (
        f"({uri_expr} = %s OR LEFT({uri_expr}, LENGTH(%s)) = %s)",
        [uri_prefix, prefix_slash, prefix_slash],
    )


def _pg_attrs_has_entity_id_sql(alias: str = "m", match_expr: str = "= %s") -> str:
    return (
        f"(jsonb_typeof({alias}.attrs_json -> 'entity_ids') = 'array' "
        f"AND EXISTS ("
        f"SELECT 1 FROM jsonb_array_elements_text("
        f"CASE WHEN jsonb_typeof({alias}.attrs_json -> 'entity_ids') = 'array' "
        f"THEN {alias}.attrs_json -> 'entity_ids' ELSE '[]'::jsonb END"
        f") AS je(val) WHERE je.val {match_expr}))"
    )


def _normalize_observation_restricted_bucket(uri_path: str) -> str:
    """Resolve the parent restricted bucket URI for an observation path.

    ``build_observation_uri`` mounts restricted observations under
    ``{bucket}/observations/{obs_id}.md`` (or ``mem://observations/{obs_id}.md`` for root
    ``mem://``), so stripping one trailing ``/observations`` segment aligns observations
    with their parent L1 facts' ``compute_entity_owner_scope`` bucket.
    """
    bucket = normalize_restricted_uri_bucket(uri_path)
    if bucket == "mem://observations":
        return "mem://"
    if bucket.endswith("/observations"):
        parent = bucket[: -len("/observations")]
        return parent if parent and parent != "mem:" else "mem://"
    return bucket


def _compute_observation_bucket_scope(
    visibility: Visibility,
    *,
    user_id: str,
    agent_id: str,
    uri_path: str,
) -> str:
    vis = Visibility(visibility)
    if vis != Visibility.RESTRICTED:
        return compute_entity_owner_scope(
            vis, user_id=user_id, agent_id=agent_id, uri_path=uri_path
        )
    return f"uri:{_normalize_observation_restricted_bucket(uri_path)}"


def _dream_write_acl_clause(ctx: RequestContext) -> tuple[str, list[Any]]:
    """Build strict 4-tier SQL WRITE ACL predicate for Dream L1 scan and decay updates."""
    is_admin = 1 if "admin" in ctx.roles else 0
    personal_space = f"personal:{ctx.user_id}"
    uri_match_sql = _pg_uri_prefix_match_sql("m.uri_path")
    sql = f"""(
        NOT EXISTS (
            SELECT 1 FROM spaces sp
            WHERE sp.tenant_id = m.tenant_id
              AND sp.id = m.space_id
              AND sp.kind = 'personal'
              AND sp.owner_id != %s
        )
        AND (
            EXISTS (
                SELECT 1 FROM spaces sp
                WHERE sp.tenant_id = m.tenant_id
                  AND sp.id = m.space_id
            )
            OR LEFT(m.space_id, 9) != 'personal:'
            OR m.space_id = %s
        )
        AND (
            (m.visibility = 'private' AND m.user_id = %s)
            OR (m.visibility = 'agent' AND m.agent_id = %s)
            OR (
                m.visibility = 'team' AND (
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = m.tenant_id
                              AND sp.id = m.space_id
                              AND sp.kind = 'personal'
                        ) THEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = m.tenant_id
                              AND sp.id = m.space_id
                              AND sp.kind = 'personal'
                              AND sp.owner_id = %s
                        )
                        WHEN (
                            NOT EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = m.tenant_id
                                  AND sp.id = m.space_id
                            )
                            AND LEFT(m.space_id, 9) = 'personal:'
                        ) THEN (m.space_id = %s)
                        ELSE (
                            %s = 1
                            OR EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = m.tenant_id
                                  AND sp.id = m.space_id
                                  AND sp.owner_id = %s
                            )
                            OR EXISTS (
                                SELECT 1 FROM memory_acl a
                                WHERE a.tenant_id = m.tenant_id
                                  AND a.space_id = m.space_id
                                  AND a.principal_id = %s
                                  AND a.permission IN ('write', 'admin')
                            )
                        )
                    END
                )
            )
            OR (
                m.visibility = 'restricted' AND (
                    %s = 1
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = m.tenant_id
                          AND a.space_id = m.space_id
                          AND a.principal_id = %s
                          AND a.permission IN ('write', 'admin')
                          AND {uri_match_sql}
                    )
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        personal_space,
        ctx.user_id,
        ctx.agent_id,
        ctx.user_id,
        personal_space,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _memory_graph_acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _pg_uri_prefix_match_sql("m.uri_path")
    sql = f"""(
        (m.visibility = 'private' AND m.user_id = %s)
        OR (m.visibility = 'agent' AND m.agent_id = %s)
        OR (
            m.visibility = 'team' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id AND sp.owner_id = %s
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            m.visibility = 'restricted' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                      AND {uri_match_sql}
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        ctx.agent_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _entity_acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _pg_entity_uri_prefix_match_sql("e.uri_path")
    sql = f"""(
        (e.visibility = 'private' AND e.user_id = %s)
        OR (e.visibility = 'agent' AND e.agent_id = %s)
        OR (
            e.visibility = 'team' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = e.tenant_id AND sp.id = e.space_id AND sp.owner_id = %s
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = e.tenant_id AND a.space_id = e.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            e.visibility = 'restricted' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = e.tenant_id AND a.space_id = e.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                      AND {uri_match_sql}
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        ctx.agent_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _scoped_acl_clause(
    ctx: RequestContext, alias: str, *, write: bool = False
) -> tuple[str, list[Any]]:
    """Build 4-tier SQL ACL predicate for subject_id/agent_id/visibility/uri_path tables."""
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _pg_uri_prefix_match_sql(f"{alias}.uri_path")
    sql = f"""(
        ({alias}.visibility = 'private' AND {alias}.subject_id = %s)
        OR ({alias}.visibility = 'agent' AND {alias}.agent_id = %s)
        OR (
            {alias}.visibility = 'team' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = {alias}.tenant_id AND sp.id = {alias}.space_id
                      AND sp.owner_id = %s
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = {alias}.tenant_id AND a.space_id = {alias}.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            {alias}.visibility = 'restricted' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = {alias}.tenant_id AND a.space_id = {alias}.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                      AND {uri_match_sql}
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        ctx.agent_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _row_to_resource(
    row: dict[str, Any], tags: list[str] | None = None
) -> MemoryResource:
    return MemoryResource(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row["agent_id"]),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row["uri_path"]),
        title=str(row["title"]),
        summary_l0=str(row["summary_l0"]),
        outline_l1=str(row["outline_l1"]),
        content=str(row["content"]),
        content_hash=str(row["content_hash"]),
        char_count=int(row["char_count"]),
        line_count=int(row["line_count"]),
        chunk_count=int(row["chunk_count"]),
        pii_redacted=bool(row["pii_redacted"]),
        matched_guard_rules=_parse_json(row.get("matched_guard_rules_json"), []),
        metadata=_parse_json(row.get("metadata_json"), {}),
        tags=list(tags or []),
        media_type=str(row.get("media_type") or "text/markdown"),
        attachment_uri=row.get("attachment_uri"),
        source_connector=row.get("source_connector"),
        external_etag=row.get("external_etag"),
        external_ref=row.get("external_ref"),
        status="deleted" if str(row.get("status", "active")) == "deleted" else "active",
        created_at=_parse_dt(row.get("created_at")) or utc_now(),
        updated_at=_parse_dt(row.get("updated_at")) or utc_now(),
        deleted_at=_parse_dt(row.get("deleted_at")),
    )


def _row_to_resource_chunk(
    row: dict[str, Any], tags: list[str] | None = None
) -> ResourceChunk:
    return ResourceChunk(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        resource_id=str(row["resource_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row["agent_id"]),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row["uri_path"]),
        chunk_index=int(row["chunk_index"]),
        heading_breadcrumb=str(row.get("heading_breadcrumb") or ""),
        start_line=int(row["start_line"]),
        end_line=int(row["end_line"]),
        text=str(row["text"]),
        fts_tokens=str(row.get("fts_tokens") or ""),
        content_hash=str(row.get("content_hash") or ""),
        tags=list(tags or []),
        created_at=_parse_dt(row.get("created_at")) or utc_now(),
    )


def _slot_acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _pg_uri_prefix_match_sql("s.uri_path")
    sql = f"""(
        (s.visibility = 'private' AND s.subject_id = %s)
        OR (s.visibility = 'agent' AND s.agent_id = %s)
        OR (
            s.visibility = 'team' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id AND sp.owner_id = %s
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            s.visibility = 'restricted' AND (
                %s = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                      AND a.principal_id = %s AND a.permission IN {perms_sql}
                      AND {uri_match_sql}
                )
            )
        )
    )"""
    params: list[Any] = [
        ctx.user_id,
        ctx.agent_id,
        is_admin,
        ctx.user_id,
        ctx.user_id,
        is_admin,
        ctx.user_id,
    ]
    return sql, params


def _slot_temporal_clause(as_of: datetime | None) -> tuple[str, list[Any]]:
    if as_of is None:
        return "s.status = 'active' AND s.valid_to IS NULL", []
    as_of_utc = _ensure_utc(as_of)
    return (
        "s.status != 'deleted' AND s.valid_from <= %s AND (s.valid_to IS NULL OR s.valid_to > %s)",
        [as_of_utc, as_of_utc],
    )


def _escape_like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _row_to_space(row: dict[str, Any]) -> SpaceRecord:
    return SpaceRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        kind=SpaceKind(row["kind"]),
        owner_id=row["owner_id"],
        default_visibility=Visibility(row["default_visibility"]),
        config=_parse_json(row["config_json"], {}),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_acl(row: dict[str, Any]) -> AclEntry:
    return AclEntry(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        resource_uri_prefix=row["resource_uri_prefix"],
        principal_id=row["principal_id"],
        role=row["role"],
        permission=AclPermission(row["permission"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_source(row: dict[str, Any]) -> MemorySource:
    return MemorySource(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        agent_id=row["agent_id"],
        kind=row["kind"],
        external_ref=row["external_ref"],
        content=row["content"],
        content_hash=row["content_hash"],
        pii_redacted=bool(row["pii_redacted"]),
        matched_guard_rules=_parse_json(row["matched_guard_rules_json"], []),
        trust_level=row["trust_level"],
        visibility=Visibility(row["visibility"]),
        uri_hint=row["uri_hint"],
        occurred_at=_parse_dt(row["occurred_at"]) or utc_now(),
        operation_id=row["operation_id"],
        extract_status=ExtractStatus(row["extract_status"]),
        metadata=_parse_json(row["metadata_json"], {}),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        deleted_at=_parse_dt(row["deleted_at"]),
    )


def _row_to_item(row: dict[str, Any], source_ids: list[str] | None = None) -> MemoryItem:
    return MemoryItem(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        user_id=row["user_id"],
        agent_id=row["agent_id"],
        visibility=Visibility(row["visibility"]),
        uri_path=row["uri_path"],
        layer=MemoryLayer(row["layer"]),
        fact_type=FactType(row["fact_type"]),
        text=row["text"],
        summary_l0=row["summary_l0"],
        content_hash=row["content_hash"],
        fts_tokens=row["fts_tokens"],
        attrs=_parse_json(row["attrs_json"], {}),
        valid_from=_parse_dt(row["valid_from"]) or utc_now(),
        valid_to=_parse_dt(row["valid_to"]),
        recorded_at=_parse_dt(row["recorded_at"]) or utc_now(),
        expired_at=_parse_dt(row["expired_at"]),
        mentioned_at=_parse_dt(row["mentioned_at"]) or utc_now(),
        confidence=float(row["confidence"]),
        proof_count=int(row["proof_count"]),
        status=MemoryStatus(row["status"]),
        source_ids=list(source_ids or []),
        extractor_model=row["extractor_model"],
        prompt_version=row["prompt_version"],
        version=int(row["version"]),
    )


def _row_to_revision(row: dict[str, Any]) -> MemoryRevision:
    return MemoryRevision(
        id=row["id"],
        tenant_id=row["tenant_id"],
        memory_id=row["memory_id"],
        action=row["action"],
        reason=row["reason"],
        actor_id=row["actor_id"],
        before_json=_parse_json(row["before_json"], None),
        after_json=_parse_json(row["after_json"], None),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_profile(row: dict[str, Any]) -> UserProfile:
    return UserProfile(
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        static_facts=_parse_json(row["static_facts_json"], []),
        dynamic_context=_parse_json(row["dynamic_context_json"], []),
        rendered_md=row["rendered_md"],
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_slot(row: dict[str, Any]) -> MemorySlot:
    schema_dict = _parse_json(row["schema_spec_json"], None)
    schema_spec = (
        SlotSchemaSpec.model_validate(schema_dict) if schema_dict is not None else None
    )
    # psycopg3 already decodes JSONB columns directly into native Python objects
    # (including scalar strings like "enterprise" or "123"); never json.loads() value_json.
    return MemorySlot(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        slot_key=row["slot_key"],
        value=row["value_json"],
        value_type=SlotValueType(row["value_type"]),
        schema_spec=schema_spec,
        visibility=Visibility(row["visibility"]),
        uri_path=row["uri_path"],
        agent_id=row["agent_id"],
        source_id=row["source_id"],
        valid_from=_parse_dt(row["valid_from"]) or utc_now(),
        valid_to=_parse_dt(row["valid_to"]),
        recorded_at=_parse_dt(row["recorded_at"]) or utc_now(),
        expired_at=_parse_dt(row["expired_at"]),
        status=MemoryStatus(row["status"]),
        version=int(row["version"]),
        updated_by=row["updated_by"],
    )


def _row_to_entity(row: dict[str, Any]) -> EntityRecord:
    return EntityRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        visibility=Visibility(row["visibility"]),
        owner_scope=row["owner_scope"],
        user_id=row["user_id"],
        agent_id=row["agent_id"],
        uri_path=row["uri_path"],
        name=row["name"],
        canonical_name=row["canonical_name"],
        entity_type=row["entity_type"],
        mention_count=int(row["mention_count"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_link(row: dict[str, Any]) -> MemoryLink:
    return MemoryLink(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        from_memory_id=row["from_memory_id"],
        to_memory_id=row["to_memory_id"],
        link_type=LinkType(row["link_type"]),
        entity_id=row["entity_id"] or "",
        weight=float(row["weight"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_subject_key(row: dict[str, Any]) -> SubjectKeyRecord:
    return SubjectKeyRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        subject_id_hash=row["subject_id_hash"],
        key_version=int(row["key_version"]),
        kms_provider=row["kms_provider"],
        kek_id=row["kek_id"],
        wrapped_dek=row["wrapped_dek"],
        dek_nonce=row["dek_nonce"],
        status=SubjectKeyStatus(row["status"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        destroyed_at=_parse_dt(row["destroyed_at"]),
    )


def _row_to_cold_archive_blob(row: dict[str, Any]) -> ColdArchiveBlob:
    return ColdArchiveBlob(
        source_id=row["source_id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        object_key=row["object_key"],
        archive_uri=row["archive_uri"],
        key_id=row["key_id"],
        ciphertext_sha256=row["ciphertext_sha256"],
        plaintext_sha256=row["plaintext_sha256"],
        plaintext_bytes=int(row["plaintext_bytes"]),
        ciphertext_bytes=int(row["ciphertext_bytes"]),
        archived_at=_parse_dt(row["archived_at"]) or utc_now(),
    )


def _row_to_erasure_request(row: dict[str, Any]) -> ErasureRequestRecord:
    erased_counts_raw = _parse_json(row["erased_counts_json"], {})
    post_scan_raw = _parse_json(row["post_scan_json"], {})
    destroyed_raw = _parse_json(row["destroyed_key_ids_json"], [])
    cert_raw = _parse_json(row["certificate_json"], {})
    return ErasureRequestRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"] or "",
        subject_id_hash=row["subject_id_hash"],
        requested_by=row["requested_by"],
        reason=row["reason"] or "",
        status=ErasureStatus(row["status"]),
        erased_counts=(
            {str(k): int(v) for k, v in erased_counts_raw.items()}
            if isinstance(erased_counts_raw, dict)
            else {}
        ),
        post_scan=PostScanVerificationResult.model_validate(post_scan_raw),
        destroyed_key_ids=(
            [str(k) for k in destroyed_raw] if isinstance(destroyed_raw, list) else []
        ),
        certificate=dict(cert_raw) if isinstance(cert_raw, dict) else {},
        certificate_sha256=row["certificate_sha256"],
        signature_algorithm=row["signature_algorithm"],
        signing_key_id=row["signing_key_id"],
        signature=row["signature"],
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        completed_at=_parse_dt(row["completed_at"]) or utc_now(),
    )


def _row_to_tenant_quota(row: dict[str, Any]) -> TenantQuotaRecord:
    return TenantQuotaRecord(
        tenant_id=row["tenant_id"],
        max_qps=int(row["max_qps"]) if row["max_qps"] is not None else None,
        monthly_token_budget=(
            int(row["monthly_token_budget"]) if row["monthly_token_budget"] is not None else None
        ),
        max_active_memories=(
            int(row["max_active_memories"]) if row["max_active_memories"] is not None else None
        ),
        max_storage_bytes=(
            int(row["max_storage_bytes"]) if row["max_storage_bytes"] is not None else None
        ),
        updated_by=row["updated_by"] or "",
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_usage_entry(row: dict[str, Any]) -> UsageLedgerEntry:
    return UsageLedgerEntry(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"] or "",
        operation=UsageOperation(row["operation"]),
        model=row["model"] or "",
        prompt_tokens=int(row["prompt_tokens"]),
        completion_tokens=int(row["completion_tokens"]),
        total_tokens=int(row["total_tokens"]),
        cost_usd=float(row["cost_usd"]),
        estimated=bool(row["estimated"]),
        latency_ms=float(row["latency_ms"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_usage_breakdown(row: dict[str, Any]) -> UsageBreakdownItem:
    return UsageBreakdownItem(
        key=str(row["bucket_key"]),
        call_count=int(row["call_count"]),
        prompt_tokens=int(row["prompt_tokens"]),
        completion_tokens=int(row["completion_tokens"]),
        total_tokens=int(row["total_tokens"]),
        cost_usd=round(float(row["cost_usd"]), 8),
        estimated_calls=int(row["estimated_calls"]),
    )


def _row_to_attachment(row: dict[str, Any]) -> AttachmentRecord:
    raw_rules = _parse_json(row.get("matched_guard_rules_json"), [])
    matched_rules = [str(r) for r in raw_rules] if isinstance(raw_rules, list) else []
    raw_tags = _parse_json(row.get("tags_json"), [])
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    raw_meta = _parse_json(row.get("metadata_json"), {})
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    backend_val = str(row.get("storage_backend") or "local")
    storage_backend: Literal["local", "s3"] = "s3" if backend_val == "s3" else "local"
    ingest_val = str(row.get("ingest_mode") or "rag_only")
    ingest_mode: AttachmentIngestMode = (
        "memory" if ingest_val == "memory" else ("both" if ingest_val == "both" else "rag_only")
    )
    parse_mode_val = str(row.get("parse_mode") or "sync")
    parse_mode: Literal["sync", "async"] = "async" if parse_mode_val == "async" else "sync"
    status_val = str(row.get("status") or "active")
    status: Literal["active", "deleted"] = "deleted" if status_val == "deleted" else "active"
    return AttachmentRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row.get("agent_id") or "default"),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row["uri_path"]),
        filename=str(row["filename"]),
        media_type=str(row["media_type"]),
        modality=AttachmentModality(str(row["modality"])),
        byte_size=int(row.get("byte_size") or 0),
        sha256=str(row.get("sha256") or ""),
        storage_backend=storage_backend,
        blob_uri=str(row.get("blob_uri") or ""),
        encrypted=bool(row.get("encrypted", False)),
        kek_id=row.get("kek_id"),
        subject_key_hash=row.get("subject_key_hash"),
        ingest_mode=ingest_mode,
        parse_mode=parse_mode,
        parse_status=AttachmentParseStatus(str(row["parse_status"])),
        parser_provider=str(row.get("parser_provider") or ""),
        extracted_text=str(row.get("extracted_text") or ""),
        summary_l0=str(row.get("summary_l0") or ""),
        pii_redacted=bool(row.get("pii_redacted", False)),
        matched_guard_rules=matched_rules,
        parse_error=row.get("parse_error"),
        resource_id=row.get("resource_id"),
        source_id=row.get("source_id"),
        tags=tags,
        metadata=metadata,
        status=status,
        created_at=_parse_dt(row.get("created_at")) or utc_now(),
        updated_at=_parse_dt(row.get("updated_at")) or utc_now(),
        deleted_at=_parse_dt(row.get("deleted_at")),
    )


def _row_to_sync_connector(row: dict[str, Any]) -> SyncConnectorRecord:
    raw_cfg = _parse_json(row.get("config_json"), {})
    config = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    return SyncConnectorRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row.get("agent_id") or "default"),
        kind=ConnectorKind(str(row["kind"])),
        name=str(row["name"]),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row.get("uri_path") or "mem://connectors/"),
        credential_ref=row.get("credential_ref"),
        config=config,
        status=ConnectorStatus(str(row.get("status") or "active")),
        last_sync_at=_parse_dt(row.get("last_sync_at")),
        last_error=row.get("last_error"),
        cursor_count=int(row.get("cursor_count") or 0),
        created_by=str(row.get("created_by") or ""),
        created_at=_parse_dt(row.get("created_at")) or utc_now(),
        updated_at=_parse_dt(row.get("updated_at")) or utc_now(),
    )


def _row_to_sync_cursor(row: dict[str, Any]) -> SyncCursorRecord:
    raw_meta = _parse_json(row.get("metadata_json"), {})
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    return SyncCursorRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        connector_id=str(row["connector_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        external_id=str(row["external_id"]),
        external_etag=str(row.get("external_etag") or ""),
        content_sha256=str(row.get("content_sha256") or ""),
        resource_id=row.get("resource_id"),
        attachment_id=row.get("attachment_id"),
        source_id=row.get("source_id"),
        uri_path=str(row.get("uri_path") or ""),
        status=SyncCursorStatus(str(row.get("status") or "active")),
        last_synced_at=_parse_dt(row.get("last_synced_at")) or utc_now(),
        tombstoned_at=_parse_dt(row.get("tombstoned_at")),
        metadata=metadata,
    )


class PostgresRepository(StorageRepository):
    """Single-stack PostgreSQL repository enforcing tenant RLS & 4-tier memory ACL."""

    _TENANT_TABLES: tuple[str, ...] = (
        "spaces",
        "memory_sources",
        "memory_items",
        "user_profiles",
        "memory_provenance",
        "memory_revisions",
        "memory_acl",
        "memory_slots",
        "review_queue",
        "entities",
        "memory_links",
        "subject_keys",
        "cold_archive_blobs",
        "erasure_requests",
        "tenant_quotas",
        "usage_ledger",
        "memory_resources",
        "resource_chunks",
        "memory_tags",
        "mental_models",
        "entity_aliases",
        "scoped_api_keys",
        "memory_attachments",
        "sync_connectors",
        "sync_cursors",
    )

    def __init__(
        self,
        dsn: str,
        embedding_dim: int = 1024,
        pool: Any | None = None,
    ) -> None:
        if (
            isinstance(embedding_dim, bool)
            or not isinstance(embedding_dim, int)
            or embedding_dim <= 0
        ):
            raise ValueError(f"embedding_dim must be a positive integer, got {embedding_dim}")
        self.dsn = dsn
        self.embedding_dim = int(embedding_dim)
        self._pool: Any | None = pool
        self._owns_pool: bool = pool is None
        self._pool_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._source_tenants: OrderedDict[str, str] = OrderedDict()

    def _get_pool_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if (
            self._pool_lock is None
            or self._pool_lock[0] is not loop
            or self._pool_lock[0].is_closed()
        ):
            lock = asyncio.Lock()
            self._pool_lock = (loop, lock)
            return lock
        return self._pool_lock[1]

    async def _open_pool_unlocked(self) -> Any:
        if self._pool is None:
            pool = AsyncConnectionPool(
                conninfo=self.dsn,
                open=False,
                configure=register_vector_async,
            )
            await pool.open()
            self._pool = pool
        return self._pool

    async def _ensure_pool(self) -> Any:
        if self._pool is not None:
            return self._pool
        async with self._get_pool_lock():
            return await self._open_pool_unlocked()

    @asynccontextmanager
    async def _tenant_tx(self, tenant_id: str) -> AsyncIterator[Any]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT set_config('app.tenant_id', %s, true)",
                        (tenant_id,),
                    )
                    yield cur

    def _assert_embedding_dim(self, vec: list[float]) -> None:
        if len(vec) != self.embedding_dim:
            raise EmbeddingDimensionError(
                f"Expected embedding dimension {self.embedding_dim}, got {len(vec)}"
            )

    def _remember_source_tenant(self, source_id: str, tenant_id: str) -> None:
        self._source_tenants[source_id] = tenant_id
        self._source_tenants.move_to_end(source_id)
        while len(self._source_tenants) > _SOURCE_TENANT_CACHE_MAX:
            self._source_tenants.popitem(last=False)

    async def _load_source_ids(
        self, cur: Any, tenant_id: str, memory_ids: list[str]
    ) -> dict[str, list[str]]:
        if not memory_ids:
            return {}
        await cur.execute(
            """
            SELECT memory_id, source_id
            FROM memory_provenance
            WHERE tenant_id = %s AND memory_id = ANY(%s)
            ORDER BY created_at ASC, source_id ASC
            """,
            (tenant_id, memory_ids),
        )
        rows = await cur.fetchall()
        mapping: dict[str, list[str]] = {mid: [] for mid in memory_ids}
        for r in rows:
            mapping[r["memory_id"]].append(r["source_id"])
        return mapping

    async def _hydrate_items(
        self, cur: Any, tenant_id: str, rows: list[dict[str, Any]]
    ) -> list[MemoryItem]:
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        prov_map = await self._load_source_ids(cur, tenant_id, ids)
        return [_row_to_item(r, prov_map.get(r["id"], [])) for r in rows]

    async def init_schema(self) -> None:
        ddl = render_postgres_migration_sql(self.embedding_dim)
        if self._pool is None:
            async with self._get_pool_lock():
                if self._pool is None:
                    # Bootstrap extension vector before pool runs register_vector_async.
                    async with await psycopg.AsyncConnection.connect(
                        self.dsn, autocommit=True
                    ) as conn:
                        await conn.execute(ddl)
                    await self._open_pool_unlocked()
                    return

        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(ddl)

    async def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
            self._pool = None

    async def _ensure_space_in_tx(
        self, cur: Any, ctx: RequestContext, space: SpaceRecord
    ) -> SpaceRecord:
        await cur.execute(
            """
            INSERT INTO spaces (
                id, tenant_id, kind, owner_id, default_visibility, config_json, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, id) DO NOTHING
            """,
            (
                space.id,
                ctx.tenant_id,
                space.kind.value,
                space.owner_id,
                space.default_visibility.value,
                json.dumps(space.config, ensure_ascii=False),
                _ensure_utc(space.created_at) or utc_now(),
            ),
        )
        await cur.execute(
            "SELECT * FROM spaces WHERE tenant_id = %s AND id = %s",
            (ctx.tenant_id, space.id),
        )
        row = await cur.fetchone()
        assert row is not None
        return _row_to_space(row)

    async def ensure_space(self, ctx: RequestContext, space: SpaceRecord) -> SpaceRecord:
        if space.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant space operation denied")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            return await self._ensure_space_in_tx(cur, ctx, space)

    async def get_space(self, ctx: RequestContext, space_id: str) -> SpaceRecord | None:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT * FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            row = await cur.fetchone()
            return _row_to_space(row) if row is not None else None

    async def can_write_space(self, ctx: RequestContext, space_id: str) -> bool:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT
                    sp.kind,
                    sp.owner_id,
                    EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = sp.tenant_id
                          AND a.space_id = sp.id
                          AND a.principal_id = %s
                          AND a.permission IN ('write', 'admin')
                    ) AS has_write_acl
                FROM spaces sp
                WHERE sp.tenant_id = %s AND sp.id = %s
                LIMIT 1
                """,
                (ctx.user_id, ctx.tenant_id, space_id),
            )
            row = await cur.fetchone()
        return eval_space_write_access(ctx, space_id, row)

    async def grant_acl(self, ctx: RequestContext, entry: AclEntry) -> AclEntry:
        if entry.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant ACL grant denied")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, entry.space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, entry.space_id, space_row):
                raise PermissionError(f"ACL grant denied for space {entry.space_id!r}")
            await cur.execute(
                """
                INSERT INTO memory_acl (
                    id, tenant_id, space_id, resource_uri_prefix,
                    principal_id, role, permission, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, space_id, resource_uri_prefix, principal_id)
                DO UPDATE SET role = EXCLUDED.role, permission = EXCLUDED.permission
                RETURNING *
                """,
                (
                    entry.id,
                    ctx.tenant_id,
                    entry.space_id,
                    entry.resource_uri_prefix,
                    entry.principal_id,
                    entry.role,
                    entry.permission.value,
                    _ensure_utc(entry.created_at) or utc_now(),
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return _row_to_acl(row)

    async def list_acl(self, ctx: RequestContext, space_id: str) -> list[AclEntry]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"ACL list denied for space {space_id!r}")
            await cur.execute(
                """
                SELECT * FROM memory_acl
                WHERE tenant_id = %s AND space_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (ctx.tenant_id, space_id),
            )
            rows = await cur.fetchall()
            return [_row_to_acl(r) for r in rows]

    async def _save_source_no_ref_in_tx(
        self, cur: Any, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        normalized_source = (
            source.model_copy(update={"external_ref": None})
            if source.external_ref is not None
            else source
        )
        await cur.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = %s AND space_id = %s AND subject_id = %s
              AND content_hash = %s AND external_ref IS NULL AND deleted_at IS NULL
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                normalized_source.space_id,
                normalized_source.subject_id,
                normalized_source.content_hash,
            ),
        )
        pre_existing = await cur.fetchone()
        if pre_existing is not None:
            return _row_to_source(pre_existing), False

        await cur.execute(
            """
            INSERT INTO memory_sources (
                id, tenant_id, space_id, subject_id, agent_id, kind, external_ref,
                content, content_hash, pii_redacted, matched_guard_rules_json,
                trust_level, visibility, uri_hint, occurred_at, operation_id,
                extract_status, metadata_json, created_at, deleted_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (tenant_id, space_id, subject_id, content_hash)
            WHERE external_ref IS NULL AND deleted_at IS NULL
            DO NOTHING
            RETURNING *
            """,
            (
                normalized_source.id,
                ctx.tenant_id,
                normalized_source.space_id,
                normalized_source.subject_id,
                normalized_source.agent_id,
                normalized_source.kind,
                None,
                normalized_source.content,
                normalized_source.content_hash,
                bool(normalized_source.pii_redacted),
                json.dumps(normalized_source.matched_guard_rules, ensure_ascii=False),
                normalized_source.trust_level,
                normalized_source.visibility.value,
                normalized_source.uri_hint,
                _ensure_utc(normalized_source.occurred_at) or utc_now(),
                normalized_source.operation_id,
                normalized_source.extract_status.value,
                json.dumps(normalized_source.metadata, ensure_ascii=False),
                _ensure_utc(normalized_source.created_at) or utc_now(),
                _ensure_utc(normalized_source.deleted_at),
            ),
        )
        inserted = await cur.fetchone()
        if inserted is not None:
            return _row_to_source(inserted), True

        await cur.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = %s AND space_id = %s AND subject_id = %s
              AND content_hash = %s AND external_ref IS NULL AND deleted_at IS NULL
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                normalized_source.space_id,
                normalized_source.subject_id,
                normalized_source.content_hash,
            ),
        )
        existing = await cur.fetchone()
        assert existing is not None
        return _row_to_source(existing), False

    async def _save_source_by_external_ref_in_tx(
        self, cur: Any, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        ext_ref = _normalize_external_ref(source.external_ref)
        if ext_ref is None:
            return await self._save_source_no_ref_in_tx(cur, ctx, source)
        normalized_source = (
            source.model_copy(update={"external_ref": ext_ref})
            if ext_ref != source.external_ref
            else source
        )
        await cur.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = %s AND space_id = %s AND kind = %s
              AND external_ref = %s AND deleted_at IS NULL
            LIMIT 1
            """,
            (ctx.tenant_id, normalized_source.space_id, normalized_source.kind, ext_ref),
        )
        pre_existing = await cur.fetchone()
        if pre_existing is not None:
            return _row_to_source(pre_existing), False

        await cur.execute(
            """
            INSERT INTO memory_sources (
                id, tenant_id, space_id, subject_id, agent_id, kind, external_ref,
                content, content_hash, pii_redacted, matched_guard_rules_json,
                trust_level, visibility, uri_hint, occurred_at, operation_id,
                extract_status, metadata_json, created_at, deleted_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (tenant_id, space_id, kind, external_ref)
            WHERE external_ref IS NOT NULL AND deleted_at IS NULL
            DO NOTHING
            RETURNING *
            """,
            (
                normalized_source.id,
                ctx.tenant_id,
                normalized_source.space_id,
                normalized_source.subject_id,
                normalized_source.agent_id,
                normalized_source.kind,
                ext_ref,
                normalized_source.content,
                normalized_source.content_hash,
                bool(normalized_source.pii_redacted),
                json.dumps(normalized_source.matched_guard_rules, ensure_ascii=False),
                normalized_source.trust_level,
                normalized_source.visibility.value,
                normalized_source.uri_hint,
                _ensure_utc(normalized_source.occurred_at) or utc_now(),
                normalized_source.operation_id,
                normalized_source.extract_status.value,
                json.dumps(normalized_source.metadata, ensure_ascii=False),
                _ensure_utc(normalized_source.created_at) or utc_now(),
                _ensure_utc(normalized_source.deleted_at),
            ),
        )
        inserted = await cur.fetchone()
        if inserted is not None:
            return _row_to_source(inserted), True

        await cur.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = %s AND space_id = %s AND kind = %s
              AND external_ref = %s AND deleted_at IS NULL
            LIMIT 1
            """,
            (ctx.tenant_id, normalized_source.space_id, normalized_source.kind, ext_ref),
        )
        existing = await cur.fetchone()
        assert existing is not None
        return _row_to_source(existing), False

    async def save_source(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        if source.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant source write denied")
        ext_ref = _normalize_external_ref(source.external_ref)
        if ext_ref is not None:
            normalized = (
                source.model_copy(update={"external_ref": ext_ref})
                if ext_ref != source.external_ref
                else source
            )
            return await self.save_source_by_external_ref(ctx, normalized)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            saved, created = await self._save_source_no_ref_in_tx(cur, ctx, source)
        self._remember_source_tenant(saved.id, ctx.tenant_id)
        return saved, created

    async def save_source_by_external_ref(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        if source.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant source write denied")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            saved, created = await self._save_source_by_external_ref_in_tx(cur, ctx, source)
        self._remember_source_tenant(saved.id, ctx.tenant_id)
        return saved, created

    async def claim_pending_sources(
        self, tenant_id: str, space_id: str, subject_id: str, limit: int = 20
    ) -> list[MemorySource]:
        if limit <= 0:
            return []
        async with self._tenant_tx(tenant_id) as cur:
            await cur.execute(
                """
                WITH to_claim AS (
                    SELECT id
                    FROM memory_sources
                    WHERE tenant_id = %s AND space_id = %s AND subject_id = %s
                      AND extract_status = 'pending' AND deleted_at IS NULL
                    ORDER BY created_at ASC, occurred_at ASC, id ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE memory_sources s
                SET extract_status = 'processing'
                FROM to_claim
                WHERE s.id = to_claim.id AND s.tenant_id = %s
                RETURNING s.*
                """,
                (tenant_id, space_id, subject_id, limit, tenant_id),
            )
            rows = await cur.fetchall()
            if not rows:
                return []
            rows.sort(
                key=lambda r: (
                    _parse_dt(r["created_at"]) or utc_now(),
                    _parse_dt(r["occurred_at"]) or utc_now(),
                    r["id"],
                )
            )
            claimed: list[MemorySource] = []
            for row in rows:
                src = _row_to_source(row)
                src.extract_status = ExtractStatus.PROCESSING
                self._remember_source_tenant(src.id, tenant_id)
                claimed.append(src)
            return claimed

    async def mark_sources_status(
        self,
        source_ids: list[str],
        status: ExtractStatus,
        tenant_id: str | None = None,
    ) -> None:
        if not source_ids:
            return None

        grouped: dict[str, list[str]] = {}
        if tenant_id is not None:
            grouped[tenant_id] = list(source_ids)
        else:
            for sid in source_ids:
                resolved = self._source_tenants.get(sid)
                if resolved is None:
                    raise ValueError(
                        f"Cannot resolve tenant_id for source_id={sid!r} under PostgreSQL RLS; "
                        "pass tenant_id explicitly or claim/save source via this repository first."
                    )
                grouped.setdefault(resolved, []).append(sid)

        for tid, ids_for_tid in grouped.items():
            async with self._tenant_tx(tid) as cur:
                await cur.execute(
                    """
                    UPDATE memory_sources
                    SET extract_status = %s
                    WHERE tenant_id = %s AND id = ANY(%s)
                    """,
                    (status.value, tid, ids_for_tid),
                )

    async def list_active_memories_for_subject(
        self, ctx: RequestContext, space_id: str, subject_id: str, limit: int = 50
    ) -> list[MemoryItem]:
        if limit <= 0:
            return []
        acl_sql, acl_params = _acl_clause(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = %s AND m.space_id = %s AND m.user_id = %s
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                ORDER BY m.recorded_at ASC, m.valid_from ASC, m.id ASC
                LIMIT %s
                """,
                [ctx.tenant_id, space_id, subject_id, *acl_params, limit],
            )
            rows = await cur.fetchall()
            return await self._hydrate_items(cur, ctx.tenant_id, rows)

    async def find_active_by_hash(
        self, ctx: RequestContext, space_id: str, subject_id: str, content_hash: str
    ) -> MemoryItem | None:
        if not content_hash:
            return None
        acl_sql, acl_params = _acl_clause(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = %s AND m.space_id = %s AND m.user_id = %s
                  AND m.layer = 'L1_fact'
                  AND m.content_hash = %s
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, subject_id, content_hash, *acl_params],
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return (await self._hydrate_items(cur, ctx.tenant_id, [row]))[0]

    async def reinforce_memory(
        self, ctx: RequestContext, memory_id: str, source_ids: list[str]
    ) -> MemoryItem | None:
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        now_utc = utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.id = %s AND m.tenant_id = %s
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                LIMIT 1
                FOR UPDATE
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            )
            row = await cur.fetchone()
            if row is None:
                return None

            new_proof = int(row["proof_count"]) + 1
            new_ver = int(row["version"]) + 1
            await cur.execute(
                """
                UPDATE memory_items
                SET proof_count = %s, version = %s
                WHERE id = %s AND tenant_id = %s
                RETURNING *
                """,
                (new_proof, new_ver, memory_id, ctx.tenant_id),
            )
            updated = await cur.fetchone()
            assert updated is not None

            for sid in source_ids:
                await cur.execute(
                    """
                    INSERT INTO memory_provenance (
                        tenant_id, memory_id, source_id, parent_memory_id, created_at
                    ) VALUES (%s, %s, %s, NULL, %s)
                    ON CONFLICT (memory_id, source_id) DO NOTHING
                    """,
                    (ctx.tenant_id, memory_id, sid, now_utc),
                )

            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    memory_id,
                    "reinforced",
                    "duplicate_fact_reinforced",
                    ctx.user_id,
                    json.dumps(
                        {"proof_count": int(row["proof_count"]), "version": int(row["version"])}
                    ),
                    json.dumps({"proof_count": new_proof, "version": new_ver}),
                    now_utc,
                ),
            )
            return (await self._hydrate_items(cur, ctx.tenant_id, [updated]))[0]

    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        if item.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant memory write denied")
        self._assert_embedding_dim(embedding)
        fts_tokens = item.fts_tokens or tokenize_for_fts(item.text)
        now_utc = utc_now()
        vec_param = Vector(embedding)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT * FROM memory_items WHERE id = %s FOR UPDATE",
                (item.id,),
            )
            existing = await cur.fetchone()
            if existing is not None:
                if existing["tenant_id"] != ctx.tenant_id:
                    raise PermissionError("Cross-tenant memory overwrite denied")
                write_acl_sql, write_acl_params = _acl_clause(ctx, write=True)
                await cur.execute(
                    f"""
                    SELECT 1 FROM memory_items m
                    WHERE m.id = %s AND m.tenant_id = %s AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [item.id, ctx.tenant_id, *write_acl_params],
                )
                authorized = await cur.fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for existing memory item")

            is_update = existing is not None
            next_version = (
                max(item.version, int(existing["version"]) + 1) if existing else item.version
            )
            before_json = (
                json.dumps(
                    {
                        "text": existing["text"],
                        "status": existing["status"],
                        "version": int(existing["version"]),
                    },
                    ensure_ascii=False,
                )
                if existing is not None
                else None
            )

            try:
                await cur.execute(
                    """
                    INSERT INTO memory_items (
                        id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                        layer, fact_type, text, summary_l0, content_hash, fts_tokens, embedding,
                        attrs_json, valid_from, valid_to, recorded_at, expired_at, mentioned_at,
                        confidence, proof_count, status, extractor_model, prompt_version, version
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        space_id = EXCLUDED.space_id,
                        user_id = EXCLUDED.user_id,
                        agent_id = EXCLUDED.agent_id,
                        visibility = EXCLUDED.visibility,
                        uri_path = EXCLUDED.uri_path,
                        layer = EXCLUDED.layer,
                        fact_type = EXCLUDED.fact_type,
                        text = EXCLUDED.text,
                        summary_l0 = EXCLUDED.summary_l0,
                        content_hash = EXCLUDED.content_hash,
                        fts_tokens = EXCLUDED.fts_tokens,
                        embedding = EXCLUDED.embedding,
                        attrs_json = EXCLUDED.attrs_json,
                        valid_from = EXCLUDED.valid_from,
                        valid_to = EXCLUDED.valid_to,
                        recorded_at = EXCLUDED.recorded_at,
                        expired_at = EXCLUDED.expired_at,
                        mentioned_at = EXCLUDED.mentioned_at,
                        confidence = EXCLUDED.confidence,
                        proof_count = EXCLUDED.proof_count,
                        status = EXCLUDED.status,
                        extractor_model = EXCLUDED.extractor_model,
                        prompt_version = EXCLUDED.prompt_version,
                        version = EXCLUDED.version
                    RETURNING *
                    """,
                    (
                        item.id,
                        ctx.tenant_id,
                        item.space_id,
                        item.user_id,
                        item.agent_id,
                        item.visibility.value,
                        item.uri_path,
                        item.layer.value,
                        item.fact_type.value,
                        item.text,
                        item.summary_l0,
                        item.content_hash,
                        fts_tokens,
                        vec_param,
                        json.dumps(item.attrs, ensure_ascii=False),
                        _ensure_utc(item.valid_from) or now_utc,
                        _ensure_utc(item.valid_to),
                        _ensure_utc(item.recorded_at) or now_utc,
                        _ensure_utc(item.expired_at),
                        _ensure_utc(item.mentioned_at) or now_utc,
                        float(item.confidence),
                        int(item.proof_count),
                        item.status.value,
                        item.extractor_model,
                        item.prompt_version,
                        int(next_version),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant memory overwrite denied") from exc

            stored = await cur.fetchone()
            assert stored is not None

            for sid in item.source_ids:
                await cur.execute(
                    """
                    INSERT INTO memory_provenance (
                        tenant_id, memory_id, source_id, parent_memory_id, created_at
                    ) VALUES (%s, %s, %s, NULL, %s)
                    ON CONFLICT (memory_id, source_id) DO NOTHING
                    """,
                    (ctx.tenant_id, item.id, sid, now_utc),
                )

            after_json = json.dumps(
                {
                    "text": item.text,
                    "status": item.status.value,
                    "version": int(next_version),
                },
                ensure_ascii=False,
            )
            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    item.id,
                    "updated" if is_update else "created",
                    "",
                    ctx.user_id,
                    before_json,
                    after_json,
                    now_utc,
                ),
            )
            return (await self._hydrate_items(cur, ctx.tenant_id, [stored]))[0]

    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        valid_to_utc = _ensure_utc(valid_to) or utc_now()
        expired_utc = utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.id = %s AND m.tenant_id = %s AND m.status = 'active'
                  AND {acl_sql}
                LIMIT 1
                FOR UPDATE
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            )
            row = await cur.fetchone()
            if row is None:
                return False

            new_ver = int(row["version"]) + 1
            await cur.execute(
                """
                UPDATE memory_items
                SET valid_to = %s, expired_at = %s, status = 'invalidated', version = %s
                WHERE id = %s AND tenant_id = %s
                """,
                (valid_to_utc, expired_utc, new_ver, memory_id, ctx.tenant_id),
            )
            prev_valid_to = _parse_dt(row["valid_to"])
            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    memory_id,
                    "invalidated",
                    reason,
                    ctx.user_id,
                    json.dumps(
                        {
                            "status": row["status"],
                            "valid_to": (
                                prev_valid_to.isoformat() if prev_valid_to is not None else None
                            ),
                            "version": int(row["version"]),
                        }
                    ),
                    json.dumps(
                        {
                            "status": MemoryStatus.INVALIDATED.value,
                            "valid_to": valid_to_utc.isoformat(),
                            "expired_at": expired_utc.isoformat(),
                            "version": new_ver,
                        }
                    ),
                    expired_utc,
                ),
            )
            return True

    async def get_memory(self, ctx: RequestContext, memory_id: str) -> MemoryItem | None:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.id = %s
                  AND m.tenant_id = %s
                  AND m.status != 'deleted'
                  AND ({acl_sql})
                LIMIT 1
                """,
                (memory_id, ctx.tenant_id, *acl_params),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return (await self._hydrate_items(cur, ctx.tenant_id, [row]))[0]

    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        acl_sql, acl_params = _acl_clause(ctx)
        src_acl_sql, src_acl_params = _source_acl_clause(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT 1
                FROM memory_items m
                WHERE m.id = %s AND m.tenant_id = %s AND m.status != 'deleted'
                  AND {acl_sql}
                LIMIT 1
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            )
            authorized = await cur.fetchone()
            if authorized is None:
                return []

            await cur.execute(
                f"""
                SELECT s.*
                FROM memory_sources s
                JOIN memory_provenance p
                  ON p.source_id = s.id AND p.tenant_id = s.tenant_id
                JOIN memory_items m
                  ON m.id = p.memory_id AND m.tenant_id = p.tenant_id
                WHERE p.tenant_id = %s AND p.memory_id = %s
                  AND m.status != 'deleted'
                  AND s.deleted_at IS NULL
                  AND {src_acl_sql}
                ORDER BY s.occurred_at ASC, s.created_at ASC, s.id ASC
                """,
                [ctx.tenant_id, memory_id, *src_acl_params],
            )
            rows = await cur.fetchall()
            return [_row_to_source(r) for r in rows]

    async def get_revisions(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemoryRevision]:
        acl_sql, acl_params = _acl_clause(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT 1
                FROM memory_items m
                WHERE m.id = %s AND m.tenant_id = %s AND m.status != 'deleted'
                  AND {acl_sql}
                LIMIT 1
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            )
            authorized = await cur.fetchone()
            if authorized is None:
                return []

            await cur.execute(
                """
                SELECT * FROM memory_revisions
                WHERE tenant_id = %s AND memory_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (ctx.tenant_id, memory_id),
            )
            rows = await cur.fetchall()
            return [_row_to_revision(r) for r in rows]

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        is_admin = 1 if "admin" in ctx.roles else 0
        personal_space = f"personal:{ctx.user_id}"
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT up.*
                FROM user_profiles up
                LEFT JOIN spaces sp
                  ON sp.tenant_id = up.tenant_id AND sp.id = up.space_id
                WHERE up.tenant_id = %s AND up.space_id = %s AND up.subject_id = %s
                  AND (
                      CASE
                          WHEN (
                              sp.kind = 'personal'
                              OR (
                                  sp.id IS NULL
                                  AND (
                                      up.space_id = 'personal'
                                      OR LEFT(up.space_id, 9) = 'personal:'
                                  )
                              )
                          )
                          THEN (
                              %s = up.subject_id
                              AND (
                                  (sp.id IS NOT NULL AND sp.owner_id = %s)
                                  OR (
                                      sp.id IS NULL
                                      AND (up.space_id = 'personal' OR up.space_id = %s)
                                  )
                              )
                          )
                          ELSE (
                              %s = up.subject_id
                              OR %s = 1
                              OR sp.owner_id = %s
                              OR EXISTS (
                                  SELECT 1 FROM memory_acl a
                                  WHERE a.tenant_id = up.tenant_id
                                    AND a.space_id = up.space_id
                                    AND a.principal_id = %s
                                    AND a.permission IN ('read', 'write', 'admin')
                              )
                          )
                      END
                  )
                LIMIT 1
                """,
                (
                    ctx.tenant_id,
                    space_id,
                    subject_id,
                    ctx.user_id,
                    ctx.user_id,
                    personal_space,
                    ctx.user_id,
                    is_admin,
                    ctx.user_id,
                    ctx.user_id,
                ),
            )
            row = await cur.fetchone()
            return _row_to_profile(row) if row is not None else None

    async def save_profile(self, ctx: RequestContext, profile: UserProfile) -> UserProfile:
        if profile.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant profile write denied")
        updated_utc = _ensure_utc(profile.updated_at) or utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT
                    sp.kind,
                    sp.owner_id,
                    EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = sp.tenant_id
                          AND a.space_id = sp.id
                          AND a.principal_id = %s
                          AND a.permission IN ('write', 'admin')
                    ) AS has_write_acl
                FROM spaces sp
                WHERE sp.tenant_id = %s AND sp.id = %s
                LIMIT 1
                """,
                (ctx.user_id, ctx.tenant_id, profile.space_id),
            )
            space_row = await cur.fetchone()
            if not eval_profile_write_access(ctx, profile, space_row):
                raise PermissionError("Profile write ACL denied")

            await cur.execute(
                """
                INSERT INTO user_profiles (
                    id, tenant_id, space_id, subject_id,
                    static_facts_json, dynamic_context_json, rendered_md, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, space_id, subject_id)
                DO UPDATE SET
                    static_facts_json = EXCLUDED.static_facts_json,
                    dynamic_context_json = EXCLUDED.dynamic_context_json,
                    rendered_md = EXCLUDED.rendered_md,
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (
                    f"prof_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    profile.space_id,
                    profile.subject_id,
                    json.dumps(profile.static_facts, ensure_ascii=False),
                    json.dumps(profile.dynamic_context, ensure_ascii=False),
                    profile.rendered_md,
                    updated_utc,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return _row_to_profile(row)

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
        self._assert_embedding_dim(query_embedding)
        if top_k <= 0 or recall_filters_are_empty(filters):
            return []

        temp_sql, temp_params = _temporal_clause(as_of)
        acl_sql, acl_params = _acl_clause(ctx)
        filter_clauses, filter_params = build_recall_filter_sql(filters, pg=True)

        shared_clauses = [
            "m.tenant_id = %s",
            "m.space_id = %s",
            temp_sql,
            acl_sql,
            *filter_clauses,
        ]
        shared_params: list[Any] = [
            ctx.tenant_id,
            space_id,
            *temp_params,
            *acl_params,
            *filter_params,
        ]
        if uri_prefix:
            shared_clauses.append("LEFT(m.uri_path, LENGTH(%s)) = %s")
            shared_params.extend([uri_prefix, uri_prefix])
        shared_where = " AND ".join(shared_clauses)

        candidate_limit = max(top_k * 5, 50)
        vec_param = Vector(query_embedding)
        pg_tsquery = build_pg_tsquery(query)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*, (m.embedding <=> %s) AS _vec_dist
                FROM memory_items m
                WHERE {shared_where}
                  AND m.embedding IS NOT NULL
                ORDER BY m.embedding <=> %s ASC
                LIMIT %s
                """,
                [vec_param, *shared_params, vec_param, candidate_limit],
            )
            vec_rows = await cur.fetchall()

            fts_rows: list[dict[str, Any]] = []
            if pg_tsquery:
                await cur.execute(
                    f"""
                    SELECT m.*, ts_rank_cd(m.fts_tsv, to_tsquery('simple', %s)) AS _fts_score
                    FROM memory_items m
                    WHERE {shared_where}
                      AND m.fts_tsv @@ to_tsquery('simple', %s)
                    ORDER BY _fts_score DESC, m.recorded_at ASC, m.id ASC
                    LIMIT %s
                    """,
                    [pg_tsquery, *shared_params, pg_tsquery, candidate_limit],
                )
                fts_rows = await cur.fetchall()

            rrf_scores: dict[str, float] = {}
            rows_by_id: dict[str, dict[str, Any]] = {}

            for rank, row in enumerate(vec_rows, start=1):
                mid = row["id"]
                rows_by_id[mid] = row
                rrf_scores[mid] = rrf_scores.get(mid, 0.0) + 1.0 / (_RRF_K + rank)

            for rank, row in enumerate(fts_rows, start=1):
                mid = row["id"]
                rows_by_id.setdefault(mid, row)
                rrf_scores[mid] = rrf_scores.get(mid, 0.0) + 1.0 / (_RRF_K + rank)

            if not rrf_scores:
                return []

            ranked_ids = sorted(
                rrf_scores,
                key=lambda mid: (
                    -rrf_scores[mid],
                    _parse_dt(rows_by_id[mid]["recorded_at"]) or utc_now(),
                    mid,
                ),
            )[:top_k]
            ordered_rows = [rows_by_id[mid] for mid in ranked_ids]
            return await self._hydrate_items(cur, ctx.tenant_id, ordered_rows)

    async def list_by_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri_prefix: str,
        as_of: datetime | None = None,
    ) -> list[MemoryItem]:
        temp_sql, temp_params = _temporal_clause(as_of)
        acl_sql, acl_params = _acl_clause(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = %s AND m.space_id = %s
                  AND LEFT(m.uri_path, LENGTH(%s)) = %s
                  AND {temp_sql}
                  AND {acl_sql}
                ORDER BY m.uri_path ASC, m.valid_from DESC, m.id ASC
                """,
                [ctx.tenant_id, space_id, uri_prefix, uri_prefix, *temp_params, *acl_params],
            )
            rows = await cur.fetchall()
            return await self._hydrate_items(cur, ctx.tenant_id, rows)

    async def _collect_subject_erasure_memory_ids(
        self,
        cur: Any,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
        *,
        exclude_personal: bool,
    ) -> tuple[list[str], set[str]]:
        """Collect owned subject memories + transitive derived L2_observation closure."""
        items_filter = build_erase_space_filter(
            "memory_items", space_id, exclude_personal=exclude_personal, pg=True
        )
        subject_params: list[Any] = (
            [tenant_id, subject_id, space_id] if space_id is not None else [tenant_id, subject_id]
        )
        await cur.execute(
            f"""
            SELECT memory_items.id
            FROM memory_items
            WHERE memory_items.tenant_id = %s
              AND memory_items.user_id = %s{items_filter}
            """,
            subject_params,
        )
        erased_memory_ids: list[str] = [str(r["id"]) for r in await cur.fetchall()]
        own_memory_set: set[str] = set(erased_memory_ids)
        seen_erased: set[str] = set(erased_memory_ids)
        derived_filter = build_erase_space_filter(
            "m", space_id, exclude_personal=exclude_personal, pg=True
        )
        source_erasure_filter = build_erase_space_filter(
            "s", space_id, exclude_personal=exclude_personal, pg=True
        )

        # Seed derived L2_observation rows citing any erased subject memory_sources
        # (handles dedup-merged shared sources and cases where own_mem_rows is empty).
        source_derived_params: list[Any] = [tenant_id]
        if space_id is not None:
            source_derived_params.append(space_id)
        source_derived_params.append(subject_id)
        if space_id is not None:
            source_derived_params.append(space_id)
        source_derived_params.append(subject_id)
        await cur.execute(
            f"""
            SELECT m.id
            FROM memory_items m
            WHERE m.tenant_id = %s
              AND m.layer = 'L2_observation'{derived_filter}
              AND (
                  EXISTS (
                      SELECT 1
                      FROM memory_provenance p
                      JOIN memory_sources s
                        ON s.tenant_id = p.tenant_id AND s.id = p.source_id
                      WHERE p.tenant_id = m.tenant_id
                        AND p.memory_id = m.id
                        AND s.subject_id = %s{source_erasure_filter}
                  )
                  OR (
                      jsonb_typeof(m.attrs_json -> 'derived_from_subjects') = 'array'
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements_text(
                              CASE
                                  WHEN jsonb_typeof(
                                      m.attrs_json -> 'derived_from_subjects'
                                  ) = 'array'
                                  THEN m.attrs_json -> 'derived_from_subjects'
                                  ELSE '[]'::jsonb
                              END
                          ) AS je(val)
                          WHERE je.val = %s
                      )
                  )
              )
            """,
            source_derived_params,
        )
        for drow in await cur.fetchall():
            did = str(drow["id"])
            if did not in seen_erased:
                seen_erased.add(did)
                erased_memory_ids.append(did)

        frontier = list(erased_memory_ids)
        while frontier:
            derived_params: list[Any] = [tenant_id]
            if space_id is not None:
                derived_params.append(space_id)
            derived_params.extend([list(frontier), list(frontier)])
            await cur.execute(
                f"""
                SELECT m.id
                FROM memory_items m
                WHERE m.tenant_id = %s
                  AND m.layer = 'L2_observation'{derived_filter}
                  AND (
                      EXISTS (
                          SELECT 1 FROM memory_provenance p
                          WHERE p.tenant_id = m.tenant_id
                            AND p.memory_id = m.id
                            AND p.parent_memory_id = ANY(%s)
                      )
                      OR (
                          jsonb_typeof(m.attrs_json -> 'parent_memory_ids') = 'array'
                          AND EXISTS (
                              SELECT 1 FROM jsonb_array_elements_text(
                                  CASE
                                      WHEN jsonb_typeof(
                                          m.attrs_json -> 'parent_memory_ids'
                                      ) = 'array'
                                      THEN m.attrs_json -> 'parent_memory_ids'
                                      ELSE '[]'::jsonb
                                  END
                              ) AS je(val)
                              WHERE je.val = ANY(%s)
                          )
                      )
                  )
                """,
                derived_params,
            )
            next_frontier: list[str] = []
            for drow in await cur.fetchall():
                did = str(drow["id"])
                if did not in seen_erased:
                    seen_erased.add(did)
                    erased_memory_ids.append(did)
                    next_frontier.append(did)
            frontier = next_frontier
        return erased_memory_ids, own_memory_set

    async def cascade_erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        subject_params: list[Any] = (
            [ctx.tenant_id, subject_id, space_id]
            if space_id is not None
            else [ctx.tenant_id, subject_id]
        )

        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row: dict[str, Any] | None = None
            if space_id is not None:
                await cur.execute(
                    "SELECT kind, owner_id FROM spaces "
                    "WHERE tenant_id = %s AND id = %s LIMIT 1",
                    (ctx.tenant_id, space_id),
                )
                space_row = await cur.fetchone()
            if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                raise PermissionError(
                    "Only the subject owner or an authorized tenant admin "
                    "may erase subject data"
                )
            exclude_personal = space_id is None and ctx.user_id != subject_id
            items_filter = build_erase_space_filter(
                "memory_items", space_id, exclude_personal=exclude_personal, pg=True
            )
            sources_filter = build_erase_space_filter(
                "memory_sources", space_id, exclude_personal=exclude_personal, pg=True
            )
            profiles_filter = build_erase_space_filter(
                "user_profiles", space_id, exclude_personal=exclude_personal, pg=True
            )
            slots_filter = build_erase_space_filter(
                "memory_slots", space_id, exclude_personal=exclude_personal, pg=True
            )
            reviews_filter = build_erase_space_filter(
                "review_queue", space_id, exclude_personal=exclude_personal, pg=True
            )
            links_filter = build_erase_space_filter(
                "memory_links", space_id, exclude_personal=exclude_personal, pg=True
            )
            entities_filter = build_erase_space_filter(
                "entities", space_id, exclude_personal=exclude_personal, pg=True
            )
            blobs_filter = build_erase_space_filter(
                "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=True
            )
            resources_filter = build_erase_space_filter(
                "memory_resources", space_id, exclude_personal=exclude_personal, pg=True
            )
            chunks_filter = build_erase_space_filter(
                "resource_chunks", space_id, exclude_personal=exclude_personal, pg=True
            )
            tags_filter = build_erase_space_filter(
                "memory_tags", space_id, exclude_personal=exclude_personal, pg=True
            )
            scoped_prefix_params: list[Any] = (
                [ctx.tenant_id, space_id] if space_id is not None else [ctx.tenant_id]
            )

            erased_memory_ids, _ = await self._collect_subject_erasure_memory_ids(
                cur,
                ctx.tenant_id,
                space_id,
                subject_id,
                exclude_personal=exclude_personal,
            )

            await cur.execute(
                f"""
                DELETE FROM memory_provenance
                WHERE tenant_id = %s
                  AND (
                      memory_id = ANY(%s)
                      OR parent_memory_id = ANY(%s)
                      OR memory_id IN (
                          SELECT id FROM memory_items
                          WHERE tenant_id = %s AND user_id = %s{items_filter}
                      )
                      OR source_id IN (
                          SELECT id FROM memory_sources
                          WHERE tenant_id = %s AND subject_id = %s{sources_filter}
                      )
                  )
                """,
                [
                    ctx.tenant_id,
                    erased_memory_ids,
                    erased_memory_ids,
                    *subject_params,
                    *subject_params,
                ],
            )
            prov_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_revisions
                WHERE tenant_id = %s
                  AND (
                      memory_id = ANY(%s)
                      OR memory_id IN (
                          SELECT id FROM memory_items
                          WHERE tenant_id = %s AND user_id = %s{items_filter}
                      )
                      OR memory_id IN (
                          SELECT id FROM memory_slots
                          WHERE tenant_id = %s AND subject_id = %s{slots_filter}
                      )
                  )
                """,
                [ctx.tenant_id, erased_memory_ids, *subject_params, *subject_params],
            )
            rev_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_links
                WHERE tenant_id = %s{links_filter}
                  AND (
                      from_memory_id = ANY(%s)
                      OR to_memory_id = ANY(%s)
                      OR from_memory_id IN (
                          SELECT id FROM memory_items
                          WHERE tenant_id = %s AND user_id = %s{items_filter}
                      )
                      OR to_memory_id IN (
                          SELECT id FROM memory_items
                          WHERE tenant_id = %s AND user_id = %s{items_filter}
                      )
                      OR entity_id IN (
                          SELECT id FROM entities
                          WHERE tenant_id = %s AND visibility = 'private'
                            AND user_id = %s{entities_filter}
                      )
                  )
                """,
                [
                    *scoped_prefix_params,
                    erased_memory_ids,
                    erased_memory_ids,
                    *subject_params,
                    *subject_params,
                    *subject_params,
                ],
            )
            links_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_items
                WHERE tenant_id = %s{items_filter}
                  AND (user_id = %s OR id = ANY(%s))
                """,
                [*scoped_prefix_params, subject_id, erased_memory_ids],
            )
            items_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM cold_archive_blobs
                WHERE tenant_id = %s AND subject_id = %s{blobs_filter}
                """,
                subject_params,
            )
            archive_blobs_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_sources
                WHERE tenant_id = %s AND subject_id = %s{sources_filter}
                """,
                subject_params,
            )
            sources_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM user_profiles
                WHERE tenant_id = %s AND subject_id = %s{profiles_filter}
                """,
                subject_params,
            )
            profiles_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_slots
                WHERE tenant_id = %s AND subject_id = %s{slots_filter}
                """,
                subject_params,
            )
            slots_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM review_queue
                WHERE tenant_id = %s AND subject_id = %s{reviews_filter}
                """,
                subject_params,
            )
            reviews_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_tags
                WHERE tenant_id = %s{tags_filter}
                  AND (
                      subject_id = %s
                      OR (target_kind = 'memory' AND target_id = ANY(%s))
                      OR (
                          target_kind = 'resource'
                          AND target_id IN (
                              SELECT id FROM memory_resources
                              WHERE tenant_id = %s AND subject_id = %s{resources_filter}
                          )
                      )
                  )
                """,
                [*scoped_prefix_params, subject_id, erased_memory_ids, *subject_params],
            )
            tags_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM resource_chunks
                WHERE tenant_id = %s{chunks_filter}
                  AND (
                      subject_id = %s
                      OR resource_id IN (
                          SELECT id FROM memory_resources
                          WHERE tenant_id = %s AND subject_id = %s{resources_filter}
                      )
                  )
                """,
                [*scoped_prefix_params, subject_id, *subject_params],
            )
            chunks_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM memory_resources
                WHERE tenant_id = %s AND subject_id = %s{resources_filter}
                """,
                subject_params,
            )
            resources_count = max(0, int(cur.rowcount or 0))

            attrs_ref_sql = _pg_attrs_has_entity_id_sql("m", "= entities.id")
            await cur.execute(
                f"""
                DELETE FROM entities
                WHERE tenant_id = %s{entities_filter}
                  AND (
                      (visibility = 'private' AND user_id = %s)
                      OR (
                          user_id = %s
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_links l
                              WHERE l.tenant_id = entities.tenant_id
                                AND l.space_id = entities.space_id
                                AND l.entity_id = entities.id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_items m
                              WHERE m.tenant_id = entities.tenant_id
                                AND m.space_id = entities.space_id
                                AND {attrs_ref_sql}
                          )
                      )
                  )
                """,
                [*scoped_prefix_params, subject_id, subject_id],
            )
            entities_count = max(0, int(cur.rowcount or 0))

            mm_filter = build_erase_space_filter(
                "mental_models", space_id, exclude_personal=exclude_personal, pg=True
            )
            aliases_filter = build_erase_space_filter(
                "entity_aliases", space_id, exclude_personal=exclude_personal, pg=True
            )
            await cur.execute(
                f"""
                DELETE FROM mental_models
                WHERE tenant_id = %s AND user_id = %s{mm_filter}
                """,
                subject_params,
            )
            mm_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM entity_aliases
                WHERE tenant_id = %s{aliases_filter}
                  AND (
                      user_id = %s
                      OR NOT EXISTS (
                          SELECT 1 FROM entities e
                          WHERE e.tenant_id = entity_aliases.tenant_id
                            AND e.id = entity_aliases.entity_id
                      )
                  )
                """,
                [*scoped_prefix_params, subject_id],
            )
            aliases_count = max(0, int(cur.rowcount or 0))

            scoped_keys_filter = build_erase_space_filter(
                "scoped_api_keys", space_id, exclude_personal=exclude_personal, pg=True
            )
            await cur.execute(
                f"""
                DELETE FROM scoped_api_keys
                WHERE tenant_id = %s AND created_by = %s{scoped_keys_filter}
                """,
                subject_params,
            )
            scoped_keys_count = max(0, int(cur.rowcount or 0))

            attachments_filter = build_erase_space_filter(
                "memory_attachments", space_id, exclude_personal=exclude_personal, pg=True
            )
            await cur.execute(
                f"""
                DELETE FROM memory_attachments
                WHERE tenant_id = %s AND subject_id = %s{attachments_filter}
                """,
                subject_params,
            )
            attachments_count = max(0, int(cur.rowcount or 0))

            cursors_filter = build_erase_space_filter(
                "sync_cursors", space_id, exclude_personal=exclude_personal, pg=True
            )
            connectors_filter = build_erase_space_filter(
                "sync_connectors", space_id, exclude_personal=exclude_personal, pg=True
            )
            await cur.execute(
                f"""
                DELETE FROM sync_cursors
                WHERE tenant_id = %s{cursors_filter}
                  AND (
                      subject_id = %s
                      OR connector_id IN (
                          SELECT id FROM sync_connectors
                          WHERE tenant_id = %s AND subject_id = %s{connectors_filter}
                      )
                  )
                """,
                [*scoped_prefix_params, subject_id, *subject_params],
            )
            cursors_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                f"""
                DELETE FROM sync_connectors
                WHERE tenant_id = %s AND subject_id = %s{connectors_filter}
                """,
                subject_params,
            )
            connectors_count = max(0, int(cur.rowcount or 0))

            await cur.execute(
                """
                SELECT (
                    (
                        SELECT COUNT(*)
                        FROM cold_archive_blobs
                        WHERE tenant_id = %s AND subject_id = %s
                    ) + (
                        SELECT COUNT(*)
                        FROM memory_attachments
                        WHERE tenant_id = %s AND subject_id = %s
                          AND encrypted = TRUE AND status = 'active' AND deleted_at IS NULL
                    )
                ) AS cnt
                """,
                (ctx.tenant_id, subject_id, ctx.tenant_id, subject_id),
            )
            rem_row = await cur.fetchone()
            remaining_blobs = int(rem_row["cnt"]) if rem_row is not None else 0
            destroyed_keys_count = 0
            if remaining_blobs == 0:
                subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
                await cur.execute(
                    """
                    UPDATE subject_keys
                    SET wrapped_dek = '',
                        dek_nonce = '',
                        status = 'destroyed',
                        destroyed_at = COALESCE(destroyed_at, %s)
                    WHERE tenant_id = %s AND subject_id_hash = %s
                      AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                    """,
                    (utc_now(), ctx.tenant_id, subject_hash),
                )
                destroyed_keys_count = max(0, int(cur.rowcount or 0))

            return {
                "items": items_count,
                "sources": sources_count,
                "profiles": profiles_count,
                "provenance": prov_count,
                "revisions": rev_count,
                "slots": slots_count,
                "reviews": reviews_count,
                "memory_links": links_count,
                "entities": entities_count,
                "archive_blobs": archive_blobs_count,
                "memory_resources": resources_count,
                "resource_chunks": chunks_count,
                "memory_tags": tags_count,
                "mental_models": mm_count,
                "entity_aliases": aliases_count,
                "scoped_api_keys": scoped_keys_count,
                "memory_attachments": attachments_count,
                "sync_cursors": cursors_count,
                "sync_connectors": connectors_count,
                "destroyed_keys": destroyed_keys_count,
            }

    async def _fetch_space_write_row(
        self, cur: Any, ctx: RequestContext, space_id: str
    ) -> dict[str, Any] | None:
        await cur.execute(
            """
            SELECT
                sp.kind,
                sp.owner_id,
                EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = sp.tenant_id
                      AND a.space_id = sp.id
                      AND a.principal_id = %s
                      AND a.permission IN ('write', 'admin')
                ) AS has_write_acl
            FROM spaces sp
            WHERE sp.tenant_id = %s AND sp.id = %s
            LIMIT 1
            """,
            (ctx.user_id, ctx.tenant_id, space_id),
        )
        return await cur.fetchone()

    async def _assert_restricted_slot_writable(
        self, cur: Any, ctx: RequestContext, space_id: str, uri_path: str
    ) -> None:
        if "admin" in ctx.roles:
            return
        uri_match_sql = _pg_uri_prefix_match_sql("%s")
        await cur.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = %s AND a.space_id = %s
              AND a.principal_id = %s AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (ctx.tenant_id, space_id, ctx.user_id, uri_path, uri_path, uri_path),
        )
        authorized = await cur.fetchone()
        if authorized is None:
            raise PermissionError("Write ACL denied for restricted slot")

    async def _assert_existing_slot_writable(
        self,
        cur: Any,
        ctx: RequestContext,
        existing: dict[str, Any],
        *,
        verified_restricted_uri: str | None = None,
    ) -> None:
        vis = existing["visibility"]
        if vis == Visibility.PRIVATE.value and existing["subject_id"] != ctx.user_id:
            raise PermissionError("Cannot modify another user's private slot")
        if vis == Visibility.AGENT.value and existing["agent_id"] != ctx.agent_id:
            raise PermissionError("Cannot modify another agent's slot")
        if vis == Visibility.RESTRICTED.value and existing["uri_path"] != verified_restricted_uri:
            await self._assert_restricted_slot_writable(
                cur, ctx, existing["space_id"], existing["uri_path"]
            )

    async def _upsert_slot_in_tx(
        self,
        cur: Any,
        ctx: RequestContext,
        slot: MemorySlot,
        *,
        expected_version: int | None = None,
        reason: str = "",
        acquire_lock: bool = True,
        schema_validator: Callable[[MemorySlot, SlotSchemaSpec | None], None] | None = None,
    ) -> MemorySlot:
        now_utc = utc_now()
        new_valid_from = _ensure_utc(slot.valid_from) or now_utc
        updated_by = slot.updated_by or ctx.user_id

        verified_restricted_uri: str | None = None
        if slot.visibility == Visibility.RESTRICTED:
            await self._assert_restricted_slot_writable(cur, ctx, slot.space_id, slot.uri_path)
            verified_restricted_uri = slot.uri_path

        if acquire_lock:
            slot_lock_key = _slot_advisory_lock_key(
                ctx.tenant_id, slot.space_id, slot.subject_id, slot.slot_key
            )
            await cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (slot_lock_key,),
            )

        await cur.execute(
            """
            SELECT s.*
            FROM memory_slots s
            WHERE s.tenant_id = %s AND s.space_id = %s
              AND s.subject_id = %s AND s.slot_key = %s
              AND s.status = 'active' AND s.valid_to IS NULL
            LIMIT 1
            FOR UPDATE
            """,
            (ctx.tenant_id, slot.space_id, slot.subject_id, slot.slot_key),
        )
        existing = await cur.fetchone()

        if existing is not None:
            await self._assert_existing_slot_writable(
                cur, ctx, existing, verified_restricted_uri=verified_restricted_uri
            )

        current_version = int(existing["version"]) if existing is not None else 0
        if expected_version is not None and expected_version != current_version:
            raise ConflictError(
                f"Slot {slot.slot_key!r} version conflict: "
                f"expected {expected_version}, actual {current_version}",
                expected_version=expected_version,
                actual_version=current_version,
            )

        existing_schema: SlotSchemaSpec | None = None
        if existing is not None and existing["schema_spec_json"] is not None:
            raw_spec = existing["schema_spec_json"]
            if isinstance(raw_spec, str):
                raw_spec = json.loads(raw_spec)
            existing_schema = SlotSchemaSpec.model_validate(raw_spec)
        effective_schema = slot.schema_spec if slot.schema_spec is not None else existing_schema
        if schema_validator is not None:
            schema_validator(slot, effective_schema)

        before_json: str | None = None
        if existing is not None:
            prev_valid_from = _parse_dt(existing["valid_from"]) or new_valid_from
            old_valid_to = max(prev_valid_from, new_valid_from)
            await cur.execute(
                """
                UPDATE memory_slots
                SET status = 'invalidated', valid_to = %s, expired_at = %s
                WHERE id = %s AND tenant_id = %s
                """,
                (old_valid_to, now_utc, existing["id"], ctx.tenant_id),
            )
            before_json = json.dumps(
                {
                    "slot_id": existing["id"],
                    "slot_key": existing["slot_key"],
                    "value": existing["value_json"],
                    "version": current_version,
                    "status": existing["status"],
                },
                ensure_ascii=False,
            )

        next_version = current_version + 1
        if not slot.id or (existing is not None and slot.id == existing["id"]):
            new_id = f"slot_{uuid.uuid4().hex[:12]}"
        else:
            await cur.execute(
                "SELECT 1 FROM memory_slots WHERE id = %s LIMIT 1",
                (slot.id,),
            )
            id_taken = await cur.fetchone()
            new_id = f"slot_{uuid.uuid4().hex[:12]}" if id_taken is not None else slot.id
        schema_spec_param = (
            Jsonb(effective_schema.model_dump(mode="json"))
            if effective_schema is not None
            else None
        )
        try:
            await cur.execute(
                """
                INSERT INTO memory_slots (
                    id, tenant_id, space_id, subject_id, agent_id, slot_key,
                    value_json, value_type, schema_spec_json, visibility, uri_path,
                    source_id, valid_from, valid_to, recorded_at, expired_at,
                    status, version, updated_by
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, NULL, %s, NULL,
                    'active', %s, %s
                )
                RETURNING *
                """,
                (
                    new_id,
                    ctx.tenant_id,
                    slot.space_id,
                    slot.subject_id,
                    slot.agent_id,
                    slot.slot_key,
                    Jsonb(slot.value),
                    slot.value_type.value,
                    schema_spec_param,
                    slot.visibility.value,
                    slot.uri_path,
                    slot.source_id,
                    new_valid_from,
                    now_utc,
                    next_version,
                    updated_by,
                ),
            )
        except psycopg.errors.InsufficientPrivilege as exc:
            raise PermissionError("Cross-tenant slot write denied") from exc
        except psycopg.errors.UniqueViolation as exc:
            diag = getattr(exc, "diag", None)
            constraint_name = getattr(diag, "constraint_name", None)
            if constraint_name == "uq_slots_active" or "uq_slots_active" in str(exc):
                raise ConflictError(
                    f"Slot {slot.slot_key!r} concurrent active version conflict",
                    expected_version=expected_version,
                    actual_version=current_version + 1,
                ) from exc
            raise

        stored = await cur.fetchone()
        assert stored is not None

        after_json = json.dumps(
            {
                "slot_id": new_id,
                "slot_key": slot.slot_key,
                "value": slot.value,
                "version": next_version,
                "status": MemoryStatus.ACTIVE.value,
            },
            ensure_ascii=False,
        )
        await cur.execute(
            """
            INSERT INTO memory_revisions (
                id, tenant_id, memory_id, action, reason, actor_id,
                before_json, after_json, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                f"rev_{uuid.uuid4().hex[:12]}",
                ctx.tenant_id,
                new_id,
                "slot_update" if existing is not None else "slot_create",
                reason,
                ctx.user_id,
                before_json,
                after_json,
                now_utc,
            ),
        )
        return _row_to_slot(stored)

    async def upsert_slot(
        self,
        ctx: RequestContext,
        slot: MemorySlot,
        *,
        expected_version: int | None = None,
        reason: str = "",
    ) -> MemorySlot:
        validate_slot_write_preconditions(ctx, slot)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, slot.space_id)
            if not eval_space_write_access(ctx, slot.space_id, space_row):
                raise PermissionError(f"Slot write ACL denied for space {slot.space_id!r}")
            is_personal = (
                (space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value)
                or slot.space_id == "personal"
                or slot.space_id.startswith("personal:")
            )
            if is_personal and slot.subject_id != ctx.user_id:
                raise PermissionError("Cannot write another subject's slot in a personal space")
            return await self._upsert_slot_in_tx(
                cur,
                ctx,
                slot,
                expected_version=expected_version,
                reason=reason,
                acquire_lock=True,
            )

    async def get_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        slot_key: str,
        *,
        as_of: datetime | None = None,
    ) -> MemorySlot | None:
        acl_sql, acl_params = _slot_acl_clause(ctx, write=False)
        temp_sql, temp_params = _slot_temporal_clause(as_of)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT s.*
                FROM memory_slots s
                WHERE s.tenant_id = %s AND s.space_id = %s
                  AND s.subject_id = %s AND s.slot_key = %s
                  AND {temp_sql}
                  AND ({acl_sql})
                ORDER BY s.valid_from DESC, s.version DESC, s.recorded_at DESC, s.id DESC
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, subject_id, slot_key, *temp_params, *acl_params],
            )
            row = await cur.fetchone()
            return _row_to_slot(row) if row is not None else None

    async def list_slots(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        subject_id: str | None = None,
        prefix: str | None = None,
        as_of: datetime | None = None,
    ) -> list[MemorySlot]:
        acl_sql, acl_params = _slot_acl_clause(ctx, write=False)
        temp_sql, temp_params = _slot_temporal_clause(as_of)

        clauses = [
            "s.tenant_id = %s",
            "s.space_id = %s",
            temp_sql,
            f"({acl_sql})",
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *temp_params, *acl_params]
        if subject_id is not None:
            clauses.append("s.subject_id = %s")
            params.append(subject_id)
        if prefix:
            clauses.append(r"s.slot_key LIKE %s ESCAPE '\'")
            params.append(_escape_like_prefix(prefix))
        where_sql = " AND ".join(clauses)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            if as_of is None:
                await cur.execute(
                    f"""
                    SELECT s.*
                    FROM memory_slots s
                    WHERE {where_sql}
                    ORDER BY s.slot_key ASC, s.subject_id ASC
                    """,
                    params,
                )
            else:
                await cur.execute(
                    f"""
                    SELECT * FROM (
                        SELECT
                            s.*,
                            ROW_NUMBER() OVER (
                                PARTITION BY s.subject_id, s.slot_key
                                ORDER BY s.valid_from DESC, s.version DESC,
                                         s.recorded_at DESC, s.id DESC
                            ) AS _rn
                        FROM memory_slots s
                        WHERE {where_sql}
                    ) ranked
                    WHERE ranked._rn = 1
                    ORDER BY ranked.slot_key ASC, ranked.subject_id ASC
                    """,
                    params,
                )
            rows = await cur.fetchall()
            return [_row_to_slot(r) for r in rows]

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
        now_utc = utc_now()
        valid_to_utc = _ensure_utc(valid_to) or now_utc

        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, space_id)
            if not eval_space_write_access(ctx, space_id, space_row):
                raise PermissionError(f"Slot write ACL denied for space {space_id!r}")
            is_personal = (
                (space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value)
                or space_id == "personal"
                or space_id.startswith("personal:")
            )
            if is_personal and subject_id != ctx.user_id:
                raise PermissionError(
                    "Cannot invalidate another subject's slot in a personal space"
                )

            slot_lock_key = _slot_advisory_lock_key(
                ctx.tenant_id, space_id, subject_id, slot_key
            )
            await cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (slot_lock_key,),
            )

            await cur.execute(
                """
                SELECT s.*
                FROM memory_slots s
                WHERE s.tenant_id = %s AND s.space_id = %s
                  AND s.subject_id = %s AND s.slot_key = %s
                  AND s.status = 'active' AND s.valid_to IS NULL
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, space_id, subject_id, slot_key),
            )
            existing = await cur.fetchone()
            if existing is None:
                return False

            await self._assert_existing_slot_writable(cur, ctx, existing)

            current_version = int(existing["version"])
            if expected_version is not None and expected_version != current_version:
                raise ConflictError(
                    f"Slot {slot_key!r} version conflict: "
                    f"expected {expected_version}, actual {current_version}",
                    expected_version=expected_version,
                    actual_version=current_version,
                )

            prev_valid_from = _parse_dt(existing["valid_from"]) or valid_to_utc
            effective_valid_to = max(prev_valid_from, valid_to_utc)
            await cur.execute(
                """
                UPDATE memory_slots
                SET status = 'invalidated', valid_to = %s, expired_at = %s
                WHERE id = %s AND tenant_id = %s
                """,
                (effective_valid_to, now_utc, existing["id"], ctx.tenant_id),
            )

            existing_value = existing["value_json"]
            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    existing["id"],
                    "slot_invalidate",
                    reason,
                    ctx.user_id,
                    json.dumps(
                        {
                            "slot_id": existing["id"],
                            "slot_key": existing["slot_key"],
                            "value": existing_value,
                            "version": current_version,
                            "status": existing["status"],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "slot_id": existing["id"],
                            "slot_key": existing["slot_key"],
                            "value": existing_value,
                            "version": current_version,
                            "status": MemoryStatus.INVALIDATED.value,
                            "valid_to": effective_valid_to.isoformat(),
                            "expired_at": now_utc.isoformat(),
                        },
                        ensure_ascii=False,
                    ),
                    now_utc,
                ),
            )
            return True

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
        if space.tenant_id != ctx.tenant_id or source.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant event write denied")
        for slot in slots:
            validate_slot_write_preconditions(ctx, slot)
            if slot.space_id != space.id:
                raise InvalidInputError("Slot space_id does not match target event space_id")

        lock_keys = [
            _slot_advisory_lock_key(ctx.tenant_id, space.id, subj, key)
            for subj, key in sorted({(s.subject_id, s.slot_key) for s in slots})
        ]

        saved_source: MemorySource
        created: bool
        applied_slots: list[MemorySlot] = []
        async with self._tenant_tx(ctx.tenant_id) as cur:
            for lock_key in lock_keys:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (lock_key,),
                )
            space_row = await self._fetch_space_write_row(cur, ctx, space.id)
            if not eval_space_write_access(ctx, space.id, space_row):
                raise PermissionError(f"Write access denied for space {space.id!r}")
            is_personal = (
                (space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value)
                or space.id == "personal"
                or space.id.startswith("personal:")
            )
            if is_personal and source.subject_id != ctx.user_id:
                raise PermissionError(
                    "Personal space event ingest requires subject_id == caller user_id"
                )
            if source.visibility == Visibility.PRIVATE and source.subject_id != ctx.user_id:
                raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

            await self._ensure_space_in_tx(cur, ctx, space)
            saved_source, created = await self._save_source_by_external_ref_in_tx(
                cur, ctx, source
            )
            if created:
                for slot in slots:
                    prepared_slot = (
                        slot.model_copy(update={"source_id": saved_source.id})
                        if slot.source_id != saved_source.id
                        else slot
                    )
                    saved_slot = await self._upsert_slot_in_tx(
                        cur,
                        ctx,
                        prepared_slot,
                        expected_version=None,
                        reason=reason or f"event:{saved_source.external_ref or saved_source.id}",
                        acquire_lock=False,
                        schema_validator=schema_validator,
                    )
                    applied_slots.append(saved_slot)

        self._remember_source_tenant(saved_source.id, ctx.tenant_id)
        return saved_source, created, applied_slots

    def _row_to_review(self, row: dict[str, Any]) -> ReviewItem:
        return ReviewItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            space_id=row["space_id"],
            subject_id=row["subject_id"],
            kind=ReviewKind(row["kind"]),
            status=ReviewStatus(row["status"]),
            visibility=Visibility(row["visibility"]),
            uri_path=row["uri_path"] or "",
            target_key=row["target_key"] or "",
            expected_version=(
                int(row["expected_version"]) if row["expected_version"] is not None else None
            ),
            payload=_parse_json(row["payload_json"], {}),
            snapshot=_parse_json(row["snapshot_json"], {}),
            submitted_by=row["submitted_by"],
            submitted_agent_id=row["submitted_agent_id"] or "default",
            decided_by=row["decided_by"],
            decision_reason=row["decision_reason"] or "",
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            decided_at=_parse_dt(row["decided_at"]),
            retracted_at=_parse_dt(row["retracted_at"]),
        )

    async def _fetch_space_approver_row(
        self,
        cur: Any,
        ctx: RequestContext,
        space_id: str,
        *,
        uri_path: str | None = None,
    ) -> dict[str, Any] | None:
        if uri_path:
            uri_match_sql = _pg_uri_prefix_match_sql("%s")
            await cur.execute(
                f"""
                SELECT
                    sp.id,
                    sp.tenant_id,
                    sp.kind,
                    sp.owner_id,
                    sp.default_visibility,
                    sp.config_json,
                    sp.created_at,
                    EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = sp.tenant_id
                          AND a.space_id = sp.id
                          AND a.principal_id = %s
                          AND a.permission = 'admin'
                          AND (a.resource_uri_prefix = 'mem://' OR {uri_match_sql})
                    ) AS has_admin_acl
                FROM spaces sp
                WHERE sp.tenant_id = %s AND sp.id = %s
                LIMIT 1
                """,
                (ctx.user_id, uri_path, uri_path, uri_path, ctx.tenant_id, space_id),
            )
            return await cur.fetchone()
        await cur.execute(
            """
            SELECT
                sp.id,
                sp.tenant_id,
                sp.kind,
                sp.owner_id,
                sp.default_visibility,
                sp.config_json,
                sp.created_at,
                EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = sp.tenant_id
                      AND a.space_id = sp.id
                      AND a.principal_id = %s
                      AND a.permission = 'admin'
                      AND a.resource_uri_prefix = 'mem://'
                ) AS has_admin_acl
            FROM spaces sp
            WHERE sp.tenant_id = %s AND sp.id = %s
            LIMIT 1
            """,
            (ctx.user_id, ctx.tenant_id, space_id),
        )
        return await cur.fetchone()

    async def update_space_config(
        self,
        ctx: RequestContext,
        space_id: str,
        config_patch: dict[str, Any],
    ) -> SpaceRecord:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            row = await self._fetch_space_approver_row(cur, ctx, space_id)
            if not eval_review_approver_access(ctx, space_id, row):
                raise PermissionError(
                    f"Only space owner or admin may update config for space {space_id!r}"
                )
            if row is None:
                is_personal = space_id == "personal" or space_id.startswith("personal:")
                new_space = SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=SpaceKind.PERSONAL if is_personal else SpaceKind.TEAM,
                    owner_id=ctx.user_id,
                    default_visibility=(
                        Visibility.PRIVATE if is_personal else Visibility.TEAM
                    ),
                    config=dict(config_patch),
                )
                return await self._ensure_space_in_tx(cur, ctx, new_space)

            existing_cfg = _parse_json(row["config_json"], {})
            merged_cfg = {**existing_cfg, **config_patch}
            await cur.execute(
                """
                UPDATE spaces
                SET config_json = %s
                WHERE tenant_id = %s AND id = %s
                RETURNING *
                """,
                (Jsonb(merged_cfg), ctx.tenant_id, space_id),
            )
            updated = await cur.fetchone()
            assert updated is not None
            return _row_to_space(updated)

    async def is_space_approver(self, ctx: RequestContext, space_id: str) -> bool:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            row = await self._fetch_space_approver_row(cur, ctx, space_id)
        return eval_review_approver_access(ctx, space_id, row)

    async def create_review(self, ctx: RequestContext, review: ReviewItem) -> ReviewItem:
        if review.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant review submission denied")
        if review.visibility == Visibility.PRIVATE and review.subject_id != ctx.user_id:
            raise PermissionError("Cannot submit a private review item for another user")

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                INSERT INTO review_queue (
                    id, tenant_id, space_id, subject_id, kind, status, visibility,
                    uri_path, target_key, expected_version, payload_json, snapshot_json,
                    submitted_by, submitted_agent_id, decided_by, decision_reason,
                    created_at, decided_at, retracted_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s
                )
                RETURNING *
                """,
                (
                    review.id,
                    ctx.tenant_id,
                    review.space_id,
                    review.subject_id,
                    review.kind.value,
                    review.status.value,
                    review.visibility.value,
                    review.uri_path,
                    review.target_key,
                    review.expected_version,
                    Jsonb(review.payload),
                    Jsonb(review.snapshot),
                    review.submitted_by,
                    review.submitted_agent_id,
                    review.decided_by,
                    review.decision_reason,
                    _ensure_utc(review.created_at) or utc_now(),
                    _ensure_utc(review.decided_at),
                    _ensure_utc(review.retracted_at),
                ),
            )
            stored = await cur.fetchone()
            assert stored is not None
            return self._row_to_review(stored)

    def _review_read_acl_sql(self, ctx: RequestContext) -> tuple[str, list[Any]]:
        is_admin = "admin" in ctx.roles
        uri_match_sql = _pg_uri_prefix_match_sql("r.uri_path")
        sql = f"""(
            (r.visibility = 'private' AND r.subject_id = %s)
            OR (
                r.visibility != 'private' AND (
                    r.submitted_by = %s
                    OR %s
                    OR EXISTS (
                        SELECT 1 FROM spaces sp
                        WHERE sp.tenant_id = r.tenant_id AND sp.id = r.space_id
                          AND sp.owner_id = %s
                    )
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = r.tenant_id AND a.space_id = r.space_id
                          AND a.principal_id = %s AND a.permission = 'admin'
                          AND (
                              a.resource_uri_prefix = 'mem://'
                              OR (r.uri_path != '' AND {uri_match_sql})
                          )
                    )
                )
            )
        )"""
        return sql, [ctx.user_id, ctx.user_id, is_admin, ctx.user_id, ctx.user_id]

    async def get_review(
        self, ctx: RequestContext, space_id: str, review_id: str
    ) -> ReviewItem | None:
        acl_sql, acl_params = self._review_read_acl_sql(ctx)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT r.*
                FROM review_queue r
                WHERE r.tenant_id = %s AND r.space_id = %s AND r.id = %s
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, review_id, *acl_params],
            )
            row = await cur.fetchone()
            return self._row_to_review(row) if row is not None else None

    async def list_reviews(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        status: ReviewStatus | None = None,
        kind: ReviewKind | None = None,
        subject_id: str | None = None,
        limit: int = 50,
    ) -> list[ReviewItem]:
        acl_sql, acl_params = self._review_read_acl_sql(ctx)
        clauses = ["r.tenant_id = %s", "r.space_id = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if status is not None:
            clauses.append("r.status = %s")
            params.append(status.value)
        if kind is not None:
            clauses.append("r.kind = %s")
            params.append(kind.value)
        if subject_id is not None:
            clauses.append("r.subject_id = %s")
            params.append(subject_id)
        params.append(max(1, min(int(limit), 500)))
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT r.*
                FROM review_queue r
                WHERE {" AND ".join(clauses)}
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
            return [self._row_to_review(row) for row in rows]

    async def decide_review(
        self,
        ctx: RequestContext,
        space_id: str,
        review_id: str,
        *,
        action: Literal["approve", "reject", "cancel", "retract"],
        reason: str = "",
        materialized_item: MemoryItem | None = None,
        materialized_embedding: list[float] | None = None,
        materialized_slot: MemorySlot | None = None,
        schema_validator: Callable[[MemorySlot, SlotSchemaSpec | None], None] | None = None,
    ) -> ReviewItem | None:
        if action == "approve" and materialized_embedding is not None:
            self._assert_embedding_dim(materialized_embedding)

        now_utc = utc_now()

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM review_queue
                WHERE id = %s AND tenant_id = %s AND space_id = %s
                LIMIT 1
                FOR UPDATE
                """,
                (review_id, ctx.tenant_id, space_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rev = self._row_to_review(row)

            if action == "cancel":
                if rev.visibility == Visibility.PRIVATE and rev.subject_id != ctx.user_id:
                    raise PermissionError("Cannot cancel another user's private review item")
                if rev.submitted_by != ctx.user_id:
                    raise PermissionError("Only the submitter may cancel a pending review")
            else:
                approver_row = await self._fetch_space_approver_row(
                    cur,
                    ctx,
                    space_id,
                    uri_path=(
                        rev.uri_path
                        if rev.visibility == Visibility.RESTRICTED and rev.uri_path
                        else None
                    ),
                )
                space_is_approver = eval_review_approver_access(ctx, space_id, approver_row)
                if not can_approve_review_item(
                    ctx, rev.visibility, rev.subject_id, space_is_approver
                ):
                    raise PermissionError(
                        f"Caller lacks review authority for {review_id!r} in {space_id!r}"
                    )

            if action in ("approve", "reject", "cancel"):
                if rev.status != ReviewStatus.PENDING:
                    raise ConflictError(f"Review {review_id!r} is already {rev.status.value!r}")
            elif action == "retract":
                if rev.status != ReviewStatus.APPROVED:
                    raise ConflictError(
                        f"Review {review_id!r} cannot be retracted from {rev.status.value!r}"
                    )
            else:
                raise InvalidInputError(f"Unsupported review action: {action!r}")

            if action == "reject":
                await cur.execute(
                    """
                    UPDATE review_queue
                    SET status = 'rejected', decided_by = %s, decision_reason = %s,
                        decided_at = %s
                    WHERE id = %s AND tenant_id = %s
                    RETURNING *
                    """,
                    (ctx.user_id, reason, now_utc, review_id, ctx.tenant_id),
                )
                final_row = await cur.fetchone()
                assert final_row is not None
                return self._row_to_review(final_row)

            if action == "cancel":
                await cur.execute(
                    """
                    UPDATE review_queue
                    SET status = 'cancelled', decided_by = %s, decision_reason = %s,
                        decided_at = %s
                    WHERE id = %s AND tenant_id = %s
                    RETURNING *
                    """,
                    (ctx.user_id, reason, now_utc, review_id, ctx.tenant_id),
                )
                final_row = await cur.fetchone()
                assert final_row is not None
                return self._row_to_review(final_row)

            if action == "approve":
                snapshot: dict[str, Any]
                if rev.kind == ReviewKind.MEMORY_ITEM:
                    if materialized_item is None or materialized_embedding is None:
                        raise InvalidInputError(
                            "materialized_item and materialized_embedding are required"
                        )
                    if materialized_item.tenant_id != ctx.tenant_id:
                        raise PermissionError("Cross-tenant review materialization denied")
                    fts_tokens = materialized_item.fts_tokens or tokenize_for_fts(
                        materialized_item.text
                    )
                    vec_param = Vector(materialized_embedding)
                    await cur.execute(
                        """
                        INSERT INTO memory_items (
                            id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                            layer, fact_type, text, summary_l0, content_hash, fts_tokens,
                            embedding, attrs_json, valid_from, valid_to, recorded_at,
                            expired_at, mentioned_at, confidence, proof_count, status,
                            extractor_model, prompt_version, version
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s
                        )
                        """,
                        (
                            materialized_item.id,
                            ctx.tenant_id,
                            materialized_item.space_id,
                            materialized_item.user_id,
                            materialized_item.agent_id,
                            materialized_item.visibility.value,
                            materialized_item.uri_path,
                            materialized_item.layer.value,
                            materialized_item.fact_type.value,
                            materialized_item.text,
                            materialized_item.summary_l0,
                            materialized_item.content_hash,
                            fts_tokens,
                            vec_param,
                            Jsonb(materialized_item.attrs),
                            _ensure_utc(materialized_item.valid_from) or now_utc,
                            _ensure_utc(materialized_item.valid_to),
                            _ensure_utc(materialized_item.recorded_at) or now_utc,
                            _ensure_utc(materialized_item.expired_at),
                            _ensure_utc(materialized_item.mentioned_at) or now_utc,
                            float(materialized_item.confidence),
                            int(materialized_item.proof_count),
                            materialized_item.status.value,
                            materialized_item.extractor_model,
                            materialized_item.prompt_version,
                            int(materialized_item.version),
                        ),
                    )
                    for sid in materialized_item.source_ids:
                        await cur.execute(
                            """
                            INSERT INTO memory_provenance (
                                tenant_id, memory_id, source_id, parent_memory_id, created_at
                            ) VALUES (%s, %s, %s, NULL, %s)
                            ON CONFLICT (memory_id, source_id) DO NOTHING
                            """,
                            (ctx.tenant_id, materialized_item.id, sid, now_utc),
                        )
                    await cur.execute(
                        """
                        INSERT INTO memory_revisions (
                            id, tenant_id, memory_id, action, reason, actor_id,
                            before_json, after_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            ctx.tenant_id,
                            materialized_item.id,
                            "review_approved",
                            reason or f"review:{review_id}",
                            ctx.user_id,
                            json.dumps(
                                {
                                    "review_id": review_id,
                                    "text": materialized_item.text,
                                    "status": materialized_item.status.value,
                                    "version": int(materialized_item.version),
                                },
                                ensure_ascii=False,
                            ),
                            now_utc,
                        ),
                    )
                    snapshot = {
                        "applied_target_id": materialized_item.id,
                        "applied_version": int(materialized_item.version),
                    }
                else:
                    if materialized_slot is None:
                        raise InvalidInputError("materialized_slot is required for slot_update")
                    if materialized_slot.tenant_id != ctx.tenant_id:
                        raise PermissionError("Cross-tenant slot approval denied")
                    lock_key = _slot_advisory_lock_key(
                        ctx.tenant_id,
                        materialized_slot.space_id,
                        materialized_slot.subject_id,
                        materialized_slot.slot_key,
                    )
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (lock_key,),
                    )
                    await cur.execute(
                        """
                        SELECT s.*
                        FROM memory_slots s
                        WHERE s.tenant_id = %s AND s.space_id = %s
                          AND s.subject_id = %s AND s.slot_key = %s
                          AND s.status = 'active' AND s.valid_to IS NULL
                        LIMIT 1
                        FOR UPDATE
                        """,
                        (
                            ctx.tenant_id,
                            materialized_slot.space_id,
                            materialized_slot.subject_id,
                            materialized_slot.slot_key,
                        ),
                    )
                    existing = await cur.fetchone()
                    if (
                        existing is not None
                        and existing["visibility"] == Visibility.PRIVATE.value
                        and existing["subject_id"] != ctx.user_id
                    ):
                        raise PermissionError("Cannot approve another user's private slot")
                    current_version = int(existing["version"]) if existing is not None else 0
                    if (
                        rev.expected_version is not None
                        and rev.expected_version != current_version
                    ):
                        raise ConflictError(
                            f"Slot {materialized_slot.slot_key!r} version conflict: "
                            f"expected {rev.expected_version}, actual {current_version}",
                            expected_version=rev.expected_version,
                            actual_version=current_version,
                        )
                    existing_schema: SlotSchemaSpec | None = None
                    if existing is not None and existing["schema_spec_json"] is not None:
                        raw_spec = _parse_json(existing["schema_spec_json"], None)
                        if raw_spec is not None:
                            existing_schema = SlotSchemaSpec.model_validate(raw_spec)
                    effective_schema = (
                        materialized_slot.schema_spec
                        if materialized_slot.schema_spec is not None
                        else existing_schema
                    )
                    if schema_validator is not None:
                        schema_validator(materialized_slot, effective_schema)

                    new_valid_from = _ensure_utc(materialized_slot.valid_from) or now_utc
                    before_json: str | None = None
                    if existing is not None:
                        prev_vf = _parse_dt(existing["valid_from"]) or new_valid_from
                        old_valid_to = max(prev_vf, new_valid_from)
                        await cur.execute(
                            """
                            UPDATE memory_slots
                            SET status = 'invalidated', valid_to = %s, expired_at = %s
                            WHERE id = %s AND tenant_id = %s
                            """,
                            (old_valid_to, now_utc, existing["id"], ctx.tenant_id),
                        )
                        before_json = json.dumps(
                            {
                                "slot_id": existing["id"],
                                "slot_key": existing["slot_key"],
                                "value": existing["value_json"],
                                "version": current_version,
                                "status": existing["status"],
                            },
                            ensure_ascii=False,
                        )
                    next_version = current_version + 1
                    new_slot_id = materialized_slot.id or f"slot_{uuid.uuid4().hex[:12]}"
                    await cur.execute(
                        "SELECT 1 FROM memory_slots WHERE id = %s LIMIT 1",
                        (new_slot_id,),
                    )
                    if await cur.fetchone() is not None:
                        new_slot_id = f"slot_{uuid.uuid4().hex[:12]}"
                    schema_spec_param = (
                        Jsonb(effective_schema.model_dump(mode="json"))
                        if effective_schema is not None
                        else None
                    )
                    await cur.execute(
                        """
                        INSERT INTO memory_slots (
                            id, tenant_id, space_id, subject_id, agent_id, slot_key,
                            value_json, value_type, schema_spec_json, visibility, uri_path,
                            source_id, valid_from, valid_to, recorded_at, expired_at,
                            status, version, updated_by
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, NULL, %s, NULL,
                            'active', %s, %s
                        )
                        """,
                        (
                            new_slot_id,
                            ctx.tenant_id,
                            materialized_slot.space_id,
                            materialized_slot.subject_id,
                            materialized_slot.agent_id,
                            materialized_slot.slot_key,
                            Jsonb(materialized_slot.value),
                            materialized_slot.value_type.value,
                            schema_spec_param,
                            materialized_slot.visibility.value,
                            materialized_slot.uri_path,
                            materialized_slot.source_id,
                            new_valid_from,
                            now_utc,
                            next_version,
                            ctx.user_id,
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO memory_revisions (
                            id, tenant_id, memory_id, action, reason, actor_id,
                            before_json, after_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            ctx.tenant_id,
                            new_slot_id,
                            "review_approved",
                            reason or f"review:{review_id}",
                            ctx.user_id,
                            before_json,
                            json.dumps(
                                {
                                    "review_id": review_id,
                                    "slot_id": new_slot_id,
                                    "slot_key": materialized_slot.slot_key,
                                    "value": materialized_slot.value,
                                    "version": next_version,
                                    "status": MemoryStatus.ACTIVE.value,
                                },
                                ensure_ascii=False,
                            ),
                            now_utc,
                        ),
                    )
                    snapshot = {
                        "applied_target_id": new_slot_id,
                        "slot_key": materialized_slot.slot_key,
                        "previous_exists": existing is not None,
                        "previous_value": (
                            existing["value_json"] if existing is not None else None
                        ),
                        "previous_value_type": (
                            existing["value_type"] if existing is not None else None
                        ),
                        "previous_schema_spec": (
                            _parse_json(existing["schema_spec_json"], None)
                            if existing is not None and existing["schema_spec_json"] is not None
                            else None
                        ),
                        "previous_visibility": (
                            existing["visibility"] if existing is not None else None
                        ),
                        "previous_uri_path": (
                            existing["uri_path"] if existing is not None else None
                        ),
                        "previous_agent_id": (
                            existing["agent_id"] if existing is not None else None
                        ),
                        "previous_version": current_version,
                        "applied_version": next_version,
                    }
                await cur.execute(
                    """
                    UPDATE review_queue
                    SET status = 'approved', snapshot_json = %s, decided_by = %s,
                        decision_reason = %s, decided_at = %s
                    WHERE id = %s AND tenant_id = %s
                    RETURNING *
                    """,
                    (Jsonb(snapshot), ctx.user_id, reason, now_utc, review_id, ctx.tenant_id),
                )
                final_row = await cur.fetchone()
                assert final_row is not None
                return self._row_to_review(final_row)

            # action == "retract"
            if rev.kind == ReviewKind.MEMORY_ITEM:
                target_id = str(rev.snapshot.get("applied_target_id") or "")
                if target_id:
                    await cur.execute(
                        """
                        SELECT * FROM memory_items
                        WHERE id = %s AND tenant_id = %s AND status = 'active'
                        LIMIT 1
                        FOR UPDATE
                        """,
                        (target_id, ctx.tenant_id),
                    )
                    m_row = await cur.fetchone()
                    if m_row is not None:
                        new_ver = int(m_row["version"]) + 1
                        await cur.execute(
                            """
                            UPDATE memory_items
                            SET valid_to = %s, expired_at = %s, status = 'invalidated',
                                version = %s
                            WHERE id = %s AND tenant_id = %s
                            """,
                            (now_utc, now_utc, new_ver, target_id, ctx.tenant_id),
                        )
                        await cur.execute(
                            """
                            INSERT INTO memory_revisions (
                                id, tenant_id, memory_id, action, reason, actor_id,
                                before_json, after_json, created_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                f"rev_{uuid.uuid4().hex[:12]}",
                                ctx.tenant_id,
                                target_id,
                                "review_retracted",
                                reason or f"retract:{review_id}",
                                ctx.user_id,
                                json.dumps(
                                    {
                                        "status": m_row["status"],
                                        "version": int(m_row["version"]),
                                    },
                                    ensure_ascii=False,
                                ),
                                json.dumps(
                                    {
                                        "review_id": review_id,
                                        "status": MemoryStatus.INVALIDATED.value,
                                        "valid_to": now_utc.isoformat(),
                                        "version": new_ver,
                                    },
                                    ensure_ascii=False,
                                ),
                                now_utc,
                            ),
                        )
            else:
                slot_key = str(rev.snapshot.get("slot_key") or rev.target_key)
                applied_version = int(rev.snapshot.get("applied_version") or 0)
                lock_key = _slot_advisory_lock_key(
                    ctx.tenant_id, rev.space_id, rev.subject_id, slot_key
                )
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (lock_key,),
                )
                await cur.execute(
                    """
                    SELECT s.*
                    FROM memory_slots s
                    WHERE s.tenant_id = %s AND s.space_id = %s
                      AND s.subject_id = %s AND s.slot_key = %s
                      AND s.status = 'active' AND s.valid_to IS NULL
                    LIMIT 1
                    FOR UPDATE
                    """,
                    (ctx.tenant_id, rev.space_id, rev.subject_id, slot_key),
                )
                current = await cur.fetchone()
                current_version = int(current["version"]) if current is not None else 0
                if current is None or current_version != applied_version:
                    raise ConflictError(
                        f"Slot {slot_key!r} drifted since approval: "
                        f"expected {applied_version}, actual {current_version}",
                        expected_version=applied_version,
                        actual_version=current_version,
                    )
                prev_vf = _parse_dt(current["valid_from"]) or now_utc
                close_valid_to = max(prev_vf, now_utc)
                await cur.execute(
                    """
                    UPDATE memory_slots
                    SET status = 'invalidated', valid_to = %s, expired_at = %s
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (close_valid_to, now_utc, current["id"], ctx.tenant_id),
                )
                before_json = json.dumps(
                    {
                        "slot_id": current["id"],
                        "slot_key": slot_key,
                        "value": current["value_json"],
                        "version": current_version,
                        "status": current["status"],
                    },
                    ensure_ascii=False,
                )
                if bool(rev.snapshot.get("previous_exists")):
                    restored_id = f"slot_{uuid.uuid4().hex[:12]}"
                    restored_version = applied_version + 1
                    prev_schema_raw = rev.snapshot.get("previous_schema_spec")
                    prev_schema_param = (
                        Jsonb(prev_schema_raw) if prev_schema_raw is not None else None
                    )
                    await cur.execute(
                        """
                        INSERT INTO memory_slots (
                            id, tenant_id, space_id, subject_id, agent_id, slot_key,
                            value_json, value_type, schema_spec_json, visibility,
                            uri_path, source_id, valid_from, valid_to, recorded_at,
                            expired_at, status, version, updated_by
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, NULL, %s, NULL, %s,
                            NULL, 'active', %s, %s
                        )
                        """,
                        (
                            restored_id,
                            ctx.tenant_id,
                            rev.space_id,
                            rev.subject_id,
                            str(rev.snapshot.get("previous_agent_id") or rev.submitted_agent_id),
                            slot_key,
                            Jsonb(rev.snapshot.get("previous_value")),
                            str(rev.snapshot.get("previous_value_type") or "string"),
                            prev_schema_param,
                            str(rev.snapshot.get("previous_visibility") or rev.visibility.value),
                            str(rev.snapshot.get("previous_uri_path") or rev.uri_path),
                            close_valid_to,
                            now_utc,
                            restored_version,
                            ctx.user_id,
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO memory_revisions (
                            id, tenant_id, memory_id, action, reason, actor_id,
                            before_json, after_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            ctx.tenant_id,
                            restored_id,
                            "review_retracted",
                            reason or f"retract:{review_id}",
                            ctx.user_id,
                            before_json,
                            json.dumps(
                                {
                                    "review_id": review_id,
                                    "slot_id": restored_id,
                                    "slot_key": slot_key,
                                    "value": rev.snapshot.get("previous_value"),
                                    "version": restored_version,
                                    "status": MemoryStatus.ACTIVE.value,
                                },
                                ensure_ascii=False,
                            ),
                            now_utc,
                        ),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO memory_revisions (
                            id, tenant_id, memory_id, action, reason, actor_id,
                            before_json, after_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            ctx.tenant_id,
                            current["id"],
                            "review_retracted",
                            reason or f"retract:{review_id}",
                            ctx.user_id,
                            before_json,
                            json.dumps(
                                {
                                    "review_id": review_id,
                                    "slot_id": current["id"],
                                    "slot_key": slot_key,
                                    "status": MemoryStatus.INVALIDATED.value,
                                    "valid_to": close_valid_to.isoformat(),
                                },
                                ensure_ascii=False,
                            ),
                            now_utc,
                        ),
                    )
            await cur.execute(
                """
                UPDATE review_queue
                SET status = 'retracted', decided_by = %s, decision_reason = %s,
                    retracted_at = %s
                WHERE id = %s AND tenant_id = %s
                RETURNING *
                """,
                (ctx.user_id, reason, now_utc, review_id, ctx.tenant_id),
            )
            final_row = await cur.fetchone()
            assert final_row is not None
            return self._row_to_review(final_row)

    async def _assert_restricted_entity_writable(
        self, cur: Any, ctx: RequestContext, space_id: str, uri_path: str
    ) -> None:
        if "admin" in ctx.roles:
            return
        uri_match_sql = _pg_entity_uri_prefix_match_sql("%s")
        await cur.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = %s AND a.space_id = %s
              AND a.principal_id = %s AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                space_id,
                ctx.user_id,
                uri_path,
                uri_path,
                uri_path,
                uri_path,
                uri_path,
            ),
        )
        authorized = await cur.fetchone()
        if authorized is None:
            raise PermissionError("Write ACL denied for restricted entity")

    async def upsert_entity(
        self, ctx: RequestContext, entity: EntityRecord
    ) -> EntityRecord:
        if entity.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant entity write denied")
        if entity.visibility == Visibility.PRIVATE and entity.user_id != ctx.user_id:
            raise PermissionError("Cannot write another user's private entity")
        if entity.visibility == Visibility.AGENT and entity.agent_id != ctx.agent_id:
            raise PermissionError("Cannot write another agent's entity")
        if entity.space_id.startswith("personal:") and entity.space_id != f"personal:{ctx.user_id}":
            raise PermissionError(f"Entity write ACL denied for space {entity.space_id!r}")

        raw_name = (entity.canonical_name or "").strip() or (entity.name or "").strip()
        canonical_name = normalize_entity_name(raw_name)
        if not canonical_name:
            raise ValueError("Entity name must normalize to a non-empty canonical_name")
        display_name = entity.name.strip() or canonical_name
        entity_type = entity.entity_type.strip() or "concept"

        effective_uri_path = (
            normalize_restricted_uri_bucket(entity.uri_path)
            if entity.visibility == Visibility.RESTRICTED
            else (entity.uri_path or "mem://")
        )
        effective_owner_scope = compute_entity_owner_scope(
            entity.visibility,
            user_id=entity.user_id,
            agent_id=entity.agent_id,
            uri_path=effective_uri_path,
        )
        now_utc = utc_now()
        created_utc = _ensure_utc(entity.created_at) or now_utc
        updated_utc = _ensure_utc(entity.updated_at) or now_utc
        fallback_id = f"ent_{uuid.uuid4().hex}"

        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, entity.space_id)
            is_personal_space = (
                (space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value)
                or entity.space_id == "personal"
                or entity.space_id.startswith("personal:")
            )
            if is_personal_space or entity.visibility in (
                Visibility.TEAM,
                Visibility.RESTRICTED,
            ):
                if not eval_space_write_access(ctx, entity.space_id, space_row):
                    raise PermissionError(
                        f"Entity write ACL denied for space {entity.space_id!r}"
                    )
            if entity.visibility == Visibility.RESTRICTED and "admin" not in ctx.roles:
                await self._assert_restricted_entity_writable(
                    cur, ctx, entity.space_id, effective_uri_path
                )

            try:
                await cur.execute(
                    """
                    INSERT INTO entities (
                        id, tenant_id, space_id, visibility, owner_scope, user_id, agent_id,
                        uri_path, name, canonical_name, entity_type, mention_count,
                        created_at, updated_at
                    ) VALUES (
                        CASE
                            WHEN EXISTS (
                                SELECT 1 FROM entities existing_e
                                WHERE existing_e.tenant_id = %s
                                  AND existing_e.space_id = %s
                                  AND existing_e.visibility = %s
                                  AND existing_e.owner_scope = %s
                                  AND existing_e.canonical_name = %s
                                  AND existing_e.id = %s
                            ) THEN %s
                            ELSE %s
                        END,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s
                    )
                    ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_name)
                    DO UPDATE SET
                        mention_count = entities.mention_count + 1,
                        updated_at = EXCLUDED.updated_at
                    RETURNING *
                    """,
                    (
                        ctx.tenant_id,
                        entity.space_id,
                        entity.visibility.value,
                        effective_owner_scope,
                        canonical_name,
                        entity.id,
                        fallback_id,
                        entity.id,
                        ctx.tenant_id,
                        entity.space_id,
                        entity.visibility.value,
                        effective_owner_scope,
                        entity.user_id,
                        entity.agent_id,
                        effective_uri_path,
                        display_name,
                        canonical_name,
                        entity_type,
                        max(1, int(entity.mention_count)),
                        created_utc,
                        updated_utc,
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant entity write denied") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_entity(stored)

    async def upsert_memory_link(
        self, ctx: RequestContext, link: MemoryLink
    ) -> MemoryLink:
        if link.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant memory link write denied")
        if not link.from_memory_id or not link.to_memory_id:
            raise ValueError("from_memory_id and to_memory_id must be non-empty")
        if link.from_memory_id == link.to_memory_id:
            raise ValueError("Self-loop memory links are not allowed")
        weight = float(link.weight)
        if weight <= 0.0:
            raise ValueError("MemoryLink weight must be positive")

        entity_id = link.entity_id or ""
        created_utc = _ensure_utc(link.created_at) or utc_now()
        fallback_id = f"lnk_{uuid.uuid4().hex}"

        async with self._tenant_tx(ctx.tenant_id) as cur:
            try:
                await cur.execute(
                    """
                    INSERT INTO memory_links (
                        id, tenant_id, space_id, from_memory_id, to_memory_id,
                        link_type, entity_id, weight, created_at
                    ) VALUES (
                        CASE
                            WHEN EXISTS (
                                SELECT 1 FROM memory_links existing_l
                                WHERE existing_l.tenant_id = %s
                                  AND existing_l.space_id = %s
                                  AND existing_l.from_memory_id = %s
                                  AND existing_l.to_memory_id = %s
                                  AND existing_l.link_type = %s
                                  AND existing_l.entity_id = %s
                                  AND existing_l.id = %s
                            ) THEN %s
                            ELSE %s
                        END,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (
                        tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id
                    )
                    DO UPDATE SET weight = GREATEST(memory_links.weight, EXCLUDED.weight)
                    RETURNING *
                    """,
                    (
                        ctx.tenant_id,
                        link.space_id,
                        link.from_memory_id,
                        link.to_memory_id,
                        link.link_type.value,
                        entity_id,
                        link.id,
                        fallback_id,
                        link.id,
                        ctx.tenant_id,
                        link.space_id,
                        link.from_memory_id,
                        link.to_memory_id,
                        link.link_type.value,
                        entity_id,
                        weight,
                        created_utc,
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant memory link write denied") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_link(stored)

    async def find_recent_memories_for_entity(
        self,
        ctx: RequestContext,
        space_id: str,
        entity_id: str,
        *,
        exclude_memory_id: str | None = None,
        limit: int = 5,
    ) -> list[str]:
        if not entity_id or limit <= 0:
            return []

        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        mem_acl_sql, mem_acl_params = _memory_graph_acl_clause(ctx, write=False)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT e.*
                FROM entities e
                WHERE e.tenant_id = %s AND e.space_id = %s AND e.id = %s
                  AND {entity_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, entity_id, *entity_acl_params],
            )
            entity_row = await cur.fetchone()
            if entity_row is None:
                return []

            ent_vis = str(entity_row["visibility"])
            clauses = [
                "m.tenant_id = %s",
                "m.space_id = %s",
                "m.status = 'active' AND m.valid_to IS NULL",
                mem_acl_sql,
                "m.visibility = %s",
            ]
            params: list[Any] = [ctx.tenant_id, space_id, *mem_acl_params, ent_vis]

            restricted_bucket: str | None = None
            if ent_vis == Visibility.PRIVATE.value:
                clauses.append("m.user_id = %s")
                params.append(entity_row["user_id"])
            elif ent_vis == Visibility.AGENT.value:
                clauses.append("m.agent_id = %s")
                params.append(entity_row["agent_id"])
            elif ent_vis == Visibility.RESTRICTED.value:
                owner_scope = str(entity_row["owner_scope"] or "")
                restricted_bucket = (
                    normalize_restricted_uri_bucket(owner_scope[4:])
                    if owner_scope.startswith("uri:")
                    else normalize_restricted_uri_bucket(str(entity_row["uri_path"] or "mem://"))
                )
                uri_sql, uri_params = _pg_param_uri_prefix_sql("m.uri_path", restricted_bucket)
                clauses.append(uri_sql)
                params.extend(uri_params)

            attrs_match_sql = _pg_attrs_has_entity_id_sql("m", "= %s")
            clauses.append(
                f"""(
                    EXISTS (
                        SELECT 1 FROM memory_links l
                        WHERE l.tenant_id = m.tenant_id
                          AND l.space_id = m.space_id
                          AND l.entity_id = %s
                          AND (l.from_memory_id = m.id OR l.to_memory_id = m.id)
                    )
                    OR {attrs_match_sql}
                )"""
            )
            params.extend([entity_id, entity_id])

            if exclude_memory_id is not None:
                clauses.append("m.id != %s")
                params.append(exclude_memory_id)

            sql_limit = max(limit * 4, 50) if restricted_bucket is not None else limit
            params.append(sql_limit)

            await cur.execute(
                f"""
                SELECT m.id, m.uri_path
                FROM memory_items m
                WHERE {" AND ".join(clauses)}
                ORDER BY m.recorded_at DESC, m.id DESC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
            if restricted_bucket is not None:
                matched_ids: list[str] = []
                for row in rows:
                    row_uri = row.get("uri_path")
                    if (
                        row_uri is not None
                        and normalize_restricted_uri_bucket(str(row_uri)) != restricted_bucket
                    ):
                        continue
                    matched_ids.append(row["id"])
                    if len(matched_ids) >= limit:
                        break
                return matched_ids
            return [row["id"] for row in rows[:limit]]

    async def _expand_graph_rows_in_tx(
        self,
        cur: Any,
        ctx: RequestContext,
        space_id: str,
        seed_memory_ids: list[str],
        *,
        hops: int,
        as_of: datetime | None,
        uri_prefix: str | None,
        filters: RecallFilters | None,
        limit: int,
        verify_seeds: bool = True,
    ) -> tuple[list[tuple[str, int, float]], dict[str, dict[str, Any]]]:
        seed_ids = list(dict.fromkeys(mid for mid in seed_memory_ids if mid))
        if hops == 0 or not seed_ids or limit <= 0 or recall_filters_are_empty(filters):
            return [], {}

        temp_sql, temp_params = _temporal_clause(as_of)
        acl_sql, acl_params = _memory_graph_acl_clause(ctx, write=False)
        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        link_entity_guard_sql = f"""(
            l.entity_id = ''
            OR EXISTS (
                SELECT 1 FROM entities e
                WHERE e.tenant_id = l.tenant_id
                  AND e.space_id = l.space_id
                  AND e.id = l.entity_id
                  AND {entity_acl_sql}
            )
        )"""

        if verify_seeds:
            await cur.execute(
                f"""
                SELECT m.id
                FROM memory_items m
                WHERE m.tenant_id = %s
                  AND m.space_id = %s
                  AND m.id = ANY(%s)
                  AND {temp_sql}
                  AND {acl_sql}
                """,
                [ctx.tenant_id, space_id, seed_ids, *temp_params, *acl_params],
            )
            authorized_seed_rows = await cur.fetchall()
            authorized_seeds = [r["id"] for r in authorized_seed_rows]
            if not authorized_seeds:
                return [], {}
        else:
            authorized_seeds = seed_ids

        neighbor_clauses = [
            "m.tenant_id = %s",
            "m.space_id = %s",
            temp_sql,
            acl_sql,
        ]
        neighbor_params: list[Any] = [ctx.tenant_id, space_id, *temp_params, *acl_params]
        if uri_prefix:
            uri_sql, uri_params = _pg_param_uri_prefix_sql("m.uri_path", uri_prefix)
            neighbor_clauses.append(uri_sql)
            neighbor_params.extend(uri_params)
        filter_clauses, filter_params = build_recall_filter_sql(filters, pg=True)
        neighbor_clauses.extend(filter_clauses)
        neighbor_params.extend(filter_params)
        neighbor_where = " AND ".join(neighbor_clauses)

        excluded_hop1_set = set(seed_ids)
        excluded_hop1 = list(seed_ids)

        await cur.execute(
            f"""
            SELECT m.*, l.weight AS _edge_weight
            FROM memory_links l
            JOIN memory_items m
              ON m.tenant_id = l.tenant_id
             AND m.space_id = l.space_id
             AND (
                 (l.from_memory_id = ANY(%s) AND m.id = l.to_memory_id)
                 OR (l.to_memory_id = ANY(%s) AND m.id = l.from_memory_id)
             )
            WHERE l.tenant_id = %s
              AND l.space_id = %s
              AND NOT (m.id = ANY(%s))
              AND {link_entity_guard_sql}
              AND {neighbor_where}
            ORDER BY l.weight DESC, m.recorded_at DESC, m.id ASC
            """,
            [
                authorized_seeds,
                authorized_seeds,
                ctx.tenant_id,
                space_id,
                excluded_hop1,
                *entity_acl_params,
                *neighbor_params,
            ],
        )
        hop1_rows = await cur.fetchall()

        rows_by_id: dict[str, dict[str, Any]] = {}
        hop1_weights: dict[str, float] = {}
        for row in hop1_rows:
            mid = row["id"]
            if mid in excluded_hop1_set:
                continue
            w = float(row.get("_edge_weight", row.get("weight", 1.0)))
            if mid not in hop1_weights or w > hop1_weights[mid]:
                hop1_weights[mid] = w
                rows_by_id[mid] = row

        hop2_weights: dict[str, float] = {}
        if hops == 2 and hop1_weights:
            hop1_authorized_ids = list(hop1_weights.keys())
            excluded_hop2 = list(dict.fromkeys([*seed_ids, *hop1_authorized_ids]))
            excluded_hop2_set = set(excluded_hop2)
            await cur.execute(
                f"""
                SELECT
                    m.*,
                    l.weight AS _edge_weight,
                    CASE
                        WHEN l.from_memory_id = m.id THEN l.to_memory_id
                        ELSE l.from_memory_id
                    END AS _parent_id
                FROM memory_links l
                JOIN memory_items m
                  ON m.tenant_id = l.tenant_id
                 AND m.space_id = l.space_id
                 AND (
                     (l.from_memory_id = ANY(%s) AND m.id = l.to_memory_id)
                     OR (l.to_memory_id = ANY(%s) AND m.id = l.from_memory_id)
                 )
                WHERE l.tenant_id = %s
                  AND l.space_id = %s
                  AND NOT (m.id = ANY(%s))
                  AND {link_entity_guard_sql}
                  AND {neighbor_where}
                ORDER BY l.weight DESC, m.recorded_at DESC, m.id ASC
                """,
                [
                    hop1_authorized_ids,
                    hop1_authorized_ids,
                    ctx.tenant_id,
                    space_id,
                    excluded_hop2,
                    *entity_acl_params,
                    *neighbor_params,
                ],
            )
            hop2_rows = await cur.fetchall()
            for row in hop2_rows:
                mid = row["id"]
                if mid in excluded_hop2_set:
                    continue
                edge_w = float(row.get("_edge_weight", row.get("weight", 1.0)))
                parent_id = row.get("_parent_id")
                parent_w = (
                    hop1_weights[parent_id]
                    if isinstance(parent_id, str) and parent_id in hop1_weights
                    else 1.0
                )
                eff_w = min(parent_w, edge_w)
                if mid not in hop2_weights or eff_w > hop2_weights[mid]:
                    hop2_weights[mid] = eff_w
                    rows_by_id[mid] = row

        candidates: list[tuple[str, int, float]] = [
            (mid, 1, w) for mid, w in hop1_weights.items()
        ] + [(mid, 2, w) for mid, w in hop2_weights.items()]
        if not candidates:
            return [], {}

        min_utc = datetime.min.replace(tzinfo=UTC)

        def _sort_key(entry: tuple[str, int, float]) -> tuple[int, float, float, str]:
            mid, hop, weight = entry
            rec_dt = _parse_dt(rows_by_id[mid]["recorded_at"]) or min_utc
            return (hop, -weight, -rec_dt.timestamp(), mid)

        top_candidates = sorted(candidates, key=_sort_key)[:limit]
        return top_candidates, rows_by_id

    async def expand_graph_neighbors(
        self,
        ctx: RequestContext,
        space_id: str,
        seed_memory_ids: list[str],
        *,
        hops: int = 1,
        as_of: datetime | None = None,
        uri_prefix: str | None = None,
        filters: RecallFilters | None = None,
        limit: int = 20,
    ) -> list[tuple[MemoryItem, int, float]]:
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0 or hops > 2:
            raise ValueError(f"hops must be 0, 1, or 2, got {hops!r}")
        if hops == 0 or not seed_memory_ids or limit <= 0 or recall_filters_are_empty(filters):
            return []

        async with self._tenant_tx(ctx.tenant_id) as cur:
            top_candidates, rows_by_id = await self._expand_graph_rows_in_tx(
                cur,
                ctx,
                space_id,
                seed_memory_ids,
                hops=hops,
                as_of=as_of,
                uri_prefix=uri_prefix,
                filters=filters,
                limit=limit,
                verify_seeds=True,
            )
            if not top_candidates:
                return []
            ordered_rows = [rows_by_id[mid] for mid, _, _ in top_candidates]
            hydrated = await self._hydrate_items(cur, ctx.tenant_id, ordered_rows)
            return [
                (item, hop, weight)
                for item, (_, hop, weight) in zip(hydrated, top_candidates, strict=True)
            ]

    async def query_graph(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity_name: str | None = None,
        memory_id: str | None = None,
        hops: int = 1,
        as_of: datetime | None = None,
        limit: int = 50,
    ) -> tuple[list[EntityRecord], list[MemoryLink], list[MemoryItem]]:
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0 or hops > 2:
            raise ValueError(f"hops must be 0, 1, or 2, got {hops!r}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")

        canonical_query: str | None = None
        if entity_name is not None:
            canonical_query = normalize_entity_name(entity_name)
            if not canonical_query:
                return [], [], []

        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        mem_acl_sql, mem_acl_params = _memory_graph_acl_clause(ctx, write=False)
        temp_sql, temp_params = _temporal_clause(as_of)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            entity_rows_by_id: dict[str, dict[str, Any]] = {}
            node_rows_by_id: dict[str, dict[str, Any]] = {}

            if canonical_query is not None:
                await cur.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = %s AND e.space_id = %s AND e.canonical_name = %s
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    LIMIT %s
                    """,
                    [ctx.tenant_id, space_id, canonical_query, *entity_acl_params, limit],
                )
                matched_entities = await cur.fetchall()
                if not matched_entities:
                    return [], [], []
                for erow in matched_entities:
                    entity_rows_by_id[erow["id"]] = erow
                matched_entity_ids = list(entity_rows_by_id.keys())

                attrs_any_sql = _pg_attrs_has_entity_id_sql("m", "= ANY(%s)")
                seed_clauses = [
                    "m.tenant_id = %s",
                    "m.space_id = %s",
                    temp_sql,
                    mem_acl_sql,
                    f"""(
                        EXISTS (
                            SELECT 1 FROM memory_links l
                            WHERE l.tenant_id = m.tenant_id
                              AND l.space_id = m.space_id
                              AND l.entity_id = ANY(%s)
                              AND (l.from_memory_id = m.id OR l.to_memory_id = m.id)
                        )
                        OR {attrs_any_sql}
                    )""",
                ]
                seed_params: list[Any] = [
                    ctx.tenant_id,
                    space_id,
                    *temp_params,
                    *mem_acl_params,
                    matched_entity_ids,
                    matched_entity_ids,
                ]
                if memory_id is not None:
                    seed_clauses.append("m.id = %s")
                    seed_params.append(memory_id)
                seed_params.append(limit)
                await cur.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE {" AND ".join(seed_clauses)}
                    ORDER BY m.recorded_at DESC, m.id ASC
                    LIMIT %s
                    """,
                    seed_params,
                )
                seed_rows = await cur.fetchall()
                if memory_id is not None and not seed_rows:
                    return [], [], []
                for mrow in seed_rows:
                    node_rows_by_id[mrow["id"]] = mrow
            elif memory_id is not None:
                await cur.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.tenant_id = %s AND m.space_id = %s AND m.id = %s
                      AND {temp_sql}
                      AND {mem_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, space_id, memory_id, *temp_params, *mem_acl_params],
                )
                seed_row = await cur.fetchone()
                if seed_row is None:
                    return [], [], []
                node_rows_by_id[seed_row["id"]] = seed_row
            else:
                await cur.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.tenant_id = %s AND m.space_id = %s
                      AND {temp_sql}
                      AND {mem_acl_sql}
                    ORDER BY m.recorded_at DESC, m.id ASC
                    LIMIT %s
                    """,
                    [ctx.tenant_id, space_id, *temp_params, *mem_acl_params, limit],
                )
                for mrow in await cur.fetchall():
                    node_rows_by_id[mrow["id"]] = mrow

                await cur.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = %s AND e.space_id = %s
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    LIMIT %s
                    """,
                    [ctx.tenant_id, space_id, *entity_acl_params, limit],
                )
                for erow in await cur.fetchall():
                    entity_rows_by_id[erow["id"]] = erow

            seed_ids = list(node_rows_by_id.keys())
            if hops in (1, 2) and seed_ids and len(node_rows_by_id) < limit:
                remaining = limit - len(node_rows_by_id)
                expanded, exp_rows = await self._expand_graph_rows_in_tx(
                    cur,
                    ctx,
                    space_id,
                    seed_ids,
                    hops=hops,
                    as_of=as_of,
                    uri_prefix=None,
                    filters=None,
                    limit=remaining,
                    verify_seeds=False,
                )
                for mid, _, _ in expanded:
                    if mid not in node_rows_by_id:
                        node_rows_by_id[mid] = exp_rows[mid]
                        if len(node_rows_by_id) >= limit:
                            break

            node_ids = list(node_rows_by_id.keys())[:limit]
            link_rows: list[dict[str, Any]] = []
            if node_ids:
                await cur.execute(
                    f"""
                    SELECT l.*
                    FROM memory_links l
                    WHERE l.tenant_id = %s
                      AND l.space_id = %s
                      AND l.from_memory_id = ANY(%s)
                      AND l.to_memory_id = ANY(%s)
                      AND (
                          l.entity_id = ''
                          OR EXISTS (
                              SELECT 1 FROM entities e
                              WHERE e.tenant_id = l.tenant_id
                                AND e.space_id = l.space_id
                                AND e.id = l.entity_id
                                AND {entity_acl_sql}
                          )
                      )
                    ORDER BY l.weight DESC, l.created_at DESC, l.id ASC
                    """,
                    [ctx.tenant_id, space_id, node_ids, node_ids, *entity_acl_params],
                )
                link_rows = await cur.fetchall()

            referenced_entity_ids: set[str] = set()
            for lrow in link_rows:
                eid = lrow.get("entity_id") or ""
                if eid:
                    referenced_entity_ids.add(str(eid))
            for mid in node_ids:
                attrs = _parse_json(node_rows_by_id[mid]["attrs_json"], {})
                if isinstance(attrs, dict) and isinstance(attrs.get("entity_ids"), list):
                    for raw_eid in attrs["entity_ids"]:
                        if isinstance(raw_eid, str) and raw_eid:
                            referenced_entity_ids.add(raw_eid)

            missing_entity_ids = sorted(
                eid for eid in referenced_entity_ids if eid not in entity_rows_by_id
            )
            if missing_entity_ids and len(entity_rows_by_id) < limit:
                ent_remaining = limit - len(entity_rows_by_id)
                await cur.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = %s
                      AND e.space_id = %s
                      AND e.id = ANY(%s)
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    LIMIT %s
                    """,
                    [
                        ctx.tenant_id,
                        space_id,
                        missing_entity_ids,
                        *entity_acl_params,
                        ent_remaining,
                    ],
                )
                for erow in await cur.fetchall():
                    entity_rows_by_id[erow["id"]] = erow

            min_utc = datetime.min.replace(tzinfo=UTC)
            entities = sorted(
                (_row_to_entity(erow) for erow in entity_rows_by_id.values()),
                key=lambda ent: (
                    -ent.mention_count,
                    -(ent.updated_at or min_utc).timestamp(),
                    ent.id,
                ),
            )[:limit]
            links = [_row_to_link(lrow) for lrow in link_rows]
            ordered_node_rows = [node_rows_by_id[mid] for mid in node_ids]
            nodes = await self._hydrate_items(cur, ctx.tenant_id, ordered_node_rows)
            return entities, links, nodes

    async def _assert_restricted_dream_writable(
        self,
        cur: Any,
        ctx: RequestContext,
        space_id: str,
        uri_path: str,
        bucket_uri: str,
    ) -> None:
        if "admin" in ctx.roles:
            return
        obs_match_sql = _pg_uri_prefix_match_sql("%s")
        bucket_match_sql = _pg_entity_uri_prefix_match_sql("%s")
        await cur.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = %s AND a.space_id = %s
              AND a.principal_id = %s AND a.permission IN ('write', 'admin')
              AND {obs_match_sql}
              AND {bucket_match_sql}
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                space_id,
                ctx.user_id,
                uri_path,
                uri_path,
                uri_path,
                bucket_uri,
                bucket_uri,
                bucket_uri,
                bucket_uri,
                bucket_uri,
            ),
        )
        authorized = await cur.fetchone()
        if authorized is None:
            raise PermissionError("Write ACL denied for restricted dream observation")

    async def assert_restricted_observation_writable(
        self,
        ctx: RequestContext,
        space_id: str,
        obs_uri: str,
        bucket_scope: str,
    ) -> None:
        """Verify caller holds SQL WRITE/ADMIN ACL on both obs_uri and its restricted bucket."""
        if "admin" in ctx.roles:
            return
        bucket_uri = (
            bucket_scope.removeprefix("uri:")
            if isinstance(bucket_scope, str) and bucket_scope.startswith("uri:")
            else _normalize_observation_restricted_bucket(obs_uri)
        )
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, space_id)
            is_personal_space = (
                space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value
            ) or (space_row is None and space_id.startswith("personal:"))
            if is_personal_space and not eval_space_write_access(ctx, space_id, space_row):
                raise PermissionError(
                    f"Observation write ACL denied for personal space {space_id!r}"
                )
            await self._assert_restricted_dream_writable(
                cur, ctx, space_id, obs_uri, bucket_uri
            )

    async def list_active_l1_for_dream(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 500,
    ) -> list[MemoryItem]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")

        acl_sql, acl_params = _dream_write_acl_clause(ctx)
        clauses = [
            "m.tenant_id = %s",
            "m.space_id = %s",
            "m.layer = 'L1_fact'",
            "m.status = 'active'",
            "m.valid_to IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if visibility is not None:
            vis = Visibility(visibility)
            clauses.append("m.visibility = %s")
            params.append(vis.value)
        params.append(limit)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE {" AND ".join(clauses)}
                ORDER BY m.recorded_at DESC, m.id ASC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
            return await self._hydrate_items(cur, ctx.tenant_id, rows)

    async def update_memory_decay_weights(
        self,
        ctx: RequestContext,
        space_id: str,
        weights: dict[str, float],
    ) -> int:
        if not weights:
            return 0

        validated: list[tuple[str, float]] = []
        for mid, raw_w in sorted(weights.items()):
            if not isinstance(mid, str) or not mid:
                raise ValueError(f"memory_id must be a non-empty string, got {mid!r}")
            if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)):
                raise ValueError(
                    f"decay_weight must be a finite float in (0.0, 1.0], got {raw_w!r}"
                )
            fw = float(raw_w)
            if not math.isfinite(fw) or fw <= 0.0 or fw > 1.0:
                raise ValueError(
                    f"decay_weight must be a finite float in (0.0, 1.0], got {raw_w!r}"
                )
            validated.append((mid, fw))

        acl_sql, acl_params = _dream_write_acl_clause(ctx)
        updated = 0
        async with self._tenant_tx(ctx.tenant_id) as cur:
            for mid, fw in validated:
                await cur.execute(
                    f"""
                    UPDATE memory_items AS m
                    SET attrs_json = jsonb_set(
                        COALESCE(attrs_json, '{{}}'::jsonb),
                        '{{decay_weight}}',
                        to_jsonb(%s::double precision),
                        true
                    )
                    WHERE m.tenant_id = %s
                      AND m.space_id = %s
                      AND m.id = %s
                      AND m.status = 'active'
                      AND m.valid_to IS NULL
                      AND {acl_sql}
                    """,
                    [fw, ctx.tenant_id, space_id, mid, *acl_params],
                )
                updated += max(0, int(cur.rowcount or 0))
        return updated

    async def commit_dream_observation(
        self,
        ctx: RequestContext,
        observation: MemoryItem,
        embedding: list[float],
        *,
        bucket_scope: str,
        expected_parent_versions: dict[str, int],
        parent_source_pairs: list[tuple[str, str]],
        supersede_existing_in_bucket: bool = True,
    ) -> MemoryItem | None:
        if observation.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant observation write denied")
        if observation.layer != MemoryLayer.L2_OBSERVATION:
            raise ValueError(
                f"commit_dream_observation requires MemoryLayer.L2_OBSERVATION, "
                f"got {observation.layer!r}"
            )
        if len(embedding) != self.embedding_dim:
            raise ValueError(
                f"Expected embedding dimension {self.embedding_dim}, got {len(embedding)}"
            )
        if not expected_parent_versions:
            raise ValueError("expected_parent_versions must be non-empty")

        expected_versions: dict[str, int] = {}
        for pid, ver in expected_parent_versions.items():
            if not isinstance(pid, str) or not pid:
                raise ValueError(f"Invalid parent memory id: {pid!r}")
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
                raise ValueError(f"Invalid expected parent version for {pid!r}: {ver!r}")
            expected_versions[pid] = ver

        effective_bucket_scope = _compute_observation_bucket_scope(
            observation.visibility,
            user_id=observation.user_id,
            agent_id=observation.agent_id,
            uri_path=observation.uri_path,
        )
        if (
            not isinstance(bucket_scope, str)
            or not bucket_scope
            or bucket_scope != effective_bucket_scope
        ):
            raise PermissionError("Observation bucket_scope mismatch")

        if observation.visibility == Visibility.PRIVATE and observation.user_id != ctx.user_id:
            raise PermissionError("Cannot commit another user's private observation")
        if observation.visibility == Visibility.AGENT and observation.agent_id != ctx.agent_id:
            raise PermissionError("Cannot commit another agent's observation")

        parent_ids = sorted(expected_versions.keys())
        obs_id = observation.id or f"obs_{uuid.uuid4().hex[:12]}"
        obs_version = max(1, int(observation.version))
        now_utc = utc_now()
        fts_tokens = observation.fts_tokens or tokenize_for_fts(observation.text)
        content_hash = (
            observation.content_hash
            or hashlib.md5(
                " ".join(observation.text.strip().lower().split()).encode("utf-8")
            ).hexdigest()
        )
        attrs = dict(observation.attrs)
        attrs["bucket_scope"] = effective_bucket_scope
        attrs["parent_memory_ids"] = parent_ids
        vec_param = Vector(embedding)
        lock_key = (
            f"dream:{ctx.tenant_id}:{observation.space_id}:"
            f"{observation.visibility.value}:{effective_bucket_scope}"
        ).replace("\x00", "\\u0000")

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (lock_key,),
            )

            space_row = await self._fetch_space_write_row(cur, ctx, observation.space_id)
            is_personal_space = (
                space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value
            ) or (space_row is None and observation.space_id.startswith("personal:"))
            if is_personal_space and not eval_space_write_access(
                ctx, observation.space_id, space_row
            ):
                raise PermissionError(
                    f"Dream observation write ACL denied for space {observation.space_id!r}"
                )
            if observation.visibility == Visibility.TEAM:
                if not eval_space_write_access(ctx, observation.space_id, space_row):
                    raise PermissionError(
                        f"Dream observation write ACL denied for space {observation.space_id!r}"
                    )
            elif observation.visibility == Visibility.RESTRICTED:
                bucket_uri = _normalize_observation_restricted_bucket(observation.uri_path)
                await self._assert_restricted_dream_writable(
                    cur, ctx, observation.space_id, observation.uri_path, bucket_uri
                )

            await cur.execute(
                """
                SELECT id, version, status, valid_to, visibility, user_id, agent_id, uri_path
                FROM memory_items
                WHERE tenant_id = %s AND space_id = %s AND id = ANY(%s)
                ORDER BY id ASC
                FOR SHARE
                """,
                (ctx.tenant_id, observation.space_id, parent_ids),
            )
            parent_rows = await cur.fetchall()

            for prow in parent_rows:
                p_vis = Visibility(prow["visibility"])
                p_scope = compute_entity_owner_scope(
                    p_vis,
                    user_id=str(prow["user_id"]),
                    agent_id=str(prow["agent_id"]),
                    uri_path=str(prow["uri_path"]),
                )
                if (p_vis, p_scope) != (observation.visibility, effective_bucket_scope):
                    raise PermissionError("Cross-bucket consolidation forbidden")

            if len(parent_rows) != len(expected_versions):
                return None

            seen_parents: set[str] = set()
            for prow in parent_rows:
                pid = str(prow["id"])
                if pid not in expected_versions:
                    return None
                p_valid_to = _parse_dt(prow["valid_to"])
                if prow["status"] != MemoryStatus.ACTIVE.value or (
                    p_valid_to is not None and p_valid_to <= now_utc
                ):
                    return None
                if int(prow["version"]) != expected_versions[pid]:
                    return None
                seen_parents.add(pid)
            if len(seen_parents) != len(expected_versions):
                return None

            if supersede_existing_in_bucket:
                await cur.execute(
                    """
                    SELECT id, status, valid_to, version
                    FROM memory_items
                    WHERE tenant_id = %s
                      AND space_id = %s
                      AND layer = 'L2_observation'
                      AND status = 'active'
                      AND valid_to IS NULL
                      AND visibility = %s
                      AND attrs_json ->> 'bucket_scope' = %s
                    ORDER BY id ASC
                    FOR UPDATE
                    """,
                    (
                        ctx.tenant_id,
                        observation.space_id,
                        observation.visibility.value,
                        effective_bucket_scope,
                    ),
                )
                prior_rows = await cur.fetchall()
                for prior in prior_rows:
                    old_ver = int(prior["version"])
                    new_ver = old_ver + 1
                    prev_vt = _parse_dt(prior["valid_to"])
                    await cur.execute(
                        """
                        UPDATE memory_items
                        SET status = 'invalidated',
                            valid_to = %s,
                            expired_at = %s,
                            version = version + 1
                        WHERE tenant_id = %s AND id = %s
                        """,
                        (now_utc, now_utc, ctx.tenant_id, prior["id"]),
                    )
                    await cur.execute(
                        """
                        INSERT INTO memory_revisions (
                            id, tenant_id, memory_id, action, reason, actor_id,
                            before_json, after_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            ctx.tenant_id,
                            prior["id"],
                            "invalidate",
                            "dream_superseded",
                            ctx.user_id,
                            json.dumps(
                                {
                                    "status": prior["status"],
                                    "valid_to": prev_vt.isoformat() if prev_vt else None,
                                    "version": old_ver,
                                },
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                {
                                    "status": MemoryStatus.INVALIDATED.value,
                                    "valid_to": now_utc.isoformat(),
                                    "expired_at": now_utc.isoformat(),
                                    "version": new_ver,
                                    "superseded_by": obs_id,
                                },
                                ensure_ascii=False,
                            ),
                            now_utc,
                        ),
                    )

            try:
                await cur.execute(
                    """
                    INSERT INTO memory_items (
                        id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                        layer, fact_type, text, summary_l0, content_hash, fts_tokens, embedding,
                        attrs_json, valid_from, valid_to, recorded_at, expired_at, mentioned_at,
                        confidence, proof_count, status, extractor_model, prompt_version, version
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, NULL, %s, NULL, %s,
                        %s, %s, 'active', %s, %s, %s
                    )
                    RETURNING *
                    """,
                    (
                        obs_id,
                        ctx.tenant_id,
                        observation.space_id,
                        observation.user_id,
                        observation.agent_id,
                        observation.visibility.value,
                        observation.uri_path,
                        MemoryLayer.L2_OBSERVATION.value,
                        observation.fact_type.value,
                        observation.text,
                        observation.summary_l0,
                        content_hash,
                        fts_tokens,
                        vec_param,
                        Jsonb(attrs),
                        _ensure_utc(observation.valid_from) or now_utc,
                        _ensure_utc(observation.recorded_at) or now_utc,
                        _ensure_utc(observation.mentioned_at) or now_utc,
                        float(observation.confidence),
                        int(observation.proof_count),
                        observation.extractor_model,
                        observation.prompt_version,
                        obs_version,
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant observation write denied") from exc

            stored = await cur.fetchone()
            assert stored is not None

            seen_sources: set[str] = set()
            for raw_parent_id, raw_source_id in parent_source_pairs:
                sid = str(raw_source_id or "").strip()
                if not sid or sid in seen_sources:
                    continue
                seen_sources.add(sid)
                parent_mem_id = str(raw_parent_id or "").strip() or None
                await cur.execute(
                    """
                    INSERT INTO memory_provenance (
                        tenant_id, memory_id, source_id, parent_memory_id, created_at
                    ) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (memory_id, source_id) DO NOTHING
                    """,
                    (ctx.tenant_id, obs_id, sid, parent_mem_id, now_utc),
                )

            for parent_id in parent_ids:
                if parent_id == obs_id:
                    continue
                await cur.execute(
                    """
                    INSERT INTO memory_links (
                        id, tenant_id, space_id, from_memory_id, to_memory_id,
                        link_type, entity_id, weight, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (
                        tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id
                    )
                    DO UPDATE SET weight = GREATEST(memory_links.weight, EXCLUDED.weight)
                    """,
                    (
                        f"lnk_{uuid.uuid4().hex[:12]}",
                        ctx.tenant_id,
                        observation.space_id,
                        obs_id,
                        parent_id,
                        LinkType.RELATED.value,
                        "",
                        1.0,
                        now_utc,
                    ),
                )

            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    obs_id,
                    "dream_consolidate",
                    "dream_consolidation",
                    ctx.user_id,
                    json.dumps(
                        {
                            "text": observation.text,
                            "status": MemoryStatus.ACTIVE.value,
                            "version": obs_version,
                            "bucket_scope": effective_bucket_scope,
                            "parent_memory_ids": parent_ids,
                        },
                        ensure_ascii=False,
                    ),
                    now_utc,
                ),
            )
            return _row_to_item(stored, sorted(seen_sources))

    async def list_active_spaces_for_dream(
        self,
        ctx: RequestContext,
        *,
        limit: int = 100,
    ) -> list[SpaceRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")

        is_admin = 1 if "admin" in ctx.roles else 0
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT sp.*
                FROM spaces sp
                WHERE sp.tenant_id = %s
                  AND (
                      (sp.kind = 'personal' AND sp.owner_id = %s)
                      OR (
                          sp.kind != 'personal' AND (
                              %s = 1
                              OR sp.owner_id = %s
                              OR EXISTS (
                                  SELECT 1 FROM memory_acl a
                                  WHERE a.tenant_id = sp.tenant_id
                                    AND a.space_id = sp.id
                                    AND a.principal_id = %s
                                    AND a.permission IN ('write', 'admin')
                              )
                          )
                      )
                  )
                ORDER BY sp.created_at DESC, sp.id ASC
                LIMIT %s
                """,
                (ctx.tenant_id, ctx.user_id, is_admin, ctx.user_id, ctx.user_id, limit),
            )
            rows = await cur.fetchall()
            return [_row_to_space(r) for r in rows]

    async def get_active_subject_key(
        self, ctx: RequestContext, subject_id: str
    ) -> SubjectKeyRecord | None:
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM subject_keys
                WHERE tenant_id = %s AND subject_id_hash = %s AND status = 'active'
                ORDER BY key_version DESC, created_at DESC
                LIMIT 1
                """,
                (ctx.tenant_id, subject_hash),
            )
            row = await cur.fetchone()
            return _row_to_subject_key(row) if row is not None else None

    async def get_subject_key_by_id(
        self, ctx: RequestContext, key_id: str
    ) -> SubjectKeyRecord | None:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM subject_keys
                WHERE tenant_id = %s AND id = %s
                LIMIT 1
                """,
                (ctx.tenant_id, key_id),
            )
            row = await cur.fetchone()
            return _row_to_subject_key(row) if row is not None else None

    async def create_subject_key(
        self, ctx: RequestContext, key: SubjectKeyRecord
    ) -> SubjectKeyRecord:
        if key.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant subject key creation denied")
        lock_key = f"subject_key:{ctx.tenant_id}:{key.subject_id_hash}"
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (lock_key,),
            )
            await cur.execute(
                """
                SELECT COALESCE(MAX(key_version), 0) AS max_ver
                FROM subject_keys
                WHERE tenant_id = %s AND subject_id_hash = %s
                """,
                (ctx.tenant_id, key.subject_id_hash),
            )
            ver_row = await cur.fetchone()
            max_ver = int(ver_row["max_ver"]) if ver_row is not None else 0
            assigned_version = max_ver + 1 if max_ver > 0 else max(1, int(key.key_version))
            try:
                await cur.execute(
                    """
                    INSERT INTO subject_keys (
                        id, tenant_id, subject_id_hash, key_version,
                        kms_provider, kek_id, wrapped_dek, dek_nonce,
                        status, created_at, destroyed_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        key.id,
                        ctx.tenant_id,
                        key.subject_id_hash,
                        assigned_version,
                        key.kms_provider,
                        key.kek_id,
                        key.wrapped_dek,
                        key.dek_nonce,
                        key.status.value,
                        _ensure_utc(key.created_at),
                        _ensure_utc(key.destroyed_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant subject key write denied") from exc
            except psycopg.errors.UniqueViolation as exc:
                raise ConflictError(f"Subject key {key.id!r} already exists") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_subject_key(stored)

    async def destroy_subject_keys(
        self, ctx: RequestContext, subject_id: str
    ) -> int:
        if not eval_subject_erase_access(ctx, None, subject_id):
            raise PermissionError(
                "Only the subject owner or an authorized tenant admin may destroy subject keys"
            )
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                UPDATE subject_keys
                SET wrapped_dek = '',
                    dek_nonce = '',
                    status = 'destroyed',
                    destroyed_at = COALESCE(destroyed_at, %s)
                WHERE tenant_id = %s AND subject_id_hash = %s
                  AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                """,
                (utc_now(), ctx.tenant_id, subject_hash),
            )
            return max(0, int(cur.rowcount or 0))

    async def list_archivable_sources(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        older_than_days: int = 0,
        include_offloaded: bool = True,
        limit: int = 100,
    ) -> list[MemorySource]:
        if (
            isinstance(older_than_days, bool)
            or not isinstance(older_than_days, int)
            or older_than_days < 0
        ):
            raise ValueError(f"older_than_days must be >= 0, got {older_than_days!r}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"Archive access denied for space {space_id!r}")

            params: list[Any] = [ctx.tenant_id, space_id]
            age_clause = ""
            if older_than_days > 0:
                cutoff_dt = utc_now() - timedelta(days=older_than_days)
                if include_offloaded:
                    age_clause = """
                      AND (
                          s.created_at <= %s
                          OR LOWER(BTRIM(s.kind)) = 'tool_log'
                          OR (s.metadata_json -> 'offloaded') = 'true'::jsonb
                      )
                    """
                else:
                    age_clause = " AND s.created_at <= %s"
                params.append(cutoff_dt)
            params.append(limit)
            await cur.execute(
                f"""
                SELECT s.*
                FROM memory_sources s
                WHERE s.tenant_id = %s
                  AND s.space_id = %s
                  AND s.extract_status = 'done'
                  AND s.deleted_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM cold_archive_blobs b
                      WHERE b.tenant_id = s.tenant_id
                        AND b.source_id = s.id
                  ){age_clause}
                ORDER BY s.created_at ASC, s.id ASC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
            return [_row_to_source(r) for r in rows]

    async def mark_source_archived(
        self,
        ctx: RequestContext,
        blob: ColdArchiveBlob,
        *,
        placeholder: str,
        new_subject_key: SubjectKeyRecord | None = None,
    ) -> bool:
        if blob.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant archive write denied")
        if new_subject_key is not None:
            if new_subject_key.tenant_id != ctx.tenant_id:
                raise PermissionError("Cross-tenant subject key creation denied")
            expected_hash = compute_subject_key_hash(ctx.tenant_id, blob.subject_id)
            if new_subject_key.subject_id_hash != expected_hash:
                raise InvalidInputError(
                    "new_subject_key subject_id_hash does not match ColdArchiveBlob subject_id"
                )
            if new_subject_key.id != blob.key_id:
                raise InvalidInputError(
                    "new_subject_key.id does not match ColdArchiveBlob.key_id"
                )
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, blob.space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, blob.space_id, space_row):
                raise PermissionError(f"Archive write denied for space {blob.space_id!r}")

            await cur.execute(
                """
                SELECT id, subject_id, metadata_json
                FROM memory_sources
                WHERE tenant_id = %s AND space_id = %s AND id = %s AND deleted_at IS NULL
                FOR UPDATE
                """,
                (ctx.tenant_id, blob.space_id, blob.source_id),
            )
            src_row = await cur.fetchone()
            if src_row is None:
                return False
            if str(src_row["subject_id"]) != blob.subject_id:
                raise InvalidInputError(
                    "ColdArchiveBlob subject_id does not match memory_sources.subject_id"
                )

            if new_subject_key is not None:
                lock_key = f"subject_key:{ctx.tenant_id}:{new_subject_key.subject_id_hash}"
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (lock_key,),
                )
                await cur.execute(
                    """
                    SELECT COALESCE(MAX(key_version), 0) AS max_ver
                    FROM subject_keys
                    WHERE tenant_id = %s AND subject_id_hash = %s
                    """,
                    (ctx.tenant_id, new_subject_key.subject_id_hash),
                )
                ver_row = await cur.fetchone()
                max_ver = int(ver_row["max_ver"]) if ver_row is not None else 0
                assigned_version = (
                    max_ver + 1 if max_ver > 0 else max(1, int(new_subject_key.key_version))
                )
                try:
                    await cur.execute(
                        """
                        INSERT INTO subject_keys (
                            id, tenant_id, subject_id_hash, key_version,
                            kms_provider, kek_id, wrapped_dek, dek_nonce,
                            status, created_at, destroyed_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            new_subject_key.id,
                            ctx.tenant_id,
                            new_subject_key.subject_id_hash,
                            assigned_version,
                            new_subject_key.kms_provider,
                            new_subject_key.kek_id,
                            new_subject_key.wrapped_dek,
                            new_subject_key.dek_nonce,
                            new_subject_key.status.value,
                            _ensure_utc(new_subject_key.created_at),
                            _ensure_utc(new_subject_key.destroyed_at),
                        ),
                    )
                except psycopg.errors.InsufficientPrivilege as exc:
                    raise PermissionError("Cross-tenant subject key write denied") from exc
                except psycopg.errors.UniqueViolation as exc:
                    raise ConflictError(
                        f"Subject key {new_subject_key.id!r} already exists"
                    ) from exc

            try:
                await cur.execute(
                    """
                    INSERT INTO cold_archive_blobs (
                        source_id, tenant_id, space_id, subject_id, object_key,
                        archive_uri, key_id, ciphertext_sha256, plaintext_sha256,
                        plaintext_bytes, ciphertext_bytes, archived_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_id) DO UPDATE SET
                        object_key = EXCLUDED.object_key,
                        archive_uri = EXCLUDED.archive_uri,
                        key_id = EXCLUDED.key_id,
                        ciphertext_sha256 = EXCLUDED.ciphertext_sha256,
                        plaintext_sha256 = EXCLUDED.plaintext_sha256,
                        plaintext_bytes = EXCLUDED.plaintext_bytes,
                        ciphertext_bytes = EXCLUDED.ciphertext_bytes,
                        archived_at = EXCLUDED.archived_at
                    WHERE cold_archive_blobs.tenant_id = EXCLUDED.tenant_id
                      AND cold_archive_blobs.space_id = EXCLUDED.space_id
                    """,
                    (
                        blob.source_id,
                        ctx.tenant_id,
                        blob.space_id,
                        blob.subject_id,
                        blob.object_key,
                        blob.archive_uri,
                        blob.key_id,
                        blob.ciphertext_sha256,
                        blob.plaintext_sha256,
                        int(blob.plaintext_bytes),
                        int(blob.ciphertext_bytes),
                        _ensure_utc(blob.archived_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant cold archive write denied") from exc

            raw_meta = _parse_json(src_row["metadata_json"], {})
            merged_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            merged_meta.update(
                {
                    "archived": True,
                    "archive_uri": blob.archive_uri,
                    "archive_key_id": blob.key_id,
                }
            )
            await cur.execute(
                """
                UPDATE memory_sources
                SET content = %s, metadata_json = %s
                WHERE tenant_id = %s AND space_id = %s AND id = %s AND deleted_at IS NULL
                """,
                (
                    placeholder,
                    Jsonb(merged_meta),
                    ctx.tenant_id,
                    blob.space_id,
                    blob.source_id,
                ),
            )
            return True

    async def get_cold_archive_blobs(
        self, ctx: RequestContext, source_ids: list[str]
    ) -> dict[str, ColdArchiveBlob]:
        unique_ids = list(dict.fromkeys(sid for sid in source_ids if sid))
        if not unique_ids:
            return {}
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM cold_archive_blobs
                WHERE tenant_id = %s AND source_id = ANY(%s)
                """,
                (ctx.tenant_id, unique_ids),
            )
            rows = await cur.fetchall()
            return {str(r["source_id"]): _row_to_cold_archive_blob(r) for r in rows}

    async def list_subject_archive_blobs(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[ColdArchiveBlob]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row: dict[str, Any] | None = None
            if space_id is not None:
                await cur.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                    (ctx.tenant_id, space_id),
                )
                space_row = await cur.fetchone()
            if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                return []
            exclude_personal = space_id is None and ctx.user_id != subject_id
            blobs_filter = build_erase_space_filter(
                "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=True
            )
            params: list[Any] = (
                [ctx.tenant_id, subject_id, space_id]
                if space_id is not None
                else [ctx.tenant_id, subject_id]
            )
            await cur.execute(
                f"""
                SELECT * FROM cold_archive_blobs
                WHERE tenant_id = %s AND subject_id = %s{blobs_filter}
                ORDER BY archived_at ASC, source_id ASC
                """,
                params,
            )
            rows = await cur.fetchall()
            return [_row_to_cold_archive_blob(r) for r in rows]

    async def _scan_subject_erasure_counts(
        self,
        cur: Any,
        ctx: RequestContext,
        space_id: str | None,
        subject_id: str,
        *,
        include_orphans: bool,
    ) -> dict[str, int]:
        space_row: dict[str, Any] | None = None
        if space_id is not None:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces "
                "WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
        if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
            raise PermissionError(
                "Only the subject owner or an authorized tenant admin "
                "may inspect subject erasure scope"
            )
        exclude_personal = space_id is None and ctx.user_id != subject_id
        items_filter = build_erase_space_filter(
            "memory_items", space_id, exclude_personal=exclude_personal, pg=True
        )
        sources_filter = build_erase_space_filter(
            "memory_sources", space_id, exclude_personal=exclude_personal, pg=True
        )
        profiles_filter = build_erase_space_filter(
            "user_profiles", space_id, exclude_personal=exclude_personal, pg=True
        )
        slots_filter = build_erase_space_filter(
            "memory_slots", space_id, exclude_personal=exclude_personal, pg=True
        )
        reviews_filter = build_erase_space_filter(
            "review_queue", space_id, exclude_personal=exclude_personal, pg=True
        )
        links_filter = build_erase_space_filter(
            "memory_links", space_id, exclude_personal=exclude_personal, pg=True
        )
        entities_filter = build_erase_space_filter(
            "entities", space_id, exclude_personal=exclude_personal, pg=True
        )
        blobs_filter = build_erase_space_filter(
            "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=True
        )
        resources_filter = build_erase_space_filter(
            "memory_resources", space_id, exclude_personal=exclude_personal, pg=True
        )
        chunks_filter = build_erase_space_filter(
            "resource_chunks", space_id, exclude_personal=exclude_personal, pg=True
        )
        tags_filter = build_erase_space_filter(
            "memory_tags", space_id, exclude_personal=exclude_personal, pg=True
        )
        subject_params: list[Any] = (
            [ctx.tenant_id, subject_id, space_id]
            if space_id is not None
            else [ctx.tenant_id, subject_id]
        )
        scoped_prefix_params: list[Any] = (
            [ctx.tenant_id, space_id] if space_id is not None else [ctx.tenant_id]
        )

        erased_memory_ids, own_memory_set = await self._collect_subject_erasure_memory_ids(
            cur,
            ctx.tenant_id,
            space_id,
            subject_id,
            exclude_personal=exclude_personal,
        )
        items_count = len(erased_memory_ids)
        derived_obs_count = len(erased_memory_ids) - len(own_memory_set)

        prov_orphan = (
            """
            OR NOT EXISTS (
                SELECT 1 FROM memory_items mi
                WHERE mi.tenant_id = memory_provenance.tenant_id
                  AND mi.id = memory_provenance.memory_id
            )
            OR (
                memory_provenance.parent_memory_id IS NOT NULL
                AND memory_provenance.parent_memory_id != ''
                AND NOT EXISTS (
                    SELECT 1 FROM memory_items pm
                    WHERE pm.tenant_id = memory_provenance.tenant_id
                      AND pm.id = memory_provenance.parent_memory_id
                )
            )
            """
            if include_orphans
            else ""
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_provenance
            WHERE tenant_id = %s
              AND (
                  memory_id = ANY(%s)
                  OR parent_memory_id = ANY(%s)
                  OR memory_id IN (
                      SELECT id FROM memory_items
                      WHERE tenant_id = %s AND user_id = %s{items_filter}
                  )
                  OR source_id IN (
                      SELECT id FROM memory_sources
                      WHERE tenant_id = %s AND subject_id = %s{sources_filter}
                  ){prov_orphan}
              )
            """,
            [
                ctx.tenant_id,
                erased_memory_ids,
                erased_memory_ids,
                *subject_params,
                *subject_params,
            ],
        )
        prov_row = await cur.fetchone()
        prov_count = int(prov_row["cnt"]) if prov_row is not None else 0

        rev_orphan = (
            """
            OR (
                NOT EXISTS (
                    SELECT 1 FROM memory_items mi
                    WHERE mi.tenant_id = memory_revisions.tenant_id
                      AND mi.id = memory_revisions.memory_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM memory_slots ms
                    WHERE ms.tenant_id = memory_revisions.tenant_id
                      AND ms.id = memory_revisions.memory_id
                )
            )
            """
            if include_orphans
            else ""
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_revisions
            WHERE tenant_id = %s
              AND (
                  memory_id = ANY(%s)
                  OR memory_id IN (
                      SELECT id FROM memory_items
                      WHERE tenant_id = %s AND user_id = %s{items_filter}
                  )
                  OR memory_id IN (
                      SELECT id FROM memory_slots
                      WHERE tenant_id = %s AND subject_id = %s{slots_filter}
                  ){rev_orphan}
              )
            """,
            [ctx.tenant_id, erased_memory_ids, *subject_params, *subject_params],
        )
        rev_row = await cur.fetchone()
        rev_count = int(rev_row["cnt"]) if rev_row is not None else 0

        link_orphan = (
            """
            OR NOT EXISTS (
                SELECT 1 FROM memory_items mi
                WHERE mi.tenant_id = memory_links.tenant_id
                  AND mi.id = memory_links.from_memory_id
            )
            OR NOT EXISTS (
                SELECT 1 FROM memory_items mi
                WHERE mi.tenant_id = memory_links.tenant_id
                  AND mi.id = memory_links.to_memory_id
            )
            OR (
                memory_links.entity_id != ''
                AND NOT EXISTS (
                    SELECT 1 FROM entities e
                    WHERE e.tenant_id = memory_links.tenant_id
                      AND e.id = memory_links.entity_id
                )
            )
            """
            if include_orphans
            else ""
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_links
            WHERE tenant_id = %s{links_filter}
              AND (
                  from_memory_id = ANY(%s)
                  OR to_memory_id = ANY(%s)
                  OR from_memory_id IN (
                      SELECT id FROM memory_items
                      WHERE tenant_id = %s AND user_id = %s{items_filter}
                  )
                  OR to_memory_id IN (
                      SELECT id FROM memory_items
                      WHERE tenant_id = %s AND user_id = %s{items_filter}
                  )
                  OR entity_id IN (
                      SELECT id FROM entities
                      WHERE tenant_id = %s AND visibility = 'private'
                        AND user_id = %s{entities_filter}
                  ){link_orphan}
              )
            """,
            [
                *scoped_prefix_params,
                erased_memory_ids,
                erased_memory_ids,
                *subject_params,
                *subject_params,
                *subject_params,
            ],
        )
        links_row = await cur.fetchone()
        links_count = int(links_row["cnt"]) if links_row is not None else 0

        attrs_ref_sql = _pg_attrs_has_entity_id_sql("m", "= entities.id")
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM entities
            WHERE tenant_id = %s{entities_filter}
              AND (
                  (visibility = 'private' AND user_id = %s)
                  OR (
                      user_id = %s
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_links l
                          WHERE l.tenant_id = entities.tenant_id
                            AND l.space_id = entities.space_id
                            AND l.entity_id = entities.id
                            AND NOT (
                                l.from_memory_id = ANY(%s)
                                OR l.to_memory_id = ANY(%s)
                            )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_items m
                          WHERE m.tenant_id = entities.tenant_id
                            AND m.space_id = entities.space_id
                            AND NOT (m.id = ANY(%s))
                            AND {attrs_ref_sql}
                      )
                  )
              )
            """,
            [
                *scoped_prefix_params,
                subject_id,
                subject_id,
                erased_memory_ids,
                erased_memory_ids,
                erased_memory_ids,
            ],
        )
        entities_row = await cur.fetchone()
        entities_count = int(entities_row["cnt"]) if entities_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM cold_archive_blobs
            WHERE tenant_id = %s AND subject_id = %s{blobs_filter}
            """,
            subject_params,
        )
        blobs_row = await cur.fetchone()
        archive_blobs_count = int(blobs_row["cnt"]) if blobs_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_sources
            WHERE tenant_id = %s AND subject_id = %s{sources_filter}
            """,
            subject_params,
        )
        sources_row = await cur.fetchone()
        sources_count = int(sources_row["cnt"]) if sources_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM user_profiles
            WHERE tenant_id = %s AND subject_id = %s{profiles_filter}
            """,
            subject_params,
        )
        profiles_row = await cur.fetchone()
        profiles_count = int(profiles_row["cnt"]) if profiles_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_slots
            WHERE tenant_id = %s AND subject_id = %s{slots_filter}
            """,
            subject_params,
        )
        slots_row = await cur.fetchone()
        slots_count = int(slots_row["cnt"]) if slots_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM review_queue
            WHERE tenant_id = %s AND subject_id = %s{reviews_filter}
            """,
            subject_params,
        )
        reviews_row = await cur.fetchone()
        reviews_count = int(reviews_row["cnt"]) if reviews_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_resources
            WHERE tenant_id = %s AND subject_id = %s{resources_filter}
            """,
            subject_params,
        )
        resources_row = await cur.fetchone()
        resources_count = int(resources_row["cnt"]) if resources_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM resource_chunks
            WHERE tenant_id = %s{chunks_filter}
              AND (
                  subject_id = %s
                  OR resource_id IN (
                      SELECT id FROM memory_resources
                      WHERE tenant_id = %s AND subject_id = %s{resources_filter}
                  )
              )
            """,
            [*scoped_prefix_params, subject_id, *subject_params],
        )
        chunks_row = await cur.fetchone()
        chunks_count = int(chunks_row["cnt"]) if chunks_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_tags
            WHERE tenant_id = %s{tags_filter}
              AND (
                  subject_id = %s
                  OR (target_kind = 'memory' AND target_id = ANY(%s))
                  OR (
                      target_kind = 'resource'
                      AND target_id IN (
                          SELECT id FROM memory_resources
                          WHERE tenant_id = %s AND subject_id = %s{resources_filter}
                      )
                  )
              )
            """,
            [*scoped_prefix_params, subject_id, erased_memory_ids, *subject_params],
        )
        tags_row = await cur.fetchone()
        tags_count = int(tags_row["cnt"]) if tags_row is not None else 0

        mm_filter = build_erase_space_filter(
            "mental_models", space_id, exclude_personal=exclude_personal, pg=True
        )
        aliases_filter = build_erase_space_filter(
            "entity_aliases", space_id, exclude_personal=exclude_personal, pg=True
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM mental_models
            WHERE tenant_id = %s AND user_id = %s{mm_filter}
            """,
            subject_params,
        )
        mm_row = await cur.fetchone()
        mm_count = int(mm_row["cnt"]) if mm_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM entity_aliases
            WHERE tenant_id = %s{aliases_filter}
              AND (
                  user_id = %s
                  OR NOT EXISTS (
                      SELECT 1 FROM entities e
                      WHERE e.tenant_id = entity_aliases.tenant_id
                        AND e.id = entity_aliases.entity_id
                  )
              )
            """,
            [*scoped_prefix_params, subject_id],
        )
        aliases_row = await cur.fetchone()
        aliases_count = int(aliases_row["cnt"]) if aliases_row is not None else 0

        scoped_keys_filter = build_erase_space_filter(
            "scoped_api_keys", space_id, exclude_personal=exclude_personal, pg=True
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM scoped_api_keys
            WHERE tenant_id = %s AND created_by = %s{scoped_keys_filter}
            """,
            subject_params,
        )
        scoped_keys_row = await cur.fetchone()
        scoped_keys_count = int(scoped_keys_row["cnt"]) if scoped_keys_row is not None else 0

        attachments_filter = build_erase_space_filter(
            "memory_attachments", space_id, exclude_personal=exclude_personal, pg=True
        )
        await cur.execute(
            f"""
            SELECT
                COUNT(*) AS cnt,
                COALESCE(
                    SUM(
                        CASE
                            WHEN encrypted AND status = 'active' AND deleted_at IS NULL
                            THEN 1
                            ELSE 0
                        END
                    ),
                    0
                ) AS enc_cnt
            FROM memory_attachments
            WHERE tenant_id = %s AND subject_id = %s{attachments_filter}
            """,
            subject_params,
        )
        attachments_row = await cur.fetchone()
        attachments_count = int(attachments_row["cnt"]) if attachments_row is not None else 0
        in_scope_enc_attachments = (
            int(attachments_row.get("enc_cnt") or 0) if attachments_row is not None else 0
        )

        cursors_filter = build_erase_space_filter(
            "sync_cursors", space_id, exclude_personal=exclude_personal, pg=True
        )
        connectors_filter = build_erase_space_filter(
            "sync_connectors", space_id, exclude_personal=exclude_personal, pg=True
        )
        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM sync_cursors
            WHERE tenant_id = %s{cursors_filter}
              AND (
                  subject_id = %s
                  OR connector_id IN (
                      SELECT id FROM sync_connectors
                      WHERE tenant_id = %s AND subject_id = %s{connectors_filter}
                  )
              )
            """,
            [*scoped_prefix_params, subject_id, *subject_params],
        )
        cursors_row = await cur.fetchone()
        cursors_count = int(cursors_row["cnt"]) if cursors_row is not None else 0

        await cur.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM sync_connectors
            WHERE tenant_id = %s AND subject_id = %s{connectors_filter}
            """,
            subject_params,
        )
        connectors_row = await cur.fetchone()
        connectors_count = int(connectors_row["cnt"]) if connectors_row is not None else 0

        await cur.execute(
            """
            SELECT (
                (
                    SELECT COUNT(*) FROM cold_archive_blobs
                    WHERE tenant_id = %s AND subject_id = %s
                ) + (
                    SELECT COUNT(*) FROM memory_attachments
                    WHERE tenant_id = %s AND subject_id = %s
                      AND encrypted = TRUE AND status = 'active' AND deleted_at IS NULL
                )
            ) AS cnt
            """,
            (ctx.tenant_id, subject_id, ctx.tenant_id, subject_id),
        )
        total_blobs_row = await cur.fetchone()
        total_subject_blobs = int(total_blobs_row["cnt"]) if total_blobs_row is not None else 0
        out_of_scope_blobs = max(
            0, total_subject_blobs - (archive_blobs_count + in_scope_enc_attachments)
        )
        active_keys_count = 0
        if out_of_scope_blobs == 0:
            subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
            await cur.execute(
                """
                SELECT COUNT(*) AS cnt FROM subject_keys
                WHERE tenant_id = %s AND subject_id_hash = %s
                  AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                """,
                (ctx.tenant_id, subject_hash),
            )
            keys_row = await cur.fetchone()
            active_keys_count = int(keys_row["cnt"]) if keys_row is not None else 0

        counts: dict[str, int] = {
            "items": items_count,
            "derived_observations": derived_obs_count,
            "sources": sources_count,
            "profiles": profiles_count,
            "provenance": prov_count,
            "revisions": rev_count,
            "slots": slots_count,
            "reviews": reviews_count,
            "memory_links": links_count,
            "entities": entities_count,
            "archive_blobs": archive_blobs_count,
            "memory_resources": resources_count,
            "resource_chunks": chunks_count,
            "memory_tags": tags_count,
            "mental_models": mm_count,
            "entity_aliases": aliases_count,
            "scoped_api_keys": scoped_keys_count,
            "memory_attachments": attachments_count,
            "sync_cursors": cursors_count,
            "sync_connectors": connectors_count,
        }
        if include_orphans:
            counts["active_subject_keys"] = active_keys_count
            counts["memory_vec"] = 0
            counts["memory_fts"] = 0
            counts["resource_chunks_vec"] = 0
            counts["resource_chunks_fts"] = 0
        else:
            counts["active_keys"] = active_keys_count
        return counts

    async def preview_subject_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            return await self._scan_subject_erasure_counts(
                cur, ctx, space_id, subject_id, include_orphans=False
            )

    async def verify_subject_erasure_residue(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            return await self._scan_subject_erasure_counts(
                cur, ctx, space_id, subject_id, include_orphans=True
            )

    async def list_active_subject_key_ids(
        self, ctx: RequestContext, subject_id: str
    ) -> list[str]:
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id FROM subject_keys
                WHERE tenant_id = %s AND subject_id_hash = %s AND status = 'active'
                ORDER BY key_version ASC, created_at ASC, id ASC
                """,
                (ctx.tenant_id, subject_hash),
            )
            rows = await cur.fetchall()
            return [str(r["id"]) for r in rows]

    async def save_erasure_request(
        self, ctx: RequestContext, record: ErasureRequestRecord
    ) -> ErasureRequestRecord:
        if record.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant erasure request write denied")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            try:
                await cur.execute(
                    """
                    INSERT INTO erasure_requests (
                        id, tenant_id, space_id, subject_id_hash, requested_by, reason,
                        status, erased_counts_json, post_scan_json, destroyed_key_ids_json,
                        certificate_json, certificate_sha256, signature_algorithm,
                        signing_key_id, signature, created_at, completed_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    RETURNING *
                    """,
                    (
                        record.id,
                        ctx.tenant_id,
                        record.space_id,
                        record.subject_id_hash,
                        record.requested_by,
                        record.reason,
                        record.status.value,
                        Jsonb(record.erased_counts),
                        Jsonb(record.post_scan.model_dump(mode="json")),
                        Jsonb(record.destroyed_key_ids),
                        Jsonb(record.certificate),
                        record.certificate_sha256,
                        record.signature_algorithm,
                        record.signing_key_id,
                        record.signature,
                        _ensure_utc(record.created_at),
                        _ensure_utc(record.completed_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant erasure request write denied") from exc
            except psycopg.errors.UniqueViolation as exc:
                raise ConflictError(f"Erasure request {record.id!r} already exists") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_erasure_request(stored)

    async def get_erasure_request(
        self, ctx: RequestContext, request_id: str
    ) -> ErasureRequestRecord | None:
        is_admin = 1 if "admin" in ctx.roles else 0
        caller_hash = compute_subject_key_hash(ctx.tenant_id, ctx.user_id)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM erasure_requests
                WHERE tenant_id = %s
                  AND id = %s
                  AND (%s = 1 OR requested_by = %s OR subject_id_hash = %s)
                LIMIT 1
                """,
                (ctx.tenant_id, request_id, is_admin, ctx.user_id, caller_hash),
            )
            row = await cur.fetchone()
            return _row_to_erasure_request(row) if row is not None else None

    async def list_erasure_requests(
        self,
        ctx: RequestContext,
        *,
        space_id: str | None = None,
        limit: int = 50,
    ) -> list[ErasureRequestRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")
        is_admin = 1 if "admin" in ctx.roles else 0
        caller_hash = compute_subject_key_hash(ctx.tenant_id, ctx.user_id)
        clauses = [
            "tenant_id = %s",
            "(%s = 1 OR requested_by = %s OR subject_id_hash = %s)",
        ]
        params: list[Any] = [ctx.tenant_id, is_admin, ctx.user_id, caller_hash]
        if space_id is not None:
            clauses.append("space_id = %s")
            params.append(space_id)
        params.append(limit)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT * FROM erasure_requests
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
            return [_row_to_erasure_request(r) for r in rows]

    async def get_tenant_quota(self, tenant_id: str) -> TenantQuotaRecord | None:
        async with self._tenant_tx(tenant_id) as cur:
            await cur.execute(
                "SELECT * FROM tenant_quotas WHERE tenant_id = %s LIMIT 1",
                (tenant_id,),
            )
            row = await cur.fetchone()
            return _row_to_tenant_quota(row) if row is not None else None

    async def upsert_tenant_quota(self, quota: TenantQuotaRecord) -> TenantQuotaRecord:
        async with self._tenant_tx(quota.tenant_id) as cur:
            await cur.execute(
                """
                INSERT INTO tenant_quotas (
                    tenant_id, max_qps, monthly_token_budget,
                    max_active_memories, max_storage_bytes,
                    updated_by, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id) DO UPDATE SET
                    max_qps = EXCLUDED.max_qps,
                    monthly_token_budget = EXCLUDED.monthly_token_budget,
                    max_active_memories = EXCLUDED.max_active_memories,
                    max_storage_bytes = EXCLUDED.max_storage_bytes,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (
                    quota.tenant_id,
                    quota.max_qps,
                    quota.monthly_token_budget,
                    quota.max_active_memories,
                    quota.max_storage_bytes,
                    quota.updated_by,
                    _ensure_utc(quota.updated_at),
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return _row_to_tenant_quota(row)

    async def record_usage_entry(self, entry: UsageLedgerEntry) -> UsageLedgerEntry:
        async with self._tenant_tx(entry.tenant_id) as cur:
            try:
                await cur.execute(
                    """
                    INSERT INTO usage_ledger (
                        id, tenant_id, space_id, operation, model,
                        prompt_tokens, completion_tokens, total_tokens,
                        cost_usd, estimated, latency_ms, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        entry.id,
                        entry.tenant_id,
                        entry.space_id,
                        entry.operation.value,
                        entry.model,
                        int(entry.prompt_tokens),
                        int(entry.completion_tokens),
                        int(entry.total_tokens),
                        float(entry.cost_usd),
                        bool(entry.estimated),
                        float(entry.latency_ms),
                        _ensure_utc(entry.created_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant usage ledger write denied") from exc
            except psycopg.errors.UniqueViolation as exc:
                raise ConflictError(f"Usage ledger entry {entry.id!r} already exists") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_usage_entry(stored)

    async def query_usage_summary(
        self,
        tenant_id: str,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        space_id: str | None = None,
        operation: UsageOperation | None = None,
    ) -> TenantUsageSummaryResponse:
        norm_from = _ensure_utc(from_ts)
        norm_to = _ensure_utc(to_ts)
        op_enum = UsageOperation(operation) if operation is not None else None
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if norm_from is not None:
            clauses.append("created_at >= %s")
            params.append(norm_from)
        if norm_to is not None:
            clauses.append("created_at <= %s")
            params.append(norm_to)
        if space_id is not None:
            clauses.append("space_id = %s")
            params.append(space_id)
        if op_enum is not None:
            clauses.append("operation = %s")
            params.append(op_enum.value)
        where_sql = " AND ".join(clauses)

        async with self._tenant_tx(tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(CASE WHEN estimated THEN 1 ELSE 0 END), 0) AS estimated_calls
                FROM usage_ledger
                WHERE {where_sql}
                """,
                params,
            )
            totals_row = await cur.fetchone()

            async def _fetch_breakdown(key_expr: str) -> list[UsageBreakdownItem]:
                await cur.execute(
                    f"""
                    SELECT
                        {key_expr} AS bucket_key,
                        COUNT(*) AS call_count,
                        COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                        COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(
                            SUM(CASE WHEN estimated THEN 1 ELSE 0 END), 0
                        ) AS estimated_calls
                    FROM usage_ledger
                    WHERE {where_sql}
                    GROUP BY {key_expr}
                    ORDER BY bucket_key ASC
                    """,
                    params,
                )
                rows = await cur.fetchall()
                return [_row_to_usage_breakdown(r) for r in rows]

            by_operation = await _fetch_breakdown("operation")
            by_model = await _fetch_breakdown("model")
            by_space = await _fetch_breakdown("space_id")
            by_day = await _fetch_breakdown("TO_CHAR(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')")

        return TenantUsageSummaryResponse(
            tenant_id=tenant_id,
            from_ts=norm_from,
            to_ts=norm_to,
            space_id=space_id,
            operation=op_enum,
            total_calls=int(totals_row["total_calls"]) if totals_row is not None else 0,
            prompt_tokens=int(totals_row["prompt_tokens"]) if totals_row is not None else 0,
            completion_tokens=(
                int(totals_row["completion_tokens"]) if totals_row is not None else 0
            ),
            total_tokens=int(totals_row["total_tokens"]) if totals_row is not None else 0,
            total_cost_usd=(
                round(float(totals_row["total_cost_usd"]), 8) if totals_row is not None else 0.0
            ),
            estimated_calls=int(totals_row["estimated_calls"]) if totals_row is not None else 0,
            by_operation=by_operation,
            by_model=by_model,
            by_space=by_space,
            by_day=by_day,
        )

    async def get_tenant_resource_usage(
        self,
        tenant_id: str,
        *,
        month_start: datetime,
    ) -> TenantResourceUsage:
        month_utc = _ensure_utc(month_start)
        async with self._tenant_tx(tenant_id) as cur:
            await cur.execute(
                """
                SELECT
                    COALESCE(
                        SUM(CASE WHEN status = 'active' AND valid_to IS NULL THEN 1 ELSE 0 END),
                        0
                    ) AS active_memories,
                    COALESCE(SUM(OCTET_LENGTH(text)), 0) AS items_bytes
                FROM memory_items
                WHERE tenant_id = %s AND status != 'deleted'
                """,
                (tenant_id,),
            )
            items_row = await cur.fetchone()

            await cur.execute(
                """
                SELECT COALESCE(SUM(OCTET_LENGTH(content)), 0) AS sources_bytes
                FROM memory_sources
                WHERE tenant_id = %s AND deleted_at IS NULL
                """,
                (tenant_id,),
            )
            sources_row = await cur.fetchone()

            await cur.execute(
                """
                SELECT COALESCE(SUM(OCTET_LENGTH(content)), 0) AS resources_bytes
                FROM memory_resources
                WHERE tenant_id = %s AND status = 'active' AND deleted_at IS NULL
                """,
                (tenant_id,),
            )
            resources_row = await cur.fetchone()

            await cur.execute(
                """
                SELECT COALESCE(SUM(plaintext_bytes), 0) AS archive_bytes
                FROM cold_archive_blobs
                WHERE tenant_id = %s
                """,
                (tenant_id,),
            )
            archive_row = await cur.fetchone()

            await cur.execute(
                """
                SELECT COALESCE(SUM(byte_size), 0) AS attachments_bytes
                FROM memory_attachments
                WHERE tenant_id = %s AND status = 'active' AND deleted_at IS NULL
                """,
                (tenant_id,),
            )
            attachments_row = await cur.fetchone()

            await cur.execute(
                """
                SELECT
                    COALESCE(SUM(total_tokens), 0) AS current_month_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS current_month_cost_usd
                FROM usage_ledger
                WHERE tenant_id = %s AND created_at >= %s
                """,
                (tenant_id, month_utc),
            )
            usage_row = await cur.fetchone()

        active_memories = int(items_row["active_memories"]) if items_row is not None else 0
        items_bytes = int(items_row["items_bytes"]) if items_row is not None else 0
        sources_bytes = int(sources_row["sources_bytes"]) if sources_row is not None else 0
        resources_bytes = int(resources_row["resources_bytes"]) if resources_row is not None else 0
        archive_bytes = int(archive_row["archive_bytes"]) if archive_row is not None else 0
        attachments_bytes = (
            int(attachments_row["attachments_bytes"]) if attachments_row is not None else 0
        )
        month_tokens = int(usage_row["current_month_tokens"]) if usage_row is not None else 0
        month_cost = float(usage_row["current_month_cost_usd"]) if usage_row is not None else 0.0
        return TenantResourceUsage(
            active_memories=active_memories,
            storage_bytes=(
                items_bytes + sources_bytes + resources_bytes + archive_bytes + attachments_bytes
            ),
            current_month_tokens=month_tokens,
            current_month_cost_usd=round(month_cost, 8),
        )

    async def _hydrate_tags_map(
        self,
        cur: Any,
        tenant_id: str,
        target_kind: Literal["memory", "resource"],
        target_ids: list[str],
    ) -> dict[str, list[str]]:
        if not target_ids:
            return {}
        await cur.execute(
            """
            SELECT target_id, tag
            FROM memory_tags
            WHERE tenant_id = %s AND target_kind = %s AND target_id = ANY(%s)
            ORDER BY tag ASC
            """,
            (tenant_id, target_kind, target_ids),
        )
        rows = await cur.fetchall()
        tags_map: dict[str, list[str]] = {}
        for r in rows:
            tags_map.setdefault(str(r["target_id"]), []).append(str(r["tag"]))
        return tags_map

    async def _upsert_tags_in_tx(
        self,
        cur: Any,
        tenant_id: str,
        space_id: str,
        *,
        target_kind: Literal["memory", "resource"],
        target_id: str,
        subject_id: str,
        visibility: Visibility,
        uri_path: str,
        agent_id: str,
        tags: list[str],
    ) -> list[str]:
        cleaned = normalize_tags(tags, max_tags=5)
        if not cleaned:
            return []
        now_utc = utc_now()
        for tag in cleaned:
            await cur.execute(
                """
                INSERT INTO memory_tags (
                    tenant_id, space_id, subject_id, target_kind, target_id,
                    tag, visibility, uri_path, agent_id, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, target_kind, target_id, tag) DO NOTHING
                """,
                (
                    tenant_id,
                    space_id,
                    subject_id,
                    target_kind,
                    target_id,
                    tag,
                    visibility.value,
                    uri_path,
                    agent_id,
                    now_utc,
                ),
            )
        return cleaned

    async def save_resource_with_chunks(
        self,
        ctx: RequestContext,
        resource: MemoryResource,
        chunks: list[ResourceChunk],
        embeddings: list[list[float]],
        tags: list[str] | None = None,
    ) -> tuple[MemoryResource, bool]:
        validate_resource_write_preconditions(ctx, resource)
        if len(chunks) != len(embeddings):
            raise InvalidInputError(
                f"Chunk count ({len(chunks)}) does not match embedding count ({len(embeddings)})"
            )
        for emb in embeddings:
            self._assert_embedding_dim(emb)
        cleaned_tags = normalize_tags(tags if tags is not None else resource.tags, max_tags=5)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, resource.space_id)
            if not eval_space_write_access(ctx, resource.space_id, space_row):
                raise PermissionError(f"Write access denied for space '{resource.space_id}'")
            if resource.visibility == Visibility.RESTRICTED:
                await self._assert_restricted_slot_writable(
                    cur, ctx, resource.space_id, resource.uri_path
                )

            await cur.execute(
                """
                SELECT * FROM memory_resources
                WHERE tenant_id = %s AND space_id = %s AND subject_id = %s
                  AND content_hash = %s AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                """,
                (
                    ctx.tenant_id,
                    resource.space_id,
                    resource.subject_id,
                    resource.content_hash,
                ),
            )
            existing = await cur.fetchone()
            if existing is not None:
                existing_id = str(existing["id"])
                if cleaned_tags:
                    await self._upsert_tags_in_tx(
                        cur,
                        ctx.tenant_id,
                        resource.space_id,
                        target_kind="resource",
                        target_id=existing_id,
                        subject_id=str(existing["subject_id"]),
                        visibility=Visibility(str(existing["visibility"])),
                        uri_path=str(existing["uri_path"]),
                        agent_id=str(existing["agent_id"]),
                        tags=cleaned_tags,
                    )
                tmap = await self._hydrate_tags_map(cur, ctx.tenant_id, "resource", [existing_id])
                return _row_to_resource(existing, tmap.get(existing_id, [])), False

            try:
                await cur.execute(
                    """
                    INSERT INTO memory_resources (
                        id, tenant_id, space_id, subject_id, agent_id, visibility, uri_path,
                        title, summary_l0, outline_l1, content, content_hash,
                        char_count, line_count, chunk_count, pii_redacted,
                        matched_guard_rules_json, metadata_json, media_type,
                        attachment_uri, source_connector, external_etag, external_ref,
                        status, created_at, updated_at, deleted_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    RETURNING *
                    """,
                    (
                        resource.id,
                        ctx.tenant_id,
                        resource.space_id,
                        resource.subject_id,
                        resource.agent_id,
                        resource.visibility.value,
                        resource.uri_path,
                        resource.title,
                        resource.summary_l0,
                        resource.outline_l1,
                        resource.content,
                        resource.content_hash,
                        resource.char_count,
                        resource.line_count,
                        len(chunks),
                        bool(resource.pii_redacted),
                        Jsonb(resource.matched_guard_rules),
                        Jsonb(resource.metadata),
                        resource.media_type,
                        resource.attachment_uri,
                        resource.source_connector,
                        resource.external_etag,
                        resource.external_ref,
                        resource.status,
                        _ensure_utc(resource.created_at),
                        _ensure_utc(resource.updated_at),
                        _ensure_utc(resource.deleted_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant resource write denied by RLS") from exc
            stored_row = await cur.fetchone()
            assert stored_row is not None

            for chk, emb in zip(chunks, embeddings, strict=True):
                fts_tokens = chk.fts_tokens or tokenize_for_fts(
                    f"{chk.heading_breadcrumb} {chk.text}".strip()
                )
                content_hash = chk.content_hash or hashlib.md5(
                    chk.text.encode("utf-8")
                ).hexdigest()
                await cur.execute(
                    """
                    INSERT INTO resource_chunks (
                        id, tenant_id, space_id, resource_id, subject_id, agent_id,
                        visibility, uri_path, chunk_index, heading_breadcrumb,
                        start_line, end_line, text, fts_tokens, embedding,
                        content_hash, created_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        chk.id,
                        ctx.tenant_id,
                        resource.space_id,
                        resource.id,
                        resource.subject_id,
                        resource.agent_id,
                        resource.visibility.value,
                        resource.uri_path,
                        chk.chunk_index,
                        chk.heading_breadcrumb,
                        chk.start_line,
                        chk.end_line,
                        chk.text,
                        fts_tokens,
                        Vector(emb),
                        content_hash,
                        _ensure_utc(chk.created_at),
                    ),
                )

            if cleaned_tags:
                await self._upsert_tags_in_tx(
                    cur,
                    ctx.tenant_id,
                    resource.space_id,
                    target_kind="resource",
                    target_id=resource.id,
                    subject_id=resource.subject_id,
                    visibility=resource.visibility,
                    uri_path=resource.uri_path,
                    agent_id=resource.agent_id,
                    tags=cleaned_tags,
                )

            return _row_to_resource(stored_row, cleaned_tags), True

    async def get_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> MemoryResource | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "r")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT r.* FROM memory_resources r
                WHERE r.tenant_id = %s AND r.space_id = %s AND r.id = %s
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, resource_id, *acl_params],
            )
            row = await cur.fetchone()
            if row is None:
                return None
            tmap = await self._hydrate_tags_map(cur, ctx.tenant_id, "resource", [resource_id])
            return _row_to_resource(row, tmap.get(resource_id, []))

    async def list_resources(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        uri_prefix: str | None = None,
        tag: str | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[MemoryResource], int]:
        if limit <= 0:
            return [], 0
        safe_offset = max(0, offset)
        acl_sql, acl_params = _scoped_acl_clause(ctx, "r")
        clauses = ["r.tenant_id = %s", "r.space_id = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if as_of is None:
            clauses.append("r.status = 'active' AND r.deleted_at IS NULL")
        else:
            as_of_utc = _ensure_utc(as_of)
            clauses.append(
                "r.created_at <= %s AND (r.deleted_at IS NULL OR r.deleted_at > %s)"
            )
            params.extend([as_of_utc, as_of_utc])
        if uri_prefix and uri_prefix != "mem://":
            clauses.append("LEFT(r.uri_path, LENGTH(%s)) = %s")
            params.extend([uri_prefix, uri_prefix])
        if tag is not None:
            norm_tag = normalize_tags([tag], max_tags=1)[0]
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = r.tenant_id AND mt.target_kind = 'resource' "
                "AND mt.target_id = r.id AND mt.tag = %s"
                ")"
            )
            params.append(norm_tag)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"SELECT COUNT(*) AS total FROM memory_resources r WHERE {where_sql}",
                params,
            )
            total_row = await cur.fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            await cur.execute(
                f"""
                SELECT r.* FROM memory_resources r
                WHERE {where_sql}
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, safe_offset],
            )
            rows = await cur.fetchall()
            rids = [str(r["id"]) for r in rows]
            tmap = await self._hydrate_tags_map(cur, ctx.tenant_id, "resource", rids)
            return [_row_to_resource(r, tmap.get(str(r["id"]), [])) for r in rows], total

    async def list_resource_chunks(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> list[ResourceChunk]:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "c")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT c.*
                FROM resource_chunks c
                JOIN memory_resources r
                  ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                WHERE c.tenant_id = %s AND c.space_id = %s AND c.resource_id = %s
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {acl_sql}
                ORDER BY c.chunk_index ASC, c.id ASC
                """,
                [ctx.tenant_id, space_id, resource_id, *acl_params],
            )
            rows = await cur.fetchall()
            if not rows:
                return []
            tmap = await self._hydrate_tags_map(cur, ctx.tenant_id, "resource", [resource_id])
            tags = tmap.get(resource_id, [])
            return [_row_to_resource_chunk(r, tags) for r in rows]

    async def delete_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> dict[str, int] | None:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "r", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, visibility, subject_id, space_id FROM memory_resources
                WHERE tenant_id = %s AND space_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, space_id, resource_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                return None
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot delete resource in another user's personal space")
            await cur.execute(
                f"""
                SELECT 1 FROM memory_resources r
                WHERE r.tenant_id = %s AND r.space_id = %s AND r.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, resource_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for resource deletion")

            await cur.execute(
                """
                DELETE FROM resource_chunks
                WHERE tenant_id = %s AND space_id = %s AND resource_id = %s
                """,
                (ctx.tenant_id, space_id, resource_id),
            )
            chunks_count = max(0, int(cur.rowcount or 0))
            await cur.execute(
                """
                DELETE FROM memory_tags
                WHERE tenant_id = %s AND target_kind = 'resource' AND target_id = %s
                """,
                (ctx.tenant_id, resource_id),
            )
            tags_count = max(0, int(cur.rowcount or 0))
            await cur.execute(
                """
                DELETE FROM memory_resources
                WHERE tenant_id = %s AND space_id = %s AND id = %s
                """,
                (ctx.tenant_id, space_id, resource_id),
            )
            res_count = max(0, int(cur.rowcount or 0))
            return {"resources": res_count, "chunks": chunks_count, "tags": tags_count}

    async def hybrid_search_resources(
        self,
        ctx: RequestContext,
        space_id: str,
        query: str,
        query_embedding: list[float],
        *,
        uri_prefix: str | None = None,
        top_k: int = 10,
        filters: RecallFilters | None = None,
    ) -> list[ResourceChunk]:
        self._assert_embedding_dim(query_embedding)
        if top_k <= 0:
            return []
        if filters is not None and (
            (filters.visibilities is not None and not filters.visibilities)
            or (filters.tags is not None and not filters.tags)
        ):
            return []

        acl_sql, acl_params = _scoped_acl_clause(ctx, "c")
        filter_clauses, filter_params = build_resource_filter_sql(filters, pg=True)
        shared_clauses = [
            "c.tenant_id = %s",
            "c.space_id = %s",
            "r.status = 'active'",
            "r.deleted_at IS NULL",
            acl_sql,
            *filter_clauses,
        ]
        shared_params: list[Any] = [ctx.tenant_id, space_id, *acl_params, *filter_params]
        if uri_prefix and uri_prefix != "mem://":
            shared_clauses.append("LEFT(c.uri_path, LENGTH(%s)) = %s")
            shared_params.extend([uri_prefix, uri_prefix])
        shared_where = " AND ".join(shared_clauses)

        candidate_limit = max(top_k * 5, 50)
        vec_param = Vector(query_embedding)
        pg_tsquery = build_pg_tsquery(query)

        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT c.*, (c.embedding <=> %s) AS _vec_dist
                FROM resource_chunks c
                JOIN memory_resources r
                  ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                WHERE {shared_where}
                  AND c.embedding IS NOT NULL
                ORDER BY c.embedding <=> %s ASC
                LIMIT %s
                """,
                [vec_param, *shared_params, vec_param, candidate_limit],
            )
            vec_rows = await cur.fetchall()

            fts_rows: list[dict[str, Any]] = []
            if pg_tsquery:
                await cur.execute(
                    f"""
                    SELECT c.*, ts_rank_cd(c.fts_tsv, to_tsquery('simple', %s)) AS _fts_score
                    FROM resource_chunks c
                    JOIN memory_resources r
                      ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                    WHERE {shared_where}
                      AND c.fts_tsv @@ to_tsquery('simple', %s)
                    ORDER BY _fts_score DESC, c.created_at ASC, c.id ASC
                    LIMIT %s
                    """,
                    [pg_tsquery, *shared_params, pg_tsquery, candidate_limit],
                )
                fts_rows = await cur.fetchall()

            rrf_scores: dict[str, float] = {}
            rows_by_id: dict[str, dict[str, Any]] = {}
            for rank, row in enumerate(vec_rows, start=1):
                cid = str(row["id"])
                rows_by_id[cid] = row
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
            for rank, row in enumerate(fts_rows, start=1):
                cid = str(row["id"])
                rows_by_id.setdefault(cid, row)
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
            if not rrf_scores:
                return []

            ranked_ids = sorted(
                rrf_scores,
                key=lambda cid: (
                    -rrf_scores[cid],
                    _parse_dt(rows_by_id[cid]["created_at"]) or utc_now(),
                    cid,
                ),
            )[:top_k]
            ordered = [rows_by_id[cid] for cid in ranked_ids]
            res_ids = list(dict.fromkeys(str(r["resource_id"]) for r in ordered))
            tmap = await self._hydrate_tags_map(cur, ctx.tenant_id, "resource", res_ids)
            return [_row_to_resource_chunk(r, tmap.get(str(r["resource_id"]), [])) for r in ordered]

    async def upsert_tags(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        target_kind: Literal["memory", "resource"],
        target_id: str,
        subject_id: str,
        visibility: Visibility,
        uri_path: str,
        agent_id: str,
        tags: list[str],
    ) -> list[str]:
        cleaned = normalize_tags(tags, max_tags=5)
        if not cleaned:
            return []
        async with self._tenant_tx(ctx.tenant_id) as cur:
            return await self._upsert_tags_in_tx(
                cur,
                ctx.tenant_id,
                space_id,
                target_kind=target_kind,
                target_id=target_id,
                subject_id=subject_id,
                visibility=visibility,
                uri_path=uri_path,
                agent_id=agent_id,
                tags=cleaned,
            )

    async def list_space_tags(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        prefix: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TagCountItem], int]:
        if limit <= 0:
            return [], 0
        safe_offset = max(0, offset)
        acl_sql, acl_params = _scoped_acl_clause(ctx, "t")
        clauses = [
            "t.tenant_id = %s",
            "t.space_id = %s",
            acl_sql,
            """(
                (t.target_kind = 'memory' AND EXISTS (
                    SELECT 1 FROM memory_items m
                    WHERE m.tenant_id = t.tenant_id AND m.id = t.target_id
                      AND m.status = 'active' AND m.valid_to IS NULL
                ))
                OR (t.target_kind = 'resource' AND EXISTS (
                    SELECT 1 FROM memory_resources r
                    WHERE r.tenant_id = t.tenant_id AND r.id = t.target_id
                      AND r.status = 'active' AND r.deleted_at IS NULL
                ))
            )""",
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if prefix:
            norm_prefix = prefix.strip().lower()
            if norm_prefix:
                clauses.append("LEFT(t.tag, LENGTH(%s)) = %s")
                params.extend([norm_prefix, norm_prefix])
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"SELECT COUNT(DISTINCT t.tag) AS total FROM memory_tags t WHERE {where_sql}",
                params,
            )
            total_row = await cur.fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            await cur.execute(
                f"""
                SELECT
                    t.tag,
                    COUNT(*) AS cnt,
                    SUM(CASE WHEN t.target_kind = 'memory' THEN 1 ELSE 0 END) AS memory_cnt,
                    SUM(CASE WHEN t.target_kind = 'resource' THEN 1 ELSE 0 END) AS resource_cnt
                FROM memory_tags t
                WHERE {where_sql}
                GROUP BY t.tag
                ORDER BY cnt DESC, t.tag ASC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, safe_offset],
            )
            rows = await cur.fetchall()
            items = [
                TagCountItem(
                    tag=str(r["tag"]),
                    count=int(r["cnt"]),
                    memory_count=int(r["memory_cnt"] or 0),
                    resource_count=int(r["resource_cnt"] or 0),
                )
                for r in rows
            ]
            return items, total

    async def scan_grep_candidates(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        uri_prefix: str = "mem://",
        as_of: datetime | None = None,
        include_kinds: list[Literal["memory", "resource", "ref", "slot"]] | None = None,
        limit: int = 2000,
    ) -> list[GrepCandidate]:
        if limit <= 0:
            return []
        kinds = list(dict.fromkeys(include_kinds or ["memory", "resource", "ref", "slot"]))
        candidates: list[GrepCandidate] = []
        has_uri_filter = bool(uri_prefix and uri_prefix != "mem://")

        async with self._tenant_tx(ctx.tenant_id) as cur:
            if ("memory" in kinds or "ref" in kinds) and len(candidates) < limit:
                temp_sql, temp_params = _temporal_clause(as_of)
                acl_sql, acl_params = _acl_clause(ctx)
                clauses = ["m.tenant_id = %s", "m.space_id = %s", temp_sql, acl_sql]
                params: list[Any] = [ctx.tenant_id, space_id, *temp_params, *acl_params]
                if has_uri_filter:
                    clauses.append("LEFT(m.uri_path, LENGTH(%s)) = %s")
                    params.extend([uri_prefix, uri_prefix])
                if "memory" in kinds and "ref" not in kinds:
                    clauses.append(
                        "COALESCE((m.attrs_json ->> 'offloaded')::boolean, FALSE) = FALSE"
                    )
                elif "ref" in kinds and "memory" not in kinds:
                    clauses.append(
                        "COALESCE((m.attrs_json ->> 'offloaded')::boolean, FALSE) = TRUE"
                    )
                rem = limit - len(candidates)
                await cur.execute(
                    f"""
                    SELECT m.id, m.uri_path, m.text, m.attrs_json
                    FROM memory_items m
                    WHERE {' AND '.join(clauses)}
                    ORDER BY m.uri_path ASC, m.id ASC
                    LIMIT %s
                    """,
                    [*params, rem],
                )
                rows = await cur.fetchall()
                ref_ids: list[str] = []
                parsed_rows: list[tuple[dict[str, Any], bool]] = []
                for r in rows:
                    attrs = _parse_json(r.get("attrs_json"), {})
                    is_ref = bool(attrs.get("offloaded"))
                    parsed_rows.append((r, is_ref))
                    if is_ref:
                        ref_ids.append(str(r["id"]))
                ref_source_texts: dict[str, str] = {}
                if ref_ids:
                    await cur.execute(
                        """
                        SELECT p.memory_id, s.content
                        FROM memory_provenance p
                        JOIN memory_sources s
                          ON s.tenant_id = p.tenant_id AND s.id = p.source_id
                        WHERE p.tenant_id = %s AND p.memory_id = ANY(%s)
                          AND s.deleted_at IS NULL
                        ORDER BY s.created_at ASC, s.id ASC
                        """,
                        (ctx.tenant_id, ref_ids),
                    )
                    for sr in await cur.fetchall():
                        mid = str(sr["memory_id"])
                        if mid in ref_source_texts:
                            ref_source_texts[mid] += "\n" + str(sr["content"])
                        else:
                            ref_source_texts[mid] = str(sr["content"])
                for r, is_ref in parsed_rows:
                    if len(candidates) >= limit:
                        break
                    mid = str(r["id"])
                    if is_ref:
                        if "ref" in kinds:
                            candidates.append(
                                GrepCandidate(
                                    kind="ref",
                                    item_id=mid,
                                    uri_path=str(r["uri_path"]),
                                    text=ref_source_texts.get(mid, str(r["text"])),
                                    start_line_offset=1,
                                )
                            )
                    elif "memory" in kinds:
                        candidates.append(
                            GrepCandidate(
                                kind="memory",
                                item_id=mid,
                                uri_path=str(r["uri_path"]),
                                text=str(r["text"]),
                                start_line_offset=1,
                            )
                        )

            if "resource" in kinds and len(candidates) < limit:
                acl_sql, acl_params = _scoped_acl_clause(ctx, "c")
                clauses = ["c.tenant_id = %s", "c.space_id = %s", acl_sql]
                params = [ctx.tenant_id, space_id, *acl_params]
                if as_of is None:
                    clauses.append("r.status = 'active' AND r.deleted_at IS NULL")
                else:
                    as_of_utc = _ensure_utc(as_of)
                    clauses.append(
                        "r.created_at <= %s AND (r.deleted_at IS NULL OR r.deleted_at > %s)"
                    )
                    params.extend([as_of_utc, as_of_utc])
                if has_uri_filter:
                    clauses.append("LEFT(c.uri_path, LENGTH(%s)) = %s")
                    params.extend([uri_prefix, uri_prefix])
                rem = limit - len(candidates)
                await cur.execute(
                    f"""
                    SELECT c.id, c.resource_id, c.uri_path, c.text,
                           c.start_line, c.heading_breadcrumb
                    FROM resource_chunks c
                    JOIN memory_resources r
                      ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY c.uri_path ASC, c.chunk_index ASC, c.id ASC
                    LIMIT %s
                    """,
                    [*params, rem],
                )
                for r in await cur.fetchall():
                    candidates.append(
                        GrepCandidate(
                            kind="resource",
                            item_id=str(r["id"]),
                            uri_path=str(r["uri_path"]),
                            text=str(r["text"]),
                            start_line_offset=int(r["start_line"]),
                            heading_breadcrumb=str(r.get("heading_breadcrumb") or ""),
                            resource_id=str(r["resource_id"]),
                        )
                    )

            if "slot" in kinds and len(candidates) < limit:
                temp_sql, temp_params = _slot_temporal_clause(as_of)
                acl_sql, acl_params = _slot_acl_clause(ctx)
                clauses = ["s.tenant_id = %s", "s.space_id = %s", temp_sql, acl_sql]
                params = [ctx.tenant_id, space_id, *temp_params, *acl_params]
                if has_uri_filter:
                    clauses.append("LEFT(s.uri_path, LENGTH(%s)) = %s")
                    params.extend([uri_prefix, uri_prefix])
                rem = limit - len(candidates)
                await cur.execute(
                    f"""
                    SELECT s.id, s.uri_path, s.slot_key, s.value_json
                    FROM memory_slots s
                    WHERE {' AND '.join(clauses)}
                    ORDER BY s.uri_path ASC, s.slot_key ASC, s.id ASC
                    LIMIT %s
                    """,
                    [*params, rem],
                )
                for r in await cur.fetchall():
                    val = r["value_json"]
                    val_str = (
                        val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                    )
                    candidates.append(
                        GrepCandidate(
                            kind="slot",
                            item_id=str(r["id"]),
                            uri_path=str(r["uri_path"]),
                            text=f"{r['slot_key']}: {val_str}",
                            start_line_offset=1,
                        )
                    )

        return candidates

    async def get_latest_source_for_external_ref(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        external_ref: str,
    ) -> MemorySource | None:
        clean_ref = _normalize_external_ref(external_ref)
        if clean_ref is None:
            return None
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM memory_sources
                WHERE tenant_id = %s AND space_id = %s AND subject_id = %s
                  AND deleted_at IS NULL
                  AND (
                      external_ref = %s
                      OR metadata_json ->> 'prefix_external_ref' = %s
                  )
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (ctx.tenant_id, space_id, subject_id, clean_ref, clean_ref),
            )
            row = await cur.fetchone()
            return _row_to_source(row) if row is not None else None

    async def _has_uri_write_acl(
        self, cur: Any, ctx: RequestContext, space_id: str, uri_path: str
    ) -> bool:
        uri_match_sql = _pg_uri_prefix_match_sql("%s")
        await cur.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = %s AND a.space_id = %s
              AND a.principal_id = %s AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (ctx.tenant_id, space_id, ctx.user_id, uri_path, uri_path, uri_path),
        )
        return (await cur.fetchone()) is not None

    async def upsert_mental_model(
        self, ctx: RequestContext, model: MentalModelRecord
    ) -> MentalModelRecord:
        if model.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant mental model write denied")
        vis = Visibility(model.visibility)
        eff_user = ctx.user_id if vis == Visibility.PRIVATE else (model.user_id or ctx.user_id)
        eff_agent = ctx.agent_id if vis == Visibility.AGENT else (model.agent_id or ctx.agent_id)
        if vis == Visibility.PRIVATE and model.user_id and model.user_id != ctx.user_id:
            raise PermissionError("Cannot write another user's private mental model")
        if vis == Visibility.AGENT and model.agent_id and model.agent_id != ctx.agent_id:
            raise PermissionError("Cannot write another agent's mental model")
        owner_scope = compute_entity_owner_scope(
            vis, user_id=eff_user, agent_id=eff_agent, uri_path=model.uri_path
        )
        now_utc = utc_now()
        refreshed_utc = _ensure_utc(model.refreshed_at) or now_utc
        created_utc = _ensure_utc(model.created_at) or now_utc
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, model.space_id)
            if not eval_space_write_access(ctx, model.space_id, space_row):
                raise PermissionError("Write access denied for mental model")
            if vis == Visibility.RESTRICTED and "admin" not in ctx.roles:
                if not await self._has_uri_write_acl(cur, ctx, model.space_id, model.uri_path):
                    raise PermissionError("Restricted mental model write ACL denied")
            await cur.execute(
                """
                INSERT INTO mental_models (
                    id, tenant_id, space_id, slug, title, topic_query,
                    visibility, owner_scope, user_id, agent_id, uri_path,
                    summary_md, source_memory_ids_json, evidence_count,
                    version, refreshed_at, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (tenant_id, space_id, visibility, owner_scope, slug)
                DO UPDATE SET
                    title = EXCLUDED.title,
                    topic_query = EXCLUDED.topic_query,
                    uri_path = EXCLUDED.uri_path,
                    summary_md = EXCLUDED.summary_md,
                    source_memory_ids_json = EXCLUDED.source_memory_ids_json,
                    evidence_count = EXCLUDED.evidence_count,
                    version = mental_models.version + 1,
                    refreshed_at = EXCLUDED.refreshed_at,
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (
                    model.id,
                    ctx.tenant_id,
                    model.space_id,
                    model.slug,
                    model.title,
                    model.topic_query,
                    vis.value,
                    owner_scope,
                    eff_user,
                    eff_agent,
                    model.uri_path,
                    model.summary_md,
                    Jsonb(list(model.source_memory_ids)),
                    int(model.evidence_count),
                    int(model.version),
                    refreshed_utc,
                    created_utc,
                    now_utc,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return _row_to_mental_model(row)

    async def get_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> MentalModelRecord | None:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        clauses = ["m.tenant_id = %s", "m.space_id = %s", "m.slug = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, slug.strip().lower(), *acl_params]
        if visibility is not None:
            clauses.append("m.visibility = %s")
            params.append(Visibility(visibility).value)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.* FROM mental_models m
                WHERE {where_sql}
                ORDER BY CASE m.visibility
                    WHEN 'private' THEN 0 WHEN 'agent' THEN 1
                    WHEN 'restricted' THEN 2 ELSE 3 END,
                    m.updated_at DESC
                LIMIT 1
                """,
                params,
            )
            row = await cur.fetchone()
            return _row_to_mental_model(row) if row is not None else None

    async def list_mental_models(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MentalModelRecord]:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        clauses = ["m.tenant_id = %s", "m.space_id = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if visibility is not None:
            clauses.append("m.visibility = %s")
            params.append(Visibility(visibility).value)
        params.extend([max(1, int(limit)), max(0, int(offset))])
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.* FROM mental_models m
                WHERE {where_sql}
                ORDER BY m.updated_at DESC, m.slug ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return [_row_to_mental_model(r) for r in await cur.fetchall()]

    async def delete_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> bool:
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        clean_slug = slug.strip().lower()
        vis_sql = " AND m.visibility = %s" if visibility is not None else ""
        vis_params = [Visibility(visibility).value] if visibility is not None else []
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.id FROM mental_models m
                WHERE m.tenant_id = %s AND m.space_id = %s AND m.slug = %s{vis_sql}
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, clean_slug, *vis_params, *acl_params],
            )
            authorized = await cur.fetchone()
            if authorized is not None:
                await cur.execute(
                    "DELETE FROM mental_models WHERE id = %s AND tenant_id = %s",
                    (authorized["id"], ctx.tenant_id),
                )
                return max(0, int(cur.rowcount or 0)) > 0
            await cur.execute(
                f"""
                SELECT 1 FROM mental_models m
                WHERE m.tenant_id = %s AND m.space_id = %s AND m.slug = %s{vis_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, clean_slug, *vis_params],
            )
            if (await cur.fetchone()) is not None:
                raise PermissionError("Delete access denied for mental model")
            return False

    async def upsert_entity_alias(
        self, ctx: RequestContext, alias: EntityAliasRecord
    ) -> EntityAliasRecord:
        if alias.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant entity alias write denied")
        vis = Visibility(alias.visibility)
        eff_user = ctx.user_id if vis == Visibility.PRIVATE else (alias.user_id or ctx.user_id)
        eff_agent = ctx.agent_id if vis == Visibility.AGENT else (alias.agent_id or ctx.agent_id)
        if vis == Visibility.PRIVATE and alias.user_id and alias.user_id != ctx.user_id:
            raise PermissionError("Cannot write another user's private entity alias")
        if vis == Visibility.AGENT and alias.agent_id and alias.agent_id != ctx.agent_id:
            raise PermissionError("Cannot write another agent's entity alias")
        norm_uri = (
            normalize_restricted_uri_bucket(alias.uri_path)
            if vis == Visibility.RESTRICTED
            else alias.uri_path
        )
        owner_scope = compute_entity_owner_scope(
            vis, user_id=eff_user, agent_id=eff_agent, uri_path=norm_uri
        )
        canonical = normalize_entity_name(alias.canonical_alias or alias.alias_name)
        if not canonical:
            raise InvalidInputError(f"Invalid entity alias: {alias.alias_name!r}")
        created_utc = _ensure_utc(alias.created_at) or utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, alias.space_id)
            if not eval_space_write_access(ctx, alias.space_id, space_row):
                raise PermissionError("Write access denied for entity alias")
            if vis == Visibility.RESTRICTED and "admin" not in ctx.roles:
                if not await self._has_uri_write_acl(cur, ctx, alias.space_id, norm_uri):
                    raise PermissionError("Restricted entity alias write ACL denied")
            await cur.execute(
                """
                INSERT INTO entity_aliases (
                    id, tenant_id, space_id, visibility, owner_scope,
                    user_id, agent_id, uri_path, entity_id,
                    alias_name, canonical_alias, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_alias)
                DO UPDATE SET
                    entity_id = EXCLUDED.entity_id,
                    alias_name = EXCLUDED.alias_name
                RETURNING *
                """,
                (
                    alias.id,
                    ctx.tenant_id,
                    alias.space_id,
                    vis.value,
                    owner_scope,
                    eff_user,
                    eff_agent,
                    norm_uri,
                    alias.entity_id,
                    alias.alias_name.strip(),
                    canonical,
                    created_utc,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return _row_to_entity_alias(row)

    async def resolve_entity_alias(
        self,
        ctx: RequestContext,
        space_id: str,
        visibility: Visibility,
        owner_scope: str,
        canonical_alias: str,
    ) -> EntityRecord | None:
        canonical = normalize_entity_name(canonical_alias)
        if not canonical:
            return None
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        vis = Visibility(visibility)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT e.*
                FROM entity_aliases m
                JOIN entities e
                  ON e.tenant_id = m.tenant_id
                 AND e.space_id = m.space_id
                 AND e.id = m.entity_id
                WHERE m.tenant_id = %s AND m.space_id = %s
                  AND m.visibility = %s AND m.owner_scope = %s
                  AND m.canonical_alias = %s
                  AND e.visibility = m.visibility
                  AND e.owner_scope = m.owner_scope
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, vis.value, owner_scope, canonical, *acl_params],
            )
            row = await cur.fetchone()
            return _row_to_entity(row) if row is not None else None

    async def list_entity_aliases(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity_id: str | None = None,
    ) -> list[EntityAliasRecord]:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        clauses = ["m.tenant_id = %s", "m.space_id = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if entity_id is not None:
            clauses.append("m.entity_id = %s")
            params.append(entity_id)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.* FROM entity_aliases m
                WHERE {where_sql}
                ORDER BY m.canonical_alias ASC
                """,
                params,
            )
            return [_row_to_entity_alias(r) for r in await cur.fetchall()]

    async def find_observations_by_parent_memory(
        self, ctx: RequestContext, space_id: str, parent_memory_id: str
    ) -> list[MemoryItem]:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        now_utc = utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT DISTINCT m.*
                FROM memory_items m
                WHERE m.tenant_id = %s AND m.space_id = %s
                  AND m.layer = 'L2_observation'
                  AND m.status = 'active'
                  AND (m.valid_to IS NULL OR m.valid_to > %s)
                  AND {acl_sql}
                  AND (
                      EXISTS (
                          SELECT 1 FROM memory_provenance p
                          WHERE p.tenant_id = m.tenant_id
                            AND p.memory_id = m.id
                            AND p.parent_memory_id = %s
                      )
                      OR (
                          jsonb_typeof(m.attrs_json -> 'parent_memory_ids') = 'array'
                          AND EXISTS (
                              SELECT 1
                              FROM jsonb_array_elements_text(m.attrs_json -> 'parent_memory_ids')
                                   AS je(val)
                              WHERE je.val = %s
                          )
                      )
                  )
                ORDER BY m.recorded_at DESC, m.id ASC
                """,
                [
                    ctx.tenant_id,
                    space_id,
                    now_utc,
                    *acl_params,
                    parent_memory_id,
                    parent_memory_id,
                ],
            )
            rows = await cur.fetchall()
            return await self._hydrate_items(cur, ctx.tenant_id, rows)

    async def update_memory_attrs_and_text(
        self,
        ctx: RequestContext,
        memory_id: str,
        *,
        text: str | None = None,
        summary_l0: str | None = None,
        embedding: list[float] | None = None,
        attrs_patch: dict[str, Any] | None = None,
        proof_count: int | None = None,
        confidence: float | None = None,
        reason: str = "",
        actor_id: str = "system",
        remove_parent_memory_id: str | None = None,
        action: str = "updated",
    ) -> MemoryItem | None:
        if embedding is not None and len(embedding) != self.embedding_dim:
            raise EmbeddingDimensionError(
                f"Expected embedding dim {self.embedding_dim}, got {len(embedding)}"
            )
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        now_utc = utc_now()
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.id = %s AND m.tenant_id = %s AND m.status = 'active'
                  AND {acl_sql}
                LIMIT 1
                FOR UPDATE
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            )
            row = await cur.fetchone()
            if row is None:
                return None

            old_text = str(row["text"])
            old_summary = str(row["summary_l0"] or "")
            raw_attrs = row["attrs_json"]
            if isinstance(raw_attrs, str):
                old_attrs = json.loads(raw_attrs or "{}")
            elif isinstance(raw_attrs, dict):
                old_attrs = dict(raw_attrs)
            else:
                old_attrs = {}
            new_attrs = dict(old_attrs)
            if attrs_patch:
                new_attrs.update(attrs_patch)
            if remove_parent_memory_id is not None:
                raw_pids = new_attrs.get("parent_memory_ids")
                if isinstance(raw_pids, list):
                    new_attrs["parent_memory_ids"] = [
                        pid for pid in raw_pids if pid != remove_parent_memory_id
                    ]
                await cur.execute(
                    """
                    DELETE FROM memory_provenance
                    WHERE tenant_id = %s AND memory_id = %s AND parent_memory_id = %s
                    """,
                    (ctx.tenant_id, memory_id, remove_parent_memory_id),
                )

            new_text = text.strip() if text is not None else old_text
            new_summary = (
                summary_l0.strip()
                if summary_l0 is not None
                else (new_text[:80] if text is not None else old_summary)
            )
            new_hash = (
                hashlib.md5(" ".join(new_text.lower().split()).encode("utf-8")).hexdigest()
                if text is not None
                else str(row["content_hash"] or "")
            )
            new_fts = tokenize_for_fts(new_text) if text is not None else str(row["fts_tokens"])
            new_proof = int(proof_count) if proof_count is not None else int(row["proof_count"])
            new_conf = (
                max(0.0, min(1.0, float(confidence)))
                if confidence is not None
                else float(row["confidence"])
            )
            new_ver = int(row["version"]) + 1

            if embedding is not None:
                await cur.execute(
                    """
                    UPDATE memory_items
                    SET text = %s, summary_l0 = %s, content_hash = %s, fts_tokens = %s,
                        embedding = %s, attrs_json = %s, proof_count = %s,
                        confidence = %s, version = %s
                    WHERE id = %s AND tenant_id = %s
                    RETURNING *
                    """,
                    (
                        new_text,
                        new_summary,
                        new_hash,
                        new_fts,
                        Vector(embedding),
                        Jsonb(new_attrs),
                        new_proof,
                        new_conf,
                        new_ver,
                        memory_id,
                        ctx.tenant_id,
                    ),
                )
            else:
                await cur.execute(
                    """
                    UPDATE memory_items
                    SET text = %s, summary_l0 = %s, content_hash = %s, fts_tokens = %s,
                        attrs_json = %s, proof_count = %s, confidence = %s, version = %s
                    WHERE id = %s AND tenant_id = %s
                    RETURNING *
                    """,
                    (
                        new_text,
                        new_summary,
                        new_hash,
                        new_fts,
                        Jsonb(new_attrs),
                        new_proof,
                        new_conf,
                        new_ver,
                        memory_id,
                        ctx.tenant_id,
                    ),
                )
            updated_row = await cur.fetchone()
            assert updated_row is not None
            await cur.execute(
                """
                INSERT INTO memory_revisions (
                    id, tenant_id, memory_id, action, reason, actor_id,
                    before_json, after_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"rev_{uuid.uuid4().hex[:12]}",
                    ctx.tenant_id,
                    memory_id,
                    action or "updated",
                    reason,
                    actor_id or ctx.user_id,
                    Jsonb(
                        {
                            "text": old_text,
                            "summary_l0": old_summary,
                            "proof_count": int(row["proof_count"]),
                            "confidence": float(row["confidence"]),
                            "version": int(row["version"]),
                        }
                    ),
                    Jsonb(
                        {
                            "text": new_text,
                            "summary_l0": new_summary,
                            "proof_count": new_proof,
                            "confidence": new_conf,
                            "version": new_ver,
                        }
                    ),
                    now_utc,
                ),
            )
            return (await self._hydrate_items(cur, ctx.tenant_id, [updated_row]))[0]

    @staticmethod
    def _row_to_scoped_api_key(row: dict[str, Any]) -> ScopedApiKeyRecord:
        perms_raw = _parse_json(row["permissions_json"], [])
        perms = [p for p in perms_raw if p in {"read", "write", "admin"}] or ["read"]
        return ScopedApiKeyRecord(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            space_id=str(row["space_id"]),
            name=str(row["name"]),
            key_prefix=str(row["key_prefix"]),
            key_hash=str(row["key_hash"]),
            permissions=perms,
            created_by=str(row["created_by"]),
            expires_at=_parse_dt(row["expires_at"]),
            revoked_at=_parse_dt(row["revoked_at"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
        )

    async def create_scoped_api_key(
        self, ctx: RequestContext, record: ScopedApiKeyRecord
    ) -> ScopedApiKeyRecord:
        if record.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant scoped API key creation denied")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, record.space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, record.space_id, space_row):
                raise PermissionError(
                    f"Scoped API key creation denied for space {record.space_id!r}"
                )
            await cur.execute(
                """
                INSERT INTO scoped_api_keys (
                    id, tenant_id, space_id, name, key_prefix, key_hash,
                    permissions_json, created_by, expires_at, revoked_at, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    record.id,
                    ctx.tenant_id,
                    record.space_id,
                    record.name,
                    record.key_prefix,
                    record.key_hash,
                    Jsonb(list(record.permissions)),
                    record.created_by,
                    _ensure_utc(record.expires_at),
                    _ensure_utc(record.revoked_at),
                    _ensure_utc(record.created_at) or utc_now(),
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return self._row_to_scoped_api_key(row)

    async def get_scoped_api_key_by_hash(
        self, tenant_id: str, key_hash: str
    ) -> ScopedApiKeyRecord | None:
        async with self._tenant_tx(tenant_id) as cur:
            await cur.execute(
                """
                SELECT * FROM scoped_api_keys
                WHERE tenant_id = %s AND key_hash = %s
                LIMIT 1
                """,
                (tenant_id, key_hash),
            )
            row = await cur.fetchone()
            return self._row_to_scoped_api_key(row) if row is not None else None

    async def list_scoped_api_keys(
        self, ctx: RequestContext, space_id: str
    ) -> list[ScopedApiKeyRecord]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"Scoped API key list denied for space {space_id!r}")
            await cur.execute(
                """
                SELECT * FROM scoped_api_keys
                WHERE tenant_id = %s AND space_id = %s
                ORDER BY created_at DESC, id DESC
                """,
                (ctx.tenant_id, space_id),
            )
            rows = await cur.fetchall()
            return [self._row_to_scoped_api_key(r) for r in rows]

    async def revoke_scoped_api_key(
        self, ctx: RequestContext, space_id: str, key_id: str
    ) -> bool:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, space_id),
            )
            space_row = await cur.fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(
                    f"Scoped API key revocation denied for space {space_id!r}"
                )
            await cur.execute(
                """
                UPDATE scoped_api_keys
                SET revoked_at = COALESCE(revoked_at, %s)
                WHERE tenant_id = %s AND space_id = %s AND id = %s AND revoked_at IS NULL
                """,
                (utc_now(), ctx.tenant_id, space_id, key_id),
            )
            return int(cur.rowcount or 0) > 0

    async def insert_attachment(
        self, ctx: RequestContext, att: AttachmentRecord
    ) -> AttachmentRecord:
        validate_attachment_write_preconditions(ctx, att)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, att.space_id)
            if not eval_space_write_access(ctx, att.space_id, space_row):
                raise PermissionError(f"Write access denied for space '{att.space_id}'")
            if att.visibility == Visibility.RESTRICTED:
                await self._assert_restricted_slot_writable(cur, ctx, att.space_id, att.uri_path)

            try:
                await cur.execute(
                    """
                    INSERT INTO memory_attachments (
                        id, tenant_id, space_id, subject_id, agent_id, visibility, uri_path,
                        filename, media_type, modality, byte_size, sha256,
                        storage_backend, blob_uri, encrypted, kek_id, subject_key_hash,
                        ingest_mode, parse_mode, parse_status, parser_provider,
                        extracted_text, summary_l0, pii_redacted, matched_guard_rules_json,
                        parse_error, resource_id, source_id, tags_json, metadata_json,
                        status, created_at, updated_at, deleted_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s
                    )
                    RETURNING *
                    """,
                    (
                        att.id,
                        ctx.tenant_id,
                        att.space_id,
                        att.subject_id,
                        att.agent_id,
                        att.visibility.value,
                        att.uri_path,
                        att.filename,
                        att.media_type,
                        att.modality.value,
                        int(att.byte_size),
                        att.sha256,
                        att.storage_backend,
                        att.blob_uri,
                        bool(att.encrypted),
                        att.kek_id,
                        att.subject_key_hash,
                        att.ingest_mode,
                        att.parse_mode,
                        att.parse_status.value,
                        att.parser_provider,
                        att.extracted_text,
                        att.summary_l0,
                        bool(att.pii_redacted),
                        Jsonb(list(att.matched_guard_rules)),
                        att.parse_error,
                        att.resource_id,
                        att.source_id,
                        Jsonb(list(att.tags)),
                        Jsonb(att.metadata),
                        att.status,
                        _ensure_utc(att.created_at) or utc_now(),
                        _ensure_utc(att.updated_at) or utc_now(),
                        _ensure_utc(att.deleted_at),
                    ),
                )
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError("Cross-tenant attachment write denied by RLS") from exc
            except psycopg.errors.UniqueViolation as exc:
                raise ConflictError(f"Attachment {att.id!r} already exists") from exc
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_attachment(stored)

    async def get_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> AttachmentRecord | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "att")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE att.tenant_id = %s AND att.id = %s
                  AND att.status = 'active' AND att.deleted_at IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *acl_params],
            )
            row = await cur.fetchone()
            return _row_to_attachment(row) if row is not None else None

    async def get_attachment_by_sha256(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        sha256: str,
        *,
        visibility: Visibility | None = None,
        agent_id: str | None = None,
        uri_prefix: str | None = None,
        exclude_failed: bool = False,
    ) -> AttachmentRecord | None:
        if not sha256:
            return None
        acl_sql, acl_params = _scoped_acl_clause(ctx, "att")
        clauses = [
            "att.tenant_id = %s",
            "att.space_id = %s",
            "att.subject_id = %s",
            "att.sha256 = %s",
            "att.status = 'active'",
            "att.deleted_at IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, subject_id, sha256, *acl_params]
        if visibility is not None:
            clauses.append("att.visibility = %s")
            params.append(Visibility(visibility).value)
        if agent_id is not None:
            clauses.append("att.agent_id = %s")
            params.append(agent_id)
        if uri_prefix is not None and uri_prefix.strip():
            norm_p = uri_prefix.strip().rstrip("/")
            slash_p = f"{norm_p}/"
            clauses.append("(att.uri_path = %s OR substr(att.uri_path, 1, %s) = %s)")
            params.extend([norm_p, len(slash_p), slash_p])
        if exclude_failed:
            clauses.append("att.parse_status != %s")
            params.append(AttachmentParseStatus.FAILED.value)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE {where_sql}
                ORDER BY att.created_at DESC, att.id DESC
                LIMIT 1
                """,
                params,
            )
            row = await cur.fetchone()
            return _row_to_attachment(row) if row is not None else None

    async def can_write_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "att", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id FROM memory_attachments
                WHERE tenant_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                """,
                (ctx.tenant_id, attachment_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                return False
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, str(existing["space_id"])),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                return False
            await cur.execute(
                f"""
                SELECT 1 FROM memory_attachments att
                WHERE att.tenant_id = %s AND att.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *write_acl_params],
            )
            return (await cur.fetchone()) is not None

    async def list_attachments(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        modality: AttachmentModality | None = None,
        parse_status: AttachmentParseStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AttachmentRecord], int]:
        if limit <= 0:
            return [], 0
        safe_offset = max(0, offset)
        acl_sql, acl_params = _scoped_acl_clause(ctx, "att")
        clauses = [
            "att.tenant_id = %s",
            "att.space_id = %s",
            "att.status = 'active'",
            "att.deleted_at IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if modality is not None:
            clauses.append("att.modality = %s")
            params.append(AttachmentModality(modality).value)
        if parse_status is not None:
            clauses.append("att.parse_status = %s")
            params.append(AttachmentParseStatus(parse_status).value)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"SELECT COUNT(*) AS total FROM memory_attachments att WHERE {where_sql}",
                params,
            )
            total_row = await cur.fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            await cur.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE {where_sql}
                ORDER BY att.created_at DESC, att.id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, safe_offset],
            )
            rows = await cur.fetchall()
            return [_row_to_attachment(r) for r in rows], total

    async def update_attachment_parse_state(
        self,
        ctx: RequestContext,
        attachment_id: str,
        *,
        parse_status: AttachmentParseStatus,
        parser_provider: str | None = None,
        extracted_text: str | None = None,
        summary_l0: str | None = None,
        pii_redacted: bool | None = None,
        matched_guard_rules: list[str] | None = None,
        parse_error: str | None = None,
        resource_id: str | None = None,
        source_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        ingest_mode: AttachmentIngestMode | None = None,
        clear_resource_id: bool = False,
        blob_uri: str | None = None,
    ) -> AttachmentRecord | None:
        status_enum = AttachmentParseStatus(parse_status)
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "att", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id FROM memory_attachments
                WHERE tenant_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, attachment_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                return None
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, str(existing["space_id"])),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot update attachment in another user's personal space")
            await cur.execute(
                f"""
                SELECT 1 FROM memory_attachments att
                WHERE att.tenant_id = %s AND att.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for attachment update")

            set_clauses = ["parse_status = %s", "updated_at = %s"]
            set_params: list[Any] = [status_enum.value, utc_now()]
            if parser_provider is not None:
                set_clauses.append("parser_provider = %s")
                set_params.append(parser_provider)
            if extracted_text is not None:
                set_clauses.append("extracted_text = %s")
                set_params.append(extracted_text)
            if summary_l0 is not None:
                set_clauses.append("summary_l0 = %s")
                set_params.append(summary_l0)
            if pii_redacted is not None:
                set_clauses.append("pii_redacted = %s")
                set_params.append(bool(pii_redacted))
            if matched_guard_rules is not None:
                set_clauses.append("matched_guard_rules_json = %s")
                set_params.append(Jsonb(list(matched_guard_rules)))
            if parse_error is not None:
                set_clauses.append("parse_error = %s")
                set_params.append(parse_error)
            elif status_enum != AttachmentParseStatus.FAILED:
                set_clauses.append("parse_error = NULL")
            if clear_resource_id:
                set_clauses.append("resource_id = NULL")
            elif resource_id is not None:
                set_clauses.append("resource_id = %s")
                set_params.append(resource_id)
            if source_id is not None:
                set_clauses.append("source_id = %s")
                set_params.append(source_id)
            if metadata is not None:
                set_clauses.append("metadata_json = %s")
                set_params.append(Jsonb(metadata))
            if ingest_mode is not None:
                set_clauses.append("ingest_mode = %s")
                set_params.append(str(ingest_mode))
            if blob_uri is not None:
                set_clauses.append("blob_uri = %s")
                set_params.append(blob_uri)

            set_sql = ", ".join(set_clauses)
            await cur.execute(
                f"""
                UPDATE memory_attachments
                SET {set_sql}
                WHERE tenant_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                RETURNING *
                """,
                [*set_params, ctx.tenant_id, attachment_id],
            )
            updated = await cur.fetchone()
            return _row_to_attachment(updated) if updated is not None else None

    async def soft_delete_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "att", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id FROM memory_attachments
                WHERE tenant_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, attachment_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                return False
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, str(existing["space_id"])),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot delete attachment in another user's personal space")
            await cur.execute(
                f"""
                SELECT 1 FROM memory_attachments att
                WHERE att.tenant_id = %s AND att.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for attachment deletion")

            now = utc_now()
            await cur.execute(
                """
                UPDATE memory_attachments
                SET status = 'deleted', deleted_at = %s, updated_at = %s
                WHERE tenant_id = %s AND id = %s
                  AND status = 'active' AND deleted_at IS NULL
                """,
                (now, now, ctx.tenant_id, attachment_id),
            )
            return int(cur.rowcount or 0) > 0

    async def list_subject_attachments_for_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[AttachmentRecord]:
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row: dict[str, Any] | None = None
            if space_id is not None:
                await cur.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                    (ctx.tenant_id, space_id),
                )
                space_row = await cur.fetchone()
            if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                return []
            exclude_personal = space_id is None and ctx.user_id != subject_id
            attachments_filter = build_erase_space_filter(
                "memory_attachments", space_id, exclude_personal=exclude_personal, pg=True
            )
            params: list[Any] = (
                [ctx.tenant_id, subject_id, space_id]
                if space_id is not None
                else [ctx.tenant_id, subject_id]
            )
            await cur.execute(
                f"""
                SELECT * FROM memory_attachments
                WHERE tenant_id = %s AND subject_id = %s{attachments_filter}
                ORDER BY created_at ASC, id ASC
                """,
                params,
            )
            rows = await cur.fetchall()
            return [_row_to_attachment(r) for r in rows]

    async def upsert_sync_connector(
        self, ctx: RequestContext, connector: SyncConnectorRecord
    ) -> SyncConnectorRecord:
        validate_connector_write_preconditions(ctx, connector)
        kind_val = ConnectorKind(connector.kind).value
        vis_val = Visibility(connector.visibility).value
        status_val = ConnectorStatus(connector.status).value
        async with self._tenant_tx(ctx.tenant_id) as cur:
            space_row = await self._fetch_space_write_row(cur, ctx, connector.space_id)
            if not eval_space_write_access(ctx, connector.space_id, space_row):
                raise PermissionError(f"Write access denied for space '{connector.space_id}'")
            if connector.visibility == Visibility.TEAM and not eval_acl_manage_access(
                ctx, connector.space_id, space_row
            ):
                raise PermissionError(
                    "Only space owner or tenant admin may create or update "
                    "a team-visible connector"
                )
            if connector.visibility == Visibility.RESTRICTED:
                await self._assert_restricted_slot_writable(
                    cur, ctx, connector.space_id, connector.uri_path
                )

            await cur.execute(
                """
                SELECT id, subject_id, agent_id, visibility, uri_path
                FROM sync_connectors
                WHERE tenant_id = %s AND space_id = %s AND kind = %s AND name = %s
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, connector.space_id, kind_val, connector.name),
            )
            existing = await cur.fetchone()
            if existing is not None:
                ex_vis = str(existing["visibility"])
                if ex_vis == Visibility.PRIVATE.value and (
                    str(existing["subject_id"]) != ctx.user_id
                ):
                    raise PermissionError("Cannot modify another user's private connector")
                if ex_vis == Visibility.AGENT.value and str(existing["agent_id"]) != ctx.agent_id:
                    raise PermissionError("Cannot modify another agent's connector")
                if ex_vis == Visibility.TEAM.value and not eval_acl_manage_access(
                    ctx, connector.space_id, space_row
                ):
                    raise PermissionError(
                        "Only space owner or tenant admin may modify a team-visible connector"
                    )
                if ex_vis == Visibility.RESTRICTED.value and not (
                    connector.visibility == Visibility.RESTRICTED
                    and str(existing["uri_path"]) == connector.uri_path
                ):
                    await self._assert_restricted_slot_writable(
                        cur, ctx, connector.space_id, str(existing["uri_path"])
                    )
                target_id = str(existing["id"])
                await cur.execute(
                    """
                    UPDATE sync_connectors
                    SET subject_id = %s,
                        agent_id = %s,
                        visibility = %s,
                        uri_path = %s,
                        credential_ref = %s,
                        config_json = %s,
                        status = %s,
                        last_sync_at = COALESCE(%s, last_sync_at),
                        last_error = %s,
                        updated_at = %s
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (
                        connector.subject_id,
                        connector.agent_id,
                        vis_val,
                        connector.uri_path,
                        connector.credential_ref,
                        Jsonb(connector.config),
                        status_val,
                        _ensure_utc(connector.last_sync_at),
                        connector.last_error,
                        utc_now(),
                        ctx.tenant_id,
                        target_id,
                    ),
                )
            else:
                target_id = connector.id
                try:
                    await cur.execute(
                        """
                        INSERT INTO sync_connectors (
                            id, tenant_id, space_id, subject_id, agent_id, kind, name,
                            visibility, uri_path, credential_ref, config_json, status,
                            last_sync_at, last_error, created_by, created_at, updated_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s
                        )
                        """,
                        (
                            target_id,
                            ctx.tenant_id,
                            connector.space_id,
                            connector.subject_id,
                            connector.agent_id,
                            kind_val,
                            connector.name,
                            vis_val,
                            connector.uri_path,
                            connector.credential_ref,
                            Jsonb(connector.config),
                            status_val,
                            _ensure_utc(connector.last_sync_at),
                            connector.last_error,
                            connector.created_by or ctx.user_id,
                            _ensure_utc(connector.created_at) or utc_now(),
                            _ensure_utc(connector.updated_at) or utc_now(),
                        ),
                    )
                except psycopg.errors.InsufficientPrivilege as exc:
                    raise PermissionError("Cross-tenant connector write denied by RLS") from exc
                except psycopg.errors.UniqueViolation as exc:
                    raise ConflictError(f"Sync connector {connector.id!r} already exists") from exc

            await cur.execute(
                """
                SELECT sc.*, (
                    SELECT COUNT(*) FROM sync_cursors c
                    WHERE c.tenant_id = sc.tenant_id
                      AND c.connector_id = sc.id
                      AND c.status = 'active'
                ) AS cursor_count
                FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                LIMIT 1
                """,
                (ctx.tenant_id, target_id),
            )
            stored = await cur.fetchone()
            assert stored is not None
            return _row_to_sync_connector(stored)

    async def get_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> SyncConnectorRecord | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "sc")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT sc.*, (
                    SELECT COUNT(*) FROM sync_cursors c
                    WHERE c.tenant_id = sc.tenant_id
                      AND c.connector_id = sc.id
                      AND c.status = 'active'
                ) AS cursor_count
                FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *acl_params],
            )
            row = await cur.fetchone()
            return _row_to_sync_connector(row) if row is not None else None

    async def list_sync_connectors(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        kind: ConnectorKind | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SyncConnectorRecord], int]:
        if limit <= 0:
            return [], 0
        safe_offset = max(0, offset)
        acl_sql, acl_params = _scoped_acl_clause(ctx, "sc")
        clauses = ["sc.tenant_id = %s", "sc.space_id = %s", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if kind is not None:
            clauses.append("sc.kind = %s")
            params.append(ConnectorKind(kind).value)
        where_sql = " AND ".join(clauses)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"SELECT COUNT(*) AS total FROM sync_connectors sc WHERE {where_sql}",
                params,
            )
            total_row = await cur.fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            await cur.execute(
                f"""
                SELECT sc.*, (
                    SELECT COUNT(*) FROM sync_cursors c
                    WHERE c.tenant_id = sc.tenant_id
                      AND c.connector_id = sc.id
                      AND c.status = 'active'
                ) AS cursor_count
                FROM sync_connectors sc
                WHERE {where_sql}
                ORDER BY sc.created_at DESC, sc.id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, safe_offset],
            )
            rows = await cur.fetchall()
            return [_row_to_sync_connector(r) for r in rows], total

    async def delete_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "sc", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id, visibility FROM sync_connectors
                WHERE tenant_id = %s AND id = %s
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, connector_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                return False
            existing_space_id = str(existing["space_id"])
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, existing_space_id),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot delete connector in another user's personal space")
            if str(existing["visibility"]) == Visibility.TEAM.value and not (
                eval_acl_manage_access(ctx, existing_space_id, space_row)
            ):
                raise PermissionError(
                    "Only space owner or tenant admin may delete a team-visible connector"
                )
            await cur.execute(
                f"""
                SELECT 1 FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for connector deletion")
            await cur.execute(
                "DELETE FROM sync_cursors WHERE tenant_id = %s AND connector_id = %s",
                (ctx.tenant_id, connector_id),
            )
            await cur.execute(
                "DELETE FROM sync_connectors WHERE tenant_id = %s AND id = %s",
                (ctx.tenant_id, connector_id),
            )
            return int(cur.rowcount or 0) > 0

    async def upsert_sync_cursor(
        self,
        ctx: RequestContext,
        cursor: SyncCursorRecord,
        *,
        validate_refs: bool = False,
    ) -> SyncCursorRecord:
        if cursor.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant cursor write denied")
        if not cursor.external_id or not cursor.external_id.strip():
            raise InvalidInputError("Cursor external_id must not be empty")
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "sc", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id, subject_id, agent_id, visibility, uri_path
                FROM sync_connectors
                WHERE tenant_id = %s AND id = %s
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, cursor.connector_id),
            )
            parent = await cur.fetchone()
            if parent is None:
                raise InvalidInputError(f"Sync connector {cursor.connector_id!r} not found")
            parent_space_id = str(parent["space_id"])
            parent_vis = str(parent["visibility"])
            parent_subj = str(parent["subject_id"])
            parent_agent = str(parent.get("agent_id") or "default")
            parent_uri = str(parent.get("uri_path") or "mem://")
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, parent_space_id),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot update cursor in another user's personal space")
            if parent_vis == Visibility.TEAM.value and not eval_acl_manage_access(
                ctx, parent_space_id, space_row
            ):
                raise PermissionError(
                    "Only space owner or tenant admin may update a team-visible connector"
                )
            await cur.execute(
                f"""
                SELECT 1 FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, cursor.connector_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for parent sync connector")
            if parent_space_id != cursor.space_id:
                raise InvalidInputError(
                    f"Cursor space_id {cursor.space_id!r} does not match "
                    f"connector space_id {parent_space_id!r}"
                )
            if validate_refs:
                await self._validate_cursor_refs_pg(
                    cur,
                    ctx,
                    cursor=cursor,
                    parent_space_id=parent_space_id,
                    parent_vis=parent_vis,
                    parent_subj=parent_subj,
                    parent_agent=parent_agent,
                    parent_uri=parent_uri,
                )

            eff_subject = cursor.subject_id or str(parent["subject_id"])
            now_utc = utc_now()
            synced_utc = _ensure_utc(cursor.last_synced_at) or now_utc
            await cur.execute(
                """
                SELECT id FROM sync_cursors
                WHERE tenant_id = %s AND connector_id = %s AND external_id = %s
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, cursor.connector_id, cursor.external_id),
            )
            existing_cur = await cur.fetchone()
            if existing_cur is not None:
                target_id = str(existing_cur["id"])
                await cur.execute(
                    """
                    UPDATE sync_cursors
                    SET space_id = %s,
                        subject_id = %s,
                        external_etag = %s,
                        content_sha256 = %s,
                        resource_id = %s,
                        attachment_id = %s,
                        source_id = %s,
                        uri_path = %s,
                        status = 'active',
                        last_synced_at = %s,
                        tombstoned_at = NULL,
                        metadata_json = %s
                    WHERE tenant_id = %s AND id = %s
                    RETURNING *
                    """,
                    (
                        parent_space_id,
                        eff_subject,
                        cursor.external_etag,
                        cursor.content_sha256,
                        cursor.resource_id,
                        cursor.attachment_id,
                        cursor.source_id,
                        cursor.uri_path,
                        synced_utc,
                        Jsonb(cursor.metadata),
                        ctx.tenant_id,
                        target_id,
                    ),
                )
            else:
                try:
                    await cur.execute(
                        """
                        INSERT INTO sync_cursors (
                            id, tenant_id, connector_id, space_id, subject_id,
                            external_id, external_etag, content_sha256,
                            resource_id, attachment_id, source_id, uri_path,
                            status, last_synced_at, tombstoned_at, metadata_json
                        ) VALUES (
                            %s, %s, %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s, %s,
                            'active', %s, NULL, %s
                        )
                        RETURNING *
                        """,
                        (
                            cursor.id,
                            ctx.tenant_id,
                            cursor.connector_id,
                            parent_space_id,
                            eff_subject,
                            cursor.external_id,
                            cursor.external_etag,
                            cursor.content_sha256,
                            cursor.resource_id,
                            cursor.attachment_id,
                            cursor.source_id,
                            cursor.uri_path,
                            synced_utc,
                            Jsonb(cursor.metadata),
                        ),
                    )
                except psycopg.errors.InsufficientPrivilege as exc:
                    raise PermissionError("Cross-tenant cursor write denied by RLS") from exc
                except psycopg.errors.UniqueViolation as exc:
                    raise ConflictError(f"Sync cursor {cursor.id!r} already exists") from exc
            stored = await cur.fetchone()
            assert stored is not None
            await cur.execute(
                """
                UPDATE sync_connectors
                SET last_sync_at = %s, updated_at = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (now_utc, now_utc, ctx.tenant_id, cursor.connector_id),
            )
            return _row_to_sync_cursor(stored)

    @staticmethod
    def _matches_parent_bucket(
        *,
        row_space_id: str,
        row_vis: str,
        row_subj: str,
        row_agent: str,
        row_uri: str,
        parent_space_id: str,
        parent_vis: str,
        parent_subj: str,
        parent_agent: str,
        parent_uri: str,
    ) -> bool:
        if row_space_id != parent_space_id or row_vis != parent_vis:
            return False
        if parent_vis == Visibility.PRIVATE.value and row_subj != parent_subj:
            return False
        if parent_vis == Visibility.AGENT.value and row_agent != parent_agent:
            return False
        if parent_vis == Visibility.RESTRICTED.value:
            p_norm = parent_uri.rstrip("/")
            if p_norm and p_norm != "mem://":
                r_norm = row_uri.rstrip("/")
                if r_norm != p_norm and not r_norm.startswith(f"{p_norm}/"):
                    return False
        return True

    async def _validate_cursor_refs_pg(
        self,
        cur: Any,
        ctx: RequestContext,
        *,
        cursor: SyncCursorRecord,
        parent_space_id: str,
        parent_vis: str,
        parent_subj: str,
        parent_agent: str,
        parent_uri: str,
    ) -> None:
        if cursor.attachment_id:
            att_acl_sql, att_acl_params = _scoped_acl_clause(ctx, "att", write=True)
            await cur.execute(
                f"""
                SELECT att.space_id, att.subject_id, att.agent_id, att.visibility, att.uri_path
                FROM memory_attachments att
                WHERE att.tenant_id = %s AND att.id = %s
                  AND att.status = 'active' AND att.deleted_at IS NULL
                  AND {att_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, cursor.attachment_id, *att_acl_params],
            )
            att_row = await cur.fetchone()
            if att_row is None or not self._matches_parent_bucket(
                row_space_id=str(att_row["space_id"]),
                row_vis=str(att_row["visibility"]),
                row_subj=str(att_row["subject_id"]),
                row_agent=str(att_row["agent_id"]),
                row_uri=str(att_row["uri_path"]),
                parent_space_id=parent_space_id,
                parent_vis=parent_vis,
                parent_subj=parent_subj,
                parent_agent=parent_agent,
                parent_uri=parent_uri,
            ):
                raise PermissionError(
                    "Referenced attachment_id does not belong to connector space/visibility bucket"
                )

        if cursor.resource_id:
            res_acl_sql, res_acl_params = _scoped_acl_clause(ctx, "r", write=True)
            await cur.execute(
                f"""
                SELECT r.space_id, r.subject_id, r.agent_id, r.visibility, r.uri_path
                FROM memory_resources r
                WHERE r.tenant_id = %s AND r.id = %s
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {res_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, cursor.resource_id, *res_acl_params],
            )
            res_row = await cur.fetchone()
            if res_row is None or not self._matches_parent_bucket(
                row_space_id=str(res_row["space_id"]),
                row_vis=str(res_row["visibility"]),
                row_subj=str(res_row["subject_id"]),
                row_agent=str(res_row["agent_id"]),
                row_uri=str(res_row["uri_path"]),
                parent_space_id=parent_space_id,
                parent_vis=parent_vis,
                parent_subj=parent_subj,
                parent_agent=parent_agent,
                parent_uri=parent_uri,
            ):
                raise PermissionError(
                    "Referenced resource_id does not belong to connector space/visibility bucket"
                )

        if cursor.source_id and cursor.source_id != cursor.resource_id:
            await cur.execute(
                """
                SELECT space_id, subject_id, agent_id, visibility, uri_hint
                FROM memory_sources
                WHERE tenant_id = %s AND id = %s
                LIMIT 1
                """,
                (ctx.tenant_id, cursor.source_id),
            )
            src_row = await cur.fetchone()
            if src_row is not None:
                if not self._matches_parent_bucket(
                    row_space_id=str(src_row["space_id"]),
                    row_vis=str(src_row["visibility"]),
                    row_subj=str(src_row["subject_id"]),
                    row_agent=str(src_row["agent_id"]),
                    row_uri=str(src_row["uri_hint"] or parent_uri),
                    parent_space_id=parent_space_id,
                    parent_vis=parent_vis,
                    parent_subj=parent_subj,
                    parent_agent=parent_agent,
                    parent_uri=parent_uri,
                ):
                    raise PermissionError(
                        "Referenced source_id does not belong to connector space/visibility bucket"
                    )
            else:
                res_acl_sql, res_acl_params = _scoped_acl_clause(ctx, "r", write=True)
                await cur.execute(
                    f"""
                    SELECT r.space_id, r.subject_id, r.agent_id, r.visibility, r.uri_path
                    FROM memory_resources r
                    WHERE r.tenant_id = %s AND r.id = %s
                      AND r.status = 'active' AND r.deleted_at IS NULL
                      AND {res_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, cursor.source_id, *res_acl_params],
                )
                res_row = await cur.fetchone()
                if res_row is None or not self._matches_parent_bucket(
                    row_space_id=str(res_row["space_id"]),
                    row_vis=str(res_row["visibility"]),
                    row_subj=str(res_row["subject_id"]),
                    row_agent=str(res_row["agent_id"]),
                    row_uri=str(res_row["uri_path"]),
                    parent_space_id=parent_space_id,
                    parent_vis=parent_vis,
                    parent_subj=parent_subj,
                    parent_agent=parent_agent,
                    parent_uri=parent_uri,
                ):
                    raise PermissionError(
                        "Referenced source_id does not belong to connector space/visibility bucket"
                    )

    async def list_sync_cursors(
        self,
        ctx: RequestContext,
        connector_id: str,
        *,
        status: SyncCursorStatus | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> tuple[list[SyncCursorRecord], int]:
        if limit <= 0:
            return [], 0
        safe_offset = max(0, offset)
        acl_sql, acl_params = _scoped_acl_clause(ctx, "sc")
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT 1 FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *acl_params],
            )
            if await cur.fetchone() is None:
                return [], 0
            clauses = ["c.tenant_id = %s", "c.connector_id = %s"]
            params: list[Any] = [ctx.tenant_id, connector_id]
            if status is not None:
                clauses.append("c.status = %s")
                params.append(SyncCursorStatus(status).value)
            where_sql = " AND ".join(clauses)
            await cur.execute(
                f"SELECT COUNT(*) AS total FROM sync_cursors c WHERE {where_sql}",
                params,
            )
            total_row = await cur.fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            await cur.execute(
                f"""
                SELECT c.* FROM sync_cursors c
                WHERE {where_sql}
                ORDER BY c.last_synced_at DESC, c.id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, safe_offset],
            )
            rows = await cur.fetchall()
            return [_row_to_sync_cursor(r) for r in rows], total

    async def tombstone_sync_cursors(
        self, ctx: RequestContext, connector_id: str, external_ids: list[str]
    ) -> list[SyncCursorRecord]:
        clean_ids = list(dict.fromkeys(eid for eid in external_ids if eid))
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "sc", write=True)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                """
                SELECT id, space_id, visibility FROM sync_connectors
                WHERE tenant_id = %s AND id = %s
                LIMIT 1
                FOR UPDATE
                """,
                (ctx.tenant_id, connector_id),
            )
            parent = await cur.fetchone()
            if parent is None:
                return []
            parent_space_id = str(parent["space_id"])
            await cur.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = %s AND id = %s LIMIT 1",
                (ctx.tenant_id, parent_space_id),
            )
            space_row = await cur.fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                raise PermissionError("Cannot tombstone cursors in another user's personal space")
            if str(parent["visibility"]) == Visibility.TEAM.value and not (
                eval_acl_manage_access(ctx, parent_space_id, space_row)
            ):
                raise PermissionError(
                    "Only space owner or tenant admin may tombstone a team-visible connector"
                )
            await cur.execute(
                f"""
                SELECT 1 FROM sync_connectors sc
                WHERE sc.tenant_id = %s AND sc.id = %s
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *write_acl_params],
            )
            if await cur.fetchone() is None:
                raise PermissionError("Write ACL denied for parent sync connector")
            if not clean_ids:
                return []

            now_utc = utc_now()
            await cur.execute(
                """
                UPDATE sync_cursors
                SET status = 'tombstoned', tombstoned_at = %s
                WHERE tenant_id = %s AND connector_id = %s
                  AND status = 'active'
                  AND external_id = ANY(%s)
                RETURNING *
                """,
                (now_utc, ctx.tenant_id, connector_id, clean_ids),
            )
            rows = await cur.fetchall()
            if not rows:
                return []
            await cur.execute(
                """
                UPDATE sync_connectors
                SET last_sync_at = %s, updated_at = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (now_utc, now_utc, ctx.tenant_id, connector_id),
            )
            records = [_row_to_sync_cursor(r) for r in rows]
            records.sort(key=lambda r: (r.last_synced_at, r.id), reverse=True)
            return records

    async def list_active_memories_by_source(
        self, ctx: RequestContext, space_id: str, source_id: str
    ) -> list[MemoryItem]:
        if not source_id:
            return []
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        async with self._tenant_tx(ctx.tenant_id) as cur:
            await cur.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = %s AND m.space_id = %s
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                  AND EXISTS (
                      SELECT 1 FROM memory_provenance p
                      WHERE p.tenant_id = m.tenant_id
                        AND p.memory_id = m.id
                        AND p.source_id = %s
                  )
                ORDER BY m.recorded_at ASC, m.id ASC
                """,
                [ctx.tenant_id, space_id, *acl_params, source_id],
            )
            rows = await cur.fetchall()
            return await self._hydrate_items(cur, ctx.tenant_id, rows)
