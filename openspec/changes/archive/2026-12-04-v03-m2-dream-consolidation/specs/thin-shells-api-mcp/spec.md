# Spec Delta

## MODIFIED Requirements

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、核心读写、画像、`mem://` URI、治理/ACL/擦除、Personal `.md` 同步、结构化槽位、业务事件、空间配置与审批队列、轻图查询 `GET /v1/spaces/{space_id}/graph` 及 Dream 整理触发 `POST /v1/spaces/{space_id}/dream`）及 `/compat/mem0/*` 兼容端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 安全方案与 `401` 响应，所有 2xx 响应 MUST 具备类型化 JSON Schema，OpenAPI 标签集合 MUST 纳入 `graph` 与 `dream`，且 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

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
