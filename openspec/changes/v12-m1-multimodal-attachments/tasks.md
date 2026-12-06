# Tasks: v1.2-M1 — Encrypted Multimodal Attachments & Pluggable VLM / MinerU / ASR Parsers

## 1. Shared Contracts & Configuration
- [x] 1.1 Extend `src/memohub/config.py` with `MEMOHUB_VLM_*`, `MEMOHUB_MINERU_*`, `MEMOHUB_ASR_*`, `MEMOHUB_ATTACHMENT_DIR`, and `MEMOHUB_ATTACHMENT_MAX_BYTES` + redacted `doctor --json` diagnostics in `cli.py`.
- [x] 1.2 Extend `src/memohub/models.py` with `UsageOperation` (`VLM`, `PARSE`, `ASR`), `AttachmentModality`, `AttachmentParseStatus`, `AttachmentIngestMode`, `AttachmentRecord`, and attachment API request/response models.

## 2. Dual-Profile Storage & 23-Table PG FORCE RLS (Swarm Worker: `storage-rls`)
- [x] 2.1 Add symmetric migrations `src/memohub/storage/migrations/{sqlite,postgres}/011_v12_attachments.sql` (`memory_attachments`, 23rd PG `FORCE RLS` table).
- [x] 2.2 Implement symmetric `StorageRepository` / `SqliteRepository` / `PostgresRepository` attachment CRUD, SQL 4-tier ACL queries, `max_storage_bytes` inclusion, and 23-table zero-residue `cascade_erase_subject` + `verify_subject_erasure_residue`.
- [x] 2.3 Add `tests/test_v12_attachment_storage.py` and update `tests/test_postgres_repo.py` / `tests/test_sqlite_repo.py` for 23 RLS tables and new repository methods.

## 3. Dual-Profile Blob Store & Pure-HTTP Parsers (Swarm Worker: `providers`)
- [x] 3.1 Implement `src/memohub/core/attachment_store.py` (`AttachmentBlobStore`, `LocalAttachmentBlobStore`, `S3AttachmentBlobStore`, KMS AES-256-GCM envelope encryption, SHA-256 verification, zero-residue subject deletion).
- [x] 3.2 Implement `src/memohub/core/multimodal_parsers.py` (magic-byte/MIME validator, `VlmClient`, `MinerUClient` v4 async + self-hosted sync, `AsrClient` OpenAI + DashScope async + optional `ffmpeg` extract, `MarkdownCodeParser`, `ParserRegistry`).
- [x] 3.3 Add `tests/test_v12_multimodal_providers.py` covering offline `MockTransport` parsing, fail-fast `ConfigurationError`, tamper/shred errors, and optional `ffmpeg` fallback.

## 4. Core Engine, RTBF, URI Views, REST API & Independent Review
- [x] 4.1 Integrate attachment ingest (`sync`/`async`/`auto`), modality-aware routing (`both` vs `rag_only`), `WriteGuard` post-parse sanitization, `max_storage_bytes` quota, `usage_ledger`, `mem://.../attachments/<id>` URI views, and RTBF crypto-shredding in `engine.py`, `erasure.py`, `uri_projector.py`, and `api/app.py`.
- [x] 4.2 Sync `docs/openapi.json`, add end-to-end TDD suite `tests/test_v12_attachments_e2e.py`, run independent `/swarm` branch review (`reviewer`), fix any findings, and verify Ruff + Pytest (`-W error`) + AST thin-shell gates + 3-Job CI green.
