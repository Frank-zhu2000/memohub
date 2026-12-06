# Tasks: v12-m4-benchmarks-live-showcase-release

- [x] 1. Verify local `.env` redacted readiness via `memohub doctor --json` and run `@pytest.mark.live` real multimodal (VLM, MinerU Cloud v4, ASR) + live MemoryBench (`LongMemEval-S`, `LoCoMo`) verification.
- [x] 2. Build 192-question bilingual `evals/q1_q24_benchmark.json` (`v6.0.0`), extend `src/memohub/eval_runner.py` with `Q21–Q24`, update `.github/workflows/ci.yml` for 6-suite + MemoryBench gates, and add `tests/test_v12_eval_q24.py`.
- [x] 3. Synchronize version `1.2.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock`, `charts/memohub/Chart.yaml`, `docs/openapi.json`, and `AGENTS.md`; add `tests/test_v12_release_acceptance.py`.
- [x] 4. Refresh all showcase assets (`README.md`, `README_EN.md`, `INSTALL.md`, 8 SVGs, `site/` pages, architecture/dataflow diagrams, and live dark/light `/console` Panel 7–8 screenshots) and pass `verify_showcase.py --strict-site` + CDP visual inspection.
- [x] 5. Run `memohub-cloud` 25-table PG16 `FORCE RLS` + Redis 7 + MinIO S3 KMS + Team Docker full-stack verification and write `docs/reports/v1.2-eval-and-release-report.md`.
- [x] 6. Pass independent `/swarm` audit, full CI (3/3 jobs green), PR merge, OpenSpec archive (26/26 valid), and publish `v1.2.0` Tag & GitHub Release.
