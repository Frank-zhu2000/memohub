# Design: v1.1-M4 — MemoryBench Adapter, Failure Attribution Diagnoser, 160-Case Q1–Q20 Benchmark & v1.1.0 GA

## 1. Clean-Room MIT `MemoryBench` Provider Adapter (`src/memohub/eval_memorybench.py`)

- Supports two standard external benchmark formats:
  - `longmemeval` (`LongMemEval-S`): items with `question_id`, `question_type`, `question`, `answer`, `haystack_sessions` (timestamped turns) & optional `question_date`.
  - `locomo` (`LoCoMo`): items with `sample_id`, `conversation` (`session_1..N`, `session_k_date_time`), and `qa` list (`question`, `answer`, `category`).
- Provider class `MemoHubMemoryBenchProvider`:
  - `ingest(sessions)` -> ingests turns through `MemoHubEngine.retain(...)` with `occurred_at` and flushes via `worker.flush_subject(...)`.
  - `search(query, top_k, budget_tokens)` -> invokes `MemoHubEngine.recall(...)`, capturing latency (`ms`) and `used_tokens_estimate`.
  - `answer(query, top_k, budget_tokens)` -> invokes `MemoHubEngine.reflect(...)` (read-only) for grounded answer + citations.
- Scoring & Metrics: exact/normalized substring accuracy, token F1, P50/P95 recall latency, mean query tokens, and category breakdown.
- CLI: `memohub eval-memorybench --benchmark longmemeval|locomo [--dataset <path>] [--live] [--json] [--output <md>]`.
- Ships with deterministic offline sample fixtures `evals/memorybench_longmemeval_sample.json` and `evals/memorybench_locomo_sample.json`.

## 2. Deterministic 4-Bucket Failure Attribution Diagnoser (`src/memohub/eval_diagnoser.py`)

- Pure deterministic analyzer (`diagnose_eval_summary(summary) -> EvalDiagnosisReport`) with ZERO autonomous code modification loops.
- `EvalCaseResult` carries lightweight diagnostic telemetry (`sources_count`, `active_items_count`, `revisions_count`, `recall_hit_count`, `last_action`).
- Classifies each failed case into exactly one of 4 root-cause buckets:
  1. `temporal_or_acl_filter`: ACL leakage, erasure residue, 401/403/as_of/valid_to/RLS/scope failures.
  2. `extraction_miss`: L0 sources retained but zero/insufficient L1 facts extracted or flush/prompt_version mismatch.
  3. `retrieval_ranking_miss`: active items exist, but recall/grep/resource search missed expected keywords or diversity/dedup/routing ranked wrong item.
  4. `synthesis_or_citation_error`: reflect answer, citation index, Mental Model summary, compaction output, or OTLP/certificate assertion failed after retrieval succeeded.
- Wired into `memohub eval --diagnose` (attaches `diagnosis` to `EvalSummary` JSON and renders `## Failure Attribution Diagnosis` in Markdown).

## 3. 160-Case Bilingual `Q1–Q20` Default Benchmark (`evals/q1_q20_benchmark.json`)

- Version `"5.0.0"`, `160` cases = verbatim 128 `Q1–Q16` cases + 32 new bilingual (`4 zh + 4 en` per category) cases:
  - `Q17_rag_resources_and_grep` (8 cases)
  - `Q18_evolution_and_mental_models` (8 cases)
  - `Q19_compaction_and_scoped_keys` (8 cases)
  - `Q20_governance_ops_s3_cert_otel` (8 cases)
- `DEFAULT_DATASET_PATH` promoted to `Path("evals/q1_q20_benchmark.json")`.
- `.github/workflows/ci.yml` gates all 5 datasets: `160` (default), `128`, `96`, `64`, `40`.

## 4. PyPI Packaging Workflow & `v1.1.0` Release Alignment

- `.github/workflows/publish-pypi.yml`: builds sdist + wheel via `uv build`, checks package metadata, and publishes to PyPI via OIDC Trusted Publishing (`pypa/gh-action-pypi-publish@release/v1`, `id-token: write`) on `v*` tags (zero hardcoded API tokens!).
- Synchronizes `1.1.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock` (PyPI canonical hosts only), `charts/memohub/Chart.yaml`, `docs/openapi.json`, CLI `--version`, `README.md`, `README_EN.md`, and `AGENTS.md`.
- Live `memohub-cloud` full-stack verification (PG16 22-table `FORCE RLS` + Redis 7 + MinIO + `/console` + Team Docker `1.1.0`) documented in `docs/reports/v1.1-eval-and-release-report.md` and enforced by `tests/test_v11_release_acceptance.py`.
