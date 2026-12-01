# Design

## Context

参见 `proposal.md` 的动机与范围。当前 `main @ b48e0c2` 已完成：
- 双模存储 `SqliteRepository` / `PostgresRepository`（29 抽象方法），迁移至 `002_v02_slots.sql`；
- `spaces` 表已内置 `config_json`（SQLite `TEXT` / PG `JSONB`）映射到 `SpaceRecord.config: dict[str, Any]`；
- `memory_slots` 已具备 CAS 乐观锁（PG 无 NUL 字节 Advisory Lock + `FOR UPDATE`）、四档 SQL 下推 ACL、双时间轴 `as_of` 与 `cascade_erase_subject` 零残留擦除；
- `BufferWorker` 在 `Phase 1 (read-only + LLM/Embed)` → `Phase 2 (erasure epoch check)` → `Phase 3 (DB mutations)` 三段式管线中完成批抽。

本设计解决如何在零污染现有检索索引、严守 `AGENTS.md` §2.3 隐私红线的前提下，将团队共享审批流、槽位冲突提案与一键撤回接入单核双模架构。

## Goals / Non-Goals

**Goals:**
- 双库对称新增 `review_queue`（`003_v02_review_queue.sql`），PostgreSQL 强制开启 `ENABLE` + `FORCE ROW LEVEL SECURITY`；
- 待审记录 100% 隔离于 `review_queue.payload_json`，绝不污染 `memory_items` / 向量 / FTS / `memory_slots` / `user_profiles`；
- 批抽阶段无缝扩展 `S1..SK` 活跃槽位防幻觉整数映射，确保普通对话永远不能直接覆盖高风险槽位；
- 审批与撤回均在数据库事务内完成原子落库与 CAS `409` 防漂移，并完整写入 `memory_revisions`；
- 薄壳 REST + 2 个新增 MCP 工具（总计 9 个）保持严格 AST 隔离与 OpenAPI / `SKILL.md` 同步。

**Non-Goals:**
- 不引入异步 Webhook 审批回调、邮件/IM 通知或第三方工作流引擎；
- 不对已有已审批历史提供多级审批链（本版本为单级审批：任一授权审批人即可决策）。

## Decisions

### 1. 双库 DDL 设计（`003_v02_review_queue.sql`）与 PG FORCE RLS

在 `src/memohub/storage/migrations/sqlite/003_v02_review_queue.sql` 与 `postgres/003_v02_review_queue.sql` 对称新增 `review_queue` 表：

```text
review_queue:
  id                   TEXT PRIMARY KEY          -- revq_<hex12>
  tenant_id            TEXT NOT NULL
  space_id             TEXT NOT NULL
  subject_id           TEXT NOT NULL
  kind                 TEXT NOT NULL             -- 'memory_item' | 'slot_update'
  status               TEXT NOT NULL             -- 'pending' | 'approved' | 'rejected' | 'cancelled' | 'retracted'
  visibility           TEXT NOT NULL             -- 'private' | 'agent' | 'team' | 'restricted'
  uri_path             TEXT NOT NULL DEFAULT ''  -- 用于 restricted 前缀校验与展示
  target_key           TEXT NOT NULL DEFAULT ''  -- slot_update 时为 slot_key；memory_item 时为 content_hash
  expected_version     INTEGER NULL              -- slot_update 基准版本（0 表示新建）
  payload_json         TEXT / JSONB NOT NULL     -- 完整待审数据（fact/source_ids/valid_from 或 proposed_value/value_type/schema/reason）
  snapshot_json        TEXT / JSONB NOT NULL     -- 批准时写入 {applied_target_id, previous_value, previous_version, applied_version}
  submitted_by         TEXT NOT NULL             -- 提交者 user_id
  submitted_agent_id   TEXT NOT NULL DEFAULT 'default'
  decided_by           TEXT NULL
  decision_reason      TEXT NOT NULL DEFAULT ''
  created_at           TEXT / TIMESTAMPTZ NOT NULL
  decided_at           TEXT / TIMESTAMPTZ NULL
  retracted_at         TEXT / TIMESTAMPTZ NULL
```

- **索引**：
  - `idx_review_queue_space_status(tenant_id, space_id, status, created_at DESC)`
  - `idx_review_queue_subject(tenant_id, space_id, subject_id, status)`
  - `idx_review_queue_submitter(tenant_id, space_id, submitted_by, status)`
- **PostgreSQL RLS**：
  - `ALTER TABLE review_queue ENABLE ROW LEVEL SECURITY;`
  - `ALTER TABLE review_queue FORCE ROW LEVEL SECURITY;`
  - `CREATE POLICY tenant_isolation_review_queue ON review_queue USING (tenant_id = current_setting('app.tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.tenant_id', true));`
  - 同步在 `tests/test_postgres_repo.py` 将 `review_queue` 加入 `_TENANT_TABLES` 并更新抽象方法计数断言。

**理由与替代方案**：独立建表存放 `payload_json`，相比在 `memory_items` 中加入 `status='pending_review'`，彻底避免了 `sqlite-vec` / `pgvector` 与 FTS5/GIN 索引被未审核内容污染，且 `memory_item` 与 `slot_update` 统一由一张队列与一套 API 管理。

### 2. 空间 `review_policy` 与隐私豁免规则

- 枚举 `ReviewPolicy(StrEnum)`: `NONE = "none"`, `RESTRICTED_ONLY = "restricted_only"`, `TEAM_AND_RESTRICTED = "team_and_restricted"`, `ALL = "all"`。
- 读取解析 `effective_review_policy(space: SpaceRecord | None, space_id: str) -> ReviewPolicy`：
  - 若 `space.config.get("review_policy")` 存在且合法则使用之；
  - 否则 Personal 空间默认 `NONE`，Team / Project / Infra 默认 `RESTRICTED_ONLY`。
- 路由判定函数 `requires_review(policy: ReviewPolicy, visibility: Visibility, *, is_slot_conflict: bool, actor_is_approver: bool, require_self_approval: bool = False) -> bool`：
  - 若 `is_slot_conflict` 为真：始终返回 `True`（无论 `policy` 与发起者角色为何，普通对话永不直写槽位）；
  - 若 `visibility == Visibility.PRIVATE`：普通记忆始终返回 `False`（严守 `AGENTS.md` §2.3，防止他人通过审批队列窥探 `private` 记忆）；
  - 若 `actor_is_approver` 为真且 `require_self_approval` 为假：普通 `retain` 事实默认直通落库（兼顾真实团队管理员操作效率，且自然兼容既有 v0.1 接受测试与 `Q5-03` 中空间 `owner`/`admin` 写入 `restricted` 数据的既有契约）；
  - `NONE` → `False`；
  - `RESTRICTED_ONLY` → `visibility == Visibility.RESTRICTED`；
  - `TEAM_AND_RESTRICTED` → `visibility in {Visibility.TEAM, Visibility.RESTRICTED}`；
  - `ALL` → `visibility in {Visibility.TEAM, Visibility.RESTRICTED, Visibility.AGENT}`。

### 3. 批抽 `S1..SK` 槽位整数映射与冲突提案

- 扩展 `models.py`：`SlotProposal(slot_index: int, proposed_value: Any, reason: str = "", confidence: float = 0.8)`，在 `ExtractionResult` 新增 `slot_proposals: list[SlotProposal] = Field(default_factory=list)`（完全向后兼容既有 JSON 响应）。
- `BufferWorker._process_actor_subbatch()` Phase 1：
  - 额外调用 `self.repo.list_slots(actor_ctx, space_id, subject_id=item_user_id)` 获取当前主体活跃槽位，按确定性顺序（`slot_key ASC`）编号 `1..K`；
  - 仅在 `active_slots` 非空时，在 `extract_facts_and_profile(..., existing_slots=[(1, key, value, value_type), ...])` Prompt 中附加 `[S1] <slot_key> = <json_value>` 段，指令 LLM 仅当对话明确声称该槽位值发生变更时输出 `slot_proposals`（禁止编造未列出的槽位）；
  - Phase 3 校验每条提案：`slot_index` 为合法整数且在 `1..K` 内、`proposed_value` 经过 `validate_slot_value` 类型校验且与当前 `slot.value` 不相等 → 写入 `review_queue(kind='slot_update', target_key=slot.slot_key, expected_version=slot.version, visibility=slot.visibility, uri_path=slot_uri(...))`；
  - 同批次中若普通事实命中 `requires_review(...) == True`：改为写入 `review_queue(kind='memory_item', status='pending')`，跳过直写 `memory_items`、跳过自动失效旧事实及跳过更新共享 `user_profiles`（直到审批通过时再物化）。
  - 注意：**擦除纪元检查（Phase 2）覆盖全部 Phase 3 写入**，防止并发擦除期间将已擦除主体重新写入 `review_queue`。

### 4. 事务、并发锁与原子审批/撤回语义

- **并发决策防竞态**：
  - SQLite 使用 `BEGIN IMMEDIATE` 事务；PostgreSQL 对目标 `review_queue` 行执行 `SELECT ... FOR UPDATE`，以及涉及 `memory_slots` 时按既定无 NUL 字节 `pg_advisory_xact_lock` + `FOR UPDATE` 顺序加锁，防止双重审批或审批与槽位直写竞态。
  - 状态前置校验：`approve`/`reject`/`cancel` 要求 `status == 'pending'`（否则抛 `ConflictError` → HTTP `409`）；`retract` 要求 `status == 'approved'`（否则抛 `ConflictError` → HTTP `409`）。
- **审批物化（`approve_review`）**：
  - `kind == 'memory_item'`：在引擎层先对 `payload_json["text"]` 复验 `WriteGuard(reject_untrusted=True)` 并调用 `ModelRouter.embed([text])` 生成真实向量（在写事务外完成外部 I/O，避免长事务持锁！），随后在单 DB 事务内锁定 `review_queue` 行确认仍为 `pending`，原子写入 `memory_items` + `memory_vec`/`embedding` + `memory_fts` + `memory_provenance` + `memory_revisions(action="review_approved")` 并更新 `review_queue(status='approved', snapshot_json={applied_target_id: memory_id})`。
  - `kind == 'slot_update'`：在引擎层复验 `WriteGuard` 与 `validate_slot_value`，在单 DB 事务内锁定 `review_queue` 行与目标 `memory_slots`，校验 `current_version == expected_version`（不匹配抛 `ConflictError` → HTTP `409`，事务回滚、提案保持 `pending`），原子写入新槽位版本 + `memory_revisions(action="review_approved")` 并记录快照 `{applied_target_id, slot_key, previous_exists, previous_value, previous_value_type, previous_version, applied_version}`。
- **一键撤回（`retract_review`）**：
  - `kind == 'memory_item'`：单事务内确认 `status == 'approved'`，将 `applied_target_id` 对应活跃记忆置为 `status='invalidated'`、`valid_to = expired_at = now`、`version += 1`，写 `memory_revisions(action="review_retracted")`，更新 `review_queue(status='retracted', retracted_at=now)`。
  - `kind == 'slot_update'`：单事务内锁定 `review_queue` 与目标槽位，校验目标槽位当前活跃版本是否严格等于 `snapshot["applied_version"]`（否则抛 `ConflictError` → HTTP `409` 保护后续更新）；若 `snapshot["previous_exists"]` 为真则写入 `applied_version + 1` 恢复 `previous_value` 与 `previous_value_type`；否则将当前槽位置为 `invalidated`；写 `memory_revisions(action="review_retracted")`，更新 `review_queue(status='retracted')`。
  - 审批或撤回涉及 Personal 空间时刷新本地 `.md` 投影。

### 5. 审阅权限矩阵（SQL 下推 + 引擎校验）

| 角色 / 主体 | 查看共享提案 | 查看他人私有槽位提案 | `cancel` (`pending`) | `approve` / `reject` / `retract` |
| --- | --- | --- | --- | --- |
| 跨租户任意角色 | ❌ 0 泄露 (SQL + RLS) | ❌ 0 泄露 | ❌ `404`/`403` | ❌ `404`/`403` |
| 同空间无关 `member` | ❌ 不可见 / `403` | ❌ 不可见 | ❌ `403` | ❌ `403` |
| 提案提交者本人 (`submitted_by`) | ✅ 仅本人提交项 | ✅ 若本人亦为槽位主体 | ✅ 仅 `pending` | ❌ `403`（除非亦具备审批权或为本人私有槽位） |
| 空间 `owner` / `admin` 角色 / 空间 `AclPermission.ADMIN` | ✅ 空间全部共享项 | ❌ **绝不可见**（`AGENTS.md` §2.3） | ❌ `403`（非本人提交） | ✅ 共享提案全部可操作 |
| 私有槽位主体本人 | 按上述成员/审批权规则 | ✅ 仅本人私有槽位提案 | ✅ 本人提交的 `pending` | ✅ 本人私有槽位提案可审批/撤回 |

### 6. REST API、MCP 薄壳与零残留清单

- **REST 路由（`src/memohub/api/app.py`，新增 OpenAPI tag `"reviews"`）**：
  - `PATCH /v1/spaces/{space_id}/config` → 更新 `review_policy`（返回 `SpaceRecord`）
  - `POST /v1/spaces/{space_id}/reviews` → 显式提交待审记忆或槽位更新提案（返回 `201` `ReviewItem`）
  - `GET /v1/spaces/{space_id}/reviews` → 按 `status` / `kind` / `subject_id` 分页列举授权可见队列（返回 `ReviewListResponse`）
  - `GET /v1/spaces/{space_id}/reviews/{review_id}` → 获取单条提案详情（`404`/`403`）
  - `POST /v1/spaces/{space_id}/reviews/{review_id}:approve` → 原子审批（`200` `ReviewItem`，冲突 `409`，鉴权失败 `403`）
  - `POST /v1/spaces/{space_id}/reviews/{review_id}:reject` → 驳回（`200` `ReviewItem`）
  - `POST /v1/spaces/{space_id}/reviews/{review_id}:cancel` → 提交者取消（`200` `ReviewItem`）
  - `POST /v1/spaces/{space_id}/reviews/{review_id}:retract` → 一键撤回（`200` `ReviewItem`，版本漂移 `409`）
- **MCP 薄壳（`src/memohub/mcp_server/server.py`，纯 HTTP 转发，零核心/存储导入）**：
  - `memory_review_list(space_id=None, status="pending", kind=None, subject_id=None, limit=50)`
  - `memory_review_decide(review_id, action, space_id=None, reason="")`（`action` 校验为 `approve`/`reject`/`retract`/`cancel`，转发至对应 `:action` 端点）
- **`cascade_erase_subject` 零残留 9 表清单**：
  1. `memory_items` 2. `memory_sources` 3. `memory_vec` / `embedding` 4. `memory_fts` 5. `memory_provenance` 6. `memory_revisions` 7. `user_profiles` 8. `memory_slots` 9. **`review_queue`** + Personal 本地 `.md` 投影。

## Risks / Trade-offs

- **[Risk] 审批 `memory_item` 时外部 `ModelRouter.embed()` 与事务并发竞争** → Mitigation：先在无锁状态下校验输入并计算 Embedding，再进入短写事务锁定 `review_queue` 行验证仍为 `pending` 后原子提交；若已被并发审批则事务直接抛 `ConflictError(409)` 丢弃本次向量，零长事务锁表风险。
- **[Risk] 批抽 Prompt 增加 `S1..SK` 槽位列表导致 Token 增长或 LLM 误报无变更提案** → Mitigation：仅在主体存在活跃槽位时附加槽位段（上限取前 50 个活跃槽位），后端严格比对规范化后的 `proposed_value != current_slot.value` 并丢弃相等或越界提案。
- **[Risk] 团队空间默认 `review_policy="restricted_only"` 对既有 v0.1 测试与 `Q5-03` 的回归影响** → Mitigation：实查确认 `Q5-03`、`test_week2_acceptance.py`、`test_week3_acceptance.py`、`test_week4_stress_and_pilot.py` 与 `test_buffer_and_bitemporal.py` 中通过 `retain` 写入 `restricted` 的发起者全部为空间 `owner` 或 `admin` 角色；通过「审批人默认直通 + 可选 `review_require_self_approval=true` 严格四眼模式」，既严格拦截普通成员的 `restricted` 共享写入，又 100% 保持既有 198 条测试与 Q1–Q5 零改动通过。

## Migration Plan

1. 增量迁移 `003_v02_review_queue.sql` 对存量 SQLite 与 PostgreSQL 完全向后兼容（`CREATE TABLE IF NOT EXISTS` + `CREATE INDEX IF NOT EXISTS` + `DROP POLICY IF EXISTS / CREATE POLICY`），老表 `spaces.config_json` 无需 ALTER。
2. 零停机回滚路径：未启用审批流的空间可通过 `review_policy="none"` 即时旁路；若需回滚版本，保留未落库的 `review_queue` 数据不影响 v0.1/M1 表结构读写。
