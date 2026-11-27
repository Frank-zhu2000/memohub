"""Week 4 Task 4 TDD tests: deferred minor hardening, concurrent stress & Personal/Team pilot."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import math
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

import memohub.api.app as app_module
from memohub.api.app import app, get_engine, get_request_context
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import InvalidInputError
from memohub.mcp_server import server as mcp_server_mod
from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractedFact,
    ExtractionResult,
    FactType,
    MemoryItem,
    ProfileUpdateRequest,
    RecallRequest,
    RequestContext,
    RetainRequest,
    SpaceKind,
    SpaceRecord,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed
from tests.test_week2_acceptance import _header_request_context

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT_PATH = REPO_ROOT / "plugins" / "claude-code" / "scripts" / "memohub_hook.py"
logger = logging.getLogger(__name__)


def _load_hook_module() -> Any:
    spec = importlib.util.spec_from_file_location("memohub_hook_under_test", HOOK_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_hook_subprocess(
    action: str,
    stdin_payload: dict[str, Any],
    *,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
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
    if env_overrides:
        env.update(env_overrides)

    return subprocess.run(
        [sys.executable, "-X", "utf8", str(HOOK_SCRIPT_PATH), action],
        input=json.dumps(stdin_payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )


def _pilot_extractor(text: str, _existing: list[tuple[int, str]]) -> ExtractionResult:
    """Deterministic bilingual extractor for pilot & stress tests."""
    add: list[ExtractedFact] = []
    static_facts: list[str] = []
    dynamic_context: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "编码偏好：" in line:
            val = line.split("编码偏好：", 1)[1].strip()
            add.append(
                ExtractedFact(
                    text=f"编码偏好：{val}",
                    summary_l0=f"编码偏好：{val[:40]}",
                    fact_type=FactType.PREFERENCE,
                    uri_subpath="preferences",
                    confidence=0.95,
                )
            )
            static_facts.append(f"编码偏好：{val}")
        elif "当前任务：" in line:
            val = line.split("当前任务：", 1)[1].strip()
            add.append(
                ExtractedFact(
                    text=f"当前任务：{val}",
                    summary_l0=f"当前任务：{val[:40]}",
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="experiences",
                    confidence=0.90,
                )
            )
            dynamic_context.append(f"当前任务：{val}")
        elif "团队规范：" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0=line[:48],
                    fact_type=FactType.PROCEDURE,
                    uri_subpath="conventions",
                    confidence=0.96,
                )
            )
        elif "P0 事故：" in line:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0=line[:48],
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="incidents",
                    confidence=0.98,
                )
            )
        else:
            add.append(
                ExtractedFact(
                    text=line,
                    summary_l0=line[:60],
                    fact_type=FactType.EXPERIENCE,
                    uri_subpath="experiences",
                    confidence=0.88,
                )
            )

    return ExtractionResult(
        add=add,
        profile_static=static_facts,
        profile_dynamic=dynamic_context,
    )


def _build_engine(
    tmp_path: Path,
    *,
    mode: str = "personal",
    api_key: str = "",
    buffer_turns: int = 10,
    enable_local_md: bool = True,
    extractor: Callable[[str, list[tuple[int, str]]], ExtractionResult] | None = _pilot_extractor,
) -> tuple[MemoHubEngine, SqliteRepository, Path]:
    export_dir = tmp_path / "md_export"
    cfg = Settings(
        _env_file=None,
        mode=mode,
        api_key=api_key,
        embedding_dim=16,
        buffer_turns=buffer_turns,
        buffer_flush_interval_s=30.0,
        recall_timeout_ms=500,
        md_export_dir=str(export_dir),
        enable_md_projection=enable_local_md,
    )
    repo = SqliteRepository(str(tmp_path / "memohub.db"), embedding_dim=16)
    router = FakeModelRouter(dim=16, extractor=extractor)
    projector = UriProjector(str(export_dir), enable_local_md=enable_local_md)
    engine = MemoHubEngine(cfg, repo, WriteGuard(block_prompt_injection=True), router, projector)
    return engine, repo, export_dir


@asynccontextmanager
async def _open_mcp_client(mcp_srv: Any) -> AsyncIterator[ClientSession]:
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


def _percentile_ms(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    idx = max(0, math.ceil(pct * len(ordered)) - 1)
    return ordered[idx]


def test_shared_space_mem0_search_pushes_user_and_agent_filters_before_top_k(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared team:eng Mem0 search pushes user_id/agent_id to SQL before top_k with ACL intact."""
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    engine, repo, _ = _build_engine(tmp_path, mode="personal", enable_local_md=False)
    asyncio.run(repo.init_schema())

    alice_ctx = RequestContext(
        tenant_id="t_shared", user_id="alice", agent_id="claude", roles=["member"]
    )
    bob_ctx = RequestContext(
        tenant_id="t_shared", user_id="bob", agent_id="bob-agent", roles=["member"]
    )

    async def _seed_shared_space() -> None:
        await repo.ensure_space(
            alice_ctx,
            SpaceRecord(
                id="team:eng",
                tenant_id="t_shared",
                kind=SpaceKind.TEAM,
                owner_id="alice",
            ),
        )
        await repo.grant_acl(
            alice_ctx,
            AclEntry(
                id="acl_bob_team_eng",
                tenant_id="t_shared",
                space_id="team:eng",
                resource_uri_prefix="mem://team/eng/",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        q_vec = deterministic_embed("团队工程规范", 16)
        other_vec = [0.0, 1.0] + [0.0] * 14

        # 10 high-similarity TEAM items authored by bob (would starve top_k=2 without SQL pushdown)
        for i in range(10):
            bob_item = MemoryItem(
                id=f"mem_bob_{i}",
                tenant_id="t_shared",
                space_id="team:eng",
                user_id="bob",
                agent_id="bob-agent",
                visibility=Visibility.TEAM,
                uri_path=f"mem://team/eng/conventions/bob_{i}.md",
                fact_type=FactType.PROCEDURE,
                text=f"团队工程规范：Bob 共享规则 {i}",
                content_hash=f"hbob_{i}",
                confidence=0.95,
            )
            await repo.upsert_memory(bob_ctx, bob_item, q_vec)

        # 2 TEAM items authored by alice on distinct agents + 1 PRIVATE secret authored by alice
        alice_claude = MemoryItem(
            id="mem_alice_claude",
            tenant_id="t_shared",
            space_id="team:eng",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.TEAM,
            uri_path="mem://team/eng/conventions/alice_claude.md",
            fact_type=FactType.PROCEDURE,
            text="团队工程规范：Alice Claude 共享条目",
            content_hash="halice_claude",
            confidence=0.92,
        )
        alice_codex = MemoryItem(
            id="mem_alice_codex",
            tenant_id="t_shared",
            space_id="team:eng",
            user_id="alice",
            agent_id="codex",
            visibility=Visibility.TEAM,
            uri_path="mem://team/eng/conventions/alice_codex.md",
            fact_type=FactType.PROCEDURE,
            text="团队工程规范：Alice Codex 共享条目",
            content_hash="halice_codex",
            confidence=0.92,
        )
        alice_private = MemoryItem(
            id="mem_alice_private",
            tenant_id="t_shared",
            space_id="team:eng",
            user_id="alice",
            agent_id="claude",
            visibility=Visibility.PRIVATE,
            uri_path="mem://team/eng/private/alice_secret.md",
            fact_type=FactType.EXPERIENCE,
            text="团队工程规范：ALICE_PRIVATE_NO_LEAK",
            content_hash="halice_priv",
            confidence=0.99,
        )
        await repo.upsert_memory(alice_ctx, alice_claude, other_vec)
        await repo.upsert_memory(alice_ctx, alice_codex, other_vec)
        await repo.upsert_memory(alice_ctx, alice_private, q_vec)

    asyncio.run(_seed_shared_space())

    alice_headers = {
        "X-Tenant-Id": "t_shared",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "member",
    }
    bob_headers = {
        "X-Tenant-Id": "t_shared",
        "X-User-Id": "bob",
        "X-Agent-Id": "bob-agent",
        "X-Roles": "member",
    }

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # 1. filters={"user_id": "alice"}, top_k=2 returns Alice's 2 TEAM items accurately
                #    (NOT starved by Bob's 10 closer items!)
                resp_alice_2 = client.post(
                    "/compat/mem0/v3/memories/search/",
                    headers=bob_headers,
                    json={
                        "query": "团队工程规范",
                        "space_id": "team:eng",
                        "filters": {"user_id": "alice"},
                        "top_k": 2,
                    },
                )
                assert resp_alice_2.status_code == 200
                hits = resp_alice_2.json()["results"]
                assert {item["id"] for item in hits} == {"mem_alice_claude", "mem_alice_codex"}
                assert all(item["user_id"] == "alice" for item in hits)

                # 2. Combined AND user_id + agent_id pushdown with top_k=1 returns exact match
                resp_codex_1 = client.post(
                    "/compat/mem0/v3/memories/search/",
                    headers=alice_headers,
                    json={
                        "query": "团队工程规范",
                        "space_id": "team:eng",
                        "filters": {"AND": [{"user_id": "alice"}, {"agent_id": "codex"}]},
                        "top_k": 1,
                    },
                )
                assert resp_codex_1.status_code == 200
                codex_hits = resp_codex_1.json()["results"]
                assert [item["id"] for item in codex_hits] == ["mem_alice_codex"]

                # 3. Bob filtering by user_id="alice" with top_k=10 NEVER leaks Alice's PRIVATE item
                resp_bob_acl = client.post(
                    "/compat/mem0/v3/memories/search/",
                    headers=bob_headers,
                    json={
                        "query": "团队工程规范",
                        "space_id": "team:eng",
                        "filters": {"user_id": "alice"},
                        "top_k": 10,
                    },
                )
                assert resp_bob_acl.status_code == 200
                bob_ids = {item["id"] for item in resp_bob_acl.json()["results"]}
                assert bob_ids == {"mem_alice_claude", "mem_alice_codex"}
                assert "mem_alice_private" not in bob_ids
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


async def test_hardened_mcp_hook_and_projector_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify hardened MCP env/non-JSON/secret redaction, hook scheme/tail/stderr, and projector."""
    # 1. MCP Server: whitespace-only numeric env vars fall back cleanly; padded numbers parse
    monkeypatch.setenv("MEMOHUB_MCP_PORT", "   ")
    monkeypatch.setenv("MEMOHUB_MCP_TIMEOUT_S", " \t  ")
    cfg_ws = mcp_server_mod.McpServerConfig.from_env()
    assert cfg_ws.port == 8766
    assert cfg_ws.timeout_s == 8.0

    monkeypatch.setenv("MEMOHUB_MCP_PORT", " 9123 ")
    monkeypatch.setenv("MEMOHUB_MCP_TIMEOUT_S", " 12.5 ")
    cfg_padded = mcp_server_mod.McpServerConfig.from_env()
    assert cfg_padded.port == 9123
    assert cfg_padded.timeout_s == 12.5

    # 2. MCP Server: non-JSON 200 response from Core surfaces MemoHubToolError & redacts api_key
    secret_key = "mcp-secret-xyz"
    cfg_html = mcp_server_mod.McpServerConfig(
        base_url="http://memohub-bad-json",
        api_key=secret_key,
        tenant_id="local",
        default_space="personal:alice",
        default_user=secret_key,
    )

    def _html_client(_timeout: float) -> httpx.AsyncClient:
        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="<html><body>502 proxy html</body></html>",
                headers={"content-type": "text/html"},
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    html_srv = mcp_server_mod.create_mcp_server(cfg_html, client_factory=_html_client)
    async with _open_mcp_client(html_srv) as session:
        bad_json_res = await session.call_tool("memory_profile", {})
        assert bad_json_res.is_error is True
        err_text = "\n".join(getattr(b, "text", str(b)) for b in bad_json_res.content)
        assert "invalid JSON" in err_text
        assert secret_key not in err_text
        assert "[REDACTED]" in err_text

    # Transport error also redacts config.api_key if present in path
    def _transport_fail_client(_timeout: float) -> httpx.AsyncClient:
        def _boom(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        return httpx.AsyncClient(transport=httpx.MockTransport(_boom))

    fail_srv = mcp_server_mod.create_mcp_server(cfg_html, client_factory=_transport_fail_client)
    async with _open_mcp_client(fail_srv) as session:
        net_res = await session.call_tool("memory_profile", {})
        assert net_res.is_error is True
        net_text = "\n".join(getattr(b, "text", str(b)) for b in net_res.content)
        assert "ConnectError" in net_text
        assert secret_key not in net_text
        assert "[REDACTED]" in net_text

    # 3. Claude Code Hook: _configure_stdio includes sys.stderr
    hook_mod = _load_hook_module()

    class _DummyStream:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def reconfigure(self, **kwargs: str) -> None:
            self.calls.append(kwargs)

    d_in, d_out, d_err = _DummyStream(), _DummyStream(), _DummyStream()
    with monkeypatch.context() as mp:
        mp.setattr(hook_mod.sys, "stdin", d_in)
        mp.setattr(hook_mod.sys, "stdout", d_out)
        mp.setattr(hook_mod.sys, "stderr", d_err)
        hook_mod._configure_stdio()
    assert d_in.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert d_out.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert d_err.calls == [{"encoding": "utf-8", "errors": "replace"}]

    # 4. Claude Code Hook: file:// and ftp:// MEMOHUB_URL rejected cleanly (Fail-Open exit 0)
    for bad_url in ("file:///etc/passwd", "ftp://example.com:21"):
        with pytest.raises(ValueError, match="Unsupported MEMOHUB_URL scheme"):
            hook_mod._http_json(
                {
                    "base_url": bad_url,
                    "tenant_id": "local",
                    "user_id": "owner",
                    "agent_id": "claude-code",
                    "api_key": "",
                    "timeout_s": 1.0,
                },
                "GET",
                "/health",
            )
    proc_file_scheme = _run_hook_subprocess(
        "session-start",
        {},
        env_overrides={"MEMOHUB_URL": "file:///etc/passwd"},
    )
    assert proc_file_scheme.returncode == 0
    assert proc_file_scheme.stdout == ""
    assert proc_file_scheme.stderr == ""

    proc_file_debug = _run_hook_subprocess(
        "session-start",
        {},
        env_overrides={"MEMOHUB_URL": "file:///etc/passwd", "MEMOHUB_HOOK_DEBUG": "1"},
    )
    assert proc_file_debug.returncode == 0
    assert proc_file_debug.stdout == ""
    assert "Unsupported MEMOHUB_URL scheme" in proc_file_debug.stderr

    # 5. Claude Code Hook: 500-turn JSONL transcript bounded cleanly via rolling tail
    cn_dir = tmp_path / "中文日志目录"
    cn_dir.mkdir(parents=True)
    transcript_file = cn_dir / "session_500.jsonl"
    lines = [
        json.dumps(
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"轮次-{i:03d}: 内容片段"},
            ensure_ascii=False,
        )
        for i in range(500)
    ]
    transcript_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tail = hook_mod._read_transcript_tail(str(transcript_file), max_chars=240)
    assert 0 < len(tail) <= 240
    assert "轮次-499" in tail
    assert "轮次-000" not in tail
    assert "轮次-250" not in tail
    assert hook_mod._read_transcript_tail(str(transcript_file), max_chars=0) == ""

    # Oversized single last turn truncates cleanly to max_chars
    oversized_file = cn_dir / "oversized.jsonl"
    oversized_file.write_text(
        json.dumps({"role": "user", "content": "甲" * 300}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    oversized_tail = hook_mod._read_transcript_tail(str(oversized_file), max_chars=40)
    assert len(oversized_tail) == 40
    assert oversized_tail.startswith("user: ")

    # 6. UriProjector._safe_personal_dir rejects ASCII control characters (< 32)
    projector = UriProjector(str(tmp_path / "md"), enable_local_md=True)
    for bad_subject in ("alice\x07", "alice\n", "alice\r", "alice\t", "alice\x1f", "alice\x00"):
        with pytest.raises(InvalidInputError):
            projector._safe_personal_dir(bad_subject)


async def test_100_turn_bilingual_burst_and_concurrent_read_write_stress(tmp_path: Path) -> None:
    """Ingest 100 bilingual turns with duplicates, then run concurrent read/write stress."""
    cn_root = tmp_path / "并发压测_中文路径"
    cn_root.mkdir(parents=True)
    engine, repo, _ = _build_engine(
        cn_root,
        mode="personal",
        buffer_turns=5,
        enable_local_md=True,
    )
    await repo.init_schema()
    await engine.start()

    alice = RequestContext(
        tenant_id="t_stress", user_id="alice", agent_id="claude", roles=["member"]
    )
    bob = RequestContext(tenant_id="t_stress", user_id="bob", agent_id="codex", roles=["member"])
    now = datetime.now(UTC)

    try:
        # 1. 100-turn bilingual burst (60 unique + 20 L0 exact dups + 20 L1 whitespace/case dups)
        unique_turns = [
            (
                f"压测中文条目 {i:02d}：项目统一使用 uv 和 ruff"
                if i % 2 == 0
                else f"Stress English entry {i:02d}: SQLite WAL supports concurrent reads"
            )
            for i in range(60)
        ]
        for start in range(0, 60, 20):
            await asyncio.gather(
                *[
                    engine.retain(
                        alice,
                        "personal:alice",
                        RetainRequest(content=text, visibility=Visibility.PRIVATE),
                    )
                    for text in unique_turns[start : start + 20]
                ]
            )
        await engine.flush_buffer(alice, "personal:alice", "alice")

        # 20 exact L0 duplicates
        l0_dups = await asyncio.gather(
            *[
                engine.retain(
                    alice,
                    "personal:alice",
                    RetainRequest(content=text, visibility=Visibility.PRIVATE),
                )
                for text in unique_turns[:20]
            ]
        )
        assert all(res.deduplicated is True for res in l0_dups)

        # 20 L1 whitespace/case duplicates (pass L0 dedup, caught by L1 MD5 reinforcement)
        l1_variants = [
            f"  {text.upper()}   " if i % 2 == 1 else f"  {text.replace(' uv ', '   uv   ')}  "
            for i, text in enumerate(unique_turns[:20])
        ]
        await asyncio.gather(
            *[
                engine.retain(
                    alice,
                    "personal:alice",
                    RetainRequest(content=text, visibility=Visibility.PRIVATE),
                )
                for text in l1_variants
            ]
        )
        await engine.flush_buffer(alice, "personal:alice", "alice")

        alice_personal_items = await repo.list_by_uri(alice, "personal:alice", "mem://")
        assert len(alice_personal_items) == 60
        assert sum(1 for item in alice_personal_items if item.proof_count >= 2) == 20

        # 2. Prepare shared team:stress space + profiles + private secrets + throwaway items
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="team:stress", tenant_id="t_stress", kind=SpaceKind.TEAM, owner_id="alice"
            ),
        )
        await repo.grant_acl(
            alice,
            AclEntry(
                id="acl_stress_bob_write",
                tenant_id="t_stress",
                space_id="team:stress",
                resource_uri_prefix="mem://team/stress/",
                principal_id="bob",
                permission=AclPermission.WRITE,
            ),
        )
        await engine.update_profile(
            alice,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(
                static_facts=["常驻北京", "偏好 Python 与 uv"],
                dynamic_context=["执行并发压测"],
                merge=False,
            ),
        )
        await engine.update_profile(
            bob,
            "personal:bob",
            "bob",
            ProfileUpdateRequest(
                static_facts=["常驻上海", "偏好 Go 与 Rust"],
                dynamic_context=["验证多租户隔离"],
                merge=False,
            ),
        )

        seed_items = [
            MemoryItem(
                id="stress_alice_priv",
                tenant_id="t_stress",
                space_id="team:stress",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.PRIVATE,
                uri_path="mem://team/stress/private/alice.md",
                text="ALICE_PRIVATE_STRESS_ALPHA 机密薪资",
                content_hash="hs_apriv",
            ),
            MemoryItem(
                id="stress_bob_priv",
                tenant_id="t_stress",
                space_id="team:stress",
                user_id="bob",
                agent_id="codex",
                visibility=Visibility.PRIVATE,
                uri_path="mem://team/stress/private/bob.md",
                text="BOB_PRIVATE_STRESS_BETA 机密绩效",
                content_hash="hs_bpriv",
            ),
            MemoryItem(
                id="stress_team_shared",
                tenant_id="t_stress",
                space_id="team:stress",
                user_id="alice",
                agent_id="claude",
                visibility=Visibility.TEAM,
                uri_path="mem://team/stress/shared/norm.md",
                text="团队压测规范：并发读写零锁死",
                content_hash="hs_team",
            ),
            *[
                MemoryItem(
                    id=f"stress_inv_{idx}",
                    tenant_id="t_stress",
                    space_id="team:stress",
                    user_id="alice" if idx < 2 else "bob",
                    agent_id="claude" if idx < 2 else "codex",
                    visibility=Visibility.TEAM,
                    uri_path=f"mem://team/stress/shared/inv_{idx}.md",
                    text=f"待失效并发条目 {idx}",
                    content_hash=f"hs_inv_{idx}",
                )
                for idx in range(4)
            ],
        ]
        for item in seed_items:
            owner_ctx = alice if item.user_id == "alice" else bob
            await repo.upsert_memory(owner_ctx, item, deterministic_embed(item.text, 16))

        # Warm up profile & recall once
        await engine.get_profile(alice, "personal:alice", "alice")
        await engine.recall(
            alice,
            "team:stress",
            RecallRequest(query="团队压测规范", budget_tokens=512, include_profile=False),
        )

        # 3. Run 40 concurrent get_profile + 30 concurrent recall + concurrent writes/invalidations
        profile_latencies_ms: list[float] = []
        recall_latencies_ms: list[float] = []

        async def _timed_profile(ctx: RequestContext, sp: str, subj: str) -> None:
            t0 = time.perf_counter()
            prof = await engine.get_profile(ctx, sp, subj)
            profile_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert prof.subject_id == subj

        async def _timed_recall(ctx: RequestContext, sp: str, query: str, forbidden: str) -> None:
            t0 = time.perf_counter()
            resp = await engine.recall(
                ctx,
                sp,
                RecallRequest(query=query, budget_tokens=512, top_k=10, include_profile=False),
            )
            recall_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert resp.degraded is False
            for it in resp.items:
                assert forbidden not in it.text

        async def _concurrent_write(idx: int) -> None:
            ctx = alice if idx % 2 == 0 else bob
            await engine.retain(
                ctx,
                "team:stress",
                RetainRequest(
                    content=f"并发写入条目 {idx}: uv ruff team stress",
                    visibility=Visibility.TEAM,
                ),
            )

        async def _concurrent_invalidate(idx: int) -> None:
            ctx = alice if idx < 2 else bob
            ok = await engine.invalidate(ctx, f"stress_inv_{idx}", now, f"stress_inv_{idx}")
            assert ok is True

        profile_tasks = [
            _timed_profile(
                alice if i % 2 == 0 else bob,
                "personal:alice" if i % 2 == 0 else "personal:bob",
                "alice" if i % 2 == 0 else "bob",
            )
            for i in range(40)
        ]
        recall_tasks = [
            _timed_recall(
                alice if i % 2 == 0 else bob,
                "team:stress",
                "ALICE_PRIVATE_STRESS_ALPHA" if i % 2 == 1 else "BOB_PRIVATE_STRESS_BETA",
                "BOB_PRIVATE_STRESS_BETA" if i % 2 == 0 else "ALICE_PRIVATE_STRESS_ALPHA",
            )
            for i in range(30)
        ]
        write_tasks = [_concurrent_write(i) for i in range(10)]
        inv_tasks = [_concurrent_invalidate(i) for i in range(4)]

        # Interleave writes/invalidations/recalls/profiles so threshold flushes overlap reads
        tasks = []
        for i in range(40):
            if i < len(write_tasks):
                tasks.append(write_tasks[i])
            if i < len(inv_tasks):
                tasks.append(inv_tasks[i])
            if i < len(recall_tasks):
                tasks.append(recall_tasks[i])
            tasks.append(profile_tasks[i])

        await asyncio.gather(*tasks)
        await engine.flush_buffer(alice, "team:stress", "alice")
        await engine.flush_buffer(bob, "team:stress", "bob")

        profile_p50_ms = _percentile_ms(profile_latencies_ms, 0.50)
        profile_p95_ms = _percentile_ms(profile_latencies_ms, 0.95)
        recall_p50_ms = _percentile_ms(recall_latencies_ms, 0.50)
        recall_p95_ms = _percentile_ms(recall_latencies_ms, 0.95)

        logger.info(
            "Concurrent stress get_profile (n=%d): p50=%.2fms p95=%.2fms max=%.2fms",
            len(profile_latencies_ms),
            profile_p50_ms,
            profile_p95_ms,
            max(profile_latencies_ms),
        )
        logger.info(
            "Concurrent stress recall (n=%d): p50=%.2fms p95=%.2fms max=%.2fms",
            len(recall_latencies_ms),
            recall_p50_ms,
            recall_p95_ms,
            max(recall_latencies_ms),
        )

        assert profile_p95_ms < 50.0, (
            f"Concurrent get_profile P95={profile_p95_ms:.2f}ms (P50={profile_p50_ms:.2f}ms)"
        )
        assert recall_p95_ms < 500.0, (
            f"Concurrent recall P95={recall_p95_ms:.2f}ms (P50={recall_p50_ms:.2f}ms)"
        )
    finally:
        await engine.stop()
        await repo.close()


def test_personal_and_team_end_to_end_pilot_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise full Personal -> MD projection/sync -> Team ACL -> Mem0 -> GDPR erasure pilot."""
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    engine, repo, export_dir = _build_engine(
        tmp_path, mode="personal", buffer_turns=10, enable_local_md=True
    )
    asyncio.run(repo.init_schema())

    alice_ctx = RequestContext(
        tenant_id="t_pilot", user_id="alice", agent_id="claude", roles=["member"]
    )
    boss_ctx = RequestContext(
        tenant_id="t_pilot", user_id="boss", agent_id="admin-cli", roles=["admin"]
    )

    alice_headers = {
        "X-Tenant-Id": "t_pilot",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "member",
    }
    bob_headers = {
        "X-Tenant-Id": "t_pilot",
        "X-User-Id": "bob",
        "X-Agent-Id": "codex",
        "X-Roles": "member",
    }
    boss_headers = {
        "X-Tenant-Id": "t_pilot",
        "X-User-Id": "boss",
        "X-Agent-Id": "admin-cli",
        "X-Roles": "admin",
    }

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # 1. Personal coding prefs -> retain -> flush -> local .md projection
                r_personal = client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={
                        "content": (
                            "编码偏好：Python 项目统一使用 uv 与 ruff\n"
                            "当前任务：完成 MemoHub Pilot 验收"
                        ),
                        "visibility": "private",
                    },
                )
                assert r_personal.status_code == 202
                flushed_p = client.portal.call(
                    engine.flush_buffer, alice_ctx, "personal:alice", "alice"
                )
                assert flushed_p == 2

                persona_path = export_dir / "personal" / "alice" / "persona.md"
                pref_md_path = (
                    export_dir / "personal" / "alice" / "memories" / "preference.md"
                )
                assert persona_path.is_file()
                assert pref_md_path.is_file()
                assert "Python 项目统一使用 uv 与 ruff" in persona_path.read_text(encoding="utf-8")

                # 2. Human edits persona.md with accidental PII -> validated write-back redacts PII
                edited = persona_path.read_text(encoding="utf-8").replace(
                    "## Static Facts",
                    "## Static Facts\n- 编码风格：严格类型注解\n- 紧急联系：13900139000",
                )
                persona_path.write_text(edited, encoding="utf-8")
                sync_resp = client.post(
                    "/v1/personal/md/sync",
                    headers=alice_headers,
                    json={"space_id": "personal:alice", "subject_id": "alice"},
                )
                assert sync_resp.status_code == 200
                sync_body = sync_resp.json()
                assert sync_body["pii_redacted"] is True
                assert "cn_mobile" in sync_body["matched_rules"]
                assert "编码风格：严格类型注解" in sync_body["profile"]["static_facts"]
                assert "13900139000" not in sync_body["profile"]["rendered_md"]
                assert "139****9000" in sync_body["profile"]["rendered_md"]
                assert "13900139000" not in persona_path.read_text(encoding="utf-8")

                # 3. Team team:eng conventions + restricted incident + 4-tier ACL
                r_conv = client.post(
                    "/v1/spaces/team:eng/retain",
                    headers=boss_headers,
                    json={
                        "content": "团队规范：Team 模式使用 PostgreSQL + FORCE RLS",
                        "visibility": "team",
                        "uri_hint": "mem://team/eng/conventions/pg_rls.md",
                    },
                )
                assert r_conv.status_code == 202
                assert (
                    client.portal.call(engine.flush_buffer, boss_ctx, "team:eng", "boss") == 1
                )
                r_inc = client.post(
                    "/v1/spaces/team:eng/retain",
                    headers=boss_headers,
                    json={
                        "content": "P0 事故：连接池耗尽导致超时",
                        "visibility": "restricted",
                        "uri_hint": "mem://team/eng/incidents/p0-2026.md",
                    },
                )
                assert r_inc.status_code == 202
                assert (
                    client.portal.call(engine.flush_buffer, boss_ctx, "team:eng", "boss") == 1
                )

                # Grant Alice conventions + incidents; Bob ONLY conventions/
                for principal, prefix in (
                    ("alice", "mem://team/eng/conventions/"),
                    ("alice", "mem://team/eng/incidents/"),
                    ("bob", "mem://team/eng/conventions/"),
                ):
                    acl_resp = client.post(
                        "/v1/spaces/team:eng/acl",
                        headers=boss_headers,
                        json={
                            "principal_id": principal,
                            "resource_uri_prefix": prefix,
                            "permission": "read",
                        },
                    )
                    assert acl_resp.status_code == 200

                alice_inc = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=alice_headers,
                    json={
                        "query": "连接池耗尽",
                        "uri_prefix": "mem://team/eng/incidents/",
                        "include_profile": False,
                    },
                )
                assert alice_inc.status_code == 200
                assert len(alice_inc.json()["items"]) == 1
                inc_id = alice_inc.json()["items"][0]["id"]

                bob_inc = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=bob_headers,
                    json={"query": "连接池耗尽", "include_profile": False},
                )
                assert bob_inc.status_code == 200
                assert all(it["id"] != inc_id for it in bob_inc.json()["items"])
                assert (
                    client.get(f"/v1/memories/{inc_id}", headers=bob_headers).status_code == 404
                )

                bob_conv = client.post(
                    "/v1/spaces/team:eng/recall",
                    headers=bob_headers,
                    json={"query": "FORCE RLS", "include_profile": False},
                )
                assert bob_conv.status_code == 200
                assert any("FORCE RLS" in it["text"] for it in bob_conv.json()["items"])

                alice_uri_l2 = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "team:eng",
                        "uri": "mem://team/eng/incidents/",
                        "tier": "L2",
                    },
                )
                assert alice_uri_l2.status_code == 200
                assert "连接池耗尽" in alice_uri_l2.json()["content"]

                bob_uri_l2 = client.get(
                    "/v1/uri/read",
                    headers=bob_headers,
                    params={
                        "space_id": "team:eng",
                        "uri": "mem://team/eng/incidents/",
                        "tier": "L2",
                    },
                )
                assert bob_uri_l2.status_code == 200
                assert "连接池耗尽" not in bob_uri_l2.json()["content"]

                # 4. Mem0 compat client shares personal/team memories with SQL-pushed filter
                mem0_add = client.post(
                    "/compat/mem0/v3/memories/add/",
                    headers=alice_headers,
                    json={
                        "messages": [{"role": "user", "content": "偏好：Mem0 SDK 统一走 /compat"}],
                        "user_id": "alice",
                    },
                )
                assert mem0_add.status_code == 200
                assert (
                    client.portal.call(
                        engine.flush_buffer, alice_ctx, "personal:alice", "alice"
                    )
                    == 1
                )

                mem0_search = client.post(
                    "/compat/mem0/v3/memories/search/",
                    headers=alice_headers,
                    json={
                        "query": "Mem0 SDK",
                        "filters": {"AND": [{"user_id": "alice"}, {"agent_id": "claude"}]},
                        "top_k": 5,
                    },
                )
                assert mem0_search.status_code == 200
                assert any("Mem0 SDK" in r["memory"] for r in mem0_search.json()["results"])

                # 5. Subject GDPR cascade erasure -> strictly 0 DB & 0 MD residue for Alice,
                #    while Boss's team:eng conventions & restricted incident remain intact.
                erase_resp = client.delete(
                    "/v1/subjects/alice/erasure",
                    headers=alice_headers,
                )
                assert erase_resp.status_code == 200
                erased = erase_resp.json()["erased"]
                assert erased["items"] == 3
                assert erased["profiles"] >= 1
                assert erased["md_files"] >= 4

                assert not (export_dir / "personal" / "alice").exists()
                assert (
                    client.post(
                        "/v1/spaces/personal:alice/recall",
                        headers=alice_headers,
                        json={"query": "uv", "include_profile": True},
                    ).json()["items"]
                    == []
                )
                assert (
                    client.get(
                        "/v1/spaces/personal:alice/profile/alice",
                        headers=alice_headers,
                    ).json()["static_facts"]
                    == []
                )

                # Verify SQLite memory_vec & memory_fts have 0 residue for alice
                assert repo._conn is not None
                vec_rem = repo._conn.execute(
                    "SELECT COUNT(*) FROM memory_vec WHERE tenant_id = 't_pilot' "
                    "AND space_id = 'personal:alice'"
                ).fetchone()[0]
                fts_rem = repo._conn.execute(
                    "SELECT COUNT(*) FROM memory_fts WHERE tenant_id = 't_pilot' "
                    "AND space_id = 'personal:alice'"
                ).fetchone()[0]
                assert vec_rem == 0
                assert fts_rem == 0

                # Boss's team:eng incident remains intact
                assert (
                    client.get(f"/v1/memories/{inc_id}", headers=boss_headers).status_code == 200
                )
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())
