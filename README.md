# MemoHub — 统一可治理记忆中台（v1.0.0）

[![Release](https://img.shields.io/badge/release-v1.0.0-14b8a6?style=flat-square)](https://github.com/Frank-zhu2000/memohub/releases/tag/v1.0.0)
[![License](https://img.shields.io/badge/license-Apache--2.0-2563eb?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square)](pyproject.toml)
[![Eval Q1–Q16](https://img.shields.io/badge/eval_Q1--Q16-128%2F128_PASS-10b981?style=flat-square)](docs/reports/v1.0-eval-and-release-report.md)
[![OpenSpec](https://img.shields.io/badge/OpenSpec-18%2F18_strict-0f766e?style=flat-square)](openspec/specs/)
[![Showcase](https://img.shields.io/badge/Showcase_%26_Interactive_Arch-GitHub_Pages-0ea5e9?style=flat-square)](https://frank-zhu2000.github.io/memohub/)

> 同核双模（Personal 嵌入式 SQLite ↔ Team/Infra PostgreSQL 单栈）·「1 厚内核 + 4 薄壳（含 `/console` 零构建 Web 治理控制台）」互补接入 · DB 唯一真相源 + `mem://` 可读投影 · Redis 热缓存/分布式锁 + KMS 信封加密与 S3/MinIO 密文冷归档 · 可验证被遗忘权与 `HMAC-SHA256` `DeletionCertificate` · 四维实时租户配额与五类成本台账 + `/metrics` + 零外部 subchart Helm Chart · 128 题 `Q1–Q16` 与独立 Fixed Judge 评测。
>
> **在线展示页与交互架构图**：[MemoHub 官网展示页](https://frank-zhu2000.github.io/memohub/) · [系统全景交互架构图](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html) · [核心记忆与治理数据流图](https://frank-zhu2000.github.io/memohub/diagrams/memohub-dataflow.html)
>
> **完整规范与交付文档**：[OpenAPI 3.1 规范](docs/openapi.json) · [v1.0.0 评测与发版报告](docs/reports/v1.0-eval-and-release-report.md) · [v0.3.0 评测与发版报告](docs/reports/v0.3-eval-and-release-report.md) · [v0.2.0 评测与发版报告](docs/reports/v0.2-eval-and-release-report.md) · [MVP v0.1 Pilot 与评测报告](docs/reports/mvp-v0.1-pilot-and-eval-report.md)

## 系统架构全景（Archify 源码实证）

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-architecture-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-architecture-light.svg">
      <img alt="MemoHub v1.0.0 系统全景架构图" src="site/assets/memohub-architecture-light.svg" width="100%">
    </picture>
  </a>
</p>

<details>
<summary>展开查看：核心写入、混合检索、冷归档与被遗忘权（RTBF）治理数据流图</summary>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-dataflow.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-dataflow-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-dataflow-light.svg">
      <img alt="MemoHub v1.0.0 核心记忆流转与可验证治理链路" src="site/assets/memohub-dataflow-light.svg" width="100%">
    </picture>
  </a>
</p>

</details>

## v1.0.0 企业级能力总览（M1 – M4）

- **v1.0-M1 同核可插拔 Redis 热缓存/分布式锁 + KMS 信封加密与 S3/MinIO/COS 密文冷归档**：
  - 通过 `MEMOHUB_ENABLE_REDIS` 启用 Redis 热缓存（带 `caller_scope` 严格隔离与写后失效）与主体级分布式锁（Personal 模式默认进程内零外置依赖，开启但缺配 `MEMOHUB_REDIS_URL` 时快速失败抛 `ConfigurationError`）；
  - 引入 `KmsProvider` 信封加密主体密钥底座（`subject_keys`，内置 `LocalMasterKeyProvider` + 可插拔 HTTP Cloud KMS）与 `MEMOHUB_ENABLE_ARCHIVE` 驱动的 S3/MinIO/COS 兼容对象存储 `AES-256-GCM` 密文冷归档及 L2 溯源 / `refs/*.md` 透明解密回填（`POST /v1/spaces/{space_id}/archive`、纯 HTTP `memohub archive` CLI，DB 保持唯一真相源，缺配抛 `ConfigurationError`）；
  - 扩展 `docker-compose.yml` `enterprise` profile（内置 Redis 7 + MinIO 命名卷编排，零宿主机 bind mount）。
- **v1.0-M2 可验证被遗忘权（RTBF）、Crypto-Shredding 与防篡改签名删除证书**：
  - `POST /v1/subjects/{subject_id}/erasure` 支持 `dry_run=true` 零副作用影响预演与 `dry_run=false` 全链路擦除（DB 全表 + Redis 热键 + S3 密文对象 + Personal `.md` + 主体 `DEK` 密文覆写归零销毁 Crypto-Shredding）；
  - 内置独立零残留回扫校验器（`total_residue == 0`）并签发 `HMAC-SHA256` 防篡改 `DeletionCertificate`（`erasure_requests` 审计表仅记录 `subject_id_hash`，零明文主体 PII 残留）；
  - 提供 `GET /v1/erasure-requests`、`GET /v1/erasure-requests/{request_id}` 与 `POST /v1/erasure-requests/{request_id}:verify` 验签端点，并新增第 11 个纯 HTTP 薄壳 MCP 工具 `memory_erasure_certificate`。
- **v1.0-M3 四维实时租户配额、五类模型成本台账、受鉴权 `/metrics` 与生产级 Helm Chart**：
  - 租户配额治理（`tenant_quotas`：`max_qps`、`monthly_token_budget`、`max_active_memories`、`max_storage_bytes` 四维实时硬拦截返回 HTTP `429` + `Retry-After`，通过 `GET/PUT /v1/tenants/{tenant_id}/quotas` 管理）；
  - 五类模型操作细粒度 Token/USD 成本台账（`usage_ledger`：`extract` / `consolidate` / `reflect` / `embed` / `rerank`，经 `GET /v1/tenants/{tenant_id}/usage` 按操作/模型/空间/UTC 日多维汇总，严格限制租户 `admin` 可读写）；
  - 提供受鉴权保护的零依赖零 PII Prometheus `GET /metrics` 端点，以及零外部 subchart 依赖的生产级 `charts/memohub/` Helm Chart（覆盖 16 张双模对称业务表与 PG `FORCE RLS`，63 个对称 `StorageRepository` 方法与 `001–007` 迁移）。
- **v1.0-M4 FastAPI `/console` 零构建第 4 薄壳 Web 治理控制台与 128 题 `Q1–Q16` 企业基准**：
  - FastAPI `/console` 原生托管零 Node/Vite 构建依赖、零外网 CDN、严格 CSP/XSS 防护、深浅主题与 `?embed=1` 宿主嵌入模式的轻量 Web 治理控制台，覆盖 6 大治理面板（空间/检索与 Reflect、审批队列、槽位与四档 ACL、实体轻图与 Mermaid、被遗忘权 `dry_run` 与删除证书核验、租户配额与成本看板），100% 纯 `/v1/*` REST 调用并纳入薄壳 AST 门禁；
  - 默认评测升级为 128 题中英双语企业基准 `evals/q1_q16_benchmark.json`（`Q1–Q16` 覆盖冷归档回填、RTBF 签名证书、四维配额成本与分布式缓存锁，100% 保留 96/64/40 题向后兼容），全栈验收沉淀于 [docs/reports/v1.0-eval-and-release-report.md](docs/reports/v1.0-eval-and-release-report.md)。

### v0.1 – v0.3 已交付核心能力底座

- **核心底座（v0.1）**：SQLite（`sqlite-vec` + `jieba` FTS5 + 本地 `.md` 投影）与 PostgreSQL（`pgvector` + `to_tsvector('simple', fts_tokens)` + `FORCE ROW LEVEL SECURITY`）双模同构；`WriteGuard` 密钥/中文 PII 脱敏与 Prompt Injection 拦截；DB-backed 批抽队列与双时间轴 `as_of` 回放；四档 ACL SQL 下推（`private` / `agent` / `team` / `restricted`）；`/compat/mem0/*` 兼容路由与 Subject 级联擦除。
- **结构化治理与多端接入（v0.2.0）**：
  - **结构化槽位与签名业务事件（`memory_slot` + `/events`）**：带点号键名（如 `account.tier`）的双时间轴槽位 CRUD、CAS 乐观锁版本控制（过期版本返回 `409`）、四档槽位 ACL（`admin` 亦不可读他人 `private` 槽位）、预算受限时最高优先级槽位召回，以及 `HMAC-SHA256` 签名验签与 `external_ref` 幂等的业务事件适配器（`order` / `ticket` / `github_ci` / `generic`）。
  - **团队审批流与一键撤回（`review_queue`）**：空间级 `review_policy`（`none` / `restricted_only` / `team_and_restricted` / `all`）与管理员鉴权、待审提案零索引污染隔离、`private` 豁免审批与私有槽位对 `admin` 隐藏、`S1..SK` 槽位冲突提案、审批物化/拒绝/撤单与 CAS 守卫的一键撤回（`retract`）。
  - **零代码 LLM Proxy 与多端原生薄壳（`memohub proxy`）**：OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages` 透明代理（默认 `:8767`，SSE 实时分块透传、100% Fail-Open、SSRF 白名单、凭据双向隔离与多模态/`tools` 无损透传），配套 Claude Code / Cursor / Codex / OpenCode / AgentScope / Agent Plugins 1.0 多端薄壳。
  - **独立 Fixed Judge（`memohub eval --live --judge`）**：独立第二供应商 `MEMOHUB_JUDGE_API_KEY` / `MEMOHUB_JUDGE_BASE_URL` / `MEMOHUB_JUDGE_MODEL`（`temperature=0`，缺配快速失败退出码 `2` 且绝不回退 `MEMOHUB_LLM_*`），同时保留 64 题 `evals/q1_q8_benchmark.json` 与 40 题 `evals/q1_q5_benchmark.json` 向后兼容。
- **认知深化与记忆组织（v0.3.0）**：
  - **关系型 1–2 跳实体/因果轻图与可选云端 Rerank（`entities` & `memory_links` + `RerankClient`）**：零外部图库实现同可见性桶实体/关系存储、SQL ACL 与 `as_of` 下推的 1–2 跳召回扩展及 `GET /v1/spaces/{space_id}/graph` 查询；可选商用云端 Rerank（`MEMOHUB_ENABLE_RERANK=true` 时缺配快速失败，超时平滑降级）。
  - **同可见性桶异步归纳与夜间 Dream 整理（`L2_observation` + `DreamWorker`）**：L1 冗余去重合并、`decay_weight` 刷新与 `consolidation_fingerprint` 幂等 `L2_observation` 归纳（支持 `POST /v1/spaces/{space_id}/dream`、纯 HTTP `memohub dream` CLI 与 `MEMOHUB_DREAM_INTERVAL_S` 周期调度），PG 层 `pg_advisory_xact_lock` + `FOR SHARE` 并发屏障。
  - **有界 Reflect 逐层下钻问答与 `memory_reflect`（`/reflect`）**：默认严格只读、`<=3` 跳渐进下钻、`1..M` 整数索引防幻觉引用、全证据防隐私洗白守卫与 `review_policy` 审批联动。
  - **超长工具日志符号化卸载与 Mermaid 轻图视图（`refs/` + `graph.md`）**：`kind="tool_log"` 或正文超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时脱敏落 DB 并挂载 `mem://.../refs/{source_id}.md`；支持 `GET /v1/spaces/{space_id}/graph?format=mermaid` 与 `mem://.../graph.md`，兼容 96 题 `evals/q1_q12_benchmark.json`。

## 目录结构

```text
memohub/
├── pyproject.toml                   # Python 3.11+ 工程配置（v1.0.0：memohub / memohub-api / memohub-mcp / memohub-proxy）
├── .env.example                     # Personal / Team / Enterprise 双模、云端模型、Redis、KMS、S3 归档、RTBF 证书与定价模板
├── Dockerfile                       # Team/Infra 非 root 容器镜像（Python 3.12 + uv + PYTHONUTF8=1）
├── .dockerignore                    # 排除 .env / data/ / *.db / tests/ / .venv/
├── docker-compose.yml               # Team + Enterprise 单栈编排（pgvector + api + 可选 mcp/proxy/enterprise[redis+minio] profile）
├── charts/memohub/                  # 零外部 subchart 生产级 Helm Chart（v1.0.0：API/HPA/PDB/MCP/Proxy/PG/Redis/Ingress/NetPol/ServiceMonitor）
├── src/memohub/
│   ├── cli.py                       # 一键运维薄壳 CLI（up / proxy / dream / archive / doctor / openapi / eval）
│   ├── config.py                    # 双模、Rerank、Dream、卸载阈值、Redis、KMS、S3 归档、RTBF 证书与定价配置
│   ├── models.py                    # 核心领域模型（双时间轴、ACL、槽位、审批、轻图、Dream、Reflect、归档、RTBF 证书、配额与台账）
│   ├── eval_runner.py               # 128 题双语 Q1–Q16 企业评测执行器（离线 CI / --live / --live --judge，兼容 96/64/40）
│   ├── eval_judge.py                # 独立固定云端 Judge 客户端（temperature=0、缺配快速失败、防自评偏差与密钥脱敏）
│   ├── storage/                     # 63 方法 Repository 抽象 + SQLite(sqlite-vec) / PostgreSQL(pgvector + 16 表 FORCE RLS) + 001–007 迁移
│   ├── core/                        # 写守卫、云端路由、批抽、Dream、槽位/事件、审批撤回、Redis 缓存锁、KMS+S3 归档、RTBF 证书、配额台账、引擎主干
│   ├── api/                         # FastAPI 薄壳入口（/v1/* + /compat/mem0/* + /health + /metrics，42 路径 / 51 操作 / 13 标签）
│   ├── console/                     # 第 4 薄壳：FastAPI `/console` 零构建轻量 Web 治理控制台（6 大面板 + ?embed=1 + 零 CDN）
│   ├── mcp_server/                  # mcp 2.x 纯 HTTP 薄壳服务（11 个工具，含 memory_reflect 与 memory_erasure_certificate）
│   ├── proxy/                       # 零代码 OpenAI/Anthropic 透明 LLM Proxy 薄壳（:8767，SSE 实时透传 + Fail-Open）
│   └── adapters/                    # 零重依赖框架薄壳（AgentScope LongTermMemory 适配器）
├── evals/
│   ├── q1_q16_benchmark.json        # 128 题中英双语 Q1–Q16 企业评测集（默认：+冷归档回填、RTBF 证书、四维配额成本、分布式缓存锁）
│   ├── q1_q12_benchmark.json        # 96 题中英双语 Q1–Q12 评测集（v0.3 向后兼容）
│   ├── q1_q8_benchmark.json         # 64 题中英双语 Q1–Q8 评测集（v0.2 向后兼容）
│   └── q1_q5_benchmark.json         # 40 题中英双语 Q1–Q5 评测集（v0.1 向后兼容）
├── docs/
│   ├── openapi.json                 # FastAPI 导出的 OpenAPI 3.1.0 契约快照（v1.0.0，42 路径 / 51 操作 / 13 标签）
│   └── reports/
│       ├── v1.0-eval-and-release-report.md     # v1.0.0 评测、云端全栈复验与发版报告
│       ├── v0.3-eval-and-release-report.md     # v0.3.0 评测、云端实机复验与发版报告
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

## 快速启动（v1.0.0）

### 1. 环境配置与依赖同步

```powershell
# 配置云端小模型与商用 Embedding（必选，缺失真实 Key 启动与 --live 评测均快速失败）
Copy-Item .env.example .env

# 安装 Personal + Team + 开发测试依赖
uv sync --extra personal --extra team --extra dev

# Windows 含中文路径终端务必开启 UTF-8
$env:PYTHONUTF8=1

# 运行环境自检（仅输出脱敏状态、阈值与布尔就绪标志，含 redis/kms/archive/erasure_cert/rerank/judge，绝不打印明文密钥）
uv run memohub doctor --json
```

### 2. 一键启动服务（`memohub up`）、Web 治理台（`/console`）、Dream 与冷归档

```powershell
# Personal 模式（嵌入式 SQLite + sqlite-vec + jieba FTS5 + ./data/markdown_view 含 observations/ 与 refs/ 投影）
$env:PYTHONUTF8=1; uv run memohub up --mode personal

# Personal 模式同时拉起本地 Streamable HTTP MCP 网关（API :8765 + MCP :8766/mcp）
$env:PYTHONUTF8=1; uv run memohub up --mode personal --with-mcp

# Team / Infra 模式预检或一键启动（连 PostgreSQL + pgvector + 16 表 FORCE RLS，可加 --docker-up 自动拉起 Postgres）
$env:PYTHONUTF8=1; uv run memohub up --mode team --check-only
$env:PYTHONUTF8=1; uv run memohub up --mode team --docker-up --with-mcp

# 手动触发单次同可见性桶 Dream 归纳（纯 HTTP 薄壳调用 POST /v1/spaces/{space_id}/dream）
$env:PYTHONUTF8=1; uv run memohub dream --space-id personal:owner --json

# 手动触发 S3/MinIO AES-256-GCM 密文冷归档（纯 HTTP 薄壳调用 POST /v1/spaces/{space_id}/archive）
$env:PYTHONUTF8=1; uv run memohub archive --space-id personal:owner --older-than-days 30 --json
```

- **原生零构建 Web 治理控制台（`/console`）**：服务启动后可直接打开 `http://127.0.0.1:8765/console`（或宿主 iframe 嵌入模式 `http://127.0.0.1:8765/console?embed=1&theme=dark`），零 Node/Vite 构建、零外网 CDN，通过浏览器 `fetch` 纯调用 `/v1/*` 与 `/metrics` 完成空间检索/Reflect、审批队列、槽位/ACL、实体轻图、被遗忘权 `dry_run` 与删除证书核验及租户配额/成本治理（Bearer Token 仅存于 `sessionStorage`）。
- **独立入口兼容**：仍可直接运行 `uv run memohub-api` 单独启动 FastAPI 服务。
- **轻图 Mermaid 与符号化工具日志引用**：
  - `GET /v1/spaces/{space_id}/graph?format=mermaid`（默认 `format=json`）与 `mem://.../graph.md` 输出严格转义且受四档 SQL ACL/`as_of` 隔离的 Mermaid `flowchart LR` 视图；
  - `retain(kind="tool_log")` 或正文超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时自动脱敏落 DB 并跳过 LLM 抽取，通过 `mem://.../refs/{source_id}.md`（L0/L1 紧凑索引，L2 经 SQL 源 ACL 回溯 DB 原文或在冷归档后透明解密回填）渐进下钻。
- **Mem0 兼容基址**：将兼容客户端指向 `http://127.0.0.1:8765/compat/mem0`（支持 `/v1/ping`、`/v1/memories`、`/v3/memories/*`，Team 模式支持 `Authorization: Token <MEMOHUB_API_KEY>` 或 `Bearer <MEMOHUB_API_KEY>`）。

### 3. Team / Enterprise 单栈 Docker Compose 与 Kubernetes Helm Chart 部署

`docker-compose.yml` 编排了 `postgres`（`pgvector/pgvector:pg16`）、`memohub-api`（`MEMOHUB_MODE=team`）、可选 `memohub-mcp`（`profiles: ["mcp"]`）、可选 `memohub-proxy`（`profiles: ["proxy"]`）以及可选 `enterprise` profile（`redis:7-alpine` + `minio/minio`），且严格使用 Docker **named volume**（`memohub_pgdata` / `memohub_redisdata` / `memohub_miniodata`），**零宿主机 bind mount**（避免 Windows 中文路径挂载问题）。出于最小暴露面安全基线，Compose 默认将全部宿主机端口绑定到回环地址 `127.0.0.1`（`5432` / `8765` / `8766` / `8767` / `6379` / `9000` / `9001`），并在 `.env` 中强制要求非空 `MEMOHUB_API_KEY`。

```powershell
# 1) 在 .env 中设置 MEMOHUB_LLM_API_KEY / MEMOHUB_EMBEDDING_API_KEY / MEMOHUB_API_KEY（必填）后启动 Team 核心栈
docker compose up -d

# 2) 启用企业级热缓存（Redis 7）与冷归档对象存储（MinIO）profile
docker compose --profile enterprise up -d

# 3) 若需同时启用容器内 Streamable HTTP MCP 网关或零代码透明 LLM Proxy
docker compose --profile mcp --profile proxy up -d

# 4) Kubernetes 生产部署：零外部 subchart 依赖的 charts/memohub/ Helm Chart 校验与渲染
helm lint --strict charts/memohub
helm template memohub charts/memohub --set secrets.existingSecret=corp-memohub-secret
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
- **11 个纯 HTTP 薄壳 MCP 工具**：`memory_profile`、`memory_recall`、`memory_retain`、`memory_browse`、`memory_forget`、`memory_slot_get`、`memory_slot_set`、`memory_review_list`、`memory_review_decide`、`memory_reflect`、`memory_erasure_certificate`（查询/核验被遗忘权 `DeletionCertificate`；完整参数契约见 [packages/agent-plugin/skills/memohub-memory/SKILL.md](packages/agent-plugin/skills/memohub-memory/SKILL.md)）。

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

### 6. OpenAPI 契约、128 题 Q1–Q16 企业基准评测、独立 Fixed Judge 与验收报告

- **OpenAPI 3.1 规范**：启动服务后可访问 `http://127.0.0.1:8765/docs`（Swagger UI）与 `/openapi.json`；仓库已内置校验同步快照 [docs/openapi.json](docs/openapi.json)（`v1.0.0`，42 路径 / 51 操作 / 13 标签，`/console` 路由按设计隐藏于 Schema 外），可通过 CLI 重新导出：
  ```powershell
  $env:PYTHONUTF8=1; uv run memohub openapi --output docs/openapi.json
  ```
- **128 题双语 Q1–Q16 企业评测（默认）与 96 / 64 / 40 题向后兼容验证**：
  ```powershell
  # 默认 128 题 Q1–Q16 离线确定性企业回归评测（evals/q1_q16_benchmark.json，含冷归档/RTBF 证书/四维配额/分布式缓存锁）
  $env:PYTHONUTF8=1; uv run memohub eval
  $env:PYTHONUTF8=1; uv run memohub eval --json

  # 96 题 Q1–Q12 向后兼容评测（evals/q1_q12_benchmark.json）
  $env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q12_benchmark.json --json

  # 64 题 Q1–Q8 向后兼容评测（evals/q1_q8_benchmark.json）
  $env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q8_benchmark.json --json

  # 40 题 Q1–Q5 向后兼容评测（evals/q1_q5_benchmark.json）
  $env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json

  # 真机云端模型端到端评测（需在 .env 配置真实 LLM 与 Embedding Key）
  $env:PYTHONUTF8=1; $env:MEMOHUB_RUN_LIVE="1"; uv run memohub eval --live

  # 独立固定云端 Judge 语义评分模式（必须额外在 .env 配置独立第二供应商 MEMOHUB_JUDGE_API_KEY / MEMOHUB_JUDGE_BASE_URL / MEMOHUB_JUDGE_MODEL，缺配快速失败退出码 2，绝不回退主 LLM）
  $env:PYTHONUTF8=1; $env:MEMOHUB_RUN_LIVE="1"; uv run memohub eval --live --judge --json
  ```
- **验收与发版报告**：
  - v1.0.0 全量实测、128 题 `Q1–Q16` 企业评测、Helm Chart 校验与云端全栈（PG 16 `FORCE RLS` + Redis 7 + MinIO + `/console` + Team Docker）实机复验见 [docs/reports/v1.0-eval-and-release-report.md](docs/reports/v1.0-eval-and-release-report.md)。
  - v0.3.0 全量实测、96 题 Q1–Q12、11 表擦除与云端 PG `16.16` / `pgvector 0.8.7` / `FORCE RLS` & Docker 实机复验见 [docs/reports/v0.3-eval-and-release-report.md](docs/reports/v0.3-eval-and-release-report.md)。
  - v0.2.0 全量实测、64 题 Q1–Q8、独立 Fixed Judge 与云端实机复验见 [docs/reports/v0.2-eval-and-release-report.md](docs/reports/v0.2-eval-and-release-report.md)。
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

1. **API Key 仅保存在本机 `.env`**：参考 `.env.example` 在本地编辑已被 `.gitignore` 忽略的 `.env`（主 LLM/Embedding、可选 `MEMOHUB_RERANK_*`、独立 `MEMOHUB_JUDGE_*` 及企业级 Redis/KMS/S3/RTBF 签名密钥均置于 `.env`），使用 `uv run memohub doctor --json` 验证就绪（仅返回布尔值与脱敏 DSN，不输出明文）。
2. **云服务器使用专用 SSH 公钥 + `~/.ssh/config` 别名**：为 MemoHub 单独生成密钥并配置主机别名（开启 `IdentitiesOnly yes`），远程验证或数据库隧道统一通过 `ssh -o BatchMode=yes memohub-cloud` / `ssh -L 5432:127.0.0.1:5432 memohub-cloud` 执行，全程不传递密码：
   ```sshconfig
   Host memohub-cloud
     HostName <your-server-host>
     User ubuntu
     IdentityFile ~/.ssh/id_ed25519_memohub
     IdentitiesOnly yes
   ```
3. **CI/CD 凭据使用 GitHub Repository Secrets**：在仓库 `Settings → Secrets and variables → Actions` 配置机密并在 `.github/workflows/ci.yml` 中引用，绝不写入仓库文件或 PR 说明。
