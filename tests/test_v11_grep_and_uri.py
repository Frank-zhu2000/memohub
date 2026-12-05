"""v1.1-M1 TDD tests: ACL/RLS grep with ReDoS guard + mem://resources/ & mem://timeline/ URIs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.grep_service import validate_grep_pattern
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import InvalidInputError
from memohub.models import (
    AclEntry,
    AclPermission,
    GrepRequest,
    MemoryItem,
    RequestContext,
    RetainRequest,
    SlotUpsertRequest,
    SpaceKind,
    SpaceRecord,
    UriTier,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed


async def _make_engine(tmp_path: Path) -> MemoHubEngine:
    cfg = Settings(
        mode="personal",
        sqlite_path=str(tmp_path / "grep_uri.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    return MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(cfg.md_export_dir, enable_local_md=False),
    )


def test_grep_pattern_validation_rejects_redos_invalid_and_oversized_patterns() -> None:
    # Empty or too long (> 256)
    with pytest.raises(InvalidInputError):
        validate_grep_pattern("", regex=False)
    with pytest.raises(InvalidInputError):
        validate_grep_pattern("a" * 257, regex=False)

    # Invalid regex syntax
    with pytest.raises(InvalidInputError):
        validate_grep_pattern("[unclosed(", regex=True)

    # Catastrophic backtracking nested quantifiers (ReDoS guard)
    for evil in ("(a+)+$", "(.*)*b", "([a-zA-Z]+)*x", "(a|aa)+", "a.*b.*c.*d"):
        with pytest.raises(InvalidInputError):
            validate_grep_pattern(evil, regex=True)

    # Safe regex & literal substring compile cleanly
    compiled = validate_grep_pattern(r"prod\.region\s*=\s*\w+", regex=True)
    assert compiled is not None
    assert validate_grep_pattern("(a+)+", regex=False) is None


async def test_grep_4tier_acl_zero_leak_line_numbers_traversal_and_truncation(
    tmp_path: Path,
) -> None:
    engine = await _make_engine(tmp_path)
    await engine.start()
    try:
        alice = RequestContext(
            tenant_id="t_grep", user_id="alice", agent_id="claude", roles=["member"]
        )
        bob = RequestContext(
            tenant_id="t_grep", user_id="bob", agent_id="codex", roles=["member"]
        )
        admin = RequestContext(
            tenant_id="t_grep", user_id="boss", agent_id="ops", roles=["admin"]
        )
        await engine.repo.ensure_space(
            admin,
            SpaceRecord(id="team:g", tenant_id="t_grep", kind=SpaceKind.TEAM, owner_id="boss"),
        )
        await engine.repo.grant_acl(
            admin,
            AclEntry(
                id="acl_g_alice",
                tenant_id="t_grep",
                space_id="team:g",
                resource_uri_prefix="mem://",
                principal_id="alice",
                permission=AclPermission.WRITE,
            ),
        )
        await engine.repo.grant_acl(
            admin,
            AclEntry(
                id="acl_g_bob_sec",
                tenant_id="t_grep",
                space_id="team:g",
                resource_uri_prefix="mem://team/g/sec_a/",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        # Alice private memory & private rag_only resource with ALPHA_PRIVATE
        await engine.repo.upsert_memory(
            alice,
            MemoryItem(
                id="mem_g_priv",
                tenant_id="t_grep",
                space_id="team:g",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path="mem://private/alice/secret.md",
                text="第一行\nALPHA_PRIVATE_MEM",
                content_hash="hg_priv",
            ),
            deterministic_embed("ALPHA_PRIVATE_MEM", 16),
        )
        await engine.retain(
            alice,
            "team:g",
            RetainRequest(
                content="# 私有文档\n第二行\nALPHA_PRIVATE_RES",
                visibility=Visibility.PRIVATE,
                task_type="rag_only",
            ),
        )

        # Team rag_only doc with exact multi-line headings
        await engine.retain(
            admin,
            "team:g",
            RetainRequest(
                content=(
                    "# 运维规范\n"
                    "环境列表：\n"
                    "## 生产区域\n"
                    "ALPHA_TEAM_LINE4\n"
                    "prod.region = cn-hangzhou"
                ),
                visibility=Visibility.TEAM,
                task_type="rag_only",
                uri_hint="team/ops.md",
            ),
        )

        # Restricted boundary test: sec_a/ vs sec_a_other/
        await engine.repo.upsert_memory(
            admin,
            MemoryItem(
                id="mem_g_rest_ok",
                tenant_id="t_grep",
                space_id="team:g",
                user_id="boss",
                agent_id="ops",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/g/sec_a/ok.md",
                text="ALPHA_REST_ALLOWED",
                content_hash="hg_ra",
            ),
            deterministic_embed("ALPHA_REST_ALLOWED", 16),
        )
        await engine.repo.upsert_memory(
            admin,
            MemoryItem(
                id="mem_g_rest_trap",
                tenant_id="t_grep",
                space_id="team:g",
                user_id="boss",
                agent_id="ops",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/g/sec_a_other/trap.md",
                text="ALPHA_REST_TRAP",
                content_hash="hg_rt",
            ),
            deterministic_embed("ALPHA_REST_TRAP", 16),
        )

        # Team slot with ALPHA_SLOT
        await engine.upsert_slot(
            admin,
            "team:g",
            "deploy.region",
            SlotUpsertRequest(
                subject_id="boss",
                value="ALPHA_SLOT_HZ",
                visibility=Visibility.TEAM,
            ),
        )

        # 1. Admin greps "ALPHA_" -> sees TEAM, RESTRICTED, SLOT, NEVER Alice's PRIVATE!
        admin_res = await engine.grep_uri(
            admin, GrepRequest(space_id="team:g", pattern="ALPHA_")
        )
        admin_snippets = [m.snippet for m in admin_res.matches]
        assert all("ALPHA_PRIVATE" not in s for s in admin_snippets)
        assert any("ALPHA_TEAM_LINE4" in s for s in admin_snippets)
        assert any("ALPHA_REST_ALLOWED" in s for s in admin_snippets)
        assert any("ALPHA_SLOT_HZ" in s for s in admin_snippets)

        # Exact 1-based line number on resource chunk (ALPHA_TEAM_LINE4 is line 4!)
        team_match = next(m for m in admin_res.matches if "ALPHA_TEAM_LINE4" in m.snippet)
        assert team_match.kind == "resource"
        assert team_match.start_line == 4
        assert team_match.end_line == 4
        assert "生产区域" in team_match.heading_breadcrumb

        # 2. Bob greps "ALPHA_" -> sees TEAM & sec_a/, NEVER sec_a_other/ or Alice PRIVATE!
        bob_res = await engine.grep_uri(bob, GrepRequest(space_id="team:g", pattern="ALPHA_"))
        bob_snippets = [m.snippet for m in bob_res.matches]
        assert any("ALPHA_REST_ALLOWED" in s for s in bob_snippets)
        assert all("ALPHA_REST_TRAP" not in s for s in bob_snippets)
        assert all("ALPHA_PRIVATE" not in s for s in bob_snippets)

        # 3. Regex match on resource chunk
        rx_res = await engine.grep_uri(
            admin,
            GrepRequest(
                space_id="team:g",
                pattern=r"prod\.region\s*=\s*cn-\w+",
                regex=True,
                uri_prefix="mem://resources/",
            ),
        )
        assert len(rx_res.matches) == 1
        assert rx_res.matches[0].start_line == 5

        # 4. Path traversal in uri_prefix rejected (InvalidInputError -> HTTP 422)
        with pytest.raises(InvalidInputError):
            await engine.grep_uri(
                admin,
                GrepRequest(space_id="team:g", pattern="ALPHA", uri_prefix="mem://../etc/passwd"),
            )

        # 5. Scan cap sets truncated=True
        trunc_res = await engine.grep_uri(
            admin,
            GrepRequest(space_id="team:g", pattern="ALPHA_", max_scan_items=1),
        )
        assert trunc_res.truncated is True
        assert trunc_res.scanned_items == 1
    finally:
        await engine.aclose()


async def test_mem_resources_and_mem_timeline_progressive_browsing_with_acl_and_as_of(
    tmp_path: Path,
) -> None:
    engine = await _make_engine(tmp_path)
    await engine.start()
    try:
        alice = RequestContext(
            tenant_id="t_browse", user_id="alice", agent_id="claude", roles=["member"]
        )
        bob = RequestContext(
            tenant_id="t_browse", user_id="bob", agent_id="codex", roles=["member"]
        )
        await engine.repo.ensure_space(
            alice,
            SpaceRecord(id="team:br", tenant_id="t_browse", kind=SpaceKind.TEAM, owner_id="alice"),
        )
        await engine.repo.grant_acl(
            alice,
            AclEntry(
                id="acl_br_bob",
                tenant_id="t_browse",
                space_id="team:br",
                resource_uri_prefix="mem://",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        d1 = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
        d2 = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)

        await engine.repo.upsert_memory(
            alice,
            MemoryItem(
                id="mem_tl_d1",
                tenant_id="t_browse",
                space_id="team:br",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.TEAM,
                uri_path="mem://team/br/m1.md",
                text="11月10日完成架构评审",
                summary_l0="架构评审完成",
                content_hash="htl1",
                valid_from=d1,
            ),
            deterministic_embed("架构评审完成", 16),
        )
        await engine.repo.upsert_memory(
            alice,
            MemoryItem(
                id="mem_tl_d2_priv",
                tenant_id="t_browse",
                space_id="team:br",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path="mem://private/alice/m2.md",
                text="11月12日Alice私人日程",
                summary_l0="Alice私人日程",
                content_hash="htl2",
                valid_from=d2,
            ),
            deterministic_embed("Alice私人日程", 16),
        )

        # Team & private rag_only resources
        res_team = await engine.retain(
            alice,
            "team:br",
            RetainRequest(
                content="# 设计规范\n正文第一段\n## 接口约定\n正文第二段",
                visibility=Visibility.TEAM,
                task_type="rag_only",
                uri_hint="team/spec.md",
            ),
        )
        await engine.retain(
            alice,
            "team:br",
            RetainRequest(
                content="# 私人草稿\n绝密内容",
                visibility=Visibility.PRIVATE,
                task_type="rag_only",
                uri_hint="private/draft.md",
            ),
        )

        # 1. mem://resources/ browsing respects 4-tier ACL and renders L0/L1/L2
        bob_res_dirs = await engine.list_uri(bob, "team:br", "mem://resources/")
        assert [n.name for n in bob_res_dirs] == ["team"]  # private/ hidden from Bob!
        bob_res_files = await engine.list_uri(bob, "team:br", "mem://resources/team/")
        assert [n.name for n in bob_res_files] == ["spec.md"]

        spec_uri = "mem://resources/team/spec.md"
        l0 = await engine.browse_uri(bob, "team:br", spec_uri, tier=UriTier.L0)
        l1 = await engine.browse_uri(bob, "team:br", spec_uri, tier=UriTier.L1)
        l2 = await engine.browse_uri(bob, "team:br", spec_uri, tier=UriTier.L2)
        assert "设计规范" in l0
        assert "## 接口约定" in l1
        assert "正文第二段" in l2
        assert res_team.resource_id is not None and res_team.resource_id in l2

        # Bob reading Alice's private resource URI gets empty view (0 leakage)
        bob_priv_read = await engine.browse_uri(
            bob, "team:br", "mem://resources/private/draft.md", tier=UriTier.L2
        )
        assert "绝密内容" not in bob_priv_read

        # 2. mem://timeline/ groups by YYYY-MM-DD, enforces ACL & supports as_of
        alice_dates = await engine.list_uri(alice, "team:br", "mem://timeline/")
        alice_date_names = [n.name for n in alice_dates]
        assert "2026-11-10" in alice_date_names
        assert "2026-11-12" in alice_date_names

        bob_dates = await engine.list_uri(bob, "team:br", "mem://timeline/")
        bob_date_names = [n.name for n in bob_dates]
        assert "2026-11-10" in bob_date_names
        assert "2026-11-12" not in bob_date_names  # Alice's private memory date hidden!

        # as_of=2026-11-11 hides 2026-11-12 even for Alice
        asof_dates = await engine.list_uri(
            alice, "team:br", "mem://timeline/", as_of=datetime(2026, 11, 11, 0, 0, tzinfo=UTC)
        )
        assert [n.name for n in asof_dates] == ["2026-11-10"]

        # Drilling into a timeline date lists entries and renders L1/L2
        day_nodes = await engine.list_uri(bob, "team:br", "mem://timeline/2026-11-10/")
        assert len(day_nodes) == 1
        assert day_nodes[0].kind == "file"
        day_view = await engine.browse_uri(
            bob, "team:br", "mem://timeline/2026-11-10/", tier=UriTier.L2
        )
        assert "11月10日完成架构评审" in day_view
    finally:
        await engine.aclose()
