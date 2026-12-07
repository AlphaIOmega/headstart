from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

UTC = timezone.utc


def now() -> datetime:
    return datetime.now(UTC)


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def parse_dt(value) -> datetime | None:
    """Parse the timestamp shapes job boards use into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        secs = value / 1000 if value > 1e11 else value  # Lever uses epoch millis
        return datetime.fromtimestamp(secs, UTC)
    s = str(value).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(s).astimezone(UTC)
    except (TypeError, ValueError):
        return None


def to_iso(value) -> str | None:
    dt = parse_dt(value)
    return dt.isoformat(timespec="seconds") if dt else None


def age_minutes(value, ref: datetime | None = None) -> float | None:
    dt = parse_dt(value)
    if not dt:
        return None
    return max(0.0, ((ref or now()) - dt).total_seconds() / 60)


def humanize_minutes(mins: float | None) -> str:
    if mins is None:
        return "?"
    if mins < 1:
        return "now"
    if mins < 60:
        return f"{int(mins)}m"
    if mins < 60 * 48:
        return f"{int(mins // 60)}h"
    return f"{int(mins // 1440)}d"


def humanize_age(value) -> str:
    return humanize_minutes(age_minutes(value))


class _Stripper(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr", "section"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(raw: str | None) -> str:
    """Turn posting HTML (sometimes entity-escaped twice) into readable text."""
    if not raw:
        return ""
    s = raw
    if "&lt;" in s and "<" not in s.replace("&lt;", ""):
        s = html.unescape(s)
    elif "&lt;" in s:
        s = html.unescape(s)
    p = _Stripper()
    try:
        p.feed(s)
        text = "".join(p.out)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", s)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def fingerprint(company: str, title: str, location: str | None) -> str:
    t = re.sub(r"\(.*?\)", "", norm(title))
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return f"{slugify(company)}|{slugify(t)}|{slugify(location or '')[:40]}"


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def loads(s, default=None):
    if s is None or s == "":
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def clip(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def minutes_between(start, end) -> float | None:
    a, b = parse_dt(start), parse_dt(end)
    if not a or not b:
        return None
    return (b - a).total_seconds() / 60


def iso_in(minutes: float = 0, hours: float = 0, days: float = 0) -> str:
    from datetime import timedelta
    return (now() + timedelta(minutes=minutes, hours=hours, days=days)).isoformat(timespec="seconds")


def money(n) -> str:
    if n is None:
        return ""
    return f"${n / 1000:.0f}k" if n >= 1000 else f"${n}"


def safe_name(s: str) -> str:
    """Filename-safe version of a company or person name."""
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")[:60]


def median(values) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


# ---- starting other programs -----------------------------------------------------------------------

def no_window() -> dict:
    """subprocess keyword arguments that keep a child program from opening a console window. On Windows a
    program started from a windowless app (the tray app, the engine) otherwise flashes a black window."""
    import os
    import subprocess
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def is_batch_file(path) -> bool:
    """A Windows .cmd/.bat file (how npm installs command-line tools). Windows runs these through cmd.exe,
    which re-reads the whole command line: quotes, % & | < > ^ and line breaks in an argument can change
    what runs. See batch_safe()."""
    return str(path or "").lower().endswith((".cmd", ".bat"))


_BATCH_SAFE = re.compile(r"[A-Za-z0-9 _\-.,:/=+@\\~]*\Z")


def batch_safe(args) -> bool:
    """True when every argument is plain enough to pass through cmd.exe unchanged."""
    return all(isinstance(a, str) and _BATCH_SAFE.match(a) for a in args)
