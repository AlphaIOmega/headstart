"""Benchmarks for 0.5 (F): packet rendering and the Today / Jobs / Inbox queries, cold and warm, p50 and p90.

    python tools/bench_v05.py render  --runs 8            # a sample packet in a temporary data folder
    python tools/bench_v05.py queries --data <folder>     # read-only copy of a real data folder; nothing is written
                                                          # to it (it is copied to a temporary folder first)

"Cold" is the first run in a fresh process (imports, browser start, empty SQLite cache); "warm" is the rest.
Prints the environment, the data set and the timings as JSON.
"""
from __future__ import annotations

import argparse
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 1)


def env() -> dict:
    import headstart
    from importlib import metadata
    try:
        pw = metadata.version("playwright")
    except Exception:
        pw = "missing"
    return {"python": platform.python_version(), "machine": platform.machine(), "system": platform.platform(),
            "headstart": getattr(headstart, "__version__", "?"), "playwright": pw}


def _sample_cfg(tmp: Path):
    import yaml
    from headstart import db
    from headstart.config import make_config
    from tests.conftest import PROFILE
    (tmp / "config").mkdir()
    (tmp / "config" / "profile.yaml").write_text(yaml.safe_dump(PROFILE, sort_keys=False))
    for f in ("answers.yaml", "guidance.md"):
        (tmp / "config" / f).write_text("")
    (tmp / "config" / "companies.yaml").write_text("companies: []\n")
    c = make_config({"ai": {"engine": "mock"},
                     "paths": {**{k: str(tmp / "config" / f"{k}.yaml") for k in ("profile", "answers", "companies", "areas",
                                                                               "variants", "equity")},
                               "guidance": str(tmp / "config" / "guidance.md"), "data": str(tmp / "data")}})
    db.init(c.db_path)
    return c


def bench_render(runs: int) -> dict:
    from headstart import db, pipeline, render
    from headstart.llm import MockEngine
    from headstart.worker import Worker
    tmp = Path(tempfile.mkdtemp(prefix="hs-bench-"))
    try:
        cfg = _sample_cfg(tmp)
        jid = pipeline.add_manual(cfg, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US",
                                  "Run technical discovery and demos. Okta experience required.")
        Worker(cfg, engine=MockEngine(cfg)).drain()
        pid = db.latest_packet(jid)["id"]
        result = {}
        for case in ("fits", "overflow"):
            real_count = render.page_count
            if case == "overflow":           # a resume that never fits one page: every size is tried
                render.page_count = lambda pdf: 2
            try:
                result[case] = _time_render(render, pid, cfg, runs)
            finally:
                render.page_count = real_count
        return {"dataset": "one sample packet (test career bank, mock drafting); 'overflow' forces every font size",
                "runs": runs, **result}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _time_render(render, pid, cfg, runs) -> dict:
    if True:
        times, launches = [], []
        from playwright.sync_api._generated import BrowserType
        real = BrowserType.launch
        for _ in range(runs):
            n = {"launch": 0}

            def counted(self, *a, **k):
                n["launch"] += 1
                return real(self, *a, **k)
            BrowserType.launch = counted
            t = time.perf_counter()
            try:
                files = render.render_packet(pid, cfg)
            finally:
                BrowserType.launch = real
            times.append((time.perf_counter() - t) * 1000)
            launches.append(n["launch"])
        warm = times[1:] or times
        return {"pdf": bool(files.get("resume_pdf")), "pages": files.get("pages"), "font_size": files.get("font_size"),
                "render_ms": {"cold": round(times[0], 1), "warm_p50": pct(warm, .5), "warm_p90": pct(warm, .9)},
                "browser_launches_per_render": statistics.mean(launches)}


def bench_queries(data: str | None, runs: int) -> dict:
    """Time the pages people open most, against a copy of a real database (read in a temporary folder)."""
    from fastapi.testclient import TestClient
    from headstart import db
    from headstart.config import make_config
    from headstart.web.app import make_app
    if not data:
        raise SystemExit("--data <folder holding headstart.db> is required")
    tmp = Path(tempfile.mkdtemp(prefix="hs-bench-"))
    try:
        src = Path(data)
        for f in src.glob("headstart.db*"):
            shutil.copy2(f, tmp / f.name)
        cfg = make_config({"ai": {"engine": "mock"}, "paths": {"data": str(tmp)}})
        cfg["dashboard"]["allowed_hosts"] = ["testserver"]
        db.init(cfg.db_path)
        from headstart import onboarding
        onboarding.finish()
        rows = {"jobs": db.scalar("SELECT COUNT(*) FROM jobs"), "events": db.scalar("SELECT COUNT(*) FROM events"),
                "packets": db.scalar("SELECT COUNT(*) FROM packets")}
        client = TestClient(make_app(cfg))
        out = {}
        for path in ("/today", "/jobs", "/", "/applications", "/jobs?view=archived"):
            ts = []
            for _ in range(runs):
                t = time.perf_counter()
                r = client.get(path)
                ts.append((time.perf_counter() - t) * 1000)
                assert r.status_code == 200 and not r.history, (path, r.status_code, [h.headers.get("location") for h in r.history])
            warm = ts[1:] or ts
            out[path] = {"cold": round(ts[0], 1), "warm_p50": pct(warm, .5), "warm_p90": pct(warm, .9),
                         "html_kb": round(len(r.content) / 1024)}
        return {"dataset": rows, "runs": runs, "page_ms": out}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["render", "queries"])
    ap.add_argument("--runs", type=int, default=8)
    ap.add_argument("--data")
    a = ap.parse_args()
    out = {"environment": env()}
    out.update(bench_render(a.runs) if a.what == "render" else bench_queries(a.data, a.runs))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
