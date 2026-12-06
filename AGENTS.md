# AGENTS.md — MemoHub 工程协作与架构守护规范

> 本文件是 **MemoHub（统一可治理记忆中台）** 仓库的强制性协作规则，所有参与开发、评审与测试的 Agent / Subagent 必须严格遵守。

---

## 1. 项目定位与 8 条不可违背架构红线

MemoHub 是面向 **多 Harness × 个人日常 × 团队协作 × 企业 Agent Infra** 的轻量化可治理记忆中台，核心范式为：**「同核双模」+「1 个厚内核 + 3 层薄壳」+「DB 唯一真相源 + 透明可读投影」**。

以下 8 条红线不可擅自推翻、弱化或加戏：

1. **同核双模（Single Core, Dual Profile）**
   - 同一套 Python 内核，Personal 模式单进程零外置依赖（`SQLite + sqlite-vec + jieba FTS5 + 本地 .md 投影`）；Team/Infra 模式切换环境变量直连 `PostgreSQL + pgvector + 中文 FTS/BM25 + RLS`。
   - **中文全文检索双库同构**：统一在 Python 层由 `jieba` 生成空格分隔的 `fts_tokens`，SQLite 写入 `FTS5(tokenize='unicode61')`，PostgreSQL 写入原生 `to_tsvector('simple', fts_tokens)` + GIN，禁止在官方 PG 镜像上强绑自定义编译的 `pg_jieba`。
2. **轻量净室自研**
   - 纯 Python 单栈（FastAPI + `StorageRepository` 抽象 + FastMCP），核心控制在精简可控规模。
   - **严禁**：Fork Hindsight 2.35 万行单文件、引入 Neo4j / FalkorDB 独立图库、引入 MemT 辅轨、引入 MemOS 参数记忆。
3. **强制云端小模型 + 商用 Embedding（禁止免向量降级）**
   - 统一走 OpenAI 兼容接口（如 DeepSeek / Qwen 抽取 + `bge-m3` / `Qwen3-Embedding` 向量化）。
   - 真实 `ModelRouter` 缺少 `MEMOHUB_LLM_API_KEY` 或 `MEMOHUB_EMBEDDING_API_KEY` 时必须抛出 `ConfigurationError` 快速失败，**严禁静默回退全 0 假向量或免向量降级**。
   - 自动化测试采用双轨制：默认使用确定性 `FakeRouter` + `httpx.MockTransport` 跑全量 TDD；真机 API 联调用例统一标记 `@pytest.mark.live`。
4. **「1 厚内核 + 3 薄壳（含第 4 Web 治理薄壳）」分层边界**
   - 厚内核：`src/memohub/core/` + `src/memohub/storage/` + `src/memohub/models.py`。
   - 通用薄壳：`src/memohub/mcp_server/` + `packages/agent-plugin/`（Agent Plugins 1.0）。
   - 体验薄壳：`plugins/claude-code/`（`SessionStart / UserPromptSubmit / Stop`，严格 Fail-Open，零额外 Tool Call）及多 Harness 原生薄壳（`plugins/cursor/`、`plugins/codex/`、`plugins/opencode/`、`src/memohub/adapters/`、`src/memohub/connectors/` 纯 HTTP 同步连接器）。
   - Infra 薄壳：`src/memohub/api/`（REST `/v1/*` + `/compat/mem0/v1/memories`）、`src/memohub/proxy/`（LLM Proxy）与 `src/memohub/console/`（FastAPI `/console` 零构建 8 面板 Web 治理薄壳）。
   - **硬禁区**：所有薄壳（Hook / Connector / MCP / SKILL / Proxy / Adapter / CLI / Web Console / REST 路由层）**严禁包含抽取、向量化、ACL 判断、分词或直接 SQL/DB 逻辑**，必须统一委派 `MemoHubEngine` 或纯 HTTP `/v1/*` API。
5. **DB 唯一真相源 + 透明可读投影**
   - 所有双时间轴（`valid_from/valid_to/recorded_at/expired_at/mentioned_at`）、四档 ACL、溯源（`memory_provenance`）、修订史（`memory_revisions`）与级联删除必须在 DB 事务中一致落库。
   - 通过 `mem://` 虚拟 URI 提供 L0/L1/L2 渐进读取；Personal 模式同步本地 `.md` 投影并支持校验回写；Team 模式严禁绕过 API 直接读写 `.md`。
6. **协议合规红线**
   - 仅净室借鉴 `OpenViking` 虚拟目录分层理念，**严禁复制任何 AGPL 代码**。
   - 严禁引入 `memt-1.0`（PolyForm NC）任何代码。
7. **版本范围红线（v0.1 / v0.2 / v0.3 / v1.0 / v1.1 / v1.2 已完成）**
   - **实线已完成（v0.1.0 – v1.0.0）**：双模存储、写入守卫、DB-backed `Per-User Buffer` 批抽 + MD5 去重 + UUID→整数映射、双时间轴 `as_of`、双层 User Profile 快路径、向量+中文 BM25 RRF 混合召回、`mem://` L0-L2 & MD 投影、四档 ACL/溯源/级联删除、MCP+Skill、Claude Code/Cursor/Codex/OpenCode 原生薄壳、`/compat/mem0`、结构化槽位 `memory_slot` + 业务事件适配器、团队审批流 `review_queue` + 一键撤回、轻量零代码 `LLM Proxy`、关系型 1–2 跳轻图 `entities` & `memory_links` + 可选云端 Rerank、同可见性桶 `L2_observation` + Dream 整理 + PG `FOR SHARE`、`Reflect` 逐层下钻问答、超长工具日志符号化卸载 `refs/*.md` + Mermaid 轻图视图、Redis 7 热缓存与分布式锁、KMS 信封加密 + S3/MinIO 密文冷归档、RTBF `dry_run` + DEK Crypto-Shredding + `HMAC-SHA256` 签名证书、四维配额与五类成本台账 + `/metrics` + Helm Chart、零构建 `/console` 第 4 薄壳与 128 题 `Q1–Q16` 基准。
   - **实线已完成（v1.1.0，M1–M4，22 张 PG `FORCE RLS` 表 / 86 个仓储方法 / 13 个 MCP 工具 / 59 路径 74 操作）**：
     - **M1（`v11-m1-rag-grep-and-recall-quality`）**：`task_type=rag_only` 资源切块与多标签、ACL 受控 `POST /v1/uri/grep`（含 ReDoS 防护）、零 LLM 意图与相对时间窗路由、`session_id` 去重与前缀差分、`memohub-bash` 跨平台虚拟文件 CLI、`memory_grep`。
     - **M2（`v11-m2-memory-evolution-and-mental-models`）**：混合双时间轴临时记忆过期、Dream 四动作演化 + `procedure` 轨道 + `:feedback` 调权、溯源级联撤回（`:invalidate` / `:forget`）、零 LLM 缓存心智模型（`/mental-models`）、实体别名与 `MEMOHUB_DECISION_MODEL_*`。
     - **M3（`v11-m3-compaction-console-ops-and-otel`）**：目标导向 `compact-context` + `memory_compact_context`、`/mcp/{space_id}` 挂载、空间级 API Key（`mh_sk_`）、人工编辑/回滚/批量重抽（+ `/console` 运维台）、S3 删除证明归档核验、零开销零 PII OTLP/Langfuse 追踪。
     - **M4（`v11-m4-benchmarks-diagnoser-and-release`）**：MIT MemoryBench 适配器（`eval-memorybench`）、四桶确定性失败归因诊断器（`eval --diagnose`）、160 题双语 `Q1–Q20` 默认基准、PyPI OIDC 发布流与 `v1.1.0` 发版验收。
   - **实线已完成（v1.2.0，M1–M4，25 张 PG `FORCE RLS` 表 / 102 个仓储方法 / 15 个 MCP 工具 / 67 路径 87 操作 / 15 标签 / 8 面板 `/console` / 192 题 `Q1–Q24`）**：
     - **M1（`v12-m1-multimodal-attachments`）**：纯 HTTP 可插拔多模态解析器（`VlmClient` / `MinerUClient` Cloud v4 & 自建 / `AsrClient` 零强制 `ffmpeg` / `MarkdownCodeParser`）、双模密文附件存储 `AttachmentBlobStore`（`./data/attachments` AES-256-GCM ↔ KMS 共享 DEK S3/MinIO）、`WriteGuard` 脱敏、`GET /v1/attachments/{id}/content`（篡改 `502`、毁钥 `410`）、`mem://.../attachments/` 与 25 表 RTBF 零残留。
     - **M2（`v12-m2-local-watch-git-and-cloudevents`）**：100% 纯 HTTP 同步连接器薄壳（`src/memohub/connectors/` AST 强制 0 内核/DB 导入）、`memohub watch <dir>`（热监听、敏感文件硬排除、SHA-256 增量同步、编辑清理、删源 `:tombstone`）、`memohub ingest-git <repo>`（Git 提交与跟踪文件增量同步）、CloudEvents 1.0（`application/cloudevents+json`、HMAC 验签、同可见性桶 `LinkType.CAUSAL` 因果边）。
     - **M3（`v12-m3-github-feishu-console-mcp`）**：`memohub sync --provider github|feishu`（GitHub Issues/PRs/Docs ETag 304 + 飞书 Drive/Wiki/Docx 内存 `tenant_access_token` 自动刷新、仅存 `env:<VAR>` 凭据引用）、第 14–15 个 MCP 工具（`memory_read_attachment` / `memory_connector_status`）与 `/console` 第 7–8 面板（`attachments` / `connectors`）。
     - **M4（`v12-m4-benchmarks-live-showcase-release`）**：192 题双语 `Q1–Q24` 默认基准（`evals/q1_q24_benchmark.json`，兼容 160/128/96/64/40）、多模态 VLM/MinerU/ASR 与 MIT MemoryBench（`LongMemEval-S` & `LoCoMo`）真机全绿验收、26/26 OpenSpec 规范、双语展示页与 `v1.2.0` 发版验收。
8. **同级只读参考库查阅原则**
   - 父目录 `..\` 下存放的参考源码库仅作只读参考，**必须按文件名/主题定点精准查阅，严禁全量递归扫描**，严禁修改父目录中任何非 `memohub` 文件。

---

## 2. 已拍板核心工程语义（不可漂移）

### 2.1 WriteGuard 分级处置
- **同步前置**：任何进入 `retain()` 的内容在落 L0 `memory_sources` 之前必须先经 `WriteGuard.inspect_and_redact()`。
- **密钥与中文 PII（45+ 规则）**：默认自动脱敏替换为 `[REDACTED_<TYPE>]`，记录 `pii_redacted=True` 与 `matched_rules` 审计后放行落 L0。
- **高置信 Prompt Injection**：默认硬拦截抛 `WriteBlockedError`（REST 映射为 HTTP `422`）；仅当 `MEMOHUB_BLOCK_PROMPT_INJECTION=false` 时降级为 `trust_level="untrusted"` 落库且不污染正常事实/画像。

### 2.2 Per-User Buffer 与双时间轴冲突失效
- **DB-backed 轻队列**：`POST /retain` 同步写 L0 `memory_sources`（含 `subject_id`、`operation_id`、`extract_status='pending'`、`occurred_at`），立即返回 `202 {operation_id}`；**禁止**在 `retain` 同步插入占位 L1 事实。
- **双层 MD5 去重**：
  1. L0 幂等：`(tenant_id, space_id, subject_id, content_hash)` 命中已有源时直接复用原 `source_id`（`deduplicated=True`），不重复入队。
  2. L1 事实去重：规范化文本 MD5 命中已有活跃事实时只 `proof_count += 1` + 追加 `memory_provenance`，不插重复行。
- **UUID → 整数映射防幻觉**：批抽 prompt 仅向 LLM 暴露既有活跃事实的 `1..N` 整数编号，后端严格校验索引范围后再映射回真实 UUID，忽略非法索引。
- **双时间轴语义**：
  - 冲突失效：旧事实设置 `valid_to = 新事实.valid_from`（事件时间）、`expired_at = utc_now()`（系统时间）、`status = 'invalidated'`、`version += 1`，并写入 `memory_revisions`。
  - 默认查询（`as_of is None`）：仅返回 `status = 'active' AND valid_to IS NULL`。
  - 历史回放（`as_of = T`）：返回 `status != 'deleted' AND valid_from <= T AND (valid_to IS NULL OR valid_to > T)`（包括在 `T` 之后才被 `invalidated` 的历史事实）。

### 2.3 四档 ACL 严格 SQL 下推 + PG RLS 双保险
所有检索、列举、溯源读取必须在 **SQL `WHERE` 层** 强制施加隔离（严禁全表查出后在 Python 补过滤）：
- **租户与空间隔离**：所有查询强制绑定 `tenant_id = ctx.tenant_id` 与 `space_id = space_id`；PostgreSQL 所有业务表额外开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`（基于 `current_setting('app.tenant_id', true)`），每个事务先执行 `SELECT set_config('app.tenant_id', %s, true)`。
- **四档可见性最小权限规则**：
  - `private`：仅 `item.user_id == ctx.user_id` 可见（**连 `admin`/`owner` 亦不可越权读取他人 `private` 记忆**）。
  - `agent`：仅 `item.agent_id == ctx.agent_id` 可见。
  - `team`：调用者为空间 `owner`、具有 `admin` 角色、或在 `memory_acl` 对该 `space_id` 具备有效读权限时可见。
  - `restricted`：仅调用者在 `memory_acl` 对该 `space_id` + 匹配 `item.uri_path` 前缀具备显式授权（或具有 `admin` 角色）时可见。

---

## 3. Windows 中文路径与运行环境铁律

本仓库位于含中文字符的 Windows 路径下，所有代码、测试、脚本与配置必须遵守：

1. **强制 UTF-8**：所有脚本、CLI、Hook、MCP 启动配置均显式设置 `PYTHONUTF8=1`；所有文件读写（`open` / `Path.read_text` / `Path.write_text`）必须显式传入 `encoding="utf-8"`。
2. **路径加双引号**：任何 shell / Hook / MCP 参数涉及路径一律加双引号。
3. **相对数据路径**：SQLite 数据库（`./data/memohub.db`）与本地 Markdown 投影（`./data/markdown_view`）默认使用相对路径，避免把中文绝对路径硬编码进配置。
4. **Docker 持久化**：`docker-compose.yml` 一律使用 Docker **named volume**（如 `memohub_pgdata`），严禁将中文宿主机目录作为 bind mount 挂入容器。

---

## 4. Python 工具链、代码风格与测试门禁

1. **依赖管理**：统一使用 `uv`（本地 `.python-version` 锁定 `3.12`，`pyproject.toml` 保持 `requires-python = ">=3.11"`）。**严禁使用全局 `pip install`**。
   - 同步环境：`uv sync --extra personal --extra team --extra dev`
   - 运行测试：`$env:PYTHONUTF8=1; uv run pytest -v`
   - 代码检查：`$env:PYTHONUTF8=1; uv run ruff check src tests`
2. **TDD 与 3 条硬门禁**：每个核心模块必须先写失败测试，再写最小实现，验证全绿后才能宣称完成。以下 3 类测试永远是 CI 必过门禁：
   - 跨租户与四档 ACL 越权召回率 **严格为 0**；
   - 级联删除（`cascade_erase_subject`）后 L0 / L1 / 向量 / FTS / 溯源 / 修订 / Profile 残留 **严格为 0**；
   - 双时间轴 `as_of` 回放精确命中历史有效事实、默认查询绝不返回已失效旧事实。
3. **安全与 PR 迭代提交纪律**：
   - **零明文凭据与免密 SSH 规范**：
     - **严禁提交 `.env`、`*.db`、`data/` 或任何明文 API Key、密码、私钥或真实服务器公网 IP**（含代码、测试、文档、PR 描述与临时脚本）。
     - **严禁在对话中索要或读取明文凭据**：不得对 `.env`、`~/.ssh/id_*`、`*.pem`/`*.key` 或敏感环境变量执行明文读取/回显；检查就绪状态须使用脱敏诊断命令（如 `uv run memohub doctor --json`）或仅输出变量名与布尔状态。
     - **远程服务器统一走 `~/.ssh/config` 免密别名**：联调远端主机、传输文件或建端口隧道一律使用原生 `ssh`/`scp`/`ssh -L` 配合用户本机 SSH 别名（如 `ssh -o BatchMode=yes memohub-cloud ...`），严禁在脚本中硬编码密码或擅自关闭服务器密码登录。
   - **PR Merged 迭代规范（自 v0.1.0 起强制）**：严禁直接向 `main` 推送变更；所有功能、修复与文档更新均须从最新 `main` 拉取独立分支（`feat/...` / `fix/...` / `docs/...` / `chore/...`），按 Conventional Commits 提交并通过本地 `pytest -v -W error`、`ruff check src tests plugins/claude-code/scripts` 与 GitHub Actions CI 全绿后，通过 `gh pr create` 发起 PR 并经审校后合并（`gh pr merge --squash --delete-branch`）。

---

## 5. 目录速查

```text
memohub/
├── AGENTS.md                        # 本文件（项目级协作与架构红线）
├── .python-version                  # 锁定本地 uv Python 3.12
├── pyproject.toml                   # 依赖、pytest/ruff 配置与脚本入口
├── docker-compose.yml               # Team/Infra PostgreSQL+pgvector（named volume）
├── docs/superpowers/plans/          # 分阶段可执行实施计划
├── src/memohub/
│   ├── config.py                    # 双模配置 Settings
│   ├── exceptions.py                # 领域异常（ConfigurationError / WriteBlockedError 等）
│   ├── models.py                    # 核心领域模型
│   ├── core/                        # 厚内核：guard / llm_router / buffer_worker / multimodal_parsers / attachment_store / engine / uri_projector
│   ├── storage/                     # 102 方法 StorageRepository + tokenizer + sqlite_repo + postgres_repo + 001–012 migrations/
│   ├── api/                         # 薄壳：FastAPI /v1/* + /compat/mem0/v1/* + /metrics（67 路径 / 87 操作）
│   ├── console/                     # 第 4 薄壳：零构建 8 面板 Web 治理台（含 attachments / connectors）
│   ├── connectors/                  # 薄壳：纯 HTTP 同步连接器（watch / git / github / feishu，AST 0 内核导入）
│   ├── proxy/                       # 薄壳：零代码 OpenAI/Anthropic 透明 LLM Proxy
│   └── mcp_server/                  # 薄壳：FastMCP 15 个纯 HTTP 工具转发（含 /mcp/{space_id}）
├── packages/agent-plugin/           # 薄壳：Agent Plugins 1.0（plugin.json + mcp.json + SKILL.md）
├── plugins/claude-code/             # 薄壳：Claude Code 原生 Hook（Fail-Open）
└── tests/                           # 单元测试、契约测试、集成测试与可选 live/postgres 套件
```
