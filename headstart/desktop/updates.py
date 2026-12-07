"""Is a newer Headstart published? Asks GitHub for the repository's latest release, compares versions, and
hands back the release page to open. It never downloads or runs anything (owner's decision)."""
from __future__ import annotations

import logging
import re

log = logging.getLogger("headstart.desktop.updates")

_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")


def parse_version(text: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) from "0.3.1" or "v0.3.1". Pre-releases ("0.4.0-rc1") and anything else: None,
    so they are never offered."""
    m = _VERSION.match((text or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    return bool(a and b and a > b)


def release_page_ok(url: str, repo: str) -> bool:
    """Only a page under this repository's Releases on github.com may be opened from the tray."""
    return bool(repo) and isinstance(url, str) and url.startswith(f"https://github.com/{repo}/releases/") \
        and not any(c in url for c in "\r\n\t \\\"'<>")


def check(repo: str, current: str, get=None) -> dict | None:
    """{"version", "url"} when GitHub's latest release of `repo` is newer than `current`, else None.
    Errors (offline, rate limit, odd answers) are logged and read as "nothing new"."""
    if not repo or not _REPO.match(repo):
        return None
    if get is None:
        import httpx

        def get(url):
            return httpx.get(url, timeout=10, follow_redirects=False, trust_env=True,
                             headers={"Accept": "application/vnd.github+json", "User-Agent": "Headstart-update-check"})
    try:
        r = get(f"https://api.github.com/repos/{repo}/releases/latest")
        if r.status_code != 200:
            log.info("update check: GitHub answered %s", r.status_code)
            return None
        data = r.json()
    except Exception as e:
        log.info("update check failed: %s", e)
        return None
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag, url = str(data.get("tag_name") or ""), str(data.get("html_url") or "")
    if not newer(tag, current):
        return None
    if not release_page_ok(url, repo):
        log.warning("update check: ignoring a release link outside the repository's Releases page")
        return None
    return {"version": tag.lstrip("v"), "url": url}
