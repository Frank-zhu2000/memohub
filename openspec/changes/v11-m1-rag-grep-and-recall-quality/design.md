# Design: v11-m1-rag-grep-and-recall-quality

## Context

MemoHub `v1.0.0` 当前拥有 16 张双模对称表（SQLite + PG16 `FORCE RLS`）、63 个 `StorageRepository` 抽象方法、11 个纯 HTTP MCP 工具、42 条 OpenAPI 路径以及完善的写守卫、双时间轴、四档 ACL、KMS+S3 密文冷归档、可验证 RTBF 毁钥证书与四维租户配额体系。

本设计实现 `v1.1-M1` 的四大工程支柱，同时严守 8 条架构红线与既有接口 100% 向后兼容：
1. 独立双模文档资源与切块库（`memory_resources`、`resource_chunks`）+ 实体标签表（`memory_tags`）；
2. `task_type="rag_only"` 确定性标题/代码分块、长会话前缀 Diff 与 `search_mode="hybrid"|"memories"|"resources"` 融合召回；
3. 强 ACL/RLS 下推 `POST /v1/uri/grep`、确定性优先 Query Intent/中文相对时间路由、跨轮去重、来源多样性与细粒度超时降级；
4. 跨平台零内核虚拟文件薄壳 `src/memohub/bash_shell/`（`memohub-bash` / CLI `memohub fs` / `memohub grep`）与第 12 个 MCP 工具 `memory_grep`。

## Goals / Non-Goals

**Goals:**
- 双库对称新增 `008_v11_resources_and_tags.sql`（16 → 19 张 PG `FORCE RLS` 表），零引入外部向量库或图库；
- `rag_only` 跳过 LLM 事实抽取、仅做确定性标题/代码围栏切块 + `jieba` FTS + 商用 Embedding，计入 `usage_ledger(operation="embed")` 与 `max_storage_bytes` 配额，但不污染 `max_active_memories` 记忆数与 `DreamWorker`；
- `POST /v1/uri/grep` 全程经由 SQL ACL 下推与 PG `FORCE RLS` 扫描，内置 ReDoS 护栏，越权泄露严格为 `0`；
- `cascade_erase_subject` 事务内同步清理 3 张新表、向量/FTS 虚拟表及 Redis `session` 去重键，保持 19 表零残留；
- `src/memohub/bash_shell/` 纯 HTTP 薄壳零内核导入，兼容 Windows UTF-8 中文路径、macOS、Linux 与 Docker。

**Non-Goals:**
- 不在 M1 实现 `v1.1-M2`（Dream 四动作、`procedure` 专职轨、`Mental Models`、`retractions` 观察重算、语义遗忘、Decision Model 槽位）与 `v1.1-M3`（`/compact-context`、控制台编辑/回滚/重抽、OTLP、Scoped Key）；
- 不实现 FUSE/NFS 内核挂载；不复制任何 OpenViking AGPL 代码；
- `v1.2.0` 二进制多模态解析器与外部连接器不在 M1 实现，仅在 `memory_resources` 预留兼容列。

## Decisions

### Decision 1: 双库对称 DDL (`008_v11_resources_and_tags.sql`) 与 PG16 `FORCE RLS`
在 `migrations/sqlite/008_v11_resources_and_tags.sql` 与 `migrations/postgres/008_v11_resources_and_tags.sql` 对称创建 3 张新表（PG 隔离表总数 16 → 19）：

1. **`memory_resources`**（文档资源主表，预留 `v1.2.0` 多模态与连接器列）：
   - 主键与隔离列：`id`（PK）、`tenant_id`、`space_id`、`subject_id`、`agent_id`、`visibility`、`uri_path`（`mem://resources/...`）；
   - 内容与摘要：`title`、`summary_l0`、`outline_l1`、`content_hash`、`char_count`、`line_count`、`chunk_count`、`pii_redacted`、`matched_guard_rules_json`、`metadata_json`；
   - **`v1.2.0` 预留扩展列**：`media_type TEXT NOT NULL DEFAULT 'text/markdown'`、`attachment_uri TEXT`、`source_connector TEXT`、`external_etag TEXT`、`external_ref TEXT`；
   - 生命周期：`status`（`'active' | 'deleted'`）、`created_at`、`updated_at`、`deleted_at`；
   - 幂等索引：`(tenant_id, space_id, subject_id, content_hash) WHERE status = 'active'` 与 `(tenant_id, space_id, uri_path)`。
2. **`resource_chunks`**（文档切块与混合检索索引表）：
   - 主键与外键关联：`id`（PK）、`tenant_id`、`space_id`、`resource_id`、`subject_id`、`agent_id`、`visibility`、`uri_path`；
   - 切块与精确行号：`chunk_index`、`heading_breadcrumb`、`start_line`（1-based）、`end_line`（1-based）、`text`、`fts_tokens`、`content_hash`、`created_at`；
   - **SQLite 索引**：由 `SqliteRepository.init_schema()` 沿用既有虚拟表模式创建 `resource_chunks_vec`（`vec0(chunk_id text primary key, embedding float[dim])`）与 `resource_chunks_fts`（`fts5(chunk_id UNINDEXED, tenant_id UNINDEXED, space_id UNINDEXED, fts_tokens, tokenize='unicode61')`）；
   - **PostgreSQL 索引**：`fts_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', fts_tokens)) STORED` + GIN 索引；`embedding vector({{EMBEDDING_DIM}})` + HNSW `vector_cosine_ops` 索引；
   - **PG RLS**：`ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`，策略 `memory_resources_tenant_isolation`、`resource_chunks_tenant_isolation` 均绑定 `tenant_id = current_setting('app.tenant_id', true)`。
3. **`memory_tags`**（规范化实体标签关联表，支持 `memory_items` 与 `memory_resources` 统一打标与分页聚合）：
   - 列：`tenant_id`、`space_id`、`subject_id`、`target_kind`（`'memory' | 'resource'`）、`target_id`、`tag`（规范化小写，`1..64` 字符）、`visibility`、`uri_path`、`agent_id`、`created_at`；
   - 主键：`(tenant_id, target_kind, target_id, tag)`；
   - 索引：`(tenant_id, space_id, tag, target_kind)` 与 `(tenant_id, space_id, subject_id)`；
   - **PG RLS**：`ENABLE + FORCE ROW LEVEL SECURITY`，策略 `memory_tags_tenant_isolation`。

### Decision 2: 确定性标题/代码围栏分块器（`src/memohub/core/resource_chunker.py`）
- 零新增第三方重依赖，纯标准库实现 Markdown/代码/纯文本分块器：
  - 跟踪 1-based 行号与当前围栏状态（```` ``` ```` / `~~~`），绝不在代码块内部错误切分标题；
  - 按 ATX 标题层级构建祖先面包屑（`heading_breadcrumb`，例如 `# 架构 > ## 存储`），仅携带当前节祖先路径避免二次膨胀；
  - 单段超过 `max_chunk_chars`（默认 1600 字符）时按段落/换行边界拆分，并精确记录每个切块的 `(start_line, end_line)`；
  - 同步生成资源级 `summary_l0`（≤120 字符）与 `outline_l1`（标题与行号大纲），写入 `memory_resources`；
  - 切块统一通过 `ModelRouter.embed_texts()` 批量向量化，若缺少 `MEMOHUB_EMBEDDING_API_KEY` 严格抛出 `ConfigurationError` 快速失败（零免向量降级）。

### Decision 3: 长会话前缀 Diff 增量去重
- 在 `MemoHubEngine.retain()` 中，若请求携带非空 `external_ref` 且 `task_type == "memory"`：
  1. 先对完整输入执行 `WriteGuard.inspect_and_redact()`（确保脱敏与注入拦截零绕过）；
  2. 查询同 `(tenant_id, space_id, subject_id, external_ref)` 最近一条未删除 L0 源 `prev`；
  3. 若 `prev` 存在且新脱敏正文严格以 `prev.content` 为前缀且长度更长，截取新增尾部增量 `delta = sanitized[len(prev.content):].strip()`；若 `delta` 非空，以 `delta` 作为本次待抽正文落新 L0 源，在 `metadata` 记录 `prefix_diff_applied=True` 与 `prefix_parent_source_id=prev.id`，同时在最新快照元数据保留最新完整哈希以支持连续多轮追加；
  4. 若内容完全一致，命中既有 L0 `content_hash` 幂等返回 `deduplicated=True`。

### Decision 4: 受强 ACL/RLS 下推与 ReDoS 防护的 `POST /v1/uri/grep`（`src/memohub/core/grep_service.py`）
- **权限零绕过**：仓库方法 `scan_grep_candidates(ctx, space_id, uri_prefix, as_of, include_kinds, limit)` 在 SQL `WHERE` 层严格施加 `tenant_id`、PG `FORCE RLS`、四档 ACL（与 `recall` 共用同一套 SQL ACL 谓词生成器）与 `as_of` 时间过滤，严禁把未授权行加载进 Python；
- **ReDoS 安全护栏**：
  - 校验 `pattern` 非空且长度 `<= 256` 字符；
  - 校验 `uri_prefix` 经 `UriProjector.normalize_uri()` 拒绝 `..` 路径穿越（返回 `422`）；
  - `regex=True` 时先校验合法语法，并静态拦截明显灾难性回溯嵌套量词（如 `(a+)+`、`(.*)*`、`([^x]+)+`）返回 HTTP `422`；
  - 扫描候选上限 `max_scan_items`（默认 2,000）与单请求时间预算（默认 `min(recall_timeout_ms, 500ms)`），超限时返回已收集命中并标记 `truncated=True`，绝不阻塞 FastAPI 事件循环；
- **行号定位**：对 `resource_chunks` 返回真实原始文档偏移 `chunk.start_line + rel_line`，对 `memory_items` / `refs/*.md` / `memory_slots` 返回 1-based 内容行号与截断后的上下文片段。

### Decision 5: Query Intent & 中文相对时间路由 + 跨轮去重 + 细粒度降级
- **`src/memohub/core/query_router.py`**（纯确定性零 LLM 延迟 `< 1ms`）：
  - 解析中英相对/绝对时间表达（昨天、前天、最近 N 天、上周、上个月、今年、YYYY年M月、last week / yesterday / in March 2026 等）相对于 `now`（支持测试注入固定时钟）映射为 `TimeWindow(start, end, label)`；
  - 识别查询意图标签（`chitchat` / `exact_slot` / `resource_lookup` / `memory_lookup` / `hybrid`）；默认仅输出 `intent_route` 元数据与时间窗口弱加权，不破坏既有测试，显式传 `enable_intent_short_circuit=True` 且命中纯寒暄时返回空检索短路；
  - 当调用方显式传入 `as_of` 时，`as_of` 严格优先于解析出的时间窗口。
- **跨轮去重（Session Seen Filter）**：
  - `HotCacheBackend` 新增轻量 key 命名空间：`seen:{tenant_id}:{space_id}:{caller_scope_hash}:{session_id}`，其中 `caller_scope_hash` 由 `(ctx.user_id, ctx.agent_id, sorted(ctx.roles))` 哈希构成，杜绝同 `session_id` 不同权限主体串读；
  - 存储最近已返回的 `memory_id` / `chunk_id` 集合（有界上限 500，TTL 默认复用 `redis_cache_ttl_s` 或 3600s）；擦除主体时通过 `invalidate_space(tenant_id, space_id)` 一并失效。
- **来源多样性上限（`max_per_source`）**：
  - 在 `recall_assembler.py` 预算装填前按 `(kind, source_id_or_resource_id)` 执行保序上限筛选，将超限同源条目后置或过滤，保证多来源覆盖度。
- **细粒度超时降级**：
  - `MemoHubEngine.recall()` 将超时预算拆分为「核心 RRF（Memories/Resources）」与「增强阶段（Graph 1–2 跳 + Cloud Rerank）」；
  - 若核心 RRF 已在预算内完成，增强阶段超时或瞬时失败时仅跳过增强、保留核心 RRF 结果并标记 `degraded=True`；仅当核心 RRF 自身超时才退回 `profile + slots`。

### Decision 6: 跨平台零内核虚拟文件薄壳 `src/memohub/bash_shell/`
- 架构位置：独立纯 HTTP 薄壳包 `src/memohub/bash_shell/`（`client.py` + `commands.py` + `__init__.py`），通过 `httpx` 调用 `/v1/uri/ls`、`/v1/uri/read`、`/v1/uri/grep`、`/v1/spaces/{space_id}/profile/{subject_id}`、`/v1/spaces/{space_id}/recall`；
- CLI 集成：在 `src/memohub/cli.py` 新增 `memohub grep` 与 `memohub fs` 子命令，并在 `pyproject.toml` 暴露 `memohub-bash = "memohub.bash_shell:main"` 入口；
- 安全与 AST 守卫：`tests/test_thin_shell_boundaries.py` 将 `src/memohub/bash_shell/` 纳入全量 AST 静态边界扫描（禁止导入 `memohub.core`/`memohub.storage`/DB/Redis/`jieba` 与 `.repo` 访问）。

### Decision 7: 事务、并发控制与 19 表 `cascade_erase_subject` 零残留清单
- **写并发与配额**：
  - `rag_only` 资源写入受既有 `max_qps`、`monthly_token_budget`（Embedding tokens）与 `max_storage_bytes` 配额实时检查；
  - 主体级擦除通过 `ExtractionBufferWorker.subject_sync_guard` 与 `DistributedLockBackend` 串行化，防并发写入漏删；
- **19 表级联擦除零残留清单（在单事务内原子清除该主体数据）**：
  - 既有主体数据表（13 处）：`memory_items`、`memory_sources`、`cold_archive_blobs`、`memory_provenance`、`memory_revisions`、`user_profiles`、`memory_slots`、`review_queue`、`memory_links`、孤立 `entities`、`subject_keys`（覆写销毁 DEK）、向量/FTS 索引（`memory_vec` / `memory_fts`）；
  - **M1 新增 3 表 + 2 索引**：`resource_chunks`（含 SQLite `resource_chunks_vec` / `resource_chunks_fts`）、`memory_resources`、`memory_tags`；
  - **外围清理**：S3 密文对象、Redis 热缓存与 `seen:` 去重键、Personal `./data/markdown_view` 投影目录；
  - 独立回扫校验器（`verify_erasure_zero_residue`）同步纳入 `memory_resources`、`resource_chunks` 与 `memory_tags` 计数核验，保持 `total_residue == 0`。

## Risks / Trade-offs

- **SQLite `vec0` 虚拟表维度绑定**：`resource_chunks_vec` 与 `memory_vec` 同样需在 `SqliteRepository.init_schema()` 依 `embedding_dim` 动态建表，避免迁移 SQL 硬编码维度；在 `storage_contract.py` 增加对称契约测试覆盖双库。
- **正则 ReDoS 攻击面**：Python `re` 引擎为回溯型，必须同时执行静态嵌套量词检测 + 长度上限 + 扫描条目上限与时间截断，且提供默认 `regex=False` 的安全子串路径。
- **向后兼容风险**：`recall` 默认 `search_mode` 保持 `"memories"`（不改变现有 128/96/64/40 基准与测试断言），`max_per_source` 默认 `None`（按需启用或设合理显式值），确保零回归。
- **存储字节配额口径**：`memory_resources` 正文 UTF-8 字节计入租户 `max_storage_bytes` 统计，需要在 `get_tenant_storage_bytes` 双库对称查询中一并累加。
