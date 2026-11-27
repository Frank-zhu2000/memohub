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


async def test_eval_runner_default_dataset_resolves_outside_repo_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify resolve_dataset_path(DEFAULT_DATASET_PATH) and run_benchmark() work outside repo."""
    from memohub.eval_runner import (
        DEFAULT_DATASET_PATH,
        load_benchmark_dataset,
        resolve_dataset_path,
        run_benchmark,
    )

    outside_dir = tmp_path / "outside_cwd"
    outside_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(outside_dir)

    resolved = resolve_dataset_path(DEFAULT_DATASET_PATH)
    assert resolved.is_file()
    assert len(load_benchmark_dataset(DEFAULT_DATASET_PATH)) == 40

    summary = await run_benchmark(work_dir=outside_dir / "work")
    assert summary.total_cases == 40
    assert summary.passed_cases == 40
    assert summary.gates_passed is True


def test_eval_runner_isolates_per_case_exceptions_and_writes_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mid-step per-case exceptions record passed=False, allow subsequent cases, and exit 1."""
    dataset_path = tmp_path / "mid_step_error.json"
    report_path = tmp_path / "error_report.md"
    escaped_sentinel = tmp_path / "escaped_file.txt"
    dataset_path.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "description": "Mid-step exception isolation + safe case_dir check",
                "cases": [
                    {
                        "id": "../escape_attempt",
                        "category": "Q3_temporal",
                        "language": "en",
                        "title": "Missing saved_ids reference + bad valid_to",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_err_1",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {
                                "action": "invalidate",
                                "memory_ref": "nonexistent_ref",
                                "valid_to": "2026-01-01T00:00:00Z",
                            }
                        ],
                    },
                    {
                        "id": "ERR-02",
                        "category": "Q4_profile_uri_guard",
                        "language": "en",
                        "title": "Missing persona.md raises FileNotFoundError inside case",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_err_2",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {
                                "action": "edit_personal_md_and_sync",
                                "subject_id": "alice",
                                "append_static": ["should fail cleanly"],
                            }
                        ],
                    },
                    {
                        "id": "OK-03",
                        "category": "Q1_preference",
                        "language": "en",
                        "title": "Subsequent healthy case still runs and passes",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_ok_3",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {"action": "retain", "content": "Preference: keep tests fast."},
                            {"action": "flush", "expect_min_written": 1},
                            {
                                "action": "recall",
                                "query": "keep tests fast",
                                "expect_contains": ["keep tests fast"],
                            },
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "eval",
            "--dataset",
            str(dataset_path),
            "--json",
            "--output",
            str(report_path),
        ]
    )
    assert rc == 1
    assert not escaped_sentinel.exists()

    payload = json.loads(capsys.readouterr().out)
    assert payload["total_cases"] == 3
    assert payload["passed_cases"] == 1
    assert payload["gates_passed"] is False
    assert payload["results"][0]["passed"] is False
    assert "KeyError" in (payload["results"][0]["error"] or "")
    assert payload["results"][1]["passed"] is False
    assert "FileNotFoundError" in (payload["results"][1]["error"] or "")
    assert payload["results"][2]["passed"] is True

    assert report_path.is_file()
    md = report_path.read_text(encoding="utf-8")
    assert "ERR-02" in md
    assert "FAIL" in md


async def test_eval_runner_counts_acl_leak_and_erasure_residue_gates(tmp_path: Path) -> None:
    """Injected ACL leak probe and residue probe must increment counts and fail gates."""
    from memohub.eval_runner import run_benchmark

    dataset_path = tmp_path / "leak_and_residue.json"
    dataset_path.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "description": "Negative gate verification for ACL leak and erasure residue",
                "cases": [
                    {
                        "id": "LEAK-01",
                        "category": "Q5_acl_and_erasure",
                        "language": "en",
                        "title": "Injected unexpected visibility triggers acl_leakage_count",
                        "space_id": "team:eng",
                        "actors": {
                            "alice": {
                                "tenant_id": "t_leak",
                                "user_id": "alice",
                                "agent_id": "claude",
                                "roles": ["owner"],
                            },
                            "bob": {
                                "tenant_id": "t_leak",
                                "user_id": "bob",
                                "agent_id": "bob-agent",
                                "roles": ["member"],
                            },
                        },
                        "steps": [
                            {
                                "action": "ensure_space",
                                "actor": "alice",
                                "space_id": "team:eng",
                                "kind": "team",
                                "owner_id": "alice",
                            },
                            {
                                "action": "grant_acl",
                                "actor": "alice",
                                "space_id": "team:eng",
                                "principal_id": "bob",
                                "permission": "read",
                            },
                            {
                                "action": "retain",
                                "actor": "alice",
                                "space_id": "team:eng",
                                "content": "SECRET_LEAK_TOKEN visible to granted reader",
                                "visibility": "team",
                            },
                            {"action": "flush", "actor": "alice", "space_id": "team:eng"},
                            {
                                "action": "recall",
                                "actor": "bob",
                                "space_id": "team:eng",
                                "query": "SECRET_LEAK_TOKEN",
                                "expect_empty": True,
                                "expect_not_contains": ["SECRET_LEAK_TOKEN"],
                                "is_acl_probe": True,
                            },
                        ],
                    },
                    {
                        "id": "RES-01",
                        "category": "Q5_acl_and_erasure",
                        "language": "en",
                        "title": "Skipping erasure triggers erasure_residue_count > 0",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_res",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {
                                "action": "retain",
                                "content": "RESIDUE_FACT persisted in DB and MD",
                            },
                            {"action": "flush", "expect_min_written": 1},
                            {
                                "action": "verify_erasure_zero_residue",
                                "tenant_id": "t_res",
                                "space_id": "personal:alice",
                                "subject_id": "alice",
                            },
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    summary = await run_benchmark(dataset_path, live=False, work_dir=tmp_path / "gate_work")
    assert summary.total_cases == 2
    assert summary.passed_cases == 0
    assert summary.acl_leakage_count > 0
    assert summary.erasure_residue_count > 0
    assert summary.gates_passed is False
