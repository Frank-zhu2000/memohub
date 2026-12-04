# Proposal

## Why

当前 `recall()` 返回的是排好序的记忆列表，当 Agent 或用户提出需要跨多条事实、结构化槽位、轻图邻居与 `L2_observation` 综合推理的问题（例如「为什么我们最终放弃了方案 A、当前线上采用什么配置以及谁批准的？」）时，需要由记忆中台在严格 ACL 边界内完成逐层下钻综合并给出可审计的溯源引用。

## What Changes

### 纳入范围（In Scope）
- 新增 `POST /v1/spaces/{space_id}/reflect`（`ReflectRequest` / `ReflectResponse`）：
  - **默认严格只读**（`save_as_observation: bool = False`）；若显式开启写回，仍须过 `WriteGuard`、空间 `review_policy` 与不向更高共享级别泄露的可见性桶守卫（若输入证据含 `private`/`restricted`/`agent`，严禁降级写回为 `team` 观察）；
  - 有界最多 3 跳证据收集（`max_hops: 0..3`：按授权依次汇总 Profile、Slots、RRF + 1–2 跳轻图、`L2_observation` 与 `max_hops=3` 按需 L0 溯源正文，严格遵守 `budget_tokens`、`as_of` 与四档 SQL ACL）；
  - **防幻觉引用映射**：仅向 LLM 暴露收集到的已授权证据 `1..M` 整数编号，后端严格校验引用编号范围后映射回真实 `memory_id`/`slot_key`/`uri_path`/`source_id`，静默丢弃非法、布尔或越界引用；
- 新增第 10 个纯 HTTP 薄壳 MCP 工具 `memory_reflect`（严守 AST 边界），同步更新 `packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`README.md` 与 `docs/openapi.json`。

### 明确排除（Non-Goals / Out of Scope）
- 严禁在 `Reflect` 推理中绕过四档 ACL 或暴露未授权证据编号；
- 不新增额外数据库表或修改现有 44 个 `StorageRepository` 契约方法；
- 不实现 v0.3-M4（`refs/*.md` 卸载、Mermaid 画布、96 题评测与 `v0.3.0` 发版）及 v1.0 特性。

## Capabilities

### New Capabilities
- `reflect-qa`: 默认只读、有界 3 跳下钻推理问答、整数索引防幻觉溯源引用与安全写回守卫契约。

### Modified Capabilities
- `thin-shells-api-mcp`: 新增 `reflect` OpenAPI 标签与 `POST /v1/spaces/{space_id}/reflect` 端点、注册第 10 个 MCP 薄壳工具 `memory_reflect` 并同步 `SKILL.md`、`README.md` 与 `docs/openapi.json`。

## Impact

- **核心与接口**：`src/memohub/models.py`、`src/memohub/core/{llm_router,engine}.py`、`src/memohub/api/app.py`、`src/memohub/mcp_server/server.py`、`packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`README.md`、`docs/openapi.json`。
- **测试门禁**：新增 `tests/test_v03_reflect_qa.py`，同步更新 `tests/test_mcp_server.py`、`tests/test_agent_plugin_package.py`、`tests/test_openapi_and_docker.py`。
