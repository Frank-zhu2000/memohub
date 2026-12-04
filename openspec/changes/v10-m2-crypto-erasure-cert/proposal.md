# Proposal

## Why

MemoHub `v1.0-M1` 已落地主体信封密钥（`subject_keys`）、S3/MinIO 加密冷归档与 13 表级联擦除，但在企业级 GDPR / 《个人信息保护法》合规审计场景下，仍缺少三项可交付合规证明能力：① 执行擦除前的零副作用 `dry_run` 影响范围预演；② 擦除后跨数据库 13 表、Redis 缓存、S3 对象存储、Personal `.md` 与主体 `DEK` 毁钥（Crypto-Shredding）的**独立零残留回扫校验器**；③ 防篡改 `HMAC-SHA256` 签名 **`DeletionCertificate` 删除证明报告**的持久化审计查询与验签能力（且审计表本身绝不能反向残留明文主体 PII）。

## What Changes

### 纳入范围（In Scope）
- **双库 `006_v10_erasure_requests.sql` 迁移（SQLite + PG `FORCE RLS`，共 14 张业务表）**：
  - 新增 `erasure_requests` 不可变合规审计表，仅存域隔离哈希 `subject_id_hash = compute_subject_key_hash(tenant_id, subject_id)`，**绝不持久化明文 `subject_id`**；PostgreSQL 开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`（策略 `erasure_requests_tenant_isolation`）；
  - 扩展 `StorageRepository`（52 → 57 个对称方法）：新增只读影响预演 `preview_subject_erasure`、独立新事务零残留回扫 `verify_subject_erasure_residue`、活跃密钥清单 `list_active_subject_key_ids`，以及 `save_erasure_request` / `get_erasure_request` / `list_erasure_requests`；
- **被遗忘权核心引擎与签名删除证明（`src/memohub/core/erasure.py` & `MemoHubEngine`）**：
  - 配置新增 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`（Team 模式签发证书时若未配 `MEMOHUB_ERASURE_CERT_SIGNING_KEY` 且未配 `MEMOHUB_KMS_MASTER_KEY` 必须抛 `ConfigurationError` 快速失败；Personal 模式支持显式密钥或本地确定性默认密钥）；
  - `dry_run=True` 零副作用盘点：返回 DB 各表行数、衍生 `L2_observation`、待删 S3 对象、活跃 `DEK`、Redis 热键与 Personal `.md` 文件预估数，零写入零销毁；
  - `dry_run=False` 正式擦除：在 `subject_sync_guard` + `subject:{tenant}:{subject}` 分布式锁屏障内执行 13 表级联清库 + S3 密文对象物理清理 + Redis 键驱逐 + Personal `.md` 清理 + 主体 `DEK` 覆写归零销毁 → 紧接着触发**独立零残留回扫校验器**（核验 DB 13 表、活跃 `subject_keys`、Redis 缓存、S3 对象 `HEAD==False`、Personal `.md` 文件全维度残留均为 `0`）→ 签发含规范化 JSON 摘要与 `HMAC-SHA256` 签名的 `DeletionCertificate` 落库 `erasure_requests`；
  - 提供常量时间 `hmac.compare_digest` 证书防篡改核验；
- **REST API、MCP 第 11 个工具与脱敏诊断同步**：
  - 新增 `POST /v1/subjects/{subject_id}/erasure`（`dry_run` 预演或签发证书正式擦除）、`GET /v1/erasure-requests`、`GET /v1/erasure-requests/{request_id}`、`POST /v1/erasure-requests/{request_id}:verify`，并向后兼容扩展 `DELETE /v1/subjects/{subject_id}/erasure?dry_run=true`；
  - `src/memohub/mcp_server/server.py` 扩展 `memory_forget`（支持 `dry_run` 与 `issue_certificate`）并新增第 11 个纯 HTTP 工具 `memory_erasure_certificate`，同步 `SKILL.md`、`README.md` 与 `docs/openapi.json`；
  - `memohub doctor --json` 增加 `erasure_cert_signing_configured` 布尔字段并脱敏 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`。

### 明确排除（Non-Goals / Out of Scope）
- 不实现租户配额 `429` 门禁、`usage_ledger` 成本台账、`/metrics` 与 Helm Chart（归属 `v10-m3-quotas-cost-and-helm`）；
- 不实现 `/console` Web 治理控制台与 128 题 `Q1–Q16` 扩容评测集（归属 `v10-m4-web-console-and-release`）。

## Capabilities

### New Capabilities
- `crypto-erasure-certificate`: 被遗忘权 `dry_run` 零副作用预演、主体 `DEK` 毁钥（Crypto-Shredding）、跨存储独立零残留回扫校验器以及基于 `HMAC-SHA256` 防篡改签名的 `DeletionCertificate` 审计与验签能力。

### Modified Capabilities
- `dual-storage-acl`: 顺序迁移扩展至 `006_v10_erasure_requests.sql`（PG 第 14 张 `FORCE RLS` 表 `erasure_requests`，零明文 `subject_id`），并新增只读擦除预演与独立零残留回扫契约方法。
- `thin-shells-api-mcp`: 新增被遗忘权与证书核验 REST 端点、将 MCP 薄壳扩展至 11 个纯 HTTP 工具（新增 `memory_erasure_certificate` 及 `memory_forget` `dry_run`/`issue_certificate`）并保持 `SKILL.md` 与 `docs/openapi.json` 零漂移。
- `eval-and-ops`: 扩展 `memohub doctor --json` 与错误脱敏支持 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`。

## Impact

- **配置与模型**：`src/memohub/config.py`、`.env.example`、`src/memohub/models.py`。
- **存储与内核**：`src/memohub/storage/migrations/{sqlite,postgres}/006_v10_erasure_requests.sql`、`src/memohub/storage/{base,sqlite_repo,postgres_repo}.py`、`src/memohub/core/{erasure,cache_lock,engine}.py`。
- **薄壳与文档**：`src/memohub/api/app.py`、`src/memohub/mcp_server/server.py`、`src/memohub/cli.py`、`packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`docs/openapi.json`。
- **测试门禁**：新增 `tests/test_v10_crypto_erasure_cert.py`，扩展 `tests/storage_contract.py`、`tests/test_postgres_repo.py`、`tests/test_mcp_server.py`、`tests/test_agent_plugin_package.py`、`tests/test_openapi_and_docker.py`。
