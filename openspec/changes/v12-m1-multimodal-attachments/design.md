# Design: v1.2-M1 — Encrypted Multimodal Attachments & Pluggable Parsers

## 1. Storage & Dual-Profile Schema (`011_v12_attachments.sql`)

Table `memory_attachments` (symmetric SQLite + PostgreSQL 16 with `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` on `current_setting('app.tenant_id', true)`):
- Identity & ACL: `id`, `tenant_id`, `space_id`, `subject_id`, `agent_id`, `visibility`, `uri_path` (`mem://.../attachments/<id>`).
- File & Integrity: `filename`, `media_type`, `modality` (`image` | `document` | `audio` | `video`), `byte_size`, `sha256`, `storage_backend` (`local` | `s3`), `blob_uri`, `encrypted` (`BOOLEAN`), `kek_id`, `subject_key_hash`.
- Parsing & Ingest Lifecycle: `ingest_mode` (`rag_only` | `memory` | `both`), `parse_mode` (`sync` | `async`), `parse_status` (`pending` | `processing` | `done` | `failed`), `parser_provider`, `extracted_text`, `summary_l0`, `pii_redacted`, `matched_guard_rules_json`, `parse_error`, `resource_id`, `source_id`, `metadata_json`.
- Timestamps & Soft/Hard Lifecycle: `status` (`active` | `deleted`), `created_at`, `updated_at`, `deleted_at`.

## 2. Dual-Profile `AttachmentBlobStore`

- **Personal (`mode=personal`, archive disabled)**: writes to `./data/attachments/{tenant_id}/{subject_hash}/{att_id}.bin` (or `.enc` using `AES-256-GCM` with `KmsProvider` when `MEMOHUB_KMS_MASTER_KEY` is set). Path-traversal protected; SHA-256 verified on read (`ArchiveIntegrityError` on tamper).
- **Team (`mode=team`)**: requires KMS + `ColdArchiveBackend` (S3/MinIO) and uses the SAME per-subject `subject_keys` DEK as `cold_archive_blobs` (`{prefix}/attachments/{tenant_id}/{subject_hash}/{att_id}.enc`).
  - RTBF `execute_erasure` deletes all subject attachment blobs, wipes `memory_attachments` rows, shreds the subject DEK (rendering any orphaned ciphertext permanently unrecoverable with `CryptoShreddedError` HTTP `410`), and verifies 0 residue across all 23 tables + local/S3 attachment blobs.

## 3. Pluggable Pure-HTTP Parsers (`multimodal_parsers.py`)

- Magic-byte & MIME sniffing validates uploaded bytes before storage or parsing (rejecting mismatched/oversized payloads with HTTP `422` / `413`).
- `VlmClient`: OpenAI-compatible `/chat/completions` vision payload with base64 data URI, `MEMOHUB_VLM_BASE_URL` / `MEMOHUB_VLM_API_KEY` / `MEMOHUB_VLM_MODEL` (fail-fast `ConfigurationError` when key missing).
- `MinerUClient`: `MEMOHUB_MINERU_MODE="cloud_v4"|"self_hosted"`, `MEMOHUB_MINERU_BASE_URL`, `MEMOHUB_MINERU_API_KEY`; supports cloud v4 task create + poll + markdown fetch and self-hosted sync parse (fail-fast `ConfigurationError` when key/URL missing).
- `AsrClient`: `MEMOHUB_ASR_MODE="openai"|"dashscope"`, `MEMOHUB_ASR_BASE_URL`, `MEMOHUB_ASR_API_KEY`, `MEMOHUB_ASR_MODEL`; formats segments with `[mm:ss]` timestamps; optional system `ffmpeg` extraction for video containers when present on `PATH`, clean `InvalidInputError` when absent and container not directly accepted.
- `MarkdownCodeParser`: deterministic zero-dep parser for `.md`, `.txt`, `.py`, `.ts`, `.js`, `.go`, `.rs`, `.sql`, `.json`, `.yaml` producing heading/symbol skeleton + line-numbered text.
- Mandatory `WriteGuard` pass on ALL parser outputs before writing `extracted_text`, `memory_resources`, or L0 `memory_sources`.
- `UsageOperation` adds `VLM`, `PARSE`, `ASR` so cost/token accounting flows cleanly into `usage_ledger`.
