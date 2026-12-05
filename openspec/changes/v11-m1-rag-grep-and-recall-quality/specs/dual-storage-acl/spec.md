# dual-storage-acl Delta Specification

## MODIFIED Requirements

### Requirement: 同核双模存储与多文件顺序迁移
系统 SHALL 通过统一的 `StorageRepository` 抽象接口同时支持 Personal 模式（`SQLite + sqlite-vec + jieba FTS5`）与 Team/Infra 模式（`PostgreSQL 16 + pgvector + GIN FTS`），并在初始化时按文件名顺序执行 `migrations/{sqlite,postgres}/*.sql`（包含 `001_init.sql` 至 `008_v11_resources_and_tags.sql`）。中文全文检索 MUST 统一在 Python 层通过 `jieba` 生成空格分隔的 `fts_tokens`，禁止强绑自定义编译的 `pg_jieba`。

#### Scenario: SQLite 与 PostgreSQL 启动迁移双库同构
- **WHEN** `SqliteRepository.init_schema()` 或 `PostgresRepository.init_schema()` 被调用
- **THEN** 系统 MUST 顺序执行所有迁移文件，创建核心 7 表、`memory_slots`、`review_queue`、轻图 2 表、冷热分层 2 表、`erasure_requests`、配额账本 2 表及资源标签 3 表（`memory_resources`、`resource_chunks`、`memory_tags`）共 19 张业务表与对应索引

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

### Requirement: 主体级联擦除零残留（cascade_erase_subject）
系统 SHALL 提供 `cascade_erase_subject(ctx, space_id, subject_id)`，校验擦除权限后在单事务内彻底清除该主体在 `memory_items`（含衍生 `L2_observation`）、`memory_sources`、`cold_archive_blobs`、`memory_resources`、`resource_chunks`、`memory_tags`、向量/FTS、`memory_provenance`、`memory_revisions`、`user_profiles`、`memory_slots`、`review_queue`、`memory_links` 与孤立 `entities` 的全部记录；若租户级擦除或该主体剩余冷归档为 0，MUST 覆写销毁其活跃 `subject_keys`；引擎层同步清理 S3 对象、Redis 缓存（含跨轮去重 `seen:` 键）与 Personal `.md` 投影。

#### Scenario: 级联擦除后全表与本地投影残留严格为 0
- **WHEN** 合法调用者对包含事实、原始源、画像与槽位的主体执行 `cascade_erase_subject`
- **THEN** 所有存储表及 Personal 本地 `.md` 投影中该主体残留记录数 MUST 严格为 `0`，且同空间其他主体数据保持完整

#### Scenario: 级联擦除后含 review_queue 在内全部 9 张表与本地投影残留严格为 0
- **WHEN** 合法调用者对同时拥有普通记忆、槽位、画像与 `review_queue` 条目（含待审/已批/已驳回/已取消/已撤回）的主体执行 `cascade_erase_subject`
- **THEN** 擦除返回计数 MUST 包含 `review_queue` 清理数，全部 9 张表及本地投影残留 MUST 严格为 `0`，且同空间其他主体审批条目保持完整

#### Scenario: 级联擦除后含 entities 与 memory_links 在内全部 11 张表残留严格为 0
- **WHEN** 合法调用者对同时拥有事实、槽位、审批条目以及轻图 `entities` 与 `memory_links` 的主体执行 `cascade_erase_subject`
- **THEN** 擦除返回计数 MUST 包含 `memory_links` 与 `entities` 清理数，全部 11 张表及本地投影残留 MUST 严格为 `0`，且同空间其他主体仍被引用的实体与边保持完整

#### Scenario: 级联擦除同步清除引用被擦除主体的衍生 L2_observation
- **WHEN** 团队共享 `L2_observation` 引用了 Alice 与 Bob 的父事实，随后对 Alice 执行 `cascade_erase_subject`
- **THEN** 该衍生 `L2_observation` 及关联索引、边与溯源 MUST 一并清零，且 Bob 自身的活跃 L1 事实保持完整

#### Scenario: 级联擦除同步清除冷归档对象、Redis 缓存并覆写销毁主体 DEK 实现 13 表零残留
- **WHEN** 主体 Alice 拥有已归档至 S3 的 L0 源、活跃 `subject_keys`、Redis 画像缓存及全套记忆数据，合法调用者对其执行 `erase_subject`
- **THEN** `cold_archive_blobs` 记录与 S3 密文对象 MUST 被彻底删除、Redis 缓存键被清除、`subject_keys` 活跃 `wrapped_dek` 被覆写为空并标记 `destroyed`，全部主体表活跃残留 MUST 严格为 `0`，且同空间对照主体 Bob 的归档对象与密钥完好无损

#### Scenario: 级联擦除后含 memory_resources、resource_chunks 与 memory_tags 在内全部主体表残留严格为 0
- **WHEN** 主体 Alice 同时拥有带标签的 `memory_items`、`rag_only` 资源 `memory_resources` / `resource_chunks` 以及其余全套记忆数据，合法调用者执行 `cascade_erase_subject` 或 `erase_subject`
- **THEN** 擦除返回计数 MUST 包含 `memory_resources`、`resource_chunks` 与 `memory_tags` 清理数，所有表及向量/FTS/缓存残留 MUST 严格为 `0`，且同空间对照主体 Bob 的资源、切块与标签完好无损

## ADDED Requirements

### Requirement: 资源、切块、标签与受控 grep 的对称仓库契约
`StorageRepository` SHALL 提供双库对称抽象方法以支持资源入库与删除、切块向量/BM25 混合检索、标签写入与分页聚合统计、受四档 SQL ACL 过滤的精确 `grep` 候选扫描以及跨日期时间线索引查询；所有方法 MUST 在 SQL `WHERE` 层强制施加 `tenant_id`、PG `set_config('app.tenant_id', ...)` 与四档可见性最小权限规则。

#### Scenario: 非超管 PG 角色跨租户查询 memory_resources / resource_chunks / memory_tags 零泄露
- **WHEN** 在开启 `FORCE ROW LEVEL SECURITY` 的 PostgreSQL 实例中使用非超管 `NOBYPASSRLS` 角色切换至 `tenant_b` 事务查询 `tenant_a` 的资源、切块与标签
- **THEN** 数据库行级安全策略 MUST 阻断全部 `tenant_a` 行，返回零条记录
