# MemoHub MVP v0.1 Pilot 与评测验收报告

- **版本：** `0.1.0`
- **日期：** `2026-11-27`
- **核心架构：** 「同核双模（SQLite ↔ PostgreSQL）」+「1 厚内核 + 3 薄壳」+「DB 唯一真相源 + `mem://` 可读投影」
- **仓库关联契约：** [`docs/openapi.json`](../openapi.json) · [`evals/q1_q5_benchmark.json`](../../evals/q1_q5_benchmark.json) · [`docker-compose.yml`](../../docker-compose.yml) · [`README.md`](../../README.md)

---

## 1. 执行摘要与 MVP v0.1 完成矩阵（Week 1 – Week 4）

MemoHub MVP v0.1 已按架构规范完成全部实线能力交付与工程化封装。在当前构建主机（Windows 中文路径离线环境）下，**40 题双语 Q1–Q5 基准评测达成 `40 / 40 (100.0%)` 全通过**、**跨租户/四档 ACL 越权泄露 `acl_leakage_count = 0`**、**级联擦除残留 `erasure_residue_count = 0`**、全量回归测试零警告通过，静态代码检查 `ruff` 零错误。

| 阶段 | 核心交付模块 | 关键技术与治理能力 | 核心代码与验证资产 |
| --- | --- | --- | --- |
| **Week 1** | 厚内核地基、双模存储、写守卫与批抽队列 | `StorageRepository` 对称双实现（SQLite `sqlite-vec` + `jieba` FTS5 / PostgreSQL `pgvector` + `to_tsvector('simple', fts_tokens)` + `FORCE ROW LEVEL SECURITY`）；`WriteGuard`（60 条密钥/中文 PII 脱敏规则 + 8 条中英文 Prompt Injection 规则）；`ModelRouter` 缺 Key 抛 `ConfigurationError` 快速失败；DB-backed `ExtractionBufferWorker` + L0/L1 双层 MD5 去重 + UUID→整数映射防幻觉 + 双时间轴冲突失效 | `src/memohub/models.py`、`src/memohub/core/guard.py`、`src/memohub/core/llm_router.py`、`src/memohub/core/buffer_worker.py`、`src/memohub/storage/sqlite_repo.py`、`src/memohub/storage/postgres_repo.py`、`tests/test_sqlite_repo.py`、`tests/test_postgres_repo.py`、`tests/test_guard_and_router.py`、`tests/test_buffer_and_bitemporal.py` |
| **Week 2** | 预算召回、`mem://` 渐进浏览、Personal `.md` 投影与治理 API | 双语 Token 预算组装与超时降级（`recall_assembler.py`）；`mem://` L0/L1/L2 渐进下钻与 `as_of` 历史回放（`uri_projector.py`）；Personal 本地 `.md` 投影与校验回写（`POST /v1/personal/md/sync`）；四档 ACL SQL 下推（`private`/`agent`/`team`/`restricted`）；Subject 级联擦除（7 表 + 本地 `.md` 零残留） | `src/memohub/core/recall_assembler.py`、`src/memohub/core/uri_projector.py`、`src/memohub/core/engine.py`、`src/memohub/api/app.py`、`tests/test_recall_budget_and_filters.py`、`tests/test_uri_browsing.py`、`tests/test_personal_md_projection.py`、`tests/test_week2_acceptance.py` |
| **Week 3** | 三层薄壳接入与多 Harness 协同 | `mcp 2.x` 薄壳服务端（`stdio` + `streamable-http` Bearer 鉴权，5 工具）；Mem0 v1/v3 兼容路由（`/compat/mem0/*`）；Agent Plugins 1.0 便携包（`plugin.json` + `mcp.json` + `mcp.team.json` + `SKILL.md`）；Claude Code 原生 Fail-Open Hook（`SessionStart` / `UserPromptSubmit` / `Stop`）；薄壳 AST 隔离门禁 | `src/memohub/mcp_server/server.py`、`src/memohub/api/compat_mem0.py`、`packages/agent-plugin/`、`plugins/claude-code/`、`tests/test_mcp_server.py`、`tests/test_compat_mem0.py`、`tests/test_agent_plugin_package.py`、`tests/test_claude_code_hook.py`、`tests/test_week3_acceptance.py` |
| **Week 4** | 一键交付、OpenAPI 3.1、Compose 单栈、Q1–Q5 基准与 Pilot 压测 | 一键运维 CLI（`memohub up`/`doctor`/`openapi`/`eval`）；OpenAPI 3.1.0 同步快照（21 路径 / 26 操作 / 7 标签）；Team Docker Compose（命名卷 `memohub_pgdata`，零宿主机 bind mount）与非 root `Dockerfile`；40 题双语 Q1–Q5 基准集与离线/在线评测器；`RecallFilters(user_id, agent_id)` SQL 下推与 100 轮并发压测 + Pilot 验收 | `src/memohub/cli.py`、`Dockerfile`、`.dockerignore`、`docker-compose.yml`、`docs/openapi.json`、`evals/q1_q5_benchmark.json`、`src/memohub/eval_runner.py`、`tests/test_cli.py`、`tests/test_openapi_and_docker.py`、`tests/test_eval_benchmark.py`、`tests/test_week4_stress_and_pilot.py`、`tests/test_week4_acceptance.py` |

---

## 2. 环境自检与运行时就绪探测（`memohub doctor --json`）

在 Windows 中文工作区路径下开启 `PYTHONUTF8=1` 执行 `uv run memohub doctor --json`，实际采集结果如下（密钥与 PG 密码均已自动掩码/布尔化，无明文泄漏）：

| 检查项 | 实测值 | 说明 |
| --- | --- | --- |
| `python_version` | `3.12.14` | 与 `.python-version` 一致 |
| `utf8_mode` | `true` | Windows 中文路径与 stdio 强制 UTF-8 |
| `mode` | `personal` | 默认配置 Profile |
| `sqlite_vec_loadable` / `sqlite_vec_version` | `true` / `v0.1.9` | 嵌入式向量检索可用 |
| `jieba_installed` / `mcp_installed` | `true` / `true` | 中文分词与 `mcp 2.x` 薄壳就绪 |
| `psycopg_installed` / `pgvector_installed` | `true` / `true` | Team PG 驱动已通过 `--extra team` 安装 |
| `docker_available` | `false` | 本机未安装/未启用 Docker CLI |
| `llm_api_key_configured` / `embedding_api_key_configured` | `false` / `false` | 本机未配置 `.env` 云端真实 Key |
| `team_api_key_configured` | `false` | Team Bearer Token 未设置 |
| `sqlite_path` / `md_export_dir` | `./data/memohub.db` / `./data/markdown_view` | 相对路径，符合 Windows 路径规范 |
| `postgres_dsn_redacted` | `postgresql://memohub:***@127.0.0.1:5432/memohub` | 密码强制脱敏为 `***` |
| `missing_requirements` | `["MEMOHUB_LLM_API_KEY", "MEMOHUB_EMBEDDING_API_KEY"]` | `ready_for_mode = false`（缺真实云端 Key 时拒绝盲目放行） |

---

## 3. 40 题双语 Q1–Q5 基准评测实测结果（`memohub eval --json`）

评测集位于 `evals/q1_q5_benchmark.json`（`dataset_version = 1.0.0`，共 40 道中英双语用例，5 大维度各 8 题）。离线 CI 模式通过 `BenchmarkRouter` 驱动真实的 `MemoHubEngine` → `WriteGuard` → `ExtractionBufferWorker` → `SqliteRepository`（`sqlite-vec` + `jieba` FTS5）→ `UriProjector` 全链路执行。

### 3.1 硬性验收门禁实测总览（`mode = offline`）

| 验收门禁指标 | 实测结果 | 目标阈值 | 状态 |
| --- | --- | --- | --- |
| 总体通过率（Pass Rate） | **40 / 40 (100.0%)** | `100.0%` | **PASS** |
| 跨租户 / ACL 越权泄露计数（`acl_leakage_count`） | **0** | `0` | **PASS** |
| 级联擦除残留计数（`erasure_residue_count`） | **0** | `0` | **PASS** |
| 画像快路径读取延迟（`profile_p50_ms` / `profile_p95_ms`） | **P50 = 0.084 ms / P95 = 0.151 ms** | `P95 < 50.0 ms` | **PASS** |
| 混合检索召回延迟（`recall_p50_ms` / `recall_p95_ms`） | **P50 = 1.764 ms / P95 = 2.228 ms** | `P95 < 500.0 ms` | **PASS** |
| 综合门禁判定（`gates_passed`） | **`true`** | `true` | **PASS** |

### 3.2 Q1–Q5 分类通过率明细

| 评测维度 | 覆盖能力边界 | 通过数 | 总题数 | 通过率 | `acl_leakage_count` | `erasure_residue_count` |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `Q1_preference` | 长期偏好、工程约定、双语术语、L0+L1 MD5 去重与 `proof_count` 强化、`fact_types` SQL 过滤 | 8 | 8 | 100.0% | 0 | 0 |
| `Q2_update` | 地址/包管理器/Web 框架/数据库/编辑器/角色/部署目标/告警渠道更新与旧事实自动失效（`invalidated`） | 8 | 8 | 100.0% | 0 | 0 |
| `Q3_temporal` | T1/T2/T3 多阶段双时间轴 `recall(as_of)` 与 `browse_uri(as_of)` 半开区间 `[valid_from, valid_to)` 历史回放、中英文相对时间锚定与人工失效审计 | 8 | 8 | 100.0% | 0 | 0 |
| `Q4_profile_uri_guard` | 双层 UserProfile 快路径、`mem://` L0/L1/L2 渐进下钻、Personal `.md` 投影回写、Frontmatter/路径穿越拦截、中文 PII/密钥脱敏与 Prompt Injection 拦截/降级隔离 | 8 | 8 | 100.0% | 0 | 0 |
| `Q5_acl_and_erasure` | `private` 防 `admin` 越权、`team` 空间授权、`restricted` URI 前缀精确授权、`agent` 隔离、跨租户同名 `user_id` 零串租户、越权擦除拒绝与 7 表 + `.md` 零残留擦除 | 8 | 8 | 100.0% | 0 | 0 |

---

## 4. Personal & Team 双模 Pilot 演练与并发压测实证

### 4.1 多端接入与 Personal / Team 端到端 Pilot 闭环

通过 `tests/test_week3_acceptance.py` 与 `tests/test_week4_stress_and_pilot.py` 在真实 ASGI / `uvicorn` / UTF-8 子进程与 SQLite WAL 环境下完整验证了以下 Pilot 旅程：

1. **Claude Code Hook 跨会话注入与零额外 Tool Call**（`plugins/claude-code/scripts/memohub_hook.py`）：
   - `Stop` 钩子以 UTF-8 子进程读取中文 JSONL 会话日志尾部并异步 `POST /v1/spaces/{space_id}/retain` 返回 `202`（L0 `memory_sources` 落库且 `extract_status='pending'`，未触发 flush 前召回返回空，严守异步缓冲边界）。
   - 新会话 `SessionStart` 注入 `<memohub_profile>`，随后 `UserPromptSubmit` 自动注入 `<memohub_recall>`（含 `mem://` URI）；服务不可达或非法 URL scheme（如 `file://`）时严格 Fail-Open（退出码 `0`、标准输出为空）。
2. **MCP 2.x 与 Agent Plugins 1.0 跨端共享**（`src/memohub/mcp_server/server.py`、`packages/agent-plugin/`）：
   - 同时通过 `stdio` 内存流与真实 HTTP `Streamable HTTP`（`/mcp`）验证 5 个标准工具（`memory_profile` / `memory_recall` / `memory_retain` / `memory_browse` / `memory_forget`），Team 模式开启 `MEMOHUB_API_KEY` 时未携带 `Authorization: Bearer` 请求一律返回 `401`。
   - 跨端验证：`cursor-mcp` / `codex-http` 写入的记忆经缓冲抽取后，Claude Code 下一轮 `UserPromptSubmit` 即可命中。
3. **Personal `.md` 透明投影与人工编辑安全回写**（`test_personal_and_team_end_to_end_pilot_workflow`）：
   - Alice 写入编码偏好与当前任务并 flush，磁盘生成 `personal/alice/persona.md` 与 `memories/preference.md`。
   - 模拟用户在 `persona.md` 手工新增“编码风格”与手机号 `13900139000`，调用 `POST /v1/personal/md/sync` 后，系统经 `WriteGuard` 自动脱敏为 `139****9000`（`pii_redacted=True`, `matched_rules=["cn_mobile"]`）并回写数据库与渲染文件，明文手机号零落库。
4. **Team 共享空间 `team:eng` 四档 ACL 与 `/compat/mem0` 兼容协议**：
   - `boss` 在 `team:eng` 写入 `team` 级规范与 `restricted` 级 P0 事故（`mem://team/eng/incidents/p0-2026.md`），仅授予 `alice` 两个前缀读权限、授予 `bob` `mem://team/eng/conventions/` 读权限（`test_personal_and_team_end_to_end_pilot_workflow`）。
   - 实测 `bob` 可召回团队规范，但在 `recall`、`GET /v1/memories/{id}`（返回 `404`）与 `GET /v1/uri/read`（L2 事故目录）均**严格无法窥见** `restricted` 事故（`test_personal_and_team_end_to_end_pilot_workflow`）；此外，`alice` 在 `team:eng` 内的 `private` 条目对 `bob` 的隔离亦由 `test_shared_space_mem0_search_pushes_user_and_agent_filters_before_top_k` 验证（即使 `bob` 显式指定 `filters={"user_id": "alice"}, top_k=10` 也绝不召回 `alice` 的 `private` 记忆）。
   - 通过 `/compat/mem0/v3/memories/search/`（`test_shared_space_mem0_search_pushes_user_and_agent_filters_before_top_k`）验证 `RecallFilters(user_id, agent_id)` SQL `WHERE` 下推：在 `bob` 存在 10 条高相似度条目的 `team:eng` 空间中，指定 `filters={"user_id": "alice"}, top_k=2` 准确返回 `alice` 的 2 条记录而不被 `top_k` 饥饿截断。
5. **Subject GDPR 级联擦除与隔离保留**：
   - Alice 调用 `DELETE /v1/subjects/alice/erasure` 后，返还擦除计数（`items == 3`、`profiles >= 1`、`md_files >= 4`），`personal/alice` 本地目录彻底删除，SQLite `memory_vec` 与 `memory_fts` 残留严格为 `0`；同时 `boss` 在 `team:eng` 的受限事故记录保持完好（`200 OK`）。

### 4.2 100 轮双语突发写入、并发读写压测与 HTTP 端到端延迟实测

| 压测 / 基准场景 | 样本与并发负载 | 实测延迟（P50 / P95 / Max） | 门禁与结果 |
| --- | --- | --- | --- |
| 100 轮双语突发写入去重（`test_100_turn_bilingual_burst_and_concurrent_read_write_stress`） | 中文路径下 60 条独特中英双语 + 20 条 L0 精确重复 + 20 条 L1 空白/大小写变体 | — | L0 `deduplicated=True` 命中 20/20；L1 强化 `proof_count >= 2` 命中 20/20；最终精确保留 **60** 条唯一活跃事实，SQLite WAL 零锁死 |
| 并发混合读写压测（同上测试） | 40 并发 `get_profile` + 30 并发 `recall` + 10 并发 `retain` + 4 并发 `invalidate` 交错执行 | `get_profile (n=40)`: **P50=0.06ms / P95=0.08ms / Max=0.09ms**<br>`recall (n=30)`: **P50=1.02ms / P95=1.43ms / Max=1.45ms** | 0 异常、0 私有泄露、`P95 < 50ms / 500ms` **PASS** |
| HTTP `TestClient` 端到端延迟门禁（`tests/test_week2_acceptance.py`） | 50 条双语语料下 40 次连续 `GET /profile` + 30 次连续 `POST /recall (budget_tokens=1024)` | `get_profile (n=40)`: **P50=5.32ms / P95=8.41ms / Max=11.28ms**<br>`recall (n=30)`: **P50=9.28ms / P95=10.16ms / Max=11.95ms** | `P95 < 50ms / 500ms` **PASS** |

---

## 5. 架构 8 条红线与 AST 薄壳边界合规核验

对照 `AGENTS.md` §1 定义的 **8 条不可违背架构红线（8 Red Lines）**，MVP v0.1 逐项合规情况如下：

| # | 架构红线 | 合规状态 | 仓库实证依据 |
| --- | --- | --- | --- |
| 1 | **同核双模（Single Core, Dual Profile）** | **合规** | `SqliteRepository` 与 `PostgresRepository` 共用同一套 `StorageRepository` 契约与 `tests/storage_contract.py`；中文检索统一在 Python 层由 `jieba` 生成 `fts_tokens`，SQLite 写 `FTS5(unicode61)`，PG 写原生 `to_tsvector('simple', fts_tokens)` + GIN |
| 2 | **轻量净室自研** | **合规** | 纯 Python 单栈（FastAPI + Pydantic v2 + `mcp` + `jieba`）；零 Hindsight 2.35 万行 Fork、零 Neo4j / FalkorDB、零 MemT / MemOS |
| 3 | **强制云端小模型 + 商用 Embedding（禁止免向量降级）** | **合规** | `ModelRouter` 缺失 `MEMOHUB_LLM_API_KEY` 或 `MEMOHUB_EMBEDDING_API_KEY` 立即抛出 `ConfigurationError`（见 `tests/test_guard_and_router.py` 与 `tests/test_eval_benchmark.py`）；离线测试与离线 `eval` 显式注入 `FakeModelRouter` / `BenchmarkRouter` |
| 4 | **「1 厚内核 + 3 薄壳」分层边界** | **合规** | AST 门禁自动化验证 `src/memohub/cli.py`（`test_week4_acceptance.py::test_cli_thin_shell_ast_boundary`）、`src/memohub/mcp_server/`、`src/memohub/api/compat_mem0.py` 与 `plugins/claude-code/scripts/memohub_hook.py`（`test_week3_acceptance.py::test_week3_thin_shell_architecture_boundary_ast_gate`）均零直接导入 `memohub.storage` / `memohub.core` / `psycopg` / `jieba` 且 Hook 仅用 Python 标准库 |
| 5 | **DB 唯一真相源 + 透明可读投影** | **合规** | 所有双时间轴、`memory_provenance`、`memory_revisions`、四档 ACL 与级联擦除均在 DB 事务中原子落库；Personal `.md` 投影回写经 `UriProjector` 校验与 `WriteGuard` 脱敏后再入库 |
| 6 | **协议合规红线** | **合规** | 仅净室借鉴 `mem://` 分层组织理念，零复制任何 `OpenViking`（AGPL）或 `memt-1.0`（PolyForm NC）代码 |
| 7 | **MVP v0.1 范围红线** | **合规** | 严格交付实线范围能力，未提前引入 `memory_slot`、业务事件适配器、LLM Proxy、实体轻图、Reflect、Dream、`review_queue` 等 v0.2+ 虚线模块 |
| 8 | **同级只读参考库原则** | **合规** | 所有实现与修改严格限定在 `memohub/` 仓库内部，未改动父目录任何参考源码 |

### 全量测试与代码质量门禁实测

- `uv run pytest -v -W error`：**`175 passed, 2 skipped`**（0 warnings；2 个跳过用例分别为受环境条件保护的 `@pytest.mark.live` 与 `@pytest.mark.postgres`，详见第 6 节说明）。
- `uv run ruff check src tests plugins/claude-code/scripts`：**`All checks passed!`**（0 errors）。

---

## 6. 环境边界诚实披露与真机验证 Runbook

### 6.1 当前构建环境边界（Offline vs. Live）

为确保验收结论 100% 基于真实观测证据，特此明确披露当前构建主机的运行环境边界：

1. **离线 SQLite + 确定性路由替代真机云端 API**：本机未配置真实的 `MEMOHUB_LLM_API_KEY` 与 `MEMOHUB_EMBEDDING_API_KEY`（`.env` 不存在，`memohub doctor --json` 报告 `ready_for_mode = false`），因此 `memohub eval` 与自动化测试使用确定性离线测试替身 **`FakeModelRouter`** / **`BenchmarkRouter`** 与 `httpx.MockTransport` 驱动真实 `MemoHubEngine` + `SQLite` + `sqlite-vec` (`v0.1.9`) + `jieba` FTS5 执行。`tests/test_guard_and_router.py::test_model_router_live_smoke`（`@pytest.mark.live`）在本次运行中按预期 **SKIPPED**，**未捏造任何云端实测响应或延迟数据**。
2. **PostgreSQL 契约由 `_FakePool` 与 DDL 静态校验替代真机 Docker 实例**：本机未安装 Docker CLI（`docker_available = false`）且未提供运行中的 PostgreSQL 实例（`MEMOHUB_TEST_POSTGRES_DSN` 未设置），因此 `tests/test_postgres_repo.py` 中的 `PostgresRepository` 查询构造、SQL 参数下推、`SELECT set_config('app.tenant_id', %s, true)` 事务注入与错误映射均通过内存模拟连接池 **`_FakePool`** 检验，迁移脚本 `src/memohub/storage/migrations/postgres/001_init.sql`（含 `ENABLE/FORCE ROW LEVEL SECURITY`）通过静态 SQL 断言检验；`tests/test_postgres_repo.py::test_postgres_live_contract_suite`（`@pytest.mark.postgres`）按预期 **SKIPPED**。
3. **Windows 中文路径兼容实证**：全部 175 个通过用例与 40 题 `memohub eval` 均直接运行于 Windows 中文路径工作区并显式启用 `PYTHONUTF8=1`，所有文件读写均显式指定 `encoding="utf-8"`。

### 6.2 真机 PostgreSQL 与云端模型联调 Runbook

在已安装 Docker Compose 与配置真实云端 API Key 的目标环境中，按以下可直接复制的命令即可执行全真机验收：

```powershell
# 1. 开启 Windows 终端 UTF-8（Linux/macOS 可省略或保持 UTF-8 locale）
$env:PYTHONUTF8=1

# 2. 准备真实环境变量（填入 MEMOHUB_LLM_API_KEY / MEMOHUB_EMBEDDING_API_KEY / MEMOHUB_API_KEY）
Copy-Item .env.example .env

# 3. 启动 Team 单栈容器（pgvector/pgvector:pg16 + memohub-api，仅使用命名卷 memohub_pgdata）
docker compose up -d
# 若同时启动容器化 Streamable HTTP MCP 网关：
docker compose --profile mcp up -d

# 4. 运行真机 PostgreSQL + pgvector + FORCE RLS 存储契约测试（消除 postgres skipped）
$env:MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub"
uv run pytest -m postgres -v -W error

# 5. 运行真机云端小模型 + 商用 Embedding 探活与 40 题全链路实测（消除 live skipped）
$env:MEMOHUB_RUN_LIVE="1"
uv run pytest -m live -v -W error
uv run memohub eval --live
```

Linux / macOS（Bash / zsh）等效命令：

```bash
export PYTHONUTF8=1
docker compose up -d
MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" uv run pytest -m postgres -v -W error
MEMOHUB_RUN_LIVE=1 uv run pytest -m live -v -W error
MEMOHUB_RUN_LIVE=1 uv run memohub eval --live
```

---

## 7. 真机云端联调与 GitHub Actions CI 实测验收记录（v0.1.0 → PR #1 / PR #2）

在完成离线基准基线后，团队进一步通过 GitHub Actions CI、云端 Ubuntu + Docker 环境以及真实 OpenAI 兼容小模型 + 本地 1024 维 `BAAI/bge-m3` ONNX 服务，对所有核心路径进行了真机实测验收（下述所有实测项均不含任何明文密钥、公网 IP 或密码）：

### 7.1 GitHub Actions 3 路自动化 CI 门禁（PR #1 已合并）

- 工作流配置：[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)
- **Job 1 (`lint-unit-eval`)**：`ruff check src tests plugins/claude-code/scripts`、`pytest -v -W error`、`memohub eval --json` 全绿通过。
- **Job 2 (`postgres-rls-contract`)**：在 `pgvector/pgvector:pg16` 容器中以非超级用户角色（`NOSUPERUSER NOBYPASSRLS`）运行 `pytest tests/test_postgres_repo.py -m postgres -v -W error`，实测 `FORCE ROW LEVEL SECURITY` 跨租户隔离、四档 ACL SQL 下推、双时间轴 `as_of` 与级联擦除 0 残留全通过。
- **Job 3 (`docker-team-image`)**：构建 `--extra team` 生产镜像并验证隔离环境无 `sqlite-vec` 依赖干净启动与 `memohub doctor --mode team` 就绪。

### 7.2 云端 PostgreSQL (`pgvector 0.8.7` + `FORCE RLS`) 与 Team Docker 实机验证

- **云端 PG 存储契约实测**：在 4 vCPU / 3.6 GiB RAM 云服务器部署 `pgvector/pgvector:pg16`（仅绑定 `127.0.0.1:5432`，使用命名卷 `memohub_pgdata`，启用 `vector 0.8.7` 及非超级用户 `memohub_app`），通过安全隧道实测 `tests/test_postgres_repo.py::test_postgres_live_contract_suite` **`PASSED (16.29s)`**。
- **云端 Team 镜像构建与 API 验收**：
  - `Dockerfile` 移除对 `ghcr.io` 的强依赖并支持通过 `PIP_INDEX_URL` / `UV_DEFAULT_INDEX` 构建参数切换 PyPI 镜像，同时 `uv.lock` 规范回标准 `https://pypi.org/simple`；实测云端冷构建耗时 **`24.0s`**（缓存复用 **`0.2s`**）。
  - 容器内 `memohub doctor --mode team --json` 报告 `ready_for_mode = true`、`pgvector_installed = true`、`sqlite_vec_loadable = false`。
  - 实机接口验收全部通过：`GET /health`（`200`, `mode=team`）、`GET /docs`（`200`）、无 Token 访问返回 **`401`**、跨用户写画像返回 **`403`**、Bearer 鉴权下 `PUT/GET /profile` 落库 PostgreSQL 成功、`POST /retain` 中文手机号自动脱敏返回 **`202`**（`pii_redacted=true`, `matched_rules=["cn_mobile"]`）、`DELETE /v1/subjects/{id}/erasure` 级联擦除后画像归空。
  - **资源占用实测**：`memohub-postgres` 常驻内存 **`38.03 MiB`**，`memohub-api` 常驻内存 **`108.9 MiB`**，整套 Team 栈合计仅 **`146.9 MiB`**。

### 7.3 真实云端小模型 + 本地 `BAAI/bge-m3` (1024 维) 全链路真机实测

- **模型组合**：云端 OpenAI 兼容抽取模型（StepFun `step-3.5-flash` / `step-3.7-flash`，配合 `MEMOHUB_LLM_REASONING_EFFORT=low`）+ 本地 `BAAI/bge-m3` ONNX OpenAI 兼容服务（1024 维，中英跨语言余弦相似度实测 `0.8307`）。
- **真机探活（`pytest -m live -v -W error`）**：`tests/test_guard_and_router.py::test_model_router_live_smoke` 实测 **`PASSED`（`7.96s` – `8.03s`）**。
- **Team 模式云端 PG + 真实模型全链路 E2E**：
  - 写入 T1 中文事实（含明文手机号 `13800138000`）→ `WriteGuard` 脱敏为 `138****8000` → 真实模型抽取 3 条中文原子事实并经 1024 维 `bge-m3` 写入云端 `pgvector(1024)`；
  - 写入 T2 变更事实（上海搬至北京）→ 真实模型自动输出 `supersedes_indices` 触发旧事实双时间轴失效；
  - 默认当前召回（**`217.9 ms`**）精确命中北京并排除旧上海常驻事实，历史回放 `as_of=2026-03-01`（**`253.2 ms`**）精确命中上海，跨租户查询受 `FORCE RLS` 阻断返回 **`0`** 条，画像快路径 **`44.6 ms`**，级联擦除后 7 表零残留（`post_erasure_items = 0`）。
- **Q1–Q5 真机代表集探测（每类首题，共 5 题）**：
  - `Q1-01` / `Q2-01` / `Q3-01` 全通过（真实 `bge-m3` 召回延迟 **`95.6 ms – 208.3 ms`**，远低于 `500 ms` 门禁；画像延迟 **`0.029 ms – 0.116 ms`**）；
  - `Q4-01` 与 `Q5-01` 实测 **`acl_leakage_count = 0`**、**`erasure_residue_count = 0`**，仅因生成式大模型对原句做了自然语义改写（如将 `Python + TypeScript` 拆写、去掉 `PRIVATE_SALARY_NOTE` 英文标签前缀）而未命中离线精确子串断言。
- **由真机联调驱动沉淀的代码加固**：
  1. `ModelRouter._create_async_client()` 兼容 Windows `NO_PROXY` 中 `::1/128` CIDR 条目并直连回环地址（PR #1）；
  2. PostgreSQL `001_init.sql` 兼容非超级用户角色的 `vector` 扩展检查，Windows `psycopg3` 异步测试适配 `SelectorEventLoop`（PR #1）；
  3. `_EXTRACTION_SYSTEM_PROMPT` 显式增加原语言保留约束（防止云端模型将中文事实自动翻译为英文），并支持可配置 `MEMOHUB_LLM_TIMEOUT_S`、`MEMOHUB_EMBEDDING_TIMEOUT_S`、`MEMOHUB_LLM_REASONING_EFFORT` 及 `fact_type` 枚举别名容错归一化（PR #2）；
  4. `Dockerfile` 移除 `ghcr.io` 强依赖并支持自定义 PyPI 镜像构建参数，`uv.lock` 统一锁定标准 `pypi.org`（PR #2）。

---

## 8. 交付物清单索引（相对路径）

- [`README.md`](../../README.md) — 双模快速启动、一键 CLI、Team Compose 与评测/Lint 指南
- [`docs/openapi.json`](../openapi.json) — 同步自 `app.openapi()` 的 OpenAPI 3.1.0 契约快照（21 路径 / 26 操作）
- [`docker-compose.yml`](../../docker-compose.yml) / [`Dockerfile`](../../Dockerfile) / [`.dockerignore`](../../.dockerignore) — Team/Infra 容器化单栈打包
- [`evals/q1_q5_benchmark.json`](../../evals/q1_q5_benchmark.json) / [`src/memohub/eval_runner.py`](../../src/memohub/eval_runner.py) — 40 题双语 Q1–Q5 基准数据集与评测执行器
- [`src/memohub/cli.py`](../../src/memohub/cli.py) — 一键运维薄壳 CLI（`up` / `doctor` / `openapi` / `eval`）
- [`tests/test_week4_acceptance.py`](../../tests/test_week4_acceptance.py) — Week 4 交付完整性、OpenAPI 同步、CLI AST 边界与卫生门禁
