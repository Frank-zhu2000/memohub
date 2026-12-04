# Spec Delta

## MODIFIED Requirements

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、核心读写、画像、`mem://` URI、治理/ACL/擦除、Personal `.md` 同步、结构化槽位、业务事件、空间配置与审批队列、轻图查询 `GET /v1/spaces/{space_id}/graph`、Dream 整理触发 `POST /v1/spaces/{space_id}/dream` 及下钻推理问答 `POST /v1/spaces/{space_id}/reflect`）及 `/compat/mem0/*` 兼容端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 安全方案与 `401` 响应，所有 2xx 响应 MUST 具备类型化 JSON Schema，OpenAPI 标签集合 MUST 纳入 `graph`、`dream` 与 `reflect`，且 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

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

### Requirement: MCP 工具薄壳与 SKILL.md 参数零漂移
`src/memohub/mcp_server/server.py` SHALL 通过纯 HTTP 转发注册 10 个 MCP 工具：`memory_profile`、`memory_recall`、`memory_retain`、`memory_browse`、`memory_forget`、`memory_slot_get`、`memory_slot_set`、`memory_review_list`、`memory_review_decide`、`memory_reflect`，继续严格遵守零 `memohub.core`/`memohub.storage`/驱动导入与零 `.repo` 访问的 AST 边界；`packages/agent-plugin/skills/memohub-memory/SKILL.md` MUST 为全部 10 个工具提供对应小节并以反引号记录所有输入参数名。

#### Scenario: MCP 工具注册表与 SKILL.md 参数完全一致
- **WHEN** 运行 `test_skill_md_matches_registered_mcp_tools_without_drift`
- **THEN** 实时注册工具集合 MUST 精确等于 10 个工具，且每个工具的全部 JSON Schema 参数均在 `SKILL.md` 对应小节出现

#### Scenario: 新增审批 MCP 工具遵守纯 HTTP 薄壳 AST 边界
- **WHEN** 运行薄壳 AST 架构门禁并调用 `memory_review_list` 与 `memory_review_decide`
- **THEN** `src/memohub/mcp_server/server.py` MUST 保持零内核/存储导入与零 `.repo` 访问，且 `packages/agent-plugin/README.md` 同步更新为 10 个 MCP 工具

#### Scenario: 第 10 个 MCP 工具 memory_reflect 纯 HTTP 转发并默认只读
- **WHEN** 通过 MCP 客户端调用 `memory_reflect` 并运行薄壳 AST 架构门禁
- **THEN** `memory_reflect` MUST 纯 HTTP 转发至 `POST /v1/spaces/{space_id}/reflect`（默认 `save_as_observation=False`），且 `server.py` 零违反薄壳 AST 边界
