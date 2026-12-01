# Proposal

## Why

在 MemoHub v0.1 与 v0.2 M1 完成双模存储、四档 ACL、高风险结构化槽位 `memory_slots` 与签名业务事件后，团队共享记忆与关键业务状态仍缺少「写入前人工审批（Human-in-the-Loop）」与「误入库一键撤回（Retract）」防线：
1. 团队/企业空间中的高敏共享知识（`restricted` / `team`）若直接进入召回索引，可能将未经审核的噪音或错误结论扩散给所有成员；
2. 普通对话抽取出与已有高风险槽位（如 `account.tier`、`order.*.status`、`deploy.target`）相冲突的陈述时，绝不能静默覆写槽位，必须转为待审提案并由授权审批人显式确认；
3. 已审批通过的记忆或槽位更新一旦事后发现错误，需要一键撤回并保留完整审计轨迹（`memory_revisions`），同时防止覆盖之后发生的新版本确定性写入。

## What Changes

### 纳入范围（In Scope）
- 新增双库对称迁移 `003_v02_review_queue.sql`（SQLite + PostgreSQL `ENABLE` / `FORCE ROW LEVEL SECURITY`）与 `StorageRepository` 审批队列契约，并将 `review_queue` 纳入 `cascade_erase_subject` 零残留擦除；
- 复用 `spaces.config_json["review_policy"]` 实现空间级审批策略（`none` / `restricted_only` / `team_and_restricted` / `all`；Personal 默认 `none`，Team/Infra 默认 `restricted_only`），新增 `PATCH /v1/spaces/{space_id}/config`（仅限空间 `owner` / `admin` 角色）；
- 严守 `AGENTS.md` §2.3 隐私红线：`visibility="private"` 的普通记忆永不进入团队审批流；`review_policy="all"` 仅覆盖共享非私有档位（`team`/`restricted`/`agent`）；私有槽位冲突提案仅槽位本人可见与审批；
- 扩展 `BufferWorker` 与 `ModelRouter.extract_facts_and_profile()`：批抽前查询主体活跃 `memory_slots` 编号 `S1..SK` 传入 Prompt（UUID→整数防幻觉范式），输出可选 `slot_proposals` 并强制转入 `review_queue`（绝不直写槽位）；离线路由同步支持确定性冲突提案；
- 待审内容仅存 `review_queue.payload_json`（零污染向量/FTS 索引，绝不出现在正常 `recall()` 与 `mem://` 浏览中）；审批通过时原子物化至 `memory_items`（+ 向量/FTS/溯源）或按 CAS `expected_version` 原子写入 `memory_slots`（版本冲突返回 HTTP `409`）；
- 实现 `approve` / `reject` / `cancel`（提交者取消本人 `pending` 提案）/ `retract`（一键撤回：普通记忆置 `invalidated`，槽位更新按批准快照精确恢复旧值或首次创建失效，若槽位版本已漂移则返回 HTTP `409`），统一写 `memory_revisions` 并刷新投影；
- 新增 REST 审批与配置端点（`/v1/spaces/{space_id}/config`、`/v1/spaces/{space_id}/reviews*`）、2 个薄壳 MCP 工具（`memory_review_list`、`memory_review_decide`，总计 9 工具），同步 `packages/agent-plugin/skills/memohub-memory/SKILL.md` 与 `docs/openapi.json`。

### 明确排除（Non-Goals / Out of Scope）
- 不实现 v0.2 M3（独立 `LLM Proxy` 与 Cursor/OpenCode/Codex/AgentScope 多端薄壳）或 v0.2 M4（64 题 Q1–Q8 与固定云端 Judge）；
- 不实现任何 v0.3–v1.0 远期能力（`entity`/`memory_link` 轻图、Reflect 问答、夜间 Dream 归纳、`refs/*.md` 工具日志卸载、Web 治理控制台、删除证明报告与 KMS 毁钥）；
- 不引入外部消息队列、通知推送通道或第三方审批流引擎。

## Capabilities

### New Capabilities
- `review-queue`: 团队共享记忆与高风险槽位冲突提案的审批队列全生命周期（策略判定、待审隔离、原子审批/驳回/提交者取消、带 CAS 快照保护的一键撤回与审计追踪）。

### Modified Capabilities
- `dual-storage-acl`: 新增 `003_v02_review_queue.sql` 双库 DDL 与 PG `FORCE RLS`、空间配置持久化接口，以及 `cascade_erase_subject` 对 `review_queue` 的零残留擦除。
- `memory-lifecycle-bitemporal`: `Per-User Buffer` 批抽按空间 `review_policy` 对非私有共享记忆分流至 `review_queue`，并向抽取上下文注入主体活跃槽位 `S1..SK` 映射以生成 `slot_proposals` 冲突提案。
- `slots-and-events`: 支持由 `review_queue` 审批通过后触发的 CAS 槽位写入与带版本漂移保护的精确回滚/失效撤回。
- `thin-shells-api-mcp`: 扩展 REST 审批与空间配置路由、MCP 工具至 9 个（新增 `memory_review_list` 与 `memory_review_decide`），并保持 `SKILL.md`、AST 边界与 `docs/openapi.json` 严格同步。

## Impact

- **存储与迁移**：`src/memohub/storage/migrations/{sqlite,postgres}/003_v02_review_queue.sql`、`src/memohub/storage/base.py`、`sqlite_repo.py`、`postgres_repo.py`、`tests/storage_contract.py`、`tests/test_postgres_repo.py`。
- **内核与模型**：`src/memohub/models.py`、`src/memohub/core/llm_router.py`、`src/memohub/core/buffer_worker.py`、`src/memohub/core/engine.py`。
- **薄壳与文档**：`src/memohub/api/app.py`、`src/memohub/mcp_server/server.py`、`packages/agent-plugin/skills/memohub-memory/SKILL.md`、`packages/agent-plugin/README.md`、`docs/openapi.json`。
- **测试门禁**：新增 `tests/test_v02_review_queue.py`，并同步更新 OpenAPI / MCP / Agent Plugin 契约测试（`ruff` + `pytest -v -W error` + `memohub eval --json` + GitHub Actions 3-job CI）。
