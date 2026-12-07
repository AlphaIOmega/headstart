// Headstart: behaviours for Today, prep, mock interviews and the portfolio. No framework.
(function () {
  const postJSON = (url, body) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body) }).then(r => r.json().then(j => (r.ok ? j : Promise.reject(j))));
  const postForm = (url, data) => fetch(url, { method: "POST", body: new URLSearchParams(data) })
    .then(r => r.ok ? r.json() : r.json().then(j => Promise.reject(j)));
  const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // ---- review deck: "Later" moves to the next card ----
  const deck = document.getElementById("deck");
  if (deck) {
    deck.addEventListener("click", e => {
      if (!e.target.matches("[data-next]")) return;
      const cards = [...deck.querySelectorAll(".deckcard")];
      const i = cards.findIndex(c => !c.hidden);
      cards[i].hidden = true;
      if (i + 1 < cards.length) cards[i + 1].hidden = false;
      else deck.insertAdjacentHTML("beforeend", '<div class="gapempty">That is all of them. <a href="/today">Back to Today</a></div>');
    });
  }

  // ---- thank-you notes ----
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-thanks]");
    if (!b) return;
    b.disabled = true;
    const old = b.textContent;
    b.textContent = "Drafting… about 20 seconds";
    fetch(`/interviews/${b.dataset.thanks}/thanks`, { method: "POST" })
      .then(r => r.json().then(j => (r.ok ? j : Promise.reject(j))))
      .then(() => location.reload())
      .catch(j => { b.disabled = false; b.textContent = old; alert((j && j.message) || "Could not draft it."); });
  });

  // ---- mock interview ----
  const mock = document.querySelector(".mock");
  if (mock) {
    const job = mock.dataset.job;
    const convo = document.getElementById("mockconvo");
    const box = document.getElementById("mockanswer");
    const ta = document.getElementById("mocka");
    const note = document.getElementById("mocknote");
    const send = document.getElementById("mocksend");
    let thread = [], mode = "";

    const render = (fb) => {
      convo.hidden = false;
      let html = "";
      thread.forEach((t, i) => {
        html += `<div class="turn"><div class="q">${esc(t.q)}</div>${t.a ? `<div class="a">${esc(t.a)}</div>` : ""}</div>`;
        if (t.fb) {
          const f = t.fb;
          html += `<div class="turn fb">${f.feedback ? `<div>${esc(f.feedback)}</div>` : ""}` +
            (f.strengths.length ? `<div class="sub">Good: ${f.strengths.map(esc).join("; ")}</div>` : "") +
            (f.improve.length ? `<div class="sub">Better: ${f.improve.map(esc).join("; ")}</div>` : "") +
            (f.beyond_bank.length ? `<div class="flag warn">Not in your career bank: ${f.beyond_bank.map(esc).join("; ")}</div>` : "") + `</div>`;
        }
      });
      convo.innerHTML = html;
    };

    const step = () => {
      send.disabled = true;
      note.textContent = "Thinking…";
      postJSON(`/job/${job}/mock`, { mode, thread: thread.map(t => ({ q: t.q, a: t.a })) }).then(r => {
        if (thread.length) thread[thread.length - 1].fb = r;
        if (r.done) {
          if (r.next_question) thread.push({ q: r.next_question, a: "" });
          box.hidden = true;
          render();
          convo.insertAdjacentHTML("beforeend", '<div class="sub" style="margin-top:.6rem">That is the end of this session. It is saved; start another any time.</div>');
        } else {
          thread.push({ q: r.next_question, a: "" });
          render();
          box.hidden = false;
          ta.value = "";
          ta.focus();
        }
        note.textContent = "";
        send.disabled = false;
      }).catch(j => { note.textContent = (j && j.message) || "That did not work. Try again."; send.disabled = false; });
    };

    document.getElementById("mockstart").onclick = () => {
      mode = document.getElementById("mockmode").value;
      thread = [];
      step();
    };
    send.onclick = () => {
      if (!ta.value.trim()) return;
      thread[thread.length - 1].a = ta.value.trim();
      render();
      step();
    };
    document.getElementById("mockstop").onclick = () => { box.hidden = true; note.textContent = ""; };
  }

  // ---- portfolio checklist ----
  document.addEventListener("change", e => {
    const t = e.target.closest("[data-tick]");
    if (!t) return;
    postForm("/portfolio/tick", { item: t.dataset.tick, done: t.checked ? "1" : "" }).catch(() => { t.checked = !t.checked; });
  });
})();

// ---- theme picker: save and apply at once ----
(function () {
  const form = document.getElementById("themeform");
  if (!form) return;
  const sel = document.getElementById("theme");
  const save = (theme) => {
    const data = new FormData(form);
    if (theme) data.set("theme", theme);
    return fetch("/settings/ui", { method: "POST", headers: { Accept: "application/json" }, body: data })
      .then(() => location.reload());
  };
  sel.addEventListener("change", () => save(sel.value));
  form.querySelectorAll("input[type=checkbox]").forEach(c => c.addEventListener("change", () => save()));
  document.querySelectorAll("[data-theme-pick]").forEach(b => b.addEventListener("click", () => { sel.value = b.dataset.themePick; save(b.dataset.themePick); }));
})();

// ---- background drift on scroll ----
(function () {
  const art = document.querySelectorAll(".bgart [data-depth]");
  if (!art.length || document.body.dataset.motion !== "1" || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  art.forEach(el => { el.dataset.base = getComputedStyle(el).transform === "none" ? "" : getComputedStyle(el).transform; });
  let ticking = false;
  const move = () => {
    const y = window.scrollY;
    art.forEach(el => { el.style.transform = `translate3d(0, ${(-y * parseFloat(el.dataset.depth)).toFixed(1)}px, 0) ${el.dataset.base}`; });
    ticking = false;
  };
  window.addEventListener("scroll", () => { if (!ticking) { ticking = true; requestAnimationFrame(move); } }, { passive: true });
})();

// ---- log page: live overview, minute squares, list filters ----
(function () {
  const live = document.getElementById("log-live");
  if (!live) return;
  setInterval(() => {
    if (document.hidden || !live.closest(".pane").classList.contains("on")) return;
    fetch("/log/live").then(r => r.ok ? r.text() : null).then(html => { if (html) live.innerHTML = html; }).catch(() => {});
  }, 20000);
  const read = e => {
    const c = e.target.closest && e.target.closest(".lg-cells i[title]");
    if (!c) return;
    const map = c.closest(".lg-map");
    map.querySelectorAll(".lg-cells i.on").forEach(x => x.classList.remove("on"));
    c.classList.add("on");
    map.querySelector(".lg-tip").textContent = c.title;
  };
  document.addEventListener("click", read);
  document.addEventListener("mouseover", read);
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-lgfilter]");
    if (!b) return;
    const box = b.closest(".lg-filtered"), want = b.dataset.lgfilter;
    box.querySelectorAll("[data-lgfilter]").forEach(x => x.setAttribute("aria-pressed", x === b));
    let shown = 0;
    box.querySelectorAll("[data-k]").forEach(row => {
      const hit = want === "all" || row.dataset.k.split(" ").includes(want);
      row.hidden = !hit;
      if (hit) shown++;
    });
    const none = box.querySelector(".lg-none");
    if (none) none.hidden = shown > 0;
  });
})();

// Careers pages: opening a company's page counts as looking at it; a running check reloads the page when done.
(function () {
  document.querySelectorAll("[data-cw-open]").forEach(function (a) {
    a.addEventListener("click", function () {
      var body = new URLSearchParams({ name: a.dataset.cwOpen });
      fetch("/careers/looked", { method: "POST", body: body, keepalive: true, redirect: "manual" }).catch(function () {});
      var card = a.closest("[data-cw]");
      if (!card) return;
      card.classList.add("cw-done");
      var when = card.querySelector("[data-cw-when]");
      if (when) { when.textContent = "you looked just now"; when.classList.remove("bad"); when.classList.add("go"); }
    });
  });
  var poll = document.querySelector("[data-poll]");
  if (!poll) return;
  var timer = setInterval(function () {
    fetch(poll.dataset.poll, { headers: { Accept: "application/json" } }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.run || d.run.state !== "running") { clearInterval(timer); location.replace("/careers"); }
    }).catch(function () {});
  }, 4000);
})();

// A status line marked data-poll-reload="<url>" reloads the page once <url> stops reporting running: true.
(function () {
  var el = document.querySelector("[data-poll-reload]");
  if (!el) return;
  var timer = setInterval(function () {
    fetch(el.dataset.pollReload, { headers: { Accept: "application/json" } }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.running) { clearInterval(timer); location.reload(); }
    }).catch(function () {});
  }, 5000);
})();
