"""Shared deterministic fixtures for MemoHub unit, contract, and integration tests."""

from __future__ import annotations

import hashlib
import inspect
import math
import re
from collections.abc import Awaitable, Callable
from datetime import datetime

from memohub.models import (
    ConsolidatedObservation,
    ConsolidationResult,
    ExtractedFact,
    ExtractionResult,
    FactType,
    ReflectSynthesisResult,
)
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
        consolidator: Callable[
            [list[tuple[int, str]], list[str] | None],
            ConsolidationResult | Awaitable[ConsolidationResult],
        ]
        | None = None,
        reflect_fn: Callable[
            [str, list[tuple[int, str]]],
            ReflectSynthesisResult | Awaitable[ReflectSynthesisResult],
        ]
        | None = None,
    ) -> None:
        self.dim = dim
        self.extractor = extractor
        self.consolidator = consolidator
        self.reflect_fn = reflect_fn
        self.model_name = model_name
        self.embed_calls: list[list[str]] = []
        self.extract_calls: list[tuple[str, list[tuple[int, str]]]] = []
        self.extract_reference_times: list[datetime | None] = []
        self.consolidate_calls: list[tuple[list[tuple[int, str]], list[str] | None]] = []
        self.reflect_calls: list[tuple[str, list[tuple[int, str]]]] = []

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

    async def consolidate(
        self,
        facts: list[tuple[int, str]],
        existing_observations: list[str] | None = None,
    ) -> ConsolidationResult:
        copied_existing = list(existing_observations) if existing_observations is not None else None
        self.consolidate_calls.append((list(facts), copied_existing))
        if self.consolidator is not None:
            out = self.consolidator(facts, existing_observations)
            if inspect.isawaitable(out):
                return await out
            return out
        if not facts:
            return ConsolidationResult()
        cleaned_texts = [text.strip() for _, text in facts if text and text.strip()]
        if not cleaned_texts:
            return ConsolidationResult()
        has_cjk = any(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", t) for t in cleaned_texts)
        if has_cjk:
            body = "；".join(cleaned_texts)
            obs_text = f"综合观察：{body}"
        else:
            body = "; ".join(cleaned_texts)
            obs_text = f"Consolidated observation: {body}"
        if len(obs_text) > 480:
            obs_text = obs_text[:477].rstrip() + "..."
        return ConsolidationResult(
            observations=[
                ConsolidatedObservation(
                    text=obs_text,
                    summary_l0=obs_text[:80],
                    parent_indices=[idx for idx, _ in facts],
                    confidence=0.9,
                )
            ]
        )

    async def reflect(
        self,
        query: str,
        evidence: list[tuple[int, str]],
    ) -> ReflectSynthesisResult:
        self.reflect_calls.append((query, list(evidence)))
        if self.reflect_fn is not None:
            out = self.reflect_fn(query, evidence)
            if inspect.isawaitable(out):
                return await out
            return out
        if not evidence:
            return ReflectSynthesisResult(
                answer="No authorized memory evidence found for this query.",
                cited_indices=[],
                confidence=0.0,
            )
        cleaned = [(idx, txt.strip()) for idx, txt in evidence if txt and txt.strip()]
        if not cleaned:
            return ReflectSynthesisResult(
                answer="No authorized memory evidence found for this query.",
                cited_indices=[],
                confidence=0.0,
            )
        has_cjk = bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", query)) or any(
            re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", txt) for _, txt in cleaned
        )
        snippets = [f"[{idx}] {txt[:140]}" for idx, txt in cleaned]
        if has_cjk:
            answer = (
                f"基于已授权记忆证据，针对「{query.strip()}」的综合结论："
                + "；".join(snippets)
            )
        else:
            answer = f"Grounded synthesis for '{query.strip()}': " + "; ".join(snippets)
        if len(answer) > 900:
            answer = answer[:897].rstrip() + "..."
        return ReflectSynthesisResult(
            answer=answer,
            cited_indices=[idx for idx, _ in cleaned],
            confidence=0.9,
        )

    async def score_compaction_candidates(
        self,
        *,
        goal: str,
        next_action: str,
        candidates: list[tuple[int, str]],
    ) -> dict[int, float]:
        goal_terms = {w.lower() for w in re.findall(r"[\w\u4e00-\u9fff]+", f"{goal} {next_action}")}
        scores: dict[int, float] = {}
        for idx, text in candidates:
            terms = {w.lower() for w in re.findall(r"[\w\u4e00-\u9fff]+", text)}
            overlap = len(goal_terms & terms) / max(1, len(goal_terms)) if goal_terms else 0.0
            scores[idx] = round(min(1.0, 0.1 + 0.9 * overlap), 4)
        return scores
