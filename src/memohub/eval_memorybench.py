"""Clean-room MIT MemoryBench provider adapter for LongMemEval-S and LoCoMo (v1.1-M4)."""

from __future__ import annotations

import json
import math
import re
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    ExtractedFact,
    ExtractionResult,
    FactType,
    RecallRequest,
    ReflectRequest,
    ReflectSynthesisResult,
    RequestContext,
    RetainRequest,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LONGMEMEVAL_SAMPLE = Path("evals/memorybench_longmemeval_sample.json")
DEFAULT_LOCOMO_SAMPLE = Path("evals/memorybench_locomo_sample.json")
_WORD_RE = re.compile(r"[\u4e00-\u9fff]|[a-z0-9]+")


def _normalize_text(text: str) -> str:
    return " ".join(_WORD_RE.findall((text or "").lower()))


def compute_token_f1(prediction: str, gold: str) -> float:
    """Compute SQuAD/LoCoMo-style token overlap F1 in [0.0, 1.0]."""
    pred_tokens = _WORD_RE.findall((prediction or "").lower())
    gold_tokens = _WORD_RE.findall((gold or "").lower())
    if not pred_tokens or not gold_tokens:
        return 0.0
    common = Counter(pred_tokens) & Counter(gold_tokens)
    overlap = sum(common.values())
    if overlap == 0:
        return 0.0
    precision = overlap / len(pred_tokens)
    recall = overlap / len(gold_tokens)
    return round((2.0 * precision * recall) / (precision + recall), 4)


def compute_answer_match(prediction: str, gold: str, recall_texts: list[str]) -> bool:
    """Check whether normalized gold answer is matched in prediction or top retrieved context."""
    norm_gold = _normalize_text(gold)
    if not norm_gold:
        return False
    haystack = _normalize_text(prediction) + " " + _normalize_text(" ".join(recall_texts))
    if norm_gold in haystack:
        return True
    gold_tokens = [t for t in _WORD_RE.findall(gold.lower()) if len(t) >= 2]
    if not gold_tokens:
        return False
    matched = sum(1 for t in gold_tokens if t in haystack)
    return (matched / len(gold_tokens)) >= 0.75


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d (%a) %H:%M"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=UTC)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


class _OfflineMemoryBenchRouter:
    """Deterministic zero-network router for offline MemoryBench CI verification."""

    model_name = "offline-memorybench-router"

    def __init__(self, dim: int = 32) -> None:
        self.dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            tokens = _WORD_RE.findall((text or "").lower())
            if not tokens:
                vec[0] = 1.0
            else:
                for tok in tokens:
                    idx = hash(tok) % self.dim
                    vec[idx] += 1.0
                norm = math.sqrt(sum(v * v for v in vec)) or 1.0
                vec = [v / norm for v in vec]
            vectors.append(vec)
        return vectors

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
        existing_slots: Any = None,
        **kwargs: Any,
    ) -> ExtractionResult:
        del existing_indexed_facts, existing_slots, kwargs
        facts: list[ExtractedFact] = []
        for raw_line in conversation_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            facts.append(
                ExtractedFact(
                    text=line,
                    summary_l0=line[:100],
                    fact_type=FactType.EXPERIENCE,
                    valid_from=reference_time,
                    confidence=0.9,
                )
            )
        return ExtractionResult(add=facts)

    async def reflect(
        self,
        query: str,
        evidence: list[tuple[int, str]],
    ) -> ReflectSynthesisResult:
        del query
        if not evidence:
            return ReflectSynthesisResult(answer="", cited_indices=[], confidence=0.0)
        top_text = " ".join(txt for _, txt in evidence[:3])
        return ReflectSynthesisResult(
            answer=top_text[:500],
            cited_indices=[idx for idx, _ in evidence[:3]],
            confidence=0.9,
        )


class MemoryBenchQuestionResult(BaseModel):
    """Per-question evaluation metrics from MemoHubMemoryBenchProvider."""

    question_id: str
    category: str
    question: str
    gold_answer: str
    predicted_answer: str
    matched: bool
    token_f1: float
    recall_latency_ms: float
    query_tokens: int
    retrieved_count: int


class MemoryBenchReport(BaseModel):
    """Structured comparison report for LongMemEval-S or LoCoMo runs."""

    benchmark: Literal["longmemeval", "locomo"]
    mode: Literal["offline", "live"]
    dataset_path: str
    total_questions: int
    correct_questions: int
    accuracy: float
    mean_token_f1: float
    recall_p50_ms: float
    recall_p95_ms: float
    mean_query_tokens: float
    category_breakdown: dict[str, dict[str, Any]] = Field(default_factory=dict)
    results: list[MemoryBenchQuestionResult] = Field(default_factory=list)


class MemoHubMemoryBenchProvider:
    """MIT MemoryBench-compatible provider wrapping MemoHubEngine (ingest -> search -> answer)."""

    def __init__(
        self,
        engine: MemoHubEngine,
        *,
        ctx: RequestContext,
        space_id: str,
    ) -> None:
        self.engine = engine
        self.ctx = ctx
        self.space_id = space_id

    async def ingest_session(
        self,
        turns: list[dict[str, Any]],
        *,
        occurred_at: datetime | None = None,
    ) -> int:
        """Ingest one benchmark session's dialogue turns and flush into MemoHub."""
        lines: list[str] = []
        for turn in turns:
            role = str(turn.get("role") or turn.get("speaker") or "user").strip()
            content = str(turn.get("content") or turn.get("text") or "").strip()
            if content:
                lines.append(f"{role}: {content}")
        if not lines:
            return 0
        await self.engine.retain(
            self.ctx,
            self.space_id,
            RetainRequest(
                content="\n".join(lines),
                visibility=Visibility.PRIVATE,
                occurred_at=occurred_at,
            ),
        )
        return await self.engine.worker.flush_subject(
            self.ctx, self.space_id, self.ctx.user_id
        )

    async def search_and_answer(
        self,
        question: str,
        *,
        top_k: int = 8,
        budget_tokens: int = 1024,
    ) -> tuple[str, list[str], float, int]:
        """Run MemoHub recall + read-only reflect and return (answer, items, recall_ms, tokens)."""
        t0 = perf_counter()
        recall_resp = await self.engine.recall(
            self.ctx,
            self.space_id,
            RecallRequest(
                query=question,
                top_k=top_k,
                budget_tokens=budget_tokens,
                include_profile=False,
                include_slots=False,
            ),
        )
        recall_ms = round((perf_counter() - t0) * 1000.0, 3)
        retrieved_texts = [item.text for item in recall_resp.items]
        reflect_resp = await self.engine.reflect(
            self.ctx,
            self.space_id,
            ReflectRequest(
                query=question,
                top_k=top_k,
                budget_tokens=budget_tokens,
                max_hops=1,
                include_profile=False,
                include_slots=False,
                save_as_observation=False,
            ),
        )
        return (
            reflect_resp.answer,
            retrieved_texts,
            recall_ms,
            recall_resp.used_tokens_estimate,
        )


def resolve_memorybench_dataset(
    benchmark: Literal["longmemeval", "locomo"],
    dataset_path: Path | None = None,
) -> Path:
    """Resolve user-supplied or bundled sample MemoryBench dataset path."""
    if dataset_path is not None:
        candidate = Path(dataset_path)
        if candidate.is_file():
            return candidate
        rel = _REPO_ROOT / candidate
        if rel.is_file():
            return rel
        raise FileNotFoundError(f"MemoryBench dataset not found: {dataset_path}")
    default_rel = (
        DEFAULT_LONGMEMEVAL_SAMPLE if benchmark == "longmemeval" else DEFAULT_LOCOMO_SAMPLE
    )
    resolved = _REPO_ROOT / default_rel
    if not resolved.is_file():
        raise FileNotFoundError(f"Default MemoryBench fixture missing: {resolved}")
    return resolved


def _extract_longmemeval_cases(raw: Any) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else raw.get("items", raw.get("cases", []))
    cases: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        qid = str(item.get("question_id") or f"lme_{idx}")
        qtype = str(item.get("question_type") or "general")
        dates = item.get("haystack_dates") or []
        sessions: list[tuple[datetime | None, list[dict[str, Any]]]] = []
        for s_idx, sess in enumerate(item.get("haystack_sessions") or []):
            dt = _parse_iso_dt(dates[s_idx]) if s_idx < len(dates) else None
            if isinstance(sess, list):
                sessions.append((dt, sess))
        cases.append(
            {
                "id": qid,
                "sessions": sessions,
                "questions": [
                    {
                        "question_id": qid,
                        "category": qtype,
                        "question": str(item.get("question") or ""),
                        "answer": str(item.get("answer") or ""),
                    }
                ],
            }
        )
    return cases


def _extract_locomo_cases(raw: Any) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else raw.get("samples", raw.get("items", []))
    cases: list[dict[str, Any]] = []
    for idx, sample in enumerate(items, start=1):
        sid = str(sample.get("sample_id") or f"locomo_{idx}")
        conv = sample.get("conversation") or {}
        sessions: list[tuple[datetime | None, list[dict[str, Any]]]] = []
        session_nums = sorted(
            int(m.group(1))
            for k in conv
            if (m := re.fullmatch(r"session_(\d+)", str(k))) is not None
        )
        for num in session_nums:
            turns = conv.get(f"session_{num}") or []
            dt = _parse_iso_dt(conv.get(f"session_{num}_date_time"))
            if isinstance(turns, list):
                sessions.append((dt, turns))
        qa_rows: list[dict[str, Any]] = []
        for q_idx, qa in enumerate(sample.get("qa") or [], start=1):
            qa_rows.append(
                {
                    "question_id": str(qa.get("question_id") or f"{sid}_q{q_idx}"),
                    "category": str(qa.get("category") or "qa"),
                    "question": str(qa.get("question") or ""),
                    "answer": str(qa.get("answer") or ""),
                }
            )
        cases.append({"id": sid, "sessions": sessions, "questions": qa_rows})
    return cases


async def run_memorybench(
    benchmark: Literal["longmemeval", "locomo"],
    *,
    dataset_path: Path | None = None,
    live: bool = False,
    top_k: int = 8,
    budget_tokens: int = 1024,
    cfg: Settings | None = None,
) -> MemoryBenchReport:
    """Execute LongMemEval-S or LoCoMo through MemoHubMemoryBenchProvider."""
    resolved = resolve_memorybench_dataset(benchmark, dataset_path)
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    parsed_cases = (
        _extract_longmemeval_cases(raw)
        if benchmark == "longmemeval"
        else _extract_locomo_cases(raw)
    )

    base_cfg = cfg or Settings()
    if live:
        ModelRouter(base_cfg)

    results: list[MemoryBenchQuestionResult] = []
    with tempfile.TemporaryDirectory(prefix="memohub_mbench_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for case_idx, case in enumerate(parsed_cases, start=1):
            db_path = tmp_root / f"case_{case_idx}.db"
            run_cfg = Settings(
                mode="personal",
                sqlite_path=str(db_path),
                md_export_dir=str(tmp_root / f"md_{case_idx}"),
                enable_md_projection=False,
                embedding_dim=base_cfg.embedding_dim if live else 32,
                llm_base_url=base_cfg.llm_base_url,
                llm_api_key=base_cfg.llm_api_key if live else "offline-key",
                llm_model=base_cfg.llm_model,
                embedding_base_url=base_cfg.embedding_base_url,
                embedding_api_key=base_cfg.embedding_api_key if live else "offline-key",
                embedding_model=base_cfg.embedding_model,
            )
            repo = SqliteRepository(run_cfg.sqlite_path, embedding_dim=run_cfg.embedding_dim)
            await repo.init_schema()
            router: Any = ModelRouter(run_cfg) if live else _OfflineMemoryBenchRouter(dim=32)
            engine = MemoHubEngine(
                cfg=run_cfg,
                repo=repo,
                guard=WriteGuard(block_prompt_injection=False),
                router=router,
                projector=UriProjector(export_dir=run_cfg.md_export_dir, enable_local_md=False),
            )
            ctx = RequestContext(
                tenant_id=f"mb_{benchmark}_{case_idx}",
                user_id="bench_user",
                agent_id="memorybench",
                roles=["owner"],
            )
            provider = MemoHubMemoryBenchProvider(
                engine, ctx=ctx, space_id="personal:bench_user"
            )
            try:
                for dt, turns in case["sessions"]:
                    await provider.ingest_session(turns, occurred_at=dt)
                for q in case["questions"]:
                    ans, texts, recall_ms, q_tokens = await provider.search_and_answer(
                        q["question"], top_k=top_k, budget_tokens=budget_tokens
                    )
                    matched = compute_answer_match(ans, q["answer"], texts)
                    f1 = compute_token_f1(ans, q["answer"])
                    results.append(
                        MemoryBenchQuestionResult(
                            question_id=q["question_id"],
                            category=q["category"],
                            question=q["question"],
                            gold_answer=q["answer"],
                            predicted_answer=ans,
                            matched=matched,
                            token_f1=f1,
                            recall_latency_ms=recall_ms,
                            query_tokens=q_tokens,
                            retrieved_count=len(texts),
                        )
                    )
            finally:
                await engine.aclose()
                await repo.close()

    total = len(results)
    correct = sum(1 for r in results if r.matched)
    accuracy = round(correct / total, 4) if total else 0.0
    mean_f1 = round(sum(r.token_f1 for r in results) / total, 4) if total else 0.0
    latencies = [r.recall_latency_ms for r in results]
    mean_tokens = round(sum(r.query_tokens for r in results) / total, 2) if total else 0.0

    cat_map: dict[str, dict[str, Any]] = {}
    for r in results:
        b = cat_map.setdefault(r.category, {"total": 0, "correct": 0, "accuracy": 0.0})
        b["total"] += 1
        if r.matched:
            b["correct"] += 1
    for b in cat_map.values():
        b["accuracy"] = round(b["correct"] / b["total"], 4) if b["total"] else 0.0

    try:
        display_dataset_path = resolved.relative_to(_REPO_ROOT).as_posix()
    except ValueError:
        display_dataset_path = resolved.name

    return MemoryBenchReport(
        benchmark=benchmark,
        mode="live" if live else "offline",
        dataset_path=display_dataset_path,
        total_questions=total,
        correct_questions=correct,
        accuracy=accuracy,
        mean_token_f1=mean_f1,
        recall_p50_ms=_percentile(latencies, 0.50),
        recall_p95_ms=_percentile(latencies, 0.95),
        mean_query_tokens=mean_tokens,
        category_breakdown=cat_map,
        results=results,
    )


def render_memorybench_markdown(report: MemoryBenchReport) -> str:
    """Render MemoryBench comparison report as UTF-8 Markdown."""
    lines = [
        f"# MemoHub MemoryBench Report (`{report.benchmark}`)",
        "",
        f"- **Mode:** `{report.mode}`",
        f"- **Questions:** `{report.correct_questions} / {report.total_questions}` "
        f"(**Accuracy: {report.accuracy * 100:.1f}%**)",
        f"- **Mean Token F1:** `{report.mean_token_f1:.4f}`",
        (
            f"- **Recall Latency:** "
            f"`P50={report.recall_p50_ms:.2f}ms / P95={report.recall_p95_ms:.2f}ms`"
        ),
        f"- **Mean Query Tokens:** `{report.mean_query_tokens:.1f}`",
        "",
        "## Category Breakdown",
        "",
        "| Category | Correct | Total | Accuracy |",
        "| --- | ---: | ---: | ---: |",
    ]
    for cat, stats in sorted(report.category_breakdown.items()):
        lines.append(
            f"| {cat} | {stats['correct']} | {stats['total']} | "
            f"{stats['accuracy'] * 100:.1f}% |"
        )
    lines.append("")
    return "\n".join(lines)
