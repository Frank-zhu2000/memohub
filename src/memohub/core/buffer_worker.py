"""DB-backed Per-User Buffer worker: batch extraction, MD5 dedup, UUID->int guard & bi-temporal."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from memohub.config import Settings
from memohub.core.cache_lock import DistributedLockBackend, HotCacheBackend
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.quota_cost import capture_model_usage
from memohub.core.slot_service import validate_slot_value
from memohub.core.uri_projector import UriProjector, _is_canonical_personal_space
from memohub.exceptions import InvalidInputError, QuotaExceededError, WriteBlockedError
from memohub.models import (
    EntityAliasRecord,
    EntityRecord,
    ExtractedFact,
    ExtractStatus,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    RequestContext,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    SlotProposal,
    SpaceKind,
    UsageOperation,
    UserProfile,
    Visibility,
    normalize_tags,
    utc_now,
)
from memohub.storage.base import (
    StorageRepository,
    build_ref_uri,
    compute_entity_owner_scope,
    effective_review_policy,
    normalize_entity_name,
    normalize_restricted_uri_bucket,
    requires_review,
)

logger = logging.getLogger(__name__)

_BufferKey = tuple[str, str, str]

_VISIBILITY_STRICTNESS: dict[Visibility, int] = {
    Visibility.PRIVATE: 4,
    Visibility.AGENT: 3,
    Visibility.RESTRICTED: 2,
    Visibility.TEAM: 1,
}


def _fact_md5(text: str) -> str:
    """Canonicalize fact text and compute its MD5 digest for L1 deduplication."""
    canonical = re.sub(r"\s+", " ", text.strip().lower())
    return hashlib.md5(canonical.encode("utf-8")).hexdigest()


def _collapse_preview_line(line: str, max_chars: int) -> str:
    compact = re.sub(r"\s+", " ", line).strip()
    if len(compact) <= max_chars:
        return compact
    if max_chars <= 3:
        return compact[:max_chars]
    return compact[: max_chars - 3].rstrip() + "..."


def _is_offload_source(source: MemorySource, threshold_chars: int) -> bool:
    """Return True when an L0 source must be symbolically offloaded instead of LLM-extracted."""
    return (
        source.kind.strip().lower() == "tool_log"
        or bool(source.metadata.get("offloaded"))
        or len(source.content) > threshold_chars
    )


def _build_offload_summary(source: MemorySource) -> tuple[str, str]:
    """Deterministically build a compact <=360-char index summary and <=120-char L0 abstract."""
    text = source.content or ""
    all_lines = text.splitlines()
    line_count = len(all_lines)
    char_count = len(text)
    non_empty = [re.sub(r"\s+", " ", ln).strip() for ln in all_lines if ln.strip()]
    kind_label = (source.kind or "tool_log").strip() or "tool_log"

    header = f"[offloaded:{kind_label}] {line_count} lines, {char_count} chars (ref={source.id})"
    if not non_empty:
        compact = f"{header}."
        return compact[:360], compact[:120]

    first_preview = _collapse_preview_line(non_empty[0], 108)
    if len(non_empty) == 1:
        compact = f"{header} | preview: {first_preview}"
    else:
        last_preview = _collapse_preview_line(non_empty[-1], 108)
        compact = f"{header} | head: {first_preview} | tail: {last_preview}"

    if len(compact) > 360:
        compact = compact[:357].rstrip() + "..."

    l0 = (
        f"[{kind_label}] {line_count} lines, {char_count} chars: "
        f"{_collapse_preview_line(non_empty[0], 64)}"
    )
    if len(l0) > 120:
        l0 = l0[:117].rstrip() + "..."
    return compact, l0


@dataclass(frozen=True)
class _PreparedOffload:
    source: MemorySource
    visibility: Visibility
    user_id: str
    agent_id: str
    ref_uri: str
    compact_summary: str
    summary_l0: str
    content_hash: str
    route_to_review: bool
    existing_match: MemoryItem | None


def extract_bounded_entities(
    raw_entities: list[Any],
    guard: WriteGuard,
    *,
    max_entities: int = 8,
) -> list[tuple[str, str]]:
    """Sanitize entity strings via WriteGuard, normalize, deduplicate, and bound to max 8."""
    bounded: list[tuple[str, str]] = []
    seen_canonical: set[str] = set()
    for raw in raw_entities:
        if not isinstance(raw, str):
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            guarded = guard.inspect_and_redact(stripped)
        except WriteBlockedError:
            continue
        if guarded.trust_level == "untrusted":
            continue
        display = guarded.sanitized_text.strip()
        if not display:
            continue
        canonical = normalize_entity_name(display)
        if not canonical or canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        bounded.append((display, canonical))
        if len(bounded) >= max_entities:
            break
    return bounded


def _extract_bounded_entities(
    fact: ExtractedFact, guard: WriteGuard
) -> list[tuple[str, str]]:
    """Sanitize, normalize, deduplicate, and cap extracted entities on a fact to 8."""
    return extract_bounded_entities(fact.entities, guard, max_entities=8)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _strictest_visibility(sources: list[MemorySource]) -> Visibility:
    return max((s.visibility for s in sources), key=lambda v: _VISIBILITY_STRICTNESS[v])


def _router_accepts_kwarg(router: Any, kwarg_name: str) -> bool:
    try:
        params = inspect.signature(router.extract_facts_and_profile).parameters
    except (TypeError, ValueError):
        return False
    if kwarg_name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _router_accepts_existing_slots(router: Any) -> bool:
    return _router_accepts_kwarg(router, "existing_slots")


def _slot_values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return json.dumps(left, sort_keys=True, ensure_ascii=False) == json.dumps(
        right, sort_keys=True, ensure_ascii=False
    )


def _actor_context_for_source(
    source: MemorySource, fallback_ctx: RequestContext
) -> RequestContext:
    meta = source.metadata or {}
    if "actor_user_id" not in meta and "actor_roles" not in meta:
        return fallback_ctx
    raw_user = meta.get("actor_user_id")
    user_id = raw_user if isinstance(raw_user, str) and raw_user else fallback_ctx.user_id
    raw_roles = meta.get("actor_roles")
    roles = (
        [str(r) for r in raw_roles]
        if isinstance(raw_roles, list)
        else list(fallback_ctx.roles)
    )
    agent_id = source.agent_id or fallback_ctx.agent_id
    return RequestContext(
        tenant_id=source.tenant_id or fallback_ctx.tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        roles=roles,
    )


def _partition_sources_by_actor(
    sources: list[MemorySource], fallback_ctx: RequestContext
) -> list[tuple[RequestContext, list[MemorySource]]]:
    runs: list[tuple[tuple[str, str, tuple[str, ...]], RequestContext, list[MemorySource]]] = []
    for src in sources:
        actor_ctx = _actor_context_for_source(src, fallback_ctx)
        actor_key = (
            actor_ctx.user_id,
            actor_ctx.agent_id,
            tuple(sorted(actor_ctx.roles)),
        )
        if runs and runs[-1][0] == actor_key:
            runs[-1][2].append(src)
        else:
            runs.append((actor_key, actor_ctx, [src]))
    return [(actor_ctx, group) for _, actor_ctx, group in runs]


def _build_uri(
    space_id: str,
    subject_id: str,
    fact: ExtractedFact,
    memory_id: str,
    sources: list[MemorySource],
) -> str:
    for src in reversed(sources):
        if src.uri_hint and src.uri_hint.strip():
            hint = src.uri_hint.strip()
            return hint if hint.startswith("mem://") else f"mem://{hint.lstrip('/')}"
    subpath = fact.uri_subpath.strip().strip("/") or "experiences"
    if space_id == "personal" or space_id.startswith("personal:"):
        return f"mem://personal/{subject_id}/memories/{subpath}/{memory_id}.md"
    space_slug = space_id.split(":", 1)[1] if ":" in space_id else space_id
    space_slug = space_slug.strip("/") or "default"
    return f"mem://team/{space_slug}/{subpath}/{memory_id}.md"


def merge_profile_entries(
    existing: list[str], incoming: list[str], max_items: int = 50
) -> list[str]:
    """Deduplicate and merge incoming profile bullets onto existing entries."""
    cleaned_incoming = [s.strip() for s in incoming if s and s.strip()]
    incoming_set = set(cleaned_incoming)
    merged: list[str] = []
    seen: set[str] = set()
    for raw in existing:
        item = raw.strip()
        if item and item not in incoming_set and item not in seen:
            seen.add(item)
            merged.append(item)
    for item in cleaned_incoming:
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return merged[-max_items:]


class ExtractionBufferWorker:
    """Aggregates pending L0 sources per subject, deduplicates, and resolves bi-temporal facts."""

    def __init__(
        self,
        cfg: Settings,
        repo: StorageRepository,
        router: ModelRouter,
        projector: UriProjector,
        guard: WriteGuard | None = None,
        cache: HotCacheBackend | None = None,
        lock: DistributedLockBackend | None = None,
        provenance_loader: Callable[[RequestContext, str], Awaitable[list[MemorySource]]]
        | None = None,
        *,
        usage_recorder: Callable[..., Awaitable[None]] | None = None,
        quota_enforcer: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.router = router
        self.projector = projector
        self.guard = guard or WriteGuard(block_prompt_injection=cfg.block_prompt_injection)
        self.cache = cache
        self.lock = lock
        self._provenance_loader = provenance_loader or repo.get_provenance
        self._usage_recorder = usage_recorder
        self._quota_enforcer = quota_enforcer
        self._locks: dict[_BufferKey, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
        self._erase_op_locks: dict[
            tuple[str, str], tuple[asyncio.AbstractEventLoop, asyncio.Lock]
        ] = {}
        self._pending_counts: dict[_BufferKey, int] = {}
        self._contexts: dict[_BufferKey, RequestContext] = {}
        self._idle_timers: dict[
            _BufferKey, tuple[asyncio.AbstractEventLoop, asyncio.TimerHandle]
        ] = {}
        self._queued_keys: set[_BufferKey] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._subject_erasure_epochs: dict[tuple[str, str], int] = {}
        self._space_erasure_epochs: dict[_BufferKey, int] = {}
        self._erasing_barriers: dict[tuple[str, str], asyncio.Event] = {}
        self._space_erasing_barriers: dict[_BufferKey, asyncio.Event] = {}
        self._stopped = False

    def _lock_for(self, key: _BufferKey) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        entry = self._locks.get(key)
        if entry is None or entry[0] is not loop or entry[0].is_closed():
            lock = asyncio.Lock()
            self._locks[key] = (loop, lock)
            return lock
        return entry[1]

    def _erase_lock_for(self, tenant_id: str, subject_id: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        sub_key = (tenant_id, subject_id)
        entry = self._erase_op_locks.get(sub_key)
        if entry is None or entry[0] is not loop or entry[0].is_closed():
            lock = asyncio.Lock()
            self._erase_op_locks[sub_key] = (loop, lock)
            return lock
        return entry[1]

    def _current_epoch(self, tenant_id: str, space_id: str, subject_id: str) -> tuple[int, int]:
        return (
            self._subject_erasure_epochs.get((tenant_id, subject_id), 0),
            self._space_erasure_epochs.get((tenant_id, space_id, subject_id), 0),
        )

    def capture_subject_epochs(
        self,
        tenant_id: str,
        space_id: str,
        subject_ids: Iterable[str],
    ) -> dict[str, tuple[int, int]]:
        """Capture read-only per-subject erasure epochs for Dream concurrency barriers."""
        return {
            sid: self._current_epoch(tenant_id, space_id, sid)
            for sid in sorted({s for s in subject_ids if s})
        }

    def has_subject_epoch_changed(
        self,
        tenant_id: str,
        space_id: str,
        captured: dict[str, tuple[int, int]],
    ) -> bool:
        """Return True if any captured subject was erased or is currently being erased."""
        for sid, epoch in captured.items():
            if self._current_epoch(tenant_id, space_id, sid) != epoch:
                return True
            sub_barrier = self._erasing_barriers.get((tenant_id, sid))
            if sub_barrier is not None and not sub_barrier.is_set():
                return True
            spc_barrier = self._space_erasing_barriers.get((tenant_id, space_id, sid))
            if spc_barrier is not None and not spc_barrier.is_set():
                return True
        return False

    def _bump_erasure_epoch(
        self, tenant_id: str, space_id: str | None, subject_id: str
    ) -> None:
        if space_id is None:
            sub_key = (tenant_id, subject_id)
            self._subject_erasure_epochs[sub_key] = (
                self._subject_erasure_epochs.get(sub_key, 0) + 1
            )
        else:
            spc_key = (tenant_id, space_id, subject_id)
            self._space_erasure_epochs[spc_key] = (
                self._space_erasure_epochs.get(spc_key, 0) + 1
            )

    async def _wait_for_erasure_barrier(
        self, tenant_id: str, space_id: str, subject_id: str
    ) -> None:
        while True:
            barrier = self._erasing_barriers.get((tenant_id, subject_id))
            if barrier is None or barrier.is_set():
                barrier = self._space_erasing_barriers.get((tenant_id, space_id, subject_id))
            if barrier is None or barrier.is_set():
                return
            await barrier.wait()

    def _matching_keys(
        self, tenant_id: str, space_id: str | None, subject_id: str
    ) -> list[_BufferKey]:
        all_keys = (
            set(self._locks)
            | set(self._contexts)
            | set(self._pending_counts)
            | set(self._idle_timers)
            | set(self._queued_keys)
        )
        return sorted(
            key
            for key in all_keys
            if key[0] == tenant_id
            and key[2] == subject_id
            and (space_id is None or key[1] == space_id)
        )

    def _cancel_idle_timer(self, key: _BufferKey) -> None:
        entry = self._idle_timers.pop(key, None)
        if entry is None:
            return
        timer_loop, handle = entry
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is timer_loop:
            handle.cancel()
        elif not timer_loop.is_closed():
            timer_loop.call_soon_threadsafe(handle.cancel)

    def _on_idle_timer(self, ctx: RequestContext, space_id: str, subject_id: str) -> None:
        key = (ctx.tenant_id, space_id, subject_id)
        self._idle_timers.pop(key, None)
        if not self._stopped:
            self._schedule_flush(ctx, space_id, subject_id)

    def _schedule_flush(self, ctx: RequestContext, space_id: str, subject_id: str) -> None:
        if self._stopped:
            return
        key = (ctx.tenant_id, space_id, subject_id)
        if key in self._queued_keys:
            return
        self._queued_keys.add(key)
        task = asyncio.create_task(self._run_background_flush(ctx, space_id, subject_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_background_flush(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> None:
        try:
            if self._quota_enforcer is not None:
                await self._quota_enforcer(ctx.tenant_id)
            await self.flush_subject(ctx, space_id, subject_id)
        except QuotaExceededError as exc:
            key = (ctx.tenant_id, space_id, subject_id)
            self._queued_keys.discard(key)
            logger.warning(
                "Background buffer flush deferred by tenant quota (%s) for "
                "tenant=%s space=%s subject=%s",
                exc.dimension,
                ctx.tenant_id,
                space_id,
                subject_id,
            )
        except Exception:
            logger.exception(
                "Background buffer flush failed for tenant=%s space=%s subject=%s",
                ctx.tenant_id,
                space_id,
                subject_id,
            )

    async def start(self) -> None:
        """Mark worker active and ready to schedule background flushes."""
        self._stopped = False

    async def stop(self) -> None:
        """Cancel idle timers, wait for in-flight tasks, and flush remaining buffered keys."""
        self._stopped = True
        for key in list(self._idle_timers):
            self._cancel_idle_timer(key)
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        for key, ctx in list(self._contexts.items()):
            if self._pending_counts.get(key, 0) > 0:
                _, space_id, subject_id = key
                try:
                    if self._quota_enforcer is not None:
                        await self._quota_enforcer(ctx.tenant_id)
                    await self.flush_subject(ctx, space_id, subject_id)
                except QuotaExceededError as exc:
                    logger.warning(
                        "Shutdown flush skipped due to tenant quota (%s) for "
                        "tenant=%s space=%s subject=%s",
                        exc.dimension,
                        ctx.tenant_id,
                        space_id,
                        subject_id,
                    )
                except Exception:
                    logger.exception(
                        "Shutdown flush failed for tenant=%s space=%s subject=%s",
                        ctx.tenant_id,
                        space_id,
                        subject_id,
                    )

    async def notify_new_source(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> None:
        """Track a newly persisted pending L0 source and trigger threshold or idle flush."""
        key = (ctx.tenant_id, space_id, subject_id)
        self._contexts[key] = ctx
        self._pending_counts[key] = self._pending_counts.get(key, 0) + 1
        if self._stopped:
            return

        threshold = max(1, self.cfg.buffer_turns)
        if self._pending_counts[key] >= threshold:
            self._cancel_idle_timer(key)
            self._pending_counts[key] = 0
            self._schedule_flush(ctx, space_id, subject_id)
        elif self.cfg.buffer_flush_interval_s > 0:
            self._cancel_idle_timer(key)
            loop = asyncio.get_running_loop()
            handle = loop.call_later(
                self.cfg.buffer_flush_interval_s,
                self._on_idle_timer,
                ctx,
                space_id,
                subject_id,
            )
            self._idle_timers[key] = (loop, handle)

    async def flush_subject(
        self, ctx: RequestContext, space_id: str, subject_id: str
    ) -> int:
        """Drain all pending L0 sources for one subject with per-key & distributed lock."""
        await self._wait_for_erasure_barrier(ctx.tenant_id, space_id, subject_id)
        key = (ctx.tenant_id, space_id, subject_id)
        self._contexts[key] = ctx
        lock = self._lock_for(key)
        async with lock:
            if self.lock is not None:
                async with self.lock.acquire(
                    f"buffer:{ctx.tenant_id}:{space_id}:{subject_id}"
                ):
                    return await self._flush_subject_locked(ctx, space_id, subject_id, key)
            return await self._flush_subject_locked(ctx, space_id, subject_id, key)

    async def _flush_subject_locked(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        key: _BufferKey,
    ) -> int:
        self._queued_keys.discard(key)
        self._cancel_idle_timer(key)
        self._pending_counts[key] = 0
        claim_limit = max(self.cfg.buffer_turns * 4, 20)
        total_written = 0
        while True:
            iteration_epoch = self._current_epoch(ctx.tenant_id, space_id, subject_id)
            sources = await self.repo.claim_pending_sources(
                ctx.tenant_id, space_id, subject_id, limit=claim_limit
            )
            if not sources:
                break
            written, aborted = await self._process_claimed_batch(
                ctx, space_id, subject_id, sources, iteration_epoch
            )
            total_written += written
            if aborted:
                break
        return total_written

    async def flush_all(self) -> int:
        """Flush every buffered subject currently tracked by the worker."""
        total = 0
        for key, ctx in list(self._contexts.items()):
            _, space_id, subject_id = key
            total += await self.flush_subject(ctx, space_id, subject_id)
        return total

    def clear_subject(self, tenant_id: str, space_id: str | None, subject_id: str) -> None:
        """Cancel idle timers and clear buffered metadata for an erased subject."""
        for key in self._matching_keys(tenant_id, space_id, subject_id):
            self._cancel_idle_timer(key)
            self._pending_counts.pop(key, None)
            self._contexts.pop(key, None)
            self._queued_keys.discard(key)

    @asynccontextmanager
    async def subject_sync_guard(
        self, tenant_id: str, space_id: str, subject_id: str
    ) -> AsyncIterator[None]:
        """Serialize a manual sync against erasure barriers and per-subject buffer flushes."""
        await self._wait_for_erasure_barrier(tenant_id, space_id, subject_id)
        async with self._lock_for((tenant_id, space_id, subject_id)):
            yield

    async def erase_subject_guarded(
        self,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
        erase_fn: Callable[[], Awaitable[dict[str, int]]],
    ) -> dict[str, int]:
        """Invalidate in-flight flushes via epoch, acquire matching locks, and erase atomically."""
        async with self._erase_lock_for(tenant_id, subject_id):
            self._bump_erasure_epoch(tenant_id, space_id, subject_id)
            barrier = asyncio.Event()
            if space_id is None:
                self._erasing_barriers[(tenant_id, subject_id)] = barrier
            else:
                self._space_erasing_barriers[(tenant_id, space_id, subject_id)] = barrier

            for key in self._matching_keys(tenant_id, space_id, subject_id):
                self._cancel_idle_timer(key)
                self._pending_counts.pop(key, None)
                self._queued_keys.discard(key)

            try:
                async with AsyncExitStack() as stack:
                    acquired: set[_BufferKey] = set()
                    while True:
                        target_keys = set(self._matching_keys(tenant_id, space_id, subject_id))
                        if space_id is not None:
                            target_keys.add((tenant_id, space_id, subject_id))
                        missing = sorted(target_keys - acquired)
                        if not missing:
                            break
                        for key in missing:
                            await stack.enter_async_context(self._lock_for(key))
                            acquired.add(key)

                    counts = await erase_fn()
                    self._bump_erasure_epoch(tenant_id, space_id, subject_id)
                    self.clear_subject(tenant_id, space_id, subject_id)
                    return counts
            finally:
                if space_id is None:
                    self._erasing_barriers.pop((tenant_id, subject_id), None)
                else:
                    self._space_erasing_barriers.pop((tenant_id, space_id, subject_id), None)
                barrier.set()

    async def _process_claimed_batch(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        sources: list[MemorySource],
        iteration_epoch: tuple[int, int],
    ) -> tuple[int, bool]:
        ordered = sorted(
            sources,
            key=lambda s: (_ensure_utc(s.occurred_at), _ensure_utc(s.created_at), s.id),
        )
        actor_batches = _partition_sources_by_actor(ordered, ctx)
        total_written = 0
        for idx, (actor_ctx, sub_sources) in enumerate(actor_batches):
            try:
                written, aborted = await self._process_actor_subbatch(
                    actor_ctx, space_id, subject_id, sub_sources, iteration_epoch
                )
            except Exception:
                if self._current_epoch(ctx.tenant_id, space_id, subject_id) == iteration_epoch:
                    remaining_ids = [
                        s.id for _, later in actor_batches[idx + 1 :] for s in later
                    ]
                    if remaining_ids:
                        await self.repo.mark_sources_status(
                            remaining_ids, ExtractStatus.PENDING, tenant_id=ctx.tenant_id
                        )
                raise
            total_written += written
            if aborted:
                return total_written, True
        return total_written, False

    async def _process_actor_subbatch(
        self,
        actor_ctx: RequestContext,
        space_id: str,
        subject_id: str,
        sources: list[MemorySource],
        iteration_epoch: tuple[int, int],
    ) -> tuple[int, bool]:
        untrusted_ids = [s.id for s in sources if s.trust_level == "untrusted"]
        trusted = [s for s in sources if s.trust_level != "untrusted"]
        if not trusted:
            if self._current_epoch(actor_ctx.tenant_id, space_id, subject_id) != iteration_epoch:
                return 0, True
            if untrusted_ids:
                await self.repo.mark_sources_status(
                    untrusted_ids, ExtractStatus.DONE, tenant_id=actor_ctx.tenant_id
                )
            return 0, False

        trusted_ids = [s.id for s in trusted]
        offload_sources = [
            s for s in trusted if _is_offload_source(s, self.cfg.offload_threshold_chars)
        ]
        normal_sources = [
            s for s in trusted if not _is_offload_source(s, self.cfg.offload_threshold_chars)
        ]
        normal_ids = [s.id for s in normal_sources]

        effective_visibility = (
            _strictest_visibility(normal_sources)
            if normal_sources
            else _strictest_visibility(trusted)
        )
        item_user_id = (
            actor_ctx.user_id if effective_visibility == Visibility.PRIVATE else subject_id
        )
        try:
            # --- Phase 1: Read-only prep + external LLM/Embedding calls (no DB write mutations) ---
            space = await self.repo.get_space(actor_ctx, space_id)
            if space is not None:
                is_personal = space.kind == SpaceKind.PERSONAL
            else:
                is_personal = space_id == "personal" or space_id.startswith("personal:")
            review_policy = effective_review_policy(space, space_id)
            require_self_approval = bool(
                space.config.get("review_require_self_approval", False)
                if space is not None
                else False
            )
            actor_is_approver = await self.repo.is_space_approver(actor_ctx, space_id)

            index_to_item: dict[int, MemoryItem] = {}
            valid_slot_proposals: list[tuple[MemorySlot, SlotProposal]] = []
            invalidation_times: dict[int, datetime] = {}
            facts_to_reinforce: list[MemoryItem] = []
            facts_to_insert: list[tuple[str, ExtractedFact]] = []
            vectors: list[list[float]] = []
            route_facts_to_review = False
            should_update_profile = False
            existing_profile: UserProfile | None = None
            result = None
            batch_valid_from = max(_ensure_utc(s.occurred_at) for s in trusted)

            if normal_sources:
                raw_existing_items = await self.repo.list_active_memories_for_subject(
                    actor_ctx, space_id, item_user_id, limit=100
                )
                existing_items = [
                    m
                    for m in raw_existing_items
                    if m.layer == MemoryLayer.L1_FACT and not bool(m.attrs.get("offloaded"))
                ][:50]
                index_to_item = {idx: item for idx, item in enumerate(existing_items, start=1)}
                existing_indexed = [(idx, item.text) for idx, item in index_to_item.items()]

                active_slots = sorted(
                    await self.repo.list_slots(actor_ctx, space_id, subject_id=item_user_id),
                    key=lambda s: s.slot_key,
                )[:50]
                index_to_slot: dict[int, MemorySlot] = {
                    idx: slot for idx, slot in enumerate(active_slots, start=1)
                }
                existing_slot_tuples = [
                    (idx, slot.slot_key, slot.value, slot.value_type.value)
                    for idx, slot in index_to_slot.items()
                ]

                combined_text = "\n".join(s.content for s in normal_sources)
                batch_valid_from = max(_ensure_utc(s.occurred_at) for s in normal_sources)
                space_cfg = space.config if space is not None else {}
                raw_guide = space_cfg.get("extraction_guide")
                extraction_guide = (
                    raw_guide.strip() if isinstance(raw_guide, str) and raw_guide.strip() else None
                )
                raw_ontology = space_cfg.get("ontology")
                ontology_cfg = raw_ontology if isinstance(raw_ontology, dict) else None
                raw_min_conf = space_cfg.get("conflict_invalidation_min_confidence")
                conflict_min_conf = (
                    max(0.0, min(1.0, float(raw_min_conf)))
                    if isinstance(raw_min_conf, (int, float))
                    and not isinstance(raw_min_conf, bool)
                    else 0.75
                )
                support_parts = [
                    str(s.metadata.get("supporting_context", "")).strip()
                    for s in normal_sources
                    if isinstance(s.metadata.get("supporting_context"), str)
                    and str(s.metadata.get("supporting_context", "")).strip()
                ]
                supporting_context = "\n".join(dict.fromkeys(support_parts)) or None

                extract_kwargs: dict[str, Any] = {"reference_time": batch_valid_from}
                if existing_slot_tuples and _router_accepts_existing_slots(self.router):
                    extract_kwargs["existing_slots"] = existing_slot_tuples
                if extraction_guide and _router_accepts_kwarg(self.router, "extraction_guide"):
                    extract_kwargs["extraction_guide"] = extraction_guide
                if supporting_context and _router_accepts_kwarg(
                    self.router, "supporting_context"
                ):
                    extract_kwargs["supporting_context"] = supporting_context
                if ontology_cfg and _router_accepts_kwarg(self.router, "ontology"):
                    extract_kwargs["ontology"] = ontology_cfg

                t_ext = time.perf_counter()
                with capture_model_usage() as extract_captured:
                    result = await self.router.extract_facts_and_profile(
                        combined_text,
                        existing_indexed,
                        **extract_kwargs,
                    )
                extract_latency_ms = (time.perf_counter() - t_ext) * 1000.0
                if self._usage_recorder is not None:
                    existing_prompt = "\n".join(text for _, text in existing_indexed)
                    fallback_prompt = (
                        f"{combined_text}\n{existing_prompt}"
                        if existing_prompt
                        else combined_text
                    )
                    await self._usage_recorder(
                        tenant_id=actor_ctx.tenant_id,
                        space_id=space_id,
                        operation=UsageOperation.EXTRACT,
                        captured=list(extract_captured),
                        default_model=getattr(self.router, "model_name", "") or self.cfg.llm_model,
                        fallback_prompt=fallback_prompt,
                        fallback_completion=result.model_dump_json(
                            warnings="none", fallback=str
                        ),
                        latency_ms=extract_latency_ms,
                    )

                route_facts_to_review = requires_review(
                    review_policy,
                    effective_visibility,
                    is_slot_conflict=False,
                    actor_is_approver=actor_is_approver,
                    require_self_approval=require_self_approval,
                )

                # Validate 1..K slot proposals (NEVER directly overwrite memory_slots)
                seen_proposed_slot_keys: set[str] = set()
                for prop in result.slot_proposals:
                    if (
                        not isinstance(prop.slot_index, int)
                        or isinstance(prop.slot_index, bool)
                        or prop.slot_index not in index_to_slot
                    ):
                        continue
                    target_slot = index_to_slot[prop.slot_index]
                    if target_slot.slot_key in seen_proposed_slot_keys:
                        continue
                    if _slot_values_equal(prop.proposed_value, target_slot.value):
                        continue
                    try:
                        validate_slot_value(
                            prop.proposed_value,
                            target_slot.value_type,
                            target_slot.schema_spec,
                        )
                    except InvalidInputError:
                        logger.warning(
                            "Dropping invalid LLM slot proposal for slot=%s (type mismatch)",
                            target_slot.slot_key,
                        )
                        continue
                    seen_proposed_slot_keys.add(target_slot.slot_key)
                    valid_slot_proposals.append((target_slot, prop))

                # Validate 1..N integer indices and ignore out-of-range/hallucinated indices.
                # Low-confidence conflicts (< conflict_min_conf) degrade conservatively to ADD!
                deferred_supersedes_by_hash: dict[str, list[int]] = {}
                low_conf_derives_review_hashes: set[str] = set()
                if not route_facts_to_review:
                    for raw_idx in result.invalidate_indices:
                        if (
                            isinstance(raw_idx, int)
                            and not isinstance(raw_idx, bool)
                            and raw_idx in index_to_item
                        ):
                            invalidation_times.setdefault(raw_idx, batch_valid_from)
                    for fact in result.add:
                        fact_vf = (
                            _ensure_utc(fact.valid_from)
                            if fact.valid_from is not None
                            else batch_valid_from
                        )
                        f_hash = _fact_md5(fact.text.strip()) if fact.text.strip() else ""
                        is_low_conf_derives = effective_visibility != Visibility.PRIVATE and any(
                            rl.link_type == "derives"
                            and (rl.confidence < 0.70 or fact.confidence < 0.70)
                            for rl in fact.relation_links
                        )
                        if is_low_conf_derives and f_hash:
                            low_conf_derives_review_hashes.add(f_hash)
                            continue
                        for raw_idx in fact.supersedes_indices:
                            if (
                                isinstance(raw_idx, int)
                                and not isinstance(raw_idx, bool)
                                and raw_idx in index_to_item
                            ):
                                if float(fact.confidence) >= conflict_min_conf:
                                    invalidation_times[raw_idx] = fact_vf
                                elif f_hash:
                                    deferred_supersedes_by_hash.setdefault(f_hash, []).append(
                                        raw_idx
                                    )

                invalidated_target_ids = {index_to_item[idx].id for idx in invalidation_times}

                # Dual-layer L1 MD5 deduplication: within-batch first, then DB active hash lookup.
                seen_batch_hashes: set[str] = set()
                deduped_facts: list[tuple[str, ExtractedFact]] = []
                for fact in result.add:
                    cleaned_text = fact.text.strip()
                    if not cleaned_text:
                        continue
                    fact_hash = _fact_md5(cleaned_text)
                    if fact_hash in seen_batch_hashes:
                        continue
                    seen_batch_hashes.add(fact_hash)
                    deduped_facts.append((fact_hash, fact))

                for fact_hash, fact in deduped_facts:
                    existing_match = await self.repo.find_active_by_hash(
                        actor_ctx, space_id, item_user_id, fact_hash
                    )
                    if (
                        existing_match is not None
                        and existing_match.layer == MemoryLayer.L1_FACT
                        and existing_match.id not in invalidated_target_ids
                    ):
                        if not route_facts_to_review:
                            facts_to_reinforce.append(existing_match)
                    else:
                        facts_to_insert.append((fact_hash, fact))

                if facts_to_insert and not route_facts_to_review:
                    embed_texts = [f.text.strip() for _, f in facts_to_insert]
                    t_emb = time.perf_counter()
                    with capture_model_usage() as embed_captured:
                        vectors = await self.router.embed(embed_texts)
                    embed_latency_ms = (time.perf_counter() - t_emb) * 1000.0
                    if self._usage_recorder is not None:
                        await self._usage_recorder(
                            tenant_id=actor_ctx.tenant_id,
                            space_id=space_id,
                            operation=UsageOperation.EMBED,
                            captured=list(embed_captured),
                            default_model=self.cfg.embedding_model,
                            fallback_prompt="\n".join(embed_texts),
                            latency_ms=embed_latency_ms,
                        )

                should_update_profile = (
                    not route_facts_to_review
                    and bool(result.profile_static or result.profile_dynamic)
                    and (
                        (is_personal and actor_ctx.user_id == subject_id)
                        or (not is_personal and effective_visibility == Visibility.TEAM)
                    )
                )
                existing_profile = (
                    await self.repo.get_profile(actor_ctx, space_id, subject_id)
                    if should_update_profile
                    else None
                )

            prepared_offloads: list[_PreparedOffload] = []
            offload_vectors: dict[str, list[float]] = {}
            if offload_sources:
                for src in offload_sources:
                    src_vis = src.visibility
                    src_user_id = (
                        actor_ctx.user_id if src_vis == Visibility.PRIVATE else subject_id
                    )
                    src_agent_id = src.agent_id or actor_ctx.agent_id
                    ref_uri = build_ref_uri(
                        space_id,
                        src_vis,
                        user_id=src_user_id,
                        agent_id=src_agent_id,
                        uri_hint=src.uri_hint,
                        source_id=src.id,
                    )
                    compact_summary, summary_l0 = _build_offload_summary(src)
                    offload_hash = _fact_md5(compact_summary)
                    route_src_to_review = requires_review(
                        review_policy,
                        src_vis,
                        is_slot_conflict=False,
                        actor_is_approver=actor_is_approver,
                        require_self_approval=require_self_approval,
                    )
                    matched_existing: MemoryItem | None = None
                    if not route_src_to_review:
                        candidate = await self.repo.find_active_by_hash(
                            actor_ctx, space_id, src_user_id, offload_hash
                        )
                        if (
                            candidate is not None
                            and candidate.layer == MemoryLayer.L1_FACT
                            and candidate.visibility == src_vis
                            and candidate.uri_path == ref_uri
                        ):
                            matched_existing = candidate
                    prepared_offloads.append(
                        _PreparedOffload(
                            source=src,
                            visibility=src_vis,
                            user_id=src_user_id,
                            agent_id=src_agent_id,
                            ref_uri=ref_uri,
                            compact_summary=compact_summary,
                            summary_l0=summary_l0,
                            content_hash=offload_hash,
                            route_to_review=route_src_to_review,
                            existing_match=matched_existing,
                        )
                    )
                to_embed_offloads = [
                    p
                    for p in prepared_offloads
                    if not p.route_to_review and p.existing_match is None
                ]
                if to_embed_offloads:
                    offload_texts = [p.compact_summary for p in to_embed_offloads]
                    t_off = time.perf_counter()
                    with capture_model_usage() as offload_captured:
                        raw_offload_vecs = await self.router.embed(offload_texts)
                    offload_latency_ms = (time.perf_counter() - t_off) * 1000.0
                    if self._usage_recorder is not None:
                        await self._usage_recorder(
                            tenant_id=actor_ctx.tenant_id,
                            space_id=space_id,
                            operation=UsageOperation.EMBED,
                            captured=list(offload_captured),
                            default_model=self.cfg.embedding_model,
                            fallback_prompt="\n".join(offload_texts),
                            latency_ms=offload_latency_ms,
                        )
                    offload_vectors = {
                        p.source.id: vec
                        for p, vec in zip(to_embed_offloads, raw_offload_vecs, strict=True)
                    }

            # --- Phase 2: Abort before any DB mutations if erasure occurred mid-flight ---
            if self._current_epoch(actor_ctx.tenant_id, space_id, subject_id) != iteration_epoch:
                logger.info(
                    "Aborting in-flight flush after concurrent erasure "
                    "(tenant=%s space=%s subject=%s)",
                    actor_ctx.tenant_id,
                    space_id,
                    subject_id,
                )
                return 0, True

            # --- Phase 3: Commit DB write mutations ---
            if untrusted_ids:
                await self.repo.mark_sources_status(
                    untrusted_ids, ExtractStatus.DONE, tenant_id=actor_ctx.tenant_id
                )

            extractor_model = getattr(self.router, "model_name", self.cfg.llm_model)
            agent_id = (
                normal_sources[-1].agent_id
                if normal_sources
                else trusted[-1].agent_id
            ) or actor_ctx.agent_id
            now = utc_now()
            written_count = 0
            invalidated_by_idx: dict[int, MemoryItem] = {}

            if normal_sources:
                raw_batch_tags: list[str] = []
                for src in normal_sources:
                    src_tags = src.metadata.get("tags")
                    if isinstance(src_tags, list):
                        raw_batch_tags.extend(str(t) for t in src_tags if isinstance(t, str))
                batch_tags: list[str] = []
                if raw_batch_tags:
                    try:
                        batch_tags = normalize_tags(raw_batch_tags, max_tags=None)[:5]
                    except ValueError:
                        batch_tags = []
                if valid_slot_proposals:
                    for target_slot, prop in valid_slot_proposals:
                        slot_review = ReviewItem(
                            id=f"revq_{uuid.uuid4().hex[:12]}",
                            tenant_id=actor_ctx.tenant_id,
                            space_id=space_id,
                            subject_id=target_slot.subject_id,
                            kind=ReviewKind.SLOT_UPDATE,
                            status=ReviewStatus.PENDING,
                            visibility=target_slot.visibility,
                            uri_path=target_slot.uri_path,
                            target_key=target_slot.slot_key,
                            expected_version=target_slot.version,
                            payload={
                                "slot_key": target_slot.slot_key,
                                "proposed_value": prop.proposed_value,
                                "value_type": target_slot.value_type.value,
                                "current_value": target_slot.value,
                                "schema_spec": (
                                    target_slot.schema_spec.model_dump(mode="json")
                                    if target_slot.schema_spec is not None
                                    else None
                                ),
                                "source_ids": normal_ids,
                                "reason": prop.reason,
                                "confidence": float(prop.confidence),
                            },
                            submitted_by=actor_ctx.user_id,
                            submitted_agent_id=agent_id,
                            created_at=now,
                        )
                        await self.repo.create_review(actor_ctx, slot_review)

                if route_facts_to_review:
                    for fact_hash, fact in facts_to_insert:
                        cleaned_text = fact.text.strip()
                        provisional_id = f"mem_{uuid.uuid4().hex[:12]}"
                        valid_from = (
                            _ensure_utc(fact.valid_from)
                            if fact.valid_from is not None
                            else batch_valid_from
                        )
                        uri_path = _build_uri(
                            space_id, item_user_id, fact, provisional_id, normal_sources
                        )
                        bounded_entities = _extract_bounded_entities(fact, self.guard)
                        mem_review = ReviewItem(
                            id=f"revq_{uuid.uuid4().hex[:12]}",
                            tenant_id=actor_ctx.tenant_id,
                            space_id=space_id,
                            subject_id=item_user_id,
                            kind=ReviewKind.MEMORY_ITEM,
                            status=ReviewStatus.PENDING,
                            visibility=effective_visibility,
                            uri_path=uri_path,
                            target_key=fact_hash,
                            payload={
                                "text": cleaned_text,
                                "summary_l0": fact.summary_l0.strip() or cleaned_text[:80],
                                "fact_type": fact.fact_type.value,
                                "uri_subpath": fact.uri_subpath,
                                "uri_path": uri_path,
                                "content_hash": fact_hash,
                                "valid_from": valid_from.isoformat(),
                                "mentioned_at": batch_valid_from.isoformat(),
                                "confidence": float(fact.confidence),
                                "source_ids": normal_ids,
                                "extractor_model": extractor_model,
                                "prompt_version": self.cfg.prompt_version,
                                "entities": [name for name, _ in bounded_entities],
                                "tags": list(batch_tags),
                            },
                            submitted_by=actor_ctx.user_id,
                            submitted_agent_id=agent_id,
                            created_at=now,
                        )
                        await self.repo.create_review(actor_ctx, mem_review)
                else:
                    for idx, valid_to_dt in invalidation_times.items():
                        target = index_to_item[idx]
                        invalidated = await self.repo.invalidate_memory(
                            actor_ctx,
                            target.id,
                            valid_to=valid_to_dt,
                            reason="superseded_by_new_fact",
                        )
                        if invalidated:
                            invalidated_by_idx[idx] = target
                        else:
                            logger.warning(
                                "Failed to invalidate memory=%s (write ACL denied or not active) "
                                "for tenant=%s space=%s user=%s",
                                target.id,
                                actor_ctx.tenant_id,
                                space_id,
                                actor_ctx.user_id,
                            )

                    for existing_match in facts_to_reinforce:
                        reinforced = await self.repo.reinforce_memory(
                            actor_ctx, existing_match.id, normal_ids
                        )
                        if reinforced is None:
                            logger.warning(
                                "Failed to reinforce memory=%s (write ACL denied or not active) "
                                "for tenant=%s space=%s user=%s",
                                existing_match.id,
                                actor_ctx.tenant_id,
                                space_id,
                                actor_ctx.user_id,
                            )
                        else:
                            written_count += 1
                            if batch_tags:
                                await self.repo.upsert_tags(
                                    actor_ctx,
                                    space_id,
                                    target_kind="memory",
                                    target_id=reinforced.id,
                                    subject_id=reinforced.user_id,
                                    visibility=reinforced.visibility,
                                    uri_path=reinforced.uri_path,
                                    agent_id=reinforced.agent_id,
                                    tags=batch_tags,
                                )

                    if facts_to_insert:
                        allowed_entity_types: set[str] = set()
                        allowed_relation_types: set[str] = set()
                        if ontology_cfg:
                            raw_et = ontology_cfg.get("entity_types")
                            if isinstance(raw_et, list):
                                allowed_entity_types = {
                                    str(x).strip().lower()
                                    for x in raw_et
                                    if isinstance(x, str) and x.strip()
                                }
                            raw_rt = ontology_cfg.get("relation_types")
                            if isinstance(raw_rt, list):
                                allowed_relation_types = {
                                    str(x).strip().lower()
                                    for x in raw_rt
                                    if isinstance(x, str) and x.strip()
                                }
                        source_speaker_roles = [
                            str(s.metadata.get("speaker_role", "")).strip().lower()
                            for s in normal_sources
                            if isinstance(s.metadata.get("speaker_role"), str)
                            and str(s.metadata.get("speaker_role", "")).strip()
                        ]
                        default_speaker_role = (
                            source_speaker_roles[-1] if source_speaker_roles else None
                        )
                        for (fact_hash, fact), vec in zip(facts_to_insert, vectors, strict=True):
                            cleaned_text = fact.text.strip()
                            memory_id = f"mem_{uuid.uuid4().hex[:12]}"
                            valid_from = (
                                _ensure_utc(fact.valid_from)
                                if fact.valid_from is not None
                                else batch_valid_from
                            )
                            valid_to: datetime | None = None
                            if fact.valid_to is not None:
                                cand_vt = _ensure_utc(fact.valid_to)
                                if cand_vt > valid_from:
                                    valid_to = cand_vt
                            item_uri = _build_uri(
                                space_id, item_user_id, fact, memory_id, normal_sources
                            )
                            bounded_entities = _extract_bounded_entities(fact, self.guard)
                            if fact_hash in low_conf_derives_review_hashes:
                                derives_review = ReviewItem(
                                    id=f"revq_{uuid.uuid4().hex[:12]}",
                                    tenant_id=actor_ctx.tenant_id,
                                    space_id=space_id,
                                    subject_id=item_user_id,
                                    kind=ReviewKind.MEMORY_ITEM,
                                    status=ReviewStatus.PENDING,
                                    visibility=effective_visibility,
                                    uri_path=item_uri,
                                    target_key=fact_hash,
                                    payload={
                                        "text": cleaned_text,
                                        "summary_l0": fact.summary_l0.strip() or cleaned_text[:80],
                                        "fact_type": fact.fact_type.value,
                                        "uri_subpath": fact.uri_subpath,
                                        "uri_path": item_uri,
                                        "content_hash": fact_hash,
                                        "valid_from": valid_from.isoformat(),
                                        "valid_to": valid_to.isoformat() if valid_to else None,
                                        "mentioned_at": batch_valid_from.isoformat(),
                                        "confidence": float(fact.confidence),
                                        "source_ids": normal_ids,
                                        "extractor_model": extractor_model,
                                        "prompt_version": self.cfg.prompt_version,
                                        "entities": [name for name, _ in bounded_entities],
                                        "tags": list(batch_tags),
                                        "inference_kind": "derives",
                                    },
                                    submitted_by=actor_ctx.user_id,
                                    submitted_agent_id=agent_id,
                                    created_at=now,
                                )
                                await self.repo.create_review(actor_ctx, derives_review)
                                continue

                            entity_uri = (
                                normalize_restricted_uri_bucket(item_uri)
                                if effective_visibility == Visibility.RESTRICTED
                                else item_uri
                            )
                            owner_scope = compute_entity_owner_scope(
                                effective_visibility,
                                user_id=item_user_id,
                                agent_id=agent_id,
                                uri_path=entity_uri,
                            )
                            persisted_entities: list[EntityRecord] = []
                            seen_ent_ids: set[str] = set()
                            for display_name, canonical_name in bounded_entities:
                                resolved = await self.repo.resolve_entity_alias(
                                    actor_ctx,
                                    space_id,
                                    effective_visibility,
                                    owner_scope,
                                    canonical_name,
                                )
                                if resolved is not None:
                                    if resolved.id not in seen_ent_ids:
                                        seen_ent_ids.add(resolved.id)
                                        persisted_entities.append(resolved)
                                    continue
                                raw_etype = (
                                    fact.entity_types.get(display_name)
                                    or fact.entity_types.get(canonical_name)
                                    or "concept"
                                ).strip().lower()
                                if allowed_entity_types and raw_etype not in allowed_entity_types:
                                    raw_etype = "concept"
                                ent_rec = EntityRecord(
                                    tenant_id=actor_ctx.tenant_id,
                                    space_id=space_id,
                                    visibility=effective_visibility,
                                    owner_scope=owner_scope,
                                    user_id=item_user_id,
                                    agent_id=agent_id,
                                    uri_path=entity_uri,
                                    name=display_name,
                                    canonical_name=canonical_name,
                                    entity_type=raw_etype or "concept",
                                    created_at=now,
                                    updated_at=now,
                                )
                                try:
                                    persisted = await self.repo.upsert_entity(actor_ctx, ent_rec)
                                except PermissionError:
                                    logger.warning(
                                        "Failed to upsert entity=%r (write ACL denied) "
                                        "for tenant=%s space=%s user=%s",
                                        canonical_name,
                                        actor_ctx.tenant_id,
                                        space_id,
                                        actor_ctx.user_id,
                                    )
                                    continue
                                if persisted.id not in seen_ent_ids:
                                    seen_ent_ids.add(persisted.id)
                                    persisted_entities.append(persisted)

                                alias_list = (
                                    fact.entity_aliases.get(display_name)
                                    or fact.entity_aliases.get(canonical_name)
                                    or []
                                )
                                for alias_raw in alias_list:
                                    alias_canon = normalize_entity_name(alias_raw)
                                    if not alias_canon or alias_canon == persisted.canonical_name:
                                        continue
                                    try:
                                        await self.repo.upsert_entity_alias(
                                            actor_ctx,
                                            EntityAliasRecord(
                                                tenant_id=actor_ctx.tenant_id,
                                                space_id=space_id,
                                                visibility=effective_visibility,
                                                owner_scope=owner_scope,
                                                user_id=item_user_id,
                                                agent_id=agent_id,
                                                uri_path=entity_uri,
                                                entity_id=persisted.id,
                                                alias_name=alias_raw.strip(),
                                                canonical_alias=alias_canon,
                                                created_at=now,
                                            ),
                                        )
                                    except PermissionError:
                                        continue

                            item_attrs: dict[str, Any] = (
                                {
                                    "entity_ids": [e.id for e in persisted_entities],
                                    "entities": [e.canonical_name for e in persisted_entities],
                                }
                                if persisted_entities
                                else {}
                            )
                            eff_speaker_role = fact.speaker_role or default_speaker_role
                            if eff_speaker_role:
                                item_attrs["speaker_role"] = eff_speaker_role
                            deferred_indices = deferred_supersedes_by_hash.get(fact_hash, [])
                            if deferred_indices:
                                item_attrs["low_conf_supersedes_deferred"] = [
                                    index_to_item[i].id
                                    for i in deferred_indices
                                    if i in index_to_item
                                ]
                            item = MemoryItem(
                                id=memory_id,
                                tenant_id=actor_ctx.tenant_id,
                                space_id=space_id,
                                user_id=item_user_id,
                                agent_id=agent_id,
                                visibility=effective_visibility,
                                uri_path=item_uri,
                                layer=MemoryLayer.L1_FACT,
                                fact_type=fact.fact_type,
                                text=cleaned_text,
                                summary_l0=fact.summary_l0.strip() or cleaned_text[:80],
                                content_hash=fact_hash,
                                attrs=item_attrs,
                                valid_from=valid_from,
                                valid_to=valid_to,
                                recorded_at=now,
                                mentioned_at=batch_valid_from,
                                confidence=fact.confidence,
                                proof_count=1,
                                status=MemoryStatus.ACTIVE,
                                source_ids=normal_ids,
                                extractor_model=extractor_model,
                                prompt_version=self.cfg.prompt_version,
                                version=1,
                            )
                            await self.repo.upsert_memory(actor_ctx, item, vec)
                            if batch_tags:
                                await self.repo.upsert_tags(
                                    actor_ctx,
                                    space_id,
                                    target_kind="memory",
                                    target_id=item.id,
                                    subject_id=item.user_id,
                                    visibility=item.visibility,
                                    uri_path=item.uri_path,
                                    agent_id=item.agent_id,
                                    tags=batch_tags,
                                )

                            for def_idx in deferred_indices:
                                if def_idx in index_to_item:
                                    old_active = index_to_item[def_idx]
                                    if old_active.id != item.id:
                                        await self.repo.upsert_memory_link(
                                            actor_ctx,
                                            MemoryLink(
                                                tenant_id=actor_ctx.tenant_id,
                                                space_id=space_id,
                                                from_memory_id=item.id,
                                                to_memory_id=old_active.id,
                                                link_type=LinkType.EXTENDS,
                                                entity_id="",
                                                weight=max(0.1, float(fact.confidence)),
                                                created_at=now,
                                            ),
                                        )

                            for rl in fact.relation_links:
                                if rl.target_index not in index_to_item:
                                    continue
                                if (
                                    allowed_relation_types
                                    and rl.link_type not in allowed_relation_types
                                ):
                                    continue
                                target_mem = index_to_item[rl.target_index]
                                if target_mem.id == item.id:
                                    continue
                                await self.repo.upsert_memory_link(
                                    actor_ctx,
                                    MemoryLink(
                                        tenant_id=actor_ctx.tenant_id,
                                        space_id=space_id,
                                        from_memory_id=item.id,
                                        to_memory_id=target_mem.id,
                                        link_type=LinkType(rl.link_type),
                                        entity_id="",
                                        weight=max(0.1, float(rl.confidence)),
                                        created_at=now,
                                    ),
                                )

                            for ent in persisted_entities:
                                peer_ids = await self.repo.find_recent_memories_for_entity(
                                    actor_ctx,
                                    space_id,
                                    ent.id,
                                    exclude_memory_id=item.id,
                                    limit=5,
                                )
                                for peer_id in peer_ids:
                                    if peer_id == item.id:
                                        continue
                                    await self.repo.upsert_memory_link(
                                        actor_ctx,
                                        MemoryLink(
                                            tenant_id=actor_ctx.tenant_id,
                                            space_id=space_id,
                                            from_memory_id=item.id,
                                            to_memory_id=peer_id,
                                            link_type=LinkType.ENTITY_COOCCURRENCE,
                                            entity_id=ent.id,
                                            weight=1.0,
                                            created_at=now,
                                        ),
                                    )

                            seen_causal_targets: set[str] = set()
                            for raw_idx in fact.causal_parent_indices:
                                if (
                                    isinstance(raw_idx, int)
                                    and not isinstance(raw_idx, bool)
                                    and raw_idx in index_to_item
                                ):
                                    parent = index_to_item[raw_idx]
                                    if (
                                        parent.id != item.id
                                        and parent.id not in seen_causal_targets
                                    ):
                                        seen_causal_targets.add(parent.id)
                                        await self.repo.upsert_memory_link(
                                            actor_ctx,
                                            MemoryLink(
                                                tenant_id=actor_ctx.tenant_id,
                                                space_id=space_id,
                                                from_memory_id=item.id,
                                                to_memory_id=parent.id,
                                                link_type=LinkType.CAUSAL,
                                                entity_id="",
                                                weight=1.0,
                                                created_at=now,
                                            ),
                                        )

                            seen_supersedes_targets: set[str] = set()
                            for raw_idx in fact.supersedes_indices:
                                if (
                                    isinstance(raw_idx, int)
                                    and not isinstance(raw_idx, bool)
                                    and raw_idx in invalidated_by_idx
                                ):
                                    old_item = invalidated_by_idx[raw_idx]
                                    if (
                                        old_item.id != item.id
                                        and old_item.id not in seen_supersedes_targets
                                    ):
                                        seen_supersedes_targets.add(old_item.id)
                                        await self.repo.upsert_memory_link(
                                            actor_ctx,
                                            MemoryLink(
                                                tenant_id=actor_ctx.tenant_id,
                                                space_id=space_id,
                                                from_memory_id=item.id,
                                                to_memory_id=old_item.id,
                                                link_type=LinkType.SUPERSEDES,
                                                entity_id="",
                                                weight=1.0,
                                                created_at=now,
                                            ),
                                        )

                            written_count += 1

                    if should_update_profile and result is not None:
                        profile = existing_profile or UserProfile(
                            tenant_id=actor_ctx.tenant_id,
                            space_id=space_id,
                            subject_id=subject_id,
                        )
                        profile.static_facts = merge_profile_entries(
                            profile.static_facts, result.profile_static
                        )
                        profile.dynamic_context = merge_profile_entries(
                            profile.dynamic_context, result.profile_dynamic
                        )
                        profile.updated_at = utc_now()
                        raw_pt = space_cfg.get("profile_template")
                        profile.rendered_md = self.projector.render_profile_md(
                            profile,
                            profile_template=raw_pt if isinstance(raw_pt, dict) else None,
                        )
                        try:
                            await self.repo.save_profile(actor_ctx, profile)
                        except PermissionError:
                            logger.warning(
                                "Failed to save profile for subject=%s (write ACL denied) "
                                "for tenant=%s space=%s user=%s",
                                subject_id,
                                actor_ctx.tenant_id,
                                space_id,
                                actor_ctx.user_id,
                            )
                        else:
                            if self.cache is not None:
                                await self.cache.invalidate_subject(
                                    actor_ctx.tenant_id, space_id, subject_id
                                )

            for prep in prepared_offloads:
                src = prep.source
                offload_attrs: dict[str, Any] = {
                    "offloaded": True,
                    "offload_source_id": src.id,
                    "offload_chars": len(src.content),
                    "offload_lines": len(src.content.splitlines()),
                    "offload_kind": src.kind,
                }
                src_occurred = _ensure_utc(src.occurred_at)
                if prep.route_to_review:
                    offload_review = ReviewItem(
                        id=f"revq_{uuid.uuid4().hex[:12]}",
                        tenant_id=actor_ctx.tenant_id,
                        space_id=space_id,
                        subject_id=prep.user_id,
                        kind=ReviewKind.MEMORY_ITEM,
                        status=ReviewStatus.PENDING,
                        visibility=prep.visibility,
                        uri_path=prep.ref_uri,
                        target_key=prep.content_hash,
                        payload={
                            "text": prep.compact_summary,
                            "summary_l0": prep.summary_l0,
                            "fact_type": FactType.EXPERIENCE.value,
                            "uri_subpath": "refs",
                            "uri_path": prep.ref_uri,
                            "content_hash": prep.content_hash,
                            "valid_from": src_occurred.isoformat(),
                            "mentioned_at": src_occurred.isoformat(),
                            "confidence": 1.0,
                            "source_ids": [src.id],
                            "attrs": offload_attrs,
                            "extractor_model": "symbolic_offload",
                            "prompt_version": self.cfg.prompt_version,
                        },
                        submitted_by=actor_ctx.user_id,
                        submitted_agent_id=prep.agent_id,
                        created_at=now,
                    )
                    await self.repo.create_review(actor_ctx, offload_review)
                elif prep.existing_match is not None:
                    reinforced = await self.repo.reinforce_memory(
                        actor_ctx, prep.existing_match.id, [src.id]
                    )
                    if reinforced is not None:
                        written_count += 1
                else:
                    offload_item = MemoryItem(
                        id=f"mem_{uuid.uuid4().hex[:12]}",
                        tenant_id=actor_ctx.tenant_id,
                        space_id=space_id,
                        user_id=prep.user_id,
                        agent_id=prep.agent_id,
                        visibility=prep.visibility,
                        uri_path=prep.ref_uri,
                        layer=MemoryLayer.L1_FACT,
                        fact_type=FactType.EXPERIENCE,
                        text=prep.compact_summary,
                        summary_l0=prep.summary_l0,
                        content_hash=prep.content_hash,
                        attrs=offload_attrs,
                        valid_from=src_occurred,
                        recorded_at=now,
                        mentioned_at=src_occurred,
                        confidence=1.0,
                        proof_count=1,
                        status=MemoryStatus.ACTIVE,
                        source_ids=[src.id],
                        extractor_model="symbolic_offload",
                        prompt_version=self.cfg.prompt_version,
                        version=1,
                    )
                    await self.repo.upsert_memory(
                        actor_ctx, offload_item, offload_vectors[src.id]
                    )
                    written_count += 1

            has_direct_mutations = (
                written_count > 0 or bool(invalidated_by_idx) or should_update_profile
            )
            if (
                has_direct_mutations
                and self.cfg.mode == "personal"
                and is_personal
                and _is_canonical_personal_space(space_id, subject_id)
                and self.projector.enable_local_md
                and actor_ctx.user_id == subject_id
                and self._current_epoch(actor_ctx.tenant_id, space_id, subject_id)
                == iteration_epoch
            ):
                active_items = await self.repo.list_active_memories_for_subject(
                    actor_ctx, space_id, subject_id, limit=500
                )
                current_profile = await self.repo.get_profile(actor_ctx, space_id, subject_id)
                ref_items = await self.repo.list_by_uri(
                    actor_ctx, space_id, f"mem://personal/{subject_id}/refs/"
                )
                ref_pairs: list[tuple[MemoryItem, MemorySource]] = []
                for ref_item in ref_items:
                    if not bool(ref_item.attrs.get("offloaded")):
                        continue
                    prov_sources = await self._provenance_loader(actor_ctx, ref_item.id)
                    target_sid = ref_item.attrs.get("offload_source_id")
                    matched_src = next(
                        (s for s in prov_sources if s.id == target_sid),
                        prov_sources[0] if prov_sources else None,
                    )
                    if matched_src is not None:
                        ref_pairs.append((ref_item, matched_src))
                self.projector.sync_personal_workspace(
                    current_profile,
                    active_items,
                    subject_id,
                    space_id,
                    ref_pairs=ref_pairs,
                )

            await self.repo.mark_sources_status(
                trusted_ids, ExtractStatus.DONE, tenant_id=actor_ctx.tenant_id
            )
            return written_count, False
        except Exception:
            if self._current_epoch(actor_ctx.tenant_id, space_id, subject_id) == iteration_epoch:
                if untrusted_ids:
                    await self.repo.mark_sources_status(
                        untrusted_ids, ExtractStatus.DONE, tenant_id=actor_ctx.tenant_id
                    )
                await self.repo.mark_sources_status(
                    trusted_ids, ExtractStatus.FAILED, tenant_id=actor_ctx.tenant_id
                )
            raise
