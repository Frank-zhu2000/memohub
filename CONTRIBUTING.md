# Contributing to MemoHub

Thank you for your interest in contributing to **MemoHub**! This guide covers our architecture boundaries, development setup, verification gates, and pull request workflow.

---

## 1. Architecture Guardrails

MemoHub is engineered around strict simplicity and governance guarantees (detailed in [`AGENTS.md`](AGENTS.md)):

1. **Single Core, Dual Profile**: One Python core serves both Personal (`SQLite + sqlite-vec + jieba FTS5`) and Team/Enterprise (`PostgreSQL 16 + pgvector + to_tsvector('simple', fts_tokens) + FORCE RLS`) through the symmetric `StorageRepository` interface.
2. **1 Thick Core + 4 Thin Shells**:
   - **Thick Core**: `src/memohub/core/`, `src/memohub/storage/`, `src/memohub/models.py`.
   - **Thin Shells**: `src/memohub/api/`, `src/memohub/console/`, `src/memohub/mcp_server/`, `src/memohub/proxy/`, `src/memohub/adapters/`, `src/memohub/cli.py`, `packages/agent-plugin/`, and `plugins/*`.
   - Thin shells MUST NOT contain extraction, embedding, tokenization, ACL evaluation, or direct SQL/DB logic—this boundary is enforced automatically by AST tests (`tests/test_thin_shell_boundaries.py` and `tests/test_v10_web_console.py`).
3. **Fail-Fast Model Configuration**: Missing real LLM/Embedding credentials must raise `ConfigurationError`; never silently fall back to zero vectors. Automated unit/integration tests use deterministic `FakeModelRouter` doubles; real API tests are marked `@pytest.mark.live`.
4. **Clean-Room & Apache-2.0 Hygiene**: Never copy code from AGPL or non-commercial repositories. Never commit external CDN links or unsafe DOM sinks (`innerHTML`, `eval`) into `/console` or `site/`.
5. **Cross-Platform & Windows UTF-8 Discipline**: All file I/O must explicitly pass `encoding="utf-8"`; avoid hardcoding OS-specific absolute paths; Docker Compose uses named volumes only.

---

## 2. Local Development Setup

MemoHub uses [`uv`](https://docs.astral.sh/uv/) and targets Python **3.11+** (local `.python-version` pins `3.12`). Avoid global `pip install`.

```bash
# macOS / Linux
uv sync --extra personal --extra team --extra dev
PYTHONUTF8=1 uv run pytest -v -W error

# Windows PowerShell
$env:PYTHONUTF8 = "1"
uv sync --extra personal --extra team --extra dev
uv run pytest -v -W error
```

---

## 3. Required Verification Gates

Every pull request must pass all local and CI gates with zero warnings:

```bash
# 1. Ruff lint across source, tests, and hook scripts
PYTHONUTF8=1 uv run ruff check src tests plugins/claude-code/scripts plugins/cursor/scripts plugins/codex/scripts

# 2. Full unit, contract, AST boundary, and showcase hygiene test suite (0 warnings)
PYTHONUTF8=1 uv run pytest -v -W error

# 3. 128-case bilingual Q1–Q16 enterprise regression benchmark
PYTHONUTF8=1 uv run memohub eval --json
```

### Additional Conditional Gates

- **If you modify API routes or schemas**: regenerate and verify the OpenAPI 3.1 snapshot:
  ```bash
  PYTHONUTF8=1 uv run memohub openapi --output docs/openapi.json
  ```
- **If you modify PostgreSQL storage or SQL migrations**: run the real PostgreSQL 16 + `pgvector` + non-superuser `FORCE RLS` contract suite:
  ```bash
  docker compose up -d postgres
  PYTHONUTF8=1 MEMOHUB_TEST_POSTGRES_DSN="postgresql://memohub:memohub@127.0.0.1:5432/memohub" \
    uv run pytest -m postgres -v -W error
  ```
- **If you modify `charts/memohub/`**: validate Helm chart linting and template rendering:
  ```bash
  helm lint --strict charts/memohub
  helm template memohub charts/memohub --set secrets.existingSecret=corp-memohub-secret
  ```

### Non-Negotiable Security & Governance Invariants

1. Cross-tenant & 4-tier ACL leakage rate MUST remain **strictly `0`** (`acl_leakage_count == 0`).
2. Subject cascade erasure & RTBF post-scan residue MUST remain **strictly `0`** (`erasure_residue_count == 0`).
3. Bi-temporal `as_of` replay MUST match historical validity intervals while default recall NEVER returns invalidated facts.

---

## 4. Pull Request & Security Discipline

1. **Branch from `main`**: Never push directly to `main`. Use descriptive branch prefixes (`feat/...`, `fix/...`, `docs/...`, `chore/...`).
2. **Conventional Commits**: Format commit messages as `feat(scope): ...`, `fix(scope): ...`, `docs(scope): ...`, or `test(scope): ...`.
3. **Zero Credential Leakage**: Never commit `.env`, `*.db`, `data/`, API keys, private keys, real server IPs, or local drive paths.
4. **Open a Pull Request**: Describe the motivation, architectural impact, and verification output clearly. All 3 GitHub Actions CI jobs (`lint-unit-eval`, `postgres-rls-contract`, `docker-team-image`) must pass before squash-merging.
