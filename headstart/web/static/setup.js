// Setup wizard: AI connection test, background-job polling, the career-bank editor, small helpers.
(function () {
  "use strict";
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const el = (tag, attrs, kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of [].concat(kids || [])) if (kid) n.append(kid);
    return n;
  };
  const postJSON = (url, body) => fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body || {}),
  }).then(async (r) => {
    let data = {};
    try { data = await r.json(); } catch (e) { /* not JSON */ }
    return { ok: r.ok, status: r.status, data };
  });
  const say = (node, text, kind) => {
    if (!node) return;
    node.textContent = text || "";
    node.className = kind ? "wiz-" + kind : "";
  };
  const getState = () => fetch("/setup/state", { headers: { Accept: "application/json" } }).then((r) => r.json());

  // ---- copy buttons ----
  $$("[data-copy]").forEach((b) => b.addEventListener("click", () => {
    const src = $(b.dataset.copy);
    if (!src) return;
    const done = () => { const t = b.textContent; b.textContent = "Copied"; setTimeout(() => (b.textContent = t), 1500); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(src.textContent.trim()).then(done);
    else {
      const r = document.createRange(); r.selectNodeContents(src);
      const s = getSelection(); s.removeAllRanges(); s.addRange(r);
      try { document.execCommand("copy"); done(); } catch (e) { /* the text stays selected */ }
    }
  }));

  // ---- AI connection ----
  const ai = $("#ai");
  if (ai) {
    const data = JSON.parse($("#ai-data").textContent);
    const panel = $("#ai-panel"), status = $("#ai-status"), models = $("#ai-models");
    let chosen = data.current !== "none" ? data.current : "";
    let listed = [];

    const kind = () => (data.providers[chosen] || {}).kind;
    const tiersNow = () => Object.fromEntries($$("[data-tier]").map((s) => [s.dataset.tier, s.value]));
    const settings = () => ({
      engine: chosen, api_key: $("#api_key").value.trim(), base_url: $("#base_url").value.trim(), tiers: tiersNow(),
    });

    function fillTiers(list, picked) {
      listed = list || [];
      $$("[data-tier]").forEach((sel) => {
        const want = (picked || {})[sel.dataset.tier] || "";
        sel.replaceChildren();
        if (!listed.length) sel.append(el("option", { value: want, text: want || "the tool's own default" }));
        listed.forEach((m) => sel.append(el("option", { value: m.id, text: m.name || m.id })));
        if (want && !listed.some((m) => m.id === want)) sel.prepend(el("option", { value: want, text: want }));
        sel.value = want || (listed[0] ? listed[0].id : "");
      });
      drawPrices();
    }

    function drawPrices() {
      const box = $("#ai-prices"), cost = $("#ai-cost");
      cost.hidden = kind() !== "api";
      if (cost.hidden) return;
      const keep = {};
      $$("[data-price]", box).forEach((i) => { keep[i.dataset.price + ":" + i.dataset.side] = i.value; });
      box.replaceChildren();
      Array.from(new Set(Object.values(tiersNow()).filter(Boolean))).forEach((m) => {
        const known = data.prices[m] || data.default_prices[m] || ["", ""];
        const field = (side, i, label) => el("div", { style: "flex:1;min-width:8rem" }, [
          el("label", { text: label }),
          el("input", { type: "number", min: "0", step: "0.01", "data-price": m, "data-side": side,
            value: keep[m + ":" + side] != null ? keep[m + ":" + side] : known[i], "aria-label": m + " " + label }),
        ]);
        box.append(el("div", { class: "inline" }, [
          el("div", { style: "flex:2;min-width:10rem;align-self:flex-end;padding-bottom:.5rem" }, el("code", { text: m })),
          field("in", 0, "input, $ per million"), field("out", 1, "output, $ per million"),
        ]));
      });
    }
    $$("[data-tier]").forEach((s) => s.addEventListener("change", drawPrices));

    function show() {
      panel.hidden = !chosen;
      $$("[data-for]", panel).forEach((d) => (d.hidden = d.dataset.for !== chosen));
      $("#ai-key").hidden = kind() !== "api";
      $("#ai-base").hidden = kind() !== "local";
      if (kind() === "local" && (!$("#base_url").value || chosen !== data.current)) $("#base_url").value = data.providers[chosen].base_url || "";
      models.hidden = chosen !== data.current;
      say(status, "");
      if (chosen === data.current) fillTiers([], data.tiers);
    }
    $$("input[name=engine]", ai).forEach((r) => r.addEventListener("change", () => {
      chosen = r.value; show(); panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }));
    show();

    $("#ai-test").addEventListener("click", async () => {
      say(status, "Testing… this makes one small real request.", "wait");
      $("#ai-test").disabled = true;
      const body = settings();
      if (chosen !== data.current) body.tiers = {};
      const { data: out } = await postJSON("/setup/ai/test", body).catch(() => ({ data: { message: "Could not reach Headstart." } }));
      $("#ai-test").disabled = false;
      if (out.ok) {
        say(status, "It works." + (out.where ? " Using " + out.where + "." : ""), "good");
        fillTiers(out.models, Object.values(out.tiers || {}).some(Boolean) ? out.tiers : tiersNow());
        models.hidden = false;
      } else {
        say(status, out.detail || out.message || "That did not work.", "bad");
        if ((out.models || []).length) { fillTiers(out.models, out.tiers); models.hidden = false; }
      }
    });

    $("#ai-save").addEventListener("click", async () => {
      const st = $("#ai-save-status");
      const prices = {};
      $$("[data-price]").forEach((i) => {
        prices[i.dataset.price] = prices[i.dataset.price] || ["", ""];
        prices[i.dataset.price][i.dataset.side === "in" ? 0 : 1] = i.value;
      });
      for (const m of Object.keys(prices)) if (prices[m][0] === "" || prices[m][1] === "") delete prices[m];
      say(st, "Saving…", "wait");
      const { ok, data: out } = await postJSON("/setup/ai", {
        ...settings(), label: $("#ai-label").value, prices,
        spend_cap: $("#spend_cap").value || 0, call_cap: $("#call_cap").value,
      });
      if (ok && out.ok) location.href = out.next;
      else say(st, out.message || "Could not save.", "bad");
    });

    const tasksSave = $("#ai-tasks-save");
    if (tasksSave) tasksSave.addEventListener("click", async () => {
      const groups = {};
      $$("[data-group]").forEach((s) => { if (s.value) groups[s.dataset.group] = s.value; });
      const { ok } = await postJSON("/setup/ai/tasks", { groups });
      say($("#ai-tasks-status"), ok ? "Saved." : "Could not save.", ok ? "good" : "bad");
    });
  }

  // ---- reading documents: wait, then move on ----
  const reading = $("#read-state");
  if (reading && reading.dataset.state === "running") {
    const tick = async () => {
      const s = await getState().catch(() => null);
      if (!s || !s.read || s.read.state === "running") return setTimeout(tick, 2500);
      location.href = s.read.state === "done" ? "/setup/review" : "/setup/history";
    };
    setTimeout(tick, 2500);
  }

  // ---- areas: ask the AI for nearby towns ----
  const areaBtn = $("#area-suggest");
  if (areaBtn) areaBtn.addEventListener("click", async () => {
    const st = $("#area-status"), box = $("#areas");
    const places = $("#area-places").value.split(/[;\n]+/).map((s) => s.trim()).filter(Boolean);
    if (!places.length) return say(st, "Type a city first.", "bad");
    say(st, "Asking…", "wait");
    areaBtn.disabled = true;
    const { ok, data: out } = await postJSON("/setup/target/areas", { places });
    areaBtn.disabled = false;
    if (!ok || !out.ok) return say(st, out.message || "That did not work.", "bad");
    box.value = (box.value.trim() ? box.value.trim() + "\n" : "") + out.text;
    say(st, "Added below. Remove any town you would not commute to.", "good");
  });

  // ---- companies: tick all, and wait for background work ----
  $$("[data-tick]").forEach((b) => b.addEventListener("click", () => {
    $$("#co-form input[name=sid]").forEach((c) => (c.checked = b.dataset.tick === "all"));
  }));
  const co = $("#co-state");
  if (co && !co.hidden) {
    const text = $("#co-state-text");
    const tick = async () => {
      const s = await getState().catch(() => null);
      if (!s) return setTimeout(tick, 3000);
      const adding = s.companies && s.companies.state === "running";
      const asking = s.suggest && s.suggest.state === "running";
      if (adding && s.progress && s.progress.pages) text.textContent = "Looking for careers pages Headstart can read for " + s.progress.pages + " companies with no standard job board. About a minute…";
      else if (adding && s.progress && s.progress.total) text.textContent = "Finding each company's job board (" + (s.progress.done || 0) + " of " + s.progress.total + ")…";
      if (adding || asking) return setTimeout(tick, 2500);
      location.href = "/setup/companies";
    };
    setTimeout(tick, 2500);
  }

  // ---- phone: test push ----
  const push = $("#push-test");
  if (push) push.addEventListener("click", async () => {
    const st = $("#push-status");
    say(st, "Sending…", "wait");
    const { data: out } = await postJSON("/setup/phone/test").catch(() => ({ data: {} }));
    say(st, out.message || "Could not send.", out.ok ? "good" : "bad");
  });

  // ---- trial: wait for it ----
  const trial = $("#trial");
  if (trial && trial.dataset.state === "running") {
    const names = { score: "Scoring the sample posting…", draft: "Drafting a resume and letter. This is the slow step…", verify: "Fact-checking the draft…" };
    const tick = async () => {
      const s = await getState().catch(() => null);
      if (!s || !s.trial || s.trial.state === "running") {
        const now = s && s.progress && names[s.progress.trial];
        if (now) $("#trial-busy-text").textContent = now;
        return setTimeout(tick, 2500);
      }
      location.href = "/setup/finish";
    };
    setTimeout(tick, 2500);
  }

  // ---- the career-bank editor ----
  const editor = $("#bank-editor");
  if (editor) {
    const src = JSON.parse($("#bank-data").textContent);
    const bank = src.bank || {};
    const cats = src.categories || [];
    const status = $("#bank-status");
    let dirty = false;
    const touch = () => { dirty = true; };

    const input = (obj, key, attrs) => {
      const multi = attrs && attrs.rows;
      const n = el(multi ? "textarea" : "input", Object.assign(multi ? {} : { type: "text" }, attrs || {}));
      n.value = obj[key] == null ? "" : obj[key];
      n.addEventListener("input", () => { obj[key] = n.value; touch(); });
      return n;
    };
    const field = (label, node, flex) => el("div", { style: "flex:" + (flex || 1) + ";min-width:9rem" }, [el("label", { text: label }), node]);
    const removeBtn = (label, fn) => el("button", { class: "btn small ghost wiz-x", type: "button", "aria-label": label, title: label, text: "✕", onclick: fn });
    const section = (title, hint) => {
      const s = el("section", { class: "wiz-sec" }, [el("h2", { text: title })]);
      if (hint) s.append(el("p", { class: "sub small", text: hint, style: "margin-top:-.4rem" }));
      return s;
    };

    function listOf(items, drawItem, addLabel, blank) {
      const wrap = el("div");
      const draw = () => {
        wrap.replaceChildren();
        items.forEach((item, i) => wrap.append(drawItem(item, () => { items.splice(i, 1); touch(); draw(); })));
        wrap.append(el("div", { class: "actions" }, el("button", {
          class: "btn small ghost", type: "button", text: addLabel,
          onclick: () => { items.push(blank()); touch(); draw(); const f = $$("input,textarea", wrap.children[items.length - 1])[0]; if (f) f.focus(); },
        })));
      };
      draw();
      return wrap;
    }

    function render() {
      editor.replaceChildren();
      bank.identity = bank.identity || {};
      ["positioning", "experiences", "education", "skills", "extras", "open_questions"].forEach((k) => { bank[k] = bank[k] || []; });

      if (bank.open_questions.length) {
        const q = section("Questions to settle", "Things your documents disagree on or leave out. Fix the line below that each one is about, then tick it off.");
        q.classList.add("card");
        bank.open_questions.slice().forEach((text) => {
          const box = el("input", { type: "checkbox" });
          box.addEventListener("change", () => {
            const i = bank.open_questions.indexOf(text);
            if (box.checked && i >= 0) bank.open_questions.splice(i, 1);
            if (!box.checked && i < 0) bank.open_questions.push(text);
            touch();
          });
          q.append(el("label", { class: "check" }, [box, el("span", { text })]));
        });
        editor.append(q);
      }

      const id = section("You", "Printed at the top of every resume exactly as written here.");
      const c = el("div", { class: "card" });
      c.append(el("div", { class: "inline" }, [field("Name", input(bank.identity, "name"), 2), field("City and state", input(bank.identity, "location"), 2)]));
      c.append(el("div", { class: "inline" }, [field("Email", input(bank.identity, "email", { type: "email" }), 2), field("Phone", input(bank.identity, "phone", { type: "tel" }))]));
      c.append(el("div", { class: "inline" }, [field("LinkedIn", input(bank.identity, "linkedin")), field("Website", input(bank.identity, "website")), field("GitHub", input(bank.identity, "github"))]));
      id.append(c);
      editor.append(id);

      const pos = section("What is true about you overall", "Two to four plain statements: years in a field, the scale you have worked at, what kind of experience yours is and is not. Drafts lean on these for your summary.");
      pos.append(listOf(bank.positioning, (p, remove) => el("div", { class: "wiz-line" }, [input(p, "text", { rows: 2, "aria-label": "Statement" }), removeBtn("Remove this statement", remove)]),
        "Add a statement", () => ({ text: "" })));
      editor.append(pos);

      const exp = section("Jobs", "Most recent first. One fact per line: what you did, with the numbers exactly as you would defend them in an interview. Dates as year and month, like 2021-03. Leave the end blank for a job you still hold.");
      exp.append(listOf(bank.experiences, (e, remove) => {
        e.bullets = e.bullets || [];
        const card = el("div", { class: "card wiz-job" });
        card.append(el("div", { class: "inline" }, [field("Job title", input(e, "title"), 2), field("Employer", input(e, "employer"), 2), removeBtn("Remove this job", () => {
          if (confirm("Remove this job and everything under it?")) remove();
        })]));
        card.append(el("div", { class: "inline" }, [field("Location", input(e, "location"), 2), field("Started", input(e, "start", { placeholder: "2021-03", inputmode: "numeric" })), field("Ended", input(e, "end", { placeholder: "still here", inputmode: "numeric" }))]));
        card.append(el("label", { text: "What you did there" }));
        card.append(listOf(e.bullets, (b, rm) => el("div", { class: "wiz-line" }, [input(b, "text", { rows: 2, "aria-label": "One fact about this job" }), removeBtn("Remove this line", rm)]),
          "Add a line", () => ({ text: "" })));
        return card;
      }, "Add a job", () => ({ title: "", employer: "", location: "", start: "", end: "", bullets: [{ text: "" }] })));
      editor.append(exp);

      const edu = section("Education");
      edu.append(listOf(bank.education, (d, remove) => el("div", { class: "card" }, [
        el("div", { class: "inline" }, [field("School", input(d, "institution"), 2), field("Degree", input(d, "degree")), field("Field", input(d, "field")), field("Date", input(d, "date", { placeholder: "May 2020" })), removeBtn("Remove this entry", remove)]),
        field("Detail (honours, thesis), optional", input(d, "detail")),
      ]), "Add education", () => ({ institution: "", degree: "", field: "", date: "", detail: "" })));
      editor.append(edu);

      const sk = section("Skills", "Tools, technologies, methods, licences. Only what is listed here may appear in a resume's skills line, so remove anything you could not talk about for five minutes.");
      const names = Array.from(new Set(cats.concat(bank.skills.map((s) => s.category).filter(Boolean))));
      const dl = el("datalist", { id: "skill-cats" }, names.map((n) => el("option", { value: n })));
      sk.append(dl);
      const grid = el("div", { class: "card" });
      grid.append(listOf(bank.skills, (s, remove) => el("div", { class: "wiz-line" }, [
        input(s, "name", { "aria-label": "Skill", placeholder: "Skill" }),
        input(s, "category", { "aria-label": "Group", placeholder: "group", list: "skill-cats", style: "max-width:10rem" }),
        removeBtn("Remove this skill", remove),
      ]), "Add a skill", () => ({ name: "", category: names[0] || "" })));
      sk.append(grid);
      editor.append(sk);

      const ex = section("Anything else", "Certifications, publications, awards, volunteering, languages.");
      ex.append(listOf(bank.extras, (x, remove) => el("div", { class: "wiz-line" }, [
        input(x, "kind", { "aria-label": "Kind", placeholder: "kind", style: "max-width:10rem" }),
        input(x, "text", { "aria-label": "Fact", placeholder: "the fact" }),
        removeBtn("Remove this", remove),
      ]), "Add something", () => ({ kind: "", text: "" })));
      editor.append(ex);
    }
    render();

    async function save(anyway) {
      say(status, "Saving…", "wait");
      const { ok, status: code, data: out } = await postJSON("/setup/review", { bank, anyway: !!anyway });
      if (ok && out.ok) { dirty = false; location.href = out.next; return; }
      if (code === 409 && out.problems) {
        say(status, out.message, "bad");
        if (confirm(out.message + "\n\nSave anyway and come back to it?")) return save(true);
        return;
      }
      say(status, out.message || "Could not save.", "bad");
    }
    $("#bank-save").addEventListener("click", () => save(false));
    window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
  }
})();
