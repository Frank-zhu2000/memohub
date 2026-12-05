# recall-profile-uri Specification

## Purpose

定义 MemoHub 双层用户画像快路径（UserProfile）、向量 + 中文 BM25 RRF 混合召回与预算装填、`mem://` L0/L1/L2 渐进读取以及 Personal 模式本地 `.md` 双向透明投影（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: 双层 UserProfile 快路径
系统 SHALL 维护按 `(tenant_id, space_id, subject_id)` 隔离的双层画像（`static_facts` 长期静态属性 + `dynamic_context` 近期动态任务），支持毫秒级快路径读取（本地 SQLite P95 < 50ms），并在更新时严格执行 `WriteGuard`、空间写 ACL 及 Personal 私有隔离（共享空间中的 `private`/`agent`/`restricted` 源 MUST NOT 污染共享画像）。

#### Scenario: 私有记忆不污染共享空间画像
- **WHEN** 用户在共享团队空间写入 `visibility="private"` 的内容并完成批抽
- **THEN** 团队共享空间的公共 `UserProfile` MUST 不包含该私有内容

### Requirement: 向量 + 中文 BM25 RRF 混合召回与 SQL 过滤下推
`MemoHubEngine.recall()` SHALL 执行向量检索与基于 `jieba` 分词的 BM25 全文检索并通过 RRF 融合排序，支持 `search_mode: Literal["memories", "resources", "hybrid"] = "memories"`、可选 `graph_hops`（`0 | 1 | 2`）每跳 SQL ACL 下推轻图扩展及可选云端 Rerank 精排。`RecallFilters`（含 `layers` 与 `tags`）MUST 下推至 SQL `WHERE` 层并在 `top_k` 截断之前生效。检索链路 MUST 实施细粒度超时降级：子阶段超时（且非 `ConfigurationError`）优先跳过 Rerank 与轻图扩展并保留核心 RRF 结果返回 `degraded=True`，仅核心检索超时时退回 `profile + slots`，绝不吞掉 `ConfigurationError`。

#### Scenario: RecallFilters 在 top_k 之前完成 SQL 下推过滤
- **WHEN** 共享空间存在大量不同 `user_id`/`agent_id` 记忆且调用 `recall()` 传入 `RecallFilters(user_id="u1", agent_id="a1")`
- **THEN** 过滤 MUST 在数据库查询阶段生效，返回精确匹配该用户与 Agent 的 Top-K 结果且不因过滤前截断丢失命中

#### Scenario: 开启 graph_hops=1..2 时严格按每跳 ACL 与 as_of 扩展邻居
- **WHEN** 调用 `recall()` 传入 `graph_hops=2` 且种子记忆存在 1–2 跳轻图邻居
- **THEN** 系统 MUST 仅通过 SQL ACL 与 `as_of` 双重过滤后的边扩展邻居并融合排序，在 `RecallResponse` 返回 `graph_expanded_count` 且零越权泄露

#### Scenario: 开启可选云端 Rerank 缺 Key 快速失败且超时优雅降级
- **WHEN** 启用 Rerank 时分别模拟缺失 `MEMOHUB_RERANK_API_KEY` 与 Rerank 端点超时
- **THEN** 缺失凭据 MUST 抛出 `ConfigurationError`；端点超时 MUST 保留 RRF+轻图排序结果并返回 `degraded=True` 与 `reranked=False`

#### Scenario: RecallFilters.layers 与 mem://observations 浏览按需命中授权 L2_observation
- **WHEN** 空间内已生成 `L2_observation`，授权调用者分别通过 `RecallFilters(layers=[MemoryLayer.L2_OBSERVATION])` 召回并列举 `mem://.../observations/`
- **THEN** 系统 MUST 在 SQL 层精准筛选已授权 `L2_observation` 并可在 `mem://` 虚拟目录浏览读取，且零泄露未授权私有观察

#### Scenario: search_mode=hybrid 同查个人记忆与 rag_only 文档切块并遵守 ACL
- **WHEN** 空间内同时存在授权可见的 L1 记忆与 `rag_only` 资源切块，调用 `recall(search_mode="hybrid")`
- **THEN** 响应 MUST 同时返回相关 `items` 与 `resource_chunks`（计入 `budget_tokens` 统一预算），且未授权的 `private`/`restricted` 文档切块泄漏严格为 `0`

#### Scenario: 细粒度超时降级优先跳过 Rerank/图扩展并保留核心 RRF 结果
- **WHEN** 启用轻图扩展与云端 Rerank 的召回中，图扩展或 Rerank 阶段超时而核心 Vector+BM25 RRF 已完成
- **THEN** `recall()` MUST 保留核心 RRF 排序结果返回 `items` 非空、`degraded=True` 且 `reranked=False`（而非清空所有召回条目）

#### Scenario: RecallFilters.tags 在 SQL 层精准过滤
- **WHEN** 空间内存在带标签 `["k8s", "postgres"]` 与 `["frontend"]` 的多条记忆，调用 `recall(filters=RecallFilters(tags=["postgres"]))`
- **THEN** 系统 MUST 在 SQL 层仅返回匹配 `postgres` 标签且获授权的记录，且不影响 `top_k` 召回完整性

### Requirement: mem:// L0/L1/L2 渐进读取与防路径穿越
系统 SHALL 通过 `mem://` 虚拟 URI 提供目录列举（`ls`）与 L0（`.abstract`）/ L1（`.overview`）/ L2（正文与溯源）渐进读取，支持 `as_of` 历史视图、符号化卸载引用 `mem://.../refs/{source_id}.md`（L0/L1 返回紧凑摘要，L2 经四档 SQL 源 ACL 回溯 DB 原文）以及按需生成的轻图 Mermaid 视图 `mem://.../graph.md`，并强制校验路径合法性拒绝 `..` 等路径穿越（返回 HTTP `422`）。

#### Scenario: 路径穿越请求被 422 拦截
- **WHEN** 调用 `GET /v1/uri/read` 传入含 `..` 的非法 `mem://` 路径
- **THEN** 系统 MUST 拒绝读取并返回 HTTP `422`

#### Scenario: mem:// 支持渐进读取卸载 refs/*.md 与 ACL 隔离的 graph.md
- **WHEN** 授权调用者分别通过 `GET /v1/uri/read` 读取 `mem://.../refs/{source_id}.md`（L1/L2）与 `mem://.../graph.md`（L0/L1/L2）
- **THEN** `refs/{source_id}.md` MUST 在 L1 返回紧凑摘要、L2 返回脱敏原文；`graph.md` MUST 返回仅含授权节点的转义 Mermaid `flowchart LR` 视图

### Requirement: Personal 模式本地 .md 透明投影与校验回写
在 Personal 模式下，系统 SHALL 将用户画像、活跃记忆、活跃槽位、观察洞察（`observations/*.md`）与卸载工具日志（`refs/*.md`）同步投影为相对路径 `./data/markdown_view` 下的 UTF-8 Markdown 文件，并提供 `/v1/personal/md/sync` 校验回写接口（Team 模式严禁绕过 API 直接读写 `.md`）；级联擦除时 MUST 彻底清理全部本地投影目录至零残留。

#### Scenario: Personal 空间编辑 .md 后通过校验回写同步至 DB
- **WHEN** Personal 模式下用户修改本地 `persona.md` 并调用校验回写接口
- **THEN** 系统 MUST 校验通过后将变更持久化至 DB 真相源并重新生成一致的本地视图

#### Scenario: Personal 空间卸载工具日志同步投影 refs/*.md 并在擦除后彻底清零
- **WHEN** Personal 模式下卸载超长工具日志并随后执行 `cascade_erase_subject`
- **THEN** 卸载后本地 `./data/markdown_view/personal/{user_id}/refs/{source_id}.md` MUST 存在且内容已脱敏；擦除后该目录与文件 MUST 彻底清除

### Requirement: 跨轮 session_id 去重与来源多样性配额
`MemoHubEngine.recall()` SHALL 支持可选 `session_id`、`exclude_memory_ids` 与 `max_per_source`。传入 `session_id` 时，系统通过 `HotCacheBackend` 记录已返回 ID 集合且缓存键 MUST 严格绑定 `(tenant_id, space_id, caller_scope, session_id)` 以防跨权串读；传入 `max_per_source` 时，预算装填前 MUST 限制单 `source_id`/`resource_id` 占据的槽位上限。

#### Scenario: 同 session_id 多轮召回自动去重且不同 caller_scope 严格隔离
- **WHEN** 用户 A 使用 `session_id="s1"` 连续两次调用 `recall(query="部署配置", top_k=2)`，随后用户 B 使用相同 `session_id="s1"` 调用同一查询
- **THEN** 用户 A 第二次调用 MUST 自动跳过首次已返回的记忆 ID；用户 B 因 `caller_scope` 不同 MUST 不受用户 A 已读集合影响

#### Scenario: 来源多样性配额防止单个长源垄断 Top-K
- **WHEN** 单个 `source_id` 产出 6 条高相关事实，另一 `source_id` 产出 2 条相关事实，调用 `recall(top_k=4, max_per_source=2)`
- **THEN** 返回结果中每个来源最多占 2 条，确保两个来源均进入最终上下文

### Requirement: 确定性优先 Query Intent 与中文相对时间路由
`MemoHubEngine.recall()` SHALL 在检索前执行零 LLM 确定性查询路由：自动解析中英相对/绝对时间表达（如“昨天”“上周”“上个月”“2026年3月”）输出 `time_window` 辅助排序与响应元数据（显式传入 `as_of` 时严格以 `as_of` 为准），并标注查询意图；显式开启 `enable_intent_short_circuit=True` 且命中纯寒暄时 MAY 零检索短路返回。

#### Scenario: 中文相对时间表达式被确定性解析且显式 as_of 优先
- **WHEN** 调用 `recall(query="上周我们决定的数据库方案是什么")` 且未传 `as_of`
- **THEN** 确定性查询路由器 MUST 解析出对应时间窗口并在响应元数据记录 `intent_route` 与解析时间范围，不触发额外 LLM 调用；若同时显式传入 `as_of`，MUST 严格以 `as_of` 为历史回放锚点
