# Tasks: v10-m3-quotas-cost-and-helm

## 1. 配置、异常、领域模型与双库 007 迁移契约（TDD）

- [x] 1.1 在 `src/memohub/config.py`、`.env.example`、`src/memohub/exceptions.py` 与 `src/memohub/models.py` 新增 `model_pricing_json`、`QuotaExceededError`、`UsageOperation`、`TenantQuotaRecord`、`TenantQuotaUpdateRequest`、`UsageLedgerEntry`、`UsageBreakdownItem`、`TenantResourceUsage` 与 `TenantUsageSummaryResponse`。
- [x] 1.2 先在 `tests/storage_contract.py` 与 `tests/test_postgres_repo.py` 编写失败测试（覆盖 `007_v10_quotas_and_ledger.sql` 共 16 张 PG `FORCE RLS` 表、`tenant_quotas` CRUD、`usage_ledger` 写入与多维汇总、`get_tenant_resource_usage` 及跨租户严格零泄露），再实现双库迁移与 `base.py`/`sqlite_repo.py`/`postgres_repo.py` 对称方法（63 个抽象方法）。

## 2. 配额/成本核心引擎、Prometheus `/metrics` 与无侵入 Token 采集（TDD）

- [x] 2.1 先编写 `tests/test_quota_cost_metrics.py` 单元测试，再实现 `src/memohub/core/quota_cost.py`（`ContextVar` Token 捕获、单价核算、进程内 + Redis 原子 Lua QPS 滑动窗口）与 `src/memohub/core/metrics.py`（零依赖、零 PII 标签 Prometheus 文本渲染器），并在 `src/memohub/core/cache_lock.py` 扩展租户配额缓存/QPS 原子限流接口。
- [ ] 2.2 在 `src/memohub/core/{llm_router,rerank_client}.py` 接入上游 `usage` Token 无侵入发射，在 `src/memohub/core/{buffer_worker,dream_worker,engine}.py` 与 `src/memohub/api/app.py` 接线四维配额 `429` + `Retry-After` 门禁、五类模型操作自动记账、`GET/PUT /v1/tenants/{tenant_id}/quotas`、`GET /v1/tenants/{tenant_id}/usage` 与受鉴权 `GET /metrics`，导出同步 `docs/openapi.json` 并完成 `tests/test_v10_quotas_and_cost.py` 端到端测试。

## 3. 零外部 subchart 生产级 `charts/memohub/` Helm Chart 与全链路验证（TDD）

- [x] 3.1 创建完整自包含 `charts/memohub/`（`Chart.yaml`、`values.yaml`、API/MCP/Proxy/HPA/PDB/Ingress/NetworkPolicy/ServiceMonitor/可选内置 PG & Redis StatefulSet/Secret/ConfigMap/`NOTES.txt`），编写 `tests/test_helm_chart.py` 离线 + `helm lint`/`helm template` 校验，并在 `.github/workflows/ci.yml` 增加 Helm Chart lint & template 校验步骤。
- [ ] 3.2 运行全量本地门禁（`openspec validate --all --strict`、`ruff`、`pytest -v -W error`、`memohub eval` 96/64/40）及 `memohub-cloud` 真机 PostgreSQL 16 16 表 `FORCE RLS` + Redis 7 Lua QPS 限流 + Helm Chart 渲染验证，经独立审查 Worker 审校清零后提交 PR。
