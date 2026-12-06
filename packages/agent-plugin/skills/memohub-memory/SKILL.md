---
name: memohub-memory
description: Use MemoHub MCP tools for persistent personal and team memory: fast-path user profiles, hybrid bi-temporal recall, progressive mem:// L0/L1/L2 browsing, structured slots/reviews, bounded drill-down reflection, multimodal attachment reading, external sync connector status, explicit retain/forget with dry-run preview, and HMAC-SHA256 deletion certificate verification.
---

# MemoHub Memory Skill（便携通用壳）

> 本 Skill 与 `memohub` MCP Server 配合使用，面向 **Cursor / Antigravity / Codex / OpenCode** 等无原生 Hook 的 Harness，也可作为已挂载原生 Hook（如 Claude Code `SessionStart` / `UserPromptSubmit` / `Stop`）的主力 Harness 的**按需深挖与显式控制补充**。

---

## 1. 调用时机与原生 Hook 互补策略

- **无原生 Hook 的 Harness（Cursor / Antigravity / Codex / OpenCode）**：
  - 任务开始前：先调 `memory_profile()` 拉取静态偏好与近期动态；遇到历史项目、架构决策、线上排障时调 `memory_recall(query=..., budget_tokens=2048)`。
  - 任务结束或得出明确结论时：对长期有效的规范、决策或踩坑，显式调用 `memory_retain(...)`。
- **已启用原生 Hook 的 Harness（Claude Code）**：
  - `SessionStart` 与 `UserPromptSubmit` Hook 已自动注入用户画像与相关背景，**避免在每轮重复自动调 `memory_profile` / `memory_recall`**；
  - 仅在需要**跨时间回放（`as_of`）**、**按目录渐进下钻（`memory_browse`）**、**跨证据综合推理问答（`memory_reflect`）**、**强制指定空间沉淀（`memory_retain`）**或**纠偏/擦除（`memory_forget`）**时主动调用本 Skill 工具。

---

## 2. MCP 工具全量契约（与 `memohub.mcp_server.server` 严格对齐）

### 2.1 `memory_profile` — 双层画像快路径（~50ms）
读取主体（用户或项目）的静态偏好与近期动态上下文，零模型推理开销。
- `space_id` (`str | None`): 目标记忆空间，默认取环境变量 `MEMOHUB_SPACE_ID`（如 `personal:owner`）。
- `subject_id` (`str | None`): 目标主体 ID，默认取 `MEMOHUB_USER_ID`。

### 2.2 `memory_recall` — 混合检索与双时间轴召回
基于向量检索 + 中文 BM25 RRF 融合排序，并结合 `as_of` 与四档 ACL 进行数据库层严格过滤。
- `query` (`str`, 必填): 检索问题或关键词。
- `space_id` (`str | None`): 目标空间 ID。
- `subject_id` (`str | None`): 限定主体 ID。
- `as_of` (`str | None`): ISO-8601 时间点（如 `"2026-01-15T00:00:00Z"`）；为空时仅返回当前有效事实，指定后返回该历史时刻有效的事实切片。
- `budget_tokens` (`int`, 默认 `2048`): 返回上下文的 Token 预算上限，超出时自动裁剪或切换紧凑摘要。
- `top_k` (`int`, 默认 `10`): 返回候选条目上限。
- `include_profile` (`bool`, 默认 `true`): 是否在召回结果中附带主体画像摘要。
- `uri_prefix` (`str | None`): 仅检索指定 `mem://` 虚拟路径前缀下的记忆。
- `fact_types` (`list[str] | None`): 按事实类型过滤，枚举值包括 `world`、`experience`、`preference`、`procedure`。
- `visibilities` (`list[str] | None`): 限定可见性范围列表（如 `["private", "team"]`）。
- `min_confidence` (`float | None`): 最低置信度阈值（`0.0 ~ 1.0`）。
- `search_mode` (`str`, 默认 `"memories"`): 召回模式，可选 `"memories"`（仅个人/团队记忆）、`"resources"`（仅 `rag_only` 文档切块）或 `"hybrid"`（记忆与文档切块同查融合）。
- `tags` (`list[str] | None`): 按实体/资源标签在 SQL 层精准过滤（规范化小写标签列表）。
- `session_id` (`str | None`): 会话标识；开启跨轮自动去重，严格绑定调用者 `caller_scope` 防止串读。
- `max_per_source` (`int | None`): 单来源（`source_id` / `resource_id`）最大占位上限，防止长文档垄断 Top-K。

### 2.3 `memory_retain` — 显式沉淀持久化记忆
将规范、偏好、决策或故障复盘写入 `L0` 原文区（同步经 WriteGuard 检测并立即返回 `202` `operation_id`，后台队列抽取事实）。
- `content` (`str`, 必填): 待沉淀的事实、规则或对话摘录。
- `space_id` (`str | None`): 目标空间 ID。
- `visibility` (`str`, 默认 `"private"`): 四档 ACL 可见性，可选 `private` / `team` / `restricted` / `agent`。
- `occurred_at` (`str | None`): 事实真实发生时间（ISO-8601），用于双时间轴事件时间（`valid_from`）锚定。
- `uri_hint` (`str | None`): 目标空间下的**完整且唯一** `mem://` 路径（例如 `mem://personal/owner/memories/decisions/arch-2026.md` 或 `mem://team/alpha/conventions/uv-policy.md`）；若留空则由 MemoHub 自动生成 `mem://personal/{subject_id}/memories/{subpath}/{memory_id}.md` 或 `mem://team/{space_slug}/{subpath}/{memory_id}.md`（避免传入不带空间前缀或缺少唯一 `.md` 文件名的短路径以免发生 URI 冲突）。
- `kind` (`str`, 默认 `"conversation"`): 源记录类型（如 `conversation`、`note`、`decision`）。
- `subject_id` (`str | None`): 归属主体 ID。
- `task_type` (`str`, 默认 `"memory"`): 写入轨道，可选 `"memory"`（异步抽取 L1 事实）或 `"rag_only"`（跳过 LLM 抽事实，按标题/代码围栏分块 + 商用 Embedding 入文档资源库）。
- `tags` (`list[str] | None`): 附带的受控实体/资源标签（最多 5 个规范化小写标签，长度 1..64）。
- `external_ref` (`str | None`): 外部会话或文档幂等引用键；同 `external_ref` 连续提交增长型会话全文时自动触发前缀 Diff，仅抽取尾部新增增量。

### 2.4 `memory_browse` — `mem://` 虚拟目录渐进读取
按 `L0 -> L1 -> L2` 三层渐进式浏览记忆树，大幅降低无关上下文的 Token 消耗。
- `uri` (`str`, 默认 `"mem://"`): 目标虚拟路径（例如记忆条目目录 `mem://personal/owner/memories/preferences` 或画像视图 `mem://personal/owner/profile/static.md`、`mem://personal/owner/profile/dynamic.md`）。
- `tier` (`str`, 默认 `"L1"`): 读取层级，可选 `"L0"`（极简目录/标题摘要）、`"L1"`（结构化概览）、`"L2"`（原文全文与溯源细节）。
- `space_id` (`str | None`): 目标空间 ID。
- `as_of` (`str | None`): 按指定历史时间点查看目录或内容快照。
- `list_children` (`bool`, 默认 `false`): 为 `true` 时列出 `uri` 下的子目录/节点索引（配合 `L0` 浏览），为 `false` 时按 `tier` 读取节点内容。

### 2.5 `memory_forget` — 单条失效、影响预演或主体级联擦除
**注意：`memory_id` 与 `subject_id` 必须且只能二选一。**
- `memory_id` (`str | None`): 指定单条事实 ID 进行软失效（保留历史版本以支持 `as_of` 回溯）。
- `subject_id` (`str | None`): 指定主体 ID 执行 GDPR/合规级联彻底擦除（物理清理 L0 / L1 / 向量 / FTS / 溯源 / 修订 / 画像 / 轻图 / 冷归档与主体 `DEK`）。
- `space_id` (`str | None`): 配合 `subject_id` 限定擦除范围；未传（`space_id=None`）时由主体本人调用会擦除当前租户下该主体所属全部空间的数据，而由 `admin` 调用则仅擦除当前租户下的非个人空间（`personal` 空间仍受个人隐私边界保护）。
- `reason` (`str`, 默认 `"user_requested"`): 失效或擦除原因审计备注。
- `valid_to` (`str | None`): 仅单条失效时可选指定事件结束时间（ISO-8601）。
- `dry_run` (`bool`, 默认 `false`): 仅配合 `subject_id` 使用；设为 `true` 时走 `POST /v1/subjects/{subject_id}/erasure` 执行零副作用影响范围预演（返回 DB 各表、衍生 `L2_observation`、S3 冷归档对象、活跃 `DEK`、Redis 缓存与本地 `.md` 预估清理数量，零数据修改且不签发证书）。
- `issue_certificate` (`bool`, 默认 `false`): 仅配合 `subject_id` 使用；设为 `true` 时走 `POST /v1/subjects/{subject_id}/erasure` 执行正式全链路擦除、独立零残留回扫校验并签发防篡改 `HMAC-SHA256` `DeletionCertificate`；当 `dry_run` 与 `issue_certificate` 均为 `false` 时保持向后兼容调用 `DELETE /v1/subjects/{subject_id}/erasure`。

### 2.6 `memory_slot_get` — 读取或列举确定性结构化槽位（`memory_slot`）
读取单条强类型状态槽位（如 `account.tier`、`order.ORD-42.status`、`ci.repo.last_status`），或在未指定 `slot_key` 时按前缀与主体列举当前/历史槽位快照（SQL 层强制执行租户与四档 ACL 隔离）。
- `space_id` (`str | None`): 目标空间 ID，默认取 `MEMOHUB_SPACE_ID`（团队共享槽位请显式传入 `"team:<project>"`）。
- `slot_key` (`str`, 默认 `""`): 精确槽位键（如 `"account.tier"`）；非空时执行单键查询，留空（`""`）时走列表查询模式返回 `slots` 列表。
- `subject_id` (`str | None`): 目标主体 ID（单键模式默认取当前用户；列表模式传入可按主体过滤，切勿传入空字符串 `""`）。
- `prefix` (`str | None`): 仅列表模式生效，按 `slot_key` 前缀过滤（如 `"order."` 或 `"billing."`）。
- `as_of` (`str | None`): ISO-8601 双时间轴历史快照时间点；为空时仅返回当前有效槽位，指定后返回该历史时刻有效的版本。

### 2.7 `memory_slot_set` — 写入或 CAS 乐观锁更新结构化槽位
以确定性结构化键值写入或更新 `memory_slot`（经 WriteGuard 校验与脱敏，且不会被普通对话自动抽取覆盖）。
- `slot_key` (`str`, 必填): 结构化槽位键（允许字母/数字/`.`/`_`/`-`，禁止 `..`、斜杠或保留路径名，如 `"account.tier"`）。
- `value` (`Any`, 必填): 结构化槽位值（支持字符串、整数、数值、布尔、JSON 对象或数组，将自动校验或沿用已有 `schema_spec` 类型/枚举约束）。
- `space_id` (`str | None`): 目标空间 ID（Personal 模式写 `personal:<user_id>` 会同步更新本地 `./data/markdown_view/personal/{subject_id}/slots/{slot_key}.md`；Team 模式写 `"team:<project>"` 走 PostgreSQL + `FORCE RLS` 与四档 ACL，不产生本地 `.md`）。
- `subject_id` (`str | None`): 归属主体 ID；Personal 空间或 `private` 可见性仅允许写入本人主体。
- `expected_version` (`int | None`): **CAS 乐观锁版本号（强烈推荐）**：首次新建且不允许覆盖时传 `0`；更新前先调 `memory_slot_get` 读取当前 `version` 并传入 `expected_version=current.version`，若并发冲突服务端返回 HTTP `409 Conflict`（含 `expected_version` 与 `actual_version`），请重新读取最新版本后再重试。
- `visibility` (`str | None`): 四档 ACL 可见性（`private` / `team` / `restricted` / `agent`）；在 Team 空间共享状态时建议显式指定 `"team"` 或 `"restricted"`，更新已有槽位留空时沿用原可见性。
- `reason` (`str`, 默认 `""`): 写入或变更原因审计备注，将持久化至 `memory_revisions`。

### 2.8 `memory_review_list` — 列举待审或历史审批队列（`review_queue`）
列举当前调用者在目标空间中可见的审批提案（普通记忆或对话槽位冲突提案）；服务端在 SQL 层严格隔离租户、审批权限与隐私边界（他人 `private` 槽位提案连 `admin`/`owner` 亦不可见）。
- `space_id` (`str | None`): 目标空间 ID，默认取 `MEMOHUB_SPACE_ID`（团队空间通常传 `"team:<project>"`）。
- `status` (`str | None`, 默认 `"pending"`): 按状态过滤（`pending` / `approved` / `rejected` / `cancelled` / `retracted`）；留空字符串或 `None` 列举全部状态。
- `kind` (`str | None`): 按提案类型过滤（`memory_item` 或 `slot_update`）。
- `subject_id` (`str | None`): 按归属主体 ID 过滤（切勿传入空字符串 `""`）。
- `limit` (`int`, 默认 `50`): 最大返回条数（1–500）。

### 2.9 `memory_review_decide` — 对审批队列条目执行审批、驳回、撤回或取消
对 `review_queue` 中的单条提案执行状态流转：
- `review_id` (`str`, 必填): 目标审批条目 ID（由 `memory_review_list` 返回）。
- `action` (`str`, 必填): 决策动作，仅允许 `approve`（审批通过并原子落库/CAS 更新槽位）、`reject`（驳回 `pending` 提案）、`retract`（一键撤回已 `approved` 记忆或恢复未漂移槽位前值，若槽位版本已漂移返回 HTTP `409`）、`cancel`（仅原提交者可取消本人 `pending` 提案）。
- `space_id` (`str | None`): 目标空间 ID，默认取 `MEMOHUB_SPACE_ID`。
- `reason` (`str`, 默认 `""`): 审批、驳回、撤回或取消的审计原因备注。

### 2.10 `memory_reflect` — 默认只读的有界 3 跳下钻综合推理问答
在四档 SQL ACL、`as_of` 与 `budget_tokens` 边界内跨画像、结构化槽位、混合检索 + 1–2 跳轻图、`L2_observation` 与按需 L0 溯源正文执行有界 `0..3` 跳下钻综合推理。**默认严格只读（`save_as_observation=false`，零 DB 写入）**；后端采用**整数编号防幻觉引用**机制，仅向推理模型暴露已授权证据的 `1..M` 整数编号，并严格校验合法非布尔整型后映射回真实 `memory_id` / `slot_key` / `source_id` / `uri_path` 溯源引用（静默剔除越界或非法索引）。
- `query` (`str`, 必填): 需要综合推理的自然语言问题（不能为空白）。
- `space_id` (`str | None`): 目标记忆空间 ID，默认取 `MEMOHUB_SPACE_ID`（团队空间通常传 `"team:<project>"`）。
- `subject_id` (`str | None`): 限定归属主体 ID。
- `as_of` (`str | None`): ISO-8601 双时间轴历史时间点；为空时仅综合当前有效事实与槽位，指定后仅引用该历史时刻有效的授权证据（含历史 L0 溯源，绝不泄露未来事实）。
- `budget_tokens` (`int`, 默认 `3072`): 证据收集与推理上下文 Token 预算上限（`128–16384`），严格控预算不越界。
- `max_hops` (`int`, 默认 `2`): 有界下钻跳数（仅允许 `0..3`）：`0` = 画像 + 槽位 + RRF 种子；`1` = +1 跳轻图邻居；`2` = +2 跳轻图与授权 `L2_observation`；`3` = 额外对 Top-3 授权记忆按需下钻截断的 L0 原文溯源。
- `top_k` (`int`, 默认 `8`): 召回种子记忆条目上限（`1–30`）。
- `include_profile` (`bool`, 默认 `true`): 是否将主体双层画像纳入授权证据集合。
- `include_slots` (`bool`, 默认 `true`): 是否将授权结构化槽位（`memory_slot`）纳入证据集合。
- `uri_prefix` (`str | None`): 仅综合指定 `mem://` 虚拟路径前缀下的授权记忆。
- `save_as_observation` (`bool`, 默认 `false`): 是否将综合结论显式写回为 `L2_observation`。**默认 `false` 严格只读（零写入）**；显式设为 `true` 时强制经过 `WriteGuard` 脱敏/拦截注入、**全量喂入证据的隐私防降级守卫**（含 `private` 证据严禁以 `team`/`restricted`/`agent` 写回，含 `restricted`/`agent` 证据严禁降级以 `team` 写回，防止将私有信息洗白为团队观察）、空间写 ACL 与空间 `review_policy`（命中审批策略时自动入队 `review_queue` 返回 `review_id` 而不直接写入 `memory_items`）。
- `visibility` (`str | None`): 仅当 `save_as_observation=true` 时生效的目标可见性（`private` / `team` / `restricted` / `agent`）；留空时由服务端依据全部证据自动选择满足隐私防降级守卫的最安全合法可见性。

### 2.11 `memory_erasure_certificate` — 查询与核验防篡改删除证明（`DeletionCertificate`）
列举、读取或通过常量时间 `HMAC-SHA256` 验签核对被遗忘权删除证明记录（`erasure_requests` 仅落库域隔离哈希 `subject_id_hash`，零持久化明文 `subject_id`，并强制执行租户与本人/管理员 SQL 隔离）。
- `request_id` (`str | None`): 目标擦除审计请求 ID；提供时读取该条证书或执行防篡改验签，留空时列举当前调用者可见的历史擦除请求。
- `verify` (`bool`, 默认 `false`): 为 `true` 时调用 `POST /v1/erasure-requests/{request_id}:verify` 执行 `HMAC-SHA256` 签名、摘要与列一致性防篡改核验（返回 `valid`、`tampered`、`verified_zero_residue`；要求必须提供非空 `request_id`）。
- `space_id` (`str | None`): 仅列表模式（`request_id` 留空）生效，按空间 ID 过滤历史删除证明。
- `limit` (`int`, 默认 `20`): 仅列表模式生效，最大返回条数。

### 2.12 `memory_grep` — 强 ACL/RLS 精确子串与正则检索（带 ReDoS 护栏）
在 `mem://` 指定前缀下对已授权的记忆条目、`rag_only` 文档切块、`refs/*.md` 卸载日志与结构化槽位执行精确子串或正则检索，返回精确 1-based 行号与上下文片段（全程 SQL ACL 与 PG `FORCE RLS` 下推，越权泄露严格为 `0`，内置长度与嵌套量词 ReDoS 护栏）。
- `pattern` (`str`, 必填): 精确子串或正则表达式（最长 256 字符；灾难性回溯正则将被拒绝返回 422）。
- `space_id` (`str | None`): 目标空间 ID，默认取 `MEMOHUB_SPACE_ID`。
- `uri_prefix` (`str`, 默认 `"mem://"`): 限定搜索的 `mem://` 路径前缀（自动拦截 `..` 路径穿越）。
- `regex` (`bool`, 默认 `false`): 为 `false` 时执行安全子串匹配；为 `true` 时执行正则匹配。
- `case_sensitive` (`bool`, 默认 `false`): 是否区分大小写。
- `as_of` (`str | None`): ISO-8601 双时间轴历史时间点。
- `include_kinds` (`list[str] | None`): 限定搜索对象类型，可选 `memory`、`resource`、`ref`、`slot` 子集。
- `limit` (`int`, 默认 `50`): 最大返回命中条数（1–500）。

### 2.13 `memory_compact_context` — 按目标上下文压缩与可恢复卸载
按当前 `goal` 与 `next_action` 将超长会话历史压缩至 `budget_tokens` 内，确定性无损保留全部 `system` 消息、`pinned=true` 消息与最近 `keep_recent_turns` 轮；低价值的历史超长消息或 `tool` 输出统一经 `WriteGuard` 脱敏后卸载为 `mem://.../refs/{source_id}.md` 可恢复指针（可通过 `memory_browse(..., tier="L2")` 按需回读），支持启用可选 Decision Model 计费打分（`UsageOperation.COMPACT`）。
- `messages` (`list[dict]`, 必填): 会话消息数组（`role`、`content`、可选 `pinned` / `tool_name` / `message_id`）。
- `goal` (`str`, 默认 `""`): 当前任务目标。
- `next_action` (`str`, 默认 `""`): 下一步拟执行动作。
- `budget_tokens` (`int`, 默认 `2048`): 压缩后目标 Token 上限。
- `keep_recent_turns` (`int`, 默认 `4`): 必保的最近消息条数。
- `space_id` (`str | None`): 目标空间 ID（通过 `/mcp/{space_id}` 挂载时自动绑定路径中的空间）。
- `subject_id` (`str | None`): 目标主体 ID。
- `visibility` (`str | None`): 卸载指针可见性档位。
- `use_decision_model` (`bool`, 默认 `false`): 是否启用 Decision Model 评估历史消息价值并计入 `usage_ledger`。

### 2.14 `memory_read_attachment` — 读取多模态附件或列举空间附件
在严格四档 ACL 与 PG `FORCE RLS` 隔离边界内读取单个多模态附件元数据与脱敏解析文本（支持可选附带 `mem://.../attachments/...` 渐进 `L0`/`L1`/`L2` 视图），或在留空 `attachment_id` 时列举目标空间下的多模态附件列表。
- `attachment_id` (`str | None`): 目标附件 ID；非空时调用 `GET /v1/attachments/{attachment_id}`，留空时列举目标空间附件列表。
- `space_id` (`str | None`): 目标空间 ID（通过 `/mcp/{space_id}` 挂载时自动绑定路径空间）。
- `tier` (`str`, 默认 `"L1"`): 配合 `include_uri_view=true` 时的渐进读取层级，仅允许 `L0`、`L1` 或 `L2`。
- `include_uri_view` (`bool`, 默认 `false`): 为 `true` 时额外调用 `GET /v1/uri/read` 附带 `uri_view` 分层摘要/全文。
- `modality` (`str | None`): 列表模式下按模态过滤（如 `image`、`document`、`audio`、`video`）。
- `parse_status` (`str | None`): 列表模式下按解析状态过滤（如 `pending`、`processing`、`done`、`failed`）。
- `limit` (`int`, 默认 `50`): 列表模式最大返回条数。

### 2.15 `memory_connector_status` — 查看外部同步连接器状态与游标账本
查看目标空间下的外部数据源连接器（`watch` / `git` / `github` / `feishu` / `cloudevents`）运行状态或单个连接器的增量游标账本（仅返回 `credential_ref` 环境变量引用与脱敏元数据，严禁泄露任何明文密钥）。
- `connector_id` (`str | None`): 目标连接器 ID；非空时读取连接器详情并按需附带游标列表，留空时列举目标空间连接器。
- `space_id` (`str | None`): 目标空间 ID（通过 `/mcp/{space_id}` 挂载时自动绑定路径空间）。
- `kind` (`str | None`): 列表模式下按连接器类型过滤（`watch`、`git`、`github`、`feishu`、`cloudevents`）。
- `status` (`str | None`): 列表模式下按连接器状态过滤（如 `active`、`paused`、`error`）。
- `include_cursors` (`bool`, 默认 `true`): 单连接器模式下是否附带游标账本（`GET /v1/connectors/{connector_id}/cursors`）。
- `cursor_status` (`str | None`): 单连接器模式下按游标状态过滤（`active`、`tombstoned`、`error`）。
- `limit` (`int`, 默认 `50`): 最大返回条数。

---

## 3. 核心工作流最佳实践

### 3.1 `mem://` 渐进式浏览（L0 -> L1 -> L2 省 Token 流程）
1. **L0 导航**：调用 `memory_browse(uri="mem://", list_children=True)` 或 `tier="L0"` 获取目录树与极简标题，定位相关主题路径。
2. **L1 概览**：仅对命中的路径调用 `memory_browse(uri="mem://...", tier="L1", list_children=False)`，确认是否包含所需决策依据。
3. **L2 下钻**：仅在需要完整原文、证据来源或精确参数时调用 `memory_browse(uri="mem://...", tier="L2")`。

### 3.2 四档 ACL 可见性与多 Harness 共享 `space_id`
- **四档可见性选择**：
  - `private`：个人工作习惯、私人备忘、敏感个人上下文（仅创建者 `user_id` 本人可见，管理员亦不可越权读取）。
  - `agent`：仅当前 Agent 标识（`agent_id`）专属的运行态记忆或工作草稿。
  - `team`：团队共享的架构规范、代码约定、项目踩坑记录（同空间授权成员、`owner` 或 `admin` 可见）。
  - `restricted`：受控敏感知识，仅具备匹配 `uri_path` 前缀显式 ACL 授权或 `admin` 角色的主体可见。
- **多 Harness 共享 `space_id` Playbook**：
  - 个人日常跨工具漫游：在 Cursor、Antigravity、Codex、OpenCode、Claude Code 中统一配置相同的 `MEMOHUB_SPACE_ID="personal:owner"` 与 `MEMOHUB_USER_ID="owner"`，并通过各自 `MEMOHUB_AGENT_ID` 区分来源（如 `cursor` / `codex`）。
  - 团队协作项目：切换或显式传入 `space_id="team:<project>"`，写入公共规范时使用 `visibility="team"`，个人笔记保持 `visibility="private"`。

### 3.3 双时间轴 `as_of` 回放与纠偏遗忘
- 查询历史认知时（例如「上个月发版前数据库选型结论是什么」），在 `memory_recall(..., as_of="2026-10-01T00:00:00Z")` 或 `memory_browse(..., as_of=...)` 中传入时间点。
- 当新决策推翻旧结论而自动抽取尚未失效旧条时，先用 `memory_recall` 查出旧 `memory_id`，再调 `memory_forget(memory_id=..., reason="superseded by new decision", valid_to=...)`；仅当用户要求彻底消除个人数据时，才使用 `memory_forget(subject_id=..., space_id=..., reason="gdpr_erasure")`。

---

## 4. 安全红线（必守）

1. **禁止明文密钥与 PII 写入共享空间**：严禁将明文密钥（API Key、数据库密码、私钥、Token）或个人敏感信息（PII：客户手机号/身份证号/银行卡号）写入 `team` 或 `restricted` 空间。尽管服务端 WriteGuard 会同步脱敏或拦截高置信 Prompt Injection（返回 `422`），客户端调用 `memory_retain` 前仍应主动剥离敏感凭据。
2. **禁止越权传参**：切勿伪造 `subject_id` 企图读取他人 `private` 记忆；服务端在 SQL `WHERE` 层与 PostgreSQL RLS 层强制执行租户与四档 ACL 隔离。
