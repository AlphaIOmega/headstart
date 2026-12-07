"""Clock and date text without the "%-I" / "%-d" codes, which only glibc and macOS understand (Windows
raises "Invalid format string")."""
from __future__ import annotations

from datetime import datetime


def clock(d: datetime, seconds: bool = False) -> str:
    """'9:05 AM' or '9:05:07 AM'."""
    return f"{d.hour % 12 or 12}:{d:%M}{d.strftime(':%S') if seconds else ''} {d:%p}"


def hour(d: datetime) -> str:
    """'9 AM'."""
    return f"{d.hour % 12 or 12} {d:%p}"


def month_day(d: datetime) -> str:
    """'Dec 6'."""
    return f"{d:%b} {d.day}"


def weekday_month_day(d: datetime) -> str:
    """'Sun Dec 6'."""
    return f"{d:%a %b} {d.day}"
