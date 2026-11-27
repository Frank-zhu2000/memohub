"""Week 2 Task 5 End-to-End Acceptance Suite: ACL=0, DB+MD Erasure=0, P95 Latency Gates."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Header
from fastapi.testclient import TestClient

import memohub.api.app as app_module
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
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed

logger = logging.getLogger(__name__)


def _header_request_context(
    x_tenant_id: str = Header(default="local"),
    x_user_id: str = Header(default="owner"),
    x_agent_id: str = Header(default="default"),
    x_roles: str = Header(default="owner"),
) -> RequestContext:
    roles = [r.strip() for r in x_roles.split(",") if r.strip()] or ["member"]
    return RequestContext(
        tenant_id=x_tenant_id,
        user_id=x_user_id,
        agent_id=x_agent_id,
        roles=roles,
    )


def _acceptance_extractor(
    text: str, existing_indexed: list[tuple[int, str]]
) -> ExtractionResult:
    """Deterministic bilingual extractor for E2E ACL and lifecycle tests."""
    add: list[ExtractedFact] = []
    invalidate: list[int] = []
    static_profile: list[str] = []
    dynamic_profile: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if "SECRET_PRIVATE_ALPHA" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0="Alice 私有绩效目标",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="private",
                    confidence=0.95,
                )
            )
            continue
        if "TEAM_CONV_BETA" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0="团队统一使用 uv 和 ruff",
                    fact_type=FactType.PROCEDURE,
                    uri_subpath="conventions",
                    confidence=0.92,
                )
            )
            continue
        if "RESTRICTED_INCIDENT_GAMMA" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0="P0 数据库事故复盘",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="incidents",
                    confidence=0.98,
                )
            )
            continue
        if "AGENT_CLAUDE_DELTA" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0="Claude Agent 专属上下文",
                    fact_type=FactType.WORLD,
                    uri_subpath="agent",
                    confidence=0.90,
                )
            )
            continue
        if "PERSONAL_ALICE_SECRET" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0="Alice 个人秘密坐标",
                    fact_type=FactType.WORLD,
                    uri_subpath="world",
                    confidence=0.96,
                )
            )
            static_profile.append("常驻城市：北京海淀 PERSONAL_PROFILE_STATIC")
            dynamic_profile.append("隐私研发计划：MemoHub PERSONAL_PROFILE_DYNAMIC")
            continue

        m_addr = re.search(r"地址[:：]\s*(.+)$", line)
        if m_addr:
            addr = m_addr.group(1).strip()
            superseded = [
                idx
                for idx, old_txt in existing_indexed
                if "收货地址" in old_txt and addr not in old_txt
            ]
            add.append(
                ExtractedFact(
                    text=f"Alice 收货地址：{addr}",
                    summary_l0=f"收货地址 {addr[:28]}",
                    fact_type=FactType.WORLD,
                    uri_subpath="world",
                    confidence=0.95,
                    supersedes_indices=superseded,
                )
            )
            invalidate.extend(superseded)
            static_profile.append(f"当前地址：{addr}")
            continue

        m_pref = re.search(r"偏好[:：]\s*(.+)$", line)
        if m_pref:
            pref = m_pref.group(1).strip()
            add.append(
                ExtractedFact(
                    text=f"Alice 偏好：{pref}",
                    summary_l0=f"偏好 {pref[:20]}",
                    fact_type=FactType.PREFERENCE,
                    uri_subpath="preferences",
                    confidence=0.93,
                )
            )
            dynamic_profile.append(f"近期偏好：{pref}")

    return ExtractionResult(
        add=add,
        invalidate_indices=sorted(set(invalidate)),
        profile_static=static_profile,
        profile_dynamic=dynamic_profile,
    )


def _build_engine(
    tmp_path: Path,
    *,
    db_subpath: str = "memohub.db",
    export_subpath: str = "md_export",
    enable_local_md: bool = True,
    recall_timeout_ms: int = 500,
) -> tuple[MemoHubEngine, SqliteRepository, Path]:
    db_path = tmp_path / db_subpath
    export_dir = tmp_path / export_subpath
    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        md_export_dir=str(export_dir),
        enable_md_projection=enable_local_md,
        recall_timeout_ms=recall_timeout_ms,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    router = FakeModelRouter(dim=16, extractor=_acceptance_extractor)
    projector = UriProjector(str(export_dir), enable_local_md=enable_local_md)
    engine = MemoHubEngine(cfg, repo, WriteGuard(block_prompt_injection=True), router, projector)
    return engine, repo, export_dir


def test_week2_e2e_acl_zero_leakage_across_all_rest_endpoints(tmp_path: Path) -> None:
    engine, repo, export_dir = _build_engine(
        tmp_path,
        db_subpath="acl_e2e/memohub.db",
        export_subpath="acl_e2e/md",
        enable_local_md=True,
    )
    asyncio.run(repo.init_schema())

    alice_headers = {
        "X-Tenant-Id": "tenant_a",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "owner",
    }
    bob_headers = {
        "X-Tenant-Id": "tenant_a",
        "X-User-Id": "bob",
        "X-Agent-Id": "bob-agent",
        "X-Roles": "member",
    }
    admin_headers = {
        "X-Tenant-Id": "tenant_a",
        "X-User-Id": "admin",
        "X-Agent-Id": "admin-agent",
        "X-Roles": "admin",
    }
    eve_headers = {
        "X-Tenant-Id": "tenant_b",
        "X-User-Id": "eve",
        "X-Agent-Id": "eve-agent",
        "X-Roles": "admin",
    }
    eve_member_headers = {
        "X-Tenant-Id": "tenant_b",
        "X-User-Id": "eve",
        "X-Agent-Id": "eve-agent",
        "X-Roles": "member",
    }

    alice_ctx = RequestContext(
        tenant_id="tenant_a", user_id="alice", agent_id="claude", roles=["owner"]
    )
    admin_ctx = RequestContext(
        tenant_id="tenant_a", user_id="admin", agent_id="admin-agent", roles=["admin"]
    )

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            try:
                # 1. Seed personal:alice (private fact + profile + local .md)
                r_p = client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={
                        "content": "记忆：PERSONAL_ALICE_SECRET 机密坐标",
                        "visibility": "private",
                    },
                )
                assert r_p.status_code == 202
                assert (
                    client.portal.call(engine.flush_buffer, alice_ctx, "personal:alice", "alice")
                    == 1
                )
                assert (export_dir / "personal" / "alice" / "persona.md").is_file()

                # 1b. Seed a custom-named SpaceKind.PERSONAL space ("alice_diary")
                r_diary = client.post(
                    "/v1/spaces/alice_diary/retain",
                    headers=alice_headers,
                    json={
                        "content": "记忆：PERSONAL_ALICE_SECRET 自定义个人空间日记",
                        "visibility": "private",
                    },
                )
                assert r_diary.status_code == 202
                assert (
                    client.portal.call(engine.flush_buffer, alice_ctx, "alice_diary", "alice")
                    == 1
                )

                # 2. Seed team:eng with private, team, agent, and restricted (incidents/)
                for vis, uri_hint, content in (
                    (
                        "private",
                        "mem://team/eng/private/alice_note.md",
                        "机密条目：SECRET_PRIVATE_ALPHA",
                    ),
                    (
                        "team",
                        "mem://team/eng/conventions/style.md",
                        "机密条目：TEAM_CONV_BETA",
                    ),
                    (
                        "agent",
                        "mem://team/eng/agent/claude_note.md",
                        "机密条目：AGENT_CLAUDE_DELTA",
                    ),
                ):
                    resp = client.post(
                        "/v1/spaces/team:eng/retain",
                        headers=alice_headers,
                        json={"content": content, "visibility": vis, "uri_hint": uri_hint},
                    )
                    assert resp.status_code == 202
                    assert (
                        client.portal.call(engine.flush_buffer, alice_ctx, "team:eng", "alice") == 1
                    )

                r_rest = client.post(
                    "/v1/spaces/team:eng/retain",
                    headers=admin_headers,
                    json={
                        "content": "机密条目：RESTRICTED_INCIDENT_GAMMA",
                        "visibility": "restricted",
                        "uri_hint": "mem://team/eng/incidents/p0.md",
                        "subject_id": "incidents",
                    },
                )
                assert r_rest.status_code == 202
                assert (
                    client.portal.call(engine.flush_buffer, admin_ctx, "team:eng", "incidents") == 1
                )

                # Grant Bob READ on team:eng/conventions/ ONLY
                r_acl = client.post(
                    "/v1/spaces/team:eng/acl",
                    headers=alice_headers,
                    json={
                        "principal_id": "bob",
                        "resource_uri_prefix": "mem://team/eng/conventions/",
                        "role": "member",
                        "permission": "read",
                    },
                )
                assert r_acl.status_code == 200

                # Collect memory IDs as authorized callers for provenance/revisions/invalidate tests
                alice_personal_items = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_headers,
                    json={"query": "PERSONAL_ALICE_SECRET", "include_profile": True},
                ).json()["items"]
                assert len(alice_personal_items) == 1
                personal_mem_id = alice_personal_items[0]["id"]

                alice_team_items = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=alice_headers,
                    json={"query": "机密条目", "top_k": 10, "include_profile": False},
                ).json()["items"]
                by_marker = {
                    marker: next(it["id"] for it in alice_team_items if marker in it["text"])
                    for marker in ("SECRET_PRIVATE_ALPHA", "TEAM_CONV_BETA", "AGENT_CLAUDE_DELTA")
                }

                admin_team_items = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=admin_headers,
                    json={"query": "RESTRICTED_INCIDENT_GAMMA", "include_profile": False},
                ).json()["items"]
                restricted_mem_id = next(
                    it["id"] for it in admin_team_items if "RESTRICTED_INCIDENT_GAMMA" in it["text"]
                )
                all_mem_ids = [
                    personal_mem_id,
                    by_marker["SECRET_PRIVATE_ALPHA"],
                    by_marker["TEAM_CONV_BETA"],
                    by_marker["AGENT_CLAUDE_DELTA"],
                    restricted_mem_id,
                ]
                all_secret_markers = (
                    "PERSONAL_ALICE_SECRET",
                    "PERSONAL_PROFILE_STATIC",
                    "PERSONAL_PROFILE_DYNAMIC",
                    "SECRET_PRIVATE_ALPHA",
                    "TEAM_CONV_BETA",
                    "AGENT_CLAUDE_DELTA",
                    "RESTRICTED_INCIDENT_GAMMA",
                )

                # --- A. Cross-tenant Eve (tenant_b, admin) ---
                for space_id in ("personal:alice", "team:eng"):
                    eve_rec = client.post(
                        f"/v1/spaces/{space_id}/recall",
                        headers=eve_headers,
                        json={
                            "query": "机密条目 PERSONAL_ALICE_SECRET",
                            "subject_id": "alice",
                            "include_profile": True,
                            "top_k": 10,
                        },
                    )
                    assert eve_rec.status_code == 200
                    assert eve_rec.json()["items"] == []
                    assert eve_rec.json()["profile"]["static_facts"] == []
                    assert eve_rec.json()["profile"]["dynamic_context"] == []
                    for marker in all_secret_markers:
                        assert marker not in eve_rec.text

                    eve_ls = client.get(
                        "/v1/uri/ls",
                        headers=eve_headers,
                        params={"space_id": space_id, "uri": "mem://"},
                    )
                    assert eve_ls.status_code == 200
                    assert eve_ls.json()["nodes"] == []

                    eve_read = client.get(
                        "/v1/uri/read",
                        headers=eve_headers,
                        params={"space_id": space_id, "uri": "mem://", "tier": "L2"},
                    )
                    assert eve_read.status_code == 200
                    assert "(空)" in eve_read.json()["content"]
                    for marker in all_secret_markers:
                        assert marker not in eve_read.text

                    eve_prof = client.get(
                        f"/v1/spaces/{space_id}/profile/alice",
                        headers=eve_headers,
                    )
                    assert eve_prof.status_code == 200
                    assert eve_prof.json()["static_facts"] == []
                    assert eve_prof.json()["dynamic_context"] == []
                    assert eve_prof.json()["rendered_md"] == ""

                eve_prof_uri = client.get(
                    "/v1/uri/read",
                    headers=eve_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/profile/persona.md",
                    },
                )
                assert eve_prof_uri.status_code == 200
                assert "(空)" in eve_prof_uri.json()["content"]

                for mid in all_mem_ids:
                    eve_prov = client.get(f"/v1/memories/{mid}/provenance", headers=eve_headers)
                    assert eve_prov.status_code == 200
                    assert eve_prov.json() == []

                    eve_rev = client.get(f"/v1/memories/{mid}/revisions", headers=eve_headers)
                    assert eve_rev.status_code == 200
                    assert eve_rev.json() == []

                    eve_inv = client.post(
                        f"/v1/memories/{mid}:invalidate",
                        headers=eve_headers,
                        json={"reason": "cross_tenant_attack"},
                    )
                    assert eve_inv.status_code == 404

                assert (
                    client.post(
                        "/v1/spaces/personal:alice/retain",
                        headers=eve_headers,
                        json={"content": "cross-tenant write"},
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        "/v1/spaces/personal:alice/profile/alice",
                        headers=eve_headers,
                        json={"static_facts": ["hijacked"], "dynamic_context": []},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/spaces/personal:alice/acl",
                        headers=eve_headers,
                        json={"principal_id": "eve", "permission": "admin"},
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        "/v1/spaces/personal:alice/acl",
                        headers=eve_headers,
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/personal/md/sync",
                        headers=eve_headers,
                        json={"space_id": "personal:alice", "subject_id": "alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        "/v1/subjects/alice/erasure",
                        headers=eve_headers,
                        params={"space_id": "personal:alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        "/v1/subjects/alice/erasure",
                        headers=eve_member_headers,
                    ).status_code
                    == 403
                )
                # Even cross-tenant admin calling global erasure (space_id=None) must NOT touch
                # tenant_a's DB rows or local .md files on disk.
                eve_global_erase = client.delete("/v1/subjects/alice/erasure", headers=eve_headers)
                assert eve_global_erase.status_code == 200
                assert all(v == 0 for v in eve_global_erase.json()["erased"].values())
                assert (export_dir / "personal" / "alice" / "persona.md").is_file()

                eve_mem0 = client.post(
                    "/compat/mem0/v1/memories/search",
                    headers=eve_headers,
                    json={"query": "PERSONAL_ALICE_SECRET", "user_id": "alice"},
                )
                assert eve_mem0.status_code == 200
                assert eve_mem0.json()["results"] == []

                # --- B. Same-tenant Bob (READ on team:eng/conventions/ only) ---
                bob_team_rec = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=bob_headers,
                    json={"query": "机密条目", "top_k": 10, "include_profile": False},
                )
                assert bob_team_rec.status_code == 200
                assert [it["id"] for it in bob_team_rec.json()["items"]] == [
                    by_marker["TEAM_CONV_BETA"]
                ]
                for forbidden in (
                    "SECRET_PRIVATE_ALPHA",
                    "RESTRICTED_INCIDENT_GAMMA",
                    "AGENT_CLAUDE_DELTA",
                ):
                    assert forbidden not in bob_team_rec.text

                # Adversarial visibility filter cannot bypass ACL
                for vis_filter in ("private", "restricted", "agent"):
                    adv = client.post(
                        "/v1/spaces/team:eng/recall",
                        headers=bob_headers,
                        json={
                            "query": "机密条目",
                            "include_profile": False,
                            "filters": {"visibilities": [vis_filter]},
                        },
                    )
                    assert adv.status_code == 200
                    assert adv.json()["items"] == []

                bob_pers_rec = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=bob_headers,
                    json={
                        "query": "PERSONAL_ALICE_SECRET",
                        "subject_id": "alice",
                        "include_profile": True,
                    },
                )
                assert bob_pers_rec.status_code == 200
                assert bob_pers_rec.json()["items"] == []
                assert bob_pers_rec.json()["profile"]["static_facts"] == []
                assert bob_pers_rec.json()["profile"]["dynamic_context"] == []

                bob_ls_root = client.get(
                    "/v1/uri/ls",
                    headers=bob_headers,
                    params={"space_id": "team:eng", "uri": "mem://team/eng/"},
                )
                assert bob_ls_root.status_code == 200
                assert [n["name"] for n in bob_ls_root.json()["nodes"]] == ["conventions"]

                for forbidden_uri in (
                    "mem://team/eng/private/",
                    "mem://team/eng/incidents/",
                    "mem://team/eng/agent/",
                ):
                    assert (
                        client.get(
                            "/v1/uri/ls",
                            headers=bob_headers,
                            params={"space_id": "team:eng", "uri": forbidden_uri},
                        ).json()["nodes"]
                        == []
                    )
                    r_forb = client.get(
                        "/v1/uri/read",
                        headers=bob_headers,
                        params={"space_id": "team:eng", "uri": forbidden_uri, "tier": "L2"},
                    )
                    assert r_forb.status_code == 200
                    assert "(空)" in r_forb.json()["content"]

                bob_read_team = client.get(
                    "/v1/uri/read",
                    headers=bob_headers,
                    params={"space_id": "team:eng", "uri": "mem://team/eng/", "tier": "L2"},
                )
                assert bob_read_team.status_code == 200
                assert "TEAM_CONV_BETA" in bob_read_team.json()["content"]
                for forbidden in (
                    "SECRET_PRIVATE_ALPHA",
                    "RESTRICTED_INCIDENT_GAMMA",
                    "AGENT_CLAUDE_DELTA",
                ):
                    assert forbidden not in bob_read_team.text

                assert (
                    client.get(
                        "/v1/uri/ls",
                        headers=bob_headers,
                        params={"space_id": "personal:alice", "uri": "mem://"},
                    ).json()["nodes"]
                    == []
                )
                bob_pers_prof = client.get(
                    "/v1/spaces/personal:alice/profile/alice", headers=bob_headers
                )
                assert bob_pers_prof.status_code == 200
                assert bob_pers_prof.json()["static_facts"] == []
                assert bob_pers_prof.json()["dynamic_context"] == []

                assert (
                    len(
                        client.get(
                            f"/v1/memories/{by_marker['TEAM_CONV_BETA']}/provenance",
                            headers=bob_headers,
                        ).json()
                    )
                    == 1
                )
                for hidden_id in (
                    personal_mem_id,
                    by_marker["SECRET_PRIVATE_ALPHA"],
                    by_marker["AGENT_CLAUDE_DELTA"],
                    restricted_mem_id,
                ):
                    assert (
                        client.get(
                            f"/v1/memories/{hidden_id}/provenance", headers=bob_headers
                        ).json()
                        == []
                    )
                    assert (
                        client.get(
                            f"/v1/memories/{hidden_id}/revisions", headers=bob_headers
                        ).json()
                        == []
                    )

                assert (
                    client.put(
                        "/v1/spaces/personal:alice/profile/alice",
                        headers=bob_headers,
                        json={"static_facts": ["hijack"], "dynamic_context": []},
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        "/v1/spaces/team:eng/profile/alice",
                        headers=bob_headers,
                        json={"static_facts": ["hijack"], "dynamic_context": []},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/spaces/team:eng/acl",
                        headers=bob_headers,
                        json={"principal_id": "bob", "permission": "admin"},
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        "/v1/spaces/team:eng/acl",
                        headers=bob_headers,
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/personal/md/sync",
                        headers=bob_headers,
                        json={"space_id": "personal:alice", "subject_id": "alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/spaces/team:eng/retain",
                        headers=bob_headers,
                        json={"content": "readonly cannot retain", "visibility": "team"},
                    ).status_code
                    == 403
                )

                # --- C. Same-tenant Admin (sees team + restricted, NEVER private or personal) ---
                admin_rec = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=admin_headers,
                    json={"query": "机密条目", "top_k": 10, "include_profile": False},
                )
                assert admin_rec.status_code == 200
                assert {it["id"] for it in admin_rec.json()["items"]} == {
                    by_marker["TEAM_CONV_BETA"],
                    restricted_mem_id,
                }
                assert "SECRET_PRIVATE_ALPHA" not in admin_rec.text
                assert "AGENT_CLAUDE_DELTA" not in admin_rec.text

                admin_ls = client.get(
                    "/v1/uri/ls",
                    headers=admin_headers,
                    params={"space_id": "team:eng", "uri": "mem://team/eng/"},
                )
                assert admin_ls.status_code == 200
                assert [n["name"] for n in admin_ls.json()["nodes"]] == [
                    "conventions",
                    "incidents",
                ]

                admin_read = client.get(
                    "/v1/uri/read",
                    headers=admin_headers,
                    params={"space_id": "team:eng", "uri": "mem://team/eng/", "tier": "L2"},
                )
                assert admin_read.status_code == 200
                assert "TEAM_CONV_BETA" in admin_read.json()["content"]
                assert "RESTRICTED_INCIDENT_GAMMA" in admin_read.json()["content"]
                assert "SECRET_PRIVATE_ALPHA" not in admin_read.json()["content"]
                assert "AGENT_CLAUDE_DELTA" not in admin_read.json()["content"]

                # Admin NEVER sees Alice's personal memories or personal profile
                admin_pers_rec = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=admin_headers,
                    json={
                        "query": "PERSONAL_ALICE_SECRET",
                        "subject_id": "alice",
                        "include_profile": True,
                    },
                )
                assert admin_pers_rec.status_code == 200
                assert admin_pers_rec.json()["items"] == []
                assert admin_pers_rec.json()["profile"]["static_facts"] == []
                assert admin_pers_rec.json()["profile"]["dynamic_context"] == []

                admin_pers_prof = client.get(
                    "/v1/spaces/personal:alice/profile/alice", headers=admin_headers
                )
                assert admin_pers_prof.status_code == 200
                assert admin_pers_prof.json()["static_facts"] == []
                assert admin_pers_prof.json()["dynamic_context"] == []
                assert admin_pers_prof.json()["rendered_md"] == ""

                assert (
                    client.get(
                        "/v1/uri/ls",
                        headers=admin_headers,
                        params={"space_id": "personal:alice", "uri": "mem://"},
                    ).json()["nodes"]
                    == []
                )
                assert (
                    "(空)"
                    in client.get(
                        "/v1/uri/read",
                        headers=admin_headers,
                        params={
                            "space_id": "personal:alice",
                            "uri": "mem://personal/alice/profile/persona.md",
                        },
                    ).json()["content"]
                )
                assert (
                    client.get(
                        f"/v1/memories/{by_marker['SECRET_PRIVATE_ALPHA']}/provenance",
                        headers=admin_headers,
                    ).json()
                    == []
                )
                assert (
                    client.get(
                        f"/v1/memories/{by_marker['SECRET_PRIVATE_ALPHA']}/revisions",
                        headers=admin_headers,
                    ).json()
                    == []
                )
                assert (
                    client.post(
                        "/v1/spaces/personal:alice/retain",
                        headers=admin_headers,
                        json={"content": "admin cannot retain into personal:alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        "/v1/spaces/personal:alice/profile/alice",
                        headers=admin_headers,
                        json={"static_facts": ["hijacked"], "dynamic_context": []},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/spaces/personal:alice/acl",
                        headers=admin_headers,
                        json={"principal_id": "admin", "permission": "admin"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/v1/personal/md/sync",
                        headers=admin_headers,
                        json={"space_id": "personal:alice", "subject_id": "alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        "/v1/subjects/alice/erasure",
                        headers=admin_headers,
                        params={"space_id": "personal:alice"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        "/v1/subjects/alice/erasure",
                        headers=admin_headers,
                        params={"space_id": "alice_diary"},
                    ).status_code
                    == 403
                )

                # Same user on a DIFFERENT agent_id cannot read AGENT-visibility memory
                alice_codex_headers = {**alice_headers, "X-Agent-Id": "codex"}
                codex_rec = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=alice_codex_headers,
                    json={"query": "机密条目", "top_k": 10, "include_profile": False},
                )
                assert codex_rec.status_code == 200
                assert "AGENT_CLAUDE_DELTA" not in codex_rec.text
                assert {it["id"] for it in codex_rec.json()["items"]} == {
                    by_marker["SECRET_PRIVATE_ALPHA"],
                    by_marker["TEAM_CONV_BETA"],
                }

                # Same-tenant Admin calling global erasure (space_id=None) wipes ONLY Alice's
                # shared team:eng data, leaving personal:alice, alice_diary & persona.md intact!
                admin_global_erase = client.delete(
                    "/v1/subjects/alice/erasure", headers=admin_headers
                )
                assert admin_global_erase.status_code == 200
                erased_counts = admin_global_erase.json()["erased"]
                assert erased_counts["items"] == 3  # private + team + agent in team:eng
                assert erased_counts["md_files"] == 0

                # Shared team:eng Alice items are gone; personal:alice, alice_diary & .md remain
                assert (
                    client.post(
                        "/v1/spaces/team:eng/recall",
                        headers=alice_headers,
                        json={"query": "机密条目", "top_k": 10, "include_profile": False},
                    ).json()["items"]
                    == []
                )
                alice_pers_after = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_headers,
                    json={"query": "PERSONAL_ALICE_SECRET", "include_profile": True},
                )
                assert alice_pers_after.status_code == 200
                assert len(alice_pers_after.json()["items"]) == 1
                assert len(alice_pers_after.json()["profile"]["static_facts"]) == 1
                assert (export_dir / "personal" / "alice" / "persona.md").is_file()
                alice_diary_after = client.post(
                    "/v1/spaces/alice_diary/recall",
                    headers=alice_headers,
                    json={"query": "PERSONAL_ALICE_SECRET", "include_profile": False},
                )
                assert alice_diary_after.status_code == 200
                assert len(alice_diary_after.json()["items"]) == 1
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


def test_week2_e2e_personal_lifecycle_md_roundtrip_and_zero_residue_erasure(
    tmp_path: Path,
) -> None:
    engine, repo, export_dir = _build_engine(
        tmp_path,
        db_subpath="个人生命周期测试/memohub.db",
        export_subpath="个人生命周期测试/md_export",
        enable_local_md=True,
    )
    asyncio.run(repo.init_schema())

    alice_headers = {
        "X-Tenant-Id": "t_life",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "owner",
    }
    alice_ctx = RequestContext(
        tenant_id="t_life", user_id="alice", agent_id="claude", roles=["owner"]
    )
    t1 = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    t_mid = datetime(2026, 8, 8, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 8, 15, 9, 0, tzinfo=UTC)

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            try:
                # 1. Retain Beijing address (with Chinese PII) & preferences -> 202 + redacted
                r_bj = client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={
                        "content": (
                            "地址：北京市海淀区中关村 联系电话 13812345678\n"
                            "偏好：每天喝无糖冰美式"
                        ),
                        "occurred_at": t1.isoformat(),
                    },
                )
                assert r_bj.status_code == 202
                bj_body = r_bj.json()
                assert bj_body["pii_redacted"] is True
                assert "cn_mobile" in bj_body["matched_rules"]

                # Async boundary: zero L1 items before flush
                pre_flush = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_headers,
                    json={"query": "收货地址"},
                )
                assert pre_flush.status_code == 200
                assert pre_flush.json()["items"] == []

                assert client.portal.call(
                    engine.flush_buffer, alice_ctx, "personal:alice", "alice"
                ) == 2

                # 2. Progressive URI ls & L0/L1/L2 read
                ls_alice = client.get(
                    "/v1/uri/ls",
                    headers=alice_headers,
                    params={"space_id": "personal:alice", "uri": "mem://personal/alice/"},
                )
                assert ls_alice.status_code == 200
                assert [n["name"] for n in ls_alice.json()["nodes"]] == ["memories", "profile"]

                l0 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/",
                        "tier": "L0",
                    },
                )
                assert l0.status_code == 200
                assert "共 2 条记忆" in l0.json()["content"]
                assert bj_body["source_id"] not in l0.json()["content"]

                l1 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/",
                        "tier": "L1",
                    },
                )
                assert l1.status_code == 200
                assert "偏好 每天喝无糖冰美式" in l1.json()["content"]
                assert "13812345678" not in l1.json()["content"]
                assert bj_body["source_id"] not in l1.json()["content"]

                l2 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/",
                        "tier": "L2",
                    },
                )
                assert l2.status_code == 200
                assert "北京市海淀区中关村" in l2.json()["content"]
                assert "138****5678" in l2.json()["content"]
                assert "13812345678" not in l2.json()["content"]
                assert bj_body["source_id"] in l2.json()["content"]

                # 3. Update to Shanghai address -> flush -> bi-temporal supersede
                r_sh = client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={
                        "content": "地址：上海市浦东新区张江",
                        "occurred_at": t2.isoformat(),
                    },
                )
                assert r_sh.status_code == 202
                assert client.portal.call(
                    engine.flush_buffer, alice_ctx, "personal:alice", "alice"
                ) == 1

                # Current recall -> ONLY Shanghai (no invalidated Beijing item)
                cur_rec = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_headers,
                    json={"query": "收货地址"},
                )
                assert cur_rec.status_code == 200
                cur_items = cur_rec.json()["items"]
                addr_items_cur = [it for it in cur_items if "收货地址" in it["text"]]
                assert len(addr_items_cur) == 1
                assert "上海市浦东新区张江" in addr_items_cur[0]["text"]
                assert all("北京市海淀区中关村" not in it["text"] for it in cur_items)

                # Historical as_of replay via POST /recall, GET /uri/ls & GET /uri/read -> Beijing
                past_rec = client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_headers,
                    json={"query": "收货地址", "as_of": t_mid.isoformat()},
                )
                assert past_rec.status_code == 200
                past_items = past_rec.json()["items"]
                addr_items_past = [it for it in past_items if "收货地址" in it["text"]]
                assert len(addr_items_past) == 1
                beijing_mem_id = addr_items_past[0]["id"]
                assert "北京市海淀区中关村" in addr_items_past[0]["text"]
                assert all("上海市浦东新区张江" not in it["text"] for it in past_items)

                rev_resp = client.get(
                    f"/v1/memories/{beijing_mem_id}/revisions", headers=alice_headers
                )
                assert rev_resp.status_code == 200
                assert [r["action"] for r in rev_resp.json()] == ["created", "invalidated"]

                past_uri_ls = client.get(
                    "/v1/uri/ls",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/world/",
                        "as_of": t_mid.isoformat(),
                    },
                )
                assert past_uri_ls.status_code == 200
                assert len(past_uri_ls.json()["nodes"]) == 1
                assert past_uri_ls.json()["nodes"][0]["memory_id"] == beijing_mem_id

                past_uri_l2 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/world/",
                        "tier": "L2",
                        "as_of": t_mid.isoformat(),
                    },
                )
                assert past_uri_l2.status_code == 200
                assert "北京市海淀区中关村" in past_uri_l2.json()["content"]
                assert "上海市浦东新区张江" not in past_uri_l2.json()["content"]

                cur_uri_l2 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "personal:alice",
                        "uri": "mem://personal/alice/memories/world/",
                        "tier": "L2",
                    },
                )
                assert cur_uri_l2.status_code == 200
                assert "上海市浦东新区张江" in cur_uri_l2.json()["content"]
                assert "北京市海淀区中关村" not in cur_uri_l2.json()["content"]

                # 4. Inspect local .md files, edit persona.md, sync back & verify GET /profile
                alice_dir = export_dir / "personal" / "alice"
                persona_md = alice_dir / "persona.md"
                static_md = alice_dir / "profile" / "static.md"
                dynamic_md = alice_dir / "profile" / "dynamic.md"
                world_md = alice_dir / "memories" / "world.md"
                pref_md = alice_dir / "memories" / "preference.md"
                abstract_md = alice_dir / "memories" / ".abstract.md"
                overview_md = alice_dir / "memories" / ".overview.md"
                for path in (
                    persona_md,
                    static_md,
                    dynamic_md,
                    world_md,
                    pref_md,
                    abstract_md,
                    overview_md,
                ):
                    assert path.is_file(), f"Missing projected file: {path}"
                    assert "13812345678" not in path.read_text(encoding="utf-8")

                assert "上海市浦东新区张江" in world_md.read_text(encoding="utf-8")
                assert "北京市海淀区中关村" not in world_md.read_text(encoding="utf-8")

                edited_persona = (
                    "---\n"
                    "subject_id: alice\n"
                    "space_id: personal:alice\n"
                    "updated_at: 2026-08-16T10:00:00+00:00\n"
                    "source_of_truth: memohub_db\n"
                    "---\n\n"
                    "# User Profile (alice)\n\n"
                    "## Static Facts\n"
                    "- 当前地址：上海市浦东新区张江\n"
                    "- 主力语言：Python 3.12 + uv\n\n"
                    "## Dynamic Context\n"
                    "- 近期偏好：每天喝无糖冰美式\n"
                    "- 当前冲刺：Week 2 端到端验收\n"
                )
                persona_md.write_text(edited_persona, encoding="utf-8")

                sync_resp = client.post(
                    "/v1/personal/md/sync",
                    headers=alice_headers,
                    json={"space_id": "personal:alice", "subject_id": "alice"},
                )
                assert sync_resp.status_code == 200, sync_resp.text

                prof_resp = client.get(
                    "/v1/spaces/personal:alice/profile/alice", headers=alice_headers
                )
                assert prof_resp.status_code == 200
                prof_body = prof_resp.json()
                assert prof_body["static_facts"] == [
                    "当前地址：上海市浦东新区张江",
                    "主力语言：Python 3.12 + uv",
                ]
                assert prof_body["dynamic_context"] == [
                    "近期偏好：每天喝无糖冰美式",
                    "当前冲刺：Week 2 端到端验收",
                ]
                assert "主力语言：Python 3.12 + uv" in static_md.read_text(encoding="utf-8")
                assert "Week 2 端到端验收" in dynamic_md.read_text(encoding="utf-8")

                # 5. Complete subject erasure -> 0 hits (current + as_of), 0 URI, empty profile,
                #    0 rows across all 7 SQLite tables, and 0 local .md files on disk
                erase_resp = client.delete(
                    "/v1/subjects/alice/erasure", headers=alice_headers
                )
                assert erase_resp.status_code == 200, erase_resp.text
                erased = erase_resp.json()["erased"]
                assert erased["items"] == 3
                assert erased["sources"] >= 3
                assert erased["profiles"] == 1
                assert erased["md_files"] >= 7

                # Current & historical as_of recall == 0
                for as_of_val in (None, t_mid.isoformat(), (t2 + timedelta(days=1)).isoformat()):
                    payload = {"query": "收货地址 冰美式", "include_profile": True}
                    if as_of_val is not None:
                        payload["as_of"] = as_of_val
                    post_erase_rec = client.post(
                        "/v1/spaces/personal:alice/recall",
                        headers=alice_headers,
                        json=payload,
                    )
                    assert post_erase_rec.status_code == 200
                    assert post_erase_rec.json()["items"] == []
                    assert post_erase_rec.json()["profile"]["static_facts"] == []
                    assert post_erase_rec.json()["profile"]["dynamic_context"] == []

                    post_erase_ls = client.get(
                        "/v1/uri/ls",
                        headers=alice_headers,
                        params={
                            "space_id": "personal:alice",
                            "uri": "mem://",
                            **({"as_of": as_of_val} if as_of_val is not None else {}),
                        },
                    )
                    assert post_erase_ls.status_code == 200
                    assert post_erase_ls.json()["nodes"] == []

                post_erase_prof = client.get(
                    "/v1/spaces/personal:alice/profile/alice", headers=alice_headers
                )
                assert post_erase_prof.status_code == 200
                assert post_erase_prof.json()["static_facts"] == []
                assert post_erase_prof.json()["dynamic_context"] == []
                assert post_erase_prof.json()["rendered_md"] == ""

                post_erase_read = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={"space_id": "personal:alice", "uri": "mem://", "tier": "L2"},
                )
                assert post_erase_read.status_code == 200
                assert "(空)" in post_erase_read.json()["content"]

                # 0 local .md files on disk
                assert not alice_dir.exists()
                assert list(export_dir.rglob("*.md")) == []

                # 0 rows across all 7 SQLite tables + memory_vec + memory_fts
                assert repo._conn is not None
                for table in (
                    "memory_items",
                    "memory_sources",
                    "user_profiles",
                    "memory_provenance",
                    "memory_revisions",
                    "memory_vec",
                    "memory_fts",
                ):
                    cnt = repo._conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ?",
                        ("t_life",),
                    ).fetchone()[0]
                    assert cnt == 0, f"Residual rows in {table}: {cnt}"
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


def test_week2_e2e_read_latency_gates_profile_50ms_and_recall_500ms(tmp_path: Path) -> None:
    engine, repo, _ = _build_engine(
        tmp_path,
        db_subpath="中文性能测试/memohub.db",
        export_subpath="中文性能测试/md_export",
        enable_local_md=False,
        recall_timeout_ms=500,
    )
    alice_ctx = RequestContext(
        tenant_id="local", user_id="alice", agent_id="claude", roles=["owner"]
    )

    async def seed_50_bilingual_corpus() -> None:
        await repo.init_schema()
        await repo.ensure_space(
            alice_ctx,
            SpaceRecord(
                id="personal:alice",
                tenant_id="local",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await engine.update_profile(
            alice_ctx,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(
                static_facts=[f"静态档案属性 {i}：常驻上海使用 Python 与 uv" for i in range(12)],
                dynamic_context=[f"动态上下文 {i}：执行 MemoHub Week 2 性能门禁" for i in range(8)],
                merge=False,
            ),
        )
        fact_types = [
            FactType.PREFERENCE,
            FactType.WORLD,
            FactType.EXPERIENCE,
            FactType.PROCEDURE,
        ]
        for i in range(50):
            if i % 2 == 0:
                text = (
                    f"中文双语语料 {i}：SQLite WAL 与 jieba 中文分词支持本地快速混合检索和预算组装"
                )
            else:
                text = (
                    f"English corpus item {i}: sqlite-vec cosine search and RRF fusion keep "
                    "local recall fast within token budget"
                )
            item = MemoryItem(
                id=f"mem_perf_{i:02d}",
                tenant_id="local",
                space_id="personal:alice",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path=f"mem://personal/alice/memories/perf/{i:02d}.md",
                fact_type=fact_types[i % len(fact_types)],
                text=text,
                summary_l0=f"语料摘要 {i}",
                content_hash=f"h_perf_{i:02d}",
                confidence=0.65 + 0.08 * (i % 4),
            )
            await repo.upsert_memory(alice_ctx, item, deterministic_embed(text, 16))

    asyncio.run(seed_50_bilingual_corpus())

    alice_headers = {
        "X-Tenant-Id": "local",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "owner",
    }

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            try:
                # Warm up profile and recall paths (loads jieba dict / caches)
                assert (
                    client.get(
                        "/v1/spaces/personal:alice/profile/alice", headers=alice_headers
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        "/v1/spaces/personal:alice/recall",
                        headers=alice_headers,
                        json={"query": "SQLite 中文分词", "budget_tokens": 1024, "top_k": 10},
                    ).status_code
                    == 200
                )

                # 40 consecutive get_profile calls -> P95 < 50.0ms
                profile_latencies_ms: list[float] = []
                for _ in range(40):
                    t0 = time.perf_counter()
                    resp = client.get(
                        "/v1/spaces/personal:alice/profile/alice", headers=alice_headers
                    )
                    profile_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert resp.status_code == 200
                    assert len(resp.json()["static_facts"]) == 12

                profile_latencies_ms.sort()
                p95_profile_idx = max(0, math.ceil(0.95 * len(profile_latencies_ms)) - 1)
                p95_profile_ms = profile_latencies_ms[p95_profile_idx]
                logger.info(
                    "E2E get_profile latencies (n=%d): p50=%.2fms p95=%.2fms max=%.2fms",
                    len(profile_latencies_ms),
                    profile_latencies_ms[len(profile_latencies_ms) // 2],
                    p95_profile_ms,
                    profile_latencies_ms[-1],
                )
                assert p95_profile_ms < 50.0, (
                    f"E2E get_profile P95={p95_profile_ms:.2f}ms exceeded 50.0ms"
                )

                # 30 consecutive budgeted recall(budget_tokens=1024) calls -> P95 < 500.0ms
                queries = [
                    {"query": "SQLite 中文分词 混合检索", "budget_tokens": 1024, "top_k": 10},
                    {
                        "query": "sqlite-vec cosine RRF fusion",
                        "budget_tokens": 1024,
                        "top_k": 10,
                        "filters": {"fact_types": ["world", "experience"]},
                    },
                    {
                        "query": "预算组装 fast recall",
                        "budget_tokens": 1024,
                        "top_k": 10,
                        "filters": {"min_confidence": 0.7},
                    },
                ]
                recall_latencies_ms: list[float] = []
                for i in range(30):
                    t0 = time.perf_counter()
                    resp = client.post(
                        "/v1/spaces/personal:alice/recall",
                        headers=alice_headers,
                        json=queries[i % len(queries)],
                    )
                    recall_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert resp.status_code == 200
                    body = resp.json()
                    assert body["degraded"] is False
                    assert body["used_tokens_estimate"] <= 1024
                    assert body["latency_ms"] > 0.0
                    assert len(body["items"]) >= 1

                recall_latencies_ms.sort()
                p95_recall_idx = max(0, math.ceil(0.95 * len(recall_latencies_ms)) - 1)
                p95_recall_ms = recall_latencies_ms[p95_recall_idx]
                logger.info(
                    "E2E recall(budget=1024) latencies (n=%d): p50=%.2fms p95=%.2fms max=%.2fms",
                    len(recall_latencies_ms),
                    recall_latencies_ms[len(recall_latencies_ms) // 2],
                    p95_recall_ms,
                    recall_latencies_ms[-1],
                )
                assert p95_recall_ms < 500.0, (
                    f"E2E recall P95={p95_recall_ms:.2f}ms exceeded 500.0ms"
                )

                assert app_module._engine is None
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())
