# Proposal: v1.2-M1 — Encrypted Multimodal Attachments & Pluggable VLM / MinerU / ASR Parsers

## Why

MemoHub `v1.1.0` unified text memories, RAG resources, and ACL-safe `grep`, but real engineering and knowledge workflows also rely on screenshots, architecture diagrams, multi-page PDFs, source files, and recorded meetings/voice notes. Storing raw files outside MemoHub breaks tenant isolation, leaks PII, and leaves orphaned binary artifacts after Right-to-be-Forgotten (RTBF) erasure.

## What Changes

- Add symmetric dual-profile migration `011_v12_attachments.sql` (`memory_attachments`, bringing PostgreSQL 16 tenant-isolated `FORCE RLS` tables from 22 to **23**) and symmetric `StorageRepository` methods for attachment CRUD, parse-status tracking, storage byte accounting, and 23-table zero-residue subject erasure.
- Add dual-profile `AttachmentBlobStore` (`src/memohub/core/attachment_store.py`): Personal mode stores blobs in `./data/attachments/` (AES-256-GCM when KMS master key is configured, or controlled local store with SHA-256 integrity verification); Team mode enforces KMS per-subject DEK (`subject_keys`) + S3/MinIO ciphertext storage so RTBF DEK crypto-shredding permanently destroys both cold archives and multimodal originals in one operation.
- Add pure-HTTP pluggable multimodal parsers (`src/memohub/core/multimodal_parsers.py`):
  - `VlmClient` (`MEMOHUB_VLM_*`, OpenAI-compatible vision endpoints such as Bailian Qwen-VL / StepFun Step-1V),
  - `MinerUClient` (`MEMOHUB_MINERU_*`, supporting MinerU Cloud v4 async task polling and self-hosted sync endpoints),
  - `AsrClient` (`MEMOHUB_ASR_*`, supporting OpenAI-compatible `/audio/transcriptions` and Bailian DashScope async ASR; zero mandatory `ffmpeg` dependency, optional system `ffmpeg` audio extraction when present),
  - `MarkdownCodeParser` (zero-dependency Markdown/code AST skeleton parser),
  - Magic-byte / MIME validation and strict fail-fast `ConfigurationError` when required provider keys are missing.
- Wire modality-aware ingestion (`images` default `ingest_mode="both"`, `documents`/`audio`/`video` default `ingest_mode="rag_only"`, caller overridable), mandatory `WriteGuard` sanitization on all extracted text, `sync`/`async`/`auto` parse execution tracked in `memory_attachments.parse_status`, `max_storage_bytes` quota accounting, and `usage_ledger` operations (`vlm`, `parse`, `asr`).
- Add REST endpoints (`POST /v1/spaces/{space_id}/attachments`, `GET /v1/spaces/{space_id}/attachments`, `GET /v1/attachments/{attachment_id}`, `GET /v1/attachments/{attachment_id}/content`, `POST /v1/attachments/{attachment_id}:reparse`, `DELETE /v1/attachments/{attachment_id}`) and `mem://.../attachments/<id>` L0/L1/L2 progressive URI views.

## Impact

- Affected specs: `multimodal-attachments` (new).
- Affected code: `config.py`, `models.py`, `storage/migrations/{sqlite,postgres}/011_v12_attachments.sql`, `storage/{base,sqlite_repo,postgres_repo}.py`, `core/{attachment_store,multimodal_parsers,erasure,engine,uri_projector}.py`, `api/app.py`, `cli.py` (`doctor --json`), `docs/openapi.json`.
- Zero heavy local ML/OCR/ffmpeg dependencies added; 100% offline deterministic TDD via `httpx.MockTransport`.
