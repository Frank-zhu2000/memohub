"""v0.2 Milestone 1 TDD tests: structured memory_slot, CAS, bi-temporal, ACL, events & recall."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memohub.config import Settings
from memohub.exceptions import ConflictError, MemoHubError, SignatureVerificationError
from memohub.models import (
    BusinessEventKind,
    BusinessEventRequest,
    BusinessEventResponse,
    MemorySlot,
    RecallRequest,
    RecallResponse,
    RequestContext,
    SlotInvalidateRequest,
    SlotListResponse,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.base import StorageRepository
from memohub.storage.postgres_repo import render_postgres_migration_sql
from memohub.storage.sqlite_repo import SqliteRepository

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_v02_models_exceptions_and_dual_migrations_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMOHUB_WEBHOOK_SIGNING_SECRET", raising=False)
    err = ConflictError("version mismatch", expected_version=1, actual_version=2)
    assert isinstance(err, MemoHubError)
    assert err.expected_version == 1
    assert err.actual_version == 2
    assert issubclass(SignatureVerificationError, MemoHubError)

    cfg = Settings(_env_file=None)
    assert cfg.webhook_signing_secret == ""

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
    assert slot.agent_id == "default"
    assert SlotListResponse(slots=[slot]).slots == [slot]
    assert RecallRequest(query="tier").include_slots is True
    assert RecallResponse().slots == []

    req = SlotUpsertRequest(value="enterprise", expected_version=0)
    assert req.expected_version == 0
    inv = SlotInvalidateRequest(expected_version=1, reason="deprecated")
    assert inv.expected_version == 1
    assert inv.reason == "deprecated"

    ev = BusinessEventRequest(
        adapter=BusinessEventKind.ORDER,
        external_event_id="ord-evt-1",
        payload={"order_id": "ORD-1", "customer_id": "cust_1", "status": "paid"},
    )
    assert ev.adapter == BusinessEventKind.ORDER
    ev_resp = BusinessEventResponse(
        source_id="src_1",
        external_event_id="ord-evt-1",
        deduplicated=False,
        pii_redacted=False,
        matched_rules=[],
        applied_slots=[slot],
        narrative_enqueued=False,
    )
    assert ev_resp.applied_slots[0].slot_key == "account.tier"

    sqlite_dir = _REPO_ROOT / "src" / "memohub" / "storage" / "migrations" / "sqlite"
    sqlite_m2 = (sqlite_dir / "002_v02_slots.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS memory_slots" in sqlite_m2
    assert "uq_slots_active" in sqlite_m2
    assert "idx_slots_bitemporal" in sqlite_m2
    assert "idx_slots_space_status" in sqlite_m2
    assert "uq_sources_external_ref" in sqlite_m2

    conn = sqlite3.connect(":memory:")
    try:
        for _ in range(2):
            for mig in sorted(sqlite_dir.glob("*.sql")):
                conn.executescript(mig.read_text(encoding="utf-8"))
        created = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            )
        }
        assert {
            "memory_slots",
            "uq_slots_active",
            "idx_slots_bitemporal",
            "idx_slots_space_status",
            "uq_sources_external_ref",
        }.issubset(created)
    finally:
        conn.close()

    pg_sql = render_postgres_migration_sql(16)
    assert "CREATE EXTENSION IF NOT EXISTS vector" in pg_sql
    assert "vector(16)" in pg_sql
    assert "CREATE TABLE IF NOT EXISTS memory_slots" in pg_sql
    assert "uq_slots_active" in pg_sql
    assert "idx_slots_bitemporal" in pg_sql
    assert "idx_slots_space_status" in pg_sql
    assert "ALTER TABLE memory_slots ENABLE ROW LEVEL SECURITY" in pg_sql
    assert "ALTER TABLE memory_slots FORCE ROW LEVEL SECURITY" in pg_sql
    assert "CREATE POLICY memory_slots_tenant_isolation ON memory_slots" in pg_sql
    assert "uq_sources_external_ref" in pg_sql

    for method_name in (
        "save_source_by_external_ref",
        "upsert_slot",
        "get_slot",
        "list_slots",
        "invalidate_slot",
    ):
        method = getattr(StorageRepository, method_name)
        assert getattr(method, "__isabstractmethod__", False) is True


async def test_sqlite_init_schema_runs_all_migrations_and_slot_revisions_zero_residue(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "中文槽位库" / "slots.db"
    repo = SqliteRepository(str(db_file), embedding_dim=8)
    await repo.init_schema()
    ctx = RequestContext(
        tenant_id="t_slot_rev", user_id="alice", agent_id="claude", roles=["owner"]
    )
    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="personal:alice", tenant_id="t_slot_rev", kind=SpaceKind.PERSONAL, owner_id="alice"
        ),
    )
    t1 = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 4, 2, 9, 0, tzinfo=UTC)
    t3 = datetime(2026, 4, 3, 9, 0, tzinfo=UTC)

    v1 = await repo.upsert_slot(
        ctx,
        MemorySlot(
            id="slot_rev_1",
            tenant_id="t_slot_rev",
            space_id="personal:alice",
            subject_id="alice",
            slot_key="account.tier",
            value="free",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/slots/account.tier.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
        reason="signup",
    )
    v2 = await repo.upsert_slot(
        ctx,
        v1.model_copy(update={"id": "slot_rev_2", "value": "enterprise", "valid_from": t2}),
        expected_version=1,
        reason="upgrade",
    )
    assert v2.version == 2
    assert (
        await repo.invalidate_slot(
            ctx, "personal:alice", "alice", "account.tier", t3, expected_version=2, reason="closed"
        )
        is True
    )
    await repo.close()

    # Reopen and re-run init_schema() idempotently; inspect memory_revisions audit trail
    repo2 = SqliteRepository(str(db_file), embedding_dim=8)
    await repo2.init_schema()
    try:
        assert repo2._conn is not None
        actions = [
            row[0]
            for row in repo2._conn.execute(
                "SELECT action FROM memory_revisions WHERE tenant_id = ? ORDER BY rowid ASC",
                ("t_slot_rev",),
            ).fetchall()
        ]
        assert actions == ["slot_create", "slot_update", "slot_invalidate"]

        erased = await repo2.cascade_erase_subject(ctx, "personal:alice", "alice")
        assert erased["slots"] == 2
        assert erased["revisions"] == 3
        remaining_slots = repo2._conn.execute(
            "SELECT COUNT(*) FROM memory_slots WHERE tenant_id = ?",
            ("t_slot_rev",),
        ).fetchone()[0]
        remaining_revs = repo2._conn.execute(
            "SELECT COUNT(*) FROM memory_revisions WHERE tenant_id = ?",
            ("t_slot_rev",),
        ).fetchone()[0]
        assert remaining_slots == 0
        assert remaining_revs == 0
    finally:
        await repo2.close()
