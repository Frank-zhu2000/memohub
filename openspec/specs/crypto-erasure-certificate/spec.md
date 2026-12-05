# crypto-erasure-certificate Specification

## Purpose
定义 MemoHub v1.0-M2 企业合规被遗忘权工作流，涵盖零副作用 `dry_run` 影响范围预演、全链路擦除与主体 `DEK` 毁钥（Crypto-Shredding）、跨存储独立零残留回扫校验器以及防篡改 `HMAC-SHA256` 签名 `DeletionCertificate` 的零明文 PII 持久化审计与验签能力。

## Requirements

### Requirement: 被遗忘权 dry_run 零副作用影响预演
系统 SHALL 在 `POST /v1/subjects/{subject_id}/erasure`（`dry_run=true`）与兼容端点 `DELETE /v1/subjects/{subject_id}/erasure?dry_run=true` 提供只读影响预演：先校验主体擦除权限（越权返回 HTTP `403`），精确统计将被清理的 DB 13 表行数（含衍生 `L2_observation`）、S3 冷归档对象、活跃 `DEK` 数量、Redis 缓存键数与 Personal `.md` 文件数，且 MUST 保证零数据修改、零密钥销毁与零审计写库。

#### Scenario: 合法调用者执行 dry_run 返回精准影响清单且零数据副作用
- **WHEN** 主体 Alice 拥有事实、衍生 `L2_observation`、槽位、审批条目、S3 冷归档对象、活跃 `DEK` 与 Redis 画像缓存，合法调用者发起 `POST /v1/subjects/alice/erasure` 并传入 `dry_run=true`
- **THEN** 系统 MUST 返回各维度非零预估计数（`dry_run=true`、`certificate=null`），且执行后全部 DB 记录、S3 密文对象、Redis 缓存与活跃 `DEK` 均保持 100% 完好，不写入 `erasure_requests`

#### Scenario: 非授权用户尝试 dry_run 窥探他人主体数据量被 403 拦截
- **WHEN** 普通成员 Bob 对 Alice 发起 `POST /v1/subjects/alice/erasure`（`dry_run=true`）或 `admin` 对 Alice 的个人空间 `personal:alice` 发起 `dry_run=true`
- **THEN** 系统 MUST 返回 HTTP `403` 拒绝探测他人主体记忆规模

### Requirement: 独立零残留回扫校验与主体 DEK 毁钥闭环
当调用者发起 `POST /v1/subjects/{subject_id}/erasure`（`dry_run=false`）时，系统 MUST 在主体锁屏障内执行 13 表级联清库、S3 对象物理删除、Redis 热键驱逐、Personal `.md` 清理及主体 `DEK` 覆写销毁（Crypto-Shredding）；随后 MUST 启动独立只读回扫校验器在新事务与外置存储上逐项核验 DB 13 表、活跃 `subject_keys`、Redis 缓存、S3 对象（`HEAD == False`）与本地 `.md` 残留，所有维度残留之和 MUST 为 `0` 才标记 `verified_zero=true`。

#### Scenario: 全链路正式擦除后独立回扫确认全存储零残留且旧冷备密文永久不可解密
- **WHEN** Alice 在拥有普通记忆、衍生 `L2_observation`、S3 加密冷归档对象、活跃 `DEK` 与 Redis 画像缓存后执行 `POST /v1/subjects/alice/erasure`（`dry_run=false`）
- **THEN** 独立回扫报告 MUST 返回 `total_residue == 0` 与 `verified_zero == true`，`destroyed_key_ids` 包含原 `key_id`，且使用原密文副本尝试解包/解密 MUST 触发 `CryptoShreddedError` 永久失败

### Requirement: HMAC-SHA256 防篡改删除证明与零明文 PII 持久化
系统 SHALL 使用 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`（未配置时可从 `MEMOHUB_KMS_MASTER_KEY` 域隔离派生；Team 模式两者均缺时正式签发 MUST 抛 `ConfigurationError` 返回 HTTP `503`）对规范化删除证明载荷计算 `certificate_sha256` 与 `HMAC-SHA256` 签名并写入 `erasure_requests`。`erasure_requests` MUST 仅存 `subject_id_hash` 而零保存明文 `subject_id`；`GET /v1/erasure-requests/{request_id}` 与 `POST /v1/erasure-requests/{request_id}:verify` MUST 强制租户与本人/管理员权限隔离，并能通过常量时间验签检出任何字段篡改。

#### Scenario: 正常删除证书验签通过且篡改证书载荷后立即检出 tampered=true
- **WHEN** 正式擦除签发证书后调用 `GET /v1/erasure-requests/{request_id}` 与 `POST /v1/erasure-requests/{request_id}:verify`，随后模拟篡改落库的 `certificate_json` 再次调用 `:verify`
- **THEN** 首次验签 MUST 返回 `valid=true`、`tampered=false` 且 `erasure_requests` 落库行与证书载荷中零包含明文 `subject_id`；篡改后验签 MUST 返回 `valid=false`、`tampered=true`

#### Scenario: Team 模式缺失证书签名密钥时拒绝静默签发未认证证书
- **WHEN** `MEMOHUB_MODE=team` 且 `MEMOHUB_ERASURE_CERT_SIGNING_KEY` 与 `MEMOHUB_KMS_MASTER_KEY` 均为空时调用 `POST /v1/subjects/alice/erasure`（`dry_run=false`）
- **THEN** 系统 MUST 在执行任何删除前快速失败抛出 `ConfigurationError`（REST 映射 HTTP `503`），且主体数据保持完好

### Requirement: Deletion Certificate Object-Storage Archiving And Verification
When `MEMOHUB_ENABLE_ARCHIVE=true`, `execute_erasure` SHALL bind a deterministic zero-PII `certificate_archive_uri` (`s3://{bucket}/{prefix}/certificates/{tenant_id}/{request_id}.json`) into the signed canonical certificate payload, upload the signed JSON envelope to object storage, and cross-verify the archived object during `POST /v1/erasure-requests/{request_id}:verify`.

#### Scenario: Signed deletion certificate is archived to S3 and tamper-checked on verify
- **WHEN** subject erasure executes with `MEMOHUB_ENABLE_ARCHIVE=true`
- **THEN** the returned `DeletionCertificate` MUST include `certificate_archive_uri` and the signed JSON object MUST exist in object storage with zero plaintext `subject_id`
- **AND** `POST /v1/erasure-requests/{request_id}:verify` MUST report `valid=true` and `archive_verified=true` when intact, and `valid=false`, `tampered=true`, `archive_verified=false` if the archived object is modified or deleted.
