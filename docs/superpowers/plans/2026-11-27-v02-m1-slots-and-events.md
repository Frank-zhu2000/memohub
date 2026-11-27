# MemoHub v0.2 Milestone 1: Structured `memory_slot` & Business Event Adapters Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `subagent-driven-development` (recommended) or `executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver deterministic high-risk structured slots (`memory_slots`) with CAS optimistic locking, schema/enum validation, bi-temporal `as_of` history, top-priority recall & `mem://.../slots/` projection, zero-residue subject erasure, and signed idempotent Business Event Adapters (`order`, `ticket`, `github_ci`) symmetrically across SQLite and PostgreSQL (`FORCE RLS`).

**Architecture:**
- Upgrade `SqliteRepository` and `PostgresRepository` to apply all sorted `*.sql` migration files (`001_init.sql`, `002_v02_slots.sql`) idempotently.
- Add `ConflictError` (HTTP `409`) and `SignatureVerificationError` (HTTP `401`) to `src/memohub/exceptions.py`, plus `MemorySlot`, `SlotUpsertRequest`, `SlotSchemaSpec`, `BusinessEventRequest`, `BusinessEventResponse`, and `RecallRequest.include_slots` / `RecallResponse.slots` to `src/memohub/models.py`.
- Keep storage & domain logic modular: `src/memohub/core/slot_service.py` owns slot key validation, typed JSON/enum schema checking, and the 3 built-in Business Event Adapters (`order`, `ticket`, `github_ci`) + HMAC-SHA256 verification; `MemoHubEngine` orchestrates `upsert_slot`, `get_slot`, `list_slots`, `invalidate_slot`, `ingest_event`, `recall` slot packing, `mem://.../slots/` browsing, and `erase_subject` zero-residue cleanup.
- Thin shells (`src/memohub/api/app.py` and `src/memohub/mcp_server/server.py`) strictly delegate to `MemoHubEngine` / HTTP API without core or SQL imports.

**Tech Stack:** Python 3.12 (`>=3.11`), FastAPI, Pydantic v2, SQLite + `sqlite-vec`, PostgreSQL 16 + `pgvector` + `FORCE RLS`, `hmac`/`hashlib`, `mcp 2.x`, `pytest -W error`, `ruff`.

**Spec:** [`2026-11-27-v02-master-roadmap.md`](./2026-11-27-v02-master-roadmap.md) (Decisions D1–D4, D11) and `../design/统一记忆中台架构设计与MVP初稿计划.md` (§4.1–§4.3, §6).

## Global Constraints

- Dual-profile parity: every `memory_slots` query pushes `tenant_id`, `space_id`, 4-tier ACL (`private`/`agent`/`team`/`restricted`), and bi-temporal `as_of` into SQL `WHERE`; PostgreSQL enforces `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` on `memory_slots`.
- Deterministic write authority: ordinary `ExtractionBufferWorker` conversation extraction MUST NOT call `upsert_slot` directly.
- Zero-residue erasure: `cascade_erase_subject` MUST delete subject-owned rows from `memory_slots` (and slot revisions in `memory_revisions` and local `slots/*.md` files) with `0` residue.
- UTF-8 safety: all file reads/writes pass `encoding="utf-8"`; commands run with `$env:PYTHONUTF8=1`.
- Thin-shell boundary: `src/memohub/mcp_server/` and `src/memohub/cli.py` MUST NOT import `memohub.core` or `memohub.storage`.
- OpenAPI sync: `docs/openapi.json` MUST match `export_openapi_schema()` after API route additions.
- Branch & PR discipline: all commits go on `feat/v02-m1-slots-and-events`; open PR #5, verify local + GitHub Actions 3-job CI green, and pause for user review before merging.

---

## File Structure Map

| Action | Path | Responsibility |
| --- | --- | --- |
| Modify | `AGENTS.md` | Shift v0.2 modules into active scope in §1 Red Line #7 while keeping v0.3–v1.0 dashed modules fenced out |
| Modify | `src/memohub/exceptions.py` | Add `ConflictError` (CAS version mismatch → HTTP 409) and `SignatureVerificationError` (bad webhook HMAC → HTTP 401) |
| Modify | `src/memohub/config.py` | Add optional `webhook_signing_secret: str = ""` (`MEMOHUB_WEBHOOK_SIGNING_SECRET`) |
| Modify | `.env.example` | Document optional `MEMOHUB_WEBHOOK_SIGNING_SECRET` |
| Modify | `src/memohub/models.py` | Add `SlotValueType`, `SlotSchemaSpec`, `MemorySlot`, `SlotUpsertRequest`, `SlotInvalidateRequest`, `BusinessEventKind`, `BusinessEventRequest`, `BusinessEventResponse`; extend `RecallRequest` (`include_slots: bool = True`) and `RecallResponse` (`slots: list[MemorySlot]`) |
| Create | `src/memohub/storage/migrations/sqlite/002_v02_slots.sql` | Create `memory_slots` table + unique active-slot index + bi-temporal lookup index + `uq_sources_external_ref` event idempotency index |
| Create | `src/memohub/storage/migrations/postgres/002_v02_slots.sql` | Create `memory_slots` (`JSONB` / `TIMESTAMPTZ`) + indexes + `ENABLE/FORCE ROW LEVEL SECURITY` tenant isolation policy + `uq_sources_external_ref` |
| Modify | `src/memohub/storage/base.py` | Add abstract repository methods: `save_source_by_external_ref`, `upsert_slot`, `get_slot`, `list_slots`, `invalidate_slot` |
| Modify | `src/memohub/storage/sqlite_repo.py` | Multi-file migration loader + SQLite implementations of slot CAS/bi-temporal/ACL CRUD, `save_source_by_external_ref`, and `cascade_erase_subject` slot cleanup |
| Modify | `src/memohub/storage/postgres_repo.py` | Multi-file migration loader (`render_postgres_migration_sql`) + PostgreSQL implementations of slot CAS/bi-temporal/ACL CRUD, `save_source_by_external_ref`, and `cascade_erase_subject` slot cleanup |
| Create | `src/memohub/core/slot_service.py` | Slot key validation, `SlotSchemaSpec` value validation, HMAC-SHA256 webhook verification, and 3 built-in Business Event Adapters (`order`, `ticket`, `github_ci`) |
| Modify | `src/memohub/core/recall_assembler.py` | Add `estimate_slot_tokens()` and top-priority slot reservation inside `assemble_recall_budget()` |
| Modify | `src/memohub/core/uri_projector.py` | Render `mem://.../slots/` L0/L1/L2 virtual nodes + Personal `slots/{slot_key}.md` local Markdown projection and cleanup |
| Modify | `src/memohub/core/engine.py` | Orchestrate `upsert_slot`, `get_slot`, `list_slots`, `invalidate_slot`, `ingest_event`, recall slot packing, `mem://.../slots/` browsing, and subject erasure slot/file counts |
| Modify | `src/memohub/api/app.py` | Add REST routes: `PUT/GET /v1/spaces/{space_id}/slots/{slot_key}`, `GET /v1/spaces/{space_id}/slots`, `POST /v1/spaces/{space_id}/slots/{slot_key}:invalidate`, `POST /v1/spaces/{space_id}/events`; map `ConflictError` → `409`, `SignatureVerificationError` → `401` |
| Modify | `src/memohub/mcp_server/server.py` | Add thin-shell MCP tools `memory_slot_get` and `memory_slot_set` delegating over HTTP to `/v1/spaces/{space_id}/slots` |
| Modify | `packages/agent-plugin/skills/memohub-memory/SKILL.md` | Document `memory_slot_get` / `memory_slot_set` in sync with registered MCP tools (required by `test_skill_md_matches_registered_mcp_tools_without_drift`) |
| Modify | `docs/openapi.json` | Re-export synchronized OpenAPI 3.1.0 snapshot |
| Create | `tests/test_v02_slots_and_events.py` | Full TDD suite: slot CAS `409`, schema validation, bi-temporal `as_of`, 4-tier ACL `0`-leakage, PG `_FakePool` & live contract checks, 3 event adapters + HMAC + idempotency, recall slot priority, `mem://.../slots/` & MD projection, erasure `0`-residue, REST + MCP thin-shell checks |
| Modify | `tests/storage_contract.py` | Extend dual-DB contract suite (runs against both SQLite and live PostgreSQL `FORCE RLS`) to verify `memory_slots` CAS, `as_of`, ACL, and erasure parity |
| Modify | `tests/test_openapi_and_docker.py` | Add new v0.2 slot/event paths and response schemas to OpenAPI contract assertions |

---

### Task 1: Scope Update, Domain Models, Exceptions & Multi-File Dual-DB Migrations

**Files:**
- Modify: `AGENTS.md` (§1 Red Line #7)
- Modify: `src/memohub/exceptions.py`
- Modify: `src/memohub/config.py`
- Modify: `.env.example`
- Modify: `src/memohub/models.py`
- Create: `src/memohub/storage/migrations/sqlite/002_v02_slots.sql`
- Create: `src/memohub/storage/migrations/postgres/002_v02_slots.sql`
- Modify: `src/memohub/storage/base.py`
- Test: `tests/test_v02_slots_and_events.py`

**Interfaces:**
- Produces in `src/memohub/exceptions.py`:
  - `ConflictError(MemoHubError)` with `expected_version: int | None` and `actual_version: int | None`
  - `SignatureVerificationError(MemoHubError)`
- Produces in `src/memohub/models.py`:
  - `SlotValueType(StrEnum)`: `STRING`, `INTEGER`, `NUMBER`, `BOOLEAN`, `OBJECT`, `ARRAY`
  - `SlotSchemaSpec(BaseModel)`: `value_type: SlotValueType`, `allowed_values: list[Any] | None = None`, `required_keys: list[str] | None = None`
  - `MemorySlot(BaseModel)`: `id`, `tenant_id`, `space_id`, `subject_id`, `slot_key`, `value: Any`, `value_type: SlotValueType`, `schema_spec: SlotSchemaSpec | None`, `visibility: Visibility`, `uri_path: str`, `agent_id: str`, `source_id: str | None`, `valid_from: datetime`, `valid_to: datetime | None`, `recorded_at: datetime`, `expired_at: datetime | None`, `status: MemoryStatus`, `version: int`, `updated_by: str`
  - `SlotUpsertRequest(BaseModel)`: `subject_id: str | None = None`, `value: Any`, `value_type: SlotValueType | None = None`, `schema_spec: SlotSchemaSpec | None = None`, `visibility: Visibility | None = None`, `expected_version: int | None = None`, `valid_from: datetime | None = None`, `reason: str = ""`, `source_id: str | None = None`
  - `SlotInvalidateRequest(BaseModel)`: `subject_id: str | None = None`, `valid_to: datetime | None = None`, `expected_version: int | None = None`, `reason: str = ""`
  - `BusinessEventKind(StrEnum)`: `ORDER = "order"`, `TICKET = "ticket"`, `GITHUB_CI = "github_ci"`, `GENERIC = "generic"`
  - `BusinessEventRequest(BaseModel)`: `adapter: BusinessEventKind = BusinessEventKind.GENERIC`, `external_event_id: str`, `subject_id: str | None = None`, `visibility: Visibility | None = None`, `occurred_at: datetime | None = None`, `payload: dict[str, Any]`, `enqueue_narrative: bool = False`
  - `BusinessEventResponse(BaseModel)`: `source_id: str`, `external_event_id: str`, `deduplicated: bool`, `pii_redacted: bool`, `matched_rules: list[str]`, `applied_slots: list[MemorySlot]`, `narrative_enqueued: bool`
  - `RecallRequest.include_slots: bool = True`, `RecallResponse.slots: list[MemorySlot] = Field(default_factory=list)`
- Produces in `src/memohub/storage/base.py`:
  - `save_source_by_external_ref(self, ctx: RequestContext, source: MemorySource) -> tuple[MemorySource, bool]`
  - `upsert_slot(self, ctx: RequestContext, slot: MemorySlot, *, expected_version: int | None = None, reason: str = "") -> MemorySlot`
  - `get_slot(self, ctx: RequestContext, space_id: str, subject_id: str, slot_key: str, *, as_of: datetime | None = None) -> MemorySlot | None`
  - `list_slots(self, ctx: RequestContext, space_id: str, *, subject_id: str | None = None, prefix: str | None = None, as_of: datetime | None = None) -> list[MemorySlot]`
  - `invalidate_slot(self, ctx: RequestContext, space_id: str, subject_id: str, slot_key: str, valid_to: datetime, *, expected_version: int | None = None, reason: str = "") -> bool`

- [ ] **Step 1: Write failing tests for v0.2 models, exceptions, and PG/SQLite migration DDL**

Create `tests/test_v02_slots_and_events.py`:

```python
"""v0.2 Milestone 1 TDD tests: structured memory_slot, CAS, bi-temporal, ACL, events & recall."""

from __future__ import annotations

from pathlib import Path

from memohub.exceptions import ConflictError, SignatureVerificationError
from memohub.models import (
    BusinessEventKind,
    BusinessEventRequest,
    MemorySlot,
    RecallRequest,
    RecallResponse,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    Visibility,
)
from memohub.storage.postgres_repo import render_postgres_migration_sql


def test_v02_models_exceptions_and_dual_migrations_ddl() -> None:
    err = ConflictError("version mismatch", expected_version=1, actual_version=2)
    assert err.expected_version == 1
    assert err.actual_version == 2
    assert issubclass(SignatureVerificationError, Exception)

    slot = MemorySlot(
        id="slot_1",
        tenant_id="t1",
        space_id="team:eng",
        subject_id="alice",
        slot_key="account.tier",
        value="enterprise",
        value_type=SlotValueType.STRING,
        schema_spec=SlotSchemaSpec(
            value_type=SlotValueType.STRING,
            allowed_values=["free", "pro", "enterprise"],
        ),
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/slots/account.tier.md",
        updated_by="alice",
    )
    assert slot.version == 1
    assert RecallRequest(query="tier").include_slots is True
    assert RecallResponse().slots == []

    req = SlotUpsertRequest(value="enterprise", expected_version=0)
    assert req.expected_version == 0
    ev = BusinessEventRequest(
        adapter=BusinessEventKind.ORDER,
        external_event_id="ord-evt-1",
        payload={"order_id": "ORD-1", "customer_id": "cust_1", "status": "paid"},
    )
    assert ev.adapter == BusinessEventKind.ORDER

    sqlite_m2 = (
        Path("src/memohub/storage/migrations/sqlite/002_v02_slots.sql")
        .read_text(encoding="utf-8")
    )
    assert "CREATE TABLE IF NOT EXISTS memory_slots" in sqlite_m2
    assert "uq_slots_active" in sqlite_m2
    assert "uq_sources_external_ref" in sqlite_m2

    pg_sql = render_postgres_migration_sql(16)
    assert "CREATE TABLE IF NOT EXISTS memory_slots" in pg_sql
    assert "ALTER TABLE memory_slots ENABLE ROW LEVEL SECURITY" in pg_sql
    assert "ALTER TABLE memory_slots FORCE ROW LEVEL SECURITY" in pg_sql
    assert "CREATE POLICY memory_slots_tenant_isolation ON memory_slots" in pg_sql
    assert "uq_sources_external_ref" in pg_sql
```

- [ ] **Step 2: Run test to verify it fails**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py::test_v02_models_exceptions_and_dual_migrations_ddl -v`
Expected: FAIL with `ImportError` (`ConflictError` / `MemorySlot` not defined).

- [ ] **Step 3: Implement exceptions, config field, models, SQLite/PG `002_v02_slots.sql`, `AGENTS.md` scope update, and `StorageRepository` ABC additions**

Key DDL for `002_v02_slots.sql` (SQLite & PostgreSQL symmetric):
- `memory_slots` columns: `id`, `tenant_id`, `space_id`, `subject_id`, `agent_id`, `slot_key`, `value_json`, `value_type`, `schema_spec_json`, `visibility`, `uri_path`, `source_id`, `valid_from`, `valid_to`, `recorded_at`, `expired_at`, `status`, `version`, `updated_by`.
- Partial unique index `uq_slots_active` on `(tenant_id, space_id, subject_id, slot_key) WHERE status = 'active' AND valid_to IS NULL` — guarantees at most one active slot row per key while preserving full bi-temporal history rows!
- Lookup index `idx_slots_bitemporal` on `(tenant_id, space_id, subject_id, slot_key, valid_from, valid_to)` and `idx_slots_space_status` on `(tenant_id, space_id, status)`.
- Partial unique index `uq_sources_external_ref` on `memory_sources (tenant_id, space_id, kind, external_ref) WHERE external_ref IS NOT NULL AND deleted_at IS NULL` — guarantees atomic `external_event_id` idempotency!
- PostgreSQL `002_v02_slots.sql` additionally enables `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `CREATE POLICY memory_slots_tenant_isolation ON memory_slots USING (tenant_id = current_setting('app.tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.tenant_id', true));`.
- Update `render_postgres_migration_sql()` in `postgres_repo.py` to concatenate all sorted `migrations/postgres/*.sql` files.

- [ ] **Step 4: Run test to verify it passes**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py::test_v02_models_exceptions_and_dual_migrations_ddl -v -W error`
Expected: PASS.

- [ ] **Step 5: Commit Task 1**

```bash
git add AGENTS.md .env.example src/memohub/exceptions.py src/memohub/config.py src/memohub/models.py src/memohub/storage/base.py src/memohub/storage/migrations/ tests/test_v02_slots_and_events.py
git commit -m "feat(v02-m1): add memory_slot & business event models, exceptions, and dual-DB 002 migrations"
```

---

### Task 2: Dual-DB Storage Implementations (`SqliteRepository` & `PostgresRepository`) + Shared Contract Gate

**Files:**
- Modify: `src/memohub/storage/sqlite_repo.py`
- Modify: `src/memohub/storage/postgres_repo.py`
- Modify: `tests/storage_contract.py`
- Modify: `tests/test_postgres_repo.py`
- Modify: `tests/test_v02_slots_and_events.py`

**Interfaces:**
- Consumes: `StorageRepository` slot & `save_source_by_external_ref` signatures from Task 1, `ConflictError`.
- Produces: Complete symmetric SQLite and PostgreSQL implementations of:
  - Multi-file migration execution (`sorted(migrations_dir.glob("*.sql"))`) in `init_schema()`
  - `save_source_by_external_ref(ctx, source)` with race-safe `ON CONFLICT` / integrity catch returning `(existing, False)` on duplicate `(tenant_id, space_id, kind, external_ref)`
  - `upsert_slot(ctx, slot, expected_version=None, reason="")`:
    - Checks space write ACL + `private` subject match (`slot.visibility == PRIVATE` requires `slot.subject_id == ctx.user_id`)
    - Inside transaction (with `FOR UPDATE` on PG active row):
      - Reads current active row (`status = 'active' AND valid_to IS NULL`) for `(tenant_id, space_id, subject_id, slot_key)`
      - Computes `current_version = current.version if current else 0`
      - If `expected_version is not None and expected_version != current_version`: raises `ConflictError(expected_version=expected_version, actual_version=current_version)`
      - If `current` exists: marks old row `status = 'invalidated'`, `valid_to = new.valid_from`, `expired_at = utc_now()`
      - Inserts new active row with `version = current_version + 1`
      - Inserts audit row in `memory_revisions` (`memory_id = new_slot.id`, `action = 'slot_create' | 'slot_update'`, `before_json`, `after_json`, `actor_id = ctx.user_id`)
  - `get_slot(ctx, space_id, subject_id, slot_key, as_of=None)` and `list_slots(ctx, space_id, subject_id=None, prefix=None, as_of=None)`:
    - Strictly pushes `tenant_id`, `space_id`, 4-tier SQL ACL (`private`/`agent`/`team`/`restricted` reusing same rules as `memory_items`), and bi-temporal filter (`status = 'active' AND valid_to IS NULL` when `as_of is None`; `status != 'deleted' AND valid_from <= as_of AND (valid_to IS NULL OR valid_to > as_of)` when `as_of` is set)
  - `invalidate_slot(ctx, space_id, subject_id, slot_key, valid_to, expected_version=None, reason="")`:
    - Checks write ACL & optional `expected_version` (`ConflictError` on mismatch), sets `status = 'invalidated'`, `valid_to`, `expired_at`, writes `memory_revisions` (`action = 'slot_invalidate'`)
  - `cascade_erase_subject(ctx, space_id, subject_id)`:
    - Also deletes matching `memory_slots` rows and their `memory_revisions` rows atomically in the same transaction, adding `"slots"` count to the returned erasure dict!

- [ ] **Step 1: Write failing tests in `tests/storage_contract.py` and `tests/test_v02_slots_and_events.py`**

Add contract assertions covering:
1. Create slot (`expected_version=0`) → version 1; update (`expected_version=1`) → version 2; stale CAS (`expected_version=1`) → raises `ConflictError(expected_version=1, actual_version=2)`.
2. Bi-temporal `as_of` replay on `get_slot` and `list_slots`: default returns T2 value; `as_of` between T1 and T2 returns T1 value; `as_of` before T1 returns `None`/empty.
3. 4-tier ACL SQL pushdown on `memory_slots`: `private` hidden from `admin` and `bob`; `agent` isolated by `agent_id`; `team` requires owner/admin/ACL; `restricted` enforces `resource_uri_prefix` match; cross-tenant `tenant_b` gets `0` rows (also enforced by PG `FORCE RLS`!).
4. `save_source_by_external_ref`: second insert with same `(tenant_id, space_id, kind, external_ref)` returns `(original, False)`.
5. `cascade_erase_subject`: deletes all subject `memory_slots` + their `memory_revisions`, returning `erased["slots"] >= 1` and leaving `0` rows in `memory_slots`.

- [ ] **Step 2: Run tests to verify failure**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_sqlite_repo.py tests/test_postgres_repo.py tests/test_v02_slots_and_events.py -v`
Expected: FAIL (`TypeError: Can't instantiate abstract class ...` or missing slot methods).

- [ ] **Step 3: Implement SQLite & PostgreSQL repository methods + PG `_FakePool` unit tests**

Implement symmetric methods in `src/memohub/storage/sqlite_repo.py` and `src/memohub/storage/postgres_repo.py`, plus PG SQL-pushdown unit tests in `tests/test_postgres_repo.py` verifying `FOR UPDATE`, `set_config('app.tenant_id', %s, true)`, ACL pushdown, and `DELETE FROM memory_slots` in `cascade_erase_subject`.

- [ ] **Step 4: Run tests to verify pass**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_sqlite_repo.py tests/test_postgres_repo.py tests/test_v02_slots_and_events.py -v -W error`
Expected: PASS (`0 warnings`).

- [ ] **Step 5: Commit Task 2**

```bash
git add src/memohub/storage/sqlite_repo.py src/memohub/storage/postgres_repo.py tests/storage_contract.py tests/test_postgres_repo.py tests/test_v02_slots_and_events.py
git commit -m "feat(v02-m1): implement dual-DB memory_slot CAS, bi-temporal ACL, event idempotency, and zero-residue erasure"
```

---

### Task 3: `SlotService` (Key/Schema Validation) & 3 Built-In Business Event Adapters (`order`, `ticket`, `github_ci`)

**Files:**
- Create: `src/memohub/core/slot_service.py`
- Modify: `tests/test_v02_slots_and_events.py`

**Interfaces:**
- Produces in `src/memohub/core/slot_service.py`:
  - `validate_slot_key(slot_key: str) -> str`: enforces `^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`, rejects `..`, slashes, whitespace, null bytes, and Windows reserved path stems (`InvalidInputError`).
  - `infer_slot_value_type(value: Any) -> SlotValueType`: maps `bool` before `int` (`bool` is subclass of `int` in Python!), `int`, `float`, `str`, `dict`, `list`.
  - `validate_slot_value(value: Any, value_type: SlotValueType, schema_spec: SlotSchemaSpec | None = None) -> None`: validates exact runtime type (`bool` never accepted as `INTEGER`), `allowed_values` membership, and `required_keys` for `OBJECT` (`InvalidInputError`).
  - `verify_webhook_signature(raw_body: bytes, signature_header: str | None, secret: str) -> None`: constant-time `hmac.compare_digest` check for `sha256=<hex>` when `secret` is configured (`SignatureVerificationError` on missing/invalid signature).
  - `NormalizedEventResult(BaseModel)`: `subject_id: str`, `summary_text: str`, `slot_updates: list[SlotUpsertRequest]`, `slot_keys: list[str]`, `uri_subpath: str`
  - `adapt_business_event(req: BusinessEventRequest, *, default_subject_id: str) -> NormalizedEventResult`:
    - `order`: expects `order_id`, `status` (optional `customer_id`, `amount`, `currency`, `tier`) → updates `order.{order_id}.status` (`STRING`), optional `account.tier` (`STRING`), builds human-readable summary.
    - `ticket`: expects `ticket_id`, `status` (optional `priority`, `requester_id`, `assignee`, `title`) → updates `ticket.{ticket_id}.status`, optional `ticket.{ticket_id}.priority`.
    - `github_ci`: expects `repository` (or `repo`), `conclusion` or `status` (optional `branch`/`ref`, `commit_sha`, `workflow`, `run_id`) → updates `ci.{repo_slug}.last_status` and `ci.{repo_slug}.last_sha`.
    - `generic`: accepts `slot_updates: dict[str, Any]` and optional `summary: str` directly.

- [ ] **Step 1: Write failing unit tests for key/type/schema validation, HMAC verification, and all 4 event adapters**

Test:
- `validate_slot_key` accepts `account.tier`, `order.ORD-42.status`, rejects `../secret`, `CON`, empty string, spaces.
- `validate_slot_value` rejects `True` for `INTEGER`, rejects value outside `allowed_values`, rejects `OBJECT` missing `required_keys`.
- `verify_webhook_signature` passes valid `sha256=...` HMAC, raises `SignatureVerificationError` on tampered payload or missing header when secret is set, and is a no-op when secret is empty.
- `adapt_business_event` for `order`, `ticket`, `github_ci`, and `generic` produces deterministic `slot_keys`, `slot_updates`, and concise summaries; raises `InvalidInputError` on missing required adapter fields.

- [ ] **Step 2: Run tests to verify failure**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py -k "slot_key or slot_value or hmac or adapter" -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'memohub.core.slot_service'`).

- [ ] **Step 3: Implement `src/memohub/core/slot_service.py`**

Implement clean pure-Python module with zero DB imports.

- [ ] **Step 4: Run tests to verify pass**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py -v -W error`
Expected: PASS.

- [ ] **Step 5: Commit Task 3**

```bash
git add src/memohub/core/slot_service.py tests/test_v02_slots_and_events.py
git commit -m "feat(v02-m1): add SlotService validation, HMAC verification, and order/ticket/github_ci event adapters"
```

---

### Task 4: Engine Orchestration, Top-Priority Recall Packing, `mem://.../slots/` & Personal `.md` Projection

**Files:**
- Modify: `src/memohub/core/recall_assembler.py`
- Modify: `src/memohub/core/uri_projector.py`
- Modify: `src/memohub/core/engine.py`
- Modify: `tests/test_v02_slots_and_events.py`

**Interfaces:**
- Consumes: `SlotService` functions from Task 3, `StorageRepository` slot & `save_source_by_external_ref` methods from Task 2.
- Produces in `src/memohub/core/recall_assembler.py`:
  - `estimate_slot_tokens(slot: MemorySlot) -> int`
  - `assemble_recall_budget(profile, items, budget_tokens, slots=None) -> tuple[list[MemoryItem], int, int]` (or companion `assemble_recall_with_slots(...)` keeping backwards compatibility with existing `test_recall_budget_and_filters.py` callers!)
- Produces in `src/memohub/core/uri_projector.py`:
  - `slot_uri(space_id: str, subject_id: str, slot_key: str) -> str`:
    - Canonical personal space → `mem://personal/{subject_id}/slots/{slot_key}.md`
    - Team/project/infra space → `mem://{kind}/{name}/slots/{slot_key}.md` (for `infra:t:app` → `mem://infra/t/app/slots/{slot_key}.md`)
  - `render_slot_markdown(slot: MemorySlot) -> str`
  - `project_personal_slots(subject_id: str, slots: list[MemorySlot]) -> list[Path]` (writes `./data/markdown_view/personal/{subject_id}/slots/{slot_key}.md` and removes stale invalidated slot `.md` files)
  - `list_uri` / `browse_uri` support for `slots/` directory nodes and `slots/{slot_key}.md` L0/L1/L2 rendering
- Produces in `src/memohub/core/engine.py`:
  - `upsert_slot(ctx, space_id, slot_key, req) -> MemorySlot` (applies `WriteGuard` to string/JSON slot values, enforces deterministic write authority & CAS, projects Personal slot `.md`)
  - `get_slot(ctx, space_id, slot_key, subject_id=None, as_of=None) -> MemorySlot | None`
  - `list_slots(ctx, space_id, subject_id=None, prefix=None, as_of=None) -> list[MemorySlot]`
  - `invalidate_slot(ctx, space_id, slot_key, req) -> bool` (invalidates slot and refreshes Personal `.md`)
  - `ingest_event(ctx, space_id, req) -> BusinessEventResponse` (checks space write ACL, runs `WriteGuard` on serialized event payload, persists L0 `memory_sources(kind='event', external_ref=req.external_event_id)` via `save_source_by_external_ref`, returns early with `deduplicated=True` on replay without duplicating slots, applies deterministic `upsert_slot` for each adapted slot, optionally triggers `worker.notify_new_source` only when `req.enqueue_narrative=True`, else marks L0 `extract_status='done'`)
  - `recall(ctx, space_id, req)`: fetches authorized `slots` when `req.include_slots` is True (respecting `req.as_of` and `req.subject_id`), reserves slot tokens at top priority inside `budget_tokens` before packing unstructured `items`, and NEVER fails if retrieval degrades (slots + profile still returned in degraded mode!).
  - `erase_subject(ctx, space_id, subject_id)`: returns `erased["slots"]` and deletes `personal/{subject_id}/slots/*.md` leaving `0` files/rows!

- [ ] **Step 1: Write failing Engine integration tests**

Test in `tests/test_v02_slots_and_events.py`:
1. `engine.upsert_slot` writes validated slot with `WriteGuard` PII masking on string values, blocks prompt injection (`WriteBlockedError`), returns `ConflictError` on stale `expected_version`.
2. `engine.retain` + `engine.flush_buffer` (conversation LLM extraction) NEVER overwrites an existing `memory_slot` value.
3. `engine.recall` returns `resp.slots` with active slots prioritized inside `budget_tokens` (verified under tight `budget_tokens` where slot stays and lower-priority unstructured item is truncated); `as_of` returns historical slot value; unauthorized user gets `resp.slots == []`.
4. `engine.list_uri` and `engine.browse_uri` list `slots` directory and render `mem://personal/alice/slots/account.tier.md` across L0/L1/L2 and `as_of`; Personal mode creates `personal/alice/slots/account.tier.md` on disk.
5. `engine.ingest_event` for `order`, `ticket`, `github_ci` creates L0 `memory_sources(kind='event')`, deterministically upserts slots, and replays idempotently (`deduplicated=True`, version unchanged).
6. `engine.erase_subject` clears `memory_slots` rows and `personal/alice/slots/*.md` with `0` residue.

- [ ] **Step 2: Run tests to verify failure**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py -v`
Expected: FAIL (`AttributeError: 'MemoHubEngine' object has no attribute 'upsert_slot'`).

- [ ] **Step 3: Implement `recall_assembler.py`, `uri_projector.py`, and `engine.py` updates**

Keep `assemble_recall_budget(profile, items, budget_tokens)` signature backwards compatible (add optional `slots: list[MemorySlot] | None = None` or separate helper `pack_slots_and_items`). Ensure `list_uri` / `browse_uri` merge slot virtual nodes cleanly with memory item nodes without breaking any v0.1 URI tests.

- [ ] **Step 4: Run tests to verify pass**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py tests/test_recall_budget_and_filters.py tests/test_uri_browsing.py tests/test_personal_md_projection.py -v -W error`
Expected: PASS.

- [ ] **Step 5: Commit Task 4**

```bash
git add src/memohub/core/recall_assembler.py src/memohub/core/uri_projector.py src/memohub/core/engine.py tests/test_v02_slots_and_events.py
git commit -m "feat(v02-m1): wire slots & events through MemoHubEngine, recall budget, mem:// URI, and MD projection"
```

---

### Task 5: REST API Routes, MCP Thin-Shell Tools, `SKILL.md` Sync, OpenAPI Snapshot & Full Gate

**Files:**
- Modify: `src/memohub/api/app.py`
- Modify: `src/memohub/mcp_server/server.py`
- Modify: `packages/agent-plugin/skills/memohub-memory/SKILL.md`
- Modify: `docs/openapi.json`
- Modify: `tests/test_openapi_and_docker.py`
- Modify: `tests/test_v02_slots_and_events.py`

**Interfaces:**
- REST routes in `src/memohub/api/app.py` (tagged `"slots"` and `"events"`, secured with `BearerAuth`, typed Pydantic responses + `401`/`403`/`404`/`409`/`422`):
  - `PUT /v1/spaces/{space_id}/slots/{slot_key}` → `200 MemorySlot` (CAS mismatch → `409 Conflict`, invalid schema/key → `422`, prompt injection → `422`)
  - `GET /v1/spaces/{space_id}/slots/{slot_key}` → `200 MemorySlot` (`404` if absent or ACL-hidden; supports `subject_id` & `as_of` query params)
  - `GET /v1/spaces/{space_id}/slots` → `200 SlotListResponse` (`subject_id`, `prefix`, `as_of` query params)
  - `POST /v1/spaces/{space_id}/slots/{slot_key}:invalidate` → `200 InvalidateResponse` (`409` on CAS mismatch, `404` if absent)
  - `POST /v1/spaces/{space_id}/events` → `200 BusinessEventResponse` (validates `X-MemoHub-Signature-256` / `X-Hub-Signature-256` against `settings.webhook_signing_secret` if configured → `401` on bad signature)
- MCP tools in `src/memohub/mcp_server/server.py` (strictly HTTP-forwarding thin shell):
  - `memory_slot_get(space_id, slot_key="", subject_id=None, prefix=None, as_of=None)`
  - `memory_slot_set(space_id, slot_key, value, expected_version=None, visibility=None, reason="")`

- [ ] **Step 1: Write failing REST, MCP, and OpenAPI sync tests**

Test in `tests/test_v02_slots_and_events.py`:
- REST `PUT /slots/{key}` creates v1, updates v2 with `expected_version=1`, returns `409` on stale `expected_version=1`, returns `422` on invalid enum value.
- REST `GET /slots/{key}` returns `404` for unauthorized user (`private` / `restricted` ACL zero-leakage).
- REST `POST /events` verifies HMAC-SHA256 (`401` on bad signature, `200` on valid signature), idempotent replay (`deduplicated=True`), and subsequent `POST /recall` includes updated slot in `slots`.
- MCP `memory_slot_set` / `memory_slot_get` roundtrip through `FastMCP` over HTTP mock transport with zero core/storage imports.

- [ ] **Step 2: Run tests to verify failure**

Run: `$env:PYTHONUTF8=1; uv run pytest tests/test_v02_slots_and_events.py tests/test_openapi_and_docker.py tests/test_agent_plugin_package.py -v`
Expected: FAIL (`404` on new REST routes / missing MCP tools).

- [ ] **Step 3: Implement REST endpoints, MCP tools, `SKILL.md` tool documentation, and re-export `docs/openapi.json`**

After updating `app.py`, `server.py`, `SKILL.md`, and `test_openapi_and_docker.py`, run:
`$env:PYTHONUTF8=1; uv run memohub openapi --output docs/openapi.json`

- [ ] **Step 4: Run full local verification gate (ruff + full pytest + 40-case eval)**

Run:
```powershell
$env:PYTHONUTF8=1
uv run ruff check src tests plugins/claude-code/scripts
uv run pytest -v -W error
uv run memohub eval --json
```
Expected:
- `ruff`: `All checks passed!`
- `pytest -v -W error`: all tests PASSED (`0 warnings`, including AST thin-shell gates, `test_week4_acceptance.py`, and `test_agent_plugin_package.py`)
- `memohub eval --json`: `40 / 40`, `gates_passed: true`, `acl_leakage_count: 0`, `erasure_residue_count: 0`

- [ ] **Step 5: Commit Task 5, push branch, open PR #5, verify GitHub Actions 3-job CI green, and pause for user review**

```bash
git add src/memohub/api/app.py src/memohub/mcp_server/server.py packages/agent-plugin/skills/memohub-memory/SKILL.md docs/openapi.json tests/test_openapi_and_docker.py tests/test_v02_slots_and_events.py
git commit -m "feat(v02-m1): expose slots & business events REST/MCP endpoints and sync OpenAPI 3.1 snapshot"
git push -u origin feat/v02-m1-slots-and-events
gh pr create --base main --head feat/v02-m1-slots-and-events ...
gh pr checks --watch --interval 10
```
**STOP after CI 3/3 passes** — present PR #5 URL, diff summary, and CI evidence to the user and wait for explicit approval before merging!
