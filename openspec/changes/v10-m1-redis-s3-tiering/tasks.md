# Tasks: v10-m1-redis-s3-tiering

## 1. 依赖、配置与双库 005 迁移契约（TDD）

- [x] 1.1 在 `pyproject.toml` 核心依赖加入 `cryptography>=43.0.0`、在 `team` 可选依赖加入 `redis>=5.2.0` 并更新 `uv.lock`；在 `src/memohub/config.py` 与 `.env.example` 新增 Redis（`enable_redis`、`redis_url`、`redis_cache_ttl_s`、`redis_lock_ttl_ms`）、KMS（`kms_provider`、`kms_master_key`、`kms_key_id`、`kms_http_url`、`kms_http_token`、`kms_timeout_s`）与 S3 冷归档（`enable_archive`、`archive_s3_endpoint`、`archive_s3_region`、`archive_s3_bucket`、`archive_s3_access_key`、`archive_s3_secret_key`、`archive_s3_prefix`、`archive_s3_path_style`、`archive_after_days`、`archive_timeout_s`）配置项。
- [x] 1.2 在 `src/memohub/exceptions.py` 与 `src/memohub/models.py` 新增 `ArchiveIntegrityError`、`CryptoShreddedError`、`SubjectKeyRecord`、`ColdArchiveBlob`、`ArchiveRequest`、`ArchiveResponse` 及 `compute_subject_key_hash(tenant_id, subject_id)` 辅助函数。
- [x] 1.3 先在 `tests/storage_contract.py` 与 `tests/test_postgres_repo.py` 编写失败测试（覆盖 `subject_keys` 与 `cold_archive_blobs` CRUD、跨租户 `FORCE RLS` 阻断、`mark_source_archived` 并发擦除保护及 13 表 `cascade_erase_subject` 零残留 + `DEK` 覆写销毁），再新增 `src/memohub/storage/migrations/{sqlite,postgres}/005_v10_enterprise_tiering.sql` 并在 `base.py`、`sqlite_repo.py`、`postgres_repo.py` 与 `src/memohub/eval_runner.py` 实现双库对称方法。

## 2. KmsProvider 信封加密与异步 S3 SigV4 冷归档后端（TDD）

- [x] 2.1 先编写 `tests/test_kms_and_s3.py` 失败测试（覆盖 `LocalMasterKeyProvider` / `HttpKmsProvider` 缺失配置抛 `ConfigurationError`、跨租户 AAD 防移植、已销毁密钥拒绝解包、AWS SigV4 路径风格 MinIO 与虚拟主机风格 S3 签名请求、`AES-256-GCM` 密文篡改检测），再实现 `src/memohub/core/kms.py` 与 `src/memohub/core/cold_archive.py`。

## 3. 可插拔 Redis 热缓存/分布式锁与运维薄壳（TDD）

- [x] 3.1 先编写 `tests/test_cache_lock.py` 失败测试（覆盖 `enable_redis=True` 缺/错 URL 抛 `ConfigurationError`、进程内与异步 Redis 双实现对称行为、绑定 `caller_scope` 的画像缓存与前缀精准失效、Lua 令牌校验分布式锁防跨持有者误删），再实现 `src/memohub/core/cache_lock.py`。
- [x] 3.2 扩展 `tests/test_thin_shell_boundaries.py` 禁止薄壳导入 `redis`；在 `docker-compose.yml` 增加命名卷 `enterprise` profile（`redis:7-alpine` + `minio/minio`，绑定 `127.0.0.1`）；在 `src/memohub/cli.py` 新增纯 HTTP `memohub archive` 子命令并扩展 `memohub doctor --json` 脱敏布尔字段，编写 `tests/test_docker_enterprise.py` 验证通过。

## 4. MemoHubEngine 协同接线、REST 路由与全链路回归门禁（TDD）

- [ ] 4.1 先编写 `tests/test_v10_redis_s3_tiering.py` 端到端失败测试（覆盖画像热缓存命中与 `update_profile`/`grant_acl`/`approve_review`/`erase_subject` 精准失效、多并发 Worker 分布式锁互斥、`POST /v1/spaces/{space_id}/archive` 权限门禁 `403`/成功归档、L0 `retain()` MD5 幂等保持、`provenance`/`uri/read?tier=L2`/`refs/*.md`/Personal `.md`/`reflect(max_hops=3)` 透明解密回填、`erase_subject` 同步清理 S3 密文 + Redis 热键 + 销毁 `DEK` 后零残留）。
- [ ] 4.2 在 `src/memohub/core/{buffer_worker,dream_worker,engine}.py` 与 `src/memohub/api/app.py` 完成缓存、分布式锁、KMS、冷归档与透明回填接线，注册 `POST /v1/spaces/{space_id}/archive` 并导出同步 `docs/openapi.json`。
- [ ] 4.3 运行全量门禁（`openspec validate --all --strict`、`uv run ruff check`、`uv run pytest -v -W error`、`uv run memohub eval --json` 96/96 + 64/64 + 40/40 全绿）及 `memohub-cloud` 真机 PostgreSQL 16 `FORCE RLS` + Redis 7 + MinIO 联调验证，经独立审查 Worker 审校清零后提交 PR。
