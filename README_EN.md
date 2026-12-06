<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/hero-en-dark.svg">
      <img src="./docs/images/readme/hero-en-light.svg" alt="MemoHub v1.2.0: Governable memory built for every AI agent. Single-core dual-profile multimodal enterprise open-source memory platform." width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/"><img alt="Interactive Showcase" src="https://img.shields.io/badge/showcase-Interactive_Site-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/releases/tag/v1.2.0"><img alt="Release" src="https://img.shields.io/badge/release-v1.2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache_2.0-b8863b?style=flat-square&labelColor=101f38"></a>
  <a href="./pyproject.toml"><img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-b8863b?style=flat-square&labelColor=101f38&logo=python&logoColor=white"></a>
  <a href="https://github.com/Frank-zhu2000/memohub/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/Frank-zhu2000/memohub?style=flat-square&labelColor=101f38&color=b8863b"></a>
  <br/>
  <a href="./docs/reports/v1.2-eval-and-release-report.md"><img alt="Eval Q1-Q24" src="https://img.shields.io/badge/Eval_Q1--Q24-192%2F192_PASS-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/reports/v1.2-eval-and-release-report.md"><img alt="Zero Leak Zero Residue" src="https://img.shields.io/badge/ACL_Leak_%2F_Residue-0_%2F_0-1f7a5c?style=flat-square&labelColor=101f38"></a>
  <a href="./docs/openapi.json"><img alt="OpenAPI 3.1" src="https://img.shields.io/badge/OpenAPI_3.1-87_ops-3b6ea5?style=flat-square&labelColor=101f38"></a>
  <a href="./openspec/specs/"><img alt="OpenSpec" src="https://img.shields.io/badge/OpenSpec-26%2F26_strict-3b6ea5?style=flat-square&labelColor=101f38"></a>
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
  <a href="#clients--external-sync">Integrations</a> ·
  <a href="#benchmarks--verification">Benchmarks</a> ·
  <a href="#security--contributing">Security</a>
</p>

---

## Overview

**MemoHub** is a lightweight, clean-room, open-source **governable multimodal memory platform** designed for **personal coding workflows, team collaboration, and enterprise AI Agent infrastructure**.

Most memory libraries stop at "store and retrieve", hitting four hard walls in production: **fragmented local vs. cluster stacks, cross-user/tenant leakage, ungoverned multimodal files and external docs, and unverifiable GDPR deletion**. Written in pure Python (no Neo4j, no heavy frontend build chain), MemoHub solves all four with a **Single Core, Dual Profile** + **1 Thick Core, 4 Thin Shells** + **Database Single Source of Truth** architecture:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/images/readme/capabilities-en-dark.svg">
  <img src="./docs/images/readme/capabilities-en-light.svg" alt="MemoHub v1.2.0 three pillars: 01 Dual-Profile Multimodal Core, 02 Zero-Leak Isolation & RTBF, 03 1 Thick Core + 4 Thin Shells." width="100%">
</picture>

| Verified Release Gate (`v1.2.0`) | Measured Result | Architectural Enforcement |
| :--- | :--- | :--- |
| **Enterprise Benchmark (`Q1–Q24`)** | **`192 / 192 (100.0%)`** | Backward-compatible `160 / 128 / 96 / 64 / 40` suites + `--diagnose` 4-bucket attribution + live MIT MemoryBench |
| **Cross-Tenant & 4-Tier ACL Leakage** | **Strictly `0`** | SQL `WHERE` visibility pushdown + PostgreSQL 16 `FORCE RLS` across all **25 business tables** (102 symmetric repo methods) |
| **RTBF Erasure Residue** | **Strictly `0`** | Cascade wipe across 25 DB tables + Redis + encrypted `AttachmentBlobStore` + S3 archive & certs + `.md` + DEK shredding |
| **Live MemoryBench & Multimodal E2E** | **LongMemEval-S `3/3` (`F1 0.7692`) · LoCoMo `2/2`** | Verified live VLM (`6.90 s`), StepFun ASR (`0.96 s`), MinerU Cloud v4 batch presigned upload & byte-exact `/content` |

---

## Start Here

| What you want to do | Where to go |
| :--- | :--- |
| Let your coding agent (Claude Code / Cursor / Codex) install and verify MemoHub | [One-Line Agent Setup](#one-line-agent-setup) · [`INSTALL.md`](./INSTALL.md) |
| Run Personal mode locally in 3 minutes (zero external services) | [Quick Start](#quick-start) |
| Explore the interactive enterprise showcase and zoomable architecture diagrams | [MemoHub Showcase Site](https://frank-zhu2000.github.io/memohub/) · [Interactive Architecture](https://frank-zhu2000.github.io/memohub/diagrams/memohub-architecture.html) |
| Preview the 8-panel zero-build `/console` governance UI (including Attachments & Connectors) | [Product Tour](#product-tour) |
| Connect Claude Code, Cursor, Codex, OpenCode, 15 MCP tools, or external knowledge sync | [Clients & External Sync](#clients--external-sync) |
| Deploy Team / Enterprise stacks (PG16 25-table RLS + Redis 7 + MinIO / Helm Chart) | [Other Deployment Modes](#other-deployment-modes) |
| Review `v1.2.0` benchmark evidence and architecture trade-offs | [Architecture Comparison](#architecture-comparison) · [v1.2 Report](./docs/reports/v1.2-eval-and-release-report.md) · [v1.1 Report](./docs/reports/v1.1-eval-and-release-report.md) · [v1.0 Report](./docs/reports/v1.0-eval-and-release-report.md) |

---

## Quick Start

### One-Line Agent Setup

Using **Claude Code, Cursor, Codex, OpenCode, Antigravity, or Windsurf**? Paste this single prompt into your coding agent (includes a hard zero-plaintext-secret guardrail so your API keys never enter chat):

```text
Help me clone https://github.com/Frank-zhu2000/memohub if needed, then follow INSTALL.md to install, configure, and verify MemoHub locally. Do not ask me to paste plaintext API keys in chat or print .env—let me edit .env locally and verify readiness via `uv run memohub doctor --json` and `uv run memohub eval --diagnose --json`.
```

### Choose Your Deployment Mode

<table>
  <tr>
    <td width="33%" valign="top">
      <sub>PERSONAL · LOCAL</sub><br/>
      <b>Zero-Dependency Single Process</b><br/>
      Embedded SQLite + <code>sqlite-vec</code> + <code>jieba</code> FTS5 + encrypted local blobs &amp; <code>.md</code> views, ready for Claude / Cursor / MCP &amp; <code>watch</code>.<br/><br/>
      <a href="#personal-mode-3-minute-start">Start locally ↓</a>
    </td>
    <td width="33%" valign="top">
      <sub>TEAM &amp; ENTERPRISE · COMPOSE</sub><br/>
      <b>Full-Stack Docker Compose</b><br/>
      Spins up PostgreSQL 16 (25-table <code>FORCE RLS</code>), Redis 7, MinIO KMS encrypted blobs &amp; cold archive, 15-tool MCP &amp; LLM Proxy.<br/><br/>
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

Requires **Python 3.11+**, [`uv`](https://docs.astral.sh/uv/), and any OpenAI-compatible cloud LLM + commercial Embedding API (e.g., DeepSeek / Qwen + `bge-m3` / `Qwen3-Embedding`; optional VLM / MinerU / ASR credentials can be added in `.env` whenever needed).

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
> Want to validate the full governance engine at zero API cost first? Run `PYTHONUTF8=1 uv run memohub eval --diagnose --json` to execute all **192 `Q1–Q24` deterministic offline benchmark cases** with 4-bucket attribution in seconds.

Built-in service endpoints once started:

| Surface | Default URL | Notes |
| :--- | :--- | :--- |
| **Web Governance Console** | `http://127.0.0.1:8765/console` | Zero Node/Vite build, zero external CDNs, **8 panels** (including Attachments & Connectors), `?embed=1&theme=dark` |
| **REST API & Swagger** | `http://127.0.0.1:8765/docs` | OpenAPI 3.1 (`67 paths / 87 operations / 15 tags`); checked-in snapshot at [`docs/openapi.json`](./docs/openapi.json) |
| **Mem0 Compatibility Base** | `http://127.0.0.1:8765/compat/mem0` | Supports `/v1/ping`, `/v1/memories`, `/v3/memories/*` for drop-in client migration |
| **Streamable HTTP MCP** | `http://127.0.0.1:8766/mcp` | Enabled via `--with-mcp`; exposes **15 pure-HTTP thin-shell MCP tools**, `/mcp/{space_id}` mount & `mh_sk_` space keys |
| **Zero-Code LLM Proxy** | `http://127.0.0.1:8767` | Launched via `memohub proxy`; transparent OpenAI & Anthropic SSE proxy (Fail-Open) |
| **Prometheus Metrics** | `http://127.0.0.1:8765/metrics` | Zero-dependency, zero-PII metrics; strictly `admin`-gated in Team mode |

### Other Deployment Modes

<details>
<summary><b>Docker Compose (Team Core &amp; Enterprise Full Stack)</b></summary>

<br/>

`docker-compose.yml` uses Docker **named volumes** exclusively (`memohub_pgdata`, `memohub_redisdata`, `memohub_miniodata` — zero host bind mounts) and binds every host port strictly to `127.0.0.1` by default.

| Profile | Services Added |
| :--- | :--- |
| *(default)* | `postgres` (`pgvector/pgvector:pg16`) + `memohub-api` (`MEMOHUB_MODE=team`, 25-table `FORCE RLS`) |
| `enterprise` | `redis:7-alpine` (hot cache & atomic Lua locks) + `minio/minio` (KMS shared-DEK encrypted blobs & cold archive) |
| `mcp` | Containerized Streamable HTTP MCP gateway (`:8766/mcp`, 15 tools) |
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
<summary><b>Standalone MCP Server, LLM Proxy, External Sync Connectors, Dream &amp; Cold Archiving</b></summary>

<br/>

```bash
# Personal MCP (stdio) or Team MCP (Streamable HTTP)
PYTHONUTF8=1 uv run memohub-mcp --transport stdio
PYTHONUTF8=1 uv run memohub-mcp --transport streamable-http --host 127.0.0.1 --port 8766 --path /mcp

# Zero-code transparent LLM Proxy (OpenAI /v1/chat/completions + Anthropic /v1/messages)
PYTHONUTF8=1 uv run memohub proxy --check-only
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767

# Pure-HTTP external knowledge connectors (local watch, Git, GitHub, Feishu)
PYTHONUTF8=1 uv run memohub watch "./docs" --space-id personal:owner
PYTHONUTF8=1 uv run memohub ingest-git "." --space-id personal:owner
PYTHONUTF8=1 uv run memohub sync --provider github --space-id team:eng --json
PYTHONUTF8=1 uv run memohub sync --provider feishu --space-id team:eng --json

# Trigger same-visibility Dream consolidation or KMS + S3/MinIO cold archiving (pure HTTP CLI)
PYTHONUTF8=1 uv run memohub dream --space-id personal:owner --json
PYTHONUTF8=1 uv run memohub archive --space-id personal:owner --older-than-days 30 --json
```

</details>

---

## Product Tour

MemoHub bundles a zero-build **4th Thin Shell** governance UI at **`/console`** — zero Node/Vite toolchain, zero external CDNs, strict CSP, zero `innerHTML`, light/dark themes, and `?embed=1` iframe support across **8 governance panels**. All screenshots below are live captures (automatically adapting to GitHub's light/dark theme; click any image to zoom):

### Browse progressively, retrieve in milliseconds, and answer with verified citations

**Memory without black boxes.** Drill down virtual `mem://` directories across `L0 → L1 → L2` (including `attachments/` and on-demand decrypted cold archives), run hybrid Vector + BM25 + bi-temporal `as_of` + 1–2 hop graph recall, and run read-only bounded Reflect (`≤ 3` hops) with `1..M` anti-hallucination citations.

<a href="./site/assets/console/console-explore-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-explore-dark.png">
  <img src="./site/assets/console/console-explore-light.png" alt="MemoHub /console Explore, Hybrid Recall, and Reflect Q&A" width="100%">
</picture>
</a>

### Upload encrypted multimodal attachments with sanitized chunks and safe previews (New in v1.2)

**Images, PDFs, and audio/video governed under the exact same ACL and encryption boundary.** Pluggable pure-HTTP `VlmClient`, `MinerUClient` (Cloud v4 presigned batch or self-hosted), `AsrClient` (zero mandatory `ffmpeg`), and `MarkdownCodeParser` produce `WriteGuard`-sanitized chunks while originals live in dual-profile `AttachmentBlobStore` (`AES-256-GCM`, tamper `502`, crypto-shredded `410`) with safe raster previews, one-click reparse, and cascade deletion.

<a href="./site/assets/console/console-attachments-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-attachments-dark.png">
  <img src="./site/assets/console/console-attachments-light.png" alt="MemoHub /console Panel 7: Multimodal Attachments Upload, Sanitized Text, and Safe Preview" width="100%">
</picture>
</a>

### Sync external knowledge sources with zero-plaintext credential badges and `:tombstone` cleanup (New in v1.2)

**Live external sync without ghost memories.** Inspect local folder `watch`, Git, GitHub, and Feishu connectors alongside `env:<VAR_NAME>` credential badges (zero plaintext tokens stored in DB), incremental cursor ledgers, and one-click `:tombstone` retraction when upstream files or issues are deleted.

<a href="./site/assets/console/console-connectors-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-connectors-dark.png">
  <img src="./site/assets/console/console-connectors-light.png" alt="MemoHub /console Panel 8: External Sync Connectors, env Credential Badges, and Cursor Ledger" width="100%">
</picture>
</a>

### Preview erasure impact, shred subject keys, and verify signed RTBF certificates

**Provable Right to Be Forgotten.** Run `dry_run=true` to inspect exact affected rows across all 25 tables, encrypted attachments, cache keys, and cold blobs with zero side effects; execute full-chain erasure plus shared per-subject DEK destruction (Crypto-Shredding), pass an independent zero-residue scan, and verify tamper-evident `HMAC-SHA256` `DeletionCertificate` records.

<a href="./site/assets/console/console-erasure-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-erasure-dark.png">
  <img src="./site/assets/console/console-erasure-light.png" alt="MemoHub /console RTBF Dry-Run Preview and Signed Deletion Certificate Verification" width="100%">
</picture>
</a>

<details>
<summary><b>Expand remaining 4 console panels: Review Queue · 4D Quotas &amp; Cost · Structured Slots &amp; ACL · Entity Light Graph</b></summary>

<br/>

**Review Queue &amp; Space Policy**: Configure per-space `review_policy` (`none` / `restricted_only` / `team_and_restricted` / `all`), isolate pending drafts from live indexes, and approve, reject, or CAS-retract entries.

<a href="./site/assets/console/console-reviews-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-reviews-dark.png">
  <img src="./site/assets/console/console-reviews-light.png" alt="MemoHub /console Review Queue and Space Policy" width="100%">
</picture>
</a>

**4D Real-Time Quotas &amp; 5-Op Cost Ledger**: Enforce per-tenant `max_qps`, `monthly_token_budget`, `max_active_memories`, and `max_storage_bytes` (`429` + `Retry-After`) alongside itemized USD costs and auth-gated zero-PII Prometheus `/metrics`.

<a href="./site/assets/console/console-quotas-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-quotas-dark.png">
  <img src="./site/assets/console/console-quotas-light.png" alt="MemoHub /console Tenant Quotas, Prometheus Metrics, and 5-Op Cost Ledger" width="100%">
</picture>
</a>

**Structured Slots (CAS optimistic locking) &amp; 4-Tier ACL**: Manage dotted keys (e.g., `prod.region`, `compliance.rtbf_sla_hours`) with bi-temporal history and URI-prefix access grants.

<a href="./site/assets/console/console-slots-acl-light.png">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/console/console-slots-acl-dark.png">
  <img src="./site/assets/console/console-slots-acl-light.png" alt="MemoHub /console Structured Slots and 4-Tier ACL Panel" width="100%">
</picture>
</a>

**Zero-Graph-DB 1–2 Hop Light Graph &amp; Mermaid Export**: Relational entity and CloudEvents causal topology isolated by visibility buckets and `as_of`, with safe escaped `flowchart LR` export.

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
      <img alt="MemoHub v1.2.0 System Architecture" src="site/assets/memohub-architecture-light.svg" width="100%">
    </picture>
  </a>
</p>

<details>
<summary><b>Expand: Multimodal Ingest, External Sync, Hybrid Recall &amp; RTBF Governance Dataflow</b></summary>

<p align="center">
  <a href="https://frank-zhu2000.github.io/memohub/diagrams/memohub-dataflow.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="site/assets/memohub-dataflow-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="site/assets/memohub-dataflow-light.svg">
      <img alt="MemoHub v1.2.0 Multimodal Memory and Verifiable Governance Dataflow" src="site/assets/memohub-dataflow-light.svg" width="100%">
    </picture>
  </a>
</p>

</details>

### Architecture Comparison

| Capability | **MemoHub (`v1.2.0`)** | General Memory SDKs (e.g., Mem0) | DIY RAG / Vector Store | Heavy Graph-DB Memory (Neo4j, etc.) |
| :--- | :--- | :--- | :--- | :--- |
| **Single Core, Dual Profile** | **Zero-dep SQLite ↔ PG16 cluster** on one engine | Usually needs external vector DB or cloud | Separate stacks for local vs. prod | Requires dedicated graph DB ops |
| **Multimodal & Encrypted Blobs** | **Pure-HTTP VLM / MinerU v4 / ASR** + dual `AES-256-GCM` + 0-residue RTBF | Text-first or hosted storage | Custom parsers & blob ACL glue | Text/entity triplet extraction focus |
| **External Knowledge Sync** | **`watch` / `git` / GitHub / Feishu** + CloudEvents 1.0 + `:tombstone` | Custom app scripts required | Separate ETL pipeline | Custom graph sync & retraction |
| **Multi-Tenant Access Control** | **SQL 4-tier ACL + 25-table PG `FORCE RLS`** (admins blocked from `private`) | Basic `user_id` / `agent_id` filters | App-level manual filtering | Complex tenant isolation across stores |
| **Bi-Temporal & Evolution** | First-class `valid_from/to`, `as_of`, Dream 4-action evolution & Mental Models | Basic overwrite/update | No native fact lifecycle | Partial temporal edges, heavier ops |
| **Verifiable RTBF Compliance** | `dry_run` + DEK shredding + 25-table 0-residue scan + `HMAC-SHA256` cert | Standard delete | Manual multi-store cleanup | Cross-store orphan risk |
| **Quotas & FinOps Ledger** | Real-time 4D `429` limits + 5-op cost ledger + `/metrics` | External gateway needed | External gateway needed | External gateway needed |
| **Multi-Harness Integration** | Native Hooks (Claude/Cursor/Codex/OpenCode) + 15 MCP + Proxy + `/compat/mem0` | SDK / REST centric | Custom glue per client | Framework-coupled |

<details>
<summary><b>Expand: v0.1 – v1.2 Milestone Breakdown &amp; Repository Layout</b></summary>

<br/>

- **v1.2.0 Multimodal Attachments &amp; External Knowledge Sync (M1 – M4; 25 PG `FORCE RLS` tables, 102 repo methods, 15 MCP tools, 8-panel `/console`)**:
  - **M1 Multimodal Attachments**: Pluggable pure-HTTP `VlmClient`, `MinerUClient` (Cloud v4 `/file-urls/batch` presigned upload + self-hosted), `AsrClient` (StepFun `step-asr` / Whisper / DashScope, zero mandatory `ffmpeg`), `MarkdownCodeParser`; dual-profile `AttachmentBlobStore` (`./data/attachments` `AES-256-GCM` ↔ KMS shared-DEK S3/MinIO); `WriteGuard` sanitization; `GET /v1/attachments/{id}/content` (`502` tamper, `410` crypto-shredded); `mem://.../attachments/` & 25-table 0-residue RTBF.
  - **M2 Local Watch, Git &amp; CloudEvents 1.0**: AST-enforced pure-HTTP connectors (`src/memohub/connectors/`, 0 core/DB imports); `memohub watch <dir>` (secret exclusions, SHA-256 incremental sync, edit cleanup, `:tombstone`); `memohub ingest-git <repo>`; CloudEvents 1.0 (`application/cloudevents+json` on `POST /v1/spaces/{space_id}/events`, HMAC verification, automatic same-visibility-bucket `LinkType.CAUSAL` edges).
  - **M3 GitHub / Feishu Sync, 15 MCP &amp; 8-Panel Console**: `memohub sync --provider github|feishu` (GitHub ETag 304 + Feishu in-memory `tenant_access_token` auto-refresh, `env:<VAR>` credential refs only); MCP tools #14–15 (`memory_read_attachment`, `memory_connector_status`); `/console` Panels 7–8 (`attachments`, `connectors`).
  - **M4 Benchmarks, Live Multimodal &amp; Release**: 192-case bilingual `Q1–Q24` benchmark (`evals/q1_q24_benchmark.json`), live MIT MemoryBench (`LongMemEval-S` &amp; `LoCoMo`), live VLM/MinerU/ASR E2E verification, 26/26 strict OpenSpec specs, and `v1.2.0` release verification.
- **v1.1.0 Retrieval, Evolution &amp; Governance Ops (M1 – M4; 22 PG `FORCE RLS` tables, 86 repo methods, 13 MCP tools)**:
  - **M1**: `task_type=rag_only` chunking &amp; multi-tags, ACL-pushed `POST /v1/uri/grep` (ReDoS guard), zero-LLM intent/time routing, `session_id` dedup &amp; prefix diff, `memohub-bash`, `memory_grep`.
  - **M2**: Bi-temporal transient expiry, Dream 4-action evolution + `procedure` track + `:feedback`, provenance cascade retraction (`:invalidate` / `:forget`), zero-LLM Mental Models (`/mental-models`), entity aliases &amp; `MEMOHUB_DECISION_MODEL_*`.
  - **M3**: Goal-aware `compact-context` + `memory_compact_context`, `/mcp/{space_id}`, space-scoped `mh_sk_` keys, manual edit/rollback/re-extract (+ `/console` ops), S3 signed cert archive verification, zero-PII OTLP/Langfuse tracing.
  - **M4**: MIT MemoryBench adapter (`eval-memorybench`), 4-bucket deterministic failure diagnoser (`eval --diagnose`), 160-case `Q1–Q20` suite (`evals/q1_q20_benchmark.json`), and PyPI OIDC publishing.
- **v1.0.0 Enterprise Governance (M1 – M4)**: Pluggable Redis 7 hot cache &amp; Lua locks, KMS envelope encryption + S3/MinIO cold archive, dry-run RTBF + DEK Crypto-Shredding + `HMAC-SHA256` `DeletionCertificate`, 4D quotas (`429` + `Retry-After`) + 5-op `usage_ledger` + `/metrics` + zero-subchart Helm Chart, zero-build `/console` (`?embed=1`), and 128-case `Q1–Q16` benchmark.
- **v0.1.0 – v0.3.0 Core, Governance &amp; Cognition**: Symmetric SQLite ↔ PG16 core, `WriteGuard`, `Per-User Buffer`, `mem://` views, `/compat/mem0/*`, structured slots, review queue &amp; retract, zero-code LLM Proxy, 1–2 hop relational light graph, Dream consolidation, bounded Reflect Q&amp;A, and tool-log offloading.

```text
memohub/
├── README.md / README_EN.md         # Bilingual GitHub showcase pages
├── INSTALL.md / CONTRIBUTING.md     # Agent-first setup SOP & contribution guide
├── DESIGN.md / AGENTS.md            # Enterprise UI contract & 8 architecture guardrails
├── pyproject.toml                   # Python 3.11+ (memohub / memohub-api / memohub-mcp / memohub-proxy / memohub-bash)
├── Dockerfile / docker-compose.yml  # Non-root container & Team/Enterprise named-volume stack
├── charts/memohub/                  # Zero-subchart production Helm Chart (25-table PG FORCE RLS)
├── site/                            # GitHub Pages showcase + Archify diagrams + 8-panel /console captures
├── src/memohub/
│   ├── core/                        # Thick core: guard, router, multimodal parsers, attachment store, buffer, dream, RTBF, quotas, engine
│   ├── storage/                     # 102-method StorageRepository (SQLite / PG16 + 001–012 migrations)
│   ├── api/                         # Thin shell: FastAPI /v1/* + /compat/mem0/* + /health + /metrics (67 paths / 87 ops)
│   ├── console/                     # 4th Thin Shell: zero-build 8-panel /console Governance UI
│   ├── connectors/                  # Thin shell: pure-HTTP connectors (watch / git / github / feishu, 0 core imports)
│   ├── mcp_server/                  # Pure-HTTP thin-shell MCP Server (15 tools, /mcp/{space_id})
│   ├── proxy/                       # Zero-code OpenAI/Anthropic transparent LLM Proxy (:8767)
│   └── adapters/                    # Zero-heavy-dep framework thin shell (AgentScope)
├── packages/agent-plugin/           # Portable Agent Plugins 1.0 (mcp.json / mcp.team.json / SKILL.md)
├── plugins/                         # Native Fail-Open shells: Claude Code / Cursor / Codex / OpenCode
├── evals/                           # 192-case bilingual Q1–Q24 benchmark (compat 160 / 128 / 96 / 64 / 40 + MemoryBench)
└── docs/                            # OpenAPI 3.1 snapshot, release reports, adaptive README SVGs
```

</details>

---

## Clients & External Sync

Every integration shell and external sync connector passes automated **AST thin-shell boundary checks** (zero extraction, embedding, ACL, or SQL logic) and runs strictly **Fail-Open**:

| Client / Protocol / Connector | Integration Model | Documentation |
| :--- | :--- | :--- |
| **Claude Code** | Native Hooks (`SessionStart / UserPromptSubmit / Stop`), zero extra tool calls, Fail-Open | [`plugins/claude-code/README.md`](./plugins/claude-code/README.md) |
| **Cursor** | Pure-stdlib native Hooks (`sessionStart / beforeSubmitPrompt / stop`), UTF-8 safe | [`plugins/cursor/README.md`](./plugins/cursor/README.md) |
| **Codex CLI** | Native `notify` turn capture + `[mcp_servers.memohub]` config template | [`plugins/codex/README.md`](./plugins/codex/README.md) |
| **OpenCode** | Zero-dependency ESM plugin (native `fetch` + `AbortSignal.timeout`) | [`plugins/opencode/README.md`](./plugins/opencode/README.md) |
| **Agent Plugins 1.0** | Portable bundle for Cursor, Antigravity, Codex, OpenCode, and Claude Code (`SKILL.md`) | [`packages/agent-plugin/README.md`](./packages/agent-plugin/README.md) |
| **MCP Server (15 Tools)** | `stdio` & Bearer/`mh_sk_` `streamable-http` (`/mcp/{space_id}`), adding `memory_read_attachment` &amp; `memory_connector_status` | [`SKILL.md`](./packages/agent-plugin/skills/memohub-memory/SKILL.md) |
| **Pure-HTTP Sync Connectors** | Local folder `watch`, `ingest-git`, GitHub (ETag 304) &amp; Feishu (in-memory token refresh); `env:<VAR>` refs only, `:tombstone` cleanup | [`INSTALL.md`](./INSTALL.md) |
| **CloudEvents 1.0 Ingest** | `POST /v1/spaces/{space_id}/events` (`application/cloudevents+json`), HMAC verification &amp; same-bucket `CAUSAL` edges | [`docs/openapi.json`](./docs/openapi.json) |
| **Zero-Code LLM Proxy** | Transparent OpenAI `/v1/chat/completions` &amp; Anthropic `/v1/messages` SSE proxy | `uv run memohub proxy` |
| **Mem0 Compat &amp; AgentScope** | Drop-in `/compat/mem0/*` routes + standalone Python async/sync adapter | [`src/memohub/adapters/agentscope.py`](./src/memohub/adapters/agentscope.py) |

### CLI: Human Operations × Agent-Native JSON

| Mode | Commands |
| :--- | :--- |
| **Human Operations &amp; Sync** | `memohub up --mode personal --with-mcp` · `memohub watch <dir>` · `memohub ingest-git <repo>` · `memohub sync --provider github\|feishu` · `memohub proxy` |
| **Agent / CI Structured JSON** | `memohub doctor --json` (redacted probe) · `memohub eval --diagnose --json` (192-case gate) · `memohub eval-memorybench --benchmark longmemeval --json` · `memohub dream --json` · `memohub archive --json` · `memohub openapi` |

---

## Benchmarks & Verification

MemoHub ships a default **192-case bilingual `Q1–Q24` enterprise benchmark** (`evals/q1_q24_benchmark.json`, `v6.0.0`) covering preferences, updates, bi-temporal replay, guardrails, 4-tier ACL, slots/webhooks, review queues, LLM proxy, 1–2 hop light graph, Dream consolidation, Reflect Q&amp;A, tool-log offloading, encrypted cold archiving, RTBF signed certificates, 4D quotas/FinOps, distributed cache/locks, RAG resources &amp; ACL grep, memory evolution &amp; Mental Models, compaction &amp; scoped API keys, ops/OTLP, multimodal attachments &amp; 25-table RTBF, sync ledger/local watch/Git/`:tombstone`, CloudEvents 1.0 &amp; GitHub/Feishu sync, and 8-panel `/console` + 15 MCP tools — while preserving 100% backward compatibility with the `160 / 128 / 96 / 64 / 40`-case suites plus MIT MemoryBench (`eval-memorybench`):

| Benchmark Suite | Pass Rate | ACL Leakage | Erasure Residue | Verified Highlights | Report |
| :--- | :---: | :---: | :---: | :--- | :--- |
| **`Q1–Q24` (192 cases, v1.2 default)** | **192 / 192 (100%)** | **0** | **0** | Full multimodal, external sync, CloudEvents 1.0 &amp; 25-table RTBF | [v1.2.0 Eval &amp; Release Report](./docs/reports/v1.2-eval-and-release-report.md) |
| **MIT MemoryBench (Verified Live)** | **LongMemEval-S `3/3` · LoCoMo `2/2`** | **0** | **0** | `LongMemEval-S` `mean_token_f1 = 0.7692` (P95 `474.9 ms`); `LoCoMo` `mean_token_f1 = 0.4274` (P95 `398.0 ms`) | [v1.2.0 Eval &amp; Release Report](./docs/reports/v1.2-eval-and-release-report.md) |
| **Live Multimodal E2E (VLM / ASR / MinerU)** | **VLM/ASR PASS · MinerU batch `done`** | **0** | **0** | `qwen3-vl-plus` `6.90 s` (5 chunks) · `step-asr` `0.96 s` (6 chunks) · MinerU batch `done` (local TUN blocked CDN ZIP; 15 unit tests cover full chain) · RTBF `residual_blobs = 0` | [v1.2.0 Eval &amp; Release Report](./docs/reports/v1.2-eval-and-release-report.md) |
| `Q1–Q20` (160 cases, v1.1 compat) | 160 / 160 (100%) | 0 | 0 | Profile P95 `0.59 ms` · Recall P95 `3.51 ms` | [v1.1.0 Eval &amp; Cloud Full-Stack Report](./docs/reports/v1.1-eval-and-release-report.md) |
| `Q1–Q16` (128 cases, v1.0 compat) | 128 / 128 (100%) | 0 | 0 | Profile P95 `0.58 ms` · Recall P95 `3.87 ms` | [v1.0.0 Eval &amp; Cloud Full-Stack Report](./docs/reports/v1.0-eval-and-release-report.md) |
| `Q1–Q12` / `Q1–Q8` / `Q1–Q5` | 96 / 64 / 40 (100%) | 0 | 0 | Backward-compatible historical suites | [v0.3](./docs/reports/v0.3-eval-and-release-report.md) · [v0.2](./docs/reports/v0.2-eval-and-release-report.md) · [v0.1](./docs/reports/mvp-v0.1-pilot-and-eval-report.md) |

<details>
<summary><b>Expand: Eval, MIT MemoryBench, Lint, Test &amp; PostgreSQL 16 25-Table FORCE RLS Contract Commands</b></summary>

<br/>

```bash
# 1. Default 192-case Q1–Q24 deterministic regression suite + 4-bucket diagnosis
PYTHONUTF8=1 uv run memohub eval --diagnose --json

# Backward-compatible historical suites (160 / 128 / 96 / 64 / 40 cases) & MIT MemoryBench
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q20_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q16_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q12_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q8_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q5_benchmark.json --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark longmemeval --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark locomo --json

# 2. Live cloud model eval / independent 2nd-vendor Fixed Judge (requires MEMOHUB_JUDGE_API_KEY in .env)
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live
PYTHONUTF8=1 MEMOHUB_RUN_LIVE=1 uv run memohub eval --live --judge --json

# 3. Export OpenAPI 3.1 snapshot, full test suite (0 warnings) & Ruff lint
PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json
PYTHONUTF8=1 uv run pytest -v -W error
PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 4. Optional: Live PostgreSQL 16 + pgvector + non-superuser 25-table FORCE RLS contract suite
PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" \
  uv run pytest -m postgres -v -W error
```

</details>

---

## Security & Contributing

> [!WARNING]
> **Production Deployment Security Boundary**:
> - `docker-compose.yml` and CLI commands bind all services strictly to `127.0.0.1` by default. Before exposing the REST API, `/console`, Streamable HTTP `/mcp`, or `:8767` LLM Proxy beyond localhost, **place them behind a TLS-terminating reverse proxy and private network ACLs**, and configure strong `MEMOHUB_API_KEY`, `MEMOHUB_KMS_MASTER_KEY`, and `MEMOHUB_ERASURE_CERT_SIGNING_KEY` secrets.
> - Keep all LLM, multimodal parser (VLM / MinerU / ASR), and connector credentials strictly inside gitignored `.env`, Kubernetes `existingSecret`, or GitHub Repository Secrets (connectors persist only `env:<VAR_NAME>` references). Verify readiness with `uv run memohub doctor --json` and never embed plaintext secrets in code, logs, or PRs.

### Contributing

Issues, architecture proposals, and Pull Requests are welcome via [GitHub Issues](https://github.com/Frank-zhu2000/memohub/issues). Before opening a PR, please review:

- **[Contributing Guide (`CONTRIBUTING.md`)](./CONTRIBUTING.md)**: Dev setup, AST thin-shell &amp; connector gates, verification commands, and Conventional Commits.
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
