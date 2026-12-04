# Spec Delta

## Purpose

定义 MemoHub v0.3-M2 同可见性桶异步 `L2_observation` 归纳与夜间 Dream 整理能力，确保高密度洞察生成绝不跨桶泄露私有记忆，并在 PostgreSQL 并发写入/擦除场景下保持零幽灵、零复活一致性。

## ADDED Requirements

### Requirement: 严格同可见性桶分区的 L2_observation 异步归纳
系统 SHALL 按 `(tenant_id, space_id, visibility, user_id if private else '*', agent_id if agent else '*', uri_bucket if restricted else '*')` 对活跃 L1 事实严格分桶后执行异步归纳，仅在同一可见性桶内产出 `memory_items(layer='L2_observation')` 并通过 `memory_provenance.parent_memory_id` 记录父记忆血缘；严禁将 `private` 或受限桶事实混入 `team` 观察。

#### Scenario: Alice 私有事实绝不污染团队 L2_observation
- **WHEN** Alice 在团队空间同时写入 `private` 与 `team` L1 事实并触发 Dream 归纳
- **THEN** 生成的 `team` `L2_observation` MUST 仅引用 `team` 桶父记忆且零包含 Alice 私有信息，Alice 的私有归纳结果对 `admin` 与其他成员完全不可见

### Requirement: 显式触发与可选后台调度的 Dream 整理与并发屏障
系统 SHALL 同时支持显式触发（`POST /v1/spaces/{space_id}/dream` 与 `memohub dream`）与默认关闭的可选后台定时调度（`MEMOHUB_DREAM_INTERVAL_S`）；PostgreSQL 路径 MUST 使用 `SELECT ... FOR SHARE`、桶级 Advisory Lock 与擦除纪元屏障，防止并发 `invalidate` 或 `cascade_erase_subject` 产生幽灵观察或复活已擦除主体。

#### Scenario: 显式触发 Dream 生成 L2_observation 并在并发擦除时中止提交
- **WHEN** 用户触发 `POST /v1/spaces/{space_id}/dream` 对同桶冗余事实执行归纳；另一用例在归纳窗口内并发触发 `cascade_erase_subject`
- **THEN** 正常路径 MUST 产出带完整血缘的 `L2_observation`；并发擦除路径 MUST 检测到擦除纪元变更并丢弃待提交观察，擦除后残留为 0
