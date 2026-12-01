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
`POST /v1/spaces/{space_id}/retain` MUST 同步写入 L0 `memory_sources`（`extract_status='pending'`）并立即返回 HTTP `202` 与 `operation_id`，禁止同步插入占位 L1 事实。批抽过程 MUST 满足：
- L0 幂等：`(tenant_id, space_id, subject_id, content_hash)` 命中已有源时复用原 `source_id` 并返回 `deduplicated=True`；
- L1 事实去重：规范化文本 MD5 命中已有活跃事实时执行 `proof_count += 1` 与追加 `memory_provenance`，不插重复行；
- UUID→整数防幻觉映射：批抽 Prompt 仅向 LLM 暴露既有活跃事实的 `1..N` 整数编号，后端严格校验索引范围后映射回真实 UUID，忽略越界或非整数索引；
- 并发擦除屏障：擦除进行中或擦除纪元变更时，在途批抽 MUST 中止提交且不复活已擦除主体数据。

#### Scenario: 重复提交相同内容命中 L0 幂等去重
- **WHEN** 同一主体在同空间两次提交相同正文
- **THEN** 第二次请求 MUST 复用首次 `source_id`、标记 `deduplicated=True` 且不重复入队

#### Scenario: 越界整数索引不会误失效真实记忆
- **WHEN** LLM 抽取结果中 `invalidate_indices` 或 `supersedes_indices` 包含超出 `1..N` 的编号或非整数值
- **THEN** `BufferWorker` MUST 静默忽略非法索引且不影响其他合法事实落库

### Requirement: 双时间轴冲突自动失效与历史 as_of 回放
新事实通过 `supersedes_indices` 或 `invalidate_indices` 触发旧事实失效时，旧事实 MUST 设置 `valid_to = 新事实.valid_from`、`expired_at = utc_now()`、`status = 'invalidated'`、`version += 1` 并写入 `memory_revisions`。查询语义 MUST 严格区分：
- 默认查询（`as_of is None`）：仅返回 `status = 'active' AND valid_to IS NULL`；
- 历史回放（`as_of = T`）：返回 `status != 'deleted' AND valid_from <= T AND (valid_to IS NULL OR valid_to > T)`。

#### Scenario: 默认召回不返回已失效旧事实且 as_of 精确命中历史时刻
- **WHEN** 事实 F1（`valid_from=T1`）在时刻 `T2` 被事实 F2 取代
- **THEN** 默认召回 MUST 仅返回 F2 不返回 F1，而指定 `as_of=T1+1h`（早于 `T2`）的历史回放 MUST 精确返回 F1
