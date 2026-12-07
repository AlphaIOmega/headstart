"""Model prices from a public, community-maintained list, so nobody has to type prices in.

The list is LiteLLM's model_prices_and_context_window.json on GitHub: a plain JSON file keyed by model
name, with US dollars per token. Headstart downloads it (a GET with no personal data and no key),
keeps the numbers that look sane, and saves them in the data folder. It refreshes at most once a
week. If the download fails or the file looks wrong, the saved copy or the small built-in table is
used, and costs show as token counts where no price is known. A person's own prices (ai.prices) always
win over the list.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from .config import Config

log = logging.getLogger(__name__)

URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
MAX_BYTES = 12 * 1024 * 1024
MAX_AGE_DAYS = 7
# Provider prefixes the list uses ("gemini/gemini-2.5-pro"); the bare model name is what Headstart sends.
PREFIXES = ("gemini/", "openai/", "anthropic/", "vertex_ai/", "text-completion-openai/")

_lock = threading.Lock()
_cache: dict | None = None
_cache_path: Path | None = None


def _file(cfg: Config) -> Path:
    return cfg.data_dir / "model_prices.json"


def parse(data: dict) -> dict[str, list[float]]:
    """The downloaded JSON → {model: [input $/million, output $/million]}, sane values only."""
    out: dict[str, list[float]] = {}
    if not isinstance(data, dict):
        return out
    for key, v in data.items():
        if not isinstance(v, dict) or not isinstance(key, str) or len(key) > 120:
            continue
        try:
            a = float(v.get("input_cost_per_token")) * 1_000_000
            b = float(v.get("output_cost_per_token")) * 1_000_000
        except (TypeError, ValueError):
            continue
        if not (0 <= a <= 1000 and 0 <= b <= 1000) or (a == 0 and b == 0):
            continue
        pair = [round(a, 4), round(b, 4)]
        out.setdefault(key, pair)
        for p in PREFIXES:
            if key.startswith(p):
                out.setdefault(key[len(p):], pair)
    return out


def refresh(cfg: Config, force: bool = False, fetch=None) -> int:
    """Download the list when the saved copy is missing or over a week old. → prices known (0 on failure).
    `fetch` is for tests: a function returning the response body as bytes."""
    path = _file(cfg)
    if fetch is None and os.environ.get("HEADSTART_NO_PRICE_FETCH") == "1":     # the test suite stays offline
        return 0
    if not force and path.exists() and time.time() - path.stat().st_mtime < MAX_AGE_DAYS * 86400:
        return len(load(cfg))
    try:
        if fetch is None:
            import httpx
            with httpx.stream("GET", URL, timeout=20, follow_redirects=True) as r:
                r.raise_for_status()
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ValueError("the price list is larger than expected")
        else:
            body = fetch()
        prices = parse(json.loads(body))
    except Exception as e:
        log.warning("could not refresh the public price list: %s", e)
        return 0
    if len(prices) < 50:          # a broken or replaced file: keep what we had
        log.warning("the public price list looked wrong (%d prices); kept the saved copy", len(prices))
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"source": URL, "fetched": time.strftime("%Y-%m-%d"), "prices": prices}))
    tmp.replace(path)
    global _cache
    with _lock:
        _cache = None
    return len(prices)


def load(cfg: Config) -> dict[str, list[float]]:
    global _cache, _cache_path
    path = _file(cfg)
    with _lock:
        if _cache is not None and _cache_path == path:
            return _cache
        try:
            _cache = (json.loads(path.read_text()) or {}).get("prices") or {}
        except (OSError, ValueError):
            _cache = {}
        _cache_path = path
        return _cache


def lookup(cfg: Config, model: str) -> tuple[float, float] | None:
    m = str(model or "").strip().removeprefix("models/")
    if not m:
        return None
    table = load(cfg)
    hit = table.get(m) or next((table[p + m] for p in PREFIXES if p + m in table), None)
    return (float(hit[0]), float(hit[1])) if hit else None


def fetched_on(cfg: Config) -> str:
    try:
        return (json.loads(_file(cfg).read_text()) or {}).get("fetched") or ""
    except (OSError, ValueError):
        return ""
