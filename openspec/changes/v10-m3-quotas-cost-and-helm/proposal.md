# Proposal

## Why

MemoHub `v1.0-M1/M2` 已补齐冷热分层与合规被遗忘权闭环，但在多租户企业生产运行中仍缺少三项平台化治理与交付底座：① 按租户维度执行的 QPS、月度 Token 预算、活跃记忆数与存储字节实时硬配额拦截（防单一租户打爆共享集群或账单失控）；② 覆盖 `extract`/`consolidate`/`reflect`/`embed`/`rerank` 五类模型调用的细粒度 Token/成本台账及受鉴权保护的 Prometheus `/metrics` 指标采集端点；③ 零外部 subchart 依赖的生产级 Kubernetes `charts/memohub/` Helm Chart。

## What Changes

### 纳入范围（In Scope）
- **双库 `007_v10_quotas_and_ledger.sql` 迁移（SQLite + PG `FORCE RLS`，共 16 张业务表）**：
  - 新增 `tenant_quotas`（单租户一行：`max_qps`、`monthly_token_budget`、`max_active_memories`、`max_storage_bytes`，未配置或 `NULL` 时默认无上限零摩擦）与 `usage_ledger`（记录 `extract`/`consolidate`/`reflect`/`embed`/`rerank` 五类模型调用的 `prompt_tokens`、`completion_tokens`、`total_tokens`、`cost_usd`、`estimated`、`latency_ms`、`model`、`space_id`）；PostgreSQL 强制开启 `ENABLE` + `FORCE ROW LEVEL SECURITY`（策略 `tenant_quotas_tenant_isolation`、`usage_ledger_tenant_isolation`，共 16 张表）；
  - 扩展 `StorageRepository`（58 → 63 个对称方法）：`get_tenant_quota`、`upsert_tenant_quota`、`record_usage_entry`、`query_usage_summary`、`get_tenant_resource_usage`；
- **租户配额门禁、成本计量引擎与 Prometheus `/metrics`（`src/memohub/core/{quota_cost,metrics}.py`）**：
  - 新增领域异常 `QuotaExceededError`（携带 `dimension`、`limit`、`current`、`retry_after_s`，REST 统一映射为 HTTP `429 Too Many Requests` + `Retry-After` 响应头）；
  - QPS 滑动窗口（启用 Redis 时走原子 Lua 滑动窗口跨副本共享计数，未启用时走进程内 `deque` 滑动窗口）、月度 UTC 日历月 Token 预算、活跃记忆条数上限与存储字节上限实时硬门禁；
  - 在 `ModelRouter` 与 `RerankClient` 通过 `ContextVar` 无侵入采集上游真实 `usage` Token（缺省时确定性估算并标记 `estimated=True`），结合可配置单价表落账 `usage_ledger`；
  - 实现零外置依赖 `MetricsRegistry` 与受鉴权保护的 `GET /metrics`（Prometheus 0.0.4 文本格式，Team 模式强制 Bearer 鉴权 + `admin` 角色，且绝不暴露原始 `tenant_id`/`user_id`/`subject_id` 高基数或跨租户标签）；
- **租户配额/账单 REST API 与 OpenAPI 同步**：
  - 新增 `GET /v1/tenants/{tenant_id}/quotas`、`PUT /v1/tenants/{tenant_id}/quotas`、`GET /v1/tenants/{tenant_id}/usage`（严格校验 `ctx.tenant_id == tenant_id` 且 `"admin" in ctx.roles`，否则返 `403` + PG `FORCE RLS` 双保险）以及 `GET /metrics`，同步 `docs/openapi.json`；
- **零外部 subchart 依赖的生产级 `charts/memohub/` Helm Chart**：
  - 交付完整 `charts/memohub/`（`Chart.yaml`、`values.yaml`、API Deployment/Service/HPA/PDB、可选 MCP/Proxy Deployment/Service、默认外置托管 PG/Redis/S3 Secret 与可选内置 dev StatefulSet、Ingress、NetworkPolicy、ServiceMonitor 与 `NOTES.txt`）；
  - 新增 `tests/test_helm_chart.py`（离线 YAML/模板结构契约 + 真实 `helm lint`/`helm template` 验证）并在 `.github/workflows/ci.yml` 增加 `helm lint` + `helm template` CI 门禁。

### 明确排除（Non-Goals / Out of Scope）
- 不实现 `/console` Web 治理控制台前端页面与 128 题 `Q1–Q16` 扩容基准（归属 `v10-m4-web-console-and-release`）；
- 不在 Helm Chart 中引入 Bitnami 远程 subchart 依赖；不在 `/metrics` 中暴露明文租户或主体 PII 标签。

## Capabilities

### New Capabilities
- `tenant-quotas-cost-helm`: 租户多维实时硬配额拦截（HTTP `429` + `Retry-After`）、五类模型操作 Token/成本台账、受鉴权零依赖 `/metrics` Prometheus 端点以及零外部 subchart 生产级 `charts/memohub/` Helm Chart。

### Modified Capabilities
- `dual-storage-acl`: 顺序迁移扩展至 `007_v10_quotas_and_ledger.sql`（PG 共 16 张 `FORCE RLS` 业务表）并新增双库对称配额/账本查询契约方法。
- `thin-shells-api-mcp`: 新增租户配额与成本账单 REST 端点（`governance` 标签）、受鉴权 `/metrics` 端点、HTTP `429` 响应声明并保持 `docs/openapi.json` 字节级同步。

## Impact

- **配置、异常与模型**：`src/memohub/config.py`、`.env.example`、`src/memohub/exceptions.py`、`src/memohub/models.py`。
- **存储与内核**：`src/memohub/storage/migrations/{sqlite,postgres}/007_v10_quotas_and_ledger.sql`、`src/memohub/storage/{base,sqlite_repo,postgres_repo}.py`、`src/memohub/core/{quota_cost,metrics,cache_lock,llm_router,rerank_client,buffer_worker,dream_worker,engine}.py`。
- **路由、部署与 CI**：`src/memohub/api/app.py`、`docs/openapi.json`、`charts/memohub/**`、`.github/workflows/ci.yml`。
- **测试门禁**：新增 `tests/test_v10_quotas_and_cost.py`、`tests/test_helm_chart.py`，扩展 `tests/storage_contract.py`、`tests/test_postgres_repo.py`、`tests/test_openapi_and_docker.py`。
