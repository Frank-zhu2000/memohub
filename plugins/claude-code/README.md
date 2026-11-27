# MemoHub Claude Code Native Hook Plugin (`plugins/claude-code/`)

零额外 Tool Call 的 **Claude Code 原生 Hook 薄壳插件**，基于纯 Python 标准库（无第三方依赖、无 `memohub.*` 内核依赖，冷启动极快）将 MemoHub Core 的长期记忆能力无缝接入 Claude Code 生命周期，并严格贯彻 **Fail-Open** 原则。

---

## 工作机制与标准输出信封

`hooks/hooks.json` 挂载以下 3 个原生事件：

1. **`SessionStart`**（`session-start`，timeout `3s`）
   - 请求 `GET /v1/spaces/{space_id}/profile/{subject_id}` 读取双层画像（静态事实 + 动态上下文）。
   - 若非空，输出标准 Hook JSON 信封：
     `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "<memohub_profile>\n...\n</memohub_profile>"}}`。
   - 画像为空时保持静默（空 stdout）。

2. **`UserPromptSubmit`**（`prompt-submit`，timeout `3s`）
   - 自动跳过空输入、`/` 斜杠命令（如 `/clear`）、以及长度小于 `MEMOHUB_HOOK_MIN_PROMPT_LEN`（默认 `4`）的寒暄短语（例如 `"ok"`），同时支持 4 字中文核心查询（如 `"依赖管理"`）。
   - 请求 `POST /v1/spaces/{space_id}/recall`（`include_profile=false`、`top_k=5`、`budget_tokens=MEMOHUB_HOOK_RECALL_BUDGET_TOKENS`）。
   - 召回非空时输出标准 Hook JSON 信封：
     `{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "<memohub_recall>\n- [uri] text\n</memohub_recall>"}}`。

3. **`Stop`**（`session-stop`，timeout `5s`）
   - 若 `stop_hook_active=true`，立即跳过以防止递归死循环。
   - 按优先级提取会话内容（受 `MEMOHUB_HOOK_STOP_MAX_CHARS` 截断上限约束）：
     1. `transcript_summary`（非空字符串优先）；
     2. `transcript_path` 指向的 UTF-8 JSONL 对话记录（兼容扁平 `{role, content}` 与 Claude Code 嵌套 `{type, message: {role, content}}` 格式，保留最近若干轮 `user` / `assistant` 纯文本轮次）；
     3. 回退组合 `last_user_message` / `last_assistant_message`。
   - 异步 `POST /v1/spaces/{space_id}/retain`（服务端 `202 Accepted` 快速入队，带 `metadata.harness="claude-code"`、`session_id` 与 `cwd`），保持空 stdout。

---

## 快速安装与启用

1. **启动 MemoHub Core REST API**：
   - Personal 模式默认监听 `http://127.0.0.1:8765`；Team 模式可指向团队服务地址并设置 `MEMOHUB_API_KEY`。
2. **挂载原生 Hook 插件**：
   ```bash
   claude --plugin-dir "<path-to-memohub>/plugins/claude-code"
   ```
3. **可选配合 MCP 便携插件包**：
   - 若需手动使用 `memory_browse`（L0/L1/L2）、双时间轴 `as_of` 回放或 `memory_forget` 纠偏/擦除，可同时挂载 `packages/agent-plugin/`。

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MEMOHUB_URL` | `http://127.0.0.1:8765` | MemoHub Core API 基础地址 |
| `MEMOHUB_TENANT_ID` | `local` | 租户标识（对应 `X-Tenant-Id`） |
| `MEMOHUB_SPACE_ID` | `personal:owner` | 目标记忆空间（URI 路径自动百分号编码） |
| `MEMOHUB_USER_ID` | `owner` | 主体用户标识（对应 `X-User-Id` 与 `subject_id`） |
| `MEMOHUB_AGENT_ID` | `claude-code` | Agent 标识（对应 `X-Agent-Id`） |
| `MEMOHUB_API_KEY` | `""` | Team 模式 Bearer Token（非空时注入 `Authorization`） |
| `MEMOHUB_HOOK_TIMEOUT_MS` | `1500` | 单次 HTTP 请求超时（毫秒） |
| `MEMOHUB_HOOK_RECALL_BUDGET_TOKENS` | `1024` | `UserPromptSubmit` 召回 Token 预算 |
| `MEMOHUB_HOOK_MIN_PROMPT_LEN` | `4` | 触发自动召回的最小 Prompt 字符数 |
| `MEMOHUB_HOOK_STOP_MAX_CHARS` | `4000` | `Stop` 阶段截取尾部对话文本的最大字符数 |
| `MEMOHUB_HOOK_DEBUG` | `0` | 设为 `1` 时将异常摘要输出到 stderr（密钥自动脱敏） |

---

## Windows 中文路径与 UTF-8 注意事项

- `hooks/hooks.json` 统一使用 `python -X utf8 "${CLAUDE_PLUGIN_ROOT}/scripts/memohub_hook.py" <action>`，通过双引号包裹插件路径以兼容 Windows 含空格或中文字符的目录。
- `memohub_hook.py` 启动时自动将 `sys.stdin` / `sys.stdout` 重配为 `encoding="utf-8", errors="replace"`，并以 `encoding="utf-8", errors="replace"` 读取 `transcript_path` JSONL 文件。
- 在 Windows 终端运行前建议显式设置 `$env:PYTHONUTF8=1`，并在传递 `--plugin-dir "<path-to-memohub>/plugins/claude-code"` 时始终保留双引号。

---

## Fail-Open 容错保证

本插件严格保证 **永不阻塞 Claude Code 会话**：
- 无论遇到 MemoHub 服务未启动（连接拒绝）、网络超时、HTTP `4xx/5xx`、响应体非 JSON、stdin JSON 畸形、缺少 CLI 参数，还是 `transcript_path` 不存在/不可读，脚本均会**以退出码 `0` 静默结束并保持空 stdout**（未开启 `MEMOHUB_HOOK_DEBUG=1` 时不产生任何 stderr 噪音）。
