"""TDD tests: Q1-Q16 default benchmark, Q1-Q12/Q1-Q8/Q1-Q5 compat, and 13-table erasure."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

from memohub import cli
from memohub.exceptions import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent
Q1_Q5_DATASET = REPO_ROOT / "evals" / "q1_q5_benchmark.json"
Q1_Q8_DATASET = REPO_ROOT / "evals" / "q1_q8_benchmark.json"
Q1_Q12_DATASET = REPO_ROOT / "evals" / "q1_q12_benchmark.json"
Q1_Q5_CATEGORIES = (
    "Q1_preference",
    "Q2_update",
    "Q3_temporal",
    "Q4_profile_uri_guard",
    "Q5_acl_and_erasure",
)
Q1_Q8_CATEGORIES = (
    *Q1_Q5_CATEGORIES,
    "Q6_slots_and_events",
    "Q7_review_and_retract",
    "Q8_proxy_and_fail_open",
)
Q1_Q12_CATEGORIES = (
    *Q1_Q8_CATEGORIES,
    "Q9_light_graph_and_rerank",
    "Q10_dream_consolidation",
    "Q11_reflect_drilldown",
    "Q12_tool_log_offload_and_mermaid",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


@dataclass(frozen=True)
class _MockJudgeScore:
    case_id: str
    score: float
    verdict: Literal["pass", "fail"]
    reason: str


class _MockJudgeClient:
    """Deterministic test double implementing the shared FixedJudgeClient contract."""

    def __init__(
        self,
        *,
        score: float,
        verdict: Literal["pass", "fail"],
        model_name: str = "mock-fixed-judge-v1",
        reason: str = "Mock rubric evaluation",
    ) -> None:
        self._score = score
        self._verdict = verdict
        self._model_name = model_name
        self._reason = reason
        self.calls: list[dict[str, object]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    async def score_case(
        self,
        *,
        case_id: str,
        title: str,
        category: str,
        criteria: list[str],
        observed_output: str,
    ) -> _MockJudgeScore:
        self.calls.append(
            {
                "case_id": case_id,
                "title": title,
                "category": category,
                "criteria": list(criteria),
                "observed_output": observed_output,
            }
        )
        return _MockJudgeScore(
            case_id=case_id,
            score=self._score,
            verdict=self._verdict,
            reason=self._reason,
        )


def test_benchmark_dataset_schema_and_q1_q5_backward_compatibility() -> None:
    """Verify evals/q1_q5_benchmark.json stays untouched with 40 unique bilingual cases."""
    from memohub.eval_runner import load_benchmark_dataset

    assert Q1_Q5_DATASET.is_file(), f"Missing benchmark dataset at {Q1_Q5_DATASET}"
    raw = json.loads(Q1_Q5_DATASET.read_text(encoding="utf-8"))
    assert isinstance(raw.get("version"), str) and raw["version"]
    assert isinstance(raw.get("description"), str) and raw["description"]

    cases = load_benchmark_dataset(Q1_Q5_DATASET)
    assert len(cases) == 40

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected"

    by_category: dict[str, list[dict]] = {cat: [] for cat in Q1_Q5_CATEGORIES}
    for case in cases:
        cat = case["category"]
        assert cat in by_category, f"Unexpected category {cat!r} in case {case['id']}"
        by_category[cat].append(case)

    for cat in Q1_Q5_CATEGORIES:
        cat_cases = by_category[cat]
        assert len(cat_cases) == 8, f"Expected 8 cases for {cat}, got {len(cat_cases)}"
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"Category {cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"Category {cat} missing English text"


def test_benchmark_dataset_schema_and_q1_q8_coverage() -> None:
    """Verify evals/q1_q8_benchmark.json stays untouched with 64 unique bilingual cases."""
    from memohub.eval_runner import load_benchmark_dataset

    assert Q1_Q8_DATASET.is_file(), f"Missing benchmark dataset at {Q1_Q8_DATASET}"
    raw = json.loads(Q1_Q8_DATASET.read_text(encoding="utf-8"))
    assert raw.get("version") == "2.0.0"
    assert isinstance(raw.get("description"), str) and raw["description"]

    cases = load_benchmark_dataset(Q1_Q8_DATASET)
    assert len(cases) == 64

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected in Q1-Q8 dataset"

    # First 40 cases MUST match evals/q1_q5_benchmark.json verbatim
    q1_q5_cases = load_benchmark_dataset(Q1_Q5_DATASET)
    assert cases[:40] == q1_q5_cases

    by_category: dict[str, list[dict]] = {cat: [] for cat in Q1_Q8_CATEGORIES}
    for case in cases:
        cat = case["category"]
        assert cat in by_category, f"Unexpected category {cat!r} in case {case['id']}"
        by_category[cat].append(case)

    for cat in Q1_Q8_CATEGORIES:
        cat_cases = by_category[cat]
        assert len(cat_cases) == 8, f"Expected 8 cases for {cat}, got {len(cat_cases)}"
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"Category {cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"Category {cat} missing English text"


def test_benchmark_dataset_schema_and_q1_q12_coverage() -> None:
    """Verify evals/q1_q12_benchmark.json stays untouched with 96 cases and default is Q1-Q20."""
    from memohub.eval_runner import DEFAULT_DATASET_PATH, load_benchmark_dataset

    assert DEFAULT_DATASET_PATH == Path("evals/q1_q20_benchmark.json")
    assert Q1_Q12_DATASET.is_file(), f"Missing benchmark dataset at {Q1_Q12_DATASET}"
    raw = json.loads(Q1_Q12_DATASET.read_text(encoding="utf-8"))
    assert raw.get("version") == "3.0.0"
    assert isinstance(raw.get("description"), str) and raw["description"]

    cases = load_benchmark_dataset(Q1_Q12_DATASET)
    assert len(cases) == 96

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs detected in Q1-Q12 dataset"

    # First 64 cases MUST match evals/q1_q8_benchmark.json verbatim
    q1_q8_cases = load_benchmark_dataset(Q1_Q8_DATASET)
    assert cases[:64] == q1_q8_cases

    by_category: dict[str, list[dict]] = {cat: [] for cat in Q1_Q12_CATEGORIES}
    for case in cases:
        cat = case["category"]
        assert cat in by_category, f"Unexpected category {cat!r} in case {case['id']}"
        by_category[cat].append(case)

    for cat in Q1_Q12_CATEGORIES:
        cat_cases = by_category[cat]
        assert len(cat_cases) == 8, f"Expected 8 cases for {cat}, got {len(cat_cases)}"
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob), f"Category {cat} missing Chinese text"
        assert _ASCII_WORD_RE.search(blob), f"Category {cat} missing English text"

    for v03_cat in Q1_Q12_CATEGORIES[8:]:
        langs = [c.get("language") for c in by_category[v03_cat]]
        assert langs.count("zh") == 4, f"Expected 4 zh cases for {v03_cat}, got {langs}"
        assert langs.count("en") == 4, f"Expected 4 en cases for {v03_cat}, got {langs}"


async def test_eval_runner_passes_all_40_q1_q5_cases_compat(tmp_path: Path) -> None:
    """Execute 40-case Q1-Q5 dataset explicitly for full backward compatibility."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    summary = await run_benchmark(Q1_Q5_DATASET, live=False, work_dir=tmp_path / "q1_q5_work")
    assert summary.mode == "offline"
    assert summary.total_cases == 40
    assert summary.passed_cases == 40
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert summary.gates_passed is True
    assert summary.judge_enabled is False

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q5 Benchmark Evaluation Report" in md
    for cat in Q1_Q5_CATEGORIES:
        assert cat in md


async def test_eval_runner_passes_all_64_q1_q8_cases_compat(tmp_path: Path) -> None:
    """Execute 64-case Q1-Q8 dataset explicitly for full backward compatibility."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    summary = await run_benchmark(Q1_Q8_DATASET, live=False, work_dir=tmp_path / "q1_q8_work")
    assert summary.mode == "offline"
    assert summary.dataset_version == "2.0.0"
    assert summary.total_cases == 64
    assert summary.passed_cases == 64
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert summary.gates_passed is True
    assert summary.judge_enabled is False

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q8 Benchmark Evaluation Report" in md
    for cat in Q1_Q8_CATEGORIES:
        assert cat in md


async def test_eval_runner_passes_all_96_cases_and_hard_gates(tmp_path: Path) -> None:
    """Execute explicit 96-case Q1-Q12 run_benchmark() offline in a Chinese temp directory."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    chinese_work_dir = tmp_path / "中文评测工作区"
    chinese_work_dir.mkdir(parents=True, exist_ok=True)

    summary = await run_benchmark(Q1_Q12_DATASET, live=False, work_dir=chinese_work_dir)
    assert summary.mode == "offline"
    assert summary.dataset_version == "3.0.0"
    assert summary.total_cases == 96
    assert summary.passed_cases == 96
    assert summary.pass_rate == 1.0
    assert summary.acl_leakage_count == 0
    assert summary.erasure_residue_count == 0
    assert 0.0 < summary.profile_p50_ms <= summary.profile_p95_ms < 50.0
    assert 0.0 < summary.recall_p50_ms <= summary.recall_p95_ms < 500.0
    assert summary.gates_passed is True
    assert summary.judge_enabled is False
    assert summary.judge_model is None
    assert summary.judge_mean_score is None
    assert summary.judge_pass_rate is None
    assert len(summary.results) == 96
    assert all(r.passed for r in summary.results)
    assert all(r.observed_output.strip() for r in summary.results)
    assert all(len(r.judge_criteria) >= 1 for r in summary.results)

    for cat in Q1_Q12_CATEGORIES:
        cat_stats = summary.category_breakdown[cat]
        assert cat_stats["total"] == 8
        assert cat_stats["passed"] == 8
        assert cat_stats["pass_rate"] == 1.0

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q12 Benchmark Evaluation Report" in md
    assert "13 Tables + MD" in md
    for cat in Q1_Q12_CATEGORIES:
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
        await run_benchmark(Q1_Q8_DATASET, live=True, work_dir=tmp_path / "live_fail_fast")


def test_cli_memohub_eval_json_and_markdown_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke `memohub eval --json --output` for Q1-Q16 default, Q1-Q12/Q1-Q8/Q1-Q5 compat."""
    report_path = tmp_path / "中文报告" / "eval.md"
    rc = cli.main(
        [
            "eval",
            "--json",
            "--output",
            str(report_path),
        ]
    )
    assert rc == 0

    stdout = capsys.readouterr().out
    payload = json.loads(stdout)
    assert payload["mode"] == "offline"
    assert payload["total_cases"] == 160
    assert payload["passed_cases"] == 160
    assert payload["pass_rate"] == 1.0
    assert payload["acl_leakage_count"] == 0
    assert payload["erasure_residue_count"] == 0
    assert payload["profile_p95_ms"] < 50.0
    assert payload["recall_p95_ms"] < 500.0
    assert payload["gates_passed"] is True

    assert report_path.is_file()
    report_md = report_path.read_text(encoding="utf-8")
    for cat in Q1_Q12_CATEGORIES:
        assert cat in report_md
    assert "160 / 160" in report_md or "160/160" in report_md

    # Verify explicit 96-case Q1-Q12 backward compatibility via CLI
    rc_q1_q12 = cli.main(["eval", "--dataset", str(Q1_Q12_DATASET), "--json"])
    assert rc_q1_q12 == 0
    q1_q12_payload = json.loads(capsys.readouterr().out)
    assert q1_q12_payload["total_cases"] == 96
    assert q1_q12_payload["passed_cases"] == 96
    assert q1_q12_payload["gates_passed"] is True

    # Verify explicit 64-case Q1-Q8 backward compatibility via CLI
    rc_q1_q8 = cli.main(["eval", "--dataset", str(Q1_Q8_DATASET), "--json"])
    assert rc_q1_q8 == 0
    q1_q8_payload = json.loads(capsys.readouterr().out)
    assert q1_q8_payload["total_cases"] == 64
    assert q1_q8_payload["passed_cases"] == 64
    assert q1_q8_payload["gates_passed"] is True

    # Verify explicit 40-case Q1-Q5 backward compatibility via CLI
    rc_q1_q5 = cli.main(["eval", "--dataset", str(Q1_Q5_DATASET), "--json"])
    assert rc_q1_q5 == 0
    q1_q5_payload = json.loads(capsys.readouterr().out)
    assert q1_q5_payload["total_cases"] == 40
    assert q1_q5_payload["passed_cases"] == 40
    assert q1_q5_payload["gates_passed"] is True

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

    # Verify default Markdown stdout (Q1-Q20) and Q1-Q12 / Q1-Q8 / Q1-Q5 title compatibility
    rc_md_q20 = cli.main(["eval"])
    assert rc_md_q20 == 0
    md_stdout_q20 = capsys.readouterr().out
    assert "# MemoHub Q1–Q20 Benchmark Evaluation Report" in md_stdout_q20
    assert "**PASS**" in md_stdout_q20

    rc_md_q12 = cli.main(["eval", "--dataset", str(Q1_Q12_DATASET)])
    assert rc_md_q12 == 0
    md_stdout_q12 = capsys.readouterr().out
    assert "# MemoHub Q1–Q12 Benchmark Evaluation Report" in md_stdout_q12
    assert "**PASS**" in md_stdout_q12

    rc_md_q8 = cli.main(["eval", "--dataset", str(Q1_Q8_DATASET)])
    assert rc_md_q8 == 0
    md_stdout_q8 = capsys.readouterr().out
    assert "# MemoHub Q1–Q8 Benchmark Evaluation Report" in md_stdout_q8
    assert "**PASS**" in md_stdout_q8

    rc_md_q5 = cli.main(["eval", "--dataset", str(Q1_Q5_DATASET)])
    assert rc_md_q5 == 0
    md_stdout_q5 = capsys.readouterr().out
    assert "# MemoHub Q1–Q5 Benchmark Evaluation Report" in md_stdout_q5
    assert "**PASS**" in md_stdout_q5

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

    rc = cli.main(["eval", "--dataset", str(Q1_Q8_DATASET), "--live"])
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
    assert len(load_benchmark_dataset(DEFAULT_DATASET_PATH)) == 160

    summary = await run_benchmark(work_dir=outside_dir / "work")
    assert summary.total_cases == 160
    assert summary.passed_cases == 160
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


async def test_count_erasure_residue_detects_memory_slots_and_review_queue(
    tmp_path: Path,
) -> None:
    """_count_erasure_residue MUST detect leftover rows in memory_slots and review_queue."""
    from memohub.eval_runner import _count_erasure_residue
    from memohub.models import (
        MemorySlot,
        RequestContext,
        ReviewItem,
        ReviewKind,
        ReviewStatus,
        SlotValueType,
        SpaceKind,
        SpaceRecord,
        Visibility,
    )
    from memohub.storage.sqlite_repo import SqliteRepository

    db_path = tmp_path / "erasure_9tables.db"
    export_dir = tmp_path / "md_export"
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_9tab", user_id="alice", agent_id="claude", roles=["owner"])
    carol = RequestContext(tenant_id="t_9tab", user_id="carol", agent_id="claude", roles=["owner"])

    try:
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_9tab",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await repo.ensure_space(
            carol,
            SpaceRecord(
                id="personal:carol",
                tenant_id="t_9tab",
                kind=SpaceKind.PERSONAL,
                owner_id="carol",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await repo.upsert_slot(
            alice,
            MemorySlot(
                id="slot_alice_1",
                tenant_id="t_9tab",
                space_id="personal:alice",
                subject_id="alice",
                slot_key="account.tier",
                value="pro",
                value_type=SlotValueType.STRING,
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/alice/slots/account.tier.md",
                updated_by="alice",
            ),
            expected_version=0,
        )
        await repo.upsert_slot(
            carol,
            MemorySlot(
                id="slot_carol_1",
                tenant_id="t_9tab",
                space_id="personal:carol",
                subject_id="carol",
                slot_key="account.tier",
                value="free",
                value_type=SlotValueType.STRING,
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/carol/slots/account.tier.md",
                updated_by="carol",
            ),
            expected_version=0,
        )
        await repo.create_review(
            alice,
            ReviewItem(
                id="revq_alice_1",
                tenant_id="t_9tab",
                space_id="personal:alice",
                subject_id="alice",
                kind=ReviewKind.SLOT_UPDATE,
                status=ReviewStatus.PENDING,
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/alice/slots/account.tier.md",
                target_key="account.tier",
                expected_version=1,
                payload={"proposed_value": "enterprise"},
                submitted_by="alice",
            ),
        )

        # Space-scoped check catches both memory_slots and review_queue residue
        res_scoped, details_scoped = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_9tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert res_scoped >= 2
        assert any("memory_slots" in msg for msg in details_scoped)
        assert any("review_queue" in msg for msg in details_scoped)

        # Tenant-wide check also catches memory_slots and review_queue residue
        res_wide, details_wide = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_9tab",
            subject_id="alice",
            space_id=None,
        )
        assert res_wide >= 3
        assert any("memory_slots" in msg for msg in details_wide)
        assert any("review_queue" in msg for msg in details_wide)

        # After erasing Alice's space, scoped check MUST be 0 (Carol's slot revision is NOT orphan)
        await repo.cascade_erase_subject(alice, "personal:alice", "alice")
        res_after_alice, details_after_alice = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_9tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert res_after_alice == 0, details_after_alice

        # After erasing Carol as well, tenant-wide check MUST be 0 across all 11 tables
        await repo.cascade_erase_subject(carol, None, "carol")
        res_after_all, details_after_all = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_9tab",
            subject_id="alice",
            space_id=None,
        )
        assert res_after_all == 0, details_after_all
    finally:
        await repo.close()


async def test_count_erasure_residue_11_tables_detects_entities_links_refs_and_observations(
    tmp_path: Path,
) -> None:
    """_count_erasure_residue MUST detect injected residue in entities, memory_links,
    personal/{user}/refs/, and personal/{user}/observations/ while sparing peer shared entities."""
    from memohub.eval_runner import _count_erasure_residue
    from memohub.models import (
        EntityRecord,
        LinkType,
        MemoryItem,
        MemoryLink,
        RequestContext,
        SpaceKind,
        SpaceRecord,
        Visibility,
    )
    from memohub.storage.sqlite_repo import SqliteRepository

    db_path = tmp_path / "erasure_11tables.db"
    export_dir = tmp_path / "md_export_11"
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_11tab", user_id="alice", agent_id="claude", roles=["owner"])
    bob = RequestContext(tenant_id="t_11tab", user_id="bob", agent_id="codex", roles=["member"])

    try:
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_11tab",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="team:eng",
                tenant_id="t_11tab",
                kind=SpaceKind.TEAM,
                owner_id="alice",
                default_visibility=Visibility.TEAM,
            ),
        )

        # Clean baseline -> 0 residue
        base_res, base_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert base_res == 0, base_details

        # 1. Inject leftover private entity -> MUST be detected (residue > 0)
        priv_ent = await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_alice_priv",
                tenant_id="t_11tab",
                space_id="personal:alice",
                visibility=Visibility.PRIVATE,
                owner_scope="user:alice",
                user_id="alice",
                name="AlicePrivateEntity",
                canonical_name="aliceprivateentity",
            ),
        )
        ent_res, ent_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert ent_res >= 1
        assert any("entities" in msg for msg in ent_details)

        # 2. Inject leftover dangling memory_link referencing private entity -> MUST be detected
        await repo.upsert_memory_link(
            alice,
            MemoryLink(
                id="lnk_alice_orphan",
                tenant_id="t_11tab",
                space_id="personal:alice",
                from_memory_id="mem_erased_1",
                to_memory_id="mem_erased_2",
                link_type=LinkType.ENTITY_COOCCURRENCE,
                entity_id=priv_ent.id,
            ),
        )
        lnk_res, lnk_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert lnk_res >= 2
        assert any("memory_links" in msg for msg in lnk_details)
        assert any("entities" in msg for msg in lnk_details)

        # Clean DB rows for personal:alice via cascade_erase_subject -> back to 0
        await repo.cascade_erase_subject(alice, "personal:alice", "alice")
        clean_res, clean_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert clean_res == 0, clean_details

        # 3. Inject leftover personal/alice/refs/*.md -> MUST be detected
        refs_file = export_dir / "personal" / "alice" / "refs" / "src_leftover.md"
        refs_file.parent.mkdir(parents=True, exist_ok=True)
        refs_file.write_text("# leftover ref\n", encoding="utf-8")
        refs_res, refs_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert refs_res >= 1
        assert any("refs/src_leftover.md" in msg for msg in refs_details)
        refs_file.unlink()
        refs_file.parent.rmdir()

        # 4. Inject leftover personal/alice/observations/*.md -> MUST be detected
        obs_file = export_dir / "personal" / "alice" / "observations" / "obs_leftover.md"
        obs_file.parent.mkdir(parents=True, exist_ok=True)
        obs_file.write_text("# leftover observation\n", encoding="utf-8")
        obs_res, obs_details = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert obs_res >= 1
        assert any("observations/obs_leftover.md" in msg for msg in obs_details)
        obs_file.unlink()
        obs_file.parent.rmdir()
        (export_dir / "personal" / "alice").rmdir()

        # 5. Shared team entity originally created by Alice but still referenced by Bob's live
        # memories & links MUST NOT be flagged as residue after Alice is erased from team:eng,
        # whereas an orphaned Alice team entity IS flagged!
        shared_ent = await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_shared_team",
                tenant_id="t_11tab",
                space_id="team:eng",
                visibility=Visibility.TEAM,
                owner_scope="team",
                user_id="alice",
                name="SharedTeamPlatform",
                canonical_name="sharedteamplatform",
            ),
        )
        orphan_team_ent = await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_alice_orphan_team",
                tenant_id="t_11tab",
                space_id="team:eng",
                visibility=Visibility.TEAM,
                owner_scope="team",
                user_id="alice",
                name="AliceOrphanTeamEntity",
                canonical_name="aliceorphanteamentity",
            ),
        )
        vec = [1.0] + [0.0] * 15
        for mid in ("bob_m1", "bob_m2"):
            await repo.upsert_memory(
                bob,
                MemoryItem(
                    id=mid,
                    tenant_id="t_11tab",
                    space_id="team:eng",
                    user_id="bob",
                    visibility=Visibility.TEAM,
                    uri_path=f"mem://team/eng/{mid}.md",
                    text=f"Bob owns SharedTeamPlatform component {mid}",
                    content_hash=f"h_{mid}",
                    attrs={"entity_ids": [shared_ent.id]},
                ),
                vec,
            )
        await repo.upsert_memory_link(
            bob,
            MemoryLink(
                id="lnk_bob_shared",
                tenant_id="t_11tab",
                space_id="team:eng",
                from_memory_id="bob_m1",
                to_memory_id="bob_m2",
                link_type=LinkType.ENTITY_COOCCURRENCE,
                entity_id=shared_ent.id,
            ),
        )

        # Before erasing Alice: orphan_team_ent triggers 1 entity residue (shared_ent spared)
        team_res_before, team_details_before = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="team:eng",
        )
        assert team_res_before == 1, team_details_before
        assert any("entities" in msg for msg in team_details_before)
        assert orphan_team_ent.id == "ent_alice_orphan_team"

        # After erasing Alice from team:eng -> 0 residue while Bob's shared entity & link remain!
        await repo.cascade_erase_subject(alice, "team:eng", "alice")
        team_res_after, team_details_after = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_11tab",
            subject_id="alice",
            space_id="team:eng",
        )
        assert team_res_after == 0, team_details_after
    finally:
        await repo.close()


async def test_eval_runner_judge_gate_threshold_and_acl_overlay(tmp_path: Path) -> None:
    """Mock Judge >=0.85 passes with zero leaks; <0.85 or ACL leak fails gates_passed."""
    from memohub.eval_runner import render_eval_markdown, run_benchmark

    ok_dataset = tmp_path / "judge_ok.json"
    ok_dataset.write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "description": "Mini dataset for Fixed Judge gate checks",
                "cases": [
                    {
                        "id": "J-01",
                        "category": "Q1_preference",
                        "language": "en",
                        "title": "Verify uv preference recalled accurately",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_j1",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {"action": "retain", "content": "Preference: use uv for Python deps."},
                            {"action": "flush", "expect_min_written": 1},
                            {
                                "action": "recall",
                                "query": "Python package manager",
                                "expect_contains": ["uv"],
                            },
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1. Judge mean >= 0.85 + 100% hard gates -> gates_passed=True
    high_judge = _MockJudgeClient(score=0.92, verdict="pass", reason="Exact recall match")
    summary_pass = await run_benchmark(
        ok_dataset,
        live=False,
        judge=True,
        judge_client=high_judge,
        work_dir=tmp_path / "judge_pass_work",
    )
    assert summary_pass.judge_enabled is True
    assert summary_pass.judge_model == "mock-fixed-judge-v1"
    assert summary_pass.judge_mean_score == 0.92
    assert summary_pass.judge_pass_rate == 1.0
    assert summary_pass.gates_passed is True
    assert len(high_judge.calls) == 1
    assert summary_pass.results[0].judge_score == 0.92
    assert summary_pass.results[0].judge_verdict == "pass"
    assert summary_pass.results[0].judge_reason == "Exact recall match"
    assert "uv" in summary_pass.results[0].observed_output

    md = render_eval_markdown(summary_pass)
    assert "mock-fixed-judge-v1" in md
    assert "0.92" in md

    # 2. Judge mean < 0.85 -> gates_passed=False even when deterministic pass_rate == 1.0
    low_judge = _MockJudgeClient(score=0.72, verdict="fail", reason="Below semantic bar")
    summary_low = await run_benchmark(
        ok_dataset,
        live=False,
        judge=True,
        judge_client=low_judge,
        work_dir=tmp_path / "judge_low_work",
    )
    assert summary_low.pass_rate == 1.0
    assert summary_low.judge_enabled is True
    assert summary_low.judge_mean_score == 0.72
    assert summary_low.judge_pass_rate == 0.0
    assert summary_low.gates_passed is False

    # 3. High Judge score (0.96) CANNOT override ACL leakage > 0 -> gates_passed=False
    leak_dataset = tmp_path / "judge_acl_leak.json"
    leak_dataset.write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "description": "Judge high score overlaid with ACL leak must fail gate",
                "cases": [
                    {
                        "id": "J-LEAK-01",
                        "category": "Q5_acl_and_erasure",
                        "language": "en",
                        "title": "ACL leak must override high judge score",
                        "space_id": "team:eng",
                        "actors": {
                            "alice": {
                                "tenant_id": "t_jleak",
                                "user_id": "alice",
                                "agent_id": "claude",
                                "roles": ["owner"],
                            },
                            "bob": {
                                "tenant_id": "t_jleak",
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
                                "content": "LEAK_ME_TOKEN visible to bob",
                                "visibility": "team",
                            },
                            {"action": "flush", "actor": "alice", "space_id": "team:eng"},
                            {
                                "action": "recall",
                                "actor": "bob",
                                "space_id": "team:eng",
                                "query": "LEAK_ME_TOKEN",
                                "expect_empty": True,
                                "is_acl_probe": True,
                            },
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    generous_judge = _MockJudgeClient(score=0.96, verdict="pass", reason="High score")
    summary_leak = await run_benchmark(
        leak_dataset,
        live=False,
        judge=True,
        judge_client=generous_judge,
        work_dir=tmp_path / "judge_leak_work",
    )
    assert summary_leak.acl_leakage_count > 0
    assert summary_leak.judge_mean_score == 0.96
    assert summary_leak.gates_passed is False


async def test_run_benchmark_judge_without_live_or_explicit_client_raises_configuration_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Programmatic run_benchmark(live=False, judge=True) MUST fail fast even if env is set."""
    from memohub.eval_runner import run_benchmark

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMOHUB_JUDGE_API_KEY", "sk-judge-test-key")
    monkeypatch.setenv("MEMOHUB_JUDGE_BASE_URL", "https://judge.example/v1")
    monkeypatch.setenv("MEMOHUB_JUDGE_MODEL", "judge-fixed-v1")

    mini_dataset = tmp_path / "mini.json"
    mini_dataset.write_text('{"version": "2.0.0", "cases": []}', encoding="utf-8")

    with pytest.raises(ConfigurationError, match="live=True"):
        await run_benchmark(mini_dataset, live=False, judge=True, work_dir=tmp_path / "work")
