// The Ask panel: send a question, render the answer, copy or save drafts, follow-up chips.
(function () {
  const boxes = document.querySelectorAll(".askbox");
  if (!boxes.length) return;
  const KIND = { draft: "Draft to send", advice: "Advice", info: "Answer" };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

  function renderTurn(box, t, index) {
    const thread = box.querySelector(".askthread");
    thread.querySelectorAll(".sugg").forEach(s => s.remove());
    const q = el("div", "turn-q"); q.appendChild(el("span", "", t.q)); thread.appendChild(q);
    const a = el("div", "turn-a " + t.kind); a.dataset.index = index;
    const top = el("div", "split");
    top.appendChild(el("span", "kindtag", KIND[t.kind] + (t.deep ? " · thought harder" : "")));
    const acts = el("span", "tactions");
    const copy = el("button", "link", "Copy"); copy.type = "button"; copy.dataset.askcopy = "1"; acts.appendChild(copy);
    if (t.kind === "draft") { acts.appendChild(document.createTextNode(" ")); const sv = el("button", "link", "Save to answer library"); sv.type = "button"; sv.dataset.asksave = index; acts.appendChild(sv); }
    top.appendChild(acts); a.appendChild(top);
    a.appendChild(el("div", "atext", t.a));
    (t.flags || []).forEach(f => a.appendChild(el("div", "flag warn", f.charAt(0).toUpperCase() + f.slice(1) + ". Edit it before sending.")));
    if ((t.questions_for_you || []).length) {
      const d = el("div", "qfy"); d.appendChild(el("b", "", "Only you know:"));
      const ul = el("ul"); t.questions_for_you.forEach(x => ul.appendChild(el("li", "", x))); d.appendChild(ul); a.appendChild(d);
    }
    if ((t.sources || []).length) {
      const det = el("details", "tools"); det.appendChild(el("summary", "", t.sources.length + " source" + (t.sources.length !== 1 ? "s" : "") + " from your career bank"));
      const srcs = el("div", "srcs");
      t.sources.forEach(s => { const d = el("div"); d.appendChild(el("code", "", s.id)); d.appendChild(el("br")); d.appendChild(document.createTextNode(s.text)); srcs.appendChild(d); });
      det.appendChild(srcs); a.appendChild(det);
    }
    if ((t.suggestions || []).length) {
      const c = el("div", "chips sugg");
      t.suggestions.forEach(x => { const b = el("button", "chip", x); b.type = "button"; b.dataset.askq = x; c.appendChild(b); });
      a.appendChild(c);
    }
    thread.appendChild(a);
    q.scrollIntoView({ block: "start", behavior: "smooth" });
  }

  boxes.forEach(box => {
    const form = box.querySelector(".askform");
    const ta = form.querySelector("textarea");
    const note = form.querySelector(".asknote");
    const btn = form.querySelector("button[type=submit]");
    let busy = false;
    const send = (question) => {
      question = (question || "").trim();
      if (!question) { note.textContent = "Type a question first."; ta.focus(); return; }
      if (busy) return;
      busy = true; btn.disabled = true; box.classList.add("thinking");
      const deep = form.querySelector("[name=deep]").checked;
      note.textContent = deep ? "Thinking harder… up to a minute" : "Thinking… about 15 seconds";
      fetch("/ask/send", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: box.dataset.chat, job_id: box.dataset.job, question, deep }) })
        .then(r => r.json().then(j => (r.ok ? j : Promise.reject(j))))
        .then(r => {
          box.dataset.chat = r.chat_id;
          const quick = box.querySelector(".quick"); if (quick) quick.hidden = true;
          renderTurn(box, r.turn, r.index);
          ta.value = ""; note.textContent = "";
        })
        .catch(j => { note.textContent = (j && j.message) || "That did not work. Try again."; })
        .finally(() => { busy = false; btn.disabled = false; box.classList.remove("thinking"); });
    };
    form.addEventListener("submit", e => { e.preventDefault(); send(ta.value); });
    ta.addEventListener("input", () => { note.textContent = ""; });
    ta.addEventListener("keydown", e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); send(ta.value); } });
    box.addEventListener("click", e => {
      const q = e.target.closest("[data-askq]");
      if (q) { ta.value = q.dataset.askq; send(q.dataset.askq); return; }
      const cp = e.target.closest("[data-askcopy]");
      if (cp) {
        const txt = cp.closest(".turn-a").querySelector(".atext").textContent;
        (typeof copyText === "function" ? copyText(txt) : navigator.clipboard.writeText(txt))
          .then(() => { cp.textContent = "Copied"; setTimeout(() => (cp.textContent = "Copy"), 1200); });
        return;
      }
      const sv = e.target.closest("[data-asksave]");
      if (sv) {
        fetch(`/ask/${box.dataset.chat}/save`, { method: "POST", body: new URLSearchParams({ index: sv.dataset.asksave }) })
          .then(r => r.json()).then(r => { sv.textContent = r.saved ? "Saved to your library" : "Already in your library"; sv.disabled = true; })
          .catch(() => { sv.textContent = "Could not save"; });
      }
    });
  });
})();
