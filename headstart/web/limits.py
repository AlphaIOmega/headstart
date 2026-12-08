"""Request size limits, enforced before a body is read (C2).

A request that declares a larger Content-Length is answered at once with a plain message; one that streams more
than its limit without declaring it is stopped at the limit (HTTP 413) while it is being read, so nothing larger
is ever buffered or spooled. Uploads to Setup → Your history may be up to UPLOAD_LIMIT (a LinkedIn export); every
other request body is a form or a little JSON.
"""
from __future__ import annotations

DEFAULT_LIMIT = 2 * 1024 * 1024
UPLOAD_LIMIT = 205 * 1024 * 1024
LARGER = {"/setup/history/upload": UPLOAD_LIMIT}


class TooLarge(Exception):
    """The body went past its limit while being read."""


def limit_for(path: str) -> int:
    return LARGER.get(path, DEFAULT_LIMIT)


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.0f} MB"


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        limit = limit_for(scope["path"])
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        try:
            declared = int(declared) if declared is not None else None
        except ValueError:
            declared = None
        if declared is not None and declared > limit:
            return await self._refuse(scope, send, limit, headers)
        state = {"seen": 0, "over": False, "started": False}

        async def counted():
            message = await receive()
            if message["type"] == "http.request":
                state["seen"] += len(message.get("body") or b"")
                if state["seen"] > limit:
                    state["over"] = True                 # stop reading here; whatever the app answers is replaced
                    raise TooLarge()
            return message

        async def guarded_send(message):
            if state["over"]:
                if message["type"] == "http.response.start" and not state["started"]:
                    state["started"] = True
                    await self._refuse(scope, send, limit, headers)
                return                                    # the app's own reply to the broken read is dropped
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)
        try:
            await self.app(scope, counted, guarded_send)
        except Exception:
            if not state["over"]:
                raise
            if not state["started"]:
                state["started"] = True
                await self._refuse(scope, send, limit, headers)

    async def _refuse(self, scope, send, limit, headers):
        if b"json" in (headers.get(b"accept") or b""):
            body = ('{"error": "That is larger than %s, so it was not read."}' % _mb(limit)).encode()
            ctype = b"application/json"
        else:
            back = "/setup/history" if scope["path"].startswith("/setup/history") else "/today"
            body = (f"<!doctype html><meta name=viewport content='width=device-width'><title>Too large</title>"
                    f"<main style='font:16px system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem'><h1>That is too "
                    f"large</h1><p>Headstart reads files up to {_mb(limit)}. Nothing was read or saved. For a LinkedIn "
                    f"export, ask LinkedIn for the smaller archive (Profile, Positions, Education and Skills only); for "
                    f"a resume, save it as a PDF or paste its text.</p><p><a href='{back}'>Go back</a></p></main>").encode()
            ctype = b"text/html; charset=utf-8"
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
