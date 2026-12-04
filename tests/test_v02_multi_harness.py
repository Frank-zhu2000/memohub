"""v0.2 M3 Batch 2 TDD tests: Multi-harness thin-shell adapters & extended AST gate."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CURSOR_DIR = REPO_ROOT / "plugins" / "cursor"
CODEX_DIR = REPO_ROOT / "plugins" / "codex"
OPENCODE_DIR = REPO_ROOT / "plugins" / "opencode"
ADAPTERS_DIR = REPO_ROOT / "src" / "memohub" / "adapters"
PROXY_DIR = REPO_ROOT / "src" / "memohub" / "proxy"

_FORBIDDEN_LICENSE_TERMS = ("openviking", "agpl", "memt-1.0", "polyform")
_WINDOWS_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/(?!/))")
_PLAINTEXT_SECRET_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b|"
    r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
    r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----)"
)


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body_text: str

    def json_body(self) -> dict[str, Any]:
        return json.loads(self.body_text) if self.body_text else {}


@dataclass
class MockRouteResponse:
    status: int = 200
    body: dict[str, Any] | str = field(default_factory=dict)
    delay_s: float = 0.0


class _ThreadedMockServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@contextmanager
def _run_mock_server(handler_fn: Any) -> Iterator[tuple[str, list[RecordedRequest]]]:
    """Run a lightweight local HTTP server on 127.0.0.1:0 with clean teardown."""
    recorded: list[RecordedRequest] = []
    stop_event = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            body_text = raw_body.decode("utf-8", errors="replace")
            headers = {k.lower(): v for k, v in self.headers.items()}
            req = RecordedRequest(
                method=method,
                path=self.path,
                headers=headers,
                body_text=body_text,
            )
            recorded.append(req)
            resp: MockRouteResponse = handler_fn(req)
            if resp.delay_s > 0:
                stop_event.wait(timeout=resp.delay_s)
            if stop_event.is_set():
                return

            payload = (
                resp.body.encode("utf-8")
                if isinstance(resp.body, str)
                else json.dumps(resp.body, ensure_ascii=False).encode("utf-8")
            )
            try:
                self.send_response(resp.status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = _ThreadedMockServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", recorded
    finally:
        stop_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _get_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_subprocess_env(env_overrides: dict[str, str] | None = None) -> dict[str, str]:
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
    return env


def _run_py_script(
    script_path: Path,
    args: list[str] | None = None,
    stdin_payload: str | dict[str, Any] = "",
    *,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-X", "utf8", str(script_path), *(args or [])]
    stdin_text = (
        json.dumps(stdin_payload, ensure_ascii=False)
        if isinstance(stdin_payload, dict)
        else stdin_payload
    )
    return subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=_clean_subprocess_env(env_overrides),
        timeout=10,
        check=False,
    )


def _assert_doc_hygiene(path: Path) -> str:
    assert path.is_file(), f"Missing expected deliverable: {path}"
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"Empty deliverable: {path}"
    lowered = text.lower()
    for term in _FORBIDDEN_LICENSE_TERMS:
        assert term not in lowered, f"Forbidden license term {term!r} found in {path}"
    assert not _WINDOWS_DRIVE_RE.search(text), f"Hardcoded Windows drive path in {path}"
    assert not _PLAINTEXT_SECRET_RE.search(text), f"Plaintext secret pattern in {path}"
    return text


# ==================== 1. Cursor Native Hook Thin Shell ====================


def test_cursor_hooks_json_and_readme_contract() -> None:
    """Cursor hooks.json uses version 1, -X utf8, quoted paths, and clean README."""
    hooks_json_path = CURSOR_DIR / "hooks.json"
    script_path = CURSOR_DIR / "scripts" / "memohub_cursor_hook.py"
    readme_path = CURSOR_DIR / "README.md"

    assert script_path.is_file()
    hooks_text = _assert_doc_hygiene(hooks_json_path)
    readme_text = _assert_doc_hygiene(readme_path)

    hooks_cfg = json.loads(hooks_text)
    assert hooks_cfg.get("version") == 1
    hooks_map = hooks_cfg.get("hooks", {})
    expected_actions = {
        "sessionStart": "session-start",
        "beforeSubmitPrompt": "before-submit",
        "stop": "stop",
    }
    assert set(hooks_map) == set(expected_actions)
    for event_name, action in expected_actions.items():
        entries = hooks_map[event_name]
        assert isinstance(entries, list) and len(entries) >= 1
        cmd = entries[0]["command"]
        assert cmd == (
            f'python -X utf8 "${{CURSOR_PLUGIN_ROOT}}/scripts/memohub_cursor_hook.py" {action}'
        )

    lowered_readme = readme_text.lower()
    assert "memohub_url" in lowered_readme
    assert "fail-open" in lowered_readme
    assert "utf8" in lowered_readme or "utf-8" in lowered_readme


def test_cursor_hook_subprocess_online_and_loopback_proxy_bypass(tmp_path: Path) -> None:
    """Cursor hook subprocess completes session-start/before-submit/stop & bypasses dead proxy."""
    script_path = CURSOR_DIR / "scripts" / "memohub_cursor_hook.py"
    space_id = "team:研发/一组"
    encoded_space = "team%3A%E7%A0%94%E5%8F%91%2F%E4%B8%80%E7%BB%84"
    base_env = {
        "MEMOHUB_TENANT_ID": "acme",
        "MEMOHUB_SPACE_ID": space_id,
        "MEMOHUB_USER_ID": "alice",
        "MEMOHUB_API_KEY": "mh-cursor-token",
    }

    profile_payload: dict[str, Any] = {
        "static_facts": ["偏好 uv 管理 Python"],
        "dynamic_context": ["正在验证 Cursor 原生 Hook"],
    }
    recall_payload: dict[str, Any] = {
        "items": [
            {
                "uri_path": "mem://team/研发/一组/conventions/deps.md",
                "text": "统一使用 uv，禁止全局 pip",
            }
        ]
    }

    def route(req: RecordedRequest) -> MockRouteResponse:
        if req.method == "GET" and req.path == f"/v1/spaces/{encoded_space}/profile/alice":
            return MockRouteResponse(status=200, body=profile_payload)
        if req.method == "POST" and req.path == f"/v1/spaces/{encoded_space}/recall":
            return MockRouteResponse(status=200, body=recall_payload)
        if req.method == "POST" and req.path == f"/v1/spaces/{encoded_space}/retain":
            return MockRouteResponse(
                status=202,
                body={"operation_id": "op_cur", "source_id": "src_cur", "status": "accepted"},
            )
        return MockRouteResponse(status=404, body={"detail": f"unexpected {req.method} {req.path}"})

    with _run_mock_server(route) as (base_url, recorded):
        env = {
            **base_env,
            "MEMOHUB_URL": base_url,
            # Dead ambient proxy proves loopback bypass
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }

        # 1. session-start -> JSON {continue: true, additional_context: "<memohub_profile>..."}
        res_start = _run_py_script(script_path, ["session-start"], {}, env_overrides=env)
        assert res_start.returncode == 0
        assert res_start.stderr == ""
        out_start = json.loads(res_start.stdout)
        assert out_start["continue"] is True
        ctx_start = out_start["additional_context"]
        assert ctx_start.startswith("<memohub_profile>\n")
        assert ctx_start.endswith("\n</memohub_profile>")
        assert "偏好 uv 管理 Python" in ctx_start
        assert "正在验证 Cursor 原生 Hook" in ctx_start
        assert recorded[-1].headers["x-agent-id"] == "cursor"
        assert recorded[-1].headers["authorization"] == "Bearer mh-cursor-token"

        # 1b. Empty profile -> silent stdout
        profile_payload = {"static_facts": [], "dynamic_context": []}
        res_empty = _run_py_script(script_path, ["session-start"], {}, env_overrides=env)
        assert res_empty.returncode == 0
        assert res_empty.stdout == ""

        # 2. before-submit skips slash commands and short prompts
        before_count = len(recorded)
        for skipped in ("/help", "hi", "   "):
            res_skip = _run_py_script(
                script_path, ["before-submit"], {"prompt": skipped}, env_overrides=env
            )
            assert res_skip.returncode == 0
            assert res_skip.stdout == ""
        assert len(recorded) == before_count

        # 2b. before-submit recalls using prompt / user_prompt / input fallbacks
        for field_name in ("prompt", "user_prompt", "input"):
            res_recall = _run_py_script(
                script_path,
                ["before-submit"],
                {field_name: "依赖管理"},
                env_overrides=env,
            )
            assert res_recall.returncode == 0
            assert res_recall.stderr == ""
            out_recall = json.loads(res_recall.stdout)
            assert out_recall["continue"] is True
            assert out_recall["additional_context"] == (
                "<memohub_recall>\n"
                "- [mem://team/研发/一组/conventions/deps.md] 统一使用 uv，禁止全局 pip\n"
                "</memohub_recall>"
            )
            assert recorded[-1].json_body() == {
                "query": "依赖管理",
                "subject_id": "alice",
                "budget_tokens": 1024,
                "top_k": 5,
                "include_profile": False,
            }

        # 3. stop guard when stop_hook_active=True
        before_stop = len(recorded)
        res_guard = _run_py_script(
            script_path,
            ["stop"],
            {"stop_hook_active": True, "transcript_summary": "must skip"},
            env_overrides=env,
        )
        assert res_guard.returncode == 0
        assert res_guard.stdout == ""
        assert len(recorded) == before_stop

        # 3b. stop with Chinese UTF-8 JSONL transcript tail & bounded max chars
        cn_dir = tmp_path / "中文工作区"
        cn_dir.mkdir(parents=True)
        transcript_file = cn_dir / "cursor-会话.jsonl"
        transcript_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {"role": "user", "content": "旧记录：" + ("甲" * 100)},
                        ensure_ascii=False,
                    ),
                    "{broken-json",
                    json.dumps({"role": "user", "content": "确认依赖规范"}, ensure_ascii=False),
                    json.dumps(
                        {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "已确认使用 uv 规范。"}],
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res_stop_jsonl = _run_py_script(
            script_path,
            ["stop"],
            {
                "transcript_path": str(transcript_file),
                "conversation_id": "conv-01",
                "session_id": "sess-01",
                "cwd": str(cn_dir),
            },
            env_overrides={**env, "MEMOHUB_HOOK_STOP_MAX_CHARS": "60"},
        )
        assert res_stop_jsonl.returncode == 0
        assert res_stop_jsonl.stdout == ""
        body_jsonl = recorded[-1].json_body()
        assert body_jsonl["kind"] == "conversation"
        assert body_jsonl["subject_id"] == "alice"
        assert body_jsonl["metadata"] == {
            "harness": "cursor",
            "conversation_id": "conv-01",
            "session_id": "sess-01",
            "cwd": str(cn_dir),
        }
        assert len(body_jsonl["content"]) <= 60
        assert "确认依赖规范" in body_jsonl["content"]
        assert "已确认使用 uv 规范。" in body_jsonl["content"]
        assert "旧记录" not in body_jsonl["content"]

        # 3c. stop with messages list fallback
        res_stop_msgs = _run_py_script(
            script_path,
            ["stop"],
            {
                "messages": [
                    {"role": "user", "content": "请总结本轮修改"},
                    {"role": "assistant", "content": "已完成 Cursor Hook 薄壳接入"},
                ]
            },
            env_overrides=env,
        )
        assert res_stop_msgs.returncode == 0
        assert res_stop_msgs.stdout == ""
        msgs_content = recorded[-1].json_body()["content"]
        assert "请总结本轮修改" in msgs_content
        assert "已完成 Cursor Hook 薄壳接入" in msgs_content

        # 3d. stop with last_user_message / last_assistant_message fallback
        res_stop_last = _run_py_script(
            script_path,
            ["stop"],
            {
                "last_user_message": "部署端口是多少？",
                "last_assistant_message": "Core API 默认 8765。",
            },
            env_overrides=env,
        )
        assert res_stop_last.returncode == 0
        assert res_stop_last.stdout == ""
        last_content = recorded[-1].json_body()["content"]
        assert "部署端口是多少？" in last_content
        assert "Core API 默认 8765。" in last_content


def test_cursor_hook_strict_fail_open_matrix(tmp_path: Path) -> None:
    """Cursor hook ALWAYS exits 0 with empty stdout on offline/timeout/500/malformed inputs."""
    script_path = CURSOR_DIR / "scripts" / "memohub_cursor_hook.py"
    dead_port = _get_unused_port()
    offline_env = {"MEMOHUB_URL": f"http://127.0.0.1:{dead_port}"}

    for action, payload in (
        ("session-start", {}),
        ("before-submit", {"prompt": "查询项目依赖规范"}),
        ("stop", {"transcript_summary": "记录本轮会话"}),
    ):
        res = _run_py_script(script_path, [action], payload, env_overrides=offline_env)
        assert res.returncode == 0
        assert res.stdout == ""
        assert res.stderr == ""

    # HTTP 500 + debug redaction
    def err_route(_req: RecordedRequest) -> MockRouteResponse:
        return MockRouteResponse(status=500, body={"detail": "db down"})

    with _run_mock_server(err_route) as (err_url, _):
        res_500 = _run_py_script(
            script_path,
            ["before-submit"],
            {"prompt": "查询规范"},
            env_overrides={"MEMOHUB_URL": err_url},
        )
        assert res_500.returncode == 0
        assert res_500.stdout == ""
        assert res_500.stderr == ""

        res_dbg = _run_py_script(
            script_path,
            ["session-start"],
            {},
            env_overrides={
                "MEMOHUB_URL": err_url,
                "MEMOHUB_API_KEY": "mh-cursor-secret-99",
                "MEMOHUB_HOOK_DEBUG": "1",
            },
        )
        assert res_dbg.returncode == 0
        assert res_dbg.stdout == ""
        assert "mh-cursor-secret-99" not in res_dbg.stderr
        assert res_dbg.stderr.strip() != ""

    # Timeout fail-open
    with _run_mock_server(lambda _r: MockRouteResponse(status=200, body={}, delay_s=0.8)) as (
        slow_url,
        _,
    ):
        t0 = time.monotonic()
        res_slow = _run_py_script(
            script_path,
            ["session-start"],
            {},
            env_overrides={"MEMOHUB_URL": slow_url, "MEMOHUB_HOOK_TIMEOUT_MS": "200"},
        )
        elapsed = time.monotonic() - t0
        assert res_slow.returncode == 0
        assert res_slow.stdout == ""
        assert res_slow.stderr == ""
        assert elapsed < 1.5

    # Malformed stdin, missing/unknown action, missing transcript file
    for args, raw_in in (
        (["before-submit"], "{not-json"),
        (["session-start"], "[1,2]"),
        ([], "{}"),
        (["unknown-action"], "{}"),
        (["stop"], json.dumps({"transcript_path": str(tmp_path / "missing.jsonl")})),
    ):
        res = _run_py_script(script_path, args, raw_in, env_overrides=offline_env)
        assert res.returncode == 0
        assert res.stdout == ""
        assert res.stderr == ""


# ==================== 2. Codex CLI Native Notify Thin Shell ====================


def test_codex_config_example_and_readme_contract() -> None:
    """Codex config.example.toml is valid UTF-8 TOML with notify + MCP + PYTHONUTF8=1."""
    script_path = CODEX_DIR / "scripts" / "memohub_codex_notify.py"
    toml_path = CODEX_DIR / "config.example.toml"
    readme_path = CODEX_DIR / "README.md"

    assert script_path.is_file()
    toml_text = _assert_doc_hygiene(toml_path)
    readme_text = _assert_doc_hygiene(readme_path)

    parsed = tomllib.loads(toml_text)
    notify_cmd = parsed.get("notify")
    assert isinstance(notify_cmd, list)
    assert notify_cmd[:3] == ["python", "-X", "utf8"]
    assert any("memohub_codex_notify.py" in part for part in notify_cmd)

    mcp_servers = parsed.get("mcp_servers", {})
    assert "memohub" in mcp_servers
    env_block = mcp_servers["memohub"].get("env", {})
    assert env_block.get("PYTHONUTF8") == "1"

    lowered = readme_text.lower()
    assert "notify" in lowered
    assert "fail-open" in lowered
    assert "utf8" in lowered or "utf-8" in lowered


def test_codex_notify_subprocess_argv_stdin_and_fail_open() -> None:
    """Codex notify parses argv[1] & stdin JSON, retains harness='codex', and is 100% Fail-Open."""
    script_path = CODEX_DIR / "scripts" / "memohub_codex_notify.py"

    def route(req: RecordedRequest) -> MockRouteResponse:
        if req.method == "POST" and req.path == "/v1/spaces/personal%3Aowner/retain":
            return MockRouteResponse(
                status=202,
                body={"operation_id": "op_codex", "source_id": "src_codex", "status": "accepted"},
            )
        return MockRouteResponse(status=404, body={"detail": f"unexpected {req.method} {req.path}"})

    with _run_mock_server(route) as (base_url, recorded):
        env = {
            "MEMOHUB_URL": base_url,
            "MEMOHUB_API_KEY": "mh-codex-token",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }

        # 1. argv[1] payload (standard Codex CLI agent-turn-complete event)
        argv_payload = json.dumps(
            {
                "type": "agent-turn-complete",
                "thread-id": "thr-01",
                "turn-id": "turn-02",
                "cwd": "/workspace/memohub",
                "input-messages": ["如何运行 MemoHub 回归测试？"],
                "last-assistant-message": "运行 uv run pytest -v -W error。",
            },
            ensure_ascii=False,
        )
        res_argv = _run_py_script(script_path, [argv_payload], "", env_overrides=env)
        assert res_argv.returncode == 0
        assert res_argv.stdout == ""
        assert res_argv.stderr == ""
        assert len(recorded) == 1
        assert recorded[0].headers["x-agent-id"] == "codex"
        assert recorded[0].headers["authorization"] == "Bearer mh-codex-token"
        body1 = recorded[0].json_body()
        assert body1["kind"] == "conversation"
        assert body1["subject_id"] == "owner"
        assert body1["metadata"] == {
            "harness": "codex",
            "thread_id": "thr-01",
            "turn_id": "turn-02",
            "cwd": "/workspace/memohub",
        }
        assert "如何运行 MemoHub 回归测试？" in body1["content"]
        assert "运行 uv run pytest -v -W error。" in body1["content"]

        # 2. stdin JSON fallback with snake_case fields + max_chars bounding
        res_stdin = _run_py_script(
            script_path,
            [],
            {
                "input_messages": ["旧消息：" + ("甲" * 90), "确认编码规范"],
                "last_assistant_message": "始终显式使用 UTF-8。",
                "thread_id": "thr-02",
            },
            env_overrides={**env, "MEMOHUB_HOOK_STOP_MAX_CHARS": "60"},
        )
        assert res_stdin.returncode == 0
        assert res_stdin.stdout == ""
        assert res_stdin.stderr == ""
        assert len(recorded) == 2
        body2 = recorded[1].json_body()
        assert body2["metadata"]["harness"] == "codex"
        assert body2["metadata"]["thread_id"] == "thr-02"
        assert len(body2["content"]) <= 60
        assert "确认编码规范" in body2["content"]
        assert "始终显式使用 UTF-8。" in body2["content"]
        assert "旧消息" not in body2["content"]

        # 3. Unrecognized non-turn event type ignored cleanly (no HTTP call)
        res_ignore = _run_py_script(
            script_path,
            [json.dumps({"type": "heartbeat", "status": "ok"})],
            "",
            env_overrides=env,
        )
        assert res_ignore.returncode == 0
        assert res_ignore.stdout == ""
        assert len(recorded) == 2

    # 4. Fail-Open matrix: unreachable port, malformed JSON, empty input, debug redaction
    dead_port = _get_unused_port()
    offline_env = {"MEMOHUB_URL": f"http://127.0.0.1:{dead_port}"}
    for args, raw_in in (
        ([json.dumps({"type": "agent-turn-complete", "last-assistant-message": "离线消息"})], ""),
        (["{bad-json"], ""),
        ([], "{bad-stdin"),
        ([], ""),
        (["[1, 2, 3]"], ""),
    ):
        res = _run_py_script(script_path, args, raw_in, env_overrides=offline_env)
        assert res.returncode == 0
        assert res.stdout == ""
        assert res.stderr == ""

    res_dbg = _run_py_script(
        script_path,
        [json.dumps({"type": "agent-turn-complete", "last-assistant-message": "debug test"})],
        "",
        env_overrides={
            **offline_env,
            "MEMOHUB_API_KEY": "mh-codex-secret-88",
            "MEMOHUB_HOOK_DEBUG": "1",
        },
    )
    assert res_dbg.returncode == 0
    assert res_dbg.stdout == ""
    assert "mh-codex-secret-88" not in res_dbg.stderr
    assert res_dbg.stderr.strip() != ""


def test_codex_notify_skips_interactive_tty_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex notify invoked with no args on an interactive TTY must NOT block reading stdin."""
    import importlib.util

    script_path = CODEX_DIR / "scripts" / "memohub_codex_notify.py"
    spec = importlib.util.spec_from_file_location("codex_notify_under_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakeTtyStdin:
        def isatty(self) -> bool:
            return True

        def read(self) -> str:
            raise AssertionError("Must not call stdin.read() on an interactive TTY")

    monkeypatch.setattr(sys, "argv", [str(script_path)])
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin())
    assert mod._read_event_payload() is None


# ==================== 3. OpenCode Native ESM Plugin ====================


def test_opencode_static_contract_and_node_esm_smoke() -> None:
    """OpenCode plugin has zero runtime deps, pure fetch+AbortSignal.timeout, and Fail-Open ESM."""
    pkg_path = OPENCODE_DIR / "package.json"
    entry_path = OPENCODE_DIR / "index.mjs"
    readme_path = OPENCODE_DIR / "README.md"

    pkg_text = _assert_doc_hygiene(pkg_path)
    entry_text = _assert_doc_hygiene(entry_path)
    readme_text = _assert_doc_hygiene(readme_path)

    pkg = json.loads(pkg_text)
    assert pkg["name"] == "@memohub/opencode-plugin"
    assert pkg["version"] == "0.2.0"
    assert pkg["type"] == "module"
    assert pkg["main"] == "index.mjs"
    assert pkg["exports"] == {".": "./index.mjs"}
    assert pkg.get("dependencies", {}) == {}
    assert not pkg.get("devDependencies")

    # Static contract assertions on index.mjs
    assert "fetch" in entry_text
    assert "AbortSignal.timeout" in entry_text
    assert "export function loadConfig" in entry_text
    assert "export function createMemoHubPlugin" in entry_text
    assert "export default createMemoHubPlugin" in entry_text
    assert "experimental.chat.system.transform" in entry_text
    assert "try" in entry_text and "catch" in entry_text
    lowered_entry = entry_text.lower()
    for forbidden in ("sqlite", "psycopg", "jieba", "memohub.core", "memohub.storage", "pgvector"):
        assert forbidden not in lowered_entry, f"Forbidden token {forbidden!r} in index.mjs"
    assert "fail-open" in readme_text.lower()

    node_bin = shutil.which("node")
    if not node_bin:
        return

    # Real Node ESM smoke test against local mock HTTP server (online + offline Fail-Open)
    def route(req: RecordedRequest) -> MockRouteResponse:
        if req.method == "GET" and req.path == "/v1/spaces/team%3Aeng/profile/alice":
            return MockRouteResponse(
                status=200,
                body={
                    "static_facts": ["偏好纯标准库零依赖薄壳"],
                    "dynamic_context": ["正在验证 OpenCode ESM 插件"],
                },
            )
        if req.method == "POST" and req.path == "/v1/spaces/team%3Aeng/recall":
            return MockRouteResponse(
                status=200,
                body={
                    "items": [
                        {
                            "uri_path": "mem://team/eng/rules/uv.md",
                            "text": "统一使用 uv 管理 Python 依赖",
                        }
                    ]
                },
            )
        if req.method == "POST" and req.path == "/v1/spaces/team%3Aeng/retain":
            return MockRouteResponse(
                status=202,
                body={"operation_id": "op_oc", "source_id": "src_oc", "status": "accepted"},
            )
        return MockRouteResponse(status=404, body={"detail": f"unexpected {req.method} {req.path}"})

    dead_port = _get_unused_port()
    with _run_mock_server(route) as (base_url, recorded):
        node_script = """
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const modUrl = pathToFileURL(process.env.OPENCODE_ENTRY_PATH).href;
const mod = await import(modUrl);

const defaultCfg = mod.loadConfig({});
assert.equal(defaultCfg.agentId, "opencode");
assert.equal(defaultCfg.timeoutMs, 1500);

const plugin = mod.createMemoHubPlugin({
  baseUrl: process.env.TEST_MEMOHUB_URL,
  tenantId: "acme",
  spaceId: "team:eng",
  userId: "alice",
  apiKey: "mh-opencode-key",
});
assert.equal(plugin.name, "memohub-memory");

// Online beforePrompt
const bp = await plugin.beforePrompt({ prompt: "如何管理 Python 依赖？" });
assert.ok(bp.additionalContext.includes("<memohub_profile>"));
assert.ok(bp.additionalContext.includes("偏好纯标准库零依赖薄壳"));
assert.ok(bp.additionalContext.includes("<memohub_recall>"));
assert.ok(bp.additionalContext.includes("统一使用 uv 管理 Python 依赖"));
assert.equal(bp.items.length, 1);

// Online slash command skips recall (only profile returned)
const bpSlash = await plugin.beforePrompt({ prompt: "/clear" });
assert.equal(bpSlash.items.length, 0);

// Online experimental.chat.system.transform
const sysOut = { system: ["Base system prompt"] };
await plugin["experimental.chat.system.transform"]({ prompt: "依赖管理策略" }, sysOut);
assert.equal(sysOut.system.length, 2);
assert.ok(sysOut.system[1].includes("<memohub_recall>"));

// Online afterTurn
const ret = await plugin.afterTurn({
  userMessage: "请确认测试命令",
  assistantMessage: "运行 uv run pytest -v -W error",
  sessionId: "oc-sess-1",
});
assert.equal(ret.retained, true);
assert.equal(ret.status, 202);

// Offline Fail-Open (must never throw)
const offline = mod.createMemoHubPlugin({
  baseUrl: process.env.TEST_DEAD_URL,
  timeoutMs: 300,
});
const offBp = await offline.beforePrompt({ prompt: "离线查询测试" });
assert.deepEqual(offBp, { additionalContext: "", profile: null, items: [] });

const offRet = await offline.afterTurn({
  userMessage: "离线保存",
  assistantMessage: "应静默返回 retained=false",
});
assert.deepEqual(offRet, { retained: false });

const offSysOut = { system: ["Keep intact"] };
await offline["experimental.chat.system.transform"]({ prompt: "离线测试" }, offSysOut);
assert.deepEqual(offSysOut.system, ["Keep intact"]);

// Null params must NEVER throw and return safe Fail-Open results
const nullOnlineBp = await plugin.beforePrompt(null);
assert.equal(Array.isArray(nullOnlineBp.items), true);
assert.equal(nullOnlineBp.items.length, 0);
const nullOnlineRet = await plugin.afterTurn(null);
assert.deepEqual(nullOnlineRet, { retained: false });
const nullOfflineBp = await offline.beforePrompt(null);
assert.deepEqual(nullOfflineBp, { additionalContext: "", profile: null, items: [] });
const nullOfflineRet = await offline.afterTurn(null);
assert.deepEqual(nullOfflineRet, { retained: false });

// Concurrency: beforePrompt executes /profile and /recall in parallel (maxInFlight === 2)
let inFlight = 0;
let maxInFlight = 0;
const concurrentPlugin = mod.createMemoHubPlugin({
  baseUrl: "http://127.0.0.1:8765",
  timeoutMs: 1000,
  fetchImpl: async (url) => {
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((resolve) => setTimeout(resolve, 40));
    inFlight -= 1;
    if (String(url).includes("/profile/")) {
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ static_facts: ["并行画像"], dynamic_context: [] }),
      };
    }
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ items: [{ uri_path: "mem://c", text: "并行召回" }] }),
    };
  },
});
const concRes = await concurrentPlugin.beforePrompt({ prompt: "验证并发请求" });
assert.equal(maxInFlight, 2);
assert.ok(concRes.additionalContext.includes("并行画像"));
assert.ok(concRes.additionalContext.includes("并行召回"));

// Non-OK HTTP response cancels resp.body to avoid Undici socket leaks
let cancelCalls = 0;
const errorBodyPlugin = mod.createMemoHubPlugin({
  baseUrl: "http://127.0.0.1:8765",
  timeoutMs: 1000,
  fetchImpl: async () => ({
    ok: false,
    status: 503,
    body: {
      cancel: async () => {
        cancelCalls += 1;
      },
    },
  }),
});
const errBp = await errorBodyPlugin.beforePrompt({ prompt: "服务端错误测试" });
assert.deepEqual(errBp, { additionalContext: "", profile: null, items: [] });
assert.equal(cancelCalls, 2);

console.log("OPENCODE_ESM_OK");
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env={
                **_clean_subprocess_env(),
                "OPENCODE_ENTRY_PATH": str(entry_path),
                "TEST_MEMOHUB_URL": base_url,
                "TEST_DEAD_URL": f"http://127.0.0.1:{dead_port}",
            },
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Node smoke test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        )
        assert "OPENCODE_ESM_OK" in proc.stdout

        retain_reqs = [r for r in recorded if r.path.endswith("/retain")]
        assert len(retain_reqs) == 1
        assert retain_reqs[0].headers["x-agent-id"] == "opencode"
        assert retain_reqs[0].headers["authorization"] == "Bearer mh-opencode-key"
        retain_body = retain_reqs[0].json_body()
        assert retain_body["metadata"] == {"harness": "opencode", "session_id": "oc-sess-1"}
        assert "请确认测试命令" in retain_body["content"]


# ==================== 4. AgentScope Zero-Heavy-Dependency Adapter ====================


class _DuckMsg:
    """Minimal AgentScope-like Msg duck type without importing agentscope."""

    def __init__(self, name: str, content: Any, role: str = "user") -> None:
        self.name = name
        self.content = content
        self.role = role


@pytest.mark.asyncio
async def test_agentscope_adapter_zero_dep_async_sync_and_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AgentScope adapter requires zero agentscope package and supports async/sync + Fail-Open."""
    from memohub.adapters import AgentScopeMemoryConfig, MemoHubAgentScopeMemory
    from memohub.adapters.agentscope import _default_async_client, _default_sync_client

    assert "agentscope" not in sys.modules
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "agentscope" not in pyproject_text.lower()

    # Loopback default clients disable env proxy hijacking
    async_c = _default_async_client("http://127.0.0.1:8765", 2.0)
    try:
        assert async_c._trust_env is False
    finally:
        await async_c.aclose()
    sync_c = _default_sync_client("http://127.0.0.1:8765", 2.0)
    try:
        assert sync_c._trust_env is False
    finally:
        sync_c.close()

    # Config from_env
    monkeypatch.setenv("MEMOHUB_URL", "http://127.0.0.1:8765/")
    monkeypatch.setenv("MEMOHUB_API_KEY", "mh-as-env-key")
    monkeypatch.setenv("MEMOHUB_TENANT_ID", "acme")
    monkeypatch.setenv("MEMOHUB_SPACE_ID", "team:eng")
    monkeypatch.setenv("MEMOHUB_USER_ID", "alice")
    monkeypatch.delenv("MEMOHUB_AGENT_ID", raising=False)
    env_cfg = AgentScopeMemoryConfig.from_env()
    assert env_cfg.base_url == "http://127.0.0.1:8765"
    assert env_cfg.api_key == "mh-as-env-key"
    assert env_cfg.agent_id == "agentscope"
    assert env_cfg.fail_open is True

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.raw_path == b"/v1/spaces/team%3Aeng/retain":
            return httpx.Response(202, json={"operation_id": "op_as", "source_id": "src_as"})
        if request.url.raw_path == b"/v1/spaces/team%3Aeng/recall":
            return httpx.Response(
                200,
                json={
                    "profile": {
                        "static_facts": ["偏好 uv 工具链"],
                        "dynamic_context": ["推进 v0.2 M3"],
                    },
                    "items": [
                        {"uri_path": "mem://team/eng/prefs.md", "text": "禁止全局 pip"},
                    ],
                },
            )
        if request.url.raw_path == b"/v1/spaces/team%3Aeng/profile/alice":
            return httpx.Response(
                200,
                json={"static_facts": ["偏好 uv 工具链"], "dynamic_context": []},
            )
        return httpx.Response(404, json={"detail": "not found"})

    cfg = AgentScopeMemoryConfig(
        base_url="http://127.0.0.1:8765",
        api_key="mh-as-secret-123",
        tenant_id="acme",
        space_id="team:eng",
        user_id="alice",
        agent_id="agentscope",
        fail_open=True,
    )
    mem = MemoHubAgentScopeMemory(
        cfg,
        async_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=t
        ),
        sync_client_factory=lambda t: httpx.Client(
            transport=httpx.MockTransport(handler), timeout=t
        ),
    )

    # 1. record_to_memory
    rec_res = await mem.record_to_memory(
        thinking="用户声明了包管理规范",
        content=["统一使用 uv", "禁止全局 pip"],
        visibility="team",
        metadata={"source": "unit"},
    )
    assert rec_res["retained"] is True
    assert rec_res["operation_id"] == "op_as"
    req_rec = captured[-1]
    assert req_rec.headers["authorization"] == "Bearer mh-as-secret-123"
    assert req_rec.headers["x-agent-id"] == "agentscope"
    rec_body = json.loads(req_rec.content.decode("utf-8"))
    assert rec_body["visibility"] == "team"
    assert rec_body["metadata"]["harness"] == "agentscope"
    assert rec_body["metadata"]["source"] == "unit"
    assert "统一使用 uv" in rec_body["content"]

    # 2. retrieve_from_memory
    items = await mem.retrieve_from_memory(["依赖", "uv"], limit=3, as_of="2026-01-01T00:00:00Z")
    assert len(items) == 1
    assert items[0]["text"] == "禁止全局 pip"
    recall_body = json.loads(captured[-1].content.decode("utf-8"))
    assert recall_body["query"] == "依赖 uv"
    assert recall_body["top_k"] == 3
    assert recall_body["as_of"] == "2026-01-01T00:00:00Z"

    # 3. record & retrieve with duck-typed Msg objects (including multimodal text blocks)
    msgs = [
        _DuckMsg(
            name="Alice",
            role="user",
            content=[
                {"type": "image", "url": "https://example.com/x.png"},
                {"type": "text", "text": "请问项目使用什么依赖工具？"},
            ],
        ),
        {"role": "assistant", "content": "统一使用 uv。"},
    ]
    rec2 = await mem.record(msgs)
    assert rec2["retained"] is True
    rec2_body = json.loads(captured[-1].content.decode("utf-8"))
    assert "请问项目使用什么依赖工具？" in rec2_body["content"]
    assert "统一使用 uv。" in rec2_body["content"]

    ctx_text = await mem.retrieve(_DuckMsg("Alice", "依赖管理策略"))
    assert "<memohub_profile>" in ctx_text
    assert "偏好 uv 工具链" in ctx_text
    assert "<memohub_recall>" in ctx_text
    assert "禁止全局 pip" in ctx_text

    # 4. get_profile
    prof = await mem.get_profile()
    assert prof["static_facts"] == ["偏好 uv 工具链"]

    # 5. Sync wrappers work safely EVEN inside a running asyncio event loop
    sync_rec = mem.record_sync("同步记录一条记忆")
    assert sync_rec["retained"] is True
    sync_ctx = mem.retrieve_sync({"role": "user", "content": "依赖管理策略"})
    assert "<memohub_recall>" in sync_ctx


@pytest.mark.asyncio
async def test_agentscope_fail_open_strict_and_secret_redaction() -> None:
    """fail_open=True degrades silently with redacted error; fail_open=False raises redacted."""
    from memohub.adapters import AgentScopeMemoryConfig, MemoHubAgentScopeMemory

    secret_key = "mh-super-secret-as-999"

    def boom_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach upstream using {secret_key}")

    def err500_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"server failed with {secret_key}")

    # Fail-open=True (default)
    for fn in (boom_handler, err500_handler):
        mem_open = MemoHubAgentScopeMemory(
            AgentScopeMemoryConfig(api_key=secret_key, fail_open=True),
            async_client_factory=lambda t, h=fn: httpx.AsyncClient(
                transport=httpx.MockTransport(h), timeout=t
            ),
            sync_client_factory=lambda t, h=fn: httpx.Client(
                transport=httpx.MockTransport(h), timeout=t
            ),
        )
        res = await mem_open.record_to_memory(content="离线记忆")
        assert res["retained"] is False
        assert secret_key not in json.dumps(res)

        assert await mem_open.retrieve_from_memory("查询") == []
        assert await mem_open.retrieve("查询") == ""
        assert await mem_open.get_profile() == {}

        sync_res = mem_open.record_sync("同步离线")
        assert sync_res["retained"] is False
        assert secret_key not in json.dumps(sync_res)
        assert mem_open.retrieve_sync("同步查询") == ""

    # Fail-open=False -> raises redacted RuntimeError without leaking api_key
    mem_strict = MemoHubAgentScopeMemory(
        AgentScopeMemoryConfig(api_key=secret_key, fail_open=False),
        async_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(boom_handler), timeout=t
        ),
        sync_client_factory=lambda t: httpx.Client(
            transport=httpx.MockTransport(boom_handler), timeout=t
        ),
    )
    with pytest.raises(RuntimeError) as exc_rec:
        await mem_strict.record("严格模式写入")
    assert secret_key not in str(exc_rec.value)
    assert "[REDACTED]" in str(exc_rec.value)

    with pytest.raises(RuntimeError) as exc_ret:
        await mem_strict.retrieve_from_memory("严格模式召回")
    assert secret_key not in str(exc_ret.value)

    with pytest.raises(RuntimeError) as exc_sync:
        mem_strict.retrieve_sync("严格模式同步召回")
    assert secret_key not in str(exc_sync.value)


@pytest.mark.asyncio
async def test_agentscope_fail_open_guards_none_thinking_and_hostile_msg() -> None:
    """record_to_memory(thinking=None) succeeds and hostile duck-typed Msgs obey fail_open=True."""
    from memohub.adapters import AgentScopeMemoryConfig, MemoHubAgentScopeMemory

    captured: list[httpx.Request] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/retain"):
            return httpx.Response(202, json={"operation_id": "op_none_thinking"})
        return httpx.Response(200, json={"items": []})

    class _HostileMsg:
        def get_text_content(self) -> str:
            raise RuntimeError("hostile duck msg failed")

    mem_open = MemoHubAgentScopeMemory(
        AgentScopeMemoryConfig(api_key="mh-hostile-secret", fail_open=True),
        async_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(ok_handler), timeout=t
        ),
        sync_client_factory=lambda t: httpx.Client(
            transport=httpx.MockTransport(ok_handler), timeout=t
        ),
    )

    # 1. thinking=None must NOT crash and should retain normally
    res_none = await mem_open.record_to_memory(thinking=None, content="允许 thinking 为 None")
    assert res_none["retained"] is True
    assert res_none["operation_id"] == "op_none_thinking"
    retained_body = json.loads(captured[-1].content.decode("utf-8"))
    assert "允许 thinking 为 None" in retained_body["content"]
    assert "thinking" not in retained_body["metadata"]

    # 2. Hostile duck-typed Msg whose get_text_content() raises MUST be guarded by fail_open=True
    hostile = _HostileMsg()
    res_rec_mem = await mem_open.record_to_memory(content=hostile)
    assert res_rec_mem["retained"] is False
    assert "error" in res_rec_mem

    res_rec = await mem_open.record(hostile)
    assert res_rec["retained"] is False
    assert "error" in res_rec

    assert await mem_open.retrieve_from_memory(hostile) == []  # type: ignore[arg-type]
    assert await mem_open.retrieve(hostile) == ""

    res_sync = mem_open.record_sync(hostile)
    assert res_sync["retained"] is False
    assert "error" in res_sync
    assert mem_open.retrieve_sync(hostile) == ""

    # 3. With fail_open=False, hostile Msg raises RuntimeError
    mem_strict = MemoHubAgentScopeMemory(
        AgentScopeMemoryConfig(api_key="mh-hostile-secret", fail_open=False),
        async_client_factory=lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(ok_handler), timeout=t
        ),
        sync_client_factory=lambda t: httpx.Client(
            transport=httpx.MockTransport(ok_handler), timeout=t
        ),
    )
    with pytest.raises(RuntimeError, match="hostile duck msg failed"):
        await mem_strict.record(hostile)


@pytest.mark.asyncio
async def test_agentscope_end_to_end_with_real_memohub_core_app(tmp_path: Path) -> None:
    """Verify MemoHubAgentScopeMemory wire compatibility against real MemoHub Core FastAPI."""
    from memohub.adapters import AgentScopeMemoryConfig, MemoHubAgentScopeMemory
    from memohub.api.app import app as core_app
    from memohub.api.app import get_engine, get_request_context
    from memohub.config import Settings
    from memohub.core.engine import MemoHubEngine
    from memohub.core.guard import WriteGuard
    from memohub.core.uri_projector import UriProjector
    from memohub.models import RequestContext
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
    repo = SqliteRepository(str(tmp_path / "as_e2e.db"), embedding_dim=16)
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
        tenant_id="local", user_id="owner", agent_id="agentscope", roles=["owner"]
    )
    core_app.dependency_overrides[get_engine] = lambda: engine
    core_app.dependency_overrides[get_request_context] = _header_request_context
    try:
        mem = MemoHubAgentScopeMemory(
            AgentScopeMemoryConfig(
                base_url="http://127.0.0.1:8765",
                tenant_id="local",
                space_id="personal:owner",
                user_id="owner",
                agent_id="agentscope",
                fail_open=False,
            ),
            async_client_factory=lambda t: httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app),
                base_url="http://127.0.0.1:8765",
                timeout=t,
            ),
        )

        rec = await mem.record(
            [_DuckMsg("Owner", "用户偏好使用 uv 管理 Python 虚拟环境", role="user")]
        )
        assert rec["retained"] is True
        assert await engine.flush_buffer(owner_ctx, "personal:owner", "owner") >= 1

        items = await mem.retrieve_from_memory("uv Python 虚拟环境")
        assert any("uv" in str(item.get("text", "")).lower() for item in items)

        rendered = await mem.retrieve(_DuckMsg("Owner", "uv Python 虚拟环境"))
        assert "<memohub_recall>" in rendered
        assert "uv" in rendered.lower()

        profile = await mem.get_profile()
        assert profile["subject_id"] == "owner"
    finally:
        core_app.dependency_overrides.clear()
        await engine.stop()
        await repo.close()


# ==================== 5. Extended AST Thin-Shell Boundary Gate ====================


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


def test_v02_m3_extended_thin_shell_ast_boundary_gate() -> None:
    """Scan proxy/, adapters/, cursor/scripts/, and codex/scripts/ for strict thin-shell AST."""
    forbidden_core_prefixes = (
        "memohub.core",
        "memohub.storage",
        "sqlite3",
        "sqlite_vec",
        "psycopg",
        "jieba",
    )

    # 1. src/memohub/proxy/**/*.py and src/memohub/adapters/**/*.py
    for shell_dir, extra_forbidden in (
        (PROXY_DIR, ()),
        (ADAPTERS_DIR, ("agentscope",)),
    ):
        py_files = sorted(shell_dir.rglob("*.py"))
        assert py_files, f"Expected Python thin-shell files under {shell_dir}"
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

    # 2. plugins/cursor/scripts/*.py and plugins/codex/scripts/*.py -> strictly stdlib-only
    for scripts_dir, expected_script in (
        (CURSOR_DIR / "scripts", "memohub_cursor_hook.py"),
        (CODEX_DIR / "scripts", "memohub_codex_notify.py"),
    ):
        py_files = sorted(scripts_dir.glob("*.py"))
        assert (scripts_dir / expected_script) in py_files
        for py_path in py_files:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            imported_roots: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for target in _resolve_import_targets(node, ()):
                        assert not target.startswith((*forbidden_core_prefixes, "memohub")), (
                            f"Forbidden import {target!r} in plugin hook script {py_path}"
                        )
                        imported_roots.add(target.split(".")[0])
                elif isinstance(node, ast.Attribute):
                    assert node.attr != "repo", f"Forbidden .repo access in {py_path}"
            non_stdlib = imported_roots - sys.stdlib_module_names
            assert not non_stdlib, (
                f"{py_path.name} must use strictly stdlib modules, found: {sorted(non_stdlib)}"
            )
