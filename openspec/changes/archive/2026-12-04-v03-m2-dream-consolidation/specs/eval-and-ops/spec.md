# Spec Delta

## MODIFIED Requirements

### Requirement: memohub CLI 运维入口与脱敏诊断
系统 SHALL 提供 `memohub` CLI，包含 `up`（启动 REST API 与可选同进程 MCP）、`proxy`（启动零代码 LLM 透明代理薄壳，默认监听 `127.0.0.1:8767`）、`dream`（纯 HTTP 薄壳触发指定空间的 `POST /v1/spaces/{space_id}/dream` 整理并输出脱敏摘要）、`doctor`（检查运行依赖与环境变量就绪状态且严禁回显明文密钥或密码，DSN 自动脱敏，包含 `dream_interval_s` 配置摘要）、`eval`（运行双语评测集并输出 JSON 报告）与 `openapi`（导出标准化 OpenAPI JSON）。

#### Scenario: doctor 与 DSN 脱敏不泄露任何明文凭据
- **WHEN** 配置含密码的 PostgreSQL DSN 与 API Key 后执行 `memohub doctor --json`
- **THEN** 输出 JSON MUST 仅包含布尔就绪状态与脱敏后的 DSN（`***`），绝不包含明文密钥或密码

#### Scenario: memohub proxy 子命令校验上游白名单并支持自检模式
- **WHEN** 执行 `memohub proxy --check-only`（合法白名单配置与非法非白名单配置分别测试）
- **THEN** 合法配置 MUST 输出脱敏监听与上游摘要并返回退出码 `0`；上游主机不在允许白名单时 MUST 返回非零退出码 `2` 且不泄露任何密钥

#### Scenario: memohub dream 子命令以纯 HTTP 薄壳调用 REST 并保持 AST 边界清零
- **WHEN** 执行 `memohub dream --space personal:alice --base-url http://127.0.0.1:8765 --json` 并运行薄壳 AST 门禁
- **THEN** CLI MUST 仅通过 HTTP POST 调用 `/v1/spaces/{space_id}/dream` 返回脱敏 JSON 且不泄露 `api_key`，同时 `src/memohub/cli.py` MUST 保持零 `memohub.core`/`memohub.storage` 导入
