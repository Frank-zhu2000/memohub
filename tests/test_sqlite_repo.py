"""Tests for SqliteRepository: WAL, sqlite-vec, jieba FTS5, 4-tier ACL, bi-temporal, erasure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from memohub.exceptions import EmbeddingDimensionError
from memohub.models import (
    AclEntry,
    AclPermission,
    EntityRecord,
    ExtractStatus,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemorySource,
    RecallFilters,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import deterministic_embed
from tests.storage_contract import run_storage_contract_suite


async def test_sqlite_contract_bitemporal_acl_and_erasure(tmp_path: Path) -> None:
    repo = SqliteRepository(str(tmp_path / "memohub.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        await run_storage_contract_suite(repo, dim=16)

        # Verify all 21 SQLite subject tables + virtual indexes have strictly 0 residue
        assert repo._conn is not None
        for erased_tenant in (
            "tenant_erase",
            "tenant_graph_erase",
            "tenant_dream_erase",
            "tenant_v11_m1_erase",
            "tenant_v11_m2_erase",
            "tenant_v12_m2_erase",
        ):
            for table in (
                "memory_items",
                "memory_sources",
                "memory_vec",
                "memory_fts",
                "memory_provenance",
                "memory_revisions",
                "user_profiles",
                "memory_slots",
                "review_queue",
                "entities",
                "memory_links",
                "memory_resources",
                "resource_chunks",
                "resource_chunks_vec",
                "resource_chunks_fts",
                "memory_tags",
                "mental_models",
                "entity_aliases",
                "memory_attachments",
                "sync_cursors",
                "sync_connectors",
            ):
                cnt = repo._conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ?",
                    (erased_tenant,),
                ).fetchone()[0]
                assert cnt == 0, f"Expected 0 rows in {table} for {erased_tenant}, got {cnt}"
    finally:
        await repo.close()


async def test_sqlite_persists_across_reopen_and_validates_dim(tmp_path: Path) -> None:
    db_file = tmp_path / "中文路径子目录" / "memohub.db"
    ctx = RequestContext(tenant_id="local", user_id="owner", agent_id="claude", roles=["owner"])
    repo1 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo1.init_schema()
    item = MemoryItem(
        id="mem_persist_1",
        tenant_id="local",
        space_id="personal:owner",
        user_id="owner",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/owner/memories/preferences/uv.md",
        text="Python 项目统一使用 uv 管理依赖",
        content_hash="hp1",
    )
    await repo1.upsert_memory(ctx, item, deterministic_embed(item.text, 16))

    with pytest.raises(EmbeddingDimensionError):
        await repo1.upsert_memory(ctx, item, [0.1, 0.2])

    await repo1.close()

    # Reopen from disk and confirm vector + Chinese FTS5 recall works
    repo2 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo2.init_schema()
    try:
        hits = await repo2.hybrid_search(
            ctx,
            "personal:owner",
            "uv 依赖管理",
            deterministic_embed("uv 依赖管理", 16),
            top_k=5,
        )
        assert [m.id for m in hits] == ["mem_persist_1"]

        # Empty/punctuation-only query runs vector-only cleanly without FTS5 syntax error
        vec_only_hits = await repo2.hybrid_search(
            ctx,
            "personal:owner",
            "--- ??? !!!",
            deterministic_embed("uv 依赖管理", 16),
            top_k=5,
        )
        assert [m.id for m in vec_only_hits] == ["mem_persist_1"]
    finally:
        await repo2.close()


async def test_sqlite_queue_dedup_reinforce_and_provenance_acl(tmp_path: Path) -> None:
    repo = SqliteRepository(str(tmp_path / "queue.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        alice = RequestContext(tenant_id="t1", user_id="alice", agent_id="claude", roles=["member"])
        bob = RequestContext(tenant_id="t1", user_id="bob", agent_id="claude", roles=["member"])
        owner_ctx = RequestContext(
            tenant_id="t1", user_id="lead", agent_id="claude", roles=["member"]
        )
        await repo.ensure_space(
            owner_ctx,
            SpaceRecord(id="team:alpha", tenant_id="t1", kind=SpaceKind.TEAM, owner_id="lead"),
        )

        s1 = MemorySource(
            id="src_1",
            tenant_id="t1",
            space_id="team:alpha",
            subject_id="alice",
            content="偏好：使用 uv",
            content_hash="hash_s1",
            operation_id="op_1",
        )
        s2 = MemorySource(
            id="src_2",
            tenant_id="t1",
            space_id="team:alpha",
            subject_id="alice",
            content="再次强调使用 uv",
            content_hash="hash_s2",
            operation_id="op_2",
        )
        s3 = MemorySource(
            id="src_3",
            tenant_id="t1",
            space_id="team:alpha",
            subject_id="alice",
            content="第三条消息",
            content_hash="hash_s3",
            operation_id="op_3",
        )
        await repo.save_source(alice, s1)
        await repo.save_source(alice, s2)
        await repo.save_source(alice, s3)

        # Claim pending transitions pending -> processing atomically
        claimed = await repo.claim_pending_sources("t1", "team:alpha", "alice", limit=2)
        assert [s.id for s in claimed] == ["src_1", "src_2"]
        assert all(s.extract_status == ExtractStatus.PROCESSING for s in claimed)

        # Remaining pending is only src_3
        claimed_next = await repo.claim_pending_sources("t1", "team:alpha", "alice", limit=5)
        assert [s.id for s in claimed_next] == ["src_3"]

        # Wrong tenant_id does not alter status; matching tenant_id updates cleanly
        await repo.mark_sources_status(["src_1", "src_2"], ExtractStatus.DONE, tenant_id="t1")
        await repo.mark_sources_status(["src_3"], ExtractStatus.DONE, tenant_id="other_tenant")
        assert repo._conn is not None
        st3 = repo._conn.execute(
            "SELECT extract_status FROM memory_sources WHERE id = 'src_3'"
        ).fetchone()[0]
        assert st3 == "processing"
        await repo.mark_sources_status(["src_3"], ExtractStatus.FAILED, tenant_id="t1")
        assert await repo.claim_pending_sources("t1", "team:alpha", "alice", limit=5) == []

        # Upsert active fact + find_active_by_hash + reinforce_memory
        fact = MemoryItem(
            id="mem_uv",
            tenant_id="t1",
            space_id="team:alpha",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/alpha/alice/pref_uv.md",
            fact_type=FactType.PREFERENCE,
            text="Alice 偏好使用 uv",
            content_hash="md5_uv",
            source_ids=["src_1"],
        )
        await repo.upsert_memory(alice, fact, deterministic_embed(fact.text, 16))

        found = await repo.find_active_by_hash(alice, "team:alpha", "alice", "md5_uv")
        assert found is not None and found.id == "mem_uv"

        active_list = await repo.list_active_memories_for_subject(alice, "team:alpha", "alice")
        assert [m.id for m in active_list] == ["mem_uv"]

        reinforced = await repo.reinforce_memory(alice, "mem_uv", ["src_2"])
        assert reinforced is not None
        assert reinforced.proof_count == 2
        assert reinforced.version == 2
        assert set(reinforced.source_ids) == {"src_1", "src_2"}

        # Provenance ACL: Alice sees both sources, Bob sees ZERO for Alice's private memory
        alice_prov = await repo.get_provenance(alice, "mem_uv")
        assert {s.id for s in alice_prov} == {"src_1", "src_2"}
        assert await repo.get_provenance(bob, "mem_uv") == []

        # Literal prefix check for restricted ACL (underscore must NOT act as SQL LIKE wildcard)
        await repo.grant_acl(
            owner_ctx,
            AclEntry(
                id="acl_bob_literal",
                tenant_id="t1",
                space_id="team:alpha",
                resource_uri_prefix="mem://team/alpha/inc_1/",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )
        r_match = MemoryItem(
            id="mem_inc_match",
            tenant_id="t1",
            space_id="team:alpha",
            user_id="lead",
            agent_id="claude",
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/alpha/inc_1/report.md",
            text="事故 inc_1 报告",
            content_hash="hr1",
        )
        r_trap = MemoryItem(
            id="mem_inc_trap",
            tenant_id="t1",
            space_id="team:alpha",
            user_id="lead",
            agent_id="claude",
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/alpha/incX1/report.md",
            text="事故 incX1 报告",
            content_hash="hr2",
        )
        await repo.upsert_memory(owner_ctx, r_match, deterministic_embed(r_match.text, 16))
        await repo.upsert_memory(owner_ctx, r_trap, deterministic_embed(r_trap.text, 16))

        bob_uri_items = await repo.list_by_uri(bob, "team:alpha", "mem://team/alpha/")
        assert [m.id for m in bob_uri_items] == ["mem_inc_match"]

        # Space owner (non-admin) sees team item in space they own, not others' private items
        team_item = MemoryItem(
            id="mem_team_owner",
            tenant_id="t1",
            space_id="team:alpha",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/alpha/conventions/ruff.md",
            text="团队规范 ruff",
            content_hash="ht1",
        )
        await repo.upsert_memory(alice, team_item, deterministic_embed(team_item.text, 16))
        owner_team_hits = await repo.list_by_uri(
            owner_ctx, "team:alpha", "mem://team/alpha/conventions/"
        )
        assert [m.id for m in owner_team_hits] == ["mem_team_owner"]

        # Cascade erase with space_id=None erases subject across spaces while keeping others intact
        await repo.save_profile(
            alice,
            UserProfile(
                tenant_id="t1", space_id="team:alpha", subject_id="alice", static_facts=["a"]
            ),
        )
        await repo.save_profile(
            owner_ctx,
            UserProfile(
                tenant_id="t1", space_id="team:alpha", subject_id="lead", static_facts=["l"]
            ),
        )
        erased = await repo.cascade_erase_subject(alice, None, "alice")
        assert erased["items"] == 2  # mem_uv + mem_team_owner (alice's memories)
        assert erased["sources"] == 3
        assert erased["profiles"] == 1
        # Lead's restricted items & profile remain untouched; non-admin space owner still needs
        # explicit ACL or admin role for RESTRICTED items
        assert await repo.get_profile(owner_ctx, "team:alpha", "lead") is not None
        assert await repo.list_by_uri(owner_ctx, "team:alpha", "mem://team/alpha/inc") == []

        admin_ctx = RequestContext(
            tenant_id="t1", user_id="lead", agent_id="claude", roles=["admin"]
        )
        assert len(await repo.list_by_uri(admin_ctx, "team:alpha", "mem://team/alpha/inc")) == 2

        # Invalidation hides fact from find_active_by_hash and default list_by_uri, keeps as_of
        tz_plus8 = timezone(timedelta(hours=8))
        t_inv = datetime.now(UTC) + timedelta(minutes=5)
        assert await repo.invalidate_memory(admin_ctx, "mem_inc_match", t_inv, "archived") is True
        assert await repo.find_active_by_hash(admin_ctx, "team:alpha", "lead", "hr1") is None
        assert [
            m.id for m in await repo.list_by_uri(admin_ctx, "team:alpha", "mem://team/alpha/inc")
        ] == ["mem_inc_trap"]
        # Cross-timezone +08:00 as_of before t_inv replays both; at exact t_inv excludes match
        assert {
            m.id
            for m in await repo.list_by_uri(
                admin_ctx,
                "team:alpha",
                "mem://team/alpha/inc",
                as_of=datetime.now(tz_plus8),
            )
        } == {"mem_inc_match", "mem_inc_trap"}
        assert [
            m.id
            for m in await repo.list_by_uri(
                admin_ctx,
                "team:alpha",
                "mem://team/alpha/inc",
                as_of=t_inv.astimezone(tz_plus8),
            )
        ] == ["mem_inc_trap"]
    finally:
        await repo.close()


async def test_sqlite_vec_in_pushdown_over_4096_filtered_items(tmp_path: Path) -> None:
    repo = SqliteRepository(str(tmp_path / "large_mixed.db"), embedding_dim=4)
    await repo.init_schema()
    try:
        alice = RequestContext(
            tenant_id="t_big", user_id="alice", agent_id="claude", roles=["member"]
        )
        bob = RequestContext(
            tenant_id="t_big", user_id="bob", agent_id="claude", roles=["member"]
        )
        await repo.ensure_space(
            alice,
            SpaceRecord(id="team:big", tenant_id="t_big", kind=SpaceKind.TEAM, owner_id="alice"),
        )

        # Insert 4,150 items closer to query vector [1,0,0,0] that are unauthorized for bob
        # (private to alice) or invalidated, exceeding sqlite-vec's k=4096 cap if unfiltered.
        close_vec = [1.0, 0.0, 0.0, 0.0]
        target_vec = [0.0, 1.0, 0.0, 0.0]
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
        assert repo._conn is not None
        import sqlite_vec

        close_blob = sqlite_vec.serialize_float32(close_vec)
        with repo._tx() as conn:
            for i in range(4150):
                mid = f"noise_{i}"
                is_inv = i % 2 == 0
                owner = "bob" if is_inv else "alice"
                status = "invalidated" if is_inv else "active"
                valid_to = now_iso if is_inv else None
                conn.execute(
                    """
                    INSERT INTO memory_items (
                        id, tenant_id, space_id, user_id, agent_id, visibility, uri_path,
                        layer, fact_type, text, summary_l0, content_hash, fts_tokens, attrs_json,
                        valid_from, valid_to, recorded_at, expired_at, mentioned_at,
                        confidence, proof_count, status, extractor_model, prompt_version, version
                    ) VALUES (
                        ?, 't_big', 'team:big', ?, 'claude', 'private', ?,
                        'L1_fact', 'world', 'noise', 'noise', ?, 'noise', '{}',
                        ?, ?, ?, ?, ?, 0.9, 1, ?, '', 'v1', 1
                    )
                    """,
                    (
                        mid,
                        owner,
                        f"mem://team/big/{mid}.md",
                        f"h_{i}",
                        now_iso,
                        valid_to,
                        now_iso,
                        valid_to,
                        now_iso,
                        status,
                    ),
                )
                conn.execute(
                    "INSERT INTO memory_vec (memory_id, tenant_id, space_id, embedding) "
                    "VALUES (?, 't_big', 'team:big', ?)",
                    (mid, close_blob),
                )

        # Insert 1 active private memory for bob at orthogonal distance
        target = MemoryItem(
            id="bob_target",
            tenant_id="t_big",
            space_id="team:big",
            user_id="bob",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/big/bob/target.md",
            text="目标唯一活跃记忆",
            content_hash="htarget",
        )
        await repo.upsert_memory(bob, target, target_vec)

        hits = await repo.hybrid_search(
            bob,
            "team:big",
            "unmatched_fts_term",
            close_vec,
            top_k=5,
        )
        assert [m.id for m in hits] == ["bob_target"]
    finally:
        await repo.close()


async def test_sqlite_light_graph_persistence_and_zero_residue(tmp_path: Path) -> None:
    db_file = tmp_path / "轻图目录" / "memohub.db"
    ctx = RequestContext(tenant_id="t_persist", user_id="alice", agent_id="claude", roles=["owner"])
    repo1 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo1.init_schema()
    try:
        await repo1.ensure_space(
            ctx,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_persist",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
            ),
        )
        ent = await repo1.upsert_entity(
            ctx,
            EntityRecord(
                id="ent_p1",
                tenant_id="t_persist",
                space_id="personal:alice",
                visibility=Visibility.PRIVATE,
                user_id="alice",
                name="SQLite-Vec",
                canonical_name="sqlite-vec",
            ),
        )
        m1 = MemoryItem(
            id="mp_1",
            tenant_id="t_persist",
            space_id="personal:alice",
            user_id="alice",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/m1.md",
            text="使用 sqlite-vec 存储本地向量",
            content_hash="hp_m1",
            attrs={"entity_ids": [ent.id]},
        )
        m2 = MemoryItem(
            id="mp_2",
            tenant_id="t_persist",
            space_id="personal:alice",
            user_id="alice",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/m2.md",
            text="使用 FTS5 进行中文全文检索",
            content_hash="hp_m2",
            attrs={"entity_ids": [ent.id]},
        )
        await repo1.upsert_memory(ctx, m1, deterministic_embed(m1.text, 16))
        await repo1.upsert_memory(ctx, m2, deterministic_embed(m2.text, 16))
        await repo1.upsert_memory_link(
            ctx,
            MemoryLink(
                id="lp_1",
                tenant_id="t_persist",
                space_id="personal:alice",
                from_memory_id="mp_1",
                to_memory_id="mp_2",
                link_type=LinkType.ENTITY_COOCCURRENCE,
                entity_id=ent.id,
                weight=0.85,
            ),
        )
    finally:
        await repo1.close()

    repo2 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo2.init_schema()
    try:
        ents, links, nodes = await repo2.query_graph(
            ctx, "personal:alice", entity_name="sqlite-vec", hops=1
        )
        assert [e.id for e in ents] == ["ent_p1"]
        assert [lnk.id for lnk in links] == ["lp_1"]
        assert {n.id for n in nodes} == {"mp_1", "mp_2"}

        erased = await repo2.cascade_erase_subject(ctx, "personal:alice", "alice")
        assert erased["items"] == 2
        assert erased["memory_links"] == 1
        assert erased["entities"] == 1

        assert repo2._conn is not None
        assert (
            repo2._conn.execute(
                "SELECT COUNT(*) FROM entities WHERE tenant_id = 't_persist'"
            ).fetchone()[0]
            == 0
        )
        assert (
            repo2._conn.execute(
                "SELECT COUNT(*) FROM memory_links WHERE tenant_id = 't_persist'"
            ).fetchone()[0]
            == 0
        )

        # Verify canonical owner_scope cannot be spoofed and restricted entity write checks URI ACL
        admin_ctx = RequestContext(
            tenant_id="t_persist", user_id="boss", agent_id="claude", roles=["admin"]
        )
        member_ctx = RequestContext(
            tenant_id="t_persist", user_id="dave", agent_id="claude", roles=["member"]
        )
        await repo2.ensure_space(
            admin_ctx,
            SpaceRecord(
                id="team:uri_guard",
                tenant_id="t_persist",
                kind=SpaceKind.TEAM,
                owner_id="boss",
            ),
        )
        await repo2.grant_acl(
            admin_ctx,
            AclEntry(
                id="acl_dave_pub_write",
                tenant_id="t_persist",
                space_id="team:uri_guard",
                resource_uri_prefix="mem://team/uri_guard/public/",
                principal_id="dave",
                permission=AclPermission.WRITE,
            ),
        )
        spoofed = await repo2.upsert_entity(
            member_ctx,
            EntityRecord(
                tenant_id="t_persist",
                space_id="team:uri_guard",
                visibility=Visibility.PRIVATE,
                owner_scope="user:victim",
                user_id="dave",
                name="OwnPrivate",
                canonical_name="ownprivate",
            ),
        )
        assert spoofed.owner_scope == "user:dave"

        ok_rest = await repo2.upsert_entity(
            member_ctx,
            EntityRecord(
                tenant_id="t_persist",
                space_id="team:uri_guard",
                visibility=Visibility.RESTRICTED,
                user_id="dave",
                uri_path="mem://team/uri_guard/public/item.md",
                name="PublicBucketEnt",
                canonical_name="publicbucketent",
            ),
        )
        assert ok_rest.uri_path == "mem://team/uri_guard/public"
        with pytest.raises(PermissionError):
            await repo2.upsert_entity(
                member_ctx,
                EntityRecord(
                    tenant_id="t_persist",
                    space_id="team:uri_guard",
                    visibility=Visibility.RESTRICTED,
                    user_id="dave",
                    uri_path="mem://team/uri_guard/secret/item.md",
                    name="SecretBucketEnt",
                    canonical_name="secretbucketent",
                ),
            )
    finally:
        await repo2.close()


async def test_sqlite_dream_persistence_provenance_and_derived_l2_zero_residue(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "梦境持久化目录" / "memohub.db"
    admin = RequestContext(
        tenant_id="t_dream_disk", user_id="boss", agent_id="claude", roles=["admin"]
    )
    alice = RequestContext(
        tenant_id="t_dream_disk", user_id="alice", agent_id="claude", roles=["member"]
    )
    bob = RequestContext(
        tenant_id="t_dream_disk", user_id="bob", agent_id="claude", roles=["member"]
    )

    repo1 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo1.init_schema()
    try:
        await repo1.ensure_space(
            admin,
            SpaceRecord(
                id="team:disk_dream",
                tenant_id="t_dream_disk",
                kind=SpaceKind.TEAM,
                owner_id="boss",
            ),
        )
        for uid in ("alice", "bob"):
            await repo1.grant_acl(
                admin,
                AclEntry(
                    id=f"acl_dd_{uid}",
                    tenant_id="t_dream_disk",
                    space_id="team:disk_dream",
                    resource_uri_prefix="mem://team/disk_dream/",
                    principal_id=uid,
                    permission=AclPermission.WRITE,
                ),
            )

        src_a = MemorySource(
            id="src_dd_a",
            tenant_id="t_dream_disk",
            space_id="team:disk_dream",
            subject_id="alice",
            content="Alice 持久化测试事实",
            content_hash="h_src_dd_a",
            operation_id="op_dd_a",
        )
        src_b = MemorySource(
            id="src_dd_b",
            tenant_id="t_dream_disk",
            space_id="team:disk_dream",
            subject_id="bob",
            content="Bob 持久化测试事实",
            content_hash="h_src_dd_b",
            operation_id="op_dd_b",
        )
        await repo1.save_source(alice, src_a)
        await repo1.save_source(bob, src_b)

        m_a = await repo1.upsert_memory(
            alice,
            MemoryItem(
                id="m_dd_a",
                tenant_id="t_dream_disk",
                space_id="team:disk_dream",
                user_id="alice",
                visibility=Visibility.TEAM,
                uri_path="mem://team/disk_dream/a.md",
                text="Alice 负责队列调度模块",
                content_hash="h_m_dd_a",
                source_ids=[src_a.id],
            ),
            deterministic_embed("Alice 负责队列调度模块", 16),
        )
        m_b = await repo1.upsert_memory(
            bob,
            MemoryItem(
                id="m_dd_b",
                tenant_id="t_dream_disk",
                space_id="team:disk_dream",
                user_id="bob",
                visibility=Visibility.TEAM,
                uri_path="mem://team/disk_dream/b.md",
                text="Bob 负责持久化存储模块",
                content_hash="h_m_dd_b",
                source_ids=[src_b.id],
            ),
            deterministic_embed("Bob 负责持久化存储模块", 16),
        )
        obs = await repo1.commit_dream_observation(
            bob,
            MemoryItem(
                id="obs_dd_shared",
                tenant_id="t_dream_disk",
                space_id="team:disk_dream",
                user_id="bob",
                visibility=Visibility.TEAM,
                uri_path="mem://team/disk_dream/observations/obs_dd_shared.md",
                layer=MemoryLayer.L2_OBSERVATION,
                text="团队分工洞察：队列调度与持久化存储协作",
            ),
            deterministic_embed("团队分工洞察 队列调度与持久化存储协作", 16),
            bucket_scope="team",
            expected_parent_versions={m_a.id: 1, m_b.id: 1},
            parent_source_pairs=[(m_a.id, src_a.id), (m_b.id, src_b.id)],
        )
        assert obs is not None

        # Verify parent_memory_id rows in SQLite memory_provenance directly
        assert repo1._conn is not None
        prov_rows = repo1._conn.execute(
            """
            SELECT source_id, parent_memory_id
            FROM memory_provenance
            WHERE tenant_id = 't_dream_disk' AND memory_id = 'obs_dd_shared'
            ORDER BY source_id ASC
            """
        ).fetchall()
        assert [(r["source_id"], r["parent_memory_id"]) for r in prov_rows] == [
            ("src_dd_a", "m_dd_a"),
            ("src_dd_b", "m_dd_b"),
        ]

        # Also seed a provenance-only derived observation (attrs_json stripped of parent_memory_ids)
        # to prove memory_provenance.parent_memory_id alone triggers GDPR erasure closure.
        obs_prov_only = await repo1.commit_dream_observation(
            bob,
            MemoryItem(
                id="obs_dd_prov_only",
                tenant_id="t_dream_disk",
                space_id="team:disk_dream",
                user_id="bob",
                visibility=Visibility.TEAM,
                uri_path="mem://team/disk_dream/observations/obs_dd_prov_only.md",
                layer=MemoryLayer.L2_OBSERVATION,
                text="团队分工洞察：仅溯源血缘引用",
            ),
            deterministic_embed("团队分工洞察 仅溯源血缘引用", 16),
            bucket_scope="team",
            expected_parent_versions={m_a.id: 1, m_b.id: 1},
            parent_source_pairs=[(m_a.id, src_b.id)],
            supersede_existing_in_bucket=False,
        )
        assert obs_prov_only is not None
        with repo1._tx() as conn:
            conn.execute(
                "UPDATE memory_items SET attrs_json = '{}' WHERE id = 'obs_dd_prov_only'"
            )
    finally:
        await repo1.close()

    # Reopen from disk and confirm L2_observation recall + derived GDPR erasure zero residue
    repo2 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo2.init_schema()
    try:
        l2_hits = await repo2.hybrid_search(
            bob,
            "team:disk_dream",
            "团队分工洞察",
            deterministic_embed("团队分工洞察 队列调度与持久化存储协作", 16),
            top_k=10,
            filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
        )
        assert {m.id for m in l2_hits} == {"obs_dd_shared", "obs_dd_prov_only"}

        erased = await repo2.cascade_erase_subject(admin, "team:disk_dream", "alice")
        assert erased["items"] == 3  # m_dd_a + obs_dd_shared + obs_dd_prov_only
        assert erased["sources"] == 1

        # Verify strictly 0 residue for BOTH derived observations across every storage table
        assert repo2._conn is not None
        for wiped_id in ("m_dd_a", "obs_dd_shared", "obs_dd_prov_only"):
            for table, col in (
                ("memory_items", "id"),
                ("memory_vec", "memory_id"),
                ("memory_fts", "memory_id"),
                ("memory_provenance", "memory_id"),
                ("memory_revisions", "memory_id"),
                ("memory_links", "from_memory_id"),
                ("memory_links", "to_memory_id"),
            ):
                cnt = repo2._conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {col} = ?",
                    (wiped_id,),
                ).fetchone()[0]
                assert cnt == 0, f"Expected 0 rows in {table}.{col} for {wiped_id}, got {cnt}"

        # Bob's own L1 fact & its vector/FTS/provenance indices remain 100% intact!
        bob_l1_hits = await repo2.hybrid_search(
            bob,
            "team:disk_dream",
            "持久化存储",
            deterministic_embed("Bob 负责持久化存储模块", 16),
            top_k=5,
        )
        assert [m.id for m in bob_l1_hits] == ["m_dd_b"]
        assert [s.id for s in await repo2.get_provenance(bob, "m_dd_b")] == ["src_dd_b"]
    finally:
        await repo2.close()
