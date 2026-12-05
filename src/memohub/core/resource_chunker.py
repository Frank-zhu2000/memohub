"""Deterministic stdlib-only Markdown/code/text resource chunker with 1-based line numbers."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


@dataclass(frozen=True, slots=True)
class ChunkSlice:
    chunk_index: int
    heading_breadcrumb: str
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True, slots=True)
class ChunkedResourceResult:
    title: str
    summary_l0: str
    outline_l1: str
    line_count: int
    char_count: int
    chunks: list[ChunkSlice]


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.lstrip(" ")
    leading_spaces = len(line) - len(stripped)
    if leading_spaces > 3:
        return False
    if not stripped.startswith(fence_char * fence_len):
        return False
    rest = stripped.lstrip(fence_char)
    return rest.strip() == ""


def _split_section_lines(
    lines: list[str],
    start_line: int,
    breadcrumb: str,
    max_chunk_chars: int,
) -> list[tuple[int, int, str, str]]:
    """Split a contiguous line block into chunks <= max_chunk_chars with exact 1-based lines."""
    if not lines:
        return []
    full_text = "\n".join(lines)
    if len(full_text) <= max_chunk_chars or len(lines) == 1:
        return [(start_line, start_line + len(lines) - 1, breadcrumb, full_text)]

    results: list[tuple[int, int, str, str]] = []
    buf: list[str] = []
    buf_start = start_line
    buf_chars = 0

    for offset, line in enumerate(lines):
        line_no = start_line + offset
        added = len(line) + (1 if buf else 0)
        if buf and buf_chars + added > max_chunk_chars:
            results.append((buf_start, line_no - 1, breadcrumb, "\n".join(buf)))
            buf = [line]
            buf_start = line_no
            buf_chars = len(line)
        else:
            buf.append(line)
            buf_chars += added

    if buf:
        results.append((buf_start, start_line + len(lines) - 1, breadcrumb, "\n".join(buf)))
    return results


def _build_summary_l0(title: str, lines: list[str]) -> str:
    body_excerpt = ""
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _ATX_HEADING_RE.match(stripped) or _FENCE_OPEN_RE.match(stripped):
            continue
        body_excerpt = stripped
        break
    if body_excerpt and body_excerpt != title:
        combined = f"{title}: {body_excerpt}"
    else:
        combined = title or body_excerpt or "Empty resource"
    combined = re.sub(r"\s+", " ", combined).strip()
    if len(combined) > 120:
        return combined[:117].rstrip() + "..."
    return combined


def chunk_markdown_resource(
    text: str,
    *,
    title: str | None = None,
    max_chunk_chars: int = 1600,
) -> ChunkedResourceResult:
    """Split Markdown/text deterministically by headings & fences with exact 1-based line ranges."""
    effective_max = max(128, int(max_chunk_chars))
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    line_count = max(1, len(lines))
    char_count = len(normalized)

    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[int, str, list[str]]] = []
    outline_entries: list[tuple[int, str, int, int]] = []  # (level, heading, start, end)

    cur_lines: list[str] = []
    cur_start = 1
    cur_breadcrumb = ""
    cur_outline_idx: int | None = None

    in_fence = False
    fence_char = ""
    fence_len = 0
    first_heading_title = ""

    for idx, line in enumerate(lines, start=1):
        if in_fence:
            cur_lines.append(line)
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue

        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            token = open_match.group(1)
            in_fence = True
            fence_char = token[0]
            fence_len = len(token)
            cur_lines.append(line)
            continue

        heading_match = _ATX_HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip()
            if not first_heading_title:
                first_heading_title = heading_text

            if cur_lines:
                sections.append((cur_start, cur_breadcrumb, cur_lines))
                if cur_outline_idx is not None:
                    lv, htxt, st, _ = outline_entries[cur_outline_idx]
                    outline_entries[cur_outline_idx] = (lv, htxt, st, idx - 1)

            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_label = f"{'#' * level} {heading_text}"
            heading_stack.append((level, heading_label))
            cur_breadcrumb = " > ".join(label for _, label in heading_stack)
            cur_start = idx
            cur_lines = [line]
            cur_outline_idx = len(outline_entries)
            outline_entries.append((level, heading_label, idx, idx))
        else:
            cur_lines.append(line)

    if cur_lines:
        sections.append((cur_start, cur_breadcrumb, cur_lines))
        if cur_outline_idx is not None:
            lv, htxt, st, _ = outline_entries[cur_outline_idx]
            outline_entries[cur_outline_idx] = (lv, htxt, st, line_count)

    raw_chunks: list[tuple[int, int, str, str]] = []
    for sec_start, breadcrumb, sec_lines in sections:
        if not any(ln.strip() for ln in sec_lines) and len(sections) > 1:
            continue
        raw_chunks.extend(
            _split_section_lines(sec_lines, sec_start, breadcrumb, effective_max)
        )

    if not raw_chunks:
        raw_chunks = [(1, line_count, "", normalized)]

    chunks = [
        ChunkSlice(
            chunk_index=i,
            heading_breadcrumb=bc,
            start_line=st,
            end_line=en,
            text=txt,
        )
        for i, (st, en, bc, txt) in enumerate(raw_chunks)
    ]

    resolved_title = (title or "").strip() or first_heading_title
    if not resolved_title:
        for ln in lines:
            s = ln.strip()
            if s:
                resolved_title = s[:80]
                break
    if not resolved_title:
        resolved_title = "Untitled Resource"

    summary_l0 = _build_summary_l0(resolved_title, lines)
    if outline_entries:
        outline_lines = [
            f"{'  ' * (lv - 1)}- {hlabel} (L{st}-L{en})"
            for lv, hlabel, st, en in outline_entries
        ]
        outline_l1 = "\n".join(outline_lines)
    else:
        outline_l1 = f"- {resolved_title} (L1-L{line_count}, {len(chunks)} chunks)"

    return ChunkedResourceResult(
        title=resolved_title,
        summary_l0=summary_l0,
        outline_l1=outline_l1,
        line_count=line_count,
        char_count=char_count,
        chunks=chunks,
    )
