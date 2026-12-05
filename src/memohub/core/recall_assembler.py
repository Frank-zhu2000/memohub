"""Bilingual CJK/ASCII token estimator and greedy budget_tokens recall context assembler."""

from __future__ import annotations

import json
import math
import re

from memohub.models import MemoryItem, MemorySlot, ResourceChunk, UserProfile

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def estimate_tokens(text: str) -> int:
    """Estimate token count accurately for both Chinese (CJK) and English/ASCII text."""
    stripped = text.strip()
    if not stripped:
        return 0
    cjk_count = len(_CJK_RE.findall(stripped))
    non_cjk = _CJK_RE.sub("", stripped).strip()
    non_cjk_tokens = math.ceil(len(non_cjk) / 4) if non_cjk else 0
    return max(1, cjk_count + non_cjk_tokens)


def estimate_profile_tokens(profile: UserProfile | None) -> int:
    """Sum token estimates across dual-layer profile static facts and dynamic context."""
    if profile is None:
        return 0
    entries = [*profile.static_facts, *profile.dynamic_context]
    return sum(estimate_tokens(entry) for entry in entries)


def estimate_item_tokens(item: MemoryItem) -> int:
    """Estimate token footprint of a recalled memory item including URI/header overhead."""
    return estimate_tokens(item.uri_path) + estimate_tokens(item.text) + 4


def estimate_slot_tokens(slot: MemorySlot) -> int:
    """Estimate token footprint of a recalled structured slot including key/URI overhead."""
    return (
        estimate_tokens(slot.slot_key)
        + estimate_tokens(json.dumps(slot.value, ensure_ascii=False))
        + estimate_tokens(slot.uri_path)
        + 4
    )


def estimate_resource_chunk_tokens(chunk: ResourceChunk) -> int:
    """Estimate token footprint of a recalled resource chunk including URI & breadcrumb."""
    return (
        estimate_tokens(chunk.uri_path)
        + estimate_tokens(chunk.heading_breadcrumb)
        + estimate_tokens(chunk.text)
        + 6
    )


def apply_source_diversity_cap(
    items: list[MemoryItem], max_per_source: int | None
) -> list[MemoryItem]:
    """Limit items per originating source_id while preserving relative ranking order."""
    if max_per_source is None or max_per_source <= 0:
        return list(items)
    counts: dict[str, int] = {}
    selected: list[MemoryItem] = []
    for item in items:
        src_key = item.source_ids[0] if item.source_ids else f"__item__:{item.id}"
        cur = counts.get(src_key, 0)
        if cur >= max_per_source:
            continue
        counts[src_key] = cur + 1
        selected.append(item)
    return selected


def apply_chunk_diversity_cap(
    chunks: list[ResourceChunk], max_per_source: int | None
) -> list[ResourceChunk]:
    """Limit resource chunks per parent resource_id while preserving relative ranking order."""
    if max_per_source is None or max_per_source <= 0:
        return list(chunks)
    counts: dict[str, int] = {}
    selected: list[ResourceChunk] = []
    for chunk in chunks:
        cur = counts.get(chunk.resource_id, 0)
        if cur >= max_per_source:
            continue
        counts[chunk.resource_id] = cur + 1
        selected.append(chunk)
    return selected


def assemble_recall_hybrid(
    profile: UserProfile | None,
    slots: list[MemorySlot],
    items: list[MemoryItem],
    resource_chunks: list[ResourceChunk],
    budget_tokens: int,
) -> tuple[list[MemorySlot], list[MemoryItem], list[ResourceChunk], int, int]:
    """Reserve profile tokens, pack slots first, then pack items & resource chunks within budget."""
    profile_tokens = estimate_profile_tokens(profile)
    if budget_tokens <= 0 or profile_tokens >= budget_tokens:
        return [], [], [], profile_tokens, len(items) + len(resource_chunks)

    used = profile_tokens
    selected_slots: list[MemorySlot] = []
    for slot in slots:
        slot_tok = estimate_slot_tokens(slot)
        if used + slot_tok <= budget_tokens:
            selected_slots.append(slot)
            used += slot_tok

    selected_items: list[MemoryItem] = []
    selected_chunks: list[ResourceChunk] = []
    truncated = 0

    if not resource_chunks:
        for item in items:
            item_tok = estimate_item_tokens(item)
            if used + item_tok <= budget_tokens:
                selected_items.append(item)
                used += item_tok
            else:
                truncated += 1
        return selected_slots, selected_items, selected_chunks, used, truncated

    if not items:
        for chunk in resource_chunks:
            chunk_tok = estimate_resource_chunk_tokens(chunk)
            if used + chunk_tok <= budget_tokens:
                selected_chunks.append(chunk)
                used += chunk_tok
            else:
                truncated += 1
        return selected_slots, selected_items, selected_chunks, used, truncated

    # Interleave ranked memories and resource chunks fairly under unified budget_tokens
    i_idx = 0
    c_idx = 0
    while i_idx < len(items) or c_idx < len(resource_chunks):
        if i_idx < len(items):
            item = items[i_idx]
            i_idx += 1
            item_tok = estimate_item_tokens(item)
            if used + item_tok <= budget_tokens:
                selected_items.append(item)
                used += item_tok
            else:
                truncated += 1
        if c_idx < len(resource_chunks):
            chunk = resource_chunks[c_idx]
            c_idx += 1
            chunk_tok = estimate_resource_chunk_tokens(chunk)
            if used + chunk_tok <= budget_tokens:
                selected_chunks.append(chunk)
                used += chunk_tok
            else:
                truncated += 1

    return selected_slots, selected_items, selected_chunks, used, truncated


def assemble_recall_with_slots(
    profile: UserProfile | None,
    slots: list[MemorySlot],
    items: list[MemoryItem],
    budget_tokens: int,
) -> tuple[list[MemorySlot], list[MemoryItem], int, int]:
    """Reserve profile tokens, pack slots at top priority, then pack items within budget."""
    profile_tokens = estimate_profile_tokens(profile)
    if budget_tokens <= 0 or profile_tokens >= budget_tokens:
        return [], [], profile_tokens, len(items)

    used = profile_tokens
    selected_slots: list[MemorySlot] = []
    for slot in slots:
        slot_tok = estimate_slot_tokens(slot)
        if used + slot_tok <= budget_tokens:
            selected_slots.append(slot)
            used += slot_tok

    selected_items: list[MemoryItem] = []
    truncated_items = 0
    for item in items:
        item_tok = estimate_item_tokens(item)
        if used + item_tok <= budget_tokens:
            selected_items.append(item)
            used += item_tok
        else:
            truncated_items += 1
    return selected_slots, selected_items, used, truncated_items


def assemble_recall_budget(
    profile: UserProfile | None,
    items: list[MemoryItem],
    budget_tokens: int,
) -> tuple[list[MemoryItem], int, int]:
    """Reserve profile tokens and greedily pack ranked memory items within budget_tokens."""
    _, selected_items, used, truncated = assemble_recall_with_slots(
        profile, [], items, budget_tokens
    )
    return selected_items, used, truncated
