"""Tests for MemoHub v0.2 M2: review_queue approval, slot proposals, and retraction."""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_v02_m2_review_models_policy_helpers_and_dual_003_migrations() -> None:
    """Task 1: Review models, ExtractionResult.slot_proposals, 003 dual DDL, and repo ABC."""
    from memohub.models import (
        ExtractionResult,
        ReviewDecisionRequest,
        ReviewItem,
        ReviewKind,
        ReviewListResponse,
        ReviewPolicy,
        ReviewStatus,
        ReviewSubmitRequest,
        SlotProposal,
        SpaceConfigUpdateRequest,
        Visibility,
    )
    from memohub.storage.base import (
        StorageRepository,
        can_approve_review_item,
        effective_review_policy,
        eval_review_approver_access,
        requires_review,
    )
    from memohub.storage.postgres_repo import render_postgres_migration_sql

    assert {p.value for p in ReviewPolicy} == {
        "none",
        "restricted_only",
        "team_and_restricted",
        "all",
    }
    assert {k.value for k in ReviewKind} == {"memory_item", "slot_update"}
    assert {s.value for s in ReviewStatus} == {
        "pending",
        "approved",
        "rejected",
        "cancelled",
        "retracted",
    }

    prop = SlotProposal(slot_index=1, proposed_value="free", reason="downgraded", confidence=0.9)
    ext = ExtractionResult(slot_proposals=[prop])
    assert len(ext.slot_proposals) == 1
    assert ext.slot_proposals[0].slot_index == 1

    cfg_req = SpaceConfigUpdateRequest(
        review_policy=ReviewPolicy.TEAM_AND_RESTRICTED,
        review_require_self_approval=True,
    )
    assert cfg_req.review_policy == ReviewPolicy.TEAM_AND_RESTRICTED
    assert cfg_req.review_require_self_approval is True

    rev = ReviewItem(
        id="revq_001",
        tenant_id="t1",
        space_id="team:eng",
        subject_id="alice",
        kind=ReviewKind.SLOT_UPDATE,
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/slots/account.tier.md",
        target_key="account.tier",
        expected_version=1,
        payload={"proposed_value": "free"},
        submitted_by="alice",
    )
    assert rev.status == ReviewStatus.PENDING
    assert ReviewListResponse(reviews=[rev]).reviews[0].id == "revq_001"
    assert ReviewSubmitRequest(kind=ReviewKind.MEMORY_ITEM, payload={"text": "x"}).kind == (
        ReviewKind.MEMORY_ITEM
    )
    assert ReviewDecisionRequest(reason="ok").reason == "ok"

    # Policy defaults and privacy red lines
    assert effective_review_policy(None, "personal:alice") == ReviewPolicy.NONE
    assert effective_review_policy(None, "team:eng") == ReviewPolicy.RESTRICTED_ONLY
    # Private regular memory NEVER requires team review even under policy=ALL
    assert (
        requires_review(
            ReviewPolicy.ALL,
            Visibility.PRIVATE,
            is_slot_conflict=False,
            actor_is_approver=False,
        )
        is False
    )
    # Slot conflict ALWAYS requires review even for approver or policy=NONE
    assert (
        requires_review(
            ReviewPolicy.NONE,
            Visibility.PRIVATE,
            is_slot_conflict=True,
            actor_is_approver=True,
        )
        is True
    )
    # Approver default pass-through vs strict self-approval toggle
    assert (
        requires_review(
            ReviewPolicy.RESTRICTED_ONLY,
            Visibility.RESTRICTED,
            is_slot_conflict=False,
            actor_is_approver=True,
            require_self_approval=False,
        )
        is False
    )
    assert (
        requires_review(
            ReviewPolicy.RESTRICTED_ONLY,
            Visibility.RESTRICTED,
            is_slot_conflict=False,
            actor_is_approver=True,
            require_self_approval=True,
        )
        is True
    )
    assert (
        requires_review(
            ReviewPolicy.RESTRICTED_ONLY,
            Visibility.RESTRICTED,
            is_slot_conflict=False,
            actor_is_approver=False,
        )
        is True
    )

    from memohub.models import RequestContext

    admin_ctx = RequestContext(tenant_id="t1", user_id="admin", roles=["admin"])
    alice_ctx = RequestContext(tenant_id="t1", user_id="alice", roles=["member"])
    # Admin CANNOT approve Alice's private slot proposal
    assert can_approve_review_item(admin_ctx, Visibility.PRIVATE, "alice", True) is False
    assert can_approve_review_item(alice_ctx, Visibility.PRIVATE, "alice", False) is True
    assert can_approve_review_item(admin_ctx, Visibility.TEAM, "alice", True) is True
    assert eval_review_approver_access(admin_ctx, "team:eng", None) is True

    # Dual-DB 003 migrations exist and enforce PG FORCE RLS
    sqlite_003 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "003_v02_review_queue.sql"
    )
    pg_003 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "postgres"
        / "003_v02_review_queue.sql"
    )
    assert sqlite_003.is_file()
    assert pg_003.is_file()
    sqlite_ddl = sqlite_003.read_text(encoding="utf-8")
    pg_ddl = render_postgres_migration_sql(1024)
    for col in (
        "review_queue",
        "tenant_id",
        "space_id",
        "subject_id",
        "kind",
        "status",
        "visibility",
        "uri_path",
        "target_key",
        "expected_version",
        "payload_json",
        "snapshot_json",
        "submitted_by",
        "decided_by",
        "retracted_at",
    ):
        assert col in sqlite_ddl, col
        assert col in pg_ddl, col
    assert "ALTER TABLE review_queue ENABLE ROW LEVEL SECURITY" in pg_ddl
    assert "ALTER TABLE review_queue FORCE ROW LEVEL SECURITY" in pg_ddl
    assert "CREATE POLICY review_queue_tenant_isolation ON review_queue" in pg_ddl

    # StorageRepository ABC exposes all 6 new review/config methods (35 total)
    abstracts = StorageRepository.__abstractmethods__
    for method in (
        "update_space_config",
        "is_space_approver",
        "create_review",
        "get_review",
        "list_reviews",
        "decide_review",
    ):
        assert method in abstracts, method
    assert len(abstracts) == 35
    with pytest.raises(TypeError):
        StorageRepository()  # type: ignore[abstract]
