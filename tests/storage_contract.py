"""Shared behavioral contract suite for both SqliteRepository and PostgresRepository."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractStatus,
    FactType,
    MemoryItem,
    MemorySource,
    MemoryStatus,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)
from memohub.storage.base import StorageRepository
from tests.conftest import deterministic_embed


async def assert_bitemporal_and_hybrid_search(repo: StorageRepository, dim: int) -> None:
    t1 = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 2, 10, 10, 0, tzinfo=UTC)
    t_mid = datetime(2026, 1, 20, 10, 0, tzinfo=UTC)

    ctx = RequestContext(tenant_id="tenant_a", user_id="alice", agent_id="claude", roles=["owner"])
    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="personal:alice", tenant_id="tenant_a", kind=SpaceKind.PERSONAL, owner_id="alice"
        ),
    )

    src1 = MemorySource(
        id="src_addr_1",
        tenant_id="tenant_a",
        space_id="personal:alice",
        subject_id="alice",
        content="我住在北京市海淀区中关村",
        content_hash=hashlib.md5("我住在北京市海淀区中关村".encode()).hexdigest(),
        occurred_at=t1,
        operation_id="op_1",
    )
    saved1, created1 = await repo.save_source(ctx, src1)
    assert created1 is True
    _, created_dup = await repo.save_source(ctx, src1.model_copy(update={"id": "src_addr_dup"}))
    assert created_dup is False

    old_item = MemoryItem(
        id="mem_addr_old",
        tenant_id="tenant_a",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/preferences/addr_old.md",
        fact_type=FactType.PREFERENCE,
        text="用户收货地址在北京市海淀区中关村",
        summary_l0="北京海淀地址",
        content_hash="h_old",
        valid_from=t1,
        recorded_at=t1,
        mentioned_at=t1,
        source_ids=[saved1.id],
    )
    await repo.upsert_memory(ctx, old_item, deterministic_embed(old_item.text, dim))

    # Invalidate old address at t2 and add new address at t2
    ok = await repo.invalidate_memory(ctx, old_item.id, valid_to=t2, reason="address_updated")
    assert ok is True

    new_item = MemoryItem(
        id="mem_addr_new",
        tenant_id="tenant_a",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/preferences/addr_new.md",
        fact_type=FactType.PREFERENCE,
        text="用户收货地址已搬到上海市浦东新区张江",
        summary_l0="上海浦东地址",
        content_hash="h_new",
        valid_from=t2,
        recorded_at=t2,
        mentioned_at=t2,
        source_ids=[saved1.id],
    )
    await repo.upsert_memory(ctx, new_item, deterministic_embed(new_item.text, dim))

    # Default search returns ONLY active current address
    current_hits = await repo.hybrid_search(
        ctx=ctx,
        space_id="personal:alice",
        query="收货地址",
        query_embedding=deterministic_embed("收货地址", dim),
        as_of=None,
        top_k=5,
    )
    assert [m.id for m in current_hits] == ["mem_addr_new"]

    # Historical as_of replay returns ONLY old address valid at t_mid
    past_hits = await repo.hybrid_search(
        ctx=ctx,
        space_id="personal:alice",
        query="收货地址",
        query_embedding=deterministic_embed("收货地址", dim),
        as_of=t_mid,
        top_k=5,
    )
    assert [m.id for m in past_hits] == ["mem_addr_old"]
    assert past_hits[0].status == MemoryStatus.INVALIDATED

    # Provenance & revision trail exist
    prov = await repo.get_provenance(ctx, "mem_addr_old")
    assert [s.id for s in prov] == ["src_addr_1"]
    revs = await repo.get_revisions(ctx, "mem_addr_old")
    assert [r.action for r in revs] == ["created", "invalidated"]


async def assert_zero_acl_and_cross_tenant_leakage(repo: StorageRepository, dim: int) -> None:
    alice = RequestContext(
        tenant_id="tenant_a", user_id="alice", agent_id="agent_1", roles=["member"]
    )
    bob = RequestContext(tenant_id="tenant_a", user_id="bob", agent_id="agent_2", roles=["member"])
    admin_a = RequestContext(
        tenant_id="tenant_a", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    eve_other_tenant = RequestContext(
        tenant_id="tenant_b", user_id="alice", agent_id="agent_1", roles=["admin"]
    )

    await repo.ensure_space(
        admin_a,
        SpaceRecord(id="team:eng", tenant_id="tenant_a", kind=SpaceKind.TEAM, owner_id="boss"),
    )
    await repo.grant_acl(
        admin_a,
        AclEntry(
            id="acl_bob_team",
            tenant_id="tenant_a",
            space_id="team:eng",
            resource_uri_prefix="mem://team/eng/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin_a,
        AclEntry(
            id="acl_alice_restricted",
            tenant_id="tenant_a",
            space_id="team:eng",
            resource_uri_prefix="mem://team/eng/incidents/",
            principal_id="alice",
            permission=AclPermission.READ,
        ),
    )

    items = [
        MemoryItem(
            id="m_private",
            tenant_id="tenant_a",
            space_id="team:eng",
            user_id="alice",
            agent_id="agent_1",
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/eng/private/1.md",
            text="机密约定：私有绩效草稿",
            content_hash="c1",
        ),
        MemoryItem(
            id="m_team",
            tenant_id="tenant_a",
            space_id="team:eng",
            user_id="alice",
            agent_id="agent_1",
            visibility=Visibility.TEAM,
            uri_path="mem://team/eng/conventions/1.md",
            text="机密约定：团队统一使用 uv 和 ruff",
            content_hash="c2",
        ),
        MemoryItem(
            id="m_restricted",
            tenant_id="tenant_a",
            space_id="team:eng",
            user_id="boss",
            agent_id="agent_admin",
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/eng/incidents/p0.md",
            text="机密约定：P0 故障核心复盘",
            content_hash="c3",
        ),
        MemoryItem(
            id="m_agent",
            tenant_id="tenant_a",
            space_id="team:eng",
            user_id="alice",
            agent_id="agent_1",
            visibility=Visibility.AGENT,
            uri_path="mem://team/eng/agent/scratch.md",
            text="机密约定：agent_1 专属草稿状态",
            content_hash="c4",
        ),
    ]
    for it in items:
        await repo.upsert_memory(alice, it, deterministic_embed(it.text, dim))

    q_vec = deterministic_embed("机密约定", dim)

    # 1. Cross-tenant admin sees ZERO items
    eve_hits = await repo.hybrid_search(eve_other_tenant, "team:eng", "机密约定", q_vec, top_k=10)
    assert eve_hits == []

    # 2. Alice has restricted grant on incidents/ in team:eng -> sees all 4 tiers
    alice_eng_hits = await repo.hybrid_search(alice, "team:eng", "机密约定", q_vec, top_k=10)
    assert {m.id for m in alice_eng_hits} == {"m_private", "m_team", "m_restricted", "m_agent"}

    # 3. In team:sec, Bob only has grant on conventions/ (NOT incidents/) and Alice has NO grants
    await repo.ensure_space(
        admin_a,
        SpaceRecord(id="team:sec", tenant_id="tenant_a", kind=SpaceKind.TEAM, owner_id="boss"),
    )
    await repo.grant_acl(
        admin_a,
        AclEntry(
            id="acl_bob_sec_conv",
            tenant_id="tenant_a",
            space_id="team:sec",
            resource_uri_prefix="mem://team/sec/conventions/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    for it in items:
        sec_item = it.model_copy(
            update={
                "id": f"sec_{it.id}",
                "space_id": "team:sec",
                "uri_path": it.uri_path.replace("team/eng", "team/sec"),
            }
        )
        await repo.upsert_memory(alice, sec_item, deterministic_embed(sec_item.text, dim))

    # Bob sees ONLY team item (no Alice private, no restricted incidents/, no agent_1 item)
    bob_hits = await repo.hybrid_search(bob, "team:sec", "机密约定", q_vec, top_k=10)
    assert {m.id for m in bob_hits} == {"sec_m_team"}

    # Admin sees team + restricted, NEVER Alice's private and NEVER agent_1's agent item!
    admin_hits = await repo.hybrid_search(admin_a, "team:sec", "机密约定", q_vec, top_k=10)
    assert {m.id for m in admin_hits} == {"sec_m_team", "sec_m_restricted"}

    # Alice (agent_1) sees her own private + agent_1 (no team/restricted grant in team:sec)
    alice_hits = await repo.hybrid_search(alice, "team:sec", "机密约定", q_vec, top_k=10)
    assert {m.id for m in alice_hits} == {"sec_m_private", "sec_m_agent"}

    # Alice on a DIFFERENT agent (agent_other) cannot read agent_1's agent memory
    alice_other_agent = alice.model_copy(update={"agent_id": "agent_other"})
    alice_other_hits = await repo.hybrid_search(
        alice_other_agent, "team:sec", "机密约定", q_vec, top_k=10
    )
    assert {m.id for m in alice_other_hits} == {"sec_m_private"}

    # Read-only grantee (bob on team:eng) CANNOT mutate team/restricted items
    now = datetime.now(UTC)
    assert await repo.invalidate_memory(bob, "m_team", now, "unauthorized") is False
    assert await repo.invalidate_memory(bob, "m_restricted", now, "unauthorized") is False
    assert await repo.reinforce_memory(bob, "m_team", ["src_tamper"]) is None
    assert await repo.reinforce_memory(bob, "m_restricted", ["src_tamper"]) is None
    with pytest.raises(PermissionError):
        await repo.upsert_memory(
            bob,
            items[1].model_copy(update={"text": "tampered team"}),
            deterministic_embed("tampered team", dim),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_memory(
            bob,
            items[2].model_copy(update={"text": "tampered restricted"}),
            deterministic_embed("tampered restricted", dim),
        )

    # Explicit WRITE grantee (dave) CAN reinforce and invalidate writable restricted/team items
    dave = RequestContext(
        tenant_id="tenant_a", user_id="dave", agent_id="agent_d", roles=["member"]
    )
    await repo.grant_acl(
        admin_a,
        AclEntry(
            id="acl_dave_write",
            tenant_id="tenant_a",
            space_id="team:eng",
            resource_uri_prefix="mem://team/eng/writable/",
            principal_id="dave",
            permission=AclPermission.WRITE,
        ),
    )
    writable_item = MemoryItem(
        id="m_writable_restricted",
        tenant_id="tenant_a",
        space_id="team:eng",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/eng/writable/doc.md",
        text="机密约定：可写受限文档",
        content_hash="cw1",
    )
    await repo.upsert_memory(admin_a, writable_item, deterministic_embed(writable_item.text, dim))
    reinforced_w = await repo.reinforce_memory(dave, writable_item.id, ["src_w1"])
    assert reinforced_w is not None and reinforced_w.proof_count == 2
    assert await repo.invalidate_memory(dave, writable_item.id, now, "dave_cleanup") is True


async def assert_zero_cascade_erasure_residue(repo: StorageRepository, dim: int) -> None:
    ctx = RequestContext(
        tenant_id="tenant_erase", user_id="charlie", agent_id="claude", roles=["owner"]
    )
    non_admin_other = RequestContext(
        tenant_id="tenant_erase", user_id="mallory", agent_id="claude", roles=["member"]
    )
    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="personal:charlie",
            tenant_id="tenant_erase",
            kind=SpaceKind.PERSONAL,
            owner_id="charlie",
        ),
    )
    src = MemorySource(
        id="src_c1",
        tenant_id="tenant_erase",
        space_id="personal:charlie",
        subject_id="charlie",
        content="Charlie 喜欢深色主题与机械键盘",
        content_hash="hc1",
        operation_id="op_c1",
    )
    await repo.save_source(ctx, src)
    item = MemoryItem(
        id="mem_c1",
        tenant_id="tenant_erase",
        space_id="personal:charlie",
        user_id="charlie",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/charlie/memories/preferences/1.md",
        text="Charlie 喜欢深色主题与机械键盘",
        content_hash="hitem_c1",
        source_ids=["src_c1"],
    )
    await repo.upsert_memory(ctx, item, deterministic_embed(item.text, dim))
    await repo.save_profile(
        ctx,
        UserProfile(
            tenant_id="tenant_erase",
            space_id="personal:charlie",
            subject_id="charlie",
            static_facts=["喜欢深色主题"],
            dynamic_context=["搭建 MemoHub"],
        ),
    )

    # Non-admin caller in same tenant CANNOT erase another subject's data
    with pytest.raises(PermissionError):
        await repo.cascade_erase_subject(non_admin_other, "personal:charlie", "charlie")
    assert await repo.get_profile(ctx, "personal:charlie", "charlie") is not None

    counts = await repo.cascade_erase_subject(ctx, "personal:charlie", "charlie")
    assert counts["items"] == 1
    assert counts["sources"] == 1
    assert counts["profiles"] == 1

    # Residue MUST be strictly 0 across search, URI listing, profile, provenance, and queue
    assert (
        await repo.hybrid_search(
            ctx,
            "personal:charlie",
            "深色主题",
            deterministic_embed("深色主题", dim),
            as_of=datetime.now(UTC) + timedelta(minutes=1),
        )
        == []
    )
    assert await repo.list_by_uri(ctx, "personal:charlie", "mem://personal/charlie/") == []
    assert await repo.get_profile(ctx, "personal:charlie", "charlie") is None
    assert await repo.get_provenance(ctx, "mem_c1") == []
    assert await repo.claim_pending_sources("tenant_erase", "personal:charlie", "charlie") == []
    assert await repo.mark_sources_status([], ExtractStatus.DONE) is None


async def run_storage_contract_suite(repo: StorageRepository, dim: int) -> None:
    await assert_bitemporal_and_hybrid_search(repo, dim)
    await assert_zero_acl_and_cross_tenant_leakage(repo, dim)
    await assert_zero_cascade_erasure_residue(repo, dim)
