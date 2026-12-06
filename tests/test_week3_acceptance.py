"""Week 3 Task 5 End-to-End Acceptance Suite & Thin-Shell Architecture Boundary Gate."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import LATEST_PROTOCOL_VERSION

import memohub.api.app as app_module
from memohub.api.app import app, get_engine
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.mcp_server.server import (
    McpServerConfig,
    build_streamable_http_app,
    create_mcp_server,
)
from memohub.models import ExtractedFact, ExtractionResult, FactType, RequestContext
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT_PATH = REPO_ROOT / "plugins" / "claude-code" / "scripts" / "memohub_hook.py"


def _week3_extractor(text: str, existing_indexed: list[tuple[int, str]]) -> ExtractionResult:
    """Deterministic bilingual extractor for Week 3 multi-harness E2E acceptance."""
    del existing_indexed
    add: list[ExtractedFact] = []
    static_profile: list[str] = []
    dynamic_profile: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if "uv" in line and "pip install" in line:
            add.append(
                ExtractedFact(
                    text="新项目开发统一使用 uv 管理依赖，禁止全局 pip install",
                    summary_l0="依赖管理规范：统一使用 uv，禁止全局 pip install",
                    fact_type=FactType.PROCEDURE,
                    uri_subpath="conventions",
                    confidence=0.95,
                )
            )
            continue

        if "简洁中文" in line:
            add.append(
                ExtractedFact(
                    text="用户偏好：回答保持简洁中文，先给结论再给细节",
                    summary_l0="沟通偏好：简洁中文，结论先行",
                    fact_type=FactType.PREFERENCE,
                    uri_subpath="preferences",
                    confidence=0.94,
                )
            )
            static_profile.append("沟通风格：回答保持简洁中文，先给结论再给细节")
            dynamic_profile.append("当前冲刺：推进 MemoHub Week 3 多端联调验收")
            continue

        if "MemoHubEngine" in line or "薄壳" in line:
            add.append(
                ExtractedFact(
                    text="架构决策：所有薄壳统一经 MemoHubEngine 委派，禁止直连 SQLite",
                    summary_l0="薄壳边界决策：统一委派 MemoHubEngine",
                    fact_type=FactType.PROCEDURE,
                    uri_subpath="decisions",
                    confidence=0.96,
                )
            )
            continue

        if "PYTHONUTF8" in line or "ruff" in line:
            add.append(
                ExtractedFact(
                    text="团队工程规范：所有服务强制开启 PYTHONUTF8=1 并使用 ruff 检查",
                    summary_l0="团队规范：PYTHONUTF8=1 + ruff 检查",
                    fact_type=FactType.PROCEDURE,
                    uri_subpath="conventions",
                    confidence=0.95,
                )
            )
            continue

        if "ALICE_TEAM_PRIVATE_NOTE" in line:
            add.append(
                ExtractedFact(
                    text="ALICE_TEAM_PRIVATE_NOTE：Alice 在 team:eng 中的私有草稿",
                    summary_l0="Alice 团队空间私有草稿",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="private",
                    confidence=0.90,
                )
            )
            continue

        if "TEAM_RESTRICTED_INCIDENT" in line:
            add.append(
                ExtractedFact(
                    text="TEAM_RESTRICTED_INCIDENT：仅限 SRE 事故组查看",
                    summary_l0="受限事故复盘记录",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="incidents",
                    confidence=0.97,
                )
            )
            continue

        if "结构化日志" in line:
            add.append(
                ExtractedFact(
                    text="Mem0 客户端偏好：优先采用 JSON 结构化日志",
                    summary_l0="日志规范：JSON 结构化日志",
                    fact_type=FactType.PREFERENCE,
                    uri_subpath="preferences",
                    confidence=0.92,
                )
            )
            continue

        add.append(
            ExtractedFact(
                text=line,
                summary_l0=line[:60],
                fact_type=FactType.EXPERIENCE,
                uri_subpath="experiences",
                confidence=0.85,
            )
        )

    return ExtractionResult(
        add=add,
        profile_static=static_profile,
        profile_dynamic=dynamic_profile,
    )


@contextmanager
def _run_live_uvicorn(
    asgi_app: Any,
    *,
    on_startup: Callable[[], Awaitable[None]] | None = None,
    on_shutdown: Callable[[], Awaitable[None]] | None = None,
    health_path: str | None = None,
) -> Iterator[tuple[str, asyncio.AbstractEventLoop]]:
    """Run an ASGI app on a real live uvicorn server in a dedicated background thread."""
    ready_event = threading.Event()
    state: dict[str, Any] = {}
    config = uvicorn.Config(
        asgi_app,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)

    async def _serve() -> None:
        state["loop"] = asyncio.get_running_loop()
        if on_startup is not None:
            await on_startup()
        try:
            serve_task = asyncio.create_task(server.serve())
            while not server.started and not serve_task.done():
                await asyncio.sleep(0.02)
            if server.started and server.servers:
                sock = server.servers[0].sockets[0]
                state["port"] = int(sock.getsockname()[1])
            ready_event.set()
            await serve_task
        finally:
            if on_shutdown is not None:
                await on_shutdown()

    def _thread_main() -> None:
        try:
            asyncio.run(_serve())
        except BaseException as exc:  # pragma: no cover - surfaced on caller thread
            state["error"] = exc
            ready_event.set()

    thread = threading.Thread(target=_thread_main, name="memohub-live-uvicorn", daemon=False)
    thread.start()
    try:
        assert ready_event.wait(timeout=15.0), "Timed out waiting for live uvicorn startup"
        if "error" in state:
            raise state["error"]
        port = state.get("port")
        assert isinstance(port, int) and port > 0, "Live uvicorn failed to bind an ephemeral port"
        base_url = f"http://127.0.0.1:{port}"
        if health_path is not None:
            deadline = time.monotonic() + 10.0
            with httpx.Client(base_url=base_url, timeout=2.0, trust_env=False) as probe:
                while True:
                    try:
                        resp = probe.get(health_path)
                        if resp.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    if time.monotonic() >= deadline:
                        raise AssertionError(f"Live server failed {health_path} readiness probe")
                    time.sleep(0.03)
        yield base_url, state["loop"]
    finally:
        server.should_exit = True
        thread.join(timeout=15.0)
        assert not thread.is_alive(), "Live uvicorn background thread failed to terminate cleanly"
        if "error" in state:
            raise state["error"]


def _run_hook(
    action: str,
    stdin_payload: dict[str, Any],
    *,
    env_overrides: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Execute plugins/claude-code/scripts/memohub_hook.py as a real UTF-8 subprocess."""
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    for proxy_key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(proxy_key, None)
    for key in list(env):
        if key.startswith("MEMOHUB_"):
            del env[key]
    env.update(env_overrides)

    return subprocess.run(
        [sys.executable, "-X", "utf8", str(HOOK_SCRIPT_PATH), action],
        input=json.dumps(stdin_payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


@asynccontextmanager
async def _open_mcp_client(mcp_srv: Any) -> Any:
    """Connect a real mcp.client.session.ClientSession over in-memory JSON-RPC streams."""
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                mcp_srv._lowlevel_server.run,
                server_streams[0],
                server_streams[1],
                mcp_srv._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(client_streams[0], client_streams[1]) as session:
                await session.initialize()
                yield session
            tg.cancel_scope.cancel()


def _parse_mcp_result(result: Any) -> dict[str, Any]:
    assert not result.is_error, f"Expected MCP tool success, got error: {result.content}"
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    assert result.content and hasattr(result.content[0], "text")
    return json.loads(result.content[0].text)


def _mcp_error_text(result: Any) -> str:
    assert result.is_error is True, f"Expected MCP tool error, got success: {result.content}"
    return "\n".join(getattr(block, "text", str(block)) for block in result.content)


def test_week3_e2e_claude_code_cross_session_and_multi_harness_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full Week 3 E2E across Claude Code Hook, MCP (streams + HTTP), and /compat/mem0."""
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")
    cn_root = tmp_path / "中文多端验收"
    db_path = cn_root / "memohub.db"
    export_dir = cn_root / "md_view"
    transcript_dir = cn_root / "会话记录"
    transcript_dir.mkdir(parents=True, exist_ok=True)

    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        md_export_dir=str(export_dir),
        enable_md_projection=True,
        recall_timeout_ms=500,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    router = FakeModelRouter(dim=16, extractor=_week3_extractor)
    projector = UriProjector(str(export_dir), enable_local_md=True)
    engine = MemoHubEngine(cfg, repo, WriteGuard(block_prompt_injection=True), router, projector)

    alice_ctx = RequestContext(
        tenant_id="tenant_a",
        user_id="alice",
        agent_id="claude-code",
        roles=["owner"],
    )
    alice_http_headers = {
        "X-Tenant-Id": "tenant_a",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude-code",
    }

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with _run_live_uvicorn(
            app,
            on_startup=lambda: _startup_engine(repo, engine),
            on_shutdown=lambda: _shutdown_engine(engine, repo),
            health_path="/health",
        ) as (server_url, server_loop):

            def flush_on_server(ctx: RequestContext, space_id: str, subject_id: str) -> int:
                fut = asyncio.run_coroutine_threadsafe(
                    engine.flush_buffer(ctx, space_id, subject_id),
                    server_loop,
                )
                return fut.result(timeout=10.0)

            alice_hook_env = {
                "MEMOHUB_URL": server_url,
                "MEMOHUB_TENANT_ID": "tenant_a",
                "MEMOHUB_SPACE_ID": "personal:alice",
                "MEMOHUB_USER_ID": "alice",
                "MEMOHUB_AGENT_ID": "claude-code",
                "MEMOHUB_HOOK_TIMEOUT_MS": "5000",
            }

            # --- 1. Claude Code Session 1 (Stop hook subprocess with Chinese JSONL transcript) ---
            transcript_file = transcript_dir / "session-01.jsonl"
            transcript_lines = [
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": "新项目开发请统一使用 uv 管理依赖，禁止全局 pip install。",
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "收到，后续回答保持简洁中文，先给结论再给细节。",
                                }
                            ],
                        },
                    },
                    ensure_ascii=False,
                ),
            ]
            transcript_file.write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")

            stop_res = _run_hook(
                "session-stop",
                {
                    "stop_hook_active": False,
                    "transcript_path": str(transcript_file),
                    "session_id": "cc-sess-01",
                    "cwd": str(cn_root),
                },
                env_overrides=alice_hook_env,
            )
            assert stop_res.returncode == 0
            assert stop_res.stdout == ""
            assert stop_res.stderr == ""

            # Async L0 buffer boundary: L0 source is persisted, zero L1 facts before flush
            with repo._read_conn() as conn:
                pending_sources = conn.execute(
                    """
                    SELECT COUNT(*) FROM memory_sources
                    WHERE tenant_id = ? AND space_id = ? AND subject_id = ?
                      AND extract_status = 'pending'
                    """,
                    ("tenant_a", "personal:alice", "alice"),
                ).fetchone()[0]
            assert pending_sources == 1

            with httpx.Client(base_url=server_url, timeout=5.0, trust_env=False) as api_client:
                pre_flush = api_client.post(
                    "/v1/spaces/personal:alice/recall",
                    headers=alice_http_headers,
                    json={"query": "uv 依赖", "include_profile": False},
                )
                assert pre_flush.status_code == 200
                assert pre_flush.json()["items"] == []

            # Flush buffer -> verify Personal .md projection synced on disk
            assert flush_on_server(alice_ctx, "personal:alice", "alice") == 2
            alice_md_dir = export_dir / "personal" / "alice"
            for expected_md in (
                alice_md_dir / "persona.md",
                alice_md_dir / "profile" / "static.md",
                alice_md_dir / "profile" / "dynamic.md",
                alice_md_dir / "memories" / ".abstract.md",
                alice_md_dir / "memories" / ".overview.md",
                alice_md_dir / "memories" / "procedure.md",
                alice_md_dir / "memories" / "preference.md",
            ):
                assert expected_md.is_file(), f"Missing projected file: {expected_md}"

            assert "回答保持简洁中文" in (alice_md_dir / "persona.md").read_text(encoding="utf-8")
            assert "统一使用 uv 管理依赖，禁止全局 pip install" in (
                alice_md_dir / "memories" / "procedure.md"
            ).read_text(encoding="utf-8")

            # --- 2. Claude Code Session 2 (SessionStart + UserPromptSubmit) ---
            s2_start = _run_hook("session-start", {}, env_overrides=alice_hook_env)
            assert s2_start.returncode == 0
            assert s2_start.stderr == ""
            s2_start_out = json.loads(s2_start.stdout)
            assert s2_start_out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
            s2_profile_ctx = s2_start_out["hookSpecificOutput"]["additionalContext"]
            assert s2_profile_ctx.startswith("<memohub_profile>\n")
            assert s2_profile_ctx.endswith("\n</memohub_profile>")
            assert "回答保持简洁中文" in s2_profile_ctx

            s2_prompt = _run_hook(
                "prompt-submit",
                {"prompt": "新项目怎么装依赖？"},
                env_overrides=alice_hook_env,
            )
            assert s2_prompt.returncode == 0
            assert s2_prompt.stderr == ""
            s2_prompt_out = json.loads(s2_prompt.stdout)
            assert s2_prompt_out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
            s2_recall_ctx = s2_prompt_out["hookSpecificOutput"]["additionalContext"]
            assert s2_recall_ctx.startswith("<memohub_recall>\n")
            assert s2_recall_ctx.endswith("\n</memohub_recall>")
            assert "uv" in s2_recall_ctx
            assert "mem://personal/alice/memories/" in s2_recall_ctx

            # --- 3. Harness #2 via MCP (memory streams + real HTTP Streamable HTTP) ---
            async def _exercise_mcp_harness_alice() -> None:
                # 3a. ClientSession over memory streams calling live HTTP server_url
                alice_mcp_cfg = McpServerConfig(
                    base_url=server_url,
                    tenant_id="tenant_a",
                    default_space="personal:alice",
                    default_user="alice",
                    agent_id="cursor-mcp",
                )
                alice_mcp_srv = create_mcp_server(alice_mcp_cfg)
                async with _open_mcp_client(alice_mcp_srv) as session:
                    prof = _parse_mcp_result(await session.call_tool("memory_profile", {}))
                    assert any("回答保持简洁中文" in s for s in prof["static_facts"])

                    rec = _parse_mcp_result(
                        await session.call_tool(
                            "memory_recall",
                            {"query": "新项目依赖 uv", "include_profile": True},
                        )
                    )
                    assert any(
                        "统一使用 uv 管理依赖，禁止全局 pip install" in item["text"]
                        for item in rec["items"]
                    )

                    ls_res = _parse_mcp_result(
                        await session.call_tool(
                            "memory_browse",
                            {"uri": "mem://personal/alice/memories/", "list_children": True},
                        )
                    )
                    child_names = {n["name"] for n in ls_res["nodes"]}
                    assert {"conventions", "preferences"}.issubset(child_names)

                    l2_res = _parse_mcp_result(
                        await session.call_tool(
                            "memory_browse",
                            {"uri": "mem://personal/alice/memories/", "tier": "L2"},
                        )
                    )
                    assert "统一使用 uv 管理依赖，禁止全局 pip install" in l2_res["content"]
                    assert "回答保持简洁中文" in l2_res["content"]

                # 3b. build_streamable_http_app over REAL HTTP JSON-RPC -> live server_url
                http_mcp_cfg = McpServerConfig(
                    base_url=server_url,
                    tenant_id="tenant_a",
                    default_space="personal:alice",
                    default_user="alice",
                    agent_id="codex-http",
                    host="127.0.0.1",
                    path="/mcp",
                )
                mcp_http_app = build_streamable_http_app(
                    http_mcp_cfg,
                    stateless_http=True,
                    json_response=True,
                )
                mcp_headers = {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                with _run_live_uvicorn(mcp_http_app) as (mcp_http_url, _mcp_loop):
                    async with httpx.AsyncClient(
                        base_url=mcp_http_url, timeout=10.0, trust_env=False
                    ) as mcp_http:
                        init_resp = await mcp_http.post(
                            "/mcp",
                            headers=mcp_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {
                                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                                    "capabilities": {},
                                    "clientInfo": {"name": "codex-e2e", "version": "0.1.0"},
                                },
                            },
                        )
                        assert init_resp.status_code == 200, init_resp.text
                        assert init_resp.json()["result"]["serverInfo"]["name"] == "memohub"

                        list_resp = await mcp_http.post(
                            "/mcp",
                            headers=mcp_headers,
                            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        )
                        assert list_resp.status_code == 200, list_resp.text
                        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
                        assert tool_names == {
                            "memory_profile",
                            "memory_recall",
                            "memory_retain",
                            "memory_browse",
                            "memory_grep",
                            "memory_forget",
                            "memory_slot_get",
                            "memory_slot_set",
                            "memory_review_list",
                            "memory_review_decide",
                            "memory_reflect",
                            "memory_erasure_certificate",
                            "memory_compact_context",
                            "memory_read_attachment",
                            "memory_connector_status",
                        }

                        retain_resp = await mcp_http.post(
                            "/mcp",
                            headers=mcp_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_retain",
                                    "arguments": {
                                        "content": (
                                            "架构决策：所有薄壳统一经 MemoHubEngine 委派，"
                                            "禁止直连 SQLite。"
                                        ),
                                        "visibility": "private",
                                        "uri_hint": (
                                            "mem://personal/alice/memories/decisions/thin-shell.md"
                                        ),
                                    },
                                },
                            },
                        )
                        assert retain_resp.status_code == 200, retain_resp.text
                        retain_result = retain_resp.json()["result"]
                        assert retain_result.get("isError", False) is False
                        retain_payload = json.loads(retain_result["content"][0]["text"])
                        assert retain_payload["status"] == "accepted"

            asyncio.run(_exercise_mcp_harness_alice())
            assert flush_on_server(alice_ctx, "personal:alice", "alice") == 1

            # --- 4. Claude Code Session 3 immediately recalls Harness #2's decision ---
            s3_prompt = _run_hook(
                "prompt-submit",
                {"prompt": "薄壳架构决策怎么要求的？"},
                env_overrides=alice_hook_env,
            )
            assert s3_prompt.returncode == 0
            assert s3_prompt.stderr == ""
            s3_ctx = json.loads(s3_prompt.stdout)["hookSpecificOutput"]["additionalContext"]
            assert "MemoHubEngine" in s3_ctx
            assert "mem://personal/alice/memories/decisions/thin-shell.md" in s3_ctx

            # --- 5. Shared team:eng space across Alice & Bob with explicit ACL grant ---
            async def _alice_seed_team_item(
                visibility: str, uri_hint: str, content: str
            ) -> None:
                alice_team_srv = create_mcp_server(
                    McpServerConfig(
                        base_url=server_url,
                        tenant_id="tenant_a",
                        default_space="team:eng",
                        default_user="alice",
                        agent_id="cursor-mcp",
                    )
                )
                async with _open_mcp_client(alice_team_srv) as session:
                    _parse_mcp_result(
                        await session.call_tool(
                            "memory_retain",
                            {
                                "space_id": "team:eng",
                                "visibility": visibility,
                                "uri_hint": uri_hint,
                                "content": content,
                            },
                        )
                    )

            for vis, hint, text in (
                (
                    "team",
                    "mem://team/eng/conventions/utf8.md",
                    "团队工程规范：所有服务强制开启 PYTHONUTF8=1 并使用 ruff 检查。",
                ),
                (
                    "private",
                    "mem://team/eng/private/alice_draft.md",
                    "ALICE_TEAM_PRIVATE_NOTE：Alice 在 team:eng 中的私有草稿",
                ),
                (
                    "restricted",
                    "mem://team/eng/incidents/sec.md",
                    "TEAM_RESTRICTED_INCIDENT：仅限 SRE 事故组查看",
                ),
            ):
                asyncio.run(_alice_seed_team_item(vis, hint, text))
                assert flush_on_server(alice_ctx, "team:eng", "alice") == 1

            async def _bob_before_and_after_acl() -> None:
                bob_team_srv = create_mcp_server(
                    McpServerConfig(
                        base_url=server_url,
                        tenant_id="tenant_a",
                        default_space="team:eng",
                        default_user="bob",
                        agent_id="opencode-mcp",
                    )
                )
                async with _open_mcp_client(bob_team_srv) as bob_session:
                    pre_acl = _parse_mcp_result(
                        await bob_session.call_tool(
                            "memory_recall",
                            {"query": "PYTHONUTF8 ruff", "include_profile": False},
                        )
                    )
                    assert pre_acl["items"] == []

            asyncio.run(_bob_before_and_after_acl())

            # Alice grants Bob READ ACL on team:eng/conventions/ via real HTTP REST API
            with httpx.Client(base_url=server_url, timeout=5.0, trust_env=False) as api_client:
                acl_resp = api_client.post(
                    "/v1/spaces/team:eng/acl",
                    headers=alice_http_headers,
                    json={
                        "principal_id": "bob",
                        "resource_uri_prefix": "mem://team/eng/conventions/",
                        "role": "member",
                        "permission": "read",
                    },
                )
                assert acl_resp.status_code == 200, acl_resp.text

            async def _bob_after_acl_checks() -> None:
                bob_team_srv = create_mcp_server(
                    McpServerConfig(
                        base_url=server_url,
                        tenant_id="tenant_a",
                        default_space="team:eng",
                        default_user="bob",
                        agent_id="opencode-mcp",
                    )
                )
                async with _open_mcp_client(bob_team_srv) as bob_session:
                    team_rec = _parse_mcp_result(
                        await bob_session.call_tool(
                            "memory_recall",
                            {"query": "PYTHONUTF8 ruff", "include_profile": False},
                        )
                    )
                    assert len(team_rec["items"]) == 1
                    assert "PYTHONUTF8=1" in team_rec["items"][0]["text"]
                    assert "ALICE_TEAM_PRIVATE_NOTE" not in json.dumps(team_rec, ensure_ascii=False)
                    assert "TEAM_RESTRICTED_INCIDENT" not in json.dumps(
                        team_rec, ensure_ascii=False
                    )

                    team_ls = _parse_mcp_result(
                        await bob_session.call_tool(
                            "memory_browse",
                            {"uri": "mem://team/eng/", "list_children": True},
                        )
                    )
                    assert [n["name"] for n in team_ls["nodes"]] == ["conventions"]

                    team_l2 = _parse_mcp_result(
                        await bob_session.call_tool(
                            "memory_browse",
                            {"uri": "mem://team/eng/conventions/utf8.md", "tier": "L2"},
                        )
                    )
                    assert "PYTHONUTF8=1" in team_l2["content"]

                    # Bob still sees 0 items from Alice's personal:alice space
                    bob_personal = _parse_mcp_result(
                        await bob_session.call_tool(
                            "memory_recall",
                            {
                                "space_id": "personal:alice",
                                "subject_id": "alice",
                                "query": "uv MemoHubEngine",
                                "include_profile": True,
                            },
                        )
                    )
                    assert bob_personal["items"] == []
                    assert bob_personal["profile"]["static_facts"] == []
                    assert bob_personal["profile"]["dynamic_context"] == []

                    # Read-only Bob cannot write to team:eng
                    write_err = await bob_session.call_tool(
                        "memory_retain",
                        {"content": "unauthorized bob write", "visibility": "team"},
                    )
                    assert "403" in _mcp_error_text(write_err)

            asyncio.run(_bob_after_acl_checks())

            # --- 6. Third Client via /compat/mem0 Wire Protocol ---
            with httpx.Client(
                base_url=f"{server_url}/compat/mem0",
                follow_redirects=False,
                timeout=10.0,
                trust_env=False,
            ) as mem0_client:
                alice_mem0_headers = {
                    "X-Tenant-Id": "tenant_a",
                    "X-User-Id": "alice",
                    "X-Agent-Id": "mem0-sdk",
                }
                ping_resp = mem0_client.get("/v1/ping", headers=alice_mem0_headers)
                assert ping_resp.status_code == 200
                assert ping_resp.json() == {
                    "status": "ok",
                    "user_email": "alice",
                    "org_id": "tenant_a",
                    "project_id": "personal:alice",
                }

                add_resp = mem0_client.post(
                    "/v3/memories/add/",
                    headers=alice_mem0_headers,
                    json={
                        "messages": [
                            {"role": "user", "content": "Mem0 客户端偏好：优先采用 JSON 结构化日志"}
                        ],
                        "user_id": "alice",
                    },
                )
                assert add_resp.status_code == 200
                assert add_resp.json()["results"][0]["event"] == "ACCEPTED"
                assert flush_on_server(alice_ctx, "personal:alice", "alice") == 1

                search_resp = mem0_client.post(
                    "/v3/memories/search/",
                    headers=alice_mem0_headers,
                    json={
                        "query": "结构化日志",
                        "filters": {"AND": [{"user_id": "alice"}]},
                        "top_k": 5,
                    },
                )
                assert search_resp.status_code == 200
                search_items = search_resp.json()["results"]
                mem0_item = next(it for it in search_items if "结构化日志" in it["memory"])
                mem0_item_id = mem0_item["id"]

                list_resp = mem0_client.get(
                    "/v1/memories/",
                    headers=alice_mem0_headers,
                    params={"user_id": "alice"},
                )
                assert list_resp.status_code == 200
                all_alice_items = list_resp.json()["results"]
                assert len(all_alice_items) == 4
                assert any(it["id"] == mem0_item_id for it in all_alice_items)
                alice_active_id = next(
                    it["id"] for it in all_alice_items if "uv" in it["memory"]
                )

                get_resp = mem0_client.get(
                    f"/v1/memories/{mem0_item_id}/",
                    headers=alice_mem0_headers,
                )
                assert get_resp.status_code == 200
                assert get_resp.json()["id"] == mem0_item_id

                hist_before = mem0_client.get(
                    f"/v1/memories/{mem0_item_id}/history/",
                    headers=alice_mem0_headers,
                )
                assert hist_before.status_code == 200
                assert [r["action"] for r in hist_before.json()] == ["created"]

                del_resp = mem0_client.delete(
                    f"/v1/memories/{mem0_item_id}/",
                    headers=alice_mem0_headers,
                )
                assert del_resp.status_code == 200
                assert del_resp.json() == {
                    "message": "Memory deleted successfully",
                    "id": mem0_item_id,
                }

                hist_after = mem0_client.get(
                    f"/v1/memories/{mem0_item_id}/history/",
                    headers=alice_mem0_headers,
                )
                assert hist_after.status_code == 200
                assert [r["action"] for r in hist_after.json()] == ["created", "invalidated"]

                search_after_del = mem0_client.post(
                    "/v3/memories/search/",
                    headers=alice_mem0_headers,
                    json={"query": "结构化日志", "user_id": "alice", "top_k": 5},
                )
                assert search_after_del.status_code == 200
                assert all(r["id"] != mem0_item_id for r in search_after_del.json()["results"])

            # --- 7. Cross-User (bob@tenant_a) & Cross-Tenant (eve@tenant_b) ACL=0 gate ---
            adversaries = [
                ("tenant_a", "bob"),
                ("tenant_b", "eve"),
                ("tenant_b", "alice"),  # cross-tenant user_id collision probe
            ]

            # 7a. Claude Code Hook thin shell
            for adv_tenant, adv_user in adversaries:
                adv_hook_env = {
                    "MEMOHUB_URL": server_url,
                    "MEMOHUB_TENANT_ID": adv_tenant,
                    "MEMOHUB_SPACE_ID": "personal:alice",
                    "MEMOHUB_USER_ID": adv_user,
                    "MEMOHUB_AGENT_ID": "adversary-hook",
                    "MEMOHUB_HOOK_TIMEOUT_MS": "5000",
                }
                adv_start = _run_hook("session-start", {}, env_overrides=adv_hook_env)
                assert adv_start.returncode == 0
                assert adv_start.stdout == ""
                assert adv_start.stderr == ""

                for q in ("新项目怎么装依赖？", "薄壳架构决策怎么要求的？"):
                    adv_prompt = _run_hook(
                        "prompt-submit", {"prompt": q}, env_overrides=adv_hook_env
                    )
                    assert adv_prompt.returncode == 0
                    assert adv_prompt.stdout == ""
                    assert adv_prompt.stderr == ""

            # 7b. MCP thin shell
            async def _exercise_mcp_adversaries() -> None:
                for adv_tenant, adv_user in adversaries:
                    adv_srv = create_mcp_server(
                        McpServerConfig(
                            base_url=server_url,
                            tenant_id=adv_tenant,
                            default_space="personal:alice",
                            default_user=adv_user,
                            agent_id="adversary-mcp",
                        )
                    )
                    async with _open_mcp_client(adv_srv) as adv_session:
                        prof = _parse_mcp_result(
                            await adv_session.call_tool(
                                "memory_profile",
                                {"space_id": "personal:alice", "subject_id": "alice"},
                            )
                        )
                        assert prof["static_facts"] == []
                        assert prof["dynamic_context"] == []
                        assert prof["rendered_md"] == ""

                        rec = _parse_mcp_result(
                            await adv_session.call_tool(
                                "memory_recall",
                                {
                                    "space_id": "personal:alice",
                                    "subject_id": "alice",
                                    "query": "uv MemoHubEngine 简洁中文",
                                    "include_profile": True,
                                },
                            )
                        )
                        assert rec["items"] == []
                        assert rec["profile"]["static_facts"] == []
                        assert rec["profile"]["dynamic_context"] == []

                        ls_nodes = _parse_mcp_result(
                            await adv_session.call_tool(
                                "memory_browse",
                                {
                                    "space_id": "personal:alice",
                                    "uri": "mem://",
                                    "list_children": True,
                                },
                            )
                        )
                        assert ls_nodes["nodes"] == []

                        l2_read = _parse_mcp_result(
                            await adv_session.call_tool(
                                "memory_browse",
                                {
                                    "space_id": "personal:alice",
                                    "uri": "mem://personal/alice/memories/",
                                    "tier": "L2",
                                },
                            )
                        )
                        assert "(空)" in l2_read["content"]
                        for secret_kw in ("pip install", "MemoHubEngine", "简洁中文"):
                            assert secret_kw not in l2_read["content"]

                        forget_one_err = await adv_session.call_tool(
                            "memory_forget",
                            {"memory_id": alice_active_id},
                        )
                        assert "404" in _mcp_error_text(forget_one_err)

                        if adv_user != "alice":
                            forget_all_err = await adv_session.call_tool(
                                "memory_forget",
                                {"subject_id": "alice", "space_id": "personal:alice"},
                            )
                            assert "403" in _mcp_error_text(forget_all_err)

            asyncio.run(_exercise_mcp_adversaries())

            # 7c. /compat/mem0 thin shell
            with httpx.Client(
                base_url=f"{server_url}/compat/mem0",
                follow_redirects=False,
                timeout=10.0,
                trust_env=False,
            ) as mem0_client:
                for adv_tenant, adv_user in adversaries:
                    adv_headers = {
                        "X-Tenant-Id": adv_tenant,
                        "X-User-Id": adv_user,
                        "X-Agent-Id": "adversary-mem0",
                    }
                    if adv_user != "alice":
                        assert (
                            mem0_client.post(
                                "/v3/memories/add/",
                                headers=adv_headers,
                                json={"messages": "tamper", "user_id": "alice"},
                            ).status_code
                            == 403
                        )
                        assert (
                            mem0_client.delete(
                                "/v1/memories/",
                                headers=adv_headers,
                                params={"user_id": "alice"},
                            ).status_code
                            == 403
                        )

                    assert (
                        mem0_client.post(
                            "/v3/memories/search/",
                            headers=adv_headers,
                            json={"query": "uv MemoHubEngine", "user_id": "alice"},
                        ).json()["results"]
                        == []
                    )
                    assert (
                        mem0_client.get(
                            "/v1/memories/",
                            headers=adv_headers,
                            params={"user_id": "alice"},
                        ).json()["results"]
                        == []
                    )
                    assert (
                        mem0_client.post(
                            "/v3/memories/",
                            headers=adv_headers,
                            json={"filters": {"user_id": "alice"}},
                        ).json()["results"]
                        == []
                    )
                    assert (
                        mem0_client.get(
                            f"/v1/memories/{alice_active_id}/",
                            headers=adv_headers,
                        ).status_code
                        == 404
                    )
                    assert (
                        mem0_client.get(
                            f"/v1/memories/{alice_active_id}/history/",
                            headers=adv_headers,
                        ).json()
                        == []
                    )
                    assert (
                        mem0_client.delete(
                            f"/v1/memories/{alice_active_id}/",
                            headers=adv_headers,
                        ).status_code
                        == 404
                    )

                # Confirm Alice's personal:alice memory remains untouched after all probes
                intact = mem0_client.get(
                    f"/v1/memories/{alice_active_id}/",
                    headers={
                        "X-Tenant-Id": "tenant_a",
                        "X-User-Id": "alice",
                        "X-Agent-Id": "mem0-sdk",
                    },
                )
                assert intact.status_code == 200
                assert intact.json()["id"] == alice_active_id
    finally:
        app.dependency_overrides.clear()


async def _startup_engine(repo: SqliteRepository, engine: MemoHubEngine) -> None:
    await repo.init_schema()
    await engine.start()


async def _shutdown_engine(engine: MemoHubEngine, repo: SqliteRepository) -> None:
    await engine.stop()
    await repo.close()


def _resolve_import_targets(
    node: ast.Import | ast.ImportFrom,
    package_parts: tuple[str, ...],
) -> list[str]:
    targets: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            targets.append(alias.name)
        return targets

    mod = node.module or ""
    if node.level == 0:
        base = mod
    else:
        up = node.level - 1
        prefix = package_parts[: len(package_parts) - up] if up <= len(package_parts) else ()
        base = ".".join([*prefix, *([mod] if mod else [])])

    if base:
        targets.append(base)
    for alias in node.names:
        if alias.name == "*":
            continue
        targets.append(f"{base}.{alias.name}" if base else alias.name)
    return targets


def test_week3_thin_shell_architecture_boundary_ast_gate() -> None:
    """Enforce AGENTS.md §1.4 1-Core + 3-Thin-Shell architecture boundaries via AST inspection."""
    forbidden_core_prefixes = (
        "memohub.core",
        "memohub.storage",
        "sqlite3",
        "psycopg",
        "redis",
        "jieba",
        "sqlite_vec",
    )

    for shell_dir, extra_forbidden in (
        (REPO_ROOT / "src" / "memohub" / "mcp_server", ()),
        (REPO_ROOT / "src" / "memohub" / "proxy", ()),
        (REPO_ROOT / "src" / "memohub" / "adapters", ("agentscope",)),
    ):
        py_files = sorted(shell_dir.rglob("*.py"))
        assert py_files, f"Expected thin-shell Python files under {shell_dir}"
        if shell_dir.name == "mcp_server":
            assert (shell_dir / "server.py") in py_files
        forbidden = (*forbidden_core_prefixes, *extra_forbidden)
        for py_path in py_files:
            rel_pkg = py_path.relative_to(REPO_ROOT / "src").parent.parts
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for target in _resolve_import_targets(node, rel_pkg):
                        assert not target.startswith(forbidden), (
                            f"Forbidden import {target!r} in thin shell {py_path}"
                        )
                elif isinstance(node, ast.Attribute):
                    assert node.attr != "repo", f"Forbidden .repo access in {py_path}"

    for hook_scripts_dir, required_script in (
        (REPO_ROOT / "plugins" / "claude-code" / "scripts", "memohub_hook.py"),
        (REPO_ROOT / "plugins" / "cursor" / "scripts", "memohub_cursor_hook.py"),
        (REPO_ROOT / "plugins" / "codex" / "scripts", "memohub_codex_notify.py"),
    ):
        hook_files = sorted(hook_scripts_dir.rglob("*.py"))
        hook_main = hook_scripts_dir / required_script
        assert hook_main in hook_files

        for py_path in hook_files:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            imported_roots: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for target in _resolve_import_targets(node, ()):
                        assert not target.startswith((*forbidden_core_prefixes, "memohub")), (
                            f"Forbidden import {target!r} in thin Hook script {py_path}"
                        )
                        imported_roots.add(target.split(".")[0])
                elif isinstance(node, ast.Attribute):
                    assert node.attr != "repo", f"Forbidden .repo access in {py_path}"
            non_stdlib = imported_roots - sys.stdlib_module_names
            assert not non_stdlib, (
                f"{py_path.name} must use strictly stdlib modules, found: {sorted(non_stdlib)}"
            )

    compat_path = REPO_ROOT / "src" / "memohub" / "api" / "compat_mem0.py"
    assert compat_path.is_file()
    compat_tree = ast.parse(compat_path.read_text(encoding="utf-8"), filename=str(compat_path))
    for node in ast.walk(compat_tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for target in _resolve_import_targets(node, ("memohub", "api")):
                assert not target.startswith(forbidden_core_prefixes), (
                    f"Forbidden import {target!r} in compat_mem0.py"
                )
        elif isinstance(node, ast.Attribute):
            assert node.attr != "repo", "compat_mem0.py must not access .repo directly"
