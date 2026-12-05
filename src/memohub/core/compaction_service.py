"""Goal-aware context compaction with WriteGuard offloading to recoverable mem://.../refs/*.md."""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

import httpx

from memohub.config import Settings
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.quota_cost import capture_model_usage
from memohub.core.recall_assembler import estimate_tokens
from memohub.exceptions import ConfigurationError, WriteBlockedError
from memohub.models import (
    CompactContextRequest,
    CompactContextResponse,
    CompactedMessage,
    CompactionMessage,
    ExtractStatus,
    FactType,
    MemoryItem,
    MemoryLayer,
    MemorySource,
    MemoryStatus,
    OffloadedRefSummary,
    RequestContext,
    UsageOperation,
    Visibility,
    utc_now,
)
from memohub.storage.base import StorageRepository, build_ref_uri
from memohub.storage.tokenizer import tokenize_for_fts

logger = logging.getLogger(__name__)


def _message_tokens(role: str, content: str) -> int:
    return estimate_tokens(f"{role}: {content}") + 4


def _compact_preview(text: str, max_chars: int = 120) -> str:
    collapsed = re.sub(r"\s+", " ", text or "").strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _deterministic_relevance_score(
    msg: CompactionMessage,
    goal_tokens: set[str],
) -> float:
    """Deterministically score a candidate turn's relevance to (goal, next_action)."""
    msg_tokens = set(tokenize_for_fts(msg.content).split())
    if goal_tokens and msg_tokens:
        overlap = len(goal_tokens & msg_tokens) / max(1, len(goal_tokens))
    else:
        overlap = 0.0
    score = 0.25 + min(0.75, overlap * 0.9)
    if msg.role == "tool":
        score *= 0.65
    if len(msg.content) > 1000:
        score *= 0.85
    return round(max(0.0, min(1.0, score)), 4)


def _protected_indices(
    messages: list[CompactionMessage], keep_recent_turns: int
) -> set[int]:
    total = len(messages)
    recent_start = max(0, total - keep_recent_turns) if keep_recent_turns > 0 else total
    protected: set[int] = set()
    for idx, msg in enumerate(messages):
        if msg.role == "system" or msg.pinned or idx >= recent_start:
            protected.add(idx)
    return protected


class ContextCompactionService:
    """Compact conversation history within budget while keeping protected turns lossless."""

    def __init__(
        self,
        *,
        cfg: Settings,
        repo: StorageRepository,
        guard: WriteGuard,
        router: ModelRouter,
        usage_recorder: Callable[..., Awaitable[None]],
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.guard = guard
        self.router = router
        self.usage_recorder = usage_recorder

    async def compact(
        self,
        ctx: RequestContext,
        space_id: str,
        req: CompactContextRequest,
        *,
        effective_visibility: Visibility,
        subject_id: str,
    ) -> CompactContextResponse:
        messages = list(req.messages)
        protected = _protected_indices(messages, req.keep_recent_turns)
        original_tokens = sum(_message_tokens(m.role, m.content) for m in messages)

        if original_tokens <= req.budget_tokens:
            out_msgs = [
                CompactedMessage(
                    role=m.role,
                    content=m.content,
                    pinned=m.pinned,
                    tool_name=m.tool_name,
                    message_id=m.message_id,
                    status="kept",
                    score=1.0,
                )
                for m in messages
            ]
            return CompactContextResponse(
                space_id=space_id,
                messages=out_msgs,
                original_tokens_estimate=original_tokens,
                compacted_tokens_estimate=original_tokens,
                protected_count=len(protected),
                offloaded_count=0,
                dropped_count=0,
                decision_model_used=False,
            )

        goal_query = f"{req.goal} {req.next_action}".strip()
        goal_tokens = set(tokenize_for_fts(goal_query).split()) if goal_query else set()

        scores: dict[int, float] = {}
        unprotected_indices: list[int] = []
        for idx, msg in enumerate(messages):
            if idx in protected:
                scores[idx] = 1.0
            else:
                scores[idx] = _deterministic_relevance_score(msg, goal_tokens)
                unprotected_indices.append(idx)

        decision_model_used = False
        if req.use_decision_model and unprotected_indices:
            scorer = getattr(self.router, "score_compaction_candidates", None)
            if callable(scorer):
                indexed_candidates = [
                    (
                        pos,
                        f"[{messages[msg_idx].role}] "
                        f"{_compact_preview(messages[msg_idx].content, 400)}",
                    )
                    for pos, msg_idx in enumerate(unprotected_indices, start=1)
                ]
                t_dm = time.perf_counter()
                try:
                    with capture_model_usage() as dm_captured:
                        dm_scores = await scorer(
                            goal=req.goal,
                            next_action=req.next_action,
                            candidates=indexed_candidates,
                        )
                except ConfigurationError:
                    raise
                except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError) as exc:
                    logger.warning(
                        "Decision model compaction scoring degraded to deterministic (%s)",
                        type(exc).__name__,
                    )
                else:
                    dm_latency_ms = (time.perf_counter() - t_dm) * 1000.0
                    decision_model_used = True
                    fallback_prompt = (
                        f"{req.goal}\n{req.next_action}\n"
                        + "\n".join(text for _, text in indexed_candidates)
                    )
                    default_dm_model = (
                        self.cfg.decision_model_name.strip() or self.cfg.llm_model
                    )
                    await self.usage_recorder(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        operation=UsageOperation.COMPACT,
                        captured=list(dm_captured),
                        default_model=default_dm_model,
                        fallback_prompt=fallback_prompt,
                        latency_ms=dm_latency_ms,
                    )
                    for pos, msg_idx in enumerate(unprotected_indices, start=1):
                        if pos in dm_scores:
                            raw_sc = float(dm_scores[pos])
                            scores[msg_idx] = round(max(0.0, min(1.0, raw_sc)), 4)

        # Compact lowest-score unprotected messages first (older ties first)
        compaction_order = sorted(unprotected_indices, key=lambda i: (scores[i], i))
        token_by_idx = {i: _message_tokens(m.role, m.content) for i, m in enumerate(messages)}
        current_tokens = original_tokens

        replacements: dict[int, CompactedMessage] = {}
        offloaded_refs: list[OffloadedRefSummary] = []
        offloaded_count = 0
        dropped_count = 0
        now = utc_now()

        for idx in compaction_order:
            if current_tokens <= req.budget_tokens:
                break
            msg = messages[idx]
            should_offload = msg.role == "tool" or len(msg.content) >= req.offload_min_chars
            if should_offload:
                try:
                    guard_res = self.guard.inspect_and_redact(msg.content)
                except WriteBlockedError:
                    replacements[idx] = CompactedMessage(
                        role=msg.role,
                        content="[dropped: blocked by WriteGuard]",
                        pinned=False,
                        tool_name=msg.tool_name,
                        message_id=msg.message_id,
                        status="dropped",
                        score=scores[idx],
                    )
                    current_tokens -= token_by_idx[idx]
                    dropped_count += 1
                    continue

                sanitized = guard_res.sanitized_text
                source_id = f"src_{uuid.uuid4().hex[:12]}"
                content_hash = hashlib.md5(sanitized.encode("utf-8")).hexdigest()
                ref_uri = build_ref_uri(
                    space_id,
                    effective_visibility,
                    user_id=subject_id,
                    agent_id=ctx.agent_id,
                    uri_hint=None,
                    source_id=source_id,
                )
                source = MemorySource(
                    id=source_id,
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    subject_id=subject_id,
                    agent_id=ctx.agent_id,
                    kind="compaction_offload",
                    content=sanitized,
                    content_hash=content_hash,
                    pii_redacted=guard_res.redacted,
                    matched_guard_rules=list(guard_res.matched_rules),
                    trust_level=guard_res.trust_level,
                    visibility=effective_visibility,
                    uri_hint=ref_uri,
                    occurred_at=now,
                    operation_id=f"op_{uuid.uuid4().hex[:12]}",
                    extract_status=ExtractStatus.DONE,
                    metadata={
                        "offloaded": True,
                        "compacted": True,
                        "role": msg.role,
                        "tool_name": msg.tool_name,
                        "actor_user_id": ctx.user_id,
                        "actor_roles": list(ctx.roles),
                    },
                    created_at=now,
                )
                saved_src, _ = await self.repo.save_source(ctx, source)
                effective_ref_uri = build_ref_uri(
                    space_id,
                    effective_visibility,
                    user_id=subject_id,
                    agent_id=ctx.agent_id,
                    uri_hint=None,
                    source_id=saved_src.id,
                )
                preview = _compact_preview(sanitized, 120)
                tool_tag = f":{msg.tool_name}" if msg.tool_name else ""
                stub_text = f"[compacted:{msg.role}{tool_tag} ref={effective_ref_uri} | {preview}]"

                t_emb = time.perf_counter()
                with capture_model_usage() as emb_captured:
                    vec = (await self.router.embed([stub_text]))[0]
                emb_latency_ms = (time.perf_counter() - t_emb) * 1000.0
                await self.usage_recorder(
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    operation=UsageOperation.EMBED,
                    captured=list(emb_captured),
                    default_model=self.cfg.embedding_model,
                    fallback_prompt=stub_text,
                    latency_ms=emb_latency_ms,
                )

                ref_item = MemoryItem(
                    id=f"ref_{uuid.uuid4().hex[:12]}",
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    user_id=subject_id,
                    agent_id=ctx.agent_id,
                    visibility=effective_visibility,
                    uri_path=effective_ref_uri,
                    layer=MemoryLayer.L1_FACT,
                    fact_type=FactType.EXPERIENCE,
                    text=stub_text,
                    summary_l0=stub_text[:120],
                    content_hash=hashlib.md5(stub_text.encode("utf-8")).hexdigest(),
                    attrs={
                        "offloaded": True,
                        "offload_source_id": saved_src.id,
                        "offload_kind": "compaction_offload",
                        "original_chars": len(sanitized),
                        "tool_name": msg.tool_name,
                    },
                    valid_from=now,
                    recorded_at=now,
                    mentioned_at=now,
                    confidence=0.95,
                    proof_count=1,
                    status=MemoryStatus.ACTIVE,
                    source_ids=[saved_src.id],
                    extractor_model="compaction_offload",
                    prompt_version=self.cfg.prompt_version,
                    version=1,
                )
                await self.repo.upsert_memory(ctx, ref_item, vec)

                stub_tokens = _message_tokens(msg.role, stub_text)
                current_tokens = current_tokens - token_by_idx[idx] + stub_tokens
                replacements[idx] = CompactedMessage(
                    role=msg.role,
                    content=stub_text,
                    pinned=False,
                    tool_name=msg.tool_name,
                    message_id=msg.message_id,
                    status="offloaded",
                    ref_uri=effective_ref_uri,
                    source_id=saved_src.id,
                    score=scores[idx],
                )
                offloaded_refs.append(
                    OffloadedRefSummary(
                        source_id=saved_src.id,
                        uri_path=effective_ref_uri,
                        original_chars=len(msg.content),
                        pii_redacted=guard_res.redacted,
                        matched_rules=list(guard_res.matched_rules),
                    )
                )
                offloaded_count += 1
            else:
                replacements[idx] = CompactedMessage(
                    role=msg.role,
                    content="",
                    pinned=False,
                    tool_name=msg.tool_name,
                    message_id=msg.message_id,
                    status="dropped",
                    score=scores[idx],
                )
                current_tokens -= token_by_idx[idx]
                dropped_count += 1

        final_messages: list[CompactedMessage] = []
        for idx, msg in enumerate(messages):
            if idx in replacements:
                rep = replacements[idx]
                if rep.status != "dropped":
                    final_messages.append(rep)
            else:
                final_messages.append(
                    CompactedMessage(
                        role=msg.role,
                        content=msg.content,
                        pinned=msg.pinned,
                        tool_name=msg.tool_name,
                        message_id=msg.message_id,
                        status="kept",
                        score=scores[idx],
                    )
                )

        compacted_tokens = sum(_message_tokens(m.role, m.content) for m in final_messages)
        return CompactContextResponse(
            space_id=space_id,
            messages=final_messages,
            offloaded_refs=offloaded_refs,
            original_tokens_estimate=original_tokens,
            compacted_tokens_estimate=compacted_tokens,
            protected_count=len(protected),
            offloaded_count=offloaded_count,
            dropped_count=dropped_count,
            decision_model_used=decision_model_used,
        )
