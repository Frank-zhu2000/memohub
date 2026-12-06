# v12-benchmarks-showcase-release Specification

## Purpose
Define the acceptance criteria for MemoHub v1.2.0 benchmarks (`Q1–Q24` 192-case default suite + 5 historical suites + MIT MemoryBench), live multimodal & MemoryBench verification gates, synchronized `1.2.0` release artifacts, bilingual showcase & zero-build `site/` integrity, and `memohub-cloud` 25-table PostgreSQL 16 `FORCE RLS` full-stack evidence.

## Requirements

### Requirement: 192-Question Bilingual Q1-Q24 Default Benchmark
The evaluation suite SHALL default to `evals/q1_q24_benchmark.json` (`v6.0.0`, 192 cases: verbatim 160 `Q1–Q20` plus 32 balanced `4 zh + 4 en` cases across `Q21–Q24`) and enforce 100% pass rate, 0 ACL leakage, 0 25-table erasure residue, Profile P95 < 50ms, Recall P95 < 500ms, and 0 diagnosed failures across all 6 compatibility suites (`192 / 160 / 128 / 96 / 64 / 40`).

#### Scenario: Running default and historical benchmark suites in offline CI
- **WHEN** `memohub eval --json` runs against `q1_q24`, `q1_q20`, `q1_q16`, `q1_q12`, `q1_q8`, and `q1_q5`
- **THEN** every suite SHALL pass 100% with `acl_leakage_count == 0`, `erasure_residue_count == 0`, and `gates_passed == True`.

### Requirement: Live Multimodal & MemoryBench Verification Gate
The repository SHALL provide `@pytest.mark.live` integration tests verifying real VLM image analysis, real MinerU PDF parsing, real ASR audio transcription, and live MemoryBench (`LongMemEval-S`, `LoCoMo`) execution against user-configured `.env` credentials without printing or committing secrets.

#### Scenario: Executing live tests with local .env credentials
- **WHEN** `pytest -m live` runs with valid `MEMOHUB_VLM_*`, `MEMOHUB_MINERU_*`, `MEMOHUB_ASR_*`, `MEMOHUB_LLM_*`, and `MEMOHUB_EMBEDDING_*` credentials
- **THEN** real multimodal parsing, WriteGuard sanitization, `usage_ledger` accounting, encrypted `/content` decryption, and live MemoryBench accuracy metrics SHALL succeed cleanly.

### Requirement: Synchronized v1.2.0 Artifacts, Showcase Integrity & Cloud Full-Stack Release Evidence
All release artifacts (`pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, CLI `--version`, `docs/openapi.json`), bilingual showcase docs (`README.md`, `README_EN.md`, `INSTALL.md`, 8 SVGs, `site/`), and `docs/reports/v1.2-eval-and-release-report.md` SHALL be synchronized to `1.2.0`, pass automated showcase hygiene and zero-secret checks, and document verified `memohub-cloud` 25-table PG16 `FORCE RLS` + Team Docker evidence.

#### Scenario: Release acceptance and showcase verification pass
- **WHEN** `tests/test_v12_release_acceptance.py` and `verify_showcase.py --forbid-placeholders --strict-site` execute
- **THEN** all six versioned artifacts report `1.2.0`, zero secrets/public IPs/Windows drive paths appear in deliverables, and all links, anchors, SVGs, and `site/` zero-CDN/zero-`innerHTML` gates pass.
