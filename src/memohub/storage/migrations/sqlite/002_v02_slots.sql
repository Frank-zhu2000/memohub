CREATE TABLE IF NOT EXISTS memory_slots (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'default',
    slot_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    value_type TEXT NOT NULL,
    schema_spec_json TEXT,
    visibility TEXT NOT NULL DEFAULT 'private',
    uri_path TEXT NOT NULL,
    source_id TEXT,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    recorded_at TEXT NOT NULL,
    expired_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT 'system'
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_slots_active
    ON memory_slots (tenant_id, space_id, subject_id, slot_key)
    WHERE status = 'active' AND valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_slots_bitemporal
    ON memory_slots (tenant_id, space_id, subject_id, slot_key, valid_from, valid_to);
CREATE INDEX IF NOT EXISTS idx_slots_space_status
    ON memory_slots (tenant_id, space_id, status);

DROP INDEX IF EXISTS uq_sources_dedup;
CREATE UNIQUE INDEX IF NOT EXISTS uq_sources_dedup
    ON memory_sources (tenant_id, space_id, subject_id, content_hash)
    WHERE external_ref IS NULL AND deleted_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sources_external_ref
    ON memory_sources (tenant_id, space_id, kind, external_ref)
    WHERE external_ref IS NOT NULL AND deleted_at IS NULL;
