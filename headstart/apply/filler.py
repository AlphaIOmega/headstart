"""Prefill an application form in a visible browser, then stop.

Hard rules, enforced in code:
  - never click a submit / apply button (see _safe_to_click)
  - never touch demographic or EEO questions
  - never type into a password field, sign in, or create an account
  - never interact with a CAPTCHA
  - never tick a consent box or answer a legal statement, a sensitive question (government ID, background)
    or a choice the model only suggested
  - only fill values that come from the career bank, config/answers.yaml, or answers
    already drafted and shown on the apply kit; a blank answer is left blank
  - only on the approved destination (same employer domain, or the same employer's board on a supported system)
    and in embedded frames of a supported system; only the application form, not other forms on the page
  - plan first, write second: the plan is shown in the browser and nothing is typed until the person presses
    Fill; files are attached only when the owner ticked that in the apply kit; contact details only unless the
    owner asked for answers too and the form is on a supported system
  - every written field is read back; the session's outcome is blocked, nothing filled, partial or filled, and a
    confirmation-looking page is only a suggestion; the record keeps the plan and counts, never a typed value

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
from urllib.parse import parse_qs, urlparse

from .. import bank, db
from ..config import Config, load_answers, load_profile
from ..util import now_iso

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
              form: el.form ? [...document.forms].indexOf(el.form) : -1,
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


# What the filler may do with each kind of field. Contact details are the narrowest, best-understood scope; standard
# and approved answers are added only where the owner asked for them and the form's layout is known (SUPPORTED).
CONTACT = ("first_name", "last_name", "full_name", "email", "phone", "location", "linkedin", "github", "website", "org")
STANDARD = ("work_auth", "sponsorship", "salary", "start", "relocate", "how_heard", "cover_text")
SUPPORTED = {"greenhouse.io": "Greenhouse", "lever.co": "Lever", "ashbyhq.com": "Ashby"}
CONTACT_ONLY = {"scope": "contact", "files": False}
FULL = {"scope": "answers", "files": True}

ATTEST = re.compile(r"signature|\bsign(ed)? (here|below)|certif|attest|acknowledg|\bi agree|agree to|consent|"
                    r"terms (of|and)|privacy (policy|notice)|\bdeclare|truthful|true and (accurate|complete)|"
                    r"background check|\bgdpr\b|data (processing|retention)", re.I)
SENSITIVE = re.compile(r"social security|\bssn\b|passport|driver'?s licen|national (id|insurance)|tax (id|number)|"
                       r"\bitin\b|\bbank\b|routing number|credit card|criminal|convicted|felony|arrest", re.I)
CREDENTIAL = re.compile(r"password|passcode|user ?name|\blog ?in\b|\bsign ?in\b|one[- ]time|verification code|"
                        r"\botp\b|\bpin\b|captcha", re.I)
CAPTCHA_URL = re.compile(r"recaptcha|hcaptcha|turnstile|challenges\.cloudflare", re.I)

NAMES = {"first_name": "first name", "last_name": "last name", "full_name": "name", "email": "email",
         "phone": "phone", "location": "location", "linkedin": "LinkedIn", "github": "GitHub",
         "website": "website", "org": "current company", "work_auth": "work authorization",
         "sponsorship": "sponsorship", "salary": "pay expectations", "start": "start date",
         "relocate": "relocation", "how_heard": "how you heard", "resume_file": "resume",
         "cover_file": "cover letter", "cover_text": "cover letter text", "answer": "approved answer"}

# Leaves the person could have had filled (a missing saved answer, a choice Headstart only suggests): any of these on
# a required question makes the session "partial". The always-yours kinds (demographic, consent, sensitive,
# sign-in) and the person's own choice to attach files by hand do not.
OPEN = ("no saved answer", "suggested choice", "no matching option", "not recognised", "outside the chosen scope")


@dataclass
class Step:
    """One field of the application form and what Headstart will do with it. `value` is what would be typed:
    it lives only in memory for the session and is never recorded, logged or shown on the employer's page."""
    frame: int
    i: int
    field: str
    key: str = ""
    action: str = "leave"           # type | choose | check | combo | upload | leave
    reason: str = ""
    required: bool = False
    shown: str = ""
    value: str = ""


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    frames: list = field(default_factory=list)
    yours: list[str] = field(default_factory=list)
    blocked: str = ""
    absent: str = ""
    site: str = ""
    host: str = ""
    url: str = ""
    other_forms: int = 0
    captcha: bool = False
    open_required: int = 0
    policy: dict = field(default_factory=lambda: dict(CONTACT_ONLY))

    def writes(self) -> list[Step]:
        return [s for s in self.steps if s.action != "leave"]

    def add_yours(self, text: str) -> None:
        text = " ".join(text.split())[:90]
        if text and text not in self.yours:
            self.yours.append(text)

    def record(self) -> dict:
        """The plan as stored: which form field gets which kind of value, and why the rest are left. No values."""
        return {"site": self.site, "host": self.host, "blocked": self.blocked, "absent": self.absent,
                "other_forms": self.other_forms, "captcha": self.captcha, "policy": self.policy,
                "writes": len(self.writes()), "uploads": sum(s.action == "upload" for s in self.steps),
                "steps": [{"field": s.field[:80], "meaning": s.key, "action": s.action, "reason": s.reason,
                           "required": s.required} for s in self.steps]}


@dataclass
class Report:
    filled: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    uploaded: list[str] = field(default_factory=list)
    yours: list[str] = field(default_factory=list)
    blocked: str = ""
    absent: str = ""
    detail: str = ""
    open_required: int = 0

    def add_yours(self, text: str) -> None:
        text = " ".join(text.split())[:90]
        if text and text not in self.yours:
            self.yours.append(text)

    @property
    def outcome(self) -> str:
        """blocked · nothing_filled · partial · filled. A session that wrote nothing is never "filled"."""
        if self.blocked:
            return "blocked"
        if not self.filled:
            return "nothing_filled"
        if self.failed or self.open_required:
            return "partial"
        return "filled"

    def counts(self) -> dict:
        return {"filled": len(self.filled), "failed": len(self.failed), "uploaded": len(self.uploaded),
                "left": len(self.yours), "open_required": self.open_required}

    def summary(self) -> str:
        """For the activity log: counts and outcome, never a value that went into the form."""
        c = self.counts()
        return (f"{self.outcome}: {c['filled']} filled, {c['failed']} could not be filled, {c['uploaded']} file(s) "
                f"attached, {c['left']} left for you")


def yes_no(text: str | None) -> str | None:
    t = (text or "").strip().lower()
    if t.startswith("yes"):
        return "Yes"
    if t.startswith("no"):
        return "No"
    return None


def _pick_files(files: dict, cfg: Config) -> tuple[str | None, str | None]:
    """The resume and letter files to upload: the preferred format, else PDF, else DOCX, if on disk."""
    prefer = cfg["apply"].get("upload_format", "pdf")
    pick = lambda kind: next((files[k] for k in (f"{kind}_{prefer}", f"{kind}_pdf", f"{kind}_docx")
                              if files.get(k) and Path(files[k]).exists()), None)
    return pick("resume"), pick("letter")


def build_data(job: dict, packet: dict | None, cfg: Config, profile: dict | None = None) -> dict:
    """Everything the filler is allowed to type, keyed by meaning."""
    from .. import approval
    profile = profile if profile is not None else load_profile(cfg)
    ident = profile.get("identity") or {}
    std = load_answers(cfg)
    first, last = bank.first_last(ident.get("name", ""))
    current = next((e for e in bank.experiences(profile) if not e.get("end")), None)
    link = ident.get("linkedin") or std.get("linkedin_profile") or ""
    if link and not link.startswith("http"):
        link = "https://" + link
    resume_file, cover_file = _pick_files((packet or {}).get("files") or {}, cfg)
    data = {
        "first_name": first, "last_name": last, "full_name": ident.get("name", ""),
        "email": ident.get("email", ""), "phone": ident.get("phone", ""),
        "location": ident.get("location", ""), "linkedin": link,
        "github": ident.get("github", ""), "website": ident.get("website", ""),
        "org": (current or {}).get("employer", ""),
        "work_auth": std.get("work_authorization") or "", "sponsorship": std.get("sponsorship_required") or "",
        "salary": std.get("salary_expectations") or "", "start": std.get("earliest_start_date") or "",
        "relocate": std.get("willing_to_relocate") or "", "how_heard": std.get("how_did_you_hear") or "",
        "resume_file": resume_file, "cover_file": cover_file,
        "cover_text": "\n\n".join(p["text"] for p in ((packet or {}).get("letter") or {}).get("paragraphs") or []
                                  if p.get("text")),
    }
    # Only answers that went through the truth rules and came back clean are typed for the candidate.
    data["answers"] = approval.allowed_answers(packet)
    return data


def classify(f: dict) -> str | None:
    """Which meaning a form field has, or None if Headstart should leave it alone."""
    ident = f"{f['id']} {f['name']}".lower()
    label = (f["label"] or "").strip()
    both = f"{label} {f['group']}"
    if f["type"] == "password" or "captcha" in ident or CREDENTIAL.search(label) or CREDENTIAL.search(ident):
        return "skip"
    if EEO.search(ident) or EEO.search(both):
        return "eeo"
    if f["type"] == "file":
        if re.search(r"cover", ident + " " + both, re.I):
            return "cover_file"
        if re.search(r"resume|cv\b", ident + " " + both, re.I):
            return "resume_file"
        return None
    if SENSITIVE.search(both) or SENSITIVE.search(ident):
        return "sensitive"
    if ATTEST.search(both):
        return "attest"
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


# ---- where the form is ------------------------------------------------------------------------------------------

def _host(url: str) -> str:
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def site_of(url: str) -> str:
    """The supported application system a URL belongs to (Greenhouse, Lever, Ashby), or ""."""
    h = _host(url)
    return next((name for dom, name in SUPPORTED.items() if h == dom or h.endswith("." + dom)), "")


def _employer_slug(url: str) -> str:
    """On a supported system, the employer's board name in the URL (boards.greenhouse.io/<acme>/jobs/1)."""
    u = urlparse(url or "")
    parts = [p for p in u.path.split("/") if p]
    if parts and parts[0] == "embed":                     # boards.greenhouse.io/embed/job_app?for=acme
        return (parse_qs(u.query).get("for") or [""])[0].lower()
    return parts[0].lower() if parts else ""


def _base(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def destination_problem(intended: str, actual: str) -> str:
    """Why the page the browser is showing is not the application the person approved, or "" if it is.
    The same employer domain (careers.acme.com for acme.com) or the same employer's board on the same supported
    system counts; anything else stops the session before a field is read."""
    if urlparse(intended or "").scheme == "file" or urlparse(actual or "").scheme == "file":
        return "" if (intended or "").split("#")[0] == (actual or "").split("#")[0] else "the page is not the one you approved"
    ih, ah = _host(intended), _host(actual)
    if not ah:
        return "the application page did not load"
    si, sa = site_of(intended), site_of(actual)
    if si or sa:
        if si != sa:
            return f"the page moved to {ah}, not the {si or ih} application you approved"
        a, b = _employer_slug(intended), _employer_slug(actual)
        if a and b and a != b:
            return f"the page moved to a different employer's {sa} form ({ah}/{b})"
        return ""
    if _base(ih) != _base(ah):
        return f"the page moved to {ah}, not {ih}"
    return ""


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


def _captcha_on_page(page) -> bool:
    try:
        return bool(page.evaluate("""() => {
            const vis = el => { const r = el.getBoundingClientRect(); return r.width > 30 && r.height > 30; };
            const sel = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], ' +
                        'iframe[src*="challenges.cloudflare"], .g-recaptcha, .h-captcha, .cf-turnstile, #challenge-form';
            if ([...document.querySelectorAll(sel)].some(vis)) return true;
            return /verify you are (a )?human|checking your browser|i'm not a robot/i.test((document.body.innerText || '').slice(0, 3000));
        }"""))
    except Exception:
        return False


# ---- the plan ---------------------------------------------------------------------------------------------------

def plan_page(page, data: dict, policy: dict | None = None, intended: str | None = None) -> Plan:
    """Read the page and decide, field by field, what Headstart would write and what it leaves. Writes nothing.

    Scope: the main page only when it is the approved destination, plus embedded frames of a supported system.
    Of the forms in scope, only the application form (the one with a resume upload, else the most contact fields
    and drafted questions, at least two) is planned; a newsletter or search box elsewhere on the page is left
    alone."""
    policy = {**CONTACT_ONLY, **(policy or {})}
    plan = Plan(policy=policy, url=page.url or "")
    plan.host, plan.site = _host(plan.url), site_of(plan.url)
    if intended:
        why = destination_problem(intended, plan.url)
        if why:
            plan.blocked = f"Headstart stopped: {why}. Nothing was typed."
            return plan
    plan.blocked = detect_blockers(page)
    if plan.blocked:
        return plan
    plan.captcha = any(CAPTCHA_URL.search(fr.url or "") for fr in page.frames) or _captcha_on_page(page)
    plan.frames = [page.main_frame] + [fr for fr in page.frames if fr != page.main_frame and site_of(fr.url or "")]
    asked = set(data.get("answers") or {}) if policy.get("scope") == "answers" else set()
    candidates = []
    for n, fr in enumerate(plan.frames):
        try:
            fields = fr.evaluate(_ENUMERATE)
        except Exception as e:
            log.warning("could not read a frame (%s): %s", _host(fr.url or ""), type(e).__name__)
            continue
        groups: dict = {}
        for f in fields:
            f["key"] = classify(f)
            groups.setdefault(f.get("form", -1), []).append(f)
        for fs in groups.values():
            contact = len({f["key"] for f in fs if f["key"] in CONTACT})
            known = sum(1 for f in fs if f["id"] and f["id"] in asked)       # this form's own drafted questions
            resume = any(f["key"] == "resume_file" for f in fs)
            candidates.append((10 * resume + contact + known, n, fs))
    good = [c for c in candidates if c[0] >= 2]
    if not good:
        if plan.captcha:
            plan.blocked = ("This page is showing a CAPTCHA or human check. Solve it yourself (Headstart never "
                            "touches one), then press Prefill again, or apply by hand.")
        else:
            plan.absent = "Headstart could not find an application form on this page"
        return plan
    best = max(good, key=lambda c: (c[0], -c[1]))
    plan.other_forms = sum(1 for c in candidates if c is not best and any(f["key"] for f in c[2]))
    _plan_fields(plan, best[1], best[2], data, policy)
    if plan.captcha:
        plan.add_yours("CAPTCHA, if one appears (always yours)")
    plan.add_yours("Read it through and press Submit")
    return plan


def _plan_fields(plan: Plan, frame_n: int, fields: list[dict], data: dict, policy: dict) -> None:
    answers_ok = policy.get("scope") == "answers"
    custom = data.get("answers") or {} if answers_ok else {}
    norm = lambda t: re.sub(r"\W+", " ", t or "").strip().lower()
    by_label = {norm(a["label"]): a["answer"] for a in custom.values()}
    radios_done: set[str] = set()

    for f in fields:
        if f["type"] == "radio":
            if f["name"] in radios_done:
                continue
            radios_done.add(f["name"])
        key = f["key"]
        if f["type"] == "radio":
            present = any(o["checked"] for o in fields if o["type"] == "radio" and o["name"] == f["name"])
        elif f["type"] == "checkbox":
            present = f["checked"]
        else:
            present = bool(f["value"])
        if f["type"] == "checkbox":     # a statement in its own label ("I agree to…") names itself; a short
            question = f["label"] if len(f["label"].strip()) >= 20 else (f["group"] or f["label"])   # option, its group
        else:
            question = f["label"] if f["type"] != "radio" else f["group"]
        question = question.strip()
        q = question.rstrip("*✱ ").strip()
        required = "*" in question or "✱" in question
        step = Step(frame=frame_n, i=f["i"], field=q[:80] or NAMES.get(key or "", ""), key=key or "",
                    required=required)

        def leave(reason: str, yours: str | None = None) -> None:
            step.reason = reason
            plan.steps.append(step)
            if yours:
                plan.add_yours(yours)
                if required and reason in OPEN:
                    plan.open_required += 1

        if key == "skip":
            leave("sign-in or verification", "Sign-in, password and verification fields (always yours)")
            continue
        if key == "eeo":
            leave("demographic", "Demographic questions (always yours)")
            continue
        if key == "attest":
            leave("consent or legal statement", f"{q[:70]} (always yours)" if q else None)
            continue
        if key == "sensitive":
            leave("sensitive", f"{q[:70]} (always yours)" if q else None)
            continue
        if f["type"] == "file":
            what = {"resume_file": "resume", "cover_file": "cover letter"}.get(key or "")
            if not what:
                leave("not recognised", f"Upload: {q[:60]}" if required and q else None)
            elif f["value"]:
                leave("already attached")
            elif not policy.get("files"):
                leave("you chose to attach files yourself",
                      f"Attach your {what}" if key == "resume_file" or required else None)
            elif not data.get(key):
                leave("no file available", f"Attach your {what}" if key == "resume_file" or required else None)
            else:
                step.action, step.value, step.shown = "upload", data[key], what
                plan.steps.append(step)
            continue

        value, shown, suggested = None, NAMES.get(key or "", key or ""), False
        if f["id"] in custom:
            value, shown, suggested = custom[f["id"]]["answer"], custom[f["id"]]["label"][:50], True
            step.key = "answer"
        elif key and key != "preferred_name":
            if key in CONTACT or answers_ok:
                value = data.get(key)
            else:
                leave("outside the chosen scope", q if q and (required or key in MUST_ANSWER) else None)
                continue
        elif norm(question) and norm(question) in by_label:
            value, shown, suggested = by_label[norm(question)], q[:50], True
            step.key = "answer"
        step.shown = shown
        choice = f["tag"] == "select" or f["type"] in ("radio", "checkbox") or f["role"] == "combobox"
        # A choice the model suggested is never selected for the user: picking an option is an attestation.
        if value and suggested and choice:
            leave("suggested choice", f"{q[:60]} (suggested: {value[:24]})")
            continue
        if not value:
            if present:
                leave("already filled on the page")
            elif f["type"] == "radio":
                leave("no saved answer" if key else "not recognised", q if q and not EEO.search(q) else None)
            elif f["type"] == "checkbox":
                leave("tick boxes are yours", q if required and q else None)
            else:
                leave("no saved answer" if key else "not recognised",
                      q if q and (required or key in MUST_ANSWER) else None)
            continue
        if present and f["type"] != "checkbox":
            leave("already filled on the page")
            continue

        if f["type"] == "radio":
            want = (yes_no(value) or value).strip().lower()
            pick = next((o for o in fields if o["type"] == "radio" and o["name"] == f["name"]
                         and o["label"].strip().lower() == want), None)
            if pick:
                step.i, step.action, step.value = pick["i"], "check", pick["label"]
                plan.steps.append(step)
            else:
                leave("no matching option", q or None)
        elif f["type"] == "checkbox":
            leave("tick boxes are yours", q or None)
        elif f["tag"] == "select":
            want = (yes_no(value) or value).strip().lower()
            opt = next((o for o in f["options"] if o.lower() == want), None)
            if f["value"]:
                leave("already filled on the page")
            elif opt and not EEO.search(" ".join(f["options"])):
                step.action, step.value = "choose", opt
                plan.steps.append(step)
            else:
                leave("no matching option", q or None)
        elif f["role"] == "combobox":
            want = yes_no(value) if key in ("work_auth", "sponsorship", "relocate") else value
            if f["value"]:
                leave("already filled on the page")
            elif not want:
                leave("no matching option", q or shown)
            else:
                step.action, step.value = "combo", want
                plan.steps.append(step)
        elif f["value"]:
            leave("already filled on the page")
        else:
            step.action, step.value = "type", str(value)
            plan.steps.append(step)


# ---- writing ----------------------------------------------------------------------------------------------------

def execute(page, plan: Plan) -> Report:
    """Write exactly the plan's fields, and read each one back. Anything that did not take is reported, not hidden."""
    report = Report(yours=list(plan.yours), blocked=plan.blocked, absent=plan.absent,
                    open_required=plan.open_required)
    if plan.blocked or plan.absent:
        return report
    for s in plan.writes():
        frame = plan.frames[s.frame]
        sel = f'[data-hs="{s.i}"]'
        ok = False
        try:
            if s.action == "upload":
                frame.locator(sel).set_input_files(s.value, timeout=5000)
                ok = frame.eval_on_selector(sel, "e => e.files.length > 0")
            elif s.action == "check":
                frame.locator(sel).check(timeout=5000)
                ok = frame.eval_on_selector(sel, "e => e.checked")
            elif s.action == "choose":
                frame.locator(sel).select_option(label=s.value, timeout=5000)
                ok = frame.eval_on_selector(sel, "e => e.selectedIndex >= 0 ? e.options[e.selectedIndex].text.trim() : ''") == s.value
            elif s.action == "combo":
                ok = _fill_combobox(frame, sel, s.value)
            else:
                frame.locator(sel).fill(s.value, timeout=5000)
                ok = bool(frame.eval_on_selector(sel, "e => e.value"))
        except Exception as e:
            log.debug("could not fill a %s field: %s", s.key or "form", type(e).__name__)
        if ok:
            report.filled.append(s.shown)
            if s.action == "upload":
                report.uploaded.append(s.shown)
        else:
            report.failed.append(s.shown)
            report.add_yours(s.field or s.shown)
    return report


def fill_page(page, data: dict, policy: dict | None = None, intended: str | None = None) -> Report:
    """Plan and write in one go (no confirmation step): for tests and callers that already have consent."""
    return execute(page, plan_page(page, data, policy, intended))


# ---- what the person sees in the browser window -----------------------------------------------------------------

_PLAN_BANNER = """(d) => {
  document.getElementById('headstart-banner')?.remove();
  const b = document.createElement('div');
  b.id = 'headstart-banner'; b.setAttribute('role', 'dialog'); b.setAttribute('aria-label', 'Headstart prefill plan');
  b.style.cssText = 'position:fixed;top:12px;right:12px;z-index:2147483647;width:340px;max-height:85vh;overflow:auto;' +
    'background:#14213d;color:#eef1f5;font:13px/1.45 -apple-system,system-ui,sans-serif;padding:14px 16px;' +
    'border-radius:10px;box-shadow:0 8px 30px rgba(0,0,0,.35)';
  const h = (t, s, txt) => { const e = document.createElement(t); if (s) e.style.cssText = s; if (txt) e.textContent = txt; return e; };
  b.append(h('div', 'font-weight:700;font-size:14px;margin-bottom:6px', d.title));
  b.append(h('div', 'margin-bottom:8px;opacity:.85', d.sub));
  const list = (label, items, color) => {
    if (!items.length) return;
    b.append(h('div', 'font-weight:600;margin-top:8px;color:' + color, label));
    items.forEach(t => b.append(h('div', 'padding-left:10px', '· ' + t)));
  };
  list(d.writesLabel, d.writes, '#7fe0a8');
  list(d.failedLabel || '', d.failed || [], '#ff9b8a');
  list('Yours to do', d.yours, '#ffd27a');
  const row = h('div', 'margin-top:12px;display:flex;gap:8px');
  const btn = (txt, go, primary) => { const x = h('button', 'min-height:36px;padding:4px 12px;border-radius:6px;cursor:pointer;' +
      (primary ? 'background:#7fe0a8;color:#14213d;border:0;font-weight:700' : 'background:none;border:1px solid #6b7894;color:inherit'), txt);
      x.type = 'button'; x.onclick = () => { b.dataset.go = go; if (go !== '1') b.style.display = 'none'; }; return x; };
  if (d.confirm) row.append(btn(d.confirm, '1', true));
  row.append(btn(d.close || 'Hide', '0', false));
  b.append(row);
  document.body.appendChild(b);
  if (d.confirm) row.firstChild.focus();
}"""


def show_plan(page, plan: Plan) -> bool:
    """Put the plan on the page before anything is typed: field and kind of value, never the value itself (the
    employer's page can read what is shown on it; the values were shown on the Headstart apply kit instead)."""
    writes = [f"{s.field or s.shown} ← your {s.shown}" if s.key != "answer" else f"{s.field} ← your approved answer"
              for s in plan.writes()]
    uploads = sum(s.action == "upload" for s in plan.steps)
    if plan.absent:
        d = {"title": "No application form here yet",
             "sub": "If the page has an Apply button, press it yourself: Headstart will look again on the next page. "
                    "Or close this and use the apply kit.",
             "writesLabel": "", "writes": [], "yours": [], "close": "Close"}
    elif not writes:
        d = {"title": "Nothing Headstart can fill here",
             "sub": "Every field on this form is one you answer yourself.", "writesLabel": "", "writes": [],
             "yours": plan.yours, "close": "Close"}
    else:
        d = {"title": f"Headstart can fill {len(writes)} field{'s' if len(writes) != 1 else ''} on this form",
             "sub": ("Nothing is typed until you press Fill. "
                     + (f"{uploads} file{'s' if uploads != 1 else ''} will be attached. " if uploads else "No files will be attached. ")
                     + "Headstart never submits."),
             "writesLabel": "Will fill", "writes": writes, "yours": plan.yours, "confirm": "Fill these fields",
             "close": "Cancel"}
    try:
        page.evaluate(_PLAN_BANNER, d)
        return True
    except Exception as e:
        log.debug("plan banner failed: %s", type(e).__name__)
        return False


def show_banner(page, report: Report) -> None:
    titles = {"blocked": "Headstart stopped", "nothing_filled": "Nothing was filled",
              "partial": f"Headstart filled {len(report.filled)} field{'s' if len(report.filled) != 1 else ''}, some are left for you",
              "filled": f"Headstart filled {len(report.filled)} field{'s' if len(report.filled) != 1 else ''}"}
    sub = report.blocked or report.absent or report.detail or "Check every field, then press Submit yourself. Headstart never submits."
    try:
        page.evaluate(_PLAN_BANNER, {"title": titles[report.outcome], "sub": sub, "writesLabel": "Filled",
                                     "writes": report.filled, "failedLabel": "Could not fill",
                                     "failed": report.failed, "yours": report.yours, "close": "Hide"})
    except Exception as e:
        log.debug("banner failed: %s", type(e).__name__)


def wait_for_go(page, seconds: float) -> str:
    """go (the person pressed Fill) · cancel · gone (the page navigated, so the plan no longer applies) ·
    closed · timeout."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if page.is_closed():
                return "closed"
            v = page.evaluate("() => { const b = document.getElementById('headstart-banner');"
                              " return b ? (b.dataset.go || 'wait') : 'gone'; }")
        except Exception:
            return "closed"
        if v == "1":
            return "go"
        if v == "0":
            return "cancel"
        if v == "gone":
            return "gone"
        page.wait_for_timeout(400)
    return "timeout"


def apply_url(job: dict) -> str:
    url = job.get("apply_url") or job.get("url") or ""
    if "jobs.lever.co" in url and not url.rstrip("/").endswith("/apply"):
        url = url.rstrip("/") + "/apply"
    if "jobs.ashbyhq.com" in url and not url.rstrip("/").endswith("/application"):
        url = url.rstrip("/") + "/application"
    return url


def policy_for(destination: str, files: bool, answers: bool) -> dict:
    """The owner's choices from the apply kit, narrowed: answers are typed only on a supported system's form."""
    return {"scope": "answers" if answers and site_of(destination) else "contact", "files": bool(files)}


def prefill_job(job_id: int, cfg: Config, *, files: bool = False, answers: bool = False,
                revision: str | None = None, run_id: int | None = None) -> Report | None:
    """Open the application in a visible browser, show the plan, fill on the person's word, leave it open.

    The session's outcome, plan and counts go to prefill_runs (runs.py) without any typed value. A page that
    looks like a confirmation is recorded as a suggestion only: the person confirms submission in Headstart."""
    from playwright.sync_api import sync_playwright

    from .. import approval
    from ..render import ensure_rendered
    from . import runs

    def stop(outcome: str, detail: str, report: Report | None = None, plan: Plan | None = None) -> None:
        if run_id:
            runs.finish(run_id, outcome, detail, plan=plan.record() if plan else None,
                        counts=report.counts() if report else None)

    # The last check before a browser opens, whoever called: the latest version must pass the fact check as it
    # reads right now, and the candidate's approval must be for exactly that revision (approval.authorize).
    auth = approval.authorize(job_id, cfg)
    job, packet = auth["job"], auth["packet"]
    if not job or not packet:
        stop("blocked", "there is no packet to fill from")
        return None
    if not auth["ok"]:
        db.event(job_id, "prefill_refused", "; ".join(auth["reasons"])[:300])
        stop("blocked", "; ".join(auth["reasons"]))
        return None
    approved_revision = auth["snapshot"]["revision"]
    if revision and revision != approved_revision:
        why = "the approved version changed after the apply kit was opened; open it again"
        db.event(job_id, "prefill_refused", why)
        stop("blocked", why)
        return None
    rendered = ensure_rendered(packet["id"], cfg)
    url = auth["snapshot"]["destination"]
    if not url:
        db.event(job_id, "prefill_error", "this job has no application link")
        stop("blocked", "this job has no application link")
        return None
    policy = policy_for(url, files, answers)

    with sync_playwright() as pw:
        kwargs = {"headless": False, "no_viewport": True}
        if cfg["apply"].get("browser_channel"):
            kwargs["channel"] = cfg["apply"]["browser_channel"]
        try:
            ctx = pw.chromium.launch_persistent_context(str(cfg.data_dir / "browser_profile"), **kwargs)
        except Exception as e:
            log.warning("prefill browser did not start: %s", type(e).__name__)
            db.event(job_id, "prefill_error", "the browser for prefill did not start")
            stop("blocked", "the browser for prefill did not start on this computer (run: headstart doctor). "
                            "The files and answers in the apply kit still work")
            return None
        report: Report | None = None
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            wait = cfg["apply"].get("keep_open_minutes", 45) * 60
            for _attempt in range(6):            # a new plan each time the person moves to another page
                _settle(page)
                # Ask again right before reading the form: an edit, a new version or a settings change made while
                # the browser was opening must not be typed under an approval of something else.
                auth = approval.authorize(job_id, cfg)
                if not auth["ok"] or auth["snapshot"]["revision"] != approved_revision:
                    return _refuse(page, job_id, auth, stop)
                data = auth["data"]
                data["resume_file"], data["cover_file"] = _pick_files(rendered, cfg)
                plan = plan_page(page, data, policy, intended=url)
                if run_id:
                    runs.update(run_id, outcome="waiting", host=plan.host, plan=plan.record())
                if plan.blocked:
                    report = execute(page, plan)
                    show_banner(page, report)
                    db.event(job_id, "prefill_blocked", plan.blocked[:300])
                    stop("blocked", plan.blocked, report, plan)
                    return report
                if not show_plan(page, plan):
                    report = Report(yours=plan.yours, detail="Headstart could not show its plan on this page")
                    stop("nothing_filled", report.detail, report, plan)
                    return report
                answer = wait_for_go(page, wait)
                if answer == "gone":
                    continue
                if answer != "go" or plan.absent or not plan.writes():
                    detail = plan.absent or ({"cancel": "you cancelled before anything was typed",
                                              "closed": "the browser closed before anything was typed",
                                              "timeout": "nobody pressed Fill, so nothing was typed"}.get(answer)
                                             or "every field on the form is yours to answer")
                    report = Report(yours=plan.yours, absent=plan.absent, detail=detail)
                    db.event(job_id, "prefill_nothing", detail[:300])
                    stop("nothing_filled", detail, report, plan)
                    return report
                auth = approval.authorize(job_id, cfg)
                if not auth["ok"] or auth["snapshot"]["revision"] != approved_revision:
                    return _refuse(page, job_id, auth, stop)
                if page.url != plan.url:
                    continue                        # the page changed under the plan: plan it again
                report = execute(page, plan)
                show_banner(page, report)
                break
            else:
                report = Report(detail="the page kept changing, so nothing was typed")
                stop("nothing_filled", report.detail, report)
                return report

            if report.filled and job["status"] == "approved":
                db.set_status(job_id, "filled", filled_at=now_iso())
            db.event(job_id, "prefilled", report.summary())
            log.info("prefill job %s: %s", job_id, report.counts())
            stop(report.outcome, report.detail, report, plan)

            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                try:
                    if page.is_closed() or not ctx.pages:
                        break
                    body = page.evaluate("() => (document.body.innerText || '').slice(0, 3000)")
                    if CONFIRMED.search(body) or re.search(r"/(confirmation|thanks|thank-you|submitted)\b", page.url):
                        # A page that reads like a confirmation is a suggestion, never a record of submission.
                        if run_id:
                            runs.suggest(run_id)
                        db.event(job_id, "confirmation_suggested",
                                 "the site appears to show a confirmation; confirm in Headstart if you submitted")
                        page.wait_for_timeout(max(0, min(15000, int((deadline - time.monotonic()) * 1000))))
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


def _settle(page) -> None:
    try:        # forms often render after the page itself; give them a moment to settle
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(1500)


def _refuse(page, job_id: int, auth: dict, stop) -> Report:
    why = auth["reasons"] or ["the packet changed while the browser was opening"]
    report = Report()
    report.blocked = "Headstart stopped before typing: " + "; ".join(why)
    report.add_yours(report.blocked)
    show_banner(page, report)
    db.event(job_id, "prefill_refused", "; ".join(why)[:300])
    stop("blocked", report.blocked, report)
    return report
