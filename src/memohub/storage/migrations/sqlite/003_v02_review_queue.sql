CREATE TABLE IF NOT EXISTS review_queue (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    visibility TEXT NOT NULL DEFAULT 'team',
    uri_path TEXT NOT NULL DEFAULT '',
    target_key TEXT NOT NULL DEFAULT '',
    expected_version INTEGER,
    payload_json TEXT NOT NULL DEFAULT '{}',
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    submitted_by TEXT NOT NULL,
    submitted_agent_id TEXT NOT NULL DEFAULT 'default',
    decided_by TEXT,
    decision_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    retracted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_queue_space_status
    ON review_queue (tenant_id, space_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_queue_subject
    ON review_queue (tenant_id, space_id, subject_id, status);
CREATE INDEX IF NOT EXISTS idx_review_queue_submitter
    ON review_queue (tenant_id, space_id, submitted_by, status);
