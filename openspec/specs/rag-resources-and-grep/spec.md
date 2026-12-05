# rag-resources-and-grep Specification

## Purpose
定义 MemoHub 独立双模文档资源库（`memory_resources` / `resource_chunks`）、`rag_only` 确定性标题与代码围栏分块、受四档 SQL ACL 与 PostgreSQL `FORCE RLS` 下推的防 ReDoS `POST /v1/uri/grep`、受控小写标签体系以及跨平台纯 HTTP 虚拟文件薄壳 `memohub-bash` 契约。

## Requirements

### Requirement: 独立双模文档资源库与 rag_only 确定性分块
系统 SHALL 提供独立于 `memory_items` 的双模文档资源存储（`memory_resources` 与 `resource_chunks`），不计入 `max_active_memories` 配额且不触发 `DreamWorker` 归纳。当 `retain()` 指定 `task_type="rag_only"` 时，系统 MUST 同步执行 `WriteGuard`、跳过 LLM 事实抽取、按标题与代码围栏切块并记录 1-based `start_line`/`end_line`、`jieba` 分词与商用 Embedding 入库，并预留 `media_type`/`attachment_uri`/`source_connector`/`external_etag` 扩展列，同时提供受 ACL 校验的资源列举与删除接口。

#### Scenario: rag_only 入库跳过 LLM 抽取并保留精确行号与脱敏
- **WHEN** 授权用户调用 `POST /v1/spaces/{space_id}/retain` 传入 `task_type="rag_only"` 及含多级标题、代码块与敏感 API Key 的 Markdown 文档
- **THEN** 系统 MUST 同步脱敏敏感 Key、零调用事实抽取 LLM、仅调用商用 Embedding 将切块（含 `start_line`/`end_line` 与 `uri_path=mem://resources/...`）写入 `memory_resources` 与 `resource_chunks`，且 `memory_items` 行数保持不变

#### Scenario: rag_only 遇到 Prompt Injection 或越权删除返回 422 / 403
- **WHEN** 请求向 `rag_only` 提交高置信提示注入文本，或非授权成员尝试删除他人 `private` 资源
- **THEN** 提示注入 MUST 被 `WriteGuard` 拦截返回 HTTP `422`；越权删除 MUST 返回 HTTP `403` 且目标资源与切块保持不变

### Requirement: 受四档 SQL ACL 与 FORCE RLS 下推的 POST /v1/uri/grep
系统 SHALL 提供 `POST /v1/uri/grep`，在 `mem://` 指定 `uri_prefix` 下对授权可见的 `memory_items`、`resource_chunks`、`refs/*.md` 与 `memory_slots` 执行子串或正则匹配，返回 `uri`、`kind`、`start_line`、`end_line`、`snippet` 与 `match_count`。所有候选读取 MUST 在 SQL `WHERE` 层下推租户隔离、四档 ACL 与 PG `FORCE RLS`，并内置模式长度/复杂度护栏与时间预算防 ReDoS，非法正则或路径穿越 MUST 返回 HTTP `422`。

#### Scenario: grep 严格执行四档 SQL ACL 且零泄露未授权内容
- **WHEN** 共享空间存在 Alice 的 `private` 记忆/资源（含关键词 `ALPHA_SECRET`）与团队 `team` 资源（含 `ALPHA_TEAM`），同租户 `admin` 调用 `POST /v1/uri/grep` 搜索 `ALPHA_`
- **THEN** 返回结果 MUST 仅包含授权可见的 `ALPHA_TEAM` 命中项及准确行号，绝对不得包含 Alice 的 `private` 内容（越权泄露严格为 `0`）

#### Scenario: grep 拒绝非法正则、超长模式与路径穿越
- **WHEN** 调用 `POST /v1/uri/grep` 传入非法正则表达式、超长/灾难性嵌套量词模式或包含 `..` 的 `uri_prefix`
- **THEN** 系统 MUST 拒绝执行并返回 HTTP `422`，不阻塞事件循环

### Requirement: mem://resources/ 与 mem://timeline/ 渐进浏览
系统 SHALL 将授权可见的 `memory_resources` 挂载至 `mem://resources/`（支持 L0 摘要、L1 大纲与 L2 正文/行区间读取），并在 `mem://timeline/` 下提供按日期（`YYYY-MM-DD`）分组的授权记忆与资源目录索引（支持 `as_of` 历史视图），全程遵循四档 SQL ACL 与路径穿越防护。

#### Scenario: 授权调用者渐进浏览 mem://resources/ 与 mem://timeline/
- **WHEN** 空间内已写入多个日期的记忆与 `rag_only` 资源，调用者分别调用 `GET /v1/uri/ls` 浏览 `mem://resources/` 与 `mem://timeline/` 并读取 L0/L1/L2
- **THEN** 系统 MUST 返回按日期聚合的目录节点与对应分层摘要/正文，且仅包含当前调用者获授权的条目

### Requirement: 跨平台零内核虚拟文件薄壳 memohub-bash
系统 SHALL 提供纯 Python HTTP 薄壳 `src/memohub/bash_shell/` 及 CLI 命令（`memohub fs`、`memohub grep`、`memohub-bash`），无需 FUSE/NFS 内核挂载即可支持 `ls`、`tree`、`cat` 与 `grep` 访问 `mem://`：无精确/正则标志的 `grep` 默认走语义混合召回 `/recall`，携带 `-F`/`-E`/`-n` 等标志时直通 `POST /v1/uri/grep`，且全模块 MUST 通过薄壳 AST 架构边界门禁。

#### Scenario: memohub-bash 路由语义 grep 与精确 grep 且严格通过 AST 门禁
- **WHEN** 通过 `memohub-bash` 分别执行 `grep "部署偏好"` 与 `grep -E "prod\.region" mem://` 并运行薄壳 AST 门禁测试
- **THEN** 前者 MUST 仅发起 `POST /v1/spaces/{space_id}/recall`，后者 MUST 发起 `POST /v1/uri/grep(regex=True)`，且 `src/memohub/bash_shell/` MUST 零违规通过 AST 检查
