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


def test_slot_service_has_zero_storage_or_sql_imports() -> None:
    import ast

    src_path = _REPO_ROOT / "src" / "memohub" / "core" / "slot_service.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_prefixes = ("memohub.storage", "sqlite3", "psycopg")
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        assert not mod.startswith(forbidden_prefixes), f"Forbidden storage/driver import: {mod}"


def test_validate_slot_key_accepts_and_rejects() -> None:
    from memohub.core.slot_service import validate_slot_key
    from memohub.exceptions import InvalidInputError

    for valid_key in (
        "account.tier",
        "order.ORD-42.status",
        "ci.memohub_repo.last_status",
        "a",
        "a" * 128,
    ):
        assert validate_slot_key(valid_key) == valid_key

    for invalid_key in (
        "",
        "   ",
        "../secret",
        "a/b",
        "a\\b",
        "a..b",
        "con",
        "CON.txt",
        "lpt1",
        "a\x00b",
        "a" * 129,
        ".hidden",
        "_internal",
        "-flag",
        "account.",
        "a\n",
        "a b",
    ):
        with pytest.raises(InvalidInputError):
            validate_slot_key(invalid_key)


def test_infer_and_validate_slot_value_strict_types_and_schema() -> None:
    from memohub.core.slot_service import infer_slot_value_type, validate_slot_value
    from memohub.exceptions import InvalidInputError

    assert infer_slot_value_type(True) == SlotValueType.BOOLEAN
    assert infer_slot_value_type(False) == SlotValueType.BOOLEAN
    assert infer_slot_value_type(1) == SlotValueType.INTEGER
    assert infer_slot_value_type(1.5) == SlotValueType.NUMBER
    assert infer_slot_value_type("x") == SlotValueType.STRING
    assert infer_slot_value_type({}) == SlotValueType.OBJECT
    assert infer_slot_value_type([]) == SlotValueType.ARRAY

    for invalid_raw in (None, float("nan"), float("inf"), float("-inf"), {1, 2}):
        with pytest.raises(InvalidInputError):
            infer_slot_value_type(invalid_raw)

    # bool is strictly excluded from INTEGER and NUMBER
    with pytest.raises(InvalidInputError):
        validate_slot_value(True, SlotValueType.INTEGER)
    with pytest.raises(InvalidInputError):
        validate_slot_value(False, SlotValueType.NUMBER)

    # NUMBER accepts both int and finite float, rejects nan/inf
    validate_slot_value(42, SlotValueType.NUMBER)
    validate_slot_value(3.14, SlotValueType.NUMBER)
    with pytest.raises(InvalidInputError):
        validate_slot_value(float("nan"), SlotValueType.NUMBER)
    with pytest.raises(InvalidInputError):
        validate_slot_value(float("inf"), SlotValueType.NUMBER)

    # schema_spec value_type mismatch rejected
    with pytest.raises(InvalidInputError):
        validate_slot_value(
            "enterprise",
            SlotValueType.STRING,
            SlotSchemaSpec(value_type=SlotValueType.INTEGER),
        )

    # allowed_values membership is type-strict (True must NOT match [1], nor 1 match [True])
    enum_schema = SlotSchemaSpec(value_type=SlotValueType.STRING, allowed_values=["free", "pro"])
    validate_slot_value("pro", SlotValueType.STRING, enum_schema)
    with pytest.raises(InvalidInputError):
        validate_slot_value("enterprise", SlotValueType.STRING, enum_schema)

    with pytest.raises(InvalidInputError):
        validate_slot_value(
            True,
            SlotValueType.BOOLEAN,
            SlotSchemaSpec(value_type=SlotValueType.BOOLEAN, allowed_values=[1]),
        )
    with pytest.raises(InvalidInputError):
        validate_slot_value(
            1,
            SlotValueType.INTEGER,
            SlotSchemaSpec(value_type=SlotValueType.INTEGER, allowed_values=[True]),
        )
    with pytest.raises(InvalidInputError):
        validate_slot_value(
            {"flag": True},
            SlotValueType.OBJECT,
            SlotSchemaSpec(value_type=SlotValueType.OBJECT, allowed_values=[{"flag": 1}]),
        )

    # OBJECT required_keys enforcement and finite JSON checking
    obj_schema = SlotSchemaSpec(
        value_type=SlotValueType.OBJECT,
        required_keys=["plan", "seats"],
    )
    validate_slot_value(
        {"plan": "pro", "seats": 5, "extra": True},
        SlotValueType.OBJECT,
        obj_schema,
    )
    with pytest.raises(InvalidInputError):
        validate_slot_value({"plan": "pro"}, SlotValueType.OBJECT, obj_schema)
    with pytest.raises(InvalidInputError):
        validate_slot_value({"plan": float("nan"), "seats": 1}, SlotValueType.OBJECT, obj_schema)
    with pytest.raises(InvalidInputError):
        validate_slot_value(
            {"plan": "pro", "seats": 1, "nested": {1: "bad"}},
            SlotValueType.OBJECT,
            obj_schema,
        )

    # Cycle detection & nested tuple traversal & non-cyclic DAG acceptance
    cyclic_dict: dict[str, object] = {}
    cyclic_dict["self"] = cyclic_dict
    with pytest.raises(InvalidInputError):
        infer_slot_value_type(cyclic_dict)
    with pytest.raises(InvalidInputError):
        validate_slot_value(cyclic_dict, SlotValueType.OBJECT)

    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(InvalidInputError):
        infer_slot_value_type(cyclic_list)

    with pytest.raises(InvalidInputError):
        infer_slot_value_type({"a": ({1: "bad"},)})
    with pytest.raises(InvalidInputError):
        validate_slot_value({"a": ({1: "bad"},)}, SlotValueType.OBJECT)

    shared_obj = {"k": "v"}
    validate_slot_value({"first": shared_obj, "second": shared_obj}, SlotValueType.OBJECT)


def test_hmac_verify_webhook_signature() -> None:
    import hashlib
    import hmac

    from memohub.core.slot_service import verify_webhook_signature

    body = b'{"order_id":"ORD-42","status":"paid"}'
    secret = "super-secret-signing-key"
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    verify_webhook_signature(body, f"sha256={digest}", secret)
    verify_webhook_signature(body, f"SHA256={digest.upper()}", secret)

    # Empty / whitespace secret is a no-op
    verify_webhook_signature(body, None, "")
    verify_webhook_signature(body, "invalid-header", "   ")

    for bad_sig in (
        None,
        "",
        "sha1=" + digest,
        "sha256=deadbeef",
        digest,
        "sha256=" + ("é" * 64),
        "sha256=" + ("z" * 64),
        "sha256=" + ("a" * 63),
        "sha256=" + ("a" * 65),
    ):
        with pytest.raises(SignatureVerificationError):
            verify_webhook_signature(body, bad_sig, secret)

    with pytest.raises(SignatureVerificationError):
        verify_webhook_signature(
            b'{"order_id":"ORD-42","status":"tampered"}',
            f"sha256={digest}",
            secret,
        )


def test_business_event_adapters_order_ticket_github_ci_and_generic() -> None:
    from pydantic import ValidationError

    from memohub.core.slot_service import NormalizedEventResult, adapt_business_event
    from memohub.exceptions import InvalidInputError

    # NormalizedEventResult enforces matching lengths
    with pytest.raises(ValidationError):
        NormalizedEventResult(
            subject_id="alice",
            summary_text="bad",
            slot_updates=[SlotUpsertRequest(value="paid")],
            slot_keys=["order.1.status", "account.tier"],
            uri_subpath="events/orders",
        )

    # 1. ORDER adapter: subject fallback order & optional tier/amount/currency
    order_req = BusinessEventRequest(
        adapter=BusinessEventKind.ORDER,
        external_event_id="evt-ord-1",
        visibility=Visibility.TEAM,
        payload={
            "order_id": "ORD-42",
            "status": "paid",
            "customer_id": "cust_42",
            "tier": "enterprise",
            "amount": 199.0,
            "currency": "USD",
        },
    )
    order_res = adapt_business_event(order_req, default_subject_id="fallback_user")
    assert order_res.subject_id == "cust_42"
    assert order_res.uri_subpath == "events/orders"
    assert order_res.slot_keys == ["order.ORD-42.status", "account.tier"]
    assert len(order_res.slot_updates) == 2
    assert order_res.slot_updates[0].value == "paid"
    assert order_res.slot_updates[0].value_type == SlotValueType.STRING
    assert order_res.slot_updates[0].visibility == Visibility.TEAM
    assert order_res.slot_updates[1].value == "enterprise"
    assert "ORD-42" in order_res.summary_text
    assert "paid" in order_res.summary_text
    assert "199.0" in order_res.summary_text
    assert "USD" in order_res.summary_text

    # ORDER req.subject_id overrides customer_id; omits account.tier if tier absent
    order_override = BusinessEventRequest(
        adapter=BusinessEventKind.ORDER,
        external_event_id="evt-ord-2",
        subject_id="explicit_subj",
        payload={"order_id": "ORD-99", "status": "refunded", "customer_id": "cust_42"},
    )
    order_override_res = adapt_business_event(order_override, default_subject_id="fallback_user")
    assert order_override_res.subject_id == "explicit_subj"
    assert order_override_res.slot_keys == ["order.ORD-99.status"]

    # ORDER falls back to default_subject_id if neither req.subject_id nor customer_id set
    order_default = BusinessEventRequest(
        adapter=BusinessEventKind.ORDER,
        external_event_id="evt-ord-3",
        payload={"order_id": "ORD-100", "status": "created"},
    )
    assert (
        adapt_business_event(order_default, default_subject_id="default_subj").subject_id
        == "default_subj"
    )

    for bad_order_payload in (
        {"status": "paid"},
        {"order_id": "ORD-42"},
        {"order_id": "../bad", "status": "paid"},
        {"order_id": 123, "status": "paid"},
        {"order_id": {}, "status": "paid"},
        {"order_id": "ORD-42", "status": True},
    ):
        with pytest.raises(InvalidInputError):
            adapt_business_event(
                BusinessEventRequest(
                    adapter=BusinessEventKind.ORDER,
                    external_event_id="evt-ord-bad",
                    payload=bad_order_payload,
                ),
                default_subject_id="alice",
            )

    order_empty_amount = adapt_business_event(
        BusinessEventRequest(
            adapter=BusinessEventKind.ORDER,
            external_event_id="evt-ord-empty-amt",
            subject_id="alice",
            payload={
                "order_id": "ORD-101",
                "status": "pending",
                "amount": "",
                "currency": "USD",
                "customer_id": 12345,
            },
        ),
        default_subject_id="fallback",
    )
    assert "amount=" not in order_empty_amount.summary_text
    assert "customer=" not in order_empty_amount.summary_text

    # 2. TICKET adapter
    ticket_req = BusinessEventRequest(
        adapter=BusinessEventKind.TICKET,
        external_event_id="evt-tkt-1",
        payload={
            "ticket_id": "TKT-7",
            "status": "escalated",
            "priority": "p0",
            "requester_id": "alice",
            "assignee": "oncall_bob",
            "title": "Checkout outage",
        },
    )
    ticket_res = adapt_business_event(ticket_req, default_subject_id="default_subj")
    assert ticket_res.subject_id == "alice"
    assert ticket_res.uri_subpath == "events/tickets"
    assert ticket_res.slot_keys == ["ticket.TKT-7.status", "ticket.TKT-7.priority"]
    assert [u.value for u in ticket_res.slot_updates] == ["escalated", "p0"]
    assert "TKT-7" in ticket_res.summary_text
    assert "escalated" in ticket_res.summary_text
    assert "Checkout outage" in ticket_res.summary_text

    for bad_ticket_payload in (
        {"status": "open"},
        {"ticket_id": "TKT-7"},
        {"ticket_id": "../bad", "status": "open"},
    ):
        with pytest.raises(InvalidInputError):
            adapt_business_event(
                BusinessEventRequest(
                    adapter=BusinessEventKind.TICKET,
                    external_event_id="evt-tkt-bad",
                    payload=bad_ticket_payload,
                ),
                default_subject_id="alice",
            )

    # 3. GITHUB_CI adapter
    ci_req = BusinessEventRequest(
        adapter=BusinessEventKind.GITHUB_CI,
        external_event_id="evt-ci-1",
        payload={
            "repository": "MemoHub-Org/memohub-repo",
            "conclusion": "success",
            "branch": "main",
            "commit_sha": "abc123def",
            "workflow": "CI",
            "run_id": 9001,
        },
    )
    ci_res = adapt_business_event(ci_req, default_subject_id="ci_bot")
    assert ci_res.subject_id == "ci_bot"
    assert ci_res.uri_subpath == "events/ci"
    assert ci_res.slot_keys == [
        "ci.memohub-org_memohub-repo.last_status",
        "ci.memohub-org_memohub-repo.last_sha",
    ]
    assert [u.value for u in ci_res.slot_updates] == ["success", "abc123def"]
    assert "CI" in ci_res.summary_text
    assert "success" in ci_res.summary_text

    # GITHUB_CI fallback fields: repo + status + ref without commit_sha
    ci_min_req = BusinessEventRequest(
        adapter=BusinessEventKind.GITHUB_CI,
        external_event_id="evt-ci-2",
        payload={"repo": "acme/core", "status": "in_progress", "ref": "refs/heads/feat"},
    )
    ci_min_res = adapt_business_event(ci_min_req, default_subject_id="ci_bot")
    assert ci_min_res.slot_keys == ["ci.acme_core.last_status"]
    assert ci_min_res.slot_updates[0].value == "in_progress"

    ci_dict_req = BusinessEventRequest(
        adapter=BusinessEventKind.GITHUB_CI,
        external_event_id="evt-ci-3",
        payload={"repository": {"full_name": "Org/My-Repo"}, "conclusion": "failure"},
    )
    ci_dict_res = adapt_business_event(ci_dict_req, default_subject_id="ci_bot")
    assert ci_dict_res.slot_keys == ["ci.org_my-repo.last_status"]

    with pytest.raises(InvalidInputError):
        adapt_business_event(
            BusinessEventRequest(
                adapter=BusinessEventKind.GITHUB_CI,
                external_event_id="evt-ci-bad",
                payload={"repository": "../secret", "conclusion": "failure"},
            ),
            default_subject_id="ci_bot",
        )

    # 4. GENERIC adapter
    gen_req = BusinessEventRequest(
        adapter=BusinessEventKind.GENERIC,
        external_event_id="evt-gen-1",
        payload={
            "slot_updates": {"feature.beta": True, "quota.limit": 500},
            "summary": "Enabled beta flag",
            "uri_subpath": "events/custom",
        },
    )
    gen_res = adapt_business_event(gen_req, default_subject_id="alice")
    assert gen_res.subject_id == "alice"
    assert gen_res.uri_subpath == "events/custom"
    assert gen_res.summary_text == "Enabled beta flag"
    assert gen_res.slot_keys == ["feature.beta", "quota.limit"]
    assert gen_res.slot_updates[0].value_type == SlotValueType.BOOLEAN
    assert gen_res.slot_updates[1].value_type == SlotValueType.INTEGER

    gen_default_res = adapt_business_event(
        BusinessEventRequest(
            adapter=BusinessEventKind.GENERIC,
            external_event_id="evt-gen-default",
            payload={"slot_updates": {"account.tier": "pro"}},
        ),
        default_subject_id="alice",
    )
    assert gen_default_res.uri_subpath == "events/generic"
    assert "account.tier" in gen_default_res.summary_text

    for bad_gen in (
        {"slot_updates": {}},
        {"slot_updates": ["not-a-dict"]},
        {"slot_updates": {"../bad": "x"}},
        {"slot_updates": {"feature.beta": True}, "uri_subpath": "../escape"},
        {"slot_updates": {"feature.beta": True}, "uri_subpath": "events/a..b"},
        {"slot_updates": {"feature.beta": True}, "uri_subpath": "events/foo."},
        {"slot_updates": {"metric.x": float("nan")}},
        {"slot_updates": {123: "val"}},
    ):
        with pytest.raises(InvalidInputError):
            adapt_business_event(
                BusinessEventRequest(
                    adapter=BusinessEventKind.GENERIC,
                    external_event_id="evt-gen-bad",
                    payload=bad_gen,
                ),
                default_subject_id="alice",
            )

    # Invalid subject_id rejection across adapters
    for bad_subj in ("alice/bob", "alice\\bob", "alice..bob", "alice\x00bob", "   "):
        with pytest.raises(InvalidInputError):
            adapt_business_event(
                BusinessEventRequest(
                    adapter=BusinessEventKind.ORDER,
                    external_event_id="evt-bad-subj",
                    subject_id=bad_subj,
                    payload={"order_id": "ORD-1", "status": "paid"},
                ),
                default_subject_id="alice",
            )
