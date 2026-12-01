# eval-and-ops Specification

## Purpose

定义 MemoHub 一键运维 CLI（`memohub`）、Docker Compose 命名卷与安全容器配置、Q1–Q5 双语确定性评测门禁、GitHub Actions 3-job CI 以及零明文凭据与 Windows UTF-8 工程纪律（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: memohub CLI 运维入口与脱敏诊断
系统 SHALL 提供 `memohub` CLI，包含 `serve`（启动 REST API 与可选同进程 MCP）、`doctor`（检查运行依赖与环境变量就绪状态且严禁回显明文密钥或密码，DSN 自动脱敏）、`eval`（运行双语评测集并输出 JSON 报告）与 `openapi`（导出标准化 OpenAPI JSON）。

#### Scenario: doctor 与 DSN 脱敏不泄露任何明文凭据
- **WHEN** 配置含密码的 PostgreSQL DSN 与 API Key 后执行 `memohub doctor --json`
- **THEN** 输出 JSON MUST 仅包含布尔就绪状态与脱敏后的 DSN（`***`），绝不包含明文密钥或密码

### Requirement: Docker Compose 命名卷与容器安全卫生
`docker-compose.yml` SHALL 提供 Team/Infra 模式 PostgreSQL（`pgvector/pgvector:pg16`）与 `memohub-api` 编排，数据库持久化 MUST 仅使用 Docker named volume（如 `memohub_pgdata`），严禁将含中文字符的宿主机路径作为 bind mount 挂入容器；容器镜像 MUST 默认启用 `PYTHONUTF8=1` 并以非 root 安全配置运行。

#### Scenario: Docker 配置检查通过命名卷与 UTF-8 安全门禁
- **WHEN** 运行 `test_docker_compose_uses_named_volume_only_and_team_stack` 与 `test_dockerfile_and_dockerignore_security_and_utf8_hygiene`
- **THEN** 所有断言 MUST 通过，确认无宿主机中文 bind mount 且 `.env` / `data/` 已在 `.dockerignore` 中排除

### Requirement: 双语确定性评测与 3-job CI 硬门禁
系统 SHALL 维护 `evals/q1_q5_benchmark.json`（40 题，覆盖 Q1 偏好、Q2 更新、Q3 双时间轴、Q4 画像/URI/守卫、Q5 ACL 与擦除），离线运行 MUST 满足 `acl_leakage_count == 0`、`erasure_residue_count == 0` 与 `gates_passed == true`。GitHub Actions CI MUST 并行门禁：① Ruff + 全量 `pytest -v -W error` + Q1–Q5 评测；② 真实 `pgvector/pgvector:pg16` 非超管 `FORCE RLS` 契约套件；③ Team Docker 镜像构建与隔离启动校验。

#### Scenario: 离线 Q1-Q5 评测全绿且零越权零残留
- **WHEN** 执行 `uv run memohub eval --json`
- **THEN** 报告 MUST 返回 `total_cases == 40`、`passed_cases == 40`、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`
