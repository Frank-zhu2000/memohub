# Proposal

## Why

在完成 v0.2 M1（槽位与业务事件）、M2（审批与撤回流）和 M3（零代码 Proxy 与多端薄壳）后，现有的 40 题 Q1–Q5 评测集尚未覆盖 v0.2 新增能力，且纯离线规则断言不足以量化真实云端 LLM 抽取与语义召回质量。我们需要：
1. 将离线确定性双语基准扩展至 64 题（Q1–Q8），把槽位 CAS/事件幂等、审批隔离/撤回回滚、Proxy Fail-Open 全部纳入零成本 CI 硬门禁；
2. 提供独立固定云端 Judge 语义评测模式（`memohub eval --live --judge`），避免自评偏差并保持越权为 0、擦除残留为 0 的绝对硬断言；
3. 在云端环境完成真实 PostgreSQL + pgvector + FORCE RLS、Docker 与真实云端 LLM/Embedding 的全链路复验，产出 `v0.2.0` 验收报告并同步文档发布 `v0.2.0`。

> **规划状态说明**：本 Change 在当前阶段先以 `proposal.md` 锁定 M4 范围与验收门禁；待前序 Change `v02-m3-proxy-and-harnesses` 完成实现并归档后，再补齐完整的 delta `specs/`、`design.md` 与 `tasks.md`。

## What Changes

### 纳入范围（In Scope）
- 新增 64 题中英双语基准集 `evals/q1_q8_benchmark.json`：完整保留既有 Q1–Q5（40 题），新增 **Q6 结构化槽位与业务事件（8 题）**、**Q7 团队审批流与一键撤回（8 题）**、**Q8 LLM Proxy 与 Fail-Open（8 题）**，并保持原 Q1–Q5 兼容性；
- 在 `src/memohub/eval_runner.py` 与 `src/memohub/cli.py` 实现 `memohub eval --live --judge`：
  - 新增独立 Judge 配置项 `MEMOHUB_JUDGE_API_KEY`、`MEMOHUB_JUDGE_BASE_URL`、`MEMOHUB_JUDGE_MODEL`；
  - 严格快速失败（Fail-Fast）：指定 `--judge` 时若缺少独立 `MEMOHUB_JUDGE_API_KEY` 或 `MEMOHUB_JUDGE_MODEL`，MUST 抛出 `ConfigurationError` 拒绝静默回退主 LLM 模型（防自评偏差）；不带 `--judge` 的 `memohub eval --live` 仍可运行真实抽取/向量确定性校验；
  - 输出结构化 JSON 评分卡与类别明细，但 `acl_leakage_count == 0`、`erasure_residue_count == 0` 与双时间轴/CAS 确定性断言始终保持硬门禁；
- 通过本机免密 SSH 别名 `memohub-cloud` 完成云端 PostgreSQL `FORCE RLS`（含 `002_v02_slots.sql` + `003_v02_review_queue.sql`）、Docker 镜像与真实云端模型实机复验（严禁记录任何明文凭据或真实公网 IP）；
- 编写 `docs/reports/v0.2-eval-and-release-report.md`，同步 `README.md`、`docs/openapi.json`、`pyproject.toml` 版本号至 `0.2.0`，并在 PR 合并后打标签 `v0.2.0`。

### 明确排除（Non-Goals / Out of Scope）
- 不在本 Change 引入新的业务功能模块或数据库表；
- 不依赖单一外部榜单（如 LoCoMo）替代 MemoHub 自研治理与双语场景评测；
- 不提前实现任何 v0.3–v1.0 能力。

## Capabilities

### New Capabilities
- `fixed-judge-eval`: 独立固定云端 Judge 语义评测器与 Fail-Fast 配置守卫、结构化 JSON 评分卡以及硬门禁叠加机制。

### Modified Capabilities
- `eval-and-ops`: 将默认离线与在线评测扩展至 64 题 Q1–Q8 基准集，升级 CLI `memohub eval` 参数与 CI 门禁，完成 `v0.2.0` 发布与文档同步。

## Impact

- **评测与 CLI**：`evals/q1_q8_benchmark.json`、`src/memohub/eval_runner.py`、`src/memohub/config.py`、`src/memohub/cli.py`、`.env.example`、`.github/workflows/ci.yml`。
- **文档与发版**：`docs/reports/v0.2-eval-and-release-report.md`、`README.md`、`pyproject.toml`、`src/memohub/__init__.py`。
- **测试门禁**：扩展 `tests/test_eval_benchmark.py` 与 `tests/test_cli.py`，验证 64 题离线全绿、缺失 Judge 配置 Fail-Fast 抛 `ConfigurationError`、以及 Mock Judge 结构化打分。
