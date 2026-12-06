"""Abstract StorageRepository defining the single-core dual-profile contract."""

import hashlib
import json
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from memohub.exceptions import InvalidInputError
from memohub.models import (
    AclEntry,
    AttachmentIngestMode,
    AttachmentModality,
    AttachmentParseStatus,
    AttachmentRecord,
    ColdArchiveBlob,
    ConnectorKind,
    EntityAliasRecord,
    EntityRecord,
    ErasureRequestRecord,
    ExtractStatus,
    GrepCandidate,
    MemoryItem,
    MemoryLink,
    MemoryResource,
    MemoryRevision,
    MemorySlot,
    MemorySource,
    MentalModelRecord,
    RecallFilters,
    RequestContext,
    ResourceChunk,
    ReviewItem,
    ReviewKind,
    ReviewPolicy,
    ReviewStatus,
    ScopedApiKeyRecord,
    SlotSchemaSpec,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SyncConnectorRecord,
    SyncCursorRecord,
    SyncCursorStatus,
    TagCountItem,
    TenantQuotaRecord,
    TenantResourceUsage,
    TenantUsageSummaryResponse,
    UsageLedgerEntry,
    UsageOperation,
    UserProfile,
    Visibility,
    validate_connector_config_no_secrets,
    validate_credential_ref,
)

_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ENTITY_STRIP_CHARS = (
    " \t\r\n\u3000"
    "'\"`“”‘’《》「」『』【】〈〉"
    "()[]{}<>.,;:!?，。；：！？、~*-—–·"
)
_ENTITY_MAX_LEN = 120
_RESTRICTED_LEAF_SUFFIXES = (".md", ".txt", ".json", ".yaml", ".yml", ".log")


def normalize_entity_name(name: str) -> str:
    """Normalize entity display text into a canonical lookup key.

    Steps:
    1. Apply Unicode NFKC normalization and collapse internal whitespace.
    2. Strip surrounding whitespace, quotes, brackets, and separating punctuation
       while preserving meaningful internal tokens (e.g. ``Node.js``, ``C++``, ``C#``).
    3. Lowercase via ``casefold()`` and cap length at 120 characters.
    4. Require at least one alphanumeric/CJK character, and minimum length >= 1 for CJK
       or >= 2 for ASCII/Latin strings; return ``""`` otherwise.
    """
    if not isinstance(name, str):
        return ""
    normalized = unicodedata.normalize("NFKC", name)
    collapsed = re.sub(r"\s+", " ", normalized).strip(_ENTITY_STRIP_CHARS)
    cleaned = collapsed.casefold()
    if len(cleaned) > _ENTITY_MAX_LEN:
        cleaned = cleaned[:_ENTITY_MAX_LEN].strip(_ENTITY_STRIP_CHARS)
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return ""
    if _CJK_CHAR_RE.search(cleaned) is None and len(cleaned) < 2:
        return ""
    return cleaned


def normalize_restricted_uri_bucket(uri_path: str) -> str:
    """Extract the canonical ``mem://`` directory prefix for restricted entity bucketing.

    Leaf files (such as ``*.md``) map to their parent directory, trailing slashes are
    stripped, ``..`` segments are safely resolved within ``mem://``, and empty or
    non-``mem://`` inputs fall back to ``"mem://"``.
    """
    if not isinstance(uri_path, str):
        return "mem://"
    raw = uri_path.strip().replace("\\", "/")
    if not raw:
        return "mem://"
    lowered = raw.lower()
    if lowered.startswith("mem://"):
        rest = raw[6:]
    elif "://" in raw:
        return "mem://"
    elif lowered.startswith("mem:"):
        rest = raw[4:]
    else:
        rest = raw

    had_trailing_slash = rest.endswith("/")
    segments: list[str] = []
    for seg in rest.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if segments:
                segments.pop()
            continue
        segments.append(seg)

    if not segments:
        return "mem://"
    if not had_trailing_slash and segments[-1].lower().endswith(_RESTRICTED_LEAF_SUFFIXES):
        segments.pop()
    if not segments:
        return "mem://"
    return f"mem://{'/'.join(segments)}"


def compute_entity_owner_scope(
    visibility: Visibility,
    *,
    user_id: str,
    agent_id: str,
    uri_path: str,
) -> str:
    """Compute the visibility-bucket partition key (``owner_scope``) for an entity node."""
    vis = Visibility(visibility)
    if vis == Visibility.PRIVATE:
        return f"user:{user_id}"
    if vis == Visibility.AGENT:
        return f"agent:{agent_id}"
    if vis == Visibility.RESTRICTED:
        return f"uri:{normalize_restricted_uri_bucket(uri_path)}"
    return "team"


def compute_bucket_fingerprint(items: list[MemoryItem]) -> str:
    """Compute a deterministic SHA-256 fingerprint over sorted ``(id, version, content_hash)``.

    Any item addition, removal, version increment, or content_hash mutation changes the
    digest, while ``attrs["decay_weight"]``-only refreshes preserve the fingerprint so
    repeated Dream runs remain idempotent.
    """
    rows = sorted((item.id, int(item.version), item.content_hash) for item in items)
    payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _as_utc(dt: datetime) -> datetime:
    """Interpret naive datetimes as UTC and normalize aware datetimes to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def compute_decay_weight(
    recorded_at: datetime,
    *,
    now: datetime | None = None,
    half_life_days: float = 30.0,
    floor: float = 0.25,
) -> float:
    """Compute deterministic exponential time-decay weight clamped to ``[floor, 1.0]``."""
    if half_life_days <= 0.0:
        raise ValueError("half_life_days must be > 0")
    if not (0.0 <= floor <= 1.0):
        raise ValueError("floor must be within [0.0, 1.0]")
    now_utc = _as_utc(now) if now is not None else datetime.now(UTC)
    rec_utc = _as_utc(recorded_at)
    age_days = max(0.0, (now_utc - rec_utc).total_seconds() / 86400.0)
    raw = 0.5 ** (age_days / half_life_days)
    return round(max(floor, min(1.0, raw)), 4)


def build_observation_uri(
    space_id: str,
    visibility: Visibility,
    *,
    user_id: str,
    agent_id: str,
    uri_path: str,
    obs_id: str,
) -> str:
    """Build the canonical ``mem://`` observation URI preserving 4-tier ACL prefix invariants."""
    vis = Visibility(visibility)
    if space_id == "personal" or space_id.startswith("personal:"):
        return f"mem://personal/{user_id}/observations/{obs_id}.md"
    if vis == Visibility.RESTRICTED:
        bucket = normalize_restricted_uri_bucket(uri_path)
        if bucket == "mem://":
            return f"mem://observations/{obs_id}.md"
        return f"{bucket.rstrip('/')}/observations/{obs_id}.md"
    if vis == Visibility.PRIVATE:
        return f"mem://private/{user_id}/observations/{obs_id}.md"
    if vis == Visibility.AGENT:
        return f"mem://agent/{agent_id}/observations/{obs_id}.md"
    space_slug = re.sub(r"/+", "/", space_id.replace("\\", "/").replace(":", "/")).strip("/")
    if not space_slug:
        return f"mem://team/observations/{obs_id}.md"
    if space_slug == "team" or space_slug.startswith("team/"):
        return f"mem://{space_slug}/observations/{obs_id}.md"
    return f"mem://team/{space_slug}/observations/{obs_id}.md"


def _validate_ref_uri_segment(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInputError(f"{field_name} must be a non-empty string")
    cleaned = value.strip()
    if (
        cleaned in {".", ".."}
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
    ):
        raise InvalidInputError(f"Invalid {field_name} for ref URI: {value!r}")
    return cleaned


def build_ref_uri(
    space_id: str,
    visibility: Visibility,
    *,
    user_id: str,
    agent_id: str,
    uri_hint: str | None,
    source_id: str,
) -> str:
    """Build the canonical ``mem://`` offloaded reference URI preserving 4-tier ACL prefixes."""
    clean_sid = _validate_ref_uri_segment(source_id, "source_id")
    vis = Visibility(visibility)
    if space_id == "personal" or space_id.startswith("personal:"):
        clean_uid = _validate_ref_uri_segment(user_id, "user_id")
        return f"mem://personal/{clean_uid}/refs/{clean_sid}.md"
    if vis == Visibility.RESTRICTED:
        bucket = normalize_restricted_uri_bucket(uri_hint or "mem://")
        if bucket == "mem://":
            return f"mem://refs/{clean_sid}.md"
        return f"{bucket.rstrip('/')}/refs/{clean_sid}.md"
    if vis == Visibility.PRIVATE:
        clean_uid = _validate_ref_uri_segment(user_id, "user_id")
        return f"mem://private/{clean_uid}/refs/{clean_sid}.md"
    if vis == Visibility.AGENT:
        clean_aid = _validate_ref_uri_segment(agent_id, "agent_id")
        return f"mem://agent/{clean_aid}/refs/{clean_sid}.md"
    space_slug = re.sub(r"/+", "/", space_id.replace("\\", "/").replace(":", "/")).strip("/")
    if not space_slug:
        return f"mem://team/refs/{clean_sid}.md"
    if space_slug == "team" or space_slug.startswith("team/"):
        return f"mem://{space_slug}/refs/{clean_sid}.md"
    return f"mem://team/{space_slug}/refs/{clean_sid}.md"


def build_mental_model_uri(
    space_id: str,
    visibility: Visibility,
    *,
    user_id: str,
    agent_id: str,
    uri_prefix: str | None,
    slug: str,
) -> str:
    """Build canonical ``mem://`` URI for a standing Mental Model preserving 4-tier ACL prefix."""
    clean_slug = _validate_ref_uri_segment(slug, "slug")
    vis = Visibility(visibility)
    if space_id == "personal" or space_id.startswith("personal:"):
        clean_uid = _validate_ref_uri_segment(user_id, "user_id")
        return f"mem://personal/{clean_uid}/mental-models/{clean_slug}.md"
    if vis == Visibility.RESTRICTED:
        bucket = normalize_restricted_uri_bucket(uri_prefix or "mem://")
        if bucket == "mem://":
            return f"mem://mental-models/{clean_slug}.md"
        return f"{bucket.rstrip('/')}/mental-models/{clean_slug}.md"
    if vis == Visibility.PRIVATE:
        clean_uid = _validate_ref_uri_segment(user_id, "user_id")
        return f"mem://private/{clean_uid}/mental-models/{clean_slug}.md"
    if vis == Visibility.AGENT:
        clean_aid = _validate_ref_uri_segment(agent_id, "agent_id")
        return f"mem://agent/{clean_aid}/mental-models/{clean_slug}.md"
    space_slug = re.sub(r"/+", "/", space_id.replace("\\", "/").replace(":", "/")).strip("/")
    if not space_slug:
        return f"mem://team/mental-models/{clean_slug}.md"
    if space_slug == "team" or space_slug.startswith("team/"):
        return f"mem://{space_slug}/mental-models/{clean_slug}.md"
    return f"mem://team/{space_slug}/mental-models/{clean_slug}.md"


def validate_slot_write_preconditions(ctx: RequestContext, slot: MemorySlot) -> None:
    """Verify tenant, PRIVATE subject, and AGENT caller identity before slot mutation."""
    if slot.tenant_id != ctx.tenant_id:
        raise PermissionError("Cross-tenant slot write denied")
    if slot.visibility == Visibility.PRIVATE and slot.subject_id != ctx.user_id:
        raise PermissionError("Cannot write another user's private slot")
    if slot.visibility == Visibility.AGENT and slot.agent_id != ctx.agent_id:
        raise PermissionError("Cannot write another agent's slot")


def validate_resource_write_preconditions(ctx: RequestContext, resource: MemoryResource) -> None:
    """Verify tenant, PRIVATE subject, and AGENT caller identity before resource mutation."""
    if resource.tenant_id != ctx.tenant_id:
        raise PermissionError("Cross-tenant resource write denied")
    if resource.visibility == Visibility.PRIVATE and resource.subject_id != ctx.user_id:
        raise PermissionError("Cannot write another user's private resource")
    if resource.visibility == Visibility.AGENT and resource.agent_id != ctx.agent_id:
        raise PermissionError("Cannot write another agent's resource")


def validate_attachment_write_preconditions(
    ctx: RequestContext, att: AttachmentRecord
) -> None:
    """Verify tenant, PRIVATE subject, and AGENT caller identity before attachment mutation."""
    if att.tenant_id != ctx.tenant_id:
        raise PermissionError("Cross-tenant attachment write denied")
    if att.visibility == Visibility.PRIVATE and att.subject_id != ctx.user_id:
        raise PermissionError("Cannot write another user's private attachment")
    if att.visibility == Visibility.AGENT and att.agent_id != ctx.agent_id:
        raise PermissionError("Cannot write another agent's attachment")


def validate_connector_write_preconditions(
    ctx: RequestContext, connector: SyncConnectorRecord
) -> None:
    """Verify zero-plaintext secrets, tenant, PRIVATE subject, and AGENT caller identity."""
    try:
        validate_credential_ref(connector.credential_ref)
        validate_connector_config_no_secrets(connector.config)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc
    if not connector.name or not connector.name.strip():
        raise InvalidInputError("Connector name must not be empty")
    if connector.tenant_id != ctx.tenant_id:
        raise PermissionError("Cross-tenant connector write denied")
    if connector.visibility == Visibility.PRIVATE and connector.subject_id != ctx.user_id:
        raise PermissionError("Cannot write another user's private connector")
    if connector.visibility == Visibility.AGENT and connector.agent_id != ctx.agent_id:
        raise PermissionError("Cannot write another agent's connector")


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


def eval_review_approver_access(
    ctx: RequestContext, space_id: str, space_row: Any | None
) -> bool:
    """Evaluate space-level review approver authorization (owner, admin role, or ADMIN ACL)."""
    is_admin = "admin" in ctx.roles
    if space_row is None:
        if space_id == "personal" or space_id.startswith("personal:"):
            return space_id == f"personal:{ctx.user_id}" or (
                space_id == "personal" and is_admin
            )
        return is_admin
    if space_row["kind"] == SpaceKind.PERSONAL.value:
        return bool(space_row["owner_id"] == ctx.user_id)
    has_admin_acl = bool(
        space_row["has_admin_acl"]
        if "has_admin_acl" in space_row.keys()
        else False
    )
    return is_admin or bool(space_row["owner_id"] == ctx.user_id) or has_admin_acl


def can_approve_review_item(
    ctx: RequestContext,
    review_visibility: Visibility,
    review_subject_id: str,
    space_is_approver: bool,
) -> bool:
    """Enforce AGENTS.md §2.3: private proposals are owner-only even against admin/owner."""
    if review_visibility == Visibility.PRIVATE:
        return ctx.user_id == review_subject_id
    return space_is_approver


def effective_review_policy(space: SpaceRecord | None, space_id: str) -> ReviewPolicy:
    """Resolve effective ReviewPolicy from SpaceRecord.config with space-kind defaults."""
    if space is not None:
        raw = space.config.get("review_policy")
        if isinstance(raw, str):
            try:
                return ReviewPolicy(raw)
            except ValueError:
                pass
        if space.kind == SpaceKind.PERSONAL:
            return ReviewPolicy.NONE
        return ReviewPolicy.RESTRICTED_ONLY
    if space_id == "personal" or space_id.startswith("personal:"):
        return ReviewPolicy.NONE
    return ReviewPolicy.RESTRICTED_ONLY


def requires_review(
    policy: ReviewPolicy,
    visibility: Visibility,
    *,
    is_slot_conflict: bool,
    actor_is_approver: bool,
    require_self_approval: bool = False,
) -> bool:
    """Decide whether a batch-extracted fact or slot conflict must route to review_queue."""
    if is_slot_conflict:
        return True
    if visibility == Visibility.PRIVATE:
        return False
    if actor_is_approver and not require_self_approval:
        return False
    if policy == ReviewPolicy.NONE:
        return False
    if policy == ReviewPolicy.RESTRICTED_ONLY:
        return visibility == Visibility.RESTRICTED
    if policy == ReviewPolicy.TEAM_AND_RESTRICTED:
        return visibility in {Visibility.TEAM, Visibility.RESTRICTED}
    if policy == ReviewPolicy.ALL:
        return visibility in {Visibility.TEAM, Visibility.RESTRICTED, Visibility.AGENT}
    return False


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
    """Return True if RecallFilters specifies an empty fact_types, visibilities, layers, or tags."""
    if filters is None:
        return False
    return (
        (filters.fact_types is not None and not filters.fact_types)
        or (filters.visibilities is not None and not filters.visibilities)
        or (filters.layers is not None and not filters.layers)
        or (filters.tags is not None and not filters.tags)
    )


def build_recall_filter_sql(
    filters: RecallFilters | None, *, pg: bool
) -> tuple[list[str], list[Any]]:
    """Build SQL-pushed WHERE predicates and parameters for RecallFilters on memory_items (m)."""
    if filters is None:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []
    placeholder = "%s" if pg else "?"
    for col, enums in (
        ("m.fact_type", filters.fact_types),
        ("m.visibility", filters.visibilities),
        ("m.layer", filters.layers),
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
    if filters.tags is not None:
        tag_vals = list(dict.fromkeys(filters.tags))
        if not tag_vals:
            clauses.append("1 = 0")
        elif pg:
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = m.tenant_id "
                "AND mt.target_kind = 'memory' "
                "AND mt.target_id = m.id "
                "AND mt.tag = ANY(%s)"
                ")"
            )
            params.append(tag_vals)
        else:
            ph = ",".join("?" for _ in tag_vals)
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = m.tenant_id "
                "AND mt.target_kind = 'memory' "
                "AND mt.target_id = m.id "
                f"AND mt.tag IN ({ph})"
                ")"
            )
            params.extend(tag_vals)
    return clauses, params


def build_resource_filter_sql(
    filters: RecallFilters | None, *, pg: bool
) -> tuple[list[str], list[Any]]:
    """Build SQL-pushed WHERE predicates and parameters for RecallFilters on resource_chunks (c)."""
    if filters is None:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []
    placeholder = "%s" if pg else "?"
    if filters.visibilities is not None:
        vals = list(dict.fromkeys(e.value for e in filters.visibilities))
        if not vals:
            clauses.append("1 = 0")
        elif pg:
            clauses.append("c.visibility = ANY(%s)")
            params.append(vals)
        else:
            ph = ",".join("?" for _ in vals)
            clauses.append(f"c.visibility IN ({ph})")
            params.extend(vals)
    if filters.user_id is not None:
        clauses.append(f"c.subject_id = {placeholder}")
        params.append(filters.user_id)
    if filters.agent_id is not None:
        clauses.append(f"c.agent_id = {placeholder}")
        params.append(filters.agent_id)
    if filters.tags is not None:
        tag_vals = list(dict.fromkeys(filters.tags))
        if not tag_vals:
            clauses.append("1 = 0")
        elif pg:
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = c.tenant_id "
                "AND mt.target_kind = 'resource' "
                "AND mt.target_id = c.resource_id "
                "AND mt.tag = ANY(%s)"
                ")"
            )
            params.append(tag_vals)
        else:
            ph = ",".join("?" for _ in tag_vals)
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM memory_tags mt "
                "WHERE mt.tenant_id = c.tenant_id "
                "AND mt.target_kind = 'resource' "
                "AND mt.target_id = c.resource_id "
                f"AND mt.tag IN ({ph})"
                ")"
            )
            params.extend(tag_vals)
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

    @abstractmethod
    async def update_space_config(
        self,
        ctx: RequestContext,
        space_id: str,
        config_patch: dict[str, Any],
    ) -> SpaceRecord:
        """Persist validated space config updates (enforcing owner/admin/ADMIN-ACL access)."""

    @abstractmethod
    async def is_space_approver(self, ctx: RequestContext, space_id: str) -> bool:
        """Return whether caller is an authorized reviewer/approver for shared items in space."""

    @abstractmethod
    async def create_review(self, ctx: RequestContext, review: ReviewItem) -> ReviewItem:
        """Persist a new pending review_queue item under tenant/space isolation."""

    @abstractmethod
    async def get_review(
        self, ctx: RequestContext, space_id: str, review_id: str
    ) -> ReviewItem | None:
        """Fetch a single review item if visible to caller (hiding other users' private items)."""

    @abstractmethod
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
        """List review_queue items visible to caller via SQL-pushed tenant & privacy predicates."""

    @abstractmethod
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
        """Atomically transition a review item and apply/retract materialized memory or slot."""

    @abstractmethod
    async def upsert_entity(self, ctx: RequestContext, entity: EntityRecord) -> EntityRecord:
        """Idempotently upsert a visibility-bucketed entity node and bump mention_count."""

    @abstractmethod
    async def upsert_memory_link(self, ctx: RequestContext, link: MemoryLink) -> MemoryLink:
        """Idempotently upsert a light-graph edge between two memory items."""

    @abstractmethod
    async def find_recent_memories_for_entity(
        self,
        ctx: RequestContext,
        space_id: str,
        entity_id: str,
        *,
        exclude_memory_id: str | None = None,
        limit: int = 5,
    ) -> list[str]:
        """Return recent authorized active memory IDs linked to entity_id in the same bucket."""

    @abstractmethod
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
        """Expand 1-2 hop graph neighbors with per-hop SQL-pushed ACL, filters, and as_of."""

    @abstractmethod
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
        """Query authorized subgraph of entities, memory_links, and memory_items via SQL ACL."""

    @abstractmethod
    async def list_active_l1_for_dream(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 500,
    ) -> list[MemoryItem]:
        """List caller-writable active L1 facts in space_id for Dream bucket consolidation."""

    @abstractmethod
    async def update_memory_decay_weights(
        self,
        ctx: RequestContext,
        space_id: str,
        weights: dict[str, float],
    ) -> int:
        """Update attrs.decay_weight on caller-writable active memories without bumping version."""

    @abstractmethod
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
        """Atomically commit an L2_observation after bucket lock and parent version verification."""

    @abstractmethod
    async def list_active_spaces_for_dream(
        self,
        ctx: RequestContext,
        *,
        limit: int = 100,
    ) -> list[SpaceRecord]:
        """List tenant-scoped active spaces eligible for background Dream consolidation."""

    @abstractmethod
    async def get_active_subject_key(
        self, ctx: RequestContext, subject_id: str
    ) -> SubjectKeyRecord | None:
        """Fetch the active envelope-encrypted DEK record for (ctx.tenant_id, subject_id)."""

    @abstractmethod
    async def get_subject_key_by_id(
        self, ctx: RequestContext, key_id: str
    ) -> SubjectKeyRecord | None:
        """Fetch a subject key record (active or destroyed) by ID within ctx.tenant_id."""

    @abstractmethod
    async def create_subject_key(
        self, ctx: RequestContext, key: SubjectKeyRecord
    ) -> SubjectKeyRecord:
        """Persist a wrapped subject DEK record, auto-incrementing key_version after prior keys."""

    @abstractmethod
    async def destroy_subject_keys(
        self, ctx: RequestContext, subject_id: str
    ) -> int:
        """Zero wrapped_dek/dek_nonce and mark active subject_keys destroyed (crypto-shredding)."""

    @abstractmethod
    async def list_archivable_sources(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        older_than_days: int = 0,
        include_offloaded: bool = True,
        limit: int = 100,
    ) -> list[MemorySource]:
        """List done, unarchived L0 sources eligible for cold archiving (owner/admin only)."""

    @abstractmethod
    async def mark_source_archived(
        self,
        ctx: RequestContext,
        blob: ColdArchiveBlob,
        *,
        placeholder: str,
        new_subject_key: SubjectKeyRecord | None = None,
    ) -> bool:
        """Atomically record optional subject key, cold_archive_blobs & source placeholder."""

    @abstractmethod
    async def get_cold_archive_blobs(
        self, ctx: RequestContext, source_ids: list[str]
    ) -> dict[str, ColdArchiveBlob]:
        """Batch fetch cold archive metadata pointers for source_ids within ctx.tenant_id."""

    @abstractmethod
    async def list_subject_archive_blobs(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[ColdArchiveBlob]:
        """List archive blobs slated for deletion when eval_subject_erase_access authorizes."""

    @abstractmethod
    async def preview_subject_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        """Pure read-only preview of row counts that cascade_erase_subject would delete."""

    @abstractmethod
    async def verify_subject_erasure_residue(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        """Independent read-only post-scan verifying zero remaining rows across all 25 tables."""

    @abstractmethod
    async def list_active_subject_key_ids(
        self, ctx: RequestContext, subject_id: str
    ) -> list[str]:
        """List active subject_keys IDs for (ctx.tenant_id, subject_id) via subject_id_hash."""

    @abstractmethod
    async def save_erasure_request(
        self, ctx: RequestContext, record: ErasureRequestRecord
    ) -> ErasureRequestRecord:
        """Persist an immutable zero-PII erasure_requests audit & certificate row."""

    @abstractmethod
    async def get_erasure_request(
        self, ctx: RequestContext, request_id: str
    ) -> ErasureRequestRecord | None:
        """Fetch an erasure_requests record enforcing SQL-pushed tenant & caller visibility."""

    @abstractmethod
    async def list_erasure_requests(
        self,
        ctx: RequestContext,
        *,
        space_id: str | None = None,
        limit: int = 50,
    ) -> list[ErasureRequestRecord]:
        """List visible erasure_requests ordered by created_at DESC, id DESC."""

    @abstractmethod
    async def get_tenant_quota(self, tenant_id: str) -> TenantQuotaRecord | None:
        """Fetch configured per-tenant resource quotas, or None if unset."""

    @abstractmethod
    async def upsert_tenant_quota(self, quota: TenantQuotaRecord) -> TenantQuotaRecord:
        """Insert or update per-tenant resource quotas by tenant_id and return stored record."""

    @abstractmethod
    async def record_usage_entry(self, entry: UsageLedgerEntry) -> UsageLedgerEntry:
        """Append an immutable zero-PII model usage and cost record into usage_ledger."""

    @abstractmethod
    async def query_usage_summary(
        self,
        tenant_id: str,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        space_id: str | None = None,
        operation: UsageOperation | None = None,
    ) -> TenantUsageSummaryResponse:
        """Aggregate tenant usage_ledger totals and breakdowns with optional filters."""

    @abstractmethod
    async def get_tenant_resource_usage(
        self,
        tenant_id: str,
        *,
        month_start: datetime,
    ) -> TenantResourceUsage:
        """Compute live tenant active memories, UTF-8 storage bytes, and monthly token/cost."""

    @abstractmethod
    async def save_resource_with_chunks(
        self,
        ctx: RequestContext,
        resource: MemoryResource,
        chunks: list[ResourceChunk],
        embeddings: list[list[float]],
        tags: list[str] | None = None,
    ) -> tuple[MemoryResource, bool]:
        """Atomically persist a MemoryResource, its ResourceChunks, vectors, FTS, and tags."""

    @abstractmethod
    async def get_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> MemoryResource | None:
        """Fetch an active MemoryResource enforcing tenant isolation and 4-tier SQL ACL."""

    @abstractmethod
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
        """List authorized MemoryResources with optional URI/tag/as_of filters and pagination."""

    @abstractmethod
    async def list_resource_chunks(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> list[ResourceChunk]:
        """List ordered ResourceChunks for a resource enforcing 4-tier SQL ACL."""

    @abstractmethod
    async def delete_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> dict[str, int] | None:
        """Enforce write/delete ACL and delete a resource, its chunks, indexes, and tags."""

    @abstractmethod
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
        """SQL-pushed ACL, RecallFilters & Vector+BM25 RRF retrieval over resource_chunks."""

    @abstractmethod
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
        """Idempotently attach normalized tags to a memory item or resource."""

    @abstractmethod
    async def list_space_tags(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        prefix: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TagCountItem], int]:
        """Aggregate distinct tags visible to caller in space_id via SQL-pushed 4-tier ACL."""

    @abstractmethod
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
        """Fetch SQL-ACL-filtered grep candidates across memories, resources, refs, and slots."""

    @abstractmethod
    async def get_latest_source_for_external_ref(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        external_ref: str,
    ) -> MemorySource | None:
        """Fetch the latest active L0 source for (tenant, space, subject, external_ref)."""

    @abstractmethod
    async def upsert_mental_model(
        self, ctx: RequestContext, model: MentalModelRecord
    ) -> MentalModelRecord:
        """Atomically create or update a standing Mental Model inside its visibility bucket."""

    @abstractmethod
    async def get_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> MentalModelRecord | None:
        """Fetch a Mental Model by slug enforcing tenant isolation and SQL-pushed 4-tier ACL."""

    @abstractmethod
    async def list_mental_models(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MentalModelRecord]:
        """List authorized Mental Models in a space enforcing SQL-pushed 4-tier ACL."""

    @abstractmethod
    async def delete_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> bool:
        """Enforce write ACL and delete a Mental Model by slug."""

    @abstractmethod
    async def upsert_entity_alias(
        self, ctx: RequestContext, alias: EntityAliasRecord
    ) -> EntityAliasRecord:
        """Idempotently register an alias for an entity inside the same visibility bucket."""

    @abstractmethod
    async def resolve_entity_alias(
        self,
        ctx: RequestContext,
        space_id: str,
        visibility: Visibility,
        owner_scope: str,
        canonical_alias: str,
    ) -> EntityRecord | None:
        """Resolve a canonical alias within a single (tenant, space, visibility, owner_scope)."""

    @abstractmethod
    async def list_entity_aliases(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity_id: str | None = None,
    ) -> list[EntityAliasRecord]:
        """List authorized EntityAliasRecords in a space enforcing SQL-pushed 4-tier ACL."""

    @abstractmethod
    async def find_observations_by_parent_memory(
        self, ctx: RequestContext, space_id: str, parent_memory_id: str
    ) -> list[MemoryItem]:
        """Find active L2_observation rows depending on parent_memory_id via provenance/attrs."""

    @abstractmethod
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
        """Atomically update active memory text/attrs/embedding with memory_revisions audit."""

    @abstractmethod
    async def create_scoped_api_key(
        self, ctx: RequestContext, record: ScopedApiKeyRecord
    ) -> ScopedApiKeyRecord:
        """Persist a new space-scoped API key (SHA-256 hash only) enforcing space ACL."""

    @abstractmethod
    async def get_scoped_api_key_by_hash(
        self, tenant_id: str, key_hash: str
    ) -> ScopedApiKeyRecord | None:
        """Fetch a space-scoped API key by (tenant_id, key_hash) enforcing tenant RLS."""

    @abstractmethod
    async def list_scoped_api_keys(
        self, ctx: RequestContext, space_id: str
    ) -> list[ScopedApiKeyRecord]:
        """List space-scoped API keys in a space enforcing space management ACL."""

    @abstractmethod
    async def revoke_scoped_api_key(
        self, ctx: RequestContext, space_id: str, key_id: str
    ) -> bool:
        """Revoke a space-scoped API key (setting revoked_at) enforcing space management ACL."""

    @abstractmethod
    async def insert_attachment(
        self, ctx: RequestContext, att: AttachmentRecord
    ) -> AttachmentRecord:
        """Persist a new AttachmentRecord enforcing tenant isolation and 4-tier write ACL."""

    @abstractmethod
    async def get_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> AttachmentRecord | None:
        """Fetch an active AttachmentRecord enforcing tenant isolation and 4-tier SQL ACL."""

    @abstractmethod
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
        """Fetch an active AttachmentRecord by (tenant, space, subject, sha256) with 4-tier ACL."""

    @abstractmethod
    async def can_write_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        """Return True iff caller satisfies personal-space owner + item-level write ACL."""

    @abstractmethod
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
        """List active authorized AttachmentRecords in space_id with SQL-pushed 4-tier ACL."""

    @abstractmethod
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
        """Atomically update parse lifecycle fields on an active AttachmentRecord."""

    @abstractmethod
    async def soft_delete_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> bool:
        """Enforce write ACL and soft-delete an active AttachmentRecord."""

    @abstractmethod
    async def list_subject_attachments_for_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> list[AttachmentRecord]:
        """List subject AttachmentRecords slated for erasure under eval_subject_erase_access."""

    @abstractmethod
    async def upsert_sync_connector(
        self, ctx: RequestContext, connector: SyncConnectorRecord
    ) -> SyncConnectorRecord:
        """Upsert a governed SyncConnectorRecord by (tenant, space, kind, name) with ACL checks."""

    @abstractmethod
    async def get_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> SyncConnectorRecord | None:
        """Fetch a SyncConnectorRecord enforcing SQL-pushed 4-tier ACL with live cursor_count."""

    @abstractmethod
    async def list_sync_connectors(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        kind: ConnectorKind | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SyncConnectorRecord], int]:
        """List authorized SyncConnectorRecords in space_id with SQL 4-tier ACL and cursor_count."""

    @abstractmethod
    async def delete_sync_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> bool:
        """Enforce write ACL and atomically delete child sync_cursors and the connector row."""

    @abstractmethod
    async def upsert_sync_cursor(
        self,
        ctx: RequestContext,
        cursor: SyncCursorRecord,
        *,
        validate_refs: bool = False,
    ) -> SyncCursorRecord:
        """Verify parent connector write ACL, upsert cursor active state, and bump last_sync_at."""

    @abstractmethod
    async def list_sync_cursors(
        self,
        ctx: RequestContext,
        connector_id: str,
        *,
        status: SyncCursorStatus | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> tuple[list[SyncCursorRecord], int]:
        """List cursors for a readable parent connector ordered by last_synced_at DESC, id DESC."""

    @abstractmethod
    async def tombstone_sync_cursors(
        self, ctx: RequestContext, connector_id: str, external_ids: list[str]
    ) -> list[SyncCursorRecord]:
        """Verify parent connector write ACL, tombstone active cursors, and return newly marked."""

    @abstractmethod
    async def list_active_memories_by_source(
        self, ctx: RequestContext, space_id: str, source_id: str
    ) -> list[MemoryItem]:
        """List active (valid_to IS NULL) MemoryItems linked to source_id under SQL 4-tier ACL."""
