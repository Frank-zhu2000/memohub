# MemoHub v0.2 Master Implementation Roadmap

> **For agentic workers:** REQUIRED SUB-SKILL: Use `subagent-driven-development` (recommended) or `executing-plans` to implement each milestone plan task-by-task. Every milestone lands via an independent branch & PR (`PR #5` – `PR #8`), with local + GitHub Actions 3-job CI green, pausing for explicit user review before Squash Merge.

**Goal:** Deliver MemoHub **v0.2（企业治理 × 零代码 Proxy × 多端扩充 × 固定 Judge 评测）** on top of the verified `v0.1.0` core (`main @ 219fc6c`), strictly preserving the single-core dual-profile (`SQLite ↔ PostgreSQL+RLS`) and thin-shell architecture.

**Architecture:** Additive schema evolution (`002_v02_slots.sql`, `003_v02_review_queue.sql`) with symmetric SQLite/PostgreSQL `FORCE ROW LEVEL SECURITY` implementations, strict thin-shell separation (`src/memohub/proxy/`, `plugins/cursor/`, `plugins/opencode/`, `plugins/codex/`, `src/memohub/adapters/agentscope.py` all strictly call HTTP REST APIs with zero core/storage imports), and dual-track offline/live Fixed-Judge benchmarking.

**Tech Stack:** Python 3.12 (`requires-python >= 3.11`), FastAPI, Pydantic v2, SQLite + `sqlite-vec` + `jieba` FTS5, PostgreSQL 16 + `pgvector` + `FORCE RLS`, `httpx` (SSE streaming), `mcp 2.x`, `uv`, `pytest -W error`, `ruff`.

**Spec:** `../design/统一记忆中台架构设计与MVP初稿计划.md` (§4–§6) + `/grill-me` Settled Design Tree (2026-11-27).

---

## 1. Settled `/grill-me` Design Decisions (Locked Contracts)

| # | Domain | Settled Contract |
| --- | --- | --- |
| D1 | **v0.2 Scope** | Full original v0.2 roadmap: `memory_slot` + business event adapters, `review_queue` approval & retraction, zero-code `LLM Proxy`, 4 multi-harness thin shells, and Q6–Q8 + Fixed-Judge evaluation. Keep v0.3+ (`entity/memory_link`, `Reflect`, `Dream`, KMS/deletion certificates) strictly out of scope. |
| D2 | **`memory_slot` Write Authority** | Strictly deterministic writes only (explicit Slot API, Business Event Adapters, or approved `review_queue` proposals) with CAS optimistic locking (`expected_version`, returning HTTP `409 Conflict` on mismatch) and type/enum/JSON-schema validation. Ordinary conversation LLM extraction NEVER overwrites existing slots directly; detected conflicts enqueue a `review_queue` proposal (wired in M2). |
| D3 | **`memory_slot` Recall & URI Integration** | In addition to dedicated `/v1/spaces/{space_id}/slots` CRUD/CAS endpoints, `recall()` includes authorized active slots (`RecallRequest.include_slots=True`, `RecallResponse.slots`), packed at top priority inside `budget_tokens`. Active/historical slots project to `mem://.../slots/{slot_key}.md`, support bi-temporal `as_of` replay, and leave **0 residue** after `cascade_erase_subject`. |
| D4 | **Business Event Adapters** | Unified `POST /v1/spaces/{space_id}/events` endpoint with optional HMAC-SHA256 signature verification (`X-MemoHub-Signature-256` / `X-Hub-Signature-256`) and `external_event_id` idempotency. Ships 3 built-in adapters: `order`, `ticket`, `github_ci`. Persists immutable L0 `memory_sources(kind='event')`, applies deterministic `memory_slot` upserts, and optionally enqueues narrative summary into buffer. |
| D5 | **`review_queue` Trigger Policy** | Per-space `config.review_policy`: Personal spaces default to `none`; Team/Infra spaces support `none | restricted_only (default) | team_and_restricted | all`. Chat-extracted proposals targeting high-risk `memory_slot` keys ALWAYS enqueue regardless of policy. Only space `owner`, `admin` role, or principals with explicit `admin` ACL permission may approve, reject, or retract. |
| D6 | **`review_queue` Isolation & Retraction** | `pending_review` items/proposals NEVER appear in normal `recall()` or `mem://` browsing (visible only to submitter + reviewers via `/reviews` API). Approval atomically transitions item to `active` (or applies slot update with CAS `409` guard if slot version drifted). One-click `retract` immediately invalidates the approved item/slot change, writes `memory_revisions`, and refreshes projections. |
| D7 | **Zero-Code `LLM Proxy` Protocols** | Supports both OpenAI `POST /v1/chat/completions` and Anthropic `POST /v1/messages` with full `stream=true` SSE chunk passthrough (zero TTFT blocking on capture; async background `POST /retain` after stream closes), bounded pre-recall injection (`<= 200ms`), and **100% Fail-Open** direct upstream forwarding when MemoHub Core times out or is unreachable. |
| D8 | **`LLM Proxy` Topology & Credentials** | Standalone thin shell (`memohub proxy` / `memohub-proxy`, default `127.0.0.1:8767`, optional Compose `profiles: ["proxy"]`), calling `memohub-api` over HTTP only (zero `core`/`storage` imports enforced by AST gate). Upstream LLM credentials (`Authorization` / `x-api-key`) pass straight through from caller to configured server-side upstream base URL (never persisted, never logged, SSRF-safe). Context routes via `X-MemoHub-Tenant/Space/User/Agent` headers with env defaults. |
| D9 | **Multi-Harness Thin Shells** | 4 thin-shell adapters calling REST API over HTTP only: `plugins/cursor/` (Cursor Hooks), `plugins/opencode/` (OpenCode TS/JS plugin), `plugins/codex/` (Codex CLI notify/wrapper), and `src/memohub/adapters/agentscope.py` (zero-heavy-dependency AgentScope Python `LongTermMemory`/Hook adapter). All guarded by Fail-Open & AST boundary gates. |
| D10 | **Fixed-Judge Eval & Q6–Q8** | Dual-track evaluation: offline deterministic CI expands from 40 cases (Q1–Q5) to **64 cases (Q1–Q8: +8 Q6 Slots/Events, +8 Q7 Review/Retract, +8 Q8 Proxy Fail-Open)** at zero cost; `memohub eval --live --judge` adds a pinned cloud Judge (`MEMOHUB_JUDGE_*`) with structured JSON rubric scoring for semantic assertions while keeping ACL leakage (`== 0`) and erasure residue (`== 0`) strictly hard-asserted. |
| D11 | **PR & Release Cadence** | 4 milestone PRs (`PR #5` – `PR #8`). Each PR must pass local `ruff` + `pytest -v -W error` + `memohub eval` and GitHub Actions 3-job CI, then **pause for explicit user review before Squash Merge**. Tag `v0.2.0` after PR #8 merges. |

---

## 2. Global Constraints (Inherited by All 4 Milestones)

- **Single Core, Dual Profile:** Every new table (`memory_slots`, `review_queue`) and repository method MUST be implemented symmetrically in `SqliteRepository` and `PostgresRepository`, with `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` on PostgreSQL and identical SQL-pushed 4-tier ACL (`private` / `agent` / `team` / `restricted`).
- **3 Hard CI Invariants (Zero Regression):**
  1. Cross-tenant & 4-tier ACL leakage count strictly `0` (covering `memory_items`, `memory_slots`, `review_queue`, `user_profiles`, `mem://` URI).
  2. `cascade_erase_subject` residue strictly `0` across ALL tables (`memory_items`, `memory_sources`, `memory_vec`/`embedding`, `memory_fts`, `memory_provenance`, `memory_revisions`, `user_profiles`, `memory_slots`, `review_queue`) + local `.md` projections.
  3. Bi-temporal `as_of` replay strictly honors `[valid_from, valid_to)` for both `memory_items` and `memory_slots`.
- **Thin-Shell AST Boundary:** `src/memohub/proxy/`, `src/memohub/adapters/`, `src/memohub/mcp_server/`, `src/memohub/cli.py`, and all `plugins/*` MUST NOT import `memohub.core`, `memohub.storage`, `sqlite3`, `sqlite_vec`, `psycopg`, or `jieba`.
- **Windows Chinese-Path UTF-8 Hygiene:** Always `PYTHONUTF8=1`, explicit `encoding="utf-8"` on every file I/O, relative default paths (`./data/...`), Docker named volumes only (`memohub_pgdata`), zero hardcoded drive letters or plaintext secrets.
- **Credentials & SSH Safety:** Never read/echo `.env` or `~/.ssh/id_*`; remote cloud verification uses `ssh -o BatchMode=yes memohub-cloud`; zero secrets/IPs in commits, docs, or PR bodies.

---

## 3. Four-Milestone PR Map

| Milestone | Branch / PR | Detailed Plan File | Primary Deliverables |
| --- | --- | --- | --- |
| **M1** | `feat/v02-m1-slots-and-events` (`PR #5`) | [`2026-11-27-v02-m1-slots-and-events.md`](./2026-11-27-v02-m1-slots-and-events.md) | `AGENTS.md` v0.2 scope update; multi-file SQL migration loader; `memory_slots` (SQLite + PG `FORCE RLS`); `SlotValidator` + CAS `409` + bi-temporal `as_of` + `cascade_erase_subject` 0-residue; Business Event Adapters (`order`, `ticket`, `github_ci`) + HMAC-SHA256 + idempotency; `RecallResponse.slots` + `mem://.../slots/` projection; REST + MCP + OpenAPI snapshot sync |
| **M2** | `feat/v02-m2-review-queue` (`PR #6`) | `2026-11-27-v02-m2-review-queue.md` *(written after M1 merges)* | `review_queue` table (SQLite + PG `FORCE RLS`, `003_v02_review_queue.sql`); space `review_policy` (`none`/`restricted_only`/`team_and_restricted`/`all`); chat-detected slot conflict → `review_queue` proposal (never direct overwrite); strict `pending_review` isolation from recall/URI; atomic approve (with slot CAS `409` guard), reject, and one-click `retract`; REST + MCP + OpenAPI sync |
| **M3** | `feat/v02-m3-proxy-and-harnesses` (`PR #7`) | `2026-11-27-v02-m3-proxy-and-harnesses.md` *(written after M2 merges)* | Standalone thin shell `src/memohub/proxy/` (`memohub proxy`, OpenAI + Anthropic, SSE streaming passthrough, bounded `<=200ms` recall inject, async post-stream retain, 100% Fail-Open, SSRF-safe); Docker Compose `proxy` profile; 4 native adapters (`plugins/cursor/`, `plugins/opencode/`, `plugins/codex/`, `src/memohub/adapters/agentscope.py`); AST & Fail-Open matrix gates |
| **M4** | `feat/v02-m4-judge-eval-and-release` (`PR #8`) | `2026-11-27-v02-m4-judge-eval-and-release.md` *(written after M3 merges)* | 64-case bilingual benchmark (`evals/q1_q8_benchmark.json`: Q1–Q5 + Q6 Slots/Events + Q7 Review/Retract + Q8 Proxy Fail-Open); Fixed-Judge semantic evaluator (`memohub eval --live --judge`, `MEMOHUB_JUDGE_*`); live cloud PG/Docker/StepFun/`bge-m3` re-verification; `v0.2.0` pilot report, README & OpenAPI sync, tag `v0.2.0` |
