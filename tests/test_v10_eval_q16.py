"""TDD suite for MemoHub v1.0-M4: 128-case bilingual Q1-Q16 enterprise benchmark."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from memohub import cli

REPO_ROOT = Path(__file__).resolve().parent.parent
Q1_Q5_DATASET = REPO_ROOT / "evals" / "q1_q5_benchmark.json"
Q1_Q8_DATASET = REPO_ROOT / "evals" / "q1_q8_benchmark.json"
Q1_Q12_DATASET = REPO_ROOT / "evals" / "q1_q12_benchmark.json"
Q1_Q16_DATASET = REPO_ROOT / "evals" / "q1_q16_benchmark.json"

Q1_Q12_CATEGORIES = (
    "Q1_preference",
    "Q2_update",
    "Q3_temporal",
    "Q4_profile_uri_guard",
    "Q5_acl_and_erasure",
    "Q6_slots_and_events",
    "Q7_review_and_retract",
    "Q8_proxy_and_fail_open",
    "Q9_light_graph_and_rerank",
    "Q10_dream_consolidation",
    "Q11_reflect_drilldown",
    "Q12_tool_log_offload_and_mermaid",
)
Q13_Q16_CATEGORIES = (
    "Q13_cold_archive_rehydration",
    "Q14_rtbf_crypto_erasure_cert",
    "Q15_quotas_and_cost_ledger",
    "Q16_distributed_cache_and_lock",
)
Q1_Q16_CATEGORIES = (*Q1_Q12_CATEGORIES, *Q13_Q16_CATEGORIES)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def test_q1_q16_dataset_schema_bilingual_balance_and_verbatim_q1_q12_preservation() -> None:
    """Verify evals/q1_q16_benchmark.json has 128 cases, version 4.0.0, 16x8, and 4zh+4en new."""
    from memohub.eval_runner import DEFAULT_DATASET_PATH, load_benchmark_dataset

    assert DEFAULT_DATASET_PATH == Path("evals/q1_q16_benchmark.json")
    assert Q1_Q16_DATASET.is_file(), f"Missing benchmark dataset at {Q1_Q16_DATASET}"

    raw = json.loads(Q1_Q16_DATASET.read_text(encoding="utf-8"))
    assert raw.get("version") == "4.0.0"
    assert isinstance(raw.get("description"), str) and raw["description"].strip()

    cases = load_benchmark_dataset(Q1_Q16_DATASET)
    assert len(cases) == 128

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected in Q1-Q16 dataset"

    # First 96 cases MUST match evals/q1_q12_benchmark.json verbatim
    q1_q12_cases = load_benchmark_dataset(Q1_Q12_DATASET)
    assert len(q1_q12_cases) == 96
    assert cases[:96] == q1_q12_cases

    by_category: dict[str, list[dict]] = {cat: [] for cat in Q1_Q16_CATEGORIES}
    for case in cases:
        cat = case["category"]
        assert cat in by_category, f"Unexpected category {cat!r} in case {case['id']}"
        by_category[cat].append(case)

    for cat in Q1_Q16_CATEGORIES:
        cat_cases = by_category[cat]
        assert len(cat_cases) == 8, f"Expected 8 cases for {cat}, got {len(cat_cases)}"
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"Category {cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"Category {cat} missing English text"

    for v10_cat in Q13_Q16_CATEGORIES:
        langs = [c.get("language") for c in by_category[v10_cat]]
        assert langs.count("zh") == 4, f"Expected 4 zh cases for {v10_cat}, got {langs}"
        assert langs.count("en") == 4, f"Expected 4 en cases for {v10_cat}, got {langs}"
        prefix = v10_cat.split("_", 1)[0]
        expected_ids = [f"{prefix}-{idx:02d}" for idx in range(1, 9)]
        assert [c["id"] for c in by_category[v10_cat]] == expected_ids


async def test_eval_runner_default_passes_all_128_q1_q16_cases_and_hard_gates(
    tmp_path: Path,
) -> None:
    """Default offline run_benchmark() passes 128/128 Q1-Q16 cases with zero leaks/residue."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    work_dir = tmp_path / "中文企业评测工作区"
    work_dir.mkdir(parents=True, exist_ok=True)

    summary = await run_benchmark(live=False, work_dir=work_dir)
    assert summary.mode == "offline"
    assert summary.dataset_version == "4.0.0"
    assert summary.total_cases == 128
    assert summary.passed_cases == 128, [
        (r.case_id, r.error) for r in summary.results if not r.passed
    ]
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert 0.0 < summary.profile_p50_ms <= summary.profile_p95_ms < 50.0
    assert 0.0 < summary.recall_p50_ms <= summary.recall_p95_ms < 500.0
    assert summary.gates_passed is True
    assert len(summary.results) == 128
    assert all(r.passed for r in summary.results)
    assert all(r.observed_output.strip() for r in summary.results)
    assert all(len(r.judge_criteria) >= 1 for r in summary.results)

    for cat in Q1_Q16_CATEGORIES:
        stats = summary.category_breakdown[cat]
        assert stats["total"] == 8
        assert stats["passed"] == 8
        assert stats["pass_rate"] == 1.0
        assert stats["acl_leakage_count"] == 0
        assert stats["erasure_residue_count"] == 0

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q16 Benchmark Evaluation Report" in md
    assert "13 Tables + MD" in md
    assert "128 / 128" in md
    for cat in Q1_Q16_CATEGORIES:
        assert cat in md

    assert list(work_dir.iterdir()) == []


async def test_eval_runner_preserves_96_64_40_explicit_backward_compatibility(
    tmp_path: Path,
) -> None:
    """Explicit q1_q12 (96), q1_q8 (64), and q1_q5 (40) datasets all stay 100% green."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    for dataset_path, expected_total, expected_version, expected_header in (
        (Q1_Q12_DATASET, 96, "3.0.0", "# MemoHub Q1–Q12 Benchmark Evaluation Report"),
        (Q1_Q8_DATASET, 64, "2.0.0", "# MemoHub Q1–Q8 Benchmark Evaluation Report"),
        (Q1_Q5_DATASET, 40, "1.0.0", "# MemoHub Q1–Q5 Benchmark Evaluation Report"),
    ):
        summary = await run_benchmark(
            dataset_path,
            live=False,
            work_dir=tmp_path / f"compat_{expected_total}",
        )
        assert summary.dataset_version == expected_version
        assert summary.total_cases == expected_total
        assert summary.passed_cases == expected_total
        assert summary.pass_rate == 1.0
        assert summary.acl_leakage_count == 0
        assert summary.erasure_residue_count == 0
        assert summary.gates_passed is True
        md = render_eval_markdown(summary)
        assert expected_header in md


def test_cli_default_eval_runs_128_and_explicit_compat_runs_96_64_40(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI `memohub eval --json` defaults to 128/128 and supports explicit 96/64/40 runs."""
    parser = cli.build_parser()
    eval_help = parser.format_help()
    assert "eval" in eval_help

    rc_default = cli.main(["eval", "--json"])
    assert rc_default == 0
    payload_128 = json.loads(capsys.readouterr().out)
    assert payload_128["dataset_version"] == "4.0.0"
    assert payload_128["total_cases"] == 128
    assert payload_128["passed_cases"] == 128
    assert payload_128["pass_rate"] == 1.0
    assert payload_128["acl_leakage_count"] == 0
    assert payload_128["erasure_residue_count"] == 0
    assert payload_128["gates_passed"] is True

    for dataset_path, expected_total in (
        (Q1_Q12_DATASET, 96),
        (Q1_Q8_DATASET, 64),
        (Q1_Q5_DATASET, 40),
    ):
        rc = cli.main(["eval", "--dataset", str(dataset_path), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["total_cases"] == expected_total
        assert payload["passed_cases"] == expected_total
        assert payload["gates_passed"] is True
