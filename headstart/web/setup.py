"""Setup: the browser wizard a new person walks through once, and can come back to from Settings.

Every step is its own page and saves on its own. Long jobs (reading documents, suggesting and adding
companies, the trial run) run in a background thread and the page polls /setup/state. The wizard
itself never sends anything anywhere except to the AI the person connected and, for the phone step,
their own ntfy topic.
"""
from __future__ import annotations

import asyncio
import re
import logging
from urllib.parse import quote

from fastapi import Body, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import bank, db, discovery, notify, persona, pipeline, security
from .. import prices as price_list
from .. import onboarding as ob
from ..config import ConfigGuard, load_answers, load_companies, load_profile, save_companies, timezone_name
from ..llm import DEFAULT_PRICES, PROVIDERS, TIERS, EngineError, TIER_WHY, check_models, engine_label, price, probe, provider
from .more import bg_state, run_bg

log = logging.getLogger(__name__)

# Tasks grouped the way a person thinks about them, for the per-task model choice.
TASK_GROUPS = [
    ("Scoring new roles", "Runs for every posting that matches your titles, so speed and cost matter most.", ["score"]),
    ("Drafting resumes and letters", "The writing people will read. Worth your strongest model.", ["draft", "import"]),
    ("Fact-checking drafts", "Compares each drafted line with your career bank.", ["verify"]),
    ("Form answers and follow-ups", "Short writing: application questions, follow-up and thank-you notes.",
     ["answer", "followup", "thanks", "gap"]),
    ("Interview prep", "Prep sheets, story bank, mock interviews, negotiation briefs, case studies.",
     ["prep", "stories", "mock", "negotiate", "case", "learn"]),
    ("Background lookups", "Company cards, reply sorting, company suggestions.",
     ["intel", "radar", "glassdoor", "discover", "equity", "funding"]),
    ("Ask", "The Ask page (and its \"think harder\" option).", ["ask", "ask_deep"]),
]
TIER_OF = {"haiku": "fast", "sonnet": "balanced", "opus": "strong", "fast": "fast", "balanced": "balanced", "strong": "strong"}
TIER_WORD = {"fast": "haiku", "balanced": "sonnet", "strong": "opus"}
FEATURES = [
    ("tools", "Staff tools on company cards", "Shows what each company's own staff use (email, chat, meetings, laptops) with the evidence, and marks your preferences. Never used to score a role."),
    ("equity", "Equity and company-stage calculators", "For offers with stock: company stage from public filings and range calculators. Ranges, not predictions, not financial advice."),
    ("areas", "Compare areas", "Score the places you might live against your own household's criteria and cost of living."),
    ("portfolio", "Portfolio", "Case studies written from your career bank and a small site you can host yourself."),
]


def _back(path: str, msg: str = "") -> RedirectResponse:
    path, hash_, frag = path.partition("#")          # the message goes before "#tab", or the server never sees it
    sep = "&" if "?" in path else "?"
    return RedirectResponse(path + (f"{sep}msg={quote(msg)}" if msg else "") + hash_ + frag, status_code=303)


def _json_error(e: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "message": str(e)}, status_code=status)


def register(app: FastAPI, h) -> None:
    cfg, page, engine = h.cfg, h.page, h.engine

    def basics(request: Request, resp):
        """Make the push topic and dashboard password if this install has none. The browser that is
        doing the setup is signed in at that moment, so the new password does not lock it out."""
        if "dashboard password" in ob.ensure_basics(cfg):
            h.start_session(resp, request)
        return resp

    def wiz(request: Request, step: str, msg: str = "", **ctx):
        steps = ob.progress(cfg)
        i = ob.STEP_KEYS.index(step)
        return page(request, f"setup_{step}.html", nav="setup", step=step, steps=steps, msg=msg,
                    wiz_done=ob.is_done(cfg), prev_step=ob.STEP_KEYS[i - 1] if i else None,
                    next_step=ob.STEP_KEYS[i + 1] if i + 1 < len(ob.STEP_KEYS) else None,
                    step_no=i + 1, step_count=len(ob.STEPS), alerts=[], **ctx)

    def after(step: str, msg: str = "") -> RedirectResponse:
        ob.mark(step)
        i = ob.STEP_KEYS.index(step)
        nxt = ob.STEP_KEYS[min(i + 1, len(ob.STEP_KEYS) - 1)]
        return _back(f"/setup/{nxt}", msg)

    # ---- getting in ------------------------------------------------------------------------

    @app.get("/setup/enter")
    def enter(request: Request, key: str = "", next: str = "/setup"):
        """The link the installer prints (and the Windows app window opens). Works once, until it expires,
        and only from this computer. `next` must be a path on this dashboard."""
        client = request.client.host if request.client else ""
        target = next if security.local_path(next) else "/setup"
        if client not in ("127.0.0.1", "::1", "localhost") or not ob.use_entry_key(key):
            return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
        resp = RedirectResponse(target, status_code=303)
        h.start_session(resp, request)
        return resp

    @app.get("/setup")
    def setup_home(request: Request):
        if not ob.is_done(cfg):
            ob.begin()
            if not ob.state().get("mode") and not ob.state().get("steps"):
                return RedirectResponse("/setup/start", status_code=303)
        return RedirectResponse(f"/setup/{ob.next_step(cfg) if not ob.is_done(cfg) else 'you'}", status_code=303)

    # ---- 0. two ways to start, and a sample to look at first ------------------------------------

    @app.get("/setup/start", response_class=HTMLResponse)
    def start(request: Request, msg: str = ""):
        ob.begin()
        return page(request, "setup_start.html", nav="setup", msg=msg, alerts=[])

    @app.post("/setup/start")
    def start_choice(request: Request, mode: str = Form("prepare")):
        mode = mode if mode in ("watch", "prepare") else "prepare"
        ob._save_state(mode=mode)
        return basics(request, RedirectResponse("/setup/watch" if mode == "watch" else "/setup/you", status_code=303))

    @app.get("/setup/watch", response_class=HTMLResponse)
    def watch(request: Request, msg: str = ""):
        t = cfg["search"]
        return page(request, "setup_watch.html", nav="setup", msg=msg, alerts=[],
                    core=", ".join(t["titles"].get("core") or []), remote=t.get("remote_us", True),
                    areas="\n".join(a["name"] + (": " + ", ".join(a.get("match") or []) if a.get("match") else "")
                                    for a in t.get("areas") or []))

    @app.post("/setup/watch")
    def watch_save(request: Request, core: str = Form(""), remote: str = Form(""), areas: str = Form(""),
                   employer: str = Form(""), where: str = Form(""), job_url: str = Form(""), job_company: str = Form(""),
                   job_title: str = Form(""), job_location: str = Form(""), job_text: str = Form("")):
        """The short path: what to look for, where, and one employer or one role. No career bank, AI or phone."""
        titles = [t.strip().lower() for t in re.split(r"[,\n]", core) if t.strip()]
        if not titles:
            return _back("/setup/watch", "Add at least one job title to look for.")
        area_list = ob.parse_areas(areas)
        if not remote and not area_list:
            return _back("/setup/watch", "Tick remote, or add at least one place you would work.")
        has_role = bool(job_url.strip() or (job_company.strip() and job_title.strip()))
        if not employer.strip() and not has_role:
            return _back("/setup/watch", "Add one employer to watch, or one role you found yourself.")
        ob.save_settings(cfg, {"search": {"titles": {"core": titles}, "remote_us": bool(remote), "areas": area_list}})
        notes, job_id = [], None
        if employer.strip():
            notes.append(_add_employer(employer.strip(), where.strip()))
        if has_role:
            if job_url.strip():
                try:
                    job_id = asyncio.run(pipeline.add_from_ats_url(cfg, job_url.strip()))
                except Exception as e:
                    log.warning("watch path: add by URL failed: %s", e)
            if job_id is None:
                if not (job_company.strip() and job_title.strip()):
                    return _back("/setup/watch", "Headstart cannot read that link by itself. Add the company and the "
                                                 "job title (and paste the description if you have it).")
                job_id = pipeline.add_manual(cfg, job_url.strip(), job_company.strip(), job_title.strip(),
                                             job_location.strip(), job_text.strip())
            notes.append("Saved the role you added.")
        ob._save_state(mode="watch")
        ob.mark("target")
        ob.finish()
        db.event(None, "setup_watch", ", ".join(titles))
        target = f"/job/{job_id}" if job_id else "/jobs"
        return basics(request, _back(target, " ".join(notes) + " Headstart is watching. To have it draft "
                                     "applications too, finish Prepare an application in Settings."))

    def _add_employer(name: str, where: str) -> str:
        comps = load_companies(cfg)
        if any(c["name"].lower() == name.lower() for c in comps):
            return f"{name} is already watched."
        entry: dict = {"name": name, "tier": "normal"}
        if where.startswith("http"):
            entry["careers_url"] = where
        elif where:
            entry["domain"] = where.replace("https://", "").replace("http://", "").strip("/")
        from ..sources.resolver import resolve
        try:
            hit = asyncio.run(resolve(entry, cfg))
        except Exception as e:
            hit = {"unresolved": str(e)}
        if hit.get("source"):
            entry.update(source=hit["source"], board=hit["board"])
            msg = f"Watching {name}: found its {hit['source']} job board."
        else:
            entry["watch_manually"] = True
            msg = (f"{name}'s board needs a manual check: Headstart could not read it, so it is listed under "
                   "Careers pages for you to open.")
        comps.append(entry)
        save_companies(cfg, comps)
        return msg

    @app.get("/setup/demo", response_class=HTMLResponse)
    def demo(request: Request):
        """A self-contained sample: built in memory from fixed data. Nothing is saved, sent or asked of an AI."""
        from .. import demo as demo_mod
        return page(request, "demo.html", nav="setup", alerts=[], d=demo_mod.sample())

    @app.get("/setup/state")
    def setup_state():
        return {"read": bg_state("setup-read"), "companies": bg_state("setup-companies"),
                "suggest": bg_state("setup-suggest"), "trial": bg_state("setup-trial"),
                "industries": bg_state("setup-industries"),
                "trial_result": db.kv_get("setup:trial"), "progress": db.kv_get("setup:progress") or {},
                "open": len(discovery.open_suggestions()), "watching": len(load_companies(cfg))}

    # ---- 1. you ----------------------------------------------------------------------------

    @app.get("/setup/you", response_class=HTMLResponse)
    def you(request: Request, msg: str = ""):
        return wiz(request, "you", msg, ident=ob.typed_identity(cfg), wants=db.kv_get("setup:wants") or "",
                   app_title=persona.app_name(cfg))

    @app.post("/setup/you")
    def you_save(request: Request, name: str = Form(""), email: str = Form(""), phone: str = Form(""), location: str = Form(""),
                 linkedin: str = Form(""), website: str = Form(""), github: str = Form(""), wants: str = Form("")):
        if not name.strip():
            return _back("/setup/you", "Type your name first.")
        url = ob.linkedin_url(linkedin)
        if linkedin.strip() and not url:
            return _back("/setup/you", "That does not look like a LinkedIn profile address. It should look like "
                                       "linkedin.com/in/your-name. Leave it blank if you have none.")
        ob.set_identity({"name": name, "email": email, "phone": phone, "location": location, "linkedin": url,
                         "website": website, "github": github})
        db.kv_set("setup:wants", " ".join(wants.split())[:2000])
        profile = load_profile(cfg)
        if profile.get("experiences"):         # an existing bank: contact details can be saved straight away
            profile["identity"] = {**(profile.get("identity") or {}), **{k: v for k, v in ob.typed_identity(cfg).items()}}
            ob.save_bank(cfg, profile)
        return basics(request, after("you"))

    # ---- 2. AI connection ------------------------------------------------------------------

    def ai_view() -> dict:
        ai = cfg["ai"]
        models = ai.get("models") or {}
        groups = []
        for title, blurb, tasks in TASK_GROUPS:
            tiers = {TIER_OF.get(str(models.get(t, "sonnet")).lower()) for t in tasks}
            groups.append({"title": title, "blurb": blurb, "tasks": tasks,
                           "tier": tiers.pop() if len(tiers) == 1 else "mixed"})
        return {"providers": PROVIDERS, "current": provider(cfg), "label": engine_label(cfg),
                "key_mask": ob.mask(ai.get("api_key")), "base_url": ai.get("base_url") or "",
                "tiers": ai.get("tiers") or {}, "groups": groups, "tier_names": TIERS,
                "prices": ai.get("prices") or {}, "spend_cap": ai.get("daily_spend_limit_usd") or 0,
                "call_cap": ai.get("daily_call_limit"), "custom_label": ai.get("label") or "",
                "local_context": ai.get("local_context"),
                "default_prices": {**{k: list(v) for k, v in DEFAULT_PRICES.items()},
                                   **{m: list(p) for m in (ai.get("tiers") or {}).values() if m and (p := price(cfg, m))}},
                "why": TIER_WHY}

    @app.get("/setup/ai", response_class=HTMLResponse)
    def ai_page(request: Request, msg: str = ""):
        return wiz(request, "ai", msg, **ai_view())

    def ai_settings(payload: dict) -> dict:
        name = str(payload.get("engine") or "").strip()
        if name not in PROVIDERS or name == "mock":
            raise ValueError("Pick one of the connections first.")
        key = str(payload.get("api_key") or "").strip()
        if not key and name == provider(cfg):
            key = cfg["ai"].get("api_key") or ""          # blank box = keep the saved key
        base = str(payload.get("base_url") or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            raise ValueError("The address should start with http:// or https://")
        tiers = {t: str((payload.get("tiers") or {}).get(t) or "").strip() for t in TIERS}
        return {"engine": name, "api_key": key if PROVIDERS[name]["kind"] == "api" else "",
                "base_url": base if PROVIDERS[name]["kind"] in ("api", "local") else "", "tiers": tiers}

    @app.post("/setup/ai/test")
    def ai_test(payload: dict = Body(...)):
        try:
            ai = ai_settings(payload)
        except ValueError as e:
            return _json_error(e)
        if not any(ai["tiers"].values()):
            ai["tiers"] = {}
        out = probe(cfg, ai, live=True)
        out["experimental"] = bool(PROVIDERS[ai["engine"]].get("experimental"))
        out["prices"] = {m["id"]: list(p) for m in out.get("models") or [] if (p := price(cfg, m["id"]))}
        if out.get("ok"):
            db.kv_set("setup:verified", {"engine": ai["engine"], "ids": [m["id"] for m in out.get("models") or []],
                                         "at": ob.now_iso()})
        return out

    def unrunnable(ai: dict) -> dict[str, str]:
        """Chosen models that will not run with this key. Models the last Test connection proved, within
        the hour, are not asked again."""
        if PROVIDERS[ai["engine"]]["kind"] != "api":
            return {}
        seen = db.kv_get("setup:verified") or {}
        fresh = seen.get("engine") == ai["engine"] and str(seen.get("at") or "") >= ob.iso_in(hours=-1)
        todo = [m for m in dict.fromkeys(ai["tiers"].values()) if m and not (fresh and m in (seen.get("ids") or []))]
        return {m: r for m, r in check_models(cfg, ai, todo).items() if r not in ("ok", "busy")} if todo else {}

    @app.post("/setup/ai")
    def ai_save(payload: dict = Body(...)):
        try:
            ai = ai_settings(payload)
            label = " ".join(str(payload.get("label") or "").split())[:24]
            prices = None if "prices" not in payload else {}
            for model, pair in (payload.get("prices") or {}).items():
                if not str(model).strip() or pair in (None, "", [], ["", ""]):
                    continue
                a, b = float(pair[0]), float(pair[1])
                if not (0 <= a <= 1000 and 0 <= b <= 1000):
                    raise ValueError("Prices are US dollars per million tokens, between 0 and 1000.")
                prices[str(model).strip()] = [a, b]
            cap = float(payload.get("spend_cap") or 0)
            calls = int(payload.get("call_cap") or cfg["ai"].get("daily_call_limit") or 250)
            if cap < 0 or not 10 <= calls <= 5000:
                raise ValueError("The daily caps must be positive (calls between 10 and 5000).")
        except (ValueError, TypeError, IndexError) as e:
            return _json_error(e if isinstance(e, ValueError) and str(e) else ValueError("Check the numbers you typed."))
        if PROVIDERS[ai["engine"]]["kind"] != "plan" and ai["engine"] != "anthropic" and not any(ai["tiers"].values()):
            return _json_error(ValueError("Press Test connection and choose a model first."))
        bad = unrunnable(ai)
        if bad:
            return _json_error(ValueError("This key cannot run " + "; ".join(f"{m} ({why})" for m, why in bad.items())
                                          + ". Press Test connection again and choose from the list."))
        changes = {**ai, "label": label, "daily_spend_limit_usd": cap, "daily_call_limit": calls}
        if prices is not None:
            changes["prices"] = prices
        ob.save_settings(cfg, {"ai": changes})
        if PROVIDERS[ai["engine"]]["kind"] in ("api", "plan"):
            run_bg("prices", lambda: price_list.refresh(cfg))
        from .. import pipeline
        pipeline.mark_engine_up()
        ob.mark("ai")
        return {"ok": True, "label": engine_label(cfg), "next": "/setup/history"}

    @app.post("/setup/ai/tasks")
    def ai_tasks(payload: dict = Body(...)):
        models = dict(cfg["ai"].get("models") or {})
        for title, _, tasks in TASK_GROUPS:
            tier = (payload.get("groups") or {}).get(title)
            if tier in TIER_WORD:
                for t in tasks:
                    models[t] = TIER_WORD[tier]
        ob.save_settings(cfg, {"ai": {"models": models}})
        return {"ok": True}

    # ---- 3. history: LinkedIn, resumes, cover letters ---------------------------------------

    @app.get("/setup/history", response_class=HTMLResponse)
    def history(request: Request, msg: str = ""):
        ident = ob.typed_identity(cfg)
        return wiz(request, "history", msg, sources=ob.sources(), linkedin=ident.get("linkedin") or "",
                   export=ob.linkedin_export(), requested=ob.linkedin_requested(), limits=ob.MAX_PER_KIND, connected=provider(cfg) != "none", label=engine_label(cfg),
                   draft=bool(ob.draft()), has_bank=bool(load_profile(cfg).get("experiences")),
                   notes=db.kv_get("setup:notes") or [], state=bg_state("setup-read"))

    @app.post("/setup/history/upload")
    async def history_upload(kind: str = Form("resume"), files: list[UploadFile] = None):
        kind = kind if kind in ("linkedin", "resume", "letter") else "resume"
        added, problems = [], []
        for f in files or []:
            if not f.filename:
                continue
            cap = ob.MAX_ARCHIVE if f.filename.lower().endswith(".zip") else ob.MAX_UPLOAD
            if not f.filename.lower().endswith(".zip") and not ob.room_for(kind, f.filename):
                problems.append(f"{f.filename} was not added. " + ob.full_message(kind))
                continue
            data = await f.read(cap + 1)                 # never more than one byte past the limit
            try:
                if f.filename.lower().endswith(".zip"):
                    li = await asyncio.to_thread(ob.read_linkedin_export, data)
                    ob.set_linkedin_export(li)
                    added.append(f"{f.filename} (LinkedIn export: {len(li['positions'])} positions, {len(li['skills'])} skills)")
                else:
                    text = await asyncio.to_thread(ob.read_file, f.filename, data)
                    if kind == "linkedin" and f.filename.lower().endswith(".pdf"):
                        for i in reversed([i for i, s in enumerate(ob.sources())
                                           if s["kind"] == "linkedin" and s["name"].lower().endswith(".pdf")]):
                            ob.remove_source(i)
                    ob.add_source(kind, f.filename, text)
                    added.append(f.filename)
            except (ob.Unreadable, ob.Full) as e:
                problems.append(str(e))
        msg = ("Added " + ", ".join(added) + ". " if added else "") + " ".join(problems)
        return _back("/setup/history", msg or "Choose a file first.")

    @app.post("/setup/history/paste")
    def history_paste(kind: str = Form("pasted"), name: str = Form(""), text: str = Form("")):
        if len(text.strip()) < 40:
            return _back("/setup/history", "Paste a little more than that.")
        kind = kind if kind in ("linkedin", "resume", "letter", "pasted") else "pasted"
        try:
            ob.add_source(kind, name.strip() or {"linkedin": "LinkedIn profile (pasted)", "letter": "Cover letter (pasted)",
                                                 "resume": "Resume (pasted)"}.get(kind, "Pasted text"), text)
        except ob.Full as e:
            return _back("/setup/history", str(e))
        return _back("/setup/history", "Added.")

    @app.post("/setup/history/linkedin-later")
    def history_linkedin_later(on: str = Form("1")):
        """The person asked LinkedIn for their data export: remind them on Today until it is added."""
        ob.set_linkedin_requested(on == "1")
        return _back("/setup/history", "Noted. Today will remind you to add the export when it arrives." if on == "1"
                     else "No more reminders about the LinkedIn export.")

    @app.post("/setup/history/remove")
    def history_remove(index: int = Form(-1), export: str = Form("")):
        if export:
            db.kv_del("setup:linkedin")
        else:
            ob.remove_source(index)
        return _back("/setup/history")

    @app.post("/setup/history/read")
    def history_read():
        if not (ob.sources() or ob.linkedin_export()):
            return _back("/setup/history", "Add your LinkedIn profile, a resume or some pasted text first.")
        run_bg("setup-read", lambda: ob.build_draft(engine(), cfg))
        return _back("/setup/history")

    # ---- 4. review -------------------------------------------------------------------------

    @app.get("/setup/review", response_class=HTMLResponse)
    def review(request: Request, msg: str = ""):
        d = ob.draft()
        profile = d or load_profile(cfg)
        if not profile:
            profile = ob.tidy({"identity": ob.typed_identity(cfg)})
        profile = {**profile, "identity": {**(profile.get("identity") or {}),
                                           **{k: v for k, v in (db.kv_get("setup:identity") or {}).items() if v}}}
        return wiz(request, "review", msg, bank=profile, is_draft=bool(d), categories=persona.skill_categories(cfg),
                   problems=bank.problems(profile), notes=db.kv_get("setup:notes") or [], choices=ob.question_choices(),
                   connected=provider(cfg) != "none", label=engine_label(cfg))

    @app.post("/setup/review/settle")
    async def review_settle(payload: dict = Body(...)):
        """The person's answers to the open questions → the bank with them applied, back into the editor."""
        try:
            current = ob.tidy(payload.get("bank") or {}, keep=load_profile(cfg))
            return {"ok": True, **await asyncio.to_thread(ob.settle, engine(), cfg, current, payload.get("answers") or [])}
        except ValueError as e:
            return _json_error(e)
        except EngineError as e:
            return _json_error(ValueError(f"{engine_label(cfg)} could not apply the answers: {e}"), 502)

    @app.post("/setup/review")
    def review_save(payload: dict = Body(...)):
        try:
            profile = ob.tidy(payload.get("bank") or {}, keep=load_profile(cfg))
        except Exception as e:
            log.exception("could not read the reviewed bank")
            return _json_error(ValueError(f"That could not be saved ({type(e).__name__})."))
        problems = bank.problems(profile)
        if problems and not payload.get("anyway"):
            return JSONResponse({"ok": False, "problems": problems,
                                 "message": "A few things are needed before drafts can be written: " + "; ".join(problems[:4])},
                                status_code=409)
        try:
            ob.save_bank(cfg, profile)
        except ConfigGuard as e:
            return _json_error(e)
        db.kv_del("setup:identity")
        ob.mark("review")
        return {"ok": True, "next": "/setup/target", "entries": len(bank.index(profile))}

    # ---- 5. what you want -------------------------------------------------------------------

    @app.get("/setup/target", response_class=HTMLResponse)
    def target(request: Request, msg: str = ""):
        prop, t, s = ob.proposal(), cfg.get("target") or {}, cfg["search"]
        profile = load_profile(cfg)
        ticked, words, other = ob.exclude_state(cfg)
        fresh = not s["titles"].get("core")

        def pick(saved, proposed):
            return saved if saved not in (None, "", []) else (proposed if fresh else saved)
        sal = s.get("salary") or {}
        return wiz(request, "target", msg, proposed=bool(prop) and fresh, label=engine_label(cfg),
                   connected=provider(cfg) != "none",
                   v={"role": pick(t.get("role"), prop.get("role")), "summary": pick(t.get("summary"), prop.get("summary")),
                      "core": pick(s["titles"].get("core"), prop.get("core_titles")) or [],
                      "adjacent": pick(s["titles"].get("adjacent"), prop.get("adjacent_titles")) or [],
                      "sectors": pick(t.get("sectors"), prop.get("sectors")) or [],
                      "background": pick(t.get("background"), prop.get("background")) or "",
                      "levels": t.get("levels") or [], "level_hint": prop.get("level") if fresh else "",
                      "interview_themes": pick(t.get("interview_themes"), prop.get("interview_themes")) or "",
                      "no_management": bool(t.get("no_management")),
                      "guard_titles": pick(profile.get("guard_titles"), prop.get("guard_titles")) or [],
                      "never_claim": pick(profile.get("never_claim"), prop.get("never_claim")) or [],
                      "remote": s.get("remote_us", True), "areas": ob.areas_text(s.get("areas") or []),
                      "floor": sal.get("floor") or "", "pay_target": sal.get("target") or "",
                      "ask_low": sal.get("ask_low") or "", "ask_high": sal.get("ask_high") or "",
                      "ticked": ticked, "words": words, "other": other},
                   levels=ob.LEVELS, choices=ob.EXCLUDE_CHOICES, home=(profile.get("identity") or {}).get("location") or "")

    @app.post("/setup/target")
    async def target_save(request: Request):
        form = await request.form()
        data = {k: form.get(k) for k in form.keys()}
        data["levels"] = form.getlist("levels")
        data["exclude_ticked"] = form.getlist("exclude_ticked")
        try:
            ob.save_target(cfg, data)
        except (ValueError, ConfigGuard) as e:
            return _back("/setup/target", str(e))
        ob.write_guidance(cfg, ob.proposal().get("voice"))
        return after("target")

    @app.post("/setup/target/areas")
    def target_areas(payload: dict = Body(...)):
        places = [p for p in (str(x).strip() for x in payload.get("places") or []) if p][:8]
        if not places:
            return _json_error(ValueError("Type a city or area first."))
        try:
            return {"ok": True, "text": ob.areas_text(ob.expand_areas(places, engine(), cfg))}
        except EngineError as e:
            return _json_error(e, 502)

    # ---- 6. standard answers ----------------------------------------------------------------

    @app.get("/setup/answers", response_class=HTMLResponse)
    def answers(request: Request, msg: str = ""):
        have = load_answers(cfg)
        ident = (load_profile(cfg).get("identity") or {})
        sal = cfg["search"].get("salary") or {}
        hints = {"linkedin_profile": ident.get("linkedin") or "",
                 "salary_expectations": f"${sal['ask_low']:,}–${sal['ask_high']:,}" if sal.get("ask_low") and sal.get("ask_high") else ""}
        return wiz(request, "answers", msg, fields=ob.ANSWER_FIELDS,
                   values={k: have.get(k) if have.get(k) not in (None, "") else hints.get(k, "") for k, _, _ in ob.ANSWER_FIELDS})

    @app.post("/setup/answers")
    async def answers_save(request: Request):
        form = await request.form()
        ob.save_answers(cfg, {k: form.get(k) or "" for k in form.keys()})
        return after("answers")

    # ---- 7. companies -------------------------------------------------------------------------

    @app.get("/setup/companies", response_class=HTMLResponse)
    def companies(request: Request, msg: str = ""):
        sug = discovery.open_suggestions()
        watched = load_companies(cfg)
        from ..prompts_more import EMPLOYER_KINDS
        return wiz(request, "companies", msg, suggestions=[s for s in sug if s["kind"] == "company"],
                   board_sugs=[s for s in sug if s["kind"] == "job_board"], kept_boards=discovery.job_boards(),
                   higher_ed=discovery.higher_ed(),
                   industries=db.kv_get("discover:industries") or [], prefs=discovery.prefs(), kinds=EMPLOYER_KINDS,
                   areas=[a["name"] for a in cfg["search"].get("areas") or []], role=persona.role(cfg) or "your kind of role",
                   packs=[{**p, "count": len(p["companies"])} for p in discovery.packs()],
                   watched=watched, readable=sum(1 for c in watched if c.get("source") and c.get("board")),
                   connected=provider(cfg) != "none", label=engine_label(cfg),
                   states={"suggest": bg_state("setup-suggest"), "companies": bg_state("setup-companies"),
                           "industries": bg_state("setup-industries")},
                   prog=db.kv_get("setup:progress") or {})

    @app.post("/setup/companies/industries")
    def companies_industries():
        run_bg("setup-industries", lambda: discovery.industries(cfg, engine()))
        return _back("/setup/companies")

    @app.post("/setup/companies/suggest")
    async def companies_suggest(request: Request):
        form = await request.form()
        how, pack = str(form.get("how") or "ai"), str(form.get("pack") or "")
        if how == "pack":
            n = discovery.from_pack(cfg, pack or None)
            return _back("/setup/companies", f"{n} companies from the starter pack are listed below. Tick the ones to watch.")
        from ..prompts_more import EMPLOYER_KINDS
        if how == "more":
            choice = discovery.prefs()
        else:
            own = [w for w in (" ".join(x.split())[:40] for x in str(form.get("own") or "").split(",")) if w]
            choice = {"industries": list(dict.fromkeys([str(x)[:40] for x in form.getlist("industry")] + own))[:25],
                      "kinds": [k for k in form.getlist("kind") if k in EMPLOYER_KINDS],
                      "local": bool(form.get("local"))}
            db.kv_set("discover:prefs", choice)
        run_bg("setup-suggest", lambda: discovery.from_ai(cfg, engine(), choice, count=40))
        return _back("/setup/companies")

    def add_many(ids: list[int]) -> None:
        done, problems = 0, []
        for i, sid in enumerate(ids):
            db.kv_set("setup:progress", {"done": i, "total": len(ids)})
            try:
                discovery.accept(sid, cfg)
                done += 1
            except (ConfigGuard, KeyError) as e:
                problems.append(str(e))
            except Exception as e:
                log.warning("could not add suggestion %s: %s", sid, e)
                problems.append(f"{type(e).__name__}")
        # Companies with no job board of a known kind: look for a careers page Headstart can read
        # itself. The person has just asked for these, so what is safe to attach is attached.
        found = 0
        manual = [c["name"] for c in load_companies(cfg) if not (c.get("source") and c.get("board"))]
        if manual:
            db.kv_set("setup:progress", {"done": len(ids), "total": len(ids), "pages": len(manual)})
            try:
                from .. import careers
                before = sum(1 for c in load_companies(cfg) if c.get("source") and c.get("board"))
                careers.run(cfg, only=manual, dry_run=False, force=True)
                found = sum(1 for c in load_companies(cfg) if c.get("source") and c.get("board")) - before
            except Exception as e:
                log.warning("careers-page pass during setup failed: %s", e)
        db.kv_set("setup:progress", {"done": len(ids), "total": len(ids), "added": done, "problems": problems[:5],
                                     "pages_found": found})

    @app.post("/setup/companies/add")
    async def companies_add(request: Request):
        form = await request.form()
        ids = [int(x) for x in form.getlist("sid") if str(x).isdigit()][:400]
        if not ids:
            return _back("/setup/companies", "Tick at least one company first.")
        db.kv_set("setup:progress", {"done": 0, "total": len(ids)})
        run_bg("setup-companies", lambda: add_many(ids))
        return _back("/setup/companies")

    @app.post("/setup/companies/boards")
    async def companies_boards(request: Request):
        """Keep the ticked job boards; the others shown with them are let go (not suggested again)."""
        form = await request.form()
        keep = {int(x) for x in form.getlist("bid") if str(x).isdigit()}
        shown = {int(x) for x in form.getlist("shown") if str(x).isdigit()}
        kept = 0
        for sid in sorted(shown | keep):
            row = db.q1("SELECT kind, status FROM suggestions WHERE id=?", (sid,))
            if not row or row["kind"] != "job_board" or row["status"] != "open":
                continue
            if sid in keep:
                discovery.accept(sid, cfg)
                kept += 1
            else:
                discovery.dismiss(sid)
        return _back("/setup/companies", f"Kept {kept} job board{'s' if kept != 1 else ''}. They are under Sources → Job boards."
                     if kept else "No job boards kept.")

    @app.post("/setup/companies/dismiss")
    def companies_dismiss():
        db.x("UPDATE suggestions SET status='dismissed', updated_at=? WHERE status='open' AND kind='company'", (ob.now_iso(),))
        return _back("/setup/companies", "Cleared the list.")

    @app.post("/setup/companies/manual")
    def companies_manual(name: str = Form(...), where: str = Form("")):
        name, where = name.strip(), where.strip()
        comps = load_companies(cfg)
        if any(c["name"].lower() == name.lower() for c in comps):
            return _back("/setup/companies", f"{name} is already on the list.")
        entry: dict = {"name": name, "tier": "normal"}
        if where.startswith("http"):
            entry["careers_url"] = where
        elif where:
            entry["domain"] = where.replace("https://", "").replace("http://", "").strip("/")
        from ..sources.resolver import resolve
        try:
            hit = asyncio.run(resolve(entry, cfg))
        except Exception as e:
            hit = {"unresolved": str(e)}
        if hit.get("source"):
            entry.update(source=hit["source"], board=hit["board"])
            msg = f"Added {name}: found its {hit['source']} job board with {hit.get('count', '?')} open jobs."
        else:
            entry["watch_manually"] = True
            msg = (f"Added {name}, but Headstart could not find a job board it can read there. "
                   "It is listed under More → Careers pages for you to check yourself.")
        comps.append(entry)
        save_companies(cfg, comps)
        return _back("/setup/companies", msg)

    @app.post("/setup/companies/done")
    def companies_done():
        return after("companies")

    # ---- 8. phone ------------------------------------------------------------------------------

    @app.get("/setup/phone", response_class=HTMLResponse)
    def phone(request: Request, msg: str = ""):
        made = ob.ensure_basics(cfg)
        n, d = cfg["notify"], cfg["dashboard"]
        from ..cli import _lan_ip
        resp = wiz(request, "phone", msg, ntfy=n["ntfy"], quiet=n.get("quiet_hours") or {}, digest=n.get("daily_digest") or "",
                   public_url=d.get("public_url") or "", lan=f"http://{_lan_ip()}:{d.get('port', 8765)}",
                   tz=timezone_name(cfg), password_set=bool(d.get("password")), password=d.get("password") or "",
                   remote_on=bool(security.bind_plan(d)["mode"]))
        if "dashboard password" in made:
            h.start_session(resp, request)
        return resp

    @app.post("/setup/phone")
    def phone_save(request: Request, server: str = Form("https://ntfy.sh"), topic: str = Form(""), token: str = Form(""),
                   public_url: str = Form(""), quiet_start: str = Form(""), quiet_end: str = Form(""),
                   digest: str = Form(""), tz: str = Form(""), new_password: str = Form(""), new_password2: str = Form("")):
        import re
        if new_password or new_password2:
            if new_password != new_password2:
                return _back("/setup/phone", "The two passwords are different. Type the same one in both boxes.")
            if len(new_password) < 8:
                return _back("/setup/phone", "Choose a password of at least 8 characters.")
            if len(new_password) > 200 or new_password.strip() != new_password:
                return _back("/setup/phone", "Choose a password with no spaces at the start or end, under 200 characters.")
        topic = topic.strip()
        if topic and not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", topic):
            return _back("/setup/phone", "A topic is 6 to 64 letters, digits, dashes or underscores.")
        for t in (quiet_start, quiet_end, digest):
            if t.strip() and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t.strip()):
                return _back("/setup/phone", f"\"{t}\" is not a time. Use 24-hour times like 22:30.")
        server = server.strip().rstrip("/") or "https://ntfy.sh"
        if not server.startswith(("http://", "https://")):
            return _back("/setup/phone", "The server address should start with https://")
        if tz.strip():
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(tz.strip())
            except Exception:
                return _back("/setup/phone", f"\"{tz}\" is not a time zone name. Use one like America/Chicago.")
        ntfy = {"server": server, "topic": topic or cfg["notify"]["ntfy"].get("topic")}
        if token.strip():
            ntfy["token"] = token.strip()
        changes: dict = {"notify": {"ntfy": ntfy, "daily_digest": digest.strip(),
                                    "quiet_hours": {"start": quiet_start.strip() or "23:00", "end": quiet_end.strip() or "06:30"}},
                         "calendar": {"timezone": tz.strip()}}
        if public_url.strip():
            if not public_url.strip().startswith(("http://", "https://")):
                return _back("/setup/phone", "The dashboard address should start with http:// or https://")
            changes["dashboard"] = {"public_url": public_url.strip().rstrip("/")}
        if new_password and new_password != cfg["dashboard"].get("password"):
            changes.setdefault("dashboard", {})["password"] = new_password
        ob.save_settings(cfg, changes)
        if new_password:
            # Every other signed-in device has to sign in again with the new password; this browser stays in.
            import hashlib
            mine = request.cookies.get("hs_session") or ""
            keep = "session:" + hashlib.sha256(mine.encode()).hexdigest() if mine else ""
            db.x("DELETE FROM kv WHERE k LIKE 'session:%' AND k<>?", (keep,))
        return after("phone", "Your new dashboard password is saved." if new_password else "")

    @app.post("/setup/phone/test")
    def phone_test():
        ok = notify.notify_test(cfg)
        return {"ok": bool(ok), "message": "Sent. It should reach your phone within a few seconds." if ok else
                "The push could not be sent. Check the topic and your internet connection."}

    # ---- 9. extras ------------------------------------------------------------------------------

    @app.get("/setup/extras", response_class=HTMLResponse)
    def extras(request: Request, msg: str = ""):
        r = cfg["radar"]
        return wiz(request, "extras", msg, features=FEATURES, on=cfg.get("features") or {}, radar=r,
                   radar_pw=ob.mask((r.get("imap") or {}).get("password")), prefer=cfg["intel"].get("prefer") or {},
                   app_title=persona.app_name(cfg), goal=cfg["today"].get("daily_goal"),
                   integrations=", ".join(cfg["intel"].get("integrations") or []))

    @app.post("/setup/extras")
    async def extras_save(request: Request):
        form = await request.form()
        feats = {k: bool(form.get(f"feature_{k}")) for k, _, _ in FEATURES}
        title = " ".join(str(form.get("app_name") or "").split())[:30] or "Headstart"
        radar = {"enabled": bool(form.get("radar_enabled"))}
        imap = {"host": str(form.get("imap_host") or "").strip() or "imap.gmail.com",
                "user": str(form.get("imap_user") or "").strip()}
        if str(form.get("imap_password") or "").strip():
            imap["password"] = str(form.get("imap_password")).strip()
        radar["imap"] = imap
        if radar["enabled"] and not (imap["user"] and (imap.get("password") or (cfg["radar"].get("imap") or {}).get("password"))):
            return _back("/setup/extras", "Reply Radar needs the mailbox address and an app password, or switch it off.")
        prefer = {k: " ".join(str(form.get(f"prefer_{k}") or "").split())[:40] for k in ("chat", "meetings", "laptop")}
        ob.save_settings(cfg, {"features": feats, "app": {"name": title}, "radar": radar,
                               "intel": {"prefer": prefer, "integrations": ob._list(form.get("integrations") or "")[:8]}})
        return after("extras")

    # ---- 10. try it -----------------------------------------------------------------------------

    def browser_status(c):
        from .. import browser
        return browser.status(c)

    @app.get("/setup/finish", response_class=HTMLResponse)
    def finish(request: Request, msg: str = ""):
        profile = load_profile(cfg)
        watched = load_companies(cfg)
        todo = [p for p in ob.progress(cfg) if not p["done"] and p["key"] in ("ai", "review", "target")]
        from .. import service
        return wiz(request, "finish", msg, trial=db.kv_get("setup:trial"), state=bg_state("setup-trial"),
                   label=engine_label(cfg), connected=provider(cfg) != "none", todo=todo,
                   experimental=bool((PROVIDERS.get(provider(cfg)) or {}).get("experimental")),
                   kind=(PROVIDERS.get(provider(cfg)) or {}).get("kind"),
                   free_tier=bool((PROVIDERS.get(provider(cfg)) or {}).get("free_tier")),
                   summary={"entries": len(bank.index(profile)), "titles": len(cfg["search"]["titles"].get("core") or []),
                            "boards": sum(1 for c in watched if c.get("source") and c.get("board")), "companies": len(watched),
                            "topic": bool(cfg["notify"]["ntfy"].get("topic"))},
                   blanks=[label for k, label, _ in ob.ANSWER_FIELDS if not load_answers(cfg).get(k)],
                   service=service.status(), browser=browser_status(cfg))

    @app.post("/setup/finish/trial")
    def finish_trial():
        if bank.problems(load_profile(cfg)):
            return _back("/setup/finish", "Finish the \"Check the facts\" step first.")
        db.kv_del("setup:trial")

        def trial():
            price_list.refresh(cfg)            # so the trial can say what it cost (or would have, on a plan)
            return ob.run_trial(engine(), cfg, progress=lambda s: db.kv_set("setup:progress", {"trial": s}))
        run_bg("setup-trial", trial)
        return _back("/setup/finish")

    @app.post("/setup/finish/trial/clear")
    def finish_trial_clear():
        ob.clear_trial()
        db.kv_del("setup:trial")
        return _back("/setup/finish", "Removed the sample.")

    @app.post("/setup/finish")
    def finish_done():
        need = [p["label"] for p in ob.progress(cfg) if not p["done"] and p["key"] in ("ai", "review", "target")]
        if need:
            return _back("/setup/finish", "Still needed before Headstart can work: " + ", ".join(need) + ".")
        ob.mark("finish")
        ob.finish()
        db.x("UPDATE boards SET next_due_at=? WHERE active=1", (ob.now_iso(),))
        phone = bool(((cfg.get("notify") or {}).get("ntfy") or {}).get("topic"))
        return _back("/today", f"Setup is done. {persona.app_name(cfg)} is watching your companies; new matches "
                               + ("will reach your phone and appear on Today." if phone else "will appear on Today."))
