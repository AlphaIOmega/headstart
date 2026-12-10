"""The dashboard. Mostly opened from a push notification, on a phone."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import answerlib, approval, bank, db, gaps, jobsview, notify, onboarding, persona, pipeline, render, scoring, security, sources, tailor, truth
from ..llm import PROVIDERS, EngineError, EngineUnavailable, LimitReached, build_engine, engine_label, provider
from ..config import (Config, append_guidance, apply_overrides, load_answers, load_companies, load_profile,
                      save_companies)
from ..util import age_minutes, humanize_minutes, iso_in, median, minutes_between, money, now_iso

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
COOKIE = "hs_session"
OPEN_PATHS = ("/login", "/static/", "/health", "/cal/", "/setup/enter")
# Pages that stay reachable while Setup is unfinished; every other page sends the person to the wizard.
# /job/ is here so the sample packet from Setup's trial run can be opened before Setup is finished.
SETUP_FREE = ("/setup", "/login", "/logout", "/static/", "/health", "/cal/", "/settings", "/system", "/log", "/job/")

STAGE_TEXT = {
    "triage": "reading the posting", "scoring": "scoring fit", "drafting": "drafting packet",
    "checking facts": "checking facts", "rendering": "building files", "scored": "scored",
    "error": "needs a retry", "waiting for career bank": "waiting for career bank",
}
OUTCOMES = ("responded", "screen", "interview", "offer", "rejected", "withdrawn", "no_response")


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def age_class(ts) -> str:
    m = age_minutes(ts)
    if m is None:
        return "stale"
    return "fresh" if m < 180 else ("warm" if m < 1440 else "stale")


def clock(ts) -> str:
    return humanize_minutes(age_minutes(ts)) if ts else "–"


def ago(ts) -> str:
    """'3d ago', 'just now', or 'at an unknown time': a whole phrase, so no template writes 'now ago'."""
    m = age_minutes(ts) if ts else None
    if m is None:
        return "at an unknown time"
    return "just now" if m < 1 else humanize_minutes(m) + " ago"


def localtime(ts) -> str:
    """A stored time as the person's local date, with the time when it carries one: 'Dec 9, 2:30 PM'."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts)[:10]
    if dt.tzinfo is None:
        dt = dt.astimezone()
    dt = dt.astimezone()
    day = f"{dt:%b} {dt.day}" + (f", {dt.year}" if dt.year != datetime.now().year else "")
    if len(str(ts)) <= 10:
        return day
    return day + f", {dt.hour % 12 or 12}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"


def seen(job: dict) -> dict:
    """Which time to show for a role, and the honest word for it. 'Posted' only when the board gave an exact
    posting time; otherwise the time Headstart first saw it."""
    if job.get("posted_at") and job.get("posted_precise"):
        return {"ts": job["posted_at"], "verb": "Posted"}
    return {"ts": job.get("first_seen_at") or job.get("fresh_at"), "verb": "Seen"}


def make_app(cfg: Config, worker=None, scanner=None) -> FastAPI:
    app = FastAPI(title="Headstart", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    tpl = Jinja2Templates(directory=str(HERE / "templates"))
    env = tpl.env
    env.filters.update(clock=clock, ago=ago, age_class=age_class, money=money, localtime=localtime,
                       mins=lambda v: humanize_minutes(v) if v is not None else "–")
    env.globals.update(STAGE_TEXT=STAGE_TEXT, OUTCOMES=OUTCOMES, static_v=secrets.token_hex(4), seen=seen,
                       ai_name=lambda: engine_label(cfg), app_name=lambda: persona.app_name(cfg),
                       ai_kind=lambda: (PROVIDERS.get(provider(cfg)) or {}).get("kind"),
                       features=lambda: cfg.get("features") or {}, setup_done=lambda: onboarding.is_done(cfg),
                       prefill_mark=lambda job_id: prefill_mark(job_id))
    try:
        apply_overrides(cfg)
    except Exception:
        log.exception("could not apply saved settings")
    filler_lock = threading.Lock()

    # ---- auth ----------------------------------------------------------

    def authed(request: Request) -> bool:
        if not cfg["dashboard"].get("password"):
            # No password yet (a fresh install before Setup's first step): only this computer itself may
            # use the dashboard. Anything that can reach it over the network must sign in.
            return security.is_loopback(request.client.host if request.client else None)
        token = request.cookies.get(COOKIE)
        if not token:
            return False
        k = f"session:{_hash(token)}"
        s = db.kv_get(k)
        if not (s and s.get("expires", "") > now_iso()):
            return False
        idle = float(cfg["dashboard"].get("idle_days") or 0)
        seen = s.get("seen") or s.get("created") or ""
        if idle and seen and seen < iso_in(days=-idle):
            db.kv_del(k)
            return False
        if not seen or seen < iso_in(hours=-1):          # record use at most hourly
            db.kv_set(k, {**s, "seen": now_iso()})
        return True

    @app.middleware("http")
    async def gate(request: Request, call_next):
        path = request.url.path
        client = request.client.host if request.client else None
        dash = cfg["dashboard"]
        mode = security.bind_plan(dash)["mode"]
        if not security.remote_allowed(client, mode, dash.get("allowed_networks") or []):
            log.warning("refused dashboard request from %s", client)
            return JSONResponse({"error": "not available from this network" if mode else
                                 "this dashboard is only available on the computer running Headstart"},
                                status_code=403)
        if not security.host_allowed(request.headers.get("host"), dash.get("public_url") or "",
                                     dash.get("allowed_hosts") or ()):
            log.warning("refused dashboard request for host %r from %s", request.headers.get("host"), client)
            return JSONResponse({"error": "unknown host name"}, status_code=403)
        if not security.origin_allowed(request.method, request.headers.get("origin"), request.headers.get("referer"),
                                       request.headers.get("host"), request.url.scheme):
            log.warning("refused %s %s from another site (origin %r)", request.method, path,
                        request.headers.get("origin") or request.headers.get("referer"))
            return JSONResponse({"error": "request from another site refused"}, status_code=403)
        if not path.startswith(OPEN_PATHS) and not await asyncio.to_thread(authed, request):
            if request.method == "GET":
                return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
            return JSONResponse({"error": "sign in first"}, status_code=401)
        if not security.is_loopback(client) and not security.remote_may(request.method, path):
            text = ("From another device you can read and sort: skip, record outcomes, sort replies and snooze "
                    "follow-ups. Approving, editing, prefill, Setup and settings are on the computer running Headstart.")
            if request.method == "GET" or "json" not in (request.headers.get("accept") or ""):
                return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width'><title>On the "
                                    f"computer</title><main style='font:16px system-ui;max-width:34rem;margin:2rem auto;"
                                    f"padding:0 1rem'><h1>Do this on the computer</h1><p>{text}</p><p><a href='/today'>"
                                    f"Back to Today</a></p></main>", status_code=403)
            return JSONResponse({"error": text}, status_code=403)
        if request.method == "GET" and not path.startswith(SETUP_FREE) and not path.startswith("/partial/") \
                and not await asyncio.to_thread(onboarding.is_done, cfg):
            return RedirectResponse("/setup", status_code=303)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    from .limits import BodyLimit
    app.add_middleware(BodyLimit)                   # outermost: sizes are checked before anything reads a body

    def page(request: Request, name: str, **ctx):
        ctx.setdefault("alerts", system_alerts())
        ctx.setdefault("nav", name.split(".")[0])
        qp = request.query_params
        if qp.get("undo", "").isdigit() and qp.get("did") in ("skipped", "archived"):
            j = db.job(int(qp["undo"]))
            if j and (j.get("archived_at") or j["status"] == "skipped"):
                keep = [(k, v) for k, v in qp.multi_items() if k not in ("undo", "did")]
                from urllib.parse import urlencode
                ctx["undo"] = {"id": j["id"], "text": f"{qp['did'].capitalize()}: {j['title']} at {j['company']}.",
                               "back": request.url.path + ("?" + urlencode(keep) if keep else "")}
        if qp.get("err") and "err" not in ctx:
            ctx["err"] = qp["err"][:200]
        if qp.get("msg") and not ctx.get("msg"):
            ctx["msg"] = qp["msg"][:300]
        return tpl.TemplateResponse(request, name, ctx)

    def system_alerts() -> list[dict]:
        out = []
        down = pipeline.engine_down()
        if down:
            out.append({"level": "bad", "text": f"{engine_label(cfg)} paused: {down.get('reason', '')}", "kind": "engine"})
        from .. import secretbox
        for name in sorted(secretbox.UNREADABLE):
            what, where = secretbox.WHERE.get(name, (name, "/setup"))
            out.append({"level": "bad", "kind": "secret", "text": f"{what[0].upper() + what[1:]} was saved on another "
                        f"computer or account and cannot be read here. Enter it again: {where}"})
        problems = bank.problems(load_profile(cfg))
        if problems:
            out.append({"level": "bad", "text": "Career bank incomplete: " + "; ".join(problems[:2]), "kind": "bank"})
        failing = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND failures>=5") or 0
        if failing:
            out.append({"level": "warn", "text": f"{failing} job board{'s' if failing != 1 else ''} failing. See Sources.", "kind": "boards"})
        return out

    @app.get("/health")
    def health():
        # `home` lets `headstart setup` tell this copy's dashboard from another copy on the same port.
        # `instance` lets the Windows app check that this is the engine it started, not another program
        # on the same port (a random id the engine also writes to data/runtime.json).
        out = {"ok": True, "home": hashlib.sha256(str(cfg.root.resolve()).encode()).hexdigest()[:12]}
        if cfg.get("_instance"):
            out["instance"] = cfg["_instance"]
        return out

    def start_session(resp, request: Request) -> None:
        """Sign this browser in: a random token in a cookie, its hash in the database."""
        token = secrets.token_urlsafe(32)
        days = float(cfg["dashboard"].get("session_days") or 30)
        from .. import access
        db.kv_set(f"session:{_hash(token)}", {"expires": iso_in(days=days), "created": now_iso(), "seen": now_iso(),
                                             **access.session_meta(request.headers.get("user-agent"),
                                                                   request.client.host if request.client else None)})
        resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=int(days * 86400),
                        secure=request.url.scheme == "https")

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        return tpl.TemplateResponse(request, "login.html", {"next": next, "error": None,
                                                            "totp": bool(cfg["dashboard"].get("totp_secret"))})

    @app.post("/login")
    def login(request: Request, password: str = Form(""), code: str = Form(""), next: str = Form("/")):
        totp_on = bool(cfg["dashboard"].get("totp_secret"))
        ctx = {"next": next, "totp": totp_on}
        lock = db.kv_get("login_lock") or {}
        if lock.get("until", "") > now_iso():
            return tpl.TemplateResponse(request, "login.html", {**ctx, "error": "Too many attempts. Wait a while."},
                                        status_code=429)
        expected = cfg["dashboard"].get("password") or ""
        ok = not expected or hmac.compare_digest(password.encode(), expected.encode())
        if ok and totp_on:
            ok = security.verify(cfg["dashboard"]["totp_secret"], code)
        if not ok:
            fails = (lock.get("fails") or 0) + 1
            # Five misses lock sign-in for a minute; each further five doubles it, up to an hour.
            until = iso_in(minutes=min(60, 2 ** (fails // 5 - 1))) if fails % 5 == 0 else lock.get("until", "")
            db.kv_set("login_lock", {"fails": fails, "until": until})
            if fails % 5 == 0:
                notify.system_alert(cfg, f"{fails} failed dashboard sign-ins (latest from {request.client.host if request.client else '?'}).",
                                    key="login-fails", cooldown_hours=1)
            return tpl.TemplateResponse(request, "login.html",
                                        {**ctx, "error": "Wrong password or code." if totp_on else "Wrong password."},
                                        status_code=401)
        db.kv_del("login_lock")
        target = next if security.local_path(next) and next != "/" else "/today"
        resp = RedirectResponse(target, status_code=303)
        start_session(resp, request)
        return resp

    @app.get("/logout")
    def logout(request: Request):
        token = request.cookies.get(COOKIE)
        if token:
            db.kv_del(f"session:{_hash(token)}")
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # ---- devices, remote access, imported text (C2) -------------------------

    def _mine(request: Request) -> str | None:
        token = request.cookies.get(COOKIE)
        return _hash(token) if token else None

    @app.post("/devices/{session_id}/signout")
    def device_signout(request: Request, session_id: str):
        from .. import access
        if session_id == "this":
            return logout(request)
        if session_id == "others":
            n = access.revoke_others(_mine(request))
            return RedirectResponse(f"/system?msg={quote(f'Signed out {n} other browser' + ('s' if n != 1 else '') + '.')}#access",
                                    status_code=303)
        ok = access.revoke(session_id)
        if session_id == _mine(request):
            return logout(request)
        return RedirectResponse(f"/system?msg={quote('Signed out.' if ok else 'That browser was already signed out.')}#access",
                                status_code=303)

    @app.post("/devices/remote/off")
    def remote_off(request: Request):
        from .. import access
        access.turn_off_remote(cfg)
        if not security.is_loopback(request.client.host if request.client else None):
            return HTMLResponse("<!doctype html><meta name=viewport content='width=device-width'><title>Remote access off"
                                "</title><main style='font:16px system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem'>"
                                "<h1>Remote access is off</h1><p>Only the computer running Headstart can open the "
                                "dashboard now. Pushes still reach this phone.</p></main>")
        return RedirectResponse("/system?msg=" + quote("Remote access is off. Pushes still reach your phone; "
                                "the dashboard answers only this computer.") + "#access", status_code=303)

    @app.post("/system/imports/clear")
    def imports_clear():
        from .. import access
        n = access.clear_imported_text()
        return RedirectResponse("/system?msg=" + quote(
            f"Removed {n} imported source{'s' if n != 1 else ''}. Your career bank and answers are unchanged."
            if n else "There was no imported text to remove.") + "#access", status_code=303)

    # ---- inbox ---------------------------------------------------------

    def inbox_data() -> dict:
        ready = db.q("SELECT * FROM jobs WHERE status='ready' ORDER BY backlog, fresh_at DESC")
        working = db.q("SELECT * FROM jobs WHERE status='new' AND stage IS NOT NULL AND stage<>'scored' "
                       "ORDER BY priority DESC, fresh_at DESC LIMIT 40")
        scored = db.q("SELECT * FROM jobs WHERE status='new' AND stage='scored' "
                      "ORDER BY backlog, fit_score DESC, fresh_at DESC LIMIT 40")
        waiting = db.q("SELECT * FROM jobs WHERE status IN ('approved','filled') ORDER BY approved_at DESC")
        followups = db.q("SELECT * FROM jobs WHERE status='applied' AND outcome IS NULL "
                         "AND follow_up_at IS NOT NULL AND follow_up_at<=? ORDER BY follow_up_at", (now_iso(),))
        for group in (ready, waiting):
            for j in group:
                p = db.latest_packet(j["id"])
                j["blocking"] = len(truth.blocking(p.get("truth"))) if p else 0
        from .. import today as today_mod
        for j in waiting:
            today_mod.annotate_submit(j, cfg)
        return {"ready": ready, "working": working, "scored": scored, "waiting": waiting,
                "followups": followups, "speed": speed(), "queue": db.queue_depth(),
                "scan": (scanner.last_round if scanner else {}),
                "boards": db.scalar("SELECT COUNT(*) FROM boards WHERE active=1") or 0,
                "last_scan": db.scalar("SELECT MAX(last_ok_at) FROM boards")}

    def speed() -> dict:
        rows = db.q("SELECT fresh_at, notified_at, ready_at FROM jobs WHERE backlog=0 AND manual=0 "
                    "AND notified_at IS NOT NULL ORDER BY id DESC LIMIT 200")
        knew = [minutes_between(r["fresh_at"], r["notified_at"]) for r in rows if r["fresh_at"]]
        drafted = [minutes_between(r["notified_at"], r["ready_at"]) for r in rows if r["ready_at"]]
        return {"knew": median([max(v, 0) for v in knew if v is not None]),
                "ready": median([v for v in drafted if v is not None and v >= 0]), "n": len(rows)}

    @app.get("/", response_class=HTMLResponse)
    def inbox(request: Request):
        return page(request, "inbox.html", **inbox_data())

    @app.get("/partial/inbox", response_class=HTMLResponse)
    def inbox_partial(request: Request):
        return tpl.TemplateResponse(request, "_inbox_body.html", inbox_data())

    # ---- job / review --------------------------------------------------

    def job_or_404(job_id: int) -> dict:
        job = db.job(job_id)
        if not job:
            raise HTTPException(404, "No such job")
        return job

    def packet_view(packet: dict, profile: dict) -> dict:
        idx = bank.index(profile)
        skills = bank.skills_by_id(profile)
        t = packet.get("truth") or {}
        flags = defaultdict(list)
        for f in t.get("flags") or []:
            if not f.get("resolved"):
                flags[f["key"]].append(f)
        verdicts = t.get("verdicts") or {}

        def item(key, text, source_ids=()):
            return {"key": key, "text": text or "", "flags": flags.pop(key, []), "h": truth.line_hash_of(text),
                    "verdict": (verdicts.get(key) or {}).get("verdict"),
                    "sources": [{"id": s, "text": idx.get(s, "(not in career bank)")} for s in source_ids]}

        resume, letter = packet.get("resume") or {}, packet.get("letter") or {}
        drafted = {e.get("id"): e for e in resume.get("experiences") or []}
        exps = []
        for e in bank.experiences(profile):
            d = drafted.get(e["id"])
            if not d:
                continue
            exps.append({"title": e.get("title"), "employer": e.get("employer"), "dates": bank.date_range(e),
                         "bullets": [item(f"exp:{e['id']}:{i}", b.get("text"), b.get("source_ids") or [])
                                     for i, b in enumerate(d.get("bullets") or []) if b.get("text")]})
        summary = resume.get("summary") or {}
        view = {
            "headline": item("headline", resume.get("headline")),
            "summary": item("summary", summary.get("text"), summary.get("source_ids") or []),
            "competencies": [skills[s]["name"] if s in skills else s for s in resume.get("competencies") or []],
            "competency_flags": flags.pop("competencies", []),
            "experiences": exps,
            "letter": [item(f"letter:{i}", p.get("text"), p.get("source_ids") or [])
                       for i, p in enumerate(letter.get("paragraphs") or []) if p.get("text")],
        }
        view["general_flags"] = [f for fs in flags.values() for f in fs]
        view["blocking"] = len(truth.blocking(t))
        view["gate"] = truth.gate(packet)
        view["unchecked"] = not t.get("checked_at") or any(
            f["key"] == truth.FACTCHECK_KEY and not f.get("resolved") for f in t.get("flags") or [])
        view["warnings"] = sum(1 for f in t.get("flags") or [] if f["level"] == "warn" and not f.get("resolved"))
        view["words"] = sum(len(p["text"].split()) for p in view["letter"])
        return view

    @app.get("/job/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int, v: int | None = None):
        return render_job(request, job_id, v)

    def render_job(request: Request, job_id: int, v: int | None = None, notice: str = ""):
        job = job_or_404(job_id)
        packets = db.packets(job_id)
        packet = next((p for p in packets if p["version"] == v), packets[0] if packets else None)
        profile = load_profile(cfg)
        from .. import areas, followup, intel, interviews, pay, radar
        from .. import ask as ask_mod
        try:
            card = intel.card(job["company"], cfg)
        except Exception:
            log.exception("company card failed")
            card = None
        ivs = interviews.for_job(job_id)
        for i in ivs:
            i["when"] = interviews.local_text(i["starts_at"], i.get("tz"), cfg)
        latest = packets[0] if packets else None
        queue_next = None
        in_queue = request.query_params.get("queue") == "review"
        if in_queue:
            from .. import today as today_mod
            queue_next = today_mod.next_in_review(cfg, job_id)
        appr = approval.state(job, latest, cfg, profile=profile) if latest else {"kind": "none", "message": ""}
        origin = request.query_params.get("from") or ""
        origin = origin if security.local_path(origin) and not origin.startswith("/job/") else ""
        if in_queue:
            origin = origin or "/today/review"
        section = ("today" if origin.startswith("/today") else
                   "applications" if origin.startswith(("/applications", "/pipeline")) else
                   "jobs" if origin.startswith(("/jobs", "/sources")) or origin in ("/",) or origin.startswith("/?") else
                   ("applications" if job["status"] == "applied" else "jobs"))
        back_label = {"today": "Today", "applications": "Applications", "jobs": "Jobs"}[section]
        if origin.startswith("/today/review"):
            back_label = "Review queue"
        elif origin == "/" or origin.startswith("/?"):
            back_label = "Screening board"
        elif origin.startswith("/pipeline"):
            back_label = "Pipeline"
        from .. import explain, timeline
        proposals = [pr for pr in (explain.proposed_change(job, r, cfg) for r in ("role", "pay")) if pr]
        line_keys = {i["key"] for i in truth.packet_items(packet)} if packet else set()
        blockers = [{"key": f["key"], "label": truth.item_label(f["key"], profile), "message": f["message"]}
                    for f in truth.blocking(packet.get("truth")) if f["key"] in line_keys] if packet else []
        offers = [o for o in pay.compare(cfg)] if (job.get("outcome") == "offer" or
                                                    db.scalar("SELECT 1 FROM offers WHERE job_id=?", (job_id,))) else []
        apps = db.q("SELECT id, company, title FROM jobs WHERE status='applied' AND id<>? ORDER BY applied_at DESC LIMIT 50",
                    (job_id,)) if any(e["status"] == "pending" for e in radar.for_job(job_id)) else []
        return page(request, "job.html", nav=section, origin=origin, back_label=back_label,
                    why=explain.explain(job, profile) if job.get("fit") else None, proposals=proposals,
                    tl=timeline.build(job, cfg), offers=offers, other_apps=apps, dups=jobsview.duplicates(job),
                    blockers=blockers,
                    reply_kinds=radar.KIND_TEXT,
                    skip_reasons=explain.SKIP_REASONS, local_date=jobsview.local_date, now_iso=now_iso,
                    tomorrow=(datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"),
                    today_local=datetime.now().strftime("%Y-%m-%d"),
                    job=job, packet=packet, packets=packets,
                    is_latest=bool(packet and packets and packet["id"] == packets[0]["id"]),
                    pv=packet_view(packet, profile) if packet else None, appr=appr, notice=notice,
                    in_queue=in_queue, queue_next=queue_next,
                    short_rev=approval.short,
                    fit=job.get("fit") or {}, gaps=scoring.gap_keywords(job.get("fit")),
                    events=db.events(job_id)[-40:], working=job.get("stage") not in (None, "scored", "error"),
                    repost=db.job(job["repost_of"]) if job.get("repost_of") else None,
                    card=card, area=areas.job_fit(job, cfg), paykind=pay.pay_kind(job), interviews=ivs,
                    emails=radar.for_job(job_id), fu=followup.latest_draft(job_id),
                    fu_due=bool(job.get("follow_up_at") and job["follow_up_at"] <= now_iso()),
                    kinds=interviews.KINDS, zones=interviews.zones(cfg), default_tz=interviews.zones(cfg)[0],
                    idx=bank.index(profile), chat=ask_mod.latest_for(job_id), quick=ask_mod.QUICK_JOB)

    @app.get("/review/{job_id}")
    def old_review_link(job_id: int):
        return RedirectResponse(f"/job/{job_id}", status_code=307)

    @app.get("/job/{job_id}/state")
    def job_state(job_id: int):
        job = job_or_404(job_id)
        p = db.latest_packet(job_id)
        return {"status": job["status"], "stage": job.get("stage"), "packet": p["version"] if p else 0,
                "answers": len((p or {}).get("answers") or {}), "prefill": prefill_mark(job_id)}

    def prefill_mark(job_id: int) -> str:
        """Changes whenever a prefill session moves on, so an open page knows to refresh its status line."""
        from ..apply import runs
        r = runs.latest(job_id)
        return f"{r['id']}.{r['outcome']}.{1 if r.get('suggested_at') else 0}" if r else "0"

    def latest_or_404(job_id: int) -> dict:
        p = db.latest_packet(job_id)
        if not p:
            raise HTTPException(404, "No packet yet")
        return p

    def conflict(message: str, latest: dict, **extra) -> JSONResponse:
        """A stale action: the page was showing something other than what is stored now. Nothing changed."""
        return JSONResponse({"ok": False, "conflict": True, "message": message, "detail": message,
                             "latest_version": latest["version"], "latest_packet_id": latest["id"],
                             "latest_url": f"/job/{latest['job_id']}?v={latest['version']}#job", **extra},
                            status_code=409)

    def as_id(value: str) -> int | None:
        return int(value) if str(value or "").strip().isdigit() else None

    def stale_packet(p: dict, packet_id: str) -> JSONResponse | None:
        packet_id = as_id(packet_id)
        if packet_id is None:
            return conflict("This page is out of date. Reload it to see the current version.", p)
        if packet_id != p["id"]:
            return conflict(f"Version {p['version']} was drafted after this page was opened. Nothing was changed. "
                            f"Your text is kept here: copy it, then open version {p['version']}.", p)
        return None

    def stale_line(p: dict, key: str, base: str) -> JSONResponse | None:
        if base and truth.line_hash(p, key) not in (None, base):
            return conflict("This line was changed somewhere else after you started. Nothing was changed. "
                            "Your text is kept here: copy it, then reload to see the latest wording.", p)
        return None

    def after_change(job_id: int, packet_id: int, key: str) -> dict:
        """What the page needs after an edit or confirmation: open flags, the line's fingerprint, the revision."""
        p, job = db.packet(packet_id), db.job(job_id)
        return {"blocking": len(truth.blocking(p.get("truth"))), "gate": truth.gate(p),
                "h": truth.line_hash(p, key), "revision": approval.snapshot(job, p, cfg)["revision"]}

    @app.post("/job/{job_id}/edit")
    def edit(job_id: int, key: str = Form(...), text: str = Form(""), packet_id: str = Form(""),
             base: str = Form(""), suggested: str = Form("")):
        job_or_404(job_id)
        p = latest_or_404(job_id)
        stale = stale_packet(p, packet_id) or stale_line(p, key, base)
        if stale:
            return stale
        resume, letter = p.get("resume") or {}, p.get("letter") or {}
        text = " ".join(text.split())
        try:
            if key == "headline":
                resume["headline"] = text
            elif key == "summary":
                resume.setdefault("summary", {})["text"] = text
            elif key.startswith("exp:"):
                _, exp_id, i = key.split(":")
                exp = next(e for e in resume["experiences"] if e["id"] == exp_id)
                exp["bullets"][int(i)]["text"] = text
            elif key.startswith("letter:"):
                letter["paragraphs"][int(key.split(":")[1])]["text"] = text
            else:
                raise KeyError(key)
        except (KeyError, IndexError, StopIteration, ValueError):
            raise HTTPException(400, "Unknown item")
        db.update("packets", p["id"], {"resume": resume, "letter": letter, "stale": 1, "updated_at": now_iso(),
                                       "keywords": tailor.keyword_coverage(job_or_404(job_id).get("fit") or {},
                                                                          resume, letter, load_profile(cfg))})
        profile = load_profile(cfg)
        cleared = truth.resolve(p["id"], key, "edited", profile=profile)
        db.event(job_id, "edited", f"version {p['version']}: {truth.item_label(key, profile)}"
                 + (" (from a suggested rewrite)" if suggested else ""))
        return {"ok": True, "text": text, "cleared": cleared, **after_change(job_id, p["id"], key)}

    def _help_engine():
        """The connected AI for a one-off helper, or None (the page then offers the manual way)."""
        if (cfg.get("ai") or {}).get("engine") in (None, "", "none"):
            return None
        return worker.engine if worker else build_engine(cfg)

    @app.post("/job/{job_id}/suggest")
    def suggest_rewrite(job_id: int, key: str = Form(...), packet_id: str = Form(""), base: str = Form("")):
        """Suggest a rewrite of one packet line from its cited career-bank entries. Nothing is saved: the
        suggestion goes into the edit box, and saving it is an ordinary edit (new revision, checked again)."""
        from ..prompts_more import REWRITE_SCHEMA, rewrite_prompt
        job = job_or_404(job_id)
        p = latest_or_404(job_id)
        stale = stale_packet(p, packet_id) or stale_line(p, key, base)
        if stale:
            return stale
        item = next((i for i in truth.packet_items(p) if i["key"] == key), None)
        if not item:
            raise HTTPException(400, "Unknown item")
        profile = load_profile(cfg)
        idx = bank.index(profile)
        sources = [{"id": s, "text": idx[s]} for s in item["source_ids"] if s in idx]
        if item.get("exp_id") in idx:
            sources.insert(0, {"id": item["exp_id"], "text": idx[item["exp_id"]]})
        problems = [f["message"] for f in truth.open_flags(p.get("truth"), key)]
        eng = _help_engine()
        sent = (f"this line, why it was flagged, the {len(sources)} career-bank "
                f"entr{'y' if len(sources) == 1 else 'ies'} it cites, your career bank, and the role's title and employer")
        if eng is None:
            return JSONResponse({"ok": False, "message": "No AI is connected, so there is no suggestion. Edit the line "
                                 "yourself, or clear it to remove the line.", "manual": True}, status_code=409)
        try:
            out = eng.call("rewrite", rewrite_prompt(item["text"], problems, sources, profile, job, item["part"]),
                           REWRITE_SCHEMA, model=cfg["ai"]["models"].get("rewrite", "sonnet"), job_id=job_id)
        except EngineError as e:
            return JSONResponse({"ok": False, "message": f"No suggestion: {e}. Edit the line yourself.", "manual": True},
                                status_code=503)
        text = " ".join(str(out.get("text") or "").split())
        ids = [s for s in out.get("source_ids") or [] if s in idx]
        db.event(job_id, "suggested_rewrite", truth.item_label(key, profile))
        return {"ok": True, "text": text, "note": out.get("note") or "",
                "sources": [{"id": s, "text": idx[s]} for s in ids],
                "problems": truth.text_flags(text, ids, profile) if text else [], "sent": sent, "ai": engine_label(cfg)}

    @app.post("/job/{job_id}/explain-requirement")
    def explain_requirement(job_id: int, item: str = Form(...)):
        """Explain one requirement of the posting and what in the career bank speaks to it. Saves nothing."""
        from .. import explain as explain_mod
        from ..prompts_more import EXPLAIN_SCHEMA, explain_prompt
        job = job_or_404(job_id)
        musts = [m for m in (job.get("fit") or {}).get("must_haves") or [] if isinstance(m, dict)]
        m = next((x for x in musts if x.get("item") == item), None)
        if not m:
            raise HTTPException(400, "Unknown requirement")
        eng = _help_engine()
        if eng is None:
            return JSONResponse({"ok": False, "message": "No AI is connected. Read the posting's own words above, "
                                 "and compare them with your career bank.", "manual": True}, status_code=409)
        profile = load_profile(cfg)
        idx = bank.index(profile)
        quote = explain_mod.quote_for(m.get("item") or "", job.get("description") or "")
        try:
            out = eng.call("explain", explain_prompt(m["item"], quote, profile, job), EXPLAIN_SCHEMA,
                           model=cfg["ai"]["models"].get("explain", "haiku"), job_id=job_id)
        except EngineError as e:
            return JSONResponse({"ok": False, "message": f"No explanation: {e}.", "manual": True}, status_code=503)
        ids = [s for s in out.get("source_ids") or [] if s in idx]
        db.event(job_id, "explained_requirement", (m.get("item") or "")[:120])
        return {"ok": True, "meaning": out.get("meaning") or "", "evidence": out.get("evidence") or "",
                "gap": out.get("gap") or "", "sources": [{"id": s, "text": idx[s]} for s in ids],
                "sent": "this requirement, the posting's words for it, the role's title and employer, and your career bank",
                "ai": engine_label(cfg)}

    @app.post("/job/{job_id}/confirm")
    def confirm(job_id: int, key: str = Form(...), save_fact: str = Form(""), packet_id: str = Form(""),
                base: str = Form("")):
        job_or_404(job_id)
        p = latest_or_404(job_id)
        stale = stale_packet(p, packet_id) or stale_line(p, key, base)
        if stale:
            return stale
        profile = load_profile(cfg)
        n = truth.resolve(p["id"], key, "confirmed", profile=profile)
        fact_id = None
        if save_fact:
            text = next((i["text"] for i in truth.packet_items(p) if i["key"] == key), "")
            if text:
                fact_id = bank.add_confirmed_fact(cfg, text)
        db.event(job_id, "confirmed", f"version {p['version']}: {truth.item_label(key, profile)}"
                 + (" (saved to bank)" if fact_id else ""))
        return {"ok": True, "cleared": n, "fact_id": fact_id, **after_change(job_id, p["id"], key)}

    @app.post("/job/{job_id}/approve")
    def approve(request: Request, job_id: int, packet_id: str = Form(""), revision: str = Form("")):
        """The candidate approves one exact revision of the latest version. The page sends the packet id and the
        revision it showed; anything else (an older tab, a version drafted since, a change made since) is refused
        with the reason, and nothing is approved."""
        job = job_or_404(job_id)
        p = latest_or_404(job_id)

        def refuse(message: str):
            # Nothing was approved. A form post gets the job page back with the reason on top (status 409).
            if "application/json" in (request.headers.get("accept") or ""):
                return conflict(message, p)
            resp = render_job(request, job_id, notice=message)
            resp.status_code = 409
            return resp

        packet_id = as_id(packet_id)
        if packet_id != p["id"]:
            return refuse(f"Nothing was approved: version {p['version']} is the latest, and this page was showing "
                          f"{'an earlier version' if packet_id else 'an out-of-date page'}. Review version "
                          f"{p['version']} below, then approve it.")
        why = truth.gate(p)
        if why:
            return refuse("Nothing was approved. Not yet: " + "; ".join(why) + ".")
        if job["status"] in ("applied", "closed"):
            return refuse("Nothing was approved: this role is already marked as applied or closed.")
        render.ensure_rendered(p["id"], cfg)
        snap = approval.snapshot(job, p, cfg)
        if not revision or revision != snap["revision"]:
            return refuse(f"Nothing was approved: version {p['version']} changed after this page was opened. "
                          "Review it below, then approve it.")
        approval.record(job, p, snap)
        db.set_status(job_id, "approved", approved_at=now_iso(), stage=None)
        return RedirectResponse(f"/job/{job_id}/apply", status_code=303)

    @app.post("/job/{job_id}/recheck")
    def recheck(job_id: int):
        """Run the fact check again on the latest version (it never ran, or the AI layer could not)."""
        job_or_404(job_id)
        p = latest_or_404(job_id)
        db.set_stage(job_id, "checking facts")
        db.enqueue("verify", job_id, priority=400, payload={"packet_id": p["id"]}, key=f"packet:{p['id']}")
        db.event(job_id, "recheck", f"version {p['version']}")
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/regenerate")
    def regenerate(job_id: int, notes: str = Form(""), remember: str = Form("")):
        job_or_404(job_id)
        if remember and notes.strip():
            append_guidance(cfg, notes.strip())
        pipeline.request_draft(job_id, notes=notes.strip())
        db.event(job_id, "regenerate", notes.strip()[:120] or None)
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/draft")
    def draft_now(job_id: int):
        job_or_404(job_id)
        pipeline.request_draft(job_id)
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/rescore")
    def rescore(job_id: int):
        job = job_or_404(job_id)
        db.update("jobs", job_id, {"status": "new", "stage": "triage", "error": None, "skip_reason": None,
                                   "manual": 1 if job["status"] in ("filtered", "skipped", "low_fit") else job.get("manual", 0)})
        db.enqueue("triage", job_id, priority=300)
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/skip")
    def skip(job_id: int, reason: str = Form(""), reason_kind: str = Form(""), back: str = Form("")):
        job_or_404(job_id)
        from .. import explain
        label = explain.SKIP_REASONS.get(reason_kind, "")
        text = "; ".join(x for x in (label.lower() if label else "", reason.strip()) if x)
        jobsview.skip(job_id, text)
        if reason_kind in explain.SKIP_REASONS:
            db.event(job_id, "skip_reason", reason_kind)
        return RedirectResponse(with_undo(back or "/jobs", job_id, "skipped"), status_code=303)

    def with_undo(back: str, job_id: int, did: str) -> str:
        """Back to the list, with a one-time Undo for what was just done to this role."""
        back = back if back and security.local_path(back) else "/jobs"
        path, _, frag = back.partition("#")
        sep = "&" if "?" in path else "?"
        return f"{path}{sep}undo={job_id}&did={did}" + (f"#{frag}" if frag else "")

    @app.post("/search/change")
    def search_change(job_id: int = Form(...), key: str = Form(...)):
        """Apply one search change proposed from a role, after the person pressed it. The change is worked out
        again here from the role; nothing posted by the page is written."""
        from .. import explain
        job = job_or_404(job_id)
        pr = next((p for p in (explain.proposed_change(job, r, cfg) for r in ("role", "pay")) if p and p["key"] == key), None)
        if not pr:
            return RedirectResponse(f"/job/{job_id}?msg=" + quote("That change is no longer needed."), status_code=303)
        onboarding.save_settings(cfg, pr["changes"])
        db.event(job_id, "search_changed", pr["text"])
        return RedirectResponse(f"/job/{job_id}?msg=" + quote("Search changed: " + pr["text"] + " This role was not skipped."),
                                status_code=303)

    @app.post("/job/{job_id}/duplicate/{other}")
    def duplicate_choice(job_id: int, other: int, choice: str = Form(...)):
        job_or_404(job_id)
        job_or_404(other)
        if choice == "different":
            jobsview.not_duplicate(job_id, other)
            return RedirectResponse(f"/job/{job_id}?msg=" + quote("Noted: these are different roles."), status_code=303)
        if choice == "keep_other":
            jobsview.merge_into(job_id, other)
            return RedirectResponse(with_undo(f"/job/{other}", job_id, "archived"), status_code=303)
        raise HTTPException(400)

    @app.post("/job/{job_id}/save")
    def save_job(job_id: int, on: str = Form("1"), back: str = Form("")):
        job_or_404(job_id)
        jobsview.save(job_id, on == "1")
        return RedirectResponse(back if back and security.local_path(back) else f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/archive")
    def archive_job(job_id: int, back: str = Form("")):
        job_or_404(job_id)
        jobsview.archive(job_id)
        return RedirectResponse(with_undo(back or "/jobs", job_id, "archived"), status_code=303)

    @app.post("/job/{job_id}/restore")
    def restore_job(job_id: int, back: str = Form("")):
        job_or_404(job_id)
        jobsview.restore(job_id)
        return RedirectResponse(back if back and security.local_path(back) else f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/snooze")
    def snooze_job(request: Request, job_id: int, until: str = Form(""), back: str = Form("")):
        job_or_404(job_id)
        target = back if back and security.local_path(back) else f"/job/{job_id}"
        try:
            jobsview.snooze(job_id, until.strip())
        except ValueError as e:
            if "json" in (request.headers.get("accept") or ""):
                return JSONResponse({"error": str(e)}, status_code=400)
            sep = "&" if "?" in target else "?"
            return RedirectResponse(f"{target.split('#')[0]}{sep}err={quote(str(e))}", status_code=303)
        return RedirectResponse(target, status_code=303)

    @app.get("/job/{job_id}/file/{kind}")
    def download(job_id: int, kind: str, v: int | None = None):
        """One file of one version (the latest when `v` is not given). Files are rebuilt first if anything they
        print changed since they were made."""
        if kind not in ("resume_docx", "resume_pdf", "letter_docx", "letter_pdf"):
            raise HTTPException(404)
        p = latest_or_404(job_id)
        if v is not None and v != p["version"]:
            p = next((x for x in db.packets(job_id) if x["version"] == v), None)
            if not p:
                raise HTTPException(404, "No such version")
        files = render.ensure_rendered(p["id"], cfg)
        path = files.get(kind)
        if not path or not Path(path).exists():
            raise HTTPException(404, "That file could not be built: the browser used for PDFs did not start (run: headstart doctor)")
        return FileResponse(path, filename=export_name(job_or_404(job_id), p, Path(path).name))

    def export_name(job: dict, p: dict, name: str) -> str:
        """The download's file name says what it is: only the approved current version keeps the plain name an
        employer should see. Any other version is marked, so a draft is never uploaded by mistake."""
        latest = db.latest_packet(job["id"])
        if latest and p["id"] != latest["id"]:
            return f"OLD-v{p['version']}_{name}"
        if approval.state(job, p, cfg)["kind"] != "current":
            return f"DRAFT-v{p['version']}_{name}"
        return name

    # ---- apply kit -----------------------------------------------------

    @app.get("/job/{job_id}/apply", response_class=HTMLResponse)
    def apply_kit(request: Request, job_id: int, saved: int | None = None):
        job = job_or_404(job_id)
        p = db.latest_packet(job_id)
        profile = load_profile(cfg)
        ident = profile.get("identity") or {}
        first, last = bank.first_last(ident.get("name", ""))
        fields = [("First name", first), ("Last name", last), ("Email", ident.get("email")),
                  ("Phone", ident.get("phone")), ("Location", ident.get("location")),
                  ("LinkedIn", ident.get("linkedin")), ("Website", ident.get("website")),
                  ("GitHub", ident.get("github"))]
        std = [(k.replace("_", " ").capitalize(), v) for k, v in load_answers(cfg).items()]
        letter_text = "\n\n".join(x["text"] for x in ((p or {}).get("letter") or {}).get("paragraphs") or [])
        similar = {qid: answerlib.similar(a.get("label", ""), 2, exclude_job=job_id)
                   for qid, a in ((p or {}).get("answers") or {}).items()}
        saved = {r["question"] for r in db.q("SELECT question FROM answer_library WHERE job_id=?", (job_id,))}
        appr = approval.state(job, p, cfg) if p else {"kind": "none", "message": ""}
        from ..apply import filler, runs
        destination = filler_url(job)
        run = runs.latest(job_id)
        run_text, run_tone = runs.message(run, filler_lock.locked())
        preview = prefill_preview(job, p, profile, destination) if p else None
        free = [(qid, a) for qid, a in ((p or {}).get("answers") or {}).items()
                if len((a.get("answer") or "").strip()) > 40 and not a.get("options") and not a.get("needs_user")]
        return page(request, "apply.html", nav="inbox", job=job, packet=p, preview=preview, run=run,
                    run_text=run_text, run_tone=run_tone, suggested=bool(run and run.get("suggested_at")),
                    site=filler.site_of(destination), free_answers=free,
                    working=bool(run and run["outcome"] in runs.OPEN and filler_lock.locked()), saved_n=saved,
                    fields=[(k, v) for k, v in fields if v], std=[(k, v) for k, v in std if v not in (None, "")],
                    std_missing=[k for k, v in std if v in (None, "")], letter_text=letter_text,
                    answers=(p or {}).get("answers") or {},
                    blocking=len(truth.blocking((p or {}).get("truth"))),
                    gate=truth.gate(p) if p else [], approved=appr["kind"] == "current", appr=appr,
                    short_rev=approval.short, destination=destination,
                    filler_busy=filler_lock.locked(), similar=similar, saved=saved,
                    no_browser=render.browser_known_missing(),
                    portfolio_url=(cfg.get("portfolio") or {}).get("url"))

    def filler_url(job: dict) -> str:
        from ..apply.filler import apply_url
        return apply_url(job)

    def prefill_preview(job: dict, p: dict, profile: dict, destination: str) -> dict:
        """What browser prefill could send, with the actual values, shown before anything opens: contact details
        always; standard and approved answers only on a supported system's form; files only on a separate yes."""
        from ..apply import filler
        data = filler.build_data(job, p, cfg, profile=profile)
        contact = [(filler.NAMES[k].capitalize(), data[k]) for k in filler.CONTACT if data.get(k)]
        standard = [(filler.NAMES[k].capitalize(), data[k]) for k in filler.STANDARD
                    if data.get(k) and k != "cover_text"]
        if data.get("cover_text"):
            standard.append(("Cover letter text box", f"the letter of version {p['version']}"))
        custom = [(a["label"], a["answer"]) for a in data["answers"].values()]
        resume, letter = filler._pick_files(p.get("files") or {}, cfg)
        return {"contact": contact, "standard": standard, "custom": custom,
                "files": [Path(f).name for f in (resume, letter) if f],
                "site": filler.site_of(destination), "host": filler._host(destination)}

    @app.post("/job/{job_id}/prefill")
    def prefill(job_id: int, packet_id: str = Form(""), revision: str = Form(""), files: str = Form(""),
                answers: str = Form("")):
        job = job_or_404(job_id)
        p = latest_or_404(job_id)
        if as_id(packet_id) is not None and as_id(packet_id) != p["id"]:
            return conflict(f"Version {p['version']} was drafted after this page was opened. Review and approve it "
                            "before prefilling.", p)
        why = truth.gate(p)
        if why:
            raise HTTPException(409, "Not yet: " + "; ".join(why))
        auth = approval.authorize(job_id, cfg)
        if not auth["ok"]:
            raise HTTPException(409, "; ".join(auth["reasons"]))
        rev = auth["snapshot"]["revision"]
        if revision and revision != rev:
            return conflict(f"Version {p['version']} changed after this page was opened (now revision "
                            f"{approval.short(rev)}). Reload the apply kit and check the preview again.", p)
        if not filler_lock.acquire(blocking=False):
            return JSONResponse({"ok": False, "message": "A prefill window is already open on the Headstart computer."}, status_code=409)
        from ..apply import runs
        want_files, want_answers = files == "1", answers == "1"
        try:
            run_id = runs.start(job_id, p["id"], rev, auth["snapshot"]["destination"], want_answers, want_files)
        except Exception:
            filler_lock.release()
            raise

        def run():
            try:
                from ..apply.filler import prefill_job
                prefill_job(job_id, cfg, files=want_files, answers=want_answers, revision=rev, run_id=run_id)
            except Exception:
                log.exception("prefill failed")
                db.event(job_id, "prefill_error", "the browser could not be driven; see the log")
                runs.finish(run_id, "blocked", "the browser could not be driven (see the log)")
            finally:
                filler_lock.release()
        threading.Thread(target=run, name="hs-filler", daemon=True).start()
        return {"ok": True, "message": "A browser window is opening on the Headstart computer. It shows what it can "
                                       "fill and types nothing until you press Fill there. It never submits."}

    @app.post("/job/{job_id}/submitted")
    def submitted(job_id: int, used: list[str] = Form([]), own: str = Form(""), applied_on: str = Form("")):
        """The candidate's own confirmation that they submitted: the only thing that marks a role as applied.
        Answers go to the answer library only when the candidate ticks them as used. `own` records a role the person
        applied to without a Headstart packet, on `applied_on` (a past local date) when given."""
        job = job_or_404(job_id)
        if job["status"] != "applied":
            at = now_iso()
            if applied_on:
                try:
                    day = datetime.strptime(applied_on, "%Y-%m-%d")
                except ValueError:
                    raise HTTPException(400, "Use a date like 2026-12-07.")
                if day.date() > datetime.now().date():
                    return RedirectResponse(f"/job/{job_id}?err=" + quote("That date is in the future."), status_code=303)
                if day.date() < datetime.now().date():
                    at = day.replace(hour=12).astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
            db.set_status(job_id, "applied", applied_at=at, stage=None, archived_at=None, snooze_until=None,
                          follow_up_at=iso_in(days=cfg["tracking"].get("follow_up_days", 7)))
            db.event(job_id, "confirmed_applied", "you applied on your own" + (f" on {applied_on}" if applied_on else "")
                     if own else "you confirmed you submitted the application")
        if used:
            try:
                answerlib.record_used(job_id, used)
            except Exception:
                log.exception("could not save answers to the library")
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/job/{job_id}/answers/used")
    def answers_used(job_id: int, used: list[str] = Form([])):
        job_or_404(job_id)
        n = answerlib.record_used(job_id, used) if used else 0
        return RedirectResponse(f"/job/{job_id}/apply?saved={n}#submit", status_code=303)

    @app.post("/job/{job_id}/answer")
    def answer(job_id: int, question: str = Form(...)):
        job_or_404(job_id)
        latest_or_404(job_id)
        db.enqueue("answer", job_id, priority=400, payload={"question": question.strip()}, dedupe=False)
        return RedirectResponse(f"/job/{job_id}/apply#answers", status_code=303)

    @app.post("/job/{job_id}/outcome")
    def outcome(job_id: int, outcome: str = Form(""), notes: str = Form(""), follow_up_days: str = Form("")):
        job_or_404(job_id)
        fields: dict = {"notes": notes.strip() or None}
        if outcome in OUTCOMES:
            fields.update(outcome=outcome, outcome_at=now_iso(), follow_up_at=None)
            db.event(job_id, f"outcome:{outcome}")
            if outcome == "interview":
                db.enqueue("prep", job_id, priority=150)
        elif outcome == "none":
            fields.update(outcome=None, outcome_at=None)
        if follow_up_days.strip().isdigit():
            fields["follow_up_at"] = iso_in(days=int(follow_up_days))
        elif follow_up_days.strip() == "-":
            fields["follow_up_at"] = None
        db.update("jobs", job_id, fields)
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    # ---- pipeline ------------------------------------------------------

    @app.get("/pipeline", response_class=HTMLResponse)
    def pipeline_page(request: Request, status: str = "", q: str = "", view: str = ""):
        where, args = ["status<>'filtered'"], []
        if status == "outcome":
            where.append("outcome IS NOT NULL")
        elif status:
            where.append("status=?")
            args.append(status)
        if q.strip():
            where.append("(title LIKE ? OR company LIKE ?)")
            args += [f"%{q.strip()}%"] * 2
        jobs = db.q(f"SELECT * FROM jobs WHERE {' AND '.join(where)} "
                    "ORDER BY COALESCE(applied_at, ready_at, fresh_at, first_seen_at) DESC LIMIT 300", args)
        counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        view = view if view in ("board", "list") else ("list" if status else "board")
        return page(request, "pipeline.html", jobs=jobs, counts=counts, status=status, q=q, view=view)

    # ---- Jobs and Applications ---------------------------------------------

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request, view: str = "new", q: str = "", f: list[str] = Query(default=[])):
        view = view if view in jobsview.VIEWS else "new"
        filters = tuple(x for x in f if x in jobsview.FILTERS)
        rows = jobsview.listing(cfg, view, q, filters)
        return page(request, "jobs.html", nav="jobs", rows=rows, view=view, q=q, filters=filters,
                    counts=jobsview.counts(), views=jobsview.VIEWS, filter_names=jobsview.FILTERS,
                    search_state=search_state(), here=str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""),
                    today_min=(datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"))

    def search_state() -> dict:
        """Whether the first scan has run, found nothing, or cannot read a board: said before an empty list."""
        boards = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1") or 0
        failing = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND failures>=3") or 0
        names = [r["company"] for r in db.q("SELECT company FROM boards WHERE active=1 AND failures>=3 ORDER BY company LIMIT 3")]
        tried = db.scalar("SELECT MAX(last_try_at) FROM boards WHERE active=1")
        scanned = db.scalar("SELECT MAX(last_ok_at) FROM boards WHERE active=1")
        manual = db.scalar("SELECT COUNT(*) FROM jobs WHERE manual=1") or 0
        kind = ("no_source" if not boards and not manual else "manual_only" if not boards else
                "checking" if not tried else "unreadable" if failing >= boards else
                "partly" if failing else "ok")
        return {"boards": boards, "failing": failing, "failing_names": names, "scanned": scanned, "kind": kind}

    APP_VIEWS = {"": "All", "waiting": "Awaiting a reply", "interview": "Interviewing", "offer": "Offers",
                 "closed": "Closed"}

    @app.get("/applications", response_class=HTMLResponse)
    def applications_page(request: Request, show: str = "", q: str = ""):
        show = show if show in APP_VIEWS else ""
        where, args = ["status='applied'"], []
        if show == "waiting":
            where.append("(outcome IS NULL OR outcome='responded')")
        elif show == "interview":
            where.append("outcome IN ('screen','interview')")
        elif show == "offer":
            where.append("outcome='offer'")
        elif show == "closed":
            where.append("outcome IN ('rejected','withdrawn','no_response')")
        if q.strip():
            where.append("(title LIKE ? OR company LIKE ?)")
            args += [f"%{q.strip()}%"] * 2
        rows = db.q(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY applied_at DESC, id DESC LIMIT 300", args)
        from .. import interviews as iv_mod
        upcoming = {i["job_id"]: i for i in iv_mod.upcoming(days=30)}
        for j in rows:
            parts = [f"Submitted on {jobsview.local_date(j['applied_at'])}" if j.get("applied_at") else "Submitted"]
            if j.get("outcome"):
                parts.append(j["outcome"].replace("_", " "))
            if j["id"] in upcoming:
                parts.append("interview " + iv_mod.local_text(upcoming[j["id"]]["starts_at"], upcoming[j["id"]].get("tz"), cfg))
            elif j.get("follow_up_at") and not j.get("outcome"):
                parts.append(("follow up due" if j["follow_up_at"] <= now_iso() else
                              f"follow up {jobsview.local_date(j['follow_up_at'])}"))
            j["row_state"] = " · ".join(parts)
            j["row_class"] = "go" if j["id"] in upcoming or j.get("outcome") == "offer" else (
                "bad" if j.get("follow_up_at") and j["follow_up_at"] <= now_iso() and not j.get("outcome") else "")
        counts = {k: None for k in APP_VIEWS}
        counts[""] = db.scalar("SELECT COUNT(*) FROM jobs WHERE status='applied'") or 0
        return page(request, "applications.html", nav="applications", rows=rows, show=show, q=q, views=APP_VIEWS,
                    total=counts[""], here=str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))

    @app.get("/jobs/watchlist", response_class=HTMLResponse)
    def watchlist(request: Request, msg: str = ""):
        return sources_page(request, msg, nav="jobs")

    # ---- sources -------------------------------------------------------

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, msg: str = "", nav: str = "sources"):
        boards = db.q("SELECT * FROM boards WHERE active=1 ORDER BY failures DESC, company")
        companies = load_companies(cfg)
        from .. import coverage, discovery
        for b in boards:
            b["health"] = coverage.health(b, cfg)
        return page(request, "sources.html", nav=nav, boards=boards, msg=msg, suggestions=discovery.open_suggestions(),
                    job_boards=discovery.job_boards(),
                    cov=coverage.summary(cfg),
                    companies_by_board={(c.get("source"), c.get("board")): c["name"] for c in companies},
                    unresolved=[c for c in companies if not (c.get("source") and c.get("board"))],
                    matched={r["k"]: r["n"] for r in db.q(
                        "SELECT source||':'||board k, COUNT(*) n FROM jobs WHERE status<>'filtered' GROUP BY k")})

    @app.post("/sources/company")
    def add_company(name: str = Form(...), where: str = Form(""), tier: str = Form("normal")):
        name, where = name.strip(), where.strip()
        companies = load_companies(cfg)
        if any(c["name"].lower() == name.lower() for c in companies):
            return RedirectResponse("/sources?msg=" + quote(f"{name} is already on the list."), status_code=303)
        entry: dict = {"name": name, "tier": tier if tier in ("hot", "normal", "slow") else "normal"}
        if where.startswith("http"):
            entry["careers_url"] = where
        elif where:
            entry["domain"] = where.replace("https://", "").strip("/")
        from ..sources.resolver import resolve
        try:
            hit = asyncio.run(resolve(entry, cfg))
        except Exception as e:
            hit = {"unresolved": str(e)}
        if hit.get("source"):
            entry.update(source=hit["source"], board=hit["board"])
            msg = f"Added {name}: {hit['source']} board with {hit.get('count', '?')} open jobs. First scan within a minute."
        else:
            entry["watch_manually"] = True
            msg = f"Added {name}, but could not find a readable job board ({hit.get('unresolved')}). Add its roles by URL."
        companies.append(entry)
        save_companies(cfg, companies)
        return RedirectResponse("/sources?msg=" + quote(msg), status_code=303)

    @app.post("/sources/job")
    def add_job(url: str = Form(""), company: str = Form(""), title: str = Form(""),
                location: str = Form(""), description: str = Form("")):
        url = url.strip()
        job_id = None
        if url:
            try:
                job_id = asyncio.run(pipeline.add_from_ats_url(cfg, url))
            except Exception as e:
                log.warning("add by URL failed: %s", e)
        if job_id is None:
            if not (company.strip() and title.strip()):
                return RedirectResponse("/sources?msg=" + quote(
                    "That link is not from a board Headstart can read. Fill in company, title and paste the description."),
                    status_code=303)
            job_id = pipeline.add_manual(cfg, url, company.strip(), title.strip(), location.strip(), description.strip())
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.post("/sources/scan")
    def scan_now():
        db.x("UPDATE boards SET next_due_at=? WHERE active=1", (now_iso(),))
        return RedirectResponse("/sources?msg=" + quote("Scanning every board now."), status_code=303)

    @app.post("/sources/test-push")
    def test_push():
        ok = notify.notify_test(cfg)
        return RedirectResponse("/sources?msg=" + quote("Test push sent." if ok else "Push failed. Check the ntfy topic in config/config.yaml."),
                                status_code=303)

    # ---- insights ------------------------------------------------------

    @app.get("/insights", response_class=HTMLResponse)
    def insights(request: Request):
        gaps: Counter = Counter()
        scored = db.q("SELECT fit FROM jobs WHERE fit IS NOT NULL")
        for r in scored:
            for g in {k.strip().lower() for k in scoring.gap_keywords(r["fit"])}:
                gaps[g] += 1
        funnel = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        outcomes = {r["outcome"]: r["n"] for r in db.q(
            "SELECT outcome, COUNT(*) n FROM jobs WHERE outcome IS NOT NULL GROUP BY outcome")}
        from .. import aiusage
        llm = aiusage.by_purpose(7)
        dist = [0] * 5
        for r in db.q("SELECT fit_score FROM jobs WHERE fit_score IS NOT NULL"):
            dist[min(r["fit_score"] // 20, 4)] += 1
        pushes = db.q("SELECT kind, COUNT(*) n, SUM(delivered) ok FROM notifications WHERE ts>=? GROUP BY kind",
                      (iso_in(days=-7),))
        engine = worker.engine if worker else None
        from .. import analytics
        try:
            rep, bullets = analytics.report(cfg), analytics.bullet_stats(cfg)[:20]
        except Exception:
            log.exception("analytics failed")
            rep, bullets = None, []
        return page(request, "insights.html", rep=rep, bullets=bullets, msg=request.query_params.get("msg", ""),
                    gaps=gaps.most_common(25), scored=len(scored), funnel=funnel,
                    outcomes=outcomes, llm=llm, dist=dist, speed=speed(), pushes=pushes,
                    calls_today=engine.calls_today() if engine else None, budget=aiusage.budget(cfg, engine),
                    daily_limit=cfg["ai"].get("daily_call_limit"))

    # ---- gaps ----------------------------------------------------------

    engine_box: dict = {"engine": worker.engine if worker else None}

    def engine():
        if engine_box["engine"] is None:
            engine_box["engine"] = build_engine(cfg)
        return engine_box["engine"]

    @app.get("/gaps", response_class=HTMLResponse)
    def gaps_page(request: Request, focus: str = ""):
        cards, reviewed = gaps.deck(cfg)
        if focus:
            k = gaps.key(focus)
            cards.sort(key=lambda g: g["key"] != k)
        profile = load_profile(cfg)
        exps = [{"id": e["id"], "label": f"{e.get('title')}, {e.get('employer')}"} for e in bank.experiences(profile)]
        return page(request, "gaps.html", cards=cards, reviewed=reviewed, exps=exps,
                    saved_count=sum(len(r.get("saved") or []) for r in reviewed))

    @app.post("/gaps/cant")
    def gap_cant(term: str = Form(...)):
        gaps.mark_cant(term)
        return {"ok": True}

    @app.post("/gaps/reopen")
    def gap_reopen(term: str = Form(...)):
        gaps.reopen(term)
        return RedirectResponse("/gaps?focus=" + quote(term), status_code=303)

    @app.post("/gaps/interview")
    def gap_interview(payload: dict = Body(...)):
        term = str(payload.get("term") or "").strip()
        if not term:
            raise HTTPException(400, "No gap named")
        try:
            return gaps.interview(term, payload.get("thread") or [], engine(), cfg)
        except ValueError as e:
            return JSONResponse({"message": str(e)}, status_code=400)
        except EngineUnavailable as e:
            return JSONResponse({"message": f"The AI is not reachable: {e}"}, status_code=503)
        except LimitReached as e:
            return JSONResponse({"message": f"AI usage limit reached: {e}"}, status_code=503)
        except EngineError as e:
            log.warning("gap interview failed: %s", e)
            return JSONResponse({"message": "The AI call failed. Try again in a moment."}, status_code=502)

    @app.post("/gaps/save")
    def gap_save(payload: dict = Body(...)):
        term = str(payload.get("term") or "").strip()
        try:
            out = gaps.save(term, payload.get("lines") or [], cfg, force=bool(payload.get("force")))
        except ValueError as e:
            return JSONResponse({"message": str(e)}, status_code=400)
        if out.get("warnings"):
            return JSONResponse(out, status_code=409)
        return out

    from .more import register
    ctx = Ctx(cfg=cfg, tpl=tpl, page=page, engine=engine, job_or_404=job_or_404, worker=worker,
              scanner=scanner, packet_view=packet_view, start_session=start_session, system_alerts=system_alerts)
    register(app, ctx)
    from .setup import register as register_setup
    register_setup(app, ctx)
    return app


class Ctx:
    def __init__(self, **kw):
        self.__dict__.update(kw)
