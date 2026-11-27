# MemoHub — 统一可治理记忆中台（MVP v0.1）

> 同核双模（Personal 嵌入式 SQLite ↔ Team/Infra PostgreSQL 单栈）·「1 核心 + 3 薄壳」互补接入 · DB 唯一真相源 + `mem://` 可读投影。
>
> 完整架构设计与分周计划见：[统一记忆中台架构设计与MVP初稿计划.md](../design/统一记忆中台架构设计与MVP初稿计划.md) · [架构图 SVG](../design/unified-memory-platform-v2.svg)

## 目录结构

```text
memohub/
├── pyproject.toml                   # Python 3.11+ 工程配置（memohub-api / memohub-mcp）
├── .env.example                     # Personal / Team 双模与云端模型环境变量模板
├── src/memohub/
│   ├── config.py                    # 双模配置（MEMOHUB_MODE=personal|team）
│   ├── models.py                    # 核心领域模型（双时间轴、双层 Profile、四档 ACL、mem:// URI）
│   ├── storage/                     # Repository 抽象 + SQLite(sqlite-vec) / PostgreSQL(pgvector+RLS)
│   ├── core/                        # 写入守卫、云端小模型/Embedding 路由、引擎主干、mem:// & MD 投影器
│   ├── api/                         # FastAPI 薄壳入口（/v1/* + /compat/mem0/*）
│   └── mcp_server/                  # mcp 2.x 薄壳服务（memory_profile/recall/retain/browse/forget）
├── packages/agent-plugin/           # Agent Plugins 1.0 便携包（Cursor / Antigravity / Codex / OpenCode / Claude Code）
│   ├── plugin.json
│   ├── mcp.json                     # Personal 模式（stdio）模板
│   ├── mcp.team.json                # Team 模式（streamable-http）模板
│   ├── README.md
│   └── skills/memohub-memory/SKILL.md
└── plugins/claude-code/             # Claude Code 原生 Hook 薄壳插件（SessionStart / UserPromptSubmit / Stop）
    ├── .claude-plugin/plugin.json
    ├── hooks/hooks.json
    ├── README.md
    └── scripts/memohub_hook.py
```

## 快速启动（MVP v0.1）

### 1. 环境配置与依赖同步

```powershell
# 配置云端小模型与商用 Embedding（必选）
Copy-Item .env.example .env

# 安装 Personal + 开发测试依赖（或追加 --extra team 安装 PG 驱动）
uv sync --extra personal --extra dev

# Windows 含中文路径终端务必开启 UTF-8
$env:PYTHONUTF8=1
```

### 2. 启动核心 API 服务

```powershell
# Personal 模式默认监听 http://127.0.0.1:8765（SQLite + 本地 .md 投影）
$env:PYTHONUTF8=1; uv run memohub-api
```

- **Mem0 兼容基址**：将兼容客户端指向 `http://127.0.0.1:8765/compat/mem0`（支持 `/v1/ping`、`/v1/memories`、`/v3/memories/*`，Team 模式支持 `Authorization: Token <MEMOHUB_API_KEY>`）。

### 3. 启动薄壳 MCP Server（`memohub-mcp`）

```powershell
# Personal 模式（stdio）
$env:PYTHONUTF8=1; uv run memohub-mcp --transport stdio

# Team / Infra 模式（Streamable HTTP，端点 http://127.0.0.1:8766/mcp）
$env:PYTHONUTF8=1; uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp
```

- **Team `streamable-http` 鉴权与部署边界**：`memohub-mcp` 从自身进程环境变量读取 `MEMOHUB_API_KEY`、`MEMOHUB_URL`、`MEMOHUB_TENANT_ID`、`MEMOHUB_USER_ID` 与 `MEMOHUB_SPACE_ID`。当设置 `MEMOHUB_API_KEY` 时，`/mcp` 端点会强制校验入站请求头 `Authorization: Bearer <MEMOHUB_API_KEY>`（与 `packages/agent-plugin/mcp.team.json` 保持一致，未授权请求直接返回 `401`）。若需将 `memohub-mcp` 暴露至 `127.0.0.1` 之外，**务必部署在终止 TLS 的反向代理之后**。

### 4. 多 Harness 插件接入

- **Claude Code 原生 Hook（零额外 Tool Call，Fail-Open）**：
  ```bash
  claude --plugin-dir "<path-to-memohub>/plugins/claude-code"
  ```
  详见 [plugins/claude-code/README.md](plugins/claude-code/README.md)。
- **便携 Agent Plugins 1.0（Cursor / Antigravity / Codex / OpenCode / Claude Code）**：
  挂载 [packages/agent-plugin/](packages/agent-plugin/README.md)（含 `mcp.json` / `mcp.team.json` 与 `skills/memohub-memory/SKILL.md`）。若在外部配置中引用本地目录，请始终对路径加双引号并设置 `PYTHONUTF8=1`。

### 5. 测试与代码检查

```powershell
$env:PYTHONUTF8=1; uv run pytest -v -W error
$env:PYTHONUTF8=1; uv run ruff check src tests
```
