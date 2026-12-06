# Design: v1.2-M2 — Sync Connector Ledger, Watch/Git Thin Shells & CloudEvents 1.0

## 1. Symmetric Schema & 25-Table PG FORCE RLS (`012_v12_connectors_and_cursors.sql`)
- `sync_connectors`: stores `(id, tenant_id, space_id, subject_id, agent_id, kind, name, visibility, uri_path, credential_ref, config_json, status, last_sync_at, last_error, created_by, created_at, updated_at)`. Unique `(tenant_id, space_id, kind, name)`.
- `sync_cursors`: stores `(id, tenant_id, connector_id, space_id, subject_id, external_id, external_etag, content_sha256, resource_id, attachment_id, source_id, uri_path, status, last_synced_at, tombstoned_at, metadata_json)`. Unique `(tenant_id, connector_id, external_id)`.
- PostgreSQL 16 enables `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` with `current_setting('app.tenant_id', true)` on both tables (25 total tenant tables).
- Both tables participate in `preview_subject_erasure`, `cascade_erase_subject`, and `verify_subject_erasure_residue`.

## 2. Connector Security & Tombstone Cascade
- **Zero plaintext secrets in DB**: `credential_ref` MUST be `None` or match `^env:[A-Z][A-Z0-9_]{0,127}\Z`. `config` dicts reject secret-like keys (`token`, `secret`, `password`, `api_key`, `access_key`, `private_key`, `authorization`, `cookie`).
- **Anti-laundering visibility**: Connectors default to `Visibility.PRIVATE`; creating/updating a connector with `Visibility.TEAM` requires caller to be space `owner` or tenant `admin`.
- **Tombstone cascade**: `POST /v1/connectors/{id}:tombstone` marks matching cursors `tombstoned`, deletes linked `memory_resources` / `memory_attachments`, invalidates active L1 memories derived from `cursor.source_id`, and invokes `RetractionService.cascade_after_invalidation(...)`.

## 3. Pure-HTTP Thin-Shell Connectors (`src/memohub/connectors/`)
- Strictly AST-gated in `tests/test_thin_shell_boundaries.py`: zero imports of `memohub.core`, `memohub.storage`, `sqlite3`, `psycopg`, `redis`, `jieba`, or `.repo`.
- `DirectoryWatchConnector` (`memohub watch <dir>`): cross-platform polling scanner (`--once` / `--interval`), skips `.git`, `.venv`, `node_modules`, `__pycache__`, `.env*`, `*.key`, `*.pem`, `*.db`, computes SHA-256 deltas against remote cursors, uploads text/Markdown/code via `/retain` (`rag_only`) and optional media via `/attachments`, and emits `:tombstone` for deleted paths.
- `GitIngestConnector` (`memohub ingest-git <repo>`): shells out to `git -C <repo>` (UTF-8, bounded timeout) to ingest commit summaries (carrying commit `occurred_at` and file stats) and optional tracked docs/code incrementally, tombstoning deleted files on subsequent runs.

## 4. CloudEvents 1.0 Causal Ingestion on `/v1/spaces/{space_id}/events`
- Detects `specversion == "1.0"` or `Content-Type: application/cloudevents+json` after raw-body HMAC-SHA256 verification.
- Sanitizes all event text/data via `WriteGuard`, persists L0 event idempotently by `ce:<source>:<id>`, projects structured slots, anchors a deterministic L1 event memory item in the caller's visibility bucket, and creates `LinkType.CAUSAL` edges in `memory_links` linking from explicit `causationid` (or the immediately preceding same-bucket event ordered by `occurred_at`) to the new event memory.
