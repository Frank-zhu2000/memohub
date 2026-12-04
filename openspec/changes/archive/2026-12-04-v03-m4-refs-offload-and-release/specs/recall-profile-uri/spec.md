# Spec Delta

## MODIFIED Requirements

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
