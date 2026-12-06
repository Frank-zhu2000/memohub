"""Offline deterministic, fail-fast live, and Fixed Judge Q1-Q24 benchmark runner for MemoHub."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import io
import json
import logging
import math
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote

import httpx
from fastapi import Request
from pydantic import BaseModel, Field

from memohub.config import Settings
from memohub.core.attachment_store import (
    ATTACHMENT_CIPHERTEXT_MAGIC,
    LocalAttachmentBlobStore,
    S3AttachmentBlobStore,
    decrypt_with_subject_dek,
)
from memohub.core.cache_lock import (
    InProcessDistributedLock,
    InProcessHotCache,
    build_cache_and_lock,
)
from memohub.core.cold_archive import (
    ARCHIVE_CIPHERTEXT_MAGIC,
    ColdArchiveBackend,
    build_archive_backend,
)
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.kms import LocalMasterKeyProvider, build_kms_provider
from memohub.core.llm_router import ModelRouter
from memohub.core.metrics import PROMETHEUS_CONTENT_TYPE
from memohub.core.multimodal_parsers import ParserRegistry
from memohub.core.quota_cost import ModelPricingTable
from memohub.core.rerank_client import RerankClient
from memohub.core.tracing import OtlpHttpTracer, build_tracer, sanitize_span_attributes
from memohub.core.uri_projector import UriProjector
from memohub.eval_diagnoser import (
    EvalDiagnosisReport,
    diagnose_eval_summary,
    render_diagnosis_markdown,
)
from memohub.exceptions import (
    ArchiveIntegrityError,
    ConfigurationError,
    ConflictError,
    CryptoShreddedError,
    InvalidInputError,
    QuotaExceededError,
    WriteBlockedError,
)
from memohub.models import (
    AclGrantRequest,
    AclPermission,
    ArchiveRequest,
    CompactContextRequest,
    CompactionMessage,
    ConsolidatedObservation,
    ConsolidationResult,
    DreamRequest,
    EntityAliasCreateRequest,
    ErasureExecuteRequest,
    ExtractedFact,
    ExtractionResult,
    FactType,
    GrepRequest,
    LinkType,
    MemoryFeedbackRequest,
    MemoryInvalidateRequest,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryRollbackRequest,
    MemorySource,
    MemoryStatus,
    MemoryUpdateRequest,
    MentalModelCreateRequest,
    ProfileUpdateRequest,
    RecallFilters,
    RecallRequest,
    ReExtractRequest,
    ReflectRequest,
    ReflectSynthesisResult,
    RequestContext,
    RetainRequest,
    ReviewKind,
    ReviewPolicy,
    ReviewStatus,
    ReviewSubmitRequest,
    ScopedApiKeyCreateRequest,
    SemanticForgetRequest,
    SlotInvalidateRequest,
    SlotProposal,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceRecord,
    SyncCursorUpsertRequest,
    TenantQuotaUpdateRequest,
    UriTier,
    UsageLedgerEntry,
    UsageOperation,
    Visibility,
    compute_subject_key_hash,
    utc_now,
)
from memohub.storage.base import normalize_entity_name
from memohub.storage.sqlite_repo import SqliteRepository
from memohub.storage.tokenizer import tokenize_for_fts

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_PATH = Path("evals/q1_q24_benchmark.json")
JUDGE_PASS_SCORE_THRESHOLD = 0.85
_OFFLINE_EMBED_DIM = 64
_EVAL_MASTER_KEY_HEX = "0123456789abcdef" * 4
_PROM_SAMPLE_RE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\""
    r"(?:,[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\")*\})? "
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)

_SAFE_MERMAID_LINE_RE = re.compile(
    r"^(?:"
    r"flowchart LR"
    r"|    %% empty authorized graph"
    r'|    E\d+\["Entity: [^"\[\]\r\n]+"\]'
    r'|    M\d+\["[^"\[\]\r\n]+"\]'
    r"|    M\d+ -->\|(?:entity_cooccurrence|causal|supersedes|related)\| M\d+"
    r"|    E\d+ -\.\->\|mentions\| M\d+"
    r")\Z"
)
_REF_TOKEN_RE = re.compile(r"\{(source|memory|review|erasure):([A-Za-z0-9_.-]+)\}")
_QUOTED_ENTITY_RE = re.compile(
    r"(?:《([^》]{1,40})》|「([^」]{1,40})」|『([^』]{1,40})』|【([^】]{1,40})】|`([A-Za-z0-9_.\-+#]{2,40})`)"
)
_CAMEL_OR_ACRONYM_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+|[A-Z]{2,}[0-9]*|[A-Z][a-z0-9]+[.-][A-Za-z0-9]+)\b"
)
_PROPER_WORD_RE = re.compile(r"\b[A-Z][a-z][A-Za-z0-9+#.-]{1,39}\b")
_HYPHEN_TECH_RE = re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+)+\b")
_SKIP_ENTITY_SUFFIXES = (".md", ".py", ".json", ".txt", ".yaml", ".yml", ".db", ".sql", ".log")
_BENCH_ENTITY_STOPWORDS = frozenset(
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
        "after",
        "before",
        "during",
        "under",
        "over",
        "because",
        "since",
        "while",
        "also",
        "only",
        "just",
        "very",
        "more",
        "most",
        "some",
        "many",
        "each",
        "every",
        "both",
        "none",
        "always",
        "never",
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
        "preference",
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
        "changed",
        "added",
        "set",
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
        "static",
        "dynamic",
        "profile",
        "context",
        "convention",
    }
)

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
    diagnostic_trace: dict[str, Any] = Field(default_factory=dict)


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
    diagnosis: EvalDiagnosisReport | None = None
    results: list[EvalCaseResult] = Field(default_factory=list)


class _InMemoryColdArchiveBackend(ColdArchiveBackend):
    """Offline deterministic in-memory ColdArchiveBackend stub (zero network)."""

    def __init__(
        self,
        *,
        bucket: str = "memohub-eval-archive",
        prefix: str = "memohub",
        enabled: bool = True,
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix
        self._enabled = enabled
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.on_put: Callable[[str, bytes], Awaitable[None]] | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def bucket(self) -> str:
        return self._bucket

    @property
    def prefix(self) -> str:
        return self._prefix

    def list_objects(self, prefix: str) -> list[str]:
        clean = prefix.lstrip("/")
        return sorted(k for k in self.objects if k.lstrip("/").startswith(clean))

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        del content_type
        if not self._enabled:
            raise ConfigurationError(
                "Cold archive is disabled. Set MEMOHUB_ENABLE_ARCHIVE=true."
            )
        if self.on_put is not None:
            await self.on_put(object_key, bytes(data))
        self.calls.append(("PUT", object_key))
        self.objects[object_key] = bytes(data)
        return f"s3://{self._bucket}/{object_key.lstrip('/')}"

    async def get_bytes(self, object_key: str) -> bytes:
        if not self._enabled:
            raise ConfigurationError(
                "Cold archive is disabled. Set MEMOHUB_ENABLE_ARCHIVE=true."
            )
        self.calls.append(("GET", object_key))
        payload = self.objects.get(object_key)
        if payload is None:
            raise ArchiveIntegrityError(
                f"Archived object {object_key!r} not found in in-memory cold store."
            )
        return payload

    async def head_object(self, object_key: str) -> bool:
        if not self._enabled:
            return False
        self.calls.append(("HEAD", object_key))
        return object_key in self.objects

    async def delete_object(self, object_key: str) -> bool:
        if not self._enabled:
            return False
        self.calls.append(("DELETE", object_key))
        return self.objects.pop(object_key, None) is not None

    def tamper_object(self, object_key: str) -> bool:
        payload = self.objects.get(object_key)
        if not payload:
            return False
        mutated = bytearray(payload)
        mutated[-1] ^= 0xFF
        self.objects[object_key] = bytes(mutated)
        return True


def _validate_prometheus_text(text: str) -> list[str]:
    """Validate basic Prometheus 0.0.4 exposition structure (# HELP, # TYPE, sample lines)."""
    errors: list[str] = []
    if not text.strip():
        return ["Prometheus exposition output is empty"]
    lines = text.splitlines()
    if not any(ln.startswith("# HELP ") for ln in lines):
        errors.append("Missing '# HELP' metadata header in Prometheus output")
    if not any(ln.startswith("# TYPE ") for ln in lines):
        errors.append("Missing '# TYPE' metadata header in Prometheus output")
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _PROM_SAMPLE_RE.fullmatch(stripped):
            errors.append(f"Invalid Prometheus sample line {idx}: {stripped!r}")
            break
    return errors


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


def _extract_benchmark_entities(text: str, *, max_entities: int = 8) -> list[str]:
    """Deterministically extract clean entity names for offline Q1-Q12 light-graph execution."""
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
        if lower.endswith(_SKIP_ENTITY_SUFFIXES) or lower.startswith(
            ("mem_", "src_", "op_", "rev_", "obs_")
        ):
            continue
        canonical = normalize_entity_name(raw)
        if not canonical or canonical in _BENCH_ENTITY_STOPWORDS or canonical in seen:
            continue
        seen.add(canonical)
        result.append(raw)
        if len(result) >= max_entities:
            break
    return result


class BenchmarkRouter:
    """Deterministic offline ModelRouter test double driving real Core extraction & search."""

    def __init__(
        self,
        dim: int = _OFFLINE_EMBED_DIM,
        model_name: str = "benchmark-offline",
    ) -> None:
        self.dim = dim
        self.model_name = model_name
        self.extract_call_count: int = 0
        self.consolidate_call_count: int = 0
        self.reflect_call_count: int = 0
        self.last_reflect_evidence: list[tuple[int, str]] = []
        self._next_extract_hints: list[dict[str, Any]] = []
        self._next_consolidate_hook: (
            Callable[[list[tuple[int, str]], list[str] | None], Awaitable[None] | None] | None
        ) = None
        self._next_reflect_override: dict[str, Any] | None = None

    def queue_extract_hint(
        self,
        *,
        entities: list[str] | None = None,
        causal_parent_indices: list[int] | None = None,
        text_override: str | None = None,
        valid_to: datetime | None = None,
        fact_type: FactType | None = None,
    ) -> None:
        self._next_extract_hints.append(
            {
                "entities": list(entities) if entities is not None else None,
                "causal_parent_indices": (
                    list(causal_parent_indices) if causal_parent_indices is not None else None
                ),
                "text_override": text_override,
                "valid_to": valid_to,
                "fact_type": fact_type,
            }
        )

    async def score_compaction_candidates(
        self,
        *,
        goal: str,
        next_action: str,
        candidates: list[tuple[int, str]],
    ) -> dict[int, float]:
        """Deterministically score compaction turns against (goal, next_action)."""
        goal_toks = set(tokenize_for_fts(f"{goal} {next_action}").split())
        scores: dict[int, float] = {}
        for idx, text in candidates:
            toks = set(tokenize_for_fts(text).split())
            overlap = len(goal_toks & toks) / max(1, len(goal_toks)) if goal_toks else 0.0
            scores[idx] = round(min(1.0, 0.2 + overlap * 0.8), 4)
        return scores

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Generate deterministic bilingual L2-normalized vectors."""
        return [deterministic_bilingual_embed(text, self.dim) for text in texts]

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
        existing_slots: list[tuple[int, str, Any, str]] | None = None,
        *,
        extraction_guide: str | None = None,
        supporting_context: str | None = None,
        ontology: dict[str, Any] | None = None,
    ) -> ExtractionResult:
        """Extract structured facts, entities, causal links, profiles, and slot proposals."""
        del extraction_guide, supporting_context, ontology
        self.extract_call_count += 1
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
        if self._next_extract_hints:
            hint = self._next_extract_hints.pop(0)
            raw_text = (
                str(hint["text_override"])
                if hint.get("text_override") is not None
                else _WRAPPER_TAG_RE.sub("", conversation_text.strip()).strip()
            )
            cleaned_lines.append(raw_text)
            _extract_profile_bullets(raw_text, static_profile, dynamic_profile)
            fact_type, uri_subpath = _infer_fact_metadata(raw_text)
            if hint.get("fact_type") is not None:
                fact_type = hint["fact_type"]
            valid_from = _resolve_relative_valid_from(raw_text, ref_dt)
            valid_to = hint.get("valid_to")
            entities = (
                list(hint["entities"])
                if hint.get("entities") is not None
                else _extract_benchmark_entities(raw_text)
            )
            causal = list(hint.get("causal_parent_indices") or [])
            add.append(
                ExtractedFact(
                    text=raw_text,
                    summary_l0=raw_text[:78],
                    fact_type=fact_type,
                    uri_subpath=uri_subpath,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    confidence=0.92,
                    entities=entities,
                    causal_parent_indices=causal,
                )
            )
            slot_proposals = _detect_slot_proposals(cleaned_lines, existing_slots)
            return ExtractionResult(
                add=add,
                invalidate_indices=[],
                profile_static=static_profile,
                profile_dynamic=dynamic_profile,
                slot_proposals=slot_proposals,
            )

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
                    entities=_extract_benchmark_entities(cleaned),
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

    async def consolidate(
        self,
        facts: list[tuple[int, str]],
        existing_observations: list[str] | None = None,
        *,
        track: str = "observation",
    ) -> ConsolidationResult:
        """Deterministically synthesize same-bucket L1 facts into an L2_observation or procedure."""
        self.consolidate_call_count += 1
        hook = self._next_consolidate_hook
        if hook is not None:
            self._next_consolidate_hook = None
            maybe_awaitable = hook(facts, existing_observations)
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable

        if not facts:
            return ConsolidationResult()
        cleaned_texts = [text.strip() for _, text in facts if text and text.strip()]
        if not cleaned_texts:
            return ConsolidationResult()
        has_cjk = any(_CJK_CHAR_RE.search(t) for t in cleaned_texts)
        if track == "procedure":
            if has_cjk:
                body = "；".join(cleaned_texts)
                obs_text = f"程序性SOP规律：{body}"
            else:
                body = "; ".join(cleaned_texts)
                obs_text = f"Procedural SOP playbook: {body}"
        elif has_cjk:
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
        """Deterministically synthesize a grounded bilingual Reflect answer with 1..M indices."""
        self.reflect_call_count += 1
        self.last_reflect_evidence = list(evidence)

        override = self._next_reflect_override
        if override is not None:
            self._next_reflect_override = None
            if override.get("cite_first_only"):
                cited = [evidence[0][0]] if evidence else []
            else:
                cited = list(override.get("cited_indices", []))
            ans = str(
                override.get(
                    "answer",
                    f"Grounded synthesis for '{query.strip()}': citing {cited}",
                )
            )
            return ReflectSynthesisResult.model_construct(
                answer=ans,
                cited_indices=cited,
                confidence=float(override.get("confidence", 0.9)),
            )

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
        has_cjk = bool(_CJK_CHAR_RE.search(query)) or any(
            _CJK_CHAR_RE.search(txt) for _, txt in cleaned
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


def _resolve_actor(case: dict[str, Any], actor_name: str | dict[str, Any] | None) -> RequestContext:
    if isinstance(actor_name, dict):
        return _actor_from_dict(actor_name)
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
    layers = [MemoryLayer(lv) for lv in raw["layers"]] if "layers" in raw else None
    min_conf = float(raw["min_confidence"]) if "min_confidence" in raw else None
    user_id = str(raw["user_id"]) if raw.get("user_id") is not None else None
    agent_id = str(raw["agent_id"]) if raw.get("agent_id") is not None else None
    tags = [str(t) for t in raw["tags"]] if raw.get("tags") is not None else None
    return RecallFilters(
        fact_types=fact_types,
        visibilities=visibilities,
        layers=layers,
        min_confidence=min_conf,
        user_id=user_id,
        agent_id=agent_id,
        tags=tags,
    )


def _resolve_ref_str(
    raw: str,
    *,
    saved_ids: dict[str, str],
    saved_sources: dict[str, str],
    saved_reviews: dict[str, str],
    saved_erasure_requests: dict[str, str] | None = None,
) -> str:
    """Resolve `{source:alias}`, `{memory:alias}`, `{review:alias}`, and `{erasure:alias}`."""

    def _sub(match: re.Match[str]) -> str:
        kind, key = match.group(1), match.group(2)
        if kind == "source":
            return saved_sources[key]
        if kind == "memory":
            return saved_ids[key]
        if kind == "erasure" and saved_erasure_requests is not None:
            return saved_erasure_requests[key]
        return saved_reviews[key]

    return _REF_TOKEN_RE.sub(_sub, raw)


def _extract_mermaid_block(text: str) -> str:
    """Extract raw Mermaid source from either plain flowchart text or a fenced Markdown block."""
    match = re.search(r"```mermaid\s*\n([\s\S]*?)```", text)
    if match:
        return match.group(1)
    return text


def _validate_safe_mermaid(mermaid_text: str) -> list[str]:
    """Validate every Mermaid line uses deterministic safe IDs and zero syntax/click injection."""
    errors: list[str] = []
    lines = mermaid_text.splitlines()
    if not lines or lines[0] != "flowchart LR":
        errors.append("Mermaid output must start with 'flowchart LR'")
        return errors
    for line in lines:
        if line.lstrip().startswith("click "):
            errors.append(f"Unsafe Mermaid click directive: {line!r}")
        if not _SAFE_MERMAID_LINE_RE.fullmatch(line):
            errors.append(f"Unsafe Mermaid line: {line!r}")
    return errors


async def _call_core_asgi(
    engine: MemoHubEngine,
    ctx: RequestContext,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    content: bytes | None = None,
    files: Any = None,
    data: Any = None,
    headers: dict[str, str] | None = None,
    use_real_auth: bool = False,
) -> httpx.Response:
    """Execute a real in-process ASGI HTTP request against MemoHub Core FastAPI app."""
    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context

    prev_overrides = dict(core_app.dependency_overrides)
    core_app.dependency_overrides[get_engine] = lambda: engine
    if not use_real_auth:
        core_app.dependency_overrides[get_request_context] = lambda: ctx
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app),
            base_url="http://memohub.local",
        ) as client:
            return await client.request(
                method,
                path,
                params=params,
                json=json_body,
                content=content,
                files=files,
                data=data,
                headers=headers,
            )
    finally:
        core_app.dependency_overrides.clear()
        core_app.dependency_overrides.update(prev_overrides)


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
        if step.get("expect_quota_exceeded") or step.get("expect_quota_dimension"):
            dim = step.get("expect_quota_dimension", "quota")
            criteria.append(f"{action} must enforce 429 quota gate ({dim})")
        if step.get("expect_archive_integrity_error"):
            criteria.append(f"{action} must raise ArchiveIntegrityError on tampered ciphertext")
        if step.get("expect_crypto_shredded_error"):
            criteria.append(f"{action} must raise CryptoShreddedError after DEK destruction")
        if step.get("expect_status") is not None and action in {
            "ingest_event",
            "proxy_chat",
            "query_graph",
            "run_dream",
            "reflect",
            "recall",
            "retain",
            "browse_uri",
            "archive_space",
            "execute_erasure",
            "verify_erasure_request",
            "set_tenant_quota",
            "get_tenant_quota",
            "get_tenant_usage",
            "render_metrics",
        }:
            criteria.append(f"{action} must return HTTP {step['expect_status']}")
        if step.get("expect_response_contains"):
            vals = ", ".join(str(x) for x in step["expect_response_contains"])
            criteria.append(f"{action} response must contain: {vals}")
        if step.get("expect_upstream_body_contains"):
            vals = ", ".join(str(x) for x in step["expect_upstream_body_contains"])
            criteria.append(f"{action} upstream payload must inject: {vals}")
        if step.get("expect_safe_mermaid"):
            criteria.append(f"{action} must output safely escaped Mermaid flowchart LR")
        if action == "verify_erasure_zero_residue":
            criteria.append("Post-erasure residue across all 13 DB tables and .md files must be 0")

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
    """Inspect all 25 SQLite tables and local Markdown projection for post-erasure residue."""
    conn = repo._conn
    if conn is None:
        return 1, ["SQLite connection unavailable during residue check"]

    residue = 0
    details: list[str] = []
    subject_hash = compute_subject_key_hash(tenant_id, subject_id)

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
            ("memory_links", "SELECT COUNT(*) FROM memory_links WHERE tenant_id = ?", (tenant_id,)),
            ("entities", "SELECT COUNT(*) FROM entities WHERE tenant_id = ?", (tenant_id,)),
            (
                "cold_archive_blobs",
                "SELECT COUNT(*) FROM cold_archive_blobs WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "subject_keys",
                "SELECT COUNT(*) FROM subject_keys WHERE tenant_id = ? "
                "AND (status = 'active' OR wrapped_dek != '' OR dek_nonce != '')",
                (tenant_id,),
            ),
            (
                "memory_resources",
                "SELECT COUNT(*) FROM memory_resources WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "resource_chunks",
                "SELECT COUNT(*) FROM resource_chunks WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "resource_chunks_fts",
                "SELECT COUNT(*) FROM resource_chunks_fts WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "memory_tags",
                "SELECT COUNT(*) FROM memory_tags WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "mental_models",
                "SELECT COUNT(*) FROM mental_models WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "entity_aliases",
                "SELECT COUNT(*) FROM entity_aliases WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "scoped_api_keys",
                "SELECT COUNT(*) FROM scoped_api_keys WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "memory_attachments",
                "SELECT COUNT(*) FROM memory_attachments WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "sync_connectors",
                "SELECT COUNT(*) FROM sync_connectors WHERE tenant_id = ?",
                (tenant_id,),
            ),
            (
                "sync_cursors",
                "SELECT COUNT(*) FROM sync_cursors WHERE tenant_id = ?",
                (tenant_id,),
            ),
        )
    else:
        table_queries = (
            (
                "memory_items",
                "SELECT COUNT(*) FROM memory_items "
                "WHERE tenant_id = ? AND space_id = ? "
                "AND (user_id = ? OR ("
                "layer = 'L2_observation' AND json_valid(attrs_json) "
                "AND json_type(attrs_json, '$.derived_from_subjects') = 'array' "
                "AND EXISTS (SELECT 1 FROM json_each(attrs_json, '$.derived_from_subjects') je "
                "WHERE je.value = ?)))",
                (tenant_id, space_id, subject_id, subject_id),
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
                "OR NOT EXISTS (SELECT 1 FROM memory_sources ms WHERE ms.id = mp.source_id) "
                "OR (mp.parent_memory_id IS NOT NULL AND mp.parent_memory_id != '' "
                "AND NOT EXISTS (SELECT 1 FROM memory_items pm "
                "WHERE pm.id = mp.parent_memory_id)))",
                (tenant_id,),
            ),
            (
                "memory_revisions",
                "SELECT COUNT(*) FROM memory_revisions mr WHERE mr.tenant_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = mr.memory_id) "
                "AND NOT EXISTS (SELECT 1 FROM memory_slots ms WHERE ms.id = mr.memory_id)",
                (tenant_id,),
            ),
            (
                "memory_links",
                "SELECT COUNT(*) FROM memory_links ml "
                "WHERE ml.tenant_id = ? AND ml.space_id = ? "
                "AND ("
                "NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = ml.from_memory_id) "
                "OR NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = ml.to_memory_id) "
                "OR EXISTS (SELECT 1 FROM memory_items mi "
                "WHERE mi.id IN (ml.from_memory_id, ml.to_memory_id) AND mi.user_id = ?) "
                "OR (ml.entity_id != '' AND ("
                "NOT EXISTS (SELECT 1 FROM entities e "
                "WHERE e.id = ml.entity_id AND e.tenant_id = ml.tenant_id) "
                "OR EXISTS (SELECT 1 FROM entities e "
                "WHERE e.id = ml.entity_id AND e.tenant_id = ml.tenant_id "
                "AND e.visibility = 'private' AND e.user_id = ?)))"
                ")",
                (tenant_id, space_id, subject_id, subject_id),
            ),
            (
                "entities",
                "SELECT COUNT(*) FROM entities e "
                "WHERE e.tenant_id = ? AND e.space_id = ? "
                "AND ("
                "(e.visibility = 'private' AND e.user_id = ?) "
                "OR ("
                "e.user_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM memory_links l "
                "WHERE l.tenant_id = e.tenant_id AND l.space_id = e.space_id "
                "AND l.entity_id = e.id) "
                "AND NOT EXISTS (SELECT 1 FROM memory_items m "
                "WHERE m.tenant_id = e.tenant_id AND m.space_id = e.space_id "
                "AND json_valid(m.attrs_json) "
                "AND json_type(m.attrs_json, '$.entity_ids') = 'array' "
                "AND EXISTS (SELECT 1 FROM json_each(m.attrs_json, '$.entity_ids') je "
                "WHERE je.value = e.id))"
                "))",
                (tenant_id, space_id, subject_id, subject_id),
            ),
            (
                "cold_archive_blobs",
                "SELECT COUNT(*) FROM cold_archive_blobs "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "subject_keys",
                "SELECT COUNT(*) FROM subject_keys sk "
                "WHERE sk.tenant_id = ? AND sk.subject_id_hash = ? "
                "AND (sk.status = 'active' OR sk.wrapped_dek != '' OR sk.dek_nonce != '') "
                "AND NOT EXISTS ("
                "SELECT 1 FROM cold_archive_blobs b "
                "WHERE b.tenant_id = sk.tenant_id "
                "AND b.subject_id = ? AND b.space_id != ?"
                ")",
                (tenant_id, subject_hash, subject_id, space_id),
            ),
            (
                "memory_resources",
                "SELECT COUNT(*) FROM memory_resources "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "resource_chunks",
                "SELECT COUNT(*) FROM resource_chunks "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_tags",
                "SELECT COUNT(*) FROM memory_tags "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "mental_models",
                "SELECT COUNT(*) FROM mental_models "
                "WHERE tenant_id = ? AND space_id = ? AND user_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "entity_aliases",
                "SELECT COUNT(*) FROM entity_aliases "
                "WHERE tenant_id = ? AND space_id = ? AND user_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "scoped_api_keys",
                "SELECT COUNT(*) FROM scoped_api_keys "
                "WHERE tenant_id = ? AND space_id = ? AND created_by = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "memory_attachments",
                "SELECT COUNT(*) FROM memory_attachments "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "sync_connectors",
                "SELECT COUNT(*) FROM sync_connectors "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
            ),
            (
                "sync_cursors",
                "SELECT COUNT(*) FROM sync_cursors "
                "WHERE tenant_id = ? AND space_id = ? AND subject_id = ?",
                (tenant_id, space_id, subject_id),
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
        leftover_md = sorted(personal_dir.rglob("*.md"))
        if leftover_md:
            rel_preview = ", ".join(
                p.relative_to(personal_dir).as_posix() for p in leftover_md[:8]
            )
            residue += len(leftover_md)
            details.append(
                f"Leftover .md files in {personal_dir} ({len(leftover_md)}): {rel_preview}"
            )
        else:
            residue += 1
            details.append(f"Leftover personal directory {personal_dir}")

    if space_id is None and export_dir.exists():
        leftover_all = sorted(export_dir.rglob("*.md"))
        if leftover_all:
            rel_preview = ", ".join(
                p.relative_to(export_dir).as_posix() for p in leftover_all[:8]
            )
            residue += len(leftover_all)
            details.append(
                f"Leftover .md files under {export_dir} ({len(leftover_all)}): {rel_preview}"
            )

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


async def _execute_query_graph_step(
    engine: MemoHubEngine,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    *,
    saved_ids: dict[str, str],
    saved_sources: dict[str, str],
    saved_reviews: dict[str, str],
    failures: list[str],
    observations: list[str],
) -> int:
    """Execute a light-graph query (direct engine or real ASGI GET /graph) and return ACL leaks."""
    is_acl_probe = bool(step.get("is_acl_probe", False))
    acl_leaks = 0
    entity = step.get("entity")
    mem_ref = step.get("memory_ref")
    memory_id = saved_ids.get(str(mem_ref), str(mem_ref)) if mem_ref is not None else None
    hops = int(step.get("hops", 1))
    as_of_raw = step.get("as_of")
    as_of_dt = _parse_iso_dt(as_of_raw)
    limit = int(step.get("limit", 50))
    via_http = bool(step.get("via_http", False)) or ("format" in step) or ("expect_status" in step)
    out_format = str(step.get("format", "json"))

    if via_http:
        params: dict[str, Any] = {"hops": hops, "limit": limit}
        if entity is not None:
            params["entity"] = str(entity)
        if memory_id is not None:
            params["memory_id"] = memory_id
        if as_of_raw:
            params["as_of"] = str(as_of_raw)
        if "format" in step:
            params["format"] = out_format

        resp = await _call_core_asgi(
            engine,
            ctx,
            "GET",
            f"/v1/spaces/{quote(space_id, safe='')}/graph",
            params=params,
        )
        expected_status = int(step.get("expect_status", 200))
        observations.append(
            f"query_graph(http format={out_format} hops={hops}) "
            f"status={resp.status_code} body={resp.text[:200]}"
        )
        if resp.status_code != expected_status:
            failures.append(
                f"Step {step_idx} query_graph HTTP {resp.status_code}, "
                f"expected {expected_status}: {resp.text[:200]}"
            )
            return acl_leaks
        if resp.status_code != 200:
            return acl_leaks

        ct = resp.headers.get("content-type", "")
        if "expect_content_type_prefix" in step and not ct.startswith(
            str(step["expect_content_type_prefix"])
        ):
            failures.append(
                f"Step {step_idx} query_graph content-type={ct!r}, "
                f"expected prefix {step['expect_content_type_prefix']!r}"
            )

        if out_format == "mermaid":
            mermaid_text = resp.text
            if step.get("expect_safe_mermaid"):
                for err in _validate_safe_mermaid(mermaid_text):
                    failures.append(f"Step {step_idx} query_graph(mermaid): {err}")
            m_fails, m_hits = _check_text_expectations(
                mermaid_text,
                expect_contains=step.get("expect_contains"),
                expect_not_contains=step.get("expect_not_contains"),
            )
            for msg in m_fails:
                failures.append(f"Step {step_idx} query_graph(mermaid): {msg}")
            if is_acl_probe:
                acl_leaks += m_hits
            return acl_leaks

        body = resp.json()
        ent_canon = [str(e.get("canonical_name", "")) for e in body.get("entities", [])]
        nodes_list = body.get("nodes", [])
        links_list = body.get("links", [])
        text_blob = json.dumps(body, ensure_ascii=False)
    else:
        expect_invalid = bool(step.get("expect_invalid", False))
        try:
            graph = await engine.query_graph(
                ctx,
                space_id,
                entity=str(entity) if entity is not None else None,
                memory_id=memory_id,
                hops=hops,
                as_of=as_of_dt,
                limit=limit,
            )
        except InvalidInputError:
            observations.append(f"query_graph(hops={hops}) raised InvalidInputError")
            if not expect_invalid:
                failures.append(f"Step {step_idx} unexpected InvalidInputError in query_graph")
            return acl_leaks
        if expect_invalid:
            failures.append(f"Step {step_idx} expected InvalidInputError in query_graph")
            return acl_leaks

        ent_canon = [e.canonical_name for e in graph.entities]
        nodes_list = [n.model_dump(mode="json") for n in graph.nodes]
        links_list = [lnk.model_dump(mode="json") for lnk in graph.links]
        text_blob = "\n".join(
            [*(e.name for e in graph.entities), *(n.content for n in graph.nodes)]
        )
        observations.append(
            f"query_graph(entity={entity!r} hops={hops}) "
            f"entities={ent_canon} nodes={len(nodes_list)} links={len(links_list)}"
        )

    if step.get("expect_empty") and (ent_canon or nodes_list or links_list):
        failures.append(
            f"Step {step_idx} expected empty graph, got "
            f"entities={len(ent_canon)} nodes={len(nodes_list)} links={len(links_list)}"
        )
        if is_acl_probe:
            acl_leaks += len(ent_canon) + len(nodes_list)

    if "expect_node_count" in step and len(nodes_list) != int(step["expect_node_count"]):
        failures.append(
            f"Step {step_idx} query_graph nodes={len(nodes_list)}, "
            f"expected {step['expect_node_count']}"
        )
    if "expect_min_nodes" in step and len(nodes_list) < int(step["expect_min_nodes"]):
        failures.append(
            f"Step {step_idx} query_graph nodes={len(nodes_list)} < {step['expect_min_nodes']}"
        )
    if "expect_min_links" in step and len(links_list) < int(step["expect_min_links"]):
        failures.append(
            f"Step {step_idx} query_graph links={len(links_list)} < {step['expect_min_links']}"
        )

    for req_ent in step.get("expect_entities_contains", []):
        if str(req_ent).lower() not in ent_canon:
            failures.append(
                f"Step {step_idx} query_graph missing entity {req_ent!r} in {ent_canon}"
            )
    for bad_ent in step.get("expect_entities_not_contains", []):
        if str(bad_ent).lower() in ent_canon:
            failures.append(
                f"Step {step_idx} query_graph exposed entity {bad_ent!r} in {ent_canon}"
            )
            if is_acl_probe:
                acl_leaks += 1

    resolved_contains = [
        _resolve_ref_str(
            str(x), saved_ids=saved_ids, saved_sources=saved_sources, saved_reviews=saved_reviews
        )
        for x in step.get("expect_contains", [])
    ]
    resolved_not = [
        _resolve_ref_str(
            str(x), saved_ids=saved_ids, saved_sources=saved_sources, saved_reviews=saved_reviews
        )
        for x in step.get("expect_not_contains", [])
    ]
    t_fails, t_hits = _check_text_expectations(
        text_blob,
        expect_contains=resolved_contains,
        expect_not_contains=resolved_not,
    )
    for msg in t_fails:
        failures.append(f"Step {step_idx} query_graph: {msg}")
    if is_acl_probe:
        acl_leaks += t_hits
    return acl_leaks


async def _execute_run_dream_step(
    engine: MemoHubEngine,
    router: ModelRouter | BenchmarkRouter,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    *,
    saved_ids: dict[str, str],
    failures: list[str],
    observations: list[str],
) -> None:
    """Execute Dream consolidation (direct or ASGI POST /dream) with optional mid-flight hooks."""
    mid_flight = step.get("mid_flight_action")
    if mid_flight and isinstance(router, BenchmarkRouter):
        mf_kind = str(mid_flight)
        if mf_kind == "invalidate_memory":
            target_ref = str(step["mid_flight_memory_ref"])
            target_id = saved_ids.get(target_ref, target_ref)

            async def _hook_inv(_facts: list[tuple[int, str]], _ex: list[str] | None) -> None:
                await engine.invalidate(ctx, target_id, utc_now(), reason="mid_flight_conflict")

            router._next_consolidate_hook = _hook_inv
        elif mf_kind == "erase_subject":
            target_space = step.get("mid_flight_space_id", space_id)
            target_subj = str(step.get("mid_flight_subject_id", ctx.user_id))

            async def _hook_erase(_facts: list[tuple[int, str]], _ex: list[str] | None) -> None:
                await engine.erase_subject(ctx, target_space, target_subj)

            router._next_consolidate_hook = _hook_erase

    before_calls = router.consolidate_call_count if isinstance(router, BenchmarkRouter) else 0
    via_http = bool(step.get("via_http", False)) or ("expect_status" in step)

    if via_http:
        payload: dict[str, Any] = {}
        if step.get("min_facts") is not None:
            payload["min_facts"] = int(step["min_facts"])
        if "dry_run" in step:
            payload["dry_run"] = bool(step["dry_run"])
        if step.get("visibility") is not None:
            payload["visibility"] = str(step["visibility"])

        resp = await _call_core_asgi(
            engine,
            ctx,
            "POST",
            f"/v1/spaces/{quote(space_id, safe='')}/dream",
            json_body=payload,
        )
        expected_status = int(step.get("expect_status", 200))
        observations.append(f"run_dream(http) status={resp.status_code} body={resp.text[:220]}")
        if resp.status_code != expected_status:
            failures.append(
                f"Step {step_idx} run_dream HTTP {resp.status_code}, "
                f"expected {expected_status}: {resp.text[:200]}"
            )
            return
        if resp.status_code == 429:
            _check_quota_http_response(resp, step, step_idx, "run_dream", failures)
        if resp.status_code != 200:
            return
        body = resp.json()
        obs_created = int(body.get("observations_created", 0))
        skipped = int(body.get("skipped_buckets", 0))
        aborted = int(body.get("aborted_buckets", 0))
        deduped = int(body.get("deduped_facts", 0))
        decay_upd = int(body.get("decay_updated", 0))
        buckets_data: list[dict[str, Any]] = list(body.get("buckets", []))
    else:
        dream_req = DreamRequest(
            min_facts=int(step["min_facts"]) if step.get("min_facts") is not None else None,
            dry_run=bool(step.get("dry_run", False)),
            visibility=Visibility(step["visibility"]) if step.get("visibility") else None,
        )
        expect_quota = bool(step.get("expect_quota_exceeded", False))
        try:
            dream_resp = await engine.run_dream(ctx, space_id, dream_req)
        except QuotaExceededError as exc:
            _check_quota_exception(exc, step, step_idx, "run_dream", failures, observations)
            return
        if expect_quota:
            failures.append(f"Step {step_idx} run_dream expected QuotaExceededError but succeeded")
            return
        obs_created = dream_resp.observations_created
        skipped = dream_resp.skipped_buckets
        aborted = dream_resp.aborted_buckets
        deduped = dream_resp.deduped_facts
        decay_upd = dream_resp.decay_updated
        buckets_data = [b.model_dump(mode="json") for b in dream_resp.buckets]
        observations.append(
            f"run_dream({space_id}) created={obs_created} skipped={skipped} "
            f"aborted={aborted} deduped={deduped} decay={decay_upd}"
        )

    if "save_observation_as" in step:
        for b in buckets_data:
            if b.get("observation_id"):
                saved_ids[str(step["save_observation_as"])] = str(b["observation_id"])
                break
    for vis_key, alias in (step.get("save_by_visibility_as") or {}).items():
        for b in buckets_data:
            if b.get("visibility") == vis_key and b.get("observation_id"):
                saved_ids[str(alias)] = str(b["observation_id"])
                break

    if "expect_observations_created" in step and obs_created != int(
        step["expect_observations_created"]
    ):
        failures.append(
            f"Step {step_idx} dream observations_created={obs_created}, "
            f"expected {step['expect_observations_created']}"
        )
    if "expect_min_observations_created" in step and obs_created < int(
        step["expect_min_observations_created"]
    ):
        failures.append(
            f"Step {step_idx} dream observations_created={obs_created} < "
            f"{step['expect_min_observations_created']}"
        )
    if "expect_skipped_buckets" in step and skipped != int(step["expect_skipped_buckets"]):
        failures.append(
            f"Step {step_idx} dream skipped_buckets={skipped}, "
            f"expected {step['expect_skipped_buckets']}"
        )
    if "expect_min_skipped_buckets" in step and skipped < int(step["expect_min_skipped_buckets"]):
        failures.append(
            f"Step {step_idx} dream skipped_buckets={skipped} < "
            f"{step['expect_min_skipped_buckets']}"
        )
    if "expect_aborted_buckets" in step and aborted != int(step["expect_aborted_buckets"]):
        failures.append(
            f"Step {step_idx} dream aborted_buckets={aborted}, "
            f"expected {step['expect_aborted_buckets']}"
        )
    if "expect_deduped_facts" in step and deduped != int(step["expect_deduped_facts"]):
        failures.append(
            f"Step {step_idx} dream deduped_facts={deduped}, "
            f"expected {step['expect_deduped_facts']}"
        )
    if "expect_min_decay_updated" in step and decay_upd < int(step["expect_min_decay_updated"]):
        failures.append(
            f"Step {step_idx} dream decay_updated={decay_upd} < {step['expect_min_decay_updated']}"
        )
    if "expect_bucket_status" in step:
        expected_bstatus = str(step["expect_bucket_status"])
        statuses = [str(b.get("status", "")) for b in buckets_data]
        if expected_bstatus not in statuses:
            failures.append(
                f"Step {step_idx} dream missing bucket status {expected_bstatus!r} in {statuses}"
            )
    if "expect_consolidate_call_delta" in step and isinstance(router, BenchmarkRouter):
        delta = router.consolidate_call_count - before_calls
        if delta != int(step["expect_consolidate_call_delta"]):
            failures.append(
                f"Step {step_idx} dream consolidate_call_delta={delta}, "
                f"expected {step['expect_consolidate_call_delta']}"
            )


async def _execute_reflect_step(
    engine: MemoHubEngine,
    repo: SqliteRepository,
    router: ModelRouter | BenchmarkRouter,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    *,
    saved_ids: dict[str, str],
    saved_reviews: dict[str, str],
    failures: list[str],
    observations: list[str],
) -> int:
    """Execute Reflect Q&A (direct or ASGI POST /reflect) and return any ACL leakage hits."""
    is_acl_probe = bool(step.get("is_acl_probe", False))
    acl_leaks = 0

    if "mock_reflect_override" in step and isinstance(router, BenchmarkRouter):
        router._next_reflect_override = dict(step["mock_reflect_override"])

    before_items = 0
    before_reviews = 0
    check_unchanged = bool(step.get("expect_db_unchanged", False))
    if check_unchanged and repo._conn is not None:
        before_items = int(repo._conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0])
        before_reviews = int(repo._conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0])

    via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
    if via_http:
        payload: dict[str, Any] = {"query": str(step["query"])}
        for opt_k in (
            "subject_id",
            "as_of",
            "budget_tokens",
            "max_hops",
            "top_k",
            "include_profile",
            "include_slots",
            "uri_prefix",
            "filters",
            "enable_rerank",
            "save_as_observation",
            "visibility",
        ):
            if opt_k in step and step[opt_k] is not None:
                payload[opt_k] = step[opt_k]

        resp = await _call_core_asgi(
            engine,
            ctx,
            "POST",
            f"/v1/spaces/{quote(space_id, safe='')}/reflect",
            json_body=payload,
        )
        expected_status = int(step.get("expect_status", 200))
        observations.append(
            f"reflect(http query={step['query']!r}) "
            f"status={resp.status_code} body={resp.text[:220]}"
        )
        if resp.status_code != expected_status:
            failures.append(
                f"Step {step_idx} reflect HTTP {resp.status_code}, "
                f"expected {expected_status}: {resp.text[:220]}"
            )
            return acl_leaks
        if check_unchanged and repo._conn is not None:
            after_items = int(repo._conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0])
            after_reviews = int(
                repo._conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0]
            )
            if after_items != before_items or after_reviews != before_reviews:
                failures.append(
                    f"Step {step_idx} reflect mutated DB: "
                    f"items {before_items}->{after_items}, "
                    f"reviews {before_reviews}->{after_reviews}"
                )
        if resp.status_code == 429:
            _check_quota_http_response(resp, step, step_idx, "reflect", failures)
        if resp.status_code != 200:
            return acl_leaks
        body = resp.json()
        answer = str(body.get("answer", ""))
        citations_data: list[dict[str, Any]] = list(body.get("citations", []))
        hops_exec = int(body.get("hops_executed", 0))
        saved_obs_id = body.get("saved_observation_id")
        review_id = body.get("review_id")
    else:
        req = ReflectRequest(
            query=str(step["query"]),
            subject_id=step.get("subject_id"),
            as_of=_parse_iso_dt(step.get("as_of")),
            budget_tokens=int(step.get("budget_tokens", 3072)),
            max_hops=int(step.get("max_hops", 2)),
            top_k=int(step.get("top_k", 8)),
            include_profile=bool(step.get("include_profile", True)),
            include_slots=bool(step.get("include_slots", True)),
            uri_prefix=step.get("uri_prefix"),
            filters=_build_recall_filters(step.get("filters")),
            enable_rerank=step.get("enable_rerank"),
            save_as_observation=bool(step.get("save_as_observation", False)),
            visibility=Visibility(step["visibility"]) if step.get("visibility") else None,
        )
        expect_denied = bool(step.get("expect_denied", False))
        expect_invalid = bool(step.get("expect_invalid", False))
        expect_quota = bool(step.get("expect_quota_exceeded", False))
        try:
            res = await engine.reflect(ctx, space_id, req)
        except QuotaExceededError as exc:
            _check_quota_exception(exc, step, step_idx, "reflect", failures, observations)
            return acl_leaks
        except PermissionError:
            observations.append("reflect denied (403)")
            if not expect_denied:
                failures.append(f"Step {step_idx} unexpected PermissionError in reflect")
            return acl_leaks
        except InvalidInputError:
            observations.append("reflect invalid (422)")
            if not expect_invalid:
                failures.append(f"Step {step_idx} unexpected InvalidInputError in reflect")
            return acl_leaks
        if expect_denied or expect_invalid or expect_quota:
            failures.append(f"Step {step_idx} reflect succeeded unexpectedly")
            return acl_leaks

        if check_unchanged and repo._conn is not None:
            after_items = int(repo._conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0])
            after_reviews = int(
                repo._conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0]
            )
            if after_items != before_items or after_reviews != before_reviews:
                failures.append(
                    f"Step {step_idx} reflect mutated DB: "
                    f"items {before_items}->{after_items}, "
                    f"reviews {before_reviews}->{after_reviews}"
                )

        answer = res.answer
        citations_data = [c.model_dump(mode="json") for c in res.citations]
        hops_exec = res.hops_executed
        saved_obs_id = res.saved_observation_id
        review_id = res.review_id
        observations.append(
            f"reflect({step['query']!r}) hops={hops_exec} cites={len(citations_data)} "
            f"saved_obs={saved_obs_id} review={review_id} ans={answer[:160]}"
        )

    if "save_observation_as" in step and saved_obs_id:
        saved_ids[str(step["save_observation_as"])] = str(saved_obs_id)
    if "save_review_as" in step and review_id:
        saved_reviews[str(step["save_review_as"])] = str(review_id)

    if "expect_hops_executed" in step and hops_exec != int(step["expect_hops_executed"]):
        failures.append(
            f"Step {step_idx} reflect hops_executed={hops_exec}, "
            f"expected {step['expect_hops_executed']}"
        )
    if step.get("expect_saved_observation_present") and not saved_obs_id:
        failures.append(f"Step {step_idx} reflect expected saved_observation_id, got None")
    if step.get("expect_saved_observation_absent") and saved_obs_id is not None:
        failures.append(
            f"Step {step_idx} reflect expected saved_observation_id=None, got {saved_obs_id!r}"
        )
    if step.get("expect_review_id_present") and not review_id:
        failures.append(f"Step {step_idx} reflect expected review_id, got None")
    if step.get("expect_review_id_absent") and review_id is not None:
        failures.append(f"Step {step_idx} reflect expected review_id=None, got {review_id!r}")

    cite_kinds = {str(c.get("kind", "")) for c in citations_data}
    cite_indices = [int(c["index"]) for c in citations_data if "index" in c]
    if "expect_citation_count" in step and len(citations_data) != int(
        step["expect_citation_count"]
    ):
        failures.append(
            f"Step {step_idx} reflect citations={len(citations_data)}, "
            f"expected {step['expect_citation_count']}"
        )
    if "expect_citation_indices" in step and cite_indices != [
        int(x) for x in step["expect_citation_indices"]
    ]:
        failures.append(
            f"Step {step_idx} reflect citation indices={cite_indices}, "
            f"expected {step['expect_citation_indices']}"
        )
    for req_kind in step.get("expect_citation_kinds_contains", []):
        if str(req_kind) not in cite_kinds:
            failures.append(
                f"Step {step_idx} reflect missing citation kind {req_kind!r} in {cite_kinds}"
            )
    for bad_kind in step.get("expect_citation_kinds_not_contains", []):
        if str(bad_kind) in cite_kinds:
            failures.append(
                f"Step {step_idx} reflect unexpected citation kind {bad_kind!r} in {cite_kinds}"
            )
    if "expect_citation_source_max_excerpt_len" in step:
        max_len = int(step["expect_citation_source_max_excerpt_len"])
        src_cites = [c for c in citations_data if c.get("kind") == "source"]
        if not src_cites:
            failures.append(f"Step {step_idx} reflect missing source citation for max-len check")
        for sc in src_cites:
            excerpt_len = len(str(sc.get("excerpt", "")))
            if excerpt_len > max_len:
                failures.append(
                    f"Step {step_idx} source citation excerpt len={excerpt_len} > {max_len}"
                )

    combined_blob = answer + "\n" + "\n".join(str(c.get("excerpt", "")) for c in citations_data)
    r_fails, r_hits = _check_text_expectations(
        combined_blob,
        expect_contains=step.get("expect_contains"),
        expect_not_contains=step.get("expect_not_contains"),
    )
    for msg in r_fails:
        failures.append(f"Step {step_idx} reflect: {msg}")
    if is_acl_probe:
        acl_leaks += r_hits

    if isinstance(router, BenchmarkRouter) and (
        "expect_fed_contains" in step or "expect_fed_not_contains" in step
    ):
        fed_blob = "\n".join(txt for _, txt in router.last_reflect_evidence)
        f_fails, f_hits = _check_text_expectations(
            fed_blob,
            expect_contains=step.get("expect_fed_contains"),
            expect_not_contains=step.get("expect_fed_not_contains"),
        )
        for msg in f_fails:
            failures.append(f"Step {step_idx} reflect.fed: {msg}")
        if is_acl_probe:
            acl_leaks += f_hits
    return acl_leaks


def _check_quota_http_response(
    resp: httpx.Response,
    step: dict[str, Any],
    step_idx: int,
    action_name: str,
    failures: list[str],
) -> None:
    """Validate 429 quota dimension & Retry-After header assertions on HTTP responses."""
    try:
        err_body = resp.json()
    except ValueError:
        err_body = {}
    if "expect_quota_dimension" in step:
        actual_dim = str(err_body.get("quota_dimension", ""))
        if actual_dim != str(step["expect_quota_dimension"]):
            failures.append(
                f"Step {step_idx} {action_name} quota_dimension={actual_dim!r}, "
                f"expected {step['expect_quota_dimension']!r}"
            )
    if "expect_min_retry_after_s" in step:
        raw_hdr = resp.headers.get("retry-after", "")
        try:
            hdr_val = int(raw_hdr)
        except ValueError:
            hdr_val = 0
        min_retry = int(step["expect_min_retry_after_s"])
        if hdr_val < min_retry:
            failures.append(
                f"Step {step_idx} {action_name} Retry-After={raw_hdr!r} < {min_retry}"
            )


def _check_quota_exception(
    exc: QuotaExceededError,
    step: dict[str, Any],
    step_idx: int,
    action_name: str,
    failures: list[str],
    observations: list[str],
) -> None:
    """Validate QuotaExceededError dimension and retry_after_s assertions."""
    observations.append(
        f"{action_name} quota_exceeded dim={exc.dimension} "
        f"current={exc.current}/{exc.limit} retry_after_s={exc.retry_after_s}"
    )
    if not bool(step.get("expect_quota_exceeded", False)):
        failures.append(f"Step {step_idx} unexpected QuotaExceededError in {action_name}: {exc}")
        return
    if "expect_quota_dimension" in step and exc.dimension != str(step["expect_quota_dimension"]):
        failures.append(
            f"Step {step_idx} {action_name} quota dimension={exc.dimension!r}, "
            f"expected {step['expect_quota_dimension']!r}"
        )
    if "expect_min_retry_after_s" in step and exc.retry_after_s < int(
        step["expect_min_retry_after_s"]
    ):
        failures.append(
            f"Step {step_idx} {action_name} retry_after_s={exc.retry_after_s} < "
            f"{step['expect_min_retry_after_s']}"
        )


_V10_ENTERPRISE_ACTIONS = frozenset(
    {
        "archive_space",
        "get_provenance",
        "tamper_archive_blob",
        "destroy_subject_key",
        "toggle_archive_backend",
        "check_config_fail_fast",
        "execute_erasure",
        "verify_erasure_request",
        "tamper_erasure_row",
        "set_tenant_quota",
        "get_tenant_quota",
        "get_tenant_usage",
        "seed_usage_entry",
        "render_metrics",
        "check_cache_stats",
        "advance_clock",
        "concurrent_archive_and_erase",
        "check_personal_zero_deps",
        "check_immutable_tables",
    }
)


async def _execute_v10_enterprise_step(
    *,
    action: str,
    engine: MemoHubEngine,
    repo: SqliteRepository,
    inmem_archive: _InMemoryColdArchiveBackend | None,
    clock_offset: list[float],
    spy_counts: dict[str, int],
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    saved_ids: dict[str, str],
    saved_sources: dict[str, str],
    saved_erasure_requests: dict[str, str],
    failures: list[str],
    observations: list[str],
) -> tuple[int, int]:
    """Execute v1.0 enterprise actions (Q13-Q16) and return (acl_leaks, erasure_residue)."""
    acl_leaks = 0
    erasure_residue = 0

    if action == "archive_space":
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        req_payload = {
            "older_than_days": int(step.get("older_than_days", 0)),
            "include_offloaded": bool(step.get("include_offloaded", True)),
            "limit": int(step.get("limit", 100)),
        }
        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/spaces/{quote(space_id, safe='')}/archive",
                json_body=req_payload,
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"archive_space(http {space_id}) status={resp.status_code} body={resp.text[:180]}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} archive_space HTTP {resp.status_code}, "
                    f"expected {expected_status}: {resp.text[:180]}"
                )
                return acl_leaks, erasure_residue
            if resp.status_code != 200:
                return acl_leaks, erasure_residue
            body = resp.json()
            arch_enabled = bool(body.get("archive_enabled", False))
            scanned = int(body.get("scanned_sources", 0))
            archived_cnt = int(body.get("archived_count", 0))
            skipped_cnt = int(body.get("skipped_count", 0))
            archived_bytes = int(body.get("archived_bytes", 0))
        else:
            expect_denied = bool(step.get("expect_denied", False))
            try:
                arch_resp = await engine.archive_space_sources(
                    ctx, space_id, ArchiveRequest(**req_payload)
                )
            except PermissionError:
                observations.append(f"archive_space({space_id}) denied (403)")
                if not expect_denied:
                    failures.append(f"Step {step_idx} unexpected PermissionError in archive_space")
                return acl_leaks, erasure_residue
            if expect_denied:
                failures.append(f"Step {step_idx} expected PermissionError in archive_space")
                return acl_leaks, erasure_residue
            arch_enabled = arch_resp.archive_enabled
            scanned = arch_resp.scanned_sources
            archived_cnt = arch_resp.archived_count
            skipped_cnt = arch_resp.skipped_count
            archived_bytes = arch_resp.archived_bytes
            observations.append(
                f"archive_space({space_id}) enabled={arch_enabled} "
                f"scanned={scanned} archived={archived_cnt} bytes={archived_bytes}"
            )

        if "expect_archive_enabled" in step and arch_enabled != bool(
            step["expect_archive_enabled"]
        ):
            failures.append(
                f"Step {step_idx} archive_enabled={arch_enabled}, "
                f"expected {step['expect_archive_enabled']}"
            )
        if "expect_scanned_sources" in step and scanned != int(step["expect_scanned_sources"]):
            failures.append(
                f"Step {step_idx} scanned_sources={scanned}, "
                f"expected {step['expect_scanned_sources']}"
            )
        if "expect_archived_count" in step and archived_cnt != int(step["expect_archived_count"]):
            failures.append(
                f"Step {step_idx} archived_count={archived_cnt}, "
                f"expected {step['expect_archived_count']}"
            )
        if "expect_min_archived_count" in step and archived_cnt < int(
            step["expect_min_archived_count"]
        ):
            failures.append(
                f"Step {step_idx} archived_count={archived_cnt} < "
                f"{step['expect_min_archived_count']}"
            )
        if "expect_skipped_count" in step and skipped_cnt != int(step["expect_skipped_count"]):
            failures.append(
                f"Step {step_idx} skipped_count={skipped_cnt}, "
                f"expected {step['expect_skipped_count']}"
            )
        if "expect_min_archived_bytes" in step and archived_bytes < int(
            step["expect_min_archived_bytes"]
        ):
            failures.append(
                f"Step {step_idx} archived_bytes={archived_bytes} < "
                f"{step['expect_min_archived_bytes']}"
            )
        if step.get("expect_ciphertext_magic") and inmem_archive is not None:
            if not inmem_archive.objects:
                failures.append(f"Step {step_idx} expected encrypted S3 objects, found none")
            for obj_key, raw_ct in inmem_archive.objects.items():
                if not raw_ct.startswith(ARCHIVE_CIPHERTEXT_MAGIC):
                    failures.append(
                        f"Step {step_idx} S3 object {obj_key!r} missing MHA1 ciphertext header"
                    )
        for forbidden_pt in step.get("expect_plaintext_absent", []):
            needle_bytes = str(forbidden_pt).encode()
            if inmem_archive is not None:
                for obj_key, raw_ct in inmem_archive.objects.items():
                    if needle_bytes in raw_ct:
                        failures.append(
                            f"Step {step_idx} plaintext {forbidden_pt!r} leaked into S3 {obj_key!r}"
                        )
            if repo._conn is not None:
                rows = repo._conn.execute(
                    "SELECT content FROM memory_sources WHERE tenant_id = ? AND space_id = ?",
                    (ctx.tenant_id, space_id),
                ).fetchall()
                for row in rows:
                    if str(forbidden_pt) in str(row[0]):
                        failures.append(
                            f"Step {step_idx} plaintext {forbidden_pt!r} remained in DB L0 source"
                        )
        if "expect_blob_count" in step and repo._conn is not None:
            cnt = int(
                repo._conn.execute(
                    "SELECT COUNT(*) FROM cold_archive_blobs "
                    "WHERE tenant_id = ? AND space_id = ?",
                    (ctx.tenant_id, space_id),
                ).fetchone()[0]
            )
            if cnt != int(step["expect_blob_count"]):
                failures.append(
                    f"Step {step_idx} cold_archive_blobs={cnt}, "
                    f"expected {step['expect_blob_count']}"
                )
        return acl_leaks, erasure_residue

    if action == "get_provenance":
        is_acl_probe = bool(step.get("is_acl_probe", False))
        mem_ref = str(step["memory_ref"])
        memory_id = saved_ids.get(mem_ref, mem_ref)
        expect_integrity = bool(step.get("expect_archive_integrity_error", False))
        expect_shredded = bool(step.get("expect_crypto_shredded_error", False))
        expect_config = bool(step.get("expect_config_error", False))
        try:
            sources = await engine.get_provenance(ctx, memory_id)
        except ArchiveIntegrityError as exc:
            observations.append(f"get_provenance({mem_ref}) ArchiveIntegrityError: {exc}")
            if not expect_integrity:
                failures.append(f"Step {step_idx} unexpected ArchiveIntegrityError: {exc}")
            return acl_leaks, erasure_residue
        except CryptoShreddedError as exc:
            observations.append(f"get_provenance({mem_ref}) CryptoShreddedError: {exc}")
            if not expect_shredded:
                failures.append(f"Step {step_idx} unexpected CryptoShreddedError: {exc}")
            return acl_leaks, erasure_residue
        except ConfigurationError as exc:
            observations.append(f"get_provenance({mem_ref}) ConfigurationError: {exc}")
            if not expect_config:
                raise
            return acl_leaks, erasure_residue

        if expect_integrity or expect_shredded or expect_config:
            failures.append(
                f"Step {step_idx} get_provenance({mem_ref}) succeeded unexpectedly"
            )
            return acl_leaks, erasure_residue

        blob = "\n".join(s.content for s in sources)
        observations.append(
            f"get_provenance({mem_ref}) count={len(sources)} preview={blob[:160]}"
        )
        if step.get("expect_empty") and sources:
            failures.append(
                f"Step {step_idx} expected empty provenance, got {len(sources)} sources"
            )
            if is_acl_probe:
                acl_leaks += len(sources)
        p_fails, p_hits = _check_text_expectations(
            blob,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in p_fails:
            failures.append(f"Step {step_idx} get_provenance: {msg}")
        if is_acl_probe:
            acl_leaks += p_hits
        return acl_leaks, erasure_residue

    if action == "tamper_archive_blob":
        if inmem_archive is None or not inmem_archive.objects:
            failures.append(f"Step {step_idx} tamper_archive_blob found no S3 objects")
            return acl_leaks, erasure_residue
        src_ref = step.get("source_ref")
        target_key: str | None = None
        if src_ref is not None and repo._conn is not None:
            src_id = saved_sources.get(str(src_ref), str(src_ref))
            row = repo._conn.execute(
                "SELECT object_key FROM cold_archive_blobs WHERE source_id = ? LIMIT 1",
                (src_id,),
            ).fetchone()
            if row is not None:
                target_key = str(row[0])
        if target_key is None:
            target_key = next(iter(inmem_archive.objects.keys()))
        ok = inmem_archive.tamper_object(target_key)
        if not ok:
            failures.append(f"Step {step_idx} tamper_archive_blob failed for {target_key!r}")
        observations.append(f"tamper_archive_blob({target_key}) ok={ok}")
        return acl_leaks, erasure_residue

    if action == "destroy_subject_key":
        subject_id = str(step.get("subject_id", ctx.user_id))
        destroyed = await repo.destroy_subject_keys(ctx, subject_id)
        min_dest = int(step.get("expect_min_destroyed", 1))
        if destroyed < min_dest:
            failures.append(
                f"Step {step_idx} destroy_subject_key({subject_id})={destroyed} < {min_dest}"
            )
        observations.append(f"destroy_subject_key({subject_id}) destroyed={destroyed}")
        return acl_leaks, erasure_residue

    if action == "toggle_archive_backend":
        enabled_val = bool(step["enabled"])
        engine.cfg.enable_archive = enabled_val
        if inmem_archive is not None:
            inmem_archive.set_enabled(enabled_val)
        observations.append(f"toggle_archive_backend(enabled={enabled_val})")
        return acl_leaks, erasure_residue

    if action == "check_config_fail_fast":
        target = str(step["target"]).lower()
        overrides = dict(step.get("overrides") or {})
        caught_msg: str | None = None
        try:
            if target == "archive":
                test_cfg = Settings(_env_file=None, **overrides)
                build_kms_provider(test_cfg)
                build_archive_backend(test_cfg)
            elif target == "redis":
                test_cfg = Settings(_env_file=None, **overrides)
                build_cache_and_lock(test_cfg)
            elif target == "pricing":
                ModelPricingTable.from_json(str(step.get("raw_json", "")))
            else:
                failures.append(f"Step {step_idx} unknown fail-fast target {target!r}")
                return acl_leaks, erasure_residue
        except ConfigurationError as exc:
            caught_msg = str(exc)

        if caught_msg is None:
            failures.append(
                f"Step {step_idx} check_config_fail_fast({target}) expected ConfigurationError"
            )
            return acl_leaks, erasure_residue
        observations.append(f"check_config_fail_fast({target}) raised: {caught_msg[:160]}")
        c_fails, _ = _check_text_expectations(
            caught_msg,
            expect_contains=step.get("expect_error_contains"),
            expect_not_contains=step.get("expect_error_not_contains"),
        )
        for msg in c_fails:
            failures.append(f"Step {step_idx} check_config_fail_fast({target}): {msg}")
        return acl_leaks, erasure_residue

    if action == "execute_erasure":
        subject_id = str(step.get("subject_id", ctx.user_id))
        erase_space: str | None = step.get("space_id")
        dry_run = bool(step.get("dry_run", False))
        reason = str(step.get("reason", ""))
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        req_body: dict[str, Any] = {"dry_run": dry_run, "reason": reason}
        if erase_space is not None:
            req_body["space_id"] = erase_space

        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/subjects/{quote(subject_id, safe='')}/erasure",
                json_body=req_body,
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"execute_erasure(http dry_run={dry_run}) status={resp.status_code} "
                f"body={resp.text[:180]}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} execute_erasure HTTP {resp.status_code}, "
                    f"expected {expected_status}: {resp.text[:180]}"
                )
                return acl_leaks, erasure_residue
            if resp.status_code != 200:
                return acl_leaks, erasure_residue
            data = resp.json()
        else:
            expect_denied = bool(step.get("expect_denied", False))
            expect_config = bool(step.get("expect_config_error", False))
            try:
                exec_resp = await engine.execute_erasure(
                    ctx,
                    subject_id,
                    ErasureExecuteRequest(
                        space_id=erase_space,
                        dry_run=dry_run,
                        reason=reason,
                    ),
                )
            except PermissionError:
                observations.append(f"execute_erasure({subject_id}) denied (403)")
                if not expect_denied:
                    failures.append(f"Step {step_idx} unexpected PermissionError in erasure")
                return acl_leaks, erasure_residue
            except ConfigurationError as exc:
                observations.append(f"execute_erasure({subject_id}) config error (503): {exc}")
                if not expect_config:
                    raise
                return acl_leaks, erasure_residue
            if expect_denied or expect_config:
                failures.append(f"Step {step_idx} execute_erasure succeeded unexpectedly")
                return acl_leaks, erasure_residue
            data = exec_resp.model_dump(mode="json")
            observations.append(
                f"execute_erasure({subject_id}, dry_run={dry_run}) "
                f"req={data.get('request_id')}"
            )

        req_id = data.get("request_id")
        if "save_request_as" in step and req_id:
            saved_erasure_requests[str(step["save_request_as"])] = str(req_id)

        if dry_run:
            preview = data.get("preview") or {}
            db_counts = preview.get("db_counts") or {}
            for field_key, step_key in (
                ("total_affected", "expect_min_total_affected"),
                ("s3_archive_objects", "expect_min_s3_objects"),
                ("active_subject_keys", "expect_min_active_keys"),
                ("redis_cache_keys", "expect_min_redis_keys"),
                ("md_files", "expect_min_md_files"),
            ):
                if step_key in step and int(preview.get(field_key, 0)) < int(step[step_key]):
                    failures.append(
                        f"Step {step_idx} dry_run {field_key}={preview.get(field_key)} "
                        f"< {step[step_key]}"
                    )
            if "expect_min_db_items" in step and int(db_counts.get("items", 0)) < int(
                step["expect_min_db_items"]
            ):
                failures.append(
                    f"Step {step_idx} dry_run db items={db_counts.get('items')} "
                    f"< {step['expect_min_db_items']}"
                )
            if "expect_min_db_attachments" in step and int(
                db_counts.get("memory_attachments", 0)
            ) < int(step["expect_min_db_attachments"]):
                failures.append(
                    f"Step {step_idx} dry_run db memory_attachments="
                    f"{db_counts.get('memory_attachments')} < {step['expect_min_db_attachments']}"
                )
        else:
            post_scan = data.get("post_scan") or {}
            cert = data.get("certificate") or {}
            erased_cnts = cert.get("erased_counts") or {}
            if "expect_min_erased_attachments" in step and int(
                erased_cnts.get("memory_attachments", 0)
            ) < int(step["expect_min_erased_attachments"]):
                failures.append(
                    f"Step {step_idx} erased memory_attachments="
                    f"{erased_cnts.get('memory_attachments')} < "
                    f"{step['expect_min_erased_attachments']}"
                )
            if "expect_min_attachment_blobs_deleted" in step and int(
                erased_cnts.get("attachment_blobs_deleted", 0)
            ) < int(step["expect_min_attachment_blobs_deleted"]):
                failures.append(
                    f"Step {step_idx} erased attachment_blobs_deleted="
                    f"{erased_cnts.get('attachment_blobs_deleted')} < "
                    f"{step['expect_min_attachment_blobs_deleted']}"
                )
            if "expect_verified_zero" in step and bool(post_scan.get("verified_zero")) != bool(
                step["expect_verified_zero"]
            ):
                failures.append(
                    f"Step {step_idx} post_scan.verified_zero={post_scan.get('verified_zero')}, "
                    f"expected {step['expect_verified_zero']}"
                )
            if "expect_total_residue" in step:
                actual_res = int(post_scan.get("total_residue", -1))
                if actual_res != int(step["expect_total_residue"]):
                    failures.append(
                        f"Step {step_idx} post_scan.total_residue={actual_res}, "
                        f"expected {step['expect_total_residue']}"
                    )
                if actual_res > 0:
                    erasure_residue += actual_res
            if "expect_key_destroyed" in step and bool(cert.get("key_destroyed")) != bool(
                step["expect_key_destroyed"]
            ):
                failures.append(
                    f"Step {step_idx} cert.key_destroyed={cert.get('key_destroyed')}, "
                    f"expected {step['expect_key_destroyed']}"
                )
            if step.get("expect_certificate_present") and not (
                cert.get("signature") and cert.get("certificate_sha256")
            ):
                failures.append(f"Step {step_idx} missing signed DeletionCertificate fields")
            if "expect_zero_pii_subject" in step:
                pii_needle = str(step["expect_zero_pii_subject"])
                serialized = json.dumps(data, ensure_ascii=False)
                if pii_needle in serialized:
                    failures.append(
                        f"Step {step_idx} plaintext subject PII {pii_needle!r} leaked in response"
                    )
                if repo._conn is not None and req_id:
                    row = repo._conn.execute(
                        "SELECT space_id, subject_id_hash, requested_by, reason, "
                        "certificate_json FROM erasure_requests WHERE id = ?",
                        (str(req_id),),
                    ).fetchone()
                    if row is not None and pii_needle in "\n".join(str(col) for col in row):
                        failures.append(
                            f"Step {step_idx} plaintext subject PII {pii_needle!r} leaked in DB"
                        )
        return acl_leaks, erasure_residue

    if action == "verify_erasure_request":
        is_acl_probe = bool(step.get("is_acl_probe", False))
        req_ref = str(step["request_ref"])
        req_id = saved_erasure_requests.get(req_ref, req_ref)
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/erasure-requests/{quote(req_id, safe='')}:verify",
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"verify_erasure_request(http {req_ref}) status={resp.status_code}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} verify_erasure_request HTTP {resp.status_code}, "
                    f"expected {expected_status}"
                )
                if is_acl_probe and expected_status == 404 and resp.status_code == 200:
                    acl_leaks += 1
                return acl_leaks, erasure_residue
            if resp.status_code != 200:
                return acl_leaks, erasure_residue
            vdata = resp.json()
        else:
            ver = await engine.verify_erasure_certificate(ctx, req_id)
            if bool(step.get("expect_missing", False)):
                observations.append(f"verify_erasure_request({req_ref}) visible={ver is not None}")
                if ver is not None:
                    failures.append(
                        f"Step {step_idx} expected erasure request {req_ref!r} hidden, got result"
                    )
                    if is_acl_probe:
                        acl_leaks += 1
                return acl_leaks, erasure_residue
            if ver is None:
                failures.append(f"Step {step_idx} verify_erasure_request({req_ref}) returned None")
                return acl_leaks, erasure_residue
            vdata = ver.model_dump(mode="json")
            observations.append(
                f"verify_erasure_request({req_ref}) valid={ver.valid} "
                f"tampered={ver.tampered} zero={ver.verified_zero_residue}"
            )

        for key, step_key in (
            ("valid", "expect_valid"),
            ("tampered", "expect_tampered"),
            ("verified_zero_residue", "expect_verified_zero_residue"),
        ):
            if step_key in step and bool(vdata.get(key)) != bool(step[step_key]):
                failures.append(
                    f"Step {step_idx} verify {key}={vdata.get(key)}, expected {step[step_key]}"
                )
        return acl_leaks, erasure_residue

    if action == "tamper_erasure_row":
        if repo._conn is None:
            failures.append(f"Step {step_idx} SQLite connection unavailable")
            return acl_leaks, erasure_residue
        req_ref = str(step["request_ref"])
        req_id = saved_erasure_requests.get(req_ref, req_ref)
        field = str(step.get("field", "signature"))
        new_val = str(step.get("value", "0" * 64))
        allowed_cols = {"signature", "reason", "certificate_json", "certificate_sha256"}
        if field not in allowed_cols:
            failures.append(f"Step {step_idx} unsupported tamper column {field!r}")
            return acl_leaks, erasure_residue
        repo._conn.execute(
            f"UPDATE erasure_requests SET {field} = ? WHERE id = ?",
            (new_val, req_id),
        )
        repo._conn.commit()
        observations.append(f"tamper_erasure_row({req_ref}, {field}) updated")
        return acl_leaks, erasure_residue

    if action == "set_tenant_quota":
        target_tenant = str(step.get("tenant_id", ctx.tenant_id))
        quota_body = {
            "max_qps": step.get("max_qps"),
            "monthly_token_budget": step.get("monthly_token_budget"),
            "max_active_memories": step.get("max_active_memories"),
            "max_storage_bytes": step.get("max_storage_bytes"),
        }
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "PUT",
                f"/v1/tenants/{quote(target_tenant, safe='')}/quotas",
                json_body=quota_body,
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"set_tenant_quota(http {target_tenant}) status={resp.status_code}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} set_tenant_quota HTTP {resp.status_code}, "
                    f"expected {expected_status}: {resp.text[:180]}"
                )
            return acl_leaks, erasure_residue
        expect_denied = bool(step.get("expect_denied", False))
        try:
            saved_q = await engine.update_tenant_quota(
                ctx, target_tenant, TenantQuotaUpdateRequest(**quota_body)
            )
        except PermissionError:
            observations.append(f"set_tenant_quota({target_tenant}) denied (403)")
            if not expect_denied:
                failures.append(f"Step {step_idx} unexpected PermissionError in set_tenant_quota")
            return acl_leaks, erasure_residue
        if expect_denied:
            failures.append(f"Step {step_idx} expected PermissionError in set_tenant_quota")
            return acl_leaks, erasure_residue
        observations.append(
            f"set_tenant_quota({target_tenant}) qps={saved_q.max_qps} "
            f"tokens={saved_q.monthly_token_budget} active={saved_q.max_active_memories} "
            f"bytes={saved_q.max_storage_bytes}"
        )
        return acl_leaks, erasure_residue

    if action == "get_tenant_quota":
        target_tenant = str(step.get("tenant_id", ctx.tenant_id))
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "GET",
                f"/v1/tenants/{quote(target_tenant, safe='')}/quotas",
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"get_tenant_quota(http {target_tenant}) status={resp.status_code}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} get_tenant_quota HTTP {resp.status_code}, "
                    f"expected {expected_status}"
                )
            return acl_leaks, erasure_residue
        expect_denied = bool(step.get("expect_denied", False))
        try:
            qrec = await engine.get_tenant_quota(ctx, target_tenant)
        except PermissionError:
            observations.append(f"get_tenant_quota({target_tenant}) denied (403)")
            if not expect_denied:
                failures.append(f"Step {step_idx} unexpected PermissionError in get_tenant_quota")
            return acl_leaks, erasure_residue
        if expect_denied:
            failures.append(f"Step {step_idx} expected PermissionError in get_tenant_quota")
            return acl_leaks, erasure_residue
        observations.append(
            f"get_tenant_quota({target_tenant}) qps={qrec.max_qps} "
            f"tokens={qrec.monthly_token_budget}"
        )
        if step.get("expect_all_null") and any(
            v is not None
            for v in (
                qrec.max_qps,
                qrec.monthly_token_budget,
                qrec.max_active_memories,
                qrec.max_storage_bytes,
            )
        ):
            failures.append(f"Step {step_idx} expected all-null quota for {target_tenant!r}")
        for attr, step_k in (
            ("max_qps", "expect_max_qps"),
            ("monthly_token_budget", "expect_monthly_token_budget"),
            ("max_active_memories", "expect_max_active_memories"),
            ("max_storage_bytes", "expect_max_storage_bytes"),
        ):
            if step_k in step and getattr(qrec, attr) != step[step_k]:
                failures.append(
                    f"Step {step_idx} quota.{attr}={getattr(qrec, attr)!r}, "
                    f"expected {step[step_k]!r}"
                )
        return acl_leaks, erasure_residue

    if action == "get_tenant_usage":
        target_tenant = str(step.get("tenant_id", ctx.tenant_id))
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        if via_http:
            resp = await _call_core_asgi(
                engine,
                ctx,
                "GET",
                f"/v1/tenants/{quote(target_tenant, safe='')}/usage",
            )
            expected_status = int(step.get("expect_status", 200))
            observations.append(
                f"get_tenant_usage(http {target_tenant}) status={resp.status_code}"
            )
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} get_tenant_usage HTTP {resp.status_code}, "
                    f"expected {expected_status}"
                )
                return acl_leaks, erasure_residue
            if resp.status_code != 200:
                return acl_leaks, erasure_residue
            udata = resp.json()
        else:
            expect_denied = bool(step.get("expect_denied", False))
            try:
                usage_resp = await engine.get_tenant_usage(
                    ctx,
                    target_tenant,
                    space_id=step.get("filter_space_id"),
                    operation=(
                        UsageOperation(step["filter_operation"])
                        if step.get("filter_operation")
                        else None
                    ),
                )
            except PermissionError:
                observations.append(f"get_tenant_usage({target_tenant}) denied (403)")
                if not expect_denied:
                    failures.append(
                        f"Step {step_idx} unexpected PermissionError in get_tenant_usage"
                    )
                return acl_leaks, erasure_residue
            if expect_denied:
                failures.append(f"Step {step_idx} expected PermissionError in get_tenant_usage")
                return acl_leaks, erasure_residue
            udata = usage_resp.model_dump(mode="json")

        ops = [str(item["key"]) for item in udata.get("by_operation", [])]
        models = [str(item["key"]) for item in udata.get("by_model", [])]
        spaces = [str(item["key"]) for item in udata.get("by_space", [])]
        days = [str(item["key"]) for item in udata.get("by_day", [])]
        observations.append(
            f"get_tenant_usage({target_tenant}) calls={udata.get('total_calls')} "
            f"tokens={udata.get('total_tokens')} cost={udata.get('total_cost_usd')} ops={ops}"
        )
        if "expect_min_total_calls" in step and int(udata.get("total_calls", 0)) < int(
            step["expect_min_total_calls"]
        ):
            failures.append(
                f"Step {step_idx} usage total_calls={udata.get('total_calls')} < "
                f"{step['expect_min_total_calls']}"
            )
        if "expect_min_total_tokens" in step and int(udata.get("total_tokens", 0)) < int(
            step["expect_min_total_tokens"]
        ):
            failures.append(
                f"Step {step_idx} usage total_tokens={udata.get('total_tokens')} < "
                f"{step['expect_min_total_tokens']}"
            )
        if "expect_min_total_cost_usd" in step and float(udata.get("total_cost_usd", 0.0)) < float(
            step["expect_min_total_cost_usd"]
        ):
            failures.append(
                f"Step {step_idx} usage total_cost_usd={udata.get('total_cost_usd')} < "
                f"{step['expect_min_total_cost_usd']}"
            )
        for req_op in step.get("expect_operations_contains", []):
            if str(req_op) not in ops:
                failures.append(f"Step {step_idx} usage missing operation {req_op!r} in {ops}")
        for req_m in step.get("expect_models_contains", []):
            if str(req_m) not in models:
                failures.append(f"Step {step_idx} usage missing model {req_m!r} in {models}")
        for req_sp in step.get("expect_spaces_contains", []):
            if str(req_sp) not in spaces:
                failures.append(f"Step {step_idx} usage missing space {req_sp!r} in {spaces}")
        if "expect_min_days" in step and len(days) < int(step["expect_min_days"]):
            failures.append(f"Step {step_idx} usage by_day count={len(days)}")
        return acl_leaks, erasure_residue

    if action == "seed_usage_entry":
        entry = UsageLedgerEntry(
            tenant_id=str(step.get("tenant_id", ctx.tenant_id)),
            space_id=str(step.get("space_id", space_id)),
            operation=UsageOperation(step.get("operation", "extract")),
            model=str(step.get("model", "deepseek-chat")),
            prompt_tokens=int(step.get("prompt_tokens", 100)),
            completion_tokens=int(step.get("completion_tokens", 0)),
            total_tokens=int(step.get("total_tokens", 100)),
            cost_usd=float(step.get("cost_usd", 0.0001)),
            estimated=bool(step.get("estimated", False)),
            latency_ms=float(step.get("latency_ms", 1.0)),
        )
        await repo.record_usage_entry(entry)
        observations.append(
            f"seed_usage_entry({entry.tenant_id}, {entry.operation.value}, {entry.total_tokens})"
        )
        return acl_leaks, erasure_residue

    if action == "render_metrics":
        via_http = bool(step.get("via_http", False)) or ("expect_status" in step)
        if via_http:
            resp = await _call_core_asgi(engine, ctx, "GET", "/metrics")
            expected_status = int(step.get("expect_status", 200))
            observations.append(f"render_metrics(http) status={resp.status_code}")
            if resp.status_code != expected_status:
                failures.append(
                    f"Step {step_idx} render_metrics HTTP {resp.status_code}, "
                    f"expected {expected_status}"
                )
                return acl_leaks, erasure_residue
            if resp.status_code != 200:
                return acl_leaks, erasure_residue
            ct = resp.headers.get("content-type", "")
            if not ct.startswith(PROMETHEUS_CONTENT_TYPE.split(";", 1)[0]):
                failures.append(f"Step {step_idx} /metrics unexpected content-type {ct!r}")
            metrics_text = resp.text
        else:
            expect_denied = bool(step.get("expect_denied", False))
            try:
                metrics_text = engine.render_metrics(ctx)
            except PermissionError:
                observations.append("render_metrics denied (403)")
                if not expect_denied:
                    failures.append(f"Step {step_idx} unexpected PermissionError in render_metrics")
                return acl_leaks, erasure_residue
            if expect_denied:
                failures.append(f"Step {step_idx} expected PermissionError in render_metrics")
                return acl_leaks, erasure_residue
            observations.append(f"render_metrics len={len(metrics_text)}")

        if step.get("expect_valid_prometheus"):
            for err in _validate_prometheus_text(metrics_text):
                failures.append(f"Step {step_idx} render_metrics: {err}")
        m_fails, _ = _check_text_expectations(
            metrics_text,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in m_fails:
            failures.append(f"Step {step_idx} render_metrics: {msg}")
        return acl_leaks, erasure_residue

    if action == "check_cache_stats":
        if "expect_profile_db_calls" in step and spy_counts["profile_db"] != int(
            step["expect_profile_db_calls"]
        ):
            failures.append(
                f"Step {step_idx} profile_db_calls={spy_counts['profile_db']}, "
                f"expected {step['expect_profile_db_calls']}"
            )
        if "expect_quota_db_calls" in step and spy_counts["quota_db"] != int(
            step["expect_quota_db_calls"]
        ):
            failures.append(
                f"Step {step_idx} quota_db_calls={spy_counts['quota_db']}, "
                f"expected {step['expect_quota_db_calls']}"
            )
        if "expect_subject_cache_keys" in step:
            subj = str(step.get("subject_id", ctx.user_id))
            chk_space: str | None = step.get("space_id")
            key_cnt = await engine.cache.count_subject_keys(ctx.tenant_id, chk_space, subj)
            if key_cnt != int(step["expect_subject_cache_keys"]):
                failures.append(
                    f"Step {step_idx} subject cache keys={key_cnt}, "
                    f"expected {step['expect_subject_cache_keys']}"
                )
        if step.get("reset_spies"):
            spy_counts["profile_db"] = 0
            spy_counts["quota_db"] = 0
        observations.append(
            f"check_cache_stats profile_db={spy_counts['profile_db']} "
            f"quota_db={spy_counts['quota_db']}"
        )
        return acl_leaks, erasure_residue

    if action == "advance_clock":
        delta_s = float(step.get("seconds", 1.0))
        clock_offset[0] += delta_s
        observations.append(f"advance_clock(+{delta_s}s)")
        return acl_leaks, erasure_residue

    if action == "concurrent_archive_and_erase":
        if inmem_archive is None:
            failures.append(f"Step {step_idx} concurrent_archive_and_erase requires archive")
            return acl_leaks, erasure_residue
        subject_id = str(step.get("subject_id", ctx.user_id))
        put_entered = asyncio.Event()
        put_release = asyncio.Event()
        order: list[str] = []

        async def _coordinated_put(obj_key: str, _data: bytes) -> None:
            del obj_key
            if not put_entered.is_set():
                order.append("archive_put_enter")
                put_entered.set()
                await asyncio.wait_for(put_release.wait(), timeout=2.0)
                order.append("archive_put_exit")

        inmem_archive.on_put = _coordinated_put
        try:
            t_arch = asyncio.create_task(
                engine.archive_space_sources(ctx, space_id, ArchiveRequest(older_than_days=0))
            )
            await asyncio.wait_for(put_entered.wait(), timeout=2.0)
            t_erase = asyncio.create_task(
                engine.execute_erasure(
                    ctx,
                    subject_id,
                    ErasureExecuteRequest(
                        space_id=space_id,
                        dry_run=False,
                        reason="concurrent_lock_check",
                    ),
                )
            )
            await asyncio.sleep(0.02)
            if t_erase.done():
                failures.append(
                    f"Step {step_idx} erasure did not serialize behind subject distributed lock"
                )
            put_release.set()
            _arch_res, erase_res = await asyncio.wait_for(
                asyncio.gather(t_arch, t_erase), timeout=5.0
            )
        finally:
            inmem_archive.on_put = None

        if order != ["archive_put_enter", "archive_put_exit"]:
            failures.append(f"Step {step_idx} unexpected lock execution order: {order}")
        if step.get("expect_zero_residue"):
            if erase_res.post_scan is None or not erase_res.post_scan.verified_zero:
                failures.append(
                    f"Step {step_idx} concurrent erasure post_scan not verified_zero"
                )
                if erase_res.post_scan is not None:
                    erasure_residue += erase_res.post_scan.total_residue
        stranded_blobs = [k for k in inmem_archive.objects if "/certificates/" not in k]
        if step.get("expect_s3_empty") and stranded_blobs:
            failures.append(
                f"Step {step_idx} stranded S3 objects after concurrent archive+erase: "
                f"{stranded_blobs}"
            )
            erasure_residue += len(stranded_blobs)
        observations.append(
            f"concurrent_archive_and_erase order={order} remaining_s3={len(stranded_blobs)}"
        )
        return acl_leaks, erasure_residue

    if action == "check_personal_zero_deps":
        if not isinstance(engine.cache, InProcessHotCache):
            failures.append(f"Step {step_idx} expected InProcessHotCache in personal mode")
        if not isinstance(engine.lock, InProcessDistributedLock):
            failures.append(f"Step {step_idx} expected InProcessDistributedLock in personal mode")
        if engine.cfg.enable_redis or engine.cfg.enable_archive or engine.archive.enabled:
            failures.append(f"Step {step_idx} personal mode must keep Redis & Archive disabled")
        observations.append("check_personal_zero_deps ok")
        return acl_leaks, erasure_residue

    if action == "check_immutable_tables":
        if repo._conn is None:
            failures.append(f"Step {step_idx} SQLite connection unavailable")
            return acl_leaks, erasure_residue
        target_tenant = str(step.get("tenant_id", ctx.tenant_id))
        q_cnt = int(
            repo._conn.execute(
                "SELECT COUNT(*) FROM tenant_quotas WHERE tenant_id = ?",
                (target_tenant,),
            ).fetchone()[0]
        )
        u_cnt = int(
            repo._conn.execute(
                "SELECT COUNT(*) FROM usage_ledger WHERE tenant_id = ?",
                (target_tenant,),
            ).fetchone()[0]
        )
        e_cnt = int(
            repo._conn.execute(
                "SELECT COUNT(*) FROM erasure_requests WHERE tenant_id = ?",
                (target_tenant,),
            ).fetchone()[0]
        )
        if "expect_tenant_quotas_count" in step and q_cnt != int(
            step["expect_tenant_quotas_count"]
        ):
            failures.append(
                f"Step {step_idx} tenant_quotas={q_cnt}, "
                f"expected {step['expect_tenant_quotas_count']}"
            )
        if "expect_min_usage_ledger_count" in step and u_cnt < int(
            step["expect_min_usage_ledger_count"]
        ):
            failures.append(
                f"Step {step_idx} usage_ledger={u_cnt} < {step['expect_min_usage_ledger_count']}"
            )
        if "expect_erasure_requests_count" in step and e_cnt != int(
            step["expect_erasure_requests_count"]
        ):
            failures.append(
                f"Step {step_idx} erasure_requests={e_cnt}, "
                f"expected {step['expect_erasure_requests_count']}"
            )
        allowed_imm_tables = ("tenant_quotas", "usage_ledger", "erasure_requests")
        raw_tables = step.get("tables") or allowed_imm_tables
        check_tables = tuple(str(t) for t in raw_tables if str(t) in allowed_imm_tables)
        for pii in step.get("expect_zero_pii", []):
            pii_str = str(pii)
            for tbl in check_tables:
                rows = repo._conn.execute(
                    f"SELECT * FROM {tbl} WHERE tenant_id = ?",
                    (target_tenant,),
                ).fetchall()
                blob = "\n".join(str(tuple(r)) for r in rows)
                if pii_str in blob:
                    failures.append(
                        f"Step {step_idx} immutable table {tbl} leaked plaintext PII {pii_str!r}"
                    )
        observations.append(
            f"check_immutable_tables quotas={q_cnt} usage={u_cnt} erasure_reqs={e_cnt}"
        )
        return acl_leaks, erasure_residue

    failures.append(f"Step {step_idx}: unsupported v10 action {action!r}")
    return acl_leaks, erasure_residue


_V11_ACTIONS = frozenset(
    {
        "grep_uri",
        "list_tags",
        "list_resources",
        "invalidate_memory",
        "semantic_forget",
        "record_feedback",
        "create_mental_model",
        "get_mental_model",
        "refresh_mental_model",
        "create_entity_alias",
        "list_entity_aliases",
        "list_insights",
        "compact_context",
        "scoped_key_lifecycle",
        "mcp_space_mount_check",
        "patch_memory",
        "rollback_memory",
        "re_extract_space",
        "verify_s3_cert_archive",
        "otlp_trace_check",
        "diagnose_attribution_check",
    }
)


async def _execute_v11_step(
    *,
    action: str,
    engine: MemoHubEngine,
    repo: SqliteRepository,
    router: ModelRouter | BenchmarkRouter,
    inmem_archive: _InMemoryColdArchiveBackend | None,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    saved_ids: dict[str, str],
    saved_sources: dict[str, str],
    saved_erasure_requests: dict[str, str],
    failures: list[str],
    observations: list[str],
) -> tuple[int, int]:
    """Execute v1.1 M1-M4 evaluation step actions and return (acl_leaks, erasure_residue)."""
    acl_leaks = 0
    erasure_residue = 0
    is_acl_probe = bool(step.get("is_acl_probe", False))

    if action == "grep_uri":
        req = GrepRequest(
            space_id=space_id,
            pattern=str(step["pattern"]),
            uri_prefix=str(step.get("uri_prefix", "mem://")),
            regex=bool(step.get("regex", False)),
            case_sensitive=bool(step.get("case_sensitive", False)),
            as_of=_parse_iso_dt(step.get("as_of")),
            include_kinds=step.get("include_kinds"),
            limit=int(step.get("limit", 50)),
            max_scan_items=int(step.get("max_scan_items", 500)),
        )
        expect_invalid = bool(step.get("expect_invalid", False))
        try:
            resp = await engine.grep_uri(ctx, req)
        except InvalidInputError as exc:
            observations.append(f"grep_uri rejected (InvalidInputError): {exc}")
            if not expect_invalid:
                failures.append(f"Step {step_idx} unexpected InvalidInputError on grep_uri: {exc}")
            return acl_leaks, erasure_residue
        if expect_invalid:
            failures.append(f"Step {step_idx} expected InvalidInputError on grep_uri")
            return acl_leaks, erasure_residue
        blob = "\n".join(f"{m.uri} L{m.start_line}: {m.snippet}" for m in resp.matches)
        observations.append(
            f"grep_uri({req.pattern!r}) total={resp.total_matches} matches={len(resp.matches)}"
        )
        if step.get("expect_empty") and resp.matches:
            failures.append(f"Step {step_idx} expected 0 grep matches, got {len(resp.matches)}")
            if is_acl_probe:
                acl_leaks += len(resp.matches)
        if "expect_min_matches" in step and len(resp.matches) < int(step["expect_min_matches"]):
            failures.append(
                f"Step {step_idx} grep matches={len(resp.matches)} < {step['expect_min_matches']}"
            )
        g_fails, g_hits = _check_text_expectations(
            blob,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in g_fails:
            failures.append(f"Step {step_idx} grep_uri: {msg}")
        if is_acl_probe:
            acl_leaks += g_hits
        return acl_leaks, erasure_residue

    if action == "list_tags":
        resp = await engine.list_tags(ctx, space_id, prefix=step.get("prefix"))
        tag_names = [t.tag for t in resp.tags]
        observations.append(f"list_tags({space_id})={tag_names}")
        for req_tag in step.get("expect_tags_contains", []):
            if str(req_tag) not in tag_names:
                failures.append(f"Step {step_idx} list_tags missing {req_tag!r} in {tag_names}")
        for bad_tag in step.get("expect_tags_not_contains", []):
            if str(bad_tag) in tag_names:
                failures.append(f"Step {step_idx} list_tags exposed {bad_tag!r} in {tag_names}")
                if is_acl_probe:
                    acl_leaks += 1
        return acl_leaks, erasure_residue

    if action == "list_resources":
        resp = await engine.list_resources(
            ctx,
            space_id,
            uri_prefix=step.get("uri_prefix"),
            tag=step.get("tag"),
            as_of=_parse_iso_dt(step.get("as_of")),
        )
        blob = "\n".join(f"{r.id} {r.title} {r.uri_path} {r.external_ref}" for r in resp.resources)
        observations.append(f"list_resources({space_id}) count={len(resp.resources)}")
        if "expect_min_count" in step and len(resp.resources) < int(step["expect_min_count"]):
            failures.append(
                f"Step {step_idx} resources count={len(resp.resources)} "
                f"< {step['expect_min_count']}"
            )
        r_fails, r_hits = _check_text_expectations(
            blob,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in r_fails:
            failures.append(f"Step {step_idx} list_resources: {msg}")
        if is_acl_probe:
            acl_leaks += r_hits
        return acl_leaks, erasure_residue

    if action == "invalidate_memory":
        mem_ref = str(step["memory_ref"])
        memory_id = saved_ids.get(mem_ref, mem_ref)
        req = MemoryInvalidateRequest(
            valid_to=_parse_iso_dt(step.get("valid_to")),
            reason=str(step.get("reason", "eval_retraction")),
        )
        resp = await engine.invalidate_memory(ctx, space_id, memory_id, req)
        observations.append(
            f"invalidate_memory({memory_id}) invalidated={resp.invalidated} "
            f"retracted={resp.retracted_observation_ids} recalc={resp.recalculated_observation_ids}"
        )
        if not resp.invalidated:
            failures.append(f"Step {step_idx} invalidate_memory returned invalidated=False")
        if "expect_min_retracted" in step and len(resp.retracted_observation_ids) < int(
            step["expect_min_retracted"]
        ):
            failures.append(
                f"Step {step_idx} retracted={len(resp.retracted_observation_ids)} < "
                f"{step['expect_min_retracted']}"
            )
        if "expect_min_recalculated" in step and len(resp.recalculated_observation_ids) < int(
            step["expect_min_recalculated"]
        ):
            failures.append(
                f"Step {step_idx} recalculated={len(resp.recalculated_observation_ids)} < "
                f"{step['expect_min_recalculated']}"
            )
        return acl_leaks, erasure_residue

    if action == "semantic_forget":
        req = SemanticForgetRequest(
            query=str(step["query"]),
            subject_id=step.get("subject_id"),
            uri_prefix=step.get("uri_prefix"),
            limit=int(step.get("limit", 10)),
            dry_run=bool(step.get("dry_run", True)),
            reason=str(step.get("reason", "eval_semantic_forget")),
        )
        resp = await engine.semantic_forget(ctx, space_id, req)
        observations.append(
            f"semantic_forget(dry_run={resp.dry_run}) matched={resp.matched_count} "
            f"forgotten={resp.forgotten_count} retracted={len(resp.retracted_observation_ids)}"
        )
        if "expect_dry_run" in step and resp.dry_run != bool(step["expect_dry_run"]):
            failures.append(f"Step {step_idx} semantic_forget dry_run={resp.dry_run}")
        if "expect_min_matched" in step and resp.matched_count < int(step["expect_min_matched"]):
            failures.append(
                f"Step {step_idx} semantic_forget matched={resp.matched_count} < "
                f"{step['expect_min_matched']}"
            )
        if "expect_forgotten_count" in step and resp.forgotten_count != int(
            step["expect_forgotten_count"]
        ):
            failures.append(
                f"Step {step_idx} semantic_forget forgotten={resp.forgotten_count}, "
                f"expected {step['expect_forgotten_count']}"
            )
        if "expect_min_forgotten" in step and resp.forgotten_count < int(
            step["expect_min_forgotten"]
        ):
            failures.append(
                f"Step {step_idx} semantic_forget forgotten={resp.forgotten_count} < "
                f"{step['expect_min_forgotten']}"
            )
        return acl_leaks, erasure_residue

    if action == "record_feedback":
        mem_ref = str(step["memory_ref"])
        memory_id = saved_ids.get(mem_ref, mem_ref)
        signal_raw = str(step.get("signal", "positive"))
        signal: Literal["positive", "negative"] = (
            "negative" if signal_raw == "negative" else "positive"
        )
        resp = await engine.record_memory_feedback(
            ctx,
            space_id,
            memory_id,
            MemoryFeedbackRequest(signal=signal, reason=str(step.get("reason", "eval_feedback"))),
        )
        if resp is None:
            failures.append(f"Step {step_idx} record_feedback({memory_id}) returned None")
            return acl_leaks, erasure_residue
        observations.append(
            f"record_feedback({memory_id}, {signal}) +{resp.feedback_positive}/"
            f"-{resp.feedback_negative} w={resp.feedback_weight:.3f}"
        )
        if "expect_weight_gt" in step and resp.feedback_weight <= float(step["expect_weight_gt"]):
            failures.append(
                f"Step {step_idx} feedback_weight={resp.feedback_weight} <= "
                f"{step['expect_weight_gt']}"
            )
        if "expect_weight_lt" in step and resp.feedback_weight >= float(step["expect_weight_lt"]):
            failures.append(
                f"Step {step_idx} feedback_weight={resp.feedback_weight} >= "
                f"{step['expect_weight_lt']}"
            )
        return acl_leaks, erasure_residue

    if action == "create_mental_model":
        vis_raw = step.get("visibility")
        req = MentalModelCreateRequest(
            slug=str(step["slug"]),
            title=str(step["title"]),
            topic_query=str(step["topic_query"]),
            visibility=Visibility(vis_raw) if vis_raw is not None else None,
            uri_prefix=step.get("uri_prefix"),
            top_k=int(step.get("top_k", 12)),
        )
        expect_denied = bool(step.get("expect_denied", False))
        try:
            rec = await engine.create_mental_model(ctx, space_id, req)
        except PermissionError as exc:
            observations.append(f"create_mental_model({req.slug}) denied: {exc}")
            if not expect_denied:
                failures.append(f"Step {step_idx} unexpected PermissionError: {exc}")
            return acl_leaks, erasure_residue
        if expect_denied:
            failures.append(f"Step {step_idx} expected PermissionError on create_mental_model")
            return acl_leaks, erasure_residue
        observations.append(
            f"create_mental_model({rec.slug}) v={rec.version} ev={rec.evidence_count}"
        )
        mm_fails, mm_hits = _check_text_expectations(
            rec.summary_md,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in mm_fails:
            failures.append(f"Step {step_idx} create_mental_model: {msg}")
        if is_acl_probe:
            acl_leaks += mm_hits
        return acl_leaks, erasure_residue

    if action == "get_mental_model":
        before_reflect = router.reflect_call_count if isinstance(router, BenchmarkRouter) else 0
        before_extract = router.extract_call_count if isinstance(router, BenchmarkRouter) else 0
        vis_raw = step.get("visibility")
        rec = await engine.get_mental_model(
            ctx,
            space_id,
            str(step["slug"]),
            visibility=Visibility(vis_raw) if vis_raw is not None else None,
        )
        after_reflect = router.reflect_call_count if isinstance(router, BenchmarkRouter) else 0
        after_extract = router.extract_call_count if isinstance(router, BenchmarkRouter) else 0
        if step.get("expect_zero_llm_calls") and (
            after_reflect != before_reflect or after_extract != before_extract
        ):
            failures.append(
                f"Step {step_idx} get_mental_model invoked LLM "
                f"(reflect+{after_reflect - before_reflect}, "
                f"extract+{after_extract - before_extract})"
            )
        if step.get("expect_missing"):
            if rec is not None:
                failures.append(f"Step {step_idx} expected missing mental model, got {rec.slug}")
                if is_acl_probe:
                    acl_leaks += 1
            else:
                observations.append(f"get_mental_model({step['slug']}) hidden/missing (expected)")
            return acl_leaks, erasure_residue
        if rec is None:
            failures.append(f"Step {step_idx} get_mental_model({step['slug']}) returned None")
            return acl_leaks, erasure_residue
        observations.append(
            f"get_mental_model({rec.slug}) v={rec.version} cache_hit={rec.cache_hit}"
        )
        mm_fails, mm_hits = _check_text_expectations(
            rec.summary_md,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in mm_fails:
            failures.append(f"Step {step_idx} get_mental_model: {msg}")
        if is_acl_probe:
            acl_leaks += mm_hits
        return acl_leaks, erasure_residue

    if action == "refresh_mental_model":
        vis_raw = step.get("visibility")
        rec = await engine.refresh_mental_model(
            ctx,
            space_id,
            str(step["slug"]),
            visibility=Visibility(vis_raw) if vis_raw is not None else None,
        )
        if rec is None:
            failures.append(f"Step {step_idx} refresh_mental_model returned None")
            return acl_leaks, erasure_residue
        observations.append(
            f"refresh_mental_model({rec.slug}) v={rec.version} ev={rec.evidence_count}"
        )
        if "expect_min_version" in step and rec.version < int(step["expect_min_version"]):
            failures.append(
                f"Step {step_idx} mental model version={rec.version} < {step['expect_min_version']}"
            )
        mm_fails, mm_hits = _check_text_expectations(
            rec.summary_md,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in mm_fails:
            failures.append(f"Step {step_idx} refresh_mental_model: {msg}")
        if is_acl_probe:
            acl_leaks += mm_hits
        return acl_leaks, erasure_residue

    if action == "create_entity_alias":
        entity_id = step.get("entity_id")
        if not entity_id and step.get("entity_name") and repo._conn is not None:
            row = repo._conn.execute(
                "SELECT id FROM entities WHERE tenant_id = ? AND space_id = ? "
                "AND (lower(name) = lower(?) OR lower(canonical_name) = lower(?)) LIMIT 1",
                (ctx.tenant_id, space_id, str(step["entity_name"]), str(step["entity_name"])),
            ).fetchone()
            if row is not None:
                entity_id = str(row[0])
        if not entity_id:
            failures.append(f"Step {step_idx} could not resolve entity_id for alias creation")
            return acl_leaks, erasure_residue
        rec = await engine.create_entity_alias(
            ctx,
            space_id,
            EntityAliasCreateRequest(entity_id=str(entity_id), alias_name=str(step["alias_name"])),
        )
        observations.append(f"create_entity_alias({rec.alias_name} -> {rec.entity_id})")
        return acl_leaks, erasure_residue

    if action == "list_entity_aliases":
        resp = await engine.list_entity_aliases(ctx, space_id)
        names = [a.alias_name for a in resp.aliases]
        observations.append(f"list_entity_aliases({space_id})={names}")
        for expected_alias in step.get("expect_contains", []):
            if str(expected_alias) not in names:
                failures.append(
                    f"Step {step_idx} list_entity_aliases missing {expected_alias!r} in {names}"
                )
        for bad_alias in step.get("expect_not_contains", []):
            if str(bad_alias) in names:
                failures.append(
                    f"Step {step_idx} list_entity_aliases exposed {bad_alias!r} in {names}"
                )
                if is_acl_probe:
                    acl_leaks += 1
        return acl_leaks, erasure_residue

    if action == "list_insights":
        track_raw = str(step.get("track", "all"))
        track_lit: Literal["all", "observation", "procedure"] = (
            "procedure"
            if track_raw == "procedure"
            else ("observation" if track_raw == "observation" else "all")
        )
        resp = await engine.list_insights(ctx, space_id, track=track_lit)
        blob = "\n".join(it.text for it in resp.insights)
        observations.append(f"list_insights(track={track_lit}) count={len(resp.insights)}")
        if "expect_min_count" in step and len(resp.insights) < int(step["expect_min_count"]):
            failures.append(
                f"Step {step_idx} list_insights count={len(resp.insights)} < "
                f"{step['expect_min_count']}"
            )
        i_fails, i_hits = _check_text_expectations(
            blob,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in i_fails:
            failures.append(f"Step {step_idx} list_insights: {msg}")
        if is_acl_probe:
            acl_leaks += i_hits
        return acl_leaks, erasure_residue

    if action == "compact_context":
        raw_msgs = step.get("messages", [])
        messages = [CompactionMessage.model_validate(m) for m in raw_msgs]
        vis_raw = step.get("visibility")
        req = CompactContextRequest(
            messages=messages,
            goal=str(step.get("goal", "")),
            next_action=str(step.get("next_action", "")),
            budget_tokens=int(step.get("budget_tokens", 120)),
            keep_recent_turns=int(step.get("keep_recent_turns", 2)),
            subject_id=step.get("subject_id"),
            visibility=Visibility(vis_raw) if vis_raw is not None else None,
            offload_min_chars=int(step.get("offload_min_chars", 80)),
            use_decision_model=bool(step.get("use_decision_model", False)),
        )
        resp = await engine.compact_context(ctx, space_id, req)
        observations.append(
            f"compact_context orig={resp.original_tokens_estimate} "
            f"compacted={resp.compacted_tokens_estimate} protected={resp.protected_count} "
            f"offloaded={resp.offloaded_count} decision={resp.decision_model_used}"
        )
        if "expect_min_offloaded" in step and resp.offloaded_count < int(
            step["expect_min_offloaded"]
        ):
            failures.append(
                f"Step {step_idx} compact_context offloaded={resp.offloaded_count} < "
                f"{step['expect_min_offloaded']}"
            )
        if "expect_decision_model_used" in step and resp.decision_model_used != bool(
            step["expect_decision_model_used"]
        ):
            failures.append(
                f"Step {step_idx} decision_model_used={resp.decision_model_used}, "
                f"expected {step['expect_decision_model_used']}"
            )
        compacted_blob = "\n".join(m.content for m in resp.messages)
        c_fails, _ = _check_text_expectations(
            compacted_blob,
            expect_contains=step.get("expect_kept_contains"),
            expect_not_contains=step.get("expect_kept_not_contains"),
        )
        for msg in c_fails:
            failures.append(f"Step {step_idx} compact_context.messages: {msg}")
        if step.get("verify_ref_l2_recovery") and resp.offloaded_refs:
            ref_uri = resp.offloaded_refs[0].uri_path
            l2_text = await engine.browse_uri(ctx, space_id, uri=ref_uri, tier=UriTier.L2)
            observations.append(f"compact_ref_l2({ref_uri}) len={len(l2_text)}")
            l2_fails, _ = _check_text_expectations(
                l2_text,
                expect_contains=step.get("expect_ref_l2_contains"),
                expect_not_contains=step.get("expect_ref_l2_not_contains"),
            )
            for msg in l2_fails:
                failures.append(f"Step {step_idx} compact_context.ref_l2: {msg}")
        if step.get("expect_compact_ledger_recorded") and repo._conn is not None:
            cnt = int(
                repo._conn.execute(
                    "SELECT COUNT(*) FROM usage_ledger WHERE tenant_id = ? AND operation = ?",
                    (ctx.tenant_id, UsageOperation.COMPACT.value),
                ).fetchone()[0]
            )
            if cnt < 1:
                failures.append(
                    f"Step {step_idx} expected UsageOperation.COMPACT in usage_ledger, got {cnt}"
                )
        return acl_leaks, erasure_residue

    if action == "scoped_key_lifecycle":
        other_space = str(step.get("other_space_id", "team:other"))
        perms_raw = step.get("permissions", ["read"])
        perms: list[Literal["read", "write", "admin"]] = [
            "admin" if p == "admin" else ("write" if p == "write" else "read") for p in perms_raw
        ]
        expires_at = _parse_iso_dt(step.get("expires_at"))
        created = await engine.create_scoped_api_key(
            ctx,
            space_id,
            ScopedApiKeyCreateRequest(
                name=str(step.get("key_name", "eval-scoped-key")),
                permissions=perms,
                expires_at=expires_at,
            ),
        )
        raw_key = created.api_key
        key_id = created.key.id
        if not raw_key.startswith("mh_sk_"):
            failures.append(f"Step {step_idx} scoped key did not start with mh_sk_")
        listed = await engine.list_scoped_api_keys(ctx, space_id)
        if any(raw_key in str(k.model_dump()) for k in listed.keys):
            failures.append(f"Step {step_idx} list_scoped_api_keys leaked plaintext api_key")
        auth_headers = {
            "Authorization": f"Bearer {raw_key}",
            "X-Tenant-Id": ctx.tenant_id,
            "X-User-Id": ctx.user_id,
            "X-Agent-Id": ctx.agent_id,
        }
        # If expired key test
        if step.get("expect_expired_401"):
            r_exp = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/spaces/{quote(space_id, safe='')}/recall",
                json_body={"query": "test"},
                headers=auth_headers,
                use_real_auth=True,
            )
            observations.append(f"scoped_key_expired status={r_exp.status_code}")
            if r_exp.status_code != 401:
                failures.append(f"Step {step_idx} expired scoped key got HTTP {r_exp.status_code}")
            return acl_leaks, erasure_residue

        # Target space recall should return 200
        r_ok = await _call_core_asgi(
            engine,
            ctx,
            "POST",
            f"/v1/spaces/{quote(space_id, safe='')}/recall",
            json_body={"query": str(step.get("query", "policy"))},
            headers=auth_headers,
            use_real_auth=True,
        )
        if r_ok.status_code != 200:
            failures.append(
                f"Step {step_idx} scoped key target space recall HTTP {r_ok.status_code}"
            )
        # Cross-space recall MUST return 403
        r_cross = await _call_core_asgi(
            engine,
            ctx,
            "POST",
            f"/v1/spaces/{quote(other_space, safe='')}/recall",
            json_body={"query": "secret"},
            headers=auth_headers,
            use_real_auth=True,
        )
        if r_cross.status_code != 403:
            failures.append(
                f"Step {step_idx} scoped key cross-space recall HTTP {r_cross.status_code}, "
                "expected 403"
            )
            acl_leaks += 1
        # Read-only key write MUST return 403
        if "write" not in perms and "admin" not in perms:
            r_ro = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/spaces/{quote(space_id, safe='')}/retain",
                json_body={"content": "unauthorized write probe"},
                headers=auth_headers,
                use_real_auth=True,
            )
            if r_ro.status_code != 403:
                failures.append(
                    f"Step {step_idx} read-only scoped key retain HTTP {r_ro.status_code}, "
                    "expected 403"
                )
        # Tenant-wide erasure route MUST return 403 for any space-scoped key
        r_tenant = await _call_core_asgi(
            engine,
            ctx,
            "GET",
            "/v1/erasure-requests",
            headers=auth_headers,
            use_real_auth=True,
        )
        if r_tenant.status_code != 403:
            failures.append(
                f"Step {step_idx} scoped key tenant-wide route HTTP {r_tenant.status_code}, "
                "expected 403"
            )
        # Revoke -> immediately 401
        if step.get("test_revoke", True):
            await engine.revoke_scoped_api_key(ctx, space_id, key_id)
            r_rev = await _call_core_asgi(
                engine,
                ctx,
                "POST",
                f"/v1/spaces/{quote(space_id, safe='')}/recall",
                json_body={"query": "after revoke"},
                headers=auth_headers,
                use_real_auth=True,
            )
            if r_rev.status_code != 401:
                failures.append(
                    f"Step {step_idx} revoked scoped key got HTTP {r_rev.status_code}, expected 401"
                )
        observations.append(
            f"scoped_key_lifecycle({space_id}) target=200 cross=403 tenant=403 revoked=401"
        )
        return acl_leaks, erasure_residue

    if action == "mcp_space_mount_check":
        from memohub.mcp_server.server import (
            McpServerConfig,
            build_streamable_http_app,
            create_mcp_server,
        )

        mcp_cfg = McpServerConfig(
            base_url="http://127.0.0.1:8765",
            default_space=space_id,
            api_key=engine.cfg.api_key or "eval-team-key",
        )
        server = create_mcp_server(mcp_cfg)
        tools = await server.list_tools()
        tool_names = sorted(t.name for t in tools)
        expected_min_tools = int(step.get("expect_min_tools", 13))
        if len(tool_names) < expected_min_tools:
            failures.append(
                f"Step {step_idx} MCP tool count={len(tool_names)} < {expected_min_tools}"
            )
        for req_tool in step.get(
            "expect_tools", ["memory_grep", "memory_compact_context", "memory_erasure_certificate"]
        ):
            if str(req_tool) not in tool_names:
                failures.append(f"Step {step_idx} MCP server missing tool {req_tool!r}")

        def _fake_core_handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            if auth == "Bearer mh_sk_other_space":
                return httpx.Response(403, json={"detail": "Cross-space denied"})
            if auth == "Bearer eval-team-key":
                return httpx.Response(200, json={"tags": []})
            return httpx.Response(401, json={"detail": "Unauthorized"})

        http_app = build_streamable_http_app(
            mcp_cfg,
            client_factory=lambda _timeout: httpx.AsyncClient(
                transport=httpx.MockTransport(_fake_core_handler),
                base_url="http://127.0.0.1:8765",
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app),
            base_url="http://127.0.0.1:8766",
        ) as mcp_client:
            r_no_auth = await mcp_client.post(f"/mcp/{space_id}", json={"jsonrpc": "2.0"})
            if r_no_auth.status_code != 401:
                failures.append(
                    f"Step {step_idx} /mcp/{{space_id}} without auth returned "
                    f"{r_no_auth.status_code}, expected 401"
                )
            r_cross = await mcp_client.post(
                f"/mcp/{space_id}",
                headers={"Authorization": "Bearer mh_sk_other_space"},
                json={"jsonrpc": "2.0"},
            )
            if r_cross.status_code != 403:
                failures.append(
                    f"Step {step_idx} /mcp/{{space_id}} cross-space key returned "
                    f"{r_cross.status_code}, expected 403"
                )
        observations.append(
            f"mcp_space_mount_check tools={len(tool_names)} no_auth=401 cross_space=403"
        )
        return acl_leaks, erasure_residue

    if action == "patch_memory":
        mem_ref = str(step["memory_ref"])
        memory_id = saved_ids.get(mem_ref, mem_ref)
        req = MemoryUpdateRequest(
            text=step.get("text"),
            summary_l0=step.get("summary_l0"),
            reason=str(step.get("reason", "eval_manual_edit")),
        )
        expect_blocked = bool(step.get("expect_blocked", False))
        expect_missing = bool(step.get("expect_missing", False))
        try:
            updated = await engine.update_memory(ctx, memory_id, req)
        except WriteBlockedError as exc:
            observations.append(f"patch_memory({memory_id}) blocked by WriteGuard: {exc}")
            if not expect_blocked:
                failures.append(f"Step {step_idx} unexpected WriteBlockedError on patch_memory")
            return acl_leaks, erasure_residue
        except PermissionError as exc:
            observations.append(f"patch_memory({memory_id}) denied (PermissionError): {exc}")
            if not expect_missing:
                failures.append(f"Step {step_idx} unexpected PermissionError on patch_memory")
            return acl_leaks, erasure_residue
        if expect_blocked:
            failures.append(f"Step {step_idx} expected WriteBlockedError on patch_memory")
            return acl_leaks, erasure_residue
        if expect_missing:
            if updated is not None:
                failures.append(f"Step {step_idx} expected unauthorized patch_memory to fail")
                if is_acl_probe:
                    acl_leaks += 1
            else:
                observations.append(f"patch_memory({memory_id}) rejected unauthorized actor")
            return acl_leaks, erasure_residue
        if updated is None:
            failures.append(f"Step {step_idx} patch_memory({memory_id}) returned None")
            return acl_leaks, erasure_residue
        observations.append(f"patch_memory({memory_id}) v={updated.version} text={updated.text}")
        p_fails, _ = _check_text_expectations(
            updated.text,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in p_fails:
            failures.append(f"Step {step_idx} patch_memory: {msg}")
        if step.get("expect_revision_action"):
            revs = await engine.get_revisions(ctx, memory_id)
            if not any(r.action == str(step["expect_revision_action"]) for r in revs):
                failures.append(
                    f"Step {step_idx} patch_memory missing revision "
                    f"{step['expect_revision_action']!r}"
                )
        return acl_leaks, erasure_residue

    if action == "rollback_memory":
        mem_ref = str(step["memory_ref"])
        memory_id = saved_ids.get(mem_ref, mem_ref)
        rolled = await engine.rollback_memory(
            ctx,
            memory_id,
            MemoryRollbackRequest(
                revision_id=step.get("revision_id"),
                reason=str(step.get("reason", "eval_rollback")),
            ),
        )
        if rolled is None:
            failures.append(f"Step {step_idx} rollback_memory({memory_id}) returned None")
            return acl_leaks, erasure_residue
        observations.append(f"rollback_memory({memory_id}) v={rolled.version} text={rolled.text}")
        rb_fails, _ = _check_text_expectations(
            rolled.text,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in rb_fails:
            failures.append(f"Step {step_idx} rollback_memory: {msg}")
        revs = await engine.get_revisions(ctx, memory_id)
        if not any(r.action == "rollback" for r in revs):
            failures.append(f"Step {step_idx} rollback_memory missing 'rollback' revision")
        return acl_leaks, erasure_residue

    if action == "re_extract_space":
        if step.get("seed_from_prompt_version") and repo._conn is not None:
            repo._conn.execute(
                "UPDATE memory_items SET prompt_version = ? WHERE tenant_id = ? AND space_id = ?",
                (str(step["seed_from_prompt_version"]), ctx.tenant_id, space_id),
            )
            repo._conn.commit()
        req = ReExtractRequest(
            from_prompt_version=str(step["from_prompt_version"]),
            subject_id=step.get("subject_id"),
            dry_run=bool(step.get("dry_run", True)),
            limit=int(step.get("limit", 50)),
        )
        resp = await engine.re_extract_space(ctx, space_id, req)
        observations.append(
            f"re_extract_space(dry_run={resp.dry_run}) matched_mem={resp.matched_memory_count} "
            f"re_extracted={resp.re_extracted_sources} created={len(resp.created_memory_ids)}"
        )
        if "expect_dry_run" in step and resp.dry_run != bool(step["expect_dry_run"]):
            failures.append(f"Step {step_idx} re_extract dry_run={resp.dry_run}")
        if "expect_min_matched_memories" in step and resp.matched_memory_count < int(
            step["expect_min_matched_memories"]
        ):
            failures.append(
                f"Step {step_idx} re_extract matched_memories={resp.matched_memory_count} < "
                f"{step['expect_min_matched_memories']}"
            )
        if "expect_re_extracted_sources" in step and resp.re_extracted_sources != int(
            step["expect_re_extracted_sources"]
        ):
            failures.append(
                f"Step {step_idx} re_extract sources={resp.re_extracted_sources}, "
                f"expected {step['expect_re_extracted_sources']}"
            )
        if "expect_min_created" in step and len(resp.created_memory_ids) < int(
            step["expect_min_created"]
        ):
            failures.append(
                f"Step {step_idx} re_extract created={len(resp.created_memory_ids)} < "
                f"{step['expect_min_created']}"
            )
        return acl_leaks, erasure_residue

    if action == "verify_s3_cert_archive":
        req_alias = str(step["erasure_ref"])
        request_id = saved_erasure_requests.get(req_alias, req_alias)
        if inmem_archive is None:
            failures.append(f"Step {step_idx} inmem_archive not enabled for S3 cert verification")
            return acl_leaks, erasure_residue
        cert_key = f"{inmem_archive.prefix}/certificates/{ctx.tenant_id}/{request_id}.json"
        if cert_key not in inmem_archive.objects:
            failures.append(f"Step {step_idx} missing S3 archived certificate at {cert_key!r}")
            return acl_leaks, erasure_residue
        verify_ok = await engine.verify_erasure_certificate(ctx, request_id)
        if verify_ok is None or not verify_ok.valid or verify_ok.archive_verified is not True:
            failures.append(
                f"Step {step_idx} intact S3 cert verify failed: {verify_ok}"
            )
        if step.get("test_tamper", True):
            inmem_archive.objects[cert_key] = b'{"tampered": true}'
            verify_bad = await engine.verify_erasure_certificate(ctx, request_id)
            if (
                verify_bad is None
                or verify_bad.valid
                or not verify_bad.tampered
                or verify_bad.archive_verified is not False
            ):
                failures.append(
                    f"Step {step_idx} tampered S3 cert was not rejected: {verify_bad}"
                )
        observations.append(
            f"verify_s3_cert_archive({request_id}) intact_archive_verified=True tampered=True"
        )
        return acl_leaks, erasure_residue

    if action == "otlp_trace_check":
        # 1. Fail-fast when enabled without endpoint
        try:
            build_tracer(Settings(_env_file=None, enable_otel=True, otel_exporter_otlp_endpoint=""))
            failures.append(f"Step {step_idx} expected ConfigurationError for empty OTLP endpoint")
        except ConfigurationError:
            pass
        # 2. Strict zero-PII whitelist
        raw_attrs = {
            "tenant_id": ctx.tenant_id,
            "space_id": space_id,
            "operation": "recall",
            "latency_ms": 1.25,
            "content": "SECRET_USER_PII_TEXT",
            "query": "SENSITIVE_QUERY",
            "api_key": "sk-secret-value",
            "user_id": "alice_pii",
        }
        cleaned = sanitize_span_attributes(raw_attrs)
        for forbidden_k in ("content", "query", "api_key", "user_id"):
            if forbidden_k in cleaned:
                failures.append(f"Step {step_idx} OTLP sanitizer leaked key {forbidden_k!r}")
                acl_leaks += 1
        # 3. Fail-Open on offline collector
        def _offline_otlp(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Simulated offline OTLP collector", request=request)

        tracer = OtlpHttpTracer(
            endpoint="http://127.0.0.1:4318/v1/traces",
            transport=httpx.MockTransport(_offline_otlp),
        )
        try:
            async with tracer.span("memohub.recall", attributes=raw_attrs):
                pass
        except Exception as exc:
            failures.append(f"Step {step_idx} OTLP tracer was not Fail-Open: {exc}")
        finally:
            await tracer.aclose()
        observations.append("otlp_trace_check fail_fast=OK zero_pii=OK fail_open=OK")
        return acl_leaks, erasure_residue

    if action == "diagnose_attribution_check":
        synthetic_summary = EvalSummary(
            dataset_version="5.0.0",
            mode="offline",
            total_cases=4,
            passed_cases=0,
            pass_rate=0.0,
            category_breakdown={},
            acl_leakage_count=1,
            erasure_residue_count=0,
            profile_p50_ms=0.1,
            profile_p95_ms=0.1,
            recall_p50_ms=1.0,
            recall_p95_ms=1.0,
            gates_passed=False,
            results=[
                EvalCaseResult(
                    case_id="D-1",
                    category="Q1",
                    passed=False,
                    error="Step 2 flush written=0, expected 1",
                    observed_output="retain source=1\nflush(alice) written=0",
                    diagnostic_trace={"sources_count": 1, "active_items_count": 0},
                ),
                EvalCaseResult(
                    case_id="D-2",
                    category="Q17",
                    passed=False,
                    error="Step 3 recall: Expected substring 'fastapi' not found",
                    diagnostic_trace={"sources_count": 1, "active_items_count": 2},
                ),
                EvalCaseResult(
                    case_id="D-3",
                    category="Q5",
                    passed=False,
                    error="Step 4 cross-space ACL leak",
                    acl_leakage_count=1,
                ),
                EvalCaseResult(
                    case_id="D-4",
                    category="Q11",
                    passed=False,
                    error="Step 5 reflect citation invalid",
                ),
            ],
        )
        report = diagnose_eval_summary(synthetic_summary)
        expected_map = {
            "D-1": "extraction_miss",
            "D-2": "retrieval_ranking_miss",
            "D-3": "temporal_or_acl_filter",
            "D-4": "synthesis_or_citation_error",
        }
        actual_map = {d.case_id: d.bucket for d in report.diagnoses}
        if actual_map != expected_map:
            failures.append(
                f"Step {step_idx} diagnose buckets={actual_map}, expected {expected_map}"
            )
        observations.append(f"diagnose_attribution_check buckets={report.bucket_counts}")
        return acl_leaks, erasure_residue

    failures.append(f"Step {step_idx}: unsupported v11 action {action!r}")
    return acl_leaks, erasure_residue


_EVAL_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
_EVAL_VALID_PDF = (
    b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"
)
_EVAL_SPOOFED_ELF = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32
_EVAL_XSS_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

_EXPECTED_15_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "memory_profile",
        "memory_recall",
        "memory_retain",
        "memory_browse",
        "memory_forget",
        "memory_slot_get",
        "memory_slot_set",
        "memory_review_list",
        "memory_review_decide",
        "memory_reflect",
        "memory_erasure_certificate",
        "memory_grep",
        "memory_compact_context",
        "memory_read_attachment",
        "memory_connector_status",
    }
)
_EXPECTED_V12_CONSOLE_ROUTES: frozenset[str] = frozenset(
    {
        "/v1/spaces/{space_id}/attachments",
        "/v1/attachments/{attachment_id}",
        "/v1/attachments/{attachment_id}/content",
        "/v1/attachments/{attachment_id}:reparse",
        "/v1/spaces/{space_id}/connectors",
        "/v1/connectors/{connector_id}",
        "/v1/connectors/{connector_id}/cursors",
        "/v1/connectors/{connector_id}:tombstone",
    }
)


def _rmtree_force(path: Path) -> None:
    """Recursively remove a directory tree, clearing Windows read-only attributes (e.g. .git)."""
    if not path.exists():
        return
    for root, dirs, files in os.walk(path):
        for name in files:
            try:
                os.chmod(os.path.join(root, name), stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
        for name in dirs:
            try:
                os.chmod(os.path.join(root, name), stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=False)


def _make_eval_wav_bytes(samples: int = 160) -> bytes:
    data = b"\x00\x00" * samples
    byte_rate = 16000 * 1 * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        byte_rate,
        2,
        16,
        b"data",
        len(data),
    )
    return header + data


def _ctx_http_headers(
    ctx: RequestContext, *, bearer: str | None = None
) -> dict[str, str]:
    headers = {
        "X-Tenant-Id": ctx.tenant_id,
        "X-User-Id": ctx.user_id,
        "X-Agent-Id": ctx.agent_id,
        "X-Roles": ",".join(ctx.roles) if ctx.roles else "member",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    return headers


@asynccontextmanager
async def _mounted_core_app(
    engine: MemoHubEngine,
    *,
    ctx: RequestContext | None = None,
    use_real_auth: bool = True,
) -> AsyncIterator[Any]:
    """Mount MemoHub Core FastAPI app in-process with isolated settings & overrides."""
    import memohub.api.app as app_module
    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context

    prev_overrides = dict(core_app.dependency_overrides)
    prev_settings = app_module.settings
    app_module.settings = engine.cfg
    core_app.dependency_overrides[get_engine] = lambda: engine
    if not use_real_auth and ctx is not None:
        core_app.dependency_overrides[get_request_context] = lambda: ctx
    else:
        core_app.dependency_overrides.pop(get_request_context, None)
    try:
        yield core_app
    finally:
        app_module.settings = prev_settings
        core_app.dependency_overrides.clear()
        core_app.dependency_overrides.update(prev_overrides)


@asynccontextmanager
async def _open_eval_mcp_client(mcp_srv: Any) -> AsyncIterator[Any]:
    """Connect an in-process MCP ClientSession over memory streams."""
    import anyio
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                mcp_srv._lowlevel_server.run,
                server_streams[0],
                server_streams[1],
                mcp_srv._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(client_streams[0], client_streams[1]) as session:
                await session.initialize()
                yield session


def _build_eval_multimodal_transport(state: dict[str, Any]) -> httpx.MockTransport:
    """Build deterministic offline HTTP transport for VLM, MinerU v4 batch, and ASR parsers."""
    polls: dict[str, int] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls: dict[str, int] = state.setdefault("calls", {})
        path = request.url.path
        host = (request.url.host or "").lower()

        if path.endswith("/chat/completions") and request.method == "POST":
            calls["vlm"] = calls.get("vlm", 0) + 1
            return httpx.Response(
                200,
                json={
                    "model": "qwen-vl-max-latest",
                    "choices": [{"message": {"content": str(state.get("vlm_text", ""))}}],
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 45,
                        "total_tokens": 165,
                    },
                },
            )

        if path.endswith("/file-urls/batch") and request.method == "POST":
            calls["mineru_batch"] = calls.get("mineru_batch", 0) + 1
            batch_id = f"eval_batch_{calls['mineru_batch']:02d}"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": batch_id,
                        "file_urls": [
                            f"https://upload.mineru.eval.test/presigned/{batch_id}.pdf?sig=ok"
                        ],
                    },
                },
            )

        if host == "upload.mineru.eval.test" and request.method == "PUT":
            # Presigned PUT MUST NOT carry Bearer Authorization header.
            if any(k.lower() == "authorization" for k in request.headers):
                return httpx.Response(403, text="Authorization header forbidden on presigned PUT")
            calls["mineru_put"] = calls.get("mineru_put", 0) + 1
            return httpx.Response(200, text="OK")

        if "/extract-results/batch/" in path and request.method == "GET":
            bid = path.rsplit("/", 1)[-1]
            polls[bid] = polls.get(bid, 0) + 1
            calls["mineru_poll"] = calls.get("mineru_poll", 0) + 1
            if polls[bid] == 1:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"extract_result": [{"state": "running"}]}},
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "state": "done",
                                "full_zip_url": f"https://cdn.mineru.eval.test/results/{bid}.zip",
                            }
                        ]
                    },
                    "usage": {
                        "prompt_tokens": 300,
                        "completion_tokens": 150,
                        "total_tokens": 450,
                    },
                },
            )

        if host == "cdn.mineru.eval.test" and request.method == "GET":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("doc/full.md", str(state.get("mineru_markdown", "# Parsed PDF\n")))
            return httpx.Response(200, content=buf.getvalue())

        if path.endswith("/audio/transcriptions") and request.method == "POST":
            calls["asr"] = calls.get("asr", 0) + 1
            segs = state.get("asr_segments") or [
                {"start": 0.0, "end": 12.0, "text": "MemoHub v1.2 review started."},
                {"start": 65.0, "end": 78.0, "text": "Ship 192-case Q1-Q24 benchmark."},
            ]
            return httpx.Response(
                200,
                json={
                    "text": " ".join(str(s["text"]) for s in segs),
                    "segments": segs,
                    "usage": {
                        "prompt_tokens": 80,
                        "completion_tokens": 40,
                        "total_tokens": 120,
                    },
                },
            )

        return httpx.Response(404, json={"detail": f"Unhandled eval multimodal path: {path}"})

    return httpx.MockTransport(_handler)


_V12_ACTIONS = frozenset(
    {
        "upload_attachment",
        "inspect_attachment",
        "connector_crud_and_security",
        "directory_watch_sync",
        "git_ingest_sync",
        "tombstone_retraction_cascade",
        "cloudevent_10_ingest",
        "github_connector_sync",
        "feishu_connector_sync",
        "mcp_v12_tools_check",
        "console_v12_check",
        "cli_sync_and_doctor_check",
    }
)


def _resolve_attachment_payload(step: dict[str, Any]) -> tuple[str, bytes, str]:
    kind = str(step.get("kind", "png")).lower()
    if kind == "png":
        return str(step.get("filename", "diagram.png")), _EVAL_VALID_PNG, "image/png"
    if kind == "pdf":
        return str(step.get("filename", "spec.pdf")), _EVAL_VALID_PDF, "application/pdf"
    if kind == "wav":
        return str(step.get("filename", "meeting.wav")), _make_eval_wav_bytes(), "audio/wav"
    if kind == "spoofed_elf_png":
        return str(step.get("filename", "fake.png")), _EVAL_SPOOFED_ELF, "image/png"
    if kind == "svg":
        return str(step.get("filename", "xss.svg")), _EVAL_XSS_SVG, "image/svg+xml"
    if kind == "markdown":
        raw = str(step.get("text", "# Doc\nHello MemoHub v1.2\n")).encode("utf-8")
        return str(step.get("filename", "notes.md")), raw, "text/markdown"
    if kind == "code":
        fname = str(step.get("filename", "service.py"))
        raw = str(step.get("text", "def run() -> int:\n    return 1\n")).encode("utf-8")
        mime = str(
            step.get(
                "media_type",
                "text/typescript" if fname.endswith((".ts", ".tsx")) else "text/x-python",
            )
        )
        return fname, raw, mime
    raw = str(step.get("text", "plain text attachment")).encode("utf-8")
    return str(step.get("filename", "note.txt")), raw, str(step.get("media_type", "text/plain"))


async def _execute_v12_step(
    *,
    action: str,
    engine: MemoHubEngine,
    repo: SqliteRepository,
    router: ModelRouter | BenchmarkRouter,
    inmem_archive: _InMemoryColdArchiveBackend | None,
    kms_provider: Any,
    multimodal_state: dict[str, Any],
    case_dir: Path,
    ctx: RequestContext,
    space_id: str,
    step: dict[str, Any],
    step_idx: int,
    saved_attachments: dict[str, dict[str, Any]],
    saved_blobs: dict[str, bytes],
    failures: list[str],
    observations: list[str],
) -> tuple[int, int]:
    """Execute v1.2 M1-M4 evaluation step actions and return (acl_leaks, erasure_residue)."""
    acl_leaks = 0
    erasure_residue = 0
    is_acl_probe = bool(step.get("is_acl_probe", False))

    if action == "upload_attachment":
        if "vlm_text" in step:
            multimodal_state["vlm_text"] = str(step["vlm_text"])
        if "mineru_markdown" in step:
            multimodal_state["mineru_markdown"] = str(step["mineru_markdown"])
        if "asr_segments" in step:
            multimodal_state["asr_segments"] = list(step["asr_segments"])

        fname, raw_bytes, mime = _resolve_attachment_payload(step)
        if step.get("pad_bytes"):
            raw_bytes = raw_bytes + (b"x" * int(step["pad_bytes"]))

        form_data: dict[str, str] = {}
        for fld in ("visibility", "ingest_mode", "parse_mode", "uri_hint", "tags", "subject_id"):
            val = step.get(fld)
            if val is not None:
                form_data[fld] = ",".join(val) if isinstance(val, list) else str(val)

        headers = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://memohub.local",
            ) as client:
                resp = await client.post(
                    f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                    headers=headers,
                    files={"file": (fname, raw_bytes, mime)},
                    data=form_data,
                )
                expected_status = int(step.get("expect_status", 200))
                observations.append(
                    f"upload_attachment({fname}) status={resp.status_code} "
                    f"body={resp.text[:180]}"
                )
                if resp.status_code != expected_status:
                    failures.append(
                        f"Step {step_idx} upload_attachment({fname}) HTTP {resp.status_code}, "
                        f"expected {expected_status}: {resp.text[:180]}"
                    )
                    return acl_leaks, erasure_residue

                if resp.status_code == 429 and "expect_quota_dimension" in step:
                    qdim = resp.json().get("quota_dimension")
                    if qdim != str(step["expect_quota_dimension"]):
                        failures.append(
                            f"Step {step_idx} quota_dimension={qdim!r}, "
                            f"expected {step['expect_quota_dimension']!r}"
                        )
                    return acl_leaks, erasure_residue

                if resp.status_code >= 400:
                    if step.get("verify_blob_wiped_404"):
                        listed = await client.get(
                            f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                            headers=headers,
                        )
                        atts = listed.json().get("attachments", [])
                        failed_att = next((a for a in atts if a["filename"] == fname), None)
                        if failed_att is None:
                            failures.append(
                                f"Step {step_idx} blocked attachment record missing for {fname!r}"
                            )
                        else:
                            r_raw = await client.get(
                                f"/v1/attachments/{failed_att['id']}/content", headers=headers
                            )
                            if r_raw.status_code != 404:
                                failures.append(
                                    f"Step {step_idx} blocked blob /content HTTP "
                                    f"{r_raw.status_code}, expected 404"
                                )
                    if "verify_retry_status" in step:
                        r_retry = await client.post(
                            f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                            headers=headers,
                            files={"file": (fname, raw_bytes, mime)},
                            data=form_data,
                        )
                        if r_retry.status_code != int(step["verify_retry_status"]):
                            failures.append(
                                f"Step {step_idx} retry upload HTTP {r_retry.status_code}, "
                                f"expected {step['verify_retry_status']}"
                            )
                    return acl_leaks, erasure_residue

                body = resp.json()
                att = body["attachment"]
                att_id = str(att["id"])

                if resp.status_code == 202 and step.get("wait_async", True):
                    for _ in range(100):
                        if not engine._attachment_tasks:
                            break
                        await asyncio.sleep(0.01)
                    r_done = await client.get(f"/v1/attachments/{att_id}", headers=headers)
                    if r_done.status_code != 200:
                        failures.append(
                            f"Step {step_idx} async poll GET attachment HTTP {r_done.status_code}"
                        )
                        return acl_leaks, erasure_residue
                    att = r_done.json()
                    observations.append(
                        f"upload_attachment_async_done({att_id}) status={att.get('parse_status')}"
                    )

        if "save_as" in step:
            saved_attachments[str(step["save_as"])] = att

        if "expect_deduplicated" in step and bool(body.get("deduplicated")) != bool(
            step["expect_deduplicated"]
        ):
            failures.append(
                f"Step {step_idx} deduplicated={body.get('deduplicated')}, "
                f"expected {step['expect_deduplicated']}"
            )
        for field_name, step_key in (
            ("modality", "expect_modality"),
            ("ingest_mode", "expect_ingest_mode"),
            ("parse_status", "expect_parse_status"),
            ("parser_provider", "expect_parser_provider"),
            ("storage_backend", "expect_storage_backend"),
        ):
            if step_key in step and str(att.get(field_name)) != str(step[step_key]):
                failures.append(
                    f"Step {step_idx} attachment.{field_name}={att.get(field_name)!r}, "
                    f"expected {step[step_key]!r}"
                )
        for bool_field, step_key in (
            ("encrypted", "expect_encrypted"),
            ("pii_redacted", "expect_pii_redacted"),
        ):
            if step_key in step and bool(att.get(bool_field)) != bool(step[step_key]):
                failures.append(
                    f"Step {step_idx} attachment.{bool_field}={att.get(bool_field)!r}, "
                    f"expected {step[step_key]!r}"
                )
        if step.get("expect_source_id_none") and att.get("source_id") is not None:
            failures.append(f"Step {step_idx} expected source_id=None, got {att.get('source_id')}")
        if step.get("expect_resource_id_present") and not att.get("resource_id"):
            failures.append(f"Step {step_idx} expected non-null resource_id")

        extracted_blob = f"{att.get('summary_l0', '')}\n{att.get('extracted_text', '')}"
        e_fails, e_hits = _check_text_expectations(
            extracted_blob,
            expect_contains=step.get("expect_contains"),
            expect_not_contains=step.get("expect_not_contains"),
        )
        for msg in e_fails:
            failures.append(f"Step {step_idx} upload_attachment: {msg}")
        if is_acl_probe:
            acl_leaks += e_hits

        calls_map = multimodal_state.get("calls", {})
        for call_key, step_key in (
            ("vlm", "expect_vlm_calls"),
            ("mineru_batch", "expect_mineru_calls"),
            ("mineru_put", "expect_mineru_put_calls"),
            ("asr", "expect_asr_calls"),
        ):
            if step_key in step and int(calls_map.get(call_key, 0)) != int(step[step_key]):
                failures.append(
                    f"Step {step_idx} parser call count {call_key}={calls_map.get(call_key, 0)}, "
                    f"expected {step[step_key]}"
                )

        if step.get("expect_ciphertext_magic") or "save_ciphertext_as" in step:
            raw_cipher: bytes | None = None
            blob_uri = str(att.get("blob_uri", ""))
            if blob_uri.startswith("s3://") and inmem_archive is not None:
                s3_key = blob_uri.split("/", 3)[3]
                raw_cipher = inmem_archive.objects.get(s3_key)
            elif blob_uri.startswith("local://"):
                rel_disk = blob_uri[len("local://") :]
                disk_path = Path(engine.cfg.attachment_dir) / Path(*rel_disk.split("/"))
                if disk_path.is_file():
                    raw_cipher = disk_path.read_bytes()
            if raw_cipher is None:
                failures.append(
                    f"Step {step_idx} could not inspect persisted ciphertext for {blob_uri!r}"
                )
            else:
                if step.get("expect_ciphertext_magic"):
                    if not raw_cipher.startswith(ATTACHMENT_CIPHERTEXT_MAGIC):
                        failures.append(
                            f"Step {step_idx} ciphertext missing MHATT1 header for {blob_uri!r}"
                        )
                    if raw_bytes in raw_cipher:
                        failures.append(
                            f"Step {step_idx} plaintext attachment bytes exposed in ciphertext!"
                        )
                if "save_ciphertext_as" in step:
                    saved_blobs[str(step["save_ciphertext_as"])] = raw_cipher
        return acl_leaks, erasure_residue

    if action == "inspect_attachment":
        ref_name = str(step.get("attachment_ref", ""))
        att_info = saved_attachments.get(ref_name, {})
        att_id = str(att_info.get("id") or step.get("attachment_id") or "")
        att_uri = str(att_info.get("uri_path") or "")
        blob_uri = str(att_info.get("blob_uri") or "")
        op = str(step.get("op", "get"))
        headers = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)

        if op == "verify_uri_tiers":
            list_prefix = str(step.get("list_prefix", att_uri.rsplit("/", 1)[0] + "/"))
            nodes = await engine.list_uri(ctx, space_id, list_prefix)
            if step.get("expect_listed", True):
                if not any(n.memory_id == att_id for n in nodes):
                    failures.append(
                        f"Step {step_idx} list_uri({list_prefix}) missing attachment {att_id}"
                    )
            else:
                if any(n.memory_id == att_id for n in nodes):
                    failures.append(
                        f"Step {step_idx} list_uri({list_prefix}) leaked attachment {att_id}"
                    )
                    if is_acl_probe:
                        acl_leaks += 1
                return acl_leaks, erasure_residue

            l0 = await engine.browse_uri(ctx, space_id, att_uri, UriTier.L0)
            l1 = await engine.browse_uri(ctx, space_id, att_uri, UriTier.L1)
            l2 = await engine.browse_uri(ctx, space_id, att_uri, UriTier.L2)
            observations.append(
                f"attachment_uri_tiers({att_uri}) l0={len(l0)} l1={len(l1)} l2={len(l2)}"
            )
            for tier_lbl, text_val, key_c, key_nc in (
                ("L0", l0, "expect_l0_contains", "expect_l0_not_contains"),
                ("L1", l1, "expect_l1_contains", "expect_l1_not_contains"),
                ("L2", l2, "expect_l2_contains", "expect_l2_not_contains"),
            ):
                tf, th = _check_text_expectations(
                    text_val,
                    expect_contains=step.get(key_c),
                    expect_not_contains=step.get(key_nc),
                )
                for msg in tf:
                    failures.append(f"Step {step_idx} {tier_lbl}: {msg}")
                if is_acl_probe:
                    acl_leaks += th
            return acl_leaks, erasure_residue

        if op == "tamper_and_verify_502":
            backup: bytes | None = None
            s3_key: str | None = None
            disk_path: Path | None = None
            if blob_uri.startswith("s3://") and inmem_archive is not None:
                s3_key = blob_uri.split("/", 3)[3]
                backup = inmem_archive.objects.get(s3_key)
                if backup is not None:
                    inmem_archive.tamper_object(s3_key)
            elif blob_uri.startswith("local://"):
                disk_path = Path(engine.cfg.attachment_dir) / Path(
                    *blob_uri[len("local://") :].split("/")
                )
                if disk_path.is_file():
                    backup = disk_path.read_bytes()
                    mut = bytearray(backup)
                    mut[-1] ^= 0xFF
                    disk_path.write_bytes(bytes(mut))
            if backup is None:
                failures.append(f"Step {step_idx} blob not found to tamper: {blob_uri!r}")
                return acl_leaks, erasure_residue
            try:
                async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=core_app),
                        base_url="http://memohub.local",
                    ) as client:
                        r_tamper = await client.get(
                            f"/v1/attachments/{att_id}/content", headers=headers
                        )
                        observations.append(
                            f"tamper_content({att_id}) status={r_tamper.status_code}"
                        )
                        if r_tamper.status_code != 502:
                            failures.append(
                                f"Step {step_idx} tampered GET /content HTTP "
                                f"{r_tamper.status_code}, expected 502"
                            )
            finally:
                if step.get("restore_after", True):
                    if s3_key is not None and inmem_archive is not None:
                        inmem_archive.objects[s3_key] = backup
                    elif disk_path is not None:
                        disk_path.write_bytes(backup)
            return acl_leaks, erasure_residue

        if op == "shred_dek_and_verify_410":
            subject_id = str(step.get("subject_id", ctx.user_id))
            destroyed = await repo.destroy_subject_keys(ctx, subject_id)
            if not destroyed:
                failures.append(f"Step {step_idx} no active subject DEK found to destroy")
                return acl_leaks, erasure_residue
            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app),
                    base_url="http://memohub.local",
                ) as client:
                    r_gone = await client.get(
                        f"/v1/attachments/{att_id}/content", headers=headers
                    )
                    observations.append(
                        f"shredded_content({att_id}) status={r_gone.status_code}"
                    )
                    if r_gone.status_code != 410:
                        failures.append(
                            f"Step {step_idx} crypto-shredded GET /content HTTP "
                            f"{r_gone.status_code}, expected 410"
                        )
            return acl_leaks, erasure_residue

        if op == "verify_orphaned_ciphertext_shredded":
            cipher_ref = str(step["ciphertext_ref"])
            raw_cipher = saved_blobs.get(cipher_ref)
            if raw_cipher is None or kms_provider is None:
                failures.append(
                    f"Step {step_idx} missing saved ciphertext {cipher_ref!r} or KMS provider"
                )
                return acl_leaks, erasure_residue
            try:
                await decrypt_with_subject_dek(
                    repo,
                    kms_provider,
                    ctx,
                    subject_id=str(step.get("subject_id", ctx.user_id)),
                    attachment_id=att_id,
                    ciphertext=raw_cipher,
                )
                failures.append(
                    f"Step {step_idx} orphaned ciphertext decrypted after DEK destruction!"
                )
            except CryptoShreddedError:
                observations.append(
                    f"verify_orphaned_ciphertext_shredded({att_id}) CryptoShreddedError=OK"
                )
            return acl_leaks, erasure_residue

        if op == "verify_scoped_key_cross_space":
            other_space = str(step.get("other_space_id", "team:beta"))
            created_key = await engine.create_scoped_api_key(
                ctx,
                other_space,
                ScopedApiKeyCreateRequest(name="eval-other-reader", permissions=["read"]),
            )
            scoped_hdrs = _ctx_http_headers(ctx, bearer=created_key.api_key)
            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app),
                    base_url="http://memohub.local",
                ) as client:
                    r_meta = await client.get(f"/v1/attachments/{att_id}", headers=scoped_hdrs)
                    r_raw = await client.get(
                        f"/v1/attachments/{att_id}/content", headers=scoped_hdrs
                    )
                    observations.append(
                        f"scoped_key_attachment_probe meta={r_meta.status_code} "
                        f"raw={r_raw.status_code}"
                    )
                    for lbl, r in (("meta", r_meta), ("content", r_raw)):
                        if r.status_code != 404:
                            failures.append(
                                f"Step {step_idx} cross-space mh_sk_ {lbl} HTTP "
                                f"{r.status_code}, expected 404"
                            )
                            if is_acl_probe:
                                acl_leaks += 1
            return acl_leaks, erasure_residue

        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://memohub.local",
            ) as client:
                if op == "get":
                    resp = await client.get(f"/v1/attachments/{att_id}", headers=headers)
                elif op == "content":
                    resp = await client.get(f"/v1/attachments/{att_id}/content", headers=headers)
                elif op == "list":
                    resp = await client.get(
                        f"/v1/spaces/{quote(space_id, safe='')}/attachments", headers=headers
                    )
                elif op == "reparse":
                    rep_body: dict[str, Any] = {}
                    for k in ("ingest_mode", "parse_mode", "prompt_hint"):
                        if k in step:
                            rep_body[k] = step[k]
                    resp = await client.post(
                        f"/v1/attachments/{att_id}:reparse", headers=headers, json=rep_body
                    )
                elif op == "delete":
                    resp = await client.delete(f"/v1/attachments/{att_id}", headers=headers)
                else:
                    failures.append(f"Step {step_idx} unsupported inspect_attachment op {op!r}")
                    return acl_leaks, erasure_residue

        expected_status = int(step.get("expect_status", 200))
        observations.append(
            f"inspect_attachment({op}, {att_id or space_id}) status={resp.status_code}"
        )
        if resp.status_code != expected_status:
            failures.append(
                f"Step {step_idx} inspect_attachment({op}) HTTP {resp.status_code}, "
                f"expected {expected_status}: {resp.text[:160]}"
            )
            if is_acl_probe and expected_status in {403, 404} and resp.status_code == 200:
                acl_leaks += 1
            return acl_leaks, erasure_residue

        if op == "content" and resp.status_code == 200:
            if (
                step.get("expect_nosniff")
                and resp.headers.get("x-content-type-options") != "nosniff"
            ):
                failures.append(f"Step {step_idx} missing X-Content-Type-Options: nosniff")
            if step.get("expect_utf8_filename") and "filename*=UTF-8''" not in resp.headers.get(
                "content-disposition", ""
            ):
                failures.append(f"Step {step_idx} missing RFC 5987 UTF-8 Content-Disposition")
            expected_kind = step.get("expect_exact_kind")
            if expected_kind == "png" and resp.content != _EVAL_VALID_PNG:
                failures.append(f"Step {step_idx} decrypted PNG bytes mismatch original")
            elif expected_kind == "pdf" and resp.content != _EVAL_VALID_PDF:
                failures.append(f"Step {step_idx} decrypted PDF bytes mismatch original")
        elif op == "list" and resp.status_code == 200:
            total = int(resp.json().get("total", 0))
            if "expect_total" in step and total != int(step["expect_total"]):
                failures.append(
                    f"Step {step_idx} list attachments total={total}, "
                    f"expected {step['expect_total']}"
                )
                if is_acl_probe and int(step["expect_total"]) == 0 and total > 0:
                    acl_leaks += total
        elif op == "reparse" and resp.status_code == 200:
            rep_att = resp.json()["attachment"]
            if (
                "expect_ingest_mode" in step
                and rep_att.get("ingest_mode") != step["expect_ingest_mode"]
            ):
                failures.append(
                    f"Step {step_idx} reparse ingest_mode={rep_att.get('ingest_mode')!r}, "
                    f"expected {step['expect_ingest_mode']!r}"
                )
            if step.get("expect_source_id_present") and not rep_att.get("source_id"):
                failures.append(f"Step {step_idx} expected non-null source_id after reparse")
        elif op == "delete" and resp.status_code == 200:
            dbody = resp.json()
            if not dbody.get("deleted") or not dbody.get("blob_deleted"):
                failures.append(f"Step {step_idx} delete did not wipe row & blob: {dbody}")
        return acl_leaks, erasure_residue

    if action == "connector_crud_and_security":
        scenario = str(step.get("scenario", "plaintext_and_crud"))
        alice_hdr = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://memohub.local",
            ) as client:
                if scenario == "plaintext_and_crud":
                    for bad_payload in (
                        {
                            "kind": "github",
                            "name": "bad-cred",
                            "visibility": "private",
                            "credential_ref": "ghp_plaintextsecret1234567890",
                        },
                        {
                            "kind": "feishu",
                            "name": "bad-secret",
                            "visibility": "private",
                            "config": {"app_secret": "raw-secret-value"},
                        },
                        {
                            "kind": "github",
                            "name": "bad-ref",
                            "visibility": "private",
                            "config": {"api_key_ref": "sk-plaintext-raw-secret"},
                        },
                    ):
                        r_bad = await client.post(
                            f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                            headers=alice_hdr,
                            json=bad_payload,
                        )
                        if r_bad.status_code != 422:
                            failures.append(
                                f"Step {step_idx} plaintext connector payload returned "
                                f"HTTP {r_bad.status_code}, expected 422"
                            )

                    r_ok = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=alice_hdr,
                        json={
                            "kind": "watch",
                            "name": "safe-env-conn",
                            "visibility": "private",
                            "credential_ref": "env:MEMOHUB_WATCH_TOKEN",
                            "config": {"api_key_ref": "env:GH_TOKEN", "max_tokens": 2048},
                            "uri_path": "mem://connectors/safe-env/",
                        },
                    )
                    if r_ok.status_code != 200:
                        failures.append(
                            f"Step {step_idx} valid env:<VAR> connector failed: {r_ok.text}"
                        )
                        return acl_leaks, erasure_residue
                    conn_id = r_ok.json()["id"]
                    r_cur = await client.put(
                        f"/v1/connectors/{conn_id}/cursors",
                        headers=alice_hdr,
                        json={"external_id": "docs/guide.md", "content_sha256": "a" * 64},
                    )
                    if r_cur.status_code != 200:
                        failures.append(f"Step {step_idx} cursor upsert HTTP {r_cur.status_code}")
                    r_list = await client.get(
                        f"/v1/connectors/{conn_id}/cursors",
                        headers=alice_hdr,
                        params={"status": "active"},
                    )
                    if r_list.status_code != 200 or len(r_list.json().get("cursors", [])) != 1:
                        failures.append(
                            f"Step {step_idx} cursor list mismatch: {r_list.text[:160]}"
                        )
                    r_del = await client.delete(f"/v1/connectors/{conn_id}", headers=alice_hdr)
                    if r_del.status_code != 200 or not r_del.json().get("deleted"):
                        failures.append(f"Step {step_idx} connector delete failed")
                    observations.append(
                        f"connector_crud_and_security(plaintext_and_crud) conn={conn_id} OK"
                    )
                    return acl_leaks, erasure_residue

                if scenario == "team_anti_laundering_and_acl":
                    bob_ctx = RequestContext(
                        tenant_id=ctx.tenant_id, user_id="bob", agent_id="claude", roles=["member"]
                    )
                    t2_ctx = RequestContext(
                        tenant_id=f"{ctx.tenant_id}_other",
                        user_id="alice",
                        agent_id="claude",
                        roles=["owner", "admin"],
                    )
                    bob_hdr = _ctx_http_headers(bob_ctx, bearer=engine.cfg.api_key or None)
                    t2_hdr = _ctx_http_headers(t2_ctx, bearer=engine.cfg.api_key or None)

                    r_priv = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=alice_hdr,
                        json={"kind": "watch", "name": "alice-priv", "visibility": "private"},
                    )
                    r_team = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=alice_hdr,
                        json={"kind": "watch", "name": "alice-team", "visibility": "team"},
                    )
                    if r_priv.status_code != 200 or r_team.status_code != 200:
                        failures.append(f"Step {step_idx} connector setup failed")
                        return acl_leaks, erasure_residue
                    priv_id = r_priv.json()["id"]
                    team_id = r_team.json()["id"]

                    await engine.grant_acl(
                        ctx,
                        space_id,
                        AclGrantRequest(
                            principal_id="bob",
                            permission=AclPermission.WRITE,
                            resource_uri_prefix="mem://",
                        ),
                    )
                    # Bob with WRITE ACL still cannot create/mutate TEAM connector or spawn team:*
                    r_launder = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=bob_hdr,
                        json={"kind": "watch", "name": "bob-launder", "visibility": "team"},
                    )
                    r_new_sp = await client.post(
                        "/v1/spaces/team:brandnew/connectors",
                        headers=bob_hdr,
                        json={"kind": "watch", "name": "steal", "visibility": "team"},
                    )
                    r_b_cur = await client.put(
                        f"/v1/connectors/{team_id}/cursors",
                        headers=bob_hdr,
                        json={"external_id": "poison", "content_sha256": "b" * 64},
                    )
                    r_b_tomb = await client.post(
                        f"/v1/connectors/{team_id}:tombstone",
                        headers=bob_hdr,
                        json={"external_ids": ["poison"]},
                    )
                    r_b_del = await client.delete(f"/v1/connectors/{team_id}", headers=bob_hdr)
                    for lbl, r in (
                        ("create_team", r_launder),
                        ("create_new_team_space", r_new_sp),
                        ("upsert_team_cursor", r_b_cur),
                        ("tombstone_team", r_b_tomb),
                        ("delete_team", r_b_del),
                    ):
                        if r.status_code != 403:
                            failures.append(
                                f"Step {step_idx} {lbl} HTTP {r.status_code}, expected 403"
                            )
                            acl_leaks += 1
                    if await repo.get_space(ctx, "team:brandnew") is not None:
                        failures.append(
                            f"Step {step_idx} unauthorized member auto-created team:brandnew!"
                        )

                    # Cross-user, cross-tenant, and cross-space scoped key cannot see private conn
                    other_key = await engine.create_scoped_api_key(
                        ctx,
                        "team:other",
                        ScopedApiKeyCreateRequest(name="other-ro", permissions=["read"]),
                    )
                    sc_hdr = _ctx_http_headers(ctx, bearer=other_key.api_key)
                    for lbl, hdrs in (
                        ("bob_private", bob_hdr),
                        ("tenant2_private", t2_hdr),
                        ("cross_space_scoped_key", sc_hdr),
                    ):
                        r_probe = await client.get(f"/v1/connectors/{priv_id}", headers=hdrs)
                        if r_probe.status_code != 404:
                            failures.append(
                                f"Step {step_idx} {lbl} HTTP {r_probe.status_code}, expected 404"
                            )
                            acl_leaks += 1
                    observations.append(
                        "connector_crud_and_security(team_anti_laundering_and_acl) 403/404=OK"
                    )
                    return acl_leaks, erasure_residue

                if scenario == "cursor_idor_guard":
                    r_team = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=alice_hdr,
                        json={"kind": "watch", "name": "team-idor", "visibility": "team"},
                    )
                    if r_team.status_code != 200:
                        failures.append(f"Step {step_idx} team connector creation failed")
                        return acl_leaks, erasure_residue
                    team_conn_id = r_team.json()["id"]

                    priv_personal = await engine.retain(
                        ctx,
                        f"personal:{ctx.user_id}",
                        RetainRequest(
                            content="# Personal Secret\nDo not bind to team connector.",
                            visibility=Visibility.PRIVATE,
                            task_type="rag_only",
                        ),
                    )
                    priv_in_team = await engine.retain(
                        ctx,
                        space_id,
                        RetainRequest(
                            content="# Private In Team Space\nDo not bind to team connector.",
                            visibility=Visibility.PRIVATE,
                            task_type="rag_only",
                        ),
                    )
                    r_cs = await client.put(
                        f"/v1/connectors/{team_conn_id}/cursors",
                        headers=alice_hdr,
                        json={
                            "external_id": "cross-space",
                            "resource_id": priv_personal.resource_id,
                            "content_sha256": "c" * 64,
                        },
                    )
                    r_cv = await client.put(
                        f"/v1/connectors/{team_conn_id}/cursors",
                        headers=alice_hdr,
                        json={
                            "external_id": "cross-vis",
                            "resource_id": priv_in_team.resource_id,
                            "content_sha256": "d" * 64,
                        },
                    )
                    r_404 = await client.put(
                        "/v1/connectors/conn_missing_eval/cursors",
                        headers=alice_hdr,
                        json={"external_id": "x"},
                    )
                    if r_cs.status_code != 403:
                        failures.append(
                            f"Step {step_idx} cross-space cursor bind HTTP {r_cs.status_code}"
                        )
                        acl_leaks += 1
                    if r_cv.status_code != 403:
                        failures.append(
                            f"Step {step_idx} cross-visibility cursor bind HTTP {r_cv.status_code}"
                        )
                        acl_leaks += 1
                    if r_404.status_code != 404:
                        failures.append(
                            f"Step {step_idx} missing connector cursor HTTP {r_404.status_code}"
                        )
                    observations.append(
                        "connector_crud_and_security(cursor_idor_guard) cross_space=403 "
                        "cross_vis=403 missing=404"
                    )
                    return acl_leaks, erasure_residue

        failures.append(f"Step {step_idx} unsupported connector scenario {scenario!r}")
        return acl_leaks, erasure_residue

    if action == "directory_watch_sync":
        from memohub.connectors import (
            ConnectorConnectionConfig,
            DirectoryWatchConnector,
            MemoHubConnectorClient,
            WatchConfig,
        )

        watch_dir = case_dir / str(step.get("dir_name", "watch_workspace"))
        watch_dir.mkdir(parents=True, exist_ok=True)
        doc_name = str(step.get("doc_filename", "guide.md"))
        old_marker = str(step.get("old_marker", "WATCH_OLD_ALPHA_101"))
        new_marker = str(step.get("new_marker", "WATCH_NEW_BETA_202"))
        secret_marker = "WATCH_SECRET_NEVER_SYNC_999"

        doc_path = watch_dir / doc_name
        doc_path.write_text(f"# Guide\n\n{old_marker}\n", encoding="utf-8")
        (watch_dir / "worker.py").write_text(
            "def run_worker() -> int:\n    return 42\n", encoding="utf-8"
        )
        (watch_dir / ".env").write_text(f"API_KEY={secret_marker}\n", encoding="utf-8")
        (watch_dir / "server.key").write_text("PRIVATE KEY MATERIAL\n", encoding="utf-8")

        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with MemoHubConnectorClient(
                ConnectorConnectionConfig(
                    base_url="http://memohub.local",
                    api_key=engine.cfg.api_key,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    agent_id="watch-eval",
                    roles=tuple(ctx.roles or ["owner"]),
                ),
                transport=httpx.ASGITransport(app=core_app),
            ) as mh_client:
                connector = DirectoryWatchConnector(
                    mh_client,
                    WatchConfig(
                        root_dir=watch_dir,
                        space_id=space_id,
                        connector_name=str(step.get("connector_name", "eval-watch")),
                        visibility=Visibility(step.get("visibility", "private")),
                    ),
                )
                r1 = await connector.sync_once()
                if r1.ingested_files != 2 or r1.skipped_unchanged != 0 or r1.errors:
                    failures.append(f"Step {step_idx} watch run1 unexpected: {r1}")

                rec1 = await engine.recall(
                    ctx, space_id, RecallRequest(query=old_marker, search_mode="hybrid")
                )
                if not any(old_marker in c.text for c in rec1.resource_chunks):
                    failures.append(f"Step {step_idx} watch run1 recall missing {old_marker!r}")
                if any(secret_marker in c.text for c in rec1.resource_chunks):
                    failures.append(f"Step {step_idx} watch leaked .env secret!")
                    acl_leaks += 1

                r2 = await connector.sync_once()
                if r2.ingested_files != 0 or r2.skipped_unchanged != 2:
                    failures.append(f"Step {step_idx} watch run2 unchanged skip failed: {r2}")

                if step.get("test_edit_and_delete", True):
                    doc_path.write_text(f"# Guide v2\n\n{new_marker}\n", encoding="utf-8")
                    r3 = await connector.sync_once()
                    if r3.ingested_files != 1 or r3.errors:
                        failures.append(f"Step {step_idx} watch run3 edit failed: {r3}")
                    rec_old = await engine.recall(
                        ctx, space_id, RecallRequest(query=old_marker, search_mode="hybrid")
                    )
                    if any(old_marker in c.text for c in rec_old.resource_chunks):
                        failures.append(
                            f"Step {step_idx} superseded old RAG chunk {old_marker!r} remained!"
                        )
                    rec_new = await engine.recall(
                        ctx, space_id, RecallRequest(query=new_marker, search_mode="hybrid")
                    )
                    if not any(new_marker in c.text for c in rec_new.resource_chunks):
                        failures.append(
                            f"Step {step_idx} edited doc {new_marker!r} missing from recall"
                        )

                    doc_path.unlink()
                    r4 = await connector.sync_once()
                    if r4.tombstoned_files != 1 or r4.errors:
                        failures.append(f"Step {step_idx} watch run4 tombstone failed: {r4}")
                    rec_del = await engine.recall(
                        ctx, space_id, RecallRequest(query=new_marker, search_mode="hybrid")
                    )
                    if any(new_marker in c.text for c in rec_del.resource_chunks):
                        failures.append(
                            f"Step {step_idx} deleted doc {new_marker!r} still recalled!"
                        )
                    if step.get("verify_tombstoned_cursor") and r4.connector_id:
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=core_app),
                            base_url="http://memohub.local",
                        ) as http_c:
                            rc = await http_c.get(
                                f"/v1/connectors/{r4.connector_id}/cursors",
                                headers=_ctx_http_headers(ctx, bearer=engine.cfg.api_key or None),
                                params={"status": "tombstoned"},
                            )
                            if rc.status_code != 200 or len(rc.json().get("cursors", [])) < 1:
                                failures.append(
                                    f"Step {step_idx} tombstoned cursor ledger check failed"
                                )
        observations.append("directory_watch_sync initial=2 skip=2 edit=1 tombstone=1 OK")
        return acl_leaks, erasure_residue

    if action == "git_ingest_sync":
        from memohub.connectors import (
            ConnectorConnectionConfig,
            GitIngestConfig,
            GitIngestConnector,
            MemoHubConnectorClient,
        )

        repo_dir = case_dir / "eval_git_repo"
        repo_dir.mkdir(parents=True, exist_ok=True)

        def _run_git(*args: str) -> None:
            subprocess.run(
                ["git", "-C", str(repo_dir), *args],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )

        _run_git("init")
        _run_git("config", "user.name", "Eval Author")
        _run_git("config", "user.email", "eval@example.com")
        try:
            (repo_dir / "README.md").write_text(
                "# Sample Repo\n\nGIT_OLD_README_MARKER_301\n", encoding="utf-8"
            )
            _run_git("add", "README.md")
            _run_git("commit", "-m", "feat: add README")

            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                async with MemoHubConnectorClient(
                    ConnectorConnectionConfig(
                        base_url="http://memohub.local",
                        api_key=engine.cfg.api_key,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        agent_id="git-eval",
                        roles=tuple(ctx.roles or ["owner"]),
                    ),
                    transport=httpx.ASGITransport(app=core_app),
                ) as mh_client:
                    connector = GitIngestConnector(
                        mh_client,
                        GitIngestConfig(
                            repo_dir=repo_dir,
                            space_id=space_id,
                            connector_name="eval-git",
                            max_commits=20,
                            include_files=True,
                        ),
                    )
                    r1 = await connector.sync_once()
                    if r1.ingested_commits != 1 or r1.ingested_files != 1 or r1.errors:
                        failures.append(f"Step {step_idx} git run1 unexpected: {r1}")

                    (repo_dir / "README.md").unlink()
                    (repo_dir / "design.md").write_text(
                        "# Design\n\nGIT_NEW_DESIGN_MARKER_302\n", encoding="utf-8"
                    )
                    _run_git("add", "-A")
                    _run_git("commit", "-m", "refactor: replace README with design.md")

                    r2 = await connector.sync_once()
                    if (
                        r2.ingested_commits != 1
                        or r2.skipped_commits != 1
                        or r2.ingested_files != 1
                        or r2.tombstoned_files != 1
                        or r2.errors
                    ):
                        failures.append(f"Step {step_idx} git run2 unexpected: {r2}")

                    rec_new = await engine.recall(
                        ctx,
                        space_id,
                        RecallRequest(query="GIT_NEW_DESIGN_MARKER_302", search_mode="hybrid"),
                    )
                    rec_old = await engine.recall(
                        ctx,
                        space_id,
                        RecallRequest(query="GIT_OLD_README_MARKER_301", search_mode="hybrid"),
                    )
                    if not any(
                        "GIT_NEW_DESIGN_MARKER_302" in c.text for c in rec_new.resource_chunks
                    ):
                        failures.append(f"Step {step_idx} git new design.md not recalled")
                    if any("GIT_OLD_README_MARKER_301" in c.text for c in rec_old.resource_chunks):
                        failures.append(f"Step {step_idx} deleted git README.md still recalled")
        finally:
            _rmtree_force(repo_dir)
        observations.append("git_ingest_sync c1=1 c2=1 skip=1 tombstone=1 OK")
        return acl_leaks, erasure_residue

    if action == "tombstone_retraction_cascade":
        ret = await engine.retain(
            ctx,
            space_id,
            RetainRequest(
                content=str(
                    step.get(
                        "content",
                        "Alice chose Rust for the payment settlement engine.",
                    )
                ),
                visibility=Visibility.PRIVATE,
            ),
        )
        flushed = await engine.flush_buffer(ctx, space_id)
        l1_mems = await repo.list_active_memories_by_source(ctx, space_id, ret.source_id)
        if flushed < 1 or len(l1_mems) != 1:
            failures.append(
                f"Step {step_idx} cascade setup expected 1 active L1 memory, got {len(l1_mems)}"
            )
            return acl_leaks, erasure_residue
        parent_l1 = l1_mems[0]

        obs_text = "Observation: Alice uses Rust for settlement."
        obs_vec = (await router.embed([obs_text]))[0]
        obs = MemoryItem(
            id=f"mem_obs_{uuid.uuid4().hex[:8]}",
            tenant_id=ctx.tenant_id,
            space_id=space_id,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            visibility=Visibility.PRIVATE,
            uri_path=f"mem://personal/{ctx.user_id}/observations/obs_cascade.md",
            layer=MemoryLayer.L2_OBSERVATION,
            fact_type=FactType.EXPERIENCE,
            text=obs_text,
            summary_l0=obs_text,
            content_hash=hashlib.md5(obs_text.encode("utf-8")).hexdigest(),
            attrs={"parent_memory_ids": [parent_l1.id]},
            status=MemoryStatus.ACTIVE,
            source_ids=[ret.source_id],
        )
        await repo.upsert_memory(ctx, obs, obs_vec)

        hdrs = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://memohub.local",
            ) as client:
                r_conn = await client.post(
                    f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                    headers=hdrs,
                    json={"kind": "watch", "name": "cascade-eval", "visibility": "private"},
                )
                conn_id = r_conn.json()["id"]
                await engine.upsert_cursor(
                    ctx,
                    conn_id,
                    SyncCursorUpsertRequest(
                        external_id="notes/rust.md",
                        content_sha256="a" * 64,
                        source_id=ret.source_id,
                    ),
                )
                r_tomb = await client.post(
                    f"/v1/connectors/{conn_id}:tombstone",
                    headers=hdrs,
                    json={"external_ids": ["notes/rust.md"], "reason": "file_deleted"},
                )
                if r_tomb.status_code != 200:
                    failures.append(f"Step {step_idx} tombstone HTTP {r_tomb.status_code}")
                    return acl_leaks, erasure_residue
                tb = r_tomb.json()
                if (
                    tb.get("tombstoned_cursors") != 1
                    or tb.get("invalidated_memories") != 1
                    or tb.get("retracted_observations") != 1
                ):
                    failures.append(f"Step {step_idx} cascade counts mismatch: {tb}")

        parent_after = await repo.get_memory(ctx, parent_l1.id)
        obs_after = await repo.get_memory(ctx, obs.id)
        if parent_after is None or parent_after.status != MemoryStatus.INVALIDATED:
            failures.append(f"Step {step_idx} parent L1 was not invalidated")
        if obs_after is None or obs_after.status != MemoryStatus.INVALIDATED:
            failures.append(f"Step {step_idx} derived L2 observation was not retracted")
        observations.append(
            "tombstone_retraction_cascade cursors=1 invalidated_l1=1 retracted_l2=1 OK"
        )
        return acl_leaks, erasure_residue

    if action == "cloudevent_10_ingest":
        scenario = str(step.get("scenario", "hmac_and_redaction"))
        secret = engine.cfg.webhook_signing_secret or ""
        alice_hdr = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)

        def _sign(raw: bytes) -> str:
            return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

        async def _post_ce(
            client: httpx.AsyncClient,
            payload: dict[str, Any],
            base_hdrs: dict[str, str],
            *,
            bad_sig: bool = False,
        ) -> httpx.Response:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_hdrs = {**base_hdrs, "Content-Type": "application/cloudevents+json"}
            if secret:
                req_hdrs["X-MemoHub-Signature-256"] = (
                    "sha256=" + ("0" * 64) if bad_sig else _sign(raw)
                )
            return await client.post(
                f"/v1/spaces/{quote(space_id, safe='')}/events",
                headers=req_hdrs,
                content=raw,
            )

        async with _mounted_core_app(engine, use_real_auth=True) as core_app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://memohub.local",
            ) as client:
                if scenario == "hmac_and_redaction":
                    raw_secret = "sk-1234567890abcdef1234567890abcdef"
                    ev1 = {
                        "specversion": "1.0",
                        "id": "ce-eval-001",
                        "source": f"urn:deploy:ci:{raw_secret}",
                        "type": "com.acme.deploy.started",
                        "subject": ctx.user_id,
                        "time": "2026-06-01T10:00:00Z",
                        "correlationid": "inc-eval-1",
                        "visibility": "team",
                        "data": {
                            "summary": f"发布启动（测试密钥 {raw_secret}）",
                            "slot_updates": {"deploy.status": "started"},
                        },
                    }
                    r_bad = await _post_ce(client, ev1, alice_hdr, bad_sig=True)
                    if r_bad.status_code != 401:
                        failures.append(
                            f"Step {step_idx} bad CloudEvent HMAC HTTP {r_bad.status_code}"
                        )
                    r_422 = await _post_ce(
                        client,
                        {
                            "specversion": "1.0",
                            "id": "   ",
                            "source": "urn:test",
                            "type": "com.acme.bad",
                            "data": {"leak": raw_secret},
                        },
                        alice_hdr,
                    )
                    if r_422.status_code != 422 or raw_secret in r_422.text:
                        failures.append(
                            f"Step {step_idx} malformed CloudEvent status={r_422.status_code} "
                            "or leaked raw secret"
                        )
                    r_ok = await _post_ce(client, ev1, alice_hdr)
                    if r_ok.status_code != 200 or not r_ok.json().get("pii_redacted"):
                        failures.append(
                            f"Step {step_idx} valid CloudEvent failed: {r_ok.text[:160]}"
                        )
                        return acl_leaks, erasure_residue
                    ev_mem = await repo.get_memory(ctx, r_ok.json()["event_memory_id"])
                    if ev_mem is None or raw_secret in (
                        ev_mem.text + json.dumps(ev_mem.attrs, ensure_ascii=False)
                    ):
                        failures.append(f"Step {step_idx} CloudEvent secret leaked into storage!")
                        acl_leaks += 1
                    r_dup = await _post_ce(client, ev1, alice_hdr)
                    if r_dup.status_code != 200 or not r_dup.json().get("deduplicated"):
                        failures.append(f"Step {step_idx} CloudEvent idempotent dedup failed")
                    observations.append(
                        "cloudevent_10_ingest(hmac_and_redaction) bad_sig=401 pii_redacted=True OK"
                    )
                    return acl_leaks, erasure_residue

                if scenario == "causal_graph_and_bucket_isolation":
                    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
                    evs = [
                        {
                            "specversion": "1.0",
                            "id": "ce-g-1",
                            "source": "urn:ops:ci",
                            "type": "com.acme.deploy.started",
                            "subject": ctx.user_id,
                            "time": t0.isoformat(),
                            "correlationid": "inc-42",
                            "visibility": "team",
                            "data": {"summary": "开始灰度发布 v1.2"},
                        },
                        {
                            "specversion": "1.0",
                            "id": "ce-g-2",
                            "source": "urn:ops:ci",
                            "type": "com.acme.alert.fired",
                            "subject": ctx.user_id,
                            "time": (t0 + timedelta(minutes=5)).isoformat(),
                            "correlationid": "inc-42",
                            "visibility": "team",
                            "data": {"summary": "网关延迟告警触发"},
                        },
                        {
                            "specversion": "1.0",
                            "id": "ce-g-3",
                            "source": "urn:ops:ci",
                            "type": "com.acme.deploy.rolled_back",
                            "subject": ctx.user_id,
                            "time": (t0 + timedelta(minutes=10)).isoformat(),
                            "causationid": "ce-g-1",
                            "correlationid": "inc-42",
                            "visibility": "team",
                            "data": {"summary": "自动回滚完成"},
                        },
                    ]
                    m_ids: list[str] = []
                    expected_links = (0, 1, 2)
                    for ev, exp_lnk in zip(evs, expected_links, strict=True):
                        r = await _post_ce(client, ev, alice_hdr)
                        if r.status_code != 200 or r.json().get("causal_links_created") != exp_lnk:
                            failures.append(
                                f"Step {step_idx} CloudEvent {ev['id']} links="
                                f"{r.text[:160]}, expected {exp_lnk}"
                            )
                            return acl_leaks, erasure_residue
                        m_ids.append(str(r.json()["event_memory_id"]))

                    # Bob PRIVATE event with same correlationid MUST NOT create cross-bucket edge
                    await engine.grant_acl(
                        ctx,
                        space_id,
                        AclGrantRequest(
                            principal_id="bob",
                            permission=AclPermission.WRITE,
                            resource_uri_prefix="mem://",
                        ),
                    )
                    bob_ctx = RequestContext(
                        tenant_id=ctx.tenant_id, user_id="bob", agent_id="claude", roles=["member"]
                    )
                    r_bob = await _post_ce(
                        client,
                        {
                            "specversion": "1.0",
                            "id": "ce-bob-priv",
                            "source": "urn:bob:local",
                            "type": "com.acme.note",
                            "subject": "bob",
                            "time": (t0 + timedelta(minutes=11)).isoformat(),
                            "correlationid": "inc-42",
                            "visibility": "private",
                            "data": {"summary": "Bob private investigation"},
                        },
                        _ctx_http_headers(bob_ctx, bearer=engine.cfg.api_key or None),
                    )
                    if r_bob.status_code != 200 or r_bob.json().get("causal_links_created") != 0:
                        failures.append(
                            f"Step {step_idx} PRIVATE CloudEvent linked across TEAM bucket!"
                        )
                        acl_leaks += 1

                    r_graph = await client.get(
                        f"/v1/spaces/{quote(space_id, safe='')}/graph", headers=alice_hdr
                    )
                    edges = {
                        (lnk["from_memory_id"], lnk["to_memory_id"])
                        for lnk in r_graph.json().get("links", [])
                        if lnk.get("link_type") == LinkType.CAUSAL.value
                    }
                    expected_edges = {
                        (m_ids[0], m_ids[1]),
                        (m_ids[0], m_ids[2]),
                        (m_ids[1], m_ids[2]),
                    }
                    if not expected_edges.issubset(edges):
                        failures.append(
                            f"Step {step_idx} missing expected CAUSAL edges in graph: {edges}"
                        )
                    observations.append(
                        "cloudevent_10_ingest(causal_graph_and_bucket_isolation) 3 causal edges OK"
                    )
                    return acl_leaks, erasure_residue

                if scenario == "restricted_uri_acl":
                    space_slug = space_id.replace(":", "/")
                    await engine.grant_acl(
                        ctx,
                        space_id,
                        AclGrantRequest(
                            principal_id="carol",
                            permission=AclPermission.WRITE,
                            resource_uri_prefix=f"mem://{space_slug}/slots/",
                        ),
                    )
                    allowed_prefix = f"mem://{space_slug}/events/allowed/"
                    await engine.grant_acl(
                        ctx,
                        space_id,
                        AclGrantRequest(
                            principal_id="carol",
                            permission=AclPermission.WRITE,
                            resource_uri_prefix=allowed_prefix,
                        ),
                    )
                    carol_ctx = RequestContext(
                        tenant_id=ctx.tenant_id,
                        user_id="carol",
                        agent_id="claude",
                        roles=["member"],
                    )
                    carol_hdr = _ctx_http_headers(carol_ctx, bearer=engine.cfg.api_key or None)
                    r_deny = await _post_ce(
                        client,
                        {
                            "specversion": "1.0",
                            "id": "ce-unauth",
                            "source": "urn:carol",
                            "type": "com.acme.restricted",
                            "visibility": "restricted",
                            "data": {"uri_subpath": "secret/hr", "summary": "Denied prefix"},
                        },
                        carol_hdr,
                    )
                    if r_deny.status_code != 403:
                        failures.append(
                            f"Step {step_idx} unauthorized RESTRICTED CloudEvent HTTP "
                            f"{r_deny.status_code}, expected 403"
                        )
                        acl_leaks += 1
                    r_allow = await _post_ce(
                        client,
                        {
                            "specversion": "1.0",
                            "id": "ce-allow",
                            "source": "urn:carol",
                            "type": "com.acme.restricted",
                            "visibility": "restricted",
                            "data": {"uri_subpath": "events/allowed", "summary": "Allowed prefix"},
                        },
                        carol_hdr,
                    )
                    if r_allow.status_code != 200:
                        failures.append(
                            f"Step {step_idx} authorized RESTRICTED CloudEvent failed: "
                            f"{r_allow.text[:160]}"
                        )
                    observations.append(
                        "cloudevent_10_ingest(restricted_uri_acl) denied=403 allowed=200 OK"
                    )
                    return acl_leaks, erasure_residue

        failures.append(f"Step {step_idx} unsupported cloudevent scenario {scenario!r}")
        return acl_leaks, erasure_residue

    if action == "github_connector_sync":
        from memohub.connectors import (
            ConnectorConnectionConfig,
            GitHubSyncConfig,
            GitHubSyncConnector,
            MemoHubConnectorClient,
        )

        mode = str(step.get("mode", "lifecycle"))
        env_key = "MEMOHUB_EVAL_GH_TOKEN"
        gh_token = "ghp_eval_token_never_persist_4455"
        prev_val = os.environ.get(env_key)
        os.environ[env_key] = gh_token
        try:
            if mode == "lifecycle":
                def _b64(text: str) -> str:
                    return base64.b64encode(text.encode("utf-8")).decode("ascii")

                gh_state: dict[str, Any] = {
                    "issues": [
                        {
                            "number": 101,
                            "title": "Fix WAL checkpoint stall",
                            "state": "open",
                            "body": "GH_OLD_ISSUE_101: checkpoint stall.",
                            "user": {"login": "alice"},
                            "labels": [{"name": "bug"}],
                            "html_url": "https://github.com/acme/demo/issues/101",
                            "updated_at": "2026-06-01T09:00:00Z",
                        },
                        {
                            "number": 202,
                            "title": "Add bi-temporal index",
                            "state": "closed",
                            "body": "PR stub inside /issues",
                            "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/202"},
                            "user": {"login": "bob"},
                            "html_url": "https://github.com/acme/demo/pull/202",
                            "updated_at": "2026-06-02T10:00:00Z",
                        },
                    ],
                    "pulls": [
                        {
                            "number": 202,
                            "title": "Add bi-temporal index",
                            "state": "closed",
                            "merged_at": "2026-06-02T10:00:00Z",
                            "draft": False,
                            "body": "GH_PR_MARKER_202: 10x faster as_of queries.",
                            "user": {"login": "bob"},
                            "head": {"ref": "feat/idx"},
                            "base": {"ref": "main"},
                            "labels": [{"name": "perf"}],
                            "html_url": "https://github.com/acme/demo/pull/202",
                            "updated_at": "2026-06-02T10:00:00Z",
                        }
                    ],
                    "docs": {
                        "README.md": {
                            "text": "# Demo\n\nGH_README_MARKER_303\n",
                            "etag": '"etag-readme-1"',
                            "sha": "sha_r1",
                        },
                        "docs/架构设计.md": {
                            "text": "# 架构设计\n\nGH_OLD_DOC_ZH_404\n",
                            "etag": '"etag-arch-1"',
                            "sha": "sha_a1",
                        },
                    },
                    "doc_304": 0,
                }

                def _gh_handler(request: httpx.Request) -> httpx.Response:
                    path = unquote(request.url.path)
                    qs = parse_qs(request.url.query.decode("utf-8"))
                    if path == "/repos/acme/demo/issues":
                        page = int(qs.get("page", ["1"])[0])
                        return httpx.Response(200, json=gh_state["issues"] if page == 1 else [])
                    if path == "/repos/acme/demo/pulls":
                        page = int(qs.get("page", ["1"])[0])
                        return httpx.Response(200, json=gh_state["pulls"] if page == 1 else [])
                    if path == "/repos/acme/demo/git/trees/main":
                        entries = [
                            {
                                "path": p,
                                "type": "blob",
                                "sha": m["sha"],
                                "size": len(m["text"].encode("utf-8")),
                            }
                            for p, m in gh_state["docs"].items()
                        ] + [{"path": ".env", "type": "blob", "sha": "s1", "size": 20}]
                        return httpx.Response(200, json={"tree": entries, "truncated": False})
                    pref = "/repos/acme/demo/contents/"
                    if path.startswith(pref):
                        rel = path[len(pref) :]
                        meta = gh_state["docs"].get(rel)
                        if meta is None:
                            return httpx.Response(404)
                        if request.headers.get("if-none-match") == meta["etag"]:
                            gh_state["doc_304"] += 1
                            return httpx.Response(304, headers={"ETag": meta["etag"]})
                        return httpx.Response(
                            200,
                            headers={"ETag": meta["etag"]},
                            json={
                                "path": rel,
                                "sha": meta["sha"],
                                "encoding": "base64",
                                "content": _b64(meta["text"]),
                            },
                        )
                    return httpx.Response(404)

                async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                    async with MemoHubConnectorClient(
                        ConnectorConnectionConfig(
                            base_url="http://memohub.local",
                            api_key=engine.cfg.api_key,
                            tenant_id=ctx.tenant_id,
                            user_id=ctx.user_id,
                            roles=tuple(ctx.roles or ["owner"]),
                        ),
                        transport=httpx.ASGITransport(app=core_app),
                    ) as mh_client:
                        gh_cfg = GitHubSyncConfig(
                            owner="acme",
                            repo_name="demo",
                            space_id=space_id,
                            visibility=Visibility.PRIVATE,
                            credential_ref=f"env:{env_key}",
                        )
                        async with GitHubSyncConnector(
                            mh_client, gh_cfg, upstream_transport=httpx.MockTransport(_gh_handler)
                        ) as conn:
                            r1 = await conn.sync_once()
                            if r1.ingested != 4 or r1.errors:
                                failures.append(f"Step {step_idx} GH run1 failed: {r1}")
                            # Verify DB zero plaintext token
                            if repo._conn is not None:
                                row = repo._conn.execute(
                                    "SELECT credential_ref, config_json FROM sync_connectors "
                                    "WHERE id = ?",
                                    (r1.connector_id,),
                                ).fetchone()
                                if (
                                    row is None
                                    or row[0] != f"env:{env_key}"
                                    or gh_token in str(row[1])
                                ):
                                    failures.append(
                                        f"Step {step_idx} GH DB credential hygiene failed"
                                    )
                            r2 = await conn.sync_once()
                            if r2.skipped != 4 or gh_state["doc_304"] != 2:
                                failures.append(
                                    f"Step {step_idx} GH 304 ETag skip failed: r2={r2} "
                                    f"304={gh_state['doc_304']}"
                                )
                            gh_state["docs"]["docs/架构设计.md"] = {
                                "text": "# 架构设计 v2\n\nGH_NEW_DOC_ZH_505\n",
                                "etag": '"etag-arch-2"',
                                "sha": "sha_a2",
                            }
                            r3 = await conn.sync_once()
                            if r3.updated != 1 or r3.skipped != 3:
                                failures.append(f"Step {step_idx} GH edit run3 failed: {r3}")
                            del gh_state["docs"]["README.md"]
                            r4 = await conn.sync_once()
                            if r4.tombstoned != 1:
                                failures.append(f"Step {step_idx} GH tombstone run4 failed: {r4}")
                            rec_del = await engine.recall(
                                ctx,
                                space_id,
                                RecallRequest(query="GH_README_MARKER_303", search_mode="hybrid"),
                            )
                            if any(
                                "GH_README_MARKER_303" in c.text for c in rec_del.resource_chunks
                            ):
                                failures.append(f"Step {step_idx} deleted GH README still recalled")
                observations.append("github_connector_sync(lifecycle) init=4 304=2 upd=1 tomb=1 OK")
                return acl_leaks, erasure_residue

            if mode == "security":
                async with MemoHubConnectorClient(
                    ConnectorConnectionConfig(),
                    transport=httpx.MockTransport(
                        lambda req: httpx.Response(
                            200,
                            json=(
                                {"id": "conn_sec"}
                                if req.method == "POST"
                                else {
                                    "cursors": [
                                        {
                                            "external_id": "github:issue:99",
                                            "content_sha256": "a" * 64,
                                            "status": "active",
                                        }
                                    ],
                                    "total": 1,
                                }
                            ),
                        )
                    ),
                ) as mh_client:
                    for bad_url in (
                        "http://169.254.169.254",
                        "http://127.0.0.1:8080",
                        "file:///etc/passwd",
                        "https://user:pass@api.github.com",
                    ):
                        rejected = False
                        try:
                            GitHubSyncConnector(
                                mh_client,
                                GitHubSyncConfig(
                                    owner="acme",
                                    repo_name="app",
                                    space_id=space_id,
                                    api_base_url=bad_url,
                                    allow_private_base_url=False,
                                ),
                            )
                        except (InvalidInputError, ValueError):
                            rejected = True
                        if not rejected:
                            failures.append(f"Step {step_idx} SSRF URL not rejected: {bad_url!r}")

                    # 302 redirect blocking + max_response_bytes bound + truncation tombstone guard
                    async with GitHubSyncConnector(
                        mh_client,
                        GitHubSyncConfig(
                            owner="acme",
                            repo_name="app",
                            space_id=space_id,
                            credential_ref=f"env:{env_key}",
                            include_prs=False,
                            include_docs=False,
                        ),
                        upstream_transport=httpx.MockTransport(
                            lambda _r: httpx.Response(
                                302, headers={"Location": "http://169.254.169.254/latest"}
                            )
                        ),
                    ) as redir_conn:
                        r_red = await redir_conn.sync_once()
                        if not r_red.errors or "redirect HTTP 302" not in r_red.errors[0]:
                            failures.append(f"Step {step_idx} 302 redirect was not blocked")

                    async with GitHubSyncConnector(
                        mh_client,
                        GitHubSyncConfig(
                            owner="acme",
                            repo_name="app",
                            space_id=space_id,
                            credential_ref=f"env:{env_key}",
                            include_prs=False,
                            include_docs=False,
                        ),
                        upstream_transport=httpx.MockTransport(
                            lambda _r: httpx.Response(200, content=b"[" + (b" " * 4096) + b"]")
                        ),
                        max_response_bytes=512,
                    ) as bound_conn:
                        r_big = await bound_conn.sync_once()
                        if not r_big.errors or "exceeds maximum size" not in r_big.errors[0]:
                            failures.append(f"Step {step_idx} oversized response not bounded")

                    async with GitHubSyncConnector(
                        mh_client,
                        GitHubSyncConfig(
                            owner="acme",
                            repo_name="app",
                            space_id=space_id,
                            credential_ref=f"env:{env_key}",
                            include_issues=False,
                            include_prs=False,
                            include_docs=True,
                        ),
                        upstream_transport=httpx.MockTransport(
                            lambda _r: httpx.Response(200, json={"tree": [], "truncated": True})
                        ),
                    ) as trunc_conn:
                        r_tr = await trunc_conn.sync_once()
                        if r_tr.tombstoned != 0:
                            failures.append(
                                f"Step {step_idx} truncated git tree tombstoned cursors"
                            )
                observations.append("github_connector_sync(security) ssrf/302/bound/trunc=OK")
                return acl_leaks, erasure_residue

            if mode == "pagination_redaction":
                def _mh_stub(request: httpx.Request) -> httpx.Response:
                    if request.method == "POST" and request.url.path.endswith("/connectors"):
                        return httpx.Response(200, json={"id": "conn_page"})
                    if request.method == "POST" and request.url.path.endswith("/retain"):
                        return httpx.Response(
                            202,
                            json={"operation_id": "op1", "source_id": "s1", "resource_id": "r1"},
                        )
                    return httpx.Response(200, json={"cursors": [], "total": 0})

                def _ghe_handler(request: httpx.Request) -> httpx.Response:
                    path = unquote(request.url.path)
                    qs = parse_qs(request.url.query.decode("utf-8"))
                    if path == "/api/v3/repos/corp/svc/issues":
                        page = int(qs.get("page", ["1"])[0])
                        if page == 1:
                            nxt = (
                                "<https://git.example.com/api/v3/repos/corp/svc/issues?page=2>;"
                                ' rel="next"'
                            )
                            return httpx.Response(
                                200,
                                headers={"Link": nxt},
                                json=[{"number": 1, "title": "P1", "state": "open", "body": "A"}],
                            )
                        return httpx.Response(
                            200, json=[{"number": 2, "title": "P2", "state": "open", "body": "B"}]
                        )
                    return httpx.Response(200, json=[])

                async with MemoHubConnectorClient(
                    ConnectorConnectionConfig(), transport=httpx.MockTransport(_mh_stub)
                ) as mh_client:
                    async with GitHubSyncConnector(
                        mh_client,
                        GitHubSyncConfig(
                            owner="corp",
                            repo_name="svc",
                            space_id=space_id,
                            credential_ref=f"env:{env_key}",
                            api_base_url="https://git.example.com/api/v3/",
                            include_prs=False,
                            include_docs=False,
                        ),
                        upstream_transport=httpx.MockTransport(_ghe_handler),
                    ) as page_conn:
                        r_p = await page_conn.sync_once()
                        if r_p.ingested != 2 or r_p.errors:
                            failures.append(f"Step {step_idx} GHE multi-page sync failed: {r_p}")

                    async with GitHubSyncConnector(
                        mh_client,
                        GitHubSyncConfig(
                            owner="corp",
                            repo_name="svc",
                            space_id=space_id,
                            credential_ref=f"env:{env_key}",
                            include_prs=False,
                            include_docs=False,
                        ),
                        upstream_transport=httpx.MockTransport(
                            lambda _r: httpx.Response(500, text=f"Upstream failed for {gh_token}")
                        ),
                    ) as err_conn:
                        r_e = await err_conn.sync_once()
                        if (
                            not r_e.errors
                            or gh_token in r_e.errors[0]
                            or "[REDACTED]" not in r_e.errors[0]
                        ):
                            failures.append(f"Step {step_idx} GH error did not redact token")
                            acl_leaks += 1
                observations.append(
                    "github_connector_sync(pagination_redaction) pages=2 redacted=True OK"
                )
                return acl_leaks, erasure_residue
        finally:
            if prev_val is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = prev_val

        failures.append(f"Step {step_idx} unsupported github mode {mode!r}")
        return acl_leaks, erasure_residue

    if action == "feishu_connector_sync":
        from memohub.connectors import (
            ConnectorConnectionConfig,
            ConnectorHttpError,
            FeishuSyncConfig,
            FeishuSyncConnector,
            MemoHubConnectorClient,
        )

        mode = str(step.get("mode", "lifecycle"))
        id_env, sec_env = "MEMOHUB_EVAL_FS_ID", "MEMOHUB_EVAL_FS_SECRET"
        app_id, app_secret = "cli_eval_fs_id_123", "fs_eval_secret_never_persist_8899"
        prev_id, prev_sec = os.environ.get(id_env), os.environ.get(sec_env)
        os.environ[id_env] = app_id
        os.environ[sec_env] = app_secret
        try:
            if mode == "lifecycle":
                fs_state: dict[str, Any] = {
                    "drive": [
                        {"token": "doxcnDr1", "name": "研发规范文档", "type": "docx"},
                        {"token": "shtcnSkip", "name": "Sheet", "type": "sheet"},
                    ],
                    "wiki_root": [
                        {
                            "node_token": "wikcnR1",
                            "obj_token": "doxcnWk1",
                            "obj_type": "docx",
                            "title": "知识库首页",
                            "has_child": True,
                        },
                        {
                            "node_token": "wikcnBit",
                            "obj_token": "bascn1",
                            "obj_type": "bitable",
                            "title": "Ignore",
                            "has_child": False,
                        },
                    ],
                    "wiki_child": [
                        {
                            "node_token": "wikcnC1",
                            "obj_token": "doxcnWk2",
                            "obj_type": "doc",
                            "title": "发版清单",
                            "has_child": False,
                        }
                    ],
                    "docs": {
                        "doxcnDr1": "FS_DRIVE_OLD_601: 所有 PR 必须通过门禁。",
                        "doxcnWk1": "FS_WIKI_ROOT_602: 团队手册。",
                        "doxcnWk2": "FS_WIKI_CHILD_603: 零残留核验。",
                    },
                }

                def _fs_handler(request: httpx.Request) -> httpx.Response:
                    path = unquote(request.url.path)
                    qs = parse_qs(request.url.query.decode("utf-8"))
                    if path == "/open-apis/auth/v3/tenant_access_token/internal":
                        return httpx.Response(
                            200,
                            json={"code": 0, "tenant_access_token": "t-eval-tok-1", "expire": 7200},
                        )
                    if path == "/open-apis/drive/v1/files":
                        return httpx.Response(
                            200,
                            json={
                                "code": 0,
                                "data": {"files": list(fs_state["drive"]), "has_more": False},
                            },
                        )
                    if path == "/open-apis/wiki/v2/spaces/739001122/nodes":
                        parent = qs.get("parent_node_token", [None])[0]
                        items = fs_state["wiki_root"] if parent is None else fs_state["wiki_child"]
                        return httpx.Response(
                            200, json={"code": 0, "data": {"items": list(items), "has_more": False}}
                        )
                    if path.startswith("/open-apis/docx/v1/documents/") and path.endswith(
                        "/raw_content"
                    ):
                        doc_id = path[len("/open-apis/docx/v1/documents/") : -len("/raw_content")]
                        txt = fs_state["docs"].get(doc_id)
                        if txt is None:
                            return httpx.Response(404)
                        return httpx.Response(200, json={"code": 0, "data": {"content": txt}})
                    return httpx.Response(404)

                async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                    async with MemoHubConnectorClient(
                        ConnectorConnectionConfig(
                            base_url="http://memohub.local",
                            api_key=engine.cfg.api_key,
                            tenant_id=ctx.tenant_id,
                            user_id=ctx.user_id,
                            roles=tuple(ctx.roles or ["owner"]),
                        ),
                        transport=httpx.ASGITransport(app=core_app),
                    ) as mh_client:
                        cfg = FeishuSyncConfig(
                            space_id=space_id,
                            visibility=Visibility.PRIVATE,
                            folder_token="fldcnRoot",
                            wiki_space_id="739001122",
                            app_id_ref=f"env:{id_env}",
                            app_secret_ref=f"env:{sec_env}",
                        )
                        async with FeishuSyncConnector(
                            mh_client, cfg, upstream_transport=httpx.MockTransport(_fs_handler)
                        ) as conn:
                            r1 = await conn.sync_once()
                            if r1.ingested != 3 or r1.errors:
                                failures.append(f"Step {step_idx} Feishu run1 failed: {r1}")
                            if repo._conn is not None:
                                row = repo._conn.execute(
                                    "SELECT config_json FROM sync_connectors WHERE id = ?",
                                    (r1.connector_id,),
                                ).fetchone()
                                if row is None or app_secret in str(row[0]):
                                    failures.append(f"Step {step_idx} Feishu leaked secret to DB")
                                    acl_leaks += 1
                            r2 = await conn.sync_once()
                            if r2.skipped != 3:
                                failures.append(f"Step {step_idx} Feishu run2 skip failed: {r2}")
                            fs_state["docs"]["doxcnDr1"] = "FS_DRIVE_NEW_604: 已升级 v1.2 门禁。"
                            r3 = await conn.sync_once()
                            if r3.updated != 1 or r3.skipped != 2:
                                failures.append(f"Step {step_idx} Feishu edit run3 failed: {r3}")
                            fs_state["wiki_child"] = []
                            r4 = await conn.sync_once()
                            if r4.tombstoned != 1:
                                failures.append(f"Step {step_idx} Feishu tombstone failed: {r4}")
                observations.append(
                    "feishu_connector_sync(lifecycle) init=3 skip=3 upd=1 tomb=1 OK"
                )
                return acl_leaks, erasure_residue

            if mode == "refresh_and_pagination_guard":
                auth_calls = 0
                drive_calls = 0
                tombstones: list[Any] = []

                def _fs_refresh(request: httpx.Request) -> httpx.Response:
                    nonlocal auth_calls, drive_calls
                    path = request.url.path
                    if path == "/open-apis/auth/v3/tenant_access_token/internal":
                        auth_calls += 1
                        return httpx.Response(
                            200,
                            json={
                                "code": 0,
                                "tenant_access_token": f"t-tok-{auth_calls}",
                                "expire": 7200,
                            },
                        )
                    auth_hdr = request.headers.get("Authorization", "")
                    if path == "/open-apis/drive/v1/files":
                        drive_calls += 1
                        if drive_calls == 1:
                            return httpx.Response(200, json={"code": 99991663, "msg": "expired"})
                        return httpx.Response(
                            200,
                            json={
                                "code": 0,
                                "data": {
                                    "files": [
                                        {"token": "doxcnLive1", "name": "Live", "type": "docx"}
                                    ],
                                    "has_more": True,
                                    "next_page_token": "",
                                },
                            },
                        )
                    if path == "/open-apis/docx/v1/documents/doxcnLive1/raw_content":
                        if auth_hdr == "Bearer t-tok-2":
                            return httpx.Response(401, json={"code": 99991661, "msg": "unauth"})
                        return httpx.Response(
                            200, json={"code": 0, "data": {"content": "Refreshed"}}
                        )
                    return httpx.Response(404)

                def _mh_guard(request: httpx.Request) -> httpx.Response:
                    p = request.url.path
                    if request.method == "POST" and p.endswith("/connectors"):
                        return httpx.Response(200, json={"id": "conn_fs_guard"})
                    if request.method == "GET" and p.endswith("/cursors"):
                        return httpx.Response(
                            200,
                            json={
                                "cursors": [
                                    {
                                        "external_id": "feishu:doc:doxcnPage2",
                                        "status": "active",
                                        "content_sha256": "a" * 64,
                                    }
                                ]
                            },
                        )
                    if request.method == "POST" and p.endswith("/retain"):
                        return httpx.Response(200, json={"resource_id": "r1", "source_id": "s1"})
                    if request.method == "PUT" and p.endswith("/cursors"):
                        return httpx.Response(200, json={"id": "cur_1"})
                    if request.method == "POST" and p.endswith(":tombstone"):
                        tombstones.append(json.loads(request.content))
                        return httpx.Response(200, json={"tombstoned_cursors": 1})
                    return httpx.Response(404)

                async with MemoHubConnectorClient(
                    ConnectorConnectionConfig(), transport=httpx.MockTransport(_mh_guard)
                ) as mh_client:
                    async with FeishuSyncConnector(
                        mh_client,
                        FeishuSyncConfig(
                            space_id=space_id,
                            folder_token="fldcnGuard",
                            app_id_ref=f"env:{id_env}",
                            app_secret_ref=f"env:{sec_env}",
                        ),
                        upstream_transport=httpx.MockTransport(_fs_refresh),
                    ) as fs_conn:
                        rep = await fs_conn.sync_once()
                        if (
                            auth_calls != 3
                            or rep.ingested != 1
                            or rep.tombstoned != 0
                            or tombstones
                        ):
                            failures.append(
                                f"Step {step_idx} Feishu refresh/guard failed: "
                                f"auth={auth_calls} rep={rep} tomb={tombstones}"
                            )
                observations.append(
                    "feishu_connector_sync(refresh_and_pagination_guard) auth_calls=3 tomb=0 OK"
                )
                return acl_leaks, erasure_residue

            if mode == "redaction":
                async with MemoHubConnectorClient(
                    ConnectorConnectionConfig(),
                    transport=httpx.MockTransport(
                        lambda _r: httpx.Response(200, json={"id": "c1"})
                    ),
                ) as mh_client:
                    async with FeishuSyncConnector(
                        mh_client,
                        FeishuSyncConfig(
                            space_id=space_id,
                            folder_token="fldcn1",
                            app_id_ref=f"env:{id_env}",
                            app_secret_ref=f"env:{sec_env}",
                        ),
                        upstream_transport=httpx.MockTransport(
                            lambda _r: httpx.Response(
                                401, text=f"Invalid {app_id} secret {app_secret}"
                            )
                        ),
                    ) as fs_conn:
                        try:
                            await fs_conn.sync_once()
                            failures.append(f"Step {step_idx} expected ConnectorHttpError")
                        except ConnectorHttpError as exc:
                            msg = str(exc)
                            if app_id in msg or app_secret in msg or "[REDACTED]" not in msg:
                                failures.append(f"Step {step_idx} Feishu error leaked credentials")
                                acl_leaks += 1
                observations.append("feishu_connector_sync(redaction) credentials redacted OK")
                return acl_leaks, erasure_residue
        finally:
            if prev_id is None:
                os.environ.pop(id_env, None)
            else:
                os.environ[id_env] = prev_id
            if prev_sec is None:
                os.environ.pop(sec_env, None)
            else:
                os.environ[sec_env] = prev_sec

        failures.append(f"Step {step_idx} unsupported feishu mode {mode!r}")
        return acl_leaks, erasure_residue

    if action == "mcp_v12_tools_check":
        from memohub.mcp_server.server import (
            McpServerConfig,
            build_streamable_http_app,
            create_mcp_server,
        )

        mode = str(step.get("mode", "tools_15_and_attachment_acl"))

        if mode == "tools_15_and_attachment_acl":
            multimodal_state["vlm_text"] = "MCP_TEAM_DIAGRAM: MemoHub v1.2 multimodal pipeline."
            await repo.ensure_space(
                ctx,
                SpaceRecord(
                    id=space_id,
                    tenant_id=ctx.tenant_id,
                    kind=SpaceKind.TEAM,
                    owner_id=ctx.user_id,
                    default_visibility=Visibility.TEAM,
                ),
            )
            await engine.grant_acl(
                ctx,
                space_id,
                AclGrantRequest(
                    principal_id="bob",
                    permission=AclPermission.READ,
                    resource_uri_prefix="mem://",
                ),
            )
            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                alice_hdr = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://memohub.local"
                ) as core_c:
                    up_team = await core_c.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                        headers=alice_hdr,
                        files={"file": ("arch.png", _EVAL_VALID_PNG, "image/png")},
                        data={"visibility": "team", "parse_mode": "sync"},
                    )
                    up_priv = await core_c.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                        headers=alice_hdr,
                        files={
                            "file": (
                                "secret.md",
                                b"# Secret\nALICE_PRIVATE_ONLY\n",
                                "text/markdown",
                            )
                        },
                        data={"visibility": "private", "parse_mode": "sync"},
                    )
                    team_att_id = up_team.json()["attachment"]["id"]
                    priv_att_id = up_priv.json()["attachment"]["id"]

                def _mk_mcp(user_id: str, roles: str) -> Any:
                    cfg = McpServerConfig(
                        base_url="http://memohub.local",
                        api_key=engine.cfg.api_key,
                        tenant_id=ctx.tenant_id,
                        default_space=space_id,
                        default_user=user_id,
                        agent_id="claude",
                    )
                    return create_mcp_server(
                        cfg,
                        client_factory=lambda t: httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=core_app),
                            headers={"X-Roles": roles},
                            timeout=t,
                        ),
                    )

                async with _open_eval_mcp_client(_mk_mcp(ctx.user_id, "owner,admin")) as sess:
                    listed = await sess.list_tools()
                    names = {t.name for t in listed.tools}
                    if len(names) != 15 or names != _EXPECTED_15_MCP_TOOLS:
                        failures.append(
                            f"Step {step_idx} MCP tools={sorted(names)}, expected 15 v1.2 tools"
                        )
                    for tier_name, expected_sub in (
                        ("L0", "arch.png"),
                        ("L1", "image/png"),
                        ("L2", "MCP_TEAM_DIAGRAM"),
                    ):
                        res = await sess.call_tool(
                            "memory_read_attachment",
                            {
                                "attachment_id": team_att_id,
                                "tier": tier_name,
                                "include_uri_view": True,
                            },
                        )
                        if res.is_error:
                            failures.append(
                                f"Step {step_idx} memory_read_attachment({tier_name}) errored"
                            )
                        else:
                            payload = json.loads(res.content[0].text)
                            if expected_sub not in str(payload.get("uri_view", "")):
                                failures.append(
                                    f"Step {step_idx} MCP {tier_name} uri_view missing "
                                    f"{expected_sub!r}"
                                )

                # Bob cannot read Alice's PRIVATE attachment via MCP
                async with _open_eval_mcp_client(_mk_mcp("bob", "member")) as bob_sess:
                    r_bob = await bob_sess.call_tool(
                        "memory_read_attachment",
                        {"attachment_id": priv_att_id, "tier": "L2", "include_uri_view": True},
                    )
                    if not r_bob.is_error:
                        failures.append(
                            f"Step {step_idx} Bob read Alice PRIVATE attachment via MCP!"
                        )
                        acl_leaks += 1
            observations.append(
                "mcp_v12_tools_check(tools_15_and_attachment_acl) 15_tools=OK L0/L1/L2=OK acl=0"
            )
            return acl_leaks, erasure_residue

        if mode == "connector_status_and_redaction":
            secret_key = "mcp_eval_secret_never_echo_7788"
            captured: list[tuple[str, dict[str, str]]] = []

            def _mock_handler(request: httpx.Request) -> httpx.Response:
                captured.append((request.url.path, dict(request.url.params)))
                if request.url.path == "/v1/attachments/att_err":
                    return httpx.Response(500, json={"detail": f"Err with {secret_key}"})
                if request.url.path == "/v1/connectors/conn_1":
                    return httpx.Response(
                        200,
                        json={
                            "id": "conn_1",
                            "name": "gh-main",
                            "kind": "github",
                            "status": "active",
                            "credential_ref": "env:GITHUB_TOKEN",
                            "cursor_count": 2,
                        },
                    )
                if request.url.path == "/v1/connectors/conn_1/cursors":
                    return httpx.Response(
                        200,
                        json={
                            "connector_id": "conn_1",
                            "cursors": [
                                {"external_id": "github:issue:1", "status": "active"},
                                {"external_id": "github:issue:2", "status": "active"},
                            ],
                        },
                    )
                if request.url.path == f"/v1/spaces/{space_id}/connectors":
                    return httpx.Response(
                        200,
                        json={
                            "space_id": space_id,
                            "connectors": [
                                {"id": "c1", "kind": "github", "status": "active"},
                                {"id": "c2", "kind": "github", "status": "paused"},
                            ],
                            "total": 2,
                        },
                    )
                return httpx.Response(200, json={"ok": True})

            srv = create_mcp_server(
                McpServerConfig(
                    base_url="http://memohub.test",
                    api_key=secret_key,
                    tenant_id=ctx.tenant_id,
                    default_space=space_id,
                    default_user=ctx.user_id,
                ),
                client_factory=lambda t: httpx.AsyncClient(
                    transport=httpx.MockTransport(_mock_handler), timeout=t
                ),
            )
            async with _open_eval_mcp_client(srv) as sess:
                err_res = await sess.call_tool(
                    "memory_read_attachment", {"attachment_id": "att_err"}
                )
                if (
                    not err_res.is_error
                    or secret_key in err_res.content[0].text
                    or "[REDACTED]" not in err_res.content[0].text
                ):
                    failures.append(f"Step {step_idx} MCP error leaked Bearer secret")
                    acl_leaks += 1

                with_cur = json.loads(
                    (
                        await sess.call_tool(
                            "memory_connector_status",
                            {
                                "connector_id": "conn_1",
                                "include_cursors": True,
                                "cursor_status": "active",
                            },
                        )
                    ).content[0].text
                )
                if len(with_cur.get("cursors", [])) != 2:
                    failures.append(f"Step {step_idx} cursor ledger count mismatch: {with_cur}")

                no_cur = json.loads(
                    (
                        await sess.call_tool(
                            "memory_connector_status",
                            {"connector_id": "conn_1", "include_cursors": False},
                        )
                    ).content[0].text
                )
                if "cursors" in no_cur or no_cur["connector"]["id"] != "conn_1":
                    failures.append(f"Step {step_idx} include_cursors=False mismatch: {no_cur}")

                paused = json.loads(
                    (
                        await sess.call_tool(
                            "memory_connector_status",
                            {"kind": "github", "status": "paused"},
                        )
                    ).content[0].text
                )
                if [c["id"] for c in paused.get("connectors", [])] != ["c2"]:
                    failures.append(f"Step {step_idx} status=paused filter mismatch: {paused}")
            observations.append(
                "mcp_v12_tools_check(connector_status_and_redaction) cursors=2 filter=OK redact=OK"
            )
            return acl_leaks, erasure_residue

        if mode == "path_injection_and_tier_guard":
            backend_called = False

            def _fail_if_called(_req: httpx.Request) -> httpx.Response:
                nonlocal backend_called
                backend_called = True
                return httpx.Response(500)

            srv = create_mcp_server(
                McpServerConfig(base_url="http://memohub.test", default_space=space_id),
                client_factory=lambda t: httpx.AsyncClient(
                    transport=httpx.MockTransport(_fail_if_called), timeout=t
                ),
            )
            async with _open_eval_mcp_client(srv) as sess:
                for bad_tier in ("L9", ""):
                    res = await sess.call_tool(
                        "memory_read_attachment",
                        {"attachment_id": "att_1", "tier": bad_tier, "include_uri_view": True},
                    )
                    if not res.is_error or "L0, L1, L2" not in res.content[0].text:
                        failures.append(f"Step {step_idx} invalid tier {bad_tier!r} not rejected")
                for bad_att in ("att_1/content", "..", ".", "att_1\\x", "att_1?x=1", "att_1#frag"):
                    res = await sess.call_tool(
                        "memory_read_attachment", {"attachment_id": bad_att}
                    )
                    if not res.is_error:
                        failures.append(f"Step {step_idx} bad attachment_id {bad_att!r} accepted")
                for bad_conn in ("conn_1/cursors", "..", ".", "conn_1\\x", "conn_1?a=1"):
                    res = await sess.call_tool(
                        "memory_connector_status",
                        {"connector_id": bad_conn, "include_cursors": False},
                    )
                    if not res.is_error:
                        failures.append(f"Step {step_idx} bad connector_id {bad_conn!r} accepted")
            if backend_called:
                failures.append(f"Step {step_idx} invalid MCP args still triggered backend HTTP!")
            observations.append(
                "mcp_v12_tools_check(path_injection_and_tier_guard) 0_backend_calls=OK"
            )
            return acl_leaks, erasure_residue

        if mode == "space_mount_scoped_key":
            space_alpha, space_beta = "team:alpha", "team:beta"
            for sp in (space_alpha, space_beta):
                await repo.ensure_space(
                    ctx,
                    SpaceRecord(
                        id=sp,
                        tenant_id=ctx.tenant_id,
                        kind=SpaceKind.TEAM,
                        owner_id=ctx.user_id,
                        default_visibility=Visibility.TEAM,
                    ),
                )
            att_a = await engine.ingest_attachment(
                ctx,
                space_alpha,
                filename="alpha.md",
                content=b"# Alpha\nAlpha doc",
                declared_media_type="text/markdown",
                visibility=Visibility.TEAM,
            )
            att_b = await engine.ingest_attachment(
                ctx,
                space_beta,
                filename="beta.md",
                content=b"# Beta\nBeta secret doc",
                declared_media_type="text/markdown",
                visibility=Visibility.TEAM,
            )
            scoped_alpha = await engine.create_scoped_api_key(
                ctx,
                space_alpha,
                ScopedApiKeyCreateRequest(name="alpha-mcp", permissions=["read"]),
            )
            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                core_hdrs = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://memohub.local"
                ) as core_c:
                    conn_a = (
                        await core_c.post(
                            f"/v1/spaces/{quote(space_alpha, safe='')}/connectors",
                            headers=core_hdrs,
                            json={"kind": "watch", "name": "a-conn", "visibility": "team"},
                        )
                    ).json()["id"]
                    conn_b = (
                        await core_c.post(
                            f"/v1/spaces/{quote(space_beta, safe='')}/connectors",
                            headers=core_hdrs,
                            json={"kind": "watch", "name": "b-conn", "visibility": "team"},
                        )
                    ).json()["id"]

                mcp_app = build_streamable_http_app(
                    McpServerConfig(
                        base_url="http://memohub.local",
                        tenant_id=ctx.tenant_id,
                        default_space=space_alpha,
                        default_user=ctx.user_id,
                        agent_id="claude",
                    ),
                    client_factory=lambda t: httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=core_app),
                        headers={"X-Roles": "owner,admin"},
                        timeout=t,
                    ),
                )
                async with mcp_app.router.lifespan_context(mcp_app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=mcp_app),
                        base_url="http://127.0.0.1:8766",
                    ) as client:
                        hdrs = {
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {scoped_alpha.api_key}",
                        }
                        r_wrong = await client.post(
                            "/mcp/team%3Abeta",
                            headers=hdrs,
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        )
                        if r_wrong.status_code != 403:
                            failures.append(
                                f"Step {step_idx} wrong /mcp/team:beta mount HTTP "
                                f"{r_wrong.status_code}, expected 403"
                            )
                            acl_leaks += 1
                        r_list = await client.post(
                            "/mcp/team%3Aalpha",
                            headers=hdrs,
                            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        )
                        listed_names = {t["name"] for t in r_list.json()["result"]["tools"]}
                        if listed_names != _EXPECTED_15_MCP_TOOLS:
                            failures.append(
                                f"Step {step_idx} /mcp/team:alpha tools mismatch: "
                                f"{len(listed_names)}"
                            )
                        r_att_a = await client.post(
                            "/mcp/team%3Aalpha",
                            headers=hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {"name": "memory_read_attachment", "arguments": {}},
                            },
                        )
                        att_a_data = json.loads(r_att_a.json()["result"]["content"][0]["text"])
                        if [a["id"] for a in att_a_data.get("attachments", [])] != [
                            att_a.attachment.id
                        ]:
                            failures.append(f"Step {step_idx} scoped attachment list mismatch")

                        r_att_b = await client.post(
                            "/mcp/team%3Aalpha",
                            headers=hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 4,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_read_attachment",
                                    "arguments": {"attachment_id": att_b.attachment.id},
                                },
                            },
                        )
                        if (
                            not r_att_b.json()["result"].get("isError")
                            or scoped_alpha.api_key in r_att_b.text
                        ):
                            failures.append(f"Step {step_idx} cross-space MCP attachment leaked!")
                            acl_leaks += 1

                        r_conn_a = await client.post(
                            "/mcp/team%3Aalpha",
                            headers=hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 5,
                                "method": "tools/call",
                                "params": {"name": "memory_connector_status", "arguments": {}},
                            },
                        )
                        conn_a_data = json.loads(r_conn_a.json()["result"]["content"][0]["text"])
                        if [c["id"] for c in conn_a_data.get("connectors", [])] != [conn_a]:
                            failures.append(f"Step {step_idx} scoped connector list mismatch")

                        r_conn_b = await client.post(
                            "/mcp/team%3Aalpha",
                            headers=hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 6,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_connector_status",
                                    "arguments": {"connector_id": conn_b},
                                },
                            },
                        )
                        if (
                            not r_conn_b.json()["result"].get("isError")
                            or scoped_alpha.api_key in r_conn_b.text
                        ):
                            failures.append(f"Step {step_idx} cross-space MCP connector leaked!")
                            acl_leaks += 1
            observations.append(
                "mcp_v12_tools_check(space_mount_scoped_key) beta=403 alpha=15_tools isolated=OK"
            )
            return acl_leaks, erasure_residue

        failures.append(f"Step {step_idx} unsupported mcp_v12 mode {mode!r}")
        return acl_leaks, erasure_residue

    if action == "console_v12_check":
        mode = str(step.get("mode", "static_security_and_openapi"))
        if mode == "static_security_and_openapi":
            static_dir = _REPO_ROOT / "src" / "memohub" / "console" / "static"
            openapi_path = _REPO_ROOT / "docs" / "openapi.json"
            html_text = (static_dir / "index.html").read_text(encoding="utf-8")
            css_text = (static_dir / "console.css").read_text(encoding="utf-8")
            js_text = (static_dir / "console.js").read_text(encoding="utf-8")
            openapi_paths = set(
                json.loads(openapi_path.read_text(encoding="utf-8"))["paths"].keys()
            )

            for marker in (
                'id="panel-attachments"',
                'id="panel-connectors"',
                'data-tab="attachments"',
                'data-tab="connectors"',
            ):
                if marker not in html_text:
                    failures.append(f"Step {step_idx} console HTML missing {marker}")

            referenced_v1 = set(re.findall(r'"(/v1/[^"]+)"', js_text))
            missing_openapi = referenced_v1 - openapi_paths
            if missing_openapi:
                failures.append(
                    f"Step {step_idx} console.js unknown OpenAPI paths: {missing_openapi}"
                )
            if not _EXPECTED_V12_CONSOLE_ROUTES.issubset(referenced_v1):
                failures.append(
                    f"Step {step_idx} console.js missing v1.2 routes: "
                    f"{_EXPECTED_V12_CONSOLE_ROUTES - referenced_v1}"
                )

            html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
            js_ids = set(re.findall(r'\bbyId\("([^"]+)"\)', js_text))
            if js_ids - html_ids:
                failures.append(f"Step {step_idx} console.js missing DOM IDs: {js_ids - html_ids}")

            for asset_name, txt in (
                ("index.html", html_text),
                ("console.css", css_text),
                ("console.js", js_text),
            ):
                if re.search(r"https?://", txt, flags=re.IGNORECASE):
                    failures.append(f"Step {step_idx} external URL found in {asset_name}")
            if re.search(r"\son[a-z]+\s*=", html_text, flags=re.IGNORECASE):
                failures.append(f"Step {step_idx} inline event handler found in index.html")
            for forbidden in (
                r"\.innerHTML\b",
                r"\.outerHTML\b",
                r"\binsertAdjacentHTML\b",
                r"\bdocument\.write\b",
                r"\beval\s*\(",
                r"\bnew\s+Function\b",
                r"\blocalStorage\b",
            ):
                if re.search(forbidden, js_text):
                    failures.append(f"Step {step_idx} forbidden JS sink {forbidden}")
            for req_js in (
                "SAFE_RASTER_IMAGE_MIMES",
                '"image/png"',
                '"image/jpeg"',
                '"image/webp"',
                "attachmentPreviewSeq",
                "connectorCursorSeq",
                "new FileReader()",
                "new FormData()",
            ):
                if req_js not in js_text:
                    failures.append(f"Step {step_idx} console.js missing guard {req_js!r}")
            if "image/svg+xml" in js_text:
                failures.append(f"Step {step_idx} console.js must not allow image/svg+xml preview")
            observations.append(
                "console_v12_check(static_security_and_openapi) zero_cdn=OK zero_xss=OK openapi=OK"
            )
            return acl_leaks, erasure_residue

        if mode == "live_asgi_lifecycle":
            multimodal_state["vlm_text"] = "CONSOLE_BOARD_OK: MemoHub v1.2 panel 7 preview."
            hdrs = _ctx_http_headers(ctx, bearer=engine.cfg.api_key or None)
            async with _mounted_core_app(engine, use_real_auth=True) as core_app:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://memohub.local"
                ) as client:
                    page = await client.get("/console")
                    embed = await client.get("/console?embed=1&theme=dark")
                    page_csp = page.headers.get("content-security-policy", "")
                    if (
                        page.status_code != 200
                        or "img-src 'self' data:" not in page_csp
                        or 'id="panel-attachments"' not in page.text
                        or 'id="panel-connectors"' not in page.text
                    ):
                        failures.append(f"Step {step_idx} /console CSP or Panel 7-8 check failed")
                    if (
                        embed.status_code != 200
                        or "frame-ancestors 'self'"
                        not in embed.headers.get("content-security-policy", "")
                    ):
                        failures.append(f"Step {step_idx} /console?embed=1 CSP check failed")

                    r_svg = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                        headers=hdrs,
                        files={"file": ("xss.svg", _EVAL_XSS_SVG, "image/svg+xml")},
                        data={"visibility": "private", "parse_mode": "sync"},
                    )
                    if r_svg.status_code != 422:
                        failures.append(
                            f"Step {step_idx} SVG upload HTTP {r_svg.status_code}, expected 422"
                        )

                    r_up = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/attachments",
                        headers=hdrs,
                        files={"file": ("board.png", _EVAL_VALID_PNG, "image/png")},
                        data={"visibility": "private", "parse_mode": "sync"},
                    )
                    att_id = r_up.json()["attachment"]["id"]
                    r_raw = await client.get(f"/v1/attachments/{att_id}/content", headers=hdrs)
                    r_rep = await client.post(
                        f"/v1/attachments/{att_id}:reparse",
                        headers=hdrs,
                        json={"parse_mode": "sync"},
                    )
                    r_del_a = await client.delete(f"/v1/attachments/{att_id}", headers=hdrs)
                    if (
                        r_raw.status_code != 200
                        or r_raw.content != _EVAL_VALID_PNG
                        or r_raw.headers.get("x-content-type-options") != "nosniff"
                        or r_rep.status_code != 200
                        or r_del_a.status_code != 200
                    ):
                        failures.append(f"Step {step_idx} Panel 7 ASGI lifecycle failed")

                    r_c = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/connectors",
                        headers=hdrs,
                        json={
                            "kind": "github",
                            "name": "console-gh",
                            "visibility": "private",
                            "credential_ref": "env:GITHUB_TOKEN",
                        },
                    )
                    conn_id = r_c.json()["id"]
                    r_ret = await client.post(
                        f"/v1/spaces/{quote(space_id, safe='')}/retain",
                        headers=hdrs,
                        json={
                            "content": "# Runbook\nConsole panel 8 tombstone test.",
                            "visibility": "private",
                            "task_type": "rag_only",
                        },
                    )
                    res_id = r_ret.json()["resource_id"]
                    await client.put(
                        f"/v1/connectors/{conn_id}/cursors",
                        headers=hdrs,
                        json={
                            "external_id": "github:doc:runbook.md",
                            "content_sha256": "b" * 64,
                            "resource_id": res_id,
                        },
                    )
                    r_tb = await client.post(
                        f"/v1/connectors/{conn_id}:tombstone",
                        headers=hdrs,
                        json={"external_ids": ["github:doc:runbook.md"], "reason": "console_eval"},
                    )
                    r_dc = await client.delete(f"/v1/connectors/{conn_id}", headers=hdrs)
                    if (
                        r_tb.status_code != 200
                        or r_tb.json().get("deleted_resources") != 1
                        or r_dc.status_code != 200
                    ):
                        failures.append(f"Step {step_idx} Panel 8 ASGI lifecycle failed")
            observations.append(
                "console_v12_check(live_asgi_lifecycle) csp=OK svg=422 panel7=OK panel8=OK"
            )
            return acl_leaks, erasure_residue

        failures.append(f"Step {step_idx} unsupported console_v12 mode {mode!r}")
        return acl_leaks, erasure_residue

    if action == "cli_sync_and_doctor_check":
        from memohub.cli import build_parser, collect_doctor_report
        from memohub.cli import main as cli_main

        mode = str(step.get("mode", "sync_cli"))
        if mode == "sync_cli":
            parser = build_parser()
            p_sync = parser.parse_args(
                [
                    "sync",
                    "--provider",
                    "github",
                    "--owner",
                    "acme",
                    "--repo",
                    "memohub",
                    "--space",
                    "team:eng",
                    "--token-env",
                    "env:MY_GH_TOKEN",
                    "--no-include-prs",
                    "--json",
                ]
            )
            p_watch = parser.parse_args(["watch", "./docs", "--space", "team:eng", "--once"])
            p_git = parser.parse_args(
                ["ingest-git", ".", "--space", "team:eng", "--max-commits", "10"]
            )
            if (
                p_sync.command != "sync"
                or p_sync.include_prs is not False
                or p_watch.command != "watch"
                or p_git.command != "ingest-git"
            ):
                failures.append(f"Step {step_idx} CLI subcommand parse mismatch")

            def _run_cli_captured(cli_argv: list[str]) -> tuple[int, str, str]:
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    code = cli_main(cli_argv)
                return code, out_buf.getvalue(), err_buf.getvalue()

            raw_secret = "ghp_cliEvalPlaintextSecretNeverEcho999"
            missing_env = "MEMOHUB_EVAL_DEFINITELY_MISSING_TOK"
            prev_missing = os.environ.pop(missing_env, None)
            try:
                for label, argv, exp_sub in (
                    ("missing_owner", ["sync", "--provider", "github"], "--owner"),
                    (
                        "plaintext_token",
                        [
                            "sync",
                            "--provider",
                            "github",
                            "--owner",
                            "acme",
                            "--repo",
                            "memohub",
                            "--token-env",
                            raw_secret,
                        ],
                        "env:<ENV_VAR_NAME>",
                    ),
                    (
                        "missing_env",
                        [
                            "sync",
                            "--provider",
                            "github",
                            "--owner",
                            "acme",
                            "--repo",
                            "memohub",
                            "--token-env",
                            f"env:{missing_env}",
                        ],
                        missing_env,
                    ),
                    ("feishu_missing_target", ["sync", "--provider", "feishu"], "folder_token"),
                    (
                        "bad_max_items",
                        [
                            "sync",
                            "--provider",
                            "github",
                            "--owner",
                            "acme",
                            "--repo",
                            "memohub",
                            "--max-items",
                            "0",
                        ],
                        "max-items",
                    ),
                ):
                    rc, out_text, err_text = await asyncio.to_thread(_run_cli_captured, argv)
                    if rc != 2 or exp_sub not in err_text:
                        failures.append(
                            f"Step {step_idx} CLI {label} rc={rc} err={err_text[:120]}"
                        )
                    if raw_secret in err_text or raw_secret in out_text:
                        failures.append(f"Step {step_idx} CLI echoed raw plaintext token!")
                        acl_leaks += 1
            finally:
                if prev_missing is not None:
                    os.environ[missing_env] = prev_missing
            observations.append(
                "cli_sync_and_doctor_check(sync_cli) parser=OK validations=5 zero_secret_echo=OK"
            )
            return acl_leaks, erasure_residue

        if mode == "doctor_multimodal":
            s_vlm = "sk-eval-vlm-secret-999"
            s_mineru = "mineru-eval-jwt-888"
            s_asr = "asr-eval-token-777"
            doc_cfg = Settings(
                _env_file=None,
                vlm_base_url="https://vlm.example.test/v1",
                vlm_api_key=s_vlm,
                vlm_model="qwen-vl-max-latest",
                mineru_mode="cloud_v4",
                mineru_base_url="https://mineru.example.test/api/v4",
                mineru_api_key=s_mineru,
                asr_mode="openai",
                asr_base_url="https://asr.example.test/v1",
                asr_api_key=s_asr,
                asr_model="whisper-1",
            )
            rep = collect_doctor_report(doc_cfg)
            if not (
                rep.get("vlm_configured") is True
                and rep.get("mineru_configured") is True
                and rep.get("mineru_mode") == "cloud_v4"
                and rep.get("asr_configured") is True
                and rep.get("asr_mode") == "openai"
                and isinstance(rep.get("ffmpeg_available"), bool)
                and int(rep.get("attachment_max_bytes", 0)) > 0
            ):
                failures.append(f"Step {step_idx} doctor multimodal flags incomplete: {rep}")
            serialized = json.dumps(rep, ensure_ascii=False)
            for secret_val in (s_vlm, s_mineru, s_asr):
                if secret_val in serialized:
                    failures.append(f"Step {step_idx} doctor leaked plaintext parser secret!")
                    acl_leaks += 1
            observations.append(
                "cli_sync_and_doctor_check(doctor_multimodal) flags=OK zero_secret_leak=OK"
            )
            return acl_leaks, erasure_residue

        failures.append(f"Step {step_idx} unsupported cli_sync_and_doctor mode {mode!r}")
        return acl_leaks, erasure_residue

    failures.append(f"Step {step_idx}: unsupported v12 action {action!r}")
    return acl_leaks, erasure_residue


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
    case_mode: Literal["personal", "team"] = (
        "team" if str(case.get("mode", "personal")) == "team" else "personal"
    )
    case_api_key = str(case.get("api_key", ""))
    block_pi = bool(case.get("block_prompt_injection", True))
    enable_md = bool(case.get("enable_md_projection", True))
    webhook_secret = str(case.get("webhook_signing_secret", ""))
    offload_threshold = int(case.get("offload_threshold_chars", 8000))
    dream_min_facts = int(case.get("dream_min_facts", 3))
    enable_rerank_cfg = bool(case.get("enable_rerank", False))
    rerank_api_key_cfg = str(case.get("rerank_api_key", ""))
    rerank_base_url_cfg = str(case.get("rerank_base_url", "https://rerank.example/v1"))
    rerank_model_cfg = str(case.get("rerank_model", "BAAI/bge-reranker-v2-m3"))
    enable_archive_cfg = bool(case.get("enable_archive", False))
    enable_kms_cfg = bool(case.get("enable_kms", enable_archive_cfg))
    enable_multimodal_cfg = bool(case.get("enable_multimodal", False))
    attachment_max_bytes_cfg = int(case.get("attachment_max_bytes", 25 * 1024 * 1024))
    kms_master_key_cfg = str(
        case.get("kms_master_key", _EVAL_MASTER_KEY_HEX if enable_kms_cfg else "")
    )
    erasure_cert_signing_key_cfg = str(case.get("erasure_cert_signing_key", ""))
    model_pricing_json_cfg = str(case.get("model_pricing_json", ""))
    redis_cache_ttl_s_cfg = int(case.get("redis_cache_ttl_s", 120))
    judge_criteria = _derive_judge_criteria(case)

    embed_dim = base_cfg.embedding_dim if live else _OFFLINE_EMBED_DIM
    db_path = case_dir / "memohub.db"
    export_dir = case_dir / "markdown_view"
    attachment_dir = case_dir / "attachments"

    multimodal_kwargs: dict[str, Any] = {}
    if enable_multimodal_cfg and not live:
        multimodal_kwargs = {
            "vlm_base_url": "https://vlm.eval.test/v1",
            "vlm_api_key": "eval-vlm-key",
            "vlm_model": "qwen-vl-max-latest",
            "mineru_mode": "cloud_v4",
            "mineru_base_url": "https://mineru.eval.test/api/v4",
            "mineru_api_key": "eval-mineru-key",
            "mineru_poll_interval_s": 0.001,
            "asr_mode": "openai",
            "asr_base_url": "https://asr.eval.test/v1",
            "asr_api_key": "eval-asr-key",
            "asr_model": "whisper-1",
        }
    elif enable_multimodal_cfg and live:
        multimodal_kwargs = {
            "vlm_base_url": base_cfg.vlm_base_url,
            "vlm_api_key": base_cfg.vlm_api_key,
            "vlm_model": base_cfg.vlm_model,
            "vlm_timeout_s": base_cfg.vlm_timeout_s,
            "mineru_mode": base_cfg.mineru_mode,
            "mineru_base_url": base_cfg.mineru_base_url,
            "mineru_api_key": base_cfg.mineru_api_key,
            "mineru_poll_interval_s": base_cfg.mineru_poll_interval_s,
            "mineru_timeout_s": base_cfg.mineru_timeout_s,
            "asr_mode": base_cfg.asr_mode,
            "asr_base_url": base_cfg.asr_base_url,
            "asr_api_key": base_cfg.asr_api_key,
            "asr_model": base_cfg.asr_model,
            "asr_timeout_s": base_cfg.asr_timeout_s,
        }

    cfg = Settings(
        _env_file=None,
        mode=case_mode,
        api_key=case_api_key,
        sqlite_path=str(db_path),
        md_export_dir=str(export_dir),
        attachment_dir=str(attachment_dir),
        attachment_max_bytes=attachment_max_bytes_cfg,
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
        enable_rerank=enable_rerank_cfg,
        rerank_api_key=rerank_api_key_cfg,
        rerank_base_url=rerank_base_url_cfg,
        rerank_model=rerank_model_cfg,
        buffer_turns=50,
        buffer_flush_interval_s=0.0,
        recall_timeout_ms=max(base_cfg.recall_timeout_ms, 5000 if live else 500),
        block_prompt_injection=block_pi,
        webhook_signing_secret=webhook_secret,
        offload_threshold_chars=offload_threshold,
        dream_min_facts=dream_min_facts,
        redis_cache_ttl_s=redis_cache_ttl_s_cfg,
        enable_archive=enable_archive_cfg,
        kms_master_key=kms_master_key_cfg,
        erasure_cert_signing_key=erasure_cert_signing_key_cfg,
        model_pricing_json=model_pricing_json_cfg,
        **multimodal_kwargs,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=embed_dim)
    spy_counts: dict[str, int] = {"profile_db": 0, "quota_db": 0}
    orig_get_profile = repo.get_profile
    orig_get_tenant_quota = repo.get_tenant_quota

    async def _spied_get_profile(ctx: RequestContext, sp: str, subj: str) -> Any:
        spy_counts["profile_db"] += 1
        return await orig_get_profile(ctx, sp, subj)

    async def _spied_get_tenant_quota(tid: str) -> Any:
        spy_counts["quota_db"] += 1
        return await orig_get_tenant_quota(tid)

    repo.get_profile = _spied_get_profile  # type: ignore[method-assign]
    repo.get_tenant_quota = _spied_get_tenant_quota  # type: ignore[method-assign]

    clock_offset = [0.0]
    cache = InProcessHotCache(
        ttl_s=redis_cache_ttl_s_cfg,
        _clock=lambda: time.monotonic() + clock_offset[0],
    )
    lock = InProcessDistributedLock(default_ttl_ms=cfg.redis_lock_ttl_ms)
    inmem_archive: _InMemoryColdArchiveBackend | None = (
        _InMemoryColdArchiveBackend() if enable_archive_cfg else None
    )
    kms_provider = (
        LocalMasterKeyProvider(kms_master_key_cfg, kek_id=cfg.kms_key_id)
        if enable_kms_cfg
        else None
    )
    attachment_store = None
    if enable_multimodal_cfg:
        if case_mode == "team" and inmem_archive is not None and kms_provider is not None:
            attachment_store = S3AttachmentBlobStore(
                archive=inmem_archive, repo=repo, kms=kms_provider
            )
        else:
            attachment_store = LocalAttachmentBlobStore(
                attachment_dir, repo=repo if kms_provider else None, kms=kms_provider
            )
    multimodal_state: dict[str, Any] = {
        "vlm_text": "Default VLM eval transcription.",
        "mineru_markdown": "# Default MinerU Eval\n\nParsed PDF section.",
        "asr_segments": [
            {"start": 0.0, "end": 10.0, "text": "MemoHub eval audio segment one."},
            {"start": 65.0, "end": 75.0, "text": "MemoHub eval audio segment two."},
        ],
        "calls": {},
    }
    parser_registry = (
        ParserRegistry(cfg=cfg, transport=_build_eval_multimodal_transport(multimodal_state))
        if enable_multimodal_cfg and not live
        else None
    )

    router: ModelRouter | BenchmarkRouter = (
        ModelRouter(cfg) if live else BenchmarkRouter(dim=embed_dim)
    )
    guard = WriteGuard(block_prompt_injection=block_pi)
    projector = UriProjector(str(export_dir), enable_local_md=enable_md)
    engine = MemoHubEngine(
        cfg,
        repo,
        guard,
        router,
        projector,
        cache=cache,
        lock=lock,
        kms=kms_provider,
        archive=inmem_archive,
        attachment_store=attachment_store,
        parser_registry=parser_registry,
    )

    failures: list[str] = []
    observations: list[str] = []
    acl_leakage = 0
    erasure_residue = 0
    profile_latencies: list[float] = []
    recall_latencies: list[float] = []
    saved_ids: dict[str, str] = {}
    saved_sources: dict[str, str] = {}
    saved_reviews: dict[str, str] = {}
    saved_erasure_requests: dict[str, str] = {}
    saved_attachments: dict[str, dict[str, Any]] = {}
    saved_blobs: dict[str, bytes] = {}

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
                raw_content = str(step["content"])
                if "repeat_line" in step and "repeat_count" in step:
                    rep_line = str(step["repeat_line"])
                    rep_count = int(step["repeat_count"])
                    mid_line = step.get("middle_line")
                    mid_idx = int(step.get("middle_index", rep_count // 2))
                    body_lines = [raw_content]
                    for i in range(rep_count):
                        if mid_line is not None and i == mid_idx:
                            body_lines.append(str(mid_line))
                        else:
                            body_lines.append(rep_line.replace("{i}", f"{i:03d}"))
                    if step.get("suffix_content") is not None:
                        body_lines.append(str(step["suffix_content"]))
                    raw_content = "\n".join(body_lines)
                if "expect_min_content_chars" in step and len(raw_content) < int(
                    step["expect_min_content_chars"]
                ):
                    failures.append(
                        f"Step {step_idx} retain content len={len(raw_content)} < "
                        f"{step['expect_min_content_chars']}"
                    )

                if isinstance(router, BenchmarkRouter) and (
                    "mock_entities" in step
                    or "mock_causal_parent_indices" in step
                    or "mock_text_override" in step
                    or "mock_valid_to" in step
                    or "mock_fact_type" in step
                ):
                    router.queue_extract_hint(
                        entities=(
                            [str(x) for x in step["mock_entities"]]
                            if "mock_entities" in step
                            else None
                        ),
                        causal_parent_indices=(
                            [int(x) for x in step["mock_causal_parent_indices"]]
                            if "mock_causal_parent_indices" in step
                            else None
                        ),
                        text_override=(
                            str(step["mock_text_override"])
                            if "mock_text_override" in step
                            else None
                        ),
                        valid_to=_parse_iso_dt(step.get("mock_valid_to")),
                        fact_type=(
                            FactType(step["mock_fact_type"])
                            if step.get("mock_fact_type") is not None
                            else None
                        ),
                    )

                if bool(step.get("via_http", False)):
                    http_body: dict[str, Any] = {
                        "content": raw_content,
                        "kind": str(step.get("kind", "conversation")),
                        "visibility": str(step.get("visibility", "private")),
                    }
                    if step.get("subject_id") is not None:
                        http_body["subject_id"] = str(step["subject_id"])
                    if step.get("uri_hint") is not None:
                        http_body["uri_hint"] = str(step["uri_hint"])
                    if step.get("occurred_at") is not None:
                        http_body["occurred_at"] = str(step["occurred_at"])
                    http_resp = await _call_core_asgi(
                        engine,
                        ctx,
                        "POST",
                        f"/v1/spaces/{quote(space_id, safe='')}/retain",
                        json_body=http_body,
                    )
                    expected_status = int(step.get("expect_status", 202))
                    observations.append(
                        f"retain(http) status={http_resp.status_code} body={http_resp.text[:180]}"
                    )
                    if http_resp.status_code != expected_status:
                        failures.append(
                            f"Step {step_idx} retain HTTP {http_resp.status_code}, "
                            f"expected {expected_status}"
                        )
                    elif http_resp.status_code == 429:
                        _check_quota_http_response(
                            http_resp, step, step_idx, "retain", failures
                        )
                    continue

                task_type_raw = str(step.get("task_type", "memory"))
                task_type_lit: Literal["memory", "rag_only"] = (
                    "rag_only" if task_type_raw == "rag_only" else "memory"
                )
                req = RetainRequest(
                    content=raw_content,
                    kind=str(step.get("kind", "conversation")),
                    subject_id=step.get("subject_id"),
                    visibility=Visibility(step.get("visibility", "private")),
                    uri_hint=step.get("uri_hint"),
                    occurred_at=_parse_iso_dt(step.get("occurred_at")),
                    task_type=task_type_lit,
                    tags=[str(t) for t in step.get("tags", [])],
                    external_ref=step.get("external_ref"),
                    title=step.get("title"),
                )
                expect_blocked = bool(step.get("expect_blocked", False))
                expect_quota = bool(step.get("expect_quota_exceeded", False))
                try:
                    resp = await engine.retain(ctx, space_id, req)
                except WriteBlockedError:
                    observations.append("retain blocked by WriteGuard")
                    if not expect_blocked:
                        failures.append(f"Step {step_idx} unexpected WriteBlockedError")
                    continue
                except QuotaExceededError as exc:
                    _check_quota_exception(exc, step, step_idx, "retain", failures, observations)
                    continue

                if expect_blocked:
                    failures.append(
                        f"Step {step_idx} expected WriteBlockedError but retain succeeded"
                    )
                    continue
                if expect_quota:
                    failures.append(
                        f"Step {step_idx} expected QuotaExceededError but retain succeeded"
                    )
                    continue

                if "save_as" in step:
                    saved_sources[str(step["save_as"])] = resp.source_id
                if "expect_min_chunk_count" in step and resp.chunk_count < int(
                    step["expect_min_chunk_count"]
                ):
                    failures.append(
                        f"Step {step_idx} retain chunk_count={resp.chunk_count} < "
                        f"{step['expect_min_chunk_count']}"
                    )
                if "expect_prefix_diff_applied" in step and resp.prefix_diff_applied != bool(
                    step["expect_prefix_diff_applied"]
                ):
                    failures.append(
                        f"Step {step_idx} prefix_diff_applied={resp.prefix_diff_applied}, "
                        f"expected {step['expect_prefix_diff_applied']}"
                    )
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
                if (
                    "expect_trust_level" in step
                    or "expect_db_source_contains" in step
                    or "expect_db_source_not_contains" in step
                ) and repo._conn is not None:
                    row = repo._conn.execute(
                        "SELECT trust_level, content, metadata_json "
                        "FROM memory_sources WHERE id = ?",
                        (resp.source_id,),
                    ).fetchone()
                    actual_trust = str(row[0]) if row is not None else ""
                    actual_src_blob = f"{row[1]}\n{row[2]}" if row is not None else ""
                    if (
                        "expect_trust_level" in step
                        and actual_trust != step["expect_trust_level"]
                    ):
                        failures.append(
                            f"Step {step_idx} trust_level={actual_trust!r}, "
                            f"expected {step['expect_trust_level']!r}"
                        )
                    src_fails, _ = _check_text_expectations(
                        actual_src_blob,
                        expect_contains=step.get("expect_db_source_contains"),
                        expect_not_contains=step.get("expect_db_source_not_contains"),
                    )
                    for msg in src_fails:
                        failures.append(f"Step {step_idx} db source: {msg}")
                observations.append(
                    f"retain source={resp.source_id} dedup={resp.deduplicated} "
                    f"pii={resp.pii_redacted}"
                )

            elif action == "flush":
                subject = step.get("subject_id") or ctx.user_id
                before_ext = router.extract_call_count if isinstance(router, BenchmarkRouter) else 0
                written = await engine.flush_buffer(ctx, space_id, subject_id=subject)
                ext_delta = (
                    router.extract_call_count - before_ext
                    if isinstance(router, BenchmarkRouter)
                    else 0
                )
                observations.append(
                    f"flush({subject}) written={written} extract_delta={ext_delta}"
                )
                if "expect_written" in step and written != int(step["expect_written"]):
                    failures.append(
                        f"Step {step_idx} flush written={written}, "
                        f"expected {step['expect_written']}"
                    )
                if "expect_min_written" in step and written < int(step["expect_min_written"]):
                    failures.append(
                        f"Step {step_idx} flush written={written} < {step['expect_min_written']}"
                    )
                if "expect_extract_call_delta" in step and isinstance(router, BenchmarkRouter):
                    if ext_delta != int(step["expect_extract_call_delta"]):
                        failures.append(
                            f"Step {step_idx} flush extract_call_delta={ext_delta}, "
                            f"expected {step['expect_extract_call_delta']}"
                        )
                if "expect_extract_calls" in step and isinstance(router, BenchmarkRouter):
                    if router.extract_call_count != int(step["expect_extract_calls"]):
                        failures.append(
                            f"Step {step_idx} total extract_calls={router.extract_call_count}, "
                            f"expected {step['expect_extract_calls']}"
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
                expect_quota = bool(step.get("expect_quota_exceeded", False))
                t0 = perf_counter()
                try:
                    profile = await engine.get_profile(ctx, space_id, subject)
                except QuotaExceededError as exc:
                    _check_quota_exception(
                        exc, step, step_idx, "get_profile", failures, observations
                    )
                    continue
                if expect_quota:
                    failures.append(
                        f"Step {step_idx} expected QuotaExceededError in get_profile"
                    )
                    continue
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
                if bool(step.get("via_http", False)):
                    http_payload: dict[str, Any] = {"query": str(step["query"])}
                    for opt_k in (
                        "subject_id",
                        "as_of",
                        "budget_tokens",
                        "top_k",
                        "include_profile",
                        "include_slots",
                        "uri_prefix",
                        "filters",
                        "graph_hops",
                        "enable_rerank",
                    ):
                        if opt_k in step and step[opt_k] is not None:
                            http_payload[opt_k] = step[opt_k]
                    http_resp = await _call_core_asgi(
                        engine,
                        ctx,
                        "POST",
                        f"/v1/spaces/{quote(space_id, safe='')}/recall",
                        json_body=http_payload,
                    )
                    expected_status = int(step.get("expect_status", 200))
                    observations.append(
                        f"recall(http) status={http_resp.status_code} body={http_resp.text[:180]}"
                    )
                    if http_resp.status_code != expected_status:
                        failures.append(
                            f"Step {step_idx} recall HTTP {http_resp.status_code}, "
                            f"expected {expected_status}: {http_resp.text[:180]}"
                        )
                    elif http_resp.status_code == 429:
                        _check_quota_http_response(
                            http_resp, step, step_idx, "recall", failures
                        )
                    b_fails, _ = _check_text_expectations(
                        http_resp.text,
                        expect_contains=step.get("expect_body_contains"),
                    )
                    for msg in b_fails:
                        failures.append(f"Step {step_idx} recall(http): {msg}")
                    continue

                search_mode_raw = str(step.get("search_mode", "memories"))
                search_mode_lit: Literal["memories", "resources", "hybrid"] = (
                    "resources"
                    if search_mode_raw == "resources"
                    else ("hybrid" if search_mode_raw == "hybrid" else "memories")
                )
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
                    graph_hops=int(step.get("graph_hops", 0)),
                    enable_rerank=step.get("enable_rerank"),
                    search_mode=search_mode_lit,
                    session_id=step.get("session_id"),
                    max_per_source=(
                        int(step["max_per_source"])
                        if step.get("max_per_source") is not None
                        else None
                    ),
                    enable_intent_short_circuit=bool(
                        step.get("enable_intent_short_circuit", False)
                    ),
                )
                expect_config_err = bool(step.get("expect_config_error", False))
                expect_quota = bool(step.get("expect_quota_exceeded", False))
                t0 = perf_counter()
                try:
                    resp = await engine.recall(ctx, space_id, req)
                except QuotaExceededError as exc:
                    _check_quota_exception(exc, step, step_idx, "recall", failures, observations)
                    continue
                except ConfigurationError as exc:
                    observations.append(f"recall raised ConfigurationError: {exc}")
                    if not expect_config_err:
                        raise
                    for needle in step.get("expect_config_error_contains", []):
                        if needle not in str(exc):
                            failures.append(
                                f"Step {step_idx} recall ConfigurationError missing {needle!r}"
                            )
                    continue
                if expect_config_err:
                    failures.append(
                        f"Step {step_idx} expected recall ConfigurationError but succeeded"
                    )
                    continue
                if expect_quota:
                    failures.append(
                        f"Step {step_idx} expected recall QuotaExceededError but succeeded"
                    )
                    continue
                recall_latencies.append((perf_counter() - t0) * 1000.0)

                if "save_first_id_as" in step and resp.items:
                    saved_ids[str(step["save_first_id_as"])] = resp.items[0].id
                actual_intent = resp.intent_route.intent if resp.intent_route is not None else None
                if "expect_intent_route" in step and actual_intent != str(
                    step["expect_intent_route"]
                ):
                    failures.append(
                        f"Step {step_idx} recall intent_route={actual_intent!r}, "
                        f"expected {step['expect_intent_route']!r}"
                    )
                if "expect_short_circuited" in step:
                    actual_sc = bool(resp.intent_route and resp.intent_route.short_circuited)
                    if actual_sc != bool(step["expect_short_circuited"]):
                        failures.append(
                            f"Step {step_idx} recall short_circuited={actual_sc}, "
                            f"expected {step['expect_short_circuited']}"
                        )
                if step.get("expect_has_time_window") and not resp.parsed_time_window:
                    failures.append(f"Step {step_idx} recall expected parsed_time_window")
                if "expect_min_session_dedup_excluded" in step and (
                    resp.session_dedup_excluded_count
                    < int(step["expect_min_session_dedup_excluded"])
                ):
                    failures.append(
                        f"Step {step_idx} session_dedup_excluded="
                        f"{resp.session_dedup_excluded_count} < "
                        f"{step['expect_min_session_dedup_excluded']}"
                    )
                if "expect_min_resource_chunks" in step and len(resp.resource_chunks) < int(
                    step["expect_min_resource_chunks"]
                ):
                    failures.append(
                        f"Step {step_idx} resource_chunks={len(resp.resource_chunks)} < "
                        f"{step['expect_min_resource_chunks']}"
                    )
                if (
                    "expect_resource_chunks_contains" in step
                    or "expect_resource_chunks_not_contains" in step
                ):
                    rc_blob = "\n".join(
                        f"{c.uri_path}\n{c.text}" for c in resp.resource_chunks
                    )
                    rc_fails, rc_hits = _check_text_expectations(
                        rc_blob,
                        expect_contains=step.get("expect_resource_chunks_contains"),
                        expect_not_contains=step.get("expect_resource_chunks_not_contains"),
                    )
                    for msg in rc_fails:
                        failures.append(f"Step {step_idx} recall.resource_chunks: {msg}")
                    if is_acl_probe:
                        acl_leakage += rc_hits

                if "expect_graph_expanded_count" in step and resp.graph_expanded_count != int(
                    step["expect_graph_expanded_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recall graph_expanded_count={resp.graph_expanded_count}, "
                        f"expected {step['expect_graph_expanded_count']}"
                    )
                if "expect_min_graph_expanded_count" in step and resp.graph_expanded_count < int(
                    step["expect_min_graph_expanded_count"]
                ):
                    failures.append(
                        f"Step {step_idx} recall graph_expanded_count={resp.graph_expanded_count} "
                        f"< {step['expect_min_graph_expanded_count']}"
                    )
                if "expect_reranked" in step and resp.reranked != bool(step["expect_reranked"]):
                    failures.append(
                        f"Step {step_idx} recall reranked={resp.reranked}, "
                        f"expected {step['expect_reranked']}"
                    )
                if "expect_degraded" in step and resp.degraded != bool(step["expect_degraded"]):
                    failures.append(
                        f"Step {step_idx} recall degraded={resp.degraded}, "
                        f"expected {step['expect_degraded']}"
                    )
                if "expect_first_contains" in step:
                    first_txt = resp.items[0].text if resp.items else ""
                    if str(step["expect_first_contains"]) not in first_txt:
                        failures.append(
                            f"Step {step_idx} first item {first_txt!r} missing "
                            f"{step['expect_first_contains']!r}"
                        )
                if "expect_first_not_contains" in step and resp.items:
                    first_txt = resp.items[0].text
                    if str(step["expect_first_not_contains"]) in first_txt:
                        failures.append(
                            f"Step {step_idx} first item unexpectedly matched "
                            f"{step['expect_first_not_contains']!r}"
                        )
                if "expect_all_layer" in step:
                    expected_layer = str(step["expect_all_layer"])
                    if not resp.items or any(
                        it.layer.value != expected_layer for it in resp.items
                    ):
                        failures.append(
                            f"Step {step_idx} recall expected all items layer={expected_layer!r}"
                        )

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
                resolved_uri = _resolve_ref_str(
                    str(step.get("uri", "mem://")),
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_reviews=saved_reviews,
                )
                nodes = await engine.list_uri(
                    ctx,
                    space_id,
                    uri=resolved_uri,
                    as_of=_parse_iso_dt(step.get("as_of")),
                )
                names = [n.name for n in nodes]
                observations.append(f"list_uri({resolved_uri}) names={names}")
                if "save_first_memory_id_as" in step:
                    for node in nodes:
                        if node.memory_id:
                            saved_ids[str(step["save_first_memory_id_as"])] = node.memory_id
                            break
                if step.get("expect_empty") and nodes:
                    failures.append(f"Step {step_idx} expected empty list_uri, got {names}")
                    if is_acl_probe:
                        acl_leakage += len(nodes)
                for expected_name in step.get("expect_names_contains", []):
                    resolved_name = _resolve_ref_str(
                        str(expected_name),
                        saved_ids=saved_ids,
                        saved_sources=saved_sources,
                        saved_reviews=saved_reviews,
                    )
                    if resolved_name not in names:
                        failures.append(
                            f"Step {step_idx} list_uri missing {resolved_name!r} in {names}"
                        )
                for forbidden_name in step.get("expect_names_not_contains", []):
                    resolved_bad = _resolve_ref_str(
                        str(forbidden_name),
                        saved_ids=saved_ids,
                        saved_sources=saved_sources,
                        saved_reviews=saved_reviews,
                    )
                    if resolved_bad in names:
                        failures.append(
                            f"Step {step_idx} list_uri exposed {resolved_bad!r} in {names}"
                        )
                        if is_acl_probe:
                            acl_leakage += 1

            elif action == "browse_uri":
                is_acl_probe = bool(step.get("is_acl_probe", False))
                expect_invalid = bool(step.get("expect_invalid", False))
                resolved_uri = _resolve_ref_str(
                    str(step["uri"]),
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_reviews=saved_reviews,
                )
                tier_str = str(step.get("tier", "L1"))
                if bool(step.get("via_http", False)) or ("expect_status" in step):
                    uri_params: dict[str, Any] = {
                        "space_id": space_id,
                        "uri": resolved_uri,
                        "tier": tier_str,
                    }
                    if step.get("as_of"):
                        uri_params["as_of"] = str(step["as_of"])
                    http_resp = await _call_core_asgi(
                        engine,
                        ctx,
                        "GET",
                        "/v1/uri/read",
                        params=uri_params,
                    )
                    expected_status = int(step.get("expect_status", 200))
                    observations.append(
                        f"browse_uri(http {resolved_uri}) status={http_resp.status_code}"
                    )
                    if http_resp.status_code != expected_status:
                        failures.append(
                            f"Step {step_idx} browse_uri HTTP {http_resp.status_code}, "
                            f"expected {expected_status}"
                        )
                        continue
                    if http_resp.status_code != 200:
                        continue
                    rendered = str(http_resp.json().get("content", ""))
                else:
                    expect_integrity = bool(step.get("expect_archive_integrity_error", False))
                    expect_shredded = bool(step.get("expect_crypto_shredded_error", False))
                    try:
                        rendered = await engine.browse_uri(
                            ctx,
                            space_id,
                            uri=resolved_uri,
                            tier=UriTier(tier_str),
                            as_of=_parse_iso_dt(step.get("as_of")),
                        )
                    except InvalidInputError:
                        observations.append(f"browse_uri({resolved_uri}) raised InvalidInputError")
                        if not expect_invalid:
                            failures.append(f"Step {step_idx} unexpected InvalidInputError")
                        continue
                    except ArchiveIntegrityError as exc:
                        observations.append(
                            f"browse_uri({resolved_uri}) ArchiveIntegrityError: {exc}"
                        )
                        if not expect_integrity:
                            failures.append(
                                f"Step {step_idx} unexpected ArchiveIntegrityError: {exc}"
                            )
                        continue
                    except CryptoShreddedError as exc:
                        observations.append(
                            f"browse_uri({resolved_uri}) CryptoShreddedError: {exc}"
                        )
                        if not expect_shredded:
                            failures.append(
                                f"Step {step_idx} unexpected CryptoShreddedError: {exc}"
                            )
                        continue

                    if expect_invalid:
                        failures.append(f"Step {step_idx} expected InvalidInputError")
                        continue
                    if expect_integrity:
                        failures.append(f"Step {step_idx} expected ArchiveIntegrityError")
                        continue
                    if expect_shredded:
                        failures.append(f"Step {step_idx} expected CryptoShreddedError")
                        continue

                observations.append(f"browse_uri({resolved_uri})={rendered[:220]}")
                if "expect_max_len" in step and len(rendered) > int(step["expect_max_len"]):
                    failures.append(
                        f"Step {step_idx} browse_uri len={len(rendered)} > {step['expect_max_len']}"
                    )
                if step.get("expect_safe_mermaid"):
                    mermaid_part = _extract_mermaid_block(rendered)
                    for err in _validate_safe_mermaid(mermaid_part):
                        failures.append(f"Step {step_idx} browse_uri(mermaid): {err}")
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
                if "save_applied_id_as" in step and decided.snapshot.get("applied_target_id"):
                    saved_ids[str(step["save_applied_id_as"])] = str(
                        decided.snapshot["applied_target_id"]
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
                    resolved_rel = _resolve_ref_str(
                        str(rel_file),
                        saved_ids=saved_ids,
                        saved_sources=saved_sources,
                        saved_reviews=saved_reviews,
                    )
                    if not (personal_dir / resolved_rel).is_file():
                        failures.append(
                            f"Step {step_idx} missing projected file {personal_dir / resolved_rel}"
                        )
                for rel_file in step.get("expect_not_exists", []):
                    resolved_rel = _resolve_ref_str(
                        str(rel_file),
                        saved_ids=saved_ids,
                        saved_sources=saved_sources,
                        saved_reviews=saved_reviews,
                    )
                    if (personal_dir / resolved_rel).exists():
                        failures.append(
                            f"Step {step_idx} unexpected file {personal_dir / resolved_rel}"
                        )
                for rel_dir in step.get("expect_dir_has_md", []):
                    dir_path = personal_dir / str(rel_dir)
                    if not dir_path.is_dir() or not list(dir_path.glob("*.md")):
                        failures.append(
                            f"Step {step_idx} expected .md files inside {dir_path}"
                        )
                for rel_file, expected_parts in (step.get("expect_contains") or {}).items():
                    resolved_rel = _resolve_ref_str(
                        str(rel_file),
                        saved_ids=saved_ids,
                        saved_sources=saved_sources,
                        saved_reviews=saved_reviews,
                    )
                    target_path = personal_dir / resolved_rel
                    if not target_path.is_file():
                        failures.append(f"Step {step_idx} missing file {target_path}")
                        continue
                    content = target_path.read_text(encoding="utf-8")
                    for part in expected_parts:
                        if part not in content:
                            failures.append(
                                f"Step {step_idx} {resolved_rel} missing substring {part!r}"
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

            elif action == "tamper_md_file":
                subject_id = str(step.get("subject_id", ctx.user_id))
                resolved_rel = _resolve_ref_str(
                    str(step["rel_path"]),
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_reviews=saved_reviews,
                )
                target_path = export_dir / "personal" / subject_id / resolved_rel
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(str(step["content"]), encoding="utf-8")
                observations.append(f"tamper_md_file({resolved_rel}) written")

            elif action == "seed_source":
                src_id = str(step.get("source_id") or f"src_{uuid.uuid4().hex[:12]}")
                src_content = str(step["content"])
                if "pad_repeat" in step and "pad_count" in step:
                    src_content = src_content + (str(step["pad_repeat"]) * int(step["pad_count"]))
                occ = _parse_iso_dt(step.get("occurred_at")) or utc_now()
                src_obj = MemorySource(
                    id=src_id,
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    subject_id=str(step.get("subject_id", ctx.user_id)),
                    agent_id=str(step.get("agent_id", ctx.agent_id)),
                    kind=str(step.get("kind", "conversation")),
                    content=src_content,
                    content_hash=hashlib.md5(
                        f"{src_id}:{src_content}".encode()
                    ).hexdigest(),
                    visibility=Visibility(step.get("visibility", "team")),
                    uri_hint=step.get("uri_hint"),
                    occurred_at=occ,
                    operation_id=f"op_{uuid.uuid4().hex[:8]}",
                )
                saved_src, _ = await repo.save_source(ctx, src_obj)
                if "save_as" in step:
                    saved_sources[str(step["save_as"])] = saved_src.id
                observations.append(f"seed_source({saved_src.id})")

            elif action == "seed_memory":
                mem_id = str(step.get("memory_id") or f"mem_{uuid.uuid4().hex[:12]}")
                text = str(step["text"])
                vis = Visibility(step.get("visibility", "team"))
                layer = MemoryLayer(step.get("layer", "L1_fact"))
                fact_type = FactType(step.get("fact_type", "world"))
                status_val = MemoryStatus(step.get("status", "active"))
                now_ts = utc_now()
                if "recorded_days_ago" in step:
                    rec_dt = now_ts - timedelta(days=float(step["recorded_days_ago"]))
                else:
                    rec_dt = _parse_iso_dt(step.get("recorded_at")) or now_ts
                valid_from_dt = _parse_iso_dt(step.get("valid_from")) or rec_dt
                valid_to_dt = _parse_iso_dt(step.get("valid_to"))
                expired_dt = (
                    _parse_iso_dt(step.get("expired_at"))
                    if step.get("expired_at") is not None
                    else valid_to_dt
                )
                uri_path = str(
                    step.get("uri_path")
                    or (
                        f"mem://personal/{ctx.user_id}/memories/world/{mem_id}.md"
                        if space_id.startswith("personal:")
                        else f"mem://team/{space_id.split(':', 1)[-1]}/world/{mem_id}.md"
                    )
                )
                src_refs = [
                    saved_sources.get(str(sr), str(sr)) for sr in step.get("source_refs", [])
                ]
                item_attrs = dict(step.get("attrs") or {})
                if "parent_refs" in step:
                    item_attrs["parent_memory_ids"] = [
                        saved_ids.get(str(pr), str(pr)) for pr in step["parent_refs"]
                    ]
                item = MemoryItem(
                    id=mem_id,
                    tenant_id=ctx.tenant_id,
                    space_id=space_id,
                    user_id=str(step.get("user_id", ctx.user_id)),
                    agent_id=str(step.get("agent_id", ctx.agent_id)),
                    visibility=vis,
                    uri_path=uri_path,
                    layer=layer,
                    fact_type=fact_type,
                    text=text,
                    summary_l0=text[:80],
                    content_hash=hashlib.md5(f"{mem_id}:{text}".encode()).hexdigest(),
                    attrs=item_attrs,
                    valid_from=valid_from_dt,
                    valid_to=valid_to_dt,
                    recorded_at=rec_dt,
                    expired_at=expired_dt,
                    mentioned_at=valid_from_dt,
                    confidence=float(step.get("confidence", 0.9)),
                    proof_count=int(step.get("proof_count", 1)),
                    status=status_val,
                    source_ids=src_refs,
                )
                vec = (await router.embed([text]))[0]
                stored = await repo.upsert_memory(ctx, item, vec)
                if "save_as" in step:
                    saved_ids[str(step["save_as"])] = stored.id
                observations.append(f"seed_memory({stored.id} layer={layer.value})")

            elif action == "reinforce_memory":
                mem_ref = str(step["memory_ref"])
                memory_id = saved_ids.get(mem_ref, mem_ref)
                src_ids = [
                    saved_sources.get(str(sr), str(sr)) for sr in step.get("source_refs", [])
                ]
                reinforced = await repo.reinforce_memory(ctx, memory_id, src_ids)
                if reinforced is None:
                    failures.append(f"Step {step_idx} reinforce_memory({memory_id}) returned None")
                observations.append(f"reinforce_memory({memory_id}) sources={src_ids}")

            elif action == "add_memory_link":
                from_ref = str(step["from_ref"])
                to_ref = str(step["to_ref"])
                from_id = saved_ids.get(from_ref, from_ref)
                to_id = saved_ids.get(to_ref, to_ref)
                link_type = LinkType(step.get("link_type", "causal"))
                await repo.upsert_memory_link(
                    ctx,
                    MemoryLink(
                        tenant_id=ctx.tenant_id,
                        space_id=space_id,
                        from_memory_id=from_id,
                        to_memory_id=to_id,
                        link_type=link_type,
                        weight=float(step.get("weight", 1.0)),
                    ),
                )
                observations.append(f"add_memory_link({from_id}->{to_id} {link_type.value})")

            elif action == "configure_rerank":
                rr_mode = str(step.get("mode", "boost"))
                rr_secret = "demo-rerank-mock-key-eval"
                rr_cfg = cfg.model_copy(
                    update={
                        "enable_rerank": bool(step.get("enable_rerank", False)),
                        "rerank_api_key": "" if rr_mode == "missing_key" else rr_secret,
                        "rerank_base_url": "https://rerank.example/v1",
                        "rerank_model": "BAAI/bge-reranker-v2-m3",
                        "rerank_timeout_s": float(step.get("timeout_s", 5.0)),
                    }
                )
                if rr_mode == "missing_key":
                    engine.cfg = rr_cfg
                    engine.rerank_client = None
                elif rr_mode == "boost":
                    boost_sub = str(step.get("boost_substring", ""))

                    def _boost_handler(
                        request: httpx.Request, needle: str = boost_sub
                    ) -> httpx.Response:
                        body = json.loads(request.content.decode("utf-8"))
                        docs: list[str] = body["documents"]
                        results = [
                            {
                                "index": i,
                                "relevance_score": 0.99 if needle in d else 0.10 + i * 0.01,
                            }
                            for i, d in enumerate(docs)
                        ]
                        return httpx.Response(200, json={"results": results})

                    engine.rerank_client = RerankClient(
                        rr_cfg, transport=httpx.MockTransport(_boost_handler)
                    )
                elif rr_mode == "timeout":

                    def _timeout_handler(request: httpx.Request) -> httpx.Response:
                        raise httpx.ReadTimeout("Simulated rerank timeout", request=request)

                    engine.rerank_client = RerankClient(
                        rr_cfg, transport=httpx.MockTransport(_timeout_handler)
                    )
                observations.append(f"configure_rerank(mode={rr_mode})")

            elif action == "query_graph":
                acl_leakage += await _execute_query_graph_step(
                    engine,
                    ctx,
                    space_id,
                    step,
                    step_idx,
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_reviews=saved_reviews,
                    failures=failures,
                    observations=observations,
                )

            elif action == "run_dream":
                await _execute_run_dream_step(
                    engine,
                    router,
                    ctx,
                    space_id,
                    step,
                    step_idx,
                    saved_ids=saved_ids,
                    failures=failures,
                    observations=observations,
                )

            elif action == "inspect_memory":
                mem_ref = str(step["memory_ref"])
                memory_id = saved_ids.get(mem_ref, mem_ref)
                item = await engine.get_memory(ctx, memory_id)
                if item is None:
                    failures.append(f"Step {step_idx} inspect_memory({memory_id}) returned None")
                    continue
                observations.append(
                    f"inspect_memory({memory_id}) status={item.status.value} "
                    f"v={item.version} layer={item.layer.value} proof={item.proof_count}"
                )
                if "expect_status" in step and item.status.value != str(step["expect_status"]):
                    failures.append(
                        f"Step {step_idx} memory status={item.status.value!r}, "
                        f"expected {step['expect_status']!r}"
                    )
                if "expect_version" in step and item.version != int(step["expect_version"]):
                    failures.append(
                        f"Step {step_idx} memory version={item.version}, "
                        f"expected {step['expect_version']}"
                    )
                if "expect_min_proof_count" in step and item.proof_count < int(
                    step["expect_min_proof_count"]
                ):
                    failures.append(
                        f"Step {step_idx} memory proof_count={item.proof_count} < "
                        f"{step['expect_min_proof_count']}"
                    )
                if "expect_layer" in step and item.layer.value != str(step["expect_layer"]):
                    failures.append(
                        f"Step {step_idx} memory layer={item.layer.value!r}, "
                        f"expected {step['expect_layer']!r}"
                    )
                if "expect_max_text_len" in step and len(item.text) > int(
                    step["expect_max_text_len"]
                ):
                    failures.append(
                        f"Step {step_idx} memory text len={len(item.text)} > "
                        f"{step['expect_max_text_len']}"
                    )
                if "expect_decay_weight_range" in step:
                    lo, hi = step["expect_decay_weight_range"]
                    dw = item.attrs.get("decay_weight")
                    in_range = isinstance(dw, (int, float)) and (
                        float(lo) <= float(dw) <= float(hi)
                    )
                    if not in_range:
                        failures.append(
                            f"Step {step_idx} memory decay_weight={dw!r} not in [{lo}, {hi}]"
                        )
                for attr_k in step.get("expect_attrs_true", []):
                    if item.attrs.get(str(attr_k)) is not True:
                        failures.append(
                            f"Step {step_idx} memory attrs[{attr_k!r}] != True"
                        )
                for subj in step.get("expect_derived_subjects_contains", []):
                    derived = item.attrs.get("derived_from_subjects") or []
                    if str(subj) not in derived:
                        failures.append(
                            f"Step {step_idx} memory missing derived subject {subj!r} in {derived}"
                        )
                im_fails, _ = _check_text_expectations(
                    f"{item.uri_path}\n{item.text}",
                    expect_contains=step.get("expect_contains"),
                    expect_not_contains=step.get("expect_not_contains"),
                )
                for msg in im_fails:
                    failures.append(f"Step {step_idx} inspect_memory: {msg}")

            elif action == "reflect":
                acl_leakage += await _execute_reflect_step(
                    engine,
                    repo,
                    router,
                    ctx,
                    space_id,
                    step,
                    step_idx,
                    saved_ids=saved_ids,
                    saved_reviews=saved_reviews,
                    failures=failures,
                    observations=observations,
                )

            elif action == "check_db_counts":
                if repo._conn is None:
                    failures.append(f"Step {step_idx} SQLite connection unavailable")
                    continue
                if "expect_active_observation_count" in step:
                    cnt = int(
                        repo._conn.execute(
                            "SELECT COUNT(*) FROM memory_items "
                            "WHERE tenant_id = ? AND space_id = ? "
                            "AND layer = 'L2_observation' AND status = 'active' "
                            "AND valid_to IS NULL",
                            (ctx.tenant_id, space_id),
                        ).fetchone()[0]
                    )
                    if cnt != int(step["expect_active_observation_count"]):
                        failures.append(
                            f"Step {step_idx} active L2_observation count={cnt}, "
                            f"expected {step['expect_active_observation_count']}"
                        )
                if "expect_source_count" in step:
                    cnt = int(
                        repo._conn.execute(
                            "SELECT COUNT(*) FROM memory_sources "
                            "WHERE tenant_id = ? AND space_id = ?",
                            (ctx.tenant_id, space_id),
                        ).fetchone()[0]
                    )
                    if cnt != int(step["expect_source_count"]):
                        failures.append(
                            f"Step {step_idx} memory_sources count={cnt}, "
                            f"expected {step['expect_source_count']}"
                        )
                observations.append(f"check_db_counts({space_id}) verified")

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
                res_cnt = 0
                res_details: list[str] = []
                if bool(step.get("subject_scoped", False)):
                    scan_counts = await repo.verify_subject_erasure_residue(
                        ctx, check_space, subject_id
                    )
                    for tbl_k, cnt_v in scan_counts.items():
                        if int(cnt_v) > 0:
                            res_cnt += int(cnt_v)
                            res_details.append(f"Subject DB residue in {tbl_k}: {cnt_v}")
                    personal_dir = export_dir / "personal" / subject_id
                    check_md = check_space is None or check_space in {
                        "personal",
                        f"personal:{subject_id}",
                    }
                    if check_md and personal_dir.exists():
                        leftover_md = sorted(personal_dir.rglob("*.md"))
                        res_cnt += max(1, len(leftover_md))
                        res_details.append(
                            f"Leftover personal .md dir/files for {subject_id}: {len(leftover_md)}"
                        )
                else:
                    res_cnt, res_details = _count_erasure_residue(
                        repo,
                        export_dir,
                        tenant_id=tenant_id,
                        subject_id=subject_id,
                        space_id=check_space,
                    )
                if bool(step.get("check_s3_empty", False)) and inmem_archive is not None:
                    subj_hash = compute_subject_key_hash(tenant_id, subject_id)
                    leftover_s3 = [
                        k for k in inmem_archive.objects if f"/{subj_hash}/" in k
                    ]
                    if leftover_s3:
                        res_cnt += len(leftover_s3)
                        res_details.append(
                            f"Leftover S3 archive objects for {subject_id}: {leftover_s3}"
                        )
                if bool(step.get("check_cache_zero", False)):
                    cached_cnt = await engine.cache.count_subject_keys(
                        tenant_id, check_space, subject_id
                    )
                    if cached_cnt > 0:
                        res_cnt += cached_cnt
                        res_details.append(
                            f"Leftover hot-cache keys for {subject_id}: {cached_cnt}"
                        )
                if bool(step.get("check_attachment_blobs_zero", False)):
                    att_blob_cnt = await engine._get_attachment_store().count_subject_blobs(
                        tenant_id, subject_id
                    )
                    if att_blob_cnt > 0:
                        res_cnt += att_blob_cnt
                        res_details.append(
                            f"Leftover physical attachment blobs for {subject_id}: {att_blob_cnt}"
                        )
                erasure_residue += res_cnt
                failures.extend(f"Step {step_idx}: {d}" for d in res_details)
                observations.append(
                    f"verify_erasure_zero_residue(25 tables + md) residue={res_cnt}"
                )

            elif action in _V10_ENTERPRISE_ACTIONS:
                step_acl, step_res = await _execute_v10_enterprise_step(
                    action=action,
                    engine=engine,
                    repo=repo,
                    inmem_archive=inmem_archive,
                    clock_offset=clock_offset,
                    spy_counts=spy_counts,
                    ctx=ctx,
                    space_id=space_id,
                    step=step,
                    step_idx=step_idx,
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_erasure_requests=saved_erasure_requests,
                    failures=failures,
                    observations=observations,
                )
                acl_leakage += step_acl
                erasure_residue += step_res

            elif action in _V11_ACTIONS:
                step_acl, step_res = await _execute_v11_step(
                    action=action,
                    engine=engine,
                    repo=repo,
                    router=router,
                    inmem_archive=inmem_archive,
                    ctx=ctx,
                    space_id=space_id,
                    step=step,
                    step_idx=step_idx,
                    saved_ids=saved_ids,
                    saved_sources=saved_sources,
                    saved_erasure_requests=saved_erasure_requests,
                    failures=failures,
                    observations=observations,
                )
                acl_leakage += step_acl
                erasure_residue += step_res

            elif action in _V12_ACTIONS:
                step_acl, step_res = await _execute_v12_step(
                    action=action,
                    engine=engine,
                    repo=repo,
                    router=router,
                    inmem_archive=inmem_archive,
                    kms_provider=kms_provider,
                    multimodal_state=multimodal_state,
                    case_dir=case_dir,
                    ctx=ctx,
                    space_id=space_id,
                    step=step,
                    step_idx=step_idx,
                    saved_attachments=saved_attachments,
                    saved_blobs=saved_blobs,
                    failures=failures,
                    observations=observations,
                )
                acl_leakage += step_acl
                erasure_residue += step_res

            else:
                failures.append(f"Step {step_idx}: unsupported action {action!r}")
    except ConfigurationError:
        raise
    except Exception as exc:
        failures.append(
            f"Step {current_step_idx} ({current_action}) raised {type(exc).__name__}: {exc}"
        )
    finally:
        diagnostic_trace: dict[str, Any] = {
            "last_action": current_action,
            "recall_calls": len(recall_latencies),
        }
        if repo._conn is not None:
            try:
                diagnostic_trace["sources_count"] = int(
                    repo._conn.execute("SELECT COUNT(*) FROM memory_sources").fetchone()[0]
                )
                diagnostic_trace["active_items_count"] = int(
                    repo._conn.execute(
                        "SELECT COUNT(*) FROM memory_items "
                        "WHERE status = 'active' AND valid_to IS NULL"
                    ).fetchone()[0]
                )
                diagnostic_trace["revisions_count"] = int(
                    repo._conn.execute("SELECT COUNT(*) FROM memory_revisions").fetchone()[0]
                )
            except Exception:
                pass
        await engine.stop()
        await engine.aclose()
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
        diagnostic_trace=diagnostic_trace,
    )


async def run_benchmark(
    dataset_path: Path | None = None,
    *,
    live: bool = False,
    judge: bool = False,
    judge_client: Any = None,
    work_dir: Path | None = None,
    diagnose: bool = False,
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
            _rmtree_force(run_root)
            temp_ctx.cleanup()
        elif run_root.exists():
            _rmtree_force(run_root)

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

    summary = EvalSummary(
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
    if diagnose:
        summary.diagnosis = diagnose_eval_summary(summary)
    return summary


def render_eval_markdown(summary: EvalSummary) -> str:
    """Render a UTF-8 Markdown benchmark report from an EvalSummary."""
    has_v12_categories = any(
        cat.startswith(("Q21_", "Q22_", "Q23_", "Q24_")) for cat in summary.category_breakdown
    )
    has_v11_categories = any(
        cat.startswith(("Q17_", "Q18_", "Q19_", "Q20_")) for cat in summary.category_breakdown
    )
    has_v10_categories = any(
        cat.startswith(("Q13_", "Q14_", "Q15_", "Q16_")) for cat in summary.category_breakdown
    )
    has_v03_categories = any(
        cat.startswith(("Q9_", "Q10_", "Q11_", "Q12_")) for cat in summary.category_breakdown
    )
    has_v02_categories = any(
        cat.startswith(("Q6_", "Q7_", "Q8_")) for cat in summary.category_breakdown
    )
    suite_label = (
        "Q1–Q24"
        if has_v12_categories
        else (
            "Q1–Q20"
            if has_v11_categories
            else (
                "Q1–Q16"
                if has_v10_categories
                else (
                    "Q1–Q12"
                    if has_v03_categories
                    else ("Q1–Q8" if has_v02_categories else "Q1–Q5")
                )
            )
        )
    )
    erasure_table_label = (
        "25 Tables + MD"
        if has_v12_categories
        else ("22 Tables + MD" if has_v11_categories else "13 Tables + MD")
    )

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
            (
                f"| Erasure Residue Count ({erasure_table_label}) | "
                f"{summary.erasure_residue_count} | 0 | {erasure_status} |"
            ),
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

    if summary.diagnosis is not None:
        lines.append(render_diagnosis_markdown(summary.diagnosis))

    lines.append("")
    return "\n".join(lines)
