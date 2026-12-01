# Proposal

## Why

MemoHub 目前已覆盖 MCP + `SKILL.md` 与 Claude Code 原生 Hook，但在真实个人日常与企业研发环境中仍有两类关键接入空白：
1. 缺乏 Hook 或 MCP 扩展能力的封闭客户端与遗留系统，需要一个改 `BASE_URL` 即可生效的零代码透明代理薄壳（`LLM Proxy`），在不阻塞首字延迟（TTFT）与 100% Fail-Open 的前提下自动完成前置召回注入与回合后记忆抓取；
2. 主力多端编码与 Agent 生态（Cursor、OpenCode、Codex CLI、AgentScope）需要轻量化原生薄壳适配器，避免每个端各自重复实现 HTTP 调用、Fail-Open 超时控制与 Windows UTF-8 兼容。

> **规划状态说明**：本 Change 在当前阶段先以 `proposal.md` 锁定 M3 范围与边界契约；待前序 Change `v02-m2-review-queue` 完成实现并归档后，再补齐完整的 delta `specs/`、`design.md` 与 `tasks.md`。

## What Changes

### 纳入范围（In Scope）
- 新增独立薄壳包 `src/memohub/proxy/` 与 CLI 入口 `memohub proxy`（默认监听 `127.0.0.1:8767`），同时支持 OpenAI `POST /v1/chat/completions` 与 Anthropic `POST /v1/messages`；
- 实现 `stream=true` 全量 SSE 分块实时透传（不缓冲整段回复、不阻塞 TTFT），前置记忆召回注入严格受 `<=200ms` 预算上限控制，流关闭后通过异步后台任务调用 `POST /v1/spaces/{space_id}/retain`；
- 实现 **100% Fail-Open**（MemoHub API 不可达或超时时直接透明转发上游 LLM）、严格服务端上游地址白名单防 SSRF（仅转发至环境变量 `MEMOHUB_PROXY_OPENAI_UPSTREAM` / `MEMOHUB_PROXY_ANTHROPIC_UPSTREAM` 及可选 `MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS`，禁止客户端请求头覆写任意上游 URL）以及调用方凭据（`Authorization` / `x-api-key`）纯内存透传（零落盘、零日志打印）；
- 在 `docker-compose.yml` 新增可选 `profiles: ["proxy"]` 编排服务；
- 新增 4 个多端原生薄壳适配器（严格仅通过 HTTP REST 调用 MemoHub，受 AST 边界与 Fail-Open 门禁约束）：
  - `plugins/cursor/`（Cursor Hooks）
  - `plugins/opencode/`（OpenCode TS/JS 插件）
  - `plugins/codex/`（Codex CLI notify / wrapper）
  - `src/memohub/adapters/agentscope.py`（零重依赖 AgentScope Python `LongTermMemory`/Hook 适配器）。

### 明确排除（Non-Goals / Out of Scope）
- 不修改核心双模存储表结构或 `review_queue` 内核逻辑（已在 M1/M2 完成）；
- 不实现 v0.2 M4 固定 Judge 评测集与 `v0.2.0` 发版报告；
- 不实现任何 v0.3–v1.0 远期特性（含超长工具日志 `refs/*.md` 卸载、轻图、Reflect/Dream、KMS 毁钥等）；
- 不在 Proxy 层实现模型路由计费、多供应商重试或持久化请求/响应明文日志。

## Capabilities

### New Capabilities
- `llm-proxy`: 独立零代码 OpenAI/Anthropic 透明反代薄壳（SSE 透传、有界前置注入、异步后置抓取、100% Fail-Open、服务端白名单防 SSRF、凭据零落盘透传）。
- `multi-harness-adapters`: 面向 Cursor、OpenCode、Codex CLI 与 AgentScope 的 4 套原生薄壳适配器与统一 Fail-Open/UTF-8 契约。

### Modified Capabilities
- `thin-shells-api-mcp`: 将 `src/memohub/proxy/`、`src/memohub/adapters/` 与新增 `plugins/*` 纳入薄壳 AST 架构边界门禁。
- `eval-and-ops`: 扩展 `memohub` CLI 新增 `proxy` 子命令，并在 `docker-compose.yml` 增加可选 `proxy` profile。

## Impact

- **新增薄壳与适配器**：`src/memohub/proxy/`、`src/memohub/adapters/agentscope.py`、`plugins/cursor/`、`plugins/opencode/`、`plugins/codex/`。
- **配置与运维**：`src/memohub/config.py`、`src/memohub/cli.py`、`pyproject.toml`、`.env.example`、`docker-compose.yml`。
- **测试门禁**：新增 Proxy（OpenAI/Anthropic SSE + Fail-Open + SSRF + 凭据脱敏）与 4 端适配器的 AST/集成测试。
