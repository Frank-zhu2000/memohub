# Proposal: v1.2-M2 — External Sync Cursor Ledger (25-Table PG FORCE RLS), Local Watch, Git Ingest & CloudEvents 1.0

## Why
MemoHub v1.2-M1 brought governed multimodal attachments into the core. To act as a continuously up-to-date personal and team memory hub, MemoHub needs an incremental, zero-plaintext-credential external connector framework plus standards-based event ingestion:
1. A symmetric dual-profile sync cursor ledger (`sync_connectors`, `sync_cursors`) in SQLite and PostgreSQL 16 (`FORCE ROW LEVEL SECURITY`, expanding total tenant-isolated tables from 23 to **25**), enforcing strict `env:<VAR_NAME>` credential references, anti-laundering visibility rules, and upstream deletion tombstones cascading through `RetractionService`.
2. Pure-HTTP thin-shell connectors (`src/memohub/connectors/`, AST-gated with zero core/DB imports) for local directory watching (`memohub watch <dir>`) and Git commit/file incremental ingestion (`memohub ingest-git <repo>`).
3. Standards-compliant **CloudEvents 1.0** ingestion on `POST /v1/spaces/{space_id}/events` that automatically builds same-visibility-bucket `LinkType.CAUSAL` edges ordered by `occurred_at` (`time`).

## What Changes
- **Dual-Profile Storage & 25-Table PG `FORCE RLS`**: Add `012_v12_connectors_and_cursors.sql`, 8 symmetric `StorageRepository` methods (total 102), 25-table RTBF zero-residue erasure, `env:<VAR_NAME>` credential validation, and owner/admin gating for `team`-visibility connectors.
- **Tombstone & Cascade Retraction**: `POST /v1/connectors/{id}:tombstone` marks cursors tombstoned, deletes linked resources/attachments, invalidates linked L1 memories, and invokes `RetractionService.cascade_after_invalidation(...)` to retract/recalculate affected `L2_observation`s.
- **Pure-HTTP Thin-Shell Connectors & CLI**: Add `src/memohub/connectors/{http_client,watch,git_ingest}.py`, `memohub watch <dir>`, and `memohub ingest-git <repo>`, enforced by `tests/test_thin_shell_boundaries.py`.
- **CloudEvents 1.0 & Automatic Causal Graph Edges**: Extend `POST /v1/spaces/{space_id}/events` to accept CloudEvents 1.0 (`application/cloudevents+json` or `specversion="1.0"`) with raw-body HMAC verification, WriteGuard sanitization, L1 event anchoring, and automatic `LinkType.CAUSAL` edge creation by `occurred_at` / `causationid`.

## Non-Goals
- GitHub & Feishu/Lark remote sync connectors, MCP tools #14/#15, and `/console` UI panels are deferred to `v1.2-M3`.
- Live provider tests, showcase refresh, and `v1.2.0` tag release are deferred to `v1.2-M4`.
