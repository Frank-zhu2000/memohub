<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/hero-en-dark.svg">
      <img src="./docs/images/readme/hero-en-light.svg" alt="MemoHub: Governable memory built for every AI agent. Single-core dual-profile enterprise open-source memory platform." width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/"><img alt="Interactive Showcase" src="https://img.shields.io/badge/showcase-Interactive_Site-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/releases/tag/v1.1.0"><img alt="Release" src="https://img.shields.io/badge/release-v1.1.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache_2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./pyproject.toml"><img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-b8863b?style=flat-square&labelColor=101f38&logo=python&logoColor=white"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/Frank-zhu2000/memohub?style=flat-square&labelColor=101f38&color=b8863b"></a>
  <br/>
  <a href="./docs/reports/v1.1-eval-and-release-report.md"><img alt="Eval Q1-Q20" src="https://img.shields.io/badge/Eval_Q1--Q20-160%2F160_PASS-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/reports/v1.1-eval-and-release-report.md"><img alt="Zero Leak Zero Residue" src="https://img.shields.io/badge/ACL_Leak_%2F_Residue-0_%2F_0-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/openapi.json"><img alt="OpenAPI 3.1" src="https://img.shields.io/badge/OpenAPI_3.1-74_ops-3b6ea5?style=flat-square&labelColor=101f38"></a>
  <a href="./openspec/specs/"><img alt="OpenSpec" src="https://img.shields.io/badge/OpenSpec-22%2F22_strict-3b6ea5?style=flat-square&labelColor=101f38"></a>
</p>

<p align="center">
  <a href="./README.md">简体中文</a> · <b>English</b>
</p>

<p align="center">
  <a href="#overview">Overview</a> ·
  <a href="#start-here">Start Here</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#product-tour">Product Tour</a> ·
  <a href="#architecture--comparison">Architecture</a> ·
  <a href="#clients--harnesses">Integrations</a> ·
  <a href="#benchmarks--verification">Benchmarks</a> ·
  <a href="#security--contributing">Security</a>
</p>

---

## Overview

**MemoHub** is a lightweight, clean-room, open-source **governable memory platform** designed for **personal coding workflows, team collaboration, and enterprise AI Agent infrastructure**.

Most memory libraries stop at "store and retrieve", hitting four hard walls in production: **fragmented local vs. cluster stacks, cross-user/tenant leakage, conflicting facts with no temporal replay, and unverifiable GDPR deletion**. Written in pure Python (no Neo4j, no heavy frontend build chain), MemoHub solves all four with a **Single Core, Dual Profile** + **1 Thick Core, 4 Thin Shells** + **Database Single Source of Truth** architecture:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/capabilities-en-dark.svg">
  <img src="./docs/images/readme/capabilities-en-light.svg" alt="MemoHub three pillars: 01 Single Core Dual Profile, 02 Zero-Leak Isolation & RTBF, 03 1 Thick Core + 4 Thin Shells." width="100%">
</picture>

| Verified Release Gate (`v1.1.0`) | Measured Result | Architectural Enforcement |
| :--- | :--- | :--- |
| **Enterprise Benchmark (`Q1–Q20`)** | **`160 / 160 (100.0%)`** | Backward-compatible 128 / 96 / 64 / 40 suites + `--diagnose` 4-bucket attribution + MIT MemoryBench |
| **Cross-Tenant & 4-Tier ACL Leakage** | **Strictly `0`** | SQL `WHERE` visibility pushdown + PostgreSQL 16 `FORCE RLS` across all 22 business tables |
| **RTBF Erasure Residue** | **Strictly `0`** | Cascade wipe across 22 DB tables + Redis + S3 ciphertext & signed cert archive + `.md` + DEK shredding |
| **Latency & CI Verification** | **Profile P95 `0.59 ms` · Recall P95 `3.51 ms`** | 0-warning test suite + AST thin-shell gates + live PG16 / Redis 7 / MinIO E2E verification |

---

## Start Here

| What you want to do | Where to go |
| :--- | :--- |
| Let your coding agent (Claude Code / Cursor / Codex) install and verify MemoHub | [One-Line Agent Setup](#one-line-agent-setup) · [`INSTALL.md`](./INSTALL.md) |
| Run Personal mode locally in 3 minutes (zero external services) | [Quick Start](#quick-start) |
| Explore the interactive enterprise showcase and zoomable architecture diagrams | [MemoHub Showcase Site](https://frank-zhu2000.github.io/memohub/) · [Interactive Architecture](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html) |
| Preview the built-in zero-build `/console` governance UI | [Product Tour](#product-tour) |
| Connect Claude Code, Cursor, Codex, OpenCode, MCP, or zero-code LLM Proxy | [Clients & Harnesses](#clients--harnesses) |
| Deploy Team / Enterprise stacks (PG16 + Redis 7 + MinIO / Helm Chart) | [Other Deployment Modes](#other-deployment-modes) |
| Compare MemoHub with Mem0, DIY RAG, or Graph DB frameworks | [Architecture Comparison](#architecture-comparison) · [v1.0 Release Report](./docs/reports/v1.0-eval-and-release-report.md) |

---

## Quick Start

### One-Line Agent Setup

Using **Claude Code, Cursor, Codex, OpenCode, Antigravity, or Windsurf**? Paste this single prompt into your coding agent (includes a hard zero-plaintext-secret guardrail so your API keys never enter chat):

```text
Help me clone https://github.com/Frank-zhu2000/memohub if needed, then follow INSTALL.md to install, configure, and verify MemoHub locally. Do not ask me to paste plaintext API keys in chat or print .env—let me edit .env locally and verify readiness via `uv run memohub doctor --json` and `uv run memohub eval --json`.
```

### Choose Your Deployment Mode

<table>
  <tr>
    <td width="33%" valign="top">
      <sub>PERSONAL · LOCAL</sub><br/>
      <b>Zero-Dependency Single Process</b><br/>
      Embedded SQLite + <code>sqlite-vec</code> + <code>jieba</code> FTS5 + readable local <code>.md</code> views, ready for Claude Code / Cursor / MCP.<br/><br/>
      <a href="#personal-mode-3-minute-start">Start locally ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>TEAM &amp; ENTERPRISE · COMPOSE</sub><br/>
      <b>Full-Stack Docker Compose</b><br/>
      Spins up PostgreSQL 16 (16-table <code>FORCE RLS</code>), Redis 7, MinIO KMS cold archive, Streamable HTTP MCP, and zero-code LLM Proxy.<br/><br/>
      <a href="#other-deployment-modes">Run with Compose ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>KUBERNETES · PRODUCTION</sub><br/>
      <b>Zero-Subchart Helm Chart</b><br/>
      Ships HPA, PDB, NetworkPolicy, ServiceMonitor &amp; Ingress with external managed Secret bindings and non-root UID 1000.<br/><br/>
      <a href="#other-deployment-modes">Deploy with Helm ↓</a>
    </td>
  </tr>
</table>

### Personal Mode (3-Minute Start)

Requires **Python 3.11+**, [`uv`](https://docs.astral.sh/uv/), and any OpenAI-compatible cloud LLM + commercial Embedding API (e.g., DeepSeek / Qwen + `bge-m3` / `Qwen3-Embedding`).

**macOS / Linux:**

```bash
git clone https://github.com/Frank-zhu2000/memohub.git
cd memohub
cp .env.example .env                      # Set MEMOHUB_LLM_API_KEY and MEMOHUB_EMBEDDING_API_KEY locally
uv sync --extra personal --extra dev

PYTHONUTF8=1 uv run memohub doctor --json # Redacted readiness check—never prints raw secrets
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp
```

**Windows PowerShell:**

```powershell
git clone https://github.com/Frank-zhu2000/memohub.git
cd memohub
Copy-Item .env.example .env               # Set MEMOHUB_LLM_API_KEY and MEMOHUB_EMBEDDING_API_KEY locally
$env:PYTHONUTF8 = "1"
uv sync --extra personal --extra dev

uv run memohub doctor --json
uv run memohub up --mode personal --with-mcp
```

> [!TIP]
> Want to validate the full governance engine at zero API cost first? Run `PYTHONUTF8=1 uv run memohub eval --json` to execute all **128 `Q1–Q16` deterministic offline benchmark cases** in seconds.

Built-in service endpoints once started:

| Surface | Default URL | Notes |
| :--- | :--- | :--- |
| **Web Governance Console** | `http://127.0.0.1:8765/console` | Zero Node/Vite build, zero external CDNs; supports `?embed=1&theme=dark` iframe embedding |
| **REST API & Swagger** | `http://127.0.0.1:8765/docs` | OpenAPI 3.1 (59 paths / 74 ops / 13 tags); checked-in snapshot at [`docs/openapi.json`](./docs/openapi.json) |
| **Mem0 Compatibility Base** | `http://127.0.0.1:8765/compat/mem0` | Supports `/v1/ping`, `/v1/memories`, `/v3/memories/*` for drop-in client migration |
| **Streamable HTTP MCP** | `http://127.0.0.1:8766/mcp` | Enabled via `--with-mcp`; exposes 13 pure-HTTP thin-shell MCP tools & `/mcp/{space_id}` mount |
| **Zero-Code LLM Proxy** | `http://127.0.0.1:8767` | Launched via `memohub proxy`; transparent OpenAI & Anthropic SSE proxy (Fail-Open) |
| **Prometheus Metrics** | `http://127.0.0.1:8765/metrics` | Zero-dependency, zero-PII metrics; strictly `admin`-gated in Team mode |

### Other Deployment Modes

<details>
<summary><b>Docker Compose (Team Core &amp; Enterprise Full Stack)</b></summary>

<br/>

`docker-compose.yml` uses Docker **named volumes** exclusively (`memohub_pgdata`, `memohub_redisdata`, `memohub_miniodata` — zero host bind mounts) and binds every host port strictly to `127.0.0.1` by default.

| Profile | Services Added |
| :--- | :--- |
| *(default)* | `postgres` (`pgvector/pgvector:pg16`) + `memohub-api` (`MEMOHUB_MODE=team`) |
| `enterprise` | `redis:7-alpine` (hot cache & atomic Lua locks) + `minio/minio` (KMS encrypted cold archive) |
| `mcp` | Containerized Streamable HTTP MCP gateway (`:8766/mcp`) |
| `proxy` | Containerized zero-code transparent LLM Proxy (`:8767`) |

```bash
# After setting MEMOHUB_LLM_API_KEY, MEMOHUB_EMBEDDING_API_KEY, and MEMOHUB_API_KEY in .env:
docker compose up -d                                                     # Team core stack
docker compose --profile enterprise --profile mcp --profile proxy up -d  # Full Enterprise stack
docker compose down                                                      # Stop while preserving named volumes
```

</details>

<details>
<summary><b>Kubernetes Production Helm Chart (Zero External Subcharts)</b></summary>

<br/>

[`charts/memohub/`](./charts/memohub/) ships zero external subchart dependencies, defaults to external managed Secrets (`secrets.existingSecret`), and includes optional built-in dev PG16/Redis 7 StatefulSets:

```bash
helm lint --strict charts/memohub
helm template memohub charts/memohub --set secrets.existingSecret=corp-memohub-secret
helm upgrade --install memohub charts/memohub \
  --namespace memohub --create-namespace \
  --set secrets.existingSecret=corp-memohub-secret
```

</details>

<details>
<summary><b>Standalone MCP Server, Zero-Code LLM Proxy, Dream Consolidation &amp; Cold Archiving</b></summary>

<br/>

```bash
# Personal MCP (stdio) or Team MCP (Streamable HTTP)
PYTHONUTF8=1 uv run memohub-mcp --transport stdio
PYTHONUTF8=1 uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp

# Zero-code transparent LLM Proxy (OpenAI /v1/chat/completions + Anthropic /v1/messages)
PYTHONUTF8=1 uv run memohub proxy --check-only
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767

# Trigger same-visibility Dream consolidation or KMS + S3/MinIO cold archiving (pure HTTP CLI)
PYTHONUTF8=1 uv run memohub dream --space-id personal:owner --json
PYTHONUTF8=1 uv run memohub archive --space-id personal:owner --older-than-days 30 --json
```

</details>

---

## Product Tour

MemoHub bundles a zero-build **4th Thin Shell** governance UI at **`/console`** — zero Node/Vite toolchain, zero external CDNs, strict CSP, zero `innerHTML`, light/dark themes, and `?embed=1` iframe support. All screenshots below are live captures (automatically adapting to GitHub's light/dark theme; click any image to zoom):

### Browse progressively, retrieve in milliseconds, and answer with verified citations

**Memory without black boxes.** Drill down virtual `mem://` directories across `L0 → L1 → L2` (automatically decrypting cold-archived originals on demand), run hybrid Vector + BM25 + bi-temporal `as_of` + 1–2 hop graph recall, and run read-only bounded Reflect (`≤ 3` hops) with `1..M` anti-hallucination citations.

<a href="./site/assets/console/console-explore-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-explore-dark.png">
  <img src="./site/assets/console/console-explore-light.png" alt="MemoHub /console Explore, Hybrid Recall, and Reflect Q&A" width="100%">
</picture>
</a>

### Review shared memory before indexing and retract in one click

**Shared spaces stay trustworthy.** Configure per-space `review_policy` (`none` / `restricted_only` / `team_and_restricted` / `all`) so pending proposals never pollute live search indexes; admins approve, reject, or CAS-retract published entries, while `private` memories remain strictly exempt and invisible even to admins.

<a href="./site/assets/console/console-reviews-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-reviews-dark.png">
  <img src="./site/assets/console/console-reviews-light.png" alt="MemoHub /console Review Queue and Space Policy" width="100%">
</picture>
</a>

### Preview erasure impact, shred subject keys, and verify signed RTBF certificates

**Provable Right to Be Forgotten.** Run `dry_run=true` to inspect exact affected rows, cache keys, and encrypted cold blobs with zero side effects; execute full-chain erasure plus per-subject DEK destruction (Crypto-Shredding), pass an independent zero-residue scan, and verify tamper-evident `HMAC-SHA256` `DeletionCertificate` records (zero plaintext subject PII in audit tables).

<a href="./site/assets/console/console-erasure-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-erasure-dark.png">
  <img src="./site/assets/console/console-erasure-light.png" alt="MemoHub /console RTBF Dry-Run Preview and Signed Deletion Certificate Verification" width="100%">
</picture>
</a>

### Enforce 4D real-time quotas and attribute every model dollar

**Multi-tenant FinOps built in.** Enforce per-tenant `max_qps` (atomic sliding window), `monthly_token_budget`, `max_active_memories`, and `max_storage_bytes` with exact HTTP `429` + `Retry-After` responses; track tokens and USD costs across `extract`, `consolidate`, `reflect`, `embed`, and `rerank` alongside auth-gated zero-PII Prometheus `/metrics`.

<a href="./site/assets/console/console-quotas-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-quotas-dark.png">
  <img src="./site/assets/console/console-quotas-light.png" alt="MemoHub /console Tenant Quotas, Prometheus Metrics, and 5-Op Cost Ledger" width="100%">
</picture>
</a>

<details>
<summary><b>Expand remaining 2 console panels: Structured Slots &amp; 4-Tier ACL · Relational 1–2 Hop Entity Light Graph &amp; Mermaid</b></summary>

<br/>

**Structured Slots (CAS optimistic locking) &amp; 4-Tier ACL**: Manage dotted keys (e.g., `prod.region`, `compliance.rtbf_sla_hours`) with bi-temporal history and URI-prefix access grants.

<a href="./site/assets/console/console-slots-acl-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-slots-acl-dark.png">
  <img src="./site/assets/console/console-slots-acl-light.png" alt="MemoHub /console Structured Slots and 4-Tier ACL Panel" width="100%">
</picture>
</a>

**Zero-Graph-DB 1–2 Hop Light Graph &amp; Mermaid Export**: Relational entity/link topology isolated by visibility buckets and `as_of`, with safe escaped `flowchart LR` export.

<a href="./site/assets/console/console-graph-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-graph-dark.png">
  <img src="./site/assets/console/console-graph-light.png" alt="MemoHub /console Entity Light Graph and Mermaid Export Panel" width="100%">
</picture>
</a>

</details>

---

## Architecture & Comparison

### System Architecture (Source-Backed via Archify)

Click the diagram to open the **[interactive zoomable architecture explorer](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html)** (or visit the **[MemoHub Showcase Site](https://frank-zhu2000.github.io/memohub/)**).

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-architecture-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-architecture-light.svg">
      <img alt="MemoHub v1.0.0 System Architecture" src="site/assets/memohub-architecture-light.svg" width="100%">
    </picture>
  </a>
</p>

<details>
<summary><b>Expand: Core Write, Hybrid Recall, Cold Archiving &amp; RTBF Governance Dataflow</b></summary>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-dataflow.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-dataflow-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-dataflow-light.svg">
      <img alt="MemoHub v1.0.0 Core Memory and Verifiable Governance Dataflow" src="site/assets/memohub-dataflow-light.svg" width="100%">
    </picture>
  </a>
</p>

</details>

### Architecture Comparison

| Capability | **MemoHub (`v1.0.0`)** | General Memory SDKs (e.g., Mem0) | DIY RAG / Vector Store | Heavy Graph-DB Memory (Neo4j, etc.) |
| :--- | :--- | :--- | :--- | :--- |
| **Single Core, Dual Profile** | **Zero-dep SQLite ↔ PG16 cluster** on one engine | Usually needs external vector DB or cloud | Separate stacks for local vs. prod | Requires dedicated graph DB ops |
| **Multilingual / CJK Hybrid Search** | Unified `jieba` tokens across SQLite FTS5 & PG GIN | Primarily semantic vector search | Requires custom tokenizer & rerank | English/entity-centric graph queries |
| **Multi-Tenant Access Control** | **SQL 4-tier ACL + 16-table PG `FORCE RLS`** (admins blocked from `private`) | Basic `user_id` / `agent_id` filters | App-level manual filtering | Complex tenant isolation across stores |
| **Bi-Temporal Replay (`as_of`)** | First-class `valid_from/to` + conflict invalidation | Basic overwrite/update | No native fact lifecycle | Partial temporal edges, heavier ops |
| **Review Queue & Retract** | Space `review_policy`, isolated drafts, CAS retract | Not built in | Not built in | Not built in |
| **Verifiable RTBF Compliance** | `dry_run` + DEK shredding + zero-residue scan + `HMAC-SHA256` cert | Standard delete | Manual multi-store cleanup | Cross-store orphan risk |
| **Quotas & FinOps Ledger** | Real-time 4D `429` limits + 5-op cost ledger + `/metrics` | External gateway needed | External gateway needed | External gateway needed |
| **Multi-Harness Integration** | Native Hooks (Claude/Cursor/Codex/OpenCode) + MCP + LLM Proxy + `/compat/mem0` | SDK / REST centric | Custom glue per client | Framework-coupled |

<details>
<summary><b>Expand: v0.1 – v1.0 Milestone Breakdown &amp; Repository Layout</b></summary>

<br/>

- **v1.0.0 Enterprise Governance (M1 – M4)**:
  - **M1 Hot-Cold Tiering**: Pluggable Redis 7 hot cache & per-subject Lua locks (`MEMOHUB_ENABLE_REDIS`); `KmsProvider` (`LocalMasterKeyProvider` + HTTP Cloud KMS) envelope encryption + S3/MinIO/COS `AES-256-GCM` cold archive (`MEMOHUB_ENABLE_ARCHIVE`, `POST /v1/spaces/{space_id}/archive`, `memohub archive`, `enterprise` Compose profile) with transparent L2/`refs/*.md`/Reflect rehydration.
  - **M2 Verifiable RTBF**: `POST /v1/subjects/{subject_id}/erasure` (`dry_run` preview + full cascade wipe + DEK Crypto-Shredding + zero-residue scan + `HMAC-SHA256` `DeletionCertificate`; `GET /v1/erasure-requests`, `:verify`, and 11th MCP tool `memory_erasure_certificate`).
  - **M3 Quotas, FinOps & Helm**: 4D real-time quotas (`GET/PUT /v1/tenants/{tenant_id}/quotas`, HTTP `429` + `Retry-After`), 5-op `usage_ledger` (`GET /v1/tenants/{tenant_id}/usage`), auth-gated `/metrics`, and zero-subchart `charts/memohub/` Helm Chart (16 symmetric PG `FORCE RLS` tables, 63 `StorageRepository` methods).
  - **M4 Console & Benchmark**: Zero-build `/console` (`?embed=1`) 4th thin shell & 128-case `Q1–Q16` benchmark (`evals/q1_q16_benchmark.json`).
- **v0.3.0 Cognition & Organization**: Relational 1–2 hop entity/causal light graph (`entities` & `memory_links`) + optional cloud Rerank (`MEMOHUB_ENABLE_RERANK`); same-visibility `DreamWorker` (`L2_observation`, `memohub dream`, `MEMOHUB_DREAM_INTERVAL_S` + PG `FOR SHARE`); read-only bounded `/reflect` & `memory_reflect` (`≤ 3` hops + `1..M` citations); long tool-log offloading (`MEMOHUB_OFFLOAD_THRESHOLD_CHARS` → `refs/`) & `format=mermaid` / `graph.md` graph views.
- **v0.2.0 Structured Governance & Shells**: Bi-temporal structured slots (`memory_slot` with CAS locking + 4-tier ACL) + HMAC-signed business event adapters; `review_queue` (`none` / `restricted_only` / `team_and_restricted` / `all`) & one-click `retract`; zero-code OpenAI/Anthropic `memohub proxy` (`:8767`, SSE streaming, Fail-Open, SSRF allowlist); independent 2nd-vendor Fixed Judge (`MEMOHUB_JUDGE_API_KEY`).
- **v0.1.0 Core Foundation**: Symmetric SQLite ↔ PG16 storage; `WriteGuard` 45+ secret/PII redaction & Prompt Injection blocking (`422`); DB-backed `Per-User Buffer` + dual-layer MD5 dedup + UUID→integer anti-hallucination mapping; `mem://` L0–L2 & local `.md` projection; `/compat/mem0/*`.

```text
memohub/
├── README.md / README_EN.md         # Bilingual GitHub showcase pages
├── INSTALL.md / CONTRIBUTING.md     # Agent-first setup SOP & contribution guide
├── DESIGN.md / AGENTS.md            # Enterprise UI contract & 8 architecture guardrails
├── pyproject.toml                   # Python 3.11+ (memohub / memohub-api / memohub-mcp / memohub-proxy)
├── Dockerfile / docker-compose.yml  # Non-root container & Team/Enterprise named-volume stack
├── charts/memohub/                  # Zero-subchart production Helm Chart (16-table PG FORCE RLS)
├── site/                            # GitHub Pages showcase + Archify diagrams + /console captures
├── src/memohub/
│   ├── core/                        # Thick core: guard, router, buffer, dream, slots, reviews, tiering, RTBF, quotas, engine
│   ├── storage/                     # 63-method StorageRepository (SQLite / PG16 + 001–007 migrations)
│   ├── api/                         # Thin shell: FastAPI /v1/* + /compat/mem0/* + /health + /metrics
│   ├── console/                     # 4th Thin Shell: zero-build /console Governance UI
│   ├── mcp_server/                  # Pure-HTTP thin-shell MCP Server (11 tools)
│   ├── proxy/                       # Zero-code OpenAI/Anthropic transparent LLM Proxy (:8767)
│   └── adapters/                    # Zero-heavy-dep framework thin shell (AgentScope)
├── packages/agent-plugin/           # Portable Agent Plugins 1.0 (mcp.json / mcp.team.json / SKILL.md)
├── plugins/                         # Native Fail-Open shells: Claude Code / Cursor / Codex / OpenCode
├── evals/                           # 128-case bilingual Q1–Q16 benchmark (compat 96 / 64 / 40)
└── docs/                            # OpenAPI 3.1 snapshot, release reports, adaptive README SVGs
```

</details>

---

## Clients & Harnesses

Every integration shell passes automated **AST thin-shell boundary checks** (zero extraction, embedding, ACL, or SQL logic) and runs strictly **Fail-Open**:

| Client / Protocol | Integration Model | Documentation |
| :--- | :--- | :--- |
| **Claude Code** | Native Hooks (`SessionStart / UserPromptSubmit / Stop`), zero extra tool calls, Fail-Open | [`plugins/claude-code/README.md`](./plugins/claude-code/README.md) |
| **Cursor** | Pure-stdlib native Hooks (`sessionStart / beforeSubmitPrompt / stop`), UTF-8 safe | [`plugins/cursor/README.md`](./plugins/cursor/README.md) |
| **Codex CLI** | Native `notify` turn capture + `[mcp_servers.memohub]` config template | [`plugins/codex/README.md`](./plugins/codex/README.md) |
| **OpenCode** | Zero-dependency ESM plugin (native `fetch` + `AbortSignal.timeout`) | [`plugins/opencode/README.md`](./plugins/opencode/README.md) |
| **Agent Plugins 1.0** | Portable bundle for Cursor, Antigravity, Codex, OpenCode, and Claude Code (`SKILL.md`) | [`packages/agent-plugin/README.md`](./packages/agent-plugin/README.md) |
| **MCP Server (11 Tools)** | `stdio` & Bearer-authenticated `streamable-http` (Recall, Reflect, Slots, Reviews, RTBF Certs) | [`SKILL.md`](./packages/agent-plugin/skills/memohub-memory/SKILL.md) |
| **Zero-Code LLM Proxy** | Transparent OpenAI `/v1/chat/completions` & Anthropic `/v1/messages` SSE proxy | `uv run memohub proxy` |
| **Mem0 Compatibility** | Drop-in `/compat/mem0/v1/memories` & `/v3/memories/*` compatibility routes | `http://127.0.0.1:8765/compat/mem0` |
| **AgentScope Adapter** | Standalone Python adapter (async & sync APIs, `fail_open=True` default) | [`src/memohub/adapters/agentscope.py`](./src/memohub/adapters/agentscope.py) |

### CLI: Human Operations × Agent-Native JSON

| Mode | Commands |
| :--- | :--- |
| **Human Operations** | `memohub up --mode personal --with-mcp` · `memohub up --mode team --docker-up` · `memohub proxy` |
| **Agent / CI Structured JSON** | `memohub doctor --json` (redacted probe) · `memohub eval --diagnose --json` (160-case gate) · `memohub eval-memorybench --benchmark longmemeval --json` · `memohub dream --json` · `memohub archive --json` · `memohub openapi` |

---

## Benchmarks & Verification

MemoHub ships a default **160-case bilingual `Q1–Q20` enterprise benchmark** covering preferences, updates, bi-temporal replay, guardrails, 4-tier ACL, slots/webhooks, review queues, LLM proxy, 1–2 hop light graph, Dream consolidation, Reflect Q&A, tool-log offloading, encrypted cold archiving, RTBF signed certificates, 4D quotas/FinOps, distributed cache/locks, RAG resources & ACL grep, memory evolution & Mental Models, goal-aware context compaction & scoped API keys, and governance ops / S3 cert verification / OTLP tracing / 4-bucket diagnosis — while preserving 100% backward compatibility with the 128 / 96 / 64 / 40-case suites plus the MIT MemoryBench adapter (`memohub eval-memorybench`):

| Benchmark Suite | Pass Rate | ACL Leakage | Erasure Residue | Profile P95 | Recall P95 | Report |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`Q1–Q20` (160 cases, v1.1 default)** | **160 / 160 (100%)** | **0** | **0** | **0.59 ms** | **3.51 ms** | [v1.1.0 Eval & Cloud Full-Stack Report](./docs/reports/v1.1-eval-and-release-report.md) |
| `Q1–Q16` (128 cases, v1.0 compat) | 128 / 128 (100%) | 0 | 0 | 0.58 ms | 3.87 ms | [v1.0.0 Eval & Cloud Full-Stack Report](./docs/reports/v1.0-eval-and-release-report.md) |
| `Q1–Q12` (96 cases, v0.3 compat) | 96 / 96 (100%) | 0 | 0 | 0.30 ms | 3.78 ms | [v0.3.0 Eval & Release Report](./docs/reports/v0.3-eval-and-release-report.md) |
| `Q1–Q8` (64 cases, v0.2 compat) | 64 / 64 (100%) | 0 | 0 | 0.42 ms | 3.28 ms | [v0.2.0 Eval & Release Report](./docs/reports/v0.2-eval-and-release-report.md) |
| `Q1–Q5` (40 cases, v0.1 compat) | 40 / 40 (100%) | 0 | 0 | 0.36 ms | 4.26 ms | [MVP v0.1 Pilot & Eval Report](./docs/reports/mvp-v0.1-pilot-and-eval-report.md) |

<details>
<summary><b>Expand: Eval, Lint, Test &amp; PostgreSQL 16 FORCE RLS Contract Commands</b></summary>

<br/>

```bash
# 1. Default 128-case Q1–Q16 deterministic regression suite (evals/q1_q16_benchmark.json)
PYTHONUTF8=1 uv run memohub eval --json

# Backward-compatible historical suites (96 / 64 / 40 cases)
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q12_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q8_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q5_benchmark.json --json

# 2. Live cloud model eval / independent 2nd-vendor Fixed Judge (requires MEMOHUB_JUDGE_API_KEY in .env; temperature=0, never falls back)
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live --judge --json

# 3. Export OpenAPI 3.1 snapshot, full test suite (0 warnings) & Ruff lint
PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json
PYTHONUTF8=1 uv run pytest -v -W error
PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 4. Optional: Live PostgreSQL 16 + pgvector + non-superuser 16-table FORCE RLS contract suite
PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" \
  uv run pytest -m postgres -v -W error
```

</details>

---

## Security & Contributing

> [!WARNING]
> **Production Deployment Security Boundary**:
> - `docker-compose.yml` and CLI commands bind all services strictly to `127.0.0.1` by default. Before exposing the REST API, `/console`, Streamable HTTP `/mcp`, or `:8767` LLM Proxy beyond localhost, **place them behind a TLS-terminating reverse proxy and private network ACLs**, and configure strong `MEMOHUB_API_KEY`, `MEMOHUB_KMS_MASTER_KEY`, and `MEMOHUB_ERASURE_CERT_SIGNING_KEY` secrets.
> - Keep all credentials strictly inside gitignored `.env`, Kubernetes `existingSecret`, or GitHub Repository Secrets. Verify readiness with `uv run memohub doctor --json` and never embed plaintext secrets in code, logs, or PRs.

### Contributing

Issues, architecture proposals, and Pull Requests are welcome via [GitHub Issues](https://github.com/Frank-zhu2000/memohub/issues). Before opening a PR, please review:

- **[Contributing Guide (`CONTRIBUTING.md`)](./CONTRIBUTING.md)**: Dev setup, AST thin-shell gates, verification commands, and Conventional Commits.
- **[Architecture Guardrails (`AGENTS.md`)](./AGENTS.md)**: Core architectural invariants and cross-platform UTF-8 rules.
- **[Design System Contract (`DESIGN.md`)](./DESIGN.md)**: Unified visual specification for `site/` and `/console`.

### License & Clean-Room Compliance

MemoHub is clean-room open-source software licensed under the **[Apache License 2.0](./LICENSE)**, free for commercial and self-hosted enterprise use. Virtual `mem://` tiering is independently implemented with zero AGPL or non-commercial restricted code.

### Star History

<p align="center">
  <a href="https://www.star-history.com/#Frank-zhu2000/memohub&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date" />
      <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=Frank-zhu2000/memohub&type=Date" />
    </picture>
  </a>
</p>
