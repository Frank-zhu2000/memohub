# multimodal-attachments Specification

## Purpose
Defines MemoHub's dual-profile encrypted multimodal attachment storage, pluggable pure-HTTP VLM / MinerU / ASR / Markdown-Code parsers, modality-aware ingestion routing, ACL-protected playback, and zero-residue RTBF erasure.

## ADDED Requirements

### Requirement: Dual-Profile Encrypted Attachment Storage And 23-Table PG FORCE RLS
MemoHub SHALL store attachment metadata in symmetric SQLite and PostgreSQL 16 `memory_attachments` tables (with `FORCE ROW LEVEL SECURITY`, totaling 23 tenant-isolated tables) and store binary payloads via `AttachmentBlobStore` (local controlled/encrypted `./data/attachments/` in Personal mode; KMS per-subject shared DEK + S3/MinIO ciphertext in Team mode), enforcing `max_storage_bytes` quota and 0-residue RTBF crypto-shredding.

#### Scenario: Team attachment shares subject DEK and becomes unrecoverable after RTBF erasure
- **WHEN** a Team-mode attachment is uploaded, parsed, and erased via `POST /v1/subjects/{subject_id}/erasure` (`dry_run=false`)
- **THEN** the attachment blob, `memory_attachments` row, linked resources/chunks, and subject DEK MUST all be wiped or shredded with `total_residue = 0` across all 23 tables
- **AND** any orphaned ciphertext decryption attempt MUST raise `CryptoShreddedError` (HTTP `410`).

### Requirement: Pure-HTTP Pluggable Multimodal Parsers With Fail-Fast Config And WriteGuard
MemoHub SHALL validate magic bytes and MIME types and parse images (`VlmClient`), PDFs (`MinerUClient`), audio/video (`AsrClient`, zero mandatory `ffmpeg`), and Markdown/code (`MarkdownCodeParser`) via pure-HTTP pluggable clients. Missing required provider credentials MUST raise `ConfigurationError`, and 100% of extracted text MUST pass `WriteGuard` before persistence.

#### Scenario: Missing provider credentials fail fast and parsed PII is redacted by WriteGuard
- **WHEN** a PDF is uploaded without `MEMOHUB_MINERU_*` credentials
- **THEN** MemoHub MUST fail fast with `ConfigurationError`
- **AND** when a valid VLM, MinerU, or ASR response contains sensitive PII or prompt injection, `WriteGuard` MUST redact PII or block prompt injection before persisting resources or memories.

### Requirement: Modality-Aware Ingest Routing, Sync/Async Parsing, And ACL Playback
MemoHub SHALL default images to `ingest_mode="both"` and document/audio/video attachments to `ingest_mode="rag_only"`, support caller-selected `ingest_mode` and `parse_mode` (`sync`/`async`/`auto`) tracked in `parse_status`, and serve original bytes at `GET /v1/attachments/{id}/content` and L0/L1/L2 views at `mem://.../attachments/{id}` strictly under SQL 4-tier ACL and PG `FORCE RLS`.

#### Scenario: Unauthorized caller cannot read private attachment metadata, URI view, or binary content
- **WHEN** Alice uploads a `private` image attachment and Bob or another tenant queries `GET /v1/attachments/{id}`, `GET /v1/attachments/{id}/content`, `browse_uri`, or `recall`
- **THEN** all endpoints MUST deny access with zero metadata or byte leakage (`acl_leakage_count = 0`).
