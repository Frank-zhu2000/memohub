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
