CREATE TABLE IF NOT EXISTS erasure_requests (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL DEFAULT '',
    subject_id_hash TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    erased_counts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    post_scan_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    destroyed_key_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    certificate_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    certificate_sha256 TEXT NOT NULL,
    signature_algorithm TEXT NOT NULL DEFAULT 'hmac-sha256',
    signing_key_id TEXT NOT NULL DEFAULT 'erasure-hmac-v1',
    signature TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_erasure_requests_tenant_created
    ON erasure_requests (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_erasure_requests_tenant_subj_hash
    ON erasure_requests (tenant_id, subject_id_hash);

ALTER TABLE erasure_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE erasure_requests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS erasure_requests_tenant_isolation ON erasure_requests;
CREATE POLICY erasure_requests_tenant_isolation ON erasure_requests
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
