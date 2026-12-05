# Spec Delta

## MODIFIED Requirements

### Requirement: 薄壳 AST 架构边界门禁
`src/memohub/mcp_server/`、`src/memohub/proxy/`、`src/memohub/adapters/`、`src/memohub/console/`、`src/memohub/cli.py`、`src/memohub/api/compat_mem0.py` 与 `plugins/*/scripts/` MUST 保持纯薄壳实现：经由 AST 静态检查确认禁止导入 `memohub.core`、`memohub.storage`、`sqlite3`、`sqlite_vec`、`psycopg`、`redis` 或 `jieba`，且禁止直接访问 `.repo` 属性。REST 路由 `src/memohub/api/app.py` MUST 统一委派业务、验签、守卫、缓存、加解密与存储逻辑给 `MemoHubEngine`。

#### Scenario: AST 门禁拦截薄壳直接导入内核或驱动
- **WHEN** 运行薄壳架构边界测试扫描 `mcp_server/`、`cli.py`、`compat_mem0.py` 与 Hook 脚本
- **THEN** 全部薄壳文件 MUST 零命中禁止导入前缀（含 `redis`）且零 `.repo` 直接访问

#### Scenario: 新增 Proxy 与多端适配器全部受 AST 边界门禁强制校验
- **WHEN** 运行扩展后的薄壳 AST 架构边界门禁扫描 `src/memohub/proxy/`、`src/memohub/adapters/`、`plugins/cursor/scripts/` 与 `plugins/codex/scripts/`
- **THEN** 所有新增 Python 薄壳文件 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis 驱动导入且零 `.repo` 访问

#### Scenario: 第 4 薄壳 src/memohub/console/ 受 AST 架构边界门禁强制校验
- **WHEN** 运行薄壳 AST 架构边界门禁扫描 `src/memohub/console/` 下全部 Python 模块
- **THEN** 所有模块 MUST 零命中 `memohub.core`/`memohub.storage`/DB/Redis/jieba 导入且零 `.repo` 访问
