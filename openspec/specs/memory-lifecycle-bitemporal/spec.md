# memory-lifecycle-bitemporal Specification

## Purpose

定义 MemoHub 写入前安全守卫（WriteGuard）、云端抽取与商用向量路由（ModelRouter）、DB-backed `Per-User Buffer` 批抽与防幻觉映射，以及双时间轴冲突失效与历史回放能力（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: 同步前置 WriteGuard 脱敏与注入拦截
任何经由 `retain()` 或结构化槽位/事件接口进入系统的文本，在落 L0 `memory_sources` 或写入记忆前 MUST 先同步执行 `WriteGuard.inspect_and_redact()`：
- 命中 45+ 密钥与中文 PII 规则时，默认自动替换为 `[REDACTED_<TYPE>]` 并记录 `pii_redacted=True` 与 `matched_rules` 审计信息后放行；
- 命中高置信 Prompt Injection 且 `MEMOHUB_BLOCK_PROMPT_INJECTION=true`（默认）时，MUST 抛出 `WriteBlockedError`（REST 映射为 HTTP `422`）并阻止落库；
- 仅当 `MEMOHUB_BLOCK_PROMPT_INJECTION=false` 时，允许降级标记 `trust_level="untrusted"` 落 L0，且 MUST NOT 污染正常 L1 事实或 `user_profiles`。

#### Scenario: 中文 PII 自动脱敏放行
- **WHEN** 调用 `retain()` 提交含手机号、身份证号或 API Key 的文本
- **THEN** 系统 MUST 将敏感字段替换为 `[REDACTED_<TYPE>]` 后写入 `memory_sources` 并返回 `pii_redacted=True`

#### Scenario: 高置信 Prompt Injection 硬拦截
- **WHEN** 默认配置下提交包含提示词注入指令的文本
- **THEN** 系统 MUST 抛出 `WriteBlockedError`（HTTP `422`）且 `memory_sources` 不新增记录

### Requirement: 云端小模型与商用 Embedding 快速失败契约
真实 `ModelRouter` 统一走 OpenAI 兼容接口调用云端小模型与商用 Embedding；当缺少 `MEMOHUB_LLM_API_KEY` 或 `MEMOHUB_EMBEDDING_API_KEY` 时 MUST 抛出 `ConfigurationError`（REST 映射为 HTTP `503`），严禁静默回退全 0 假向量或免向量降级。`NO_PROXY` 中包含 CIDR（如 `::1/128`）或回环地址时 MUST 保持健壮兼容。

#### Scenario: 缺失模型密钥时快速失败
- **WHEN** 未配置 `MEMOHUB_LLM_API_KEY` 或 `MEMOHUB_EMBEDDING_API_KEY` 并触发真实抽取或向量化
- **THEN** `ModelRouter` MUST 抛出 `ConfigurationError`，不写入任何全 0 伪向量

### Requirement: DB-backed Per-User Buffer 批抽、双层去重与 UUID→整数映射
`POST /v1/spaces/{space_id}/retain` MUST 同步写入 L0 `memory_sources`（`extract_status='pending'`）并返回 HTTP `202` 与 `operation_id`。批抽 MUST 保证 L0/L1 双层 MD5 去重、并发擦除纪元屏障，以及仅向 LLM 暴露既有活跃事实 `1..N` 与主体活跃槽位 `S1..SK` 的整数映射（后端校验并忽略越界编号）。命中空间 `review_policy` 的非私有共享事实与所有合法 `slot_proposals` 冲突提案 MUST 分流写入 `review_queue`；直接落库的 L1 事实 MUST 同步抽取可见性桶隔离的轻量实体及 `entity_cooccurrence`/`causal`/`supersedes` 链接。

#### Scenario: 重复提交相同内容命中 L0 幂等去重
- **WHEN** 同一主体在同空间两次提交相同正文
- **THEN** 第二次请求 MUST 复用首次 `source_id`、标记 `deduplicated=True` 且不重复入队

#### Scenario: 越界整数索引不会误失效真实记忆
- **WHEN** LLM 抽取结果中 `invalidate_indices` 或 `supersedes_indices` 包含超出 `1..N` 的编号或非整数值
- **THEN** `BufferWorker` MUST 静默忽略非法索引且不影响其他合法事实落库

#### Scenario: 对话抽取命中活跃槽位冲突时生成 review_queue 提案而非覆写槽位
- **WHEN** 主体存在活跃槽位 `account.tier="pro"`（v1），用户通过普通对话 `retain` 说出“我的账号等级已经降级成 free 了”并触发批抽
- **THEN** `memory_slots` 中 `account.tier` MUST 仍保持 `"pro"`（v1）不变，且 `review_queue` MUST 新增一条绑定 `expected_version=1`、建议新值 `"free"` 的 `pending` 槽位更新提案

#### Scenario: 越界 S-index 槽位提案被安全丢弃
- **WHEN** LLM 抽取响应中 `slot_proposals` 引用了不在 `S1..SK` 范围内的 `slot_index`（如 `99` 或字符串）
- **THEN** `BufferWorker` MUST 丢弃该非法提案，不报错中断批抽也不产生脏 `review_queue` 记录

#### Scenario: 空间 review_policy 命中时非私有共享事实入队审批而不直写索引
- **WHEN** 团队空间 `review_policy="restricted_only"`，普通非审批成员通过 `retain` 提交 `visibility="restricted"` 知识并完成批抽
- **THEN** 抽取出的 L1 事实 MUST 写入 `review_queue(kind='memory_item', status='pending')`，`memory_items` 与共享 `user_profiles` MUST 不新增该内容

#### Scenario: 批抽落库时按可见性桶自动构建实体与因果演进链接
- **WHEN** 批抽产生带 `entities` 与合法 `causal_parent_indices`/`supersedes_indices` 的新 L1 事实并直接落库
- **THEN** 系统 MUST 在与该事实相同的可见性桶内写入 `entities` 与 `memory_links`，且越界 `causal_parent_indices` MUST 被安全忽略

### Requirement: 双时间轴冲突自动失效与历史 as_of 回放
新事实通过 `supersedes_indices` 或 `invalidate_indices` 触发旧事实失效时，旧事实 MUST 设置 `valid_to = 新事实.valid_from`、`expired_at = utc_now()`、`status = 'invalidated'`、`version += 1` 并写入 `memory_revisions`。查询语义 MUST 严格区分：
- 默认查询（`as_of is None`）：仅返回 `status = 'active' AND valid_to IS NULL`；
- 历史回放（`as_of = T`）：返回 `status != 'deleted' AND valid_from <= T AND (valid_to IS NULL OR valid_to > T)`。

#### Scenario: 默认召回不返回已失效旧事实且 as_of 精确命中历史时刻
- **WHEN** 事实 F1（`valid_from=T1`）在时刻 `T2` 被事实 F2 取代
- **THEN** 默认召回 MUST 仅返回 F2 不返回 F1，而指定 `as_of=T1+1h`（早于 `T2`）的历史回放 MUST 精确返回 F1

### Requirement: Retain 支持 task_type 分流与受控实体标签
`RetainRequest` SHALL 新增可选向后兼容字段 `task_type: Literal["memory", "rag_only"] = "memory"` 与 `tags: list[str] = []`。默认 `task_type="memory"` 保持既有异步批抽语义；`task_type="rag_only"` 路由至文档分块与向量/FTS 索引链路。每条源或资源最多附带 5 个规范化小写标签（长度 `1..64`），超限或含非法控制字符 MUST 返回 HTTP `422`。

#### Scenario: 超出 5 个标签或含非法标签时返回 HTTP 422
- **WHEN** 调用 `POST /v1/spaces/{space_id}/retain` 传入 6 个互异标签或超长（>64 字符）标签
- **THEN** 系统 MUST 拒绝写入并返回 HTTP `422`

#### Scenario: task_type 缺省时 100% 保持 v1.0.0 既有行为
- **WHEN** 客户端按 v1.0.0 契约调用 `POST /v1/spaces/{space_id}/retain` 且不传 `task_type` 与 `tags`
- **THEN** 系统 MUST 默认按 `task_type="memory"` 执行异步 L0 写入并返回 `202` 与既有响应结构

### Requirement: 基于 external_ref 的长会话前缀 Diff 增量去重
当同一 `(tenant_id, space_id, subject_id, external_ref)` 在 `task_type="memory"` 下连续提交增长型完整会话文本，且新脱敏正文严格以最近一次活跃源的脱敏正文为前缀时，系统 MUST 仅对新增尾部增量内容执行抽取入队并在元数据标记 `prefix_diff_applied=True`；正文完全一致时命中既有幂等去重返回 `deduplicated=True`。

#### Scenario: 长会话连续提交增长型全文时仅抽取新增前缀 Diff 增量
- **WHEN** 同一主体携相同 `external_ref="sess-42"` 首次提交 `"User: 你好\nAssistant: 你好"`，随后第二次提交 `"User: 你好\nAssistant: 你好\nUser: 我偏好深色主题"`
- **THEN** 第二次 `retain` MUST 仅提取新增尾部 `"User: 我偏好深色主题"` 入队抽取并记录前缀 Diff 元数据，不重复抽取首轮已处理内容

### Requirement: 混合稳健双时间轴抽取、引导提示与低置信冲突保底
系统 SHALL 支持请求级 `supporting_context` / `speaker_role` 与空间级 `extraction_guide` / `ontology` / `profile_template` 配置。抽取阶段 MUST 识别 Agent/Assistant 确认事实（记录 `speaker_role="assistant"`）与临时事件 `valid_to`；当冲突候选置信度低于空间阈值（默认 `0.75`）时，MUST 保守降级为 `ADD` 而非失效旧事实；支持 `LinkType.EXTENDS` 与 `LinkType.DERIVES` 边，非私有桶低置信 `derives` 推断（`< 0.70`）MUST 自动路由进 `review_queue`。

#### Scenario: 低置信冲突保守降级为 ADD 且低置信高阶推断进入审批队列
- **WHEN** 抽取结果携带低置信度（`0.55`）的 `supersedes_indices` 冲突候选，或在团队空间产出低置信度（`0.60`）的 `derives` 推断事实
- **THEN** 原活跃事实 MUST 保持 `active` 不被误杀，新事实以 `ADD` 形态保留并附 `extends` 边；团队空间低置信 `derives` 事实 MUST 写入 `review_queue` 等待审批而不污染活跃索引
