# Proposal: v11-m2-memory-evolution-and-mental-models

## Why
完成 `v1.1-M1`（RAG 资源库、受控标签、ACL `grep` 与查询路由）后，MemoHub 需在记忆认知演化与图谱治理维度补齐以下生产缺口（对应 `v1.1` 总蓝图与原始架构图 2A / 3 / 4A 层）：
1. **双时间轴抽取稳健性不足**：当前 LLM 返回低置信冲突时直接截断旧事实，易误杀正确记忆；临时时效事件缺少自动 `valid_to` 过期退出机制；Agent/Assistant 确认结论尚未一等公民化；缺少空间级 `extraction_guide` 与请求级 `supporting_context` 抑制漂移。
2. **缺乏语义遗忘与单源撤回联级重算**：仅有按主体全量 RTBF 擦除，缺少面向运营/用户的按语义检索遗忘（默认 `dry_run` 预览）；当单个上游事实被 `:invalidate` 或遗忘后，引用它的派生 `L2_observation` 不会自动撤回或重算，容易留下脏结论。
3. **Dream 归纳动作单一且无 SOP 专轨**：当前仅支持重建式 `L2_observation`，缺少 `CREATE / CORROBORATE / REFINE / CORRECT` 四动作精细演进、缺少 `FactType.PROCEDURE` 专职演化轨及命中正负反馈权重，且缺少 `extends / derives` 边与同桶只读 `GET /insights`。
4. **缺少零 LLM 常驻专题页与实体消解**：原图要求的 Mental Models / Pages 专题页、轻量 JSON 模板画像、实体别名消解（`entity_aliases`）与空间 JSON 本体白名单尚未落地；同时需为后续压缩与路由预置可选 `MEMOHUB_DECISION_MODEL_*` 配置槽位。

## What Changes
- **双库对称迁移 `009_v11_evolution_and_mental_models.sql`**：在 SQLite 与 PostgreSQL 16 中对称新增 `mental_models` 与 `entity_aliases` 两张租户隔离表（均开启 PG `ENABLE/FORCE ROW LEVEL SECURITY`，使强制 RLS 表总数由 19 张扩展至 **21 张**）；`StorageRepository` 对称扩展至 **82 个抽象方法**；`cascade_erase_subject` / `preview_subject_erasure` / 零残留回扫覆盖全部 21 表。
- **混合稳健双时间轴与临时事件过期**：
  - 默认活跃查询（`as_of is None`）改为 `status = 'active' AND (valid_to IS NULL OR valid_to > now)`，让带未来 `valid_to` 的临时事件在有效期内可召回、到期后自动退出默认召回且 `as_of` 历史回放仍可见。
  - `ExtractedFact` 支持 `valid_to`、`speaker_role`、`relation_links`（含 `extends` / `derives`）、`entity_types`、`entity_aliases`；低置信冲突保守降级为 `ADD` 防误杀；支持空间级 `extraction_guide`、`ontology`、`profile_template` 与请求级 `supporting_context`。
  - 低置信 `derives` 高阶推断在非私有桶自动路由进现有 `review_queue`。
- **Dream 四动作、`procedure` 专轨、`retractions` 联级观察重算与语义遗忘**：
  - `DreamWorker` 支持 `CREATE / CORROBORATE / REFINE / CORRECT` 四动作，分离 `FactType.PROCEDURE` 演化轨，新增 `:feedback` 正负反馈权重（影响召回排序）与同桶只读 `GET /v1/spaces/{space_id}/insights`。
  - 新增 `retraction_service.py`：单条记忆 `:invalidate` 或 `:semantic-forget` 后自动定位关联 `L2_observation`，无剩余有效父证据则级联失效，仍有剩余父证据则局部重算并写入 `memory_revisions`。
  - 新增 `POST /v1/spaces/{space_id}/memories:semantic-forget`（默认 `dry_run=True` 预览，受四档 SQL ACL 严格约束）。
- **Mental Models / Pages、实体别名与可选 Decision Model 槽位**：
  - 新增 `mental_model_service.py` 与 CRUD/`:refresh` REST 端点：零 LLM 毫秒直读（接入 `HotCacheBackend`）、严格同可见性桶防私有洗白、支持 Dream 增量刷新。
  - 新增 `entity_aliases` 同桶别名消解与管理接口，以及空间 JSON 模板画像渲染。
  - 新增可选 `MEMOHUB_DECISION_MODEL_*` 配置与 `UsageOperation.COMPACT` / `ROUTE`：未配置时无缝复用 `MEMOHUB_LLM_*`，显式配置但缺 Key 时按红线 #3 快速抛 `ConfigurationError`。

## Capabilities
### New Capabilities
- `mental-models-and-evolution`: 定义 Mental Models 零 LLM 专题页、单源失效 `retractions` 联级观察重算、语义遗忘（默认 `dry_run`）、实体别名消解与空间本体白名单、以及可选 Decision Model 配置槽位契约。

### Modified Capabilities
- `dual-storage-acl`: 新增 21 表 `FORCE RLS`（`mental_models`、`entity_aliases`）、82 方法对称仓储契约与临时事件过期默认时间窗语义。
- `memory-lifecycle-bitemporal`: 扩展混合稳健双时间轴抽取（低置信冲突降级 ADD、Agent 事实一等化、临时事件 `valid_to`、`extraction_guide` / `supporting_context`、`extends` / `derives` 与低置信入审批）。
- `dream-consolidation`: 升级 Dream 为四动作演化（`create/corroborate/refine/correct`）、新增 `procedure` 专轨与正负反馈、以及同桶只读 `GET /insights`。

## Impact
- **新增文件**：`009_v11_evolution_and_mental_models.sql`（SQLite/PG）、`src/memohub/core/retraction_service.py`、`src/memohub/core/mental_model_service.py`、`tests/test_v11_evolution_and_retractions.py`、`tests/test_v11_mental_models_and_aliases.py`。
- **更新文件**：`config.py`、`models.py`、`llm_router.py`、`buffer_worker.py`、`dream_worker.py`、`engine.py`、`cache_lock.py`、`uri_projector.py`、`storage/base.py`、`storage/sqlite_repo.py`、`storage/postgres_repo.py`、`api/app.py`、`cli.py`、`.env.example`、`docs/openapi.json`、`README.md`、`README_EN.md`。
- **架构红线守护**：不引入 Neo4j/FalkorDB/重型社区聚类，不破坏现有 19 表及 4 套历史基准，所有薄壳继续 100% 通过 AST 零违规门禁。
