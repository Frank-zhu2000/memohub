# Tasks: v10-m2-crypto-erasure-cert

## 1. 配置、领域模型与双库 006 迁移契约（TDD）

- [x] 1.1 在 `src/memohub/config.py` 与 `.env.example` 新增 `erasure_cert_signing_key`（`MEMOHUB_ERASURE_CERT_SIGNING_KEY`）；在 `src/memohub/models.py` 新增 `ErasureImpactPreview`、`PostScanVerificationResult`、`DeletionCertificate`、`ErasureRequestRecord`、`ErasureExecuteRequest`、`ErasureExecuteResponse`、`ErasureRequestListResponse`、`CertificateVerifyResponse` 并扩展 `EraseSubjectResponse`（可选 `dry_run: bool = False`）。
- [x] 1.2 先在 `tests/storage_contract.py` 与 `tests/test_postgres_repo.py` 编写失败测试（覆盖 `006_v10_erasure_requests.sql` 第 14 张 PG `FORCE RLS` 表、`preview_subject_erasure` 零副作用且与真实擦除计数一致、`verify_subject_erasure_residue` 擦除前非零/擦除后归零、`list_active_subject_key_ids` 与 `erasure_requests` 跨租户/非本人隔离），再实现双库迁移与 `base.py` / `sqlite_repo.py` / `postgres_repo.py` 对称方法。

## 2. 签名证书引擎、缓存键计数与 MemoHubEngine 闭环（TDD）

- [x] 2.1 先编写 `tests/test_v10_crypto_erasure_cert.py` 单元测试（覆盖 `resolve_erasure_signing_key` 在 Team 缺密钥抛 `ConfigurationError`、`HMAC-SHA256` 签发与常量时间验签、任意字段篡改检出 `tampered=True`、零明文 `subject_id` 检查），再实现 `src/memohub/core/erasure.py` 并在 `src/memohub/core/cache_lock.py` 新增 `count_subject_keys(tenant_id, space_id, subject_id)`。
- [x] 2.2 在 `src/memohub/core/engine.py` 实现 `preview_erasure`、`execute_erasure`（含独立回扫校验器与 `DeletionCertificate` 签发落库）、`get_erasure_request`、`list_erasure_requests` 与 `verify_erasure_certificate`，并在 `src/memohub/api/app.py` 注册 `POST /v1/subjects/{subject_id}/erasure`、`GET /v1/erasure-requests`、`GET /v1/erasure-requests/{request_id}`、`POST /v1/erasure-requests/{request_id}:verify` 及扩展 `DELETE /v1/subjects/{subject_id}/erasure?dry_run=...`，导出同步 `docs/openapi.json`。

## 3. MCP 第 11 工具、CLI 脱敏与全链路回归门禁（TDD）

- [x] 3.1 在 `src/memohub/mcp_server/server.py` 扩展 `memory_forget`（可选 `dry_run`、`issue_certificate`）并新增第 11 个纯 HTTP 工具 `memory_erasure_certificate`，同步 `packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`tests/test_mcp_server.py`、`tests/test_agent_plugin_package.py` 与 `tests/test_thin_shell_boundaries.py`；在 `src/memohub/cli.py` 扩展 `doctor --json`（`erasure_cert_signing_configured`）及错误密钥脱敏。
- [ ] 3.2 完善 `tests/test_v10_crypto_erasure_cert.py` 端到端集成测试，运行全量本地门禁（`openspec validate --all --strict`、`ruff`、`pytest -v -W error`、`memohub eval` 96/64/40）及 `memohub-cloud` 真机 PostgreSQL 16 14 表 `FORCE RLS` + Redis 7 + MinIO 联调验证，经独立审查 Worker 审校清零后提交 PR。
