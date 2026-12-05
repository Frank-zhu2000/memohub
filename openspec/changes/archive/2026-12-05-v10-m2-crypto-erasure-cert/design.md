# Design: v10-m2-crypto-erasure-cert

## Context

`v1.0-M1` 已在 `main @ cd1e471` 落库 13 张双模表（含 `subject_keys`、`cold_archive_blobs`）、Redis 热缓存/分布式锁与 S3 `AES-256-GCM` 密文冷归档。`v1.0-M2` 在此基础上构建完整可审计的企业级被遗忘权（Right to be Forgotten）闭环：`dry_run` 零副作用影响预演 → 全链路擦除与主体 `DEK` 毁钥（Crypto-Shredding）→ 独立零残留回扫校验 → `HMAC-SHA256` 防篡改签名 `DeletionCertificate` 持久化与验签。

## Goals / Non-Goals

- **Goals**:
  - 双库对称迁移 `006_v10_erasure_requests.sql`（第 14 张 PG `FORCE RLS` 业务表 `erasure_requests`，零明文 `subject_id` 列）；
  - 只读零副作用 `preview_subject_erasure`（DB 13 表 + 衍生 `L2_observation` + S3 归档对象 + 活跃 `DEK` + Redis 热键 + Personal `.md` 文件）；
  - 独立新事务/跨存储零残留回扫校验器 `verify_subject_erasure_residue` + Redis 键计数 + S3 `head_object` + Personal `.md` 文件计数；
  - 规范化 JSON + `HMAC-SHA256` 防篡改 `DeletionCertificate` 签发与常量时间 `hmac.compare_digest` 验签；
  - 100% 向后兼容现有 `DELETE /v1/subjects/{subject_id}/erasure` 与 `memory_forget` 默认调用，同时扩展 REST 证书端点与第 11 个 MCP 工具 `memory_erasure_certificate`。
- **Non-Goals**:
  - 不引入公有云专有 KMS 强依赖（延续 M1 `KmsProvider` 抽象）；
  - 不实现 M3 配额/账本/Helm 与 M4 Web 控制台/128 题基准。

## Decisions

### 1. 不可变合规审计表 `erasure_requests`（`006_v10_erasure_requests.sql`）

- 字段：`id TEXT PRIMARY KEY`、`tenant_id TEXT NOT NULL`、`space_id TEXT NOT NULL DEFAULT ''`、`subject_id_hash TEXT NOT NULL`、`requested_by TEXT NOT NULL`、`reason TEXT NOT NULL DEFAULT ''`、`status TEXT NOT NULL`、`erased_counts_json`、`post_scan_json`、`destroyed_key_ids_json`、`certificate_json`、`certificate_sha256 TEXT NOT NULL`、`signature_algorithm TEXT NOT NULL DEFAULT 'hmac-sha256'`、`signing_key_id TEXT NOT NULL DEFAULT 'erasure-hmac-v1'`、`signature TEXT NOT NULL`、`created_at`、`completed_at`。
- PostgreSQL：`ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `erasure_requests_tenant_isolation` 策略，并加入 `PostgresRepository._TENANT_TABLES`（共 14 张表）。
- **零明文 PII 铁律**：`erasure_requests` 绝不保存明文 `subject_id`（仅存 `compute_subject_key_hash(tenant_id, subject_id)`），`certificate_json` 内同样仅记录 `subject_id_hash`；`cascade_erase_subject` 保留历史不可变证书行，保证合规可审计同时无明文 PII 残留。
- **查询可见性隔离**：`get_erasure_request` 与 `list_erasure_requests` 在 SQL 层强制绑定 `tenant_id = ctx.tenant_id`，非 `admin` 仅可见 `requested_by = ctx.user_id OR subject_id_hash = compute_subject_key_hash(ctx.tenant_id, ctx.user_id)`，跨用户或跨租户请求一律返回 `None`（HTTP `404`）或空列表。

### 2. 签名密钥策略与防篡改验签（`src/memohub/core/erasure.py`）

- 密钥解析顺序 `resolve_erasure_signing_key(cfg: Settings) -> tuple[bytes, str]`:
  1. 若 `cfg.erasure_cert_signing_key.strip()` 非空：直接取其 UTF-8 字节做 `SHA-256` 规整（或直用 UTF-8 密钥），`signing_key_id = "erasure-hmac-v1"`；
  2. 否则若 `cfg.kms_master_key.strip()` 非空：解析 32 字节主密钥后通过域隔离 `HMAC-SHA256(master_key, b"memohub-erasure-cert-signing-v1")` 派生 32 字节签名密钥，`signing_key_id = f"kms-derived:{cfg.kms_key_id}"`；
  3. 否则若 `cfg.mode == "personal"`：使用本地确定性派生 `HMAC-SHA256(b"memohub-personal-cert-v1", cfg.sqlite_path.encode())`，`signing_key_id = "personal-local-v1"`（保证 Personal 零配置可用且重启后可复验）；
  4. 否则（`cfg.mode == "team"` 且两者均空）：**立即抛 `ConfigurationError`**（在执行任何删除前前置拦截，REST 映射 HTTP `503`），杜绝 Team 生产环境签发弱密钥证书。
- 规范化签名载荷：`canonical_certificate_bytes(payload: dict) -> bytes` 使用 `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()`，同时存 `certificate_sha256 = sha256(raw).hexdigest()` 与 `signature = hmac.new(key, raw, hashlib.sha256).hexdigest()`。
- 验签 `verify_deletion_certificate(record, cfg)` 使用常量时间 `hmac.compare_digest` 同时校验 `certificate_sha256` 与 `signature`，以及 `certificate_json` 顶层关键字段（`request_id`、`tenant_id`、`subject_id_hash`、`space_id`、`post_scan.verified_zero`）与数据库列一致性，任何篡改立即返回 `valid=False, tampered=True`。

### 3. `dry_run` 预演、主流程与独立零残留回扫

1. **前置权限与密钥守卫**：
   - `dry_run=True` 与 `dry_run=False` 均先校验 `eval_subject_erase_access(ctx, space_id, subject_id, space_row)`，越权立即抛 `PermissionError`（HTTP `403`）；
   - `dry_run=False` 在进入删除前先调用 `resolve_erasure_signing_key(self.cfg)`，避免删完数据后才因缺签名密钥失败。
2. **只读 `dry_run` 预演（`engine.preview_erasure`）**：
   - 调用 `repo.preview_subject_erasure(ctx, space_id, subject_id)` 统计 13 表行数（复用与 `cascade_erase_subject` 完全同源的衍生 `L2_observation` 传递闭包和 `exclude_personal` 规则）；
   - 通过 `cache.count_subject_keys(ctx.tenant_id, space_id, subject_id)` 统计 Redis/内存热键数，并只读统计 Personal `.md` 目录下文件数，返回 `ErasureImpactPreview`（零写库、零删对象、零毁钥）。
3. **正式擦除 + 独立零残留回扫（`engine.execute_erasure`）**：
   - 在 `subject_sync_guard` + `subject:{ctx.tenant_id}:{subject_id}` 分布式锁内：
     1. 擦除前收集待删 S3 `blobs` 与当前活跃 `active_key_ids = await repo.list_active_subject_key_ids(ctx, subject_id)`；
     2. 执行 13 表 `cascade_erase_subject`（含 `subject_keys` 覆写毁钥）+ S3 `delete_object` + Redis `invalidate_subject` + Personal `.md` 清理；
     3. 确认实际被销毁的 `key_ids`（若 `counts["destroyed_keys"] > 0`，结合 `active_key_ids` 记录已销毁密钥 ID）；
     4. **独立回扫校验器**：在新只读事务中执行 `repo.verify_subject_erasure_residue(ctx, space_id, subject_id)`，同时检查 `cache.count_subject_keys(...) == 0`、逐一验证被删 S3 对象 `await archive.head_object(obj_key) == False`、统计剩余 Personal `.md` 文件数 `== 0`，汇总为 `PostScanVerificationResult(total_residue, verified_zero, ...)`；
     5. 构造不含明文 `subject_id` 的 `DeletionCertificate`，签发 `HMAC-SHA256` 签名并 `save_erasure_request` 落库返回。

### 4. MCP 薄壳扩展与 AST 门禁

- `src/memohub/mcp_server/server.py` 扩展至 **11** 个纯 HTTP 工具（`memory_forget` 新增可选 `dry_run: bool = False`、`issue_certificate: bool = False`，默认行为保持 `DELETE /v1/subjects/{subject_id}/erasure` 100% 向后兼容；新增 `memory_erasure_certificate` 转发 `GET /v1/erasure-requests` / `GET /v1/erasure-requests/{request_id}` / `POST /v1/erasure-requests/{request_id}:verify`），同步更新 `SKILL.md` 与 `packages/agent-plugin/README.md`，保持 `test_thin_shell_boundaries.py` 0 违规。

## Risks / Trade-offs

- **[Risk] `dry_run` 计数与真实擦除计数口径漂移（特别是跨用户衍生 `L2_observation` 与 `admin` `exclude_personal`）** → **Mitigation**: `preview_subject_erasure`、`cascade_erase_subject` 与 `verify_subject_erasure_residue` 共享同一套源/血缘闭包与 `build_erase_space_filter` 辅助逻辑，并用双库契约测试断言 `preview == actual_erased` 且 `post_scan == 0`。
- **[Risk] 证书字段中意外泄露明文 `subject_id`** → **Mitigation**: 在 `tests/test_v10_crypto_erasure_cert.py` 强制断言 `erasure_requests` 整行 JSON 序列化及 `DeletionCertificate` JSON 中不包含明文 `subject_id` 字符串。
