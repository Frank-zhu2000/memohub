# Spec Delta

## MODIFIED Requirements

### Requirement: 同核双模存储与多文件顺序迁移
系统 SHALL 通过统一的 `StorageRepository` 抽象接口同时支持 Personal 模式（`SQLite + sqlite-vec + jieba FTS5`）与 Team/Infra 模式（`PostgreSQL 16 + pgvector + GIN FTS`），并在初始化时按文件名顺序执行 `migrations/{sqlite,postgres}/*.sql`（包含 `001_init.sql` 至 `007_v10_quotas_and_ledger.sql`）。中文全文检索 MUST 统一在 Python 层通过 `jieba` 生成空格分隔的 `fts_tokens`，禁止强绑自定义编译的 `pg_jieba`。

#### Scenario: SQLite 与 PostgreSQL 启动迁移双库同构
- **WHEN** `SqliteRepository.init_schema()` 或 `PostgresRepository.init_schema()` 被调用
- **THEN** 系统 MUST 顺序执行所有迁移文件，创建核心 7 表、`memory_slots`、`review_queue`、轻图 2 表、冷热分层 2 表、`erasure_requests` 及配额账本 2 表（`tenant_quotas`、`usage_ledger`）共 16 张业务表与对应索引

#### Scenario: 双模延迟加载依赖隔离
- **WHEN** 系统在 Personal 模式下运行（未安装 `psycopg`/`pgvector`/`redis`）或在 Team 模式下运行（未安装 `sqlite-vec`）
- **THEN** 应用与 CLI MUST 正常启动并仅加载当前模式与已启用特性所需的存储后端驱动

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 003_v02_review_queue 迁移
- **WHEN** 双库初始化运行全部迁移脚本
- **THEN** PostgreSQL MUST 为 `review_queue` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（绑定 `app.tenant_id`）并建立空间/状态/主体/提交者索引

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 004_v03_light_graph 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `004_v03_light_graph.sql`
- **THEN** PostgreSQL MUST 为 `entities` 与 `memory_links` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（策略名 `entities_tenant_isolation`、`memory_links_tenant_isolation`），并建立规范化实体唯一索引与边邻接索引

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 005_v10_enterprise_tiering 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `005_v10_enterprise_tiering.sql`
- **THEN** PostgreSQL MUST 为 `subject_keys` 与 `cold_archive_blobs` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（策略名 `subject_keys_tenant_isolation`、`cold_archive_blobs_tenant_isolation`），并建立 `(tenant_id, subject_id_hash, status)` 与 `(tenant_id, space_id, subject_id)` 对称索引

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 006_v10_erasure_requests 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `006_v10_erasure_requests.sql`
- **THEN** PostgreSQL MUST 为第 14 张表 `erasure_requests` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（策略名 `erasure_requests_tenant_isolation`），表结构零明文 `subject_id` 字段且跨租户查询零泄露

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 007_v10_quotas_and_ledger 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `007_v10_quotas_and_ledger.sql`
- **THEN** PostgreSQL MUST 为 `tenant_quotas` 与 `usage_ledger` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（共 16 张租户隔离表），并建立租户时间/操作/空间对称聚合索引
