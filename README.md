<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/hero-cn-dark.svg">
      <img src="./docs/images/readme/hero-cn-light.svg" alt="MemoHub v1.2.0：让每个 AI Agent 拥有可治理的记忆。同核双模多模态企业级开源记忆中台。" width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/"><img alt="在线展示页" src="https://img.shields.io/badge/展示页-Interactive_Showcase-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/releases/tag/v1.2.0"><img alt="版本" src="https://img.shields.io/badge/release-v1.2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./LICENSE"><img alt="许可证" src="https://img.shields.io/badge/license-Apache_2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./pyproject.toml"><img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-b8863b?style=flat-square&labelColor=101f38&logo=python&logoColor=white"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/Frank-zhu2000/memohub?style=flat-square&labelColor=101f38&color=b8863b"></a>
  <br/>
  <a href="./docs/reports/v1.2-eval-and-release-report.md"><img alt="Q1-Q24 评测" src="https://img.shields.io/badge/Eval_Q1--Q24-192%2F192_PASS-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/reports/v1.2-eval-and-release-report.md"><img alt="零越权零残留" src="https://img.shields.io/badge/ACL_Leak_%2F_Residue-0_%2F_0-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/openapi.json"><img alt="OpenAPI 3.1" src="https://img.shields.io/badge/OpenAPI_3.1-87_ops-3b6ea5?style=flat-square&labelColor=101f38"></a>
  <a href="./openspec/specs/"><img alt="OpenSpec" src="https://img.shields.io/badge/OpenSpec-26%2F26_strict-3b6ea5?style=flat-square&labelColor=101f38"></a>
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
  <a href="#多端生态与外部同步">生态与同步</a> ·
  <a href="#基准评测与验收">评测验证</a> ·
  <a href="#安全与参与贡献">安全与贡献</a>
</p>

---

## 项目概览

**MemoHub** 是一款面向 **个人日常 × 团队协作 × 企业 Agent Infra** 的轻量化、可治理开源多模态记忆中台。

多数 AI 记忆方案只解决了“存进去、搜出来”，但在真实团队与企业落地时会立刻撞上四堵墙：**个人与集群两套架构割裂、跨用户/跨租户权限越权、多模态文件与外部知识库难以统一纳入治理、以及删不干净也无法证明的 GDPR 合规风险**。MemoHub 用纯 Python 净室自研（零 Neo4j / 零重型前端构建依赖），以 **「同核双模」+「1 厚内核 + 4 薄壳」+「DB 唯一真相源」** 一次解决全部治理难题：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/capabilities-cn-dark.svg">
  <img src="./docs/images/readme/capabilities-cn-light.svg" alt="MemoHub v1.2.0 三大核心支柱：01 同核双模与多模态认知；02 零越权隔离与合规证明；03 1 厚内核 + 4 薄壳全生态。" width="100%">
</picture>

| 实测门禁指标（`v1.2.0`） | 实测结果 | 工程保障机制 |
| :--- | :--- | :--- |
| **企业基准回归（`Q1–Q24`）** | **`192 / 192 (100.0%)`** | 兼容 160 / 128 / 96 / 64 / 40 五套历史基准 + `--diagnose` 四桶归因 + MIT MemoryBench 真机全绿 |
| **跨租户 / 四档 ACL 泄露** | **严格 `0`** | SQL `WHERE` 强制下推四档可见性 + PostgreSQL 16 全部 **25 张表 `FORCE RLS`**（102 个对称仓储方法） |
| **被遗忘权擦除残留** | **严格 `0`** | 25 张 DB 表 + Redis 热键 + `AttachmentBlobStore` 密文附件 + S3 归档与证书 + `.md` + DEK 毁钥回扫 |
| **国际基准与多模态真机实测** | **LongMemEval-S `3/3` (`F1 0.7692`) · LoCoMo `2/2`** | 真机验证 VLM (`6.90 s`) / StepFun ASR (`0.96 s`) / MinerU Cloud v4 预签名批量解析与字节级回看 |

---

## 从这里开始

| 你想做什么 | 直接前往 |
| :--- | :--- |
| 让你的 Coding Agent（Claude Code / Cursor / Codex）自动安装配置 | [一句话 Agent 安装](#让你的-agent-自动安装) · [`INSTALL.md`](./INSTALL.md) |
| 3 分钟在笔记本跑起 Personal 单机版（SQLite 零外置依赖） | [快速开始](#快速开始) |
| 浏览线上交互展示页与可缩放系统架构图 | [MemoHub 在线展示页](https://frank-zhu2000.github.io/memohub/) · [全景交互架构图](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html) |
| 查看 8 面板原生零构建 `/console` Web 治理台（含多模态附件与连接器） | [实景导览](#实景导览) |
| 接入 Claude Code / Cursor / Codex / OpenCode / 15 MCP 工具 / 外部同步 | [多端生态与外部同步](#多端生态与外部同步) |
| 部署 Team / Enterprise 集群（PG16 25 表 RLS + Redis 7 + MinIO / Helm） | [Docker Compose 与 Helm 部署](#其他部署方式) |
| 审阅 `v1.2.0` 评测报告与架构选型对比 | [方案选型对比](#方案选型对比) · [v1.2 验收报告](./docs/reports/v1.2-eval-and-release-report.md) · [v1.1 验收报告](./docs/reports/v1.1-eval-and-release-report.md) · [v1.0 验收报告](./docs/reports/v1.0-eval-and-release-report.md) |

---

## 快速开始

### 让你的 Agent 自动安装

如果你正在使用 **Claude Code、Cursor、Codex、OpenCode、Antigravity 或 Windsurf**，直接把下面这句话发给你的 Coding Agent（内置零明文密钥约束，绝不会索要你在对话中粘贴 API Key）：

```text
请帮我检查或克隆 https://github.com/Frank-zhu2000/memohub，严格按照仓库根目录的 INSTALL.md 引导我完成本地安装、环境自检与接入验证。注意：绝不要在对话中索要或打印我的明文 API Key，让我自己在本地编辑 .env，并用 `uv run memohub doctor --json` 和 `uv run memohub eval --diagnose --json` 验证就绪。
```

### 选择适合你的部署模式

<table>
  <tr>
    <td width="33%" valign="top">
      <sub>PERSONAL · 个人单机</sub><br/>
      <b>零外置依赖单进程</b><br/>
      嵌入式 SQLite + <code>sqlite-vec</code> + <code>jieba</code> FTS5 + 加密本地附件与 <code>.md</code> 投影，开箱挂载 Claude / Cursor / MCP 与 <code>watch</code>。<br/><br/>
      <a href="#personal-模式3-分钟启动">立即启动 ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>TEAM &amp; ENTERPRISE · 单栈编排</sub><br/>
      <b>Docker Compose 企业全栈</b><br/>
      一键拉起 PostgreSQL 16（25 表 <code>FORCE RLS</code>）、Redis 7、MinIO KMS 密文冷归档与附件、15 工具 MCP 与零代码 Proxy。<br/><br/>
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

前置依赖：**Python 3.11+**、[`uv`](https://docs.astral.sh/uv/)，以及任意 OpenAI 兼容云端小模型与商用 Embedding 接口（如 DeepSeek / Qwen + `bge-m3` / `Qwen3-Embedding`；多模态 VLM / MinerU / ASR 按需在 `.env` 可选启用）。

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
> 想先零成本验证全套能力？无需配置任何云端 API Key，直接运行 `PYTHONUTF8=1 uv run memohub eval --diagnose --json` 即可在数秒内跑完 **192 题 `Q1–Q24` 离线确定性回归基准**并输出四桶诊断结果。

启动后即可直接访问以下内置端点：

| 服务入口 | 默认地址 | 说明 |
| :--- | :--- | :--- |
| **Web 治理控制台** | `http://127.0.0.1:8765/console` | 零 Node/Vite 构建、零外部 CDN，**8 大治理面板**（含多模态附件与外部连接器），支持 `?embed=1&theme=dark` 嵌入 |
| **REST API & Swagger** | `http://127.0.0.1:8765/docs` | OpenAPI 3.1（67 路径 / 87 操作 / 15 标签），静态快照见 [`docs/openapi.json`](./docs/openapi.json) |
| **Mem0 协议兼容基址** | `http://127.0.0.1:8765/compat/mem0` | 兼容 `/v1/ping`、`/v1/memories`、`/v3/memories/*`，现有客户端平滑迁移 |
| **Streamable HTTP MCP** | `http://127.0.0.1:8766/mcp` | 加 `--with-mcp` 拉起，暴露 **15 个纯 HTTP 薄壳 MCP 工具**，支持 `/mcp/{space_id}` 与 `mh_sk_` 空间密钥 |
| **零代码 LLM Proxy** | `http://127.0.0.1:8767` | 运行 `memohub proxy` 拉起，透明代理 OpenAI 与 Anthropic 接口（Fail-Open） |
| **Prometheus 指标** | `http://127.0.0.1:8765/metrics` | 零外部依赖、零 PII；Team 模式仅租户 `admin` 鉴权可读 |

### 其他部署方式

<details>
<summary><b>Docker Compose（Team 核心栈 & Enterprise 全栈）</b></summary>

<br/>

`docker-compose.yml` 全部采用 Docker **named volume**（`memohub_pgdata` / `memohub_redisdata` / `memohub_miniodata`，零宿主机 bind mount，兼容 Windows 中文路径），且默认仅绑定回环地址 `127.0.0.1`。

| Profile | 包含组件 |
| :--- | :--- |
| *(默认)* | `postgres`（`pgvector/pgvector:pg16`）+ `memohub-api`（`MEMOHUB_MODE=team`，25 表 `FORCE RLS`） |
| `enterprise` | 增加 `redis:7-alpine`（热缓存与原子限流锁）+ `minio/minio`（KMS 共享 DEK 密文冷归档与附件存储） |
| `mcp` | 增加容器内 Streamable HTTP MCP 网关（`:8766/mcp`，15 工具） |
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
<summary><b>独立运行 MCP Server、零代码 Proxy、外部同步连接器、Dream 整理与密文冷归档</b></summary>

<br/>

```bash
# Personal 模式 MCP（stdio）或 Team 模式 MCP（Streamable HTTP）
PYTHONUTF8=1 uv run memohub-mcp --transport stdio
PYTHONUTF8=1 uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp

# 零代码透明 LLM Proxy（支持 OpenAI /v1/chat/completions 与 Anthropic /v1/messages）
PYTHONUTF8=1 uv run memohub proxy --check-only
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767

# 纯 HTTP 外部知识库同步（本地目录热监听、Git 仓库、GitHub Issues/PRs/Docs、飞书 Drive/Wiki/Docx）
PYTHONUTF8=1 uv run memohub watch "./docs" --space-id personal:owner
PYTHONUTF8=1 uv run memohub ingest-git "." --space-id personal:owner
PYTHONUTF8=1 uv run memohub sync --provider github --space-id team:eng --json
PYTHONUTF8=1 uv run memohub sync --provider feishu --space-id team:eng --json

# 手动触发单次同可见性桶 Dream 归纳或 KMS + S3/MinIO 密文冷归档（均为纯 HTTP 薄壳 CLI）
PYTHONUTF8=1 uv run memohub dream --space-id personal:owner --json
PYTHONUTF8=1 uv run memohub archive --space-id personal:owner --older-than-days 30 --json
```

</details>

---

## 实景导览

MemoHub 内置原生零构建「第 4 薄壳」Web 治理控制台 **`/console`**——零 Node/Vite 打包、零外部 CDN、严格 CSP 与零 `innerHTML` 防 XSS，v1.2 扩展至 **8 大治理面板**并支持 `?embed=1` 嵌入任意内部平台。以下为真机运行实拍（随 GitHub 主题自动切换深/浅图，点击可查看大图）：

### 按目录渐进浏览，毫秒混合召回并带编号引用溯源问答

**检索不再是黑盒。** 左侧通过 `mem://` 虚拟目录按 `L0 → L1 → L2` 渐进下钻（含 `attachments/` 节点与冷归档原稿透明解密回填）；右侧融合向量、中文分词 BM25、双时间轴 `as_of` 与 1–2 跳实体轻图完成 RRF 召回；下方有界 Reflect（`≤ 3` 跳只读）输出带 `1..M` 反幻觉编号引用的溯源结论。

<a href="./site/assets/console/console-explore-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-explore-dark.png">
  <img src="./site/assets/console/console-explore-light.png" alt="MemoHub /console 空间与检索：mem:// 分层目录与混合召回实景" width="100%">
</picture>
</a>

### 多模态附件加密上传、脱敏正文与安全光栅预览（v1.2 新增）

**图片、PDF 与音视频全部纳入同一权限与加密边界。** 上传后按类型路由至纯 HTTP `VlmClient` / `MinerUClient` / `AsrClient` / `MarkdownCodeParser` 产出经 `WriteGuard` 脱敏的结构化切块，原件共用主体 DEK 写入双模 `AttachmentBlobStore`（`AES-256-GCM`，篡改返 `502`、RTBF 毁钥返 `410`），支持安全光栅预览、单键重解析与级联删除。

<a href="./site/assets/console/console-attachments-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-attachments-dark.png">
  <img src="./site/assets/console/console-attachments-light.png" alt="MemoHub /console 第 7 面板：多模态附件加密上传、脱敏正文与安全预览实景" width="100%">
</picture>
</a>

### 外部连接器游标账本、零明文凭据徽章与删源 Tombstone（v1.2 新增）

**外部知识库与代码库实时同步、删源不留幽灵记忆。** 统一查看本地热监听（`watch`）、Git、GitHub 与飞书连接器状态，系统仅持久化 `env:<VAR_NAME>` 凭据引用（零明文 Token 落库）；每次增量同步沉淀游标账本，源文件删除或关闭时一键触发 `:tombstone` 级联失效派生记忆与附件。

<a href="./site/assets/console/console-connectors-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-connectors-dark.png">
  <img src="./site/assets/console/console-connectors-light.png" alt="MemoHub /console 第 8 面板：外部连接器、env 凭据徽章与游标账本实景" width="100%">
</picture>
</a>

### 被遗忘权影响预演、主体毁钥擦除与防篡改证书核验

**删得干净，更拿得出审计证据。** 执行 GDPR/RTBF 擦除前先跑 `dry_run=true` 零副作用盘点全部 25 张表、密文附件、缓存与冷存对象；确认后级联清零 DB 全表 + Redis 热键 + `AttachmentBlobStore` + S3 密文 + 本地 `.md`，同步覆写销毁主体共享 `DEK`（Crypto-Shredding），经独立零残留回扫后签发 `HMAC-SHA256` 防篡改 `DeletionCertificate`。

<a href="./site/assets/console/console-erasure-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-erasure-dark.png">
  <img src="./site/assets/console/console-erasure-light.png" alt="MemoHub /console 被遗忘权影响预演与 HMAC-SHA256 签名删除证书核验实景" width="100%">
</picture>
</a>

<details>
<summary><b>展开查看其余 4 个控制台面板：团队审批队列 · 四维配额与成本台账 · 结构化槽位与四档 ACL · 1–2 跳实体轻图</b></summary>

<br/>

**团队审批队列与空间策略**：按空间配置 `review_policy`（`none` / `restricted_only` / `team_and_restricted` / `all`），待审提案与主检索隔离零污染，支持逐条批准、拒绝或 CAS 一键撤回（`retract`）。

<a href="./site/assets/console/console-reviews-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-reviews-dark.png">
  <img src="./site/assets/console/console-reviews-light.png" alt="MemoHub /console 团队审批队列与空间策略实景" width="100%">
</picture>
</a>

**四维租户配额与五类模型成本台账**：实时管控 `max_qps`、`monthly_token_budget`、`max_active_memories` 与 `max_storage_bytes`（超限返回 HTTP `429` + `Retry-After`），并按 `extract` / `consolidate` / `reflect` / `embed` / `rerank` 五类操作归集 `usage_ledger` 开销与零 PII `/metrics`。

<a href="./site/assets/console/console-quotas-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-quotas-dark.png">
  <img src="./site/assets/console/console-quotas-light.png" alt="MemoHub /console 四维租户配额、Prometheus 指标与五类模型成本台账实景" width="100%">
</picture>
</a>

**结构化槽位（CAS 乐观锁）与四档 ACL 授权**：管理带点号键名（如 `prod.region`、`compliance.rtbf_sla_hours`）的双时间轴槽位与空间级 URI 前缀授权。

<a href="./site/assets/console/console-slots-acl-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-slots-acl-dark.png">
  <img src="./site/assets/console/console-slots-acl-light.png" alt="MemoHub /console 结构化槽位与四档 ACL 授权面板" width="100%">
</picture>
</a>

**零外部图库 1–2 跳实体轻图与 Mermaid 导出**：纯关系型表实现同可见性桶实体与 CloudEvents 因果关系拓扑，支持 `as_of` 历史快照与安全转义 `flowchart LR` 导出。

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
      <img alt="MemoHub v1.2.0 系统全景架构图" src="site/assets/memohub-architecture-light.svg" width="100%">
    </picture>
  </a>
</p>

<details>
<summary><b>展开查看：多模态写入、外部同步、混合检索与被遗忘权（RTBF）治理数据流图</b></summary>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-dataflow.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-dataflow-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-dataflow-light.svg">
      <img alt="MemoHub v1.2.0 多模态写入与可验证治理数据流图" src="site/assets/memohub-dataflow-light.svg" width="100%">
    </picture>
  </a>
</p>

</details>

### 方案选型对比

不同记忆架构服务于不同场景，下表从工程治理、多模态与部署运维维度客观对照适用边界：

| 对比维度 | **MemoHub (`v1.2.0`)** | 通用轻量记忆 SDK（如 Mem0） | 自建纯 RAG / 向量库 | 重型图库记忆框架（需 Neo4j 等） |
| :--- | :--- | :--- | :--- | :--- |
| **同核双模部署** | **单核无缝切换**：SQLite 零依赖 ↔ PG16 企业集群 | 通常需外置向量库或托管云 | 依赖选型，双模维护成本高 | 必须额外运维独立图库集群 |
| **多模态与加密附件** | **纯 HTTP VLM / MinerU v4 / ASR** + 双模 `AES-256-GCM` + RTBF 零残留 | 偏纯文本或托管附件 | 需自建解析与密文权限层 | 偏文本实体三元组抽取 |
| **外部知识库同步** | **`watch` / `git` / GitHub / 飞书** + CloudEvents 1.0 + `:tombstone` | 需业务自行写同步脚本 | 需外接 ETL 连接器 | 需自建图更新与删源同步 |
| **权限与多租户隔离** | **SQL 四档 ACL + PG 25 表 `FORCE RLS`**（`private` 连管理员禁读） | 基础 `user_id` / `agent_id` 过滤 | 需业务层自行拼接过滤 | 权限下推与多租户治理复杂 |
| **双时间轴与记忆演化** | 内置 `valid_from/to`、`as_of` 回放、Dream 四动作演化与零 LLM 心智模型 | 基础覆盖/更新，缺完整双时间轴 | 无原生事实演化与失效语义 | 部分支持时序边，运维重 |
| **可验证被遗忘权（RTBF）** | `dry_run` 预演 + 毁钥擦除 + 25 表零残留回扫 + `HMAC-SHA256` 签名证书 | 常规逻辑/物理删除 | 需手工跨存储清理 | 跨图/向量库清理易留孤儿节点 |
| **配额与 FinOps 台账** | 四维实时 `429` 拦截 + 五类模型成本台账 + `/metrics` | 需外接网关统计 | 需外接网关统计 | 需外接网关统计 |
| **多端无侵入接入** | 原生 Hook（Claude/Cursor/Codex/OpenCode）+ 15 MCP + Proxy + `/compat/mem0` | Python/REST SDK 为主 | 需各应用自行写胶水代码 | 偏框架内绑定 |

<details>
<summary><b>展开查看：v1.2.0 与历史里程碑能力明细（v0.1 – v1.2）与仓库目录结构</b></summary>

<br/>

- **v1.2.0 多模态附件与外部知识库同步（M1 – M4，25 张 PG `FORCE RLS` 表 / 102 仓储方法 / 15 MCP 工具 / 8 面板 `/console`）**：
  - **M1 多模态附件（`v12-m1`）**：纯 HTTP 可插拔 `VlmClient`（OpenAI 兼容 Vision）、`MinerUClient`（MinerU Cloud v4 `/file-urls/batch` 预签名批量解析与自建）、`AsrClient`（StepFun `step-asr` / Whisper / DashScope，零强制 `ffmpeg`）与 `MarkdownCodeParser`；双模 `AttachmentBlobStore`（`./data/attachments` `AES-256-GCM` ↔ KMS 共享 DEK S3/MinIO）；`WriteGuard` 脱敏；`GET /v1/attachments/{id}/content`（篡改 `502`、毁钥 `410`）；`mem://.../attachments/` 与 25 表 RTBF 0 残留。
  - **M2 本地热监听、Git 与 CloudEvents 1.0（`v12-m2`）**：100% 纯 HTTP 连接器薄壳（`src/memohub/connectors/` AST 强制 0 内核/DB 导入）；`memohub watch <dir>`（敏感文件硬排除、SHA-256 增量、编辑清理、删源 `:tombstone`）；`memohub ingest-git <repo>`；`POST /v1/spaces/{space_id}/events` 原生支持 `application/cloudevents+json` + HMAC 验签与同桶 `LinkType.CAUSAL` 因果边。
  - **M3 GitHub / 飞书同步、15 MCP 与 8 面板台（`v12-m3`）**：`memohub sync --provider github|feishu`（GitHub Issues/PRs/Docs ETag 304 + 飞书 Drive/Wiki/Docx 内存 `tenant_access_token` 自动刷新，仅存 `env:<VAR>` 凭据引用）；新增第 14–15 个 MCP 工具 `memory_read_attachment` / `memory_connector_status` 与 `/console` 第 7–8 面板（`attachments` / `connectors`）。
  - **M4 基准、真机多模态与发版验收（`v12-m4`）**：192 题双语 `Q1–Q24` 默认基准（`evals/q1_q24_benchmark.json`，`192/192`）、MIT MemoryBench 真机实测（`LongMemEval-S` & `LoCoMo`）、多模态 VLM/MinerU/ASR 真机 E2E、26/26 OpenSpec 规范与 `v1.2.0` 发版验收。
- **v1.1.0 认知检索、演化与企业运维闭环（M1 – M4，22 张 PG `FORCE RLS` 表 / 86 仓储方法 / 13 MCP 工具）**：
  - **M1 Memory + RAG + Grep 融合**：`task_type=rag_only` 长文档切片与多标签过滤（`/v1/spaces/{space_id}/resources`、`/tags`）、`POST /v1/uri/grep`（ReDoS 防护 + ACL 下推）、零 LLM 意图与相对时间窗路由、`session_id` 去重与前缀差分、`memohub-bash` 跨平台虚拟文件 CLI 与 `memory_grep`。
  - **M2 记忆演化与心智模型**：混合双时间轴临时记忆过期、Dream 四动作演化 + `procedure` 轨道 + `:feedback` 反馈调权、溯源级联撤回（`:invalidate` / `:forget`）、零 LLM 缓存心智模型（`/mental-models`）、实体别名归一化与 `MEMOHUB_DECISION_MODEL_*`。
  - **M3 上下文压缩、空间级 Key、运维闭环与 OTLP**：目标导向 `POST /v1/spaces/{space_id}/compact-context` 与 `memory_compact_context`、`/mcp/{space_id}` 挂载、空间级 API Key（`mh_sk_`）、人工编辑/回滚/批量重抽（+ `/console` 运维台）、S3 删除证明防篡改归档核验与零开销零 PII OTLP/Langfuse 追踪。
  - **M4 国际基准与自动化发布**：Clean-room MIT MemoryBench 适配器（`memohub eval-memorybench`）、四桶确定性失败归因诊断器（`memohub eval --diagnose`）、160 题双语 `Q1–Q20` 基准（`evals/q1_q20_benchmark.json`）与 PyPI OIDC Trusted Publisher 发布流。
- **v1.0.0 企业级治理（M1 – M4）**：
  - **M1 冷热分层**：`MEMOHUB_ENABLE_REDIS` 同核可插拔 Redis 7 热缓存与主体级分布式锁；`KmsProvider`（内置 `LocalMasterKeyProvider` + HTTP Cloud KMS）信封加密 + `MEMOHUB_ENABLE_ARCHIVE` 驱动的 S3/MinIO/COS `AES-256-GCM` 密文冷归档与透明解密回填（`POST /v1/spaces/{space_id}/archive`、`memohub archive`、`enterprise` Compose profile）。
  - **M2 被遗忘权与签名证书**：`POST /v1/subjects/{subject_id}/erasure` 支持 `dry_run` 预演与全链路擦除 + 主体 DEK 毁钥（Crypto-Shredding）+ 零残留回扫 + `HMAC-SHA256` 防篡改 `DeletionCertificate`（`GET /v1/erasure-requests`、`:verify` 及 `memory_erasure_certificate`）。
  - **M3 配额、成本与 Helm**：`GET/PUT /v1/tenants/{tenant_id}/quotas` 四维实时配额拦截（HTTP `429` + `Retry-After`）、`usage_ledger` 五类操作成本台账（`GET /v1/tenants/{tenant_id}/usage`）、受鉴权 `/metrics` 与零外部 subchart 的 `charts/memohub/` Helm Chart（当时 16 张双模对称表与 PG `FORCE RLS`，63 个 `StorageRepository` 对称方法，至 v1.2.0 演进至 25 张与 102 个方法）。
  - **M4 控制台与基准**：零构建 `/console`（支持 `?embed=1`）第 4 薄壳控制台与 128 题 `Q1–Q16` 基准（`evals/q1_q16_benchmark.json`）。
- **v0.3.0 认知深化与组织**：关系型 1–2 跳实体/因果轻图（`entities` & `memory_links`）+ 可选云端 Rerank（`MEMOHUB_ENABLE_RERANK`）；同可见性桶 `L2_observation` 异步归纳与夜间 `DreamWorker`（`MEMOHUB_DREAM_INTERVAL_S`）；有界只读 `/reflect` 与 `memory_reflect`；超长工具日志符号化卸载（`MEMOHUB_OFFLOAD_THRESHOLD_CHARS` / `refs/`）与 Mermaid 轻图视图（`format=mermaid` / `graph.md`）。
- **v0.2.0 结构化治理与多端薄壳**：双时间轴结构化槽位 `memory_slot` + HMAC 签名业务事件适配器；空间级审批流 `review_queue` 与一键撤回；零代码 OpenAI/Anthropic 透明 `memohub proxy`；独立第二供应商 Fixed Judge。
- **v0.1.0 核心底座**：SQLite ↔ PG16 双模同构；`WriteGuard` 45+ 规则密钥/中文 PII 脱敏与 Prompt Injection 拦截（`422`）；DB-backed `Per-User Buffer` 批抽 + 双层 MD5 去重 + UUID→整数映射；`mem://` L0–L2 与 `/compat/mem0/*`。

```text
memohub/
├── README.md / README_EN.md         # 中英双语开源说明展示页
├── INSTALL.md / CONTRIBUTING.md     # Agent-First 安装指南与贡献规范
├── DESIGN.md / AGENTS.md            # 企业设计系统契约与 8 条架构红线
├── pyproject.toml                   # Python 3.11+（memohub / memohub-api / memohub-mcp / memohub-proxy / memohub-bash）
├── Dockerfile / docker-compose.yml  # 非 root 容器与 Team/Enterprise named-volume 单栈编排
├── charts/memohub/                  # 零外部 subchart 生产级 Helm Chart（25 表 PG FORCE RLS）
├── site/                            # GitHub Pages 零构建官网展示页 + Archify 交互图 + 8 面板 /console 实景图
├── src/memohub/
│   ├── core/                        # 厚内核：写守卫、云端路由、多模态解析、密文附件、批抽、Dream、RTBF、配额、引擎
│   ├── storage/                     # 102 方法对称 StorageRepository（SQLite / PG16 + 001–012 迁移）
│   ├── api/                         # 薄壳：FastAPI /v1/* + /compat/mem0/* + /health + /metrics（67 路径 / 87 操作）
│   ├── console/                     # 第 4 薄壳：FastAPI /console 零构建 8 面板治理台（含附件与连接器）
│   ├── connectors/                  # 薄壳：纯 HTTP 外部同步连接器（watch / git / github / feishu，0 内核导入）
│   ├── mcp_server/                  # 纯 HTTP 薄壳 MCP Server（15 工具，支持 /mcp/{space_id}）
│   ├── proxy/                       # 零代码 OpenAI/Anthropic 透明 LLM Proxy（:8767）
│   └── adapters/                    # 零重依赖框架薄壳（AgentScope LongTermMemory）
├── packages/agent-plugin/           # Agent Plugins 1.0 便携包（mcp.json / mcp.team.json / SKILL.md）
├── plugins/                         # Claude Code / Cursor / Codex / OpenCode 原生 Fail-Open 薄壳
├── evals/                           # 192 题 Q1–Q24 默认基准（兼容 160 / 128 / 96 / 64 / 40 题 + MemoryBench）
└── docs/                            # OpenAPI 3.1 快照、发版验收报告、README 深浅矢量图
```

</details>

---

## 多端生态与外部同步

MemoHub 全部外围接入层与外部同步连接器均通过 **AST 静态薄壳门禁**（零抽取、零向量化、零直连 DB），任意端异常严格 Fail-Open，不拖慢主对话：

| 接入端 / 协议 / 连接器 | 形态与零侵入机制 | 接入入口 |
| :--- | :--- | :--- |
| **Claude Code** | 原生 Hook（`SessionStart / UserPromptSubmit / Stop`），零额外 Tool Call，Fail-Open | [`plugins/claude-code/README.md`](./plugins/claude-code/README.md) |
| **Cursor** | 纯标准库原生 Hook（`sessionStart / beforeSubmitPrompt / stop`），Windows UTF-8 兼容 | [`plugins/cursor/README.md`](./plugins/cursor/README.md) |
| **Codex CLI** | 原生 `notify` 回合捕获 + `[mcp_servers.memohub]` 配置模板 | [`plugins/codex/README.md`](./plugins/codex/README.md) |
| **OpenCode** | 零依赖原生 ESM 插件（native `fetch` + `AbortSignal.timeout`） | [`plugins/opencode/README.md`](./plugins/opencode/README.md) |
| **Agent Plugins 1.0** | 跨端便携包（Cursor / Antigravity / Codex / OpenCode / Claude Code），含 `SKILL.md` | [`packages/agent-plugin/README.md`](./packages/agent-plugin/README.md) |
| **MCP Server（15 工具）** | 支持 `stdio` 与带 Bearer/`mh_sk_` 鉴权的 `streamable-http`（含 `/mcp/{space_id}`），新增 `memory_read_attachment` & `memory_connector_status` | [`SKILL.md`](./packages/agent-plugin/skills/memohub-memory/SKILL.md) |
| **纯 HTTP 外部同步连接器** | `watch` 本地目录热监听、`ingest-git`、GitHub（ETag 304）与飞书（内存令牌刷新）；仅存 `env:<VAR>` 凭据引用，删源触发 `:tombstone` | [`INSTALL.md`](./INSTALL.md) |
| **CloudEvents 1.0 事件入口** | `POST /v1/spaces/{space_id}/events` 支持 `application/cloudevents+json` + HMAC 验签，自动建同桶 `CAUSAL` 因果边 | [`docs/openapi.json`](./docs/openapi.json) |
| **零代码 LLM Proxy** | 透明代理 OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages`，SSE 无损透传 | `uv run memohub proxy` |
| **Mem0 协议兼容 & AgentScope** | `/compat/mem0/*` 平滑迁移路由 + 零重依赖 AgentScope Python 适配器 | [`src/memohub/adapters/agentscope.py`](./src/memohub/adapters/agentscope.py) |

### CLI：人类运维 × Agent 机器契约

| 使用方式 | 常用命令 |
| :--- | :--- |
| **开发者日常运维与同步** | `memohub up --mode personal --with-mcp` · `memohub up --mode team` · `memohub watch <dir>` · `memohub ingest-git <repo>` · `memohub sync --provider github\|feishu` · `memohub proxy` |
| **Agent / CI 机器可读 JSON** | `memohub doctor --json`（脱敏诊断） · `memohub eval --diagnose --json`（192 题门禁+四桶归因） · `memohub eval-memorybench --benchmark longmemeval --json` · `memohub dream --json` · `memohub archive --json` · `memohub openapi` |

---

## 基准评测与验收

MemoHub 默认内置 **192 题中英双语 `Q1–Q24` 企业基准**（`evals/q1_q24_benchmark.json`，`v6.0.0`，完整覆盖基础记忆、双时间轴、四档 ACL、槽位/审批/Proxy、轻图/Dream/Reflect、冷归档/RTBF 证书/四维配额、RAG Grep/演化/心智模型/压缩/OTLP，以及 v1.2 新增的多模态附件与 25 表 RTBF、游标账本/本地监听/Git/`:tombstone`、CloudEvents 1.0 与 GitHub/飞书同步、`/console` 8 面板与 15 MCP 工具），同时 100% 向后兼容 `160 / 128 / 96 / 64 / 40` 五套历史基准：

| 基准集 | 通过率 | 越权泄露 | 擦除残留 | 关键实测亮点 | 验收报告 |
| :--- | :---: | :---: | :---: | :--- | :--- |
| **`Q1–Q24`（192 题，v1.2 默认）** | **192 / 192 (100%)** | **0** | **0** | 覆盖多模态附件、外部连接器、CloudEvents 1.0 与 25 表 RTBF | [v1.2.0 评测与全栈验收报告](./docs/reports/v1.2-eval-and-release-report.md) |
| **MIT MemoryBench（真机实测）** | **LongMemEval-S `3/3` · LoCoMo `2/2`** | **0** | **0** | `LongMemEval-S` `mean_token_f1 = 0.7692` (P95 `474.9 ms`)；`LoCoMo` `mean_token_f1 = 0.4274` (P95 `398.0 ms`) | [v1.2.0 评测与全栈验收报告](./docs/reports/v1.2-eval-and-release-report.md) |
| **多模态真机 E2E（VLM / ASR / MinerU）** | **VLM/ASR 全绿 · MinerU 批任务 `done`** | **0** | **0** | `qwen3-vl-plus` `6.90 s` (5 块) · `step-asr` `0.96 s` (6 块) · MinerU 批任务 `done`（本地 TUN 拦 CDN ZIP，15 单测全链覆盖）· RTBF `residual_blobs = 0` | [v1.2.0 评测与全栈验收报告](./docs/reports/v1.2-eval-and-release-report.md) |
| `Q1–Q20`（160 题，v1.1 兼容） | 160 / 160 (100%) | 0 | 0 | 画像 P95 `0.59 ms` · 召回 P95 `3.51 ms` | [v1.1.0 评测与云端全栈验收报告](./docs/reports/v1.1-eval-and-release-report.md) |
| `Q1–Q16`（128 题，v1.0 兼容） | 128 / 128 (100%) | 0 | 0 | 画像 P95 `0.58 ms` · 召回 P95 `3.87 ms` | [v1.0.0 评测与云端全栈验收报告](./docs/reports/v1.0-eval-and-release-report.md) |
| `Q1–Q12` / `Q1–Q8` / `Q1–Q5` | 96 / 64 / 40 (100%) | 0 | 0 | 历史版本全绿向后兼容 | [v0.3](./docs/reports/v0.3-eval-and-release-report.md) · [v0.2](./docs/reports/v0.2-eval-and-release-report.md) · [v0.1](./docs/reports/mvp-v0.1-pilot-and-eval-report.md) |

<details>
<summary><b>展开查看：评测、MIT MemoryBench、代码检查与 PostgreSQL 16 25 表 FORCE RLS 契约测试命令</b></summary>

<br/>

```bash
# 1. 默认 192 题 Q1–Q24 离线确定性回归评测 + 四桶诊断（evals/q1_q24_benchmark.json）
PYTHONUTF8=1 uv run memohub eval --diagnose --json

# 向后兼容历史基准集（160 / 128 / 96 / 64 / 40 题）与 MIT MemoryBench
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q20_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q16_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q12_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q8_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q5_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark longmemeval --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark locomo --json

# 2. 真机云端模型评测 / 独立第二供应商 Fixed Judge 语义评分（需在 .env 配置 MEMOHUB_JUDGE_API_KEY）
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live --judge --json

# 3. 导出 OpenAPI 3.1 快照、全仓库单测（0 warnings）与 Ruff 代码门禁
PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json
PYTHONUTF8=1 uv run pytest -v -W error
PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 4. 可选：PostgreSQL 16 + pgvector + 非超管 25 表 FORCE RLS 真机契约套件
PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" \
  uv run pytest -m postgres -v -W error
```

</details>

---

## 安全与参与贡献

> [!WARNING]
> **生产部署安全边界**：
> - `docker-compose.yml` 与 CLI 默认将全部服务端口绑定至 `127.0.0.1`。若需对外网或跨机房开放 API、`/console`、Streamable HTTP `/mcp` 或 `:8767` LLM Proxy，**务必部署在终止 TLS 的反向代理与内网访问控制之后**，并强制配置高熵 `MEMOHUB_API_KEY`、`MEMOHUB_KMS_MASTER_KEY` 与 `MEMOHUB_ERASURE_CERT_SIGNING_KEY`。
> - 所有主模型、多模态解析（VLM / MinerU / ASR）与外部连接器凭据仅存放于本地已被 `.gitignore` 忽略的 `.env`、Kubernetes `existingSecret` 或 GitHub Repository Secrets（连接器表仅持久化 `env:<VAR_NAME>` 引用）；使用 `uv run memohub doctor --json` 做脱敏自检，严禁在日志、PR 或代码中使用明文密钥。

### 参与贡献

欢迎通过 [Issues](https://github.com/Frank-zhu2000/memohub/issues) 反馈缺陷、讨论架构建议或提交 Pull Request！提交前请阅读：

- **[贡献指南 (`CONTRIBUTING.md`)](./CONTRIBUTING.md)**：本地开发、薄壳与连接器 AST 边界、测试门禁与 Conventional Commits 规范。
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
