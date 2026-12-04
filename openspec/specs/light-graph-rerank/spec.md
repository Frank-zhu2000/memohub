# light-graph-rerank Specification

## Purpose
定义 MemoHub v0.3-M1 关系型 1–2 跳实体与因果轻图（`entities` & `memory_links`）以及可选云端 Rerank 精排能力，在不引入外部图数据库的前提下提升多跳关联与高精度召回质量，同时严格守住可见性桶隔离、每跳 SQL ACL/`as_of` 下推与 11 表擦除零残留红线。

## Requirements

### Requirement: 可见性桶隔离的关系型实体与记忆轻图
系统 SHALL 在 SQLite 与 PostgreSQL 关系库内提供 `entities` 与 `memory_links` 表（严禁引入 Neo4j / FalkorDB）。`entities` MUST 按 `(tenant_id, space_id, visibility, owner_scope, canonical_name)` 隔离分区（`private` 绑定 `user_id`、`agent` 绑定 `agent_id`、`restricted` 绑定 URI 桶前缀、`team` 绑定共享桶），确保仅由私有记忆产生的实体名绝不泄露给空间 `owner`、`admin` 或其他成员；`memory_links` 支持 `entity_cooccurrence`、`causal`、`supersedes` 与 `related` 四类有向/关联边。

#### Scenario: 私有记忆抽取的实体名对 admin 与同空间其他成员完全不可见
- **WHEN** 成员 Alice 在团队空间写入包含实体 `ProjectAuroraSecret` 的 `visibility="private"` 记忆并完成批抽，随后同租户 `admin` 与同空间 Bob 查询该空间的轻图与召回接口
- **THEN** Alice 查询轻图 MUST 可见 `ProjectAuroraSecret` 节点，而 `admin` 与 Bob 的轻图查询与召回结果 MUST 返回零条含 `ProjectAuroraSecret` 的实体或边

#### Scenario: 批抽与冲突失效自动维护实体共现、因果与演进边
- **WHEN** 用户写入两条涉及同一实体的事实以及一条声明因果关系或取代旧事实的新事实并完成批抽
- **THEN** 系统 MUST 在 `entities` 中幂等写入规范化实体并在 `memory_links` 中建立对应的 `entity_cooccurrence`、`causal` 或 `supersedes` 链接

### Requirement: 每跳 SQL 下推 ACL 与 as_of 的 1–2 跳轻图扩展召回
当 `RecallRequest.graph_hops` 设为 `1` 或 `2`（默认 `0` 保持兼容，非法值如 `<0` 或 `>2` 返回 HTTP `422`）时，`MemoHubEngine.recall()` MUST 从 RRF 种子记忆出发在 SQL 层执行 1–2 跳邻居扩展，每一跳的源节点与目标节点均 MUST 同时满足四档 SQL 下推 ACL、`RecallFilters` 与双时间轴 `as_of` 过滤，再通过本地 RRF + 图跳衰减融合并装填 `budget_tokens`，在 `RecallResponse` 返回 `graph_expanded_count`。

#### Scenario: 1-2 跳轻图扩展召回关联邻居并严格阻断越权或过期跳点
- **WHEN** 记忆 M1 通过轻图连接授权团队记忆 M2，同时空间内存在连接到 Alice 私有记忆 M_priv 与已失效旧记忆 M_old 的边，Bob 以 `graph_hops=2` 查询命中 M1
- **THEN** 召回结果 MUST 通过轻图扩展带回 M2 且 `graph_expanded_count >= 1`，同时 MUST 零返回 M_priv 与默认查询下的 M_old；当指定历史 `as_of` 早于 M_old 失效时刻时 MUST 仅在历史视图中允许命中授权的 M_old

### Requirement: 可选云端 Rerank 精排与快速失败守卫
系统 SHALL 提供可选云端 Rerank 精排配置（`MEMOHUB_ENABLE_RERANK` 默认 `false`、`MEMOHUB_RERANK_BASE_URL`、`MEMOHUB_RERANK_API_KEY`、`MEMOHUB_RERANK_MODEL`、`MEMOHUB_RERANK_TIMEOUT_S`）。启用 Rerank 时若缺少 API Key、Model 或合法 Base URL，MUST 立即抛出 `ConfigurationError`（REST 映射 `503`），严禁静默降级；超时或传输瞬断时按既有召回语义降级返回 `degraded=True` 且错误日志严禁回显明文 Key；`memohub doctor --json` 仅输出脱敏布尔字段。

#### Scenario: 开启 Rerank 但缺少凭据时快速失败且配置完整时完成精排
- **WHEN** 设置 `MEMOHUB_ENABLE_RERANK=true` 且缺少 `MEMOHUB_RERANK_API_KEY` 时调用 `recall()`；另一用例配置完整 Rerank 参数并通过 MockTransport 返回重排分数
- **THEN** 缺 Key 用例 MUST 抛出 `ConfigurationError`（HTTP `503`）；完整配置用例 MUST 按 Rerank 分数重排召回结果并标记 `reranked=True`，超时时降级返回 `degraded=True` 且不泄露 Key

### Requirement: 授权隔离的轻图只读查询接口
系统 SHALL 提供 `GET /v1/spaces/{space_id}/graph`（支持 `entity`、`memory_id`、`hops`、`as_of`、`limit` 参数），在 SQL 层施加租户隔离、四档 ACL 与 `as_of` 过滤后返回授权可见的 `entities`、`links` 与精简关联节点列表；`hops` 越界返回 HTTP `422`。

#### Scenario: 按实体或记忆节点查询授权子图且拒绝非法跳数
- **WHEN** 授权成员分别调用 `GET /v1/spaces/team:eng/graph?entity=MemoHub&hops=2` 与 `hops=5`
- **THEN** `hops=2` MUST 返回 HTTP `200` 及仅含调用者已授权实体与边的子图；`hops=5` MUST 返回 HTTP `422`
