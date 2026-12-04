# MemoHub Codex CLI Native Notify Thin Shell (`plugins/codex/`)

纯 Python 标准库实现的 **Codex CLI 原生 `notify` 薄壳适配器**（零第三方依赖、零 `memohub.*` 内核依赖，严格 **Fail-Open**），配合 `[mcp_servers.memohub]` 让 Codex CLI 自动捕获回合对话并按需召回长期记忆。

---

## 工作机制

1. **回合后自动捕获（`notify` 钩子）**
   - `scripts/memohub_codex_notify.py` 优先解析 `sys.argv[1]` 中的 JSON 事件载荷，未传参数时回退读取 `stdin` JSON。
   - 支持 Codex CLI 标准 `type == "agent-turn-complete"` 事件以及包含对话字段（`input-messages` / `input_messages` / `last-assistant-message` / `last_assistant_message` / `messages` / `transcript_summary`）的载荷，安全忽略非对话类事件。
   - 按 `MEMOHUB_HOOK_STOP_MAX_CHARS`（默认 `4000`）截取尾部 `user:` / `assistant:` 轮次，异步 `POST /v1/spaces/{space_id}/retain`（`metadata.harness="codex"`，保留 `thread_id` / `turn_id` / `cwd`）。
2. **主动记忆读写（MCP）**
   - 在 `~/.codex/config.toml` 中启用 `[mcp_servers.memohub]`，复用 `memohub-mcp` 提供的 `memory_profile` / `memory_recall` / `memory_retain` / `memory_browse` / `memory_forget`。

---

## 快速配置

参考 [`config.example.toml`](config.example.toml)，将以下片段合入 `~/.codex/config.toml`（替换 `<path-to-memohub>`）：

```toml
notify = ["python", "-X", "utf8", "<path-to-memohub>/plugins/codex/scripts/memohub_codex_notify.py"]

[mcp_servers.memohub]
command = "uv"
args = ["--directory", "<path-to-memohub>", "run", "memohub-mcp", "--transport", "stdio"]

[mcp_servers.memohub.env]
PYTHONUTF8 = "1"
MEMOHUB_URL = "http://127.0.0.1:8765"
MEMOHUB_TENANT_ID = "local"
MEMOHUB_SPACE_ID = "personal:owner"
MEMOHUB_USER_ID = "owner"
MEMOHUB_AGENT_ID = "codex"
```

---

## 环境变量与 Fail-Open 保证

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MEMOHUB_URL` | `http://127.0.0.1:8765` | MemoHub Core API 地址（回环地址自动绕过环境代理） |
| `MEMOHUB_TENANT_ID` | `local` | 租户标识（`X-Tenant-Id`） |
| `MEMOHUB_SPACE_ID` | `personal:owner` | 目标空间 |
| `MEMOHUB_USER_ID` | `owner` | 用户标识 |
| `MEMOHUB_AGENT_ID` | `codex` | Agent 标识 |
| `MEMOHUB_API_KEY` | `""` | Team 模式 Bearer Token |
| `MEMOHUB_HOOK_TIMEOUT_MS` | `1500` | HTTP 超时（毫秒） |
| `MEMOHUB_HOOK_STOP_MAX_CHARS` | `4000` | 捕获文本最大字符数 |
| `MEMOHUB_HOOK_DEBUG` | `0` | 设为 `1` 时向 stderr 输出脱敏异常摘要 |

- **Windows UTF-8 兼容**：使用 `python -X utf8` 与 `PYTHONUTF8 = "1"`，脚本自动将 stdio 重配为 UTF-8。
- **100% Fail-Open**：后端离线、超时、HTTP 异常、畸形 JSON 或空输入均以退出码 `0` 与空 stdout 静默返回，绝不干扰 Codex CLI 运行。
