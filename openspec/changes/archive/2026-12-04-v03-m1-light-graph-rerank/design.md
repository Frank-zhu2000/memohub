# Design

## Context

MemoHub v0.2.0 已完成 9 表双模存储、结构化槽位、审批队列、LLM Proxy、多端薄壳与 64 题评测。v0.3-M1 在不引入外部图数据库的前提下，于现有 SQLite + PostgreSQL（`FORCE RLS`）双库中新增关系型实体/因果轻图（`entities` & `memory_links`）与可选云端 Rerank 精排，同时维持跨租户零泄露、四档 ACL 零越权与全表擦除零残留。

## Goals / Non-Goals

**Goals:**
- 双库对称 `004_v03_light_graph.sql` 迁移（SQLite + PG 16 `ENABLE`/`FORCE ROW LEVEL SECURITY`），新增 `entities` 与 `memory_links` 两张表；
- 实体严格按可见性桶 `(tenant_id, space_id, visibility, owner_scope, canonical_name)` 分区，杜绝私有实体名对 `admin`/他人的存在性泄露；
- 1–2 跳轻图扩展召回在 SQL 层每跳同步施加四档 ACL + `RecallFilters` + 双时间轴 `as_of` 过滤，融合 RRF + 图跳衰减分数；
- 提供默认关闭、开启时快速失败（`ConfigurationError`）的可选云端 Rerank 精排客户端 `src/memohub/core/rerank_client.py`；
- 扩展 `cascade_erase_subject` 彻底清理全部 11 张表（含关联 `memory_links` 与无存活边/归属主体孤立 `entities`）零残留；
- 暴露 `GET /v1/spaces/{space_id}/graph` 并同步 `docs/openapi.json`，薄壳 AST 边界零破坏。

**Non-Goals:**
- 不引入 Neo4j / FalkorDB 或任何外置图引擎；
- 不实现超过 2 跳的任意深图遍历（避免图爆炸与延迟失控）；
- 不实现 v0.3-M2（Dream/`L2_observation`）、v0.3-M3（`Reflect`）、v0.3-M4（`refs/*.md`/Mermaid/96 题）或 v1.0 特性。

## Decisions

### 1. 双库 DDL 对称性与 PG `FORCE RLS`（`004_v03_light_graph.sql`）
- **`entities` 表**（SQLite & PostgreSQL 字段完全对齐）：
  - `id TEXT PRIMARY KEY`
  - `tenant_id TEXT NOT NULL`
  - `space_id TEXT NOT NULL`
  - `visibility TEXT NOT NULL DEFAULT 'private'`
  - `owner_scope TEXT NOT NULL DEFAULT ''` — 可见性桶隔离键：
    - `private` → `user:{user_id}`
    - `agent` → `agent:{agent_id}`
    - `restricted` → `uri:{normalized_uri_prefix}`（取记忆所属 URI 目录前缀，如 `mem://team/eng/finance`，确保不同受限目录的实体互不串桶）
    - `team` → `team`
  - `user_id TEXT NOT NULL DEFAULT ''`（创建者/归属主体，用于 `private` 权限与擦除归属）
  - `agent_id TEXT NOT NULL DEFAULT 'default'`
  - `uri_path TEXT NOT NULL DEFAULT 'mem://'`（用于 `restricted` SQL ACL 前缀校验）
  - `name TEXT NOT NULL`（展示名，经 `WriteGuard` 净化）
  - `canonical_name TEXT NOT NULL`（规范化小写去噪名）
  - `entity_type TEXT NOT NULL DEFAULT 'concept'`（如 `person`/`project`/`service`/`tool`/`concept`）
  - `mention_count INTEGER NOT NULL DEFAULT 1`
  - `created_at` / `updated_at`（SQLite `TEXT`，PG `TIMESTAMPTZ`）
  - 唯一约束：`UNIQUE (tenant_id, space_id, visibility, owner_scope, canonical_name)`
  - 索引：`idx_entities_lookup (tenant_id, space_id, canonical_name)`、`idx_entities_owner (tenant_id, space_id, user_id)`
- **`memory_links` 表**：
  - `id TEXT PRIMARY KEY`
  - `tenant_id TEXT NOT NULL`
  - `space_id TEXT NOT NULL`
  - `from_memory_id TEXT NOT NULL`
  - `to_memory_id TEXT NOT NULL`
  - `link_type TEXT NOT NULL`（`entity_cooccurrence` / `causal` / `supersedes` / `related`）
  - `entity_id TEXT`（实体共现边指向同桶 `entities.id`，纯因果/取代边可为空）
  - `weight DOUBLE PRECISION/REAL NOT NULL DEFAULT 1.0`
  - `created_at`（SQLite `TEXT`，PG `TIMESTAMPTZ`）
  - 唯一约束：`UNIQUE (tenant_id, space_id, from_memory_id, to_memory_id, link_type, COALESCE(entity_id, ''))`（SQLite/PG 统一用 `entity_id TEXT NOT NULL DEFAULT ''` 避免 NULL 在 UNIQUE 索引中不冲突的双库差异！**关键工程裁定**：`entity_id` 非空默认 `''` 确保双库 `UNIQUE` 幂等行为 100% 一致）
  - 索引：`idx_links_from (tenant_id, space_id, from_memory_id)`、`idx_links_to (tenant_id, space_id, to_memory_id)`、`idx_links_entity (tenant_id, space_id, entity_id)`
- **PostgreSQL 行级安全**：两张表均执行 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`，创建策略 `entities_tenant_isolation` 与 `memory_links_tenant_isolation`（遵循 `tests/test_postgres_repo.py` 既有策略命名契约 `CREATE POLICY {table}_tenant_isolation ON {table}`！），并同步将 `"entities"`, `"memory_links"` 加入 `test_postgres_repo.py` 的 `_TENANT_TABLES` 校验清单。

### 2. 事务、并发控制与 11 表零残留擦除
- **轻图写入幂等与并发安全**：
  - `upsert_entity` 使用 `ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_name) DO UPDATE SET mention_count = mention_count + 1, updated_at = ... RETURNING *`（双库原子幂等，无需额外应用锁）；
  - `upsert_memory_link` 使用 `ON CONFLICT (tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id) DO UPDATE SET weight = MAX/GREATEST(weight, EXCLUDED.weight)`；
  - `BufferWorker` 在写入新 L1 事实（经 `WriteGuard` 净化、非审批入队）后且擦除纪元未变更时，按同可见性桶写入该事实提取出的实体（默认上限每条事实最多 8 个规范化实体，支持中英文短语/标识符），并自动与同桶最近关联到同一 `entity_id` 的既有授权活跃记忆建立 `entity_cooccurrence` 边（有界上限如每实体最多连最近 5 条，防止热门实体形成稠密完全图爆炸）；同时对合法 `causal_parent_indices` 建立 `causal` 边，对合法 `supersedes_indices` 建立 `supersedes` 边；
  - 当审批队列 `approve_review` 物化 `memory_item` 时，若 payload 携带 `entities` 亦可同步建立同桶实体与共现边（仍受 WriteGuard 与事务隔离保护）。
- **`cascade_erase_subject` 11 表零残留清单**：
  - 在原有 9 表事务内按外键/引用顺序追加清理：
    1. 删除 `memory_links` 中 `from_memory_id` 或 `to_memory_id` 属于待擦除 `memory_items` 的全部边（记录 `counts["memory_links"]`）；
    2. 删除 `entities` 中：`visibility = 'private' AND user_id = subject_id` 的全部私有实体，以及 `user_id = subject_id` 且不再被任何存活 `memory_links` 引用的孤立实体（若全空间擦除 `space_id is None` 则对受影响空间同等清理，绝不误删其他主体仍在引用的共享实体；记录 `counts["entities"]`）。

### 3. 每跳 SQL 下推 ACL + `as_of` 的 1–2 跳扩展与 Rerank 融合
- **`StorageRepository` 新增抽象方法（对称实现于 SQLite & PG）**：
  1. `upsert_entity(ctx, entity) -> EntityRecord`
  2. `upsert_memory_link(ctx, link) -> MemoryLink`
  3. `find_recent_memories_for_entity(ctx, space_id, entity_id, *, exclude_memory_id=None, limit=5) -> list[str]`（用于构建有界同桶共现边）
  4. `expand_graph_neighbors(ctx, space_id, seed_memory_ids, *, hops=1, as_of=None, uri_prefix=None, filters=None, limit=20) -> list[tuple[MemoryItem, int, float]]`（返回 `(neighbor_item, hop_distance, edge_weight)`；每跳均在 SQL `JOIN memory_items m` 中强制执行租户 + 四档 ACL + `as_of` + `RecallFilters` + `uri_prefix` 过滤，且不回传已在 `seed_memory_ids` 中的节点）
  5. `query_graph(ctx, space_id, *, entity_name=None, memory_id=None, hops=1, as_of=None, limit=50) -> tuple[list[EntityRecord], list[MemoryLink], list[MemoryItem]]`（严格 SQL ACL 过滤 `entities`、`memory_links` 与关联 `memory_items`）
- **召回融合公式（`MemoHubEngine.recall()`）**：
  - 种子检索维持既有 RRF `hybrid_search(...)`；
  - 当 `req.graph_hops in {1, 2}` 且存在种子记忆时，调用 `repo.expand_graph_neighbors(...)` 获取授权 1–2 跳邻居，按 `seed_score = 1 / (60 + rank)`、`hop1_bonus = 0.65 * weight / (60 + rank)`、`hop2_bonus = 0.35 * weight / (60 + rank)` 合并去重排序，统计新增扩展条数写入 `RecallResponse.graph_expanded_count`；
  - **可选云端 Rerank（`src/memohub/core/rerank_client.py`）**：
    - 判定 `use_rerank = req.enable_rerank if req.enable_rerank is not None else cfg.enable_rerank`；
    - 当 `use_rerank=True` 时，通过 `RerankClient(cfg)`（调用 `POST {rerank_base_url}/rerank` 标准 SiliconFlow/Jina/OpenAI 兼容格式 `{"model": ..., "query": ..., "documents": [...], "top_n": ...}`）重排候选集合；
    - 缺少 `rerank_api_key`/`rerank_model`/`rerank_base_url` 时在请求期直接抛出 `ConfigurationError`（绝不吞异常，REST 返回 `503`）；
    - 网络超时或 5xx 瞬断时捕获非配置异常，保留 RRF+轻图排序并标记 `degraded=True, reranked=False`（错误脱敏不含 Key）；
    - 测试中可通过给 `MemoHubEngine(..., rerank_client=...)` 注入 Mock 客户端实现零网确定性单测。

### 4. 薄壳 AST 边界与 CLI 脱敏守护
- `src/memohub/api/app.py` 仅新增类型化路由 `GET /v1/spaces/{space_id}/graph` 并统一委派 `engine.query_graph(...)`；
- `src/memohub/cli.py` 仅在 `collect_doctor_report(cfg)` 增加 `rerank_enabled`、`rerank_api_key_configured`、`rerank_model_configured`、`rerank_base_url_configured` 脱敏布尔字段并在 `_sanitize_error_text` 中加入 `cfg.rerank_api_key`（不新增任何内核/存储导入，保持 AST 门禁 100% 通过）；
- `src/memohub/mcp_server/`、`src/memohub/proxy/`、`src/memohub/adapters/` 与 `plugins/*` 本阶段无需改动，继续满足全部薄壳 AST 门禁。

## Risks / Trade-offs

- **[Risk] 热门实体导致共现边 O(N²) 爆炸** → 每次写入新 L1 事实时，每条事实最多提取 8 个规范化实体，且每个实体仅与同桶最近 5 条活跃记忆建 `entity_cooccurrence` 边，将边复杂度严格线性控制在 O(N)。
- **[Risk] 私有实体名被跨成员枚举探测** → `entities` 表内置 `visibility`、`owner_scope`、`user_id`、`agent_id`、`uri_path`，`query_graph` 在 SQL `WHERE` 层对 `entities` 与 `memory_items` 同时应用完整四档 ACL 谓词，确保连 `admin`/`owner` 也看不到他人 `private` 实体名。
- **[Risk] 现有 `test_openapi_and_docker.py` 硬编码检查 `_EXPECTED_TAGS` 和 `_EXPECTED_CORE_PATHS`** → 在任务中显式同步更新 `test_openapi_and_docker.py` 纳入 `graph` 标签、`/v1/spaces/{space_id}/graph` 路径与新响应模型，并重新导出 `docs/openapi.json`。
