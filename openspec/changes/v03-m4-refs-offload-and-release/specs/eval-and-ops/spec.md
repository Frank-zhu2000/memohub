# Spec Delta

## MODIFIED Requirements

### Requirement: 双语确定性评测与 3-job CI 硬门禁
系统 SHALL 保留 `evals/q1_q5_benchmark.json`（40 题）与 `evals/q1_q8_benchmark.json`（64 题）向后兼容，新增 96 题中英双语基准集 `evals/q1_q12_benchmark.json`（Q1–Q8 原 64 题 + Q9 轻图/Rerank 8 题 + Q10 同桶 Dream 归纳 8 题 + Q11 Reflect 下钻防幻觉 8 题 + Q12 工具日志卸载与 Mermaid 8 题）并作为 `memohub eval` 默认数据集。擦除残留校验 MUST 覆盖含 `entities` 与 `memory_links` 在内的全部 11 张 SQLite 主体/索引表及 Personal `.md` 投影。3-job CI MUST 门禁全量 Ruff、Pytest 与 96/64/40 题离线全绿，发布 `v0.3.0` 前 MUST 完成云端 `memohub-cloud` 实机复验并沉淀无明文凭据/IP/本机路径泄露的验收报告。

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
- **WHEN** 执行默认 `uv run memohub eval --json`
- **THEN** 报告 MUST 返回 `total_cases == 96`、`passed_cases == 96`（覆盖 Q1–Q12 全部 12 个类别）、`acl_leakage_count == 0`、`erasure_residue_count == 0`（全部 11 张表及 Personal `.md` 全检）且 `gates_passed == true`

#### Scenario: v0.3.0 发版报告、版本号、CI 门禁与脱敏卫生全绿
- **WHEN** 运行 `tests/test_v03_release_acceptance.py` 校验 `pyproject.toml`、`uv.lock`、`src/memohub/__init__.py`、`docs/openapi.json`、`README.md`、`.github/workflows/ci.yml` 与 `docs/reports/v0.3-eval-and-release-report.md`
- **THEN** 版本号 MUST 一致为 `0.3.0`，OpenAPI 快照同步，CI 强制校验 96/64/40 题，验收报告包含 96 题基准与 `memohub-cloud` PG16/Docker/实机复验证据且零明文密钥、零真实公网 IP 与零本机绝对路径泄露
