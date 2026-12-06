"""Pluggable pure-HTTP multimodal attachment parsers & magic-byte validation (v1.2-M1)."""

from __future__ import annotations

import ast
import asyncio
import base64
import io
import ipaddress
import json
import math
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from memohub.config import Settings
from memohub.core.quota_cost import emit_captured_usage, extract_openai_usage
from memohub.core.rerank_client import _create_async_client
from memohub.exceptions import ConfigurationError, InvalidInputError, UpstreamParserError
from memohub.models import AttachmentModality, ParsedAttachmentResult, UsageOperation

DEFAULT_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_REMOTE_RESULT_BYTES = 32 * 1024 * 1024
_ZIP_READ_CHUNK_BYTES = 64 * 1024
_SUMMARY_MAX_CHARS = 120

_VLM_SYSTEM_PROMPT = (
    "You are a precision multimodal parser for MemoHub. "
    "Accurately transcribe all visible text, tables, code, error messages, labels, "
    "and key visual facts from the image. Preserve exact proper nouns, numbers, "
    "file paths, and the original language (Chinese or English) without hallucinating."
)

_TEXT_EXTENSION_TO_MIME: dict[str, str] = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".py": "text/x-python",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".js": "text/javascript",
    ".jsx": "text/javascript",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".sql": "application/sql",
    ".json": "application/json",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
}

_BINARY_MIME_TO_EXTENSIONS: dict[str, frozenset[str]] = {
    "image/png": frozenset({".png"}),
    "image/jpeg": frozenset({".jpg", ".jpeg"}),
    "image/webp": frozenset({".webp"}),
    "application/pdf": frozenset({".pdf"}),
    "audio/mpeg": frozenset({".mp3"}),
    "audio/wav": frozenset({".wav"}),
    "audio/ogg": frozenset({".ogg", ".oga"}),
    "audio/mp4": frozenset({".m4a", ".mp4"}),
    "video/mp4": frozenset({".mp4", ".m4v"}),
    "audio/webm": frozenset({".webm"}),
    "video/webm": frozenset({".webm"}),
}

_MIME_ALIASES: dict[str, str] = {
    "image/jpg": "image/jpeg",
    "audio/mp3": "audio/mpeg",
    "audio/x-mpeg": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "text/x-markdown": "text/markdown",
    "application/x-javascript": "text/javascript",
    "application/javascript": "text/javascript",
    "application/typescript": "text/typescript",
    "text/x-typescript": "text/typescript",
    "text/x-python-script": "text/x-python",
    "text/yaml": "application/x-yaml",
    "application/yaml": "application/x-yaml",
    "text/x-yaml": "application/x-yaml",
    "text/x-sql": "application/sql",
}

_M4A_AUDIO_BRANDS = frozenset({b"M4A ", b"M4B ", b"M4P "})

_FORBIDDEN_BINARY_MAGICS: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "ELF executable"),
    (b"\xca\xfe\xba\xbe", "Mach-O/Java binary"),
    (b"\xfe\xed\xfa\xce", "Mach-O binary"),
    (b"\xfe\xed\xfa\xcf", "Mach-O binary"),
    (b"\xcf\xfa\xed\xfe", "Mach-O binary"),
    (b"PK\x03\x04", "ZIP archive"),
    (b"\x1f\x8b", "GZIP archive"),
    (b"GIF87a", "GIF image"),
    (b"GIF89a", "GIF image"),
)

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_YAML_TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?:\s|$)")

_LANG_SYMBOL_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "python": [
        ("class", re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("async def", re.compile(r"^\s*async\s+def\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("def", re.compile(r"^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ],
    "typescript": [
        (
            "function",
            re.compile(
                r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
            ),
        ),
        (
            "class",
            re.compile(
                r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"
            ),
        ),
        ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
        ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=")),
        ("enum", re.compile(r"^\s*(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")),
        (
            "const",
            re.compile(
                r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*"
                r"(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
            ),
        ),
    ],
    "javascript": [
        (
            "function",
            re.compile(
                r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
            ),
        ),
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)")),
        (
            "const",
            re.compile(
                r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*"
                r"(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
            ),
        ),
    ],
    "go": [
        ("func", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")),
        ("type", re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface)\b")),
    ],
    "rust": [
        (
            "fn",
            re.compile(
                r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
                r"fn\s+([A-Za-z_][A-Za-z0-9_]*)"
            ),
        ),
        (
            "struct",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)"),
        ),
        (
            "enum",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)"),
        ),
        (
            "trait",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_][A-Za-z0-9_]*)"),
        ),
        (
            "impl",
            re.compile(
                r"^\s*impl(?:<[^>]*>)?\s+(?:[A-Za-z_][A-Za-z0-9_:<>]*\s+for\s+)?"
                r"([A-Za-z_][A-Za-z0-9_]*)"
            ),
        ),
    ],
    "sql": [
        (
            "create",
            re.compile(
                r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?"
                r"(?:TABLE|VIEW|MATERIALIZED\s+VIEW|INDEX|UNIQUE\s+INDEX|FUNCTION|PROCEDURE|TRIGGER)"
                r"\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_\"`\[\]][A-Za-z0-9_.\"`\[\]]*)",
                re.IGNORECASE,
            ),
        ),
    ],
}

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".md": "markdown",
    ".txt": "text",
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".sql": "sql",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
}


def _normalize_mime(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.split(";", 1)[0].strip().lower()
    if not cleaned:
        return None
    return _MIME_ALIASES.get(cleaned, cleaned)


def _is_mp3_frame_sync(content: bytes) -> bool:
    if len(content) < 2:
        return False
    if content[0] != 0xFF or (content[1] & 0xE0) != 0xE0:
        return False
    # Exclude reserved MPEG version (01) and reserved layer (00).
    if (content[1] & 0x18) == 0x08 or (content[1] & 0x06) == 0x00:
        return False
    # Exclude forbidden bitrate index (1111) when byte 2 is present.
    if len(content) >= 3 and (content[2] & 0xF0) == 0xF0:
        return False
    return True


def _sniff_binary_magic(
    content: bytes,
    ext: str,
    declared_mime: str | None,
) -> tuple[str, AttachmentModality] | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", AttachmentModality.IMAGE)
    if content.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", AttachmentModality.IMAGE)
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ("image/webp", AttachmentModality.IMAGE)
    if content.startswith(b"%PDF-"):
        return ("application/pdf", AttachmentModality.DOCUMENT)
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WAVE":
        return ("audio/wav", AttachmentModality.AUDIO)
    if content.startswith(b"OggS"):
        return ("audio/ogg", AttachmentModality.AUDIO)
    if content.startswith(b"ID3") or _is_mp3_frame_sync(content):
        return ("audio/mpeg", AttachmentModality.AUDIO)
    if len(content) >= 12 and content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in _M4A_AUDIO_BRANDS or ext == ".m4a" or declared_mime == "audio/mp4":
            return ("audio/mp4", AttachmentModality.AUDIO)
        return ("video/mp4", AttachmentModality.VIDEO)
    if content.startswith(b"\x1a\x45\xdf\xa3"):
        if declared_mime == "audio/webm":
            return ("audio/webm", AttachmentModality.AUDIO)
        return ("video/webm", AttachmentModality.VIDEO)
    return None


def _is_valid_utf8_text(content: bytes) -> bool:
    if b"\x00" in content:
        return False
    try:
        decoded = content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    for ch in decoded[:4096]:
        code = ord(ch)
        if code < 32 and ch not in ("\t", "\n", "\r"):
            return False
    return True


def validate_and_sniff_attachment(
    filename: str,
    content: bytes,
    declared_media_type: str | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
) -> tuple[str, AttachmentModality]:
    """Validate size, sniff magic bytes / UTF-8 text, and reject spoofed or unsupported files."""
    if not isinstance(filename, str) or not filename.strip() or "\x00" in filename:
        raise InvalidInputError("Attachment filename must be a non-empty string.")
    if not isinstance(content, (bytes, bytearray)) or len(content) == 0:
        raise InvalidInputError("Attachment content must not be empty.")
    if max_bytes <= 0:
        raise InvalidInputError("max_bytes must be positive.")
    raw = bytes(content)
    if len(raw) > max_bytes:
        raise InvalidInputError(
            f"Attachment size ({len(raw)} bytes) exceeds maximum limit ({max_bytes} bytes)."
        )

    clean_name = Path(filename.strip().replace("\\", "/")).name
    if not clean_name or clean_name in {".", ".."}:
        raise InvalidInputError(f"Invalid attachment filename: {filename!r}")
    ext = Path(clean_name).suffix.lower()
    declared = _normalize_mime(declared_media_type)

    # Check disallowed binary magic signatures early (e.g. ELF, ZIP, PE/EXE with NUL).
    for magic_bytes, label in _FORBIDDEN_BINARY_MAGICS:
        if raw.startswith(magic_bytes):
            raise InvalidInputError(
                f"Unsupported or disallowed binary attachment signature ({label})."
            )
    if raw.startswith(b"MZ") and (b"\x00" in raw[:64] or not _is_valid_utf8_text(raw)):
        raise InvalidInputError("Disallowed PE/EXE binary attachment signature detected.")

    sniffed = _sniff_binary_magic(raw, ext, declared)
    if sniffed is not None:
        media_type, modality = sniffed
        allowed_exts = _BINARY_MIME_TO_EXTENSIONS[media_type]
        if ext and ext not in allowed_exts:
            raise InvalidInputError(
                f"Attachment extension {ext!r} does not match sniffed content type {media_type!r}."
            )
        if declared is not None and declared != "application/octet-stream":
            # Allow audio/webm <-> video/webm and audio/mp4 <-> video/mp4 only if matching.
            if declared != media_type:
                raise InvalidInputError(
                    f"Declared media_type {declared_media_type!r} conflicts with "
                    f"sniffed content type {media_type!r}."
                )
        return media_type, modality

    # Fallback: UTF-8 text / Markdown / code files must match an allowed text extension.
    if ext in _TEXT_EXTENSION_TO_MIME:
        if not _is_valid_utf8_text(raw):
            raise InvalidInputError(
                f"Attachment {clean_name!r} is not valid UTF-8 text (binary bytes detected)."
            )
        media_type = _TEXT_EXTENSION_TO_MIME[ext]
        if declared is not None and declared not in {
            "application/octet-stream",
            "text/plain",
            media_type,
        }:
            raise InvalidInputError(
                f"Declared media_type {declared_media_type!r} conflicts with "
                f"text/code attachment type {media_type!r}."
            )
        return media_type, AttachmentModality.DOCUMENT

    raise InvalidInputError(
        f"Unsupported or spoofed attachment format for {clean_name!r} "
        "(unrecognized magic bytes or disallowed extension)."
    )


def _validate_http_base_url(raw_url: str, *, env_var: str) -> str:
    stripped = raw_url.strip()
    if not stripped:
        raise ConfigurationError(f"{env_var} is required and must be a valid http(s) URL.")
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            f"{env_var} must be a valid http(s) URL without userinfo, query, or fragment."
        ) from None
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or bool(parts.query)
        or bool(parts.fragment)
    ):
        raise ConfigurationError(
            f"{env_var} must be a valid http(s) URL without userinfo, query, or fragment."
        )
    return stripped.rstrip("/")


def _validate_positive_float(value: float, *, env_var: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ConfigurationError(f"{env_var} must be a positive finite number.")
    return parsed


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _build_summary_l0(text: str, *, fallback: str) -> str:
    for line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip().lstrip("#-* ").strip()
        if cleaned:
            if len(cleaned) > _SUMMARY_MAX_CHARS:
                return f"{cleaned[: _SUMMARY_MAX_CHARS - 3].rstrip()}..."
            return cleaned
    clean_fallback = re.sub(r"\s+", " ", fallback).strip()
    return clean_fallback[:_SUMMARY_MAX_CHARS]


def format_timestamp_mmss(seconds: float) -> str:
    """Format a non-negative timestamp in seconds as `[mm:ss]`."""
    safe_sec = max(0, int(seconds)) if math.isfinite(seconds) else 0
    minutes, secs = divmod(safe_sec, 60)
    return f"[{minutes:02d}:{secs:02d}]"


def _format_transcript_segments(segments: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        raw_text = seg.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            continue
        start_sec: float = 0.0
        if "begin_time" in seg and isinstance(seg["begin_time"], (int, float)):
            start_sec = float(seg["begin_time"]) / 1000.0
        elif "start_ms" in seg and isinstance(seg["start_ms"], (int, float)):
            start_sec = float(seg["start_ms"]) / 1000.0
        elif "start" in seg and isinstance(seg["start"], (int, float)):
            start_sec = float(seg["start"])
        lines.append(f"{format_timestamp_mmss(start_sec)} {raw_text.strip()}")
    return "\n".join(lines)


def _sanitize_task_id(task_id: str, *, label: str) -> str:
    """Validate and percent-encode an upstream async task_id before path interpolation."""
    clean = task_id.strip()
    if (
        not clean
        or len(clean) > 256
        or ".." in clean
        or "/" in clean
        or "\\" in clean
        or any(ch.isspace() or ord(ch) < 32 for ch in clean)
    ):
        raise UpstreamParserError(f"{label} returned an invalid task_id.")
    return quote(clean, safe="-._~")


def _is_non_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_non_public_ip(ip_obj.ipv4_mapped):
            return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _looks_like_obfuscated_ip(hostname: str) -> bool:
    """Detect decimal/hex/octal/short-form IPv4 literals (e.g. 127.1, 0177.0.0.1, 2130706433)."""
    labels = hostname.split(".")
    last = labels[-1]
    if last.isdigit():
        return True
    if last.startswith(("0x", "0X")):
        try:
            int(last, 16)
            return True
        except ValueError:
            return False
    return False


def _validate_remote_download_url(
    url: str, *, allowed_base_url: str, label: str
) -> str:
    """Validate an upstream-provided result/transcript URL against SSRF vectors."""
    raw = url.strip()
    if not raw or any(ord(ch) < 32 for ch in raw):
        raise UpstreamParserError(f"{label} returned an empty or malformed download URL.")
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        raise UpstreamParserError(f"{label} returned a malformed download URL.") from None
    if parts.scheme.lower() not in {"http", "https"}:
        raise UpstreamParserError(
            f"{label} download URL uses disallowed scheme: {parts.scheme!r}."
        )
    if parts.username is not None or parts.password is not None:
        raise UpstreamParserError(f"{label} download URL must not contain userinfo.")
    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UpstreamParserError(f"{label} download URL is missing a hostname.")

    allowed_host = (urlsplit(allowed_base_url).hostname or "").strip().lower().rstrip(".")
    if hostname == allowed_host:
        return raw

    if (
        hostname in {"localhost", "localhost.localdomain"}
        or hostname.endswith((".local", ".internal", ".localhost"))
        or ("." not in hostname and ":" not in hostname)
    ):
        raise UpstreamParserError(
            f"{label} download URL targets a disallowed internal host: {hostname!r}."
        )
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_non_public_ip(ip_obj):
            raise UpstreamParserError(
                f"{label} download URL targets a disallowed non-public IP address."
            )
    elif _looks_like_obfuscated_ip(hostname):
        raise UpstreamParserError(
            f"{label} download URL targets a disallowed obfuscated IP literal."
        )
    return raw


async def _bounded_get_response(
    client: httpx.AsyncClient,
    url: str,
    *,
    api_key: str,
    label: str,
    max_bytes: int = _MAX_REMOTE_RESULT_BYTES,
) -> tuple[bytes, str]:
    """Fetch remote URL with a strict response byte ceiling and redacted error handling."""
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code >= 400:
                err_buf = bytearray()
                async for chunk in resp.aiter_bytes(512):
                    remaining = 512 - len(err_buf)
                    if remaining <= 0:
                        break
                    err_buf.extend(chunk[:remaining])
                snippet = bytes(err_buf).decode("utf-8", errors="replace")[:240]
                detail = _redact_secret(f"HTTP {resp.status_code}: {snippet}", api_key)
                raise UpstreamParserError(f"{label} download failed ({detail})")
            ctype = (resp.headers.get("content-type") or "").lower()
            content_len = resp.headers.get("content-length")
            if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                raise UpstreamParserError(
                    f"{label} download exceeds maximum size ({max_bytes} bytes)."
                )
            buf = bytearray()
            async for chunk in resp.aiter_bytes(_ZIP_READ_CHUNK_BYTES):
                if len(buf) + len(chunk) > max_bytes:
                    raise UpstreamParserError(
                        f"{label} download exceeds maximum size ({max_bytes} bytes)."
                    )
                buf.extend(chunk)
            return bytes(buf), ctype
    except UpstreamParserError:
        raise
    except httpx.HTTPError as exc:
        detail = _redact_secret(str(exc), api_key) or type(exc).__name__
        raise UpstreamParserError(
            f"{label} download transport error ({type(exc).__name__}): {detail}"
        ) from None


def _extract_markdown_from_zip_bytes(
    raw_zip: bytes, *, max_uncompressed_bytes: int = _MAX_REMOTE_RESULT_BYTES
) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            md_names = sorted(
                name
                for name in zf.namelist()
                if name.lower().endswith(".md") and not name.endswith("/")
            )
            if not md_names:
                raise UpstreamParserError(
                    "MinerU result archive contains no Markdown (.md) files."
                )
            total_read = 0
            parts: list[str] = []
            for name in md_names:
                info = zf.getinfo(name)
                if info.file_size > max_uncompressed_bytes - total_read:
                    raise UpstreamParserError(
                        "MinerU result ZIP uncompressed size exceeds safety ceiling."
                    )
                entry_buf = bytearray()
                with zf.open(info, "r") as member:
                    while True:
                        chunk = member.read(_ZIP_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_read += len(chunk)
                        if total_read > max_uncompressed_bytes:
                            raise UpstreamParserError(
                                "MinerU result ZIP uncompressed size exceeds safety ceiling."
                            )
                        entry_buf.extend(chunk)
                decoded = bytes(entry_buf).decode("utf-8", errors="replace").strip()
                if decoded:
                    parts.append(decoded)
            return "\n\n".join(parts)
    except UpstreamParserError:
        raise
    except zipfile.BadZipFile as exc:
        raise UpstreamParserError(f"MinerU returned corrupted ZIP archive: {exc}") from None


class VlmClient:
    """OpenAI-compatible pure-HTTP Vision-Language Model client with fail-fast config."""

    def __init__(
        self,
        cfg: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._external_client = http_client
        self._transport = transport

    def validate_config(self) -> tuple[str, str, str, float]:
        api_key = self.cfg.vlm_api_key.strip()
        if not api_key:
            raise ConfigurationError(
                "MEMOHUB_VLM_API_KEY is required to parse image attachments "
                "(never falls back to MEMOHUB_LLM_API_KEY)."
            )
        model = self.cfg.vlm_model.strip()
        if not model:
            raise ConfigurationError("MEMOHUB_VLM_MODEL is required to parse image attachments.")
        base_url = _validate_http_base_url(
            self.cfg.vlm_base_url, env_var="MEMOHUB_VLM_BASE_URL"
        )
        timeout_s = _validate_positive_float(
            self.cfg.vlm_timeout_s, env_var="MEMOHUB_VLM_TIMEOUT_S"
        )
        return base_url, api_key, model, timeout_s

    async def aclose(self) -> None:
        return None

    async def parse_image(
        self,
        filename: str,
        content: bytes,
        *,
        media_type: str,
        prompt_hint: str | None = None,
    ) -> ParsedAttachmentResult:
        """Send base64 vision payload to POST {vlm_base_url}/chat/completions."""
        base_url, api_key, model, timeout_s = self.validate_config()
        url = f"{base_url}/chat/completions"
        b64_img = base64.b64encode(content).decode("ascii")
        user_prompt = (
            prompt_hint.strip()
            if isinstance(prompt_hint, str) and prompt_hint.strip()
            else f"Extract all text, structure, and key details from image '{filename}'."
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": _VLM_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{media_type};base64,{b64_img}"},
                        },
                    ],
                },
            ],
        }

        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=payload,
                )
            else:
                async with _create_async_client(
                    url, timeout=timeout_s, transport=self._transport
                ) as client:
                    resp = await client.post(
                        url,
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                    )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"VLM request failed ({detail})") from None
        except httpx.TimeoutException as exc:
            raise UpstreamParserError(
                f"VLM request timed out: {_redact_secret(str(exc), api_key)}"
            ) from None
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"VLM transport error: {_redact_secret(str(exc), api_key)}"
            ) from None
        except ValueError as exc:
            raise UpstreamParserError(
                f"VLM returned invalid JSON: {_redact_secret(str(exc), api_key)}"
            ) from None

        text = self._extract_completion_text(body)
        raw_model = body.get("model") if isinstance(body, dict) else None
        reported_model = (
            raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else model
        )
        prompt_tokens = 0
        completion_tokens = 0
        parsed_usage = extract_openai_usage(body)
        if parsed_usage is not None:
            prompt_tokens, completion_tokens, total_tokens = parsed_usage
            emit_captured_usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                model=reported_model,
                estimated=False,
            )

        return ParsedAttachmentResult(
            text=text,
            summary_l0=_build_summary_l0(text, fallback=filename),
            parser_provider="vlm",
            media_type=media_type,
            modality=AttachmentModality.IMAGE,
            usage_operation=UsageOperation.VLM,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=reported_model,
            metadata={"filename": filename, "model": reported_model},
        )

    @staticmethod
    def _extract_completion_text(body: Any) -> str:
        if not isinstance(body, dict):
            raise UpstreamParserError(
                "Invalid VLM /chat/completions response: expected JSON object."
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise UpstreamParserError(
                "Invalid VLM /chat/completions response: missing 'choices'."
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise UpstreamParserError(
                "Invalid VLM /chat/completions response: missing 'message'."
            )
        content = message.get("content")
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            parts = [
                str(part.get("text", "")).strip()
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            text = "\n".join(p for p in parts if p).strip()
        else:
            text = ""
        if not text:
            raise UpstreamParserError("VLM /chat/completions returned empty message content.")
        return text


class MinerUClient:
    """Pure-HTTP MinerU PDF parser supporting `cloud_v4` async polling and `self_hosted` sync."""

    def __init__(
        self,
        cfg: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._external_client = http_client
        self._transport = transport

    def validate_config(self) -> tuple[str, str, str, float, float]:
        mode = self.cfg.mineru_mode
        if mode not in {"cloud_v4", "self_hosted"}:
            raise ConfigurationError(f"Unsupported MEMOHUB_MINERU_MODE: {mode!r}")
        base_url = _validate_http_base_url(
            self.cfg.mineru_base_url, env_var="MEMOHUB_MINERU_BASE_URL"
        )
        api_key = self.cfg.mineru_api_key.strip()
        if mode == "cloud_v4" and not api_key:
            raise ConfigurationError(
                "MEMOHUB_MINERU_API_KEY is required when MEMOHUB_MINERU_MODE='cloud_v4'."
            )
        timeout_s = _validate_positive_float(
            self.cfg.mineru_timeout_s, env_var="MEMOHUB_MINERU_TIMEOUT_S"
        )
        poll_interval_s = _validate_positive_float(
            self.cfg.mineru_poll_interval_s, env_var="MEMOHUB_MINERU_POLL_INTERVAL_S"
        )
        return mode, base_url, api_key, timeout_s, poll_interval_s

    async def aclose(self) -> None:
        return None

    async def parse_document(
        self,
        filename: str,
        content: bytes,
        *,
        media_type: str = "application/pdf",
        prompt_hint: str | None = None,
    ) -> ParsedAttachmentResult:
        """Parse a PDF document via MinerU cloud_v4 async API or self_hosted sync API."""
        del prompt_hint
        mode, base_url, api_key, timeout_s, poll_interval_s = self.validate_config()
        if self._external_client is not None:
            return await self._dispatch_parse(
                self._external_client,
                mode=mode,
                base_url=base_url,
                api_key=api_key,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                filename=filename,
                content=content,
                media_type=media_type,
            )
        async with _create_async_client(
            base_url, timeout=timeout_s, transport=self._transport
        ) as client:
            return await self._dispatch_parse(
                client,
                mode=mode,
                base_url=base_url,
                api_key=api_key,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                filename=filename,
                content=content,
                media_type=media_type,
            )

    async def _dispatch_parse(
        self,
        client: httpx.AsyncClient,
        *,
        mode: str,
        base_url: str,
        api_key: str,
        timeout_s: float,
        poll_interval_s: float,
        filename: str,
        content: bytes,
        media_type: str,
    ) -> ParsedAttachmentResult:
        if mode == "cloud_v4":
            return await self._parse_cloud_v4(
                client,
                base_url=base_url,
                api_key=api_key,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                filename=filename,
                content=content,
                media_type=media_type,
            )
        return await self._parse_self_hosted(
            client,
            base_url=base_url,
            api_key=api_key,
            filename=filename,
            content=content,
            media_type=media_type,
        )

    @staticmethod
    def _extract_inline_markdown(payload: dict[str, Any]) -> str | None:
        for key in ("markdown", "md_content", "text", "content"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        results = payload.get("results")
        if isinstance(results, dict):
            parts: list[str] = []
            for entry in results.values():
                if isinstance(entry, dict):
                    md = entry.get("md_content") or entry.get("markdown") or entry.get("text")
                    if isinstance(md, str) and md.strip():
                        parts.append(md.strip())
            if parts:
                return "\n\n".join(parts)
        return None

    async def _fetch_markdown_url(
        self,
        client: httpx.AsyncClient,
        result_url: str,
        *,
        api_key: str,
        allowed_base_url: str,
    ) -> str:
        safe_url = _validate_remote_download_url(
            result_url, allowed_base_url=allowed_base_url, label="MinerU result"
        )
        raw, ctype = await _bounded_get_response(
            client, safe_url, api_key=api_key, label="MinerU result"
        )
        if raw.startswith(b"PK\x03\x04"):
            return _extract_markdown_from_zip_bytes(raw)
        if "json" in ctype:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                md = self._extract_inline_markdown(parsed)
                if md:
                    return md
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise UpstreamParserError("MinerU result URL returned empty Markdown content.")
        return text

    async def _parse_cloud_v4(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        api_key: str,
        timeout_s: float,
        poll_interval_s: float,
        filename: str,
        content: bytes,
        media_type: str,
    ) -> ParsedAttachmentResult:
        headers = {"Authorization": f"Bearer {api_key}"}

        # Real MinerU Cloud v4 local-file flow: POST /file-urls/batch -> presigned PUT ->
        # poll GET /extract-results/batch/{batch_id}. Falls back to /extract/task on 404/405.
        batch_url = f"{base_url}/file-urls/batch"
        batch_payload: dict[str, Any] = {
            "enable_formula": True,
            "enable_table": True,
            "files": [{"name": filename, "is_ocr": True}],
        }
        try:
            batch_resp = await client.post(batch_url, headers=headers, json=batch_payload)
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"MinerU cloud_v4 batch submit transport error: "
                f"{_redact_secret(str(exc), api_key)}"
            ) from None

        if batch_resp.status_code not in {404, 405}:
            return await self._finish_cloud_v4_batch(
                client,
                batch_resp=batch_resp,
                headers=headers,
                base_url=base_url,
                api_key=api_key,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                filename=filename,
                content=content,
                media_type=media_type,
            )

        submit_url = f"{base_url}/extract/task"
        submit_payload: dict[str, Any] = {
            "filename": filename,
            "media_type": media_type,
            "content_base64": base64.b64encode(content).decode("ascii"),
            "is_ocr": True,
            "enable_formula": True,
            "enable_table": True,
        }
        try:
            submit_resp = await client.post(submit_url, headers=headers, json=submit_payload)
            submit_resp.raise_for_status()
            submit_body = submit_resp.json()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"MinerU cloud_v4 submit failed ({detail})") from None
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"MinerU cloud_v4 submit transport error: {_redact_secret(str(exc), api_key)}"
            ) from None
        except ValueError as exc:
            raise UpstreamParserError(
                f"MinerU cloud_v4 submit returned invalid JSON: {_redact_secret(str(exc), api_key)}"
            ) from None

        if not isinstance(submit_body, dict):
            raise UpstreamParserError("MinerU cloud_v4 submit response must be a JSON object.")
        submit_data = (
            submit_body.get("data") if isinstance(submit_body.get("data"), dict) else submit_body
        )
        task_id = submit_data.get("task_id") or submit_body.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise UpstreamParserError("MinerU cloud_v4 submit response missing 'task_id'.")
        safe_task_id = _sanitize_task_id(task_id, label="MinerU cloud_v4")
        task_id = task_id.strip()

        deadline = time.monotonic() + timeout_s
        poll_url = f"{base_url}/extract/task/{safe_task_id}"
        poll_count = 0
        final_body: dict[str, Any] = submit_body
        markdown_text: str | None = None

        while True:
            poll_count += 1
            try:
                poll_resp = await client.get(poll_url, headers=headers)
                poll_resp.raise_for_status()
                poll_body = poll_resp.json()
            except httpx.HTTPStatusError as exc:
                detail = _redact_secret(
                    f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
                )
                raise UpstreamParserError(f"MinerU cloud_v4 poll failed ({detail})") from None
            except httpx.HTTPError as exc:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 poll transport error: {_redact_secret(str(exc), api_key)}"
                ) from None
            except ValueError as exc:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 poll returned invalid JSON: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from None

            if not isinstance(poll_body, dict):
                raise UpstreamParserError("MinerU cloud_v4 poll response must be a JSON object.")
            final_body = poll_body
            data = poll_body.get("data") if isinstance(poll_body.get("data"), dict) else poll_body
            state = str(data.get("state") or data.get("status") or "").strip().lower()

            if state in {"done", "completed", "succeeded", "success"}:
                markdown_text = self._extract_inline_markdown(data)
                if markdown_text is None:
                    result_url = (
                        data.get("markdown_url")
                        or data.get("full_md_url")
                        or data.get("full_zip_url")
                        or data.get("result_url")
                    )
                    if not isinstance(result_url, str) or not result_url.strip():
                        raise UpstreamParserError(
                            f"MinerU cloud_v4 task {task_id} completed without markdown or URL."
                        )
                    markdown_text = await self._fetch_markdown_url(
                        client,
                        result_url.strip(),
                        api_key=api_key,
                        allowed_base_url=base_url,
                    )
                break

            if state in {"failed", "error", "cancelled", "canceled"}:
                err_msg = _redact_secret(
                    str(data.get("err_msg") or data.get("error") or state), api_key
                )
                raise UpstreamParserError(f"MinerU cloud_v4 task {task_id} failed: {err_msg}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 task {task_id} timed out after {timeout_s}s."
                )
            await asyncio.sleep(min(poll_interval_s, remaining))

        prompt_tokens, completion_tokens = self._emit_usage_if_present(
            final_body, model_name="mineru-cloud_v4"
        )
        assert markdown_text is not None
        return ParsedAttachmentResult(
            text=markdown_text,
            summary_l0=_build_summary_l0(markdown_text, fallback=filename),
            parser_provider="mineru:cloud_v4",
            media_type=media_type,
            modality=AttachmentModality.DOCUMENT,
            usage_operation=UsageOperation.PARSE,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name="mineru-cloud_v4",
            metadata={
                "filename": filename,
                "mode": "cloud_v4",
                "task_id": task_id,
                "polls": poll_count,
            },
        )

    async def _finish_cloud_v4_batch(
        self,
        client: httpx.AsyncClient,
        *,
        batch_resp: httpx.Response,
        headers: dict[str, str],
        base_url: str,
        api_key: str,
        timeout_s: float,
        poll_interval_s: float,
        filename: str,
        content: bytes,
        media_type: str,
    ) -> ParsedAttachmentResult:
        try:
            batch_resp.raise_for_status()
            batch_body = batch_resp.json()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"MinerU cloud_v4 batch submit failed ({detail})") from None
        except ValueError as exc:
            raise UpstreamParserError(
                f"MinerU cloud_v4 batch submit returned invalid JSON: "
                f"{_redact_secret(str(exc), api_key)}"
            ) from None

        if not isinstance(batch_body, dict):
            raise UpstreamParserError("MinerU cloud_v4 batch response must be a JSON object.")
        batch_code = batch_body.get("code")
        if batch_code is not None and (isinstance(batch_code, bool) or batch_code != 0):
            err_msg = _redact_secret(str(batch_body.get("msg") or batch_code), api_key)
            raise UpstreamParserError(f"MinerU cloud_v4 batch rejected: {err_msg}")

        data = batch_body.get("data") if isinstance(batch_body.get("data"), dict) else batch_body
        batch_id = data.get("batch_id")
        file_urls = data.get("file_urls")
        if (
            not isinstance(batch_id, str)
            or not batch_id.strip()
            or not isinstance(file_urls, list)
            or not file_urls
            or not isinstance(file_urls[0], str)
            or not file_urls[0].strip()
        ):
            raise UpstreamParserError(
                "MinerU cloud_v4 batch response missing 'batch_id' or 'file_urls'."
            )
        safe_batch_id = _sanitize_task_id(batch_id, label="MinerU cloud_v4 batch")
        batch_id = batch_id.strip()
        upload_url = _validate_remote_download_url(
            file_urls[0].strip(), allowed_base_url=base_url, label="MinerU upload"
        )

        # Upload raw PDF bytes directly to presigned URL without Authorization header.
        try:
            put_resp = await client.put(upload_url, content=content)
            put_resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"MinerU cloud_v4 upload PUT failed ({detail})") from None
        except httpx.HTTPError as exc:
            parsed_upload = urlsplit(upload_url)
            safe_target = f"{parsed_upload.scheme}://{parsed_upload.netloc}{parsed_upload.path}"
            raise UpstreamParserError(
                f"MinerU cloud_v4 upload PUT transport error ({safe_target}): "
                f"{type(exc).__name__}"
            ) from None

        deadline = time.monotonic() + timeout_s
        poll_url = f"{base_url}/extract-results/batch/{safe_batch_id}"
        poll_count = 0
        final_body: dict[str, Any] = batch_body
        markdown_text: str | None = None

        while True:
            poll_count += 1
            try:
                poll_resp = await client.get(poll_url, headers=headers)
                poll_resp.raise_for_status()
                poll_body = poll_resp.json()
            except httpx.HTTPStatusError as exc:
                detail = _redact_secret(
                    f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
                )
                raise UpstreamParserError(f"MinerU cloud_v4 batch poll failed ({detail})") from None
            except httpx.HTTPError as exc:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 batch poll transport error: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from None
            except ValueError as exc:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 batch poll returned invalid JSON: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from None

            if not isinstance(poll_body, dict):
                raise UpstreamParserError("MinerU cloud_v4 batch poll response must be JSON.")
            poll_code = poll_body.get("code")
            if poll_code is not None and (isinstance(poll_code, bool) or poll_code != 0):
                err_msg = _redact_secret(
                    str(poll_body.get("msg") or poll_body.get("error") or poll_code), api_key
                )
                raise UpstreamParserError(
                    f"MinerU cloud_v4 batch {batch_id} poll rejected: {err_msg}"
                )
            final_body = poll_body
            poll_data = (
                poll_body.get("data") if isinstance(poll_body.get("data"), dict) else poll_body
            )
            extract_list = poll_data.get("extract_result")
            entry = (
                extract_list[0]
                if isinstance(extract_list, list)
                and extract_list
                and isinstance(extract_list[0], dict)
                else poll_data
            )
            state = str(entry.get("state") or entry.get("status") or "").strip().lower()

            if state in {"done", "completed", "succeeded", "success"}:
                markdown_text = self._extract_inline_markdown(entry)
                if markdown_text is None:
                    result_url = (
                        entry.get("markdown_url")
                        or entry.get("full_md_url")
                        or entry.get("full_zip_url")
                        or entry.get("result_url")
                    )
                    if not isinstance(result_url, str) or not result_url.strip():
                        raise UpstreamParserError(
                            f"MinerU cloud_v4 batch {batch_id} completed without markdown or URL."
                        )
                    markdown_text = await self._fetch_markdown_url(
                        client,
                        result_url.strip(),
                        api_key=api_key,
                        allowed_base_url=base_url,
                    )
                break

            if state in {"failed", "error", "cancelled", "canceled"}:
                err_msg = _redact_secret(
                    str(entry.get("err_msg") or entry.get("error") or state), api_key
                )
                raise UpstreamParserError(f"MinerU cloud_v4 batch {batch_id} failed: {err_msg}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamParserError(
                    f"MinerU cloud_v4 batch {batch_id} timed out after {timeout_s}s."
                )
            await asyncio.sleep(min(poll_interval_s, remaining))

        prompt_tokens, completion_tokens = self._emit_usage_if_present(
            final_body, model_name="mineru-cloud_v4"
        )
        assert markdown_text is not None
        return ParsedAttachmentResult(
            text=markdown_text,
            summary_l0=_build_summary_l0(markdown_text, fallback=filename),
            parser_provider="mineru:cloud_v4",
            media_type=media_type,
            modality=AttachmentModality.DOCUMENT,
            usage_operation=UsageOperation.PARSE,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name="mineru-cloud_v4",
            metadata={
                "filename": filename,
                "mode": "cloud_v4",
                "batch_id": batch_id,
                "polls": poll_count,
            },
        )

    async def _parse_self_hosted(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        api_key: str,
        filename: str,
        content: bytes,
        media_type: str,
    ) -> ParsedAttachmentResult:
        url = f"{base_url}/file_parse"
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            resp = await client.post(
                url,
                headers=headers,
                files={"files": (filename, content, media_type)},
                data={"return_md": "true"},
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"MinerU self_hosted parse failed ({detail})") from None
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"MinerU self_hosted transport error: {_redact_secret(str(exc), api_key)}"
            ) from None

        ctype = (resp.headers.get("content-type") or "").lower()
        body: Any = None
        if "json" in ctype:
            try:
                body = resp.json()
            except ValueError as exc:
                raise UpstreamParserError(
                    f"MinerU self_hosted returned invalid JSON: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from None
            if not isinstance(body, dict):
                raise UpstreamParserError("MinerU self_hosted response must be a JSON object.")
            markdown_text = self._extract_inline_markdown(body)
        else:
            markdown_text = resp.text.strip()

        if not markdown_text:
            raise UpstreamParserError("MinerU self_hosted returned empty Markdown output.")

        prompt_tokens, completion_tokens = self._emit_usage_if_present(
            body, model_name="mineru-self_hosted"
        )
        return ParsedAttachmentResult(
            text=markdown_text,
            summary_l0=_build_summary_l0(markdown_text, fallback=filename),
            parser_provider="mineru:self_hosted",
            media_type=media_type,
            modality=AttachmentModality.DOCUMENT,
            usage_operation=UsageOperation.PARSE,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name="mineru-self_hosted",
            metadata={"filename": filename, "mode": "self_hosted"},
        )

    @staticmethod
    def _emit_usage_if_present(body: Any, *, model_name: str) -> tuple[int, int]:
        parsed = extract_openai_usage(body)
        if parsed is None:
            return 0, 0
        prompt_tokens, completion_tokens, total_tokens = parsed
        emit_captured_usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=model_name,
            estimated=False,
        )
        return prompt_tokens, completion_tokens


class AsrClient:
    """Pure-HTTP ASR client (`openai` multipart / `dashscope` async) with optional `ffmpeg`."""

    def __init__(
        self,
        cfg: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._external_client = http_client
        self._transport = transport

    def validate_config(self) -> tuple[str, str, str, str, float, float]:
        mode = self.cfg.asr_mode
        if mode not in {"openai", "dashscope"}:
            raise ConfigurationError(f"Unsupported MEMOHUB_ASR_MODE: {mode!r}")
        api_key = self.cfg.asr_api_key.strip()
        if not api_key:
            raise ConfigurationError(
                "MEMOHUB_ASR_API_KEY is required to transcribe audio/video attachments."
            )
        model = self.cfg.asr_model.strip()
        if not model:
            raise ConfigurationError(
                "MEMOHUB_ASR_MODEL is required to transcribe audio/video attachments."
            )
        base_url = _validate_http_base_url(
            self.cfg.asr_base_url, env_var="MEMOHUB_ASR_BASE_URL"
        )
        timeout_s = _validate_positive_float(
            self.cfg.asr_timeout_s, env_var="MEMOHUB_ASR_TIMEOUT_S"
        )
        poll_interval_s = _validate_positive_float(
            self.cfg.asr_poll_interval_s, env_var="MEMOHUB_ASR_POLL_INTERVAL_S"
        )
        return mode, base_url, api_key, model, timeout_s, poll_interval_s

    async def aclose(self) -> None:
        return None

    async def _extract_audio_from_video(
        self,
        filename: str,
        content: bytes,
        *,
        timeout_s: float,
    ) -> tuple[str, bytes, str]:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise InvalidInputError(
                "Video audio extraction requires 'ffmpeg' on PATH, which is not available. "
                "Install ffmpeg or upload an audio attachment (mp3/wav/ogg/m4a) directly."
            )
        raw_suffix = Path(filename).suffix.lower()
        safe_suffix = raw_suffix if raw_suffix in {".mp4", ".m4v", ".webm"} else ".mp4"
        stem = Path(filename).stem or "video"
        with tempfile.TemporaryDirectory(prefix="memohub_asr_") as tmp_dir:
            in_path = Path(tmp_dir) / f"input_media{safe_suffix}"
            out_path = Path(tmp_dir) / "output.wav"
            await asyncio.to_thread(in_path.write_bytes, content)
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-y",
                "-i",
                str(in_path),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(out_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            except TimeoutError:
                proc.kill()
                await proc.communicate()
                raise InvalidInputError(
                    f"ffmpeg audio extraction timed out after {timeout_s}s."
                ) from None
            if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
                stderr_snippet = stderr_bytes.decode("utf-8", errors="replace").strip()[-300:]
                raise InvalidInputError(
                    f"ffmpeg failed to extract audio from video {filename!r}: {stderr_snippet}"
                )
            audio_bytes = await asyncio.to_thread(out_path.read_bytes)
        return f"{stem}.wav", audio_bytes, "audio/wav"

    async def parse_media(
        self,
        filename: str,
        content: bytes,
        *,
        media_type: str,
        modality: AttachmentModality,
        prompt_hint: str | None = None,
    ) -> ParsedAttachmentResult:
        """Transcribe audio or video bytes using OpenAI Whisper or DashScope async ASR."""
        mode, base_url, api_key, model, timeout_s, poll_interval_s = self.validate_config()
        audio_filename = filename
        audio_bytes = content
        audio_media_type = media_type
        extracted_via_ffmpeg = False

        if modality == AttachmentModality.VIDEO:
            audio_filename, audio_bytes, audio_media_type = await self._extract_audio_from_video(
                filename, content, timeout_s=timeout_s
            )
            extracted_via_ffmpeg = True

        if self._external_client is not None:
            result = await self._dispatch_asr(
                self._external_client,
                mode=mode,
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                audio_filename=audio_filename,
                audio_bytes=audio_bytes,
                audio_media_type=audio_media_type,
                original_media_type=media_type,
                modality=modality,
                prompt_hint=prompt_hint,
            )
        else:
            async with _create_async_client(
                base_url, timeout=timeout_s, transport=self._transport
            ) as client:
                result = await self._dispatch_asr(
                    client,
                    mode=mode,
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    timeout_s=timeout_s,
                    poll_interval_s=poll_interval_s,
                    audio_filename=audio_filename,
                    audio_bytes=audio_bytes,
                    audio_media_type=audio_media_type,
                    original_media_type=media_type,
                    modality=modality,
                    prompt_hint=prompt_hint,
                )

        if extracted_via_ffmpeg:
            result.metadata["ffmpeg_extracted"] = True
        result.metadata.setdefault("filename", filename)
        return result

    async def _dispatch_asr(
        self,
        client: httpx.AsyncClient,
        *,
        mode: str,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float,
        poll_interval_s: float,
        audio_filename: str,
        audio_bytes: bytes,
        audio_media_type: str,
        original_media_type: str,
        modality: AttachmentModality,
        prompt_hint: str | None,
    ) -> ParsedAttachmentResult:
        if mode == "openai":
            return await self._transcribe_openai(
                client,
                base_url=base_url,
                api_key=api_key,
                model=model,
                audio_filename=audio_filename,
                audio_bytes=audio_bytes,
                audio_media_type=audio_media_type,
                original_media_type=original_media_type,
                modality=modality,
                prompt_hint=prompt_hint,
            )
        return await self._transcribe_dashscope(
            client,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            audio_filename=audio_filename,
            audio_bytes=audio_bytes,
            audio_media_type=audio_media_type,
            original_media_type=original_media_type,
            modality=modality,
            prompt_hint=prompt_hint,
        )

    async def _transcribe_openai(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        api_key: str,
        model: str,
        audio_filename: str,
        audio_bytes: bytes,
        audio_media_type: str,
        original_media_type: str,
        modality: AttachmentModality,
        prompt_hint: str | None,
    ) -> ParsedAttachmentResult:
        url = f"{base_url}/audio/transcriptions"
        form_data: dict[str, str] = {"model": model, "response_format": "verbose_json"}
        if isinstance(prompt_hint, str) and prompt_hint.strip():
            form_data["prompt"] = prompt_hint.strip()
        try:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (audio_filename, audio_bytes, audio_media_type)},
                data=form_data,
            )
            if (
                resp.status_code in {400, 422}
                and "response_format" in resp.text.lower()
                and form_data.get("response_format") == "verbose_json"
            ):
                fallback_data = {**form_data, "response_format": "json"}
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": (audio_filename, audio_bytes, audio_media_type)},
                    data=fallback_data,
                )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"OpenAI ASR request failed ({detail})") from None
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"OpenAI ASR transport error: {_redact_secret(str(exc), api_key)}"
            ) from None
        except ValueError as exc:
            raise UpstreamParserError(
                f"OpenAI ASR returned invalid JSON: {_redact_secret(str(exc), api_key)}"
            ) from None

        if not isinstance(body, dict):
            raise UpstreamParserError("Invalid OpenAI ASR response: expected JSON object.")
        segments = body.get("segments")
        transcript = ""
        if isinstance(segments, list) and segments:
            transcript = _format_transcript_segments(segments)
        if not transcript:
            raw_text = body.get("text")
            transcript = raw_text.strip() if isinstance(raw_text, str) else ""
        if not transcript:
            raise UpstreamParserError("OpenAI ASR returned empty transcript.")

        prompt_tokens, completion_tokens = self._emit_usage_if_present(body, model_name=model)
        meta: dict[str, Any] = {"mode": "openai", "model": model}
        if isinstance(body.get("language"), str):
            meta["language"] = body["language"]
        if isinstance(body.get("duration"), (int, float)):
            meta["duration_s"] = float(body["duration"])

        return ParsedAttachmentResult(
            text=transcript,
            summary_l0=_build_summary_l0(transcript, fallback=audio_filename),
            parser_provider="asr:openai",
            media_type=original_media_type,
            modality=modality,
            usage_operation=UsageOperation.ASR,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=model,
            metadata=meta,
        )

    @staticmethod
    def _extract_dashscope_transcript(payload: Any) -> str:
        if not isinstance(payload, dict):
            return ""
        transcripts = payload.get("transcripts")
        if isinstance(transcripts, list):
            sentences: list[dict[str, Any]] = []
            plain_parts: list[str] = []
            for item in transcripts:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("sentences"), list) and item["sentences"]:
                    sentences.extend(
                        s for s in item["sentences"] if isinstance(s, dict)
                    )
                elif isinstance(item.get("text"), str) and item["text"].strip():
                    plain_parts.append(item["text"].strip())
            if sentences:
                formatted = _format_transcript_segments(sentences)
                if formatted:
                    return formatted
            if plain_parts:
                return "\n".join(plain_parts)
        segments = payload.get("segments") or payload.get("sentences")
        if isinstance(segments, list) and segments:
            formatted = _format_transcript_segments(segments)
            if formatted:
                return formatted
        raw_text = payload.get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            return raw_text.strip()
        return ""

    async def _transcribe_dashscope(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float,
        poll_interval_s: float,
        audio_filename: str,
        audio_bytes: bytes,
        audio_media_type: str,
        original_media_type: str,
        modality: AttachmentModality,
        prompt_hint: str | None,
    ) -> ParsedAttachmentResult:
        submit_url = f"{base_url}/services/audio/asr/transcription"
        submit_headers = {
            "Authorization": f"Bearer {api_key}",
            "X-DashScope-Async": "enable",
        }
        params: dict[str, Any] = {}
        if isinstance(prompt_hint, str) and prompt_hint.strip():
            params["prompt"] = prompt_hint.strip()
        submit_payload: dict[str, Any] = {
            "model": model,
            "input": {
                "filename": audio_filename,
                "media_type": audio_media_type,
                "audio_base64": base64.b64encode(audio_bytes).decode("ascii"),
            },
            "parameters": params,
        }
        try:
            submit_resp = await client.post(
                submit_url, headers=submit_headers, json=submit_payload
            )
            submit_resp.raise_for_status()
            submit_body = submit_resp.json()
        except httpx.HTTPStatusError as exc:
            detail = _redact_secret(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
            )
            raise UpstreamParserError(f"DashScope ASR submit failed ({detail})") from None
        except httpx.HTTPError as exc:
            raise UpstreamParserError(
                f"DashScope ASR submit transport error: {_redact_secret(str(exc), api_key)}"
            ) from None
        except ValueError as exc:
            raise UpstreamParserError(
                f"DashScope ASR submit returned invalid JSON: "
                f"{_redact_secret(str(exc), api_key)}"
            ) from None

        if not isinstance(submit_body, dict):
            raise UpstreamParserError("DashScope ASR submit response must be a JSON object.")
        raw_out = submit_body.get("output")
        out_obj = raw_out if isinstance(raw_out, dict) else submit_body
        task_id = out_obj.get("task_id") or submit_body.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise UpstreamParserError("DashScope ASR submit response missing 'task_id'.")
        safe_task_id = _sanitize_task_id(task_id, label="DashScope ASR")
        task_id = task_id.strip()

        poll_headers = {"Authorization": f"Bearer {api_key}"}
        poll_url = f"{base_url}/tasks/{safe_task_id}"
        deadline = time.monotonic() + timeout_s
        poll_count = 0
        final_body: dict[str, Any] = submit_body
        transcript = ""

        while True:
            poll_count += 1
            try:
                poll_resp = await client.get(poll_url, headers=poll_headers)
                poll_resp.raise_for_status()
                poll_body = poll_resp.json()
            except httpx.HTTPStatusError as exc:
                detail = _redact_secret(
                    f"HTTP {exc.response.status_code}: {exc.response.text[:300]}", api_key
                )
                raise UpstreamParserError(f"DashScope ASR poll failed ({detail})") from None
            except httpx.HTTPError as exc:
                raise UpstreamParserError(
                    f"DashScope ASR poll transport error: {_redact_secret(str(exc), api_key)}"
                ) from None
            except ValueError as exc:
                raise UpstreamParserError(
                    f"DashScope ASR poll returned invalid JSON: "
                    f"{_redact_secret(str(exc), api_key)}"
                ) from None

            if not isinstance(poll_body, dict):
                raise UpstreamParserError("DashScope ASR poll response must be a JSON object.")
            final_body = poll_body
            output = (
                poll_body.get("output") if isinstance(poll_body.get("output"), dict) else poll_body
            )
            status = str(output.get("task_status") or output.get("status") or "").strip().upper()

            if status in {"SUCCEEDED", "DONE", "COMPLETED"}:
                transcript_url: str | None = None
                raw_results = output.get("results")
                if isinstance(raw_results, list):
                    for entry in raw_results:
                        if isinstance(entry, dict) and isinstance(
                            entry.get("transcription_url"), str
                        ):
                            transcript_url = entry["transcription_url"].strip()
                            break
                if not transcript_url and isinstance(output.get("transcription_url"), str):
                    transcript_url = output["transcription_url"].strip()

                if transcript_url:
                    safe_t_url = _validate_remote_download_url(
                        transcript_url,
                        allowed_base_url=base_url,
                        label="DashScope ASR transcript",
                    )
                    raw_t, _ = await _bounded_get_response(
                        client,
                        safe_t_url,
                        api_key=api_key,
                        label="DashScope ASR transcript",
                    )
                    try:
                        t_body = json.loads(raw_t.decode("utf-8", errors="replace"))
                    except ValueError as exc:
                        raise UpstreamParserError(
                            f"DashScope ASR transcript invalid JSON: "
                            f"{_redact_secret(str(exc), api_key)}"
                        ) from None
                    transcript = self._extract_dashscope_transcript(t_body)
                else:
                    transcript = self._extract_dashscope_transcript(output)

                if not transcript:
                    raise UpstreamParserError(
                        f"DashScope ASR task {task_id} succeeded with empty transcript."
                    )
                break

            if status in {"FAILED", "CANCELED", "CANCELLED", "UNKNOWN"}:
                err_msg = _redact_secret(
                    str(output.get("message") or output.get("error") or status), api_key
                )
                raise UpstreamParserError(f"DashScope ASR task {task_id} failed: {err_msg}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamParserError(
                    f"DashScope ASR task {task_id} timed out after {timeout_s}s."
                )
            await asyncio.sleep(min(poll_interval_s, remaining))

        prompt_tokens, completion_tokens = self._emit_usage_if_present(
            final_body, model_name=model
        )
        return ParsedAttachmentResult(
            text=transcript,
            summary_l0=_build_summary_l0(transcript, fallback=audio_filename),
            parser_provider="asr:dashscope",
            media_type=original_media_type,
            modality=modality,
            usage_operation=UsageOperation.ASR,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=model,
            metadata={
                "mode": "dashscope",
                "model": model,
                "task_id": task_id,
                "polls": poll_count,
            },
        )

    @staticmethod
    def _emit_usage_if_present(body: Any, *, model_name: str) -> tuple[int, int]:
        parsed = extract_openai_usage(body)
        if parsed is None:
            return 0, 0
        prompt_tokens, completion_tokens, total_tokens = parsed
        emit_captured_usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=model_name,
            estimated=False,
        )
        return prompt_tokens, completion_tokens


class MarkdownCodeParser:
    """Zero-dependency deterministic parser for Markdown, config, text, and source code."""

    def parse(
        self,
        filename: str,
        content: bytes,
        *,
        media_type: str = "text/plain",
    ) -> ParsedAttachmentResult:
        """Produce heading/symbol skeleton + line-numbered UTF-8 text (zero LLM usage)."""
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise InvalidInputError(
                f"Cannot parse {filename!r} as UTF-8 Markdown/code: {exc}"
            ) from exc

        clean_name = Path(filename.strip().replace("\\", "/")).name or filename
        ext = Path(clean_name).suffix.lower()
        language = _EXT_TO_LANGUAGE.get(ext, "text")
        lines = text.splitlines()
        numbered_lines = "\n".join(f"L{idx}: {line}" for idx, line in enumerate(lines, start=1))

        metadata: dict[str, Any] = {
            "filename": clean_name,
            "language": language,
            "line_count": len(lines),
        }

        if language == "markdown":
            headings = self._extract_markdown_headings(lines)
            metadata["headings"] = headings
            sections: list[str] = [f"# File: {clean_name}"]
            if headings:
                outline = "\n".join(
                    f"- L{h['line']}: {'#' * h['level']} {h['title']}" for h in headings
                )
                sections.append(f"## Outline\n{outline}")
            sections.append(f"## Content\n{numbered_lines}")
            rendered = "\n\n".join(sections)
            summary_src = headings[0]["title"] if headings else text
        elif language == "python":
            symbols, ast_fallback = self._extract_python_symbols(text, lines, clean_name)
            metadata["symbols"] = symbols
            if ast_fallback:
                metadata["ast_fallback"] = True
            rendered = self._render_code_document(clean_name, symbols, numbered_lines)
            summary_src = (
                f"{clean_name}: {', '.join(s['name'] for s in symbols[:4])}"
                if symbols
                else clean_name
            )
        elif language in _LANG_SYMBOL_PATTERNS:
            symbols = self._extract_regex_symbols(lines, language)
            metadata["symbols"] = symbols
            rendered = self._render_code_document(clean_name, symbols, numbered_lines)
            summary_src = (
                f"{clean_name}: {', '.join(s['name'] for s in symbols[:4])}"
                if symbols
                else clean_name
            )
        elif language == "json":
            keys = self._extract_json_keys(text)
            metadata["top_level_keys"] = keys
            sections = [f"# File: {clean_name}"]
            if keys:
                sections.append("## Keys\n" + "\n".join(f"- {k}" for k in keys))
            sections.append(f"## Content\n{numbered_lines}")
            rendered = "\n\n".join(sections)
            summary_src = f"{clean_name}: {', '.join(keys[:5])}" if keys else clean_name
        elif language == "yaml":
            yaml_keys = self._extract_yaml_keys(lines)
            metadata["top_level_keys"] = [k["key"] for k in yaml_keys]
            sections = [f"# File: {clean_name}"]
            if yaml_keys:
                sections.append(
                    "## Keys\n" + "\n".join(f"- L{k['line']}: {k['key']}" for k in yaml_keys)
                )
            sections.append(f"## Content\n{numbered_lines}")
            rendered = "\n\n".join(sections)
            summary_src = (
                f"{clean_name}: {', '.join(k['key'] for k in yaml_keys[:5])}"
                if yaml_keys
                else clean_name
            )
        else:
            rendered = f"# File: {clean_name}\n\n## Content\n{numbered_lines}"
            summary_src = text or clean_name

        return ParsedAttachmentResult(
            text=rendered,
            summary_l0=_build_summary_l0(summary_src, fallback=clean_name),
            parser_provider="markdown_code",
            media_type=media_type,
            modality=AttachmentModality.DOCUMENT,
            usage_operation=None,
            prompt_tokens=0,
            completion_tokens=0,
            model_name="",
            metadata=metadata,
        )

    @staticmethod
    def _extract_markdown_headings(lines: list[str]) -> list[dict[str, Any]]:
        headings: list[dict[str, Any]] = []
        in_fence = False
        fence_char = ""
        for idx, line in enumerate(lines, start=1):
            fence_match = _FENCE_RE.match(line)
            if fence_match:
                marker = fence_match.group(1)
                if not in_fence:
                    in_fence = True
                    fence_char = marker[0]
                elif marker[0] == fence_char:
                    in_fence = False
                    fence_char = ""
                continue
            if in_fence:
                continue
            m = _MD_HEADING_RE.match(line)
            if m:
                headings.append(
                    {"line": idx, "level": len(m.group(1)), "title": m.group(2).strip()}
                )
        return headings

    def _extract_python_symbols(
        self, source: str, lines: list[str], filename: str
    ) -> tuple[list[dict[str, Any]], bool]:
        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError:
            return self._extract_regex_symbols(lines, "python"), True

        symbols: list[dict[str, Any]] = []

        def _visit(nodes: list[ast.stmt], prefix: str = "") -> None:
            for node in nodes:
                if isinstance(node, ast.ClassDef):
                    qual = f"{prefix}.{node.name}" if prefix else node.name
                    symbols.append(
                        {
                            "kind": "class",
                            "name": qual,
                            "line": int(node.lineno),
                            "end_line": int(getattr(node, "end_lineno", node.lineno)),
                        }
                    )
                    _visit(node.body, prefix=qual)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    qual = f"{prefix}.{node.name}" if prefix else node.name
                    symbols.append(
                        {
                            "kind": kind,
                            "name": qual,
                            "line": int(node.lineno),
                            "end_line": int(getattr(node, "end_lineno", node.lineno)),
                        }
                    )

        _visit(tree.body)
        return symbols, False

    @staticmethod
    def _extract_regex_symbols(lines: list[str], language: str) -> list[dict[str, Any]]:
        patterns = _LANG_SYMBOL_PATTERNS.get(language, [])
        symbols: list[dict[str, Any]] = []
        for idx, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "#", "--", "/*")):
                continue
            for kind, pat in patterns:
                m = pat.match(line)
                if m:
                    symbols.append({"kind": kind, "name": m.group(1), "line": idx})
                    break
        return symbols

    @staticmethod
    def _extract_json_keys(text: str) -> list[str]:
        try:
            parsed = json.loads(text)
        except ValueError:
            return []
        if isinstance(parsed, dict):
            return [str(k) for k in parsed.keys()]
        return []

    @staticmethod
    def _extract_yaml_keys(lines: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, line in enumerate(lines, start=1):
            if not line or line[0].isspace() or line.startswith("#"):
                continue
            m = _YAML_TOP_KEY_RE.match(line)
            if m:
                out.append({"line": idx, "key": m.group(1)})
        return out

    @staticmethod
    def _render_code_document(
        filename: str, symbols: list[dict[str, Any]], numbered_lines: str
    ) -> str:
        sections: list[str] = [f"# File: {filename}"]
        if symbols:
            sym_lines = "\n".join(
                f"- L{s['line']}: {s['kind']} {s['name']}" for s in symbols
            )
            sections.append(f"## Symbols\n{sym_lines}")
        sections.append(f"## Content\n{numbered_lines}")
        return "\n\n".join(sections)


class ParserRegistry:
    """Routes validated multimodal attachments to VLM, MinerU, ASR, or Markdown/Code parsers."""

    def __init__(
        self,
        *,
        cfg: Settings | None = None,
        vlm_client: VlmClient | None = None,
        mineru_client: MinerUClient | None = None,
        asr_client: AsrClient | None = None,
        markdown_code_parser: MarkdownCodeParser | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        effective_cfg = cfg if cfg is not None else Settings(_env_file=None)
        self.vlm_client = vlm_client or VlmClient(effective_cfg, transport=transport)
        self.mineru_client = mineru_client or MinerUClient(effective_cfg, transport=transport)
        self.asr_client = asr_client or AsrClient(effective_cfg, transport=transport)
        self.markdown_code_parser = markdown_code_parser or MarkdownCodeParser()

    async def parse(
        self,
        filename: str,
        content: bytes,
        *,
        media_type: str,
        modality: AttachmentModality,
        prompt_hint: str | None = None,
    ) -> ParsedAttachmentResult:
        """Dispatch attachment bytes to the appropriate pluggable parser by modality/MIME."""
        if modality == AttachmentModality.IMAGE:
            return await self.vlm_client.parse_image(
                filename,
                content,
                media_type=media_type,
                prompt_hint=prompt_hint,
            )
        if modality == AttachmentModality.DOCUMENT:
            if _normalize_mime(media_type) == "application/pdf":
                return await self.mineru_client.parse_document(
                    filename,
                    content,
                    media_type="application/pdf",
                    prompt_hint=prompt_hint,
                )
            return self.markdown_code_parser.parse(
                filename,
                content,
                media_type=media_type,
            )
        if modality in {AttachmentModality.AUDIO, AttachmentModality.VIDEO}:
            return await self.asr_client.parse_media(
                filename,
                content,
                media_type=media_type,
                modality=modality,
                prompt_hint=prompt_hint,
            )
        raise InvalidInputError(f"Unsupported attachment modality: {modality!r}")

    async def aclose(self) -> None:
        """Close all underlying parser HTTP clients cleanly."""
        errors: list[Exception] = []
        for client in (self.vlm_client, self.mineru_client, self.asr_client):
            aclose_fn = getattr(client, "aclose", None)
            if callable(aclose_fn):
                try:
                    await aclose_fn()
                except Exception as exc:  # pragma: no cover - defensive cleanup
                    errors.append(exc)
        if errors:
            raise errors[0]
