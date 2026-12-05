# dream-consolidation Specification

## Purpose
定义 MemoHub v0.3-M2 同可见性桶异步 `L2_observation` 归纳与夜间 Dream 整理能力，确保高密度洞察生成绝不跨桶泄露私有记忆，并在 PostgreSQL 并发写入/失效/擦除场景下保持零幽灵、零复活与 GDPR 擦除零残留。

## Requirements

### Requirement: 严格同可见性桶分区的 L2_observation 异步归纳
系统 SHALL 按 `(tenant_id, space_id, visibility, owner_scope)`（复用 `compute_entity_owner_scope`：`private`→`user:{user_id}`、`agent`→`agent:{agent_id}`、`restricted`→`uri:{normalized_uri_bucket}`、`team`→`team`）对活跃 L1 事实严格分桶后执行异步归纳，仅在同一可见性桶内产出 `memory_items(layer='L2_observation')`；归纳提示词 MUST 仅暴露桶内事实 `1..N` 整数编号并严格校验返回索引，产出正文 MUST 经 `WriteGuard` 净化，并通过 `memory_provenance.parent_memory_id`、`memory_links` 与 `attrs["parent_memory_ids"]` 记录完整血缘；严禁将 `private`、`agent` 或受限桶事实混入 `team` 观察。

#### Scenario: Alice 私有事实绝不污染团队 L2_observation
- **WHEN** Alice 在团队空间同时写入 3+ 条 `private` 事实与 3+ 条 `team` 事实并触发 Dream 归纳，随后 `admin` 与同空间 Bob 查询团队观察与召回
- **THEN** 生成的 `team` `L2_observation` MUST 仅引用 `team` 桶父记忆且零包含 Alice 私有信息；Alice 的 `private` `L2_observation` 对 `admin` 与 Bob 完全不可见

#### Scenario: 同桶重复触发 Dream 具备指纹幂等性
- **WHEN** 同一桶内活跃 L1 事实集合与版本未发生变化时连续两次触发 Dream 整理
- **THEN** 第二次执行 MUST 命中 `consolidation_fingerprint` 幂等跳过，不重复创建新的 `L2_observation` 且不产生重复版本

### Requirement: 显式触发与可选后台调度的 Dream 整理与并发屏障
系统 SHALL 同时支持显式触发（`POST /v1/spaces/{space_id}/dream` 与薄壳 `memohub dream`）与默认关闭的可选后台定时调度（`MEMOHUB_DREAM_INTERVAL_S=0`，大于 `0` 时在 lifespan 启停）；Dream 整理 MUST 先在同桶内合并规范化重复活跃 L1 事实并刷新确定性时间衰减权重 `decay_weight`；提交 `L2_observation` 时 PostgreSQL MUST 使用桶级 `pg_advisory_xact_lock` + `SELECT ... FOR SHARE` 父版本核验（SQLite 对称使用 `BEGIN IMMEDIATE` 父版本核验）并结合 `BufferWorker` 擦除纪元屏障，任何父事实并发失效、变更或主体被擦除时 MUST 中止提交且零复活。

#### Scenario: 显式触发 Dream 完成同桶去重、衰减刷新与 L2_observation 产出
- **WHEN** 空间内存在冗余重复 L1 事实及满足 `min_facts` 阈值的活跃 L1 事实时调用 `POST /v1/spaces/{space_id}/dream`
- **THEN** 系统 MUST 返回 HTTP `200` 及 `DreamResponse`，合并重复 L1 事实、刷新 `decay_weight` 并产出挂载于 `mem://.../observations/` 且具完整血缘的 `L2_observation`

#### Scenario: 归纳窗口内并发失效或级联擦除时并发屏障中止提交
- **WHEN** 模拟在 Dream 归纳 LLM 返回前并发触发父事实 `invalidate` 或 `cascade_erase_subject`
- **THEN** 擦除纪元或 `FOR SHARE` 父版本屏障 MUST 拦截并丢弃待提交观察，不写入幽灵 `L2_observation` 且擦除后残留为 0

### Requirement: 衍生 L2_observation 的 GDPR 级联擦除闭合
当执行 `cascade_erase_subject(ctx, subject_id, space_id)` 时，系统 MUST 在原有 11 表清理事务中一并定位并清除任何以被擦除记忆作为 `memory_provenance.parent_memory_id` 或 `attrs["parent_memory_ids"]` 血缘来源的衍生 `L2_observation`（含多成员共享团队观察），确保被擦除主体的信息绝不借由衍生洞察残留，同时保持未引用被擦除主体的其他成员 L1 事实完整。

#### Scenario: 擦除贡献成员后含其血缘的共享 L2_observation 同步清零且他人 L1 完整
- **WHEN** Alice 与 Bob 的团队 L1 事实共同归纳生成了团队 `L2_observation`，随后对 Alice 执行 `cascade_erase_subject`
- **THEN** 包含 Alice 血缘的该 `L2_observation` 及关联索引/边/溯源 MUST 彻底清除（残留为 `0`），同时 Bob 自身的 L1 事实保持完整

### Requirement: Dream 四动作精细演进、procedure 专轨、正负反馈与只读洞察接口
系统 SHALL 将 `DreamWorker` 升级为支持 `create / corroborate / refine / correct` 四动作精细演进（通过 `1..K` 既有观察整数索引防幻觉），并在每个可见性桶内为 `FactType.PROCEDURE` 建立独立演化轨。系统 SHALL 提供 `POST /v1/spaces/{space_id}/memories/{memory_id}:feedback` 记录正负反馈并调节召回排序权重，以及严格受 SQL 四档 ACL 约束的只读 `GET /v1/spaces/{space_id}/insights`。

#### Scenario: Dream 四动作与 procedure 正负反馈独立演进且洞察零越权
- **WHEN** 桶内存在既有 `L2_observation` 与多条 `procedure` 事实，执行 Dream 触发 `corroborate` / `refine` / `correct` 并对一条 `procedure` 记录正反馈与另一条记录负反馈
- **THEN** 既有观察 MUST 按对应动作完成强化/修订/替代并落 `memory_revisions`，正反馈 `procedure` 在相同语义召回中排位 MUST 高于负反馈项，且 `GET /insights` 严格零泄露他人 `private` 洞察
