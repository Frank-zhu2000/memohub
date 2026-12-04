# Tasks

## 1. 独立 LLM Proxy 核心薄壳与 SSE/Fail-Open/SSRF 防护（TDD）

- [x] 1.1 在 `tests/test_v02_llm_proxy.py` 编写失败测试（RED）：覆盖 `ProxyConfig` 服务端上游白名单防 SSRF（合法白名单通过、非法主机抛 `ConfigurationError`、忽略客户端 `X-Upstream-URL`/`X-Target-URL` 头）、OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages` 非流式与 `stream=true` SSE 分块实时透传、多模态与 `tools` 原块零破坏、`<=200ms` 前置召回注入与超时 Fail-Open、MemoHub 离线 100% Fail-Open、`X-MemoHub-Bypass: 1` 跳过注入与抓取、流关闭后异步 `POST /retain`、`X-MemoHub-*` 身份覆写与剥离、上游 Key 与 `MEMOHUB_API_KEY` 双向零泄露及非法 JSON `422`。
- [x] 1.2 实现 `src/memohub/proxy/__init__.py`、`src/memohub/proxy/config.py`、`src/memohub/proxy/protocol.py` 与 `src/memohub/proxy/app.py`，严守薄壳 AST 边界（零 `memohub.core`/`memohub.storage`/DB 驱动导入，零 `.repo` 访问），运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_llm_proxy.py -v -W error` 确认全绿（GREEN）。

## 2. CLI `memohub proxy`、`.env.example` 与 Docker Compose `proxy` Profile（TDD）

- [x] 2.1 在 `tests/test_cli.py` 与 `tests/test_openapi_and_docker.py` 补充失败测试（RED）：覆盖 `memohub proxy --check-only`（合法配置退出码 `0` 且输出脱敏、非白名单主机退出码 `2`、缺失或畸形上游报错且不泄密钥）以及 `docker-compose.yml` 中 `memohub-proxy` 服务（`profiles: ["proxy"]`、`PYTHONUTF8: "1"`、依赖健康 `memohub-api`、回环绑定、零宿主机挂载）。
- [x] 2.2 更新 `src/memohub/cli.py`（新增 `proxy` 子命令）、`pyproject.toml`（注册 `memohub-proxy` 入口）、`.env.example`（补充 `MEMOHUB_PROXY_*` 配置说明）与 `docker-compose.yml`（新增 `memohub-proxy` 服务），运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_cli.py tests/test_openapi_and_docker.py -v -W error` 确认全绿（GREEN）。

## 3. 4 套多端原生薄壳适配器（Cursor / Codex / OpenCode / AgentScope）（TDD）

- [ ] 3.1 在 `tests/test_v02_multi_harness.py` 编写失败测试（RED）：覆盖 `plugins/cursor/`（`hooks.json` UTF-8 + 双引号路径、`session-start`/`before-submit`/`stop` 在线联调与离线/畸形输入退出码 `0`）、`plugins/codex/`（`notify` 参数与 stdin 解析、`harness="codex"` 捕获与离线退出码 `0`）、`plugins/opencode/`（`package.json` 零重依赖契约、`index.mjs` Fail-Open 静态断言及存在 `node` 时的真实 ESM 在线/离线冒烟测试）、以及 `src/memohub/adapters/agentscope.py`（零 `agentscope` 强依赖、异步/同步存取与 `fail_open=True` 离线空返回）。
- [ ] 3.2 实现 `plugins/cursor/`（`hooks.json`、`scripts/memohub_cursor_hook.py`、`README.md`）、`plugins/codex/`（`scripts/memohub_codex_notify.py`、`config.example.toml`、`README.md`）、`plugins/opencode/`（`package.json`、`index.mjs`、`README.md`）以及 `src/memohub/adapters/__init__.py`、`src/memohub/adapters/agentscope.py`，运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_multi_harness.py -v -W error` 确认全绿（GREEN）。

## 4. 薄壳 AST 边界门禁、CI 同步与全量回归验证

- [ ] 4.1 扩展薄壳 AST 架构边界测试（`tests/test_v02_multi_harness.py` / `tests/test_week3_acceptance.py`）覆盖 `src/memohub/proxy/`、`src/memohub/adapters/`、`plugins/cursor/scripts/` 与 `plugins/codex/scripts/`，并更新 `.github/workflows/ci.yml` 与 `README.md` 中的 Ruff 扫描路径（纳入新增 Python Hook 脚本）。
- [ ] 4.2 运行全量本地门禁：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json` 与 `openspec validate "v02-m3-proxy-and-harnesses" --strict`，确认全部零告警、零越权、零残留。

## Workflow follow-up

- 在独立分支 `feat/v02-m3-proxy-and-harnesses` 推送并发起 PR，确认 GitHub Actions 3-job CI 全绿后暂停等待用户审校确认 Squash Merge。
- PR 合并后运行 `/openspec-archive-change` 归档 `v02-m3-proxy-and-harnesses` 并同步主规范。
