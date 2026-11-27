"""Week 4 Task 3 TDD tests: 40-question bilingual Q1-Q5 benchmark & eval runner."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from memohub import cli
from memohub.exceptions import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET = REPO_ROOT / "evals" / "q1_q5_benchmark.json"
REQUIRED_CATEGORIES = (
    "Q1_preference",
    "Q2_update",
    "Q3_temporal",
    "Q4_profile_uri_guard",
    "Q5_acl_and_erasure",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def test_benchmark_dataset_schema_and_q1_q5_coverage() -> None:
    """Verify evals/q1_q5_benchmark.json has exact 40 unique bilingual cases across Q1-Q5."""
    from memohub.eval_runner import load_benchmark_dataset

    assert DEFAULT_DATASET.is_file(), f"Missing benchmark dataset at {DEFAULT_DATASET}"
    raw = json.loads(DEFAULT_DATASET.read_text(encoding="utf-8"))
    assert isinstance(raw.get("version"), str) and raw["version"]
    assert isinstance(raw.get("description"), str) and raw["description"]

    cases = load_benchmark_dataset(DEFAULT_DATASET)
    assert 30 <= len(cases) <= 50
    assert len(cases) == 40

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected"

    by_category: dict[str, list[dict]] = {cat: [] for cat in REQUIRED_CATEGORIES}
    for case in cases:
        cat = case["category"]
        assert cat in by_category, f"Unexpected category {cat!r} in case {case['id']}"
        by_category[cat].append(case)

    for cat in REQUIRED_CATEGORIES:
        cat_cases = by_category[cat]
        assert len(cat_cases) == 8, f"Expected 8 cases for {cat}, got {len(cat_cases)}"
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"Category {cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"Category {cat} missing English text"


async def test_eval_runner_passes_all_40_cases_and_hard_gates(tmp_path: Path) -> None:
    """Execute run_benchmark() offline in a Chinese temp directory and assert all hard gates."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    chinese_work_dir = tmp_path / "中文评测工作区"
    chinese_work_dir.mkdir(parents=True, exist_ok=True)

    summary = await run_benchmark(DEFAULT_DATASET, live=False, work_dir=chinese_work_dir)
    assert summary.mode == "offline"
    assert summary.total_cases == 40
    assert summary.passed_cases == 40
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert 0.0 < summary.profile_p50_ms <= summary.profile_p95_ms < 50.0
    assert 0.0 < summary.recall_p50_ms <= summary.recall_p95_ms < 500.0
    assert summary.gates_passed is True
    assert len(summary.results) == 40
    assert all(r.passed for r in summary.results)

    for cat in REQUIRED_CATEGORIES:
        cat_stats = summary.category_breakdown[cat]
        assert cat_stats["total"] == 8
        assert cat_stats["passed"] == 8
        assert cat_stats["pass_rate"] == 1.0

    md = render_eval_markdown(summary)
    for cat in REQUIRED_CATEGORIES:
        assert cat in md
    assert "PASS" in md

    # Temp artifacts inside Chinese work_dir must be cleaned up cleanly
    assert list(chinese_work_dir.iterdir()) == []


async def test_eval_runner_live_mode_fails_fast_without_api_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify run_benchmark(live=True) raises ConfigurationError when API keys are missing."""
    from memohub.eval_runner import run_benchmark

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", "")
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", "")

    with pytest.raises(ConfigurationError):
        await run_benchmark(DEFAULT_DATASET, live=True, work_dir=tmp_path / "live_fail_fast")


def test_cli_memohub_eval_json_and_markdown_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke `memohub eval --json --output <tmp>/中文报告/eval.md` and gate failure exit 1."""
    report_path = tmp_path / "中文报告" / "eval.md"
    rc = cli.main(
        [
            "eval",
            "--dataset",
            str(DEFAULT_DATASET),
            "--json",
            "--output",
            str(report_path),
        ]
    )
    assert rc == 0

    stdout = capsys.readouterr().out
    payload = json.loads(stdout)
    assert payload["mode"] == "offline"
    assert payload["total_cases"] == 40
    assert payload["passed_cases"] == 40
    assert payload["pass_rate"] == 1.0
    assert payload["acl_leakage_count"] == 0
    assert payload["erasure_residue_count"] == 0
    assert payload["profile_p95_ms"] < 50.0
    assert payload["recall_p95_ms"] < 500.0
    assert payload["gates_passed"] is True

    assert report_path.is_file()
    report_md = report_path.read_text(encoding="utf-8")
    for cat in REQUIRED_CATEGORIES:
        assert cat in report_md
    assert "40 / 40" in report_md or "40/40" in report_md

    # Verify failing gate causes non-zero exit code 1
    bad_dataset = tmp_path / "bad_benchmark.json"
    bad_dataset.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "description": "Synthetic failing gate test",
                "cases": [
                    {
                        "id": "Q1-FAIL-01",
                        "category": "Q1_preference",
                        "language": "en",
                        "title": "Synthetic mismatch must fail gate",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_bad",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {
                                "action": "retain",
                                "content": "Preference: use pytest for testing.",
                            },
                            {"action": "flush"},
                            {
                                "action": "recall",
                                "query": "testing framework",
                                "expect_contains": ["NONEXISTENT_EXPECTATION_XYZ"],
                            },
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rc_fail = cli.main(["eval", "--dataset", str(bad_dataset), "--json"])
    assert rc_fail == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["gates_passed"] is False
    assert fail_payload["passed_cases"] == 0

    # Verify default Markdown stdout (without --json) and missing dataset exit 2
    rc_md = cli.main(["eval", "--dataset", str(DEFAULT_DATASET)])
    assert rc_md == 0
    md_stdout = capsys.readouterr().out
    assert "# MemoHub Q1–Q5 Benchmark Evaluation Report" in md_stdout
    assert "**PASS**" in md_stdout

    rc_missing = cli.main(["eval", "--dataset", str(tmp_path / "missing_dataset.json")])
    assert rc_missing == 2
    assert "not found" in capsys.readouterr().err.lower()


def test_cli_memohub_eval_live_missing_keys_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke `memohub eval --live` without API keys and verify fail-fast non-zero exit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", "")
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", "")

    rc = cli.main(["eval", "--dataset", str(DEFAULT_DATASET), "--live"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "MEMOHUB_" in err
