# Design: v1.1-M3 — Goal-Aware Context Compaction, Governance Ops, S3 Certificate Archiving, Scoped Keys, `/mcp/{space_id}` & OTLP Tracing

## 1. Dual-Storage Schema (`010_v11_scoped_keys.sql`)

Both SQLite (`src/memohub/storage/migrations/sqlite/010_v11_scoped_keys.sql`) and PostgreSQL (`src/memohub/storage/migrations/postgres/010_v11_scoped_keys.sql`) add `scoped_api_keys`:

- Columns: `id`, `tenant_id`, `space_id`, `name`, `key_prefix`, `key_hash` (UNIQUE SHA-256 hex; plaintext never persisted), `permissions_json` (`["read"]`, `["read","write"]`, or `["read","write","admin"]`), `created_by`, `expires_at`, `revoked_at`, `created_at`.
- PostgreSQL applies `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `tenant_isolation` policy using `current_setting('app.tenant_id', true)` — bringing total PG16 `FORCE RLS` tables to **22**.
- `StorageRepository` adds 4 symmetric abstract methods (`create_scoped_api_key`, `get_scoped_api_key_by_hash`, `list_scoped_api_keys`, `revoke_scoped_api_key`) -> **86** abstract methods.
- `preview_subject_erasure`, `cascade_erase_subject`, and `verify_subject_erasure_residue` include `scoped_api_keys` (`WHERE tenant_id = ? AND created_by = ?` scoped optionally by `space_id`) so zero subject PII residue remains across all 22 tables.

## 2. Space-Scoped API Key Authentication & Least Privilege

- Format: `mh_sk_<urlsafe-token>` (`key_prefix = raw_key[:14]`).
- Management routes (`POST /v1/spaces/{space_id}/keys`, `GET /v1/spaces/{space_id}/keys`, `DELETE /v1/spaces/{space_id}/keys/{key_id}`) enforce `eval_acl_manage_access` (space owner, tenant `admin`, or `ADMIN` ACL on `space_id`) and reject space-scoped keys without `"admin"` permission.
- `RequestContext` gains `scoped_space_id: str | None = None` and `scoped_permissions: list[str] = Field(default_factory=list)`.
- `get_request_context` detects `Bearer mh_sk_...` (or `Token mh_sk_...` on `/compat/mem0/`):
  - Unknown, revoked, or expired key -> HTTP `401`.
  - Valid key sets `ctx.scoped_space_id = key.space_id` and `ctx.scoped_permissions = key.permissions`.
  - Any explicit URL path/query `space_id != ctx.scoped_space_id` -> HTTP `403`.
  - Read-only key (`"write"` and `"admin"` absent) invoking mutating routes -> HTTP `403`.
  - Routes resolving `space_id` from request body (`POST /v1/uri/grep`, `POST /v1/subjects/{subject_id}/erasure`) or DB row (`/v1/memories/{memory_id}*`) enforce `ctx.scoped_space_id == target_space_id` (else HTTP `403`). Tenant-wide routes (`/v1/tenants/*`, `/v1/erasure-requests*` without matching space, `/metrics`) reject space-scoped keys with HTTP `403`.

## 3. Goal-Aware Context Compaction (`src/memohub/core/compaction_service.py`)

- Deterministic protection invariant: all `role == "system"`, `pinned == True`, and last `keep_recent_turns` messages are guaranteed 100% lossless (`status="kept"`).
- When `original_tokens_estimate <= budget_tokens`, returns original messages unchanged.
- Non-protected older messages are scored against `(goal, next_action)` using jieba/lexical overlap (penalizing verbose `tool` logs). When `use_decision_model=True`, calls `ModelRouter.score_compaction_candidates` using `resolve_decision_model_config()`, logging token usage under `UsageOperation.COMPACT` to `usage_ledger` (Fail-Open to deterministic scores on transient network errors, Fail-Fast `ConfigurationError` on invalid config).
- Lowest-scoring unprotected messages are compacted until under `budget_tokens`:
  - `role == "tool"` or `len(content) >= offload_min_chars`: runs `WriteGuard.inspect_and_redact`, persists sanitized L0 `MemorySource(kind="compaction_offload", extract_status=DONE)` + compact index `MemoryItem` at `build_ref_uri(...)` with `attrs={"offloaded": True, "offload_source_id": source_id}`, and replaces the turn with a compact recoverable pointer stub `[compacted ref=<uri> | <preview>]` (`GET /v1/uri/read?tier=L2` recovers full redacted text under 4-tier ACL).
  - Short low-value non-tool turns are dropped cleanly (`status="dropped"`).

## 4. Governance Ops (Edit / Rollback / Batch Re-Extract) & `/console`

- `PATCH /v1/memories/{memory_id}`: enforces 4-tier write ACL & `scoped_space_id`, guards text/summary through `WriteGuard` (422 on prompt injection, PII redacted), re-embeds changed text (logging `UsageOperation.EMBED`), updates atomically via `repo.update_memory_attrs_and_text` recording `MemoryRevision` before/after snapshots, invalidates caches, refreshes Personal `.md`.
- `POST /v1/memories/{memory_id}:rollback`: reads authorized revisions, selects specified `revision_id` or latest revision containing `before_json.text`, guards & re-embeds, applies via `repo.update_memory_attrs_and_text` with rollback audit trail (never deletes history), invalidates caches & refreshes Personal `.md`.
- `POST /v1/spaces/{space_id}/re-extract`: defaults `dry_run=True`; selects authorized active L1 memories in `space_id` matching `from_prompt_version` (and optional `subject_id`), resolves their authorized L0 sources, and when `dry_run=False` re-runs extraction using current `cfg.prompt_version`, updating/invalidating superseded old-prompt memories with full revision audit.
- `/console` adds compact CSP-safe DOM-only controls (zero `innerHTML`, zero inline `on*=`, zero CDN) for memory inspect/edit/rollback, batch `prompt_version` re-extract, and space-scoped API key create/list/revoke, calling 100% pure `/v1/*` routes verified against `docs/openapi.json`.

## 5. S3 Deletion Certificate Archiving

- `build_certificate_object_key(prefix, tenant_id, request_id)` -> `{prefix}/certificates/{tenant_id}/{request_id}.json`.
- When `self.archive.enabled` is `True`, `execute_erasure` computes the canonical `certificate_archive_uri` (`s3://{bucket}/{key}`) before signing, embeds it in the HMAC-SHA256 signed `canonical_payload` and `DeletionCertificate.certificate_archive_uri`, uploads the signed zero-PII JSON envelope to S3 via `put_bytes`, and persists the `ErasureRequestRecord`.
- `verify_erasure_certificate` checks the DB HMAC signature first and, when `certificate_archive_uri` is present and archive is enabled, fetches the S3 envelope and verifies canonical payload + SHA-256 + signature match (`archive_verified=True`; mismatch/missing -> `valid=False, tampered=True, archive_verified=False`).

## 6. `/mcp/{space_id}` Path Mounting & 13th MCP Tool

- Registers 13th tool `memory_compact_context` forwarding strictly over HTTP to `POST /v1/spaces/{space_id}/compact-context`.
- Adds `_SpaceScopedMCPASGIApp` in `src/memohub/mcp_server/server.py` (stdlib + Starlette + httpx only, passing thin-shell AST gate):
  - Accepts both `{cfg.path}` and `{cfg.path}/{space_id}` (decoding `space_id`, rewriting `scope["path"] = cfg.path`, and setting per-request `ContextVar` default space).
  - Supports both global `Bearer {cfg.api_key}` and space-scoped `Bearer mh_sk_...` passthrough (validating `mh_sk_...` via Core REST `GET /v1/uri/ls?space_id={space_id}&uri=mem://` so invalid/revoked keys fail `401` and wrong-space keys fail `403` at the HTTP boundary).

## 7. Zero-Overhead Optional OTLP / Langfuse Tracing (`src/memohub/core/tracing.py`)

- Disabled by default (`MEMOHUB_ENABLE_OTEL=false`): `NoopTracer` allocates no span payloads or HTTP clients.
- When `MEMOHUB_ENABLE_OTEL=true`: fails fast with `ConfigurationError` if `MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT` is missing/invalid; enforces a strict zero-PII attribute whitelist (`tenant_id`, `space_id`, `operation`, `status`, `latency_ms`, `degraded`, `tokens`, `item_count`, `hops`, `search_mode`, `reranked`, `offloaded_count`, `http_status`), dropping any raw text/query/subject_id/credential attribute; exports OTLP/HTTP JSON Fail-Open so tracing outages never break MemoHub operations.
