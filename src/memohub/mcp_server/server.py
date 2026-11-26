"""Thin MCP Server shell forwarding tool calls to MemoHub Core HTTP API."""

import os
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

BASE_URL = os.getenv("MEMOHUB_URL", "http://127.0.0.1:8765").rstrip("/")
API_KEY = os.getenv("MEMOHUB_API_KEY", "")
DEFAULT_SPACE = os.getenv("MEMOHUB_SPACE_ID", "personal:owner")
DEFAULT_USER = os.getenv("MEMOHUB_USER_ID", "owner")

mcp = FastMCP("memohub")


def _headers() -> dict[str, str]:
    headers = {"X-User-Id": DEFAULT_USER, "X-Agent-Id": "mcp-client"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    return headers


@mcp.tool()
async def memory_profile(
    space_id: str = DEFAULT_SPACE,
    subject_id: str = DEFAULT_USER,
) -> dict[str, Any]:
    """Fast-path (~50ms) read of static & dynamic user/project profile."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(
            f"{BASE_URL}/v1/spaces/{space_id}/profile/{subject_id}",
            headers=_headers(),
        )
        r.raise_for_status()
        return r.json()


@mcp.tool()
async def memory_recall(
    query: str,
    space_id: str = DEFAULT_SPACE,
    as_of: str | None = None,
    budget_tokens: int = 2048,
) -> dict[str, Any]:
    """Hybrid Vector + Chinese BM25 recall with bi-temporal as_of & ACL filtering."""
    payload: dict[str, Any] = {"query": query, "budget_tokens": budget_tokens}
    if as_of:
        payload["as_of"] = as_of
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.post(
            f"{BASE_URL}/v1/spaces/{space_id}/recall",
            headers=_headers(),
            json=payload,
        )
        r.raise_for_status()
        return r.json()


@mcp.tool()
async def memory_retain(
    content: str,
    space_id: str = DEFAULT_SPACE,
    visibility: str = "private",
    uri_hint: str | None = None,
) -> dict[str, Any]:
    """Persist durable preferences, decisions, or lessons learned (async 202 with PII guard)."""
    payload: dict[str, Any] = {"content": content, "visibility": visibility}
    if uri_hint:
        payload["uri_hint"] = uri_hint
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.post(
            f"{BASE_URL}/v1/spaces/{space_id}/retain",
            headers=_headers(),
            json=payload,
        )
        r.raise_for_status()
        return r.json()


@mcp.tool()
async def memory_browse(
    uri: str = "mem://",
    tier: str = "L1",
    space_id: str = DEFAULT_SPACE,
) -> dict[str, Any]:
    """Browse mem:// virtual directory progressively: L0 -> L1 -> L2."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(
            f"{BASE_URL}/v1/uri/read",
            headers=_headers(),
            params={"space_id": space_id, "uri": uri, "tier": tier},
        )
        r.raise_for_status()
        return r.json()


@mcp.tool()
async def memory_forget(memory_id: str, reason: str = "user_requested") -> dict[str, Any]:
    """Bi-temporally invalidate an outdated or incorrect memory item."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.post(
            f"{BASE_URL}/v1/memories/{memory_id}:invalidate",
            headers=_headers(),
            json={"reason": reason},
        )
        r.raise_for_status()
        return r.json()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
