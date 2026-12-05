"""Deterministic zero-LLM query intent classifier and ZH/EN relative time parser (< 1ms)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from memohub.models import ParsedTimeWindow, QueryIntentRoute, utc_now

_CHITCHAT_RE = re.compile(
    r"^\s*(?:"
    r"你好|您好|嗨|哈喽|早安|早上好|下午好|晚上好|谢谢|多谢|感谢|谢谢你|不客气|"
    r"好的|好哒|收到|明白|了解|嗯嗯|嗯|行|再见|拜拜|"
    r"hi|hello|hey|good morning|good afternoon|good evening|"
    r"thanks|thank you|thx|ok|okay|got it|sure|bye|goodbye"
    r")[\s!！?？.。,~～]*\Z",
    flags=re.IGNORECASE,
)

_EXACT_SLOT_CUE_RE = re.compile(
    r"(?:slot:|槽位|当前地址|收货地址|尺码|当前状态|版本号|联系方式|手机号|邮箱)",
    flags=re.IGNORECASE,
)

_RECENT_DAYS_ZH_RE = re.compile(r"(?:最近|近|过去)\s*(\d{1,3})\s*天")
_RECENT_DAYS_EN_RE = re.compile(r"\b(?:last|past)\s+(\d{1,3})\s+days?\b", flags=re.IGNORECASE)
_YEAR_MONTH_ZH_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")
_MONTH_YEAR_EN_RE = re.compile(
    r"\b(?:in\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)

_EN_MONTH_MAP = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utc_now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _start_of_day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = (year * 12 + (month - 1)) + delta
    return divmod(idx, 12)[0], (idx % 12) + 1


def parse_relative_time_window(
    query: str, *, now: datetime | None = None
) -> ParsedTimeWindow | None:
    """Deterministically parse Chinese and English relative/absolute time cues into UTC windows."""
    if not query or not query.strip():
        return None
    now_utc = _as_utc(now)
    today_start = _start_of_day(now_utc)
    q = query.strip()
    q_lower = q.lower()

    m_ym = _YEAR_MONTH_ZH_RE.search(q)
    if m_ym:
        year = int(m_ym.group(1))
        month = int(m_ym.group(2))
        if 1 <= month <= 12:
            ny, nm = _add_months(year, month, 1)
            return ParsedTimeWindow(
                start=datetime(year, month, 1, tzinfo=UTC),
                end=datetime(ny, nm, 1, tzinfo=UTC),
                label=f"{year:04d}-{month:02d}",
                matched_phrase=m_ym.group(0),
            )

    m_en_my = _MONTH_YEAR_EN_RE.search(q)
    if m_en_my:
        month = _EN_MONTH_MAP[m_en_my.group(1)[:3].lower()]
        year = int(m_en_my.group(2))
        ny, nm = _add_months(year, month, 1)
        return ParsedTimeWindow(
            start=datetime(year, month, 1, tzinfo=UTC),
            end=datetime(ny, nm, 1, tzinfo=UTC),
            label=f"{year:04d}-{month:02d}",
            matched_phrase=m_en_my.group(0),
        )

    for rx in (_RECENT_DAYS_ZH_RE, _RECENT_DAYS_EN_RE):
        m_days = rx.search(q)
        if m_days:
            days = max(1, min(365, int(m_days.group(1))))
            return ParsedTimeWindow(
                start=now_utc - timedelta(days=days),
                end=now_utc,
                label=f"last_{days}_days",
                matched_phrase=m_days.group(0),
            )

    if "前天" in q:
        return ParsedTimeWindow(
            start=today_start - timedelta(days=2),
            end=today_start - timedelta(days=1),
            label="day_before_yesterday",
            matched_phrase="前天",
        )
    if "昨天" in q or "昨日" in q or re.search(r"\byesterday\b", q_lower):
        phrase = "昨天" if "昨天" in q else ("昨日" if "昨日" in q else "yesterday")
        return ParsedTimeWindow(
            start=today_start - timedelta(days=1),
            end=today_start,
            label="yesterday",
            matched_phrase=phrase,
        )
    if "今天" in q or "今日" in q or re.search(r"\btoday\b", q_lower):
        phrase = "今天" if "今天" in q else ("今日" if "今日" in q else "today")
        return ParsedTimeWindow(
            start=today_start,
            end=today_start + timedelta(days=1),
            label="today",
            matched_phrase=phrase,
        )
    if (
        "上周" in q
        or "上一周" in q
        or "上星期" in q
        or re.search(r"\blast\s+week\b", q_lower)
    ):
        this_monday = today_start - timedelta(days=today_start.weekday())
        prev_monday = this_monday - timedelta(days=7)
        phrase = next(
            (p for p in ("上一周", "上星期", "上周") if p in q),
            "last week",
        )
        return ParsedTimeWindow(
            start=prev_monday,
            end=this_monday,
            label="last_week",
            matched_phrase=phrase,
        )
    if "本周" in q or "这周" in q or re.search(r"\bthis\s+week\b", q_lower):
        this_monday = today_start - timedelta(days=today_start.weekday())
        phrase = "本周" if "本周" in q else ("这周" if "这周" in q else "this week")
        return ParsedTimeWindow(
            start=this_monday,
            end=now_utc,
            label="this_week",
            matched_phrase=phrase,
        )
    if "上个月" in q or "上月" in q or re.search(r"\blast\s+month\b", q_lower):
        cur_month_start = datetime(now_utc.year, now_utc.month, 1, tzinfo=UTC)
        py, pm = _add_months(now_utc.year, now_utc.month, -1)
        phrase = "上个月" if "上个月" in q else ("上月" if "上月" in q else "last month")
        return ParsedTimeWindow(
            start=datetime(py, pm, 1, tzinfo=UTC),
            end=cur_month_start,
            label="last_month",
            matched_phrase=phrase,
        )
    if "本月" in q or "这个月" in q or re.search(r"\bthis\s+month\b", q_lower):
        cur_month_start = datetime(now_utc.year, now_utc.month, 1, tzinfo=UTC)
        phrase = "这个月" if "这个月" in q else ("本月" if "本月" in q else "this month")
        return ParsedTimeWindow(
            start=cur_month_start,
            end=now_utc,
            label="this_month",
            matched_phrase=phrase,
        )
    if "去年" in q or re.search(r"\blast\s+year\b", q_lower):
        phrase = "去年" if "去年" in q else "last year"
        return ParsedTimeWindow(
            start=datetime(now_utc.year - 1, 1, 1, tzinfo=UTC),
            end=datetime(now_utc.year, 1, 1, tzinfo=UTC),
            label="last_year",
            matched_phrase=phrase,
        )
    if "今年" in q or re.search(r"\bthis\s+year\b", q_lower):
        phrase = "今年" if "今年" in q else "this year"
        return ParsedTimeWindow(
            start=datetime(now_utc.year, 1, 1, tzinfo=UTC),
            end=now_utc,
            label="this_year",
            matched_phrase=phrase,
        )
    return None


def route_query(
    query: str,
    *,
    search_mode: Literal["memories", "resources", "hybrid"] = "memories",
    explicit_as_of: datetime | None = None,
    enable_short_circuit: bool = False,
    now: datetime | None = None,
) -> tuple[QueryIntentRoute, ParsedTimeWindow | None]:
    """Classify recall intent and parse relative time windows deterministically (zero LLM)."""
    parsed_window = parse_relative_time_window(query, now=now)
    explicit_override = explicit_as_of is not None
    window_applied = parsed_window is not None and not explicit_override

    if _CHITCHAT_RE.match(query or ""):
        return (
            QueryIntentRoute(
                intent="chitchat",
                short_circuited=bool(enable_short_circuit),
                time_window_applied=False,
                explicit_as_of_override=explicit_override,
                reason="deterministic_chitchat_match",
            ),
            parsed_window,
        )

    intent: Literal["chitchat", "exact_slot", "resource_lookup", "memory_lookup", "hybrid"]
    reason = "default_memory_lookup"
    if search_mode == "resources":
        intent = "resource_lookup"
        reason = "search_mode_resources"
    elif search_mode == "hybrid":
        intent = "hybrid"
        reason = "search_mode_hybrid"
    elif _EXACT_SLOT_CUE_RE.search(query or ""):
        intent = "exact_slot"
        reason = "slot_keyword_cue"
    else:
        intent = "memory_lookup"

    if window_applied and parsed_window is not None:
        reason = f"{reason}+time_window:{parsed_window.label}"
    elif explicit_override and parsed_window is not None:
        reason = f"{reason}+explicit_as_of_override"

    return (
        QueryIntentRoute(
            intent=intent,
            short_circuited=False,
            time_window_applied=window_applied,
            explicit_as_of_override=explicit_override,
            reason=reason,
        ),
        parsed_window,
    )
