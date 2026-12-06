"""Offline deterministic TDD suite for pure-HTTP Watch & Git connectors (v1.2-M2)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest

from memohub.connectors import (
    ConnectorConnectionConfig,
    ConnectorHttpError,
    DirectoryWatchConnector,
    GitIngestConfig,
    GitIngestConnector,
    GitIngestReport,
    MemoHubConnectorClient,
    WatchConfig,
    WatchSyncReport,
)
from memohub.exceptions import InvalidInputError
from memohub.models import ConnectorKind, Visibility


class _FakeMemoHubServer:
    """Stateful in-memory HTTP double implementing the v1.2-M2 /v1/* connector contract."""

    def __init__(self, *, fail_retain_titles: set[str] | None = None) -> None:
        self.connectors: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.connectors_by_id: dict[str, dict[str, Any]] = {}
        self.cursors: dict[str, dict[str, dict[str, Any]]] = {}
        self.retained: list[dict[str, Any]] = []
        self.attachments: list[dict[str, Any]] = []
        self.tombstone_calls: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.fail_retain_titles: set[str] = set(fail_retain_titles or ())

    def make_transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = unquote(request.url.path)
            headers = {k.lower(): v for k, v in request.headers.items()}
            self.requests.append((request.method, path, headers))

            # POST /v1/spaces/{space_id}/connectors
            if request.method == "POST" and path.startswith("/v1/spaces/") and path.endswith(
                "/connectors"
            ):
                space_id = path[len("/v1/spaces/") : -len("/connectors")]
                body = json.loads(request.content.decode("utf-8"))
                key = (space_id, body["kind"], body["name"])
                existing = self.connectors.get(key)
                if existing is not None:
                    existing.update(
                        {
                            "visibility": body.get("visibility", existing["visibility"]),
                            "uri_path": body.get("uri_path", existing["uri_path"]),
                            "config": body.get("config", existing["config"]),
                        }
                    )
                    return httpx.Response(200, json=existing)
                conn_id = f"conn_{uuid.uuid4().hex[:10]}"
                rec = {
                    "id": conn_id,
                    "tenant_id": headers.get("x-tenant-id", "local"),
                    "space_id": space_id,
                    "subject_id": body.get("subject_id") or headers.get("x-user-id", "owner"),
                    "agent_id": headers.get("x-agent-id", "connector"),
                    "kind": body["kind"],
                    "name": body["name"],
                    "visibility": body.get("visibility", "private"),
                    "uri_path": body.get("uri_path", "mem://connectors/"),
                    "credential_ref": body.get("credential_ref"),
                    "config": body.get("config", {}),
                    "status": "active",
                    "cursor_count": 0,
                }
                self.connectors[key] = rec
                self.connectors_by_id[conn_id] = rec
                self.cursors.setdefault(conn_id, {})
                return httpx.Response(200, json=rec)

            # GET /v1/connectors/{connector_id}/cursors
            if request.method == "GET" and path.startswith("/v1/connectors/") and path.endswith(
                "/cursors"
            ):
                conn_id = path[len("/v1/connectors/") : -len("/cursors")]
                qs = parse_qs(request.url.query.decode("utf-8"))
                status_filter = qs.get("status", [None])[0]
                limit = int(qs.get("limit", ["500"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                items = list(self.cursors.get(conn_id, {}).values())
                if status_filter:
                    items = [c for c in items if c.get("status") == status_filter]
                page = items[offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "connector_id": conn_id,
                        "cursors": page,
                        "total": len(items),
                        "limit": limit,
                        "offset": offset,
                    },
                )

            # PUT /v1/connectors/{connector_id}/cursors
            if request.method == "PUT" and path.startswith("/v1/connectors/") and path.endswith(
                "/cursors"
            ):
                conn_id = path[len("/v1/connectors/") : -len("/cursors")]
                body = json.loads(request.content.decode("utf-8"))
                ext_id = body["external_id"]
                rec = {
                    "id": f"cur_{uuid.uuid4().hex[:10]}",
                    "connector_id": conn_id,
                    "external_id": ext_id,
                    "external_etag": body.get("external_etag", ""),
                    "content_sha256": body.get("content_sha256", ""),
                    "resource_id": body.get("resource_id"),
                    "attachment_id": body.get("attachment_id"),
                    "source_id": body.get("source_id"),
                    "uri_path": body.get("uri_path", ""),
                    "status": "active",
                    "metadata": body.get("metadata", {}),
                }
                self.cursors.setdefault(conn_id, {})[ext_id] = rec
                return httpx.Response(200, json=rec)

            # POST /v1/connectors/{connector_id}:tombstone
            if request.method == "POST" and path.startswith("/v1/connectors/") and path.endswith(
                ":tombstone"
            ):
                conn_id = path[len("/v1/connectors/") : -len(":tombstone")]
                body = json.loads(request.content.decode("utf-8"))
                ext_ids = list(body.get("external_ids", []))
                reason = body.get("reason", "")
                self.tombstone_calls.append(
                    {"connector_id": conn_id, "external_ids": ext_ids, "reason": reason}
                )
                count = 0
                conn_cursors = self.cursors.get(conn_id, {})
                for ext_id in ext_ids:
                    cur = conn_cursors.get(ext_id)
                    if cur is not None and cur.get("status") == "active":
                        cur["status"] = "tombstoned"
                        count += 1
                return httpx.Response(
                    200,
                    json={
                        "connector_id": conn_id,
                        "tombstoned_cursors": count,
                        "deleted_resources": count,
                        "deleted_attachments": 0,
                        "invalidated_memories": 0,
                        "retracted_observations": 0,
                        "recalculated_observations": 0,
                    },
                )

            # POST /v1/spaces/{space_id}/retain
            if request.method == "POST" and path.startswith("/v1/spaces/") and path.endswith(
                "/retain"
            ):
                space_id = path[len("/v1/spaces/") : -len("/retain")]
                body = json.loads(request.content.decode("utf-8"))
                if body.get("title") in self.fail_retain_titles:
                    return httpx.Response(
                        422,
                        json={"detail": "WriteGuard rejected simulated prompt injection"},
                    )
                res_id = f"res_{uuid.uuid4().hex[:10]}"
                src_id = f"src_{uuid.uuid4().hex[:10]}"
                self.retained.append(
                    {"space_id": space_id, "body": body, "resource_id": res_id, "source_id": src_id}
                )
                return httpx.Response(
                    202,
                    json={
                        "operation_id": f"op_{uuid.uuid4().hex[:10]}",
                        "source_id": src_id,
                        "resource_id": res_id if body.get("task_type") == "rag_only" else None,
                        "status": "accepted",
                        "task_type": body.get("task_type", "memory"),
                    },
                )

            # POST /v1/spaces/{space_id}/attachments
            if request.method == "POST" and path.startswith("/v1/spaces/") and path.endswith(
                "/attachments"
            ):
                space_id = path[len("/v1/spaces/") : -len("/attachments")]
                raw_body = request.content
                att_id = f"att_{uuid.uuid4().hex[:10]}"
                res_id = f"res_{uuid.uuid4().hex[:10]}"
                src_id = f"src_{uuid.uuid4().hex[:10]}"
                self.attachments.append(
                    {
                        "space_id": space_id,
                        "content_type": headers.get("content-type", ""),
                        "raw_body": raw_body,
                        "attachment_id": att_id,
                        "resource_id": res_id,
                        "source_id": src_id,
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "attachment": {
                            "id": att_id,
                            "resource_id": res_id,
                            "source_id": src_id,
                            "uri_path": f"mem://connectors/watch/att/{att_id}",
                        },
                        "deduplicated": False,
                        "chunk_count": 1,
                    },
                )

            return httpx.Response(404, json={"detail": f"Unhandled route: {request.method} {path}"})

        return httpx.MockTransport(handler)


def _git(repo_dir: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = os.environ.copy()
    merged_env["PYTHONUTF8"] = "1"
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        check=True,
        env=merged_env,
    )
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "MemoHub Tester")
    _git(repo_dir, "config", "user.email", "tester@memohub.local")
    _git(repo_dir, "config", "core.autocrlf", "false")


# ── HTTP Client Contract Tests ──────────────────────────────────────────────


async def test_http_client_headers_redaction_pagination_and_batch_tombstone() -> None:
    secret_key = "mh_sk_super_secret_do_not_leak_98765"
    seen_headers: list[dict[str, str]] = []
    tombstone_batches: list[list[str]] = []

    cursors_all = [
        {"id": f"cur_{i}", "external_id": f"doc_{i}.md", "content_sha256": f"hash_{i}"}
        for i in range(5)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        path = unquote(request.url.path)
        if path.endswith("/cursors") and request.method == "GET":
            qs = parse_qs(request.url.query.decode("utf-8"))
            limit = int(qs["limit"][0])
            offset = int(qs["offset"][0])
            return httpx.Response(
                200,
                json={
                    "connector_id": "conn_1",
                    "cursors": cursors_all[offset : offset + limit],
                    "total": len(cursors_all),
                },
            )
        if path.endswith(":tombstone") and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            batch = body["external_ids"]
            tombstone_batches.append(batch)
            return httpx.Response(
                200,
                json={
                    "connector_id": "conn_1",
                    "tombstoned_cursors": len(batch),
                    "deleted_resources": len(batch),
                    "deleted_attachments": 0,
                    "invalidated_memories": 0,
                    "retracted_observations": 0,
                    "recalculated_observations": 0,
                },
            )
        if path.endswith("/retain") and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("content") == "TRIGGER_ERROR":
                return httpx.Response(
                    500,
                    json={"detail": f"Upstream failed with key {secret_key}"},
                )
            return httpx.Response(
                202,
                json={
                    "operation_id": "op_1",
                    "source_id": "src_1",
                    "resource_id": "res_1" if body["task_type"] == "rag_only" else None,
                    "task_type": body["task_type"],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    cfg = ConnectorConnectionConfig(
        base_url="http://127.0.0.1:8765/",
        tenant_id="acme",
        user_id="alice",
        agent_id="watch-bot",
        roles=("owner", "admin"),
        api_key=secret_key,
        timeout_s=12.0,
    )
    assert secret_key not in repr(cfg)

    async with MemoHubConnectorClient(cfg, transport=httpx.MockTransport(handler)) as client:
        # Multi-page cursor pagination (5 items across page_size=2 -> 3 requests)
        loaded = await client.list_active_cursors("conn_1", page_size=2)
        assert [c["external_id"] for c in loaded] == [f"doc_{i}.md" for i in range(5)]

        # Verify identity headers & Bearer token
        hdr = seen_headers[0]
        assert hdr["x-tenant-id"] == "acme"
        assert hdr["x-user-id"] == "alice"
        assert hdr["x-agent-id"] == "watch-bot"
        assert hdr["x-roles"] == "owner,admin"
        assert hdr["authorization"] == f"Bearer {secret_key}"

        # Batch tombstone > 500 splits into 500 + 2
        ids_502 = [f"file_{i}.md" for i in range(502)]
        tomb_res = await client.tombstone("conn_1", ids_502, reason="file_deleted")
        assert [len(b) for b in tombstone_batches] == [500, 2]
        assert tomb_res["tombstoned_cursors"] == 502

        # Empty tombstone makes zero HTTP calls
        before_count = len(seen_headers)
        empty_res = await client.tombstone("conn_1", [])
        assert empty_res["tombstoned_cursors"] == 0
        assert len(seen_headers) == before_count

        # retain_memory sets task_type="memory"
        mem_res = await client.retain_memory(
            "personal:alice",
            content="Remember deployment window is Friday 18:00.",
            occurred_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            tags=("ops", "deploy"),
        )
        assert mem_res["source_id"] == "src_1"
        assert mem_res["task_type"] == "memory"

        # Error messages MUST redact api_key
        with pytest.raises(ConnectorHttpError) as exc_info:
            await client.retain_resource("personal:alice", content="TRIGGER_ERROR")
        assert secret_key not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
        assert exc_info.value.status_code == 500


async def test_http_client_ensure_connector_validates_id() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "active"})

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(ConnectorHttpError, match="missing 'id'"):
            await client.ensure_connector(
                "personal:owner", kind=ConnectorKind.WATCH, name="bad-resp"
            )


# ── DirectoryWatchConnector Tests ───────────────────────────────────────────


async def test_watch_connector_full_lifecycle_exclusions_and_media(tmp_path: Path) -> None:
    root = tmp_path / "notes_工作区"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "drafts").mkdir()
    (root / ".git").mkdir()
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / "__pycache__").mkdir()

    # .gitignore rules
    (root / ".gitignore").write_text("# comment\ndrafts/\nignored_note.md\n", encoding="utf-8")

    # Eligible text/code files (including Chinese UTF-8 content & filename)
    (root / "README.md").write_text("# MemoHub 架构笔记\n双模存储设计\n", encoding="utf-8")
    (root / "docs" / "设计方案.py").write_text("VALUE = '中文代码'\n", encoding="utf-8")

    # Excluded secret / VCS / build / gitignored files
    (root / ".env").write_text("API_KEY=plain_secret\n", encoding="utf-8")
    (root / ".env.production").write_text("DB_PASS=plain_secret\n", encoding="utf-8")
    (root / "private.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (root / "cert.pem").write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    (root / "local.db").write_bytes(b"SQLite format 3\x00")
    (root / "cache.sqlite3").write_bytes(b"SQLite format 3\x00")
    (root / "mod.pyc").write_bytes(b"\x00\x01\x02")
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (root / "node_modules" / "pkg" / "index.js").write_text(
        "module.exports = 1;\n", encoding="utf-8"
    )
    (root / ".venv" / "lib" / "site.py").write_text("x = 1\n", encoding="utf-8")
    (root / "__pycache__" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (root / "drafts" / "wip.md").write_text("gitignored draft\n", encoding="utf-8")
    (root / "ignored_note.md").write_text("gitignored file\n", encoding="utf-8")
    (root / "custom_skip.md").write_text("custom ignore pattern\n", encoding="utf-8")

    # Media file (1x1 valid PNG signature)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (root / "diagram.png").write_bytes(png_bytes)

    server = _FakeMemoHubServer()
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(user_id="alice"),
        transport=server.make_transport(),
    ) as client:
        # 1. Initial sync (include_media=False -> PNG excluded)
        connector = DirectoryWatchConnector(
            client,
            WatchConfig(
                root_dir=root,
                space_id="personal:alice",
                connector_name="my-notes",
                ignore_patterns=("custom_skip.md",),
            ),
        )
        r1 = await connector.sync_once()
        assert isinstance(r1, WatchSyncReport)
        assert r1.connector_id.startswith("conn_")
        assert r1.scanned_files == 2
        assert r1.ingested_files == 2
        assert r1.skipped_unchanged == 0
        assert r1.tombstoned_files == 0
        assert r1.errors == []
        assert len(server.attachments) == 0

        retained_titles = {item["body"]["title"] for item in server.retained}
        assert retained_titles == {"README.md", "docs/设计方案.py"}
        assert all(item["body"]["task_type"] == "rag_only" for item in server.retained)
        # Ensure zero secrets leaked into /retain
        all_retained_text = "\n".join(item["body"]["content"] for item in server.retained)
        assert "plain_secret" not in all_retained_text
        assert "PRIVATE KEY" not in all_retained_text

        # 2. No-op rerun -> 0 new ingests
        retained_before = len(server.retained)
        r2 = await connector.sync_once()
        assert r2.scanned_files == 2
        assert r2.ingested_files == 0
        assert r2.skipped_unchanged == 2
        assert r2.tombstoned_files == 0
        assert len(server.retained) == retained_before

        # 3. Edit 1 file -> only that file re-ingests
        (root / "README.md").write_text("# MemoHub 架构笔记 v2\n增量更新\n", encoding="utf-8")
        r3 = await connector.sync_once()
        assert r3.scanned_files == 2
        assert r3.ingested_files == 1
        assert r3.skipped_unchanged == 1
        assert r3.tombstoned_files == 0
        assert len(server.retained) == retained_before + 1
        assert server.retained[-1]["body"]["title"] == "README.md"

        # 4. Delete 1 file -> triggers :tombstone with reason="file_deleted"
        (root / "docs" / "设计方案.py").unlink()
        r4 = await connector.sync_once()
        assert r4.scanned_files == 1
        assert r4.ingested_files == 0
        assert r4.skipped_unchanged == 1
        assert r4.tombstoned_files == 1
        assert server.tombstone_calls[-1]["external_ids"] == ["docs/设计方案.py"]
        assert server.tombstone_calls[-1]["reason"] == "file_deleted"

        # 5. Enable include_media=True -> routes PNG to /attachments and stores attachment_id
        media_connector = DirectoryWatchConnector(
            client,
            WatchConfig(
                root_dir=root,
                space_id="personal:alice",
                connector_name="my-notes",
                include_media=True,
                ignore_patterns=("custom_skip.md",),
                tags=("watch", "media"),
            ),
        )
        r5 = await media_connector.sync_once()
        assert r5.scanned_files == 2
        assert r5.ingested_files == 1
        assert r5.skipped_unchanged == 1
        assert len(server.attachments) == 1
        assert b"diagram.png" in server.attachments[0]["raw_body"]
        assert b"watch,media" in server.attachments[0]["raw_body"]
        png_cursor = server.cursors[r5.connector_id]["diagram.png"]
        assert png_cursor["attachment_id"] == server.attachments[0]["attachment_id"]
        assert png_cursor["resource_id"] == server.attachments[0]["resource_id"]
        assert png_cursor["source_id"] == server.attachments[0]["source_id"]


async def test_watch_connector_rejects_symlink_escape_and_secret_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret_plan.md"
    outside_secret.write_text("TOP SECRET OUTSIDE ROOT", encoding="utf-8")

    root = tmp_path / "watched"
    root.mkdir()
    (root / "safe.md").write_text("safe content", encoding="utf-8")
    (root / ".env").write_text("SECRET=should_never_sync", encoding="utf-8")

    real_symlinks_created = False
    try:
        (root / "escape.md").symlink_to(outside_secret)
        (root / "env_alias.md").symlink_to(root / ".env")
        real_symlinks_created = True
    except OSError:
        # Windows without Developer Mode / SeCreateSymbolicLinkPrivilege:
        # create regular files and simulate symlink resolution deterministically.
        escape_path = root / "escape.md"
        escape_path.write_text("placeholder", encoding="utf-8")
        env_alias_path = root / "env_alias.md"
        env_alias_path.write_text("placeholder", encoding="utf-8")

        orig_resolve = Path.resolve

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == "escape.md":
                return orig_resolve(outside_secret, strict=strict)
            if self.name == "env_alias.md":
                return orig_resolve(root / ".env", strict=strict)
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", fake_resolve)

    server = _FakeMemoHubServer()
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=server.make_transport()
    ) as client:
        connector = DirectoryWatchConnector(
            client, WatchConfig(root_dir=root, space_id="personal:owner")
        )
        report = await connector.sync_once()
        assert report.ingested_files == 1
        assert report.scanned_files == 1
        titles = [item["body"]["title"] for item in server.retained]
        assert titles == ["safe.md"], f"real_symlinks_created={real_symlinks_created}"


async def test_watch_connector_loop_error_isolation_and_invalid_root(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    server = _FakeMemoHubServer(fail_retain_titles={"bad.md"})
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=server.make_transport()
    ) as client:
        bad_conn = DirectoryWatchConnector(
            client, WatchConfig(root_dir=missing_dir, space_id="personal:owner")
        )
        with pytest.raises(InvalidInputError):
            await bad_conn.sync_once()

        root = tmp_path / "loop_dir"
        root.mkdir()
        (root / "ok.md").write_text("hello", encoding="utf-8")
        (root / "bad.md").write_text("inject", encoding="utf-8")

        conn = DirectoryWatchConnector(
            client, WatchConfig(root_dir=root, space_id="personal:owner")
        )
        reports = await conn.watch_loop(interval_s=0.01, max_cycles=2)
        assert len(reports) == 2
        assert reports[0].ingested_files == 1
        assert len(reports[0].errors) == 1
        assert reports[0].tombstoned_files == 0
        # Cycle 2 skips ok.md, retries bad.md (still fails), and does NOT tombstone anything
        assert reports[1].skipped_unchanged == 1
        assert reports[1].tombstoned_files == 0

        # stop_event exits immediately
        stop = asyncio.Event()
        stop.set()
        stopped_reports = await conn.watch_loop(interval_s=10.0, stop_event=stop)
        assert stopped_reports == []


# ── GitIngestConnector Tests ────────────────────────────────────────────────


async def test_git_ingest_connector_incremental_commits_files_and_tombstone(tmp_path: Path) -> None:
    # 1. Non-Git directory raises InvalidInputError
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    server = _FakeMemoHubServer()
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=server.make_transport()
    ) as client:
        non_git_conn = GitIngestConnector(
            client, GitIngestConfig(repo_dir=non_git, space_id="personal:owner")
        )
        with pytest.raises(InvalidInputError):
            await non_git_conn.sync_once()

        # 2. Empty Git repo (0 commits) handles gracefully
        empty_repo = tmp_path / "empty_repo"
        _init_temp_git_repo(empty_repo)
        empty_conn = GitIngestConnector(
            client, GitIngestConfig(repo_dir=empty_repo, space_id="personal:owner")
        )
        empty_report = await empty_conn.sync_once()
        assert isinstance(empty_report, GitIngestReport)
        assert empty_report.head_sha == ""
        assert empty_report.ingested_commits == 0
        assert empty_report.ingested_files == 0
        assert empty_report.errors == []

        # 3. Real Git repo with commits, Chinese docs, code, and tracked secret files
        repo_dir = tmp_path / "sample_repo"
        _init_temp_git_repo(repo_dir)
        (repo_dir / "README.md").write_text("# 项目说明\n初始化版本\n", encoding="utf-8")
        (repo_dir / "src").mkdir()
        (repo_dir / "src" / "app.py").write_text(
            "def greet() -> str:\n    return 'hi'\n", encoding="utf-8"
        )
        (repo_dir / "文档").mkdir()
        (repo_dir / "文档" / "架构.md").write_text("# 中文路径测试\n", encoding="utf-8")
        # Even if accidentally tracked in git, secret files MUST NOT be ingested
        (repo_dir / ".env").write_text("SECRET_TOKEN=never_ingest\n", encoding="utf-8")
        (repo_dir / "tls.key").write_text("PRIVATE KEY DATA\n", encoding="utf-8")
        (repo_dir / "cert.pem").write_text("CERT DATA\n", encoding="utf-8")
        (repo_dir / "data.db").write_bytes(b"SQLite format 3\x00")
        _git(repo_dir, "add", ".")
        _git(
            repo_dir,
            "commit",
            "-m",
            "feat: initial commit 初始化",
            "-m",
            "Added README and app module.",
            env={
                "GIT_AUTHOR_DATE": "2026-05-01T09:30:00+08:00",
                "GIT_COMMITTER_DATE": "2026-05-01T09:30:00+08:00",
            },
        )
        sha1 = _git(repo_dir, "rev-parse", "HEAD")

        git_conn = GitIngestConnector(
            client,
            GitIngestConfig(
                repo_dir=repo_dir,
                space_id="personal:owner",
                connector_name="sample-git",
                max_commits=20,
                include_files=True,
            ),
        )
        r1 = await git_conn.sync_once()
        assert r1.head_sha == sha1
        assert r1.ingested_commits == 1
        assert r1.skipped_commits == 0
        assert r1.ingested_files == 3  # README.md, src/app.py, 文档/架构.md only!
        assert r1.skipped_files == 0
        assert r1.tombstoned_files == 0
        assert r1.errors == []

        # Verify commit URI, occurred_at, and zero secret ingestion
        commit_items = [
            item["body"]
            for item in server.retained
            if (item["body"].get("uri_hint") or "").startswith("mem://connectors/git/commits/")
        ]
        assert len(commit_items) == 1
        assert commit_items[0]["uri_hint"] == f"mem://connectors/git/commits/{sha1[:12]}.md"
        assert commit_items[0]["occurred_at"] == "2026-05-01T09:30:00+08:00"
        assert commit_items[0]["task_type"] == "rag_only"
        assert "feat: initial commit 初始化" in commit_items[0]["content"]
        assert "README.md" in commit_items[0]["content"]

        file_cursors = {
            k: v for k, v in server.cursors[r1.connector_id].items() if k.startswith("file:")
        }
        assert set(file_cursors.keys()) == {
            "file:README.md",
            "file:src/app.py",
            "file:文档/架构.md",
        }
        assert f"commit:{sha1}" in server.cursors[r1.connector_id]
        all_content = "\n".join(item["body"]["content"] for item in server.retained)
        assert "never_ingest" not in all_content
        assert "PRIVATE KEY DATA" not in all_content

        # 4. No-op rerun skips all commits & files
        r2 = await git_conn.sync_once()
        assert r2.head_sha == sha1
        assert r2.ingested_commits == 0
        assert r2.skipped_commits == 1
        assert r2.ingested_files == 0
        assert r2.skipped_files == 3
        assert r2.tombstoned_files == 0

        # 5. Modify README.md, delete src/app.py via git rm, add commit 2
        (repo_dir / "README.md").write_text("# 项目说明 v2\n更新内容\n", encoding="utf-8")
        _git(repo_dir, "rm", "src/app.py")
        _git(repo_dir, "add", "README.md")
        _git(
            repo_dir,
            "commit",
            "-m",
            "refactor: update README and remove app.py",
            env={
                "GIT_AUTHOR_DATE": "2026-05-02T14:00:00+08:00",
                "GIT_COMMITTER_DATE": "2026-05-02T14:00:00+08:00",
            },
        )
        sha2 = _git(repo_dir, "rev-parse", "HEAD")

        r3 = await git_conn.sync_once()
        assert r3.head_sha == sha2
        assert r3.ingested_commits == 1
        assert r3.skipped_commits == 1
        assert r3.ingested_files == 1
        assert r3.skipped_files == 1
        assert r3.tombstoned_files == 1
        assert server.tombstone_calls[-1]["external_ids"] == ["file:src/app.py"]
        # Commit cursors MUST remain active (never tombstoned!)
        assert server.cursors[r3.connector_id][f"commit:{sha1}"]["status"] == "active"
        assert server.cursors[r3.connector_id][f"commit:{sha2}"]["status"] == "active"
        assert server.cursors[r3.connector_id]["file:src/app.py"]["status"] == "tombstoned"


async def test_git_ingest_connector_commits_only_mode(tmp_path: Path) -> None:
    repo_dir = tmp_path / "commits_only_repo"
    _init_temp_git_repo(repo_dir)
    (repo_dir / "notes.md").write_text("hello", encoding="utf-8")
    _git(repo_dir, "add", "notes.md")
    _git(repo_dir, "commit", "-m", "chore: add notes")
    (repo_dir / "notes.md").write_text("hello v2", encoding="utf-8")
    _git(repo_dir, "add", "notes.md")
    _git(repo_dir, "commit", "-m", "chore: update notes")

    server = _FakeMemoHubServer()
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=server.make_transport()
    ) as client:
        conn = GitIngestConnector(
            client,
            GitIngestConfig(
                repo_dir=repo_dir,
                space_id="personal:owner",
                max_commits=1,
                include_files=False,
            ),
        )
        report = await conn.sync_once()
        assert report.ingested_commits == 1
        assert report.ingested_files == 0
        assert report.tombstoned_files == 0
        assert all(
            k.startswith("commit:") for k in server.cursors[report.connector_id]
        )
        assert f"commit:{report.head_sha}" in server.cursors[report.connector_id]


async def test_watch_connector_non_utf8_max_bytes_and_visibility(tmp_path: Path) -> None:
    root = tmp_path / "edge_dir"
    root.mkdir()
    (root / "valid.md").write_text("team doc", encoding="utf-8")
    (root / "corrupt.txt").write_bytes(b"\xff\xfe\xfa\xfb")
    (root / "too_big.md").write_text("x" * 2048, encoding="utf-8")

    server = _FakeMemoHubServer()
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=server.make_transport()
    ) as client:
        conn = DirectoryWatchConnector(
            client,
            WatchConfig(
                root_dir=root,
                space_id="team:eng",
                visibility=Visibility.TEAM,
                max_file_bytes=512,
            ),
        )
        report = await conn.sync_once()
        assert report.ingested_files == 1
        assert len(report.errors) == 1
        assert "corrupt.txt" in report.errors[0]
        assert server.retained[0]["body"]["visibility"] == "team"
        assert server.connectors_by_id[report.connector_id]["visibility"] == "team"


def test_connection_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMOHUB_URL", "http://127.0.0.1:9999/")
    monkeypatch.setenv("MEMOHUB_TENANT_ID", "t1")
    monkeypatch.setenv("MEMOHUB_USER_ID", "bob")
    monkeypatch.setenv("MEMOHUB_AGENT_ID", "cli-watch")
    monkeypatch.setenv("MEMOHUB_ROLES", "owner, admin")
    monkeypatch.setenv("MEMOHUB_API_KEY", "mh_sk_env_secret_value")
    monkeypatch.setenv("MEMOHUB_CONNECTOR_TIMEOUT_S", "45.5")

    cfg = ConnectorConnectionConfig.from_env()
    assert cfg.base_url == "http://127.0.0.1:9999"
    assert cfg.tenant_id == "t1"
    assert cfg.user_id == "bob"
    assert cfg.agent_id == "cli-watch"
    assert cfg.roles == ("owner", "admin")
    assert cfg.api_key == "mh_sk_env_secret_value"
    assert "mh_sk_env_secret_value" not in repr(cfg)
    assert cfg.timeout_s == 45.5


def test_connectors_thin_shell_ast_zero_violations() -> None:
    from tests.test_thin_shell_boundaries import find_thin_shell_violations

    connectors_dir = Path(__file__).resolve().parent.parent / "src" / "memohub" / "connectors"
    py_files = sorted(connectors_dir.rglob("*.py"))
    assert len(py_files) >= 4
    for py_path in py_files:
        violations = find_thin_shell_violations(
            py_path.read_text(encoding="utf-8"),
            package_parts=("memohub", "connectors"),
            filename=str(py_path),
        )
        assert not violations, "; ".join(violations)
