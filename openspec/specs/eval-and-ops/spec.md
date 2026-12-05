# eval-and-ops Specification

## Purpose

定义 MemoHub 一键运维 CLI（`memohub`）、Docker Compose 命名卷与安全容器配置、Q1–Q5 双语确定性评测门禁、GitHub Actions 3-job CI 以及零明文凭据与 Windows UTF-8 工程纪律（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: memohub CLI 运维入口与脱敏诊断
系统 SHALL 提供 `memohub` CLI，包含 `up`、`proxy`（默认 `127.0.0.1:8767`）、`dream`（纯 HTTP 触发 `/dream`）、`archive`（纯 HTTP 触发 `/archive`）、`doctor`（检查依赖与配置就绪并自动脱敏 DSN、Redis URL、KMS/S3 与证书签名密钥，严禁回显明文密钥）、`eval`（双语评测 JSON 报告）与 `openapi`（导出 OpenAPI JSON）。

#### Scenario: doctor 与 DSN 脱敏不泄露任何明文凭据
- **WHEN** 配置含密码的 PostgreSQL DSN、Redis URL、S3 Secret Key、KMS Master Key、Erasure Cert Signing Key 与 API Key 后执行 `memohub doctor --json`
- **THEN** 输出 JSON MUST 仅包含布尔就绪状态（含 `erasure_cert_signing_configured`）与脱敏后的连接串（`***`），绝不包含明文密钥或密码

#### Scenario: memohub proxy 子命令校验上游白名单并支持自检模式
- **WHEN** 执行 `memohub proxy --check-only`（合法白名单配置与非法非白名单配置分别测试）
- **THEN** 合法配置 MUST 输出脱敏监听与上游摘要并返回退出码 `0`；上游主机不在允许白名单时 MUST 返回非零退出码 `2` 且不泄露任何密钥

#### Scenario: memohub dream 子命令以纯 HTTP 薄壳调用 REST 并保持 AST 边界清零
- **WHEN** 执行 `memohub dream --space personal:alice --base-url http://127.0.0.1:8765 --json` 并运行薄壳 AST 门禁
- **THEN** CLI MUST 仅通过 HTTP POST 调用 `/v1/spaces/{space_id}/dream` 返回脱敏 JSON 且不泄露 `api_key`，同时 `src/memohub/cli.py` MUST 保持零 `memohub.core`/`memohub.storage` 导入

#### Scenario: memohub archive 子命令以纯 HTTP 薄壳调用 REST 并保持 AST 边界清零
- **WHEN** 执行 `memohub archive --space team:eng --older-than-days 7 --base-url http://127.0.0.1:8765 --json` 并运行薄壳 AST 门禁
- **THEN** CLI MUST 仅通过 HTTP POST 调用 `/v1/spaces/{space_id}/archive` 返回脱敏 JSON 且不泄露任何密钥，同时 `src/memohub/cli.py` MUST 保持零内核/存储/Redis 导入

### Requirement: Docker Compose 命名卷与容器安全卫生
`docker-compose.yml` SHALL 提供 Team/Infra 模式 PostgreSQL（`pgvector/pgvector:pg16`）、`memohub-api` 以及可选 `memohub-mcp`（`profiles: ["mcp"]`）、`memohub-proxy`（`profiles: ["proxy"]`）与企业冷热中间件 `redis`（`redis:7-alpine`，`profiles: ["enterprise"]`）和 `minio`（`minio/minio`，`profiles: ["enterprise"]`）编排；持久化 MUST 仅使用 Docker named volume（`memohub_pgdata`、`memohub_redisdata`、`memohub_miniodata`），严禁挂载宿主机目录，所有容器端口默认绑定 `127.0.0.1`，Python 容器 MUST 显式启用 `PYTHONUTF8=1` 并以非 root 安全配置运行。

#### Scenario: Docker 配置检查通过命名卷与 UTF-8 安全门禁
- **WHEN** 运行 `test_docker_compose_uses_named_volume_only_and_team_stack` 与 `test_dockerfile_and_dockerignore_security_and_utf8_hygiene`
- **THEN** 所有断言 MUST 通过，确认无宿主机中文 bind mount 且 `.env` / `data/` 已在 `.dockerignore` 中排除

#### Scenario: Compose proxy profile 默认回环绑定且零宿主机挂载
- **WHEN** 解析 `docker-compose.yml` 中的 `memohub-proxy` 服务定义
- **THEN** 该服务 MUST 声明 `profiles: ["proxy"]`、`PYTHONUTF8: "1"`、依赖健康的 `memohub-api`、端口默认绑定 `127.0.0.1` 且无任何宿主机 volume 挂载

#### Scenario: Compose enterprise profile 使用命名卷托管 Redis 与 MinIO 且默认绑定回环地址
- **WHEN** 解析 `docker-compose.yml` 中的 `redis` 与 `minio` 服务定义
- **THEN** 两个服务均 MUST 声明 `profiles: ["enterprise"]`、仅挂载 named volume（`memohub_redisdata`、`memohub_miniodata`）且端口默认绑定 `127.0.0.1`

### Requirement: 双语确定性评测与 3-job CI 硬门禁
系统 SHALL 保留 `q1_q12`（96 题）、`q1_q8`（64 题）与 `q1_q5`（40 题）向后兼容，新增 128 题中英双语企业基准集 `evals/q1_q16_benchmark.json`（补充 Q13 冷归档回填、Q14 被遗忘权证书、Q15 四维配额成本、Q16 分布式缓存锁共 32 题）并作为 `memohub eval` 默认数据集。3-job CI MUST 门禁 Ruff、Pytest、Helm lint/template 与 128/96/64/40 题离线全绿，发版 `v1.0.0` 前 MUST 完成 `memohub-cloud` 全栈复验并沉淀零泄露验收报告。

#### Scenario: 离线 Q1-Q5 评测全绿且零越权零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 40`、`passed_cases == 40`、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: 默认 64 题 Q1-Q8 离线评测全绿且 9 表擦除零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q8_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 64`、`passed_cases == 64`（覆盖 Q1–Q8 全部 8 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v0.2.0 发版报告、版本号与脱敏卫生门禁全绿
- **WHEN** 校验历史归档报告 `docs/reports/v0.2-eval-and-release-report.md` 完整性与脱敏卫生门禁
- **THEN** 该历史报告 MUST 保持完整且零明文密钥、零真实公网 IP 与零本机绝对路径泄露

#### Scenario: 默认 96 题 Q1-Q12 离线评测全绿且 11 表擦除零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q12_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 96`、`passed_cases == 96`（覆盖 Q1–Q12 全部 12 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v0.3.0 发版报告、版本号、CI 门禁与脱敏卫生全绿
- **WHEN** 校验历史归档报告 `docs/reports/v0.3-eval-and-release-report.md` 完整性与脱敏卫生门禁
- **THEN** 该历史报告 MUST 保持完整且零明文密钥、零真实公网 IP 与零本机绝对路径泄露

#### Scenario: 默认 128 题 Q1-Q16 企业评测全绿且零越权零残留
- **WHEN** 执行默认 `uv run memohub eval --json`
- **THEN** 报告 MUST 返回 `total_cases == 128`、`passed_cases == 128`（覆盖 Q1–Q16 全部 16 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v1.0.0 发版报告、版本号、Helm/CI 门禁与脱敏卫生全绿
- **WHEN** 运行 `tests/test_v10_release_acceptance.py` 校验 `pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`charts/memohub/Chart.yaml`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml` 与 `docs/reports/v1.0-eval-and-release-report.md`
- **THEN** 全仓版本号 MUST 一致为 `1.0.0`，OpenAPI 快照同步，CI 强制校验 128/96/64/40 题与 Helm Chart，验收报告包含 128 题基准与 `memohub-cloud` 全栈复验证据且零明文密钥、零真实公网 IP 与零本机绝对路径泄露

### Requirement: Default 160-Case Bilingual Q1-Q20 Benchmark With Full Backward Compatibility
MemoHub SHALL promote `evals/q1_q20_benchmark.json` (`version: "5.0.0"`, `160` cases = verbatim 128 `Q1–Q16` + 32 bilingual `Q17–Q20` cases covering RAG/`grep`, memory evolution/Mental Models, compaction/scoped keys, and governance ops/S3 cert/OTLP) as the default `memohub eval` suite while maintaining 100% pass rates on `128`, `96`, `64`, and `40` backward-compatibility suites in CI.

#### Scenario: Default eval passes 160/160 with zero ACL leakage and zero erasure residue
- **WHEN** `uv run memohub eval --json` executes offline against default `evals/q1_q20_benchmark.json`
- **THEN** `passed_cases == 160`, `total_cases == 160`, `acl_leakage_count == 0`, `erasure_residue_count == 0`, and `gates_passed == true`
- **AND** explicit `--dataset` runs on `q1_q16` (128), `q1_q12` (96), `q1_q8` (64), and `q1_q5` (40) MUST all pass 100%.

### Requirement: Synchronized v1.1.0 Release Metadata And OIDC PyPI Publish Workflow
MemoHub SHALL synchronize release version `1.1.0` across `pyproject.toml`, `src/memohub/__init__.py`, `uv.lock` (canonical PyPI hosts only), `charts/memohub/Chart.yaml`, CLI `--version`, and `docs/openapi.json`, provide a tag-triggered OIDC Trusted Publisher workflow `.github/workflows/publish-pypi.yml`, and publish a verified release report at `docs/reports/v1.1-eval-and-release-report.md`.

#### Scenario: v1.1.0 release acceptance gate validates version alignment, PyPI workflow, and zero secret leakage
- **WHEN** `tests/test_v11_release_acceptance.py` runs
- **THEN** all 6 version artifacts MUST match `1.1.0`, `.github/workflows/publish-pypi.yml` MUST use OIDC Trusted Publishing with `uv build`, and all release deliverables MUST contain zero plaintext secrets, public IPs, or local drive paths.
