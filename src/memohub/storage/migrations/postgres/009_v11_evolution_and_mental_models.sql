-- MemoHub v1.1-M2: Mental Models / Standing Topic Pages & Visibility-Bucketed Entity Aliases
-- Total PostgreSQL tenant-isolated FORCE RLS business tables: 21.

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
    source_memory_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    refreshed_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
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
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (tenant_id, space_id, visibility, owner_scope, canonical_alias)
);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup
    ON entity_aliases (tenant_id, space_id, visibility, owner_scope, canonical_alias);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_entity
    ON entity_aliases (tenant_id, space_id, entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_owner
    ON entity_aliases (tenant_id, space_id, user_id);

ALTER TABLE mental_models ENABLE ROW LEVEL SECURITY;
ALTER TABLE mental_models FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mental_models_tenant_isolation ON mental_models;
CREATE POLICY mental_models_tenant_isolation ON mental_models
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE entity_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE entity_aliases FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS entity_aliases_tenant_isolation ON entity_aliases;
CREATE POLICY entity_aliases_tenant_isolation ON entity_aliases
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
