"""Dashboard routes for everything after "applied" and around the search: Today, replies,
interviews and prep, companies, pay, areas, answers, learning, portfolio, system."""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from .. import (analytics, answerlib, areas, ask, bank, careers, db, discovery, equity, followup, intel, interviews, learning, notify, persona,
                ops, pay, pipeline, portfolio, prep, radar, today, variants)
from ..config import load_profile, load_variants
from ..llm import EngineError, EngineUnavailable, LimitReached, engine_label
from .. import runlog
from ..util import now_iso

log = logging.getLogger(__name__)


def _back(path: str, msg: str = "") -> RedirectResponse:
    path, hash_, frag = path.partition("#")          # the message goes before "#tab", or the server never sees it
    sep = "&" if "?" in path else "?"
    return RedirectResponse(path + (f"{sep}msg={quote(msg)}" if msg else "") + hash_ + frag, status_code=303)


def _ai_error(e: Exception) -> JSONResponse:
    if isinstance(e, EngineUnavailable):
        return JSONResponse({"message": f"The AI is not reachable: {e}"}, status_code=503)
    if isinstance(e, LimitReached):
        return JSONResponse({"message": f"AI usage limit reached: {e}"}, status_code=503)
    if isinstance(e, ValueError):
        return JSONResponse({"message": str(e)}, status_code=400)
    log.warning("AI call failed: %s", e)
    return JSONResponse({"message": "The AI call failed. Try again in a moment."}, status_code=502)


# Long AI jobs started from a page run in a thread; the page shows their state from here.
def bg_state(name: str) -> dict | None:
    return db.kv_get(f"bg:{name}")


def run_bg(name: str, fn) -> bool:
    st = bg_state(name)
    if st and st.get("state") == "running":
        return False
    db.kv_set(f"bg:{name}", {"state": "running", "at": now_iso()})

    def go():
        try:
            fn()
            db.kv_set(f"bg:{name}", {"state": "done", "at": now_iso()})
        except Exception as e:
            log.warning("background %s failed: %s", name, e)
            msg = str(e) if isinstance(e, (EngineError, ValueError)) else f"{type(e).__name__}: {e}"
            db.kv_set(f"bg:{name}", {"state": "failed", "at": now_iso(), "error": msg[:240]})
    threading.Thread(target=go, name=f"hs-{name}", daemon=True).start()
    return True


# Dashboard themes. `chrome` is the browser-bar colour on phones; `swatch` paints the settings preview.
THEMES = [
    {"key": "glass", "name": "Glassmorphism", "chrome": "#1e0f4d",
     "blurb": "Frosted cards over a deep purple-to-blue field; the freshest role glows.",
     "swatch": "linear-gradient(140deg,#150a3a,#2c1d84 42%,#1d4ed8 80%,#0ea5e9)"},
    {"key": "clay", "name": "Claymorphism", "chrome": "#e7e3ff",
     "blurb": "Soft, puffy, pressable shapes in lavender and periwinkle.",
     "swatch": "radial-gradient(circle at 70% 30%,#fff,#c4b5fd 35%,#7c3aed 80%),#e7e3ff"},
    {"key": "brutal", "name": "Neo-brutalism", "chrome": "#c7d2fe",
     "blurb": "Hard borders, offset shadows, loud blocks; urgent rows go highlighter yellow.",
     "swatch": "linear-gradient(135deg,#c7d2fe 0 55%,#fde047 55% 75%,#8b5cf6 75%)"},
    {"key": "surreal", "name": "Surrealism", "chrome": "#1e1b4b",
     "blurb": "A dreamlike night: a moon, a checkerboard horizon, drifting tilted cards.",
     "swatch": "radial-gradient(circle at 75% 25%,#fde68a 0 12%,transparent 13%),linear-gradient(180deg,#1e1b4b,#7e3fd0 70%,#e9a8f5)"},
    {"key": "y2k", "name": "Y2K", "chrome": "#e0e7ff",
     "blurb": "Chrome and candy: glossy pills, sparkle stars, bevelled cards.",
     "swatch": "linear-gradient(160deg,#e0e7ff,#c4b5fd 35%,#93c5fd 70%,#e0f2fe)"},
    {"key": "concept", "name": "Conceptual", "chrome": "#0b0b1a",
     "blurb": "Editorial and typographic; huge gradient clocks, hairline rows.",
     "swatch": "linear-gradient(90deg,#a78bfa,#60a5fa) bottom/100% 18% no-repeat,#0b0b1a"},
    {"key": "boho", "name": "Bohemian", "chrome": "#f2e6d8",
     "blurb": "Warm paper, stitched cards, plum, indigo and terracotta.",
     "swatch": "repeating-linear-gradient(90deg,#6d28d9 0 10px,#c2410c 10px 20px,#1e3a8a 20px 30px,#ca8a04 30px 40px) top/100% 22% no-repeat,#f2e6d8"},
    {"key": "wabi", "name": "Wabi-sabi", "chrome": "#efe7d9",
     "blurb": "Rice paper and ink with vermilion brush strokes and a red seal.",
     "swatch": "radial-gradient(circle at 65% 55%,transparent 30%,#b3261e 31% 38%,transparent 39%),#efe7d9"},
    {"key": "classic", "name": "Classic", "chrome": "#eef1f5",
     "blurb": "The original plain look; follows your phone's light or dark mode.",
     "swatch": "linear-gradient(90deg,#eef1f5 50%,#0f1420 50%)"},
]
THEMES_BY_KEY = {t["key"]: t for t in THEMES}
UI_DEFAULT = {"theme": "glass", "art": True, "motion": True}


def ui_settings() -> dict:
    u = {**UI_DEFAULT, **(db.kv_get("ui") or {})}
    if u["theme"] not in THEMES_BY_KEY:
        u["theme"] = UI_DEFAULT["theme"]
    return u


def _num(v) -> float | None:
    t = str(v or "").strip().lower().replace(",", "").replace("$", "")
    if not t:
        return None
    mult = 1e6 if t.endswith("m") else (1e3 if t.endswith("k") else 1)
    try:
        return float(t.rstrip("mk")) * mult
    except ValueError:
        return None


def equity_calc(params: dict, eq: dict, cfg) -> dict | None:
    """Run the right calculator for a what-if form or an offer. None when there is not enough to go on."""
    kind = params.get("kind") or ("rsu" if eq.get("stage") in ("public", "recent_ipo") else "options")
    price = _num(params.get("price")) or (eq.get("market") or {}).get("last")
    years = int(_num(params.get("vest_years")) or 4)
    cliff = int(_num(params.get("cliff")) if params.get("cliff") not in (None, "") else 12)
    out: dict = {"kind": kind, "price": price, "inputs": params}
    if kind == "rsu" and eq.get("stage") in ("public", "recent_ipo"):
        value = _num(params.get("grant_value")) or ((_num(params.get("shares")) or 0) * (price or 0))
        if not (value and price):
            return None
        res = equity.rsu_scenarios(value, price, cfg, eq.get("market") or {}, vest_years=years, cliff_months=cliff,
                                   refresh_per_year=_num(params.get("refresh")) or 0)
        out.update(res=res, chart=equity.fan_chart(res["rows"]), need=equity.needed_public(
            equity.assumptions(cfg)["target_payout"], value, price, years), grant_value=value, mode="public")
        return out
    shares, strike = _num(params.get("shares")), _num(params.get("strike")) or 0
    stage = eq.get("stage") if eq.get("stage") in ("early", "growth", "late", "ipo_filed") else (params.get("stage") or "growth")
    if not shares and _num(params.get("grant_value")) and price:
        shares = _num(params.get("grant_value")) / price
    if not (shares and price):
        return None
    res = equity.option_scenarios(shares, strike, price, stage, cfg, vest_years=years, cliff_months=cliff,
                                  kind="options" if kind == "options" else "rsu")
    out.update(res=res, chart=equity.fan_chart(res["rows"]), mode="private", stage=stage, shares=shares, strike=strike)
    return out


def register(app: FastAPI, h) -> None:
    cfg, page, engine, job_or_404 = h.cfg, h.page, h.engine, h.job_or_404
    h.tpl.env.globals.update(ui=ui_settings, THEMES=THEMES, THEMES_BY_KEY=THEMES_BY_KEY, bg_state=bg_state, CAT_TEXT=intel.CAT_TEXT, SOURCE_TEXT=intel.SOURCE_TEXT,
                             KIND_TEXT=interviews.KIND_TEXT, KIND_SHORT=interviews.KIND_SHORT, now_iso=now_iso)

    # ---- more / today -------------------------------------------------------

    @app.get("/more", response_class=HTMLResponse)
    def more_page(request: Request):
        counts = {"replies": len(radar.pending()), "interviews": len(interviews.upcoming()),
                  "suggestions": len(discovery.open_suggestions()), "offers": len(pay.offers()),
                  "careers": careers.due_count(cfg)}
        return page(request, "more.html", counts=counts)

    @app.get("/today", response_class=HTMLResponse)
    def today_page(request: Request):
        q = today.queue(cfg)
        # Today carries one inline status for what affects the next action; the rest of the page-wide alerts
        # (career bank, unreadable secrets) still show.
        return page(request, "today.html", alerts=[a for a in h.system_alerts() if a.get("kind") in ("bank", "secret")], **q)

    @app.get("/today/review", response_class=HTMLResponse)
    def review_deck(request: Request):
        q = today.queue(cfg)
        return page(request, "review.html", nav="today", cards=q["ready"])

    # ---- Reply Radar --------------------------------------------------------

    @app.get("/replies", response_class=HTMLResponse)
    def replies_page(request: Request, msg: str = ""):
        recent = db.q("SELECT e.*, j.company, j.title FROM emails e LEFT JOIN jobs j ON j.id=e.job_id "
                      "WHERE e.status<>'pending' ORDER BY e.id DESC LIMIT 40")
        apps = radar.candidates()
        return page(request, "replies.html", nav="more", pending=radar.pending(), recent=recent, apps=apps, msg=msg,
                    radar_cfg=cfg["radar"], last=db.kv_get("radar_last"), kinds=radar.KIND_TEXT,
                    outcomes=[o for o in h.tpl.env.globals["OUTCOMES"]])

    def _reply_back(back: str) -> str:
        """Replies can be handled on the Replies page or on the application itself; go back to where it was."""
        return back if back.startswith("/job/") and "//" not in back else "/replies"

    @app.post("/replies/{eid}/confirm")
    def reply_confirm(eid: int, outcome: str = Form(""), back: str = Form("")):
        try:
            job = radar.confirm(eid, outcome or None)
        except KeyError:
            raise HTTPException(404)
        return _back(_reply_back(back), f"{job['company']}: marked {job['outcome'].replace('_', ' ')}.")

    @app.post("/replies/{eid}/dismiss")
    def reply_dismiss(eid: int, back: str = Form("")):
        radar.dismiss(eid)
        return _back(_reply_back(back), "Dismissed. Nothing about the application changed.")

    @app.post("/replies/{eid}/reassign")
    def reply_reassign(eid: int, job_id: int = Form(...), back: str = Form("")):
        radar.reassign(eid, job_id)
        return _back(_reply_back(back) if not back.startswith("/job/") else f"/job/{job_id}#track",
                     "Moved to the other application. Confirm it there.")

    @app.post("/replies/paste")
    def reply_paste(text: str = Form("")):
        row = radar.paste(text, cfg, engine())
        if not row:
            return _back("/replies", "That email does not mention a company you have applied to.")
        return _back("/replies", f"Read as {radar.KIND_TEXT.get(row['kind'], row['kind'])}. Confirm it below.")

    @app.post("/replies/poll")
    def reply_poll():
        if not cfg["radar"].get("enabled"):
            return _back("/replies", "Reply Radar is off. Set radar.enabled and the mailbox in config.yaml.")
        run_bg("radar", lambda: radar.poll(cfg, engine()))
        return _back("/replies", "Checking the mailbox now.")

    # ---- follow-ups ---------------------------------------------------------

    @app.post("/job/{job_id}/followup/draft")
    def fu_draft(job_id: int):
        job_or_404(job_id)
        db.enqueue("followup", job_id, priority=300)
        return _back(f"/job/{job_id}#followup", "Drafting a follow-up; it appears here in about 20 seconds.")

    @app.post("/job/{job_id}/followup/{action}")
    def fu_action(job_id: int, action: str, days: str = Form(""), back: str = Form("")):
        job_or_404(job_id)
        if action == "sent":
            followup.mark_sent(job_id, cfg)
        elif action == "snooze":
            followup.snooze(job_id, cfg, int(days) if days.isdigit() else None)
        elif action == "stop":
            followup.give_up(job_id)
        else:
            raise HTTPException(404)
        return _back(back if back.startswith("/") else f"/job/{job_id}")

    # ---- interviews, calendar, prep ------------------------------------------

    @app.get("/interviews", response_class=HTMLResponse)
    def interviews_page(request: Request):
        up, past = interviews.upcoming(), interviews.recent()
        for i in up + past:
            i["when"] = interviews.local_text(i["starts_at"], i.get("tz"), cfg)
        base = (cfg["dashboard"].get("public_url") or "").rstrip("/")
        feed = f"{base}/cal/{interviews.feed_token()}.ics"
        return page(request, "interviews.html", nav="more", upcoming=up, past=past, feed=feed,
                    webcal=feed.replace("https://", "webcal://").replace("http://", "webcal://"))

    @app.post("/interviews/feed/rotate")
    def feed_rotate():
        interviews.rotate_token()
        return _back("/interviews")

    @app.get("/cal/{token}.ics")
    def calendar_feed(token: str):
        import hmac
        if not hmac.compare_digest(token, interviews.feed_token()):
            raise HTTPException(404)
        return Response(interviews.ics(cfg), media_type="text/calendar; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.post("/job/{job_id}/interviews")
    def iv_add(job_id: int, starts: str = Form(...), tz: str = Form(""), minutes: str = Form("45"),
               kind: str = Form("other"), with_whom: str = Form(""), place: str = Form(""), notes: str = Form("")):
        job_or_404(job_id)
        try:
            interviews.add(job_id, starts, cfg, tz=tz, minutes=int(minutes or 45), kind=kind, with_whom=with_whom,
                           place=place, notes=notes)
        except ValueError:
            raise HTTPException(400, "Use the date and time picker")
        return _back(f"/job/{job_id}/prep", "Interview saved. A prep sheet is being drafted.")

    @app.post("/interviews/{iid}/debrief")
    def iv_debrief(iid: int, debrief: str = Form(""), asked: str = Form(""), rating: str = Form("")):
        i = interviews.get(iid) or {}
        if not i:
            raise HTTPException(404)
        interviews.save_debrief(iid, debrief, asked.splitlines(), int(rating) if rating.isdigit() else None)
        return _back(f"/job/{i['job_id']}/prep#iv{iid}", "Debrief saved.")

    @app.post("/interviews/{iid}/delete")
    def iv_delete(iid: int):
        i = interviews.get(iid) or {}
        interviews.delete(iid)
        return _back(f"/job/{i.get('job_id')}/prep" if i else "/interviews")

    @app.post("/interviews/{iid}/thanks")
    def iv_thanks(iid: int):
        try:
            d = prep.thanks(iid, engine(), cfg)
        except KeyError:
            raise HTTPException(404)
        except Exception as e:
            return _ai_error(e)
        return {"ok": True, "draft": d["payload"], "flags": d.get("flags") or []}

    @app.get("/job/{job_id}/prep", response_class=HTMLResponse)
    def prep_page(request: Request, job_id: int, msg: str = ""):
        job = job_or_404(job_id)
        profile = load_profile(cfg)
        ivs = interviews.for_job(job_id)
        for i in ivs:
            i["when"] = interviews.local_text(i["starts_at"], i.get("tz"), cfg)
        p = prep.latest(job_id)
        thanks = {(d.get("payload") or {}).get("interview_id"): d for d in
                  db.q("SELECT * FROM drafts WHERE job_id=? AND kind='thanks' ORDER BY id", (job_id,))}
        mocks = db.q("SELECT * FROM drafts WHERE job_id=? AND kind='mock' ORDER BY id DESC LIMIT 5", (job_id,))
        idx = bank.index(profile)
        return page(request, "prep.html", nav="more", job=job, prep=p, interviews=ivs, thanks=thanks, mocks=mocks,
                    stories=prep.stories(), idx=idx, msg=msg, kinds=interviews.KINDS, zones=interviews.zones(cfg), mode_labels=persona.mock_labels(cfg),
                    default_tz=interviews.zones(cfg)[0], modes=prep.mock_modes(cfg),
                    working=bool(db.scalar("SELECT id FROM tasks WHERE kind='prep' AND job_id=? AND status IN ('queued','running')",
                                           (job_id,))),
                    card=intel.card(job["company"], cfg))

    @app.post("/job/{job_id}/prep/build")
    def prep_build(job_id: int):
        job_or_404(job_id)
        iid = db.scalar("SELECT id FROM interviews WHERE job_id=? ORDER BY starts_at DESC LIMIT 1", (job_id,))
        db.enqueue("prep", job_id, priority=300, payload={"interview_id": iid})
        return _back(f"/job/{job_id}/prep", "Drafting a prep sheet; about a minute.")

    @app.post("/job/{job_id}/mock")
    def mock(job_id: int, payload: dict = Body(...)):
        job_or_404(job_id)
        try:
            return prep.mock_turn(job_id, str(payload.get("mode") or ""), payload.get("thread") or [], engine(), cfg)
        except Exception as e:
            return _ai_error(e)

    # ---- story bank ------------------------------------------------------------

    @app.get("/stories", response_class=HTMLResponse)
    def stories_page(request: Request, msg: str = ""):
        return page(request, "stories.html", nav="more", stories=prep.stories(), idx=bank.index(load_profile(cfg)),
                    msg=msg, state=bg_state("stories"))

    @app.post("/stories/build")
    def stories_build(focus: str = Form("")):
        started = run_bg("stories", lambda: prep.build_stories(engine(), cfg, focus.strip()))
        return _back("/stories", "Writing stories from your career bank; about a minute." if started else "Already working.")

    @app.post("/stories/{sid}/edit")
    def story_edit(sid: int, title: str = Form(""), situation: str = Form(""), task: str = Form(""),
                   action: str = Form(""), result: str = Form("")):
        try:
            prep.edit_story(sid, {"title": title, "situation": situation, "task": task, "action": action,
                                  "result": result}, cfg)
        except KeyError:
            raise HTTPException(404)
        return _back(f"/stories#s{sid}", "Saved.")

    @app.post("/stories/{sid}/delete")
    def story_delete(sid: int):
        prep.delete_story(sid)
        return _back("/stories")

    # ---- companies -------------------------------------------------------------

    @app.get("/companies", response_class=HTMLResponse)
    def companies_page(request: Request, q: str = ""):
        names = intel.companies_in_play()
        if q.strip():
            names = [n for n in names if q.strip().lower() in n.lower()]
        cards = [intel.card(n, cfg) for n in names[:80]]
        for c in cards:
            c["eq"] = equity.assess(c["company"], cfg)
        return page(request, "companies.html", nav="more", cards=cards, q=q, STAGE_TEXT=equity.STAGE_TEXT)

    def company_name(key: str) -> str:
        row = db.q1("SELECT company FROM company_intel WHERE key=?", (key,))
        if row:
            return row["company"]
        hit = db.q1("SELECT company FROM jobs WHERE LOWER(company)=? LIMIT 1", (key,))
        if hit:
            return hit["company"]
        raise HTTPException(404, "Unknown company")

    @app.get("/company/{key}", response_class=HTMLResponse)
    def company_page(request: Request, key: str, msg: str = ""):
        name = company_name(key)
        jobs = db.q("SELECT * FROM jobs WHERE company=? AND status<>'filtered' ORDER BY id DESC LIMIT 30", (name,))
        eq = equity.assess(name, cfg)
        params = dict(request.query_params)
        calc = equity_calc(params, eq, cfg) if any(params.get(k) for k in ("grant_value", "shares")) else None
        return page(request, "company.html", nav="more", c=intel.card(name, cfg), jobs=jobs, msg=msg,
                    state=bg_state(f"intel:{intel.key(name)}"), cats=intel.CATEGORIES, eq=eq, calc=calc,
                    params=params, eqstate=bg_state(f"equity:{intel.key(name)}"), assume=equity.assumptions(cfg),
                    av=bool((cfg.get("equity") or {}).get("alphavantage_key")))

    @app.post("/company/{key}/equity/refresh")
    def equity_refresh(key: str):
        name = company_name(key)
        run_bg(f"equity:{intel.key(name)}", lambda: equity.refresh(name, cfg, engine(), force=True))
        return _back(f"/company/{quote(key)}#equity", "Checking SEC filings, funding and prices; about 20 seconds.")

    @app.post("/company/{key}/equity/paste")
    def equity_paste(key: str, text: str = Form("")):
        name = company_name(key)
        if len(text.strip()) < 60:
            return _back(f"/company/{quote(key)}#equity", "Paste the text of a funding page or news story first.")
        try:
            equity.save_funding(name, equity.recall_funding(name, engine(), cfg, pasted=text))
        except EngineError as e:
            return _back(f"/company/{quote(key)}#equity", f"Could not read it: {e}")
        return _back(f"/company/{quote(key)}#equity", "Funding details saved.")

    @app.post("/company/{key}/equity/market")
    def equity_market(key: str, ticker: str = Form(""), price: str = Form("")):
        name = company_name(key)
        equity.set_market(name, ticker, _num(price))
        return _back(f"/company/{quote(key)}#equity", "Saved.")

    @app.post("/company/{key}/refresh")
    def company_refresh(key: str):
        name = company_name(key)
        run_bg(f"intel:{intel.key(name)}", lambda: intel.refresh(name, cfg, engine(), force=True))
        return _back(f"/company/{quote(key)}", "Looking it up: DNS and news in seconds, AI recall in about 20.")

    @app.post("/company/{key}/fact")
    def company_fact(key: str, category: str = Form(...), value: str = Form(""), note: str = Form("")):
        name = company_name(key)
        if value.strip():
            intel.add_fact(name, category, value, note)
        else:
            intel.remove_fact(name, category)
        return _back(f"/company/{quote(key)}", "Saved.")

    @app.post("/company/{key}/domain")
    def company_domain(key: str, domain: str = Form("")):
        name = company_name(key)
        intel.set_domain(name, domain)
        intel.refresh(name, cfg, None, parts=("dns",), force=True)
        return _back(f"/company/{quote(key)}", "Domain saved and DNS checked.")

    @app.post("/company/{key}/glassdoor")
    def company_glassdoor(key: str, text: str = Form("")):
        name = company_name(key)
        try:
            intel.parse_glassdoor(name, text, engine(), cfg)
        except ValueError as e:
            return _back(f"/company/{quote(key)}#glassdoor", str(e))
        except EngineError as e:
            return _back(f"/company/{quote(key)}#glassdoor", f"Could not read it: {e}")
        return _back(f"/company/{quote(key)}#glassdoor", "Glassdoor notes saved.")

    @app.post("/company/{key}/glassdoor/clear")
    def company_glassdoor_clear(key: str):
        intel.clear_glassdoor(company_name(key))
        return _back(f"/company/{quote(key)}#glassdoor")

    # ---- insights extras -----------------------------------------------------------

    @app.post("/insights/accept")
    def insights_accept(setting: str = Form(...), value: str = Form(...)):
        from ..config import ConfigGuard
        try:
            plan = analytics.accept(cfg, setting, int(value))
        except ConfigGuard as e:
            return _back("/insights", f"Not changed: {e}.")
        except (KeyError, ValueError):
            raise HTTPException(400)
        return _back("/insights", f"{setting} changed from {plan['from']} to {plan['to']}.")

    @app.get("/job/{job_id}/diff", response_class=HTMLResponse)
    def packet_diff(request: Request, job_id: int, a: int = 0, b: int = 0):
        job = job_or_404(job_id)
        ps = {p["version"]: p for p in db.packets(job_id)}
        if len(ps) < 2:
            return _back(f"/job/{job_id}")
        b = b or max(ps)
        a = a or max(v for v in ps if v < b)
        if a not in ps or b not in ps:
            raise HTTPException(404)
        return page(request, "diff.html", nav="inbox", job=job, a=a, b=b, versions=sorted(ps),
                    lines=variants.diff(ps[a], ps[b], load_profile(cfg)))

    # ---- answer library ---------------------------------------------------------------

    @app.get("/answers", response_class=HTMLResponse)
    def answers_page(request: Request, q: str = ""):
        return page(request, "answers.html", nav="more", rows=answerlib.all_rows(q), q=q)

    @app.get("/answers/export.md")
    def answers_export():
        return PlainTextResponse(answerlib.markdown(), media_type="text/markdown; charset=utf-8",
                                 headers={"Content-Disposition": "attachment; filename=application-answers.md"})

    @app.post("/answers/{aid}/edit")
    def answer_edit(aid: int, answer: str = Form(...)):
        answerlib.update(aid, answer)
        return _back(f"/answers#a{aid}")

    @app.post("/answers/{aid}/delete")
    def answer_delete(aid: int):
        answerlib.delete(aid)
        return _back("/answers")

    @app.post("/job/{job_id}/answers/save")
    def answer_save(job_id: int, qid: str = Form(...)):
        job = job_or_404(job_id)
        a = ((db.latest_packet(job_id) or {}).get("answers") or {}).get(qid)
        if a and a.get("answer"):
            answerlib.add(a.get("label", ""), a["answer"], job_id, job["company"], a.get("source_ids"))
        return _back(f"/job/{job_id}/apply#answers", "Saved to your answer library.")

    # ---- sources: discovery -------------------------------------------------------------

    @app.post("/sources/suggest")
    def suggest(how: str = Form("seed")):
        if how == "ai":
            run_bg("discover", lambda: discovery.from_ai(cfg, engine()))
            return _back("/sources#suggestions", "Asking the AI for employers and job boards; about 30 seconds. Refresh to see them.")
        n = discovery.from_seed(cfg) + discovery.from_history(cfg)
        return _back("/sources#suggestions", f"{n} new suggestion{'s' if n != 1 else ''}.")

    @app.post("/suggestions/{sid}/accept")
    def suggestion_accept(sid: int, tier: str = Form("normal")):
        from ..config import ConfigGuard
        try:
            msg = discovery.accept(sid, cfg, tier if tier in ("hot", "normal", "slow") else "normal")
        except KeyError:
            raise HTTPException(404)
        except ConfigGuard as e:
            msg = f"Not added: {e}."
        return _back("/sources#suggestions", msg)

    @app.post("/suggestions/{sid}/dismiss")
    def suggestion_dismiss(sid: int):
        discovery.dismiss(sid)
        return _back("/sources#suggestions")

    @app.post("/sources/jobboards/{sid}/remove")
    def jobboard_remove(sid: int):
        discovery.drop_board(sid)
        return _back("/sources#jobboards", "Taken off your job boards list.")

    @app.post("/sources/remove")
    def source_remove(name: str = Form(...)):
        discovery.remove_company(name, cfg)
        return _back("/sources", f"Stopped watching {name}.")

    # ---- careers pages: companies with no readable job board ---------------------------------

    @app.get("/careers", response_class=HTMLResponse)
    def careers_page(request: Request, msg: str = ""):
        return page(request, "careers.html", nav="more", msg=msg, run=bg_state("careers"),
                    look_days=cfg["careers"].get("look_every_days", 3),
                    recheck_days=cfg["careers"].get("recheck_days", 7),
                    page_minutes=cfg["scan"].get("page_min_minutes", 20), **careers.overview(cfg))

    @app.post("/careers/check")
    def careers_check(name: str = Form("")):
        """Look again for a board or a readable page: one company, or everyone still on the list."""
        only = [name] if name.strip() else None

        def go():
            res = careers.run(cfg, only=only, force=bool(only))
            n, held = len(res["applied"]), sum(1 for c in res["plan"]["changes"] if not c["auto"])
            db.kv_set("careers_last", {"at": now_iso(), "applied": res["applied"], "held": res["held"],
                                       "checked": len(res["findings"]), "needs_ok": held, "attached": n})
        started = run_bg("careers", go)
        who = name.strip() or "every company on this list"
        return _back("/careers", f"Checking {who} now; this takes a minute or two. The page updates itself."
                     if started else "A check is already running.")

    @app.post("/careers/attach")
    def careers_attach(name: str = Form(...)):
        """The person's OK for a board found on another company's site, or for a run held by the bound."""
        from ..config import ConfigGuard
        ck = db.q1("SELECT * FROM career_checks WHERE company=?", (name,))
        if not ck or not ck.get("source") or not ck.get("board"):
            raise HTTPException(404, "Nothing was found for that company")
        try:
            msg = careers.attach(cfg, name, ck["source"], ck["board"])
        except ConfigGuard as e:
            msg = f"Not changed: {e}."
        return _back("/careers", msg)

    @app.post("/careers/attach-all")
    def careers_attach_all():
        from ..config import ConfigGuard
        held = db.kv_get("careers_held") or {}
        done = 0
        for c in held.get("changes") or []:
            try:
                careers.attach(cfg, c["company"], c["source"], c["board"])
                done += 1
            except ConfigGuard as e:
                log.warning("careers: %s not attached: %s", c.get("company"), e)
        db.kv_del("careers_held")
        return _back("/careers", f"{done} compan{'ies are' if done != 1 else 'y is'} now read automatically.")

    @app.post("/careers/dismiss")
    def careers_dismiss(name: str = Form(...)):
        """Not this one: leave the company on the look-yourself list."""
        db.x("UPDATE career_checks SET held=0, kind='nothing', source=NULL, board=NULL, covered_by='', "
             "detail='you chose to check this one yourself' WHERE company=?", (name,))
        return _back("/careers")

    @app.post("/careers/looked")
    def careers_looked(name: str = Form(...), back: str = Form("/careers")):
        careers.looked(name)
        return _back(back if back.startswith("/") else "/careers")

    @app.post("/careers/url")
    def careers_url(name: str = Form(...), url: str = Form(...)):
        """A better careers link from the person: save it and look at it straight away."""
        from ..config import load_companies, save_companies
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            return _back("/careers", "That needs to be a full web address, starting with https://")
        comps = load_companies(cfg)
        hit = next((c for c in comps if c["name"] == name), None)
        if not hit or (hit.get("source") and hit.get("board")):
            raise HTTPException(404)
        hit["careers_url"] = url
        save_companies(cfg, comps)
        run_bg("careers", lambda: careers.run(cfg, only=[name], force=True))
        return _back("/careers", f"Saved. Looking at {name}'s new link now; the page updates itself.")

    @app.post("/careers/manual")
    def careers_manual(name: str = Form(...)):
        from ..config import ConfigGuard
        try:
            msg = careers.detach(cfg, name)
        except ConfigGuard as e:
            msg = f"Not changed: {e}."
        return _back("/careers", msg)

    @app.post("/careers/remove")
    def careers_remove(name: str = Form(...)):
        discovery.remove_company(name, cfg)
        db.x("DELETE FROM career_checks WHERE company=?", (name,))
        return _back("/careers", f"Stopped watching {name}.")

    @app.get("/careers/state")
    def careers_state():
        return {"run": bg_state("careers")}

    # ---- areas, pay, offers -------------------------------------------------------------

    @app.get("/areas", response_class=HTMLResponse)
    def areas_page(request: Request):
        from ..config import load_areas
        a = load_areas(cfg)
        return page(request, "areas.html", nav="more", rows=areas.comparison(cfg), criteria=a.get("criteria") or [],
                    home=a.get("home"))

    @app.get("/pay", response_class=HTMLResponse)
    def pay_page(request: Request, msg: str = "", job_id: int | None = None):
        jobs = db.q("SELECT id, company, title FROM jobs WHERE status IN ('applied','approved','filled') "
                    "ORDER BY applied_at DESC LIMIT 60")
        from ..config import load_areas
        pre = next(({"job_id": j["id"], "company": j["company"], "title": j["title"]} for j in jobs if j["id"] == job_id), {})
        return page(request, "pay.html", nav="more", market=pay.market(cfg), offers=pay.compare(cfg), jobs=jobs, pre=pre,
                    msg=msg, sal=cfg["search"]["salary"], area_names=list((load_areas(cfg).get("areas") or {}).keys()))

    @app.post("/pay/offer")
    async def offer_save(request: Request):
        form = dict(await request.form())
        try:
            oid = pay.save_offer(form, int(form["id"]) if str(form.get("id") or "").isdigit() else None)
        except ValueError as e:
            return _back("/pay#offers", str(e))
        return _back(f"/pay/offer/{oid}", "Offer saved.")

    @app.get("/pay/offer/{oid}", response_class=HTMLResponse)
    def offer_page(request: Request, oid: int, msg: str = ""):
        o = next((x for x in pay.compare(cfg) if x["id"] == oid), None)
        if not o:
            raise HTTPException(404)
        from ..config import load_areas
        eq = equity.assess(o["company"], cfg)
        params = {"kind": o.get("eq_type") or "", "shares": o.get("eq_shares") or "", "strike": o.get("eq_strike") or "",
                  "price": o.get("eq_price") or "", "vest_years": o.get("eq_vest_years") or "",
                  "cliff": o.get("eq_cliff_months") if o.get("eq_cliff_months") is not None else "",
                  "grant_value": (o.get("equity_year") or 0) * (o.get("eq_vest_years") or 4) or "",
                  "refresh": o.get("eq_refresh_year") or ""}
        calc = equity_calc(params, eq, cfg) if (params["shares"] or params["grant_value"]) else None
        return page(request, "offer.html", nav="more", o=o, brief=pay.latest_brief(oid), msg=msg, eq=eq, calc=calc,
                    assume=equity.assumptions(cfg),
                    state=bg_state(f"negotiate:{oid}"), idx=bank.index(load_profile(cfg)),
                    area_names=list((load_areas(cfg).get("areas") or {}).keys()))

    @app.post("/pay/offer/{oid}/brief")
    def offer_brief(oid: int):
        run_bg(f"negotiate:{oid}", lambda: pay.negotiate(oid, engine(), cfg))
        return _back(f"/pay/offer/{oid}", "Writing a negotiation brief; about a minute.")

    @app.post("/pay/offer/{oid}/delete")
    def offer_delete(oid: int):
        pay.delete_offer(oid)
        return _back("/pay#offers")

    # ---- learning -----------------------------------------------------------------------

    @app.get("/learn", response_class=HTMLResponse)
    def learn_page(request: Request, msg: str = ""):
        return page(request, "learn.html", nav="more", items=learning.items(), candidates=learning.candidates(),
                    trend=learning.trend()[-90:], msg=msg, state=bg_state("learn"))

    @app.post("/learn/plan")
    def learn_plan(term: str = Form(...)):
        started = run_bg("learn", lambda: learning.plan(term.strip(), engine(), cfg))
        return _back("/learn", f"Making a plan for {term}; about 30 seconds." if started else "Already working on one.")

    @app.post("/learn/cert")
    def learn_cert(name: str = Form(...), target_date: str = Form(""), notes: str = Form("")):
        learning.add_cert(name, target_date, notes)
        return _back("/learn")

    @app.post("/learn/{item_id}/update")
    def learn_update(item_id: int, status: str = Form(""), progress: str = Form(""), notes: str = Form(None),
                     target_date: str = Form(None)):
        it = learning.update(item_id, status or None, int(progress) if progress.isdigit() else None, notes, target_date)
        msg = ""
        if status == "done" and it.get("kind") == "skill":
            msg = "Done. Tell the career bank what you did: the Gaps page has it ready."
            from .. import gaps
            gaps.reopen(it["term"])
        return _back(f"/learn#l{item_id}", msg)

    @app.post("/learn/{item_id}/delete")
    def learn_delete(item_id: int):
        learning.delete(item_id)
        return _back("/learn")

    # ---- portfolio ----------------------------------------------------------------------

    @app.get("/portfolio", response_class=HTMLResponse)
    def portfolio_page(request: Request, msg: str = ""):
        profile = load_profile(cfg)
        entries = [{"id": b["id"], "text": b["text"], "job": e.get("employer")}
                   for e in bank.experiences(profile) for b in e.get("bullets") or []]
        return page(request, "portfolio.html", nav="more", cases=portfolio.cases(), entries=entries,
                    checklist=portfolio.DEMO_CHECKLIST, ticks=portfolio.checklist(), pf=cfg.get("portfolio") or {},
                    msg=msg, state=bg_state("case"), idx=bank.index(profile))

    @app.post("/portfolio/case")
    async def portfolio_case(request: Request):
        form = await request.form()
        ids = form.getlist("ids")
        angle = str(form.get("angle") or "")
        if not ids:
            return _back("/portfolio", "Tick at least one career-bank entry.")
        run_bg("case", lambda: portfolio.generate(list(ids), angle, engine(), cfg))
        return _back("/portfolio", "Writing a case study; about a minute.")

    @app.post("/portfolio/case/{cid}/edit")
    async def portfolio_edit(request: Request, cid: int):
        form = await request.form()
        body = {k: str(form.get(k) or "").strip() for k in ("summary", "context", "problem", "outcome")}
        body["approach"] = [x.strip() for x in str(form.get("approach") or "").splitlines() if x.strip()]
        body["skills"] = [x.strip() for x in str(form.get("skills") or "").split(",") if x.strip()]
        portfolio.edit(cid, str(form.get("title") or ""), body, cfg, published=bool(form.get("published")))
        return _back(f"/portfolio#c{cid}", "Saved.")

    @app.post("/portfolio/case/{cid}/delete")
    def portfolio_delete(cid: int):
        portfolio.delete(cid)
        return _back("/portfolio")

    @app.post("/portfolio/tick")
    def portfolio_tick(item: str = Form(...), done: str = Form("")):
        portfolio.tick(item, bool(done))
        return {"ok": True}

    @app.get("/portfolio/preview", response_class=HTMLResponse)
    def portfolio_preview():
        return HTMLResponse(portfolio.site_html(cfg))

    @app.post("/portfolio/export")
    def portfolio_export():
        path = portfolio.export(cfg)
        return _back("/portfolio", f"Written to {path}. Upload that file wherever you host your site.")

    # ---- Ask Claude -----------------------------------------------------------------------

    @app.get("/ask", response_class=HTMLResponse)
    def ask_page(request: Request, c: int = 0):
        chat = ask.get(c) if c else ask.latest_for(None)
        return page(request, "ask.html", nav="more", chat=chat, chats=ask.recent(), quick=ask.QUICK_GENERAL)

    @app.post("/ask/send")
    def ask_send(payload: dict = Body(...)):
        job_id = int(payload.get("job_id") or 0) or None
        chat_id = int(payload.get("chat_id") or 0)
        if job_id:
            job_or_404(job_id)
        chat = ask.get(chat_id) if chat_id else None
        if not chat or (chat.get("job_id") or None) != job_id:
            chat_id = ask.create(job_id)
        try:
            t = ask.turn(chat_id, str(payload.get("question") or ""), engine(), cfg, deep=bool(payload.get("deep")))
        except Exception as e:
            return _ai_error(e)
        return {"chat_id": chat_id, "index": len(ask.get(chat_id)["thread"]) - 1, "turn": t}

    @app.post("/ask/new")
    def ask_new(job_id: str = Form("")):
        jid = int(job_id) if job_id.isdigit() else None
        cid = ask.create(jid)
        return _back(f"/job/{jid}#ask" if jid else f"/ask?c={cid}")

    @app.post("/ask/{chat_id}/delete")
    def ask_delete(chat_id: int):
        chat = ask.get(chat_id)
        ask.delete(chat_id)
        return _back(f"/job/{chat['job_id']}#ask" if chat and chat.get("job_id") else "/ask")

    @app.post("/ask/{chat_id}/save")
    def ask_save(chat_id: int, index: int = Form(...)):
        try:
            saved = ask.save_to_library(chat_id, index)
        except (KeyError, IndexError, TypeError):
            raise HTTPException(404)
        return {"ok": True, "saved": saved}

    # ---- settings -----------------------------------------------------------------------

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, msg: str = ""):
        return page(request, "settings.html", nav="more", msg=msg, current=ui_settings(), caps=capabilities())

    def capabilities() -> list[dict]:
        """Watching, drafting, exporting and prefilling are separate things Headstart can do; each says whether it
        is working here and what it needs."""
        from .. import browser
        boards = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1") or 0
        failing = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND failures>=3") or 0
        ai_on = (cfg.get("ai") or {}).get("engine") not in (None, "", "none")
        b = browser.status(cfg)
        push = bool(cfg["notify"]["ntfy"].get("topic"))
        return [
            {"name": "Watching", "on": boards > 0,
             "text": (f"{boards} board{'s' if boards != 1 else ''} watched" + (f", {failing} need a manual check" if failing else "")
                      + ("; pushes to your phone" if push else "; no phone pushes")) if boards else
                     "No board watched yet. Roles you add by hand still work.",
             "needs": "Nothing else: no AI or phone needed.", "href": "/jobs/watchlist", "link": "Watchlist"},
            {"name": "Drafting", "on": ai_on,
             "text": f"{engine_label(cfg)} scores roles, drafts packets and checks every line" if ai_on else
                     "Off: no AI connected. Apply with the manual kit and your own resume.",
             "needs": "An AI connection.", "href": "/setup/ai", "link": "AI connection"},
            {"name": "Exporting", "on": True,
             "text": "Word files always; PDFs " + ("too" if b.get("ready") else "need a browser Headstart can drive"),
             "needs": "Word: nothing. PDF: " + b.get("detail", "a browser") + ".", "href": "/system", "link": "System"},
            {"name": "Prefilling", "on": bool(b.get("ready")),
             "text": "Types contact details (and drafted answers on Greenhouse, Lever and Ashby) into the employer's form "
                     "after you press Fill; you check and submit" if b.get("ready") else
                     "Unavailable here: use the manual kit (copy and upload yourself).",
             "needs": "An approved packet and a browser.", "href": "/system", "link": "System"},
        ]

    @app.post("/settings/ui")
    async def settings_ui(request: Request):
        form = await request.form()
        u = ui_settings()
        if form.get("theme") in THEMES_BY_KEY:
            u["theme"] = form["theme"]
        if "art" in form or "motion" in form or form.get("toggles"):
            u["art"] = bool(form.get("art"))
            u["motion"] = bool(form.get("motion"))
        db.kv_set("ui", u)
        if request.headers.get("accept", "").startswith("application/json"):
            return {"ok": True, **u}
        return _back("/settings", f"Theme set to {THEMES_BY_KEY[u['theme']]['name']}.")

    # ---- system -------------------------------------------------------------------------

    @app.get("/system", response_class=HTMLResponse)
    def system_page(request: Request, msg: str = ""):
        d = cfg["dashboard"]
        nt = cfg["notify"]["ntfy"]
        checks = [
            ("Dashboard password", bool(d.get("password")), "set" if d.get("password") else "not set"),
            ("Two-step sign-in code", bool(d.get("totp_secret")),
             "on" if d.get("totp_secret") else "off: run `headstart security totp` on the Headstart computer to turn it on"),
            ("HTTPS", bool(d.get("ssl_certfile")), "on" if d.get("ssl_certfile") else
             "off: fine on your home network; for Tailscale, `tailscale cert` and dashboard.ssl_certfile"),
            ("Networks allowed", True, ", ".join(d.get("allowed_networks") or []) or "any"),
            ("Phone push privacy", bool(nt.get("token")) or "ntfy.sh" not in (nt.get("server") or ""),
             "access token set" if nt.get("token") else
             "public ntfy.sh topic with no token: anyone who learns the topic name can read your pushes"),
            ("File permissions", not ops.loose_permissions(cfg),
             "private" if not ops.loose_permissions(cfg) else "readable by other users: " + ", ".join(ops.loose_permissions(cfg))),
        ]
        hb = ops.heartbeat_age_minutes(cfg)
        from .. import browser
        return page(request, "system.html", nav="more", checks=checks, browser=browser.status(cfg), backups=ops.list_backups(cfg)[:10],
                    last_backup=db.kv_get("last_backup"), heartbeat=hb, msg=msg, backup_dir=str(ops.backup_dir(cfg)),
                    variant_problems=variants.problems(cfg), variants=load_variants(cfg),
                    tier_log=list(reversed(db.kv_get("tier_log") or []))[:20], tier_held=db.kv_get("tier_held"), ops_cfg=cfg["ops"],
                    periodic={k: db.kv_get(f"periodic:{k}") for k in ("reminders", "radar", "followups", "intel", "ghosts",
                                                                       "tiers", "dead_boards", "backup", "weekly")},
                    queue=db.queue_health(), stuck=pipeline.stuck(), outbox=notify.outbox_health(),
                    **access_context(request))

    def access_context(request: Request) -> dict:
        from .. import access
        import hashlib
        token = request.cookies.get("hs_session")
        nt, radar = cfg["notify"]["ntfy"], cfg.get("radar") or {}
        return {"remote": access.remote_status(cfg),
                "devices": access.sessions(hashlib.sha256(token.encode()).hexdigest() if token else None),
                "has_password": bool(cfg["dashboard"].get("password")), "imports": access.imported_text(),
                "push_on": bool(nt.get("topic")), "push_server": (nt.get("server") or "https://ntfy.sh").split("//")[-1],
                "radar_on": bool(radar.get("enabled")), "radar_ai": bool(radar.get("use_ai", True))}

    @app.post("/system/recover")
    def system_recover():
        got = db.reconcile_tasks()
        moved = pipeline.reconcile(cfg)
        for j in pipeline.stuck(minutes=0):          # still idle in a working step: start that step over
            kind = {"triage": "triage", "scoring": "score", "drafting": "draft"}.get(j["stage"])
            if kind:
                db.enqueue(kind, j["id"], priority=300)
                moved += 1
        return _back("/system#queue", f"Picked up {got['requeued'] + moved} step(s) again"
                     + (f"; {got['failed']} gave up after repeated interruptions" if got["failed"] else "") + ".")

    # ---- log ----------------------------------------------------------------------------

    @app.get("/log", response_class=HTMLResponse)
    def log_page(request: Request):
        return page(request, "log.html", nav="more", **runlog.page_data(cfg))

    @app.get("/log/live", response_class=HTMLResponse)
    def log_live(request: Request):
        d = runlog.live_data(cfg)
        d.pop("_shared", None)
        return h.tpl.TemplateResponse(request, "_log_live.html", d)

    @app.get("/system/diagnostics")
    def system_diagnostics():
        from .. import diagnostics
        from datetime import datetime
        data = diagnostics.bundle(cfg)
        name = f"headstart-diagnostics-{datetime.now():%Y%m%d-%H%M}.zip"
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/system/backup")
    def system_backup():
        try:
            path = ops.backup(cfg)
        except Exception as e:
            return _back("/system", f"Backup failed: {e}")
        return _back("/system", f"Backed up to {Path(path).name}.")

    @app.post("/system/browser")
    def system_browser():
        from .. import browser
        if browser.start_install():
            return _back("/system", "Downloading Chromium. This takes a few minutes; this page updates when it is done.")
        return _back("/system", "A download is already running, or this copy of Headstart does not download browsers.")

    @app.get("/system/browser/state")
    def system_browser_state():
        from .. import browser
        st = browser.status(cfg)
        return {"running": st["job"]["state"] == "running", "state": st["job"]["state"]}

    @app.post("/system/fix-permissions")
    def system_fix():
        fixed = ops.fix_permissions(cfg)
        return _back("/system", ("Made private: " + ", ".join(fixed)) if fixed else "Nothing to fix.")
