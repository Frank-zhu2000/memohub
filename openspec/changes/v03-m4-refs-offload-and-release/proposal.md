# Proposal

## Why

在编码 Agent 实际使用中，单次测试日志、编译堆栈或工具输出常达数十 KB，直接喂给抽取 LLM 或写入向量索引既浪费 Token 又污染召回；同时需要为轻图提供人类可读的 Mermaid 关系视图，并将 v0.3 全部 4 项新能力纳入离线确定性双语基准评测与 `v0.3.0` 正式发版闭环。

> **规划状态说明**：本 Change 先以 `proposal.md` 锁定 v0.3-M4 边界；待 `v03-m3-reflect-qa` 完成实现并归档后，再补齐完整的 delta `specs/`、`design.md` 与 `tasks.md`。

## What Changes

### 纳入范围（In Scope）
- **编码场景超长工具日志符号化卸载（`refs/*.md`）**：
  - 坚持 DB 唯一真相源：当 `retain()` 收到 `kind="tool_log"` 或正文超过 `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）时，先同步过 `WriteGuard` 脱敏落入 L0 `memory_sources`，生成紧凑索引摘要条目挂载至 `mem://.../refs/{source_id}.md`（Personal 模式同步投影至本地 `refs/{source_id}.md`），避免将几十 KB 原始日志直接灌入 LLM 抽取与向量；级联擦除时同步清理零残留；
- **轻图 Mermaid 关系视图**：
  - 扩展 `GET /v1/spaces/{space_id}/graph?format=mermaid` 与 `mem://.../graph.md` 安全输出转义后的 Mermaid `flowchart LR` 视图（严格四档 ACL 过滤，零私有节点泄露与零语法注入）；
- **96 题 Q1–Q12 双语基准评测与 11 表擦除核验**：
  - 保留 `evals/q1_q5_benchmark.json`（40 题）与 `evals/q1_q8_benchmark.json`（64 题）向后兼容，新增 96 题 `evals/q1_q12_benchmark.json`（+8 `Q9_light_graph_and_rerank`、+8 `Q10_dream_consolidation`、+8 `Q11_reflect_drilldown`、+8 `Q12_tool_log_offload_and_mermaid`）并扩展 `_count_erasure_residue()` 校验全部 11 张表；
- **云端 `memohub-cloud` 实机复验与 `v0.3.0` 发版**：
  - 完成 PG 16 + `pgvector` + 非超管 `FORCE RLS`（含 `004_v03_light_graph.sql`）、Docker 隔离启动与实机模型复验，同步版本号至 `0.3.0`、更新 CI 门禁与 `docs/reports/v0.3-eval-and-release-report.md`，合并后打标 `v0.3.0`。

### 明确排除（Non-Goals / Out of Scope）
- 严禁绕过 DB 将工具日志直接作为本地文件唯一真相源；
- 不实现任何 v1.0 特性（Redis、MinIO/S3 归档、删除证明报告、KMS 毁钥、Web 控制台、Helm Chart）。

## Capabilities

### New Capabilities
- `tool-log-offload-mermaid`: 基于 DB 唯一真相源的超长工具日志符号化卸载（`mem://.../refs/*.md` + Personal 投影）与安全转义的 ACL 隔离 Mermaid 轻图视图。

### Modified Capabilities
- `recall-profile-uri`: 扩展 `mem://` 路由与 Personal 本地 `.md` 投影支持 `refs/*.md` 与 `graph.md`。
- `eval-and-ops`: 将默认评测扩展至 96 题 Q1–Q12 与 11 表擦除零残留检查，升级 CI 门禁并完成 `v0.3.0` 验收发版。

## Impact

- **核心与评测**：`src/memohub/core/{engine,uri_projector,buffer_worker}.py`、`src/memohub/api/app.py`、`src/memohub/eval_runner.py`、`evals/q1_q12_benchmark.json`。
- **发版与测试**：`pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml`、`docs/reports/v0.3-eval-and-release-report.md`、`tests/test_v03_offload_mermaid_release.py`。
