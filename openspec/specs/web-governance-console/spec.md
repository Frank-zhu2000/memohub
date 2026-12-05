# web-governance-console Specification

## Purpose
定义 MemoHub v1.0-M4 原生托管于 FastAPI `/console` 的零构建依赖「第 4 薄壳」轻量 Web 治理控制台：覆盖 6 大企业治理模块、深浅主题、`?embed=1` 宿主嵌入、零外网 CDN、安全头防 XSS 与严格薄壳 AST 边界。

## Requirements

### Requirement: 零构建零外网 CDN 的 FastAPI /console 第 4 薄壳
系统 SHALL 在 FastAPI 应用下原生托管 `/console`（含 `/console/` 与 `/console/assets/*`），全部前端资源由 `src/memohub/console/` 自包含提供，严禁引入 Node/Vite 构建步骤或任何外网 CDN 脚本/样式/字体链接。`src/memohub/console/` Python 路由层 MUST 仅提供静态/页面托管，严禁导入 `memohub.core`、`memohub.storage` 或数据库/Redis 驱动，并强制通过薄壳 AST 门禁。

#### Scenario: /console 与静态资源离线可访问且满足安全响应头与零 CDN 约束
- **WHEN** 客户端请求 `GET /console`、`GET /console/assets/console.css` 与 `GET /console/assets/console.js`
- **THEN** 系统 MUST 返回 HTTP `200`、合法 UTF-8 响应、`Content-Security-Policy`（仅允许 `'self'`）、`X-Content-Type-Options: nosniff`，且 HTML/CSS/JS 中 MUST 不含外网 `http(s)://` CDN 依赖

#### Scenario: /console 支持 ?embed=1 宿主嵌入模式与深浅主题切换
- **WHEN** 宿主应用通过 `GET /console?embed=1&theme=dark` 加载治理台
- **THEN** 页面 MUST 启用紧凑无顶栏嵌入布局（`data-embed="1"`）并允许深浅色 CSS 变量主题切换，且不在页面源码中硬编码任何密钥或明文凭据

### Requirement: 六大企业治理模块 100% 纯 /v1/* REST 交互
`/console` 治理控制台 SHALL 完整覆盖 6 大治理面板：空间/检索与 Reflect、团队审批队列、结构化槽位与四档 ACL、实体轻图与 Mermaid、被遗忘权 `dry_run`/正式擦除与 `DeletionCertificate` 核验、租户四维配额与五类成本看板。所有数据读取与操作 MUST 100% 通过浏览器 `fetch` 调用 `/v1/*` REST API 并透传 Bearer Token 与身份请求头（`X-Tenant-Id`/`X-User-Id`/`X-Agent-Id`/`X-Roles`），前端渲染 MUST 对用户输入与 API 文本执行 DOM 安全转义防范 XSS。

#### Scenario: 六大面板路由契约与纯 /v1/* 端点对齐
- **WHEN** 运行 `tests/test_v10_web_console.py` 校验 HTML 面板标识、JS API 绑定与完整交互烟雾流程
- **THEN** 6 大面板 MUST 全部存在且仅绑定真实 `/v1/*` REST 路径（含 `/recall`、`/reflect`、`/reviews`、`/slots`、`/acl`、`/graph`、`/erasure`、`/erasure-requests`、`/tenants/{id}/quotas`、`/tenants/{id}/usage`），且通过安全文本节点渲染无原始未转义注入风险

### Requirement: Memory Edit, Revision Rollback, Batch Re-Extract, And Scoped Key Governance Ops
MemoHub REST API and `/console` SHALL support manual memory editing (`PATCH /v1/memories/{memory_id}`), revision rollback (`POST /v1/memories/{memory_id}:rollback`), batch `prompt_version` re-extraction (`POST /v1/spaces/{space_id}/re-extract` defaulting to `dry_run=true`), and space-scoped API key management strictly under 4-tier ACL, `WriteGuard`, `memory_revisions` audit, and CSP/zero-XSS thin-shell guarantees.

#### Scenario: Manual memory edit and rollback preserve WriteGuard, ACL, and immutable revisions
- **WHEN** an authorized user updates a memory via `PATCH /v1/memories/{memory_id}` and subsequently invokes `POST /v1/memories/{memory_id}:rollback`
- **THEN** the edit MUST sanitize PII/reject injection via `WriteGuard`, recompute embeddings, and append a `memory_revisions` entry with before/after snapshots
- **AND** rollback MUST restore the prior text and append a rollback revision without deleting audit history
- **AND** unauthorized callers attempting to edit or roll back another user's `private` memory MUST be rejected with HTTP `403`.

#### Scenario: Batch re-extract previews by default and re-extracts matching prompt_version sources
- **WHEN** a caller invokes `POST /v1/spaces/{space_id}/re-extract` with `from_prompt_version="v1"` and `dry_run=true`
- **THEN** it MUST return matched memory/source counts with zero DB mutations
- **AND** when invoked with `dry_run=false`, it MUST re-extract authorized linked L0 sources under the current `prompt_version`.
