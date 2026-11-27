"""Tests for the Claude Code native Hook thin plugin (plugins/claude-code/)."""

from __future__ import annotations

import ast
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CLAUDE_PLUGIN_DIR = REPO_ROOT / "plugins" / "claude-code"
MANIFEST_PATH = CLAUDE_PLUGIN_DIR / ".claude-plugin" / "plugin.json"
HOOKS_JSON_PATH = CLAUDE_PLUGIN_DIR / "hooks" / "hooks.json"
HOOK_SCRIPT_PATH = CLAUDE_PLUGIN_DIR / "scripts" / "memohub_hook.py"
README_PATH = CLAUDE_PLUGIN_DIR / "README.md"

_FORBIDDEN_LICENSE_TERMS = ("openviking", "agpl", "memt-1.0", "polyform")
_WINDOWS_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/(?!/))")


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
def _run_mock_server(
    handler_fn: Any,
) -> Iterator[tuple[str, list[RecordedRequest]]]:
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
                # Client timed out and closed socket (expected in timeout Fail-Open tests).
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


def _run_hook(
    action: str | None,
    stdin_payload: str | dict[str, Any] = "",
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

    cmd = [sys.executable, "-X", "utf8", str(HOOK_SCRIPT_PATH)]
    if action is not None:
        cmd.append(action)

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
        env=env,
        timeout=10,
        check=False,
    )


def test_hooks_json_and_plugin_manifest_windows_utf8_safe() -> None:
    """Verify hooks.json uses `python -X utf8 "${CLAUDE_PLUGIN_ROOT}/scripts/memohub_hook.py"`
    for all 3 events, plugin.json references hooks.json, README.md covers setup,
    and memohub_hook.py imports ONLY Python standard library modules."""
    assert MANIFEST_PATH.is_file(), "plugin.json must exist"
    assert HOOKS_JSON_PATH.is_file(), "hooks.json must exist"
    assert HOOK_SCRIPT_PATH.is_file(), "memohub_hook.py must exist"
    assert README_PATH.is_file(), "plugins/claude-code/README.md must exist"

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest.get("name") == "memohub-claude-code"
    assert manifest.get("version") == "0.1.0"
    assert isinstance(manifest.get("description"), str) and manifest["description"].strip()
    assert manifest.get("hooks") == "hooks/hooks.json"
    assert (CLAUDE_PLUGIN_DIR / manifest["hooks"]).is_file()

    hooks_cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    hooks_map = hooks_cfg.get("hooks", {})
    expected_actions = {
        "SessionStart": ("session-start", 3),
        "UserPromptSubmit": ("prompt-submit", 3),
        "Stop": ("session-stop", 5),
    }
    assert set(hooks_map) == set(expected_actions)

    for event_name, (action, expected_timeout) in expected_actions.items():
        entries = hooks_map[event_name]
        assert isinstance(entries, list) and len(entries) >= 1
        cmd_list = entries[0]["hooks"]
        assert isinstance(cmd_list, list) and len(cmd_list) >= 1
        hook_entry = cmd_list[0]
        assert hook_entry["type"] == "command"
        assert (
            hook_entry["command"]
            == f'python -X utf8 "${{CLAUDE_PLUGIN_ROOT}}/scripts/memohub_hook.py" {action}'
        )
        assert hook_entry["timeout"] == expected_timeout

    # AST stdlib-only check for memohub_hook.py
    script_src = HOOK_SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(script_src, filename=str(HOOK_SCRIPT_PATH))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots, "memohub_hook.py should import stdlib modules"
    non_stdlib = imported_roots - sys.stdlib_module_names
    assert not non_stdlib, f"Non-stdlib imports forbidden in memohub_hook.py: {sorted(non_stdlib)}"
    assert "memohub" not in imported_roots

    # README hygiene & coverage
    readme_text = README_PATH.read_text(encoding="utf-8")
    lowered = readme_text.lower()
    for term in _FORBIDDEN_LICENSE_TERMS:
        assert term not in lowered, f"Forbidden license term {term!r} found in README"
    assert not _WINDOWS_DRIVE_RE.search(readme_text), "Hardcoded Windows drive path in README"
    assert "claude --plugin-dir" in readme_text
    assert "MEMOHUB_URL" in readme_text
    assert "MEMOHUB_HOOK_TIMEOUT_MS" in readme_text
    assert "utf8" in lowered or "pythonutf8" in lowered
    assert "fail-open" in lowered


def test_claude_code_hook_subprocess_happy_paths_with_chinese_utf8(tmp_path: Path) -> None:
    """Spin up a local mock HTTP server and invoke memohub_hook.py as a real subprocess."""
    space_id = "team:研发/一组"
    encoded_space = "team%3A%E7%A0%94%E5%8F%91%2F%E4%B8%80%E7%BB%84"
    base_env = {
        "MEMOHUB_TENANT_ID": "acme",
        "MEMOHUB_SPACE_ID": space_id,
        "MEMOHUB_USER_ID": "alice",
        "MEMOHUB_AGENT_ID": "claude-code",
        "MEMOHUB_API_KEY": "secret-token",
    }

    profile_payload: dict[str, Any] = {
        "static_facts": ["资深 Python 架构师", "偏好简洁纯 Python 方案"],
        "dynamic_context": ["正在联调 MemoHub Claude Code Hook"],
    }
    recall_payload: dict[str, Any] = {
        "items": [
            {
                "uri_path": "mem://team/研发/一组/conventions/deps.md",
                "text": "所有成员统一使用 uv 管理 Python 依赖，严禁全局 pip",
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
                body={"operation_id": "op_1", "source_id": "src_1", "status": "accepted"},
            )
        return MockRouteResponse(status=404, body={"detail": f"unexpected {req.method} {req.path}"})

    with _run_mock_server(route) as (base_url, recorded):
        env = {**base_env, "MEMOHUB_URL": base_url}

        # 1. SessionStart with non-empty Chinese profile
        res_start = _run_hook("session-start", {}, env_overrides=env)
        assert res_start.returncode == 0
        assert res_start.stderr == ""
        out_start = json.loads(res_start.stdout)
        assert out_start["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        ctx_start = out_start["hookSpecificOutput"]["additionalContext"]
        assert ctx_start.startswith("<memohub_profile>\n")
        assert ctx_start.endswith("\n</memohub_profile>")
        assert "资深 Python 架构师; 偏好简洁纯 Python 方案" in ctx_start
        assert "正在联调 MemoHub Claude Code Hook" in ctx_start

        req_start = recorded[-1]
        assert req_start.headers["x-tenant-id"] == "acme"
        assert req_start.headers["x-user-id"] == "alice"
        assert req_start.headers["x-agent-id"] == "claude-code"
        assert req_start.headers["authorization"] == "Bearer secret-token"

        # 1b. SessionStart with empty profile -> empty stdout
        profile_payload = {"static_facts": [], "dynamic_context": []}
        res_empty_profile = _run_hook("session-start", {}, env_overrides=env)
        assert res_empty_profile.returncode == 0
        assert res_empty_profile.stdout == ""
        assert res_empty_profile.stderr == ""

        # 2. UserPromptSubmit skips slash commands and short prompts
        before_count = len(recorded)
        for skipped in ("/clear", "ok", "   "):
            res_skip = _run_hook("prompt-submit", {"prompt": skipped}, env_overrides=env)
            assert res_skip.returncode == 0
            assert res_skip.stdout == ""
            assert res_skip.stderr == ""
        assert len(recorded) == before_count

        # 2b. UserPromptSubmit recalls 4-char Chinese query '依赖管理'
        res_recall = _run_hook("prompt-submit", {"prompt": "依赖管理"}, env_overrides=env)
        assert res_recall.returncode == 0
        assert res_recall.stderr == ""
        out_recall = json.loads(res_recall.stdout)
        assert out_recall["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        ctx_recall = out_recall["hookSpecificOutput"]["additionalContext"]
        assert ctx_recall == (
            "<memohub_recall>\n"
            "- [mem://team/研发/一组/conventions/deps.md] "
            "所有成员统一使用 uv 管理 Python 依赖，严禁全局 pip\n"
            "</memohub_recall>"
        )
        req_recall = recorded[-1]
        recall_body = req_recall.json_body()
        assert recall_body == {
            "query": "依赖管理",
            "subject_id": "alice",
            "budget_tokens": 1024,
            "top_k": 5,
            "include_profile": False,
        }

        # 2c. UserPromptSubmit with empty items -> empty stdout
        recall_payload = {"items": []}
        res_empty_recall = _run_hook("prompt-submit", {"prompt": "依赖管理"}, env_overrides=env)
        assert res_empty_recall.returncode == 0
        assert res_empty_recall.stdout == ""
        assert res_empty_recall.stderr == ""

        # 3. Stop guard: stop_hook_active=True skips retain
        before_stop_count = len(recorded)
        res_guard = _run_hook(
            "session-stop",
            {"stop_hook_active": True, "transcript_summary": "should not send"},
            env_overrides=env,
        )
        assert res_guard.returncode == 0
        assert res_guard.stdout == ""
        assert res_guard.stderr == ""
        assert len(recorded) == before_stop_count

        # 3b. Stop reads UTF-8 JSONL from Chinese directory path & keeps bounded tail
        cn_dir = tmp_path / "中文会话目录"
        cn_dir.mkdir(parents=True)
        transcript_file = cn_dir / "session-记录.jsonl"
        jsonl_lines = [
            json.dumps(
                {"role": "user", "content": "早期历史消息：" + ("甲" * 90)},
                ensure_ascii=False,
            ),
            json.dumps({"type": "system", "content": "系统消息不应写入"}, ensure_ascii=False),
            json.dumps(
                {
                    "type": "user",
                    "isMeta": True,
                    "message": {"role": "user", "content": "元数据提示不应写入"},
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "content": "工具输出不应写入"}],
                    },
                },
                ensure_ascii=False,
            ),
            "{not valid json line",
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": "请帮我检查依赖管理策略"},
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "内部推理过程不应暴露"},
                            {"type": "text", "text": "已确认统一使用 uv，禁止全局 pip。"},
                            {"type": "tool_use", "name": "bash", "input": {"cmd": "uv sync"}},
                        ],
                    },
                },
                ensure_ascii=False,
            ),
        ]
        transcript_file.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

        bounded_env = {**env, "MEMOHUB_HOOK_STOP_MAX_CHARS": "80"}
        res_stop_jsonl = _run_hook(
            "session-stop",
            {
                "stop_hook_active": False,
                "transcript_path": str(transcript_file),
                "session_id": "sess-中文-01",
                "cwd": str(cn_dir),
            },
            env_overrides=bounded_env,
        )
        assert res_stop_jsonl.returncode == 0
        assert res_stop_jsonl.stdout == ""
        assert res_stop_jsonl.stderr == ""
        req_stop = recorded[-1]
        assert req_stop.method == "POST"
        assert req_stop.path == f"/v1/spaces/{encoded_space}/retain"
        assert req_stop.headers["x-tenant-id"] == "acme"
        assert req_stop.headers["x-user-id"] == "alice"
        assert req_stop.headers["x-agent-id"] == "claude-code"
        assert req_stop.headers["authorization"] == "Bearer secret-token"
        retain_body = req_stop.json_body()
        assert retain_body["kind"] == "conversation"
        assert retain_body["subject_id"] == "alice"
        assert retain_body["metadata"] == {
            "harness": "claude-code",
            "session_id": "sess-中文-01",
            "cwd": str(cn_dir),
        }
        retained_content = retain_body["content"]
        assert len(retained_content) <= 80
        assert "请帮我检查依赖管理策略" in retained_content
        assert "已确认统一使用 uv，禁止全局 pip。" in retained_content
        assert "早期历史消息" not in retained_content
        assert "系统消息不应写入" not in retained_content
        assert "元数据提示不应写入" not in retained_content
        assert "工具输出不应写入" not in retained_content
        assert "内部推理过程不应暴露" not in retained_content

        # 3c. Stop priority: transcript_summary overrides transcript_path
        res_summary = _run_hook(
            "session-stop",
            {
                "transcript_summary": "摘要优先内容：继续使用 uv",
                "transcript_path": str(transcript_file),
                "last_assistant_message": "fallback",
            },
            env_overrides=env,
        )
        assert res_summary.returncode == 0
        assert res_summary.stdout == ""
        assert recorded[-1].json_body()["content"] == "摘要优先内容：继续使用 uv"

        # 3d. Stop fallback: last_user_message + last_assistant_message
        res_fallback = _run_hook(
            "session-stop",
            {
                "last_user_message": "问：用什么包管理器？",
                "last_assistant_message": "答：使用 uv。",
            },
            env_overrides=env,
        )
        assert res_fallback.returncode == 0
        assert res_fallback.stdout == ""
        fallback_content = recorded[-1].json_body()["content"]
        assert "问：用什么包管理器？" in fallback_content
        assert "答：使用 uv。" in fallback_content


def test_claude_code_hook_strict_fail_open_matrix(tmp_path: Path) -> None:
    """Subprocess MUST ALWAYS exit 0 with empty stdout and zero stderr noise on failures."""
    # 1. Connection refused (offline server)
    dead_port = _get_unused_port()
    offline_env = {"MEMOHUB_URL": f"http://127.0.0.1:{dead_port}"}
    for action, payload in (
        ("session-start", {}),
        ("prompt-submit", {"prompt": "查询项目依赖管理策略"}),
        ("session-stop", {"transcript_summary": "本轮完成了插件测试"}),
    ):
        res = _run_hook(action, payload, env_overrides=offline_env)
        assert res.returncode == 0
        assert res.stdout == ""
        assert res.stderr == ""

    # 2. Server hang exceeding MEMOHUB_HOOK_TIMEOUT_MS=200
    def slow_route(_req: RecordedRequest) -> MockRouteResponse:
        return MockRouteResponse(
            status=200,
            body={"static_facts": ["should time out"], "items": [{"uri_path": "a", "text": "b"}]},
            delay_s=0.9,
        )

    with _run_mock_server(slow_route) as (slow_url, _):
        timeout_env = {"MEMOHUB_URL": slow_url, "MEMOHUB_HOOK_TIMEOUT_MS": "200"}
        for action, payload in (
            ("session-start", {}),
            ("prompt-submit", {"prompt": "查询项目依赖管理策略"}),
            ("session-stop", {"transcript_summary": "超时也要 fail-open"}),
        ):
            t0 = time.monotonic()
            res = _run_hook(action, payload, env_overrides=timeout_env)
            elapsed = time.monotonic() - t0
            assert res.returncode == 0
            assert res.stdout == ""
            assert res.stderr == ""
            assert elapsed < 1.5

    # 3. HTTP 500 / 422 / 401 and malformed JSON responses
    status_holder = {"status": 500, "body": {"detail": "server error"}}

    def error_route(_req: RecordedRequest) -> MockRouteResponse:
        return MockRouteResponse(
            status=int(status_holder["status"]),
            body=status_holder["body"],  # type: ignore[arg-type]
        )

    with _run_mock_server(error_route) as (err_url, _):
        err_env = {"MEMOHUB_URL": err_url}
        for code in (500, 422, 401):
            status_holder["status"] = code
            status_holder["body"] = {"detail": f"HTTP {code}"}
            for action, payload in (
                ("session-start", {}),
                ("prompt-submit", {"prompt": "查询项目依赖管理策略"}),
                ("session-stop", {"transcript_summary": "记录一段对话"}),
            ):
                res = _run_hook(action, payload, env_overrides=err_env)
                assert res.returncode == 0
                assert res.stdout == ""
                assert res.stderr == ""

        # Malformed JSON body on HTTP 200
        status_holder["status"] = 200
        status_holder["body"] = "{corrupted-json"
        res_bad_resp = _run_hook("session-start", {}, env_overrides=err_env)
        assert res_bad_resp.returncode == 0
        assert res_bad_resp.stdout == ""
        assert res_bad_resp.stderr == ""

        # Debug mode writes sanitized error to stderr while staying Fail-Open
        status_holder["status"] = 500
        status_holder["body"] = {"detail": "boom"}
        res_debug = _run_hook(
            "session-start",
            {},
            env_overrides={
                "MEMOHUB_URL": err_url,
                "MEMOHUB_API_KEY": "top-secret-key",
                "MEMOHUB_HOOK_DEBUG": "1",
            },
        )
        assert res_debug.returncode == 0
        assert res_debug.stdout == ""
        assert "[memohub-hook]" in res_debug.stderr
        assert "top-secret-key" not in res_debug.stderr

    # 4. Malformed stdin JSON, non-object stdin, missing/unknown action, missing transcript_path
    res_bad_stdin = _run_hook("prompt-submit", "{bad-json", env_overrides=offline_env)
    assert res_bad_stdin.returncode == 0
    assert res_bad_stdin.stdout == ""
    assert res_bad_stdin.stderr == ""

    res_list_stdin = _run_hook("session-start", "[1, 2, 3]", env_overrides=offline_env)
    assert res_list_stdin.returncode == 0
    assert res_list_stdin.stdout == ""
    assert res_list_stdin.stderr == ""

    res_no_action = _run_hook(None, "{}", env_overrides=offline_env)
    assert res_no_action.returncode == 0
    assert res_no_action.stdout == ""
    assert res_no_action.stderr == ""

    res_unknown_action = _run_hook("unknown-action", "{}", env_overrides=offline_env)
    assert res_unknown_action.returncode == 0
    assert res_unknown_action.stdout == ""
    assert res_unknown_action.stderr == ""

    missing_transcript = tmp_path / "不存在的目录" / "missing.jsonl"
    res_missing_file = _run_hook(
        "session-stop",
        {"transcript_path": str(missing_transcript)},
        env_overrides=offline_env,
    )
    assert res_missing_file.returncode == 0
    assert res_missing_file.stdout == ""
    assert res_missing_file.stderr == ""


def test_claude_code_hook_bypasses_ambient_proxy_for_loopback() -> None:
    """Dead ambient HTTP_PROXY/HTTPS_PROXY must not hijack loopback MemoHub requests."""

    def route(req: RecordedRequest) -> MockRouteResponse:
        if req.method == "GET" and req.path == "/v1/spaces/personal%3Aowner/profile/owner":
            return MockRouteResponse(
                status=200,
                body={"static_facts": ["绕过代理直连"], "dynamic_context": []},
            )
        if req.method == "POST" and req.path == "/v1/spaces/personal%3Aowner/recall":
            return MockRouteResponse(
                status=200,
                body={
                    "items": [
                        {
                            "uri_path": "mem://personal/owner/memories/conventions/proxy.md",
                            "text": "本地回环地址直连不走代理",
                        }
                    ]
                },
            )
        if req.method == "POST" and req.path == "/v1/spaces/personal%3Aowner/retain":
            return MockRouteResponse(
                status=202,
                body={"operation_id": "op_proxy", "source_id": "src_proxy", "status": "accepted"},
            )
        return MockRouteResponse(status=404, body={"detail": f"unexpected {req.method} {req.path}"})

    with _run_mock_server(route) as (base_url, recorded):
        proxy_env = {
            "MEMOHUB_URL": base_url,
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "http_proxy": "http://127.0.0.1:1",
            "https_proxy": "http://127.0.0.1:1",
            "NO_PROXY": "",
        }

        res_start = _run_hook("session-start", {}, env_overrides=proxy_env)
        assert res_start.returncode == 0
        assert res_start.stderr == ""
        out_start = json.loads(res_start.stdout)
        assert "绕过代理直连" in out_start["hookSpecificOutput"]["additionalContext"]

        res_prompt = _run_hook(
            "prompt-submit",
            {"prompt": "查询代理绕过策略"},
            env_overrides=proxy_env,
        )
        assert res_prompt.returncode == 0
        assert res_prompt.stderr == ""
        out_prompt = json.loads(res_prompt.stdout)
        assert "本地回环地址直连不走代理" in out_prompt["hookSpecificOutput"]["additionalContext"]

        res_stop = _run_hook(
            "session-stop",
            {"transcript_summary": "验证死代理环境下会话仍正常落盘"},
            env_overrides=proxy_env,
        )
        assert res_stop.returncode == 0
        assert res_stop.stdout == ""
        assert res_stop.stderr == ""
        assert len(recorded) == 3
        assert recorded[-1].json_body()["content"] == "验证死代理环境下会话仍正常落盘"
