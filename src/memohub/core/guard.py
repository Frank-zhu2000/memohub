"""Write Guard: secret & Chinese PII redaction (inspired by Hindsight Memory Defense)."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class GuardResult:
    sanitized_text: str
    redacted: bool
    matched_rules: list[str]


_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("cn_mobile", re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)"), r"\1****\2"),
    (
        "cn_id_card",
        re.compile(r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))\d{3}[\dXx](?!\d)"),
        r"[REDACTED_CN_ID]",
    ),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    ("cn_bank_card", re.compile(r"(?<!\d)(?:62\d{14,17})(?!\d)"), "[REDACTED_BANK_CARD]"),
]


class WriteGuard:
    """Synchronous pre-L0 guard: redact secrets/PII before any content hits storage."""

    def inspect_and_redact(self, text: str) -> GuardResult:
        sanitized = text
        matched: list[str] = []
        for rule_name, pattern, repl in _RULES:
            new_text, count = pattern.subn(repl, sanitized)
            if count > 0:
                matched.append(rule_name)
                sanitized = new_text
        return GuardResult(
            sanitized_text=sanitized,
            redacted=bool(matched),
            matched_rules=matched,
        )
