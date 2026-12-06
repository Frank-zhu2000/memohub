-- MemoHub v1.2-M1: Multimodal Attachments Metadata (Symmetric SQLite)

CREATE TABLE IF NOT EXISTS memory_attachments (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    modality TEXT NOT NULL,
    byte_size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    storage_backend TEXT NOT NULL DEFAULT 'local',
    blob_uri TEXT NOT NULL DEFAULT '',
    encrypted INTEGER NOT NULL DEFAULT 0,
    kek_id TEXT,
    subject_key_hash TEXT,
    ingest_mode TEXT NOT NULL DEFAULT 'rag_only',
    parse_mode TEXT NOT NULL DEFAULT 'sync',
    parse_status TEXT NOT NULL DEFAULT 'pending',
    parser_provider TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    summary_l0 TEXT NOT NULL DEFAULT '',
    pii_redacted INTEGER NOT NULL DEFAULT 0,
    matched_guard_rules_json TEXT NOT NULL DEFAULT '[]',
    parse_error TEXT,
    resource_id TEXT,
    source_id TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_attachments_active_sha256
    ON memory_attachments (tenant_id, space_id, subject_id, sha256)
    WHERE status = 'active' AND deleted_at IS NULL AND sha256 != '';
CREATE INDEX IF NOT EXISTS idx_attachments_tenant_space_status
    ON memory_attachments (tenant_id, space_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_attachments_tenant_space_subj
    ON memory_attachments (tenant_id, space_id, subject_id, status);
CREATE INDEX IF NOT EXISTS idx_attachments_tenant_space_uri
    ON memory_attachments (tenant_id, space_id, uri_path);
CREATE INDEX IF NOT EXISTS idx_attachments_tenant_parse_status
    ON memory_attachments (tenant_id, space_id, modality, parse_status);
