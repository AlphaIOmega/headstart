"""AI use by purpose, and today's budget, for Insights (F). Logical calls and transport attempts are counted apart;
dollar figures are labelled as estimates wherever the provider's accounting is incomplete."""
from __future__ import annotations

from collections import defaultdict

from . import db, llm
from .config import Config
from .util import iso_in, now_iso


def _pct(values: list[int], p: float) -> int | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))]


def by_purpose(days: int = 7) -> list[dict]:
    since = iso_in(days=-days)
    rows = db.q("SELECT id, purpose, ok, duration_ms, cost_usd, priced, provider, attempts, repairs, failure "
                "FROM llm_calls WHERE ts>=?", (since,))
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["purpose"] or "other"].append(r)
    out = []
    for purpose, rs in groups.items():
        ms = [r["duration_ms"] or 0 for r in rs]
        fails: dict[str, int] = defaultdict(int)
        for r in rs:
            if not r["ok"]:
                fails[r["failure"] or "error"] += 1
        costs = [r["cost_usd"] for r in rs if r["cost_usd"] is not None]
        out.append({"purpose": purpose, "calls": len(rs), "attempts": sum(r["attempts"] or 1 for r in rs),
                    "repairs": sum(r["repairs"] or 0 for r in rs), "failed": sum(fails.values()),
                    "failures": dict(sorted(fails.items(), key=lambda kv: -kv[1])),
                    "p50": _pct(ms, .5), "p90": _pct(ms, .9), "cost": sum(costs) if costs else None,
                    "estimate": any(r["priced"] == 0 or r["provider"] in ("claude_code", "codex_cli", "gemini_cli")
                                    or (r["cost_usd"] is None and r["provider"] not in ("mock", "ollama", "lmstudio"))
                                    for r in rs)})
    return sorted(out, key=lambda r: -r["calls"])


def budget(cfg: Config, engine=None) -> dict:
    """Today's caps: what is used, what is held for calls in progress, the kind of limit, and when it resets."""
    calls = db.scalar("SELECT COUNT(*) FROM llm_calls WHERE ts>=?", (llm._midnight_iso(),)) or 0
    spent = float(db.scalar("SELECT SUM(cost_usd) FROM llm_calls WHERE ts>=?", (llm._midnight_iso(),)) or 0)
    held = float(db.scalar("SELECT SUM(amount_usd) FROM ai_reservations WHERE expires_at>?", (now_iso(),)) or 0)
    cap = float(cfg["ai"].get("daily_spend_limit_usd") or 0)
    kind = engine.limit_kind() if engine is not None and hasattr(engine, "limit_kind") else ""
    text = {"hard": "a hard limit: a call that could pass it does not start",
            "soft": "a soft limit: prices or output bounds are not known for this connection, so Headstart stops "
                    "only after spending passes it, and the figures are estimates",
            "": ""}[kind]
    down = db.kv_get("engine_down") or {}
    return {"calls": calls, "call_limit": int(cfg["ai"].get("daily_call_limit", 250)), "spent": spent, "held": held,
            "cap": cap, "kind": kind, "kind_text": text, "resets_at": llm.reset_at(), "resume": llm.RESUME_RULE,
            "paused_until": down.get("until") if down.get("key") == "limit" else None}
