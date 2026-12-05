-- MemoHub v1.1-M2: Mental Models / Standing Topic Pages & Visibility-Bucketed Entity Aliases
-- Total SQLite core/business tables: 21 (including mental_models and entity_aliases).

CREATE TABLE IF NOT EXISTS mental_models (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    topic_query TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    owner_scope TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT 'default',
    uri_path TEXT NOT NULL DEFAULT 'mem://',
    summary_md TEXT NOT NULL DEFAULT '',
    source_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_count INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    refreshed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, space_id, visibility, owner_scope, slug)
);
CREATE INDEX IF NOT EXISTS idx_mental_models_space
    ON mental_models (tenant_id, space_id, slug);
CREATE INDEX IF NOT EXISTS idx_mental_models_owner
    ON mental_models (tenant_id, space_id, user_id);

CREATE TABLE IF NOT EXISTS entity_aliases (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    owner_scope TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT 'default',
    uri_path TEXT NOT NULL DEFAULT 'mem://',
    entity_id TEXT NOT NULL,
    alias_name TEXT NOT NULL,
    canonical_alias TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, space_id, visibility, owner_scope, canonical_alias)
);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup
    ON entity_aliases (tenant_id, space_id, visibility, owner_scope, canonical_alias);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_entity
    ON entity_aliases (tenant_id, space_id, entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_owner
    ON entity_aliases (tenant_id, space_id, user_id);
