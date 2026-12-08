"""Measure the fact-check and the fit analysis against a labeled, made-up corpus (F).

    python tools/eval_v05.py                     # the deterministic checks only: no AI, no cost
    python tools/eval_v05.py --engine mock       # also runs the AI paths with the canned engine (checks wiring)
    python tools/eval_v05.py --engine configured # uses the AI connected in your settings: costs plan usage or
                                                 # money, so it never runs unless you ask for it

Reports, per run: citation support (how many unsupported lines were caught, how many supported lines were
flagged by mistake), material corrections (unsupported lines a person would have had to fix), missed required
qualifications (labeled requirements the fit analysis did not surface), and latency and cost by purpose.
Everything happens in a temporary data folder; nothing is read from or written to your real data except, with
--engine configured, the AI connection settings.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from headstart import db, truth  # noqa: E402
from headstart.config import make_config  # noqa: E402

CORPUS = ROOT / "tools" / "eval" / "corpus_v05.yaml"


def packet_for(case: dict) -> dict:
    exps: dict[str, list] = {}
    letter: list = []
    for ln in case["lines"]:
        kind, *rest = ln["key"].split(":")
        if kind == "exp":
            eid, i = rest[0], int(rest[1])
            rows = exps.setdefault(eid, [])
            rows.extend([{"text": "", "source_ids": []}] * (i + 1 - len(rows)))
            rows[i] = {"text": ln["text"], "source_ids": ln.get("source_ids") or []}
        elif kind == "letter":
            i = int(rest[0])
            letter.extend([{"text": "", "source_ids": []}] * (i + 1 - len(letter)))
            letter[i] = {"text": ln["text"], "source_ids": ln.get("source_ids") or []}
    return {"resume": {"experiences": [{"id": k, "bullets": v} for k, v in exps.items()]},
            "letter": {"paragraphs": letter}}


def blocked_keys(flags: list[dict]) -> set[str]:
    return {f["key"] for f in flags if f.get("level") == "block"}


def confusion(cases: list[dict], predicted: dict[str, set[str]]) -> dict:
    tp = fn = fp = tn = 0
    misses, false_alarms = [], []
    for c in cases:
        for ln in c["lines"]:
            bad, hit = ln["label"] == "unsupported", ln["key"] in predicted[c["id"]]
            if bad and hit:
                tp += 1
            elif bad:
                fn += 1
                misses.append(f"{c['id']} {ln['key']}: {ln.get('why', '')}")
            elif hit:
                fp += 1
                false_alarms.append(f"{c['id']} {ln['key']}")
            else:
                tn += 1
    return {"unsupported_lines": tp + fn, "caught": tp, "missed": fn, "supported_lines": fp + tn,
            "flagged_by_mistake": fp, "recall": round(tp / (tp + fn), 3) if tp + fn else None,
            "precision": round(tp / (tp + fp), 3) if tp + fp else None, "missed_lines": misses,
            "false_alarm_lines": false_alarms}


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", t.lower()) if len(w) > 2}


def surfaced(req: str, must_haves: list[dict]) -> bool:
    want = _words(req)
    return any(len(want & _words(m.get("item") or "")) >= max(1, len(want) // 2) for m in must_haves)


def run(engine_name: str) -> dict:
    import yaml
    corpus = yaml.safe_load(CORPUS.read_text())
    profile, cases = corpus["bank"], corpus["cases"]
    tmp = Path(tempfile.mkdtemp(prefix="hs-eval-"))
    try:
        (tmp / "config").mkdir()
        (tmp / "config" / "profile.yaml").write_text(yaml.safe_dump(profile, sort_keys=False))
        paths = {k: str(tmp / "config" / f"{k}.yaml") for k in ("profile", "answers", "companies", "areas", "variants", "equity")}
        ai: dict = {"engine": "mock"}
        if engine_name == "configured":
            from headstart.config import load_config
            ai = dict(load_config()["ai"])
        cfg = make_config({"ai": ai, "paths": {**paths, "guidance": str(tmp / "config" / "guidance.md"), "data": str(tmp / "data")}})
        (tmp / "config" / "guidance.md").write_text("")
        db.init(cfg.db_path)
        out: dict = {"corpus": {"cases": len(cases), "lines": sum(len(c["lines"]) for c in cases),
                                "unsupported": sum(ln["label"] == "unsupported" for c in cases for ln in c["lines"]),
                                "required": sum(len(c["required"]) for c in cases)},
                     "engine": engine_name}
        det = {c["id"]: blocked_keys(truth.deterministic_flags(packet_for(c), profile, c["job"])) for c in cases}
        out["deterministic_check"] = confusion(cases, det)
        if engine_name == "none":
            return out
        from headstart.llm import MockEngine, build_engine
        engine = MockEngine(cfg) if engine_name == "mock" else build_engine(cfg)
        both, missed_req, t0 = {}, [], time.perf_counter()
        for c in cases:
            jid = db.insert("jobs", {"uid": f"eval:{c['id']}", "source": "eval", "board": "eval", "native_id": c["id"],
                                     "company": c["job"]["company"], "title": c["job"]["title"],
                                     "description": c["job"]["description"], "status": "new",
                                     "first_seen_at": "2026-12-01T00:00:00+00:00"})
            job = db.job(jid)
            flags, _ = truth.llm_flags(packet_for(c), profile, job, engine, cfg)
            both[c["id"]] = det[c["id"]] | blocked_keys(flags)
            from headstart import scoring
            fit = scoring.score_job(jid, engine, cfg)
            for r in c["required"]:
                if not surfaced(r["text"], fit.get("must_haves") or []):
                    missed_req.append(f"{c['id']}: {r['text']}")
        out["with_ai_check"] = confusion(cases, both)
        out["material_corrections"] = out["with_ai_check"]["caught"]
        out["missed_required_qualifications"] = {"count": len(missed_req), "of": out["corpus"]["required"], "items": missed_req}
        out["by_purpose"] = db.q("SELECT purpose, COUNT(*) calls, SUM(COALESCE(attempts,1)) requests, "
                                 "ROUND(AVG(duration_ms)) avg_ms, MAX(duration_ms) max_ms, ROUND(SUM(cost_usd), 4) cost_usd, "
                                 "SUM(ok=0) failed FROM llm_calls GROUP BY purpose")
        out["wall_s"] = round(time.perf_counter() - t0, 1)
        if engine_name == "mock":
            out["note"] = "The canned engine answers the same way every time: AI figures here only prove the harness runs."
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["none", "mock", "configured"], default="none")
    print(json.dumps(run(ap.parse_args().engine), indent=2))


if __name__ == "__main__":
    main()
