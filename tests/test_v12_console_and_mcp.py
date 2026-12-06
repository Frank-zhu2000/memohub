"""Tests for v1.2-M3 MCP tools #14/#15 and /console multimodal + connector panels."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from memohub.api.app import app as memohub_app
from memohub.api.app import get_engine, get_request_context
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.multimodal_parsers import ParserRegistry
from memohub.core.uri_projector import UriProjector
from memohub.mcp_server.server import (
    McpServerConfig,
    build_streamable_http_app,
    create_mcp_server,
)
from memohub.models import (
    AclEntry,
    AclPermission,
    RequestContext,
    ScopedApiKeyCreateRequest,
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter
from tests.test_mcp_server import _open_mcp_client, _parse_tool_payload
from tests.test_week2_acceptance import _header_request_context

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "src" / "memohub" / "console" / "static"
OPENAPI_PATH = REPO_ROOT / "docs" / "openapi.json"

EXPECTED_15_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "memory_profile",
        "memory_recall",
        "memory_retain",
        "memory_browse",
        "memory_forget",
        "memory_slot_get",
        "memory_slot_set",
        "memory_review_list",
        "memory_review_decide",
        "memory_reflect",
        "memory_erasure_certificate",
        "memory_grep",
        "memory_compact_context",
        "memory_read_attachment",
        "memory_connector_status",
    }
)

EXPECTED_V12_CONSOLE_ROUTES: frozenset[str] = frozenset(
    {
        "/v1/spaces/{space_id}/attachments",
        "/v1/attachments/{attachment_id}",
        "/v1/attachments/{attachment_id}/content",
        "/v1/attachments/{attachment_id}:reparse",
        "/v1/spaces/{space_id}/connectors",
        "/v1/connectors/{connector_id}",
        "/v1/connectors/{connector_id}/cursors",
        "/v1/connectors/{connector_id}:tombstone",
    }
)

_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _vlm_mock_transport(
    vlm_text: str = (
        "Architecture diagram showing MemoHub v1.2 multimodal pipeline. "
        "Secret redaction probe: sk-1234567890abcdef1234567890abcdef"
    ),
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": vlm_text}}],
                    "usage": {
                        "prompt_tokens": 64,
                        "completion_tokens": 32,
                        "total_tokens": 96,
                    },
                },
            )
        return httpx.Response(404, json={"detail": f"Unhandled mock path: {request.url.path}"})

    return httpx.MockTransport(_handler)


async def _make_engine(
    tmp_path: Path,
    *,
    vlm_text: str = (
        "Architecture diagram showing MemoHub v1.2 multimodal pipeline. "
        "Secret redaction probe: sk-1234567890abcdef1234567890abcdef"
    ),
) -> tuple[MemoHubEngine, SqliteRepository]:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "v12_console_mcp.db"),
        md_export_dir=str(tmp_path / "md_view"),
        attachment_dir=str(tmp_path / "attachments"),
        enable_md_projection=False,
        embedding_dim=16,
        vlm_base_url="https://vlm.example.test/v1",
        vlm_api_key="test-vlm-key",
        vlm_model="qwen-vl-max-latest",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(cfg.md_export_dir, enable_local_md=False),
        parser_registry=ParserRegistry(cfg=cfg, transport=_vlm_mock_transport(vlm_text=vlm_text)),
    )
    return engine, repo


# =============================================================================
# Part 1: MCP Tools #14 & #15 Tests
# =============================================================================


@pytest.mark.asyncio
async def test_mcp_registers_all_15_tools_and_mock_forwarding_edge_cases() -> None:
    """MCP server exposes 15 tools, validates tier, redacts secrets, and handles items/cursors."""
    captured: list[tuple[str, str, dict[str, str], str]] = []
    secret_key = "mcp_secret_token_never_echo_99999"

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                request.headers.get("authorization", ""),
            )
        )
        if request.url.path == "/v1/attachments/att_leak":
            return httpx.Response(500, json={"detail": f"Upstream failed with {secret_key}"})
        if request.url.path == "/v1/connectors/conn_items":
            return httpx.Response(
                200,
                json={
                    "id": "conn_items",
                    "name": "gh-main",
                    "kind": "github",
                    "status": "active",
                    "credential_ref": "env:GITHUB_TOKEN",
                    "cursor_count": 2,
                },
            )
        if request.url.path == "/v1/connectors/conn_items/cursors":
            return httpx.Response(
                200,
                json={
                    "connector_id": "conn_items",
                    "items": [
                        {"external_id": "github:issue:1", "status": "active"},
                        {"external_id": "github:issue:2", "status": "active"},
                    ],
                },
            )
        if request.url.path == "/v1/spaces/team:eng/connectors":
            return httpx.Response(
                200,
                json={
                    "space_id": "team:eng",
                    "connectors": [
                        {"id": "c1", "kind": "github", "status": "active"},
                        {"id": "c2", "kind": "github", "status": "paused"},
                    ],
                    "total": 2,
                },
            )
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_handler)
    cfg = McpServerConfig(
        base_url="http://memohub.test",
        api_key=secret_key,
        tenant_id="t1",
        default_space="team:eng",
        default_user="alice",
        agent_id="claude",
    )
    mcp_srv = create_mcp_server(
        cfg,
        client_factory=lambda t: httpx.AsyncClient(transport=transport, timeout=t),
    )

    async with _open_mcp_client(mcp_srv) as session:
        listed = await session.list_tools()
        names = {t.name for t in listed.tools}
        assert len(names) == 15
        assert names == EXPECTED_15_MCP_TOOLS

        # Invalid tier fails fast with MemoHubToolError without calling backend
        calls_before = len(captured)
        for bad_tier_val in ("L9", ""):
            bad_tier = await session.call_tool(
                "memory_read_attachment",
                {"attachment_id": "att_1", "tier": bad_tier_val, "include_uri_view": True},
            )
            assert bad_tier.is_error is True
            err_text = bad_tier.content[0].text
            assert "L0, L1, L2" in err_text
        assert len(captured) == calls_before

        # Error messages redact configured Bearer secret
        leak_res = await session.call_tool(
            "memory_read_attachment",
            {"attachment_id": "att_leak"},
        )
        assert leak_res.is_error is True
        assert secret_key not in leak_res.content[0].text
        assert "[REDACTED]" in leak_res.content[0].text

        # memory_connector_status supports mock 'items' payload and include_cursors=False
        conn_with_cursors = _parse_tool_payload(
            await session.call_tool(
                "memory_connector_status",
                {"connector_id": "conn_items", "include_cursors": True, "cursor_status": "active"},
            )
        )
        assert conn_with_cursors["connector"]["id"] == "conn_items"
        assert conn_with_cursors["cursor_count"] == 2
        assert len(conn_with_cursors["cursors"]) == 2
        assert captured[-1][1] == "/v1/connectors/conn_items/cursors"
        assert captured[-1][2]["status"] == "active"

        calls_before_no_cur = len(captured)
        conn_no_cursors = _parse_tool_payload(
            await session.call_tool(
                "memory_connector_status",
                {"connector_id": "conn_items", "include_cursors": False},
            )
        )
        assert conn_no_cursors == {
            "connector": {
                "id": "conn_items",
                "name": "gh-main",
                "kind": "github",
                "status": "active",
                "credential_ref": "env:GITHUB_TOKEN",
                "cursor_count": 2,
            }
        }
        assert len(captured) == calls_before_no_cur + 1

        # status filter in list mode forwards query param and narrows returned connectors
        paused_only = _parse_tool_payload(
            await session.call_tool(
                "memory_connector_status",
                {"kind": "github", "status": "paused", "limit": 25},
            )
        )
        assert captured[-1][1] == "/v1/spaces/team:eng/connectors"
        assert captured[-1][2] == {"limit": "200", "kind": "github", "status": "paused"}
        assert paused_only["total"] == 1
        assert [c["id"] for c in paused_only["connectors"]] == ["c2"]


@pytest.mark.asyncio
async def test_mcp_tools_14_and_15_live_engine_acl_uri_views_and_zero_secrets(
    tmp_path: Path,
) -> None:
    """Exercise memory_read_attachment & memory_connector_status against live ASGI FastAPI app."""
    engine, repo = await _make_engine(tmp_path)
    alice_ctx = RequestContext(
        tenant_id="t_v12", user_id="alice", agent_id="claude", roles=["owner", "admin"]
    )
    space_id = "team:multimodal"
    await repo.ensure_space(
        alice_ctx,
        SpaceRecord(
            id=space_id,
            tenant_id="t_v12",
            kind=SpaceKind.TEAM,
            owner_id="alice",
            default_visibility=Visibility.TEAM,
        ),
    )
    await repo.grant_acl(
        alice_ctx,
        AclEntry(
            id="acl_bob_read",
            tenant_id="t_v12",
            space_id=space_id,
            resource_uri_prefix="mem://",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )

    prev_engine = memohub_app.dependency_overrides.get(get_engine)
    prev_ctx = memohub_app.dependency_overrides.get(get_request_context)
    memohub_app.dependency_overrides[get_engine] = lambda: engine
    memohub_app.dependency_overrides[get_request_context] = _header_request_context
    try:
        alice_hdr = {
            "X-Tenant-Id": "t_v12",
            "X-User-Id": "alice",
            "X-Agent-Id": "claude",
            "X-Roles": "owner,admin",
        }
        async with AsyncClient(
            transport=ASGITransport(app=memohub_app), base_url="http://memohub-core"
        ) as core:
            # 1. Upload one TEAM PNG attachment and one PRIVATE Markdown attachment
            up_team = await core.post(
                f"/v1/spaces/{space_id}/attachments",
                headers=alice_hdr,
                files={"file": ("arch.png", _VALID_PNG, "image/png")},
                data={"visibility": "team", "parse_mode": "sync", "tags": "arch"},
            )
            assert up_team.status_code == 200, up_team.text
            team_att = up_team.json()["attachment"]

            up_priv = await core.post(
                f"/v1/spaces/{space_id}/attachments",
                headers=alice_hdr,
                files={
                    "file": (
                        "secret_notes.md",
                        b"# Private\nALICE_PRIVATE_ONLY\n",
                        "text/markdown",
                    )
                },
                data={"visibility": "private", "ingest_mode": "rag_only", "parse_mode": "sync"},
            )
            assert up_priv.status_code == 200, up_priv.text
            priv_att = up_priv.json()["attachment"]

            # 2. Register one TEAM GitHub connector and one PRIVATE Feishu connector + cursors
            c_team_resp = await core.post(
                f"/v1/spaces/{space_id}/connectors",
                headers=alice_hdr,
                json={
                    "kind": "github",
                    "name": "acme-repo",
                    "visibility": "team",
                    "credential_ref": "env:GITHUB_TOKEN",
                    "config": {"owner": "acme", "repo_name": "core"},
                },
            )
            assert c_team_resp.status_code == 200, c_team_resp.text
            c_team = c_team_resp.json()

            c_priv_resp = await core.post(
                f"/v1/spaces/{space_id}/connectors",
                headers=alice_hdr,
                json={
                    "kind": "feishu",
                    "name": "alice-private-wiki",
                    "visibility": "private",
                    "credential_ref": "env:FEISHU_APP_SECRET",
                    "config": {"wiki_space_id": "wiki_1", "app_id_ref": "env:FEISHU_APP_ID"},
                },
            )
            assert c_priv_resp.status_code == 200, c_priv_resp.text
            c_priv = c_priv_resp.json()

            # Retain a TEAM rag_only doc to attach as a valid cursor target
            r_doc = await core.post(
                f"/v1/spaces/{space_id}/retain",
                headers=alice_hdr,
                json={
                    "content": "# Issue 42\nFix cache stampede on sync.",
                    "visibility": "team",
                    "task_type": "rag_only",
                    "uri_hint": "team/github/issue-42.md",
                },
            )
            assert r_doc.status_code == 202, r_doc.text
            doc_res_id = r_doc.json()["resource_id"]

            cur_up = await core.put(
                f"/v1/connectors/{c_team['id']}/cursors",
                headers=alice_hdr,
                json={
                    "external_id": "github:issue:42",
                    "content_sha256": "a" * 64,
                    "resource_id": doc_res_id,
                    "uri_path": "mem://team/github/issue-42.md",
                },
            )
            assert cur_up.status_code == 200, cur_up.text

        def _core_factory(timeout_s: float) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=ASGITransport(app=memohub_app),
                base_url="http://memohub-core",
                timeout=timeout_s,
            )

        # Alice MCP session (owner)
        alice_mcp = create_mcp_server(
            McpServerConfig(
                base_url="http://memohub-core",
                tenant_id="t_v12",
                default_space=space_id,
                default_user="alice",
                agent_id="claude",
            ),
            client_factory=_core_factory,
        )
        # Bob MCP session (team READ member)
        bob_mcp = create_mcp_server(
            McpServerConfig(
                base_url="http://memohub-core",
                tenant_id="t_v12",
                default_space=space_id,
                default_user="bob",
                agent_id="codex",
            ),
            client_factory=_core_factory,
        )

        async with _open_mcp_client(alice_mcp) as alice_sess:
            # List attachments with modality & parse_status filters
            att_list_all = _parse_tool_payload(
                await alice_sess.call_tool("memory_read_attachment", {})
            )
            assert att_list_all["total"] == 2

            att_list_img = _parse_tool_payload(
                await alice_sess.call_tool(
                    "memory_read_attachment",
                    {"modality": "image", "parse_status": "done", "limit": 10},
                )
            )
            assert [a["id"] for a in att_list_img["attachments"]] == [team_att["id"]]

            # Single attachment WITHOUT uri_view
            att_plain = _parse_tool_payload(
                await alice_sess.call_tool(
                    "memory_read_attachment",
                    {"attachment_id": team_att["id"], "include_uri_view": False},
                )
            )
            assert att_plain["id"] == team_att["id"]
            assert "uri_view" not in att_plain
            assert att_plain["pii_redacted"] is True
            assert "sk-1234567890abcdef" not in att_plain["extracted_text"]

            # Single attachment WITH include_uri_view across L0, L1, L2
            for tier_name, expected_needle in (
                ("L0", "arch.png"),
                ("L1", "pii_redacted=True"),
                ("L2", "MemoHub v1.2 multimodal pipeline"),
            ):
                att_with_view = _parse_tool_payload(
                    await alice_sess.call_tool(
                        "memory_read_attachment",
                        {
                            "attachment_id": team_att["id"],
                            "include_uri_view": True,
                            "tier": tier_name,
                        },
                    )
                )
                assert att_with_view["uri_view"]["tier"] == tier_name
                assert expected_needle in att_with_view["uri_view"]["content"]
                assert "sk-1234567890abcdef" not in att_with_view["uri_view"]["content"]

            # Connector status list & detail with cursors (zero plaintext secrets)
            conn_list = _parse_tool_payload(
                await alice_sess.call_tool("memory_connector_status", {})
            )
            assert conn_list["total"] == 2
            conn_gh = _parse_tool_payload(
                await alice_sess.call_tool("memory_connector_status", {"kind": "github"})
            )
            assert [c["id"] for c in conn_gh["connectors"]] == [c_team["id"]]

            conn_detail = _parse_tool_payload(
                await alice_sess.call_tool(
                    "memory_connector_status",
                    {
                        "connector_id": c_team["id"],
                        "include_cursors": True,
                        "cursor_status": "active",
                    },
                )
            )
            assert conn_detail["connector"]["credential_ref"] == "env:GITHUB_TOKEN"
            assert conn_detail["cursor_count"] == 1
            assert conn_detail["cursors"][0]["external_id"] == "github:issue:42"
            assert conn_detail["cursors"][0]["resource_id"] == doc_res_id

        # Bob ACL isolation checks: zero access to Alice's PRIVATE attachment or PRIVATE connector
        async with _open_mcp_client(bob_mcp) as bob_sess:
            bob_atts = _parse_tool_payload(
                await bob_sess.call_tool("memory_read_attachment", {"attachment_id": "   "})
            )
            assert [a["id"] for a in bob_atts["attachments"]] == [team_att["id"]]

            bob_priv_att = await bob_sess.call_tool(
                "memory_read_attachment", {"attachment_id": priv_att["id"]}
            )
            assert bob_priv_att.is_error is True
            assert "404" in bob_priv_att.content[0].text

            bob_team_att = _parse_tool_payload(
                await bob_sess.call_tool(
                    "memory_read_attachment",
                    {"attachment_id": team_att["id"], "include_uri_view": True, "tier": "L1"},
                )
            )
            assert bob_team_att["id"] == team_att["id"]
            assert "uri_view" in bob_team_att

            bob_conns = _parse_tool_payload(
                await bob_sess.call_tool("memory_connector_status", {"connector_id": "  "})
            )
            assert [c["id"] for c in bob_conns["connectors"]] == [c_team["id"]]

            bob_priv_conn = await bob_sess.call_tool(
                "memory_connector_status", {"connector_id": c_priv["id"]}
            )
            assert bob_priv_conn.is_error is True
            assert "404" in bob_priv_conn.content[0].text
    finally:
        if prev_engine is None:
            memohub_app.dependency_overrides.pop(get_engine, None)
        else:
            memohub_app.dependency_overrides[get_engine] = prev_engine
        if prev_ctx is None:
            memohub_app.dependency_overrides.pop(get_request_context, None)
        else:
            memohub_app.dependency_overrides[get_request_context] = prev_ctx
        await engine.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_mcp_space_mount_and_scoped_key_for_tools_14_and_15(tmp_path: Path) -> None:
    """/mcp/{space_id} + mh_sk_ binds space for tools #14/#15 and blocks cross-space access."""
    engine, repo = await _make_engine(tmp_path)
    owner_ctx = RequestContext(
        tenant_id="t_scope", user_id="alice", agent_id="mcp-client", roles=["owner", "admin"]
    )
    space_alpha = "team:alpha"
    space_beta = "team:beta"
    for sp in (space_alpha, space_beta):
        await repo.ensure_space(
            owner_ctx,
            SpaceRecord(
                id=sp,
                tenant_id="t_scope",
                kind=SpaceKind.TEAM,
                owner_id="alice",
                default_visibility=Visibility.TEAM,
            ),
        )

    att_alpha = await engine.ingest_attachment(
        owner_ctx,
        space_alpha,
        filename="alpha.md",
        content=b"# Alpha Spec\nAlpha scoped attachment text.\n",
        declared_media_type="text/markdown",
        visibility=Visibility.TEAM,
        ingest_mode="rag_only",
        parse_mode="sync",
    )
    att_beta = await engine.ingest_attachment(
        owner_ctx,
        space_beta,
        filename="beta.md",
        content=b"# Beta Spec\nBeta forbidden attachment text.\n",
        declared_media_type="text/markdown",
        visibility=Visibility.TEAM,
        ingest_mode="rag_only",
        parse_mode="sync",
    )
    from memohub.models import ConnectorCreateRequest, ConnectorKind

    conn_alpha = await engine.create_connector(
        owner_ctx,
        space_alpha,
        ConnectorCreateRequest(
            kind=ConnectorKind.GITHUB,
            name="alpha-gh",
            visibility=Visibility.TEAM,
            credential_ref="env:GITHUB_TOKEN",
        ),
    )
    conn_beta = await engine.create_connector(
        owner_ctx,
        space_beta,
        ConnectorCreateRequest(
            kind=ConnectorKind.GITHUB,
            name="beta-gh",
            visibility=Visibility.TEAM,
            credential_ref="env:GITHUB_TOKEN",
        ),
    )
    scoped_alpha = await engine.create_scoped_api_key(
        owner_ctx,
        space_alpha,
        ScopedApiKeyCreateRequest(name="mcp-alpha-v12", permissions=["read"]),
    )

    prev_engine = memohub_app.dependency_overrides.get(get_engine)
    prev_ctx = memohub_app.dependency_overrides.get(get_request_context)
    memohub_app.dependency_overrides[get_engine] = lambda: engine
    memohub_app.dependency_overrides.pop(get_request_context, None)
    try:
        def _core_client_factory(timeout_s: float) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=ASGITransport(app=memohub_app),
                base_url="http://memohub-core",
                timeout=timeout_s,
            )

        mcp_app = build_streamable_http_app(
            McpServerConfig(
                base_url="http://memohub-core",
                api_key="global-secret-key",
                tenant_id="t_scope",
                default_space="personal:alice",
                default_user="alice",
                agent_id="mcp-client",
                transport="streamable-http",
                path="/mcp",
            ),
            client_factory=_core_client_factory,
        )

        async with mcp_app.router.lifespan_context(mcp_app):
            async with AsyncClient(
                transport=ASGITransport(app=mcp_app), base_url="http://127.0.0.1:8766"
            ) as client:
                hdrs = {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {scoped_alpha.api_key}",
                }

                # Wrong space mount -> 403
                r_beta_mount = await client.post(
                    "/mcp/team%3Abeta",
                    headers=hdrs,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                )
                assert r_beta_mount.status_code == 403

                # Authorized /mcp/team%3Aalpha -> 15 tools
                r_list = await client.post(
                    "/mcp/team%3Aalpha",
                    headers=hdrs,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                assert r_list.status_code == 200, r_list.text
                listed_names = {t["name"] for t in r_list.json()["result"]["tools"]}
                assert listed_names == EXPECTED_15_MCP_TOOLS

                # List attachments without explicit space_id -> bound to team:alpha
                r_atts = await client.post(
                    "/mcp/team%3Aalpha",
                    headers=hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "memory_read_attachment", "arguments": {}},
                    },
                )
                assert r_atts.status_code == 200
                att_payload = json.loads(r_atts.json()["result"]["content"][0]["text"])
                assert att_payload["space_id"] == space_alpha
                assert [a["id"] for a in att_payload["attachments"]] == [att_alpha.attachment.id]

                # Direct cross-space attachment read with alpha mh_sk_ -> error (404)
                r_att_beta = await client.post(
                    "/mcp/team%3Aalpha",
                    headers=hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_read_attachment",
                            "arguments": {"attachment_id": att_beta.attachment.id},
                        },
                    },
                )
                assert r_att_beta.status_code == 200
                assert r_att_beta.json()["result"]["isError"] is True
                assert scoped_alpha.api_key not in r_att_beta.text

                # List connectors without explicit space_id -> bound to team:alpha
                r_conns = await client.post(
                    "/mcp/team%3Aalpha",
                    headers=hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "memory_connector_status", "arguments": {}},
                    },
                )
                assert r_conns.status_code == 200
                conn_payload = json.loads(r_conns.json()["result"]["content"][0]["text"])
                assert conn_payload["space_id"] == space_alpha
                assert [c["id"] for c in conn_payload["connectors"]] == [conn_alpha.id]

                # Direct cross-space connector read with alpha mh_sk_ -> error (404)
                r_conn_beta = await client.post(
                    "/mcp/team%3Aalpha",
                    headers=hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_connector_status",
                            "arguments": {"connector_id": conn_beta.id},
                        },
                    },
                )
                assert r_conn_beta.status_code == 200
                assert r_conn_beta.json()["result"]["isError"] is True
                assert scoped_alpha.api_key not in r_conn_beta.text
    finally:
        if prev_engine is None:
            memohub_app.dependency_overrides.pop(get_engine, None)
        else:
            memohub_app.dependency_overrides[get_engine] = prev_engine
        if prev_ctx is None:
            memohub_app.dependency_overrides.pop(get_request_context, None)
        else:
            memohub_app.dependency_overrides[get_request_context] = prev_ctx
        await engine.aclose()
        await repo.close()


# =============================================================================
# Part 2: Zero-Build /console Panels 7 & 8 Contract, Security & ASGI E2E Tests
# =============================================================================


def test_console_v12_panels_dom_ids_openapi_and_safe_raster_preview_guard() -> None:
    """Verify panel-attachments & panel-connectors DOM IDs, OpenAPI routes, CSP, and SVG guard."""
    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css_text = (STATIC_DIR / "console.css").read_text(encoding="utf-8")
    js_text = (STATIC_DIR / "console.js").read_text(encoding="utf-8")
    openapi_paths = set(json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))["paths"].keys())

    # 1. Sidebar group & both new panels present
    assert "多模态与同步" in html_text
    assert 'data-tab="attachments"' in html_text
    assert 'aria-controls="panel-attachments"' in html_text
    assert 'data-tab="connectors"' in html_text
    assert 'aria-controls="panel-connectors"' in html_text
    assert 'id="panel-attachments"' in html_text
    assert 'data-panel="attachments"' in html_text
    assert 'id="panel-connectors"' in html_text
    assert 'data-panel="connectors"' in html_text

    # 2. Exact OpenAPI alignment for all /v1/* strings including all new v1.2 endpoints
    referenced_v1 = set(re.findall(r'"(/v1/[^"]+)"', js_text))
    assert not (referenced_v1 - openapi_paths)
    assert EXPECTED_V12_CONSOLE_ROUTES.issubset(referenced_v1)

    # 3. Exact DOM ID alignment for every byId("...") in console.js
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
    js_ids = set(re.findall(r'\bbyId\("([^"]+)"\)', js_text))
    assert not (js_ids - html_ids)
    for required_id in (
        "att-file",
        "att-visibility",
        "att-ingest-mode",
        "att-parse-mode",
        "att-uri-hint",
        "att-tags",
        "btn-att-upload",
        "att-filter-modality",
        "att-filter-status",
        "btn-att-load",
        "att-table-body",
        "att-preview-meta",
        "att-image-wrap",
        "att-image-preview",
        "att-text-preview",
        "btn-att-reparse",
        "btn-att-delete",
        "conn-filter-kind",
        "btn-conn-load",
        "conn-table-body",
        "cursor-filter-status",
        "btn-cursors-load",
        "tombstone-external-id",
        "tombstone-reason",
        "btn-tombstone-run",
        "btn-conn-delete-selected",
        "cursors-table-body",
    ):
        assert required_id in html_ids
        assert required_id in js_ids

    # 4. Zero external URLs, zero XSS sinks, zero localStorage, zero inline handlers
    for asset_name, text in (
        ("index.html", html_text),
        ("console.css", css_text),
        ("console.js", js_text),
    ):
        assert not re.search(r"https?://", text, flags=re.IGNORECASE), asset_name
    assert not re.search(r"\son[a-z]+\s*=", html_text, flags=re.IGNORECASE)
    for forbidden in (
        r"\.innerHTML\b",
        r"\.outerHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\blocalStorage\b",
    ):
        assert not re.search(forbidden, js_text), forbidden

    # 5. Safe raster-only image preview guard (PNG/JPEG/WEBP only, FileReader data: URL, no SVG)
    assert "SAFE_RASTER_IMAGE_MIMES" in js_text
    assert '"image/png"' in js_text
    assert '"image/jpeg"' in js_text
    assert '"image/webp"' in js_text
    assert "image/svg+xml" not in js_text
    assert "new FileReader()" in js_text
    assert "readAsDataURL" in js_text
    assert "new FormData()" in js_text


@pytest.mark.asyncio
async def test_console_v12_multimodal_and_connector_live_asgi_e2e(tmp_path: Path) -> None:
    """Live ASGI E2E smoke exercising /console CSP + all Panel 7 & Panel 8 /v1/* lifecycles."""
    engine, repo = await _make_engine(tmp_path)
    prev_engine = memohub_app.dependency_overrides.get(get_engine)
    prev_ctx = memohub_app.dependency_overrides.get(get_request_context)
    memohub_app.dependency_overrides[get_engine] = lambda: engine
    memohub_app.dependency_overrides.pop(get_request_context, None)
    try:
        headers = {
            "X-Tenant-Id": "local",
            "X-User-Id": "owner",
            "X-Agent-Id": "web-console",
            "X-Roles": "admin,owner",
        }
        space_id = "personal:owner"
        async with AsyncClient(
            transport=ASGITransport(app=memohub_app), base_url="http://test"
        ) as client:
            # 1. /console HTML + CSP remains strict (`img-src 'self' data:`) & serves new panels
            page = await client.get("/console")
            assert page.status_code == 200
            assert "img-src 'self' data:" in page.headers["content-security-policy"]
            assert 'id="panel-attachments"' in page.text
            assert 'id="panel-connectors"' in page.text

            embed_page = await client.get("/console?embed=1&theme=dark")
            assert embed_page.status_code == 200
            assert "img-src 'self' data:" in embed_page.headers["content-security-policy"]
            assert "frame-ancestors 'self'" in embed_page.headers["content-security-policy"]

            # 2. Panel 7 lifecycle: upload -> list -> inspect -> content -> reparse -> delete
            svg_rejected = await client.post(
                f"/v1/spaces/{space_id}/attachments",
                headers=headers,
                files={
                    "file": (
                        "xss.svg",
                        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
                        "image/svg+xml",
                    )
                },
                data={"visibility": "private", "parse_mode": "sync"},
            )
            assert svg_rejected.status_code == 422

            up_resp = await client.post(
                f"/v1/spaces/{space_id}/attachments",
                headers=headers,
                files={"file": ("board.png", _VALID_PNG, "image/png")},
                data={
                    "subject_id": "owner",
                    "visibility": "private",
                    "parse_mode": "sync",
                    "uri_hint": "personal/board.png",
                    "tags": "ui,arch",
                },
            )
            assert up_resp.status_code == 200, up_resp.text
            att_id = up_resp.json()["attachment"]["id"]
            assert up_resp.json()["attachment"]["media_type"] == "image/png"
            assert up_resp.json()["attachment"]["parse_status"] == "done"

            list_resp = await client.get(
                f"/v1/spaces/{space_id}/attachments",
                headers=headers,
                params={"modality": "image", "parse_status": "done", "limit": 100},
            )
            assert list_resp.status_code == 200
            assert any(a["id"] == att_id for a in list_resp.json()["attachments"])

            get_resp = await client.get(f"/v1/attachments/{att_id}", headers=headers)
            assert get_resp.status_code == 200
            assert "MemoHub v1.2 multimodal pipeline" in get_resp.json()["extracted_text"]
            assert "sk-1234567890abcdef" not in get_resp.json()["extracted_text"]

            content_resp = await client.get(f"/v1/attachments/{att_id}/content", headers=headers)
            assert content_resp.status_code == 200
            assert content_resp.content == _VALID_PNG
            assert content_resp.headers["content-type"].startswith("image/png")
            assert content_resp.headers["x-content-type-options"] == "nosniff"

            reparse_resp = await client.post(
                f"/v1/attachments/{att_id}:reparse",
                headers=headers,
                json={"parse_mode": "sync"},
            )
            assert reparse_resp.status_code == 200
            assert reparse_resp.json()["attachment"]["parse_status"] == "done"

            del_att_resp = await client.delete(f"/v1/attachments/{att_id}", headers=headers)
            assert del_att_resp.status_code == 200
            assert del_att_resp.json()["deleted"] is True
            after_del_att = await client.get(f"/v1/attachments/{att_id}", headers=headers)
            assert after_del_att.status_code == 404

            # 3. Panel 8 lifecycle: create -> list -> cursors -> tombstone -> delete
            conn_create = await client.post(
                f"/v1/spaces/{space_id}/connectors",
                headers=headers,
                json={
                    "kind": "github",
                    "name": "console-gh",
                    "visibility": "private",
                    "credential_ref": "env:GITHUB_TOKEN",
                    "config": {"owner": "acme", "repo_name": "docs"},
                },
            )
            assert conn_create.status_code == 200, conn_create.text
            conn_id = conn_create.json()["id"]

            conn_list = await client.get(
                f"/v1/spaces/{space_id}/connectors",
                headers=headers,
                params={"kind": "github", "limit": 100},
            )
            assert conn_list.status_code == 200
            found_conns = [c for c in conn_list.json()["connectors"] if c["id"] == conn_id]
            assert len(found_conns) == 1
            assert found_conns[0]["credential_ref"] == "env:GITHUB_TOKEN"

            # Retain a rag_only doc and bind a sync cursor
            ret = await client.post(
                f"/v1/spaces/{space_id}/retain",
                headers=headers,
                json={
                    "content": "# Runbook\nRollback procedure for v1.2 console.",
                    "visibility": "private",
                    "task_type": "rag_only",
                    "uri_hint": "personal/runbook.md",
                },
            )
            assert ret.status_code == 202
            res_id = ret.json()["resource_id"]

            cur_put = await client.put(
                f"/v1/connectors/{conn_id}/cursors",
                headers=headers,
                json={
                    "external_id": "github:doc:docs/runbook.md",
                    "content_sha256": "b" * 64,
                    "resource_id": res_id,
                    "uri_path": "mem://personal/runbook.md",
                },
            )
            assert cur_put.status_code == 200, cur_put.text

            conn_get = await client.get(f"/v1/connectors/{conn_id}", headers=headers)
            assert conn_get.status_code == 200
            assert conn_get.json()["cursor_count"] == 1

            cur_list = await client.get(
                f"/v1/connectors/{conn_id}/cursors",
                headers=headers,
                params={"status": "active", "limit": 200},
            )
            assert cur_list.status_code == 200
            assert [c["external_id"] for c in cur_list.json()["cursors"]] == [
                "github:doc:docs/runbook.md"
            ]

            tomb = await client.post(
                f"/v1/connectors/{conn_id}:tombstone",
                headers=headers,
                json={"external_ids": ["github:doc:docs/runbook.md"], "reason": "console_test"},
            )
            assert tomb.status_code == 200, tomb.text
            assert tomb.json()["tombstoned_cursors"] == 1
            assert tomb.json()["deleted_resources"] == 1

            cur_tomb = await client.get(
                f"/v1/connectors/{conn_id}/cursors",
                headers=headers,
                params={"status": "tombstoned"},
            )
            assert cur_tomb.status_code == 200
            assert len(cur_tomb.json()["cursors"]) == 1

            del_conn = await client.delete(f"/v1/connectors/{conn_id}", headers=headers)
            assert del_conn.status_code == 200
            assert del_conn.json()["deleted"] is True
            after_del_conn = await client.get(f"/v1/connectors/{conn_id}", headers=headers)
            assert after_del_conn.status_code == 404
    finally:
        if prev_engine is None:
            memohub_app.dependency_overrides.pop(get_engine, None)
        else:
            memohub_app.dependency_overrides[get_engine] = prev_engine
        if prev_ctx is None:
            memohub_app.dependency_overrides.pop(get_request_context, None)
        else:
            memohub_app.dependency_overrides[get_request_context] = prev_ctx
        await engine.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_mcp_path_id_injection_rejected_and_console_raster_and_race_guards() -> None:
    """MCP rejects slash/dotdot IDs before HTTP; console handles PNG base64 containing 'svg'."""
    import shutil
    import subprocess

    called = False

    def fail_transport(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    cfg = McpServerConfig(base_url="http://testserver", default_space="personal:owner")
    mcp_srv = create_mcp_server(
        cfg,
        client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(fail_transport), timeout=t
        ),
    )

    async with _open_mcp_client(mcp_srv) as session:
        for bad_att_id in ("att_1/content", "..", ".", "att_1\\x", "att_1?x=1", "att_1#frag"):
            res = await session.call_tool(
                "memory_read_attachment", {"attachment_id": bad_att_id}
            )
            assert res.is_error is True
        for bad_conn_id in ("conn_1/cursors", "..", ".", "conn_1\\x", "conn_1?a=1"):
            res = await session.call_tool(
                "memory_connector_status",
                {"connector_id": bad_conn_id, "include_cursors": False},
            )
            assert res.is_error is True
    assert called is False

    # Console static & JS runtime verification for P1 #1 (base64 containing 'svg') & P1 #2 (races)
    js_text = (STATIC_DIR / "console.js").read_text(encoding="utf-8")
    assert "attachmentPreviewSeq" in js_text
    assert "connectorCursorSeq" in js_text
    assert "const respMime = normalizeMime(contentType);" in js_text
    assert "normalizeMime(contentType) || mime" not in js_text
    assert "prefix !== `data:${expectedMime};base64,`" in js_text
    assert 'lower.includes("svg")' not in js_text

    if shutil.which("node"):
        node_script = (
            'const fs = require("fs");\n'
            'const code = fs.readFileSync("src/memohub/console/static/console.js", "utf-8");\n'
            "const m = code.match(/function readBlobAsSafeRasterDataUrl[\\s\\S]*?\\n\\}/);\n"
            'if (!m) throw new Error("readBlobAsSafeRasterDataUrl not found");\n'
            'const SAFE_RASTER_IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/webp"]);\n'
            "class FileReader {\n"
            "  readAsDataURL(blob) {\n"
            "    setImmediate(() => { this.result = blob._dataUrl; this.onload(); });\n"
            "  }\n"
            "}\n"
            'const fn = new Function("SAFE_RASTER_IMAGE_MIMES", "FileReader",\n'
            '  m[0] + "; return readBlobAsSafeRasterDataUrl;"\n'
            ")(SAFE_RASTER_IMAGE_MIMES, FileReader);\n"
            "(async () => {\n"
            '  const pngWithSvg = "data:image/png;base64,iVBORw0KGgoAAAsvgSVGsvgAAAA=";\n'
            '  const ok = await fn({ _dataUrl: pngWithSvg }, "image/png");\n'
            '  if (ok !== pngWithSvg) throw new Error("PNG with svg in Base64 body failed");\n'
            '  const badSvg = "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=";\n'
            "  let rejectedSvg = false;\n"
            '  try { await fn({ _dataUrl: badSvg }, "image/png"); }\n'
            "  catch { rejectedSvg = true; }\n"
            '  if (!rejectedSvg) throw new Error("SVG data URL must be rejected");\n'
            "})().catch((err) => { console.error(err); process.exit(1); });\n"
        )
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
