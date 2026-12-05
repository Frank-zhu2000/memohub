# Change: v10-m4-web-console-and-release

## Why

MemoHub `v1.0-M1`–`M3` 已落地企业级冷热分层（Redis + KMS + S3/MinIO）、可验证被遗忘权与签名证书、四维实时配额（`429` + `Retry-After`）、五类模型成本台账、受鉴权 `/metrics` 与零外部 subchart Helm Chart。作为 `v1.0.0` 正式收官里程碑，`v1.0-M4` 需要提供开箱即用的轻量治理可视化入口，并以 128 题企业全链路基准与 `memohub-cloud` 全栈真机验收为 `v1.0.0` 正式发版护航。

## What Changes

- **FastAPI `/console` 原生托管零构建「第 4 薄壳」Web 治理控制台（`src/memohub/console/`）**：
  - 零 Node/Vite 构建步骤、零外网 CDN 依赖，现代原生 ES Modules + 深浅色主题变量 + `?embed=1` 宿主嵌入模式；
  - 覆盖 6 大治理模块：① 空间浏览/检索与 Reflect 问答、② 团队审批队列（`approve`/`reject`/`retract`/`cancel`）、③ 结构化槽位与四档 ACL 授权、④ 实体关系轻图与 Mermaid 预览、⑤ 被遗忘权 `dry_run` 影响盘点/正式擦除与 `DeletionCertificate` 核验、⑥ 租户四维配额与五类成本看板；
  - 100% 纯 HTTP `/v1/*` REST 调用，严格纳入 `tests/test_thin_shell_boundaries.py` AST 静态边界门禁，默认安全响应头（`CSP`、`X-Content-Type-Options`、安全 `X-Frame-Options`/嵌入策略）与零 `innerHTML` 原始未转义 XSS 防护。
- **128 题 `Q1–Q16` 双语企业评测基准（`evals/q1_q16_benchmark.json`）**：
  - 保留 `q1_q12`（96 题）、`q1_q8`（64 题）与 `q1_q5`（40 题）100% 向后兼容；新增 `Q13_cold_archive_rehydration`（8 题）、`Q14_rtbf_crypto_erasure_cert`（8 题）、`Q15_quotas_and_cost_ledger`（8 题）、`Q16_distributed_cache_and_lock`（8 题）共 32 题，并设为 `memohub eval` 默认数据集。
- **`v1.0.0` 正式发版对齐与全栈真机验收**：
  - 统一同步版本号为 `1.0.0`（`pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`charts/memohub/Chart.yaml`、`docs/openapi.json`、`README.md`），升级 CI 强制执行 128/96/64/40 评测与 Helm 门禁；
  - 完成 `memohub-cloud` 全栈真机验收（PG 16 16 表 `FORCE RLS` + Redis 7.0.10 + MinIO + `/console` + Team Docker）并沉淀零脱敏泄露的 `docs/reports/v1.0-eval-and-release-report.md` 与 `tests/test_v10_release_acceptance.py`。

## Impact

- Affected specs: `web-governance-console`（新增）、`thin-shells-api-mcp`（扩展第 4 薄壳 AST 边界与 `/console` 挂载）、`eval-and-ops`（升级 128 题 `Q1–Q16` 基准与 `v1.0.0` 发版门禁）。
- Affected code: `src/memohub/console/`、`src/memohub/api/app.py`、`src/memohub/eval_runner.py`、`src/memohub/cli.py`、`evals/q1_q16_benchmark.json`、`tests/test_thin_shell_boundaries.py`、`tests/test_v10_web_console.py`、`tests/test_v10_eval_q16.py`、`tests/test_v10_release_acceptance.py`、`docs/reports/v1.0-eval-and-release-report.md`、`docs/openapi.json`、`charts/memohub/Chart.yaml`、`.github/workflows/ci.yml`、`README.md`、`pyproject.toml`、`uv.lock`。
