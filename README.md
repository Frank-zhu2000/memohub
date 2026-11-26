# MemoHub — 统一可治理记忆中台（MVP v0.1 骨架）

> 同核双模（Personal 嵌入式 SQLite ↔ Team/Infra PostgreSQL 单栈）·「1 核心 + 3 薄壳」互补接入 · DB 唯一真相源 + `mem://` 可读投影。
>
> 完整架构设计与分周计划见：[统一记忆中台架构设计与MVP初稿计划.md](../design/统一记忆中台架构设计与MVP初稿计划.md) · [架构图 SVG](../design/unified-memory-platform-v2.svg)

## 目录结构

```text
memohub/
├── pyproject.toml                   # Python 3.11+ 工程配置
├── .env.example                     # Personal / Team 双模与云端模型环境变量模板
├── src/memohub/
│   ├── config.py                    # 双模配置（MEMOHUB_MODE=personal|team）
│   ├── models.py                    # 核心领域模型（双时间轴、双层 Profile、四档 ACL、mem:// URI）
│   ├── storage/                     # Repository 抽象 + SQLite(sqlite-vec) / PostgreSQL(pgvector+RLS) 骨架
│   ├── core/                        # 写入守卫、云端小模型/Embedding 路由、引擎主干、mem:// & MD 投影器
│   ├── api/                         # FastAPI 主入口（/v1/* + /compat/mem0/v1/memories）
│   └── mcp_server/                  # FastMCP 服务（memory_profile/recall/retain/browse/forget）
├── packages/agent-plugin/           # Agent Plugins 1.0 便携包（Cursor / Antigravity / Codex / OpenCode / Claude Code）
│   ├── plugin.json
│   ├── mcp.json
│   └── skills/memohub-memory/SKILL.md
└── plugins/claude-code/             # MVP v0.1 首发主力原生 Hook 薄插件（SessionStart / UserPromptSubmit / Stop）
    ├── .claude-plugin/plugin.json
    ├── hooks/hooks.json
    └── scripts/memohub_hook.py
```

## 快速启动（开发骨架）

```bash
# 1. 配置云端小模型与商用 Embedding（必选）
cp .env.example .env

# 2. 安装依赖并启动核心 API（Personal 模式默认 SQLite 单进程）
uv sync
uv run uvicorn memohub.api.app:app --host 127.0.0.1 --port 8765 --reload

# 3. 启动便携 MCP Server（stdio 模式，供 Agent Plugins / IDE 挂载）
uv run python -m memohub.mcp_server.server
```
