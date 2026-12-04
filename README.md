# MemoHub — 统一可治理记忆中台（v0.2.0）

> 同核双模（Personal 嵌入式 SQLite ↔ Team/Infra PostgreSQL 单栈）·「1 厚内核 + 3 薄壳」互补接入 · DB 唯一真相源 + `mem://` 可读投影 · 结构化槽位/事件 · 团队审批/撤回 · 零代码 LLM Proxy · 64 题 Q1–Q8 与独立 Fixed Judge 评测。
>
> 完整规范与交付文档：[OpenAPI 3.1 规范](docs/openapi.json) · [v0.2.0 评测与发版报告](docs/reports/v0.2-eval-and-release-report.md) · [MVP v0.1 Pilot 与评测报告](docs/reports/mvp-v0.1-pilot-and-eval-report.md) · [统一记忆中台架构设计](../design/统一记忆中台架构设计与MVP初稿计划.md) · [架构图 SVG](../design/unified-memory-platform-v2.svg)

## v0.2.0 核心能力总览（M1 – M4）

- **核心底座（v0.1）**：SQLite（`sqlite-vec` + `jieba` FTS5 + 本地 `.md` 投影）与 PostgreSQL（`pgvector` + `to_tsvector('simple', fts_tokens)` + `FORCE ROW LEVEL SECURITY`）双模同构；`WriteGuard` 密钥/中文 PII 脱敏与 Prompt Injection 拦截；DB-backed 批抽队列与双时间轴 `as_of` 回放；四档 ACL SQL 下推（`private` / `agent` / `team` / `restricted`）；`/compat/mem0/*` 兼容路由与 Subject 级联擦除。
- **M1 结构化槽位与签名业务事件（`memory_slot` + `/events`）**：支持带点号键名（如 `account.tier`）的双时间轴槽位 CRUD、CAS 乐观锁版本控制（过期版本返回 `409`）、四档槽位 ACL（`admin` 亦不可读他人 `private` 槽位）、预算受限时最高优先级槽位召回；提供 `HMAC-SHA256` 签名验签与 `external_ref` 幂等的业务事件适配器（`order` / `ticket` / `github_ci` / `generic`）。
- **M2 团队审批流与一键撤回（`review_queue`）**：支持空间级 `review_policy`（`none` / `restricted_only` / `team_and_restricted` / `all`）与管理员鉴权；待审提案严格隔离（召回与 `mem://` 零污染）、`private` 记忆豁免审批且私有槽位提案对 `admin` 不可见；对话批抽通过 `S1..SK` 编号映射生成槽位冲突提案不直接覆写；支持审批物化、拒绝、撤单与 CAS 守卫的一键撤回（`retract` 恢复槽位前值）。
- **M3 零代码 LLM Proxy 与多端原生薄壳（`memohub proxy`）**：提供 OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages` 透明代理（默认 `:8767`），支持 SSE 实时分块透传、前置召回注入与后置异步 `retain`、超时/离线 100% Fail-Open、SSRF 上游主机白名单、凭据双向隔离以及多模态/`tools` 原块无损透传；补齐 Claude Code / Cursor / Codex / OpenCode / AgentScope / Agent Plugins 1.0 多端薄壳。
- **M4 64 题 Q1–Q8 评测集与独立 Fixed Judge（`memohub eval --live --judge`）**：默认 64 题中英双语 Q1–Q8 基准集（`evals/q1_q8_benchmark.json`，保留 40 题 `evals/q1_q5_benchmark.json` 向后兼容）；擦除残留校验覆盖全部 9 张表与 Personal `.md` 投影；新增独立第二供应商 Fixed Judge（`MEMOHUB_JUDGE_API_KEY` / `MEMOHUB_JUDGE_BASE_URL` / `MEMOHUB_JUDGE_MODEL`，`temperature=0`，缺配快速失败退出码 `2` 且绝不回退 `MEMOHUB_LLM_*`）。

## 目录结构

```text
memohub/
├── pyproject.toml                   # Python 3.11+ 工程配置（v0.2.0：memohub / memohub-api / memohub-mcp / memohub-proxy）
├── .env.example                     # Personal / Team 双模、云端模型、独立 Judge 与 LLM Proxy 环境变量模板
├── Dockerfile                       # Team/Infra 非 root 容器镜像（Python 3.12 + uv + PYTHONUTF8=1）
├── .dockerignore                    # 排除 .env / data/ / *.db / tests/ / .venv/
├── docker-compose.yml               # Team 单栈编排（pgvector + memohub-api + 可选 mcp/proxy profile，仅命名卷）
├── src/memohub/
│   ├── cli.py                       # 一键运维薄壳 CLI（up / proxy / doctor / openapi / eval）
│   ├── config.py                    # 双模与独立 Judge 配置（MEMOHUB_MODE=personal|team, MEMOHUB_JUDGE_*）
│   ├── models.py                    # 核心领域模型（双时间轴、双层 Profile、四档 ACL、槽位、审批队列、mem:// URI）
│   ├── eval_runner.py               # 64 题双语 Q1–Q8 基准评测执行器（离线 CI / --live / --live --judge + 9 表擦除核验）
│   ├── eval_judge.py                # 独立固定云端 Judge 客户端（temperature=0、缺配快速失败、防自评偏差与密钥脱敏）
│   ├── storage/                     # Repository 抽象 + SQLite(sqlite-vec) / PostgreSQL(pgvector+RLS) + 001–003 迁移
│   ├── core/                        # 写守卫、云端路由、批抽队列、槽位/事件服务、审批与撤回、引擎主干、mem:// & MD 投影
│   ├── api/                         # FastAPI 薄壳入口（/v1/* + /compat/mem0/*，32 路径 / 39 操作 / 10 标签）
│   ├── mcp_server/                  # mcp 2.x 纯 HTTP 薄壳服务（10 个工具：profile/recall/retain/browse/forget/slot/review/reflect）
│   ├── proxy/                       # 零代码 OpenAI/Anthropic 透明 LLM Proxy 薄壳（:8767，SSE 实时透传 + Fail-Open）
│   └── adapters/                    # 零重依赖框架薄壳（AgentScope LongTermMemory 适配器）
├── evals/
│   ├── q1_q8_benchmark.json         # 64 题中英双语 Q1–Q8 评测集（默认：偏好/更新/时序/守卫/ACL/槽位事件/审批撤回/Proxy）
│   └── q1_q5_benchmark.json         # 40 题中英双语 Q1–Q5 评测集（v0.1 向后兼容）
├── docs/
│   ├── openapi.json                 # FastAPI 导出的 OpenAPI 3.1.0 契约快照（v0.2.0）
│   └── reports/
│       ├── v0.2-eval-and-release-report.md     # v0.2.0 评测、云端实机复验与发版报告
│       └── mvp-v0.1-pilot-and-eval-report.md   # MVP v0.1 Pilot 与 Q1–Q5 验收报告
├── packages/agent-plugin/           # Agent Plugins 1.0 便携包（Cursor / Antigravity / Codex / OpenCode / Claude Code）
│   ├── plugin.json
│   ├── mcp.json                     # Personal 模式（stdio）模板
│   ├── mcp.team.json                # Team 模式（streamable-http）模板
│   ├── README.md
│   └── skills/memohub-memory/SKILL.md
└── plugins/
    ├── claude-code/                 # Claude Code 原生 Hook 薄壳插件（SessionStart / UserPromptSubmit / Stop）
    ├── cursor/                      # Cursor 原生 Hook 薄壳插件（sessionStart / beforeSubmitPrompt / stop）
    ├── codex/                       # Codex CLI 原生 notify 薄壳 + config.example.toml MCP 模板
    └── opencode/                    # OpenCode 零依赖原生 ESM 插件（native fetch + AbortSignal.timeout）
```

## 快速启动（v0.2.0）

### 1. 环境配置与依赖同步

```powershell
# 配置云端小模型与商用 Embedding（必选，缺失真实 Key 启动与 --live 评测均快速失败）
Copy-Item .env.example .env

# 安装 Personal + Team + 开发测试依赖
uv sync --extra personal --extra team --extra dev

# Windows 含中文路径终端务必开启 UTF-8
$env:PYTHONUTF8=1

# 运行环境自检（仅输出脱敏状态与布尔就绪标志，含 judge_*_configured，绝不打印明文密钥/DSN 密码）
uv run memohub doctor --json
```

### 2. 一键启动服务（`memohub up`）

```powershell
# Personal 模式（嵌入式 SQLite + sqlite-vec + jieba FTS5 + ./data/markdown_view 投影）
$env:PYTHONUTF8=1; uv run memohub up --mode personal

# Personal 模式同时拉起本地 Streamable HTTP MCP 网关（API :8765 + MCP :8766/mcp）
$env:PYTHONUTF8=1; uv run memohub up --mode personal --with-mcp

# Team / Infra 模式预检或一键启动（连 PostgreSQL + pgvector + FORCE RLS，可加 --docker-up 自动拉起 Postgres）
$env:PYTHONUTF8=1; uv run memohub up --mode team --check-only
$env:PYTHONUTF8=1; uv run memohub up --mode team --docker-up --with-mcp
```

- **独立入口兼容**：仍可直接运行 `uv run memohub-api` 单独启动 FastAPI 服务。
- **Mem0 兼容基址**：将兼容客户端指向 `http://127.0.0.1:8765/compat/mem0`（支持 `/v1/ping`、`/v1/memories`、`/v3/memories/*`，Team 模式支持 `Authorization: Token <MEMOHUB_API_KEY>` 或 `Bearer <MEMOHUB_API_KEY>`）。

### 3. Team / Infra 单栈 Docker Compose 部署

`docker-compose.yml` 编排了 `postgres`（`pgvector/pgvector:pg16`）、`memohub-api`（`MEMOHUB_MODE=team`）、可选 `memohub-mcp`（`profiles: ["mcp"]`）与可选 `memohub-proxy`（`profiles: ["proxy"]`），且严格使用 Docker **named volume**（`memohub_pgdata`）持久化数据，**零宿主机 bind mount**（避免 Windows 中文路径挂载问题）。出于最小暴露面安全基线，Compose 默认将全部宿主机端口绑定到回环地址 `127.0.0.1`（`5432` / `8765` / `8766` / `8767`），并在 `.env` 中强制要求非空 `MEMOHUB_API_KEY`。

```powershell
# 1) 在 .env 中设置 MEMOHUB_LLM_API_KEY / MEMOHUB_EMBEDDING_API_KEY / MEMOHUB_API_KEY（必填）后启动 Team 核心栈
docker compose up -d

# 2) 若需同时启用容器内 Streamable HTTP MCP 网关（默认仅绑定 127.0.0.1:8766）
docker compose --profile mcp up -d

# 3) 若需启用零代码 OpenAI/Anthropic 透明 LLM Proxy（默认仅绑定 127.0.0.1:8767）
docker compose --profile proxy up -d
```

### 4. 独立启动薄壳 MCP Server（`memohub-mcp`）与零代码 LLM Proxy（`memohub proxy`）

```powershell
# Personal 模式 MCP（stdio）
$env:PYTHONUTF8=1; uv run memohub-mcp --transport stdio

# Team / Infra 模式 MCP（Streamable HTTP，端点 http://127.0.0.1:8766/mcp）
$env:PYTHONUTF8=1; uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp

# 零代码透明 LLM Proxy 预检与启动（OpenAI /v1/chat/completions + Anthropic /v1/messages，默认 :8767）
$env:PYTHONUTF8=1; uv run memohub proxy --check-only
$env:PYTHONUTF8=1; uv run memohub proxy --host 127.0.0.1 --port 8767
```

- **Team `streamable-http` 鉴权与部署边界**：`memohub-mcp` 从自身进程环境变量读取 `MEMOHUB_API_KEY`、`MEMOHUB_URL`、`MEMOHUB_TENANT_ID`、`MEMOHUB_USER_ID` 与 `MEMOHUB_SPACE_ID`。当设置 `MEMOHUB_API_KEY` 时，`/mcp` 端点会强制校验入站请求头 `Authorization: Bearer <MEMOHUB_API_KEY>`（与 `packages/agent-plugin/mcp.team.json` 保持一致，未授权请求直接返回 `401`）。若需将 `memohub-mcp` 或 `memohub proxy` 暴露至 `127.0.0.1` 之外，**务必部署在终止 TLS 的反向代理之后**。
- **10 个纯 HTTP 薄壳 MCP 工具**：`memory_profile`、`memory_recall`、`memory_retain`、`memory_browse`、`memory_forget`、`memory_slot_get`、`memory_slot_set`、`memory_review_list`、`memory_review_decide`、`memory_reflect`（默认严格只读、有界 `0..3` 跳下钻综合推理与 `1..M` 整数索引防幻觉引用；完整参数契约见 [packages/agent-plugin/skills/memohub-memory/SKILL.md](packages/agent-plugin/skills/memohub-memory/SKILL.md)）。

### 5. 多 Harness 插件接入

- **Claude Code 原生 Hook（零额外 Tool Call，Fail-Open）**：
  ```bash
  claude --plugin-dir "<path-to-memohub>/plugins/claude-code"
  ```
  详见 [plugins/claude-code/README.md](plugins/claude-code/README.md)。
- **Cursor 原生 Hook（纯标准库，Fail-Open）**：
  挂载 [plugins/cursor/](plugins/cursor/README.md)（`hooks.json` 覆盖 `sessionStart` / `beforeSubmitPrompt` / `stop`，`-X utf8` + 双引号路径）。
- **Codex CLI 原生 Notify + MCP 模板**：
  参考 [plugins/codex/config.example.toml](plugins/codex/config.example.toml) 与 [plugins/codex/README.md](plugins/codex/README.md) 配置 `notify` 回合捕获与 `[mcp_servers.memohub]`。
- **OpenCode 零依赖原生 ESM 插件**：
  导入 [plugins/opencode/index.mjs](plugins/opencode/README.md)（`dependencies: {}`，纯原生 `fetch` + `AbortSignal.timeout`，暴露 `beforePrompt` / `afterTurn` / `experimental.chat.system.transform`）。
- **AgentScope 零强依赖 Python 薄壳**：
  无需安装 `agentscope` 即可使用 `from memohub.adapters import MemoHubAgentScopeMemory`（`src/memohub/adapters/agentscope.py`，支持异步 `record_to_memory` / `retrieve_from_memory` / `record` / `retrieve` / `get_profile` 与同步 `record_sync` / `retrieve_sync`，默认 `fail_open=True`）。
- **便携 Agent Plugins 1.0（Cursor / Antigravity / Codex / OpenCode / Claude Code）**：
  挂载 [packages/agent-plugin/](packages/agent-plugin/README.md)（含 `mcp.json` / `mcp.team.json` 与 `skills/memohub-memory/SKILL.md`）。若在外部配置中引用本地目录，请始终对路径加双引号并设置 `PYTHONUTF8=1`。

### 6. OpenAPI 契约、64 题 Q1–Q8 基准评测、独立 Fixed Judge 与验收报告

- **OpenAPI 3.1 规范**：启动服务后可访问 `http://127.0.0.1:8765/docs`（Swagger UI）与 `/openapi.json`；仓库已内置校验同步快照 [docs/openapi.json](docs/openapi.json)（`v0.2.0`，32 路径 / 39 操作 / 10 标签），可通过 CLI 重新导出：
  ```powershell
  $env:PYTHONUTF8=1; uv run memohub openapi --output docs/openapi.json
  ```
- **64 题双语 Q1–Q8 基准评测（默认）与 40 题 Q1–Q5 兼容验证**：
  ```powershell
  # 默认 64 题 Q1–Q8 离线确定性回归评测（evals/q1_q8_benchmark.json，含 9 表 + .md 擦除核验）
  $env:PYTHONUTF8=1; uv run memohub eval
  $env:PYTHONUTF8=1; uv run memohub eval --json

  # 40 题 Q1–Q5 向后兼容评测（evals/q1_q5_benchmark.json）
  $env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json

  # 真机云端模型端到端评测（需在 .env 配置真实 LLM 与 Embedding Key）
  $env:PYTHONUTF8=1; $env:MEMOHUB_RUN_LIVE="1"; uv run memohub eval --live

  # 独立固定云端 Judge 语义评分模式（必须额外在 .env 配置独立第二供应商 MEMOHUB_JUDGE_API_KEY / MEMOHUB_JUDGE_BASE_URL / MEMOHUB_JUDGE_MODEL，缺配快速失败退出码 2，绝不回退主 LLM）
  $env:PYTHONUTF8=1; $env:MEMOHUB_RUN_LIVE="1"; uv run memohub eval --live --judge --json
  ```
- **验收与发版报告**：
  - v0.2.0 全量实测、64 题 Q1–Q8、独立 Fixed Judge、云端 PG 16 / `pgvector 0.8.7` / `FORCE RLS` 与 Docker 实机复验见 [docs/reports/v0.2-eval-and-release-report.md](docs/reports/v0.2-eval-and-release-report.md)。
  - MVP v0.1 基线与 Pilot 压测报告见 [docs/reports/mvp-v0.1-pilot-and-eval-report.md](docs/reports/mvp-v0.1-pilot-and-eval-report.md)。

### 7. 测试与代码检查

```powershell
# 全量单测与端到端门禁（0 warnings）
$env:PYTHONUTF8=1; uv run pytest -v -W error

# 全仓库 Lint 检查（含 Claude Code / Cursor / Codex Hook 脚本）
$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 可选：真机 PostgreSQL+pgvector+FORCE RLS 契约套件（启动 docker compose postgres 后执行）
$env:PYTHONUTF8=1; $env:MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub"; uv run pytest -m postgres -v -W error

# 可选：真机云端 LLM/Embedding 探活测试
$env:PYTHONUTF8=1; $env:MEMOHUB_RUN_LIVE="1"; uv run pytest -m live -v -W error
```

### 8. 安全联调与凭据管理（零明文 / 免反复轮换）

为避免 API Key 或服务器密码进入聊天上下文、日志或 Git 历史，推荐按以下三项约定配合开发与 CI：

1. **API Key 仅保存在本机 `.env`**：参考 `.env.example` 在本地编辑已被 `.gitignore` 忽略的 `.env`（主 LLM/Embedding 与独立 `MEMOHUB_JUDGE_*` 均置于 `.env`），使用 `uv run memohub doctor --json` 验证就绪（仅返回布尔值与脱敏 DSN，不输出明文）。
2. **云服务器使用专用 SSH 公钥 + `~/.ssh/config` 别名**：为 MemoHub 单独生成密钥并配置主机别名（开启 `IdentitiesOnly yes`），远程验证或数据库隧道统一通过 `ssh -o BatchMode=yes memohub-cloud` / `ssh -L 5432:127.0.0.1:5432 memohub-cloud` 执行，全程不传递密码：
   ```sshconfig
   Host memohub-cloud
     HostName <your-server-host>
     User ubuntu
     IdentityFile ~/.ssh/id_ed25519_memohub
     IdentitiesOnly yes
   ```
3. **CI/CD 凭据使用 GitHub Repository Secrets**：在仓库 `Settings → Secrets and variables → Actions` 配置机密并在 `.github/workflows/ci.yml` 中引用，绝不写入仓库文件或 PR 说明。
