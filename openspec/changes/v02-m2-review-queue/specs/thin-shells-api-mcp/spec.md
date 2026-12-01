# Spec Delta

## MODIFIED Requirements

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、核心读写、画像、`mem://` URI、治理/ACL/擦除、Personal `.md` 同步、结构化槽位、业务事件，以及空间配置 `PATCH /v1/spaces/{space_id}/config` 与审批队列 `/v1/spaces/{space_id}/reviews*` 端点）及 `/compat/mem0/*` 兼容端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 安全方案与 `401` 响应，所有 2xx 响应 MUST 具备类型化 JSON Schema，OpenAPI 标签集合 MUST 纳入 `reviews`，且仓库检入的 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

#### Scenario: OpenAPI 快照与实时应用严格同步
- **WHEN** 运行 `test_openapi_schema_completeness_and_checked_in_snapshot_sync`
- **THEN** `docs/openapi.json` MUST 与 `export_openapi_schema()` 完全一致，且所有标签、路径与响应模型均完整声明

#### Scenario: 新增审批与空间配置端点满足 OpenAPI 完整性与快照同步门禁
- **WHEN** 校验 OpenAPI Schema 中的 `reviews` 标签与新增路径
- **THEN** `docs/openapi.json` MUST 包含 `PATCH /v1/spaces/{space_id}/config`、`GET/POST /v1/spaces/{space_id}/reviews`、`GET /v1/spaces/{space_id}/reviews/{review_id}` 及 `:approve`/`:reject`/`:retract`/`:cancel` 路径与完整响应 Schema

### Requirement: MCP 工具薄壳与 SKILL.md 参数零漂移
`src/memohub/mcp_server/server.py` SHALL 通过纯 HTTP 转发注册 9 个 MCP 工具：`memory_profile`、`memory_recall`、`memory_retain`、`memory_browse`、`memory_forget`、`memory_slot_get`、`memory_slot_set`、`memory_review_list`、`memory_review_decide`，继续严格遵守零 `memohub.core`/`memohub.storage`/驱动导入与零 `.repo` 访问的 AST 边界；`packages/agent-plugin/skills/memohub-memory/SKILL.md` MUST 为全部 9 个工具提供对应小节并以反引号记录所有输入参数名。

#### Scenario: MCP 工具注册表与 SKILL.md 参数完全一致
- **WHEN** 运行 `test_skill_md_matches_registered_mcp_tools_without_drift`
- **THEN** 实时注册工具集合 MUST 精确等于 9 个工具，且每个工具的全部 JSON Schema 参数均在 `SKILL.md` 对应小节出现

#### Scenario: 新增审批 MCP 工具遵守纯 HTTP 薄壳 AST 边界
- **WHEN** 运行薄壳 AST 架构门禁并调用 `memory_review_list` 与 `memory_review_decide`
- **THEN** `src/memohub/mcp_server/server.py` MUST 保持零内核/存储导入与零 `.repo` 访问，且 `packages/agent-plugin/README.md` 同步更新为 9 个 MCP 工具
