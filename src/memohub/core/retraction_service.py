"""Single-source invalidation retraction cascade and local L2_observation recalculation."""

from __future__ import annotations

import logging
from typing import Any

from memohub.core.cache_lock import HotCacheBackend
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.exceptions import WriteBlockedError
from memohub.models import MemoryItem, MemoryStatus, RequestContext, utc_now
from memohub.storage.base import StorageRepository, compute_bucket_fingerprint

logger = logging.getLogger(__name__)


class RetractionService:
    """Propagates single-memory invalidation into L2_observations with zero stale residue."""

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

    async def find_affected_observations(
        self, ctx: RequestContext, space_id: str, memory_ids: list[str]
    ) -> list[MemoryItem]:
        """Return deduplicated active L2_observations depending on any memory in memory_ids."""
        seen: set[str] = set()
        affected: list[MemoryItem] = []
        for mid in memory_ids:
            for obs in await self.repo.find_observations_by_parent_memory(ctx, space_id, mid):
                if obs.id not in seen:
                    seen.add(obs.id)
                    affected.append(obs)
        return affected

    async def cascade_after_invalidation(
        self,
        ctx: RequestContext,
        space_id: str,
        invalidated_memory_id: str,
    ) -> tuple[list[str], list[str]]:
        """Cascade retraction into L2_observations referencing invalidated_memory_id.

        Returns ``(retracted_observation_ids, recalculated_observation_ids)``.
        """
        observations = await self.repo.find_observations_by_parent_memory(
            ctx, space_id, invalidated_memory_id
        )
        if not observations:
            return [], []

        now = utc_now()
        retracted_ids: list[str] = []
        recalculated_ids: list[str] = []

        for obs in observations:
            raw_pids = obs.attrs.get("parent_memory_ids")
            parent_ids = (
                [str(pid) for pid in raw_pids if isinstance(pid, str) and pid]
                if isinstance(raw_pids, list)
                else []
            )
            surviving_parents: list[MemoryItem] = []
            for pid in parent_ids:
                if pid == invalidated_memory_id:
                    continue
                parent = await self.repo.get_memory(ctx, pid)
                if parent is None:
                    continue
                if parent.status != MemoryStatus.ACTIVE:
                    continue
                if parent.valid_to is not None and parent.valid_to <= now:
                    continue
                surviving_parents.append(parent)

            if not surviving_parents:
                did_inv = await self.repo.invalidate_memory(
                    ctx,
                    obs.id,
                    valid_to=now,
                    reason=f"retracted_parent:{invalidated_memory_id}",
                )
                if did_inv:
                    retracted_ids.append(obs.id)
                continue

            new_text, new_summary = await self._recalculate_text(surviving_parents)
            new_vec: list[float] | None = None
            try:
                vecs = await self.router.embed([new_text])
                if vecs:
                    new_vec = vecs[0]
            except Exception:
                logger.warning(
                    "Embedding failed during retraction recalculation for obs=%s; keeping old vec",
                    obs.id,
                )

            existing_retracted = obs.attrs.get("retracted_parent_ids")
            prev_retracted = (
                [str(x) for x in existing_retracted if isinstance(x, str)]
                if isinstance(existing_retracted, list)
                else []
            )
            retracted_history = sorted(set(prev_retracted) | {invalidated_memory_id})
            attrs_patch: dict[str, Any] = {
                "parent_memory_ids": sorted(p.id for p in surviving_parents),
                "consolidation_fingerprint": compute_bucket_fingerprint(surviving_parents),
                "retracted_parent_ids": retracted_history,
            }
            updated = await self.repo.update_memory_attrs_and_text(
                ctx,
                obs.id,
                text=new_text,
                summary_l0=new_summary,
                embedding=new_vec,
                attrs_patch=attrs_patch,
                proof_count=len(surviving_parents),
                reason=f"retraction_recalculated:{invalidated_memory_id}",
                actor_id=ctx.user_id,
                remove_parent_memory_id=invalidated_memory_id,
            )
            if updated is not None:
                recalculated_ids.append(updated.id)

        if self.cache is not None and (retracted_ids or recalculated_ids):
            await self.cache.invalidate_space_mental_models(ctx.tenant_id, space_id)

        return retracted_ids, recalculated_ids

    async def _recalculate_text(self, surviving_parents: list[MemoryItem]) -> tuple[str, str]:
        """Synthesize a clean grounded observation text solely from surviving active parents."""
        candidate_text = ""
        candidate_summary = ""
        if len(surviving_parents) >= 2 and hasattr(self.router, "consolidate"):
            indexed = [(i, p.text) for i, p in enumerate(surviving_parents, start=1)]
            try:
                res = await self.router.consolidate(indexed)
                if res.observations and res.observations[0].text.strip():
                    candidate_text = res.observations[0].text.strip()
                    candidate_summary = res.observations[0].summary_l0.strip()
            except Exception:
                logger.warning(
                    "Consolidate fallback to deterministic join during retraction recalculation"
                )

        if not candidate_text:
            parts = [p.text.strip() for p in surviving_parents if p.text.strip()]
            candidate_text = "；".join(parts)

        try:
            guarded = self.guard.inspect_and_redact(candidate_text)
            sanitized = guarded.sanitized_text.strip() or candidate_text
        except WriteBlockedError:
            sanitized = "；".join(
                (p.summary_l0 or p.text[:80]).strip() for p in surviving_parents
            )

        summary = candidate_summary or sanitized[:80]
        try:
            guarded_sum = self.guard.inspect_and_redact(summary).sanitized_text.strip()
            summary = guarded_sum or sanitized[:80]
        except WriteBlockedError:
            summary = sanitized[:80]
        return sanitized, summary
