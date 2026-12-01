# Spec Delta

## ADDED Requirements

### Requirement: 审批驱动的槽位 CAS 应用与快照撤回协同
由 `review_queue` 审批通过触发的 `slot_update` 写入 MUST 与直接 Slot API / 业务事件共享同一 CAS 乐观锁、`WriteGuard` 守卫与类型/Schema 校验路径；审批落库时 MUST 原子记录变更前快照（`previous_value`、`previous_version`、`applied_version`），并在 `retract` 时按同一 CAS 机制精确恢复旧值或失效（版本漂移返回 HTTP `409`）。

#### Scenario: 审批驱动的槽位写入遵循 WriteGuard 与 Schema 校验
- **WHEN** 某条待审 `slot_update` 提案包含违反目标槽位类型或包含 Prompt Injection 的建议值并触发审批
- **THEN** 系统 MUST 拒绝落库至 `memory_slots` 并返回 HTTP `422`
