"""Pure-function OpenAI and Anthropic payload and incremental SSE adapters (zero I/O)."""

from __future__ import annotations

import codecs
import json
from typing import Any, Literal

_USER_TEXT_BLOCK_TYPES = frozenset({"text", "input_text"})
_ASSISTANT_TEXT_BLOCK_TYPES = frozenset({None, "text", "output_text"})


def _extract_text_blocks(raw_content: Any, *, allowed_types: frozenset[str | None]) -> str:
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
                if block_type in allowed_types and isinstance(text, str):
                    stripped = text.strip()
                    if stripped:
                        parts.append(stripped)
        return "\n".join(parts).strip()
    return ""


def extract_last_user_text(messages: list[Any]) -> str:
    """Find the last role='user' message and extract joined text blocks (ignoring multimodal)."""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return _extract_text_blocks(msg.get("content"), allowed_types=_USER_TEXT_BLOCK_TYPES)
    return ""


def format_recall_context(recall_payload: dict[str, Any]) -> str:
    """Format MemoHub recall slots, profile, and items into a <memohub_context> block."""
    if not isinstance(recall_payload, dict):
        return ""

    lines: list[str] = []

    profile = recall_payload.get("profile")
    if isinstance(profile, dict):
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
        if static_facts:
            lines.append("Profile Static: " + "; ".join(static_facts))
        if dynamic_ctx:
            lines.append("Profile Dynamic: " + "; ".join(dynamic_ctx))

    slots = recall_payload.get("slots")
    if isinstance(slots, list):
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            slot_key = str(slot.get("slot_key") or "").strip()
            value = slot.get("value")
            if not slot_key or value is None:
                continue
            if isinstance(value, (dict, list, bool)):
                val_str = json.dumps(value, ensure_ascii=False)
            else:
                val_str = str(value).strip()
            if val_str:
                lines.append(f"- [slot:{slot_key}] {val_str}")

    items = recall_payload.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            uri_path = str(item.get("uri_path") or "").strip()
            text = str(item.get("text") or "").strip()
            if text:
                lines.append(f"- [{uri_path}] {text}")

    if not lines:
        return ""
    return "<memohub_context>\n" + "\n".join(lines) + "\n</memohub_context>"


def inject_openai_context(payload: dict[str, Any], context_block: str) -> dict[str, Any]:
    """Inject <memohub_context> into OpenAI payload without mutating caller dicts/lists."""
    if not context_block:
        return payload

    out = dict(payload)
    orig_messages = payload.get("messages")
    messages = list(orig_messages) if isinstance(orig_messages, list) else []

    injected = False
    for idx, msg in enumerate(messages):
        if isinstance(msg, dict) and msg.get("role") in {"system", "developer"}:
            new_msg = dict(msg)
            existing = msg.get("content")
            if isinstance(existing, str):
                new_msg["content"] = f"{existing}\n\n{context_block}" if existing else context_block
            elif isinstance(existing, list):
                new_msg["content"] = [*existing, {"type": "text", "text": context_block}]
            else:
                new_msg["content"] = context_block
            messages[idx] = new_msg
            injected = True
            break

    if not injected:
        messages.insert(0, {"role": "system", "content": context_block})

    out["messages"] = messages
    return out


def inject_anthropic_context(payload: dict[str, Any], context_block: str) -> dict[str, Any]:
    """Inject <memohub_context> into Anthropic top-level system without mutating caller data."""
    if not context_block:
        return payload

    out = dict(payload)
    existing = payload.get("system")
    if existing is None or (isinstance(existing, str) and not existing.strip()):
        out["system"] = context_block
    elif isinstance(existing, str):
        out["system"] = f"{existing}\n\n{context_block}"
    elif isinstance(existing, list):
        out["system"] = [*existing, {"type": "text", "text": context_block}]
    else:
        out["system"] = context_block
    return out


def extract_openai_response_text(body: dict[str, Any], max_chars: int) -> str:
    """Extract bounded assistant text from a non-streaming OpenAI chat completion body."""
    if max_chars <= 0 or not isinstance(body, dict):
        return ""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    text = _extract_text_blocks(message.get("content"), allowed_types=_ASSISTANT_TEXT_BLOCK_TYPES)
    return text[:max_chars]


def extract_anthropic_response_text(body: dict[str, Any], max_chars: int) -> str:
    """Extract bounded assistant text from a non-streaming Anthropic messages response body."""
    if max_chars <= 0 or not isinstance(body, dict):
        return ""
    content = body.get("content")
    if isinstance(content, str):
        return content.strip()[:max_chars]
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and block["text"]
        ):
            parts.append(block["text"])
    return "".join(parts).strip()[:max_chars]


class BoundedSseTextAccumulator:
    """Incremental UTF-8 SSE delta text extractor with strict upper memory bound."""

    def __init__(self, provider: Literal["openai", "anthropic"], max_chars: int) -> None:
        self._provider: Literal["openai", "anthropic"] = provider
        self._max_chars = max(0, max_chars)
        self._max_line_chars = max(self._max_chars * 8, 65_536)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._line_buf = ""
        self._discarding_line = False
        self._parts: list[str] = []
        self._collected_len = 0

    def _append(self, text: str) -> None:
        if not text or self._collected_len >= self._max_chars:
            return
        remaining = self._max_chars - self._collected_len
        piece = text[:remaining]
        self._parts.append(piece)
        self._collected_len += len(piece)

    def _process_line(self, line: str) -> None:
        stripped = line.rstrip("\r").strip()
        if not stripped.startswith("data:"):
            return
        data_str = stripped[5:].strip()
        if not data_str or data_str == "[DONE]":
            return
        try:
            event = json.loads(data_str)
        except ValueError:
            return
        if not isinstance(event, dict):
            return

        if self._provider == "openai":
            choices = event.get("choices")
            if not isinstance(choices, list):
                return
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str):
                    self._append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, str):
                            self._append(block)
                        elif (
                            isinstance(block, dict)
                            and block.get("type") in _ASSISTANT_TEXT_BLOCK_TYPES
                            and isinstance(block.get("text"), str)
                        ):
                            self._append(block["text"])
        else:
            if event.get("type") != "content_block_delta":
                return
            delta = event.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                delta_text = delta.get("text")
                if isinstance(delta_text, str):
                    self._append(delta_text)

    def _feed_text(self, text: str) -> None:
        if self._discarding_line:
            nl_idx = text.find("\n")
            if nl_idx == -1:
                return
            text = text[nl_idx + 1 :]
            self._discarding_line = False
            self._line_buf = ""
            if not text:
                return

        if "\n" not in text:
            if len(self._line_buf) + len(text) > self._max_line_chars:
                self._line_buf = ""
                self._discarding_line = True
            else:
                self._line_buf += text
            return

        parts = text.split("\n")
        first_len = len(self._line_buf) + len(parts[0])
        if first_len <= self._max_line_chars:
            first_line = self._line_buf + parts[0] if self._line_buf else parts[0]
            self._line_buf = ""
            self._process_line(first_line)
            if self._collected_len >= self._max_chars:
                self._discarding_line = False
                return
        else:
            self._line_buf = ""

        for line in parts[1:-1]:
            if len(line) <= self._max_line_chars:
                self._process_line(line)
                if self._collected_len >= self._max_chars:
                    self._line_buf = ""
                    self._discarding_line = False
                    return

        remainder = parts[-1]
        if len(remainder) > self._max_line_chars:
            self._line_buf = ""
            self._discarding_line = True
        else:
            self._line_buf = remainder

    def feed(self, chunk: bytes) -> None:
        """Feed raw SSE bytes incrementally without buffering full response bodies."""
        if not chunk or self._collected_len >= self._max_chars:
            self._line_buf = ""
            self._discarding_line = False
            return
        decoded = self._decoder.decode(chunk, final=False)
        if not decoded:
            return
        self._feed_text(decoded)

    def finish(self) -> str:
        """Flush any trailing UTF-8 bytes/line and return bounded assistant text."""
        if self._collected_len < self._max_chars:
            tail = self._decoder.decode(b"", final=True)
            if tail:
                self._feed_text(tail)
            if (
                not self._discarding_line
                and self._line_buf
                and len(self._line_buf) <= self._max_line_chars
            ):
                self._process_line(self._line_buf)
        self._line_buf = ""
        self._discarding_line = False
        return "".join(self._parts).strip()[: self._max_chars]


def build_retain_content(user_text: str, assistant_text: str, max_chars: int) -> str:
    """Format a bounded single-turn user/assistant snippet for POST /retain."""
    if max_chars <= 0:
        return ""
    u = user_text.strip()
    a = assistant_text.strip()
    if not u:
        return ""
    if not a:
        return f"user: {u}"[:max_chars]

    combined = f"user: {u}\nassistant: {a}"
    if len(combined) <= max_chars:
        return combined

    overhead = len("user: ") + len("\nassistant: ")
    if max_chars <= overhead + 2:
        return combined[:max_chars]

    budget = max_chars - overhead
    user_budget = min(len(u), max(budget // 2, budget - len(a)))
    assistant_budget = budget - user_budget
    return f"user: {u[:user_budget]}\nassistant: {a[:assistant_budget]}"
