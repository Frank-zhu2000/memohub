# Design: v11-m2-memory-evolution-and-mental-models

## 1. 架构分层与红线对齐
本里程碑完全落在 **厚内核（`src/memohub/core/` + `storage/` + `models.py` + `config.py`）** 与 **REST 路由薄壳（`src/memohub/api/app.py`）** 中：
- **同核双模（21 表 PG `FORCE RLS`）**：`009_v11_evolution_and_mental_models.sql` 在 SQLite 与 PG16 对称创建 `mental_models` 与 `entity_aliases`，PG 强制启用 `ENABLE + FORCE ROW LEVEL SECURITY`。
- **防私有洗白（Visibility-Bucket Strict Isolation）**：
  - `mental_models` 按 `(tenant_id, space_id, visibility, owner_scope, slug)` 唯一建索引；构建/刷新 `team` 或 `restricted` 专题页时，SQL 候选检索严格限定 `visibility = model.visibility` 与同一 `owner_scope`，绝不允许拉入任何 `private` 或 `agent` 记忆。
  - `entity_aliases` 同理绑定 `(tenant_id, space_id, visibility, owner_scope, canonical_alias)`，消解严格限于同一可见性桶内。
- **零外部新依赖**：纯 Python + SQLite/PG + 既有 `HotCacheBackend`，不引入独立图库或社区聚类库。

## 2. 关键工程设计

### 2.1 临时事件自动 `valid_to` 过期与双时间轴兼容
- **写时校验**：若抽取结果包含 `valid_to`，强制归一化为 UTC；仅当 `valid_to > valid_from` 时落库，否则静默丢弃非法 `valid_to` 防止时间轴反转。
- **读时过滤**：默认活跃查询（`as_of is None`）采用 `m.status = 'active' AND (m.valid_to IS NULL OR m.valid_to > <now>)`：
  - 永久活跃事实（`valid_to IS NULL`）与未到期临时事件（`valid_to > now`）正常返回；
  - 已到期临时事件（`valid_to <= now`）自动退出默认活跃召回、URI 默认列表、Dream 输入与配额活跃计数；
  - 历史回放 `as_of = T` 保持 `status != 'deleted' AND valid_from <= T AND (valid_to IS NULL OR valid_to > T)`，精确复现历史有效临时事件。

### 2.2 混合稳健双时间轴与低置信保底 ADD
- 冲突失效门槛默认 `conflict_invalidation_min_confidence = 0.75`（可在空间 `config` 覆盖）：
  - 当 `fact.supersedes_indices` 命中已有活跃事实时，仅当 `fact.confidence >= threshold` 才截断旧事实 `valid_to` 并置 `status='invalidated'`；
  - 若 `fact.confidence < threshold`，保守降级为 `ADD`（保留旧事实活跃，同时记录 `LinkType.EXTENDS` 关联边及 `attrs["low_conf_supersedes_deferred"]`），杜绝弱置信误杀。
- 空间 `config` 支持 `extraction_guide`、`ontology`（`entity_types` / `relation_types` 白名单）与 `profile_template`（JSON 分节模板）；请求级 `RetainRequest.supporting_context` 存入 `source.metadata["supporting_context"]` 并在批抽时注入 prompt（经 `WriteGuard` 脱敏）。
- `LinkType` 扩展 `EXTENDS` 与 `DERIVES`；当提取到高阶 `derives` 事实且 `confidence < 0.70` 且目标非 `private` 时，自动路由进入 `review_queue`（`ReviewKind.MEMORY_ITEM`）。

### 2.3 Dream 四动作演化、`procedure` 专轨与反馈权重
- 在 `DreamWorker` 中，每个 `(visibility, owner_scope)` 桶按 `fact_type == FactType.PROCEDURE` 与非 `PROCEDURE` 拆分为两条独立演化轨（`track="procedure"` / `track="observation"`），各自独立计算指纹与幂等性。
- 归纳 prompt 注入既有活跃观察 `[O1]..[OK]`，支持返回 `action` ∈ `{"create", "corroborate", "refine", "correct"}` 及 `target_observation_index`（严格 1..K 整数映射防幻觉）：
  - `create`：新建 `L2_observation`（低置信非私有可入 `review_queue`）并建 `DERIVES` 边；
  - `corroborate`：通过 `update_memory_attrs_and_text` 强化既有观察（递增 `proof_count`、更新指纹与微升置信度、写 `dream_corroborate` 修订）；
  - `refine`：更新既有观察文本/向量/摘要并建 `EXTENDS` 边、写 `dream_refine` 修订；
  - `correct`：将目标旧观察置 `invalidated`（`reason="dream_corrected"`），原子提交新观察并建 `SUPERSEDES` 边。
- `POST /v1/spaces/{space_id}/memories/{memory_id}:feedback` 更新 `attrs["feedback_positive"]` / `attrs["feedback_negative"]` 及有界权重 `attrs["feedback_weight"]`（`[0.5, 1.5]`），在混合召回排序阶段作为乘性微调因子生效。

### 2.4 单源失效 `retractions` 联级观察重算与语义遗忘
- `RetractionService.cascade_after_invalidation(ctx, space_id, memory_id)`:
  1. 调用 `repo.find_observations_by_parent_memory(ctx, space_id, memory_id)` 找出所有活跃关联 `L2_observation`；
  2. 对每个受影响观察过滤掉已失效/已删除的父 L1 记忆，得到剩余活跃父列表 `remaining_parents`；
  3. 若 `len(remaining_parents) == 0`：级联失效该观察（`reason=f"retracted_parent:{memory_id}"`），写入 `memory_revisions`；
  4. 若 `len(remaining_parents) >= 1`：优先通过 `router.consolidate`（`>=2` 父项且路由器可用）或确定性摘要重建（仅基于 `remaining_parents`，经 `WriteGuard`），刷新向量、移除失效父溯源、重算 `proof_count` 与指纹并记录 `retraction_recalculated` 修订，确保零脏残留。
- `POST /v1/spaces/{space_id}/memories:semantic-forget` 默认 `dry_run=True`：先按严格 SQL ACL 混合召回候选，再逐条校验写权限；`dry_run=True` 零副作用返回待遗忘记忆与受影响观察清单；`dry_run=False` 逐条失效并触发 `RetractionService` 级联重算。

### 2.5 Mental Models / Pages 零 LLM 专题页与可选 Decision Model
- `MentalModelService` 创建/刷新专题页时严格在同一 `(visibility, owner_scope)` 内聚合匹配记忆（零私有跨桶），生成结构化 Markdown（含摘要与证据引用列表），落库 `mental_models` 并写入 `HotCacheBackend`（按 `caller_scope` 隔离缓存键）。读取接口 `GET /v1/spaces/{space_id}/mental-models/{slug}` 100% 零 LLM 调用。
- `Settings` 新增可选 `decision_model_base_url` / `decision_model_api_key` / `decision_model_name` / `decision_model_timeout_s`：`ModelRouter.resolve_decision_model_config()` 在三项均未配置时无缝回退至 `MEMOHUB_LLM_*`；任一 endpoint/model 显式配置但缺少 `decision_model_api_key` 时立刻抛出 `ConfigurationError`。
