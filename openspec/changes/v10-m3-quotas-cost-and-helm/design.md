# Design: v10-m3-quotas-cost-and-helm

## Context

`v1.0-M1` 与 `v1.0-M2` 已完成 14 表双模存储、Redis 热缓存/分布式锁、S3 密文冷归档及被遗忘权签名证明。`v1.0-M3` 落地企业级资源治理与云原生交付底座：多租户四维实时配额拦截（HTTP `429` + `Retry-After`）、五类模型操作 Token/成本账本、受鉴权保护的零依赖 Prometheus `/metrics` 以及零外部 subchart 依赖的生产级 `charts/memohub/` Helm Chart。

## Goals / Non-Goals

- **Goals**:
  - 双库对称迁移 `007_v10_quotas_and_ledger.sql`（`tenant_quotas`、`usage_ledger`，PG 共 **16** 张 `FORCE RLS` 业务表）；
  - 无侵入采集 `ModelRouter` 与 `RerankClient` 真实 `usage`（缺失时确定性估算并置 `estimated=True`），落库 `usage_ledger` 并提供多维汇总；
  - 实时四维配额门禁（QPS 滑动窗口支持进程内 `deque` 与 Redis 原子 Lua 脚本、UTC 日历月 Token 预算、活跃记忆数与存储字节数），超限返 HTTP `429` + `Retry-After`；
  - 零外部依赖、零 PII 标签且受鉴权保护的 `/metrics`；
  - 零外部 subchart 依赖的 `charts/memohub/` Helm Chart 及离线 + CI `helm lint`/`helm template` 校验。
- **Non-Goals**:
  - 不在 M3 实现 Web 治理台前端页面（M4）；
  - 不引入 `prometheus-client` 或 Bitnami 远程 Helm subchart 依赖。

## Decisions

### 1. 双库对称 Schema（`007_v10_quotas_and_ledger.sql`）

- **`tenant_quotas`**：`tenant_id TEXT PRIMARY KEY`、`max_qps INTEGER`（可空）、`monthly_token_budget BIGINT/INTEGER`（可空）、`max_active_memories INTEGER`（可空）、`max_storage_bytes BIGINT/INTEGER`（可空）、`updated_by TEXT NOT NULL DEFAULT ''`、`updated_at`（`TEXT`/`TIMESTAMPTZ`）。
- **`usage_ledger`**：`id TEXT PRIMARY KEY`、`tenant_id TEXT NOT NULL`、`space_id TEXT NOT NULL DEFAULT ''`、`operation TEXT NOT NULL`（`extract`/`consolidate`/`reflect`/`embed`/`rerank`）、`model TEXT NOT NULL DEFAULT ''`、`prompt_tokens INTEGER NOT NULL DEFAULT 0`、`completion_tokens INTEGER NOT NULL DEFAULT 0`、`total_tokens INTEGER NOT NULL DEFAULT 0`、`cost_usd DOUBLE PRECISION/REAL NOT NULL DEFAULT 0.0`、`estimated INTEGER/BOOLEAN NOT NULL DEFAULT 0/FALSE`、`latency_ms DOUBLE PRECISION/REAL NOT NULL DEFAULT 0.0`、`created_at`（`TEXT`/`TIMESTAMPTZ`）。
- **零主体 PII 设计**：`usage_ledger` 不存 `subject_id` 或 `user_id`（仅租户/空间/操作/模型级成本计量），因此天然免于 GDPR 主体 PII 残留并保持财务账单不可变。
- PostgreSQL 强制开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`（策略 `tenant_quotas_tenant_isolation`、`usage_ledger_tenant_isolation`），注册至 `PostgresRepository._TENANT_TABLES`（16 表）。

### 2. 无侵入 Token 采集与可配置模型单价表（`src/memohub/core/quota_cost.py`）

- 在 `quota_cost.py` 提供 `ContextVar` 回调槽 `capture_model_usage()`：
  - `ModelRouter`（`embed`/`extract_facts_and_profile`/`consolidate`/`reflect`）与 `RerankClient.rerank` 在解析上游响应 JSON 后，若存在合法整数 `usage.prompt_tokens` / `usage.completion_tokens` / `usage.total_tokens`（或 rerank `meta.billed_units`），调用 `emit_captured_usage(prompt_tokens=..., completion_tokens=..., model=..., estimated=False)`；
  - 若调用方使用测试 `FakeRouter` 或上游未返回 `usage`，外层记录器按字符确定性估算（`max(1, len(text) // 4)`）并标记 `estimated=True`；
  - 成本核算：内置常见模型默认单价表（USD / 1M tokens：`deepseek-chat`、`qwen-*`、`gpt-4o-mini`、`BAAI/bge-m3`、`BAAI/bge-reranker-v2-m3` 等 + 通用默认单价），并支持通过 `MEMOHUB_MODEL_PRICING_JSON` 覆盖（格式校验非法时抛 `ConfigurationError`）。

### 3. 四维配额门禁与 Redis 原子 Lua QPS 限流器

- **QPS 滑动窗口**：
  - `HotCacheBackend`（或独立 `QpsRateLimiter` 复用 Redis 客户端）：
    - 进程内模式：按 `tenant_id` 维护 `collections.deque[float]` 记录近 1.0 秒时间戳，超限返回 `(allowed=False, current, retry_after_s=1)`；
    - Redis 模式：使用原子 Lua 滑动窗口（`ZREMRANGEBYSCORE` + `ZCARD` + 条件 `ZADD` + `PEXPIRE`）在 key `mh:v1:rl:qps:{quote(tenant_id, safe='')}` 上保证多副本精确限流。
- **月度 Token 预算、活跃记忆数与存储字节数**：
  - 从 `tenant_quotas` 读取配置（可在热缓存短 TTL 缓存 5s，且 `upsert_tenant_quota` 时主动按租户失效！）；
  - 若无配额或对应维度为 `None`，跳过对应查询，保证未配置配额场景零额外 DB 开销；
  - 超限统一抛 `QuotaExceededError(dimension=..., limit=..., current=..., retry_after_s=...)`，FastAPI 映射 HTTP `429` + `Retry-After` 头并计入 `MetricsRegistry.inc_quota_rejection(dimension)`。
- **鉴权与跨租户防护**：`GET/PUT /v1/tenants/{tenant_id}/quotas` 与 `GET /v1/tenants/{tenant_id}/usage` 先检查 `ctx.tenant_id == tenant_id and "admin" in ctx.roles`（不满足抛 `PermissionError` -> HTTP `403`），再走带 `set_config('app.tenant_id', ...)` 的 SQL 查询。

### 4. 受鉴权零依赖 `/metrics` 与零 subchart `charts/memohub/`

- `MetricsRegistry` 仅维护无 PII、低基数标签计数器（`method`, `status_class`, `operation`, `kind`, `dimension`, `result`, `status`），输出标准 Prometheus 文本格式 `text/plain; version=0.0.4; charset=utf-8`。
- `GET /metrics` 在 `mode="team"` 下依赖 `ContextDep`（`401`）且要求 `"admin" in ctx.roles`（`403`）；在 `mode="personal"` 下对本机 `owner` 放行。
- `charts/memohub/` 零外部 `dependencies`，所有模板经 `helm lint` + `helm template` 多组合渲染校验并纳入 GitHub Actions CI。
