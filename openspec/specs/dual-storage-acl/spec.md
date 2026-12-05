# dual-storage-acl Specification

## Purpose

定义 MemoHub「同核双模（Single Core, Dual Profile）」持久层契约、顺序 SQL 迁移机制、四档 SQL 下推访问控制（ACL）、PostgreSQL 行级安全隔离（FORCE RLS）以及主体级联擦除零残留能力（基线版本：`main @ b48e0c2`）。

## Requirements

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

### Requirement: 租户隔离与 PostgreSQL FORCE RLS 双保险
系统 MUST 在所有读写查询的 SQL `WHERE` 子句中强制绑定 `tenant_id = ctx.tenant_id`，且 PostgreSQL 所有业务表 MUST 开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（基于 `current_setting('app.tenant_id', true)`），每次事务访问前 MUST 执行 `SELECT set_config('app.tenant_id', %s, true)`。

#### Scenario: 跨租户同名用户与管理员零泄露
- **WHEN** `tenant_b` 的 `admin` 角色调用召回、列举、槽位读取或溯源接口尝试访问 `tenant_a` 的同名 `user_id` 数据
- **THEN** SQL 过滤与 PostgreSQL FORCE RLS MUST 阻断跨租户行，返回零条 `tenant_a` 数据

### Requirement: 四档可见性严格 SQL 下推 ACL
系统 MUST 在 SQL `WHERE` 层严格执行四档可见性最小权限隔离，严禁全表查出后在 Python 层补过滤：
- `private`：仅 `user_id/subject_id == ctx.user_id` 可见，**即使 `admin` 或空间 `owner` 亦不可越权读取他人 `private` 记录**；
- `agent`：仅 `agent_id == ctx.agent_id` 可见；
- `team`：仅空间 `owner`、具备 `admin` 角色或在 `memory_acl` 对该 `space_id` 具备有效权限者可见；
- `restricted`：仅具备 `admin` 角色或在 `memory_acl` 对该 `space_id` 且以边界安全方式匹配 `resource_uri_prefix` 具备有效授权者可见（空前缀与兄弟前缀如 `/finance` 匹配 `/finance2` MUST 被拒绝）。

#### Scenario: admin 角色不可越权读取他人 private 记忆或槽位
- **WHEN** 同租户 `admin` 用户在共享空间执行 `recall`、`list_slots` 或 `browse_uri`
- **THEN** 其他用户的 `private` 记忆与 `private` 槽位 MUST 不出现在返回结果中

#### Scenario: restricted URI 前缀边界安全隔离
- **WHEN** 用户仅获授 `mem://team/eng/finance` 的 `read` 权限并访问 `mem://team/eng/finance2/secret.md`
- **THEN** 系统 MUST 拒绝匹配兄弟前缀，不返回 `finance2` 下的受限记录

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

### Requirement: 空间配置持久化与审批人 SQL 权限校验
`StorageRepository` SHALL 提供对称的 `update_space_config(ctx, space_id, config_patch)` 与 `review_queue` CRUD/原子状态流转方法；所有审批队列查询与操作 MUST 在 SQL `WHERE` 层强制施加 `tenant_id` 隔离、PG `FORCE RLS` 与最小权限校验。

#### Scenario: PostgreSQL 非超管角色下跨租户访问 review_queue 零泄露
- **WHEN** 在开启 `FORCE ROW LEVEL SECURITY` 的 PostgreSQL 实例中切换至 `tenant_b` 事务查询 `review_queue`
- **THEN** `tenant_a` 的所有审批条目 MUST 被行级策略屏蔽，返回零条记录

### Requirement: Dream 同桶查询、衰减更新与 FOR SHARE 原子提交契约
`StorageRepository` SHALL 提供双库对称方法 `list_active_l1_for_dream`、`update_memory_decay_weights`、`commit_dream_observation` 与 `list_active_spaces_for_dream`；所有查询与写入 MUST 强制绑定 `tenant_id`、PG `set_config('app.tenant_id', ...)` 与四档 SQL 权限校验，`commit_dream_observation` 在 PostgreSQL MUST 使用桶级 `pg_advisory_xact_lock` 与 `SELECT ... FOR SHARE` 校验全部父事实仍活跃且版本匹配，任一漂移 MUST 中止返回 `None`。

#### Scenario: PG FOR SHARE 在父事实并发失效或版本变更时中止提交 L2_observation
- **WHEN** 调用 `commit_dream_observation` 传入过期 `expected_parent_versions` 或已失效父事实 ID
- **THEN** 仓库 MUST 中止写入并返回 `None`，且不产生新的 `L2_observation` 或修改既有活跃观察

### Requirement: 资源、切块、标签与受控 grep 的对称仓库契约
`StorageRepository` SHALL 提供双库对称抽象方法以支持资源入库与删除、切块向量/BM25 混合检索、标签写入与分页聚合统计、受四档 SQL ACL 过滤的精确 `grep` 候选扫描以及跨日期时间线索引查询；所有方法 MUST 在 SQL `WHERE` 层强制施加 `tenant_id`、PG `set_config('app.tenant_id', ...)` 与四档可见性最小权限规则。

#### Scenario: 非超管 PG 角色跨租户查询 memory_resources / resource_chunks / memory_tags 零泄露
- **WHEN** 在开启 `FORCE ROW LEVEL SECURITY` 的 PostgreSQL 实例中使用非超管 `NOBYPASSRLS` 角色切换至 `tenant_b` 事务查询 `tenant_a` 的资源、切块与标签
- **THEN** 数据库行级安全策略 MUST 阻断全部 `tenant_a` 行，返回零条记录

### Requirement: 演进专题页与实体别名表的 21 表 FORCE RLS 对称仓储契约
系统 SHALL 通过双库对称迁移 `009_v11_evolution_and_mental_models.sql` 新增 `mental_models` 与 `entity_aliases` 表，并在 PostgreSQL 16 上强制开启 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`（使租户隔离表扩展至 21 张）。`StorageRepository` SHALL 在 SQLite 与 PostgreSQL 上对称提供专题页 CRUD、实体别名消解、按父记忆查关联观察及原子修订更新方法（共 82 个抽象方法），且 `cascade_erase_subject`、影响预览与零残留回扫 MUST 完整覆盖全部 21 表。

#### Scenario: 21 张租户表全部开启 PG FORCE RLS 且主体擦除零残留
- **WHEN** 在非超管（`NOSUPERUSER NOBYPASSRLS`）PostgreSQL 16 或 SQLite 中写入记忆、专题页与实体别名后执行 `cascade_erase_subject`
- **THEN** 跨租户查询 `mental_models` 与 `entity_aliases` MUST 严格返回空集，且主体级联擦除后 21 张表残留计数 MUST 严格为 `0`

#### Scenario: 过期临时事件退出默认查询但历史 as_of 回放仍可见
- **WHEN** 写入一条 `valid_from = T0`、`valid_to = T1`（`T1 < now`）且 `status = 'active'` 的临时事件
- **THEN** 默认查询（`as_of=None`）MUST 不返回该事件，而 `as_of` 位于 `[T0, T1)` 的历史回放 MUST 精确返回该事件

### Requirement: Symmetric Scoped API Keys Table With PG16 FORCE RLS And 22-Table Zero-Residue Erasure
SQLite and PostgreSQL SHALL both apply `010_v11_scoped_keys.sql` adding `scoped_api_keys` with PostgreSQL `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` (`22` total tenant-isolated RLS tables, `86` symmetric `StorageRepository` abstract methods). `preview_subject_erasure`, `cascade_erase_subject`, and `verify_subject_erasure_residue` SHALL cover `scoped_api_keys` rows created by the target subject so zero subject residue remains across all 22 tables.

#### Scenario: Cross-tenant scoped key lookup is blocked by PostgreSQL FORCE RLS
- **WHEN** tenant A creates a scoped API key in PostgreSQL under non-superuser `NOBYPASSRLS`
- **THEN** querying `scoped_api_keys` with `app.tenant_id` set to tenant B MUST return zero rows
- **AND** `cascade_erase_subject` for the creator MUST leave zero residue in `scoped_api_keys`.
