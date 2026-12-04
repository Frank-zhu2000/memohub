# Proposal

## Why

在完成 v0.3-M1 关系型轻图后，高频对话与长期工程协作仍会持续累积大量零散 L1 事实，需要周期性将同源主题的 L1 事实归纳为高密度的长期洞察（`L2_observation`），同时必须严格守住四档 ACL 隐私红线（绝不允许把 Alice 的 `private` 事实和 `team` 事实混合归纳后泄露给团队）以及高并发下的擦除/失效一致性。

> **规划状态说明**：本 Change 先以 `proposal.md` 锁定 v0.3-M2 边界；待 `v03-m1-light-graph-rerank` 完成实现并归档后，再补齐完整的 delta `specs/`、`design.md` 与 `tasks.md`。

## What Changes

### 纳入范围（In Scope）
- 实现**严格同可见性桶分区**的异步归纳引擎：按 `(tenant_id, space_id, visibility, user_id if private else '*', agent_id if agent else '*', uri_bucket if restricted else '*')` 分桶，将满足阈值的活跃 L1 事实归纳为 `memory_items(layer='L2_observation')` 并通过 `memory_provenance.parent_memory_id` 记录完整血缘；
- 实现夜间/空闲 **Dream 整理器**：合并重复/高度冗余事实、更新衰减权重、生成或刷新 `L2_observation`，支持显式 REST (`POST /v1/spaces/{space_id}/dream`)、CLI (`memohub dream`) 以及可选后台定时开关 (`MEMOHUB_DREAM_INTERVAL_S`，默认关闭)；
- 实现 PostgreSQL **`SELECT ... FOR SHARE` + 桶级 Advisory Lock + 擦除纪元屏障**，确保 Dream 读取 L1 事实期间不与并发 `invalidate`/`cascade_erase_subject` 产生幽灵观察或复活已擦除主体；
- 同步更新 `docs/openapi.json` 与 `mem://.../observations/` 浏览视图。

### 明确排除（Non-Goals / Out of Scope）
- 不跨可见性桶拼接归纳任何事实；
- 不实现 v0.3-M3（`Reflect` 问答）与 v0.3-M4（`refs/*.md` 工具日志卸载 / Mermaid / 96 题评测）；
- 不实现任何 v1.0 特性。

## Capabilities

### New Capabilities
- `dream-consolidation`: 同可见性桶 `L2_observation` 异步归纳、夜间 Dream 整理任务、显式/定时触发与 PG `FOR SHARE` 并发屏障。

### Modified Capabilities
- `dual-storage-acl`: 新增支持 `FOR SHARE` 锁定的同桶 L1 事实查询与 `L2_observation` 原子写入/血缘关联方法。
- `recall-profile-uri`: 扩展 `mem://` 浏览与 `recall()` 支持按需纳入已授权 `L2_observation`。
- `thin-shells-api-mcp`: 新增 `POST /v1/spaces/{space_id}/dream` REST 端点并同步 `docs/openapi.json`。
- `eval-and-ops`: 新增 `memohub dream` CLI 子命令。

## Impact

- **核心与存储**：`src/memohub/core/dream_worker.py`、`src/memohub/core/engine.py`、`src/memohub/core/llm_router.py`、`src/memohub/storage/{base,sqlite_repo,postgres_repo}.py`。
- **接口与测试**：`src/memohub/api/app.py`、`src/memohub/cli.py`、`docs/openapi.json`、`tests/test_v03_dream_consolidation.py`。
