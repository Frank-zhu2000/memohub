# Spec Delta

## MODIFIED Requirements

### Requirement: 双语确定性评测与 3-job CI 硬门禁
系统 SHALL 保留 `evals/q1_q5_benchmark.json`（40 题向后兼容），新增 64 题中英双语基准集 `evals/q1_q8_benchmark.json`（Q1–Q5 原 40 题 + Q6 槽位/事件 8 题 + Q7 审批/撤回 8 题 + Q8 Proxy/Fail-Open 8 题）并作为 `memohub eval` 默认数据集。擦除残留校验 MUST 覆盖含 `memory_slots` 与 `review_queue` 在内的全部 9 张表及 Personal `.md` 投影。3-job CI MUST 门禁全量 Ruff、Pytest 与 64 题离线全绿，发布 `v0.2.0` 前 MUST 完成云端 `memohub-cloud` 实机复验并沉淀无明文凭据/IP 泄露的验收报告。

#### Scenario: 离线 Q1-Q5 评测全绿且零越权零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 40`、`passed_cases == 40`、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: 默认 64 题 Q1-Q8 离线评测全绿且 9 表擦除零残留
- **WHEN** 执行默认 `uv run memohub eval --json`
- **THEN** 报告 MUST 返回 `total_cases == 64`、`passed_cases == 64`（覆盖 Q1–Q8 全部 8 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0`（9 表全检）且 `gates_passed == true`

#### Scenario: v0.2.0 发版报告、版本号与脱敏卫生门禁全绿
- **WHEN** 运行 v0.2 发版验收测试校验 `pyproject.toml`、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md` 与 `docs/reports/v0.2-eval-and-release-report.md`
- **THEN** 版本号 MUST 一致为 `0.2.0`，OpenAPI 快照同步，验收报告包含 64 题基准与云端实机复验证据且零明文密钥、零真实公网 IP 与零本机绝对路径泄露
