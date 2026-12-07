"""The dashboard. Mostly opened from a push notification, on a phone."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import threading
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import answerlib, bank, db, gaps, notify, onboarding, persona, pipeline, render, scoring, security, sources, tailor, truth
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


def make_app(cfg: Config, worker=None, scanner=None) -> FastAPI:
    app = FastAPI(title="Headstart", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    tpl = Jinja2Templates(directory=str(HERE / "templates"))
    env = tpl.env
    env.filters.update(clock=clock, age_class=age_class, money=money,
                       mins=lambda v: humanize_minutes(v) if v is not None else "–")
    env.globals.update(STAGE_TEXT=STAGE_TEXT, OUTCOMES=OUTCOMES, static_v=secrets.token_hex(4),
                       ai_name=lambda: engine_label(cfg), app_name=lambda: persona.app_name(cfg),
                       ai_kind=lambda: (PROVIDERS.get(provider(cfg)) or {}).get("kind"),
                       features=lambda: cfg.get("features") or {}, setup_done=lambda: onboarding.is_done(cfg))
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
        if not security.ip_allowed(client, cfg["dashboard"].get("allowed_networks") or []):
            log.warning("refused dashboard request from %s", client)
            return JSONResponse({"error": "not available from this network"}, status_code=403)
        dash = cfg["dashboard"]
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

    def page(request: Request, name: str, **ctx):
        ctx.setdefault("alerts", system_alerts())
        ctx.setdefault("nav", name.split(".")[0])
        return tpl.TemplateResponse(request, name, ctx)

    def system_alerts() -> list[dict]:
        out = []
        down = pipeline.engine_down()
        if down:
            out.append({"level": "bad", "text": f"{engine_label(cfg)} paused: {down.get('reason', '')}"})
        problems = bank.problems(load_profile(cfg))
        if problems:
            out.append({"level": "bad", "text": "Career bank incomplete: " + "; ".join(problems[:2])})
        if not cfg["notify"]["ntfy"].get("topic"):
            out.append({"level": "warn", "text": "No push topic set, so nothing reaches your phone. Setup → Your phone."})
        failing = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND failures>=5") or 0
        if failing:
            out.append({"level": "warn", "text": f"{failing} job board{'s' if failing != 1 else ''} failing. See Sources."})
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
        db.kv_set(f"session:{_hash(token)}", {"expires": iso_in(days=days), "created": now_iso(), "seen": now_iso()})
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
        target = next if security.local_path(next) else "/"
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
            return {"key": key, "text": text or "", "flags": flags.pop(key, []),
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
        return page(request, "job.html", nav="inbox", job=job, packet=packet, packets=packets,
                    is_latest=bool(packet and packets and packet["id"] == packets[0]["id"]),
                    pv=packet_view(packet, profile) if packet else None,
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
                "answers": len((p or {}).get("answers") or {})}

    def latest_or_404(job_id: int) -> dict:
        p = db.latest_packet(job_id)
        if not p:
            raise HTTPException(404, "No packet yet")
        return p

    @app.post("/job/{job_id}/edit")
    def edit(job_id: int, key: str = Form(...), text: str = Form("")):
        job_or_404(job_id)
        p = latest_or_404(job_id)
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
        cleared = truth.resolve(p["id"], key, "edited")
        db.event(job_id, "edited", truth.item_label(key, load_profile(cfg)))
        return {"ok": True, "text": text, "cleared": cleared,
                "blocking": len(truth.blocking(db.packet(p["id"]).get("truth")))}

    @app.post("/job/{job_id}/confirm")
    def confirm(job_id: int, key: str = Form(...), save_fact: str = Form("")):
        p = latest_or_404(job_id)
        n = truth.resolve(p["id"], key, "confirmed")
        fact_id = None
        if save_fact:
            text = next((i["text"] for i in truth.packet_items(p) if i["key"] == key), "")
            if text:
                fact_id = bank.add_confirmed_fact(cfg, text)
        db.event(job_id, "confirmed", truth.item_label(key, load_profile(cfg)) + (" (saved to bank)" if fact_id else ""))
        return {"ok": True, "cleared": n, "fact_id": fact_id,
                "blocking": len(truth.blocking(db.packet(p["id"]).get("truth")))}

    @app.post("/job/{job_id}/approve")
    def approve(job_id: int):
        job = job_or_404(job_id)
        p = latest_or_404(job_id)
        why = truth.gate(p)
        if why:
            raise HTTPException(409, "Not yet: " + "; ".join(why))
        render.ensure_rendered(p["id"], cfg)
        if job["status"] not in ("applied",):
            db.set_status(job_id, "approved", approved_at=now_iso(), stage=None)
        return RedirectResponse(f"/job/{job_id}/apply", status_code=303)

    @app.post("/job/{job_id}/recheck")
    def recheck(job_id: int):
        """Run the fact check again on the latest version (it never ran, or the AI layer could not)."""
        job_or_404(job_id)
        p = latest_or_404(job_id)
        db.set_stage(job_id, "checking facts")
        db.enqueue("verify", job_id, priority=400, payload={"packet_id": p["id"]})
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
    def skip(job_id: int, reason: str = Form("")):
        job_or_404(job_id)
        db.set_status(job_id, "skipped", skip_reason=reason.strip() or "skipped by you", stage=None)
        return RedirectResponse("/", status_code=303)

    @app.get("/job/{job_id}/file/{kind}")
    def download(job_id: int, kind: str):
        if kind not in ("resume_docx", "resume_pdf", "letter_docx", "letter_pdf"):
            raise HTTPException(404)
        p = latest_or_404(job_id)
        files = render.ensure_rendered(p["id"], cfg)
        path = files.get(kind)
        if not path or not Path(path).exists():
            raise HTTPException(404, "That file could not be built: the browser used for PDFs did not start (run: headstart doctor)")
        return FileResponse(path, filename=Path(path).name)

    # ---- apply kit -----------------------------------------------------

    @app.get("/job/{job_id}/apply", response_class=HTMLResponse)
    def apply_kit(request: Request, job_id: int):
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
        return page(request, "apply.html", nav="inbox", job=job, packet=p,
                    fields=[(k, v) for k, v in fields if v], std=[(k, v) for k, v in std if v not in (None, "")],
                    std_missing=[k for k, v in std if v in (None, "")], letter_text=letter_text,
                    answers=(p or {}).get("answers") or {},
                    blocking=len(truth.blocking((p or {}).get("truth"))),
                    gate=truth.gate(p) if p else [], approved=job["status"] in ("approved", "filled"),
                    filler_busy=filler_lock.locked(), similar=similar, saved=saved,
                    portfolio_url=(cfg.get("portfolio") or {}).get("url"))

    @app.post("/job/{job_id}/prefill")
    def prefill(job_id: int):
        job = job_or_404(job_id)
        p = latest_or_404(job_id)
        why = truth.gate(p)
        if why:
            raise HTTPException(409, "Not yet: " + "; ".join(why))
        if job["status"] not in ("approved", "filled"):
            raise HTTPException(409, "Approve the packet first")
        if not filler_lock.acquire(blocking=False):
            return JSONResponse({"ok": False, "message": "A prefill window is already open on the Headstart computer."}, status_code=409)

        def run():
            try:
                from ..apply.filler import prefill_job
                prefill_job(job_id, cfg)
            except Exception:
                log.exception("prefill failed")
                db.event(job_id, "prefill_error", "the browser could not be driven; see the log")
            finally:
                filler_lock.release()
        threading.Thread(target=run, name="hs-filler", daemon=True).start()
        return {"ok": True, "message": "A browser window is opening on the Headstart computer. It fills the form and stops; you submit."}

    @app.post("/job/{job_id}/submitted")
    def submitted(job_id: int):
        job_or_404(job_id)
        db.set_status(job_id, "applied", applied_at=now_iso(), stage=None,
                      follow_up_at=iso_in(days=cfg["tracking"].get("follow_up_days", 7)))
        try:
            answerlib.save_from_packet(job_id)
        except Exception:
            log.exception("could not save answers to the library")
        return RedirectResponse(f"/job/{job_id}", status_code=303)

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

    # ---- sources -------------------------------------------------------

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, msg: str = ""):
        boards = db.q("SELECT * FROM boards WHERE active=1 ORDER BY failures DESC, company")
        companies = load_companies(cfg)
        from .. import discovery
        return page(request, "sources.html", boards=boards, msg=msg, suggestions=discovery.open_suggestions(),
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
        llm = db.q("SELECT purpose, COUNT(*) n, SUM(ok) ok, AVG(duration_ms) ms, SUM(cost_usd) cost "
                   "FROM llm_calls WHERE ts>=? GROUP BY purpose ORDER BY n DESC", (iso_in(days=-7),))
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
                    calls_today=engine.calls_today() if engine else None,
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
              scanner=scanner, packet_view=packet_view, start_session=start_session)
    register(app, ctx)
    from .setup import register as register_setup
    register_setup(app, ctx)
    return app


class Ctx:
    def __init__(self, **kw):
        self.__dict__.update(kw)
