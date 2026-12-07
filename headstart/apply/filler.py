"""Prefill an application form in a visible browser, then stop.

Hard rules, enforced in code:
  - never click a submit / apply button (see _safe_to_click)
  - never touch demographic or EEO questions
  - never type into a password field, sign in, or create an account
  - never interact with a CAPTCHA
  - only fill values that come from the career bank, config/answers.yaml, or answers
    already drafted and shown on the apply kit; a blank answer is left blank

Field layouts verified against live forms (Nov 2026):
  Greenhouse  #first_name #last_name #email #phone #resume #cover_letter #question_<id>
              (dropdowns are type-ahead comboboxes), #candidate-location
  Lever       [name=name|email|phone|location|org|urls[LinkedIn]] #resume-upload-input
  Ashby       #_systemfield_name #_systemfield_email #_systemfield_resume, questions by label
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import bank, db
from ..config import Config, load_answers, load_profile
from ..util import iso_in, now_iso

log = logging.getLogger(__name__)

EEO = re.compile(r"gender|\brace\b|ethnic|veteran|disab|hispanic|latino|pronoun|sexual|orientation|"
                 r"transgender|lgbt|identify as|date of birth|\bage\b|self[- ]identif|demographic|eeoc?\b", re.I)
MUST_ANSWER = ("work_auth", "sponsorship", "start", "relocate")
SUBMITTISH = re.compile(r"submit|apply|send (my )?application|finish|complete application", re.I)
CONFIRMED = re.compile(r"thank you for (applying|your application|your interest)|application (has been |was )?"
                       r"(received|submitted)|thanks for applying|we(’|'| ha)ve received your application|"
                       r"successfully (applied|submitted)", re.I)
OTHER_COUNTRY = re.compile(r"\b(ireland|united kingdom|uk|canada|germany|france|india|australia|netherlands|"
                           r"spain|singapore|japan|mexico|brazil|israel|poland|sweden|europe|eu)\b", re.I)

# semantic key → label patterns (id/name shortcuts are handled separately)
LABELS = [
    ("first_name", r"^(legal )?first name|given name"),
    ("last_name", r"^(legal )?last name|family name|surname"),
    ("preferred_name", r"preferred (first )?name"),
    ("full_name", r"^(full |legal )?name\b|your name"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile"),
    ("linkedin", r"linkedin"),
    ("github", r"github"),
    ("website", r"website|portfolio"),
    ("org", r"current (company|employer)"),
    ("sponsorship", r"sponsor"),
    ("work_auth", r"authori[sz]ed to work|authori[sz]ation to work|eligible to work|right to work|work authori[sz]ation"),
    ("salary", r"salary|desired (total )?(pay|compensation)|compensation (expectation|range|requirement)|pay expectation"),
    ("start", r"start date|when (can|could|would) you (be able to )?start|available to start|notice period"),
    ("relocate", r"relocat"),
    ("how_heard", r"how did you (hear|find|learn)|where did you (hear|find)|how you heard"),
    ("location", r"^(current )?location|city( and state)?|where are you (located|based)"),
]

_ENUMERATE = """() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return s.visibility !== 'hidden' && s.display !== 'none' && (r.width > 0 || el.type === 'file'); };
  const text = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\\s+/g, ' ').trim();
  const labelOf = el => {
    let t = '';
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = text(l); }
    if (!t && el.getAttribute('aria-labelledby')) t = el.getAttribute('aria-labelledby').split(' ').map(i => text(document.getElementById(i))).join(' ');
    if (!t && el.closest('label')) t = text(el.closest('label'));
    if (!t) t = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
    return t.slice(0, 300);
  };
  const groupOf = (el, own) => {
    const fs = el.closest('fieldset');
    if (fs && fs.querySelector('legend')) return text(fs.querySelector('legend')).slice(0, 300);
    let n = el.parentElement;
    for (let i = 0; i < 8 && n; i++, n = n.parentElement) {
      const qs = n.querySelectorAll(':scope > label, :scope > .application-label, :scope > .text, :scope > legend, :scope > p, :scope > div > label, :scope > [class*="question-title"], :scope > [class*="QuestionTitle"]');
      for (const q of qs) {
        const t = text(q);
        if (!q.contains(el) && t && t !== own && !q.querySelector('input')) return t.slice(0, 300);
      }
    }
    return '';
  };
  const out = [];
  let i = 0;
  document.querySelectorAll('input, textarea, select').forEach(el => {
    const type = el.tagName === 'SELECT' ? 'select' : (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) return;
    if (!vis(el)) return;
    el.setAttribute('data-hs', String(i));
    const own = labelOf(el);
    out.push({i: i++, tag: el.tagName.toLowerCase(), type, id: el.id || '', name: el.getAttribute('name') || '',
              role: el.getAttribute('role') || ((el.getAttribute('aria-autocomplete') || el.getAttribute('aria-haspopup') ||
                     /select__input|combobox|dropdown/i.test(el.className || '')) ? 'combobox' : ''), label: own,
              group: (type === 'radio' || type === 'checkbox') ? groupOf(el, own) : '',
              value: type === 'file' ? (el.files.length ? 'file' : '')
                   : type === 'select' ? ((el.selectedIndex <= 0 && /^(-+\\s*)?(select|choose|please)|^$/i.test((el.options[0] ? el.options[0].text : '').trim())) ? '' : el.value)
                   : (el.value || ''),
              checked: !!el.checked,
              options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()) : []});
  });
  return out;
}"""

_BANNER = """(d) => {
  document.getElementById('headstart-banner')?.remove();
  const b = document.createElement('div');
  b.id = 'headstart-banner';
  b.style.cssText = 'position:fixed;top:12px;right:12px;z-index:2147483647;width:320px;max-height:80vh;overflow:auto;' +
    'background:#14213d;color:#eef1f5;font:13px/1.45 -apple-system,system-ui,sans-serif;padding:14px 16px;' +
    'border-radius:10px;box-shadow:0 8px 30px rgba(0,0,0,.35)';
  const h = (t, s) => { const e = document.createElement(t); if (s) e.style.cssText = s; return e; };
  const title = h('div', 'font-weight:700;font-size:14px;margin-bottom:6px'); title.textContent = 'Headstart prefilled this form';
  const sub = h('div', 'margin-bottom:8px;opacity:.85'); sub.textContent = 'Check every field, then press Submit yourself. Headstart never submits.';
  b.append(title, sub);
  const list = (label, items, color) => {
    if (!items.length) return;
    const l = h('div', 'font-weight:600;margin-top:8px;color:' + color); l.textContent = label; b.append(l);
    items.forEach(t => { const r = h('div', 'padding-left:10px'); r.textContent = '· ' + t; b.append(r); });
  };
  list('Filled', d.filled, '#7fe0a8');
  list('Yours to do', d.yours, '#ffd27a');
  const x = h('button', 'margin-top:10px;background:none;border:1px solid #6b7894;color:inherit;border-radius:6px;padding:3px 10px;cursor:pointer');
  x.textContent = 'Hide'; x.type = 'button'; x.onclick = () => b.remove(); b.append(x);
  document.body.appendChild(b);
}"""


@dataclass
class Report:
    filled: list[str] = field(default_factory=list)
    yours: list[str] = field(default_factory=list)
    blocked: str = ""

    def add_yours(self, text: str) -> None:
        text = " ".join(text.split())[:90]
        if text and text not in self.yours:
            self.yours.append(text)

    def summary(self) -> str:
        return f"filled {len(self.filled)}: {', '.join(self.filled)[:300]} | yours: {'; '.join(self.yours)[:300]}"


def yes_no(text: str | None) -> str | None:
    t = (text or "").strip().lower()
    if t.startswith("yes"):
        return "Yes"
    if t.startswith("no"):
        return "No"
    return None


def build_data(job: dict, packet: dict | None, cfg: Config) -> dict:
    """Everything the filler is allowed to type, keyed by meaning."""
    profile = load_profile(cfg)
    ident = profile.get("identity") or {}
    std = load_answers(cfg)
    first, last = bank.first_last(ident.get("name", ""))
    current = next((e for e in bank.experiences(profile) if not e.get("end")), None)
    link = ident.get("linkedin") or std.get("linkedin_profile") or ""
    if link and not link.startswith("http"):
        link = "https://" + link
    files = (packet or {}).get("files") or {}
    prefer = cfg["apply"].get("upload_format", "pdf")
    pick = lambda kind: next((files[k] for k in (f"{kind}_{prefer}", f"{kind}_pdf", f"{kind}_docx")
                              if files.get(k) and Path(files[k]).exists()), None)
    data = {
        "first_name": first, "last_name": last, "full_name": ident.get("name", ""),
        "email": ident.get("email", ""), "phone": ident.get("phone", ""),
        "location": ident.get("location", ""), "linkedin": link,
        "github": ident.get("github", ""), "website": ident.get("website", ""),
        "org": (current or {}).get("employer", ""),
        "work_auth": std.get("work_authorization") or "", "sponsorship": std.get("sponsorship_required") or "",
        "salary": std.get("salary_expectations") or "", "start": std.get("earliest_start_date") or "",
        "relocate": std.get("willing_to_relocate") or "", "how_heard": std.get("how_did_you_hear") or "",
        "resume_file": pick("resume"), "cover_file": pick("letter"),
        "cover_text": "\n\n".join(p["text"] for p in ((packet or {}).get("letter") or {}).get("paragraphs") or []
                                  if p.get("text")),
    }
    answers = {}
    for qid, a in ((packet or {}).get("answers") or {}).items():
        # Only answers that went through the truth rules and came back clean are typed for him.
        if a.get("answer") and not a.get("needs_user") and a.get("checked") and not a.get("flags"):
            answers[qid] = {"label": a.get("label", ""), "answer": a["answer"]}
    data["answers"] = answers
    return data


def classify(f: dict) -> str | None:
    """Which meaning a form field has, or None if Headstart should leave it alone."""
    ident = f"{f['id']} {f['name']}".lower()
    label = (f["label"] or "").strip()
    both = f"{label} {f['group']}"
    if f["type"] == "password" or "captcha" in ident:
        return "skip"
    if EEO.search(ident) or EEO.search(both):
        return "eeo"
    if f["type"] == "file":
        if re.search(r"cover", ident + " " + both, re.I):
            return "cover_file"
        if re.search(r"resume|cv\b", ident + " " + both, re.I):
            return "resume_file"
        return None
    exact = {"first_name": "first_name", "last_name": "last_name", "preferred_name": "preferred_name",
             "email": "email", "phone": "phone", "candidate-location": "location", "location-input": "location",
             "_systemfield_name": "full_name", "_systemfield_email": "email", "_systemfield_phone": "phone",
             "_systemfield_location": "location"}
    if f["id"] in exact:
        return exact[f["id"]]
    by_name = {"name": "full_name", "email": "email", "phone": "phone", "location": "location", "org": "org",
               "urls[linkedin]": "linkedin", "urls[github]": "github", "urls[portfolio]": "website",
               "cover_letter_text": "cover_text", "comments": None}
    if f["name"].lower() in by_name:
        return by_name[f["name"].lower()]
    question = label if f["type"] not in ("radio", "checkbox") else f["group"]
    q = question.strip().rstrip("*✱ ").strip()
    if not q:
        return None
    if re.search(r"sponsor", q, re.I) and re.search(r"authori[sz]", q, re.I):
        return None         # one question, two facts: the user answers it
    for key, pat in LABELS:
        if re.search(pat, q, re.I):
            if key in ("work_auth", "sponsorship") and OTHER_COUNTRY.search(q) and not re.search(
                    r"united states|\bU\.?S\.?A?\b", q):
                return None
            return key
    return None


def _safe_to_click(frame, selector: str) -> bool:
    return frame.evaluate(
        """(sel) => { const el = document.querySelector(sel); if (!el) return false;
            const t = (el.getAttribute('type') || '').toLowerCase();
            const tag = el.tagName.toLowerCase();
            if (t === 'submit' || tag === 'button' || tag === 'a') return false;
            return true; }""", selector)


def _fill_combobox(frame, sel: str, value: str) -> bool:
    """Type-ahead dropdown (Greenhouse). Picks an option only on a confident match."""
    if not _safe_to_click(frame, sel):
        return False
    loc = frame.locator(sel)
    loc.click()
    loc.fill("")
    loc.type(value[:40], delay=15)
    try:
        frame.wait_for_selector("[role=option]", timeout=2500)
    except Exception:
        loc.press("Escape")
        return False
    options = frame.locator("[role=option]")
    want = value.strip().lower()
    texts = [t.strip() for t in options.all_inner_texts()]
    idx = next((i for i, t in enumerate(texts) if t.lower() == want), None)
    if idx is None and len(want) > 3:
        idx = next((i for i, t in enumerate(texts) if t.lower().startswith(want)), None)
    if idx is None or SUBMITTISH.fullmatch(texts[idx]):
        loc.fill("")
        loc.press("Escape")
        return False
    options.nth(idx).click()
    return True


def fill_frame(frame, data: dict, report: Report) -> None:
    fields = frame.evaluate(_ENUMERATE)
    by_label = {re.sub(r"\W+", " ", a["label"]).strip().lower(): a["answer"] for a in data["answers"].values()}
    radio_done: set[str] = set()
    names = {"first_name": "first name", "last_name": "last name", "full_name": "name", "email": "email",
             "phone": "phone", "location": "location", "linkedin": "LinkedIn", "github": "GitHub",
             "website": "website", "org": "current company", "work_auth": "work authorization",
             "sponsorship": "sponsorship", "salary": "pay expectations", "start": "start date",
             "relocate": "relocation", "how_heard": "how you heard", "resume_file": "resume",
             "cover_file": "cover letter", "cover_text": "cover letter text"}

    for f in fields:
        sel = f'[data-hs="{f["i"]}"]'
        key = classify(f)
        question = (f["label"] if f["type"] not in ("radio", "checkbox") else f["group"]).strip()
        if key == "skip":
            continue
        if key == "eeo":
            report.add_yours("Demographic questions (always yours)")
            continue

        value, suggested = None, False
        if f["id"] in data["answers"]:
            value, shown = data["answers"][f["id"]]["answer"], data["answers"][f["id"]]["label"][:50]
            suggested = True
        elif key and key != "preferred_name":
            value, shown = data.get(key), names.get(key, key)
        else:
            norm = re.sub(r"\W+", " ", question).strip().lower()
            if norm and norm in by_label:
                value, shown, suggested = by_label[norm], question[:50], True
        # A choice the model suggested is never selected for the user: picking an option is
        # an attestation. It is shown as a suggestion; only free-text drafts are typed in.
        if value and suggested and (f["tag"] == "select" or f["type"] in ("radio", "checkbox")
                                    or f["role"] == "combobox"):
            if f["type"] != "radio" or f["name"] not in radio_done:
                radio_done.add(f["name"]) if f["type"] == "radio" else None
                report.add_yours(f"{question.rstrip('*✱ ')[:60]} (suggested: {value[:24]})")
            continue
        if not value:
            required = "*" in question or "✱" in question
            if f["type"] == "file":
                if key in ("resume_file", "cover_file") and not f["value"] and (key == "resume_file" or required):
                    report.add_yours("Attach your " + ("resume" if key == "resume_file" else "cover letter"))
            elif f["type"] == "radio":
                if f["name"] not in radio_done and question:
                    radio_done.add(f["name"])
                    report.add_yours(question.rstrip("*✱ "))
            elif f["type"] == "checkbox":
                if required and question:
                    report.add_yours(question.rstrip("*✱ "))
            elif question and not f["value"] and (required or key in MUST_ANSWER):
                report.add_yours(question.rstrip("*✱ "))
            continue

        try:
            if f["type"] == "file":
                if not f["value"]:
                    frame.locator(sel).set_input_files(value)
                    report.filled.append(shown)
            elif f["type"] == "radio":
                if f["name"] in radio_done:
                    continue
                want = yes_no(value) or value
                if f["label"].strip().lower() == want.strip().lower():
                    frame.locator(sel).check()
                    radio_done.add(f["name"])
                    report.filled.append(shown)
            elif f["type"] == "checkbox":
                if question:
                    report.add_yours(question.rstrip("*✱ "))
            elif f["tag"] == "select":
                if f["value"]:
                    continue
                want = (yes_no(value) or value).strip().lower()
                opt = next((o for o in f["options"] if o.lower() == want), None)
                if opt and not EEO.search(" ".join(f["options"])):
                    frame.locator(sel).select_option(label=opt)
                    report.filled.append(shown)
                else:
                    report.add_yours(question.rstrip("*✱ "))
            elif f["role"] == "combobox":
                if f["value"]:
                    continue
                want = yes_no(value) if key in ("work_auth", "sponsorship", "relocate") else value
                if want and _fill_combobox(frame, sel, want):
                    report.filled.append(shown)
                else:
                    report.add_yours(question.rstrip("*✱ ") or shown)
            else:
                if not f["value"]:
                    frame.locator(sel).fill(str(value))
                    report.filled.append(shown)
        except Exception as e:
            log.debug("could not fill %s: %s", shown, e)
            report.add_yours(question.rstrip("*✱ ") or shown)

    for name in {f["name"] for f in fields if f["type"] == "radio"} - radio_done:
        group = next((f["group"] for f in fields if f["name"] == name and f["group"]), "")
        if group and not EEO.search(group):
            report.add_yours(group.rstrip("*✱ "))


def detect_blockers(page) -> str:
    """A sign-in or account-creation wall means stop; the user handles it."""
    info = page.evaluate("""() => {
        const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
        const pw = [...document.querySelectorAll('input[type=password]')].filter(vis).length;
        const fields = [...document.querySelectorAll('input:not([type=hidden]), textarea, select')].filter(vis).length;
        return {pw, fields, text: (document.body.innerText || '').slice(0, 4000)};
    }""")
    if info["pw"] and info["fields"] <= 6:
        return "This page wants you to sign in or create an account first."
    if re.search(r"(sign in|log in|create an account) to (apply|continue)", info["text"], re.I) and info["fields"] <= 4:
        return "This page wants you to sign in or create an account first."
    return ""


def fill_page(page, data: dict) -> Report:
    """Fill every form on the page (and in embedded application frames). Never submits."""
    report = Report()
    report.blocked = detect_blockers(page)
    if report.blocked:
        report.add_yours(report.blocked)
        return report
    captcha = False
    for frame in page.frames:
        url = frame.url or ""
        if re.search(r"recaptcha|hcaptcha|turnstile|challenges\.cloudflare", url):
            captcha = True
            continue
        if frame != page.main_frame and not re.search(r"greenhouse\.io|lever\.co|ashbyhq\.com", url):
            continue
        try:
            fill_frame(frame, data, report)
        except Exception as e:
            log.warning("could not read a frame (%s): %s", url[:60], e)
    if captcha:
        report.add_yours("CAPTCHA, if one appears")
    report.add_yours("Read it through and press Submit")
    return report


def show_banner(page, report: Report) -> None:
    try:
        page.evaluate(_BANNER, {"filled": report.filled, "yours": report.yours})
    except Exception as e:
        log.debug("banner failed: %s", e)


def _apply_url(job: dict) -> str:
    url = job.get("apply_url") or job.get("url") or ""
    if "jobs.lever.co" in url and not url.rstrip("/").endswith("/apply"):
        url = url.rstrip("/") + "/apply"
    if "jobs.ashbyhq.com" in url and not url.rstrip("/").endswith("/application"):
        url = url.rstrip("/") + "/application"
    return url


def prefill_job(job_id: int, cfg: Config) -> Report | None:
    """Open the application in a visible browser, fill it, leave it open for the user."""
    from ..render import ensure_rendered
    from playwright.sync_api import sync_playwright

    from .. import truth
    job = db.job(job_id)
    packet = db.latest_packet(job_id)
    if not job or not packet:
        return None
    # The last check before anything is typed, whoever called: the version being filled must have passed
    # the fact check as it reads right now, and the person must have approved it.
    why = truth.gate(packet)
    if job["status"] not in ("approved", "filled"):
        why.append("the packet has not been approved")
    if why:
        db.event(job_id, "prefill_refused", "; ".join(why)[:300])
        return None
    ensure_rendered(packet["id"], cfg)
    packet = db.packet(packet["id"])
    url = _apply_url(job)
    if not url:
        db.event(job_id, "prefill_error", "this job has no application link")
        return None
    data = build_data(job, packet, cfg)

    with sync_playwright() as pw:
        kwargs = {"headless": False, "no_viewport": True}
        if cfg["apply"].get("browser_channel"):
            kwargs["channel"] = cfg["apply"]["browser_channel"]
        ctx = pw.chromium.launch_persistent_context(str(cfg.data_dir / "browser_profile"), **kwargs)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:        # forms often render after the page itself; give them a moment to settle
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(1500)
            # Some boards show the description first; the form is one click on "Apply" away.
            # That click is the user's too: Headstart only fills a form that is already showing.
            report = fill_page(page, data)
            show_banner(page, report)
            if job["status"] == "approved":
                db.set_status(job_id, "filled", filled_at=now_iso())
            db.event(job_id, "prefilled", report.summary()[:480])

            deadline = time.monotonic() + cfg["apply"].get("keep_open_minutes", 45) * 60
            while time.monotonic() < deadline:
                try:
                    if page.is_closed() or not ctx.pages:
                        break
                    body = page.evaluate("() => (document.body.innerText || '').slice(0, 3000)")
                    if CONFIRMED.search(body) or re.search(r"/(confirmation|thanks|thank-you|submitted)\b", page.url):
                        db.set_status(job_id, "applied", applied_at=now_iso(), stage=None,
                                      follow_up_at=iso_in(days=cfg["tracking"].get("follow_up_days", 7)))
                        db.event(job_id, "confirmed_applied", "the site showed its confirmation page")
                        page.wait_for_timeout(15000)
                        break
                    page.wait_for_timeout(2000)
                except Exception:
                    break       # window closed or navigated mid-check
            return report
        finally:
            try:
                ctx.close()
            except Exception:
                pass
