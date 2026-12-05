-- MemoHub v1.1-M3: Space-Scoped API Keys (SHA-256 hash only, PG16 FORCE RLS)
-- Total PostgreSQL tenant-isolated FORCE RLS business tables: 22.

CREATE TABLE IF NOT EXISTS scoped_api_keys (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    permissions_json JSONB NOT NULL DEFAULT '["read","write"]'::jsonb,
    created_by TEXT NOT NULL,
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_space
    ON scoped_api_keys (tenant_id, space_id);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_hash
    ON scoped_api_keys (tenant_id, key_hash);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_creator
    ON scoped_api_keys (tenant_id, created_by);

ALTER TABLE scoped_api_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE scoped_api_keys FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scoped_api_keys_tenant_isolation ON scoped_api_keys;
CREATE POLICY scoped_api_keys_tenant_isolation ON scoped_api_keys
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
