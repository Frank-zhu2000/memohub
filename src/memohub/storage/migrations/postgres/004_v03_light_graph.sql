CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    owner_scope TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT 'default',
    uri_path TEXT NOT NULL DEFAULT 'mem://',
    name TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'concept',
    mention_count INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE (tenant_id, space_id, visibility, owner_scope, canonical_name)
);
CREATE INDEX IF NOT EXISTS idx_entities_lookup
    ON entities (tenant_id, space_id, canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_owner
    ON entities (tenant_id, space_id, user_id);

CREATE TABLE IF NOT EXISTS memory_links (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    from_memory_id TEXT NOT NULL,
    to_memory_id TEXT NOT NULL,
    link_type TEXT NOT NULL,
    entity_id TEXT NOT NULL DEFAULT '',
    weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_links_from
    ON memory_links (tenant_id, space_id, from_memory_id);
CREATE INDEX IF NOT EXISTS idx_links_to
    ON memory_links (tenant_id, space_id, to_memory_id);
CREATE INDEX IF NOT EXISTS idx_links_entity
    ON memory_links (tenant_id, space_id, entity_id);

ALTER TABLE entities ENABLE ROW LEVEL SECURITY;
ALTER TABLE entities FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS entities_tenant_isolation ON entities;
CREATE POLICY entities_tenant_isolation ON entities
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE memory_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_links FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_links_tenant_isolation ON memory_links;
CREATE POLICY memory_links_tenant_isolation ON memory_links
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
