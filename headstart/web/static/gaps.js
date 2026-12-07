// Gaps: one card at a time. Swipe right (or →) if you can speak to it, left (or ←) if you can't,
// down (or ↓) for later. Saying yes opens a short interview that drafts career-bank lines.
(() => {
  const dataEl = document.getElementById("gap-data");
  if (!dataEl) return;
  const { cards, exps } = JSON.parse(dataEl.textContent);
  const stack = document.getElementById("gap-stack");
  const buttons = document.getElementById("gap-buttons");
  const panel = document.getElementById("gap-interview");
  const progress = document.getElementById("gap-progress");
  const toast = document.getElementById("gap-toast");
  const total = cards.length;
  let queue = cards.slice();
  let handled = 0;
  let busy = false;

  // ---- tiny DOM helper: el("div.class", {attrs}, children...) ----
  function el(spec, attrs, ...kids) {
    const [tag, ...cls] = spec.split(".");
    const n = document.createElement(tag || "div");
    if (cls.length) n.className = cls.join(" ");
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null) n.append(kid);
    return n;
  }

  function post(path, body, json = true) {
    const opts = json
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : { method: "POST", body: new URLSearchParams(body) };
    return fetch(path, opts).then(r => r.json().catch(() => ({})).then(j => (r.ok ? j : Promise.reject({ status: r.status, ...j }))));
  }

  function showToast(msg, undo) {
    toast.replaceChildren(el("span", { text: msg }));
    if (undo) toast.append(el("button.link", { type: "button", text: "Undo", onclick: () => { hideToast(); undo(); } }));
    toast.hidden = false;
    clearTimeout(showToast.t);
    showToast.t = setTimeout(hideToast, 6000);
  }
  function hideToast() { toast.hidden = true; }

  // ---- the deck ----

  function cardNode(g, depth) {
    const n = g.jobs.length;
    const roles = g.jobs.slice(0, 3).map(j =>
      el("li", {}, el("a", { href: `/job/${j.id}`, text: `${j.company}: ${j.title}` }),
        j.score != null ? el("small", { text: ` · fit ${j.score}` }) : null));
    if (n > 3) roles.push(el("li", {}, el("small", { text: `and ${n - 3} more` })));
    const card = el("article.gapcard", { "data-depth": depth, "aria-hidden": depth ? "true" : false },
      el("div.stamp.yes", { text: "Can speak to it", "aria-hidden": "true" }),
      el("div.stamp.no", { text: "Can't", "aria-hidden": "true" }),
      el("div.gapmeta", { text: `Asked for by ${n} role${n === 1 ? "" : "s"}` +
        (g.near ? ` · ${g.near} just under the auto-draft line` : "") + (g.draft ? " · you started this" : "") }),
      el("h2.gapterm", { text: g.term }),
      g.context.length ? el("div.gapctx", {},
        el("div.gaplabel", { text: "What the postings mean by it" }),
        el("ul", {}, g.context.map(c => el("li", { text: c })))) : null,
      el("div.gaplabel", { text: "Roles asking" }),
      el("ul.gaproles", {}, roles));
    return card;
  }

  function render() {
    stack.replaceChildren();
    const left = queue.length;
    progress.textContent = left ? `${left} of ${total} left` : "";
    if (!left) {
      buttons.hidden = true;
      stack.append(el("div.gapempty", {},
        el("b", { text: total ? "That's every gap." : "No gaps yet." }),
        el("p.sub", { text: total ? "Reload later: new ones appear as roles are scored. Reviewed ones are listed below." :
                                    "Gaps appear here as roles are scored." })));
      return;
    }
    buttons.hidden = false;
    queue.slice(0, 3).reverse().forEach((g, i, arr) => stack.append(cardNode(g, arr.length - 1 - i)));
    attachDrag(stack.lastElementChild);
  }

  function top() { return stack.querySelector('.gapcard[data-depth="0"]'); }

  function fly(dir, then) {
    const c = top();
    if (!c) return then();
    const x = dir === "right" ? 1 : dir === "left" ? -1 : 0;
    c.style.transition = "transform .28s ease-in, opacity .28s ease-in";
    c.style.transform = x ? `translate(${x * 130}%, -2rem) rotate(${x * 18}deg)` : "translateY(110%)";
    c.style.opacity = "0";
    setTimeout(then, 260);
  }

  function act(kind) {
    if (busy || !queue.length || !panel.hidden) return;
    const g = queue[0];
    if (kind === "cant") {
      busy = true;
      fly("left", () => {
        queue.shift(); handled++; busy = false; render();
        post("/gaps/cant", { term: g.term }, false).catch(() => showToast("Could not save that. Is Headstart reachable?"));
        showToast(`Marked “${g.term}” as a real gap.`, () => {
          post("/gaps/reopen", { term: g.term }, false).catch(() => {});
          queue.unshift(g); handled--; render();
        });
      });
    } else if (kind === "later") {
      busy = true;
      fly("down", () => { queue.push(queue.shift()); busy = false; render(); });
    } else if (kind === "can") {
      openInterview(g);
    }
  }

  buttons.addEventListener("click", e => {
    const b = e.target.closest("[data-act]");
    if (b) act(b.dataset.act);
  });
  document.addEventListener("keydown", e => {
    if (e.target.closest("textarea, input, select") || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "ArrowLeft") { e.preventDefault(); act("cant"); }
    else if (e.key === "ArrowRight") { e.preventDefault(); act("can"); }
    else if (e.key === "ArrowDown") { e.preventDefault(); act("later"); }
  });

  function attachDrag(card) {
    let sx = 0, sy = 0, dx = 0, dy = 0, dragging = false;
    card.addEventListener("pointerdown", e => {
      if (e.target.closest("a, button") || busy) return;
      dragging = true; sx = e.clientX; sy = e.clientY; dx = dy = 0;
      card.setPointerCapture(e.pointerId);
      card.style.transition = "none";
    });
    card.addEventListener("pointermove", e => {
      if (!dragging) return;
      dx = e.clientX - sx; dy = e.clientY - sy;
      card.style.transform = `translate(${dx}px, ${Math.max(dy, -40) * 0.4}px) rotate(${dx / 18}deg)`;
      const p = Math.min(Math.abs(dx) / 110, 1);
      card.style.setProperty("--yes", dx > 0 ? p : 0);
      card.style.setProperty("--no", dx < 0 ? p : 0);
    });
    const end = () => {
      if (!dragging) return;
      dragging = false;
      card.style.transition = "transform .2s ease-out";
      if (dx > 110) { card.style.transform = ""; card.style.setProperty("--yes", 0); act("can"); }
      else if (dx < -110) act("cant");
      else if (dy > 120 && Math.abs(dx) < 60) act("later");
      else { card.style.transform = ""; card.style.setProperty("--yes", 0); card.style.setProperty("--no", 0); }
    };
    card.addEventListener("pointerup", end);
    card.addEventListener("pointercancel", end);
  }

  // ---- the interview ----

  function openInterview(g) {
    buttons.hidden = true;
    stack.hidden = true;
    panel.hidden = false;
    const st = {
      g,
      thread: (g.draft && g.draft.thread) || [],
      result: (g.draft && g.draft.result) || null,
      opening: `What have you done that counts as “${g.term}”?`,
    };
    drawInterview(st);
    panel.scrollIntoView({ block: "start", behavior: "smooth" });
  }

  function closeInterview(msg) {
    panel.hidden = true;
    panel.replaceChildren();
    stack.hidden = false;
    render();
    if (msg) showToast(msg);
  }

  function expSelect(value) {
    const s = el("select", { "aria-label": "Where this happened" },
      exps.map(x => el("option", { value: x.id, text: x.label })),
      el("option", { value: "", text: "None of these (a project, course or my own time)" }));
    s.value = value || "";
    return s;
  }

  function drawInterview(st) {
    const { g } = st;
    const kids = [
      el("div.inthead", {},
        el("button.link", { type: "button", text: "← Back to the cards", onclick: () => closeInterview() }),
        el("button.link", { type: "button", text: "I can't speak to this after all", onclick: () => {
          closeInterview(); act("cant");
        } })),
      el("div.gapmeta", { text: `Asked for by ${g.jobs.length} role${g.jobs.length === 1 ? "" : "s"}` }),
      el("h2.gapterm", { text: g.term }),
    ];
    if (g.context.length) {
      kids.push(el("details.gapctxfold", {}, el("summary", { text: "What the postings mean by it" }),
        el("ul", {}, g.context.map(c => el("li", { text: c })))));
    }

    // what has been said so far
    if (st.thread.length) {
      kids.push(el("div.convo", {}, st.thread.map(t => el("div.turn", {},
        el("div.q", { text: t.q || st.opening }), el("div.a", { text: t.a })))));
    }

    const r = st.result;
    if (!st.thread.length) {
      // opening question
      const ta = el("textarea.big", { placeholder: "Rough notes are fine. Where was it, what did you do yourself, with what tools, how big, and what came of it?" });
      kids.push(el("label", { text: st.opening }), ta,
        el("div.actions", {}, el("button.btn", { type: "button", text: "Shape it up", onclick: ev => {
          if (!ta.value.trim()) { ta.focus(); return; }
          refine(st, ev.target, [{ q: st.opening, a: ta.value.trim() }]);
        } }), el("small", { text: "The AI drafts a line and asks what's missing. About 15–30 seconds." })));
    }

    if (r) {
      // the draft
      const lines = (r.draft || []).map(d => {
        const ta = el("textarea.line", {}); ta.value = d.text;
        const sel = expSelect(d.experience_id);
        const warn = (d.warnings || []).length ? el("div.flag", {}, (d.warnings || []).map(w => el("span.why", { text: w }))) : null;
        return { d, ta, sel, node: el("div.draftline", {}, ta, el("label.small", { text: "Where this happened" }), sel, warn) };
      });
      st.lines = lines;
      kids.push(el("h3", { text: lines.length ? "Draft for your career bank" : "No draft yet" }));
      if (r.coverage) kids.push(el("p.sub.coverage", { text: r.coverage }));
      lines.forEach(l => kids.push(l.node));

      // follow-ups
      const qs = (r.questions || []).map(q => ({ q, ta: el("textarea", { placeholder: "Skip any you can't answer" }) }));
      st.qs = qs;
      const more = el("textarea", { placeholder: r.questions && r.questions.length ? "Anything else worth adding? (optional)" : "Add more detail, or leave blank" });
      if (qs.length) {
        kids.push(el("h3", { text: "A few follow-ups to make it stronger" }));
        qs.forEach(x => kids.push(el("label", { text: x.q }), x.ta));
      } else {
        kids.push(el("p.sub.done", { text: "That reads as complete. Edit the wording if you like, then save." }));
      }
      kids.push(el("details.morefold", {}, el("summary", { text: "Add something else" }), more));

      const note = el("div.flag.block", { hidden: true });
      const saveBtn = el("button.btn", { type: "button", text: "Save to career bank", disabled: !lines.length });
      const refineBtn = el("button.btn.ghost", { type: "button", text: qs.length ? "Answer and refine" : "Refine again" });
      refineBtn.onclick = () => {
        const added = qs.filter(x => x.ta.value.trim()).map(x => ({ q: x.q, a: x.ta.value.trim() }));
        lines.forEach(l => {
          if (l.ta.value.trim() && l.ta.value.trim() !== l.d.text) added.push({ q: "My own rewording of the draft", a: l.ta.value.trim() });
        });
        if (more.value.trim()) added.push({ q: "Something else to add", a: more.value.trim() });
        if (!added.length) { note.hidden = false; note.textContent = "Answer at least one question, or add something, first."; return; }
        refine(st, refineBtn, st.thread.concat(added));
      };
      saveBtn.onclick = () => save(st, saveBtn, note, false);
      kids.push(note, el("div.actions.sticky-actions", {}, saveBtn, refineBtn));
    }

    panel.replaceChildren(...kids);
    const first = panel.querySelector("textarea");
    if (first && !r) first.focus();
  }

  function refine(st, btn, thread) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Thinking…";
    panel.classList.add("thinking");
    post("/gaps/interview", { term: st.g.term, thread })
      .then(res => { st.thread = thread; st.result = res; st.g.draft = { thread, result: res }; drawInterview(st); })
      .catch(err => {
        // nothing is lost: the typed answers stay in their boxes
        btn.disabled = false; btn.textContent = label;
        showToast((err && (err.message || err.detail)) || "Could not reach the AI.");
      })
      .finally(() => panel.classList.remove("thinking"));
  }

  function save(st, btn, note, force) {
    const lines = st.lines.map(l => ({ text: l.ta.value.trim(), experience_id: l.sel.value })).filter(l => l.text);
    if (!lines.length) { note.hidden = false; note.textContent = "Nothing to save: every line is empty."; return; }
    btn.disabled = true;
    post("/gaps/save", { term: st.g.term, lines, force })
      .then(res => {
        queue = queue.filter(x => x !== st.g); handled++;
        const where = lines.map(l => (exps.find(x => x.id === l.experience_id) || { label: "Other facts" }).label.split(",").pop().trim());
        closeInterview(`Saved ${res.saved.length} line${res.saved.length === 1 ? "" : "s"} to your career bank (${[...new Set(where)].join(", ")}).`);
      })
      .catch(err => {
        btn.disabled = false;
        note.hidden = false;
        if (err && err.status === 409 && err.warnings) {
          note.replaceChildren(el("b", { text: "Check before saving:" }),
            el("ul", {}, err.warnings.map(w => el("li", { text: w }))),
            el("span", { text: "Edit the line, or save it as written if it is true. " }),
            el("button.link", { type: "button", text: "It's true, save anyway", onclick: () => save(st, btn, note, true) }));
        } else {
          note.textContent = (err && (err.message || err.detail)) || "Could not save.";
        }
      });
  }

  render();
})();
