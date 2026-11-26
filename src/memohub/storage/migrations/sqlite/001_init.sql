PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS spaces (
    id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'personal',
    owner_id TEXT NOT NULL,
    default_visibility TEXT NOT NULL DEFAULT 'private',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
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
    pii_redacted INTEGER NOT NULL DEFAULT 0,
    matched_guard_rules_json TEXT NOT NULL DEFAULT '[]',
    trust_level TEXT NOT NULL DEFAULT 'normal',
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_hint TEXT,
    occurred_at TEXT NOT NULL,
    operation_id TEXT NOT NULL DEFAULT '',
    extract_status TEXT NOT NULL DEFAULT 'pending',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    deleted_at TEXT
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
    attrs_json TEXT NOT NULL DEFAULT '{}',
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    recorded_at TEXT NOT NULL,
    expired_at TEXT,
    mentioned_at TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.85,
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

CREATE TABLE IF NOT EXISTS user_profiles (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    static_facts_json TEXT NOT NULL DEFAULT '[]',
    dynamic_context_json TEXT NOT NULL DEFAULT '[]',
    rendered_md TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, space_id, subject_id)
);

CREATE TABLE IF NOT EXISTS memory_provenance (
    tenant_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    parent_memory_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (memory_id, source_id)
);
CREATE INDEX IF NOT EXISTS idx_prov_tenant_mem ON memory_provenance (tenant_id, memory_id);

CREATE TABLE IF NOT EXISTS memory_revisions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    actor_id TEXT NOT NULL DEFAULT 'system',
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rev_tenant_mem ON memory_revisions (tenant_id, memory_id, created_at);

CREATE TABLE IF NOT EXISTS memory_acl (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    resource_uri_prefix TEXT NOT NULL DEFAULT 'mem://',
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    permission TEXT NOT NULL DEFAULT 'read',
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, space_id, resource_uri_prefix, principal_id)
);
CREATE INDEX IF NOT EXISTS idx_acl_lookup
    ON memory_acl (tenant_id, space_id, principal_id, permission);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    memory_id UNINDEXED,
    tenant_id UNINDEXED,
    space_id UNINDEXED,
    fts_tokens,
    tokenize = 'unicode61'
);
