"""Visibility-bucketed Dream consolidation worker with concurrency and erasure barriers."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from memohub.config import Settings
from memohub.core.buffer_worker import ExtractionBufferWorker, _fact_md5
from memohub.core.cache_lock import DistributedLockBackend
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.quota_cost import capture_model_usage
from memohub.core.uri_projector import UriProjector, _is_canonical_personal_space
from memohub.exceptions import QuotaExceededError, WriteBlockedError
from memohub.models import (
    DreamBucketSummary,
    DreamRequest,
    DreamResponse,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryStatus,
    RequestContext,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    SpaceKind,
    UsageOperation,
    Visibility,
    utc_now,
)
from memohub.storage.base import (
    StorageRepository,
    build_observation_uri,
    compute_bucket_fingerprint,
    compute_decay_weight,
    compute_entity_owner_scope,
)

logger = logging.getLogger(__name__)

_DEDUP_STRIP_RE = re.compile(r"[\s\W_]+")


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _normalize_dedup_key(item: MemoryItem) -> str:
    """Normalize L1 fact text preserving CJK and alphanumerics for same-bucket dedup."""
    normalized = _DEDUP_STRIP_RE.sub("", item.text.casefold())
    if normalized:
        return normalized
    return f"\x00raw:{item.id}"


class DreamWorker:
    """Same-visibility-bucket L1 dedup, decay refresh, and L2_observation consolidation engine."""

    def __init__(
        self,
        cfg: Settings,
        repo: StorageRepository,
        router: ModelRouter,
        guard: WriteGuard,
        projector: UriProjector,
        buffer_worker: ExtractionBufferWorker,
        *,
        system_ctx: RequestContext | None = None,
        lock: DistributedLockBackend | None = None,
        usage_recorder: Callable[..., Awaitable[None]] | None = None,
        quota_enforcer: Callable[[str], Awaitable[None]] | None = None,
        mental_model_service: Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.router = router
        self.guard = guard
        self.projector = projector
        self.buffer_worker = buffer_worker
        self.lock = lock
        self._usage_recorder = usage_recorder
        self._quota_enforcer = quota_enforcer
        self._mental_model_service = mental_model_service
        self._system_ctx = system_ctx or RequestContext(
            tenant_id="local",
            user_id="owner",
            agent_id="dream-worker",
            roles=["owner"] if cfg.mode == "personal" else ["admin"],
        )
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    async def start(self) -> None:
        """Start optional background Dream scheduler only when dream_interval_s > 0."""
        if self.cfg.dream_interval_s <= 0.0:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._background_loop(),
            name="memohub-dream-scheduler",
        )

    async def stop(self) -> None:
        """Cleanly cancel and await the background Dream scheduler if running."""
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._stop_event = None

    async def _background_loop(self) -> None:
        while True:
            stop_event = self._stop_event
            if stop_event is None or stop_event.is_set():
                return
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.cfg.dream_interval_s,
                )
                return
            except TimeoutError:
                pass
            if stop_event.is_set():
                return
            try:
                await self._run_background_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background Dream consolidation tick failed")

    async def _run_background_tick(self) -> None:
        spaces = await self.repo.list_active_spaces_for_dream(self._system_ctx)
        for space in spaces:
            if self._stop_event is not None and self._stop_event.is_set():
                return
            try:
                if self._quota_enforcer is not None:
                    await self._quota_enforcer(self._system_ctx.tenant_id)
                await self.run_space(self._system_ctx, space.id)
            except asyncio.CancelledError:
                raise
            except QuotaExceededError as exc:
                logger.warning(
                    "Background Dream consolidation deferred by tenant quota (%s) for "
                    "tenant=%s space=%s",
                    exc.dimension,
                    self._system_ctx.tenant_id,
                    space.id,
                )
            except Exception:
                logger.exception(
                    "Background Dream consolidation failed for tenant=%s space=%s",
                    self._system_ctx.tenant_id,
                    space.id,
                )

    async def _sync_personal_md_after_dream(
        self,
        ctx: RequestContext,
        space_id: str,
        *,
        captured_epochs: dict[str, tuple[int, int]],
        sync_observations: bool,
        sync_workspace: bool,
    ) -> None:
        if not (
            self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and _is_canonical_personal_space(space_id, ctx.user_id)
        ):
            return
        async with self.buffer_worker.subject_sync_guard(ctx.tenant_id, space_id, ctx.user_id):
            if self.buffer_worker.has_subject_epoch_changed(
                ctx.tenant_id, space_id, captured_epochs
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
            if sync_workspace:
                active_items = await self.repo.list_active_memories_for_subject(
                    ctx, space_id, ctx.user_id, limit=500
                )
                current_profile = await self.repo.get_profile(ctx, space_id, ctx.user_id)
                active_slots = await self.repo.list_slots(ctx, space_id, subject_id=ctx.user_id)
                self.projector.sync_personal_workspace(
                    current_profile, active_items, ctx.user_id, space_id, slots=active_slots
                )
            if sync_observations:
                all_active = await self.repo.list_by_uri(ctx, space_id, "mem://")
                active_obs = [
                    m
                    for m in all_active
                    if m.layer == MemoryLayer.L2_OBSERVATION
                    and m.status == MemoryStatus.ACTIVE
                    and m.valid_to is None
                    and m.user_id == ctx.user_id
                ]
                self.projector.sync_personal_observations_md(space_id, ctx.user_id, active_obs)

    async def run_space(
        self,
        ctx: RequestContext,
        space_id: str,
        req: DreamRequest | None = None,
    ) -> DreamResponse:
        """Run same-visibility-bucket dedup, decay refresh, and L2_observation consolidation."""
        if self.lock is not None:
            async with self.lock.acquire(f"dream:{ctx.tenant_id}:{space_id}"):
                return await self._run_space_locked(ctx, space_id, req)
        return await self._run_space_locked(ctx, space_id, req)

    async def _run_space_locked(
        self,
        ctx: RequestContext,
        space_id: str,
        req: DreamRequest | None = None,
    ) -> DreamResponse:
        t0 = time.perf_counter()
        effective_req = req or DreamRequest()
        dry_run = bool(effective_req.dry_run)
        min_facts = (
            effective_req.min_facts
            if effective_req.min_facts is not None
            else self.cfg.dream_min_facts
        )
        now = utc_now()
        space_user_epochs = self.buffer_worker.capture_subject_epochs(
            ctx.tenant_id, space_id, (ctx.user_id,)
        )

        l1_items = await self.repo.list_active_l1_for_dream(
            ctx,
            space_id,
            visibility=effective_req.visibility,
        )
        if not l1_items:
            return DreamResponse(
                space_id=space_id,
                dry_run=dry_run,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        buckets_map: dict[
            tuple[Visibility, str, Literal["observation", "procedure"]], list[MemoryItem]
        ] = defaultdict(list)
        for item in l1_items:
            if item.layer != MemoryLayer.L1_FACT:
                continue
            vis = Visibility(item.visibility)
            owner_scope = compute_entity_owner_scope(
                vis,
                user_id=item.user_id,
                agent_id=item.agent_id,
                uri_path=item.uri_path,
            )
            track: Literal["observation", "procedure"] = (
                "procedure" if item.fact_type == FactType.PROCEDURE else "observation"
            )
            buckets_map[(vis, owner_scope, track)].append(item)

        existing_space_items = await self.repo.list_by_uri(ctx, space_id, "mem://")
        existing_observations = [
            m
            for m in existing_space_items
            if m.layer == MemoryLayer.L2_OBSERVATION
            and m.status == MemoryStatus.ACTIVE
            and (m.valid_to is None or m.valid_to > now)
        ]

        buckets_scanned = 0
        deduped_facts = 0
        decay_updated = 0
        observations_created = 0
        observations_corroborated = 0
        observations_refined = 0
        observations_corrected = 0
        procedures_evolved = 0
        mental_models_refreshed = 0
        skipped_buckets = 0
        aborted_buckets = 0
        bucket_summaries: list[DreamBucketSummary] = []

        try:
            _consolidate_params = inspect.signature(self.router.consolidate).parameters
            _router_accepts_track = "track" in _consolidate_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _consolidate_params.values()
            )
        except (TypeError, ValueError):
            _router_accepts_track = False

        for vis, owner_scope, track in sorted(
            buckets_map, key=lambda k: (k[0].value, k[1], k[2])
        ):
            bucket_items = buckets_map[(vis, owner_scope, track)]
            buckets_scanned += 1
            bucket_subjects = {m.user_id for m in bucket_items if m.user_id}
            epochs = self.buffer_worker.capture_subject_epochs(
                ctx.tenant_id, space_id, bucket_subjects
            )

            # 1. Same-bucket normalized redundant L1 deduplication / merge
            dedup_groups: dict[str, list[MemoryItem]] = defaultdict(list)
            for item in bucket_items:
                dedup_groups[_normalize_dedup_key(item)].append(item)

            surviving: list[MemoryItem] = []
            bucket_deduped = 0
            for group in dedup_groups.values():
                if len(group) == 1:
                    surviving.append(group[0])
                    continue
                ordered_group = sorted(
                    group,
                    key=lambda m: (
                        float(m.confidence),
                        int(m.proof_count),
                        _ensure_utc(m.recorded_at),
                        m.id,
                    ),
                    reverse=True,
                )
                survivor = ordered_group[0]
                duplicates = ordered_group[1:]
                if dry_run:
                    bucket_deduped += len(duplicates)
                    surviving.append(survivor)
                    continue

                for dup in duplicates:
                    invalidated = await self.repo.invalidate_memory(
                        ctx,
                        dup.id,
                        valid_to=now,
                        reason="dream_merged_duplicate",
                    )
                    if not invalidated:
                        continue
                    bucket_deduped += 1
                    dup_sources = [sid for sid in dup.source_ids if sid]
                    reinforced = await self.repo.reinforce_memory(ctx, survivor.id, dup_sources)
                    if reinforced is not None:
                        survivor = reinforced
                    await self.repo.upsert_memory_link(
                        ctx,
                        MemoryLink(
                            tenant_id=ctx.tenant_id,
                            space_id=space_id,
                            from_memory_id=survivor.id,
                            to_memory_id=dup.id,
                            link_type=LinkType.SUPERSEDES,
                            entity_id="",
                            weight=1.0,
                            created_at=now,
                        ),
                    )
                surviving.append(survivor)

            deduped_facts += bucket_deduped

            # 2. Deterministic exponential time-decay weight refresh (does NOT bump version)
            changed_weights: dict[str, float] = {}
            for item in surviving:
                new_weight = compute_decay_weight(
                    item.recorded_at,
                    now=now,
                    half_life_days=self.cfg.dream_decay_half_life_days,
                )
                raw_existing: Any = item.attrs.get("decay_weight")
                existing_weight = (
                    float(raw_existing)
                    if isinstance(raw_existing, (int, float))
                    and not isinstance(raw_existing, bool)
                    else None
                )
                if existing_weight is None or abs(existing_weight - new_weight) > 1e-9:
                    changed_weights[item.id] = new_weight

            if changed_weights:
                if dry_run:
                    bucket_decay_updated = len(changed_weights)
                else:
                    bucket_decay_updated = await self.repo.update_memory_decay_weights(
                        ctx, space_id, changed_weights
                    )
            else:
                bucket_decay_updated = 0
            decay_updated += bucket_decay_updated

            # 3. Threshold & fingerprint idempotency checks
            if len(surviving) < min_facts:
                skipped_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="skipped_below_threshold",
                    )
                )
                continue

            fingerprint = compute_bucket_fingerprint(surviving)
            existing_bucket_obs = [
                obs
                for obs in existing_observations
                if obs.visibility == vis
                and obs.attrs.get("bucket_scope") == owner_scope
                and (
                    obs.attrs.get("track")
                    or ("procedure" if obs.fact_type == FactType.PROCEDURE else "observation")
                )
                == track
            ]
            has_other_track_obs = any(
                obs.visibility == vis
                and obs.attrs.get("bucket_scope") == owner_scope
                and obs not in existing_bucket_obs
                for obs in existing_observations
            )
            matched_existing = next(
                (
                    obs
                    for obs in existing_bucket_obs
                    if obs.attrs.get("consolidation_fingerprint") == fingerprint
                ),
                None,
            )
            if matched_existing is not None:
                skipped_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=matched_existing.id,
                        status="skipped_idempotent",
                    )
                )
                continue

            if dry_run:
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="dry_run",
                    )
                )
                continue

            # Pre-LLM erasure barrier
            if self.buffer_worker.has_subject_epoch_changed(ctx.tenant_id, space_id, epochs):
                aborted_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="aborted_erasure",
                    )
                )
                continue

            # 4. Same-bucket LLM synthesis with 1..N facts + [O1]..[OK] obs + 4 actions + WriteGuard
            ordered_surviving = sorted(
                surviving,
                key=lambda m: (_ensure_utc(m.recorded_at), m.id),
            )
            surviving_by_id = {item.id: item for item in ordered_surviving}
            surviving_ids = set(surviving_by_id.keys())
            continuity_obs: list[MemoryItem] = []
            continuity_parent_ids: set[str] = set()
            for obs in existing_bucket_obs:
                raw_pids = obs.attrs.get("parent_memory_ids")
                if not isinstance(raw_pids, list) or not raw_pids:
                    continue
                obs_pids = [pid for pid in raw_pids if isinstance(pid, str) and pid]
                if obs_pids and set(obs_pids).issubset(surviving_ids):
                    continuity_obs.append(obs)
                    continuity_parent_ids.update(obs_pids)

            idx_map: dict[int, MemoryItem] = {
                idx: item for idx, item in enumerate(ordered_surviving, start=1)
            }
            indexed_facts = [(idx, item.text) for idx, item in idx_map.items()]
            existing_obs_texts = [obs.text for obs in continuity_obs if obs.text.strip()]
            t_cons = time.perf_counter()
            with capture_model_usage() as cons_captured:
                if _router_accepts_track:
                    res = await self.router.consolidate(
                        indexed_facts,
                        existing_observations=existing_obs_texts or None,
                        track=track,
                    )
                else:
                    res = await self.router.consolidate(
                        indexed_facts,
                        existing_observations=existing_obs_texts or None,
                    )
            cons_latency_ms = (time.perf_counter() - t_cons) * 1000.0
            if self._usage_recorder is not None:
                facts_prompt = "\n".join(text for _, text in indexed_facts)
                obs_prompt = "\n".join(existing_obs_texts)
                fallback_prompt = (
                    f"{facts_prompt}\n{obs_prompt}" if obs_prompt else facts_prompt
                )
                await self._usage_recorder(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.CONSOLIDATE,
                    captured=list(cons_captured),
                    default_model=getattr(self.router, "model_name", "") or self.cfg.llm_model,
                    fallback_prompt=fallback_prompt,
                    fallback_completion=res.model_dump_json(warnings="none", fallback=str),
                    latency_ms=cons_latency_ms,
                )

            selected: (
                tuple[
                    str,
                    str,
                    list[MemoryItem],
                    float,
                    Literal["create", "corroborate", "refine", "correct"],
                    MemoryItem | None,
                ]
                | None
            ) = None
            for cand in res.observations:
                raw_text = cand.text.strip()
                if not raw_text:
                    continue
                try:
                    guarded_text = self.guard.inspect_and_redact(raw_text)
                except WriteBlockedError:
                    logger.warning(
                        "Dropping Dream observation blocked by WriteGuard "
                        "(space=%s bucket=%s/%s)",
                        space_id,
                        vis.value,
                        owner_scope,
                    )
                    continue
                if guarded_text.trust_level == "untrusted":
                    continue
                sanitized_text = guarded_text.sanitized_text.strip()
                if not sanitized_text:
                    continue

                raw_summary = cand.summary_l0.strip()
                if raw_summary:
                    try:
                        guarded_summary = self.guard.inspect_and_redact(raw_summary)
                    except WriteBlockedError:
                        logger.warning(
                            "Dropping Dream observation with blocked summary_l0 "
                            "(space=%s bucket=%s/%s)",
                            space_id,
                            vis.value,
                            owner_scope,
                        )
                        continue
                    if guarded_summary.trust_level == "untrusted":
                        continue
                    sanitized_summary = guarded_summary.sanitized_text.strip() or sanitized_text[
                        :80
                    ]
                else:
                    sanitized_summary = sanitized_text[:80]

                valid_parents: list[MemoryItem] = []
                seen_parent_ids: set[str] = set()
                for raw_idx in cand.parent_indices:
                    if (
                        isinstance(raw_idx, int)
                        and not isinstance(raw_idx, bool)
                        and raw_idx in idx_map
                    ):
                        parent_item = idx_map[raw_idx]
                        if parent_item.id not in seen_parent_ids:
                            seen_parent_ids.add(parent_item.id)
                            valid_parents.append(parent_item)
                parents = valid_parents if len(valid_parents) >= 2 else list(ordered_surviving)
                if existing_obs_texts and continuity_parent_ids:
                    included_ids = {p.id for p in parents}
                    for pid in sorted(continuity_parent_ids):
                        if pid not in included_ids and pid in surviving_by_id:
                            parents.append(surviving_by_id[pid])
                            included_ids.add(pid)

                confidence = (
                    max(0.0, min(1.0, float(cand.confidence)))
                    if not isinstance(cand.confidence, bool)
                    else 0.85
                )
                raw_act = getattr(cand, "action", "create")
                action: Literal["create", "corroborate", "refine", "correct"] = (
                    raw_act
                    if raw_act in {"create", "corroborate", "refine", "correct"}
                    else "create"
                )
                target_obs: MemoryItem | None = None
                target_idx = getattr(cand, "target_observation_index", None)
                if (
                    isinstance(target_idx, int)
                    and not isinstance(target_idx, bool)
                    and 1 <= target_idx <= len(continuity_obs)
                ):
                    target_obs = continuity_obs[target_idx - 1]
                elif action in {"corroborate", "refine", "correct"} and len(continuity_obs) == 1:
                    target_obs = continuity_obs[0]
                if action in {"corroborate", "refine", "correct"} and target_obs is None:
                    action = "create"
                selected = (
                    sanitized_text,
                    sanitized_summary,
                    parents,
                    confidence,
                    action,
                    target_obs,
                )
                break

            if selected is None:
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="no_output",
                    )
                )
                continue

            sanitized_text, sanitized_summary, parents, confidence, action, target_obs = selected

            # Post-LLM, Pre-Commit Erasure-Epoch Barrier
            if self.buffer_worker.has_subject_epoch_changed(ctx.tenant_id, space_id, epochs):
                aborted_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        action=action,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="aborted_erasure",
                    )
                )
                continue

            obs_fact_type = FactType.PROCEDURE if track == "procedure" else FactType.WORLD
            expected_parent_versions = {p.id: int(p.version) for p in parents}
            sorted_parent_ids = sorted(expected_parent_versions.keys())

            # Action 1: CORROBORATE existing L2 observation in-place (zero redundant re-embed)
            if action == "corroborate" and target_obs is not None:
                prev_pids = target_obs.attrs.get("parent_memory_ids") or []
                merged_pids = sorted(
                    {*(str(x) for x in prev_pids if isinstance(x, str)), *sorted_parent_ids}
                )
                updated = await self.repo.update_memory_attrs_and_text(
                    ctx,
                    target_obs.id,
                    attrs_patch={
                        "consolidation_fingerprint": fingerprint,
                        "parent_memory_ids": merged_pids,
                        "evolution_action": "corroborate",
                        "track": track,
                    },
                    proof_count=max(int(target_obs.proof_count) + 1, len(merged_pids)),
                    confidence=min(1.0, max(float(target_obs.confidence), confidence) + 0.03),
                    reason="dream_corroborate",
                    actor_id=ctx.user_id,
                )
                if updated is not None:
                    observations_corroborated += 1
                    if track == "procedure":
                        procedures_evolved += 1
                    bucket_summaries.append(
                        DreamBucketSummary(
                            visibility=vis,
                            owner_scope=owner_scope,
                            track=track,
                            action="corroborate",
                            active_l1_count=len(surviving),
                            deduped_count=bucket_deduped,
                            decay_updated_count=bucket_decay_updated,
                            observation_id=updated.id,
                            status="corroborated",
                        )
                    )
                    if self._mental_model_service is not None:
                        mental_models_refreshed += (
                            await self._mental_model_service.refresh_bucket_models(
                                ctx, space_id, visibility=vis, owner_scope=owner_scope
                            )
                        )
                    continue

            # Embed synthesized text for REFINE / CORRECT / CREATE
            t_emb = time.perf_counter()
            with capture_model_usage() as emb_captured:
                vec = (await self.router.embed([sanitized_text]))[0]
            emb_latency_ms = (time.perf_counter() - t_emb) * 1000.0
            if self._usage_recorder is not None:
                await self._usage_recorder(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.EMBED,
                    captured=list(emb_captured),
                    default_model=self.cfg.embedding_model,
                    fallback_prompt=sanitized_text,
                    latency_ms=emb_latency_ms,
                )

            if self.buffer_worker.has_subject_epoch_changed(ctx.tenant_id, space_id, epochs):
                aborted_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        action=action,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="aborted_erasure",
                    )
                )
                continue

            # Action 2: REFINE existing L2 observation in-place with updated text & embedding
            if action == "refine" and target_obs is not None:
                refined = await self.repo.update_memory_attrs_and_text(
                    ctx,
                    target_obs.id,
                    text=sanitized_text,
                    summary_l0=sanitized_summary,
                    embedding=vec,
                    attrs_patch={
                        "consolidation_fingerprint": fingerprint,
                        "parent_memory_ids": sorted_parent_ids,
                        "evolution_action": "refine",
                        "track": track,
                    },
                    proof_count=len(parents),
                    confidence=confidence,
                    reason="dream_refine",
                    actor_id=ctx.user_id,
                )
                if refined is not None:
                    commit_now = utc_now()
                    for p in parents:
                        await self.repo.upsert_memory_link(
                            ctx,
                            MemoryLink(
                                tenant_id=ctx.tenant_id,
                                space_id=space_id,
                                from_memory_id=refined.id,
                                to_memory_id=p.id,
                                link_type=LinkType.EXTENDS,
                                entity_id="",
                                weight=confidence,
                                created_at=commit_now,
                            ),
                        )
                    observations_refined += 1
                    if track == "procedure":
                        procedures_evolved += 1
                    bucket_summaries.append(
                        DreamBucketSummary(
                            visibility=vis,
                            owner_scope=owner_scope,
                            track=track,
                            action="refine",
                            active_l1_count=len(surviving),
                            deduped_count=bucket_deduped,
                            decay_updated_count=bucket_decay_updated,
                            observation_id=refined.id,
                            status="refined",
                        )
                    )
                    if self._mental_model_service is not None:
                        mental_models_refreshed += (
                            await self._mental_model_service.refresh_bucket_models(
                                ctx, space_id, visibility=vis, owner_scope=owner_scope
                            )
                        )
                    continue

            # Low-confidence CREATE/CORRECT on non-private bucket routes into review_queue
            if confidence < 0.70 and vis != Visibility.PRIVATE:
                obs_id = f"obs_{uuid.uuid4().hex[:12]}"
                obs_user_id = ctx.user_id
                obs_agent_id = (
                    ordered_surviving[0].agent_id if vis == Visibility.AGENT else ctx.agent_id
                )
                obs_uri = build_observation_uri(
                    space_id,
                    vis,
                    user_id=obs_user_id,
                    agent_id=obs_agent_id,
                    uri_path=ordered_surviving[0].uri_path,
                    obs_id=obs_id,
                )
                rev_item = ReviewItem(
                    id=f"revq_{uuid.uuid4().hex[:12]}",
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    subject_id=obs_user_id,
                    kind=ReviewKind.MEMORY_ITEM,
                    status=ReviewStatus.PENDING,
                    visibility=vis,
                    uri_path=obs_uri,
                    target_key=_fact_md5(sanitized_text),
                    payload={
                        "text": sanitized_text,
                        "summary_l0": sanitized_summary,
                        "fact_type": obs_fact_type.value,
                        "layer": MemoryLayer.L2_OBSERVATION.value,
                        "uri_path": obs_uri,
                        "content_hash": _fact_md5(sanitized_text),
                        "confidence": confidence,
                        "parent_memory_ids": sorted_parent_ids,
                        "track": track,
                        "evolution_action": action,
                        "inference_kind": "dream_low_confidence",
                    },
                    submitted_by=ctx.user_id,
                    submitted_agent_id=obs_agent_id,
                    created_at=utc_now(),
                )
                created_rev = await self.repo.create_review(ctx, rev_item)
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        action=action,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        review_id=created_rev.id,
                        status="queued_for_review",
                    )
                )
                continue

            # Action 3 & 4: CORRECT or CREATE new L2_observation
            obs_id = f"obs_{uuid.uuid4().hex[:12]}"
            obs_user_id = (
                ordered_surviving[0].user_id if vis == Visibility.PRIVATE else ctx.user_id
            )
            obs_agent_id = (
                ordered_surviving[0].agent_id if vis == Visibility.AGENT else ctx.agent_id
            )
            obs_uri = build_observation_uri(
                space_id,
                vis,
                user_id=obs_user_id,
                agent_id=obs_agent_id,
                uri_path=ordered_surviving[0].uri_path,
                obs_id=obs_id,
            )
            parent_source_pairs = [
                (p.id, sid) for p in parents for sid in p.source_ids if sid
            ]
            unique_source_ids = list(dict.fromkeys(sid for _, sid in parent_source_pairs))
            commit_now = utc_now()
            obs_item = MemoryItem(
                id=obs_id,
                tenant_id=ctx.tenant_id,
                space_id=space_id,
                user_id=obs_user_id,
                agent_id=obs_agent_id,
                visibility=vis,
                uri_path=obs_uri,
                layer=MemoryLayer.L2_OBSERVATION,
                fact_type=obs_fact_type,
                text=sanitized_text,
                summary_l0=sanitized_summary,
                content_hash=_fact_md5(sanitized_text),
                attrs={
                    "bucket_scope": owner_scope,
                    "consolidation_fingerprint": fingerprint,
                    "parent_memory_ids": sorted_parent_ids,
                    "decay_weight": 1.0,
                    "track": track,
                    "evolution_action": action,
                },
                valid_from=commit_now,
                recorded_at=commit_now,
                mentioned_at=max(_ensure_utc(p.mentioned_at) for p in parents),
                confidence=confidence,
                proof_count=len(parents),
                status=MemoryStatus.ACTIVE,
                source_ids=unique_source_ids,
                extractor_model=getattr(self.router, "model_name", self.cfg.llm_model),
                prompt_version=self.cfg.prompt_version,
                version=1,
            )

            use_bulk_supersede = (
                action == "create" and track == "observation" and not has_other_track_obs
            )
            committed = await self.repo.commit_dream_observation(
                ctx,
                obs_item,
                vec,
                bucket_scope=owner_scope,
                expected_parent_versions=expected_parent_versions,
                parent_source_pairs=parent_source_pairs,
                supersede_existing_in_bucket=use_bulk_supersede,
            )
            if committed is None:
                aborted_buckets += 1
                bucket_summaries.append(
                    DreamBucketSummary(
                        visibility=vis,
                        owner_scope=owner_scope,
                        track=track,
                        action=action,
                        active_l1_count=len(surviving),
                        deduped_count=bucket_deduped,
                        decay_updated_count=bucket_decay_updated,
                        observation_id=None,
                        status="aborted_conflict",
                    )
                )
                continue

            if action == "correct" and target_obs is not None:
                await self.repo.invalidate_memory(
                    ctx,
                    target_obs.id,
                    valid_to=commit_now,
                    reason="dream_corrected",
                )
                await self.repo.upsert_memory_link(
                    ctx,
                    MemoryLink(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        from_memory_id=committed.id,
                        to_memory_id=target_obs.id,
                        link_type=LinkType.SUPERSEDES,
                        entity_id="",
                        weight=1.0,
                        created_at=commit_now,
                    ),
                )
                observations_corrected += 1
            elif not use_bulk_supersede:
                for old_same_track in existing_bucket_obs:
                    if old_same_track.id != committed.id:
                        await self.repo.invalidate_memory(
                            ctx,
                            old_same_track.id,
                            valid_to=commit_now,
                            reason="dream_superseded_same_track",
                        )

            for p in parents:
                await self.repo.upsert_memory_link(
                    ctx,
                    MemoryLink(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        from_memory_id=committed.id,
                        to_memory_id=p.id,
                        link_type=LinkType.DERIVES,
                        entity_id="",
                        weight=confidence,
                        created_at=commit_now,
                    ),
                )

            observations_created += 1
            if track == "procedure":
                procedures_evolved += 1
            bucket_summaries.append(
                DreamBucketSummary(
                    visibility=vis,
                    owner_scope=owner_scope,
                    track=track,
                    action=action,
                    active_l1_count=len(surviving),
                    deduped_count=bucket_deduped,
                    decay_updated_count=bucket_decay_updated,
                    observation_id=committed.id,
                    status="corrected" if action == "correct" else "consolidated",
                )
            )
            if self._mental_model_service is not None:
                mental_models_refreshed += await self._mental_model_service.refresh_bucket_models(
                    ctx, space_id, visibility=vis, owner_scope=owner_scope
                )
            merged_epochs = {**space_user_epochs, **epochs}
            if not self.buffer_worker.has_subject_epoch_changed(
                ctx.tenant_id, space_id, merged_epochs
            ):
                await self._sync_personal_md_after_dream(
                    ctx,
                    space_id,
                    captured_epochs=merged_epochs,
                    sync_observations=True,
                    sync_workspace=(bucket_deduped > 0),
                )

        if (
            not dry_run
            and deduped_facts > 0
            and observations_created == 0
            and self.cfg.mode == "personal"
            and self.projector.enable_local_md
            and _is_canonical_personal_space(space_id, ctx.user_id)
        ):
            if not self.buffer_worker.has_subject_epoch_changed(
                ctx.tenant_id, space_id, space_user_epochs
            ):
                await self._sync_personal_md_after_dream(
                    ctx,
                    space_id,
                    captured_epochs=space_user_epochs,
                    sync_observations=False,
                    sync_workspace=True,
                )

        return DreamResponse(
            space_id=space_id,
            dry_run=dry_run,
            buckets_scanned=buckets_scanned,
            deduped_facts=deduped_facts,
            decay_updated=decay_updated,
            observations_created=observations_created,
            observations_corroborated=observations_corroborated,
            observations_refined=observations_refined,
            observations_corrected=observations_corrected,
            procedures_evolved=procedures_evolved,
            mental_models_refreshed=mental_models_refreshed,
            skipped_buckets=skipped_buckets,
            aborted_buckets=aborted_buckets,
            buckets=bucket_summaries,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
