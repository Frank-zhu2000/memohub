# Design

## Context

在 M1（结构化槽位与签名事件）、M2（审批队列与一键撤回）与 M3（零代码 LLM Proxy 与 4 套多端薄壳）全部落地之后，MemoHub v0.2 需要完成端到端质量闭环与 `v0.2.0` 正式发版。现有 `src/memohub/eval_runner.py` 仅支持 Q1–Q5 40 题及 7 表擦除检查，缺少对 v0.2 新能力（Q6–Q8）与独立云端 Judge 语义打分的覆盖。

## Goals / Non-Goals

**Goals:**
- 新增 64 题中英双语基准集 `evals/q1_q8_benchmark.json`（保留原 40 题 `q1_q5_benchmark.json` 兼容），覆盖 Q1–Q8 全部核心与治理能力，并将其设为 `memohub eval` 默认数据集与 CI 硬门禁；
- 将 `eval_runner.py` 的擦除残留核验 `_count_erasure_residue()` 补全至 9 张表（增加 `memory_slots` 与 `review_queue`）及 Personal `.md` 投影；
- 实现严格防自评的独立 Fixed Judge（`MEMOHUB_JUDGE_API_KEY` / `MEMOHUB_JUDGE_BASE_URL` / `MEMOHUB_JUDGE_MODEL`），缺失配置快速抛 `ConfigurationError`，并叠加硬门禁（越权=0、残留=0、确定性断言 100%、Judge 均分 `>= 0.85`）；
- 通过 `ssh -o BatchMode=yes memohub-cloud` 完成云端 PostgreSQL 16 + pgvector + `FORCE RLS`（含 `001`–`003` 全迁移）、Docker 镜像与真实云端模型/Judge 复验，产出 `docs/reports/v0.2-eval-and-release-report.md`，升版至 `0.2.0` 并打标签 `v0.2.0`。

**Non-Goals:**
- 不新增任何数据库表、SQL 迁移文件或业务 API 端点（复用 M1–M3 既有双库 9 表结构与薄壳 AST 边界）；
- 不依赖单一外部榜单（如 LoCoMo）替代 MemoHub 自研治理/隔离/双时间轴/槽位/审批/Proxy 场景评测；
- 不实现任何 v0.3–v1.0 特性。

## Decisions

### 1. 存储、并发与薄壳架构边界确认
- **决策**：M4 不修改 SQLite/PostgreSQL DDL 或事务/CAS 锁实现；仅扩展 `src/memohub/eval_runner.py` 的只读核验逻辑与评测动作（`set_slot`、`get_slot`、`ingest_event`、`update_space_config`、`review_list`/`approve`/`reject`/`cancel`/`retract`、`proxy_chat`），从而在端到端基准中真实验证 M1 的 CAS `409`、M2 的审批原子性/撤回回滚与 M3 的 Proxy SSE/Fail-Open/SSRF 防护。
- **9 表擦除核验**：`_count_erasure_residue()` 扩展检查 `memory_slots` 与 `review_queue`（按 `tenant_id` / `space_id` / `subject_id`），确保 `erasure_residue_count == 0` 覆盖全部 9 表。
- **CLI 薄壳边界**：`src/memohub/cli.py` 仅在 `_cmd_eval` 中延迟导入 `memohub.eval_runner`（维持现有零 `memohub.core`/`memohub.storage`/驱动顶层导入的 AST 约束），并新增 `--judge` 开关与 `memohub doctor` 中可选的 `judge_api_key_configured` / `judge_model_configured` 脱敏只读诊断字段（绝不回显明文密钥）。

### 2. 64 题 Q1–Q8 基准集设计（`evals/q1_q8_benchmark.json`）
- **Q1–Q5（40 题）**：完整继承 `evals/q1_q5_benchmark.json` 的 40 道已验证中英双语用例（保持 ID 与断言不变），保证回归零退化；
- **Q6_slots_and_events（8 题）**：覆盖槽位创建与 CAS 递增、过期版本 `409`、带点号槽位键 + 双时间轴 `as_of` 回放、槽位四档 ACL（含 `admin` 不可读他人 `private` 槽位）、预算受限时槽位最高优先级召回、HMAC-SHA256 签名业务事件（`order`/`ticket`/`github_ci`）原子落库与幂等去重、非法签名 `401`/非法载荷 `422`、含槽位主体 9 表擦除零残留；
- **Q7_review_and_retract（8 题）**：覆盖空间 `review_policy` 策略配置与非管理员 `403`、待审提案零索引污染隔离、`review_policy=all` 下 `private` 普通记忆豁免与私有槽位提案对 `admin` 不可见、对话抽取 `S1..SK` 槽位冲突提案不覆写槽位、审批物化后立即可召回 + 重复审批 `409`、槽位版本漂移触发 CAS `409`、一键 `retract` 记忆失效与槽位前值精确恢复（漂移时 `409`）、含 `review_queue` 主体 9 表擦除零残留；
- **Q8_proxy_and_fail_open（8 题）**：使用内存 `ASGITransport`（真实 MemoHub Core）+ `httpx.MockTransport`（模拟 OpenAI/Anthropic 上游）覆盖 OpenAI 非流式与 SSE 流式分块透传+前置注入+后置 `retain`、Anthropic SSE 流式透传+注入+`retain`、MemoHub 离线时 100% Fail-Open、MemoHub 慢响应（>200ms 预算）超时自动 Fail-Open、`X-MemoHub-Bypass: 1` 跳过注入、忽略客户端 `X-Upstream-URL` 覆写防 SSRF 与白名单校验、上游 Key 与 `MEMOHUB_API_KEY` 双向零泄露隔离、以及多模态/`tools` 原块零破坏透传。

### 3. 独立 Fixed Judge 设计（`src/memohub/eval_runner.py` + `src/memohub/config.py`）
- `Settings` 新增：`judge_base_url: str = ""`、`judge_api_key: str = ""`、`judge_model: str = ""`、`judge_timeout_s: float = Field(default=60.0, gt=0.0)`；
- 当 `run_benchmark(..., judge=True)` 时：
  1. 强制校验 `live=True`（或允许在测试中注入显式 `judge_client` 用于 Mock Judge 单测，但通过 CLI `memohub eval --judge` 自动要求 `--live` 或明确提示必须配合 `--live`）；
  2. 真实 Judge 客户端 `FixedJudgeClient` 强制检查 `judge_api_key.strip()`、`judge_model.strip()`、`judge_base_url.strip()` 非空，否则直接抛出 `ConfigurationError`（绝不读取 `llm_api_key` / `llm_model`）；
  3. 仅对带语义回答/召回文本的用例调用 Judge，发送固定 Rubric Prompt（含 `question`、`expected_criteria`、`observed_output`）并要求严格 JSON `{"score": float, "verdict": "pass"|"fail", "reason": str}`；
  4. `EvalSummary` 新增可选字段：`judge_enabled: bool = False`、`judge_model: str | None = None`、`judge_mean_score: float | None = None`、`judge_pass_rate: float | None = None`；
  5. 硬门禁公式：离线/普通 live 保持 `pass_rate == 1.0` + `acl_leakage_count == 0` + `erasure_residue_count == 0` + 延迟门槛；启用 Judge 时额外要求 `judge_mean_score >= 0.85`（且 `acl_leakage_count == 0`、`erasure_residue_count == 0`、全部安全与确定性断言 100% 通过）。

### 4. 云端实机复验与 `v0.2.0` 发版清单
- 通过本机免密别名 `ssh -o BatchMode=yes memohub-cloud` 验证：PostgreSQL 16 + `pgvector` + 非超管 `FORCE RLS` 全套 `001`–`003` 迁移与 `tests/test_postgres_repo.py -m postgres`、Docker 镜像隔离构建启动、`memohub doctor --json` 与实机 `pytest -m live` / `memohub eval --live` 抽样复验（若远端已配独立 `MEMOHUB_JUDGE_*` 则同步跑 `--judge`，未配则诚实披露离线/Mock Judge 与真实主模型边界，绝不编造数据）；
- 更新 `pyproject.toml` 与 `src/memohub/__init__.py` 版本号至 `0.2.0`，重新生成 `docs/openapi.json`，更新 `README.md` 与 `docs/reports/v0.2-eval-and-release-report.md`，确保静态安全扫描确认零明文密钥、零真实公网 IP、零本机绝对路径；PR 合并并归档 M4 后创建 `v0.2.0` Git 标签。

## Risks / Trade-offs

- **[Risk] 既有测试 `tests/test_eval_benchmark.py` 断言默认数据集为 40 题** → 保留 `evals/q1_q5_benchmark.json` 的显式 40 题兼容测试，并将默认 `memohub eval` / `DEFAULT_DATASET_PATH` 的断言同步升级至 64 题 `evals/q1_q8_benchmark.json`，确保新旧双轨测试均清晰准确。
- **[Risk] Q8 Proxy 用例涉及异步时间/网络模拟可能引入 CI 抖动** → Q8 全部通过进程内 `ASGITransport` 与 `httpx.MockTransport` 运行，超时测试使用短确定性模拟延迟（如预算 `50ms` vs 模拟延迟 `150ms`），既验证真实超时路径又保证 64 题离线总耗时控制在数秒内、零端口冲突。
- **[Risk] 云端复验可能未预置第二家独立 Judge API Key** → 严格遵守诚实披露原则：先通过脱敏 `memohub doctor --json` 核验远端配置，若已配独立 Judge 则实跑 `--live --judge` 记录真实评分，若未配则实测 `--live --judge` 快速失败守卫 + 实跑 `--live` 主模型复验，并在报告中如实区分「离线 64 题」「Mock Judge」「云端实机 PG/Docker/主模型」三类证据边界。
