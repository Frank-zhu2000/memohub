"""Shared behavioral contract suite for both SqliteRepository and PostgresRepository."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone

import pytest

from memohub.exceptions import ConflictError, InvalidInputError
from memohub.models import (
    AclEntry,
    AclPermission,
    ColdArchiveBlob,
    ConnectorKind,
    EntityAliasRecord,
    EntityRecord,
    ErasureRequestRecord,
    ErasureStatus,
    ExtractStatus,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryResource,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    MentalModelRecord,
    PostScanVerificationResult,
    RecallFilters,
    RequestContext,
    ResourceChunk,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    ScopedApiKeyRecord,
    SlotSchemaSpec,
    SlotValueType,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SubjectKeyStatus,
    SyncConnectorRecord,
    SyncCursorRecord,
    SyncCursorStatus,
    TenantQuotaRecord,
    UsageLedgerEntry,
    UsageOperation,
    UserProfile,
    Visibility,
    compute_subject_key_hash,
)
from memohub.storage.base import (
    StorageRepository,
    build_observation_uri,
    compute_bucket_fingerprint,
)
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
    assert admin_erased["memory_links"] == 0
    assert admin_erased["entities"] == 0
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


async def assert_review_queue_and_config_contract(repo: StorageRepository, dim: int) -> None:
    """Dual-DB contract for space config updates, review_queue ACL/CAS/retract, and erasure."""
    t0 = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
    owner = RequestContext(
        tenant_id="tenant_rev", user_id="owner_u", agent_id="claude", roles=["owner"]
    )
    admin = RequestContext(
        tenant_id="tenant_rev", user_id="admin_u", agent_id="codex", roles=["admin"]
    )
    acl_admin = RequestContext(
        tenant_id="tenant_rev", user_id="lead_u", agent_id="cursor", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_rev", user_id="bob", agent_id="claude", roles=["member"]
    )
    charlie = RequestContext(
        tenant_id="tenant_rev", user_id="charlie", agent_id="claude", roles=["member"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_other_rev", user_id="admin_u", agent_id="codex", roles=["admin"]
    )

    space = await repo.ensure_space(
        owner,
        SpaceRecord(
            id="team:rev",
            tenant_id="tenant_rev",
            kind=SpaceKind.TEAM,
            owner_id="owner_u",
            default_visibility=Visibility.TEAM,
        ),
    )
    assert space.config == {}

    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_rev_lead_admin",
            tenant_id="tenant_rev",
            space_id="team:rev",
            resource_uri_prefix="mem://",
            principal_id="lead_u",
            role="lead",
            permission=AclPermission.ADMIN,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_rev_bob_write",
            tenant_id="tenant_rev",
            space_id="team:rev",
            resource_uri_prefix="mem://",
            principal_id="bob",
            role="member",
            permission=AclPermission.WRITE,
        ),
    )

    # 1. update_space_config & is_space_approver
    assert await repo.is_space_approver(owner, "team:rev") is True
    assert await repo.is_space_approver(admin, "team:rev") is True
    assert await repo.is_space_approver(acl_admin, "team:rev") is True
    assert await repo.is_space_approver(bob, "team:rev") is False
    assert await repo.is_space_approver(charlie, "team:rev") is False

    with pytest.raises(PermissionError):
        await repo.update_space_config(bob, "team:rev", {"review_policy": "none"})
    updated_space = await repo.update_space_config(
        acl_admin,
        "team:rev",
        {"review_policy": "team_and_restricted", "review_require_self_approval": False},
    )
    assert updated_space.config["review_policy"] == "team_and_restricted"
    fetched_space = await repo.get_space(owner, "team:rev")
    assert fetched_space is not None
    assert fetched_space.config["review_policy"] == "team_and_restricted"

    # 2. Visibility & privacy isolation: shared vs PRIVATE slot proposal
    shared_rev = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_shared_mem",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="bob",
            kind=ReviewKind.MEMORY_ITEM,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/conventions/deploy.md",
            target_key="hash_deploy_1",
            payload={"text": "发布窗口统一在周二周四下午", "fact_type": "procedure"},
            submitted_by="bob",
            created_at=t0,
        ),
    )
    priv_rev = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_priv_slot",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="bob",
            kind=ReviewKind.SLOT_UPDATE,
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/rev/slots/personal.pin.md",
            target_key="personal.pin",
            expected_version=0,
            payload={"proposed_value": "9999", "value_type": "string"},
            submitted_by="bob",
            created_at=t0,
        ),
    )

    # Admin & owner see shared_rev, NEVER bob's PRIVATE slot proposal
    admin_list = await repo.list_reviews(admin, "team:rev")
    assert [r.id for r in admin_list] == ["revq_shared_mem"]
    assert await repo.get_review(admin, "team:rev", priv_rev.id) is None
    assert await repo.get_review(owner, "team:rev", priv_rev.id) is None
    with pytest.raises(PermissionError):
        await repo.decide_review(admin, "team:rev", priv_rev.id, action="reject", reason="peek")

    # Unrelated member charlie sees ZERO items; cross-tenant admin sees ZERO items
    assert await repo.list_reviews(charlie, "team:rev") == []
    assert await repo.get_review(charlie, "team:rev", shared_rev.id) is None
    assert await repo.list_reviews(other_tenant_admin, "team:rev") == []
    assert await repo.get_review(other_tenant_admin, "team:rev", shared_rev.id) is None
    assert (
        await repo.decide_review(other_tenant_admin, "team:rev", shared_rev.id, action="reject")
        is None
    )

    # Bob sees both his own submitted items
    bob_list = await repo.list_reviews(bob, "team:rev")
    assert {r.id for r in bob_list} == {"revq_shared_mem", "revq_priv_slot"}

    # 3. Submitter cannot approve/reject own shared item; only submitter can cancel pending
    with pytest.raises(PermissionError):
        await repo.decide_review(bob, "team:rev", shared_rev.id, action="reject")
    with pytest.raises(PermissionError):
        await repo.decide_review(admin, "team:rev", shared_rev.id, action="cancel")

    cancel_rev = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_to_cancel",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="bob",
            kind=ReviewKind.MEMORY_ITEM,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/conventions/temp.md",
            target_key="hash_temp",
            payload={"text": "临时草稿"},
            submitted_by="bob",
            created_at=t0,
        ),
    )
    cancelled = await repo.decide_review(
        bob, "team:rev", cancel_rev.id, action="cancel", reason="retracted_draft"
    )
    assert cancelled is not None and cancelled.status == ReviewStatus.CANCELLED
    with pytest.raises(ConflictError):
        await repo.decide_review(bob, "team:rev", cancel_rev.id, action="cancel")

    # 4. Approve memory_item -> atomically materialized & searchable; retract -> invalidated
    mat_item = MemoryItem(
        id="mem_from_rev_1",
        tenant_id="tenant_rev",
        space_id="team:rev",
        user_id="bob",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/rev/conventions/deploy.md",
        layer=MemoryLayer.L1_FACT,
        fact_type=FactType.PROCEDURE,
        text="发布窗口统一在周二周四下午",
        summary_l0="发布窗口周二周四",
        content_hash="hash_deploy_1",
        valid_from=t0,
    )
    mat_vec = deterministic_embed(mat_item.text, dim)
    approved_mem = await repo.decide_review(
        acl_admin,
        "team:rev",
        shared_rev.id,
        action="approve",
        reason="lgtm",
        materialized_item=mat_item,
        materialized_embedding=mat_vec,
    )
    assert approved_mem is not None
    assert approved_mem.status == ReviewStatus.APPROVED
    assert approved_mem.snapshot["applied_target_id"] == "mem_from_rev_1"

    hits = await repo.hybrid_search(owner, "team:rev", "发布窗口", mat_vec, top_k=5)
    assert any(h.id == "mem_from_rev_1" for h in hits)
    with pytest.raises(ConflictError):
        await repo.decide_review(
            acl_admin,
            "team:rev",
            shared_rev.id,
            action="approve",
            materialized_item=mat_item,
            materialized_embedding=mat_vec,
        )

    retracted_mem = await repo.decide_review(
        owner, "team:rev", shared_rev.id, action="retract", reason="policy_changed"
    )
    assert retracted_mem is not None and retracted_mem.status == ReviewStatus.RETRACTED
    assert retracted_mem.retracted_at is not None
    hits_after = await repo.hybrid_search(owner, "team:rev", "发布窗口", mat_vec, top_k=5)
    assert not any(h.id == "mem_from_rev_1" for h in hits_after)
    revs = await repo.get_revisions(owner, "mem_from_rev_1")
    assert any(r.action == "review_approved" for r in revs)
    assert any(r.action == "review_retracted" for r in revs)

    # 5. Slot approval (CAS 409 on stale) + retract restore vs drift 409 + first-create retract
    await repo.upsert_slot(
        owner,
        MemorySlot(
            id="slot_rev_tier_v1",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            slot_key="account.tier",
            value="free",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            valid_from=t0,
            updated_by="owner_u",
        ),
        expected_version=0,
    )
    slot_rev_1 = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_slot_upgrade",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            kind=ReviewKind.SLOT_UPDATE,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            target_key="account.tier",
            expected_version=1,
            payload={"proposed_value": "pro", "value_type": "string"},
            submitted_by="bob",
            created_at=t0,
        ),
    )
    slot_rev_stale = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_slot_stale",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            kind=ReviewKind.SLOT_UPDATE,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            target_key="account.tier",
            expected_version=1,
            payload={"proposed_value": "starter", "value_type": "string"},
            submitted_by="bob",
            created_at=t0,
        ),
    )

    approved_slot_rev = await repo.decide_review(
        owner,
        "team:rev",
        slot_rev_1.id,
        action="approve",
        reason="verified_billing",
        materialized_slot=MemorySlot(
            id="slot_rev_tier_v2",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            slot_key="account.tier",
            value="pro",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            valid_from=t0,
            updated_by="owner_u",
        ),
    )
    assert approved_slot_rev is not None
    assert approved_slot_rev.status == ReviewStatus.APPROVED
    assert approved_slot_rev.snapshot["previous_exists"] is True
    assert approved_slot_rev.snapshot["previous_value"] == "free"
    assert approved_slot_rev.snapshot["applied_version"] == 2
    slot_v2 = await repo.get_slot(owner, "team:rev", "org_acme", "account.tier")
    assert slot_v2 is not None and slot_v2.version == 2 and slot_v2.value == "pro"

    # Stale proposal (expected_version=1 vs actual=2) MUST fail 409 & remain pending
    with pytest.raises(ConflictError) as stale_exc:
        await repo.decide_review(
            owner,
            "team:rev",
            slot_rev_stale.id,
            action="approve",
            materialized_slot=MemorySlot(
                id="slot_rev_tier_stale",
                tenant_id="tenant_rev",
                space_id="team:rev",
                subject_id="org_acme",
                slot_key="account.tier",
                value="starter",
                value_type=SlotValueType.STRING,
                visibility=Visibility.TEAM,
                uri_path="mem://team/rev/slots/account.tier.md",
                valid_from=t0,
                updated_by="owner_u",
            ),
        )
    assert stale_exc.value.expected_version == 1
    assert stale_exc.value.actual_version == 2
    still_pending = await repo.get_review(owner, "team:rev", slot_rev_stale.id)
    assert still_pending is not None and still_pending.status == ReviewStatus.PENDING

    # Retract approved slot_rev_1 (at applied_version=2) -> restores "free" as v3!
    retracted_slot_rev = await repo.decide_review(
        owner, "team:rev", slot_rev_1.id, action="retract", reason="billing_reverted"
    )
    assert retracted_slot_rev is not None and retracted_slot_rev.status == ReviewStatus.RETRACTED
    slot_v3 = await repo.get_slot(owner, "team:rev", "org_acme", "account.tier")
    assert slot_v3 is not None and slot_v3.version == 3 and slot_v3.value == "free"

    # Approve another update v3->v4, advance via upsert_slot to v5, then retract MUST fail 409
    slot_rev_drift = await repo.create_review(
        bob,
        ReviewItem(
            id="revq_slot_drift",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            kind=ReviewKind.SLOT_UPDATE,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            target_key="account.tier",
            expected_version=3,
            payload={"proposed_value": "pro", "value_type": "string"},
            submitted_by="bob",
            created_at=t0,
        ),
    )
    await repo.decide_review(
        owner,
        "team:rev",
        slot_rev_drift.id,
        action="approve",
        materialized_slot=MemorySlot(
            id="slot_rev_tier_v4",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            slot_key="account.tier",
            value="pro",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            valid_from=t0,
            updated_by="owner_u",
        ),
    )
    await repo.upsert_slot(
        owner,
        MemorySlot(
            id="slot_rev_tier_v5",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="org_acme",
            slot_key="account.tier",
            value="enterprise",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/rev/slots/account.tier.md",
            valid_from=t0,
            updated_by="owner_u",
        ),
        expected_version=4,
    )
    with pytest.raises(ConflictError) as drift_exc:
        await repo.decide_review(owner, "team:rev", slot_rev_drift.id, action="retract")
    assert drift_exc.value.expected_version == 4
    assert drift_exc.value.actual_version == 5
    slot_v5 = await repo.get_slot(owner, "team:rev", "org_acme", "account.tier")
    assert slot_v5 is not None and slot_v5.version == 5 and slot_v5.value == "enterprise"

    # Private slot proposal: owner bob CAN approve first-creation (v0->v1) & retract -> invalidated
    priv_approved = await repo.decide_review(
        bob,
        "team:rev",
        priv_rev.id,
        action="approve",
        materialized_slot=MemorySlot(
            id="slot_rev_priv_pin_v1",
            tenant_id="tenant_rev",
            space_id="team:rev",
            subject_id="bob",
            slot_key="personal.pin",
            value="9999",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/rev/slots/personal.pin.md",
            valid_from=t0,
            updated_by="bob",
        ),
    )
    assert priv_approved is not None and priv_approved.snapshot["previous_exists"] is False
    assert await repo.get_slot(bob, "team:rev", "bob", "personal.pin") is not None
    await repo.decide_review(bob, "team:rev", priv_rev.id, action="retract")
    assert await repo.get_slot(bob, "team:rev", "bob", "personal.pin") is None

    # 6. cascade_erase_subject leaves 0 residue in review_queue without touching other subjects
    erased_bob = await repo.cascade_erase_subject(admin, "team:rev", "bob")
    assert erased_bob["reviews"] == 3
    assert await repo.list_reviews(bob, "team:rev", subject_id="bob") == []
    # org_acme's reviews remain intact
    org_revs = await repo.list_reviews(owner, "team:rev", subject_id="org_acme")
    assert len(org_revs) == 3


async def assert_light_graph_and_erasure_contract(
    repo: StorageRepository, dim: int
) -> None:
    t1 = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    t_mid = datetime(2026, 4, 5, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 4, 10, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
    t4 = datetime(2026, 4, 20, 10, 0, tzinfo=UTC)

    owner = RequestContext(
        tenant_id="tenant_graph", user_id="lead", agent_id="agent_lead", roles=["member"]
    )
    admin = RequestContext(
        tenant_id="tenant_graph", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    alice = RequestContext(
        tenant_id="tenant_graph", user_id="alice", agent_id="agent_alice", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_graph", user_id="bob", agent_id="agent_bob", roles=["member"]
    )
    carol = RequestContext(
        tenant_id="tenant_graph", user_id="carol", agent_id="agent_carol", roles=["member"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_graph_other", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )

    await repo.ensure_space(
        owner,
        SpaceRecord(
            id="team:graph",
            tenant_id="tenant_graph",
            kind=SpaceKind.TEAM,
            owner_id="lead",
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_graph_alice_write",
            tenant_id="tenant_graph",
            space_id="team:graph",
            resource_uri_prefix="mem://team/graph/",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_graph_bob_read",
            tenant_id="tenant_graph",
            space_id="team:graph",
            resource_uri_prefix="mem://team/graph/core/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_graph_bob_fin",
            tenant_id="tenant_graph",
            space_id="team:graph",
            resource_uri_prefix="mem://team/graph/finance/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_graph_carol_fin_trap",
            tenant_id="tenant_graph",
            space_id="team:graph",
            resource_uri_prefix="mem://team/graph/fin",
            principal_id="carol",
            permission=AclPermission.READ,
        ),
    )

    # 1. Entity upsert authz guards & validation
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            other_tenant_admin,
            EntityRecord(
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.TEAM,
                user_id="boss",
                name="CrossTenant",
                canonical_name="crosstenant",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            bob,
            EntityRecord(
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.PRIVATE,
                user_id="alice",
                name="StolenPrivate",
                canonical_name="stolenprivate",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            bob,
            EntityRecord(
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.AGENT,
                user_id="bob",
                agent_id="agent_alice",
                name="StolenAgent",
                canonical_name="stolenagent",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            bob,  # READ-only in team:graph -> cannot write shared team entity
            EntityRecord(
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.TEAM,
                user_id="bob",
                name="UnauthorizedTeamEntity",
                canonical_name="unauthorizedteamentity",
            ),
        )
    with pytest.raises(ValueError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.TEAM,
                user_id="alice",
                name="...---!!!",
                canonical_name="",
            ),
        )

    # 2. Entity upsert idempotency (mention_count bumps, id preserved) & visibility buckets
    e_team_1 = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_team_memohub",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.TEAM,
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://team/graph/core/seed.md",
            name="  MemoHub  ",
            canonical_name="",
            entity_type="project",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_team_1.id == "ent_team_memohub"
    assert e_team_1.canonical_name == "memohub"
    assert e_team_1.owner_scope == "team"
    assert e_team_1.mention_count == 1

    e_team_2 = await repo.upsert_entity(
        admin,
        EntityRecord(
            id="ent_team_memohub_dup",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.TEAM,
            user_id="boss",
            agent_id="agent_admin",
            uri_path="mem://team/graph/core/h1.md",
            name="MEMOHUB",
            canonical_name="memohub",
            entity_type="project",
            created_at=t2,
            updated_at=t2,
        ),
    )
    assert e_team_2.id == e_team_1.id
    assert e_team_2.mention_count == 2

    e_priv_alice = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_priv_aurora_alice",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.PRIVATE,
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://team/graph/private/aurora.md",
            name="ProjectAuroraSecret",
            canonical_name="projectaurorasecret",
            entity_type="project",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_priv_alice.owner_scope == "user:alice"

    # Bob can write his OWN private entity with same canonical name into his own bucket
    e_priv_bob = await repo.upsert_entity(
        bob,
        EntityRecord(
            id="ent_priv_aurora_bob",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.PRIVATE,
            user_id="bob",
            agent_id="agent_bob",
            uri_path="mem://team/graph/private/bob_aurora.md",
            name="ProjectAuroraSecret",
            canonical_name="projectaurorasecret",
            entity_type="project",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_priv_bob.id != e_priv_alice.id
    assert e_priv_bob.owner_scope == "user:bob"

    # Owner-scope anti-spoofing + display_name/entity_type whitespace normalization:
    # Bob passing spoofed owner_scope="user:alice" MUST be recomputed to "user:bob"
    # and collide with Bob's own bucket — NEVER returning or mutating Alice's private entity!
    e_priv_bob_spoof = await repo.upsert_entity(
        bob,
        EntityRecord(
            id="ent_priv_spoof_attempt",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.PRIVATE,
            owner_scope="user:alice",
            user_id="bob",
            agent_id="agent_bob",
            uri_path="mem://team/graph/private/bob_spoof.md",
            name="  ProjectAuroraSecret  ",
            canonical_name="projectaurorasecret",
            entity_type="   ",
            created_at=t2,
            updated_at=t2,
        ),
    )
    assert e_priv_bob_spoof.id == e_priv_bob.id
    assert e_priv_bob_spoof.id != e_priv_alice.id
    assert e_priv_bob_spoof.owner_scope == "user:bob"
    assert e_priv_bob_spoof.user_id == "bob"
    assert e_priv_bob_spoof.mention_count == 2
    alice_check_ents, _, _ = await repo.query_graph(
        alice, "team:graph", entity_name="ProjectAuroraSecret", hops=0
    )
    assert [e.id for e in alice_check_ents] == [e_priv_alice.id]
    assert alice_check_ents[0].mention_count == 1

    # Restricted write ACL (AGENTS.md §2.3): non-admin space owner without explicit URI write ACL
    # and unprivileged member on an uninitialized space (space_row is None) MUST be denied!
    e_restricted_fin = await repo.upsert_entity(
        admin,
        EntityRecord(
            id="ent_rest_ledger",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.RESTRICTED,
            user_id="boss",
            agent_id="agent_admin",
            uri_path="mem://team/graph/finance/q4.md",
            name="LedgerVault",
            canonical_name="ledgervault",
            entity_type="service",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_restricted_fin.uri_path == "mem://team/graph/finance"
    assert e_restricted_fin.owner_scope == "uri:mem://team/graph/finance"

    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            owner,
            EntityRecord(
                id="ent_rest_owner_denied",
                tenant_id="tenant_graph",
                space_id="team:graph",
                visibility=Visibility.RESTRICTED,
                user_id="owner",
                agent_id="agent_owner",
                uri_path="mem://team/graph/finance/q4.md",
                name="LedgerVault",
                canonical_name="ledgervault",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            carol,
            EntityRecord(
                id="ent_rest_uninit_denied",
                tenant_id="tenant_graph",
                space_id="team:uninit_rest",
                visibility=Visibility.RESTRICTED,
                user_id="carol",
                agent_id="agent_carol",
                uri_path="mem://team/uninit_rest/secret/doc.md",
                name="UninitSecret",
                canonical_name="uninitsecret",
            ),
        )

    e_restricted_legal = await repo.upsert_entity(
        admin,
        EntityRecord(
            id="ent_rest_ledger_legal",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.RESTRICTED,
            user_id="boss",
            agent_id="agent_admin",
            uri_path="mem://team/graph/legal/nda.md",
            name="LedgerVault",
            canonical_name="ledgervault",
            entity_type="service",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_restricted_legal.id != e_restricted_fin.id
    assert e_restricted_legal.owner_scope == "uri:mem://team/graph/legal"

    e_agent_alice = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_agent_tool",
            tenant_id="tenant_graph",
            space_id="team:graph",
            visibility=Visibility.AGENT,
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://team/graph/agent/state.md",
            name="AgentScratchToken",
            canonical_name="agentscratchtoken",
            created_at=t1,
            updated_at=t1,
        ),
    )
    assert e_agent_alice.owner_scope == "agent:agent_alice"

    # 3. Seed memories across visibility buckets, time windows, URIs, and FactTypes
    async def _put_mem(
        actor: RequestContext,
        mid: str,
        *,
        user_id: str,
        agent_id: str,
        visibility: Visibility,
        uri_path: str,
        text: str,
        fact_type: FactType = FactType.WORLD,
        confidence: float = 0.9,
        valid_from: datetime = t1,
        recorded_at: datetime = t1,
        attrs: dict[str, object] | None = None,
    ) -> MemoryItem:
        item = MemoryItem(
            id=mid,
            tenant_id="tenant_graph",
            space_id="team:graph",
            user_id=user_id,
            agent_id=agent_id,
            visibility=visibility,
            uri_path=uri_path,
            fact_type=fact_type,
            text=text,
            content_hash=f"h_{mid}",
            attrs=dict(attrs or {}),
            valid_from=valid_from,
            recorded_at=recorded_at,
            mentioned_at=recorded_at,
            confidence=confidence,
        )
        return await repo.upsert_memory(actor, item, deterministic_embed(text, dim))

    await _put_mem(
        alice,
        "g_seed",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/seed.md",
        text="MemoHub 轻图核心种子记忆",
        fact_type=FactType.WORLD,
        confidence=0.90,
        valid_from=t1,
        recorded_at=t1,
        attrs={"entity_ids": [e_team_1.id]},
    )
    await _put_mem(
        alice,
        "g_hop1_team",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/h1.md",
        text="MemoHub 一跳团队发布流程",
        fact_type=FactType.PROCEDURE,
        confidence=0.85,
        valid_from=t1,
        recorded_at=t2,
        attrs={"entity_ids": [e_team_1.id]},
    )
    await _put_mem(
        alice,
        "g_hop2_team",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/h2.md",
        text="MemoHub 二跳团队复盘经验",
        fact_type=FactType.EXPERIENCE,
        confidence=0.75,
        valid_from=t1,
        recorded_at=t3,
    )
    await _put_mem(
        alice,
        "g_hop1_sibling_uri",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core_extra/sib.md",
        text="MemoHub 兄弟目录前缀测试记忆",
        fact_type=FactType.PROCEDURE,
        confidence=0.95,
        valid_from=t1,
        recorded_at=t4,
    )
    await _put_mem(
        alice,
        "g_priv_bridge",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.PRIVATE,
        uri_path="mem://team/graph/private/aurora.md",
        text="Alice 私有秘密 ProjectAuroraSecret",
        fact_type=FactType.WORLD,
        confidence=0.95,
        valid_from=t1,
        recorded_at=t2,
        # Intentionally also list e_team_1.id to verify cross-bucket isolation
        attrs={"entity_ids": [e_priv_alice.id, e_team_1.id]},
    )
    await _put_mem(
        alice,
        "g_team_behind_priv",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/behind_priv.md",
        text="通过私有桥接才可达的团队节点",
        fact_type=FactType.WORLD,
        confidence=0.95,
        valid_from=t1,
        recorded_at=t3,
    )
    await _put_mem(
        alice,
        "g_old_bridge",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/old_bridge.md",
        text="已失效的历史桥接记忆",
        fact_type=FactType.WORLD,
        confidence=0.88,
        valid_from=t1,
        recorded_at=t1,
        attrs={"entity_ids": [e_team_1.id]},
    )
    assert await repo.invalidate_memory(alice, "g_old_bridge", valid_to=t2, reason="superseded")
    await _put_mem(
        alice,
        "g_team_behind_old",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/graph/core/behind_old.md",
        text="通过历史旧桥接可达的团队节点",
        fact_type=FactType.WORLD,
        confidence=0.88,
        valid_from=t1,
        recorded_at=t1,
    )
    await _put_mem(
        admin,
        "g_fin_anchor",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/graph/finance/q4.md",
        text="LedgerVault 财务 Q4 核算记录",
        valid_from=t1,
        recorded_at=t2,
        attrs={"entity_ids": [e_restricted_fin.id]},
    )
    await _put_mem(
        admin,
        "g_legal_cross_bucket",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/graph/legal/nda.md",
        text="法务目录受限记录",
        valid_from=t1,
        recorded_at=t3,
        attrs={"entity_ids": [e_restricted_fin.id, e_restricted_legal.id]},
    )

    # 4. Link upsert idempotency, weight MAX/GREATEST, non-null entity_id="", self-loop guard
    with pytest.raises(PermissionError):
        await repo.upsert_memory_link(
            other_tenant_admin,
            MemoryLink(
                tenant_id="tenant_graph",
                space_id="team:graph",
                from_memory_id="g_seed",
                to_memory_id="g_hop1_team",
                link_type=LinkType.CAUSAL,
            ),
        )
    with pytest.raises(ValueError):
        await repo.upsert_memory_link(
            alice,
            MemoryLink(
                tenant_id="tenant_graph",
                space_id="team:graph",
                from_memory_id="g_seed",
                to_memory_id="g_seed",
                link_type=LinkType.RELATED,
            ),
        )

    lnk_causal_1 = await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_h1_causal",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_hop1_team",
            link_type=LinkType.CAUSAL,
            entity_id="",
            weight=0.6,
            created_at=t1,
        ),
    )
    assert lnk_causal_1.id == "lnk_seed_h1_causal"
    assert lnk_causal_1.entity_id == ""
    assert lnk_causal_1.weight == pytest.approx(0.6)

    # Higher weight updates in place; lower weight preserves max; id preserved
    lnk_causal_2 = await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_h1_causal_dup",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_hop1_team",
            link_type=LinkType.CAUSAL,
            entity_id="",
            weight=0.9,
            created_at=t2,
        ),
    )
    assert lnk_causal_2.id == lnk_causal_1.id
    assert lnk_causal_2.weight == pytest.approx(0.9)

    lnk_causal_3 = await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_h1_causal_low",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_hop1_team",
            link_type=LinkType.CAUSAL,
            entity_id="",
            weight=0.4,
            created_at=t3,
        ),
    )
    assert lnk_causal_3.id == lnk_causal_1.id
    assert lnk_causal_3.weight == pytest.approx(0.9)

    # Distinct link_type / entity_id creates separate edge
    lnk_cooc = await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_h1_cooc",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_hop1_team",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=e_team_1.id,
            weight=0.7,
            created_at=t2,
        ),
    )
    assert lnk_cooc.id == "lnk_seed_h1_cooc"

    # Build remaining graph edges (including reverse direction to test bidirectional traversal)
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_h2_to_h1",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_hop2_team",
            to_memory_id="g_hop1_team",
            link_type=LinkType.RELATED,
            weight=0.7,
            created_at=t3,
        ),
    )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_sib",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_hop1_sibling_uri",
            link_type=LinkType.RELATED,
            weight=0.5,
            created_at=t4,
        ),
    )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_priv",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_priv_bridge",
            link_type=LinkType.RELATED,
            weight=0.95,
            created_at=t2,
        ),
    )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_priv_to_team",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_priv_bridge",
            to_memory_id="g_team_behind_priv",
            link_type=LinkType.CAUSAL,
            weight=0.95,
            created_at=t3,
        ),
    )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_seed_old",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_seed",
            to_memory_id="g_old_bridge",
            link_type=LinkType.SUPERSEDES,
            weight=0.8,
            created_at=t2,
        ),
    )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_old_to_team",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_old_bridge",
            to_memory_id="g_team_behind_old",
            link_type=LinkType.CAUSAL,
            weight=0.85,
            created_at=t1,
        ),
    )

    # 5. find_recent_memories_for_entity: attrs anchor, links, bucket isolation, private ACL
    # Single-memory attrs anchor (no link yet) for Alice's private entity
    assert await repo.find_recent_memories_for_entity(
        alice, "team:graph", e_priv_alice.id
    ) == ["g_priv_bridge"]
    # Admin, space owner, bob, and other-tenant admin see ZERO for Alice's private entity
    for unauthorized_actor in (admin, owner, bob, other_tenant_admin):
        assert (
            await repo.find_recent_memories_for_entity(
                unauthorized_actor, "team:graph", e_priv_alice.id
            )
            == []
        )

    # Team entity finds active team memories ordered by recorded_at DESC,
    # excludes invalidated g_old_bridge AND excludes Alice's private g_priv_bridge!
    team_recent = await repo.find_recent_memories_for_entity(alice, "team:graph", e_team_1.id)
    assert team_recent == ["g_hop1_team", "g_seed"]
    assert await repo.find_recent_memories_for_entity(
        alice, "team:graph", e_team_1.id, exclude_memory_id="g_hop1_team", limit=5
    ) == ["g_seed"]
    assert await repo.find_recent_memories_for_entity(
        bob, "team:graph", e_team_1.id, limit=1
    ) == ["g_hop1_team"]

    # Restricted entity bucket isolation: finance bucket returns ONLY g_fin_anchor
    # (never g_legal_cross_bucket); Bob with finance/ grant sees it; Carol with /fin trap gets []
    assert await repo.find_recent_memories_for_entity(
        admin, "team:graph", e_restricted_fin.id
    ) == ["g_fin_anchor"]
    assert await repo.find_recent_memories_for_entity(
        bob, "team:graph", e_restricted_fin.id
    ) == ["g_fin_anchor"]
    assert (
        await repo.find_recent_memories_for_entity(carol, "team:graph", e_restricted_fin.id) == []
    )

    # 6. expand_graph_neighbors: validation, per-hop ACL, zero bridge leak, as_of, filters, URI
    with pytest.raises(ValueError):
        await repo.expand_graph_neighbors(bob, "team:graph", ["g_seed"], hops=-1)
    with pytest.raises(ValueError):
        await repo.expand_graph_neighbors(bob, "team:graph", ["g_seed"], hops=3)
    assert await repo.expand_graph_neighbors(bob, "team:graph", ["g_seed"], hops=0) == []
    assert await repo.expand_graph_neighbors(bob, "team:graph", [], hops=1) == []
    assert await repo.expand_graph_neighbors(bob, "team:graph", ["g_seed"], hops=1, limit=0) == []

    # Bob (hops=2, as_of=None): sees hop-1 g_hop1_team (w=0.9), g_hop1_sibling_uri (w=0.5),
    # and hop-2 g_hop2_team (w=min(0.9, 0.7)=0.7);
    # ZERO g_priv_bridge, ZERO g_team_behind_priv, ZERO g_old_bridge, ZERO g_team_behind_old!
    bob_hop2 = await repo.expand_graph_neighbors(bob, "team:graph", ["g_seed"], hops=2)
    assert [(m.id, hop, round(w, 4)) for m, hop, w in bob_hop2] == [
        ("g_hop1_team", 1, 0.9),
        ("g_hop1_sibling_uri", 1, 0.5),
        ("g_hop2_team", 2, 0.7),
    ]

    # Admin (hops=2, as_of=None): ALSO strictly blocked from Alice's private bridge & beyond!
    admin_hop2 = await repo.expand_graph_neighbors(admin, "team:graph", ["g_seed"], hops=2)
    assert {m.id for m, _, _ in admin_hop2} == {
        "g_hop1_team",
        "g_hop1_sibling_uri",
        "g_hop2_team",
    }

    # Alice (owner of g_priv_bridge, hops=2): CAN traverse her private bridge to g_team_behind_priv
    alice_hop2 = await repo.expand_graph_neighbors(alice, "team:graph", ["g_seed"], hops=2)
    alice_map = {m.id: (hop, round(w, 4)) for m, hop, w in alice_hop2}
    assert alice_map["g_priv_bridge"] == (1, 0.95)
    assert alice_map["g_team_behind_priv"] == (2, 0.95)
    assert "g_old_bridge" not in alice_map
    assert "g_team_behind_old" not in alice_map

    # Unauthorized seed MUST NOT expand (Bob passing Alice's private memory as seed -> [])
    assert await repo.expand_graph_neighbors(bob, "team:graph", ["g_priv_bridge"], hops=2) == []
    # Cross-tenant MUST return []
    assert (
        await repo.expand_graph_neighbors(other_tenant_admin, "team:graph", ["g_seed"], hops=2)
        == []
    )

    # Historical as_of=t_mid (t1 <= t_mid < t2): g_old_bridge IS valid and bridges to
    # g_team_behind_old; Alice's g_priv_bridge is STILL strictly blocked for Bob!
    bob_past_hop2 = await repo.expand_graph_neighbors(
        bob, "team:graph", ["g_seed"], hops=2, as_of=t_mid
    )
    bob_past_map = {m.id: (hop, round(w, 4)) for m, hop, w in bob_past_hop2}
    assert bob_past_map["g_old_bridge"] == (1, 0.8)
    assert bob_past_map["g_team_behind_old"] == (2, 0.8)
    assert "g_priv_bridge" not in bob_past_map
    assert "g_team_behind_priv" not in bob_past_map

    # Boundary-safe uri_prefix & RecallFilters pushdown
    bob_core_only = await repo.expand_graph_neighbors(
        bob,
        "team:graph",
        ["g_seed"],
        hops=2,
        uri_prefix="mem://team/graph/core",
    )
    assert [m.id for m, _, _ in bob_core_only] == ["g_hop1_team", "g_hop2_team"]

    bob_proc_only = await repo.expand_graph_neighbors(
        bob,
        "team:graph",
        ["g_seed"],
        hops=2,
        uri_prefix="mem://team/graph/core",
        filters=RecallFilters(fact_types=[FactType.PROCEDURE], min_confidence=0.8),
    )
    assert [m.id for m, _, _ in bob_proc_only] == ["g_hop1_team"]

    assert (
        await repo.expand_graph_neighbors(
            bob, "team:graph", ["g_seed"], hops=2, filters=RecallFilters(fact_types=[])
        )
        == []
    )

    # 7. query_graph: validation, SQL ACL on entities, entity/memory/space queries, as_of
    with pytest.raises(ValueError):
        await repo.query_graph(bob, "team:graph", hops=-1)
    with pytest.raises(ValueError):
        await repo.query_graph(bob, "team:graph", hops=3)
    with pytest.raises(ValueError):
        await repo.query_graph(bob, "team:graph", limit=0)

    # Private entity ProjectAuroraSecret: Alice sees hers (never Bob's), Bob sees ONLY his,
    # Admin/Owner/Carol/Other-tenant see ZERO
    a_ents, a_links, a_nodes = await repo.query_graph(
        alice, "team:graph", entity_name="ProjectAuroraSecret", hops=1
    )
    a_ent_ids = {e.id for e in a_ents}
    assert e_priv_alice.id in a_ent_ids
    assert e_priv_bob.id not in a_ent_ids
    assert "g_priv_bridge" in {n.id for n in a_nodes}
    assert any(
        lnk.from_memory_id == "g_priv_bridge" or lnk.to_memory_id == "g_priv_bridge"
        for lnk in a_links
    )

    b_priv_ents, _, b_priv_nodes = await repo.query_graph(
        bob, "team:graph", entity_name="ProjectAuroraSecret", hops=1
    )
    assert [e.id for e in b_priv_ents] == [e_priv_bob.id]
    assert b_priv_nodes == []

    for blocked_actor in (admin, owner, carol, other_tenant_admin):
        ents_blk, links_blk, nodes_blk = await repo.query_graph(
            blocked_actor, "team:graph", entity_name="ProjectAuroraSecret", hops=2
        )
        assert ents_blk == []
        assert links_blk == []
        assert nodes_blk == []

    # Restricted entity query: Bob (grant on finance/) sees ONLY e_restricted_fin;
    # Carol (grant on /fin boundary trap) sees ZERO; Admin sees both finance & legal
    bob_rest_ents, _, bob_rest_nodes = await repo.query_graph(
        bob, "team:graph", entity_name="LedgerVault", hops=1
    )
    assert [e.id for e in bob_rest_ents] == [e_restricted_fin.id]
    assert [n.id for n in bob_rest_nodes] == ["g_fin_anchor"]
    assert await repo.query_graph(carol, "team:graph", entity_name="LedgerVault") == ([], [], [])
    admin_rest_ents, _, _ = await repo.query_graph(admin, "team:graph", entity_name="LedgerVault")
    assert {e.id for e in admin_rest_ents} == {e_restricted_fin.id, e_restricted_legal.id}

    # Agent entity query: visible to alice(agent_alice), invisible to admin & alice(other_agent)
    assert [
        e.id
        for e in (await repo.query_graph(alice, "team:graph", entity_name="AgentScratchToken"))[0]
    ] == [e_agent_alice.id]
    assert (
        await repo.query_graph(admin, "team:graph", entity_name="AgentScratchToken")
        == ([], [], [])
    )
    alice_other_agent = alice.model_copy(update={"agent_id": "agent_other"})
    assert (
        await repo.query_graph(alice_other_agent, "team:graph", entity_name="AgentScratchToken")
        == ([], [], [])
    )

    # Team entity + hops=1 & entity_name + memory_id intersection
    q_ents, q_links, q_nodes = await repo.query_graph(
        bob, "team:graph", entity_name="  MemoHub  ", hops=1
    )
    assert any(e.id == e_team_1.id for e in q_ents)
    assert {"g_seed", "g_hop1_team", "g_hop2_team"}.issubset({n.id for n in q_nodes})
    assert "g_priv_bridge" not in {n.id for n in q_nodes}
    assert "g_old_bridge" not in {n.id for n in q_nodes}
    assert all(
        lnk.from_memory_id in {n.id for n in q_nodes}
        and lnk.to_memory_id in {n.id for n in q_nodes}
        for lnk in q_links
    )

    # Intersecting entity_name + non-matching memory_id returns empty
    assert (
        await repo.query_graph(
            bob, "team:graph", entity_name="MemoHub", memory_id="g_hop2_team", hops=1
        )
        == ([], [], [])
    )

    # Space-wide query_graph by admin NEVER leaks private or other-agent entities/memories
    sp_ents, _, sp_nodes = await repo.query_graph(admin, "team:graph", hops=1)
    sp_ent_ids = {e.id for e in sp_ents}
    assert e_priv_alice.id not in sp_ent_ids
    assert e_priv_bob.id not in sp_ent_ids
    assert e_agent_alice.id not in sp_ent_ids
    assert "g_priv_bridge" not in {n.id for n in sp_nodes}

    # Historical query_graph by memory_id replays g_old_bridge & g_team_behind_old
    _, past_links, past_nodes = await repo.query_graph(
        bob, "team:graph", memory_id="g_seed", hops=2, as_of=t_mid
    )
    assert {"g_seed", "g_old_bridge", "g_team_behind_old"}.issubset({n.id for n in past_nodes})
    assert any(lnk.id == "lnk_seed_old" for lnk in past_links)
    assert any(lnk.id == "lnk_old_to_team" for lnk in past_links)

    # 7b. Per-hop SQL ACL on l.entity_id: edges between TEAM memories tagged with a PRIVATE or
    # unauthorized RESTRICTED entity_id MUST NOT be traversed in expand_graph_neighbors or
    # query_graph (zero phantom disconnected nodes!).
    for mid, text in (
        ("g_ent_acl_seed", "Entity ACL link seed"),
        ("g_ent_acl_priv_dst", "Team node behind Alice private entity edge"),
        ("g_ent_acl_fin_dst", "Team node behind Finance restricted entity edge"),
        ("g_ent_acl_legal_dst", "Team node behind Legal restricted entity edge"),
    ):
        await _put_mem(
            alice,
            mid,
            user_id="alice",
            agent_id="agent_alice",
            visibility=Visibility.TEAM,
            uri_path=f"mem://team/graph/ent_acl/{mid}.md",
            text=text,
            valid_from=t1,
            recorded_at=t3,
        )
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_ent_acl_priv",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_ent_acl_seed",
            to_memory_id="g_ent_acl_priv_dst",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=e_priv_alice.id,
            weight=1.0,
            created_at=t3,
        ),
    )
    await repo.upsert_memory_link(
        admin,
        MemoryLink(
            id="lnk_ent_acl_fin",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_ent_acl_seed",
            to_memory_id="g_ent_acl_fin_dst",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=e_restricted_fin.id,
            weight=1.0,
            created_at=t3,
        ),
    )
    await repo.upsert_memory_link(
        admin,
        MemoryLink(
            id="lnk_ent_acl_legal",
            tenant_id="tenant_graph",
            space_id="team:graph",
            from_memory_id="g_ent_acl_seed",
            to_memory_id="g_ent_acl_legal_dst",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=e_restricted_legal.id,
            weight=1.0,
            created_at=t3,
        ),
    )
    # Owner (no restricted URI ACL, not Alice) sees ZERO neighbors and ZERO phantom nodes
    assert (
        await repo.expand_graph_neighbors(owner, "team:graph", ["g_ent_acl_seed"], hops=1) == []
    )
    _, owner_ea_links, owner_ea_nodes = await repo.query_graph(
        owner, "team:graph", memory_id="g_ent_acl_seed", hops=1
    )
    assert owner_ea_links == []
    assert [n.id for n in owner_ea_nodes] == ["g_ent_acl_seed"]

    # Bob (ACL on finance/ only) traverses ONLY e_restricted_fin; zero priv/legal phantoms
    bob_ea_exp = await repo.expand_graph_neighbors(bob, "team:graph", ["g_ent_acl_seed"], hops=1)
    assert [m.id for m, _, _ in bob_ea_exp] == ["g_ent_acl_fin_dst"]
    _, bob_ea_links, bob_ea_nodes = await repo.query_graph(
        bob, "team:graph", memory_id="g_ent_acl_seed", hops=1
    )
    assert {n.id for n in bob_ea_nodes} == {"g_ent_acl_seed", "g_ent_acl_fin_dst"}
    assert [lnk.id for lnk in bob_ea_links] == ["lnk_ent_acl_fin"]

    # Admin traverses restricted finance & legal, NEVER Alice's private entity edge!
    admin_ea_exp = await repo.expand_graph_neighbors(
        admin, "team:graph", ["g_ent_acl_seed"], hops=1
    )
    assert {m.id for m, _, _ in admin_ea_exp} == {"g_ent_acl_fin_dst", "g_ent_acl_legal_dst"}
    _, admin_ea_links, admin_ea_nodes = await repo.query_graph(
        admin, "team:graph", memory_id="g_ent_acl_seed", hops=1
    )
    assert {n.id for n in admin_ea_nodes} == {
        "g_ent_acl_seed",
        "g_ent_acl_fin_dst",
        "g_ent_acl_legal_dst",
    }
    assert {lnk.id for lnk in admin_ea_links} == {"lnk_ent_acl_fin", "lnk_ent_acl_legal"}

    # Alice can traverse her own e_priv_alice edge (plus her mem://team/graph/ ACL edges)
    alice_ea_exp = await repo.expand_graph_neighbors(
        alice, "team:graph", ["g_ent_acl_seed"], hops=1
    )
    assert "g_ent_acl_priv_dst" in {m.id for m, _, _ in alice_ea_exp}

    # 8. 11-table cascade_erase_subject: zero residue & shared-entity preservation
    e_admin = RequestContext(
        tenant_id="tenant_graph_erase", user_id="boss", agent_id="claude", roles=["admin"]
    )
    e_alice = RequestContext(
        tenant_id="tenant_graph_erase", user_id="alice", agent_id="claude", roles=["member"]
    )
    e_bob = RequestContext(
        tenant_id="tenant_graph_erase", user_id="bob", agent_id="claude", roles=["member"]
    )
    await repo.ensure_space(
        e_admin,
        SpaceRecord(
            id="team:g_erase", tenant_id="tenant_graph_erase", kind=SpaceKind.TEAM, owner_id="boss"
        ),
    )
    await repo.ensure_space(
        e_alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_graph_erase",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
        ),
    )
    for uid in ("alice", "bob"):
        await repo.grant_acl(
            e_admin,
            AclEntry(
                id=f"acl_ge_{uid}",
                tenant_id="tenant_graph_erase",
                space_id="team:g_erase",
                resource_uri_prefix="mem://team/g_erase/",
                principal_id=uid,
                permission=AclPermission.WRITE,
            ),
        )

    # Personal space entity + items + link for Alice (must survive admin global erase!)
    ent_a_personal = await repo.upsert_entity(
        e_alice,
        EntityRecord(
            id="ent_ge_a_personal",
            tenant_id="tenant_graph_erase",
            space_id="personal:alice",
            visibility=Visibility.PRIVATE,
            user_id="alice",
            name="PersonalDiaryEntity",
            canonical_name="personaldiaryentity",
        ),
    )
    for mid, text in (("ge_ap_1", "个人日记一"), ("ge_ap_2", "个人日记二")):
        await repo.upsert_memory(
            e_alice,
            MemoryItem(
                id=mid,
                tenant_id="tenant_graph_erase",
                space_id="personal:alice",
                user_id="alice",
                visibility=Visibility.PRIVATE,
                uri_path=f"mem://personal/alice/{mid}.md",
                text=text,
                content_hash=f"h_{mid}",
                attrs={"entity_ids": [ent_a_personal.id]},
            ),
            deterministic_embed(text, dim),
        )
    await repo.upsert_memory_link(
        e_alice,
        MemoryLink(
            id="lnk_ge_ap",
            tenant_id="tenant_graph_erase",
            space_id="personal:alice",
            from_memory_id="ge_ap_1",
            to_memory_id="ge_ap_2",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_a_personal.id,
        ),
    )

    # Team space: Alice's private entity, Alice's solo team entity, AND Alice-created shared entity
    ent_a_priv = await repo.upsert_entity(
        e_alice,
        EntityRecord(
            id="ent_ge_a_priv",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            visibility=Visibility.PRIVATE,
            user_id="alice",
            name="AlicePrivateSecret",
            canonical_name="aliceprivatesecret",
        ),
    )
    ent_a_solo_team = await repo.upsert_entity(
        e_alice,
        EntityRecord(
            id="ent_ge_a_solo",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            visibility=Visibility.TEAM,
            user_id="alice",
            name="AliceOnlyService",
            canonical_name="aliceonlyservice",
        ),
    )
    ent_shared_team = await repo.upsert_entity(
        e_alice,
        EntityRecord(
            id="ent_ge_shared",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            visibility=Visibility.TEAM,
            user_id="alice",
            name="SharedCorePlatform",
            canonical_name="sharedcoreplatform",
        ),
    )

    await repo.upsert_memory(
        e_alice,
        MemoryItem(
            id="ge_a_priv_mem",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            user_id="alice",
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/g_erase/priv/a.md",
            text="Alice 私有草稿",
            content_hash="h_ge_a_priv",
            attrs={"entity_ids": [ent_a_priv.id]},
        ),
        deterministic_embed("Alice 私有草稿", dim),
    )
    await repo.upsert_memory(
        e_alice,
        MemoryItem(
            id="ge_a_team_mem",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            user_id="alice",
            visibility=Visibility.TEAM,
            uri_path="mem://team/g_erase/shared/a.md",
            text="Alice 负责 AliceOnlyService 与 SharedCorePlatform",
            content_hash="h_ge_a_team",
            attrs={"entity_ids": [ent_a_solo_team.id, ent_shared_team.id]},
        ),
        deterministic_embed("AliceOnlyService SharedCorePlatform", dim),
    )
    await repo.upsert_memory(
        e_bob,
        MemoryItem(
            id="ge_b_team_1",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            user_id="bob",
            visibility=Visibility.TEAM,
            uri_path="mem://team/g_erase/shared/b1.md",
            text="Bob 维护 SharedCorePlatform 节点一",
            content_hash="h_ge_b1",
            attrs={"entity_ids": [ent_shared_team.id]},
        ),
        deterministic_embed("Bob SharedCorePlatform 1", dim),
    )
    await repo.upsert_memory(
        e_bob,
        MemoryItem(
            id="ge_b_team_2",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            user_id="bob",
            visibility=Visibility.TEAM,
            uri_path="mem://team/g_erase/shared/b2.md",
            text="Bob 维护 SharedCorePlatform 节点二",
            content_hash="h_ge_b2",
            attrs={"entity_ids": [ent_shared_team.id]},
        ),
        deterministic_embed("Bob SharedCorePlatform 2", dim),
    )

    # Links: Alice-Alice, Alice-Bob (cross-user), Bob-Bob
    await repo.upsert_memory_link(
        e_alice,
        MemoryLink(
            id="lnk_ge_aa",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            from_memory_id="ge_a_priv_mem",
            to_memory_id="ge_a_team_mem",
            link_type=LinkType.RELATED,
        ),
    )
    await repo.upsert_memory_link(
        e_alice,
        MemoryLink(
            id="lnk_ge_ab",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            from_memory_id="ge_a_team_mem",
            to_memory_id="ge_b_team_1",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_shared_team.id,
        ),
    )
    await repo.upsert_memory_link(
        e_bob,
        MemoryLink(
            id="lnk_ge_bb",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            from_memory_id="ge_b_team_1",
            to_memory_id="ge_b_team_2",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_shared_team.id,
        ),
    )
    # Surviving-memories link tagged with Alice's PRIVATE entity_id MUST also be wiped when
    # Alice is erased (even though neither endpoint belongs to Alice)!
    await repo.upsert_memory_link(
        e_alice,
        MemoryLink(
            id="lnk_ge_bb_priv_ref",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            from_memory_id="ge_b_team_1",
            to_memory_id="ge_b_team_2",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_a_priv.id,
        ),
    )

    # Admin global erase of Alice (space_id=None): wipes team:g_erase Alice links/entities
    # (including lnk_ge_bb_priv_ref referencing ent_a_priv), PRESERVES ent_shared_team & personal!
    admin_ge = await repo.cascade_erase_subject(e_admin, None, "alice")
    assert admin_ge["items"] == 2
    assert admin_ge["memory_links"] == 3  # lnk_ge_aa + lnk_ge_ab + lnk_ge_bb_priv_ref
    assert admin_ge["entities"] == 2  # ent_a_priv + ent_a_solo_team (NOT ent_shared_team!)

    # Zero-memory subject with a private entity referenced by surviving memories' link:
    # erasing that subject MUST wipe BOTH the dangling link and the private entity!
    e_dora = RequestContext(
        tenant_id="tenant_graph_erase", user_id="dora", agent_id="claude", roles=["member"]
    )
    ent_dora_priv = await repo.upsert_entity(
        e_dora,
        EntityRecord(
            id="ent_ge_dora_priv",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            visibility=Visibility.PRIVATE,
            user_id="dora",
            name="DoraZeroMemSecret",
            canonical_name="dorazeromemsecret",
        ),
    )
    await repo.upsert_memory_link(
        e_dora,
        MemoryLink(
            id="lnk_ge_bb_dora_priv",
            tenant_id="tenant_graph_erase",
            space_id="team:g_erase",
            from_memory_id="ge_b_team_1",
            to_memory_id="ge_b_team_2",
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_dora_priv.id,
        ),
    )
    dora_erased = await repo.cascade_erase_subject(e_admin, "team:g_erase", "dora")
    assert dora_erased["items"] == 0
    assert dora_erased["memory_links"] == 1
    assert dora_erased["entities"] == 1
    assert (
        await repo.query_graph(e_dora, "team:g_erase", entity_name="DoraZeroMemSecret")
        == ([], [], [])
    )

    # Bob still sees ent_shared_team, his 2 memories, and lnk_ge_bb; Alice's entities are gone
    bob_ents, bob_links, bob_nodes = await repo.query_graph(e_bob, "team:g_erase", hops=1)
    assert [e.id for e in bob_ents] == [ent_shared_team.id]
    assert [lnk.id for lnk in bob_links] == ["lnk_ge_bb"]
    assert {n.id for n in bob_nodes} == {"ge_b_team_1", "ge_b_team_2"}
    assert (
        await repo.query_graph(e_alice, "team:g_erase", entity_name="AlicePrivateSecret")
        == ([], [], [])
    )
    assert (
        await repo.query_graph(e_bob, "team:g_erase", entity_name="AliceOnlyService")
        == ([], [], [])
    )

    # Alice's personal:alice entity & link survived admin global erase!
    ap_ents, ap_links, ap_nodes = await repo.query_graph(e_alice, "personal:alice", hops=1)
    assert [e.id for e in ap_ents] == [ent_a_personal.id]
    assert [lnk.id for lnk in ap_links] == ["lnk_ge_ap"]
    assert {n.id for n in ap_nodes} == {"ge_ap_1", "ge_ap_2"}

    # Now erase Alice's personal:alice and Bob's team:g_erase, then Alice in team:g_erase to
    # wipe the now-unreferenced shared entity -> strictly 0 residue across tenant_graph_erase!
    ap_erased = await repo.cascade_erase_subject(e_alice, "personal:alice", "alice")
    assert ap_erased["items"] == 2
    assert ap_erased["memory_links"] == 1
    assert ap_erased["entities"] == 1
    assert await repo.query_graph(e_alice, "personal:alice") == ([], [], [])

    bob_erased = await repo.cascade_erase_subject(e_bob, "team:g_erase", "bob")
    assert bob_erased["items"] == 2
    assert bob_erased["memory_links"] == 1
    # ent_shared_team had user_id="alice", now unreferenced -> cleaned when alice erased again
    alice_final = await repo.cascade_erase_subject(e_admin, "team:g_erase", "alice")
    assert alice_final["entities"] == 1
    assert await repo.query_graph(e_admin, "team:g_erase") == ([], [], [])


async def assert_dream_consolidation_and_erasure_contract(
    repo: StorageRepository, dim: int
) -> None:
    t1 = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 4, 3, 10, 0, tzinfo=UTC)
    t4 = datetime(2026, 4, 4, 10, 0, tzinfo=UTC)

    alice = RequestContext(
        tenant_id="tenant_dream", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_dream", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    carol = RequestContext(
        tenant_id="tenant_dream", user_id="carol", agent_id="agent_c", roles=["member"]
    )
    dave = RequestContext(
        tenant_id="tenant_dream", user_id="dave", agent_id="agent_d", roles=["member"]
    )
    lead = RequestContext(
        tenant_id="tenant_dream", user_id="lead", agent_id="agent_lead", roles=["member"]
    )
    admin = RequestContext(
        tenant_id="tenant_dream", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_dream_other", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_dream",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
            created_at=t1,
        ),
    )
    await repo.ensure_space(
        bob,
        SpaceRecord(
            id="personal:bob",
            tenant_id="tenant_dream",
            kind=SpaceKind.PERSONAL,
            owner_id="bob",
            created_at=t2,
        ),
    )
    await repo.ensure_space(
        lead,
        SpaceRecord(
            id="team:dream",
            tenant_id="tenant_dream",
            kind=SpaceKind.TEAM,
            owner_id="lead",
            created_at=t3,
        ),
    )
    await repo.ensure_space(
        admin,
        SpaceRecord(
            id="team:dream_admin_only",
            tenant_id="tenant_dream",
            kind=SpaceKind.TEAM,
            owner_id="boss",
            created_at=t4,
        ),
    )
    await repo.ensure_space(
        other_tenant_admin,
        SpaceRecord(
            id="team:other_dream",
            tenant_id="tenant_dream_other",
            kind=SpaceKind.TEAM,
            owner_id="boss",
            created_at=t4,
        ),
    )

    # ACL grants on team:dream
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_alice_shared",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="mem://team/dream/shared/",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_alice_fin",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="mem://team/dream/finance/",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_bob_read",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="mem://team/dream/shared/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_carol_trap",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="mem://team/dream/fin",
            principal_id="carol",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_carol_empty",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="",
            principal_id="carol",
            permission=AclPermission.WRITE,
        ),
    )
    # Dave ONLY has write ACL on the nested observations/ subdir, NOT the parent finance/ bucket
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_dream_dave_obs_only",
            tenant_id="tenant_dream",
            space_id="team:dream",
            resource_uri_prefix="mem://team/dream/finance/observations/",
            principal_id="dave",
            permission=AclPermission.WRITE,
        ),
    )

    src_shared = MemorySource(
        id="src_dream_shared",
        tenant_id="tenant_dream",
        space_id="team:dream",
        subject_id="alice",
        visibility=Visibility.TEAM,
        content="团队工程规范：统一采用 uv 与 PostgreSQL RLS",
        content_hash="h_src_dream_shared",
        operation_id="op_dream_1",
    )
    await repo.save_source(alice, src_shared)

    async def _seed_l1(
        actor: RequestContext,
        item_id: str,
        *,
        space_id: str = "team:dream",
        user_id: str,
        agent_id: str,
        visibility: Visibility,
        uri_path: str,
        text: str,
        recorded_at: datetime,
        source_ids: list[str] | None = None,
        attrs: dict[str, object] | None = None,
    ) -> MemoryItem:
        item = MemoryItem(
            id=item_id,
            tenant_id=actor.tenant_id,
            space_id=space_id,
            user_id=user_id,
            agent_id=agent_id,
            visibility=visibility,
            uri_path=uri_path,
            layer=MemoryLayer.L1_FACT,
            fact_type=FactType.WORLD,
            text=text,
            content_hash=f"h_{item_id}",
            attrs=dict(attrs or {}),
            valid_from=recorded_at,
            recorded_at=recorded_at,
            mentioned_at=recorded_at,
            source_ids=list(source_ids or []),
        )
        return await repo.upsert_memory(actor, item, deterministic_embed(text, dim))

    d_priv_1 = await _seed_l1(
        alice,
        "d_priv_1",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/alice/notes/1.md",
        text="梦境测试：Alice 私有目标一",
        recorded_at=t1,
        attrs={"custom_tag": "keep"},
    )
    d_priv_2 = await _seed_l1(
        alice,
        "d_priv_2",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/alice/notes/2.md",
        text="梦境测试：Alice 私有目标二",
        recorded_at=t2,
    )
    d_priv_inv = await _seed_l1(
        alice,
        "d_priv_inv",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/alice/notes/old.md",
        text="梦境测试：Alice 已失效私有记录",
        recorded_at=t1,
    )
    assert await repo.invalidate_memory(alice, d_priv_inv.id, t2, "stale") is True

    d_agent_1 = await _seed_l1(
        alice,
        "d_agent_1",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.AGENT,
        uri_path="mem://agent/agent_a/notes/1.md",
        text="梦境测试：Agent A 专属笔记",
        recorded_at=t2,
    )
    d_team_alice = await _seed_l1(
        alice,
        "d_team_alice",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.TEAM,
        uri_path="mem://team/dream/shared/a.md",
        text="梦境测试：团队统一采用 uv 管理依赖",
        recorded_at=t2,
        source_ids=[src_shared.id],
    )
    d_team_lead = await _seed_l1(
        lead,
        "d_team_lead",
        user_id="lead",
        agent_id="agent_lead",
        visibility=Visibility.TEAM,
        uri_path="mem://team/dream/shared/lead.md",
        text="梦境测试：团队统一开启 PostgreSQL FORCE RLS",
        recorded_at=t3,
        source_ids=[src_shared.id],
    )
    d_fin_1 = await _seed_l1(
        admin,
        "d_fin_1",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/dream/finance/q1.md",
        text="梦境测试：财务受限预算 Q1",
        recorded_at=t2,
    )
    d_fin_2 = await _seed_l1(
        admin,
        "d_fin_2",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/dream/finance/q2.md",
        text="梦境测试：财务受限预算 Q2",
        recorded_at=t3,
    )
    d_legal_1 = await _seed_l1(
        admin,
        "d_legal_1",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/dream/legal/contract.md",
        text="梦境测试：法务受限合同条款",
        recorded_at=t3,
    )
    d_personal_alice = await _seed_l1(
        alice,
        "d_personal_alice",
        space_id="personal:alice",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/notes/1.md",
        text="梦境测试：Alice 个人空间事实",
        recorded_at=t2,
    )

    # 1. list_active_l1_for_dream: limit validation + 4-tier SQL write ACL isolation
    for bad_limit in (0, -1, True):
        with pytest.raises(ValueError):
            await repo.list_active_l1_for_dream(alice, "team:dream", limit=bad_limit)

    # Admin sees team + all restricted, NEVER Alice's private, NEVER agent_a, NEVER invalidated
    admin_l1 = await repo.list_active_l1_for_dream(admin, "team:dream")
    assert {m.id for m in admin_l1} == {
        d_team_alice.id,
        d_team_lead.id,
        d_fin_1.id,
        d_fin_2.id,
        d_legal_1.id,
    }
    assert await repo.list_active_l1_for_dream(
        admin, "team:dream", visibility=Visibility.PRIVATE
    ) == []
    # Admin cannot see Alice's personal space L1
    assert await repo.list_active_l1_for_dream(admin, "personal:alice") == []
    assert [m.id for m in await repo.list_active_l1_for_dream(alice, "personal:alice")] == [
        d_personal_alice.id
    ]

    # Non-admin space owner (lead) sees team ONLY — ZERO restricted bypass, ZERO private!
    lead_l1 = await repo.list_active_l1_for_dream(lead, "team:dream")
    assert {m.id for m in lead_l1} == {d_team_alice.id, d_team_lead.id}
    assert (
        await repo.list_active_l1_for_dream(lead, "team:dream", visibility=Visibility.RESTRICTED)
        == []
    )

    # Read-only grantee (bob) sees ZERO writable L1 facts in team:dream
    assert await repo.list_active_l1_for_dream(bob, "team:dream") == []

    # Carol (/fin boundary trap + empty prefix) gets ZERO restricted items
    assert (
        await repo.list_active_l1_for_dream(carol, "team:dream", visibility=Visibility.RESTRICTED)
        == []
    )

    # Alice sees her private + agent_a + team + finance restricted (NOT legal, NOT invalidated)
    alice_l1 = await repo.list_active_l1_for_dream(alice, "team:dream")
    assert {m.id for m in alice_l1} == {
        d_priv_1.id,
        d_priv_2.id,
        d_agent_1.id,
        d_team_alice.id,
        d_team_lead.id,
        d_fin_1.id,
        d_fin_2.id,
    }
    assert [
        m.id
        for m in await repo.list_active_l1_for_dream(
            alice, "team:dream", visibility=Visibility.PRIVATE
        )
    ] == [d_priv_2.id, d_priv_1.id]
    assert [
        m.id
        for m in await repo.list_active_l1_for_dream(
            alice, "team:dream", visibility=Visibility.PRIVATE, limit=1
        )
    ] == [d_priv_2.id]
    assert await repo.list_active_l1_for_dream(other_tenant_admin, "team:dream") == []

    # 2. update_memory_decay_weights: validation, no version bump, write ACL enforcement
    assert await repo.update_memory_decay_weights(alice, "team:dream", {}) == 0
    for bad_weight in (0.0, -0.5, 1.01, float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError):
            await repo.update_memory_decay_weights(
                alice, "team:dream", {d_priv_1.id: bad_weight}  # type: ignore[dict-item]
            )

    fp_before = compute_bucket_fingerprint([d_priv_1, d_priv_2])
    updated_alice = await repo.update_memory_decay_weights(
        alice, "team:dream", {d_priv_1.id: 0.75, d_priv_inv.id: 0.5}
    )
    assert updated_alice == 1  # d_priv_inv is invalidated -> skipped
    got_priv_1 = await repo.get_memory(alice, d_priv_1.id)
    assert got_priv_1 is not None
    assert got_priv_1.version == 1
    assert got_priv_1.attrs["decay_weight"] == pytest.approx(0.75)
    assert got_priv_1.attrs["custom_tag"] == "keep"
    assert compute_bucket_fingerprint([got_priv_1, d_priv_2]) == fp_before

    # Admin CANNOT mutate Alice's private decay_weight; lead CANNOT mutate restricted;
    # bob (READ-only) CANNOT mutate team; cross-tenant CANNOT mutate anything.
    assert await repo.update_memory_decay_weights(admin, "team:dream", {d_priv_1.id: 0.25}) == 0
    assert await repo.update_memory_decay_weights(lead, "team:dream", {d_fin_1.id: 0.25}) == 0
    assert await repo.update_memory_decay_weights(bob, "team:dream", {d_team_alice.id: 0.25}) == 0
    assert (
        await repo.update_memory_decay_weights(
            other_tenant_admin, "team:dream", {d_team_alice.id: 0.25}
        )
        == 0
    )
    got_priv_1_after = await repo.get_memory(alice, d_priv_1.id)
    assert got_priv_1_after is not None
    assert got_priv_1_after.attrs["decay_weight"] == pytest.approx(0.75)

    assert (
        await repo.update_memory_decay_weights(
            admin, "team:dream", {d_team_alice.id: 0.88, d_fin_1.id: 0.66}
        )
        == 2
    )
    got_team_a = await repo.get_memory(admin, d_team_alice.id)
    assert got_team_a is not None
    assert got_team_a.version == 1
    assert got_team_a.attrs["decay_weight"] == pytest.approx(0.88)

    # 3. commit_dream_observation: validations, ACL guards, cross-bucket guard, happy path,
    #    same-bucket supersession, and atomic version-drift / invalidation abort
    def _make_obs(
        obs_id: str,
        *,
        tenant_id: str = "tenant_dream",
        space_id: str = "team:dream",
        user_id: str = "alice",
        agent_id: str = "agent_a",
        visibility: Visibility = Visibility.TEAM,
        uri_path: str | None = None,
        layer: MemoryLayer = MemoryLayer.L2_OBSERVATION,
        text: str = "梦境归纳洞察：团队工程规范统一使用 uv 与 PG RLS",
    ) -> MemoryItem:
        resolved_uri = uri_path or build_observation_uri(
            space_id,
            visibility,
            user_id=user_id,
            agent_id=agent_id,
            uri_path="mem://team/dream/shared/a.md",
            obs_id=obs_id,
        )
        return MemoryItem(
            id=obs_id,
            tenant_id=tenant_id,
            space_id=space_id,
            user_id=user_id,
            agent_id=agent_id,
            visibility=visibility,
            uri_path=resolved_uri,
            layer=layer,
            fact_type=FactType.WORLD,
            text=text,
            summary_l0=text[:40],
        )

    obs_vec = deterministic_embed("梦境归纳洞察 团队工程规范", dim)

    # Validation checks (including empty memory_id, invalid expected_parent_versions, empty scope)
    with pytest.raises(ValueError):
        await repo.update_memory_decay_weights(alice, "team:dream", {"": 0.5})
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_bad_tenant", tenant_id="tenant_dream_other"),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1},
            parent_source_pairs=[],
        )
    with pytest.raises(ValueError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_bad_layer", layer=MemoryLayer.L1_FACT),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1},
            parent_source_pairs=[],
        )
    with pytest.raises(ValueError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_bad_dim"),
            [0.1, 0.2],
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1},
            parent_source_pairs=[],
        )
    for bad_epv in ({}, {"": 1}, {d_team_alice.id: 0}, {d_team_alice.id: True}):
        with pytest.raises(ValueError):
            await repo.commit_dream_observation(
                alice,
                _make_obs("obs_bad_parents"),
                obs_vec,
                bucket_scope="team",
                expected_parent_versions=bad_epv,  # type: ignore[arg-type]
                parent_source_pairs=[],
            )

    # Anti-spoofing bucket_scope checks (mismatch AND empty string "")
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_spoof_scope", visibility=Visibility.PRIVATE, user_id="alice"),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_priv_1.id: 1},
            parent_source_pairs=[],
        )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_empty_scope", visibility=Visibility.TEAM),
            obs_vec,
            bucket_scope="",
            expected_parent_versions={d_team_alice.id: 1},
            parent_source_pairs=[],
        )

    # Write ACL checks: admin cannot commit Alice's private; bob (READ) cannot commit team;
    # lead (non-admin owner) & carol (trap) & dave (obs-subdir-only) cannot commit restricted;
    # non-admin cannot commit restricted into non-existent space (no space_row is None bypass);
    # admin cannot commit into Alice's personal space.
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            admin,
            _make_obs("obs_admin_priv", visibility=Visibility.PRIVATE, user_id="alice"),
            obs_vec,
            bucket_scope="user:alice",
            expected_parent_versions={d_priv_1.id: 1},
            parent_source_pairs=[],
        )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            bob,
            _make_obs("obs_bob_team", visibility=Visibility.TEAM, user_id="bob"),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1},
            parent_source_pairs=[],
        )
    fin_obs_uri = build_observation_uri(
        "team:dream",
        Visibility.RESTRICTED,
        user_id="alice",
        agent_id="agent_a",
        uri_path=d_fin_1.uri_path,
        obs_id="obs_fin_denied",
    )
    for denied_actor in (lead, carol, dave, bob):
        with pytest.raises(PermissionError):
            await repo.commit_dream_observation(
                denied_actor,
                _make_obs(
                    f"obs_fin_denied_{denied_actor.user_id}",
                    visibility=Visibility.RESTRICTED,
                    user_id=denied_actor.user_id,
                    uri_path=fin_obs_uri,
                ),
                obs_vec,
                bucket_scope="uri:mem://team/dream/finance",
                expected_parent_versions={d_fin_1.id: 1, d_fin_2.id: 1},
                parent_source_pairs=[],
            )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            _make_obs(
                "obs_ghost_space_restricted",
                space_id="team:nonexistent_space",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/nonexistent/sec/observations/obs_1.md",
            ),
            obs_vec,
            bucket_scope="uri:mem://team/nonexistent/sec",
            expected_parent_versions={"ghost_parent": 1},
            parent_source_pairs=[],
        )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            admin,
            _make_obs(
                "obs_admin_personal",
                space_id="personal:alice",
                visibility=Visibility.TEAM,
                user_id="boss",
            ),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_personal_alice.id: 1},
            parent_source_pairs=[],
        )

    # Cross-bucket parent consolidation forbidden
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_cross_priv_team", visibility=Visibility.TEAM),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1, d_priv_1.id: 1},
            parent_source_pairs=[],
        )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            admin,
            _make_obs(
                "obs_cross_fin_legal",
                visibility=Visibility.RESTRICTED,
                user_id="boss",
                uri_path=fin_obs_uri,
            ),
            obs_vec,
            bucket_scope="uri:mem://team/dream/finance",
            expected_parent_versions={d_fin_1.id: 1, d_legal_1.id: 1},
            parent_source_pairs=[],
        )

    # Happy path: multi-parent sharing SAME source_id succeeds without PK conflict
    obs_team_v1 = await repo.commit_dream_observation(
        alice,
        _make_obs(
            "obs_team_v1",
            visibility=Visibility.TEAM,
            text="梦境归纳洞察：团队统一采用 uv 依赖与 PG RLS",
        ),
        obs_vec,
        bucket_scope="team",
        expected_parent_versions={d_team_alice.id: 1, d_team_lead.id: 1},
        parent_source_pairs=[
            (d_team_alice.id, src_shared.id),
            (d_team_lead.id, src_shared.id),
            (d_team_alice.id, ""),
        ],
    )
    assert obs_team_v1 is not None
    assert obs_team_v1.layer == MemoryLayer.L2_OBSERVATION
    assert obs_team_v1.attrs["bucket_scope"] == "team"
    assert obs_team_v1.attrs["parent_memory_ids"] == sorted([d_team_alice.id, d_team_lead.id])
    assert obs_team_v1.source_ids == [src_shared.id]
    assert [s.id for s in await repo.get_provenance(admin, obs_team_v1.id)] == [src_shared.id]
    revs_v1 = await repo.get_revisions(admin, obs_team_v1.id)
    assert [(r.action, r.reason) for r in revs_v1] == [
        ("dream_consolidate", "dream_consolidation")
    ]
    _, links_v1, _ = await repo.query_graph(admin, "team:dream", memory_id=obs_team_v1.id, hops=1)
    assert {(lnk.from_memory_id, lnk.to_memory_id, lnk.link_type) for lnk in links_v1} == {
        (obs_team_v1.id, d_team_alice.id, LinkType.RELATED),
        (obs_team_v1.id, d_team_lead.id, LinkType.RELATED),
    }

    # Private bucket & Restricted finance bucket (via build_observation_uri) commit cleanly
    obs_priv = await repo.commit_dream_observation(
        alice,
        _make_obs(
            "obs_priv_alice",
            visibility=Visibility.PRIVATE,
            user_id="alice",
            text="梦境归纳洞察：Alice 私有目标汇总",
        ),
        deterministic_embed("梦境归纳洞察 Alice 私有目标汇总", dim),
        bucket_scope="user:alice",
        expected_parent_versions={d_priv_1.id: 1, d_priv_2.id: 1},
        parent_source_pairs=[],
    )
    assert obs_priv is not None
    assert obs_priv.attrs["bucket_scope"] == "user:alice"

    obs_fin = await repo.commit_dream_observation(
        alice,
        _make_obs(
            "obs_fin_v1",
            visibility=Visibility.RESTRICTED,
            user_id="alice",
            uri_path=build_observation_uri(
                "team:dream",
                Visibility.RESTRICTED,
                user_id="alice",
                agent_id="agent_a",
                uri_path=d_fin_1.uri_path,
                obs_id="obs_fin_v1",
            ),
            text="梦境归纳洞察：财务受限预算 Q1+Q2 汇总",
        ),
        deterministic_embed("梦境归纳洞察 财务受限预算汇总", dim),
        bucket_scope="uri:mem://team/dream/finance",
        expected_parent_versions={d_fin_1.id: 1, d_fin_2.id: 1},
        parent_source_pairs=[],
    )
    assert obs_fin is not None
    assert obs_fin.attrs["bucket_scope"] == "uri:mem://team/dream/finance"

    # list_active_l1_for_dream MUST NOT return any L2_observation
    alice_l1_after_obs = await repo.list_active_l1_for_dream(alice, "team:dream")
    assert all(m.layer == MemoryLayer.L1_FACT for m in alice_l1_after_obs)

    # find_active_by_hash MUST ignore L2_observation rows (L1_fact only)
    assert (
        await repo.find_active_by_hash(alice, "team:dream", "alice", obs_team_v1.content_hash)
        is None
    )

    # Supersession: committing obs_team_v2 invalidates obs_team_v1 ONLY,
    # leaving obs_priv & obs_fin active!
    obs_team_v2 = await repo.commit_dream_observation(
        alice,
        _make_obs(
            "obs_team_v2",
            visibility=Visibility.TEAM,
            text="梦境归纳洞察：团队工程规范二次更新",
        ),
        obs_vec,
        bucket_scope="team",
        expected_parent_versions={d_team_alice.id: 1, d_team_lead.id: 1},
        parent_source_pairs=[(d_team_alice.id, src_shared.id)],
        supersede_existing_in_bucket=True,
    )
    assert obs_team_v2 is not None
    old_v1 = await repo.get_memory(admin, obs_team_v1.id)
    assert old_v1 is not None
    assert old_v1.status == MemoryStatus.INVALIDATED
    assert old_v1.valid_to is not None
    assert old_v1.version == 2
    old_v1_revs = await repo.get_revisions(admin, obs_team_v1.id)
    assert (old_v1_revs[-1].action, old_v1_revs[-1].reason) == ("invalidate", "dream_superseded")
    still_priv = await repo.get_memory(alice, obs_priv.id)
    still_fin = await repo.get_memory(alice, obs_fin.id)
    assert still_priv is not None and still_priv.status == MemoryStatus.ACTIVE
    assert still_fin is not None and still_fin.status == MemoryStatus.ACTIVE

    # Concurrency / parent-version-drift barrier: returns None without modifying existing obs!
    assert (
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_abort_missing", visibility=Visibility.TEAM),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1, "missing_parent": 1},
            parent_source_pairs=[],
        )
        is None
    )
    # Bump d_team_alice version (1 -> 2) via reinforce_memory, then commit with stale version=1
    reinforced = await repo.reinforce_memory(alice, d_team_alice.id, [src_shared.id])
    assert reinforced is not None and reinforced.version == 2
    assert (
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_abort_ver_drift", visibility=Visibility.TEAM),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 1, d_team_lead.id: 1},
            parent_source_pairs=[],
        )
        is None
    )
    assert await repo.get_memory(admin, "obs_abort_ver_drift") is None
    # Invalidate d_team_lead, then commit with updated version=2 for d_team_alice -> still aborts!
    assert await repo.invalidate_memory(admin, d_team_lead.id, t4, "parent_gone") is True
    assert (
        await repo.commit_dream_observation(
            alice,
            _make_obs("obs_abort_parent_inv", visibility=Visibility.TEAM),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={d_team_alice.id: 2, d_team_lead.id: 1},
            parent_source_pairs=[],
        )
        is None
    )
    assert await repo.get_memory(admin, "obs_abort_parent_inv") is None
    # Existing active obs_team_v2 was NOT invalidated by any aborted commit!
    still_v2 = await repo.get_memory(admin, obs_team_v2.id)
    assert still_v2 is not None and still_v2.status == MemoryStatus.ACTIVE

    # 4. RecallFilters.layers SQL pushdown in hybrid_search & expand_graph_neighbors
    l2_only_alice = await repo.hybrid_search(
        alice,
        "team:dream",
        "梦境归纳洞察",
        obs_vec,
        top_k=10,
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    assert {m.id for m in l2_only_alice} == {obs_team_v2.id, obs_priv.id, obs_fin.id}

    # Bob (READ on team:dream) sees ONLY obs_team_v2 (never Alice's private or restricted fin!)
    l2_only_bob = await repo.hybrid_search(
        bob,
        "team:dream",
        "梦境归纳洞察",
        obs_vec,
        top_k=10,
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    assert [m.id for m in l2_only_bob] == [obs_team_v2.id]

    l1_only_alice = await repo.hybrid_search(
        alice,
        "team:dream",
        "梦境",
        obs_vec,
        top_k=20,
        filters=RecallFilters(layers=[MemoryLayer.L1_FACT]),
    )
    assert l1_only_alice and all(m.layer == MemoryLayer.L1_FACT for m in l1_only_alice)
    assert obs_team_v2.id not in {m.id for m in l1_only_alice}

    assert (
        await repo.hybrid_search(
            alice,
            "team:dream",
            "梦境",
            obs_vec,
            top_k=10,
            filters=RecallFilters(layers=[]),
        )
        == []
    )
    both_layers_alice = await repo.hybrid_search(
        alice, "team:dream", "梦境", obs_vec, top_k=20, filters=None
    )
    both_layers_set = {m.layer for m in both_layers_alice}
    assert {MemoryLayer.L1_FACT, MemoryLayer.L2_OBSERVATION}.issubset(both_layers_set)

    # expand_graph_neighbors with RecallFilters.layers pushdown
    exp_to_l2 = await repo.expand_graph_neighbors(
        alice,
        "team:dream",
        [d_priv_1.id],
        hops=1,
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    assert [m.id for m, _, _ in exp_to_l2] == [obs_priv.id]

    exp_to_l1 = await repo.expand_graph_neighbors(
        alice,
        "team:dream",
        [obs_priv.id],
        hops=1,
        filters=RecallFilters(layers=[MemoryLayer.L1_FACT]),
    )
    assert {m.id for m, _, _ in exp_to_l1} == {d_priv_1.id, d_priv_2.id}

    assert (
        await repo.expand_graph_neighbors(
            alice,
            "team:dream",
            [d_priv_1.id],
            hops=1,
            filters=RecallFilters(layers=[]),
        )
        == []
    )

    # 5. list_active_spaces_for_dream: tenant, write-ACL, and personal-space isolation
    for bad_lim in (0, -2, True):
        with pytest.raises(ValueError):
            await repo.list_active_spaces_for_dream(alice, limit=bad_lim)

    assert {s.id for s in await repo.list_active_spaces_for_dream(alice)} == {
        "personal:alice",
        "team:dream",
    }
    assert {s.id for s in await repo.list_active_spaces_for_dream(bob)} == {"personal:bob"}
    assert {s.id for s in await repo.list_active_spaces_for_dream(lead)} == {"team:dream"}
    assert {s.id for s in await repo.list_active_spaces_for_dream(admin)} == {
        "team:dream",
        "team:dream_admin_only",
    }
    assert {s.id for s in await repo.list_active_spaces_for_dream(other_tenant_admin)} == {
        "team:other_dream"
    }
    assert len(await repo.list_active_spaces_for_dream(admin, limit=1)) == 1

    # 6. cascade_erase_subject: derived shared L2_observation GDPR closure (zero residue)
    de_admin = RequestContext(
        tenant_id="tenant_dream_erase", user_id="boss", agent_id="claude", roles=["admin"]
    )
    de_alice = RequestContext(
        tenant_id="tenant_dream_erase", user_id="alice", agent_id="claude", roles=["member"]
    )
    de_bob = RequestContext(
        tenant_id="tenant_dream_erase", user_id="bob", agent_id="claude", roles=["member"]
    )
    await repo.ensure_space(
        de_admin,
        SpaceRecord(
            id="team:de_shared",
            tenant_id="tenant_dream_erase",
            kind=SpaceKind.TEAM,
            owner_id="boss",
        ),
    )
    await repo.ensure_space(
        de_alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_dream_erase",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
        ),
    )
    for uid in ("alice", "bob"):
        await repo.grant_acl(
            de_admin,
            AclEntry(
                id=f"acl_de_{uid}",
                tenant_id="tenant_dream_erase",
                space_id="team:de_shared",
                resource_uri_prefix="mem://team/de_shared/",
                principal_id=uid,
                permission=AclPermission.WRITE,
            ),
        )

    src_de_alice = MemorySource(
        id="src_de_alice",
        tenant_id="tenant_dream_erase",
        space_id="team:de_shared",
        subject_id="alice",
        content="Alice 团队架构提案",
        content_hash="h_src_de_alice",
        operation_id="op_de_a",
    )
    src_de_bob_shared = MemorySource(
        id="src_de_bob_shared",
        tenant_id="tenant_dream_erase",
        space_id="team:de_shared",
        subject_id="bob",
        content="Bob 与 Alice 共同会议记录",
        content_hash="h_src_de_bob_shared",
        operation_id="op_de_b",
    )
    await repo.save_source(de_alice, src_de_alice)
    await repo.save_source(de_bob, src_de_bob_shared)

    de_alice_l1 = await _seed_l1(
        de_alice,
        "de_alice_l1",
        space_id="team:de_shared",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/de_shared/alice.md",
        text="Alice 负责缓存层设计",
        recorded_at=t1,
        source_ids=[src_de_alice.id],
    )
    de_bob_l1_a = await _seed_l1(
        de_bob,
        "de_bob_l1_a",
        space_id="team:de_shared",
        user_id="bob",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/de_shared/bob_a.md",
        text="Bob 负责数据库索引设计",
        recorded_at=t1,
        source_ids=[src_de_bob_shared.id],
    )
    de_bob_l1_b = await _seed_l1(
        de_bob,
        "de_bob_l1_b",
        space_id="team:de_shared",
        user_id="bob",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/de_shared/bob_b.md",
        text="Bob 负责监控告警设计",
        recorded_at=t2,
        source_ids=[src_de_bob_shared.id],
    )
    de_alice_personal_l1 = await _seed_l1(
        de_alice,
        "de_alice_personal_l1",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/notes/1.md",
        text="Alice 个人私密笔记",
        recorded_at=t1,
    )
    obs_de_alice_personal = await repo.commit_dream_observation(
        de_alice,
        MemoryItem(
            id="obs_de_alice_personal",
            tenant_id="tenant_dream_erase",
            space_id="personal:alice",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path=build_observation_uri(
                "personal:alice",
                Visibility.PRIVATE,
                user_id="alice",
                agent_id="claude",
                uri_path=de_alice_personal_l1.uri_path,
                obs_id="obs_de_alice_personal",
            ),
            layer=MemoryLayer.L2_OBSERVATION,
            text="Alice 个人观察摘要",
        ),
        deterministic_embed("Alice 个人观察摘要", dim),
        bucket_scope="user:alice",
        expected_parent_versions={de_alice_personal_l1.id: 1},
        parent_source_pairs=[],
    )
    assert obs_de_alice_personal is not None

    # Shared team observations authored by BOB referencing Alice + Bob:
    # v1 stores Alice's parent_memory_id in memory_provenance (superseded by v2);
    # v2 shares ONLY src_de_bob_shared with Bob first so Alice's parent lives ONLY in
    # attrs["parent_memory_ids"] (proving BOTH GDPR closure branches wipe derived observations!).
    obs_de_shared_v1 = await repo.commit_dream_observation(
        de_bob,
        MemoryItem(
            id="obs_de_shared_v1",
            tenant_id="tenant_dream_erase",
            space_id="team:de_shared",
            user_id="bob",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/de_shared/observations/obs_de_shared_v1.md",
            layer=MemoryLayer.L2_OBSERVATION,
            text="共享团队观察 v1：缓存与索引协作",
        ),
        deterministic_embed("共享团队观察 缓存与索引协作", dim),
        bucket_scope="team",
        expected_parent_versions={de_alice_l1.id: 1, de_bob_l1_a.id: 1},
        parent_source_pairs=[(de_alice_l1.id, src_de_alice.id)],
    )
    assert obs_de_shared_v1 is not None

    obs_de_shared_v2 = await repo.commit_dream_observation(
        de_bob,
        MemoryItem(
            id="obs_de_shared_v2",
            tenant_id="tenant_dream_erase",
            space_id="team:de_shared",
            user_id="bob",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/de_shared/observations/obs_de_shared_v2.md",
            layer=MemoryLayer.L2_OBSERVATION,
            text="共享团队观察 v2：缓存与索引协作升级",
        ),
        deterministic_embed("共享团队观察 缓存与索引协作", dim),
        bucket_scope="team",
        expected_parent_versions={de_alice_l1.id: 1, de_bob_l1_a.id: 1},
        parent_source_pairs=[
            (de_bob_l1_a.id, src_de_bob_shared.id),
            (de_alice_l1.id, src_de_bob_shared.id),
        ],
        supersede_existing_in_bucket=True,
    )
    assert obs_de_shared_v2 is not None

    # Bob-only observation (does NOT reference Alice) in team:de_shared with supersede=False
    obs_de_bob_only = await repo.commit_dream_observation(
        de_bob,
        MemoryItem(
            id="obs_de_bob_only",
            tenant_id="tenant_dream_erase",
            space_id="team:de_shared",
            user_id="bob",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/de_shared/observations/obs_de_bob_only.md",
            layer=MemoryLayer.L2_OBSERVATION,
            text="Bob 独立观察：数据库索引与监控告警",
        ),
        deterministic_embed("Bob 独立观察 数据库索引与监控告警", dim),
        bucket_scope="team",
        expected_parent_versions={de_bob_l1_a.id: 1, de_bob_l1_b.id: 1},
        parent_source_pairs=[(de_bob_l1_a.id, src_de_bob_shared.id)],
        supersede_existing_in_bucket=False,
    )
    assert obs_de_bob_only is not None

    # Admin global erase of Alice wipes de_alice_l1 + BOTH derived shared observations
    # (obs_de_shared_v1 & obs_de_shared_v2 owned by Bob!), while preserving Bob's L1 facts,
    # Bob's solo observation, AND Alice's personal:alice space!
    erased_alice_shared = await repo.cascade_erase_subject(de_admin, None, "alice")
    assert erased_alice_shared["items"] == 3  # de_alice_l1 + obs_de_shared_v1 + obs_de_shared_v2
    assert erased_alice_shared["sources"] == 1
    assert await repo.get_memory(de_admin, de_alice_l1.id) is None
    assert await repo.get_memory(de_admin, obs_de_shared_v1.id) is None
    assert await repo.get_memory(de_admin, obs_de_shared_v2.id) is None
    assert await repo.get_revisions(de_admin, obs_de_shared_v2.id) == []
    assert await repo.get_provenance(de_admin, obs_de_shared_v2.id) == []

    # Bob's L1 facts & Bob-only observation survive untouched
    assert await repo.get_memory(de_bob, de_bob_l1_a.id) is not None
    assert await repo.get_memory(de_bob, de_bob_l1_b.id) is not None
    assert await repo.get_memory(de_bob, obs_de_bob_only.id) is not None
    bob_l2_hits = await repo.hybrid_search(
        de_bob,
        "team:de_shared",
        "观察",
        deterministic_embed("共享团队观察 缓存与索引协作", dim),
        top_k=10,
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    assert [m.id for m in bob_l2_hits] == [obs_de_bob_only.id]

    # Alice's personal:alice items survived admin global erase
    assert await repo.get_memory(de_alice, de_alice_personal_l1.id) is not None
    assert await repo.get_memory(de_alice, obs_de_alice_personal.id) is not None

    # Clean up remaining personal:alice and Bob so tenant_dream_erase ends with strictly 0 residue
    erased_alice_personal = await repo.cascade_erase_subject(de_alice, "personal:alice", "alice")
    assert erased_alice_personal["items"] == 2
    erased_bob_shared = await repo.cascade_erase_subject(de_bob, "team:de_shared", "bob")
    assert erased_bob_shared["items"] == 3  # de_bob_l1_a + de_bob_l1_b + obs_de_bob_only
    assert erased_bob_shared["sources"] == 1
    assert await repo.list_by_uri(de_admin, "team:de_shared", "mem://") == []
    assert await repo.query_graph(de_admin, "team:de_shared") == ([], [], [])

    # 7. Critical #1 parity: SpaceRecord(id="personal", kind=TEAM) denies unauthorized Bob;
    #    SpaceRecord(id="personal:shared", kind=TEAM) allows authorized WRITE grantee Alice.
    p_team_owner = RequestContext(
        tenant_id="tenant_personal_parity", user_id="alice", agent_id="claude", roles=["member"]
    )
    p_team_bob = RequestContext(
        tenant_id="tenant_personal_parity", user_id="bob", agent_id="claude", roles=["member"]
    )
    p_team_boss = RequestContext(
        tenant_id="tenant_personal_parity", user_id="boss", agent_id="claude", roles=["admin"]
    )
    await repo.ensure_space(
        p_team_owner,
        SpaceRecord(
            id="personal",
            tenant_id="tenant_personal_parity",
            kind=SpaceKind.TEAM,
            owner_id="alice",
            default_visibility=Visibility.TEAM,
        ),
    )
    await repo.ensure_space(
        p_team_boss,
        SpaceRecord(
            id="personal:shared",
            tenant_id="tenant_personal_parity",
            kind=SpaceKind.TEAM,
            owner_id="boss",
            default_visibility=Visibility.TEAM,
        ),
    )
    await repo.grant_acl(
        p_team_boss,
        AclEntry(
            id="acl_personal_shared_alice",
            tenant_id="tenant_personal_parity",
            space_id="personal:shared",
            resource_uri_prefix="mem://",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    pt_item = await _seed_l1(
        p_team_owner,
        "pt_personal_team_1",
        space_id="personal",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/personal/f1.md",
        text="Named personal space with TEAM kind",
        recorded_at=t1,
    )
    ps_item = await _seed_l1(
        p_team_boss,
        "ps_shared_team_1",
        space_id="personal:shared",
        user_id="boss",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/personal/shared/f1.md",
        text="Named personal:shared space with TEAM kind",
        recorded_at=t1,
    )
    # Unauthorized Bob MUST NOT list, decay-update, or commit into SpaceRecord(id="personal", TEAM)
    assert await repo.list_active_l1_for_dream(p_team_bob, "personal") == []
    assert (
        await repo.update_memory_decay_weights(p_team_bob, "personal", {pt_item.id: 0.7}) == 0
    )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            p_team_bob,
            MemoryItem(
                id="obs_bob_personal_team_denied",
                tenant_id="tenant_personal_parity",
                space_id="personal",
                user_id="bob",
                agent_id="claude",
                visibility=Visibility.TEAM,
                uri_path="mem://team/personal/observations/obs_bob_personal_team_denied.md",
                layer=MemoryLayer.L2_OBSERVATION,
                text="Unauthorized observation",
            ),
            obs_vec,
            bucket_scope="team",
            expected_parent_versions={pt_item.id: 1},
            parent_source_pairs=[],
        )
    # Authorized WRITE grantee Alice CAN list, decay-update, and commit into personal:shared (TEAM)
    assert [m.id for m in await repo.list_active_l1_for_dream(p_team_owner, "personal:shared")] == [
        ps_item.id
    ]
    assert (
        await repo.update_memory_decay_weights(p_team_owner, "personal:shared", {ps_item.id: 0.8})
        == 1
    )
    ps_obs = await repo.commit_dream_observation(
        p_team_owner,
        MemoryItem(
            id="obs_alice_personal_shared_ok",
            tenant_id="tenant_personal_parity",
            space_id="personal:shared",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/personal/shared/observations/obs_alice_personal_shared_ok.md",
            layer=MemoryLayer.L2_OBSERVATION,
            text="Authorized observation in personal:shared TEAM space",
        ),
        obs_vec,
        bucket_scope="team",
        expected_parent_versions={ps_item.id: 1},
        parent_source_pairs=[],
    )
    assert ps_obs is not None

    # 8. Important #3: GDPR source-backed derived L2_observation closure when subject has 0 items
    src_only_alice = MemorySource(
        id="src_only_alice_dedup",
        tenant_id="tenant_dream_erase",
        space_id="team:de_shared",
        subject_id="alice",
        content="Alice 曾贡献后被合并的原始来源",
        content_hash="h_src_only_alice_dedup",
        operation_id="op_src_only_a",
    )
    await repo.save_source(de_alice, src_only_alice)
    bob_survivor = await _seed_l1(
        de_bob,
        "bob_surv_l1",
        space_id="team:de_shared",
        user_id="bob",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/de_shared/bob_surv.md",
        text="Bob 合并保留的团队事实",
        recorded_at=t1,
        source_ids=[src_only_alice.id],
    )
    # Bob's observation cites ONLY bob_survivor in parent_memory_ids, while carrying src_only_alice
    # in memory_provenance (and Alice has ZERO memory_items left in team:de_shared!).
    obs_src_linked = await repo.commit_dream_observation(
        de_bob,
        MemoryItem(
            id="obs_bob_src_linked",
            tenant_id="tenant_dream_erase",
            space_id="team:de_shared",
            user_id="bob",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/de_shared/observations/obs_bob_src_linked.md",
            layer=MemoryLayer.L2_OBSERVATION,
            text="由 Bob 保留事实与 Alice 原始来源合并衍生的观察",
        ),
        obs_vec,
        bucket_scope="team",
        expected_parent_versions={bob_survivor.id: 1},
        parent_source_pairs=[(bob_survivor.id, src_only_alice.id)],
    )
    assert obs_src_linked is not None
    erased_src_only = await repo.cascade_erase_subject(de_admin, "team:de_shared", "alice")
    assert erased_src_only["items"] == 1  # obs_bob_src_linked wiped despite 0 Alice L1 items!
    assert erased_src_only["sources"] == 1
    assert await repo.get_memory(de_admin, obs_src_linked.id) is None
    assert await repo.get_memory(de_bob, bob_survivor.id) is not None
    await repo.cascade_erase_subject(de_bob, "team:de_shared", "bob")


async def assert_reflect_provenance_acl_and_erasure_contract(
    repo: StorageRepository, dim: int
) -> None:
    """v0.3-M3 contract: SQL-pushed get_provenance source ACL, restricted write ACL, & GDPR."""
    alice = RequestContext(
        tenant_id="tenant_m3_sec", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_m3_sec", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    carol = RequestContext(
        tenant_id="tenant_m3_sec", user_id="carol", agent_id="agent_c", roles=["member"]
    )
    owner = RequestContext(
        tenant_id="tenant_m3_sec", user_id="owner_u", agent_id="agent_o", roles=["owner"]
    )
    admin = RequestContext(
        tenant_id="tenant_m3_sec", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )

    await repo.ensure_space(
        owner,
        SpaceRecord(
            id="team:m3_acl",
            tenant_id="tenant_m3_sec",
            kind=SpaceKind.TEAM,
            owner_id="owner_u",
            default_visibility=Visibility.TEAM,
        ),
    )
    # Alice holds leaf-only READ on sec/a.md
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_m3_alice_leaf",
            tenant_id="tenant_m3_sec",
            space_id="team:m3_acl",
            resource_uri_prefix="mem://team/m3_acl/sec/a.md",
            principal_id="alice",
            permission=AclPermission.READ,
        ),
    )
    # Bob holds leaf-only WRITE on sec/my_note.md (NOT directory sec/)
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_m3_bob_leaf_w",
            tenant_id="tenant_m3_sec",
            space_id="team:m3_acl",
            resource_uri_prefix="mem://team/m3_acl/sec/my_note.md",
            principal_id="bob",
            permission=AclPermission.WRITE,
        ),
    )
    # Carol holds directory WRITE on mem://team/m3_acl/sec/
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_m3_carol_dir_w",
            tenant_id="tenant_m3_sec",
            space_id="team:m3_acl",
            resource_uri_prefix="mem://team/m3_acl/sec/",
            principal_id="carol",
            permission=AclPermission.WRITE,
        ),
    )
    # Space owner holds READ-only on sec/ (must fail restricted write check)
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_m3_owner_sec_r",
            tenant_id="tenant_m3_sec",
            space_id="team:m3_acl",
            resource_uri_prefix="mem://team/m3_acl/sec/",
            principal_id="owner_u",
            permission=AclPermission.READ,
        ),
    )

    # 1. SQL-pushed 4-tier source ACL in get_provenance
    src_sec_a = MemorySource(
        id="src_m3_sec_a",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        subject_id="boss",
        agent_id="agent_admin",
        content="Authorized sec/a.md source",
        content_hash="h_m3_sec_a",
        visibility=Visibility.RESTRICTED,
        uri_hint="mem://team/m3_acl/sec/a.md",
    )
    src_sec_b = MemorySource(
        id="src_m3_sec_b",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        subject_id="boss",
        agent_id="agent_admin",
        content="Sibling leaf sec/b.md secret source",
        content_hash="h_m3_sec_b",
        visibility=Visibility.RESTRICTED,
        uri_hint="mem://team/m3_acl/sec/b.md",
    )
    src_legal = MemorySource(
        id="src_m3_legal",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        subject_id="boss",
        agent_id="agent_admin",
        content="Cross-bucket legal/contract.md secret source",
        content_hash="h_m3_legal",
        visibility=Visibility.RESTRICTED,
        uri_hint="mem://team/m3_acl/legal/contract.md",
    )
    src_alice_priv = MemorySource(
        id="src_m3_alice_priv",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        subject_id="alice",
        agent_id="agent_a",
        content="Alice private raw source",
        content_hash="h_m3_alice_priv",
        visibility=Visibility.PRIVATE,
    )
    for src in (src_sec_a, src_sec_b, src_legal, src_alice_priv):
        await repo.save_source(admin, src)

    sec_item = MemoryItem(
        id="mem_m3_sec_a",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        user_id="boss",
        agent_id="agent_admin",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://team/m3_acl/sec/a.md",
        text="Restricted sec/a fact",
        content_hash="h_mem_m3_sec_a",
        source_ids=[src_sec_a.id],
    )
    await repo.upsert_memory(admin, sec_item, deterministic_embed(sec_item.text, dim))
    await repo.reinforce_memory(
        admin, sec_item.id, [src_sec_b.id, src_legal.id, src_alice_priv.id]
    )

    # Alice (leaf READ on sec/a.md) sees sec/a.md + own private source, NEVER sec/b.md or legal/!
    alice_prov_ids = {s.id for s in await repo.get_provenance(alice, sec_item.id)}
    assert src_sec_a.id in alice_prov_ids
    assert src_alice_priv.id in alice_prov_ids
    assert src_sec_b.id not in alice_prov_ids
    assert src_legal.id not in alice_prov_ids

    # Carol (dir WRITE on sec/) sees sec/a.md & sec/b.md, NEVER legal/ or Alice's private source!
    carol_prov_ids = {s.id for s in await repo.get_provenance(carol, sec_item.id)}
    assert {src_sec_a.id, src_sec_b.id} == carol_prov_ids

    # Admin sees all restricted sources, NEVER Alice's private source!
    admin_prov_ids = {s.id for s in await repo.get_provenance(admin, sec_item.id)}
    assert {src_sec_a.id, src_sec_b.id, src_legal.id} == admin_prov_ids

    # 2. Exact SQL restricted observation write ACL helper (if present on concrete repo)
    checker = getattr(repo, "assert_restricted_observation_writable", None)
    assert checker is not None
    obs_uri = "mem://team/m3_acl/sec/observations/obs_deadbeef0001.md"
    bucket_scope = "uri:mem://team/m3_acl/sec"
    # Bob with leaf-only WRITE on sec/my_note.md MUST be rejected
    with pytest.raises(PermissionError):
        await checker(bob, "team:m3_acl", obs_uri, bucket_scope)
    # Space owner with READ-only on sec/ MUST be rejected
    with pytest.raises(PermissionError):
        await checker(owner, "team:m3_acl", obs_uri, bucket_scope)
    # Carol with dir WRITE on sec/ succeeds (even if sec/ has 0 L1 facts in a clean bucket)
    await checker(carol, "team:m3_acl", obs_uri, bucket_scope)
    await checker(admin, "team:m3_acl", obs_uri, bucket_scope)

    # 3. GDPR closure for attrs_json.derived_from_subjects (0 subject items & 0 subject sources)
    bob_own_l1 = MemoryItem(
        id="mem_m3_bob_l1",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        user_id="bob",
        agent_id="agent_b",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/bob/own_l1.md",
        layer=MemoryLayer.L1_FACT,
        text="Bob independent private L1 fact",
        content_hash="h_m3_bob_l1",
    )
    bob_derived_obs = MemoryItem(
        id="obs_m3_bob_from_alice",
        tenant_id="tenant_m3_sec",
        space_id="team:m3_acl",
        user_id="bob",
        agent_id="agent_b",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/bob/observations/obs_m3_bob_from_alice.md",
        layer=MemoryLayer.L2_OBSERVATION,
        text="Bob private observation derived from Alice sourceless slot",
        content_hash="h_m3_bob_obs",
        attrs={"bucket_scope": "user:bob", "derived_from_subjects": ["alice"]},
    )
    for it in (bob_own_l1, bob_derived_obs):
        await repo.upsert_memory(bob, it, deterministic_embed(it.text, dim))

    erased = await repo.cascade_erase_subject(admin, "team:m3_acl", "alice")
    assert erased["items"] == 1
    assert await repo.get_memory(bob, bob_derived_obs.id) is None
    assert await repo.get_memory(bob, bob_own_l1.id) is not None

    # Clean up remaining tenant_m3_sec rows
    await repo.cascade_erase_subject(bob, "team:m3_acl", "bob")
    await repo.cascade_erase_subject(admin, "team:m3_acl", "boss")


async def assert_v10_subject_keys_and_cold_archive_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Verify v1.0-M1 subject_keys, cold_archive_blobs, concurrency guards, and 13-table erasure."""
    del dim
    now = datetime.now(UTC)
    old_ts = now - timedelta(days=45)

    alice = RequestContext(
        tenant_id="tenant_v10_archive", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="tenant_v10_archive", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    owner_u = RequestContext(
        tenant_id="tenant_v10_archive", user_id="owner_u", agent_id="agent_o", roles=["owner"]
    )
    admin = RequestContext(
        tenant_id="tenant_v10_archive", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant_admin = RequestContext(
        tenant_id="tenant_v10_other", user_id="mallory", agent_id="agent_m", roles=["admin"]
    )

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id="tenant_v10_archive",
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
            default_visibility=Visibility.PRIVATE,
        ),
    )
    await repo.ensure_space(
        owner_u,
        SpaceRecord(
            id="team:archive_eng",
            tenant_id="tenant_v10_archive",
            kind=SpaceKind.TEAM,
            owner_id="owner_u",
            default_visibility=Visibility.TEAM,
        ),
    )
    # Give Bob explicit WRITE ACL on team:archive_eng (still NOT owner/admin!)
    await repo.grant_acl(
        owner_u,
        AclEntry(
            id="acl_v10_bob_w",
            tenant_id="tenant_v10_archive",
            space_id="team:archive_eng",
            resource_uri_prefix="mem://",
            principal_id="bob",
            permission=AclPermission.WRITE,
        ),
    )

    # 1. subject_keys lifecycle: tenant isolation, zero-plaintext hash lookup, destroy & rotation
    alice_hash = compute_subject_key_hash("tenant_v10_archive", "alice")
    bob_hash = compute_subject_key_hash("tenant_v10_archive", "bob")
    assert "alice" not in alice_hash

    assert await repo.get_active_subject_key(alice, "alice") is None

    k1 = SubjectKeyRecord(
        id="skey_alice_v1",
        tenant_id="tenant_v10_archive",
        subject_id_hash=alice_hash,
        key_version=1,
        kms_provider="local",
        kek_id="master-v1",
        wrapped_dek="d3JhcHBlZF9kZWtfMQ==",
        dek_nonce="bm9uY2VfMTIzNDU2",
    )
    with pytest.raises(PermissionError):
        await repo.create_subject_key(other_tenant_admin, k1)

    stored_k1 = await repo.create_subject_key(alice, k1)
    assert stored_k1.id == "skey_alice_v1"
    assert stored_k1.key_version == 1
    assert stored_k1.status == SubjectKeyStatus.ACTIVE

    active_k1 = await repo.get_active_subject_key(alice, "alice")
    assert active_k1 is not None and active_k1.id == "skey_alice_v1"
    fetched_k1 = await repo.get_subject_key_by_id(alice, "skey_alice_v1")
    assert fetched_k1 is not None and fetched_k1.wrapped_dek == "d3JhcHBlZF9kZWtfMQ=="
    # Cross-tenant lookup returns None
    assert await repo.get_active_subject_key(other_tenant_admin, "alice") is None
    assert await repo.get_subject_key_by_id(other_tenant_admin, "skey_alice_v1") is None

    # Unauthorized non-admin cannot destroy another user's key
    with pytest.raises(PermissionError):
        await repo.destroy_subject_keys(bob, "alice")

    # Destroy v1 -> zeroed wrapped_dek/dek_nonce, status='destroyed', idempotent repeat
    assert await repo.destroy_subject_keys(alice, "alice") == 1
    assert await repo.destroy_subject_keys(alice, "alice") == 0
    assert await repo.get_active_subject_key(alice, "alice") is None
    destroyed_k1 = await repo.get_subject_key_by_id(alice, "skey_alice_v1")
    assert destroyed_k1 is not None
    assert destroyed_k1.status == SubjectKeyStatus.DESTROYED
    assert destroyed_k1.wrapped_dek == ""
    assert destroyed_k1.dek_nonce == ""
    assert destroyed_k1.destroyed_at is not None

    # Creating a new key after destruction auto-increments key_version -> 2
    k2 = SubjectKeyRecord(
        id="skey_alice_v2",
        tenant_id="tenant_v10_archive",
        subject_id_hash=alice_hash,
        key_version=1,  # repo must auto-bump to 2
        kms_provider="local",
        kek_id="master-v1",
        wrapped_dek="d3JhcHBlZF9kZWtfMg==",
        dek_nonce="bm9uY2VfMjM0NTY3",
    )
    stored_k2 = await repo.create_subject_key(alice, k2)
    assert stored_k2.id == "skey_alice_v2"
    assert stored_k2.key_version == 2
    assert stored_k2.status == SubjectKeyStatus.ACTIVE
    still_destroyed_k1 = await repo.get_subject_key_by_id(alice, "skey_alice_v1")
    assert still_destroyed_k1 is not None
    assert still_destroyed_k1.status == SubjectKeyStatus.DESTROYED

    # Bob's own active key (control group)
    bob_key = await repo.create_subject_key(
        bob,
        SubjectKeyRecord(
            id="skey_bob_v1",
            tenant_id="tenant_v10_archive",
            subject_id_hash=bob_hash,
            kms_provider="local",
            kek_id="master-v1",
            wrapped_dek="Ym9iX3dyYXBwZWRfZGVr",
            dek_nonce="Ym9iX25vbmNlXzEyMw==",
        ),
    )
    assert bob_key.key_version == 1

    # 2. list_archivable_sources authorization and filtering
    with pytest.raises(PermissionError):
        await repo.list_archivable_sources(bob, "team:archive_eng")
    with pytest.raises(PermissionError):
        await repo.list_archivable_sources(admin, "personal:alice")
    with pytest.raises(PermissionError):
        await repo.list_archivable_sources(other_tenant_admin, "personal:alice")

    src_pending = MemorySource(
        id="src_v10_pending",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="alice",
        kind="conversation",
        content="Pending source never archivable",
        content_hash=hashlib.md5(b"Pending source never archivable").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.PENDING,
        created_at=old_ts,
        occurred_at=old_ts,
    )
    src_old_conv = MemorySource(
        id="src_v10_old_conv",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="alice",
        kind="conversation",
        content="Old team conversation body for cold archive",
        content_hash=hashlib.md5(b"Old team conversation body for cold archive").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        metadata={"origin": "slack"},
        created_at=old_ts,
        occurred_at=old_ts,
    )
    src_new_conv = MemorySource(
        id="src_v10_new_conv",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="bob",
        kind="conversation",
        content="Fresh conversation from Bob",
        content_hash=hashlib.md5(b"Fresh conversation from Bob").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        created_at=now,
        occurred_at=now,
    )
    src_new_tool = MemorySource(
        id="src_v10_new_tool",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="bob",
        kind="tool_log",
        content="Large pytest output log " * 50,
        content_hash=hashlib.md5(("Large pytest output log " * 50).encode()).hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        metadata={"offloaded": True, "offload_uri": "mem://team/archive_eng/refs/src_v10_new_tool.md"},
        created_at=now,
        occurred_at=now,
    )
    meta_offload_body = "Metadata-flagged offloaded conversation " * 20
    src_meta_offload = MemorySource(
        id="src_v10_meta_offload",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="alice",
        kind="conversation",
        content=meta_offload_body,
        content_hash=hashlib.md5(meta_offload_body.encode()).hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        metadata={"offloaded": True},
        created_at=now,
        occurred_at=now,
    )
    src_personal_alice = MemorySource(
        id="src_v10_personal_alice",
        tenant_id="tenant_v10_archive",
        space_id="personal:alice",
        subject_id="alice",
        kind="conversation",
        content="Alice private personal diary entry",
        content_hash=hashlib.md5(b"Alice private personal diary entry").hexdigest(),
        visibility=Visibility.PRIVATE,
        extract_status=ExtractStatus.DONE,
        created_at=old_ts,
        occurred_at=old_ts,
    )

    for s in (
        src_pending,
        src_old_conv,
        src_new_conv,
        src_new_tool,
        src_meta_offload,
    ):
        await repo.save_source(owner_u, s)
    await repo.save_source(alice, src_personal_alice)

    # older_than_days=30, include_offloaded=False -> ONLY src_old_conv
    only_old = await repo.list_archivable_sources(
        owner_u, "team:archive_eng", older_than_days=30, include_offloaded=False, limit=50
    )
    assert [s.id for s in only_old] == ["src_v10_old_conv"]

    # older_than_days=30, include_offloaded=True -> old_conv + tool_log + metadata offloaded
    old_and_offload = await repo.list_archivable_sources(
        admin, "team:archive_eng", older_than_days=30, include_offloaded=True, limit=50
    )
    assert {s.id for s in old_and_offload} == {
        "src_v10_old_conv",
        "src_v10_new_tool",
        "src_v10_meta_offload",
    }

    # older_than_days=0 -> all 4 done sources (never pending!)
    all_done = await repo.list_archivable_sources(
        owner_u, "team:archive_eng", older_than_days=0, include_offloaded=True, limit=50
    )
    assert {s.id for s in all_done} == {
        "src_v10_old_conv",
        "src_v10_new_conv",
        "src_v10_new_tool",
        "src_v10_meta_offload",
    }
    assert len(await repo.list_archivable_sources(owner_u, "team:archive_eng", limit=1)) == 1

    # 3. mark_source_archived: auth, concurrent erasure guard, metadata merge & content_hash intact
    missing_blob = ColdArchiveBlob(
        source_id="src_v10_concurrently_erased",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="alice",
        object_key="memohub/t/sp/h/missing.mha1",
        archive_uri="s3://bucket/memohub/t/sp/h/missing.mha1",
        key_id="skey_alice_v2",
        ciphertext_sha256="a" * 64,
        plaintext_sha256="b" * 64,
        plaintext_bytes=10,
        ciphertext_bytes=42,
    )
    with pytest.raises(PermissionError):
        await repo.mark_source_archived(other_tenant_admin, missing_blob, placeholder="[ARCHIVED]")
    with pytest.raises(PermissionError):
        await repo.mark_source_archived(bob, missing_blob, placeholder="[ARCHIVED]")
    assert (
        await repo.mark_source_archived(
            owner_u,
            missing_blob.model_copy(update={"key_id": "skey_never_persisted_on_erased_src"}),
            placeholder="[ARCHIVED:src_v10_concurrently_erased]",
            new_subject_key=SubjectKeyRecord(
                id="skey_never_persisted_on_erased_src",
                tenant_id="tenant_v10_archive",
                subject_id_hash=alice_hash,
                key_version=99,
                kms_provider="local",
                kek_id="master-v1",
                wrapped_dek="bmV2ZXI=",
                dek_nonce="bm9uY2U=",
            ),
        )
        is False
    )
    assert await repo.get_cold_archive_blobs(owner_u, ["src_v10_concurrently_erased"]) == {}
    assert (
        await repo.get_subject_key_by_id(owner_u, "skey_never_persisted_on_erased_src") is None
    )

    blob_alice_team = ColdArchiveBlob(
        source_id="src_v10_old_conv",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="alice",
        object_key=f"memohub/tenant_v10_archive/team%3Aarchive_eng/{alice_hash}/src_v10_old_conv.mha1",
        archive_uri=f"s3://memohub-test/memohub/tenant_v10_archive/team%3Aarchive_eng/{alice_hash}/src_v10_old_conv.mha1",
        key_id="skey_alice_v2",
        ciphertext_sha256="1" * 64,
        plaintext_sha256="2" * 64,
        plaintext_bytes=len(src_old_conv.content.encode("utf-8")),
        ciphertext_bytes=len(src_old_conv.content.encode("utf-8")) + 32,
    )
    blob_bob_team = ColdArchiveBlob(
        source_id="src_v10_new_tool",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="bob",
        object_key=f"memohub/tenant_v10_archive/team%3Aarchive_eng/{bob_hash}/src_v10_new_tool.mha1",
        archive_uri=f"s3://memohub-test/memohub/tenant_v10_archive/team%3Aarchive_eng/{bob_hash}/src_v10_new_tool.mha1",
        key_id="skey_bob_v1",
        ciphertext_sha256="3" * 64,
        plaintext_sha256="4" * 64,
        plaintext_bytes=len(src_new_tool.content.encode("utf-8")),
        ciphertext_bytes=len(src_new_tool.content.encode("utf-8")) + 32,
    )
    blob_alice_personal = ColdArchiveBlob(
        source_id="src_v10_personal_alice",
        tenant_id="tenant_v10_archive",
        space_id="personal:alice",
        subject_id="alice",
        object_key=f"memohub/tenant_v10_archive/personal%3Aalice/{alice_hash}/src_v10_personal_alice.mha1",
        archive_uri=f"s3://memohub-test/memohub/tenant_v10_archive/personal%3Aalice/{alice_hash}/src_v10_personal_alice.mha1",
        key_id="skey_alice_v2",
        ciphertext_sha256="5" * 64,
        plaintext_sha256="6" * 64,
        plaintext_bytes=len(src_personal_alice.content.encode("utf-8")),
        ciphertext_bytes=len(src_personal_alice.content.encode("utf-8")) + 32,
    )

    assert (
        await repo.mark_source_archived(
            owner_u, blob_alice_team, placeholder="[ARCHIVED:src_v10_old_conv]"
        )
        is True
    )
    assert (
        await repo.mark_source_archived(
            admin, blob_bob_team, placeholder="[ARCHIVED:src_v10_new_tool]"
        )
        is True
    )
    assert (
        await repo.mark_source_archived(
            alice, blob_alice_personal, placeholder="[ARCHIVED:src_v10_personal_alice]"
        )
        is True
    )

    # Already archived sources are no longer returned by list_archivable_sources
    remaining_archivable = await repo.list_archivable_sources(owner_u, "team:archive_eng")
    assert {s.id for s in remaining_archivable} == {"src_v10_new_conv", "src_v10_meta_offload"}

    # Re-submitting identical content STILL deduplicates via unchanged content_hash,
    # and reflects updated placeholder + merged metadata (preserving origin='slack')!
    dedup_src, created_again = await repo.save_source(
        owner_u, src_old_conv.model_copy(update={"id": "src_v10_old_conv_dup"})
    )
    assert created_again is False
    assert dedup_src.id == "src_v10_old_conv"
    assert dedup_src.content == "[ARCHIVED:src_v10_old_conv]"
    assert dedup_src.content_hash == src_old_conv.content_hash
    assert dedup_src.metadata.get("origin") == "slack"
    assert dedup_src.metadata.get("archived") is True
    assert dedup_src.metadata.get("archive_uri") == blob_alice_team.archive_uri
    assert dedup_src.metadata.get("archive_key_id") == "skey_alice_v2"

    # get_cold_archive_blobs enforces tenant isolation
    found_blobs = await repo.get_cold_archive_blobs(
        owner_u, ["src_v10_old_conv", "src_v10_new_tool", "nonexistent"]
    )
    assert set(found_blobs.keys()) == {"src_v10_old_conv", "src_v10_new_tool"}
    assert found_blobs["src_v10_old_conv"].ciphertext_sha256 == "1" * 64
    assert await repo.get_cold_archive_blobs(other_tenant_admin, ["src_v10_old_conv"]) == {}

    # 4. list_subject_archive_blobs enforces eval_subject_erase_access + personal boundary
    assert await repo.list_subject_archive_blobs(bob, "team:archive_eng", "alice") == []
    assert await repo.list_subject_archive_blobs(admin, "personal:alice", "alice") == []
    admin_alice_blobs = await repo.list_subject_archive_blobs(admin, None, "alice")
    assert [b.source_id for b in admin_alice_blobs] == ["src_v10_old_conv"]
    self_alice_blobs = await repo.list_subject_archive_blobs(alice, None, "alice")
    assert {b.source_id for b in self_alice_blobs} == {
        "src_v10_old_conv",
        "src_v10_personal_alice",
    }

    # 5. 13-table cascade_erase_subject: admin global erase spares personal blob & active key,
    #    then personal erase destroys final blob AND crypto-shreds Alice's active key,
    #    while Bob's blob and active key remain 100% intact.
    admin_erased = await repo.cascade_erase_subject(admin, None, "alice")
    assert admin_erased["archive_blobs"] == 1
    assert admin_erased["destroyed_keys"] == 0  # personal:alice still has an archived blob!
    assert await repo.get_cold_archive_blobs(alice, ["src_v10_old_conv"]) == {}
    assert "src_v10_personal_alice" in await repo.get_cold_archive_blobs(
        alice, ["src_v10_personal_alice"]
    )
    assert await repo.get_active_subject_key(alice, "alice") is not None

    alice_personal_erased = await repo.cascade_erase_subject(alice, "personal:alice", "alice")
    assert alice_personal_erased["archive_blobs"] == 1
    assert alice_personal_erased["destroyed_keys"] == 1
    assert await repo.get_cold_archive_blobs(alice, ["src_v10_personal_alice"]) == {}
    assert await repo.get_active_subject_key(alice, "alice") is None
    shredded_k2 = await repo.get_subject_key_by_id(alice, "skey_alice_v2")
    assert shredded_k2 is not None
    assert shredded_k2.status == SubjectKeyStatus.DESTROYED
    assert shredded_k2.wrapped_dek == ""
    assert shredded_k2.dek_nonce == ""

    # Bob's blob & active key untouched
    assert "src_v10_new_tool" in await repo.get_cold_archive_blobs(bob, ["src_v10_new_tool"])
    bob_active = await repo.get_active_subject_key(bob, "bob")
    assert bob_active is not None and bob_active.id == "skey_bob_v1"

    # Clean up Bob completely
    bob_erased = await repo.cascade_erase_subject(bob, "team:archive_eng", "bob")
    assert bob_erased["archive_blobs"] == 1
    assert bob_erased["destroyed_keys"] == 1
    assert await repo.get_active_subject_key(bob, "bob") is None
    assert await repo.get_cold_archive_blobs(bob, ["src_v10_new_tool"]) == {}

    # 6. Atomic new_subject_key persistence inside mark_source_archived auto-increments key_version
    src_bob_atomic = MemorySource(
        id="src_v10_bob_atomic",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="bob",
        content="Bob atomic key rotation archive content",
        content_hash=hashlib.md5(b"Bob atomic key rotation archive content").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
    )
    await repo.save_source(bob, src_bob_atomic)
    atomic_key = SubjectKeyRecord(
        id="skey_bob_atomic_v2",
        tenant_id="tenant_v10_archive",
        subject_id_hash=bob_hash,
        key_version=1,
        kms_provider="local",
        kek_id="master-v1",
        wrapped_dek="YXRvbWljX2Rlaw==",
        dek_nonce="YXRvbWljX25vbmNl",
    )
    atomic_blob = ColdArchiveBlob(
        source_id="src_v10_bob_atomic",
        tenant_id="tenant_v10_archive",
        space_id="team:archive_eng",
        subject_id="bob",
        object_key=f"memohub/tenant_v10_archive/team%3Aarchive_eng/{bob_hash}/src_v10_bob_atomic.mha1",
        archive_uri=(
            f"s3://memohub-test/memohub/tenant_v10_archive/team%3Aarchive_eng/"
            f"{bob_hash}/src_v10_bob_atomic.mha1"
        ),
        key_id="skey_bob_atomic_v2",
        ciphertext_sha256="7" * 64,
        plaintext_sha256="8" * 64,
        plaintext_bytes=len(src_bob_atomic.content.encode("utf-8")),
        ciphertext_bytes=len(src_bob_atomic.content.encode("utf-8")) + 32,
    )
    assert (
        await repo.mark_source_archived(
            admin,
            atomic_blob,
            placeholder="[ARCHIVED:src_v10_bob_atomic]",
            new_subject_key=atomic_key,
        )
        is True
    )
    bob_v2 = await repo.get_active_subject_key(bob, "bob")
    assert bob_v2 is not None
    assert bob_v2.id == "skey_bob_atomic_v2"
    assert bob_v2.key_version == 2
    bob_cleanup = await repo.cascade_erase_subject(bob, "team:archive_eng", "bob")
    assert bob_cleanup["archive_blobs"] == 1
    assert bob_cleanup["destroyed_keys"] == 1


async def assert_v10_m2_erasure_preview_verify_and_audit_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Dual-DB contract for M2 preview, independent post-scan residue, key listing & audit table."""
    tenant = "tenant_v10_m2_erasure"
    t1 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    alice = RequestContext(tenant_id=tenant, user_id="alice", agent_id="claude", roles=["member"])
    bob = RequestContext(tenant_id=tenant, user_id="bob", agent_id="claude", roles=["member"])
    owner_u = RequestContext(
        tenant_id=tenant, user_id="owner_u", agent_id="claude", roles=["owner"]
    )
    admin = RequestContext(tenant_id=tenant, user_id="boss", agent_id="codex", roles=["admin"])
    other_tenant_admin = RequestContext(
        tenant_id="tenant_v10_m2_other", user_id="boss", agent_id="codex", roles=["admin"]
    )

    await repo.ensure_space(
        alice,
        SpaceRecord(
            id="personal:alice",
            tenant_id=tenant,
            kind=SpaceKind.PERSONAL,
            owner_id="alice",
            default_visibility=Visibility.PRIVATE,
        ),
    )
    await repo.ensure_space(
        owner_u,
        SpaceRecord(
            id="team:m2_eng",
            tenant_id=tenant,
            kind=SpaceKind.TEAM,
            owner_id="owner_u",
            default_visibility=Visibility.TEAM,
        ),
    )
    for principal in ("alice", "bob"):
        await repo.grant_acl(
            owner_u,
            AclEntry(
                id=f"acl_m2_{principal}_w",
                tenant_id=tenant,
                space_id="team:m2_eng",
                resource_uri_prefix="mem://",
                principal_id=principal,
                permission=AclPermission.WRITE,
            ),
        )

    alice_hash = compute_subject_key_hash(tenant, "alice")
    bob_hash = compute_subject_key_hash(tenant, "bob")

    # Seed keys: 1 destroyed + 1 active for Alice, 1 active for Bob
    await repo.create_subject_key(
        alice,
        SubjectKeyRecord(
            id="skey_m2_alice_v1_old",
            tenant_id=tenant,
            subject_id_hash=alice_hash,
            key_version=1,
            kms_provider="local",
            kek_id="master-v1",
            wrapped_dek="b2xk",
            dek_nonce="b2xkX25vbmNl",
            created_at=t1,
        ),
    )
    assert await repo.destroy_subject_keys(alice, "alice") == 1
    await repo.create_subject_key(
        alice,
        SubjectKeyRecord(
            id="skey_m2_alice_v2_active",
            tenant_id=tenant,
            subject_id_hash=alice_hash,
            key_version=1,
            kms_provider="local",
            kek_id="master-v1",
            wrapped_dek="YWN0aXZlX2FsaWNl",
            dek_nonce="YWN0aXZlX25vbmNl",
            created_at=t2,
        ),
    )
    await repo.create_subject_key(
        bob,
        SubjectKeyRecord(
            id="skey_m2_bob_v1_active",
            tenant_id=tenant,
            subject_id_hash=bob_hash,
            key_version=1,
            kms_provider="local",
            kek_id="master-v1",
            wrapped_dek="YWN0aXZlX2JvYg==",
            dek_nonce="Ym9iX25vbmNl",
            created_at=t2,
        ),
    )

    # 1. list_active_subject_key_ids returns ONLY active key IDs under tenant isolation
    assert await repo.list_active_subject_key_ids(alice, "alice") == ["skey_m2_alice_v2_active"]
    assert await repo.list_active_subject_key_ids(admin, "alice") == ["skey_m2_alice_v2_active"]
    assert await repo.list_active_subject_key_ids(bob, "bob") == ["skey_m2_bob_v1_active"]
    assert await repo.list_active_subject_key_ids(other_tenant_admin, "alice") == []

    # Seed sources in team:m2_eng and personal:alice
    src_alice_team = MemorySource(
        id="src_m2_alice_team",
        tenant_id=tenant,
        space_id="team:m2_eng",
        subject_id="alice",
        content="Alice team sprint notes for M2 erasure",
        content_hash=hashlib.md5(b"Alice team sprint notes for M2 erasure").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        created_at=t1,
        occurred_at=t1,
    )
    src_alice_personal = MemorySource(
        id="src_m2_alice_personal",
        tenant_id=tenant,
        space_id="personal:alice",
        subject_id="alice",
        content="Alice personal diary for M2 erasure",
        content_hash=hashlib.md5(b"Alice personal diary for M2 erasure").hexdigest(),
        visibility=Visibility.PRIVATE,
        extract_status=ExtractStatus.DONE,
        created_at=t1,
        occurred_at=t1,
    )
    src_bob_team = MemorySource(
        id="src_m2_bob_team",
        tenant_id=tenant,
        space_id="team:m2_eng",
        subject_id="bob",
        content="Bob control-group notes",
        content_hash=hashlib.md5(b"Bob control-group notes").hexdigest(),
        visibility=Visibility.TEAM,
        extract_status=ExtractStatus.DONE,
        created_at=t1,
        occurred_at=t1,
    )
    await repo.save_source(alice, src_alice_team)
    await repo.save_source(alice, src_alice_personal)
    await repo.save_source(bob, src_bob_team)

    # Archive Alice's team source, Alice's personal source, and Bob's team source
    for actor, src, key_id in (
        (owner_u, src_alice_team, "skey_m2_alice_v2_active"),
        (alice, src_alice_personal, "skey_m2_alice_v2_active"),
        (owner_u, src_bob_team, "skey_m2_bob_v1_active"),
    ):
        subj_hash = compute_subject_key_hash(tenant, src.subject_id)
        assert (
            await repo.mark_source_archived(
                actor,
                ColdArchiveBlob(
                    source_id=src.id,
                    tenant_id=tenant,
                    space_id=src.space_id,
                    subject_id=src.subject_id,
                    object_key=f"memohub/{tenant}/{src.space_id}/{subj_hash}/{src.id}.mha1",
                    archive_uri=f"s3://b/memohub/{tenant}/{src.space_id}/{subj_hash}/{src.id}.mha1",
                    key_id=key_id,
                    ciphertext_sha256="a" * 64,
                    plaintext_sha256="b" * 64,
                    plaintext_bytes=len(src.content.encode("utf-8")),
                    ciphertext_bytes=len(src.content.encode("utf-8")) + 32,
                    archived_at=t2,
                ),
                placeholder=f"[ARCHIVED:{src.id}]",
            )
            is True
        )

    # Seed entities: Alice private, Alice team-only (will orphan), Alice team shared with Bob
    ent_alice_priv = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_m2_alice_priv",
            tenant_id=tenant,
            space_id="team:m2_eng",
            visibility=Visibility.PRIVATE,
            owner_scope="user:alice",
            user_id="alice",
            name="AliceSecretProject",
            canonical_name="alicesecretproject",
            entity_type="project",
        ),
    )
    ent_alice_orphan = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_m2_alice_orphan",
            tenant_id=tenant,
            space_id="team:m2_eng",
            visibility=Visibility.TEAM,
            owner_scope="team",
            user_id="alice",
            name="AliceOnlyTool",
            canonical_name="aliceonlytool",
            entity_type="tool",
        ),
    )
    ent_shared = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_m2_shared",
            tenant_id=tenant,
            space_id="team:m2_eng",
            visibility=Visibility.TEAM,
            owner_scope="team",
            user_id="alice",
            name="SharedPlatform",
            canonical_name="sharedplatform",
            entity_type="project",
        ),
    )

    # Seed memories: Alice team, Alice personal, Bob team, + 2 transitive derived L2 observations
    mem_alice_team = MemoryItem(
        id="mem_m2_alice_team",
        tenant_id=tenant,
        space_id="team:m2_eng",
        user_id="alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/m2_eng/memories/alice.md",
        fact_type=FactType.WORLD,
        text="Alice manages AliceOnlyTool on SharedPlatform",
        content_hash=hashlib.md5(b"Alice manages AliceOnlyTool on SharedPlatform").hexdigest(),
        source_ids=[src_alice_team.id],
        attrs={"entity_ids": [ent_alice_priv.id, ent_alice_orphan.id, ent_shared.id]},
        valid_from=t1,
    )
    mem_alice_personal = MemoryItem(
        id="mem_m2_alice_personal",
        tenant_id=tenant,
        space_id="personal:alice",
        user_id="alice",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/diary.md",
        fact_type=FactType.PREFERENCE,
        text="Alice prefers green tea",
        content_hash=hashlib.md5(b"Alice prefers green tea").hexdigest(),
        source_ids=[src_alice_personal.id],
        valid_from=t1,
    )
    mem_bob_team = MemoryItem(
        id="mem_m2_bob_team",
        tenant_id=tenant,
        space_id="team:m2_eng",
        user_id="bob",
        visibility=Visibility.TEAM,
        uri_path="mem://team/m2_eng/memories/bob.md",
        fact_type=FactType.WORLD,
        text="Bob maintains SharedPlatform CI",
        content_hash=hashlib.md5(b"Bob maintains SharedPlatform CI").hexdigest(),
        source_ids=[src_bob_team.id],
        attrs={"entity_ids": [ent_shared.id]},
        valid_from=t1,
    )
    for actor, mem in (
        (alice, mem_alice_team),
        (alice, mem_alice_personal),
        (bob, mem_bob_team),
    ):
        await repo.upsert_memory(actor, mem, deterministic_embed(mem.text, dim))

    # Derived L2_observation #1 authored by owner_u (user_id != 'alice') citing Alice's fact
    obs_hop1 = MemoryItem(
        id="obs_m2_hop1",
        tenant_id=tenant,
        space_id="team:m2_eng",
        user_id="owner_u",
        visibility=Visibility.TEAM,
        uri_path="mem://team/m2_eng/observations/obs_m2_hop1.md",
        layer=MemoryLayer.L2_OBSERVATION,
        fact_type=FactType.WORLD,
        text="Team summary derived from Alice and Bob",
        content_hash=hashlib.md5(b"Team summary derived from Alice and Bob").hexdigest(),
        source_ids=[src_alice_team.id],
        attrs={
            "parent_memory_ids": [mem_alice_team.id],
            "derived_from_subjects": ["alice"],
        },
        valid_from=t2,
    )
    await repo.commit_dream_observation(
        owner_u,
        obs_hop1,
        deterministic_embed(obs_hop1.text, dim),
        bucket_scope="team",
        expected_parent_versions={mem_alice_team.id: 1},
        parent_source_pairs=[(mem_alice_team.id, src_alice_team.id)],
        supersede_existing_in_bucket=False,
    )
    # Transitive derived L2_observation #2 authored by owner_u citing obs_hop1
    obs_hop2 = MemoryItem(
        id="obs_m2_hop2",
        tenant_id=tenant,
        space_id="team:m2_eng",
        user_id="owner_u",
        visibility=Visibility.TEAM,
        uri_path="mem://team/m2_eng/observations/obs_m2_hop2.md",
        layer=MemoryLayer.L2_OBSERVATION,
        fact_type=FactType.WORLD,
        text="Meta summary derived from hop1 observation",
        content_hash=hashlib.md5(b"Meta summary derived from hop1 observation").hexdigest(),
        attrs={"parent_memory_ids": [obs_hop1.id]},
        valid_from=t3,
    )
    await repo.upsert_memory(owner_u, obs_hop2, deterministic_embed(obs_hop2.text, dim))

    # Memory links: Alice-to-Bob link (erased), Bob-to-Bob/obs? Keep Bob-to-Shared link separate
    await repo.upsert_memory_link(
        alice,
        MemoryLink(
            id="lnk_m2_alice_bob",
            tenant_id=tenant,
            space_id="team:m2_eng",
            from_memory_id=mem_alice_team.id,
            to_memory_id=mem_bob_team.id,
            link_type=LinkType.ENTITY_COOCCURRENCE,
            entity_id=ent_shared.id,
            weight=0.8,
        ),
    )

    # Profiles, slots, reviews
    await repo.save_profile(
        alice,
        UserProfile(
            id="prof_m2_alice_team",
            tenant_id=tenant,
            space_id="team:m2_eng",
            subject_id="alice",
            static_facts=["Team engineer"],
            dynamic_context=["Sprint 12"],
        ),
    )
    await repo.save_profile(
        alice,
        UserProfile(
            id="prof_m2_alice_personal",
            tenant_id=tenant,
            space_id="personal:alice",
            subject_id="alice",
            static_facts=["Tea drinker"],
        ),
    )
    await repo.save_profile(
        bob,
        UserProfile(
            id="prof_m2_bob_team",
            tenant_id=tenant,
            space_id="team:m2_eng",
            subject_id="bob",
            static_facts=["CI owner"],
        ),
    )
    await repo.upsert_slot(
        alice,
        MemorySlot(
            id="slot_m2_alice_team",
            tenant_id=tenant,
            space_id="team:m2_eng",
            subject_id="alice",
            slot_key="role.title",
            value="staff",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path="mem://team/m2_eng/slots/role.title.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
    )
    await repo.upsert_slot(
        alice,
        MemorySlot(
            id="slot_m2_alice_personal",
            tenant_id=tenant,
            space_id="personal:alice",
            subject_id="alice",
            slot_key="drink.pref",
            value="green_tea",
            value_type=SlotValueType.STRING,
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/slots/drink.pref.md",
            valid_from=t1,
            updated_by="alice",
        ),
        expected_version=0,
    )
    await repo.create_review(
        alice,
        ReviewItem(
            id="rev_m2_alice_team",
            tenant_id=tenant,
            space_id="team:m2_eng",
            subject_id="alice",
            kind=ReviewKind.MEMORY_ITEM,
            visibility=Visibility.TEAM,
            uri_path="mem://team/m2_eng/memories/pending.md",
            proposed_payload={"text": "pending fact"},
            submitted_by="alice",
        ),
    )

    # 2. Unauthorized callers get PermissionError on BOTH preview and verify (never empty dict!)
    for bad_actor, target_space in (
        (bob, "team:m2_eng"),
        (bob, None),
        (admin, "personal:alice"),
        (owner_u, "team:m2_eng"),
    ):
        with pytest.raises(PermissionError):
            await repo.preview_subject_erasure(bad_actor, target_space, "alice")
        with pytest.raises(PermissionError):
            await repo.verify_subject_erasure_residue(bad_actor, target_space, "alice")

    # 3. Admin global preview (space_id=None excludes personal:alice!) has ZERO side effects
    admin_preview = await repo.preview_subject_erasure(admin, None, "alice")
    assert set(admin_preview.keys()) == {
        "items",
        "derived_observations",
        "sources",
        "profiles",
        "provenance",
        "revisions",
        "slots",
        "reviews",
        "memory_links",
        "entities",
        "archive_blobs",
        "memory_resources",
        "resource_chunks",
        "memory_tags",
        "mental_models",
        "entity_aliases",
        "scoped_api_keys",
        "memory_attachments",
        "sync_cursors",
        "sync_connectors",
        "active_keys",
    }
    assert admin_preview["items"] == 3  # mem_alice_team + obs_hop1 + obs_hop2
    assert admin_preview["derived_observations"] == 2
    assert admin_preview["sources"] == 1
    assert admin_preview["profiles"] == 1
    assert admin_preview["provenance"] >= 2
    assert admin_preview["revisions"] >= 4
    assert admin_preview["slots"] == 1
    assert admin_preview["reviews"] == 1
    assert admin_preview["memory_links"] == 2  # lnk_m2_alice_bob + DERIVED_FROM obs_hop1 link
    assert admin_preview["entities"] == 2  # ent_alice_priv + ent_alice_orphan (NOT ent_shared!)
    assert admin_preview["archive_blobs"] == 1
    assert admin_preview["active_keys"] == 0  # personal:alice blob still needs DEK!

    # Zero side effects: repeated preview identical & records intact
    assert await repo.preview_subject_erasure(admin, None, "alice") == admin_preview
    assert await repo.get_memory(alice, mem_alice_team.id) is not None
    assert await repo.get_active_subject_key(alice, "alice") is not None

    # Pre-erasure verify reports non-zero residue across subject tables (and 0 active_subject_keys
    # because personal:alice still retains an archived blob outside admin's scope)
    pre_admin_residue = await repo.verify_subject_erasure_residue(admin, None, "alice")
    assert pre_admin_residue["items"] == 3
    assert pre_admin_residue["derived_observations"] == 2
    assert pre_admin_residue["sources"] == 1
    assert pre_admin_residue["profiles"] == 1
    assert pre_admin_residue["slots"] == 1
    assert pre_admin_residue["reviews"] == 1
    assert pre_admin_residue["memory_links"] == 2
    assert pre_admin_residue["entities"] == 2
    assert pre_admin_residue["archive_blobs"] == 1
    assert pre_admin_residue["active_subject_keys"] == 0

    # Actual admin global erase matches preview counts 1-for-1
    admin_erased = await repo.cascade_erase_subject(admin, None, "alice")
    for key in (
        "items",
        "sources",
        "profiles",
        "provenance",
        "revisions",
        "slots",
        "reviews",
        "memory_links",
        "entities",
        "archive_blobs",
        "memory_resources",
        "resource_chunks",
        "memory_tags",
        "mental_models",
        "entity_aliases",
        "scoped_api_keys",
        "memory_attachments",
        "sync_cursors",
        "sync_connectors",
    ):
        assert admin_preview[key] == admin_erased[key], f"Mismatch on {key}"
    assert admin_preview["active_keys"] == admin_erased["destroyed_keys"] == 0

    # Independent post-scan confirms strictly ZERO residue across all 25 keys
    post_admin_residue = await repo.verify_subject_erasure_residue(admin, None, "alice")
    expected_verify_keys = {
        "items",
        "derived_observations",
        "sources",
        "profiles",
        "provenance",
        "revisions",
        "slots",
        "reviews",
        "memory_links",
        "entities",
        "archive_blobs",
        "memory_resources",
        "resource_chunks",
        "memory_tags",
        "mental_models",
        "entity_aliases",
        "scoped_api_keys",
        "memory_attachments",
        "sync_cursors",
        "sync_connectors",
        "active_subject_keys",
        "memory_vec",
        "memory_fts",
        "resource_chunks_vec",
        "resource_chunks_fts",
    }
    assert set(post_admin_residue.keys()) == expected_verify_keys
    assert sum(post_admin_residue.values()) == 0, post_admin_residue

    # Personal space + shared entity + Bob control group remain 100% intact
    assert await repo.get_memory(alice, mem_alice_personal.id) is not None
    assert await repo.get_memory(bob, mem_bob_team.id) is not None
    assert await repo.list_active_subject_key_ids(alice, "alice") == ["skey_m2_alice_v2_active"]
    ent_nodes, _, _ = await repo.query_graph(bob, "team:m2_eng", entity_name="SharedPlatform")
    assert [e.id for e in ent_nodes] == [ent_shared.id]

    # 4. Personal-space final erasure: preview active_keys==1, erase shreds DEK, post-scan==0
    personal_preview = await repo.preview_subject_erasure(alice, "personal:alice", "alice")
    assert personal_preview["items"] == 1
    assert personal_preview["derived_observations"] == 0
    assert personal_preview["sources"] == 1
    assert personal_preview["profiles"] == 1
    assert personal_preview["slots"] == 1
    assert personal_preview["archive_blobs"] == 1
    assert personal_preview["active_keys"] == 1

    pre_personal_residue = await repo.verify_subject_erasure_residue(
        alice, "personal:alice", "alice"
    )
    assert pre_personal_residue["items"] == 1
    assert pre_personal_residue["archive_blobs"] == 1
    assert pre_personal_residue["active_subject_keys"] == 1

    personal_erased = await repo.cascade_erase_subject(alice, "personal:alice", "alice")
    for key in (
        "items",
        "sources",
        "profiles",
        "provenance",
        "revisions",
        "slots",
        "reviews",
        "memory_links",
        "entities",
        "archive_blobs",
    ):
        assert personal_preview[key] == personal_erased[key], f"Mismatch on {key}"
    assert personal_preview["active_keys"] == personal_erased["destroyed_keys"] == 1

    post_personal_residue = await repo.verify_subject_erasure_residue(
        alice, "personal:alice", "alice"
    )
    assert sum(post_personal_residue.values()) == 0, post_personal_residue
    assert await repo.list_active_subject_key_ids(alice, "alice") == []
    assert await repo.list_active_subject_key_ids(bob, "bob") == ["skey_m2_bob_v1_active"]

    # 5. erasure_requests persistence, tenant & caller visibility isolation, & immutability
    zero_scan = PostScanVerificationResult(
        db_residue=post_personal_residue,
        active_subject_keys_residue=0,
        redis_cache_keys_residue=0,
        s3_archive_objects_residue=0,
        md_files_residue=0,
        total_residue=0,
        verified_zero=True,
        scanned_at=t2,
    )
    rec_alice_team = ErasureRequestRecord(
        id="erase_m2_001",
        tenant_id=tenant,
        space_id="team:m2_eng",
        subject_id_hash=alice_hash,
        requested_by="boss",
        reason="team offboarding",
        status=ErasureStatus.COMPLETED,
        erased_counts=admin_erased,
        post_scan=zero_scan,
        destroyed_key_ids=[],
        certificate={"request_id": "erase_m2_001", "subject_id_hash": alice_hash},
        certificate_sha256="1" * 64,
        signature_algorithm="hmac-sha256",
        signing_key_id="erasure-hmac-v1",
        signature="a" * 64,
        created_at=t1,
        completed_at=t1,
    )
    rec_alice_global = ErasureRequestRecord(
        id="erase_m2_002",
        tenant_id=tenant,
        space_id="",
        subject_id_hash=alice_hash,
        requested_by="alice",
        reason="gdpr rtbf",
        status=ErasureStatus.COMPLETED,
        erased_counts=personal_erased,
        post_scan=zero_scan,
        destroyed_key_ids=["skey_m2_alice_v2_active"],
        certificate={"request_id": "erase_m2_002", "subject_id_hash": alice_hash},
        certificate_sha256="2" * 64,
        signature_algorithm="hmac-sha256",
        signing_key_id="erasure-hmac-v1",
        signature="b" * 64,
        created_at=t2,
        completed_at=t2,
    )
    rec_bob_team = ErasureRequestRecord(
        id="erase_m2_003",
        tenant_id=tenant,
        space_id="team:m2_eng",
        subject_id_hash=bob_hash,
        requested_by="bob",
        reason="bob self cleanup",
        status=ErasureStatus.COMPLETED,
        erased_counts={"items": 1},
        post_scan=zero_scan,
        destroyed_key_ids=["skey_m2_bob_v1_active"],
        certificate={"request_id": "erase_m2_003", "subject_id_hash": bob_hash},
        certificate_sha256="3" * 64,
        signature_algorithm="hmac-sha256",
        signing_key_id="erasure-hmac-v1",
        signature="c" * 64,
        created_at=t3,
        completed_at=t3,
    )

    with pytest.raises(PermissionError):
        await repo.save_erasure_request(other_tenant_admin, rec_alice_team)

    saved_1 = await repo.save_erasure_request(admin, rec_alice_team)
    assert saved_1.id == "erase_m2_001"
    assert saved_1.subject_id_hash == alice_hash
    assert saved_1.post_scan.verified_zero is True

    with pytest.raises(ConflictError):
        await repo.save_erasure_request(admin, rec_alice_team)

    await repo.save_erasure_request(alice, rec_alice_global)
    await repo.save_erasure_request(bob, rec_bob_team)

    # get_erasure_request: cross-tenant, unrelated member, requester, subject_id_hash, admin
    assert await repo.get_erasure_request(other_tenant_admin, "erase_m2_001") is None
    assert await repo.get_erasure_request(owner_u, "erase_m2_001") is None
    assert await repo.get_erasure_request(bob, "erase_m2_001") is None
    assert await repo.get_erasure_request(bob, "erase_m2_002") is None
    assert await repo.get_erasure_request(alice, "erase_m2_003") is None

    # Alice sees BOTH her own request AND the admin-initiated request for her subject_id_hash
    got_a1 = await repo.get_erasure_request(alice, "erase_m2_001")
    assert got_a1 is not None and got_a1.id == "erase_m2_001"
    got_a2 = await repo.get_erasure_request(alice, "erase_m2_002")
    assert got_a2 is not None and got_a2.destroyed_key_ids == ["skey_m2_alice_v2_active"]
    # Admin sees all 3; Bob sees his own
    assert await repo.get_erasure_request(admin, "erase_m2_003") is not None
    assert await repo.get_erasure_request(bob, "erase_m2_003") is not None

    # list_erasure_requests: ordering (created_at DESC, id DESC), space_id filter, limit, isolation
    assert [r.id for r in await repo.list_erasure_requests(admin)] == [
        "erase_m2_003",
        "erase_m2_002",
        "erase_m2_001",
    ]
    assert [r.id for r in await repo.list_erasure_requests(admin, limit=2)] == [
        "erase_m2_003",
        "erase_m2_002",
    ]
    assert [r.id for r in await repo.list_erasure_requests(admin, space_id="team:m2_eng")] == [
        "erase_m2_003",
        "erase_m2_001",
    ]
    assert [r.id for r in await repo.list_erasure_requests(admin, space_id="")] == [
        "erase_m2_002"
    ]
    assert [r.id for r in await repo.list_erasure_requests(alice)] == [
        "erase_m2_002",
        "erase_m2_001",
    ]
    assert [r.id for r in await repo.list_erasure_requests(bob)] == ["erase_m2_003"]
    assert await repo.list_erasure_requests(owner_u) == []
    assert await repo.list_erasure_requests(other_tenant_admin) == []

    with pytest.raises(ValueError):
        await repo.list_erasure_requests(admin, limit=0)
    with pytest.raises(ValueError):
        await repo.list_erasure_requests(admin, limit=True)

    # Immutability: subsequent cascade_erase_subject MUST NOT delete erasure_requests audit rows!
    await repo.cascade_erase_subject(alice, None, "alice")
    await repo.cascade_erase_subject(bob, None, "bob")
    assert [r.id for r in await repo.list_erasure_requests(admin)] == [
        "erase_m2_003",
        "erase_m2_002",
        "erase_m2_001",
    ]


async def assert_v10_m3_quotas_and_usage_ledger_contract(
    repo: StorageRepository, dim: int
) -> None:
    tenant_a = "tenant_m3_a"
    tenant_b = "tenant_m3_b"
    tz_plus8 = timezone(timedelta(hours=8))
    month_start_utc = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    month_start_plus8 = datetime(2026, 12, 1, 8, 0, tzinfo=tz_plus8)

    # 1. Clean initial state: unset quota, zero summary, zero resources
    assert await repo.get_tenant_quota(tenant_a) is None
    empty_summary = await repo.query_usage_summary(tenant_a)
    assert empty_summary.tenant_id == tenant_a
    assert empty_summary.total_calls == 0
    assert empty_summary.prompt_tokens == 0
    assert empty_summary.completion_tokens == 0
    assert empty_summary.total_tokens == 0
    assert empty_summary.total_cost_usd == 0.0
    assert empty_summary.estimated_calls == 0
    assert empty_summary.by_operation == []
    assert empty_summary.by_model == []
    assert empty_summary.by_space == []
    assert empty_summary.by_day == []

    empty_res = await repo.get_tenant_resource_usage(tenant_a, month_start=month_start_utc)
    assert empty_res.active_memories == 0
    assert empty_res.storage_bytes == 0
    assert empty_res.current_month_tokens == 0
    assert empty_res.current_month_cost_usd == 0.0

    # 2. tenant_quotas upsert, update, nullable clearing, and cross-tenant isolation
    t_q1 = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
    t_q2 = datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    saved_a = await repo.upsert_tenant_quota(
        TenantQuotaRecord(
            tenant_id=tenant_a,
            max_qps=20,
            monthly_token_budget=1_000_000,
            max_active_memories=500,
            max_storage_bytes=10_000_000,
            updated_by="admin_a",
            updated_at=t_q1,
        )
    )
    assert saved_a.tenant_id == tenant_a
    assert saved_a.max_qps == 20
    assert saved_a.monthly_token_budget == 1_000_000
    assert saved_a.max_active_memories == 500
    assert saved_a.max_storage_bytes == 10_000_000
    assert saved_a.updated_by == "admin_a"

    got_a = await repo.get_tenant_quota(tenant_a)
    assert got_a is not None
    assert got_a.max_qps == 20
    assert got_a.monthly_token_budget == 1_000_000
    assert await repo.get_tenant_quota(tenant_b) is None

    await repo.upsert_tenant_quota(
        TenantQuotaRecord(
            tenant_id=tenant_b,
            max_qps=5,
            monthly_token_budget=None,
            max_active_memories=10,
            max_storage_bytes=None,
            updated_by="admin_b",
            updated_at=t_q1,
        )
    )
    cleared_a = await repo.upsert_tenant_quota(
        TenantQuotaRecord(
            tenant_id=tenant_a,
            max_qps=None,
            monthly_token_budget=2_500_000,
            max_active_memories=500,
            max_storage_bytes=None,
            updated_by="admin_a2",
            updated_at=t_q2,
        )
    )
    assert cleared_a.max_qps is None
    assert cleared_a.monthly_token_budget == 2_500_000
    assert cleared_a.max_storage_bytes is None
    assert cleared_a.updated_by == "admin_a2"

    got_b = await repo.get_tenant_quota(tenant_b)
    assert got_b is not None
    assert got_b.max_qps == 5
    assert got_b.max_active_memories == 10
    assert got_b.monthly_token_budget is None

    # 3. usage_ledger recording, conflict guards, multi-dimensional filters, UTC day grouping
    e1 = UsageLedgerEntry(
        id="usage_m3_1",
        tenant_id=tenant_a,
        space_id="team:alpha",
        operation=UsageOperation.EXTRACT,
        model="deepseek-chat",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        cost_usd=0.000123456,
        estimated=False,
        latency_ms=120.5,
        created_at=datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC),
    )
    # 2026-12-01 08:10+08:00 == 2026-12-01 00:10 UTC
    e2 = UsageLedgerEntry(
        id="usage_m3_2",
        tenant_id=tenant_a,
        space_id="team:alpha",
        operation=UsageOperation.EXTRACT,
        model="deepseek-chat",
        prompt_tokens=200,
        completion_tokens=100,
        total_tokens=300,
        cost_usd=0.0001,
        estimated=False,
        latency_ms=80.0,
        created_at=datetime(2026, 12, 1, 8, 10, 0, tzinfo=tz_plus8),
    )
    # 2026-12-02 07:30+08:00 == 2026-12-01 23:30 UTC -> MUST bucket into UTC day 2026-12-01!
    e3 = UsageLedgerEntry(
        id="usage_m3_3",
        tenant_id=tenant_a,
        space_id="team:beta",
        operation=UsageOperation.EMBED,
        model="BAAI/bge-m3",
        prompt_tokens=50,
        completion_tokens=0,
        total_tokens=50,
        cost_usd=0.0002,
        estimated=True,
        latency_ms=15.0,
        created_at=datetime(2026, 12, 2, 7, 30, 0, tzinfo=tz_plus8),
    )
    e4 = UsageLedgerEntry(
        id="usage_m3_4",
        tenant_id=tenant_a,
        space_id="",
        operation=UsageOperation.REFLECT,
        model="qwen-plus",
        prompt_tokens=400,
        completion_tokens=200,
        total_tokens=600,
        cost_usd=0.000333333,
        estimated=True,
        latency_ms=250.0,
        created_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )
    e5 = UsageLedgerEntry(
        id="usage_m3_5",
        tenant_id=tenant_a,
        space_id="team:alpha",
        operation=UsageOperation.RERANK,
        model="BAAI/bge-reranker-v2-m3",
        prompt_tokens=80,
        completion_tokens=0,
        total_tokens=80,
        cost_usd=0.00001,
        estimated=False,
        latency_ms=22.0,
        created_at=datetime(2026, 12, 3, 6, 0, 0, tzinfo=UTC),
    )
    e6 = UsageLedgerEntry(
        id="usage_m3_6",
        tenant_id=tenant_a,
        space_id="team:alpha",
        operation=UsageOperation.CONSOLIDATE,
        model="deepseek-chat",
        prompt_tokens=300,
        completion_tokens=120,
        total_tokens=420,
        cost_usd=0.00025,
        estimated=False,
        latency_ms=190.0,
        created_at=datetime(2026, 12, 3, 18, 0, 0, tzinfo=UTC),
    )
    e_b1 = UsageLedgerEntry(
        id="usage_m3_b1",
        tenant_id=tenant_b,
        space_id="team:alpha",
        operation=UsageOperation.EXTRACT,
        model="deepseek-chat",
        prompt_tokens=9999,
        completion_tokens=9999,
        total_tokens=19998,
        cost_usd=9.99,
        estimated=False,
        latency_ms=50.0,
        created_at=datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC),
    )

    for entry in (e1, e2, e3, e4, e5, e6, e_b1):
        rec = await repo.record_usage_entry(entry)
        assert rec.id == entry.id
        assert rec.tenant_id == entry.tenant_id
        assert rec.operation == entry.operation
        assert rec.estimated is entry.estimated

    # Duplicate ID (same or cross-tenant) -> symmetric ConflictError without mutating tenant_a
    with pytest.raises(ConflictError):
        await repo.record_usage_entry(e1)
    with pytest.raises(ConflictError):
        await repo.record_usage_entry(e1.model_copy(update={"tenant_id": tenant_b}))

    # Unfiltered summary for tenant_a (zero bleed from tenant_b)
    full_a = await repo.query_usage_summary(tenant_a)
    assert full_a.total_calls == 6
    assert full_a.prompt_tokens == 1130
    assert full_a.completion_tokens == 470
    assert full_a.total_tokens == 1600
    expected_full_cost = round(0.000123456 + 0.0001 + 0.0002 + 0.000333333 + 0.00001 + 0.00025, 8)
    assert full_a.total_cost_usd == expected_full_cost
    assert full_a.estimated_calls == 2

    # by_day strictly ascending UTC YYYY-MM-DD (e3 at +08:00 Dec 2 MUST land in Dec 1 UTC!)
    assert [d.key for d in full_a.by_day] == [
        "2026-11-30",
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    day_map = {d.key: d for d in full_a.by_day}
    assert day_map["2026-12-01"].call_count == 2
    assert day_map["2026-12-01"].total_tokens == 350
    assert day_map["2026-12-01"].cost_usd == round(0.0001 + 0.0002, 8)
    assert day_map["2026-12-01"].estimated_calls == 1
    assert day_map["2026-12-02"].call_count == 1
    assert day_map["2026-12-02"].total_tokens == 600
    assert day_map["2026-12-03"].call_count == 2
    assert day_map["2026-12-03"].total_tokens == 500

    # by_operation covers all 5 operations deterministically
    assert [o.key for o in full_a.by_operation] == [
        "consolidate",
        "embed",
        "extract",
        "reflect",
        "rerank",
    ]
    op_map = {o.key: o for o in full_a.by_operation}
    assert op_map["extract"].call_count == 2
    assert op_map["extract"].total_tokens == 450
    assert op_map["embed"].estimated_calls == 1

    # by_model & by_space
    assert [m.key for m in full_a.by_model] == [
        "BAAI/bge-m3",
        "BAAI/bge-reranker-v2-m3",
        "deepseek-chat",
        "qwen-plus",
    ]
    model_map = {m.key: m for m in full_a.by_model}
    assert model_map["deepseek-chat"].call_count == 3
    assert model_map["deepseek-chat"].total_tokens == 870

    assert [s.key for s in full_a.by_space] == ["", "team:alpha", "team:beta"]
    space_map = {s.key: s for s in full_a.by_space}
    assert space_map[""].call_count == 1
    assert space_map["team:alpha"].call_count == 4
    assert space_map["team:beta"].call_count == 1

    # Inclusive time window across +08:00 and UTC boundaries (matches e2, e3, e4)
    window_a = await repo.query_usage_summary(
        tenant_a,
        from_ts=datetime(2026, 12, 1, 8, 10, 0, tzinfo=tz_plus8),
        to_ts=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )
    assert window_a.total_calls == 3
    assert window_a.total_tokens == 950
    assert window_a.estimated_calls == 2
    assert [d.key for d in window_a.by_day] == ["2026-12-01", "2026-12-02"]

    # space_id="" filter matches only empty-space entries (must not be ignored as falsy)
    empty_space_summary = await repo.query_usage_summary(tenant_a, space_id="")
    assert empty_space_summary.total_calls == 1
    assert empty_space_summary.total_tokens == 600
    assert [o.key for o in empty_space_summary.by_operation] == ["reflect"]

    # Combined space_id + operation filter
    filtered_a = await repo.query_usage_summary(
        tenant_a, space_id="team:alpha", operation=UsageOperation.EXTRACT
    )
    assert filtered_a.total_calls == 2
    assert filtered_a.total_tokens == 450
    assert filtered_a.operation == UsageOperation.EXTRACT
    assert filtered_a.space_id == "team:alpha"

    # Cross-tenant isolation on query_usage_summary
    summary_b = await repo.query_usage_summary(tenant_b)
    assert summary_b.total_calls == 1
    assert summary_b.total_tokens == 19998
    assert summary_b.total_cost_usd == 9.99

    # 4. get_tenant_resource_usage: active vs invalidated items, UTF-8 multibyte Chinese+emoji
    #    byte lengths, unarchived + archived sources, monthly token/cost boundary & tenant isolation
    admin_a = RequestContext(tenant_id=tenant_a, user_id="boss_a", agent_id="a1", roles=["admin"])
    alice_a = RequestContext(tenant_id=tenant_a, user_id="alice", agent_id="a1", roles=["member"])
    admin_b = RequestContext(tenant_id=tenant_b, user_id="boss_b", agent_id="b1", roles=["admin"])

    await repo.ensure_space(
        admin_a,
        SpaceRecord(id="team:alpha", tenant_id=tenant_a, kind=SpaceKind.TEAM, owner_id="boss_a"),
    )
    await repo.grant_acl(
        admin_a,
        AclEntry(
            id="acl_m3_alice",
            tenant_id=tenant_a,
            space_id="team:alpha",
            resource_uri_prefix="mem://team/alpha/",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.ensure_space(
        admin_b,
        SpaceRecord(id="team:b", tenant_id=tenant_b, kind=SpaceKind.TEAM, owner_id="boss_b"),
    )

    active_text = "北京研发团队使用MemoHub🚀"  # multi-byte CJK + ASCII + 4-byte emoji
    assert len(active_text.encode("utf-8")) > len(active_text)
    inv_text = "第二条随后失效的中文记忆"
    src1_text = "原始中文对话记录：喜欢深色主题"
    src2_orig_text = "即将归档的超长中文日志正文内容"
    src2_placeholder = "[ARCHIVED:src_m3_arch]"

    src1 = MemorySource(
        id="src_m3_1",
        tenant_id=tenant_a,
        space_id="team:alpha",
        subject_id="alice",
        content=src1_text,
        content_hash=hashlib.md5(src1_text.encode("utf-8")).hexdigest(),
        operation_id="op_m3_1",
        extract_status=ExtractStatus.DONE,
    )
    src2 = MemorySource(
        id="src_m3_arch",
        tenant_id=tenant_a,
        space_id="team:alpha",
        subject_id="alice",
        content=src2_orig_text,
        content_hash=hashlib.md5(src2_orig_text.encode("utf-8")).hexdigest(),
        operation_id="op_m3_2",
        extract_status=ExtractStatus.DONE,
    )
    await repo.save_source(alice_a, src1)
    await repo.save_source(alice_a, src2)
    archived_plaintext_bytes = 4096
    assert (
        await repo.mark_source_archived(
            admin_a,
            ColdArchiveBlob(
                source_id=src2.id,
                tenant_id=tenant_a,
                space_id="team:alpha",
                subject_id="alice",
                object_key="memohub/tenant_m3_a/team%3Aalpha/h/src_m3_arch.mha1",
                archive_uri="s3://bucket/memohub/tenant_m3_a/team%3Aalpha/h/src_m3_arch.mha1",
                key_id="skey_m3_1",
                ciphertext_sha256="a" * 64,
                plaintext_sha256="b" * 64,
                plaintext_bytes=archived_plaintext_bytes,
                ciphertext_bytes=archived_plaintext_bytes + 32,
                archived_at=month_start_utc,
            ),
            placeholder=src2_placeholder,
        )
        is True
    )

    m1 = MemoryItem(
        id="mem_m3_active",
        tenant_id=tenant_a,
        space_id="team:alpha",
        user_id="alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/alpha/m1.md",
        text=active_text,
        content_hash=hashlib.md5(active_text.encode("utf-8")).hexdigest(),
        source_ids=[src1.id],
        valid_from=month_start_utc,
    )
    m2 = MemoryItem(
        id="mem_m3_inv",
        tenant_id=tenant_a,
        space_id="team:alpha",
        user_id="alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/alpha/m2.md",
        text=inv_text,
        content_hash=hashlib.md5(inv_text.encode("utf-8")).hexdigest(),
        valid_from=month_start_utc,
    )
    await repo.upsert_memory(alice_a, m1, deterministic_embed(active_text, dim))
    await repo.upsert_memory(alice_a, m2, deterministic_embed(inv_text, dim))
    assert (
        await repo.invalidate_memory(
            alice_a, m2.id, month_start_utc + timedelta(hours=1), "superseded"
        )
        is True
    )

    # Seed tenant_b control memory & source to verify zero cross-tenant bleed
    src_b = MemorySource(
        id="src_m3_b",
        tenant_id=tenant_b,
        space_id="team:b",
        subject_id="boss_b",
        content="租户B独立数据不应计入租户A",
        content_hash="h_src_m3_b",
        operation_id="op_m3_b",
    )
    await repo.save_source(admin_b, src_b)
    await repo.upsert_memory(
        admin_b,
        MemoryItem(
            id="mem_m3_b",
            tenant_id=tenant_b,
            space_id="team:b",
            user_id="boss_b",
            visibility=Visibility.TEAM,
            uri_path="mem://team/b/m1.md",
            text="租户B活跃记忆",
            content_hash="h_mem_m3_b",
        ),
        deterministic_embed("租户B活跃记忆", dim),
    )

    expected_storage_bytes = (
        len(active_text.encode("utf-8"))
        + len(inv_text.encode("utf-8"))
        + len(src1_text.encode("utf-8"))
        + len(src2_placeholder.encode("utf-8"))
        + archived_plaintext_bytes
    )
    expected_month_tokens = 300 + 50 + 600 + 80 + 420
    expected_month_cost = round(0.0001 + 0.0002 + 0.000333333 + 0.00001 + 0.00025, 8)

    res_a = await repo.get_tenant_resource_usage(tenant_a, month_start=month_start_utc)
    assert res_a.active_memories == 1
    assert res_a.storage_bytes == expected_storage_bytes
    assert res_a.current_month_tokens == expected_month_tokens
    assert res_a.current_month_cost_usd == expected_month_cost

    # Equivalent month_start in +08:00 yields byte-for-byte identical result
    res_a_plus8 = await repo.get_tenant_resource_usage(tenant_a, month_start=month_start_plus8)
    assert res_a_plus8 == res_a

    # 5. RTBF preview/erase/verify MUST NOT count or delete tenant_quotas or usage_ledger
    preview = await repo.preview_subject_erasure(admin_a, None, "alice")
    assert "tenant_quotas" not in preview
    assert "usage_ledger" not in preview

    await repo.cascade_erase_subject(admin_a, None, "alice")

    residue = await repo.verify_subject_erasure_residue(admin_a, None, "alice")
    assert "tenant_quotas" not in residue
    assert "usage_ledger" not in residue
    assert sum(residue.values()) == 0

    # tenant_quotas & usage_ledger survive subject erasure intact; active/storage drop to 0
    quota_after = await repo.get_tenant_quota(tenant_a)
    assert quota_after is not None and quota_after.monthly_token_budget == 2_500_000
    summary_after = await repo.query_usage_summary(tenant_a)
    assert summary_after.total_calls == 6
    assert summary_after.total_tokens == 1600
    res_after = await repo.get_tenant_resource_usage(tenant_a, month_start=month_start_utc)
    assert res_after.active_memories == 0
    assert res_after.storage_bytes == 0
    assert res_after.current_month_tokens == expected_month_tokens


async def assert_v11_m1_resources_tags_grep_and_erasure_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Contract for v1.1-M1 resources, chunks, tags, grep & 19-table zero-residue RTBF."""
    tenant_id = "tenant_v11_m1_erase"
    other_tenant = "tenant_v11_m1_other"
    alice = RequestContext(
        tenant_id=tenant_id, user_id="alice", agent_id="claude", roles=["member"]
    )
    bob = RequestContext(tenant_id=tenant_id, user_id="bob", agent_id="codex", roles=["member"])
    admin = RequestContext(tenant_id=tenant_id, user_id="boss", agent_id="ops", roles=["admin"])
    outsider = RequestContext(
        tenant_id=other_tenant, user_id="alice", agent_id="claude", roles=["admin"]
    )

    await repo.ensure_space(
        admin,
        SpaceRecord(id="team:v11", tenant_id=tenant_id, kind=SpaceKind.TEAM, owner_id="boss"),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_v11_alice_w",
            tenant_id=tenant_id,
            space_id="team:v11",
            resource_uri_prefix="mem://",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_v11_bob_r",
            tenant_id=tenant_id,
            space_id="team:v11",
            resource_uri_prefix="mem://resources/team/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    await repo.grant_acl(
        admin,
        AclEntry(
            id="acl_v11_bob_w_own",
            tenant_id=tenant_id,
            space_id="team:v11",
            resource_uri_prefix="mem://resources/bob/",
            principal_id="bob",
            permission=AclPermission.WRITE,
        ),
    )

    t1 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    # 1. Save private (Alice), team (Alice), restricted (Admin), and control team (Bob) resources
    res_priv_content = "# 私有笔记\nALPHA_PRIVATE_SECRET 部署密码"
    res_priv = MemoryResource(
        id="res_v11_priv",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://resources/res_v11_priv.md",
        title="私有笔记",
        summary_l0="私有笔记摘要",
        outline_l1="# 私有笔记 (L1-L2)",
        content=res_priv_content,
        content_hash=hashlib.md5(res_priv_content.encode("utf-8")).hexdigest(),
        char_count=len(res_priv_content),
        line_count=2,
        chunk_count=1,
        media_type="text/markdown",
        attachment_uri="s3://bucket/private-note.md",
        source_connector="manual",
        external_etag="etag-1",
        external_ref="doc-priv-1",
        created_at=t1,
        updated_at=t1,
    )
    chunk_priv = ResourceChunk(
        id="chk_v11_priv_0",
        tenant_id=tenant_id,
        space_id="team:v11",
        resource_id=res_priv.id,
        subject_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path=res_priv.uri_path,
        chunk_index=0,
        heading_breadcrumb="# 私有笔记",
        start_line=1,
        end_line=2,
        text=res_priv_content,
        content_hash=res_priv.content_hash,
        created_at=t1,
    )
    stored_priv, created_priv = await repo.save_resource_with_chunks(
        alice,
        res_priv,
        [chunk_priv],
        [deterministic_embed(chunk_priv.text, dim)],
        tags=["secret", "k8s"],
    )
    assert created_priv is True
    assert stored_priv.media_type == "text/markdown"
    assert stored_priv.attachment_uri == "s3://bucket/private-note.md"
    assert stored_priv.source_connector == "manual"
    assert stored_priv.external_etag == "etag-1"

    # Idempotent dedup by (tenant_id, space_id, subject_id, content_hash)
    dup_priv, created_dup = await repo.save_resource_with_chunks(
        alice,
        res_priv.model_copy(update={"id": "res_v11_priv_dup"}),
        [chunk_priv.model_copy(update={"id": "chk_v11_priv_dup"})],
        [deterministic_embed(chunk_priv.text, dim)],
        tags=["secret"],
    )
    assert created_dup is False
    assert dup_priv.id == res_priv.id

    res_team_content = "# 数据库架构\nPostgreSQL pgvector HNSW 索引\nALPHA_TEAM_MARKER"
    res_team = MemoryResource(
        id="res_v11_team",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://resources/team/db-arch.md",
        title="数据库架构",
        summary_l0="PostgreSQL HNSW 架构文档",
        outline_l1="# 数据库架构 (L1-L3)",
        content=res_team_content,
        content_hash=hashlib.md5(res_team_content.encode("utf-8")).hexdigest(),
        char_count=len(res_team_content),
        line_count=3,
        chunk_count=2,
        created_at=t1,
        updated_at=t1,
    )
    chunks_team = [
        ResourceChunk(
            id="chk_v11_team_0",
            tenant_id=tenant_id,
            space_id="team:v11",
            resource_id=res_team.id,
            subject_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path=res_team.uri_path,
            chunk_index=0,
            heading_breadcrumb="# 数据库架构",
            start_line=1,
            end_line=2,
            text="# 数据库架构\nPostgreSQL pgvector HNSW 索引",
            content_hash="h_chk_t0",
            created_at=t1,
        ),
        ResourceChunk(
            id="chk_v11_team_1",
            tenant_id=tenant_id,
            space_id="team:v11",
            resource_id=res_team.id,
            subject_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path=res_team.uri_path,
            chunk_index=1,
            heading_breadcrumb="# 数据库架构 > ## 标记",
            start_line=3,
            end_line=3,
            text="ALPHA_TEAM_MARKER",
            content_hash="h_chk_t1",
            created_at=t1,
        ),
    ]
    await repo.save_resource_with_chunks(
        alice,
        res_team,
        chunks_team,
        [deterministic_embed(c.text, dim) for c in chunks_team],
        tags=["postgres", "k8s"],
    )

    res_rest_content = "# 审计机密\nALPHA_RESTRICTED_AUDIT"
    res_rest = MemoryResource(
        id="res_v11_rest",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="boss",
        agent_id="ops",
        visibility=Visibility.RESTRICTED,
        uri_path="mem://resources/restricted_sec/audit.md",
        title="审计机密",
        summary_l0="受限审计文档",
        content=res_rest_content,
        content_hash=hashlib.md5(res_rest_content.encode("utf-8")).hexdigest(),
        char_count=len(res_rest_content),
        line_count=2,
        chunk_count=1,
        created_at=t2,
        updated_at=t2,
    )
    chk_rest = ResourceChunk(
        id="chk_v11_rest_0",
        tenant_id=tenant_id,
        space_id="team:v11",
        resource_id=res_rest.id,
        subject_id="boss",
        agent_id="ops",
        visibility=Visibility.RESTRICTED,
        uri_path=res_rest.uri_path,
        chunk_index=0,
        heading_breadcrumb="# 审计机密",
        start_line=1,
        end_line=2,
        text=res_rest_content,
        content_hash=res_rest.content_hash,
        created_at=t2,
    )
    await repo.save_resource_with_chunks(
        admin,
        res_rest,
        [chk_rest],
        [deterministic_embed(chk_rest.text, dim)],
        tags=["audit"],
    )

    res_bob_content = "# Bob 控制组文档\nBob 保留资源 Redis 缓存规范"
    res_bob = MemoryResource(
        id="res_v11_bob",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="bob",
        agent_id="codex",
        visibility=Visibility.TEAM,
        uri_path="mem://resources/bob/cache.md",
        title="Bob 控制组文档",
        summary_l0="Bob 缓存规范",
        content=res_bob_content,
        content_hash=hashlib.md5(res_bob_content.encode("utf-8")).hexdigest(),
        char_count=len(res_bob_content),
        line_count=2,
        chunk_count=1,
        created_at=t2,
        updated_at=t2,
    )
    chk_bob = ResourceChunk(
        id="chk_v11_bob_0",
        tenant_id=tenant_id,
        space_id="team:v11",
        resource_id=res_bob.id,
        subject_id="bob",
        agent_id="codex",
        visibility=Visibility.TEAM,
        uri_path=res_bob.uri_path,
        chunk_index=0,
        heading_breadcrumb="# Bob 控制组文档",
        start_line=1,
        end_line=2,
        text=res_bob_content,
        content_hash=res_bob.content_hash,
        created_at=t2,
    )
    await repo.save_resource_with_chunks(
        bob,
        res_bob,
        [chk_bob],
        [deterministic_embed(chk_bob.text, dim)],
        tags=["redis"],
    )

    # 2. 4-tier SQL ACL on get_resource, list_resources, chunks & hybrid_search_resources
    assert await repo.get_resource(alice, "team:v11", res_priv.id) is not None
    assert await repo.get_resource(bob, "team:v11", res_priv.id) is None
    assert await repo.get_resource(admin, "team:v11", res_priv.id) is None  # admin != private owner
    assert await repo.get_resource(outsider, "team:v11", res_team.id) is None
    assert await repo.get_resource(bob, "team:v11", res_rest.id) is None
    assert await repo.get_resource(admin, "team:v11", res_rest.id) is not None

    bob_resources, bob_total = await repo.list_resources(bob, "team:v11")
    assert {r.id for r in bob_resources} == {res_team.id, res_bob.id}
    assert bob_total == 2

    k8s_resources, k8s_total = await repo.list_resources(bob, "team:v11", tag="k8s")
    assert [r.id for r in k8s_resources] == [res_team.id]
    assert k8s_total == 1

    # as_of filters resources created after as_of
    t1_resources, _ = await repo.list_resources(admin, "team:v11", as_of=t1)
    assert [r.id for r in t1_resources] == [res_team.id]

    team_chunks_out = await repo.list_resource_chunks(bob, "team:v11", res_team.id)
    assert [c.id for c in team_chunks_out] == ["chk_v11_team_0", "chk_v11_team_1"]
    assert team_chunks_out[1].start_line == 3 and team_chunks_out[1].end_line == 3
    assert await repo.list_resource_chunks(admin, "team:v11", res_priv.id) == []

    # Resource hybrid search enforces ACL + tag SQL pushdown
    q_priv_emb = deterministic_embed(res_priv_content, dim)
    admin_chunk_hits = await repo.hybrid_search_resources(
        admin, "team:v11", "ALPHA_PRIVATE_SECRET", q_priv_emb, top_k=10
    )
    assert all(c.resource_id != res_priv.id for c in admin_chunk_hits)

    pg_chunk_hits = await repo.hybrid_search_resources(
        bob,
        "team:v11",
        "PostgreSQL HNSW",
        deterministic_embed("PostgreSQL HNSW", dim),
        top_k=5,
        filters=RecallFilters(tags=["postgres"]),
    )
    assert pg_chunk_hits
    assert {c.resource_id for c in pg_chunk_hits} == {res_team.id}
    assert pg_chunk_hits[0].id == "chk_v11_team_0"
    assert (
        await repo.hybrid_search_resources(
            bob,
            "team:v11",
            "PostgreSQL",
            deterministic_embed("PostgreSQL", dim),
            top_k=5,
            filters=RecallFilters(tags=[]),
        )
        == []
    )

    # 3. memory_tags on memory_items + RecallFilters.tags SQL pushdown + list_space_tags ACL
    mem_alice_tagged = MemoryItem(
        id="mem_v11_tagged_pg",
        tenant_id=tenant_id,
        space_id="team:v11",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://team/v11/db.md",
        text="团队主库采用 PostgreSQL 16",
        content_hash="h_v11_pg",
        valid_from=t1,
    )
    mem_alice_priv = MemoryItem(
        id="mem_v11_priv_secret",
        tenant_id=tenant_id,
        space_id="team:v11",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/alice/secret.md",
        text="ALPHA_PRIVATE_MEM_SECRET",
        content_hash="h_v11_priv",
        valid_from=t1,
    )
    await repo.upsert_memory(
        alice, mem_alice_tagged, deterministic_embed(mem_alice_tagged.text, dim)
    )
    await repo.upsert_memory(alice, mem_alice_priv, deterministic_embed(mem_alice_priv.text, dim))
    await repo.upsert_tags(
        alice,
        "team:v11",
        target_kind="memory",
        target_id=mem_alice_tagged.id,
        subject_id="alice",
        visibility=Visibility.TEAM,
        uri_path=mem_alice_tagged.uri_path,
        agent_id="claude",
        tags=["postgres", "infra"],
    )
    await repo.upsert_tags(
        alice,
        "team:v11",
        target_kind="memory",
        target_id=mem_alice_priv.id,
        subject_id="alice",
        visibility=Visibility.PRIVATE,
        uri_path=mem_alice_priv.uri_path,
        agent_id="claude",
        tags=["secret_mem_only"],
    )

    tag_hits = await repo.hybrid_search(
        bob,
        "team:v11",
        "数据库",
        deterministic_embed("数据库", dim),
        top_k=5,
        filters=RecallFilters(tags=["postgres"]),
    )
    assert [m.id for m in tag_hits] == [mem_alice_tagged.id]

    # list_space_tags strictly respects 4-tier ACL (admin/bob never see Alice's private tags)
    bob_tags, bob_tag_total = await repo.list_space_tags(bob, "team:v11")
    bob_tag_map = {t.tag: t for t in bob_tags}
    assert "secret" not in bob_tag_map
    assert "secret_mem_only" not in bob_tag_map
    assert "audit" not in bob_tag_map
    assert bob_tag_map["postgres"].count == 2
    assert bob_tag_map["postgres"].memory_count == 1
    assert bob_tag_map["postgres"].resource_count == 1
    assert bob_tag_total == len(bob_tags)

    prefixed_tags, prefixed_total = await repo.list_space_tags(
        bob, "team:v11", prefix="post", limit=1, offset=0
    )
    assert [t.tag for t in prefixed_tags] == ["postgres"]
    assert prefixed_total == 1

    # 4. scan_grep_candidates enforces 4-tier SQL ACL (admin cannot see Alice's private rows)
    admin_cands = await repo.scan_grep_candidates(admin, "team:v11", uri_prefix="mem://")
    admin_cand_texts = [c.text for c in admin_cands]
    assert all("ALPHA_PRIVATE_SECRET" not in t for t in admin_cand_texts)
    assert all("ALPHA_PRIVATE_MEM_SECRET" not in t for t in admin_cand_texts)
    assert any("ALPHA_TEAM_MARKER" in t for t in admin_cand_texts)
    assert any("ALPHA_RESTRICTED_AUDIT" in t for t in admin_cand_texts)

    # 5. get_latest_source_for_external_ref supports base & delta sources
    src_base = MemorySource(
        id="src_v11_pref_1",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="alice",
        external_ref="sess-v11",
        content="Turn 1",
        content_hash=hashlib.md5(b"Turn 1").hexdigest(),
        metadata={"prefix_external_ref": "sess-v11", "prefix_full_text": "Turn 1"},
        created_at=t1,
    )
    src_delta = MemorySource(
        id="src_v11_pref_2",
        tenant_id=tenant_id,
        space_id="team:v11",
        subject_id="alice",
        external_ref="sess-v11#delta:abc",
        content="Turn 2",
        content_hash=hashlib.md5(b"Turn 2").hexdigest(),
        metadata={
            "prefix_external_ref": "sess-v11",
            "prefix_full_text": "Turn 1\nTurn 2",
            "prefix_diff_applied": True,
        },
        created_at=t2,
    )
    await repo.save_source(alice, src_base)
    await repo.save_source(alice, src_delta)
    latest_ref = await repo.get_latest_source_for_external_ref(
        alice, "team:v11", "alice", "sess-v11"
    )
    assert latest_ref is not None and latest_ref.id == src_delta.id

    # 6. get_tenant_resource_usage counts active resource bytes without inflating active_memories
    usage_before = await repo.get_tenant_resource_usage(tenant_id, month_start=t1)
    assert usage_before.active_memories == 2  # only memory_items, NOT resources/chunks!
    min_resource_bytes = sum(
        len(c.encode("utf-8"))
        for c in (res_priv_content, res_team_content, res_rest_content, res_bob_content)
    )
    assert usage_before.storage_bytes >= min_resource_bytes

    # 7. delete_resource enforces 4-tier write/delete ACL (admin CANNOT delete Alice's private)
    with pytest.raises(PermissionError):
        await repo.delete_resource(admin, "team:v11", res_priv.id)
    with pytest.raises(PermissionError):
        await repo.delete_resource(bob, "team:v11", res_rest.id)
    assert await repo.delete_resource(alice, "team:v11", "res_nonexistent") is None

    # 8. 19-table preview / cascade_erase_subject / verify_subject_erasure_residue zero residue
    preview = await repo.preview_subject_erasure(alice, "team:v11", "alice")
    assert preview["memory_resources"] == 2
    assert preview["resource_chunks"] == 3
    assert preview["memory_tags"] == 7  # 2 (res_priv) + 2 (res_team) + 2 (mem_pg) + 1 (mem_priv)

    erased = await repo.cascade_erase_subject(alice, "team:v11", "alice")
    assert erased["memory_resources"] == 2
    assert erased["resource_chunks"] == 3
    assert erased["memory_tags"] == 7

    residue = await repo.verify_subject_erasure_residue(alice, "team:v11", "alice")
    assert residue["memory_resources"] == 0
    assert residue["resource_chunks"] == 0
    assert residue["memory_tags"] == 0
    assert residue["resource_chunks_vec"] == 0
    assert residue["resource_chunks_fts"] == 0
    assert sum(residue.values()) == 0, residue

    # Bob's control resource, chunk, and tag survive intact; delete_resource removes Bob's cleanly
    assert await repo.get_resource(bob, "team:v11", res_bob.id) is not None
    bob_del = await repo.delete_resource(bob, "team:v11", res_bob.id)
    assert bob_del == {"resources": 1, "chunks": 1, "tags": 1}
    assert await repo.get_resource(bob, "team:v11", res_bob.id) is None
    # Clean up remaining boss resource so tenant_v11_m1_erase has 0 rows for SQLite audit
    await repo.cascade_erase_subject(admin, "team:v11", "boss")
    await repo.cascade_erase_subject(bob, "team:v11", "bob")


async def assert_v11_m2_evolution_mental_models_and_aliases_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Contract for 009 tables (mental_models, entity_aliases), temp valid_to & 21-table erasure."""
    tenant_id = "tenant_v11_m2_erase"
    now = datetime.now(UTC)
    past_start = now - timedelta(days=5)
    past_end = now - timedelta(days=1)
    future_end = now + timedelta(days=7)

    admin = RequestContext(
        tenant_id=tenant_id, user_id="boss", agent_id="agent_boss", roles=["admin"]
    )
    alice = RequestContext(
        tenant_id=tenant_id, user_id="alice", agent_id="agent_alice", roles=["member"]
    )
    bob = RequestContext(
        tenant_id=tenant_id, user_id="bob", agent_id="agent_bob", roles=["member"]
    )

    await repo.ensure_space(
        admin,
        SpaceRecord(
            id="team:evo",
            tenant_id=tenant_id,
            kind=SpaceKind.TEAM,
            owner_id="boss",
            default_visibility=Visibility.TEAM,
        ),
    )
    for member in ("alice", "bob"):
        await repo.grant_acl(
            admin,
            AclEntry(
                id=f"acl_v11m2_{member}",
                tenant_id=tenant_id,
                space_id="team:evo",
                resource_uri_prefix="mem://",
                principal_id=member,
                permission=AclPermission.WRITE,
            ),
        )

    # 1. Temporary event valid_to expiration: expired exits default recall, visible on as_of
    temp_expired = MemoryItem(
        id="mem_v11m2_temp_exp",
        tenant_id=tenant_id,
        space_id="team:evo",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/evo/events/temp_exp.md",
        text="临时发布冻结窗口 FreezeWindowExpired",
        content_hash="h_temp_exp",
        valid_from=past_start,
        valid_to=past_end,
        recorded_at=past_start,
        mentioned_at=past_start,
    )
    temp_active = MemoryItem(
        id="mem_v11m2_temp_act",
        tenant_id=tenant_id,
        space_id="team:evo",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/evo/events/temp_act.md",
        text="当前有效维护窗口 FreezeWindowActive",
        content_hash="h_temp_act",
        valid_from=past_start,
        valid_to=future_end,
        recorded_at=past_start,
        mentioned_at=past_start,
    )
    await repo.upsert_memory(alice, temp_expired, deterministic_embed(temp_expired.text, dim))
    await repo.upsert_memory(alice, temp_active, deterministic_embed(temp_active.text, dim))

    default_hits = await repo.hybrid_search(
        alice, "team:evo", "FreezeWindow", deterministic_embed("FreezeWindow", dim), top_k=10
    )
    default_ids = {m.id for m in default_hits}
    assert "mem_v11m2_temp_act" in default_ids
    assert "mem_v11m2_temp_exp" not in default_ids

    hist_hits = await repo.hybrid_search(
        alice,
        "team:evo",
        "FreezeWindow",
        deterministic_embed("FreezeWindow", dim),
        as_of=past_start + timedelta(days=1),
        top_k=10,
    )
    hist_ids = {m.id for m in hist_hits}
    assert "mem_v11m2_temp_exp" in hist_ids
    assert "mem_v11m2_temp_act" in hist_ids

    # 2. Mental Models CRUD + SQL 4-tier ACL (admin cannot read/delete Alice's private page)
    mm_priv = await repo.upsert_mental_model(
        alice,
        MentalModelRecord(
            id="mm_priv_alice",
            tenant_id=tenant_id,
            space_id="team:evo",
            slug="career-notes",
            title="Alice Private Notes",
            topic_query="career",
            visibility=Visibility.PRIVATE,
            owner_scope="user:alice",
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://private/alice/mental-models/career-notes.md",
            summary_md="# Alice Private Notes\nPRIVATE_MM_SECRET",
            source_memory_ids=["mem_v11m2_temp_act"],
            evidence_count=1,
            created_at=now,
            updated_at=now,
            refreshed_at=now,
        ),
    )
    mm_team = await repo.upsert_mental_model(
        admin,
        MentalModelRecord(
            id="mm_team_arch",
            tenant_id=tenant_id,
            space_id="team:evo",
            slug="architecture",
            title="Team Architecture",
            topic_query="architecture",
            visibility=Visibility.TEAM,
            owner_scope="team",
            user_id="boss",
            agent_id="agent_boss",
            uri_path="mem://team/evo/mental-models/architecture.md",
            summary_md="# Team Architecture\nPG16 FORCE RLS",
            source_memory_ids=["mem_v11m2_temp_act"],
            evidence_count=1,
            created_at=now,
            updated_at=now,
            refreshed_at=now,
        ),
    )
    assert mm_priv.slug == "career-notes" and mm_team.slug == "architecture"
    assert await repo.get_mental_model(alice, "team:evo", "career-notes") is not None
    assert await repo.get_mental_model(admin, "team:evo", "career-notes") is None
    assert await repo.get_mental_model(bob, "team:evo", "architecture") is not None
    admin_mms = await repo.list_mental_models(admin, "team:evo")
    assert [m.slug for m in admin_mms] == ["architecture"]
    with pytest.raises(PermissionError):
        await repo.delete_mental_model(admin, "team:evo", "career-notes")

    # 3. Entity Aliases: strictly same-visibility-bucket resolution + 4-tier ACL
    ent_team = await repo.upsert_entity(
        admin,
        EntityRecord(
            id="ent_v11m2_pg",
            tenant_id=tenant_id,
            space_id="team:evo",
            visibility=Visibility.TEAM,
            user_id="boss",
            agent_id="agent_boss",
            uri_path="mem://team/evo/infra.md",
            name="PostgreSQL",
            canonical_name="postgresql",
            entity_type="database",
        ),
    )
    ent_priv = await repo.upsert_entity(
        alice,
        EntityRecord(
            id="ent_v11m2_priv_pg",
            tenant_id=tenant_id,
            space_id="team:evo",
            visibility=Visibility.PRIVATE,
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://private/alice/pg.md",
            name="PrivatePG",
            canonical_name="privatepg",
            entity_type="database",
        ),
    )
    alias_team = await repo.upsert_entity_alias(
        admin,
        EntityAliasRecord(
            id="ealias_team_pg16",
            tenant_id=tenant_id,
            space_id="team:evo",
            visibility=Visibility.TEAM,
            owner_scope="team",
            user_id="boss",
            agent_id="agent_boss",
            uri_path="mem://team/evo/infra.md",
            entity_id=ent_team.id,
            alias_name="PG16",
            canonical_alias="pg16",
        ),
    )
    alias_priv = await repo.upsert_entity_alias(
        alice,
        EntityAliasRecord(
            id="ealias_priv_secret",
            tenant_id=tenant_id,
            space_id="team:evo",
            visibility=Visibility.PRIVATE,
            owner_scope="user:alice",
            user_id="alice",
            agent_id="agent_alice",
            uri_path="mem://private/alice/pg.md",
            entity_id=ent_priv.id,
            alias_name="SecretDB",
            canonical_alias="secretdb",
        ),
    )
    assert alias_team.entity_id == ent_team.id and alias_priv.entity_id == ent_priv.id
    resolved_team = await repo.resolve_entity_alias(
        bob, "team:evo", Visibility.TEAM, "team", "pg16"
    )
    assert resolved_team is not None and resolved_team.id == ent_team.id
    assert (
        await repo.resolve_entity_alias(
            alice, "team:evo", Visibility.PRIVATE, "user:alice", "pg16"
        )
        is None
    )
    admin_aliases = await repo.list_entity_aliases(admin, "team:evo")
    assert {a.canonical_alias for a in admin_aliases} == {"pg16"}

    # 4. find_observations_by_parent_memory & update_memory_attrs_and_text (revision logged)
    obs = MemoryItem(
        id="obs_v11m2_1",
        tenant_id=tenant_id,
        space_id="team:evo",
        user_id="alice",
        agent_id="agent_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/evo/observations/obs_v11m2_1.md",
        layer=MemoryLayer.L2_OBSERVATION,
        fact_type=FactType.WORLD,
        text="团队发布窗口观察初版",
        summary_l0="发布窗口观察",
        content_hash="h_obs_v11m2_1",
        attrs={"parent_memory_ids": [temp_active.id], "bucket_scope": "team"},
        proof_count=1,
        confidence=0.85,
    )
    await repo.commit_dream_observation(
        alice,
        obs,
        deterministic_embed(obs.text, dim),
        bucket_scope="team",
        expected_parent_versions={temp_active.id: temp_active.version},
        parent_source_pairs=[],
        supersede_existing_in_bucket=False,
    )
    linked_obs = await repo.find_observations_by_parent_memory(alice, "team:evo", temp_active.id)
    assert [m.id for m in linked_obs] == [obs.id]

    updated_obs = await repo.update_memory_attrs_and_text(
        alice,
        obs.id,
        text="团队发布窗口观察修订版",
        summary_l0="修订版观察",
        embedding=deterministic_embed("团队发布窗口观察修订版", dim),
        attrs_patch={"feedback_positive": 1, "feedback_weight": 1.15},
        proof_count=2,
        confidence=0.92,
        reason="dream_refine",
        actor_id="alice",
        remove_parent_memory_id=temp_active.id,
    )
    assert updated_obs is not None
    assert updated_obs.text == "团队发布窗口观察修订版"
    assert updated_obs.version == obs.version + 1
    assert updated_obs.proof_count == 2
    assert updated_obs.attrs.get("feedback_positive") == 1
    assert temp_active.id not in (updated_obs.attrs.get("parent_memory_ids") or [])
    revs = await repo.get_revisions(alice, obs.id)
    assert any(r.reason == "dream_refine" for r in revs)

    # 5. 21-table preview, cascade_erase_subject, verify_subject_erasure_residue zero residue
    preview = await repo.preview_subject_erasure(alice, "team:evo", "alice")
    assert preview["mental_models"] == 1
    assert preview["entity_aliases"] == 1
    erased = await repo.cascade_erase_subject(alice, "team:evo", "alice")
    assert erased["mental_models"] == 1
    assert erased["entity_aliases"] == 1
    residue = await repo.verify_subject_erasure_residue(alice, "team:evo", "alice")
    assert residue["mental_models"] == 0
    assert residue["entity_aliases"] == 0
    assert sum(residue.values()) == 0, residue

    # Cleanup remaining boss rows so SQLite 0-residue audit passes
    await repo.cascade_erase_subject(admin, "team:evo", "boss")
    await repo.cascade_erase_subject(bob, "team:evo", "bob")


async def assert_v11_m3_scoped_api_keys_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Dual-DB contract for 010_v11_scoped_keys.sql (RLS, ACL, revoke & 22-table 0-residue)."""
    del dim
    tenant_a = "tenant_v11_m3_a"
    tenant_b = "tenant_v11_m3_b"
    owner_a = RequestContext(tenant_id=tenant_a, user_id="alice", agent_id="dev", roles=["owner"])
    member_a = RequestContext(tenant_id=tenant_a, user_id="bob", agent_id="dev", roles=["member"])
    owner_b = RequestContext(tenant_id=tenant_b, user_id="alice", agent_id="dev", roles=["owner"])
    space = "team:m3_keys"

    await repo.ensure_space(
        owner_a,
        SpaceRecord(
            id=space,
            tenant_id=tenant_a,
            kind=SpaceKind.TEAM,
            owner_id="alice",
            default_visibility=Visibility.TEAM,
        ),
    )

    rec = ScopedApiKeyRecord(
        id="skey_api_m3_001",
        tenant_id=tenant_a,
        space_id=space,
        name="ci-runner",
        key_prefix="mh_sk_test1234",
        key_hash="a" * 64,
        permissions=["read", "write"],
        created_by="alice",
    )
    created = await repo.create_scoped_api_key(owner_a, rec)
    assert created.id == rec.id
    assert created.key_hash == "a" * 64

    # Non-owner member cannot list, create, or revoke
    with pytest.raises(PermissionError):
        await repo.list_scoped_api_keys(member_a, space)
    with pytest.raises(PermissionError):
        await repo.revoke_scoped_api_key(member_a, space, rec.id)

    # Cross-tenant hash lookup MUST return None (PG16 FORCE RLS & SQLite tenant predicate)
    assert await repo.get_scoped_api_key_by_hash(tenant_b, "a" * 64) is None
    assert await repo.get_scoped_api_key_by_hash(tenant_a, "a" * 64) is not None
    assert await repo.list_scoped_api_keys(owner_a, space) == [created]
    with pytest.raises(PermissionError):
        await repo.list_scoped_api_keys(owner_b, space)

    # Revoke marks revoked_at idempotently
    assert await repo.revoke_scoped_api_key(owner_a, space, rec.id) is True
    assert await repo.revoke_scoped_api_key(owner_a, space, rec.id) is False
    fetched = await repo.get_scoped_api_key_by_hash(tenant_a, "a" * 64)
    assert fetched is not None and fetched.revoked_at is not None

    # Preview + cascade_erase_subject + verify_subject_erasure_residue leave 0 residue
    prev = await repo.preview_subject_erasure(owner_a, space, "alice")
    assert prev["scoped_api_keys"] == 1
    erased = await repo.cascade_erase_subject(owner_a, space, "alice")
    assert erased["scoped_api_keys"] == 1
    res = await repo.verify_subject_erasure_residue(owner_a, space, "alice")
    assert res["scoped_api_keys"] == 0
    assert sum(res.values()) == 0, res


async def assert_v12_m2_connectors_cursors_and_source_memories_contract(
    repo: StorageRepository, dim: int
) -> None:
    """Dual-DB contract for 012 sync_connectors/sync_cursors, ACL, source lookup & 25-table RTBF."""
    tenant_id = "tenant_v12_m2_erase"
    other_tenant = RequestContext(
        tenant_id="tenant_v12_m2_other", user_id="boss", agent_id="ag_boss", roles=["admin"]
    )
    owner = RequestContext(
        tenant_id=tenant_id, user_id="lead", agent_id="ag_lead", roles=["member"]
    )
    admin = RequestContext(
        tenant_id=tenant_id, user_id="boss", agent_id="ag_boss", roles=["admin"]
    )
    alice = RequestContext(
        tenant_id=tenant_id, user_id="alice", agent_id="ag_alice", roles=["member"]
    )
    bob_ro = RequestContext(
        tenant_id=tenant_id, user_id="bob", agent_id="ag_bob", roles=["member"]
    )
    space = "team:m2_sync"

    await repo.ensure_space(
        owner,
        SpaceRecord(
            id=space,
            tenant_id=tenant_id,
            kind=SpaceKind.TEAM,
            owner_id="lead",
            default_visibility=Visibility.TEAM,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_v12m2_alice_w",
            tenant_id=tenant_id,
            space_id=space,
            resource_uri_prefix="mem://",
            principal_id="alice",
            permission=AclPermission.WRITE,
        ),
    )
    await repo.grant_acl(
        owner,
        AclEntry(
            id="acl_v12m2_bob_r",
            tenant_id=tenant_id,
            space_id=space,
            resource_uri_prefix="mem://",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )

    # Anti-laundering: write-ACL member CANNOT create a TEAM connector
    with pytest.raises(PermissionError):
        await repo.upsert_sync_connector(
            alice,
            SyncConnectorRecord(
                id="conn_v12m2_launder",
                tenant_id=tenant_id,
                space_id=space,
                subject_id="alice",
                agent_id="ag_alice",
                kind=ConnectorKind.WATCH,
                name="launder",
                visibility=Visibility.TEAM,
            ),
        )

    # Alice creates PRIVATE connector; space owner creates TEAM connector
    c_priv = await repo.upsert_sync_connector(
        alice,
        SyncConnectorRecord(
            id="conn_v12m2_priv",
            tenant_id=tenant_id,
            space_id=space,
            subject_id="alice",
            agent_id="ag_alice",
            kind=ConnectorKind.WATCH,
            name="alice-notes",
            visibility=Visibility.PRIVATE,
            uri_path="mem://private/alice/connectors/watch/",
            credential_ref="env:ALICE_SYNC_TOKEN",
            config={"interval_s": 5},
        ),
    )
    c_team = await repo.upsert_sync_connector(
        owner,
        SyncConnectorRecord(
            id="conn_v12m2_team",
            tenant_id=tenant_id,
            space_id=space,
            subject_id="lead",
            agent_id="ag_lead",
            kind=ConnectorKind.GIT,
            name="team-repo",
            visibility=Visibility.TEAM,
            uri_path="mem://team/m2_sync/connectors/git/",
            config={"max_commits": 25},
        ),
    )
    assert c_priv.cursor_count == 0 and c_team.cursor_count == 0

    # ACL isolation: admin cannot read Alice's PRIVATE connector; cross-tenant sees 0
    assert await repo.get_sync_connector(admin, c_priv.id) is None
    assert await repo.get_sync_connector(other_tenant, c_team.id) is None
    assert await repo.get_sync_connector(bob_ro, c_team.id) is not None

    # Cursor upsert, wrong-space guard, read/write ACL, tombstone & reactivation
    with pytest.raises(InvalidInputError):
        await repo.upsert_sync_cursor(
            alice,
            SyncCursorRecord(
                id="cur_v12m2_bad_space",
                tenant_id=tenant_id,
                connector_id=c_priv.id,
                space_id="team:wrong",
                subject_id="alice",
                external_id="file:bad.md",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_sync_cursor(
            bob_ro,
            SyncCursorRecord(
                id="cur_v12m2_bob_denied",
                tenant_id=tenant_id,
                connector_id=c_team.id,
                space_id=space,
                subject_id="bob",
                external_id="commit:abc",
            ),
        )

    cur1 = await repo.upsert_sync_cursor(
        alice,
        SyncCursorRecord(
            id="cur_v12m2_1",
            tenant_id=tenant_id,
            connector_id=c_priv.id,
            space_id=space,
            subject_id="alice",
            external_id="file:README.md",
            content_sha256="1" * 64,
            source_id="src_v12m2_1",
            uri_path="mem://private/alice/connectors/watch/README.md",
        ),
    )
    assert cur1.status == SyncCursorStatus.ACTIVE
    reloaded = await repo.get_sync_connector(alice, c_priv.id)
    assert reloaded is not None and reloaded.cursor_count == 1 and reloaded.last_sync_at is not None

    tombstoned = await repo.tombstone_sync_cursors(alice, c_priv.id, ["file:README.md"])
    assert len(tombstoned) == 1 and tombstoned[0].status == SyncCursorStatus.TOMBSTONED
    assert tombstoned[0].tombstoned_at is not None
    assert await repo.tombstone_sync_cursors(alice, c_priv.id, ["file:README.md"]) == []

    # list_active_memories_by_source enforces SQL 4-tier ACL + active valid_to IS NULL
    src_doc = MemorySource(
        id="src_v12m2_1",
        tenant_id=tenant_id,
        space_id=space,
        subject_id="alice",
        content="README 内容",
        content_hash="h_src_v12m2_1",
        operation_id="op_v12m2_1",
    )
    await repo.save_source(alice, src_doc)
    mem_priv = MemoryItem(
        id="mem_v12m2_priv",
        tenant_id=tenant_id,
        space_id=space,
        user_id="alice",
        agent_id="ag_alice",
        visibility=Visibility.PRIVATE,
        uri_path="mem://private/alice/doc.md",
        text="私有源记忆",
        content_hash="h_mem_v12m2_priv",
        source_ids=["src_v12m2_1"],
    )
    mem_team = MemoryItem(
        id="mem_v12m2_team",
        tenant_id=tenant_id,
        space_id=space,
        user_id="alice",
        agent_id="ag_alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/m2_sync/doc.md",
        text="团队源记忆",
        content_hash="h_mem_v12m2_team",
        source_ids=["src_v12m2_1"],
    )
    await repo.upsert_memory(alice, mem_priv, deterministic_embed(mem_priv.text, dim))
    await repo.upsert_memory(alice, mem_team, deterministic_embed(mem_team.text, dim))
    assert {
        m.id for m in await repo.list_active_memories_by_source(alice, space, "src_v12m2_1")
    } == {"mem_v12m2_priv", "mem_v12m2_team"}
    assert [
        m.id for m in await repo.list_active_memories_by_source(admin, space, "src_v12m2_1")
    ] == ["mem_v12m2_team"]
    assert await repo.list_active_memories_by_source(other_tenant, space, "src_v12m2_1") == []

    # 25-table RTBF erasure leaves 0 residue for alice (and clean up lead for SQLite audit)
    prev = await repo.preview_subject_erasure(alice, space, "alice")
    assert prev["sync_connectors"] == 1 and prev["sync_cursors"] == 1
    erased = await repo.cascade_erase_subject(alice, space, "alice")
    assert erased["sync_connectors"] == 1 and erased["sync_cursors"] == 1
    residue = await repo.verify_subject_erasure_residue(alice, space, "alice")
    assert len(residue) == 25
    assert residue["sync_connectors"] == 0 and residue["sync_cursors"] == 0
    assert sum(residue.values()) == 0, residue

    assert await repo.delete_sync_connector(owner, c_team.id) is True
    assert await repo.delete_sync_connector(owner, c_team.id) is False


async def run_storage_contract_suite(repo: StorageRepository, dim: int) -> None:
    await assert_bitemporal_and_hybrid_search(repo, dim)
    await assert_zero_acl_and_cross_tenant_leakage(repo, dim)
    await assert_zero_cascade_erasure_residue(repo, dim)
    await assert_profile_acl_isolation(repo, dim)
    await assert_fts_partial_token_or_parity(repo, dim)
    await assert_recall_filters_sql_pushdown(repo, dim)
    await assert_get_memory_acl_contract(repo, dim)
    await assert_slots_and_event_idempotency_contract(repo, dim)
    await assert_review_queue_and_config_contract(repo, dim)
    await assert_light_graph_and_erasure_contract(repo, dim)
    await assert_dream_consolidation_and_erasure_contract(repo, dim)
    await assert_reflect_provenance_acl_and_erasure_contract(repo, dim)
    await assert_v10_subject_keys_and_cold_archive_contract(repo, dim)
    await assert_v10_m2_erasure_preview_verify_and_audit_contract(repo, dim)
    await assert_v10_m3_quotas_and_usage_ledger_contract(repo, dim)
    await assert_v11_m1_resources_tags_grep_and_erasure_contract(repo, dim)
    await assert_v11_m2_evolution_mental_models_and_aliases_contract(repo, dim)
    await assert_v11_m3_scoped_api_keys_contract(repo, dim)
    await assert_v12_m2_connectors_cursors_and_source_memories_contract(repo, dim)
