# Spec Delta

## MODIFIED Requirements

### Requirement: memohub CLI 运维入口与脱敏诊断
系统 SHALL 提供 `memohub` CLI，包含 `up`（启动 REST API 与可选同进程 MCP）、`proxy`（启动零代码 LLM 透明代理薄壳，默认监听 `127.0.0.1:8767`）、`dream`（纯 HTTP 薄壳触发指定空间的 `POST /v1/spaces/{space_id}/dream` 整理并输出脱敏摘要）、`archive`（纯 HTTP 薄壳触发指定空间的 `POST /v1/spaces/{space_id}/archive` 冷归档并输出脱敏摘要）、`doctor`（检查运行依赖与环境变量就绪状态且严禁回显明文密钥或密码，DSN 与 Redis URL 自动脱敏，包含 `dream_interval_s`、`redis_enabled`、`redis_configured`、`archive_enabled`、`archive_configured`、`kms_provider`、`kms_configured` 脱敏摘要）、`eval`（运行双语评测集并输出 JSON 报告）与 `openapi`（导出标准化 OpenAPI JSON）。

#### Scenario: doctor 与 DSN 脱敏不泄露任何明文凭据
- **WHEN** 配置含密码的 PostgreSQL DSN、Redis URL、S3 Secret Key、KMS Master Key 与 API Key 后执行 `memohub doctor --json`
- **THEN** 输出 JSON MUST 仅包含布尔就绪状态与脱敏后的连接串（`***`），绝不包含明文密钥或密码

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
