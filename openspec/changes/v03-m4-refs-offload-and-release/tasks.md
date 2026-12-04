# Tasks

## 1. 超长工具日志符号化卸载与安全转义 Mermaid 轻图视图

- [x] 1.1 按 TDD 在 `src/memohub/config.py` 与 `.env.example` 新增 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）；在 `src/memohub/storage/base.py` 新增 `build_ref_uri` 纯辅助函数；在 `src/memohub/core/uri_projector.py` 实现 `render_ref_md`、`sync_personal_refs_md`（UTF-8，擦除清零）与安全转义的 `render_graph_mermaid`（确定性节点 ID `E1..Ek`/`M1..Mn` + 严格标签转义阻断注入）；在 `src/memohub/core/{buffer_worker,engine}.py` 实现超长/工具日志同步 `WriteGuard` 脱敏落库、批抽跳过 LLM 抽取生成紧凑摘要挂载 `mem://.../refs/{source_id}.md`、`mem://.../refs/` L1/L2 与 `mem://.../graph.md` 渐进读取；在 `src/memohub/api/app.py` 扩展 `GET /v1/spaces/{space_id}/graph?format=json|mermaid`（默认 `json`，`mermaid` 返回 `text/vnd.mermaid`），在 `src/memohub/cli.py` 的 `collect_doctor_report` 新增 `offload_threshold_chars`；新建 `tests/test_v03_offload_and_mermaid.py` 验证卸载、跳过抽取、ACL 隔离、Personal 投影零残留与 Mermaid 防注入全绿（`$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_offload_and_mermaid.py tests/test_v03_light_graph_rerank.py`）。

## 2. 96 题 Q1–Q12 双语基准与 11 表擦除核验

- [x] 2.1 新建 96 题双语基准集 `evals/q1_q12_benchmark.json`（保留 40 题 `q1_q5` 与 64 题 `q1_q8` 兼容，新增 Q9 轻图/Rerank 8 题、Q10 同桶 Dream 8 题、Q11 Reflect 下钻 8 题、Q12 工具日志卸载与 Mermaid 8 题）；更新 `src/memohub/eval_runner.py`（默认数据集切换至 `evals/q1_q12_benchmark.json`，实现 Q9–Q12 离线确定性执行器，并将 `_count_erasure_residue()` 升级覆盖全部 11 张 SQLite 表与 Personal `.md` 含 `observations/`/`refs/`）；更新 `tests/test_eval_benchmark.py` 并验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_eval_benchmark.py` 与 `memohub eval --json`（96/96）、`q1_q8`（64/64）、`q1_q5`（40/40）全绿。

## 3. 云端 `memohub-cloud` 实机复验与 `v0.3.0` 发版闭环

- [x] 3.1 在 `memohub-cloud`（通过 `ssh -o BatchMode=yes memohub-cloud` 免密别名）执行真实 PG 16 + `pgvector` + 非超管 `FORCE RLS` 临时隔离库全量契约测试（含 `004_v03_light_graph.sql`、PG `FOR SHARE`、`_source_acl_clause` 与衍生观察擦除，测完销毁临时库）、Team Docker 镜像隔离构建启动复验（Tencent PyPI 镜像）与实机模型复验；同步 `0.3.0` 版本号至 `pyproject.toml`、`uv.lock`（`uv lock --offline`）、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md`，升级 `.github/workflows/ci.yml` 门禁至 96/64/40 题；撰写无明文凭据/IP/本机路径泄露的 `docs/reports/v0.3-eval-and-release-report.md`，更新 `tests/test_v02_release_acceptance.py` 并新建 `tests/test_v03_release_acceptance.py` 验证全绿。

## 4. 全量门禁与 OpenSpec 校验

- [ ] 4.1 执行全量代码检查、全量测试、96/64/40 题三套评测回归、`uv sync --frozen` 与 OpenSpec 严格校验，确保零告警零回归：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json`（96/96 PASS）、`--dataset evals/q1_q8_benchmark.json`（64/64 PASS）、`--dataset evals/q1_q5_benchmark.json`（40/40 PASS）与 `openspec validate --all --strict`（全绿零警告）。

## Workflow follow-up

- 通过 `reviewer-v03m4`（`gemini-4-carbon-high`）完成整分支规范与发版质量审校并收敛所有问题。
- 推送 `feat/v03-m4-refs-offload-and-release` 并创建 PR #17，等待 GitHub Actions 3 项 CI 全绿后暂停请用户确认 Squash Merge。
- 合并后归档 `v03-m4-refs-offload-and-release` 并同步 14/14 主规范，最终在 `main` 打标并推送 `v0.3.0`。
