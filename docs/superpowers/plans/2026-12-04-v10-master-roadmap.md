# MemoHub v1.0 Enterprise Capabilities Master Roadmap (M1–M4)

> 状态：已对齐启动（`/grill-me` 6/6 决策拍板，基线 `main @ 50d76dd` / `v0.3.0`）
> 执行模式：OpenSpec (`spec-driven`) + TDD + `/swarm`（研发 Worker 固定 `gemini-4-neon-xhigh`，独立整分支审查 Worker 固定 `gemini-4-carbon-high`）

## 1. 架构总则与不可违背约束

1. **同核双模不退化**：Personal 模式始终维持单进程零外置依赖（`SQLite + sqlite-vec + jieba FTS5 + 本地 .md`）；Redis 热缓存/分布式锁与 S3/MinIO/COS 加密冷归档通过统一抽象接口按需启用（`MEMOHUB_ENABLE_REDIS`、`MEMOHUB_ENABLE_ARCHIVE`），开启后缺凭证或连接配置立即抛 `ConfigurationError` 快速失败，严禁静默回退。
2. **DB 唯一真相源 + 密文冷归档透明回填**：对象存储仅承载经主体独立 `DEK`（`AES-256-GCM`）加密的 L0 原文密文；DB `cold_archive_blobs` 与 `memory_sources` 维护完整元数据、哈希与密钥指针，L2 溯源、`Reflect` Hop-3 与 `mem://.../refs/*.md` 读取时透明解密回填。
3. **可验证被遗忘权与零明文 PII 审计**：每个 `(tenant_id, subject_id)` 拥有由 `KmsProvider` 包裹的独立 `DEK`（`subject_keys` 仅存 `subject_id_hash`）；正式擦除同步清理全部 DB 表、Redis 缓存、S3 密文对象与 Personal `.md`，覆写销毁主体 `DEK`（Crypto-Shredding），执行独立零残留回扫并签发 `HMAC-SHA256` 防篡改 `DeletionCertificate`（`erasure_requests` 仅存 `subject_id_hash`）。
4. **最小错误面与第 4 薄壳边界**：`/console` 轻量 Web 治理控制台采用 FastAPI 原生托管零构建依赖 ES Modules（支持 `?embed=1` 宿主嵌入、零外网 CDN），纳入 `test_thin_shell_boundaries.py` AST 静态门禁，100% 仅通过 `/v1/*` REST API 交互。
5. **刻意排除范围（Non-Goals）**：不引入 Neo4j/FalkorDB、不引入 `boto3` 重型阻塞 SDK（统一采用原生异步 `httpx` + AWS SigV4）、不在 Helm Chart 中绑定外网 Bitnami subchart、不在审计或日志中留存任何明文密钥/主体 PII/真实公网 IP/本机盘符路径。

---

## 2. 四阶段 OpenSpec 里程碑切分

| 里程碑 | OpenSpec Change ID | 核心交付物 | 关键门禁 |
| :--- | :--- | :--- | :--- |
| **v1.0-M1** | `v10-m1-redis-s3-tiering` | `005_v10_enterprise_tiering.sql`（`subject_keys`、`cold_archive_blobs` 双库对称 + PG `FORCE RLS`）、可插拔 Redis 热缓存/分布式锁、`KmsProvider` 信封加密（Local + HTTP）、异步 S3/MinIO/COS SigV4 `AES-256-GCM` 冷归档与 L2 透明回填、`POST /v1/spaces/{space_id}/archive`、`memohub archive` CLI、`docker-compose.yml` `enterprise` profile | 13 表级联擦除零残留、PG16 `FORCE RLS` + Redis 7 + MinIO 真机联调全绿 |
| **v1.0-M2** | `v10-m2-crypto-erasure-cert` | `006_v10_erasure_requests.sql`（`erasure_requests` 双库对称 + PG `FORCE RLS`）、`POST /v1/subjects/{subject_id}/erasure`（`dry_run` 零副作用盘点 vs 正式擦除 + `DEK` 毁钥 + 独立零残留回扫 + `HMAC-SHA256` 签名 `DeletionCertificate`）、`GET /v1/erasure-requests/{request_id}`、兼容 `DELETE /v1/subjects/{subject_id}?dry_run=...`、MCP 薄壳扩展 | 被遗忘权前后对比、`DEK` 销毁后旧密文不可解密证明、签名防篡改校验 |
| **v1.0-M3** | `v10-m3-quotas-cost-and-helm` | `007_v10_quotas_and_ledger.sql`（`tenant_quotas`、`usage_ledger` 双库对称 + PG `FORCE RLS`）、QPS/月度 Token/记忆数/存储字节实时硬门禁（HTTP `429` + `Retry-After`）、五类模型操作 Token/成本台账与 `/v1/tenants/{tenant_id}/quotas` & `/usage`、受鉴权 `/metrics` Prometheus 端点、零外部 subchart `charts/memohub/` Helm Chart | 跨租户账单隔离（`403` + RLS）、`429` 精确拦截、`helm lint` & `helm template` 全套契约测试 |
| **v1.0-M4** | `v10-m4-web-console-and-release` | FastAPI `/console` 零构建「第 4 薄壳」Web 治理控制台（空间/检索与 Reflect、审批队列、槽位与四档 ACL、实体轻图、被遗忘权 `dry_run` 与证书核验、租户配额与成本看板 6 大模块 + `?embed=1`）、128 题 `Q1–Q16` 双语评测基准、`memohub-cloud` 全栈（PG16 + Redis + MinIO + Helm + Docker）验收报告与 `v1.0.0` 正式发版 | 128/128 `Q1–Q16` + 96/64/40 兼容全绿、薄壳 AST 零违规、3-job CI 全绿、Tag `v1.0.0` |
