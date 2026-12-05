# Tasks: v1.1-M4 — MemoryBench Adapter, Failure Attribution Diagnoser, 160-Case Q1–Q20 Benchmark & v1.1.0 GA

## 1. MIT MemoryBench Provider Adapter & Sample Fixtures
- [x] 1.1 Implement `src/memohub/eval_memorybench.py` (`MemoHubMemoryBenchProvider` for `LongMemEval-S` & `LoCoMo`, offline + fail-fast `--live`, JSON + Markdown report).
- [x] 1.2 Add deterministic offline sample datasets `evals/memorybench_longmemeval_sample.json` & `evals/memorybench_locomo_sample.json` and wire `memohub eval-memorybench` CLI subcommand.

## 2. Deterministic 4-Bucket Failure Attribution Diagnoser
- [x] 2.1 Implement `src/memohub/eval_diagnoser.py` (`diagnose_eval_summary` classifying failures into `extraction_miss`, `retrieval_ranking_miss`, `temporal_or_acl_filter`, `synthesis_or_citation_error`).
- [x] 2.2 Add `--diagnose` flag to `memohub eval` and attach `diagnosis` to `EvalSummary` JSON and Markdown reports.

## 3. 160-Case Bilingual Q1–Q20 Default Benchmark & CI Gate
- [x] 3.1 Extend `src/memohub/eval_runner.py` with step actions for `v1.1` M1–M3 capabilities (RAG resources, ACL `grep`, Mental Models, retractions, compaction, scoped keys, edit/rollback/re-extract, S3 cert verify, OTLP) and record lightweight diagnostic telemetry on `EvalCaseResult`.
- [x] 3.2 Create `evals/q1_q20_benchmark.json` (`v5.0.0`, 160 cases = verbatim 128 `Q1–Q16` + 32 bilingual `Q17–Q20`), promote `DEFAULT_DATASET_PATH`, and update `.github/workflows/ci.yml` to gate 160/128/96/64/40 + MemoryBench.

## 4. PyPI Release Workflow, v1.1.0 Alignment, Cloud Verification & Release Report
- [x] 4.1 Add `.github/workflows/publish-pypi.yml` (OIDC Trusted Publisher + `uv build` + metadata verification).
- [x] 4.2 Bump version to `1.1.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, `docs/openapi.json`, `README.md`, `README_EN.md`, and `AGENTS.md`; relax `test_v10_release_acceptance.py` to `MIN_V10_VERSION = (1, 0, 0)` and add `tests/test_v11_release_acceptance.py`.
- [x] 4.3 Run live `memohub-cloud` full-stack verification (PG16 22-table `FORCE RLS` + Redis 7 + MinIO + `/console` + Team Docker `1.1.0`) and write `docs/reports/v1.1-eval-and-release-report.md`.
- [x] 4.4 Run full local gates (`ruff`, `pytest -q -W error`, `160/128/96/64/40` evals, `eval-memorybench`, `helm`, `openspec validate --strict`), open PR, verify 3-Job CI green, squash-merge, archive OpenSpec, and tag `v1.1.0`.
