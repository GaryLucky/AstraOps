"""Validation and matching for five-field Cron expressions."""
from __future__ import annotations

from datetime import datetime, timedelta

FIELD_BOUNDS = (
    (0, 59, "minute"),
    (0, 23, "hour"),
    (1, 31, "day_of_month"),
    (1, 12, "month"),
    (0, 7, "day_of_week"),
)


def _validate_cron_field(expr: str, low: int, high: int, label: str) -> None:
    if not expr:
        raise ValueError(f"Empty cron {label} field")
    for part in expr.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid step '{part}' in {label}")
            step = int(step_str)
        if base == "*":
            continue
        if "-" in base:
            start_s, end_s = base.split("-", 1)
            if not (start_s.isdigit() and end_s.isdigit()):
                raise ValueError(f"Invalid range '{part}' in {label}")
            s_val, e_val = int(start_s), int(end_s)
            if s_val > e_val or s_val < low or e_val > high:
                raise ValueError(f"Out-of-bounds range '{part}' in {label}")
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid value '{part}' in {label}")
            val = int(base)
            if val < low or val > high:
                raise ValueError(f"Value {val} out of bounds [{low}, {high}] in {label}")
        _ = step


def validate_cron_expression(cron: str) -> str:
    fields = cron.strip().split()
    if len(fields) != 5:
        raise ValueError("Cron expression must have exactly 5 fields: min hour dom month dow")
    for expr, (low, high, label) in zip(fields, FIELD_BOUNDS):
        _validate_cron_field(expr, low, high, label)
    return " ".join(fields)


def _field_matches(expr: str, value: int, low: int, *, is_dow: bool = False) -> bool:
    for part in expr.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
        if base == "*":
            if (value - low) % step == 0:
                return True
            continue
        if "-" in base:
            s_val, e_val = (int(x) for x in base.split("-", 1))
            candidates = range(s_val, e_val + 1, step)
            for c in candidates:
                norm_c = 0 if (is_dow and c == 7) else c
                if norm_c == value:
                    return True
        else:
            c = int(base)
            norm_c = 0 if (is_dow and c == 7) else c
            if norm_c == value:
                return True
    return False


def cron_matches(cron: str, dt: datetime) -> bool:
    minute_f, hour_f, dom_f, month_f, dow_f = cron.strip().split()
    if not _field_matches(minute_f, dt.minute, 0):
        return False
    if not _field_matches(hour_f, dt.hour, 0):
        return False
    if not _field_matches(month_f, dt.month, 1):
        return False
    # Cron weekday: 0 or 7 is Sunday, 1..6 is Monday..Saturday
    cron_dow = (dt.weekday() + 1) % 7
    dom_wild = dom_f == "*"
    dow_wild = dow_f == "*"
    dom_ok = _field_matches(dom_f, dt.day, 1)
    dow_ok = _field_matches(dow_f, cron_dow, 0, is_dow=True)
    if not dom_wild and not dow_wild:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def next_cron_occurrence(cron: str, after: datetime | None = None) -> datetime | None:
    """Compute the next minute strictly after `after` matching the 5-field cron expression."""
    normalized = validate_cron_expression(cron)
    minute_f, hour_f, dom_f, month_f, dow_f = normalized.split()
    base = (after or datetime.now()).replace(second=0, microsecond=0)
    candidate = base + timedelta(minutes=1)
    limit = base + timedelta(days=366 * 4)

    while candidate <= limit:
        if not _field_matches(month_f, candidate.month, 1):
            candidate = (
                datetime(candidate.year + 1, 1, 1)
                if candidate.month == 12
                else datetime(candidate.year, candidate.month + 1, 1)
            )
            continue

        cron_dow = (candidate.weekday() + 1) % 7
        dom_ok = _field_matches(dom_f, candidate.day, 1)
        dow_ok = _field_matches(dow_f, cron_dow, 0, is_dow=True)
        day_ok = (dom_ok or dow_ok) if (dom_f != "*" and dow_f != "*") else (dom_ok and dow_ok)
        if not day_ok:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if not _field_matches(hour_f, candidate.hour, 0):
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue

        if not _field_matches(minute_f, candidate.minute, 0):
            candidate += timedelta(minutes=1)
            continue

        return candidate
    return None


_WEEKDAY_NAMES = {
    "0": "日",
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "日",
}


def describe_cron_expression(cron: str) -> str:
    """Return a concise human-readable Chinese summary for a 5-field cron expression."""
    try:
        normalized = validate_cron_expression(cron)
    except ValueError:
        return cron.strip()

    minute_f, hour_f, dom_f, month_f, dow_f = normalized.split()

    if normalized == "* * * * *":
        return "每分钟触发"
    if minute_f.startswith("*/") and hour_f == "*" and dom_f == "*" and month_f == "*" and dow_f == "*":
        return f"每 {minute_f[2:]} 分钟"
    if minute_f.isdigit() and hour_f == "*" and dom_f == "*" and month_f == "*" and dow_f == "*":
        m = int(minute_f)
        return "每小时整点" if m == 0 else f"每小时第 {m:02d} 分"
    if minute_f.isdigit() and hour_f.startswith("*/") and dom_f == "*" and month_f == "*" and dow_f == "*":
        return f"每隔 {hour_f[2:]} 小时（:{int(minute_f):02d}）"

    if minute_f.isdigit() and hour_f.isdigit():
        hhmm = f"{int(hour_f):02d}:{int(minute_f):02d}"
        if dom_f == "*" and month_f == "*":
            if dow_f == "*":
                return f"每天 {hhmm}"
            if dow_f == "1-5":
                return f"每周一至周五 {hhmm}"
            if dow_f in {"0,6", "6,0", "6,7", "7,6"}:
                return f"每周末 {hhmm}"
            parts = dow_f.split(",")
            if all(p in _WEEKDAY_NAMES for p in parts):
                days = "、".join(_WEEKDAY_NAMES[p] for p in parts)
                return f"每周{days} {hhmm}"
        if dom_f.isdigit() and month_f == "*" and dow_f == "*":
            return f"每月 {int(dom_f)} 日 {hhmm}"
        if dom_f.isdigit() and month_f.isdigit() and dow_f == "*":
            return f"每年 {int(month_f)} 月 {int(dom_f)} 日 {hhmm}"

    return f"自定义周期（分:{minute_f} 时:{hour_f} 日:{dom_f} 月:{month_f} 周:{dow_f}）"
