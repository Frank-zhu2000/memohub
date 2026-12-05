# MemoHub v1.1 Master Roadmap（认知深化 × Memory+RAG/grep 融合 × 原图治理补全 × 公开基准与归因）

> 状态：已对齐拍板（`/grill-me` 9/9 决策收口，基线 `main @ 2a55387` / `v1.0.0`）
> 执行模式：OpenSpec (`spec-driven`) + TDD + PR Merged（独立分支、`pytest -v -W error`、`ruff`、薄壳 AST 边界门禁、3-Job CI 全绿后 Squash Merge）

---

## 1. 战略定位与 9/9 `/grill-me` 拍板总则

结合对 **Hindsight、Graphiti、Mem0 v3、OpenViking、ReMe、Supermemory** 六大参考体系的源码级调研与 MemoHub 原始架构图盘点，`v1.1.0` 旨在把 MemoHub 从“企业合规最强开源记忆中台”进一步升级为 **“100% 真开源、可私有化部署的开源企业级 Memory + RAG + 认知演进引擎”**。

以下 9 条拍板决策为 `v1.1` / `v1.2` 全周期强制约束：

1. **双波演进节奏**：`v1.1.0` 聚焦「Memory+RAG/`grep` 融合、记忆模型与演化深化、目标感知上下文压缩、原图运营治理补齐、公开基准与失败归因」；「加密多模态附件与外部数据源连接器」安排在 `v1.2.0`，但 `v1.1.0` 建表与契约预先留好无痛扩展字段。
2. **写入抽取采用“混合稳健双时间轴”**：保留高置信冲突的写时 `valid_to` 截断（守住 `as_of` 时间旅行硬门禁，绝不物理覆盖），同时吸收 Mem0 v3 与 Supermemory 精华——**Agent/Assistant 确认事实一等公民化**、**冲突低置信或解析异常时保守降级为 ADD 防误杀**、**临时时效事件自动填充 `valid_to` 到期退出默认召回**、新增**空间级 `extraction_guide` + 请求级 `supporting_context`** 抑制长期记忆漂移。
3. **L2/L3 演进与溯源重算边界（核心全上 + 轻量化约束）**：
   - `DreamWorker` 升级为 **`CREATE / CORROBORATE / REFINE / CORRECT`** 四动作精细演化；
   - 建立 **`FactType.PROCEDURE`（SOP/工具调用经验）专职演化轨** + 命中正负反馈权重；
   - 补齐 `extends / derives` 关系边，低置信高阶推断自动路由进现有 `review_queue`；
   - 补齐原图 **单源失效/删除后的 `retractions` 联级撤回与受影响 `L2_observation` 局部重算**；
   - 补齐原图 **Mental Models / Pages（常驻零 LLM 专题页，增量刷新 + Redis 缓存）** 与 **轻量 JSON 模板画像**；
   - 轻量**实体别名消解** + 空间 JSON 本体白名单（不做重型动态社区聚类）。
4. **文档 RAG 独立双模建模（`memory_resources` + `resource_chunks`）**：与 `memory_items` 解耦（不污染活跃记忆配额、实体图与 Dream）；双库对称（SQLite + PG16 `FORCE RLS` + `jieba` FTS5/GIN + 向量索引）；支持 `task_type="rag_only"`（按标题/代码边界分块并保留 `start_line`/`end_line`，跳过昂贵 LLM 事实抽取省 5× 成本）；`recall` 支持 `search_mode="hybrid" | "memories" | "resources"`；预留 `v1.2.0` 字段（`media_type`、`attachment_uri`、`source_connector`、`external_etag`）。
5. **跨平台零内核 `grep` 与 SMFS 风格交互 + 按目标上下文压缩**：
   - 服务端提供受 SQL ACL / PG `FORCE RLS` 强制下推的 **`POST /v1/uri/grep`**（防 ReDoS + 精确行号片段）、确定性优先的 **Query Intent & 中文相对时间路由器**、**细粒度超时降级**（超时优先跳过 Rerank 与图扩展，保留基础混合召回）；
   - 服务端提供 **`POST /v1/spaces/{space_id}/compact-context`**（确定性保护 + 按 `goal`/`next_action` 评判旧工具结果，低价值项经 `WriteGuard` 自动卸载为 `mem://.../refs/*.md` 可恢复指针）；
   - 薄壳层提供 MCP `memory_grep` / `memory_compact_context` 与跨平台虚拟文件工具 **`memohub-bash`**（默认语义 `grep` 走混合召回，带正则 flag 直通 `/v1/uri/grep`，不做 FUSE/NFS 内核挂载以保 Windows/Docker 零依赖）。
6. **原图企业治理缺口精收**：`v1.1.0` 补齐 **`/console` + API 人工编辑记忆（`PATCH /v1/memories/{id}`）、版本修订一键回滚（`:rollback`）、按 `prompt_version` 批量重抽（`POST /v1/spaces/{space_id}/re-extract`）**、**删除证书同步归档至对象存储**、**零开销可选 OTLP/Langfuse Tracing**、**`/mcp/{space_id}` 路径挂载与按空间 `Scoped API Key`**。
7. **评测策略（开发先行、M4 统一跑分与归因）**：先按 M1–M3 顺序完成核心能力落地，在 M4 统一接入 MIT 开源 **`MemoryBench`**（`LongMemEval-S` + `LoCoMo`）输出准确率/延迟/Token 对比报告，并上线基于 `memory_sources + memory_revisions` 的轻量失败归因诊断器（`memohub eval --diagnose`，不做自动改代码多 Agent 循环）。
8. **`v1.2.0` 多模态与外部数据源预留方向（研发与知识协作优先）**：加密多模态附件底座 `memory_attachments`（复用 KMS+S3+RTBF 毁钥零残留）+ 图片 VLM 记忆/原图回看 + PDF/Markdown/Code 骨架解析；外部数据源首发本地 `memohub watch`、Git 仓库导入、CloudEvents 1.0 事件因果边与 GitHub/飞书连接器。
9. **可选决策小模型配置面**：新增可选 `MEMOHUB_DECISION_MODEL_*`（`base_url` / `api_key` / `model` / `timeout_s`），未配置时默认无缝复用 `MEMOHUB_LLM_*`（零新增必填项），且统一纳入 `usage_ledger`（`compact` / `route`）与租户配额统计；显式配置但缺 Key 时按红线 #3 快速抛 `ConfigurationError`。

---

## 2. 不可违背约束与刻意排除范围（Non-Goals）

### 强制约束
1. **8 条既有架构红线 100% 保持**：同核双模（SQLite ↔ PG16 `FORCE RLS`）、纯 Python 净室自研、强制云端小模型+商用 Embedding、1 厚内核 + 4 薄壳 AST 边界门禁、DB 唯一真相源、零 AGPL / PolyForm NC 代码污染、Windows UTF-8 规范、零明文凭据与 PR Merged 纪律。
2. **3 条硬 CI 门禁扩展覆盖全部新表**：
   - 跨租户与四档 ACL 越权召回/grep/洞察泄露严格为 `0`；
   - `cascade_erase_subject` 在包含新表（`memory_resources`、`resource_chunks`、`memory_tags`、`mental_models`、`entity_aliases`、`scoped_api_keys` 等）及缓存/归档/本地 `.md` 后残留严格为 `0`；
   - 双时间轴 `as_of` 半开区间 `[valid_from, valid_to)` 精确语义零退化。

### 刻意排除（Non-Goals）
- **不退回**“Markdown 文件做真相源 + 单机内存索引”（不照搬 ReMe `.jsonl.zst`）；
- **不引入** Neo4j / FalkorDB / FAISS / Zvec / AgentScope 重型依赖或 AGPL OpenViking / PolyForm NC `memt-1.0` 代码；
- **不做** FUSE/NFS 内核挂载驱动、Electron 桌面端/桌宠/移动端、内置主动任务执行器（Remy/截屏/行情/ASR-TTS）；
- **不把** Go 独立 OBO+Replay 网关、大租户独立 PG Schema、Redis 任务队列迁移、协同画布 Canvas 拉入 `v1.1.0`（留待 `v2.0` 或独立企业外挂模块）。

---

## 3. `v1.1.0` 四阶段 OpenSpec 里程碑切分（M1–M4）

| 里程碑 | OpenSpec Change ID | 核心交付物 | 关键验收门禁 |
| :--- | :--- | :--- | :--- |
| **v1.1-M1** | `v11-m1-rag-grep-and-recall-quality` | `008_v11_resources_and_tags.sql`（`memory_resources`、`resource_chunks`、`memory_tags` 双库对称 + PG `FORCE RLS`，共 19 张隔离表，预留 `v1.2` 多模态/连接器字段）；`retain` 支持 `task_type="rag_only"`（标题/代码分块+行号）与会话前缀 Diff；`recall` 支持 `search_mode="hybrid"\|"memories"\|"resources"`、跨轮 `session_id` 去重、来源多样性上限、`tags` 过滤、确定性优先 Query Intent & 中文相对时间路由、细粒度超时降级；强 ACL/RLS 下推 `POST /v1/uri/grep`（防 ReDoS）；`mem://resources/` 与 `mem://timeline/`；MCP `memory_grep` + 跨平台虚拟文件薄壳 `memohub-bash` | 新表 PG `FORCE RLS` 契约全绿；`grep`/资源召回跨租户与四档 ACL 零泄露；`cascade_erase_subject` 19 表零残留；`memohub-bash` 过薄壳 AST 门禁；OpenAPI 同步 |
| **v1.1-M2** | `v11-m2-memory-evolution-and-mental-models` | `009_v11_evolution_and_mental_models.sql`（`mental_models`、`entity_aliases` 双库对称 + PG `FORCE RLS`）；混合稳健双时间轴（Agent 事实一等化、冲突低置信保底 ADD、临时事件自动 `valid_to` 过期、空间 `extraction_guide` & `supporting_context`）；语义遗忘 `POST /v1/spaces/{space_id}/memories:semantic-forget`（强制 `dry_run` 预览）；`DreamWorker` 四动作 + `procedure` 专职演化轨（正负反馈）+ `extends`/`derives` 低置信进 `review_queue` + 同桶只读 `GET /insights`；**单源失效后 `retractions` 联级观察重算**；**Mental Models / Pages** 零 LLM 专题页与 JSON 模板画像 + 轻量实体别名消解与空间 JSON 本体白名单；可选 `MEMOHUB_DECISION_MODEL_*` 配置槽位 | 临时事件到期自动退出默认召回、`as_of` 回放仍可见；单源 `:invalidate` 后关联观察精确重算无脏残留；Mental Models 零 LLM 毫秒直读且防私有洗白；全表擦除零残留 |
| **v1.1-M3** | `v11-m3-compaction-console-ops-and-otel` | `010_v11_scoped_keys.sql`（`scoped_api_keys` 哈希存储 + PG `FORCE RLS`）；按目标上下文压缩 `POST /v1/spaces/{space_id}/compact-context` + MCP `memory_compact_context`（确定性保护 + Decision Model 打分入 `usage_ledger` + 低价值工具结果经 `WriteGuard` 卸载 `refs/*.md`）；`/console` + API 补齐 **人工编辑（`PATCH /v1/memories/{id}`）、版本一键 `:rollback`、按 `prompt_version` 批量重抽**；删除证书同步归档对象存储（启用 S3 时）；零开销可选 OTLP/Langfuse Tracing（零 PII 泄露）；`/mcp/{space_id}` 路径挂载与按空间 `Scoped API Key` | 压缩保持必保消息 100% 无损且脱敏可回读；编辑/回滚/重抽写 `memory_revisions` 且不破 ACL；Scoped Key 越空间返 `403`；S3 删除证明归档与验签闭环；薄壳 AST 零违规 |
| **v1.1-M4** | `v11-m4-benchmarks-diagnoser-and-release` | MIT `MemoryBench` Provider Adapter（支持 `LongMemEval-S` & `LoCoMo`，输出准确率 / 延迟 / Query Token 对比报告）；基于 `memory_sources + memory_revisions` 的轻量失败归因诊断器 `memohub eval --diagnose`（4 类根因定位）；扩充默认离线回归基准至 `Q1–Q20`（全覆盖 M1–M3 新能力，保持 128/96/64/40 向后兼容）；PyPI 发版打包工作流（`memohub`）与 `memohub-cloud` 全栈真机验收报告，发布 `v1.1.0` | `Q1–Q20` + 历史 4 套基准 100% PASS；`MemoryBench` 端到端跑通；`eval --diagnose` 输出确定性归因报告；3-Job CI + Helm + PG `FORCE RLS` 全绿；Tag `v1.1.0` |

---

## 4. `v1.2.0` 预留路线预览（研发与知识协作多模态 × 外部数据源）

- **`v1.2-M1`**：`memory_attachments`（复用 KMS 主体独立 DEK `AES-256-GCM` 密文落对象存储/本地受控目录 + `max_storage_bytes` 计费 + RTBF 毁钥零残留回扫）+ 图片 VLM 记忆抽取与 `mem://.../attachments/<id>` 原图回看 + 可选 `ParserRegistry`（PDF / Markdown / Code 骨架解析，产出文本强制统一过 `WriteGuard`）。
- **`v1.2-M2`**：本地热监听薄壳 `memohub watch <dir>` + Git 历史/代码仓导入 `memohub ingest-git` + 扩展 `/events` 支持 **CloudEvents 1.0** 并按发生时间自动建因果边 + 首批企业外部连接器（GitHub / 飞书增量同步薄壳）。
