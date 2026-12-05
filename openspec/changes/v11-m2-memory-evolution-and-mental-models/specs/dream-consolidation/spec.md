# dream-consolidation Delta Specification (v1.1-M2)

## ADDED Requirements

### Requirement: Dream 四动作精细演进、procedure 专轨、正负反馈与只读洞察接口
系统 SHALL 将 `DreamWorker` 升级为支持 `create / corroborate / refine / correct` 四动作精细演进（通过 `1..K` 既有观察整数索引防幻觉），并在每个可见性桶内为 `FactType.PROCEDURE` 建立独立演化轨。系统 SHALL 提供 `POST /v1/spaces/{space_id}/memories/{memory_id}:feedback` 记录正负反馈并调节召回排序权重，以及严格受 SQL 四档 ACL 约束的只读 `GET /v1/spaces/{space_id}/insights`。

#### Scenario: Dream 四动作与 procedure 正负反馈独立演进且洞察零越权
- **WHEN** 桶内存在既有 `L2_observation` 与多条 `procedure` 事实，执行 Dream 触发 `corroborate` / `refine` / `correct` 并对一条 `procedure` 记录正反馈与另一条记录负反馈
- **THEN** 既有观察 MUST 按对应动作完成强化/修订/替代并落 `memory_revisions`，正反馈 `procedure` 在相同语义召回中排位 MUST 高于负反馈项，且 `GET /insights` 严格零泄露他人 `private` 洞察
