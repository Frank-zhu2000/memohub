# tenant-quotas-cost-helm Specification

## Purpose

定义 MemoHub v1.0-M3 企业级多租户实时配额硬门禁（HTTP `429` + `Retry-After`）、五类模型操作 Token 与成本细粒度台账、受鉴权保护的零依赖 Prometheus `/metrics` 端点，以及零外部 subchart 依赖的生产级 Kubernetes `charts/memohub/` Helm Chart。

## ADDED Requirements

### Requirement: 多租户四维实时配额硬门禁（HTTP 429 + Retry-After）
系统 SHALL 支持按 `tenant_id` 在 `tenant_quotas` 配置四维可选上限（`max_qps`、`monthly_token_budget`、`max_active_memories`、`max_storage_bytes`；未配置或 `null` 表示无上限）。配额超限时系统 MUST 抛出 `QuotaExceededError` 并映射 HTTP `429` 与 `Retry-After` 响应头（含 `quota_dimension`、`limit`、`current`）。启用 Redis 时 QPS 滑动窗口 MUST 走原子 Lua 脚本跨副本共享。

#### Scenario: QPS、月度 Token、记忆条数与存储字节超限时精确返回 429 与 Retry-After
- **WHEN** 租户管理员配置 `max_qps`、`monthly_token_budget`、`max_active_memories` 或 `max_storage_bytes` 上限并触发超限写/查/推理请求
- **THEN** 请求 MUST 被拦截并返回 HTTP `429`、正整数 `Retry-After` 头与对应 `quota_dimension`，未超限的其他租户请求不受影响

#### Scenario: 未配置配额的租户保持零摩擦默认放行
- **WHEN** 租户未在 `tenant_quotas` 写入记录或将某维度置为 `null`
- **THEN** 对应维度 MUST 默认不设上限且不触发 `429` 拦截

### Requirement: 五类模型操作 Token 成本台账与跨租户严格隔离
系统 SHALL 在每次 `extract`、`consolidate`、`reflect`、`embed`、`rerank` 调用后落库 `usage_ledger`（优先记录上游真实 `usage` Token，`estimated=false`；缺失时确定性估算并置 `estimated=true`，按模型单价计算 `cost_usd`）。`GET/PUT /v1/tenants/{tenant_id}/quotas` 与 `GET /v1/tenants/{tenant_id}/usage` MUST 仅允许本租户 `admin` 访问，非 `admin` 或跨租户访问 MUST 返回 HTTP `403`。

#### Scenario: 模型调用自动记账且跨租户与非管理员访问账单被 403 拒绝
- **WHEN** `tenant_a` 执行 `retain`、`flush`、`recall`、`dream` 与 `reflect` 后，分别以 `tenant_a` 管理员、`tenant_a` 普通成员及 `tenant_b` 管理员请求 `/v1/tenants/tenant_a/usage` 与 `/v1/tenants/tenant_a/quotas`
- **THEN** `tenant_a` 管理员 MUST 获取按操作类型、模型、空间与日期聚合的精确 Token 与成本汇总；普通成员与 `tenant_b` 管理员均 MUST 返回 HTTP `403`

### Requirement: 受鉴权零依赖 Prometheus /metrics 端点
系统 SHALL 提供零外部依赖的 `GET /metrics`（`text/plain; version=0.0.4`），汇总 HTTP 请求、五类模型调用次数/Token/成本、配额拒绝次数、缓存命中与擦除计数。Team 模式下 `/metrics` MUST 强制要求有效 Bearer Token 与 `admin` 角色（未鉴权返 `401`、非 `admin` 返 `403`），且指标标签 MUST 严禁包含原始 `tenant_id`、`user_id` 或 `subject_id`。

#### Scenario: /metrics 强制鉴权隔离且输出零 PII 标签的合法 Prometheus 文本
- **WHEN** 在 Team 模式分别以匿名、普通成员和 `admin` 请求 `GET /metrics`
- **THEN** 匿名 MUST 返 `401`、普通成员 MUST 返 `403`、`admin` MUST 返 `200` 且响应包含 `# HELP`/`# TYPE` 合法指标，同时不含任何 `tenant_id`/`user_id`/`subject_id` 标签值

### Requirement: 零外部 subchart 依赖的生产级 charts/memohub/ Helm Chart
仓库 SHALL 提供自包含 `charts/memohub/` Helm Chart（`apiVersion: v2`，零外部 subchart 依赖）：默认对接外置托管 PostgreSQL/Redis/S3 Secret（支持 `existingSecret`）并可选内置轻量 dev StatefulSet；包含 API Deployment/Service/HPA/PDB、可选 MCP 与 Proxy、Ingress、NetworkPolicy 与 ServiceMonitor；所有 Python 容器 MUST 启用 `PYTHONUTF8="1"` 与非 root `securityContext`，并通过 `helm lint` 与 `helm template` 校验。

#### Scenario: Helm Chart 离线结构校验与多配置 profile 渲染全部通过
- **WHEN** 对 `charts/memohub/` 运行 `tests/test_helm_chart.py`（并在具备 `helm` CLI 环境执行 `helm lint` 与默认/全开 `mcp+proxy+internal+ingress+serviceMonitor` 渲染）
- **THEN** `Chart.yaml` MUST 声明零外部依赖，全部渲染 YAML 合法且满足非 root、探针、`PYTHONUTF8=1` 与 Secret 挂载契约
