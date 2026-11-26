#!/usr/bin/env python3
"""Ultra-thin Claude Code native Hook bridge for MemoHub Core (always Fail-Open)."""

import json
import os
import sys
import urllib.request

BASE_URL = os.getenv("MEMOHUB_URL", "http://127.0.0.1:8765").rstrip("/")
SPACE_ID = os.getenv("MEMOHUB_SPACE_ID", "personal:owner")
USER_ID = os.getenv("MEMOHUB_USER_ID", "owner")
API_KEY = os.getenv("MEMOHUB_API_KEY", "")


def _http_json(method: str, path: str, payload: dict | None = None, timeout: float = 1.5) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Content-Type": "application/json",
        "X-User-Id": USER_ID,
        "X-Agent-Id": "claude-code",
    }
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _read_stdin_json() -> dict:
    raw = sys.stdin.read().strip()
    return json.loads(raw) if raw else {}


def handle_session_start() -> None:
    profile = _http_json("GET", f"/v1/spaces/{SPACE_ID}/profile/{USER_ID}")
    static_facts = profile.get("static_facts") or []
    dynamic_ctx = profile.get("dynamic_context") or []
    if static_facts or dynamic_ctx:
        lines = ["<memohub_profile>"]
        if static_facts:
            lines.append("Static: " + "; ".join(static_facts))
        if dynamic_ctx:
            lines.append("Dynamic: " + "; ".join(dynamic_ctx))
        lines.append("</memohub_profile>")
        print(json.dumps({"additionalContext": "\n".join(lines)}, ensure_ascii=False))


def handle_prompt_submit(event: dict) -> None:
    prompt = event.get("prompt", "").strip()
    if len(prompt) < 6:
        return
    res = _http_json(
        "POST",
        f"/v1/spaces/{SPACE_ID}/recall",
        {"query": prompt, "subject_id": USER_ID, "budget_tokens": 1024, "include_profile": False},
    )
    items = res.get("items") or []
    if items:
        bullets = [f"- [{m.get('uri_path', '')}] {m.get('text', '')}" for m in items[:5]]
        print(
            json.dumps(
                {"additionalContext": "<memohub_recall>\n" + "\n".join(bullets) + "\n</memohub_recall>"},
                ensure_ascii=False,
            )
        )


def handle_session_stop(event: dict) -> None:
    summary = event.get("transcript_summary") or event.get("last_assistant_message") or ""
    if summary.strip():
        _http_json(
            "POST",
            f"/v1/spaces/{SPACE_ID}/retain",
            {"content": summary, "kind": "conversation", "subject_id": USER_ID},
            timeout=3.0,
        )


def main() -> None:
    if len(sys.argv) < 2:
        return
    action = sys.argv[1]
    event = _read_stdin_json()
    try:
        if action == "session-start":
            handle_session_start()
        elif action == "prompt-submit":
            handle_prompt_submit(event)
        elif action == "session-stop":
            handle_session_stop(event)
    except Exception:
        # Strict Fail-Open: never block Claude Code if MemoHub server is offline
        return


if __name__ == "__main__":
    main()
