"""Week 2 Task 2 TDD tests: bilingual budget assembly, RecallFilters, timeout degradation & P95."""

from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from memohub.api.app import app, get_engine
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.recall_assembler import (
    assemble_recall_budget,
    estimate_item_tokens,
    estimate_profile_tokens,
    estimate_tokens,
)
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError, EmbeddingDimensionError
from memohub.models import (
    AclEntry,
    AclPermission,
    FactType,
    MemoryItem,
    ProfileUpdateRequest,
    RecallFilters,
    RecallRequest,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed


def _make_item(
    item_id: str,
    text: str,
    *,
    uri_path: str = "mem://personal/alice/memories/pref/1.md",
    fact_type: FactType = FactType.PREFERENCE,
    visibility: Visibility = Visibility.PRIVATE,
    confidence: float = 0.9,
    user_id: str = "alice",
    tenant_id: str = "t_recall",
    space_id: str = "personal:alice",
) -> MemoryItem:
    return MemoryItem(
        id=item_id,
        tenant_id=tenant_id,
        space_id=space_id,
        user_id=user_id,
        agent_id="claude",
        visibility=visibility,
        uri_path=uri_path,
        fact_type=fact_type,
        text=text,
        content_hash=f"h_{item_id}",
        confidence=confidence,
    )


def test_bilingual_token_estimator_and_budget_assembly() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t ") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("hello") == 2
    assert estimate_tokens("hello world") == 3
    assert estimate_tokens("你好") == 2
    assert estimate_tokens("中文偏好") == 4
    assert estimate_tokens("我喜欢Python") == 5  # 3 CJK + ceil(6/4)=2

    assert estimate_profile_tokens(None) == 0
    empty_profile = UserProfile(tenant_id="t1", space_id="personal:alice", subject_id="alice")
    assert estimate_profile_tokens(empty_profile) == 0

    profile = UserProfile(
        tenant_id="t1",
        space_id="personal:alice",
        subject_id="alice",
        static_facts=["常驻上海"],  # 4 tokens
        dynamic_context=["MemoHub"],  # 2 tokens
    )
    prof_tokens = estimate_profile_tokens(profile)
    assert prof_tokens == 6

    item_fit_1 = _make_item("m1", "喜欢深色主题", uri_path="mem://p/1.md")
    item_huge = _make_item("m2", "超长记忆内容" * 40, uri_path="mem://p/2.md")
    item_fit_2 = _make_item("m3", "使用 uv", uri_path="mem://p/3.md")

    t1 = estimate_item_tokens(item_fit_1)
    t_huge = estimate_item_tokens(item_huge)
    t3 = estimate_item_tokens(item_fit_2)
    assert t1 == estimate_tokens(item_fit_1.uri_path) + estimate_tokens(item_fit_1.text) + 4
    assert t_huge > t1

    # Budget holds profile + m1 + m3, skips oversized m2 so m3 is not starved
    budget = prof_tokens + t1 + t3 + 1
    selected, used, truncated = assemble_recall_budget(
        profile, [item_fit_1, item_huge, item_fit_2], budget
    )
    assert [m.id for m in selected] == ["m1", "m3"]
    assert used == prof_tokens + t1 + t3
    assert used <= budget
    assert truncated == 1

    # If profile alone >= budget_tokens, items must be [] and all candidates counted truncated
    selected_none, used_prof, trunc_all = assemble_recall_budget(
        profile, [item_fit_1, item_fit_2], budget_tokens=prof_tokens
    )
    assert selected_none == []
    assert used_prof == prof_tokens
    assert trunc_all == 2


async def test_recall_filters_fact_type_visibility_confidence_and_acl_safety(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        default_recall_budget_tokens=2048,
    )
    repo = SqliteRepository(str(tmp_path / "filters.db"), embedding_dim=16)
    await repo.init_schema()
    router = FakeModelRouter(dim=16)
    projector = UriProjector(str(tmp_path / "md"), enable_local_md=False)
    engine = MemoHubEngine(cfg, repo, WriteGuard(), router, projector)

    alice = RequestContext(tenant_id="t_flt", user_id="alice", agent_id="claude", roles=["member"])
    bob = RequestContext(tenant_id="t_flt", user_id="bob", agent_id="claude", roles=["member"])
    boss = RequestContext(tenant_id="t_flt", user_id="boss", agent_id="claude", roles=["admin"])

    await repo.ensure_space(
        alice,
        SpaceRecord(id="team:alpha", tenant_id="t_flt", kind=SpaceKind.TEAM, owner_id="alice"),
    )
    await repo.grant_acl(
        alice,
        AclEntry(
            id="acl_bob_read",
            tenant_id="t_flt",
            space_id="team:alpha",
            resource_uri_prefix="mem://team/alpha/shared/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )

    await engine.update_profile(
        alice,
        "team:alpha",
        "alice",
        ProfileUpdateRequest(
            static_facts=["架构师"],
            dynamic_context=["优化 Recall 过滤器"],
            merge=False,
        ),
    )

    items = [
        _make_item(
            "m_pref_priv",
            "团队约定：Alice 私有偏好使用深色主题",
            uri_path="mem://team/alpha/private/pref.md",
            fact_type=FactType.PREFERENCE,
            visibility=Visibility.PRIVATE,
            confidence=0.95,
            user_id="alice",
            tenant_id="t_flt",
            space_id="team:alpha",
        ),
        _make_item(
            "m_pref_team_high",
            "团队约定：团队偏好统一使用 uv",
            uri_path="mem://team/alpha/shared/pref_uv.md",
            fact_type=FactType.PREFERENCE,
            visibility=Visibility.TEAM,
            confidence=0.90,
            user_id="alice",
            tenant_id="t_flt",
            space_id="team:alpha",
        ),
        _make_item(
            "m_pref_team_low",
            "团队约定：可能考虑试用 Poetry",
            uri_path="mem://team/alpha/shared/pref_low.md",
            fact_type=FactType.PREFERENCE,
            visibility=Visibility.TEAM,
            confidence=0.45,
            user_id="alice",
            tenant_id="t_flt",
            space_id="team:alpha",
        ),
        _make_item(
            "m_proc_team",
            "团队约定：合并代码前必须运行 ruff",
            uri_path="mem://team/alpha/shared/proc_ruff.md",
            fact_type=FactType.PROCEDURE,
            visibility=Visibility.TEAM,
            confidence=0.88,
            user_id="alice",
            tenant_id="t_flt",
            space_id="team:alpha",
        ),
        _make_item(
            "m_rest_secret",
            "团队约定：仅管理员可见事故复盘",
            uri_path="mem://team/alpha/restricted/p0.md",
            fact_type=FactType.PREFERENCE,
            visibility=Visibility.RESTRICTED,
            confidence=0.99,
            user_id="boss",
            tenant_id="t_flt",
            space_id="team:alpha",
        ),
    ]
    for it in items:
        await repo.upsert_memory(
            boss if it.user_id == "boss" else alice,
            it,
            deterministic_embed(it.text, 16),
        )

    # 1. Engine recall with explicit empty filter lists returns [] while preserving profile
    empty_resp = await engine.recall(
        alice,
        "team:alpha",
        RecallRequest(
            query="团队约定",
            subject_id="alice",
            include_profile=True,
            filters=RecallFilters(fact_types=[]),
        ),
    )
    assert empty_resp.items == []
    assert empty_resp.degraded is False
    assert empty_resp.profile is not None and empty_resp.profile.static_facts == ["架构师"]
    assert empty_resp.used_tokens_estimate == estimate_profile_tokens(empty_resp.profile)

    # 2. Budget fallback when budget_tokens <= 0 uses cfg.default_recall_budget_tokens
    default_budget_resp = await engine.recall(
        alice,
        "team:alpha",
        RecallRequest(
            query="团队约定",
            subject_id="alice",
            budget_tokens=0,
            filters=RecallFilters(fact_types=[FactType.PREFERENCE], min_confidence=0.8),
        ),
    )
    assert {m.id for m in default_budget_resp.items} == {"m_pref_priv", "m_pref_team_high"}
    assert default_budget_resp.latency_ms > 0.0

    # Engine-level ACL safety: Bob filtering by PRIVATE cannot see Alice's private memories
    bob_engine_priv = await engine.recall(
        bob,
        "team:alpha",
        RecallRequest(
            query="团队约定",
            include_profile=False,
            filters=RecallFilters(visibilities=[Visibility.PRIVATE]),
        ),
    )
    assert bob_engine_priv.items == []

    # 3. REST endpoint: filters + budget_tokens + ACL enforcement
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app) as client:
            # Alice sees private + team preferences; tight budget truncates 1 item
            tight_budget = (
                estimate_profile_tokens(default_budget_resp.profile)
                + estimate_item_tokens(items[0])
                + 2
            )
            alice_rest = client.post(
                "/v1/spaces/team:alpha/recall",
                headers={"X-Tenant-Id": "t_flt", "X-User-Id": "alice"},
                json={
                    "query": "团队约定",
                    "budget_tokens": tight_budget,
                    "top_k": 10,
                    "filters": {
                        "fact_types": ["preference"],
                        "min_confidence": 0.8,
                    },
                },
            )
            assert alice_rest.status_code == 200
            body = alice_rest.json()
            assert body["degraded"] is False
            assert body["latency_ms"] > 0.0
            assert len(body["items"]) == 1
            assert body["truncated_count"] == 1
            assert body["used_tokens_estimate"] <= tight_budget

            # Bob requesting visibilities=["private"] NEVER sees Alice's private items
            bob_priv_rest = client.post(
                "/v1/spaces/team:alpha/recall",
                headers={"X-Tenant-Id": "t_flt", "X-User-Id": "bob"},
                json={
                    "query": "团队约定",
                    "include_profile": False,
                    "filters": {"visibilities": ["private"]},
                },
            )
            assert bob_priv_rest.status_code == 200
            assert bob_priv_rest.json()["items"] == []

            # Bob requesting TEAM procedures with confidence >= 0.8 sees m_proc_team only
            bob_proc_rest = client.post(
                "/v1/spaces/team:alpha/recall",
                headers={"X-Tenant-Id": "t_flt", "X-User-Id": "bob"},
                json={
                    "query": "团队约定",
                    "include_profile": False,
                    "filters": {
                        "fact_types": ["procedure"],
                        "visibilities": ["team"],
                        "min_confidence": 0.8,
                    },
                },
            )
            assert bob_proc_rest.status_code == 200
            assert [it["id"] for it in bob_proc_rest.json()["items"]] == ["m_proc_team"]
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await repo.close()


async def test_recall_timeout_degrades_gracefully_with_profile_but_never_swallows_config_error(
    tmp_path: Path,
) -> None:
    class SlowEmbedRouter(FakeModelRouter):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            await asyncio.sleep(0.25)
            return await super().embed(texts)

    cfg = Settings(_env_file=None, mode="personal", embedding_dim=16, recall_timeout_ms=30)
    repo = SqliteRepository(str(tmp_path / "timeout.db"), embedding_dim=16)
    await repo.init_schema()
    slow_router = SlowEmbedRouter(dim=16)
    projector = UriProjector(str(tmp_path / "md"), enable_local_md=False)
    engine = MemoHubEngine(cfg, repo, WriteGuard(), slow_router, projector)
    ctx = RequestContext(tenant_id="local", user_id="alice", agent_id="claude", roles=["owner"])

    await repo.ensure_space(
        ctx,
        SpaceRecord(
            id="personal:alice", tenant_id="local", kind=SpaceKind.PERSONAL, owner_id="alice"
        ),
    )
    saved_profile = await engine.update_profile(
        ctx,
        "personal:alice",
        "alice",
        ProfileUpdateRequest(
            static_facts=["常驻上海"],
            dynamic_context=["开发 MemoHub"],
            merge=False,
        ),
    )
    item = _make_item(
        "m_timeout_1",
        "Alice 喜欢使用 FastAPI",
        tenant_id="local",
        space_id="personal:alice",
        user_id="alice",
    )
    await repo.upsert_memory(ctx, item, deterministic_embed(item.text, 16))

    try:
        # 1. Timeout triggers graceful degraded=True with fast-path profile intact
        degraded_resp = await engine.recall(
            ctx,
            "personal:alice",
            RecallRequest(query="FastAPI", include_profile=True),
        )
        assert degraded_resp.degraded is True
        assert degraded_resp.items == []
        assert degraded_resp.truncated_count == 0
        assert degraded_resp.profile is not None
        assert degraded_resp.profile.static_facts == ["常驻上海"]
        assert degraded_resp.used_tokens_estimate == estimate_profile_tokens(saved_profile)
        assert 0.0 < degraded_resp.latency_ms < 150.0

        # 2. Timeout with include_profile=False keeps profile=None and used_tokens_estimate=0
        degraded_no_prof = await engine.recall(
            ctx,
            "personal:alice",
            RecallRequest(query="FastAPI", include_profile=False),
        )
        assert degraded_no_prof.degraded is True
        assert degraded_no_prof.profile is None
        assert degraded_no_prof.items == []
        assert degraded_no_prof.used_tokens_estimate == 0

        # 3. httpx.TimeoutException is also treated as a timeout degradation
        class HttpxTimeoutRouter(FakeModelRouter):
            async def embed(self, texts: list[str]) -> list[list[float]]:
                raise httpx.ReadTimeout("simulated embedding read timeout")

        httpx_engine = MemoHubEngine(cfg, repo, WriteGuard(), HttpxTimeoutRouter(dim=16), projector)
        httpx_degraded = await httpx_engine.recall(
            ctx, "personal:alice", RecallRequest(query="FastAPI", include_profile=True)
        )
        assert httpx_degraded.degraded is True
        assert httpx_degraded.profile is not None
        assert httpx_degraded.profile.static_facts == ["常驻上海"]

        # 4. ConfigurationError MUST NEVER be swallowed or degraded (propagates HTTP 503 too)
        unconfigured_router = ModelRouter(
            Settings(_env_file=None, embedding_api_key="", llm_api_key="", embedding_dim=16)
        )
        unconfigured_engine = MemoHubEngine(cfg, repo, WriteGuard(), unconfigured_router, projector)
        with pytest.raises(ConfigurationError):
            await unconfigured_engine.recall(ctx, "personal:alice", RecallRequest(query="FastAPI"))

        # 5. EmbeddingDimensionError MUST NEVER be swallowed or degraded
        wrong_dim_router = FakeModelRouter(dim=8)
        wrong_dim_engine = MemoHubEngine(cfg, repo, WriteGuard(), wrong_dim_router, projector)
        with pytest.raises(EmbeddingDimensionError):
            await wrong_dim_engine.recall(ctx, "personal:alice", RecallRequest(query="FastAPI"))

        app.dependency_overrides[get_engine] = lambda: engine
        with TestClient(app) as client:
            rest_degraded = client.post(
                "/v1/spaces/personal:alice/recall",
                headers={"X-Tenant-Id": "local", "X-User-Id": "alice"},
                json={"query": "FastAPI"},
            )
            assert rest_degraded.status_code == 200
            assert rest_degraded.json()["degraded"] is True
            assert rest_degraded.json()["profile"]["static_facts"] == ["常驻上海"]

            app.dependency_overrides[get_engine] = lambda: unconfigured_engine
            rest_503 = client.post(
                "/v1/spaces/personal:alice/recall",
                headers={"X-Tenant-Id": "local", "X-User-Id": "alice"},
                json={"query": "FastAPI"},
            )
            assert rest_503.status_code == 503
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await repo.close()


async def test_recall_p95_latency_under_500ms_on_local_sqlite(tmp_path: Path) -> None:
    cfg = Settings(_env_file=None, mode="personal", embedding_dim=16, recall_timeout_ms=500)
    repo = SqliteRepository(str(tmp_path / "bench_recall.db"), embedding_dim=16)
    await repo.init_schema()
    router = FakeModelRouter(dim=16)
    projector = UriProjector(str(tmp_path / "md"), enable_local_md=False)
    engine = MemoHubEngine(cfg, repo, WriteGuard(), router, projector)
    ctx = RequestContext(tenant_id="local", user_id="owner", agent_id="claude", roles=["owner"])

    try:
        await repo.ensure_space(
            ctx,
            SpaceRecord(
                id="personal:owner", tenant_id="local", kind=SpaceKind.PERSONAL, owner_id="owner"
            ),
        )
        await engine.update_profile(
            ctx,
            "personal:owner",
            "owner",
            ProfileUpdateRequest(
                static_facts=["常驻北京", "偏好 Python 与 uv"],
                dynamic_context=["推进 MemoHub Week 2 研发"],
                merge=False,
            ),
        )

        fact_types = [
            FactType.PREFERENCE,
            FactType.EXPERIENCE,
            FactType.PROCEDURE,
            FactType.WORLD,
        ]
        for i in range(40):
            if i % 2 == 0:
                text = f"中文记忆条目 {i}：项目规范要求使用 uv 和 ruff，并保持 SQL 下推隔离"
            else:
                text = (
                    f"English memory note {i}: SQLite WAL and sqlite-vec support fast local recall"
                )
            item = MemoryItem(
                id=f"bench_mem_{i}",
                tenant_id="local",
                space_id="personal:owner",
                user_id="owner",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path=f"mem://personal/owner/memories/bench/{i}.md",
                fact_type=fact_types[i % len(fact_types)],
                text=text,
                content_hash=f"h_bench_{i}",
                confidence=0.6 + 0.1 * (i % 4),
            )
            await repo.upsert_memory(ctx, item, deterministic_embed(text, 16))

        # Warm up once, then run 30 consecutive recalls
        await engine.recall(
            ctx, "personal:owner", RecallRequest(query="uv 规范", budget_tokens=512)
        )

        latencies_ms: list[float] = []
        queries = [
            ("uv 规范", None),
            ("sqlite-vec recall", RecallFilters(fact_types=[FactType.EXPERIENCE, FactType.WORLD])),
            ("SQL 下推隔离", RecallFilters(min_confidence=0.7)),
        ]
        for i in range(30):
            q_text, flt = queries[i % len(queries)]
            t0 = time.perf_counter()
            resp = await engine.recall(
                ctx,
                "personal:owner",
                RecallRequest(query=q_text, budget_tokens=256, top_k=10, filters=flt),
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms)
            assert resp.degraded is False
            assert resp.latency_ms > 0.0
            assert resp.used_tokens_estimate <= 256

        latencies_ms.sort()
        p95_idx = max(0, math.ceil(0.95 * len(latencies_ms)) - 1)
        p95_ms = latencies_ms[p95_idx]
        assert p95_ms < 500.0, f"Local SQLite recall P95={p95_ms:.2f}ms exceeded 500ms"
    finally:
        await engine.stop()
        await repo.close()


async def test_sqlite_vec_vector_only_recall_under_recall_filters_zero_fts_overlap(
    tmp_path: Path,
) -> None:
    repo = SqliteRepository(str(tmp_path / "vec_only_filters.db"), embedding_dim=4)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_vec", user_id="alice", agent_id="claude", roles=["member"])
    bob = RequestContext(tenant_id="t_vec", user_id="bob", agent_id="claude", roles=["member"])
    try:
        await repo.ensure_space(
            alice,
            SpaceRecord(id="team:vec", tenant_id="t_vec", kind=SpaceKind.TEAM, owner_id="alice"),
        )
        close_vec = [1.0, 0.0, 0.0, 0.0]
        target_vec = [0.6, 0.8, 0.0, 0.0]

        # 60 closer WORLD distractors (distance = 0.0 to close_vec)
        for i in range(60):
            distractor = _make_item(
                f"world_dist_{i}",
                f"世界背景噪音条目编号 {i} 用于验证向量过滤",
                uri_path=f"mem://team/vec/world/{i}.md",
                fact_type=FactType.WORLD,
                visibility=Visibility.TEAM,
                confidence=0.95,
                user_id="alice",
                tenant_id="t_vec",
                space_id="team:vec",
            )
            await repo.upsert_memory(alice, distractor, close_vec)

        # 1 slightly farther PREFERENCE target sharing ZERO FTS tokens with the query string
        target = _make_item(
            "pref_target_1",
            "偏好深色极简界面与无糖冰美式",
            uri_path="mem://team/vec/pref/target.md",
            fact_type=FactType.PREFERENCE,
            visibility=Visibility.TEAM,
            confidence=0.92,
            user_id="alice",
            tenant_id="t_vec",
            space_id="team:vec",
        )
        await repo.upsert_memory(alice, target, target_vec)

        # Pure vector-only query (zero FTS token overlap across all seeded items)
        zero_overlap_query = "xyzzy_quantum_nonexistent_token"
        assert repo._conn is not None
        from memohub.storage.tokenizer import build_fts5_query

        fts_cnt = repo._conn.execute(
            "SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH ? AND tenant_id = ?",
            (build_fts5_query(zero_overlap_query), "t_vec"),
        ).fetchone()[0]
        assert fts_cnt == 0

        # Case A: 60 closer WORLD distractors + 1 farther PREFERENCE target;
        # RecallFilters(fact_types=[FactType.PREFERENCE]) with top_k=1 (vec_k=30 < 60)
        # MUST push down filter before k and return pref_target_1.
        hits_pref_only = await repo.hybrid_search(
            alice,
            "team:vec",
            zero_overlap_query,
            close_vec,
            top_k=1,
            filters=RecallFilters(fact_types=[FactType.PREFERENCE]),
        )
        assert [m.id for m in hits_pref_only] == ["pref_target_1"]

        # 40 additional closer PREFERENCE distractors excluded by visibility or min_confidence
        for i in range(40):
            is_low_conf = i % 2 == 0
            pref_dist = _make_item(
                f"pref_dist_{i}",
                f"低置信或他人私有偏好干扰 {i}",
                uri_path=f"mem://team/vec/pref_dist/{i}.md",
                fact_type=FactType.PREFERENCE,
                visibility=Visibility.TEAM if is_low_conf else Visibility.PRIVATE,
                confidence=0.40 if is_low_conf else 0.99,
                user_id="alice" if is_low_conf else "bob",
                tenant_id="t_vec",
                space_id="team:vec",
            )
            await repo.upsert_memory(alice if is_low_conf else bob, pref_dist, close_vec)

        # Case B: Combined RecallFilters (fact_types + visibilities + min_confidence)
        # excludes all 100 closer distractors; only pref_target_1 survives.
        hits_combined = await repo.hybrid_search(
            alice,
            "team:vec",
            zero_overlap_query,
            close_vec,
            top_k=1,
            filters=RecallFilters(
                fact_types=[FactType.PREFERENCE],
                visibilities=[Visibility.TEAM],
                min_confidence=0.85,
            ),
        )
        assert [m.id for m in hits_combined] == ["pref_target_1"]
    finally:
        await repo.close()
