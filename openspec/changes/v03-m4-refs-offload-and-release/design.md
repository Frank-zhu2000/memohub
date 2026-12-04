# Design

## Context

MemoHub v0.3-M1/M2/M3 均已完成并归档至 `main`（13/13 主规范同步、389 项测试全绿）。v0.3-M4 在不新增数据库表（保持 11 表）且不改动 44 个 `StorageRepository` 抽象方法的前提下，补齐编码场景超长工具日志符号化卸载（`mem://.../refs/*.md`）、安全转义的 ACL 隔离 Mermaid 轻图视图（`GET /v1/spaces/{space_id}/graph?format=mermaid` & `mem://.../graph.md`）、96 题 Q1–Q12 双语基准与 11 表擦除校验、云端 `memohub-cloud` 实机复验以及 `v0.3.0` 正式发版闭环。

## Goals / Non-Goals

**Goals:**
- `MEMOHUB_OFFLOAD_THRESHOLD_CHARS`（默认 `8000`）+ `kind="tool_log"` 自动符号化卸载：同步 `WriteGuard` 脱敏落 DB L0 `memory_sources`，批抽阶段跳过 LLM 抽取仅生成紧凑摘要挂载于 `mem://.../refs/{source_id}.md`，Personal 模式于 `subject_sync_guard` 内投影 `refs/{source_id}.md`，L2 读取走 4 档 SQL 源 ACL 回溯 DB 原文，擦除后 11 表与本地 `refs/` 零残留；
- 安全转义的 Mermaid `flowchart LR` 渲染器，通过 `GET /v1/spaces/{space_id}/graph?format=mermaid`（默认 `format=json`）与 `mem://.../graph.md` 暴露，严格受四档 SQL ACL 与 `as_of` 过滤，使用安全节点 ID `E1..Ek` / `M1..Mn` 彻底阻断语法与指令注入；
- 新增 96 题 `evals/q1_q12_benchmark.json`（保留 64 题 `q1_q8` 与 40 题 `q1_q5` 兼容），升级 `_count_erasure_residue()` 覆盖全部 11 张 SQLite 表与 Personal `.md`；
- 完成 `memohub-cloud` PG 16 + `pgvector` + 非超管 `FORCE RLS` 实时契约、Team Docker 隔离构建启动与实机模型复验；同步 `0.3.0` 版本号、`uv.lock`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml` 与 `docs/reports/v0.3-eval-and-release-report.md`。

**Non-Goals:**
- 不绕过 DB 直接将本地文件作为工具日志唯一真相源；不新增数据库表；
- 不实现任何 v1.0 特性（Redis、MinIO/S3、删除证明报告、KMS 毁钥、Web 控制台、Helm Chart）。

## Decisions

### 1. 超长工具日志符号化卸载（DB 唯一真相源）
- **配置项（`Settings` + `.env.example`）**：`offload_threshold_chars: int = Field(default=8000, ge=256)`（`MEMOHUB_OFFLOAD_THRESHOLD_CHARS`）；`collect_doctor_report` 新增只读数值 `offload_threshold_chars`。
- **URI 构建（`storage/base.py` 新增纯函数 `build_ref_uri`）**：
  - Personal 空间：`mem://personal/{user_id}/refs/{source_id}.md`
  - Restricted 桶：`{normalize_restricted_uri_bucket(uri_hint)}/refs/{source_id}.md`（避免双斜杠）
  - Team 空间 Private：`mem://private/{user_id}/refs/{source_id}.md`
  - Agent：`mem://agent/{agent_id}/refs/{source_id}.md`
  - Team：`mem://{space_slug}/refs/{source_id}.md`（若不以 `team/` 开头则加 `team/` 前缀）
- **写入与卸载流水线（`engine.retain()` + `BufferWorker`）**：
  - `retain()` 仍同步执行 `WriteGuard.inspect_and_redact()`（高置信注入硬拦截 `422`；敏感密钥/PII 脱敏）。当 `req.kind == "tool_log"` 或 `len(guarded.sanitized_text) > cfg.offload_threshold_chars` 时，在 `source_metadata` 标记 `offloaded=True`, `offload_uri=ref_uri`, `offload_chars=len(guarded.sanitized_text)` 并落入 L0 `memory_sources`。
  - `BufferWorker.flush_subject()` 在调用 `router.extract()` 前分流：将所有 `trusted` 源按 `is_offload_source(src)`（`src.kind == "tool_log"` 或 `src.metadata.get("offloaded") is True` 或 `len(src.content) > cfg.offload_threshold_chars`）拆分；普通源照常批抽，卸载源**绝不送入 `router.extract()`**，而是确定性构造紧凑索引摘要（提取首尾关键行与行数/字符数/标题预览，≤360 字符），经 `review_policy` 判定（需审批则入 `review_queue`，否则在擦除纪元校验通过后仅向量化该紧凑摘要并写 L1 `MemoryItem(uri_path=ref_uri, attrs={"offloaded": True, "offload_source_id": src.id, "offload_chars": len(src.content), "offload_lines": lines, "offload_kind": src.kind}, source_ids=[src.id])`），Personal 模式在 `subject_sync_guard` 内同步写入 `./data/markdown_view/personal/{user_id}/refs/{source_id}.md`（UTF-8）。
- **渐进读取（`UriProjector` + `MemoHubEngine.read_uri()`）**：
  - `ls` 自动展示 `refs/` 目录及每条卸载项 L0 摘要；`read(tier=L0/L1)` 返回紧凑摘要；`read(tier=L2)` 调用已下推 4 档 SQL 源 ACL 的 `repo.get_provenance(ctx, item.id)` 附带脱敏原文（严禁直接读本地文件绕过 ACL！）。

### 2. 安全转义的 ACL 隔离 Mermaid 轻图视图
- **渲染器（`UriProjector.render_graph_mermaid(graph: GraphQueryResponse) -> str`）**：
  - 始终以 `flowchart LR` 开头；
  - 节点 ID 固定为确定性编号 `E1..Ek`（按 `(canonical_name, id)` 排序）与 `M1..Mn`（按 `id` 排序），绝不使用原始字符串拼接 Mermaid 标识符；
  - 标签转义函数 `_escape_mermaid_label(text: str, max_len: int = 72) -> str`：替换控制字符/换行为空格，转义 `#`, `"`, `[`, `]`, `(`, `)`, `{`, `}`, `<`, `>`, `;`, `|`, `` ` ``, `%`, `\`, 过滤 `%%` 指令前缀并按 `max_len` 截断，渲染为 `E1["Entity: ..."]` 与 `M1["..."]`；
  - 输出实体归属边（来自授权 `links` 的 `entity_id` 或授权节点 `attrs`）与记忆关系边（`M_from -->|link_type| M_to`），空图输出安全占位注释 `%% empty authorized graph`。
- **REST & `mem://.../graph.md`**：
  - `GET /v1/spaces/{space_id}/graph` 新增 `format: Literal["json", "mermaid"] = Query(default="json")`，`format="mermaid"` 返回 `PlainTextResponse(content=mermaid, media_type="text/vnd.mermaid; charset=utf-8")` 并在 OpenAPI `responses[200]` 同步声明 `text/vnd.mermaid` schema（保持 `application/json` `GraphQueryResponse` 100% 兼容）；
  - `MemoHubEngine.read_uri()` 识别末尾为 `/graph.md` 或 `mem://graph.md` 的虚拟路径（拒绝路径穿越），调用 `self.query_graph(ctx, space_id, hops=2, as_of=as_of)`，L0 返回授权节点/实体/边计数摘要，L1/L2 返回封装好的 ` ```mermaid\n...\n``` ` Markdown 视图。

### 3. 96 题 Q1–Q12 基准、11 表擦除校验与 `v0.3.0` 发版
- `evals/q1_q12_benchmark.json` 完整继承 64 题 Q1–Q8，并新增 32 题中英双语用例：
  - `Q9_light_graph_and_rerank`（8 题）：1–2 跳扩展、私有实体隐藏、越权桥接阻断、`as_of` 历史跳点、Rerank 缺 Key `503` 快速失败与 Mock 精排/超时降级；
  - `Q10_dream_consolidation`（8 题）：同桶 `L2_observation` 归纳、Alice 私有不污染团队、指纹幂等、冗余 L1 去重与衰减刷新、并发失效/擦除屏障、共享衍生观察 GDPR 擦除；
  - `Q11_reflect_drilldown`（8 题）：默认只读零写入、有界 0–3 跳（含 L0 溯源）、`1..M` 反幻觉索引过滤、历史 `as_of` 禁止写回 `422`、私有混入防洗白 `403`、审批策略入队与安全写回；
  - `Q12_tool_log_offload_and_mermaid`（8 题）：超长堆栈脱敏卸载跳过 LLM 抽取、`mem://.../refs/*.md` L1/L2 渐进读、私有卸载 ACL 隔离、Personal `refs/*.md` 擦除零残留、`format=mermaid` 与 `mem://.../graph.md` 防注入转义及零私有节点泄露。
- `_count_erasure_residue()` 升级覆盖全部 **11 张 SQLite 表**（`memory_sources`、`memory_items`、`user_profiles`、`memory_provenance`、`memory_revisions`、`memory_vec`、`memory_fts`、`memory_slots`、`review_queue`、`memory_links`、`entities`）及 Personal `.md`（含 `observations/` 与 `refs/`）。
- 发版同步：`pyproject.toml`、`uv.lock`（`uv lock --offline` 保持官方 `pypi.org` URL）、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml`（校验 96/64/40 题）、`docs/reports/v0.3-eval-and-release-report.md`、`tests/test_v03_release_acceptance.py`（并同步调整 `tests/test_v02_release_acceptance.py` 保留历史报告与卫生校验而不再硬锁当前版本为 `0.2.0`）。

## Risks / Trade-offs

- **[Risk] `GET /v1/spaces/{space_id}/graph` 返回 `PlainTextResponse` 时若 FastAPI `response_model=GraphQueryResponse` 拦截非 JSON 响应** → FastAPI 对 `Response` 子类（如 `PlainTextResponse`）自动透传不跑 `response_model` 序列化，同时保留 `response_model=GraphQueryResponse` + `responses={200: {"content": {"text/vnd.mermaid": {"schema": {"type": "string"}}}}}` 确保 OpenAPI 3.1 `application/json` 与 `text/vnd.mermaid` 双契约均完整类型化。
- **[Risk] 既有 `tests/test_eval_benchmark.py` 与 `tests/test_v02_release_acceptance.py` 断言默认数据集为 64 题与当前版本为 `0.2.0`** → 在 Stage 1/2 显式同步更新这两个测试文件，确保 Q1–Q5（40）、Q1–Q8（64）、Q1–Q12（96）与历史 v0.2 报告校验全部持续受门禁保护。
