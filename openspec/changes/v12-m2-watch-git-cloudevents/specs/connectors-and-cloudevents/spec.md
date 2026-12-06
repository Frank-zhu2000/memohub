# connectors-and-cloudevents Specification

## Purpose
Defines MemoHub's dual-profile sync connector and cursor ledger (25-table PG `FORCE RLS`), zero-plaintext credential governance, upstream deletion tombstones with cascade retraction, pure-HTTP `watch` and `ingest-git` thin shells, and CloudEvents 1.0 causal-edge ingestion.

## ADDED Requirements

### Requirement: Dual-Profile Sync Connector Ledger And 25-Table PG FORCE RLS
MemoHub SHALL persist connector registrations and incremental sync cursors in symmetric SQLite and PostgreSQL 16 `sync_connectors` and `sync_cursors` tables (with `FORCE ROW LEVEL SECURITY`, totaling 25 tenant-isolated tables), enforcing `env:<VAR_NAME>` credential references only, owner/admin gating for `team` connectors, SQL 4-tier ACL isolation, and 25-table zero-residue RTBF erasure.

#### Scenario: Plaintext credentials are rejected and unauthorized callers cannot read or launder connectors
- **WHEN** a caller registers a connector with a raw API token instead of `env:<VAR_NAME>` or a non-owner member attempts to create a `team`-visible connector
- **THEN** MemoHub MUST reject the request with validation or permission error without persisting plaintext secrets
- **AND** cross-tenant or unauthorized callers MUST see zero connector or cursor metadata.

### Requirement: Upstream Deletion Tombstone And Derived Observation Retraction
MemoHub SHALL expose `POST /v1/connectors/{connector_id}:tombstone` to mark deleted upstream external IDs as `tombstoned`, remove linked `memory_resources` and `memory_attachments`, invalidate active L1 memories linked to `source_id`, and cascade retraction through `RetractionService` to invalidate or recalculate affected `L2_observation` records.

#### Scenario: Deleting an upstream file tombstones its cursor and retracts derived memories
- **WHEN** a connector tombstones a previously ingested `external_id` linked to a resource, L1 memory, and derived L2 observation
- **THEN** the cursor status MUST transition to `tombstoned`, the linked resource and L1 memory MUST no longer be active in recall, and dependent L2 observations MUST be retracted or recalculated.

### Requirement: Pure-HTTP Thin-Shell Local Watch And Git Incremental Connectors
MemoHub SHALL provide pure-HTTP thin-shell connectors under `src/memohub/connectors/` (`memohub watch <dir>` and `memohub ingest-git <repo>`) that communicate exclusively via `/v1/*` HTTP APIs with zero core or storage imports, skip secret/system files (`.env*`, `*.key`, `*.pem`, `.git`), perform SHA-256 incremental upserts, and emit tombstones on file deletion.

#### Scenario: Directory watch and git ingest incrementally sync changes and tombstone deletions via HTTP
- **WHEN** `DirectoryWatchConnector` or `GitIngestConnector` runs across initial ingest, no-op rerun, modification, and file deletion
- **THEN** unchanged items MUST be skipped using remote cursors, modified files MUST re-ingest, deleted files MUST trigger `:tombstone`, and AST thin-shell gates MUST report zero violations.

### Requirement: CloudEvents 1.0 Event Ingestion With Automatic Causal Edges
MemoHub SHALL accept CloudEvents 1.0 payloads on `POST /v1/spaces/{space_id}/events` (with raw-body HMAC verification and `WriteGuard` sanitization), anchor deterministic L1 event items with `occurred_at`, and automatically create same-visibility-bucket `LinkType.CAUSAL` edges in `memory_links` ordered by `occurred_at` or explicit `causationid`.

#### Scenario: Sequential CloudEvents create verified same-bucket causal edges queryable via light graph
- **WHEN** two related CloudEvents 1.0 envelopes arrive with increasing `time` timestamps (or explicit `causationid`) in the same space and visibility bucket
- **THEN** MemoHub MUST persist both events idempotently, create a `LinkType.CAUSAL` edge from the earlier event memory to the later one, and return the causal chain via `GET /v1/spaces/{space_id}/graph` without crossing tenant or visibility boundaries.
