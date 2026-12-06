# MemoHub Agent-First Installation Guide (`INSTALL.md`)

> This guide is designed for both **coding agents** (Claude Code, Cursor, Codex, OpenCode, Antigravity, Windsurf) and **human operators** to bootstrap and verify **MemoHub v1.2.0** cleanly on macOS, Linux, or Windows.

---

## 0. Mandatory Safety & Environment Rules

1. **Never request or print plaintext secrets**:
   - Do **not** ask the user to paste API keys, database passwords, connector tokens, or KMS/signing keys into chat.
   - Do **not** read, `cat`, or echo `.env` contents or `*_API_KEY` / `*_TOKEN` / `*_SECRET` / `*_PASSWORD` values.
   - Always verify readiness with the redacted diagnostic command `uv run memohub doctor --json`.
2. **Preserve existing workspaces & data**:
   - If the user already has a `memohub` checkout or `.env` file, reuse it; never overwrite `.env` or delete `./data/`.
3. **Force UTF-8 & quote paths (especially on Windows)**:
   - Always set `PYTHONUTF8=1` before running `uv` / `python` commands.
   - Always wrap file paths in double quotes (`"..."`) to support non-ASCII paths.
4. **No silent zero-vector fallback**:
   - MemoHub requires real OpenAI-compatible cloud LLM + Embedding credentials in `.env` for live extraction and retrieval. Offline regression benchmarks (`uv run memohub eval`) run deterministically without keys.

---

## 1. Clone or Reuse Repository

Check whether the current directory is already a `memohub` checkout (`pyproject.toml` contains `name = "memohub"`). If not:

```bash
git clone https://github.com/Frank-zhu2000/memohub.git
cd memohub
```

---

## 2. Check Prerequisites & Choose Profile

Inspect available runtimes (`uv --version`, `python --version`, optional `docker --version`, `helm version`):

| Profile | Storage & Runtime | External Dependencies | Recommended For |
| :--- | :--- | :--- | :--- |
| **Personal** (default) | SQLite + `sqlite-vec` + `jieba` FTS5 + `./data/markdown_view` + encrypted `./data/attachments` | None (single process) | Local laptops, personal Claude Code / Cursor / Codex memory & local folder watch |
| **Team** | PostgreSQL 16 + `pgvector` + **25-table `FORCE RLS`** (102 symmetric repo methods) | Docker Compose (or managed PG16) | Shared team spaces, approval queues, 4-tier ACL, GitHub / Feishu sync |
| **Enterprise** | PG16 + Redis 7 (hot cache / QPS Lua lock) + MinIO/S3 (KMS shared-DEK `AES-256-GCM` attachments & cold archive) | Docker Compose `--profile enterprise` or Kubernetes Helm | Multi-tenant production, RTBF signed certificates, 4D quotas & FinOps |

---

## 3. Install Dependencies (Personal / Local Source)

**macOS / Linux:**

```bash
uv sync --extra personal --extra team --extra dev
cp -n .env.example .env
```

**Windows PowerShell:**

```powershell
$env:PYTHONUTF8 = "1"
uv sync --extra personal --extra team --extra dev
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

---

## 4. Configure `.env` Safely (User Action Required)

Stop and ask the user to edit their local gitignored `.env` file directly (never paste keys in chat):

- **Required for live Personal mode**:
  - `MEMOHUB_LLM_BASE_URL`, `MEMOHUB_LLM_MODEL`, `MEMOHUB_LLM_API_KEY`
  - `MEMOHUB_EMBEDDING_BASE_URL`, `MEMOHUB_EMBEDDING_MODEL`, `MEMOHUB_EMBEDDING_API_KEY`
- **Additionally required for Team / Docker Compose mode**:
  - `MEMOHUB_API_KEY` (non-empty Bearer token)
  - `MEMOHUB_POSTGRES_DSN` (pre-wired automatically in `docker-compose.yml`)
- **Optional Multimodal Attachment Parsers (v1.2, pure HTTP, zero mandatory `ffmpeg`)**:
  - Vision (images): `MEMOHUB_VLM_BASE_URL`, `MEMOHUB_VLM_MODEL`, `MEMOHUB_VLM_API_KEY` (any OpenAI-compatible Vision API, e.g., Bailian `qwen3-vl-plus` / StepFun)
  - PDF / Office (MinerU Cloud v4 `/file-urls/batch` or self-hosted): `MEMOHUB_MINERU_BASE_URL`, `MEMOHUB_MINERU_API_KEY`
  - Audio / Video transcription: `MEMOHUB_ASR_BASE_URL`, `MEMOHUB_ASR_MODEL`, `MEMOHUB_ASR_API_KEY` (e.g., StepFun `step-asr` / OpenAI Whisper / DashScope)
- **Optional External Sync Connectors (zero plaintext tokens in DB — `env:<VAR_NAME>` reference only)**:
  - GitHub Issues/PRs/Docs: export or set a local env var (e.g., `GITHUB_TOKEN`) and reference it as `env:GITHUB_TOKEN`
  - Feishu Drive/Wiki/Docx: set local env vars (e.g., `FEISHU_APP_ID`, `FEISHU_APP_SECRET`) and pass `env:` references; `tenant_access_token` refreshes strictly in memory
- **Optional Enterprise features** (enable only when needed):
  - Redis hot cache & lock: `MEMOHUB_ENABLE_REDIS=true` + `MEMOHUB_REDIS_URL`
  - KMS & S3/MinIO cold archive / encrypted blobs: `MEMOHUB_ENABLE_ARCHIVE=true` + `MEMOHUB_KMS_MASTER_KEY` + `MEMOHUB_ARCHIVE_*`
  - RTBF signing key: `MEMOHUB_ERASURE_CERT_SIGNING_KEY`

Once the user confirms `.env` is saved, run redacted verification:

```bash
PYTHONUTF8=1 uv run memohub doctor --json
```

Confirm `"llm_ready": true` and `"embedding_ready": true` (do not expose secret values).

---

## 5. Start Services & Verify Health

### Option A — Personal Mode (Zero External Services)

```bash
# macOS / Linux
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp

# Windows PowerShell
$env:PYTHONUTF8 = "1"; uv run memohub up --mode personal --with-mcp
```

### Option B — Team / Enterprise Stack (Docker Compose)

```bash
# Team core stack (PG16 25-table FORCE RLS + API on 127.0.0.1:8765)
docker compose up -d

# Full Enterprise stack (+ Redis 7 + MinIO + Streamable HTTP MCP + Zero-Code LLM Proxy)
docker compose --profile enterprise --profile mcp --profile proxy up -d
```

> All Compose volumes use Docker **named volumes** (zero host bind mounts) and bind strictly to `127.0.0.1` by default.

### Option C — Kubernetes Production (Helm Chart)

```bash
helm lint --strict charts/memohub
helm upgrade --install memohub charts/memohub \
  --namespace memohub --create-namespace \
  --set secrets.existingSecret=corp-memohub-secret
```

### Health & Governance Console Check

Verify the running service:

- Health endpoint: `GET http://127.0.0.1:8765/health` → expect `{"status": "ok", ...}`
- Web Governance Console (zero-build, zero-CDN, 8 panels including **Attachments** & **Connectors**): open `http://127.0.0.1:8765/console`
- Swagger / OpenAPI 3.1 (`67 paths / 87 operations / 15 tags`): `http://127.0.0.1:8765/docs`

---

## 6. Connect Agent Harnesses & External Knowledge Sources (Optional)

Pick the thin shell or pure-HTTP connector that matches the user's workflow (every shell and connector is zero-business-logic, AST-enforced, and Fail-Open):

- **Claude Code Native Hook**: `claude --plugin-dir "<path-to-memohub>/plugins/claude-code"` (see [`plugins/claude-code/README.md`](plugins/claude-code/README.md))
- **Cursor Native Hook**: load [`plugins/cursor/`](plugins/cursor/README.md) (`hooks.json`)
- **Codex CLI**: follow [`plugins/codex/README.md`](plugins/codex/README.md) & [`plugins/codex/config.example.toml`](plugins/codex/config.example.toml)
- **OpenCode ESM Plugin**: import [`plugins/opencode/index.mjs`](plugins/opencode/README.md)
- **Portable Agent Plugins 1.0 / 15 MCP Tools**: use [`packages/agent-plugin/`](packages/agent-plugin/README.md) (`mcp.json` for Personal stdio, `mcp.team.json` for Team Streamable HTTP including `/mcp/{space_id}`, `mh_sk_` space-scoped keys, `memory_read_attachment`, and `memory_connector_status`)
- **Zero-Code LLM Proxy** (any OpenAI/Anthropic client): `PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767`
- **Mem0 Drop-in Compatibility**: point Mem0 clients to `http://127.0.0.1:8765/compat/mem0`
- **Pure-HTTP External Sync Connectors** (zero direct DB access, incremental SHA-256 / ETag 304, `:tombstone` deletion cleanup):

```bash
# Local folder hot watch (automatically excludes .env / *.key / *.pem / .git)
PYTHONUTF8=1 uv run memohub watch "<path-to-notes-or-docs>" --space-id personal:owner

# Incremental Git repository commits & tracked files ingestion
PYTHONUTF8=1 uv run memohub ingest-git "<path-to-git-repo>" --space-id personal:owner

# GitHub (Issues/PRs/Docs) or Feishu (Drive/Wiki/Docx) incremental sync
PYTHONUTF8=1 uv run memohub sync --provider github --space-id team:eng --json
PYTHONUTF8=1 uv run memohub sync --provider feishu --space-id team:eng --json
```

---

## 7. Run Deterministic Offline Verification (Zero API Cost)

Before declaring setup complete, verify the local installation with the **192-case `Q1–Q24`** deterministic benchmark (plus optional 4-bucket attribution and MIT MemoryBench check):

```bash
PYTHONUTF8=1 uv run memohub eval --diagnose --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark longmemeval --json
```

Expected `eval --diagnose --json` summary: `192 / 192 (100.0%)`, `acl_leakage_count: 0`, `erasure_residue_count: 0`, `gates_passed: true`.

Report back to the user with:
1. Selected deployment profile and running URLs (`/health`, `/console` 8 panels, optional `/mcp` 15 tools or `:8767` proxy);
2. Redacted `doctor --json` readiness summary and `eval --diagnose --json` pass result;
3. Any remaining manual step (such as restarting an IDE to pick up a newly registered plugin, or setting optional multimodal/connector env vars locally in `.env`).
