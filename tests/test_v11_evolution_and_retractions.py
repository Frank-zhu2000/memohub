"""v1.1-M2 tests: Decision Model config, hybrid bi-temporal extraction, Dream 4-actions,
procedure feedback, single-source retraction recalculation, and semantic forget.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memohub.cli import collect_doctor_report
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError
from memohub.models import (
    AclEntry,
    AclPermission,
    ConsolidatedObservation,
    ConsolidationResult,
    DreamRequest,
    ExtractedFact,
    ExtractedRelationLink,
    ExtractionResult,
    FactType,
    LinkType,
    MemoryFeedbackRequest,
    MemoryInvalidateRequest,
    MemoryItem,
    MemoryStatus,
    ProfileTemplateSection,
    ProfileTemplateSpec,
    RecallRequest,
    RequestContext,
    RetainRequest,
    SemanticForgetRequest,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceOntologySpec,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import deterministic_embed


class _ScriptedM2Router(ModelRouter):
    def __init__(self, cfg: Settings, dim: int = 16) -> None:
        super().__init__(cfg)
        self.dim = dim
        self.extract_calls: list[dict[str, Any]] = []
        self.consolidate_calls: list[dict[str, Any]] = []
        self.next_extract_results: list[ExtractionResult] = []
        self.next_consolidate_results: list[ConsolidationResult] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [deterministic_embed(t, self.dim) for t in texts]

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
        existing_slots: list[tuple[int, str, Any, str]] | None = None,
        *,
        extraction_guide: str | None = None,
        supporting_context: str | None = None,
        ontology: dict[str, Any] | None = None,
    ) -> ExtractionResult:
        self.extract_calls.append(
            {
                "text": conversation_text,
                "existing": existing_indexed_facts,
                "extraction_guide": extraction_guide,
                "supporting_context": supporting_context,
                "ontology": ontology,
            }
        )
        if self.next_extract_results:
            return self.next_extract_results.pop(0)
        return ExtractionResult()

    async def consolidate(
        self,
        facts: list[tuple[int, str]],
        existing_observations: list[str] | None = None,
        *,
        track: str = "observation",
    ) -> ConsolidationResult:
        self.consolidate_calls.append(
            {
                "facts": facts,
                "existing_observations": existing_observations,
                "track": track,
            }
        )
        if self.next_consolidate_results:
            return self.next_consolidate_results.pop(0)
        joined = "；".join(text for _, text in facts)
        return ConsolidationResult(
            observations=[
                ConsolidatedObservation(
                    text=f"汇总({track}): {joined}",
                    summary_l0=f"汇总({track})",
                    parent_indices=[i for i, _ in facts],
                    confidence=0.9,
                    action="create",
                    track="procedure" if track == "procedure" else "observation",
                )
            ]
        )


async def _make_engine(tmp_path: Path) -> tuple[MemoHubEngine, _ScriptedM2Router]:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "m2.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
        llm_api_key="test-llm-key",
        embedding_api_key="test-emb-key",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    router = _ScriptedM2Router(cfg, dim=16)
    engine = MemoHubEngine(
        cfg,
        repo,
        WriteGuard(),
        router,
        UriProjector(cfg.md_export_dir, enable_local_md=True),
    )
    return engine, router


def test_decision_model_config_fallback_failfast_and_doctor_redaction() -> None:
    """Decision Model reuses LLM_* when unset, raises ConfigurationError when key missing."""
    cfg_fallback = Settings(
        _env_file=None,
        llm_base_url="https://api.example.test/v1",
        llm_api_key="sk-llm-only",
        llm_model="deepseek-chat",
    )
    router_fb = ModelRouter(cfg_fallback)
    url, key, model, timeout = router_fb.resolve_decision_model_config()
    assert url == "https://api.example.test/v1"
    assert key == "sk-llm-only"
    assert model == "deepseek-chat"
    assert timeout == 30.0
    doc_fb = collect_doctor_report(cfg_fallback)
    assert doc_fb["decision_model_mode"] == "fallback_to_llm"
    assert doc_fb["decision_model_configured"] is True

    cfg_missing_key = Settings(
        _env_file=None,
        llm_api_key="sk-llm-only",
        decision_model_name="qwen-turbo-latest",
        decision_model_api_key="",
    )
    router_bad = ModelRouter(cfg_missing_key)
    with pytest.raises(ConfigurationError, match="MEMOHUB_DECISION_MODEL_API_KEY"):
        router_bad.resolve_decision_model_config()
    doc_bad = collect_doctor_report(cfg_missing_key)
    assert doc_bad["decision_model_mode"] == "misconfigured"
    assert doc_bad["decision_model_configured"] is False

    cfg_dedicated = Settings(
        _env_file=None,
        llm_api_key="sk-llm-only",
        decision_model_base_url="https://dec.example.test/v1",
        decision_model_api_key="sk-secret-decision-xyz",
        decision_model_name="qwen-flash",
    )
    router_ded = ModelRouter(cfg_dedicated)
    assert router_ded.resolve_decision_model_config() == (
        "https://dec.example.test/v1",
        "sk-secret-decision-xyz",
        "qwen-flash",
        30.0,
    )
    doc_ded = collect_doctor_report(cfg_dedicated)
    assert doc_ded["decision_model_mode"] == "dedicated"
    assert "sk-secret-decision-xyz" not in str(doc_ded)


async def test_hybrid_bitemporal_low_conf_add_temp_expiry_guide_ontology_and_derives_review(
    tmp_path: Path,
) -> None:
    """Verify low-conf conflict ADD fallback, temporary valid_to, guide, ontology & review queue."""
    engine, router = await _make_engine(tmp_path)
    try:
        admin = RequestContext(
            tenant_id="t_evo", user_id="boss", agent_id="claude", roles=["admin"]
        )
        alice = RequestContext(
            tenant_id="t_evo", user_id="alice", agent_id="claude", roles=["member"]
        )
        await engine.repo.ensure_space(
            admin,
            SpaceRecord(
                id="team:eng",
                tenant_id="t_evo",
                kind=SpaceKind.TEAM,
                owner_id="boss",
                default_visibility=Visibility.TEAM,
            ),
        )
        await engine.repo.grant_acl(
            admin,
            AclEntry(
                id="acl_alice_w",
                tenant_id="t_evo",
                space_id="team:eng",
                resource_uri_prefix="mem://",
                principal_id="alice",
                permission=AclPermission.WRITE,
            ),
        )

        # Configure extraction_guide, ontology whitelist, profile_template, min_conf=0.75
        await engine.update_space_config(
            admin,
            "team:eng",
            SpaceConfigUpdateRequest(
                extraction_guide="优先记录数据库版本、运维 SOP 与临时变更窗口",
                ontology=SpaceOntologySpec(
                    entity_types=["database", "service"],
                    relation_types=["extends", "derives", "causal"],
                ),
                profile_template=ProfileTemplateSpec(
                    sections=[ProfileTemplateSection(key="postgres", title="数据库偏好")]
                ),
                conflict_invalidation_min_confidence=0.75,
            ),
        )

        now = datetime.now(UTC)
        past_start = now - timedelta(days=3)
        past_end = now - timedelta(hours=2)

        # Turn 1: Seed original fact + temporary expired event + assistant fact + alias
        router.next_extract_results.append(
            ExtractionResult(
                add=[
                    ExtractedFact(
                        text="主库默认使用 PostgreSQL 16",
                        summary_l0="主库 PG16",
                        fact_type=FactType.WORLD,
                        confidence=0.95,
                        entities=["PostgreSQL"],
                        entity_types={"PostgreSQL": "database"},
                        entity_aliases={"PostgreSQL": ["PG16"]},
                        speaker_role="assistant",
                    ),
                    ExtractedFact(
                        text="临时只读维护窗口 MaintWindowOld",
                        summary_l0="临时只读窗口",
                        fact_type=FactType.EXPERIENCE,
                        valid_from=past_start,
                        valid_to=past_end,
                        confidence=0.90,
                    ),
                ],
                profile_static=["postgres 专家偏好 PG16"],
            )
        )
        await engine.retain(
            alice,
            "team:eng",
            RetainRequest(
                content="Assistant: 确认主库用 PostgreSQL 16；昨天有过 MaintWindowOld",
                visibility=Visibility.TEAM,
                supporting_context="季度架构评审纪要",
                speaker_role="assistant",
            ),
        )
        await engine.worker.flush_subject(alice, "team:eng", "alice")

        # Verify guide/context/ontology were injected into router
        assert (
            router.extract_calls[0]["extraction_guide"]
            == "优先记录数据库版本、运维 SOP 与临时变更窗口"
        )
        assert router.extract_calls[0]["supporting_context"] == "季度架构评审纪要"
        assert router.extract_calls[0]["ontology"]["entity_types"] == ["database", "service"]

        # Verify profile template rendered section
        prof = await engine.get_profile(alice, "team:eng", "alice")
        assert prof is not None
        assert "### 数据库偏好" in prof.rendered_md

        # Verify expired temporary event exits default recall, visible on as_of
        default_rec = await engine.recall(
            alice, "team:eng", RecallRequest(query="MaintWindowOld", top_k=10)
        )
        assert all("MaintWindowOld" not in m.text for m in default_rec.items)
        hist_rec = await engine.recall(
            alice,
            "team:eng",
            RecallRequest(
                query="MaintWindowOld",
                as_of=past_start + timedelta(days=1),
                top_k=10,
            ),
        )
        assert any("MaintWindowOld" in m.text for m in hist_rec.items)

        # Turn 2: Low-confidence supersedes (0.55 < 0.75) degrades to ADD;
        #         Low-confidence derives (0.60 < 0.70) in TEAM routes into review_queue;
        #         Entity alias "PG16" resolves to existing "PostgreSQL" entity!
        router.next_extract_results.append(
            ExtractionResult(
                add=[
                    ExtractedFact(
                        text="也许以后会试一下 MySQL",
                        summary_l0="低置信猜测",
                        fact_type=FactType.WORLD,
                        confidence=0.55,
                        supersedes_indices=[1],
                        entities=["PG16", "UnknownThing"],
                        entity_types={"UnknownThing": "alien_unlisted"},
                    ),
                    ExtractedFact(
                        text="推测团队计划全面迁移云厂商",
                        summary_l0="低置信高阶推断",
                        fact_type=FactType.WORLD,
                        confidence=0.60,
                        relation_links=[
                            ExtractedRelationLink(
                                target_index=1, link_type="derives", confidence=0.60
                            )
                        ],
                    ),
                ]
            )
        )
        await engine.retain(
            alice,
            "team:eng",
            RetainRequest(content="随便聊聊 PG16 和 MySQL", visibility=Visibility.TEAM),
        )
        await engine.worker.flush_subject(alice, "team:eng", "alice")

        # Original PG16 fact MUST remain ACTIVE (not falsely killed!)
        active_items = await engine.repo.list_active_memories_for_subject(
            alice, "team:eng", "alice"
        )
        texts = {m.text for m in active_items}
        assert "主库默认使用 PostgreSQL 16" in texts
        assert "也许以后会试一下 MySQL" in texts
        assert "推测团队计划全面迁移云厂商" not in texts  # routed to review_queue!

        # Check assistant speaker_role preserved & low-conf supersedes deferred attr recorded
        pg_mem = next(m for m in active_items if "PostgreSQL 16" in m.text)
        assert pg_mem.attrs.get("speaker_role") == "assistant"
        mysql_mem = next(m for m in active_items if "MySQL" in m.text)
        assert pg_mem.id in (mysql_mem.attrs.get("low_conf_supersedes_deferred") or [])

        # Check low-conf derives landed in review_queue
        reviews = await engine.list_reviews(admin, "team:eng")
        assert any(
            r.payload.get("inference_kind") == "derives"
            and "全面迁移云厂商" in str(r.payload.get("text"))
            for r in reviews
        )

        # Verify alias resolved to PostgreSQL & unlisted ontology type fell back to concept
        ents, links, _ = await engine.repo.query_graph(alice, "team:eng", hops=1)
        ent_by_canon = {e.canonical_name: e for e in ents}
        assert "postgresql" in ent_by_canon
        assert "pg16" not in ent_by_canon  # resolved to postgresql!
        assert ent_by_canon["unknownthing"].entity_type == "concept"
        assert any(lk.link_type == LinkType.EXTENDS for lk in links)
    finally:
        await engine.aclose()


async def test_dream_four_actions_procedure_feedback_retractions_and_semantic_forget(
    tmp_path: Path,
) -> None:
    """Verify Dream create/corroborate/refine/correct, procedure feedback, retractions & forget."""
    engine, router = await _make_engine(tmp_path)
    try:
        alice = RequestContext(
            tenant_id="local", user_id="alice", agent_id="claude", roles=["owner"]
        )
        space_id = "personal:alice"
        await engine.repo.ensure_space(
            alice,
            SpaceRecord(id=space_id, tenant_id="local", kind=SpaceKind.PERSONAL, owner_id="alice"),
        )

        # Seed 2 WORLD facts + 2 PROCEDURE facts
        async def _add_item(mid: str, text: str, ft: FactType) -> MemoryItem:
            item = MemoryItem(
                id=mid,
                tenant_id="local",
                space_id=space_id,
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path=f"mem://personal/alice/{ft.value}/{mid}.md",
                fact_type=ft,
                text=text,
                summary_l0=text[:40],
                content_hash=f"h_{mid}",
            )
            return await engine.repo.upsert_memory(
                alice, item, deterministic_embed(text, 16)
            )

        w1 = await _add_item("m_w1", "数据库迁移前必须先做逻辑备份", FactType.WORLD)
        w2 = await _add_item("m_w2", "数据库上线前必须先在灰度环境压测", FactType.WORLD)
        p1 = await _add_item("m_p1", "SOP步骤：部署脚本执行 uv run pytest 门禁", FactType.PROCEDURE)
        p2 = await _add_item("m_p2", "SOP步骤：部署脚本执行 ruff check 门禁", FactType.PROCEDURE)

        # 1. Dream CREATE on both observation and procedure tracks independently
        dream1 = await engine.run_dream(alice, space_id, DreamRequest(min_facts=2))
        assert dream1.observations_created == 2
        assert dream1.procedures_evolved == 1
        insights_all = await engine.list_insights(alice, space_id, track="all")
        insights_proc = await engine.list_insights(alice, space_id, track="procedure")
        assert insights_all.total == 2
        assert insights_proc.total == 1
        assert insights_proc.insights[0].fact_type == FactType.PROCEDURE

        # 2. Add a 3rd world fact and test Dream CORROBORATE -> REFINE -> CORRECT
        w3 = await _add_item("m_w3", "数据库发布后必须验证慢查询日志", FactType.WORLD)
        router.next_consolidate_results.append(
            ConsolidationResult(
                observations=[
                    ConsolidatedObservation(
                        text="数据库变更三步铁律（已佐证）",
                        summary_l0="变更铁律",
                        parent_indices=[1, 2, 3],
                        confidence=0.90,
                        action="corroborate",
                        target_observation_index=1,
                    )
                ]
            )
        )
        dream2 = await engine.run_dream(alice, space_id, DreamRequest(min_facts=2))
        assert dream2.observations_corroborated == 1

        # Add 4th world fact -> Dream REFINE
        await _add_item("m_w4", "数据库回滚脚本必须提前演练", FactType.WORLD)
        router.next_consolidate_results.append(
            ConsolidationResult(
                observations=[
                    ConsolidatedObservation(
                        text="数据库全生命周期治理准则（含回滚演练）",
                        summary_l0="数据库治理准则",
                        parent_indices=[1, 2, 3, 4],
                        confidence=0.93,
                        action="refine",
                        target_observation_index=1,
                    )
                ]
            )
        )
        dream3 = await engine.run_dream(alice, space_id, DreamRequest(min_facts=2))
        assert dream3.observations_refined == 1

        # Add 5th world fact -> Dream CORRECT
        await _add_item("m_w5", "数据库变更必须走双人复核审批", FactType.WORLD)
        router.next_consolidate_results.append(
            ConsolidationResult(
                observations=[
                    ConsolidatedObservation(
                        text="修正版：数据库变更强制双人复核+备份+回滚演练",
                        summary_l0="修正版数据库准则",
                        parent_indices=[1, 2, 3, 4, 5],
                        confidence=0.95,
                        action="correct",
                        target_observation_index=1,
                    )
                ]
            )
        )
        dream4 = await engine.run_dream(alice, space_id, DreamRequest(min_facts=2))
        assert dream4.observations_corrected == 1
        assert dream4.observations_created == 1

        # 3. Procedure feedback boosts positive item over negative item in recall
        fb_pos = await engine.record_memory_feedback(
            alice, space_id, p2.id, MemoryFeedbackRequest(signal="positive")
        )
        assert fb_pos is not None and fb_pos.feedback_weight > 1.0
        for _ in range(3):
            await engine.record_memory_feedback(
                alice, space_id, p2.id, MemoryFeedbackRequest(signal="positive")
            )
            await engine.record_memory_feedback(
                alice, space_id, p1.id, MemoryFeedbackRequest(signal="negative")
            )
        rec_proc = await engine.recall(
            alice, space_id, RecallRequest(query="SOP步骤 部署脚本 门禁", top_k=5)
        )
        proc_ids = [m.id for m in rec_proc.items if m.id in {p1.id, p2.id}]
        assert proc_ids and proc_ids[0] == p2.id

        # 4. Single-source invalidation retraction cascade:
        #    Procedure observation depends on p1 & p2. Invalidate p1 -> obs recalculated;
        #    then invalidate p2 -> obs cascade-retracted!
        inv1 = await engine.invalidate_memory(
            alice, space_id, p1.id, MemoryInvalidateRequest(reason="deprecated_step")
        )
        assert inv1.invalidated is True
        assert len(inv1.recalculated_observation_ids) == 1
        proc_obs_id = inv1.recalculated_observation_ids[0]
        obs_after_1 = await engine.repo.get_memory(alice, proc_obs_id)
        assert obs_after_1 is not None
        assert obs_after_1.status == MemoryStatus.ACTIVE
        assert obs_after_1.proof_count == 1
        assert p1.id not in (obs_after_1.attrs.get("parent_memory_ids") or [])

        inv2 = await engine.invalidate_memory(
            alice, space_id, p2.id, MemoryInvalidateRequest(reason="replaced_pipeline")
        )
        assert inv2.invalidated is True
        assert proc_obs_id in inv2.retracted_observation_ids
        obs_after_2 = await engine.repo.get_memory(alice, proc_obs_id)
        assert obs_after_2 is not None and obs_after_2.status == MemoryStatus.INVALIDATED
        assert (await engine.list_insights(alice, space_id, track="procedure")).total == 0

        # 5. Semantic forget: dry_run=True preview (zero side effects) -> dry_run=False execute
        preview = await engine.semantic_forget(
            alice, space_id, SemanticForgetRequest(query="慢查询日志", dry_run=True, limit=5)
        )
        assert preview.dry_run is True
        assert preview.matched_count >= 1
        assert preview.forgotten_count == 0
        assert (await engine.repo.get_memory(alice, w3.id)).status == MemoryStatus.ACTIVE  # type: ignore[union-attr]

        executed = await engine.semantic_forget(
            alice,
            space_id,
            SemanticForgetRequest(query="慢查询日志", dry_run=False, limit=1, reason="cleanup"),
        )
        assert executed.dry_run is False
        assert executed.forgotten_count == 1
        assert len(executed.recalculated_observation_ids) >= 1 or len(
            executed.retracted_observation_ids
        ) >= 1
        _ = (w1, w2)
    finally:
        await engine.aclose()
