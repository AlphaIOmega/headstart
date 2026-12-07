// ---- tabs and lanes ----
// A .tabset holds a .seg of [data-tab] buttons and .pane[data-pane] sections. The chosen tab is
// remembered per page; a link to #something inside a pane opens that pane; on wide screens a
// .tabset.lanes shows every pane side by side (CSS) and the buttons are hidden.
function initTabs(scope) {
  (scope || document).querySelectorAll(".tabset").forEach(ts => {
    const seg = ts.querySelector(":scope > .seg");
    const panes = [...ts.querySelectorAll(":scope > .pane")];
    if (!seg || !panes.length) return;
    const btns = [...seg.querySelectorAll("[data-tab]")];
    const key = "tab:" + location.pathname + ":" + (ts.id || "t");
    const show = (name, remember) => {
      if (!panes.some(p => p.dataset.pane === name)) name = panes[0].dataset.pane;
      panes.forEach(p => p.classList.toggle("on", p.dataset.pane === name));
      btns.forEach(b => { const on = b.dataset.tab === name; b.setAttribute("aria-selected", on); b.tabIndex = on ? 0 : -1; });
      if (remember) { try { sessionStorage.setItem(key, name); } catch (e) {} }
      const on = btns.find(b => b.dataset.tab === name);
      if (on && seg.scrollWidth > seg.clientWidth) {
        const left = on.offsetLeft - seg.offsetLeft - 12;
        if (left < seg.scrollLeft || on.offsetLeft - seg.offsetLeft + on.offsetWidth > seg.scrollLeft + seg.clientWidth)
          seg.scrollTo({ left: Math.max(0, left), behavior: remember ? "smooth" : "auto" });
      }
    };
    btns.forEach(b => {
      b.setAttribute("role", "tab");
      b.onclick = () => show(b.dataset.tab, true);
      b.onkeydown = e => {
        const i = btns.indexOf(b);
        const j = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : null;
        if (j === null) return;
        e.preventDefault();
        const n = btns[(j + btns.length) % btns.length];
        n.focus(); show(n.dataset.tab, true);
      };
    });
    let want = null;
    const h = location.hash.slice(1);
    if (h) {
      const direct = panes.find(p => p.dataset.pane === h);
      const target = direct || (document.getElementById(h) && panes.find(p => p.contains(document.getElementById(h))));
      if (target) want = target.dataset.pane;
    }
    if (!want) { try { want = sessionStorage.getItem(key); } catch (e) {} }
    if (!want) want = ts.dataset.default;
    if (!want) { const busy = btns.find(b => +(b.dataset.count || 0) > 0); want = (busy || btns[0]).dataset.tab; }
    show(want, false);
    if (h && document.getElementById(h)) setTimeout(() => document.getElementById(h).scrollIntoView({ block: "start" }), 30);
  });
}
initTabs();
// Fade the edge of a tab strip that scrolls, so hidden tabs are discoverable.
function segEdges() {
  document.querySelectorAll(".seg").forEach(seg => {
    const upd = () => {
      seg.classList.toggle("fade-r", seg.scrollLeft + seg.clientWidth < seg.scrollWidth - 4);
      seg.classList.toggle("fade-l", seg.scrollLeft > 4);
    };
    upd();
    if (!seg.dataset.edges) { seg.dataset.edges = 1; seg.addEventListener("scroll", upd, { passive: true }); window.addEventListener("resize", upd); }
  });
}
segEdges();
document.addEventListener("click", e => {
  const a = e.target.closest("a[href^='#'][data-open]");
  if (!a) return;
  const t = document.querySelector(`[data-tab="${a.dataset.open}"]`);
  if (t) { e.preventDefault(); t.click(); t.scrollIntoView({ block: "center" }); }
});

// Headstart dashboard. No framework: a few small behaviours.

// ---- live age clocks ----
function ageText(mins) {
  if (mins < 1) return "now";
  if (mins < 60) return Math.floor(mins) + "m";
  if (mins < 60 * 48) return Math.floor(mins / 60) + "h";
  return Math.floor(mins / 1440) + "d";
}
function tick() {
  document.querySelectorAll(".clock[data-ts]").forEach(el => {
    const t = Date.parse(el.dataset.ts);
    if (isNaN(t)) return;
    const mins = Math.max(0, (Date.now() - t) / 60000);
    el.textContent = ageText(mins);
    el.classList.remove("fresh", "warm", "stale");
    el.classList.add(mins < 180 ? "fresh" : mins < 1440 ? "warm" : "stale");
  });
}
tick();
setInterval(tick, 20000);

// ---- copy buttons (work on plain http too, where navigator.clipboard is unavailable) ----
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  return new Promise((resolve, reject) => {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
    document.body.appendChild(ta);
    ta.focus(); ta.select();
    try { document.execCommand("copy") ? resolve() : reject(); } catch (e) { reject(e); }
    ta.remove();
  });
}
document.addEventListener("click", e => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const src = b.dataset.copy ? document.getElementById(b.dataset.copy) : b.closest(".kv").querySelector(".v");
  copyText(src.textContent.trim()).then(() => {
    const old = b.textContent; b.textContent = "Copied";
    setTimeout(() => (b.textContent = old), 1200);
  }).catch(() => { b.textContent = "Select and copy"; });
});

// ---- confirm before leaving a state ----
document.addEventListener("submit", e => {
  const msg = e.target.dataset.confirm;
  if (msg && !confirm(msg)) e.preventDefault();
});

// ---- inbox: refresh the board in place ----
const board = document.getElementById("inbox-body");
if (board) {
  setInterval(() => {
    if (document.hidden) return;
    fetch("/partial/inbox").then(r => r.ok ? r.text() : null).then(html => {
      if (html) { board.innerHTML = html; tick(); initTabs(board); }
    }).catch(() => {});
  }, 15000);
}

// ---- job page: reload when background work finishes ----
const jobEl = document.querySelector("[data-job]");
if (jobEl) {
  const id = jobEl.dataset.job;
  let last = jobEl.dataset.state;
  const editing = () => document.querySelector(".item textarea");
  setInterval(() => {
    if (document.hidden || editing()) return;
    fetch(`/job/${id}/state`).then(r => r.json()).then(s => {
      const now = [s.status, s.stage || "null", s.packet, s.answers].join("|");
      if (now !== last) location.reload();
    }).catch(() => {});
  }, jobEl.dataset.working === "1" ? 4000 : 20000);

  function post(path, data) {
    return fetch(`/job/${id}/${path}`, { method: "POST", body: new URLSearchParams(data) })
      .then(r => r.ok ? r.json() : r.json().then(j => Promise.reject(j)));
  }
  function setBlocking(n) {
    const b = document.getElementById("approve");
    const note = document.getElementById("blocking-note");
    if (b) b.disabled = n > 0;
    if (note) note.textContent = n > 0 ? `${n} flagged line${n === 1 ? "" : "s"} to settle before approving` : "";
  }
  function clearFlags(item) {
    item.querySelectorAll(".flag").forEach(f => f.remove());
    item.classList.remove("flagged", "blocked");
    const v = item.querySelector(".verdict"); if (v) v.remove();
  }

  document.addEventListener("click", e => {
    const item = e.target.closest(".item");
    if (!item) return;
    const key = item.dataset.key;

    if (e.target.matches(".edit")) {
      const p = item.querySelector(".text");
      const original = p.textContent;
      const ta = document.createElement("textarea");
      ta.value = original;
      const bar = document.createElement("div");
      bar.className = "actions";
      bar.innerHTML = '<button class="btn small save">Save</button><button class="btn small ghost cancel">Cancel</button>' +
                      '<small>Clearing the text removes the line.</small>';
      p.hidden = true;
      item.querySelector(".tools").hidden = true;
      p.after(ta, bar);
      ta.style.height = Math.max(90, p.scrollHeight + 30) + "px";
      ta.focus();
      const close = () => { ta.remove(); bar.remove(); p.hidden = false; item.querySelector(".tools").hidden = false; };
      bar.querySelector(".cancel").onclick = close;
      bar.querySelector(".save").onclick = () => {
        post("edit", { key, text: ta.value }).then(r => {
          if (!r.text) { item.remove(); } else { p.textContent = r.text; clearFlags(item); close(); }
          setBlocking(r.blocking);
        }).catch(() => alert("Could not save. Is Headstart reachable?"));
      };
    }

    if (e.target.matches(".confirm")) {
      const save = e.target.dataset.save || "";
      post("confirm", { key, save_fact: save }).then(r => { clearFlags(item); setBlocking(r.blocking); })
        .catch(() => alert("Could not save."));
    }
  });

  const prefill = document.getElementById("prefill");
  if (prefill) prefill.onclick = () => {
    prefill.disabled = true;
    post("prefill", {}).then(r => { document.getElementById("prefill-note").textContent = r.message; })
      .catch(j => { document.getElementById("prefill-note").textContent = (j && (j.message || j.detail)) || "Could not start."; prefill.disabled = false; });
  };
}

// ---- toggles ----
document.addEventListener("click", e => {
  const t = e.target.closest("[data-toggle]");
  if (!t) return;
  const el = document.getElementById(t.dataset.toggle);
  el.hidden = !el.hidden;
  if (!el.hidden) { const f = el.querySelector("textarea, input"); if (f) f.focus(); }
});

// ---- on wide screens the fit details start open; on a phone they stay folded ----
if (window.matchMedia("(min-width: 900px)").matches) {
  document.querySelectorAll("details.wide-open").forEach(d => (d.open = true));
}
