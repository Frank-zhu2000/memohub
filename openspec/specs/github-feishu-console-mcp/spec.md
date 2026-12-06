# github-feishu-console-mcp Specification

## Purpose
Define the pure-HTTP GitHub and Feishu incremental sync connectors, unified `memohub sync` CLI, MCP tools #14–#15 (`memory_read_attachment`, `memory_connector_status`), and zero-build CSP-safe `/console` multimodal attachment and external connector governance panels.

## Requirements

### Requirement: GitHub Pure-HTTP Incremental Sync Connector
The system SHALL provide a pure-HTTP `GitHubSyncConnector` (zero core/DB imports) that incrementally synchronizes GitHub Issues, Pull Requests, and repository Docs into MemoHub `/v1/*` REST endpoints using runtime-resolved `env:<VAR_NAME>` credentials.

#### Scenario: Incremental sync, unchanged skip, and deletion tombstone
- **WHEN** `GitHubSyncConnector.sync_once()` runs against mocked GitHub REST v3 endpoints with a valid `env:<VAR>` token
- **THEN** Issues, PRs, and configured Markdown docs are ingested as `rag_only` resources with deterministic `external_id` cursors, unchanged items are skipped on re-sync, removed docs trigger `POST /v1/connectors/{id}:tombstone`, and zero plaintext tokens are persisted in `sync_connectors.config_json` or error messages.

#### Scenario: Missing credential env var fails fast
- **WHEN** `GitHubSyncConnector` is configured with a missing or invalid `credential_ref` environment variable
- **THEN** it SHALL raise `ConfigurationError` immediately without making unauthenticated upstream writes or silent fallbacks.

### Requirement: Feishu/Lark Pure-HTTP Incremental Sync Connector
The system SHALL provide a pure-HTTP `FeishuSyncConnector` (zero core/DB imports) that exchanges `env:<APP_ID_VAR>` and `env:<APP_SECRET_VAR>` for an in-memory `tenant_access_token` and incrementally synchronizes Feishu Drive/Wiki Docx documents into MemoHub `/v1/*` endpoints.

#### Scenario: Tenant token exchange, Docx sync, and deletion tombstone
- **WHEN** `FeishuSyncConnector.sync_once()` runs against mocked Feishu OpenAPI endpoints
- **THEN** it obtains `tenant_access_token` purely in memory, ingests Docx raw content with SHA-256 cursor tracking, tombstones removed documents on subsequent polls, and never persists plaintext app secrets or tenant tokens.

### Requirement: 15 MCP Tools Including Multimodal Attachments & Connector Status
The MCP server thin shell SHALL expose 15 pure-HTTP tools including `memory_read_attachment` and `memory_connector_status` while respecting `/mcp/{space_id}` path-scoped isolation and `mh_sk_` Bearer authentication.

#### Scenario: Reading attachments and inspecting connector cursors over MCP
- **WHEN** an MCP client invokes `memory_read_attachment` (list or read by `attachment_id` with L0/L1/L2 tier) or `memory_connector_status` (list connectors or inspect connector cursors)
- **THEN** the MCP server forwards exclusively to `/v1/spaces/{space_id}/attachments`, `/v1/attachments/{id}`, `/v1/uri/read`, `/v1/spaces/{space_id}/connectors`, and `/v1/connectors/{id}/cursors` without exposing secrets or bypassing ACL/RLS.

### Requirement: Zero-Build CSP-Safe /console Multimodal & Connector Panels
The `/console` governance UI SHALL provide `panel-attachments` (upload, list, sanitized text & safe raster preview, reparse, delete) and `panel-connectors` (connector list, `credential_ref` badges, cursor viewer, tombstone, delete) with zero external CDN URLs, zero `innerHTML`/unsafe DOM sinks, zero inline event handlers, and strict OpenAPI `/v1/*` route alignment.

#### Scenario: Console static security gates and live REST smoke pass
- **WHEN** `/console` assets and live REST routes are tested
- **THEN** all security headers (`Content-Security-Policy`, `X-Content-Type-Options`, `Referrer-Policy`, `Cache-Control`) remain enforced, zero unsafe DOM sinks or external URLs exist, every referenced `/v1/*` route exists in `docs/openapi.json`, and every `byId(...)` reference binds to an existing element in `index.html`.
