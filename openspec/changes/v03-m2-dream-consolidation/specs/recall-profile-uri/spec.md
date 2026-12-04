# Spec Delta

## MODIFIED Requirements

### Requirement: 向量 + 中文 BM25 RRF 混合召回与 SQL 过滤下推
`MemoHubEngine.recall()` SHALL 执行向量检索与基于 `jieba` 分词的 BM25 全文检索并通过 RRF 融合排序，支持可选 `graph_hops`（`0 | 1 | 2`）每跳 SQL ACL 下推轻图扩展及可选云端 Rerank 精排。`RecallFilters`（含 `layers` 按需筛选 `L1_fact` / `L2_observation`）MUST 下推至 SQL `WHERE` 层并在 `top_k` 截断之前生效，结果按 `budget_tokens` 裁剪；检索或 Rerank 超时且非配置错误时 MUST 优雅降级返回 `degraded=True`，绝不吞掉 `ConfigurationError`。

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
