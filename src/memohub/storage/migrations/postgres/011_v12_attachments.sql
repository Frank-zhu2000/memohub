-- MemoHub v1.2-M1: Multimodal Attachments Metadata (PG16 FORCE RLS)
-- Total PostgreSQL tenant-isolated FORCE RLS business tables: 23.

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
    byte_size BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    storage_backend TEXT NOT NULL DEFAULT 'local',
    blob_uri TEXT NOT NULL DEFAULT '',
    encrypted BOOLEAN NOT NULL DEFAULT FALSE,
    kek_id TEXT,
    subject_key_hash TEXT,
    ingest_mode TEXT NOT NULL DEFAULT 'rag_only',
    parse_mode TEXT NOT NULL DEFAULT 'sync',
    parse_status TEXT NOT NULL DEFAULT 'pending',
    parser_provider TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    summary_l0 TEXT NOT NULL DEFAULT '',
    pii_redacted BOOLEAN NOT NULL DEFAULT FALSE,
    matched_guard_rules_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    parse_error TEXT,
    resource_id TEXT,
    source_id TEXT,
    tags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ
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

ALTER TABLE memory_attachments ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_attachments FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_attachments_tenant_isolation ON memory_attachments;
CREATE POLICY memory_attachments_tenant_isolation ON memory_attachments
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
