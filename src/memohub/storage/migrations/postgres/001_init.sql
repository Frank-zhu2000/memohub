DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS spaces (
    id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'personal',
    owner_id TEXT NOT NULL,
    default_visibility TEXT NOT NULL DEFAULT 'private',
    config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, id)
);
CREATE INDEX IF NOT EXISTS idx_spaces_tenant ON spaces (tenant_id, id);

CREATE TABLE IF NOT EXISTS memory_sources (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    kind TEXT NOT NULL DEFAULT 'conversation',
    external_ref TEXT,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    pii_redacted BOOLEAN NOT NULL DEFAULT FALSE,
    matched_guard_rules_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    trust_level TEXT NOT NULL DEFAULT 'normal',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_hint TEXT,
    occurred_at TIMESTAMPTZ NOT NULL,
    operation_id TEXT NOT NULL DEFAULT '',
    extract_status TEXT NOT NULL DEFAULT 'pending',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL,
    deleted_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sources_dedup
    ON memory_sources (tenant_id, space_id, subject_id, content_hash)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_sources_queue
    ON memory_sources (tenant_id, space_id, subject_id, extract_status, created_at);

CREATE TABLE IF NOT EXISTS memory_items (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL,
    layer TEXT NOT NULL DEFAULT 'L1_fact',
    fact_type TEXT NOT NULL DEFAULT 'world',
    text TEXT NOT NULL,
    summary_l0 TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    fts_tokens TEXT NOT NULL DEFAULT '',
    fts_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', fts_tokens)) STORED,
    embedding vector({{EMBEDDING_DIM}}),
    attrs_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    recorded_at TIMESTAMPTZ NOT NULL,
    expired_at TIMESTAMPTZ,
    mentioned_at TIMESTAMPTZ NOT NULL,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.85,
    proof_count INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    extractor_model TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT 'v1',
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_items_lookup
    ON memory_items (tenant_id, space_id, status, valid_from, valid_to);
CREATE INDEX IF NOT EXISTS idx_items_hash
    ON memory_items (tenant_id, space_id, user_id, content_hash, status);
CREATE INDEX IF NOT EXISTS idx_items_uri
    ON memory_items (tenant_id, space_id, uri_path);
CREATE INDEX IF NOT EXISTS idx_items_embedding_hnsw
    ON memory_items USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_items_fts_gin
    ON memory_items USING gin (fts_tsv);

CREATE TABLE IF NOT EXISTS user_profiles (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    static_facts_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    dynamic_context_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    rendered_md TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE (tenant_id, space_id, subject_id)
);

CREATE TABLE IF NOT EXISTS memory_provenance (
    tenant_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    parent_memory_id TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (memory_id, source_id)
);
CREATE INDEX IF NOT EXISTS idx_prov_tenant_mem
    ON memory_provenance (tenant_id, memory_id);

CREATE TABLE IF NOT EXISTS memory_revisions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    actor_id TEXT NOT NULL DEFAULT 'system',
    before_json JSONB,
    after_json JSONB,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rev_tenant_mem
    ON memory_revisions (tenant_id, memory_id, created_at);

CREATE TABLE IF NOT EXISTS memory_acl (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    resource_uri_prefix TEXT NOT NULL DEFAULT 'mem://',
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    permission TEXT NOT NULL DEFAULT 'read',
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (tenant_id, space_id, resource_uri_prefix, principal_id)
);
CREATE INDEX IF NOT EXISTS idx_acl_lookup
    ON memory_acl (tenant_id, space_id, principal_id, permission);

ALTER TABLE spaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE spaces FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS spaces_tenant_isolation ON spaces;
CREATE POLICY spaces_tenant_isolation ON spaces
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_sources FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_sources_tenant_isolation ON memory_sources;
CREATE POLICY memory_sources_tenant_isolation ON memory_sources
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_items FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_items_tenant_isolation ON memory_items;
CREATE POLICY memory_items_tenant_isolation ON memory_items
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE user_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_profiles FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS user_profiles_tenant_isolation ON user_profiles;
CREATE POLICY user_profiles_tenant_isolation ON user_profiles
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_provenance ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_provenance FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_provenance_tenant_isolation ON memory_provenance;
CREATE POLICY memory_provenance_tenant_isolation ON memory_provenance
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_revisions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_revisions_tenant_isolation ON memory_revisions;
CREATE POLICY memory_revisions_tenant_isolation ON memory_revisions
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_acl ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_acl FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_acl_tenant_isolation ON memory_acl;
CREATE POLICY memory_acl_tenant_isolation ON memory_acl
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
