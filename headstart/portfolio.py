"""Portfolio: case studies built from career-bank stories, a work-sample checklist, and a static
site the person can host wherever they like. Nothing is published from here."""
from __future__ import annotations

import html

from . import bank, db, truth
from .config import Config, load_profile
from .prompts_more import CASE_SCHEMA, case_prompt
from .util import now_iso

DEMO_CHECKLIST = [
    ("pick", "Pick one product or piece of work you know cold and the audience you would show it to"),
    ("discovery", "Write the three discovery findings the demo will answer"),
    ("story", "Outline a 10-minute demo: recap, three moments of value, close with a next step"),
    ("env", "Set up a clean demo environment with realistic sample data (no real personal or customer data)"),
    ("record", "Record it (Zoom or Loom), under 12 minutes, camera on"),
    ("review", "Watch it back once; cut anything that is a feature tour rather than an answer"),
    ("host", "Host it unlisted and put the link in config.yaml as portfolio.demo_url"),
    ("writeup", "Write a one-paragraph summary to go with it on the portfolio page"),
]


def cases() -> list[dict]:
    return db.q("SELECT * FROM cases ORDER BY id")


def _flags(body: dict, ids: list[str], profile: dict) -> list[str]:
    text = " ".join([body.get("summary", ""), body.get("context", ""), body.get("problem", ""),
                     " ".join(body.get("approach") or []), body.get("outcome", "")])
    return truth.text_flags(text, ids, profile)


def generate(ids: list[str], angle: str, engine, cfg: Config) -> int:
    profile = load_profile(cfg)
    idx = bank.index(profile)
    ids = [i for i in ids if i in idx]
    if not ids:
        raise ValueError("pick at least one entry from your career bank")
    out = engine.call("case", case_prompt(profile, ids, angle, cfg), CASE_SCHEMA, model=cfg["ai"]["models"].get("case", "opus"))
    body = {k: out.get(k) for k in ("summary", "context", "problem", "approach", "outcome", "skills")}
    src = list(dict.fromkeys(list(out.get("source_ids") or []) + ids))
    return db.insert("cases", {"title": (out.get("title") or "Case study").strip(), "body": body, "source_ids": src,
                               "flags": _flags(body, src, profile), "created_at": now_iso(), "updated_at": now_iso()})


def edit(cid: int, title: str, body: dict, cfg: Config, published: bool = True) -> None:
    c = db.q1("SELECT * FROM cases WHERE id=?", (cid,))
    if not c:
        raise KeyError(cid)
    merged = {**(c.get("body") or {}), **body}
    db.update("cases", cid, {"title": title.strip() or c["title"], "body": merged, "published": int(published),
                             "flags": _flags(merged, c.get("source_ids") or [], load_profile(cfg)),
                             "updated_at": now_iso()})


def delete(cid: int) -> None:
    db.x("DELETE FROM cases WHERE id=?", (cid,))


def checklist() -> dict:
    return db.kv_get("demo_checklist") or {}


def tick(item: str, done: bool) -> None:
    c = checklist()
    c[item] = bool(done)
    db.kv_set("demo_checklist", c)


def _e(s) -> str:
    return html.escape(str(s or ""))


def site_html(cfg: Config) -> str:
    profile = load_profile(cfg)
    ident = profile.get("identity") or {}
    pf = cfg.get("portfolio") or {}
    pos = profile.get("positioning") or []
    parts = []
    for c in cases():
        if not c.get("published"):
            continue
        b = c.get("body") or {}
        steps = "".join(f"<li>{_e(s)}</li>" for s in b.get("approach") or [])
        skills = " · ".join(_e(s) for s in b.get("skills") or [])
        parts.append(f"""<article><h2>{_e(c['title'])}</h2><p class="lede">{_e(b.get('summary'))}</p>
<h3>Context</h3><p>{_e(b.get('context'))}</p><h3>The problem</h3><p>{_e(b.get('problem'))}</p>
<h3>What I did</h3><ol>{steps}</ol><h3>Outcome</h3><p>{_e(b.get('outcome'))}</p>
{f'<p class="skills">{skills}</p>' if skills else ''}</article>""")
    demo = (f'<section class="demo"><h2>Demo</h2><p><a href="{_e(pf["demo_url"])}">Watch a 10-minute product demo</a></p></section>'
            if pf.get("demo_url") else "")
    links = " · ".join(f'<a href="{_e(u if str(u).startswith("http") else "https://" + str(u))}">{_e(lbl)}</a>'
                       for lbl, u in (("LinkedIn", ident.get("linkedin")), ("Website", ident.get("website"))) if u)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(ident.get('name'))} · Portfolio</title>
<style>
:root{{--ink:#14213d;--ink2:#47536e;--line:#d3dae4;--paper:#f7f8fb}}
@media (prefers-color-scheme:dark){{:root{{--ink:#e6eaf2;--ink2:#a9b3c7;--line:#2a3346;--paper:#0f1420}}}}
body{{margin:0;background:var(--paper);color:var(--ink);font:17px/1.55 "Avenir Next",Avenir,-apple-system,system-ui,sans-serif}}
main{{max-width:44rem;margin:0 auto;padding:3rem 1.25rem 4rem}} h1{{font-size:2rem;margin:0}} a{{color:inherit}}
.pos{{color:var(--ink2)}} article,section{{border-top:1px solid var(--line);margin-top:2.5rem;padding-top:1.5rem}}
h2{{font-size:1.3rem;margin:0 0 .4rem}} h3{{font-size:.95rem;margin:1.2rem 0 .2rem;color:var(--ink2)}}
.lede{{font-size:1.05rem}} .skills{{color:var(--ink2);font-size:.9rem}}
</style></head><body><main>
<h1>{_e(ident.get('name'))}</h1><p class="pos">{links}</p>
{''.join(f'<p class="pos">{_e(p.get("text"))}</p>' for p in pos[:2])}
{demo}{''.join(parts)}
</main></body></html>"""


def export(cfg: Config) -> str:
    out = cfg.data_dir / "portfolio"
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(site_html(cfg), encoding="utf-8")
    return str(out / "index.html")
