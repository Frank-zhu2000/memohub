# Proposal: v11-m1-rag-grep-and-recall-quality

## Why

MemoHub `v1.0.0` 已打通同核双模、四档 SQL ACL、PG16 16 表 `FORCE RLS`、KMS+S3 密文冷归档、可验证 RTBF 毁钥证书与四维配额成本台账，但在真实编码与企业知识问答场景中存在四项明显短板：
1. **缺少低成本文档 RAG 轨道**：参考文档、代码文件或长资料走标准 `retain` 都会触发昂贵 LLM 事实抽取，且无法与提取记忆同查融合；
2. **缺少受 ACL/RLS 约束的精确 `grep` 与文件式薄壳交互**：Coding Agent 无法对 `mem://` 下的记忆、文档切块和卸载日志做精确正则/子串行号定位，也无法通过熟悉的 `ls / cat / grep` 语义文件指令节省 Token；
3. **长会话与多轮检索存在重复与噪音**：缺少跨轮 `session_id` 去重、来源多样性配额、实体标签（`tags`）过滤、长会话前缀 Diff 增量摄取与中文相对时间解析；
4. **超时降级粒度过粗**：当前 `recall_timeout_ms` 超时直接放弃检索退回 `profile + slots`，未能按架构设计“优先跳过 Rerank 与图扩展、保基础混合召回”。

本里程碑作为 `v1.1.0` 的首个 OpenSpec 变更（M1），严守 DB 唯一真相源、双库对称与薄壳 AST 边界，一次性补齐 **Memory + RAG + `grep` 融合**与**核心召回质量工程增强**，并为 `v1.2.0` 多模态附件与外部连接器预留数据表扩展字段。

## What Changes

### 纳入范围（In Scope）
1. **双库对称迁移 `008_v11_resources_and_tags.sql`（16 表 → 19 表）**：
   - 新增 `memory_resources`、`resource_chunks`、`memory_tags` 三张表（SQLite + PG16 `FORCE RLS` 全覆盖），其中 `memory_resources` 预留 `v1.2.0` 扩展列（`media_type`、`attachment_uri`、`source_connector`、`external_etag`）；
   - SQLite 新增 `resource_chunks_vec`（`sqlite-vec`）与 `resource_chunks_fts`（`jieba` FTS5），PG16 新增 `embedding vector({{EMBEDDING_DIM}})` HNSW 与 `fts_tsv` GIN 索引；
   - `cascade_erase_subject` 同步覆盖 `memory_resources`、`resource_chunks` 与 `memory_tags`，保持 19 表及缓存/本地 `.md` 残留严格为 `0`。
2. **纯文档 RAG 轨道与长会话前缀 Diff**：
   - `POST /v1/spaces/{space_id}/retain` 新增可选 `task_type: "memory" | "rag_only"`（默认 `"memory"`，向后兼容）、`tags: list[str]`（每条最多 5 个规范化标签）及基于 `external_ref` 的长会话前缀 Diff 增量去重；
   - `task_type="rag_only"` 经同步 `WriteGuard` 脱敏/拦截后跳过 LLM 事实抽取，按标题/代码围栏确定性分块并记录 `start_line` / `end_line`、生成 `jieba` `fts_tokens` 与商用 Embedding 写入 `memory_resources` + `resource_chunks`（支持资源列表查询与按 ID 删除）。
3. **Memory + RAG 同查、意图/时间路由与召回质量增强**：
   - `POST /v1/spaces/{space_id}/recall` 新增 `search_mode: "hybrid" | "memories" | "resources"`（默认保持 `"memories"` 以完全向后兼容既有测试，显式传 `"hybrid"` 或 `"resources"` 时融合/检索文档切块）、`tags: list[str]` SQL 下推过滤、`session_id` / `exclude_memory_ids` 跨轮去重（缓存键绑定 `tenant_id + space_id + caller_scope + session_id`）、`max_per_source` 来源多样性上限；
   - 新增确定性优先 **Query Intent & 中文相对时间解析器**（自动解析如“昨天/上周/上个月/2026年3月”等中英时间范围并支持零查询短路判定）；
   - 升级细粒度超时降级：优先在预算紧张或子阶段超时时跳过 Rerank 与图扩展，保留核心 Vector+BM25 RRF 混合召回结果。
4. **受强 ACL/RLS 约束的 `POST /v1/uri/grep`、`mem://` 扩展视图与跨平台薄壳**：
   - 新增 `POST /v1/uri/grep`（正则/子串检索 `mem://memories/`、`mem://resources/`、`mem://refs/`、`mem://slots/`，SQL 下推四档 ACL 与 PG `FORCE RLS`，内置模式长度/复杂度护栏与超时保护防 ReDoS，返回 `uri` + `start_line`/`end_line` + 匹配片段）；
   - 新增 `GET /v1/spaces/{space_id}/tags`、`GET /v1/spaces/{space_id}/resources`、`DELETE /v1/spaces/{space_id}/resources/{resource_id}`；
   - `mem://` 虚拟目录新增 `mem://resources/` 与 `mem://timeline/`（跨日期主题目录视图）；
   - 新增第 12 个纯 HTTP MCP 工具 `memory_grep`（同步更新 `SKILL.md`）与跨平台零内核虚拟文件薄壳 `memohub-bash`（`src/memohub/bash_shell/` + CLI `memohub fs` / `memohub grep`，默认语义 `grep` 调 `/recall`，带正则/精确参数调 `/v1/uri/grep`，纳入薄壳 AST 门禁）。

### 明确排除（Non-Goals / Out of Scope）
- **不做** `v1.1-M2` 的记忆演化深化（四动作 Dream、`procedure` 专职轨、`Mental Models / Pages`、单源失效 `retractions` 重算、语义遗忘、可选 `MEMOHUB_DECISION_MODEL_*`）；
- **不做** `v1.1-M3` 的按目标上下文压缩（`/compact-context`）、`/console` 人工编辑/回滚/重抽、OTLP Tracing、S3 删除证书归档与 `Scoped API Key`；
- **不做** `v1.1-M4` 的 `MemoryBench` 适配器、`eval --diagnose` 与 `Q1–Q20` 发版；
- **不做** `v1.2.0` 的二进制图片/PDF 多模态存储与外部连接器（仅在 `memory_resources` 预留只读兼容字段）；
- **不做** FUSE/NFS 内核挂载守护进程，不引入 FAISS/Zvec/Neo4j/OpenViking AGPL 代码。

## Capabilities

### New Capabilities
- `rag-resources-and-grep`: 独立双模文档资源与切块存储（`memory_resources` / `resource_chunks`）、`rag_only` 确定性标题/代码分块、强 ACL/RLS 下推 `POST /v1/uri/grep`（防 ReDoS）、`mem://resources/` 与 `mem://timeline/` 视图，以及跨平台零内核虚拟文件薄壳 `memohub-bash`。

### Modified Capabilities
- `dual-storage-acl`: 扩展顺序迁移至 `008_v11_resources_and_tags.sql`（PG 共 19 张 `FORCE RLS` 表），同步扩展 `StorageRepository` 对称方法与 `cascade_erase_subject` 19 表零残留契约。
- `memory-lifecycle-bitemporal`: 扩展 `retain()` 支持 `task_type`（`memory` / `rag_only`）、受控实体 `tags`（最多 5 个）与基于 `external_ref` 的长会话前缀 Diff 增量去重。
- `recall-profile-uri`: 扩展 `recall()` 支持 `search_mode`（`memories` / `resources` / `hybrid`）、`tags` SQL 过滤、跨轮 `session_id` 去重、来源多样性上限、确定性意图/中文相对时间路由、细粒度超时降级及 `mem://resources/`、`mem://timeline/` 浏览。
- `thin-shells-api-mcp`: 扩展 REST/OpenAPI 快照（`grep`、`tags`、`resources`）、注册第 12 个 MCP 工具 `memory_grep`（对齐 `SKILL.md`）、新增 `src/memohub/bash_shell/` 纳入薄壳 AST 架构边界门禁。

## Impact

- **存储与模型**：`src/memohub/models.py`、`src/memohub/storage/base.py`、`sqlite_repo.py`、`postgres_repo.py`、`migrations/{sqlite,postgres}/008_v11_resources_and_tags.sql`。
- **厚内核模块**：新增 `src/memohub/core/resource_chunker.py`、`src/memohub/core/query_router.py`、`src/memohub/core/grep_service.py`；扩展 `core/engine.py`、`core/buffer_worker.py`、`core/recall_assembler.py`、`core/uri_projector.py`、`core/erasure.py`。
- **薄壳与接口**：`src/memohub/api/app.py`、`src/memohub/mcp_server/server.py`、`src/memohub/cli.py`、新增 `src/memohub/bash_shell/`、`packages/agent-plugin/skills/memohub-memory/SKILL.md`、`docs/openapi.json`、`pyproject.toml`（可选 `memohub-bash` CLI 入口）。
- **兼容性**：默认 `task_type="memory"` 与默认 `search_mode="memories"` 100% 保持既有 API、MCP 与 128/96/64/40 基准向后兼容，无破坏性变更（Zero Breaking Changes）。
