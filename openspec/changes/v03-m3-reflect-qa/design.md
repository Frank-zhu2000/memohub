# Design

## Context

MemoHub 已在 v0.3-M1/M2 完成双库 11 表关系型轻图、可选云端 Rerank、同可见性桶 `L2_observation` 归纳与 Dream 整理。v0.3-M3 在**零新增数据表、零修改 `StorageRepository` 44 方法契约**的前提下，于厚内核 `MemoHubEngine` 与 `ModelRouter` 实现有界 ≤3 跳下钻推理问答 `Reflect`（`POST /v1/spaces/{space_id}/reflect`），并在 MCP 薄壳层注册第 10 个纯 HTTP 转发工具 `memory_reflect`。

## Goals / Non-Goals

**Goals:**
- `POST /v1/spaces/{space_id}/reflect` 默认严格只读（`save_as_observation=False`）；
- 有界 `max_hops: 0..3` 授权证据收集（`0` = Profile + Slots + RRF 种子；`1` = +1 跳轻图；`2` = +2 跳轻图 + 补充 `L2_observation`；`3` = +Top-3 授权记忆的 L0 溯源正文下钻），严格复用 `self.recall()` 与 `repo.get_provenance()` 保持四档 SQL ACL、`as_of`、`uri_prefix`、`RecallFilters` 与 `budget_tokens` 一致；
- 严格 `1..M` 整数编号防幻觉引用映射，过滤所有越界、非整型或布尔幻觉索引；
- 当显式 `save_as_observation=True` 时，强制施加 **全量喂入证据的隐私防降级守卫**（防洗白 `private`/`restricted`/`agent` 为 `team`）、`WriteGuard` 净化、空间写 ACL、空间 `review_policy` 审批路由及 `subject_sync_guard` 串行 Personal `.md` 同步；
- 注册第 10 个纯 HTTP 薄壳 MCP 工具 `memory_reflect` 并保持 `SKILL.md`、`README.md` 与 `docs/openapi.json` 零漂移。

**Non-Goals:**
- 不新增数据库表或新的存储层抽象方法；
- 不允许 `Reflect` 在默认只读模式下写入任何记忆或审批记录；
- 不实现 v0.3-M4（`refs/*.md` 工具日志卸载 / Mermaid / 96 题评测 / `v0.3.0`）或 v1.0 特性。

## Decisions

### 1. 领域模型与路由契约
- `ReflectRequest`: `query: str (min_length=1)`, `subject_id: str | None = None`, `as_of: datetime | None = None`, `budget_tokens: int = Field(default=3072, ge=128, le=16384)`, `max_hops: int = Field(default=2, ge=0, le=3)`, `top_k: int = Field(default=8, ge=1, le=30)`, `include_profile: bool = True`, `include_slots: bool = True`, `uri_prefix: str | None = None`, `filters: RecallFilters | None = None`, `enable_rerank: bool | None = None`, `save_as_observation: bool = False`, `visibility: Visibility | None = None`。
- `ReflectCitation`: `index: int (ge=1)`, `kind: Literal["memory", "observation", "slot", "profile", "source"]`, `memory_id`, `slot_key`, `source_id`, `uri_path`, `visibility`, `excerpt`。
- `ReflectSynthesisResult`: `answer: str`, `cited_indices: list[int]`, `confidence: float`。
- `ReflectResponse`: `space_id`, `answer`, `citations`, `evidence_count`, `hops_executed`, `saved_observation_id`, `review_id`, `used_tokens_estimate`, `degraded`, `latency_ms`。

### 2. 有界 ≤3 跳证据收集与防幻觉引用映射
- **跳数语义**：
  - `hops = min(req.max_hops, 2)` 传给 `self.recall(...)` 完成 Profile、Slots、RRF 种子与 0–2 跳轻图召回（天然复用 4 档 SQL ACL、`as_of`、`uri_prefix`、`RecallFilters`、可选 Rerank 快速失败与超时降级）；
  - 当 `req.max_hops >= 2` 且召回项中不含 `L2_observation` 且 `filters.layers` 允许 `L2_observation` 时，在 `budget_tokens` 内追加至多 4 条授权 `L2_observation`（按 `as_of`/`uri_prefix` 过滤）；
  - 当 `req.max_hops == 3` 时，对 Top-3 授权记忆调用 `repo.get_provenance(ctx, item.id)` 补充有界截断（≤400 字符）的 L0 溯源正文证据；
  - 统计 `hops_executed`：基础层 `0`；若含轻图扩展或观察层则记录实际执行层级 `1`/`2`；若成功下钻 L0 溯源则记录 `3`（且严格 `<= req.max_hops`）。
- **编号与预算封装**：将收集到的授权证据依次编为 `[1]..[M]`，每增加一条即核算 `estimate_tokens`，绝不超出 `req.budget_tokens`；仅将 `(index, formatted_text)` 传入 `router.reflect(query, evidence)`。
- **反幻觉过滤**：对模型返回的 `cited_indices` 严格校验 `isinstance(idx, int) and not isinstance(idx, bool) and idx in evidence_map`，按首次出现去重映射为真实 `ReflectCitation`。

### 3. `save_as_observation=True` 隐私防降级与治理守卫
- **防隐私洗白（检查全部喂入 LLM 的证据集合，而不仅是最终引用的子集）**：
  - 若喂入证据中含任意 `Visibility.PRIVATE`（或 Personal `UserProfile`）条目：目标可见性 MUST 只能是 `Visibility.PRIVATE`（`user_id == ctx.user_id`），显式请求 `TEAM`/`RESTRICTED`/`AGENT` 时立即抛 `PermissionError`（HTTP `403`）；
  - 若喂入证据中含 `Visibility.RESTRICTED` 条目：禁止写回为 `Visibility.TEAM`（`PermissionError`）；仅允许写回为 `PRIVATE`（本人）或同受限 URI 桶（若所有受限证据共属同一归一化受限桶且调用者具备该桶写权限，跨多个不同受限桶请求写回 `RESTRICTED` 时拒绝 `PermissionError`）；
  - 若喂入证据中含 `Visibility.AGENT` 条目：禁止写回为 `Visibility.TEAM`（`PermissionError`）；
  - 当 `req.visibility is None` 时自动选择合法最安全默认可见性（Personal 空间或含 `PRIVATE` 证据 → `PRIVATE`；全为同一 `RESTRICTED` 桶 → 该桶 `RESTRICTED`；全为 `AGENT` → `AGENT`；否则 `TEAM`）。
- **WriteGuard & 审批路由 & 写库**：
  - 对 `synthesis.answer` 执行 `self.guard.inspect_and_redact()`（高置信注入直接抛 `WriteBlockedError` -> `422`，`untrusted` 跳过写回）；
  - 校验空间写权限与目标可见性写权限；
  - 调用 `_should_route_to_review(space, target_visibility)`：若需审批则创建 `ReviewItem(kind=ReviewKind.MEMORY_ITEM, visibility=target_visibility, ...)` 返回 `review_id` 且零直接写入 `memory_items`；
  - 否则生成 `L2_observation`（URI 走 `build_observation_uri`）：若存在同桶活跃父记忆则优先经 `commit_dream_observation(..., supersede_existing_in_bucket=False)` 原子落库保留完整血缘与 `FOR SHARE` 屏障（若并发漂移返回 `None` 则安全跳过不写幽灵）；若仅源自 Profile/Slots 则经 `upsert_memory` 落库；Personal 模式在 `subject_sync_guard` 内同步 `observations/*.md`。

### 4. 第 10 个薄壳 MCP 工具 `memory_reflect`
- 位于 `src/memohub/mcp_server/server.py`，纯 HTTP `POST /v1/spaces/{_encode_segment(target_space)}/reflect`，零内核/存储导入、零 `.repo` 访问；
- 同步更新 `packages/agent-plugin/skills/memohub-memory/SKILL.md`（完整 10 节 + 反引号参数对齐）、`packages/agent-plugin/README.md`、`README.md`、`tests/test_mcp_server.py` 与 `tests/test_agent_plugin_package.py`。
