# MemoHub OpenCode Native ESM Plugin (`plugins/opencode/`)

零第三方运行时依赖的 **OpenCode 原生 ESM 薄壳插件**（`package.json` `dependencies: {}`），仅使用 Node 18+ 原生 `fetch` 与 `AbortSignal.timeout` 对接 MemoHub Core REST API，严格 **Fail-Open**。

---

## 导出接口

```js
import { createMemoHubPlugin, loadConfig } from "./plugins/opencode/index.mjs";

const plugin = createMemoHubPlugin();
// 1. 提示前召回（GET /profile + POST /recall）
const { additionalContext, profile, items } = await plugin.beforePrompt({
  prompt: "项目统一使用什么 Python 依赖管理工具？",
});

// 2. OpenCode 原生 system prompt 注入钩子
const output = { system: ["You are a helpful coding assistant."] };
await plugin["experimental.chat.system.transform"]({ prompt: "依赖管理规范" }, output);

// 3. 回合后异步记忆捕获（POST /retain, metadata.harness="opencode"）
await plugin.afterTurn({
  userMessage: "请确认测试命令",
  assistantMessage: "运行 uv run pytest -v -W error",
  sessionId: "sess-01",
});
```

---

## 环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MEMOHUB_URL` | `http://127.0.0.1:8765` | MemoHub Core API 地址 |
| `MEMOHUB_TENANT_ID` | `local` | 租户标识（`X-Tenant-Id`） |
| `MEMOHUB_SPACE_ID` | `personal:owner` | 目标记忆空间 |
| `MEMOHUB_USER_ID` | `owner` | 用户标识 |
| `MEMOHUB_AGENT_ID` | `opencode` | Agent 标识 |
| `MEMOHUB_API_KEY` | `""` | Team 模式 Bearer Token |
| `MEMOHUB_HOOK_TIMEOUT_MS` | `1500` | 单次请求超时（`AbortSignal.timeout`） |
| `MEMOHUB_HOOK_RECALL_BUDGET_TOKENS` | `1024` | 召回 Token 预算 |
| `MEMOHUB_HOOK_MIN_PROMPT_LEN` | `4` | 触发召回的最小 Prompt 长度 |
| `MEMOHUB_HOOK_STOP_MAX_CHARS` | `4000` | `afterTurn` 最大截取字符数 |
| `MEMOHUB_HOOK_DEBUG` | `0` | 设为 `1` 时向 stderr 打印脱敏错误 |

---

## Fail-Open 与架构边界

- **零重依赖**：不引入任何 SQLite/PostgreSQL 驱动或第三方 npm 包。
- **100% Fail-Open**：所有网络错误、超时与非 2xx 响应均在内部捕获；`beforePrompt` 返回 `{ additionalContext: "", profile: null, items: [] }`，`afterTurn` 返回 `{ retained: false }`，绝不抛异常阻塞宿主会话。
