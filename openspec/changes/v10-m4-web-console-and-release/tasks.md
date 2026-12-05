# Tasks: v10-m4-web-console-and-release

## 1. 第 4 薄壳 FastAPI `/console` 零构建轻量 Web 治理控制台（TDD）

- [x] 1.1 实现自包含 `src/memohub/console/`（`__init__.py`、`router.py`、`static/{index.html,console.css,console.js}`），覆盖 6 大治理面板（空间/检索与 Reflect、审批队列、槽位与四档 ACL、实体轻图与 Mermaid、被遗忘权与删除证书核验、租户配额与成本看板）、深浅主题、`?embed=1` 宿主嵌入、安全响应头与 100% 纯 `/v1/*` REST 交互。
- [x] 1.2 将 `src/memohub/console/` 纳入 `tests/test_thin_shell_boundaries.py` AST 静态边界门禁，并编写 `tests/test_v10_web_console.py` 完整契约测试（路由、资产白名单防穿越、零外网 CDN、安全头、`?embed=1`、6 大面板与 DOM 防 XSS、端到端 REST 联动）。

## 2. 128 题 `Q1–Q16` 双语企业评测基准与默认入口升级（TDD）

- [x] 2.1 创建 128 题双语企业基准 `evals/q1_q16_benchmark.json`（保留 Q1–Q12 原 96 题，新增 Q13 冷归档回填 / Q14 RTBF 签名证书 / Q15 四维配额成本 / Q16 分布式缓存锁共 32 题），扩展 `src/memohub/eval_runner.py` 离线确定性执行原语，将 `DEFAULT_DATASET_PATH` 与 `src/memohub/cli.py` 默认数据集升级为 `evals/q1_q16_benchmark.json`。
- [x] 2.2 编写 `tests/test_v10_eval_q16.py` 验证 128/128 全绿、16 类别覆盖、零越权零残留，以及 `q1_q12`（96 题）/`q1_q8`（64 题）/`q1_q5`（40 题）100% 向后兼容。

## 3. 应用挂载、`v1.0.0` 版本对齐、云端全栈验收与发版门禁（TDD）

- [x] 3.1 在 `src/memohub/api/app.py` 挂载 `build_console_router()`，统一升级版本至 `1.0.0`（`pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`charts/memohub/Chart.yaml`、`docs/openapi.json`、`README.md`），更新 `.github/workflows/ci.yml` 执行 128/96/64/40 评测与 Helm 门禁，升级 `tests/test_v03_release_acceptance.py` 并新增 `tests/test_v10_release_acceptance.py`。
- [ ] 3.2 运行全量本地门禁（`openspec validate --all --strict`、`ruff`、`pytest -v -W error`、`memohub eval` 128/96/64/40）与 `memohub-cloud` 全栈真机验收（PG 16 16 表 `FORCE RLS` + Redis 7.0.10 + MinIO + `/console` + Team Docker），沉淀 `docs/reports/v1.0-eval-and-release-report.md`，经独立审查 Worker 审校清零后提交 PR 并推进 `v1.0.0` 发版。
