# Proposal: MemoHub v1.2-M4 192-Q Q1-Q24 Benchmark, Live Multimodal/MemoryBench Verification, Full Showcase Refresh & v1.2.0 Release

## Why

With M1 (encrypted multimodal attachments), M2 (25-table PG `FORCE RLS` sync ledger, `watch`/`ingest-git`, CloudEvents 1.0), and M3 (GitHub/Feishu pure-HTTP sync, 15 MCP tools, `/console` Panels 7–8) merged onto `main`, MemoHub `v1.2.0` requires end-to-end release hardening: extending the default bilingual benchmark to 192 cases (`Q1–Q24`), running real live verification against Bailian VLM, MinerU Cloud v4, StepFun ASR, and live MemoryBench, refreshing all public showcase surfaces (`README.md`, `README_EN.md`, `INSTALL.md`, 8 SVGs, `site/`, architecture/dataflow diagrams, `/console` screenshots), verifying the 25-table PG16 stack on `memohub-cloud`, and cutting the `v1.2.0` release.

## What Changes

- **192-Question Bilingual `Q1–Q24` Default Benchmark (`v6.0.0`)**: Add `evals/q1_q24_benchmark.json` (verbatim 160 `Q1–Q20` + 32 new `Q21–Q24` multimodal/sync/CloudEvents/MCP-15/console-8 cases) and update `eval_runner.py` and `.github/workflows/ci.yml` while preserving 160/128/96/64/40 backward-compatibility gates.
- **Live Multimodal & MemoryBench Verification Suite**: Add `@pytest.mark.live` tests exercising real VLM, MinerU Cloud v4 PDF, StepFun ASR, and live MemoryBench (`LongMemEval-S` / `LoCoMo`) without leaking any secrets.
- **Full Showcase & Version `1.2.0` Alignment**: Synchronize version `1.2.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, and `docs/openapi.json`; refresh `README.md`, `README_EN.md`, `INSTALL.md`, 8 SVGs, `site/` (with Panel 7–8 dark/light screenshots and updated architecture/dataflow diagrams), `AGENTS.md`, and `docs/reports/v1.2-eval-and-release-report.md`.
- **Cloud Full-Stack Verification & `v1.2.0` Release**: Verify 25-table PG16 `FORCE RLS` + Redis 7 + MinIO S3 KMS encrypted attachments & connectors + Team Docker boot on `memohub-cloud`, merge all PRs with 3/3 CI green, and release `v1.2.0`.

## Impact

- Affected specs: new `v12-benchmarks-showcase-release` capability spec (26th spec).
- Affected files: `evals/q1_q24_benchmark.json`, `src/memohub/eval_runner.py`, `src/memohub/__init__.py`, `pyproject.toml`, `uv.lock`, `charts/memohub/Chart.yaml`, `docs/openapi.json`, `.github/workflows/ci.yml`, `README.md`, `README_EN.md`, `INSTALL.md`, `AGENTS.md`, `docs/images/readme/*.svg`, `site/**`, `docs/reports/v1.2-eval-and-release-report.md`, and `tests/test_v12_*.py`.
