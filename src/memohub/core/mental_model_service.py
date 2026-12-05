"""Zero-LLM standing Mental Models / Pages with strict visibility-bucket isolation."""

from __future__ import annotations

import logging
import uuid

from memohub.core.cache_lock import HotCacheBackend, compute_caller_cache_scope
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.exceptions import WriteBlockedError
from memohub.models import (
    MemoryItem,
    MemoryStatus,
    MentalModelCreateRequest,
    MentalModelRecord,
    RecallFilters,
    RequestContext,
    Visibility,
    normalize_mental_model_slug,
    utc_now,
)
from memohub.storage.base import (
    StorageRepository,
    build_mental_model_uri,
    compute_entity_owner_scope,
)

logger = logging.getLogger(__name__)


def _render_mental_model_markdown(
    *,
    title: str,
    topic_query: str,
    visibility: Visibility,
    items: list[MemoryItem],
    refreshed_iso: str,
    guard: WriteGuard,
) -> str:
    """Deterministically render a structured Markdown topic page with zero LLM calls."""
    lines: list[str] = [
        f"# {title}",
        "",
        f"> Topic: `{topic_query}` · Visibility: `{visibility.value}` · "
        f"Evidence: {len(items)} · Refreshed: {refreshed_iso}",
        "",
        "## Standing Summary",
    ]
    if not items:
        lines.append("- (暂无同可见性桶授权证据)")
    else:
        for item in items:
            raw_line = item.text.strip().replace("\n", " ")
            try:
                safe_line = guard.inspect_and_redact(raw_line).sanitized_text.strip()
            except WriteBlockedError:
                continue
            if not safe_line:
                continue
            lines.append(
                f"- **[{item.layer.value}/{item.fact_type.value}]** {safe_line} (`{item.id}`)"
            )
    return "\n".join(lines) + "\n"


class MentalModelService:
    """Manages zero-LLM standing topic pages strictly scoped to a single visibility bucket."""

    def __init__(
        self,
        repo: StorageRepository,
        router: ModelRouter,
        guard: WriteGuard,
        *,
        cache: HotCacheBackend | None = None,
    ) -> None:
        self.repo = repo
        self.router = router
        self.guard = guard
        self.cache = cache

    async def _collect_same_bucket_evidence(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        topic_query: str,
        visibility: Visibility,
        owner_scope: str,
        uri_prefix: str | None,
        top_k: int,
    ) -> list[MemoryItem]:
        """Gather active memories strictly inside a single (visibility, owner_scope) bucket.

        Anti-private-laundering invariant: a TEAM or RESTRICTED mental model NEVER reads
        PRIVATE or AGENT memories at either the SQL filter layer or post-filter layer.
        """
        candidates: list[MemoryItem] = []
        try:
            q_vec = (await self.router.embed([topic_query]))[0]
            candidates = await self.repo.hybrid_search(
                ctx,
                space_id,
                topic_query,
                q_vec,
                top_k=max(1, min(int(top_k), 50)),
                uri_prefix=uri_prefix,
                filters=RecallFilters(visibilities=[visibility]),
            )
        except Exception:
            logger.warning(
                "MentalModel embedding search fell back to URI bucket scan for space=%s",
                space_id,
            )

        if not candidates:
            listed = await self.repo.list_by_uri(ctx, space_id, uri_prefix or "mem://")
            tokens = [tok for tok in topic_query.lower().split() if len(tok) >= 2]
            for m in listed:
                if m.visibility != visibility:
                    continue
                if not tokens or any(tok in m.text.lower() for tok in tokens):
                    candidates.append(m)
            candidates = candidates[: max(1, min(int(top_k), 50))]

        now = utc_now()
        strict_items: list[MemoryItem] = []
        seen_ids: set[str] = set()
        for item in candidates:
            if item.id in seen_ids:
                continue
            if item.status != MemoryStatus.ACTIVE:
                continue
            if item.valid_to is not None and item.valid_to <= now:
                continue
            if Visibility(item.visibility) != visibility:
                continue
            item_scope = compute_entity_owner_scope(
                Visibility(item.visibility),
                user_id=item.user_id,
                agent_id=item.agent_id,
                uri_path=item.uri_path,
            )
            if item_scope != owner_scope:
                continue
            seen_ids.add(item.id)
            strict_items.append(item)
        return strict_items

    async def create_or_update(
        self,
        ctx: RequestContext,
        space_id: str,
        req: MentalModelCreateRequest,
    ) -> MentalModelRecord:
        slug = normalize_mental_model_slug(req.slug)
        vis = Visibility(req.visibility)
        uri_path = build_mental_model_uri(
            space_id,
            vis,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            uri_prefix=req.uri_prefix,
            slug=slug,
        )
        owner_scope = compute_entity_owner_scope(
            vis,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            uri_path=uri_path,
        )
        items = await self._collect_same_bucket_evidence(
            ctx,
            space_id,
            topic_query=req.topic_query,
            visibility=vis,
            owner_scope=owner_scope,
            uri_prefix=req.uri_prefix,
            top_k=req.top_k,
        )
        now = utc_now()
        summary_md = _render_mental_model_markdown(
            title=req.title.strip(),
            topic_query=req.topic_query.strip(),
            visibility=vis,
            items=items,
            refreshed_iso=now.isoformat(),
            guard=self.guard,
        )
        record = MentalModelRecord(
            id=f"mm_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            slug=slug,
            title=req.title.strip(),
            topic_query=req.topic_query.strip(),
            visibility=vis,
            owner_scope=owner_scope,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            uri_path=uri_path,
            summary_md=summary_md,
            source_memory_ids=[m.id for m in items],
            evidence_count=len(items),
            refreshed_at=now,
            created_at=now,
            updated_at=now,
        )
        saved = await self.repo.upsert_mental_model(ctx, record)
        if self.cache is not None:
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
            caller_scope = compute_caller_cache_scope(ctx)
            await self.cache.set_mental_model(
                ctx.tenant_id, space_id, caller_scope, slug, saved.model_dump(mode="json")
            )
        return saved

    async def get(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> MentalModelRecord | None:
        """Zero-LLM millisecond read backed by caller-scope-isolated cache + SQL 4-tier ACL."""
        clean_slug = normalize_mental_model_slug(slug)
        caller_scope = compute_caller_cache_scope(ctx)
        cache_slug = f"{clean_slug}:{visibility.value}" if visibility is not None else clean_slug
        if self.cache is not None:
            cached = await self.cache.get_mental_model(
                ctx.tenant_id, space_id, caller_scope, cache_slug
            )
            if isinstance(cached, dict):
                rec = MentalModelRecord.model_validate(cached)
                rec.cache_hit = True
                return rec
        found = await self.repo.get_mental_model(ctx, space_id, clean_slug, visibility=visibility)
        if found is None:
            return None
        if self.cache is not None:
            await self.cache.set_mental_model(
                ctx.tenant_id, space_id, caller_scope, cache_slug, found.model_dump(mode="json")
            )
        found.cache_hit = False
        return found

    async def list_models(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MentalModelRecord]:
        return await self.repo.list_mental_models(
            ctx, space_id, visibility=visibility, limit=limit, offset=offset
        )

    async def refresh(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
        top_k: int = 12,
    ) -> MentalModelRecord | None:
        clean_slug = normalize_mental_model_slug(slug)
        existing = await self.repo.get_mental_model(
            ctx, space_id, clean_slug, visibility=visibility
        )
        if existing is None:
            return None
        uri_prefix = (
            existing.owner_scope.removeprefix("uri:")
            if existing.visibility == Visibility.RESTRICTED
            and existing.owner_scope.startswith("uri:")
            else None
        )
        items = await self._collect_same_bucket_evidence(
            ctx,
            space_id,
            topic_query=existing.topic_query,
            visibility=existing.visibility,
            owner_scope=existing.owner_scope,
            uri_prefix=uri_prefix,
            top_k=top_k,
        )
        now = utc_now()
        summary_md = _render_mental_model_markdown(
            title=existing.title,
            topic_query=existing.topic_query,
            visibility=existing.visibility,
            items=items,
            refreshed_iso=now.isoformat(),
            guard=self.guard,
        )
        updated_rec = existing.model_copy(
            update={
                "summary_md": summary_md,
                "source_memory_ids": [m.id for m in items],
                "evidence_count": len(items),
                "refreshed_at": now,
                "updated_at": now,
            }
        )
        saved = await self.repo.upsert_mental_model(ctx, updated_rec)
        if self.cache is not None:
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
        return saved

    async def delete(
        self,
        ctx: RequestContext,
        space_id: str,
        slug: str,
        *,
        visibility: Visibility | None = None,
    ) -> bool:
        clean_slug = normalize_mental_model_slug(slug)
        deleted = await self.repo.delete_mental_model(
            ctx, space_id, clean_slug, visibility=visibility
        )
        if deleted and self.cache is not None:
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)
        return deleted

    async def refresh_bucket_models(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        visibility: Visibility,
        owner_scope: str,
    ) -> int:
        """Incrementally refresh all existing mental models belonging to a single bucket."""
        models = await self.repo.list_mental_models(ctx, space_id, visibility=visibility)
        refreshed = 0
        for mm in models:
            if mm.owner_scope != owner_scope:
                continue
            try:
                updated = await self.refresh(ctx, space_id, mm.slug, visibility=visibility)
                if updated is not None:
                    refreshed += 1
            except PermissionError:
                continue
        return refreshed
