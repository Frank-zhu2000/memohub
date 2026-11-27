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
    RecallFilters,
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
    boss_admin = RequestContext(
        tenant_id="tenant_erase", user_id="boss", agent_id="claude", roles=["admin"]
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
    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="charlie_diary",
            tenant_id="tenant_erase",
            kind=SpaceKind.PERSONAL,
            owner_id="charlie",
        ),
    )
    await repo.ensure_space(
        boss_admin,
        SpaceRecord(
            id="team:erase_shared",
            tenant_id="tenant_erase",
            kind=SpaceKind.TEAM,
            owner_id="boss",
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

    # Custom-named SpaceKind.PERSONAL space ("charlie_diary")
    src_diary = MemorySource(
        id="src_c_diary",
        tenant_id="tenant_erase",
        space_id="charlie_diary",
        subject_id="charlie",
        content="Charlie 私人日记内容",
        content_hash="hc_diary",
        operation_id="op_c_diary",
    )
    await repo.save_source(ctx, src_diary)
    item_diary = MemoryItem(
        id="mem_c_diary",
        tenant_id="tenant_erase",
        space_id="charlie_diary",
        user_id="charlie",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://charlie_diary/notes/1.md",
        text="Charlie 私人日记内容",
        content_hash="hitem_c_diary",
        source_ids=["src_c_diary"],
    )
    await repo.upsert_memory(ctx, item_diary, deterministic_embed(item_diary.text, dim))
    await repo.save_profile(
        ctx,
        UserProfile(
            tenant_id="tenant_erase",
            space_id="charlie_diary",
            subject_id="charlie",
            static_facts=["私人日记静态画像"],
        ),
    )

    # Shared team space ("team:erase_shared")
    src_team = MemorySource(
        id="src_c_team",
        tenant_id="tenant_erase",
        space_id="team:erase_shared",
        subject_id="charlie",
        content="Charlie 团队协作共享记录",
        content_hash="hc_team",
        operation_id="op_c_team",
    )
    await repo.save_source(ctx, src_team)
    item_team = MemoryItem(
        id="mem_c_team",
        tenant_id="tenant_erase",
        space_id="team:erase_shared",
        user_id="charlie",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/erase_shared/charlie/1.md",
        text="Charlie 团队协作共享记录",
        content_hash="hitem_c_team",
        source_ids=["src_c_team"],
    )
    await repo.upsert_memory(ctx, item_team, deterministic_embed(item_team.text, dim))
    await repo.save_profile(
        ctx,
        UserProfile(
            tenant_id="tenant_erase",
            space_id="team:erase_shared",
            subject_id="charlie",
            static_facts=["团队角色：后端开发"],
        ),
    )

    # Non-admin caller in same tenant CANNOT erase another subject's data
    for bad_space in ("personal:charlie", "charlie_diary", "team:erase_shared", None):
        with pytest.raises(PermissionError):
            await repo.cascade_erase_subject(non_admin_other, bad_space, "charlie")

    # Tenant admin CANNOT target another user's personal:* or custom SpaceKind.PERSONAL space
    for personal_space in ("personal:charlie", "charlie_diary"):
        with pytest.raises(PermissionError):
            await repo.cascade_erase_subject(boss_admin, personal_space, "charlie")
    assert await repo.get_profile(ctx, "personal:charlie", "charlie") is not None
    assert await repo.get_profile(ctx, "charlie_diary", "charlie") is not None

    # Tenant admin global erasure (space_id=None) deletes ONLY shared spaces,
    # leaving personal:charlie AND custom charlie_diary items/sources/profiles 100% intact.
    admin_erased = await repo.cascade_erase_subject(boss_admin, None, "charlie")
    assert admin_erased["items"] == 1
    assert admin_erased["sources"] == 1
    assert admin_erased["profiles"] == 1
    assert await repo.list_by_uri(boss_admin, "team:erase_shared", "mem://") == []
    assert await repo.get_profile(boss_admin, "team:erase_shared", "charlie") is None
    assert await repo.claim_pending_sources("tenant_erase", "team:erase_shared", "charlie") == []
    assert len(await repo.list_by_uri(ctx, "personal:charlie", "mem://")) == 1
    assert len(await repo.list_by_uri(ctx, "charlie_diary", "mem://")) == 1
    assert await repo.get_profile(ctx, "personal:charlie", "charlie") is not None
    assert await repo.get_profile(ctx, "charlie_diary", "charlie") is not None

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

    # Clean up remaining charlie_diary so tenant_erase ends with 0 residue across all spaces
    diary_counts = await repo.cascade_erase_subject(ctx, None, "charlie")
    assert diary_counts["items"] == 1
    assert diary_counts["sources"] == 1
    assert diary_counts["profiles"] == 1
    assert await repo.mark_sources_status([], ExtractStatus.DONE) is None


async def assert_profile_acl_isolation(repo: StorageRepository, dim: int) -> None:
    del dim
    alice = RequestContext(
        tenant_id="tenant_prof", user_id="alice", agent_id="agent_1", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_prof", user_id="bob", agent_id="agent_2", roles=["member"]
    )
    dave = RequestContext(
        tenant_id="tenant_prof", user_id="dave", agent_id="agent_3", roles=["member"]
    )
    boss_admin = RequestContext(
        tenant_id="tenant_prof", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_other", user_id="alice", agent_id="agent_1", roles=["admin"]
    )

    # Personal space write authz & profile isolation (even before ensure_space)
    assert await repo.can_write_space(alice, "personal:alice") is True
    assert await repo.can_write_space(bob, "personal:alice") is False
    assert await repo.can_write_space(boss_admin, "personal:alice") is False

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice", tenant_id="tenant_prof", kind=SpaceKind.PERSONAL, owner_id="alice"
        ),
    )
    assert await repo.can_write_space(alice, "personal:alice") is True
    assert await repo.can_write_space(bob, "personal:alice") is False
    assert await repo.can_write_space(boss_admin, "personal:alice") is False

    alice_personal_prof = UserProfile(
        tenant_id="tenant_prof",
        space_id="personal:alice",
        subject_id="alice",
        static_facts=["常驻北京"],
        dynamic_context=["隐私日程"],
    )
    await repo.save_profile(alice, alice_personal_prof)

    # Authorized owner reads personal profile
    got_alice = await repo.get_profile(alice, "personal:alice", "alice")
    assert got_alice is not None and got_alice.static_facts == ["常驻北京"]

    # Unauthorized same-tenant member, tenant admin, and cross-tenant admin get None
    assert await repo.get_profile(bob, "personal:alice", "alice") is None
    assert await repo.get_profile(boss_admin, "personal:alice", "alice") is None
    assert await repo.get_profile(other_tenant_admin, "personal:alice", "alice") is None

    # Unauthorized callers CANNOT overwrite Alice's personal profile (even admin)
    for bad_actor in (bob, boss_admin, other_tenant_admin):
        with pytest.raises(PermissionError):
            await repo.save_profile(
                bad_actor,
                alice_personal_prof.model_copy(update={"static_facts": ["tampered"]}),
            )
    # Uncreated personal space write by another user is also rejected
    with pytest.raises(PermissionError):
        await repo.save_profile(
            boss_admin,
            UserProfile(
                tenant_id="tenant_prof",
                space_id="personal:alice_ghost",
                subject_id="alice_ghost",
                static_facts=["tampered"],
            ),
        )

    # Shared team space: ACL pushdown on profiles & can_write_space
    assert await repo.can_write_space(boss_admin, "team:prof_eng") is True
    await repo.ensure_space(
        boss_admin,
        SpaceRecord(
            id="team:prof_eng", tenant_id="tenant_prof", kind=SpaceKind.TEAM, owner_id="boss"
        ),
    )
    assert await repo.can_write_space(bob, "team:prof_eng") is False

    await repo.save_profile(
        alice,
        UserProfile(
            tenant_id="tenant_prof",
            space_id="team:prof_eng",
            subject_id="alice",
            static_facts=["后端工程师"],
        ),
    )
    # Bob has NO ACL yet -> cannot read or write Alice's team profile
    assert await repo.get_profile(bob, "team:prof_eng", "alice") is None
    with pytest.raises(PermissionError):
        await repo.save_profile(
            bob,
            UserProfile(
                tenant_id="tenant_prof",
                space_id="team:prof_eng",
                subject_id="alice",
                static_facts=["tampered"],
            ),
        )

    # Grant Bob READ -> can read, still cannot write or overwrite Alice's profile
    await repo.grant_acl(
        boss_admin,
        AclEntry(
            id="acl_prof_bob_read",
            tenant_id="tenant_prof",
            space_id="team:prof_eng",
            resource_uri_prefix="mem://team/prof_eng/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    assert await repo.can_write_space(bob, "team:prof_eng") is False
    got_bob = await repo.get_profile(bob, "team:prof_eng", "alice")
    assert got_bob is not None and got_bob.static_facts == ["后端工程师"]
    with pytest.raises(PermissionError):
        await repo.save_profile(
            bob,
            UserProfile(
                tenant_id="tenant_prof",
                space_id="team:prof_eng",
                subject_id="alice",
                static_facts=["tampered"],
            ),
        )

    # Grant Dave WRITE -> can write space, read & update shared profile; admin/owner also can
    await repo.grant_acl(
        boss_admin,
        AclEntry(
            id="acl_prof_dave_write",
            tenant_id="tenant_prof",
            space_id="team:prof_eng",
            resource_uri_prefix="mem://team/prof_eng/",
            principal_id="dave",
            permission=AclPermission.WRITE,
        ),
    )
    assert await repo.can_write_space(dave, "team:prof_eng") is True
    assert await repo.can_write_space(boss_admin, "team:prof_eng") is True
    await repo.save_profile(
        dave,
        UserProfile(
            tenant_id="tenant_prof",
            space_id="team:prof_eng",
            subject_id="alice",
            static_facts=["资深后端工程师"],
        ),
    )
    got_admin = await repo.get_profile(boss_admin, "team:prof_eng", "alice")
    assert got_admin is not None and got_admin.static_facts == ["资深后端工程师"]


async def assert_fts_partial_token_or_parity(repo: StorageRepository, dim: int) -> None:
    ctx = RequestContext(
        tenant_id="tenant_fts", user_id="alice", agent_id="claude", roles=["owner"]
    )
    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="personal:alice", tenant_id="tenant_fts", kind=SpaceKind.PERSONAL, owner_id="alice"
        ),
    )
    q_vec = [1.0] + [0.0] * (dim - 1)
    ortho_vec = [0.0, 1.0] + [0.0] * (dim - 2)

    target = MemoryItem(
        id="mem_fts_target",
        tenant_id="tenant_fts",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/notes/pg.md",
        text="PostgreSQL 支持 WAL 持久化",
        content_hash="h_fts_t",
    )
    distractor = MemoryItem(
        id="mem_fts_distractor",
        tenant_id="tenant_fts",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/notes/noise.md",
        text="完全无关的干扰向量文档",
        content_hash="h_fts_d",
    )
    await repo.upsert_memory(ctx, target, ortho_vec)
    await repo.upsert_memory(ctx, distractor, q_vec)

    # Query contains extra words ("请问", "为什么", "重要") absent from target.text:
    # OR semantics must match target via FTS and boost it above the distractor at top_k=1.
    hits = await repo.hybrid_search(
        ctx=ctx,
        space_id="personal:alice",
        query="请问 PostgreSQL 持久化 为什么 重要",
        query_embedding=q_vec,
        top_k=1,
    )
    assert [m.id for m in hits] == ["mem_fts_target"]


async def assert_recall_filters_sql_pushdown(repo: StorageRepository, dim: int) -> None:
    alice = RequestContext(
        tenant_id="tenant_flt", user_id="alice", agent_id="claude", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_flt", user_id="bob", agent_id="claude", roles=["member"]
    )
    boss = RequestContext(
        tenant_id="tenant_flt", user_id="boss", agent_id="claude", roles=["admin"]
    )
    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="team:filters", tenant_id="tenant_flt", kind=SpaceKind.TEAM, owner_id="alice"
        ),
    )
    await repo.grant_acl(
        alice,
        AclEntry(
            id="acl_flt_bob",
            tenant_id="tenant_flt",
            space_id="team:filters",
            resource_uri_prefix="mem://team/filters/shared/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )

    q_vec = [1.0] + [0.0] * (dim - 1)
    ortho_vec = [0.0, 1.0] + [0.0] * (dim - 2)

    # Seed 55 high-similarity WORLD distractors (exceeding vec_k=30 and candidate_limit=50)
    # so only SQL-pushed RecallFilters prevent starvation of target preference items.
    for i in range(55):
        distractor = MemoryItem(
            id=f"flt_world_{i}",
            tenant_id="tenant_flt",
            space_id="team:filters",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path=f"mem://team/filters/shared/world_{i}.md",
            fact_type=FactType.WORLD,
            text=f"过滤测试干扰事实 {i}",
            content_hash=f"hf_w_{i}",
            confidence=0.35,
        )
        await repo.upsert_memory(alice, distractor, q_vec)

    pref_private = MemoryItem(
        id="flt_pref_priv",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://team/filters/private/pref.md",
        fact_type=FactType.PREFERENCE,
        text="过滤测试：Alice 私有偏好使用 uv",
        content_hash="hf_pref",
        confidence=0.92,
    )
    proc_team = MemoryItem(
        id="flt_proc_team",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/filters/shared/proc.md",
        fact_type=FactType.PROCEDURE,
        text="过滤测试：团队发布流程规范",
        content_hash="hf_proc",
        confidence=0.75,
    )
    exp_team_low = MemoryItem(
        id="flt_exp_low",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/filters/shared/exp.md",
        fact_type=FactType.EXPERIENCE,
        text="过滤测试：低置信度历史经验",
        content_hash="hf_exp",
        confidence=0.50,
    )
    restricted_world = MemoryItem(
        id="flt_restricted",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="boss",
        agent_id="claude",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/filters/secret/incident.md",
        fact_type=FactType.WORLD,
        text="过滤测试：受限高置信事故结论",
        content_hash="hf_rest",
        confidence=0.95,
    )
    await repo.upsert_memory(alice, pref_private, ortho_vec)
    await repo.upsert_memory(alice, proc_team, q_vec)
    await repo.upsert_memory(alice, exp_team_low, q_vec)
    await repo.upsert_memory(boss, restricted_world, q_vec)

    # 1. fact_type filter pushed to SQL prevents starvation by 55 closer WORLD items
    pref_hits = await repo.hybrid_search(
        alice,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=1,
        filters=RecallFilters(fact_types=[FactType.PREFERENCE]),
    )
    assert [m.id for m in pref_hits] == ["flt_pref_priv"]

    # 2. Explicit empty filter lists short-circuit to []
    assert (
        await repo.hybrid_search(
            alice,
            "team:filters",
            "过滤测试",
            q_vec,
            top_k=10,
            filters=RecallFilters(fact_types=[]),
        )
        == []
    )
    assert (
        await repo.hybrid_search(
            alice,
            "team:filters",
            "过滤测试",
            q_vec,
            top_k=10,
            filters=RecallFilters(visibilities=[]),
        )
        == []
    )

    # 3. visibility filter NEVER bypasses 4-tier ACL (Bob cannot read Alice's PRIVATE or RESTRICTED)
    bob_priv_attempt = await repo.hybrid_search(
        bob,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=10,
        filters=RecallFilters(visibilities=[Visibility.PRIVATE]),
    )
    assert bob_priv_attempt == []

    bob_rest_attempt = await repo.hybrid_search(
        bob,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=10,
        filters=RecallFilters(visibilities=[Visibility.RESTRICTED]),
    )
    assert bob_rest_attempt == []

    # 4. Combined fact_types + visibilities + min_confidence (>= boundary)
    combo_hits = await repo.hybrid_search(
        bob,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=10,
        filters=RecallFilters(
            fact_types=[FactType.PROCEDURE, FactType.EXPERIENCE, FactType.PREFERENCE],
            visibilities=[Visibility.TEAM, Visibility.PRIVATE],
            min_confidence=0.75,
        ),
    )
    assert [m.id for m in combo_hits] == ["flt_proc_team"]

    # 5. user_id and agent_id SQL pushdown prevent starvation by 55 closer Alice/claude items
    bob_codex_team = MemoryItem(
        id="flt_bob_codex",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="bob",
        agent_id="codex",
        visibility=Visibility.TEAM,
        uri_path="mem://team/filters/shared/bob_codex.md",
        fact_type=FactType.PROCEDURE,
        text="过滤测试：Bob 使用 codex 的团队记录",
        content_hash="hf_bob_codex",
        confidence=0.96,
    )
    alice_cursor_team = MemoryItem(
        id="flt_alice_cursor",
        tenant_id="tenant_flt",
        space_id="team:filters",
        user_id="alice",
        agent_id="cursor",
        visibility=Visibility.TEAM,
        uri_path="mem://team/filters/shared/alice_cursor.md",
        fact_type=FactType.PROCEDURE,
        text="过滤测试：Alice 使用 cursor 的团队记录",
        content_hash="hf_alice_cursor",
        confidence=0.96,
    )
    await repo.upsert_memory(bob, bob_codex_team, ortho_vec)
    await repo.upsert_memory(alice, alice_cursor_team, ortho_vec)

    bob_user_hits = await repo.hybrid_search(
        alice,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=1,
        filters=RecallFilters(user_id="bob"),
    )
    assert [m.id for m in bob_user_hits] == ["flt_bob_codex"]

    cursor_agent_hits = await repo.hybrid_search(
        alice,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=1,
        filters=RecallFilters(agent_id="cursor"),
    )
    assert [m.id for m in cursor_agent_hits] == ["flt_alice_cursor"]

    both_match_hits = await repo.hybrid_search(
        alice,
        "team:filters",
        "过滤测试",
        q_vec,
        top_k=5,
        filters=RecallFilters(user_id="alice", agent_id="cursor"),
    )
    assert [m.id for m in both_match_hits] == ["flt_alice_cursor"]

    assert (
        await repo.hybrid_search(
            alice,
            "team:filters",
            "过滤测试",
            q_vec,
            top_k=5,
            filters=RecallFilters(user_id="bob", agent_id="cursor"),
        )
        == []
    )
    # user_id filter NEVER weakens 4-tier ACL
    assert (
        await repo.hybrid_search(
            bob,
            "team:filters",
            "过滤测试",
            q_vec,
            top_k=10,
            filters=RecallFilters(user_id="alice", visibilities=[Visibility.PRIVATE]),
        )
        == []
    )
    assert (
        await repo.hybrid_search(
            bob,
            "team:filters",
            "过滤测试",
            q_vec,
            top_k=10,
            filters=RecallFilters(user_id="boss"),
        )
        == []
    )


async def assert_get_memory_acl_contract(repo: StorageRepository, dim: int) -> None:
    alice = RequestContext(
        tenant_id="tenant_gm", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_gm", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    charlie = RequestContext(
        tenant_id="tenant_gm", user_id="charlie", agent_id="agent_c", roles=["member"]
    )
    dave = RequestContext(
        tenant_id="tenant_gm", user_id="dave", agent_id="agent_d", roles=["member"]
    )
    admin_same = RequestContext(
        tenant_id="tenant_gm", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_gm_other", user_id="alice", agent_id="agent_a", roles=["admin"]
    )

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_gm",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
        ),
    )
    await repo.ensure_space(
        admin_same,
        SpaceRecord(
            id="team:gm",
            tenant_id="tenant_gm",
            kind=SpaceKind.TEAM,
            owner_id="boss",
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_gm_bob_read",
            tenant_id="tenant_gm",
            space_id="team:gm",
            resource_uri_prefix="mem://team/gm/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_gm_dave_restricted",
            tenant_id="tenant_gm",
            space_id="team:gm",
            resource_uri_prefix="mem://team/gm_inc/",
            principal_id="dave",
            permission=AclPermission.READ,
        ),
    )

    priv_item = MemoryItem(
        id="gm_priv",
        tenant_id="tenant_gm",
        space_id="personal:alice",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/priv.md",
        text="Alice 私有记忆",
        content_hash="h_gm_priv",
    )
    team_item = MemoryItem(
        id="gm_team",
        tenant_id="tenant_gm",
        space_id="team:gm",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.TEAM,
        uri_path="mem://team/gm/shared.md",
        text="团队共享记忆",
        content_hash="h_gm_team",
    )
    agent_item = MemoryItem(
        id="gm_agent",
        tenant_id="tenant_gm",
        space_id="team:gm",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.AGENT,
        uri_path="mem://team/gm/agent.md",
        text="Agent A 专属记忆",
        content_hash="h_gm_agent",
    )
    rest_item = MemoryItem(
        id="gm_restricted",
        tenant_id="tenant_gm",
        space_id="team:gm",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/gm_inc/p0.md",
        text="受限事故 P0 详情",
        content_hash="h_gm_rest",
    )
    rest_trap = MemoryItem(
        id="gm_restricted_trap",
        tenant_id="tenant_gm",
        space_id="team:gm",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/gm_incX/p0.md",
        text="受限事故相邻前缀干扰",
        content_hash="h_gm_rest_trap",
    )
    for it in (priv_item, team_item, agent_item):
        await repo.upsert_memory(alice, it, deterministic_embed(it.text, dim))
    for it in (rest_item, rest_trap):
        await repo.upsert_memory(admin_same, it, deterministic_embed(it.text, dim))

    # 1. Owner reads own private memory; non-owner (even admin) and cross-tenant get None
    got_priv = await repo.get_memory(alice, "gm_priv")
    assert got_priv is not None and got_priv.id == "gm_priv"
    assert await repo.get_memory(bob, "gm_priv") is None
    assert await repo.get_memory(admin_same, "gm_priv") is None
    assert await repo.get_memory(other_tenant_admin, "gm_priv") is None

    # 2. Team member with READ ACL reads team memory; unauthorized user gets None
    got_team_bob = await repo.get_memory(bob, "gm_team")
    assert got_team_bob is not None and got_team_bob.id == "gm_team"
    assert await repo.get_memory(charlie, "gm_team") is None
    assert await repo.get_memory(other_tenant_admin, "gm_team") is None

    # 3. Agent-visible memory returns only to matching agent_id
    got_agent = await repo.get_memory(alice, "gm_agent")
    assert got_agent is not None and got_agent.id == "gm_agent"
    alice_other_agent = alice.model_copy(update={"agent_id": "agent_other"})
    assert await repo.get_memory(alice_other_agent, "gm_agent") is None
    assert await repo.get_memory(admin_same, "gm_agent") is None

    # 3b. Restricted memory enforces literal URI-prefix ACL (even against other space grantees)
    got_rest_dave = await repo.get_memory(dave, "gm_restricted")
    assert got_rest_dave is not None and got_rest_dave.id == "gm_restricted"
    assert await repo.get_memory(dave, "gm_restricted_trap") is None
    assert await repo.get_memory(bob, "gm_restricted") is None
    assert await repo.get_memory(charlie, "gm_restricted") is None
    assert await repo.get_memory(alice, "gm_restricted") is None
    assert await repo.get_memory(other_tenant_admin, "gm_restricted") is None
    got_rest_admin = await repo.get_memory(admin_same, "gm_restricted")
    assert got_rest_admin is not None and got_rest_admin.id == "gm_restricted"

    # 4. Soft-invalidated memory remains readable by authorized caller; hard-erased returns None
    assert await repo.invalidate_memory(alice, "gm_priv", datetime.now(UTC), "audit_check") is True
    got_inv = await repo.get_memory(alice, "gm_priv")
    assert got_inv is not None and got_inv.status == MemoryStatus.INVALIDATED
    assert await repo.get_memory(bob, "gm_priv") is None

    await repo.cascade_erase_subject(alice, "personal:alice", "alice")
    assert await repo.get_memory(alice, "gm_priv") is None


async def run_storage_contract_suite(repo: StorageRepository, dim: int) -> None:
    await assert_bitemporal_and_hybrid_search(repo, dim)
    await assert_zero_acl_and_cross_tenant_leakage(repo, dim)
    await assert_zero_cascade_erasure_residue(repo, dim)
    await assert_profile_acl_isolation(repo, dim)
    await assert_fts_partial_token_or_parity(repo, dim)
    await assert_recall_filters_sql_pushdown(repo, dim)
    await assert_get_memory_acl_contract(repo, dim)
