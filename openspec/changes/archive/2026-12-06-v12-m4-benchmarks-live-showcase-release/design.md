# Design: v1.2-M4 Benchmarks, Live Verification, Showcase Refresh & v1.2.0 Release

## 1. 192-Question `Q1–Q24` Benchmark (`evals/q1_q24_benchmark.json`, `v6.0.0`)
- Preserves all 160 cases from `evals/q1_q20_benchmark.json` verbatim (`cases[:160] == q1_q20`).
- Appends 4 new `v1.2` categories (`Q21_multimodal_attachments_and_encryption`, `Q22_sync_ledger_watch_git_and_tombstone`, `Q23_cloudevents_and_github_feishu_sync`, `Q24_console_v12_and_mcp_15_tools`), each with 8 balanced cases (`4 zh + 4 en`).
- Enforces 0 ACL leakage, 0 25-table RTBF erasure residue, Profile P95 < 50ms, Recall P95 < 500ms, and `--diagnose` 0 failures across all 6 benchmark suites (`192 / 160 / 128 / 96 / 64 / 40`) in CI.

## 2. Live Multimodal & MemoryBench Suite (`@pytest.mark.live`)
- Marked `@pytest.mark.live` so offline CI never makes outbound network requests.
- Exercises real configured providers from local gitignored `.env` (`MEMOHUB_VLM_*`, `MEMOHUB_MINERU_*`, `MEMOHUB_ASR_*`, `MEMOHUB_LLM_*`, `MEMOHUB_EMBEDDING_*`) with full `WriteGuard`, `usage_ledger`, and RTBF verification.
- Never prints or commits any secret or public IP.

## 3. Full Showcase Refresh & Release Alignment (`1.2.0`)
- Synchronizes `1.2.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock` (canonical PyPI hosts only), `charts/memohub/Chart.yaml`, CLI `--version`, and `docs/openapi.json` (`67` paths / `87` operations / `15` tags).
- Regenerates all 8 bilingual dark/light README SVGs, updates `site/` architecture & dataflow diagrams, captures live dark/light screenshots for `/console` Panel 7 (`panel-attachments`) and Panel 8 (`panel-connectors`), and validates with `verify_showcase.py --forbid-placeholders --strict-site` and headless CDP visual checks.
- Records verified offline, live multimodal, live MemoryBench, and `memohub-cloud` 25-table PG16 `FORCE RLS` + MinIO S3 KMS results in `docs/reports/v1.2-eval-and-release-report.md`.
