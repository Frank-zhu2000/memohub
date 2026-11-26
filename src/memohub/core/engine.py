"""MemoHubEngine: orchestrates retain (202 async), fast-path profile, hybrid recall & erasure."""

import hashlib
import uuid
from datetime import datetime

from memohub.config import Settings
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    MemoryItem,
    MemorySource,
    RecallRequest,
    RecallResponse,
    RequestContext,
    RetainRequest,
    RetainResponse,
    UriTier,
    UserProfile,
)
from memohub.storage.base import StorageRepository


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

    async def retain(
        self, ctx: RequestContext, space_id: str, req: RetainRequest
    ) -> RetainResponse:
        guarded = self.guard.inspect_and_redact(req.content)
        content_hash = hashlib.md5(guarded.sanitized_text.encode("utf-8")).hexdigest()
        source = MemorySource(
            id=f"src_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            kind=req.kind,
            content=guarded.sanitized_text,
            content_hash=content_hash,
            pii_redacted=guarded.redacted,
        )
        await self.repo.save_source(ctx, source)

        # MVP skeleton: immediate L1 placeholder; Week 1 replaces with async buffer worker
        subject = req.subject_id or ctx.user_id
        uri_path = req.uri_hint or f"mem://personal/{subject}/memories/experiences/{source.id}.md"
        embedding = (await self.router.embed([guarded.sanitized_text]))[0]
        item = MemoryItem(
            id=f"mem_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            user_id=subject,
            agent_id=ctx.agent_id,
            visibility=req.visibility,
            uri_path=uri_path,
            text=guarded.sanitized_text,
            summary_l0=guarded.sanitized_text[:80],
            source_ids=[source.id],
        )
        await self.repo.upsert_memory(ctx, item, embedding)

        return RetainResponse(
            operation_id=f"op_{uuid.uuid4().hex[:12]}",
            source_id=source.id,
            status="accepted",
            pii_redacted=guarded.redacted,
        )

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

    async def recall(
        self, ctx: RequestContext, space_id: str, req: RecallRequest
    ) -> RecallResponse:
        subject = req.subject_id or ctx.user_id
        profile = await self.get_profile(ctx, space_id, subject) if req.include_profile else None
        query_vec = (await self.router.embed([req.query]))[0]
        items = await self.repo.hybrid_search(
            ctx=ctx,
            space_id=space_id,
            query=req.query,
            query_embedding=query_vec,
            as_of=req.as_of,
            uri_prefix=req.uri_prefix,
            top_k=req.top_k,
        )
        est_tokens = sum(max(1, len(m.text) // 2) for m in items)
        return RecallResponse(profile=profile, items=items, used_tokens_estimate=est_tokens)

    async def browse_uri(
        self, ctx: RequestContext, space_id: str, uri: str, tier: UriTier = UriTier.L1
    ) -> str:
        items = await self.repo.list_by_uri(ctx, space_id, uri)
        return self.projector.render_uri_view(uri, items, tier)

    async def invalidate(
        self, ctx: RequestContext, memory_id: str, valid_to: datetime, reason: str = ""
    ) -> bool:
        return await self.repo.invalidate_memory(ctx, memory_id, valid_to, reason)

    async def erase_subject(
        self, ctx: RequestContext, space_id: str | None, subject_id: str
    ) -> dict[str, int]:
        return await self.repo.cascade_erase_subject(ctx, space_id, subject_id)
