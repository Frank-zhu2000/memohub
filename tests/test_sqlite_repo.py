"""Tests for SqliteRepository: WAL, sqlite-vec, jieba FTS5, 4-tier ACL, bi-temporal, erasure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from memohub.exceptions import EmbeddingDimensionError
from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractStatus,
    FactType,
    MemoryItem,
    MemorySource,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import deterministic_embed
from tests.storage_contract import (
    assert_bitemporal_and_hybrid_search,
    assert_fts_partial_token_or_parity,
    assert_get_memory_acl_contract,
    assert_profile_acl_isolation,
    assert_recall_filters_sql_pushdown,
    assert_zero_acl_and_cross_tenant_leakage,
    assert_zero_cascade_erasure_residue,
)


async def test_sqlite_contract_bitemporal_acl_and_erasure(tmp_path: Path) -> None:
    repo = SqliteRepository(str(tmp_path / "memohub.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        await assert_bitemporal_and_hybrid_search(repo, dim=16)
        await assert_zero_acl_and_cross_tenant_leakage(repo, dim=16)
        await assert_zero_cascade_erasure_residue(repo, dim=16)
        await assert_profile_acl_isolation(repo, dim=16)
        await assert_fts_partial_token_or_parity(repo, dim=16)
        await assert_recall_filters_sql_pushdown(repo, dim=16)
        await assert_get_memory_acl_contract(repo, dim=16)

        # Verify SQLite vec0 and FTS5 tables have strictly 0 residue for erased tenant
        assert repo._conn is not None
        vec_cnt = repo._conn.execute(
            "SELECT COUNT(*) FROM memory_vec WHERE tenant_id = ? AND space_id = ?",
            ("tenant_erase", "personal:charlie"),
        ).fetchone()[0]
        fts_cnt = repo._conn.execute(
            "SELECT COUNT(*) FROM memory_fts WHERE tenant_id = ? AND space_id = ?",
            ("tenant_erase", "personal:charlie"),
        ).fetchone()[0]
        assert vec_cnt == 0
        assert fts_cnt == 0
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
