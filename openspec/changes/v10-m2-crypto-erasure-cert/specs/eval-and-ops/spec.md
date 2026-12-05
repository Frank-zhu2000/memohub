# Spec Delta

## MODIFIED Requirements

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
