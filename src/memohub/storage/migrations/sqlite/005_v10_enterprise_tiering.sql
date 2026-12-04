CREATE TABLE IF NOT EXISTS subject_keys (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    subject_id_hash TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1,
    kms_provider TEXT NOT NULL DEFAULT 'local',
    kek_id TEXT NOT NULL DEFAULT 'master-v1',
    wrapped_dek TEXT NOT NULL,
    dek_nonce TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    destroyed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_subject_keys_lookup
    ON subject_keys (tenant_id, subject_id_hash, status);

CREATE TABLE IF NOT EXISTS cold_archive_blobs (
    source_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    object_key TEXT NOT NULL,
    archive_uri TEXT NOT NULL,
    key_id TEXT NOT NULL,
    ciphertext_sha256 TEXT NOT NULL,
    plaintext_sha256 TEXT NOT NULL,
    plaintext_bytes INTEGER NOT NULL,
    ciphertext_bytes INTEGER NOT NULL,
    archived_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cold_archive_tenant_space_subj
    ON cold_archive_blobs (tenant_id, space_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_cold_archive_tenant_subj
    ON cold_archive_blobs (tenant_id, subject_id);
