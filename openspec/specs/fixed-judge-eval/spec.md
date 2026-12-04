# fixed-judge-eval Specification

## Purpose

定义 MemoHub 独立固定云端 Judge 语义评测器（`memohub eval --live --judge`）能力，提供独立配置项、缺失配置快速失败守卫（防自评偏差）、结构化 JSON 评分卡以及与零越权/零残留/确定性断言叠加的硬门禁判定机制。

## Requirements

### Requirement: 独立固定 Judge 配置与缺失快速失败守卫
系统 SHALL 在配置与 CLI 中新增独立 Judge 参数：`MEMOHUB_JUDGE_API_KEY`、`MEMOHUB_JUDGE_BASE_URL`、`MEMOHUB_JUDGE_MODEL`（及可选超时 `MEMOHUB_JUDGE_TIMEOUT_S`）。执行 `memohub eval --live --judge` 时，若缺少 `MEMOHUB_JUDGE_API_KEY` 或 `MEMOHUB_JUDGE_MODEL`，系统 MUST 立即抛出 `ConfigurationError`（CLI 返回退出码 `2`），严禁静默回退至主抽取模型 `MEMOHUB_LLM_API_KEY`/`MEMOHUB_LLM_MODEL` 以防止自评偏差。

#### Scenario: 启用 --judge 但缺少独立 Judge 凭据或模型时快速失败
- **WHEN** 已配置主模型密钥但未设置 `MEMOHUB_JUDGE_API_KEY` 或 `MEMOHUB_JUDGE_MODEL`，并执行 `memohub eval --live --judge`
- **THEN** 评测器 MUST 抛出 `ConfigurationError` 且 CLI 退出码为 `2`，不发起任何主模型自评调用

#### Scenario: 未指定 --judge 时 --live 仅校验主模型密钥
- **WHEN** 配置了 `MEMOHUB_LLM_API_KEY` 与 `MEMOHUB_EMBEDDING_API_KEY` 但未配置 Judge 环境变量，并执行 `memohub eval --live`
- **THEN** 系统 MUST 允许执行真实云端抽取与确定性断言评测，不因缺少 Judge 配置报错

### Requirement: 固定 Judge 结构化语义打分与硬门禁叠加
启用 `--judge` 时，Judge 客户端 SHALL 以低温度（`temperature=0`）调用独立 OpenAI 兼容接口，对每道包含预期语义判据的用例输出结构化评分（`score` ∈ `[0.0, 1.0]`、`verdict`、`reason`）并汇总 `judge_model`、`judge_mean_score` 与 `judge_pass_rate` 到 JSON 与 Markdown 报告。`gates_passed` MUST 叠加全部硬门禁：`acl_leakage_count == 0`、`erasure_residue_count == 0`、确定性断言 100% 通过且 `judge_mean_score >= 0.85`。

#### Scenario: Mock Judge 评分卡与硬门禁阈值判定
- **WHEN** 使用确定性 `httpx.MockTransport` 模拟独立 Judge 分别返回均分 `0.92` 与均分 `0.72`（或同时出现 1 次 ACL 越权）
- **THEN** 均分 `0.92` 且零越权零残留时 `gates_passed` MUST 为 `true`；均分 `0.72` 或任一硬断言失败时 `gates_passed` MUST 为 `false` 且 CLI 返回退出码 `1`
