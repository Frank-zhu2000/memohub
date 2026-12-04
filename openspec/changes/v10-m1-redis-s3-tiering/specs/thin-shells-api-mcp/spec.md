# Spec Delta

## MODIFIED Requirements

### Requirement: 薄壳 AST 架构边界门禁
`src/memohub/mcp_server/`、`src/memohub/proxy/`、`src/memohub/adapters/`、`src/memohub/cli.py`、`src/memohub/api/compat_mem0.py` 与 `plugins/*/scripts/` MUST 保持纯薄壳实现：经由 AST 静态检查确认禁止导入 `memohub.core`、`memohub.storage`、`sqlite3`、`sqlite_vec`、`psycopg`、`redis` 或 `jieba`，且禁止直接访问 `.repo` 属性。REST 路由 `src/memohub/api/app.py` MUST 统一委派业务、验签、守卫、缓存、加解密与存储逻辑给 `MemoHubEngine`。

#### Scenario: AST 门禁拦截薄壳直接导入内核或驱动
- **WHEN** 运行薄壳架构边界测试扫描 `mcp_server/`、`cli.py`、`compat_mem0.py` 与 Hook 脚本
- **THEN** 全部薄壳文件 MUST 零命中禁止导入前缀（含 `redis`）且零 `.repo` 直接访问

#### Scenario: 新增 Proxy 与多端适配器全部受 AST 边界门禁强制校验
- **WHEN** 运行扩展后的薄壳 AST 架构边界门禁扫描 `src/memohub/proxy/`、`src/memohub/adapters/`、`plugins/cursor/scripts/` 与 `plugins/codex/scripts/`
- **THEN** 所有新增 Python 薄壳文件 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis 驱动导入且零 `.repo` 访问

### Requirement: REST API、Mem0 兼容层与 OpenAPI 快照同步
系统 SHALL 提供完整类型化的 `/v1/*` REST API（含健康检查、核心读写、画像、`mem://` URI、治理/ACL/擦除/空间冷归档 `POST /v1/spaces/{space_id}/archive`、Personal `.md` 同步、结构化槽位、业务事件、空间配置与审批队列、轻图查询 `GET /v1/spaces/{space_id}/graph`、Dream 整理触发 `POST /v1/spaces/{space_id}/dream` 及下钻推理问答 `POST /v1/spaces/{space_id}/reflect`）及 `/compat/mem0/*` 兼容端点。`/v1/*` 路由 MUST 声明 `BearerAuth` 安全方案与 `401` 响应，所有 2xx 响应 MUST 具备类型化 JSON Schema，OpenAPI 标签集合 MUST 纳入 `graph`、`dream` 与 `reflect`（`POST /v1/spaces/{space_id}/archive` 归入 `governance` 标签），且 `docs/openapi.json` MUST 与实时 `app.openapi()` 字节级一致。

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
