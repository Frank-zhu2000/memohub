# mental-models-and-evolution Specification

## Purpose
定义 MemoHub 零 LLM 常驻专题页（Mental Models / Pages）、单源失效后 `retractions` 联级观察重算、默认 `dry_run` 的语义遗忘接口、同可见性桶实体别名消解与空间本体白名单，以及可选 Decision Model 配置槽位契约。

## ADDED Requirements

### Requirement: 零 LLM 常驻专题页（Mental Models / Pages）与防私有洗白
系统 SHALL 提供 `POST/GET/DELETE /v1/spaces/{space_id}/mental-models*` 与 `POST /v1/spaces/{space_id}/mental-models/{slug}:refresh`，支持按主题查询维护常驻 Markdown 专题页。读取专题页 MUST 为零 LLM 调用并优先命中热缓存；构建与刷新专题页 MUST 严格限定在同一 `(visibility, owner_scope)` 桶内，绝对禁止将 `private` 或 `agent` 记忆混入 `team` / `restricted` 专题页。

#### Scenario: 读取 Mental Model 零 LLM 且严格防止私有记忆洗白
- **WHEN** 共享空间存在 Alice 的 `private` 记忆与团队 `team` 记忆，管理员创建 `visibility="team"` 的专题页并多次读取
- **THEN** 专题页内容 MUST 仅聚合 `team` 桶记忆、零包含 Alice 的 `private` 内容，且 `GET /mental-models/{slug}` 零调用 LLM 并可命中缓存

### Requirement: 单源失效后 retractions 联级观察重算
系统 SHALL 在单条 L1 记忆被 `:invalidate` 或语义遗忘失效时，自动检索所有以该记忆为父证据的活跃 `L2_observation`；若剩余活跃父证据数为 `0`，MUST 级联失效该观察并写入 `memory_revisions`；若仍有活跃父证据，MUST 仅基于剩余有效父证据局部重算观察内容、更新 `proof_count` 与溯源，禁止保留失效父证据的脏残留。

#### Scenario: 单源失效后关联 L2_observation 精确重算或级联撤回
- **WHEN** 某条 `L2_observation` 依赖事实 A 与事实 B，调用者失效事实 A 后再失效事实 B
- **THEN** 失效 A 后观察 MUST 基于 B 重算且 `proof_count` 同步缩减并记录修订；失效 B 后观察 MUST 自动级联失效且不再出现在默认召回与 `GET /insights` 中

### Requirement: 受强 ACL 约束且默认 dry_run 的语义遗忘接口
系统 SHALL 提供 `POST /v1/spaces/{space_id}/memories:semantic-forget`，默认 `dry_run=true` 仅返回待遗忘候选与受影响观察预览而不产生副作用；`dry_run=false` 时仅失效调用者具备写权限的匹配记忆并触发 `retractions` 联级重算。

#### Scenario: 语义遗忘默认 dry_run 零副作用且无法越权遗忘他人私有记忆
- **WHEN** 管理员调用 `memories:semantic-forget` 搜索包含他人 `private` 关键词的内容（先 `dry_run=true` 再 `dry_run=false`）
- **THEN** `dry_run=true` MUST 零修改 DB，且无论预览或正式执行均绝对不得命中或失效他人 `private` 记忆

### Requirement: 同桶轻量实体别名消解与空间 JSON 本体白名单
系统 SHALL 在 `entity_aliases` 表中维护同一 `(tenant_id, space_id, visibility, owner_scope)` 桶内的实体别名映射；抽取与图写入时优先将别名消解为规范实体，并按空间 `config.ontology` 白名单校验实体类型与关系边类型。

#### Scenario: 别名消解在同可见性桶复用同一规范实体且不跨桶泄露
- **WHEN** 在团队桶中为 `PostgreSQL` 注册别名 `PG16`，随后写入提及 `PG16` 的团队记忆，同时写入提及 `PG16` 的私有记忆
- **THEN** 团队记忆 MUST 复用 `PostgreSQL` 规范实体，私有记忆 MUST 在私有桶独立建点而不跨桶复用

### Requirement: 可选 MEMOHUB_DECISION_MODEL_* 配置槽位与快速失败契约
系统 SHALL 在 `Settings` 中提供可选 `MEMOHUB_DECISION_MODEL_BASE_URL`、`MEMOHUB_DECISION_MODEL_API_KEY`、`MEMOHUB_DECISION_MODEL_MODEL`、`MEMOHUB_DECISION_MODEL_TIMEOUT_S`，并扩展 `UsageOperation` 支持 `compact` 与 `route`。当全部可选字段未配置时，系统 MUST 无缝复用 `MEMOHUB_LLM_*`；当显式配置了独立 URL 或模型名但缺少 `MEMOHUB_DECISION_MODEL_API_KEY` 时，MUST 抛出 `ConfigurationError` 快速失败。

#### Scenario: Decision Model 未配置无缝回退、缺 Key 快速失败
- **WHEN** 仅配置 `MEMOHUB_LLM_API_KEY` 时解析决策模型配置，以及显式设置 `MEMOHUB_DECISION_MODEL_NAME` 但置空 `MEMOHUB_DECISION_MODEL_API_KEY`
- **THEN** 前者 MUST 无缝返回 `MEMOHUB_LLM_*` 配置；后者 MUST 立即抛出 `ConfigurationError`
