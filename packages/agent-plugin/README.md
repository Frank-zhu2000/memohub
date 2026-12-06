# MemoHub Portable Agent Plugin (`packages/agent-plugin/`)

本目录为符合 **Agent Plugins 1.0** 规范的轻量便携插件包，不包含任何抽取、向量化、分词或数据库逻辑（所有核心能力均通过薄壳 MCP 协议转发至 MemoHub Core 服务）。

## 文件清单

- `plugin.json`：Agent Plugins 1.0 清单文件，声明 `skills/memohub-memory` 与默认 `mcp.json`。
- `mcp.json`：**Personal 模式（`stdio`）** MCP 启动配置，通过 `uv run --directory "../.." python -X utf8 -m memohub.mcp_server.server --transport stdio` 启动，默认连接本地 `http://127.0.0.1:8765`。
- `mcp.team.json`：**Team / Infra 模式（`streamable-http`）** MCP 模板配置，指向团队统一 MCP 端点 `http://127.0.0.1:8766/mcp`，使用 `Authorization: Bearer ${MEMOHUB_API_KEY}` 鉴权。
- `skills/memohub-memory/SKILL.md`：便携记忆技能说明（覆盖 15 个 MCP 工具：`memory_profile` / `memory_recall` / `memory_retain` / `memory_browse` / `memory_forget` / `memory_slot_get` / `memory_slot_set` / `memory_review_list` / `memory_review_decide` / `memory_reflect` / `memory_erasure_certificate` / `memory_grep` / `memory_compact_context` / `memory_read_attachment` / `memory_connector_status`，含 L0/L1/L2 渐进浏览、四档 ACL、双时间轴 `as_of`、团队审批/撤回、默认只读的 3 跳下钻综合推理问答、`rag_only` 资源与强 ACL/RLS `grep` 精确检索、按目标上下文压缩与 `/mcp/{space_id}` 路径挂载、多模态附件读取、外部连接器状态巡检，以及被遗忘权 `dry_run` 预演与 `HMAC-SHA256` 删除证明核验）。

---

## 快速前置条件

1. **启动 MemoHub Core API**：
   - Personal 模式默认监听 `http://127.0.0.1:8765`（如 `uv run uvicorn memohub.api.app:app --host 127.0.0.1 --port 8765`）。
   - Team 模式若使用独立 MCP HTTP 网关，可运行：`uv run python -X utf8 -m memohub.mcp_server.server --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp`。
   - **Team `streamable-http` 鉴权与网络边界**：`memohub-mcp` 从自身进程环境变量读取 `MEMOHUB_API_KEY`、`MEMOHUB_URL`、`MEMOHUB_TENANT_ID`、`MEMOHUB_USER_ID` 与 `MEMOHUB_SPACE_ID`；当设置了 `MEMOHUB_API_KEY` 时，服务端会在 `/mcp` 端点强制校验入站 `Authorization: Bearer <MEMOHUB_API_KEY>`（与 `mcp.team.json` 对齐，缺失或错误返回 `401`）。如需暴露到 `127.0.0.1` 之外，**必须置于终止 TLS 的反向代理（如 Nginx / Caddy / Ingress）之后**，避免明文传输 Bearer 令牌。
2. **Windows UTF-8 与路径加引号注意事项**：
   - 含中文路径的 Windows 环境下，**必须**在环境变量中设置 `PYTHONUTF8=1`（`mcp.json` 已内置），且启动命令显式携带 `python -X utf8`。
   - 若在外部客户端配置中填写仓库或插件目录路径，**务必使用双引号包裹路径**（例如 `"<path-to-memohub>"`），切勿在公共配置中硬编码个人盘符路径。

---

## 多 Harness 挂载指南

### 1. Cursor
- **Personal (`stdio`)**：将 `mcp.json` 中的 `mcpServers.memohub` 合并至项目 `.cursor/mcp.json` 或全局 `~/.cursor/mcp.json`；若从仓库外引用，将 `--directory` 参数替换为带双引号的 `"<path-to-memohub>"` 并保留 `PYTHONUTF8=1`。
- **Team (`streamable-http`)**：复制 `mcp.team.json` 中的配置到 `.cursor/mcp.json`，将 `${MEMOHUB_API_KEY}` 替换为团队令牌。
- **Skill 挂载**：将 `skills/memohub-memory/SKILL.md` 链接或复制到 `.cursor/skills/memohub-memory/SKILL.md`（或通过 Cursor Rules 引用）。

### 2. Antigravity
- 将 `packages/agent-plugin` 作为 Agent Plugin 目录挂载（读取 `plugin.json` 自动识别 `mcp.json` 与 `skills/memohub-memory`）；Team 模式下改用 `mcp.team.json` 中的 `/mcp` Streamable HTTP 地址并配置环境变量 `MEMOHUB_API_KEY`。

### 3. Codex
- 在 Codex MCP 配置（如 `~/.codex/config.toml` 或对应 JSON MCP 节）中注册 `memohub`：
  - Personal 模式使用 `command = "uv"`、`args = ["run", "--directory", "<path-to-memohub>", "python", "-X", "utf8", "-m", "memohub.mcp_server.server", "--transport", "stdio"]` 与 `PYTHONUTF8 = "1"`；
  - Team 模式直接配置 `url = "http://127.0.0.1:8766/mcp"`（`streamable-http`）与 Bearer Header。
- 将 `skills/memohub-memory/SKILL.md` 挂载至 Codex Skills 目录以获得 `memory_profile` / `memory_recall` / `memory_browse` 编排指引。

### 4. OpenCode
- 在 `opencode.json` 的 `mcp` 节点下引入 `mcp.json`（本地 `stdio`）或 `mcp.team.json`（团队 `streamable-http`，端点 `/mcp`），并将 `skills/memohub-memory` 加入 OpenCode 的 skills 路径；注意为 Windows 路径参数加上双引号并保留 `PYTHONUTF8=1`。

### 5. Claude Code
- **原生 Hook + 便携插件协同**：
  - 本仓库 `plugins/claude-code/` 提供零额外 Tool Call 的 `SessionStart` / `UserPromptSubmit` / `Stop` 原生 Hook；
  - 同时可将本目录通过 `claude --plugin-dir "<path-to-memohub>/packages/agent-plugin"` 挂载（或在 `.mcp.json` 中合并 `mcp.json` / `mcp.team.json`），用于手动 `memory_browse`、`memory_reflect` 下钻推理、`as_of` 时间回放、`memory_forget` 纠偏/预演/擦除与 `memory_erasure_certificate` 删除证明核验。
  - 多 Harness 共享同一记忆空间时，请在各客户端保持一致的 `MEMOHUB_SPACE_ID`（如 `personal:owner` 或 `team:<project>`），并用 `MEMOHUB_AGENT_ID` 区分客户端身份。
