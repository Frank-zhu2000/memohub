"""Shared deterministic fixtures for MemoHub unit, contract, and integration tests."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable
from datetime import datetime

from memohub.models import ExtractedFact, ExtractionResult, FactType
from memohub.storage.base import normalize_entity_name

_QUOTED_ENTITY_RE = re.compile(
    r"(?:《([^》]{1,40})》|「([^」]{1,40})」|『([^』]{1,40})』|【([^】]{1,40})】|`([A-Za-z0-9_.\-+#]{2,40})`)"
)
_CAMEL_OR_ACRONYM_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+|[A-Z]{2,}[0-9]*|[A-Z][a-z0-9]+[.-][A-Za-z0-9]+)\b"
)
_PROPER_WORD_RE = re.compile(r"\b[A-Z][a-z][A-Za-z0-9+#.-]{1,39}\b")
_HYPHEN_TECH_RE = re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+)+\b")
_SKIP_FILE_SUFFIXES = (".md", ".py", ".json", ".txt", ".yaml", ".yml", ".db", ".sql", ".log")
_FAKE_ENTITY_STOPWORDS = frozenset(
    {
        "the",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "when",
        "where",
        "what",
        "which",
        "who",
        "why",
        "how",
        "with",
        "without",
        "from",
        "into",
        "onto",
        "after",
        "before",
        "during",
        "under",
        "over",
        "because",
        "since",
        "while",
        "until",
        "although",
        "though",
        "however",
        "therefore",
        "also",
        "only",
        "just",
        "very",
        "more",
        "most",
        "some",
        "many",
        "much",
        "each",
        "every",
        "both",
        "either",
        "neither",
        "none",
        "nothing",
        "everything",
        "something",
        "always",
        "never",
        "often",
        "sometimes",
        "please",
        "remember",
        "note",
        "update",
        "today",
        "yesterday",
        "tomorrow",
        "user",
        "users",
        "prefer",
        "prefers",
        "preferred",
        "use",
        "uses",
        "using",
        "used",
        "run",
        "runs",
        "running",
        "switched",
        "switch",
        "moved",
        "move",
        "changed",
        "change",
        "added",
        "add",
        "set",
        "sets",
        "enabled",
        "disabled",
        "default",
        "english",
        "chinese",
        "memory",
        "fact",
        "rule",
        "team",
        "project",
        "private",
        "public",
        "restricted",
        "internal",
        "external",
        "secret",
        "ignore",
    }
)


def _extract_fake_entities(text: str, *, max_entities: int = 8) -> list[str]:
    """Deterministically extract clean entity candidates for offline tests without LLM calls."""
    scrubbed = re.sub(r"https?://\S+|mem://\S+|\[REDACTED[^\]]*\]", " ", text)
    candidates: list[str] = []
    for match in _QUOTED_ENTITY_RE.finditer(scrubbed):
        token = next((grp for grp in match.groups() if grp), "").strip()
        if token:
            candidates.append(token)
    for pattern in (_CAMEL_OR_ACRONYM_RE, _PROPER_WORD_RE, _HYPHEN_TECH_RE):
        for match in pattern.finditer(scrubbed):
            candidates.append(match.group(0).strip())

    result: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        lower = raw.lower()
        if lower.endswith(_SKIP_FILE_SUFFIXES) or lower.startswith(("mem_", "src_", "op_", "rev_")):
            continue
        canonical = normalize_entity_name(raw)
        if not canonical or canonical in _FAKE_ENTITY_STOPWORDS or canonical in seen:
            continue
        seen.add(canonical)
        result.append(raw)
        if len(result) >= max_entities:
            break
    return result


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
                entities=_extract_fake_entities(ln),
            )
            for ln in lines
        ]
        return ExtractionResult(add=facts)
