# tool-log-offload-mermaid Specification

## Purpose
定义 MemoHub v0.3-M4 超长工具日志符号化卸载（`mem://.../refs/*.md`）、ACL 隔离的安全转义 Mermaid 轻图视图以及 96 题 Q1–Q12 双语评测与 `v0.3.0` 发版门禁。

## Requirements

### Requirement: DB 唯一真相源的超长工具日志符号化卸载
当 `retain()` 收到 `kind="tool_log"` 或脱敏正文超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时，系统 MUST 同步经 `WriteGuard` 落库 L0 `memory_sources`，批抽阶段跳过 LLM 抽取并生成索引摘要挂载至 `mem://.../refs/{source_id}.md`（Personal 同步投影至 `refs/`）；启用冷归档后已卸载日志可加密转存 S3，L2 读取与投影同步 MUST 经 SQL 源 ACL 透明解密回填，擦除后 13 表、S3、`DEK` 与本地 `refs/` 残留均 MUST 为 0。

#### Scenario: 超长编译日志自动符号化卸载跳过 LLM 抽取并在擦除后零残留
- **WHEN** 用户写入超过 `8000` 字符的含敏感密钥测试堆栈日志并触发批抽，随后按 `mem://.../refs/{source_id}.md` 分别以 L0/L1/L2 读取，最终执行 `cascade_erase_subject`
- **THEN** 原始日志 MUST 脱敏存库、LLM `extract()` MUST 不被该超长日志调用、L1 仅保存紧凑摘要、L2 可读取脱敏原文且 Personal 本地 `refs/` 投影存在，擦除后 DB 全部 13 表与本地 `refs/` 残留均 MUST 严格为 `0`

#### Scenario: 私有超长工具日志在共享空间对 admin 与他人完全不可见
- **WHEN** Alice 在团队空间以 `visibility="private"` 写入 `kind="tool_log"` 日志并完成卸载，随后同租户 `admin` 与 Bob 尝试列举 `mem://.../refs/` 或读取该 URI
- **THEN** `admin` 与 Bob MUST 零命中该私有卸载摘要或 L2 原文

#### Scenario: 已卸载超长工具日志转入 S3 冷归档后 L2 读取仍透明返回完整脱敏正文
- **WHEN** 超长工具日志完成卸载生成 `mem://.../refs/{source_id}.md` 后执行空间 S3 加密冷归档，随后授权用户请求 `GET /v1/uri/read?uri=mem://.../refs/{source_id}.md&tier=L2`
- **THEN** 系统 MUST 从对象存储透明解密回填并返回完整脱敏日志全文，且擦除主体后对象存储密文与数据库索引同步归零

### Requirement: ACL 隔离且防语法注入的 Mermaid 轻图视图
系统 SHALL 支持 `GET /v1/spaces/{space_id}/graph?format=mermaid`（默认 `format=json` 保持兼容，非法 `format` 返回 HTTP `422`）与虚拟路径 `mem://.../graph.md` 输出严格经四档 SQL ACL 与 `as_of` 过滤的 Mermaid `flowchart LR` 关系图，使用确定性安全节点 ID（`E1..Ek` / `M1..Mn`）并对全部实体与节点标签执行严格转义（转义引号、括号、换行、分号、竖线与指令字符），防止特殊字符或恶意文本注入破坏 Mermaid 语法或泄露未授权私有节点。

#### Scenario: 含特殊字符实体安全转义且私有节点绝不出现在他人 Mermaid 视图中
- **WHEN** 空间内存在含方括号/引号/换行/注入指令的团队实体以及 Alice 的私有实体，Bob 请求 `GET /v1/spaces/team:eng/graph?format=mermaid` 与 `GET /v1/uri/read?space_id=team:eng&uri=mem://team/eng/graph.md&tier=L1`
- **THEN** 响应 MUST 返回合法可解析的 `flowchart LR` 文本、恶意注入字符已安全转义且零包含 Alice 私有实体
