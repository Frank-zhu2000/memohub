"""Shared deterministic fixtures for MemoHub unit, contract, and integration tests."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable
from datetime import datetime

from memohub.models import ExtractedFact, ExtractionResult, FactType


def deterministic_embed(text: str, dim: int = 16) -> list[float]:
    """Produce a deterministic L2-normalized bag-of-tokens vector for offline tests."""
    vec = [0.0] * dim
    normalized = text.lower().strip()
    tokens = re.findall(r"[\u4e00-\u9fff]|[a-z0-9_]+", normalized)
    if not tokens:
        vec[0] = 1.0
        return vec
    for tok in tokens:
        digest = hashlib.sha256(tok.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:2], "big") % dim
        sign = 1.0 if (digest[2] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class FakeModelRouter:
    """Deterministic test double implementing the ModelRouter async contract."""

    def __init__(
        self,
        dim: int = 16,
        extractor: Callable[[str, list[tuple[int, str]]], ExtractionResult] | None = None,
        model_name: str = "fake-small-llm",
    ) -> None:
        self.dim = dim
        self.extractor = extractor
        self.model_name = model_name
        self.embed_calls: list[list[str]] = []
        self.extract_calls: list[tuple[str, list[tuple[int, str]]]] = []
        self.extract_reference_times: list[datetime | None] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        return [deterministic_embed(t, self.dim) for t in texts]

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
    ) -> ExtractionResult:
        self.extract_reference_times.append(reference_time)
        self.extract_calls.append((conversation_text, list(existing_indexed_facts)))
        if self.extractor is not None:
            return self.extractor(conversation_text, existing_indexed_facts)
        lines = [ln.strip() for ln in conversation_text.splitlines() if ln.strip()]
        facts = [
            ExtractedFact(
                text=ln,
                summary_l0=ln[:80],
                fact_type=FactType.EXPERIENCE,
                uri_subpath="experiences",
            )
            for ln in lines
        ]
        return ExtractionResult(add=facts)
