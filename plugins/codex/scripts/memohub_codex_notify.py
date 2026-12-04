#!/usr/bin/env python3
"""Ultra-thin Codex CLI native notify bridge for MemoHub Core (stdlib-only, Fail-Open)."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TURN_FIELDS = (
    "input-messages",
    "input_messages",
    "last-assistant-message",
    "last_assistant_message",
    "messages",
    "transcript_summary",
)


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
        "agent_id": (os.getenv("MEMOHUB_AGENT_ID") or "codex").strip() or "codex",
        "api_key": os.getenv("MEMOHUB_API_KEY", "").strip(),
        "timeout_ms": timeout_ms,
        "timeout_s": timeout_ms / 1000.0,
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
    payload: dict[str, Any],
) -> dict[str, Any]:
    parsed_url = urllib.parse.urlsplit(cfg["base_url"])
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
        raise ValueError(f"Unsupported MEMOHUB_URL scheme: {parsed_url.scheme!r}")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
        "X-Tenant-Id": cfg["tenant_id"],
        "X-User-Id": cfg["user_id"],
        "X-Agent-Id": cfg["agent_id"],
    }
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


def _read_event_payload() -> dict[str, Any] | None:
    raw = ""
    if len(sys.argv) >= 2 and sys.argv[1].strip():
        raw = sys.argv[1].strip()
    elif sys.stdin is not None and not sys.stdin.isatty():
        raw = sys.stdin.read().strip()
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return None
    return parsed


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


def _extract_turn(record: Any, *, default_role: str | None = None) -> str | None:
    if isinstance(record, str):
        stripped = record.strip()
        if not stripped:
            return None
        return f"{default_role}: {stripped}" if default_role else stripped
    if not isinstance(record, dict):
        return None
    role = record.get("role") or record.get("type") or default_role
    if role not in {"user", "assistant"}:
        return None
    text = _extract_block_text(record.get("content", record.get("text")))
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


def _extract_codex_content(event: dict[str, Any], max_chars: int) -> str:
    summary = event.get("transcript_summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()[:max_chars]

    turns: list[str] = []
    raw_messages = event.get("messages")
    if isinstance(raw_messages, list):
        for item in raw_messages:
            turn = _extract_turn(item)
            if turn:
                turns.append(turn)

    raw_inputs = event.get("input-messages")
    if raw_inputs is None:
        raw_inputs = event.get("input_messages")
    if isinstance(raw_inputs, list):
        for item in raw_inputs:
            turn = _extract_turn(item, default_role="user")
            if turn:
                turns.append(turn)
    elif isinstance(raw_inputs, str) and raw_inputs.strip():
        turns.append(f"user: {raw_inputs.strip()}")

    raw_assistant = event.get("last-assistant-message")
    if raw_assistant is None:
        raw_assistant = event.get("last_assistant_message")
    assistant_text = _extract_block_text(raw_assistant)
    if assistant_text:
        turns.append(f"assistant: {assistant_text}")

    return _bound_recent_turns(turns, max_chars)


def handle_notify(cfg: dict[str, Any], event: dict[str, Any]) -> None:
    """Parse Codex CLI notify payload and retain bounded turn content asynchronously."""
    event_type = event.get("type")
    has_turn_fields = any(
        key in event and event[key] not in (None, "", []) for key in _TURN_FIELDS
    )
    if event_type != "agent-turn-complete" and not has_turn_fields:
        return

    content = _extract_codex_content(event, cfg["stop_max_chars"])
    if not content:
        return

    metadata: dict[str, Any] = {"harness": "codex"}
    thread_id = event.get("thread_id") or event.get("thread-id")
    if thread_id is not None and str(thread_id).strip():
        metadata["thread_id"] = str(thread_id).strip()
    turn_id = event.get("turn_id") or event.get("turn-id")
    if turn_id is not None and str(turn_id).strip():
        metadata["turn_id"] = str(turn_id).strip()
    cwd = event.get("cwd")
    if cwd is not None and str(cwd).strip():
        metadata["cwd"] = str(cwd).strip()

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
        sys.stderr.write(f"[memohub-codex-notify] {type(exc).__name__}: {msg}\n")
    except Exception:
        pass


def main() -> None:
    """Entry point enforcing strict Fail-Open behavior for Codex CLI notify events."""
    try:
        _configure_stdio()
        event = _read_event_payload()
        if event is None:
            return
        cfg = _load_config()
        handle_notify(cfg, event)
    except Exception as exc:
        # Strict Fail-Open: never block Codex CLI when MemoHub is offline, slow, or erroring.
        _log_debug_error(exc)
        return


if __name__ == "__main__":
    main()
