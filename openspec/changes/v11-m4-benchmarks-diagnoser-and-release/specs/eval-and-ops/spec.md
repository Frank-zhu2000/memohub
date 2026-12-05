## ADDED Requirements

### Requirement: Default 160-Case Bilingual Q1-Q20 Benchmark With Full Backward Compatibility
MemoHub SHALL promote `evals/q1_q20_benchmark.json` (`version: "5.0.0"`, `160` cases = verbatim 128 `Q1–Q16` + 32 bilingual `Q17–Q20` cases covering RAG/`grep`, memory evolution/Mental Models, compaction/scoped keys, and governance ops/S3 cert/OTLP) as the default `memohub eval` suite while maintaining 100% pass rates on `128`, `96`, `64`, and `40` backward-compatibility suites in CI.

#### Scenario: Default eval passes 160/160 with zero ACL leakage and zero erasure residue
- **WHEN** `uv run memohub eval --json` executes offline against default `evals/q1_q20_benchmark.json`
- **THEN** `passed_cases == 160`, `total_cases == 160`, `acl_leakage_count == 0`, `erasure_residue_count == 0`, and `gates_passed == true`
- **AND** explicit `--dataset` runs on `q1_q16` (128), `q1_q12` (96), `q1_q8` (64), and `q1_q5` (40) MUST all pass 100%.

### Requirement: Synchronized v1.1.0 Release Metadata And OIDC PyPI Publish Workflow
MemoHub SHALL synchronize release version `1.1.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock` (canonical PyPI hosts only), `charts/memohub/Chart.yaml`, CLI `--version`, and `docs/openapi.json`, provide a tag-triggered OIDC Trusted Publisher workflow `.github/workflows/publish-pypi.yml`, and publish a verified release report at `docs/reports/v1.1-eval-and-release-report.md`.

#### Scenario: v1.1.0 release acceptance gate validates version alignment, PyPI workflow, and zero secret leakage
- **WHEN** `tests/test_v11_release_acceptance.py` runs
- **THEN** all 6 version artifacts MUST match `1.1.0`, `.github/workflows/publish-pypi.yml` MUST use OIDC Trusted Publishing with `uv build`, and all release deliverables MUST contain zero plaintext secrets, public IPs, or local drive paths.
