# Spec Delta

## MODIFIED Requirements

### Requirement: DB-backed Per-User Buffer 批抽、双层去重与 UUID→整数映射
`POST /v1/spaces/{space_id}/retain` MUST 同步写入 L0 `memory_sources`（`extract_status='pending'`）并返回 HTTP `202` 与 `operation_id`。批抽 MUST 保证 L0/L1 双层 MD5 去重、并发擦除纪元屏障，以及仅向 LLM 暴露既有活跃事实 `1..N` 与主体活跃槽位 `S1..SK` 的整数映射（后端校验并忽略越界编号）。命中空间 `review_policy` 的非私有共享事实与所有合法 `slot_proposals` 冲突提案 MUST 分流写入 `review_queue`；直接落库的 L1 事实 MUST 同步抽取可见性桶隔离的轻量实体及 `entity_cooccurrence`/`causal`/`supersedes` 链接。

#### Scenario: 重复提交相同内容命中 L0 幂等去重
- **WHEN** 同一主体在同空间两次提交相同正文
- **THEN** 第二次请求 MUST 复用首次 `source_id`、标记 `deduplicated=True` 且不重复入队

#### Scenario: 越界整数索引不会误失效真实记忆
- **WHEN** LLM 抽取结果中 `invalidate_indices` 或 `supersedes_indices` 包含超出 `1..N` 的编号或非整数值
- **THEN** `BufferWorker` MUST 静默忽略非法索引且不影响其他合法事实落库

#### Scenario: 对话抽取命中活跃槽位冲突时生成 review_queue 提案而非覆写槽位
- **WHEN** 主体存在活跃槽位 `account.tier="pro"`（v1），用户通过普通对话 `retain` 说出“我的账号等级已经降级成 free 了”并触发批抽
- **THEN** `memory_slots` 中 `account.tier` MUST 仍保持 `"pro"`（v1）不变，且 `review_queue` MUST 新增一条绑定 `expected_version=1`、建议新值 `"free"` 的 `pending` 槽位更新提案

#### Scenario: 越界 S-index 槽位提案被安全丢弃
- **WHEN** LLM 抽取响应中 `slot_proposals` 引用了不在 `S1..SK` 范围内的 `slot_index`（如 `99` 或字符串）
- **THEN** `BufferWorker` MUST 丢弃该非法提案，不报错中断批抽也不产生脏 `review_queue` 记录

#### Scenario: 空间 review_policy 命中时非私有共享事实入队审批而不直写索引
- **WHEN** 团队空间 `review_policy="restricted_only"`，普通非审批成员通过 `retain` 提交 `visibility="restricted"` 知识并完成批抽
- **THEN** 抽取出的 L1 事实 MUST 写入 `review_queue(kind='memory_item', status='pending')`，`memory_items` 与共享 `user_profiles` MUST 不新增该内容

#### Scenario: 批抽落库时按可见性桶自动构建实体与因果演进链接
- **WHEN** 批抽产生带 `entities` 与合法 `causal_parent_indices`/`supersedes_indices` 的新 L1 事实并直接落库
- **THEN** 系统 MUST 在与该事实相同的可见性桶内写入 `entities` 与 `memory_links`，且越界 `causal_parent_indices` MUST 被安全忽略
