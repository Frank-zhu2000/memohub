# memorybench-and-diagnoser Specification

## Purpose
Defines MemoHub's clean-room MIT MemoryBench provider adapter (`LongMemEval-S` and `LoCoMo`) and read-only deterministic 4-bucket failure attribution diagnoser (`memohub eval --diagnose`).

## Requirements

### Requirement: Clean-Room MIT MemoryBench Provider Adapter For LongMemEval-S And LoCoMo
MemoHub SHALL provide a `MemoryBench` provider adapter (`src/memohub/eval_memorybench.py` and CLI `memohub eval-memorybench`) supporting both `LongMemEval-S` and `LoCoMo` benchmark schemas in offline fixture mode and fail-fast `--live` mode, reporting accuracy, token F1, P50/P95 recall latency, and query token budgets in JSON and Markdown.

#### Scenario: Offline LongMemEval-S and LoCoMo sample suites run end-to-end and emit comparison metrics
- **WHEN** a user runs `memohub eval-memorybench --benchmark longmemeval --json` or `--benchmark locomo --json`
- **THEN** the adapter MUST ingest timestamped session histories through `MemoHubEngine`, execute `recall` and read-only `reflect`, and output structured accuracy, token F1, recall P50/P95 latency, and mean query tokens with zero external network calls.

### Requirement: Deterministic Four-Bucket Failure Attribution Diagnoser
MemoHub SHALL support `memohub eval --diagnose` to classify failed evaluation cases using recorded source, memory, revision, and recall trace telemetry into exactly four deterministic buckets (`extraction_miss`, `retrieval_ranking_miss`, `temporal_or_acl_filter`, `synthesis_or_citation_error`) without modifying source code autonomously.

#### Scenario: Diagnoser attributes synthetic failures to each of the four deterministic buckets
- **WHEN** `diagnose_eval_summary` inspects failed cases spanning missing extraction, ranking miss, ACL/temporal violation, and synthesis/citation error
- **THEN** each failure MUST be assigned deterministically to the corresponding bucket with supporting evidence and summary counts
- **AND** `memohub eval --diagnose --json` MUST include the `diagnosis` object in its JSON and Markdown output.
