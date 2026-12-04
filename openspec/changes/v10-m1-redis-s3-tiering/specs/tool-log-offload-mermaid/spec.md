# Spec Delta

## MODIFIED Requirements

### Requirement: DB 唯一真相源的超长工具日志符号化卸载
当 `retain()` 收到 `kind="tool_log"` 或经 `WriteGuard` 脱敏后的正文长度超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时，系统 MUST 先同步执行 `WriteGuard` 脱敏/注入拦截并将完整脱敏正文落入 L0 `memory_sources`（DB 为唯一真相源），批抽阶段 MUST 跳过将该原始超长日志送入 LLM 抽取，仅生成紧凑索引摘要挂载至 `mem://.../refs/{source_id}.md`（遵守空间 `review_policy` 与擦除纪元屏障；Personal 模式在 `subject_sync_guard` 内同步投影脱敏全文至本地 `refs/{source_id}.md`）；当启用冷归档执行 `archive` 后，已卸载的超长 L0 日志支持加密转存至 S3 兼容对象存储，且 `mem://` L2 读取与 Personal 本地投影同步 MUST 经四档 SQL 源 ACL 与冷归档透明回填还原脱敏原文；`cascade_erase_subject` MUST 同步清理所有卸载引用、S3 归档密文、活跃主体 `DEK` 与本地 `refs/` 投影至零残留。

#### Scenario: 超长编译日志自动符号化卸载跳过 LLM 抽取并在擦除后零残留
- **WHEN** 用户写入超过 `8000` 字符的含敏感密钥测试堆栈日志并触发批抽，随后按 `mem://.../refs/{source_id}.md` 分别以 L0/L1/L2 读取，最终执行 `cascade_erase_subject`
- **THEN** 原始日志 MUST 脱敏存库、LLM `extract()` MUST 不被该超长日志调用、L1 仅保存紧凑摘要、L2 可读取脱敏原文且 Personal 本地 `refs/` 投影存在，擦除后 DB 全部 13 表与本地 `refs/` 残留均 MUST 严格为 `0`

#### Scenario: 私有超长工具日志在共享空间对 admin 与他人完全不可见
- **WHEN** Alice 在团队空间以 `visibility="private"` 写入 `kind="tool_log"` 日志并完成卸载，随后同租户 `admin` 与 Bob 尝试列举 `mem://.../refs/` 或读取该 URI
- **THEN** `admin` 与 Bob MUST 零命中该私有卸载摘要或 L2 原文

#### Scenario: 已卸载超长工具日志转入 S3 冷归档后 L2 读取仍透明返回完整脱敏正文
- **WHEN** 超长工具日志完成卸载生成 `mem://.../refs/{source_id}.md` 后执行空间 S3 加密冷归档，随后授权用户请求 `GET /v1/uri/read?uri=mem://.../refs/{source_id}.md&tier=L2`
- **THEN** 系统 MUST 从对象存储透明解密回填并返回完整脱敏日志全文，且擦除主体后对象存储密文与数据库索引同步归零
