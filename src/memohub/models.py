"""Core domain models: bi-temporal facts, dual-layer profiles, 4-tier ACL, mem:// URI."""

import hashlib
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

MAX_ENTITY_TAGS = 5
MAX_TAG_LENGTH = 64
_MENTAL_MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def normalize_mental_model_slug(raw: str) -> str:
    """Validate and normalize a Mental Model slug (lowercase [a-z0-9][a-z0-9_-]{0,63})."""
    if not isinstance(raw, str):
        raise ValueError("Mental model slug must be a string")
    cleaned = unicodedata.normalize("NFKC", raw).strip().lower()
    if not cleaned or not _MENTAL_MODEL_SLUG_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid mental model slug {raw!r}; expected lowercase [a-z0-9][a-z0-9_-]{{0,63}}"
        )
    return cleaned


def normalize_tag(raw: str) -> str:
    """Normalize and validate a single entity tag (lowercase NFKC, 1..64 chars, no ctrl chars)."""
    if not isinstance(raw, str):
        raise ValueError("Tag must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc" for ch in raw):
        raise ValueError(f"Tag contains illegal control character: {raw!r}")
    normalized = unicodedata.normalize("NFKC", raw).strip().lower()
    if not normalized:
        raise ValueError("Tag must not be empty")
    if len(normalized) > MAX_TAG_LENGTH:
        raise ValueError(f"Tag length exceeds {MAX_TAG_LENGTH} characters: {normalized!r}")
    return normalized


def normalize_tags(
    tags: list[str] | None, *, max_tags: int | None = MAX_ENTITY_TAGS
) -> list[str]:
    """Normalize, deduplicate (order-preserving), and validate a list of tags."""
    if not tags:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        cleaned = normalize_tag(raw)
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    if max_tags is not None and len(result) > max_tags:
        raise ValueError(f"At most {max_tags} distinct tags are allowed (got {len(result)})")
    return result


def utc_now() -> datetime:
    return datetime.now(UTC)


class SpaceKind(StrEnum):
    PERSONAL = "personal"
    TEAM = "team"
    PROJECT = "project"
    INFRA = "infra"


class Visibility(StrEnum):
    PRIVATE = "private"
    TEAM = "team"
    RESTRICTED = "restricted"
    AGENT = "agent"


class MemoryLayer(StrEnum):
    L0_SOURCE = "L0_source"
    L1_FACT = "L1_fact"
    L2_OBSERVATION = "L2_observation"  # v0.2 consolidation
    L3_PROFILE = "L3_profile"


class FactType(StrEnum):
    WORLD = "world"
    EXPERIENCE = "experience"
    PREFERENCE = "preference"
    PROCEDURE = "procedure"


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    INVALIDATED = "invalidated"
    DELETED = "deleted"


class ExtractStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class AclPermission(StrEnum):
    READ = "read"
    WRITE = "write"
    ADMIN = "admin"


class UriTier(StrEnum):
    L0 = "L0"  # .abstract one-line summary
    L1 = "L1"  # .overview structured summary
    L2 = "L2"  # full content & provenance


class SlotValueType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    OBJECT = "object"
    ARRAY = "array"


class BusinessEventKind(StrEnum):
    ORDER = "order"
    TICKET = "ticket"
    GITHUB_CI = "github_ci"
    GENERIC = "generic"
    CLOUDEVENTS = "cloudevents"


class ReviewPolicy(StrEnum):
    NONE = "none"
    RESTRICTED_ONLY = "restricted_only"
    TEAM_AND_RESTRICTED = "team_and_restricted"
    ALL = "all"


class ReviewKind(StrEnum):
    MEMORY_ITEM = "memory_item"
    SLOT_UPDATE = "slot_update"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    RETRACTED = "retracted"


class LinkType(StrEnum):
    ENTITY_COOCCURRENCE = "entity_cooccurrence"
    CAUSAL = "causal"
    SUPERSEDES = "supersedes"
    RELATED = "related"
    EXTENDS = "extends"
    DERIVES = "derives"


class RequestContext(BaseModel):
    """Zero-trust identity envelope injected by gateway / auth middleware."""

    tenant_id: str = "local"
    user_id: str = "owner"
    agent_id: str = "default"
    roles: list[str] = Field(default_factory=lambda: ["owner"])
    scoped_space_id: str | None = None
    scoped_permissions: list[str] = Field(default_factory=list)


class SpaceRecord(BaseModel):
    id: str
    tenant_id: str
    kind: SpaceKind = SpaceKind.PERSONAL
    owner_id: str
    default_visibility: Visibility = Visibility.PRIVATE
    config: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class AclEntry(BaseModel):
    id: str
    tenant_id: str
    space_id: str
    resource_uri_prefix: str = "mem://"
    principal_id: str
    role: str = "member"
    permission: AclPermission = AclPermission.READ
    created_at: datetime = Field(default_factory=utc_now)


class MemorySource(BaseModel):
    id: str
    tenant_id: str
    space_id: str
    subject_id: str = "owner"
    agent_id: str = "default"
    kind: str = "conversation"
    external_ref: str | None = None
    content: str
    content_hash: str
    pii_redacted: bool = False
    matched_guard_rules: list[str] = Field(default_factory=list)
    trust_level: str = "normal"
    visibility: Visibility = Visibility.PRIVATE
    uri_hint: str | None = None
    occurred_at: datetime = Field(default_factory=utc_now)
    operation_id: str = ""
    extract_status: ExtractStatus = ExtractStatus.PENDING
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    deleted_at: datetime | None = None


class MemoryItem(BaseModel):
    id: str
    tenant_id: str
    space_id: str
    user_id: str
    agent_id: str = "default"
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str
    layer: MemoryLayer = MemoryLayer.L1_FACT
    fact_type: FactType = FactType.WORLD
    text: str
    summary_l0: str = ""
    content_hash: str = ""
    fts_tokens: str = ""
    attrs: dict[str, Any] = Field(default_factory=dict)

    # Bi-temporal timeline (Graphiti + Hindsight mentioned_at)
    valid_from: datetime = Field(default_factory=utc_now)
    valid_to: datetime | None = None
    recorded_at: datetime = Field(default_factory=utc_now)
    expired_at: datetime | None = None
    mentioned_at: datetime = Field(default_factory=utc_now)

    confidence: float = 0.85
    proof_count: int = 1
    status: MemoryStatus = MemoryStatus.ACTIVE
    source_ids: list[str] = Field(default_factory=list)
    extractor_model: str = ""
    prompt_version: str = "v1"
    version: int = 1


class MemoryRevision(BaseModel):
    id: str
    tenant_id: str
    memory_id: str
    action: str
    reason: str = ""
    actor_id: str = "system"
    before_json: dict[str, Any] | None = None
    after_json: dict[str, Any] | None = None
    created_at: datetime = Field(default_factory=utc_now)


class ExtractedRelationLink(BaseModel):
    """Typed relation edge emitted by extraction LLM pointing to an existing `[1]..[N]` fact."""

    target_index: int = Field(..., ge=1)
    link_type: Literal["causal", "extends", "derives", "supersedes"] = "extends"
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class ExtractedFact(BaseModel):
    text: str
    summary_l0: str = ""
    fact_type: FactType = FactType.WORLD
    uri_subpath: str = "experiences"
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    confidence: float = 0.85
    supersedes_indices: list[int] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    causal_parent_indices: list[int] = Field(default_factory=list)
    speaker_role: Literal["user", "assistant", "system"] | None = None
    relation_links: list[ExtractedRelationLink] = Field(default_factory=list)
    entity_types: dict[str, str] = Field(default_factory=dict)
    entity_aliases: dict[str, list[str]] = Field(default_factory=dict)


class SlotProposal(BaseModel):
    slot_index: int
    proposed_value: Any
    reason: str = ""
    confidence: float = 0.8


class ExtractionResult(BaseModel):
    add: list[ExtractedFact] = Field(default_factory=list)
    invalidate_indices: list[int] = Field(default_factory=list)
    profile_static: list[str] = Field(default_factory=list)
    profile_dynamic: list[str] = Field(default_factory=list)
    slot_proposals: list[SlotProposal] = Field(default_factory=list)


class UserProfile(BaseModel):
    """Supermemory + Memobase dual-layer fast-path profile (~50ms read)."""

    tenant_id: str
    space_id: str
    subject_id: str
    static_facts: list[str] = Field(default_factory=list)
    dynamic_context: list[str] = Field(default_factory=list)
    rendered_md: str = ""
    updated_at: datetime = Field(default_factory=utc_now)


class RetainRequest(BaseModel):
    content: str
    kind: str = "conversation"
    subject_id: str | None = None
    visibility: Visibility = Visibility.PRIVATE
    uri_hint: str | None = None
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    task_type: Literal["memory", "rag_only"] = "memory"
    tags: list[str] = Field(default_factory=list)
    external_ref: str | None = None
    title: str | None = None
    media_type: str = "text/markdown"
    supporting_context: str | None = Field(default=None, max_length=4000)
    speaker_role: Literal["user", "assistant", "system", "tool"] | None = None

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str]) -> list[str]:
        return normalize_tags(value, max_tags=MAX_ENTITY_TAGS)


class RetainResponse(BaseModel):
    operation_id: str
    source_id: str
    status: str = "accepted"
    pii_redacted: bool = False
    deduplicated: bool = False
    matched_rules: list[str] = Field(default_factory=list)
    task_type: Literal["memory", "rag_only"] = "memory"
    resource_id: str | None = None
    chunk_count: int = 0
    tags: list[str] = Field(default_factory=list)
    prefix_diff_applied: bool = False
    prefix_parent_source_id: str | None = None


class RecallFilters(BaseModel):
    fact_types: list[FactType] | None = None
    visibilities: list[Visibility] | None = None
    layers: list[MemoryLayer] | None = None
    min_confidence: float | None = None
    user_id: str | None = None
    agent_id: str | None = None
    tags: list[str] | None = None

    @field_validator("tags")
    @classmethod
    def _validate_filter_tags(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            return []
        return normalize_tags(value, max_tags=None)


class UriNode(BaseModel):
    uri: str
    name: str
    kind: Literal["dir", "file"]
    item_count: int = 0
    abstract_l0: str = ""
    memory_id: str | None = None


class ProfileUpdateRequest(BaseModel):
    static_facts: list[str] = Field(default_factory=list)
    dynamic_context: list[str] = Field(default_factory=list)
    merge: bool = False


class AclGrantRequest(BaseModel):
    principal_id: str
    resource_uri_prefix: str = "mem://"
    role: str = "member"
    permission: AclPermission = AclPermission.READ


class MdSyncRequest(BaseModel):
    space_id: str
    subject_id: str | None = None


class MdSyncResponse(BaseModel):
    profile: UserProfile
    source_id: str
    pii_redacted: bool = False
    matched_rules: list[str] = Field(default_factory=list)
    synced_files: list[str] = Field(default_factory=list)


class SlotSchemaSpec(BaseModel):
    value_type: SlotValueType
    allowed_values: list[Any] | None = None
    required_keys: list[str] | None = None


class MemorySlot(BaseModel):
    """Deterministic bi-temporal structured key-value slot with CAS versioning."""

    id: str
    tenant_id: str
    space_id: str
    subject_id: str
    slot_key: str
    value: Any
    value_type: SlotValueType
    schema_spec: SlotSchemaSpec | None = None
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str
    agent_id: str = "default"
    source_id: str | None = None
    valid_from: datetime = Field(default_factory=utc_now)
    valid_to: datetime | None = None
    recorded_at: datetime = Field(default_factory=utc_now)
    expired_at: datetime | None = None
    status: MemoryStatus = MemoryStatus.ACTIVE
    version: int = 1
    updated_by: str = "system"


class SlotUpsertRequest(BaseModel):
    subject_id: str | None = None
    value: Any
    value_type: SlotValueType | None = None
    schema_spec: SlotSchemaSpec | None = None
    visibility: Visibility | None = None
    expected_version: int | None = None
    valid_from: datetime | None = None
    reason: str = ""
    source_id: str | None = None


class SlotInvalidateRequest(BaseModel):
    subject_id: str | None = None
    valid_to: datetime | None = None
    expected_version: int | None = None
    reason: str = ""


class SlotListResponse(BaseModel):
    slots: list[MemorySlot] = Field(default_factory=list)


class BusinessEventRequest(BaseModel):
    adapter: BusinessEventKind = BusinessEventKind.GENERIC
    external_event_id: str
    subject_id: str | None = None
    visibility: Visibility | None = None
    occurred_at: datetime | None = None
    payload: dict[str, Any]
    enqueue_narrative: bool = False


class BusinessEventResponse(BaseModel):
    source_id: str
    external_event_id: str
    deduplicated: bool = False
    pii_redacted: bool = False
    matched_rules: list[str] = Field(default_factory=list)
    applied_slots: list[MemorySlot] = Field(default_factory=list)
    narrative_enqueued: bool = False
    cloudevent_id: str | None = None
    causal_links_created: int = 0
    event_memory_id: str | None = None


class MemoryResource(BaseModel):
    """Standalone RAG document resource stored outside memory_items (with v1.2 extension cols)."""

    id: str
    tenant_id: str
    space_id: str
    subject_id: str
    agent_id: str = "default"
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str
    title: str = ""
    summary_l0: str = ""
    outline_l1: str = ""
    content: str = ""
    content_hash: str
    char_count: int = 0
    line_count: int = 0
    chunk_count: int = 0
    pii_redacted: bool = False
    matched_guard_rules: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    media_type: str = "text/markdown"
    attachment_uri: str | None = None
    source_connector: str | None = None
    external_etag: str | None = None
    external_ref: str | None = None
    status: Literal["active", "deleted"] = "active"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    deleted_at: datetime | None = None


class ResourceChunk(BaseModel):
    """Line-numbered Markdown/text chunk belonging to a MemoryResource."""

    id: str
    tenant_id: str
    space_id: str
    resource_id: str
    subject_id: str
    agent_id: str = "default"
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str
    chunk_index: int = 0
    heading_breadcrumb: str = ""
    start_line: int = 1
    end_line: int = 1
    text: str
    fts_tokens: str = ""
    content_hash: str = ""
    tags: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)


class ResourceListResponse(BaseModel):
    resources: list[MemoryResource] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class ResourceDeleteResponse(BaseModel):
    resource_id: str
    deleted: bool = False
    deleted_chunks: int = 0
    deleted_tags: int = 0


class TagCountItem(BaseModel):
    tag: str
    count: int = 0
    memory_count: int = 0
    resource_count: int = 0


class TagListResponse(BaseModel):
    tags: list[TagCountItem] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class ParsedTimeWindow(BaseModel):
    start: datetime | None = None
    end: datetime | None = None
    label: str = ""
    matched_phrase: str = ""


class QueryIntentRoute(BaseModel):
    intent: Literal[
        "chitchat", "exact_slot", "resource_lookup", "memory_lookup", "hybrid"
    ] = "memory_lookup"
    short_circuited: bool = False
    time_window_applied: bool = False
    explicit_as_of_override: bool = False
    reason: str = ""


class GrepCandidate(BaseModel):
    """SQL-ACL-filtered candidate item supplied by StorageRepository to GrepService."""

    kind: Literal["memory", "resource", "ref", "slot"]
    item_id: str
    uri_path: str
    text: str
    start_line_offset: int = 1
    heading_breadcrumb: str = ""
    resource_id: str | None = None


class GrepRequest(BaseModel):
    space_id: str
    pattern: str
    uri_prefix: str = "mem://"
    regex: bool = False
    case_sensitive: bool = False
    as_of: datetime | None = None
    include_kinds: list[Literal["memory", "resource", "ref", "slot"]] | None = None
    limit: int = Field(default=50, ge=1, le=500)
    max_scan_items: int = Field(default=2000, ge=1, le=10000)


class GrepMatch(BaseModel):
    uri: str
    kind: Literal["memory", "resource", "ref", "slot"]
    item_id: str
    start_line: int
    end_line: int
    snippet: str
    match_count: int = 1
    heading_breadcrumb: str = ""


class GrepResponse(BaseModel):
    matches: list[GrepMatch] = Field(default_factory=list)
    total_matches: int = 0
    scanned_items: int = 0
    truncated: bool = False
    latency_ms: float = 0.0


class RecallRequest(BaseModel):
    query: str
    subject_id: str | None = None
    as_of: datetime | None = None
    budget_tokens: int = 2048
    top_k: int = 10
    include_profile: bool = True
    include_slots: bool = True
    uri_prefix: str | None = None
    filters: RecallFilters | None = None
    graph_hops: int = Field(default=0, ge=0, le=2)
    enable_rerank: bool | None = None
    search_mode: Literal["memories", "resources", "hybrid"] = "memories"
    session_id: str | None = None
    exclude_memory_ids: list[str] = Field(default_factory=list)
    max_per_source: int | None = Field(default=None, ge=1, le=100)
    enable_intent_short_circuit: bool = False


class RecallResponse(BaseModel):
    profile: UserProfile | None = None
    slots: list[MemorySlot] = Field(default_factory=list)
    items: list[MemoryItem] = Field(default_factory=list)
    resource_chunks: list[ResourceChunk] = Field(default_factory=list)
    used_tokens_estimate: int = 0
    degraded: bool = False
    truncated_count: int = 0
    latency_ms: float = 0.0
    graph_expanded_count: int = 0
    reranked: bool = False
    intent_route: QueryIntentRoute | None = None
    parsed_time_window: ParsedTimeWindow | None = None
    session_dedup_excluded_count: int = 0


class SpaceOntologySpec(BaseModel):
    """Lightweight space-level JSON ontology whitelist for entity types and relation types."""

    entity_types: list[str] = Field(default_factory=list)
    relation_types: list[str] = Field(default_factory=list)


class ProfileTemplateSection(BaseModel):
    """Single section in a lightweight space-level JSON profile template."""

    key: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=500)


class ProfileTemplateSpec(BaseModel):
    """Lightweight JSON template rendering structure for user_profiles."""

    sections: list[ProfileTemplateSection] = Field(default_factory=list)


class SpaceConfigUpdateRequest(BaseModel):
    review_policy: ReviewPolicy | None = None
    review_require_self_approval: bool | None = None
    extraction_guide: str | None = Field(default=None, max_length=2000)
    ontology: SpaceOntologySpec | None = None
    profile_template: ProfileTemplateSpec | None = None
    conflict_invalidation_min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class ReviewItem(BaseModel):
    """Pending, decided, or retracted review queue item for memory or slot mutations."""

    id: str
    tenant_id: str
    space_id: str
    subject_id: str
    kind: ReviewKind
    status: ReviewStatus = ReviewStatus.PENDING
    visibility: Visibility = Visibility.TEAM
    uri_path: str = ""
    target_key: str = ""
    expected_version: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    snapshot: dict[str, Any] = Field(default_factory=dict)
    submitted_by: str
    submitted_agent_id: str = "default"
    decided_by: str | None = None
    decision_reason: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    decided_at: datetime | None = None
    retracted_at: datetime | None = None


class ReviewSubmitRequest(BaseModel):
    kind: ReviewKind
    subject_id: str | None = None
    visibility: Visibility | None = None
    uri_path: str | None = None
    target_key: str = ""
    expected_version: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class ReviewDecisionRequest(BaseModel):
    reason: str = ""


class ReviewListResponse(BaseModel):
    reviews: list[ReviewItem] = Field(default_factory=list)


class EntityRecord(BaseModel):
    """Visibility-bucketed lightweight entity node for relational 1-2 hop graph."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    space_id: str
    visibility: Visibility = Visibility.PRIVATE
    owner_scope: str = ""
    user_id: str = ""
    agent_id: str = "default"
    uri_path: str = "mem://"
    name: str
    canonical_name: str
    entity_type: str = "concept"
    mention_count: int = 1
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MemoryLink(BaseModel):
    """Directed or associative edge between two memory items in the relational light graph."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    space_id: str
    from_memory_id: str
    to_memory_id: str
    link_type: LinkType
    entity_id: str = ""
    weight: float = Field(default=1.0, gt=0.0)
    created_at: datetime = Field(default_factory=utc_now)


class GraphNodeSummary(BaseModel):
    """Compact authorized memory node projection returned in GraphQueryResponse."""

    id: str
    space_id: str
    user_id: str
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str = "mem://"
    layer: MemoryLayer = MemoryLayer.L1_FACT
    category: str = FactType.WORLD.value
    content: str
    status: MemoryStatus = MemoryStatus.ACTIVE
    valid_from: datetime = Field(default_factory=utc_now)
    valid_to: datetime | None = None
    version: int = 1

    @classmethod
    def from_memory_item(cls, item: MemoryItem) -> "GraphNodeSummary":
        """Project a full authorized MemoryItem into a compact GraphNodeSummary."""
        return cls(
            id=item.id,
            space_id=item.space_id,
            user_id=item.user_id,
            visibility=item.visibility,
            uri_path=item.uri_path,
            layer=item.layer,
            category=item.fact_type.value,
            content=item.text,
            status=item.status,
            valid_from=item.valid_from,
            valid_to=item.valid_to,
            version=item.version,
        )


class GraphQueryResponse(BaseModel):
    """Authorized relational light-graph subgraph query response."""

    space_id: str
    hops: int
    entities: list[EntityRecord] = Field(default_factory=list)
    links: list[MemoryLink] = Field(default_factory=list)
    nodes: list[GraphNodeSummary] = Field(default_factory=list)


class ConsolidatedObservation(BaseModel):
    """Single synthesized L2 observation candidate returned by consolidation LLM."""

    text: str
    summary_l0: str = ""
    parent_indices: list[int] = Field(default_factory=list)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    action: Literal["create", "corroborate", "refine", "correct"] = "create"
    target_observation_index: int | None = Field(default=None, ge=1)
    track: Literal["observation", "procedure"] = "observation"


class ConsolidationResult(BaseModel):
    """Structured consolidation output returned by ModelRouter.consolidate."""

    observations: list[ConsolidatedObservation] = Field(default_factory=list)


class DreamRequest(BaseModel):
    """Request payload for triggering visibility-bucketed Dream consolidation."""

    min_facts: int | None = Field(default=None, ge=2, le=50)
    dry_run: bool = False
    visibility: Visibility | None = None


class DreamBucketSummary(BaseModel):
    """Per-visibility-bucket execution summary returned in DreamResponse."""

    visibility: Visibility
    owner_scope: str
    track: Literal["observation", "procedure"] = "observation"
    action: Literal["create", "corroborate", "refine", "correct", "none"] = "none"
    active_l1_count: int = 0
    deduped_count: int = 0
    decay_updated_count: int = 0
    observation_id: str | None = None
    review_id: str | None = None
    status: Literal[
        "consolidated",
        "corroborated",
        "refined",
        "corrected",
        "queued_for_review",
        "skipped_idempotent",
        "skipped_below_threshold",
        "dry_run",
        "aborted_conflict",
        "aborted_erasure",
        "no_output",
    ]


class DreamResponse(BaseModel):
    """Aggregate response returned by POST /v1/spaces/{space_id}/dream."""

    space_id: str
    dry_run: bool = False
    buckets_scanned: int = 0
    deduped_facts: int = 0
    decay_updated: int = 0
    observations_created: int = 0
    observations_corroborated: int = 0
    observations_refined: int = 0
    observations_corrected: int = 0
    procedures_evolved: int = 0
    mental_models_refreshed: int = 0
    skipped_buckets: int = 0
    aborted_buckets: int = 0
    buckets: list[DreamBucketSummary] = Field(default_factory=list)
    latency_ms: float = 0.0


class ReflectRequest(BaseModel):
    """Request payload for bounded <=3-hop read-only-by-default Reflect synthesis Q&A."""

    query: str = Field(..., min_length=1)
    subject_id: str | None = None
    as_of: datetime | None = None
    budget_tokens: int = Field(default=3072, ge=128, le=16384)
    max_hops: int = Field(default=2, ge=0, le=3)
    top_k: int = Field(default=8, ge=1, le=30)
    include_profile: bool = True
    include_slots: bool = True
    uri_prefix: str | None = None
    filters: RecallFilters | None = None
    enable_rerank: bool | None = None
    save_as_observation: bool = False
    visibility: Visibility | None = None


class ReflectCitation(BaseModel):
    """Verified provenance citation mapped back from a 1..M integer evidence index."""

    index: int = Field(..., ge=1)
    kind: Literal["memory", "observation", "slot", "profile", "source"]
    memory_id: str | None = None
    slot_key: str | None = None
    source_id: str | None = None
    uri_path: str | None = None
    visibility: Visibility | None = None
    excerpt: str = ""


class ReflectSynthesisResult(BaseModel):
    """Structured synthesis output returned by ModelRouter.reflect."""

    answer: str
    cited_indices: list[int] = Field(default_factory=list)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)

    @field_validator("cited_indices", mode="before")
    @classmethod
    def _strip_bool_indices(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [item for item in value if not isinstance(item, bool)]
        return value


class ReflectResponse(BaseModel):
    """Response returned by POST /v1/spaces/{space_id}/reflect."""

    space_id: str
    answer: str
    citations: list[ReflectCitation] = Field(default_factory=list)
    evidence_count: int = 0
    hops_executed: int = 0
    saved_observation_id: str | None = None
    review_id: str | None = None
    used_tokens_estimate: int = 0
    degraded: bool = False
    latency_ms: float = 0.0


def compute_subject_key_hash(tenant_id: str, subject_id: str) -> str:
    """Compute domain-separated SHA-256 hash so subject_keys never stores plaintext subject_id."""
    return hashlib.sha256(f"{tenant_id}\x00{subject_id}".encode()).hexdigest()


class SubjectKeyStatus(StrEnum):
    ACTIVE = "active"
    DESTROYED = "destroyed"


class SubjectKeyRecord(BaseModel):
    """Per-subject envelope-encrypted DEK record (zero plaintext subject PII)."""

    id: str = Field(default_factory=lambda: f"skey_{uuid.uuid4().hex[:16]}")
    tenant_id: str
    subject_id_hash: str
    key_version: int = Field(default=1, ge=1)
    kms_provider: Literal["local", "http"] = "local"
    kek_id: str = "master-v1"
    wrapped_dek: str
    dek_nonce: str
    status: SubjectKeyStatus = SubjectKeyStatus.ACTIVE
    created_at: datetime = Field(default_factory=utc_now)
    destroyed_at: datetime | None = None


class ColdArchiveBlob(BaseModel):
    """DB source-of-truth pointer and cryptographic hashes for an S3-archived L0 MemorySource."""

    source_id: str
    tenant_id: str
    space_id: str
    subject_id: str
    object_key: str
    archive_uri: str
    key_id: str
    ciphertext_sha256: str
    plaintext_sha256: str
    plaintext_bytes: int = Field(ge=0)
    ciphertext_bytes: int = Field(ge=0)
    archived_at: datetime = Field(default_factory=utc_now)


class ArchiveRequest(BaseModel):
    """Request body for POST /v1/spaces/{space_id}/archive."""

    older_than_days: int = Field(default=0, ge=0, le=3650)
    include_offloaded: bool = True
    limit: int = Field(default=100, ge=1, le=1000)


class ArchiveResponse(BaseModel):
    """Response returned by POST /v1/spaces/{space_id}/archive."""

    space_id: str
    archive_enabled: bool
    scanned_sources: int = 0
    archived_count: int = 0
    skipped_count: int = 0
    archived_bytes: int = 0


class ErasureStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"


class ErasureImpactPreview(BaseModel):
    """Read-only zero-side-effect preview of records/objects affected by subject erasure."""

    space_id: str | None = None
    subject_id_hash: str
    db_counts: dict[str, int] = Field(default_factory=dict)
    redis_cache_keys: int = 0
    s3_archive_objects: int = 0
    active_subject_keys: int = 0
    md_files: int = 0
    total_affected: int = 0


class PostScanVerificationResult(BaseModel):
    """Independent post-erasure zero-residue scan report across all storage layers."""

    db_residue: dict[str, int] = Field(default_factory=dict)
    active_subject_keys_residue: int = 0
    redis_cache_keys_residue: int = 0
    s3_archive_objects_residue: int = 0
    md_files_residue: int = 0
    total_residue: int = 0
    verified_zero: bool = False
    scanned_at: datetime = Field(default_factory=utc_now)


class DeletionCertificate(BaseModel):
    """Tamper-evident HMAC-SHA256 signed Right-to-be-Forgotten compliance certificate (zero PII)."""

    request_id: str
    tenant_id: str
    space_id: str | None = None
    subject_id_hash: str
    requested_by: str
    reason: str = ""
    status: ErasureStatus = ErasureStatus.COMPLETED
    erased_counts: dict[str, int] = Field(default_factory=dict)
    destroyed_key_ids: list[str] = Field(default_factory=list)
    key_destroyed: bool = False
    post_scan: PostScanVerificationResult
    issued_at: datetime = Field(default_factory=utc_now)
    certificate_sha256: str = ""
    signature_algorithm: str = "hmac-sha256"
    signing_key_id: str = "erasure-hmac-v1"
    signature: str = ""
    certificate_archive_uri: str | None = None


class ErasureRequestRecord(BaseModel):
    """Persisted immutable audit row in erasure_requests (zero plaintext subject_id)."""

    id: str = Field(default_factory=lambda: f"erase_{uuid.uuid4().hex[:16]}")
    tenant_id: str
    space_id: str = ""
    subject_id_hash: str
    requested_by: str
    reason: str = ""
    status: ErasureStatus = ErasureStatus.COMPLETED
    erased_counts: dict[str, int] = Field(default_factory=dict)
    post_scan: PostScanVerificationResult
    destroyed_key_ids: list[str] = Field(default_factory=list)
    certificate: dict[str, Any] = Field(default_factory=dict)
    certificate_sha256: str
    signature_algorithm: str = "hmac-sha256"
    signing_key_id: str = "erasure-hmac-v1"
    signature: str
    created_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime = Field(default_factory=utc_now)


class ErasureExecuteRequest(BaseModel):
    """Request body for POST /v1/subjects/{subject_id}/erasure."""

    space_id: str | None = None
    dry_run: bool = False
    reason: str = Field(default="", max_length=500)


class ErasureExecuteResponse(BaseModel):
    """Response returned by POST /v1/subjects/{subject_id}/erasure."""

    dry_run: bool
    subject_id_hash: str
    space_id: str | None = None
    preview: ErasureImpactPreview | None = None
    request_id: str | None = None
    erased: dict[str, int] | None = None
    post_scan: PostScanVerificationResult | None = None
    certificate: DeletionCertificate | None = None


class ErasureRequestListResponse(BaseModel):
    """List response for GET /v1/erasure-requests."""

    requests: list[ErasureRequestRecord] = Field(default_factory=list)


class CertificateVerifyResponse(BaseModel):
    """Verification result returned by POST /v1/erasure-requests/{request_id}:verify."""

    request_id: str
    valid: bool
    tampered: bool
    verified_zero_residue: bool
    signature_algorithm: str
    signing_key_id: str
    reason: str = ""
    archive_verified: bool | None = None


class UsageOperation(StrEnum):
    EXTRACT = "extract"
    CONSOLIDATE = "consolidate"
    REFLECT = "reflect"
    EMBED = "embed"
    RERANK = "rerank"
    COMPACT = "compact"
    ROUTE = "route"
    VLM = "vlm"
    PARSE = "parse"
    ASR = "asr"


class QuotaDimension(StrEnum):
    QPS = "qps"
    MONTHLY_TOKENS = "monthly_tokens"
    ACTIVE_MEMORIES = "active_memories"
    STORAGE_BYTES = "storage_bytes"


class TenantQuotaRecord(BaseModel):
    """Per-tenant real-time quota limits; null fields mean unlimited."""

    tenant_id: str
    max_qps: int | None = Field(default=None, ge=1)
    monthly_token_budget: int | None = Field(default=None, ge=1)
    max_active_memories: int | None = Field(default=None, ge=1)
    max_storage_bytes: int | None = Field(default=None, ge=1)
    updated_by: str = ""
    updated_at: datetime = Field(default_factory=utc_now)


class TenantQuotaUpdateRequest(BaseModel):
    """Request body for PUT /v1/tenants/{tenant_id}/quotas."""

    max_qps: int | None = Field(default=None, ge=1)
    monthly_token_budget: int | None = Field(default=None, ge=1)
    max_active_memories: int | None = Field(default=None, ge=1)
    max_storage_bytes: int | None = Field(default=None, ge=1)


class UsageLedgerEntry(BaseModel):
    """Immutable tenant/space/operation/model usage and cost record (zero subject PII)."""

    id: str = Field(default_factory=lambda: f"usage_{uuid.uuid4().hex[:16]}")
    tenant_id: str
    space_id: str = ""
    operation: UsageOperation
    model: str = ""
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    estimated: bool = False
    latency_ms: float = Field(default=0.0, ge=0.0)
    created_at: datetime = Field(default_factory=utc_now)


class UsageBreakdownItem(BaseModel):
    """Aggregated token and USD cost breakdown bucket (by operation, model, space, or day)."""

    key: str
    call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    estimated_calls: int = 0


class TenantResourceUsage(BaseModel):
    """Live tenant resource consumption against active-memory, storage, and monthly budgets."""

    active_memories: int = 0
    storage_bytes: int = 0
    current_month_tokens: int = 0
    current_month_cost_usd: float = 0.0


class TenantUsageSummaryResponse(BaseModel):
    """Response returned by GET /v1/tenants/{tenant_id}/usage."""

    tenant_id: str
    from_ts: datetime | None = None
    to_ts: datetime | None = None
    space_id: str | None = None
    operation: UsageOperation | None = None
    total_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    estimated_calls: int = 0
    by_operation: list[UsageBreakdownItem] = Field(default_factory=list)
    by_model: list[UsageBreakdownItem] = Field(default_factory=list)
    by_space: list[UsageBreakdownItem] = Field(default_factory=list)
    by_day: list[UsageBreakdownItem] = Field(default_factory=list)
    current_quota: TenantQuotaRecord | None = None
    current_resources: TenantResourceUsage | None = None


class MentalModelRecord(BaseModel):
    """Standing zero-LLM topic page scoped strictly to a single visibility bucket."""

    id: str = Field(default_factory=lambda: f"mm_{uuid.uuid4().hex[:12]}")
    tenant_id: str
    space_id: str
    slug: str
    title: str
    topic_query: str
    visibility: Visibility = Visibility.PRIVATE
    owner_scope: str = ""
    user_id: str = ""
    agent_id: str = "default"
    uri_path: str = "mem://"
    summary_md: str = ""
    source_memory_ids: list[str] = Field(default_factory=list)
    evidence_count: int = 0
    version: int = 1
    refreshed_at: datetime = Field(default_factory=utc_now)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    cache_hit: bool = False

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        return normalize_mental_model_slug(value)


class MentalModelCreateRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/mental-models."""

    slug: str
    title: str = Field(..., min_length=1, max_length=200)
    topic_query: str = Field(..., min_length=1, max_length=500)
    visibility: Visibility = Visibility.PRIVATE
    uri_prefix: str | None = None
    top_k: int = Field(default=12, ge=1, le=50)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        return normalize_mental_model_slug(value)


class MentalModelListResponse(BaseModel):
    """Response payload for GET /v1/spaces/{space_id}/mental-models."""

    space_id: str
    mental_models: list[MentalModelRecord] = Field(default_factory=list)


class MentalModelDeleteResponse(BaseModel):
    """Response payload for DELETE /v1/spaces/{space_id}/mental-models/{slug}."""

    space_id: str
    slug: str
    deleted: bool = False


class EntityAliasRecord(BaseModel):
    """Same-visibility-bucket alias pointing to a canonical EntityRecord."""

    id: str = Field(default_factory=lambda: f"ealias_{uuid.uuid4().hex[:12]}")
    tenant_id: str
    space_id: str
    visibility: Visibility = Visibility.PRIVATE
    owner_scope: str = ""
    user_id: str = ""
    agent_id: str = "default"
    uri_path: str = "mem://"
    entity_id: str
    alias_name: str
    canonical_alias: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class EntityAliasCreateRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/entity-aliases."""

    entity_id: str = Field(..., min_length=1)
    alias_name: str = Field(..., min_length=1, max_length=128)


class EntityAliasListResponse(BaseModel):
    """Response payload for GET /v1/spaces/{space_id}/entity-aliases."""

    space_id: str
    aliases: list[EntityAliasRecord] = Field(default_factory=list)


class MemoryFeedbackRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/memories/{memory_id}:feedback."""

    signal: Literal["positive", "negative"]
    reason: str = Field(default="", max_length=500)


class MemoryFeedbackResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/memories/{memory_id}:feedback."""

    memory_id: str
    signal: Literal["positive", "negative"]
    feedback_positive: int = 0
    feedback_negative: int = 0
    feedback_weight: float = 1.0


class MemoryInvalidateRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/memories/{memory_id}:invalidate."""

    valid_to: datetime | None = None
    reason: str = Field(default="", max_length=500)


class MemoryInvalidateResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/memories/{memory_id}:invalidate."""

    memory_id: str
    invalidated: bool = False
    retracted_observation_ids: list[str] = Field(default_factory=list)
    recalculated_observation_ids: list[str] = Field(default_factory=list)


class SemanticForgetRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/memories:semantic-forget (dry_run=True)."""

    query: str = Field(..., min_length=1, max_length=1000)
    subject_id: str | None = None
    uri_prefix: str | None = None
    limit: int = Field(default=10, ge=1, le=50)
    dry_run: bool = True
    reason: str = Field(default="", max_length=500)


class SemanticForgetCandidate(BaseModel):
    """Matched authorized memory candidate returned by semantic-forget preview or execution."""

    memory_id: str
    uri_path: str
    visibility: Visibility
    fact_type: FactType
    summary_l0: str = ""
    text: str


class SemanticForgetResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/memories:semantic-forget."""

    space_id: str
    dry_run: bool
    matched_count: int = 0
    forgotten_count: int = 0
    candidates: list[SemanticForgetCandidate] = Field(default_factory=list)
    affected_observation_ids: list[str] = Field(default_factory=list)
    retracted_observation_ids: list[str] = Field(default_factory=list)
    recalculated_observation_ids: list[str] = Field(default_factory=list)


class InsightsListResponse(BaseModel):
    """Same-bucket read-only insights response for GET /v1/spaces/{space_id}/insights."""

    space_id: str
    insights: list[MemoryItem] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


# ---------------------------------------------------------------------------
# v1.1-M3: Space-Scoped API Keys, Goal-Aware Compaction, Governance Ops
# ---------------------------------------------------------------------------

ScopedKeyPermission = Literal["read", "write", "admin"]


class ScopedApiKeyRecord(BaseModel):
    """Persisted space-scoped API key record (SHA-256 hash only; zero plaintext)."""

    id: str = Field(default_factory=lambda: f"skey_api_{uuid.uuid4().hex[:16]}")
    tenant_id: str
    space_id: str
    name: str
    key_prefix: str
    key_hash: str
    permissions: list[ScopedKeyPermission] = Field(default_factory=lambda: ["read", "write"])
    created_by: str
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)


class ScopedApiKeySummary(BaseModel):
    """Safe public metadata for a space-scoped API key (never exposes plaintext or key_hash)."""

    id: str
    tenant_id: str
    space_id: str
    name: str
    key_prefix: str
    permissions: list[ScopedKeyPermission] = Field(default_factory=list)
    created_by: str
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime

    @classmethod
    def from_record(cls, rec: ScopedApiKeyRecord) -> "ScopedApiKeySummary":
        return cls(
            id=rec.id,
            tenant_id=rec.tenant_id,
            space_id=rec.space_id,
            name=rec.name,
            key_prefix=rec.key_prefix,
            permissions=list(rec.permissions),
            created_by=rec.created_by,
            expires_at=rec.expires_at,
            revoked_at=rec.revoked_at,
            created_at=rec.created_at,
        )


class ScopedApiKeyCreateRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/keys."""

    name: str = Field(..., min_length=1, max_length=120)
    permissions: list[ScopedKeyPermission] = Field(default_factory=lambda: ["read", "write"])
    expires_at: datetime | None = None


class ScopedApiKeyCreateResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/keys (returns plaintext key ONCE)."""

    key: ScopedApiKeySummary
    api_key: str


class ScopedApiKeyListResponse(BaseModel):
    """Response payload for GET /v1/spaces/{space_id}/keys."""

    space_id: str
    keys: list[ScopedApiKeySummary] = Field(default_factory=list)


class ScopedApiKeyRevokeResponse(BaseModel):
    """Response payload for DELETE /v1/spaces/{space_id}/keys/{key_id}."""

    space_id: str
    key_id: str
    revoked: bool = False


class CompactionMessage(BaseModel):
    """Input message turn for goal-aware context compaction."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str
    pinned: bool = False
    tool_name: str | None = None
    message_id: str | None = None


class CompactContextRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/compact-context."""

    messages: list[CompactionMessage] = Field(..., min_length=1, max_length=500)
    goal: str = Field(default="", max_length=2000)
    next_action: str = Field(default="", max_length=1000)
    budget_tokens: int = Field(default=2048, ge=128, le=65536)
    keep_recent_turns: int = Field(default=4, ge=0, le=50)
    subject_id: str | None = None
    visibility: Visibility | None = None
    offload_min_chars: int = Field(default=240, ge=32, le=100000)
    use_decision_model: bool = False


class CompactedMessage(BaseModel):
    """Output turn after goal-aware compaction."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str
    pinned: bool = False
    tool_name: str | None = None
    message_id: str | None = None
    status: Literal["kept", "offloaded", "dropped"] = "kept"
    ref_uri: str | None = None
    source_id: str | None = None
    score: float = 1.0


class OffloadedRefSummary(BaseModel):
    """Audit summary of a compacted message offloaded to a recoverable mem://.../refs/*.md."""

    source_id: str
    uri_path: str
    original_chars: int
    pii_redacted: bool = False
    matched_rules: list[str] = Field(default_factory=list)


class CompactContextResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/compact-context."""

    space_id: str
    messages: list[CompactedMessage] = Field(default_factory=list)
    offloaded_refs: list[OffloadedRefSummary] = Field(default_factory=list)
    original_tokens_estimate: int = 0
    compacted_tokens_estimate: int = 0
    protected_count: int = 0
    offloaded_count: int = 0
    dropped_count: int = 0
    decision_model_used: bool = False


class MemoryUpdateRequest(BaseModel):
    """Request payload for PATCH /v1/memories/{memory_id}."""

    text: str | None = Field(default=None, min_length=1, max_length=8000)
    summary_l0: str | None = Field(default=None, max_length=500)
    reason: str = Field(default="", max_length=500)
    attrs_patch: dict[str, Any] | None = None


class MemoryRollbackRequest(BaseModel):
    """Request payload for POST /v1/memories/{memory_id}:rollback."""

    revision_id: str | None = None
    reason: str = Field(default="", max_length=500)


class ReExtractRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/re-extract (dry_run=True default)."""

    from_prompt_version: str = Field(..., min_length=1, max_length=64)
    subject_id: str | None = None
    dry_run: bool = True
    limit: int = Field(default=50, ge=1, le=200)


class ReExtractResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/re-extract."""

    space_id: str
    from_prompt_version: str
    target_prompt_version: str
    dry_run: bool
    matched_memory_count: int = 0
    matched_source_count: int = 0
    re_extracted_sources: int = 0
    superseded_memory_ids: list[str] = Field(default_factory=list)
    created_memory_ids: list[str] = Field(default_factory=list)
    skipped_count: int = 0


# ==================== v1.2-M1: Multimodal Attachments ====================


class AttachmentModality(StrEnum):
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"


class AttachmentParseStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


AttachmentIngestMode = Literal["rag_only", "memory", "both"]
AttachmentParseMode = Literal["sync", "async", "auto"]


class AttachmentRecord(BaseModel):
    """Governed multimodal attachment metadata record (symmetric SQLite + PG FORCE RLS)."""

    id: str
    tenant_id: str
    space_id: str
    subject_id: str
    agent_id: str = "default"
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str
    filename: str
    media_type: str
    modality: AttachmentModality
    byte_size: int = 0
    sha256: str = ""
    storage_backend: Literal["local", "s3"] = "local"
    blob_uri: str = ""
    encrypted: bool = False
    kek_id: str | None = None
    subject_key_hash: str | None = None
    ingest_mode: AttachmentIngestMode = "rag_only"
    parse_mode: Literal["sync", "async"] = "sync"
    parse_status: AttachmentParseStatus = AttachmentParseStatus.PENDING
    parser_provider: str = ""
    extracted_text: str = ""
    summary_l0: str = ""
    pii_redacted: bool = False
    matched_guard_rules: list[str] = Field(default_factory=list)
    parse_error: str | None = None
    resource_id: str | None = None
    source_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "deleted"] = "active"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    deleted_at: datetime | None = None


class ParsedAttachmentResult(BaseModel):
    """Normalized output contract returned by pluggable multimodal parsers."""

    text: str
    summary_l0: str = ""
    parser_provider: str
    media_type: str
    modality: AttachmentModality
    usage_operation: UsageOperation | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_name: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class AttachmentIngestResponse(BaseModel):
    """Response payload for POST /v1/spaces/{space_id}/attachments."""

    attachment: AttachmentRecord
    deduplicated: bool = False
    chunk_count: int = 0
    operation_id: str | None = None


class AttachmentListResponse(BaseModel):
    """Response payload for GET /v1/spaces/{space_id}/attachments."""

    space_id: str
    attachments: list[AttachmentRecord] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class AttachmentDeleteResponse(BaseModel):
    """Response payload for DELETE /v1/attachments/{attachment_id}."""

    attachment_id: str
    deleted: bool
    blob_deleted: bool = False
    resource_deleted: bool = False


class AttachmentReparseRequest(BaseModel):
    """Request payload for POST /v1/attachments/{attachment_id}:reparse."""

    ingest_mode: AttachmentIngestMode | None = None
    parse_mode: AttachmentParseMode = "sync"
    prompt_hint: str | None = Field(default=None, max_length=1000)


# ── v1.2-M2: External Sync Connectors, Cursors & CloudEvents 1.0 ──

_CREDENTIAL_REF_RE = re.compile(r"^env:[A-Z][A-Z0-9_]{0,127}\Z")
_FORBIDDEN_CONFIG_SECRET_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "app_secret",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "private_key",
        "authorization",
        "cookie",
        "bearer",
    }
)


_FORBIDDEN_CONFIG_SECRET_STEMS = (
    "password",
    "passwd",
    "secret",
    "private_key",
    "api_key",
    "apikey",
    "access_key",
    "token",
    "authorization",
    "cookie",
    "bearer",
)
_BENIGN_TOKEN_CONFIG_KEYS = frozenset(
    {
        "max_tokens",
        "token_limit",
        "token_budget",
        "budget_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "tokens_per_chunk",
    }
)


def validate_credential_ref(ref: str | None) -> str | None:
    """Enforce zero-plaintext credential_ref: only None or 'env:<UPPER_SNAKE_VAR>'."""
    if ref is None:
        return None
    cleaned = ref.strip()
    if not cleaned:
        return None
    if not _CREDENTIAL_REF_RE.fullmatch(cleaned):
        raise ValueError(
            "credential_ref must use 'env:<ENV_VAR_NAME>' syntax (plaintext tokens are forbidden)."
        )
    return cleaned


def validate_connector_config_no_secrets(config: dict[str, Any]) -> dict[str, Any]:
    """Recursively reject plaintext secrets or invalid *_ref values in connector config."""

    def _walk(obj: Any, path: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_l = str(k).strip().lower()
                loc = f"{path}.{k}" if path else str(k)
                if key_l in _BENIGN_TOKEN_CONFIG_KEYS:
                    _walk(v, loc)
                    continue
                is_secret_key = key_l in _FORBIDDEN_CONFIG_SECRET_KEYS or any(
                    stem in key_l for stem in _FORBIDDEN_CONFIG_SECRET_STEMS
                )
                if is_secret_key:
                    if key_l.endswith("_ref"):
                        if v is not None:
                            if not isinstance(v, str):
                                raise ValueError(
                                    f"Connector config key {loc!r} must be an 'env:<VAR>' string."
                                )
                            validate_credential_ref(v)
                        continue
                    raise ValueError(
                        f"Connector config key {loc!r} looks like a plaintext secret; "
                        "use credential_ref='env:<VAR_NAME>' instead."
                    )
                _walk(v, loc)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")

    _walk(config)
    return dict(config)


class ConnectorKind(StrEnum):
    WATCH = "watch"
    GIT = "git"
    GITHUB = "github"
    FEISHU = "feishu"
    CLOUDEVENTS = "cloudevents"


class ConnectorStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    ERROR = "error"


class SyncCursorStatus(StrEnum):
    ACTIVE = "active"
    TOMBSTONED = "tombstoned"
    ERROR = "error"


class SyncConnectorRecord(BaseModel):
    """Governed external sync connector registration (zero plaintext secrets in DB)."""

    id: str
    tenant_id: str
    space_id: str
    subject_id: str
    agent_id: str = "default"
    kind: ConnectorKind
    name: str
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str = "mem://connectors/"
    credential_ref: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    status: ConnectorStatus = ConnectorStatus.ACTIVE
    last_sync_at: datetime | None = None
    last_error: str | None = None
    cursor_count: int = 0
    created_by: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("credential_ref")
    @classmethod
    def _check_cred_ref(cls, value: str | None) -> str | None:
        return validate_credential_ref(value)

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_connector_config_no_secrets(value)


class SyncCursorRecord(BaseModel):
    """Per-external-item incremental sync cursor & tombstone ledger entry."""

    id: str
    tenant_id: str
    connector_id: str
    space_id: str
    subject_id: str
    external_id: str
    external_etag: str = ""
    content_sha256: str = ""
    resource_id: str | None = None
    attachment_id: str | None = None
    source_id: str | None = None
    uri_path: str = ""
    status: SyncCursorStatus = SyncCursorStatus.ACTIVE
    last_synced_at: datetime = Field(default_factory=utc_now)
    tombstoned_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConnectorCreateRequest(BaseModel):
    """Request payload for POST /v1/spaces/{space_id}/connectors."""

    kind: ConnectorKind
    name: str = Field(min_length=1, max_length=128)
    subject_id: str | None = None
    visibility: Visibility = Visibility.PRIVATE
    uri_path: str = Field(default="mem://connectors/", max_length=512)
    credential_ref: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("credential_ref")
    @classmethod
    def _check_cred_ref(cls, value: str | None) -> str | None:
        return validate_credential_ref(value)

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_connector_config_no_secrets(value)


class ConnectorListResponse(BaseModel):
    """Response payload for GET /v1/spaces/{space_id}/connectors."""

    space_id: str
    connectors: list[SyncConnectorRecord] = Field(default_factory=list)
    total: int = 0
    limit: int = 100
    offset: int = 0


class ConnectorDeleteResponse(BaseModel):
    """Response payload for DELETE /v1/connectors/{connector_id}."""

    connector_id: str
    deleted: bool


class SyncCursorUpsertRequest(BaseModel):
    """Request payload for PUT /v1/connectors/{connector_id}/cursors."""

    external_id: str = Field(min_length=1, max_length=512)
    external_etag: str = Field(default="", max_length=256)
    content_sha256: str = Field(default="", max_length=128)
    resource_id: str | None = None
    attachment_id: str | None = None
    source_id: str | None = None
    uri_path: str = Field(default="", max_length=512)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SyncCursorListResponse(BaseModel):
    """Response payload for GET /v1/connectors/{connector_id}/cursors."""

    connector_id: str
    cursors: list[SyncCursorRecord] = Field(default_factory=list)
    total: int = 0
    limit: int = 500
    offset: int = 0


class SyncTombstoneRequest(BaseModel):
    """Request payload for POST /v1/connectors/{connector_id}:tombstone."""

    external_ids: list[str] = Field(min_length=1, max_length=500)
    reason: str = Field(default="upstream_deleted", max_length=256)


class SyncTombstoneResponse(BaseModel):
    """Response payload for POST /v1/connectors/{connector_id}:tombstone."""

    connector_id: str
    tombstoned_cursors: int = 0
    deleted_resources: int = 0
    deleted_attachments: int = 0
    invalidated_memories: int = 0
    retracted_observations: int = 0
    recalculated_observations: int = 0


class CloudEventEnvelope(BaseModel):
    """CNCF CloudEvents 1.0 structured JSON envelope with optional causal extensions."""

    specversion: Literal["1.0"] = "1.0"
    id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=512)
    type: str = Field(min_length=1, max_length=256)
    subject: str | None = Field(default=None, max_length=256)
    time: datetime | None = None
    datacontenttype: str | None = Field(default="application/json", max_length=128)
    data: dict[str, Any] = Field(default_factory=dict)
    causationid: str | None = Field(default=None, max_length=256)
    correlationid: str | None = Field(default=None, max_length=256)
    visibility: Visibility | None = None
    enqueue_narrative: bool = False
