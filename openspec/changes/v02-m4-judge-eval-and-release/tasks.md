# Tasks

## 1. 9 表擦除核验与 64 题 Q1–Q8 中英双语基准集（TDD）

- [ ] 1.1 在 `tests/test_eval_benchmark.py` 编写失败测试（RED）：验证 `evals/q1_q8_benchmark.json` 含 64 道唯一中英双语用例（Q1–Q5 40 题 + `Q6_slots_and_events` 8 题 + `Q7_review_and_retract` 8 题 + `Q8_proxy_and_fail_open` 8 题）、`evals/q1_q5_benchmark.json` 保持 40 题兼容、`memohub eval` 默认运行 64 题、以及 `_count_erasure_residue()` 能够检出 `memory_slots` 与 `review_queue` 残留（9 表全覆盖）。
- [ ] 1.2 创建 `evals/q1_q8_benchmark.json`，扩展 `src/memohub/eval_runner.py` 支持 Q6（槽位 CAS/ACL/事件签名幂等）、Q7（`review_policy`/审批/撤回/CAS 漂移）、Q8（进程内 Proxy OpenAI/Anthropic SSE/Fail-Open/SSRF/凭据隔离）评测步骤，将 `_count_erasure_residue()` 扩展至全部 9 张表并将 `DEFAULT_DATASET_PATH` 切换为 `evals/q1_q8_benchmark.json`，运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_eval_benchmark.py -v -W error` 确认全绿（GREEN）。

## 2. 独立 Fixed Judge 评测器与快速失败守卫（TDD）

- [ ] 2.1 在 `tests/test_eval_benchmark.py` 与 `tests/test_cli.py` 编写失败测试（RED）：覆盖 `Settings` 新增 `MEMOHUB_JUDGE_*` 配置、`memohub eval --live --judge` 缺少 `MEMOHUB_JUDGE_API_KEY` 或 `MEMOHUB_JUDGE_MODEL` 时严格抛 `ConfigurationError`（CLI 退出码 `2`，绝不回退主 LLM）、Mock Judge 均分 `>=0.85` 且零越权零残留时 `gates_passed=True`、均分 `<0.85` 或存在 ACL 越权时 `gates_passed=False`（退出码 `1`）、以及 `memohub doctor --json` 仅输出脱敏布尔字段不泄露 Judge 密钥。
- [ ] 2.2 更新 `src/memohub/config.py`、`.env.example`、`src/memohub/eval_runner.py`（实现 `FixedJudgeClient`、`EvalSummary` Judge 评分卡字段与硬门禁叠加）与 `src/memohub/cli.py`（新增 `eval --judge` 与 `doctor` 脱敏 Judge 状态），运行 `$env:PYTHONUTF8=1; uv run pytest tests/test_eval_benchmark.py tests/test_cli.py -v -W error` 确认全绿（GREEN）。

## 3. 云端实机复验、v0.2.0 验收报告与发版同步（TDD）

- [ ] 3.1 通过本机免密别名 `ssh -o BatchMode=yes memohub-cloud` 执行云端实机复验（PostgreSQL 16 + `pgvector` + 非超管 `FORCE RLS` 全量 `001`–`003` 迁移与 `tests/test_postgres_repo.py -m postgres`、Docker Team 镜像隔离构建启动、脱敏 `memohub doctor --json` 与实机模型复验），严格记录脱敏实测结果（零明文凭据、零真实公网 IP）。
- [ ] 3.2 更新 `pyproject.toml` 与 `src/memohub/__init__.py` 版本至 `0.2.0`，运行 `$env:PYTHONUTF8=1; uv run memohub openapi --output docs/openapi.json` 同步快照，更新 `README.md`、`.github/workflows/ci.yml`（升级评测门禁至 64 题 Q1–Q8）并撰写 `docs/reports/v0.2-eval-and-release-report.md`；在 `tests/test_v02_release_acceptance.py` 编写发版卫生验收测试（版本号 `0.2.0`、64 题报告、OpenAPI 同步、零密钥/零 IP/零本机绝对路径）。
- [ ] 3.3 运行全量本地门禁：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json`（64/64）、`$env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`（40/40）与 `openspec validate "v02-m4-judge-eval-and-release" --strict`，确认全部通过。

## Workflow follow-up

- 在独立分支 `feat/v02-m4-judge-eval-and-release` 推送并发起 PR，确认 GitHub Actions 3-job CI 全绿后暂停等待用户审校确认 Squash Merge。
- PR 合并后运行 `/openspec-archive-change` 归档 `v02-m4-judge-eval-and-release` 同步主规范，并在最新 `main` 创建并推送 `v0.2.0` 版本标签。
