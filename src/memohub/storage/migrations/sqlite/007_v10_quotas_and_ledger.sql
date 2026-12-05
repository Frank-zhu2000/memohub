CREATE TABLE IF NOT EXISTS tenant_quotas (
    tenant_id TEXT PRIMARY KEY,
    max_qps INTEGER,
    monthly_token_budget INTEGER,
    max_active_memories INTEGER,
    max_storage_bytes INTEGER,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    space_id TEXT NOT NULL DEFAULT '',
    operation TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    estimated INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_ledger_tenant_created
    ON usage_ledger (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_ledger_tenant_op_created
    ON usage_ledger (tenant_id, operation, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_ledger_tenant_space_created
    ON usage_ledger (tenant_id, space_id, created_at DESC);
