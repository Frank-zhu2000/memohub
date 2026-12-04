# Spec Delta

## Purpose

定义 MemoHub v0.3-M4 超长工具日志符号化卸载（`mem://.../refs/*.md`）、ACL 隔离的安全转义 Mermaid 轻图视图以及 96 题 Q1–Q12 双语评测与 `v0.3.0` 发版门禁。

## ADDED Requirements

### Requirement: DB 唯一真相源的超长工具日志符号化卸载
当 `retain()` 收到 `kind="tool_log"` 或正文长度超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时，系统 MUST 先同步执行 `WriteGuard` 脱敏并将完整正文落入 L0 `memory_sources`（DB 为唯一真相源），随后仅生成紧凑索引摘要挂载至 `mem://.../refs/{source_id}.md`（Personal 模式同步投影至本地 `refs/{source_id}.md`），避免整段原始堆栈直接送入 LLM 抽取或向量化；`cascade_erase_subject` MUST 同步清理所有卸载引用与投影文件至零残留。

#### Scenario: 超长编译日志自动符号化卸载并在擦除后零残留
- **WHEN** 用户写入超过 `8000` 字符的含敏感密钥测试堆栈日志，随后按 `mem://.../refs/{source_id}.md` 读取并最终执行 `cascade_erase_subject`
- **THEN** 原始日志 MUST 脱敏存库、L1 仅保存紧凑引用摘要、`mem://` 与 Personal 本地投影可读脱敏内容，擦除后 DB 与本地 `refs/` 残留均为 0

### Requirement: ACL 隔离且防语法注入的 Mermaid 轻图视图
系统 SHALL 支持 `GET /v1/spaces/{space_id}/graph?format=mermaid` 与 `mem://.../graph.md` 输出严格经四档 SQL ACL 过滤的 Mermaid `flowchart LR` 关系图，并对实体与节点标签执行严格转义，防止特殊字符或恶意文本注入破坏 Mermaid 语法或泄露未授权私有节点。

#### Scenario: 含特殊字符实体安全转义且私有节点绝不出现在他人 Mermaid 视图中
- **WHEN** 空间内存在含方括号/引号的团队实体以及 Alice 的私有实体，Bob 请求 `GET /v1/spaces/team:eng/graph?format=mermaid`
- **THEN** 响应 MUST 返回合法可解析的 `flowchart LR` 文本、特殊字符已安全转义且零包含 Alice 私有实体
