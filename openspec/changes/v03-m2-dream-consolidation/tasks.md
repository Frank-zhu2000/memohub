# Tasks

## 1. 模型、配置、存储抽象与 Dream 契约基础

- [ ] 1.1 按 TDD 在 `src/memohub/models.py` 新增 `ConsolidatedObservation`、`ConsolidationResult`、`DreamRequest`（`min_facts: int | None = Field(default=None, ge=2, le=50)`、`dry_run: bool = False`、`visibility: Visibility | None = None`）、`DreamBucketSummary`、`DreamResponse`，并在 `RecallFilters` 扩展可选 `layers: list[MemoryLayer] | None = None`；在 `src/memohub/config.py` 与 `.env.example` 新增 `MEMOHUB_DREAM_INTERVAL_S`（默认 `0.0`）、`MEMOHUB_DREAM_MIN_FACTS`（默认 `3`）、`MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS`（默认 `30.0`）；在 `src/memohub/storage/base.py` 新增 4 个抽象方法声明（`list_active_l1_for_dream`、`update_memory_decay_weights`、`commit_dream_observation`、`list_active_spaces_for_dream`）与 `compute_bucket_fingerprint`、`compute_decay_weight`、`build_observation_uri` 纯辅助函数；新建 `tests/test_v03_dream_foundation.py` 验证模型、配置、桶指纹、衰减与观察 URI 逻辑全绿（`$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_dream_foundation.py`）。

## 2. 双模存储对称实现（SQLite + PostgreSQL FOR SHARE + 衍生观察擦除）

- [ ] 2.1 在 `src/memohub/storage/sqlite_repo.py` 实现 `list_active_l1_for_dream`、`update_memory_decay_weights`、`commit_dream_observation`（`BEGIN IMMEDIATE` 权限与全部父事实活跃+版本核验、同桶旧观察软失效、新观察/向量/FTS/`memory_provenance`/`memory_links`/`memory_revisions` 原子落库）、`list_active_spaces_for_dream`，在 `hybrid_search` 与 `expand_graph_neighbors` 下推 `RecallFilters.layers`，并升级 `cascade_erase_subject` 闭合清除引用被擦除主体记忆的衍生 `L2_observation`；在 `tests/storage_contract.py` 与 `tests/test_sqlite_repo.py` 补齐同桶隔离、父版本漂移中止、`RecallFilters.layers` 与衍生观察擦除零残留契约测试；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_sqlite_repo.py tests/test_v03_dream_foundation.py` 全绿。
- [ ] 2.2 在 `src/memohub/storage/postgres_repo.py` 对称实现上述 4 个 Dream 方法（`commit_dream_observation` 强制 `_tenant_tx` `set_config` + `pg_advisory_xact_lock` + `SELECT ... FOR SHARE` 父版本核验）、下推 `RecallFilters.layers` 并升级 `cascade_erase_subject` 闭合清除衍生 `L2_observation`；在 `tests/test_postgres_repo.py` 更新抽象方法数量并补齐 `pg_advisory_xact_lock`/`FOR SHARE`/版本漂移回滚/`layers` SQL 下推与衍生观察擦除 mock-pool 单测；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_postgres_repo.py tests/test_v03_dream_foundation.py` 全绿。

## 3. DreamWorker、内核/路由、薄壳 CLI 与端到端测试

- [ ] 3.1 扩展 `src/memohub/core/llm_router.py`（及 `tests/conftest.py` `FakeModelRouter`）新增 `consolidate()` 归纳接口（严格 `1..N` 整数父索引提示与宽容解析）；在 `src/memohub/core/buffer_worker.py` 暴露只读擦除纪元快照辅助接口供 Dream 并发屏障使用；新建 `src/memohub/core/dream_worker.py` 实现 `DreamWorker`（同可见性桶严格隔离、冗余 L1 去重合并、衰减刷新、指纹幂等跳过、`WriteGuard` 净化、擦除纪元屏障与可选后台定时启停）；在 `src/memohub/core/engine.py` 接入 `DreamWorker`、暴露 `run_dream()` 并挂接 Personal `observations/` 投影/擦除；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_dream_consolidation.py` 核心逻辑全绿。
- [ ] 3.2 在 `src/memohub/api/app.py` 注册 `dream` OpenAPI 标签、薄壳路由 `POST /v1/spaces/{space_id}/dream` 并在 lifespan 挂接 `dream_worker.start()`/`stop()`；在 `src/memohub/cli.py` 新增纯 HTTP 薄壳子命令 `memohub dream` 并在 `collect_doctor_report` 新增 `dream_background_enabled`/`dream_interval_s` 脱敏字段；重新生成 `docs/openapi.json` 并同步更新 `tests/test_openapi_and_docker.py`、`tests/test_cli.py`、`tests/test_v02_review_queue.py` 与 `tests/test_v03_dream_consolidation.py`；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_dream_consolidation.py tests/test_openapi_and_docker.py tests/test_cli.py tests/test_week3_acceptance.py tests/test_week4_acceptance.py` 全绿。

## 4. 全量门禁与 OpenSpec 校验

- [ ] 4.1 执行全量代码检查、全量测试、既有评测回归与 OpenSpec 严格校验，确保零告警零回归：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json`（64/64 PASS）与 `$env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`（40/40 PASS）、`openspec validate --all --strict`（全绿零警告）。

## Workflow follow-up

- 通过 `reviewer-v03m2`（`gemini-4-carbon-high`）完成整分支规范与质量审校并收敛所有问题。
- 推送 `feat/v03-m2-dream-consolidation` 并创建 PR #13，等待 GitHub Actions 3 项 CI（含 PG 16 `FORCE RLS` 真实 `FOR SHARE` 契约测试）全绿后暂停请用户确认 Squash Merge。
- 合并后归档 `v03-m2-dream-consolidation` 并同步 `openspec/specs/`，再继续展开并推进 `v03-m3-reflect-qa`。
