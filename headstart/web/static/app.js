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
    const text = ageText(mins);
    if (el.dataset.ago) el.textContent = text === "now" ? "just now" : text + " ago";
    else if (el.querySelector(".vh")) el.childNodes.forEach(n => { if (n.nodeType === 3) n.textContent = text; });
    else el.textContent = text;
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

// ---- a persistent "updates are ready" status, announced once, that never moves focus ----
function updatesBar(anchor, text, label, onShow) {
  let bar = document.getElementById("updates");
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "updates"; bar.className = "updates"; bar.setAttribute("role", "status");
    anchor.before(bar);
  }
  if (bar.dataset.text === text) return;
  bar.dataset.text = text;
  bar.innerHTML = "";
  const msg = document.createElement("span"); msg.textContent = text;
  const btn = document.createElement("button"); btn.type = "button"; btn.className = "btn small"; btn.textContent = label;
  btn.onclick = () => { bar.remove(); onShow(); };
  bar.append(msg, btn);
}

// ---- inbox: refresh the board in place, without pulling the rug ----
// Only a real change (a row added, removed or moved to another state) counts; the clocks tick on their own.
// While focus is inside the list, the change waits behind an "Updates are ready" button instead of
// replacing the rows under the keyboard or the screen reader.
const board = document.getElementById("inbox-body");
if (board) {
  const signature = root => [...root.querySelectorAll("[data-row]")].map(r =>
    r.dataset.row + ":" + ((r.querySelector(".state") || {}).textContent || "") + ":" + r.closest(".pane")?.dataset.pane).join("|");
  let shown = signature(board);
  const apply = html => {
    const y = window.scrollY;
    board.innerHTML = html; tick(); initTabs(board); segEdges();
    window.scrollTo(0, y);
    shown = signature(board);
  };
  setInterval(() => {
    if (document.hidden) return;
    fetch("/partial/inbox").then(r => r.ok ? r.text() : null).then(html => {
      if (!html) return;
      const next = document.createElement("div"); next.innerHTML = html;
      const sig = signature(next);
      if (sig === shown) return;
      const busy = board.contains(document.activeElement) && document.activeElement !== document.body;
      if (!busy) { apply(html); return; }
      const added = [...next.querySelectorAll("[data-row]")].filter(r => !board.querySelector(`[data-row="${r.dataset.row}"]`)).length;
      updatesBar(board, added ? `${added} new or changed role${added === 1 ? "" : "s"}` : "The list has changed",
                 "Show updates", () => apply(html));
    }).catch(() => {});
  }, 15000);
}

// ---- job page: reload when background work finishes ----
const jobEl = document.querySelector("[data-job]");
if (jobEl) {
  const id = jobEl.dataset.job;
  let last = jobEl.dataset.state;
  // Background work finished: reload to show it, unless the person is in the middle of something. Then a
  // persistent status offers the reload, and their typing, focus and scroll stay exactly as they were.
  const scrollKey = "scroll:" + location.pathname + location.search;
  try {
    const y = sessionStorage.getItem(scrollKey);
    if (y !== null) { sessionStorage.removeItem(scrollKey); window.scrollTo(0, +y); }
  } catch (e) {}
  const busy = () => {
    if (document.querySelector(".item textarea")) return true;
    const a = document.activeElement;
    if (a && a.matches("input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea, select")) return true;
    return [...document.querySelectorAll("form input, form textarea, form select")].some(f =>
      f.type === "hidden" ? false : (f.type === "checkbox" || f.type === "radio") ? f.checked !== f.defaultChecked
        : f.tagName === "SELECT" ? [...f.options].some(o => o.selected !== o.defaultSelected) : f.value !== f.defaultValue);
  };
  const reload = () => { try { sessionStorage.setItem(scrollKey, String(window.scrollY)); } catch (e) {} location.reload(); };
  setInterval(() => {
    if (document.hidden) return;
    fetch(`/job/${id}/state`).then(r => r.json()).then(s => {
      const now = [s.status, s.stage || "null", s.packet, s.answers, s.prefill || "0"].join("|");
      if (now === last) return;
      if (!busy()) { reload(); return; }
      updatesBar(document.querySelector("main").firstElementChild || jobEl,
                 s.packet > (+last.split("|")[2] || 0) ? `Version ${s.packet} is ready. You can keep reading this one.` : "This role has been updated.",
                 "Reload to see it", reload);
    }).catch(() => {});
  }, jobEl.dataset.working === "1" ? 4000 : 20000);

  const packetId = jobEl.dataset.packet || "";
  function post(path, data) {
    return fetch(`/job/${id}/${path}`, { method: "POST", headers: { Accept: "application/json" },
                                          body: new URLSearchParams({ packet_id: packetId, ...data }) })
      .then(r => r.ok ? r.json() : r.json().catch(() => ({})).then(j => Promise.reject(j)));
  }
  // After an edit or confirmation: the approve button follows the fact check, and the approve form carries
  // the revision the page now shows (approval is refused for any other).
  function setBlocking(r) {
    const b = document.getElementById("approve");
    const note = document.getElementById("blocking-note");
    const rev = document.getElementById("approve-revision");
    const check = document.getElementById("check-state");
    const gate = r.gate || [];
    if (b) b.disabled = gate.length > 0;
    if (rev && r.revision) rev.value = r.revision;
    if (note) note.textContent = gate.length ? "Approve becomes available when the fact check passes." : "";
    if (check) check.textContent = check.textContent.replace(/:.*$/, ": " + (gate.length ? gate.join("; ") : "passed"));
  }
  // A conflict (a newer version, or the line changed elsewhere) keeps the person's own text on screen.
  function showConflict(item, j, text) {
    let box = item.querySelector(".conflict");
    if (!box) { box = document.createElement("div"); box.className = "flag block conflict"; box.setAttribute("role", "alert"); item.appendChild(box); }
    box.innerHTML = "";
    const why = document.createElement("span"); why.className = "why"; why.textContent = j.message || "This page is out of date.";
    const go = document.createElement("a"); go.href = j.latest_url || location.pathname; go.textContent = "View latest version";
    const copy = document.createElement("button"); copy.type = "button"; copy.className = "link"; copy.textContent = "Copy my edit";
    copy.onclick = () => copyText(text).then(() => (copy.textContent = "Copied"), () => (copy.textContent = "Select the text and copy it"));
    const doBox = document.createElement("span"); doBox.className = "do"; doBox.append(go, " ", copy);
    box.append(why, doBox);
  }
  function clearFlags(item) {
    const entry = document.querySelector(`.blockers li[data-for="${CSS.escape(item.dataset.key || "")}"]`);
    if (entry) { const nav = entry.closest(".blockers"); entry.remove(); if (nav && !nav.querySelector("li")) nav.remove(); }
    item.querySelectorAll(".flag").forEach(f => f.remove());
    item.classList.remove("flagged", "blocked");
    const v = item.querySelector(".verdict"); if (v) v.remove();
  }

  document.addEventListener("click", e => {
    const item = e.target.closest(".item");
    if (!item) return;
    const key = item.dataset.key;

    if (e.target.matches(".edit")) openEditor(item, null, "");

    if (e.target.matches(".suggest")) {
      const box = item.querySelector(".helpbox");
      const btn = e.target;
      btn.disabled = true;
      box.textContent = "Asking for a suggestion…";
      post("suggest", { key, base: item.dataset.h || "" }).then(r => {
        btn.disabled = false;
        box.innerHTML = "";
        const card = document.createElement("div"); card.className = "suggestion";
        const h = document.createElement("p"); h.className = "sub small"; h.textContent = "Suggested rewrite (not saved)";
        const t = document.createElement("p"); t.className = "text";
        t.textContent = r.text || "No version of this line is backed by your career bank. Consider removing it.";
        card.append(h, t);
        if (r.note) { const n = document.createElement("p"); n.className = "sub small"; n.textContent = r.note; card.append(n); }
        if (r.sources && r.sources.length) {
          const d = document.createElement("details"); const sm = document.createElement("summary");
          sm.textContent = `Backed by ${r.sources.length} career-bank entr${r.sources.length === 1 ? "y" : "ies"}`; d.append(sm);
          r.sources.forEach(s => { const x = document.createElement("div"); x.className = "srcs"; x.textContent = s.text; d.append(x); });
          card.append(d);
        }
        (r.problems || []).forEach(m => { const f = document.createElement("div"); f.className = "flag warn"; f.textContent = "Still to check: " + m; card.append(f); });
        const sent = document.createElement("p"); sent.className = "sub small"; sent.textContent = `Sent to ${r.ai}: ${r.sent}.`;
        const bar = document.createElement("div"); bar.className = "actions";
        if (r.text) {
          const use = document.createElement("button"); use.type = "button"; use.className = "btn small"; use.textContent = "Put it in the edit box";
          use.onclick = () => { box.innerHTML = ""; openEditor(item, r.text, "1"); };
          bar.append(use);
        }
        const no = document.createElement("button"); no.type = "button"; no.className = "btn small ghost"; no.textContent = "Dismiss";
        no.onclick = () => { box.innerHTML = ""; btn.focus(); };
        bar.append(no);
        card.append(sent, bar);
        box.append(card);
        (bar.firstElementChild || no).focus();
      }).catch(j => {
        btn.disabled = false;
        if (j && j.conflict) { box.textContent = ""; showConflict(item, j, ""); return; }
        box.textContent = (j && j.message) || "No suggestion. Edit the line yourself.";
      });
    }
  });

  function openEditor(item, preset, suggested) {
    const key = item.dataset.key;
    {
      const p = item.querySelector(".text");
      const original = p.textContent;
      const ta = document.createElement("textarea");
      ta.setAttribute("aria-label", "Edit this line");
      ta.value = preset != null ? preset : original;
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
        const save = bar.querySelector(".save");
        save.disabled = true;
        post("edit", { key, text: ta.value, base: item.dataset.h || "", suggested }).then(r => {
          if (!r.text) { item.remove(); } else { p.textContent = r.text; item.dataset.h = r.h || ""; clearFlags(item); close(); }
          setBlocking(r);
        }).catch(j => {
          save.disabled = false;
          if (j && j.conflict) showConflict(item, j, ta.value);
          else alert("Could not save. Is Headstart reachable? Your text is still in the box.");
        });
      };
    }
  }

  document.addEventListener("click", e => {
    const item = e.target.closest(".item");
    if (!item) return;
    const key = item.dataset.key;
    if (e.target.matches(".confirm")) {
      const save = e.target.dataset.save || "";
      post("confirm", { key, save_fact: save, base: item.dataset.h || "" }).then(r => { clearFlags(item); setBlocking(r); })
        .catch(j => { if (j && j.conflict) showConflict(item, j, ""); else alert("Could not save."); });
    }
  });

  // Explain one requirement of the posting (the match explanation on Overview). Saves nothing.
  document.addEventListener("click", e => {
    const btn = e.target.closest(".explain-req");
    if (!btn) return;
    const box = btn.nextElementSibling;
    btn.disabled = true;
    box.textContent = "Asking…";
    post("explain-requirement", { item: btn.dataset.item }).then(r => {
      btn.disabled = false;
      box.innerHTML = "";
      const add = (cls, text) => { if (!text) return; const el = document.createElement("p"); el.className = cls; el.textContent = text; box.append(el); };
      add("", r.meaning);
      add("", r.evidence);
      (r.sources || []).forEach(s => add("srcs", s.text));
      add("sub small", r.gap);
      add("sub small", `Sent to ${r.ai}: ${r.sent}. An explanation, not a judgement of whether you qualify.`);
    }).catch(j => { btn.disabled = false; box.textContent = (j && j.message) || "No explanation right now."; });
  });

  const prefill = document.getElementById("prefill");
  if (prefill) prefill.onclick = () => {
    prefill.disabled = true;
    const ticked = id => { const el = document.getElementById(id); return el && el.checked ? "1" : ""; };
    post("prefill", { packet_id: prefill.dataset.packet || "", revision: prefill.dataset.revision || "",
                      files: ticked("pf-files"), answers: ticked("pf-answers") })
      .then(r => { document.getElementById("prefill-note").textContent = r.message; setTimeout(reload, 1500); })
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

// ---- lists: a role opened from a list knows where it came from, and Back returns to the same place ----
// Each list container carries data-list. Opening a role from it records the scroll position and adds
// ?from=<this list's address, filters included> so the role page highlights the right section and its Back
// link leads here. Back uses the browser's own history when that is where the person came from.
document.querySelectorAll("[data-list]").forEach(list => {
  const here = location.pathname + location.search;
  const key = "listscroll:" + here;
  try {
    const y = sessionStorage.getItem(key);
    if (y !== null) { sessionStorage.removeItem(key); requestAnimationFrame(() => window.scrollTo(0, +y)); }
  } catch (e) {}
  list.addEventListener("click", e => {
    const a = e.target.closest('a[href^="/job/"]');
    if (!a) return;
    try { sessionStorage.setItem(key, String(window.scrollY)); } catch (x) {}
    if (!/[?&]from=/.test(a.getAttribute("href"))) {
      const [path, frag] = a.getAttribute("href").split("#");
      a.setAttribute("href", path + (path.includes("?") ? "&" : "?") + "from=" + encodeURIComponent(here) + (frag ? "#" + frag : ""));
    }
  });
});
document.querySelectorAll("a[data-back]").forEach(a => a.addEventListener("click", e => {
  try {
    const r = new URL(document.referrer);
    if (r.origin === location.origin && r.pathname + r.search === a.dataset.back) { e.preventDefault(); history.back(); }
  } catch (x) {}
}));


// Jobs filters: a ticked box applies at once; the search box still waits for Enter.
document.querySelectorAll("form[data-autosubmit]").forEach(f => {
  f.addEventListener("change", e => { if (e.target.matches("input[type=checkbox]")) f.requestSubmit ? f.requestSubmit() : f.submit(); });
});
