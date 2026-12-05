# Proposal: v1.1-M4 — MemoryBench Adapter, Failure Attribution Diagnoser, 160-Case Q1–Q20 Benchmark, PyPI Release Workflow & v1.1.0 GA

## Why

With `v1.1-M1` (PR #30/#31), `v1.1-M2` (PR #32/#33), and `v1.1-M3` (PR #34/#35) merged and archived on `main`, MemoHub now delivers RAG resources, ACL `grep`, `memohub-bash`, hybrid bi-temporal extraction, Dream 4-action + `procedure` consolidation, retraction cascades, Mental Models, goal-aware compaction, space-scoped API keys, `/mcp/{space_id}`, governance edit/rollback/re-extract ops, S3 deletion certificate archiving, and zero-PII OTLP tracing. To ship `v1.1.0` GA cleanly, MemoHub needs external benchmark comparability, actionable failure attribution, expanded default regression coverage across `Q1–Q20`, PyPI publishing automation, and live cloud full-stack verification.

## What Changes

- **MIT `MemoryBench` Provider Adapter (`src/memohub/eval_memorybench.py` + `memohub eval-memorybench`)**: Implements a clean-room provider adapter for `LongMemEval-S` and `LoCoMo` datasets with deterministic offline sample fixtures (`evals/memorybench_longmemeval_sample.json`, `evals/memorybench_locomo_sample.json`) and `--live` mode, outputting accuracy, token F1, P50/P95 recall latency, and query token metrics in JSON and Markdown.
- **Deterministic Failure Attribution Diagnoser (`src/memohub/eval_diagnoser.py` + `memohub eval --diagnose`)**: Classifies failed evaluation cases against `memory_sources`, `memory_revisions`, and recall traces into 4 deterministic buckets (`extraction_miss`, `retrieval_ranking_miss`, `temporal_or_acl_filter`, `synthesis_or_citation_error`) with zero autonomous code-rewriting loops.
- **160-Case Bilingual `Q1–Q20` Default Benchmark (`evals/q1_q20_benchmark.json`, `v5.0.0`)**: Preserves all 128 `Q1–Q16` cases verbatim and appends 32 bilingual (`4 zh + 4 en` per category) cases covering `Q17_rag_resources_and_grep`, `Q18_evolution_and_mental_models`, `Q19_compaction_and_scoped_keys`, and `Q20_governance_ops_s3_cert_otel`. Promotes `Q1–Q20` as default while keeping 128/96/64/40 backward-compatibility gates enforced in CI.
- **PyPI Packaging Workflow & `v1.1.0` Release Alignment**: Adds `.github/workflows/publish-pypi.yml` (tag-triggered OIDC Trusted Publisher + `uv build`), bumps `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, and `docs/openapi.json` to `1.1.0`, verifies `memohub-cloud` full stack (PG16 22-table `FORCE RLS` + Redis 7 + MinIO + `/console` + Docker), writes `docs/reports/v1.1-eval-and-release-report.md`, and adds `tests/test_v11_release_acceptance.py`.

## Capabilities

### New Capabilities
- `memorybench-and-diagnoser`: Clean-room MIT `MemoryBench` provider adapter (`LongMemEval-S` & `LoCoMo`) and deterministic 4-bucket failure attribution diagnoser (`memohub eval --diagnose`).

### Modified Capabilities
- `eval-and-ops`: Expands default bilingual benchmark from 128-case `Q1–Q16` to 160-case `Q1–Q20` (`evals/q1_q20_benchmark.json`) while keeping 128/96/64/40 gates in CI, adds `publish-pypi.yml`, and aligns `v1.1.0` release metadata.

## Impact

- Affected modules: `eval_memorybench.py`, `eval_diagnoser.py`, `eval_runner.py`, `cli.py`, `evals/q1_q20_benchmark.json`, `evals/memorybench_*.json`, `.github/workflows/{ci,publish-pypi}.yml`, `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, `docs/openapi.json`, `docs/reports/v1.1-eval-and-release-report.md`, `README.md`, `README_EN.md`, `AGENTS.md`.
- Zero regressions to all 8 `AGENTS.md` red lines, zero ACL leakage, zero erasure residue across all 22 tables.
