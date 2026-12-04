# review-queue Specification

## Purpose

定义 MemoHub 团队共享审批队列（`review_queue`）能力，涵盖空间级 `review_policy` 策略配置、待审内容隔离、审阅权限与隐私边界、原子审批/驳回/提交者取消，以及带 CAS 快照保护的一键撤回（`retract`）。

## Requirements

### Requirement: 空间级 review_policy 策略配置与权限边界
系统 SHALL 复用 `spaces.config_json["review_policy"]`（合法取值 `none`、`restricted_only`、`team_and_restricted`、`all`；Personal 默认 `none`，Team/Project/Infra 默认 `restricted_only`）及可选 `review_require_self_approval`（默认 `false`）。修改配置（`PATCH /v1/spaces/{space_id}/config`）MUST 仅允许空间 `owner`、`admin` 角色或空间 `AclPermission.ADMIN`，非授权者返回 `403`，非法值返回 `422`。

#### Scenario: 空间管理员更新 review_policy 且非授权成员被 403 拦截
- **WHEN** 空间 `owner` 调用 `PATCH /v1/spaces/team:eng/config` 设置 `review_policy="team_and_restricted"`，随后普通 `member` 尝试修改同一配置
- **THEN** `owner` 的修改 MUST 成功持久化并立即生效，普通 `member` 的请求 MUST 返回 HTTP `403`

#### Scenario: 传入未定义策略值返回 422
- **WHEN** 管理员向 `PATCH /v1/spaces/team:eng/config` 提交 `review_policy="unknown_mode"`
- **THEN** 系统 MUST 拒绝更新并返回 HTTP `422`

#### Scenario: 审批人默认直通与严格自审开关生效
- **WHEN** 团队空间为默认 `restricted_only` 且 `review_require_self_approval=false`，空间 `owner` 通过 `retain` 写入 `restricted` 记忆；随后开启 `review_require_self_approval=true` 再次写入
- **THEN** 默认模式下 `owner` 的普通 `retain` 写入 MUST 直通落库，开启严格自审后 MUST 进入 `review_queue`；而任何对话槽位冲突提案与显式 `POST /reviews` 无论角色均 MUST 入队

### Requirement: 待审队列零索引污染隔离与隐私红线
系统 SHALL 将待审记忆与槽位提案完整负载仅存放在 `review_queue.payload_json`，审批前 MUST NOT 写入 `memory_items`、向量/FTS 索引或 `memory_slots`。同时 `visibility="private"` 普通记忆 MUST 永不进入团队审批流，且私有槽位冲突提案 MUST 仅对槽位所有者（`subject_id == ctx.user_id`）可见与可操作，连空间 `owner` 与 `admin` 亦不可越权读取。

#### Scenario: 待审团队记忆在审批前对 recall 与 mem:// 完全不可见
- **WHEN** 团队空间启用 `review_policy="team_and_restricted"`，普通成员提交一条 `visibility="team"` 记忆并完成批抽入队
- **THEN** 该提案 MUST 以 `status="pending"` 存入 `review_queue`，此时任何成员调用 `recall()` 与 `browse_uri()` MUST 返回零条该待审内容

#### Scenario: review_policy=all 绝不泄露他人 private 记忆或私有槽位提案
- **WHEN** 团队空间配置 `review_policy="all"`，成员 Alice 提交一条 `private` 普通记忆以及一条触发 Alice 私有槽位冲突的对话，随后空间 `admin` 列举审批队列
- **THEN** Alice 的 `private` 普通记忆 MUST 直接落库个人私有而不入队，且 `admin` 调用审批列举接口 MUST 看不到 Alice 的私有槽位冲突提案

### Requirement: 审阅队列列举、驳回与提交者取消
系统 SHALL 为 `review_queue` 提供权限受控的列举、详情查询、`reject` 与 `cancel` 操作：共享提案仅提交者与审批人（空间 `owner`、`admin` 角色或空间 `AclPermission.ADMIN`）可见；`reject` 仅审批人可执行；`cancel` 仅原提交者可对 `pending` 条目执行；非授权调用返回 HTTP `403`，对非 `pending` 条目重复决策返回 HTTP `409`。

#### Scenario: 提交者可取消自己的 pending 提案但不可审批或驳回
- **WHEN** 普通成员 Alice 提交一条团队记忆提案后，先尝试自行 `approve` 与 `reject`，再执行 `cancel`
- **THEN** `approve` 与 `reject` MUST 返回 HTTP `403`，`cancel` MUST 成功将状态置为 `cancelled`

### Requirement: 原子审批物化与槽位 CAS 冲突保护
审批人执行 `approve` MUST 在单事务内将 `pending` 条目置为 `approved` 并原子物化目标数据：普通记忆提案（`memory_item`）经 `WriteGuard` 与向量化后原子写入 `memory_items` + 向量/FTS + `memory_provenance` + `memory_revisions`；槽位提案（`slot_update`）按 `expected_version` 执行 CAS 写入并保存批准前快照，版本漂移时 MUST 回滚返回 HTTP `409` 且保持提案为 `pending`。

#### Scenario: 审批通过普通记忆后立即可召回且重复审批返回 409
- **WHEN** 空间 `owner` 对一条 `pending` 的 `restricted` 记忆提案执行 `approve`，随后再次对同一提案执行 `approve`
- **THEN** 首次审批 MUST 原子物化该记忆使其立即可被授权成员召回且队列状态变为 `approved`，第二次审批 MUST 返回 HTTP `409`

#### Scenario: 槽位待审期间版本漂移时审批触发 CAS 409 保护
- **WHEN** 针对 `account.tier`（v1）生成 `slot_update` 提案后，业务事件先将 `account.tier` 更新至 v2，随后管理员尝试批准该旧提案
- **THEN** 审批接口 MUST 抛出版本冲突并返回 HTTP `409`（含 `expected_version=1`、`actual_version=2`），且 `account.tier` v2 与原提案状态均不被破坏

### Requirement: 已审批记忆与槽位更新的一键撤回（retract）
审批人 SHALL 可对 `status="approved"` 条目执行 `retract` 并写 `memory_revisions` 与刷新 Personal `.md` 投影：普通记忆置为 `invalidated` 退出默认召回；槽位更新仅当当前版本仍等于批准快照 `applied_version` 时恢复 `previous_value`（或首次创建置 `invalidated`），若后续已被更高版本写入覆盖 MUST 返回 HTTP `409 Conflict` 绝不静默覆盖。

#### Scenario: 一键撤回已审批记忆立即退出召回并留痕
- **WHEN** 管理员对已审批落库的 `memory_item` 提案执行 `retract`
- **THEN** 目标记忆 MUST 置为 `invalidated` 不再出现在默认 `recall()` 中，队列状态变为 `retracted` 且 `memory_revisions` 新增撤回记录

#### Scenario: 一键撤回已审批槽位更新精确恢复前值且漂移时返回 409
- **WHEN** `account.tier` 由 v1（`"free"`）经审批更新为 v2（`"pro"`）后管理员执行 `retract`；另一用例中 v2 已先被业务事件推进至 v3（`"enterprise"`）再尝试 `retract`
- **THEN** 第一例 MUST 原子写入 v3（`"free"`）恢复批准前值并写 `memory_revisions` 与置状态为 `retracted`；第二例 MUST 返回 HTTP `409` 并保留 v3（`"enterprise"`）不变
