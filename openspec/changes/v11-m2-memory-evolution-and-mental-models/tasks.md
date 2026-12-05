# Tasks: v11-m2-memory-evolution-and-mental-models

## 1. 双库迁移 `009`（21 表 PG `FORCE RLS`）与 82 方法对称仓库契约（TDD）

- [x] 1.1 [RED] 扩展 `tests/storage_contract.py`、`tests/test_sqlite_repo.py` 与 `tests/test_postgres_repo.py`：覆盖 `mental_models` 与 `entity_aliases` 建表对称性、PG 21 张表 `FORCE RLS` 非超管隔离、临时事件 `valid_to` 到期自动退出默认查询且 `as_of` 仍可见、9 个新仓库方法契约及 `cascade_erase_subject` 21 表零残留测试。
- [x] 1.2 [GREEN] 编写 `src/memohub/storage/migrations/sqlite/009_v11_evolution_and_mental_models.sql` 与 `src/memohub/storage/migrations/postgres/009_v11_evolution_and_mental_models.sql`，更新 `src/memohub/config.py`（`MEMOHUB_DECISION_MODEL_*`）、`.env.example` 与 `src/memohub/models.py`（`LinkType.EXTENDS/DERIVES`、`UsageOperation.COMPACT/ROUTE`、`MentalModelRecord`、`EntityAliasRecord`、反馈/遗忘/撤回/洞察模型）。
- [x] 1.3 [GREEN] 在 `src/memohub/storage/base.py`、`sqlite_repo.py` 与 `postgres_repo.py` 对称实现全部 9 个新方法、临时事件默认过期时间窗、以及 21 表 `cascade_erase_subject` / 预览 / 回扫零残留，验证 `pytest tests/test_sqlite_repo.py tests/test_postgres_repo.py -v -W error` 全绿。

## 2. 混合稳健双时间轴抽取、本体白名单、实体别名消解与可选 Decision Model（TDD）

- [x] 2.1 [RED] 新增 `tests/test_v11_evolution_and_retractions.py`（前半段）：覆盖可选 `MEMOHUB_DECISION_MODEL_*` 缺 Key 抛 `ConfigurationError` 与未配置无缝复用 `MEMOHUB_LLM_*`、低置信冲突保守降级 ADD、Agent 事实一等化、临时事件自动 `valid_to` 过期与 `as_of` 回放、空间 `extraction_guide` / `ontology` / `profile_template` 与 `supporting_context`、低置信 `derives` 进 `review_queue`、以及同桶实体别名消解的失败测试。
- [x] 2.2 [GREEN] 更新 `src/memohub/core/llm_router.py`、`src/memohub/core/buffer_worker.py`、`src/memohub/core/uri_projector.py` 与 `src/memohub/cli.py`（`doctor --json` 脱敏诊断 `decision_model`），验证抽取、别名、模板画像与 Decision Model 契约测试全绿。

## 3. Dream 四动作、`procedure` 专轨、`retractions` 联级观察重算与语义遗忘（TDD）

- [x] 3.1 [RED] 补全 `tests/test_v11_evolution_and_retractions.py`（后半段）：覆盖 Dream `create / corroborate / refine / correct` 四动作、`FactType.PROCEDURE` 独立演化轨 + `:feedback` 正负反馈影响召回排序、单源 `:invalidate` 后关联 `L2_observation` 级联失效或局部重算零脏残留、`POST /v1/spaces/{space_id}/memories:semantic-forget` 默认 `dry_run=True` 预览与 `dry_run=False` 执行及四档 ACL 零越权测试。
- [x] 3.2 [GREEN] 新增 `src/memohub/core/retraction_service.py`，升级 `src/memohub/core/dream_worker.py` 与 `src/memohub/core/engine.py`，验证全部演进、反馈、撤回重算与语义遗忘测试全绿。

## 4. Mental Models 零 LLM 专题页、REST 端点与 OpenAPI/文档同步（TDD）

- [x] 4.1 [RED] 新增 `tests/test_v11_mental_models_and_aliases.py`：覆盖 Mental Models CRUD/`:refresh` 零 LLM 毫秒直读与缓存命中、严格同桶防私有洗白（`team` 专题页绝对不吸收 `private` 记忆）、Dream 增量刷新、主体擦除 21 表零残留、实体别名 REST 接口与 `GET /v1/spaces/{space_id}/insights` 四档 ACL 零泄露测试。
- [x] 4.2 [GREEN] 新增 `src/memohub/core/mental_model_service.py`，扩展 `src/memohub/core/cache_lock.py`、`src/memohub/core/engine.py` 与 `src/memohub/api/app.py` 全部 M2 REST 端点，刷新 `docs/openapi.json`、`README.md`、`README_EN.md` 及历史计数测试。

## 5. 全量验证门禁与回归

- [x] 5.1 运行全量 `ruff check`、`pytest -q -W error`、`memohub eval --json`（128/128 PASS、越权 0、残留 0）与 `openspec validate "v11-m2-memory-evolution-and-mental-models" --strict`，确认零失败零警告。
