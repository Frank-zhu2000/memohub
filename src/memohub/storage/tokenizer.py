"""Shared Python jieba tokenizer for dual-mode SQLite FTS5 & PostgreSQL simple GIN parity."""

from __future__ import annotations

import logging
import re
import warnings

# Upstream jieba==0.42.1 contains legacy unescaped regex strings that emit
# SyntaxWarning on Python 3.12+ during fresh bytecode compilation.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message=r"invalid escape sequence", category=SyntaxWarning)
    import jieba
    import jieba.finalseg  # noqa: F401 — pre-compile lazy HMM submodule cleanly

jieba.setLogLevel(logging.WARNING)

_TOKEN_CLEAN_RE = re.compile(r"[\u4e00-\u9fff0-9a-zA-Z_]+")


def tokenize_for_fts(text: str) -> str:
    """Segment Chinese+English text into lowercase space-separated safe FTS tokens."""
    if not text or not text.strip():
        return ""
    tokens: list[str] = []
    for raw in jieba.cut_for_search(text):
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        for piece in _TOKEN_CLEAN_RE.findall(cleaned):
            if piece:
                tokens.append(piece)
    return " ".join(tokens)


def build_fts5_query(query: str) -> str:
    """Build a safe SQLite FTS5 OR query from jieba tokens (immune to FTS5 syntax chars)."""
    toks = list(dict.fromkeys(tokenize_for_fts(query).split()))
    if not toks:
        return ""
    return " OR ".join(f'"{t}"' for t in toks[:32])


def build_pg_tsquery(query: str) -> str:
    """Build a safe PostgreSQL to_tsquery('simple', ...) OR query from jieba tokens."""
    toks = [
        t
        for t in dict.fromkeys(tokenize_for_fts(query).split())
        if _TOKEN_CLEAN_RE.fullmatch(t) and t.strip("_")
    ]
    if not toks:
        return ""
    return " | ".join(toks[:32])
