"""Bilingual CJK/ASCII token estimator and greedy budget_tokens recall context assembler."""

from __future__ import annotations

import math
import re

from memohub.models import MemoryItem, UserProfile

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


def assemble_recall_budget(
    profile: UserProfile | None,
    items: list[MemoryItem],
    budget_tokens: int,
) -> tuple[list[MemoryItem], int, int]:
    """Reserve profile tokens and greedily pack ranked memory items within budget_tokens."""
    profile_tokens = estimate_profile_tokens(profile)
    if budget_tokens <= 0 or profile_tokens >= budget_tokens:
        return [], profile_tokens, len(items)

    used = profile_tokens
    selected: list[MemoryItem] = []
    truncated = 0
    for item in items:
        item_tokens = estimate_item_tokens(item)
        if used + item_tokens <= budget_tokens:
            selected.append(item)
            used += item_tokens
        else:
            truncated += 1
    return selected, used, truncated
