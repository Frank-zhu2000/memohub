-- MemoHub v1.2-M2: External Sync Connectors & Incremental Sync Cursors (Symmetric SQLite)

CREATE TABLE IF NOT EXISTS sync_connectors (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL DEFAULT 'mem://connectors/',
    credential_ref TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    last_sync_at TEXT,
    last_error TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, space_id, kind, name)
);

CREATE INDEX IF NOT EXISTS idx_sync_connectors_tenant_space
    ON sync_connectors (tenant_id, space_id, kind, created_at);
CREATE INDEX IF NOT EXISTS idx_sync_connectors_tenant_space_subj
    ON sync_connectors (tenant_id, space_id, subject_id);

CREATE TABLE IF NOT EXISTS sync_cursors (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    external_etag TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    resource_id TEXT,
    attachment_id TEXT,
    source_id TEXT,
    uri_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    last_synced_at TEXT NOT NULL,
    tombstoned_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (tenant_id, connector_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_sync_cursors_connector_status
    ON sync_cursors (tenant_id, connector_id, status, last_synced_at);
CREATE INDEX IF NOT EXISTS idx_sync_cursors_tenant_space_subj
    ON sync_cursors (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_sync_cursors_tenant_source
    ON sync_cursors (tenant_id, source_id);
