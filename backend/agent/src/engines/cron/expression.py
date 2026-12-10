"""Validation and matching for five-field Cron expressions."""
from __future__ import annotations

from datetime import datetime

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
