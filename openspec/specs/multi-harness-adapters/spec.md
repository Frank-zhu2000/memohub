# multi-harness-adapters Specification

## Purpose

定义 MemoHub 面向 Cursor、OpenCode、Codex CLI 与 AgentScope 的 4 套原生薄壳适配器契约，统一纯 HTTP REST 调用、严格 Fail-Open、Windows 中文路径 UTF-8 兼容以及零核心/存储依赖边界。

## Requirements

### Requirement: Cursor 原生 Hook 薄壳（plugins/cursor/）
系统 SHALL 提供 `plugins/cursor/` 原生 Hook 薄壳（含 `hooks.json`、纯标准库 Python 脚本 `scripts/memohub_cursor_hook.py` 与 `README.md`），覆盖会话启动画像注入、提交前召回与回合后异步 `retain`。所有脚本 MUST 显式启用 UTF-8 与路径双引号，并在 MemoHub 离线或超时时以退出码 `0` 严格 Fail-Open。

#### Scenario: Cursor Hook 在线完成画像/召回/捕获且离线退出码为 0
- **WHEN** 分别在 MemoHub Core 在线与不可达端口条件下，通过 stdin JSON 调用 `memohub_cursor_hook.py` 的 `session-start`、`before-submit` 与 `stop` 动作
- **THEN** 在线模式 MUST 返回标准 JSON 上下文并异步提交 `retain`（`metadata.harness="cursor"`）；离线或畸形 stdin 时 MUST 保持空 stdout 且退出码严格为 `0`

### Requirement: Codex CLI 原生 Notify 薄壳（plugins/codex/）
系统 SHALL 提供 `plugins/codex/` 适配器（含纯标准库 `scripts/memohub_codex_notify.py`、配置示例与 `README.md`），支持解析 Codex CLI `notify` 事件（命令行 JSON 参数或 stdin JSON）提取本轮对话并有界异步提交 `POST /v1/spaces/{space_id}/retain`（`metadata.harness="codex"`），同时提供 `config.toml` MCP 挂载模板；任何网络或解析异常 MUST 以退出码 `0` Fail-Open。

#### Scenario: Codex notify 钩子捕获对话且故障时 Fail-Open
- **WHEN** 使用合法 `agent-turn-complete` 载荷在线调用 `memohub_codex_notify.py`，以及在后端离线或畸形 JSON 时调用同一脚本
- **THEN** 在线调用 MUST 向 MemoHub 提交带 `harness="codex"` 的 `retain` 请求，异常场景 MUST 不抛未捕获异常且退出码严格为 `0`

### Requirement: OpenCode 原生 TS/JS 插件薄壳（plugins/opencode/）
系统 SHALL 提供 `plugins/opencode/` 轻量零重依赖原生插件（含 `package.json`、`index.mjs` 与 `README.md`），仅使用标准 `fetch` 与 `AbortSignal.timeout` 实现会话前召回注入与会话后异步捕获（`metadata.harness="opencode"`），支持 `MEMOHUB_URL`/`MEMOHUB_API_KEY` 等统一环境变量并严格 Fail-Open，严禁引入本地数据库驱动或重型运行时依赖。

#### Scenario: OpenCode 插件通过契约校验与离线 Fail-Open 行为测试
- **WHEN** 校验 `plugins/opencode/package.json`、`index.mjs` 并在模拟离线与在线服务端下验证其钩子函数
- **THEN** `package.json` MUST 声明零第三方数据库/核心依赖，在线钩子 MUST 正确注入上下文与调用 `retain`，离线/超时 MUST 吞吐异常返回安全空结果不阻塞宿主

### Requirement: AgentScope 零强依赖 Python 薄壳（src/memohub/adapters/agentscope.py）
系统 SHALL 提供 `src/memohub/adapters/agentscope.py`，在不将 `agentscope` 列为必装依赖的前提下实现符合 AgentScope `LongTermMemory` 风格的异步/同步薄壳接口（`record_to_memory` / `retrieve_from_memory` / `record` / `retrieve`），仅通过 `httpx` 调用 MemoHub REST API（`/retain`、`/recall`、`/profile`），严守 AST 薄壳边界并支持 Fail-Open 可配置超时。

#### Scenario: AgentScope 适配器在无 agentscope 安装环境下完成记忆存取与 Fail-Open
- **WHEN** 在仅安装 MemoHub 标准依赖的环境中实例化 `MemoHubAgentScopeMemory` 并分别执行在线存取与离线超时召回
- **THEN** 在线调用 MUST 正确转发 `POST /retain` 与 `POST /recall` 并返回格式化记忆列表；开启 `fail_open=True`（默认）且后端不可达时 MUST 返回空结果而非抛异常中断 Agent 推理
