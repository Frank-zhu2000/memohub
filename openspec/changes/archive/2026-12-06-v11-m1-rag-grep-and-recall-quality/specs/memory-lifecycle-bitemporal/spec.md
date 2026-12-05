# memory-lifecycle-bitemporal Delta Specification

## ADDED Requirements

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
