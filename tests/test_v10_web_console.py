"""Contract, security, XSS/zero-CDN, and end-to-end REST tests for /console (v1.0-M4)."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from memohub.api.app import app as memohub_app
from memohub.api.app import get_engine
from memohub.config import Settings
from memohub.console import build_console_router
from memohub.console.router import build_console_router as build_console_router_direct
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.models import RequestContext, RetainRequest, Visibility
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter

REPO_ROOT = Path(__file__).resolve().parent.parent
CONSOLE_DIR = REPO_ROOT / "src" / "memohub" / "console"
STATIC_DIR = CONSOLE_DIR / "static"
OPENAPI_PATH = REPO_ROOT / "docs" / "openapi.json"

REQUIRED_PANEL_IDS: tuple[str, ...] = (
    "panel-explore",
    "panel-reviews",
    "panel-slots-acl",
    "panel-graph",
    "panel-erasure",
    "panel-quotas",
)

EXPECTED_CONSOLE_V1_ENDPOINTS: set[str] = {
    "/v1/uri/ls",
    "/v1/uri/read",
    "/v1/spaces/{space_id}/recall",
    "/v1/spaces/{space_id}/reflect",
    "/v1/spaces/{space_id}/archive",
    "/v1/spaces/{space_id}/reviews",
    "/v1/spaces/{space_id}/reviews/{review_id}:approve",
    "/v1/spaces/{space_id}/reviews/{review_id}:reject",
    "/v1/spaces/{space_id}/reviews/{review_id}:cancel",
    "/v1/spaces/{space_id}/reviews/{review_id}:retract",
    "/v1/spaces/{space_id}/config",
    "/v1/spaces/{space_id}/slots",
    "/v1/spaces/{space_id}/slots/{slot_key}",
    "/v1/spaces/{space_id}/slots/{slot_key}:invalidate",
    "/v1/spaces/{space_id}/acl",
    "/v1/spaces/{space_id}/graph",
    "/v1/subjects/{subject_id}/erasure",
    "/v1/erasure-requests",
    "/v1/erasure-requests/{request_id}:verify",
    "/v1/tenants/{tenant_id}/quotas",
    "/v1/tenants/{tenant_id}/usage",
}


def _make_standalone_console_app() -> FastAPI:
    test_app = FastAPI(title="Console Test Host")
    test_app.include_router(build_console_router())
    return test_app


def _make_mounted_full_app() -> FastAPI:
    """Create a composite FastAPI app mounting both MemoHub REST API and /console router."""
    host = FastAPI(title="MemoHub + Console E2E Test Host")
    host.include_router(build_console_router())
    host.mount("/", memohub_app)
    return host


def test_console_router_export_and_strict_stdlib_fastapi_only_imports() -> None:
    """src/memohub/console Python modules MUST import only stdlib and fastapi."""
    assert build_console_router is build_console_router_direct
    py_files = sorted(CONSOLE_DIR.rglob("*.py"))
    assert py_files, "Expected Python modules under src/memohub/console/"
    allowed_roots = set(sys.stdlib_module_names) | {"fastapi", "memohub"}
    for py_path in py_files:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    assert root in allowed_roots, f"Disallowed import {alias.name!r} in {py_path}"
                    assert not alias.name.startswith("memohub.") or alias.name.startswith(
                        "memohub.console"
                    ), f"Console shell may only import memohub.console, got {alias.name!r}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    assert node.level == 1, f"Disallowed parent relative import in {py_path}"
                    continue
                mod = node.module or ""
                root = mod.split(".", 1)[0]
                assert root in allowed_roots, f"Disallowed from-import {mod!r} in {py_path}"
                if root == "memohub":
                    assert mod.startswith("memohub.console"), (
                        f"Console shell may only import memohub.console, got {mod!r}"
                    )


@pytest.mark.asyncio
async def test_console_routes_security_headers_and_openapi_isolation() -> None:
    """GET /console and /console/ return 200 UTF-8 HTML, strict CSP, and stay hidden in OpenAPI."""
    console_app = _make_standalone_console_app()
    schema = console_app.openapi()
    assert not any(path.startswith("/console") for path in schema.get("paths", {}))

    transport = httpx.ASGITransport(app=console_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/console", "/console/"):
            resp = await client.get(path)
            assert resp.status_code == 200
            assert "text/html" in resp.headers["content-type"]
            assert "utf-8" in resp.headers["content-type"].lower()
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "no-referrer"
            assert resp.headers["cache-control"] == "no-store"
            assert resp.headers["x-frame-options"] == "DENY"
            csp = resp.headers["content-security-policy"]
            assert "default-src 'self'" in csp
            assert "script-src 'self'" in csp
            assert "style-src 'self'" in csp
            assert "connect-src 'self'" in csp
            assert "object-src 'none'" in csp
            assert "base-uri 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert 'data-embed="0"' in resp.text
            assert 'data-theme="light"' in resp.text


@pytest.mark.asyncio
async def test_console_embed_mode_theme_sanitization_and_csp_switch() -> None:
    """?embed=1 switches CSP frame-ancestors to 'self', omits XFO, and clamps untrusted params."""
    console_app = _make_standalone_console_app()
    transport = httpx.ASGITransport(app=console_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/console?embed=1&theme=dark")
        assert resp.status_code == 200
        assert 'data-embed="1"' in resp.text
        assert 'data-theme="dark"' in resp.text
        assert "x-frame-options" not in resp.headers
        csp = resp.headers["content-security-policy"]
        assert "frame-ancestors 'self'" in csp
        assert "frame-ancestors 'none'" not in csp
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["cache-control"] == "no-store"

        resp_ci = await client.get("/console?embed=true&theme=LIGHT")
        assert resp_ci.status_code == 200
        assert 'data-embed="1"' in resp_ci.text
        assert 'data-theme="light"' in resp_ci.text
        assert "x-frame-options" not in resp_ci.headers
        assert "frame-ancestors 'self'" in resp_ci.headers["content-security-policy"]

        xss_probe = await client.get(
            "/console",
            params={
                "embed": '" onload="alert(1)',
                "theme": '<script>alert("xss")</script>',
            },
        )
        assert xss_probe.status_code == 200
        assert "<script>alert" not in xss_probe.text
        assert 'onload="alert' not in xss_probe.text
        assert 'data-embed="0"' in xss_probe.text
        assert 'data-theme="light"' in xss_probe.text
        assert xss_probe.headers["x-frame-options"] == "DENY"


@pytest.mark.asyncio
async def test_console_assets_allowlist_and_traversal_rejection() -> None:
    """Allowlisted CSS/JS return 200; traversal and unknown assets strictly return 404."""
    console_app = _make_standalone_console_app()
    transport = httpx.ASGITransport(app=console_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        css_resp = await client.get("/console/assets/console.css")
        assert css_resp.status_code == 200
        assert css_resp.headers["content-type"].lower().startswith("text/css")
        assert "utf-8" in css_resp.headers["content-type"].lower()
        assert css_resp.headers["x-content-type-options"] == "nosniff"
        assert css_resp.headers["referrer-policy"] == "no-referrer"
        assert css_resp.headers["cache-control"] == "no-store"
        assert "default-src 'self'" in css_resp.headers["content-security-policy"]

        js_resp = await client.get("/console/assets/console.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers["content-type"].lower()
        assert "utf-8" in js_resp.headers["content-type"].lower()
        assert js_resp.headers["x-content-type-options"] == "nosniff"
        assert js_resp.headers["referrer-policy"] == "no-referrer"
        assert js_resp.headers["cache-control"] == "no-store"
        assert "default-src 'self'" in js_resp.headers["content-security-policy"]

        for font_asset in (
            "/console/assets/fonts/inter-latin-var.woff2",
            "/console/assets/fonts/jetbrains-mono-latin-var.woff2",
        ):
            font_resp = await client.get(font_asset)
            assert font_resp.status_code == 200
            assert font_resp.headers["content-type"].lower() == "font/woff2"
            assert font_resp.content[:4] == b"wOF2"
            assert font_resp.headers["x-content-type-options"] == "nosniff"

        for bad_path in (
            "/console/assets/..%2Frouter.py",
            "/console/assets/%2e%2e/router.py",
            "/console/assets/..%2F..%2Fconfig.py",
            "/console/assets/..%5Crouter.py",
            "/console/assets/index.html",
            "/console/assets/unknown.js",
            "/console/assets/nested/console.js",
        ):
            bad_resp = await client.get(bad_path)
            assert bad_resp.status_code == 404, (
                f"Expected 404 for {bad_path}, got {bad_resp.status_code}"
            )
            assert "APIRouter" not in bad_resp.text


def test_console_static_assets_zero_cdn_zero_xss_and_session_storage_only() -> None:
    """HTML/CSS/JS must contain zero external URLs, zero unsafe DOM sinks, and no localStorage."""
    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css_text = (STATIC_DIR / "console.css").read_text(encoding="utf-8")
    js_text = (STATIC_DIR / "console.js").read_text(encoding="utf-8")

    for filename, content in (
        ("index.html", html_text),
        ("console.css", css_text),
        ("console.js", js_text),
    ):
        assert not re.search(r"https?://", content, flags=re.IGNORECASE), (
            f"External URL found in {filename}"
        )

    assert not re.search(r"\son[a-z]+\s*=", html_text, flags=re.IGNORECASE), (
        "Inline event handler attribute forbidden in index.html under strict CSP"
    )
    assert '<link rel="stylesheet" href="/console/assets/console.css"' in html_text
    assert '<script type="module" src="/console/assets/console.js"' in html_text

    forbidden_js_patterns = (
        r"\.innerHTML\b",
        r"\.outerHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\blocalStorage\b",
    )
    for pattern in forbidden_js_patterns:
        assert not re.search(pattern, js_text), (
            f"Forbidden unsafe JS pattern {pattern!r} matched in console.js"
        )

    assert "sessionStorage" in js_text
    assert "encodeURIComponent" in js_text
    assert "createElementNS" in js_text
    assert '[data-embed="1"]' in css_text
    assert '[data-theme="dark"]' in css_text
    assert '[data-theme="light"]' in css_text


def test_console_panels_and_v1_endpoints_align_with_openapi_schema() -> None:
    """All 6 governance panels exist in index.html and every /v1/* route in console.js is valid."""
    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js_text = (STATIC_DIR / "console.js").read_text(encoding="utf-8")
    openapi = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    openapi_paths = set(openapi["paths"].keys())

    for panel_id in REQUIRED_PANEL_IDS:
        assert f'id="{panel_id}"' in html_text, f"Missing panel {panel_id} in index.html"
        panel_slug = panel_id.removeprefix("panel-")
        assert f'data-panel="{panel_slug}"' in html_text, (
            f"Missing data-panel={panel_slug!r} in index.html"
        )

    referenced_v1_paths = set(re.findall(r'"(/v1/[^"]+)"', js_text))
    assert referenced_v1_paths, "Expected /v1/* API route templates in console.js"

    unknown_paths = referenced_v1_paths - openapi_paths
    assert not unknown_paths, (
        f"console.js references paths missing from openapi.json: {unknown_paths}"
    )

    missing_expected = EXPECTED_CONSOLE_V1_ENDPOINTS - referenced_v1_paths
    assert not missing_expected, (
        f"console.js missing required governance endpoints: {missing_expected}"
    )

    assert '"/health"' in js_text
    assert '"/metrics"' in js_text

    html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
    referenced_ids = set(re.findall(r'\bbyId\("([^"]+)"\)', js_text))
    assert referenced_ids, "Expected DOM ID bindings via byId(...) in console.js"
    missing_ids = referenced_ids - html_ids
    assert not missing_ids, f"console.js references DOM IDs missing in index.html: {missing_ids}"


@pytest.mark.asyncio
async def test_console_end_to_end_rest_governance_smoke(tmp_path: Path) -> None:
    """Smoke-test /console alongside live /v1/* REST endpoints exercised by all 6 panels."""
    cfg = Settings(
        mode="personal",
        sqlite_path=str(tmp_path / "console_e2e.db"),
        md_export_dir=str(tmp_path / "md_view"),
        enable_md_projection=False,
        embedding_dim=16,
        erasure_cert_signing_key="test-console-erasure-signing-secret-32b",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(export_dir=cfg.md_export_dir, enable_local_md=False),
    )

    prev_override = memohub_app.dependency_overrides.get(get_engine)
    memohub_app.dependency_overrides[get_engine] = lambda: engine
    try:
        host = _make_mounted_full_app()
        transport = httpx.ASGITransport(app=host)
        headers = {
            "X-Tenant-Id": "local",
            "X-User-Id": "owner",
            "X-Agent-Id": "web-console",
            "X-Roles": "admin,owner",
        }
        space_id = "personal:owner"
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Console page & health
            assert (await client.get("/console")).status_code == 200
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            # Seed one retained memory and flush buffer so Explore / Graph / Reflect have real data
            seed_ctx = RequestContext(
                tenant_id="local",
                user_id="owner",
                agent_id="web-console",
                roles=["admin", "owner"],
            )
            await engine.retain(
                ctx=seed_ctx,
                space_id=space_id,
                req=RetainRequest(
                    content="Project Atlas uses PostgreSQL and Redis for governance console.",
                    subject_id="owner",
                    visibility=Visibility.PRIVATE,
                ),
            )
            await engine.flush_buffer(seed_ctx, space_id, "owner")

            # Panel 1: Explore (uri/ls, uri/read, recall, reflect)
            ls_resp = await client.get(
                "/v1/uri/ls", params={"space_id": space_id, "uri": "mem://"}, headers=headers
            )
            assert ls_resp.status_code == 200
            read_resp = await client.get(
                "/v1/uri/read",
                params={"space_id": space_id, "uri": "mem://", "tier": "L1"},
                headers=headers,
            )
            assert read_resp.status_code == 200
            recall_resp = await client.post(
                f"/v1/spaces/{space_id}/recall",
                json={"query": "Atlas PostgreSQL", "top_k": 5, "budget_tokens": 1024},
                headers=headers,
            )
            assert recall_resp.status_code == 200
            assert recall_resp.json()["items"]
            reflect_resp = await client.post(
                f"/v1/spaces/{space_id}/reflect",
                json={"query": "What does Project Atlas use?", "max_hops": 2},
                headers=headers,
            )
            assert reflect_resp.status_code == 200
            assert reflect_resp.json()["answer"]
            archive_resp = await client.post(
                f"/v1/spaces/{space_id}/archive",
                json={"older_than_days": 0, "limit": 10},
                headers=headers,
            )
            assert archive_resp.status_code == 200
            assert archive_resp.json()["archive_enabled"] is False

            # Panel 2: Reviews + Space Config (approve / retract / reject / cancel)
            cfg_resp = await client.patch(
                f"/v1/spaces/{space_id}/config",
                json={"review_policy": "restricted_only", "review_require_self_approval": True},
                headers=headers,
            )
            assert cfg_resp.status_code == 200
            sub1 = await client.post(
                f"/v1/spaces/{space_id}/reviews",
                json={
                    "kind": "memory_item",
                    "visibility": "private",
                    "payload": {"text": "Console review item to approve and retract"},
                },
                headers=headers,
            )
            assert sub1.status_code == 201
            rev1_id = sub1.json()["id"]
            reviews_resp = await client.get(
                f"/v1/spaces/{space_id}/reviews", headers=headers
            )
            assert reviews_resp.status_code == 200
            assert any(r["id"] == rev1_id for r in reviews_resp.json()["reviews"])
            appr = await client.post(
                f"/v1/spaces/{space_id}/reviews/{rev1_id}:approve",
                json={"reason": "ok"},
                headers=headers,
            )
            assert appr.status_code == 200
            assert appr.json()["status"] == "approved"
            retr = await client.post(
                f"/v1/spaces/{space_id}/reviews/{rev1_id}:retract",
                json={"reason": "rollback"},
                headers=headers,
            )
            assert retr.status_code == 200
            assert retr.json()["status"] == "retracted"

            sub2 = await client.post(
                f"/v1/spaces/{space_id}/reviews",
                json={
                    "kind": "memory_item",
                    "visibility": "private",
                    "payload": {"text": "Console review item to reject"},
                },
                headers=headers,
            )
            assert sub2.status_code == 201
            rej = await client.post(
                f"/v1/spaces/{space_id}/reviews/{sub2.json()['id']}:reject",
                json={"reason": "no"},
                headers=headers,
            )
            assert rej.status_code == 200
            assert rej.json()["status"] == "rejected"

            sub3 = await client.post(
                f"/v1/spaces/{space_id}/reviews",
                json={
                    "kind": "memory_item",
                    "visibility": "private",
                    "payload": {"text": "Console review item to cancel"},
                },
                headers=headers,
            )
            assert sub3.status_code == 201
            canc = await client.post(
                f"/v1/spaces/{space_id}/reviews/{sub3.json()['id']}:cancel",
                json={"reason": "withdrawn"},
                headers=headers,
            )
            assert canc.status_code == 200
            assert canc.json()["status"] == "cancelled"

            # Panel 3: Slots (upsert / list / invalidate) & ACL (grant / list)
            slot_put = await client.put(
                f"/v1/spaces/{space_id}/slots/env.region",
                json={"value": "ap-southeast-1", "visibility": "private"},
                headers=headers,
            )
            assert slot_put.status_code == 200
            slots_list = await client.get(f"/v1/spaces/{space_id}/slots", headers=headers)
            assert slots_list.status_code == 200
            assert any(s["slot_key"] == "env.region" for s in slots_list.json()["slots"])
            slot_inv = await client.post(
                f"/v1/spaces/{space_id}/slots/env.region:invalidate",
                json={"expected_version": 1, "reason": "console test"},
                headers=headers,
            )
            assert slot_inv.status_code == 200
            assert slot_inv.json()["invalidated"] is True
            acl_grant = await client.post(
                f"/v1/spaces/{space_id}/acl",
                json={
                    "principal_id": "auditor",
                    "role": "member",
                    "resource_uri_prefix": "mem://",
                    "permission": "read",
                },
                headers=headers,
            )
            assert acl_grant.status_code == 200
            acl_list = await client.get(f"/v1/spaces/{space_id}/acl", headers=headers)
            assert acl_list.status_code == 200
            assert any(a["principal_id"] == "auditor" for a in acl_list.json())

            # Panel 4: Graph JSON & Mermaid
            graph_json = await client.get(
                f"/v1/spaces/{space_id}/graph", params={"hops": 1}, headers=headers
            )
            assert graph_json.status_code == 200
            graph_mermaid = await client.get(
                f"/v1/spaces/{space_id}/graph",
                params={"hops": 1, "format": "mermaid"},
                headers=headers,
            )
            assert graph_mermaid.status_code == 200
            assert "flowchart" in graph_mermaid.text

            # Panel 5: Erasure dry_run + execute + list + verify
            dry_resp = await client.post(
                "/v1/subjects/owner/erasure",
                json={"dry_run": True, "space_id": space_id, "reason": "console smoke"},
                headers=headers,
            )
            assert dry_resp.status_code == 200
            assert dry_resp.json()["dry_run"] is True
            exec_resp = await client.post(
                "/v1/subjects/owner/erasure",
                json={"dry_run": False, "space_id": space_id, "reason": "console smoke"},
                headers=headers,
            )
            assert exec_resp.status_code == 200
            req_id = exec_resp.json()["request_id"]
            assert exec_resp.json()["post_scan"]["verified_zero"] is True
            list_req = await client.get("/v1/erasure-requests", headers=headers)
            assert list_req.status_code == 200
            assert any(r["id"] == req_id for r in list_req.json()["requests"])
            verify_resp = await client.post(
                f"/v1/erasure-requests/{req_id}:verify", headers=headers
            )
            assert verify_resp.status_code == 200
            assert verify_resp.json()["valid"] is True
            assert verify_resp.json()["tampered"] is False

            # Panel 6: Quotas + Usage + Metrics
            quota_put = await client.put(
                "/v1/tenants/local/quotas",
                json={"max_qps": 100, "monthly_token_budget": 1_000_000},
                headers=headers,
            )
            assert quota_put.status_code == 200
            quota_get = await client.get("/v1/tenants/local/quotas", headers=headers)
            assert quota_get.status_code == 200
            assert quota_get.json()["max_qps"] == 100
            usage_get = await client.get("/v1/tenants/local/usage", headers=headers)
            assert usage_get.status_code == 200
            assert "by_operation" in usage_get.json()
            metrics_get = await client.get("/metrics", headers=headers)
            assert metrics_get.status_code == 200
            assert "memohub_" in metrics_get.text
    finally:
        if prev_override is None:
            memohub_app.dependency_overrides.pop(get_engine, None)
        else:
            memohub_app.dependency_overrides[get_engine] = prev_override
        await engine.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_real_memohub_app_mounts_console_and_serves_v1_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directly exercise /console, /console?embed=1, assets, and /v1/* on real memohub_app."""
    import memohub.api.app as app_module

    # Confirm /console routes are mounted on the real app yet hidden from OpenAPI
    schema = memohub_app.openapi()
    assert not any(path.startswith("/console") for path in schema.get("paths", {}))

    cfg = Settings(
        mode="personal",
        sqlite_path=str(tmp_path / "real_app_console.db"),
        md_export_dir=str(tmp_path / "real_md_view"),
        enable_md_projection=False,
        embedding_dim=16,
        erasure_cert_signing_key="test-real-app-console-signing-key-32b",
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(export_dir=cfg.md_export_dir, enable_local_md=False),
    )

    prev_override = memohub_app.dependency_overrides.get(get_engine)
    memohub_app.dependency_overrides[get_engine] = lambda: engine
    try:
        transport = httpx.ASGITransport(app=memohub_app)
        headers = {
            "X-Tenant-Id": "local",
            "X-User-Id": "owner",
            "X-Agent-Id": "web-console",
            "X-Roles": "admin,owner",
        }
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. /console HTML + security headers directly on real memohub_app
            page = await client.get("/console")
            assert page.status_code == 200
            assert "text/html" in page.headers["content-type"]
            assert page.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert 'data-embed="0"' in page.text

            # 2. /console?embed=1 switches CSP frame-ancestors to 'self' and omits XFO
            embed_page = await client.get("/console?embed=1&theme=light")
            assert embed_page.status_code == 200
            assert 'data-embed="1"' in embed_page.text
            assert 'data-theme="light"' in embed_page.text
            assert "x-frame-options" not in embed_page.headers
            assert "frame-ancestors 'self'" in embed_page.headers["content-security-policy"]

            # 3. Allowlisted JS/CSS assets & traversal rejection directly on real memohub_app
            js_resp = await client.get("/console/assets/console.js")
            assert js_resp.status_code == 200
            assert "javascript" in js_resp.headers["content-type"].lower()
            assert "sessionStorage" in js_resp.text

            css_resp = await client.get("/console/assets/console.css")
            assert css_resp.status_code == 200
            assert "text/css" in css_resp.headers["content-type"].lower()

            bad_resp = await client.get("/console/assets/..%2Frouter.py")
            assert bad_resp.status_code == 404

            # 4. /v1/* + /health + /metrics work directly on the same mounted memohub_app
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            retain_resp = await client.post(
                "/v1/spaces/personal:owner/retain",
                json={
                    "content": "Mounted console E2E fact for MemoHub v1.0.0.",
                    "subject_id": "owner",
                    "visibility": "private",
                },
                headers=headers,
            )
            assert retain_resp.status_code == 202

            quotas_resp = await client.get("/v1/tenants/local/quotas", headers=headers)
            assert quotas_resp.status_code == 200

            metrics_resp = await client.get("/metrics", headers=headers)
            assert metrics_resp.status_code == 200
            assert "memohub_" in metrics_resp.text

            # 5. In team mode, /console static shell still loads (so operator enters Bearer token)
            # while /v1/* strictly returns 401 without valid Bearer key.
            monkeypatch.setattr(app_module.settings, "mode", "team")
            monkeypatch.setattr(app_module.settings, "api_key", "team-console-secret-key")
            assert (await client.get("/console")).status_code == 200
            assert (await client.get("/console/assets/console.js")).status_code == 200
            unauth = await client.get("/v1/tenants/local/quotas", headers=headers)
            assert unauth.status_code == 401
            authed = await client.get(
                "/v1/tenants/local/quotas",
                headers={**headers, "Authorization": "Bearer team-console-secret-key"},
            )
            assert authed.status_code == 200
    finally:
        if prev_override is None:
            memohub_app.dependency_overrides.pop(get_engine, None)
        else:
            memohub_app.dependency_overrides[get_engine] = prev_override
        await engine.aclose()
        await repo.close()
