"""Offline deterministic and fail-fast live Q1-Q5 benchmark runner for MemoHub."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError, InvalidInputError, WriteBlockedError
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
    SpaceKind,
    SpaceRecord,
    UriTier,
    Visibility,
    utc_now,
)
from memohub.storage.sqlite_repo import SqliteRepository
from memohub.storage.tokenizer import tokenize_for_fts

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_PATH = Path("evals/q1_q5_benchmark.json")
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
    results: list[EvalCaseResult] = Field(default_factory=list)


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
    ) -> ExtractionResult:
        """Extract structured facts, relative timestamps, profile items, and slot conflicts."""
        ref_dt = _ensure_utc(reference_time or utc_now())
        add: list[ExtractedFact] = []
        invalidate_indices: list[int] = []
        static_profile: list[str] = []
        dynamic_profile: list[str] = []

        existing_slots: list[tuple[int, str | None, str]] = [
            (idx, _extract_slot_key(txt), re.sub(r"\s+", " ", txt.strip().lower()))
            for idx, txt in existing_indexed_facts
        ]

        for raw_line in conversation_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            cleaned = _WRAPPER_TAG_RE.sub("", line).strip()
            if not cleaned:
                continue

            _extract_profile_bullets(cleaned, static_profile, dynamic_profile)
            fact_type, uri_subpath = _infer_fact_metadata(cleaned)
            valid_from = _resolve_relative_valid_from(cleaned, ref_dt)
            slot_key = _extract_slot_key(cleaned)

            norm_cleaned = re.sub(r"\s+", " ", cleaned.lower())
            superseded: list[int] = []
            if slot_key is not None:
                for idx, ex_slot, ex_norm in existing_slots:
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

        return ExtractionResult(
            add=add,
            invalidate_indices=sorted(set(invalidate_indices)),
            profile_static=static_profile,
            profile_dynamic=dynamic_profile,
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


def _count_erasure_residue(
    repo: SqliteRepository,
    export_dir: Path,
    *,
    tenant_id: str,
    subject_id: str,
    space_id: str | None,
) -> tuple[int, list[str]]:
    """Inspect SQLite tables and local Markdown projection for post-erasure residue."""
    conn = repo._conn
    if conn is None:
        return 1, ["SQLite connection unavailable during residue check"]

    residue = 0
    details: list[str] = []

    if space_id is None:
        table_queries = (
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
                "memory_vec",
                "SELECT COUNT(*) FROM memory_vec WHERE tenant_id = ? AND space_id = ?",
                (tenant_id, space_id),
            ),
            (
                "memory_fts",
                "SELECT COUNT(*) FROM memory_fts WHERE tenant_id = ? AND space_id = ?",
                (tenant_id, space_id),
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
                "AND NOT EXISTS (SELECT 1 FROM memory_items mi WHERE mi.id = mr.memory_id)",
                (tenant_id,),
            ),
        )

    for table, sql, params in table_queries:
        cnt = int(conn.execute(sql, params).fetchone()[0])
        if cnt > 0:
            residue += cnt
            details.append(f"DB residue in {table}: {cnt}")

    personal_dir = export_dir / "personal" / subject_id
    if personal_dir.exists():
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
    )
    repo = SqliteRepository(str(db_path), embedding_dim=embed_dim)
    router: ModelRouter | BenchmarkRouter = (
        ModelRouter(cfg) if live else BenchmarkRouter(dim=embed_dim)
    )
    guard = WriteGuard(block_prompt_injection=block_pi)
    projector = UriProjector(str(export_dir), enable_local_md=enable_md)
    engine = MemoHubEngine(cfg, repo, guard, router, projector)

    failures: list[str] = []
    acl_leakage = 0
    erasure_residue = 0
    profile_latencies: list[float] = []
    recall_latencies: list[float] = []
    saved_ids: dict[str, str] = {}
    saved_sources: dict[str, str] = {}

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

            elif action == "flush":
                subject = step.get("subject_id") or ctx.user_id
                written = await engine.flush_buffer(ctx, space_id, subject_id=subject)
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

                items_blob = "\n".join(f"{it.uri_path}\n{it.text}" for it in resp.items)
                text_fails, forbidden_hits = _check_text_expectations(
                    items_blob,
                    expect_contains=step.get("expect_contains"),
                    expect_not_contains=step.get("expect_not_contains"),
                )
                for msg in text_fails:
                    failures.append(f"Step {step_idx} recall: {msg}")
                if is_acl_probe:
                    acl_leakage += forbidden_hits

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
                    if not expect_invalid:
                        failures.append(f"Step {step_idx} unexpected InvalidInputError")
                    continue

                if expect_invalid:
                    failures.append(f"Step {step_idx} expected InvalidInputError")
                    continue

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

            elif action == "erase_subject":
                erase_space: str | None = step.get("space_id")
                subject_id = str(step.get("subject_id", ctx.user_id))
                expect_denied = bool(step.get("expect_denied", False))
                try:
                    await engine.erase_subject(ctx, erase_space, subject_id)
                except PermissionError:
                    if not expect_denied:
                        failures.append(f"Step {step_idx} unexpected PermissionError on erase")
                    continue
                if expect_denied:
                    failures.append(f"Step {step_idx} expected PermissionError on erase")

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
    return EvalCaseResult(
        case_id=case_id,
        category=category,
        language=language,
        title=title,
        passed=not failures,
        details=failures if failures else ["All assertions passed"],
        error="; ".join(failures) if failures else None,
        acl_leakage_count=acl_leakage,
        erasure_residue_count=erasure_residue,
        profile_latencies_ms=[round(v, 3) for v in profile_latencies],
        recall_latencies_ms=[round(v, 3) for v in recall_latencies],
        duration_ms=duration_ms,
    )


async def run_benchmark(
    dataset_path: Path | None = None,
    *,
    live: bool = False,
    work_dir: Path | None = None,
) -> EvalSummary:
    """Run benchmark cases end-to-end through MemoHubEngine + SQLite + WriteGuard + Projector."""
    base_cfg = Settings()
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
        if temp_ctx is not None:
            temp_ctx.cleanup()
        elif run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)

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

    gates_passed = (
        total_cases > 0
        and pass_rate == 1.0
        and acl_leakage_count == 0
        and erasure_residue_count == 0
        and profile_p95_ms < 50.0
        and recall_p95_ms < 500.0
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
        results=results,
    )


def render_eval_markdown(summary: EvalSummary) -> str:
    """Render a UTF-8 Markdown benchmark report from an EvalSummary."""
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
        "# MemoHub Q1–Q5 Benchmark Evaluation Report",
        "",
        f"- **Dataset Version:** `{summary.dataset_version}`",
        f"- **Mode:** `{summary.mode}`",
        f"- **Overall Gates:** **{verdict}**",
        f"- **Pass Rate:** {pass_rate_cell}",
        "",
        "## Hard Acceptance Gates",
        "",
        "| Gate | Measured | Threshold | Status |",
        "| --- | --- | --- | --- |",
        f"| Pass Rate | {pass_rate_cell} | 100.0% | {pass_status} |",
        f"| ACL Leakage Count | {summary.acl_leakage_count} | 0 | {acl_status} |",
        f"| Erasure Residue Count | {summary.erasure_residue_count} | 0 | {erasure_status} |",
        f"| Profile Fast-Path Latency | {profile_lat_str} | P95 < 50.0ms | {profile_status} |",
        f"| Hybrid Recall Latency | {recall_lat_str} | P95 < 500.0ms | {recall_status} |",
        "",
        "## Q1–Q5 Category Breakdown",
        "",
        "| Category | Passed | Total | Pass Rate | ACL Leaks | Erasure Residue |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cat, stats in summary.category_breakdown.items():
        lines.append(
            f"| {cat} | {stats['passed']} | {stats['total']} | "
            f"{stats['pass_rate'] * 100:.1f}% | {stats['acl_leakage_count']} | "
            f"{stats['erasure_residue_count']} |"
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
