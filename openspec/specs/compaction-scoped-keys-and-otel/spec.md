# compaction-scoped-keys-and-otel Specification

## Purpose
定义 MemoHub 按目标上下文压缩（WriteGuard 卸载至可恢复 refs/*.md 与可选 Decision Model 计费）、按空间最小权限 Scoped API Key（SHA-256 哈希落库与 401/403 边界），以及零开销可选零 PII OTLP/Langfuse Tracing 契约。

## Requirements

### Requirement: Goal-Aware Context Compaction With WriteGuard Refs Offloading
MemoHub SHALL provide `POST /v1/spaces/{space_id}/compact-context` to compact conversation histories within `budget_tokens` while deterministically preserving `system`, `pinned=true`, and recent `keep_recent_turns` turns losslessly. Low-value older verbose or `tool` turns SHALL pass through `WriteGuard` before offloading into `mem://.../refs/{source_id}.md` pointers, with optional Decision Model scoring recorded under `UsageOperation.COMPACT`.

#### Scenario: Protected messages remain lossless while oversized tool outputs offload to redacted refs
- **WHEN** a caller invokes `POST /v1/spaces/{space_id}/compact-context` with a `system` message, a `pinned=true` message, older oversized `tool` outputs containing a phone number, recent turns, and a tight `budget_tokens`
- **THEN** the `system`, `pinned`, and recent turns MUST be returned intact with `status="kept"`
- **AND** the oversized `tool` output MUST be redacted via `WriteGuard`, persisted as an L0 `MemorySource` + `mem://.../refs/{source_id}.md` pointer, and remain recoverable via `GET /v1/uri/read?tier=L2` without leaking raw PII.

#### Scenario: Decision Model scoring records UsageOperation.COMPACT in usage_ledger
- **WHEN** `use_decision_model=true` is requested on `compact-context` when compaction is needed
- **THEN** MemoHub MUST invoke the configured Decision Model (falling back to `MEMOHUB_LLM_*` when unset) and record token usage in `usage_ledger` with `operation="compact"`.

### Requirement: Space-Scoped API Keys With Least-Privilege Enforcement
MemoHub SHALL support space-scoped API keys persisted as SHA-256 hashes in `scoped_api_keys` (never plaintext) via `POST /v1/spaces/{space_id}/keys`, `GET /v1/spaces/{space_id}/keys`, and `DELETE /v1/spaces/{space_id}/keys/{key_id}`. Requests authenticated with a space-scoped key MUST be restricted strictly to the bound `space_id` and granted permissions.

#### Scenario: Space-scoped key authorizes target space and blocks cross-space access with HTTP 403
- **WHEN** a space owner creates a scoped API key for `team:alpha` and uses it as `Authorization: Bearer mh_sk_...`
- **THEN** requests targeting `team:alpha` MUST succeed according to its permissions
- **AND** requests targeting `team:beta` or tenant-wide endpoints MUST return HTTP `403`
- **AND** listing keys MUST return only metadata and `key_prefix`, never plaintext key or `key_hash`.

#### Scenario: Revoked or expired space-scoped key is rejected with HTTP 401
- **WHEN** a scoped key is revoked via `DELETE /v1/spaces/{space_id}/keys/{key_id}` or past its `expires_at`
- **THEN** subsequent requests presenting that Bearer token MUST fail with HTTP `401`.

### Requirement: Zero-Overhead Optional OTLP Tracing With Strict Zero-PII Whitelist
MemoHub SHALL provide optional OTLP/HTTP JSON tracing controlled by `MEMOHUB_ENABLE_OTEL` (default `false`). When disabled, tracing MUST incur zero network I/O; when enabled, configuration MUST fail fast if `MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT` is missing, span attributes MUST obey a strict zero-PII whitelist, and export errors MUST fail open.

#### Scenario: Enabled OTLP tracer emits whitelisted operational spans without leaking PII
- **WHEN** `MEMOHUB_ENABLE_OTEL=true` with a configured OTLP HTTP endpoint and `retain` / `recall` execute
- **THEN** OTLP JSON spans MUST be exported containing only whitelisted operational attributes (`tenant_id`, `space_id`, `operation`, `latency_ms`, `status`, `degraded`, etc.)
- **AND** raw message content, query text, `subject_id`, and credentials MUST NOT appear anywhere in exported span payloads
- **AND** if the OTLP endpoint fails or times out, MemoHub API operations MUST still succeed.
