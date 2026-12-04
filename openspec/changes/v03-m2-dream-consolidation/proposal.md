# Proposal

## Why

在完成 v0.3-M1 关系型轻图后，高频对话与长期工程协作仍会持续累积大量零散 L1 事实，需要周期性将同源主题的 L1 事实归纳为高密度的长期洞察（`L2_observation`），同时必须严格守住四档 ACL 隐私红线（绝不允许把 Alice 的 `private` 事实和 `team` 事实混合归纳后泄露给团队）以及高并发下的擦除/失效一致性。

## What Changes

### 纳入范围（In Scope）
- 实现**严格同可见性桶分区**的异步归纳引擎：按 `(tenant_id, space_id, visibility, owner_scope)`（`private`→`user:{user_id}`、`agent`→`agent:{agent_id}`、`restricted`→`uri:{normalized_uri_bucket}`、`team`→`team`）分桶，将满足阈值的活跃 L1 事实归纳为 `memory_items(layer='L2_observation')`，并通过 `memory_provenance.parent_memory_id`、`memory_links` 与 `attrs["parent_memory_ids"]` 记录完整血缘；
- 实现夜间/空闲 **Dream 整理器**（`src/memohub/core/dream_worker.py`）：在同可见性桶内合并重复/高度冗余活跃 L1 事实、刷新时间衰减权重、生成或幂等跳过/刷新 `L2_observation`；支持显式 REST（`POST /v1/spaces/{space_id}/dream`）、薄壳 CLI（`memohub dream`）以及默认关闭的可选后台定时开关（`MEMOHUB_DREAM_INTERVAL_S`）；
- 实现 PostgreSQL **`SELECT ... FOR SHARE` + 桶级 Advisory Lock + 擦除纪元屏障**（SQLite 对称使用 `BEGIN IMMEDIATE` 父版本核验 + 擦除纪元屏障），确保 Dream 读取 L1 事实期间不与并发 `invalidate`/`cascade_erase_subject` 产生幽灵观察或复活已擦除主体；并升级 `cascade_erase_subject` 级联擦除任何引用被擦除主体事实的衍生 `L2_observation`；
- 扩展 `RecallFilters.layers`（SQL 下推）与 `mem://.../observations/` 浏览视图，并同步更新 `docs/openapi.json`。

### 明确排除（Non-Goals / Out of Scope）
- 不跨可见性桶拼接归纳任何事实；不新增额外数据库表（复用既有 11 表模型）；
- 不实现 v0.3-M3（`Reflect` 问答）与 v0.3-M4（`refs/*.md` 工具日志卸载 / Mermaid / 96 题评测）；
- 不实现任何 v1.0 特性。

## Capabilities

### New Capabilities
- `dream-consolidation`: 同可见性桶 `L2_observation` 异步归纳、夜间 Dream 整理任务、显式/定时触发与 PG `FOR SHARE` 并发屏障。

### Modified Capabilities
- `dual-storage-acl`: 新增支持 `FOR SHARE` 锁定的同桶 L1 事实查询、衰减/去重更新、`L2_observation` 原子提交与衍生观察级联擦除闭合。
- `recall-profile-uri`: 扩展 `RecallFilters.layers` SQL 下推、`recall()` 纳入授权 `L2_observation` 与 `mem://.../observations/` 浏览。
- `thin-shells-api-mcp`: 新增 `dream` OpenAPI 标签与 `POST /v1/spaces/{space_id}/dream` REST 端点并同步 `docs/openapi.json`。
- `eval-and-ops`: 新增薄壳 `memohub dream` CLI 子命令与 `doctor` 脱敏开关报告。

## Impact

- **核心与存储**：`src/memohub/models.py`、`src/memohub/config.py`、`src/memohub/core/{dream_worker,engine,llm_router}.py`、`src/memohub/storage/{base,sqlite_repo,postgres_repo}.py`。
- **接口与测试**：`src/memohub/api/app.py`、`src/memohub/cli.py`、`docs/openapi.json`、`tests/storage_contract.py`、`tests/test_v03_dream_consolidation.py`。
