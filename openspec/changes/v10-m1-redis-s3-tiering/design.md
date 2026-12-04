# Design: v10-m1-redis-s3-tiering

## Context

MemoHub 处于 `v0.3.0` 基线（11 张双模业务表、44 个 `StorageRepository` 方法、10 个 MCP 工具、96 题 `Q1–Q12` 评测全绿）。启动 v1.0 企业级能力的第一步是在**不违背「Personal 模式单进程零外置依赖」与「DB 唯一真相源 + 四档 SQL 下推 ACL」**的前提下，落地：
1. 可插拔 Redis 热缓存与跨副本分布式互斥锁；
2. `KmsProvider` 主体信封密钥管理（为 M2 被遗忘权 `DEK` 毁钥提供密码学底座）；
3. S3/MinIO/COS 兼容 `AES-256-GCM` 密文冷归档与 L2 透明回填。

## Goals / Non-Goals

- **Goals**:
  - 双库对称迁移 `005_v10_enterprise_tiering.sql`（`subject_keys`、`cold_archive_blobs`，PG 开启 `ENABLE` + `FORCE ROW LEVEL SECURITY`）；
  - 抽象 `HotCacheBackend` / `DistributedLockBackend`（默认进程内零依赖；`MEMOHUB_ENABLE_REDIS=true` 走 `redis.asyncio`，缺配置抛 `ConfigurationError`）；
  - 抽象 `KmsProvider`（`LocalMasterKeyProvider` + `HttpKmsProvider`）与纯异步 `httpx` AWS SigV4 `S3CompatibleArchiveBackend`（零 `boto3` 阻塞包膨胀）；
  - 归档后保持 `memory_sources.content_hash` 幂等不退化，所有授权 L2 读取路径（`provenance`、`uri/read?tier=L2`、`refs/*.md`、Personal `.md`、`reflect` Hop-3）透明回填原文，且 13 表 + Redis + S3 + `DEK` 擦除零残留。
- **Non-Goals**:
  - 不在本里程碑引入 `erasure_requests`、`dry_run` 与签名删除证明（M2）；
  - 不在本里程碑引入 `tenant_quotas`、`usage_ledger`、`/metrics` 与 Helm Chart（M3）；
  - 不在本里程碑引入 `/console` Web 治理控制台（M4）。

## Decisions

### 1. 双库对称 Schema 设计（`005_v10_enterprise_tiering.sql`）

1. **`subject_keys`（主体信封密钥表，零明文 PII）**：
   - 字段：`id TEXT PRIMARY KEY`、`tenant_id TEXT NOT NULL`、`subject_id_hash TEXT NOT NULL`、`key_version INTEGER NOT NULL DEFAULT 1`、`kms_provider TEXT NOT NULL DEFAULT 'local'`、`kek_id TEXT NOT NULL DEFAULT 'master-v1'`、`wrapped_dek TEXT NOT NULL`、`dek_nonce TEXT NOT NULL`、`status TEXT NOT NULL DEFAULT 'active'`、`created_at`、`destroyed_at`（可空）。
   - 索引：`idx_subject_keys_lookup ON subject_keys (tenant_id, subject_id_hash, status)`（允许旧 `key_id` 销毁后为同一 `subject_id_hash` 插入新 `key_version` 的新 `id`，从而保证历史已销毁 `key_id` 永不复活）。
   - `subject_id_hash` 计算：`hashlib.sha256(f"{tenant_id}\x00{subject_id}".encode("utf-8")).hexdigest()`，表中永不保存明文 `subject_id`。
2. **`cold_archive_blobs`（L0 冷归档指针与完整性表）**：
   - 字段：`source_id TEXT PRIMARY KEY`、`tenant_id TEXT NOT NULL`、`space_id TEXT NOT NULL`、`subject_id TEXT NOT NULL`、`object_key TEXT NOT NULL`、`archive_uri TEXT NOT NULL`、`key_id TEXT NOT NULL`、`ciphertext_sha256 TEXT NOT NULL`、`plaintext_sha256 TEXT NOT NULL`、`plaintext_bytes INTEGER NOT NULL`、`ciphertext_bytes INTEGER NOT NULL`、`archived_at`。
   - 索引：`idx_cold_archive_tenant_space_subj ON cold_archive_blobs (tenant_id, space_id, subject_id)`、`idx_cold_archive_tenant_subj ON cold_archive_blobs (tenant_id, subject_id)`。
3. **PostgreSQL `FORCE RLS`**：
   - 对 `subject_keys` 与 `cold_archive_blobs` 开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`，创建策略 `subject_keys_tenant_isolation` 与 `cold_archive_blobs_tenant_isolation`（`USING` 与 `WITH CHECK` 绑定 `current_setting('app.tenant_id', true)`），并加入 `PostgresRepository._TENANT_TABLES`。

### 2. ACL 零绕过的热缓存与 Lua 安全分布式锁（`src/memohub/core/cache_lock.py`）

- **热缓存键结构与 ACL 安全不变量**：
  - `UserProfile` 缓存键：`mh:v1:t:{tenant_id}:sp:{space_id}:subj:{subject_id}:caller:{caller_scope}`，其中 `caller_scope` 编码 `(ctx.user_id, sorted(ctx.roles))` 的 SHA-256 短摘要。
  - 仅当 `repo.get_profile(ctx, space_id, subject_id)` 经 SQL ACL 授权返回结果后才写入对应键（TTL 默认 `MEMOHUB_REDIS_CACHE_TTL_S = 120`）。
  - 主动失效矩阵：
    - `update_profile` / `sync_from_personal_md` / `BufferWorker` 画像合并：失效 `mh:v1:t:{tenant_id}:sp:{space_id}:subj:{subject_id}:*`；
    - `grant_acl` / `update_space_config` / `approve_review` / `retract_review`：失效 `mh:v1:t:{tenant_id}:sp:{space_id}:*`；
    - `erase_subject`：若指定 `space_id` 则失效 `mh:v1:t:{tenant_id}:sp:{space_id}:subj:{subject_id}:*`，若 `space_id is None` 则按模式清理 `mh:v1:t:{tenant_id}:sp:*:subj:{subject_id}:*`。
- **分布式互斥锁**：
  - 进程内模式：`asyncio.Lock` 字典；
  - Redis 模式：`SET mh:v1:lock:{name} {uuid_token} NX PX {ttl_ms}`（获取超时可配轮询退避），释放通过原子 Lua 脚本比对 `ARGV[1] == uuid_token` 后 `DEL`，杜绝锁过期误删其他 Worker 持有的锁。
  - 挂载点：`BufferWorker.flush_subject`、`DreamWorker.run_space` 与 `MemoHubEngine.archive_space_sources` 外层协同加锁，与既有单进程 `subject_sync_guard` 及 PG `pg_advisory_xact_lock` 形成双层并发防线。

### 3. 信封加密与零 `boto3` 异步 S3 SigV4 冷归档（`kms.py` & `cold_archive.py`）

- **信封加密（Envelope Encryption）**：
  - 每个 `(tenant_id, subject_id)` 首次归档时生成 32 字节随机 `DEK`（`os.urandom(32)`）；
  - `LocalMasterKeyProvider` 使用 `AESGCM(master_key_32b)` + 12 字节随机 nonce + AAD `f"memohub-dek:{tenant_id}:{subject_id_hash}:{key_id}".encode("utf-8")` 包裹 `DEK`；
  - 对象密文格式：`b"MHA1" + nonce_12b + AESGCM(dek).encrypt(nonce_12b, plaintext_utf8, aad)`，其中 `aad = f"memohub-l0:{tenant_id}:{space_id}:{source_id}:{subject_id_hash}".encode("utf-8")`。
- **异步 S3 Signature V4 客户端**：
  - 基于 `httpx.AsyncClient` 实现标准 `AWS4-HMAC-SHA256` 签名（支持 `archive_s3_path_style=True` 适配 MinIO 及 `False` 适配虚拟主机 S3/COS），提供 `put_bytes`、`get_bytes`、`head_object`、`delete_object`。
  - 全部单测与契约测试通过 `httpx.MockTransport` 离线 100% 确定性覆盖，并在云端 `memohub-cloud` 对真实 `minio/minio` 容器联调验证。
- **DB 真相源与透明回填（Rehydrate）事务顺序**：
  1. 先读取待归档 `MemorySource`（`extract_status == 'done'` 且尚未在 `cold_archive_blobs` 中，按 `older_than_days` 与 `include_offloaded` 过滤）；
  2. 获取或创建主体活跃 `SubjectKeyRecord`，加密正文并上传 S3 对象 `put_bytes`；
  3. 调用 `repo.mark_source_archived(ctx, blob_record, placeholder=f"[ARCHIVED:{source.id}]")` 在单事务内校验源仍存在未被并发擦除（若已被擦除则立即补偿删除刚上传的 S3 对象！），写入 `cold_archive_blobs` 并更新 `memory_sources.content = placeholder`（保留 `content_hash` 不变）；
  4. 读取侧统一在 `MemoHubEngine._rehydrate_sources(ctx, sources)` 批量查询 `repo.get_cold_archive_blobs(ctx, source_ids)`，拉取 S3 密文、校验 `ciphertext_sha256`、解包 `DEK` 解密、校验 `plaintext_sha256` 后返回还原后的 `MemorySource` 副本。

### 4. `cascade_erase_subject` 13 表 + 外置存储闭环

1. 擦除前先在 `subject_sync_guard` + 分布式锁屏障内通过 `repo.list_subject_archive_blobs(ctx, space_id, subject_id)` 收集待删 S3 `object_key` 列表；
2. 执行 `repo.cascade_erase_subject(ctx, space_id, subject_id)`：在数据库单事务内删除 `cold_archive_blobs` 及既有 11 张表数据，并在 `space_id is None` 或该主体在当前租户下剩余 `cold_archive_blobs` 为 `0` 时，将该主体所有 `status='active'` 的 `subject_keys` 覆写 `wrapped_dek=''`、`dek_nonce=''`、`status='destroyed'`、`destroyed_at=now`；
3. 调用 `ColdArchiveBackend.delete_objects(object_keys)` 物理清理 S3 密文对象，并调用 `HotCacheBackend.invalidate_subject(ctx.tenant_id, space_id, subject_id)` 清理 Redis 热缓存键及清理 Personal `.md` 投影。

## Risks / Trade-offs

- **[Risk] 归档进行中并发触发 `erase_subject` 导致孤儿 S3 对象** → **Mitigation**: `archive_space_sources` 对每个源所属 `(tenant_id, space_id, subject_id)` 获取 `subject_sync_guard` + 分布式锁并检查擦除纪元；若 `mark_source_archived` 因源已被擦除返回 `False`，立即执行 `archive_backend.delete_object(object_key)` 回滚清理。
- **[Risk] 薄壳违规直连 Redis** → **Mitigation**: 将 `"redis"` 加入 `tests/test_thin_shell_boundaries.py` 禁用导入集合，强制所有薄壳仅通过 REST API 交互。
