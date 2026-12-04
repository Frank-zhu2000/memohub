"""v0.2 M3 Batch 1 TDD tests: Zero-code OpenAI/Anthropic LLM Proxy thin shell."""

from __future__ import annotations

import ast
import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from memohub.exceptions import ConfigurationError
from memohub.proxy import ProxyConfig, create_proxy_app
from memohub.proxy.protocol import (
    BoundedSseTextAccumulator,
    build_retain_content,
    extract_anthropic_response_text,
    extract_last_user_text,
    extract_openai_response_text,
    format_recall_context,
    inject_anthropic_context,
    inject_openai_context,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROXY_DIR = REPO_ROOT / "src" / "memohub" / "proxy"


async def _drain_background_tasks(app: Any, *, timeout_s: float = 2.0) -> None:
    """Wait until all tracked proxy background retain tasks settle."""
    deadline = time.monotonic() + timeout_s
    while True:
        tasks = list(getattr(app.state, "background_tasks", ()))
        if not tasks:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {len(tasks)} background tasks")
        await asyncio.wait(tasks, timeout=remaining)


class _ControlledAsyncByteStream(httpx.AsyncByteStream):
    """Async byte stream yielding chunks on demand to prove zero-buffering SSE passthrough."""

    def __init__(self, iterator_factory: Any) -> None:
        self._iterator_factory = iterator_factory
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._iterator_factory():
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


# ==================== 1. ProxyConfig & SSRF Upstream Validation ====================


def test_proxy_config_from_env_and_ssrf_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """ProxyConfig reads MEMOHUB_PROXY_* with MEMOHUB_* fallbacks and enforces SSRF allowlist."""
    for env_key in (
        "MEMOHUB_PROXY_HOST",
        "MEMOHUB_PROXY_PORT",
        "MEMOHUB_PROXY_MEMOHUB_URL",
        "MEMOHUB_PROXY_API_KEY",
        "MEMOHUB_PROXY_TENANT_ID",
        "MEMOHUB_PROXY_SPACE_ID",
        "MEMOHUB_PROXY_USER_ID",
        "MEMOHUB_PROXY_AGENT_ID",
        "MEMOHUB_PROXY_OPENAI_UPSTREAM",
        "MEMOHUB_PROXY_ANTHROPIC_UPSTREAM",
        "MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS",
        "MEMOHUB_PROXY_RECALL_TIMEOUT_MS",
        "MEMOHUB_PROXY_RECALL_BUDGET_TOKENS",
        "MEMOHUB_PROXY_RECALL_TOP_K",
        "MEMOHUB_PROXY_RETAIN_TIMEOUT_MS",
        "MEMOHUB_PROXY_RETAIN_MAX_CHARS",
        "MEMOHUB_PROXY_UPSTREAM_TIMEOUT_S",
        "MEMOHUB_PROXY_MIN_QUERY_LEN",
        "MEMOHUB_PROXY_DEBUG",
        "MEMOHUB_URL",
        "MEMOHUB_API_KEY",
        "MEMOHUB_TENANT_ID",
        "MEMOHUB_SPACE_ID",
        "MEMOHUB_USER_ID",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # Fallback to MEMOHUB_* env vars when MEMOHUB_PROXY_* is unset
    monkeypatch.setenv("MEMOHUB_URL", "http://127.0.0.1:8765/")
    monkeypatch.setenv("MEMOHUB_API_KEY", "mh-fallback-secret")
    monkeypatch.setenv("MEMOHUB_TENANT_ID", "t_team")
    monkeypatch.setenv("MEMOHUB_SPACE_ID", "team:eng")
    monkeypatch.setenv("MEMOHUB_USER_ID", "alice")
    monkeypatch.setenv(
        "MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS",
        " Api.OpenAI.com , api.anthropic.com , ",
    )
    monkeypatch.setenv("MEMOHUB_PROXY_DEBUG", "1")

    cfg = ProxyConfig.from_env()
    cfg.validate_upstreams()
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8767
    assert cfg.memohub_url == "http://127.0.0.1:8765"
    assert cfg.memohub_api_key == "mh-fallback-secret"
    assert cfg.tenant_id == "t_team"
    assert cfg.space_id == "team:eng"
    assert cfg.user_id == "alice"
    assert cfg.agent_id == "llm-proxy"
    assert cfg.openai_upstream == "https://api.openai.com/v1"
    assert cfg.anthropic_upstream == "https://api.anthropic.com"
    assert cfg.allowed_upstream_hosts == ("api.openai.com", "api.anthropic.com")
    assert cfg.recall_timeout_ms == 200
    assert cfg.debug is True

    # Non-allowlisted upstream host MUST raise ConfigurationError
    bad_openai = ProxyConfig(
        openai_upstream="https://evil.internal/v1",
        anthropic_upstream="https://api.anthropic.com",
        allowed_upstream_hosts=("api.openai.com", "api.anthropic.com"),
    )
    with pytest.raises(ConfigurationError, match="openai_upstream"):
        bad_openai.validate_upstreams()
    with pytest.raises(ConfigurationError):
        create_proxy_app(bad_openai)

    bad_anthropic = ProxyConfig(
        openai_upstream="https://api.openai.com/v1",
        anthropic_upstream="http://169.254.169.254/latest",
        allowed_upstream_hosts=("api.openai.com", "api.anthropic.com"),
    )
    with pytest.raises(ConfigurationError, match="anthropic_upstream"):
        bad_anthropic.validate_upstreams()

    # Invalid scheme, missing host, embedded userinfo (secret must not echo), invalid numeric bounds
    with pytest.raises(ConfigurationError):
        ProxyConfig(openai_upstream="file:///etc/passwd").validate_upstreams()
    with pytest.raises(ConfigurationError):
        ProxyConfig(memohub_url="ftp://127.0.0.1:8765").validate_upstreams()
    with pytest.raises(ConfigurationError) as exc_info:
        ProxyConfig(
            openai_upstream="https://user:embedded-pw-secret@api.openai.com/v1"
        ).validate_upstreams()
    assert "embedded-pw-secret" not in str(exc_info.value)
    with pytest.raises(ConfigurationError):
        ProxyConfig(port=0).validate_upstreams()
    with pytest.raises(ConfigurationError):
        ProxyConfig(recall_timeout_ms=0).validate_upstreams()
    with pytest.raises(ConfigurationError):
        ProxyConfig(retain_timeout_ms=-10).validate_upstreams()
    with pytest.raises(ConfigurationError):
        ProxyConfig(upstream_timeout_s=0.0).validate_upstreams()


def test_proxy_config_rejects_memohub_url_embedded_userinfo() -> None:
    """memohub_url MUST reject embedded userinfo credentials without echoing secrets."""
    cfg = ProxyConfig(memohub_url="http://svc:secret-pass@127.0.0.1:8765")
    with pytest.raises(ConfigurationError, match="memohub_url") as exc_info:
        cfg.validate_upstreams()
    assert "secret-pass" not in str(exc_info.value)
    with pytest.raises(ConfigurationError) as app_exc:
        create_proxy_app(cfg)
    assert "secret-pass" not in str(app_exc.value)


# ==================== 2. Pure Protocol Helpers ====================


def test_protocol_extract_format_inject_and_bounded_sse() -> None:
    """Protocol helpers handle multimodal blocks, tools, injection, and split UTF-8 SSE chunks."""
    # Extract last user text from multimodal list while ignoring image_url / tool_result
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                {"type": "text", "text": "帮我检查部署配置"},
                {"type": "input_text", "text": "重点看端口"},
                {"type": "tool_result", "content": "ignored"},
            ],
        },
    ]
    assert extract_last_user_text(messages) == "帮我检查部署配置\n重点看端口"
    assert extract_last_user_text([{"role": "assistant", "content": "only assistant"}]) == ""

    # Format recall context with slots, profile, and items
    ctx_block = format_recall_context(
        {
            "profile": {
                "static_facts": ["偏好 uv 管理 Python"],
                "dynamic_context": ["正在推进 v0.2 M3"],
            },
            "slots": [{"slot_key": "deploy.region", "value": "ap-east-1"}],
            "items": [
                {"uri_path": "mem://preferences/runtime", "text": "生产端口固定 8765"},
            ],
        }
    )
    assert ctx_block.startswith("<memohub_context>\n")
    assert ctx_block.endswith("\n</memohub_context>")
    assert "偏好 uv 管理 Python" in ctx_block
    assert "正在推进 v0.2 M3" in ctx_block
    assert "deploy.region" in ctx_block
    assert "ap-east-1" in ctx_block
    assert "- [mem://preferences/runtime] 生产端口固定 8765" in ctx_block
    assert format_recall_context({"profile": {}, "slots": [], "items": []}) == ""

    # OpenAI context injection preserves tools, multimodal blocks, and does not mutate caller
    oa_orig: dict[str, Any] = {
        "model": "gpt-4o-mini",
        "stream": False,
        "tools": [{"type": "function", "function": {"name": "get_weather"}}],
        "tool_choice": "auto",
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "developer", "content": [{"type": "text", "text": "Base rules"}]},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                    {"type": "text", "text": "看图说话"},
                ],
            },
        ],
    }
    oa_injected = inject_openai_context(oa_orig, ctx_block)
    assert len(oa_orig["messages"][0]["content"]) == 1  # caller untouched
    assert oa_injected["messages"][0]["content"][-1] == {"type": "text", "text": ctx_block}
    assert oa_injected["tools"] == oa_orig["tools"]
    assert oa_injected["tool_choice"] == "auto"
    assert oa_injected["response_format"] == {"type": "json_object"}
    assert oa_injected["messages"][1]["content"][0]["type"] == "image_url"

    # OpenAI without system/developer prepends system message
    oa_no_sys = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
    oa_prepended = inject_openai_context(oa_no_sys, ctx_block)
    assert oa_prepended["messages"][0] == {"role": "system", "content": ctx_block}
    assert len(oa_no_sys["messages"]) == 1

    # Anthropic injection supports missing, str, and list system without mutating caller
    an_missing = {
        "model": "claude-sonnet-4-20250514",
        "messages": [{"role": "user", "content": "hi"}],
    }
    assert inject_anthropic_context(an_missing, ctx_block)["system"] == ctx_block
    an_str = {"model": "claude", "system": "Existing sys", "messages": []}
    assert inject_anthropic_context(an_str, ctx_block)["system"] == f"Existing sys\n\n{ctx_block}"
    an_list: dict[str, Any] = {
        "model": "claude",
        "system": [{"type": "text", "text": "Sys block"}],
        "tools": [{"name": "search", "input_schema": {"type": "object"}}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "data": "BBB"}},
                    {"type": "text", "text": "hello"},
                ],
            }
        ],
    }
    an_list_out = inject_anthropic_context(an_list, ctx_block)
    assert len(an_list["system"]) == 1  # caller untouched
    assert an_list_out["system"][-1] == {"type": "text", "text": ctx_block}
    assert an_list_out["tools"] == an_list["tools"]
    assert an_list_out["messages"][0]["content"][0]["type"] == "image"

    # Non-streaming response text extraction (bounded)
    assert (
        extract_openai_response_text(
            {"choices": [{"message": {"role": "assistant", "content": "你好世界12345"}}]},
            max_chars=4,
        )
        == "你好世界"
    )
    assert (
        extract_anthropic_response_text(
            {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "f", "input": {}},
                    {"type": "text", "text": "回答第一段"},
                    {"type": "text", "text": "第二段"},
                ]
            },
            max_chars=5,
        )
        == "回答第一段"
    )

    # Incremental bounded SSE accumulator handles split multi-byte UTF-8 and enforces max_chars
    oa_acc = BoundedSseTextAccumulator("openai", max_chars=4)
    sse_line = (
        'data: {"choices":[{"delta":{"content":"你好世界非常长"}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode()
    # Split mid-character inside UTF-8 bytes of "你"
    oa_acc.feed(sse_line[:38])
    oa_acc.feed(sse_line[38:40])
    oa_acc.feed(sse_line[40:])
    assert oa_acc.finish() == "你好世界"

    an_acc = BoundedSseTextAccumulator("anthropic", max_chars=6)
    an_acc.feed(b'event: ping\ndata: {"type":"ping"}\n\n')
    an_acc.feed(
        (
            "event: content_block_delta\n"
            'data: {"type":"content_block_delta",'
            '"delta":{"type":"text_delta","text":"中文流式"}}\n\n'
        ).encode()
    )
    an_acc.feed(
        (
            "event: content_block_delta\n"
            'data: {"type":"content_block_delta",'
            '"delta":{"type":"text_delta","text":"继续超出截断"}}\n\n'
        ).encode()
    )
    assert an_acc.finish() == "中文流式继续"

    # Retain content builder strictly enforces max_chars
    built = build_retain_content("U" * 80, "A" * 80, max_chars=50)
    assert len(built) <= 50
    assert built.startswith("user: ")
    assert build_retain_content("仅用户提问", "", max_chars=100) == "user: 仅用户提问"


def test_bounded_sse_accumulator_caps_giant_newline_free_line_and_recovers() -> None:
    """BoundedSseTextAccumulator caps per-line buffer memory and recovers after oversized lines."""
    acc = BoundedSseTextAccumulator("openai", max_chars=200)
    assert acc._max_line_chars == max(200 * 8, 65_536)

    # 1. Giant newline-free payload MUST NOT grow _line_buf past _max_line_chars
    acc.feed(b"x" * 200_000)
    assert len(acc._line_buf) <= acc._max_line_chars
    assert acc._discarding_line is True

    # Additional newline-free chunks continue to be dropped without buffering
    acc.feed(b"y" * 50_000)
    assert len(acc._line_buf) <= acc._max_line_chars

    # 2. Arrival of '\n' exits discard mode and parses subsequent valid SSE events cleanly
    acc.feed(
        b"discard-tail\n"
        + 'data: {"choices":[{"delta":{"content":"恢复正常"}}]}\n\n'.encode()
    )
    assert len(acc._line_buf) <= acc._max_line_chars

    # 3. Single chunk containing an oversized complete line followed by a valid SSE event
    acc.feed(
        b"z" * 100_000
        + b"\n"
        + 'data: {"choices":[{"delta":{"content":"继续解析"}}]}\n\n'.encode()
    )
    assert len(acc._line_buf) <= acc._max_line_chars

    # 4. Valid line followed by an oversized trailing fragment without newline
    acc.feed(
        b'data: {"choices":[{"delta":{"content":"!"}}]}\n'
        + b"w" * 100_000
    )
    assert len(acc._line_buf) <= acc._max_line_chars
    assert acc._discarding_line is True
    assert acc.finish() == "恢复正常继续解析!"


# ==================== 3. Non-Streaming, 422, Identity & Secret Isolation ====================


@pytest.mark.asyncio
async def test_proxy_health_validation_422_ssrf_and_bidirectional_credential_isolation() -> None:
    """Verify /health redaction, 422 validation, SSRF header rejection, and key isolation."""
    upstream_calls: list[httpx.Request] = []
    memohub_calls: list[httpx.Request] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "已确认使用 uv"},
                        }
                    ],
                },
                headers={"x-upstream-trace": "oa-trace-1"},
            )
        return httpx.Response(
            200,
            json={
                "id": "msg-1",
                "type": "message",
                "content": [{"type": "text", "text": "Anthropic 已确认"}],
            },
            headers={"x-upstream-trace": "an-trace-1"},
        )

    def memohub_handler(request: httpx.Request) -> httpx.Response:
        memohub_calls.append(request)
        if request.url.path.endswith("/recall"):
            return httpx.Response(
                200,
                json={
                    "profile": {"static_facts": ["团队统一使用 uv"], "dynamic_context": []},
                    "slots": [{"slot_key": "pkg.manager", "value": "uv"}],
                    "items": [{"uri_path": "mem://prefs/python", "text": "禁止全局 pip"}],
                },
            )
        if request.url.path.endswith("/retain"):
            return httpx.Response(202, json={"operation_id": "op-1", "source_id": "src-1"})
        return httpx.Response(404, json={"detail": "not found"})

    cfg = ProxyConfig(
        memohub_url="http://127.0.0.1:8765",
        memohub_api_key="mh-core-secret-999",
        tenant_id="t_default",
        space_id="personal:owner",
        user_id="owner",
        agent_id="llm-proxy",
        openai_upstream="https://api.openai.com/v1",
        anthropic_upstream="https://api.anthropic.com",
        allowed_upstream_hosts=("api.openai.com", "api.anthropic.com"),
    )

    app = create_proxy_app(
        cfg,
        upstream_client_factory=lambda timeout_s: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=timeout_s
        ),
        memohub_client_factory=lambda timeout_s: httpx.AsyncClient(
            transport=httpx.MockTransport(memohub_handler), timeout=timeout_s
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as client:
        # 1. GET /health never leaks memohub_api_key
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        health_body = health_resp.json()
        assert health_body["status"] == "ok"
        assert health_body["service"] == "memohub-proxy"
        assert "mh-core-secret-999" not in health_resp.text

        # 2. Invalid JSON & missing messages return 422 WITHOUT calling upstream or MemoHub
        for endpoint in ("/v1/chat/completions", "/v1/messages"):
            r_bad_json = await client.post(
                endpoint,
                content=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
            )
            assert r_bad_json.status_code == 422

            r_no_msgs = await client.post(endpoint, json={"model": "gpt-4o-mini"})
            assert r_no_msgs.status_code == 422

            r_bad_msgs = await client.post(
                endpoint, json={"model": "gpt-4o-mini", "messages": "oops"}
            )
            assert r_bad_msgs.status_code == 422

        assert upstream_calls == []
        assert memohub_calls == []

        # 3. OpenAI request with SSRF overrides, X-MemoHub-* overrides, tools & image blocks
        oa_resp = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-client-openai-secret-111",
                "OpenAI-Organization": "org-test",
                "X-MemoHub-Tenant-Id": "t_acme",
                "X-MemoHub-Space-Id": "team:eng",
                "X-MemoHub-User-Id": "bob",
                "X-MemoHub-Agent-Id": "cursor-proxy",
                "X-Upstream-URL": "http://169.254.169.254/latest/meta-data/",
                "X-Target-URL": "http://127.0.0.1:9999/steal",
                "X-Forwarded-Host": "evil.example",
            },
            json={
                "model": "gpt-4o-mini",
                "tools": [{"type": "function", "function": {"name": "run_test"}}],
                "messages": [
                    {"role": "system", "content": "Be concise."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "https://img/1.png"}},
                            {"type": "text", "text": "怎么管理 Python 依赖？"},
                        ],
                    },
                ],
            },
        )
        assert oa_resp.status_code == 200
        assert oa_resp.headers["x-upstream-trace"] == "oa-trace-1"
        await _drain_background_tasks(app)

        assert len(upstream_calls) == 1
        up_oa = upstream_calls[0]
        # SSRF headers completely ignored: target strictly uses server config
        assert str(up_oa.url) == "https://api.openai.com/v1/chat/completions"
        assert up_oa.headers["authorization"] == "Bearer sk-client-openai-secret-111"
        assert up_oa.headers["openai-organization"] == "org-test"
        # Private & SSRF headers & MemoHub API key stripped from upstream
        lower_up_headers = {k.lower(): v for k, v in up_oa.headers.items()}
        assert not any(k.startswith("x-memohub-") for k in lower_up_headers)
        assert "x-upstream-url" not in lower_up_headers
        assert "x-target-url" not in lower_up_headers
        assert "x-forwarded-host" not in lower_up_headers
        assert "mh-core-secret-999" not in str(lower_up_headers)
        # Recall context injected, tools & multimodal blocks preserved
        up_oa_body = json.loads(up_oa.content.decode("utf-8"))
        assert "<memohub_context>" in up_oa_body["messages"][0]["content"]
        assert "禁止全局 pip" in up_oa_body["messages"][0]["content"]
        assert up_oa_body["tools"] == [{"type": "function", "function": {"name": "run_test"}}]
        assert up_oa_body["messages"][1]["content"][0]["type"] == "image_url"

        # MemoHub Core recall + retain received overridden identity & ONLY mh-core-secret-999
        assert len(memohub_calls) == 2
        mh_recall, mh_retain = memohub_calls
        assert mh_recall.url.raw_path == b"/v1/spaces/team%3Aeng/recall"
        assert mh_retain.url.raw_path == b"/v1/spaces/team%3Aeng/retain"
        for mh_req in (mh_recall, mh_retain):
            assert mh_req.headers["authorization"] == "Bearer mh-core-secret-999"
            assert mh_req.headers["x-tenant-id"] == "t_acme"
            assert mh_req.headers["x-user-id"] == "bob"
            assert mh_req.headers["x-agent-id"] == "cursor-proxy"
            assert "sk-client-openai-secret-111" not in str(dict(mh_req.headers))
        retain_payload = json.loads(mh_retain.content.decode("utf-8"))
        assert "怎么管理 Python 依赖？" in retain_payload["content"]
        assert "已确认使用 uv" in retain_payload["content"]
        assert retain_payload["metadata"] == {"harness": "llm-proxy", "provider": "openai"}

        # 4. Anthropic request: strict x-api-key isolation & /v1/messages routing
        an_resp = await client.post(
            "/v1/messages",
            headers={
                "x-api-key": "sk-ant-client-secret-222",
                "anthropic-version": "2023-06-01",
                "X-MemoHub-Space-Id": "team:eng",
                "X-Upstream-URL": "http://169.254.169.254/",
            },
            json={
                "model": "claude-sonnet-4-20250514",
                "max_tokens": 128,
                "system": "System instructions",
                "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "data": "XYZ"}},
                            {"type": "text", "text": "确认发版策略"},
                        ],
                    }
                ],
            },
        )
        assert an_resp.status_code == 200
        await _drain_background_tasks(app)

        assert len(upstream_calls) == 2
        up_an = upstream_calls[1]
        assert str(up_an.url) == "https://api.anthropic.com/v1/messages"
        assert up_an.headers["x-api-key"] == "sk-ant-client-secret-222"
        assert up_an.headers["anthropic-version"] == "2023-06-01"
        assert "mh-core-secret-999" not in str(dict(up_an.headers))
        assert not any(k.lower().startswith("x-memohub-") for k in up_an.headers)
        up_an_body = json.loads(up_an.content.decode("utf-8"))
        assert "<memohub_context>" in up_an_body["system"]
        assert up_an_body["tools"] == [{"name": "lookup", "input_schema": {"type": "object"}}]
        assert up_an_body["messages"][0]["content"][0]["type"] == "image"

        # MemoHub Core never received Anthropic x-api-key
        for mh_req in memohub_calls[2:]:
            assert "sk-ant-client-secret-222" not in str(dict(mh_req.headers))
            assert mh_req.headers["authorization"] == "Bearer mh-core-secret-999"
        an_retain = json.loads(memohub_calls[-1].content.decode("utf-8"))
        assert an_retain["metadata"] == {"harness": "llm-proxy", "provider": "anthropic"}
        assert "Anthropic 已确认" in an_retain["content"]


@pytest.mark.asyncio
async def test_anthropic_upstream_with_v1_suffix_avoids_double_v1() -> None:
    """Anthropic upstream ending with /v1 routes to {upstream}/messages (no /v1/v1)."""
    seen_urls: list[str] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"id": "msg-1", "content": [{"type": "text", "text": "ok"}]},
        )

    cfg = ProxyConfig(
        anthropic_upstream="https://proxy.anthropic.example/v1/",
        allowed_upstream_hosts=("api.openai.com", "proxy.anthropic.example"),
    )
    app = create_proxy_app(
        cfg,
        upstream_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=t
        ),
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})), timeout=t
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/messages",
            headers={"X-MemoHub-Bypass": "1"},
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
    assert seen_urls == ["https://proxy.anthropic.example/v1/messages"]


# ==================== 4. Real-Time Zero-Buffering SSE Streaming ====================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "endpoint", "chunk1", "chunk2", "expected_assistant"),
    [
        (
            "openai",
            "/v1/chat/completions",
            'data: {"id":"1","choices":[{"delta":{"content":"第一块"}}]}\n\n'.encode(),
            (
                'data: {"id":"1","choices":[{"delta":{"content":"第二块"}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode(),
            "第一块第二块",
        ),
        (
            "anthropic",
            "/v1/messages",
            (
                "event: content_block_delta\n"
                'data: {"type":"content_block_delta",'
                '"delta":{"type":"text_delta","text":"甲段"}}\n\n'
            ).encode(),
            (
                "event: content_block_delta\n"
                'data: {"type":"content_block_delta",'
                '"delta":{"type":"text_delta","text":"乙段"}}\n\n'
                'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ).encode(),
            "甲段乙段",
        ),
    ],
)
async def test_proxy_sse_streaming_zero_buffering_and_post_close_retain(
    provider: str,
    endpoint: str,
    chunk1: bytes,
    chunk2: bytes,
    expected_assistant: str,
) -> None:
    """SSE stream=true yields chunk 1 BEFORE chunk 2 is released and retains after stream close."""
    release_chunk2 = asyncio.Event()
    retain_bodies: list[dict[str, Any]] = []
    upstream_stream_ref: list[_ControlledAsyncByteStream] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield chunk1
            await release_chunk2.wait()
            yield chunk2

        stream = _ControlledAsyncByteStream(_gen)
        upstream_stream_ref.append(stream)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=stream,
        )

    def memohub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/recall"):
            return httpx.Response(
                200,
                json={"items": [{"uri_path": "mem://notes/sse", "text": "SSE 流式验证"}]},
            )
        if request.url.path.endswith("/retain"):
            retain_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(202, json={"operation_id": "op-sse", "source_id": "src-sse"})
        return httpx.Response(404)

    cfg = ProxyConfig(retain_max_chars=4000)
    app = create_proxy_app(
        cfg,
        upstream_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=t
        ),
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(memohub_handler), timeout=t
        ),
    )

    # Drive ASGI app directly to observe real-time chunks without ASGITransport buffering
    events_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    req_body = json.dumps(
        {
            "model": "test-model",
            "stream": True,
            "messages": [{"role": "user", "content": "请流式回复"}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    body_sent = False
    disconnect_event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": req_body, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        await events_q.put(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": endpoint,
        "raw_path": endpoint.encode("ascii"),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8767),
    }

    asgi_task = asyncio.create_task(app(scope, receive, send))
    try:
        start_msg = await asyncio.wait_for(events_q.get(), timeout=2.0)
        assert start_msg["type"] == "http.response.start"
        assert start_msg["status"] == 200
        resp_headers = {k.decode().lower(): v.decode() for k, v in start_msg["headers"]}
        assert "text/event-stream" in resp_headers["content-type"]

        # Chunk 1 MUST arrive immediately BEFORE release_chunk2 is set (proves zero buffering!)
        first_body_msg = await asyncio.wait_for(events_q.get(), timeout=2.0)
        assert first_body_msg["type"] == "http.response.body"
        assert first_body_msg["body"] == chunk1
        assert first_body_msg.get("more_body", False) is True
        assert not release_chunk2.is_set()
        assert retain_bodies == []  # retain must wait until stream closes

        release_chunk2.set()

        rest_parts: list[bytes] = []
        while True:
            msg = await asyncio.wait_for(events_q.get(), timeout=2.0)
            assert msg["type"] == "http.response.body"
            if msg.get("body"):
                rest_parts.append(msg["body"])
            if not msg.get("more_body", False):
                break
        assert b"".join(rest_parts) == chunk2
        await asyncio.wait_for(asgi_task, timeout=2.0)
    finally:
        disconnect_event.set()
        if not asgi_task.done():
            asgi_task.cancel()
            await asyncio.gather(asgi_task, return_exceptions=True)

    await _drain_background_tasks(app)

    assert upstream_stream_ref[0].closed is True
    assert len(retain_bodies) == 1
    assert "请流式回复" in retain_bodies[0]["content"]
    assert expected_assistant in retain_bodies[0]["content"]
    assert retain_bodies[0]["metadata"] == {"harness": "llm-proxy", "provider": provider}


class _CheckpointAsyncByteStream(httpx.AsyncByteStream):
    """Async byte stream whose aclose() yields to the event loop like real socket teardown."""

    def __init__(self, iterator_factory: Any) -> None:
        self._iterator_factory = iterator_factory
        self.closed = False
        self.close_count = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._iterator_factory():
            yield chunk

    async def aclose(self) -> None:
        await asyncio.sleep(0)
        self.closed = True
        self.close_count += 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "abort_mode",
    ["pre_iteration_start_error", "mid_stream_send_error", "mid_stream_disconnect"],
)
async def test_proxy_streaming_closes_upstream_and_client_on_abort_or_disconnect(
    abort_mode: str,
) -> None:
    """Upstream stream & AsyncClient MUST both close on pre-iteration abort or client disconnect."""
    release_chunk2 = asyncio.Event()
    chunk1 = 'data: {"id":"1","choices":[{"delta":{"content":"首块"}}]}\n\n'.encode()
    chunk2 = 'data: {"id":"1","choices":[{"delta":{"content":"次块"}}]}\n\n'.encode()
    streams: list[_CheckpointAsyncByteStream] = []
    created_clients: list[httpx.AsyncClient] = []
    retain_bodies: list[dict[str, Any]] = []

    def upstream_handler(_request: httpx.Request) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield chunk1
            await release_chunk2.wait()
            yield chunk2

        stream = _CheckpointAsyncByteStream(_gen)
        streams.append(stream)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=stream,
        )

    def memohub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retain"):
            retain_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(202, json={"operation_id": "op-1"})
        return httpx.Response(200, json={"items": []})

    def make_upstream_client(timeout_s: float) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=timeout_s
        )
        created_clients.append(client)
        return client

    app = create_proxy_app(
        ProxyConfig(retain_max_chars=4000),
        upstream_client_factory=make_upstream_client,
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(memohub_handler), timeout=t
        ),
    )

    req_body = json.dumps(
        {
            "model": "test-model",
            "stream": True,
            "messages": [{"role": "user", "content": "测试流式断开清理"}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    body_sent = False
    disconnect_event = asyncio.Event()
    body_chunks_seen = 0

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": req_body, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal body_chunks_seen
        if abort_mode == "pre_iteration_start_error" and message["type"] == "http.response.start":
            raise OSError("client closed before response headers")
        if message["type"] == "http.response.body":
            body_chunks_seen += 1
            if abort_mode == "mid_stream_send_error" and body_chunks_seen == 1:
                raise OSError("broken pipe after chunk 1")
            if abort_mode == "mid_stream_disconnect" and body_chunks_seen == 1:
                disconnect_event.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8767),
    }

    try:
        if abort_mode in {"pre_iteration_start_error", "mid_stream_send_error"}:
            with pytest.raises((OSError, BaseExceptionGroup)):
                await asyncio.wait_for(app(scope, receive, send), timeout=2.0)
        else:
            await asyncio.wait_for(app(scope, receive, send), timeout=2.0)
    finally:
        release_chunk2.set()
        disconnect_event.set()

    await _drain_background_tasks(app)
    assert len(streams) == 1
    assert len(created_clients) == 1
    assert streams[0].closed is True
    assert streams[0].close_count == 1
    assert created_clients[0].is_closed is True
    if abort_mode == "pre_iteration_start_error":
        assert retain_bodies == []


@pytest.mark.asyncio
async def test_proxy_streaming_read_error_with_zero_output_skips_retain() -> None:
    """Upstream stream ReadError before any assistant text MUST NOT trigger POST /retain."""
    streams: list[_CheckpointAsyncByteStream] = []
    created_clients: list[httpx.AsyncClient] = []
    retain_bodies: list[dict[str, Any]] = []

    def upstream_handler(_request: httpx.Request) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b": keep-alive\n\n"
            raise httpx.ReadError("upstream reset mid-stream")

        stream = _CheckpointAsyncByteStream(_gen)
        streams.append(stream)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=stream,
        )

    def memohub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retain"):
            retain_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(202, json={"operation_id": "op-err"})
        return httpx.Response(200, json={"items": []})

    def make_upstream_client(timeout_s: float) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=timeout_s
        )
        created_clients.append(client)
        return client

    app = create_proxy_app(
        ProxyConfig(retain_max_chars=4000),
        upstream_client_factory=make_upstream_client,
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(memohub_handler), timeout=t
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "流式断连不应 retain"}],
            },
        )
        assert resp.status_code == 200

    await _drain_background_tasks(app)
    assert streams[0].closed is True
    assert created_clients[0].is_closed is True
    assert retain_bodies == []


# ==================== 5. 100% Fail-Open, Bypass & Redacted 502 ====================


@pytest.mark.asyncio
async def test_proxy_fail_open_on_recall_timeout_offline_and_retain_error() -> None:
    """Slow (>200ms) or offline MemoHub MUST Fail-Open without blocking upstream 200."""
    captured_upstream_bodies: list[dict[str, Any]] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        captured_upstream_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "ok",
                "choices": [{"message": {"role": "assistant", "content": "正常响应"}}],
            },
        )

    # Case A: Recall takes 600ms while proxy recall_timeout_ms=60ms -> must abort quickly & pass
    async def slow_memohub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/recall"):
            await asyncio.sleep(0.6)
            return httpx.Response(
                200,
                json={"items": [{"uri_path": "mem://late", "text": "too late"}]},
            )
        raise httpx.ConnectError("retain offline")

    slow_cfg = ProxyConfig(recall_timeout_ms=60, retain_timeout_ms=200)
    slow_app = create_proxy_app(
        slow_cfg,
        upstream_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=t
        ),
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(slow_memohub_handler), timeout=t
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=slow_app), base_url="http://proxy.local"
    ) as client:
        t0 = time.monotonic()
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "测试超时降级"}],
            },
        )
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200
        assert elapsed < 0.45, f"Recall timeout did not abort promptly: {elapsed:.3f}s"
        await _drain_background_tasks(slow_app)

    # Original message forwarded untouched (no <memohub_context>)
    assert len(captured_upstream_bodies[0]["messages"]) == 1
    assert captured_upstream_bodies[0]["messages"][0]["role"] == "user"

    # Case B: MemoHub completely offline (ConnectError) & HTTP 500 -> still 200 Fail-Open
    for mh_handler in (
        lambda _r: (_ for _ in ()).throw(httpx.ConnectError("memohub unreachable")),
        lambda _r: httpx.Response(500, json={"detail": "db down"}),
        lambda _r: httpx.Response(401, json={"detail": "unauthorized"}),
    ):
        offline_app = create_proxy_app(
            ProxyConfig(),
            upstream_client_factory=lambda t: httpx.AsyncClient(
                transport=httpx.MockTransport(upstream_handler), timeout=t
            ),
            memohub_client_factory=lambda t, handler=mh_handler: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), timeout=t
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=offline_app), base_url="http://proxy.local"
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "离线容错测试"}],
                },
            )
            assert resp.status_code == 200
            await _drain_background_tasks(offline_app)


@pytest.mark.asyncio
async def test_proxy_bypass_header_skips_recall_and_retain() -> None:
    """X-MemoHub-Bypass: 1 skips MemoHub recall & retain and strips private header."""
    memohub_calls: list[httpx.Request] = []
    upstream_reqs: list[httpx.Request] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        upstream_reqs.append(request)
        return httpx.Response(
            200,
            json={"id": "ok", "choices": [{"message": {"role": "assistant", "content": "direct"}}]},
        )

    def memohub_handler(request: httpx.Request) -> httpx.Response:
        memohub_calls.append(request)
        return httpx.Response(200, json={"items": [{"uri_path": "mem://x", "text": "secret"}]})

    app = create_proxy_app(
        ProxyConfig(),
        upstream_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler), timeout=t
        ),
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(memohub_handler), timeout=t
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"X-MemoHub-Bypass": "1"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "请跳过记忆"}]},
        )
        assert resp.status_code == 200
        await _drain_background_tasks(app)

    assert memohub_calls == []
    assert len(upstream_reqs) == 1
    assert "x-memohub-bypass" not in {k.lower() for k in upstream_reqs[0].headers}
    body = json.loads(upstream_reqs[0].content.decode("utf-8"))
    assert body["messages"] == [{"role": "user", "content": "请跳过记忆"}]


@pytest.mark.asyncio
async def test_proxy_upstream_transport_error_returns_redacted_502(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Upstream transport errors return 502 with ZERO secret leakage in body or debug logs."""
    client_secret = "sk-client-secret-must-never-leak-777"
    core_secret = "mh-core-secret-must-never-leak-888"

    def failing_upstream(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {client_secret} and {core_secret}")

    app = create_proxy_app(
        ProxyConfig(memohub_api_key=core_secret, debug=True),
        upstream_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(failing_upstream), timeout=t
        ),
        memohub_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})), timeout=t
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {client_secret}"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert resp.status_code == 502
        assert client_secret not in resp.text
        assert core_secret not in resp.text

    captured = capsys.readouterr()
    combined_logs = captured.out + captured.err
    assert client_secret not in combined_logs
    assert core_secret not in combined_logs
    assert "[REDACTED]" in combined_logs


# ==================== 6. Real Core Integration, Lifespan & AST Boundary ====================


@pytest.mark.asyncio
async def test_proxy_end_to_end_with_real_memohub_core_app(tmp_path: Path) -> None:
    """Verify Proxy recall & retain wire compatibility against the real MemoHub Core FastAPI app."""
    from fastapi.testclient import TestClient

    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context
    from memohub.config import Settings
    from memohub.core.engine import MemoHubEngine
    from memohub.core.guard import WriteGuard
    from memohub.core.uri_projector import UriProjector
    from memohub.models import RequestContext, RetainRequest
    from memohub.storage.sqlite_repo import SqliteRepository
    from tests.conftest import FakeModelRouter
    from tests.test_week2_acceptance import _header_request_context

    core_cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        md_export_dir=str(tmp_path / "md"),
        enable_md_projection=False,
    )
    repo = SqliteRepository(str(tmp_path / "proxy_e2e.db"), embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        core_cfg,
        repo,
        WriteGuard(block_prompt_injection=True),
        FakeModelRouter(dim=16),
        UriProjector(str(tmp_path / "md"), enable_local_md=False),
    )
    await engine.start()
    owner_ctx = RequestContext(
        tenant_id="local", user_id="owner", agent_id="llm-proxy", roles=["owner"]
    )
    await engine.retain(
        owner_ctx,
        "personal:owner",
        RetainRequest(content="用户长期偏好使用 uv 管理 Python 项目", subject_id="owner"),
    )
    assert await engine.flush_buffer(owner_ctx, "personal:owner", "owner") == 1

    captured_upstream: list[dict[str, Any]] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        captured_upstream.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-real",
                "choices": [{"message": {"role": "assistant", "content": "好的，我将始终用 uv"}}],
            },
        )

    core_app.dependency_overrides[get_engine] = lambda: engine
    core_app.dependency_overrides[get_request_context] = _header_request_context
    try:
        proxy_cfg = ProxyConfig(
            memohub_url="http://127.0.0.1:8765",
            tenant_id="local",
            space_id="personal:owner",
            user_id="owner",
            agent_id="llm-proxy",
            recall_timeout_ms=1000,
            retain_timeout_ms=2000,
        )
        proxy_app = create_proxy_app(
            proxy_cfg,
            upstream_client_factory=lambda t: httpx.AsyncClient(
                transport=httpx.MockTransport(upstream_handler), timeout=t
            ),
            memohub_client_factory=lambda t: httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://127.0.0.1:8765",
                timeout=t,
            ),
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Python 项目我偏好什么包管理工具？"}],
                },
            )
            assert resp.status_code == 200
            await _drain_background_tasks(proxy_app)

        assert len(captured_upstream) == 1
        injected_sys = captured_upstream[0]["messages"][0]["content"]
        assert "<memohub_context>" in injected_sys
        assert "uv" in injected_sys

        # Background retain MUST have written a pending L0 source into real MemoHub Core
        flushed_after = await engine.flush_buffer(owner_ctx, "personal:owner", "owner")
        assert flushed_after >= 1

        # Verify lifespan startup/shutdown cleanly drains without warnings
        with TestClient(proxy_app) as sync_client:
            assert sync_client.get("/health").status_code == 200
    finally:
        core_app.dependency_overrides.clear()
        await engine.stop()
        await repo.close()


def test_default_async_client_disables_env_proxy_for_loopback() -> None:
    """Loopback URLs must construct AsyncClient with trust_env=False."""
    from memohub.proxy.app import _default_async_client

    client = _default_async_client("http://127.0.0.1:8765", 1.0)
    try:
        assert client._trust_env is False
    finally:
        asyncio.run(client.aclose())


def _resolve_import_targets(
    node: ast.Import | ast.ImportFrom,
    package_parts: tuple[str, ...],
) -> list[str]:
    targets: list[str] = []
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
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
        if alias.name != "*":
            targets.append(f"{base}.{alias.name}" if base else alias.name)
    return targets


def test_proxy_package_obeys_thin_shell_ast_boundary() -> None:
    """src/memohub/proxy/*.py MUST NOT import core/storage/DB drivers or access .repo."""
    py_files = sorted(PROXY_DIR.rglob("*.py"))
    assert py_files, f"Expected proxy Python files under {PROXY_DIR}"

    forbidden_prefixes = (
        "memohub.core",
        "memohub.storage",
        "sqlite3",
        "sqlite_vec",
        "psycopg",
        "jieba",
    )
    for py_file in py_files:
        pkg_parts = py_file.relative_to(REPO_ROOT / "src").parent.parts
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in _resolve_import_targets(node, pkg_parts):
                    assert not target.startswith(forbidden_prefixes), (
                        f"Forbidden import {target!r} in {py_file}"
                    )
            elif isinstance(node, ast.Attribute):
                assert node.attr != "repo", f"Forbidden .repo access in {py_file}"
