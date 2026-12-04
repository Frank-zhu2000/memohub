# Tasks

## 1. Reflect 领域模型、推理路由、内核下钻引擎与 REST/OpenAPI

- [ ] 1.1 按 TDD 在 `src/memohub/models.py` 新增 `ReflectRequest`（`max_hops: 0..3`、`save_as_observation: bool = False`、`budget_tokens: 128..16384` 等）、`ReflectCitation`、`ReflectSynthesisResult`、`ReflectResponse`；在 `src/memohub/core/llm_router.py`（及 `tests/conftest.py` `FakeModelRouter`）新增 `reflect(query, evidence)` 推理方法（严格 `1..M` 整数编号提示与宽容 JSON 解析，剔除非整型/布尔）；在 `src/memohub/core/engine.py` 实现 `MemoHubEngine.reflect()`（默认严格只读、有界 ≤3 跳授权证据收集含 Profile/Slots/RRF+轻图/`L2_observation`/L0 溯源、整数编号防幻觉引用映射、显式 `save_as_observation=True` 时的全量证据隐私防降级守卫 + `WriteGuard` + 空间写 ACL + `review_policy` 路由 + `commit_dream_observation`/`upsert_memory` 安全写回）；在 `src/memohub/api/app.py` 注册 `reflect` 标签与薄壳路由 `POST /v1/spaces/{space_id}/reflect` 并重新导出 `docs/openapi.json`；补齐 `tests/test_v03_reflect_qa.py` 与 `tests/test_openapi_and_docker.py` 并验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_reflect_qa.py tests/test_openapi_and_docker.py` 全绿。

## 2. 第 10 个纯 HTTP 薄壳 MCP 工具 `memory_reflect` 与文档同步

- [ ] 2.1 按 TDD 在 `src/memohub/mcp_server/server.py` 注册第 10 个纯 HTTP 转发工具 `memory_reflect`（默认 `save_as_observation=False`，严守零 `memohub.core`/`memohub.storage`/驱动导入与零 `.repo` 访问 AST 边界）；同步更新 `packages/agent-plugin/skills/memohub-memory/SKILL.md`（完整 10 工具小节与全部参数反引号对齐）、`packages/agent-plugin/README.md` 与根 `README.md`；更新 `tests/test_mcp_server.py` 与 `tests/test_agent_plugin_package.py` 验证 10 工具注册、HTTP 转发与零漂移门禁（`$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_mcp_server.py tests/test_agent_plugin_package.py tests/test_week3_acceptance.py` 全绿）。

## 3. 全量门禁与 OpenSpec 校验

- [ ] 3.1 执行全量代码检查、全量测试、既有评测回归与 OpenSpec 严格校验，确保零告警零回归：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json`（64/64 PASS）与 `$env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`（40/40 PASS）、`openspec validate --all --strict`（全绿零警告）。

## Workflow follow-up

- 通过 `reviewer-v03m3`（`gemini-4-carbon-high`）完成整分支规范与质量审校并收敛所有问题。
- 推送 `feat/v03-m3-reflect-qa` 并创建 PR #15，等待 GitHub Actions 3 项 CI 全绿后暂停请用户确认 Squash Merge。
- 合并后归档 `v03-m3-reflect-qa` 并同步 `openspec/specs/`，再展开并推进最终冲刺里程碑 `v03-m4-refs-offload-and-release`（`v0.3.0` 发版）。
