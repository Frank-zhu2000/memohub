# Proposal

## Why

MemoHub `v0.3.0` 已具备完整的单核双模混合检索、轻图推理、Dream 归纳、Reflect 问答与超长工具日志符号化卸载能力，但在多副本企业级 Team/Infra 部署场景下，高频画像读取缺乏跨实例共享热缓存、后台 `BufferWorker` / `DreamWorker` 缺乏跨进程分布式互斥锁，且海量历史 L0 `memory_sources`（尤其是超长日志全文）长期滞留主库会持续推高 PostgreSQL 存储成本。

为此，v1.0 第一阶段（`v10-m1-redis-s3-tiering`）在不破坏 Personal 模式「单进程零外置依赖」红线的前提下，引入**同核可插拔 Redis 热缓存/分布式锁**、**`KmsProvider` 主体信封密钥底座（`subject_keys`）**与**基于 S3/MinIO/COS 兼容协议的 `AES-256-GCM` 密文冷归档及 L2 透明回填**。

## What Changes

### 纳入范围（In Scope）
- **激活 v1.0 范围护栏与双库 `005_v10_enterprise_tiering.sql` 迁移（SQLite + PG `FORCE RLS`）**：
  - 更新 `AGENTS.md`、`openspec/config.yaml` 与 `docs/superpowers/plans/2026-12-04-v10-master-roadmap.md` 正式激活 v1.0 M1–M4 范围；
  - 新增 `subject_keys`（仅持久化 `subject_id_hash`、包裹后的 `wrapped_dek`、`dek_nonce`、`status`，零明文主体 ID）与 `cold_archive_blobs`（记录已归档 L0 源的对象键、密文/明文 SHA-256、字节数与 `key_id` 指针）；PostgreSQL 强制开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`；
  - 扩展 `cascade_erase_subject` 覆盖全部 **13 张表**、Redis 热缓存键、S3 密文对象及主体 `DEK` 覆写销毁；
- **同核可插拔热缓存与分布式锁（`src/memohub/core/cache_lock.py`）**：
  - 默认（`MEMOHUB_ENABLE_REDIS=false`）使用零外置依赖进程内 TTL 缓存与 `asyncio.Lock`；
  - 开启 `MEMOHUB_ENABLE_REDIS=true` 时切换至 `redis.asyncio` 实现（缺少或非法 `MEMOHUB_REDIS_URL` 立即抛 `ConfigurationError` 快速失败）；
  - 提供严格绑定租户与授权作用域的 `UserProfile` 热缓存（在画像更新、ACL 变更、审批流转与主体擦除时主动精准失效）以及跨副本安全释放（Lua 令牌校验）的 `BufferWorker` / `DreamWorker` / `Archive` 分布式锁；
- **`KmsProvider` 主体信封加密底座（`src/memohub/core/kms.py`）**：
  - 支持 `local`（基于 `MEMOHUB_KMS_MASTER_KEY` 的本地 `AES-256-GCM` 主密钥包裹）与 `http`（基于 HTTPS/回环白名单校验的可插拔远程 KMS 服务）两种提供方；
  - 为每个 `(tenant_id, subject_id)` 按需生成独立 256-bit `DEK` 并绑定 AAD 包裹存入 `subject_keys`；
- **S3/MinIO/COS 兼容 `AES-256-GCM` 密文冷归档与透明解密回填（`src/memohub/core/cold_archive.py`）**：
  - 采用纯异步 `httpx.AsyncClient` + AWS Signature V4 实现零 `boto3` 膨胀的 S3 兼容客户端（支持路径风格 MinIO 与虚拟主机风格 S3/COS）；开启 `MEMOHUB_ENABLE_ARCHIVE=true` 但缺少 endpoint/bucket/AK/SK 或 KMS 密钥时抛 `ConfigurationError` 快速失败；
  - 归档时以主体 `DEK` + 租户/空间/源绑定 AAD 加密 L0 正文上传对象存储，DB 事务内写入 `cold_archive_blobs` 并将 `memory_sources.content` 替换为紧凑占位符（保持 `content_hash` 不变以维持 L0 MD5 幂等去重）；
  - 在 `get_provenance`、`browse_uri(tier=L2)`（含 `mem://.../refs/{source_id}.md`）、Personal `.md` 投影与 `Reflect` Hop-3 下钻读取时自动透明解密回填完整原文；
- **冷归档 REST 端点、`memohub archive` 纯 HTTP CLI 与 Compose `enterprise` Profile**：
  - 新增 `POST /v1/spaces/{space_id}/archive`（仅空间 `owner` 或 `admin` 可执行，支持 `older_than_days`、`include_offloaded`、`limit`）并同步 `docs/openapi.json`；
  - 新增纯 HTTP 薄壳子命令 `memohub archive` 并扩展 `memohub doctor --json` 输出 Redis / Archive / KMS 脱敏布尔就绪状态；
  - `docker-compose.yml` 新增可选 `profiles: ["enterprise"]`（`redis:7-alpine` + `minio/minio` 均采用 Docker named volume，零宿主机挂载）。

### 明确排除（Non-Goals / Out of Scope）
- 不实现被遗忘权 `dry_run` 预演 API、`erasure_requests` 审计表与签名 `DeletionCertificate`（归属 `v10-m2-crypto-erasure-cert`）；
- 不实现租户配额 `429` 门禁、`usage_ledger` 成本台账、`/metrics` 与 `charts/memohub/` Helm Chart（归属 `v10-m3-quotas-cost-and-helm`）；
- 不实现 `/console` Web 治理控制台与 128 题 `Q1–Q16` 扩容评测集（归属 `v10-m4-web-console-and-release`）；
- 严禁引入 `boto3`、Neo4j/FalkorDB 或破坏 Personal 模式零外置依赖启动体验。

## Capabilities

### New Capabilities
- `enterprise-cache-archive`: 同核可插拔 Redis 热缓存与分布式锁、`KmsProvider` 主体信封密钥管理（`subject_keys`）、S3/MinIO/COS 兼容 `AES-256-GCM` 密文冷归档（`cold_archive_blobs`）及 L2 原文透明解密回填。

### Modified Capabilities
- `dual-storage-acl`: 顺序迁移扩展至 `005_v10_enterprise_tiering.sql`（`subject_keys` 与 `cold_archive_blobs` 双库对称及 PG `FORCE RLS`），并将 `cascade_erase_subject` 零残留闭环扩展至全部 13 张表、Redis 热缓存键、S3 归档对象与主体 `DEK` 销毁。
- `tool-log-offload-mermaid`: 已卸载的 `mem://.../refs/{source_id}.md` 超长日志支持转入 S3 密文冷归档并在 L2 读取时透明解密回填。
- `thin-shells-api-mcp`: 新增 `POST /v1/spaces/{space_id}/archive` REST 端点与 OpenAPI Schema 同步，并扩展薄壳 AST 门禁禁止薄壳直接导入 `redis`。
- `eval-and-ops`: 新增纯 HTTP 薄壳 `memohub archive` CLI 子命令、扩展 `memohub doctor --json` 脱敏诊断字段、在 `docker-compose.yml` 增加命名卷 `enterprise` profile（Redis + MinIO），并将评测擦除残留检查扩展至 13 张表。

## Impact

- **依赖与配置**：`pyproject.toml`（新增核心 `cryptography>=43.0.0`，`team` extra 新增 `redis>=5.2.0`）、`uv.lock`、`src/memohub/config.py`、`.env.example`、`docker-compose.yml`。
- **存储与内核**：`src/memohub/models.py`、`src/memohub/storage/base.py`、`src/memohub/storage/migrations/{sqlite,postgres}/005_v10_enterprise_tiering.sql`、`src/memohub/storage/{sqlite_repo,postgres_repo}.py`、`src/memohub/core/{cache_lock,kms,cold_archive,buffer_worker,dream_worker,engine}.py`。
- **薄壳与文档**：`src/memohub/api/app.py`、`src/memohub/cli.py`、`src/memohub/eval_runner.py`、`docs/openapi.json`。
- **测试门禁**：新增 `tests/test_v10_redis_s3_tiering.py`，扩展 `tests/storage_contract.py`、`tests/test_postgres_repo.py`、`tests/test_thin_shell_boundaries.py`、`tests/test_openapi_and_docker.py`。
