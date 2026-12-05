"""TDD suite for MemoHub v1.1-M4: 160-case Q1-Q20 benchmark, MemoryBench adapter & Diagnoser."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from memohub import cli
from memohub.eval_diagnoser import (
    ALL_ATTRIBUTION_BUCKETS,
    diagnose_eval_summary,
    render_diagnosis_markdown,
)
from memohub.eval_memorybench import (
    DEFAULT_LOCOMO_SAMPLE,
    DEFAULT_LONGMEMEVAL_SAMPLE,
    render_memorybench_markdown,
    run_memorybench,
)
from memohub.eval_runner import (
    DEFAULT_DATASET_PATH,
    EvalCaseResult,
    EvalSummary,
    load_benchmark_dataset,
    render_eval_markdown,
    run_benchmark,
)
from memohub.exceptions import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent
Q1_Q5_DATASET = REPO_ROOT / "evals" / "q1_q5_benchmark.json"
Q1_Q8_DATASET = REPO_ROOT / "evals" / "q1_q8_benchmark.json"
Q1_Q12_DATASET = REPO_ROOT / "evals" / "q1_q12_benchmark.json"
Q1_Q16_DATASET = REPO_ROOT / "evals" / "q1_q16_benchmark.json"
Q1_Q20_DATASET = REPO_ROOT / "evals" / "q1_q20_benchmark.json"

Q17_Q20_CATEGORIES = (
    "Q17_rag_resources_and_grep",
    "Q18_evolution_and_mental_models",
    "Q19_compaction_and_scoped_keys",
    "Q20_governance_ops_s3_cert_otel",
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def test_q1_q20_dataset_schema_bilingual_balance_and_verbatim_q1_q16() -> None:
    """evals/q1_q20_benchmark.json is default, v5.0.0, 160 cases, verbatim Q1-Q16 + 4zh/4en new."""
    assert DEFAULT_DATASET_PATH == Path("evals/q1_q20_benchmark.json")
    assert Q1_Q20_DATASET.is_file()

    raw = json.loads(Q1_Q20_DATASET.read_text(encoding="utf-8"))
    assert raw.get("version") == "5.0.0"
    assert isinstance(raw.get("description"), str) and raw["description"].strip()

    cases = load_benchmark_dataset(Q1_Q20_DATASET)
    assert len(cases) == 160

    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs in Q1-Q20"

    q1_q16_cases = load_benchmark_dataset(Q1_Q16_DATASET)
    assert len(q1_q16_cases) == 128
    assert cases[:128] == q1_q16_cases

    by_cat: dict[str, list[dict]] = {}
    for c in cases[128:]:
        by_cat.setdefault(c["category"], []).append(c)

    assert tuple(by_cat.keys()) == Q17_Q20_CATEGORIES
    for cat in Q17_Q20_CATEGORIES:
        cat_cases = by_cat[cat]
        assert len(cat_cases) == 8
        langs = [c.get("language") for c in cat_cases]
        assert langs.count("zh") == 4, f"{cat} expected 4 zh, got {langs}"
        assert langs.count("en") == 4, f"{cat} expected 4 en, got {langs}"
        prefix = cat.split("_", 1)[0]
        assert [c["id"] for c in cat_cases] == [f"{prefix}-{idx:02d}" for idx in range(1, 9)]
        blob = json.dumps(cat_cases, ensure_ascii=False)
        assert _CJK_RE.search(blob)
        assert _ASCII_WORD_RE.search(blob)


async def test_eval_runner_default_passes_all_160_q1_q20_cases_with_diagnose(
    tmp_path: Path,
) -> None:
    """Default offline run_benchmark(diagnose=True) passes 160/160 with 0 leaks/residue."""
    work_dir = tmp_path / "中文v11评测工作区"
    work_dir.mkdir(parents=True, exist_ok=True)

    summary = await run_benchmark(live=False, work_dir=work_dir, diagnose=True)
    assert summary.mode == "offline"
    assert summary.dataset_version == "5.0.0"
    assert summary.total_cases == 160
    assert summary.passed_cases == 160, [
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

    for cat in Q17_Q20_CATEGORIES:
        stats = summary.category_breakdown[cat]
        assert stats["total"] == 8
        assert stats["passed"] == 8
        assert stats["pass_rate"] == 1.0
        assert stats["acl_leakage_count"] == 0
        assert stats["erasure_residue_count"] == 0

    md = render_eval_markdown(summary)
    assert "# MemoHub Q1–Q20 Benchmark Evaluation Report" in md
    assert "22 Tables + MD" in md
    assert "160 / 160" in md
    assert "## Failure Attribution Diagnosis (`--diagnose`)" in md
    assert list(work_dir.iterdir()) == []


def test_diagnoser_classifies_all_four_buckets_deterministically() -> None:
    """diagnose_eval_summary deterministically attributes failures across all 4 buckets."""
    summary = EvalSummary(
        dataset_version="5.0.0",
        mode="offline",
        total_cases=5,
        passed_cases=1,
        pass_rate=0.2,
        category_breakdown={},
        acl_leakage_count=1,
        erasure_residue_count=0,
        profile_p50_ms=0.2,
        profile_p95_ms=0.3,
        recall_p50_ms=1.0,
        recall_p95_ms=2.0,
        gates_passed=False,
        results=[
            EvalCaseResult(case_id="OK-1", category="Q1", passed=True),
            EvalCaseResult(
                case_id="F-EXT",
                category="Q1",
                passed=False,
                error="Step 2 flush written=0, expected 1",
                observed_output="retain source=src_1\nflush(alice) written=0",
                diagnostic_trace={"sources_count": 1, "active_items_count": 0},
            ),
            EvalCaseResult(
                case_id="F-RET",
                category="Q17",
                passed=False,
                error="Step 4 recall: Expected substring 'pg_is_in_recovery' not found",
                diagnostic_trace={"sources_count": 1, "active_items_count": 3},
            ),
            EvalCaseResult(
                case_id="F-ACL",
                category="Q5",
                passed=False,
                error="Step 5 private memory exposed to unauthorized user",
                acl_leakage_count=1,
            ),
            EvalCaseResult(
                case_id="F-SYN",
                category="Q11",
                passed=False,
                error="Step 6 reflect citation index out of bounds",
            ),
        ],
    )
    report = diagnose_eval_summary(summary)
    assert report.total_failed == 4
    assert {d.case_id: d.bucket for d in report.diagnoses} == {
        "F-EXT": "extraction_miss",
        "F-RET": "retrieval_ranking_miss",
        "F-ACL": "temporal_or_acl_filter",
        "F-SYN": "synthesis_or_citation_error",
    }
    assert all(report.bucket_counts[b] == 1 for b in ALL_ATTRIBUTION_BUCKETS)
    md = render_diagnosis_markdown(report)
    for b in ALL_ATTRIBUTION_BUCKETS:
        assert f"`{b}`" in md


async def test_memorybench_offline_longmemeval_and_locomo_and_live_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MemoryBench adapter passes offline LongMemEval-S & LoCoMo samples and fails fast in live."""
    assert (REPO_ROOT / DEFAULT_LONGMEMEVAL_SAMPLE).is_file()
    assert (REPO_ROOT / DEFAULT_LOCOMO_SAMPLE).is_file()

    lme = await run_memorybench("longmemeval", live=False)
    assert lme.benchmark == "longmemeval"
    assert lme.mode == "offline"
    assert lme.total_questions == 3
    assert lme.correct_questions == 3
    assert lme.accuracy == 1.0
    assert lme.recall_p95_ms < 500.0
    assert lme.mean_query_tokens > 0
    assert "evals/memorybench_longmemeval_sample.json" == lme.dataset_path
    lme_md = render_memorybench_markdown(lme)
    assert "# MemoHub MemoryBench Report (`longmemeval`)" in lme_md

    locomo = await run_memorybench("locomo", live=False)
    assert locomo.benchmark == "locomo"
    assert locomo.mode == "offline"
    assert locomo.total_questions == 2
    assert locomo.correct_questions == 2
    assert locomo.accuracy == 1.0
    assert "evals/memorybench_locomo_sample.json" == locomo.dataset_path
    locomo_md = render_memorybench_markdown(locomo)
    assert "# MemoHub MemoryBench Report (`locomo`)" in locomo_md

    # Fail-fast without API keys in --live mode
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", "")
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", "")
    with pytest.raises(ConfigurationError):
        await run_memorybench(
            "longmemeval",
            dataset_path=REPO_ROOT / DEFAULT_LONGMEMEVAL_SAMPLE,
            live=True,
        )


def test_cli_eval_diagnose_and_eval_memorybench(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI supports `memohub eval --diagnose --json` and `memohub eval-memorybench`."""
    bad_dataset = tmp_path / "diag_fail.json"
    bad_dataset.write_text(
        json.dumps(
            {
                "version": "5.0.0",
                "description": "Diagnose test",
                "cases": [
                    {
                        "id": "DIAG-01",
                        "category": "Q17_rag_resources_and_grep",
                        "language": "en",
                        "title": "Retrieval miss triggers diagnoser",
                        "space_id": "personal:alice",
                        "actor": {
                            "tenant_id": "t_diag",
                            "user_id": "alice",
                            "agent_id": "claude",
                            "roles": ["owner"],
                        },
                        "steps": [
                            {"action": "retain", "content": "Preference: use FastAPI."},
                            {"action": "flush"},
                            {
                                "action": "recall",
                                "query": "FastAPI",
                                "expect_contains": ["NONEXISTENT_TOKEN_999"],
                            },
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_md = tmp_path / "diag_report.md"
    rc = cli.main(
        ["eval", "--dataset", str(bad_dataset), "--diagnose", "--json", "--output", str(out_md)]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["diagnosis"]["total_failed"] == 1
    assert payload["diagnosis"]["bucket_counts"]["retrieval_ranking_miss"] == 1
    assert "## Failure Attribution Diagnosis (`--diagnose`)" in out_md.read_text(encoding="utf-8")

    mb_md = tmp_path / "mb_report.md"
    rc_mb = cli.main(
        ["eval-memorybench", "--benchmark", "longmemeval", "--json", "--output", str(mb_md)]
    )
    assert rc_mb == 0
    mb_payload = json.loads(capsys.readouterr().out)
    assert mb_payload["accuracy"] == 1.0
    assert mb_payload["total_questions"] == 3
    assert "# MemoHub MemoryBench Report (`longmemeval`)" in mb_md.read_text(encoding="utf-8")
