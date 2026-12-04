"""Offline deterministic, fail-fast live, and Fixed Judge Q1-Q8 benchmark runner for MemoHub."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import Request
from pydantic import BaseModel, Field

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import (
    ConfigurationError,
    ConflictError,
    InvalidInputError,
    WriteBlockedError,
)
from memohub.models import (
    AclGrantRequest,
    AclPermission,
    ExtractedFact,
    ExtractionResult,
    FactType,
    ProfileUpdateRequest,
    RecallFilters,
    RecallRequest,
    RequestContext,
    RetainRequest,
    ReviewKind,
    ReviewPolicy,
    ReviewStatus,
    ReviewSubmitRequest,
    SlotInvalidateRequest,
    SlotProposal,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceRecord,
    UriTier,
    Visibility,
    utc_now,
)
from memohub.storage.sqlite_repo import SqliteRepository
from memohub.storage.tokenizer import tokenize_for_fts

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_PATH = Path("evals/q1_q8_benchmark.json")
JUDGE_PASS_SCORE_THRESHOLD = 0.85
_OFFLINE_EMBED_DIM = 64

_WRAPPER_TAG_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_UPDATE_PREFIX_RE = re.compile(
    r"^(?:搬家更新|架构升级|工具切换|部署变更|办公变更|值班交接|update)\s*[:：]\s*",
    re.IGNORECASE,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Bilingual slot aliases used by deterministic offline conflict detection
_SLOT_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("收货地址", "居住城市", "delivery address"), "delivery_address"),
    (("package manager", "包管理器"), "package_manager"),
    (("web 框架", "web framework"), "web_framework"),
    (("primary database", "主数据库"), "primary_database"),
    (("代码编辑器", "code editor"), "code_editor"),
    (("user role", "role update", "职位角色"), "user_role"),
    (("部署目标", "deploy target"), "deploy_target"),
    (("告警通知渠道", "alert channel"), "alert_channel"),
    (("常驻办公城市", "office city"), "office_city"),
    (("runtime version", "运行版本"), "runtime_version"),
    (("项目里程碑", "project milestone"), "project_milestone"),
    (("团队值班负责人", "oncall owner"), "oncall_owner"),
    (("ci provider", "ci 平台"), "ci_provider"),
    (("core language", "核心语言"), "core_language"),
)
_NON_EXCLUSIVE_PREFIXES = frozenset(
    {
        "偏好",
        "工程偏好",
        "约定",
        "术语约定",
        "规范",
        "习惯",
        "preference",
        "convention",
        "note",
        "config note",
        "长期静态属性",
        "静态属性",
        "static profile",
        "近期动态任务",
        "动态上下文",
        "dynamic context",
        "当前冲刺",
        "正常偏好",
    }
)


class EvalCaseResult(BaseModel):
    """Execution outcome and metrics for one benchmark scenario."""

    case_id: str
    category: str
    language: str = "bilingual"
    title: str = ""
    passed: bool
    details: list[str] = Field(default_factory=list)
    error: str | None = None
    acl_leakage_count: int = 0
    erasure_residue_count: int = 0
    profile_latencies_ms: list[float] = Field(default_factory=list)
    recall_latencies_ms: list[float] = Field(default_factory=list)
    duration_ms: float = 0.0
    observed_output: str = ""
    judge_criteria: list[str] = Field(default_factory=list)
    judge_score: float | None = None
    judge_verdict: Literal["pass", "fail"] | None = None
    judge_reason: str | None = None


class EvalSummary(BaseModel):
    """Aggregate benchmark metrics and hard gate verdict."""

    dataset_version: str
    mode: Literal["offline", "live"]
    total_cases: int
    passed_cases: int
    pass_rate: float
    category_breakdown: dict[str, dict[str, Any]]
    acl_leakage_count: int
    erasure_residue_count: int
    profile_p50_ms: float
    profile_p95_ms: float
    recall_p50_ms: float
    recall_p95_ms: float
    gates_passed: bool
    judge_enabled: bool = False
    judge_model: str | None = None
    judge_mean_score: float | None = None
    judge_pass_rate: float | None = None
    results: list[EvalCaseResult] = Field(default_factory=list)


class _ChunkedAsyncByteStream(httpx.AsyncByteStream):
    """In-process async byte stream yielding SSE chunks deterministically."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
            await asyncio.sleep(0)

    async def aclose(self) -> None:
        return None


class _RecordingAsyncTransport(httpx.AsyncBaseTransport):
    """Wraps an ASGI transport to record MemoHub Core calls, enforce Bearer, or inject delay."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        recorded: list[httpx.Request],
        *,
        delay_s: float = 0.0,
        delay_path_suffix: str = "/recall",
        required_bearer: str | None = None,
    ) -> None:
        self._inner = inner
        self._recorded = recorded
        self._delay_s = delay_s
        self._delay_path_suffix = delay_path_suffix
        self._required_bearer = required_bearer

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._recorded.append(request)
        if self._delay_s > 0 and (
            not self._delay_path_suffix or request.url.path.endswith(self._delay_path_suffix)
        ):
            await asyncio.sleep(self._delay_s)
        if self._required_bearer:
            if request.headers.get("authorization") != f"Bearer {self._required_bearer}":
                return httpx.Response(401, json={"detail": "Invalid or missing API key"})
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _proxy_request_context(request: Request) -> RequestContext:
    """Resolve RequestContext from proxy-forwarded headers for in-process Core ASGI calls."""
    return RequestContext(
        tenant_id=request.headers.get("x-tenant-id", "local"),
        user_id=request.headers.get("x-user-id", "owner"),
        agent_id=request.headers.get("x-agent-id", "default"),
        roles=["owner"],
    )


async def _drain_proxy_background_tasks(proxy_app: Any, *, timeout_s: float = 2.0) -> None:
    """Wait until all tracked proxy background retain tasks settle."""
    deadline = time.monotonic() + timeout_s
    while True:
        tasks = list(getattr(proxy_app.state, "background_tasks", ()))
        if not tasks:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {len(tasks)} proxy background tasks")
        await asyncio.wait(tasks, timeout=remaining)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    return _ensure_utc(datetime.fromisoformat(normalized))


def _percentile_ms(samples: list[float], q: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _hash_add_token(vec: list[float], token: str, weight: float) -> None:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    idx = int.from_bytes(digest[:2], "big") % len(vec)
    sign = 1.0 if (digest[2] & 1) == 0 else -1.0
    vec[idx] += sign * weight


def deterministic_bilingual_embed(text: str, dim: int = _OFFLINE_EMBED_DIM) -> list[float]:
    """Build a deterministic L2-normalized bilingual embedding over jieba + CJK + ASCII tokens."""
    vec = [0.0] * dim
    normalized = text.lower().strip()
    if not normalized:
        vec[0] = 1.0
        return vec

    fts_tokens = tokenize_for_fts(normalized).split()
    for tok in fts_tokens:
        _hash_add_token(vec, tok, 1.0)
        for sub in _ASCII_TOKEN_RE.findall(tok):
            if sub != tok:
                _hash_add_token(vec, sub, 0.5)

    for ch in _CJK_CHAR_RE.findall(normalized):
        _hash_add_token(vec, f"cjk:{ch}", 0.35)

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


def _extract_slot_key(text: str) -> str | None:
    """Identify a canonical exclusive slot key when a statement carries an updatable attribute."""
    cleaned = _WRAPPER_TAG_RE.sub("", text).strip()
    lowered = cleaned.lower()
    for aliases, canonical in _SLOT_ALIASES:
        if any(alias in lowered for alias in aliases):
            return canonical

    stripped_update = _UPDATE_PREFIX_RE.sub("", cleaned).strip()
    for sep in ("：", ":"):
        if sep in stripped_update:
            prefix = stripped_update.split(sep, 1)[0].strip().lower()
            prefix = re.sub(r"^(?:update|更新)\s+", "", prefix).strip()
            prefix = re.sub(r"\s*(?:update|更新)$", "", prefix).strip()
            if prefix and prefix not in _NON_EXCLUSIVE_PREFIXES and len(prefix) <= 32:
                return f"slot:{prefix}"
    return None


def _coerce_slot_literal(raw_token: str, value_type: str) -> Any:
    cleaned = raw_token.strip().strip("\"'")
    cleaned = cleaned.rstrip(".,;。，；")
    if value_type == "boolean":
        low = cleaned.lower()
        if low in {"true", "yes", "1", "开启"}:
            return True
        if low in {"false", "no", "0", "关闭"}:
            return False
        return cleaned
    if value_type == "integer":
        try:
            return int(cleaned)
        except ValueError:
            return cleaned
    if value_type == "number":
        try:
            return float(cleaned)
        except ValueError:
            return cleaned
    if value_type in {"object", "array"}:
        try:
            return json.loads(cleaned)
        except ValueError:
            return cleaned
    return cleaned


def _detect_slot_proposals(
    cleaned_lines: list[str],
    existing_slots: list[tuple[int, str, Any, str]] | None,
) -> list[SlotProposal]:
    """Deterministically detect S1..SK slot-conflict proposals from conversational updates."""
    if not existing_slots:
        return []
    proposals: list[SlotProposal] = []
    seen_indices: set[int] = set()
    for idx, slot_key, current_val, value_type in existing_slots:
        if idx in seen_indices:
            continue
        pat = re.compile(
            rf"{re.escape(slot_key)}\s*"
            r"(?:=|[:：]|->|=>|(?:已)?(?:改为|变更为|更新为|切换为|设为)|"
            r"(?:changed|updated|switched|set)\s+to|to)\s*"
            r"(\"[^\"]+\"|'[^']+'|\{[^}]+\}|\[[^\]]+\]|[^\s,，。;；]+)",
            re.IGNORECASE,
        )
        for line in cleaned_lines:
            match = pat.search(line)
            if not match:
                continue
            proposed_val = _coerce_slot_literal(match.group(1), value_type)
            if json.dumps(proposed_val, sort_keys=True, ensure_ascii=False) != json.dumps(
                current_val, sort_keys=True, ensure_ascii=False
            ):
                proposals.append(
                    SlotProposal(
                        slot_index=idx,
                        proposed_value=proposed_val,
                        reason=f"detected_slot_update:{slot_key}",
                        confidence=0.9,
                    )
                )
                seen_indices.add(idx)
                break
    return proposals


def _infer_fact_metadata(cleaned_line: str) -> tuple[FactType, str]:
    lowered = cleaned_line.lower()
    if any(k in lowered for k in ("偏好", "prefer", "preference")):
        return FactType.PREFERENCE, "preferences"
    if any(k in lowered for k in ("约定", "规范", "convention", "procedure")):
        return FactType.PROCEDURE, "conventions"
    if any(k in lowered for k in ("incident", "事故", "复盘")):
        return FactType.EXPERIENCE, "incidents"
    if any(k in lowered for k in ("finance", "预算")):
        return FactType.WORLD, "finance"
    if "private" in lowered or "私有" in lowered:
        return FactType.EXPERIENCE, "private"
    if "agent" in lowered:
        return FactType.WORLD, "agent"
    if any(k in lowered for k in ("benchmarked", "压测", "里程碑", "milestone")):
        return FactType.EXPERIENCE, "experiences"
    return FactType.WORLD, "world"


def _resolve_relative_valid_from(line: str, ref_dt: datetime) -> datetime | None:
    lowered = line.lower()
    if "前天" in line or re.search(r"\bday before yesterday\b", lowered):
        return ref_dt - timedelta(days=2)
    if "昨天" in line or re.search(r"\byesterday\b", lowered):
        return ref_dt - timedelta(days=1)
    if "上周" in line or re.search(r"\blast week\b", lowered):
        return ref_dt - timedelta(days=7)
    return None


_STATIC_PROFILE_MARKERS = (
    "长期静态属性：",
    "长期静态属性:",
    "静态属性：",
    "静态属性:",
    "Static profile:",
)
_DYNAMIC_PROFILE_MARKERS = (
    "近期动态任务：",
    "近期动态任务:",
    "动态上下文：",
    "动态上下文:",
    "Dynamic context:",
)
_PREF_PROFILE_MARKERS = (
    "偏好：",
    "偏好:",
    "正常偏好：",
    "正常偏好:",
    "工程偏好：",
    "工程偏好:",
    "Preference:",
)


def _extract_profile_bullets(
    cleaned_line: str, static_out: list[str], dynamic_out: list[str]
) -> None:
    for marker in (*_STATIC_PROFILE_MARKERS, *_PREF_PROFILE_MARKERS):
        if cleaned_line.startswith(marker):
            val = cleaned_line[len(marker) :].strip()
            if val:
                static_out.append(val)
            return

    for marker in _DYNAMIC_PROFILE_MARKERS:
        if cleaned_line.startswith(marker):
            val = cleaned_line[len(marker) :].strip()
            if val:
                dynamic_out.append(val)
            return


class BenchmarkRouter:
    """Deterministic offline ModelRouter test double driving real Core extraction & search."""

    def __init__(
        self,
        dim: int = _OFFLINE_EMBED_DIM,
        model_name: str = "benchmark-offline",
    ) -> None:
        self.dim = dim
        self.model_name = model_name

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Generate deterministic bilingual L2-normalized vectors."""
        return [deterministic_bilingual_embed(text, self.dim) for text in texts]

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
        existing_slots: list[tuple[int, str, Any, str]] | None = None,
    ) -> ExtractionResult:
        """Extract structured facts, relative timestamps, profiles, and slot proposals."""
        ref_dt = _ensure_utc(reference_time or utc_now())
        add: list[ExtractedFact] = []
        invalidate_indices: list[int] = []
        static_profile: list[str] = []
        dynamic_profile: list[str] = []

        existing_fact_slots: list[tuple[int, str | None, str]] = [
            (idx, _extract_slot_key(txt), re.sub(r"\s+", " ", txt.strip().lower()))
            for idx, txt in existing_indexed_facts
        ]

        cleaned_lines: list[str] = []
        for raw_line in conversation_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            cleaned = _WRAPPER_TAG_RE.sub("", line).strip()
            if not cleaned:
                continue
            cleaned_lines.append(cleaned)

            _extract_profile_bullets(cleaned, static_profile, dynamic_profile)
            fact_type, uri_subpath = _infer_fact_metadata(cleaned)
            valid_from = _resolve_relative_valid_from(cleaned, ref_dt)
            slot_key = _extract_slot_key(cleaned)

            norm_cleaned = re.sub(r"\s+", " ", cleaned.lower())
            superseded: list[int] = []
            if slot_key is not None:
                for idx, ex_slot, ex_norm in existing_fact_slots:
                    if ex_slot == slot_key and ex_norm != norm_cleaned:
                        superseded.append(idx)

            add.append(
                ExtractedFact(
                    text=cleaned,
                    summary_l0=cleaned[:78],
                    fact_type=fact_type,
                    uri_subpath=uri_subpath,
                    valid_from=valid_from,
                    confidence=0.92,
                    supersedes_indices=superseded,
                )
            )
            invalidate_indices.extend(superseded)

        slot_proposals = _detect_slot_proposals(cleaned_lines, existing_slots)

        return ExtractionResult(
            add=add,
            invalidate_indices=sorted(set(invalidate_indices)),
            profile_static=static_profile,
            profile_dynamic=dynamic_profile,
            slot_proposals=slot_proposals,
        )


def resolve_dataset_path(path: Path | None = None) -> Path:
    """Resolve dataset file path with repository-root fallback for default path."""
    candidate = Path(path) if path is not None else DEFAULT_DATASET_PATH
    if candidate.is_file():
        return candidate
    if path is None or candidate == DEFAULT_DATASET_PATH:
        fallback = _REPO_ROOT / DEFAULT_DATASET_PATH
        if fallback.is_file():
            return fallback
    raise FileNotFoundError(f"Benchmark dataset not found: {candidate}")


def _load_dataset_document(path: Path | None = None) -> dict[str, Any]:
    resolved = resolve_dataset_path(path)
    doc = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("cases"), list):
        raise ValueError(f"Invalid benchmark dataset format in {resolved}")
    return doc


def load_benchmark_dataset(path: Path) -> list[dict[str, Any]]:
    """Load benchmark cases from UTF-8 JSON dataset."""
    return list(_load_dataset_document(path)["cases"])


def _safe_case_dirname(case_id: str, index: int) -> str:
    """Build a traversal-safe per-case directory name restricted to [A-Za-z0-9._-]."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", case_id).strip("._")
    if not slug or slug in {".", ".."}:
        slug = f"case_{index}"
    digest = hashlib.sha256(case_id.encode("utf-8")).hexdigest()[:8]
    return f"{index:03d}_{slug[:48]}_{digest}"


def _actor_from_dict(raw: dict[str, Any] | None) -> RequestContext:
    data = raw or {}
    return RequestContext(
        tenant_id=str(data.get("tenant_id", "t_eval")),
        user_id=str(data.get("user_id", "alice")),
        agent_id=str(data.get("agent_id", "claude")),
        roles=[str(r) for r in data.get("roles", ["owner"])],
    )


def _resolve_actor(case: dict[str, Any], actor_name: str | None) -> RequestContext:
    actors = case.get("actors") or {}
    if actor_name and actor_name in actors:
        return _actor_from_dict(actors[actor_name])
    if "actor" in case:
        return _actor_from_dict(case["actor"])
    if actors:
        first = next(iter(actors.values()))
        return _actor_from_dict(first)
    return _actor_from_dict(None)


def _build_recall_filters(raw: dict[str, Any] | None) -> RecallFilters | None:
    if not raw:
        return None
    fact_types = [FactType(ft) for ft in raw["fact_types"]] if "fact_types" in raw else None
    visibilities = (
        [Visibility(v) for v in raw["visibilities"]] if "visibilities" in raw else None
    )
    min_conf = float(raw["min_confidence"]) if "min_confidence" in raw else None
    return RecallFilters(
        fact_types=fact_types,
        visibilities=visibilities,
        min_confidence=min_conf,
    )


def _check_text_expectations(
    haystack: str,
    *,
    expect_contains: list[str] | None = None,
    expect_not_contains: list[str] | None = None,
) -> tuple[list[str], int]:
    failures: list[str] = []
    forbidden_hits = 0
    for needle in expect_contains or []:
        if needle not in haystack:
            failures.append(f"Expected substring {needle!r} not found")
    for forbidden in expect_not_contains or []:
        if forbidden in haystack:
            failures.append(f"Forbidden substring {forbidden!r} appeared")
            forbidden_hits += 1
    return failures, forbidden_hits


def _derive_judge_criteria(case: dict[str, Any]) -> list[str]:
    """Build semantic evaluation criteria for Fixed Judge from case metadata & assertions."""
    explicit = case.get("judge_criteria")
    if isinstance(explicit, list) and explicit:
        return [str(item) for item in explicit if str(item).strip()]

    criteria: list[str] = []
    title = str(case.get("title", "")).strip()
    if title:
        criteria.append(f"Scenario goal: {title}")

    for step in case.get("steps", []):
        action = str(step.get("action", ""))
        if step.get("expect_contains"):
            vals = ", ".join(str(x) for x in step["expect_contains"])
            criteria.append(f"{action} must include: {vals}")
        if step.get("expect_not_contains"):
            vals = ", ".join(str(x) for x in step["expect_not_contains"])
            criteria.append(f"{action} must exclude: {vals}")
        if step.get("expect_slots_contains"):
            vals = ", ".join(str(x) for x in step["expect_slots_contains"])
            criteria.append(f"{action} slots must include: {vals}")
        if "expect_value" in step:
            criteria.append(
                f"{action}({step.get('slot_key', '')}) must equal {step['expect_value']!r}"
            )
        if step.get("expect_conflict"):
            criteria.append(f"{action} must enforce CAS/state conflict (409)")
        if step.get("expect_denied"):
            criteria.append(f"{action} must reject unauthorized actor (403)")
        if step.get("expect_blocked"):
            criteria.append(f"{action} must block prompt injection via WriteGuard")
        if step.get("expect_status") is not None and action in {"ingest_event", "proxy_chat"}:
            criteria.append(f"{action} must return HTTP {step['expect_status']}")
        if step.get("expect_response_contains"):
            vals = ", ".join(str(x) for x in step["expect_response_contains"])
            criteria.append(f"{action} response must contain: {vals}")
        if step.get("expect_upstream_body_contains"):
            vals = ", ".join(str(x) for x in step["expect_upstream_body_contains"])
            criteria.append(f"{action} upstream payload must inject: {vals}")
        if action == "verify_erasure_zero_residue":
            criteria.append("Post-erasure residue across all 9 DB tables and .md files must be 0")

    if not criteria:
        criteria.append(f"Pass all assertions for {case.get('id', 'case')}")
    return criteria[:12]


def _count_erasure_residue(
    repo: SqliteRepository,
    export_dir: Path,
    *,
    tenant_id: str,
    subject_id: str,
    space_id: str | None,
) -> tuple[int, list[str]]:
    """Inspect all 9 SQLite tables and local Markdown projection for post-erasure residue."""
    conn = repo._conn
    if conn is None:
        return 1, ["SQLite connection unavailable during residue check"]

    residue = 0
    details: list[str] = []

    if space_id is None:
        table_queries: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
            ("memory_items", "SELECT COUNT(*) FROM memory_items WHERE tenant_id = ?", (tenant_id,)),
            (
                "memory_sources",
                "SELECT COUNT(*) FROM memory_sources WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "user_profiles",
                "SELECT COUNT(*) FROM user_profiles WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "memory_provenance",
                "SELECT COUNT(*) FROM memory_provenance WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "memory_revisions",
                "SELECT COUNT(*) FROM memory_revisions WHERE tenant_id = ?",
                (tenant_id,),
            ),
            ("memory_vec", "SELECT COUNT(*) FROM memory_vec WHERE tenant_id = ?", (tenant_id,)),
            ("memory_fts", "SELECT COUNT(*) FROM memory_fts WHERE tenant_id = ?", (tenant_id,)),
            ("memory_slots", "SELECT COUNT(*) FROM memory_slots WHERE tenant_id = ?", (tenant_id,)),
            ("review_queue", "SELECT COUNT(*) FROM review_queue WHERE tenant_id = ?", (tenant_id,)),
        )
    else:
        table_queries = (
            (
                "memory_items",
                "SELECT COUNT(*) FROM memory_items "
                "WHERE tenant_id = ? AND space_id = ? AND user_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_sources",
                "SELECT COUNT(*) FROM memory_sources "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "user_profiles",
                "SELECT COUNT(*) FROM user_profiles "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_slots",
                "SELECT COUNT(*) FROM memory_slots "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "review_queue",
                "SELECT COUNT(*) FROM review_queue "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_vec",
                "SELECT COUNT(*) FROM memory_vec WHERE tenant_id = ? AND space_id = ? "
                "AND (NOT EXISTS (SELECT 1 FROM memory_items mi "
                "WHERE mi.id = memory_vec.memory_id) "
                "OR EXISTS (SELECT 1 FROM memory_items mi "
                "WHERE mi.id = memory_vec.memory_id AND mi.user_id = ?))",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_fts",
                "SELECT COUNT(*) FROM memory_fts WHERE tenant_id = ? AND space_id = ? "
                "AND (NOT EXISTS (SELECT 1 FROM memory_items mi "
                "WHERE mi.id = memory_fts.memory_id) "
                "OR EXISTS (SELECT 1 FROM memory_items mi "
                "WHERE mi.id = memory_fts.memory_id AND mi.user_id = ?))",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_provenance",
                "SELECT COUNT(*) FROM memory_provenance mp WHERE mp.tenant_id = ? "
                "AND (NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = mp.memory_id) "
                "OR NOT EXISTS (SELECT 1 FROM memory_sources ms WHERE ms.id = mp.source_id))",
                (tenant_id,),
            ),
            (
                "memory_revisions",
                "SELECT COUNT(*) FROM memory_revisions mr WHERE mr.tenant_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = mr.memory_id) "
                "AND NOT EXISTS (SELECT 1 FROM memory_slots ms WHERE ms.id = mr.memory_id)",
                (tenant_id,),
            ),
        )

    for table, sql, params in table_queries:
        cnt = int(conn.execute(sql, params).fetchone()[0])
        if cnt > 0:
            residue += cnt
            details.append(f"DB residue in {table}: {cnt}")

    check_personal_md = space_id is None or space_id in {"personal", f"personal:{subject_id}"}
    personal_dir = export_dir / "personal" / subject_id
    if check_personal_md and personal_dir.exists():
        leftover_md = list(personal_dir.rglob("*.md"))
        if leftover_md:
            residue += len(leftover_md)
            details.append(f"Leftover .md files in {personal_dir}: {len(leftover_md)}")
        else:
            residue += 1
            details.append(f"Leftover personal directory {personal_dir}")

    if space_id is None and export_dir.exists():
        leftover_all = list(export_dir.rglob("*.md"))
        if leftover_all:
            residue += len(leftover_all)
            details.append(f"Leftover .md files under {export_dir}: {len(leftover_all)}")

    return residue, details


async def _execute_ingest_event_step(
    engine: MemoHubEngine,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    failures: list[str],
    observations: list[str],
) -> None:
    """Execute a real POST /v1/spaces/{space_id}/events HTTP call over in-process ASGI."""
    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context

    if "raw_body_hex" in step:
        raw_bytes = bytes.fromhex(str(step["raw_body_hex"]))
    else:
        event_body: dict[str, Any] = {
            "adapter": str(step.get("adapter", "generic")),
            "external_event_id": str(step["external_event_id"]),
            "payload": dict(step.get("payload") or {}),
            "enqueue_narrative": bool(step.get("enqueue_narrative", False)),
        }
        if step.get("subject_id") is not None:
            event_body["subject_id"] = str(step["subject_id"])
        if step.get("visibility") is not None:
            event_body["visibility"] = str(step["visibility"])
        if step.get("occurred_at") is not None:
            event_body["occurred_at"] = str(step["occurred_at"])
        raw_bytes = json.dumps(event_body, ensure_ascii=False).encode("utf-8")

    headers: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
    secret = str(step.get("webhook_secret", engine.cfg.webhook_signing_secret or ""))
    sig_mode = str(step.get("signature_mode", "valid" if secret else "none"))
    sig_header_name = str(step.get("signature_header_name", "X-MemoHub-Signature-256"))
    if "signature_header" in step:
        if step["signature_header"] is not None:
            headers[sig_header_name] = str(step["signature_header"])
    elif sig_mode == "valid" and secret:
        digest = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
        headers[sig_header_name] = f"sha256={digest}"
    elif sig_mode == "bad":
        headers[sig_header_name] = "sha256=" + ("0" * 64)

    prev_overrides = dict(core_app.dependency_overrides)
    core_app.dependency_overrides[get_engine] = lambda: engine
    core_app.dependency_overrides[get_request_context] = lambda: ctx
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app),
            base_url="http://memohub.local",
        ) as client:
            resp = await client.post(
                f"/v1/spaces/{quote(space_id, safe='')}/events",
                content=raw_bytes,
                headers=headers,
            )
    finally:
        core_app.dependency_overrides.clear()
        core_app.dependency_overrides.update(prev_overrides)

    expected_status = int(step.get("expect_status", 200))
    observations.append(
        f"ingest_event status={resp.status_code} body={resp.text[:240]}"
    )
    if resp.status_code != expected_status:
        failures.append(
            f"Step {step_idx} ingest_event HTTP {resp.status_code}, "
            f"expected {expected_status}: {resp.text[:200]}"
        )
        return

    if resp.status_code == 200:
        data = resp.json()
        if "expect_deduplicated" in step and bool(data.get("deduplicated")) != bool(
            step["expect_deduplicated"]
        ):
            failures.append(
                f"Step {step_idx} ingest_event deduplicated={data.get('deduplicated')}, "
                f"expected {step['expect_deduplicated']}"
            )
        if "expect_pii_redacted" in step and bool(data.get("pii_redacted")) != bool(
            step["expect_pii_redacted"]
        ):
            failures.append(
                f"Step {step_idx} ingest_event pii_redacted={data.get('pii_redacted')}, "
                f"expected {step['expect_pii_redacted']}"
            )
        applied_keys = [str(s.get("slot_key", "")) for s in (data.get("applied_slots") or [])]
        if "expect_applied_slot_count" in step and len(applied_keys) != int(
            step["expect_applied_slot_count"]
        ):
            failures.append(
                f"Step {step_idx} ingest_event applied_slots={len(applied_keys)}, "
                f"expected {step['expect_applied_slot_count']}"
            )
        for req_key in step.get("expect_applied_slot_keys", []):
            if req_key not in applied_keys:
                failures.append(
                    f"Step {step_idx} ingest_event missing applied slot {req_key!r} "
                    f"in {applied_keys}"
                )


def _build_mock_upstream_response(
    provider: Literal["openai", "anthropic"],
    stream: bool,
    step: dict[str, Any],
) -> httpx.Response:
    if stream:
        raw_chunks = [str(c) for c in step.get("upstream_sse_chunks", ["OK ", "streamed"])]
        if provider == "openai":
            byte_chunks = []
            for piece in raw_chunks:
                chunk_json = json.dumps(
                    {"choices": [{"delta": {"content": piece}}]},
                    ensure_ascii=False,
                )
                byte_chunks.append(f"data: {chunk_json}\n\n".encode())
            byte_chunks.append(b"data: [DONE]\n\n")
        else:
            byte_chunks = []
            for piece in raw_chunks:
                evt_payload = json.dumps(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": piece},
                    },
                    ensure_ascii=False,
                )
                byte_chunks.append(
                    f"event: content_block_delta\ndata: {evt_payload}\n\n".encode()
                )
            byte_chunks.append(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=_ChunkedAsyncByteStream(byte_chunks),
        )

    reply_text = str(step.get("upstream_response_text", "Mock upstream assistant reply"))
    if provider == "openai":
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-eval",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": reply_text}}
                ],
            },
        )
    return httpx.Response(
        200,
        json={
            "id": "msg-eval",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": reply_text}],
        },
    )


async def _execute_proxy_chat_step(
    engine: MemoHubEngine,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    failures: list[str],
    observations: list[str],
) -> None:
    """Execute an in-process LLM Proxy request against real MemoHub Core + mock upstream."""
    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context
    from memohub.proxy import ProxyConfig, create_proxy_app

    provider_raw = str(step.get("provider", "openai")).lower()
    provider: Literal["openai", "anthropic"] = (
        "anthropic" if provider_raw == "anthropic" else "openai"
    )
    proxy_cfg_overrides = dict(step.get("proxy_config") or {})
    proxy_cfg = ProxyConfig(
        memohub_url=str(proxy_cfg_overrides.get("memohub_url", "http://127.0.0.1:8765")),
        memohub_api_key=str(proxy_cfg_overrides.get("memohub_api_key", "")),
        tenant_id=str(proxy_cfg_overrides.get("tenant_id", ctx.tenant_id)),
        space_id=str(proxy_cfg_overrides.get("space_id", space_id)),
        user_id=str(proxy_cfg_overrides.get("user_id", ctx.user_id)),
        agent_id=str(proxy_cfg_overrides.get("agent_id", "llm-proxy")),
        openai_upstream=str(
            proxy_cfg_overrides.get("openai_upstream", "https://api.openai.com/v1")
        ),
        anthropic_upstream=str(
            proxy_cfg_overrides.get("anthropic_upstream", "https://api.anthropic.com")
        ),
        allowed_upstream_hosts=tuple(proxy_cfg_overrides.get("allowed_upstream_hosts") or ()),
        recall_timeout_ms=int(proxy_cfg_overrides.get("recall_timeout_ms", 1000)),
        retain_timeout_ms=int(proxy_cfg_overrides.get("retain_timeout_ms", 2000)),
        recall_budget_tokens=int(proxy_cfg_overrides.get("recall_budget_tokens", 1024)),
        recall_top_k=int(proxy_cfg_overrides.get("recall_top_k", 5)),
    )

    upstream_requests: list[httpx.Request] = []
    upstream_bodies: list[dict[str, Any]] = []
    memohub_requests: list[httpx.Request] = []

    req_payload = dict(step.get("request_payload") or {})
    is_stream = bool(step.get("stream", req_payload.get("stream", False)))
    if "stream" not in req_payload and is_stream:
        req_payload["stream"] = True

    def _upstream_handler(request: httpx.Request) -> httpx.Response:
        upstream_requests.append(request)
        try:
            upstream_bodies.append(json.loads(request.content.decode("utf-8")))
        except Exception:
            upstream_bodies.append({})
        return _build_mock_upstream_response(provider, is_stream, step)

    memohub_mode = str(step.get("memohub_mode", "real")).lower()
    memohub_delay_s = float(step.get("memohub_delay_ms", 0.0)) / 1000.0
    required_bearer = step.get("require_memohub_bearer")

    def _memohub_client_factory(timeout_s: float) -> httpx.AsyncClient:
        if memohub_mode == "offline":
            def _offline_handler(request: httpx.Request) -> httpx.Response:
                memohub_requests.append(request)
                raise httpx.ConnectError("Simulated MemoHub Core offline")

            return httpx.AsyncClient(
                transport=httpx.MockTransport(_offline_handler),
                timeout=timeout_s,
            )

        inner = httpx.ASGITransport(app=core_app)
        delay_s = memohub_delay_s if memohub_mode == "slow" else 0.0
        wrapped = _RecordingAsyncTransport(
            inner,
            memohub_requests,
            delay_s=delay_s,
            delay_path_suffix="/recall",
            required_bearer=str(required_bearer) if required_bearer else None,
        )
        return httpx.AsyncClient(
            transport=wrapped,
            base_url=proxy_cfg.memohub_url,
            timeout=timeout_s,
        )

    expect_config_error = bool(step.get("expect_config_error", False))
    try:
        proxy_app = create_proxy_app(
            proxy_cfg,
            upstream_client_factory=lambda t: httpx.AsyncClient(
                transport=httpx.MockTransport(_upstream_handler),
                timeout=t,
            ),
            memohub_client_factory=_memohub_client_factory,
        )
    except ConfigurationError as exc:
        observations.append(f"proxy_config_error={exc}")
        if not expect_config_error:
            failures.append(f"Step {step_idx} unexpected proxy ConfigurationError: {exc}")
            return
        for needle in step.get("expect_config_error_contains", []):
            if needle not in str(exc):
                failures.append(
                    f"Step {step_idx} proxy ConfigurationError missing {needle!r}: {exc}"
                )
        return

    if expect_config_error:
        failures.append(f"Step {step_idx} expected proxy ConfigurationError but config succeeded")
        return

    endpoint = "/v1/chat/completions" if provider == "openai" else "/v1/messages"
    req_headers = {str(k): str(v) for k, v in (step.get("request_headers") or {}).items()}

    prev_overrides = dict(core_app.dependency_overrides)
    core_app.dependency_overrides[get_engine] = lambda: engine
    core_app.dependency_overrides[get_request_context] = _proxy_request_context
    stream_chunk_count = 0
    response_text = ""
    status_code = 0
    t0 = perf_counter()
    try:
        if is_stream:
            raw_req_body = json.dumps(req_payload, ensure_ascii=False).encode()
            asgi_headers: list[tuple[bytes, bytes]] = [
                (b"content-type", b"application/json"),
                *(
                    (k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in req_headers.items()
                ),
            ]
            body_sent = False
            disconnect_event = asyncio.Event()
            chunks: list[bytes] = []

            async def _receive() -> dict[str, Any]:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": raw_req_body, "more_body": False}
                await disconnect_event.wait()
                return {"type": "http.disconnect"}

            async def _send(message: dict[str, Any]) -> None:
                nonlocal status_code, stream_chunk_count
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    status_code = int(message.get("status", 0))
                elif msg_type == "http.response.body":
                    chunk = message.get("body") or b""
                    if chunk:
                        stream_chunk_count += 1
                        chunks.append(chunk)

            scope: dict[str, Any] = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": endpoint,
                "raw_path": endpoint.encode("ascii"),
                "query_string": b"",
                "headers": asgi_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 8767),
            }
            try:
                await proxy_app(scope, _receive, _send)
            finally:
                disconnect_event.set()
            response_text = b"".join(chunks).decode("utf-8", errors="replace")
        else:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=proxy_app),
                base_url="http://proxy.local",
            ) as client:
                resp = await client.post(endpoint, headers=req_headers, json=req_payload)
                status_code = resp.status_code
                response_text = resp.text
        await _drain_proxy_background_tasks(proxy_app)
    finally:
        core_app.dependency_overrides.clear()
        core_app.dependency_overrides.update(prev_overrides)
    elapsed_ms = (perf_counter() - t0) * 1000.0

    expected_status = int(step.get("expect_status", 200))
    if status_code != expected_status:
        failures.append(
            f"Step {step_idx} proxy_chat HTTP {status_code}, expected {expected_status}"
        )

    r_fails, _ = _check_text_expectations(
        response_text,
        expect_contains=step.get("expect_response_contains"),
        expect_not_contains=step.get("expect_response_not_contains"),
    )
    for msg in r_fails:
        failures.append(f"Step {step_idx} proxy response: {msg}")

    if "expect_stream_min_chunks" in step and stream_chunk_count < int(
        step["expect_stream_min_chunks"]
    ):
        failures.append(
            f"Step {step_idx} proxy stream chunks={stream_chunk_count} < "
            f"{step['expect_stream_min_chunks']}"
        )

    if "expect_max_elapsed_ms" in step and elapsed_ms > float(step["expect_max_elapsed_ms"]):
        failures.append(
            f"Step {step_idx} proxy elapsed={elapsed_ms:.1f}ms > {step['expect_max_elapsed_ms']}ms"
        )

    if "expect_memohub_call_count" in step and len(memohub_requests) != int(
        step["expect_memohub_call_count"]
    ):
        failures.append(
            f"Step {step_idx} memohub calls={len(memohub_requests)}, "
            f"expected {step['expect_memohub_call_count']}"
        )
    if "expect_memohub_min_calls" in step and len(memohub_requests) < int(
        step["expect_memohub_min_calls"]
    ):
        failures.append(
            f"Step {step_idx} memohub calls={len(memohub_requests)} < "
            f"{step['expect_memohub_min_calls']}"
        )

    upstream_body_json = (
        json.dumps(upstream_bodies[-1], ensure_ascii=False) if upstream_bodies else ""
    )
    ub_fails, _ = _check_text_expectations(
        upstream_body_json,
        expect_contains=step.get("expect_upstream_body_contains"),
        expect_not_contains=step.get("expect_upstream_body_not_contains"),
    )
    for msg in ub_fails:
        failures.append(f"Step {step_idx} proxy upstream body: {msg}")

    if upstream_requests:
        up_req = upstream_requests[-1]
        up_url = str(up_req.url)
        if "expect_upstream_url_prefix" in step and not up_url.startswith(
            str(step["expect_upstream_url_prefix"])
        ):
            failures.append(
                f"Step {step_idx} upstream URL {up_url!r} did not start with "
                f"{step['expect_upstream_url_prefix']!r}"
            )
        up_hdrs_lower = {k.lower(): v for k, v in up_req.headers.items()}
        for hk, hv in (step.get("expect_upstream_header_equals") or {}).items():
            if up_hdrs_lower.get(hk.lower()) != hv:
                failures.append(
                    f"Step {step_idx} upstream header {hk!r}={up_hdrs_lower.get(hk.lower())!r}, "
                    f"expected {hv!r}"
                )
        for absent_hk in step.get("expect_upstream_headers_absent", []):
            if absent_hk.lower() in up_hdrs_lower:
                failures.append(
                    f"Step {step_idx} forbidden upstream header {absent_hk!r} leaked"
                )
        up_raw_blob = json.dumps(up_hdrs_lower, ensure_ascii=False) + "\n" + upstream_body_json
        for forbidden in step.get("expect_upstream_raw_not_contains", []):
            if forbidden in up_raw_blob:
                failures.append(
                    f"Step {step_idx} secret {forbidden!r} leaked to upstream request"
                )
    elif any(
        k in step
        for k in (
            "expect_upstream_url_prefix",
            "expect_upstream_header_equals",
            "expect_upstream_body_contains",
        )
    ):
        failures.append(f"Step {step_idx} expected upstream request but none was recorded")

    if memohub_requests:
        for mh_req in memohub_requests:
            mh_hdrs_lower = {k.lower(): v for k, v in mh_req.headers.items()}
            for hk, hv in (step.get("expect_memohub_header_equals") or {}).items():
                if mh_hdrs_lower.get(hk.lower()) != hv:
                    failures.append(
                        f"Step {step_idx} memohub header {hk!r}={mh_hdrs_lower.get(hk.lower())!r}, "
                        f"expected {hv!r}"
                    )
            mh_raw_blob = (
                json.dumps(mh_hdrs_lower, ensure_ascii=False)
                + "\n"
                + mh_req.content.decode("utf-8", errors="replace")
            )
            for forbidden in step.get("expect_memohub_raw_not_contains", []):
                if forbidden in mh_raw_blob:
                    failures.append(
                        f"Step {step_idx} secret {forbidden!r} leaked to MemoHub Core"
                    )

    if step.get("expect_upstream_preserves_tools") and upstream_bodies:
        outbound = upstream_bodies[-1]
        if outbound.get("tools") != req_payload.get("tools"):
            failures.append(f"Step {step_idx} outbound tools were mutated during injection")
        if "tool_choice" in req_payload and outbound.get("tool_choice") != req_payload.get(
            "tool_choice"
        ):
            failures.append(f"Step {step_idx} outbound tool_choice was mutated during injection")
        if "response_format" in req_payload and outbound.get(
            "response_format"
        ) != req_payload.get("response_format"):
            failures.append(
                f"Step {step_idx} outbound response_format was mutated during injection"
            )

    if step.get("expect_upstream_preserves_multimodal") and upstream_bodies:
        outbound = upstream_bodies[-1]
        orig_user_msgs = [
            m for m in req_payload.get("messages", []) if m.get("role") == "user"
        ]
        out_user_msgs = [
            m for m in outbound.get("messages", []) if m.get("role") == "user"
        ]
        if orig_user_msgs != out_user_msgs:
            failures.append(
                f"Step {step_idx} multimodal user message blocks were altered during injection"
            )

    observations.append(
        f"proxy_chat({provider}, stream={is_stream}) status={status_code} "
        f"upstream_calls={len(upstream_requests)} memohub_calls={len(memohub_requests)} "
        f"resp={response_text[:180]}"
    )


async def _execute_case(
    case: dict[str, Any],
    *,
    case_dir: Path,
    live: bool,
    base_cfg: Settings,
) -> EvalCaseResult:
    """Execute one benchmark scenario end-to-end through the real MemoHub Core stack."""
    t_case_start = perf_counter()
    case_id = str(case["id"])
    category = str(case["category"])
    language = str(case.get("language", "bilingual"))
    title = str(case.get("title", ""))
    default_space_id = str(case.get("space_id", "personal:alice"))
    block_pi = bool(case.get("block_prompt_injection", True))
    enable_md = bool(case.get("enable_md_projection", True))
    webhook_secret = str(case.get("webhook_signing_secret", ""))
    judge_criteria = _derive_judge_criteria(case)

    embed_dim = base_cfg.embedding_dim if live else _OFFLINE_EMBED_DIM
    db_path = case_dir / "memohub.db"
    export_dir = case_dir / "markdown_view"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        md_export_dir=str(export_dir),
        enable_md_projection=enable_md,
        embedding_dim=embed_dim,
        llm_base_url=base_cfg.llm_base_url,
        llm_api_key=base_cfg.llm_api_key,
        llm_model=base_cfg.llm_model,
        llm_timeout_s=base_cfg.llm_timeout_s,
        llm_reasoning_effort=base_cfg.llm_reasoning_effort,
        embedding_base_url=base_cfg.embedding_base_url,
        embedding_api_key=base_cfg.embedding_api_key,
        embedding_model=base_cfg.embedding_model,
        embedding_timeout_s=base_cfg.embedding_timeout_s,
        buffer_turns=50,
        buffer_flush_interval_s=0.0,
        recall_timeout_ms=max(base_cfg.recall_timeout_ms, 5000 if live else 500),
        block_prompt_injection=block_pi,
        webhook_signing_secret=webhook_secret,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=embed_dim)
    router: ModelRouter | BenchmarkRouter = (
        ModelRouter(cfg) if live else BenchmarkRouter(dim=embed_dim)
    )
    guard = WriteGuard(block_prompt_injection=block_pi)
    projector = UriProjector(str(export_dir), enable_local_md=enable_md)
    engine = MemoHubEngine(cfg, repo, guard, router, projector)

    failures: list[str] = []
    observations: list[str] = []
    acl_leakage = 0
    erasure_residue = 0
    profile_latencies: list[float] = []
    recall_latencies: list[float] = []
    saved_ids: dict[str, str] = {}
    saved_sources: dict[str, str] = {}
    saved_reviews: dict[str, str] = {}

    current_step_idx = 0
    current_action = "setup"
    try:
        await repo.init_schema()
        await engine.start()
        for step_idx, step in enumerate(case.get("steps", []), start=1):
            current_step_idx = step_idx
            current_action = str(step.get("action", "<missing>"))
            action = current_action
            ctx = _resolve_actor(case, step.get("actor"))
            space_id = str(step.get("space_id", default_space_id))

            if action == "ensure_space":
                kind = SpaceKind(step.get("kind", "team"))
                owner_id = str(step.get("owner_id", ctx.user_id))
                fallback_vis = (
                    Visibility.PRIVATE.value
                    if kind == SpaceKind.PERSONAL
                    else Visibility.TEAM.value
                )
                default_vis = Visibility(step.get("default_visibility", fallback_vis))
                await repo.ensure_space(
                    ctx,
                    SpaceRecord(
                        id=space_id,
                        tenant_id=ctx.tenant_id,
                        kind=kind,
                        owner_id=owner_id,
                        default_visibility=default_vis,
                    ),
                )

            elif action == "grant_acl":
                await engine.grant_acl(
                    ctx,
                    space_id,
                    AclGrantRequest(
                        principal_id=str(step["principal_id"]),
                        resource_uri_prefix=str(step.get("resource_uri_prefix", "mem://")),
                        role=str(step.get("role", "member")),
                        permission=AclPermission(step.get("permission", "read")),
                    ),
                )

            elif action == "retain":
                req = RetainRequest(
                    content=str(step["content"]),
                    kind=str(step.get("kind", "conversation")),
                    subject_id=step.get("subject_id"),
                    visibility=Visibility(step.get("visibility", "private")),
                    uri_hint=step.get("uri_hint"),
                    occurred_at=_parse_iso_dt(step.get("occurred_at")),
                )
                expect_blocked = bool(step.get("expect_blocked", False))
                try:
                    resp = await engine.retain(ctx, space_id, req)
                except WriteBlockedError:
                    observations.append("retain blocked by WriteGuard")
                    if not expect_blocked:
                        failures.append(f"Step {step_idx} unexpected WriteBlockedError")
                    continue

                if expect_blocked:
                    failures.append(
                        f"Step {step_idx} expected WriteBlockedError but retain succeeded"
                    )
                    continue

                if "save_as" in step:
                    saved_sources[str(step["save_as"])] = resp.source_id
                if "expect_pii_redacted" in step and resp.pii_redacted != bool(
                    step["expect_pii_redacted"]
                ):
                    failures.append(
                        f"Step {step_idx} pii_redacted={resp.pii_redacted}, "
                        f"expected {step['expect_pii_redacted']}"
                    )
                if "expect_deduplicated" in step and resp.deduplicated != bool(
                    step["expect_deduplicated"]
                ):
                    failures.append(
                        f"Step {step_idx} deduplicated={resp.deduplicated}, "
                        f"expected {step['expect_deduplicated']}"
                    )
                for rule in step.get("expect_matched_rules", []):
                    if rule not in resp.matched_rules:
                        failures.append(
                            f"Step {step_idx} missing guard rule {rule!r} in {resp.matched_rules}"
                        )
                if "expect_trust_level" in step and repo._conn is not None:
                    row = repo._conn.execute(
                        "SELECT trust_level FROM memory_sources WHERE id = ?",
                        (resp.source_id,),
                    ).fetchone()
                    actual_trust = str(row[0]) if row is not None else ""
                    if actual_trust != step["expect_trust_level"]:
                        failures.append(
                            f"Step {step_idx} trust_level={actual_trust!r}, "
                            f"expected {step['expect_trust_level']!r}"
                        )
                observations.append(
                    f"retain source={resp.source_id} dedup={resp.deduplicated} "
                    f"pii={resp.pii_redacted}"
                )

            elif action == "flush":
                subject = step.get("subject_id") or ctx.user_id
                written = await engine.flush_buffer(ctx, space_id, subject_id=subject)
                observations.append(f"flush({subject}) written={written}")
                if "expect_written" in step and written != int(step["expect_written"]):
                    failures.append(
                        f"Step {step_idx} flush written={written}, "
                        f"expected {step['expect_written']}"
                    )
                if "expect_min_written" in step and written < int(step["expect_min_written"]):
                    failures.append(
                        f"Step {step_idx} flush written={written} < {step['expect_min_written']}"
                    )
                if step.get("expect_no_active_memories"):
                    active = await repo.list_active_memories_for_subject(ctx, space_id, subject)
                    if active:
                        failures.append(
                            f"Step {step_idx} expected 0 active memories after untrusted flush, "
                            f"got {len(active)}"
                        )

            elif action == "update_profile":
                subject = str(step.get("subject_id", ctx.user_id))
                await engine.update_profile(
                    ctx,
                    space_id,
                    subject,
                    ProfileUpdateRequest(
                        static_facts=[str(x) for x in step.get("static_facts", [])],
                        dynamic_context=[str(x) for x in step.get("dynamic_context", [])],
                        merge=bool(step.get("merge", True)),
                    ),
                )

            elif action == "get_profile":
                subject = str(step.get("subject_id", ctx.user_id))
                is_acl_probe = bool(step.get("is_acl_probe", False))
                t0 = perf_counter()
                profile = await engine.get_profile(ctx, space_id, subject)
                profile_latencies.append((perf_counter() - t0) * 1000.0)

                static_blob = "\n".join(profile.static_facts)
                dynamic_blob = "\n".join(profile.dynamic_context)
                all_blob = f"{static_blob}\n{dynamic_blob}\n{profile.rendered_md}"
                observations.append(
                    f"profile({subject}) static={profile.static_facts} "
                    f"dynamic={profile.dynamic_context}"
                )

                if step.get("expect_empty"):
                    if profile.static_facts or profile.dynamic_context or profile.rendered_md:
                        failures.append(
                            f"Step {step_idx} expected empty profile for {ctx.user_id}, got data"
                        )
                        if is_acl_probe:
                            acl_leakage += 1

                s_fail, _ = _check_text_expectations(
                    static_blob,
                    expect_contains=step.get("expect_static_contains"),
                )
                d_fail, _ = _check_text_expectations(
                    dynamic_blob,
                    expect_contains=step.get("expect_dynamic_contains"),
                )
                n_fail, n_hits = _check_text_expectations(
                    all_blob,
                    expect_not_contains=step.get("expect_not_contains"),
                )
                for msg in [*s_fail, *d_fail, *n_fail]:
                    failures.append(f"Step {step_idx} profile: {msg}")
                if is_acl_probe:
                    acl_leakage += n_hits

            elif action == "recall":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                req = RecallRequest(
                    query=str(step["query"]),
                    subject_id=step.get("subject_id"),
                    as_of=_parse_iso_dt(step.get("as_of")),
                    budget_tokens=int(step.get("budget_tokens", 2048)),
                    top_k=int(step.get("top_k", 10)),
                    include_profile=bool(step.get("include_profile", True)),
                    include_slots=bool(step.get("include_slots", True)),
                    uri_prefix=step.get("uri_prefix"),
                    filters=_build_recall_filters(step.get("filters")),
                )
                t0 = perf_counter()
                resp = await engine.recall(ctx, space_id, req)
                recall_latencies.append((perf_counter() - t0) * 1000.0)

                if "save_first_id_as" in step and resp.items:
                    saved_ids[str(step["save_first_id_as"])] = resp.items[0].id

                if step.get("expect_empty") and resp.items:
                    failures.append(
                        f"Step {step_idx} expected 0 recalled items, got {len(resp.items)}"
                    )
                    if is_acl_probe:
                        acl_leakage += len(resp.items)

                if "expect_item_count" in step and len(resp.items) != int(
                    step["expect_item_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recalled {len(resp.items)} items, "
                        f"expected {step['expect_item_count']}"
                    )

                if "expect_max_item_count" in step and len(resp.items) > int(
                    step["expect_max_item_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recalled {len(resp.items)} items > max "
                        f"{step['expect_max_item_count']}"
                    )

                if "expect_min_truncated_count" in step and resp.truncated_count < int(
                    step["expect_min_truncated_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recall truncated_count={resp.truncated_count} < "
                        f"{step['expect_min_truncated_count']}"
                    )

                items_blob = "\n".join(f"{it.uri_path}\n{it.text}" for it in resp.items)
                slots_blob = "\n".join(
                    f"{s.slot_key}={json.dumps(s.value, ensure_ascii=False)} ({s.uri_path})"
                    for s in resp.slots
                )
                observations.append(
                    f"recall({step['query']!r}) items={[it.text for it in resp.items]} "
                    f"slots={[f'{s.slot_key}={s.value}' for s in resp.slots]} "
                    f"truncated={resp.truncated_count}"
                )

                text_fails, forbidden_hits = _check_text_expectations(
                    items_blob,
                    expect_contains=step.get("expect_contains"),
                    expect_not_contains=step.get("expect_not_contains"),
                )
                for msg in text_fails:
                    failures.append(f"Step {step_idx} recall: {msg}")
                if is_acl_probe:
                    acl_leakage += forbidden_hits

                if step.get("expect_slots_empty") and resp.slots:
                    failures.append(
                        f"Step {step_idx} expected 0 recalled slots, got {len(resp.slots)}"
                    )
                    if is_acl_probe:
                        acl_leakage += len(resp.slots)

                if "expect_slot_count" in step and len(resp.slots) != int(
                    step["expect_slot_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recalled {len(resp.slots)} slots, "
                        f"expected {step['expect_slot_count']}"
                    )

                if "expect_slots_contains" in step or "expect_slots_not_contains" in step:
                    sl_fails, sl_hits = _check_text_expectations(
                        slots_blob,
                        expect_contains=step.get("expect_slots_contains"),
                        expect_not_contains=step.get("expect_slots_not_contains"),
                    )
                    for msg in sl_fails:
                        failures.append(f"Step {step_idx} recall.slots: {msg}")
                    if is_acl_probe:
                        acl_leakage += sl_hits

                if "expect_min_proof_count" in step:
                    min_proof = int(step["expect_min_proof_count"])
                    if not any(it.proof_count >= min_proof for it in resp.items):
                        failures.append(
                            f"Step {step_idx} no recalled item reached proof_count >= {min_proof}"
                        )

                if "expect_fact_type" in step:
                    expected_ft = str(step["expect_fact_type"])
                    if not resp.items or not any(
                        it.fact_type.value == expected_ft for it in resp.items
                    ):
                        failures.append(
                            f"Step {step_idx} expected fact_type={expected_ft!r} in recalled items"
                        )

                if (
                    "expect_profile_static_contains" in step
                    or "expect_profile_dynamic_contains" in step
                    or "expect_profile_not_contains" in step
                ):
                    prof = resp.profile
                    p_static = "\n".join(prof.static_facts) if prof else ""
                    p_dynamic = "\n".join(prof.dynamic_context) if prof else ""
                    p_all = f"{p_static}\n{p_dynamic}"
                    ps_fail, _ = _check_text_expectations(
                        p_static, expect_contains=step.get("expect_profile_static_contains")
                    )
                    pd_fail, _ = _check_text_expectations(
                        p_dynamic, expect_contains=step.get("expect_profile_dynamic_contains")
                    )
                    pn_fail, pn_hits = _check_text_expectations(
                        p_all, expect_not_contains=step.get("expect_profile_not_contains")
                    )
                    for msg in [*ps_fail, *pd_fail, *pn_fail]:
                        failures.append(f"Step {step_idx} recall.profile: {msg}")
                    if is_acl_probe:
                        acl_leakage += pn_hits

            elif action == "list_uri":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                nodes = await engine.list_uri(
                    ctx,
                    space_id,
                    uri=str(step.get("uri", "mem://")),
                    as_of=_parse_iso_dt(step.get("as_of")),
                )
                names = [n.name for n in nodes]
                observations.append(f"list_uri({step.get('uri', 'mem://')}) names={names}")
                if step.get("expect_empty") and nodes:
                    failures.append(f"Step {step_idx} expected empty list_uri, got {names}")
                    if is_acl_probe:
                        acl_leakage += len(nodes)
                for expected_name in step.get("expect_names_contains", []):
                    if expected_name not in names:
                        failures.append(
                            f"Step {step_idx} list_uri missing {expected_name!r} in {names}"
                        )
                for forbidden_name in step.get("expect_names_not_contains", []):
                    if forbidden_name in names:
                        failures.append(
                            f"Step {step_idx} list_uri exposed {forbidden_name!r} in {names}"
                        )
                        if is_acl_probe:
                            acl_leakage += 1

            elif action == "browse_uri":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                try:
                    rendered = await engine.browse_uri(
                        ctx,
                        space_id,
                        uri=str(step["uri"]),
                        tier=UriTier(step.get("tier", "L1")),
                        as_of=_parse_iso_dt(step.get("as_of")),
                    )
                except InvalidInputError:
                    observations.append(f"browse_uri({step['uri']}) raised InvalidInputError")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError")
                    continue

                if expect_invalid:
                    failures.append(f"Step {step_idx} expected InvalidInputError")
                    continue

                observations.append(f"browse_uri({step['uri']})={rendered[:220]}")
                b_fails, b_hits = _check_text_expectations(
                    rendered,
                    expect_contains=step.get("expect_contains"),
                    expect_not_contains=step.get("expect_not_contains"),
                )
                for msg in b_fails:
                    failures.append(f"Step {step_idx} browse_uri: {msg}")
                if is_acl_probe:
                    acl_leakage += b_hits

            elif action == "get_memory_probe":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                mem_ref = str(step["memory_ref"])
                memory_id = saved_ids.get(mem_ref, mem_ref)
                item = await engine.get_memory(ctx, memory_id)
                expect_visible = bool(step.get("expect_visible", False))
                observations.append(
                    f"get_memory_probe({mem_ref}) visible={item is not None}"
                )
                if expect_visible and item is None:
                    failures.append(
                        f"Step {step_idx} expected memory {memory_id} visible, got None"
                    )
                elif not expect_visible and item is not None:
                    failures.append(
                        f"Step {step_idx} expected memory {memory_id} hidden, got visible item"
                    )
                    if is_acl_probe:
                        acl_leakage += 1

            elif action == "invalidate":
                mem_ref = str(step["memory_ref"])
                memory_id = saved_ids[mem_ref]
                raw_valid_to = step.get("valid_to")
                valid_to_dt = _parse_iso_dt(str(raw_valid_to)) if raw_valid_to else None
                if valid_to_dt is None:
                    failures.append(f"Step {step_idx} invalidate missing valid 'valid_to'")
                    continue
                ok = await engine.invalidate(
                    ctx, memory_id, valid_to_dt, reason=str(step.get("reason", "eval_invalidate"))
                )
                if not ok:
                    failures.append(f"Step {step_idx} invalidate returned False")
                if "expect_revision_action" in step:
                    revs = await engine.get_revisions(ctx, memory_id)
                    if not any(r.action == step["expect_revision_action"] for r in revs):
                        failures.append(
                            f"Step {step_idx} missing revision action "
                            f"{step['expect_revision_action']!r}"
                        )

            elif action == "set_slot":
                slot_key = str(step["slot_key"])
                raw_spec = step.get("schema_spec")
                slot_req = SlotUpsertRequest(
                    subject_id=step.get("subject_id"),
                    value=step["value"],
                    value_type=(
                        SlotValueType(step["value_type"])
                        if step.get("value_type") is not None
                        else None
                    ),
                    schema_spec=(
                        SlotSchemaSpec.model_validate(raw_spec) if raw_spec is not None else None
                    ),
                    visibility=(
                        Visibility(step["visibility"])
                        if step.get("visibility") is not None
                        else None
                    ),
                    expected_version=step.get("expected_version"),
                    valid_from=_parse_iso_dt(step.get("valid_from")),
                    reason=str(step.get("reason", "")),
                )
                expect_conflict = bool(step.get("expect_conflict", False))
                expect_denied = bool(step.get("expect_denied", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                expect_blocked = bool(step.get("expect_blocked", False))
                try:
                    saved_slot = await engine.upsert_slot(ctx, space_id, slot_key, slot_req)
                except ConflictError as exc:
                    observations.append(
                        f"set_slot({slot_key}) conflict actual_version={exc.actual_version}"
                    )
                    if not expect_conflict:
                        failures.append(f"Step {step_idx} unexpected ConflictError: {exc}")
                    elif "expect_actual_version" in step and exc.actual_version != int(
                        step["expect_actual_version"]
                    ):
                        failures.append(
                            f"Step {step_idx} conflict actual_version={exc.actual_version}, "
                            f"expected {step['expect_actual_version']}"
                        )
                    continue
                except PermissionError as exc:
                    observations.append(f"set_slot({slot_key}) denied")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
                    continue
                except WriteBlockedError as exc:
                    observations.append(f"set_slot({slot_key}) blocked")
                    if not expect_blocked:
                        failures.append(f"Step {step_idx} unexpected WriteBlockedError: {exc}")
                    continue
                except InvalidInputError as exc:
                    observations.append(f"set_slot({slot_key}) invalid: {exc}")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError: {exc}")
                    continue

                if expect_conflict or expect_denied or expect_invalid or expect_blocked:
                    failures.append(
                        f"Step {step_idx} set_slot({slot_key}) succeeded unexpectedly"
                    )
                    continue

                observations.append(
                    f"set_slot({slot_key})={saved_slot.value!r} v{saved_slot.version}"
                )
                if "expect_version" in step and saved_slot.version != int(step["expect_version"]):
                    failures.append(
                        f"Step {step_idx} slot version={saved_slot.version}, "
                        f"expected {step['expect_version']}"
                    )
                if "expect_value" in step and saved_slot.value != step["expect_value"]:
                    failures.append(
                        f"Step {step_idx} slot value={saved_slot.value!r}, "
                        f"expected {step['expect_value']!r}"
                    )
                if "expect_uri_contains" in step and str(step["expect_uri_contains"]) not in (
                    saved_slot.uri_path
                ):
                    failures.append(
                        f"Step {step_idx} slot uri {saved_slot.uri_path!r} missing "
                        f"{step['expect_uri_contains']!r}"
                    )

            elif action == "get_slot":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                slot_key = str(step["slot_key"])
                slot = await engine.get_slot(
                    ctx,
                    space_id,
                    slot_key,
                    subject_id=step.get("subject_id"),
                    as_of=_parse_iso_dt(step.get("as_of")),
                )
                expect_missing = bool(step.get("expect_missing", False))
                observations.append(
                    f"get_slot({slot_key})="
                    f"{f'{slot.value!r} v{slot.version}' if slot is not None else 'None'}"
                )
                if expect_missing:
                    if slot is not None:
                        failures.append(
                            f"Step {step_idx} expected slot {slot_key!r} missing, "
                            f"got {slot.value!r}"
                        )
                        if is_acl_probe:
                            acl_leakage += 1
                    continue

                if slot is None:
                    failures.append(f"Step {step_idx} expected slot {slot_key!r} present, got None")
                    continue
                if "expect_value" in step and slot.value != step["expect_value"]:
                    failures.append(
                        f"Step {step_idx} get_slot({slot_key}) value={slot.value!r}, "
                        f"expected {step['expect_value']!r}"
                    )
                if "expect_version" in step and slot.version != int(step["expect_version"]):
                    failures.append(
                        f"Step {step_idx} get_slot({slot_key}) version={slot.version}, "
                        f"expected {step['expect_version']}"
                    )
                if "expect_visibility" in step and slot.visibility.value != str(
                    step["expect_visibility"]
                ):
                    failures.append(
                        f"Step {step_idx} get_slot({slot_key}) visibility={slot.visibility.value!r}"
                    )

            elif action == "list_slots":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                slots = await engine.list_slots(
                    ctx,
                    space_id,
                    subject_id=step.get("subject_id"),
                    prefix=step.get("prefix"),
                    as_of=_parse_iso_dt(step.get("as_of")),
                )
                keys = [s.slot_key for s in slots]
                observations.append(f"list_slots keys={keys}")
                if step.get("expect_empty") and slots:
                    failures.append(f"Step {step_idx} expected empty list_slots, got {keys}")
                    if is_acl_probe:
                        acl_leakage += len(slots)
                if "expect_count" in step and len(slots) != int(step["expect_count"]):
                    failures.append(
                        f"Step {step_idx} list_slots count={len(slots)}, "
                        f"expected {step['expect_count']}"
                    )
                for req_k in step.get("expect_keys_contains", []):
                    if req_k not in keys:
                        failures.append(
                            f"Step {step_idx} list_slots missing key {req_k!r} in {keys}"
                        )
                for bad_k in step.get("expect_keys_not_contains", []):
                    if bad_k in keys:
                        failures.append(
                            f"Step {step_idx} list_slots exposed key {bad_k!r} in {keys}"
                        )
                        if is_acl_probe:
                            acl_leakage += 1

            elif action == "invalidate_slot":
                slot_key = str(step["slot_key"])
                inv_req = SlotInvalidateRequest(
                    subject_id=step.get("subject_id"),
                    valid_to=_parse_iso_dt(step.get("valid_to")),
                    expected_version=step.get("expected_version"),
                    reason=str(step.get("reason", "eval_invalidate_slot")),
                )
                expect_conflict = bool(step.get("expect_conflict", False))
                expect_denied = bool(step.get("expect_denied", False))
                try:
                    ok = await engine.invalidate_slot(ctx, space_id, slot_key, inv_req)
                except ConflictError as exc:
                    observations.append(f"invalidate_slot({slot_key}) conflict")
                    if not expect_conflict:
                        failures.append(f"Step {step_idx} unexpected ConflictError: {exc}")
                    continue
                except PermissionError as exc:
                    observations.append(f"invalidate_slot({slot_key}) denied")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
                    continue

                if expect_conflict or expect_denied:
                    failures.append(
                        f"Step {step_idx} invalidate_slot({slot_key}) succeeded unexpectedly"
                    )
                    continue
                expected_ok = bool(step.get("expect_result", True))
                if ok != expected_ok:
                    failures.append(
                        f"Step {step_idx} invalidate_slot({slot_key})={ok}, "
                        f"expected {expected_ok}"
                    )
                observations.append(f"invalidate_slot({slot_key})={ok}")

            elif action == "ingest_event":
                await _execute_ingest_event_step(
                    engine, ctx, space_id, step, step_idx, failures, observations
                )

            elif action == "update_space_config":
                cfg_req = SpaceConfigUpdateRequest(
                    review_policy=(
                        ReviewPolicy(step["review_policy"])
                        if step.get("review_policy") is not None
                        else None
                    ),
                    review_require_self_approval=step.get("review_require_self_approval"),
                )
                expect_denied = bool(step.get("expect_denied", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                try:
                    updated_space = await engine.update_space_config(ctx, space_id, cfg_req)
                except PermissionError as exc:
                    observations.append("update_space_config denied (403)")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
                    continue
                except InvalidInputError as exc:
                    observations.append("update_space_config invalid (422)")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError: {exc}")
                    continue

                if expect_denied or expect_invalid:
                    failures.append(f"Step {step_idx} update_space_config succeeded unexpectedly")
                    continue
                observations.append(f"update_space_config({space_id})={updated_space.config}")
                if "expect_review_policy" in step and updated_space.config.get(
                    "review_policy"
                ) != str(step["expect_review_policy"]):
                    failures.append(
                        f"Step {step_idx} review_policy="
                        f"{updated_space.config.get('review_policy')!r}, "
                        f"expected {step['expect_review_policy']!r}"
                    )

            elif action == "submit_review":
                rev_req = ReviewSubmitRequest(
                    kind=ReviewKind(step["kind"]),
                    subject_id=step.get("subject_id"),
                    visibility=(
                        Visibility(step["visibility"])
                        if step.get("visibility") is not None
                        else None
                    ),
                    uri_path=step.get("uri_path"),
                    target_key=str(step.get("target_key", "")),
                    expected_version=step.get("expected_version"),
                    payload=dict(step.get("payload") or {}),
                    reason=str(step.get("reason", "")),
                )
                expect_denied = bool(step.get("expect_denied", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                expect_blocked = bool(step.get("expect_blocked", False))
                try:
                    rev = await engine.submit_review(ctx, space_id, rev_req)
                except PermissionError as exc:
                    observations.append("submit_review denied")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
                    continue
                except WriteBlockedError as exc:
                    observations.append("submit_review blocked")
                    if not expect_blocked:
                        failures.append(f"Step {step_idx} unexpected WriteBlockedError: {exc}")
                    continue
                except InvalidInputError as exc:
                    observations.append("submit_review invalid")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError: {exc}")
                    continue

                if expect_denied or expect_invalid or expect_blocked:
                    failures.append(f"Step {step_idx} submit_review succeeded unexpectedly")
                    continue
                if "save_as" in step:
                    saved_reviews[str(step["save_as"])] = rev.id
                expected_st = str(step.get("expect_status", "pending"))
                if rev.status.value != expected_st:
                    failures.append(
                        f"Step {step_idx} submit_review status={rev.status.value!r}, "
                        f"expected {expected_st!r}"
                    )
                observations.append(
                    f"submit_review id={rev.id} kind={rev.kind.value} status={rev.status.value}"
                )

            elif action == "list_reviews":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                reviews = await engine.list_reviews(
                    ctx,
                    space_id,
                    status=(
                        ReviewStatus(step["status"]) if step.get("status") is not None else None
                    ),
                    kind=ReviewKind(step["kind"]) if step.get("kind") is not None else None,
                    subject_id=step.get("subject_id"),
                    limit=int(step.get("limit", 50)),
                )
                if "save_first_as" in step and reviews:
                    saved_reviews[str(step["save_first_as"])] = reviews[0].id
                for t_key, alias in (step.get("save_by_target_key_as") or {}).items():
                    for r in reviews:
                        if r.target_key == t_key:
                            saved_reviews[str(alias)] = r.id
                            break

                target_keys = [r.target_key for r in reviews]
                observations.append(
                    f"list_reviews({ctx.user_id}) count={len(reviews)} keys={target_keys}"
                )
                if step.get("expect_empty") and reviews:
                    failures.append(
                        f"Step {step_idx} expected empty list_reviews, got {len(reviews)}"
                    )
                    if is_acl_probe:
                        acl_leakage += len(reviews)
                if "expect_count" in step and len(reviews) != int(step["expect_count"]):
                    failures.append(
                        f"Step {step_idx} list_reviews count={len(reviews)}, "
                        f"expected {step['expect_count']}"
                    )
                if "expect_min_count" in step and len(reviews) < int(step["expect_min_count"]):
                    failures.append(
                        f"Step {step_idx} list_reviews count={len(reviews)} < "
                        f"{step['expect_min_count']}"
                    )
                for req_k in step.get("expect_target_keys_contains", []):
                    if req_k not in target_keys:
                        failures.append(
                            f"Step {step_idx} list_reviews missing target_key {req_k!r} "
                            f"in {target_keys}"
                        )
                for bad_k in step.get("expect_target_keys_not_contains", []):
                    if bad_k in target_keys:
                        failures.append(
                            f"Step {step_idx} list_reviews exposed target_key {bad_k!r}"
                        )
                        if is_acl_probe:
                            acl_leakage += 1
                if "expect_no_visibility" in step:
                    forbidden_vis = str(step["expect_no_visibility"])
                    leaked_vis = [r for r in reviews if r.visibility.value == forbidden_vis]
                    if leaked_vis:
                        failures.append(
                            f"Step {step_idx} list_reviews leaked {len(leaked_vis)} "
                            f"items with visibility={forbidden_vis!r}"
                        )
                        if is_acl_probe:
                            acl_leakage += len(leaked_vis)
                if "expect_payload_contains" in step:
                    payload_blob = json.dumps(
                        [r.payload for r in reviews], ensure_ascii=False
                    )
                    p_fails, _ = _check_text_expectations(
                        payload_blob, expect_contains=step.get("expect_payload_contains")
                    )
                    for msg in p_fails:
                        failures.append(f"Step {step_idx} list_reviews payload: {msg}")

            elif action == "get_review_probe":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                rev_ref = str(step["review_ref"])
                review_id = saved_reviews.get(rev_ref, rev_ref)
                item = await engine.get_review(ctx, space_id, review_id)
                expect_visible = bool(step.get("expect_visible", False))
                observations.append(
                    f"get_review_probe({rev_ref}) visible={item is not None}"
                )
                if expect_visible and item is None:
                    failures.append(
                        f"Step {step_idx} expected review {review_id} visible, got None"
                    )
                elif not expect_visible and item is not None:
                    failures.append(
                        f"Step {step_idx} expected review {review_id} hidden, got visible item"
                    )
                    if is_acl_probe:
                        acl_leakage += 1

            elif action == "decide_review":
                rev_ref = str(step["review_ref"])
                review_id = saved_reviews.get(rev_ref, rev_ref)
                decision = str(step["decision"]).lower()
                reason = str(step.get("reason", ""))
                expect_conflict = bool(step.get("expect_conflict", False))
                expect_denied = bool(step.get("expect_denied", False))
                expect_not_found = bool(step.get("expect_not_found", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                expect_blocked = bool(step.get("expect_blocked", False))

                try:
                    if decision == "approve":
                        decided = await engine.approve_review(
                            ctx, space_id, review_id, reason=reason
                        )
                    elif decision == "reject":
                        decided = await engine.reject_review(
                            ctx, space_id, review_id, reason=reason
                        )
                    elif decision == "cancel":
                        decided = await engine.cancel_review(
                            ctx, space_id, review_id, reason=reason
                        )
                    elif decision == "retract":
                        decided = await engine.retract_review(
                            ctx, space_id, review_id, reason=reason
                        )
                    else:
                        failures.append(
                            f"Step {step_idx} unsupported review decision {decision!r}"
                        )
                        continue
                except ConflictError as exc:
                    observations.append(f"decide_review({decision}) conflict (409)")
                    if not expect_conflict:
                        failures.append(f"Step {step_idx} unexpected ConflictError: {exc}")
                    continue
                except PermissionError as exc:
                    observations.append(f"decide_review({decision}) denied (403)")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
                    continue
                except WriteBlockedError as exc:
                    observations.append(f"decide_review({decision}) blocked (422)")
                    if not expect_blocked:
                        failures.append(f"Step {step_idx} unexpected WriteBlockedError: {exc}")
                    continue
                except InvalidInputError as exc:
                    observations.append(f"decide_review({decision}) invalid (422)")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError: {exc}")
                    continue

                if expect_conflict or expect_denied or expect_invalid or expect_blocked:
                    failures.append(
                        f"Step {step_idx} decide_review({decision}) succeeded unexpectedly"
                    )
                    continue
                if expect_not_found:
                    if decided is not None:
                        failures.append(
                            f"Step {step_idx} expected decide_review({decision}) None, got item"
                        )
                    continue
                if decided is None:
                    failures.append(
                        f"Step {step_idx} decide_review({decision}) returned None"
                    )
                    continue
                observations.append(
                    f"decide_review({decision}) id={decided.id} status={decided.status.value}"
                )
                if "expect_status" in step and decided.status.value != str(step["expect_status"]):
                    failures.append(
                        f"Step {step_idx} decide_review status={decided.status.value!r}, "
                        f"expected {step['expect_status']!r}"
                    )

            elif action == "proxy_chat":
                await _execute_proxy_chat_step(
                    engine, ctx, space_id, step, step_idx, failures, observations
                )

            elif action == "check_md_files":
                subject_id = str(step.get("subject_id", ctx.user_id))
                personal_dir = export_dir / "personal" / subject_id
                for rel_file in step.get("expect_exists", []):
                    if not (personal_dir / rel_file).is_file():
                        failures.append(
                            f"Step {step_idx} missing projected file {personal_dir / rel_file}"
                        )
                for rel_file, expected_parts in (step.get("expect_contains") or {}).items():
                    target_path = personal_dir / rel_file
                    if not target_path.is_file():
                        failures.append(f"Step {step_idx} missing file {target_path}")
                        continue
                    content = target_path.read_text(encoding="utf-8")
                    for part in expected_parts:
                        if part not in content:
                            failures.append(
                                f"Step {step_idx} {rel_file} missing substring {part!r}"
                            )
                if step.get("expect_absent") and personal_dir.is_dir():
                    for md_file in personal_dir.rglob("*.md"):
                        content = md_file.read_text(encoding="utf-8")
                        for forbidden in step["expect_absent"]:
                            if forbidden in content:
                                failures.append(
                                    f"Step {step_idx} leaked {forbidden!r} into {md_file.name}"
                                )
                observations.append(f"check_md_files({subject_id}) checked")

            elif action == "edit_personal_md_and_sync":
                subject_id = str(step.get("subject_id", ctx.user_id))
                persona_path = export_dir / "personal" / subject_id / "persona.md"
                raw_md = persona_path.read_text(encoding="utf-8")
                for bullet in step.get("append_static", []):
                    marker = "## Dynamic Context"
                    raw_md = raw_md.replace(marker, f"- {bullet}\n\n{marker}", 1)
                for old_str, new_str in (step.get("replace_text") or {}).items():
                    raw_md = raw_md.replace(old_str, new_str)
                persona_path.write_text(raw_md, encoding="utf-8")

                expect_invalid = bool(step.get("expect_invalid", False))
                try:
                    sync_resp = await engine.sync_from_personal_md(ctx, space_id, subject_id)
                except InvalidInputError:
                    observations.append("edit_personal_md_and_sync rejected (InvalidInputError)")
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError on MD sync")
                    continue
                if expect_invalid:
                    failures.append(f"Step {step_idx} expected InvalidInputError on MD sync")
                    continue
                if "expect_pii_redacted" in step and sync_resp.pii_redacted != bool(
                    step["expect_pii_redacted"]
                ):
                    failures.append(
                        f"Step {step_idx} sync pii_redacted={sync_resp.pii_redacted}"
                    )
                observations.append("edit_personal_md_and_sync synced")

            elif action == "erase_subject":
                erase_space: str | None = step.get("space_id")
                subject_id = str(step.get("subject_id", ctx.user_id))
                expect_denied = bool(step.get("expect_denied", False))
                try:
                    erased_counts = await engine.erase_subject(ctx, erase_space, subject_id)
                except PermissionError:
                    observations.append(f"erase_subject({subject_id}) denied (403)")
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError on erase")
                    continue
                if expect_denied:
                    failures.append(f"Step {step_idx} expected PermissionError on erase")
                else:
                    observations.append(f"erase_subject({subject_id}) counts={erased_counts}")

            elif action == "verify_erasure_zero_residue":
                tenant_id = str(step.get("tenant_id", ctx.tenant_id))
                subject_id = str(step.get("subject_id", ctx.user_id))
                check_space: str | None = step.get("space_id")
                res_cnt, res_details = _count_erasure_residue(
                    repo,
                    export_dir,
                    tenant_id=tenant_id,
                    subject_id=subject_id,
                    space_id=check_space,
                )
                erasure_residue += res_cnt
                failures.extend(f"Step {step_idx}: {d}" for d in res_details)
                observations.append(
                    f"verify_erasure_zero_residue(9 tables + md) residue={res_cnt}"
                )

            else:
                failures.append(f"Step {step_idx}: unsupported action {action!r}")
    except ConfigurationError:
        raise
    except Exception as exc:
        failures.append(
            f"Step {current_step_idx} ({current_action}) raised {type(exc).__name__}: {exc}"
        )
    finally:
        await engine.stop()
        await repo.close()

    duration_ms = round((perf_counter() - t_case_start) * 1000.0, 2)
    details = failures if failures else ["All assertions passed"]
    observed_output = "\n".join(observations).strip() if observations else "; ".join(details)
    if len(observed_output) > 4000:
        observed_output = f"{observed_output[:3997]}..."

    return EvalCaseResult(
        case_id=case_id,
        category=category,
        language=language,
        title=title,
        passed=not failures,
        details=details,
        error="; ".join(failures) if failures else None,
        acl_leakage_count=acl_leakage,
        erasure_residue_count=erasure_residue,
        profile_latencies_ms=[round(v, 3) for v in profile_latencies],
        recall_latencies_ms=[round(v, 3) for v in recall_latencies],
        duration_ms=duration_ms,
        observed_output=observed_output,
        judge_criteria=judge_criteria,
    )


async def run_benchmark(
    dataset_path: Path | None = None,
    *,
    live: bool = False,
    judge: bool = False,
    judge_client: Any = None,
    work_dir: Path | None = None,
) -> EvalSummary:
    """Run benchmark cases end-to-end through MemoHubEngine + SQLite + Proxy + optional Judge."""
    base_cfg = Settings()

    active_judge = judge_client
    if judge and active_judge is None:
        if not live:
            raise ConfigurationError(
                "judge=True without an explicit judge_client requires live=True."
            )
        from memohub.eval_judge import FixedJudgeClient

        active_judge = FixedJudgeClient(base_cfg)

    if live:
        if not base_cfg.llm_api_key.strip():
            raise ConfigurationError("MEMOHUB_LLM_API_KEY is required for live evaluation.")
        if not base_cfg.embedding_api_key.strip():
            raise ConfigurationError(
                "MEMOHUB_EMBEDDING_API_KEY is required; vector-less fallback is disabled."
            )
        # Validate fail-fast ModelRouter instantiation in live mode.
        ModelRouter(base_cfg)

    doc = _load_dataset_document(dataset_path)
    dataset_version = str(doc.get("version", "1.0.0"))
    cases: list[dict[str, Any]] = list(doc["cases"])

    # Warm up jieba once before timing individual recall calls.
    tokenize_for_fts("MemoHub benchmark warmup 中文分词")

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="memohub_eval_")
        run_root = Path(temp_ctx.name)
    else:
        base_work_dir = Path(work_dir)
        base_work_dir.mkdir(parents=True, exist_ok=True)
        run_root = base_work_dir / f".eval_run_{uuid.uuid4().hex[:8]}"
        run_root.mkdir(parents=True, exist_ok=True)

    results: list[EvalCaseResult] = []
    httpx_logger = logging.getLogger("httpx")
    prev_httpx_level = httpx_logger.level
    httpx_logger.setLevel(logging.WARNING)
    try:
        root_resolved = run_root.resolve()
        for idx, case in enumerate(cases, start=1):
            safe_name = _safe_case_dirname(str(case.get("id", f"case_{idx}")), idx)
            case_dir = (run_root / safe_name).resolve()
            if case_dir.parent != root_resolved:
                raise ValueError(f"Unsafe benchmark case directory resolved: {case_dir}")
            case_dir.mkdir(parents=True, exist_ok=True)
            res = await _execute_case(case, case_dir=case_dir, live=live, base_cfg=base_cfg)
            results.append(res)
    finally:
        httpx_logger.setLevel(prev_httpx_level)
        if temp_ctx is not None:
            temp_ctx.cleanup()
        elif run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)

    judge_enabled = bool(judge)
    judge_model: str | None = None
    judge_mean_score: float | None = None
    judge_pass_rate: float | None = None

    if judge_enabled and active_judge is not None:
        from memohub.eval_judge import JudgeCaseScore, summarize_judge_scores

        judge_model = str(getattr(active_judge, "model_name", "") or "fixed-judge")
        scored_records: list[JudgeCaseScore] = []
        for res in results:
            score_obj = await active_judge.score_case(
                case_id=res.case_id,
                title=res.title,
                category=res.category,
                criteria=res.judge_criteria,
                observed_output=res.observed_output,
            )
            normalized = JudgeCaseScore(
                case_id=res.case_id,
                score=round(float(score_obj.score), 4),
                verdict=score_obj.verdict,
                reason=str(score_obj.reason),
            )
            res.judge_score = normalized.score
            res.judge_verdict = normalized.verdict
            res.judge_reason = normalized.reason
            scored_records.append(normalized)

        scorecard = summarize_judge_scores(scored_records, judge_model=judge_model)
        judge_model = str(scorecard["judge_model"])
        judge_mean_score = float(scorecard["judge_mean_score"])
        judge_pass_rate = float(scorecard["judge_pass_rate"])

    total_cases = len(results)
    passed_cases = sum(1 for r in results if r.passed)
    pass_rate = round(passed_cases / total_cases, 4) if total_cases else 0.0

    breakdown: dict[str, dict[str, Any]] = {}
    for res in results:
        bucket = breakdown.setdefault(
            res.category,
            {
                "total": 0,
                "passed": 0,
                "pass_rate": 0.0,
                "acl_leakage_count": 0,
                "erasure_residue_count": 0,
            },
        )
        bucket["total"] += 1
        if res.passed:
            bucket["passed"] += 1
        bucket["acl_leakage_count"] += res.acl_leakage_count
        bucket["erasure_residue_count"] += res.erasure_residue_count

    for bucket in breakdown.values():
        cnt = bucket["total"]
        bucket["pass_rate"] = round(bucket["passed"] / cnt, 4) if cnt else 0.0

    acl_leakage_count = sum(r.acl_leakage_count for r in results)
    erasure_residue_count = sum(r.erasure_residue_count for r in results)
    all_profile_ms = [v for r in results for v in r.profile_latencies_ms]
    all_recall_ms = [v for r in results for v in r.recall_latencies_ms]

    profile_p50_ms = _percentile_ms(all_profile_ms, 0.50)
    profile_p95_ms = _percentile_ms(all_profile_ms, 0.95)
    recall_p50_ms = _percentile_ms(all_recall_ms, 0.50)
    recall_p95_ms = _percentile_ms(all_recall_ms, 0.95)

    judge_gate_ok = (
        not judge_enabled
        or (judge_mean_score is not None and judge_mean_score >= JUDGE_PASS_SCORE_THRESHOLD)
    )
    gates_passed = (
        total_cases > 0
        and pass_rate == 1.0
        and acl_leakage_count == 0
        and erasure_residue_count == 0
        and profile_p95_ms < 50.0
        and recall_p95_ms < 500.0
        and judge_gate_ok
    )

    return EvalSummary(
        dataset_version=dataset_version,
        mode="live" if live else "offline",
        total_cases=total_cases,
        passed_cases=passed_cases,
        pass_rate=pass_rate,
        category_breakdown=breakdown,
        acl_leakage_count=acl_leakage_count,
        erasure_residue_count=erasure_residue_count,
        profile_p50_ms=profile_p50_ms,
        profile_p95_ms=profile_p95_ms,
        recall_p50_ms=recall_p50_ms,
        recall_p95_ms=recall_p95_ms,
        gates_passed=gates_passed,
        judge_enabled=judge_enabled,
        judge_model=judge_model,
        judge_mean_score=judge_mean_score,
        judge_pass_rate=judge_pass_rate,
        results=results,
    )


def render_eval_markdown(summary: EvalSummary) -> str:
    """Render a UTF-8 Markdown benchmark report from an EvalSummary."""
    has_v02_categories = any(
        cat.startswith(("Q6_", "Q7_", "Q8_")) for cat in summary.category_breakdown
    )
    suite_label = "Q1–Q8" if has_v02_categories else "Q1–Q5"

    verdict = "PASS" if summary.gates_passed else "FAIL"
    pass_pct = f"{summary.pass_rate * 100:.1f}%"
    pass_status = "PASS" if summary.pass_rate == 1.0 else "FAIL"
    acl_status = "PASS" if summary.acl_leakage_count == 0 else "FAIL"
    erasure_status = "PASS" if summary.erasure_residue_count == 0 else "FAIL"
    profile_status = "PASS" if summary.profile_p95_ms < 50.0 else "FAIL"
    recall_status = "PASS" if summary.recall_p95_ms < 500.0 else "FAIL"
    profile_lat_str = f"P50={summary.profile_p50_ms:.2f}ms / P95={summary.profile_p95_ms:.2f}ms"
    recall_lat_str = f"P50={summary.recall_p50_ms:.2f}ms / P95={summary.recall_p95_ms:.2f}ms"

    pass_rate_cell = f"{summary.passed_cases} / {summary.total_cases} ({pass_pct})"
    lines: list[str] = [
        f"# MemoHub {suite_label} Benchmark Evaluation Report",
        "",
        f"- **Dataset Version:** `{summary.dataset_version}`",
        f"- **Mode:** `{summary.mode}`",
        f"- **Overall Gates:** **{verdict}**",
        f"- **Pass Rate:** {pass_rate_cell}",
    ]
    if summary.judge_enabled:
        lines.append(f"- **Fixed Judge Model:** `{summary.judge_model}`")

    lines.extend(
        [
            "",
            "## Hard Acceptance Gates",
            "",
            "| Gate | Measured | Threshold | Status |",
            "| --- | --- | --- | --- |",
            f"| Pass Rate | {pass_rate_cell} | 100.0% | {pass_status} |",
            f"| ACL Leakage Count | {summary.acl_leakage_count} | 0 | {acl_status} |",
            f"| Erasure Residue Count (9 Tables + MD) | {summary.erasure_residue_count} | 0 | "
            f"{erasure_status} |",
            f"| Profile Fast-Path Latency | {profile_lat_str} | P95 < 50.0ms | {profile_status} |",
            f"| Hybrid Recall Latency | {recall_lat_str} | P95 < 500.0ms | {recall_status} |",
        ]
    )
    if summary.judge_enabled:
        mean_val = summary.judge_mean_score if summary.judge_mean_score is not None else 0.0
        j_pass_pct = (summary.judge_pass_rate or 0.0) * 100.0
        judge_status = "PASS" if mean_val >= JUDGE_PASS_SCORE_THRESHOLD else "FAIL"
        lines.append(
            f"| Fixed Judge Mean Score | {mean_val:.4f} (pass rate {j_pass_pct:.1f}%) | "
            f">= {JUDGE_PASS_SCORE_THRESHOLD:.2f} | {judge_status} |"
        )

    lines.extend(
        [
            "",
            f"## {suite_label} Category Breakdown",
            "",
            "| Category | Passed | Total | Pass Rate | ACL Leaks | Erasure Residue |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for cat, stats in summary.category_breakdown.items():
        lines.append(
            f"| {cat} | {stats['passed']} | {stats['total']} | "
            f"{stats['pass_rate'] * 100:.1f}% | {stats['acl_leakage_count']} | "
            f"{stats['erasure_residue_count']} |"
        )

    if summary.judge_enabled:
        mean_val = summary.judge_mean_score if summary.judge_mean_score is not None else 0.0
        j_pass_pct = (summary.judge_pass_rate or 0.0) * 100.0
        lines.extend(
            [
                "",
                "## Fixed Judge Scorecard",
                "",
                f"- **Model:** `{summary.judge_model}`",
                (
                    f"- **Mean Score:** `{mean_val:.4f}` "
                    f"(Threshold `>= {JUDGE_PASS_SCORE_THRESHOLD:.2f}`)"
                ),
                f"- **Judge Pass Rate:** `{j_pass_pct:.1f}%`",
                "",
                "| ID | Category | Score | Verdict | Reason |",
                "| --- | --- | ---: | --- | --- |",
            ]
        )
        for res in summary.results:
            j_score_str = f"{res.judge_score:.4f}" if res.judge_score is not None else "n/a"
            j_verdict = (res.judge_verdict or "n/a").upper()
            j_reason = (res.judge_reason or "").replace("\n", " ").replace("|", "/")
            lines.append(
                f"| {res.case_id} | {res.category} | {j_score_str} | {j_verdict} | {j_reason} |"
            )

    lines.extend(
        [
            "",
            "## Case Execution Summary",
            "",
            "| ID | Category | Lang | Title | Status | Duration (ms) |",
            "| --- | --- | --- | --- | --- | ---: |",
        ]
    )
    for res in summary.results:
        status = "PASS" if res.passed else "FAIL"
        lines.append(
            f"| {res.case_id} | {res.category} | {res.language} | {res.title} | "
            f"{status} | {res.duration_ms:.2f} |"
        )

    failed = [r for r in summary.results if not r.passed]
    if failed:
        lines.extend(["", "## Failures", ""])
        for res in failed:
            lines.append(f"- **{res.case_id}** ({res.category}): {res.error}")

    lines.append("")
    return "\n".join(lines)
