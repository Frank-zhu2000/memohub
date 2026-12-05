# Tasks: v1.1-M3 — Goal-Aware Context Compaction, Governance Ops, S3 Certificate Archiving, Scoped Keys, `/mcp/{space_id}` & Optional OTLP Tracing

## 1. Dual-Storage Schema & Scoped API Keys (`010_v11_scoped_keys.sql`)
- [x] 1.1 Add symmetric `010_v11_scoped_keys.sql` migrations for SQLite and PostgreSQL 16 (`ENABLE`/`FORCE ROW LEVEL SECURITY` -> 22 RLS tables).
- [x] 1.2 Add `ScopedApiKeyRecord` / create / summary / list / revoke models and `scoped_space_id` / `scoped_permissions` on `RequestContext`.
- [x] 1.3 Add 4 symmetric `StorageRepository` abstract methods (`create_scoped_api_key`, `get_scoped_api_key_by_hash`, `list_scoped_api_keys`, `revoke_scoped_api_key` -> 86 abstract methods) and implement in `SqliteRepository` & `PostgresRepository`, plus 22-table erasure preview/cascade/post-scan coverage.
- [x] 1.4 Wire space-scoped key creation/listing/revocation in `MemoHubEngine` & REST `/v1/spaces/{space_id}/keys` and enforce `401`/`403` isolation in `api/app.py` (`get_request_context` + route guards).

## 2. Goal-Aware Context Compaction & 13th MCP Tool + `/mcp/{space_id}`
- [x] 2.1 Implement `src/memohub/core/compaction_service.py` (deterministic protection of `system`/`pinned`/recent turns, lexical + optional Decision Model scoring with `UsageOperation.COMPACT` ledger recording, `WriteGuard` offloading to recoverable `mem://.../refs/*.md` pointers).
- [x] 2.2 Add `score_compaction_candidates` on `ModelRouter` (reusing `resolve_decision_model_config()`) and `compact_context` on `MemoHubEngine` + `POST /v1/spaces/{space_id}/compact-context`.
- [x] 2.3 Register 13th MCP tool `memory_compact_context` and `_SpaceScopedMCPASGIApp` for `/mcp/{space_id}` path-scoped mounting with Bearer + scoped key verification in `src/memohub/mcp_server/server.py`; update `packages/agent-plugin/skills/memohub-memory/SKILL.md` & `README.md`.

## 3. Governance Ops (Edit / Rollback / Re-Extract) & `/console` UI
- [x] 3.1 Implement `update_memory`, `rollback_memory`, and `re_extract_space` in `MemoHubEngine` (WriteGuard, re-embedding, 4-tier ACL, immutable `memory_revisions`, cache & Personal `.md` sync) and expose `PATCH /v1/memories/{memory_id}`, `POST /v1/memories/{memory_id}:rollback`, `POST /v1/spaces/{space_id}/re-extract`.
- [x] 3.2 Add CSP-safe, zero-`innerHTML` governance controls in `src/memohub/console/static/index.html` & `console.js` for memory edit, revision rollback, batch `prompt_version` re-extract, and space-scoped API key management.

## 4. S3 Deletion Certificate Archiving & Optional OTLP Tracing
- [x] 4.1 Extend `cold_archive.py`, `erasure.py`, `models.py`, and `engine.py` to archive signed zero-PII `DeletionCertificate` JSON envelopes to S3 when `enable_archive=True` and cross-verify archive integrity during `:verify`.
- [x] 4.2 Implement `src/memohub/core/tracing.py` (`NoopTracer` + Fail-Open `OtlpHttpTracer` with strict zero-PII attribute whitelist), add `enable_otel`/`otel_*` to `config.py`, `.env.example`, `cli.py` (`doctor --json`), and instrument `MemoHubEngine` operations.

## 5. Comprehensive TDD Suites, OpenAPI Sync & Verification
- [x] 5.1 Write TDD suites covering scoped keys (SQLite + PG RLS + HTTP 401/403 + erasure zero residue), goal-aware compaction + Decision Model usage ledger + refs recovery, 13th MCP tool + `/mcp/{space_id}`, edit/rollback/re-extract API & `/console`, S3 certificate archive & tamper verify, and zero-PII OTLP tracing.
- [x] 5.2 Refresh `docs/openapi.json`, sync `README.md`/`README_EN.md` and legacy count assertions (`86` methods, `22` PG RLS tables, `010_v11_scoped_keys.sql`, `13` MCP tools).
- [x] 5.3 Verify `openspec validate "v11-m3-compaction-console-ops-and-otel" --strict`, `ruff check`, `pytest -q -W error`, `memohub eval --json`, and 3-Job GitHub Actions CI before squash-merge & archive.
