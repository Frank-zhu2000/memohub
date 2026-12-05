"""v1.1-M1 TDD tests: REST grep/resources/tags, 12th MCP tool memory_grep & memohub-bash shell."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from memohub.api.app import app, get_engine, get_request_context
from memohub.bash_shell import BashShellConfig, MemoHubHttpClient, run_fs_command
from memohub.cli import main as cli_main
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.mcp_server.server import McpServerConfig, create_mcp_server
from memohub.models import (
    AclEntry,
    AclPermission,
    RequestContext,
    SpaceKind,
    SpaceRecord,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter
from tests.test_mcp_server import _open_mcp_client, _parse_tool_payload
from tests.test_week2_acceptance import _header_request_context


async def _make_engine(tmp_path: Path) -> MemoHubEngine:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "v11_api.db"),
        md_export_dir=str(tmp_path / "md"),
        embedding_dim=16,
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(cfg.md_export_dir, enable_local_md=False),
    )
    await engine.start()
    return engine


async def test_rest_grep_resources_and_tags_endpoints_with_acl_and_422_guards(
    tmp_path: Path,
) -> None:
    engine = await _make_engine(tmp_path)
    admin_ctx = RequestContext(
        tenant_id="t_rest", user_id="alice", agent_id="claude", roles=["admin"]
    )
    await engine.repo.ensure_space(
        admin_ctx,
        SpaceRecord(id="team:api", tenant_id="t_rest", kind=SpaceKind.TEAM, owner_id="alice"),
    )
    await engine.repo.grant_acl(
        admin_ctx,
        AclEntry(
            id="acl_api_bob",
            tenant_id="t_rest",
            space_id="team:api",
            resource_uri_prefix="mem://",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        alice_hdr = {
            "X-Tenant-Id": "t_rest",
            "X-User-Id": "alice",
            "X-Agent-Id": "claude",
            "X-Roles": "admin",
        }
        bob_hdr = {
            "X-Tenant-Id": "t_rest",
            "X-User-Id": "bob",
            "X-Agent-Id": "codex",
            "X-Roles": "member",
        }
        with TestClient(app) as client:
            # 1. Tag overflow (>5) returns HTTP 422
            bad_tags = client.post(
                "/v1/spaces/team:api/retain",
                headers=alice_hdr,
                json={
                    "content": "too many tags",
                    "tags": ["t1", "t2", "t3", "t4", "t5", "t6"],
                },
            )
            assert bad_tags.status_code == 422

            # 2. Retain team rag_only & private rag_only resources
            r_team = client.post(
                "/v1/spaces/team:api/retain",
                headers=alice_hdr,
                json={
                    "content": "# 生产规范\nprod.region = cn-beijing\nALPHA_REST_TEAM",
                    "visibility": "team",
                    "task_type": "rag_only",
                    "tags": ["Ops", "Region"],
                    "uri_hint": "team/prod.md",
                },
            )
            assert r_team.status_code == 202
            team_res_id = r_team.json()["resource_id"]
            assert team_res_id

            r_priv = client.post(
                "/v1/spaces/team:api/retain",
                headers=alice_hdr,
                json={
                    "content": "# 私人密钥\nALPHA_REST_PRIVATE",
                    "visibility": "private",
                    "task_type": "rag_only",
                    "tags": ["Secret"],
                },
            )
            assert r_priv.status_code == 202
            priv_res_id = r_priv.json()["resource_id"]

            # 3. GET /v1/spaces/{space_id}/resources enforces ACL & tag filter
            bob_res = client.get(
                "/v1/spaces/team:api/resources",
                headers=bob_hdr,
                params={"tag": "ops"},
            )
            assert bob_res.status_code == 200
            body = bob_res.json()
            assert body["total"] == 1
            assert [r["id"] for r in body["resources"]] == [team_res_id]

            # Single resource GET hides Alice's private resource from Bob (404)
            assert (
                client.get(
                    f"/v1/spaces/team:api/resources/{priv_res_id}", headers=bob_hdr
                ).status_code
                == 404
            )
            assert (
                client.get(
                    f"/v1/spaces/team:api/resources/{team_res_id}", headers=bob_hdr
                ).status_code
                == 200
            )

            # 4. GET /v1/spaces/{space_id}/tags hides private tags from Bob
            bob_tags = client.get("/v1/spaces/team:api/tags", headers=bob_hdr)
            assert bob_tags.status_code == 200
            tag_names = {t["tag"] for t in bob_tags.json()["tags"]}
            assert {"ops", "region"}.issubset(tag_names)
            assert "secret" not in tag_names

            # 5. POST /v1/uri/grep works with regex + rejects ReDoS & path traversal (422)
            grep_ok = client.post(
                "/v1/uri/grep",
                headers=bob_hdr,
                json={
                    "space_id": "team:api",
                    "pattern": r"prod\.region\s*=\s*cn-\w+",
                    "regex": True,
                },
            )
            assert grep_ok.status_code == 200
            g_body = grep_ok.json()
            assert len(g_body["matches"]) == 1
            assert g_body["matches"][0]["start_line"] == 2
            assert all("ALPHA_REST_PRIVATE" not in m["snippet"] for m in g_body["matches"])

            redos_resp = client.post(
                "/v1/uri/grep",
                headers=bob_hdr,
                json={"space_id": "team:api", "pattern": "(a+)+$", "regex": True},
            )
            assert redos_resp.status_code == 422

            trav_resp = client.post(
                "/v1/uri/grep",
                headers=bob_hdr,
                json={
                    "space_id": "team:api",
                    "pattern": "ALPHA",
                    "uri_prefix": "mem://../secret",
                },
            )
            assert trav_resp.status_code == 422

            # 6. DELETE resource enforces 403 for unauthorized member & succeeds for owner
            del_denied = client.delete(
                f"/v1/spaces/team:api/resources/{priv_res_id}", headers=bob_hdr
            )
            assert del_denied.status_code == 403

            del_ok = client.delete(
                f"/v1/spaces/team:api/resources/{priv_res_id}", headers=alice_hdr
            )
            assert del_ok.status_code == 200
            assert del_ok.json()["deleted"] is True
    finally:
        app.dependency_overrides.clear()
        await engine.aclose()


async def test_mcp_12th_tool_memory_grep_and_extended_recall_retain_forwarding() -> None:
    captured: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append((request.method, request.url.path, body))
        if request.url.path == "/v1/uri/grep":
            return httpx.Response(
                200,
                json={
                    "matches": [
                        {
                            "uri": "mem://resources/ops.md",
                            "kind": "resource",
                            "item_id": "chk_1",
                            "start_line": 4,
                            "end_line": 4,
                            "snippet": "prod.region = cn-beijing",
                            "match_count": 1,
                            "heading_breadcrumb": "# Ops",
                        }
                    ],
                    "total_matches": 1,
                    "scanned_items": 1,
                    "truncated": False,
                    "latency_ms": 1.2,
                },
            )
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_handler)
    cfg = McpServerConfig(
        base_url="http://memohub.test",
        tenant_id="t1",
        default_space="team:eng",
        default_user="alice",
        agent_id="cursor",
    )
    mcp_srv = create_mcp_server(
        cfg,
        client_factory=lambda t: httpx.AsyncClient(transport=transport, timeout=t),
    )

    async with _open_mcp_client(mcp_srv) as session:
        listed = await session.list_tools()
        assert len(listed.tools) == 12
        assert "memory_grep" in {t.name for t in listed.tools}

        # 1. memory_grep forwards to POST /v1/uri/grep
        grep_out = _parse_tool_payload(
            await session.call_tool(
                "memory_grep",
                {
                    "pattern": r"prod\.region",
                    "uri_prefix": "mem://resources/",
                    "regex": True,
                    "limit": 10,
                },
            )
        )
        assert grep_out["total_matches"] == 1
        assert captured[-1] == (
            "POST",
            "/v1/uri/grep",
            {
                "space_id": "team:eng",
                "pattern": r"prod\.region",
                "uri_prefix": "mem://resources/",
                "regex": True,
                "case_sensitive": False,
                "limit": 10,
            },
        )

        # 2. memory_recall forwards search_mode, tags, session_id, max_per_source
        await session.call_tool(
            "memory_recall",
            {
                "query": "部署规范",
                "search_mode": "hybrid",
                "tags": ["ops"],
                "session_id": "sess-9",
                "max_per_source": 2,
            },
        )
        assert captured[-1][0] == "POST"
        assert captured[-1][1] == "/v1/spaces/team:eng/recall"
        recall_body = captured[-1][2]
        assert recall_body is not None
        assert recall_body["search_mode"] == "hybrid"
        assert recall_body["filters"]["tags"] == ["ops"]
        assert recall_body["session_id"] == "sess-9"
        assert recall_body["max_per_source"] == 2

        # 3. memory_retain forwards task_type, tags, external_ref
        await session.call_tool(
            "memory_retain",
            {
                "content": "# Doc\nHello",
                "task_type": "rag_only",
                "tags": ["docs"],
                "external_ref": "doc-1",
            },
        )
        retain_body = captured[-1][2]
        assert retain_body is not None
        assert retain_body["task_type"] == "rag_only"
        assert retain_body["tags"] == ["docs"]
        assert retain_body["external_ref"] == "doc-1"


def test_memohub_bash_shell_semantic_vs_exact_grep_routing_and_fs_commands(
    monkeypatch: Any, capsys: Any
) -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/uri/ls":
            uri = request.url.params.get("uri", "mem://")
            if uri == "mem://":
                return httpx.Response(
                    200,
                    json={
                        "uri": "mem://",
                        "nodes": [
                            {
                                "uri": "mem://resources/",
                                "name": "resources",
                                "kind": "dir",
                                "item_count": 1,
                                "abstract_l0": "1 个文档资源",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "uri": uri,
                    "nodes": [
                        {
                            "uri": "mem://resources/ops.md",
                            "name": "ops.md",
                            "kind": "file",
                            "item_count": 1,
                            "abstract_l0": "生产规范",
                        }
                    ],
                },
            )
        if request.url.path == "/v1/uri/read":
            return httpx.Response(
                200,
                json={
                    "uri": request.url.params.get("uri", "mem://"),
                    "tier": request.url.params.get("tier", "L2"),
                    "content": "# 生产规范\nprod.region = cn-beijing",
                },
            )
        if request.url.path == "/v1/uri/grep":
            return httpx.Response(
                200,
                json={
                    "matches": [
                        {
                            "uri": "mem://resources/ops.md",
                            "kind": "resource",
                            "item_id": "chk_1",
                            "start_line": 2,
                            "end_line": 2,
                            "snippet": "prod.region = cn-beijing",
                            "match_count": 1,
                            "heading_breadcrumb": "# 生产规范",
                        }
                    ],
                    "total_matches": 1,
                    "scanned_items": 1,
                    "truncated": False,
                    "latency_ms": 0.9,
                },
            )
        if request.url.path.endswith("/recall"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "mem_1",
                            "uri_path": "mem://personal/owner/pref.md",
                            "text": "部署偏好：统一使用 Kubernetes",
                        }
                    ],
                    "resource_chunks": [],
                },
            )
        if request.url.path.endswith("/tags"):
            return httpx.Response(
                200,
                json={
                    "tags": [{"tag": "ops", "count": 3, "memory_count": 1, "resource_count": 2}],
                    "total": 1,
                    "limit": 50,
                    "offset": 0,
                },
            )
        return httpx.Response(200, json={"static_facts": ["喜欢深色主题"], "dynamic_context": []})

    transport = httpx.MockTransport(_handler)
    cfg = BashShellConfig(
        base_url="http://memohub.test",
        tenant_id="local",
        space_id="personal:owner",
        user_id="owner",
        agent_id="bash-shell",
    )
    client = MemoHubHttpClient(cfg, transport=transport)
    try:
        # 1. Default grep WITHOUT -F/-E/-n -> semantic POST /v1/spaces/{space_id}/recall
        code, out = run_fs_command(client, ["grep", "部署偏好"])
        assert code == 0
        assert "Kubernetes" in out
        assert calls[-1][0] == "POST"
        assert calls[-1][1] == "/v1/spaces/personal:owner/recall"

        # 2. grep -E -> exact regex POST /v1/uri/grep(regex=True)
        code, out = run_fs_command(client, ["grep", "-E", r"prod\.region", "mem://"])
        assert code == 0
        assert "mem://resources/ops.md:2:" in out
        assert calls[-1][0] == "POST"
        assert calls[-1][1] == "/v1/uri/grep"
        assert calls[-1][2] is not None and calls[-1][2]["regex"] is True

        # 3. grep -F -n -> literal exact POST /v1/uri/grep(regex=False)
        code, out = run_fs_command(client, ["grep", "-F", "-n", "prod.region", "mem://resources/"])
        assert code == 0
        assert calls[-1][1] == "/v1/uri/grep"
        assert calls[-1][2] is not None and calls[-1][2]["regex"] is False

        # 4. ls, tree, cat, tags, profile
        code, out = run_fs_command(client, ["ls", "mem://"])
        assert code == 0 and "resources/" in out
        code, out = run_fs_command(client, ["tree", "mem://"])
        assert code == 0 and "ops.md" in out
        code, out = run_fs_command(client, ["cat", "mem://resources/ops.md"])
        assert code == 0 and "cn-beijing" in out
        code, out = run_fs_command(client, ["tags"])
        assert code == 0 and "ops" in out
        code, out = run_fs_command(client, ["profile"])
        assert code == 0 and "深色主题" in out
    finally:
        client.close()

    # 5. CLI integration: `memohub grep --help` & `memohub fs --help`
    monkeypatch.setattr("sys.argv", ["memohub", "grep", "--help"])
    try:
        cli_main(["grep", "--help"])
    except SystemExit as exc:
        assert exc.code == 0
    captured_out = capsys.readouterr().out
    assert "grep" in captured_out.lower()
