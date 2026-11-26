"""Week 2 Task 3 TDD tests: Progressive mem:// Virtual Directory Engine."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from memohub.api.app import app, get_engine, get_request_context
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    ExtractedFact,
    ExtractionResult,
    FactType,
    MemoryItem,
    ProfileUpdateRequest,
    RequestContext,
    RetainRequest,
    SpaceKind,
    SpaceRecord,
    UriTier,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed


def _build_engine(
    tmp_path: Path,
    db_name: str = "uri_test.db",
    extractor=None,
    enable_local_md: bool = False,
) -> tuple[MemoHubEngine, SqliteRepository]:
    cfg = Settings(_env_file=None, mode="personal", embedding_dim=16, buffer_turns=10)
    repo = SqliteRepository(str(tmp_path / db_name), embedding_dim=16)
    router = FakeModelRouter(dim=16, extractor=extractor)
    projector = UriProjector(str(tmp_path / "md"), enable_local_md=enable_local_md)
    engine = MemoHubEngine(cfg, repo, WriteGuard(), router, projector)
    return engine, repo


async def test_uri_progressive_ls_and_l0_l1_l2_drilldown(tmp_path: Path) -> None:
    def extractor(text: str, _existing: list[tuple[int, str]]) -> ExtractionResult:
        if "美式咖啡" in text:
            return ExtractionResult(
                add=[
                    ExtractedFact(
                        text="Alice 每天早上喜欢喝无糖冰美式咖啡",
                        summary_l0="偏好无糖冰美式",
                        fact_type=FactType.PREFERENCE,
                        uri_subpath="preferences",
                        confidence=0.92,
                    )
                ],
                profile_static=["喜欢无糖冰美式"],
            )
        return ExtractionResult(
            add=[
                ExtractedFact(
                    text="Alice 在 2026 年 5 月完成了 MemoHub Week 1 内核交付",
                    summary_l0="完成 Week 1 内核",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="experiences",
                    confidence=0.88,
                )
            ],
            profile_dynamic=["推进 MemoHub 虚拟目录模块"],
        )

    engine, repo = _build_engine(tmp_path, db_name="drilldown.db", extractor=extractor)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_uri", user_id="alice", agent_id="claude", roles=["owner"])
    try:
        t1 = datetime(2026, 5, 10, 8, 30, tzinfo=UTC)
        t2 = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        r1 = await engine.retain(
            alice,
            "personal:alice",
            RetainRequest(content="我每天早上都喝无糖冰美式咖啡", occurred_at=t1),
        )
        await engine.flush_buffer(alice, "personal:alice")

        # Reinforce same fact from a second distinct source so proof_count becomes 2
        r1_dup = await engine.retain(
            alice,
            "personal:alice",
            RetainRequest(content="真的非常喜欢无糖冰美式咖啡", occurred_at=t1),
        )
        await engine.flush_buffer(alice, "personal:alice")

        r2 = await engine.retain(
            alice,
            "personal:alice",
            RetainRequest(content="本周顺利完成了 MemoHub Week 1 内核交付", occurred_at=t2),
        )
        await engine.flush_buffer(alice, "personal:alice")

        # 1. Root ls -> mem://personal/
        root_nodes = await engine.list_uri(alice, "personal:alice", "mem://")
        assert [n.name for n in root_nodes] == ["personal"]
        assert root_nodes[0].kind == "dir"
        assert root_nodes[0].uri == "mem://personal/"
        assert root_nodes[0].item_count >= 2

        # 2. mem://personal/ -> alice/
        personal_nodes = await engine.list_uri(alice, "personal:alice", "mem://personal/")
        assert [n.name for n in personal_nodes] == ["alice"]
        assert personal_nodes[0].kind == "dir"
        assert personal_nodes[0].uri == "mem://personal/alice/"

        # 3. mem://personal/alice/ -> memories/ and profile/ (dirs sorted alphabetically)
        alice_nodes = await engine.list_uri(alice, "personal:alice", "mem://personal/alice/")
        assert [n.name for n in alice_nodes] == ["memories", "profile"]
        assert all(n.kind == "dir" for n in alice_nodes)

        # 4. mem://personal/alice/memories/ -> experiences/ and preferences/
        mem_dirs = await engine.list_uri(alice, "personal:alice", "mem://personal/alice/memories/")
        assert [n.name for n in mem_dirs] == ["experiences", "preferences"]
        assert mem_dirs[0].item_count == 1
        assert mem_dirs[1].item_count == 1

        # 5. mem://personal/alice/memories/preferences/ -> single file UriNode
        pref_files = await engine.list_uri(
            alice, "personal:alice", "mem://personal/alice/memories/preferences/"
        )
        assert len(pref_files) == 1
        pref_node = pref_files[0]
        assert pref_node.kind == "file"
        assert pref_node.item_count == 1
        assert pref_node.memory_id is not None
        assert pref_node.abstract_l0 == "偏好无糖冰美式"
        assert pref_node.uri.startswith("mem://personal/alice/memories/preferences/")
        assert pref_node.uri.endswith(".md")

        # 6. Virtual summary leaves: .abstract.md -> L0, .overview.md -> L1
        abstract_view = await engine.browse_uri(
            alice,
            "personal:alice",
            "mem://personal/alice/memories/.abstract.md",
            tier=UriTier.L2,  # .abstract.md must force L0!
        )
        assert "L0 Abstract" in abstract_view
        assert "2" in abstract_view
        assert "preference" in abstract_view
        assert "experience" in abstract_view
        assert r1.source_id not in abstract_view  # zero L0 provenance leakage into L0

        overview_view = await engine.browse_uri(
            alice,
            "personal:alice",
            "mem://personal/alice/memories/.overview.md",
            tier=UriTier.L2,  # .overview.md must force L1!
        )
        assert "L1 Overview" in overview_view
        assert pref_node.memory_id[:8] in overview_view
        assert "preference" in overview_view
        assert "2026-05-10" in overview_view
        assert "偏好无糖冰美式" in overview_view
        assert r1.source_id not in overview_view

        # 7. L2 read on specific file hydrates full text, proof_count, bi-temporal & L0 provenance
        l2_view = await engine.browse_uri(alice, "personal:alice", pref_node.uri, tier=UriTier.L2)
        assert pref_node.uri in l2_view
        assert pref_node.memory_id in l2_view
        assert "Alice 每天早上喜欢喝无糖冰美式咖啡" in l2_view
        assert "proof_count=2" in l2_view or "proof_count: 2" in l2_view
        assert "0.92" in l2_view
        assert "private" in l2_view
        assert "2026-05-10" in l2_view
        assert r1.source_id in l2_view
        assert r1_dup.source_id in l2_view
        assert r2.source_id not in l2_view
    finally:
        await engine.stop()
        await repo.close()


async def test_uri_profile_paths_read_and_strict_acl_isolation(tmp_path: Path) -> None:
    engine, repo = _build_engine(tmp_path, db_name="profile_acl.db")
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_acl", user_id="alice", agent_id="claude", roles=["owner"])
    bob = RequestContext(tenant_id="t_acl", user_id="bob", agent_id="claude", roles=["member"])
    admin = RequestContext(tenant_id="t_acl", user_id="boss", agent_id="claude", roles=["admin"])
    other_tenant_alice = RequestContext(
        tenant_id="t_other", user_id="alice", agent_id="claude", roles=["owner"]
    )
    try:
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_acl",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await engine.update_profile(
            alice,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(
                static_facts=["常驻北京海淀", "主力语言 Python 3.12"],
                dynamic_context=["正在完成 Week 2 URI 引擎"],
                merge=False,
            ),
        )
        secret_item = MemoryItem(
            id="mem_alice_secret_1",
            tenant_id="t_acl",
            space_id="personal:alice",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/memories/preferences/secret_diary.md",
            fact_type=FactType.PREFERENCE,
            text="Alice 的私密日记：周末去香山",
            summary_l0="私密日记",
            content_hash="hash_secret_1",
        )
        await repo.upsert_memory(alice, secret_item, deterministic_embed(secret_item.text, 16))

        # Alice sees profile/ nodes and can read static.md, dynamic.md, persona.md
        profile_nodes = await engine.list_uri(
            alice, "personal:alice", "mem://personal/alice/profile/"
        )
        assert [n.name for n in profile_nodes] == ["dynamic.md", "persona.md", "static.md"]
        assert all(n.kind == "file" and n.memory_id is None for n in profile_nodes)

        static_md = await engine.browse_uri(
            alice, "personal:alice", "mem://personal/alice/profile/static.md"
        )
        assert "常驻北京海淀" in static_md
        assert "主力语言 Python 3.12" in static_md
        assert "正在完成 Week 2 URI 引擎" not in static_md

        dynamic_md = await engine.browse_uri(
            alice, "personal:alice", "mem://personal/alice/profile/dynamic.md"
        )
        assert "正在完成 Week 2 URI 引擎" in dynamic_md
        assert "常驻北京海淀" not in dynamic_md

        persona_md = await engine.browse_uri(
            alice, "personal:alice", "mem://personal/alice/profile/persona.md"
        )
        assert "source_of_truth: memohub_db" in persona_md
        assert "常驻北京海淀" in persona_md
        assert "正在完成 Week 2 URI 引擎" in persona_md

        # Unauthorized callers (Bob, Admin, other-tenant) get [] on ls and (空) on read
        for attacker in (bob, admin, other_tenant_alice):
            for probe_dir in (
                "mem://",
                "mem://personal/",
                "mem://personal/alice/",
                "mem://personal/alice/profile/",
                "mem://personal/alice/memories/",
            ):
                assert await engine.list_uri(attacker, "personal:alice", probe_dir) == []

            for probe_read in (
                "mem://personal/alice/profile/static.md",
                "mem://personal/alice/profile/dynamic.md",
                "mem://personal/alice/profile/persona.md",
                "mem://persona.md",
                "mem://profile/static.md",
                "mem://personal/alice/memories/",
                "mem://personal/alice/.abstract.md",
                "mem://personal/alice/.overview.md",
                "mem://.abstract.md",
                "mem://.overview.md",
            ):
                view = await engine.browse_uri(
                    attacker, "personal:alice", probe_read, tier=UriTier.L2
                )
                assert "(空)" in view
                assert "常驻北京海淀" not in view
                assert "正在完成 Week 2 URI 引擎" not in view
                assert "Alice 的私密日记" not in view
                assert "secret_diary.md" not in view

        # Also verify empty profile does NOT fabricate virtual profile/ directory nodes
        await engine.update_profile(
            alice,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(static_facts=[], dynamic_context=[], merge=False),
        )
        alice_after_clear = await engine.list_uri(alice, "personal:alice", "mem://personal/alice/")
        assert [n.name for n in alice_after_clear] == ["memories"]
        empty_static = await engine.browse_uri(
            alice, "personal:alice", "mem://personal/alice/profile/static.md"
        )
        assert "(空)" in empty_static
    finally:
        await engine.stop()
        await repo.close()


async def test_uri_as_of_historical_browsing_and_ls(tmp_path: Path) -> None:
    def extractor(text: str, existing: list[tuple[int, str]]) -> ExtractionResult:
        if "北京" in text:
            return ExtractionResult(
                add=[
                    ExtractedFact(
                        text="Alice 目前常驻北京",
                        summary_l0="常驻北京",
                        fact_type=FactType.WORLD,
                        uri_subpath="world",
                    )
                ]
            )
        target_indices = [idx for idx, old in existing if "北京" in old]
        return ExtractionResult(
            add=[
                ExtractedFact(
                    text="Alice 已搬迁至上海工作",
                    summary_l0="搬迁至上海",
                    fact_type=FactType.WORLD,
                    uri_subpath="world",
                    supersedes_indices=target_indices,
                )
            ]
        )

    engine, repo = _build_engine(tmp_path, db_name="bitemporal_uri.db", extractor=extractor)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_bt", user_id="alice", agent_id="claude", roles=["owner"])
    try:
        t1 = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        t_mid = datetime(2026, 6, 5, 9, 0, tzinfo=UTC)
        t2 = datetime(2026, 6, 10, 9, 0, tzinfo=UTC)

        await engine.retain(
            alice, "personal:alice", RetainRequest(content="我目前住在北京市海淀区", occurred_at=t1)
        )
        await engine.flush_buffer(alice, "personal:alice")

        await engine.retain(
            alice,
            "personal:alice",
            RetainRequest(content="我已经搬迁到上海浦东工作", occurred_at=t2),
        )
        await engine.flush_buffer(alice, "personal:alice")

        # Default as_of=None -> ONLY Shanghai
        current_nodes = await engine.list_uri(
            alice, "personal:alice", "mem://personal/alice/memories/world/"
        )
        assert len(current_nodes) == 1
        assert current_nodes[0].abstract_l0 == "搬迁至上海"

        current_l2 = await engine.browse_uri(
            alice, "personal:alice", "mem://personal/alice/memories/world/", tier=UriTier.L2
        )
        assert "Alice 已搬迁至上海工作" in current_l2
        assert "Alice 目前常驻北京" not in current_l2

        # Historical as_of=t_mid -> ONLY Beijing
        past_nodes = await engine.list_uri(
            alice, "personal:alice", "mem://personal/alice/memories/world/", as_of=t_mid
        )
        assert len(past_nodes) == 1
        assert past_nodes[0].abstract_l0 == "常驻北京"

        past_l2 = await engine.browse_uri(
            alice,
            "personal:alice",
            "mem://personal/alice/memories/world/",
            tier=UriTier.L2,
            as_of=t_mid,
        )
        assert "Alice 目前常驻北京" in past_l2
        assert "Alice 已搬迁至上海工作" not in past_l2
        assert "2026-06-10" in past_l2  # valid_to on the historical fact
    finally:
        await engine.stop()
        await repo.close()


def test_uri_rejects_path_traversal_with_422(tmp_path: Path) -> None:
    # Direct unit checks for normalize_uri (.. segments, URL-encoded %2e%2e, backslashes, schemes)
    assert UriProjector.normalize_uri("mem://") == "mem://"
    assert UriProjector.normalize_uri("mem:///") == "mem://"
    assert (
        UriProjector.normalize_uri("mem://personal\\alice//memories\\")
        == "mem://personal/alice/memories/"
    )
    assert (
        UriProjector.normalize_uri("personal/alice/memories/")
        == "mem://personal/alice/memories/"
    )

    for bad_uri in (
        "mem://personal/alice/../../other",
        "mem://personal/alice/%2e%2e/other",
        "mem://personal/alice/%2E%2E/%2e%2e/other",
        "mem://personal/alice/%252e%252e/other",
        "mem://personal/alice/..\\..\\other",
        "mem://personal/alice/..%5cother",
        "mem://..",
        "../secret",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            UriProjector.normalize_uri(bad_uri)

    # Full REST TestClient check -> HTTP 422
    engine, repo = _build_engine(tmp_path, db_name="traversal_rest.db")
    asyncio.run(repo.init_schema())
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            headers = {"X-Tenant-Id": "t_sec", "X-User-Id": "alice"}
            for attack_uri in (
                "mem://personal/alice/../../other",
                "mem://personal/alice/%2e%2e/other",
                "mem://personal/alice/..\\other",
            ):
                ls_resp = client.get(
                    "/v1/uri/ls",
                    headers=headers,
                    params={"space_id": "personal:alice", "uri": attack_uri},
                )
                assert ls_resp.status_code == 422, attack_uri
                assert "detail" in ls_resp.json()

                read_resp = client.get(
                    "/v1/uri/read",
                    headers=headers,
                    params={"space_id": "personal:alice", "uri": attack_uri, "tier": "L1"},
                )
                assert read_resp.status_code == 422, attack_uri
                assert "detail" in read_resp.json()
            client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


def test_uri_rest_endpoints_ls_and_read_with_as_of(tmp_path: Path) -> None:
    def extractor(text: str, existing: list[tuple[int, str]]) -> ExtractionResult:
        if "北京" in text:
            return ExtractionResult(
                add=[
                    ExtractedFact(
                        text="REST 测试：Alice 住在海淀",
                        summary_l0="住在海淀",
                        fact_type=FactType.WORLD,
                        uri_subpath="world",
                    )
                ],
                profile_static=["常驻北京"],
            )
        targets = [idx for idx, old in existing if "海淀" in old]
        return ExtractionResult(
            add=[
                ExtractedFact(
                    text="REST 测试：Alice 搬到浦东",
                    summary_l0="搬到浦东",
                    fact_type=FactType.WORLD,
                    uri_subpath="world",
                    supersedes_indices=targets,
                )
            ]
        )

    engine, repo = _build_engine(tmp_path, db_name="rest_uri.db", extractor=extractor)
    alice_ctx = RequestContext(
        tenant_id="t_rest", user_id="alice", agent_id="claude", roles=["owner"]
    )
    t1 = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)

    async def seed() -> None:
        await repo.init_schema()
        await engine.retain(
            alice_ctx, "personal:alice", RetainRequest(content="北京海淀", occurred_at=t1)
        )
        await engine.flush_buffer(alice_ctx, "personal:alice")
        await engine.retain(
            alice_ctx, "personal:alice", RetainRequest(content="上海浦东", occurred_at=t2)
        )
        await engine.flush_buffer(alice_ctx, "personal:alice")

    asyncio.run(seed())
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            alice_headers = {"X-Tenant-Id": "t_rest", "X-User-Id": "alice"}
            bob_headers = {"X-Tenant-Id": "t_rest", "X-User-Id": "bob"}

            # 1. GET /v1/uri/ls at mem://personal/alice/
            ls_root = client.get(
                "/v1/uri/ls",
                headers=alice_headers,
                params={"space_id": "personal:alice", "uri": "mem://personal/alice/"},
            )
            assert ls_root.status_code == 200
            ls_body = ls_root.json()
            assert ls_body["uri"] == "mem://personal/alice/"
            assert [n["name"] for n in ls_body["nodes"]] == ["memories", "profile"]

            # 2. GET /v1/uri/ls with as_of -> historical Beijing node
            ls_hist = client.get(
                "/v1/uri/ls",
                headers=alice_headers,
                params={
                    "space_id": "personal:alice",
                    "uri": "mem://personal/alice/memories/world/",
                    "as_of": "2026-07-05T09:00:00Z",
                },
            )
            assert ls_hist.status_code == 200
            hist_nodes = ls_hist.json()["nodes"]
            assert len(hist_nodes) == 1
            assert hist_nodes[0]["abstract_l0"] == "住在海淀"

            # 3. GET /v1/uri/read across L0, L1, L2 and historical as_of
            for tier_val, expected in (
                ("L0", "共 1 条"),
                ("L1", "搬到浦东"),
                ("L2", "REST 测试：Alice 搬到浦东"),
            ):
                r = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/world/",
                        "tier": tier_val,
                    },
                )
                assert r.status_code == 200
                assert r.json()["tier"] == tier_val
                assert expected in r.json()["content"]

            r_hist = client.get(
                "/v1/uri/read",
                headers=alice_headers,
                params={
                    "space_id": "personal:alice",
                    "uri": "mem://personal/alice/memories/world/",
                    "tier": "L2",
                    "as_of": "2026-07-05T09:00:00Z",
                },
            )
            assert r_hist.status_code == 200
            assert "REST 测试：Alice 住在海淀" in r_hist.json()["content"]
            assert "REST 测试：Alice 搬到浦东" not in r_hist.json()["content"]

            # 4. Profile read via REST + Bob ACL isolation via REST (even with admin override)
            r_prof = client.get(
                "/v1/uri/read",
                headers=alice_headers,
                params={
                    "space_id": "personal:alice",
                    "uri": "mem://personal/alice/profile/static.md",
                },
            )
            assert r_prof.status_code == 200
            assert "常驻北京" in r_prof.json()["content"]

            bob_ls = client.get(
                "/v1/uri/ls",
                headers=bob_headers,
                params={"space_id": "personal:alice", "uri": "mem://"},
            )
            assert bob_ls.status_code == 200
            assert bob_ls.json()["nodes"] == []

            bob_read = client.get(
                "/v1/uri/read",
                headers=bob_headers,
                params={
                    "space_id": "personal:alice",
                    "uri": "mem://personal/alice/profile/static.md",
                },
            )
            assert bob_read.status_code == 200
            assert "(空)" in bob_read.json()["content"]
            assert "常驻北京" not in bob_read.json()["content"]

            # Admin role override also cannot read Alice's personal space via REST
            admin_ctx = RequestContext(
                tenant_id="t_rest", user_id="boss", agent_id="claude", roles=["admin"]
            )
            app.dependency_overrides[get_request_context] = lambda: admin_ctx
            admin_ls = client.get(
                "/v1/uri/ls",
                params={"space_id": "personal:alice", "uri": "mem://personal/alice/"},
            )
            assert admin_ls.status_code == 200
            assert admin_ls.json()["nodes"] == []

            client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


async def test_uri_l0_l1_zero_provenance_roundtrips_and_sibling_prefix_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, repo = _build_engine(tmp_path, db_name="token_economy.db")
    await repo.init_schema()
    ctx = RequestContext(tenant_id="t_tok", user_id="alice", agent_id="claude", roles=["owner"])
    try:
        await repo.ensure_space(
            ctx,
            SpaceRecord(
                id="team:eng",
                tenant_id="t_tok",
                kind=SpaceKind.TEAM,
                owner_id="alice",
                default_visibility=Visibility.TEAM,
            ),
        )
        m1 = MemoryItem(
            id="mem_inc_1",
            tenant_id="t_tok",
            space_id="team:eng",
            user_id="alice",
            visibility=Visibility.TEAM,
            uri_path="mem://team/eng/incidents/inc1.md",
            fact_type=FactType.EXPERIENCE,
            text="生产故障 inc1",
            summary_l0="故障 inc1",
            content_hash="h_inc1",
        )
        m2 = MemoryItem(
            id="mem_inc_arch_2",
            tenant_id="t_tok",
            space_id="team:eng",
            user_id="alice",
            visibility=Visibility.TEAM,
            uri_path="mem://team/eng/incidents_archive/inc2.md",
            fact_type=FactType.EXPERIENCE,
            text="历史归档故障 inc2",
            summary_l0="归档 inc2",
            content_hash="h_inc2",
        )
        await repo.upsert_memory(ctx, m1, deterministic_embed(m1.text, 16))
        await repo.upsert_memory(ctx, m2, deterministic_embed(m2.text, 16))

        # Sibling directory without trailing slash MUST NOT bleed into incidents_archive!
        inc_nodes = await engine.list_uri(ctx, "team:eng", "mem://team/eng/incidents")
        assert [n.name for n in inc_nodes] == ["inc1.md"]

        inc_l1 = await engine.browse_uri(
            ctx, "team:eng", "mem://team/eng/incidents", tier=UriTier.L1
        )
        assert "故障 inc1" in inc_l1
        assert "inc2" not in inc_l1

        # Spy on repo.get_provenance: L0/L1/.abstract.md/.overview.md skip provenance DB reads
        prov_spy = AsyncMock(wraps=repo.get_provenance)
        monkeypatch.setattr(repo, "get_provenance", prov_spy)

        await engine.browse_uri(ctx, "team:eng", "mem://team/eng/incidents/", tier=UriTier.L0)
        await engine.browse_uri(ctx, "team:eng", "mem://team/eng/incidents/", tier=UriTier.L1)
        await engine.browse_uri(
            ctx, "team:eng", "mem://team/eng/incidents/.abstract.md", tier=UriTier.L2
        )
        await engine.browse_uri(
            ctx, "team:eng", "mem://team/eng/incidents/.overview.md", tier=UriTier.L2
        )
        assert prov_spy.call_count == 0

        # L2 calls get_provenance ONLY for scoped items (inc1, not inc2)
        await engine.browse_uri(ctx, "team:eng", "mem://team/eng/incidents", tier=UriTier.L2)
        assert prov_spy.call_count == 1
        assert prov_spy.call_args.args[1] == "mem_inc_1"
    finally:
        await engine.stop()
        await repo.close()
