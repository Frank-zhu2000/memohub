# Proposal: v1.1-M3 — Goal-Aware Context Compaction, Governance Console Ops, S3 Certificate Archiving, Scoped Keys, `/mcp/{space_id}` & Optional OTLP Tracing

## Why

With `v1.1-M1` (RAG resources, ACL `grep`, query routing, `memohub-bash`) and `v1.1-M2` (hybrid bi-temporal extraction, Dream four-action consolidation, `procedure` track, retraction cascade, Mental Models, Decision Model slot) merged on `main`, MemoHub still has five concrete enterprise & developer-experience gaps highlighted in our original architecture blueprint and `v1.1` roadmap:

1. **Long-session context overflow**: Coding and task agents accumulate bulky `tool` outputs and older turns; naively truncating drops system/pinned instructions or loses tool output permanently. MemoHub needs goal-aware compaction (`POST /v1/spaces/{space_id}/compact-context` + 13th MCP tool `memory_compact_context`) that deterministically preserves `system`, `pinned`, and recent turns while offloading low-value bulky turns through `WriteGuard` into recoverable `mem://.../refs/*.md` pointers.
2. **Memory governance lifecycle ops in API & `/console`**: Operators can currently browse, recall, approve, and invalidate memories, but cannot manually edit a memory with `WriteGuard` + re-embedding + revision audit (`PATCH /v1/memories/{memory_id}`), roll back to a prior revision (`POST /v1/memories/{memory_id}:rollback`), or batch re-extract active L1 facts by `prompt_version` (`POST /v1/spaces/{space_id}/re-extract`).
3. **Compliance certificate durability in object storage**: When `MEMOHUB_ENABLE_ARCHIVE=true`, signed Right-to-be-Forgotten `DeletionCertificate` JSON envelopes should also be durably archived to S3/MinIO/COS and cross-verified during `POST /v1/erasure-requests/{request_id}:verify`.
4. **Space-scoped credentials & `/mcp/{space_id}` mounting**: Teams integrating external MCP clients or project-level agents need least-privilege space-scoped API keys (`scoped_api_keys`, SHA-256 hash stored, cross-space requests returning HTTP `403`, revoked/expired returning HTTP `401`) and zero-boilerplate `/mcp/{space_id}` Streamable HTTP path mounting.
5. **Enterprise observability without PII leakage**: Production teams need opt-in OpenTelemetry / Langfuse OTLP HTTP tracing (`MEMOHUB_ENABLE_OTEL=true`) with zero runtime overhead when disabled and strict zero-PII whitelisted span attributes when enabled.

## What Changes

- **Dual-Storage Migration `010_v11_scoped_keys.sql`**: Adds `scoped_api_keys` symmetrically to SQLite and PostgreSQL 16 (with `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` -> **22** tenant-isolated RLS tables), 4 symmetric `StorageRepository` methods (total **86** abstract methods), and full coverage in `preview_subject_erasure`, `cascade_erase_subject`, and `verify_subject_erasure_residue`.
- **Space-Scoped API Keys & REST Endpoints**: Adds `POST /v1/spaces/{space_id}/keys`, `GET /v1/spaces/{space_id}/keys`, and `DELETE /v1/spaces/{space_id}/keys/{key_id}` plus enforcement in `get_request_context` and engine routes (cross-space -> `403`, revoked/expired/invalid -> `401`, read-only key mutating -> `403`).
- **Goal-Aware Context Compaction & 13th MCP Tool**: Adds `src/memohub/core/compaction_service.py`, `POST /v1/spaces/{space_id}/compact-context`, 13th MCP tool `memory_compact_context`, and `/mcp/{space_id}` Streamable HTTP path-scoped mounting in `src/memohub/mcp_server/server.py` (strictly preserving thin-shell AST boundaries).
- **Governance Ops API & `/console` UI**: Adds `PATCH /v1/memories/{memory_id}`, `POST /v1/memories/{memory_id}:rollback`, and `POST /v1/spaces/{space_id}/re-extract` (with `dry_run` default), plus zero-`innerHTML` CSP-safe `/console` UI controls for memory edit, revision rollback, batch re-extract, and space-scoped API key management.
- **S3 Deletion Certificate Archiving**: Uploads signed zero-PII `DeletionCertificate` envelopes to `{prefix}/certificates/{tenant_id}/{request_id}.json` when `enable_archive=True`, binds `certificate_archive_uri` inside the HMAC-signed canonical payload, and validates S3 archive presence & digest integrity during `:verify`.
- **Zero-Overhead Optional OTLP Tracing**: Adds `src/memohub/core/tracing.py` (`NoopTracer` default, Fail-Open `OtlpHttpTracer` with strict zero-PII attribute whitelist when `MEMOHUB_ENABLE_OTEL=true`), `Settings` fields, `.env.example`, and redacted `memohub doctor --json` diagnostics.

## Capabilities

### New Capabilities
- `compaction-scoped-keys-and-otel`: Goal-aware context compaction with WriteGuard `refs/*.md` offloading, space-scoped SHA-256 API keys with HTTP `403`/`401` enforcement, and zero-overhead optional OTLP/Langfuse tracing with zero-PII span whitelisting.

### Modified Capabilities
- `dual-storage-acl`: Adds `010_v11_scoped_keys.sql` (`scoped_api_keys`), bringing PG16 `FORCE RLS` tenant tables to 22, `StorageRepository` abstract methods to 86, and 22-table zero-residue erasure verification.
- `crypto-erasure-certificate`: Archives signed deletion certificates to S3/MinIO/COS when cold archive is enabled and cross-verifies archived JSON integrity during `:verify`.
- `web-governance-console`: Adds API + `/console` controls for manual memory edit, revision rollback, batch `prompt_version` re-extraction, and space-scoped key management under strict CSP/zero-XSS/thin-shell guarantees.
- `thin-shells-api-mcp`: Registers 13th MCP tool `memory_compact_context` and supports `/mcp/{space_id}` Streamable HTTP path-scoped mounting with Bearer / Scoped API Key forwarding.

## Impact

- Affected core modules: `config.py`, `models.py`, `storage/base.py`, `storage/sqlite_repo.py`, `storage/postgres_repo.py`, `storage/migrations/*/010_v11_scoped_keys.sql`, `core/compaction_service.py`, `core/tracing.py`, `core/erasure.py`, `core/cold_archive.py`, `core/llm_router.py`, `core/engine.py`, `api/app.py`, `mcp_server/server.py`, `console/static/index.html`, `console/static/console.js`, `cli.py`.
- All 8 `AGENTS.md` architecture red lines remain strictly preserved (Single Core Dual Profile, zero AGPL/PolyForm NC, fail-fast API key / OTLP config checks, thin-shell AST gate, DB source-of-truth, 0 ACL leak, 0 erasure residue, Windows UTF-8).
