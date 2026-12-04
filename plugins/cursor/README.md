# MemoHub Cursor Native Hook Plugin (`plugins/cursor/`)

纯 Python 标准库实现的 **Cursor 原生 Hook 薄壳插件**（零第三方依赖、零 `memohub.*` 内核依赖，严格 **Fail-Open**），将 MemoHub Core 的长期画像、前置召回与回合后异步记忆抓取无缝接入 Cursor 生命周期。

---

## 挂载事件与输出契约

`hooks.json`（`version: 1`）定义了以下 3 个原生事件：

1. **`sessionStart`**（`session-start`，timeout `3s`）
   - 调用 `GET /v1/spaces/{space_id}/profile/{user_id}`。
   - 若双层画像非空，输出 JSON：
     `{"continue": true, "additional_context": "<memohub_profile>\n...\n</memohub_profile>"}`。
2. **`beforeSubmitPrompt`**（`before-submit`，timeout `3s`）
   - 提取 `prompt`（回退 `user_prompt` / `input`），自动跳过空输入、`/` 斜杠命令及长度小于 `MEMOHUB_HOOK_MIN_PROMPT_LEN`（默认 `4`）的短消息。
   - 调用 `POST /v1/spaces/{space_id}/recall`（`include_profile=false`、`top_k=5`），非空时输出 JSON：
     `{"continue": true, "additional_context": "<memohub_recall>\n- [uri] text\n</memohub_recall>"}`。
3. **`stop`**（`stop`，timeout `5s`）
   - 若 `stop_hook_active=true` 则直接跳过防递归。
   - 按优先级提取有界对话文本（`transcript_summary` → UTF-8 JSONL `transcript_path` 尾部 → `messages` → `last_user_message`/`last_assistant_message`，上限 `MEMOHUB_HOOK_STOP_MAX_CHARS`），异步 `POST /v1/spaces/{space_id}/retain`（`metadata.harness="cursor"`），保持空 stdout。

---

## 快速配置

1. 启动 MemoHub Core REST API（例如 `$env:PYTHONUTF8=1; uv run memohub up --mode personal`）。
2. 将 `plugins/cursor/hooks.json` 配置到 Cursor 的 `.cursor/hooks.json` 或 `~/.cursor/hooks.json`，并将 `${CURSOR_PLUGIN_ROOT}` 指向本插件目录（含空格或中文目录时请务必保留双引号）。
3. 可选同时挂载 `packages/agent-plugin/` 以获得手动 MCP 工具（`memory_browse` / `memory_forget` / `as_of` 回放）。

---

## 环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MEMOHUB_URL` | `http://127.0.0.1:8765` | MemoHub Core API 地址（回环地址自动绕过环境代理） |
| `MEMOHUB_TENANT_ID` | `local` | 租户标识（`X-Tenant-Id`） |
| `MEMOHUB_SPACE_ID` | `personal:owner` | 目标空间（自动 URI 百分号编码） |
| `MEMOHUB_USER_ID` | `owner` | 用户标识（`X-User-Id` 与 `subject_id`） |
| `MEMOHUB_AGENT_ID` | `cursor` | Agent 标识（`X-Agent-Id`） |
| `MEMOHUB_API_KEY` | `""` | Team 模式 Bearer Token |
| `MEMOHUB_HOOK_TIMEOUT_MS` | `1500` | 单次 HTTP 请求超时（毫秒） |
| `MEMOHUB_HOOK_RECALL_BUDGET_TOKENS` | `1024` | 召回 Token 预算 |
| `MEMOHUB_HOOK_MIN_PROMPT_LEN` | `4` | 触发召回的最小 Prompt 长度 |
| `MEMOHUB_HOOK_STOP_MAX_CHARS` | `4000` | `stop` 阶段最大截取字符数 |
| `MEMOHUB_HOOK_DEBUG` | `0` | 设为 `1` 时向 stderr 输出脱敏异常摘要 |

---

## Windows UTF-8 与 Fail-Open 保证

- `hooks.json` 统一使用 `python -X utf8 "${CURSOR_PLUGIN_ROOT}/scripts/memohub_cursor_hook.py" <action>`，脚本内部自动将 stdin/stdout/stderr 重配为 UTF-8，并用 `encoding="utf-8"` 读取 JSONL。
- **100% Fail-Open**：无论遇到 MemoHub 离线、超时、HTTP 4xx/5xx、畸形 JSON 或缺失参数，均以退出码 `0`、空 stdout、零 stderr 噪音静默结束，绝不阻塞 Cursor。
