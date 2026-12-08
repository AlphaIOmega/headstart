from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import socket
import sys
from pathlib import Path

import click

from . import bank, db
from .config import (ROOT, Config, load_answers, load_companies, load_config, load_profile,
                     save_companies, save_profile, save_yaml)
from .util import humanize_age


def _logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s  %(message)s", datefmt="%m-%d %H:%M:%S")
    for noisy in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _cfg(ctx) -> Config:
    cfg: Config = ctx.obj["cfg"]
    db.init(cfg.db_path)
    return cfg


def _mark(ok: bool | None) -> str:
    return {True: "ok  ", False: "FIX ", None: "note"}[ok]


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Debug logging")
@click.pass_context
def main(ctx, verbose):
    """Headstart: hear about the roles you want minutes after they post, with a truthful draft ready."""
    _logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["cfg"] = load_config()


# ---- setup ---------------------------------------------------------------

def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "localhost"


@main.command()
@click.pass_context
def init(ctx):
    """Create config/config.yaml with a private push topic and a dashboard password."""
    cfg: Config = ctx.obj["cfg"]
    path = cfg.config_file
    if path.exists() and cfg["dashboard"].get("password") and cfg["notify"]["ntfy"].get("topic"):
        click.echo(f"{path} already exists; leaving it alone.")
        return
    from . import onboarding
    db.init(cfg.db_path)
    onboarding.ensure_basics(cfg)
    port = cfg["dashboard"]["port"]
    click.echo(f"Wrote {path}\n")
    click.echo(f"  dashboard password:  {cfg['dashboard']['password']}")
    click.echo("                       Needed when you open Headstart from your phone. Keep it somewhere safe.")
    click.echo(f"  dashboard address:   http://{_lan_ip()}:{port}  (on your home network)")
    click.echo("  Phone pushes are set up in the browser: run  headstart setup")


@main.command()
@click.option("--no-browser", is_flag=True, help="Print the link instead of opening it")
@click.pass_context
def setup(ctx, no_browser):
    """Open the browser setup: connect an AI, bring in your history, choose what to look for."""
    cfg = _cfg(ctx)
    from . import onboarding
    onboarding.ensure_basics(cfg)
    port = int(cfg["dashboard"].get("port", 8765))
    link = f"http://localhost:{port}/setup/enter?key={onboarding.new_entry_key()}"

    import hashlib
    mine = hashlib.sha256(str(cfg.root.resolve()).encode()).hexdigest()[:12]

    def up() -> bool | None:
        """True = this copy's dashboard answers; None = something else holds the port; False = nothing."""
        import httpx
        try:
            r = httpx.get(f"http://localhost:{port}/health", timeout=3)
        except Exception:
            return False
        try:
            return True if r.json().get("home") == mine else None
        except Exception:
            return None

    def announce():
        click.echo("\nOpen this link in a browser on this computer to continue (it works once, for an hour):\n")
        click.echo(f"  {link}\n")
        if not no_browser:
            import webbrowser
            try:
                webbrowser.open(link)
            except Exception:
                pass

    state = up()
    if state:
        announce()
        return
    if state is None:
        raise click.ClickException(
            f"something else is already using port {port} on this computer (another copy of Headstart, perhaps). "
            "Stop it, or give this copy another port: add  dashboard: {port: 8766}  to config/config.yaml")
    click.echo("Headstart is not running in the background yet, so it is starting here. Leave this window open "
               "while you do the setup;\n`headstart service install` makes it start by itself from then on.")
    import threading
    import time

    def later():
        for _ in range(40):
            time.sleep(0.5)
            if up():
                break
        announce()
    threading.Thread(target=later, daemon=True).start()
    from .daemon import run as daemon_run
    asyncio.run(daemon_run(cfg))


@main.command()
@click.option("--no-ai", is_flag=True, help="Skip the live AI check")
@click.option("--fix", is_flag=True, help="Fix what can be fixed safely (file permissions, folders)")
@click.pass_context
def doctor(ctx, no_ai, fix):
    """Check that everything is configured and working."""
    cfg = _cfg(ctx)
    rows: list[tuple[bool | None, str, str]] = []

    rows.append((cfg.config_file.exists(), "Settings file",
                 str(cfg.config_file) if cfg.config_file.exists() else "missing: run `headstart setup`"))
    topic = cfg["notify"]["ntfy"].get("topic")
    rows.append((bool(topic), "Phone notifications",
                 f"push topic {topic[:14]}… (run `headstart notify-test`)" if topic else "no push topic set: Setup → Your phone"))
    rows.append((bool(cfg["dashboard"].get("password")), "Dashboard password",
                 "set" if cfg["dashboard"].get("password") else "not set: anyone on your network can open it"))

    profile = load_profile(cfg)
    problems = bank.problems(profile)
    rows.append((not problems, "Career bank",
                 f"{len(bank.index(profile))} citable entries" if not problems else "; ".join(problems[:4])))
    if profile.get("open_questions"):
        rows.append((None, "Career bank", f"{len(profile['open_questions'])} open questions to settle (Setup → Check the facts)"))
    from . import onboarding
    rows.append((True if onboarding.is_done(cfg) else None, "Setup",
                 "finished" if onboarding.is_done(cfg) else "not finished: run  headstart setup"))
    rows.append((bool(cfg["search"]["titles"].get("core")), "Job titles",
                 f"{len(cfg['search']['titles'].get('core') or [])} to look for" if cfg["search"]["titles"].get("core")
                 else "none set: Setup → What you want"))
    answers = load_answers(cfg)
    blanks = [k for k, v in answers.items() if v in (None, "")]
    rows.append((None if blanks or not answers else True, "Standard answers",
                 "none yet: Setup → Form answers" if not answers else
                 ("blank, so left for you on each form: " + ", ".join(blanks)) if blanks else "all set"))

    companies = load_companies(cfg)
    live = [c for c in companies if c.get("source") and c.get("board")]
    rows.append((bool(live), "Job boards", f"{len(live)} watched, {len(companies) - len(live)} to check by hand"))

    # The AI engine is checked the way the LaunchAgent runs it (launchd's PATH, not this Terminal's),
    # followed by whether the daemon, its AI lanes and the watchdog are really working. See selfcheck.py.
    from . import selfcheck
    rows += selfcheck.engine_rows(cfg, live=not no_ai)

    channel = (cfg.get("apply") or {}).get("browser_channel") or ""
    browser_name = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(channel, channel or "Chromium")
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()
            b.close()
        rows.append((True, browser_name, "launches (PDFs and form prefill)"))
    except Exception as e:
        from . import browser as _browser
        fix = (f"is {browser_name} installed?" if channel else
               "in Headstart: More → System → Download Chromium" if _browser.mac_app() else
               "run `playwright install chromium`")
        rows.append((False, browser_name, f"{fix} ({str(e).splitlines()[0][:80]})"))

    rows += selfcheck.agent_rows(cfg) + selfcheck.lane_rows(cfg) + selfcheck.watchdog_rows(cfg)
    rows += selfcheck.blind_spot_rows(cfg)

    from . import ops
    loose = ops.loose_permissions(cfg)
    if loose and fix:
        ops.fix_permissions(cfg)
        rows.append((True, "File permissions", "fixed: " + ", ".join(loose)))
    else:
        rows.append((not loose, "File permissions",
                     "private" if not loose else "readable by other users: " + ", ".join(loose) + " (doctor --fix)"))
    nt = cfg["notify"]["ntfy"]
    if "ntfy.sh" in (nt.get("server") or "") and not nt.get("token"):
        rows.append((None, "Push privacy", "public ntfy.sh topic with no access token; pushes show company and title only"))
    rows.append((True if cfg["dashboard"].get("totp_secret") else None, "Sign-in code",
                 "on" if cfg["dashboard"].get("totp_secret") else "off (headstart security totp)"))
    if cfg["radar"].get("enabled"):
        ic = cfg["radar"]["imap"]
        rows.append((bool(ic.get("user") and ic.get("password")), "Reply Radar",
                     f"watching {ic.get('user')} (headstart radar-check)" if ic.get("user") else "enabled but no mailbox set"))
    from . import variants
    vp = variants.problems(cfg)
    if vp:
        rows.append((None, "Resume variants", "; ".join(vp[:2])))
    if fix:
        (cfg.data_dir / "backups").mkdir(exist_ok=True)

    for ok, name, detail in rows:
        click.echo(f"  {_mark(ok)}  {name:<20} {detail}")
    bad = sum(1 for ok, _, _ in rows if ok is False)
    click.echo("\nReady." if not bad else f"\n{bad} thing{'s' if bad != 1 else ''} to fix.")
    sys.exit(1 if bad else 0)


# ---- running -------------------------------------------------------------

@main.command()
@click.option("--log", "log_file", default="", help="Also write the log to this file (used where the service cannot redirect output)")
@click.pass_context
def run(ctx, log_file):
    """Run everything: scanner, AI workers and the dashboard."""
    cfg = _cfg(ctx)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_file, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s", datefmt="%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(handler)
    from .daemon import run as daemon_run
    asyncio.run(daemon_run(cfg))


@main.command()
@click.option("--port", type=int, default=None)
@click.pass_context
def serve(ctx, port):
    """Run only the dashboard (no scanning, no AI)."""
    cfg = _cfg(ctx)
    import uvicorn
    from .web.app import make_app
    from . import security
    uvicorn.run(make_app(cfg), host=security.bind_plan(cfg["dashboard"])["host"],
                port=port or int(cfg["dashboard"].get("port", 8765)), log_level="warning")


@main.command()
@click.option("--score", is_flag=True, help="Also run the AI steps for what is found")
@click.pass_context
def scan(ctx, score):
    """Scan every board once and show what matched."""
    cfg = _cfg(ctx)
    from .scanner import scan_once
    from .worker import Worker
    result = asyncio.run(scan_once(cfg))
    click.echo(f"{result['ok']}/{result['boards']} boards answered in {result['seconds']}s: "
               f"{result['new']} new postings, {result['matched']} matched your titles.")
    w = Worker(cfg)
    while w.run_one(exclude=None if score else db.LLM_KINDS):
        pass
    rows = db.q("SELECT * FROM jobs WHERE status IN ('new','ready') ORDER BY backlog, fresh_at DESC LIMIT 60")
    for j in rows:
        age = humanize_age(j.get("fresh_at") or j.get("first_seen_at"))
        fit = f"fit {j['fit_score']}" if j.get("fit_score") is not None else (j.get("stage") or "")
        click.echo(f"  {age:>4}  {j['tier'][:4]:<4} {j['title'][:44]:<44} {j['company'][:16]:<16} "
                   f"{(j['location'] or '')[:26]:<26} {fit}")
    if not rows:
        click.echo("  Nothing matching is open right now.")


@main.command("notify-test")
@click.pass_context
def notify_test(ctx):
    """Send a test push to your phone."""
    cfg = _cfg(ctx)
    from .notify import notify_test as send
    click.echo("Sent. Check your phone." if send(cfg) else "Failed. Is a push topic set? See Setup → Your phone.")


@main.command()
@click.argument("url")
@click.option("--company", default="")
@click.option("--title", default="")
@click.option("--location", default="")
@click.pass_context
def add(ctx, url, company, title, location):
    """Add a role by URL (one you found on LinkedIn, say)."""
    cfg = _cfg(ctx)
    from . import pipeline
    job_id = asyncio.run(pipeline.add_from_ats_url(cfg, url))
    if job_id is None:
        company = company or click.prompt("Company")
        title = title or click.prompt("Title")
        location = location or click.prompt("Location", default="")
        click.echo("Paste the job description, then press Ctrl-D:")
        description = sys.stdin.read()
        job_id = pipeline.add_manual(cfg, url, company, title, location, description.strip())
    job = db.job(job_id)
    click.echo(f"Added: {job['title']} at {job['company']} (job {job_id}). It will be scored on the next worker pass.")


@main.command()
@click.pass_context
def status(ctx):
    """Counts of where everything stands."""
    cfg = _cfg(ctx)
    counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
    click.echo("Jobs:   " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) if counts else "No jobs yet.")
    click.echo(f"Queue:  {db.queue_depth() or 'empty'}")
    last = db.scalar("SELECT MAX(last_ok_at) FROM boards")
    click.echo(f"Boards: {db.scalar('SELECT COUNT(*) FROM boards WHERE active=1') or 0} active, "
               f"last scan {humanize_age(last) + ' ago' if last else 'never'}")
    from . import pipeline
    down = pipeline.engine_down()
    if down:
        click.echo(f"AI:     paused until {down['until']} ({down.get('reason')})")


@main.command()
@click.option("--clear", is_flag=True, help="Remove the demo job")
@click.pass_context
def demo(ctx, clear):
    """Run one made-up role through the whole pipeline with canned AI responses."""
    cfg = _cfg(ctx)
    from . import pipeline
    from .llm import MockEngine
    from .worker import Worker
    old = db.job_by_uid("manual:https://example.com/demo")
    if old:
        for table, col in (("packets", "job_id"), ("events", "job_id"), ("tasks", "job_id"), ("jobs", "id")):
            db.x(f"DELETE FROM {table} WHERE {col}=?", (old["id"],))
    if clear:
        click.echo("Demo job removed.")
        return
    job_id = pipeline.add_manual(
        cfg, "https://example.com/demo", "Example Co (demo)", "Solutions Engineer", "Remote - US",
        "Demo posting. We need a Solutions Engineer to run technical discovery, deliver product "
        "demonstrations, answer RFPs and scope integrations over REST APIs and SSO for higher-education customers.")
    Worker(cfg, engine=MockEngine(cfg)).drain()
    job = db.job(job_id)
    click.echo(f"Demo job {job_id} is '{job['status']}'. Open {cfg['dashboard']['public_url']}/job/{job_id} "
               "(start the dashboard with `headstart serve` or `headstart run`).")
    click.echo("Its text is canned, not written by the model. Remove it with `headstart demo --clear`.")


# ---- companies -----------------------------------------------------------

@main.group()
def companies():
    """The list of companies to watch."""


@companies.command("list")
@click.pass_context
def companies_list(ctx):
    cfg = ctx.obj["cfg"]
    for c in load_companies(cfg):
        where = f"{c['source']}/{c['board']}" if c.get("source") else "check by hand (see `headstart careers`)"
        click.echo(f"  {c.get('tier', 'normal'):<7}{c['name']:<28}{where}")


@companies.command("add")
@click.argument("name")
@click.option("--domain", default="", help="example.com")
@click.option("--careers-url", default="")
@click.option("--tier", default="normal", type=click.Choice(["hot", "normal", "slow"]))
@click.pass_context
def companies_add(ctx, name, domain, careers_url, tier):
    """Add a company and find its job board."""
    cfg = ctx.obj["cfg"]
    from .sources.resolver import resolve
    comps = load_companies(cfg)
    if any(c["name"].lower() == name.lower() for c in comps):
        click.echo(f"{name} is already on the list.")
        return
    entry = {"name": name, "tier": tier}
    if domain:
        entry["domain"] = domain
    if careers_url:
        entry["careers_url"] = careers_url
    hit = asyncio.run(resolve(entry, cfg))
    if hit.get("source"):
        entry.update(source=hit["source"], board=hit["board"])
        click.echo(f"Found {hit['source']}/{hit['board']} with {hit.get('count', '?')} open jobs ({hit.get('via')}).")
    else:
        entry["watch_manually"] = True
        click.echo(f"No readable job board found ({hit.get('unresolved')}). Saved as one to check by hand.")
    comps.append(entry)
    save_companies(cfg, comps)


@companies.command("resolve")
@click.option("--all", "everything", is_flag=True, help="Re-verify boards that are already resolved too")
@click.pass_context
def companies_resolve(ctx, everything):
    """Retry companies with no job board, and optionally re-verify the rest."""
    cfg = ctx.obj["cfg"]
    import httpx
    from .sources.resolver import resolve
    comps = load_companies(cfg)
    todo = [c for c in comps if everything or not (c.get("source") and c.get("board"))]

    async def go():
        changed = 0
        async with httpx.AsyncClient(follow_redirects=True,
                                     headers={"User-Agent": cfg["scan"]["user_agent"]}) as client:
            for c in todo:
                hit = await resolve(c, cfg, client)
                if hit.get("source"):
                    if (c.get("source"), c.get("board")) != (hit["source"], hit["board"]):
                        c.update(source=hit["source"], board=hit["board"])
                        c.pop("watch_manually", None)
                        changed += 1
                    click.echo(f"  ok    {c['name']:<28}{hit['source']}/{hit['board']} ({hit.get('count', '?')} jobs)")
                else:
                    click.echo(f"  none  {c['name']:<28}{hit.get('unresolved')}")
        return changed
    changed = asyncio.run(go())
    if changed:
        save_companies(cfg, comps)
    click.echo(f"{changed} updated.")


@companies.command("check")
@click.pass_context
def companies_check(ctx):
    """Show each board's health from the last scans."""
    _cfg(ctx)
    for b in db.q("SELECT * FROM boards WHERE active=1 ORDER BY failures DESC, company"):
        state = f"FAILING x{b['failures']}: {b['last_error']}" if b["failures"] else \
            f"{b['last_count']} jobs, checked {humanize_age(b['last_ok_at'])} ago" if b["last_ok_at"] else "not scanned yet"
        click.echo(f"  {b['company']:<26}{b['source']:<16}{state}")


# ---- profile -------------------------------------------------------------

@main.command()
@click.argument("names", nargs=-1)
@click.option("--apply", "apply_", is_flag=True, help="Record the findings and attach what is safe to (default: only print)")
@click.option("--force", is_flag=True, help="With --apply: also write a run that is held by the sanity bound")
@click.pass_context
def careers(ctx, names, apply_, force):
    """Companies with no readable job board: look for a board, or a careers page Headstart can read.

    Prints a dry run unless --apply. NAMES limits it to those companies."""
    cfg = _cfg(ctx)
    from . import careers as cw
    res = cw.run(cfg, only=list(names) or None, dry_run=not apply_, force=force,
                 progress=lambda d, n: click.echo(f"  checked {d}/{n}", err=True))
    for f in sorted(res["findings"], key=lambda f: (f["kind"], f["company"].lower())):
        click.echo(f"  {f['kind']:<8} {f['company']:<24} {f['detail']}")
    for line in cw.plan_text(res["plan"]):
        click.echo(line)
    if not apply_:
        click.echo("Dry run, nothing written. `headstart careers --apply` records this and attaches the safe ones.")
    elif res["held"]:
        click.echo("Held: nothing attached. Read the list above, then `headstart careers --apply --force`.")
    else:
        if force and res["plan"]["held"]:
            click.echo("Written anyway because of --force:")
        for line in res["applied"]:
            click.echo("  " + line)


@main.command()
@click.option("--apply", "apply_", is_flag=True, help="Write the plan to companies.yaml (default: only print it)")
@click.option("--force", is_flag=True, help="With --apply: also write a plan that is held by a sanity bound")
@click.pass_context
def tiers(ctx, apply_, force):
    """Show (dry run) or apply the automatic board-tier changes."""
    from . import discovery
    cfg = _cfg(ctx)
    plan = discovery.plan_tiers(cfg)
    for line in discovery.tier_plan_text(plan):
        click.echo(line)
    if not apply_:
        click.echo("Dry run: nothing written. `headstart tiers --apply` writes it.")
        return
    if plan["held"] and not force:
        raise click.ClickException("held by a sanity bound; read the plan above, then add --force if it is right")
    done = discovery.tune_tiers(cfg, force=True)
    click.echo(f"Wrote {len(done)} change(s) to companies.yaml.")


@main.group()
def profile():
    """The career bank."""


@profile.command("check")
@click.pass_context
def profile_check(ctx):
    """Validate config/profile.yaml."""
    cfg = ctx.obj["cfg"]
    p = load_profile(cfg)
    problems = bank.problems(p)
    if problems:
        click.echo("Fix before drafting:")
        for x in problems:
            click.echo(f"  - {x}")
    else:
        click.echo(f"Usable: {len(p.get('experiences', []))} jobs, {len(bank.index(p))} citable entries, "
                   f"{len(p.get('skills', []))} skills.")
    for q in p.get("open_questions") or []:
        click.echo(f"  ? {q}")
    sys.exit(1 if problems else 0)


@profile.command("show")
@click.pass_context
def profile_show(ctx):
    """Print the career bank as the model reads it."""
    click.echo(bank.as_text(load_profile(ctx.obj["cfg"])))


@profile.command("import")
@click.argument("files", nargs=-1, type=click.Path(exists=True))
@click.pass_context
def profile_import(ctx, files):
    """Build a draft career bank from resume files (.docx, .pdf, .txt) using the AI engine."""
    cfg = _cfg(ctx)
    if not files:
        raise click.UsageError("Give one or more resume files.")
    texts = []
    for f in files:
        p = Path(f)
        if p.suffix.lower() == ".docx":
            from docx import Document
            texts.append("\n".join(par.text for par in Document(str(p)).paragraphs if par.text.strip()))
        elif p.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            texts.append("\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages))
        else:
            texts.append(p.read_text(errors="ignore"))
    from .llm import EngineError, build_engine
    from .prompts import IMPORT_SCHEMA, import_prompt
    joined = "\n\n".join(f"=== {Path(f).name} ===\n{t}" for f, t in zip(files, texts))
    try:
        from . import persona
        out = build_engine(cfg).call("import", import_prompt(joined, persona.skill_categories(cfg)), IMPORT_SCHEMA,
                                     model=cfg["ai"]["models"].get("import", "opus"))
    except EngineError as e:
        raise click.ClickException(str(e))
    out.setdefault("confirmed_facts", [])
    out.setdefault("never_claim", [])
    out.setdefault("never_phrases", [])
    target = cfg.path("profile")
    if target.exists():
        backup = target.with_suffix(".yaml.bak")
        shutil.copy(target, backup)
        click.echo(f"Existing bank saved as {backup.name}")
    save_profile(cfg, out, allow_shrink=True)   # a deliberate rebuild; the old bank is in the .bak above
    click.echo(f"Wrote {target}. Read it through: it is a draft, and drafts only cite what is in it.")
    for q in out.get("open_questions") or []:
        click.echo(f"  ? {q}")


# ---- backups, watchdog, security ----------------------------------------------

def _daemon_running() -> bool:
    from . import service
    return bool(service.status().get("running"))


@main.command()
@click.pass_context
def backup(ctx):
    """Back up the database, config and packets into one archive now."""
    cfg = _cfg(ctx)
    from .ops import backup as do_backup
    path = do_backup(cfg)
    click.echo(f"Backed up to {path} ({path.stat().st_size / 1e6:.1f} MB)")


@main.command()
@click.argument("archive", type=click.Path(exists=True), required=False)
@click.option("--with-config", is_flag=True, help="Also put back config/ (settings, career bank, answers)")
@click.option("--force", is_flag=True, help="Restore even if the background service seems to be running")
@click.option("--undo", is_flag=True, help="Put back the data the last restore replaced")
@click.option("--recover", is_flag=True, help="Finish rolling back a restore that was interrupted")
@click.option("--list", "show", is_flag=True, help="List the backups Headstart knows about, with what they hold")
@click.pass_context
def restore(ctx, archive, with_config, force, undo, recover, show):
    """Put a backup back. Stop Headstart first. Works without the dashboard."""
    from . import backup as bk
    cfg = ctx.obj["cfg"]
    if show:
        rows = bk.list_all(cfg)
        click.echo(f"Backups in {bk.backup_dir(cfg)}:" if rows else f"No backups in {bk.backup_dir(cfg)} yet.")
        for r in rows:
            what = f"{r['jobs']} roles, {r['packets']} packet versions" if r["jobs"] is not None else "older format"
            click.echo(f"  {r['name']}  {r['bytes'] / 1e6:.1f} MB  {what}")
        return
    if recover:
        click.echo(bk.recover(cfg) or "No interrupted restore to recover.")
        return
    if _daemon_running() and not force:
        raise click.ClickException("Headstart is running. Stop it first:  headstart service stop")
    if undo:
        click.confirm("Put back the data from before the last restore?", abort=True)
        try:
            click.echo(bk.undo(cfg))
        except bk.RestoreError as e:
            raise click.ClickException(str(e))
        return
    if not archive:
        raise click.ClickException("Name the archive to restore (see:  headstart restore --list)")
    m = bk.read_manifest(Path(archive)) or {}
    counts = (m.get("database") or {}).get("counts") or {}
    if counts:
        click.echo(f"{Path(archive).name}: {counts.get('jobs', 0)} roles, {counts.get('packets', 0)} packet versions, "
                   f"made {m.get('created_at', '?')}.")
    click.confirm(f"Replace the current database{' and config' if with_config else ''} with {Path(archive).name}? "
                  "The current data is kept aside and can be put back with  headstart restore --undo", abort=True)
    try:
        out = bk.restore(Path(archive), cfg, with_config=with_config)
    except bk.RestoreError as e:
        raise click.ClickException(f"Not restored: {e}")
    click.echo("Restored: " + ", ".join(out["restored"]))
    click.echo(f"The data it replaced is in {out['previous']} (headstart restore --undo puts it back).")
    if out["secrets_left_out"]:
        click.echo("Enter these again in Settings (they are never stored in a backup in plain text): "
                   + ", ".join(out["secrets_left_out"]))
    click.echo("Every dashboard sign-in was cleared; sign in again.")


@main.command()
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None, help="Where to write the .zip")
@click.pass_context
def diagnostics(ctx, output):
    """Write a support bundle with secrets and personal details removed (works without the dashboard)."""
    from datetime import datetime
    from . import diagnostics as diag
    cfg = _cfg(ctx)
    out = Path(output or f"headstart-diagnostics-{datetime.now():%Y%m%d-%H%M}.zip")
    out.write_bytes(diag.bundle(cfg))
    click.echo(f"Wrote {out}. Open it to check what it holds before you send it.")


@main.command()
@click.pass_context
def watchdog(ctx):
    """Check the daemon's heartbeat and push to your phone if it has stopped (run every 5 minutes by the service)."""
    cfg = ctx.obj["cfg"]
    from .ops import watchdog as check
    click.echo(check(cfg))


@main.group()
def security():
    """Dashboard security settings."""


def _set_secret(cfg, section: str, key: str, value: str) -> None:
    """Write one secret setting: encrypted through save_settings on Windows, else edited in place so the
    file's comments survive."""
    from . import secretbox
    if secretbox.available():
        from .onboarding import save_settings
        save_settings(cfg, {section: {key: value}})
    else:
        from .config import set_config_line
        set_config_line(cfg.config_file, section, key, value)


@security.command("totp")
@click.option("--off", is_flag=True, help="Turn the sign-in code off")
@click.pass_context
def security_totp(ctx, off):
    """Turn on a six-digit code from an authenticator app as a second sign-in step."""
    from .security import new_secret, otpauth_uri, totp
    cfg = ctx.obj["cfg"]
    if off:
        _set_secret(cfg, "dashboard", "totp_secret", "")
        click.echo("Sign-in code turned off. Restart Headstart for it to take effect.")
        return
    secret = new_secret()
    click.echo("Add this to your authenticator app (1Password, Google Authenticator, Authy):\n")
    click.echo(f"  Setup key:  {secret}")
    click.echo(f"  Or as a link: {otpauth_uri(secret)}\n")
    code = click.prompt("Type the six-digit code the app now shows, to confirm", default="", show_default=False)
    from .security import verify
    if not verify(secret, code):
        raise click.ClickException(f"That code did not match (expected something like {totp(secret)[:2]}…). Nothing changed.")
    _set_secret(cfg, "dashboard", "totp_secret", secret)
    click.echo("Saved to config.yaml. Restart Headstart:  headstart service restart")


@main.command("radar-check")
@click.pass_context
def radar_check(ctx):
    """Sign in to the Reply Radar mailbox (read-only) and show what it would pick up."""
    cfg = _cfg(ctx)
    from .radar import fetch, match_jobs, rule_kind
    try:
        msgs = fetch(cfg, limit=80)
    except Exception as e:
        raise click.ClickException(f"Mailbox: {e}")
    click.echo(f"Read {len(msgs)} recent messages (nothing marked read).")
    db.kv_del("radar_seen_uids")      # let the daemon look at them properly
    for m in msgs:
        hits = match_jobs(m, cfg)
        if hits:
            kind, _ = rule_kind(m["subject"], m["snippet"])
            click.echo(f"  {hits[0][1]['company']:<20} {kind or '?':<11} {m['subject'][:60]}")


# ---- the background service ------------------------------------------------------------------

@main.group()
def service():
    """Start Headstart at login and keep it running (LaunchAgent, systemd user unit or scheduled task)."""


@service.command("install")
@click.option("--no-start", is_flag=True, help="Write the files but do not start it")
@click.option("--replace", is_flag=True, help="Take over from another copy of Headstart that starts at login")
@click.pass_context
def service_install(ctx, no_start, replace):
    """Set Headstart (and its watchdog) up to start at login. Safe to run again."""
    from . import service as svc
    try:
        lines = svc.install(ctx.obj["cfg"], start=not no_start, replace=replace)
    except svc.OtherCopy as e:
        raise click.ClickException(f"another copy of Headstart ({e}) already starts at login on this computer. "
                                   "To switch to this copy instead:  headstart service install --replace")
    for line in lines:
        click.echo("  " + line)


@service.command("uninstall")
def service_uninstall():
    """Stop Headstart and remove it from login."""
    from . import service as svc
    for line in svc.uninstall():
        click.echo("  " + line)


@service.command("status")
def service_status():
    """Is the background service installed and running?"""
    from . import service as svc
    st = svc.status()
    click.echo(f"{st['detail']}" + (f" (pid {st['pid']})" if st.get("pid") else ""))
    sys.exit(0 if st["running"] else 1)


def _control(action: str):
    from . import service as svc
    ok, msg = svc.control(action)
    click.echo(msg)
    sys.exit(0 if ok else 1)


@service.command("start")
def service_start():
    """Start the background service."""
    _control("start")


@service.command("stop")
def service_stop():
    """Stop the background service."""
    _control("stop")


@service.command("restart")
def service_restart():
    """Restart the background service (after an update, or a change to config.yaml)."""
    _control("restart")
