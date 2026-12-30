"""Shared Codex CLI runner, rate-limit parser, state I/O, and cron helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone, tzinfo
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_TZ = "America/Los_Angeles"
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_PROMPT = "hello"
DEFAULT_EFFORT = "low"
DEFAULT_WORKDIR = "/tmp"
DEFAULT_SANDBOX = "read-only"
DEFAULT_APPROVAL_POLICY = "never"
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_BUFFER_SECONDS = 3
DEFAULT_POST_RESET_DELAY_SECONDS = 60
DEFAULT_PRE_SLEEP_SECONDS = 58
DEFAULT_INLINE_BUDGET_SECONDS = 75
DEFAULT_MAX_RATE_LIMIT_ATTEMPTS = 500
DEFAULT_MAX_TRANSIENT_ERRORS = 20
DEFAULT_MAX_AUTH_ERRORS = 3

BOUNDARY_BACKOFF_SECONDS = (10, 20, 30, 60)
GENERIC_RATE_LIMIT_BACKOFF_SECONDS = (60, 120, 300, 600)
TRANSIENT_BACKOFF_SECONDS = (15, 30, 60, 120, 300)
AUTH_BACKOFF_SECONDS = (30, 60, 120)

# Boundary window: if a parsed reset timestamp is 0..60 min in the past, assume we are
# right at the reset boundary (clock skew / rounded display time) rather than +24h away.
PAST_BOUNDARY_TOLERANCE_SECONDS = 3600
FALLBACK_FOLD_BOUNDARY_SECONDS = 120

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

WEEKDAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

_MONTH_WORD_PATTERN = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
_WEEKDAY_WORD_PATTERN = "|".join(sorted(WEEKDAY_MAP.keys(), key=len, reverse=True))

TZ_ABBREV_MAP = {
    "UTC": "UTC",
    "GMT": "UTC",
    "Z": "UTC",
    "PST": "Etc/GMT+8",
    "PDT": "Etc/GMT+7",
    "PT": "America/Los_Angeles",
    "MST": "Etc/GMT+7",
    "MDT": "Etc/GMT+6",
    "MT": "America/Denver",
    "CST": "Etc/GMT+6",
    "CDT": "Etc/GMT+5",
    "CT": "America/Chicago",
    "EST": "Etc/GMT+5",
    "EDT": "Etc/GMT+4",
    "ET": "America/New_York",
}

RATE_LIMIT_PATTERNS = (
    re.compile(r"hit your (?:[\w-]+\s+)?limit", re.IGNORECASE),
    re.compile(r"(?:usage|session|weekly|5-hour)\s+limit\s+reached", re.IGNORECASE),
    re.compile(r"\bout of (?:\w+\s+)?usage\b", re.IGNORECASE),
    re.compile(r"usage limit", re.IGNORECASE),
    re.compile(r"rate limit", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"\btry\s+again\s+in\s+\d", re.IGNORECASE),
    re.compile(
        rf"\btry\s+again\s+(?:at|on)\s+(?:(?:this|next)\s+)?"
        rf"(?:(?:{_MONTH_WORD_PATTERN})\.?\s+\d{{1,2}}\b"
        rf"|(?:{_WEEKDAY_WORD_PATTERN})\b"
        rf"|\d{{1,4}}[-/]\d{{1,2}}"
        rf"|\d{{1,2}}:\d{{2}}"
        rf"|\d{{1,2}}\s*(?:a\.?m\.?|p\.?m\.?)(?![A-Za-z0-9_]))",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bresets?\s+(?:in\s+\d+"
        rf"|(?:(?:at|on)\s+)?\d{{1,4}}[-/]\d{{1,2}}"
        rf"|(?:(?:at|on)\s+)?(?:{_MONTH_WORD_PATTERN})\.?\s+\d{{1,2}}\b"
        rf"|(?:at|on)\s+(?:(?:this|next)\s+)?(?:{_WEEKDAY_WORD_PATTERN})\b"
        rf"|(?:(?:this|next)\s+)?(?:{_WEEKDAY_WORD_PATTERN})\.?(?:,|\s+(?:at\s+)?\d{{1,2}}))",
        re.IGNORECASE,
    ),
    re.compile(r"\bresets?(?:\s+(?:at|on))?\s+\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(r"\bresets?(?:\s+(?:at|on))?\s+\d{1,2}:\d{2}\b", re.IGNORECASE),
)

AUTH_ERROR_PATTERNS = (
    re.compile(r"not logged in", re.IGNORECASE),
    re.compile(r"please run\s+(?:`?(?:codex|claude)\s+(?:auth\s+)?login`?|/login)", re.IGNORECASE),
    re.compile(r"failed to refresh token", re.IGNORECASE),
    re.compile(r"authentication_error", re.IGNORECASE),
    re.compile(r"invalid\s+(?:api[_ ]?key|oauth|token)", re.IGNORECASE),
    re.compile(r"unauthorized", re.IGNORECASE),
)

TRANSIENT_ERROR_PATTERNS = (
    re.compile(r"\b(?:500|502|503|504|529)\b"),
    re.compile(r"overloaded", re.IGNORECASE),
    re.compile(r"timed?\s*out|etimedout|econnreset|econnrefused|enotfound", re.IGNORECASE),
    re.compile(r"stream disconnected|error while reading the server response", re.IGNORECASE),
    re.compile(r"network|connection|fetch failed|temporarily unavailable", re.IGNORECASE),
)

BENIGN_STDERR_PATTERNS = (
    re.compile(r"^Reading additional input from stdin\.\.\.$", re.IGNORECASE),
    re.compile(r"^Reading prompt from stdin\.\.\.$", re.IGNORECASE),
    re.compile(r"^warning:\s+Codex's Linux sandbox uses bubblewrap", re.IGNORECASE),
)

SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bJan)(?<!\bFeb)(?<!\bMar)(?<!\bApr)(?<!\bJun)(?<!\bJul)(?<!\bAug)"
    r"(?<!\bSep)(?<!\bOct)(?<!\bNov)(?<!\bDec)(?<!\bSept)"
    r"(?<!\bMon)(?<!\bTue)(?<!\bWed)(?<!\bThu)(?<!\bFri)(?<!\bSat)(?<!\bSun)"
    r"(?<!\bTues)(?<!\bThur)(?<!\bThurs)"
    rf"(?:(?<!a\.m)(?<!p\.m)|(?!(?:\.\s+(?:(?:on|at|UTC|GMT|PST|PDT|PT|MST|MDT|MT|CST|CDT|CT|EST|EDT|ET)\b|(?:{_MONTH_WORD_PATTERN})\b(?=\.?\s+\d)|(?:{_WEEKDAY_WORD_PATTERN})\b(?=[.,]|\s+(?:this|next|\d|{_MONTH_WORD_PATTERN})))|\.\s*\()))\.\s+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedReset:
    dt_utc: datetime
    tz_name: str
    has_explicit_date: bool
    is_relative: bool
    source_snippet: str


@dataclass(frozen=True)
class CodexOutcome:
    kind: str  # "succeeded", "rate_limited", "transient_error", "auth_error", "fatal_error"
    message: str
    api_error_status: int | None = None
    usage: dict | None = None
    raw_output: str = ""


def detect_host_tz_name() -> str:
    """Best-effort detection of the host machine's IANA timezone name."""
    env_tz = os.environ.get("TZ", "").strip()
    if env_tz:
        try:
            ZoneInfo(env_tz)
            return env_tz
        except ZoneInfoNotFoundError:
            pass

    etc_tz = Path("/etc/timezone")
    if etc_tz.is_file():
        candidate = etc_tz.read_text(encoding="utf-8", errors="replace").strip()
        if candidate:
            try:
                ZoneInfo(candidate)
                return candidate
            except ZoneInfoNotFoundError:
                pass

    localtime = Path("/etc/localtime")
    if localtime.exists():
        resolved = os.path.realpath(localtime)
        if "/zoneinfo/" in resolved:
            candidate = resolved.split("/zoneinfo/", 1)[1].lstrip("/")
            if candidate:
                try:
                    ZoneInfo(candidate)
                    return candidate
                except ZoneInfoNotFoundError:
                    pass

    if shutil.which("timedatectl"):
        try:
            res = subprocess.run(
                ["timedatectl", "show", "-p", "Timezone", "--value"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            candidate = res.stdout.strip()
            if res.returncode == 0 and candidate:
                ZoneInfo(candidate)
                return candidate
        except (OSError, subprocess.SubprocessError, ZoneInfoNotFoundError):
            pass

    return "UTC"


def try_resolve_tz(name: str | None) -> tzinfo | None:
    if not name:
        return None
    cleaned = name.strip()
    offset_match = re.fullmatch(
        r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?",
        cleaned,
        re.IGNORECASE,
    )
    if offset_match:
        sign = 1 if offset_match.group(1) == "+" else -1
        hours = int(offset_match.group(2))
        mins = int(offset_match.group(3) or 0)
        if 0 <= hours <= 23 and 0 <= mins <= 59:
            return timezone(sign * timedelta(hours=hours, minutes=mins))
    mapped = TZ_ABBREV_MAP.get(cleaned.upper(), cleaned)
    try:
        return ZoneInfo(mapped)
    except ZoneInfoNotFoundError:
        pass
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError:
        return None


def resolve_tz(name: str | None, fallback: str = DEFAULT_TZ) -> tzinfo:
    resolved = try_resolve_tz(name)
    if resolved is not None:
        return resolved
    return ZoneInfo(fallback)


def _parse_iso_datetime(raw: str) -> datetime:
    """Parse ISO-8601 timestamps across Python 3.9+ (handles 'z'/'Z', lowercase 't', and [+-]HHMM)."""
    norm = re.sub(r"^(\d{4}-\d{2}-\d{2})[tT](\d{2}:\d{2})", r"\1T\2", raw.strip())
    norm = re.sub(r"[zZ]$", "+00:00", norm)
    norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", norm)
    return datetime.fromisoformat(norm)


def _resolve_local_utc(
    local_date,
    parsed_time: dt_time,
    tz: tzinfo,
    now_utc: datetime,
    prefer_future: bool = False,
) -> datetime:
    """Convert (local_date, parsed_time) in tz to UTC, honoring PEP 495 DST folds and spring-forward gaps."""
    base = datetime.combine(local_date, parsed_time, tzinfo=tz)
    u0 = base.replace(fold=0).astimezone(timezone.utc)
    u1 = base.replace(fold=1).astimezone(timezone.utc)
    # Normal times have u0 == u1; spring-forward DST gaps in zoneinfo have u0 > u1 and keep PEP 495 fold=0.
    if u0 >= u1:
        return u0
    if prefer_future:
        return u0 if u0 > now_utc else u1
    now_local = now_utc.astimezone(tz)
    if now_local.date() == local_date and now_local.fold == 1:
        return u1
    if u1 <= now_utc:
        return u1
    if (u0 - now_utc).total_seconds() < -FALLBACK_FOLD_BOUNDARY_SECONDS:
        return u1
    return u0


def parse_schedule_time(at_str: str, tz_name: str, now_utc: datetime | None = None) -> datetime:
    """Parse an explicit schedule timestamp like '2026-11-15T18:37' or '18:37' in tz_name."""
    tz = resolve_tz(tz_name)
    now_utc_val = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_local = now_utc_val.astimezone(tz)
    raw = at_str.strip()

    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(raw, fmt)
            return _resolve_local_utc(naive.date(), naive.time(), tz, now_utc_val, prefer_future=True)
        except ValueError:
            pass

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed_t = datetime.strptime(raw, fmt).time()
            candidate_utc = _resolve_local_utc(now_local.date(), parsed_t, tz, now_utc_val, prefer_future=True)
            if candidate_utc <= now_utc_val:
                candidate_utc = _resolve_local_utc(
                    now_local.date() + timedelta(days=1),
                    parsed_t,
                    tz,
                    now_utc_val,
                    prefer_future=True,
                )
            return candidate_utc
        except ValueError:
            pass

    try:
        iso_dt = _parse_iso_datetime(raw)
        if iso_dt.tzinfo is None:
            return _resolve_local_utc(iso_dt.date(), iso_dt.time(), tz, now_utc_val, prefer_future=True)
        return iso_dt.astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Unsupported schedule timestamp format: {at_str!r}") from exc


def _parse_time_parts(hour_str: str, min_str: str | None, sec_str: str | None, ampm: str | None) -> dt_time | None:
    hour = int(hour_str)
    minute = int(min_str) if min_str is not None else 0
    second = int(sec_str) if sec_str is not None else 0
    if not (0 <= minute <= 59 and 0 <= second <= 59):
        return None
    if ampm:
        if not (1 <= hour <= 12):
            return None
        marker = ampm.replace(".", "").lower()
        if marker == "am":
            hour = 0 if hour == 12 else hour
        elif marker == "pm":
            hour = 12 if hour == 12 else hour + 12
        else:
            return None
    else:
        if min_str is None:
            return None
        if not (0 <= hour <= 23):
            return None
    return dt_time(hour=hour, minute=minute, second=second)


def _build_date_time(
    year: int | None,
    month: int,
    day: int,
    parsed_time: dt_time,
    tz: tzinfo,
    now_local: datetime,
    now_utc: datetime | None = None,
) -> datetime:
    now_utc_val = now_utc or now_local.astimezone(timezone.utc)
    if year is not None:
        target_date = datetime(year, month, day).date()
        return _resolve_local_utc(target_date, parsed_time, tz, now_utc_val)
    target_date = datetime(now_local.year, month, day).date()
    dt_utc = _resolve_local_utc(target_date, parsed_time, tz, now_utc_val)
    if (dt_utc - now_utc_val).total_seconds() < -30 * 86400:
        target_date = datetime(now_local.year + 1, month, day).date()
        dt_utc = _resolve_local_utc(target_date, parsed_time, tz, now_utc_val)
    return dt_utc


def _parse_absolute_clause(
    clause: str,
    now_utc: datetime,
    default_tz: str,
) -> ParsedReset | None:
    # Fast path for ISO-8601 timestamps with explicit offset or Z (e.g. 2026-12-14T18:37:00Z).
    iso_ts_match = re.search(
        r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))\b",
        clause,
        re.IGNORECASE,
    )
    if iso_ts_match:
        raw_iso = iso_ts_match.group(1)
        try:
            iso_dt = _parse_iso_datetime(raw_iso)
            dt_utc = iso_dt.astimezone(timezone.utc)
            tz_label = "UTC" if raw_iso.upper().endswith("Z") else str(iso_dt.tzinfo)
            return ParsedReset(dt_utc, tz_label, True, False, clause)
        except ValueError:
            pass

    tz_name = default_tz
    clause_body = clause
    paren_matched = False
    for paren_tz in re.finditer(r"\(\s*([A-Za-z0-9_/+:-]+)\s*\)", clause):
        if try_resolve_tz(paren_tz.group(1)) is not None:
            tz_name = paren_tz.group(1)
            clause_body = (clause[:paren_tz.start()] + " " + clause[paren_tz.end():]).strip()
            paren_matched = True
            break
    if not paren_matched:
        # Match uppercase TZ abbreviations (or UTC/GMT with offset) so lowercase prose like "est." is not treated as EST.
        inline_tz = re.search(
            r"\b((?:[Uu][Tt][Cc]|[Gg][Mm][Tt])\s*[+-]\s*\d{1,2}(?::?\d{2})?|UTC|GMT|PST|PDT|PT|MST|MDT|MT|CST|CDT|CT|EST|EDT|ET)\b",
            clause,
        )
        if inline_tz:
            tz_name = inline_tz.group(1).upper()
            clause_body = (clause[:inline_tz.start()] + " " + clause[inline_tz.end():]).strip()

    # Normalize naive ISO-8601 date+time separator ("2026-12-20T18:37:00" -> "2026-12-20 18:37:00").
    clause_body = re.sub(r"\b(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", r"\1 \2", clause_body, flags=re.IGNORECASE)

    tz = resolve_tz(tz_name, fallback=default_tz)
    resolved_tz_name = getattr(tz, "key", tz_name)
    now_local = now_utc.astimezone(tz)

    # Search candidates in case a date token like "11" in "Nov 11" matched before the time token.
    parsed_time: dt_time | None = None
    time_span: tuple[int, int] | None = None
    for m in re.finditer(
        r"(?<!\d)(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?(?:\s*(a\.?m\.?|p\.?m\.?))?(?![A-Za-z0-9_])",
        clause_body,
        re.IGNORECASE,
    ):
        candidate_t = _parse_time_parts(m.group(1), m.group(2), m.group(3), m.group(4))
        if candidate_t is not None:
            parsed_time = candidate_t
            time_span = m.span()
            break

    if parsed_time is None or time_span is None:
        return None

    date_prefix = re.sub(
        r"(?:^[\s,.:-]+|(?:\b(?:at|on)\b|[\s,.:-])+$)",
        "",
        clause_body[:time_span[0]],
        flags=re.IGNORECASE,
    )
    date_suffix = re.sub(
        r"(?:^(?:\b(?:at|on)\b|[\s,.:-])+|[\s,.:-]+$)",
        "",
        clause_body[time_span[1]:],
        flags=re.IGNORECASE,
    )
    date_candidates = [part for part in (date_prefix, date_suffix) if part]

    for date_text in date_candidates:
        # 3a. ISO date: YYYY-MM-DD
        iso_date = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", date_text)
        if iso_date:
            try:
                y, mo, d = int(iso_date.group(1)), int(iso_date.group(2)), int(iso_date.group(3))
                target_date = datetime(y, mo, d).date()
                dt_utc = _resolve_local_utc(target_date, parsed_time, tz, now_utc)
                return ParsedReset(dt_utc, resolved_tz_name, True, False, clause)
            except ValueError:
                pass

        # 3b. Numeric slash date: M/D[/YYYY] (skip progress counters like "attempt 1/5", "retry #1/5", "1/5 quota")
        for slash_date in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", date_text):
            if re.search(
                r"\b(?:attempt|retry|step|part|quota)\s*(?:#\s*)?$",
                date_text[:slash_date.start()],
                re.IGNORECASE,
            ):
                continue
            if slash_date.group(3) is None and re.match(
                r"^\s*(?:quota|attempts?|retr(?:y|ies)|steps?|parts?|used|requests?)\b",
                date_text[slash_date.end():],
                re.IGNORECASE,
            ):
                continue
            try:
                mo, d = int(slash_date.group(1)), int(slash_date.group(2))
                y_raw = slash_date.group(3)
                year = (int(y_raw) + (2000 if len(y_raw) == 2 else 0)) if y_raw else None
                dt_utc = _build_date_time(year, mo, d, parsed_time, tz, now_local, now_utc=now_utc)
                return ParsedReset(dt_utc, resolved_tz_name, True, False, clause)
            except ValueError:
                pass

        # 3c. Named month: "Nov 15th, 2026", "Nov. 15, 2026", "Nov 12", or "12 Nov"
        month_match = re.search(
            r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\b",
            date_text,
            re.IGNORECASE,
        )
        if month_match and month_match.group(1).lower() in MONTH_MAP:
            try:
                mo = MONTH_MAP[month_match.group(1).lower()]
                d = int(month_match.group(2))
                y_raw = month_match.group(3)
                dt_utc = _build_date_time(int(y_raw) if y_raw else None, mo, d, parsed_time, tz, now_local, now_utc=now_utc)
                return ParsedReset(dt_utc, resolved_tz_name, True, False, clause)
            except ValueError:
                pass

        dmy_match = re.search(
            r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?(?:,?\s*(\d{4}))?\b",
            date_text,
            re.IGNORECASE,
        )
        if dmy_match and dmy_match.group(2).lower() in MONTH_MAP:
            try:
                mo = MONTH_MAP[dmy_match.group(2).lower()]
                d = int(dmy_match.group(1))
                y_raw = dmy_match.group(3)
                dt_utc = _build_date_time(int(y_raw) if y_raw else None, mo, d, parsed_time, tz, now_local, now_utc=now_utc)
                return ParsedReset(dt_utc, resolved_tz_name, True, False, clause)
            except ValueError:
                pass

        # 3d. Weekday prefix: "Thu", "Thursday", "next Thursday"
        for dow_match in re.finditer(r"\b([A-Za-z]{3,9})\b", date_text):
            word = dow_match.group(1).lower()
            if word in WEEKDAY_MAP:
                target_wd = WEEKDAY_MAP[word]
                days_ahead = (target_wd - now_local.weekday()) % 7
                preceding = date_text[:dow_match.start()].strip().lower()
                if days_ahead == 0 and re.search(r"\bnext$", preceding):
                    days_ahead = 7
                candidate_date = now_local.date() + timedelta(days=days_ahead)
                dt_utc = _resolve_local_utc(candidate_date, parsed_time, tz, now_utc)
                if days_ahead == 0 and (dt_utc - now_utc).total_seconds() < -PAST_BOUNDARY_TOLERANCE_SECONDS:
                    dt_utc = _resolve_local_utc(candidate_date + timedelta(days=7), parsed_time, tz, now_utc)
                return ParsedReset(dt_utc, resolved_tz_name, True, False, clause)

    # 3e. Time only: resolve against today in target TZ (UTC comparison avoids DST wall-clock bugs).
    dt_utc = _resolve_local_utc(now_local.date(), parsed_time, tz, now_utc)
    if (dt_utc - now_utc).total_seconds() < -PAST_BOUNDARY_TOLERANCE_SECONDS:
        dt_utc = _resolve_local_utc(now_local.date() + timedelta(days=1), parsed_time, tz, now_utc)

    return ParsedReset(dt_utc, resolved_tz_name, False, False, clause)


def parse_reset_time(
    text: str,
    now_utc: datetime | None = None,
    default_tz: str = DEFAULT_TZ,
) -> ParsedReset | None:
    """Extract a reset timestamp from a Codex or Claude CLI rate-limit message."""
    if not text:
        return None
    now_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # 1. Pipe-delimited epoch: "usage limit reached|<epoch>"
    pipe_match = re.search(r"usage limit reached\|(\d{10,13})\b", text, re.IGNORECASE)
    if pipe_match:
        raw_epoch = int(pipe_match.group(1))
        if raw_epoch > 10**11:
            raw_epoch //= 1000
        return ParsedReset(
            dt_utc=datetime.fromtimestamp(raw_epoch, tz=timezone.utc),
            tz_name="UTC",
            has_explicit_date=True,
            is_relative=False,
            source_snippet=pipe_match.group(0),
        )

    # 2. Relative duration: "resets in 5 minutes" / "try again in 1 hour and 30 minutes"
    rel_match = re.search(
        r"(?:resets?|try\s+again|retry(?:\s+after)?)\s+in\s+"
        r"(?:(?P<days>\d+)\s*(?:days?|d)(?:\b|(?=\d))(?:,?\s*(?:and\s+)?)?)?"
        r"(?:(?P<hours>\d+)\s*(?:hours?|hrs?|hr|h)(?:\b|(?=\d))(?:,?\s*(?:and\s+)?)?)?"
        r"(?:(?P<mins>\d+)\s*(?:minutes?|mins?|min|m)(?:\b|(?=\d))(?:,?\s*(?:and\s+)?)?)?"
        r"(?:(?P<secs>\d+)\s*(?:seconds?|secs?|sec|s)\b)?",
        text,
        re.IGNORECASE,
    )
    if rel_match and any(rel_match.group(k) for k in ("days", "hours", "mins", "secs")):
        delta = timedelta(
            days=int(rel_match.group("days") or 0),
            hours=int(rel_match.group("hours") or 0),
            minutes=int(rel_match.group("mins") or 0),
            seconds=int(rel_match.group("secs") or 0),
        )
        return ParsedReset(
            dt_utc=now_utc + delta,
            tz_name="UTC",
            has_explicit_date=True,
            is_relative=True,
            source_snippet=rel_match.group(0).strip(),
        )

    # 3. Absolute clock/date reset clauses: split lines/delimiters/sentences first so
    # an earlier non-timestamp clause like "resets on billing day." cannot shadow a later one.
    for raw_part in re.split(r"[\n|·•∙]+", text):
        for sentence in SENTENCE_SPLIT_RE.split(raw_part.strip()):
            for clause_match in re.finditer(
                r"(?:resets?(?:\s+(?:at|on))?|try\s+again\s+(?:at|on))\s+(.+)",
                sentence,
                re.IGNORECASE,
            ):
                clause = clause_match.group(1).strip().rstrip(".")
                parsed = _parse_absolute_clause(clause, now_utc=now_utc, default_tz=default_tz)
                if parsed is not None:
                    return parsed

    return None


def parse_codex_jsonl(stdout: str) -> tuple[list[str], list[str], bool, bool, int | None, dict | None]:
    """Parse Codex `exec --json` JSONL events from stdout."""
    agent_messages: list[str] = []
    error_messages: list[str] = []
    saw_error_event = False
    turn_failed = False
    turn_completed = False
    explicit_is_error = False
    api_status: int | None = None
    usage: dict | None = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        ev_type = event.get("type")
        if ev_type == "error":
            saw_error_event = True
            msg = event.get("message")
            if isinstance(msg, str) and msg.strip() and msg.strip() not in error_messages:
                error_messages.append(msg.strip())
        elif ev_type == "turn.failed":
            turn_failed = True
            err_obj = event.get("error")
            if isinstance(err_obj, dict):
                msg = err_obj.get("message")
                if isinstance(msg, str) and msg.strip() and msg.strip() not in error_messages:
                    error_messages.append(msg.strip())
                raw_status = err_obj.get("status") or err_obj.get("api_error_status")
                if isinstance(raw_status, int):
                    api_status = raw_status
        elif ev_type == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text") or item.get("message")
                if isinstance(txt, str) and txt.strip():
                    agent_messages.append(txt.strip())
        elif ev_type == "turn.completed":
            turn_completed = True
            raw_usage = event.get("usage")
            if isinstance(raw_usage, dict):
                usage = raw_usage

        if event.get("is_error"):
            explicit_is_error = True
            res = event.get("result")
            if isinstance(res, str) and res.strip() and res.strip() not in error_messages:
                error_messages.append(res.strip())
        raw_top_status = event.get("api_error_status")
        if isinstance(raw_top_status, int):
            api_status = raw_top_status

    # An intermediate {"type": "error"} (e.g. stream reconnect) followed by {"type": "turn.completed"}
    # without turn.failed or explicit_is_error is a recovered turn, not a terminal failure.
    is_error = turn_failed or explicit_is_error or (saw_error_event and not turn_completed)
    return agent_messages, error_messages, is_error, turn_completed, api_status, usage


def _strip_benign_stderr(stderr: str) -> str:
    kept: list[str] = []
    for line in stderr.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(p.search(stripped) for p in BENIGN_STDERR_PATTERNS):
            continue
        kept.append(stripped)
    return "\n".join(kept)


def classify_codex_result(returncode: int, stdout: str, stderr: str) -> CodexOutcome:
    agent_messages, error_messages, is_error, turn_completed, api_status, usage = parse_codex_jsonl(stdout)
    filtered_stderr = _strip_benign_stderr(stderr)

    error_text = "\n".join(error_messages)
    reply_text = "\n".join(agent_messages)
    result_text = error_text if is_error else (reply_text or error_text)
    combined = "\n".join(part for part in (result_text, stdout.strip(), filtered_stderr) if part)

    if returncode == 0 and turn_completed and not is_error:
        return CodexOutcome(
            kind="succeeded",
            message=reply_text or stdout.strip(),
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    if api_status == 429 or any(p.search(combined) for p in RATE_LIMIT_PATTERNS):
        return CodexOutcome(
            kind="rate_limited",
            message=error_text or result_text or filtered_stderr or combined,
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    if returncode == 0 and not is_error:
        return CodexOutcome(
            kind="succeeded",
            message=reply_text or stdout.strip(),
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    if any(p.search(combined) for p in AUTH_ERROR_PATTERNS) or api_status in (401, 403):
        return CodexOutcome(
            kind="auth_error",
            message=error_text or result_text or filtered_stderr or combined,
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    if (
        returncode == 124
        or api_status in (408, 409, 500, 502, 503, 504, 529)
        or any(p.search(combined) for p in TRANSIENT_ERROR_PATTERNS)
    ):
        return CodexOutcome(
            kind="transient_error",
            message=error_text or result_text or filtered_stderr or combined,
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    if re.search(
        r"unknown option|unexpected argument|unrecognized|invalid option|command not found|no such file|no models are available",
        combined,
        re.IGNORECASE,
    ):
        return CodexOutcome(
            kind="fatal_error",
            message=error_text or result_text or filtered_stderr or combined,
            api_error_status=api_status,
            usage=usage,
            raw_output=combined,
        )

    # Unknown non-zero exit: treat conservatively as transient so bounded retries can recover.
    return CodexOutcome(
        kind="transient_error",
        message=error_text or result_text or filtered_stderr or combined or f"codex exited with code {returncode}",
        api_error_status=api_status,
        usage=usage,
        raw_output=combined,
    )


def find_cli_bin(
    binary_name: str,
    explicit: str | None = None,
    base_dir: Path | None = None,
) -> str:
    """Resolve an executable binary via explicit path/name, PATH, or common user bin directories."""
    if explicit:
        explicit_path = Path(explicit).expanduser()
        is_path = os.sep in explicit or explicit.startswith(".") or explicit.startswith("~")
        if is_path:
            if not explicit_path.is_absolute() and base_dir is not None:
                explicit_path = (base_dir / explicit_path).resolve()
            if explicit_path.is_file() and os.access(explicit_path, os.X_OK):
                return str(explicit_path)
            raise FileNotFoundError(f"Configured {binary_name} binary not found or not executable: {explicit!r}")
        found_explicit = shutil.which(explicit)
        if found_explicit:
            return found_explicit
        raise FileNotFoundError(f"Configured {binary_name} binary not found or not executable: {explicit!r}")
    extra_dirs = [
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".npm-global" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current_path = os.environ.get("PATH", "")
    parts = [current_path] if current_path else []
    parts.extend(extra_dirs)
    search_path = os.pathsep.join(parts)
    found = shutil.which(binary_name, path=search_path)
    if not found:
        raise FileNotFoundError(f"{binary_name} binary not found in PATH or ~/.local/bin or /opt/homebrew/bin")
    return found


def find_codex_bin(explicit: str | None = None, base_dir: Path | None = None) -> str:
    return find_cli_bin("codex", explicit=explicit, base_dir=base_dir)


def _build_runtime_path(
    codex_bin: str,
    base_path: str | None = None,
    extra_dirs: tuple[str, ...] = (),
) -> str:
    dirs: list[str] = [str(Path(os.path.abspath(codex_bin)).parent)]
    dirs.extend(d for d in extra_dirs if d)
    node_bin = shutil.which("node")
    if node_bin:
        dirs.append(str(Path(os.path.abspath(node_bin)).parent))
    dirs.extend(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    if base_path:
        dirs.extend(p for p in base_path.split(os.pathsep) if p)
    seen: set[str] = set()
    deduped: list[str] = []
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            deduped.append(d)
    return os.pathsep.join(deduped)


def invoke_codex(
    codex_bin: str,
    model: str,
    prompt: str,
    effort: str,
    workdir: str,
    tz_name: str,
    timeout_seconds: int,
    sandbox: str = DEFAULT_SANDBOX,
    approval_policy: str = DEFAULT_APPROVAL_POLICY,
    skip_git_repo_check: bool = True,
    ephemeral: bool = True,
    ignore_user_config: bool = True,
    ignore_rules: bool = True,
) -> CodexOutcome:
    cmd = [
        codex_bin,
        "-a", approval_policy,
        "exec",
        "--json",
        "--model", model,
        "--sandbox", sandbox,
        "--cd", workdir,
    ]
    effort_clean = effort.strip() if effort else ""
    if effort_clean:
        cmd.extend(["--effort", effort_clean])
    if skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if ephemeral:
        cmd.append("--ephemeral")
    if ignore_user_config:
        cmd.append("--ignore-user-config")
    if ignore_rules:
        cmd.append("--ignore-rules")
    cmd.append(prompt)

    env = os.environ.copy()
    env["TZ"] = tz_name
    env["LC_ALL"] = "C.UTF-8"
    env["LANG"] = "C.UTF-8"
    env["PATH"] = _build_runtime_path(codex_bin, env.get("PATH"))

    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
        return classify_codex_result(proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
        return CodexOutcome(
            kind="transient_error",
            message=f"codex timed out after {timeout_seconds}s",
            raw_output=f"{stdout}\n{stderr}".strip(),
        )


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def log_line(
    log_path: Path,
    message: str,
    tz_name: str = DEFAULT_TZ,
    echo_stdout: bool = True,
    now_epoch: float | None = None,
    timestamped: bool = True,
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if timestamped:
        dt_now = (
            datetime.fromtimestamp(now_epoch, tz=timezone.utc).astimezone(resolve_tz(tz_name))
            if now_epoch is not None
            else datetime.now(resolve_tz(tz_name))
        )
        line = f"[{dt_now.isoformat(timespec='seconds')}] {message}\n"
    else:
        line = f"{message}\n"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line)
    if echo_stdout:
        sys.stdout.write(line)
        sys.stdout.flush()


def filter_cron_lines(existing: str, block_name: str) -> list[str]:
    begin_marker = f"# BEGIN {block_name}"
    end_marker = f"# END {block_name}"
    out: list[str] = []
    pending_block: list[str] = []
    in_block = False
    for line in existing.splitlines():
        if not in_block and line == begin_marker:
            in_block = True
            pending_block = [line]
            continue
        if in_block:
            pending_block.append(line)
            if line == end_marker:
                in_block = False
                pending_block = []
            continue
        out.append(line)
    # If an unclosed BEGIN marker reached EOF, preserve those lines rather than deleting tail blocks.
    if pending_block:
        out.extend(pending_block)
    return out


def read_crontab(crontab_bin: str = "crontab") -> str:
    res = subprocess.run(
        [crontab_bin, "-l"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        if "no crontab for" in res.stderr.lower() or res.stderr.strip() == "":
            return ""
        raise RuntimeError(f"crontab read failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout


def write_crontab(content: str, crontab_bin: str = "crontab") -> None:
    res = subprocess.run(
        [crontab_bin, "-"],
        input=content,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise RuntimeError(f"crontab write failed ({res.returncode}): {res.stderr.strip()}")


def upsert_cron_block(
    cron_line: str,
    block_name: str,
    crontab_bin: str = "crontab",
) -> None:
    existing = read_crontab(crontab_bin)
    kept = filter_cron_lines(existing, block_name)
    lines = kept + [
        f"# BEGIN {block_name}",
        cron_line,
        f"# END {block_name}",
    ]
    new_content = "\n".join(lines).rstrip("\n") + "\n"
    write_crontab(new_content, crontab_bin)


def install_cron_block(
    script_path: Path,
    state_dir: Path,
    codex_bin: str,
    block_name: str,
    crontab_bin: str = "crontab",
) -> None:
    py_bin = sys.executable or "/usr/bin/python3"
    log_file = state_dir / "cron.log"
    cron_path = _build_runtime_path(codex_bin)
    cron_cmd = (
        f"* * * * * PATH={shlex.quote(cron_path)} LC_ALL=C.UTF-8 "
        f"{shlex.quote(py_bin)} {shlex.quote(str(script_path))} run "
        f"--state-dir {shlex.quote(str(state_dir))} "
        f"--block-name {shlex.quote(block_name)} "
        f">> {shlex.quote(str(log_file))} 2>&1"
    )
    upsert_cron_block(cron_cmd, block_name=block_name, crontab_bin=crontab_bin)


def remove_cron_block(block_name: str, crontab_bin: str = "crontab") -> bool:
    existing = read_crontab(crontab_bin)
    kept = filter_cron_lines(existing, block_name)
    if kept == existing.splitlines():
        return False
    new_content = ("\n".join(kept).rstrip("\n") + "\n") if any(line.strip() for line in kept) else ""
    write_crontab(new_content, crontab_bin)
    return True


def format_epoch(epoch: float, tz_name: str) -> str:
    dt_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
    dt_local = dt_utc.astimezone(resolve_tz(tz_name))
    return f"{dt_local.isoformat(timespec='seconds')} ({dt_utc.strftime('%Y-%m-%dT%H:%M:%SZ')})"
