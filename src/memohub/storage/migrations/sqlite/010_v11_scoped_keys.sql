-- MemoHub v1.1-M3: Space-Scoped API Keys (SHA-256 hash only, zero plaintext persistence)

CREATE TABLE IF NOT EXISTS scoped_api_keys (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    permissions_json TEXT NOT NULL DEFAULT '["read","write"]',
    created_by TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_space
    ON scoped_api_keys (tenant_id, space_id);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_hash
    ON scoped_api_keys (tenant_id, key_hash);
CREATE INDEX IF NOT EXISTS idx_scoped_api_keys_creator
    ON scoped_api_keys (tenant_id, created_by);
