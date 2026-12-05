# Spec Delta

## MODIFIED Requirements

### Requirement: 双语确定性评测与 3-job CI 硬门禁
系统 SHALL 保留 `q1_q12`（96 题）、`q1_q8`（64 题）与 `q1_q5`（40 题）向后兼容，新增 128 题中英双语企业基准集 `evals/q1_q16_benchmark.json`（补充 Q13 冷归档回填、Q14 被遗忘权证书、Q15 四维配额成本、Q16 分布式缓存锁共 32 题）并作为 `memohub eval` 默认数据集。3-job CI MUST 门禁 Ruff、Pytest、Helm lint/template 与 128/96/64/40 题离线全绿，发版 `v1.0.0` 前 MUST 完成 `memohub-cloud` 全栈复验并沉淀零泄露验收报告。

#### Scenario: 离线 Q1-Q5 评测全绿且零越权零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q5_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 40`、`passed_cases == 40`、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: 默认 64 题 Q1-Q8 离线评测全绿且 9 表擦除零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q8_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 64`、`passed_cases == 64`（覆盖 Q1–Q8 全部 8 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v0.2.0 发版报告、版本号与脱敏卫生门禁全绿
- **WHEN** 校验历史归档报告 `docs/reports/v0.2-eval-and-release-report.md` 完整性与脱敏卫生门禁
- **THEN** 该历史报告 MUST 保持完整且零明文密钥、零真实公网 IP 与零本机绝对路径泄露

#### Scenario: 默认 96 题 Q1-Q12 离线评测全绿且 11 表擦除零残留
- **WHEN** 执行 `uv run memohub eval --dataset evals/q1_q12_benchmark.json --json`
- **THEN** 报告 MUST 返回 `total_cases == 96`、`passed_cases == 96`（覆盖 Q1–Q12 全部 12 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v0.3.0 发版报告、版本号、CI 门禁与脱敏卫生全绿
- **WHEN** 校验历史归档报告 `docs/reports/v0.3-eval-and-release-report.md` 完整性与脱敏卫生门禁
- **THEN** 该历史报告 MUST 保持完整且零明文密钥、零真实公网 IP 与零本机绝对路径泄露

#### Scenario: 默认 128 题 Q1-Q16 企业评测全绿且零越权零残留
- **WHEN** 执行默认 `uv run memohub eval --json`
- **THEN** 报告 MUST 返回 `total_cases == 128`、`passed_cases == 128`（覆盖 Q1–Q16 全部 16 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0` 且 `gates_passed == true`

#### Scenario: v1.0.0 发版报告、版本号、Helm/CI 门禁与脱敏卫生全绿
- **WHEN** 运行 `tests/test_v10_release_acceptance.py` 校验 `pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`charts/memohub/Chart.yaml`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml` 与 `docs/reports/v1.0-eval-and-release-report.md`
- **THEN** 全仓版本号 MUST 一致为 `1.0.0`，OpenAPI 快照同步，CI 强制校验 128/96/64/40 题与 Helm Chart，验收报告包含 128 题基准与 `memohub-cloud` 全栈复验证据且零明文密钥、零真实公网 IP 与零本机绝对路径泄露
