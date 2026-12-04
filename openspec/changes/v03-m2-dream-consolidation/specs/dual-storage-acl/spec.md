# Spec Delta

## MODIFIED Requirements

### Requirement: 主体级联擦除零残留（cascade_erase_subject）
系统 SHALL 提供 `cascade_erase_subject(ctx, space_id, subject_id)`，在校验擦除权限（个人空间仅本人可擦除；跨空间仅本人或同租户 `admin` 且不越权擦除他人个人空间）后，于单事务内彻底清除该主体在 `memory_items`（含以被擦除记忆作为 `parent_memory_id`/`parent_memory_ids` 血缘来源的衍生 `L2_observation`）、`memory_sources`、`memory_vec`/向量列、`memory_fts`、`memory_provenance`、`memory_revisions`、`user_profiles`、`memory_slots`、`review_queue`、`memory_links` 与孤立 `entities` 中的全部记录，且不误伤对照主体数据。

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

## ADDED Requirements

### Requirement: Dream 同桶查询、衰减更新与 FOR SHARE 原子提交契约
`StorageRepository` SHALL 提供双库对称方法 `list_active_l1_for_dream`、`update_memory_decay_weights`、`commit_dream_observation` 与 `list_active_spaces_for_dream`；所有查询与写入 MUST 强制绑定 `tenant_id`、PG `set_config('app.tenant_id', ...)` 与四档 SQL 权限校验，`commit_dream_observation` 在 PostgreSQL MUST 使用桶级 `pg_advisory_xact_lock` 与 `SELECT ... FOR SHARE` 校验全部父事实仍活跃且版本匹配，任一漂移 MUST 中止返回 `None`。

#### Scenario: PG FOR SHARE 在父事实并发失效或版本变更时中止提交 L2_observation
- **WHEN** 调用 `commit_dream_observation` 传入过期 `expected_parent_versions` 或已失效父事实 ID
- **THEN** 仓库 MUST 中止写入并返回 `None`，且不产生新的 `L2_observation` 或修改既有活跃观察
