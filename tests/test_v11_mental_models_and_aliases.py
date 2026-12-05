"""v1.1-M2 tests: Zero-LLM Mental Models / Pages, anti-private-laundering, caching,
entity alias API, GET /insights ACL, and REST endpoint contracts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from memohub.api.app import app, get_engine
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    AclEntry,
    AclPermission,
    ConsolidatedObservation,
    ConsolidationResult,
    DreamRequest,
    EntityAliasCreateRequest,
    EntityRecord,
    ExtractionResult,
    FactType,
    MemoryItem,
    MentalModelCreateRequest,
    RequestContext,
    SemanticForgetRequest,
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import deterministic_embed


class _CountingZeroLlmRouter(ModelRouter):
    def __init__(self, cfg: Settings, dim: int = 16) -> None:
        super().__init__(cfg)
        self.dim = dim
        self.llm_calls = 0
        self.embed_calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        return [deterministic_embed(t, self.dim) for t in texts]

    async def extract_facts_and_profile(self, *args: Any, **kwargs: Any) -> ExtractionResult:
        self.llm_calls += 1
        return ExtractionResult()

    async def consolidate(
        self,
        facts: list[tuple[int, str]],
        existing_observations: list[str] | None = None,
        *,
        track: str = "observation",
    ) -> ConsolidationResult:
        self.llm_calls += 1
        return ConsolidationResult(
            observations=[
                ConsolidatedObservation(
                    text="团队架构洞察：采用 PostgreSQL 16 + FORCE RLS",
                    summary_l0="PG16 架构洞察",
                    parent_indices=[i for i, _ in facts],
                    confidence=0.92,
                )
            ]
        )


async def test_mental_models_zero_llm_cache_anti_laundering_and_erasure(tmp_path: Path) -> None:
    """Verify Mental Models are zero-LLM on read, never launder private facts, and erase cleanly."""
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "mm.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
        llm_api_key="test-key",
        embedding_api_key="test-emb",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    router = _CountingZeroLlmRouter(cfg, dim=16)
    engine = MemoHubEngine(
        cfg,
        repo,
        WriteGuard(),
        router,
        UriProjector(cfg.md_export_dir, enable_local_md=False),
    )
    try:
        admin = RequestContext(tenant_id="t_mm", user_id="boss", agent_id="claude", roles=["admin"])
        alice = RequestContext(
            tenant_id="t_mm", user_id="alice", agent_id="claude", roles=["member"]
        )
        bob = RequestContext(tenant_id="t_mm", user_id="bob", agent_id="claude", roles=["member"])
        await repo.ensure_space(
            admin,
            SpaceRecord(
                id="team:platform",
                tenant_id="t_mm",
                kind=SpaceKind.TEAM,
                owner_id="boss",
                default_visibility=Visibility.TEAM,
            ),
        )
        for member in ("alice", "bob"):
            await repo.grant_acl(
                admin,
                AclEntry(
                    id=f"acl_mm_{member}",
                    tenant_id="t_mm",
                    space_id="team:platform",
                    resource_uri_prefix="mem://",
                    principal_id=member,
                    permission=AclPermission.WRITE,
                ),
            )

        # Seed Alice's private secret + 2 team facts about storage architecture
        await repo.upsert_memory(
            alice,
            MemoryItem(
                id="m_priv_secret",
                tenant_id="t_mm",
                space_id="team:platform",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path="mem://private/alice/storage.md",
                text="存储架构私有绝密 PRIVATE_STORAGE_TOKEN_999",
                content_hash="h_priv_mm",
            ),
            deterministic_embed("存储架构私有绝密 PRIVATE_STORAGE_TOKEN_999", 16),
        )
        for idx, txt in enumerate(
            [
                "团队存储架构选型：PostgreSQL 16 + pgvector",
                "团队存储架构隔离：21 张租户表全部开启 FORCE RLS",
            ],
            start=1,
        ):
            await repo.upsert_memory(
                admin,
                MemoryItem(
                    id=f"m_team_{idx}",
                    tenant_id="t_mm",
                    space_id="team:platform",
                    user_id="boss",
                    agent_id="claude",
                    visibility=Visibility.TEAM,
                    uri_path=f"mem://team/platform/storage_{idx}.md",
                    text=txt,
                    content_hash=f"h_team_mm_{idx}",
                ),
                deterministic_embed(txt, 16),
            )

        # Even if Alice creates a TEAM mental model, PRIVATE facts MUST NOT be laundered into it!
        mm_team = await engine.create_mental_model(
            alice,
            "team:platform",
            MentalModelCreateRequest(
                slug="storage-arch",
                title="存储架构专题页",
                topic_query="存储架构",
                visibility=Visibility.TEAM,
            ),
        )
        assert router.llm_calls == 0
        assert "PRIVATE_STORAGE_TOKEN_999" not in mm_team.summary_md
        assert "PostgreSQL 16" in mm_team.summary_md
        assert mm_team.evidence_count == 2

        # Zero-LLM millisecond read + cache hit on repeat read
        embeds_before = router.embed_calls
        read1 = await engine.get_mental_model(bob, "team:platform", "storage-arch")
        assert read1 is not None and read1.cache_hit is False
        read2 = await engine.get_mental_model(bob, "team:platform", "storage-arch")
        assert read2 is not None and read2.cache_hit is True
        assert router.llm_calls == 0
        assert router.embed_calls == embeds_before  # zero embed calls on GET!

        # Alice creates a PRIVATE mental model; admin CANNOT read it
        await engine.create_mental_model(
            alice,
            "team:platform",
            MentalModelCreateRequest(
                slug="alice-private-page",
                title="Alice 私人笔记",
                topic_query="存储架构",
                visibility=Visibility.PRIVATE,
            ),
        )
        assert await engine.get_mental_model(admin, "team:platform", "alice-private-page") is None
        assert (
            await engine.get_mental_model(alice, "team:platform", "alice-private-page") is not None
        )

        # Dream consolidates team bucket and incrementally refreshes team mental model
        dream_res = await engine.run_dream(admin, "team:platform", DreamRequest(min_facts=2))
        assert dream_res.observations_created == 1
        assert dream_res.mental_models_refreshed >= 1

        # GET /insights enforces 4-tier ACL (admin sees team insight, zero private)
        ins_admin = await engine.list_insights(admin, "team:platform")
        assert ins_admin.total == 1
        assert all(m.visibility == Visibility.TEAM for m in ins_admin.insights)

        # Admin semantic-forget CANNOT touch Alice's private secret
        admin_forget = await engine.semantic_forget(
            admin,
            "team:platform",
            SemanticForgetRequest(
                query="PRIVATE_STORAGE_TOKEN_999",
                uri_prefix="mem://private/alice/",
                dry_run=False,
            ),
        )
        assert all(c.memory_id != "m_priv_secret" for c in admin_forget.candidates)
        assert await repo.get_memory(alice, "m_priv_secret") is not None

        # Register entity alias via engine & verify 21-table RTBF erasure wipes Alice's private MM
        ent = await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_alice_p",
                tenant_id="t_mm",
                space_id="team:platform",
                visibility=Visibility.PRIVATE,
                user_id="alice",
                agent_id="claude",
                uri_path="mem://private/alice/storage.md",
                name="AliceVault",
                canonical_name="alicevault",
            ),
        )
        created_alias = await engine.create_entity_alias(
            alice,
            "team:platform",
            EntityAliasCreateRequest(entity_id=ent.id, alias_name="AVault"),
        )
        assert created_alias.canonical_alias == "avault"
        assert (await engine.list_entity_aliases(admin, "team:platform")).aliases == []

        erased = await engine.erase_subject(alice, "team:platform", "alice")
        assert erased["mental_models"] >= 1
        assert erased["entity_aliases"] >= 1
        residue = await repo.verify_subject_erasure_residue(alice, "team:platform", "alice")
        assert sum(residue.values()) == 0, residue
    finally:
        await engine.aclose()


async def test_m2_rest_endpoints_end_to_end(tmp_path: Path) -> None:
    """Verify M2 REST endpoints (mental-models, insights, feedback, invalidate, semantic-forget)."""
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "rest_m2.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
        llm_api_key="test-key",
        embedding_api_key="test-emb",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    router = _CountingZeroLlmRouter(cfg, dim=16)
    engine = MemoHubEngine(
        cfg,
        repo,
        WriteGuard(),
        router,
        UriProjector(cfg.md_export_dir, enable_local_md=False),
    )
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        owner = RequestContext(
            tenant_id="local", user_id="owner", agent_id="claude", roles=["owner"]
        )
        await repo.upsert_memory(
            owner,
            MemoryItem(
                id="m_rest_1",
                tenant_id="local",
                space_id="personal:owner",
                user_id="owner",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/owner/sop/deploy.md",
                fact_type=FactType.PROCEDURE,
                text="部署前先跑 pytest -W error 门禁",
                content_hash="h_rest_1",
            ),
            deterministic_embed("部署前先跑 pytest -W error 门禁", 16),
        )
        client = TestClient(app)

        r_mm = client.post(
            "/v1/spaces/personal:owner/mental-models",
            json={
                "slug": "deploy-sop",
                "title": "部署规范",
                "topic_query": "部署 pytest",
                "visibility": "private",
            },
        )
        assert r_mm.status_code == 200, r_mm.text
        assert r_mm.json()["slug"] == "deploy-sop"

        r_get = client.get("/v1/spaces/personal:owner/mental-models/deploy-sop")
        assert r_get.status_code == 200
        assert r_get.json()["cache_hit"] is True

        r_ref = client.post("/v1/spaces/personal:owner/mental-models/deploy-sop:refresh")
        assert r_ref.status_code == 200
        assert r_ref.json()["version"] >= 2

        r_fb = client.post(
            "/v1/spaces/personal:owner/memories/m_rest_1:feedback",
            json={"signal": "positive", "reason": "helped fix CI"},
        )
        assert r_fb.status_code == 200
        assert r_fb.json()["feedback_positive"] == 1

        r_ins = client.get("/v1/spaces/personal:owner/insights")
        assert r_ins.status_code == 200
        assert r_ins.json()["total"] == 0

        r_sf_dry = client.post(
            "/v1/spaces/personal:owner/memories:semantic-forget",
            json={"query": "pytest 门禁"},
        )
        assert r_sf_dry.status_code == 200
        assert r_sf_dry.json()["dry_run"] is True
        assert r_sf_dry.json()["forgotten_count"] == 0

        r_inv = client.post(
            "/v1/spaces/personal:owner/memories/m_rest_1:invalidate",
            json={"reason": "manual"},
        )
        assert r_inv.status_code == 200
        assert r_inv.json()["invalidated"] is True

        r_del = client.delete("/v1/spaces/personal:owner/mental-models/deploy-sop")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True
    finally:
        app.dependency_overrides.pop(get_engine, None)
        await engine.aclose()
