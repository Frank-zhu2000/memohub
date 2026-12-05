"""v1.1-M1 TDD tests: hybrid recall, query router, session dedup, diversity & fine degradation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.query_router import route_query
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    AclEntry,
    AclPermission,
    LinkType,
    MemoryItem,
    MemoryLink,
    RecallFilters,
    RecallRequest,
    RequestContext,
    RetainRequest,
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed


async def _make_engine(
    tmp_path: Path,
    *,
    cfg: Settings | None = None,
    router: FakeModelRouter | None = None,
    rerank_client: Any = None,
) -> MemoHubEngine:
    effective_cfg = cfg or Settings(
        mode="personal",
        sqlite_path=str(tmp_path / "recall.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
    )
    repo = SqliteRepository(effective_cfg.sqlite_path, embedding_dim=effective_cfg.embedding_dim)
    await repo.init_schema()
    guard = WriteGuard(block_prompt_injection=effective_cfg.block_prompt_injection)
    projector = UriProjector(effective_cfg.md_export_dir, enable_local_md=True)
    return MemoHubEngine(
        cfg=effective_cfg,
        repo=repo,
        guard=guard,
        router=router or FakeModelRouter(dim=effective_cfg.embedding_dim),
        projector=projector,
        rerank_client=rerank_client,
    )


def test_query_router_chinese_and_english_relative_time_and_explicit_as_of_precedence() -> None:
    fixed_now = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)  # Saturday

    route_last_week, win_last_week = route_query(
        "上周我们决定的数据库方案是什么", now=fixed_now
    )
    assert route_last_week.time_window_applied is True
    assert route_last_week.explicit_as_of_override is False
    assert win_last_week is not None
    assert win_last_week.start == datetime(2026, 11, 23, 0, 0, tzinfo=UTC)
    assert win_last_week.end == datetime(2026, 11, 30, 0, 0, tzinfo=UTC)

    route_yest, win_yest = route_query("昨天讨论的部署参数", now=fixed_now)
    assert route_yest.time_window_applied is True
    assert win_yest is not None
    assert win_yest.start == datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    assert win_yest.end == datetime(2026, 12, 5, 0, 0, tzinfo=UTC)

    route_days, win_days = route_query("最近7天的告警汇总", now=fixed_now)
    assert route_days.time_window_applied is True
    assert win_days is not None
    assert win_days.start == fixed_now - timedelta(days=7)

    route_month, win_month = route_query("2026年3月的压测结论", now=fixed_now)
    assert win_month is not None
    assert win_month.start == datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
    assert win_month.end == datetime(2026, 4, 1, 0, 0, tzinfo=UTC)

    route_en, win_en = route_query("what did we decide yesterday?", now=fixed_now)
    assert win_en is not None
    assert win_en.start == datetime(2026, 12, 4, 0, 0, tzinfo=UTC)

    # Explicit as_of MUST override parsed time window
    explicit_ts = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    route_override, win_override = route_query(
        "上周我们决定的数据库方案是什么", explicit_as_of=explicit_ts, now=fixed_now
    )
    assert route_override.explicit_as_of_override is True
    assert route_override.time_window_applied is False
    assert win_override is not None

    # Chitchat short-circuit is opt-in (default False)
    route_chat_default, _ = route_query("你好！", enable_short_circuit=False, now=fixed_now)
    assert route_chat_default.intent == "chitchat"
    assert route_chat_default.short_circuited is False

    route_chat_optin, _ = route_query("你好！", enable_short_circuit=True, now=fixed_now)
    assert route_chat_optin.intent == "chitchat"
    assert route_chat_optin.short_circuited is True


async def test_hybrid_search_mode_acl_isolation_and_chitchat_short_circuit(
    tmp_path: Path,
) -> None:
    router = FakeModelRouter(dim=16)
    engine = await _make_engine(tmp_path, router=router)
    await engine.start()
    try:
        alice = RequestContext(
            tenant_id="t_hyb", user_id="alice", agent_id="claude", roles=["admin"]
        )
        bob = RequestContext(
            tenant_id="t_hyb", user_id="bob", agent_id="codex", roles=["member"]
        )
        await engine.repo.ensure_space(
            alice,
            SpaceRecord(id="team:hyb", tenant_id="t_hyb", kind=SpaceKind.TEAM, owner_id="alice"),
        )
        await engine.repo.grant_acl(
            alice,
            AclEntry(
                id="acl_hyb_bob",
                tenant_id="t_hyb",
                space_id="team:hyb",
                resource_uri_prefix="mem://",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        # Retain 1 team memory + 1 team rag_only doc + 1 private Alice rag_only doc
        await engine.retain(
            alice,
            "team:hyb",
            RetainRequest(
                content="团队缓存架构统一使用 Redis 7",
                visibility=Visibility.TEAM,
                tags=["redis"],
            ),
        )
        await engine.flush_buffer(alice, "team:hyb")
        await engine.retain(
            alice,
            "team:hyb",
            RetainRequest(
                content="# Redis 运维手册\n生产 Redis 7 必须开启 AOF 持久化",
                visibility=Visibility.TEAM,
                task_type="rag_only",
                tags=["redis"],
            ),
        )
        await engine.retain(
            alice,
            "team:hyb",
            RetainRequest(
                content="# Alice 私有 Redis 密钥\nPRIVATE_REDIS_TOKEN_SECRET",
                visibility=Visibility.PRIVATE,
                task_type="rag_only",
                tags=["redis"],
            ),
        )

        # Default search_mode="memories" returns ONLY memory items (100% backward compatible)
        mem_only = await engine.recall(
            bob, "team:hyb", RecallRequest(query="Redis 7 持久化")
        )
        assert len(mem_only.items) == 1
        assert mem_only.resource_chunks == []

        # search_mode="resources" returns ONLY authorized resource chunks (0 ACL leak!)
        res_only = await engine.recall(
            bob,
            "team:hyb",
            RecallRequest(
                query="Redis 7 AOF 密钥",
                search_mode="resources",
                filters=RecallFilters(tags=["redis"]),
            ),
        )
        assert res_only.items == []
        assert len(res_only.resource_chunks) == 1
        assert "AOF" in res_only.resource_chunks[0].text
        assert all("PRIVATE_REDIS_TOKEN_SECRET" not in c.text for c in res_only.resource_chunks)

        # search_mode="hybrid" returns BOTH authorized memory items AND resource chunks
        hyb = await engine.recall(
            bob,
            "team:hyb",
            RecallRequest(
                query="Redis 7 持久化",
                search_mode="hybrid",
                filters=RecallFilters(tags=["redis"]),
                budget_tokens=2048,
            ),
        )
        assert len(hyb.items) == 1
        assert len(hyb.resource_chunks) == 1
        assert hyb.intent_route is not None and hyb.intent_route.intent == "hybrid"
        assert all("PRIVATE_REDIS_TOKEN_SECRET" not in c.text for c in hyb.resource_chunks)

        # Opt-in chitchat short-circuit makes ZERO embed calls
        embed_before = len(router.embed_calls)
        short = await engine.recall(
            bob,
            "team:hyb",
            RecallRequest(query="谢谢", enable_intent_short_circuit=True),
        )
        assert len(router.embed_calls) == embed_before
        assert short.items == []
        assert short.resource_chunks == []
        assert short.intent_route is not None and short.intent_route.short_circuited is True
    finally:
        await engine.aclose()


async def test_session_dedup_caller_scope_isolation_erasure_invalidation_and_diversity(
    tmp_path: Path,
) -> None:
    engine = await _make_engine(tmp_path)
    await engine.start()
    try:
        alice = RequestContext(
            tenant_id="t_dedup", user_id="alice", agent_id="claude", roles=["admin"]
        )
        bob = RequestContext(
            tenant_id="t_dedup", user_id="bob", agent_id="codex", roles=["member"]
        )
        await engine.repo.ensure_space(
            alice,
            SpaceRecord(id="team:dd", tenant_id="t_dedup", kind=SpaceKind.TEAM, owner_id="alice"),
        )
        await engine.repo.grant_acl(
            alice,
            AclEntry(
                id="acl_dd_bob",
                tenant_id="t_dedup",
                space_id="team:dd",
                resource_uri_prefix="mem://",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        # Seed 6 facts from src_A and 2 facts from src_B
        for i in range(6):
            text = f"部署配置要点 A{i} Kubernetes 集群"
            item = MemoryItem(
                id=f"mem_srcA_{i}",
                tenant_id="t_dedup",
                space_id="team:dd",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.TEAM,
                uri_path=f"mem://team/dd/a_{i}.md",
                text=text,
                content_hash=f"ha_{i}",
                source_ids=["src_A"],
            )
            await engine.repo.upsert_memory(alice, item, deterministic_embed(text, 16))
        for i in range(2):
            text = f"部署配置补充 B{i} Kubernetes 集群"
            item = MemoryItem(
                id=f"mem_srcB_{i}",
                tenant_id="t_dedup",
                space_id="team:dd",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.TEAM,
                uri_path=f"mem://team/dd/b_{i}.md",
                text=text,
                content_hash=f"hb_{i}",
                source_ids=["src_B"],
            )
            await engine.repo.upsert_memory(alice, item, deterministic_embed(text, 16))

        # 1. max_per_source=2 prevents src_A from monopolizing top_k=4
        diverse = await engine.recall(
            alice,
            "team:dd",
            RecallRequest(query="部署配置 Kubernetes", top_k=4, max_per_source=2),
        )
        assert len(diverse.items) == 4
        src_a_hits = [m for m in diverse.items if m.source_ids == ["src_A"]]
        src_b_hits = [m for m in diverse.items if m.source_ids == ["src_B"]]
        assert len(src_a_hits) == 2
        assert len(src_b_hits) == 2

        # 2. Same session_id across two turns for Alice auto-deduplicates turn 1 hits
        turn1 = await engine.recall(
            alice,
            "team:dd",
            RecallRequest(query="部署配置 Kubernetes", top_k=2, session_id="s1"),
        )
        turn1_ids = {m.id for m in turn1.items}
        assert len(turn1_ids) == 2

        turn2 = await engine.recall(
            alice,
            "team:dd",
            RecallRequest(query="部署配置 Kubernetes", top_k=2, session_id="s1"),
        )
        turn2_ids = {m.id for m in turn2.items}
        assert len(turn2_ids) == 2
        assert turn1_ids.isdisjoint(turn2_ids)
        assert turn2.session_dedup_excluded_count >= 2

        # 3. Bob using the EXACT SAME session_id="s1" MUST NOT be affected by Alice's seen set!
        bob_turn1 = await engine.recall(
            bob,
            "team:dd",
            RecallRequest(query="部署配置 Kubernetes", top_k=2, session_id="s1"),
        )
        assert {m.id for m in bob_turn1.items} == turn1_ids

        # 4. Explicit exclude_memory_ids excludes specified IDs even without session_id
        excl = await engine.recall(
            bob,
            "team:dd",
            RecallRequest(
                query="部署配置 Kubernetes",
                top_k=2,
                exclude_memory_ids=list(turn1_ids),
            ),
        )
        assert {m.id for m in excl.items}.isdisjoint(turn1_ids)

        # 5. Subject erasure invalidates session seen cache keys in the space
        await engine.erase_subject(alice, "team:dd", "alice")
        assert await engine.cache.get_session_seen_ids(alice, "team:dd", "s1") == []
    finally:
        await engine.aclose()


async def test_fine_grained_timeout_degradation_preserves_core_rrf_when_graph_times_out(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        mode="personal",
        sqlite_path=str(tmp_path / "degrade.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
        recall_timeout_ms=150,
    )
    engine = await _make_engine(tmp_path, cfg=cfg)
    await engine.start()
    try:
        ctx = RequestContext(
            tenant_id="local", user_id="owner", agent_id="claude", roles=["owner"]
        )
        await engine.repo.ensure_space(
            ctx,
            SpaceRecord(
                id="personal:owner", tenant_id="local", kind=SpaceKind.PERSONAL, owner_id="owner"
            ),
        )
        m1 = MemoryItem(
            id="mem_deg_1",
            tenant_id="local",
            space_id="personal:owner",
            user_id="owner",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/owner/db.md",
            text="核心数据库采用 PostgreSQL 16",
            content_hash="h_deg_1",
        )
        m2 = MemoryItem(
            id="mem_deg_2",
            tenant_id="local",
            space_id="personal:owner",
            user_id="owner",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/owner/vec.md",
            text="向量索引采用 pgvector HNSW",
            content_hash="h_deg_2",
        )
        await engine.repo.upsert_memory(ctx, m1, deterministic_embed(m1.text, 16))
        await engine.repo.upsert_memory(ctx, m2, deterministic_embed(m2.text, 16))
        await engine.repo.upsert_memory_link(
            ctx,
            MemoryLink(
                tenant_id="local",
                space_id="personal:owner",
                from_memory_id=m1.id,
                to_memory_id=m2.id,
                link_type=LinkType.CAUSAL,
            ),
        )

        # Simulate slow graph expansion exceeding remaining timeout while core RRF is fast
        async def _slow_expand(*_args: Any, **_kwargs: Any) -> list[Any]:
            await asyncio.sleep(0.5)
            return []

        engine.repo.expand_graph_neighbors = _slow_expand  # type: ignore[method-assign]

        resp = await engine.recall(
            ctx,
            "personal:owner",
            RecallRequest(query="PostgreSQL 16 数据库", graph_hops=2, top_k=5),
        )
        assert resp.degraded is True
        assert resp.reranked is False
        assert resp.graph_expanded_count == 0
        # Core RRF hit MUST be preserved instead of dropping all items!
        assert len(resp.items) >= 1
        assert resp.items[0].id == "mem_deg_1"
    finally:
        await engine.aclose()
