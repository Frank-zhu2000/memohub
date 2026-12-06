# Proposal: MemoHub v1.2-M3 GitHub/Feishu Pure-HTTP Connectors, 15 MCP Tools & /console Panels

## Why

With v1.2-M1 (encrypted multimodal attachments) and v1.2-M2 (25-table PG `FORCE RLS` sync ledger, `memohub watch`, `memohub ingest-git`, and CloudEvents 1.0) merged, teams need two more high-frequency external knowledge sources—GitHub (Issues/PRs/Docs) and Feishu/Lark (Drive/Wiki/Docx)—plus first-class visibility and control over multimodal attachments and sync connectors from both MCP agents and the zero-build `/console` governance UI. All additions remain pure-HTTP thin shells with zero new DB tables, zero new `StorageRepository` methods, and zero heavy dependencies.

## What Changes

- **GitHub & Feishu Pure-HTTP Incremental Sync Connectors**: Add `src/memohub/connectors/github_sync.py` and `src/memohub/connectors/feishu_sync.py` plus unified `memohub sync --provider github|feishu` CLI command using `env:<VAR>` credential references, SHA-256 incremental cursors, and deletion tombstones.
- **MCP Thin Shell Expanded to 15 Tools**: Add `memory_read_attachment` (#14) and `memory_connector_status` (#15) in `src/memohub/mcp_server/server.py`, and sync `packages/agent-plugin/` documentation.
- **Zero-Build `/console` Multimodal & Connector Panels**: Add `panel-attachments` (multipart upload, status/modality table, sanitized text & safe raster preview, reparse/delete) and `panel-connectors` (connector list, `credential_ref` badges, cursor inspection, tombstone/delete) in `src/memohub/console/static/`.

## Impact

- Affected specs: new `github-feishu-console-mcp` capability spec (25th spec).
- Affected code: `src/memohub/connectors/{github_sync,feishu_sync,__init__}.py`, `src/memohub/cli.py`, `src/memohub/mcp_server/server.py`, `src/memohub/console/static/{index.html,console.js,console.css}`, `packages/agent-plugin/`, and unit/integration tests.
- Database / Core impact: Zero schema migrations, zero new core/storage methods; 100% pure-HTTP thin shells over existing `/v1/*` APIs.
