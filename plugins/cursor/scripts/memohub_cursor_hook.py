#!/usr/bin/env python3
"""Ultra-thin Cursor native Hook bridge for MemoHub Core (stdlib-only, Fail-Open)."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _configure_stdio() -> None:
    """Force UTF-8 stdin/stdout/stderr handling on Windows and POSIX consoles."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(int(raw.strip()), minimum)
    except ValueError:
        return default


def _load_config() -> dict[str, Any]:
    """Load runtime configuration dynamically from environment variables."""
    timeout_ms = _env_int("MEMOHUB_HOOK_TIMEOUT_MS", 1500, minimum=1)
    return {
        "base_url": (os.getenv("MEMOHUB_URL") or "http://127.0.0.1:8765").strip().rstrip("/")
        or "http://127.0.0.1:8765",
        "tenant_id": (os.getenv("MEMOHUB_TENANT_ID") or "local").strip() or "local",
        "space_id": (os.getenv("MEMOHUB_SPACE_ID") or "personal:owner").strip() or "personal:owner",
        "user_id": (os.getenv("MEMOHUB_USER_ID") or "owner").strip() or "owner",
        "agent_id": (os.getenv("MEMOHUB_AGENT_ID") or "cursor").strip() or "cursor",
        "api_key": os.getenv("MEMOHUB_API_KEY", "").strip(),
        "timeout_ms": timeout_ms,
        "timeout_s": timeout_ms / 1000.0,
        "recall_budget_tokens": _env_int("MEMOHUB_HOOK_RECALL_BUDGET_TOKENS", 1024, minimum=1),
        "min_prompt_len": _env_int("MEMOHUB_HOOK_MIN_PROMPT_LEN", 4, minimum=0),
        "stop_max_chars": _env_int("MEMOHUB_HOOK_STOP_MAX_CHARS", 4000, minimum=1),
        "debug": os.getenv("MEMOHUB_HOOK_DEBUG", "").strip() == "1",
    }


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _quote_segment(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _http_json(
    cfg: dict[str, Any],
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    parsed_url = urllib.parse.urlsplit(cfg["base_url"])
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
        raise ValueError(f"Unsupported MEMOHUB_URL scheme: {parsed_url.scheme!r}")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/json",
        "X-Tenant-Id": cfg["tenant_id"],
        "X-User-Id": cfg["user_id"],
        "X-Agent-Id": cfg["agent_id"],
    }
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    req = urllib.request.Request(
        f"{cfg['base_url']}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        if _is_loopback_url(cfg["base_url"]):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            response_ctx = opener.open(req, timeout=cfg["timeout_s"])
        else:
            response_ctx = urllib.request.urlopen(req, timeout=cfg["timeout_s"])
        with response_ctx as resp:
            raw_body = resp.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise

    if not raw_body:
        return {}
    parsed = json.loads(raw_body)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object response from MemoHub Core API")
    return parsed


def _read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Hook stdin payload must be a JSON object")
    return parsed


def _emit_cursor_context(additional_context: str) -> None:
    print(
        json.dumps(
            {"continue": True, "additional_context": additional_context},
            ensure_ascii=False,
        )
    )


def handle_session_start(cfg: dict[str, Any]) -> None:
    """Fetch user profile and emit Cursor sessionStart context when non-empty."""
    path = f"/v1/spaces/{_quote_segment(cfg['space_id'])}/profile/{_quote_segment(cfg['user_id'])}"
    profile = _http_json(cfg, "GET", path)
    static_raw = profile.get("static_facts")
    dynamic_raw = profile.get("dynamic_context")
    static_facts = (
        [str(x).strip() for x in static_raw if x is not None and str(x).strip()]
        if isinstance(static_raw, list)
        else []
    )
    dynamic_ctx = (
        [str(x).strip() for x in dynamic_raw if x is not None and str(x).strip()]
        if isinstance(dynamic_raw, list)
        else []
    )
    if not (static_facts or dynamic_ctx):
        return

    lines = ["<memohub_profile>"]
    if static_facts:
        lines.append("Static: " + "; ".join(static_facts))
    if dynamic_ctx:
        lines.append("Dynamic: " + "; ".join(dynamic_ctx))
    lines.append("</memohub_profile>")
    _emit_cursor_context("\n".join(lines))


def _extract_prompt(event: dict[str, Any]) -> str:
    for key in ("prompt", "user_prompt", "input"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def handle_before_submit(cfg: dict[str, Any], event: dict[str, Any]) -> None:
    """Recall relevant memories for substantial prompts and emit Cursor context."""
    prompt = _extract_prompt(event)
    if not prompt or prompt.startswith("/") or len(prompt) < cfg["min_prompt_len"]:
        return

    path = f"/v1/spaces/{_quote_segment(cfg['space_id'])}/recall"
    res = _http_json(
        cfg,
        "POST",
        path,
        {
            "query": prompt,
            "subject_id": cfg["user_id"],
            "budget_tokens": cfg["recall_budget_tokens"],
            "top_k": 5,
            "include_profile": False,
        },
    )
    items = res.get("items")
    if not isinstance(items, list) or not items:
        return

    bullets: list[str] = []
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        raw_uri = item.get("uri_path")
        raw_text = item.get("text")
        uri_path = str(raw_uri) if raw_uri is not None else ""
        text = str(raw_text).strip() if raw_text is not None else ""
        if text:
            bullets.append(f"- [{uri_path}] {text}")
    if bullets:
        _emit_cursor_context("<memohub_recall>\n" + "\n".join(bullets) + "\n</memohub_recall>")


def _extract_block_text(raw_content: Any) -> str:
    if isinstance(raw_content, str):
        return raw_content.strip()
    if isinstance(raw_content, list):
        parts: list[str] = []
        for block in raw_content:
            if isinstance(block, str):
                stripped = block.strip()
                if stripped:
                    parts.append(stripped)
            elif isinstance(block, dict):
                block_type = block.get("type")
                text = block.get("text")
                if block_type in (None, "text", "input_text", "output_text") and isinstance(
                    text, str
                ):
                    stripped = text.strip()
                    if stripped:
                        parts.append(stripped)
        return "\n".join(parts)
    return ""


def _extract_turn(record: Any) -> str | None:
    if not isinstance(record, dict) or record.get("isMeta") is True:
        return None
    message = record.get("message")
    if isinstance(message, dict):
        role = message.get("role") or record.get("type")
        raw_content = message.get("content")
    else:
        role = record.get("role") or record.get("type")
        raw_content = record.get("content")

    if role not in {"user", "assistant"}:
        return None
    text = _extract_block_text(raw_content)
    return f"{role}: {text}" if text else None


def _bound_recent_turns(turns: list[str], max_chars: int) -> str:
    if not turns or max_chars <= 0:
        return ""
    selected: list[str] = []
    total_len = 0
    for turn in reversed(turns):
        sep = 1 if selected else 0
        if total_len + sep + len(turn) <= max_chars:
            selected.append(turn)
            total_len += sep + len(turn)
        else:
            if not selected:
                selected.append(turn[:max_chars])
            break
    selected.reverse()
    return "\n".join(selected)


def _read_transcript_tail(raw_path: Any, max_chars: int) -> str:
    if max_chars <= 0 or not isinstance(raw_path, str) or not raw_path.strip():
        return ""
    try:
        path = Path(raw_path.strip()).expanduser()
        if not path.is_file():
            return ""
        turns: deque[str] = deque()
        total_len = 0
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                turn = _extract_turn(record)
                if not turn:
                    continue
                if len(turn) > max_chars:
                    turns.clear()
                    turns.append(turn[:max_chars])
                    total_len = max_chars
                    continue
                sep = 1 if turns else 0
                turns.append(turn)
                total_len += sep + len(turn)
                while len(turns) > 1 and total_len > max_chars:
                    dropped = turns.popleft()
                    total_len -= len(dropped) + 1
    except OSError:
        return ""
    return "\n".join(turns)


def _extract_stop_content(event: dict[str, Any], max_chars: int) -> str:
    summary = event.get("transcript_summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()[:max_chars]

    transcript_tail = _read_transcript_tail(event.get("transcript_path"), max_chars)
    if transcript_tail:
        return transcript_tail

    raw_messages = event.get("messages")
    if isinstance(raw_messages, list) and raw_messages:
        msg_turns = [turn for rec in raw_messages if (turn := _extract_turn(rec))]
        bounded_msgs = _bound_recent_turns(msg_turns, max_chars)
        if bounded_msgs:
            return bounded_msgs

    parts: list[str] = []
    last_user = event.get("last_user_message")
    if isinstance(last_user, str) and last_user.strip():
        parts.append(f"user: {last_user.strip()}")
    last_assistant = event.get("last_assistant_message")
    if isinstance(last_assistant, str) and last_assistant.strip():
        parts.append(f"assistant: {last_assistant.strip()}")
    return _bound_recent_turns(parts, max_chars)


def handle_stop(cfg: dict[str, Any], event: dict[str, Any]) -> None:
    """Capture bounded conversation turns to MemoHub Core asynchronously (HTTP 202)."""
    if bool(event.get("stop_hook_active")):
        return

    content = _extract_stop_content(event, cfg["stop_max_chars"])
    if not content:
        return

    metadata: dict[str, Any] = {"harness": "cursor"}
    for key in ("conversation_id", "session_id", "cwd"):
        val = event.get(key)
        if val is not None and str(val).strip():
            metadata[key] = str(val).strip()

    path = f"/v1/spaces/{_quote_segment(cfg['space_id'])}/retain"
    _http_json(
        cfg,
        "POST",
        path,
        {
            "content": content,
            "kind": "conversation",
            "subject_id": cfg["user_id"],
            "metadata": metadata,
        },
    )


def _log_debug_error(exc: Exception) -> None:
    if os.getenv("MEMOHUB_HOOK_DEBUG", "").strip() != "1":
        return
    try:
        msg = str(exc)
        api_key = os.getenv("MEMOHUB_API_KEY", "").strip()
        if api_key:
            msg = msg.replace(api_key, "[REDACTED]")
        sys.stderr.write(f"[memohub-cursor-hook] {type(exc).__name__}: {msg}\n")
    except Exception:
        pass


def main() -> None:
    """Entry point enforcing strict Fail-Open behavior across all Cursor hook events."""
    try:
        _configure_stdio()
        if len(sys.argv) < 2:
            return
        action = sys.argv[1]
        if action not in {"session-start", "before-submit", "stop"}:
            return

        event = _read_stdin_json()
        cfg = _load_config()
        if action == "session-start":
            handle_session_start(cfg)
        elif action == "before-submit":
            handle_before_submit(cfg, event)
        elif action == "stop":
            handle_stop(cfg, event)
    except Exception as exc:
        # Strict Fail-Open: never block Cursor when MemoHub is offline, slow, or erroring.
        _log_debug_error(exc)
        return


if __name__ == "__main__":
    main()
