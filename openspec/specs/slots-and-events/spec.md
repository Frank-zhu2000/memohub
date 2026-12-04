# slots-and-events Specification

## Purpose

定义 MemoHub v0.2 M1 已交付的高风险结构化槽位（`memory_slots`）与签名幂等业务事件适配器（`POST /v1/spaces/{space_id}/events`），保障确定性状态读写、并发 CAS 保护、四档 ACL 隔离、最高优先级召回、URI/MD 投影与零残留擦除（基线版本：`main @ b48e0c2`）。

## Requirements

### Requirement: 高风险结构化槽位确定性读写与 CAS 乐观锁
系统 SHALL 提供确定性结构化槽位 `memory_slots`，支持严格键名校验、严格类型/枚举/无环 JSON 容器校验（`bool` 先于 `int`）、同步 `WriteGuard`（`reject_untrusted=True`）及版本乐观锁 `expected_version`。版本不匹配时 MUST 抛出 `ConflictError`（REST 映射为 HTTP `409 Conflict` 并返回 `detail`、`expected_version`、`actual_version`）。PostgreSQL 写入路径 MUST 在事务内通过无 NUL 字节的 Advisory Lock 与 `FOR UPDATE` 序列化同一槽位并发更新。

#### Scenario: 槽位创建、CAS 递增更新与过期版本 409 冲突
- **WHEN** 客户端依次以 `expected_version=0` 创建 `account.tier="free"`、`expected_version=1` 更新为 `"pro"`，再携带过期 `expected_version=1` 提交更新
- **THEN** 前两次调用 MUST 成功返回 `version=1` 与 `version=2`，第三次调用 MUST 返回 HTTP `409` 且附带 `expected_version=1`、`actual_version=2`

#### Scenario: 槽位支持带点号键名、双时间轴 as_of 与主动失效
- **WHEN** 客户端通过 `PUT / GET / POST :invalidate` 操作 `order.ORD-42.status` 并在更新后传入历史 `as_of` 查询
- **THEN** 路由 MUST 正确解析带点号 `slot_key` 与带冒号 `space_id`，历史 `as_of` 精确命中旧版本，失效操作在目标不存在时返回 `404`、CAS 不匹配时返回 `409`

### Requirement: 槽位四档 ACL、最高优先级召回与 mem:// / .md 投影
槽位读写、列举与召回 MUST 复用四档 SQL 下推 ACL 与 PG FORCE RLS。当 `RecallRequest.include_slots=True`（默认）时，`MemoHubEngine.recall()`（含超时降级路径）MUST 在预留画像预算后按最高优先级于 `budget_tokens` 内装填已授权活跃槽位返回至 `RecallResponse.slots`。槽位 MUST 投影至 `mem://.../slots/{slot_key}.md`（避免 `slots/persona.md` 与 `persona.md` 路径遮蔽）及 Personal 模式本地 `.md` 目录，并在主体擦除时实现零残留（含仅存在槽位的主体）。

#### Scenario: 预算受限时槽位优先于普通 L1 事实装填
- **WHEN** 主体同时存在高风险槽位与多条 L1 事实，且 `recall()` 的 `budget_tokens` 紧张
- **THEN** 系统 MUST 优先将已授权槽位装入 `RecallResponse.slots`，剩余预算再分配给 L1 事实

### Requirement: 签名幂等业务事件适配器与原子落库
系统 SHALL 提供 `POST /v1/spaces/{space_id}/events` 接入 `order`、`ticket`、`github_ci` 与 `generic` 四类业务事件：
- 当配置 `MEMOHUB_WEBHOOK_SIGNING_SECRET` 时，MUST 在 UTF-8 解码与 JSON 解析之前对原始线缆字节校验 `X-MemoHub-Signature-256` 或 `X-Hub-Signature-256`（64 位十六进制前置校验 + 恒定时间比较），缺失或错误签名 MUST 返回 HTTP `401`；
- 验签通过后若请求体为非法 UTF-8 字节或非法 JSON，MUST 返回 HTTP `422` 而非 `500`；
- 相同 `(tenant_id, space_id, kind, external_ref)` 重复投递 MUST 幂等返回 `deduplicated=True` 且不重复递增槽位版本；
- L0 事件源与衍生槽位更新 MUST 通过 `save_event_and_slots` 在单事务内原子提交。

#### Scenario: 原始字节 HMAC 验签与非法 UTF-8 载荷安全处置
- **WHEN** 已配置 Webhook 密钥时，客户端分别发送错误签名请求、有效签名但含非法 UTF-8 字节 `b"\xff\xfe"` 的请求，以及有效签名的 `order` 事件
- **THEN** 错误签名 MUST 返回 HTTP `401`，有效签名但非法 UTF-8 MUST 返回 HTTP `422`，合法签名事件 MUST 原子写入 L0 与对应 `order.<id>.*` 槽位并返回 HTTP `200`

### Requirement: 审批驱动的槽位 CAS 应用与快照撤回协同
由 `review_queue` 审批通过触发的 `slot_update` 写入 MUST 与直接 Slot API / 业务事件共享同一 CAS 乐观锁、`WriteGuard` 守卫与类型/Schema 校验路径；审批落库时 MUST 原子记录变更前快照（`previous_value`、`previous_version`、`applied_version`），并在 `retract` 时按同一 CAS 机制精确恢复旧值或失效（版本漂移返回 HTTP `409`）。

#### Scenario: 审批驱动的槽位写入遵循 WriteGuard 与 Schema 校验
- **WHEN** 某条待审 `slot_update` 提案包含违反目标槽位类型或包含 Prompt Injection 的建议值并触发审批
- **THEN** 系统 MUST 拒绝落库至 `memory_slots` 并返回 HTTP `422`
