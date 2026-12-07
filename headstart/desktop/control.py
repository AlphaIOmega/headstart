"""The engine's side of the Mac app's control channel: two inherited pipes, nothing that listens.

  app → engine   the engine's stdin, one JSON object per line
                   first line   {"key": "<64 hex>"}  or  {"key": null}   the Keychain settings key
                   then         {"cmd": "entry_key", "id": n}            a one-time sign-in key for the window
                                {"cmd": "set_phone", "on": bool, "id": n} phone access on or off
                                {"cmd": "check_updates", "id": n}        ask GitHub for a newer release
                                {"cmd": "stop"}                          shut down
  engine → app   file descriptor 3, one JSON object per line
                   {"event": "listening", "port", "instance", "version", "phone", "public_url"}
                   {"event": "reply", "id": n, ...}                      answer to a command with an id
                   {"event": "stopping"}

End-of-file on stdin means the app has gone (quit, crashed or killed): the engine shuts down, so it can never
outlive the app. Only the app and the engine hold these pipes, so no other program can send a command or
read a reply. Lines over MAX_LINE bytes, or that are not a JSON object, are dropped and logged.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Callable, IO

log = logging.getLogger("headstart.desktop.control")

MAX_LINE = 64 * 1024
KEY_WAIT = 30                       # seconds to wait for the key line before starting without one


def parse_line(raw: bytes) -> dict | None:
    """One control line as a dict, or None when it is too long, not UTF-8, not JSON or not an object."""
    if len(raw) > MAX_LINE:
        return None
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return msg if isinstance(msg, dict) else None


def _read_line(stream: IO[bytes]) -> bytes | None:
    """The next line without its newline; None at end of file. A line longer than MAX_LINE is read to its
    end and returned as an over-long marker so the caller drops it without buffering it whole."""
    line = stream.readline(MAX_LINE + 1)
    if not line:
        return None
    if len(line) > MAX_LINE and not line.endswith(b"\n"):
        while True:                                  # discard the rest of the over-long line
            more = stream.readline(MAX_LINE + 1)
            if not more or more.endswith(b"\n"):
                break
        return b"x" * (MAX_LINE + 1)
    return line.rstrip(b"\r\n")


class Channel:
    """Reads commands from `inp` on its own thread and writes events to `out`. `handlers` maps a command
    name to a function taking the message and returning a dict (sent back as the reply when the command
    carried an id). `on_eof` runs once when the app's end of the pipe closes."""

    def __init__(self, inp: IO[bytes], out: IO[bytes], handlers: dict[str, Callable[[dict], dict | None]],
                 on_eof: Callable[[], None]):
        self.inp, self.out, self.handlers, self.on_eof = inp, out, handlers, on_eof
        self._wlock = threading.Lock()
        self._closed = False

    # ---- start-up -------------------------------------------------------------------------------

    def read_key(self, timeout: float = KEY_WAIT) -> tuple[bytes | None, bool]:
        """Wait for the first line, the settings key. Returns (key or None, still_connected). A missing,
        malformed or late key means "run without one": secrets then read as blank."""
        from .macsecrets import decode_key
        box: dict = {}

        def first():
            box["line"] = _read_line(self.inp)

        t = threading.Thread(target=first, name="control-key", daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            log.warning("no settings key from the app within %ss; starting without it", timeout)
            # The reader is still blocked on the first line; when it arrives it is simply discarded.
            return None, True
        line = box.get("line")
        if line is None:
            return None, False                       # the app went away before sending anything
        msg = parse_line(line)
        if msg is None or "key" not in msg:
            log.warning("the first control line was not a key; starting without one")
            return None, True
        if msg["key"] is None:
            log.warning("the app could not read the Keychain; secrets read as blank until it can")
            return None, True
        try:
            return decode_key(str(msg["key"])), True
        except ValueError:
            log.warning("the settings key from the app is malformed; starting without it")
            return None, True

    def start(self) -> None:
        threading.Thread(target=self._loop, name="control", daemon=True).start()

    # ---- traffic --------------------------------------------------------------------------------

    def send(self, event: str, **fields) -> None:
        if self._closed:
            return
        data = (json.dumps({"event": event, **fields}, separators=(",", ":")) + "\n").encode("utf-8")
        with self._wlock:
            try:
                self.out.write(data)
                self.out.flush()
            except (OSError, ValueError):
                self._closed = True                  # the app has gone; EOF on stdin follows

    def _loop(self) -> None:
        while True:
            try:
                raw = _read_line(self.inp)
            except (OSError, ValueError):
                raw = None
            if raw is None:
                log.info("the Headstart app closed the control channel")
                self.on_eof()
                return
            msg = parse_line(raw)
            if msg is None:
                log.warning("dropped a malformed control line (%d bytes)", len(raw))
                continue
            self._dispatch(msg)

    def _dispatch(self, msg: dict) -> None:
        cmd = msg.get("cmd")
        handler = self.handlers.get(cmd) if isinstance(cmd, str) else None
        rid = msg.get("id")
        rid = rid if isinstance(rid, int) and not isinstance(rid, bool) else None
        if handler is None:
            log.warning("unknown control command %r", str(cmd)[:40])
            if rid is not None:
                self.send("reply", id=rid, ok=False, error="unknown command")
            return

        def run():
            try:
                result = handler(msg) or {}
                if rid is not None:
                    self.send("reply", id=rid, ok=True, **result)
            except Exception as e:
                log.exception("control command %s failed", cmd)
                if rid is not None:
                    self.send("reply", id=rid, ok=False, error=str(e)[:300])

        # Commands run off the reader thread, so a slow one (an update check) never delays "stop".
        threading.Thread(target=run, name=f"control-{cmd}", daemon=True).start()


def open_pipes() -> tuple[IO[bytes], IO[bytes]]:
    """The engine's stdin and file descriptor 3, as binary streams. Raises OSError if fd 3 is not open (the
    engine was not started by the Mac app)."""
    os.fstat(3)
    out = os.fdopen(3, "wb", buffering=0)
    os.set_inheritable(3, False)                     # never passed on to browsers or AI command tools
    inp = os.fdopen(os.dup(0), "rb")             # buffered: readline without byte-at-a-time reads
    # The engine's children get /dev/null as stdin instead of the control pipe.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.set_inheritable(inp.fileno(), False)
    return inp, out
