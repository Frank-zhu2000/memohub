# Proposal

## Why

在编码 Agent 实际使用中，单次测试日志、编译堆栈或工具输出常达数十 KB，直接喂给抽取 LLM 或写入向量索引既浪费 Token 又污染召回；同时需要为轻图提供人类可读、严格 ACL 隔离且防注入的 Mermaid 关系视图，并将 v0.3 全部 4 项新能力纳入 96 题离线确定性双语基准评测、云端 `memohub-cloud` 实机复验与 `v0.3.0` 正式发版闭环。

## What Changes

### 纳入范围（In Scope）
- **编码场景超长工具日志符号化卸载（`refs/*.md`）**：
  - 坚持 DB 唯一真相源：当 `retain()` 收到 `kind="tool_log"` 或经 `WriteGuard` 脱敏后的正文超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时，同步脱敏并落入 L0 `memory_sources`（携带 `metadata["offloaded"]=True` 与 `metadata["offload_uri"]`），批抽阶段跳过原始大文本的 LLM 抽取，仅生成紧凑索引摘要条目挂载至 `mem://.../refs/{source_id}.md`（Personal 模式在 `subject_sync_guard` 内同步投影脱敏全文至本地 `./data/markdown_view/personal/{user_id}/refs/{source_id}.md`）；`mem://` L2 读取经 4 档 SQL 源 ACL 回溯 DB 真相源，级联擦除后 DB 与本地 `refs/` 残留严格为 0；
- **轻图 Mermaid 关系视图**：
  - 扩展 `GET /v1/spaces/{space_id}/graph?format=mermaid`（默认 `format=json` 保持兼容）与虚拟 URI `mem://.../graph.md`，基于严格四档 SQL ACL 与 `as_of` 过滤后的子图安全输出转义后的 Mermaid `flowchart LR` 视图（零私有节点泄露、确定性安全节点 ID、防 Mermaid 指令与语法注入）；
- **96 题 Q1–Q12 双语基准评测与 11 表擦除核验**：
  - 保留 `evals/q1_q5_benchmark.json`（40 题）与 `evals/q1_q8_benchmark.json`（64 题）向后兼容，新增 96 题 `evals/q1_q12_benchmark.json`（+8 `Q9_light_graph_and_rerank`、+8 `Q10_dream_consolidation`、+8 `Q11_reflect_drilldown`、+8 `Q12_tool_log_offload_and_mermaid`）并设为默认评测数据集；扩展 `_count_erasure_residue()` 核验全部 11 张 SQLite 主体/索引表及 Personal `.md`（含 `observations/` 与 `refs/`）；
- **云端 `memohub-cloud` 实机复验与 `v0.3.0` 发版**：
  - 完成 `memohub-cloud` PG 16 + `pgvector` + 非超管 `FORCE RLS`（含 `004_v03_light_graph.sql`、PG `FOR SHARE`、`_source_acl_clause` 与衍生 `L2_observation` 擦除契约）、Team Docker 隔离构建启动与实机模型复验；同步版本号至 `0.3.0`（`pyproject.toml`、`uv.lock`、`__init__.py`、`docs/openapi.json`、`README.md`），升级 CI 门禁至 96/64/40 题并沉淀 `docs/reports/v0.3-eval-and-release-report.md` 与 `tests/test_v03_release_acceptance.py`。

### 明确排除（Non-Goals / Out of Scope）
- 严禁绕过 DB 将工具日志直接作为本地文件唯一真相源；不新增额外数据表（维持 11 表）；
- 不实现任何 v1.0 特性（Redis、MinIO/S3 归档、删除证明报告、KMS 毁钥、Web 控制台、Helm Chart）。

## Capabilities

### New Capabilities
- `tool-log-offload-mermaid`: 基于 DB 唯一真相源的超长工具日志符号化卸载（`mem://.../refs/*.md` + Personal 投影）与安全转义的 ACL 隔离 Mermaid 轻图视图。

### Modified Capabilities
- `recall-profile-uri`: 扩展 `mem://` 路由与 Personal 本地 `.md` 投影支持 `refs/*.md` 与 `graph.md`。
- `eval-and-ops`: 将默认评测扩展至 96 题 Q1–Q12 与 11 表擦除零残留检查，升级 CI 门禁并完成 `v0.3.0` 验收发版。

## Impact

- **核心与路由**：`src/memohub/config.py`、`.env.example`、`src/memohub/storage/base.py`、`src/memohub/core/{buffer_worker,uri_projector,engine}.py`、`src/memohub/api/app.py`、`src/memohub/cli.py`。
- **评测、发版与测试**：`src/memohub/eval_runner.py`、`evals/q1_q12_benchmark.json`、`pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml`、`docs/reports/v0.3-eval-and-release-report.md`、`tests/test_v03_offload_and_mermaid.py`、`tests/test_eval_benchmark.py`、`tests/test_v03_release_acceptance.py`。
