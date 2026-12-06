"""MemoHubEngine: orchestrates retain (202 async), buffer flush, fast-path profile & recall."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from memohub.config import Settings
from memohub.core.attachment_store import AttachmentBlobStore, build_attachment_blob_store
from memohub.core.buffer_worker import (
    ExtractionBufferWorker,
    _fact_md5,
    extract_bounded_entities,
    merge_profile_entries,
)
from memohub.core.cache_lock import (
    DistributedLockBackend,
    HotCacheBackend,
    build_cache_and_lock,
)
from memohub.core.cold_archive import (
    ColdArchiveBackend,
    build_archive_backend,
    decrypt_archive_payload,
    encrypt_archive_payload,
)
from memohub.core.compaction_service import ContextCompactionService
from memohub.core.dream_worker import DreamWorker
from memohub.core.erasure import (
    build_and_sign_deletion_certificate,
    canonical_certificate_bytes,
    redact_erasure_audit_space_id,
    resolve_erasure_signing_key,
    sanitize_erasure_reason,
    verify_deletion_certificate,
)
from memohub.core.grep_service import execute_grep, validate_grep_pattern
from memohub.core.guard import WriteGuard
from memohub.core.kms import KmsProvider, build_kms_provider
from memohub.core.llm_router import ModelRouter
from memohub.core.mental_model_service import MentalModelService
from memohub.core.metrics import MetricsRegistry
from memohub.core.multimodal_parsers import ParserRegistry, validate_and_sniff_attachment
from memohub.core.query_router import route_query
from memohub.core.quota_cost import (
    CapturedModelUsage,
    ModelPricingTable,
    capture_model_usage,
    seconds_until_next_utc_month,
    utc_month_start,
)
from memohub.core.quota_cost import estimate_tokens as estimate_usage_tokens
from memohub.core.recall_assembler import (
    apply_chunk_diversity_cap,
    apply_source_diversity_cap,
    assemble_recall_hybrid,
    assemble_recall_with_slots,
    estimate_tokens,
)
from memohub.core.rerank_client import RerankClient
from memohub.core.resource_chunker import chunk_markdown_resource
from memohub.core.retraction_service import RetractionService
from memohub.core.slot_service import (
    _validate_subject_id,
    adapt_business_event,
    cloudevent_to_business_request,
    infer_slot_value_type,
    validate_slot_key,
    validate_slot_value,
    verify_webhook_signature,
)
from memohub.core.tracing import TracerBackend, build_tracer
from memohub.core.uri_projector import UriProjector, _is_canonical_personal_space
from memohub.exceptions import (
    ArchiveIntegrityError,
    ConfigurationError,
    CryptoShreddedError,
    InvalidInputError,
    QuotaExceededError,
    WriteBlockedError,
)
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    ArchiveRequest,
    ArchiveResponse,
    AttachmentDeleteResponse,
    AttachmentIngestMode,
    AttachmentIngestResponse,
    AttachmentListResponse,
    AttachmentModality,
    AttachmentParseMode,
    AttachmentParseStatus,
    AttachmentRecord,
    AttachmentReparseRequest,
    BusinessEventKind,
    BusinessEventRequest,
    BusinessEventResponse,
    CertificateVerifyResponse,
    CloudEventEnvelope,
    ColdArchiveBlob,
    CompactContextRequest,
    CompactContextResponse,
    ConnectorCreateRequest,
    ConnectorDeleteResponse,
    ConnectorKind,
    ConnectorListResponse,
    ConnectorStatus,
    DreamRequest,
    DreamResponse,
    EntityAliasCreateRequest,
    EntityAliasListResponse,
    EntityAliasRecord,
    EntityRecord,
    ErasureExecuteRequest,
    ErasureExecuteResponse,
    ErasureImpactPreview,
    ErasureRequestRecord,
    ExtractStatus,
    FactType,
    GraphNodeSummary,
    GraphQueryResponse,
    GrepRequest,
    GrepResponse,
    InsightsListResponse,
    LinkType,
    MdSyncResponse,
    MemoryFeedbackRequest,
    MemoryFeedbackResponse,
    MemoryInvalidateRequest,
    MemoryInvalidateResponse,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryResource,
    MemoryRevision,
    MemoryRollbackRequest,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    MemoryUpdateRequest,
    MentalModelCreateRequest,
    MentalModelDeleteResponse,
    MentalModelListResponse,
    MentalModelRecord,
    PostScanVerificationResult,
    ProfileUpdateRequest,
    QuotaDimension,
    RecallFilters,
    RecallRequest,
    RecallResponse,
    ReExtractRequest,
    ReExtractResponse,
    ReflectCitation,
    ReflectRequest,
    ReflectResponse,
    RequestContext,
    ResourceChunk,
    ResourceDeleteResponse,
    ResourceListResponse,
    RetainRequest,
    RetainResponse,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    ReviewSubmitRequest,
    ScopedApiKeyCreateRequest,
    ScopedApiKeyCreateResponse,
    ScopedApiKeyListResponse,
    ScopedApiKeyRecord,
    ScopedApiKeyRevokeResponse,
    ScopedApiKeySummary,
    SemanticForgetCandidate,
    SemanticForgetRequest,
    SemanticForgetResponse,
    SlotInvalidateRequest,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SubjectKeyStatus,
    SyncConnectorRecord,
    SyncCursorListResponse,
    SyncCursorRecord,
    SyncCursorStatus,
    SyncCursorUpsertRequest,
    SyncTombstoneRequest,
    SyncTombstoneResponse,
    TagListResponse,
    TenantQuotaRecord,
    TenantQuotaUpdateRequest,
    TenantUsageSummaryResponse,
    UriNode,
    UriTier,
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
    build_observation_uri,
    build_ref_uri,
    compute_entity_owner_scope,
    effective_review_policy,
    eval_acl_manage_access,
    eval_subject_erase_access,
    normalize_restricted_uri_bucket,
    recall_filters_are_empty,
    requires_review,
    validate_attachment_write_preconditions,
)

logger = logging.getLogger(__name__)
_OBS_ID_RE = re.compile(r"^obs_[0-9a-f]{12}\Z")


def _infer_space_defaults(space_id: str) -> tuple[SpaceKind, Visibility]:
    if space_id.startswith("team:"):
        return SpaceKind.TEAM, Visibility.TEAM
    if space_id.startswith("project:"):
        return SpaceKind.PROJECT, Visibility.TEAM
    if space_id.startswith("infra:"):
        return SpaceKind.INFRA, Visibility.TEAM
    return SpaceKind.PERSONAL, Visibility.PRIVATE


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@dataclass(frozen=True)
class _ReflectEvidence:
    index: int
    kind: Literal["memory", "observation", "slot", "profile", "source"]
    prompt_text: str
    excerpt: str
    visibility: Visibility | None = None
    subject_id: str | None = None
    memory_id: str | None = None
    slot_key: str | None = None
    source_id: str | None = None
    uri_path: str | None = None
    restricted_bucket: str | None = None
    memory_item: MemoryItem | None = None
    agent_id: str | None = None


def _item_restricted_bucket(item: MemoryItem) -> str:
    """Normalize restricted URI bucket consistently across L1 facts and L2 observations."""
    bucket_dir = normalize_restricted_uri_bucket(item.uri_path)
    if item.layer == MemoryLayer.L2_OBSERVATION:
        if bucket_dir == "mem://observations":
            return "mem://"
        if bucket_dir.endswith("/observations"):
            return bucket_dir[: -len("/observations")] or "mem://"
    return bucket_dir


def _resolve_reflect_save_visibility(
    *,
    is_personal: bool,
    requested_visibility: Visibility | None,
    evidence_entries: list[_ReflectEvidence],
    caller_agent_id: str,
) -> Visibility:
    """Enforce whole-evidence-set privacy anti-laundering guard for save_as_observation=True."""
    fed_visibilities = {
        ev.visibility for ev in evidence_entries if ev.visibility is not None
    }
    restricted_buckets = {
        ev.restricted_bucket
        for ev in evidence_entries
        if ev.visibility == Visibility.RESTRICTED and ev.restricted_bucket is not None
    }
    agent_ids = {
        ev.agent_id
        for ev in evidence_entries
        if ev.visibility == Visibility.AGENT and ev.agent_id
    }

    if is_personal:
        if requested_visibility not in (None, Visibility.PRIVATE):
            raise PermissionError(
                "Personal space reflections may only be saved with PRIVATE visibility"
            )
        return Visibility.PRIVATE

    if Visibility.PRIVATE in fed_visibilities:
        if requested_visibility not in (None, Visibility.PRIVATE):
            raise PermissionError(
                "Cannot save reflection grounded in private evidence as shared visibility"
            )
        return Visibility.PRIVATE

    if Visibility.RESTRICTED in fed_visibilities:
        if requested_visibility == Visibility.TEAM:
            raise PermissionError(
                "Cannot save reflection grounded in restricted evidence as team visibility"
            )
        if requested_visibility == Visibility.AGENT:
            raise PermissionError(
                "Cannot save reflection grounded in restricted evidence as agent visibility"
            )
        if requested_visibility == Visibility.PRIVATE:
            return Visibility.PRIVATE
        if requested_visibility == Visibility.RESTRICTED:
            if Visibility.AGENT in fed_visibilities:
                raise PermissionError(
                    "Cannot mix agent and restricted evidence into a shared restricted observation"
                )
            if len(restricted_buckets) != 1:
                raise PermissionError(
                    "Cannot save reflection mixing multiple restricted URI buckets "
                    "as restricted visibility"
                )
            return Visibility.RESTRICTED
        if len(restricted_buckets) == 1 and Visibility.AGENT not in fed_visibilities:
            return Visibility.RESTRICTED
        return Visibility.PRIVATE

    if Visibility.AGENT in fed_visibilities:
        if requested_visibility == Visibility.TEAM:
            raise PermissionError(
                "Cannot save reflection grounded in agent evidence as team visibility"
            )
        if requested_visibility == Visibility.RESTRICTED:
            raise PermissionError(
                "Cannot save reflection grounded in agent evidence as restricted visibility"
            )
        if requested_visibility == Visibility.PRIVATE:
            return Visibility.PRIVATE
        if requested_visibility == Visibility.AGENT:
            if agent_ids and agent_ids != {caller_agent_id}:
                raise PermissionError(
                    "Cannot save reflection grounded in another agent's evidence"
                )
            return Visibility.AGENT
        if fed_visibilities == {Visibility.AGENT} and (
            not agent_ids or agent_ids == {caller_agent_id}
        ):
            return Visibility.AGENT
        return Visibility.PRIVATE

    if requested_visibility is not None:
        return requested_visibility
    return Visibility.TEAM


class MemoHubEngine:
    """Clean-room lightweight memory core shared by REST, MCP, Hook plugins & Proxy."""

    def __init__(
        self,
        cfg: Settings,
        repo: StorageRepository,
        guard: WriteGuard,
        router: ModelRouter,
        projector: UriProjector,
        rerank_client: RerankClient | None = None,
        cache: HotCacheBackend | None = None,
        lock: DistributedLockBackend | None = None,
        kms: KmsProvider | None = None,
        archive: ColdArchiveBackend | None = None,
        metrics: MetricsRegistry | None = None,
        tracer: TracerBackend | None = None,
        attachment_store: AttachmentBlobStore | None = None,
        parser_registry: ParserRegistry | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.guard = guard
        self.router = router
        self.projector = projector
        self.rerank_client = rerank_client
        self.pricing_table: ModelPricingTable = ModelPricingTable.from_json(
            cfg.model_pricing_json
        )
        self.metrics: MetricsRegistry = metrics if metrics is not None else MetricsRegistry()
        if cache is None or lock is None:
            default_cache, default_lock = build_cache_and_lock(cfg)
            self.cache: HotCacheBackend = cache if cache is not None else default_cache
            self.lock: DistributedLockBackend = lock if lock is not None else default_lock
        else:
            self.cache = cache
            self.lock = lock
        self.kms: KmsProvider = kms if kms is not None else build_kms_provider(cfg)
        self.archive: ColdArchiveBackend = (
            archive if archive is not None else build_archive_backend(cfg)
        )
        self.tracer: TracerBackend = tracer if tracer is not None else build_tracer(cfg)
        # Lazy initialization preserves Team-mode boot compatibility when archive/KMS is off.
        self._attachment_store: AttachmentBlobStore | None = attachment_store
        self.parser_registry: ParserRegistry = (
            parser_registry if parser_registry is not None else ParserRegistry(cfg=cfg)
        )
        self._attachment_tasks: set[asyncio.Task[Any]] = set()
        self.compactor = ContextCompactionService(
            cfg=cfg,
            repo=repo,
            guard=guard,
            router=router,
            usage_recorder=self.record_model_usage,
        )
        self.worker = ExtractionBufferWorker(
            cfg,
            repo,
            router,
            projector,
            guard=guard,
            cache=self.cache,
            lock=self.lock,
            provenance_loader=self.get_provenance,
            usage_recorder=self.record_model_usage,
            quota_enforcer=self._enforce_background_quota,
        )
        self.retractions = RetractionService(repo, router, guard, cache=self.cache)
        self.mental_models = MentalModelService(repo, router, guard, cache=self.cache)
        self.dream_worker = DreamWorker(
            cfg,
            repo,
            router,
            guard,
            projector,
            self.worker,
            lock=self.lock,
            usage_recorder=self.record_model_usage,
            quota_enforcer=self._enforce_background_quota,
            mental_model_service=self.mental_models,
        )

    def _get_attachment_store(self) -> AttachmentBlobStore:
        """Lazily build and cache the dual-profile AttachmentBlobStore."""
        if self._attachment_store is None:
            self._attachment_store = build_attachment_blob_store(
                self.cfg,
                repo=self.repo,
                kms=self.kms,
                archive=self.archive,
            )
        return self._attachment_store

    def _validate_parser_ready(
        self, media_type: str, modality: AttachmentModality
    ) -> None:
        """Fail fast with ConfigurationError before writing blobs when provider config is absent."""
        if modality == AttachmentModality.IMAGE:
            validate_fn = getattr(self.parser_registry.vlm_client, "validate_config", None)
            if callable(validate_fn):
                validate_fn()
            return
        if modality == AttachmentModality.DOCUMENT and media_type == "application/pdf":
            validate_fn = getattr(self.parser_registry.mineru_client, "validate_config", None)
            if callable(validate_fn):
                validate_fn()
            return
        if modality in {AttachmentModality.AUDIO, AttachmentModality.VIDEO}:
            validate_fn = getattr(self.parser_registry.asr_client, "validate_config", None)
            if callable(validate_fn):
                validate_fn()

    def _default_model_for_operation(self, operation: UsageOperation) -> str:
        if operation == UsageOperation.EMBED:
            return self.cfg.embedding_model
        if operation == UsageOperation.RERANK:
            rerank_model = (
                getattr(self.rerank_client, "model_name", "")
                if self.rerank_client is not None
                else ""
            )
            return rerank_model or self.cfg.rerank_model or "rerank"
        if operation == UsageOperation.VLM:
            return self.cfg.vlm_model or "vlm"
        if operation == UsageOperation.PARSE:
            return f"mineru-{self.cfg.mineru_mode}"
        if operation == UsageOperation.ASR:
            return self.cfg.asr_model or "asr"
        return getattr(self.router, "model_name", "") or self.cfg.llm_model

    async def record_model_usage(
        self,
        *,
        tenant_id: str,
        space_id: str,
        operation: UsageOperation,
        captured: list[CapturedModelUsage],
        default_model: str,
        fallback_prompt: str,
        fallback_completion: str = "",
        latency_ms: float = 0.0,
    ) -> None:
        """Persist real or estimated model usage into usage_ledger and zero-PII metrics."""
        safe_latency = round(max(0.0, float(latency_ms)), 2)
        fallback_model = default_model.strip() or self._default_model_for_operation(operation)
        if captured:
            for item in captured:
                model_name = item.model.strip() or fallback_model
                prompt_tok = max(0, int(item.prompt_tokens))
                completion_tok = max(0, int(item.completion_tokens))
                total_tok = max(0, int(item.total_tokens))
                cost_usd = self.pricing_table.compute_cost_usd(
                    model_name, prompt_tok, completion_tok
                )
                entry = UsageLedgerEntry(
                    tenant_id=tenant_id,
                    space_id=space_id,
                    operation=operation,
                    model=model_name,
                    prompt_tokens=prompt_tok,
                    completion_tokens=completion_tok,
                    total_tokens=total_tok,
                    cost_usd=cost_usd,
                    estimated=bool(item.estimated),
                    latency_ms=safe_latency,
                )
                await self.repo.record_usage_entry(entry)
                self.metrics.record_model_usage(
                    operation.value,
                    model_name,
                    prompt_tokens=prompt_tok,
                    completion_tokens=completion_tok,
                    total_tokens=total_tok,
                    cost_usd=cost_usd,
                    estimated=bool(item.estimated),
                )
            return

        prompt_tok = estimate_usage_tokens(fallback_prompt)
        completion_tok = estimate_usage_tokens(fallback_completion)
        total_tok = prompt_tok + completion_tok
        cost_usd = self.pricing_table.compute_cost_usd(
            fallback_model, prompt_tok, completion_tok
        )
        entry = UsageLedgerEntry(
            tenant_id=tenant_id,
            space_id=space_id,
            operation=operation,
            model=fallback_model,
            prompt_tokens=prompt_tok,
            completion_tokens=completion_tok,
            total_tokens=total_tok,
            cost_usd=cost_usd,
            estimated=True,
            latency_ms=safe_latency,
        )
        await self.repo.record_usage_entry(entry)
        self.metrics.record_model_usage(
            operation.value,
            fallback_model,
            prompt_tokens=prompt_tok,
            completion_tokens=completion_tok,
            total_tokens=total_tok,
            cost_usd=cost_usd,
            estimated=True,
        )

    @staticmethod
    def _assert_tenant_admin(ctx: RequestContext, tenant_id: str) -> None:
        if ctx.tenant_id != tenant_id or "admin" not in ctx.roles:
            raise PermissionError(
                f"Tenant admin role for tenant {tenant_id!r} is required."
            )

    async def _get_effective_quota(self, tenant_id: str) -> TenantQuotaRecord | None:
        """Look up tenant quota using a 5s hot cache (caching absent records as {'_none': True})."""
        cached = await self.cache.get_tenant_quota(tenant_id)
        if cached is not None:
            self.metrics.inc_cache_event("tenant_quota", "hit")
            if cached.get("_none") is True:
                return None
            try:
                record = TenantQuotaRecord.model_validate(cached)
            except (ValidationError, ValueError, TypeError):
                await self.cache.invalidate_tenant_quota(tenant_id)
            else:
                if record.tenant_id == tenant_id:
                    return record
                await self.cache.invalidate_tenant_quota(tenant_id)
        else:
            self.metrics.inc_cache_event("tenant_quota", "miss")

        quota = await self.repo.get_tenant_quota(tenant_id)
        if quota is None:
            await self.cache.set_tenant_quota(tenant_id, {"_none": True}, ttl_s=5)
            return None
        await self.cache.set_tenant_quota(
            tenant_id, quota.model_dump(mode="json"), ttl_s=5
        )
        return quota

    async def enforce_quota(
        self,
        tenant_id: str,
        *,
        check_qps: bool = True,
        check_monthly_tokens: bool = False,
        check_write_capacity: bool = False,
        incoming_bytes: int = 0,
    ) -> None:
        """Enforce 4-dimension real-time tenant quotas, raising QuotaExceededError (HTTP 429)."""
        quota = await self._get_effective_quota(tenant_id)
        if quota is None:
            return

        if check_qps and quota.max_qps is not None:
            allowed, current, retry_after = await self.cache.check_and_increment_qps(
                tenant_id, limit=quota.max_qps, window_s=1.0
            )
            if not allowed:
                self.metrics.inc_quota_rejection(QuotaDimension.QPS.value)
                raise QuotaExceededError(
                    f"Tenant QPS limit exceeded ({current}/{quota.max_qps} req/s).",
                    dimension=QuotaDimension.QPS.value,
                    limit=quota.max_qps,
                    current=current,
                    retry_after_s=max(1, retry_after),
                )

        added_bytes = max(0, int(incoming_bytes))
        need_monthly = check_monthly_tokens and quota.monthly_token_budget is not None
        need_active = check_write_capacity and quota.max_active_memories is not None
        need_storage = (
            check_write_capacity or added_bytes > 0
        ) and quota.max_storage_bytes is not None
        if not (need_monthly or need_active or need_storage):
            return

        resources = await self.repo.get_tenant_resource_usage(
            tenant_id, month_start=utc_month_start()
        )
        if (
            need_monthly
            and quota.monthly_token_budget is not None
            and resources.current_month_tokens >= quota.monthly_token_budget
        ):
            self.metrics.inc_quota_rejection(QuotaDimension.MONTHLY_TOKENS.value)
            raise QuotaExceededError(
                "Tenant monthly token budget exceeded "
                f"({resources.current_month_tokens}/{quota.monthly_token_budget} tokens).",
                dimension=QuotaDimension.MONTHLY_TOKENS.value,
                limit=quota.monthly_token_budget,
                current=resources.current_month_tokens,
                retry_after_s=seconds_until_next_utc_month(),
            )
        if (
            need_active
            and quota.max_active_memories is not None
            and resources.active_memories >= quota.max_active_memories
        ):
            self.metrics.inc_quota_rejection(QuotaDimension.ACTIVE_MEMORIES.value)
            raise QuotaExceededError(
                "Tenant active memory quota exceeded "
                f"({resources.active_memories}/{quota.max_active_memories} memories).",
                dimension=QuotaDimension.ACTIVE_MEMORIES.value,
                limit=quota.max_active_memories,
                current=resources.active_memories,
                retry_after_s=60,
            )
        if need_storage and quota.max_storage_bytes is not None:
            projected_bytes = resources.storage_bytes + added_bytes
            if (
                resources.storage_bytes >= quota.max_storage_bytes
                or projected_bytes > quota.max_storage_bytes
            ):
                self.metrics.inc_quota_rejection(QuotaDimension.STORAGE_BYTES.value)
                raise QuotaExceededError(
                    "Tenant storage byte quota exceeded "
                    f"({projected_bytes}/{quota.max_storage_bytes} bytes).",
                    dimension=QuotaDimension.STORAGE_BYTES.value,
                    limit=quota.max_storage_bytes,
                    current=projected_bytes,
                    retry_after_s=60,
                )

    async def _enforce_background_quota(self, tenant_id: str) -> None:
        await self.enforce_quota(
            tenant_id,
            check_qps=False,
            check_monthly_tokens=True,
            check_write_capacity=True,
        )

    async def get_tenant_quota(
        self, ctx: RequestContext, tenant_id: str
    ) -> TenantQuotaRecord:
        """Return configured quotas for tenant_id (tenant admin only; default unlimited)."""
        self._assert_tenant_admin(ctx, tenant_id)
        stored = await self.repo.get_tenant_quota(tenant_id)
        if stored is not None:
            return stored
        return TenantQuotaRecord(tenant_id=tenant_id)

    async def update_tenant_quota(
        self,
        ctx: RequestContext,
        tenant_id: str,
        req: TenantQuotaUpdateRequest,
    ) -> TenantQuotaRecord:
        """Upsert tenant quotas and immediately invalidate hot cache (tenant admin only)."""
        self._assert_tenant_admin(ctx, tenant_id)
        record = TenantQuotaRecord(
            tenant_id=tenant_id,
            max_qps=req.max_qps,
            monthly_token_budget=req.monthly_token_budget,
            max_active_memories=req.max_active_memories,
            max_storage_bytes=req.max_storage_bytes,
            updated_by=ctx.user_id,
            updated_at=utc_now(),
        )
        saved = await self.repo.upsert_tenant_quota(record)
        await self.cache.invalidate_tenant_quota(tenant_id)
        self.metrics.inc_cache_event("tenant_quota", "invalidate")
        return saved

    async def get_tenant_usage(
        self,
        ctx: RequestContext,
        tenant_id: str,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        space_id: str | None = None,
        operation: UsageOperation | None = None,
    ) -> TenantUsageSummaryResponse:
        """Query multi-dimensional usage ledger plus live quota/resources (tenant admin only)."""
        self._assert_tenant_admin(ctx, tenant_id)
        summary = await self.repo.query_usage_summary(
            tenant_id,
            from_ts=from_ts,
            to_ts=to_ts,
            space_id=space_id,
            operation=operation,
        )
        summary.current_quota = await self.repo.get_tenant_quota(tenant_id)
        summary.current_resources = await self.repo.get_tenant_resource_usage(
            tenant_id, month_start=utc_month_start()
        )
        return summary

    def render_metrics(self, ctx: RequestContext) -> str:
        """Render zero-PII Prometheus metrics after enforcing mode-appropriate caller roles."""
        if self.cfg.mode == "team":
            if "admin" not in ctx.roles:
                raise PermissionError(
                    "Admin role is required to access /metrics in team mode."
                )
        elif "owner" not in ctx.roles and "admin" not in ctx.roles:
            raise PermissionError(
                "Owner or admin role is required to access /metrics in personal mode."
            )
        return self.metrics.render_prometheus()

    async def start(self) -> None:
        """Start background extraction worker and optional Dream consolidation scheduler."""
        await self.worker.start()
        await self.dream_worker.start()

    async def stop(self) -> None:
        """Gracefully stop background schedulers, drain attachment tasks, and flush buffers."""
        pending = [t for t in list(self._attachment_tasks) if not t.done()]
        if pending:
            done, still_pending = await asyncio.wait(pending, timeout=5.0)
            for task in done:
                if not task.cancelled():
                    task.exception()
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
        await self.dream_worker.stop()
        await self.worker.stop()

    async def aclose(self) -> None:
        """Close pluggable cache, lock, KMS, archive, tracer, blob store, and parsers cleanly."""
        errors: list[Exception] = []
        resources: list[Any] = [
            self.cache,
            self.lock,
            self.kms,
            self.archive,
            self.tracer,
            self.parser_registry,
        ]
        if self._attachment_store is not None:
            resources.append(self._attachment_store)
        for resource in resources:
            aclose_fn = getattr(resource, "aclose", None)
            if callable(aclose_fn):
                try:
                    await aclose_fn()
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]

    async def run_dream(
        self,
        ctx: RequestContext,
        space_id: str,
        req: DreamRequest | None = None,
    ) -> DreamResponse:
        """Trigger visibility-bucketed Dream consolidation on space_id."""
        async with self.tracer.span(
            "memohub.dream",
            {"tenant_id": ctx.tenant_id, "space_id": space_id},
        ) as span_attrs:
            await self.enforce_quota(
                ctx.tenant_id,
                check_qps=True,
                check_monthly_tokens=True,
                check_write_capacity=True,
            )
            res = await self.dream_worker.run_space(ctx, space_id, req)
            span_attrs["item_count"] = res.observations_created
            return res

    @staticmethod
    def _build_resource_uri(resource_id: str, uri_hint: str | None) -> str:
        if uri_hint and uri_hint.strip():
            raw = uri_hint.strip()
            norm = UriProjector.normalize_uri(raw)
            if raw.lower().startswith("mem://"):
                if norm == "mem://":
                    return f"mem://resources/{resource_id}.md"
                if norm.endswith("/"):
                    return f"{norm}{resource_id}.md"
                return norm
            sub = norm[len("mem://") :].lstrip("/")
            if not sub:
                return f"mem://resources/{resource_id}.md"
            if sub.startswith("resources/"):
                base = f"mem://{sub}"
            else:
                base = f"mem://resources/{sub}"
            return f"{base}{resource_id}.md" if base.endswith("/") else base
        return f"mem://resources/{resource_id}.md"

    async def _retain_rag_only(
        self,
        ctx: RequestContext,
        space_id: str,
        req: RetainRequest,
        *,
        subject: str,
        space_kind: SpaceKind,
        default_vis: Visibility,
        attachment_uri: str | None = None,
        check_qps: bool = True,
    ) -> RetainResponse:
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=check_qps,
            check_monthly_tokens=True,
            check_write_capacity=False,
            incoming_bytes=len(req.content.encode("utf-8")),
        )
        guarded = self.guard.inspect_and_redact(req.content)
        await self.repo.ensure_space(
            ctx,
            SpaceRecord(
                id=space_id,
                tenant_id=ctx.tenant_id,
                kind=space_kind,
                owner_id=ctx.user_id,
                default_visibility=default_vis,
            ),
        )
        chunked = chunk_markdown_resource(guarded.sanitized_text, title=req.title)
        chunk_texts = [c.text for c in chunked.chunks]

        t_emb = time.perf_counter()
        with capture_model_usage() as captured:
            embeddings = await self.router.embed(chunk_texts)
        embed_latency_ms = (time.perf_counter() - t_emb) * 1000.0
        await self.record_model_usage(
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            operation=UsageOperation.EMBED,
            captured=list(captured),
            default_model=self.cfg.embedding_model,
            fallback_prompt="\n".join(chunk_texts),
            latency_ms=embed_latency_ms,
        )

        now = utc_now()
        operation_id = f"op_{uuid.uuid4().hex[:12]}"
        resource_id = f"res_{uuid.uuid4().hex[:12]}"
        uri_path = self._build_resource_uri(resource_id, req.uri_hint)
        content_hash = hashlib.md5(guarded.sanitized_text.encode("utf-8")).hexdigest()
        res_metadata = dict(req.metadata)
        res_metadata["actor_user_id"] = ctx.user_id
        res_metadata["trust_level"] = guarded.trust_level

        resource = MemoryResource(
            id=resource_id,
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=subject,
            agent_id=ctx.agent_id,
            visibility=req.visibility,
            uri_path=uri_path,
            title=chunked.title,
            summary_l0=chunked.summary_l0,
            outline_l1=chunked.outline_l1,
            content=guarded.sanitized_text,
            content_hash=content_hash,
            char_count=chunked.char_count,
            line_count=chunked.line_count,
            chunk_count=len(chunked.chunks),
            pii_redacted=guarded.redacted,
            matched_guard_rules=list(guarded.matched_rules),
            metadata=res_metadata,
            tags=list(req.tags),
            media_type=req.media_type,
            attachment_uri=attachment_uri,
            external_ref=(req.external_ref.strip() if req.external_ref else None) or None,
            created_at=now,
            updated_at=now,
        )
        chunk_models = [
            ResourceChunk(
                id=f"chk_{uuid.uuid4().hex[:12]}",
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                resource_id=resource_id,
                subject_id=subject,
                agent_id=ctx.agent_id,
                visibility=req.visibility,
                uri_path=uri_path,
                chunk_index=c.chunk_index,
                heading_breadcrumb=c.heading_breadcrumb,
                start_line=c.start_line,
                end_line=c.end_line,
                text=c.text,
                content_hash=hashlib.md5(c.text.encode("utf-8")).hexdigest(),
                created_at=now,
            )
            for c in chunked.chunks
        ]
        saved_resource, created = await self.repo.save_resource_with_chunks(
            ctx, resource, chunk_models, embeddings, tags=list(req.tags)
        )
        return RetainResponse(
            operation_id=operation_id,
            source_id=saved_resource.id,
            status="completed",
            pii_redacted=guarded.redacted,
            deduplicated=not created,
            matched_rules=list(guarded.matched_rules),
            task_type="rag_only",
            resource_id=saved_resource.id,
            chunk_count=saved_resource.chunk_count,
            tags=list(req.tags) if req.tags else list(saved_resource.tags),
        )

    async def retain(
        self, ctx: RequestContext, space_id: str, req: RetainRequest
    ) -> RetainResponse:
        async with self.tracer.span(
            "memohub.retain",
            {"tenant_id": ctx.tenant_id, "space_id": space_id},
        ):
            return await self._retain_impl(ctx, space_id, req)

    async def _retain_impl(
        self,
        ctx: RequestContext,
        space_id: str,
        req: RetainRequest,
        *,
        check_qps: bool = True,
    ) -> RetainResponse:
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")
        subject = req.subject_id or ctx.user_id
        existing_space = await self.repo.get_space(ctx, space_id)
        space_kind, default_vis = _infer_space_defaults(space_id)
        effective_kind = existing_space.kind if existing_space is not None else space_kind
        if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
            raise PermissionError("Personal space retain requires subject_id == caller user_id")
        if req.visibility == Visibility.PRIVATE and subject != ctx.user_id:
            raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

        if req.task_type == "rag_only":
            return await self._retain_rag_only(
                ctx,
                space_id,
                req,
                subject=subject,
                space_kind=space_kind,
                default_vis=default_vis,
                check_qps=check_qps,
            )

        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=check_qps,
            check_monthly_tokens=True,
            check_write_capacity=True,
            incoming_bytes=len(req.content.encode()),
        )

        guarded = self.guard.inspect_and_redact(req.content)
        await self.repo.ensure_space(
            ctx,
            SpaceRecord(
                id=space_id,
                tenant_id=ctx.tenant_id,
                kind=space_kind,
                owner_id=ctx.user_id,
                default_visibility=default_vis,
            ),
        )

        occurred_at = req.occurred_at or utc_now()
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        else:
            occurred_at = occurred_at.astimezone(UTC)

        operation_id = f"op_{uuid.uuid4().hex[:12]}"
        source_id = f"src_{uuid.uuid4().hex[:12]}"
        full_sanitized = guarded.sanitized_text
        full_hash = hashlib.md5(full_sanitized.encode("utf-8")).hexdigest()
        effective_text = full_sanitized
        stored_external_ref: str | None = None
        prefix_diff_applied = False
        prefix_parent_source_id: str | None = None
        source_created_at = utc_now()

        source_metadata = dict(req.metadata)
        source_metadata.pop("offloaded", None)
        source_metadata.pop("offload_uri", None)
        source_metadata.pop("offload_chars", None)
        source_metadata.pop("archived", None)
        source_metadata.pop("archive_uri", None)
        source_metadata.pop("archive_key_id", None)
        source_metadata["actor_user_id"] = ctx.user_id
        source_metadata["actor_roles"] = list(ctx.roles)
        if req.tags:
            source_metadata["tags"] = list(req.tags)

        ext_ref = req.external_ref.strip() if req.external_ref else ""
        if ext_ref:
            prev = await self.repo.get_latest_source_for_external_ref(
                ctx, space_id, subject, ext_ref
            )
            if prev is not None:
                prev_full_text = str(prev.metadata.get("prefix_full_text") or prev.content)
                prev_full_hash = str(prev.metadata.get("prefix_full_hash") or prev.content_hash)
                if full_hash == prev_full_hash or full_sanitized == prev_full_text:
                    return RetainResponse(
                        operation_id=prev.operation_id or operation_id,
                        source_id=prev.id,
                        status="accepted",
                        pii_redacted=guarded.redacted,
                        deduplicated=True,
                        matched_rules=list(guarded.matched_rules),
                        task_type="memory",
                        tags=list(req.tags),
                    )
                if len(full_sanitized) > len(prev_full_text) and full_sanitized.startswith(
                    prev_full_text
                ):
                    delta = full_sanitized[len(prev_full_text) :].strip()
                    if not delta:
                        return RetainResponse(
                            operation_id=prev.operation_id or operation_id,
                            source_id=prev.id,
                            status="accepted",
                            pii_redacted=guarded.redacted,
                            deduplicated=True,
                            matched_rules=list(guarded.matched_rules),
                            task_type="memory",
                            tags=list(req.tags),
                        )
                    effective_text = delta
                    prefix_diff_applied = True
                    prefix_parent_source_id = prev.id
                    stored_external_ref = f"{ext_ref}#delta:{full_hash[:12]}"
                    source_metadata["prefix_diff_applied"] = True
                    source_metadata["prefix_parent_source_id"] = prev.id
                else:
                    stored_external_ref = f"{ext_ref}#snap:{full_hash[:12]}"
                if source_created_at <= prev.created_at:
                    source_created_at = prev.created_at + timedelta(microseconds=1)
            else:
                stored_external_ref = ext_ref
            source_metadata["prefix_external_ref"] = ext_ref
            source_metadata["prefix_full_text"] = full_sanitized
            source_metadata["prefix_full_hash"] = full_hash

        content_hash = hashlib.md5(effective_text.encode("utf-8")).hexdigest()
        should_offload = (req.kind.strip().lower() == "tool_log") or (
            len(effective_text) > self.cfg.offload_threshold_chars
        )
        if req.supporting_context and req.supporting_context.strip():
            guarded_support = self.guard.inspect_and_redact(req.supporting_context.strip())
            if guarded_support.trust_level != "untrusted":
                source_metadata["supporting_context"] = guarded_support.sanitized_text.strip()
        if req.speaker_role:
            source_metadata["speaker_role"] = req.speaker_role
        if should_offload:
            ref_uri = build_ref_uri(
                space_id,
                req.visibility,
                user_id=subject,
                agent_id=ctx.agent_id,
                uri_hint=req.uri_hint,
                source_id=source_id,
            )
            source_metadata["offloaded"] = True
            source_metadata["offload_uri"] = ref_uri
            source_metadata["offload_chars"] = len(effective_text)
        source = MemorySource(
            id=source_id,
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=subject,
            agent_id=ctx.agent_id,
            kind=req.kind,
            external_ref=stored_external_ref,
            content=effective_text,
            content_hash=content_hash,
            pii_redacted=guarded.redacted,
            matched_guard_rules=list(guarded.matched_rules),
            trust_level=guarded.trust_level,
            visibility=req.visibility,
            uri_hint=req.uri_hint,
            occurred_at=occurred_at,
            operation_id=operation_id,
            extract_status=ExtractStatus.PENDING,
            metadata=source_metadata,
            created_at=source_created_at,
        )
        saved_source, created = await self.repo.save_source(ctx, source)
        if created:
            await self.worker.notify_new_source(ctx, space_id, subject)

        return RetainResponse(
            operation_id=saved_source.operation_id or operation_id,
            source_id=saved_source.id,
            status="accepted",
            pii_redacted=guarded.redacted,
            deduplicated=not created,
            matched_rules=list(guarded.matched_rules),
            task_type="memory",
            tags=list(req.tags),
            prefix_diff_applied=prefix_diff_applied,
            prefix_parent_source_id=prefix_parent_source_id,
        )

    async def get_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> MemoryResource | None:
        return await self.repo.get_resource(ctx, space_id, resource_id)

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
    ) -> ResourceListResponse:
        norm_prefix: str | None = None
        if uri_prefix:
            norm_prefix = UriProjector.normalize_uri(uri_prefix)
        resources, total = await self.repo.list_resources(
            ctx,
            space_id,
            uri_prefix=norm_prefix,
            tag=tag,
            as_of=as_of,
            limit=limit,
            offset=offset,
        )
        return ResourceListResponse(
            resources=resources,
            total=total,
            limit=limit,
            offset=max(0, offset),
        )

    async def delete_resource(
        self, ctx: RequestContext, space_id: str, resource_id: str
    ) -> ResourceDeleteResponse | None:
        deleted = await self.repo.delete_resource(ctx, space_id, resource_id)
        if deleted is None:
            return None
        await self.cache.invalidate_space(ctx.tenant_id, space_id)
        return ResourceDeleteResponse(
            resource_id=resource_id,
            deleted=deleted.get("resources", 0) > 0,
            deleted_chunks=deleted.get("chunks", 0),
            deleted_tags=deleted.get("tags", 0),
        )

    async def list_tags(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        prefix: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TagListResponse:
        items, total = await self.repo.list_space_tags(
            ctx, space_id, prefix=prefix, limit=limit, offset=offset
        )
        return TagListResponse(
            tags=items,
            total=total,
            limit=limit,
            offset=max(0, offset),
        )

    async def flush_buffer(
        self, ctx: RequestContext, space_id: str, subject_id: str | None = None
    ) -> int:
        """Synchronously flush all pending L0 sources for the subject."""
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=False,
            check_monthly_tokens=True,
            check_write_capacity=True,
        )
        target_subject = subject_id or ctx.user_id
        return await self.worker.flush_subject(ctx, space_id, target_subject)

    @staticmethod
    def _resolve_target_subject(subject_id: str | None, fallback: str) -> str:
        if subject_id is not None:
            return _validate_subject_id(subject_id)
        return _validate_subject_id(fallback)

    @staticmethod
    def _append_unique_rules(target: list[str], additions: list[str]) -> None:
        for rule in additions:
            if rule not in target:
                target.append(rule)

    @staticmethod
    def _resolve_slot_value_type(
        value: Any,
        requested_type: SlotValueType | None,
        schema_spec: SlotSchemaSpec | None,
    ) -> SlotValueType:
        inferred = infer_slot_value_type(value)
        if requested_type is not None:
            return requested_type
        if (
            schema_spec is not None
            and schema_spec.value_type == SlotValueType.NUMBER
            and inferred == SlotValueType.INTEGER
        ):
            return SlotValueType.NUMBER
        return inferred

    def _guard_value_with_audit(
        self, value: Any, *, reject_untrusted: bool
    ) -> tuple[Any, bool, list[str], bool]:
        """Recursively inspect/redact strings in nested values via WriteGuard."""
        if isinstance(value, str):
            guarded = self.guard.inspect_and_redact(value)
            is_untrusted = guarded.trust_level == "untrusted"
            if reject_untrusted and is_untrusted:
                raise WriteBlockedError(
                    "Untrusted prompt-injection content is forbidden in structured slots",
                    matched_rules=guarded.matched_rules,
                )
            return (
                guarded.sanitized_text,
                guarded.redacted,
                list(guarded.matched_rules),
                is_untrusted,
            )
        if isinstance(value, (list, tuple)):
            sanitized_items: list[Any] = []
            any_redacted = False
            any_untrusted = False
            rules: list[str] = []
            for item in value:
                s_item, red, item_rules, untrusted = self._guard_value_with_audit(
                    item, reject_untrusted=reject_untrusted
                )
                sanitized_items.append(s_item)
                any_redacted = any_redacted or red
                any_untrusted = any_untrusted or untrusted
                self._append_unique_rules(rules, item_rules)
            result: Any = tuple(sanitized_items) if isinstance(value, tuple) else sanitized_items
            return result, any_redacted, rules, any_untrusted
        if isinstance(value, dict):
            sanitized_dict: dict[Any, Any] = {}
            any_redacted = False
            any_untrusted = False
            rules = []
            for k, v in value.items():
                if isinstance(k, str):
                    s_k, k_red, k_rules, k_untrusted = self._guard_value_with_audit(
                        k, reject_untrusted=reject_untrusted
                    )
                    any_redacted = any_redacted or k_red
                    any_untrusted = any_untrusted or k_untrusted
                    self._append_unique_rules(rules, k_rules)
                else:
                    s_k = k
                s_v, v_red, v_rules, v_untrusted = self._guard_value_with_audit(
                    v, reject_untrusted=reject_untrusted
                )
                sanitized_dict[s_k] = s_v
                any_redacted = any_redacted or v_red
                any_untrusted = any_untrusted or v_untrusted
                self._append_unique_rules(rules, v_rules)
            return sanitized_dict, any_redacted, rules, any_untrusted
        return value, False, [], False

    def _guard_slot_value(self, value: Any) -> Any:
        """Guard and redact slot values; always reject untrusted prompt-injection payloads."""
        sanitized, _, _, _ = self._guard_value_with_audit(value, reject_untrusted=True)
        return sanitized

    async def upsert_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        slot_key: str,
        req: SlotUpsertRequest,
    ) -> MemorySlot:
        """Validate, WriteGuard, CAS-lock, persist, and project a structured slot."""
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Slot write access denied for space {space_id!r}")
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        validated_key = validate_slot_key(slot_key)
        subject = self._resolve_target_subject(req.subject_id, ctx.user_id)

        existing_space = await self.repo.get_space(ctx, space_id)
        space_kind, default_vis = _infer_space_defaults(space_id)
        effective_kind = existing_space.kind if existing_space is not None else space_kind
        if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
            raise PermissionError("Personal space slot write requires subject_id == caller user_id")
        if req.visibility == Visibility.PRIVATE and subject != ctx.user_id:
            raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

        infer_slot_value_type(req.value)
        if req.value_type is not None:
            validate_slot_value(req.value, req.value_type, None)

        guarded_value = self._guard_slot_value(req.value)
        valid_from = _normalize_utc(req.valid_from) if req.valid_from is not None else utc_now()
        uri_path = self.projector.slot_uri(space_id, subject, validated_key)

        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, subject):
            existing_slot = await self.repo.get_slot(ctx, space_id, subject, validated_key)
            effective_vis = (
                req.visibility
                if req.visibility is not None
                else (
                    existing_slot.visibility
                    if existing_slot is not None
                    else (
                        existing_space.default_visibility
                        if existing_space is not None
                        else default_vis
                    )
                )
            )
            if effective_vis == Visibility.PRIVATE and subject != ctx.user_id:
                raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

            effective_schema = (
                req.schema_spec
                if req.schema_spec is not None
                else (existing_slot.schema_spec if existing_slot is not None else None)
            )
            effective_type = self._resolve_slot_value_type(
                guarded_value, req.value_type, effective_schema
            )
            validate_slot_value(guarded_value, effective_type, effective_schema)

            await self.repo.ensure_space(
                ctx,
                SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=space_kind,
                    owner_id=ctx.user_id,
                    default_visibility=default_vis,
                ),
            )

            slot = MemorySlot(
                id=f"slot_{uuid.uuid4().hex[:12]}",
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject,
                slot_key=validated_key,
                value=guarded_value,
                value_type=effective_type,
                schema_spec=effective_schema,
                visibility=effective_vis,
                uri_path=uri_path,
                agent_id=ctx.agent_id,
                source_id=req.source_id,
                valid_from=valid_from,
                updated_by=ctx.user_id,
            )
            saved = await self.repo.upsert_slot(
                ctx,
                slot,
                expected_version=req.expected_version,
                reason=req.reason,
            )
            if (
                self.cfg.mode == "personal"
                and self.projector.enable_local_md
                and effective_kind == SpaceKind.PERSONAL
                and _is_canonical_personal_space(space_id, subject)
                and subject == ctx.user_id
            ):
                active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject)
                self.projector.sync_personal_slots(subject, space_id, active_slots)
            return saved

    async def get_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        slot_key: str,
        subject_id: str | None = None,
        as_of: datetime | None = None,
    ) -> MemorySlot | None:
        """Fetch a single structured slot by key (enforcing tenant, ACL & bi-temporal as_of)."""
        validated_key = validate_slot_key(slot_key)
        subject = self._resolve_target_subject(subject_id, ctx.user_id)
        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        return await self.repo.get_slot(
            ctx, space_id, subject, validated_key, as_of=normalized_as_of
        )

    async def list_slots(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str | None = None,
        prefix: str | None = None,
        as_of: datetime | None = None,
    ) -> list[MemorySlot]:
        """List structured slots in space_id (enforcing tenant, ACL & bi-temporal as_of)."""
        if subject_id is not None:
            _validate_subject_id(subject_id)
        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        return await self.repo.list_slots(
            ctx,
            space_id,
            subject_id=subject_id,
            prefix=prefix,
            as_of=normalized_as_of,
        )

    async def invalidate_slot(
        self,
        ctx: RequestContext,
        space_id: str,
        slot_key: str,
        req: SlotInvalidateRequest,
    ) -> bool:
        """Soft-invalidate an active structured slot and refresh Personal .md projection."""
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Slot write access denied for space {space_id!r}")
        validated_key = validate_slot_key(slot_key)
        subject = self._resolve_target_subject(req.subject_id, ctx.user_id)
        valid_to = _normalize_utc(req.valid_to) if req.valid_to is not None else utc_now()

        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, subject):
            ok = await self.repo.invalidate_slot(
                ctx,
                space_id,
                subject,
                validated_key,
                valid_to,
                expected_version=req.expected_version,
                reason=req.reason,
            )
            if ok and (
                self.cfg.mode == "personal"
                and self.projector.enable_local_md
                and _is_canonical_personal_space(space_id, subject)
                and subject == ctx.user_id
            ):
                space = await self.repo.get_space(ctx, space_id)
                is_personal = (
                    space.kind == SpaceKind.PERSONAL
                    if space is not None
                    else (space_id == "personal" or space_id.startswith("personal:"))
                )
                if is_personal:
                    active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject)
                    self.projector.sync_personal_slots(subject, space_id, active_slots)
            return ok

    def verify_event_signature(
        self, raw_body: bytes, signature_header: str | None
    ) -> None:
        """Verify HMAC-SHA256 webhook signature against configured webhook_signing_secret."""
        verify_webhook_signature(
            raw_body, signature_header, self.cfg.webhook_signing_secret
        )

    async def ingest_cloudevent(
        self,
        ctx: RequestContext,
        space_id: str,
        envelope: CloudEventEnvelope,
    ) -> BusinessEventResponse:
        """Ingest a CNCF CloudEvents 1.0 envelope with automatic causal graph edges."""
        req = cloudevent_to_business_request(envelope)
        return await self.ingest_event(ctx, space_id, req)

    async def ingest_event(
        self,
        ctx: RequestContext,
        space_id: str,
        req: BusinessEventRequest,
    ) -> BusinessEventResponse:
        """Guard, atomically persist L0 event + slots, and optionally enqueue narrative."""
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")
        payload_bytes = len(json.dumps(req.payload, ensure_ascii=False).encode())
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=True,
            check_write_capacity=bool(req.enqueue_narrative),
            incoming_bytes=payload_bytes,
        )

        normalized = adapt_business_event(req, default_subject_id=ctx.user_id)
        existing_space = await self.repo.get_space(ctx, space_id)
        space_kind, default_vis = _infer_space_defaults(space_id)
        effective_kind = existing_space.kind if existing_space is not None else space_kind
        effective_vis = (
            req.visibility
            if req.visibility is not None
            else (
                existing_space.default_visibility
                if existing_space is not None
                else default_vis
            )
        )
        if effective_kind == SpaceKind.PERSONAL and normalized.subject_id != ctx.user_id:
            raise PermissionError(
                "Personal space event ingest requires subject_id == caller user_id"
            )
        if effective_vis == Visibility.PRIVATE and normalized.subject_id != ctx.user_id:
            raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

        occurred_at = (
            _normalize_utc(req.occurred_at) if req.occurred_at is not None else utc_now()
        )

        # Guard adapted slot values strictly (reject prompt injection even in permissive mode)
        guarded_pairs: list[tuple[str, SlotUpsertRequest]] = []
        any_redacted = False
        matched_rules: list[str] = []
        for slot_key, slot_req in zip(
            normalized.slot_keys, normalized.slot_updates, strict=True
        ):
            guarded_val, slot_red, slot_rules, _ = self._guard_value_with_audit(
                slot_req.value, reject_untrusted=True
            )
            any_redacted = any_redacted or slot_red
            self._append_unique_rules(matched_rules, slot_rules)
            guarded_pairs.append(
                (
                    slot_key,
                    slot_req.model_copy(
                        update={
                            "value": guarded_val,
                            "valid_from": slot_req.valid_from or occurred_at,
                        }
                    ),
                )
            )

        guarded_summary, sum_red, sum_rules, sum_untrusted = self._guard_value_with_audit(
            normalized.summary_text, reject_untrusted=False
        )
        guarded_payload, pay_red, pay_rules, pay_untrusted = self._guard_value_with_audit(
            req.payload, reject_untrusted=False
        )
        any_redacted = any_redacted or sum_red or pay_red
        self._append_unique_rules(matched_rules, [*sum_rules, *pay_rules])

        ext_ref = req.external_event_id.strip()
        event_doc = {
            "adapter": req.adapter.value,
            "external_event_id": ext_ref,
            "subject_id": normalized.subject_id,
            "summary": guarded_summary,
            "payload": guarded_payload,
        }
        payload_json = json.dumps(event_doc, ensure_ascii=False, sort_keys=True)
        raw_l0_text = f"{guarded_summary}\n\n{payload_json}"
        final_guard = self.guard.inspect_and_redact(raw_l0_text)
        any_redacted = any_redacted or final_guard.redacted
        self._append_unique_rules(matched_rules, final_guard.matched_rules)
        trust_level = (
            "untrusted"
            if (sum_untrusted or pay_untrusted or final_guard.trust_level == "untrusted")
            else "normal"
        )

        space_record = SpaceRecord(
            id=space_id,
            tenant_id=ctx.tenant_id,
            kind=space_kind,
            owner_id=ctx.user_id,
            default_visibility=default_vis,
        )
        operation_id = f"op_{uuid.uuid4().hex[:12]}"
        source = MemorySource(
            id=f"src_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=normalized.subject_id,
            agent_id=ctx.agent_id,
            kind="event",
            external_ref=ext_ref,
            content=final_guard.sanitized_text,
            content_hash=hashlib.md5(final_guard.sanitized_text.encode("utf-8")).hexdigest(),
            pii_redacted=any_redacted,
            matched_guard_rules=matched_rules,
            trust_level=trust_level,
            visibility=effective_vis,
            uri_hint=None,
            occurred_at=occurred_at,
            operation_id=operation_id,
            extract_status=(
                ExtractStatus.PENDING if req.enqueue_narrative else ExtractStatus.DONE
            ),
            metadata={
                "actor_user_id": ctx.user_id,
                "actor_roles": list(ctx.roles),
                "adapter": req.adapter.value,
                "external_event_id": ext_ref,
                "uri_subpath": normalized.uri_subpath,
                "slot_keys": list(normalized.slot_keys),
            },
        )

        def _validate_event_slot(
            candidate: MemorySlot, effective_schema: SlotSchemaSpec | None
        ) -> None:
            requested_t = (
                None if req.adapter == BusinessEventKind.GENERIC else candidate.value_type
            )
            eff_t = self._resolve_slot_value_type(
                candidate.value, requested_t, effective_schema
            )
            validate_slot_value(candidate.value, eff_t, effective_schema)

        ce_target_uri: str | None = None
        if req.adapter == BusinessEventKind.CLOUDEVENTS:
            clean_sub = normalized.uri_subpath.strip().strip("/") or "events/cloudevents"
            if space_id == "personal" or space_id.startswith("personal:"):
                ce_dir = f"mem://personal/{normalized.subject_id}/memories/{clean_sub}/"
            else:
                slug = space_id.split(":", 1)[1] if ":" in space_id else space_id
                ce_dir = f"mem://team/{slug.strip('/') or 'default'}/{clean_sub}/"
            ce_target_uri = self.projector.normalize_uri(f"{ce_dir}ce_probe.md")
            if effective_vis == Visibility.RESTRICTED:
                await self.repo.assert_restricted_observation_writable(
                    ctx,
                    space_id,
                    obs_uri=ce_target_uri,
                    bucket_scope=f"uri:{normalize_restricted_uri_bucket(ce_target_uri)}",
                )

        async with self.worker.subject_sync_guard(
            ctx.tenant_id, space_id, normalized.subject_id
        ):
            slots_to_apply: list[MemorySlot] = []
            for slot_key, slot_req in guarded_pairs:
                existing_slot = await self.repo.get_slot(
                    ctx, space_id, normalized.subject_id, slot_key
                )
                slot_vis = (
                    req.visibility
                    if req.visibility is not None
                    else (
                        existing_slot.visibility
                        if existing_slot is not None
                        else effective_vis
                    )
                )
                existing_schema = (
                    existing_slot.schema_spec if existing_slot is not None else None
                )
                requested_t = (
                    None if req.adapter == BusinessEventKind.GENERIC else slot_req.value_type
                )
                eff_type = self._resolve_slot_value_type(
                    slot_req.value, requested_t, existing_schema
                )
                slots_to_apply.append(
                    MemorySlot(
                        id=f"slot_{uuid.uuid4().hex[:12]}",
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        subject_id=normalized.subject_id,
                        slot_key=slot_key,
                        value=slot_req.value,
                        value_type=eff_type,
                        schema_spec=existing_schema,
                        visibility=slot_vis,
                        uri_path=self.projector.slot_uri(
                            space_id, normalized.subject_id, slot_key
                        ),
                        agent_id=ctx.agent_id,
                        source_id=source.id,
                        valid_from=_normalize_utc(slot_req.valid_from or occurred_at),
                        updated_by=ctx.user_id,
                    )
                )

            saved_source, created, applied_slots = await self.repo.save_event_and_slots(
                ctx,
                space_record,
                source,
                slots_to_apply,
                reason=f"event:{req.adapter.value}:{ext_ref}",
                schema_validator=_validate_event_slot,
            )
            ce_payload = guarded_payload if isinstance(guarded_payload, dict) else {}
            ce_id_val = (
                str(ce_payload.get("ce_id")).strip()
                if req.adapter == BusinessEventKind.CLOUDEVENTS and ce_payload.get("ce_id")
                else None
            )
            if not created:
                return BusinessEventResponse(
                    source_id=saved_source.id,
                    external_event_id=saved_source.external_ref or ext_ref,
                    deduplicated=True,
                    pii_redacted=saved_source.pii_redacted,
                    matched_rules=list(saved_source.matched_guard_rules),
                    applied_slots=[],
                    narrative_enqueued=False,
                    cloudevent_id=ce_id_val,
                )

            if (
                self.cfg.mode == "personal"
                and self.projector.enable_local_md
                and effective_kind == SpaceKind.PERSONAL
                and _is_canonical_personal_space(space_id, normalized.subject_id)
                and normalized.subject_id == ctx.user_id
            ):
                active_slots = await self.repo.list_slots(
                    ctx, space_id, subject_id=normalized.subject_id
                )
                self.projector.sync_personal_slots(
                    normalized.subject_id, space_id, active_slots
                )

            causal_links_created = 0
            event_memory_id: str | None = None
            if (
                req.adapter == BusinessEventKind.CLOUDEVENTS
                and trust_level != "untrusted"
                and ce_id_val
            ):
                event_memory_id, causal_links_created = (
                    await self._anchor_cloudevent_causal_node(
                        ctx=ctx,
                        space_id=space_id,
                        subject_id=normalized.subject_id,
                        visibility=effective_vis,
                        uri_subpath=normalized.uri_subpath,
                        summary_text=str(guarded_summary),
                        occurred_at=occurred_at,
                        source_id=saved_source.id,
                        ce_id=ce_id_val,
                        ce_source=str(ce_payload.get("ce_source") or ""),
                        ce_type=str(ce_payload.get("ce_type") or ""),
                        causationid=(
                            str(ce_payload.get("ce_causationid")).strip()
                            if ce_payload.get("ce_causationid")
                            else None
                        ),
                        correlationid=(
                            str(ce_payload.get("ce_correlationid")).strip()
                            if ce_payload.get("ce_correlationid")
                            else None
                        ),
                    )
                )

        narrative_enqueued = False
        if req.enqueue_narrative:
            await self.worker.notify_new_source(ctx, space_id, normalized.subject_id)
            narrative_enqueued = True

        return BusinessEventResponse(
            source_id=saved_source.id,
            external_event_id=saved_source.external_ref or ext_ref,
            deduplicated=False,
            pii_redacted=any_redacted,
            matched_rules=matched_rules,
            applied_slots=applied_slots,
            narrative_enqueued=narrative_enqueued,
            cloudevent_id=ce_id_val,
            causal_links_created=causal_links_created,
            event_memory_id=event_memory_id,
        )

    async def _anchor_cloudevent_causal_node(
        self,
        *,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        visibility: Visibility,
        uri_subpath: str,
        summary_text: str,
        occurred_at: datetime,
        source_id: str,
        ce_id: str,
        ce_source: str,
        ce_type: str,
        causationid: str | None,
        correlationid: str | None,
    ) -> tuple[str, int]:
        """Persist deterministic L1 CloudEvent node and build same-bucket LinkType.CAUSAL edges."""
        clean_sub = uri_subpath.strip().strip("/") or "events/cloudevents"
        if space_id == "personal" or space_id.startswith("personal:"):
            dir_prefix = f"mem://personal/{subject_id}/memories/{clean_sub}/"
        else:
            slug = space_id.split(":", 1)[1] if ":" in space_id else space_id
            dir_prefix = f"mem://team/{slug.strip('/') or 'default'}/{clean_sub}/"

        mem_id = f"mem_{uuid.uuid4().hex[:12]}"
        uri_path = self.projector.normalize_uri(f"{dir_prefix}{mem_id}.md")
        target_bucket = (
            normalize_restricted_uri_bucket(uri_path)
            if visibility == Visibility.RESTRICTED
            else None
        )

        # Fetch existing authorized CloudEvent memories BEFORE inserting the new one
        existing_items = await self.repo.list_by_uri(ctx, space_id, "mem://")
        same_bucket_events: list[MemoryItem] = []
        for item in existing_items:
            if item.layer != MemoryLayer.L1_FACT or item.status != MemoryStatus.ACTIVE:
                continue
            if not item.attrs.get("cloudevent_id"):
                continue
            if item.visibility != visibility:
                continue
            if visibility == Visibility.PRIVATE and item.user_id != subject_id:
                continue
            if visibility == Visibility.AGENT and item.agent_id != ctx.agent_id:
                continue
            if (
                visibility == Visibility.RESTRICTED
                and normalize_restricted_uri_bucket(item.uri_path) != target_bucket
            ):
                continue
            if item.user_id != subject_id:
                continue
            same_bucket_events.append(item)

        t_emb = time.perf_counter()
        with capture_model_usage() as captured:
            vecs = await self.router.embed([summary_text])
        emb_ms = (time.perf_counter() - t_emb) * 1000.0
        await self.record_model_usage(
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            operation=UsageOperation.EMBED,
            captured=list(captured),
            default_model=self.cfg.embedding_model,
            fallback_prompt=summary_text,
            latency_ms=emb_ms,
        )

        now = utc_now()
        attrs: dict[str, Any] = {
            "cloudevent_id": ce_id,
            "cloudevent_source": ce_source,
            "cloudevent_type": ce_type,
        }
        if causationid:
            attrs["causationid"] = causationid
        if correlationid:
            attrs["correlationid"] = correlationid

        item = MemoryItem(
            id=mem_id,
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            user_id=subject_id,
            agent_id=ctx.agent_id,
            visibility=visibility,
            uri_path=uri_path,
            layer=MemoryLayer.L1_FACT,
            fact_type=FactType.EXPERIENCE,
            text=summary_text,
            summary_l0=summary_text[:120],
            content_hash=_fact_md5(f"{ce_source}:{ce_id}:{summary_text}"),
            attrs=attrs,
            valid_from=occurred_at,
            valid_to=None,
            recorded_at=now,
            mentioned_at=occurred_at,
            confidence=1.0,
            proof_count=1,
            status=MemoryStatus.ACTIVE,
            source_ids=[source_id],
            extractor_model="cloudevents-1.0",
            prompt_version=self.cfg.prompt_version,
            version=1,
        )
        await self.repo.upsert_memory(ctx, item, vecs[0])

        links_created = 0
        linked_pairs: set[tuple[str, str]] = set()

        async def _link(src_id: str, dst_id: str, weight: float) -> None:
            nonlocal links_created
            if src_id == dst_id or (src_id, dst_id) in linked_pairs:
                return
            await self.repo.upsert_memory_link(
                ctx,
                MemoryLink(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    from_memory_id=src_id,
                    to_memory_id=dst_id,
                    link_type=LinkType.CAUSAL,
                    entity_id="",
                    weight=weight,
                ),
            )
            linked_pairs.add((src_id, dst_id))
            links_created += 1

        # 1. Explicit causationid edge (highest confidence)
        if causationid:
            cause_matches = [
                ev for ev in same_bucket_events if str(ev.attrs.get("cloudevent_id")) == causationid
            ]
            for cause in cause_matches:
                await _link(cause.id, mem_id, 1.0)

        # 2. Chronological occurred_at causal edge within same correlation (or same bucket)
        chronological_pool = (
            [
                ev
                for ev in same_bucket_events
                if str(ev.attrs.get("correlationid") or "") == correlationid
            ]
            if correlationid
            else same_bucket_events
        )
        prior_events = [
            ev for ev in chronological_pool if _normalize_utc(ev.valid_from) <= occurred_at
        ]
        if prior_events:
            latest_prior = max(
                prior_events,
                key=lambda ev: (
                    _normalize_utc(ev.valid_from),
                    _normalize_utc(ev.recorded_at),
                    ev.id,
                ),
            )
            await _link(latest_prior.id, mem_id, 0.85)
        elif not causationid:
            later_events = [
                ev for ev in chronological_pool if _normalize_utc(ev.valid_from) > occurred_at
            ]
            if later_events:
                earliest_later = min(
                    later_events,
                    key=lambda ev: (
                        _normalize_utc(ev.valid_from),
                        _normalize_utc(ev.recorded_at),
                        ev.id,
                    ),
                )
                await _link(mem_id, earliest_later.id, 0.85)

        await self.cache.invalidate_space(ctx.tenant_id, space_id)
        return mem_id, links_created

    async def get_memory(self, ctx: RequestContext, memory_id: str) -> MemoryItem | None:
        """Fetch a single non-deleted memory item by ID (enforcing tenant isolation and ACL)."""
        return await self.repo.get_memory(ctx, memory_id)

    async def list_memories(
        self,
        ctx: RequestContext,
        space_id: str,
        uri_prefix: str = "mem://",
        as_of: datetime | None = None,
    ) -> list[MemoryItem]:
        """List memories under a mem:// prefix (enforcing tenant isolation, ACL & bi-temporal)."""
        return await self.repo.list_by_uri(ctx, space_id, uri_prefix, as_of=as_of)

    async def _rehydrate_sources(
        self, ctx: RequestContext, sources: list[MemorySource]
    ) -> list[MemorySource]:
        """Transparently download, verify, and decrypt cold-archived L0 MemorySource contents."""
        if not sources:
            return sources
        blobs = await self.repo.get_cold_archive_blobs(ctx, [s.id for s in sources])
        if not blobs:
            return sources

        unwrapped_deks: dict[tuple[str, str], bytes] = {}
        rehydrated: list[MemorySource] = []
        for src in sources:
            blob = blobs.get(src.id)
            if blob is None:
                rehydrated.append(src)
                continue
            if (
                blob.tenant_id != ctx.tenant_id
                or blob.space_id != src.space_id
                or blob.subject_id != src.subject_id
            ):
                raise ArchiveIntegrityError(
                    f"Cold archive metadata scope mismatch for source {src.id!r}."
                )
            subject_hash = compute_subject_key_hash(blob.tenant_id, blob.subject_id)
            dek_cache_key = (blob.key_id, subject_hash)
            dek = unwrapped_deks.get(dek_cache_key)
            if dek is None:
                key_rec = await self.repo.get_subject_key_by_id(ctx, blob.key_id)
                if key_rec is None or key_rec.status == SubjectKeyStatus.DESTROYED:
                    raise CryptoShreddedError(
                        f"Subject encryption key {blob.key_id!r} is missing or destroyed."
                    )
                dek = await self.kms.unwrap_dek(
                    key_rec,
                    expected_tenant_id=blob.tenant_id,
                    expected_subject_id_hash=subject_hash,
                )
                unwrapped_deks[dek_cache_key] = dek
            ciphertext = await self.archive.get_bytes(blob.object_key)
            plaintext = decrypt_archive_payload(
                dek,
                ciphertext,
                tenant_id=blob.tenant_id,
                space_id=blob.space_id,
                source_id=blob.source_id,
                subject_id_hash=subject_hash,
                expected_ciphertext_sha256=blob.ciphertext_sha256,
                expected_plaintext_sha256=blob.plaintext_sha256,
            )
            rehydrated.append(src.model_copy(update={"content": plaintext}))
        return rehydrated

    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        """Return L0 source records supporting a memory item (enforcing ACL + cold rehydration)."""
        sources = await self.repo.get_provenance(ctx, memory_id)
        return await self._rehydrate_sources(ctx, sources)

    async def archive_space_sources(
        self,
        ctx: RequestContext,
        space_id: str,
        req: ArchiveRequest | None = None,
    ) -> ArchiveResponse:
        """Encrypt and offload completed L0 sources to cold S3 archive (owner/admin only)."""
        effective_req = req or ArchiveRequest()
        space_rec = await self.repo.get_space(ctx, space_id)
        space_row = (
            {"kind": space_rec.kind.value, "owner_id": space_rec.owner_id}
            if space_rec is not None
            else None
        )
        if not eval_acl_manage_access(ctx, space_id, space_row):
            raise PermissionError(f"Archive access denied for space {space_id!r}")
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        if not self.cfg.enable_archive or not self.archive.enabled:
            return ArchiveResponse(space_id=space_id, archive_enabled=False)

        scanned_sources = 0
        archived_count = 0
        skipped_count = 0
        archived_bytes = 0

        async with self.lock.acquire(f"archive:{ctx.tenant_id}:{space_id}"):
            candidates = await self.repo.list_archivable_sources(
                ctx,
                space_id,
                older_than_days=effective_req.older_than_days,
                include_offloaded=effective_req.include_offloaded,
                limit=effective_req.limit,
            )
            scanned_sources = len(candidates)
            initial_epochs = self.worker.capture_subject_epochs(
                ctx.tenant_id, space_id, (s.subject_id for s in candidates)
            )

            for src in candidates:
                if bool(src.metadata.get("archived")):
                    skipped_count += 1
                    continue

                async with (
                    self.worker.subject_sync_guard(ctx.tenant_id, space_id, src.subject_id),
                    self.lock.acquire(f"subject:{ctx.tenant_id}:{src.subject_id}"),
                ):
                    if src.subject_id in initial_epochs and self.worker.has_subject_epoch_changed(
                        ctx.tenant_id,
                        space_id,
                        {src.subject_id: initial_epochs[src.subject_id]},
                    ):
                        skipped_count += 1
                        continue
                    src_epoch = self.worker.capture_subject_epochs(
                        ctx.tenant_id, space_id, (src.subject_id,)
                    )
                    subject_hash = compute_subject_key_hash(ctx.tenant_id, src.subject_id)
                    key_rec = await self.repo.get_active_subject_key(ctx, src.subject_id)
                    pending_new_key: SubjectKeyRecord | None = None
                    if key_rec is None:
                        key_rec, dek = await self.kms.create_wrapped_subject_key(
                            tenant_id=ctx.tenant_id,
                            subject_id=src.subject_id,
                        )
                        pending_new_key = key_rec
                    else:
                        dek = await self.kms.unwrap_dek(
                            key_rec,
                            expected_tenant_id=ctx.tenant_id,
                            expected_subject_id_hash=subject_hash,
                        )

                    plaintext_bytes = src.content.encode("utf-8")
                    ciphertext = encrypt_archive_payload(
                        dek,
                        src.content,
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        source_id=src.id,
                        subject_id_hash=subject_hash,
                    )
                    object_key = self.archive.build_object_key(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        subject_id_hash=subject_hash,
                        source_id=src.id,
                    )
                    archive_uri = await self.archive.put_bytes(object_key, ciphertext)
                    blob = ColdArchiveBlob(
                        source_id=src.id,
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        subject_id=src.subject_id,
                        object_key=object_key,
                        archive_uri=archive_uri,
                        key_id=key_rec.id,
                        ciphertext_sha256=hashlib.sha256(ciphertext).hexdigest(),
                        plaintext_sha256=hashlib.sha256(plaintext_bytes).hexdigest(),
                        plaintext_bytes=len(plaintext_bytes),
                        ciphertext_bytes=len(ciphertext),
                        archived_at=utc_now(),
                    )
                    placeholder = f"[ARCHIVED:{src.id}]"
                    try:
                        if self.worker.has_subject_epoch_changed(
                            ctx.tenant_id, space_id, src_epoch
                        ):
                            committed = False
                        else:
                            committed = await self.repo.mark_source_archived(
                                ctx,
                                blob,
                                placeholder=placeholder,
                                new_subject_key=pending_new_key,
                            )
                    except Exception:
                        try:
                            await self.archive.delete_object(object_key)
                        except Exception:
                            logger.exception(
                                "Failed to roll back S3 archive object %s after DB error",
                                object_key,
                            )
                        raise
                    if not committed:
                        await self.archive.delete_object(object_key)
                        skipped_count += 1
                        continue
                    archived_count += 1
                    archived_bytes += blob.plaintext_bytes

        return ArchiveResponse(
            space_id=space_id,
            archive_enabled=True,
            scanned_sources=scanned_sources,
            archived_count=archived_count,
            skipped_count=skipped_count,
            archived_bytes=archived_bytes,
        )

    async def get_revisions(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemoryRevision]:
        """Return revision audit history for a memory item (enforcing ACL)."""
        return await self.repo.get_revisions(ctx, memory_id)

    async def grant_acl(
        self, ctx: RequestContext, space_id: str, req: AclGrantRequest
    ) -> AclEntry:
        """Insert or update an ACL grant on space_id (requires admin or space owner)."""
        entry = AclEntry(
            id=f"acl_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            resource_uri_prefix=req.resource_uri_prefix,
            principal_id=req.principal_id,
            role=req.role,
            permission=req.permission,
        )
        saved = await self.repo.grant_acl(ctx, entry)
        await self.cache.invalidate_space(ctx.tenant_id, space_id)
        return saved

    async def list_acl(self, ctx: RequestContext, space_id: str) -> list[AclEntry]:
        """List explicit ACL grants for space_id (requires admin or space owner)."""
        return await self.repo.list_acl(ctx, space_id)

    async def _get_cached_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile | None:
        """Read caller-scoped profile from hot cache, filling ONLY after SQL ACL lookup."""
        cached = await self.cache.get_profile(ctx, space_id, subject_id)
        if cached is not None:
            self.metrics.inc_cache_event("profile", "hit")
            return cached
        self.metrics.inc_cache_event("profile", "miss")
        profile = await self.repo.get_profile(ctx, space_id, subject_id)
        if profile is not None:
            await self.cache.set_profile(ctx, space_id, subject_id, profile)
        return profile

    async def _get_profile_unchecked(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile:
        profile = await self._get_cached_profile(ctx, space_id, subject_id)
        if profile is None:
            profile = UserProfile(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject_id,
            )
        return profile

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile:
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        return await self._get_profile_unchecked(ctx, space_id, subject_id)

    def _guard_bullets_with_audit(
        self, raw_entries: list[str]
    ) -> tuple[list[str], bool, list[str]]:
        cleaned: list[str] = []
        seen: set[str] = set()
        any_redacted = False
        matched_rules: list[str] = []
        for raw in raw_entries:
            text = raw.strip()
            if not text:
                continue
            guarded = self.guard.inspect_and_redact(text)
            if guarded.redacted:
                any_redacted = True
            for rule in guarded.matched_rules:
                if rule not in matched_rules:
                    matched_rules.append(rule)
            if guarded.trust_level == "untrusted":
                continue
            sanitized = guarded.sanitized_text.strip()
            if sanitized and sanitized not in seen:
                seen.add(sanitized)
                cleaned.append(sanitized)
        return cleaned, any_redacted, matched_rules

    def _guard_profile_entries(self, raw_entries: list[str]) -> list[str]:
        cleaned, _, _ = self._guard_bullets_with_audit(raw_entries)
        return cleaned

    async def update_profile(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        req: ProfileUpdateRequest,
    ) -> UserProfile:
        """Guard, merge/replace, persist dual-layer UserProfile, and sync Personal .md."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        cleaned_static = self._guard_profile_entries(req.static_facts)
        cleaned_dynamic = self._guard_profile_entries(req.dynamic_context)

        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, subject_id):
            if req.merge:
                existing = await self.repo.get_profile(ctx, space_id, subject_id)
                static_facts = merge_profile_entries(
                    existing.static_facts if existing is not None else [],
                    cleaned_static,
                )
                dynamic_context = merge_profile_entries(
                    existing.dynamic_context if existing is not None else [],
                    cleaned_dynamic,
                )
            else:
                static_facts = merge_profile_entries([], cleaned_static)
                dynamic_context = merge_profile_entries([], cleaned_dynamic)

            space = await self.repo.get_space(ctx, space_id)
            if space is not None:
                is_personal = space.kind == SpaceKind.PERSONAL
            else:
                is_personal = space_id == "personal" or space_id.startswith("personal:")

            profile = UserProfile(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject_id,
                static_facts=static_facts,
                dynamic_context=dynamic_context,
                updated_at=utc_now(),
            )
            profile.rendered_md = self.projector.render_profile_md(profile)
            saved = await self.repo.save_profile(ctx, profile)
            await self.cache.invalidate_subject(ctx.tenant_id, space_id, subject_id)
            if (
                self.cfg.mode == "personal"
                and is_personal
                and _is_canonical_personal_space(space_id, subject_id)
            ):
                self.projector.sync_personal_profile_md(saved)
            return saved

    async def recall(
        self, ctx: RequestContext, space_id: str, req: RecallRequest
    ) -> RecallResponse:
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=True,
            check_monthly_tokens=True,
        )
        async with self.tracer.span(
            "memohub.recall",
            {
                "tenant_id": ctx.tenant_id,
                "space_id": space_id,
                "search_mode": req.search_mode,
                "hops": req.graph_hops,
            },
        ) as span_attrs:
            res = await self._recall_unchecked(ctx, space_id, req)
            span_attrs["degraded"] = res.degraded
            span_attrs["reranked"] = res.reranked
            span_attrs["item_count"] = len(res.items) + len(res.resource_chunks)
            span_attrs["tokens"] = res.used_tokens_estimate
            return res

    async def _recall_unchecked(
        self, ctx: RequestContext, space_id: str, req: RecallRequest
    ) -> RecallResponse:
        t0 = time.perf_counter()
        use_rerank = (
            req.enable_rerank if req.enable_rerank is not None else self.cfg.enable_rerank
        )
        active_reranker: RerankClient | None = None
        if use_rerank:
            # Fail-fast configuration guard BEFORE any early return or timeout try/except block.
            active_reranker = self.rerank_client or RerankClient(self.cfg)
            active_reranker.validate_config()

        if req.subject_id is not None:
            profile_subject = _validate_subject_id(req.subject_id)
            slot_subject_filter: str | None = profile_subject
        else:
            profile_subject = ctx.user_id
            slot_subject_filter = None
        profile = (
            await self._get_profile_unchecked(ctx, space_id, profile_subject)
            if req.include_profile
            else None
        )
        budget = (
            req.budget_tokens if req.budget_tokens > 0 else self.cfg.default_recall_budget_tokens
        )
        normalized_as_of = _normalize_utc(req.as_of) if req.as_of is not None else None
        intent_route, parsed_time_window = route_query(
            req.query,
            search_mode=req.search_mode,
            explicit_as_of=normalized_as_of,
            enable_short_circuit=req.enable_intent_short_circuit,
        )

        raw_slots: list[MemorySlot] = []
        if req.include_slots:
            raw_slots = await self.repo.list_slots(
                ctx,
                space_id,
                subject_id=slot_subject_filter,
                as_of=normalized_as_of,
            )
            if req.uri_prefix:
                raw_slots = self.projector.filter_slots_for_uri(req.uri_prefix, raw_slots)

        if intent_route.short_circuited or req.top_k <= 0 or recall_filters_are_empty(req.filters):
            selected_slots, _, used, _ = assemble_recall_with_slots(
                profile, raw_slots, [], budget
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return RecallResponse(
                profile=profile,
                slots=selected_slots,
                items=[],
                resource_chunks=[],
                used_tokens_estimate=used,
                truncated_count=0,
                latency_ms=latency_ms,
                degraded=False,
                graph_expanded_count=0,
                reranked=False,
                intent_route=intent_route,
                parsed_time_window=parsed_time_window,
            )

        excluded_ids: set[str] = {mid for mid in req.exclude_memory_ids if mid}
        cleaned_session_id = (req.session_id or "").strip()
        if cleaned_session_id:
            seen_ids = await self.cache.get_session_seen_ids(ctx, space_id, cleaned_session_id)
            excluded_ids.update(seen_ids)

        timeout_s = max(self.cfg.recall_timeout_ms, 1) / 1000.0
        candidate_cap = max(req.top_k * 2, 20)
        base_seed_top_k = candidate_cap if use_rerank else req.top_k
        overfetch_extra = len(excluded_ids)
        if req.max_per_source is not None:
            overfetch_extra += req.top_k * 2
        seed_top_k = min(max(base_seed_top_k + overfetch_extra, base_seed_top_k), 200)

        embed_captured: list[CapturedModelUsage] = []
        embed_latency_ms = 0.0
        embed_completed = False
        want_memories = req.search_mode in ("memories", "hybrid")
        want_resources = req.search_mode in ("resources", "hybrid")

        async def _core_search() -> tuple[list[MemoryItem], list[ResourceChunk]]:
            nonlocal embed_captured, embed_latency_ms, embed_completed
            t_emb = time.perf_counter()
            with capture_model_usage() as cap:
                query_vec = (await self.router.embed([req.query]))[0]
            embed_latency_ms = (time.perf_counter() - t_emb) * 1000.0
            embed_captured = list(cap)
            embed_completed = True
            mem_seeds: list[MemoryItem] = []
            res_chunks: list[ResourceChunk] = []
            if want_memories:
                mem_seeds = await self.repo.hybrid_search(
                    ctx=ctx,
                    space_id=space_id,
                    query=req.query,
                    query_embedding=query_vec,
                    as_of=normalized_as_of,
                    uri_prefix=req.uri_prefix,
                    top_k=seed_top_k,
                    filters=req.filters,
                )
            if want_resources:
                res_chunks = await self.repo.hybrid_search_resources(
                    ctx=ctx,
                    space_id=space_id,
                    query=req.query,
                    query_embedding=query_vec,
                    uri_prefix=req.uri_prefix,
                    top_k=seed_top_k,
                    filters=req.filters,
                )
            return mem_seeds, res_chunks

        core_start = time.perf_counter()
        try:
            seed_items, raw_resource_chunks = await asyncio.wait_for(
                _core_search(), timeout=timeout_s
            )
        except (TimeoutError, httpx.TimeoutException):
            selected_slots, _, used, _ = assemble_recall_with_slots(
                profile, raw_slots, [], budget
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.warning(
                "Recall core RRF timed out after %.2fms (timeout_ms=%d) for space=%s subject=%s; "
                "returning degraded profile+slots response",
                latency_ms,
                self.cfg.recall_timeout_ms,
                space_id,
                profile_subject,
            )
            return RecallResponse(
                profile=profile,
                slots=selected_slots,
                items=[],
                resource_chunks=[],
                used_tokens_estimate=used,
                truncated_count=0,
                latency_ms=latency_ms,
                degraded=True,
                graph_expanded_count=0,
                reranked=False,
                intent_route=intent_route,
                parsed_time_window=parsed_time_window,
            )
        finally:
            if embed_completed:
                await self.record_model_usage(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.EMBED,
                    captured=embed_captured,
                    default_model=self.cfg.embedding_model,
                    fallback_prompt=req.query,
                    latency_ms=embed_latency_ms,
                )

        # Phase B (Fine-grained degradation): graph expansion timeout skips graph ONLY,
        # preserving core RRF results instead of dropping all recall items!
        degraded = False
        neighbors: list[tuple[MemoryItem, int, float]] = []
        if want_memories and req.graph_hops in (1, 2) and seed_items:
            elapsed_core = time.perf_counter() - core_start
            rem_timeout_s = max(0.01, timeout_s - elapsed_core)
            graph_seed_ids = [m.id for m in seed_items[: req.top_k]]
            try:
                neighbors = await asyncio.wait_for(
                    self.repo.expand_graph_neighbors(
                        ctx=ctx,
                        space_id=space_id,
                        seed_memory_ids=graph_seed_ids,
                        hops=req.graph_hops,
                        as_of=normalized_as_of,
                        uri_prefix=req.uri_prefix,
                        filters=req.filters,
                        limit=candidate_cap,
                    ),
                    timeout=rem_timeout_s,
                )
            except (TimeoutError, httpx.TimeoutException):
                logger.warning(
                    "Recall graph expansion timed out for space=%s subject=%s; "
                    "preserving core RRF results",
                    space_id,
                    profile_subject,
                )
                degraded = True
                neighbors = []

        def _in_parsed_window(item: MemoryItem) -> bool:
            if not intent_route.time_window_applied or parsed_time_window is None:
                return False
            ts = _normalize_utc(item.valid_from)
            if parsed_time_window.start is not None and ts < parsed_time_window.start:
                return False
            if parsed_time_window.end is not None and ts > parsed_time_window.end:
                return False
            return True

        def _feedback_multiplier(item: MemoryItem) -> float:
            raw_w = item.attrs.get("feedback_weight")
            if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool):
                return max(0.5, min(1.5, float(raw_w)))
            return 1.0

        has_feedback_weights = any(
            abs(_feedback_multiplier(m) - 1.0) > 1e-6 for m in seed_items
        ) or any(abs(_feedback_multiplier(m) - 1.0) > 1e-6 for m, _, _ in neighbors)

        if neighbors or intent_route.time_window_applied or has_feedback_weights:
            scored: dict[str, tuple[float, MemoryItem]] = {}
            for rank, item in enumerate(seed_items, start=1):
                base_score = (1.0 / (60.0 + rank)) * _feedback_multiplier(item)
                if _in_parsed_window(item):
                    base_score += 0.008
                scored[item.id] = (base_score, item)
            for rank, (neighbor_item, hop_dist, weight) in enumerate(neighbors, start=1):
                hop_factor = 0.65 if hop_dist == 1 else 0.35
                n_score = (
                    (hop_factor * float(weight)) / (60.0 + rank)
                ) * _feedback_multiplier(neighbor_item)
                if _in_parsed_window(neighbor_item):
                    n_score += 0.004
                existing = scored.get(neighbor_item.id)
                if existing is None or n_score > existing[0]:
                    scored[neighbor_item.id] = (n_score, neighbor_item)
            fused_items = [
                item
                for _, item in sorted(
                    scored.values(),
                    key=lambda pair: (pair[0], _normalize_utc(pair[1].recorded_at), pair[1].id),
                    reverse=True,
                )
            ]
        else:
            fused_items = list(seed_items)

        # Cross-turn session_id / exclude_memory_ids deduplication + source diversity cap
        dedup_excluded_count = 0
        if excluded_ids:
            filtered_items: list[MemoryItem] = []
            for m in fused_items:
                if m.id in excluded_ids:
                    dedup_excluded_count += 1
                else:
                    filtered_items.append(m)
            fused_items = filtered_items

            filtered_chunks: list[ResourceChunk] = []
            for c in raw_resource_chunks:
                if c.id in excluded_ids:
                    dedup_excluded_count += 1
                else:
                    filtered_chunks.append(c)
            raw_resource_chunks = filtered_chunks

        if req.max_per_source is not None:
            fused_items = apply_source_diversity_cap(fused_items, req.max_per_source)
            raw_resource_chunks = apply_chunk_diversity_cap(
                raw_resource_chunks, req.max_per_source
            )

        non_rerank_limit = (
            req.top_k + min(len(neighbors), req.top_k) if req.graph_hops > 0 else req.top_k
        )
        reranked = False
        candidates: list[MemoryItem]
        if use_rerank and active_reranker is not None and fused_items:
            rerank_pool = fused_items[:candidate_cap]
            rerank_docs = [m.text for m in rerank_pool]
            rerank_cfg = getattr(active_reranker, "cfg", self.cfg)
            rerank_timeout_s = float(
                getattr(rerank_cfg, "rerank_timeout_s", self.cfg.rerank_timeout_s)
            )
            rerank_captured: list[CapturedModelUsage] = []
            rerank_latency_ms = 0.0

            async def _run_rerank() -> list[tuple[int, float]]:
                nonlocal rerank_captured, rerank_latency_ms
                t_rr = time.perf_counter()
                with capture_model_usage() as rr_cap:
                    res = await active_reranker.rerank(
                        req.query,
                        rerank_docs,
                        top_n=req.top_k,
                    )
                rerank_latency_ms = (time.perf_counter() - t_rr) * 1000.0
                rerank_captured = list(rr_cap)
                return res

            try:
                ranked = await asyncio.wait_for(
                    _run_rerank(),
                    timeout=rerank_timeout_s,
                )
            except ConfigurationError:
                raise
            except (TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                err_msg = str(exc) or type(exc).__name__
                for secret in (
                    self.cfg.rerank_api_key.strip(),
                    str(getattr(rerank_cfg, "rerank_api_key", "")).strip(),
                ):
                    if secret and secret in err_msg:
                        err_msg = err_msg.replace(secret, "[REDACTED]")
                logger.warning(
                    "Rerank degraded for space=%s subject=%s (%s); "
                    "preserving RRF+graph ranking",
                    space_id,
                    profile_subject,
                    err_msg,
                )
                degraded = True
                reranked = False
                candidates = fused_items[:non_rerank_limit]
            else:
                await self.record_model_usage(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.RERANK,
                    captured=rerank_captured,
                    default_model=(
                        getattr(active_reranker, "model_name", "") or self.cfg.rerank_model
                    ),
                    fallback_prompt=f"{req.query}\n" + "\n".join(rerank_docs),
                    latency_ms=rerank_latency_ms,
                )
                reordered: list[MemoryItem] = []
                seen_idx: set[int] = set()
                for idx, _score in ranked:
                    if 0 <= idx < len(rerank_pool) and idx not in seen_idx:
                        seen_idx.add(idx)
                        reordered.append(rerank_pool[idx])
                candidates = reordered[: req.top_k]
                reranked = True
        else:
            candidates = fused_items[:non_rerank_limit]

        chunk_candidates = raw_resource_chunks[: req.top_k]
        seed_id_set = {m.id for m in seed_items}
        selected_slots, selected_items, selected_chunks, used, truncated = assemble_recall_hybrid(
            profile, raw_slots, candidates, chunk_candidates, budget
        )
        if cleaned_session_id:
            returned_ids = [m.id for m in selected_items] + [c.id for c in selected_chunks]
            if returned_ids:
                seen_ttl = max(self.cfg.redis_cache_ttl_s, 3600)
                await self.cache.add_session_seen_ids(
                    ctx, space_id, cleaned_session_id, returned_ids, ttl_s=seen_ttl
                )
        graph_expanded_count = (
            sum(1 for item in selected_items if item.id not in seed_id_set)
            if req.graph_hops > 0
            else 0
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RecallResponse(
            profile=profile,
            slots=selected_slots,
            items=selected_items,
            resource_chunks=selected_chunks,
            used_tokens_estimate=used,
            truncated_count=truncated,
            latency_ms=latency_ms,
            degraded=degraded,
            graph_expanded_count=graph_expanded_count,
            reranked=reranked,
            intent_route=intent_route,
            parsed_time_window=parsed_time_window,
            session_dedup_excluded_count=dedup_excluded_count,
        )

    async def _should_route_to_review(
        self,
        ctx: RequestContext,
        space: SpaceRecord | None,
        space_id: str,
        target_visibility: Visibility,
    ) -> bool:
        review_policy = effective_review_policy(space, space_id)
        require_self_approval = bool(
            space.config.get("review_require_self_approval", False)
            if space is not None
            else False
        )
        actor_is_approver = await self.repo.is_space_approver(ctx, space_id)
        return requires_review(
            review_policy,
            target_visibility,
            is_slot_conflict=False,
            actor_is_approver=actor_is_approver,
            require_self_approval=require_self_approval,
        )

    async def _assert_restricted_bucket_writable(
        self,
        ctx: RequestContext,
        space_id: str,
        obs_uri: str,
        owner_scope: str,
    ) -> None:
        if "admin" in ctx.roles:
            return
        checker = getattr(self.repo, "assert_restricted_observation_writable", None)
        if checker is None:
            raise PermissionError(
                f"Write ACL check unavailable for restricted observation in space {space_id!r}"
            )
        await checker(ctx, space_id, obs_uri, owner_scope)

    async def reflect(
        self,
        ctx: RequestContext,
        space_id: str,
        req: ReflectRequest,
    ) -> ReflectResponse:
        """Bounded <=3-hop read-only-by-default drill-down Q&A over authorized memory."""
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=True,
            check_monthly_tokens=True,
            check_write_capacity=req.save_as_observation,
        )
        t0 = time.perf_counter()
        query = req.query.strip()
        if not query:
            raise InvalidInputError("Reflect query must be a non-empty string")
        if req.subject_id is not None:
            _validate_subject_id(req.subject_id)
        if req.save_as_observation and req.as_of is not None:
            raise InvalidInputError(
                "save_as_observation cannot be combined with historical as_of"
            )
        normalized_as_of = _normalize_utc(req.as_of) if req.as_of is not None else None
        norm_uri_prefix = (
            self.projector.normalize_uri(req.uri_prefix)
            if req.uri_prefix is not None and req.uri_prefix.strip()
            else None
        )

        # Step 1: Bounded <=3-hop authorized evidence collection
        recall_hops = min(req.max_hops, 2)
        recall_resp = await self._recall_unchecked(
            ctx,
            space_id,
            RecallRequest(
                query=query,
                subject_id=req.subject_id,
                as_of=normalized_as_of,
                budget_tokens=req.budget_tokens,
                top_k=req.top_k,
                include_profile=req.include_profile,
                include_slots=req.include_slots,
                uri_prefix=req.uri_prefix,
                filters=req.filters,
                graph_hops=recall_hops,
                enable_rerank=req.enable_rerank,
            ),
        )
        degraded = recall_resp.degraded

        recall_item_count = len(recall_resp.items)
        seed_item_count = max(0, recall_item_count - recall_resp.graph_expanded_count)
        collected_items: list[MemoryItem] = list(recall_resp.items)
        seen_item_ids: set[str] = {m.id for m in collected_items}
        allows_obs_layer = (
            req.filters is None
            or req.filters.layers is None
            or MemoryLayer.L2_OBSERVATION in req.filters.layers
        )
        if (
            req.max_hops >= 2
            and not any(m.layer == MemoryLayer.L2_OBSERVATION for m in collected_items)
            and allows_obs_layer
            and not recall_filters_are_empty(req.filters)
        ):
            obs_filters = (
                req.filters.model_copy(update={"layers": [MemoryLayer.L2_OBSERVATION]})
                if req.filters is not None
                else RecallFilters(layers=[MemoryLayer.L2_OBSERVATION])
            )
            timeout_s = max(self.cfg.recall_timeout_ms, 1) / 1000.0

            obs_embed_captured: list[CapturedModelUsage] = []
            obs_embed_latency_ms = 0.0
            obs_embed_completed = False

            async def _search_observations() -> list[MemoryItem]:
                nonlocal obs_embed_captured, obs_embed_latency_ms, obs_embed_completed
                t_oemb = time.perf_counter()
                with capture_model_usage() as ocap:
                    query_vec = (await self.router.embed([query]))[0]
                obs_embed_latency_ms = (time.perf_counter() - t_oemb) * 1000.0
                obs_embed_captured = list(ocap)
                obs_embed_completed = True
                return await self.repo.hybrid_search(
                    ctx=ctx,
                    space_id=space_id,
                    query=query,
                    query_embedding=query_vec,
                    as_of=normalized_as_of,
                    uri_prefix=req.uri_prefix,
                    top_k=min(4, req.top_k),
                    filters=obs_filters,
                )

            try:
                extra_obs = await asyncio.wait_for(_search_observations(), timeout=timeout_s)
            except (TimeoutError, httpx.TimeoutException):
                degraded = True
                extra_obs = []
            finally:
                if obs_embed_completed:
                    await self.record_model_usage(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        operation=UsageOperation.EMBED,
                        captured=obs_embed_captured,
                        default_model=self.cfg.embedding_model,
                        fallback_prompt=query,
                        latency_ms=obs_embed_latency_ms,
                    )
            for obs in extra_obs:
                if obs.id not in seen_item_ids and obs.layer == MemoryLayer.L2_OBSERVATION:
                    seen_item_ids.add(obs.id)
                    collected_items.append(obs)

        space = await self.repo.get_space(ctx, space_id)
        is_personal = (
            space.kind == SpaceKind.PERSONAL
            if space is not None
            else (space_id == "personal" or space_id.startswith("personal:"))
        )

        evidence_entries: list[_ReflectEvidence] = []
        used_tokens = 0

        # 1a. Profile evidence (respecting historical as_of, uri_prefix scope & visibility filters)
        profile = recall_resp.profile
        if (
            profile is not None
            and (profile.static_facts or profile.dynamic_context)
            and (
                normalized_as_of is None
                or _normalize_utc(profile.updated_at) <= normalized_as_of
            )
        ):
            profile_vis = Visibility.PRIVATE if is_personal else Visibility.TEAM
            profile_uri = (
                f"mem://personal/{profile.subject_id}/profile/persona.md"
                if is_personal
                else None
            )
            profile_in_uri_scope = (
                norm_uri_prefix is None
                or norm_uri_prefix == "mem://"
                or (
                    profile_uri is not None
                    and UriProjector._match_scope(norm_uri_prefix, profile_uri)
                )
            )
            if profile_in_uri_scope and (
                req.filters is None
                or req.filters.visibilities is None
                or profile_vis in req.filters.visibilities
            ):
                parts: list[str] = []
                if profile.static_facts:
                    parts.append("Static: " + "; ".join(profile.static_facts))
                if profile.dynamic_context:
                    parts.append("Dynamic: " + "; ".join(profile.dynamic_context))
                profile_text = " | ".join(parts)
                prompt_text = f"[profile:{profile.subject_id}] {profile_text}"
                tok = estimate_tokens(prompt_text) + 4
                if used_tokens + tok <= req.budget_tokens:
                    evidence_entries.append(
                        _ReflectEvidence(
                            index=len(evidence_entries) + 1,
                            kind="profile",
                            prompt_text=prompt_text,
                            excerpt=profile_text[:240],
                            visibility=profile_vis,
                            subject_id=profile.subject_id,
                            uri_path=profile_uri,
                        )
                    )
                    used_tokens += tok

        # 1b. Structured Slot evidence
        for slot in recall_resp.slots:
            if (
                req.filters is not None
                and req.filters.visibilities is not None
                and slot.visibility not in req.filters.visibilities
            ):
                continue
            val_json = json.dumps(slot.value, ensure_ascii=False)
            prompt_text = f"[slot:{slot.slot_key}] ({slot.uri_path}) {slot.slot_key} = {val_json}"
            tok = estimate_tokens(prompt_text) + 4
            if used_tokens + tok > req.budget_tokens:
                continue
            evidence_entries.append(
                _ReflectEvidence(
                    index=len(evidence_entries) + 1,
                    kind="slot",
                    prompt_text=prompt_text,
                    excerpt=f"{slot.slot_key} = {val_json}"[:240],
                    visibility=slot.visibility,
                    subject_id=slot.subject_id,
                    slot_key=slot.slot_key,
                    source_id=slot.source_id,
                    uri_path=slot.uri_path,
                    restricted_bucket=(
                        normalize_restricted_uri_bucket(slot.uri_path)
                        if slot.visibility == Visibility.RESTRICTED
                        else None
                    ),
                    agent_id=slot.agent_id if slot.visibility == Visibility.AGENT else None,
                )
            )
            used_tokens += tok

        # 1c. Recalled L1 facts, light-graph neighbors, and L2 observations
        included_memory_items: list[MemoryItem] = []
        included_recall_indices: list[int] = []
        included_any_observation = False
        for item_pos, item in enumerate(collected_items):
            kind: Literal["memory", "observation"] = (
                "observation" if item.layer == MemoryLayer.L2_OBSERVATION else "memory"
            )
            tag = "observation" if kind == "observation" else f"memory:{item.fact_type.value}"
            prompt_text = (
                f"[{tag}] ({item.uri_path}, "
                f"valid_from={_normalize_utc(item.valid_from).isoformat()}) {item.text}"
            )
            tok = estimate_tokens(prompt_text) + 4
            if used_tokens + tok > req.budget_tokens:
                continue
            evidence_entries.append(
                _ReflectEvidence(
                    index=len(evidence_entries) + 1,
                    kind=kind,
                    prompt_text=prompt_text,
                    excerpt=item.text.strip()[:240],
                    visibility=item.visibility,
                    subject_id=item.user_id,
                    memory_id=item.id,
                    uri_path=item.uri_path,
                    restricted_bucket=(
                        _item_restricted_bucket(item)
                        if item.visibility == Visibility.RESTRICTED
                        else None
                    ),
                    memory_item=item,
                    agent_id=item.agent_id if item.visibility == Visibility.AGENT else None,
                )
            )
            used_tokens += tok
            included_memory_items.append(item)
            if item_pos < recall_item_count:
                included_recall_indices.append(item_pos)
            if kind == "observation":
                included_any_observation = True

        # Compute hops_executed strictly from evidence items that survived budget_tokens
        hops_executed = 0
        if recall_resp.graph_expanded_count > 0 and (
            len(included_recall_indices) > seed_item_count
            or any(idx >= seed_item_count for idx in included_recall_indices)
        ):
            hops_executed = min(req.max_hops, 2)
        if req.max_hops >= 2 and included_any_observation:
            hops_executed = max(hops_executed, 2)

        # 1d. Hop-3 bounded L0 provenance drill-down (SQL-ACL-enforced get_provenance + uri_prefix)
        if req.max_hops == 3 and included_memory_items:
            seen_source_ids: set[str] = set()
            added_any_source = False
            for item in included_memory_items[:3]:
                sources = await self.get_provenance(ctx, item.id)
                for src in sources:
                    if src.id in seen_source_ids:
                        continue
                    if (
                        normalized_as_of is not None
                        and _normalize_utc(src.occurred_at) > normalized_as_of
                    ):
                        continue
                    if src.trust_level == "untrusted":
                        continue
                    if (
                        req.filters is not None
                        and req.filters.visibilities is not None
                        and src.visibility not in req.filters.visibilities
                    ):
                        continue
                    raw_hint = (src.uri_hint or "").strip()
                    if raw_hint:
                        try:
                            src_uri = self.projector.normalize_uri(raw_hint)
                        except InvalidInputError:
                            continue
                    else:
                        src_uri = item.uri_path
                    if norm_uri_prefix is not None and norm_uri_prefix != "mem://":
                        try:
                            norm_src_uri = self.projector.normalize_uri(src_uri)
                        except InvalidInputError:
                            continue
                        if not UriProjector._match_scope(norm_uri_prefix, norm_src_uri):
                            continue
                    compact_src = " ".join(src.content.split())
                    if not compact_src:
                        continue
                    src_excerpt = (
                        compact_src[:397].rstrip() + "..."
                        if len(compact_src) > 400
                        else compact_src
                    )
                    prompt_text = (
                        f"[source:{src.id}] (memory={item.id}, "
                        f"occurred_at={_normalize_utc(src.occurred_at).isoformat()}) "
                        f"{src_excerpt}"
                    )
                    tok = estimate_tokens(prompt_text) + 4
                    if used_tokens + tok > req.budget_tokens:
                        continue
                    src_restricted_bucket: str | None = None
                    if src.visibility == Visibility.RESTRICTED:
                        if raw_hint:
                            src_restricted_bucket = normalize_restricted_uri_bucket(src_uri)
                        else:
                            src_restricted_bucket = _item_restricted_bucket(item)
                    evidence_entries.append(
                        _ReflectEvidence(
                            index=len(evidence_entries) + 1,
                            kind="source",
                            prompt_text=prompt_text,
                            excerpt=src_excerpt,
                            visibility=src.visibility,
                            subject_id=src.subject_id,
                            memory_id=item.id,
                            source_id=src.id,
                            uri_path=src_uri,
                            restricted_bucket=src_restricted_bucket,
                            agent_id=src.agent_id if src.visibility == Visibility.AGENT else None,
                        )
                    )
                    used_tokens += tok
                    seen_source_ids.add(src.id)
                    added_any_source = True
                    break
            if added_any_source:
                hops_executed = 3

        # Zero authorized evidence -> clean empty response, zero LLM call, zero DB write
        if not evidence_entries:
            return ReflectResponse(
                space_id=space_id,
                answer="No authorized memory evidence found for this query.",
                citations=[],
                evidence_count=0,
                hops_executed=0,
                saved_observation_id=None,
                review_id=None,
                used_tokens_estimate=0,
                degraded=degraded,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # Capture subject erasure epochs across ALL evidence subjects prior to LLM await
        derived_subjects_set: set[str] = {
            ev.subject_id.strip()
            for ev in evidence_entries
            if isinstance(ev.subject_id, str) and ev.subject_id.strip()
        }
        captured_epochs: dict[str, tuple[int, int]] = {}
        if req.save_as_observation:
            involved_subjects = {ctx.user_id} | derived_subjects_set
            if req.subject_id:
                involved_subjects.add(req.subject_id)
            captured_epochs = self.worker.capture_subject_epochs(
                ctx.tenant_id, space_id, involved_subjects
            )

        # Step 2: Integer-index anti-hallucination synthesis
        evidence_lines = [(ev.index, ev.prompt_text) for ev in evidence_entries]
        evidence_map = {ev.index: ev for ev in evidence_entries}
        t_ref = time.perf_counter()
        with capture_model_usage() as ref_captured:
            synthesis = await self.router.reflect(query, evidence_lines)
        ref_latency_ms = (time.perf_counter() - t_ref) * 1000.0
        await self.record_model_usage(
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            operation=UsageOperation.REFLECT,
            captured=list(ref_captured),
            default_model=getattr(self.router, "model_name", "") or self.cfg.llm_model,
            fallback_prompt=f"{query}\n" + "\n".join(txt for _, txt in evidence_lines),
            fallback_completion=synthesis.model_dump_json(warnings="none", fallback=str),
            latency_ms=ref_latency_ms,
        )

        citations: list[ReflectCitation] = []
        seen_cited: set[int] = set()
        for raw_idx in synthesis.cited_indices:
            if (
                isinstance(raw_idx, int)
                and not isinstance(raw_idx, bool)
                and raw_idx in evidence_map
                and raw_idx not in seen_cited
            ):
                seen_cited.add(raw_idx)
                ev = evidence_map[raw_idx]
                citations.append(
                    ReflectCitation(
                        index=ev.index,
                        kind=ev.kind,
                        memory_id=ev.memory_id,
                        slot_key=ev.slot_key,
                        source_id=ev.source_id,
                        uri_path=ev.uri_path,
                        visibility=ev.visibility,
                        excerpt=ev.excerpt,
                    )
                )

        answer_text = synthesis.answer.strip()
        if not req.save_as_observation:
            return ReflectResponse(
                space_id=space_id,
                answer=answer_text,
                citations=citations,
                evidence_count=len(evidence_entries),
                hops_executed=hops_executed,
                saved_observation_id=None,
                review_id=None,
                used_tokens_estimate=used_tokens,
                degraded=degraded,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # Step 3: Explicit save_as_observation=True privacy & governance guard
        # 3.1 Whole-evidence-set privacy anti-laundering guard (ALL fed evidence, not only cited)
        target_visibility = _resolve_reflect_save_visibility(
            is_personal=is_personal,
            requested_visibility=req.visibility,
            evidence_entries=evidence_entries,
            caller_agent_id=ctx.agent_id,
        )

        restricted_buckets = {
            ev.restricted_bucket
            for ev in evidence_entries
            if ev.visibility == Visibility.RESTRICTED and ev.restricted_bucket is not None
        }
        obs_id = f"obs_{uuid.uuid4().hex[:12]}"
        obs_user_id = ctx.user_id
        obs_agent_id = ctx.agent_id
        target_bucket_uri = (
            next(iter(restricted_buckets))
            if (target_visibility == Visibility.RESTRICTED and len(restricted_buckets) == 1)
            else (
                normalize_restricted_uri_bucket(norm_uri_prefix or "mem://")
                if target_visibility == Visibility.RESTRICTED
                else "mem://"
            )
        )
        obs_uri = build_observation_uri(
            space_id,
            target_visibility,
            user_id=obs_user_id,
            agent_id=obs_agent_id,
            uri_path=target_bucket_uri,
            obs_id=obs_id,
        )
        owner_scope = compute_entity_owner_scope(
            target_visibility,
            user_id=obs_user_id,
            agent_id=obs_agent_id,
            uri_path=target_bucket_uri,
        )

        # 3.2 Space & target visibility Write ACL
        if is_personal and not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for personal space {space_id!r}")
        if target_visibility == Visibility.PRIVATE:
            if not obs_user_id or not obs_user_id.strip():
                raise PermissionError("PRIVATE observation write requires caller user_id")
        elif target_visibility == Visibility.AGENT:
            if not obs_agent_id or not obs_agent_id.strip():
                raise PermissionError("AGENT observation write requires caller agent_id")
        elif target_visibility == Visibility.TEAM:
            if not await self.repo.can_write_space(ctx, space_id):
                raise PermissionError(f"Write access denied for team space {space_id!r}")
        elif target_visibility == Visibility.RESTRICTED:
            await self._assert_restricted_bucket_writable(ctx, space_id, obs_uri, owner_scope)

        # 3.3 WriteGuard sanitization / prompt-injection block
        guarded = self.guard.inspect_and_redact(answer_text)
        sanitized_answer = guarded.sanitized_text.strip()
        if guarded.trust_level == "untrusted" or not sanitized_answer:
            return ReflectResponse(
                space_id=space_id,
                answer=sanitized_answer or answer_text,
                citations=citations,
                evidence_count=len(evidence_entries),
                hops_executed=hops_executed,
                saved_observation_id=None,
                review_id=None,
                used_tokens_estimate=used_tokens,
                degraded=degraded,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # Complete lineage collection across ALL fed evidence for GDPR erasure closure
        all_fed_memory_ids_set: set[str] = set()
        all_source_ids: list[str] = []
        seen_all_src_ids: set[str] = set()
        same_bucket_l1_parents: list[MemoryItem] = []
        seen_l1_parent_ids: set[str] = set()
        has_cross_bucket_memory_item = False

        for ev in evidence_entries:
            if ev.source_id and ev.source_id not in seen_all_src_ids:
                seen_all_src_ids.add(ev.source_id)
                all_source_ids.append(ev.source_id)
            m = ev.memory_item
            if m is None:
                continue
            all_fed_memory_ids_set.add(m.id)
            raw_parent_ids = m.attrs.get("parent_memory_ids")
            if isinstance(raw_parent_ids, list):
                for pid in raw_parent_ids:
                    if isinstance(pid, str) and pid.strip():
                        all_fed_memory_ids_set.add(pid.strip())
            for sid in m.source_ids:
                if sid and sid not in seen_all_src_ids:
                    seen_all_src_ids.add(sid)
                    all_source_ids.append(sid)

            p_scope = compute_entity_owner_scope(
                m.visibility,
                user_id=m.user_id,
                agent_id=m.agent_id,
                uri_path=m.uri_path,
            )
            if m.layer == MemoryLayer.L2_OBSERVATION and m.visibility == Visibility.RESTRICTED:
                item_scope = f"uri:{_item_restricted_bucket(m)}"
            else:
                item_scope = p_scope
            if m.visibility != target_visibility or item_scope != owner_scope:
                has_cross_bucket_memory_item = True
            if (
                m.layer == MemoryLayer.L1_FACT
                and m.status == MemoryStatus.ACTIVE
                and m.valid_to is None
                and m.visibility == target_visibility
                and p_scope == owner_scope
                and m.id not in seen_l1_parent_ids
            ):
                seen_l1_parent_ids.add(m.id)
                same_bucket_l1_parents.append(m)

        l1_parent_id_set = {p.id for p in same_bucket_l1_parents}
        all_fed_memory_ids = sorted(all_fed_memory_ids_set)
        derived_subjects = sorted(derived_subjects_set)
        can_use_dream_commit = (
            bool(same_bucket_l1_parents)
            and not has_cross_bucket_memory_item
            and all_fed_memory_ids_set.issubset(l1_parent_id_set)
        )

        parent_source_pairs: list[tuple[str, str]] = []
        paired_src_ids: set[str] = set()
        for p in same_bucket_l1_parents:
            for sid in p.source_ids:
                if sid and sid not in paired_src_ids:
                    paired_src_ids.add(sid)
                    parent_source_pairs.append((p.id, sid))
        for sid in all_source_ids:
            if sid not in paired_src_ids:
                paired_src_ids.add(sid)
                parent_source_pairs.append(("", sid))

        obs_attrs: dict[str, Any] = {
            "bucket_scope": owner_scope,
            "reflect_query": query,
            "parent_memory_ids": (
                sorted(l1_parent_id_set) if can_use_dream_commit else all_fed_memory_ids
            ),
            "derived_from_subjects": derived_subjects,
            "decay_weight": 1.0,
        }
        now = utc_now()
        content_hash = _fact_md5(sanitized_answer)

        # 3.4 Space review_policy routing
        if await self._should_route_to_review(ctx, space, space_id, target_visibility):
            if self.worker.has_subject_epoch_changed(ctx.tenant_id, space_id, captured_epochs):
                return ReflectResponse(
                    space_id=space_id,
                    answer=sanitized_answer,
                    citations=citations,
                    evidence_count=len(evidence_entries),
                    hops_executed=hops_executed,
                    saved_observation_id=None,
                    review_id=None,
                    used_tokens_estimate=used_tokens,
                    degraded=degraded,
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            review = ReviewItem(
                id=f"revq_{uuid.uuid4().hex[:12]}",
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=obs_user_id,
                kind=ReviewKind.MEMORY_ITEM,
                status=ReviewStatus.PENDING,
                visibility=target_visibility,
                uri_path=obs_uri,
                target_key=content_hash,
                payload={
                    "memory_id": obs_id,
                    "text": sanitized_answer,
                    "summary_l0": sanitized_answer[:80],
                    "fact_type": FactType.WORLD.value,
                    "layer": MemoryLayer.L2_OBSERVATION.value,
                    "uri_subpath": "observations",
                    "uri_path": obs_uri,
                    "content_hash": content_hash,
                    "valid_from": now.isoformat(),
                    "mentioned_at": now.isoformat(),
                    "confidence": synthesis.confidence,
                    "source_ids": all_source_ids,
                    "attrs": obs_attrs,
                    "reflect_query": query,
                    "extractor_model": getattr(self.router, "model_name", self.cfg.llm_model),
                    "prompt_version": self.cfg.prompt_version,
                },
                submitted_by=ctx.user_id,
                submitted_agent_id=ctx.agent_id,
                created_at=now,
            )
            async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, obs_user_id):
                if self.worker.has_subject_epoch_changed(ctx.tenant_id, space_id, captured_epochs):
                    created_review: ReviewItem | None = None
                else:
                    created_review = await self.repo.create_review(ctx, review)
            return ReflectResponse(
                space_id=space_id,
                answer=sanitized_answer,
                citations=citations,
                evidence_count=len(evidence_entries),
                hops_executed=hops_executed,
                saved_observation_id=None,
                review_id=created_review.id if created_review is not None else None,
                used_tokens_estimate=used_tokens,
                degraded=degraded,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 3.5 Direct persistence (embedding outside tx, never superseding existing Dream obs)
        t_obs_emb = time.perf_counter()
        with capture_model_usage() as obs_emb_captured:
            vec = (await self.router.embed([sanitized_answer]))[0]
        obs_emb_latency_ms = (time.perf_counter() - t_obs_emb) * 1000.0
        await self.record_model_usage(
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            operation=UsageOperation.EMBED,
            captured=list(obs_emb_captured),
            default_model=self.cfg.embedding_model,
            fallback_prompt=sanitized_answer,
            latency_ms=obs_emb_latency_ms,
        )
        if self.worker.has_subject_epoch_changed(ctx.tenant_id, space_id, captured_epochs):
            return ReflectResponse(
                space_id=space_id,
                answer=sanitized_answer,
                citations=citations,
                evidence_count=len(evidence_entries),
                hops_executed=hops_executed,
                saved_observation_id=None,
                review_id=None,
                used_tokens_estimate=used_tokens,
                degraded=degraded,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        mentioned_at = (
            max(_normalize_utc(p.mentioned_at) for p in same_bucket_l1_parents)
            if same_bucket_l1_parents
            else now
        )
        obs_item = MemoryItem(
            id=obs_id,
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            user_id=obs_user_id,
            agent_id=obs_agent_id,
            visibility=target_visibility,
            uri_path=obs_uri,
            layer=MemoryLayer.L2_OBSERVATION,
            fact_type=FactType.WORLD,
            text=sanitized_answer,
            summary_l0=sanitized_answer[:80],
            content_hash=content_hash,
            attrs=obs_attrs,
            valid_from=now,
            recorded_at=now,
            mentioned_at=mentioned_at,
            confidence=synthesis.confidence,
            proof_count=max(1, len(same_bucket_l1_parents)),
            status=MemoryStatus.ACTIVE,
            source_ids=all_source_ids,
            extractor_model=getattr(self.router, "model_name", self.cfg.llm_model),
            prompt_version=self.cfg.prompt_version,
            version=1,
        )

        saved_obs_id: str | None = None
        if can_use_dream_commit:
            expected_parent_versions = {p.id: int(p.version) for p in same_bucket_l1_parents}
            committed = await self.repo.commit_dream_observation(
                ctx,
                obs_item,
                vec,
                bucket_scope=owner_scope,
                expected_parent_versions=expected_parent_versions,
                parent_source_pairs=parent_source_pairs,
                supersede_existing_in_bucket=False,
            )
            saved_obs_id = committed.id if committed is not None else None
        else:
            committed = await self.repo.upsert_memory(ctx, obs_item, vec)
            saved_obs_id = committed.id

        if (
            saved_obs_id is not None
            and self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and is_personal
            and _is_canonical_personal_space(space_id, ctx.user_id)
        ):
            async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, ctx.user_id):
                if not self.worker.has_subject_epoch_changed(
                    ctx.tenant_id, space_id, captured_epochs
                ):
                    all_active = await self.repo.list_by_uri(ctx, space_id, "mem://")
                    active_obs = [
                        m
                        for m in all_active
                        if m.layer == MemoryLayer.L2_OBSERVATION
                        and m.status == MemoryStatus.ACTIVE
                        and m.valid_to is None
                        and m.user_id == ctx.user_id
                    ]
                    self.projector.sync_personal_observations_md(
                        space_id, ctx.user_id, active_obs
                    )

        return ReflectResponse(
            space_id=space_id,
            answer=sanitized_answer,
            citations=citations,
            evidence_count=len(evidence_entries),
            hops_executed=hops_executed,
            saved_observation_id=saved_obs_id,
            review_id=None,
            used_tokens_estimate=used_tokens,
            degraded=degraded,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    async def _query_graph_with_entity_map(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity: str | None = None,
        memory_id: str | None = None,
        hops: int = 1,
        as_of: datetime | None = None,
        limit: int = 50,
    ) -> tuple[GraphQueryResponse, dict[str, list[str]]]:
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0 or hops > 2:
            raise InvalidInputError(f"hops must be between 0 and 2, got {hops!r}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
            raise InvalidInputError(f"limit must be between 1 and 200, got {limit!r}")

        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        entity_name = entity.strip() if entity is not None else None
        clean_memory_id = memory_id.strip() if memory_id is not None else None
        entities, links, items = await self.repo.query_graph(
            ctx,
            space_id,
            entity_name=entity_name,
            memory_id=clean_memory_id,
            hops=hops,
            as_of=normalized_as_of,
            limit=limit,
        )
        node_entity_ids: dict[str, list[str]] = {}
        for item in items:
            raw_eids = item.attrs.get("entity_ids")
            if isinstance(raw_eids, list):
                eids = [eid for eid in raw_eids if isinstance(eid, str) and eid]
                if eids:
                    node_entity_ids[item.id] = eids
        graph = GraphQueryResponse(
            space_id=space_id,
            hops=hops,
            entities=entities,
            links=links,
            nodes=[GraphNodeSummary.from_memory_item(m) for m in items],
        )
        return graph, node_entity_ids

    async def query_graph(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity: str | None = None,
        memory_id: str | None = None,
        hops: int = 1,
        as_of: datetime | None = None,
        limit: int = 50,
    ) -> GraphQueryResponse:
        """Query authorized relational light-graph subgraph with SQL ACL & bi-temporal as_of."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        graph, _ = await self._query_graph_with_entity_map(
            ctx,
            space_id,
            entity=entity,
            memory_id=memory_id,
            hops=hops,
            as_of=as_of,
            limit=limit,
        )
        return graph

    async def query_graph_mermaid(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        entity: str | None = None,
        memory_id: str | None = None,
        hops: int = 1,
        as_of: datetime | None = None,
        limit: int = 50,
    ) -> str:
        """Query authorized light-graph subgraph and render escaped Mermaid flowchart LR."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        graph, node_entity_ids = await self._query_graph_with_entity_map(
            ctx,
            space_id,
            entity=entity,
            memory_id=memory_id,
            hops=hops,
            as_of=as_of,
            limit=limit,
        )
        return self.projector.render_graph_mermaid(graph, node_entity_ids=node_entity_ids)

    @staticmethod
    def _resolve_profile_target(
        space_id: str, normalized_uri: str, ctx: RequestContext
    ) -> str | None:
        if normalized_uri.startswith("mem://personal/"):
            rest = normalized_uri[len("mem://personal/") :]
            first_seg = rest.split("/", 1)[0]
            if first_seg:
                return first_seg
        if space_id.startswith("personal:"):
            subj = space_id.split(":", 1)[1]
            return subj or ctx.user_id
        if space_id == "personal":
            return ctx.user_id
        return None

    async def grep_uri(
        self, ctx: RequestContext, req: GrepRequest
    ) -> GrepResponse:
        """Execute SQL-ACL-enforced exact or regex grep across authorized mem:// items."""
        async with self.tracer.span(
            "memohub.grep",
            {"tenant_id": ctx.tenant_id, "space_id": req.space_id},
        ) as span_attrs:
            if ctx.scoped_space_id is not None and ctx.scoped_space_id != req.space_id:
                raise PermissionError(
                    f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
                )
            await self.enforce_quota(ctx.tenant_id, check_qps=True)
            norm_prefix = self.projector.normalize_uri(req.uri_prefix)
            compiled = validate_grep_pattern(
                req.pattern, regex=req.regex, case_sensitive=req.case_sensitive
            )
            normalized_as_of = _normalize_utc(req.as_of) if req.as_of is not None else None
            raw_candidates = await self.repo.scan_grep_candidates(
                ctx,
                req.space_id,
                uri_prefix=norm_prefix,
                as_of=normalized_as_of,
                include_kinds=req.include_kinds,
                limit=req.max_scan_items + 1,
            )
            has_more = len(raw_candidates) > req.max_scan_items
            bounded = raw_candidates[: req.max_scan_items]
            grep_timeout_ms = min(max(self.cfg.recall_timeout_ms, 50), 500)
            res = execute_grep(
                bounded,
                req,
                compiled=compiled,
                has_more_candidates=has_more,
                timeout_ms=grep_timeout_ms,
            )
            span_attrs["item_count"] = len(res.matches)
            return res

    async def list_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri: str = "mem://",
        as_of: datetime | None = None,
    ) -> list[UriNode]:
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        normalized = self.projector.normalize_uri(uri)
        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        if self.projector.is_timeline_uri(normalized):
            items = await self.repo.list_by_uri(ctx, space_id, "mem://", as_of=normalized_as_of)
            resources, _ = await self.repo.list_resources(
                ctx, space_id, as_of=normalized_as_of, limit=500
            )
            return self.projector.list_timeline_children(normalized, items, resources)

        query_prefix = (
            normalized
            if (normalized == "mem://" or normalized.endswith("/"))
            else f"{normalized}/"
        )
        items = await self.repo.list_by_uri(
            ctx, space_id, query_prefix, as_of=normalized_as_of
        )
        slots = await self.repo.list_slots(ctx, space_id, as_of=normalized_as_of)
        resources, _ = await self.repo.list_resources(
            ctx, space_id, uri_prefix=query_prefix, as_of=normalized_as_of, limit=500
        )
        attachments, _ = await self.repo.list_attachments(ctx, space_id, limit=500)
        if normalized_as_of is not None:
            attachments = [
                a for a in attachments if _normalize_utc(a.created_at) <= normalized_as_of
            ]
        target_subject = self._resolve_profile_target(space_id, normalized, ctx)
        profile = (
            await self._get_cached_profile(ctx, space_id, target_subject)
            if target_subject is not None
            else None
        )
        return self.projector.list_uri_children(
            normalized,
            items,
            profile=profile,
            slots=slots,
            resources=resources,
            attachments=attachments,
        )

    async def browse_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri: str,
        tier: UriTier = UriTier.L1,
        as_of: datetime | None = None,
    ) -> str:
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        normalized = self.projector.normalize_uri(uri)
        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None

        if self.projector.is_timeline_uri(normalized):
            items = await self.repo.list_by_uri(ctx, space_id, "mem://", as_of=normalized_as_of)
            resources, _ = await self.repo.list_resources(
                ctx, space_id, as_of=normalized_as_of, limit=500
            )
            return self.projector.render_timeline_view(normalized, items, resources, tier=tier)

        if self.projector.is_graph_uri(normalized):
            namespace_allowed = True
            if normalized.startswith("mem://personal/"):
                parts = normalized[len("mem://personal/") :].split("/")
                if len(parts) < 2 or parts[0] != ctx.user_id:
                    namespace_allowed = False
            elif normalized.startswith("mem://private/"):
                parts = normalized[len("mem://private/") :].split("/")
                if len(parts) < 2 or parts[0] != ctx.user_id:
                    namespace_allowed = False
            elif normalized.startswith("mem://agent/"):
                parts = normalized[len("mem://agent/") :].split("/")
                if len(parts) < 2 or parts[0] != ctx.agent_id:
                    namespace_allowed = False

            if namespace_allowed:
                graph, node_entity_ids = await self._query_graph_with_entity_map(
                    ctx, space_id, hops=2, as_of=normalized_as_of
                )
            else:
                graph = GraphQueryResponse(space_id=space_id, hops=2)
                node_entity_ids = {}

            if tier == UriTier.L0:
                return (
                    f"# Light Graph ({space_id})\n"
                    f"entities={len(graph.entities)}, "
                    f"links={len(graph.links)}, "
                    f"nodes={len(graph.nodes)}"
                )
            mermaid = self.projector.render_graph_mermaid(
                graph, node_entity_ids=node_entity_ids
            )
            return f"# Light Graph ({space_id})\n\n```mermaid\n{mermaid.rstrip()}\n```\n"

        if self.projector.is_profile_uri(normalized):
            target_subject = self._resolve_profile_target(space_id, normalized, ctx) or ctx.user_id
            profile = await self._get_cached_profile(ctx, space_id, target_subject)
            return self.projector.render_uri_view(normalized, [], tier, profile=profile)

        effective_tier = tier
        query_prefix = normalized
        if normalized == "mem://.abstract.md" or normalized.endswith("/.abstract.md"):
            effective_tier = UriTier.L0
            query_prefix = (
                "mem://"
                if normalized == "mem://.abstract.md"
                else normalized[: -len(".abstract.md")]
            )
        elif normalized == "mem://.overview.md" or normalized.endswith("/.overview.md"):
            effective_tier = UriTier.L1
            query_prefix = (
                "mem://"
                if normalized == "mem://.overview.md"
                else normalized[: -len(".overview.md")]
            )

        items = await self.repo.list_by_uri(
            ctx, space_id, query_prefix, as_of=normalized_as_of
        )
        scoped_items = self.projector.filter_items_for_uri(query_prefix, items)
        all_slots = await self.repo.list_slots(ctx, space_id, as_of=normalized_as_of)
        scoped_slots = self.projector.filter_slots_for_uri(query_prefix, all_slots)
        raw_resources, _ = await self.repo.list_resources(
            ctx, space_id, uri_prefix=query_prefix, as_of=normalized_as_of, limit=500
        )
        scoped_resources = self.projector.filter_resources_for_uri(query_prefix, raw_resources)
        raw_attachments, _ = await self.repo.list_attachments(ctx, space_id, limit=500)
        if normalized_as_of is not None:
            raw_attachments = [
                a for a in raw_attachments if _normalize_utc(a.created_at) <= normalized_as_of
            ]
        scoped_attachments = self.projector.filter_attachments_for_uri(
            query_prefix, raw_attachments
        )
        provenance_map: dict[str, list[MemorySource]] | None = None
        if effective_tier == UriTier.L2 and scoped_items:
            provenance_map = {}
            for item in scoped_items:
                provenance_map[item.id] = await self.get_provenance(ctx, item.id)

        return self.projector.render_uri_view(
            normalized,
            scoped_items,
            effective_tier,
            provenance_map=provenance_map,
            slots=scoped_slots,
            resources=scoped_resources,
            attachments=scoped_attachments,
        )

    async def _collect_personal_ref_pairs(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> list[tuple[MemoryItem, MemorySource]]:
        ref_items = await self.repo.list_by_uri(
            ctx, space_id, f"mem://personal/{subject_id}/refs/"
        )
        pairs: list[tuple[MemoryItem, MemorySource]] = []
        for item in ref_items:
            if not bool(item.attrs.get("offloaded")):
                continue
            prov_sources = await self.get_provenance(ctx, item.id)
            target_sid = item.attrs.get("offload_source_id")
            matched_src = next(
                (s for s in prov_sources if s.id == target_sid),
                prov_sources[0] if prov_sources else None,
            )
            if matched_src is not None:
                pairs.append((item, matched_src))
        return pairs

    async def _sync_space_workspace_unlocked(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> None:
        active_items = await self.repo.list_active_memories_for_subject(
            ctx, space_id, subject_id, limit=500
        )
        current_profile = await self.repo.get_profile(ctx, space_id, subject_id)
        active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject_id)
        ref_pairs = await self._collect_personal_ref_pairs(ctx, space_id, subject_id)
        self.projector.sync_personal_workspace(
            current_profile,
            active_items,
            subject_id,
            space_id,
            slots=active_slots,
            ref_pairs=ref_pairs,
        )

    async def _resync_personal_projection_if_exists(self, ctx: RequestContext) -> None:
        if self.cfg.mode != "personal" or not self.projector.enable_local_md:
            return
        try:
            personal_dir = self.projector._safe_personal_dir(ctx.user_id)
        except InvalidInputError:
            return
        primary_space_id = f"personal:{ctx.user_id}"
        fallback_to_legacy = False
        async with self.worker.subject_sync_guard(ctx.tenant_id, primary_space_id, ctx.user_id):
            if not personal_dir.exists():
                return
            primary_sp = await self.repo.get_space(ctx, primary_space_id)
            legacy_sp = (
                await self.repo.get_space(ctx, "personal")
                if primary_sp is None
                else None
            )
            if (
                primary_sp is None
                and legacy_sp is not None
                and legacy_sp.kind == SpaceKind.PERSONAL
                and legacy_sp.owner_id == ctx.user_id
            ):
                fallback_to_legacy = True
            else:
                await self._sync_space_workspace_unlocked(ctx, primary_space_id, ctx.user_id)
        if fallback_to_legacy:
            async with self.worker.subject_sync_guard(ctx.tenant_id, "personal", ctx.user_id):
                if not personal_dir.exists():
                    return
                await self._sync_space_workspace_unlocked(ctx, "personal", ctx.user_id)

    async def invalidate(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        ok = await self.repo.invalidate_memory(ctx, memory_id, valid_to, reason)
        if ok:
            await self._resync_personal_projection_if_exists(ctx)
        return ok

    async def sync_from_personal_md(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> MdSyncResponse:
        """Validate Personal persona.md edits, guard bullets, persist L0+profile, and re-sync."""
        if self.cfg.mode != "personal" or not self.projector.enable_local_md:
            raise PermissionError("Local Markdown sync is disabled in team mode")
        self.projector._safe_personal_dir(subject_id)
        if ctx.user_id != subject_id or not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(
                f"Write access denied for personal Markdown sync on space {space_id!r}"
            )

        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, subject_id):
            existing_space = await self.repo.get_space(ctx, space_id)
            inferred_kind, default_vis = _infer_space_defaults(space_id)
            effective_kind = existing_space.kind if existing_space is not None else inferred_kind
            if effective_kind != SpaceKind.PERSONAL or not _is_canonical_personal_space(
                space_id, subject_id
            ):
                raise InvalidInputError(
                    "Personal Markdown sync only supports canonical personal spaces"
                )

            fm, raw_static, raw_dynamic = self.projector.parse_personal_profile_md(subject_id)
            if fm.get("subject_id") != subject_id or fm.get("space_id") != space_id:
                raise InvalidInputError(
                    "Frontmatter subject_id or space_id does not match request target"
                )

            sanitized_static, static_redacted, static_rules = self._guard_bullets_with_audit(
                raw_static
            )
            sanitized_dynamic, dynamic_redacted, dynamic_rules = self._guard_bullets_with_audit(
                raw_dynamic
            )
            any_redacted = static_redacted or dynamic_redacted
            matched_rules = list(dict.fromkeys([*static_rules, *dynamic_rules]))

            await self.repo.ensure_space(
                ctx,
                SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=inferred_kind,
                    owner_id=ctx.user_id,
                    default_visibility=default_vis,
                ),
            )
            now = utc_now()
            profile = UserProfile(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject_id,
                static_facts=sanitized_static,
                dynamic_context=sanitized_dynamic,
                updated_at=now,
            )
            canonical_md = self.projector.render_profile_md(profile)
            profile.rendered_md = canonical_md

            source = MemorySource(
                id=f"src_{uuid.uuid4().hex[:12]}",
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject_id,
                agent_id=ctx.agent_id,
                kind="manual_md",
                content=canonical_md,
                content_hash=hashlib.md5(canonical_md.encode("utf-8")).hexdigest(),
                pii_redacted=any_redacted,
                matched_guard_rules=matched_rules,
                trust_level="normal",
                visibility=Visibility.PRIVATE,
                occurred_at=now,
                operation_id=f"op_{uuid.uuid4().hex[:12]}",
                extract_status=ExtractStatus.DONE,
                metadata={
                    "actor_user_id": ctx.user_id,
                    "actor_roles": list(ctx.roles),
                    "source": "persona_md",
                },
            )
            saved_src, _ = await self.repo.save_source(ctx, source)
            saved_profile = await self.repo.save_profile(ctx, profile)
            await self.cache.invalidate_subject(ctx.tenant_id, space_id, subject_id)
            active_items = await self.repo.list_active_memories_for_subject(
                ctx, space_id, subject_id, limit=500
            )
            active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject_id)
            ref_pairs = await self._collect_personal_ref_pairs(ctx, space_id, subject_id)
            synced_paths = self.projector.sync_personal_workspace(
                saved_profile,
                active_items,
                subject_id,
                space_id,
                slots=active_slots,
                ref_pairs=ref_pairs,
            )
            return MdSyncResponse(
                profile=saved_profile,
                source_id=saved_src.id,
                pii_redacted=any_redacted,
                matched_rules=matched_rules,
                synced_files=[str(p) for p in synced_paths],
            )

    def _should_erase_personal_md(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> bool:
        effective_space = space_id if (space_id is not None and space_id != "") else None
        return (
            ctx.user_id == subject_id
            and self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and (
                effective_space is None
                or _is_canonical_personal_space(effective_space, subject_id)
            )
        )

    def _count_personal_md_files(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> int:
        """Read-only count of existing Personal .md projection files without creating dirs."""
        if not self._should_erase_personal_md(ctx, space_id, subject_id):
            return 0
        personal_dir = self.projector._safe_personal_dir(subject_id)
        if not personal_dir.exists():
            return 0
        if personal_dir.is_file():
            return 1
        return sum(1 for p in personal_dir.rglob("*") if p.is_file())

    async def _has_personal_md_in_tenant(
        self,
        ctx: RequestContext,
        space_id: str | None,
        subject_id: str,
        *,
        db_counts: dict[str, int] | None = None,
    ) -> bool:
        candidates = (
            (space_id,) if space_id is not None else (f"personal:{subject_id}", "personal")
        )
        for sp_id in candidates:
            sp = await self.repo.get_space(ctx, sp_id)
            if sp is not None:
                if sp.kind == SpaceKind.PERSONAL and sp.owner_id == subject_id:
                    return True
                continue
            if (
                await self.repo.get_profile(ctx, sp_id, subject_id) is not None
                or bool(await self.repo.list_by_uri(ctx, sp_id, "mem://"))
                or bool(await self.repo.list_slots(ctx, sp_id, subject_id=subject_id))
            ):
                return True
        if (
            db_counts is not None
            and space_id is not None
            and _is_canonical_personal_space(space_id, subject_id)
            and (
                db_counts.get("items", 0)
                + db_counts.get("sources", 0)
                + db_counts.get("profiles", 0)
                + db_counts.get("slots", 0)
                + db_counts.get("reviews", 0)
                + db_counts.get("entities", 0)
                + db_counts.get("memory_links", 0)
                + db_counts.get("archive_blobs", 0)
                + db_counts.get("memory_attachments", 0)
            )
            > 0
        ):
            return True
        return False

    async def _perform_erasure_unlocked(
        self,
        ctx: RequestContext,
        space_id: str | None,
        subject_id: str,
        *,
        should_erase_md: bool,
    ) -> tuple[dict[str, int], list[ColdArchiveBlob], list[AttachmentRecord], bool]:
        has_personal_in_tenant = (
            await self._has_personal_md_in_tenant(ctx, space_id, subject_id)
            if should_erase_md
            else False
        )
        blobs_to_delete = await self.repo.list_subject_archive_blobs(
            ctx, space_id, subject_id
        )
        attachments_to_delete = await self.repo.list_subject_attachments_for_erasure(
            ctx, space_id, subject_id
        )
        unique_blob_keys = list(
            dict.fromkeys(b.object_key for b in blobs_to_delete if b.object_key)
        )
        if unique_blob_keys and not self.archive.enabled:
            raise ConfigurationError(
                "Cannot erase subject with existing cold-archived blobs while "
                "MEMOHUB_ENABLE_ARCHIVE=false; enable cold archive backend to purge "
                "S3 objects safely."
            )
        unique_att_uris = list(
            dict.fromkeys(a.blob_uri for a in attachments_to_delete if a.blob_uri)
        )
        att_store: AttachmentBlobStore | None = (
            self._get_attachment_store() if unique_att_uris else None
        )
        # Purge physical S3 & attachment blobs BEFORE mutating DB so transient I/O errors
        # leave DB metadata intact for lossless idempotent retries.
        deleted_s3 = (
            await self.archive.delete_objects(unique_blob_keys)
            if unique_blob_keys
            else 0
        )
        deleted_att_blobs = 0
        if att_store is not None:
            for att_uri in unique_att_uris:
                if await att_store.delete_blob(ctx, blob_uri=att_uri):
                    deleted_att_blobs += 1
        counts = await self.repo.cascade_erase_subject(ctx, space_id, subject_id)
        await self.cache.invalidate_subject(ctx.tenant_id, space_id, subject_id)
        await self.cache.invalidate_session_seen(ctx.tenant_id, space_id)
        await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
        if (
            should_erase_md
            and not has_personal_in_tenant
            and space_id is not None
            and _is_canonical_personal_space(space_id, subject_id)
            and (
                counts["items"]
                + counts["sources"]
                + counts["profiles"]
                + counts.get("slots", 0)
                + counts.get("reviews", 0)
                + counts.get("entities", 0)
                + counts.get("memory_links", 0)
                + counts.get("archive_blobs", 0)
                + counts.get("memory_attachments", 0)
            )
            > 0
        ):
            has_personal_in_tenant = True

        counts["md_files"] = (
            self.projector.erase_personal_projection(subject_id)
            if (should_erase_md and has_personal_in_tenant)
            else 0
        )
        counts["archived_objects_deleted"] = deleted_s3
        counts["attachment_blobs_deleted"] = deleted_att_blobs
        return counts, blobs_to_delete, attachments_to_delete, has_personal_in_tenant

    async def preview_erasure(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> ErasureImpactPreview:
        """Read-only zero-side-effect preview of records/objects affected by subject erasure."""
        validated_subject = _validate_subject_id(subject_id)
        target_space_id = space_id if (space_id is not None and space_id != "") else None
        db_counts = await self.repo.preview_subject_erasure(
            ctx, target_space_id, validated_subject
        )
        normalized_db_counts = {str(k): int(v) for k, v in db_counts.items()}

        should_erase_md = self._should_erase_personal_md(
            ctx, target_space_id, validated_subject
        )
        if should_erase_md:
            self.projector._safe_personal_dir(validated_subject)
            has_personal = await self._has_personal_md_in_tenant(
                ctx, target_space_id, validated_subject, db_counts=normalized_db_counts
            )
            md_files = (
                self._count_personal_md_files(ctx, target_space_id, validated_subject)
                if has_personal
                else 0
            )
        else:
            md_files = 0

        redis_keys = await self.cache.count_subject_keys(
            ctx.tenant_id, target_space_id, validated_subject
        )
        s3_archive_objects = int(normalized_db_counts.get("archive_blobs", 0))
        active_subject_keys = int(normalized_db_counts.get("active_keys", 0))
        db_unique_rows = sum(
            v
            for k, v in normalized_db_counts.items()
            if k not in {"items", "derived_observations"}
        ) + max(
            normalized_db_counts.get("items", 0),
            normalized_db_counts.get("derived_observations", 0),
        )
        total_affected = db_unique_rows + redis_keys + md_files

        audit_space_id = redact_erasure_audit_space_id(
            ctx.tenant_id, target_space_id, subject_id=validated_subject
        )
        return ErasureImpactPreview(
            space_id=audit_space_id,
            subject_id_hash=compute_subject_key_hash(ctx.tenant_id, validated_subject),
            db_counts=normalized_db_counts,
            redis_cache_keys=redis_keys,
            s3_archive_objects=s3_archive_objects,
            active_subject_keys=active_subject_keys,
            md_files=md_files,
            total_affected=total_affected,
        )

    async def execute_erasure(
        self,
        ctx: RequestContext,
        subject_id: str,
        req: ErasureExecuteRequest,
    ) -> ErasureExecuteResponse:
        """Preview (dry_run=True) or execute full RTBF erasure with post-scan & HMAC cert."""
        validated_subject = _validate_subject_id(subject_id)
        target_space_id = (
            req.space_id if (req.space_id is not None and req.space_id != "") else None
        )
        if ctx.scoped_space_id is not None and target_space_id != ctx.scoped_space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        space_rec = (
            await self.repo.get_space(ctx, target_space_id)
            if target_space_id is not None
            else None
        )
        space_row = (
            {"kind": space_rec.kind.value, "owner_id": space_rec.owner_id}
            if space_rec is not None
            else None
        )
        if not eval_subject_erase_access(ctx, target_space_id, validated_subject, space_row):
            raise PermissionError(
                "Only the subject owner or an authorized tenant admin "
                "may execute subject erasure"
            )

        audit_space_id = redact_erasure_audit_space_id(
            ctx.tenant_id, target_space_id, subject_id=validated_subject
        )
        if req.dry_run:
            preview = await self.preview_erasure(ctx, target_space_id, validated_subject)
            return ErasureExecuteResponse(
                dry_run=True,
                subject_id_hash=preview.subject_id_hash,
                space_id=audit_space_id,
                preview=preview,
            )

        # Pre-flight signing key gate BEFORE ANY DB/S3/Redis/MD/DEK mutation (Team -> 503)
        resolve_erasure_signing_key(self.cfg)

        should_erase_md = self._should_erase_personal_md(
            ctx, target_space_id, validated_subject
        )
        if should_erase_md:
            self.projector._safe_personal_dir(validated_subject)

        async def _execute_all() -> ErasureExecuteResponse:
            async with self.lock.acquire(f"subject:{ctx.tenant_id}:{validated_subject}"):
                pre_active_key_ids = await self.repo.list_active_subject_key_ids(
                    ctx, validated_subject
                )
                counts, pre_blobs, pre_attachments, has_personal_in_tenant = (
                    await self._perform_erasure_unlocked(
                        ctx,
                        target_space_id,
                        validated_subject,
                        should_erase_md=should_erase_md,
                    )
                )
                post_active_key_ids = set(
                    await self.repo.list_active_subject_key_ids(ctx, validated_subject)
                )
                destroyed_key_ids = sorted(
                    kid for kid in pre_active_key_ids if kid not in post_active_key_ids
                )

                # Independent Post-Scan Zero-Residue Verifier (fresh read-only tx + stores)
                raw_db_residue = await self.repo.verify_subject_erasure_residue(
                    ctx, target_space_id, validated_subject
                )
                db_residue = {str(k): int(v) for k, v in raw_db_residue.items()}
                active_keys_residue = int(db_residue.get("active_subject_keys", 0))
                redis_residue = await self.cache.count_subject_keys(
                    ctx.tenant_id, target_space_id, validated_subject
                )
                unique_blob_keys = list(
                    dict.fromkeys(b.object_key for b in pre_blobs if b.object_key)
                )
                s3_residue = 0
                if unique_blob_keys:
                    if not self.archive.enabled:
                        s3_residue += len(unique_blob_keys)
                    else:
                        for object_key in unique_blob_keys:
                            if await self.archive.head_object(object_key):
                                s3_residue += 1
                att_blob_residue = 0
                if pre_attachments:
                    att_store = self._get_attachment_store()
                    seen_att_uris: set[str] = set()
                    for att in pre_attachments:
                        if not att.blob_uri or att.blob_uri in seen_att_uris:
                            continue
                        seen_att_uris.add(att.blob_uri)
                        if await att_store.blob_exists(ctx, blob_uri=att.blob_uri):
                            if att.storage_backend == "s3":
                                s3_residue += 1
                            else:
                                att_blob_residue += 1
                    if att_blob_residue > 0:
                        db_residue["attachment_blobs"] = att_blob_residue
                md_residue = (
                    self._count_personal_md_files(ctx, target_space_id, validated_subject)
                    if (should_erase_md and has_personal_in_tenant)
                    else 0
                )
                db_non_key_residue = sum(
                    v
                    for k, v in db_residue.items()
                    if k not in {"active_subject_keys", "items", "derived_observations"}
                ) + max(
                    db_residue.get("items", 0),
                    db_residue.get("derived_observations", 0),
                )
                total_residue = (
                    db_non_key_residue
                    + active_keys_residue
                    + redis_residue
                    + s3_residue
                    + md_residue
                )
                post_scan = PostScanVerificationResult(
                    db_residue=db_residue,
                    active_subject_keys_residue=active_keys_residue,
                    redis_cache_keys_residue=redis_residue,
                    s3_archive_objects_residue=s3_residue,
                    md_files_residue=md_residue,
                    total_residue=total_residue,
                    verified_zero=(total_residue == 0),
                    scanned_at=utc_now(),
                )

                request_id = f"erase_{uuid.uuid4().hex[:16]}"
                subject_id_hash = compute_subject_key_hash(ctx.tenant_id, validated_subject)
                audit_requested_by = (
                    f"self:{subject_id_hash}"
                    if ctx.user_id == validated_subject
                    else ctx.user_id
                )
                sanitized_reason = sanitize_erasure_reason(
                    req.reason, subject_id=validated_subject
                )
                issued_at = utc_now()
                cert_key: str | None = None
                cert_archive_uri: str | None = None
                if self.archive.enabled:
                    cert_key = self.archive.build_certificate_object_key(
                        tenant_id=ctx.tenant_id,
                        request_id=request_id,
                    )
                    cert_archive_uri = self.archive.build_archive_uri(cert_key)
                cert, canonical_payload = build_and_sign_deletion_certificate(
                    request_id=request_id,
                    tenant_id=ctx.tenant_id,
                    space_id=audit_space_id,
                    subject_id_hash=subject_id_hash,
                    requested_by=audit_requested_by,
                    reason=sanitized_reason,
                    erased_counts=counts,
                    destroyed_key_ids=destroyed_key_ids,
                    post_scan=post_scan,
                    cfg=self.cfg,
                    issued_at=issued_at,
                    certificate_archive_uri=cert_archive_uri,
                )
                if self.archive.enabled and cert_key is not None:
                    cert_envelope = {
                        "certificate": canonical_payload,
                        "certificate_sha256": cert.certificate_sha256,
                        "signature_algorithm": cert.signature_algorithm,
                        "signing_key_id": cert.signing_key_id,
                        "signature": cert.signature,
                    }
                    await self.archive.put_bytes(
                        cert_key,
                        canonical_certificate_bytes(cert_envelope),
                        content_type="application/json",
                    )
                record = ErasureRequestRecord(
                    id=cert.request_id,
                    tenant_id=cert.tenant_id,
                    space_id=cert.space_id or "",
                    subject_id_hash=cert.subject_id_hash,
                    requested_by=cert.requested_by,
                    reason=cert.reason,
                    status=cert.status,
                    erased_counts=dict(cert.erased_counts),
                    post_scan=cert.post_scan,
                    destroyed_key_ids=list(cert.destroyed_key_ids),
                    certificate=canonical_payload,
                    certificate_sha256=cert.certificate_sha256,
                    signature_algorithm=cert.signature_algorithm,
                    signing_key_id=cert.signing_key_id,
                    signature=cert.signature,
                    created_at=issued_at,
                    completed_at=issued_at,
                )
                saved_record = await self.repo.save_erasure_request(ctx, record)
                self.metrics.inc_erasure("completed" if post_scan.verified_zero else "failed")
                return ErasureExecuteResponse(
                    dry_run=False,
                    subject_id_hash=subject_id_hash,
                    space_id=audit_space_id,
                    request_id=saved_record.id,
                    erased=dict(cert.erased_counts),
                    post_scan=post_scan,
                    certificate=cert,
                )

        try:
            return await self.worker.erase_subject_guarded(
                ctx.tenant_id,
                target_space_id,
                validated_subject,
                _execute_all,
            )
        except Exception:
            self.metrics.inc_erasure("failed")
            raise

    async def get_erasure_request(
        self, ctx: RequestContext, request_id: str
    ) -> ErasureRequestRecord | None:
        """Fetch a single erasure request record if visible to caller."""
        return await self.repo.get_erasure_request(ctx, request_id)

    async def list_erasure_requests(
        self,
        ctx: RequestContext,
        *,
        space_id: str | None = None,
        limit: int = 50,
    ) -> list[ErasureRequestRecord]:
        """List caller-visible erasure request audit records."""
        effective_space_id = (
            redact_erasure_audit_space_id(ctx.tenant_id, space_id)
            if space_id is not None and space_id != ""
            else space_id
        )
        return await self.repo.list_erasure_requests(
            ctx, space_id=effective_space_id, limit=limit
        )

    async def verify_erasure_certificate(
        self, ctx: RequestContext, request_id: str
    ) -> CertificateVerifyResponse | None:
        """Fetch and verify HMAC-SHA256 integrity of a persisted (and archived) deletion cert."""
        record = await self.repo.get_erasure_request(ctx, request_id)
        if record is None:
            return None
        result = verify_deletion_certificate(record, self.cfg)
        archived_uri = (
            record.certificate.get("certificate_archive_uri")
            if isinstance(record.certificate, dict)
            else None
        )
        if not result.valid or not isinstance(archived_uri, str) or not archived_uri.strip():
            return result
        if not self.archive.enabled:
            return result

        cert_key = self.archive.build_certificate_object_key(
            tenant_id=record.tenant_id,
            request_id=record.id,
        )
        try:
            raw_bytes = await self.archive.get_bytes(cert_key)
            archived_env = json.loads(raw_bytes.decode("utf-8"))
        except (ArchiveIntegrityError, ValueError, UnicodeDecodeError):
            return result.model_copy(
                update={
                    "valid": False,
                    "tampered": True,
                    "archive_verified": False,
                    "reason": (
                        "Archived deletion certificate is missing or unreadable in object storage."
                    ),
                }
            )
        if (
            not isinstance(archived_env, dict)
            or archived_env.get("certificate_sha256") != record.certificate_sha256
            or archived_env.get("signature") != record.signature
            or not isinstance(archived_env.get("certificate"), dict)
            or canonical_certificate_bytes(archived_env["certificate"])
            != canonical_certificate_bytes(record.certificate)
        ):
            return result.model_copy(
                update={
                    "valid": False,
                    "tampered": True,
                    "archive_verified": False,
                    "reason": (
                        "Archived deletion certificate does not match signed database record."
                    ),
                }
            )
        return result.model_copy(update={"archive_verified": True})

    async def erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        if ctx.scoped_space_id is not None and space_id != ctx.scoped_space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        space_rec = await self.repo.get_space(ctx, space_id) if space_id is not None else None
        space_row = (
            {"kind": space_rec.kind.value, "owner_id": space_rec.owner_id}
            if space_rec is not None
            else None
        )
        if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
            return await self.repo.cascade_erase_subject(ctx, space_id, subject_id)

        should_erase_md = self._should_erase_personal_md(ctx, space_id, subject_id)
        if should_erase_md:
            self.projector._safe_personal_dir(subject_id)

        async def _erase_all() -> dict[str, int]:
            async with self.lock.acquire(f"subject:{ctx.tenant_id}:{subject_id}"):
                counts, _, _, _ = await self._perform_erasure_unlocked(
                    ctx, space_id, subject_id, should_erase_md=should_erase_md
                )
                return counts

        try:
            counts = await self.worker.erase_subject_guarded(
                ctx.tenant_id,
                space_id,
                subject_id,
                _erase_all,
            )
        except Exception:
            self.metrics.inc_erasure("failed")
            raise
        self.metrics.inc_erasure("completed")
        return counts

    async def _refresh_personal_projection_if_needed(
        self, ctx: RequestContext, space_id: str, subject: str
    ) -> None:
        if not (
            self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and _is_canonical_personal_space(space_id, subject)
            and subject == ctx.user_id
        ):
            return
        space = await self.repo.get_space(ctx, space_id)
        is_personal = (
            space.kind == SpaceKind.PERSONAL
            if space is not None
            else (space_id == "personal" or space_id.startswith("personal:"))
        )
        if not is_personal:
            return
        active_items = await self.repo.list_active_memories_for_subject(
            ctx, space_id, subject, limit=500
        )
        current_profile = await self.repo.get_profile(ctx, space_id, subject)
        active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject)
        ref_pairs = await self._collect_personal_ref_pairs(ctx, space_id, subject)
        self.projector.sync_personal_workspace(
            current_profile, active_items, subject, space_id, ref_pairs=ref_pairs
        )
        self.projector.sync_personal_slots(subject, space_id, active_slots)

    async def update_space_config(
        self,
        ctx: RequestContext,
        space_id: str,
        req: SpaceConfigUpdateRequest,
    ) -> SpaceRecord:
        """Update space-level review, extraction guide, ontology & profile template config."""
        patch: dict[str, Any] = {}
        if req.review_policy is not None:
            patch["review_policy"] = req.review_policy.value
        if req.review_require_self_approval is not None:
            patch["review_require_self_approval"] = bool(req.review_require_self_approval)
        if req.extraction_guide is not None:
            patch["extraction_guide"] = req.extraction_guide.strip()
        if req.ontology is not None:
            patch["ontology"] = req.ontology.model_dump(mode="json")
        if req.profile_template is not None:
            patch["profile_template"] = req.profile_template.model_dump(mode="json")
        if req.conflict_invalidation_min_confidence is not None:
            patch["conflict_invalidation_min_confidence"] = float(
                req.conflict_invalidation_min_confidence
            )
        if not patch:
            raise InvalidInputError("At least one space config field must be provided")
        updated = await self.repo.update_space_config(ctx, space_id, patch)
        await self.cache.invalidate_space(ctx.tenant_id, space_id)
        return updated

    async def submit_review(
        self,
        ctx: RequestContext,
        space_id: str,
        req: ReviewSubmitRequest,
    ) -> ReviewItem:
        """Validate, guard, and enqueue a pending memory or slot review proposal."""
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")

        subject = self._resolve_target_subject(req.subject_id, ctx.user_id)
        existing_space = await self.repo.get_space(ctx, space_id)
        space_kind, default_vis = _infer_space_defaults(space_id)
        effective_kind = existing_space.kind if existing_space is not None else space_kind
        effective_vis = (
            req.visibility
            if req.visibility is not None
            else (
                existing_space.default_visibility
                if existing_space is not None
                else default_vis
            )
        )
        if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
            raise PermissionError("Personal space review requires subject_id == caller user_id")
        if effective_vis == Visibility.PRIVATE and subject != ctx.user_id:
            raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

        now = utc_now()
        review_id = f"revq_{uuid.uuid4().hex[:12]}"

        if req.kind == ReviewKind.MEMORY_ITEM:
            raw_text = req.payload.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise InvalidInputError("payload.text must be a non-empty string")
            guarded_text = self._guard_slot_value(raw_text.strip())
            if not isinstance(guarded_text, str) or not guarded_text.strip():
                raise InvalidInputError("payload.text must be non-empty after guard")
            raw_ft = str(req.payload.get("fact_type") or FactType.WORLD.value).strip().lower()
            try:
                fact_type = FactType(raw_ft)
            except ValueError as exc:
                raise InvalidInputError(f"Invalid fact_type: {raw_ft!r}") from exc
            uri_subpath = str(req.payload.get("uri_subpath") or "experiences").strip().strip("/")
            if not uri_subpath:
                uri_subpath = "experiences"
            if req.uri_path and req.uri_path.strip():
                uri_path = req.uri_path.strip()
                if not uri_path.startswith("mem://"):
                    uri_path = f"mem://{uri_path.lstrip('/')}"
                self.projector.validate_uri(uri_path)
            else:
                provisional_id = f"mem_{uuid.uuid4().hex[:12]}"
                if effective_kind == SpaceKind.PERSONAL:
                    uri_path = f"mem://personal/{subject}/memories/{uri_subpath}/{provisional_id}.md"
                else:
                    slug = (space_id.split(":", 1)[1] if ":" in space_id else space_id).strip("/")
                    uri_path = f"mem://team/{slug or 'default'}/{uri_subpath}/{provisional_id}.md"
            content_hash = _fact_md5(guarded_text)
            summary_l0 = str(req.payload.get("summary_l0") or "").strip() or guarded_text[:80]
            raw_conf = req.payload.get("confidence", 0.85)
            if isinstance(raw_conf, bool):
                raise InvalidInputError("payload.confidence must be a number")
            try:
                confidence = max(0.0, min(1.0, float(raw_conf)))
            except (TypeError, ValueError) as exc:
                raise InvalidInputError("payload.confidence must be a number") from exc
            source_ids = [
                str(s)
                for s in (req.payload.get("source_ids") or [])
                if isinstance(s, str) and s.strip()
            ]
            raw_entities = req.payload.get("entities")
            bounded_entity_names = (
                [name for name, _ in extract_bounded_entities(raw_entities, self.guard)]
                if isinstance(raw_entities, list)
                else []
            )
            normalized_payload: dict[str, Any] = {
                "text": guarded_text,
                "summary_l0": summary_l0,
                "fact_type": fact_type.value,
                "uri_subpath": uri_subpath,
                "uri_path": uri_path,
                "content_hash": content_hash,
                "valid_from": str(req.payload.get("valid_from") or now.isoformat()),
                "mentioned_at": str(req.payload.get("mentioned_at") or now.isoformat()),
                "confidence": confidence,
                "source_ids": source_ids,
                "reason": req.reason,
            }
            if bounded_entity_names:
                normalized_payload["entities"] = bounded_entity_names
            target_key = content_hash
            expected_version = None
        else:
            raw_key = req.target_key or str(req.payload.get("slot_key") or "")
            validated_key = validate_slot_key(raw_key)
            if "proposed_value" not in req.payload:
                raise InvalidInputError("payload.proposed_value is required for slot_update")
            raw_val = req.payload["proposed_value"]
            infer_slot_value_type(raw_val)
            guarded_val = self._guard_slot_value(raw_val)
            existing_slot = await self.repo.get_slot(ctx, space_id, subject, validated_key)
            if req.visibility is None and existing_slot is not None:
                effective_vis = existing_slot.visibility
            if effective_vis == Visibility.PRIVATE and subject != ctx.user_id:
                raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

            raw_spec = req.payload.get("schema_spec")
            req_schema = SlotSchemaSpec.model_validate(raw_spec) if raw_spec is not None else None
            effective_schema = (
                req_schema
                if req_schema is not None
                else (existing_slot.schema_spec if existing_slot is not None else None)
            )
            raw_vt = req.payload.get("value_type")
            req_vt = SlotValueType(raw_vt) if raw_vt is not None else None
            effective_type = self._resolve_slot_value_type(guarded_val, req_vt, effective_schema)
            validate_slot_value(guarded_val, effective_type, effective_schema)

            if req.uri_path and req.uri_path.strip():
                uri_path = req.uri_path.strip()
                if not uri_path.startswith("mem://"):
                    uri_path = f"mem://{uri_path.lstrip('/')}"
                self.projector.validate_uri(uri_path)
            else:
                uri_path = (
                    existing_slot.uri_path
                    if existing_slot is not None
                    else self.projector.slot_uri(space_id, subject, validated_key)
                )
            normalized_payload = {
                "slot_key": validated_key,
                "proposed_value": guarded_val,
                "value_type": effective_type.value,
                "schema_spec": (
                    effective_schema.model_dump(mode="json")
                    if effective_schema is not None
                    else None
                ),
                "source_ids": [
                    str(s)
                    for s in (req.payload.get("source_ids") or [])
                    if isinstance(s, str) and s.strip()
                ],
                "reason": req.reason,
            }
            target_key = validated_key
            expected_version = req.expected_version

        review = ReviewItem(
            id=review_id,
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=subject,
            kind=req.kind,
            status=ReviewStatus.PENDING,
            visibility=effective_vis,
            uri_path=uri_path,
            target_key=target_key,
            expected_version=expected_version,
            payload=normalized_payload,
            submitted_by=ctx.user_id,
            submitted_agent_id=ctx.agent_id,
            created_at=now,
        )
        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, subject):
            return await self.repo.create_review(ctx, review)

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
        """List caller-visible review queue items in a space."""
        validated_subject: str | None = None
        if subject_id is not None:
            validated_subject = self._resolve_target_subject(subject_id, ctx.user_id)
        return await self.repo.list_reviews(
            ctx,
            space_id,
            status=status,
            kind=kind,
            subject_id=validated_subject,
            limit=limit,
        )

    async def get_review(
        self, ctx: RequestContext, space_id: str, review_id: str
    ) -> ReviewItem | None:
        """Fetch a single review item if visible to caller."""
        return await self.repo.get_review(ctx, space_id, review_id)

    async def approve_review(
        self,
        ctx: RequestContext,
        space_id: str,
        review_id: str,
        *,
        reason: str = "",
    ) -> ReviewItem | None:
        """Guard, materialize (embedding outside tx), atomically approve, and sync Personal .md."""
        rev = await self.repo.get_review(ctx, space_id, review_id)
        if rev is None:
            return await self.repo.decide_review(
                ctx, space_id, review_id, action="approve", reason=reason
            )
        if rev.status != ReviewStatus.PENDING:
            return await self.repo.decide_review(
                ctx, space_id, review_id, action="approve", reason=reason
            )
        if rev.visibility == Visibility.PRIVATE and rev.subject_id != ctx.user_id:
            raise PermissionError("Cannot approve another user's private review item")

        now = utc_now()
        materialized_item: MemoryItem | None = None
        materialized_embedding: list[float] | None = None
        materialized_slot: MemorySlot | None = None
        schema_validator = None

        if rev.kind == ReviewKind.MEMORY_ITEM:
            raw_text = rev.payload.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise InvalidInputError("Review item payload.text is missing")
            guarded_text = self._guard_slot_value(raw_text.strip())
            if not isinstance(guarded_text, str) or not guarded_text.strip():
                raise InvalidInputError("Review item text empty after guard")
            # Compute embedding outside DB write transaction to prevent lock contention
            t_rev_emb = time.perf_counter()
            with capture_model_usage() as rev_emb_captured:
                embeddings = await self.router.embed([guarded_text])
            rev_emb_latency_ms = (time.perf_counter() - t_rev_emb) * 1000.0
            await self.record_model_usage(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                operation=UsageOperation.EMBED,
                captured=list(rev_emb_captured),
                default_model=self.cfg.embedding_model,
                fallback_prompt=guarded_text,
                latency_ms=rev_emb_latency_ms,
            )
            materialized_embedding = embeddings[0]
            raw_vf = rev.payload.get("valid_from")
            valid_from = (
                _normalize_utc(datetime.fromisoformat(raw_vf))
                if isinstance(raw_vf, str) and raw_vf.strip()
                else now
            )
            raw_ma = rev.payload.get("mentioned_at")
            mentioned_at = (
                _normalize_utc(datetime.fromisoformat(raw_ma))
                if isinstance(raw_ma, str) and raw_ma.strip()
                else valid_from
            )
            fact_type = FactType(str(rev.payload.get("fact_type") or FactType.WORLD.value))
            raw_layer = str(rev.payload.get("layer") or MemoryLayer.L1_FACT.value)
            item_layer = (
                MemoryLayer.L2_OBSERVATION
                if raw_layer == MemoryLayer.L2_OBSERVATION.value
                else MemoryLayer.L1_FACT
            )
            raw_attrs = rev.payload.get("attrs")
            item_attrs = dict(raw_attrs) if isinstance(raw_attrs, dict) else {}
            uri_path = str(rev.payload.get("uri_path") or rev.uri_path or "")
            if item_layer == MemoryLayer.L2_OBSERVATION:
                raw_mid = rev.payload.get("memory_id")
                if (
                    isinstance(raw_mid, str)
                    and _OBS_ID_RE.fullmatch(raw_mid) is not None
                    and await self.repo.get_memory(ctx, raw_mid) is None
                ):
                    memory_id = raw_mid
                else:
                    memory_id = f"obs_{uuid.uuid4().hex[:12]}"
                if not uri_path or not uri_path.endswith(f"/{memory_id}.md"):
                    bucket_hint = "mem://"
                    if rev.visibility == Visibility.RESTRICTED and uri_path:
                        bucket_hint = normalize_restricted_uri_bucket(uri_path)
                        if bucket_hint == "mem://observations":
                            bucket_hint = "mem://"
                        elif bucket_hint.endswith("/observations"):
                            bucket_hint = bucket_hint[: -len("/observations")] or "mem://"
                    uri_path = build_observation_uri(
                        space_id,
                        rev.visibility,
                        user_id=rev.subject_id,
                        agent_id=rev.submitted_agent_id or ctx.agent_id,
                        uri_path=bucket_hint,
                        obs_id=memory_id,
                    )
            else:
                memory_id = f"mem_{uuid.uuid4().hex[:12]}"
                if not uri_path:
                    uri_path = f"mem://team/{space_id}/experiences/{memory_id}.md"
            materialized_item = MemoryItem(
                id=memory_id,
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                user_id=rev.subject_id,
                agent_id=rev.submitted_agent_id or ctx.agent_id,
                visibility=rev.visibility,
                uri_path=uri_path,
                layer=item_layer,
                fact_type=fact_type,
                text=guarded_text,
                summary_l0=str(rev.payload.get("summary_l0") or guarded_text[:80]),
                content_hash=str(rev.payload.get("content_hash") or _fact_md5(guarded_text)),
                attrs=item_attrs,
                valid_from=valid_from,
                recorded_at=now,
                mentioned_at=mentioned_at,
                confidence=float(rev.payload.get("confidence", 0.85)),
                proof_count=1,
                status=MemoryStatus.ACTIVE,
                source_ids=[
                    str(s) for s in (rev.payload.get("source_ids") or []) if isinstance(s, str)
                ],
                extractor_model=str(
                    rev.payload.get("extractor_model")
                    or getattr(self.router, "model_name", self.cfg.llm_model)
                ),
                prompt_version=str(rev.payload.get("prompt_version") or self.cfg.prompt_version),
                version=1,
            )
        else:
            slot_key = validate_slot_key(rev.target_key or str(rev.payload.get("slot_key") or ""))
            if "proposed_value" not in rev.payload:
                raise InvalidInputError("Review slot payload.proposed_value is missing")
            guarded_val = self._guard_slot_value(rev.payload["proposed_value"])
            raw_spec = rev.payload.get("schema_spec")
            slot_schema = SlotSchemaSpec.model_validate(raw_spec) if raw_spec is not None else None
            raw_vt = rev.payload.get("value_type")
            req_vt = SlotValueType(raw_vt) if raw_vt is not None else None
            effective_type = self._resolve_slot_value_type(guarded_val, req_vt, slot_schema)
            validate_slot_value(guarded_val, effective_type, slot_schema)

            def _validate_approved_slot(
                candidate: MemorySlot, effective_schema: SlotSchemaSpec | None
            ) -> None:
                eff_t = self._resolve_slot_value_type(candidate.value, req_vt, effective_schema)
                validate_slot_value(candidate.value, eff_t, effective_schema)

            schema_validator = _validate_approved_slot
            uri_path = rev.uri_path or self.projector.slot_uri(space_id, rev.subject_id, slot_key)
            source_ids = [
                str(s) for s in (rev.payload.get("source_ids") or []) if isinstance(s, str)
            ]
            materialized_slot = MemorySlot(
                id=f"slot_{uuid.uuid4().hex[:12]}",
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=rev.subject_id,
                agent_id=rev.submitted_agent_id or ctx.agent_id,
                slot_key=slot_key,
                value=guarded_val,
                value_type=effective_type,
                schema_spec=slot_schema,
                visibility=rev.visibility,
                uri_path=uri_path,
                source_id=source_ids[0] if source_ids else None,
                valid_from=now,
                recorded_at=now,
                updated_by=ctx.user_id,
            )

        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, rev.subject_id):
            decided = await self.repo.decide_review(
                ctx,
                space_id,
                review_id,
                action="approve",
                reason=reason,
                materialized_item=materialized_item,
                materialized_embedding=materialized_embedding,
                materialized_slot=materialized_slot,
                schema_validator=schema_validator,
            )
            if (
                decided is not None
                and decided.status == ReviewStatus.APPROVED
                and rev.kind == ReviewKind.MEMORY_ITEM
                and materialized_item is not None
            ):
                raw_entities = rev.payload.get("entities")
                if isinstance(raw_entities, list) and raw_entities:
                    bounded_entities = extract_bounded_entities(raw_entities, self.guard)
                    if bounded_entities:
                        entity_ctx = (
                            ctx.model_copy(update={"agent_id": materialized_item.agent_id})
                            if materialized_item.visibility == Visibility.AGENT
                            else ctx
                        )
                        entity_uri = (
                            normalize_restricted_uri_bucket(materialized_item.uri_path)
                            if materialized_item.visibility == Visibility.RESTRICTED
                            else materialized_item.uri_path
                        )
                        owner_scope = compute_entity_owner_scope(
                            materialized_item.visibility,
                            user_id=materialized_item.user_id,
                            agent_id=materialized_item.agent_id,
                            uri_path=entity_uri,
                        )
                        persisted_entities: list[EntityRecord] = []
                        for display_name, canonical_name in bounded_entities:
                            ent_rec = EntityRecord(
                                tenant_id=ctx.tenant_id,
                                space_id=space_id,
                                visibility=materialized_item.visibility,
                                owner_scope=owner_scope,
                                user_id=materialized_item.user_id,
                                agent_id=materialized_item.agent_id,
                                uri_path=entity_uri,
                                name=display_name,
                                canonical_name=canonical_name,
                                created_at=now,
                                updated_at=now,
                            )
                            try:
                                persisted = await self.repo.upsert_entity(entity_ctx, ent_rec)
                            except PermissionError:
                                logger.warning(
                                    "Failed to materialize approved entity=%r for review=%s",
                                    canonical_name,
                                    review_id,
                                )
                                continue
                            persisted_entities.append(persisted)

                        if persisted_entities and materialized_embedding is not None:
                            updated_item = materialized_item.model_copy(
                                update={
                                    "attrs": {
                                        **materialized_item.attrs,
                                        "entity_ids": [e.id for e in persisted_entities],
                                        "entities": [
                                            e.canonical_name for e in persisted_entities
                                        ],
                                    }
                                }
                            )
                            try:
                                await self.repo.upsert_memory(
                                    entity_ctx, updated_item, materialized_embedding
                                )
                            except PermissionError:
                                logger.warning(
                                    "Could not attach entity_ids attrs to approved memory=%s",
                                    materialized_item.id,
                                )

                        for ent in persisted_entities:
                            peer_ids = await self.repo.find_recent_memories_for_entity(
                                entity_ctx,
                                space_id,
                                ent.id,
                                exclude_memory_id=materialized_item.id,
                                limit=5,
                            )
                            for peer_id in peer_ids:
                                if peer_id == materialized_item.id:
                                    continue
                                await self.repo.upsert_memory_link(
                                    entity_ctx,
                                    MemoryLink(
                                        tenant_id=ctx.tenant_id,
                                        space_id=space_id,
                                        from_memory_id=materialized_item.id,
                                        to_memory_id=peer_id,
                                        link_type=LinkType.ENTITY_COOCCURRENCE,
                                        entity_id=ent.id,
                                        weight=1.0,
                                        created_at=now,
                                    ),
                                )
            if decided is not None:
                await self.cache.invalidate_space(ctx.tenant_id, space_id)
                await self._refresh_personal_projection_if_needed(ctx, space_id, rev.subject_id)
            return decided

    async def reject_review(
        self, ctx: RequestContext, space_id: str, review_id: str, *, reason: str = ""
    ) -> ReviewItem | None:
        return await self.repo.decide_review(
            ctx, space_id, review_id, action="reject", reason=reason
        )

    async def cancel_review(
        self, ctx: RequestContext, space_id: str, review_id: str, *, reason: str = ""
    ) -> ReviewItem | None:
        return await self.repo.decide_review(
            ctx, space_id, review_id, action="cancel", reason=reason
        )

    async def retract_review(
        self, ctx: RequestContext, space_id: str, review_id: str, *, reason: str = ""
    ) -> ReviewItem | None:
        rev = await self.repo.get_review(ctx, space_id, review_id)
        if rev is None:
            return await self.repo.decide_review(
                ctx, space_id, review_id, action="retract", reason=reason
            )
        async with self.worker.subject_sync_guard(ctx.tenant_id, space_id, rev.subject_id):
            decided = await self.repo.decide_review(
                ctx, space_id, review_id, action="retract", reason=reason
            )
            if decided is not None:
                await self.cache.invalidate_space(ctx.tenant_id, space_id)
                await self._refresh_personal_projection_if_needed(ctx, space_id, rev.subject_id)
            return decided

    async def invalidate_memory(
        self,
        ctx: RequestContext,
        space_id: str,
        memory_id: str,
        req: MemoryInvalidateRequest | None = None,
    ) -> MemoryInvalidateResponse:
        """Invalidate a single active memory and cascade retraction into L2_observations."""
        effective = req or MemoryInvalidateRequest()
        target = await self.repo.get_memory(ctx, memory_id)
        if target is None or target.space_id != space_id:
            return MemoryInvalidateResponse(memory_id=memory_id, invalidated=False)
        valid_to = _normalize_utc(effective.valid_to) if effective.valid_to else utc_now()
        did_inv = await self.repo.invalidate_memory(
            ctx, memory_id, valid_to=valid_to, reason=effective.reason or "manual_invalidate"
        )
        if not did_inv:
            return MemoryInvalidateResponse(memory_id=memory_id, invalidated=False)
        retracted_ids, recalculated_ids = await self.retractions.cascade_after_invalidation(
            ctx, space_id, memory_id
        )
        await self.cache.invalidate_space(ctx.tenant_id, space_id)
        await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
        await self._refresh_personal_projection_if_needed(ctx, space_id, target.user_id)
        return MemoryInvalidateResponse(
            memory_id=memory_id,
            invalidated=True,
            retracted_observation_ids=retracted_ids,
            recalculated_observation_ids=recalculated_ids,
        )

    async def record_memory_feedback(
        self,
        ctx: RequestContext,
        space_id: str,
        memory_id: str,
        req: MemoryFeedbackRequest,
    ) -> MemoryFeedbackResponse | None:
        """Record positive/negative feedback on a memory (especially procedure SOPs) for ranking."""
        existing = await self.repo.get_memory(ctx, memory_id)
        if existing is None or existing.space_id != space_id:
            return None
        pos = int(existing.attrs.get("feedback_positive") or 0)
        neg = int(existing.attrs.get("feedback_negative") or 0)
        if req.signal == "positive":
            pos += 1
        else:
            neg += 1
        weight = round(max(0.5, min(1.5, 1.0 + 0.1 * (pos - neg))), 4)
        updated = await self.repo.update_memory_attrs_and_text(
            ctx,
            memory_id,
            attrs_patch={
                "feedback_positive": pos,
                "feedback_negative": neg,
                "feedback_weight": weight,
            },
            reason=req.reason or f"feedback:{req.signal}",
            actor_id=ctx.user_id,
        )
        if updated is None:
            raise PermissionError(f"Write access denied for memory {memory_id!r}")
        return MemoryFeedbackResponse(
            memory_id=memory_id,
            signal=req.signal,
            feedback_positive=pos,
            feedback_negative=neg,
            feedback_weight=weight,
        )

    async def semantic_forget(
        self,
        ctx: RequestContext,
        space_id: str,
        req: SemanticForgetRequest,
    ) -> SemanticForgetResponse:
        """ACL-enforced semantic forget with mandatory dry_run=True default preview."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        q_vec = (await self.router.embed([req.query]))[0]
        filters = RecallFilters(user_id=req.subject_id) if req.subject_id else None
        matched = await self.repo.hybrid_search(
            ctx,
            space_id,
            req.query,
            q_vec,
            top_k=req.limit,
            uri_prefix=req.uri_prefix,
            filters=filters,
        )
        # Keep only items the caller is authorized to mutate (never another user's private!)
        eligible: list[MemoryItem] = []
        for item in matched:
            if item.visibility == Visibility.PRIVATE and item.user_id != ctx.user_id:
                continue
            if item.visibility == Visibility.AGENT and item.agent_id != ctx.agent_id:
                continue
            eligible.append(item)

        candidates = [
            SemanticForgetCandidate(
                memory_id=m.id,
                uri_path=m.uri_path,
                visibility=m.visibility,
                fact_type=m.fact_type,
                summary_l0=m.summary_l0,
                text=m.text,
            )
            for m in eligible
        ]
        affected_obs = await self.retractions.find_affected_observations(
            ctx, space_id, [m.id for m in eligible]
        )
        affected_obs_ids = [o.id for o in affected_obs]

        if req.dry_run:
            return SemanticForgetResponse(
                space_id=space_id,
                dry_run=True,
                matched_count=len(candidates),
                forgotten_count=0,
                candidates=candidates,
                affected_observation_ids=affected_obs_ids,
            )

        now = utc_now()
        forgotten_count = 0
        all_retracted: list[str] = []
        all_recalculated: list[str] = []
        affected_subjects: set[str] = set()
        for item in eligible:
            did_inv = await self.repo.invalidate_memory(
                ctx,
                item.id,
                valid_to=now,
                reason=req.reason or "semantic_forget",
            )
            if not did_inv:
                continue
            forgotten_count += 1
            affected_subjects.add(item.user_id)
            ret_ids, rec_ids = await self.retractions.cascade_after_invalidation(
                ctx, space_id, item.id
            )
            all_retracted.extend(ret_ids)
            all_recalculated.extend(rec_ids)

        if forgotten_count > 0:
            await self.cache.invalidate_space(ctx.tenant_id, space_id)
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
            for subj in affected_subjects:
                await self._refresh_personal_projection_if_needed(ctx, space_id, subj)

        return SemanticForgetResponse(
            space_id=space_id,
            dry_run=False,
            matched_count=len(candidates),
            forgotten_count=forgotten_count,
            candidates=candidates,
            affected_observation_ids=affected_obs_ids,
            retracted_observation_ids=list(dict.fromkeys(all_retracted)),
            recalculated_observation_ids=list(dict.fromkeys(all_recalculated)),
        )

    async def list_insights(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        track: Literal["all", "observation", "procedure"] = "all",
        visibility: Visibility | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> InsightsListResponse:
        """Read-only same-bucket authorized listing of active L2_observation insights."""
        items = await self.repo.list_by_uri(ctx, space_id, "mem://")
        filtered: list[MemoryItem] = []
        for m in items:
            if m.layer != MemoryLayer.L2_OBSERVATION:
                continue
            if visibility is not None and m.visibility != visibility:
                continue
            item_track = m.attrs.get("track") or (
                "procedure" if m.fact_type == FactType.PROCEDURE else "observation"
            )
            if track != "all" and item_track != track:
                continue
            filtered.append(m)
        filtered.sort(key=lambda m: (_normalize_utc(m.recorded_at), m.id), reverse=True)
        total = len(filtered)
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(200, int(limit)))
        return InsightsListResponse(
            space_id=space_id,
            insights=filtered[safe_offset : safe_offset + safe_limit],
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def create_mental_model(
        self, ctx: RequestContext, space_id: str, req: MentalModelCreateRequest
    ) -> MentalModelRecord:
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        return await self.mental_models.create_or_update(ctx, space_id, req)

    async def get_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> MentalModelRecord | None:
        return await self.mental_models.get(ctx, space_id, slug, visibility=visibility)

    async def list_mental_models(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> MentalModelListResponse:
        models = await self.mental_models.list_models(
            ctx, space_id, visibility=visibility, limit=limit, offset=offset
        )
        return MentalModelListResponse(space_id=space_id, mental_models=models)

    async def refresh_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
        top_k: int = 12,
    ) -> MentalModelRecord | None:
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        return await self.mental_models.refresh(
            ctx, space_id, slug, visibility=visibility, top_k=top_k
        )

    async def delete_mental_model(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> MentalModelDeleteResponse:
        deleted = await self.mental_models.delete(ctx, space_id, slug, visibility=visibility)
        return MentalModelDeleteResponse(space_id=space_id, slug=slug, deleted=deleted)

    async def create_entity_alias(
        self, ctx: RequestContext, space_id: str, req: EntityAliasCreateRequest
    ) -> EntityAliasRecord:
        """Register an entity alias strictly inside the target entity's visibility bucket."""
        ents, _, _ = await self.repo.query_graph(ctx, space_id, hops=0, limit=500)
        target = next((e for e in ents if e.id == req.entity_id), None)
        if target is None:
            raise InvalidInputError(f"Authorized entity {req.entity_id!r} not found in space")
        return await self.repo.upsert_entity_alias(
            ctx,
            EntityAliasRecord(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                visibility=target.visibility,
                owner_scope=target.owner_scope,
                user_id=target.user_id,
                agent_id=target.agent_id,
                uri_path=target.uri_path,
                entity_id=target.id,
                alias_name=req.alias_name.strip(),
            ),
        )

    async def list_entity_aliases(
        self, ctx: RequestContext, space_id: str, *, entity_id: str | None = None
    ) -> EntityAliasListResponse:
        aliases = await self.repo.list_entity_aliases(ctx, space_id, entity_id=entity_id)
        return EntityAliasListResponse(space_id=space_id, aliases=aliases)

    # ------------------------------------------------------------------
    # v1.1-M3: Space-Scoped API Keys, Goal-Aware Compaction, Governance Ops
    # ------------------------------------------------------------------

    @staticmethod
    def _assert_scoped_space_access(
        ctx: RequestContext,
        space_id: str,
        *,
        require_permission: Literal["read", "write", "admin"] | None = None,
    ) -> None:
        if ctx.scoped_space_id is None:
            return
        if ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}, "
                f"cannot access {space_id!r}"
            )
        if require_permission is None:
            return
        perms = set(ctx.scoped_permissions)
        if "admin" in perms:
            return
        if require_permission == "read" and ("read" in perms or "write" in perms):
            return
        if require_permission == "write" and "write" in perms:
            return
        raise PermissionError(
            f"Scoped API key lacks required permission {require_permission!r} for {space_id!r}"
        )

    async def create_scoped_api_key(
        self, ctx: RequestContext, space_id: str, req: ScopedApiKeyCreateRequest
    ) -> ScopedApiKeyCreateResponse:
        """Issue a new space-scoped API key (SHA-256 hash stored; plaintext returned once)."""
        self._assert_scoped_space_access(ctx, space_id, require_permission="admin")
        cleaned_name = req.name.strip()
        if not cleaned_name:
            raise InvalidInputError("Scoped API key name must not be empty")
        perms = list(dict.fromkeys(req.permissions)) or ["read", "write"]
        raw_key = f"mh_sk_{secrets.token_urlsafe(32)}"
        key_prefix = raw_key[:14]
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        expires_at = _normalize_utc(req.expires_at) if req.expires_at is not None else None
        record = ScopedApiKeyRecord(
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            name=cleaned_name,
            key_prefix=key_prefix,
            key_hash=key_hash,
            permissions=perms,
            created_by=ctx.user_id,
            expires_at=expires_at,
        )
        saved = await self.repo.create_scoped_api_key(ctx, record)
        return ScopedApiKeyCreateResponse(
            key=ScopedApiKeySummary.from_record(saved),
            api_key=raw_key,
        )

    async def list_scoped_api_keys(
        self, ctx: RequestContext, space_id: str
    ) -> ScopedApiKeyListResponse:
        """List space-scoped API key summaries (zero plaintext or hash)."""
        self._assert_scoped_space_access(ctx, space_id, require_permission="admin")
        records = await self.repo.list_scoped_api_keys(ctx, space_id)
        return ScopedApiKeyListResponse(
            space_id=space_id,
            keys=[ScopedApiKeySummary.from_record(r) for r in records],
        )

    async def revoke_scoped_api_key(
        self, ctx: RequestContext, space_id: str, key_id: str
    ) -> ScopedApiKeyRevokeResponse:
        """Revoke a space-scoped API key."""
        self._assert_scoped_space_access(ctx, space_id, require_permission="admin")
        revoked = await self.repo.revoke_scoped_api_key(ctx, space_id, key_id)
        return ScopedApiKeyRevokeResponse(
            space_id=space_id,
            key_id=key_id,
            revoked=revoked,
        )

    async def authenticate_scoped_api_key(
        self, tenant_id: str, raw_key: str
    ) -> ScopedApiKeyRecord | None:
        """Validate a raw mh_sk_... Bearer token against hashed scoped_api_keys."""
        cleaned = raw_key.strip()
        if not cleaned.startswith("mh_sk_"):
            return None
        key_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        rec = await self.repo.get_scoped_api_key_by_hash(tenant_id, key_hash)
        if rec is None:
            return None
        if rec.revoked_at is not None:
            return None
        if rec.expires_at is not None and _normalize_utc(rec.expires_at) <= utc_now():
            return None
        return rec

    async def compact_context(
        self,
        ctx: RequestContext,
        space_id: str,
        req: CompactContextRequest,
    ) -> CompactContextResponse:
        """Goal-aware context compaction with WriteGuard offloading to mem://.../refs/*.md."""
        self._assert_scoped_space_access(ctx, space_id, require_permission="write")
        async with self.tracer.span(
            "memohub.compact_context",
            {"tenant_id": ctx.tenant_id, "space_id": space_id},
        ) as span_attrs:
            if not await self.repo.can_write_space(ctx, space_id):
                raise PermissionError(f"Write access denied for space {space_id!r}")
            subject = _validate_subject_id(req.subject_id) if req.subject_id else ctx.user_id
            existing_space = await self.repo.get_space(ctx, space_id)
            space_kind, default_vis = _infer_space_defaults(space_id)
            effective_kind = existing_space.kind if existing_space is not None else space_kind
            effective_vis = (
                req.visibility
                if req.visibility is not None
                else (
                    existing_space.default_visibility
                    if existing_space is not None
                    else default_vis
                )
            )
            if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
                raise PermissionError(
                    "Personal space compaction requires subject_id == caller user_id"
                )
            if effective_vis == Visibility.PRIVATE and subject != ctx.user_id:
                raise PermissionError("PRIVATE visibility requires subject_id == caller user_id")

            await self.enforce_quota(
                ctx.tenant_id,
                check_qps=True,
                check_monthly_tokens=True,
            )
            await self.repo.ensure_space(
                ctx,
                SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=space_kind,
                    owner_id=ctx.user_id,
                    default_visibility=default_vis,
                ),
            )
            res = await self.compactor.compact(
                ctx,
                space_id,
                req,
                effective_visibility=effective_vis,
                subject_id=subject,
            )
            if res.offloaded_count > 0:
                await self.cache.invalidate_space(ctx.tenant_id, space_id)
                await self._refresh_personal_projection_if_needed(ctx, space_id, subject)
            span_attrs["offloaded_count"] = res.offloaded_count
            span_attrs["dropped_count"] = res.dropped_count
            span_attrs["tokens"] = res.compacted_tokens_estimate
            span_attrs["decision_model_used"] = res.decision_model_used
            return res

    async def update_memory(
        self,
        ctx: RequestContext,
        memory_id: str,
        req: MemoryUpdateRequest,
    ) -> MemoryItem | None:
        """Manually edit an active memory with WriteGuard, re-embedding, and revision audit."""
        existing = await self.repo.get_memory(ctx, memory_id)
        if existing is None:
            return None
        self._assert_scoped_space_access(ctx, existing.space_id, require_permission="write")
        if req.text is None and req.summary_l0 is None and not req.attrs_patch:
            raise InvalidInputError(
                "At least one of text, summary_l0, or attrs_patch must be provided"
            )
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=True,
            check_monthly_tokens=(req.text is not None),
        )
        new_text: str | None = None
        new_summary: str | None = None
        new_embedding: list[float] | None = None
        if req.text is not None:
            guarded_text = self.guard.inspect_and_redact(req.text.strip())
            if guarded_text.trust_level == "untrusted":
                raise WriteBlockedError(
                    "Untrusted prompt-injection content is forbidden in manual memory edit",
                    matched_rules=guarded_text.matched_rules,
                )
            new_text = guarded_text.sanitized_text.strip()
            if not new_text:
                raise InvalidInputError("Edited memory text must not be empty")
            t_emb = time.perf_counter()
            with capture_model_usage() as emb_cap:
                new_embedding = (await self.router.embed([new_text]))[0]
            await self.record_model_usage(
                tenant_id=ctx.tenant_id,
                space_id=existing.space_id,
                operation=UsageOperation.EMBED,
                captured=list(emb_cap),
                default_model=self.cfg.embedding_model,
                fallback_prompt=new_text,
                latency_ms=(time.perf_counter() - t_emb) * 1000.0,
            )
            if req.summary_l0 is None:
                new_summary = new_text[:80]
        if req.summary_l0 is not None:
            guarded_sum = self.guard.inspect_and_redact(req.summary_l0.strip())
            if guarded_sum.trust_level == "untrusted":
                raise WriteBlockedError(
                    "Untrusted prompt-injection content is forbidden in summary_l0",
                    matched_rules=guarded_sum.matched_rules,
                )
            new_summary = guarded_sum.sanitized_text.strip()

        updated = await self.repo.update_memory_attrs_and_text(
            ctx,
            memory_id,
            text=new_text,
            summary_l0=new_summary,
            embedding=new_embedding,
            attrs_patch=req.attrs_patch,
            reason=req.reason.strip() or "manual_edit",
            actor_id=ctx.user_id,
            action="manual_edit",
        )
        if updated is None:
            raise PermissionError(f"Write access denied for memory {memory_id!r}")
        await self.cache.invalidate_space(ctx.tenant_id, existing.space_id)
        await self.cache.invalidate_space_mental_models(ctx.tenant_id, existing.space_id)
        await self._refresh_personal_projection_if_needed(ctx, existing.space_id, existing.user_id)
        return updated

    async def rollback_memory(
        self,
        ctx: RequestContext,
        memory_id: str,
        req: MemoryRollbackRequest | None = None,
    ) -> MemoryItem | None:
        """Roll back an active memory to a prior memory_revisions snapshot (immutable audit)."""
        effective = req or MemoryRollbackRequest()
        existing = await self.repo.get_memory(ctx, memory_id)
        if existing is None:
            return None
        self._assert_scoped_space_access(ctx, existing.space_id, require_permission="write")
        revisions = await self.repo.get_revisions(ctx, memory_id)
        target_rev: MemoryRevision | None = None
        if effective.revision_id and effective.revision_id.strip():
            target_id = effective.revision_id.strip()
            target_rev = next((r for r in revisions if r.id == target_id), None)
            if target_rev is None:
                raise InvalidInputError(f"Revision {target_id!r} not found for memory {memory_id}")
        else:
            for rev in reversed(revisions):
                prior_txt = rev.before_json.get("text")
                if isinstance(prior_txt, str) and prior_txt.strip():
                    target_rev = rev
                    break
            if target_rev is None:
                raise InvalidInputError(
                    f"No revision with prior text snapshot available to roll back {memory_id}"
                )

        prior_text_raw = target_rev.before_json.get("text")
        if not isinstance(prior_text_raw, str) or not prior_text_raw.strip():
            raise InvalidInputError(
                f"Revision {target_rev.id!r} has no restorable prior text snapshot"
            )
        prior_summary_raw = target_rev.before_json.get("summary_l0")
        guarded_text = self.guard.inspect_and_redact(prior_text_raw.strip())
        restored_text = guarded_text.sanitized_text.strip()
        restored_summary = (
            self.guard.inspect_and_redact(str(prior_summary_raw).strip()).sanitized_text.strip()
            if isinstance(prior_summary_raw, str) and prior_summary_raw.strip()
            else restored_text[:80]
        )

        await self.enforce_quota(ctx.tenant_id, check_qps=True, check_monthly_tokens=True)
        t_emb = time.perf_counter()
        with capture_model_usage() as emb_cap:
            vec = (await self.router.embed([restored_text]))[0]
        await self.record_model_usage(
            tenant_id=ctx.tenant_id,
            space_id=existing.space_id,
            operation=UsageOperation.EMBED,
            captured=list(emb_cap),
            default_model=self.cfg.embedding_model,
            fallback_prompt=restored_text,
            latency_ms=(time.perf_counter() - t_emb) * 1000.0,
        )

        updated = await self.repo.update_memory_attrs_and_text(
            ctx,
            memory_id,
            text=restored_text,
            summary_l0=restored_summary,
            embedding=vec,
            reason=effective.reason.strip() or f"rollback:{target_rev.id}",
            actor_id=ctx.user_id,
            action="rollback",
        )
        if updated is None:
            raise PermissionError(f"Write access denied for memory {memory_id!r}")
        await self.cache.invalidate_space(ctx.tenant_id, existing.space_id)
        await self.cache.invalidate_space_mental_models(ctx.tenant_id, existing.space_id)
        await self._refresh_personal_projection_if_needed(ctx, existing.space_id, existing.user_id)
        return updated

    async def re_extract_space(
        self,
        ctx: RequestContext,
        space_id: str,
        req: ReExtractRequest,
    ) -> ReExtractResponse:
        """Preview (dry_run=True) or batch re-extract active L1 memories by prompt_version."""
        self._assert_scoped_space_access(
            ctx,
            space_id,
            require_permission="read" if req.dry_run else "write",
        )
        from_ver = req.from_prompt_version.strip()
        if not from_ver:
            raise InvalidInputError("from_prompt_version must not be empty")
        if req.subject_id is not None:
            _validate_subject_id(req.subject_id)

        all_items = await self.repo.list_by_uri(ctx, space_id, "mem://")
        matched_memories: list[MemoryItem] = []
        for item in all_items:
            if item.layer != MemoryLayer.L1_FACT or item.status != MemoryStatus.ACTIVE:
                continue
            if item.attrs.get("offloaded"):
                continue
            if item.prompt_version != from_ver:
                continue
            if req.subject_id is not None and item.user_id != req.subject_id:
                continue
            matched_memories.append(item)
            if len(matched_memories) >= req.limit:
                break

        sources_by_id: dict[str, MemorySource] = {}
        memories_by_subject: dict[str, list[MemoryItem]] = {}
        sources_by_subject: dict[str, list[MemorySource]] = {}
        for mem in matched_memories:
            memories_by_subject.setdefault(mem.user_id, []).append(mem)
            prov = await self.get_provenance(ctx, mem.id)
            for src in prov:
                if src.id in sources_by_id:
                    continue
                if src.kind in {"manual_md", "compaction_offload", "tool_log"} or src.metadata.get(
                    "offloaded"
                ):
                    continue
                if src.trust_level == "untrusted":
                    continue
                sources_by_id[src.id] = src
                sources_by_subject.setdefault(src.subject_id, []).append(src)

        if req.dry_run:
            return ReExtractResponse(
                space_id=space_id,
                from_prompt_version=from_ver,
                target_prompt_version=self.cfg.prompt_version,
                dry_run=True,
                matched_memory_count=len(matched_memories),
                matched_source_count=len(sources_by_id),
                re_extracted_sources=0,
                superseded_memory_ids=[m.id for m in matched_memories],
                created_memory_ids=[],
                skipped_count=0,
            )

        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")
        await self.enforce_quota(
            ctx.tenant_id,
            check_qps=True,
            check_monthly_tokens=True,
            check_write_capacity=True,
        )

        space = await self.repo.get_space(ctx, space_id)
        space_cfg = space.config if space is not None else {}
        extraction_guide = (
            str(space_cfg.get("extraction_guide")).strip()
            if isinstance(space_cfg.get("extraction_guide"), str)
            else None
        )
        ontology = (
            space_cfg.get("ontology") if isinstance(space_cfg.get("ontology"), dict) else None
        )

        re_extracted_sources = 0
        superseded_ids: list[str] = []
        created_ids: list[str] = []
        skipped_count = 0
        now = utc_now()

        for subj, subj_sources in sources_by_subject.items():
            subj_old_memories = memories_by_subject.get(subj, [])
            old_id_set = {m.id for m in subj_old_memories}
            conversation_text = "\n".join(
                f"[{s.occurred_at.isoformat()}] {s.content}" for s in subj_sources
            )
            all_active = await self.repo.list_active_memories_for_subject(
                ctx, space_id, subj, limit=200
            )
            kept_existing = [m for m in all_active if m.id not in old_id_set]
            indexed_existing = [(idx, m.text) for idx, m in enumerate(kept_existing, start=1)]

            t_ext = time.perf_counter()
            with capture_model_usage() as ext_cap:
                ext_result = await self.router.extract_facts_and_profile(
                    conversation_text,
                    indexed_existing,
                    reference_time=now,
                    extraction_guide=extraction_guide,
                    ontology=ontology,
                )
            await self.record_model_usage(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                operation=UsageOperation.EXTRACT,
                captured=list(ext_cap),
                default_model=self.cfg.llm_model,
                fallback_prompt=conversation_text,
                latency_ms=(time.perf_counter() - t_ext) * 1000.0,
            )
            re_extracted_sources += len(subj_sources)

            guarded_facts: list[tuple[Any, str]] = []
            for fact in ext_result.add:
                try:
                    g = self.guard.inspect_and_redact(fact.text.strip())
                except WriteBlockedError:
                    skipped_count += 1
                    continue
                if g.trust_level == "untrusted" or not g.sanitized_text.strip():
                    skipped_count += 1
                    continue
                guarded_facts.append((fact, g.sanitized_text.strip()))

            vectors: list[list[float]] = []
            if guarded_facts:
                texts_to_embed = [txt for _, txt in guarded_facts]
                t_emb = time.perf_counter()
                with capture_model_usage() as emb_cap:
                    vectors = await self.router.embed(texts_to_embed)
                await self.record_model_usage(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.EMBED,
                    captured=list(emb_cap),
                    default_model=self.cfg.embedding_model,
                    fallback_prompt="\n".join(texts_to_embed),
                    latency_ms=(time.perf_counter() - t_emb) * 1000.0,
                )

            # Invalidate old-prompt memories ONLY after extraction & embedding succeeded
            for old_mem in subj_old_memories:
                did_inv = await self.repo.invalidate_memory(
                    ctx,
                    old_mem.id,
                    valid_to=now,
                    reason=f"re_extract:{from_ver}->{self.cfg.prompt_version}",
                )
                if did_inv:
                    superseded_ids.append(old_mem.id)

            target_vis = (
                subj_old_memories[0].visibility if subj_old_memories else Visibility.PRIVATE
            )
            src_ids = [s.id for s in subj_sources]
            for (fact, clean_text), vec in zip(guarded_facts, vectors, strict=True):
                new_id = f"mem_{uuid.uuid4().hex[:12]}"
                subpath = fact.uri_subpath.strip().strip("/") or "experiences"
                if space_id == "personal" or space_id.startswith("personal:"):
                    uri_path = f"mem://personal/{subj}/memories/{subpath}/{new_id}.md"
                else:
                    slug = space_id.split(":", 1)[1] if ":" in space_id else space_id
                    uri_path = f"mem://team/{slug.strip('/') or 'default'}/{subpath}/{new_id}.md"
                new_item = MemoryItem(
                    id=new_id,
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    user_id=subj,
                    agent_id=ctx.agent_id,
                    visibility=target_vis,
                    uri_path=uri_path,
                    layer=MemoryLayer.L1_FACT,
                    fact_type=fact.fact_type,
                    text=clean_text,
                    summary_l0=(fact.summary_l0.strip() or clean_text[:80])[:120],
                    content_hash=_fact_md5(clean_text),
                    attrs={"re_extracted_from": from_ver},
                    valid_from=fact.valid_from or now,
                    valid_to=fact.valid_to,
                    recorded_at=now,
                    mentioned_at=fact.valid_from or now,
                    confidence=fact.confidence,
                    proof_count=1,
                    status=MemoryStatus.ACTIVE,
                    source_ids=src_ids,
                    extractor_model=getattr(self.router, "model_name", self.cfg.llm_model),
                    prompt_version=self.cfg.prompt_version,
                    version=1,
                )
                await self.repo.upsert_memory(ctx, new_item, vec)
                created_ids.append(new_id)

            await self._refresh_personal_projection_if_needed(ctx, space_id, subj)

        if superseded_ids or created_ids:
            await self.cache.invalidate_space(ctx.tenant_id, space_id)
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)

        return ReExtractResponse(
            space_id=space_id,
            from_prompt_version=from_ver,
            target_prompt_version=self.cfg.prompt_version,
            dry_run=False,
            matched_memory_count=len(matched_memories),
            matched_source_count=len(sources_by_id),
            re_extracted_sources=re_extracted_sources,
            superseded_memory_ids=superseded_ids,
            created_memory_ids=created_ids,
            skipped_count=skipped_count,
        )

    # ── v1.2-M1: Multimodal Attachments (Dual-Profile Encrypted + VLM/MinerU/ASR) ──

    async def ingest_attachment(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        filename: str,
        content: bytes,
        declared_media_type: str | None = None,
        subject_id: str | None = None,
        visibility: Visibility | None = None,
        ingest_mode: AttachmentIngestMode | None = None,
        parse_mode: AttachmentParseMode = "auto",
        tags: list[str] | None = None,
        prompt_hint: str | None = None,
        uri_hint: str | None = None,
    ) -> AttachmentIngestResponse:
        """Validate, store, parse (sync/async), WriteGuard-sanitize, and index an attachment."""
        async with self.tracer.span(
            "memohub.attachment.ingest",
            {"tenant_id": ctx.tenant_id, "space_id": space_id},
        ):
            if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
                raise PermissionError(
                    f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
                )
            if not await self.repo.can_write_space(ctx, space_id):
                raise PermissionError(f"Write access denied for space {space_id!r}")

            subject = _validate_subject_id(subject_id or ctx.user_id)
            existing_space = await self.repo.get_space(ctx, space_id)
            space_kind, default_vis = _infer_space_defaults(space_id)
            effective_kind = existing_space.kind if existing_space is not None else space_kind
            effective_vis = (
                visibility
                if visibility is not None
                else (
                    existing_space.default_visibility
                    if existing_space is not None
                    else default_vis
                )
            )
            if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
                raise PermissionError(
                    "Personal space attachment ingest requires subject_id == caller user_id"
                )
            if effective_vis == Visibility.PRIVATE and subject != ctx.user_id:
                raise PermissionError(
                    "PRIVATE attachment visibility requires subject_id == caller user_id"
                )

            try:
                clean_tags = normalize_tags(tags)
            except ValueError as exc:
                raise InvalidInputError(str(exc)) from None

            media_type, modality = validate_and_sniff_attachment(
                filename,
                content,
                declared_media_type,
                max_bytes=self.cfg.attachment_max_bytes,
            )

            await self.enforce_quota(
                ctx.tenant_id,
                check_qps=True,
                check_monthly_tokens=True,
                check_write_capacity=True,
                incoming_bytes=len(content),
            )

            sha256 = hashlib.sha256(content).hexdigest()
            dedup_uri_prefix: str | None = None
            if effective_vis == Visibility.RESTRICTED and uri_hint and uri_hint.strip():
                dedup_uri_prefix = UriProjector.normalize_uri(uri_hint.strip())
            existing = await self.repo.get_attachment_by_sha256(
                ctx,
                space_id,
                subject,
                sha256,
                visibility=effective_vis,
                agent_id=ctx.agent_id if effective_vis == Visibility.AGENT else None,
                uri_prefix=dedup_uri_prefix,
                exclude_failed=True,
            )
            if existing is not None:
                return AttachmentIngestResponse(
                    attachment=existing,
                    deduplicated=True,
                    chunk_count=0,
                    operation_id=None,
                )

            effective_ingest_mode: AttachmentIngestMode = (
                ingest_mode
                if ingest_mode is not None
                else ("both" if modality == AttachmentModality.IMAGE else "rag_only")
            )
            effective_parse_mode: Literal["sync", "async"] = (
                "async"
                if (
                    parse_mode == "async"
                    or (
                        parse_mode == "auto"
                        and len(content) >= self.cfg.attachment_async_threshold_bytes
                    )
                )
                else "sync"
            )

            # Fail fast BEFORE persisting blob/DB rows if store or cloud parser is unconfigured.
            blob_store = self._get_attachment_store()
            self._validate_parser_ready(media_type, modality)

            await self.repo.ensure_space(
                ctx,
                SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=space_kind,
                    owner_id=ctx.user_id,
                    default_visibility=default_vis,
                ),
            )

            attachment_id = f"att_{uuid.uuid4().hex[:12]}"
            clean_filename = Path(filename.strip().replace("\\", "/")).name
            uri_path = self.projector.attachment_uri(
                space_id, subject, attachment_id, uri_hint=uri_hint
            )

            stored = await blob_store.put_blob(
                ctx,
                attachment_id=attachment_id,
                subject_id=subject,
                data=content,
                media_type=media_type,
            )
            now = utc_now()
            record = AttachmentRecord(
                id=attachment_id,
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject,
                agent_id=ctx.agent_id,
                visibility=effective_vis,
                uri_path=uri_path,
                filename=clean_filename,
                media_type=media_type,
                modality=modality,
                byte_size=stored.byte_size,
                sha256=stored.sha256,
                storage_backend=stored.storage_backend,
                blob_uri=stored.blob_uri,
                encrypted=stored.encrypted,
                kek_id=stored.kek_id,
                subject_key_hash=stored.subject_key_hash,
                ingest_mode=effective_ingest_mode,
                parse_mode=effective_parse_mode,
                parse_status=AttachmentParseStatus.PENDING,
                tags=clean_tags,
                metadata={"actor_user_id": ctx.user_id},
                created_at=now,
                updated_at=now,
            )
            try:
                saved = await self.repo.insert_attachment(ctx, record)
            except Exception:
                try:
                    await blob_store.delete_blob(ctx, blob_uri=stored.blob_uri)
                except Exception:
                    pass
                raise

            if effective_parse_mode == "async":
                task = asyncio.create_task(
                    self._run_async_attachment_parse(
                        ctx,
                        saved,
                        content=bytes(content),
                        prompt_hint=prompt_hint,
                        ingest_mode=effective_ingest_mode,
                    )
                )
                self._attachment_tasks.add(task)
                task.add_done_callback(self._attachment_tasks.discard)
                return AttachmentIngestResponse(
                    attachment=saved,
                    deduplicated=False,
                    chunk_count=0,
                    operation_id=None,
                )

            updated, chunk_count, op_id = await self._parse_and_index_attachment(
                ctx,
                saved,
                content=bytes(content),
                prompt_hint=prompt_hint,
                ingest_mode=effective_ingest_mode,
                raise_on_error=True,
            )
            return AttachmentIngestResponse(
                attachment=updated,
                deduplicated=False,
                chunk_count=chunk_count,
                operation_id=op_id,
            )

    async def _run_async_attachment_parse(
        self,
        ctx: RequestContext,
        att: AttachmentRecord,
        *,
        content: bytes,
        prompt_hint: str | None,
        ingest_mode: AttachmentIngestMode,
    ) -> None:
        """Background parse coroutine tracked in self._attachment_tasks."""
        try:
            await self._parse_and_index_attachment(
                ctx,
                att,
                content=content,
                prompt_hint=prompt_hint,
                ingest_mode=ingest_mode,
                raise_on_error=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive background guard
            logger.warning(
                "Async attachment parse failed for %s: %s", att.id, type(exc).__name__
            )

    async def _parse_and_index_attachment(
        self,
        ctx: RequestContext,
        att: AttachmentRecord,
        *,
        content: bytes,
        prompt_hint: str | None,
        ingest_mode: AttachmentIngestMode,
        raise_on_error: bool,
    ) -> tuple[AttachmentRecord, int, str | None]:
        """Parse attachment bytes, record usage, sanitize via WriteGuard, and index."""
        await self.repo.update_attachment_parse_state(
            ctx,
            att.id,
            parse_status=AttachmentParseStatus.PROCESSING,
            parse_error=None,
        )
        try:
            t0 = time.perf_counter()
            with capture_model_usage() as captured:
                parsed = await self.parser_registry.parse(
                    att.filename,
                    content,
                    media_type=att.media_type,
                    modality=att.modality,
                    prompt_hint=prompt_hint,
                )
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if parsed.usage_operation is not None:
                await self.record_model_usage(
                    tenant_id=ctx.tenant_id,
                    space_id=att.space_id,
                    operation=parsed.usage_operation,
                    captured=list(captured),
                    default_model=(
                        parsed.model_name
                        or self._default_model_for_operation(parsed.usage_operation)
                    ),
                    fallback_prompt=att.filename,
                    fallback_completion=parsed.text,
                    latency_ms=latency_ms,
                )

            guarded = self.guard.inspect_and_redact(parsed.text)
            raw_summary = (
                parsed.summary_l0 or guarded.sanitized_text[:120] or att.filename
            ).strip()
            summary_guard = self.guard.inspect_and_redact(raw_summary or att.filename)
            guarded_summary = (summary_guard.sanitized_text.strip() or "attachment")[:120]
            combined_redacted = bool(guarded.redacted or summary_guard.redacted)
            combined_rules: list[str] = list(guarded.matched_rules)
            self._append_unique_rules(combined_rules, list(summary_guard.matched_rules))
            space_kind, default_vis = _infer_space_defaults(att.space_id)

            resource_id: str | None = None
            chunk_count = 0
            source_id: str | None = None
            operation_id: str | None = None

            if att.resource_id and ingest_mode == "memory":
                await self.repo.delete_resource(ctx, att.space_id, att.resource_id)

            if ingest_mode in {"rag_only", "both"}:
                if att.resource_id:
                    await self.repo.delete_resource(ctx, att.space_id, att.resource_id)
                rag_req = RetainRequest(
                    content=guarded.sanitized_text,
                    subject_id=att.subject_id,
                    visibility=att.visibility,
                    task_type="rag_only",
                    title=att.filename,
                    uri_hint=f"{att.uri_path}.md",
                    tags=list(att.tags),
                    media_type=att.media_type,
                    external_ref=f"attachment:{att.id}",
                    metadata={
                        "attachment_id": att.id,
                        "attachment_uri": att.uri_path,
                        "filename": att.filename,
                        "modality": att.modality.value,
                        "parser_provider": parsed.parser_provider,
                    },
                )
                rag_res = await self._retain_rag_only(
                    ctx,
                    att.space_id,
                    rag_req,
                    subject=att.subject_id,
                    space_kind=space_kind,
                    default_vis=default_vis,
                    attachment_uri=att.uri_path,
                    check_qps=False,
                )
                resource_id = rag_res.resource_id
                chunk_count = rag_res.chunk_count

            if ingest_mode in {"memory", "both"}:
                mem_req = RetainRequest(
                    content=guarded.sanitized_text,
                    subject_id=att.subject_id,
                    kind=f"attachment:{att.modality.value}",
                    visibility=att.visibility,
                    task_type="memory",
                    uri_hint=f"{att.uri_path}.facts.md",
                    tags=list(att.tags),
                    external_ref=f"attachment:{att.id}",
                    metadata={
                        "attachment_id": att.id,
                        "attachment_uri": att.uri_path,
                        "filename": att.filename,
                        "media_type": att.media_type,
                        "modality": att.modality.value,
                        "parser_provider": parsed.parser_provider,
                    },
                )
                mem_res = await self._retain_impl(
                    ctx, att.space_id, mem_req, check_qps=False
                )
                source_id = mem_res.source_id
                operation_id = mem_res.operation_id

            merged_meta = dict(att.metadata)
            merged_meta["parser_metadata"] = dict(parsed.metadata)
            merged_meta["ingest_mode"] = ingest_mode
            updated = await self.repo.update_attachment_parse_state(
                ctx,
                att.id,
                parse_status=AttachmentParseStatus.DONE,
                parser_provider=parsed.parser_provider,
                extracted_text=guarded.sanitized_text,
                summary_l0=guarded_summary,
                pii_redacted=combined_redacted,
                matched_guard_rules=combined_rules,
                parse_error=None,
                resource_id=resource_id,
                source_id=source_id,
                metadata=merged_meta,
                ingest_mode=ingest_mode,
                clear_resource_id=(ingest_mode == "memory"),
            )
            await self.cache.invalidate_space(ctx.tenant_id, att.space_id)
            return (updated or att), chunk_count, operation_id
        except WriteBlockedError as exc:
            cleared_blob_uri: str | None = None
            if att.blob_uri:
                try:
                    await self._get_attachment_store().delete_blob(ctx, blob_uri=att.blob_uri)
                    cleared_blob_uri = ""
                except Exception:
                    cleared_blob_uri = None
            await self.repo.update_attachment_parse_state(
                ctx,
                att.id,
                parse_status=AttachmentParseStatus.FAILED,
                matched_guard_rules=list(exc.matched_rules),
                parse_error=str(exc)[:500],
                blob_uri=cleared_blob_uri,
            )
            if raise_on_error:
                raise
            failed = await self.repo.get_attachment(ctx, att.id)
            return (failed or att), 0, None
        except Exception as exc:
            await self.repo.update_attachment_parse_state(
                ctx,
                att.id,
                parse_status=AttachmentParseStatus.FAILED,
                parse_error=str(exc)[:500],
            )
            if raise_on_error:
                raise
            failed = await self.repo.get_attachment(ctx, att.id)
            return (failed or att), 0, None

    async def get_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> AttachmentRecord | None:
        """Fetch an active attachment record enforcing SQL 4-tier ACL & scoped_space_id."""
        att = await self.repo.get_attachment(ctx, attachment_id)
        if att is None:
            return None
        if ctx.scoped_space_id is not None and att.space_id != ctx.scoped_space_id:
            return None
        return att

    async def list_attachments(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        modality: AttachmentModality | None = None,
        parse_status: AttachmentParseStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AttachmentListResponse:
        """List active authorized attachments in space_id enforcing SQL 4-tier ACL."""
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        safe_limit = max(1, min(limit, 500))
        safe_offset = max(0, offset)
        rows, total = await self.repo.list_attachments(
            ctx,
            space_id,
            modality=modality,
            parse_status=parse_status,
            limit=safe_limit,
            offset=safe_offset,
        )
        return AttachmentListResponse(
            space_id=space_id,
            attachments=rows,
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def get_attachment_content(
        self, ctx: RequestContext, attachment_id: str
    ) -> tuple[AttachmentRecord, bytes] | None:
        """Fetch ACL-authorized attachment metadata + decrypted/verified original bytes."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        att = await self.get_attachment(ctx, attachment_id)
        if att is None or not att.blob_uri:
            return None
        blob_store = self._get_attachment_store()
        raw = await blob_store.get_blob(
            ctx,
            blob_uri=att.blob_uri,
            subject_id=att.subject_id,
            encrypted=att.encrypted,
            expected_sha256=att.sha256 or None,
        )
        return att, raw

    async def reparse_attachment(
        self,
        ctx: RequestContext,
        attachment_id: str,
        req: AttachmentReparseRequest,
    ) -> AttachmentIngestResponse | None:
        """Decrypt stored attachment bytes and re-run parsing, WriteGuard, and indexing."""
        await self.enforce_quota(
            ctx.tenant_id, check_qps=True, check_monthly_tokens=True
        )
        att = await self.get_attachment(ctx, attachment_id)
        if att is None:
            return None
        validate_attachment_write_preconditions(ctx, att)
        if not await self.repo.can_write_attachment(ctx, att.id):
            raise PermissionError("Write ACL denied for attachment reparse")
        if not att.blob_uri:
            raise InvalidInputError("Attachment payload is unavailable for reparse.")

        effective_ingest_mode: AttachmentIngestMode = req.ingest_mode or att.ingest_mode
        effective_parse_mode: Literal["sync", "async"] = (
            "async"
            if (
                req.parse_mode == "async"
                or (
                    req.parse_mode == "auto"
                    and att.byte_size >= self.cfg.attachment_async_threshold_bytes
                )
            )
            else "sync"
        )

        self._validate_parser_ready(att.media_type, att.modality)
        blob_store = self._get_attachment_store()
        raw = await blob_store.get_blob(
            ctx,
            blob_uri=att.blob_uri,
            subject_id=att.subject_id,
            encrypted=att.encrypted,
            expected_sha256=att.sha256 or None,
        )

        pending = await self.repo.update_attachment_parse_state(
            ctx,
            att.id,
            parse_status=AttachmentParseStatus.PENDING,
            parse_error=None,
        )
        current = pending or att
        if effective_parse_mode == "async":
            task = asyncio.create_task(
                self._run_async_attachment_parse(
                    ctx,
                    current,
                    content=raw,
                    prompt_hint=req.prompt_hint,
                    ingest_mode=effective_ingest_mode,
                )
            )
            self._attachment_tasks.add(task)
            task.add_done_callback(self._attachment_tasks.discard)
            return AttachmentIngestResponse(
                attachment=current,
                deduplicated=False,
                chunk_count=0,
                operation_id=None,
            )

        updated, chunk_count, op_id = await self._parse_and_index_attachment(
            ctx,
            current,
            content=raw,
            prompt_hint=req.prompt_hint,
            ingest_mode=effective_ingest_mode,
            raise_on_error=True,
        )
        return AttachmentIngestResponse(
            attachment=updated,
            deduplicated=False,
            chunk_count=chunk_count,
            operation_id=op_id,
        )

    async def delete_attachment(
        self, ctx: RequestContext, attachment_id: str
    ) -> AttachmentDeleteResponse:
        """Delete physical attachment blob, soft-delete DB row, and clean linked resource."""
        att = await self.get_attachment(ctx, attachment_id)
        if att is None:
            return AttachmentDeleteResponse(
                attachment_id=attachment_id,
                deleted=False,
                blob_deleted=False,
                resource_deleted=False,
            )
        validate_attachment_write_preconditions(ctx, att)
        if not await self.repo.can_write_attachment(ctx, att.id):
            raise PermissionError("Write ACL denied for attachment deletion")

        blob_deleted = False
        if att.blob_uri:
            blob_store = self._get_attachment_store()
            blob_deleted = await blob_store.delete_blob(ctx, blob_uri=att.blob_uri)
        deleted = await self.repo.soft_delete_attachment(ctx, attachment_id)
        resource_deleted = False
        if deleted and att.resource_id:
            res_del = await self.repo.delete_resource(ctx, att.space_id, att.resource_id)
            resource_deleted = bool(res_del and res_del.get("resources", 0) > 0)
        if deleted:
            await self.cache.invalidate_space(ctx.tenant_id, att.space_id)
        return AttachmentDeleteResponse(
            attachment_id=attachment_id,
            deleted=deleted,
            blob_deleted=blob_deleted,
            resource_deleted=resource_deleted,
        )

    # ── v1.2-M2: External Sync Connectors, Cursors & Deletion Tombstone Cascade ──

    async def create_connector(
        self,
        ctx: RequestContext,
        space_id: str,
        req: ConnectorCreateRequest,
    ) -> SyncConnectorRecord:
        """Register or update a governed external sync connector (zero plaintext secrets)."""
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")

        subject = _validate_subject_id(req.subject_id or ctx.user_id)
        existing_space = await self.repo.get_space(ctx, space_id)
        space_kind, default_vis = _infer_space_defaults(space_id)
        effective_kind = existing_space.kind if existing_space is not None else space_kind
        if effective_kind == SpaceKind.PERSONAL and subject != ctx.user_id:
            raise PermissionError(
                "Personal space connector requires subject_id == caller user_id"
            )
        if req.visibility == Visibility.PRIVATE and subject != ctx.user_id:
            raise PermissionError(
                "PRIVATE connector visibility requires subject_id == caller user_id"
            )
        if req.visibility == Visibility.TEAM:
            if existing_space is not None:
                if "admin" not in ctx.roles and existing_space.owner_id != ctx.user_id:
                    raise PermissionError(
                        "Only space owner or tenant admin may configure a team-visible connector"
                    )
            elif "admin" not in ctx.roles and "owner" not in ctx.roles:
                raise PermissionError(
                    "Only space owner or tenant admin may create a team-visible connector"
                )

        norm_uri = self.projector.normalize_uri(req.uri_path or "mem://connectors/")
        if req.visibility == Visibility.RESTRICTED and existing_space is None:
            if "admin" not in ctx.roles and "owner" not in ctx.roles:
                raise PermissionError(
                    "Only space owner or tenant admin may initialize "
                    "a space for restricted connectors"
                )
        await self.repo.ensure_space(
            ctx,
            SpaceRecord(
                id=space_id,
                tenant_id=ctx.tenant_id,
                kind=space_kind,
                owner_id=ctx.user_id,
                default_visibility=default_vis,
            ),
        )

        now = utc_now()
        record = SyncConnectorRecord(
            id=f"conn_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=subject,
            agent_id=ctx.agent_id,
            kind=req.kind,
            name=req.name.strip(),
            visibility=req.visibility,
            uri_path=norm_uri,
            credential_ref=req.credential_ref,
            config=dict(req.config),
            status=ConnectorStatus.ACTIVE,
            created_by=ctx.user_id,
            created_at=now,
            updated_at=now,
        )
        return await self.repo.upsert_sync_connector(ctx, record)

    async def get_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> SyncConnectorRecord | None:
        """Fetch an authorized sync connector enforcing SQL 4-tier ACL & scoped_space_id."""
        conn = await self.repo.get_sync_connector(ctx, connector_id)
        if conn is None:
            return None
        if ctx.scoped_space_id is not None and conn.space_id != ctx.scoped_space_id:
            return None
        return conn

    async def list_connectors(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        kind: ConnectorKind | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> ConnectorListResponse:
        """List authorized sync connectors in space_id."""
        if ctx.scoped_space_id is not None and ctx.scoped_space_id != space_id:
            raise PermissionError(
                f"Scoped API key is restricted to space {ctx.scoped_space_id!r}"
            )
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        safe_limit = max(1, min(limit, 500))
        safe_offset = max(0, offset)
        rows, total = await self.repo.list_sync_connectors(
            ctx, space_id, kind=kind, limit=safe_limit, offset=safe_offset
        )
        return ConnectorListResponse(
            space_id=space_id,
            connectors=rows,
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def delete_connector(
        self, ctx: RequestContext, connector_id: str
    ) -> ConnectorDeleteResponse:
        """Delete a sync connector and its cursor ledger rows under item-level write ACL."""
        conn = await self.get_connector(ctx, connector_id)
        if conn is None:
            return ConnectorDeleteResponse(connector_id=connector_id, deleted=False)
        deleted = await self.repo.delete_sync_connector(ctx, connector_id)
        return ConnectorDeleteResponse(connector_id=connector_id, deleted=deleted)

    @staticmethod
    def _matches_connector_bucket(
        conn: SyncConnectorRecord,
        *,
        space_id: str,
        visibility: Visibility,
        subject_id: str,
        agent_id: str,
        uri_path: str,
    ) -> bool:
        if space_id != conn.space_id or visibility != conn.visibility:
            return False
        if conn.visibility == Visibility.PRIVATE and subject_id != conn.subject_id:
            return False
        if conn.visibility == Visibility.AGENT and agent_id != conn.agent_id:
            return False
        if conn.visibility == Visibility.RESTRICTED:
            p_norm = conn.uri_path.rstrip("/")
            if p_norm and p_norm != "mem://":
                r_norm = uri_path.rstrip("/")
                if r_norm != p_norm and not r_norm.startswith(f"{p_norm}/"):
                    return False
        return True

    async def upsert_cursor(
        self,
        ctx: RequestContext,
        connector_id: str,
        req: SyncCursorUpsertRequest,
    ) -> SyncCursorRecord | None:
        """Upsert an incremental sync cursor row, validating refs & cleaning superseded items."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        conn = await self.get_connector(ctx, connector_id)
        if conn is None:
            return None
        norm_uri = (
            self.projector.normalize_uri(req.uri_path)
            if req.uri_path.strip()
            else conn.uri_path
        )
        ext_id = req.external_id.strip()
        prev_cursor: SyncCursorRecord | None = None
        existing_curs, _ = await self.repo.list_sync_cursors(
            ctx, connector_id, status=SyncCursorStatus.ACTIVE, limit=1000
        )
        for c in existing_curs:
            if c.external_id == ext_id:
                prev_cursor = c
                break

        cursor = SyncCursorRecord(
            id=f"cur_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            connector_id=conn.id,
            space_id=conn.space_id,
            subject_id=conn.subject_id,
            external_id=ext_id,
            external_etag=req.external_etag.strip(),
            content_sha256=req.content_sha256.strip(),
            resource_id=req.resource_id,
            attachment_id=req.attachment_id,
            source_id=req.source_id,
            uri_path=norm_uri,
            status=SyncCursorStatus.ACTIVE,
            last_synced_at=utc_now(),
            metadata=dict(req.metadata),
        )
        saved = await self.repo.upsert_sync_cursor(ctx, cursor, validate_refs=True)

        # Clean up superseded resource/attachment left behind by an edited file (P1 #6).
        if prev_cursor is not None:
            deleted_res_id: str | None = None
            if prev_cursor.attachment_id and prev_cursor.attachment_id != saved.attachment_id:
                old_att = await self.get_attachment(ctx, prev_cursor.attachment_id)
                if old_att is not None and self._matches_connector_bucket(
                    conn,
                    space_id=old_att.space_id,
                    visibility=old_att.visibility,
                    subject_id=old_att.subject_id,
                    agent_id=old_att.agent_id,
                    uri_path=old_att.uri_path,
                ):
                    try:
                        att_del = await self.delete_attachment(ctx, old_att.id)
                        if att_del.resource_deleted:
                            deleted_res_id = old_att.resource_id
                    except PermissionError:
                        pass
            if (
                prev_cursor.resource_id
                and prev_cursor.resource_id != saved.resource_id
                and prev_cursor.resource_id != deleted_res_id
            ):
                old_res = await self.repo.get_resource(
                    ctx, conn.space_id, prev_cursor.resource_id
                )
                if old_res is not None and self._matches_connector_bucket(
                    conn,
                    space_id=old_res.space_id,
                    visibility=old_res.visibility,
                    subject_id=old_res.subject_id,
                    agent_id=old_res.agent_id,
                    uri_path=old_res.uri_path,
                ):
                    try:
                        await self.delete_resource(ctx, conn.space_id, old_res.id)
                    except PermissionError:
                        pass
        return saved

    async def list_cursors(
        self,
        ctx: RequestContext,
        connector_id: str,
        *,
        status: SyncCursorStatus | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> SyncCursorListResponse | None:
        """List incremental sync cursors for an authorized connector."""
        conn = await self.get_connector(ctx, connector_id)
        if conn is None:
            return None
        safe_limit = max(1, min(limit, 1000))
        safe_offset = max(0, offset)
        rows, total = await self.repo.list_sync_cursors(
            ctx, connector_id, status=status, limit=safe_limit, offset=safe_offset
        )
        return SyncCursorListResponse(
            connector_id=connector_id,
            cursors=rows,
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def tombstone_connector_items(
        self,
        ctx: RequestContext,
        connector_id: str,
        req: SyncTombstoneRequest,
    ) -> SyncTombstoneResponse | None:
        """Tombstone deleted upstream items, remove resources/attachments & retract observations."""
        await self.enforce_quota(ctx.tenant_id, check_qps=True)
        conn = await self.get_connector(ctx, connector_id)
        if conn is None:
            return None

        tombstoned = await self.repo.tombstone_sync_cursors(
            ctx, connector_id, list(req.external_ids)
        )
        deleted_resources = 0
        deleted_attachments = 0
        invalidated_memories = 0
        retracted_observations = 0
        recalculated_observations = 0
        now = utc_now()
        reason_text = f"connector_tombstone:{connector_id}:{req.reason.strip() or 'deleted'}"

        for cursor in tombstoned:
            deleted_res_id: str | None = None
            if cursor.attachment_id:
                att = await self.get_attachment(ctx, cursor.attachment_id)
                if att is not None and self._matches_connector_bucket(
                    conn,
                    space_id=att.space_id,
                    visibility=att.visibility,
                    subject_id=att.subject_id,
                    agent_id=att.agent_id,
                    uri_path=att.uri_path,
                ):
                    try:
                        att_del = await self.delete_attachment(ctx, att.id)
                        if att_del.deleted:
                            deleted_attachments += 1
                        if att_del.resource_deleted:
                            deleted_resources += 1
                            deleted_res_id = att.resource_id
                    except PermissionError:
                        pass

            if cursor.resource_id and cursor.resource_id != deleted_res_id:
                res = await self.repo.get_resource(ctx, conn.space_id, cursor.resource_id)
                if res is not None and self._matches_connector_bucket(
                    conn,
                    space_id=res.space_id,
                    visibility=res.visibility,
                    subject_id=res.subject_id,
                    agent_id=res.agent_id,
                    uri_path=res.uri_path,
                ):
                    try:
                        res_del = await self.delete_resource(ctx, conn.space_id, res.id)
                        if res_del is not None and res_del.deleted:
                            deleted_resources += 1
                    except PermissionError:
                        pass

            if cursor.source_id:
                linked_mems = await self.repo.list_active_memories_by_source(
                    ctx, conn.space_id, cursor.source_id
                )
                for mem in linked_mems:
                    if not self._matches_connector_bucket(
                        conn,
                        space_id=mem.space_id,
                        visibility=mem.visibility,
                        subject_id=mem.user_id,
                        agent_id=mem.agent_id,
                        uri_path=mem.uri_path,
                    ):
                        continue
                    try:
                        did_inv = await self.repo.invalidate_memory(
                            ctx, mem.id, valid_to=now, reason=reason_text
                        )
                    except PermissionError:
                        continue
                    if did_inv:
                        invalidated_memories += 1
                        retracted, recalculated = (
                            await self.retractions.cascade_after_invalidation(
                                ctx, conn.space_id, mem.id
                            )
                        )
                        retracted_observations += len(retracted)
                        recalculated_observations += len(recalculated)

        if tombstoned:
            await self.cache.invalidate_space(ctx.tenant_id, conn.space_id)
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, conn.space_id)

        return SyncTombstoneResponse(
            connector_id=connector_id,
            tombstoned_cursors=len(tombstoned),
            deleted_resources=deleted_resources,
            deleted_attachments=deleted_attachments,
            invalidated_memories=invalidated_memories,
            retracted_observations=retracted_observations,
            recalculated_observations=recalculated_observations,
        )
