# thin-shells-api-mcp Specification

## Purpose

定义 MemoHub「1 厚内核 + 3 层薄壳」架构边界守护、REST `/v1/*` 与 `/compat/mem0/*` 契约、OpenAPI 快照同步、MCP 工具薄壳 + Agent Plugin `SKILL.md` 对齐以及 Claude Code 原生 Hook 薄插件（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: 薄壳 AST 架构边界门禁
`src/memohub/mcp_server/`、`src/memohub/proxy/`、`src/memohub/adapters/`、`src/memohub/console/`、`src/memohub/bash_shell/`、`src/memohub/cli.py`、`src/memohub/api/compat_mem0.py` 与 `plugins/*/scripts/` MUST 保持纯薄壳实现：经由 AST 静态检查确认禁止导入 `memohub.core`、`memohub.storage`、`sqlite3`、`sqlite_vec`、`psycopg`、`redis` 或 `jieba`，且禁止直接访问 `.repo` 属性。REST 路由 `src/memohub/api/app.py` MUST 统一委派业务、验签、守卫、缓存、加解密与存储逻辑给 `MemoHubEngine`。

#### Scenario: AST 门禁拦截薄壳直接导入内核或驱动
- **WHEN** 运行薄壳架构边界测试扫描 `mcp_server/`、`cli.py`、`compat_mem0.py` 与 Hook 脚本
- **THEN** 全部薄壳文件 MUST 零命中禁止导入前缀（含 `redis`）且零 `.repo` 直接访问

#### Scenario: 新增 Proxy 与多端适配器全部受 AST 边界门禁强制校验
- **WHEN** 运行扩展后的薄壳 AST 架构边界门禁扫描 `src/memohub/proxy/`、`src/memohub/adapters/`、`plugins/cursor/scripts/` 与 `plugins/codex/scripts/`
- **THEN** 所有新增 Python 薄壳文件 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis 驱动导入且零 `.repo` 访问

#### Scenario: 第 4 薄壳 src/memohub/console/ 受 AST 架构边界门禁强制校验
- **WHEN** 运行薄壳 AST 架构边界门禁扫描 `src/memohub/console/` 下全部 Python 模块
- **THEN** 所有模块 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis/jieba 导入且零 `.repo` 访问

#### Scenario: 新增虚拟文件薄壳 src/memohub/bash_shell/ 通过 AST 边界门禁
- **WHEN** 运行薄壳架构边界测试扫描 `src/memohub/bash_shell/` 下全部 Python 模块
- **THEN** 所有模块 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis/jieba 导入且零 `.repo` 访问

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、读写、画像、URI 与 `POST /v1/uri/grep`、资源 `GET/DELETE /v1/spaces/{space_id}/resources*`、标签 `GET /v1/spaces/{space_id}/tags`、治理/ACL/冷归档/被遗忘权证书/租户配额 `/v1/tenants/{tenant_id}/quotas` 与成本账单 `/v1/tenants/{tenant_id}/usage`、槽位、事件、审批、轻图、Dream 与 Reflect）、受鉴权 `/metrics` 及 `/compat/mem0/*` 端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 与 `401` 响应，所有 2xx 响应具备类型化 Schema，且 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

#### Scenario: OpenAPI 快照与实时应用严格同步
- **WHEN** 运行 `test_openapi_schema_completeness_and_checked_in_snapshot_sync`
- **THEN** `docs/openapi.json` MUST 与 `export_openapi_schema()` 完全一致，且所有标签、路径与响应模型均完整声明

#### Scenario: 新增审批与空间配置端点满足 OpenAPI 完整性与快照同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `reviews` 标签与新增路径
- **THEN** `docs/openapi.json` MUST 包含 `PATCH /v1/spaces/{space_id}/config`、`GET/POST /v1/spaces/{space_id}/reviews`、`GET /v1/spaces/{space_id}/reviews/{review_id}` 及 `:approve`/`:reject`/`:retract`/`:cancel` 路径与完整响应 Schema

#### Scenario: 新增轻图查询端点与 graph 标签满足 OpenAPI 同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `graph` 标签与 `GET /v1/spaces/{space_id}/graph` 路径
- **THEN** `docs/openapi.json` MUST 包含 `graph` 标签、`GET /v1/spaces/{space_id}/graph` 及 `GraphQueryResponse`/`EntityRecord`/`MemoryLink` 类型化响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增 Dream 整理端点与 dream 标签满足 OpenAPI 同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `dream` 标签与 `POST /v1/spaces/{space_id}/dream` 路径
- **THEN** `docs/openapi.json` MUST 包含 `dream` 标签、`POST /v1/spaces/{space_id}/dream` 及 `DreamRequest`/`DreamResponse` 类型化响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增 Reflect 问答端点与 reflect 标签满足 OpenAPI 同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `reflect` 标签与 `POST /v1/spaces/{space_id}/reflect` 路径
- **THEN** `docs/openapi.json` MUST 包含 `reflect` 标签、`POST /v1/spaces/{space_id}/reflect` 及 `ReflectRequest`/`ReflectResponse`/`ReflectCitation` 类型化响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增空间冷归档端点满足 OpenAPI 完整性与快照同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `governance` 标签与 `POST /v1/spaces/{space_id}/archive` 路径
- **THEN** `docs/openapi.json` MUST 包含 `POST /v1/spaces/{space_id}/archive` 及 `ArchiveRequest`/`ArchiveResponse` 类型化响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增被遗忘权与删除证书核验端点满足 OpenAPI 完整性与快照同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `governance` 标签与被遗忘权证书路径
- **THEN** `docs/openapi.json` MUST 包含 `POST /v1/subjects/{subject_id}/erasure`、`GET /v1/erasure-requests`、`GET /v1/erasure-requests/{request_id}` 与 `POST /v1/erasure-requests/{request_id}:verify` 及类型化响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增租户配额、成本账单与 /metrics 端点满足 OpenAPI 同步门禁
- **WHEN** 校验 OpenAPI Schema 中的租户配额、成本账单与 `/metrics` 路径
- **THEN** `docs/openapi.json` MUST 包含 `GET/PUT /v1/tenants/{tenant_id}/quotas`、`GET /v1/tenants/{tenant_id}/usage` 与 `GET /metrics` 及完整响应 Schema，并与实时 `app.openapi()` 字节级一致

#### Scenario: 新增 grep、resources 与 tags 端点满足 OpenAPI 完整性与快照同步门禁
- **WHEN** 运行 OpenAPI 完整性与快照同步校验
- **THEN** `docs/openapi.json` MUST 包含 `POST /v1/uri/grep`、`GET /v1/spaces/{space_id}/resources`、`DELETE /v1/spaces/{space_id}/resources/{resource_id}` 与 `GET /v1/spaces/{space_id}/tags` 及完整类型化请求/响应 Schema，并与实时 `app.openapi()` 字节级一致

### Requirement: MCP 工具薄壳与 SKILL.md 参数零漂移
`src/memohub/mcp_server/server.py` SHALL 通过纯 HTTP 转发注册 12 个 MCP 工具：`memory_profile`、`memory_recall`（扩展 `search_mode`、`tags`、`session_id`、`max_per_source`）、`memory_retain`（扩展 `task_type`、`tags`）、`memory_browse`、`memory_forget`（支持 `dry_run` 与 `issue_certificate`）、`memory_slot_get`、`memory_slot_set`、`memory_review_list`、`memory_review_decide`、`memory_reflect`、`memory_erasure_certificate`、`memory_grep`，严格遵守薄壳 AST 边界；`packages/agent-plugin/skills/memohub-memory/SKILL.md` MUST 记录全部 12 个工具及全部输入参数名。

#### Scenario: MCP 工具注册表与 SKILL.md 参数完全一致
- **WHEN** 运行 `test_skill_md_matches_registered_mcp_tools_without_drift`
- **THEN** 实时注册工具集合 MUST 精确等于 12 个工具，且每个工具的全部 JSON Schema 参数均在 `SKILL.md` 对应小节出现

#### Scenario: 新增审批 MCP 工具遵守纯 HTTP 薄壳 AST 边界
- **WHEN** 运行薄壳 AST 架构边界门禁并调用 `memory_review_list` 与 `memory_review_decide`
- **THEN** `src/memohub/mcp_server/server.py` MUST 保持零内核/存储导入与零 `.repo` 访问，且 `packages/agent-plugin/README.md` 同步更新为 12 个 MCP 工具

#### Scenario: 第 10 个 MCP 工具 memory_reflect 纯 HTTP 转发并默认只读
- **WHEN** 通过 MCP 客户端调用 `memory_reflect` 并运行薄壳 AST 架构边界门禁
- **THEN** `memory_reflect` MUST 纯 HTTP 转发至 `POST /v1/spaces/{space_id}/reflect`（默认 `save_as_observation=False`），且 `server.py` 零违反薄壳 AST 边界

#### Scenario: 第 11 个 MCP 工具 memory_erasure_certificate 与 memory_forget dry_run 纯 HTTP 转发
- **WHEN** 通过 MCP 客户端调用 `memory_forget(subject_id=..., dry_run=True)`、`memory_forget(subject_id=..., issue_certificate=True)` 及 `memory_erasure_certificate(request_id=..., verify=True)`
- **THEN** 工具 MUST 纯 HTTP 转发至 `/v1/subjects/{subject_id}/erasure` 与 `/v1/erasure-requests*` 端点并返回预览/签名证书/验签结果，且 `server.py` 保持薄壳 AST 边界零违规

#### Scenario: 第 12 个 MCP 工具 memory_grep 纯 HTTP 转发且 SKILL.md 零漂移
- **WHEN** 通过 MCP 客户端调用 `memory_grep` 并运行 `test_skill_md_matches_registered_mcp_tools_without_drift`
- **THEN** `memory_grep` MUST 纯 HTTP 转发至 `POST /v1/uri/grep`，实时注册工具集合 MUST 精确等于 12 个工具，且 `SKILL.md` 与 `packages/agent-plugin/README.md` 参数和工具数完全同步

### Requirement: Claude Code 原生 Hook 严格 Fail-Open 与 Windows UTF-8 兼容
`plugins/claude-code/` SHALL 通过 `SessionStart`、`UserPromptSubmit` 与 `Stop` 钩子实现零额外 Tool Call 的自动画像注入、前置召回与回合后捕获。当 MemoHub 服务不可达或超时时，Hook MUST 严格 Fail-Open（以退出码 `0` 静默放行、不阻塞主对话），且所有启动参数与文件读写 MUST 显式启用 `PYTHONUTF8=1`、UTF-8 编码与路径双引号。

#### Scenario: 后端离线时 Claude Code Hook 仍以退出码 0 放行
- **WHEN** `MEMOHUB_API_BASE` 指向不可达端口并触发 `SessionStart`、`UserPromptSubmit` 或 `Stop` 钩子
- **THEN** Hook 脚本 MUST 在超时边界内退出且退出码严格为 `0`

### Requirement: Thirteenth MCP Tool `memory_compact_context` And `/mcp/{space_id}` Path-Scoped Mounting
The thin MCP server shell (`src/memohub/mcp_server/server.py`) SHALL register `memory_compact_context` as its 13th tool forwarding exclusively over HTTP to `POST /v1/spaces/{space_id}/compact-context`, and its Streamable HTTP ASGI app SHALL accept `/mcp/{space_id}` path-scoped mounts that bind the request's default space and enforce Bearer or space-scoped API key authentication without violating thin-shell AST boundaries.

#### Scenario: MCP server exposes 13 tools including memory_compact_context and routes /mcp/{space_id}
- **WHEN** an MCP client connects via Streamable HTTP to `/mcp/team%3Aalpha` and calls `memory_compact_context` without an explicit `space_id`
- **THEN** the MCP thin shell MUST forward the request to `POST /v1/spaces/team%3Aalpha/compact-context`
- **AND** when a space-scoped Bearer token (`mh_sk_...`) for `team:alpha` is presented on `/mcp/team%3Abeta`, the request MUST be rejected with HTTP `403`.
