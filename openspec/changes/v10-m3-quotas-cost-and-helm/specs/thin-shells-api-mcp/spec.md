# Spec Delta

## MODIFIED Requirements

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、读写、画像、URI、治理/ACL/冷归档/被遗忘权证书/租户配额 `/v1/tenants/{tenant_id}/quotas` 与成本账单 `/v1/tenants/{tenant_id}/usage`、槽位、事件、审批、轻图、Dream 与 Reflect）、受鉴权 `/metrics` 及 `/compat/mem0/*` 端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 与 `401` 响应，所有 2xx 响应具备类型化 Schema，且 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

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
