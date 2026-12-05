# dual-storage-acl Delta Specification (v1.1-M2)

## ADDED Requirements

### Requirement: 演进专题页与实体别名表的 21 表 FORCE RLS 对称仓储契约
系统 SHALL 通过双库对称迁移 `009_v11_evolution_and_mental_models.sql` 新增 `mental_models` 与 `entity_aliases` 表，并在 PostgreSQL 16 上强制开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（使租户隔离表扩展至 21 张）。`StorageRepository` SHALL 在 SQLite 与 PostgreSQL 上对称提供专题页 CRUD、实体别名消解、按父记忆查关联观察及原子修订更新方法（共 82 个抽象方法），且 `cascade_erase_subject`、影响预览与零残留回扫 MUST 完整覆盖全部 21 表。

#### Scenario: 21 张租户表全部开启 PG FORCE RLS 且主体擦除零残留
- **WHEN** 在非超管（`NOSUPERUSER NOBYPASSRLS`）PostgreSQL 16 或 SQLite 中写入记忆、专题页与实体别名后执行 `cascade_erase_subject`
- **THEN** 跨租户查询 `mental_models` 与 `entity_aliases` MUST 严格返回空集，且主体级联擦除后 21 张表残留计数 MUST 严格为 `0`

#### Scenario: 过期临时事件退出默认查询但历史 as_of 回放仍可见
- **WHEN** 写入一条 `valid_from = T0`、`valid_to = T1`（`T1 < now`）且 `status = 'active'` 的临时事件
- **THEN** 默认查询（`as_of=None`）MUST 不返回该事件，而 `as_of` 位于 `[T0, T1)` 的历史回放 MUST 精确返回该事件

## MODIFIED Requirements

### Requirement: 同核双模存储与多文件顺序迁移
系统 SHALL 通过统一的 `StorageRepository` 抽象接口同时支持 Personal 模式（`SQLite + sqlite-vec + jieba FTS5`）与 Team/Infra 模式（`PostgreSQL 16 + pgvector + GIN FTS`），并在初始化时按文件名顺序执行 `migrations/{sqlite,postgres}/*.sql`（包含 `001_init.sql` 至 `009_v11_evolution_and_mental_models.sql`）。中文全文检索 MUST 统一在 Python 层通过 `jieba` 生成空格分隔的 `fts_tokens`，禁止强绑自定义编译的 `pg_jieba`。默认活跃查询（`as_of is None`）MUST 使用 `status = 'active' AND (valid_to IS NULL OR valid_to > now)`。

#### Scenario: SQLite 与 PostgreSQL 启动迁移双库同构
- **WHEN** `SqliteRepository.init_schema()` 或 `PostgresRepository.init_schema()` 被调用
- **THEN** 系统 MUST 顺序执行所有迁移文件，创建核心 7 表、`memory_slots`、`review_queue`、轻图 2 表、冷热分层 2 表、`erasure_requests`、配额账本 2 表、资源标签 3 表以及专题页与实体别名 2 表（`mental_models`、`entity_aliases`）共 21 张业务表与对应索引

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
- **THEN** PostgreSQL MUST 为 `tenant_quotas` 与 `usage_ledger` 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`，并建立租户时间/操作/空间对称聚合索引

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 008_v11_resources_and_tags 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `008_v11_resources_and_tags.sql`
- **THEN** 系统 MUST 在双库对称创建 `memory_resources`、`resource_chunks` 与 `memory_tags`（PG 租户隔离业务表总数达到 19 张），PostgreSQL MUST 为这 3 张新表全部开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（绑定 `current_setting('app.tenant_id', true)`），并建立 `resource_chunks` 向量 HNSW / `fts_tsv` GIN（SQLite 对应 `sqlite-vec` 与 `FTS5`）及 `memory_tags` 复合查找索引

#### Scenario: SQLite 与 PostgreSQL 顺序执行至 009_v11_evolution_and_mental_models 迁移
- **WHEN** 双库初始化运行全部迁移脚本至 `009_v11_evolution_and_mental_models.sql`
- **THEN** 系统 MUST 在双库对称创建 `mental_models` 与 `entity_aliases`（PG 租户隔离业务表总数达到 21 张），PostgreSQL MUST 为这 2 张新表全部开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（策略名 `mental_models_tenant_isolation`、`entity_aliases_tenant_isolation`），并建立 `(tenant_id, space_id, visibility, owner_scope, slug)` 与 `(tenant_id, space_id, visibility, owner_scope, canonical_alias)` 唯一索引
