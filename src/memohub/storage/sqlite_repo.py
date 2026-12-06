"""Personal-mode persistent storage: WAL SQLite + sqlite-vec + jieba FTS5 + 4-tier ACL."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import sqlite_vec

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
from memohub.storage.tokenizer import build_fts5_query, tokenize_for_fts

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations" / "sqlite"
_RRF_K = 60
_MAX_VEC_K = 4096
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _dt_us(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt.astimezone(UTC) - _EPOCH_UTC) // timedelta(microseconds=1)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    parsed = datetime.fromisoformat(val)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    sql = f"""(
        (m.visibility = 'private' AND m.user_id = ?)
        OR (m.visibility = 'agent' AND m.agent_id = ?)
        OR (
            m.visibility = 'team' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id AND sp.owner_id = ?
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            m.visibility = 'restricted' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                      AND substr(
                          m.uri_path, 1, length(a.resource_uri_prefix)
                      ) = a.resource_uri_prefix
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
        "WHEN NULLIF(TRIM(s.uri_hint), '') IS NULL THEN m.uri_path "
        "WHEN substr(lower(TRIM(s.uri_hint)), 1, 6) = 'mem://' THEN TRIM(s.uri_hint) "
        "ELSE 'mem://' || ltrim(TRIM(s.uri_hint), '/') "
        "END"
    )
    uri_match_sql = _sqlite_uri_prefix_match_sql(src_uri_expr)
    sql = f"""(
        NOT EXISTS (
            SELECT 1 FROM spaces sp
            WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
              AND sp.kind = 'personal' AND sp.owner_id != ?
        )
        AND (
            EXISTS (
                SELECT 1 FROM spaces sp
                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
            )
            OR substr(s.space_id, 1, 9) != 'personal:'
            OR s.space_id = ?
        )
        AND (
            (s.visibility = 'private' AND s.subject_id = ?)
            OR (s.visibility = 'agent' AND s.agent_id = ?)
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
                              AND sp.owner_id = ?
                        )
                        WHEN (
                            NOT EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                            )
                            AND substr(s.space_id, 1, 9) = 'personal:'
                        ) THEN (s.space_id = ?)
                        ELSE (
                            ? = 1
                            OR EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id
                                  AND sp.owner_id = ?
                            )
                            OR EXISTS (
                                SELECT 1 FROM memory_acl a
                                WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                                  AND a.principal_id = ?
                                  AND a.permission IN ('read', 'write', 'admin')
                            )
                        )
                    END
                )
            )
            OR (
                s.visibility = 'restricted' AND (
                    ? = 1
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                          AND a.principal_id = ?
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
        return "m.status = 'active' AND (m.valid_to IS NULL OR m.valid_to > ?)", [_iso(utc_now())]
    as_of_iso = _iso(as_of)
    return (
        "m.status != 'deleted' AND m.valid_from <= ? AND (m.valid_to IS NULL OR m.valid_to > ?)",
        [as_of_iso, as_of_iso],
    )


def _row_to_mental_model(row: sqlite3.Row) -> MentalModelRecord:
    raw_ids = json.loads(row["source_memory_ids_json"] or "[]")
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


def _row_to_entity_alias(row: sqlite3.Row) -> EntityAliasRecord:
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


def _sqlite_uri_prefix_match_sql(uri_expr: str) -> str:
    return (
        "length(a.resource_uri_prefix) > 0 AND ("
        f"{uri_expr} = a.resource_uri_prefix "
        "OR ("
        "substr(a.resource_uri_prefix, -1) = '/' "
        f"AND substr({uri_expr}, 1, length(a.resource_uri_prefix)) = a.resource_uri_prefix"
        ") "
        "OR ("
        "substr(a.resource_uri_prefix, -1) != '/' "
        f"AND substr({uri_expr}, 1, length(a.resource_uri_prefix) + 1) "
        "= a.resource_uri_prefix || '/'"
        ")"
        ")"
    )


def _sqlite_entity_uri_prefix_match_sql(uri_expr: str) -> str:
    return (
        "length(a.resource_uri_prefix) > 0 AND ("
        f"{uri_expr} = a.resource_uri_prefix "
        "OR ("
        f"substr({uri_expr}, -1) != '/' "
        f"AND {uri_expr} || '/' = a.resource_uri_prefix"
        ") "
        "OR ("
        "substr(a.resource_uri_prefix, -1) = '/' "
        f"AND substr({uri_expr}, 1, length(a.resource_uri_prefix)) = a.resource_uri_prefix"
        ") "
        "OR ("
        "substr(a.resource_uri_prefix, -1) != '/' "
        f"AND substr({uri_expr}, 1, length(a.resource_uri_prefix) + 1) "
        "= a.resource_uri_prefix || '/'"
        ")"
        ")"
    )


def _sqlite_param_uri_prefix_clause(
    uri_expr: str, uri_prefix: str
) -> tuple[str, list[Any]]:
    if uri_prefix.endswith("/"):
        return (
            f"substr({uri_expr}, 1, length(?)) = ?",
            [uri_prefix, uri_prefix],
        )
    with_slash = f"{uri_prefix}/"
    return (
        f"({uri_expr} = ? OR substr({uri_expr}, 1, length(?)) = ?)",
        [uri_prefix, with_slash, with_slash],
    )


def _memory_graph_acl_clause(
    ctx: RequestContext, write: bool = False
) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _sqlite_uri_prefix_match_sql("m.uri_path")
    sql = f"""(
        (m.visibility = 'private' AND m.user_id = ?)
        OR (m.visibility = 'agent' AND m.agent_id = ?)
        OR (
            m.visibility = 'team' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id AND sp.owner_id = ?
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            m.visibility = 'restricted' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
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
    uri_match_sql = _sqlite_entity_uri_prefix_match_sql("e.uri_path")
    sql = f"""(
        (e.visibility = 'private' AND e.user_id = ?)
        OR (e.visibility = 'agent' AND e.agent_id = ?)
        OR (
            e.visibility = 'team' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = e.tenant_id AND sp.id = e.space_id AND sp.owner_id = ?
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = e.tenant_id AND a.space_id = e.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            e.visibility = 'restricted' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = e.tenant_id AND a.space_id = e.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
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
    uri_match_sql = _sqlite_uri_prefix_match_sql(f"{alias}.uri_path")
    sql = f"""(
        ({alias}.visibility = 'private' AND {alias}.subject_id = ?)
        OR ({alias}.visibility = 'agent' AND {alias}.agent_id = ?)
        OR (
            {alias}.visibility = 'team' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = {alias}.tenant_id AND sp.id = {alias}.space_id
                      AND sp.owner_id = ?
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = {alias}.tenant_id AND a.space_id = {alias}.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            {alias}.visibility = 'restricted' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = {alias}.tenant_id AND a.space_id = {alias}.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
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


def _row_to_resource(row: sqlite3.Row, tags: list[str] | None = None) -> MemoryResource:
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
        matched_guard_rules=json.loads(row["matched_guard_rules_json"] or "[]"),
        metadata=json.loads(row["metadata_json"] or "{}"),
        tags=list(tags or []),
        media_type=str(row["media_type"] or "text/markdown"),
        attachment_uri=row["attachment_uri"],
        source_connector=row["source_connector"],
        external_etag=row["external_etag"],
        external_ref=row["external_ref"],
        status="deleted" if str(row["status"]) == "deleted" else "active",
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        deleted_at=_parse_dt(row["deleted_at"]),
    )


def _row_to_resource_chunk(row: sqlite3.Row, tags: list[str] | None = None) -> ResourceChunk:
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
        heading_breadcrumb=str(row["heading_breadcrumb"] or ""),
        start_line=int(row["start_line"]),
        end_line=int(row["end_line"]),
        text=str(row["text"]),
        fts_tokens=str(row["fts_tokens"] or ""),
        content_hash=str(row["content_hash"] or ""),
        tags=list(tags or []),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _slot_acl_clause(ctx: RequestContext, write: bool = False) -> tuple[str, list[Any]]:
    is_admin = 1 if "admin" in ctx.roles else 0
    perms_sql = "('write', 'admin')" if write else "('read', 'write', 'admin')"
    uri_match_sql = _sqlite_uri_prefix_match_sql("s.uri_path")
    sql = f"""(
        (s.visibility = 'private' AND s.subject_id = ?)
        OR (s.visibility = 'agent' AND s.agent_id = ?)
        OR (
            s.visibility = 'team' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM spaces sp
                    WHERE sp.tenant_id = s.tenant_id AND sp.id = s.space_id AND sp.owner_id = ?
                )
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
                )
            )
        )
        OR (
            s.visibility = 'restricted' AND (
                ? = 1
                OR EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = s.tenant_id AND a.space_id = s.space_id
                      AND a.principal_id = ? AND a.permission IN {perms_sql}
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
    as_of_iso = _iso(as_of)
    return (
        "s.status != 'deleted' AND s.valid_from <= ? AND (s.valid_to IS NULL OR s.valid_to > ?)",
        [as_of_iso, as_of_iso],
    )


def _dream_observation_bucket_scope(observation: MemoryItem) -> str:
    """Compute canonical visibility-bucket scope for an L2_observation."""
    vis = Visibility(observation.visibility)
    if vis != Visibility.RESTRICTED:
        return compute_entity_owner_scope(
            vis,
            user_id=observation.user_id,
            agent_id=observation.agent_id,
            uri_path=observation.uri_path,
        )
    bucket_dir = normalize_restricted_uri_bucket(observation.uri_path)
    if bucket_dir == "mem://observations":
        bucket_dir = "mem://"
    elif bucket_dir.endswith("/observations"):
        bucket_dir = bucket_dir[: -len("/observations")] or "mem://"
    return f"uri:{bucket_dir}"


def _dream_write_acl_clause(ctx: RequestContext) -> tuple[str, list[Any]]:
    """Build strict 4-tier SQL write ACL predicate for Dream reads/updates."""
    is_admin = 1 if "admin" in ctx.roles else 0
    personal_space_id = f"personal:{ctx.user_id}"
    uri_match_sql = _sqlite_uri_prefix_match_sql("m.uri_path")
    sql = f"""(
        NOT EXISTS (
            SELECT 1 FROM spaces sp
            WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
              AND sp.kind = 'personal' AND sp.owner_id != ?
        )
        AND (
            EXISTS (
                SELECT 1 FROM spaces sp
                WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
            )
            OR substr(m.space_id, 1, 9) != 'personal:'
            OR m.space_id = ?
        )
        AND (
            (m.visibility = 'private' AND m.user_id = ?)
            OR (m.visibility = 'agent' AND m.agent_id = ?)
            OR (
                m.visibility = 'team' AND (
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
                              AND sp.kind = 'personal'
                        ) THEN EXISTS (
                            SELECT 1 FROM spaces sp
                            WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
                              AND sp.owner_id = ?
                        )
                        WHEN (
                            NOT EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
                            )
                            AND substr(m.space_id, 1, 9) = 'personal:'
                        ) THEN (m.space_id = ?)
                        ELSE (
                            ? = 1
                            OR EXISTS (
                                SELECT 1 FROM spaces sp
                                WHERE sp.tenant_id = m.tenant_id AND sp.id = m.space_id
                                  AND sp.owner_id = ?
                            )
                            OR EXISTS (
                                SELECT 1 FROM memory_acl a
                                WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                                  AND a.principal_id = ? AND a.permission IN ('write', 'admin')
                            )
                        )
                    END
                )
            )
            OR (
                m.visibility = 'restricted' AND (
                    ? = 1
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = m.tenant_id AND a.space_id = m.space_id
                          AND a.principal_id = ? AND a.permission IN ('write', 'admin')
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


def _escape_like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _row_to_space(row: sqlite3.Row) -> SpaceRecord:
    return SpaceRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        kind=SpaceKind(row["kind"]),
        owner_id=row["owner_id"],
        default_visibility=Visibility(row["default_visibility"]),
        config=json.loads(row["config_json"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_acl(row: sqlite3.Row) -> AclEntry:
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


def _row_to_source(row: sqlite3.Row) -> MemorySource:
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
        matched_guard_rules=json.loads(row["matched_guard_rules_json"]),
        trust_level=row["trust_level"],
        visibility=Visibility(row["visibility"]),
        uri_hint=row["uri_hint"],
        occurred_at=_parse_dt(row["occurred_at"]) or utc_now(),
        operation_id=row["operation_id"],
        extract_status=ExtractStatus(row["extract_status"]),
        metadata=json.loads(row["metadata_json"]),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        deleted_at=_parse_dt(row["deleted_at"]),
    )


def _row_to_item(row: sqlite3.Row, source_ids: list[str] | None = None) -> MemoryItem:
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
        attrs=json.loads(row["attrs_json"]),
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


def _row_to_revision(row: sqlite3.Row) -> MemoryRevision:
    return MemoryRevision(
        id=row["id"],
        tenant_id=row["tenant_id"],
        memory_id=row["memory_id"],
        action=row["action"],
        reason=row["reason"],
        actor_id=row["actor_id"],
        before_json=json.loads(row["before_json"]) if row["before_json"] else None,
        after_json=json.loads(row["after_json"]) if row["after_json"] else None,
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_profile(row: sqlite3.Row) -> UserProfile:
    return UserProfile(
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        static_facts=json.loads(row["static_facts_json"]),
        dynamic_context=json.loads(row["dynamic_context_json"]),
        rendered_md=row["rendered_md"],
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_slot(row: sqlite3.Row) -> MemorySlot:
    raw_schema = row["schema_spec_json"]
    schema_spec = (
        SlotSchemaSpec.model_validate(json.loads(raw_schema)) if raw_schema else None
    )
    return MemorySlot(
        id=row["id"],
        tenant_id=row["tenant_id"],
        space_id=row["space_id"],
        subject_id=row["subject_id"],
        slot_key=row["slot_key"],
        value=json.loads(row["value_json"]),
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


def _row_to_entity(row: sqlite3.Row) -> EntityRecord:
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


def _row_to_link(row: sqlite3.Row) -> MemoryLink:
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


def _row_to_subject_key(row: sqlite3.Row) -> SubjectKeyRecord:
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


def _row_to_cold_archive_blob(row: sqlite3.Row) -> ColdArchiveBlob:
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


def _row_to_erasure_request(row: sqlite3.Row) -> ErasureRequestRecord:
    erased_counts_raw = json.loads(row["erased_counts_json"]) if row["erased_counts_json"] else {}
    post_scan_raw = json.loads(row["post_scan_json"]) if row["post_scan_json"] else {}
    destroyed_raw = (
        json.loads(row["destroyed_key_ids_json"]) if row["destroyed_key_ids_json"] else []
    )
    cert_raw = json.loads(row["certificate_json"]) if row["certificate_json"] else {}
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


def _row_to_tenant_quota(row: sqlite3.Row) -> TenantQuotaRecord:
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


def _row_to_usage_entry(row: sqlite3.Row) -> UsageLedgerEntry:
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


def _row_to_usage_breakdown(row: sqlite3.Row) -> UsageBreakdownItem:
    return UsageBreakdownItem(
        key=str(row["bucket_key"]),
        call_count=int(row["call_count"]),
        prompt_tokens=int(row["prompt_tokens"]),
        completion_tokens=int(row["completion_tokens"]),
        total_tokens=int(row["total_tokens"]),
        cost_usd=round(float(row["cost_usd"]), 8),
        estimated_calls=int(row["estimated_calls"]),
    )


def _row_to_attachment(row: sqlite3.Row) -> AttachmentRecord:
    raw_rules = json.loads(row["matched_guard_rules_json"] or "[]")
    matched_rules = [str(r) for r in raw_rules] if isinstance(raw_rules, list) else []
    raw_tags = json.loads(row["tags_json"] or "[]")
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    raw_meta = json.loads(row["metadata_json"] or "{}")
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    backend_val = str(row["storage_backend"] or "local")
    storage_backend: Literal["local", "s3"] = "s3" if backend_val == "s3" else "local"
    ingest_val = str(row["ingest_mode"] or "rag_only")
    ingest_mode: AttachmentIngestMode = (
        "memory" if ingest_val == "memory" else ("both" if ingest_val == "both" else "rag_only")
    )
    parse_mode_val = str(row["parse_mode"] or "sync")
    parse_mode: Literal["sync", "async"] = "async" if parse_mode_val == "async" else "sync"
    status_val = str(row["status"] or "active")
    status: Literal["active", "deleted"] = "deleted" if status_val == "deleted" else "active"
    return AttachmentRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row["agent_id"] or "default"),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row["uri_path"]),
        filename=str(row["filename"]),
        media_type=str(row["media_type"]),
        modality=AttachmentModality(str(row["modality"])),
        byte_size=int(row["byte_size"] or 0),
        sha256=str(row["sha256"] or ""),
        storage_backend=storage_backend,
        blob_uri=str(row["blob_uri"] or ""),
        encrypted=bool(row["encrypted"]),
        kek_id=row["kek_id"],
        subject_key_hash=row["subject_key_hash"],
        ingest_mode=ingest_mode,
        parse_mode=parse_mode,
        parse_status=AttachmentParseStatus(str(row["parse_status"])),
        parser_provider=str(row["parser_provider"] or ""),
        extracted_text=str(row["extracted_text"] or ""),
        summary_l0=str(row["summary_l0"] or ""),
        pii_redacted=bool(row["pii_redacted"]),
        matched_guard_rules=matched_rules,
        parse_error=row["parse_error"],
        resource_id=row["resource_id"],
        source_id=row["source_id"],
        tags=tags,
        metadata=metadata,
        status=status,
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        deleted_at=_parse_dt(row["deleted_at"]),
    )


def _row_to_sync_connector(row: sqlite3.Row) -> SyncConnectorRecord:
    keys = set(row.keys())
    raw_cfg = json.loads(row["config_json"] or "{}")
    config = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    cursor_count = (
        int(row["cursor_count"])
        if "cursor_count" in keys and row["cursor_count"] is not None
        else 0
    )
    return SyncConnectorRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        agent_id=str(row["agent_id"] or "default"),
        kind=ConnectorKind(str(row["kind"])),
        name=str(row["name"]),
        visibility=Visibility(str(row["visibility"])),
        uri_path=str(row["uri_path"] or "mem://connectors/"),
        credential_ref=row["credential_ref"],
        config=config,
        status=ConnectorStatus(str(row["status"] or "active")),
        last_sync_at=_parse_dt(row["last_sync_at"]),
        last_error=row["last_error"],
        cursor_count=cursor_count,
        created_by=str(row["created_by"] or ""),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_sync_cursor(row: sqlite3.Row) -> SyncCursorRecord:
    raw_meta = json.loads(row["metadata_json"] or "{}")
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    return SyncCursorRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        connector_id=str(row["connector_id"]),
        space_id=str(row["space_id"]),
        subject_id=str(row["subject_id"]),
        external_id=str(row["external_id"]),
        external_etag=str(row["external_etag"] or ""),
        content_sha256=str(row["content_sha256"] or ""),
        resource_id=row["resource_id"],
        attachment_id=row["attachment_id"],
        source_id=row["source_id"],
        uri_path=str(row["uri_path"] or ""),
        status=SyncCursorStatus(str(row["status"] or "active")),
        last_synced_at=_parse_dt(row["last_synced_at"]) or utc_now(),
        tombstoned_at=_parse_dt(row["tombstoned_at"]),
        metadata=metadata,
    )


class SqliteRepository(StorageRepository):
    """Persistent WAL SQLite + sqlite-vec + jieba FTS5 repository for Personal mode."""

    def __init__(self, db_path: str, embedding_dim: int = 1024) -> None:
        if embedding_dim <= 0:
            raise ValueError(f"embedding_dim must be positive, got {embedding_dim}")
        self._raw_db_path = db_path
        self.db_path = Path(db_path)
        self.embedding_dim = int(embedding_dim)
        self._conn: sqlite3.Connection | None = None
        self._async_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._thread_lock = threading.RLock()

    def _get_async_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if (
            self._async_lock is None
            or self._async_lock[0] is not loop
            or self._async_lock[0].is_closed()
        ):
            lock = asyncio.Lock()
            self._async_lock = (loop, lock)
            return lock
        return self._async_lock[1]

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SqliteRepository is not initialized; call init_schema() first.")
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._require_conn()
        with self._thread_lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._require_conn()
        with self._thread_lock:
            yield conn

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        """Fresh read-only snapshot transaction that always rolls back on exit."""
        conn = self._require_conn()
        with self._thread_lock:
            conn.execute("BEGIN DEFERRED")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")

    def _assert_embedding_dim(self, vec: list[float]) -> None:
        if len(vec) != self.embedding_dim:
            raise EmbeddingDimensionError(
                f"Expected embedding dimension {self.embedding_dim}, got {len(vec)}"
            )

    def _load_source_ids(
        self, conn: sqlite3.Connection, tenant_id: str, memory_ids: list[str]
    ) -> dict[str, list[str]]:
        if not memory_ids:
            return {}
        placeholders = ",".join("?" for _ in memory_ids)
        rows = conn.execute(
            f"""
            SELECT memory_id, source_id
            FROM memory_provenance
            WHERE tenant_id = ? AND memory_id IN ({placeholders})
            ORDER BY created_at ASC, rowid ASC
            """,
            [tenant_id, *memory_ids],
        ).fetchall()
        mapping: dict[str, list[str]] = {mid: [] for mid in memory_ids}
        for r in rows:
            mapping[r["memory_id"]].append(r["source_id"])
        return mapping

    def _hydrate_items(
        self, conn: sqlite3.Connection, tenant_id: str, rows: list[sqlite3.Row]
    ) -> list[MemoryItem]:
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        prov_map = self._load_source_ids(conn, tenant_id, ids)
        return [_row_to_item(r, prov_map.get(r["id"], [])) for r in rows]

    async def init_schema(self) -> None:
        async with self._get_async_lock():
            with self._thread_lock:
                if self._conn is not None:
                    return
                if self._raw_db_path != ":memory:":
                    self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    self._raw_db_path if self._raw_db_path == ":memory:" else str(self.db_path),
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")

                for migration_path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
                    conn.executescript(migration_path.read_text(encoding="utf-8"))

                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec USING vec0(
                        memory_id TEXT PRIMARY KEY,
                        tenant_id TEXT PARTITION KEY,
                        space_id TEXT PARTITION KEY,
                        embedding float[{self.embedding_dim}] distance_metric=cosine
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS resource_chunks_vec USING vec0(
                        chunk_id TEXT PRIMARY KEY,
                        tenant_id TEXT PARTITION KEY,
                        space_id TEXT PARTITION KEY,
                        embedding float[{self.embedding_dim}] distance_metric=cosine
                    )
                    """
                )
                self._conn = conn

    async def close(self) -> None:
        async with self._get_async_lock():
            with self._thread_lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None

    def _ensure_space_in_tx(
        self, conn: sqlite3.Connection, ctx: RequestContext, space: SpaceRecord
    ) -> SpaceRecord:
        conn.execute(
            """
            INSERT OR IGNORE INTO spaces (
                id, tenant_id, kind, owner_id, default_visibility, config_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                space.id,
                ctx.tenant_id,
                space.kind.value,
                space.owner_id,
                space.default_visibility.value,
                json.dumps(space.config, ensure_ascii=False),
                _iso(space.created_at),
            ),
        )
        row = conn.execute(
            "SELECT * FROM spaces WHERE tenant_id = ? AND id = ?",
            (ctx.tenant_id, space.id),
        ).fetchone()
        assert row is not None
        return _row_to_space(row)

    async def ensure_space(self, ctx: RequestContext, space: SpaceRecord) -> SpaceRecord:
        if space.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant space operation denied")
        async with self._get_async_lock():
            with self._tx() as conn:
                return self._ensure_space_in_tx(conn, ctx, space)

    async def get_space(self, ctx: RequestContext, space_id: str) -> SpaceRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, space_id),
            ).fetchone()
            return _row_to_space(row) if row is not None else None

    async def can_write_space(self, ctx: RequestContext, space_id: str) -> bool:
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT
                    sp.kind,
                    sp.owner_id,
                    EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = sp.tenant_id
                          AND a.space_id = sp.id
                          AND a.principal_id = ?
                          AND a.permission IN ('write', 'admin')
                    ) AS has_write_acl
                FROM spaces sp
                WHERE sp.tenant_id = ? AND sp.id = ?
                LIMIT 1
                """,
                (ctx.user_id, ctx.tenant_id, space_id),
            ).fetchone()
        return eval_space_write_access(ctx, space_id, row)

    async def grant_acl(self, ctx: RequestContext, entry: AclEntry) -> AclEntry:
        if entry.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant ACL grant denied")
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, entry.space_id),
                ).fetchone()
                if not eval_acl_manage_access(ctx, entry.space_id, space_row):
                    raise PermissionError(f"ACL grant denied for space {entry.space_id!r}")
                conn.execute(
                    """
                    INSERT INTO memory_acl (
                        id, tenant_id, space_id, resource_uri_prefix,
                        principal_id, role, permission, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, space_id, resource_uri_prefix, principal_id)
                    DO UPDATE SET role = excluded.role, permission = excluded.permission
                    """,
                    (
                        entry.id,
                        ctx.tenant_id,
                        entry.space_id,
                        entry.resource_uri_prefix,
                        entry.principal_id,
                        entry.role,
                        entry.permission.value,
                        _iso(entry.created_at),
                    ),
                )
                row = conn.execute(
                    """
                    SELECT * FROM memory_acl
                    WHERE tenant_id = ? AND space_id = ?
                      AND resource_uri_prefix = ? AND principal_id = ?
                    """,
                    (
                        ctx.tenant_id,
                        entry.space_id,
                        entry.resource_uri_prefix,
                        entry.principal_id,
                    ),
                ).fetchone()
                assert row is not None
                return _row_to_acl(row)

    async def list_acl(self, ctx: RequestContext, space_id: str) -> list[AclEntry]:
        with self._read_conn() as conn:
            space_row = conn.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, space_id),
            ).fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"ACL list denied for space {space_id!r}")
            rows = conn.execute(
                """
                SELECT * FROM memory_acl
                WHERE tenant_id = ? AND space_id = ?
                ORDER BY created_at ASC, id ASC
                """,
                (ctx.tenant_id, space_id),
            ).fetchall()
            return [_row_to_acl(r) for r in rows]

    def _save_source_no_ref_in_tx(
        self, conn: sqlite3.Connection, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        normalized_source = (
            source.model_copy(update={"external_ref": None})
            if source.external_ref is not None
            else source
        )
        existing = conn.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
              AND content_hash = ? AND external_ref IS NULL AND deleted_at IS NULL
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                normalized_source.space_id,
                normalized_source.subject_id,
                normalized_source.content_hash,
            ),
        ).fetchone()
        if existing is not None:
            return _row_to_source(existing), False

        conn.execute(
            """
            INSERT INTO memory_sources (
                id, tenant_id, space_id, subject_id, agent_id, kind, external_ref,
                content, content_hash, pii_redacted, matched_guard_rules_json,
                trust_level, visibility, uri_hint, occurred_at, operation_id,
                extract_status, metadata_json, created_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                int(normalized_source.pii_redacted),
                json.dumps(normalized_source.matched_guard_rules, ensure_ascii=False),
                normalized_source.trust_level,
                normalized_source.visibility.value,
                normalized_source.uri_hint,
                _iso(normalized_source.occurred_at),
                normalized_source.operation_id,
                normalized_source.extract_status.value,
                json.dumps(normalized_source.metadata, ensure_ascii=False),
                _iso(normalized_source.created_at),
                _iso(normalized_source.deleted_at),
            ),
        )
        return normalized_source.model_copy(), True

    def _save_source_by_external_ref_in_tx(
        self, conn: sqlite3.Connection, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        ext_ref = _normalize_external_ref(source.external_ref)
        if ext_ref is None:
            return self._save_source_no_ref_in_tx(conn, ctx, source)
        normalized_source = (
            source.model_copy(update={"external_ref": ext_ref})
            if ext_ref != source.external_ref
            else source
        )
        existing = conn.execute(
            """
            SELECT * FROM memory_sources
            WHERE tenant_id = ? AND space_id = ? AND kind = ?
              AND external_ref = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (ctx.tenant_id, normalized_source.space_id, normalized_source.kind, ext_ref),
        ).fetchone()
        if existing is not None:
            return _row_to_source(existing), False

        try:
            conn.execute(
                """
                INSERT INTO memory_sources (
                    id, tenant_id, space_id, subject_id, agent_id, kind, external_ref,
                    content, content_hash, pii_redacted, matched_guard_rules_json,
                    trust_level, visibility, uri_hint, occurred_at, operation_id,
                    extract_status, metadata_json, created_at, deleted_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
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
                    int(normalized_source.pii_redacted),
                    json.dumps(normalized_source.matched_guard_rules, ensure_ascii=False),
                    normalized_source.trust_level,
                    normalized_source.visibility.value,
                    normalized_source.uri_hint,
                    _iso(normalized_source.occurred_at),
                    normalized_source.operation_id,
                    normalized_source.extract_status.value,
                    json.dumps(normalized_source.metadata, ensure_ascii=False),
                    _iso(normalized_source.created_at),
                    _iso(normalized_source.deleted_at),
                ),
            )
        except sqlite3.IntegrityError:
            existing = conn.execute(
                """
                SELECT * FROM memory_sources
                WHERE tenant_id = ? AND space_id = ? AND kind = ?
                  AND external_ref = ? AND deleted_at IS NULL
                LIMIT 1
                """,
                (
                    ctx.tenant_id,
                    normalized_source.space_id,
                    normalized_source.kind,
                    ext_ref,
                ),
            ).fetchone()
            if existing is not None:
                return _row_to_source(existing), False
            raise
        return normalized_source.model_copy(), True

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
        async with self._get_async_lock():
            with self._tx() as conn:
                return self._save_source_no_ref_in_tx(conn, ctx, source)

    async def save_source_by_external_ref(
        self, ctx: RequestContext, source: MemorySource
    ) -> tuple[MemorySource, bool]:
        if source.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant source write denied")
        async with self._get_async_lock():
            with self._tx() as conn:
                return self._save_source_by_external_ref_in_tx(conn, ctx, source)

    async def claim_pending_sources(
        self, tenant_id: str, space_id: str, subject_id: str, limit: int = 20
    ) -> list[MemorySource]:
        if limit <= 0:
            return []
        async with self._get_async_lock():
            with self._tx() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_sources
                    WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
                      AND extract_status = 'pending' AND deleted_at IS NULL
                    ORDER BY created_at ASC, occurred_at ASC, rowid ASC
                    LIMIT ?
                    """,
                    (tenant_id, space_id, subject_id, limit),
                ).fetchall()
                if not rows:
                    return []
                ids = [r["id"] for r in rows]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"""
                    UPDATE memory_sources
                    SET extract_status = 'processing'
                    WHERE id IN ({placeholders})
                    """,
                    ids,
                )
                claimed: list[MemorySource] = []
                for row in rows:
                    src = _row_to_source(row)
                    src.extract_status = ExtractStatus.PROCESSING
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
        async with self._get_async_lock():
            with self._tx() as conn:
                placeholders = ",".join("?" for _ in source_ids)
                if tenant_id is not None:
                    conn.execute(
                        f"""
                        UPDATE memory_sources
                        SET extract_status = ?
                        WHERE tenant_id = ? AND id IN ({placeholders})
                        """,
                        [status.value, tenant_id, *source_ids],
                    )
                else:
                    conn.execute(
                        f"""
                        UPDATE memory_sources
                        SET extract_status = ?
                        WHERE id IN ({placeholders})
                        """,
                        [status.value, *source_ids],
                    )

    async def list_active_memories_for_subject(
        self, ctx: RequestContext, space_id: str, subject_id: str, limit: int = 50
    ) -> list[MemoryItem]:
        if limit <= 0:
            return []
        acl_sql, acl_params = _acl_clause(ctx)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ? AND m.user_id = ?
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                ORDER BY m.recorded_at ASC, m.valid_from ASC, m.id ASC
                LIMIT ?
                """,
                [ctx.tenant_id, space_id, subject_id, *acl_params, limit],
            ).fetchall()
            return self._hydrate_items(conn, ctx.tenant_id, rows)

    async def find_active_by_hash(
        self, ctx: RequestContext, space_id: str, subject_id: str, content_hash: str
    ) -> MemoryItem | None:
        if not content_hash:
            return None
        acl_sql, acl_params = _acl_clause(ctx)
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ? AND m.user_id = ?
                  AND m.layer = 'L1_fact'
                  AND m.content_hash = ?
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, subject_id, content_hash, *acl_params],
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_items(conn, ctx.tenant_id, [row])[0]

    async def reinforce_memory(
        self, ctx: RequestContext, memory_id: str, source_ids: list[str]
    ) -> MemoryItem | None:
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        now_iso = _iso(utc_now())
        async with self._get_async_lock():
            with self._tx() as conn:
                row = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.id = ? AND m.tenant_id = ?
                      AND m.status = 'active' AND m.valid_to IS NULL
                      AND {acl_sql}
                    LIMIT 1
                    """,
                    [memory_id, ctx.tenant_id, *acl_params],
                ).fetchone()
                if row is None:
                    return None

                new_proof = int(row["proof_count"]) + 1
                new_ver = int(row["version"]) + 1
                conn.execute(
                    """
                    UPDATE memory_items
                    SET proof_count = ?, version = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (new_proof, new_ver, memory_id, ctx.tenant_id),
                )
                for sid in source_ids:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO memory_provenance (
                            tenant_id, memory_id, source_id, parent_memory_id, created_at
                        ) VALUES (?, ?, ?, NULL, ?)
                        """,
                        (ctx.tenant_id, memory_id, sid, now_iso),
                    )
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        now_iso,
                    ),
                )
                updated = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ? AND tenant_id = ?",
                    (memory_id, ctx.tenant_id),
                ).fetchone()
                assert updated is not None
                return self._hydrate_items(conn, ctx.tenant_id, [updated])[0]

    async def upsert_memory(
        self, ctx: RequestContext, item: MemoryItem, embedding: list[float]
    ) -> MemoryItem:
        if item.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant memory write denied")
        self._assert_embedding_dim(embedding)
        fts_tokens = item.fts_tokens or tokenize_for_fts(item.text)
        now_iso = _iso(utc_now())
        serialized_vec = sqlite_vec.serialize_float32(embedding)

        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ?",
                    (item.id,),
                ).fetchone()
                if existing is not None:
                    if existing["tenant_id"] != ctx.tenant_id:
                        raise PermissionError("Cross-tenant memory overwrite denied")
                    write_acl_sql, write_acl_params = _acl_clause(ctx, write=True)
                    authorized = conn.execute(
                        f"""
                        SELECT 1 FROM memory_items m
                        WHERE m.id = ? AND m.tenant_id = ? AND {write_acl_sql}
                        LIMIT 1
                        """,
                        [item.id, ctx.tenant_id, *write_acl_params],
                    ).fetchone()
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

                conn.execute(
                    """
                    INSERT INTO memory_items (
                        id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                        layer, fact_type, text, summary_l0, content_hash, fts_tokens, attrs_json,
                        valid_from, valid_to, recorded_at, expired_at, mentioned_at,
                        confidence, proof_count, status, extractor_model, prompt_version, version
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(id) DO UPDATE SET
                        space_id = excluded.space_id,
                        user_id = excluded.user_id,
                        agent_id = excluded.agent_id,
                        visibility = excluded.visibility,
                        uri_path = excluded.uri_path,
                        layer = excluded.layer,
                        fact_type = excluded.fact_type,
                        text = excluded.text,
                        summary_l0 = excluded.summary_l0,
                        content_hash = excluded.content_hash,
                        fts_tokens = excluded.fts_tokens,
                        attrs_json = excluded.attrs_json,
                        valid_from = excluded.valid_from,
                        valid_to = excluded.valid_to,
                        recorded_at = excluded.recorded_at,
                        expired_at = excluded.expired_at,
                        mentioned_at = excluded.mentioned_at,
                        confidence = excluded.confidence,
                        proof_count = excluded.proof_count,
                        status = excluded.status,
                        extractor_model = excluded.extractor_model,
                        prompt_version = excluded.prompt_version,
                        version = excluded.version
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
                        json.dumps(item.attrs, ensure_ascii=False),
                        _iso(item.valid_from),
                        _iso(item.valid_to),
                        _iso(item.recorded_at),
                        _iso(item.expired_at),
                        _iso(item.mentioned_at),
                        float(item.confidence),
                        int(item.proof_count),
                        item.status.value,
                        item.extractor_model,
                        item.prompt_version,
                        int(next_version),
                    ),
                )

                # vec0 rejects INSERT OR REPLACE on primary key, so delete before inserting
                conn.execute("DELETE FROM memory_vec WHERE memory_id = ?", (item.id,))
                conn.execute(
                    """
                    INSERT INTO memory_vec (memory_id, tenant_id, space_id, embedding)
                    VALUES (?, ?, ?, ?)
                    """,
                    (item.id, ctx.tenant_id, item.space_id, serialized_vec),
                )

                conn.execute("DELETE FROM memory_fts WHERE memory_id = ?", (item.id,))
                conn.execute(
                    """
                    INSERT INTO memory_fts (memory_id, tenant_id, space_id, fts_tokens)
                    VALUES (?, ?, ?, ?)
                    """,
                    (item.id, ctx.tenant_id, item.space_id, fts_tokens),
                )

                for sid in item.source_ids:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO memory_provenance (
                            tenant_id, memory_id, source_id, parent_memory_id, created_at
                        ) VALUES (?, ?, ?, NULL, ?)
                        """,
                        (ctx.tenant_id, item.id, sid, now_iso),
                    )

                after_json = json.dumps(
                    {
                        "text": item.text,
                        "status": item.status.value,
                        "version": int(next_version),
                    },
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        now_iso,
                    ),
                )

                stored = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ? AND tenant_id = ?",
                    (item.id, ctx.tenant_id),
                ).fetchone()
                assert stored is not None
                return self._hydrate_items(conn, ctx.tenant_id, [stored])[0]

    async def invalidate_memory(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        acl_sql, acl_params = _acl_clause(ctx, write=True)
        valid_to_iso = _iso(valid_to)
        expired_iso = _iso(utc_now())
        async with self._get_async_lock():
            with self._tx() as conn:
                row = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.id = ? AND m.tenant_id = ? AND m.status = 'active'
                      AND {acl_sql}
                    LIMIT 1
                    """,
                    [memory_id, ctx.tenant_id, *acl_params],
                ).fetchone()
                if row is None:
                    return False

                new_ver = int(row["version"]) + 1
                conn.execute(
                    """
                    UPDATE memory_items
                    SET valid_to = ?, expired_at = ?, status = 'invalidated', version = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (valid_to_iso, expired_iso, new_ver, memory_id, ctx.tenant_id),
                )
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                "valid_to": row["valid_to"],
                                "version": int(row["version"]),
                            }
                        ),
                        json.dumps(
                            {
                                "status": MemoryStatus.INVALIDATED.value,
                                "valid_to": valid_to_iso,
                                "expired_at": expired_iso,
                                "version": new_ver,
                            }
                        ),
                        expired_iso,
                    ),
                )
                return True

    async def get_memory(self, ctx: RequestContext, memory_id: str) -> MemoryItem | None:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.id = ?
                  AND m.tenant_id = ?
                  AND m.status != 'deleted'
                  AND ({acl_sql})
                LIMIT 1
                """,
                (memory_id, ctx.tenant_id, *acl_params),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_items(conn, ctx.tenant_id, [row])[0]

    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        acl_sql, acl_params = _acl_clause(ctx)
        src_acl_sql, src_acl_params = _source_acl_clause(ctx)
        with self._read_conn() as conn:
            authorized = conn.execute(
                f"""
                SELECT 1
                FROM memory_items m
                WHERE m.id = ? AND m.tenant_id = ? AND m.status != 'deleted'
                  AND {acl_sql}
                LIMIT 1
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            ).fetchone()
            if authorized is None:
                return []

            rows = conn.execute(
                f"""
                SELECT s.*
                FROM memory_sources s
                JOIN memory_provenance p
                  ON p.source_id = s.id AND p.tenant_id = s.tenant_id
                JOIN memory_items m
                  ON m.id = p.memory_id AND m.tenant_id = p.tenant_id
                WHERE p.tenant_id = ? AND p.memory_id = ?
                  AND m.status != 'deleted'
                  AND s.deleted_at IS NULL
                  AND {src_acl_sql}
                ORDER BY s.occurred_at ASC, s.created_at ASC, s.rowid ASC
                """,
                [ctx.tenant_id, memory_id, *src_acl_params],
            ).fetchall()
            return [_row_to_source(r) for r in rows]

    async def get_revisions(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemoryRevision]:
        acl_sql, acl_params = _acl_clause(ctx)
        with self._read_conn() as conn:
            authorized = conn.execute(
                f"""
                SELECT 1
                FROM memory_items m
                WHERE m.id = ? AND m.tenant_id = ? AND m.status != 'deleted'
                  AND {acl_sql}
                LIMIT 1
                """,
                [memory_id, ctx.tenant_id, *acl_params],
            ).fetchone()
            if authorized is None:
                return []

            rows = conn.execute(
                """
                SELECT * FROM memory_revisions
                WHERE tenant_id = ? AND memory_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (ctx.tenant_id, memory_id),
            ).fetchall()
            return [_row_to_revision(r) for r in rows]

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        is_admin = 1 if "admin" in ctx.roles else 0
        personal_space = f"personal:{ctx.user_id}"
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT up.*
                FROM user_profiles up
                LEFT JOIN spaces sp
                  ON sp.tenant_id = up.tenant_id AND sp.id = up.space_id
                WHERE up.tenant_id = ? AND up.space_id = ? AND up.subject_id = ?
                  AND (
                      CASE
                          WHEN (
                              sp.kind = 'personal'
                              OR (
                                  sp.id IS NULL
                                  AND (
                                      up.space_id = 'personal'
                                      OR substr(up.space_id, 1, 9) = 'personal:'
                                  )
                              )
                          )
                          THEN (
                              ? = up.subject_id
                              AND (
                                  (sp.id IS NOT NULL AND sp.owner_id = ?)
                                  OR (
                                      sp.id IS NULL
                                      AND (up.space_id = 'personal' OR up.space_id = ?)
                                  )
                              )
                          )
                          ELSE (
                              ? = up.subject_id
                              OR ? = 1
                              OR sp.owner_id = ?
                              OR EXISTS (
                                  SELECT 1 FROM memory_acl a
                                  WHERE a.tenant_id = up.tenant_id
                                    AND a.space_id = up.space_id
                                    AND a.principal_id = ?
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
            ).fetchone()
            return _row_to_profile(row) if row is not None else None

    async def save_profile(self, ctx: RequestContext, profile: UserProfile) -> UserProfile:
        if profile.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant profile write denied")
        updated_iso = _iso(profile.updated_at)
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = conn.execute(
                    """
                    SELECT
                        sp.kind,
                        sp.owner_id,
                        EXISTS (
                            SELECT 1 FROM memory_acl a
                            WHERE a.tenant_id = sp.tenant_id
                              AND a.space_id = sp.id
                              AND a.principal_id = ?
                              AND a.permission IN ('write', 'admin')
                        ) AS has_write_acl
                    FROM spaces sp
                    WHERE sp.tenant_id = ? AND sp.id = ?
                    LIMIT 1
                    """,
                    (ctx.user_id, ctx.tenant_id, profile.space_id),
                ).fetchone()
                if not eval_profile_write_access(ctx, profile, space_row):
                    raise PermissionError("Profile write ACL denied")

                conn.execute(
                    """
                    INSERT INTO user_profiles (
                        id, tenant_id, space_id, subject_id,
                        static_facts_json, dynamic_context_json, rendered_md, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, space_id, subject_id)
                    DO UPDATE SET
                        static_facts_json = excluded.static_facts_json,
                        dynamic_context_json = excluded.dynamic_context_json,
                        rendered_md = excluded.rendered_md,
                        updated_at = excluded.updated_at
                    """,
                    (
                        f"prof_{uuid.uuid4().hex[:12]}",
                        ctx.tenant_id,
                        profile.space_id,
                        profile.subject_id,
                        json.dumps(profile.static_facts, ensure_ascii=False),
                        json.dumps(profile.dynamic_context, ensure_ascii=False),
                        profile.rendered_md,
                        updated_iso,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT * FROM user_profiles
                    WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, profile.space_id, profile.subject_id),
                ).fetchone()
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
        filter_clauses, filter_params = build_recall_filter_sql(filters, pg=False)

        shared_clauses = [
            "m.tenant_id = ?",
            "m.space_id = ?",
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
            shared_clauses.append("substr(m.uri_path, 1, length(?)) = ?")
            shared_params.extend([uri_prefix, uri_prefix])
        shared_where = " AND ".join(shared_clauses)

        vec_k = min(max(top_k * 3, 30), _MAX_VEC_K)
        candidate_limit = max(top_k * 5, 50)
        q_blob = sqlite_vec.serialize_float32(query_embedding)
        fts_query = build_fts5_query(query)

        with self._read_conn() as conn:
            vec_rows = conn.execute(
                f"""
                WITH vec_hits AS (
                    SELECT v.memory_id, v.distance AS _vec_dist
                    FROM memory_vec v
                    WHERE v.embedding MATCH ?
                      AND k = ?
                      AND v.tenant_id = ?
                      AND v.space_id = ?
                      AND v.memory_id IN (
                          SELECT m.id
                          FROM memory_items m
                          WHERE {shared_where}
                      )
                )
                SELECT m.*, vh._vec_dist
                FROM vec_hits vh
                JOIN memory_items m ON m.id = vh.memory_id
                ORDER BY vh._vec_dist ASC
                """,
                [q_blob, vec_k, ctx.tenant_id, space_id, *shared_params],
            ).fetchall()

            fts_rows: list[sqlite3.Row] = []
            if fts_query:
                fts_rows = conn.execute(
                    f"""
                    SELECT m.*, bm25(memory_fts) AS _fts_score
                    FROM memory_fts
                    JOIN memory_items m ON m.id = memory_fts.memory_id
                    WHERE memory_fts MATCH ?
                      AND memory_fts.tenant_id = ?
                      AND memory_fts.space_id = ?
                      AND {shared_where}
                    ORDER BY _fts_score ASC
                    LIMIT ?
                    """,
                    [fts_query, ctx.tenant_id, space_id, *shared_params, candidate_limit],
                ).fetchall()

            rrf_scores: dict[str, float] = {}
            rows_by_id: dict[str, sqlite3.Row] = {}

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
                key=lambda mid: (-rrf_scores[mid], rows_by_id[mid]["recorded_at"], mid),
            )[:top_k]
            ordered_rows = [rows_by_id[mid] for mid in ranked_ids]
            return self._hydrate_items(conn, ctx.tenant_id, ordered_rows)

    async def list_by_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri_prefix: str,
        as_of: datetime | None = None,
    ) -> list[MemoryItem]:
        temp_sql, temp_params = _temporal_clause(as_of)
        acl_sql, acl_params = _acl_clause(ctx)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ?
                  AND substr(m.uri_path, 1, length(?)) = ?
                  AND {temp_sql}
                  AND {acl_sql}
                ORDER BY m.uri_path ASC, m.valid_from DESC, m.id ASC
                """,
                [ctx.tenant_id, space_id, uri_prefix, uri_prefix, *temp_params, *acl_params],
            ).fetchall()
            return self._hydrate_items(conn, ctx.tenant_id, rows)

    def _collect_subject_erasure_memory_ids(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
        *,
        exclude_personal: bool,
    ) -> tuple[list[str], set[str]]:
        """Collect owned subject memories + transitive derived L2_observation closure."""
        items_filter = build_erase_space_filter(
            "memory_items", space_id, exclude_personal=exclude_personal, pg=False
        )
        subject_params: list[Any] = (
            [tenant_id, subject_id, space_id] if space_id is not None else [tenant_id, subject_id]
        )
        space_scope_params: list[Any] = (
            [tenant_id, space_id] if space_id is not None else [tenant_id]
        )
        own_mem_rows = conn.execute(
            f"""
            SELECT id FROM memory_items
            WHERE tenant_id = ? AND user_id = ?{items_filter}
            """,
            subject_params,
        ).fetchall()
        erased_memory_ids: list[str] = [str(r["id"]) for r in own_mem_rows]
        own_memory_set: set[str] = set(erased_memory_ids)
        erased_memory_set: set[str] = set(erased_memory_ids)

        # GDPR closure: wipe derived L2_observation rows referencing any erased subject
        # source or erased memory via provenance/attrs_json (even when own_mem_rows empty).
        derived_space_filter = build_erase_space_filter(
            "m", space_id, exclude_personal=exclude_personal, pg=False
        )
        source_erasure_filter = build_erase_space_filter(
            "s", space_id, exclude_personal=exclude_personal, pg=False
        )
        source_derived_rows = conn.execute(
            f"""
            SELECT m.id
            FROM memory_items m
            WHERE m.tenant_id = ?
              AND m.layer = 'L2_observation'{derived_space_filter}
              AND (
                  EXISTS (
                      SELECT 1
                      FROM memory_provenance p
                      JOIN memory_sources s
                        ON s.tenant_id = p.tenant_id AND s.id = p.source_id
                      WHERE p.tenant_id = m.tenant_id
                        AND p.memory_id = m.id
                        AND s.subject_id = ?{source_erasure_filter}
                  )
                  OR (
                      json_valid(m.attrs_json)
                      AND json_type(m.attrs_json, '$.derived_from_subjects') = 'array'
                      AND EXISTS (
                          SELECT 1
                          FROM json_each(m.attrs_json, '$.derived_from_subjects') je
                          WHERE je.value = ?
                      )
                  )
              )
            """,
            [
                *space_scope_params,
                subject_id,
                *([space_id] if space_id is not None else []),
                subject_id,
            ],
        ).fetchall()
        for dr in source_derived_rows:
            did = str(dr["id"])
            if did not in erased_memory_set:
                erased_memory_set.add(did)
                erased_memory_ids.append(did)

        if erased_memory_ids:
            frontier = list(erased_memory_ids)
            while frontier:
                ph = ",".join("?" for _ in frontier)
                derived_rows = conn.execute(
                    f"""
                    SELECT m.id
                    FROM memory_items m
                    WHERE m.tenant_id = ?
                      AND m.layer = 'L2_observation'{derived_space_filter}
                      AND (
                          EXISTS (
                              SELECT 1 FROM memory_provenance p
                              WHERE p.tenant_id = m.tenant_id
                                AND p.memory_id = m.id
                                AND p.parent_memory_id IN ({ph})
                          )
                          OR (
                              json_valid(m.attrs_json)
                              AND json_type(m.attrs_json, '$.parent_memory_ids') = 'array'
                              AND EXISTS (
                                  SELECT 1
                                  FROM json_each(m.attrs_json, '$.parent_memory_ids') je
                                  WHERE je.value IN ({ph})
                              )
                          )
                      )
                    """,
                    [*space_scope_params, *frontier, *frontier],
                ).fetchall()
                next_frontier: list[str] = []
                for dr in derived_rows:
                    did = str(dr["id"])
                    if did not in erased_memory_set:
                        erased_memory_set.add(did)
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

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = (
                    conn.execute(
                        "SELECT kind, owner_id FROM spaces "
                        "WHERE tenant_id = ? AND id = ? LIMIT 1",
                        (ctx.tenant_id, space_id),
                    ).fetchone()
                    if space_id is not None
                    else None
                )
                if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                    raise PermissionError(
                        "Only the subject owner or an authorized tenant admin "
                        "may erase subject data"
                    )
                exclude_personal = space_id is None and ctx.user_id != subject_id
                sources_filter = build_erase_space_filter(
                    "memory_sources", space_id, exclude_personal=exclude_personal, pg=False
                )
                profiles_filter = build_erase_space_filter(
                    "user_profiles", space_id, exclude_personal=exclude_personal, pg=False
                )
                slots_filter = build_erase_space_filter(
                    "memory_slots", space_id, exclude_personal=exclude_personal, pg=False
                )
                reviews_filter = build_erase_space_filter(
                    "review_queue", space_id, exclude_personal=exclude_personal, pg=False
                )
                links_filter = build_erase_space_filter(
                    "memory_links", space_id, exclude_personal=exclude_personal, pg=False
                )
                entities_filter = build_erase_space_filter(
                    "entities", space_id, exclude_personal=exclude_personal, pg=False
                )
                blobs_filter = build_erase_space_filter(
                    "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=False
                )
                resources_filter = build_erase_space_filter(
                    "memory_resources", space_id, exclude_personal=exclude_personal, pg=False
                )
                chunks_filter = build_erase_space_filter(
                    "resource_chunks", space_id, exclude_personal=exclude_personal, pg=False
                )
                tags_filter = build_erase_space_filter(
                    "memory_tags", space_id, exclude_personal=exclude_personal, pg=False
                )
                space_scope_params: list[Any] = (
                    [ctx.tenant_id, space_id] if space_id is not None else [ctx.tenant_id]
                )

                erased_memory_ids, _ = self._collect_subject_erasure_memory_ids(
                    conn,
                    ctx.tenant_id,
                    space_id,
                    subject_id,
                    exclude_personal=exclude_personal,
                )

                if erased_memory_ids:
                    mem_ph = ",".join("?" for _ in erased_memory_ids)
                    prov_cur = conn.execute(
                        f"""
                        DELETE FROM memory_provenance
                        WHERE tenant_id = ?
                          AND (
                              memory_id IN ({mem_ph})
                              OR parent_memory_id IN ({mem_ph})
                              OR source_id IN (
                                  SELECT id FROM memory_sources
                                  WHERE tenant_id = ? AND subject_id = ?{sources_filter}
                              )
                          )
                        """,
                        [
                            ctx.tenant_id,
                            *erased_memory_ids,
                            *erased_memory_ids,
                            *subject_params,
                        ],
                    )
                    rev_cur = conn.execute(
                        f"""
                        DELETE FROM memory_revisions
                        WHERE tenant_id = ?
                          AND (
                              memory_id IN ({mem_ph})
                              OR memory_id IN (
                                  SELECT id FROM memory_slots
                                  WHERE tenant_id = ? AND subject_id = ?{slots_filter}
                              )
                          )
                        """,
                        [ctx.tenant_id, *erased_memory_ids, *subject_params],
                    )
                    conn.execute(
                        f"""
                        DELETE FROM memory_vec
                        WHERE memory_id IN ({mem_ph})
                        """,
                        erased_memory_ids,
                    )
                    conn.execute(
                        f"""
                        DELETE FROM memory_fts
                        WHERE tenant_id = ?
                          AND memory_id IN ({mem_ph})
                        """,
                        [ctx.tenant_id, *erased_memory_ids],
                    )
                    links_cur = conn.execute(
                        f"""
                        DELETE FROM memory_links
                        WHERE tenant_id = ?{links_filter}
                          AND (
                              from_memory_id IN ({mem_ph})
                              OR to_memory_id IN ({mem_ph})
                              OR entity_id IN (
                                  SELECT id FROM entities
                                  WHERE tenant_id = ? AND visibility = 'private'
                                    AND user_id = ?{entities_filter}
                              )
                          )
                        """,
                        [
                            *space_scope_params,
                            *erased_memory_ids,
                            *erased_memory_ids,
                            *subject_params,
                        ],
                    )
                    items_cur = conn.execute(
                        f"""
                        DELETE FROM memory_items
                        WHERE tenant_id = ? AND id IN ({mem_ph})
                        """,
                        [ctx.tenant_id, *erased_memory_ids],
                    )
                    items_deleted = items_cur.rowcount
                else:
                    prov_cur = conn.execute(
                        f"""
                        DELETE FROM memory_provenance
                        WHERE tenant_id = ?
                          AND source_id IN (
                              SELECT id FROM memory_sources
                              WHERE tenant_id = ? AND subject_id = ?{sources_filter}
                          )
                        """,
                        [ctx.tenant_id, *subject_params],
                    )
                    rev_cur = conn.execute(
                        f"""
                        DELETE FROM memory_revisions
                        WHERE tenant_id = ?
                          AND memory_id IN (
                              SELECT id FROM memory_slots
                              WHERE tenant_id = ? AND subject_id = ?{slots_filter}
                          )
                        """,
                        [ctx.tenant_id, *subject_params],
                    )
                    links_cur = conn.execute(
                        f"""
                        DELETE FROM memory_links
                        WHERE tenant_id = ?{links_filter}
                          AND entity_id IN (
                              SELECT id FROM entities
                              WHERE tenant_id = ? AND visibility = 'private'
                                AND user_id = ?{entities_filter}
                          )
                        """,
                        [*space_scope_params, *subject_params],
                    )
                    items_deleted = 0
                entities_cur = conn.execute(
                    f"""
                    DELETE FROM entities
                    WHERE tenant_id = ?{entities_filter}
                      AND (
                          (visibility = 'private' AND user_id = ?)
                          OR (
                              user_id = ?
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
                                    AND json_valid(m.attrs_json)
                                    AND json_type(m.attrs_json, '$.entity_ids') = 'array'
                                    AND EXISTS (
                                        SELECT 1
                                        FROM json_each(m.attrs_json, '$.entity_ids') je
                                        WHERE je.value = entities.id
                                    )
                              )
                          )
                      )
                    """,
                    [*space_scope_params, subject_id, subject_id],
                )
                archive_blobs_cur = conn.execute(
                    f"""
                    DELETE FROM cold_archive_blobs
                    WHERE tenant_id = ? AND subject_id = ?{blobs_filter}
                    """,
                    subject_params,
                )
                sources_cur = conn.execute(
                    f"""
                    DELETE FROM memory_sources
                    WHERE tenant_id = ? AND subject_id = ?{sources_filter}
                    """,
                    subject_params,
                )
                profiles_cur = conn.execute(
                    f"""
                    DELETE FROM user_profiles
                    WHERE tenant_id = ? AND subject_id = ?{profiles_filter}
                    """,
                    subject_params,
                )
                slots_cur = conn.execute(
                    f"""
                    DELETE FROM memory_slots
                    WHERE tenant_id = ? AND subject_id = ?{slots_filter}
                    """,
                    subject_params,
                )
                reviews_cur = conn.execute(
                    f"""
                    DELETE FROM review_queue
                    WHERE tenant_id = ? AND subject_id = ?{reviews_filter}
                    """,
                    subject_params,
                )
                if erased_memory_ids:
                    tag_mem_ph = ",".join("?" for _ in erased_memory_ids)
                    tags_cur = conn.execute(
                        f"""
                        DELETE FROM memory_tags
                        WHERE tenant_id = ?{tags_filter}
                          AND (
                              subject_id = ?
                              OR (target_kind = 'memory' AND target_id IN ({tag_mem_ph}))
                              OR (
                                  target_kind = 'resource'
                                  AND target_id IN (
                                      SELECT id FROM memory_resources
                                      WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                                  )
                              )
                          )
                        """,
                        [
                            *space_scope_params,
                            subject_id,
                            *erased_memory_ids,
                            *subject_params,
                        ],
                    )
                else:
                    tags_cur = conn.execute(
                        f"""
                        DELETE FROM memory_tags
                        WHERE tenant_id = ?{tags_filter}
                          AND (
                              subject_id = ?
                              OR (
                                  target_kind = 'resource'
                                  AND target_id IN (
                                      SELECT id FROM memory_resources
                                      WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                                  )
                              )
                          )
                        """,
                        [*space_scope_params, subject_id, *subject_params],
                    )
                erased_chunk_rows = conn.execute(
                    f"""
                    SELECT id FROM resource_chunks
                    WHERE tenant_id = ?{chunks_filter}
                      AND (
                          subject_id = ?
                          OR resource_id IN (
                              SELECT id FROM memory_resources
                              WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                          )
                      )
                    """,
                    [*space_scope_params, subject_id, *subject_params],
                ).fetchall()
                erased_chunk_ids = [str(r["id"]) for r in erased_chunk_rows]
                if erased_chunk_ids:
                    chk_ph = ",".join("?" for _ in erased_chunk_ids)
                    conn.execute(
                        f"DELETE FROM resource_chunks_vec WHERE chunk_id IN ({chk_ph})",
                        erased_chunk_ids,
                    )
                    conn.execute(
                        f"DELETE FROM resource_chunks_fts WHERE tenant_id = ? "
                        f"AND chunk_id IN ({chk_ph})",
                        [ctx.tenant_id, *erased_chunk_ids],
                    )
                chunks_cur = conn.execute(
                    f"""
                    DELETE FROM resource_chunks
                    WHERE tenant_id = ?{chunks_filter}
                      AND (
                          subject_id = ?
                          OR resource_id IN (
                              SELECT id FROM memory_resources
                              WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                          )
                      )
                    """,
                    [*space_scope_params, subject_id, *subject_params],
                )
                resources_cur = conn.execute(
                    f"""
                    DELETE FROM memory_resources
                    WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                    """,
                    subject_params,
                )
                mm_filter = build_erase_space_filter(
                    "mental_models", space_id, exclude_personal=exclude_personal, pg=False
                )
                aliases_filter = build_erase_space_filter(
                    "entity_aliases", space_id, exclude_personal=exclude_personal, pg=False
                )
                mm_cur = conn.execute(
                    f"""
                    DELETE FROM mental_models
                    WHERE tenant_id = ? AND user_id = ?{mm_filter}
                    """,
                    subject_params,
                )
                aliases_cur = conn.execute(
                    f"""
                    DELETE FROM entity_aliases
                    WHERE tenant_id = ?{aliases_filter}
                      AND (
                          user_id = ?
                          OR NOT EXISTS (
                              SELECT 1 FROM entities e
                              WHERE e.tenant_id = entity_aliases.tenant_id
                                AND e.id = entity_aliases.entity_id
                          )
                      )
                    """,
                    [*space_scope_params, subject_id],
                )
                scoped_keys_filter = build_erase_space_filter(
                    "scoped_api_keys", space_id, exclude_personal=exclude_personal, pg=False
                )
                scoped_keys_cur = conn.execute(
                    f"""
                    DELETE FROM scoped_api_keys
                    WHERE tenant_id = ? AND created_by = ?{scoped_keys_filter}
                    """,
                    subject_params,
                )
                attachments_filter = build_erase_space_filter(
                    "memory_attachments", space_id, exclude_personal=exclude_personal, pg=False
                )
                attachments_cur = conn.execute(
                    f"""
                    DELETE FROM memory_attachments
                    WHERE tenant_id = ? AND subject_id = ?{attachments_filter}
                    """,
                    subject_params,
                )
                cursors_filter = build_erase_space_filter(
                    "sync_cursors", space_id, exclude_personal=exclude_personal, pg=False
                )
                connectors_filter = build_erase_space_filter(
                    "sync_connectors", space_id, exclude_personal=exclude_personal, pg=False
                )
                cursors_cur = conn.execute(
                    f"""
                    DELETE FROM sync_cursors
                    WHERE tenant_id = ?{cursors_filter}
                      AND (
                          subject_id = ?
                          OR connector_id IN (
                              SELECT id FROM sync_connectors
                              WHERE tenant_id = ? AND subject_id = ?{connectors_filter}
                          )
                      )
                    """,
                    [*space_scope_params, subject_id, *subject_params],
                )
                connectors_cur = conn.execute(
                    f"""
                    DELETE FROM sync_connectors
                    WHERE tenant_id = ? AND subject_id = ?{connectors_filter}
                    """,
                    subject_params,
                )
                rem_blobs_row = conn.execute(
                    """
                    SELECT (
                        (
                            SELECT COUNT(*)
                            FROM cold_archive_blobs
                            WHERE tenant_id = ? AND subject_id = ?
                        ) + (
                            SELECT COUNT(*)
                            FROM memory_attachments
                            WHERE tenant_id = ? AND subject_id = ?
                              AND encrypted != 0 AND status = 'active' AND deleted_at IS NULL
                        )
                    ) AS cnt
                    """,
                    (ctx.tenant_id, subject_id, ctx.tenant_id, subject_id),
                ).fetchone()
                remaining_blobs = int(rem_blobs_row["cnt"]) if rem_blobs_row is not None else 0
                destroyed_keys = 0
                if remaining_blobs == 0:
                    subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
                    keys_cur = conn.execute(
                        """
                        UPDATE subject_keys
                        SET wrapped_dek = '',
                            dek_nonce = '',
                            status = 'destroyed',
                            destroyed_at = COALESCE(destroyed_at, ?)
                        WHERE tenant_id = ? AND subject_id_hash = ?
                          AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                        """,
                        (_iso(utc_now()), ctx.tenant_id, subject_hash),
                    )
                    destroyed_keys = max(0, int(keys_cur.rowcount))
                return {
                    "items": items_deleted,
                    "sources": sources_cur.rowcount,
                    "profiles": profiles_cur.rowcount,
                    "provenance": prov_cur.rowcount,
                    "revisions": rev_cur.rowcount,
                    "slots": slots_cur.rowcount,
                    "reviews": reviews_cur.rowcount,
                    "memory_links": links_cur.rowcount,
                    "entities": entities_cur.rowcount,
                    "archive_blobs": archive_blobs_cur.rowcount,
                    "memory_resources": resources_cur.rowcount,
                    "resource_chunks": chunks_cur.rowcount,
                    "memory_tags": tags_cur.rowcount,
                    "mental_models": mm_cur.rowcount,
                    "entity_aliases": aliases_cur.rowcount,
                    "scoped_api_keys": scoped_keys_cur.rowcount,
                    "memory_attachments": attachments_cur.rowcount,
                    "sync_cursors": cursors_cur.rowcount,
                    "sync_connectors": connectors_cur.rowcount,
                    "destroyed_keys": destroyed_keys,
                }

    def _fetch_space_write_row(
        self, conn: sqlite3.Connection, ctx: RequestContext, space_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT
                sp.kind,
                sp.owner_id,
                EXISTS (
                    SELECT 1 FROM memory_acl a
                    WHERE a.tenant_id = sp.tenant_id
                      AND a.space_id = sp.id
                      AND a.principal_id = ?
                      AND a.permission IN ('write', 'admin')
                ) AS has_write_acl
            FROM spaces sp
            WHERE sp.tenant_id = ? AND sp.id = ?
            LIMIT 1
            """,
            (ctx.user_id, ctx.tenant_id, space_id),
        ).fetchone()

    def _assert_restricted_slot_writable(
        self, conn: sqlite3.Connection, ctx: RequestContext, space_id: str, uri_path: str
    ) -> None:
        if "admin" in ctx.roles:
            return
        uri_match_sql = _sqlite_uri_prefix_match_sql("?")
        authorized = conn.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = ? AND a.space_id = ?
              AND a.principal_id = ? AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (ctx.tenant_id, space_id, ctx.user_id, uri_path, uri_path, uri_path),
        ).fetchone()
        if authorized is None:
            raise PermissionError("Write ACL denied for restricted slot")

    def _assert_existing_slot_writable(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        existing: sqlite3.Row,
        *,
        verified_restricted_uri: str | None = None,
    ) -> None:
        vis = existing["visibility"]
        if vis == Visibility.PRIVATE.value and existing["subject_id"] != ctx.user_id:
            raise PermissionError("Cannot modify another user's private slot")
        if vis == Visibility.AGENT.value and existing["agent_id"] != ctx.agent_id:
            raise PermissionError("Cannot modify another agent's slot")
        if vis == Visibility.RESTRICTED.value and existing["uri_path"] != verified_restricted_uri:
            self._assert_restricted_slot_writable(
                conn, ctx, existing["space_id"], existing["uri_path"]
            )

    def _upsert_slot_in_tx(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        slot: MemorySlot,
        *,
        expected_version: int | None = None,
        reason: str = "",
        schema_validator: Callable[[MemorySlot, SlotSchemaSpec | None], None] | None = None,
    ) -> MemorySlot:
        now_dt = utc_now()
        now_iso = _iso(now_dt)
        new_valid_from_dt = _parse_dt(_iso(slot.valid_from)) or now_dt
        new_valid_from_iso = _iso(new_valid_from_dt)
        updated_by = slot.updated_by or ctx.user_id

        verified_restricted_uri: str | None = None
        if slot.visibility == Visibility.RESTRICTED:
            self._assert_restricted_slot_writable(conn, ctx, slot.space_id, slot.uri_path)
            verified_restricted_uri = slot.uri_path

        existing = conn.execute(
            """
            SELECT s.*
            FROM memory_slots s
            WHERE s.tenant_id = ? AND s.space_id = ?
              AND s.subject_id = ? AND s.slot_key = ?
              AND s.status = 'active' AND s.valid_to IS NULL
            LIMIT 1
            """,
            (ctx.tenant_id, slot.space_id, slot.subject_id, slot.slot_key),
        ).fetchone()

        if existing is not None:
            self._assert_existing_slot_writable(
                conn, ctx, existing, verified_restricted_uri=verified_restricted_uri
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
            existing_schema = SlotSchemaSpec.model_validate(
                json.loads(existing["schema_spec_json"])
            )
        effective_schema = slot.schema_spec if slot.schema_spec is not None else existing_schema
        if schema_validator is not None:
            schema_validator(slot, effective_schema)

        before_json: str | None = None
        if existing is not None:
            prev_valid_from_dt = _parse_dt(existing["valid_from"]) or new_valid_from_dt
            old_valid_to_iso = _iso(max(prev_valid_from_dt, new_valid_from_dt))
            conn.execute(
                """
                UPDATE memory_slots
                SET status = 'invalidated', valid_to = ?, expired_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (old_valid_to_iso, now_iso, existing["id"], ctx.tenant_id),
            )
            before_json = json.dumps(
                {
                    "slot_id": existing["id"],
                    "slot_key": existing["slot_key"],
                    "value": json.loads(existing["value_json"]),
                    "version": current_version,
                    "status": existing["status"],
                },
                ensure_ascii=False,
            )

        next_version = current_version + 1
        if not slot.id or (existing is not None and slot.id == existing["id"]):
            new_id = f"slot_{uuid.uuid4().hex[:12]}"
        else:
            id_taken = conn.execute(
                "SELECT 1 FROM memory_slots WHERE id = ? LIMIT 1",
                (slot.id,),
            ).fetchone()
            new_id = f"slot_{uuid.uuid4().hex[:12]}" if id_taken is not None else slot.id
        schema_spec_json = (
            json.dumps(effective_schema.model_dump(mode="json"), ensure_ascii=False)
            if effective_schema is not None
            else None
        )
        conn.execute(
            """
            INSERT INTO memory_slots (
                id, tenant_id, space_id, subject_id, agent_id, slot_key,
                value_json, value_type, schema_spec_json, visibility, uri_path,
                source_id, valid_from, valid_to, recorded_at, expired_at,
                status, version, updated_by
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, NULL, ?, NULL,
                'active', ?, ?
            )
            """,
            (
                new_id,
                ctx.tenant_id,
                slot.space_id,
                slot.subject_id,
                slot.agent_id,
                slot.slot_key,
                json.dumps(slot.value, ensure_ascii=False),
                slot.value_type.value,
                schema_spec_json,
                slot.visibility.value,
                slot.uri_path,
                slot.source_id,
                new_valid_from_iso,
                now_iso,
                next_version,
                updated_by,
            ),
        )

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
        conn.execute(
            """
            INSERT INTO memory_revisions (
                id, tenant_id, memory_id, action, reason, actor_id,
                before_json, after_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                now_iso,
            ),
        )

        stored = conn.execute(
            "SELECT * FROM memory_slots WHERE id = ? AND tenant_id = ?",
            (new_id, ctx.tenant_id),
        ).fetchone()
        assert stored is not None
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
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, slot.space_id)
                if not eval_space_write_access(ctx, slot.space_id, space_row):
                    raise PermissionError(f"Slot write ACL denied for space {slot.space_id!r}")
                is_personal = (
                    (space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value)
                    or slot.space_id == "personal"
                    or slot.space_id.startswith("personal:")
                )
                if is_personal and slot.subject_id != ctx.user_id:
                    raise PermissionError(
                        "Cannot write another subject's slot in a personal space"
                    )
                return self._upsert_slot_in_tx(
                    conn,
                    ctx,
                    slot,
                    expected_version=expected_version,
                    reason=reason,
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
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT s.*
                FROM memory_slots s
                WHERE s.tenant_id = ? AND s.space_id = ?
                  AND s.subject_id = ? AND s.slot_key = ?
                  AND {temp_sql}
                  AND ({acl_sql})
                ORDER BY s.valid_from DESC, s.version DESC, s.recorded_at DESC, s.id DESC
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, subject_id, slot_key, *temp_params, *acl_params],
            ).fetchone()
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
            "s.tenant_id = ?",
            "s.space_id = ?",
            temp_sql,
            f"({acl_sql})",
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *temp_params, *acl_params]
        if subject_id is not None:
            clauses.append("s.subject_id = ?")
            params.append(subject_id)
        if prefix:
            clauses.append(r"s.slot_key LIKE ? ESCAPE '\'")
            params.append(_escape_like_prefix(prefix))
        where_sql = " AND ".join(clauses)

        with self._read_conn() as conn:
            if as_of is None:
                rows = conn.execute(
                    f"""
                    SELECT s.*
                    FROM memory_slots s
                    WHERE {where_sql}
                    ORDER BY s.slot_key ASC, s.subject_id ASC
                    """,
                    params,
                ).fetchall()
            else:
                rows = conn.execute(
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
                ).fetchall()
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
        now_dt = utc_now()
        now_iso = _iso(now_dt)
        valid_to_dt = _parse_dt(_iso(valid_to)) or now_dt

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, space_id)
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

                existing = conn.execute(
                    """
                    SELECT s.*
                    FROM memory_slots s
                    WHERE s.tenant_id = ? AND s.space_id = ?
                      AND s.subject_id = ? AND s.slot_key = ?
                      AND s.status = 'active' AND s.valid_to IS NULL
                    LIMIT 1
                    """,
                    (ctx.tenant_id, space_id, subject_id, slot_key),
                ).fetchone()
                if existing is None:
                    return False

                self._assert_existing_slot_writable(conn, ctx, existing)

                current_version = int(existing["version"])
                if expected_version is not None and expected_version != current_version:
                    raise ConflictError(
                        f"Slot {slot_key!r} version conflict: "
                        f"expected {expected_version}, actual {current_version}",
                        expected_version=expected_version,
                        actual_version=current_version,
                    )

                prev_valid_from_dt = _parse_dt(existing["valid_from"]) or valid_to_dt
                effective_valid_to_iso = _iso(max(prev_valid_from_dt, valid_to_dt))
                conn.execute(
                    """
                    UPDATE memory_slots
                    SET status = 'invalidated', valid_to = ?, expired_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (effective_valid_to_iso, now_iso, existing["id"], ctx.tenant_id),
                )

                existing_value = json.loads(existing["value_json"])
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                "valid_to": effective_valid_to_iso,
                                "expired_at": now_iso,
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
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

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, space.id)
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
                    raise PermissionError(
                        "PRIVATE visibility requires subject_id == caller user_id"
                    )

                self._ensure_space_in_tx(conn, ctx, space)
                saved_source, created = self._save_source_by_external_ref_in_tx(
                    conn, ctx, source
                )
                if not created:
                    return saved_source, False, []

                applied_slots: list[MemorySlot] = []
                for slot in slots:
                    prepared_slot = (
                        slot.model_copy(update={"source_id": saved_source.id})
                        if slot.source_id != saved_source.id
                        else slot
                    )
                    saved_slot = self._upsert_slot_in_tx(
                        conn,
                        ctx,
                        prepared_slot,
                        expected_version=None,
                        reason=reason or f"event:{saved_source.external_ref or saved_source.id}",
                        schema_validator=schema_validator,
                    )
                    applied_slots.append(saved_slot)
                return saved_source, True, applied_slots

    def _row_to_review(self, row: sqlite3.Row) -> ReviewItem:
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
            payload=json.loads(row["payload_json"] or "{}"),
            snapshot=json.loads(row["snapshot_json"] or "{}"),
            submitted_by=row["submitted_by"],
            submitted_agent_id=row["submitted_agent_id"] or "default",
            decided_by=row["decided_by"],
            decision_reason=row["decision_reason"] or "",
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            decided_at=_parse_dt(row["decided_at"]),
            retracted_at=_parse_dt(row["retracted_at"]),
        )

    def _fetch_space_approver_row(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        space_id: str,
        *,
        uri_path: str | None = None,
    ) -> sqlite3.Row | None:
        if uri_path:
            uri_match_sql = _sqlite_uri_prefix_match_sql("?")
            return conn.execute(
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
                          AND a.principal_id = ?
                          AND a.permission = 'admin'
                          AND (a.resource_uri_prefix = 'mem://' OR {uri_match_sql})
                    ) AS has_admin_acl
                FROM spaces sp
                WHERE sp.tenant_id = ? AND sp.id = ?
                LIMIT 1
                """,
                (ctx.user_id, uri_path, uri_path, uri_path, ctx.tenant_id, space_id),
            ).fetchone()
        return conn.execute(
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
                      AND a.principal_id = ?
                      AND a.permission = 'admin'
                      AND a.resource_uri_prefix = 'mem://'
                ) AS has_admin_acl
            FROM spaces sp
            WHERE sp.tenant_id = ? AND sp.id = ?
            LIMIT 1
            """,
            (ctx.user_id, ctx.tenant_id, space_id),
        ).fetchone()

    async def update_space_config(
        self,
        ctx: RequestContext,
        space_id: str,
        config_patch: dict[str, Any],
    ) -> SpaceRecord:
        async with self._get_async_lock():
            with self._tx() as conn:
                row = self._fetch_space_approver_row(conn, ctx, space_id)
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
                    return self._ensure_space_in_tx(conn, ctx, new_space)

                existing_cfg = json.loads(row["config_json"] or "{}")
                merged_cfg = {**existing_cfg, **config_patch}
                conn.execute(
                    """
                    UPDATE spaces
                    SET config_json = ?
                    WHERE tenant_id = ? AND id = ?
                    """,
                    (json.dumps(merged_cfg, ensure_ascii=False), ctx.tenant_id, space_id),
                )
                updated = conn.execute(
                    "SELECT * FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, space_id),
                ).fetchone()
                assert updated is not None
                return _row_to_space(updated)

    async def is_space_approver(self, ctx: RequestContext, space_id: str) -> bool:
        with self._read_conn() as conn:
            row = self._fetch_space_approver_row(conn, ctx, space_id)
        return eval_review_approver_access(ctx, space_id, row)

    async def create_review(self, ctx: RequestContext, review: ReviewItem) -> ReviewItem:
        if review.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant review submission denied")
        if review.visibility == Visibility.PRIVATE and review.subject_id != ctx.user_id:
            raise PermissionError("Cannot submit a private review item for another user")

        async with self._get_async_lock():
            with self._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO review_queue (
                        id, tenant_id, space_id, subject_id, kind, status, visibility,
                        uri_path, target_key, expected_version, payload_json, snapshot_json,
                        submitted_by, submitted_agent_id, decided_by, decision_reason,
                        created_at, decided_at, retracted_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?
                    )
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
                        json.dumps(review.payload, ensure_ascii=False),
                        json.dumps(review.snapshot, ensure_ascii=False),
                        review.submitted_by,
                        review.submitted_agent_id,
                        review.decided_by,
                        review.decision_reason,
                        _iso(review.created_at),
                        _iso(review.decided_at),
                        _iso(review.retracted_at),
                    ),
                )
                stored = conn.execute(
                    "SELECT * FROM review_queue WHERE id = ? AND tenant_id = ? LIMIT 1",
                    (review.id, ctx.tenant_id),
                ).fetchone()
                assert stored is not None
                return self._row_to_review(stored)

    def _review_read_acl_sql(self, ctx: RequestContext) -> tuple[str, list[Any]]:
        is_admin = 1 if "admin" in ctx.roles else 0
        uri_match_sql = _sqlite_uri_prefix_match_sql("r.uri_path")
        sql = f"""(
            (r.visibility = 'private' AND r.subject_id = ?)
            OR (
                r.visibility != 'private' AND (
                    r.submitted_by = ?
                    OR ? = 1
                    OR EXISTS (
                        SELECT 1 FROM spaces sp
                        WHERE sp.tenant_id = r.tenant_id AND sp.id = r.space_id
                          AND sp.owner_id = ?
                    )
                    OR EXISTS (
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = r.tenant_id AND a.space_id = r.space_id
                          AND a.principal_id = ? AND a.permission = 'admin'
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
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT r.*
                FROM review_queue r
                WHERE r.tenant_id = ? AND r.space_id = ? AND r.id = ?
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, review_id, *acl_params],
            ).fetchone()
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
        clauses = ["r.tenant_id = ?", "r.space_id = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if status is not None:
            clauses.append("r.status = ?")
            params.append(status.value)
        if kind is not None:
            clauses.append("r.kind = ?")
            params.append(kind.value)
        if subject_id is not None:
            clauses.append("r.subject_id = ?")
            params.append(subject_id)
        params.append(max(1, min(int(limit), 500)))
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*
                FROM review_queue r
                WHERE {" AND ".join(clauses)}
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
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

        now_dt = utc_now()
        now_iso = _iso(now_dt)

        async with self._get_async_lock():
            with self._tx() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM review_queue
                    WHERE id = ? AND tenant_id = ? AND space_id = ?
                    LIMIT 1
                    """,
                    (review_id, ctx.tenant_id, space_id),
                ).fetchone()
                if row is None:
                    return None
                rev = self._row_to_review(row)

                if action == "cancel":
                    if rev.visibility == Visibility.PRIVATE and rev.subject_id != ctx.user_id:
                        raise PermissionError("Cannot cancel another user's private review item")
                    if rev.submitted_by != ctx.user_id:
                        raise PermissionError("Only the submitter may cancel a pending review")
                else:
                    approver_row = self._fetch_space_approver_row(
                        conn,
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
                        raise ConflictError(
                            f"Review {review_id!r} is already {rev.status.value!r}"
                        )
                elif action == "retract":
                    if rev.status != ReviewStatus.APPROVED:
                        raise ConflictError(
                            f"Review {review_id!r} cannot be retracted from {rev.status.value!r}"
                        )
                else:
                    raise InvalidInputError(f"Unsupported review action: {action!r}")

                if action == "reject":
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET status = 'rejected', decided_by = ?, decision_reason = ?,
                            decided_at = ?
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (ctx.user_id, reason, now_iso, review_id, ctx.tenant_id),
                    )
                elif action == "cancel":
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET status = 'cancelled', decided_by = ?, decision_reason = ?,
                            decided_at = ?
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (ctx.user_id, reason, now_iso, review_id, ctx.tenant_id),
                    )
                elif action == "approve":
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
                        serialized_vec = sqlite_vec.serialize_float32(materialized_embedding)
                        conn.execute(
                            """
                            INSERT INTO memory_items (
                                id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                                layer, fact_type, text, summary_l0, content_hash, fts_tokens,
                                attrs_json, valid_from, valid_to, recorded_at, expired_at,
                                mentioned_at, confidence, proof_count, status, extractor_model,
                                prompt_version, version
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                                json.dumps(materialized_item.attrs, ensure_ascii=False),
                                _iso(materialized_item.valid_from),
                                _iso(materialized_item.valid_to),
                                _iso(materialized_item.recorded_at),
                                _iso(materialized_item.expired_at),
                                _iso(materialized_item.mentioned_at),
                                float(materialized_item.confidence),
                                int(materialized_item.proof_count),
                                materialized_item.status.value,
                                materialized_item.extractor_model,
                                materialized_item.prompt_version,
                                int(materialized_item.version),
                            ),
                        )
                        conn.execute(
                            "DELETE FROM memory_vec WHERE memory_id = ?",
                            (materialized_item.id,),
                        )
                        conn.execute(
                            """
                            INSERT INTO memory_vec (memory_id, tenant_id, space_id, embedding)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                materialized_item.id,
                                ctx.tenant_id,
                                materialized_item.space_id,
                                serialized_vec,
                            ),
                        )
                        conn.execute(
                            "DELETE FROM memory_fts WHERE memory_id = ?",
                            (materialized_item.id,),
                        )
                        conn.execute(
                            """
                            INSERT INTO memory_fts (memory_id, tenant_id, space_id, fts_tokens)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                materialized_item.id,
                                ctx.tenant_id,
                                materialized_item.space_id,
                                fts_tokens,
                            ),
                        )
                        for sid in materialized_item.source_ids:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO memory_provenance (
                                    tenant_id, memory_id, source_id, parent_memory_id, created_at
                                ) VALUES (?, ?, ?, NULL, ?)
                                """,
                                (ctx.tenant_id, materialized_item.id, sid, now_iso),
                            )
                        conn.execute(
                            """
                            INSERT INTO memory_revisions (
                                id, tenant_id, memory_id, action, reason, actor_id,
                                before_json, after_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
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
                                now_iso,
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
                        existing = conn.execute(
                            """
                            SELECT s.*
                            FROM memory_slots s
                            WHERE s.tenant_id = ? AND s.space_id = ?
                              AND s.subject_id = ? AND s.slot_key = ?
                              AND s.status = 'active' AND s.valid_to IS NULL
                            LIMIT 1
                            """,
                            (
                                ctx.tenant_id,
                                materialized_slot.space_id,
                                materialized_slot.subject_id,
                                materialized_slot.slot_key,
                            ),
                        ).fetchone()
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
                            existing_schema = SlotSchemaSpec.model_validate(
                                json.loads(existing["schema_spec_json"])
                            )
                        effective_schema = (
                            materialized_slot.schema_spec
                            if materialized_slot.schema_spec is not None
                            else existing_schema
                        )
                        if schema_validator is not None:
                            schema_validator(materialized_slot, effective_schema)

                        new_valid_from_dt = _parse_dt(_iso(materialized_slot.valid_from)) or now_dt
                        new_valid_from_iso = _iso(new_valid_from_dt)
                        before_json: str | None = None
                        if existing is not None:
                            prev_vf = _parse_dt(existing["valid_from"]) or new_valid_from_dt
                            old_valid_to_iso = _iso(max(prev_vf, new_valid_from_dt))
                            conn.execute(
                                """
                                UPDATE memory_slots
                                SET status = 'invalidated', valid_to = ?, expired_at = ?
                                WHERE id = ? AND tenant_id = ?
                                """,
                                (old_valid_to_iso, now_iso, existing["id"], ctx.tenant_id),
                            )
                            before_json = json.dumps(
                                {
                                    "slot_id": existing["id"],
                                    "slot_key": existing["slot_key"],
                                    "value": json.loads(existing["value_json"]),
                                    "version": current_version,
                                    "status": existing["status"],
                                },
                                ensure_ascii=False,
                            )
                        next_version = current_version + 1
                        new_slot_id = materialized_slot.id or f"slot_{uuid.uuid4().hex[:12]}"
                        id_taken = conn.execute(
                            "SELECT 1 FROM memory_slots WHERE id = ? LIMIT 1",
                            (new_slot_id,),
                        ).fetchone()
                        if id_taken is not None:
                            new_slot_id = f"slot_{uuid.uuid4().hex[:12]}"
                        schema_spec_json = (
                            json.dumps(
                                effective_schema.model_dump(mode="json"), ensure_ascii=False
                            )
                            if effective_schema is not None
                            else None
                        )
                        conn.execute(
                            """
                            INSERT INTO memory_slots (
                                id, tenant_id, space_id, subject_id, agent_id, slot_key,
                                value_json, value_type, schema_spec_json, visibility, uri_path,
                                source_id, valid_from, valid_to, recorded_at, expired_at,
                                status, version, updated_by
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?,
                                ?, ?, NULL, ?, NULL,
                                'active', ?, ?
                            )
                            """,
                            (
                                new_slot_id,
                                ctx.tenant_id,
                                materialized_slot.space_id,
                                materialized_slot.subject_id,
                                materialized_slot.agent_id,
                                materialized_slot.slot_key,
                                json.dumps(materialized_slot.value, ensure_ascii=False),
                                materialized_slot.value_type.value,
                                schema_spec_json,
                                materialized_slot.visibility.value,
                                materialized_slot.uri_path,
                                materialized_slot.source_id,
                                new_valid_from_iso,
                                now_iso,
                                next_version,
                                ctx.user_id,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO memory_revisions (
                                id, tenant_id, memory_id, action, reason, actor_id,
                                before_json, after_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                now_iso,
                            ),
                        )
                        snapshot = {
                            "applied_target_id": new_slot_id,
                            "slot_key": materialized_slot.slot_key,
                            "previous_exists": existing is not None,
                            "previous_value": (
                                json.loads(existing["value_json"])
                                if existing is not None
                                else None
                            ),
                            "previous_value_type": (
                                existing["value_type"] if existing is not None else None
                            ),
                            "previous_schema_spec": (
                                json.loads(existing["schema_spec_json"])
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
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET status = 'approved', snapshot_json = ?, decided_by = ?,
                            decision_reason = ?, decided_at = ?
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (
                            json.dumps(snapshot, ensure_ascii=False),
                            ctx.user_id,
                            reason,
                            now_iso,
                            review_id,
                            ctx.tenant_id,
                        ),
                    )
                elif action == "retract":
                    if rev.kind == ReviewKind.MEMORY_ITEM:
                        target_id = str(rev.snapshot.get("applied_target_id") or "")
                        if target_id:
                            m_row = conn.execute(
                                """
                                SELECT * FROM memory_items
                                WHERE id = ? AND tenant_id = ? AND status = 'active'
                                LIMIT 1
                                """,
                                (target_id, ctx.tenant_id),
                            ).fetchone()
                            if m_row is not None:
                                new_ver = int(m_row["version"]) + 1
                                conn.execute(
                                    """
                                    UPDATE memory_items
                                    SET valid_to = ?, expired_at = ?, status = 'invalidated',
                                        version = ?
                                    WHERE id = ? AND tenant_id = ?
                                    """,
                                    (now_iso, now_iso, new_ver, target_id, ctx.tenant_id),
                                )
                                conn.execute(
                                    """
                                    INSERT INTO memory_revisions (
                                        id, tenant_id, memory_id, action, reason, actor_id,
                                        before_json, after_json, created_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                                "valid_to": now_iso,
                                                "version": new_ver,
                                            },
                                            ensure_ascii=False,
                                        ),
                                        now_iso,
                                    ),
                                )
                    else:
                        slot_key = str(rev.snapshot.get("slot_key") or rev.target_key)
                        applied_version = int(rev.snapshot.get("applied_version") or 0)
                        current = conn.execute(
                            """
                            SELECT s.*
                            FROM memory_slots s
                            WHERE s.tenant_id = ? AND s.space_id = ?
                              AND s.subject_id = ? AND s.slot_key = ?
                              AND s.status = 'active' AND s.valid_to IS NULL
                            LIMIT 1
                            """,
                            (ctx.tenant_id, rev.space_id, rev.subject_id, slot_key),
                        ).fetchone()
                        current_version = int(current["version"]) if current is not None else 0
                        if current is None or current_version != applied_version:
                            raise ConflictError(
                                f"Slot {slot_key!r} drifted since approval: "
                                f"expected {applied_version}, actual {current_version}",
                                expected_version=applied_version,
                                actual_version=current_version,
                            )
                        prev_vf = _parse_dt(current["valid_from"]) or now_dt
                        close_valid_to_iso = _iso(max(prev_vf, now_dt))
                        conn.execute(
                            """
                            UPDATE memory_slots
                            SET status = 'invalidated', valid_to = ?, expired_at = ?
                            WHERE id = ? AND tenant_id = ?
                            """,
                            (close_valid_to_iso, now_iso, current["id"], ctx.tenant_id),
                        )
                        before_json = json.dumps(
                            {
                                "slot_id": current["id"],
                                "slot_key": slot_key,
                                "value": json.loads(current["value_json"]),
                                "version": current_version,
                                "status": current["status"],
                            },
                            ensure_ascii=False,
                        )
                        if bool(rev.snapshot.get("previous_exists")):
                            restored_id = f"slot_{uuid.uuid4().hex[:12]}"
                            restored_version = applied_version + 1
                            prev_schema_raw = rev.snapshot.get("previous_schema_spec")
                            prev_schema_json = (
                                json.dumps(prev_schema_raw, ensure_ascii=False)
                                if prev_schema_raw is not None
                                else None
                            )
                            prev_agent = str(
                                rev.snapshot.get("previous_agent_id") or rev.submitted_agent_id
                            )
                            prev_val_json = json.dumps(
                                rev.snapshot.get("previous_value"), ensure_ascii=False
                            )
                            prev_vis = str(
                                rev.snapshot.get("previous_visibility") or rev.visibility.value
                            )
                            conn.execute(
                                """
                                INSERT INTO memory_slots (
                                    id, tenant_id, space_id, subject_id, agent_id, slot_key,
                                    value_json, value_type, schema_spec_json, visibility,
                                    uri_path, source_id, valid_from, valid_to, recorded_at,
                                    expired_at, status, version, updated_by
                                ) VALUES (
                                    ?, ?, ?, ?, ?, ?,
                                    ?, ?, ?, ?,
                                    ?, NULL, ?, NULL, ?,
                                    NULL, 'active', ?, ?
                                )
                                """,
                                (
                                    restored_id,
                                    ctx.tenant_id,
                                    rev.space_id,
                                    rev.subject_id,
                                    prev_agent,
                                    slot_key,
                                    prev_val_json,
                                    str(rev.snapshot.get("previous_value_type") or "string"),
                                    prev_schema_json,
                                    prev_vis,
                                    str(rev.snapshot.get("previous_uri_path") or rev.uri_path),
                                    close_valid_to_iso,
                                    now_iso,
                                    restored_version,
                                    ctx.user_id,
                                ),
                            )
                            conn.execute(
                                """
                                INSERT INTO memory_revisions (
                                    id, tenant_id, memory_id, action, reason, actor_id,
                                    before_json, after_json, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                    now_iso,
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO memory_revisions (
                                    id, tenant_id, memory_id, action, reason, actor_id,
                                    before_json, after_json, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                            "valid_to": close_valid_to_iso,
                                        },
                                        ensure_ascii=False,
                                    ),
                                    now_iso,
                                ),
                            )
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET status = 'retracted', decided_by = ?, decision_reason = ?,
                            retracted_at = ?
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (ctx.user_id, reason, now_iso, review_id, ctx.tenant_id),
                    )

                final_row = conn.execute(
                    "SELECT * FROM review_queue WHERE id = ? AND tenant_id = ? LIMIT 1",
                    (review_id, ctx.tenant_id),
                ).fetchone()
                assert final_row is not None
                return self._row_to_review(final_row)

    async def upsert_entity(self, ctx: RequestContext, entity: EntityRecord) -> EntityRecord:
        if entity.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant entity write denied")
        if entity.visibility == Visibility.PRIVATE and entity.user_id != ctx.user_id:
            raise PermissionError("Cannot write another user's private entity")
        if entity.visibility == Visibility.AGENT and entity.agent_id != ctx.agent_id:
            raise PermissionError("Cannot write another agent's entity")

        canonical_name = normalize_entity_name(entity.canonical_name.strip() or entity.name)
        if not canonical_name:
            raise ValueError("Entity canonical_name must normalize to a non-empty value")
        display_name = entity.name.strip() or canonical_name
        entity_type = entity.entity_type.strip() or "concept"
        uri_path = (
            normalize_restricted_uri_bucket(entity.uri_path)
            if entity.visibility == Visibility.RESTRICTED
            else (entity.uri_path or "mem://")
        )
        owner_scope = compute_entity_owner_scope(
            entity.visibility,
            user_id=entity.user_id,
            agent_id=entity.agent_id,
            uri_path=uri_path,
        )
        entity_id = entity.id or str(uuid.uuid4())
        mention_count = max(1, int(entity.mention_count))
        created_iso = _iso(entity.created_at)
        updated_iso = _iso(entity.updated_at)

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, entity.space_id)
                is_personal_space = (
                    space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value
                ) or entity.space_id.startswith("personal:")
                if is_personal_space or entity.visibility in (
                    Visibility.TEAM,
                    Visibility.RESTRICTED,
                ):
                    if not eval_space_write_access(ctx, entity.space_id, space_row):
                        raise PermissionError(
                            f"Entity write ACL denied for space {entity.space_id!r}"
                        )
                if entity.visibility == Visibility.RESTRICTED and "admin" not in ctx.roles:
                    uri_match_sql = _sqlite_entity_uri_prefix_match_sql("?")
                    uri_ok = conn.execute(
                        f"""
                        SELECT 1 FROM memory_acl a
                        WHERE a.tenant_id = ? AND a.space_id = ?
                          AND a.principal_id = ? AND a.permission IN ('write', 'admin')
                          AND {uri_match_sql}
                        LIMIT 1
                        """,
                        (
                            ctx.tenant_id,
                            entity.space_id,
                            ctx.user_id,
                            uri_path,
                            uri_path,
                            uri_path,
                            uri_path,
                            uri_path,
                        ),
                    ).fetchone()
                    if uri_ok is None:
                        raise PermissionError("Write ACL denied for restricted entity URI")

                row = conn.execute(
                    """
                    INSERT INTO entities (
                        id, tenant_id, space_id, visibility, owner_scope, user_id, agent_id,
                        uri_path, name, canonical_name, entity_type, mention_count,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_name)
                    DO UPDATE SET
                        mention_count = entities.mention_count + 1,
                        updated_at = excluded.updated_at
                    RETURNING *
                    """,
                    (
                        entity_id,
                        ctx.tenant_id,
                        entity.space_id,
                        entity.visibility.value,
                        owner_scope,
                        entity.user_id,
                        entity.agent_id,
                        uri_path,
                        display_name,
                        canonical_name,
                        entity_type,
                        mention_count,
                        created_iso,
                        updated_iso,
                    ),
                ).fetchone()
                assert row is not None
                return _row_to_entity(row)

    async def upsert_memory_link(self, ctx: RequestContext, link: MemoryLink) -> MemoryLink:
        if link.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant memory link write denied")
        if not link.from_memory_id or not link.to_memory_id:
            raise ValueError("MemoryLink endpoints must be non-empty")
        if link.from_memory_id == link.to_memory_id:
            raise ValueError("Self-loop memory link is not allowed")
        if link.weight <= 0:
            raise ValueError("MemoryLink weight must be positive")

        link_id = link.id or str(uuid.uuid4())
        entity_id = link.entity_id or ""
        created_iso = _iso(link.created_at)

        async with self._get_async_lock():
            with self._tx() as conn:
                row = conn.execute(
                    """
                    INSERT INTO memory_links (
                        id, tenant_id, space_id, from_memory_id, to_memory_id,
                        link_type, entity_id, weight, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (
                        tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id
                    )
                    DO UPDATE SET weight = MAX(memory_links.weight, excluded.weight)
                    RETURNING *
                    """,
                    (
                        link_id,
                        ctx.tenant_id,
                        link.space_id,
                        link.from_memory_id,
                        link.to_memory_id,
                        link.link_type.value,
                        entity_id,
                        float(link.weight),
                        created_iso,
                    ),
                ).fetchone()
                assert row is not None
                return _row_to_link(row)

    async def find_recent_memories_for_entity(
        self,
        ctx: RequestContext,
        space_id: str,
        entity_id: str,
        *,
        exclude_memory_id: str | None = None,
        limit: int = 5,
    ) -> list[str]:
        if limit <= 0 or not entity_id:
            return []

        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        mem_acl_sql, mem_acl_params = _memory_graph_acl_clause(ctx, write=False)

        with self._read_conn() as conn:
            ent_row = conn.execute(
                f"""
                SELECT e.*
                FROM entities e
                WHERE e.tenant_id = ? AND e.space_id = ? AND e.id = ?
                  AND {entity_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, entity_id, *entity_acl_params],
            ).fetchone()
            if ent_row is None:
                return []

            entity = _row_to_entity(ent_row)
            clauses = [
                "m.tenant_id = ?",
                "m.space_id = ?",
                "m.status = 'active'",
                "m.valid_to IS NULL",
                mem_acl_sql,
                "m.visibility = ?",
            ]
            params: list[Any] = [
                ctx.tenant_id,
                space_id,
                *mem_acl_params,
                entity.visibility.value,
            ]

            restricted_bucket: str | None = None
            if entity.visibility == Visibility.PRIVATE:
                clauses.append("m.user_id = ?")
                params.append(entity.user_id)
            elif entity.visibility == Visibility.AGENT:
                clauses.append("m.agent_id = ?")
                params.append(entity.agent_id)
            elif entity.visibility == Visibility.RESTRICTED:
                restricted_bucket = (
                    entity.owner_scope[4:]
                    if entity.owner_scope.startswith("uri:")
                    else normalize_restricted_uri_bucket(entity.uri_path)
                )
                uri_sql, uri_params = _sqlite_param_uri_prefix_clause(
                    "m.uri_path", restricted_bucket
                )
                clauses.append(uri_sql)
                params.extend(uri_params)

            clauses.append(
                """(
                    EXISTS (
                        SELECT 1 FROM memory_links l
                        WHERE l.tenant_id = m.tenant_id
                          AND l.space_id = m.space_id
                          AND l.entity_id = ?
                          AND (l.from_memory_id = m.id OR l.to_memory_id = m.id)
                    )
                    OR (
                        json_valid(m.attrs_json)
                        AND json_type(m.attrs_json, '$.entity_ids') = 'array'
                        AND EXISTS (
                            SELECT 1 FROM json_each(m.attrs_json, '$.entity_ids') je
                            WHERE je.value = ?
                        )
                    )
                )"""
            )
            params.extend([entity_id, entity_id])

            if exclude_memory_id:
                clauses.append("m.id != ?")
                params.append(exclude_memory_id)

            where_sql = " AND ".join(clauses)
            if restricted_bucket is None:
                rows = conn.execute(
                    f"""
                    SELECT m.id
                    FROM memory_items m
                    WHERE {where_sql}
                    ORDER BY m.recorded_at DESC, m.id DESC
                    LIMIT ?
                    """,
                    [*params, limit],
                ).fetchall()
                return [str(r["id"]) for r in rows]

            rows = conn.execute(
                f"""
                SELECT m.id, m.uri_path
                FROM memory_items m
                WHERE {where_sql}
                ORDER BY m.recorded_at DESC, m.id DESC
                """,
                params,
            ).fetchall()
            matched_ids: list[str] = []
            for r in rows:
                if normalize_restricted_uri_bucket(r["uri_path"]) == restricted_bucket:
                    matched_ids.append(str(r["id"]))
                    if len(matched_ids) >= limit:
                        break
            return matched_ids

    def _expand_graph_neighbors_in_conn(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        space_id: str,
        seed_memory_ids: list[str],
        *,
        hops: int,
        as_of: datetime | None,
        uri_prefix: str | None,
        filters: RecallFilters | None,
        limit: int,
        seeds_prevalidated: bool = False,
    ) -> list[tuple[MemoryItem, int, float]]:
        unique_seeds = list(dict.fromkeys(mid for mid in seed_memory_ids if mid))
        if hops == 0 or limit <= 0 or not unique_seeds or recall_filters_are_empty(filters):
            return []

        temp_sql, temp_params = _temporal_clause(as_of)
        acl_sql, acl_params = _memory_graph_acl_clause(ctx, write=False)
        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        link_entity_guard_sql = f"""(
            l.entity_id = ''
            OR EXISTS (
                SELECT 1 FROM entities e
                WHERE e.id = l.entity_id
                  AND e.tenant_id = l.tenant_id
                  AND e.space_id = l.space_id
                  AND {entity_acl_sql}
            )
        )"""

        if seeds_prevalidated:
            authorized_seed_ids = unique_seeds
        else:
            seed_ph = ",".join("?" for _ in unique_seeds)
            seed_rows = conn.execute(
                f"""
                SELECT m.id
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ?
                  AND m.id IN ({seed_ph})
                  AND {temp_sql}
                  AND {acl_sql}
                """,
                [ctx.tenant_id, space_id, *unique_seeds, *temp_params, *acl_params],
            ).fetchall()
            authorized_seed_ids = [str(r["id"]) for r in seed_rows]
            if not authorized_seed_ids:
                return []

        filter_clauses, filter_params = build_recall_filter_sql(filters, pg=False)
        base_clauses = [
            "m.tenant_id = ?",
            "m.space_id = ?",
            temp_sql,
            acl_sql,
            *filter_clauses,
        ]
        base_params: list[Any] = [
            ctx.tenant_id,
            space_id,
            *temp_params,
            *acl_params,
            *filter_params,
        ]
        if uri_prefix:
            uri_sql, uri_params = _sqlite_param_uri_prefix_clause("m.uri_path", uri_prefix)
            base_clauses.append(uri_sql)
            base_params.extend(uri_params)

        def _fetch_hop(
            frontier_ids: list[str], exclude_ids: set[str]
        ) -> list[sqlite3.Row]:
            frontier_ph = ",".join("?" for _ in frontier_ids)
            sorted_excludes = sorted(exclude_ids)
            excl_ph = ",".join("?" for _ in sorted_excludes)
            where_sql = " AND ".join([*base_clauses, f"m.id NOT IN ({excl_ph})"])
            return conn.execute(
                f"""
                WITH hop_edges AS (
                    SELECT l.from_memory_id AS _parent_id,
                           l.to_memory_id AS _neighbor_id,
                           l.weight AS _edge_weight
                    FROM memory_links l
                    WHERE l.tenant_id = ? AND l.space_id = ?
                      AND l.from_memory_id IN ({frontier_ph})
                      AND {link_entity_guard_sql}
                    UNION ALL
                    SELECT l.to_memory_id AS _parent_id,
                           l.from_memory_id AS _neighbor_id,
                           l.weight AS _edge_weight
                    FROM memory_links l
                    WHERE l.tenant_id = ? AND l.space_id = ?
                      AND l.to_memory_id IN ({frontier_ph})
                      AND {link_entity_guard_sql}
                )
                SELECT m.*, he._parent_id, he._edge_weight
                FROM hop_edges he
                JOIN memory_items m ON m.id = he._neighbor_id
                WHERE {where_sql}
                """,
                [
                    ctx.tenant_id,
                    space_id,
                    *frontier_ids,
                    *entity_acl_params,
                    ctx.tenant_id,
                    space_id,
                    *frontier_ids,
                    *entity_acl_params,
                    *base_params,
                    *sorted_excludes,
                ],
            ).fetchall()

        excluded: set[str] = set(unique_seeds)
        hop1_rows = _fetch_hop(authorized_seed_ids, excluded)
        rows_by_id: dict[str, sqlite3.Row] = {}
        hop1_weights: dict[str, float] = {}
        for r in hop1_rows:
            mid = str(r["id"])
            w = float(r["_edge_weight"])
            if mid not in hop1_weights or w > hop1_weights[mid]:
                hop1_weights[mid] = w
                rows_by_id[mid] = r

        hop2_weights: dict[str, float] = {}
        if hops == 2 and hop1_weights:
            hop1_ids = sorted(hop1_weights.keys())
            excluded_hop2 = excluded | set(hop1_ids)
            hop2_rows = _fetch_hop(hop1_ids, excluded_hop2)
            for r in hop2_rows:
                mid = str(r["id"])
                parent_w = hop1_weights[str(r["_parent_id"])]
                eff_w = min(parent_w, float(r["_edge_weight"]))
                if mid not in hop2_weights or eff_w > hop2_weights[mid]:
                    hop2_weights[mid] = eff_w
                    rows_by_id[mid] = r

        candidates: list[tuple[str, int, float]] = [
            *((mid, 1, w) for mid, w in hop1_weights.items()),
            *((mid, 2, w) for mid, w in hop2_weights.items()),
        ]
        if not candidates:
            return []

        candidates.sort(
            key=lambda entry: (
                entry[1],
                -entry[2],
                -_dt_us(_parse_dt(rows_by_id[entry[0]]["recorded_at"]) or utc_now()),
                entry[0],
            )
        )
        top_candidates = candidates[:limit]
        ordered_rows = [rows_by_id[mid] for mid, _, _ in top_candidates]
        hydrated = self._hydrate_items(conn, ctx.tenant_id, ordered_rows)
        return [
            (item, hop_dist, weight)
            for item, (_, hop_dist, weight) in zip(hydrated, top_candidates, strict=True)
        ]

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
        if hops == 0 or limit <= 0 or not seed_memory_ids or recall_filters_are_empty(filters):
            return []
        with self._read_conn() as conn:
            return self._expand_graph_neighbors_in_conn(
                conn,
                ctx,
                space_id,
                seed_memory_ids,
                hops=hops,
                as_of=as_of,
                uri_prefix=uri_prefix,
                filters=filters,
                limit=limit,
                seeds_prevalidated=False,
            )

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

        entity_acl_sql, entity_acl_params = _entity_acl_clause(ctx, write=False)
        mem_acl_sql, mem_acl_params = _memory_graph_acl_clause(ctx, write=False)
        temp_sql, temp_params = _temporal_clause(as_of)

        with self._read_conn() as conn:
            entities_by_id: dict[str, EntityRecord] = {}
            seed_rows: list[sqlite3.Row] = []

            if entity_name is not None:
                canonical = normalize_entity_name(entity_name)
                if not canonical:
                    return [], [], []
                ent_rows = conn.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = ? AND e.space_id = ?
                      AND e.canonical_name = ?
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    LIMIT ?
                    """,
                    [ctx.tenant_id, space_id, canonical, *entity_acl_params, limit],
                ).fetchall()
                if not ent_rows:
                    return [], [], []
                for er in ent_rows:
                    ent = _row_to_entity(er)
                    entities_by_id[ent.id] = ent
                matched_entity_ids = list(entities_by_id.keys())
                ent_ph = ",".join("?" for _ in matched_entity_ids)
                mem_clauses = [
                    "m.tenant_id = ?",
                    "m.space_id = ?",
                    temp_sql,
                    mem_acl_sql,
                    f"""(
                        EXISTS (
                            SELECT 1 FROM memory_links l
                            WHERE l.tenant_id = m.tenant_id
                              AND l.space_id = m.space_id
                              AND l.entity_id IN ({ent_ph})
                              AND (l.from_memory_id = m.id OR l.to_memory_id = m.id)
                        )
                        OR (
                            json_valid(m.attrs_json)
                            AND json_type(m.attrs_json, '$.entity_ids') = 'array'
                            AND EXISTS (
                                SELECT 1 FROM json_each(m.attrs_json, '$.entity_ids') je
                                WHERE je.value IN ({ent_ph})
                            )
                        )
                    )""",
                ]
                mem_params: list[Any] = [
                    ctx.tenant_id,
                    space_id,
                    *temp_params,
                    *mem_acl_params,
                    *matched_entity_ids,
                    *matched_entity_ids,
                ]
                if memory_id is not None:
                    mem_clauses.append("m.id = ?")
                    mem_params.append(memory_id)
                seed_rows = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE {" AND ".join(mem_clauses)}
                    ORDER BY m.recorded_at DESC, m.id ASC
                    LIMIT ?
                    """,
                    [*mem_params, limit],
                ).fetchall()
                if memory_id is not None and not seed_rows:
                    return [], [], []
            elif memory_id is not None:
                mem_row = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.tenant_id = ? AND m.space_id = ? AND m.id = ?
                      AND {temp_sql}
                      AND {mem_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, space_id, memory_id, *temp_params, *mem_acl_params],
                ).fetchone()
                if mem_row is None:
                    return [], [], []
                seed_rows = [mem_row]
            else:
                seed_rows = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.tenant_id = ? AND m.space_id = ?
                      AND {temp_sql}
                      AND {mem_acl_sql}
                    ORDER BY m.recorded_at DESC, m.id ASC
                    LIMIT ?
                    """,
                    [ctx.tenant_id, space_id, *temp_params, *mem_acl_params, limit],
                ).fetchall()
                ent_rows = conn.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = ? AND e.space_id = ?
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    LIMIT ?
                    """,
                    [ctx.tenant_id, space_id, *entity_acl_params, limit],
                ).fetchall()
                for er in ent_rows:
                    ent = _row_to_entity(er)
                    entities_by_id[ent.id] = ent

            nodes: list[MemoryItem] = self._hydrate_items(conn, ctx.tenant_id, seed_rows[:limit])
            if hops in (1, 2) and nodes and len(nodes) < limit:
                expanded = self._expand_graph_neighbors_in_conn(
                    conn,
                    ctx,
                    space_id,
                    [n.id for n in nodes],
                    hops=hops,
                    as_of=as_of,
                    uri_prefix=None,
                    filters=None,
                    limit=limit - len(nodes),
                    seeds_prevalidated=True,
                )
                seen_node_ids = {n.id for n in nodes}
                for neighbor_item, _, _ in expanded:
                    if neighbor_item.id not in seen_node_ids:
                        seen_node_ids.add(neighbor_item.id)
                        nodes.append(neighbor_item)

            links: list[MemoryLink] = []
            if nodes:
                node_ids = [n.id for n in nodes]
                node_ph = ",".join("?" for _ in node_ids)
                link_rows = conn.execute(
                    f"""
                    SELECT l.*
                    FROM memory_links l
                    WHERE l.tenant_id = ? AND l.space_id = ?
                      AND l.from_memory_id IN ({node_ph})
                      AND l.to_memory_id IN ({node_ph})
                      AND (
                          l.entity_id = ''
                          OR EXISTS (
                              SELECT 1 FROM entities e
                              WHERE e.id = l.entity_id
                                AND e.tenant_id = l.tenant_id
                                AND e.space_id = l.space_id
                                AND {entity_acl_sql}
                          )
                      )
                    ORDER BY l.weight DESC, l.created_at DESC, l.id ASC
                    """,
                    [ctx.tenant_id, space_id, *node_ids, *node_ids, *entity_acl_params],
                ).fetchall()
                links = [_row_to_link(lr) for lr in link_rows]

            referenced_entity_ids: list[str] = []
            for lnk in links:
                if lnk.entity_id and lnk.entity_id not in entities_by_id:
                    referenced_entity_ids.append(lnk.entity_id)
            for node in nodes:
                raw_eids = node.attrs.get("entity_ids")
                if isinstance(raw_eids, list):
                    for raw_eid in raw_eids:
                        if (
                            isinstance(raw_eid, str)
                            and raw_eid
                            and raw_eid not in entities_by_id
                        ):
                            referenced_entity_ids.append(raw_eid)
            missing_entity_ids = list(dict.fromkeys(referenced_entity_ids))
            if missing_entity_ids and len(entities_by_id) < limit:
                ref_ph = ",".join("?" for _ in missing_entity_ids)
                extra_ent_rows = conn.execute(
                    f"""
                    SELECT e.*
                    FROM entities e
                    WHERE e.tenant_id = ? AND e.space_id = ?
                      AND e.id IN ({ref_ph})
                      AND {entity_acl_sql}
                    ORDER BY e.mention_count DESC, e.updated_at DESC, e.id ASC
                    """,
                    [ctx.tenant_id, space_id, *missing_entity_ids, *entity_acl_params],
                ).fetchall()
                for er in extra_ent_rows:
                    if len(entities_by_id) >= limit:
                        break
                    ent = _row_to_entity(er)
                    entities_by_id.setdefault(ent.id, ent)

            return list(entities_by_id.values())[:limit], links, nodes

    def _assert_restricted_observation_writable(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        space_id: str,
        uri_path: str,
        effective_bucket_scope: str,
    ) -> None:
        if "admin" in ctx.roles:
            return
        uri_match_sql = _sqlite_uri_prefix_match_sql("?")
        obs_ok = conn.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = ? AND a.space_id = ?
              AND a.principal_id = ? AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (ctx.tenant_id, space_id, ctx.user_id, uri_path, uri_path, uri_path),
        ).fetchone()
        if obs_ok is None:
            raise PermissionError("Write ACL denied for restricted observation URI")

        bucket_dir = effective_bucket_scope.removeprefix("uri:")
        bucket_match_sql = _sqlite_entity_uri_prefix_match_sql("?")
        bucket_ok = conn.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = ? AND a.space_id = ?
              AND a.principal_id = ? AND a.permission IN ('write', 'admin')
              AND {bucket_match_sql}
            LIMIT 1
            """,
            (
                ctx.tenant_id,
                space_id,
                ctx.user_id,
                bucket_dir,
                bucket_dir,
                bucket_dir,
                bucket_dir,
                bucket_dir,
            ),
        ).fetchone()
        if bucket_ok is None:
            raise PermissionError("Write ACL denied for restricted observation bucket")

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
        effective_scope = (
            bucket_scope
            if isinstance(bucket_scope, str) and bucket_scope.startswith("uri:")
            else f"uri:{normalize_restricted_uri_bucket(obs_uri)}"
        )
        with self._read_conn() as conn:
            space_row = self._fetch_space_write_row(conn, ctx, space_id)
            is_personal_space = (
                space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value
            ) or (space_row is None and space_id.startswith("personal:"))
            if is_personal_space and not eval_space_write_access(ctx, space_id, space_row):
                raise PermissionError(
                    f"Observation write ACL denied for personal space {space_id!r}"
                )
            self._assert_restricted_observation_writable(
                conn,
                ctx,
                space_id,
                obs_uri,
                effective_scope,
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
            "m.tenant_id = ?",
            "m.space_id = ?",
            "m.layer = 'L1_fact'",
            "m.status = 'active'",
            "m.valid_to IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if visibility is not None:
            clauses.append("m.visibility = ?")
            params.append(Visibility(visibility).value)

        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE {where_sql}
                ORDER BY m.recorded_at DESC, m.id ASC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return self._hydrate_items(conn, ctx.tenant_id, rows)

    async def update_memory_decay_weights(
        self,
        ctx: RequestContext,
        space_id: str,
        weights: dict[str, float],
    ) -> int:
        if not weights:
            return 0
        validated: list[tuple[str, float]] = []
        for memory_id, raw_weight in sorted(weights.items()):
            if not isinstance(memory_id, str) or not memory_id:
                raise ValueError(f"memory_id must be a non-empty string, got {memory_id!r}")
            if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
                raise ValueError(f"Invalid decay_weight for {memory_id!r}: {raw_weight!r}")
            w = float(raw_weight)
            if not math.isfinite(w) or w <= 0.0 or w > 1.0:
                raise ValueError(
                    f"decay_weight must be a finite float in (0.0, 1.0], got {raw_weight!r}"
                )
            validated.append((memory_id, w))

        acl_sql, acl_params = _dream_write_acl_clause(ctx)
        updated_count = 0
        async with self._get_async_lock():
            with self._tx() as conn:
                for memory_id, w in validated:
                    cur = conn.execute(
                        f"""
                        UPDATE memory_items AS m
                        SET attrs_json = json_set(
                            CASE
                                WHEN json_valid(m.attrs_json)
                                  AND json_type(m.attrs_json) = 'object'
                                THEN m.attrs_json
                                ELSE '{{}}'
                            END,
                            '$.decay_weight',
                            ?
                        )
                        WHERE m.id = ?
                          AND m.tenant_id = ?
                          AND m.space_id = ?
                          AND m.status = 'active'
                          AND m.valid_to IS NULL
                          AND {acl_sql}
                        """,
                        [w, memory_id, ctx.tenant_id, space_id, *acl_params],
                    )
                    updated_count += cur.rowcount
        return updated_count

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
            raise PermissionError("Cross-tenant observation commit denied")
        if observation.layer != MemoryLayer.L2_OBSERVATION:
            raise ValueError("commit_dream_observation requires MemoryLayer.L2_OBSERVATION")
        if len(embedding) != self.embedding_dim:
            raise ValueError(
                f"Expected embedding dimension {self.embedding_dim}, got {len(embedding)}"
            )
        if not expected_parent_versions:
            raise ValueError("expected_parent_versions must not be empty")

        expected_versions: dict[str, int] = {}
        for pid, ver in expected_parent_versions.items():
            if not isinstance(pid, str) or not pid:
                raise ValueError(f"Invalid parent memory id: {pid!r}")
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
                raise ValueError(f"Invalid expected parent version for {pid!r}: {ver!r}")
            expected_versions[pid] = ver

        effective_bucket_scope = _dream_observation_bucket_scope(observation)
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
        fts_tokens = observation.fts_tokens or tokenize_for_fts(observation.text)
        content_hash = (
            observation.content_hash
            or hashlib.md5(
                " ".join(observation.text.strip().lower().split()).encode("utf-8")
            ).hexdigest()
        )
        serialized_vec = sqlite_vec.serialize_float32(embedding)
        now_iso = _iso(utc_now())

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, observation.space_id)
                is_personal_space = (
                    space_row is not None and space_row["kind"] == SpaceKind.PERSONAL.value
                ) or (space_row is None and observation.space_id.startswith("personal:"))
                if is_personal_space and not eval_space_write_access(
                    ctx, observation.space_id, space_row
                ):
                    raise PermissionError(
                        f"Observation write ACL denied for personal space {observation.space_id!r}"
                    )

                if observation.visibility == Visibility.TEAM:
                    if not eval_space_write_access(ctx, observation.space_id, space_row):
                        raise PermissionError(
                            f"Observation write ACL denied for team space {observation.space_id!r}"
                        )
                elif observation.visibility == Visibility.RESTRICTED:
                    self._assert_restricted_observation_writable(
                        conn,
                        ctx,
                        observation.space_id,
                        observation.uri_path,
                        effective_bucket_scope,
                    )

                parent_ph = ",".join("?" for _ in parent_ids)
                parent_rows = conn.execute(
                    f"""
                    SELECT id, version, status, valid_to, visibility, user_id, agent_id, uri_path
                    FROM memory_items
                    WHERE tenant_id = ? AND space_id = ? AND id IN ({parent_ph})
                    """,
                    [ctx.tenant_id, observation.space_id, *parent_ids],
                ).fetchall()

                # Check cross-bucket constraint before version check to prevent version probing.
                for prow in parent_rows:
                    p_vis = Visibility(prow["visibility"])
                    p_scope = compute_entity_owner_scope(
                        p_vis,
                        user_id=prow["user_id"],
                        agent_id=prow["agent_id"],
                        uri_path=prow["uri_path"],
                    )
                    if p_vis != observation.visibility or p_scope != effective_bucket_scope:
                        raise PermissionError("Cross-bucket consolidation forbidden")

                if len(parent_rows) != len(expected_parent_versions):
                    return None
                now_utc = utc_now()
                for prow in parent_rows:
                    pid = str(prow["id"])
                    expected_ver = expected_parent_versions[pid]
                    p_valid_to = _parse_dt(prow["valid_to"])
                    if (
                        isinstance(expected_ver, bool)
                        or not isinstance(expected_ver, int)
                        or prow["status"] != MemoryStatus.ACTIVE.value
                        or (p_valid_to is not None and p_valid_to <= now_utc)
                        or int(prow["version"]) != expected_ver
                    ):
                        return None

                if supersede_existing_in_bucket:
                    prior_rows = conn.execute(
                        """
                        SELECT id, status, valid_to, version
                        FROM memory_items
                        WHERE tenant_id = ? AND space_id = ?
                          AND layer = 'L2_observation'
                          AND status = 'active' AND valid_to IS NULL
                          AND visibility = ?
                          AND json_valid(attrs_json)
                          AND json_extract(attrs_json, '$.bucket_scope') = ?
                        """,
                        (
                            ctx.tenant_id,
                            observation.space_id,
                            observation.visibility.value,
                            effective_bucket_scope,
                        ),
                    ).fetchall()
                    for old_row in prior_rows:
                        old_id = str(old_row["id"])
                        old_ver = int(old_row["version"])
                        new_ver = old_ver + 1
                        conn.execute(
                            """
                            UPDATE memory_items
                            SET status = 'invalidated', valid_to = ?, expired_at = ?, version = ?
                            WHERE id = ? AND tenant_id = ?
                            """,
                            (now_iso, now_iso, new_ver, old_id, ctx.tenant_id),
                        )
                        conn.execute(
                            """
                            INSERT INTO memory_revisions (
                                id, tenant_id, memory_id, action, reason, actor_id,
                                before_json, after_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"rev_{uuid.uuid4().hex[:12]}",
                                ctx.tenant_id,
                                old_id,
                                "invalidate",
                                "dream_superseded",
                                ctx.user_id,
                                json.dumps(
                                    {
                                        "status": old_row["status"],
                                        "valid_to": old_row["valid_to"],
                                        "version": old_ver,
                                    },
                                    ensure_ascii=False,
                                ),
                                json.dumps(
                                    {
                                        "status": MemoryStatus.INVALIDATED.value,
                                        "valid_to": now_iso,
                                        "expired_at": now_iso,
                                        "version": new_ver,
                                        "superseded_by": observation.id,
                                    },
                                    ensure_ascii=False,
                                ),
                                now_iso,
                            ),
                        )

                attrs = dict(observation.attrs)
                attrs["bucket_scope"] = effective_bucket_scope
                attrs["parent_memory_ids"] = parent_ids

                conn.execute(
                    """
                    INSERT INTO memory_items (
                        id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                        layer, fact_type, text, summary_l0, content_hash, fts_tokens, attrs_json,
                        valid_from, valid_to, recorded_at, expired_at, mentioned_at,
                        confidence, proof_count, status, extractor_model, prompt_version, version
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        observation.id,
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
                        json.dumps(attrs, ensure_ascii=False),
                        _iso(observation.valid_from),
                        _iso(observation.valid_to),
                        _iso(observation.recorded_at),
                        _iso(observation.expired_at),
                        _iso(observation.mentioned_at),
                        float(observation.confidence),
                        int(observation.proof_count),
                        MemoryStatus.ACTIVE.value,
                        observation.extractor_model,
                        observation.prompt_version,
                        int(observation.version),
                    ),
                )

                conn.execute("DELETE FROM memory_vec WHERE memory_id = ?", (observation.id,))
                conn.execute(
                    """
                    INSERT INTO memory_vec (memory_id, tenant_id, space_id, embedding)
                    VALUES (?, ?, ?, ?)
                    """,
                    (observation.id, ctx.tenant_id, observation.space_id, serialized_vec),
                )

                conn.execute("DELETE FROM memory_fts WHERE memory_id = ?", (observation.id,))
                conn.execute(
                    """
                    INSERT INTO memory_fts (memory_id, tenant_id, space_id, fts_tokens)
                    VALUES (?, ?, ?, ?)
                    """,
                    (observation.id, ctx.tenant_id, observation.space_id, fts_tokens),
                )

                for parent_id, source_id in parent_source_pairs:
                    if not source_id:
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO memory_provenance (
                            tenant_id, memory_id, source_id, parent_memory_id, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            ctx.tenant_id,
                            observation.id,
                            source_id,
                            parent_id or None,
                            now_iso,
                        ),
                    )

                for parent_id in parent_ids:
                    if parent_id == observation.id:
                        continue
                    conn.execute(
                        """
                        INSERT INTO memory_links (
                            id, tenant_id, space_id, from_memory_id, to_memory_id,
                            link_type, entity_id, weight, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, '', 1.0, ?)
                        ON CONFLICT (
                            tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id
                        )
                        DO UPDATE SET weight = MAX(memory_links.weight, excluded.weight)
                        """,
                        (
                            str(uuid.uuid4()),
                            ctx.tenant_id,
                            observation.space_id,
                            observation.id,
                            parent_id,
                            LinkType.RELATED.value,
                            now_iso,
                        ),
                    )

                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    """,
                    (
                        f"rev_{uuid.uuid4().hex[:12]}",
                        ctx.tenant_id,
                        observation.id,
                        "dream_consolidate",
                        "dream_consolidation",
                        ctx.user_id,
                        json.dumps(
                            {
                                "layer": MemoryLayer.L2_OBSERVATION.value,
                                "bucket_scope": effective_bucket_scope,
                                "parent_memory_ids": parent_ids,
                                "status": MemoryStatus.ACTIVE.value,
                                "version": int(observation.version),
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )

                stored = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ? AND tenant_id = ?",
                    (observation.id, ctx.tenant_id),
                ).fetchone()
                assert stored is not None
                return self._hydrate_items(conn, ctx.tenant_id, [stored])[0]

    async def list_active_spaces_for_dream(
        self,
        ctx: RequestContext,
        *,
        limit: int = 100,
    ) -> list[SpaceRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")
        is_admin = 1 if "admin" in ctx.roles else 0
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT sp.*
                FROM spaces sp
                WHERE sp.tenant_id = ?
                  AND (
                      (sp.kind = 'personal' AND sp.owner_id = ?)
                      OR (
                          sp.kind != 'personal' AND (
                              ? = 1
                              OR sp.owner_id = ?
                              OR EXISTS (
                                  SELECT 1 FROM memory_acl a
                                  WHERE a.tenant_id = sp.tenant_id
                                    AND a.space_id = sp.id
                                    AND a.principal_id = ?
                                    AND a.permission IN ('write', 'admin')
                              )
                          )
                      )
                  )
                ORDER BY sp.created_at DESC, sp.id ASC
                LIMIT ?
                """,
                (ctx.tenant_id, ctx.user_id, is_admin, ctx.user_id, ctx.user_id, limit),
            ).fetchall()
            return [_row_to_space(r) for r in rows]

    async def get_active_subject_key(
        self, ctx: RequestContext, subject_id: str
    ) -> SubjectKeyRecord | None:
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM subject_keys
                WHERE tenant_id = ? AND subject_id_hash = ? AND status = 'active'
                ORDER BY key_version DESC, created_at DESC
                LIMIT 1
                """,
                (ctx.tenant_id, subject_hash),
            ).fetchone()
            return _row_to_subject_key(row) if row is not None else None

    async def get_subject_key_by_id(
        self, ctx: RequestContext, key_id: str
    ) -> SubjectKeyRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM subject_keys
                WHERE tenant_id = ? AND id = ?
                LIMIT 1
                """,
                (ctx.tenant_id, key_id),
            ).fetchone()
            return _row_to_subject_key(row) if row is not None else None

    async def create_subject_key(
        self, ctx: RequestContext, key: SubjectKeyRecord
    ) -> SubjectKeyRecord:
        if key.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant subject key creation denied")
        async with self._get_async_lock():
            with self._tx() as conn:
                existing_id = conn.execute(
                    "SELECT tenant_id FROM subject_keys WHERE id = ? LIMIT 1",
                    (key.id,),
                ).fetchone()
                if existing_id is not None:
                    if str(existing_id["tenant_id"]) != ctx.tenant_id:
                        raise PermissionError("Cross-tenant subject key overwrite denied")
                    raise ConflictError(f"Subject key {key.id!r} already exists")
                ver_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(key_version), 0) AS max_ver
                    FROM subject_keys
                    WHERE tenant_id = ? AND subject_id_hash = ?
                    """,
                    (ctx.tenant_id, key.subject_id_hash),
                ).fetchone()
                max_ver = int(ver_row["max_ver"]) if ver_row is not None else 0
                assigned_version = max_ver + 1 if max_ver > 0 else max(1, int(key.key_version))
                conn.execute(
                    """
                    INSERT INTO subject_keys (
                        id, tenant_id, subject_id_hash, key_version,
                        kms_provider, kek_id, wrapped_dek, dek_nonce,
                        status, created_at, destroyed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        _iso(key.created_at),
                        _iso(key.destroyed_at),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM subject_keys WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, key.id),
                ).fetchone()
                assert row is not None
                return _row_to_subject_key(row)

    async def destroy_subject_keys(
        self, ctx: RequestContext, subject_id: str
    ) -> int:
        if not eval_subject_erase_access(ctx, None, subject_id):
            raise PermissionError(
                "Only the subject owner or an authorized tenant admin may destroy subject keys"
            )
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        async with self._get_async_lock():
            with self._tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE subject_keys
                    SET wrapped_dek = '',
                        dek_nonce = '',
                        status = 'destroyed',
                        destroyed_at = COALESCE(destroyed_at, ?)
                    WHERE tenant_id = ? AND subject_id_hash = ?
                      AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                    """,
                    (_iso(utc_now()), ctx.tenant_id, subject_hash),
                )
                return max(0, int(cur.rowcount))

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
        with self._read_conn() as conn:
            space_row = conn.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, space_id),
            ).fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"Archive access denied for space {space_id!r}")

            params: list[Any] = [ctx.tenant_id, space_id]
            age_clause = ""
            if older_than_days > 0:
                cutoff_iso = _iso(utc_now() - timedelta(days=older_than_days))
                if include_offloaded:
                    age_clause = """
                      AND (
                          s.created_at <= ?
                          OR LOWER(TRIM(s.kind)) = 'tool_log'
                          OR (
                              json_valid(s.metadata_json)
                              AND (
                                  json_type(s.metadata_json, '$.offloaded') = 'true'
                                  OR json_extract(s.metadata_json, '$.offloaded') = 1
                              )
                          )
                      )
                    """
                else:
                    age_clause = " AND s.created_at <= ?"
                params.append(cutoff_iso)
            params.append(limit)
            rows = conn.execute(
                f"""
                SELECT s.*
                FROM memory_sources s
                WHERE s.tenant_id = ?
                  AND s.space_id = ?
                  AND s.extract_status = 'done'
                  AND s.deleted_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM cold_archive_blobs b
                      WHERE b.tenant_id = s.tenant_id
                        AND b.source_id = s.id
                  ){age_clause}
                ORDER BY s.created_at ASC, s.id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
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
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, blob.space_id),
                ).fetchone()
                if not eval_acl_manage_access(ctx, blob.space_id, space_row):
                    raise PermissionError(f"Archive write denied for space {blob.space_id!r}")

                src_row = conn.execute(
                    """
                    SELECT id, subject_id, metadata_json
                    FROM memory_sources
                    WHERE tenant_id = ? AND space_id = ? AND id = ? AND deleted_at IS NULL
                    LIMIT 1
                    """,
                    (ctx.tenant_id, blob.space_id, blob.source_id),
                ).fetchone()
                if src_row is None:
                    return False
                if str(src_row["subject_id"]) != blob.subject_id:
                    raise InvalidInputError(
                        "ColdArchiveBlob subject_id does not match memory_sources.subject_id"
                    )

                if new_subject_key is not None:
                    existing_id = conn.execute(
                        "SELECT tenant_id FROM subject_keys WHERE id = ? LIMIT 1",
                        (new_subject_key.id,),
                    ).fetchone()
                    if existing_id is not None:
                        if str(existing_id["tenant_id"]) != ctx.tenant_id:
                            raise PermissionError("Cross-tenant subject key overwrite denied")
                        raise ConflictError(f"Subject key {new_subject_key.id!r} already exists")
                    ver_row = conn.execute(
                        """
                        SELECT COALESCE(MAX(key_version), 0) AS max_ver
                        FROM subject_keys
                        WHERE tenant_id = ? AND subject_id_hash = ?
                        """,
                        (ctx.tenant_id, new_subject_key.subject_id_hash),
                    ).fetchone()
                    max_ver = int(ver_row["max_ver"]) if ver_row is not None else 0
                    assigned_version = (
                        max_ver + 1 if max_ver > 0 else max(1, int(new_subject_key.key_version))
                    )
                    conn.execute(
                        """
                        INSERT INTO subject_keys (
                            id, tenant_id, subject_id_hash, key_version,
                            kms_provider, kek_id, wrapped_dek, dek_nonce,
                            status, created_at, destroyed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            _iso(new_subject_key.created_at),
                            _iso(new_subject_key.destroyed_at),
                        ),
                    )

                conn.execute(
                    """
                    INSERT INTO cold_archive_blobs (
                        source_id, tenant_id, space_id, subject_id, object_key,
                        archive_uri, key_id, ciphertext_sha256, plaintext_sha256,
                        plaintext_bytes, ciphertext_bytes, archived_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (source_id) DO UPDATE SET
                        object_key = excluded.object_key,
                        archive_uri = excluded.archive_uri,
                        key_id = excluded.key_id,
                        ciphertext_sha256 = excluded.ciphertext_sha256,
                        plaintext_sha256 = excluded.plaintext_sha256,
                        plaintext_bytes = excluded.plaintext_bytes,
                        ciphertext_bytes = excluded.ciphertext_bytes,
                        archived_at = excluded.archived_at
                    WHERE cold_archive_blobs.tenant_id = excluded.tenant_id
                      AND cold_archive_blobs.space_id = excluded.space_id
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
                        _iso(blob.archived_at),
                    ),
                )
                raw_meta = json.loads(src_row["metadata_json"]) if src_row["metadata_json"] else {}
                merged_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                merged_meta.update(
                    {
                        "archived": True,
                        "archive_uri": blob.archive_uri,
                        "archive_key_id": blob.key_id,
                    }
                )
                conn.execute(
                    """
                    UPDATE memory_sources
                    SET content = ?, metadata_json = ?
                    WHERE tenant_id = ? AND space_id = ? AND id = ? AND deleted_at IS NULL
                    """,
                    (
                        placeholder,
                        json.dumps(merged_meta, ensure_ascii=False),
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
        placeholders = ",".join("?" for _ in unique_ids)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM cold_archive_blobs
                WHERE tenant_id = ? AND source_id IN ({placeholders})
                """,
                [ctx.tenant_id, *unique_ids],
            ).fetchall()
            return {str(r["source_id"]): _row_to_cold_archive_blob(r) for r in rows}

    async def list_subject_archive_blobs(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[ColdArchiveBlob]:
        with self._read_conn() as conn:
            space_row = (
                conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, space_id),
                ).fetchone()
                if space_id is not None
                else None
            )
            if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                return []
            exclude_personal = space_id is None and ctx.user_id != subject_id
            blobs_filter = build_erase_space_filter(
                "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=False
            )
            params: list[Any] = (
                [ctx.tenant_id, subject_id, space_id]
                if space_id is not None
                else [ctx.tenant_id, subject_id]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM cold_archive_blobs
                WHERE tenant_id = ? AND subject_id = ?{blobs_filter}
                ORDER BY archived_at ASC, source_id ASC
                """,
                params,
            ).fetchall()
            return [_row_to_cold_archive_blob(r) for r in rows]

    def _scan_subject_erasure_counts(
        self,
        conn: sqlite3.Connection,
        ctx: RequestContext,
        space_id: str | None,
        subject_id: str,
        *,
        include_orphans: bool,
    ) -> dict[str, int]:
        space_row = (
            conn.execute(
                "SELECT kind, owner_id FROM spaces "
                "WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, space_id),
            ).fetchone()
            if space_id is not None
            else None
        )
        if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
            raise PermissionError(
                "Only the subject owner or an authorized tenant admin "
                "may inspect subject erasure scope"
            )
        exclude_personal = space_id is None and ctx.user_id != subject_id
        sources_filter = build_erase_space_filter(
            "memory_sources", space_id, exclude_personal=exclude_personal, pg=False
        )
        profiles_filter = build_erase_space_filter(
            "user_profiles", space_id, exclude_personal=exclude_personal, pg=False
        )
        slots_filter = build_erase_space_filter(
            "memory_slots", space_id, exclude_personal=exclude_personal, pg=False
        )
        reviews_filter = build_erase_space_filter(
            "review_queue", space_id, exclude_personal=exclude_personal, pg=False
        )
        links_filter = build_erase_space_filter(
            "memory_links", space_id, exclude_personal=exclude_personal, pg=False
        )
        entities_filter = build_erase_space_filter(
            "entities", space_id, exclude_personal=exclude_personal, pg=False
        )
        blobs_filter = build_erase_space_filter(
            "cold_archive_blobs", space_id, exclude_personal=exclude_personal, pg=False
        )
        resources_filter = build_erase_space_filter(
            "memory_resources", space_id, exclude_personal=exclude_personal, pg=False
        )
        chunks_filter = build_erase_space_filter(
            "resource_chunks", space_id, exclude_personal=exclude_personal, pg=False
        )
        tags_filter = build_erase_space_filter(
            "memory_tags", space_id, exclude_personal=exclude_personal, pg=False
        )
        subject_params: list[Any] = (
            [ctx.tenant_id, subject_id, space_id]
            if space_id is not None
            else [ctx.tenant_id, subject_id]
        )
        space_scope_params: list[Any] = (
            [ctx.tenant_id, space_id] if space_id is not None else [ctx.tenant_id]
        )

        erased_memory_ids, own_memory_set = self._collect_subject_erasure_memory_ids(
            conn,
            ctx.tenant_id,
            space_id,
            subject_id,
            exclude_personal=exclude_personal,
        )
        items_count = len(erased_memory_ids)
        derived_obs_count = len(erased_memory_ids) - len(own_memory_set)

        if erased_memory_ids:
            mem_ph = ",".join("?" for _ in erased_memory_ids)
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
            prov_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_provenance
                WHERE tenant_id = ?
                  AND (
                      memory_id IN ({mem_ph})
                      OR parent_memory_id IN ({mem_ph})
                      OR source_id IN (
                          SELECT id FROM memory_sources
                          WHERE tenant_id = ? AND subject_id = ?{sources_filter}
                      ){prov_orphan}
                  )
                """,
                [ctx.tenant_id, *erased_memory_ids, *erased_memory_ids, *subject_params],
            ).fetchone()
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
            rev_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_revisions
                WHERE tenant_id = ?
                  AND (
                      memory_id IN ({mem_ph})
                      OR memory_id IN (
                          SELECT id FROM memory_slots
                          WHERE tenant_id = ? AND subject_id = ?{slots_filter}
                      ){rev_orphan}
                  )
                """,
                [ctx.tenant_id, *erased_memory_ids, *subject_params],
            ).fetchone()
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
            links_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_links
                WHERE tenant_id = ?{links_filter}
                  AND (
                      from_memory_id IN ({mem_ph})
                      OR to_memory_id IN ({mem_ph})
                      OR entity_id IN (
                          SELECT id FROM entities
                          WHERE tenant_id = ? AND visibility = 'private'
                            AND user_id = ?{entities_filter}
                      ){link_orphan}
                  )
                """,
                [*space_scope_params, *erased_memory_ids, *erased_memory_ids, *subject_params],
            ).fetchone()
            entities_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM entities
                WHERE tenant_id = ?{entities_filter}
                  AND (
                      (visibility = 'private' AND user_id = ?)
                      OR (
                          user_id = ?
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_links l
                              WHERE l.tenant_id = entities.tenant_id
                                AND l.space_id = entities.space_id
                                AND l.entity_id = entities.id
                                AND l.from_memory_id NOT IN ({mem_ph})
                                AND l.to_memory_id NOT IN ({mem_ph})
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_items m
                              WHERE m.tenant_id = entities.tenant_id
                                AND m.space_id = entities.space_id
                                AND m.id NOT IN ({mem_ph})
                                AND json_valid(m.attrs_json)
                                AND json_type(m.attrs_json, '$.entity_ids') = 'array'
                                AND EXISTS (
                                    SELECT 1
                                    FROM json_each(m.attrs_json, '$.entity_ids') je
                                    WHERE je.value = entities.id
                                )
                          )
                      )
                  )
                """,
                [
                    *space_scope_params,
                    subject_id,
                    subject_id,
                    *erased_memory_ids,
                    *erased_memory_ids,
                    *erased_memory_ids,
                ],
            ).fetchone()
        else:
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
            prov_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_provenance
                WHERE tenant_id = ?
                  AND (
                      source_id IN (
                          SELECT id FROM memory_sources
                          WHERE tenant_id = ? AND subject_id = ?{sources_filter}
                      ){prov_orphan}
                  )
                """,
                [ctx.tenant_id, *subject_params],
            ).fetchone()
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
            rev_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_revisions
                WHERE tenant_id = ?
                  AND (
                      memory_id IN (
                          SELECT id FROM memory_slots
                          WHERE tenant_id = ? AND subject_id = ?{slots_filter}
                      ){rev_orphan}
                  )
                """,
                [ctx.tenant_id, *subject_params],
            ).fetchone()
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
            links_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_links
                WHERE tenant_id = ?{links_filter}
                  AND (
                      entity_id IN (
                          SELECT id FROM entities
                          WHERE tenant_id = ? AND visibility = 'private'
                            AND user_id = ?{entities_filter}
                      ){link_orphan}
                  )
                """,
                [*space_scope_params, *subject_params],
            ).fetchone()
            entities_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM entities
                WHERE tenant_id = ?{entities_filter}
                  AND (
                      (visibility = 'private' AND user_id = ?)
                      OR (
                          user_id = ?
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
                                AND json_valid(m.attrs_json)
                                AND json_type(m.attrs_json, '$.entity_ids') = 'array'
                                AND EXISTS (
                                    SELECT 1
                                    FROM json_each(m.attrs_json, '$.entity_ids') je
                                    WHERE je.value = entities.id
                                )
                          )
                      )
                  )
                """,
                [*space_scope_params, subject_id, subject_id],
            ).fetchone()

        blobs_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM cold_archive_blobs
            WHERE tenant_id = ? AND subject_id = ?{blobs_filter}
            """,
            subject_params,
        ).fetchone()
        sources_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_sources
            WHERE tenant_id = ? AND subject_id = ?{sources_filter}
            """,
            subject_params,
        ).fetchone()
        profiles_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM user_profiles
            WHERE tenant_id = ? AND subject_id = ?{profiles_filter}
            """,
            subject_params,
        ).fetchone()
        slots_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_slots
            WHERE tenant_id = ? AND subject_id = ?{slots_filter}
            """,
            subject_params,
        ).fetchone()
        reviews_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM review_queue
            WHERE tenant_id = ? AND subject_id = ?{reviews_filter}
            """,
            subject_params,
        ).fetchone()
        resources_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM memory_resources
            WHERE tenant_id = ? AND subject_id = ?{resources_filter}
            """,
            subject_params,
        ).fetchone()
        chunks_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM resource_chunks
            WHERE tenant_id = ?{chunks_filter}
              AND (
                  subject_id = ?
                  OR resource_id IN (
                      SELECT id FROM memory_resources
                      WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                  )
              )
            """,
            [*space_scope_params, subject_id, *subject_params],
        ).fetchone()
        if erased_memory_ids:
            tag_mem_ph = ",".join("?" for _ in erased_memory_ids)
            tags_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_tags
                WHERE tenant_id = ?{tags_filter}
                  AND (
                      subject_id = ?
                      OR (target_kind = 'memory' AND target_id IN ({tag_mem_ph}))
                      OR (
                          target_kind = 'resource'
                          AND target_id IN (
                              SELECT id FROM memory_resources
                              WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                          )
                      )
                  )
                """,
                [*space_scope_params, subject_id, *erased_memory_ids, *subject_params],
            ).fetchone()
        else:
            tags_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM memory_tags
                WHERE tenant_id = ?{tags_filter}
                  AND (
                      subject_id = ?
                      OR (
                          target_kind = 'resource'
                          AND target_id IN (
                              SELECT id FROM memory_resources
                              WHERE tenant_id = ? AND subject_id = ?{resources_filter}
                          )
                      )
                  )
                """,
                [*space_scope_params, subject_id, *subject_params],
            ).fetchone()

        mm_filter = build_erase_space_filter(
            "mental_models", space_id, exclude_personal=exclude_personal, pg=False
        )
        aliases_filter = build_erase_space_filter(
            "entity_aliases", space_id, exclude_personal=exclude_personal, pg=False
        )
        mm_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM mental_models
            WHERE tenant_id = ? AND user_id = ?{mm_filter}
            """,
            subject_params,
        ).fetchone()
        aliases_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM entity_aliases
            WHERE tenant_id = ?{aliases_filter}
              AND (
                  user_id = ?
                  OR NOT EXISTS (
                      SELECT 1 FROM entities e
                      WHERE e.tenant_id = entity_aliases.tenant_id
                        AND e.id = entity_aliases.entity_id
                  )
              )
            """,
            [*space_scope_params, subject_id],
        ).fetchone()

        scoped_keys_filter = build_erase_space_filter(
            "scoped_api_keys", space_id, exclude_personal=exclude_personal, pg=False
        )
        scoped_keys_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM scoped_api_keys
            WHERE tenant_id = ? AND created_by = ?{scoped_keys_filter}
            """,
            subject_params,
        ).fetchone()

        attachments_filter = build_erase_space_filter(
            "memory_attachments", space_id, exclude_personal=exclude_personal, pg=False
        )
        attachments_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS cnt,
                COALESCE(
                    SUM(
                        CASE
                            WHEN encrypted != 0 AND status = 'active' AND deleted_at IS NULL
                            THEN 1
                            ELSE 0
                        END
                    ),
                    0
                ) AS enc_cnt
            FROM memory_attachments
            WHERE tenant_id = ? AND subject_id = ?{attachments_filter}
            """,
            subject_params,
        ).fetchone()
        attachments_count = int(attachments_row["cnt"]) if attachments_row is not None else 0
        in_scope_enc_attachments = (
            int(attachments_row["enc_cnt"] or 0) if attachments_row is not None else 0
        )

        cursors_filter = build_erase_space_filter(
            "sync_cursors", space_id, exclude_personal=exclude_personal, pg=False
        )
        connectors_filter = build_erase_space_filter(
            "sync_connectors", space_id, exclude_personal=exclude_personal, pg=False
        )
        cursors_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM sync_cursors
            WHERE tenant_id = ?{cursors_filter}
              AND (
                  subject_id = ?
                  OR connector_id IN (
                      SELECT id FROM sync_connectors
                      WHERE tenant_id = ? AND subject_id = ?{connectors_filter}
                  )
              )
            """,
            [*space_scope_params, subject_id, *subject_params],
        ).fetchone()
        connectors_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM sync_connectors
            WHERE tenant_id = ? AND subject_id = ?{connectors_filter}
            """,
            subject_params,
        ).fetchone()

        archive_blobs_count = int(blobs_row["cnt"]) if blobs_row is not None else 0
        total_blobs_row = conn.execute(
            """
            SELECT (
                (
                    SELECT COUNT(*) FROM cold_archive_blobs
                    WHERE tenant_id = ? AND subject_id = ?
                ) + (
                    SELECT COUNT(*) FROM memory_attachments
                    WHERE tenant_id = ? AND subject_id = ?
                      AND encrypted != 0 AND status = 'active' AND deleted_at IS NULL
                )
            ) AS cnt
            """,
            (ctx.tenant_id, subject_id, ctx.tenant_id, subject_id),
        ).fetchone()
        total_subject_blobs = int(total_blobs_row["cnt"]) if total_blobs_row is not None else 0
        out_of_scope_blobs = max(
            0, total_subject_blobs - (archive_blobs_count + in_scope_enc_attachments)
        )
        active_keys_count = 0
        if out_of_scope_blobs == 0:
            subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
            keys_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM subject_keys
                WHERE tenant_id = ? AND subject_id_hash = ?
                  AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')
                """,
                (ctx.tenant_id, subject_hash),
            ).fetchone()
            active_keys_count = int(keys_row["cnt"]) if keys_row is not None else 0

        counts: dict[str, int] = {
            "items": items_count,
            "derived_observations": derived_obs_count,
            "sources": int(sources_row["cnt"]) if sources_row is not None else 0,
            "profiles": int(profiles_row["cnt"]) if profiles_row is not None else 0,
            "provenance": int(prov_row["cnt"]) if prov_row is not None else 0,
            "revisions": int(rev_row["cnt"]) if rev_row is not None else 0,
            "slots": int(slots_row["cnt"]) if slots_row is not None else 0,
            "reviews": int(reviews_row["cnt"]) if reviews_row is not None else 0,
            "memory_links": int(links_row["cnt"]) if links_row is not None else 0,
            "entities": int(entities_row["cnt"]) if entities_row is not None else 0,
            "archive_blobs": archive_blobs_count,
            "memory_resources": int(resources_row["cnt"]) if resources_row is not None else 0,
            "resource_chunks": int(chunks_row["cnt"]) if chunks_row is not None else 0,
            "memory_tags": int(tags_row["cnt"]) if tags_row is not None else 0,
            "mental_models": int(mm_row["cnt"]) if mm_row is not None else 0,
            "entity_aliases": int(aliases_row["cnt"]) if aliases_row is not None else 0,
            "scoped_api_keys": int(scoped_keys_row["cnt"]) if scoped_keys_row is not None else 0,
            "memory_attachments": attachments_count,
            "sync_cursors": int(cursors_row["cnt"]) if cursors_row is not None else 0,
            "sync_connectors": int(connectors_row["cnt"]) if connectors_row is not None else 0,
        }
        if include_orphans:
            vec_filter = build_erase_space_filter(
                "memory_vec", space_id, exclude_personal=exclude_personal, pg=False
            )
            fts_filter = build_erase_space_filter(
                "memory_fts", space_id, exclude_personal=exclude_personal, pg=False
            )
            rvec_filter = build_erase_space_filter(
                "resource_chunks_vec", space_id, exclude_personal=exclude_personal, pg=False
            )
            rfts_filter = build_erase_space_filter(
                "resource_chunks_fts", space_id, exclude_personal=exclude_personal, pg=False
            )
            if erased_memory_ids:
                mem_ph = ",".join("?" for _ in erased_memory_ids)
                vec_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM memory_vec
                    WHERE tenant_id = ?{vec_filter}
                      AND (
                          memory_id IN ({mem_ph})
                          OR NOT EXISTS (
                              SELECT 1 FROM memory_items mi
                              WHERE mi.tenant_id = memory_vec.tenant_id
                                AND mi.id = memory_vec.memory_id
                          )
                      )
                    """,
                    [*space_scope_params, *erased_memory_ids],
                ).fetchone()
                fts_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM memory_fts
                    WHERE tenant_id = ?{fts_filter}
                      AND (
                          memory_id IN ({mem_ph})
                          OR NOT EXISTS (
                              SELECT 1 FROM memory_items mi
                              WHERE mi.tenant_id = memory_fts.tenant_id
                                AND mi.id = memory_fts.memory_id
                          )
                      )
                    """,
                    [*space_scope_params, *erased_memory_ids],
                ).fetchone()
            else:
                vec_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM memory_vec
                    WHERE tenant_id = ?{vec_filter}
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_items mi
                          WHERE mi.tenant_id = memory_vec.tenant_id
                            AND mi.id = memory_vec.memory_id
                      )
                    """,
                    space_scope_params,
                ).fetchone()
                fts_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM memory_fts
                    WHERE tenant_id = ?{fts_filter}
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_items mi
                          WHERE mi.tenant_id = memory_fts.tenant_id
                            AND mi.id = memory_fts.memory_id
                      )
                    """,
                    space_scope_params,
                ).fetchone()
            rvec_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM resource_chunks_vec
                WHERE tenant_id = ?{rvec_filter}
                  AND NOT EXISTS (
                      SELECT 1 FROM resource_chunks rc
                      WHERE rc.tenant_id = resource_chunks_vec.tenant_id
                        AND rc.id = resource_chunks_vec.chunk_id
                  )
                """,
                space_scope_params,
            ).fetchone()
            rfts_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM resource_chunks_fts
                WHERE tenant_id = ?{rfts_filter}
                  AND NOT EXISTS (
                      SELECT 1 FROM resource_chunks rc
                      WHERE rc.tenant_id = resource_chunks_fts.tenant_id
                        AND rc.id = resource_chunks_fts.chunk_id
                  )
                """,
                space_scope_params,
            ).fetchone()
            counts["active_subject_keys"] = active_keys_count
            counts["memory_vec"] = int(vec_row["cnt"]) if vec_row is not None else 0
            counts["memory_fts"] = int(fts_row["cnt"]) if fts_row is not None else 0
            counts["resource_chunks_vec"] = int(rvec_row["cnt"]) if rvec_row is not None else 0
            counts["resource_chunks_fts"] = int(rfts_row["cnt"]) if rfts_row is not None else 0
        else:
            counts["active_keys"] = active_keys_count
        return counts

    async def preview_subject_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        with self._read_tx() as conn:
            return self._scan_subject_erasure_counts(
                conn, ctx, space_id, subject_id, include_orphans=False
            )

    async def verify_subject_erasure_residue(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        with self._read_tx() as conn:
            return self._scan_subject_erasure_counts(
                conn, ctx, space_id, subject_id, include_orphans=True
            )

    async def list_active_subject_key_ids(
        self, ctx: RequestContext, subject_id: str
    ) -> list[str]:
        subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id FROM subject_keys
                WHERE tenant_id = ? AND subject_id_hash = ? AND status = 'active'
                ORDER BY key_version ASC, created_at ASC, id ASC
                """,
                (ctx.tenant_id, subject_hash),
            ).fetchall()
            return [str(r["id"]) for r in rows]

    async def save_erasure_request(
        self, ctx: RequestContext, record: ErasureRequestRecord
    ) -> ErasureRequestRecord:
        if record.tenant_id != ctx.tenant_id:
            raise PermissionError("Cross-tenant erasure request write denied")
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    "SELECT tenant_id FROM erasure_requests WHERE id = ? LIMIT 1",
                    (record.id,),
                ).fetchone()
                if existing is not None:
                    if str(existing["tenant_id"]) != ctx.tenant_id:
                        raise PermissionError("Cross-tenant erasure request overwrite denied")
                    raise ConflictError(f"Erasure request {record.id!r} already exists")
                conn.execute(
                    """
                    INSERT INTO erasure_requests (
                        id, tenant_id, space_id, subject_id_hash, requested_by, reason,
                        status, erased_counts_json, post_scan_json, destroyed_key_ids_json,
                        certificate_json, certificate_sha256, signature_algorithm,
                        signing_key_id, signature, created_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.id,
                        ctx.tenant_id,
                        record.space_id,
                        record.subject_id_hash,
                        record.requested_by,
                        record.reason,
                        record.status.value,
                        json.dumps(record.erased_counts, ensure_ascii=False),
                        json.dumps(record.post_scan.model_dump(mode="json"), ensure_ascii=False),
                        json.dumps(record.destroyed_key_ids, ensure_ascii=False),
                        json.dumps(record.certificate, ensure_ascii=False),
                        record.certificate_sha256,
                        record.signature_algorithm,
                        record.signing_key_id,
                        record.signature,
                        _iso(record.created_at),
                        _iso(record.completed_at),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM erasure_requests WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, record.id),
                ).fetchone()
                assert row is not None
                return _row_to_erasure_request(row)

    async def get_erasure_request(
        self, ctx: RequestContext, request_id: str
    ) -> ErasureRequestRecord | None:
        is_admin = 1 if "admin" in ctx.roles else 0
        caller_hash = compute_subject_key_hash(ctx.tenant_id, ctx.user_id)
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM erasure_requests
                WHERE tenant_id = ?
                  AND id = ?
                  AND (? = 1 OR requested_by = ? OR subject_id_hash = ?)
                LIMIT 1
                """,
                (ctx.tenant_id, request_id, is_admin, ctx.user_id, caller_hash),
            ).fetchone()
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
            "tenant_id = ?",
            "(? = 1 OR requested_by = ? OR subject_id_hash = ?)",
        ]
        params: list[Any] = [ctx.tenant_id, is_admin, ctx.user_id, caller_hash]
        if space_id is not None:
            clauses.append("space_id = ?")
            params.append(space_id)
        params.append(limit)
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM erasure_requests
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [_row_to_erasure_request(r) for r in rows]

    async def get_tenant_quota(self, tenant_id: str) -> TenantQuotaRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM tenant_quotas WHERE tenant_id = ? LIMIT 1",
                (tenant_id,),
            ).fetchone()
            return _row_to_tenant_quota(row) if row is not None else None

    async def upsert_tenant_quota(self, quota: TenantQuotaRecord) -> TenantQuotaRecord:
        async with self._get_async_lock():
            with self._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO tenant_quotas (
                        tenant_id, max_qps, monthly_token_budget,
                        max_active_memories, max_storage_bytes,
                        updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id) DO UPDATE SET
                        max_qps = excluded.max_qps,
                        monthly_token_budget = excluded.monthly_token_budget,
                        max_active_memories = excluded.max_active_memories,
                        max_storage_bytes = excluded.max_storage_bytes,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        quota.tenant_id,
                        quota.max_qps,
                        quota.monthly_token_budget,
                        quota.max_active_memories,
                        quota.max_storage_bytes,
                        quota.updated_by,
                        _iso(quota.updated_at),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM tenant_quotas WHERE tenant_id = ? LIMIT 1",
                    (quota.tenant_id,),
                ).fetchone()
                assert row is not None
                return _row_to_tenant_quota(row)

    async def record_usage_entry(self, entry: UsageLedgerEntry) -> UsageLedgerEntry:
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM usage_ledger WHERE id = ? LIMIT 1",
                    (entry.id,),
                ).fetchone()
                if existing is not None:
                    raise ConflictError(f"Usage ledger entry {entry.id!r} already exists")
                conn.execute(
                    """
                    INSERT INTO usage_ledger (
                        id, tenant_id, space_id, operation, model,
                        prompt_tokens, completion_tokens, total_tokens,
                        cost_usd, estimated, latency_ms, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        1 if entry.estimated else 0,
                        float(entry.latency_ms),
                        _iso(entry.created_at),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM usage_ledger WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (entry.tenant_id, entry.id),
                ).fetchone()
                assert row is not None
                return _row_to_usage_entry(row)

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
        clauses = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if norm_from is not None:
            clauses.append("created_at >= ?")
            params.append(_iso(norm_from))
        if norm_to is not None:
            clauses.append("created_at <= ?")
            params.append(_iso(norm_to))
        if space_id is not None:
            clauses.append("space_id = ?")
            params.append(space_id)
        if op_enum is not None:
            clauses.append("operation = ?")
            params.append(op_enum.value)
        where_sql = " AND ".join(clauses)

        with self._read_tx() as conn:
            totals_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(CASE WHEN estimated != 0 THEN 1 ELSE 0 END), 0) AS estimated_calls
                FROM usage_ledger
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            def _fetch_breakdown(key_expr: str) -> list[UsageBreakdownItem]:
                rows = conn.execute(
                    f"""
                    SELECT
                        {key_expr} AS bucket_key,
                        COUNT(*) AS call_count,
                        COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                        COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(
                            SUM(CASE WHEN estimated != 0 THEN 1 ELSE 0 END), 0
                        ) AS estimated_calls
                    FROM usage_ledger
                    WHERE {where_sql}
                    GROUP BY {key_expr}
                    ORDER BY bucket_key ASC
                    """,
                    params,
                ).fetchall()
                return [_row_to_usage_breakdown(r) for r in rows]

            by_operation = _fetch_breakdown("operation")
            by_model = _fetch_breakdown("model")
            by_space = _fetch_breakdown("space_id")
            by_day = _fetch_breakdown("substr(created_at, 1, 10)")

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
        month_iso = _iso(month_start)
        with self._read_tx() as conn:
            items_row = conn.execute(
                """
                SELECT
                    COALESCE(
                        SUM(CASE WHEN status = 'active' AND valid_to IS NULL THEN 1 ELSE 0 END),
                        0
                    ) AS active_memories,
                    COALESCE(SUM(LENGTH(CAST(text AS BLOB))), 0) AS items_bytes
                FROM memory_items
                WHERE tenant_id = ? AND status != 'deleted'
                """,
                (tenant_id,),
            ).fetchone()
            sources_row = conn.execute(
                """
                SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) AS sources_bytes
                FROM memory_sources
                WHERE tenant_id = ? AND deleted_at IS NULL
                """,
                (tenant_id,),
            ).fetchone()
            resources_row = conn.execute(
                """
                SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) AS resources_bytes
                FROM memory_resources
                WHERE tenant_id = ? AND status = 'active' AND deleted_at IS NULL
                """,
                (tenant_id,),
            ).fetchone()
            archive_row = conn.execute(
                """
                SELECT COALESCE(SUM(plaintext_bytes), 0) AS archive_bytes
                FROM cold_archive_blobs
                WHERE tenant_id = ?
                """,
                (tenant_id,),
            ).fetchone()
            attachments_row = conn.execute(
                """
                SELECT COALESCE(SUM(byte_size), 0) AS attachments_bytes
                FROM memory_attachments
                WHERE tenant_id = ? AND status = 'active' AND deleted_at IS NULL
                """,
                (tenant_id,),
            ).fetchone()
            usage_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(total_tokens), 0) AS current_month_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS current_month_cost_usd
                FROM usage_ledger
                WHERE tenant_id = ? AND created_at >= ?
                """,
                (tenant_id, month_iso),
            ).fetchone()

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

    def _hydrate_tags_map(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        target_kind: Literal["memory", "resource"],
        target_ids: list[str],
    ) -> dict[str, list[str]]:
        if not target_ids:
            return {}
        ph = ",".join("?" for _ in target_ids)
        rows = conn.execute(
            f"""
            SELECT target_id, tag
            FROM memory_tags
            WHERE tenant_id = ? AND target_kind = ? AND target_id IN ({ph})
            ORDER BY tag ASC
            """,
            [tenant_id, target_kind, *target_ids],
        ).fetchall()
        tags_map: dict[str, list[str]] = {}
        for r in rows:
            tags_map.setdefault(str(r["target_id"]), []).append(str(r["tag"]))
        return tags_map

    def _upsert_tags_in_tx(
        self,
        conn: sqlite3.Connection,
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
        now_iso = _iso(utc_now())
        for tag in cleaned:
            conn.execute(
                """
                INSERT OR IGNORE INTO memory_tags (
                    tenant_id, space_id, subject_id, target_kind, target_id,
                    tag, visibility, uri_path, agent_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    now_iso,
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

        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, resource.space_id)
                if not eval_space_write_access(ctx, resource.space_id, space_row):
                    raise PermissionError(
                        f"Write access denied for space '{resource.space_id}'"
                    )
                if resource.visibility == Visibility.RESTRICTED:
                    self._assert_restricted_slot_writable(
                        conn, ctx, resource.space_id, resource.uri_path
                    )

                existing = conn.execute(
                    """
                    SELECT * FROM memory_resources
                    WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
                      AND content_hash = ? AND status = 'active' AND deleted_at IS NULL
                    LIMIT 1
                    """,
                    (
                        ctx.tenant_id,
                        resource.space_id,
                        resource.subject_id,
                        resource.content_hash,
                    ),
                ).fetchone()
                if existing is not None:
                    existing_id = str(existing["id"])
                    if cleaned_tags:
                        self._upsert_tags_in_tx(
                            conn,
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
                    tmap = self._hydrate_tags_map(conn, ctx.tenant_id, "resource", [existing_id])
                    return _row_to_resource(existing, tmap.get(existing_id, [])), False

                conn.execute(
                    """
                    INSERT INTO memory_resources (
                        id, tenant_id, space_id, subject_id, agent_id, visibility, uri_path,
                        title, summary_l0, outline_l1, content, content_hash,
                        char_count, line_count, chunk_count, pii_redacted,
                        matched_guard_rules_json, metadata_json, media_type,
                        attachment_uri, source_connector, external_etag, external_ref,
                        status, created_at, updated_at, deleted_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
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
                        int(resource.pii_redacted),
                        json.dumps(resource.matched_guard_rules, ensure_ascii=False),
                        json.dumps(resource.metadata, ensure_ascii=False),
                        resource.media_type,
                        resource.attachment_uri,
                        resource.source_connector,
                        resource.external_etag,
                        resource.external_ref,
                        resource.status,
                        _iso(resource.created_at),
                        _iso(resource.updated_at),
                        _iso(resource.deleted_at),
                    ),
                )
                for chk, emb in zip(chunks, embeddings, strict=True):
                    fts_tokens = chk.fts_tokens or tokenize_for_fts(
                        f"{chk.heading_breadcrumb} {chk.text}".strip()
                    )
                    content_hash = chk.content_hash or hashlib.md5(
                        chk.text.encode("utf-8")
                    ).hexdigest()
                    conn.execute(
                        """
                        INSERT INTO resource_chunks (
                            id, tenant_id, space_id, resource_id, subject_id, agent_id,
                            visibility, uri_path, chunk_index, heading_breadcrumb,
                            start_line, end_line, text, fts_tokens, content_hash, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            content_hash,
                            _iso(chk.created_at),
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO resource_chunks_vec (chunk_id, tenant_id, space_id, embedding)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            chk.id,
                            ctx.tenant_id,
                            resource.space_id,
                            sqlite_vec.serialize_float32(emb),
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO resource_chunks_fts (chunk_id, tenant_id, space_id, fts_tokens)
                        VALUES (?, ?, ?, ?)
                        """,
                        (chk.id, ctx.tenant_id, resource.space_id, fts_tokens),
                    )

                if cleaned_tags:
                    self._upsert_tags_in_tx(
                        conn,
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

                stored_row = conn.execute(
                    "SELECT * FROM memory_resources WHERE tenant_id = ? AND id = ?",
                    (ctx.tenant_id, resource.id),
                ).fetchone()
                assert stored_row is not None
                return _row_to_resource(stored_row, cleaned_tags), True

    async def get_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> MemoryResource | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "r")
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT r.* FROM memory_resources r
                WHERE r.tenant_id = ? AND r.space_id = ? AND r.id = ?
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, resource_id, *acl_params],
            ).fetchone()
            if row is None:
                return None
            tmap = self._hydrate_tags_map(conn, ctx.tenant_id, "resource", [resource_id])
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
        clauses = ["r.tenant_id = ?", "r.space_id = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if as_of is None:
            clauses.append("r.status = 'active' AND r.deleted_at IS NULL")
        else:
            as_of_iso = _iso(as_of)
            clauses.append(
                "r.created_at <= ? AND (r.deleted_at IS NULL OR r.deleted_at > ?)"
            )
            params.extend([as_of_iso, as_of_iso])
        if uri_prefix and uri_prefix != "mem://":
            clauses.append("substr(r.uri_path, 1, length(?)) = ?")
            params.extend([uri_prefix, uri_prefix])
        if tag is not None:
            norm_tag = normalize_tags([tag], max_tags=1)[0]
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = r.tenant_id AND mt.target_kind = 'resource' "
                "AND mt.target_id = r.id AND mt.tag = ?"
                ")"
            )
            params.append(norm_tag)
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM memory_resources r WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            rows = conn.execute(
                f"""
                SELECT r.* FROM memory_resources r
                WHERE {where_sql}
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, safe_offset],
            ).fetchall()
            rids = [str(r["id"]) for r in rows]
            tmap = self._hydrate_tags_map(conn, ctx.tenant_id, "resource", rids)
            return [_row_to_resource(r, tmap.get(str(r["id"]), [])) for r in rows], total

    async def list_resource_chunks(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> list[ResourceChunk]:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "c")
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT c.*
                FROM resource_chunks c
                JOIN memory_resources r
                  ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                WHERE c.tenant_id = ? AND c.space_id = ? AND c.resource_id = ?
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {acl_sql}
                ORDER BY c.chunk_index ASC, c.id ASC
                """,
                [ctx.tenant_id, space_id, resource_id, *acl_params],
            ).fetchall()
            if not rows:
                return []
            tmap = self._hydrate_tags_map(conn, ctx.tenant_id, "resource", [resource_id])
            tags = tmap.get(resource_id, [])
            return [_row_to_resource_chunk(r, tags) for r in rows]

    async def delete_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> dict[str, int] | None:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "r", write=True)
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    """
                    SELECT id, visibility, subject_id, space_id FROM memory_resources
                    WHERE tenant_id = ? AND space_id = ? AND id = ?
                      AND status = 'active' AND deleted_at IS NULL
                    LIMIT 1
                    """,
                    (ctx.tenant_id, space_id, resource_id),
                ).fetchone()
                if existing is None:
                    return None
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, space_id),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError("Cannot delete resource in another user's personal space")
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM memory_resources r
                    WHERE r.tenant_id = ? AND r.space_id = ? AND r.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, space_id, resource_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for resource deletion")

                chunk_rows = conn.execute(
                    """
                    SELECT id FROM resource_chunks
                    WHERE tenant_id = ? AND space_id = ? AND resource_id = ?
                    """,
                    (ctx.tenant_id, space_id, resource_id),
                ).fetchall()
                chunk_ids = [str(r["id"]) for r in chunk_rows]
                if chunk_ids:
                    ph = ",".join("?" for _ in chunk_ids)
                    conn.execute(
                        f"DELETE FROM resource_chunks_vec WHERE chunk_id IN ({ph})",
                        chunk_ids,
                    )
                    conn.execute(
                        f"DELETE FROM resource_chunks_fts WHERE tenant_id = ? "
                        f"AND chunk_id IN ({ph})",
                        [ctx.tenant_id, *chunk_ids],
                    )
                chunks_cur = conn.execute(
                    """
                    DELETE FROM resource_chunks
                    WHERE tenant_id = ? AND space_id = ? AND resource_id = ?
                    """,
                    (ctx.tenant_id, space_id, resource_id),
                )
                tags_cur = conn.execute(
                    """
                    DELETE FROM memory_tags
                    WHERE tenant_id = ? AND target_kind = 'resource' AND target_id = ?
                    """,
                    (ctx.tenant_id, resource_id),
                )
                res_cur = conn.execute(
                    """
                    DELETE FROM memory_resources
                    WHERE tenant_id = ? AND space_id = ? AND id = ?
                    """,
                    (ctx.tenant_id, space_id, resource_id),
                )
                return {
                    "resources": max(0, int(res_cur.rowcount)),
                    "chunks": max(0, int(chunks_cur.rowcount)),
                    "tags": max(0, int(tags_cur.rowcount)),
                }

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
        filter_clauses, filter_params = build_resource_filter_sql(filters, pg=False)
        shared_clauses = [
            "c.tenant_id = ?",
            "c.space_id = ?",
            "r.status = 'active'",
            "r.deleted_at IS NULL",
            acl_sql,
            *filter_clauses,
        ]
        shared_params: list[Any] = [ctx.tenant_id, space_id, *acl_params, *filter_params]
        if uri_prefix and uri_prefix != "mem://":
            shared_clauses.append("substr(c.uri_path, 1, length(?)) = ?")
            shared_params.extend([uri_prefix, uri_prefix])
        shared_where = " AND ".join(shared_clauses)

        vec_k = min(max(top_k * 3, 30), _MAX_VEC_K)
        candidate_limit = max(top_k * 5, 50)
        q_blob = sqlite_vec.serialize_float32(query_embedding)
        fts_query = build_fts5_query(query)

        with self._read_conn() as conn:
            vec_rows = conn.execute(
                f"""
                WITH vec_hits AS (
                    SELECT v.chunk_id, v.distance AS _vec_dist
                    FROM resource_chunks_vec v
                    WHERE v.embedding MATCH ?
                      AND k = ?
                      AND v.tenant_id = ?
                      AND v.space_id = ?
                      AND v.chunk_id IN (
                          SELECT c.id
                          FROM resource_chunks c
                          JOIN memory_resources r
                            ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                          WHERE {shared_where}
                      )
                )
                SELECT c.*, vh._vec_dist
                FROM vec_hits vh
                JOIN resource_chunks c ON c.id = vh.chunk_id
                ORDER BY vh._vec_dist ASC
                """,
                [q_blob, vec_k, ctx.tenant_id, space_id, *shared_params],
            ).fetchall()

            fts_rows: list[sqlite3.Row] = []
            if fts_query:
                fts_rows = conn.execute(
                    f"""
                    SELECT c.*, bm25(resource_chunks_fts) AS _fts_score
                    FROM resource_chunks_fts
                    JOIN resource_chunks c ON c.id = resource_chunks_fts.chunk_id
                    JOIN memory_resources r
                      ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                    WHERE resource_chunks_fts MATCH ?
                      AND resource_chunks_fts.tenant_id = ?
                      AND resource_chunks_fts.space_id = ?
                      AND {shared_where}
                    ORDER BY _fts_score ASC
                    LIMIT ?
                    """,
                    [fts_query, ctx.tenant_id, space_id, *shared_params, candidate_limit],
                ).fetchall()

            rrf_scores: dict[str, float] = {}
            rows_by_id: dict[str, sqlite3.Row] = {}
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
                key=lambda cid: (-rrf_scores[cid], rows_by_id[cid]["created_at"], cid),
            )[:top_k]
            ordered = [rows_by_id[cid] for cid in ranked_ids]
            res_ids = list(dict.fromkeys(str(r["resource_id"]) for r in ordered))
            tmap = self._hydrate_tags_map(conn, ctx.tenant_id, "resource", res_ids)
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
        async with self._get_async_lock():
            with self._tx() as conn:
                return self._upsert_tags_in_tx(
                    conn,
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
            "t.tenant_id = ?",
            "t.space_id = ?",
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
                clauses.append("substr(t.tag, 1, length(?)) = ?")
                params.extend([norm_prefix, norm_prefix])
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(DISTINCT t.tag) AS total FROM memory_tags t WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            rows = conn.execute(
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
                LIMIT ? OFFSET ?
                """,
                [*params, limit, safe_offset],
            ).fetchall()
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

        with self._read_conn() as conn:
            if ("memory" in kinds or "ref" in kinds) and len(candidates) < limit:
                temp_sql, temp_params = _temporal_clause(as_of)
                acl_sql, acl_params = _acl_clause(ctx)
                clauses = ["m.tenant_id = ?", "m.space_id = ?", temp_sql, acl_sql]
                params: list[Any] = [ctx.tenant_id, space_id, *temp_params, *acl_params]
                if has_uri_filter:
                    clauses.append("substr(m.uri_path, 1, length(?)) = ?")
                    params.extend([uri_prefix, uri_prefix])
                if "memory" in kinds and "ref" not in kinds:
                    clauses.append(
                        "NOT (json_valid(m.attrs_json) "
                        "AND json_extract(m.attrs_json, '$.offloaded') = 1)"
                    )
                elif "ref" in kinds and "memory" not in kinds:
                    clauses.append(
                        "(json_valid(m.attrs_json) "
                        "AND json_extract(m.attrs_json, '$.offloaded') = 1)"
                    )
                rem = limit - len(candidates)
                rows = conn.execute(
                    f"""
                    SELECT m.id, m.uri_path, m.text, m.attrs_json
                    FROM memory_items m
                    WHERE {' AND '.join(clauses)}
                    ORDER BY m.uri_path ASC, m.id ASC
                    LIMIT ?
                    """,
                    [*params, rem],
                ).fetchall()
                ref_ids: list[str] = []
                parsed_rows: list[tuple[sqlite3.Row, bool]] = []
                for r in rows:
                    attrs = json.loads(r["attrs_json"] or "{}")
                    is_ref = bool(attrs.get("offloaded"))
                    parsed_rows.append((r, is_ref))
                    if is_ref:
                        ref_ids.append(str(r["id"]))
                ref_source_texts: dict[str, str] = {}
                if ref_ids:
                    ph = ",".join("?" for _ in ref_ids)
                    src_rows = conn.execute(
                        f"""
                        SELECT p.memory_id, s.content
                        FROM memory_provenance p
                        JOIN memory_sources s
                          ON s.tenant_id = p.tenant_id AND s.id = p.source_id
                        WHERE p.tenant_id = ? AND p.memory_id IN ({ph})
                          AND s.deleted_at IS NULL
                        ORDER BY s.created_at ASC, s.id ASC
                        """,
                        [ctx.tenant_id, *ref_ids],
                    ).fetchall()
                    for sr in src_rows:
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
                clauses = ["c.tenant_id = ?", "c.space_id = ?", acl_sql]
                params = [ctx.tenant_id, space_id, *acl_params]
                if as_of is None:
                    clauses.append("r.status = 'active' AND r.deleted_at IS NULL")
                else:
                    as_of_iso = _iso(as_of)
                    clauses.append(
                        "r.created_at <= ? AND (r.deleted_at IS NULL OR r.deleted_at > ?)"
                    )
                    params.extend([as_of_iso, as_of_iso])
                if has_uri_filter:
                    clauses.append("substr(c.uri_path, 1, length(?)) = ?")
                    params.extend([uri_prefix, uri_prefix])
                rem = limit - len(candidates)
                rows = conn.execute(
                    f"""
                    SELECT c.id, c.resource_id, c.uri_path, c.text,
                           c.start_line, c.heading_breadcrumb
                    FROM resource_chunks c
                    JOIN memory_resources r
                      ON r.tenant_id = c.tenant_id AND r.id = c.resource_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY c.uri_path ASC, c.chunk_index ASC, c.id ASC
                    LIMIT ?
                    """,
                    [*params, rem],
                ).fetchall()
                for r in rows:
                    candidates.append(
                        GrepCandidate(
                            kind="resource",
                            item_id=str(r["id"]),
                            uri_path=str(r["uri_path"]),
                            text=str(r["text"]),
                            start_line_offset=int(r["start_line"]),
                            heading_breadcrumb=str(r["heading_breadcrumb"] or ""),
                            resource_id=str(r["resource_id"]),
                        )
                    )

            if "slot" in kinds and len(candidates) < limit:
                temp_sql, temp_params = _slot_temporal_clause(as_of)
                acl_sql, acl_params = _slot_acl_clause(ctx)
                clauses = ["s.tenant_id = ?", "s.space_id = ?", temp_sql, acl_sql]
                params = [ctx.tenant_id, space_id, *temp_params, *acl_params]
                if has_uri_filter:
                    clauses.append("substr(s.uri_path, 1, length(?)) = ?")
                    params.extend([uri_prefix, uri_prefix])
                rem = limit - len(candidates)
                rows = conn.execute(
                    f"""
                    SELECT s.id, s.uri_path, s.slot_key, s.value_json
                    FROM memory_slots s
                    WHERE {' AND '.join(clauses)}
                    ORDER BY s.uri_path ASC, s.slot_key ASC, s.id ASC
                    LIMIT ?
                    """,
                    [*params, rem],
                ).fetchall()
                for r in rows:
                    candidates.append(
                        GrepCandidate(
                            kind="slot",
                            item_id=str(r["id"]),
                            uri_path=str(r["uri_path"]),
                            text=f"{r['slot_key']}: {r['value_json']}",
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
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM memory_sources
                WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
                  AND deleted_at IS NULL
                  AND (
                      external_ref = ?
                      OR (
                          json_valid(metadata_json)
                          AND json_extract(metadata_json, '$.prefix_external_ref') = ?
                      )
                  )
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (ctx.tenant_id, space_id, subject_id, clean_ref, clean_ref),
            ).fetchone()
            return _row_to_source(row) if row is not None else None

    def _has_uri_write_acl(
        self, conn: sqlite3.Connection, ctx: RequestContext, space_id: str, uri_path: str
    ) -> bool:
        uri_match_sql = _sqlite_uri_prefix_match_sql("?")
        row = conn.execute(
            f"""
            SELECT 1 FROM memory_acl a
            WHERE a.tenant_id = ? AND a.space_id = ?
              AND a.principal_id = ? AND a.permission IN ('write', 'admin')
              AND {uri_match_sql}
            LIMIT 1
            """,
            (ctx.tenant_id, space_id, ctx.user_id, uri_path, uri_path, uri_path),
        ).fetchone()
        return row is not None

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
        now_iso = _iso(utc_now())
        refreshed_iso = _iso(model.refreshed_at)
        created_iso = _iso(model.created_at)
        source_ids_json = json.dumps(list(model.source_memory_ids), ensure_ascii=False)
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, model.space_id)
                if not eval_space_write_access(ctx, model.space_id, space_row):
                    raise PermissionError("Write access denied for mental model")
                if vis == Visibility.RESTRICTED and "admin" not in ctx.roles:
                    if not self._has_uri_write_acl(conn, ctx, model.space_id, model.uri_path):
                        raise PermissionError("Restricted mental model write ACL denied")
                existing = conn.execute(
                    """
                    SELECT * FROM mental_models
                    WHERE tenant_id = ? AND space_id = ? AND visibility = ?
                      AND owner_scope = ? AND slug = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, model.space_id, vis.value, owner_scope, model.slug),
                ).fetchone()
                if existing is not None:
                    new_ver = int(existing["version"]) + 1
                    conn.execute(
                        """
                        UPDATE mental_models
                        SET title = ?, topic_query = ?, uri_path = ?, summary_md = ?,
                            source_memory_ids_json = ?, evidence_count = ?, version = ?,
                            refreshed_at = ?, updated_at = ?
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (
                            model.title,
                            model.topic_query,
                            model.uri_path,
                            model.summary_md,
                            source_ids_json,
                            int(model.evidence_count),
                            new_ver,
                            refreshed_iso,
                            now_iso,
                            existing["id"],
                            ctx.tenant_id,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ?",
                        (existing["id"], ctx.tenant_id),
                    ).fetchone()
                    assert row is not None
                    return _row_to_mental_model(row)

                conn.execute(
                    """
                    INSERT INTO mental_models (
                        id, tenant_id, space_id, slug, title, topic_query,
                        visibility, owner_scope, user_id, agent_id, uri_path,
                        summary_md, source_memory_ids_json, evidence_count,
                        version, refreshed_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        source_ids_json,
                        int(model.evidence_count),
                        int(model.version),
                        refreshed_iso,
                        created_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ?",
                    (model.id, ctx.tenant_id),
                ).fetchone()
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
        clauses = ["m.tenant_id = ?", "m.space_id = ?", "m.slug = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, slug.strip().lower(), *acl_params]
        if visibility is not None:
            clauses.append("m.visibility = ?")
            params.append(Visibility(visibility).value)
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            row = conn.execute(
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
            ).fetchone()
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
        clauses = ["m.tenant_id = ?", "m.space_id = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if visibility is not None:
            clauses.append("m.visibility = ?")
            params.append(Visibility(visibility).value)
        params.extend([max(1, int(limit)), max(0, int(offset))])
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.* FROM mental_models m
                WHERE {where_sql}
                ORDER BY m.updated_at DESC, m.slug ASC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [_row_to_mental_model(r) for r in rows]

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
        vis_sql = " AND m.visibility = ?" if visibility is not None else ""
        vis_params = [Visibility(visibility).value] if visibility is not None else []
        async with self._get_async_lock():
            with self._tx() as conn:
                authorized = conn.execute(
                    f"""
                    SELECT m.id FROM mental_models m
                    WHERE m.tenant_id = ? AND m.space_id = ? AND m.slug = ?{vis_sql}
                      AND {acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, space_id, clean_slug, *vis_params, *acl_params],
                ).fetchone()
                if authorized is not None:
                    cur = conn.execute(
                        "DELETE FROM mental_models WHERE id = ? AND tenant_id = ?",
                        (authorized["id"], ctx.tenant_id),
                    )
                    return cur.rowcount > 0
                exists_row = conn.execute(
                    f"""
                    SELECT 1 FROM mental_models m
                    WHERE m.tenant_id = ? AND m.space_id = ? AND m.slug = ?{vis_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, space_id, clean_slug, *vis_params],
                ).fetchone()
                if exists_row is not None:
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
        now_iso = _iso(alias.created_at)
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, alias.space_id)
                if not eval_space_write_access(ctx, alias.space_id, space_row):
                    raise PermissionError("Write access denied for entity alias")
                if vis == Visibility.RESTRICTED and "admin" not in ctx.roles:
                    if not self._has_uri_write_acl(conn, ctx, alias.space_id, norm_uri):
                        raise PermissionError("Restricted entity alias write ACL denied")
                conn.execute(
                    """
                    INSERT INTO entity_aliases (
                        id, tenant_id, space_id, visibility, owner_scope,
                        user_id, agent_id, uri_path, entity_id,
                        alias_name, canonical_alias, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_alias)
                    DO UPDATE SET
                        entity_id = excluded.entity_id,
                        alias_name = excluded.alias_name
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
                        now_iso,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT * FROM entity_aliases
                    WHERE tenant_id = ? AND space_id = ? AND visibility = ?
                      AND owner_scope = ? AND canonical_alias = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, alias.space_id, vis.value, owner_scope, canonical),
                ).fetchone()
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
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT e.*
                FROM entity_aliases m
                JOIN entities e
                  ON e.tenant_id = m.tenant_id
                 AND e.space_id = m.space_id
                 AND e.id = m.entity_id
                WHERE m.tenant_id = ? AND m.space_id = ?
                  AND m.visibility = ? AND m.owner_scope = ?
                  AND m.canonical_alias = ?
                  AND e.visibility = m.visibility
                  AND e.owner_scope = m.owner_scope
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, space_id, vis.value, owner_scope, canonical, *acl_params],
            ).fetchone()
            return _row_to_entity(row) if row is not None else None

    async def list_entity_aliases(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity_id: str | None = None,
    ) -> list[EntityAliasRecord]:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        clauses = ["m.tenant_id = ?", "m.space_id = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if entity_id is not None:
            clauses.append("m.entity_id = ?")
            params.append(entity_id)
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.* FROM entity_aliases m
                WHERE {where_sql}
                ORDER BY m.canonical_alias ASC
                """,
                params,
            ).fetchall()
            return [_row_to_entity_alias(r) for r in rows]

    async def find_observations_by_parent_memory(
        self, ctx: RequestContext, space_id: str, parent_memory_id: str
    ) -> list[MemoryItem]:
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        now_iso = _iso(utc_now())
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT m.*
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ?
                  AND m.layer = 'L2_observation'
                  AND m.status = 'active'
                  AND (m.valid_to IS NULL OR m.valid_to > ?)
                  AND {acl_sql}
                  AND (
                      EXISTS (
                          SELECT 1 FROM memory_provenance p
                          WHERE p.tenant_id = m.tenant_id
                            AND p.memory_id = m.id
                            AND p.parent_memory_id = ?
                      )
                      OR (
                          json_valid(m.attrs_json)
                          AND json_type(m.attrs_json, '$.parent_memory_ids') = 'array'
                          AND EXISTS (
                              SELECT 1 FROM json_each(m.attrs_json, '$.parent_memory_ids') je
                              WHERE je.value = ?
                          )
                      )
                  )
                ORDER BY m.recorded_at DESC, m.id ASC
                """,
                [
                    ctx.tenant_id,
                    space_id,
                    now_iso,
                    *acl_params,
                    parent_memory_id,
                    parent_memory_id,
                ],
            ).fetchall()
            return self._hydrate_items(conn, ctx.tenant_id, rows)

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
        now_iso = _iso(utc_now())
        async with self._get_async_lock():
            with self._tx() as conn:
                row = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memory_items m
                    WHERE m.id = ? AND m.tenant_id = ? AND m.status = 'active'
                      AND {acl_sql}
                    LIMIT 1
                    """,
                    [memory_id, ctx.tenant_id, *acl_params],
                ).fetchone()
                if row is None:
                    return None

                old_text = str(row["text"])
                old_summary = str(row["summary_l0"] or "")
                old_attrs = json.loads(row["attrs_json"] or "{}")
                if not isinstance(old_attrs, dict):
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
                    conn.execute(
                        """
                        DELETE FROM memory_provenance
                        WHERE tenant_id = ? AND memory_id = ? AND parent_memory_id = ?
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
                    hashlib.md5(
                        " ".join(new_text.lower().split()).encode("utf-8")
                    ).hexdigest()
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

                conn.execute(
                    """
                    UPDATE memory_items
                    SET text = ?, summary_l0 = ?, content_hash = ?, fts_tokens = ?,
                        attrs_json = ?, proof_count = ?, confidence = ?, version = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (
                        new_text,
                        new_summary,
                        new_hash,
                        new_fts,
                        json.dumps(new_attrs, ensure_ascii=False),
                        new_proof,
                        new_conf,
                        new_ver,
                        memory_id,
                        ctx.tenant_id,
                    ),
                )
                if text is not None:
                    conn.execute(
                        "DELETE FROM memory_fts WHERE tenant_id = ? AND memory_id = ?",
                        (ctx.tenant_id, memory_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO memory_fts (memory_id, tenant_id, space_id, fts_tokens)
                        VALUES (?, ?, ?, ?)
                        """,
                        (memory_id, ctx.tenant_id, str(row["space_id"]), new_fts),
                    )
                if embedding is not None:
                    conn.execute(
                        "DELETE FROM memory_vec WHERE memory_id = ?",
                        (memory_id,),
                    )
                    conn.execute(
                        """
                        INSERT INTO memory_vec (memory_id, tenant_id, space_id, embedding)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            memory_id,
                            ctx.tenant_id,
                            str(row["space_id"]),
                            sqlite_vec.serialize_float32(embedding),
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        id, tenant_id, memory_id, action, reason, actor_id,
                        before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"rev_{uuid.uuid4().hex[:12]}",
                        ctx.tenant_id,
                        memory_id,
                        action or "updated",
                        reason,
                        actor_id or ctx.user_id,
                        json.dumps(
                            {
                                "text": old_text,
                                "summary_l0": old_summary,
                                "proof_count": int(row["proof_count"]),
                                "confidence": float(row["confidence"]),
                                "version": int(row["version"]),
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "text": new_text,
                                "summary_l0": new_summary,
                                "proof_count": new_proof,
                                "confidence": new_conf,
                                "version": new_ver,
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )
                updated_row = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ? AND tenant_id = ?",
                    (memory_id, ctx.tenant_id),
                ).fetchone()
                assert updated_row is not None
                return self._hydrate_items(conn, ctx.tenant_id, [updated_row])[0]

    @staticmethod
    def _row_to_scoped_api_key(row: sqlite3.Row) -> ScopedApiKeyRecord:
        perms_raw = json.loads(row["permissions_json"]) if row["permissions_json"] else []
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
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, record.space_id),
                ).fetchone()
                if not eval_acl_manage_access(ctx, record.space_id, space_row):
                    raise PermissionError(
                        f"Scoped API key creation denied for space {record.space_id!r}"
                    )
                conn.execute(
                    """
                    INSERT INTO scoped_api_keys (
                        id, tenant_id, space_id, name, key_prefix, key_hash,
                        permissions_json, created_by, expires_at, revoked_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.id,
                        ctx.tenant_id,
                        record.space_id,
                        record.name,
                        record.key_prefix,
                        record.key_hash,
                        json.dumps(list(record.permissions), ensure_ascii=False),
                        record.created_by,
                        _iso(record.expires_at),
                        _iso(record.revoked_at),
                        _iso(record.created_at),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM scoped_api_keys WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, record.id),
                ).fetchone()
                assert row is not None
                return self._row_to_scoped_api_key(row)

    async def get_scoped_api_key_by_hash(
        self, tenant_id: str, key_hash: str
    ) -> ScopedApiKeyRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM scoped_api_keys
                WHERE tenant_id = ? AND key_hash = ?
                LIMIT 1
                """,
                (tenant_id, key_hash),
            ).fetchone()
            return self._row_to_scoped_api_key(row) if row is not None else None

    async def list_scoped_api_keys(
        self, ctx: RequestContext, space_id: str
    ) -> list[ScopedApiKeyRecord]:
        with self._read_conn() as conn:
            space_row = conn.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, space_id),
            ).fetchone()
            if not eval_acl_manage_access(ctx, space_id, space_row):
                raise PermissionError(f"Scoped API key list denied for space {space_id!r}")
            rows = conn.execute(
                """
                SELECT * FROM scoped_api_keys
                WHERE tenant_id = ? AND space_id = ?
                ORDER BY created_at DESC, id DESC
                """,
                (ctx.tenant_id, space_id),
            ).fetchall()
            return [self._row_to_scoped_api_key(r) for r in rows]

    async def revoke_scoped_api_key(
        self, ctx: RequestContext, space_id: str, key_id: str
    ) -> bool:
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, space_id),
                ).fetchone()
                if not eval_acl_manage_access(ctx, space_id, space_row):
                    raise PermissionError(
                        f"Scoped API key revocation denied for space {space_id!r}"
                    )
                cur = conn.execute(
                    """
                    UPDATE scoped_api_keys
                    SET revoked_at = COALESCE(revoked_at, ?)
                    WHERE tenant_id = ? AND space_id = ? AND id = ? AND revoked_at IS NULL
                    """,
                    (_iso(utc_now()), ctx.tenant_id, space_id, key_id),
                )
                return cur.rowcount > 0

    async def insert_attachment(
        self, ctx: RequestContext, att: AttachmentRecord
    ) -> AttachmentRecord:
        validate_attachment_write_preconditions(ctx, att)
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, att.space_id)
                if not eval_space_write_access(ctx, att.space_id, space_row):
                    raise PermissionError(f"Write access denied for space '{att.space_id}'")
                if att.visibility == Visibility.RESTRICTED:
                    self._assert_restricted_slot_writable(conn, ctx, att.space_id, att.uri_path)

                existing = conn.execute(
                    "SELECT tenant_id FROM memory_attachments WHERE id = ? LIMIT 1",
                    (att.id,),
                ).fetchone()
                if existing is not None:
                    if str(existing["tenant_id"]) != ctx.tenant_id:
                        raise PermissionError("Cross-tenant attachment overwrite denied")
                    raise ConflictError(f"Attachment {att.id!r} already exists")

                conn.execute(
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
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?
                    )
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
                        1 if att.encrypted else 0,
                        att.kek_id,
                        att.subject_key_hash,
                        att.ingest_mode,
                        att.parse_mode,
                        att.parse_status.value,
                        att.parser_provider,
                        att.extracted_text,
                        att.summary_l0,
                        1 if att.pii_redacted else 0,
                        json.dumps(list(att.matched_guard_rules), ensure_ascii=False),
                        att.parse_error,
                        att.resource_id,
                        att.source_id,
                        json.dumps(list(att.tags), ensure_ascii=False),
                        json.dumps(att.metadata, ensure_ascii=False),
                        att.status,
                        _iso(att.created_at),
                        _iso(att.updated_at),
                        _iso(att.deleted_at),
                    ),
                )
                stored = conn.execute(
                    "SELECT * FROM memory_attachments WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, att.id),
                ).fetchone()
                assert stored is not None
                return _row_to_attachment(stored)

    async def get_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> AttachmentRecord | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "att")
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE att.tenant_id = ? AND att.id = ?
                  AND att.status = 'active' AND att.deleted_at IS NULL
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *acl_params],
            ).fetchone()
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
            "att.tenant_id = ?",
            "att.space_id = ?",
            "att.subject_id = ?",
            "att.sha256 = ?",
            "att.status = 'active'",
            "att.deleted_at IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, subject_id, sha256, *acl_params]
        if visibility is not None:
            clauses.append("att.visibility = ?")
            params.append(Visibility(visibility).value)
        if agent_id is not None:
            clauses.append("att.agent_id = ?")
            params.append(agent_id)
        if uri_prefix is not None and uri_prefix.strip():
            norm_p = uri_prefix.strip().rstrip("/")
            slash_p = f"{norm_p}/"
            clauses.append("(att.uri_path = ? OR substr(att.uri_path, 1, ?) = ?)")
            params.extend([norm_p, len(slash_p), slash_p])
        if exclude_failed:
            clauses.append("att.parse_status != ?")
            params.append(AttachmentParseStatus.FAILED.value)
        where_sql = " AND ".join(clauses)
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE {where_sql}
                ORDER BY att.created_at DESC, att.id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return _row_to_attachment(row) if row is not None else None

    async def can_write_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "att", write=True)
        with self._read_conn() as conn:
            existing = conn.execute(
                """
                SELECT id, space_id FROM memory_attachments
                WHERE tenant_id = ? AND id = ?
                  AND status = 'active' AND deleted_at IS NULL
                LIMIT 1
                """,
                (ctx.tenant_id, attachment_id),
            ).fetchone()
            if existing is None:
                return False
            space_row = conn.execute(
                "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                (ctx.tenant_id, str(existing["space_id"])),
            ).fetchone()
            if (
                space_row is not None
                and space_row["kind"] == SpaceKind.PERSONAL.value
                and space_row["owner_id"] != ctx.user_id
            ):
                return False
            authorized = conn.execute(
                f"""
                SELECT 1 FROM memory_attachments att
                WHERE att.tenant_id = ? AND att.id = ?
                  AND {write_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, attachment_id, *write_acl_params],
            ).fetchone()
            return authorized is not None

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
            "att.tenant_id = ?",
            "att.space_id = ?",
            "att.status = 'active'",
            "att.deleted_at IS NULL",
            acl_sql,
        ]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if modality is not None:
            clauses.append("att.modality = ?")
            params.append(AttachmentModality(modality).value)
        if parse_status is not None:
            clauses.append("att.parse_status = ?")
            params.append(AttachmentParseStatus(parse_status).value)
        where_sql = " AND ".join(clauses)
        with self._read_tx() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM memory_attachments att WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            rows = conn.execute(
                f"""
                SELECT att.* FROM memory_attachments att
                WHERE {where_sql}
                ORDER BY att.created_at DESC, att.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, safe_offset],
            ).fetchall()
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
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    """
                    SELECT id, space_id FROM memory_attachments
                    WHERE tenant_id = ? AND id = ?
                      AND status = 'active' AND deleted_at IS NULL
                    LIMIT 1
                    """,
                    (ctx.tenant_id, attachment_id),
                ).fetchone()
                if existing is None:
                    return None
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, str(existing["space_id"])),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError(
                        "Cannot update attachment in another user's personal space"
                    )
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM memory_attachments att
                    WHERE att.tenant_id = ? AND att.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, attachment_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for attachment update")

                set_clauses = ["parse_status = ?", "updated_at = ?"]
                set_params: list[Any] = [status_enum.value, _iso(utc_now())]
                if parser_provider is not None:
                    set_clauses.append("parser_provider = ?")
                    set_params.append(parser_provider)
                if extracted_text is not None:
                    set_clauses.append("extracted_text = ?")
                    set_params.append(extracted_text)
                if summary_l0 is not None:
                    set_clauses.append("summary_l0 = ?")
                    set_params.append(summary_l0)
                if pii_redacted is not None:
                    set_clauses.append("pii_redacted = ?")
                    set_params.append(1 if pii_redacted else 0)
                if matched_guard_rules is not None:
                    set_clauses.append("matched_guard_rules_json = ?")
                    set_params.append(json.dumps(list(matched_guard_rules), ensure_ascii=False))
                if parse_error is not None:
                    set_clauses.append("parse_error = ?")
                    set_params.append(parse_error)
                elif status_enum != AttachmentParseStatus.FAILED:
                    set_clauses.append("parse_error = NULL")
                if clear_resource_id:
                    set_clauses.append("resource_id = NULL")
                elif resource_id is not None:
                    set_clauses.append("resource_id = ?")
                    set_params.append(resource_id)
                if source_id is not None:
                    set_clauses.append("source_id = ?")
                    set_params.append(source_id)
                if metadata is not None:
                    set_clauses.append("metadata_json = ?")
                    set_params.append(json.dumps(metadata, ensure_ascii=False))
                if ingest_mode is not None:
                    set_clauses.append("ingest_mode = ?")
                    set_params.append(str(ingest_mode))
                if blob_uri is not None:
                    set_clauses.append("blob_uri = ?")
                    set_params.append(blob_uri)

                set_sql = ", ".join(set_clauses)
                conn.execute(
                    f"""
                    UPDATE memory_attachments
                    SET {set_sql}
                    WHERE tenant_id = ? AND id = ?
                      AND status = 'active' AND deleted_at IS NULL
                    """,
                    [*set_params, ctx.tenant_id, attachment_id],
                )
                updated = conn.execute(
                    "SELECT * FROM memory_attachments WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, attachment_id),
                ).fetchone()
                return _row_to_attachment(updated) if updated is not None else None

    async def soft_delete_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "att", write=True)
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    """
                    SELECT id, space_id FROM memory_attachments
                    WHERE tenant_id = ? AND id = ?
                      AND status = 'active' AND deleted_at IS NULL
                    LIMIT 1
                    """,
                    (ctx.tenant_id, attachment_id),
                ).fetchone()
                if existing is None:
                    return False
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, str(existing["space_id"])),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError(
                        "Cannot delete attachment in another user's personal space"
                    )
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM memory_attachments att
                    WHERE att.tenant_id = ? AND att.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, attachment_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for attachment deletion")

                now_iso = _iso(utc_now())
                cur = conn.execute(
                    """
                    UPDATE memory_attachments
                    SET status = 'deleted', deleted_at = ?, updated_at = ?
                    WHERE tenant_id = ? AND id = ?
                      AND status = 'active' AND deleted_at IS NULL
                    """,
                    (now_iso, now_iso, ctx.tenant_id, attachment_id),
                )
                return cur.rowcount > 0

    async def list_subject_attachments_for_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[AttachmentRecord]:
        with self._read_conn() as conn:
            space_row = (
                conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, space_id),
                ).fetchone()
                if space_id is not None
                else None
            )
            if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
                return []
            exclude_personal = space_id is None and ctx.user_id != subject_id
            attachments_filter = build_erase_space_filter(
                "memory_attachments", space_id, exclude_personal=exclude_personal, pg=False
            )
            params: list[Any] = (
                [ctx.tenant_id, subject_id, space_id]
                if space_id is not None
                else [ctx.tenant_id, subject_id]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM memory_attachments
                WHERE tenant_id = ? AND subject_id = ?{attachments_filter}
                ORDER BY created_at ASC, id ASC
                """,
                params,
            ).fetchall()
            return [_row_to_attachment(r) for r in rows]

    async def upsert_sync_connector(
        self, ctx: RequestContext, connector: SyncConnectorRecord
    ) -> SyncConnectorRecord:
        validate_connector_write_preconditions(ctx, connector)
        kind_val = ConnectorKind(connector.kind).value
        vis_val = Visibility(connector.visibility).value
        status_val = ConnectorStatus(connector.status).value
        config_json = json.dumps(connector.config, ensure_ascii=False)
        async with self._get_async_lock():
            with self._tx() as conn:
                space_row = self._fetch_space_write_row(conn, ctx, connector.space_id)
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
                    self._assert_restricted_slot_writable(
                        conn, ctx, connector.space_id, connector.uri_path
                    )

                existing = conn.execute(
                    """
                    SELECT id, subject_id, agent_id, visibility, uri_path
                    FROM sync_connectors
                    WHERE tenant_id = ? AND space_id = ? AND kind = ? AND name = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, connector.space_id, kind_val, connector.name),
                ).fetchone()

                if existing is not None:
                    ex_vis = str(existing["visibility"])
                    if ex_vis == Visibility.PRIVATE.value and (
                        str(existing["subject_id"]) != ctx.user_id
                    ):
                        raise PermissionError("Cannot modify another user's private connector")
                    if ex_vis == Visibility.AGENT.value and (
                        str(existing["agent_id"]) != ctx.agent_id
                    ):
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
                        self._assert_restricted_slot_writable(
                            conn, ctx, connector.space_id, str(existing["uri_path"])
                        )
                    target_id = str(existing["id"])
                    conn.execute(
                        """
                        UPDATE sync_connectors
                        SET subject_id = ?,
                            agent_id = ?,
                            visibility = ?,
                            uri_path = ?,
                            credential_ref = ?,
                            config_json = ?,
                            status = ?,
                            last_sync_at = COALESCE(?, last_sync_at),
                            last_error = ?,
                            updated_at = ?
                        WHERE tenant_id = ? AND id = ?
                        """,
                        (
                            connector.subject_id,
                            connector.agent_id,
                            vis_val,
                            connector.uri_path,
                            connector.credential_ref,
                            config_json,
                            status_val,
                            _iso(connector.last_sync_at),
                            connector.last_error,
                            _iso(utc_now()),
                            ctx.tenant_id,
                            target_id,
                        ),
                    )
                else:
                    pk_row = conn.execute(
                        "SELECT tenant_id FROM sync_connectors WHERE id = ? LIMIT 1",
                        (connector.id,),
                    ).fetchone()
                    if pk_row is not None:
                        if str(pk_row["tenant_id"]) != ctx.tenant_id:
                            raise PermissionError("Cross-tenant connector overwrite denied")
                        raise ConflictError(f"Sync connector {connector.id!r} already exists")
                    target_id = connector.id
                    conn.execute(
                        """
                        INSERT INTO sync_connectors (
                            id, tenant_id, space_id, subject_id, agent_id, kind, name,
                            visibility, uri_path, credential_ref, config_json, status,
                            last_sync_at, last_error, created_by, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?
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
                            config_json,
                            status_val,
                            _iso(connector.last_sync_at),
                            connector.last_error,
                            connector.created_by or ctx.user_id,
                            _iso(connector.created_at),
                            _iso(connector.updated_at),
                        ),
                    )

                stored = conn.execute(
                    """
                    SELECT sc.*, (
                        SELECT COUNT(*) FROM sync_cursors c
                        WHERE c.tenant_id = sc.tenant_id
                          AND c.connector_id = sc.id
                          AND c.status = 'active'
                    ) AS cursor_count
                    FROM sync_connectors sc
                    WHERE sc.tenant_id = ? AND sc.id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, target_id),
                ).fetchone()
                assert stored is not None
                return _row_to_sync_connector(stored)

    async def get_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> SyncConnectorRecord | None:
        acl_sql, acl_params = _scoped_acl_clause(ctx, "sc")
        with self._read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT sc.*, (
                    SELECT COUNT(*) FROM sync_cursors c
                    WHERE c.tenant_id = sc.tenant_id
                      AND c.connector_id = sc.id
                      AND c.status = 'active'
                ) AS cursor_count
                FROM sync_connectors sc
                WHERE sc.tenant_id = ? AND sc.id = ?
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *acl_params],
            ).fetchone()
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
        clauses = ["sc.tenant_id = ?", "sc.space_id = ?", acl_sql]
        params: list[Any] = [ctx.tenant_id, space_id, *acl_params]
        if kind is not None:
            clauses.append("sc.kind = ?")
            params.append(ConnectorKind(kind).value)
        where_sql = " AND ".join(clauses)
        with self._read_tx() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM sync_connectors sc WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            rows = conn.execute(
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
                LIMIT ? OFFSET ?
                """,
                [*params, limit, safe_offset],
            ).fetchall()
            return [_row_to_sync_connector(r) for r in rows], total

    async def delete_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> bool:
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "sc", write=True)
        async with self._get_async_lock():
            with self._tx() as conn:
                existing = conn.execute(
                    """
                    SELECT id, space_id, visibility FROM sync_connectors
                    WHERE tenant_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, connector_id),
                ).fetchone()
                if existing is None:
                    return False
                existing_space_id = str(existing["space_id"])
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, existing_space_id),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError(
                        "Cannot delete connector in another user's personal space"
                    )
                if str(existing["visibility"]) == Visibility.TEAM.value and not (
                    eval_acl_manage_access(ctx, existing_space_id, space_row)
                ):
                    raise PermissionError(
                        "Only space owner or tenant admin may delete a team-visible connector"
                    )
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM sync_connectors sc
                    WHERE sc.tenant_id = ? AND sc.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, connector_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for connector deletion")
                conn.execute(
                    "DELETE FROM sync_cursors WHERE tenant_id = ? AND connector_id = ?",
                    (ctx.tenant_id, connector_id),
                )
                cur = conn.execute(
                    "DELETE FROM sync_connectors WHERE tenant_id = ? AND id = ?",
                    (ctx.tenant_id, connector_id),
                )
                return cur.rowcount > 0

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
        meta_json = json.dumps(cursor.metadata, ensure_ascii=False)
        async with self._get_async_lock():
            with self._tx() as conn:
                parent = conn.execute(
                    """
                    SELECT id, space_id, subject_id, agent_id, visibility, uri_path
                    FROM sync_connectors
                    WHERE tenant_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, cursor.connector_id),
                ).fetchone()
                if parent is None:
                    raise InvalidInputError(f"Sync connector {cursor.connector_id!r} not found")
                parent_space_id = str(parent["space_id"])
                parent_vis = str(parent["visibility"])
                parent_subj = str(parent["subject_id"])
                parent_agent = str(parent["agent_id"])
                parent_uri = str(parent["uri_path"] or "mem://")
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, parent_space_id),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError(
                        "Cannot update cursor in another user's personal space"
                    )
                if parent_vis == Visibility.TEAM.value and not eval_acl_manage_access(
                    ctx, parent_space_id, space_row
                ):
                    raise PermissionError(
                        "Only space owner or tenant admin may update a team-visible connector"
                    )
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM sync_connectors sc
                    WHERE sc.tenant_id = ? AND sc.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, cursor.connector_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for parent sync connector")
                if parent_space_id != cursor.space_id:
                    raise InvalidInputError(
                        f"Cursor space_id {cursor.space_id!r} does not match "
                        f"connector space_id {parent_space_id!r}"
                    )

                if validate_refs:
                    self._validate_cursor_refs_sqlite(
                        conn,
                        ctx,
                        cursor=cursor,
                        parent_space_id=parent_space_id,
                        parent_vis=parent_vis,
                        parent_subj=parent_subj,
                        parent_agent=parent_agent,
                        parent_uri=parent_uri,
                    )

                eff_subject = cursor.subject_id or str(parent["subject_id"])
                now_iso = _iso(utc_now())
                synced_iso = _iso(cursor.last_synced_at)
                existing_cur = conn.execute(
                    """
                    SELECT id FROM sync_cursors
                    WHERE tenant_id = ? AND connector_id = ? AND external_id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, cursor.connector_id, cursor.external_id),
                ).fetchone()
                if existing_cur is not None:
                    target_id = str(existing_cur["id"])
                    conn.execute(
                        """
                        UPDATE sync_cursors
                        SET space_id = ?,
                            subject_id = ?,
                            external_etag = ?,
                            content_sha256 = ?,
                            resource_id = ?,
                            attachment_id = ?,
                            source_id = ?,
                            uri_path = ?,
                            status = 'active',
                            last_synced_at = ?,
                            tombstoned_at = NULL,
                            metadata_json = ?
                        WHERE tenant_id = ? AND id = ?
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
                            synced_iso,
                            meta_json,
                            ctx.tenant_id,
                            target_id,
                        ),
                    )
                else:
                    pk_row = conn.execute(
                        "SELECT tenant_id FROM sync_cursors WHERE id = ? LIMIT 1",
                        (cursor.id,),
                    ).fetchone()
                    if pk_row is not None:
                        if str(pk_row["tenant_id"]) != ctx.tenant_id:
                            raise PermissionError("Cross-tenant cursor overwrite denied")
                        raise ConflictError(f"Sync cursor {cursor.id!r} already exists")
                    target_id = cursor.id
                    conn.execute(
                        """
                        INSERT INTO sync_cursors (
                            id, tenant_id, connector_id, space_id, subject_id,
                            external_id, external_etag, content_sha256,
                            resource_id, attachment_id, source_id, uri_path,
                            status, last_synced_at, tombstoned_at, metadata_json
                        ) VALUES (
                            ?, ?, ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, ?, ?,
                            'active', ?, NULL, ?
                        )
                        """,
                        (
                            target_id,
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
                            synced_iso,
                            meta_json,
                        ),
                    )
                conn.execute(
                    """
                    UPDATE sync_connectors
                    SET last_sync_at = ?, updated_at = ?
                    WHERE tenant_id = ? AND id = ?
                    """,
                    (now_iso, now_iso, ctx.tenant_id, cursor.connector_id),
                )
                stored = conn.execute(
                    "SELECT * FROM sync_cursors WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, target_id),
                ).fetchone()
                assert stored is not None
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

    def _validate_cursor_refs_sqlite(
        self,
        conn: sqlite3.Connection,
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
            att_row = conn.execute(
                f"""
                SELECT att.space_id, att.subject_id, att.agent_id, att.visibility, att.uri_path
                FROM memory_attachments att
                WHERE att.tenant_id = ? AND att.id = ?
                  AND att.status = 'active' AND att.deleted_at IS NULL
                  AND {att_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, cursor.attachment_id, *att_acl_params],
            ).fetchone()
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
            res_row = conn.execute(
                f"""
                SELECT r.space_id, r.subject_id, r.agent_id, r.visibility, r.uri_path
                FROM memory_resources r
                WHERE r.tenant_id = ? AND r.id = ?
                  AND r.status = 'active' AND r.deleted_at IS NULL
                  AND {res_acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, cursor.resource_id, *res_acl_params],
            ).fetchone()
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
            src_row = conn.execute(
                """
                SELECT space_id, subject_id, agent_id, visibility, uri_hint
                FROM memory_sources
                WHERE tenant_id = ? AND id = ?
                LIMIT 1
                """,
                (ctx.tenant_id, cursor.source_id),
            ).fetchone()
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
                res_row = conn.execute(
                    f"""
                    SELECT r.space_id, r.subject_id, r.agent_id, r.visibility, r.uri_path
                    FROM memory_resources r
                    WHERE r.tenant_id = ? AND r.id = ?
                      AND r.status = 'active' AND r.deleted_at IS NULL
                      AND {res_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, cursor.source_id, *res_acl_params],
                ).fetchone()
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
        with self._read_tx() as conn:
            visible = conn.execute(
                f"""
                SELECT 1 FROM sync_connectors sc
                WHERE sc.tenant_id = ? AND sc.id = ?
                  AND {acl_sql}
                LIMIT 1
                """,
                [ctx.tenant_id, connector_id, *acl_params],
            ).fetchone()
            if visible is None:
                return [], 0
            clauses = ["c.tenant_id = ?", "c.connector_id = ?"]
            params: list[Any] = [ctx.tenant_id, connector_id]
            if status is not None:
                clauses.append("c.status = ?")
                params.append(SyncCursorStatus(status).value)
            where_sql = " AND ".join(clauses)
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM sync_cursors c WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["total"]) if total_row is not None else 0
            rows = conn.execute(
                f"""
                SELECT c.* FROM sync_cursors c
                WHERE {where_sql}
                ORDER BY c.last_synced_at DESC, c.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, safe_offset],
            ).fetchall()
            return [_row_to_sync_cursor(r) for r in rows], total

    async def tombstone_sync_cursors(
        self, ctx: RequestContext, connector_id: str, external_ids: list[str]
    ) -> list[SyncCursorRecord]:
        clean_ids = list(dict.fromkeys(eid for eid in external_ids if eid))
        write_acl_sql, write_acl_params = _scoped_acl_clause(ctx, "sc", write=True)
        async with self._get_async_lock():
            with self._tx() as conn:
                parent = conn.execute(
                    """
                    SELECT id, space_id, visibility FROM sync_connectors
                    WHERE tenant_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (ctx.tenant_id, connector_id),
                ).fetchone()
                if parent is None:
                    return []
                parent_space_id = str(parent["space_id"])
                space_row = conn.execute(
                    "SELECT kind, owner_id FROM spaces WHERE tenant_id = ? AND id = ? LIMIT 1",
                    (ctx.tenant_id, parent_space_id),
                ).fetchone()
                if (
                    space_row is not None
                    and space_row["kind"] == SpaceKind.PERSONAL.value
                    and space_row["owner_id"] != ctx.user_id
                ):
                    raise PermissionError(
                        "Cannot tombstone cursors in another user's personal space"
                    )
                if str(parent["visibility"]) == Visibility.TEAM.value and not (
                    eval_acl_manage_access(ctx, parent_space_id, space_row)
                ):
                    raise PermissionError(
                        "Only space owner or tenant admin may tombstone a team-visible connector"
                    )
                authorized = conn.execute(
                    f"""
                    SELECT 1 FROM sync_connectors sc
                    WHERE sc.tenant_id = ? AND sc.id = ?
                      AND {write_acl_sql}
                    LIMIT 1
                    """,
                    [ctx.tenant_id, connector_id, *write_acl_params],
                ).fetchone()
                if authorized is None:
                    raise PermissionError("Write ACL denied for parent sync connector")
                if not clean_ids:
                    return []

                id_ph = ",".join("?" for _ in clean_ids)
                matched = conn.execute(
                    f"""
                    SELECT id FROM sync_cursors
                    WHERE tenant_id = ? AND connector_id = ?
                      AND status = 'active'
                      AND external_id IN ({id_ph})
                    ORDER BY last_synced_at DESC, id DESC
                    """,
                    [ctx.tenant_id, connector_id, *clean_ids],
                ).fetchall()
                matched_ids = [str(r["id"]) for r in matched]
                if not matched_ids:
                    return []

                now_iso = _iso(utc_now())
                m_ph = ",".join("?" for _ in matched_ids)
                conn.execute(
                    f"""
                    UPDATE sync_cursors
                    SET status = 'tombstoned', tombstoned_at = ?
                    WHERE tenant_id = ? AND connector_id = ?
                      AND status = 'active'
                      AND id IN ({m_ph})
                    """,
                    [now_iso, ctx.tenant_id, connector_id, *matched_ids],
                )
                conn.execute(
                    """
                    UPDATE sync_connectors
                    SET last_sync_at = ?, updated_at = ?
                    WHERE tenant_id = ? AND id = ?
                    """,
                    (now_iso, now_iso, ctx.tenant_id, connector_id),
                )
                rows = conn.execute(
                    f"""
                    SELECT * FROM sync_cursors
                    WHERE tenant_id = ? AND id IN ({m_ph})
                    ORDER BY last_synced_at DESC, id DESC
                    """,
                    [ctx.tenant_id, *matched_ids],
                ).fetchall()
                return [_row_to_sync_cursor(r) for r in rows]

    async def list_active_memories_by_source(
        self, ctx: RequestContext, space_id: str, source_id: str
    ) -> list[MemoryItem]:
        if not source_id:
            return []
        acl_sql, acl_params = _acl_clause(ctx, write=False)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memory_items m
                WHERE m.tenant_id = ? AND m.space_id = ?
                  AND m.status = 'active' AND m.valid_to IS NULL
                  AND {acl_sql}
                  AND EXISTS (
                      SELECT 1 FROM memory_provenance p
                      WHERE p.tenant_id = m.tenant_id
                        AND p.memory_id = m.id
                        AND p.source_id = ?
                  )
                ORDER BY m.recorded_at ASC, m.id ASC
                """,
                [ctx.tenant_id, space_id, *acl_params, source_id],
            ).fetchall()
            return self._hydrate_items(conn, ctx.tenant_id, rows)
