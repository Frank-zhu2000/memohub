# Proposal

## Why

MemoHub v0.2.0 已实现基于向量 + 中文 BM25 RRF 的单跳检索，但在多跳实体关联与因果链追踪场景下（例如「项目 A → 迁移至框架 B → 踩坑规范 C」或「订单异常 → 关联工单 → 对应决策」），纯单跳语义检索容易漏掉与直接命中事实强关联的 1–2 跳邻居记忆；同时在高精度召回场景下缺少可选的 Rerank 精排层。

我们需要在不引入任何外部图数据库（严守不引 Neo4j / FalkorDB 红线）的前提下，在现有 SQLite + PostgreSQL（FORCE RLS）同核双模存储之上构建**关系型 1–2 跳实体/因果轻图（`entities` & `memory_links`）**与**可选云端 Rerank 精排**，并保证跨租户、四档 ACL 与 `as_of` 双时间轴零越权以及 11 表擦除零残留。

## What Changes

### 纳入范围（In Scope）
- **双库 `004_v03_light_graph.sql` 迁移（SQLite + PG `FORCE RLS`）**：新增 `entities` 与 `memory_links` 两张关系表及双库对称索引；PostgreSQL 开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`（策略名 `entities_tenant_isolation`、`memory_links_tenant_isolation`）；
- **可见性桶隔离的实体与边落库**：
  - `entities` 按 `(tenant_id, space_id, visibility, owner_scope, canonical_name)` 分区，确保仅由 Alice 私有记忆产生的实体名绝不泄露给 `admin` 或其他成员；
  - `memory_links` 记录记忆间实体共现/因果/演进关系（`link_type`: `entity_cooccurrence` / `causal` / `supersedes` / `related`），并在 `BufferWorker` 批抽与冲突失效时自动构建；
  - 扩展 `cascade_erase_subject` 覆盖含 `entities`、`memory_links` 在内的全部 **11 张表**零残留；
- **每跳 SQL 下推 ACL + `as_of` 的 1–2 跳轻图扩展召回**：
  - `RecallRequest` 新增可选参数 `graph_hops: int = 0`（支持 `0 | 1 | 2`，默认 `0` 保持既有行为兼容）、`enable_rerank: bool | None = None`；
  - 当 `graph_hops in {1, 2}` 时，从 RRF 种子记忆出发在 SQL 层按每跳四档 ACL + `as_of` 过滤扩展 1–2 跳邻居，并将图分融入排序（`RecallResponse` 附带 `graph_expanded_count` 与 `reranked` 元数据）；
- **可选云端 Rerank 精排（默认关闭、开启时快速失败）**：
  - 新增 `MEMOHUB_ENABLE_RERANK`（默认 `false`）、`MEMOHUB_RERANK_BASE_URL`、`MEMOHUB_RERANK_API_KEY`、`MEMOHUB_RERANK_MODEL`、`MEMOHUB_RERANK_TIMEOUT_S`；
  - 开启时缺少 Key/Model/BaseURL MUST 抛 `ConfigurationError` 快速失败（严禁静默降级）；超时或网络瞬断时按既有召回降级语义返回 `degraded=True`；`memohub doctor --json` 仅输出脱敏布尔状态；
- **轻图只读查询 REST 端点与 OpenAPI 快照同步**：
  - 新增 `GET /v1/spaces/{space_id}/graph`（支持 `entity`、`memory_id`、`hops`、`as_of`、`limit` 查询，严格四档 ACL 过滤返回 `entities` + `links` + 授权节点摘要），同步更新 `docs/openapi.json`。

### 明确排除（Non-Goals / Out of Scope）
- 严禁引入 Neo4j、FalkorDB 或任何外置图数据库；
- 不实现 v0.3-M2（同桶归纳 `L2_observation` / 夜间 Dream / `FOR SHARE`）、v0.3-M3（`Reflect` 问答）、v0.3-M4（`refs/*.md` 工具日志卸载 / Mermaid 画布 / 96 题 Q1–Q12 / `v0.3.0` 发版）；
- 不实现任何 v1.0 能力（Redis、对象存储归档、删除证明报告、KMS 毁钥、Web 控制台、Helm）。

## Capabilities

### New Capabilities
- `light-graph-rerank`: 关系型双模实体与记忆轻图（`entities` & `memory_links`）、同可见性桶隔离、每跳 SQL 下推 ACL + `as_of` 1–2 跳扩展召回、可选云端 Rerank 精排与轻图查询端点。

### Modified Capabilities
- `dual-storage-acl`: 扩展顺序迁移至 `004_v03_light_graph.sql`（PG `FORCE RLS`）、新增轻图存储契约方法，并将 `cascade_erase_subject` 零残留范围扩展至全部 11 张表。
- `memory-lifecycle-bitemporal`: 批抽抽取轻量实体与因果/演进链接，在写 L1 事实与冲突失效时同步维护可见性隔离的 `entities` 与 `memory_links`。
- `recall-profile-uri`: 扩展 `RecallRequest`/`RecallResponse` 支持 `graph_hops`（0/1/2）轻图扩展与可选 Rerank 精排，保持预算装填与降级契约。
- `thin-shells-api-mcp`: 新增 `graph` OpenAPI 标签与 `GET /v1/spaces/{space_id}/graph` 端点并同步 `docs/openapi.json`。

## Impact

- **存储与模型**：`src/memohub/models.py`、`src/memohub/storage/base.py`、`src/memohub/storage/migrations/{sqlite,postgres}/004_v03_light_graph.sql`、`src/memohub/storage/{sqlite_repo,postgres_repo}.py`。
- **核心与路由**：`src/memohub/config.py`、`src/memohub/core/{llm_router,buffer_worker,engine}.py`、`src/memohub/api/app.py`、`src/memohub/cli.py`、`.env.example`、`docs/openapi.json`。
- **测试门禁**：新增 `tests/test_v03_light_graph_rerank.py`，扩展 `tests/storage_contract.py`、`tests/test_postgres_repo.py`、`tests/test_openapi_and_docker.py`。
