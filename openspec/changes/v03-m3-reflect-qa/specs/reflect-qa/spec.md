# Spec Delta

## Purpose

定义 MemoHub v0.3-M3 逐层下钻综合推理问答（`Reflect`）与第 10 个薄壳 MCP 工具 `memory_reflect`，保证默认严格只读、四档 ACL 零越权及整数编号防幻觉溯源引用。

## ADDED Requirements

### Requirement: 默认只读的有界 3 跳下钻 Reflect 综合问答
系统 SHALL 提供 `POST /v1/spaces/{space_id}/reflect`（`ReflectRequest` / `ReflectResponse`），默认 `save_as_observation=false`（严格只读）；推理前在 SQL ACL、`as_of` 与 `budget_tokens` 边界内执行有界最多 3 跳的证据收集（Profile、Slots、RRF + 1–2 跳轻图、`L2_observation` 与按需 L2 溯源），显式开启 `save_as_observation=true` 时仍须通过 `WriteGuard`、空间 `review_policy` 与同桶可见性校验。

#### Scenario: 默认只读 Reflect 综合授权证据且不写入新记忆
- **WHEN** 成员调用 `POST /v1/spaces/team:eng/reflect` 提问且未开启 `save_as_observation`
- **THEN** 系统 MUST 返回综合答案与已授权证据列表，且数据库中 `memory_items` 数量保持不变、绝不包含他人 `private` 或未授权 `restricted` 证据

### Requirement: 整数编号防幻觉溯源引用与薄壳 MCP 转发
系统 MUST 仅向 LLM 暴露已授权证据的 `1..M` 整数编号，后端严格校验返回编号范围后再映射为真实 `memory_id`/`slot_key`/`uri_path`/`source_id` 并丢弃非法越界引用；MCP 薄壳 SHALL 新增第 10 个纯 HTTP 转发工具 `memory_reflect` 并同步更新 `SKILL.md` 与 `docs/openapi.json`。

#### Scenario: LLM 返回越界引用编号时后端严格剔除并仅保留合法溯源
- **WHEN** 推理模型响应中同时包含合法编号 `[1]` 与越界幻觉编号 `[99]`
- **THEN** `ReflectResponse.citations` MUST 仅保留编号 `1` 对应的真实授权引用并静默剔除编号 `99`
