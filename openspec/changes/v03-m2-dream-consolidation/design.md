# Design

## Context

MemoHub v0.3-M1 已在 SQLite + PostgreSQL（`FORCE RLS`）双库中稳定落地 11 表架构、可见性桶规范化（`compute_entity_owner_scope`）与关系型轻图。v0.3-M2 在**不新增额外数据表**的前提下，复用既有 `MemoryLayer.L2_OBSERVATION`、`memory_provenance.parent_memory_id`、`memory_links` 与 `attrs_json`，构建严格同可见性桶隔离的异步归纳与夜间 Dream 整理引擎，并通过 PostgreSQL `pg_advisory_xact_lock` + `SELECT ... FOR SHARE` + `BufferWorker` 擦除纪元三重屏障消除并发失效/擦除下的幽灵观察与主体复活风险。

## Goals / Non-Goals

**Goals:**
- 按 `(tenant_id, space_id, visibility, owner_scope)` 严格同可见性桶分区归纳 `L2_observation`，绝不跨桶混合任何事实；
- 在 Dream 周期内完成三件事：同桶规范化冗余 L1 去重合并、确定性时间衰减权重 `decay_weight` 刷新、`L2_observation` 归纳（带 `1..N` 整数父索引防幻觉校验 + `WriteGuard` 净化 + `consolidation_fingerprint` 幂等跳过）；
- 同时提供显式触发（`POST /v1/spaces/{space_id}/dream`、纯 HTTP 薄壳 `memohub dream`）与默认关闭的可选后台定时调度（`MEMOHUB_DREAM_INTERVAL_S=0`）；
- PG 采用 `pg_advisory_xact_lock` + `SELECT ... FOR SHARE` 父版本校验，SQLite 对称采用 `BEGIN IMMEDIATE` 父版本校验，与 `BufferWorker` 擦除纪元屏障协同阻断并发幽灵/复活；
- 升级 `cascade_erase_subject` 在单事务内级联清除引用被擦除主体记忆的衍生 `L2_observation`；
- 扩展 `RecallFilters.layers` SQL 下推与 `mem://.../observations/` 浏览视图，并同步 `docs/openapi.json`。

**Non-Goals:**
- 不新增数据库表或新的迁移文件（复用现有 11 张表）；
- 不跨可见性桶拼接归纳任何事实；
- 不在 `cli.py` 引入内核/存储依赖（`memohub dream` 严格走 HTTP 薄壳）；
- 不实现 v0.3-M3（`Reflect`）、v0.3-M4（`refs/*.md`/Mermaid/96 题）或 v1.0 特性。

## Decisions

### 1. 同可见性桶键与 URI 挂载规则
- **桶键计算**：完全复用 `src/memohub/storage/base.py` 的 `compute_entity_owner_scope(item.visibility, user_id=item.user_id, agent_id=item.agent_id, uri_path=item.uri_path)`：
  - `private` → `user:{user_id}`（仅 `ctx.user_id == item.user_id` 可见与可触发）
  - `agent` → `agent:{agent_id}`（仅 `ctx.agent_id == item.agent_id` 可见与可触发）
  - `restricted` → `uri:{normalize_restricted_uri_bucket(item.uri_path)}`（要求 `admin` 或该前缀 `write`/`admin` 权限）
  - `team` → `team`（要求空间写权限）
- **观察 URI 路径**：
  - Personal 空间：`mem://personal/{user_id}/observations/{obs_id}.md`
  - Team 桶：`mem://team/{space_slug}/observations/{obs_id}.md`
  - Restricted 桶：`{normalized_uri_bucket}/observations/{obs_id}.md`（天然满足四档受限前缀 SQL ACL！）
  - Agent 桶：`mem://agent/{agent_id}/observations/{obs_id}.md`
  - Team 空间中的 Private 桶：`mem://private/{user_id}/observations/{obs_id}.md`
- **Personal `.md` 投影**：Personal 模式下，在 `UriProjector` 同步/擦除时确保 `observations/` 下的观察文件可读且擦除时彻底清零。

### 2. 双库存储契约扩展（`StorageRepository` + SQLite & PostgreSQL 对称实现）
新增 4 个 `async def` 抽象方法（全量严格 `tenant_id` 隔离 + PG `_tenant_tx` `set_config` + 四档 SQL ACL）：
1. `list_active_l1_for_dream(ctx, space_id, *, visibility=None, limit=500) -> list[MemoryItem]`:
   - 返回调用者在 `space_id` 内**具备写权限**（`private` 严格本人；`agent` 严格本 agent；`team` 需空间写权限；`restricted` 需 `admin` 或对应前缀 `write`/`admin` ACL）的活跃 L1 事实（`layer = 'L1_fact' AND status = 'active' AND valid_to IS NULL`），按 `recorded_at DESC, id ASC` 有界返回；
2. `update_memory_decay_weights(ctx, space_id, weights: dict[str, float]) -> int`:
   - 仅更新调用者具备写权限且仍处于活跃状态的记忆 `attrs_json` 中的 `decay_weight` 浮点字段（不递增 `version`、不破坏业务内容，避免触发无谓指纹漂移）；
3. `commit_dream_observation(ctx, observation: MemoryItem, embedding: list[float], *, bucket_scope: str, expected_parent_versions: dict[str, int], parent_source_pairs: list[tuple[str, str]], supersede_existing_in_bucket: bool = True) -> MemoryItem | None`:
   - **PostgreSQL 并发屏障**：
     1. 获取事务级桶锁：`SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))`（key=`f"dream:{ctx.tenant_id}:{observation.space_id}:{observation.visibility.value}:{bucket_scope}"`）；
     2. 校验桶写权限（`private` 仅 `observation.user_id == ctx.user_id`，`agent` 仅 `observation.agent_id == ctx.agent_id`，`team` 校验 `can_write_space`，`restricted` 无条件校验 `admin` 或 URI `write`/`admin` ACL）；
     3. **`SELECT id, version, status, valid_to FROM memory_items WHERE tenant_id = %s AND space_id = %s AND id = ANY(%s) FOR SHARE`**：核验 `len(rows) == len(expected_parent_versions)` 且每条父事实均为 `status = 'active' AND valid_to IS NULL AND version == expected_parent_versions[id]`；若任一条漂移或被删，立即回滚/中止并返回 `None`；
     4. 若 `supersede_existing_in_bucket=True`，将同 `(tenant_id, space_id, visibility, layer='L2_observation', attrs_json->>'bucket_scope' = bucket_scope)` 的既有活跃观察软失效（`status = 'invalidated', valid_to = now, expired_at = now, version = version + 1`）并写 `memory_revisions`；
     5. 插入新 `L2_observation`（含 `embedding` 与 `jieba` `fts_tokens`）、写 `memory_provenance(tenant_id, obs.id, source_id, parent_memory_id, created_at)`（`ON CONFLICT (memory_id, source_id) DO NOTHING` 防止多父同源主键冲突）、为每个父事实写 `memory_links(from=obs.id, to=parent_id, link_type='related', entity_id='', weight=1.0)` 并写 `memory_revisions(action='dream_consolidate')`；
   - **SQLite 对称实现**：`BEGIN IMMEDIATE` 单事务内执行等价权限核验、全部父事实活跃+版本核验、同桶旧观察软失效、新观察/向量/FTS/溯源/边/修订原子写入；任一父事实漂移即中止返回 `None`；
4. `list_active_spaces_for_dream(ctx, *, limit=100) -> list[SpaceRecord]`:
   - 供可选后台定时调度器发现租户下活跃空间（严格 `tenant_id` 隔离，Personal 模式仅返回本人个人空间）。

### 3. `cascade_erase_subject` 衍生 `L2_observation` 闭合
- 在 SQLite 与 PostgreSQL 的 `cascade_erase_subject` 单事务中，收集初始 `erased_memory_ids`（`user_id = subject_id`）后，追加一次闭合查询：找出目标空间内所有 `layer = 'L2_observation'` 且满足以下任一条件的观察 ID 并合入 `erased_memory_ids`：
  - `EXISTS (SELECT 1 FROM memory_provenance p WHERE p.tenant_id = m.tenant_id AND p.memory_id = m.id AND p.parent_memory_id IN (erased_memory_ids))`
  - 或 `m.attrs_json` 的 `parent_memory_ids` 数组包含任一 `erased_memory_ids`（SQLite `json_each` / PG `jsonb_array_elements_text`）；
- 随后按原有顺序删除 `memory_links`、`memory_vec`、`memory_fts`、`memory_provenance`、`memory_revisions`、`memory_items`、`entities` 等全部 11 张表，确保衍生洞察零残留且不误删其他成员的 L1 事实。

### 4. `DreamWorker`、`ModelRouter.consolidate`、API 与 CLI
- **`ModelRouter.consolidate(facts: list[tuple[int, str]], existing_observations: list[str]) -> ConsolidationResult`**（并在 `FakeModelRouter` 提供确定性离线实现）：
  - 仅向 LLM 传入 `[1]..[N]` 整数编号的同桶 L1 事实文本；返回 `observations: list[ConsolidatedObservation]`（`text`, `summary_l0`, `parent_indices: list[int]`, `confidence`）；后端严格过滤非法/布尔/越界索引，若合法父索引少于 `2` 条则回退绑定全部入桶父事实（或放弃低质输出）。
- **`DreamWorker`**（`src/memohub/core/dream_worker.py`）：
  - 持有对 `BufferWorker` 擦除纪元接口（`capture_subjects_epochs` / `has_epoch_changed`）的引用；
  - 对 `space_id` 按 `visibility` 桶逐一执行：① 规范化重复 L1 合并（保留置信度/佐证数最高者，调用 `reinforce_memory` + `invalidate_memory(reason="dream_merged_duplicate")` + `LinkType.SUPERSEDES`）；② 刷新衰减权重 `decay_weight = round(max(0.25, 0.5 ** (age_days / half_life_days)), 4)`；③ 满 `min_facts` 且指纹未命中且非 `dry_run` 时，调用 `router.consolidate` -> `WriteGuard` 净化 -> `router.embed` -> 二次核对擦除纪元 -> `repo.commit_dream_observation`；
  - 可选后台循环：当 `cfg.dream_interval_s > 0` 时，在 FastAPI `lifespan` 启动低优先级后台 `asyncio.Task`（带异常捕获不崩主进程，退出时 `cancel()` 并优雅 `await`）。
- **配置项（`Settings` + `.env.example`）**：
  - `dream_interval_s: float = Field(default=0.0, ge=0.0)`（`MEMOHUB_DREAM_INTERVAL_S`，默认 `0` 关闭）
  - `dream_min_facts: int = Field(default=3, ge=2)`（`MEMOHUB_DREAM_MIN_FACTS`）
  - `dream_decay_half_life_days: float = Field(default=30.0, gt=0.0)`（`MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS`）
- **API & CLI**：
  - `POST /v1/spaces/{space_id}/dream`（`tags=["dream"]`，`DreamRequest` / `DreamResponse`），严格委派 `engine.run_dream(ctx, space_id, req)`；
  - `memohub dream --space <space_id> [--base-url ...] [--min-facts N] [--dry-run] [--json]` 仅使用 `httpx` 发 HTTP 请求（遵循回环免代理与 Key 脱敏，零内核/存储导入）；
  - `collect_doctor_report` 新增 `dream_background_enabled: bool` 与 `dream_interval_s: float`。

## Risks / Trade-offs

- **[Risk] 多条父 L1 事实共享同一个 L0 `source_id` 导致 `memory_provenance(memory_id, source_id)` 主键冲突** → `memory_provenance` 按 `(obs.id, source_id)` 去重并 `ON CONFLICT DO NOTHING`，同时在 `attrs["parent_memory_ids"]` 与 `memory_links(LinkType.RELATED)` 完整记录全部父事实 ID，确保多父血缘与 GDPR 级联擦除 100% 无损。
- **[Risk] `decay_weight` 频繁更新若递增 `memory_items.version` 会破坏指纹幂等** → `update_memory_decay_weights` 仅就地刷新 `attrs_json.decay_weight` 且不递增 `version`，保证二次 Dream 命中指纹跳过。
- **[Risk] `RecallFilters.layers` 新增后影响既有 `test_v02_review_queue.py` 或 `test_postgres_repo.py` 抽象方法计数** → Stage 2/3 同步更新 `StorageRepository` 抽象方法计数断言（40 → 44）并确保 `layers=None` 时与既有行为 100% 向后兼容。
