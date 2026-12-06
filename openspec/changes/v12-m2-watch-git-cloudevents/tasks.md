# Tasks: v1.2-M2 — Sync Connector Ledger (25-Table PG FORCE RLS), Watch/Git Thin Shells & CloudEvents 1.0

## 1. Shared Contracts & AST Thin-Shell Gate
- [ ] 1.1 Extend `src/memohub/models.py` with `ConnectorKind`, `ConnectorStatus`, `SyncCursorStatus`, `validate_credential_ref`, `SyncConnectorRecord`, `SyncCursorRecord`, connector/cursor/tombstone API models, `BusinessEventKind.CLOUDEVENTS`, and `CloudEventEnvelope`.
- [ ] 1.2 Register `src/memohub/connectors` in `tests/test_thin_shell_boundaries.py` to enforce zero core/DB imports across all connectors.

## 2. Dual-Profile Storage & 25-Table PG FORCE RLS (Swarm Worker: `connector-storage-rls`)
- [ ] 2.1 Add symmetric migrations `src/memohub/storage/migrations/{sqlite,postgres}/012_v12_connectors_and_cursors.sql` (`sync_connectors`, `sync_cursors`, 25 total PG `FORCE RLS` tables).
- [ ] 2.2 Implement 8 symmetric `StorageRepository` / `SqliteRepository` / `PostgresRepository` methods (102 total), SQL 4-tier ACL + owner/admin `team` connector guard, `list_active_memories_by_source`, and 25-table zero-residue RTBF erasure.
- [ ] 2.3 Add `tests/test_v12_connector_storage.py` and update `tests/test_sqlite_repo.py`, `tests/test_postgres_repo.py`, and `tests/storage_contract.py` for 25 RLS tables and 102 methods.

## 3. Pure-HTTP Local Watch & Git Ingest Thin Shells (Swarm Worker: `watch-git-shells`)
- [ ] 3.1 Implement `src/memohub/connectors/{__init__,http_client,watch,git_ingest}.py` communicating solely over `/v1/*` HTTP APIs with SHA-256 incremental sync, secret-file exclusions, and deletion tombstones.
- [ ] 3.2 Add offline TDD suite `tests/test_v12_watch_and_git_connectors.py` covering `MockTransport`, real temp Git repos, deletion tombstones, and thin-shell AST boundary checks.

## 4. Core Engine, Tombstone Cascade, CloudEvents 1.0, REST API, CLI & Independent Review
- [ ] 4.1 Wire connector CRUD, cursor upserts, tombstone deletion + `RetractionService` cascade, and CloudEvents 1.0 automatic `LinkType.CAUSAL` edge creation in `engine.py`, `slot_service.py`, `api/app.py`, and `cli.py` (`memohub watch` & `memohub ingest-git`).
- [ ] 4.2 Sync `docs/openapi.json` & `README.md` OpenAPI counts, add E2E TDD suite `tests/test_v12_connectors_and_cloudevents_e2e.py`, run independent `/swarm` branch review (`reviewer`), fix any findings, and verify Ruff + Pytest (`-W error`) + AST gate + 3-Job CI green.
