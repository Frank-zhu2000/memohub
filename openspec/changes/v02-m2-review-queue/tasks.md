# Tasks

## 1. 领域模型、策略配置与双库 003 迁移（TDD）

- [x] 1.1 在 `tests/test_v02_review_queue.py` 与 `tests/test_postgres_repo.py` 中先编写失败测试（RED）：覆盖 `ReviewPolicy`/`ReviewKind`/`ReviewStatus`/`ReviewItem`/`SlotProposal` 模型校验、`003_v02_review_queue.sql` 双库 DDL 与 PostgreSQL `ENABLE`/`FORCE ROW LEVEL SECURITY` 策略、以及 `StorageRepository` 新增抽象方法契约。
- [x] 1.2 在 `src/memohub/models.py`、`src/memohub/storage/migrations/sqlite/003_v02_review_queue.sql`、`src/memohub/storage/migrations/postgres/003_v02_review_queue.sql` 与 `src/memohub/storage/base.py` 实现最小完整定义，使任务 1 测试全绿（GREEN），并运行 `$env:PYTHONUTF8=1; uv run ruff check src tests`。

## 2. 双模 StorageRepository 审批队列与 9 表零残留擦除（TDD）

- [x] 2.1 在 `tests/storage_contract.py`、`tests/test_v02_review_queue.py` 与 `tests/test_postgres_repo.py` 编写双库失败测试（RED）：覆盖 `update_space_config`、SQL 隔离列举与详情查询（含 `private` 槽位提案对 `admin`/`owner` 绝对不可见）、`approve`/`reject`/`cancel`/`retract` 原子状态机与 CAS `409` 防漂移、PostgreSQL `FOR UPDATE` + 无 NUL Advisory Lock 序列化、以及 `cascade_erase_subject` 清理含 `review_queue` 在内全部 9 张表零残留。
- [x] 2.2 在 `src/memohub/storage/sqlite_repo.py` 与 `src/memohub/storage/postgres_repo.py` 对称实现空间配置更新、审批队列 CRUD/原子审批物化/原子撤回恢复或失效与 `cascade_erase_subject` 扩展，运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_sqlite_repo.py tests/test_postgres_repo.py tests/test_v02_review_queue.py -v -W error` 确认全绿（GREEN）。

## 3. BufferWorker 批抽分流与 S1..SK 槽位冲突提案（TDD）

- [x] 3.1 在 `tests/test_v02_review_queue.py` 与 `tests/test_guard_and_router.py` 编写失败测试（RED）：覆盖空间 `review_policy`（`none`/`restricted_only`/`team_and_restricted`/`all` + `review_require_self_approval`）、`visibility="private"` 普通记忆永久豁免、批抽 Prompt 注入 `S1..SK` 活跃槽位映射输出 `slot_proposals` 强制入队而不覆写 `memory_slots`、越界 `slot_index` 安全丢弃、以及并发擦除纪元变更中止提交。
- [x] 3.2 扩展 `src/memohub/core/llm_router.py`（`extract_facts_and_profile` 支持可选 `existing_slots` 参数与 `slot_proposals` 容错解析）和 `src/memohub/core/buffer_worker.py`（实现 `requires_review` 策略分流、槽位冲突入队与离线确定性触发），验证新测试与既有 `tests/test_buffer_and_bitemporal.py`、`tests/test_week2_acceptance.py` 全绿（GREEN）。

## 4. MemoHubEngine 审批物化与一键撤回编排（TDD）

- [x] 4.1 在 `tests/test_v02_review_queue.py` 编写引擎层失败测试（RED）：覆盖 `update_space_config` 权限校验、`submit_review`、`list_reviews`、`get_review`、`approve_review`（普通记忆过 `WriteGuard` + 写事务外生成向量 + 事务内原子物化可召回；槽位更新过 Schema/Guard + CAS `409` 保护）、`reject_review`、`cancel_review`（仅提交者 `pending`）、`retract_review`（记忆失效、槽位版本未漂移精确恢复前值或首次创建失效、版本漂移 `409`、写 `memory_revisions` 与刷新 Personal `.md`）。
- [x] 4.2 在 `src/memohub/core/engine.py` 实现审批队列与空间配置编排方法，运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_review_queue.py tests/test_v02_slots_and_events.py -v -W error` 确认全绿（GREEN）。

## 5. REST 路由、9 工具 MCP 薄壳、SKILL.md 与 OpenAPI 快照（TDD）

- [x] 5.1 在 `tests/test_v02_review_queue.py` 编写 REST（`PATCH /v1/spaces/{space_id}/config`、`POST/GET /v1/spaces/{space_id}/reviews`、`GET /v1/spaces/{space_id}/reviews/{review_id}`、`:approve`/`:reject`/`:cancel`/`:retract` 及 `401`/`403`/`404`/`409`/`422`）与 MCP（`memory_review_list`、`memory_review_decide` 及薄壳 AST 边界）失败测试，并同步更新 `tests/test_openapi_and_docker.py`、`tests/test_agent_plugin_package.py`、`tests/test_mcp_server.py`、`tests/test_week3_acceptance.py` 契约断言（RED）。
- [x] 5.2 在 `src/memohub/api/app.py` 新增 `"reviews"` 标签与全部空间配置/审批路由，在 `src/memohub/mcp_server/server.py` 新增纯 HTTP 转发工具 `memory_review_list` 与 `memory_review_decide`（严守零核心/存储导入），同步 `packages/agent-plugin/skills/memohub-memory/SKILL.md` 与 `packages/agent-plugin/README.md`，并执行 `$env:PYTHONUTF8=1; uv run memohub openapi --output docs/openapi.json` 重新生成快照（GREEN）。

## 6. 全量门禁验证、PR 审校与归档交接

- [x] 6.1 运行完整本地门禁验证：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json` 与 `openspec validate "v02-m2-review-queue" --strict`，确认零告警、零越权、零擦除残留。
- [ ] 6.2 在独立分支 `feat/v02-m2-review-queue` 提交并推送，发起 PR 并确认 GitHub Actions 3-job CI（含真实 `pgvector/pgvector:pg16` 非超管 `FORCE RLS` 契约与 Team Docker 构建）全部通过后暂停，待用户审校确认后 Squash Merge，并运行 `/openspec-archive-change` 归档 M2 同步主规范。
