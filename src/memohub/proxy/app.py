"""Zero-code OpenAI/Anthropic FastAPI LLM Proxy thin shell."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import anyio
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from memohub import __version__
from memohub.exceptions import ConfigurationError
from memohub.proxy.config import ProxyConfig, parse_allowed_hosts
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

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_OPENAI_FORWARD_HEADERS = (
    "authorization",
    "openai-organization",
    "openai-project",
    "accept",
)
_ANTHROPIC_FORWARD_HEADERS = (
    "x-api-key",
    "anthropic-version",
    "anthropic-beta",
    "authorization",
    "accept",
)
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "content-encoding",
        "content-type",
    }
)
_SHUTDOWN_DRAIN_TIMEOUT_S = 2.0


class _ManagedStreamingResponse(StreamingResponse):
    """StreamingResponse ensuring shielded cleanup of body iterator and upstream resources."""

    def __init__(
        self,
        content: Any,
        *,
        cleanup: Callable[[], Awaitable[None]],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        super().__init__(
            content,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )
        self._cleanup = cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                aclose = getattr(self.body_iterator, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass
                await self._cleanup()


def _default_async_client(base_url: str, timeout_s: float) -> httpx.AsyncClient:
    """Create an AsyncClient bypassing env proxies for loopback or malformed NO_PROXY."""
    host = (urlsplit(base_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    """Replace any non-empty secret values (and Bearer/Token suffixes) with [REDACTED]."""
    candidates: set[str] = set()
    for raw in secrets:
        if not raw:
            continue
        candidates.add(raw)
        stripped = raw.strip()
        if stripped:
            candidates.add(stripped)
            parts = stripped.split(None, 1)
            if len(parts) == 2 and parts[0].lower() in {"bearer", "token"} and parts[1].strip():
                candidates.add(parts[1].strip())
    sanitized = text
    for secret in sorted(candidates, key=len, reverse=True):
        sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _debug_log(cfg: ProxyConfig, message: str, secrets: Iterable[str]) -> None:
    if cfg.debug:
        print(f"[memohub-proxy] {redact_secrets(message, secrets)}", file=sys.stderr)


def _filter_response_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS
    }


def _build_upstream_headers(
    request: Request,
    provider: Literal["openai", "anthropic"],
) -> dict[str, str]:
    allowlist = (
        _OPENAI_FORWARD_HEADERS if provider == "openai" else _ANTHROPIC_FORWARD_HEADERS
    )
    headers: dict[str, str] = {"content-type": "application/json"}
    for name in allowlist:
        val = request.headers.get(name)
        if val is not None:
            headers[name] = val
    return headers


def _build_memohub_headers(
    cfg: ProxyConfig,
    *,
    tenant_id: str,
    user_id: str,
    agent_id: str,
) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-Agent-Id": agent_id,
    }
    token = cfg.memohub_api_key.strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _resolve_target_url(cfg: ProxyConfig, provider: Literal["openai", "anthropic"]) -> str:
    if provider == "openai":
        return f"{cfg.openai_upstream}/chat/completions"
    if cfg.anthropic_upstream.endswith("/v1"):
        return f"{cfg.anthropic_upstream}/messages"
    return f"{cfg.anthropic_upstream}/v1/messages"


def _loopback_display_host(bind_host: str) -> str:
    stripped = bind_host.strip()
    if stripped in {"", "0.0.0.0", "::"}:
        return "127.0.0.1"
    if ":" in stripped and not stripped.startswith("["):
        return f"[{stripped}]"
    return stripped


def format_proxy_banner(cfg: ProxyConfig, *, check_only: bool = False) -> str:
    """Format a sanitized startup/check banner containing zero secret values."""
    display_host = _loopback_display_host(cfg.host)
    listen_url = f"http://{display_host}:{cfg.port}"
    bind_suffix = "" if display_host == cfg.host else f" (bind={cfg.host}:{cfg.port})"
    action = "Preflight check" if check_only else "Starting"
    allowed_str = (
        ", ".join(cfg.allowed_upstream_hosts)
        if cfg.allowed_upstream_hosts
        else "(configured upstreams only)"
    )
    lines = [
        f"MemoHub LLM Proxy v{__version__} - {action}",
        f"  Listen URL:         {listen_url}{bind_suffix}",
        f"  MemoHub Core URL:   {cfg.memohub_url}",
        f"  OpenAI Upstream:    {cfg.openai_upstream}",
        f"  Anthropic Upstream: {cfg.anthropic_upstream}",
        f"  Recall Timeout:     {cfg.recall_timeout_ms}ms",
        f"  Allowed Hosts:      {allowed_str}",
    ]
    return "\n".join(lines)


def create_proxy_app(
    config: ProxyConfig | None = None,
    *,
    upstream_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    memohub_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
) -> FastAPI:
    """Create the stateless OpenAI/Anthropic MemoHub LLM Proxy FastAPI application."""
    cfg = config if config is not None else ProxyConfig.from_env()
    cfg.validate_upstreams()

    openai_target_url = _resolve_target_url(cfg, "openai")
    anthropic_target_url = _resolve_target_url(cfg, "anthropic")

    def _get_upstream_client(
        provider: Literal["openai", "anthropic"], timeout_s: float
    ) -> httpx.AsyncClient:
        if upstream_client_factory is not None:
            return upstream_client_factory(timeout_s)
        base = cfg.openai_upstream if provider == "openai" else cfg.anthropic_upstream
        return _default_async_client(base, timeout_s)

    def _get_memohub_client(timeout_s: float) -> httpx.AsyncClient:
        if memohub_client_factory is not None:
            return memohub_client_factory(timeout_s)
        return _default_async_client(cfg.memohub_url, timeout_s)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        if not hasattr(app_instance.state, "background_tasks"):
            app_instance.state.background_tasks = set()
        try:
            yield
        finally:
            pending = list(app_instance.state.background_tasks)
            if pending:
                _done, still_pending = await asyncio.wait(
                    pending, timeout=_SHUTDOWN_DRAIN_TIMEOUT_S
                )
                for task in still_pending:
                    task.cancel()
                if still_pending:
                    await asyncio.gather(*still_pending, return_exceptions=True)

    app = FastAPI(
        title="MemoHub LLM Proxy",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.background_tasks: set[asyncio.Task[Any]] = set()
    app.state.config = cfg

    def _spawn_background(coro: Any) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        app.state.background_tasks.add(task)
        task.add_done_callback(app.state.background_tasks.discard)

    async def _recall_context(
        *,
        space_id: str,
        user_id: str,
        user_text: str,
        mh_headers: dict[str, str],
        redact_values: tuple[str, ...],
    ) -> str:
        timeout_s = cfg.recall_timeout_ms / 1000.0
        recall_url = f"{cfg.memohub_url}/v1/spaces/{quote(space_id, safe='')}/recall"
        payload = {
            "query": user_text,
            "subject_id": user_id,
            "budget_tokens": cfg.recall_budget_tokens,
            "top_k": cfg.recall_top_k,
            "include_profile": True,
        }

        async def _call() -> str:
            async with _get_memohub_client(timeout_s) as client:
                resp = await client.post(recall_url, headers=mh_headers, json=payload)
            if 200 <= resp.status_code < 300:
                data = resp.json()
                if isinstance(data, dict):
                    return format_recall_context(data)
            return ""

        try:
            return await asyncio.wait_for(_call(), timeout=timeout_s)
        except Exception as exc:
            _debug_log(
                cfg,
                f"fail-open recall error ({type(exc).__name__}): {exc}",
                redact_values,
            )
            return ""

    async def _post_retain(
        *,
        space_id: str,
        user_id: str,
        mh_headers: dict[str, str],
        content: str,
        provider: Literal["openai", "anthropic"],
        redact_values: tuple[str, ...],
    ) -> None:
        timeout_s = cfg.retain_timeout_ms / 1000.0
        retain_url = f"{cfg.memohub_url}/v1/spaces/{quote(space_id, safe='')}/retain"
        body = {
            "content": content,
            "kind": "conversation",
            "subject_id": user_id,
            "metadata": {"harness": "llm-proxy", "provider": provider},
        }

        async def _call() -> None:
            async with _get_memohub_client(timeout_s) as client:
                await client.post(retain_url, headers=mh_headers, json=body)

        try:
            await asyncio.wait_for(_call(), timeout=timeout_s)
        except Exception as exc:
            _debug_log(
                cfg,
                f"fail-open retain error ({type(exc).__name__}): {exc}",
                redact_values,
            )

    async def _handle_proxy_request(
        request: Request,
        provider: Literal["openai", "anthropic"],
        target_url: str,
    ) -> Response:
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return JSONResponse(
                status_code=422,
                content={"detail": "Request body must be valid UTF-8 JSON."},
            )

        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=422,
                content={"detail": "Request JSON body must be an object."},
            )
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return JSONResponse(
                status_code=422,
                content={"detail": "Request JSON body must include a 'messages' list."},
            )

        tenant_id = (request.headers.get("x-memohub-tenant-id") or "").strip() or cfg.tenant_id
        space_id = (request.headers.get("x-memohub-space-id") or "").strip() or cfg.space_id
        user_id = (request.headers.get("x-memohub-user-id") or "").strip() or cfg.user_id
        agent_id = (request.headers.get("x-memohub-agent-id") or "").strip() or cfg.agent_id
        bypass = (request.headers.get("x-memohub-bypass") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

        redact_values = (
            cfg.memohub_api_key,
            request.headers.get("authorization") or "",
            request.headers.get("x-api-key") or "",
        )
        upstream_headers = _build_upstream_headers(request, provider)
        mh_headers = _build_memohub_headers(
            cfg, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id
        )

        user_text = extract_last_user_text(messages)
        context_block = ""
        if not bypass and len(user_text) >= cfg.min_query_len:
            context_block = await _recall_context(
                space_id=space_id,
                user_id=user_id,
                user_text=user_text,
                mh_headers=mh_headers,
                redact_values=redact_values,
            )

        if provider == "openai":
            outbound_payload = inject_openai_context(payload, context_block)
        else:
            outbound_payload = inject_anthropic_context(payload, context_block)

        if payload.get("stream") is True:
            client = _get_upstream_client(provider, cfg.upstream_timeout_s)
            try:
                req = client.build_request(
                    "POST",
                    target_url,
                    headers=upstream_headers,
                    json=outbound_payload,
                )
                upstream_resp = await client.send(req, stream=True)
            except httpx.HTTPError as exc:
                await client.aclose()
                _debug_log(
                    cfg,
                    f"upstream stream transport error ({type(exc).__name__}): {exc}",
                    redact_values,
                )
                return JSONResponse(
                    status_code=502,
                    content={"detail": "Upstream LLM transport error"},
                )
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await client.aclose()
                raise

            filtered_headers = _filter_response_headers(upstream_resp.headers)
            should_retain = (
                (not bypass) and bool(user_text) and upstream_resp.status_code < 400
            )
            accumulator = (
                BoundedSseTextAccumulator(provider, cfg.retain_max_chars)
                if should_retain
                else None
            )

            resp_closed = False
            client_closed = False

            async def _close_upstream() -> None:
                nonlocal resp_closed, client_closed
                try:
                    if not resp_closed:
                        resp_closed = True
                        await upstream_resp.aclose()
                finally:
                    if not client_closed:
                        client_closed = True
                        await client.aclose()

            async def _stream_body() -> AsyncIterator[bytes]:
                stream_failed = False
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        if chunk:
                            if accumulator is not None:
                                accumulator.feed(chunk)
                            yield chunk
                except httpx.HTTPError as exc:
                    stream_failed = True
                    _debug_log(
                        cfg,
                        f"upstream stream read error ({type(exc).__name__}): {exc}",
                        redact_values,
                    )
                except (asyncio.CancelledError, GeneratorExit):
                    stream_failed = True
                    raise
                finally:
                    with anyio.CancelScope(shield=True):
                        await _close_upstream()
                    if accumulator is not None:
                        assistant_text = accumulator.finish()
                        if not (stream_failed and not assistant_text):
                            retain_content = build_retain_content(
                                user_text, assistant_text, cfg.retain_max_chars
                            )
                            if retain_content:
                                _spawn_background(
                                    _post_retain(
                                        space_id=space_id,
                                        user_id=user_id,
                                        mh_headers=mh_headers,
                                        content=retain_content,
                                        provider=provider,
                                        redact_values=redact_values,
                                    )
                                )

            return _ManagedStreamingResponse(
                _stream_body(),
                cleanup=_close_upstream,
                status_code=upstream_resp.status_code,
                headers=filtered_headers,
                media_type=upstream_resp.headers.get("content-type"),
            )

        try:
            async with _get_upstream_client(provider, cfg.upstream_timeout_s) as client:
                upstream_resp = await client.post(
                    target_url,
                    headers=upstream_headers,
                    json=outbound_payload,
                )
        except httpx.HTTPError as exc:
            _debug_log(
                cfg,
                f"upstream transport error ({type(exc).__name__}): {exc}",
                redact_values,
            )
            return JSONResponse(
                status_code=502,
                content={"detail": "Upstream LLM transport error"},
            )

        filtered_headers = _filter_response_headers(upstream_resp.headers)
        if not bypass and user_text and upstream_resp.status_code < 400:
            assistant_text = ""
            try:
                resp_json = upstream_resp.json()
                if isinstance(resp_json, dict):
                    if provider == "openai":
                        assistant_text = extract_openai_response_text(
                            resp_json, cfg.retain_max_chars
                        )
                    else:
                        assistant_text = extract_anthropic_response_text(
                            resp_json, cfg.retain_max_chars
                        )
            except ValueError:
                assistant_text = ""
            retain_content = build_retain_content(
                user_text, assistant_text, cfg.retain_max_chars
            )
            if retain_content:
                _spawn_background(
                    _post_retain(
                        space_id=space_id,
                        user_id=user_id,
                        mh_headers=mh_headers,
                        content=retain_content,
                        provider=provider,
                        redact_values=redact_values,
                    )
                )

        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=filtered_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "memohub-proxy",
            "openai_upstream": cfg.openai_upstream,
            "anthropic_upstream": cfg.anthropic_upstream,
            "memohub_url": cfg.memohub_url,
        }

    @app.post("/v1/chat/completions")
    async def proxy_openai_chat_completions(request: Request) -> Response:
        return await _handle_proxy_request(request, "openai", openai_target_url)

    @app.post("/v1/messages")
    async def proxy_anthropic_messages(request: Request) -> Response:
        return await _handle_proxy_request(request, "anthropic", anthropic_target_url)

    return app


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="memohub-proxy",
        description="MemoHub zero-code OpenAI/Anthropic LLM Proxy thin shell",
    )
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--memohub-url", default=None)
    parser.add_argument("--openai-upstream", default=None)
    parser.add_argument("--anthropic-upstream", default=None)
    parser.add_argument("--allowed-hosts", default=None)
    parser.add_argument("--recall-timeout-ms", type=int, default=None)
    parser.add_argument("--check-only", action="store_true", default=False)
    return parser.parse_args(argv)


def build_proxy_config_from_args(args: argparse.Namespace) -> ProxyConfig:
    """Load ProxyConfig from env and apply explicit CLI overrides, then validate."""
    cfg = ProxyConfig.from_env()
    updates: dict[str, Any] = {}
    if args.host is not None:
        updates["host"] = args.host
    if args.port is not None:
        updates["port"] = args.port
    if args.memohub_url is not None:
        updates["memohub_url"] = args.memohub_url
    if args.openai_upstream is not None:
        updates["openai_upstream"] = args.openai_upstream
    if args.anthropic_upstream is not None:
        updates["anthropic_upstream"] = args.anthropic_upstream
    if args.allowed_hosts is not None:
        updates["allowed_upstream_hosts"] = parse_allowed_hosts(args.allowed_hosts)
    if args.recall_timeout_ms is not None:
        updates["recall_timeout_ms"] = args.recall_timeout_ms
    if updates:
        cfg = replace(cfg, **updates)
    cfg.validate_upstreams()
    return cfg


def main(argv: list[str] | None = None) -> None:
    _configure_utf8_stdio()
    args = parse_args(argv)
    try:
        cfg = build_proxy_config_from_args(args)
    except (ConfigurationError, ValueError) as exc:
        sanitized = redact_secrets(
            str(exc),
            (
                os.getenv("MEMOHUB_PROXY_API_KEY", ""),
                os.getenv("MEMOHUB_API_KEY", ""),
                os.getenv("MEMOHUB_LLM_API_KEY", ""),
                os.getenv("MEMOHUB_EMBEDDING_API_KEY", ""),
            ),
        )
        print(f"Error: {sanitized}", file=sys.stderr)
        sys.exit(2)

    print(format_proxy_banner(cfg, check_only=bool(args.check_only)))
    if args.check_only:
        print("Check passed: proxy configuration valid.")
        return
    uvicorn.run(create_proxy_app(cfg), host=cfg.host, port=cfg.port, reload=False)


if __name__ == "__main__":
    main()
