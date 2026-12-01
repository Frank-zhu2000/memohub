"""Bilingual CJK/ASCII token estimator and greedy budget_tokens recall context assembler."""

from __future__ import annotations

import json
import math
import re

from memohub.models import MemoryItem, MemorySlot, UserProfile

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
