# reflect-qa Specification

## Purpose
定义 MemoHub v0.3-M3 逐层下钻综合推理问答（`Reflect`）与第 10 个薄壳 MCP 工具 `memory_reflect`，保证默认严格只读、有界 ≤3 跳四档 ACL 零越权、整数编号防幻觉溯源引用以及显式写回时的隐私防降级与审批治理守卫。

## Requirements

### Requirement: 默认只读的有界 3 跳下钻 Reflect 综合问答
系统 SHALL 提供 `POST /v1/spaces/{space_id}/reflect`（`ReflectRequest` / `ReflectResponse`），默认 `save_as_observation=false`（严格只读，零 DB 写入）。推理前 MUST 在四档 SQL ACL、`as_of`、`uri_prefix`、`RecallFilters` 与 `budget_tokens` 边界内执行有界 `max_hops`（`0..3`，越界返回 HTTP `422`）的授权证据收集：汇总 Profile、Slots、RRF + 1–2 跳轻图、`L2_observation` 及 `max_hops=3` 时的授权 L0 溯源正文；零命中授权证据时 MUST 直接返回明确空证据回答且不触发无依据写回。

#### Scenario: 默认只读 Reflect 综合授权证据且不写入新记忆
- **WHEN** 成员调用 `POST /v1/spaces/team:eng/reflect` 提问（`max_hops=3` 且未开启 `save_as_observation`）
- **THEN** 系统 MUST 返回综合答案、已授权引用列表及 `saved_observation_id=None`，且数据库中 `memory_items` 与 `review_queue` 行数保持不变、绝不包含他人 `private` 或未授权 `restricted` 证据

#### Scenario: 越界 max_hops 与历史 as_of 边界严格生效
- **WHEN** 分别传入 `max_hops=5` 与历史时间戳 `as_of=T` 调用 `POST /v1/spaces/team:eng/reflect`
- **THEN** `max_hops=5` MUST 返回 HTTP `422`；历史 `as_of=T` 视图 MUST 仅引用在 `T` 时刻有效的授权证据且不泄露 `T` 之后写入的事实

### Requirement: 整数编号防幻觉溯源引用与薄壳 MCP 转发
系统 MUST 仅向 LLM 暴露已授权证据的 `1..M` 整数编号，后端严格校验返回编号（仅接受合法 `int` 且非 `bool` 且在 `1..M` 范围内）后再映射为真实 `ReflectCitation`（`memory_id`/`slot_key`/`source_id`/`uri_path`/`visibility`）并静默剔除非法越界引用；MCP 薄壳 SHALL 新增第 10 个纯 HTTP 转发工具 `memory_reflect` 并同步更新 `SKILL.md`、`README.md` 与 `docs/openapi.json`。

#### Scenario: LLM 返回越界或布尔引用编号时后端严格剔除并仅保留合法溯源
- **WHEN** 推理模型响应中同时包含合法编号 `[1]` 与越界/非法编号 `[99]`、`[0]`、`[True]`
- **THEN** `ReflectResponse.citations` MUST 仅保留编号 `1` 对应的真实授权引用并静默剔除其余非法编号

### Requirement: 显式 save_as_observation 写回的隐私防降级与治理守卫
当请求显式设置 `save_as_observation=true` 时，系统 MUST 执行三重守卫：① 经 `WriteGuard` 脱敏/拦截提示词注入；② **隐私防降级守卫**——检查喂给 LLM 的全部证据可见性，若含任何 `private` 证据则严禁以 `team`/`restricted` 写回（抛 `PermissionError` 映射 HTTP `403`），若含 `restricted`/`agent` 证据严禁以 `team` 写回，防止将私有信息洗白为团队观察；③ 遵循空间写 ACL 与 `review_policy`（命中审批策略时入 `review_queue` 返回 `review_id` 且不直接写 `memory_items`）。

#### Scenario: 含私有证据的 Reflect 严禁以 team 可见性写回且命中 review_policy 时入审批队列
- **WHEN** Alice 在团队空间混合读取自身 `private` 事实后以 `save_as_observation=true, visibility="team"` 调用 `reflect`；另一用例在 `review_policy="team_and_restricted"` 空间仅基于 `team` 证据写回
- **THEN** 私有混入写回 `team` 用例 MUST 被拒绝返回 HTTP `403`；纯团队证据命中审批策略用例 MUST 入队 `review_queue` 返回 `review_id` 且不直接写入 `memory_items`
