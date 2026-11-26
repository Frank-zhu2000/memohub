"""MemoHubEngine: orchestrates retain (202 async), buffer flush, fast-path profile & recall."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from datetime import UTC, datetime

import httpx

from memohub.config import Settings
from memohub.core.buffer_worker import ExtractionBufferWorker, merge_profile_entries
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.recall_assembler import assemble_recall_budget, estimate_profile_tokens
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    ExtractStatus,
    MemoryItem,
    MemoryRevision,
    MemorySource,
    ProfileUpdateRequest,
    RecallRequest,
    RecallResponse,
    RequestContext,
    RetainRequest,
    RetainResponse,
    SpaceKind,
    SpaceRecord,
    UriNode,
    UriTier,
    UserProfile,
    Visibility,
    utc_now,
)
from memohub.storage.base import StorageRepository

logger = logging.getLogger(__name__)


def _infer_space_defaults(space_id: str) -> tuple[SpaceKind, Visibility]:
    if space_id.startswith("team:"):
        return SpaceKind.TEAM, Visibility.TEAM
    if space_id.startswith("project:"):
        return SpaceKind.PROJECT, Visibility.TEAM
    if space_id.startswith("infra:"):
        return SpaceKind.INFRA, Visibility.TEAM
    return SpaceKind.PERSONAL, Visibility.PRIVATE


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

    def _guard_profile_entries(self, raw_entries: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in raw_entries:
            text = raw.strip()
            if not text:
                continue
            guarded = self.guard.inspect_and_redact(text)
            if guarded.trust_level == "untrusted":
                continue
            sanitized = guarded.sanitized_text.strip()
            if sanitized and sanitized not in seen:
                seen.add(sanitized)
                cleaned.append(sanitized)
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
        if self.cfg.mode == "personal" and is_personal:
            self.projector.sync_personal_profile_md(saved)
        return saved

    async def recall(
        self, ctx: RequestContext, space_id: str, req: RecallRequest
    ) -> RecallResponse:
        t0 = time.perf_counter()
        subject = req.subject_id or ctx.user_id
        profile = await self.get_profile(ctx, space_id, subject) if req.include_profile else None
        budget = (
            req.budget_tokens if req.budget_tokens > 0 else self.cfg.default_recall_budget_tokens
        )
        timeout_s = max(self.cfg.recall_timeout_ms, 1) / 1000.0

        async def _search() -> list[MemoryItem]:
            query_vec = (await self.router.embed([req.query]))[0]
            return await self.repo.hybrid_search(
                ctx=ctx,
                space_id=space_id,
                query=req.query,
                query_embedding=query_vec,
                as_of=req.as_of,
                uri_prefix=req.uri_prefix,
                top_k=req.top_k,
                filters=req.filters,
            )

        try:
            raw_items = await asyncio.wait_for(_search(), timeout=timeout_s)
        except (TimeoutError, httpx.TimeoutException):
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.warning(
                "Recall timed out after %.2fms (timeout_ms=%d) for space=%s subject=%s; "
                "returning degraded profile-only response",
                latency_ms,
                self.cfg.recall_timeout_ms,
                space_id,
                subject,
            )
            return RecallResponse(
                profile=profile,
                items=[],
                used_tokens_estimate=estimate_profile_tokens(profile),
                truncated_count=0,
                latency_ms=latency_ms,
                degraded=True,
            )

        selected, used, truncated = assemble_recall_budget(profile, raw_items, budget)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RecallResponse(
            profile=profile,
            items=selected,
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
        items = await self.repo.list_by_uri(ctx, space_id, query_prefix, as_of=as_of)
        target_subject = self._resolve_profile_target(space_id, normalized, ctx)
        profile = (
            await self.repo.get_profile(ctx, space_id, target_subject)
            if target_subject is not None
            else None
        )
        return self.projector.list_uri_children(normalized, items, profile=profile)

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

        items = await self.repo.list_by_uri(ctx, space_id, query_prefix, as_of=as_of)
        scoped_items = self.projector.filter_items_for_uri(query_prefix, items)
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
        )

    async def invalidate(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        return await self.repo.invalidate_memory(ctx, memory_id, valid_to, reason)

    async def erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        if ctx.user_id != subject_id and "admin" not in ctx.roles:
            return await self.repo.cascade_erase_subject(ctx, space_id, subject_id)
        return await self.worker.erase_subject_guarded(
            ctx.tenant_id,
            space_id,
            subject_id,
            lambda: self.repo.cascade_erase_subject(ctx, space_id, subject_id),
        )
