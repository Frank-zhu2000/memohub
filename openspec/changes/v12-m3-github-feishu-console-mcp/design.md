# Design: v1.2-M3 GitHub/Feishu Sync, 15 MCP Tools & /console Panels

## Architecture & Thin-Shell Boundaries

1. **Zero Core/DB Changes**: All M3 features consume existing v1.2-M1/M2 `/v1/*` REST APIs (`attachments`, `connectors`, `cursors`, `:tombstone`, `retain`, `uri/read`). Zero imports of `memohub.core`, `memohub.storage`, DB drivers, or `.repo` access are permitted in `connectors/`, `cli.py`, `mcp_server/`, or `console/`.
2. **Credential-Free Persistence & SSRF Guards**:
   - `GitHubSyncConnector` resolves its Bearer token strictly from `credential_ref` (`env:<VAR_NAME>`) at runtime; `FeishuSyncConnector` resolves `app_id_ref` and `app_secret_ref` (`env:<VAR_NAME>`) at runtime and caches `tenant_access_token` only in memory.
   - Missing or malformed credential references fail fast with `ConfigurationError` (no silent fallback).
   - Upstream API base URLs reject non-`http`/`https` schemes, embedded credentials, and private/loopback/link-local hosts unless explicitly opted in (`allow_private_base_url=True` or injected test `transport`).
   - All tokens and secrets are redacted from error messages and never written into `sync_connectors.config_json`.
3. **Incremental Sync & Deletion Tombstones**:
   - Deterministic `external_id` keys (`github:issue:<n>`, `github:pr:<n>`, `github:doc:<path>`; `feishu:doc:<token>`, `feishu:wiki:<node_token>`).
   - SHA-256 content hashes skip unchanged documents; edits replace `resource_id` and rely on server-side `PUT /v1/connectors/{id}/cursors` cleanup of superseded resources; deletions/removed items invoke `POST /v1/connectors/{id}:tombstone` to soft-delete resources and cascade-retract derived observations.
4. **MCP Tools #14 & #15**:
   - `memory_read_attachment`: reads attachment metadata (`GET /v1/attachments/{id}`), optionally fetches progressive `L0`/`L1`/`L2` view (`GET /v1/uri/read`), or lists space attachments (`GET /v1/spaces/{space_id}/attachments`), honoring `/mcp/{space_id}` path-scoped overrides and `mh_sk_` keys.
   - `memory_connector_status`: lists connectors (`GET /v1/spaces/{space_id}/connectors`) or inspects a specific connector plus cursors (`GET /v1/connectors/{id}` + `GET /v1/connectors/{id}/cursors`).
5. **Zero-Build CSP-Safe `/console` Panels**:
   - `panel-attachments` and `panel-connectors` use pure DOM helpers (`createElement`, `textContent`, `replaceChildren`), zero `innerHTML`/`outerHTML`/`eval`/`localStorage`, zero external URLs, and exact OpenAPI `/v1/*` route templates.
   - Authenticated raster image previews (`image/png`, `image/jpeg`, `image/webp` only; SVG strictly excluded) fetch `/v1/attachments/{id}/content` with session headers and render via `FileReader.readAsDataURL` under the existing `img-src 'self' data:` CSP.
