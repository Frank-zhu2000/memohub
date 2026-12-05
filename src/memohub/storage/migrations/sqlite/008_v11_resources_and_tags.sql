CREATE TABLE IF NOT EXISTS memory_resources (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    summary_l0 TEXT NOT NULL DEFAULT '',
    outline_l1 TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    line_count INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    pii_redacted INTEGER NOT NULL DEFAULT 0,
    matched_guard_rules_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    media_type TEXT NOT NULL DEFAULT 'text/markdown',
    attachment_uri TEXT,
    source_connector TEXT,
    external_etag TEXT,
    external_ref TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_resources_active_hash
    ON memory_resources (tenant_id, space_id, subject_id, content_hash)
    WHERE status = 'active' AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_resources_tenant_space_uri
    ON memory_resources (tenant_id, space_id, uri_path);
CREATE INDEX IF NOT EXISTS idx_resources_tenant_space_subj
    ON memory_resources (tenant_id, space_id, subject_id, status);
CREATE INDEX IF NOT EXISTS idx_resources_tenant_created
    ON memory_resources (tenant_id, space_id, created_at);

CREATE TABLE IF NOT EXISTS resource_chunks (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    heading_breadcrumb TEXT NOT NULL DEFAULT '',
    start_line INTEGER NOT NULL DEFAULT 1,
    end_line INTEGER NOT NULL DEFAULT 1,
    text TEXT NOT NULL,
    fts_tokens TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_res
    ON resource_chunks (tenant_id, space_id, resource_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_subj
    ON resource_chunks (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_uri
    ON resource_chunks (tenant_id, space_id, uri_path);

CREATE VIRTUAL TABLE IF NOT EXISTS resource_chunks_fts USING fts5(
    chunk_id UNINDEXED,
    tenant_id UNINDEXED,
    space_id UNINDEXED,
    fts_tokens,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS memory_tags (
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL DEFAULT 'mem://',
    agent_id TEXT NOT NULL DEFAULT 'default',
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, target_kind, target_id, tag)
);

CREATE INDEX IF NOT EXISTS idx_tags_tenant_space_tag
    ON memory_tags (tenant_id, space_id, tag, target_kind);
CREATE INDEX IF NOT EXISTS idx_tags_tenant_space_subj
    ON memory_tags (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_tags_target
    ON memory_tags (tenant_id, target_kind, target_id);
