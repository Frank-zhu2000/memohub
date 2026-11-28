"""Shared behavioral contract suite for both SqliteRepository and PostgresRepository."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from memohub.exceptions import ConflictError
from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractStatus,
    FactType,
    MemoryItem,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    RecallFilters,
    RequestContext,
    SlotSchemaSpec,
    SlotValueType,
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
    await repo.upsert_slot(
        ctx,
        MemorySlot(
            id="slot_c_personal",
            tenant_id="tenant_erase",
            space_id="personal:charlie",
            subject_id="charlie",
            slot_key="account.theme",
            value="dark",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/charlie/slots/account.theme.md",
            updated_by="charlie",
        ),
        expected_version=0,
        reason="seed_personal",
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
    await repo.upsert_slot(
        ctx,
        MemorySlot(
            id="slot_c_diary",
            tenant_id="tenant_erase",
            space_id="charlie_diary",
            subject_id="charlie",
            slot_key="diary.mood",
            value="calm",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://charlie_diary/slots/diary.mood.md",
            updated_by="charlie",
        ),
        expected_version=0,
        reason="seed_diary",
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
    t_slot_1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    t_slot_2 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    await repo.upsert_slot(
        boss_admin,
        MemorySlot(
            id="slot_c_team_v1",
            tenant_id="tenant_erase",
            space_id="team:erase_shared",
            subject_id="charlie",
            slot_key="role.level",
            value="P6",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/erase_shared/slots/role.level.md",
            valid_from=t_slot_1,
            updated_by="boss",
        ),
        expected_version=0,
        reason="seed_team_v1",
    )
    await repo.upsert_slot(
        boss_admin,
        MemorySlot(
            id="slot_c_team_v2",
            tenant_id="tenant_erase",
            space_id="team:erase_shared",
            subject_id="charlie",
            slot_key="role.level",
            value="P7",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/erase_shared/slots/role.level.md",
            valid_from=t_slot_2,
            updated_by="boss",
        ),
        expected_version=1,
        reason="seed_team_v2",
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
    # leaving personal:charlie AND custom charlie_diary items/sources/profiles/slots 100% intact.
    admin_erased = await repo.cascade_erase_subject(boss_admin, None, "charlie")
    assert admin_erased["items"] == 1
    assert admin_erased["sources"] == 1
    assert admin_erased["profiles"] == 1
    assert admin_erased["slots"] == 2
    assert await repo.list_by_uri(boss_admin, "team:erase_shared", "mem://") == []
    assert await repo.get_profile(boss_admin, "team:erase_shared", "charlie") is None
    assert await repo.list_slots(boss_admin, "team:erase_shared", subject_id="charlie") == []
    assert (
        await repo.get_slot(
            boss_admin, "team:erase_shared", "charlie", "role.level", as_of=t_slot_1
        )
        is None
    )
    assert await repo.claim_pending_sources("tenant_erase", "team:erase_shared", "charlie") == []
    assert len(await repo.list_by_uri(ctx, "personal:charlie", "mem://")) == 1
    assert len(await repo.list_by_uri(ctx, "charlie_diary", "mem://")) == 1
    assert await repo.get_profile(ctx, "personal:charlie", "charlie") is not None
    assert await repo.get_profile(ctx, "charlie_diary", "charlie") is not None
    assert await repo.get_slot(ctx, "personal:charlie", "charlie", "account.theme") is not None
    assert await repo.get_slot(ctx, "charlie_diary", "charlie", "diary.mood") is not None

    counts = await repo.cascade_erase_subject(ctx, "personal:charlie", "charlie")
    assert counts["items"] == 1
    assert counts["sources"] == 1
    assert counts["profiles"] == 1
    assert counts["slots"] == 1

    # Residue MUST be strictly 0 across search, URI listing, profile, slots, provenance, and queue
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
    assert await repo.get_slot(ctx, "personal:charlie", "charlie", "account.theme") is None
    assert await repo.list_slots(ctx, "personal:charlie", subject_id="charlie") == []
    assert await repo.get_provenance(ctx, "mem_c1") == []
    assert await repo.claim_pending_sources("tenant_erase", "personal:charlie", "charlie") == []

    # Clean up remaining charlie_diary so tenant_erase ends with 0 residue across all spaces
    diary_counts = await repo.cascade_erase_subject(ctx, None, "charlie")
    assert diary_counts["items"] == 1
    assert diary_counts["sources"] == 1
    assert diary_counts["profiles"] == 1
    assert diary_counts["slots"] == 1
    assert await repo.get_slot(ctx, "charlie_diary", "charlie", "diary.mood") is None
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


async def assert_slots_and_event_idempotency_contract(
    repo: StorageRepository, dim: int
) -> None:
    del dim
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
    t_mid = datetime(2026, 1, 20, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 2, 10, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)

    alice = RequestContext(
        tenant_id="tenant_slots", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_slots", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    carol = RequestContext(
        tenant_id="tenant_slots", user_id="carol", agent_id="agent_c", roles=["member"]
    )
    dave = RequestContext(
        tenant_id="tenant_slots", user_id="dave", agent_id="agent_d", roles=["member"]
    )
    charlie = RequestContext(
        tenant_id="tenant_slots", user_id="charlie", agent_id="agent_x", roles=["member"]
    )
    frank = RequestContext(
        tenant_id="tenant_slots", user_id="frank", agent_id="agent_f", roles=["member"]
    )
    admin_same = RequestContext(
        tenant_id="tenant_slots", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_slots_b", user_id="alice", agent_id="agent_a", roles=["admin"]
    )

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_slots",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
        ),
    )
    await repo.ensure_space(
        admin_same,
        SpaceRecord(
            id="team:slots_acl",
            tenant_id="tenant_slots",
            kind=SpaceKind.TEAM,
            owner_id="boss",
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_slot_bob_read",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            resource_uri_prefix="mem://team/slots_acl/public/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_slot_dave_write",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            resource_uri_prefix="mem://team/slots_acl/writable/",
            principal_id="dave",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_slot_carol_restricted",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            resource_uri_prefix="mem://team/slots_acl/secret_1",
            principal_id="carol",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_slot_empty_prefix",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            resource_uri_prefix="",
            principal_id="charlie",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin_same,
        AclEntry(
            id="acl_slot_alice_write",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            resource_uri_prefix="mem://team/slots_acl/",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )

    # 1. CAS create (expected_version=0 -> v1), update (expected_version=1 -> v2),
    #    stale CAS ConflictError, and typed JSON scalar/object round-trip (including "123" str)
    schema = SlotSchemaSpec(
        value_type=SlotValueType.STRING,
        allowed_values=["free", "pro", "enterprise"],
    )
    with pytest.raises(ConflictError) as create_mismatch:
        await repo.upsert_slot(
            alice,
            MemorySlot(
                id="slot_tier_bad_init",
                tenant_id="tenant_slots",
                space_id="personal:alice",
                subject_id="alice",
                slot_key="account.tier",
                value="free",
                value_type=SlotValueType.STRING,
                schema_spec=schema,
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/alice/slots/account.tier.md",
                valid_from=t1,
                updated_by="alice",
            ),
            expected_version=1,
        )
    assert create_mismatch.value.expected_version == 1
    assert create_mismatch.value.actual_version == 0

    tier_v1 = await repo.upsert_slot(
        alice,
        MemorySlot(
            id="slot_tier_v1",
            tenant_id="tenant_slots",
            space_id="personal:alice",
            subject_id="alice",
            slot_key="account.tier",
            value="free",
            value_type=SlotValueType.STRING,
            schema_spec=schema,
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/slots/account.tier.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
        reason="initial_signup",
    )
    assert tier_v1.version == 1
    assert tier_v1.value == "free"
    assert tier_v1.status == MemoryStatus.ACTIVE
    assert tier_v1.schema_spec is not None
    assert tier_v1.schema_spec.allowed_values == ["free", "pro", "enterprise"]

    # Reuse the same model_copy (same id!) to confirm PK does not collide with history row
    tier_v2 = await repo.upsert_slot(
        alice,
        tier_v1.model_copy(
            update={"value": "enterprise", "valid_from": t2, "updated_by": "alice"}
        ),
        expected_version=1,
        reason="upgraded_plan",
    )
    assert tier_v2.version == 2
    assert tier_v2.value == "enterprise"
    assert tier_v2.status == MemoryStatus.ACTIVE
    assert tier_v2.id != tier_v1.id

    with pytest.raises(ConflictError) as stale_cas:
        await repo.upsert_slot(
            alice,
            tier_v2.model_copy(update={"value": "pro", "valid_from": t3}),
            expected_version=1,
            reason="stale_write",
        )
    assert stale_cas.value.expected_version == 1
    assert stale_cas.value.actual_version == 2

    # Typed values: numeric string "123" MUST stay str (not int!), bool/int/object/array exact
    typed_cases = [
        ("num.str", "123", SlotValueType.STRING),
        ("num.int", 42, SlotValueType.INTEGER),
        ("flag.on", True, SlotValueType.BOOLEAN),
        ("quota.cfg", {"max_rps": 100, "region": "cn"}, SlotValueType.OBJECT),
        ("tags.list", ["vip", "beta"], SlotValueType.ARRAY),
        ("a_b.exact", "underscore_hit", SlotValueType.STRING),
        ("aXb.trap", "underscore_trap", SlotValueType.STRING),
        ("100%.exact", "percent_hit", SlotValueType.STRING),
        ("1000.trap", "percent_trap", SlotValueType.STRING),
    ]
    for idx, (skey, sval, stype) in enumerate(typed_cases):
        await repo.upsert_slot(
            alice,
            MemorySlot(
                id=f"slot_typed_{idx}",
                tenant_id="tenant_slots",
                space_id="personal:alice",
                subject_id="alice",
                slot_key=skey,
                value=sval,
                value_type=stype,
                visibility=Visibility.PRIVATE,
                uri_path=f"mem://personal/alice/slots/{skey}.md",
                valid_from=t1,
                updated_by="alice",
            ),
            expected_version=0,
        )
    got_str = await repo.get_slot(alice, "personal:alice", "alice", "num.str")
    assert got_str is not None and got_str.value == "123" and isinstance(got_str.value, str)
    got_int = await repo.get_slot(alice, "personal:alice", "alice", "num.int")
    assert got_int is not None and got_int.value == 42 and type(got_int.value) is int
    got_bool = await repo.get_slot(alice, "personal:alice", "alice", "flag.on")
    assert got_bool is not None and got_bool.value is True
    got_obj = await repo.get_slot(alice, "personal:alice", "alice", "quota.cfg")
    assert got_obj is not None and got_obj.value == {"max_rps": 100, "region": "cn"}
    got_arr = await repo.get_slot(alice, "personal:alice", "alice", "tags.list")
    assert got_arr is not None and got_arr.value == ["vip", "beta"]

    # 2. Bi-temporal as_of replay on get_slot and list_slots + escaped prefix filtering
    curr = await repo.get_slot(alice, "personal:alice", "alice", "account.tier")
    assert curr is not None and curr.value == "enterprise" and curr.version == 2

    hist = await repo.get_slot(alice, "personal:alice", "alice", "account.tier", as_of=t_mid)
    assert hist is not None
    assert hist.value == "free"
    assert hist.version == 1
    assert hist.status == MemoryStatus.INVALIDATED

    at_t2 = await repo.get_slot(alice, "personal:alice", "alice", "account.tier", as_of=t2)
    assert at_t2 is not None and at_t2.value == "enterprise" and at_t2.version == 2

    before_t1 = await repo.get_slot(alice, "personal:alice", "alice", "account.tier", as_of=t0)
    assert before_t1 is None

    list_now = await repo.list_slots(alice, "personal:alice", subject_id="alice", prefix="account.")
    assert [(s.slot_key, s.value, s.version) for s in list_now] == [
        ("account.tier", "enterprise", 2)
    ]
    list_mid = await repo.list_slots(
        alice, "personal:alice", subject_id="alice", prefix="account.", as_of=t_mid
    )
    assert [(s.slot_key, s.value, s.version) for s in list_mid] == [("account.tier", "free", 1)]
    assert (
        await repo.list_slots(
            alice, "personal:alice", subject_id="alice", prefix="account.", as_of=t0
        )
        == []
    )

    # Literal LIKE escaping for '_' and '%'
    underscore_hits = await repo.list_slots(alice, "personal:alice", prefix="a_b.")
    assert [s.slot_key for s in underscore_hits] == ["a_b.exact"]
    percent_hits = await repo.list_slots(alice, "personal:alice", prefix="100%.")
    assert [s.slot_key for s in percent_hits] == ["100%.exact"]

    # Backdated update must not create inverted interval [valid_from, valid_to)
    backdated_v1 = await repo.upsert_slot(
        alice,
        MemorySlot(
            id="slot_bd_1",
            tenant_id="tenant_slots",
            space_id="personal:alice",
            subject_id="alice",
            slot_key="backdate.test",
            value="later_ts",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/slots/backdate.test.md",
            valid_from=t2,
            updated_by="alice",
        ),
        expected_version=0,
    )
    backdated_v2 = await repo.upsert_slot(
        alice,
        backdated_v1.model_copy(update={"value": "earlier_ts", "valid_from": t1}),
        expected_version=1,
    )
    assert backdated_v2.version == 2
    got_bd = await repo.get_slot(alice, "personal:alice", "alice", "backdate.test", as_of=t_mid)
    assert got_bd is not None and got_bd.value == "earlier_ts"

    # 3. 4-tier SQL-pushed ACL + cross-tenant zero-leakage + personal boundary
    # Personal space write boundary: bob, admin, and cross-subject write all rejected
    for bad_actor, target_subj in ((bob, "alice"), (admin_same, "alice"), (alice, "bob")):
        with pytest.raises(PermissionError):
            await repo.upsert_slot(
                bad_actor,
                MemorySlot(
                    id="slot_bad_personal",
                    tenant_id="tenant_slots",
                    space_id="personal:alice",
                    subject_id=target_subj,
                    slot_key="hijack.key",
                    value="nope",
                    value_type=SlotValueType.STRING,
                    visibility=Visibility.PRIVATE,
                    uri_path="mem://personal/alice/slots/hijack.key.md",
                    updated_by=bad_actor.user_id,
                ),
            )
    assert await repo.get_slot(bob, "personal:alice", "alice", "account.tier") is None
    assert await repo.get_slot(admin_same, "personal:alice", "alice", "account.tier") is None
    assert (
        await repo.get_slot(other_tenant_admin, "personal:alice", "alice", "account.tier")
        is None
    )
    assert await repo.list_slots(admin_same, "personal:alice") == []
    assert await repo.list_slots(other_tenant_admin, "personal:alice") == []

    # Team space with all 4 visibilities
    await repo.upsert_slot(
        alice,
        MemorySlot(
            id="ts_priv",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="alice",
            agent_id="agent_a",
            slot_key="priv.secret",
            value="alice_only",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/slots_acl/private/priv.secret.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        alice,
        MemorySlot(
            id="ts_agent",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="alice",
            agent_id="agent_a",
            slot_key="agent.state",
            value="running",
            value_type=SlotValueType.STRING,
            visibility=Visibility.AGENT,
            uri_path="mem://team/slots_acl/agent/agent.state.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        admin_same,
        MemorySlot(
            id="ts_team",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            agent_id="agent_admin",
            slot_key="team.release_gate",
            value="green",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/slots_acl/public/team.release_gate.md",
            valid_from=t1,
            updated_by="boss",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        admin_same,
        MemorySlot(
            id="ts_rest_hit",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            agent_id="agent_admin",
            slot_key="restricted.p0",
            value="mitigated",
            value_type=SlotValueType.STRING,
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/slots_acl/secret_1/p0.md",
            valid_from=t1,
            updated_by="boss",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        admin_same,
        MemorySlot(
            id="ts_rest_trap",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            agent_id="agent_admin",
            slot_key="restricted.trap",
            value="classified",
            value_type=SlotValueType.STRING,
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/slots_acl/secretX1/p0.md",
            valid_from=t1,
            updated_by="boss",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        admin_same,
        MemorySlot(
            id="ts_rest_sibling_10",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            agent_id="agent_admin",
            slot_key="restricted.sibling10",
            value="sibling_10_secret",
            value_type=SlotValueType.STRING,
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/slots_acl/secret_10/p0.md",
            valid_from=t1,
            updated_by="boss",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        admin_same,
        MemorySlot(
            id="ts_rest_sibling_admin",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            agent_id="agent_admin",
            slot_key="restricted.sibling_admin",
            value="sibling_admin_secret",
            value_type=SlotValueType.STRING,
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/slots_acl/secret_1_admin/p0.md",
            valid_from=t1,
            updated_by="boss",
        ),
        expected_version=0,
    )

    # Cross-tenant admin sees ZERO slots
    assert await repo.list_slots(other_tenant_admin, "team:slots_acl") == []
    assert (
        await repo.get_slot(
            other_tenant_admin, "team:slots_acl", "service_prod", "team.release_gate"
        )
        is None
    )

    # Same-tenant admin sees team + restricted, NEVER Alice's private or agent_a's agent slot!
    admin_slots = await repo.list_slots(admin_same, "team:slots_acl")
    assert {s.slot_key for s in admin_slots} == {
        "team.release_gate",
        "restricted.p0",
        "restricted.trap",
        "restricted.sibling10",
        "restricted.sibling_admin",
    }
    assert await repo.get_slot(admin_same, "team:slots_acl", "alice", "priv.secret") is None
    assert await repo.get_slot(admin_same, "team:slots_acl", "alice", "agent.state") is None

    # Bob (space READ ACL on public/) sees ONLY team.release_gate
    assert {s.slot_key for s in await repo.list_slots(bob, "team:slots_acl")} == {
        "team.release_gate"
    }
    # Carol (READ ACL on mem://team/slots_acl/secret_1 without trailing slash) sees ONLY
    # team.release_gate + restricted.p0 — MUST NOT match secretX1, secret_10, or secret_1_admin!
    assert {s.slot_key for s in await repo.list_slots(carol, "team:slots_acl")} == {
        "team.release_gate",
        "restricted.p0",
    }
    assert (
        await repo.get_slot(carol, "team:slots_acl", "service_prod", "restricted.sibling10")
        is None
    )
    assert (
        await repo.get_slot(carol, "team:slots_acl", "service_prod", "restricted.sibling_admin")
        is None
    )
    # Charlie has ONLY an empty-prefix ACL ("") -> MUST NOT match any RESTRICTED slot!
    assert (
        await repo.get_slot(charlie, "team:slots_acl", "service_prod", "restricted.p0") is None
    )
    assert {s.slot_key for s in await repo.list_slots(charlie, "team:slots_acl")} == {
        "team.release_gate"
    }
    # Frank has NO ACL at all -> sees ZERO slots
    assert await repo.list_slots(frank, "team:slots_acl") == []
    # Alice on agent_a sees priv + agent + team + restricted (WRITE on mem://team/slots_acl/)
    assert {s.slot_key for s in await repo.list_slots(alice, "team:slots_acl")} == {
        "priv.secret",
        "agent.state",
        "team.release_gate",
        "restricted.p0",
        "restricted.trap",
        "restricted.sibling10",
        "restricted.sibling_admin",
    }
    # Alice on different agent_other does NOT see agent.state
    alice_other_agent = alice.model_copy(update={"agent_id": "agent_other"})
    assert await repo.get_slot(alice_other_agent, "team:slots_acl", "alice", "agent.state") is None
    assert (
        await repo.get_slot(alice_other_agent, "team:slots_acl", "alice", "priv.secret")
        is not None
    )

    # Even tenant admin CANNOT overwrite or invalidate Alice's private slot
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            admin_same,
            MemorySlot(
                id="ts_priv_hijack",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="alice",
                slot_key="priv.secret",
                value="hijacked",
                value_type=SlotValueType.STRING,
                visibility=Visibility.TEAM,
                uri_path="mem://team/slots_acl/private/priv.secret.md",
                updated_by="boss",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.invalidate_slot(
            admin_same,
            "team:slots_acl",
            "alice",
            "priv.secret",
            t2,
            expected_version=99,
            reason="admin_cannot_touch_private",
        )

    # Read-only Bob CANNOT upsert/invalidate team slot (PermissionError, not ConflictError)
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            bob,
            MemorySlot(
                id="ts_team_bob_bad",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="service_prod",
                slot_key="team.release_gate",
                value="red",
                value_type=SlotValueType.STRING,
                visibility=Visibility.TEAM,
                uri_path="mem://team/slots_acl/public/team.release_gate.md",
                updated_by="bob",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.invalidate_slot(
            bob, "team:slots_acl", "service_prod", "team.release_gate", t2, expected_version=99
        )

    # Finding 2: Incoming 4-tier write ACL on new & reclassified slots
    # Dave (WRITE only on writable/) CANNOT create a RESTRICTED slot under secret_1/
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            dave,
            MemorySlot(
                id="ts_dave_bad_rest_new",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="service_prod",
                slot_key="restricted.forged",
                value="forged",
                value_type=SlotValueType.STRING,
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/slots_acl/secret_1/forged.md",
                updated_by="dave",
            ),
            expected_version=0,
        )
    # Dave CANNOT reclassify existing TEAM slot into RESTRICTED under secret_1/
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            dave,
            MemorySlot(
                id="ts_dave_bad_rest_reclass",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="service_prod",
                slot_key="team.release_gate",
                value="hijacked",
                value_type=SlotValueType.STRING,
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/slots_acl/secret_1/reclass.md",
                updated_by="dave",
            ),
            expected_version=1,
        )
    # Alice (agent_a) CANNOT create or reclassify an AGENT slot with spoofed agent_id="agent_b"
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            alice,
            MemorySlot(
                id="ts_alice_spoof_agent_new",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="alice",
                agent_id="agent_b",
                slot_key="agent.spoofed",
                value="forged",
                value_type=SlotValueType.STRING,
                visibility=Visibility.AGENT,
                uri_path="mem://team/slots_acl/agent/spoofed.md",
                updated_by="alice",
            ),
            expected_version=0,
        )
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            alice,
            MemorySlot(
                id="ts_alice_spoof_agent_reclass",
                tenant_id="tenant_slots",
                space_id="team:slots_acl",
                subject_id="service_prod",
                agent_id="agent_b",
                slot_key="team.release_gate",
                value="spoofed",
                value_type=SlotValueType.STRING,
                visibility=Visibility.AGENT,
                uri_path="mem://team/slots_acl/agent/reclass.md",
                updated_by="alice",
            ),
            expected_version=1,
        )

    # 4. invalidate_slot: CAS conflict, valid invalidation, as_of retention, re-create at v1
    with pytest.raises(ConflictError) as inv_cas:
        await repo.invalidate_slot(
            dave, "team:slots_acl", "service_prod", "team.release_gate", t2, expected_version=99
        )
    assert inv_cas.value.expected_version == 99
    assert inv_cas.value.actual_version == 1

    assert (
        await repo.invalidate_slot(
            dave,
            "team:slots_acl",
            "service_prod",
            "team.release_gate",
            t2,
            expected_version=1,
            reason="freeze_ended",
        )
        is True
    )
    assert (
        await repo.invalidate_slot(
            dave, "team:slots_acl", "service_prod", "team.release_gate", t3, reason="already_closed"
        )
        is False
    )
    assert await repo.get_slot(dave, "team:slots_acl", "service_prod", "team.release_gate") is None
    inv_hist = await repo.get_slot(
        dave, "team:slots_acl", "service_prod", "team.release_gate", as_of=t_mid
    )
    assert inv_hist is not None
    assert inv_hist.value == "green"
    assert inv_hist.status == MemoryStatus.INVALIDATED

    # Re-create invalidated key reusing old historical slot.id ("ts_team") mints fresh PK id
    recreated = await repo.upsert_slot(
        dave,
        MemorySlot(
            id="ts_team",
            tenant_id="tenant_slots",
            space_id="team:slots_acl",
            subject_id="service_prod",
            slot_key="team.release_gate",
            value="yellow",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/slots_acl/public/team.release_gate.md",
            valid_from=t3,
            updated_by="dave",
        ),
        expected_version=0,
        reason="reopened",
    )
    assert recreated.version == 1 and recreated.value == "yellow"
    assert recreated.id != "ts_team"

    # 5. save_source_by_external_ref idempotency & non-collision with uq_sources_dedup
    evt_src_1 = MemorySource(
        id="src_evt_1",
        tenant_id="tenant_slots",
        space_id="team:slots_acl",
        subject_id="service_prod",
        kind="event",
        external_ref="evt-ord-42",
        content='{"order_id":"ORD-42","status":"paid"}',
        content_hash="hash_evt_1",
        operation_id="op_evt_1",
    )
    saved_evt, created_evt = await repo.save_source_by_external_ref(admin_same, evt_src_1)
    assert created_evt is True
    assert saved_evt.id == "src_evt_1"

    # Distinct external_ref ("evt-ord-43") with the EXACT SAME content_hash MUST persist cleanly!
    evt_src_same_hash = evt_src_1.model_copy(
        update={"id": "src_evt_same_hash", "external_ref": "evt-ord-43"}
    )
    saved_evt_3, created_evt_3 = await repo.save_source_by_external_ref(
        admin_same, evt_src_same_hash
    )
    assert created_evt_3 is True
    assert saved_evt_3.id == "src_evt_same_hash"

    # Replay with different id AND different content_hash deduplicates by external_ref
    replay_src = evt_src_1.model_copy(
        update={"id": "src_evt_replay", "content_hash": "hash_evt_replay"}
    )
    saved_replay, created_replay = await repo.save_source_by_external_ref(admin_same, replay_src)
    assert created_replay is False
    assert saved_replay.id == "src_evt_1"

    # Different kind with same external_ref is a separate source
    diff_kind_src = evt_src_1.model_copy(
        update={"id": "src_evt_ticket", "kind": "ticket", "content_hash": "hash_evt_ticket"}
    )
    saved_tk, created_tk = await repo.save_source_by_external_ref(admin_same, diff_kind_src)
    assert created_tk is True
    assert saved_tk.id == "src_evt_ticket"

    # external_ref=None and empty/whitespace external_ref="" normalize to None & dedup by hash
    no_ref_src = evt_src_1.model_copy(
        update={"id": "src_no_ref_1", "external_ref": "", "content_hash": "hash_no_ref"}
    )
    s_nr1, c_nr1 = await repo.save_source_by_external_ref(admin_same, no_ref_src)
    assert c_nr1 is True and s_nr1.id == "src_no_ref_1" and s_nr1.external_ref is None
    s_nr2, c_nr2 = await repo.save_source_by_external_ref(
        admin_same, no_ref_src.model_copy(update={"id": "src_no_ref_2", "external_ref": "   "})
    )
    assert c_nr2 is False and s_nr2.id == "src_no_ref_1" and s_nr2.external_ref is None

    # Cross-tenant denied
    with pytest.raises(PermissionError):
        await repo.save_source_by_external_ref(other_tenant_admin, evt_src_1)

    # 6. save_event_and_slots atomicity: failure on slot #2 or ACL rolls back L0 & slot #1
    ev_space = SpaceRecord(
        id="team:slots_acl",
        tenant_id="tenant_slots",
        kind=SpaceKind.TEAM,
        owner_id="boss",
        default_visibility=Visibility.TEAM,
    )
    atomic_src = MemorySource(
        id="src_atomic_fail",
        tenant_id="tenant_slots",
        space_id="team:slots_acl",
        subject_id="service_prod",
        kind="event",
        external_ref="evt-atomic-1",
        content="Atomic event test",
        content_hash="hash_atomic_1",
        visibility=Visibility.TEAM,
        operation_id="op_atomic_1",
    )
    ok_slot = MemorySlot(
        id="slot_atomic_1",
        tenant_id="tenant_slots",
        space_id="team:slots_acl",
        subject_id="service_prod",
        slot_key="atomic.first",
        value="ok",
        value_type=SlotValueType.STRING,
        visibility=Visibility.TEAM,
        uri_path="mem://team/slots_acl/slots/atomic.first.md",
        updated_by="dave",
    )
    bad_rest_slot = MemorySlot(
        id="slot_atomic_2",
        tenant_id="tenant_slots",
        space_id="team:slots_acl",
        subject_id="service_prod",
        slot_key="atomic.second",
        value="blocked",
        value_type=SlotValueType.STRING,
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/slots_acl/secret_1/atomic.second.md",
        updated_by="dave",
    )
    # Dave lacks RESTRICTED write on secret_1/ -> slot #2 fails -> slot #1 & L0 must roll back!
    with pytest.raises(PermissionError):
        await repo.save_event_and_slots(
            dave, ev_space, atomic_src, [ok_slot, bad_rest_slot], reason="atomic_acl_fail"
        )
    assert await repo.get_slot(dave, "team:slots_acl", "service_prod", "atomic.first") is None
    assert await repo.get_slot(dave, "team:slots_acl", "service_prod", "atomic.second") is None

    # Now retry with authorized Alice & SAME external_ref="evt-atomic-1": MUST NOT be poisoned!
    saved_ev_src, ev_created, ev_slots = await repo.save_event_and_slots(
        alice,
        ev_space,
        atomic_src.model_copy(update={"id": "src_atomic_retry"}),
        [
            ok_slot.model_copy(update={"id": "slot_atomic_ok_1"}),
            bad_rest_slot.model_copy(
                update={"id": "slot_atomic_ok_2", "value": "allowed"}
            ),
        ],
        reason="atomic_retry_ok",
    )
    assert ev_created is True
    assert saved_ev_src.id == "src_atomic_retry"
    assert [s.slot_key for s in ev_slots] == ["atomic.first", "atomic.second"]

    # Replay with same external_ref deduplicates cleanly with 0 slot mutations
    replay_ev_src, replay_created, replay_slots = await repo.save_event_and_slots(
        alice,
        ev_space,
        atomic_src.model_copy(update={"id": "src_atomic_dup"}),
        [ok_slot.model_copy(update={"id": "slot_atomic_dup", "value": "mutated"})],
    )
    assert replay_created is False
    assert replay_ev_src.id == "src_atomic_retry"
    assert replay_slots == []
    unchanged_first = await repo.get_slot(alice, "team:slots_acl", "service_prod", "atomic.first")
    assert unchanged_first is not None and unchanged_first.value == "ok"

    # 7. cascade_erase_subject leaves 0 residue for subject's slots (active + historical)
    erased_prod = await repo.cascade_erase_subject(admin_same, "team:slots_acl", "service_prod")
    # ts_team (v1 inv) + recreated + ts_rest_hit + ts_rest_trap + 2 sibling traps + 2 atomic slots
    assert erased_prod["slots"] == 8
    assert await repo.list_slots(admin_same, "team:slots_acl", subject_id="service_prod") == []
    assert (
        await repo.list_slots(
            admin_same, "team:slots_acl", subject_id="service_prod", as_of=t_mid
        )
        == []
    )
    # Alice's private slot in team:slots_acl remains untouched
    assert await repo.get_slot(alice, "team:slots_acl", "alice", "priv.secret") is not None


async def run_storage_contract_suite(repo: StorageRepository, dim: int) -> None:
    await assert_bitemporal_and_hybrid_search(repo, dim)
    await assert_zero_acl_and_cross_tenant_leakage(repo, dim)
    await assert_zero_cascade_erasure_residue(repo, dim)
    await assert_profile_acl_isolation(repo, dim)
    await assert_fts_partial_token_or_parity(repo, dim)
    await assert_recall_filters_sql_pushdown(repo, dim)
    await assert_get_memory_acl_contract(repo, dim)
    await assert_slots_and_event_idempotency_contract(repo, dim)
