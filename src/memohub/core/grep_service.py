"""ACL-backed exact/regex grep engine with static ReDoS guard and time-bounded scanning."""

from __future__ import annotations

import re
import time

from memohub.exceptions import InvalidInputError
from memohub.models import GrepCandidate, GrepMatch, GrepRequest, GrepResponse

MAX_GREP_PATTERN_LEN = 256
DEFAULT_GREP_TIMEOUT_MS = 500
_SNIPPET_MAX_CHARS = 240
_UNBOUNDED_WILDCARD_RE = re.compile(r"(?<!\\)\.(?:\*|\+|\{\d*,\})")
_BACKREF_RE = re.compile(r"(?<!\\)\\[1-9]")


def _is_quantifier_at(pattern: str, idx: int) -> tuple[bool, bool, int]:
    """Return (is_quantifier, is_unbounded, next_idx) starting at pattern[idx]."""
    n = len(pattern)
    if idx >= n:
        return False, False, idx
    ch = pattern[idx]
    if ch in ("*", "+"):
        nxt = idx + 1
        if nxt < n and pattern[nxt] == "?":
            nxt += 1
        return True, True, nxt
    if ch == "?":
        nxt = idx + 1
        if nxt < n and pattern[nxt] == "?":
            nxt += 1
        return True, False, nxt
    if ch == "{":
        close = pattern.find("}", idx + 1)
        if close != -1:
            body = pattern[idx + 1 : close]
            if re.fullmatch(r"\d+(?:,\d*)?", body):
                is_unbounded = "," in body and (body.endswith(",") or int(body.split(",")[1]) > 10)
                nxt = close + 1
                if nxt < n and pattern[nxt] == "?":
                    nxt += 1
                return True, is_unbounded, nxt
    return False, False, idx


def _has_potentially_catastrophic_backtracking(pattern: str) -> bool:
    """Static structural guard rejecting classic ReDoS nested/ambiguous quantifiers."""
    if len(_UNBOUNDED_WILDCARD_RE.findall(pattern)) >= 3:
        return True

    n = len(pattern)
    i = 0
    in_char_class = False
    # Stack frames: [has_unbounded_quantifier, has_alternation, has_backref, start_idx]
    group_stack: list[list[int]] = []

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n and pattern[i + 1].isdigit() and pattern[i + 1] != "0":
                for frame in group_stack:
                    frame[2] = 1
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_stack.append([0, 0, 0, i])
            i += 1
            continue
        if ch == "|" and group_stack:
            group_stack[-1][1] = 1
            i += 1
            continue
        if ch == ")" and group_stack:
            has_inner_q, has_alt, has_backref, start_idx = group_stack.pop()
            is_q, is_unbounded, nxt = _is_quantifier_at(pattern, i + 1)
            if is_q and is_unbounded:
                if has_inner_q or has_backref:
                    return True
                if has_alt:
                    inner = pattern[start_idx + 1 : i]
                    branches = inner.split("|")
                    if len(branches) >= 2:
                        # Reject quantified alternations unless all branches are distinct 1-char
                        if any(len(b) != 1 for b in branches) or len(set(branches)) != len(
                            branches
                        ):
                            return True
            if group_stack and (has_inner_q or (is_q and is_unbounded)):
                group_stack[-1][0] = 1
            if group_stack and has_backref:
                group_stack[-1][2] = 1
            i = nxt if is_q else i + 1
            continue

        is_q, is_unbounded, nxt = _is_quantifier_at(pattern, i)
        if is_q:
            if is_unbounded and group_stack:
                group_stack[-1][0] = 1
            i = nxt
            continue
        i += 1

    if _BACKREF_RE.search(pattern) and ("*" in pattern or "+" in pattern):
        return True
    return False


def validate_grep_pattern(
    pattern: str,
    *,
    regex: bool,
    case_sensitive: bool = False,
) -> re.Pattern[str] | None:
    """Validate pattern length/syntax/ReDoS safety; return compiled regex when regex=True."""
    if not isinstance(pattern, str) or not pattern:
        raise InvalidInputError("Grep pattern must be a non-empty string")
    if "\x00" in pattern:
        raise InvalidInputError("Grep pattern must not contain NUL bytes")
    if len(pattern) > MAX_GREP_PATTERN_LEN:
        raise InvalidInputError(
            f"Grep pattern length exceeds {MAX_GREP_PATTERN_LEN} characters"
        )
    if not regex:
        return None
    if _has_potentially_catastrophic_backtracking(pattern):
        raise InvalidInputError(
            "Regex rejected by ReDoS guard (nested or ambiguous unbounded quantifiers)"
        )
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise InvalidInputError(f"Invalid regular expression: {exc}") from exc


def execute_grep(
    candidates: list[GrepCandidate],
    req: GrepRequest,
    *,
    compiled: re.Pattern[str] | None = None,
    has_more_candidates: bool = False,
    timeout_ms: int = DEFAULT_GREP_TIMEOUT_MS,
) -> GrepResponse:
    """Scan SQL-ACL-filtered candidates line-by-line with exact 1-based line numbers & time cap."""
    t0 = time.perf_counter()
    deadline = t0 + max(10, int(timeout_ms)) / 1000.0
    if req.regex and compiled is None:
        compiled = validate_grep_pattern(
            req.pattern, regex=True, case_sensitive=req.case_sensitive
        )
    elif not req.regex:
        validate_grep_pattern(req.pattern, regex=False, case_sensitive=req.case_sensitive)

    needle = req.pattern if req.case_sensitive else req.pattern.lower()
    matches: list[GrepMatch] = []
    total_matches = 0
    scanned_items = 0
    truncated = bool(has_more_candidates)

    for cand in candidates:
        if time.perf_counter() > deadline:
            truncated = True
            break
        scanned_items += 1
        lines = cand.text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for rel_idx, line in enumerate(lines):
            if (rel_idx & 255) == 255 and time.perf_counter() > deadline:
                truncated = True
                break
            if req.regex and compiled is not None:
                found = compiled.findall(line)
                hit_count = len(found)
            else:
                hay = line if req.case_sensitive else line.lower()
                hit_count = hay.count(needle) if needle else 0
            if hit_count <= 0:
                continue
            total_matches += hit_count
            if len(matches) >= req.limit:
                truncated = True
                break
            line_no = cand.start_line_offset + rel_idx
            snippet = line.strip()
            if len(snippet) > _SNIPPET_MAX_CHARS:
                snippet = snippet[: _SNIPPET_MAX_CHARS - 3].rstrip() + "..."
            matches.append(
                GrepMatch(
                    uri=cand.uri_path,
                    kind=cand.kind,
                    item_id=cand.item_id,
                    start_line=line_no,
                    end_line=line_no,
                    snippet=snippet,
                    match_count=hit_count,
                    heading_breadcrumb=cand.heading_breadcrumb,
                )
            )
        if len(matches) >= req.limit and truncated:
            break

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return GrepResponse(
        matches=matches,
        total_matches=total_matches,
        scanned_items=scanned_items,
        truncated=truncated,
        latency_ms=latency_ms,
    )
