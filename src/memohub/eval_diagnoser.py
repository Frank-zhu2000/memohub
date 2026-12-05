"""Deterministic 4-bucket failure attribution diagnoser for MemoHub benchmarks (v1.1-M4).

Strictly read-only diagnostic attribution — never modifies code or triggers autonomous loops.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

AttributionBucket = Literal[
    "extraction_miss",
    "retrieval_ranking_miss",
    "temporal_or_acl_filter",
    "synthesis_or_citation_error",
]

ALL_ATTRIBUTION_BUCKETS: tuple[AttributionBucket, ...] = (
    "extraction_miss",
    "retrieval_ranking_miss",
    "temporal_or_acl_filter",
    "synthesis_or_citation_error",
)


class CaseDiagnosis(BaseModel):
    """Deterministic root-cause attribution for a single failed evaluation case."""

    case_id: str
    category: str
    bucket: AttributionBucket
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    recommendation: str


class EvalDiagnosisReport(BaseModel):
    """Aggregated failure attribution report attached to EvalSummary when --diagnose is enabled."""

    total_failed: int = 0
    bucket_counts: dict[str, int] = Field(
        default_factory=lambda: {b: 0 for b in ALL_ATTRIBUTION_BUCKETS}
    )
    diagnoses: list[CaseDiagnosis] = Field(default_factory=list)


_TEMPORAL_ACL_HINTS: tuple[str, ...] = (
    "acl",
    "leak",
    "403",
    "401",
    "permission",
    "forbidden",
    "scoped",
    "rls",
    "as_of",
    "valid_to",
    "expired",
    "temporal",
    "erasure",
    "residue",
    "crypto_shred",
    "stranded s3",
    "private",
    "unauthorized",
)
_EXTRACTION_HINTS: tuple[str, ...] = (
    "flush",
    "extract",
    "written=",
    "expected_min_written",
    "prompt_version",
    "re_extract",
    "slot",
    "profile",
    "source",
    "writeblocked",
    "writeguard",
    "pii",
)
_SYNTHESIS_HINTS: tuple[str, ...] = (
    "reflect",
    "citation",
    "cited",
    "mental_model",
    "mental model",
    "observation",
    "dream",
    "compact",
    "certificate",
    "tamper",
    "otel",
    "trace",
    "mermaid",
    "metrics",
    "judge",
)
_RETRIEVAL_HINTS: tuple[str, ...] = (
    "recall",
    "grep",
    "resource",
    "chunk",
    "rank",
    "top_k",
    "expected substring",
    "missing expected",
    "not found in recall",
    "dedup",
    "session_id",
    "max_per_source",
    "intent_route",
    "rerank",
)


def classify_case_failure(case_result: Any) -> CaseDiagnosis:
    """Classify a single failed EvalCaseResult into one of four deterministic buckets."""
    case_id = str(getattr(case_result, "case_id", "unknown"))
    category = str(getattr(case_result, "category", "unknown"))
    error = str(getattr(case_result, "error", "") or "")
    details = list(getattr(case_result, "details", []) or [])
    observed = str(getattr(case_result, "observed_output", "") or "")
    acl_leaks = int(getattr(case_result, "acl_leakage_count", 0) or 0)
    residue = int(getattr(case_result, "erasure_residue_count", 0) or 0)
    diag_meta: dict[str, Any] = dict(getattr(case_result, "diagnostic_trace", {}) or {})

    combined = f"{error}\n" + "\n".join(str(d) for d in details)
    lowered = combined.lower()
    evidence: list[str] = []
    if error:
        evidence.append(f"error: {error[:240]}")
    if diag_meta:
        evidence.append(
            "trace: "
            + ", ".join(f"{k}={v}" for k, v in sorted(diag_meta.items()) if v is not None)
        )

    # Rule 1: Hard security / ACL / erasure / bi-temporal filtering failures
    if acl_leaks > 0 or residue > 0 or any(tok in lowered for tok in _TEMPORAL_ACL_HINTS):
        if acl_leaks > 0:
            evidence.append(f"acl_leakage_count={acl_leaks}")
        if residue > 0:
            evidence.append(f"erasure_residue_count={residue}")
        return CaseDiagnosis(
            case_id=case_id,
            category=category,
            bucket="temporal_or_acl_filter",
            confidence=0.95 if (acl_leaks > 0 or residue > 0) else 0.85,
            evidence=evidence,
            recommendation=(
                "Inspect SQL WHERE ACL predicates, PG FORCE RLS policies, scoped_space_id guards, "
                "or bi-temporal [valid_from, valid_to) half-open bounds in storage/repo & engine."
            ),
        )

    # Rule 2: Telemetry directly shows L0 sources retained with 0 extracted L1 items
    sources_cnt = int(diag_meta.get("sources_count", 0) or 0)
    active_cnt = int(diag_meta.get("active_items_count", 0) or 0)
    revisions_cnt = int(diag_meta.get("revisions_count", 0) or 0)
    if (sources_cnt > 0 and active_cnt == 0 and "flush" in observed.lower()) or any(
        tok in lowered for tok in _EXTRACTION_HINTS
    ):
        evidence.append(
            f"sources={sources_cnt}, active_items={active_cnt}, revisions={revisions_cnt}"
        )
        return CaseDiagnosis(
            case_id=case_id,
            category=category,
            bucket="extraction_miss",
            confidence=0.9 if (sources_cnt > 0 and active_cnt == 0) else 0.8,
            evidence=evidence,
            recommendation=(
                "Inspect L0 memory_sources, WriteGuard redaction/blocking rules, prompt_version, "
                "and ExtractionBufferWorker conflict/dedup logic."
            ),
        )

    # Rule 3: Synthesis, citation, consolidation, compaction, certificate, or tracing errors
    if any(tok in lowered for tok in _SYNTHESIS_HINTS):
        return CaseDiagnosis(
            case_id=case_id,
            category=category,
            bucket="synthesis_or_citation_error",
            confidence=0.85,
            evidence=evidence,
            recommendation=(
                "Inspect Reflect integer citation mapping, Dream/Mental Model synthesis, "
                "compaction stubs, certificate verification, or OTLP span filtering."
            ),
        )

    # Rule 4: Default / explicit retrieval & ranking miss when items exist but were not returned
    if any(tok in lowered for tok in _RETRIEVAL_HINTS) or active_cnt > 0:
        return CaseDiagnosis(
            case_id=case_id,
            category=category,
            bucket="retrieval_ranking_miss",
            confidence=0.85,
            evidence=evidence,
            recommendation=(
                "Inspect jieba FTS tokenization, vector+BM25 RRF fusion, query_router intent/"
                "time-window boosts, session_id dedup, or max_per_source diversity caps."
            ),
        )

    return CaseDiagnosis(
        case_id=case_id,
        category=category,
        bucket="synthesis_or_citation_error",
        confidence=0.6,
        evidence=evidence or ["no specific failure token matched"],
        recommendation="Review full case observed_output and step expectations.",
    )


def diagnose_eval_summary(summary: Any) -> EvalDiagnosisReport:
    """Analyze all failed cases in an EvalSummary into deterministic 4-bucket attributions."""
    counts: dict[str, int] = {b: 0 for b in ALL_ATTRIBUTION_BUCKETS}
    diagnoses: list[CaseDiagnosis] = []
    for res in getattr(summary, "results", []) or []:
        if getattr(res, "passed", True):
            continue
        diag = classify_case_failure(res)
        diagnoses.append(diag)
        counts[diag.bucket] = counts.get(diag.bucket, 0) + 1
    return EvalDiagnosisReport(
        total_failed=len(diagnoses),
        bucket_counts=counts,
        diagnoses=diagnoses,
    )


def render_diagnosis_markdown(report: EvalDiagnosisReport) -> str:
    """Render deterministic Markdown section for Failure Attribution Diagnosis."""
    lines: list[str] = [
        "",
        "## Failure Attribution Diagnosis (`--diagnose`)",
        "",
        f"- **Total Failed Cases Analyzed:** `{report.total_failed}`",
        "",
        "| Root-Cause Bucket | Count |",
        "| --- | ---: |",
    ]
    for bucket in ALL_ATTRIBUTION_BUCKETS:
        lines.append(f"| `{bucket}` | {report.bucket_counts.get(bucket, 0)} |")

    if report.diagnoses:
        lines.extend(
            [
                "",
                "| Case ID | Category | Bucket | Confidence | Recommendation |",
                "| --- | --- | --- | ---: | --- |",
            ]
        )
        for item in report.diagnoses:
            rec = item.recommendation.replace("|", "/")
            lines.append(
                f"| {item.case_id} | {item.category} | `{item.bucket}` | "
                f"{item.confidence:.2f} | {rec} |"
            )
    else:
        lines.extend(["", "_All cases passed — zero failures to attribute._"])
    return "\n".join(lines)
