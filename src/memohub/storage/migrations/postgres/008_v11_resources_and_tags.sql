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
    pii_redacted BOOLEAN NOT NULL DEFAULT FALSE,
    matched_guard_rules_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    media_type TEXT NOT NULL DEFAULT 'text/markdown',
    attachment_uri TEXT,
    source_connector TEXT,
    external_etag TEXT,
    external_ref TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ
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
    fts_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', fts_tokens)) STORED,
    embedding vector({{EMBEDDING_DIM}}),
    content_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_res
    ON resource_chunks (tenant_id, space_id, resource_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_subj
    ON resource_chunks (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_rchunks_tenant_space_uri
    ON resource_chunks (tenant_id, space_id, uri_path);
CREATE INDEX IF NOT EXISTS idx_rchunks_fts_gin
    ON resource_chunks USING gin (fts_tsv);
CREATE INDEX IF NOT EXISTS idx_rchunks_embedding_hnsw
    ON resource_chunks USING hnsw (embedding vector_cosine_ops);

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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, target_kind, target_id, tag)
);

CREATE INDEX IF NOT EXISTS idx_tags_tenant_space_tag
    ON memory_tags (tenant_id, space_id, tag, target_kind);
CREATE INDEX IF NOT EXISTS idx_tags_tenant_space_subj
    ON memory_tags (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_tags_target
    ON memory_tags (tenant_id, target_kind, target_id);

ALTER TABLE memory_resources ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_resources FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_resources_tenant_isolation ON memory_resources;
CREATE POLICY memory_resources_tenant_isolation ON memory_resources
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE resource_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE resource_chunks FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS resource_chunks_tenant_isolation ON resource_chunks;
CREATE POLICY resource_chunks_tenant_isolation ON resource_chunks
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_tags ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_tags FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_tags_tenant_isolation ON memory_tags;
CREATE POLICY memory_tags_tenant_isolation ON memory_tags
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
