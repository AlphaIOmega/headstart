"""The Headstart window: the dashboard in WebView2 (pywebview), its own cookie store, external links in
the person's browser, and closing = hiding (Quit lives in the tray menu)."""
from __future__ import annotations

import logging
import threading
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("headstart.desktop.window")

# Injected on every page load. Links to another origin never navigate the app window: they go to the
# bridge, which opens http(s) addresses in the default browser. Dashboard links stay in the window even
# with target="_blank" (the window has no tabs, and another browser would not be signed in).
LINK_GUARD = r"""
(function () {
  if (window.__headstartLinks) return;
  window.__headstartLinks = true;
  var here = location.origin;
  function route(e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var u;
    try { u = new URL(a.getAttribute('href'), location.href); } catch (_) { return; }
    if (u.origin === here) {
      if (a.target && a.target !== '_self' && !a.hasAttribute('download')) { e.preventDefault(); location.href = u.href; }
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    if ((u.protocol === 'http:' || u.protocol === 'https:') && window.pywebview && window.pywebview.api) {
      window.pywebview.api.open_external(u.href);
    }
  }
  document.addEventListener('click', route, true);
  document.addEventListener('auxclick', route, true);
})();
"""

STARTING_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Headstart</title><style>
:root{color-scheme:light dark;--bg:#f4f2ff;--fg:#1d1b3a;--dim:#5b587a;--a:#6d5cff;--b:#3aa0ff}
@media (prefers-color-scheme:dark){:root{--bg:#120f24;--fg:#ece9ff;--dim:#a29fc2}}
html,body{height:100%;margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
main{height:100%;display:grid;place-items:center;text-align:center}
.ring{width:56px;height:56px;border-radius:50%;margin:0 auto 20px;border:5px solid transparent;
border-top-color:var(--a);border-right-color:var(--b);animation:s 1s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}@media (prefers-reduced-motion:reduce){.ring{animation:none}}
h1{font-size:22px;margin:0 0 6px}p{margin:0;color:var(--dim)}
</style></head><body><main><div><div class="ring"></div><h1>Starting Headstart&hellip;</h1>
<p>MESSAGE</p></div></main></body></html>"""


def status_page(message: str) -> str:
    import html
    return STARTING_PAGE.replace("MESSAGE", html.escape(message))


def external_ok(url: str) -> bool:
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc) and len(url) <= 4096 \
        and not any(c in url for c in "\r\n\t")


class Bridge:
    """The only thing pages in the window can call. pywebview exposes public methods; keep it to one."""

    def open_external(self, url: str) -> bool:
        if not isinstance(url, str) or not external_ok(url):
            log.warning("refused to open a non-web link from the window")
            return False
        webbrowser.open(url)
        return True


class AppWindow:
    def __init__(self, home: Path, title: str = "Headstart"):
        self.home = home
        self.title = title
        self.window = None
        self.base: str | None = None          # http://127.0.0.1:<port> once the dashboard is loaded
        self.quitting = False
        self.on_first_hide = lambda: None
        self._hidden_once = False

    def create(self, hidden: bool, message: str) -> None:
        import webview
        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview.settings["ALLOW_FILE_URLS"] = False
        self.window = webview.create_window(self.title, html=status_page(message), js_api=Bridge(),
                                            width=1280, height=860, min_size=(860, 600), hidden=hidden,
                                            text_select=True, zoomable=True, background_color="#120f24")
        self.window.events.closing += self._on_closing
        self.window.events.loaded += self._on_loaded

    def start(self, on_started) -> None:
        """Run the window loop on this (the main) thread until destroy()."""
        import webview
        webview.start(on_started, gui="edgechromium", private_mode=False,
                      storage_path=str(self.home / "webview"), debug=False)

    # ---- called from other threads (pywebview marshals to its own thread) -----------------------------

    def show(self) -> None:
        if self.window:
            self.window.show()
            self.window.restore()

    def open(self, url: str, base: str) -> None:
        self.base = base
        if self.window:
            self.window.load_url(url)

    def message(self, text: str) -> None:
        if self.window:
            self.base = None
            self.window.load_html(status_page(text))

    def destroy(self) -> None:
        self.quitting = True
        if self.window:
            self.window.destroy()

    # ---- events -----------------------------------------------------------------------------------

    def _on_closing(self):
        if self.quitting:
            return True
        threading.Thread(target=self.window.hide, daemon=True).start()
        if not self._hidden_once:
            self._hidden_once = True
            self.on_first_hide()
        return False                                   # cancel the close: Headstart keeps running

    def _on_loaded(self):
        w = self.window
        try:
            url = w.get_current_url() or ""
        except Exception:
            url = ""
        if self.base and url.startswith(("http://", "https://")) and not (url == self.base or url.startswith(self.base + "/")):
            log.warning("the window left the dashboard; going back")
            w.load_url(self.base + "/")
            return
        try:
            w.evaluate_js(LINK_GUARD)
        except Exception:
            log.exception("could not install the link guard")
