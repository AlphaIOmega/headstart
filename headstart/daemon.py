"""The always-on process: scanner + workers + dashboard + daily digest."""
from __future__ import annotations

import asyncio
import logging
import signal
from datetime import datetime, timedelta

from . import db, notify, periodic
from .config import Config, apply_overrides
from .scanner import Scanner
from .worker import Worker

log = logging.getLogger(__name__)


async def _digest_loop(cfg: Config, stop: asyncio.Event) -> None:
    while not stop.is_set():
        hhmm = cfg["notify"].get("daily_digest") or ""
        if ":" not in hhmm:
            return
        h, m = (int(x) for x in hhmm.split(":"))
        nowl = datetime.now()
        target = nowl.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= nowl:
            target += timedelta(days=1)
        try:
            await asyncio.wait_for(stop.wait(), timeout=(target - nowl).total_seconds())
            return
        except asyncio.TimeoutError:
            pass
        try:
            await asyncio.to_thread(notify.daily_digest, cfg)
        except Exception:
            log.exception("daily digest failed")


async def _when_listening(server, callback, shutdown) -> None:
    """Call `callback(shutdown)` once uvicorn has bound its socket (the Windows app then records the port)."""
    while not server.started:
        if server.should_exit:
            return
        await asyncio.sleep(0.05)
    try:
        await asyncio.to_thread(callback, shutdown)
    except Exception:
        log.exception("start-up callback failed; shutting down")
        shutdown()


async def run(cfg: Config, engine=None, on_listening=None, sockets=None) -> None:
    """Run until stopped. `on_listening(shutdown)` is called once the dashboard accepts connections;
    `shutdown` may be called from any thread. `sockets`: already-bound listening sockets for the dashboard
    (the Windows app binds its own, exclusively), instead of binding dashboard.host/port here."""
    from . import backup
    note = backup.recover(cfg)             # a restore that stopped part-way is rolled back before anything opens
    if note:
        log.warning(note)
    db.init(cfg.db_path)
    apply_overrides(cfg)
    stop = asyncio.Event()
    scanner = Scanner(cfg)
    worker = Worker(cfg, engine=engine)

    loop = asyncio.get_running_loop()

    def _shutdown_now():
        if not stop.is_set():
            log.info("shutting down")
            stop.set()
            scanner.stop()
            worker.stop()

    def shutdown(*_):
        # Signal handlers run on the loop; the Windows app's stop event arrives on another thread.
        try:
            if asyncio.get_running_loop() is loop:
                _shutdown_now()
                return
        except RuntimeError:
            pass
        loop.call_soon_threadsafe(_shutdown_now)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown)
        except (NotImplementedError, ValueError):
            signal.signal(sig, shutdown)

    import uvicorn
    from .web.app import make_app
    app = make_app(cfg, worker=worker, scanner=scanner)
    dash = cfg["dashboard"]
    tls = {}
    if dash.get("ssl_certfile") and dash.get("ssl_keyfile"):
        tls = {"ssl_certfile": dash["ssl_certfile"], "ssl_keyfile": dash["ssl_keyfile"]}
    from . import security
    plan = security.bind_plan(dash)
    if plan["refused"]:
        log.warning("dashboard stays on this computer: %s (Settings → Phone access)", plan["refused"])
    server = uvicorn.Server(uvicorn.Config(app, host=plan["host"], port=int(dash.get("port", 8765)),
                                           log_level="warning", access_log=False, proxy_headers=False, **tls))
    server.install_signal_handlers = lambda: None

    worker.start()
    tasks = [asyncio.create_task(scanner.run(), name="scanner"),
             asyncio.create_task(server.serve(sockets=sockets), name="dashboard"),
             asyncio.create_task(_digest_loop(cfg, stop), name="digest"),
             asyncio.create_task(periodic.run(cfg, stop, worker.engine), name="periodic")]
    if on_listening:
        tasks.append(asyncio.create_task(_when_listening(server, on_listening, shutdown), name="listening"))
    log.info("Headstart running. Dashboard: %s", dash.get("public_url"))
    await stop.wait()
    server.should_exit = True
    await asyncio.wait(tasks, timeout=8)
    for t in tasks:
        t.cancel()
    log.info("stopped")
