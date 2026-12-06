"""TDD suite for MemoHub v1.2-M4: 192-case Q1-Q24 default benchmark & 6-suite compatibility."""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

from memohub.eval_diagnoser import ALL_ATTRIBUTION_BUCKETS
from memohub.eval_runner import (
    DEFAULT_DATASET_PATH,
    load_benchmark_dataset,
    render_eval_markdown,
    run_benchmark,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
Q1_Q5_DATASET = REPO_ROOT / "evals" / "q1_q5_benchmark.json"
Q1_Q8_DATASET = REPO_ROOT / "evals" / "q1_q8_benchmark.json"
Q1_Q12_DATASET = REPO_ROOT / "evals" / "q1_q12_benchmark.json"
Q1_Q16_DATASET = REPO_ROOT / "evals" / "q1_q16_benchmark.json"
Q1_Q20_DATASET = REPO_ROOT / "evals" / "q1_q20_benchmark.json"
Q1_Q24_DATASET = REPO_ROOT / "evals" / "q1_q24_benchmark.json"

Q21_Q24_CATEGORIES = (
    "Q21_multimodal_attachments_and_encryption",
    "Q22_sync_ledger_watch_git_and_tombstone",
    "Q23_cloudevents_and_github_feishu_sync",
    "Q24_console_v12_and_mcp_15_tools",
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_WIN_DRIVE_RE = re.compile(r"\b[A-Za-z]:\\")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def test_q1_q24_dataset_schema_bilingual_balance_verbatim_q1_q20_and_hygiene() -> None:
    """evals/q1_q24_benchmark.json is default v6.0.0, 192 cases, verbatim Q1-Q20 + 4zh/4en new."""
    assert DEFAULT_DATASET_PATH == Path("evals/q1_q24_benchmark.json")
    assert Q1_Q24_DATASET.is_file()

    raw_text = Q1_Q24_DATASET.read_text(encoding="utf-8")
    assert not _WIN_DRIVE_RE.search(raw_text), "Windows drive path detected in Q1-Q24 JSON"
    for match in _IPV4_RE.finditer(raw_text):
        try:
            ip_obj = ipaddress.ip_address(match.group(0))
        except ValueError:
            continue
        assert (
            ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved
        ), f"Public IPv4 address leaked into Q1-Q24 benchmark JSON: {match.group(0)}"

    raw = json.loads(raw_text)
    assert raw.get("version") == "6.0.0"
    assert isinstance(raw.get("description"), str) and raw["description"].strip()

    cases = load_benchmark_dataset(Q1_Q24_DATASET)
    assert len(cases) == 192

    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected in Q1-Q24"

    q1_q20_cases = load_benchmark_dataset(Q1_Q20_DATASET)
    assert len(q1_q20_cases) == 160
    assert cases[:160] == q1_q20_cases

    by_cat: dict[str, list[dict]] = {}
    for c in cases[160:]:
        by_cat.setdefault(c["category"], []).append(c)

    assert tuple(by_cat.keys()) == Q21_Q24_CATEGORIES
    for cat in Q21_Q24_CATEGORIES:
        cat_cases = by_cat[cat]
        assert len(cat_cases) == 8, f"{cat} expected 8 cases, got {len(cat_cases)}"
        langs = [c.get("language") for c in cat_cases]
        assert langs.count("zh") == 4, f"{cat} expected 4 zh, got {langs}"
        assert langs.count("en") == 4, f"{cat} expected 4 en, got {langs}"
        prefix = cat.split("_", 1)[0]
        assert [c["id"] for c in cat_cases] == [f"{prefix}-{idx:02d}" for idx in range(1, 9)]
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"{cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"{cat} missing English text"


async def test_eval_runner_default_passes_all_192_q1_q24_cases_with_diagnose(
    tmp_path: Path,
) -> None:
    """Default offline run_benchmark(diagnose=True) passes 192/192 with 0 leaks & 0 residue."""
    work_dir = tmp_path / "中文v12评测工作区"
    work_dir.mkdir(parents=True, exist_ok=True)

    summary = await run_benchmark(live=False, work_dir=work_dir, diagnose=True)
    assert summary.mode == "offline"
    assert summary.dataset_version == "6.0.0"
    assert summary.total_cases == 192
    assert summary.passed_cases == 192, [
        (r.case_id, r.error) for r in summary.results if not r.passed
    ]
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert 0.0 < summary.profile_p50_ms <= summary.profile_p95_ms < 50.0
    assert 0.0 < summary.recall_p50_ms <= summary.recall_p95_ms < 500.0
    assert summary.gates_passed is True
    assert summary.diagnosis is not None
    assert summary.diagnosis.total_failed == 0
    assert all(summary.diagnosis.bucket_counts[b] == 0 for b in ALL_ATTRIBUTION_BUCKETS)
    assert all("last_action" in r.diagnostic_trace for r in summary.results)

    for cat in Q21_Q24_CATEGORIES:
        stats = summary.category_breakdown[cat]
        assert stats["total"] == 8
        assert stats["passed"] == 8
        assert stats["pass_rate"] == 1.0
        assert stats["acl_leakage_count"] == 0
        assert stats["erasure_residue_count"] == 0

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q24 Benchmark Evaluation Report" in md
    assert "25 Tables + MD" in md
    assert "192 / 192" in md
    assert "## Failure Attribution Diagnosis (`--diagnose`)" in md
    for cat in Q21_Q24_CATEGORIES:
        assert cat in md
    assert list(work_dir.iterdir()) == []


async def test_eval_runner_preserves_all_five_historical_benchmark_suites(
    tmp_path: Path,
) -> None:
    """Explicit q1_q20 (160), q1_q16 (128), q1_q12 (96), q1_q8 (64), and q1_q5 (40) stay 100%."""
    for dataset_path, expected_total, expected_ver, expected_header, expected_tbl_label in (
        (
            Q1_Q20_DATASET,
            160,
            "5.0.0",
            "# MemoHub Q1–Q20 Benchmark Evaluation Report",
            "22 Tables + MD",
        ),
        (
            Q1_Q16_DATASET,
            128,
            "4.0.0",
            "# MemoHub Q1–Q16 Benchmark Evaluation Report",
            "13 Tables + MD",
        ),
        (
            Q1_Q12_DATASET,
            96,
            "3.0.0",
            "# MemoHub Q1–Q12 Benchmark Evaluation Report",
            "13 Tables + MD",
        ),
        (
            Q1_Q8_DATASET,
            64,
            "2.0.0",
            "# MemoHub Q1–Q8 Benchmark Evaluation Report",
            "13 Tables + MD",
        ),
        (
            Q1_Q5_DATASET,
            40,
            "1.0.0",
            "# MemoHub Q1–Q5 Benchmark Evaluation Report",
            "13 Tables + MD",
        ),
    ):
        summary = await run_benchmark(
            dataset_path,
            live=False,
            work_dir=tmp_path / f"compat_{expected_total}",
        )
        assert summary.dataset_version == expected_ver
        assert summary.total_cases == expected_total
        assert summary.passed_cases == expected_total, [
            (r.case_id, r.error) for r in summary.results if not r.passed
        ]
        assert summary.acl_leakage_count == 0
        assert summary.erasure_residue_count == 0
        assert summary.gates_passed is True
        md = render_eval_markdown(summary)
        assert expected_header in md
        assert expected_tbl_label in md
