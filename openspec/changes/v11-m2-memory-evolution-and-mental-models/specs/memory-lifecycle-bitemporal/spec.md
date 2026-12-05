# memory-lifecycle-bitemporal Delta Specification (v1.1-M2)

## ADDED Requirements

### Requirement: 混合稳健双时间轴抽取、引导提示与低置信冲突保底
系统 SHALL 支持请求级 `supporting_context` / `speaker_role` 与空间级 `extraction_guide` / `ontology` / `profile_template` 配置。抽取阶段 MUST 识别 Agent/Assistant 确认事实（记录 `speaker_role="assistant"`）与临时事件 `valid_to`；当冲突候选置信度低于空间阈值（默认 `0.75`）时，MUST 保守降级为 `ADD` 而非失效旧事实；支持 `LinkType.EXTENDS` 与 `LinkType.DERIVES` 边，非私有桶低置信 `derives` 推断（`< 0.70`）MUST 自动路由进 `review_queue`。

#### Scenario: 低置信冲突保守降级为 ADD 且低置信高阶推断进入审批队列
- **WHEN** 抽取结果携带低置信度（`0.55`）的 `supersedes_indices` 冲突候选，或在团队空间产出低置信度（`0.60`）的 `derives` 推断事实
- **THEN** 原活跃事实 MUST 保持 `active` 不被误杀，新事实以 `ADD` 形态保留并附 `extends` 边；团队空间低置信 `derives` 事实 MUST 写入 `review_queue` 等待审批而不污染活跃索引
