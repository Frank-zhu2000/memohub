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
from memohub.core.buffer_worker import ExtractionBufferWorker, merge_profile_entries
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.recall_assembler import assemble_recall_with_slots
from memohub.core.slot_service import (
    _validate_subject_id,
    adapt_business_event,
    infer_slot_value_type,
    validate_slot_key,
    validate_slot_value,
    verify_webhook_signature,
)
from memohub.core.uri_projector import UriProjector, _is_canonical_personal_space
from memohub.exceptions import InvalidInputError, WriteBlockedError
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    BusinessEventKind,
    BusinessEventRequest,
    BusinessEventResponse,
    ExtractStatus,
    MdSyncResponse,
    MemoryItem,
    MemoryRevision,
    MemorySlot,
    MemorySource,
    ProfileUpdateRequest,
    RecallRequest,
    RecallResponse,
    RequestContext,
    RetainRequest,
    RetainResponse,
    SlotInvalidateRequest,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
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
    eval_subject_erase_access,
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
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.guard = guard
        self.router = router
        self.projector = projector
        self.worker = ExtractionBufferWorker(cfg, repo, router, projector)

    async def start(self) -> None:
        """Start background extraction worker lifecycle."""
        await self.worker.start()

    async def stop(self) -> None:
        """Gracefully stop background extraction worker and drain pending buffers."""
        await self.worker.stop()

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
            )

        timeout_s = max(self.cfg.recall_timeout_ms, 1) / 1000.0

        async def _search() -> list[MemoryItem]:
            query_vec = (await self.router.embed([req.query]))[0]
            return await self.repo.hybrid_search(
                ctx=ctx,
                space_id=space_id,
                query=req.query,
                query_embedding=query_vec,
                as_of=normalized_as_of,
                uri_prefix=req.uri_prefix,
                top_k=req.top_k,
                filters=req.filters,
            )

        try:
            raw_items = await asyncio.wait_for(_search(), timeout=timeout_s)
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
            )

        selected_slots, selected_items, used, truncated = assemble_recall_with_slots(
            profile, raw_slots, raw_items, budget
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RecallResponse(
            profile=profile,
            slots=selected_slots,
            items=selected_items,
            used_tokens_estimate=used,
            truncated_count=truncated,
            latency_ms=latency_ms,
            degraded=False,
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
