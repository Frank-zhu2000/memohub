# Tasks: v11-m1-rag-grep-and-recall-quality

## 1. 双库对称迁移（`008_v11_resources_and_tags.sql`）与仓库契约（TDD）

- [x] 1.1 [RED] 扩展 `tests/storage_contract.py`、`tests/test_sqlite_repo.py` 与 `tests/test_postgres_repo.py`：增加 `memory_resources`、`resource_chunks` 与 `memory_tags` 的建表对称性、PG 19 张表 `FORCE RLS` 非超管零泄露、资源/切块 CRUD 与向量+BM25 混合检索、标签 SQL 过滤与分页聚合、以及 `cascade_erase_subject` 覆盖 19 表零残留的失败契约测试。
- [x] 1.2 [GREEN] 编写 `src/memohub/storage/migrations/sqlite/008_v11_resources_and_tags.sql` 与 `src/memohub/storage/migrations/postgres/008_v11_resources_and_tags.sql`（含 `v1.2.0` 预留列 `media_type`、`attachment_uri`、`source_connector`、`external_etag` 及 PG `ENABLE/FORCE ROW LEVEL SECURITY` 策略），并在 `src/memohub/models.py` 补充资源、切块、标签、grep、查询路由与扩展后的 `RetainRequest` / `RecallRequest` / `RecallResponse` Pydantic 模型。
- [x] 1.3 [GREEN] 在 `src/memohub/storage/base.py`、`sqlite_repo.py`（含 `resource_chunks_vec` / `resource_chunks_fts`）与 `postgres_repo.py` 对称实现全部新仓库方法、`get_tenant_storage_bytes` 资源字节计入、`scan_grep_candidates` 四档 SQL ACL 下推以及 `cascade_erase_subject` / 零残留回扫覆盖新表，运行 `PYTHONUTF8=1 uv run pytest tests/test_sqlite_repo.py tests/test_postgres_repo.py -v -W error` 验证全绿。

## 2. 确定性分块器、`rag_only` 写入轨道、受控标签与长会话前缀 Diff（TDD）

- [x] 2.1 [RED] 新增 `tests/test_v11_resources_and_tags.py`：覆盖 Markdown 标题层级面包屑与代码围栏精确行号分块、`task_type="rag_only"` 零 LLM 抽事实 + 同步 `WriteGuard` 脱敏/422 拦截 + 缺 Embedding Key 抛 `ConfigurationError`、标签校验（≤5 个、小写规范化、超限 422）、以及同 `external_ref` 长会话前缀 Diff 仅抽取尾部新增内容的失败测试。
- [x] 2.2 [GREEN] 实现 `src/memohub/core/resource_chunker.py`（纯标准库标题/围栏分块 + L0/L1 大纲生成），并在 `src/memohub/core/engine.py` 与 `src/memohub/core/buffer_worker.py` 集成 `task_type="rag_only"` 分流、`memory_tags` 写入与继承、长会话前缀 Diff 去重以及 `list_resources` / `delete_resource`（含四档权限校验与配额记账），运行 `PYTHONUTF8=1 uv run pytest tests/test_v11_resources_and_tags.py -v -W error` 验证全绿。

## 3. 混合召回融合、意图/中文相对时间路由、跨轮去重、多样性与细粒度降级（TDD）

- [x] 3.1 [RED] 新增 `tests/test_v11_recall_routing_and_quality.py`：覆盖 `search_mode="memories"|"resources"|"hybrid"` ACL 零泄露融合、`RecallFilters.tags` SQL 过滤、跨轮 `session_id` 去重（含不同 `caller_scope` 严格防串读与擦除失效）、`max_per_source` 来源多样性配额、中英相对时间确定性解析（显式 `as_of` 优先）与纯寒暄短路、以及增强阶段超时仅跳过 Rerank/图扩展保留核心 RRF 的失败测试。
- [x] 3.2 [GREEN] 实现 `src/memohub/core/query_router.py`（确定性意图与中英相对时间解析），扩展 `src/memohub/core/cache_lock.py`（`seen:` 跨轮去重键与空间失效）、`src/memohub/core/recall_assembler.py`（记忆+资源切块统一 `budget_tokens` 预算装配与来源多样性上限）以及 `src/memohub/core/engine.py` 细粒度超时降级与三模式召回，运行 `PYTHONUTF8=1 uv run pytest tests/test_v11_recall_routing_and_quality.py tests/test_recall_budget_and_filters.py -v -W error` 验证全绿。

## 4. 受强 ACL/RLS 约束的 `POST /v1/uri/grep` 与 `mem://resources/`、`mem://timeline/` 浏览（TDD）

- [x] 4.1 [RED] 新增 `tests/test_v11_grep_and_uri.py`：覆盖 `POST /v1/uri/grep` 子串与正则匹配精确行号、四档 SQL ACL 零越权（含 `admin` 不可见他人 `private`、`restricted` 边界前缀隔离）、非法正则/灾难性回溯 ReDoS 拦截（`422`）、路径穿越拦截（`422`）、扫描上限截断标记，以及 `mem://resources/`（L0/L1/L2）与 `mem://timeline/`（跨日期分组 + `as_of`）浏览的失败测试。
- [x] 4.2 [GREEN] 实现 `src/memohub/core/grep_service.py`（ReDoS 静态护栏 + 限时扫描 + 行号切片）并扩展 `src/memohub/core/uri_projector.py` 与 `src/memohub/core/engine.py`，运行 `PYTHONUTF8=1 uv run pytest tests/test_v11_grep_and_uri.py tests/test_uri_browsing.py -v -W error` 验证全绿。

## 5. REST 端点、OpenAPI 快照、第 12 个 MCP 工具与跨平台 `memohub-bash` 薄壳（TDD）

- [x] 5.1 [RED] 新增 `tests/test_v11_bash_shell_and_mcp.py` 并更新 `tests/test_thin_shell_boundaries.py`、`tests/test_mcp_server.py`、`tests/test_agent_plugin_package.py` 与 `tests/test_openapi_and_docker.py`：覆盖 `POST /v1/uri/grep`、`GET /v1/spaces/{space_id}/tags`、`GET/DELETE /v1/spaces/{space_id}/resources*` 鉴权与类型化响应、第 12 个 MCP 工具 `memory_grep` 及扩展参数对齐 `SKILL.md`、`memohub-bash` 语义 `grep` 与精确 `grep -E/-F` 路由、以及 `src/memohub/bash_shell/` AST 薄壳零违规门禁。
- [x] 5.2 [GREEN] 更新 `src/memohub/api/app.py`、`src/memohub/mcp_server/server.py`、`packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`src/memohub/cli.py` 与 `pyproject.toml`，新增纯 HTTP 薄壳包 `src/memohub/bash_shell/`，并通过 `PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json` 刷新静态 OpenAPI 快照。

## 6. 全量门禁与回归验证

- [x] 6.1 运行全仓静态检查、全套单测（0 warnings）与四套历史评测回归验证零退化：
  - `PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts`
  - `PYTHONUTF8=1 uv run pytest -v -W error`
  - `PYTHONUTF8=1 uv run memohub eval --json`（128/128 PASS、越权 `0`、残留 `0`）
  - 可选 PostgreSQL 16 非超管 19 表 `FORCE RLS` 契约复验：`PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="..." uv run pytest -m postgres -v -W error`

## Workflow follow-up

- 独立分支实现并经整分支审校、本地与 GitHub Actions 3-Job CI 全绿后发起 PR 并 Squash Merge。
- 合并完成后执行 `openspec validate` 与 `openspec-archive-change` 同步主规格（`openspec/specs/`），随后启动 `v11-m2-memory-evolution-and-mental-models`。
