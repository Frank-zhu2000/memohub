"""Core domain models: bi-temporal facts, dual-layer profiles, 4-tier ACL, mem:// URI."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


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


class RequestContext(BaseModel):
    """Zero-trust identity envelope injected by gateway / auth middleware."""

    tenant_id: str = "local"
    user_id: str = "owner"
    agent_id: str = "default"
    roles: list[str] = Field(default_factory=lambda: ["owner"])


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


class ExtractedFact(BaseModel):
    text: str
    summary_l0: str = ""
    fact_type: FactType = FactType.WORLD
    uri_subpath: str = "experiences"
    valid_from: datetime | None = None
    confidence: float = 0.85
    supersedes_indices: list[int] = Field(default_factory=list)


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


class RetainResponse(BaseModel):
    operation_id: str
    source_id: str
    status: str = "accepted"
    pii_redacted: bool = False
    deduplicated: bool = False
    matched_rules: list[str] = Field(default_factory=list)


class RecallFilters(BaseModel):
    fact_types: list[FactType] | None = None
    visibilities: list[Visibility] | None = None
    min_confidence: float | None = None
    user_id: str | None = None
    agent_id: str | None = None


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


class RecallResponse(BaseModel):
    profile: UserProfile | None = None
    slots: list[MemorySlot] = Field(default_factory=list)
    items: list[MemoryItem] = Field(default_factory=list)
    used_tokens_estimate: int = 0
    degraded: bool = False
    truncated_count: int = 0
    latency_ms: float = 0.0


class SpaceConfigUpdateRequest(BaseModel):
    review_policy: ReviewPolicy | None = None
    review_require_self_approval: bool | None = None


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
