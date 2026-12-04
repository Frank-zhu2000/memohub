"""MemoHubEngine: orchestrates retain (202 async), buffer flush, fast-path profile & recall."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

from memohub.config import Settings
from memohub.core.buffer_worker import (
    ExtractionBufferWorker,
    _fact_md5,
    extract_bounded_entities,
    merge_profile_entries,
)
from memohub.core.dream_worker import DreamWorker
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.recall_assembler import assemble_recall_with_slots
from memohub.core.rerank_client import RerankClient
from memohub.core.slot_service import (
    _validate_subject_id,
    adapt_business_event,
    infer_slot_value_type,
    validate_slot_key,
    validate_slot_value,
    verify_webhook_signature,
)
from memohub.core.uri_projector import UriProjector, _is_canonical_personal_space
from memohub.exceptions import ConfigurationError, InvalidInputError, WriteBlockedError
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    BusinessEventKind,
    BusinessEventRequest,
    BusinessEventResponse,
    DreamRequest,
    DreamResponse,
    EntityRecord,
    ExtractStatus,
    FactType,
    GraphNodeSummary,
    GraphQueryResponse,
    LinkType,
    MdSyncResponse,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryRevision,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    ProfileUpdateRequest,
    RecallRequest,
    RecallResponse,
    RequestContext,
    RetainRequest,
    RetainResponse,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    ReviewSubmitRequest,
    SlotInvalidateRequest,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceRecord,
    UriNode,
    UriTier,
    UserProfile,
    Visibility,
    utc_now,
)
from memohub.storage.base import (
    StorageRepository,
    compute_entity_owner_scope,
    eval_subject_erase_access,
    normalize_restricted_uri_bucket,
    recall_filters_are_empty,
)

logger = logging.getLogger(__name__)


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
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.guard = guard
        self.router = router
        self.projector = projector
        self.rerank_client = rerank_client
        self.worker = ExtractionBufferWorker(cfg, repo, router, projector, guard=guard)
        self.dream_worker = DreamWorker(cfg, repo, router, guard, projector, self.worker)

    async def start(self) -> None:
        """Start background extraction worker and optional Dream consolidation scheduler."""
        await self.worker.start()
        await self.dream_worker.start()

    async def stop(self) -> None:
        """Gracefully stop background Dream scheduler and drain pending extraction buffers."""
        await self.dream_worker.stop()
        await self.worker.stop()

    async def run_dream(
        self,
        ctx: RequestContext,
        space_id: str,
        req: DreamRequest | None = None,
    ) -> DreamResponse:
        """Trigger visibility-bucketed Dream consolidation on space_id."""
        return await self.dream_worker.run_space(ctx, space_id, req)

    async def retain(
        self, ctx: RequestContext, space_id: str, req: RetainRequest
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
        content_hash = hashlib.md5(guarded.sanitized_text.encode("utf-8")).hexdigest()
        source_metadata = dict(req.metadata)
        source_metadata["actor_user_id"] = ctx.user_id
        source_metadata["actor_roles"] = list(ctx.roles)
        source = MemorySource(
            id=f"src_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            subject_id=subject,
            agent_id=ctx.agent_id,
            kind=req.kind,
            content=guarded.sanitized_text,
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
        )

    async def flush_buffer(
        self, ctx: RequestContext, space_id: str, subject_id: str | None = None
    ) -> int:
        """Synchronously flush all pending L0 sources for the subject."""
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

    async def ingest_event(
        self,
        ctx: RequestContext,
        space_id: str,
        req: BusinessEventRequest,
    ) -> BusinessEventResponse:
        """Guard, atomically persist L0 event + slots, and optionally enqueue narrative."""
        if not await self.repo.can_write_space(ctx, space_id):
            raise PermissionError(f"Write access denied for space {space_id!r}")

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
            if not created:
                return BusinessEventResponse(
                    source_id=saved_source.id,
                    external_event_id=saved_source.external_ref or ext_ref,
                    deduplicated=True,
                    pii_redacted=saved_source.pii_redacted,
                    matched_rules=list(saved_source.matched_guard_rules),
                    applied_slots=[],
                    narrative_enqueued=False,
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
        )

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

    async def get_provenance(
        self, ctx: RequestContext, memory_id: str
    ) -> list[MemorySource]:
        """Return L0 source records supporting a memory item (enforcing ACL)."""
        return await self.repo.get_provenance(ctx, memory_id)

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
        return await self.repo.grant_acl(ctx, entry)

    async def list_acl(self, ctx: RequestContext, space_id: str) -> list[AclEntry]:
        """List explicit ACL grants for space_id (requires admin or space owner)."""
        return await self.repo.list_acl(ctx, space_id)

    async def get_profile(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> UserProfile:
        profile = await self.repo.get_profile(ctx, space_id, subject_id)
        if profile is None:
            profile = UserProfile(
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                subject_id=subject_id,
            )
        return profile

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
            await self.get_profile(ctx, space_id, profile_subject) if req.include_profile else None
        )
        budget = (
            req.budget_tokens if req.budget_tokens > 0 else self.cfg.default_recall_budget_tokens
        )
        normalized_as_of = _normalize_utc(req.as_of) if req.as_of is not None else None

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

        if req.top_k <= 0 or recall_filters_are_empty(req.filters):
            selected_slots, _, used, _ = assemble_recall_with_slots(
                profile, raw_slots, [], budget
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return RecallResponse(
                profile=profile,
                slots=selected_slots,
                items=[],
                used_tokens_estimate=used,
                truncated_count=0,
                latency_ms=latency_ms,
                degraded=False,
                graph_expanded_count=0,
                reranked=False,
            )

        timeout_s = max(self.cfg.recall_timeout_ms, 1) / 1000.0
        candidate_cap = max(req.top_k * 2, 20)
        seed_top_k = candidate_cap if use_rerank else req.top_k

        async def _search() -> tuple[list[MemoryItem], list[tuple[MemoryItem, int, float]]]:
            query_vec = (await self.router.embed([req.query]))[0]
            seeds = await self.repo.hybrid_search(
                ctx=ctx,
                space_id=space_id,
                query=req.query,
                query_embedding=query_vec,
                as_of=normalized_as_of,
                uri_prefix=req.uri_prefix,
                top_k=seed_top_k,
                filters=req.filters,
            )
            expanded_neighbors: list[tuple[MemoryItem, int, float]] = []
            if req.graph_hops in (1, 2) and seeds:
                graph_seed_ids = [m.id for m in seeds[: req.top_k]]
                expanded_neighbors = await self.repo.expand_graph_neighbors(
                    ctx=ctx,
                    space_id=space_id,
                    seed_memory_ids=graph_seed_ids,
                    hops=req.graph_hops,
                    as_of=normalized_as_of,
                    uri_prefix=req.uri_prefix,
                    filters=req.filters,
                    limit=candidate_cap,
                )
            return seeds, expanded_neighbors

        try:
            seed_items, neighbors = await asyncio.wait_for(_search(), timeout=timeout_s)
        except (TimeoutError, httpx.TimeoutException):
            selected_slots, _, used, _ = assemble_recall_with_slots(
                profile, raw_slots, [], budget
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.warning(
                "Recall timed out after %.2fms (timeout_ms=%d) for space=%s subject=%s; "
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
                used_tokens_estimate=used,
                truncated_count=0,
                latency_ms=latency_ms,
                degraded=True,
                graph_expanded_count=0,
                reranked=False,
            )

        if neighbors:
            scored: dict[str, tuple[float, MemoryItem]] = {}
            for rank, item in enumerate(seed_items, start=1):
                scored[item.id] = (1.0 / (60.0 + rank), item)
            for rank, (neighbor_item, hop_dist, weight) in enumerate(neighbors, start=1):
                hop_factor = 0.65 if hop_dist == 1 else 0.35
                n_score = (hop_factor * float(weight)) / (60.0 + rank)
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

        non_rerank_limit = (
            req.top_k + min(len(neighbors), req.top_k) if req.graph_hops > 0 else req.top_k
        )
        reranked = False
        degraded = False
        candidates: list[MemoryItem]
        if use_rerank and active_reranker is not None and fused_items:
            rerank_pool = fused_items[:candidate_cap]
            rerank_cfg = getattr(active_reranker, "cfg", self.cfg)
            rerank_timeout_s = float(
                getattr(rerank_cfg, "rerank_timeout_s", self.cfg.rerank_timeout_s)
            )
            try:
                ranked = await asyncio.wait_for(
                    active_reranker.rerank(
                        req.query,
                        [m.text for m in rerank_pool],
                        top_n=req.top_k,
                    ),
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

        seed_id_set = {m.id for m in seed_items}
        selected_slots, selected_items, used, truncated = assemble_recall_with_slots(
            profile, raw_slots, candidates, budget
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
            used_tokens_estimate=used,
            truncated_count=truncated,
            latency_ms=latency_ms,
            degraded=degraded,
            graph_expanded_count=graph_expanded_count,
            reranked=reranked,
        )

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
        return GraphQueryResponse(
            space_id=space_id,
            hops=hops,
            entities=entities,
            links=links,
            nodes=[GraphNodeSummary.from_memory_item(m) for m in items],
        )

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

    async def list_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri: str = "mem://",
        as_of: datetime | None = None,
    ) -> list[UriNode]:
        normalized = self.projector.normalize_uri(uri)
        query_prefix = (
            normalized
            if (normalized == "mem://" or normalized.endswith("/"))
            else f"{normalized}/"
        )
        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        items = await self.repo.list_by_uri(
            ctx, space_id, query_prefix, as_of=normalized_as_of
        )
        slots = await self.repo.list_slots(ctx, space_id, as_of=normalized_as_of)
        target_subject = self._resolve_profile_target(space_id, normalized, ctx)
        profile = (
            await self.repo.get_profile(ctx, space_id, target_subject)
            if target_subject is not None
            else None
        )
        return self.projector.list_uri_children(
            normalized, items, profile=profile, slots=slots
        )

    async def browse_uri(
        self,
        ctx: RequestContext,
        space_id: str,
        uri: str,
        tier: UriTier = UriTier.L1,
        as_of: datetime | None = None,
    ) -> str:
        normalized = self.projector.normalize_uri(uri)
        if self.projector.is_profile_uri(normalized):
            target_subject = self._resolve_profile_target(space_id, normalized, ctx) or ctx.user_id
            profile = await self.repo.get_profile(ctx, space_id, target_subject)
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

        normalized_as_of = _normalize_utc(as_of) if as_of is not None else None
        items = await self.repo.list_by_uri(
            ctx, space_id, query_prefix, as_of=normalized_as_of
        )
        scoped_items = self.projector.filter_items_for_uri(query_prefix, items)
        all_slots = await self.repo.list_slots(ctx, space_id, as_of=normalized_as_of)
        scoped_slots = self.projector.filter_slots_for_uri(query_prefix, all_slots)
        provenance_map: dict[str, list[MemorySource]] | None = None
        if effective_tier == UriTier.L2 and scoped_items:
            provenance_map = {}
            for item in scoped_items:
                provenance_map[item.id] = await self.repo.get_provenance(ctx, item.id)

        return self.projector.render_uri_view(
            normalized,
            scoped_items,
            effective_tier,
            provenance_map=provenance_map,
            slots=scoped_slots,
        )

    async def _sync_space_workspace_unlocked(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> None:
        active_items = await self.repo.list_active_memories_for_subject(
            ctx, space_id, subject_id, limit=500
        )
        current_profile = await self.repo.get_profile(ctx, space_id, subject_id)
        active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject_id)
        self.projector.sync_personal_workspace(
            current_profile, active_items, subject_id, space_id, slots=active_slots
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
            active_items = await self.repo.list_active_memories_for_subject(
                ctx, space_id, subject_id, limit=500
            )
            active_slots = await self.repo.list_slots(ctx, space_id, subject_id=subject_id)
            synced_paths = self.projector.sync_personal_workspace(
                saved_profile, active_items, subject_id, space_id, slots=active_slots
            )
            return MdSyncResponse(
                profile=saved_profile,
                source_id=saved_src.id,
                pii_redacted=any_redacted,
                matched_rules=matched_rules,
                synced_files=[str(p) for p in synced_paths],
            )

    async def erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        space_rec = await self.repo.get_space(ctx, space_id) if space_id is not None else None
        space_row = (
            {"kind": space_rec.kind.value, "owner_id": space_rec.owner_id}
            if space_rec is not None
            else None
        )
        if not eval_subject_erase_access(ctx, space_id, subject_id, space_row):
            return await self.repo.cascade_erase_subject(ctx, space_id, subject_id)

        should_erase_md = (
            ctx.user_id == subject_id
            and self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and (space_id is None or _is_canonical_personal_space(space_id, subject_id))
        )
        if should_erase_md:
            self.projector._safe_personal_dir(subject_id)

        async def _erase_all() -> dict[str, int]:
            has_personal_in_tenant = False
            if should_erase_md:
                candidates = (
                    (space_id,)
                    if space_id is not None
                    else (f"personal:{subject_id}", "personal")
                )
                for sp_id in candidates:
                    sp = await self.repo.get_space(ctx, sp_id)
                    if sp is not None:
                        if sp.kind == SpaceKind.PERSONAL and sp.owner_id == subject_id:
                            has_personal_in_tenant = True
                            break
                        continue
                    if (
                        await self.repo.get_profile(ctx, sp_id, subject_id) is not None
                        or bool(await self.repo.list_by_uri(ctx, sp_id, "mem://"))
                        or bool(await self.repo.list_slots(ctx, sp_id, subject_id=subject_id))
                    ):
                        has_personal_in_tenant = True
                        break

            counts = await self.repo.cascade_erase_subject(ctx, space_id, subject_id)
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
                )
                > 0
            ):
                has_personal_in_tenant = True

            counts["md_files"] = (
                self.projector.erase_personal_projection(subject_id)
                if (should_erase_md and has_personal_in_tenant)
                else 0
            )
            return counts

        return await self.worker.erase_subject_guarded(
            ctx.tenant_id,
            space_id,
            subject_id,
            _erase_all,
        )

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
        self.projector.sync_personal_workspace(
            current_profile, active_items, subject, space_id
        )
        self.projector.sync_personal_slots(subject, space_id, active_slots)

    async def update_space_config(
        self,
        ctx: RequestContext,
        space_id: str,
        req: SpaceConfigUpdateRequest,
    ) -> SpaceRecord:
        """Update space-level review policy config (enforcing owner/admin/ADMIN-ACL)."""
        patch: dict[str, Any] = {}
        if req.review_policy is not None:
            patch["review_policy"] = req.review_policy.value
        if req.review_require_self_approval is not None:
            patch["review_require_self_approval"] = bool(req.review_require_self_approval)
        if not patch:
            raise InvalidInputError("At least one space config field must be provided")
        return await self.repo.update_space_config(ctx, space_id, patch)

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
            embeddings = await self.router.embed([guarded_text])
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
            memory_id = f"mem_{uuid.uuid4().hex[:12]}"
            uri_path = str(rev.payload.get("uri_path") or rev.uri_path or "")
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
                layer=MemoryLayer.L1_FACT,
                fact_type=fact_type,
                text=guarded_text,
                summary_l0=str(rev.payload.get("summary_l0") or guarded_text[:80]),
                content_hash=str(rev.payload.get("content_hash") or _fact_md5(guarded_text)),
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
                await self._refresh_personal_projection_if_needed(ctx, space_id, rev.subject_id)
            return decided
