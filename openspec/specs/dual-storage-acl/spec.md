# dual-storage-acl Specification

## Purpose

定义 MemoHub「同核双模（Single Core, Dual Profile）」持久层契约、顺序 SQL 迁移机制、四档 SQL 下推访问控制（ACL）、PostgreSQL 行级安全隔离（FORCE RLS）以及主体级联擦除零残留能力（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: 同核双模存储与多文件顺序迁移
系统 SHALL 通过统一的 `StorageRepository` 抽象接口（当前 29 个抽象方法）同时支持 Personal 模式（`SQLite + sqlite-vec + jieba FTS5`）与 Team/Infra 模式（`PostgreSQL 16 + pgvector + GIN FTS`），并在初始化时按文件名顺序执行 `migrations/{sqlite,postgres}/*.sql`（当前包含 `001_init.sql` 与 `002_v02_slots.sql`）。中文全文检索 MUST 统一在 Python 层通过 `jieba` 生成空格分隔的 `fts_tokens`，禁止强绑自定义编译的 `pg_jieba`。

#### Scenario: SQLite 与 PostgreSQL 启动迁移双库同构
- **WHEN** `SqliteRepository.init_schema()` 或 `PostgresRepository.init_schema()` 被调用
- **THEN** 系统 MUST 顺序执行所有迁移文件，创建核心 7 表（`spaces`、`memory_sources`、`memory_items`、`user_profiles`、`memory_provenance`、`memory_revisions`、`memory_acl`）与 `memory_slots` 表及对应索引

#### Scenario: 双模延迟加载依赖隔离
- **WHEN** 系统在 Personal 模式下运行（未安装 `psycopg`/`pgvector`）或在 Team 模式下运行（未安装 `sqlite-vec`）
- **THEN** 应用与 CLI MUST 正常启动并仅加载当前模式所需的存储后端驱动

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
系统 SHALL 提供 `cascade_erase_subject(ctx, space_id, subject_id)`，在校验擦除权限（个人空间仅本人可擦除；跨空间仅本人或同租户 `admin` 且不越权擦除他人个人空间）后，于单事务内彻底清除该主体在 `memory_items`、`memory_sources`、`memory_vec`/向量列、`memory_fts`、`memory_provenance`、`memory_revisions`、`user_profiles` 与 `memory_slots` 中的全部记录，且不误伤对照主体数据。

#### Scenario: 级联擦除后全表与本地投影残留严格为 0
- **WHEN** 合法调用者对包含事实、原始源、画像与槽位的主体执行 `cascade_erase_subject`
- **THEN** 所有存储表及 Personal 本地 `.md` 投影中该主体残留记录数 MUST 严格为 `0`，且同空间其他主体数据保持完整
