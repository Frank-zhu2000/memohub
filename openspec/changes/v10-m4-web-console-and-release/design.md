# Design: v10-m4-web-console-and-release

## Context

`v1.0-M1`、`v1.0-M2` 与 `v1.0-M3` 已完整构建 MemoHub 企业级存储与治理后端（16 张双模对称表 + PG 16 `FORCE RLS`、可插拔 Redis 热缓存/分布式锁/Lua QPS 限流、KMS 信封加密 + S3/MinIO 密文冷归档、RTBF `dry_run` + DEK 销毁 + 零残留回扫 + `HMAC-SHA256` 证书、四维配额 `429` + 五类成本账本 + 受鉴权 `/metrics` + 零外部 subchart Helm Chart）。`v1.0-M4` 完成最后两块拼图——零构建第 4 薄壳 Web 治理控制台 `/console` 与 128 题 `Q1–Q16` 基准评测——并执行 `memohub-cloud` 全栈实机验收与 `v1.0.0` 正式发版。

## Goals / Non-Goals

- **Goals**:
  - `src/memohub/console/` 原生 FastAPI 路由（`build_console_router()`）托管 `/console` 与 `/console/assets/{asset_name}`，零 Node/Vite 构建、零外网 CDN、支持深浅主题与 `?embed=1`；
  - 6 大企业治理模块 100% 通过浏览器 `fetch` 调用真实 `/v1/*` REST API，默认启用安全响应头（`Content-Security-Policy`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`）并全程使用 DOM 文本节点/安全编码渲染杜绝 XSS；
  - `src/memohub/console/` 纳入 `tests/test_thin_shell_boundaries.py` AST 静态门禁；
  - 128 题 `evals/q1_q16_benchmark.json`（`Q1–Q16` 16 类别 × 8 题）作为 `memohub eval` 默认数据集，保持 96/64/40 向后兼容；
  - 全仓版本同步至 `1.0.0`，CI 升级为 128/96/64/40 + Helm 门禁，沉淀 `docs/reports/v1.0-eval-and-release-report.md` 与 `tests/test_v10_release_acceptance.py`。
- **Non-Goals**:
  - 不引入 React/Vue/Next.js/Tailwind CDN 或在 `Dockerfile` 增加 Node 构建阶段；
  - 不在 `/console` 中增加任何绕过 `/v1/*` API 的直连存储接口；
  - 不修改既有 `q1_q5`、`q1_q8`、`q1_q12` 基准题目内容。

## Decisions

### 1. 第 4 薄壳 `/console` 架构（`src/memohub/console/`）
- **目录结构**：
  - `src/memohub/console/__init__.py` & `src/memohub/console/router.py`：提供 `build_console_router() -> APIRouter`（注册 `GET /console`、`GET /console/`、`GET /console/assets/{asset_name}`，均设为 `include_in_schema=False` 以保持 `/v1/*` 与 `/compat/mem0/*` + `/health` + `/metrics` OpenAPI 契约纯净稳定，同时通过 `tests/test_v10_web_console.py` 强制验证所有路由、资产与安全头）。
  - `src/memohub/console/static/index.html`、`console.css`、`console.js`：现代原生 ES Module（`type="module"`），零外网 URL，内置简洁高辨识度暗/亮双色主题（`--bg`/`--surface`/`--ink`/`--accent`），内置身份上下文连接栏（Base URL 默认当前源、Bearer Token 仅存于 `sessionStorage` 绝不写盘或硬编码、`X-Tenant-Id`/`X-User-Id`/`X-Agent-Id`/`X-Roles`、`space_id`、`subject_id`）。
  - **路径穿越与安全头防护**：`/console/assets/{asset_name}` 采用显式静态白名单字典（仅允许 `console.css`、`console.js`），严禁拼接任意路径，杜绝目录穿越；非嵌入态下发 `X-Frame-Options: DENY` 与 `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'`，当 `?embed=1` 时将 `frame-ancestors` 调整为 `'self'` 供同源宿主 iframe 嵌入且省略 `X-Frame-Options: DENY`。
  - **6 大治理面板（全部严格绑定真实 `/v1/*` 路径）**：
    1. `panel-explore`：**空间浏览 / 检索 / Reflect**（`GET /v1/uri/ls`、`GET /v1/uri/read`、`POST /v1/spaces/{space_id}/recall`、`POST /v1/spaces/{space_id}/reflect`、`POST /v1/spaces/{space_id}/archive`）；
    2. `panel-reviews`：**团队审批队列**（`GET /v1/spaces/{space_id}/reviews`、`POST .../{review_id}:approve`/`:reject`/`:cancel`/`:retract`、`PATCH /v1/spaces/{space_id}/config`）；
    3. `panel-slots-acl`：**结构化槽位与四档 ACL**（`GET /v1/spaces/{space_id}/slots`、`PUT /v1/spaces/{space_id}/slots/{slot_key}`、`POST ...:invalidate`、`POST /v1/spaces/{space_id}/acl`）；
    4. `panel-graph`：**实体关系轻图与 Mermaid**（`GET /v1/spaces/{space_id}/graph` JSON 节点/边表格 + `GET /v1/spaces/{space_id}/graph?format=mermaid` Mermaid 源码与交互式轻量 SVG 拓扑渲染）；
    5. `panel-erasure`：**被遗忘权与签名证书**（`POST /v1/subjects/{subject_id}/erasure` `dry_run=true` 预演 vs `dry_run=false` 正式擦除、`GET /v1/erasure-requests`、`POST /v1/erasure-requests/{request_id}:verify` 验签徽章）；
    6. `panel-quotas`：**租户配额与成本看板**（`GET/PUT /v1/tenants/{tenant_id}/quotas`、`GET /v1/tenants/{tenant_id}/usage` 多维操作/模型/空间/按日成本表与进度条、`GET /metrics` 原始指标预览）。

### 2. 128 题 `Q1–Q16` 企业评测基准（`evals/q1_q16_benchmark.json`）
- 完整继承 `evals/q1_q12_benchmark.json` 全部 96 题，新增 4 个企业能力类别（每类 8 题，中英双语均衡）：
  - `Q13_cold_archive_rehydration`（Q13-01..Q13-08）：KMS 信封加密、S3 冷归档与 L2 溯源 / `refs/*.md` / Reflect Hop-3 透明回填、篡改密文 `ArchiveIntegrityError`、DEK 销毁后 `CryptoShreddedError`、未配置归档 `ConfigurationError` 等；
  - `Q14_rtbf_crypto_erasure_cert`（Q14-01..Q14-08）：`dry_run=true` 零副作用影响盘点、全链路（13 表 + 缓存 + 模拟 S3 + `.md` + DEK 覆写毁钥）擦除、独立回扫 `total_residue=0`、`HMAC-SHA256` 证书签名与 SQL 篡改检测、零明文 PII 审计行与越权 `403`；
  - `Q15_quotas_and_cost_ledger`（Q15-01..Q15-08）：四维配额（`max_qps`、`monthly_token_budget`、`max_active_memories`、`max_storage_bytes`）实时 `QuotaExceededError`（`429` + `Retry-After`）、未配置零摩擦放行、五类操作成本记账与多维聚合、跨租户与非管理员 `403`、`/metrics` 鉴权与零 PII 标签；
  - `Q16_distributed_cache_and_lock`（Q16-01..Q16-08）：热缓存命中与写后失效（`retain`/`update_profile`/`erase`/`PUT quotas`）、`caller_scope` 严格隔离防跨用户/角色缓存串读、主体级无环分布式锁串行化、缺失 Redis/KMS/Archive 配置快速失败 `ConfigurationError`。
- `eval_runner.py` 扩展新动作原语（复用内存态 `ColdArchiveBackend` 桩、内存态 `HotCacheBackend`/`DistributedLockBackend` 桩与真实 `MemoHubEngine`），保持 100% 离线确定性与零网络依赖；`DEFAULT_DATASET_PATH` 切换为 `Path("evals/q1_q16_benchmark.json")`。

### 3. `v1.0.0` 全仓版本对齐、CI 与验收报告
- 同步版本至 `1.0.0`：`pyproject.toml`、`uv.lock`（经 `uv lock` 锁定 `pypi.org` 官方源）、`src/memohub/__init__.py`、`charts/memohub/Chart.yaml`（`version: 1.0.0`、`appVersion: "1.0.0"`）、`docs/openapi.json`、`README.md`；
- `test_v03_release_acceptance.py` 升级为 `MIN_V03_VERSION = (0, 3, 0)`（沿用 `test_v02_release_acceptance.py` 演进模式），新增 `tests/test_v10_release_acceptance.py` 强制门禁 `1.0.0` 版本同步、128/96/64/40 CI 门禁、Helm Chart 版本与脱敏卫生；
- 在 `memohub-cloud` 完成全栈真机验证（PG 16 16 表 `FORCE RLS` + Redis 7.0.10 + MinIO + `/console` + Team Docker）并写入 `docs/reports/v1.0-eval-and-release-report.md`。
