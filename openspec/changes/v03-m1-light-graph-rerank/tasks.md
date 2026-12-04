# Tasks

## 1. 模型、双库迁移 DDL、存储抽象与云端 Rerank 客户端

- [ ] 1.1 按 TDD 在 `src/memohub/models.py` 新增 `LinkType`（`entity_cooccurrence`/`causal`/`supersedes`/`related`）、`EntityRecord`、`MemoryLink`、`GraphQueryResponse`，扩展 `ExtractedFact`（`entities: list[str]`、`causal_parent_indices: list[int]`）、`RecallRequest`（`graph_hops: int = Field(default=0, ge=0, le=2)`、`enable_rerank: bool | None = None`）、`RecallResponse`（`graph_expanded_count: int = 0`、`reranked: bool = False`）；在 `src/memohub/config.py` 与 `.env.example` 新增 `MEMOHUB_ENABLE_RERANK`、`MEMOHUB_RERANK_BASE_URL`、`MEMOHUB_RERANK_API_KEY`、`MEMOHUB_RERANK_MODEL`、`MEMOHUB_RERANK_TIMEOUT_S`；编写双库 `src/memohub/storage/migrations/sqlite/004_v03_light_graph.sql` 与 `src/memohub/storage/migrations/postgres/004_v03_light_graph.sql`（含 `ENABLE`/`FORCE ROW LEVEL SECURITY`、`entities_tenant_isolation` 与 `memory_links_tenant_isolation`、`entity_id TEXT NOT NULL DEFAULT ''`）；在 `src/memohub/storage/base.py` 新增可见性桶辅助函数与 5 个抽象方法声明（`upsert_entity`、`upsert_memory_link`、`find_recent_memories_for_entity`、`expand_graph_neighbors`、`query_graph`）；验证 `tests/test_v03_rerank_client.py` 中的模型、配置与 DDL 校验测试全部通过。
- [ ] 1.2 按 TDD 新建 `src/memohub/core/rerank_client.py` 实现可选云端 `RerankClient`（启用时缺少 API Key/Model/合法 Base URL 立即抛出 `ConfigurationError`；支持 `httpx.MockTransport` 注入与标准 `/rerank` 协议重排；对回环地址跳过环境代理、禁止在日志/异常回显明文 Key）；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_rerank_client.py` 全绿。

## 2. 双模存储对称实现（SQLite + PostgreSQL FORCE RLS + 11 表擦除）

- [ ] 2.1 在 `src/memohub/storage/sqlite_repo.py` 实现 `upsert_entity`、`upsert_memory_link`、`find_recent_memories_for_entity`、`expand_graph_neighbors`（1–2 跳每跳 SQL 下推租户 + 四档 ACL + `as_of` + `RecallFilters` + `uri_prefix`）、`query_graph`（SQL 层同步过滤 `entities` 与 `memory_links` 可见性桶），并升级 `cascade_erase_subject` 清理全部 11 张表（返回 `memory_links` 与 `entities` 删除计数，不误删共享活跃实体）；在 `tests/storage_contract.py` 与 `tests/test_sqlite_repo.py` 补齐私有实体隔离、1–2 跳 ACL/`as_of` 过滤与 11 表零残留擦除契约测试；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_sqlite_repo.py` 全绿。
- [ ] 2.2 在 `src/memohub/storage/postgres_repo.py` 对称实现上述 5 个轻图方法与 11 表 `cascade_erase_subject`（确保每个事务均先 `set_config('app.tenant_id', ...)` 且所有 SQL 谓词与 SQLite 语义 100% 一致）；在 `tests/test_postgres_repo.py` 将 `"entities"` 与 `"memory_links"` 加入 `_TENANT_TABLES` 策略检查清单并补齐 mock-pool 单测；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_postgres_repo.py` 全绿。

## 3. 内核抽取/融合、REST 轻图路由、CLI 脱敏与 OpenAPI 同步

- [ ] 3.1 扩展 `src/memohub/core/llm_router.py`（批抽 prompt 与宽容解析器支持可选 `entities` 与 `causal_parent_indices`，且 `FakeRouter` 确定性产出稳定实体/关系以支持离线测试）、`src/memohub/core/buffer_worker.py`（L1 落库后在同可见性桶内写入规范化实体，每事实上限 8 个实体、每实体连同桶最近 5 条活跃记忆建 `entity_cooccurrence` 边，按合法整数索引建 `causal`/`supersedes` 边并忽略越界索引）及 `src/memohub/core/engine.py`（`recall()` 集成 1–2 跳轻图扩展与 RRF+图跳衰减融合、`enable_rerank` 快速失败/瞬断降级 `degraded=True, reranked=False`、新增 `query_graph()` 与审批通过物化实体边）；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_light_graph_rerank.py` 核心逻辑用例全绿。
- [ ] 3.2 在 `src/memohub/api/app.py` 注册 `graph` OpenAPI 标签与薄壳路由 `GET /v1/spaces/{space_id}/graph`（统一委派 `engine.query_graph()`，`hops` 非法返回 `422`）；在 `src/memohub/cli.py` 为 `collect_doctor_report` 新增 `rerank_*` 脱敏布尔字段并在 `_sanitize_error_text` 脱敏 `rerank_api_key`；运行 `uv run memohub openapi --output docs/openapi.json` 并同步更新 `tests/test_openapi_and_docker.py`、`tests/test_cli.py` 与 `tests/test_v03_light_graph_rerank.py` 的 REST 端到端用例；验证 `$env:PYTHONUTF8=1; uv run pytest -v -W error tests/test_v03_light_graph_rerank.py tests/test_openapi_and_docker.py tests/test_cli.py tests/test_thin_shell_boundaries.py` 全绿。

## 4. 全量门禁与 OpenSpec 校验

- [ ] 4.1 执行全量代码检查、全量测试、既有评测回归与 OpenSpec 严格校验，确保零告警零回归：`$env:PYTHONUTF8=1; uv run ruff check src tests plugins/claude-code/scripts`、`$env:PYTHONUTF8=1; uv run pytest -v -W error`、`$env:PYTHONUTF8=1; uv run memohub eval --json`（64/64 PASS）与 `$env:PYTHONUTF8=1; uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`（40/40 PASS）、`openspec validate --all --strict`（全绿零警告）。

## Workflow follow-up

- 通过 `reviewer`（`gemini-4-carbon-high`）完成整分支规范与质量审校并收敛所有问题。
- 推送 `feat/v03-m1-light-graph-rerank` 并创建 PR，等待 GitHub Actions 3 项 CI（含 PG 16 `FORCE RLS` 真实迁移与契约测试）全绿后暂停请用户确认 Squash Merge。
- 合并后归档 `v03-m1-light-graph-rerank` 并同步 `openspec/specs/`，再继续展开并推进 `v03-m2-dream-consolidation`。
