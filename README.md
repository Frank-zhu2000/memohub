<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/hero-cn-dark.svg">
      <img src="./docs/images/readme/hero-cn-light.svg" alt="MemoHub：让每个 AI Agent 拥有可治理的记忆。同核双模企业级开源记忆中台。" width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/"><img alt="在线展示页" src="https://img.shields.io/badge/展示页-Interactive_Showcase-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/releases/tag/v1.1.0"><img alt="版本" src="https://img.shields.io/badge/release-v1.1.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./LICENSE"><img alt="许可证" src="https://img.shields.io/badge/license-Apache_2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./pyproject.toml"><img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-b8863b?style=flat-square&labelColor=101f38&logo=python&logoColor=white"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/Frank-zhu2000/memohub?style=flat-square&labelColor=101f38&color=b8863b"></a>
  <br/>
  <a href="./docs/reports/v1.1-eval-and-release-report.md"><img alt="Q1-Q20 评测" src="https://img.shields.io/badge/Eval_Q1--Q20-160%2F160_PASS-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/reports/v1.1-eval-and-release-report.md"><img alt="零越权零残留" src="https://img.shields.io/badge/ACL_Leak_%2F_Residue-0_%2F_0-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/openapi.json"><img alt="OpenAPI 3.1" src="https://img.shields.io/badge/OpenAPI_3.1-74_ops-3b6ea5?style=flat-square&labelColor=101f38"></a>
  <a href="./openspec/specs/"><img alt="OpenSpec" src="https://img.shields.io/badge/OpenSpec-22%2F22_strict-3b6ea5?style=flat-square&labelColor=101f38"></a>
</p>

<p align="center">
  <b>简体中文</b> · <a href="./README_EN.md">English</a>
</p>

<p align="center">
  <a href="#项目概览">项目概览</a> ·
  <a href="#从这里开始">从这里开始</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#实景导览">实景导览</a> ·
  <a href="#架构与选型对比">架构与对比</a> ·
  <a href="#多端生态接入">多端生态</a> ·
  <a href="#基准评测与验收">评测验证</a> ·
  <a href="#安全与参与贡献">安全与贡献</a>
</p>

---

## 项目概览

**MemoHub** 是一款面向 **个人日常 × 团队协作 × 企业 Agent Infra** 的轻量化、可治理开源记忆中台。

多数 AI 记忆方案只解决了“存进去、搜出来”，但在真实团队与企业落地时会立刻撞上四堵墙：**个人与集群两套架构割裂、跨用户/跨租户权限越权、历史事实冲突无法回放、以及删不干净也无法证明的 GDPR 合规风险**。MemoHub 用纯 Python 净室自研（零 Neo4j / 零重型前端构建依赖），以 **「同核双模」+「1 厚内核 + 4 薄壳」+「DB 唯一真相源」** 一次解决全部治理难题：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/capabilities-cn-dark.svg">
  <img src="./docs/images/readme/capabilities-cn-light.svg" alt="MemoHub 三大核心支柱：01 同核双模与认知召回；02 零越权隔离与合规证明；03 1 厚内核 + 4 薄壳多端接入。" width="100%">
</picture>

| 实测门禁指标（`v1.1.0`） | 实测结果 | 工程保障机制 |
| :--- | :--- | :--- |
| **企业基准回归（Q1–Q20）** | **`160 / 160 (100.0%)`** | 同步兼容 128 / 96 / 64 / 40 题四套历史基准 + `--diagnose` 四桶归因 + MIT MemoryBench |
| **跨租户 / 四档 ACL 泄露** | **严格 `0`** | SQL `WHERE` 强制下推四档可见性 + PostgreSQL 16 全部 22 张表 `FORCE RLS` |
| **被遗忘权擦除残留** | **严格 `0`** | 22 张 DB 表 + Redis 热键 + S3 密文与签名证书归档 + 本地 `.md` + DEK 毁钥回扫 |
| **召回延迟与测试门禁** | **画像 P95 `0.59 ms` · 召回 P95 `3.51 ms`** | 全仓自动化单测/契约/薄壳 AST 门禁 0 warnings + 云端 PG16/Redis7/MinIO 全栈实测 |

---

## 从这里开始

| 你想做什么 | 直接前往 |
| :--- | :--- |
| 让你的 Coding Agent（Claude Code / Cursor / Codex）自动安装配置 | [一句话 Agent 安装](#让你的-agent-自动安装) · [`INSTALL.md`](./INSTALL.md) |
| 3 分钟在笔记本跑起 Personal 单机版（SQLite 零外置依赖） | [快速开始](#快速开始) |
| 浏览线上交互展示页与可缩放系统架构图 | [MemoHub 在线展示页](https://frank-zhu2000.github.io/memohub/) · [全景交互架构图](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html) |
| 先看原生零构建 `/console` Web 治理台长什么样 | [实景导览](#实景导览) |
| 接入 Claude Code / Cursor / Codex / OpenCode / MCP / LLM Proxy | [多端生态接入](#多端生态接入) |
| 部署 Team / Enterprise 集群（PG16 + Redis 7 + MinIO / Helm） | [Docker Compose 与 Helm 部署](#其他部署方式) |
| 评估 MemoHub 与 Mem0 / 纯 RAG / 图库方案的差异与评测报告 | [方案选型对比](#方案选型对比) · [v1.1 验收报告](./docs/reports/v1.1-eval-and-release-report.md) · [v1.0 验收报告](./docs/reports/v1.0-eval-and-release-report.md) |

---

## 快速开始

### 让你的 Agent 自动安装

如果你正在使用 **Claude Code、Cursor、Codex、OpenCode、Antigravity 或 Windsurf**，直接把下面这句话发给你的 Coding Agent（内置零明文密钥约束，绝不会索要你在对话中粘贴 API Key）：

```text
请帮我检查或克隆 https://github.com/Frank-zhu2000/memohub，严格按照仓库根目录的 INSTALL.md 引导我完成本地安装、环境自检与接入验证。注意：绝不要在对话中索要或打印我的明文 API Key，让我自己在本地编辑 .env，并用 `uv run memohub doctor --json` 和 `uv run memohub eval --json` 验证就绪。
```

### 选择适合你的部署模式

<table>
  <tr>
    <td width="33%" valign="top">
      <sub>PERSONAL · 个人单机</sub><br/>
      <b>零外置依赖单进程</b><br/>
      嵌入式 SQLite + <code>sqlite-vec</code> + <code>jieba</code> FTS5 + 本地透明 <code>.md</code> 投影，开箱挂载 Claude Code / Cursor / MCP。<br/><br/>
      <a href="#personal-模式3-分钟启动">立即启动 ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>TEAM &amp; ENTERPRISE · 单栈编排</sub><br/>
      <b>Docker Compose 企业全栈</b><br/>
      一键拉起 PostgreSQL 16（16 表 <code>FORCE RLS</code>）、Redis 7、MinIO 密文冷归档、MCP 网关与零代码 LLM Proxy。<br/><br/>
      <a href="#其他部署方式">查看 Compose 命令 ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>KUBERNETES · 生产集群</sub><br/>
      <b>零 Subchart 生产级 Helm</b><br/>
      内置 HPA / PDB / NetworkPolicy / ServiceMonitor / Ingress，默认对接外置托管 Secret，非 root 运行。<br/><br/>
      <a href="#其他部署方式">查看 Helm 命令 ↓</a>
    </td>
  </tr>
</table>

### Personal 模式（3 分钟启动）

前置依赖：**Python 3.11+**、[`uv`](https://docs.astral.sh/uv/)，以及任意 OpenAI 兼容云端小模型与商用 Embedding 接口（如 DeepSeek / Qwen + `bge-m3` / `Qwen3-Embedding`）。

**macOS / Linux:**

```bash
git clone https://github.com/Frank-zhu2000/memohub.git
cd memohub
cp .env.example .env                      # 本地填入 MEMOHUB_LLM_API_KEY 与 MEMOHUB_EMBEDDING_API_KEY
uv sync --extra personal --extra dev

PYTHONUTF8=1 uv run memohub doctor --json # 脱敏自检，仅输出布尔就绪态，绝不回显明文密钥
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp
```

**Windows PowerShell:**

```powershell
git clone https://github.com/Frank-zhu2000/memohub.git
cd memohub
Copy-Item .env.example .env               # 本地填入 MEMOHUB_LLM_API_KEY 与 MEMOHUB_EMBEDDING_API_KEY
$env:PYTHONUTF8 = "1"
uv sync --extra personal --extra dev

uv run memohub doctor --json
uv run memohub up --mode personal --with-mcp
```

> [!TIP]
> 想先零成本验证全套能力？无需配置任何云端 API Key，直接运行 `PYTHONUTF8=1 uv run memohub eval --json` 即可在几秒内跑完 **128 题 `Q1–Q16` 离线确定性回归基准**。

启动后即可直接访问以下内置端点：

| 服务入口 | 默认地址 | 说明 |
| :--- | :--- | :--- |
| **Web 治理控制台** | `http://127.0.0.1:8765/console` | 零 Node/Vite 构建、零外部 CDN，支持 `?embed=1&theme=dark` 宿主嵌入 |
| **REST API & Swagger** | `http://127.0.0.1:8765/docs` | OpenAPI 3.1（63 路径 / 80 操作 / 14 标签），静态快照见 [`docs/openapi.json`](./docs/openapi.json) |
| **Mem0 协议兼容基址** | `http://127.0.0.1:8765/compat/mem0` | 兼容 `/v1/ping`、`/v1/memories`、`/v3/memories/*`，现有客户端平滑迁移 |
| **Streamable HTTP MCP** | `http://127.0.0.1:8766/mcp` | 加 `--with-mcp` 拉起，暴露 12 个纯 HTTP 薄壳 MCP 工具 |
| **零代码 LLM Proxy** | `http://127.0.0.1:8767` | 运行 `memohub proxy` 拉起，透明代理 OpenAI 与 Anthropic 接口（Fail-Open） |
| **Prometheus 指标** | `http://127.0.0.1:8765/metrics` | 零外部依赖、零 PII；Team 模式仅租户 `admin` 鉴权可读 |

### 其他部署方式

<details>
<summary><b>Docker Compose（Team 核心栈 & Enterprise 全栈）</b></summary>

<br/>

`docker-compose.yml` 全部采用 Docker **named volume**（`memohub_pgdata` / `memohub_redisdata` / `memohub_miniodata`，零宿主机 bind mount，兼容 Windows 中文路径），且默认仅绑定回环地址 `127.0.0.1`。

| Profile | 包含组件 |
| :--- | :--- |
| *(默认)* | `postgres`（`pgvector/pgvector:pg16`）+ `memohub-api`（`MEMOHUB_MODE=team`） |
| `enterprise` | 增加 `redis:7-alpine`（热缓存与原子限流锁）+ `minio/minio`（KMS 密文冷归档） |
| `mcp` | 增加容器内 Streamable HTTP MCP 网关（`:8766/mcp`） |
| `proxy` | 增加容器内零代码透明 LLM Proxy（`:8767`） |

```bash
# 在 .env 中设置 MEMOHUB_LLM_API_KEY / MEMOHUB_EMBEDDING_API_KEY / MEMOHUB_API_KEY 后执行：
docker compose up -d                                                     # Team 核心栈
docker compose --profile enterprise --profile mcp --profile proxy up -d  # Enterprise 全栈
docker compose down                                                      # 停止并保留命名卷数据
```

</details>

<details>
<summary><b>Kubernetes 生产级 Helm Chart（零外部 Subchart 依赖）</b></summary>

<br/>

[`charts/memohub/`](./charts/memohub/) 为零外部 subchart 依赖的生产级 Chart，默认对接外置托管 PG/Redis/S3 Secret（`secrets.existingSecret`），同时支持内置 dev PG16/Redis 7 StatefulSet：

```bash
helm lint --strict charts/memohub
helm template memohub charts/memohub --set secrets.existingSecret=corp-memohub-secret
helm upgrade --install memohub charts/memohub \
  --namespace memohub --create-namespace \
  --set secrets.existingSecret=corp-memohub-secret
```

</details>

<details>
<summary><b>独立运行 MCP Server、零代码 Proxy、Dream 整理与密文冷归档</b></summary>

<br/>

```bash
# Personal 模式 MCP（stdio）或 Team 模式 MCP（Streamable HTTP）
PYTHONUTF8=1 uv run memohub-mcp --transport stdio
PYTHONUTF8=1 uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp

# 零代码透明 LLM Proxy（支持 OpenAI /v1/chat/completions 与 Anthropic /v1/messages）
PYTHONUTF8=1 uv run memohub proxy --check-only
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767

# 手动触发单次同可见性桶 Dream 归纳或 KMS + S3/MinIO 密文冷归档（均为纯 HTTP 薄壳 CLI）
PYTHONUTF8=1 uv run memohub dream --space-id personal:owner --json
PYTHONUTF8=1 uv run memohub archive --space-id personal:owner --older-than-days 30 --json
```

</details>

---

## 实景导览

MemoHub 内置原生零构建「第 4 薄壳」Web 治理控制台 **`/console`**——零 Node/Vite 打包、零外部 CDN、严格 CSP 与零 `innerHTML` 防 XSS，支持浅色/深色主题与 `?embed=1` 嵌入任意内部平台。以下为真机运行实拍（随 GitHub 主题自动切换深/浅图，点击可查看大图）：

### 按目录渐进浏览，毫秒混合召回并带编号引用溯源问答

**检索不再是黑盒。** 左侧通过 `mem://` 虚拟目录按 `L0 → L1 → L2` 渐进下钻（冷归档原稿自动透明解密回填）；右侧融合向量、中文分词 BM25、双时间轴 `as_of` 与 1–2 跳实体轻图完成 RRF 召回；下方有界 Reflect（`≤ 3` 跳只读）输出带 `1..M` 反幻觉编号引用的溯源结论。

<a href="./site/assets/console/console-explore-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-explore-dark.png">
  <img src="./site/assets/console/console-explore-light.png" alt="MemoHub /console 空间与检索：mem:// 分层目录与混合召回实景" width="100%">
</picture>
</a>

### 先审批再入共享索引，异常记忆一键撤回

**共享记忆可控、可审、可反悔。** 按空间配置 `review_policy`（`none` / `restricted_only` / `team_and_restricted` / `all`），待审提案与主检索索引严格隔离零污染；管理员逐条批准、拒绝或通过 CAS 乐观锁一键撤回（`retract`），而个人 `private` 记忆天然豁免审批且对管理员不可见。

<a href="./site/assets/console/console-reviews-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-reviews-dark.png">
  <img src="./site/assets/console/console-reviews-light.png" alt="MemoHub /console 团队审批队列与空间策略实景" width="100%">
</picture>
</a>

### 被遗忘权影响预演、主体毁钥擦除与防篡改证书核验

**删得干净，更拿得出审计证据。** 执行 GDPR/RTBF 擦除前先跑 `dry_run=true` 零副作用盘点全部受影响表、缓存与冷存对象；确认后级联清零 DB 全表 + Redis 热键 + S3 密文 + 本地 `.md`，同步覆写销毁主体独立 `DEK`（Crypto-Shredding），经独立零残留回扫后签发 `HMAC-SHA256` 防篡改 `DeletionCertificate`（台账仅存哈希，零明文主体 PII）。

<a href="./site/assets/console/console-erasure-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-erasure-dark.png">
  <img src="./site/assets/console/console-erasure-light.png" alt="MemoHub /console 被遗忘权影响预演与 HMAC-SHA256 签名删除证书核验实景" width="100%">
</picture>
</a>

### 四维实时租户配额硬拦截，五类模型成本透明归集

**多租户上线不怕算力失控。** 实时管控单租户 `max_qps`（滑动窗口原子限流）、`monthly_token_budget`、`max_active_memories` 与 `max_storage_bytes`，超限精确返回 HTTP `429` + `Retry-After`；无侵入捕获 `extract` / `consolidate` / `reflect` / `embed` / `rerank` 五类模型 Token 与 USD 开销，并提供受鉴权的零 PII Prometheus `/metrics`。

<a href="./site/assets/console/console-quotas-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-quotas-dark.png">
  <img src="./site/assets/console/console-quotas-light.png" alt="MemoHub /console 四维租户配额、Prometheus 指标与五类模型成本台账实景" width="100%">
</picture>
</a>

<details>
<summary><b>展开查看其余 2 个控制台面板：结构化槽位与四档 ACL · 关系型 1–2 跳实体轻图与 Mermaid 导出</b></summary>

<br/>

**结构化槽位（CAS 乐观锁）与四档 ACL 授权**：管理带点号键名（如 `prod.region`、`compliance.rtbf_sla_hours`）的双时间轴槽位与空间级 URI 前缀授权。

<a href="./site/assets/console/console-slots-acl-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-slots-acl-dark.png">
  <img src="./site/assets/console/console-slots-acl-light.png" alt="MemoHub /console 结构化槽位与四档 ACL 授权面板" width="100%">
</picture>
</a>

**零外部图库 1–2 跳实体轻图与 Mermaid 导出**：纯关系型表实现同可见性桶实体/关系拓扑与安全转义 `flowchart LR` 导出（支持 `as_of` 历史快照）。

<a href="./site/assets/console/console-graph-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-graph-dark.png">
  <img src="./site/assets/console/console-graph-light.png" alt="MemoHub /console 1-2 跳实体轻图与 Mermaid 导出面板" width="100%">
</picture>
</a>

</details>

---

## 架构与选型对比

### 系统全景架构（Archify 源码实证）

点击架构图可打开 **[可缩放交互版全景图](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html)**（也可访问 **[MemoHub 官网展示页](https://frank-zhu2000.github.io/memohub/)** 交互体验）。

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
<summary><b>展开查看：核心写入、混合检索、冷归档与被遗忘权（RTBF）治理数据流图</b></summary>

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

### 方案选型对比

不同记忆架构服务于不同场景，下表从工程治理与部署运维维度客观对照适用边界：

| 对比维度 | **MemoHub (`v1.0.0`)** | 通用轻量记忆 SDK（如 Mem0） | 自建纯 RAG / 向量库 | 重型图库记忆框架（需 Neo4j 等） |
| :--- | :--- | :--- | :--- | :--- |
| **同核双模部署** | **单核无缝切换**：SQLite 零依赖 ↔ PG16 企业集群 | 通常需外置向量库或托管云 | 依赖选型，双模维护成本高 | 必须额外运维独立图库集群 |
| **中文全文 + 向量混合** | `jieba` 统一分词，SQLite FTS5 与 PG GIN 同构 | 多偏向量语义检索 | 需自建分词与重排管线 | 偏图遍历与英文实体抽取 |
| **权限与多租户隔离** | **SQL 四档 ACL + PG 16 表 `FORCE RLS`**（`private` 连管理员禁读） | 基础 `user_id` / `agent_id` 过滤 | 需业务层自行拼接过滤 | 权限下推与多租户治理复杂 |
| **双时间轴与冲突失效** | 内置 `valid_from/to` + `as_of` 任意时刻回放 | 基础覆盖/更新，缺完整双时间轴 | 无原生事实演化与失效语义 | 部分支持时序边，运维重 |
| **团队审批与撤回** | 空间级 `review_policy` + 零污染隔离 + CAS 一键撤回 | 无原生审批流 | 无 | 无 |
| **可验证被遗忘权（RTBF）** | `dry_run` 预演 + 毁钥擦除 + 零残留回扫 + `HMAC-SHA256` 签名证书 | 常规逻辑/物理删除 | 需手工跨存储清理 | 跨图/向量库清理易留孤儿节点 |
| **配额与 FinOps 台账** | 四维实时 `429` 拦截 + 五类模型成本台账 + `/metrics` | 需外接网关统计 | 需外接网关统计 | 需外接网关统计 |
| **多端无侵入接入** | 原生 Hook（Claude/Cursor/Codex/OpenCode）+ MCP + 零代码 Proxy + `/compat/mem0` | Python/REST SDK 为主 | 需各应用自行写胶水代码 | 偏框架内绑定 |

<details>
<summary><b>展开查看：v1.1.0 与历史里程碑能力明细（v0.1 – v1.1）与仓库目录结构</b></summary>

<br/>

- **v1.1.0 认知检索、演化与企业运维闭环（M1 – M4）**：
  - **M1 Memory + RAG + Grep 融合**：`task_type=rag_only` 长文档切片与多标签过滤（`/v1/spaces/{space_id}/resources`、`/tags`）、`POST /v1/uri/grep`（ReDoS 防护 + ACL 下推）、零 LLM 意图与相对时间窗路由、`session_id` 会话去重与前缀差分、`memohub-bash` 跨平台虚拟文件 CLI 与第 12 个 MCP 工具 `memory_grep`。
  - **M2 记忆演化与心智模型**：混合双时间轴临时记忆过期、Dream 四动作演化 + `procedure` 轨道 + `:feedback` 反馈调权、溯源级联撤回（`:invalidate` / `:forget`）、零 LLM 缓存心智模型（`/mental-models`）、实体别名归一化与独立决策模型槽位 `MEMOHUB_DECISION_MODEL_*`。
  - **M3 上下文压缩、空间级 Key、运维闭环与 OTLP**：目标导向 `POST /v1/spaces/{space_id}/compact-context` 与第 13 个 MCP 工具 `memory_compact_context`、`/mcp/{space_id}` 路径级 Streamable HTTP 挂载、空间级 API Key（`mh_sk_`、`/v1/spaces/{space_id}/keys`）、人工编辑/一键回滚/批量重抽（`PATCH /v1/memories/{id}`、`:rollback`、`/re-extract` + `/console` UI）、S3 删除证明防篡改归档核验与零开销零 PII OTLP/Langfuse 追踪（22 张 PG16 `FORCE RLS` 表与 86 个对称仓储方法）。
  - **M4 国际基准与自动化发布**：Clean-room MIT MemoryBench 适配器（`memohub eval-memorybench` 支持 `LongMemEval-S` & `LoCoMo`）、四桶确定性失败归因诊断器（`memohub eval --diagnose`）、160 题双语 `Q1–Q20` 默认基准（`evals/q1_q20_benchmark.json`）与 PyPI OIDC Trusted Publisher 发布流（`.github/workflows/publish-pypi.yml`）。
- **v1.0.0 企业级治理（M1 – M4）**：
  - **M1 冷热分层**：`MEMOHUB_ENABLE_REDIS` 同核可插拔 Redis 7 热缓存与主体级分布式锁；`KmsProvider`（内置 `LocalMasterKeyProvider` + HTTP Cloud KMS）信封加密 + `MEMOHUB_ENABLE_ARCHIVE` 驱动的 S3/MinIO/COS `AES-256-GCM` 密文冷归档与透明解密回填（`POST /v1/spaces/{space_id}/archive`、`memohub archive`、`enterprise` Compose profile）。
  - **M2 被遗忘权与签名证书**：`POST /v1/subjects/{subject_id}/erasure` 支持 `dry_run` 预演与全链路擦除 + 主体 DEK 毁钥（Crypto-Shredding）+ 零残留回扫 + `HMAC-SHA256` 防篡改 `DeletionCertificate`（`GET /v1/erasure-requests`、`:verify` 及第 11 个 MCP 工具 `memory_erasure_certificate`）。
  - **M3 配额、成本与 Helm**：`GET/PUT /v1/tenants/{tenant_id}/quotas` 四维实时配额拦截（HTTP `429` + `Retry-After`）、`usage_ledger` 五类操作成本台账（`GET /v1/tenants/{tenant_id}/usage`）、受鉴权 `/metrics` 与零外部 subchart 的 `charts/memohub/` Helm Chart（16 张双模对称表与 PG `FORCE RLS`，63 个 `StorageRepository` 对称方法）。
  - **M4 控制台与基准**：零构建 `/console`（支持 `?embed=1`）第 4 薄壳控制台与 128 题 `Q1–Q16` 企业基准（`evals/q1_q16_benchmark.json`）。
- **v0.3.0 认知深化与组织**：关系型 1–2 跳实体/因果轻图（`entities` & `memory_links`）+ 可选云端 Rerank（`MEMOHUB_ENABLE_RERANK`）；同可见性桶异步归纳与夜间 `DreamWorker`（`L2_observation`、`memohub dream`、`MEMOHUB_DREAM_INTERVAL_S` + PG `FOR SHARE` 屏障）；有界只读 `/reflect` 与 `memory_reflect` 下钻问答（`≤3` 跳 + `1..M` 防幻觉引用）；超长工具日志符号化卸载（`MEMOHUB_OFFLOAD_THRESHOLD_CHARS` → `refs/`）与 `format=mermaid` / `graph.md` 轻图视图。
- **v0.2.0 结构化治理与多端薄壳**：双时间轴结构化槽位 `memory_slot`（CAS 乐观锁 + 四档槽位 ACL）+ HMAC 签名业务事件适配器；空间级审批流 `review_queue`（`none` / `restricted_only` / `team_and_restricted` / `all`）与一键撤回；零代码 OpenAI/Anthropic 透明 `memohub proxy`（`:8767`，SSE 透传、Fail-Open、SSRF 白名单）；独立第二供应商 Fixed Judge（`MEMOHUB_JUDGE_API_KEY`）。
- **v0.1.0 核心底座**：SQLite ↔ PG16 双模同构；`WriteGuard` 45+ 规则密钥/中文 PII 脱敏与 Prompt Injection 拦截（`422`）；DB-backed `Per-User Buffer` 批抽 + 双层 MD5 去重 + UUID→整数防幻觉映射；`mem://` L0–L2 渐进读取与本地 `.md` 透明投影；`/compat/mem0/*` 兼容路由。

```text
memohub/
├── README.md / README_EN.md         # 中英双语开源说明展示页
├── INSTALL.md / CONTRIBUTING.md     # Agent-First 安装指南与贡献规范
├── DESIGN.md / AGENTS.md            # 企业设计系统契约与 8 条架构红线
├── pyproject.toml                   # Python 3.11+（memohub / memohub-api / memohub-mcp / memohub-proxy）
├── Dockerfile / docker-compose.yml  # 非 root 容器与 Team/Enterprise named-volume 单栈编排
├── charts/memohub/                  # 零外部 subchart 生产级 Helm Chart（16 表 PG FORCE RLS）
├── site/                            # GitHub Pages 零构建官网展示页 + Archify 交互图 + /console 实景图
├── src/memohub/
│   ├── core/                        # 厚内核：写守卫、云端路由、批抽、Dream、槽位、审批、Redis/KMS/S3、RTBF、配额、引擎
│   ├── storage/                     # 63 方法对称 StorageRepository（SQLite / PG16 + 001–007 迁移）
│   ├── api/                         # 薄壳：FastAPI /v1/* + /compat/mem0/* + /health + /metrics
│   ├── console/                     # 第 4 薄壳：FastAPI /console 零构建轻量 Web 治理控制台
│   ├── mcp_server/                  # 纯 HTTP 薄壳 MCP Server（11 工具）
│   ├── proxy/                       # 零代码 OpenAI/Anthropic 透明 LLM Proxy（:8767）
│   └── adapters/                    # 零重依赖框架薄壳（AgentScope LongTermMemory）
├── packages/agent-plugin/           # Agent Plugins 1.0 便携包（mcp.json / mcp.team.json / SKILL.md）
├── plugins/                         # Claude Code / Cursor / Codex / OpenCode 原生 Fail-Open 薄壳
├── evals/                           # 128 题 Q1–Q16 默认基准（兼容 96 / 64 / 40 题）
└── docs/                            # OpenAPI 3.1 快照、发版验收报告、README 深浅矢量图
```

</details>

---

## 多端生态接入

MemoHub 全部外围接入层均通过 **AST 静态薄壳门禁**（零抽取、零向量化、零直连 DB），任意端异常严格 Fail-Open，不拖慢主对话：

| 接入端 / 协议 | 形态与零侵入机制 | 接入入口 |
| :--- | :--- | :--- |
| **Claude Code** | 原生 Hook（`SessionStart / UserPromptSubmit / Stop`），零额外 Tool Call，Fail-Open | [`plugins/claude-code/README.md`](./plugins/claude-code/README.md) |
| **Cursor** | 纯标准库原生 Hook（`sessionStart / beforeSubmitPrompt / stop`），Windows UTF-8 兼容 | [`plugins/cursor/README.md`](./plugins/cursor/README.md) |
| **Codex CLI** | 原生 `notify` 回合捕获 + `[mcp_servers.memohub]` 配置模板 | [`plugins/codex/README.md`](./plugins/codex/README.md) |
| **OpenCode** | 零依赖原生 ESM 插件（native `fetch` + `AbortSignal.timeout`） | [`plugins/opencode/README.md`](./plugins/opencode/README.md) |
| **Agent Plugins 1.0** | 跨端便携包（Cursor / Antigravity / Codex / OpenCode / Claude Code），含 `SKILL.md` | [`packages/agent-plugin/README.md`](./packages/agent-plugin/README.md) |
| **MCP Server（13 工具）** | 支持 `stdio` 与带 Bearer/`mh_sk_` 鉴权的 `streamable-http`（含 `/mcp/{space_id}`），覆盖 Recall / Reflect / Grep / Compact / 槽位 / 审批 / RTBF 证书 | [`SKILL.md`](./packages/agent-plugin/skills/memohub-memory/SKILL.md) |
| **零代码 LLM Proxy** | 透明代理 OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages`，SSE 无损透传 | `uv run memohub proxy` |
| **Mem0 协议兼容** | `/compat/mem0/v1/memories` 与 `/v3/memories/*` 兼容路由，老项目改 Base URL 即迁 | `http://127.0.0.1:8765/compat/mem0` |
| **AgentScope Python 适配器** | 无需预装 `agentscope` 的轻量薄壳（异步/同步双接口，默认 `fail_open=True`） | [`src/memohub/adapters/agentscope.py`](./src/memohub/adapters/agentscope.py) |

### CLI：人类运维 × Agent 机器契约

| 使用方式 | 常用命令 |
| :--- | :--- |
| **开发者日常运维** | `memohub up --mode personal --with-mcp` · `memohub up --mode team --docker-up` · `memohub proxy` |
| **Agent / CI 机器可读 JSON** | `memohub doctor --json`（脱敏诊断） · `memohub eval --diagnose --json`（160 题门禁+四桶归因） · `memohub eval-memorybench --benchmark longmemeval --json` · `memohub dream --json` · `memohub archive --json` · `memohub openapi` |

---

## 基准评测与验收

MemoHub 默认内置 **160 题中英双语 `Q1–Q20` 企业基准**（覆盖偏好去重、冲突失效、双时间轴、写守卫、四档 ACL、槽位事件、审批撤回、Proxy、1–2 跳轻图、Dream、Reflect、日志卸载、冷归档回填、RTBF 签名证书、四维配额成本、分布式缓存锁、RAG 资源与 Grep、记忆演化与心智模型、上下文压缩与空间级 Key、运维闭环与 OTLP/归因诊断），并 100% 保留 128 / 96 / 64 / 40 题四套历史基准向后兼容 + MIT MemoryBench 适配器：

| 基准集 | 通过率 | 越权泄露 | 擦除残留 | 画像 P95 | 召回 P95 | 验收报告 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`Q1–Q20`（160 题，v1.1 默认）** | **160 / 160 (100%)** | **0** | **0** | **0.59 ms** | **3.51 ms** | [v1.1.0 评测与云端全栈验收报告](./docs/reports/v1.1-eval-and-release-report.md) |
| `Q1–Q16`（128 题，v1.0 兼容） | 128 / 128 (100%) | 0 | 0 | 0.58 ms | 3.87 ms | [v1.0.0 评测与云端全栈验收报告](./docs/reports/v1.0-eval-and-release-report.md) |
| `Q1–Q12`（96 题，v0.3 兼容） | 96 / 96 (100%) | 0 | 0 | 0.30 ms | 3.78 ms | [v0.3.0 评测与发版报告](./docs/reports/v0.3-eval-and-release-report.md) |
| `Q1–Q8`（64 题，v0.2 兼容） | 64 / 64 (100%) | 0 | 0 | 0.42 ms | 3.28 ms | [v0.2.0 评测与发版报告](./docs/reports/v0.2-eval-and-release-report.md) |
| `Q1–Q5`（40 题，v0.1 兼容） | 40 / 40 (100%) | 0 | 0 | 0.36 ms | 4.26 ms | [MVP v0.1 Pilot 与评测报告](./docs/reports/mvp-v0.1-pilot-and-eval-report.md) |

<details>
<summary><b>展开查看：评测、代码检查与 PostgreSQL 16 FORCE RLS 契约测试命令</b></summary>

<br/>

```bash
# 1. 默认 128 题 Q1–Q16 离线确定性回归评测（evals/q1_q16_benchmark.json）
PYTHONUTF8=1 uv run memohub eval --json

# 向后兼容历史基准集（96 / 64 / 40 题）
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q12_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q8_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q5_benchmark.json --json

# 2. 真机云端模型评测 / 独立第二供应商 Fixed Judge 语义评分（需在 .env 配置 MEMOHUB_JUDGE_API_KEY，temperature=0，绝不回退主 LLM）
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live --judge --json

# 3. 导出 OpenAPI 3.1 快照、全仓库单测（0 warnings）与 Ruff 代码门禁
PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json
PYTHONUTF8=1 uv run pytest -v -W error
PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 4. 可选：PostgreSQL 16 + pgvector + 非超管 16 表 FORCE RLS 真机契约套件
PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" \
  uv run pytest -m postgres -v -W error
```

</details>

---

## 安全与参与贡献

> [!WARNING]
> **生产部署安全边界**：
> - `docker-compose.yml` 与 CLI 默认将全部服务端口绑定至 `127.0.0.1`。若需对外网或跨机房开放 API、`/console`、Streamable HTTP `/mcp` 或 `:8767` LLM Proxy，**务必部署在终止 TLS 的反向代理与内网访问控制之后**，并强制配置高熵 `MEMOHUB_API_KEY`、`MEMOHUB_KMS_MASTER_KEY` 与 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`。
> - 所有密钥仅存放于本地已被 `.gitignore` 忽略的 `.env`、Kubernetes `existingSecret` 或 GitHub Repository Secrets；使用 `uv run memohub doctor --json` 做脱敏自检，严禁在日志、PR 或代码中使用明文密钥。

### 参与贡献

欢迎通过 [Issues](https://github.com/Frank-zhu2000/memohub/issues) 反馈缺陷、讨论架构建议或提交 Pull Request！提交前请阅读：

- **[贡献指南 (`CONTRIBUTING.md`)](./CONTRIBUTING.md)**：本地开发、薄壳 AST 边界、测试门禁与 Conventional Commits 规范。
- **[架构守护规范 (`AGENTS.md`)](./AGENTS.md)**：8 条不可违背架构红线与 Windows UTF-8 工程纪律。
- **[界面设计契约 (`DESIGN.md`)](./DESIGN.md)**：`site/` 展示页与 `/console` 控制台的统一视觉规范。

### 开源协议与净室合规

本项目基于 **[Apache License 2.0](./LICENSE)** 净室自研开源，可免费用于商业与企业私有化部署。虚拟目录 `mem://` 分层仅借鉴业界公开概念，全仓严格保持零 AGPL 与零非商业限制协议代码污染。

### Star History

<p align="center">
  <a href="https://www.star-history.com/#Frank-zhu2000/memohub&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date" />
      <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date" />
    </picture>
  </a>
</p>
