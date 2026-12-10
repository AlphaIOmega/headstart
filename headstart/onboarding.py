"""Setup: everything the browser wizard does that is not a web page.

  reading     uploads become text (PDF, Word, plain text); a LinkedIn data export (.zip) is read
              table by table with no AI at all. A LinkedIn address is only ever stored and linked:
              Headstart never requests a linkedin.com page (their terms forbid it and they block it).
  the bank    the connected AI merges the documents into a draft career bank; tidy() gives every line
              a stable id and a clean date. The draft is held in the database until the person has
              corrected it; only "save" writes config/profile.yaml.
  the target  the AI proposes titles, sectors and "never claim" lines; the person edits them.
  settings    save_settings() is the one writer of config/config.yaml here: it merges changes into
              the file, keeps it private (0600) and updates the running process.
  the trial   one sample posting through score → draft → fact-check on the person's own model.

Nothing here decides anything about a role. Each step can be run again later from Settings.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import re
import secrets
import time
import zipfile
from difflib import SequenceMatcher
from pathlib import Path

import yaml

from . import bank, db, persona
from .config import (Config, ConfigGuard, _merge, load_answers, load_profile, load_yaml, save_profile, save_yaml)
from .util import clip, iso_in, now_iso, slugify

log = logging.getLogger(__name__)

STEPS = [("you", "You"), ("ai", "AI connection"), ("history", "Your history"), ("review", "Check the facts"),
         ("target", "What you want"), ("answers", "Form answers"), ("companies", "Companies"),
         ("phone", "Your phone"), ("extras", "Extras"), ("finish", "Try it")]
STEP_KEYS = [k for k, _ in STEPS]
MAX_UPLOAD = 15 * 1024 * 1024
MAX_ARCHIVE = 200 * 1024 * 1024           # a LinkedIn export
MAX_ENTRIES = 5000                        # entries in any .zip or .docx that is opened
MAX_UNPACKED = 100 * 1024 * 1024          # what a .docx may expand to
MAX_PAGES = 300
MAX_PER_KIND = {"resume": 5, "letter": 5}   # resumes (or CVs) and cover letters kept for drafting the bank
KIND_WORDS = {"resume": ("resume or CV", "resumes or CVs"), "letter": ("cover letter", "cover letters")}
TRIAL_URL = "https://example.com/headstart-trial"

ANSWER_FIELDS = [
    ("work_authorization", "Are you authorized to work in the United States?",
     "A legal statement, so only you can write it, in your own words."),
    ("sponsorship_required", "Will you now or in the future need visa sponsorship?", "Also a legal statement: yours to write."),
    ("salary_expectations", "Salary expectations", "What you want typed when a form asks. Example: \"$85,000–$100,000\""),
    ("earliest_start_date", "Earliest start date", "Example: \"Two weeks after an offer\""),
    ("willing_to_relocate", "Willing to relocate?", "Example: \"Yes, to the Denver area\""),
    ("willing_to_travel", "Willing to travel?", "Example: \"Yes, up to 25%\""),
    ("how_did_you_hear", "How did you hear about us?", "Example: \"Your careers site\""),
    ("linkedin_profile", "LinkedIn profile address", "Filled from the first step; change it here if a form should get a different one."),
]
ANSWERS_HEADER = """\
# Standard application answers, used verbatim on forms.
# Blank answers are never filled in: the form filler leaves those fields for you.
# Work authorization and sponsorship are legal statements, so only you should write them.
# Demographic / EEO questions are never answered by Headstart."""


# ---------------------------------------------------------------------------
# Where setup stands
# ---------------------------------------------------------------------------

def state() -> dict:
    return db.kv_get("setup") or {}


def _save_state(**changes) -> dict:
    st = {**state(), **changes}
    db.kv_set("setup", st)
    return st


def mark(step: str) -> None:
    st = state()
    _save_state(steps={**(st.get("steps") or {}), step: now_iso()})


def begin() -> None:
    """Called when the wizard is first opened on an install that is not set up."""
    if not state():
        _save_state(started_at=now_iso(), done=False)


def looks_configured(cfg: Config) -> bool:
    """A career bank that can be drafted from, something to search for, and an AI connected."""
    from .llm import provider
    return (not bank.problems(load_profile(cfg)) and bool(cfg["search"]["titles"].get("core"))
            and provider(cfg) != "none")


def is_done(cfg: Config) -> bool:
    st = state()
    if st:                             # the wizard has been opened: only its last step finishes it
        return bool(st.get("done"))
    if looks_configured(cfg):          # an install from before Setup existed: nothing to walk through
        _save_state(done=True, finished_at=now_iso(), note="configured before Setup existed")
        return True
    return False


def finish() -> None:
    _save_state(done=True, finished_at=now_iso())


def progress(cfg: Config) -> list[dict]:
    """Each step with whether it has what it needs, for the rail down the side of the wizard."""
    from .llm import provider
    profile, st = load_profile(cfg), state()
    ident = profile.get("identity") or {}
    have = {
        "you": bool(ident.get("name") or typed_identity(cfg).get("name")),
        "ai": provider(cfg) != "none",
        "history": bool(profile.get("experiences")) or bool(draft()),
        "review": not bank.problems(profile),
        "target": bool(cfg["search"]["titles"].get("core")),
        "answers": "answers" in (st.get("steps") or {}),
        "companies": bool(load_yaml(cfg.path("companies"), {}) and (load_yaml(cfg.path("companies"), {}) or {}).get("companies")),
        "phone": "phone" in (st.get("steps") or {}),
        "extras": "extras" in (st.get("steps") or {}),
        "finish": bool(st.get("done")),
    }
    if st.get("done"):                 # finished (or set up before the wizard existed): the optional steps count
        for k in ("answers", "phone", "extras", "companies"):
            have[k] = True
    return [{"key": k, "label": label, "done": have[k]} for k, label in STEPS]


def next_step(cfg: Config) -> str:
    return next((p["key"] for p in progress(cfg) if not p["done"]), "finish")


# ---- a one-time sign-in link for the first visit ----------------------------------------------

def new_entry_key(minutes: int = 60) -> str:
    """A single-use key the installer prints as a link, so the first visit needs no password typing.
    Honoured only for requests from this computer itself (see web/setup.py)."""
    key = secrets.token_urlsafe(24)
    db.kv_set("setup_key", {"hash": _hash(key), "expires": iso_in(minutes=minutes)})
    return key


def use_entry_key(key: str) -> bool:
    rec = db.kv_get("setup_key") or {}
    ok = bool(key) and rec.get("hash") == _hash(key) and rec.get("expires", "") > now_iso()
    if ok:
        db.kv_del("setup_key")
    return ok


def _hash(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

CONFIG_HEADER = ("# Headstart settings. Anything not listed here uses the defaults in headstart/config.py.\n"
                 "# Setup (the browser wizard) writes this file; you can also edit it by hand.\n"
                 "# This file holds secrets (your AI key, dashboard password) and is ignored by git.")


def _lock_down(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save_settings(cfg: Config, changes: dict) -> None:
    """Merge `changes` into config/config.yaml and into the running settings. Lists and scalars are
    replaced, dicts are merged; a value of None removes nothing (use "" or [] to blank a setting)."""
    from .secretbox import keep_unreadable, seal, unseal
    path = cfg.config_file
    stored = load_yaml(path, {}) or {}
    current = unseal(stored)
    merged = _merge(current, changes)
    to_write = keep_unreadable(seal(merged, previous=stored), stored, changes)
    head = CONFIG_HEADER
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
        top = []
        for line in lines:
            if not line.startswith("#"):
                break
            top.append(line)
        head = "\n".join(top) or CONFIG_HEADER
    save_yaml(path, to_write, header=head)           # secrets encrypted (secretbox.py)
    _lock_down(path)
    live = _merge(dict(cfg), changes)
    for k, v in live.items():
        cfg[k] = v


def ensure_basics(cfg: Config) -> list[str]:
    """What `headstart init` does, callable from the wizard: a settings file with a private push topic
    and a dashboard password. Returns what was created."""
    made = []
    d, n = cfg["dashboard"], cfg["notify"]["ntfy"]
    changes: dict = {}
    if not n.get("topic"):
        changes.setdefault("notify", {})["ntfy"] = {"topic": "headstart-" + secrets.token_hex(12)}
        made.append("push topic")
    if not d.get("password"):
        changes.setdefault("dashboard", {})["password"] = secrets.token_urlsafe(12)
        made.append("dashboard password")
    from .security import remote_mode
    if remote_mode(d) == "lan" and "localhost" in str(d.get("public_url") or "localhost"):
        # links in pushes only lead somewhere when the dashboard is reachable; local-only keeps localhost
        from .cli import _lan_ip
        changes.setdefault("dashboard", {})["public_url"] = f"http://{_lan_ip()}:{d.get('port', 8765)}"
    if changes or not cfg.config_file.exists():
        save_settings(cfg, changes)
    return made


def mask(secret: str) -> str:
    s = str(secret or "")
    return "" if not s else ("•" * 8 + s[-4:] if len(s) > 8 else "•" * len(s))


# ---------------------------------------------------------------------------
# Reading what people upload
# ---------------------------------------------------------------------------

class Unreadable(ValueError):
    """An upload Headstart could not get text out of. The message is for the person."""


def linkedin_url(raw: str) -> str:
    """A LinkedIn profile address in its plain form, or "" when it is not one. Never fetched."""
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.search(r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/(in|pub)/([^/?#\s]+)", s, re.I)
    if not m:
        if re.fullmatch(r"[A-Za-z0-9\-_%]{3,100}", s):       # just the handle
            return f"https://www.linkedin.com/in/{s}"
        return ""
    return f"https://www.linkedin.com/in/{m.group(2)}"


def _check_zip(name: str, data: bytes, unpacked: int) -> None:
    """Refuse a .zip or .docx that would expand past `unpacked` bytes or holds too many entries (a zip bomb),
    before anything is decompressed."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
    except zipfile.BadZipFile:
        raise Unreadable(f"{name} is damaged or is not the kind of file its name says. Save it again, or as a PDF.") \
            from None
    if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > unpacked:
        raise Unreadable(f"{name} expands to far more than a document would, so it was not opened.")


def read_file(name: str, data: bytes) -> str:
    """Text from an uploaded resume, cover letter or saved LinkedIn profile."""
    if len(data) > MAX_UPLOAD:
        raise Unreadable(f"{name} is larger than 15 MB")
    ext = Path(name or "").suffix.lower()
    try:
        if ext == ".pdf" or data[:5] == b"%PDF-":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            if len(reader.pages) > MAX_PAGES:
                raise Unreadable(f"{name} has more than {MAX_PAGES} pages, which is not a resume. Upload the resume "
                                 "on its own.")
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            if len(text.strip()) < 40:
                raise Unreadable(f"{name} has no text Headstart can read (it may be a scan). "
                                 "Open it and copy the text into the paste box instead.")
        elif ext == ".docx" or data[:2] == b"PK":
            from docx import Document
            _check_zip(name, data, MAX_UNPACKED)
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(dict.fromkeys(cells)))
            text = "\n".join(parts)
        elif ext in (".txt", ".md", ".text", ".rtf", ""):
            text = data.decode("utf-8", errors="replace")
            if ext == ".rtf":
                text = re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", text)
        elif ext == ".doc":
            raise Unreadable(f"{name} is an old Word format. Save it as .docx or PDF and upload that.")
        else:
            raise Unreadable(f"{name}: upload a PDF, a Word .docx or a text file")
    except Unreadable:
        raise
    except Exception as e:
        raise Unreadable(f"{name} could not be read ({type(e).__name__}). Try saving it as a PDF.")
    text = re.sub(r"[ \t]+\n", "\n", text.replace("\x00", "")).strip()
    if not text:
        raise Unreadable(f"{name} is empty")
    return text


def _month(raw: str) -> str | None:
    """LinkedIn's "Jan 2023", "2023", "1/2023", "2023-01" → "2023-01" / "2023"."""
    s = (raw or "").strip()
    if not s:
        return None
    m = re.match(r"^([A-Za-z]{3,9})\.? (\d{4})$", s)
    if m:
        names = [x.lower() for x in bank.MONTHS]
        mon = m.group(1)[:3].lower()
        if mon in names:
            return f"{m.group(2)}-{names.index(mon) + 1:02d}"
    m = re.match(r"^(\d{1,2})[/-](\d{4})$", s)
    if m:
        return f"{m.group(2)}-{int(m.group(1)):02d}"
    m = re.match(r"^(\d{4})-(\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{4})$", s)
    return m.group(1) if m else s


def _rows(z: zipfile.ZipFile, wanted: str) -> list[dict]:
    """Rows of one table from a LinkedIn export, keyed by lower-case column name. Some tables start
    with a few lines of notes before the header row; those are skipped."""
    name = next((n for n in z.namelist() if Path(n).name.lower() == wanted.lower()), None)
    if not name:
        return []
    try:
        if z.getinfo(name).file_size > MAX_UPLOAD:
            return []
        text = z.read(name).decode("utf-8-sig", errors="replace")
    except Exception:
        return []
    lines = text.splitlines()
    start = 0
    for i, line in enumerate(lines[:12]):
        if line.count(",") >= 1 and not line.lower().startswith("notes"):
            start = i
            break
    out = []
    for row in csv.DictReader(io.StringIO("\n".join(lines[start:]))):
        clean = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if any(clean.values()):
            out.append(clean)
    return out


def _pick(row: dict, *names: str) -> str:
    for n in names:
        if row.get(n):
            return row[n]
    return ""


def read_linkedin_export(data: bytes) -> dict:
    """LinkedIn's own "Get a copy of your data" archive → {"identity", "summary", "headline",
    "positions", "education", "skills", "extras"}. No AI: the tables are read as they are."""
    if len(data) > MAX_ARCHIVE:
        raise Unreadable("That archive is larger than 200 MB. Ask LinkedIn for the smaller export "
                         "(pick only Profile, Positions, Education and Skills).")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        if len(z.infolist()) > MAX_ENTRIES:
            raise Unreadable("That archive holds far more files than a LinkedIn export, so it was not read.")
    except zipfile.BadZipFile:
        raise Unreadable("That is not a .zip archive. LinkedIn emails a link to a file named like "
                         "Basic_LinkedInDataExport_….zip; upload that file as it is.")
    names = {Path(n).name.lower() for n in z.namelist()}
    if not names & {"profile.csv", "positions.csv"}:
        raise Unreadable("That archive has no Profile.csv or Positions.csv, so it does not look like a "
                         "LinkedIn data export.")
    prof = (_rows(z, "Profile.csv") or [{}])[0]
    emails = _rows(z, "Email Addresses.csv")
    email = next((_pick(e, "email address") for e in emails if _pick(e, "primary").lower() == "yes"), "") \
        or (_pick(emails[0], "email address") if emails else "")
    phones = _rows(z, "PhoneNumbers.csv")
    identity = {
        "name": " ".join(x for x in (_pick(prof, "first name"), _pick(prof, "last name")) if x),
        "email": email, "phone": _pick(phones[0], "number") if phones else "",
        "location": _pick(prof, "geo location", "address"),
        "website": re.sub(r"^\[?(?:\w+:)?", "", _pick(prof, "websites").split(",")[0]).strip("[] ") if _pick(prof, "websites") else "",
    }
    positions = []
    for r in _rows(z, "Positions.csv"):
        positions.append({"employer": _pick(r, "company name"), "title": _pick(r, "title"),
                          "location": _pick(r, "location"), "start": _month(_pick(r, "started on")),
                          "end": _month(_pick(r, "finished on")), "description": _pick(r, "description")})
    education = []
    for r in _rows(z, "Education.csv"):
        education.append({"institution": _pick(r, "school name"), "degree": _pick(r, "degree name"),
                          "field": "", "date": _pick(r, "end date"),
                          "detail": "; ".join(x for x in (_pick(r, "notes"), _pick(r, "activities")) if x)})
    skills = [_pick(r, "name") for r in _rows(z, "Skills.csv") if _pick(r, "name")]
    extras = []
    for r in _rows(z, "Certifications.csv"):
        if _pick(r, "name"):
            extras.append({"kind": "certification", "text": ", ".join(x for x in (
                _pick(r, "name"), _pick(r, "authority"), _pick(r, "started on")) if x)})
    for r in _rows(z, "Projects.csv"):
        if _pick(r, "title"):
            extras.append({"kind": "project", "text": _pick(r, "title") + (": " + _pick(r, "description") if _pick(r, "description") else "")})
    for r in _rows(z, "Languages.csv"):
        if _pick(r, "name"):
            extras.append({"kind": "language", "text": _pick(r, "name") + (f" ({_pick(r, 'proficiency')})" if _pick(r, "proficiency") else "")})
    for r in _rows(z, "Honors.csv"):
        if _pick(r, "title"):
            extras.append({"kind": "award", "text": ", ".join(x for x in (_pick(r, "title"), _pick(r, "issued on")) if x)})
    for r in _rows(z, "Volunteering.csv"):
        if _pick(r, "company name", "organization"):
            extras.append({"kind": "volunteering", "text": ", ".join(x for x in (
                _pick(r, "role"), _pick(r, "company name", "organization"), _pick(r, "started on"), _pick(r, "description")) if x)})
    return {"identity": identity, "headline": _pick(prof, "headline"), "summary": _pick(prof, "summary"),
            "positions": positions, "education": education, "skills": skills, "extras": extras}


def linkedin_text(li: dict) -> str:
    """A LinkedIn export as plain text, for the AI to merge with resumes."""
    out = []
    ident = li.get("identity") or {}
    out.append(f"Name: {ident.get('name', '')}\nLocation: {ident.get('location', '')}")
    if li.get("headline"):
        out.append(f"Headline: {li['headline']}")
    if li.get("summary"):
        out.append(f"About:\n{li['summary']}")
    for p in li.get("positions") or []:
        out.append(f"Position: {p['title']} at {p['employer']} ({p.get('start') or '?'} to {p.get('end') or 'present'})"
                   + (f", {p['location']}" if p.get("location") else "")
                   + (f"\n{p['description']}" if p.get("description") else ""))
    for e in li.get("education") or []:
        out.append("Education: " + ", ".join(x for x in (e.get("degree"), e.get("institution"), e.get("date"), e.get("detail")) if x))
    if li.get("skills"):
        out.append("Skills: " + ", ".join(li["skills"]))
    for x in li.get("extras") or []:
        out.append(f"{x['kind'].capitalize()}: {x['text']}")
    return "\n\n".join(out)


def _sentences(text: str) -> list[str]:
    parts = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"^[\s•\-–*·▪■]+", "", line).strip()
        if not line:
            continue
        if len(line) > 260:
            parts += [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", line) if s.strip()]
        else:
            parts.append(line)
    return [p for p in parts if len(p) > 12]


def bank_from_linkedin(li: dict, categories: list[str] | None = None) -> dict:
    """A draft bank straight from a LinkedIn export, with no AI. Rough (LinkedIn descriptions are often
    thin) but entirely the person's own words, and enough to start correcting."""
    cat = (categories or ["skills"])[0]
    raw = {
        "identity": dict(li.get("identity") or {}),
        "positioning": [{"text": li["headline"]}] if li.get("headline") else [],
        "experiences": [{"employer": p["employer"], "title": p["title"], "location": p.get("location") or "",
                         "start": p.get("start"), "end": p.get("end"),
                         "bullets": _sentences(p.get("description") or "")} for p in li.get("positions") or []],
        "education": [dict(e) for e in li.get("education") or []],
        "skills": [{"name": s, "category": cat} for s in li.get("skills") or []],
        "extras": [dict(x) for x in li.get("extras") or []],
        "open_questions": [],
    }
    return tidy(raw)


# ---------------------------------------------------------------------------
# The career bank
# ---------------------------------------------------------------------------

def _id(base: str, used: set[str], fallback: str) -> str:
    stem = (slugify(base)[:32].strip("-") or fallback)
    if stem[0].isdigit():
        stem = f"{fallback}-{stem}"
    out, n = stem, 2
    while out in used:
        out, n = f"{stem}-{n}", n + 1
    used.add(out)
    return out


def _date(value) -> str | None:
    if value in (None, "", "null", "present", "Present", "current", "Current", "now"):
        return None
    return _month(str(value))


def _text(v) -> str:
    return " ".join(str(v or "").split())


def tidy(raw: dict, keep: dict | None = None) -> dict:
    """A model's (or an importer's, or the review form's) bank → the shape the rest of Headstart reads:
    every citable line has a unique, stable id; dates are YYYY-MM; empty lines are dropped. Ids already
    on an entry are kept (packets cite them); new entries get one made from their words.
    `keep` carries over the parts the review form does not edit (confirmed facts, never-phrases)."""
    raw = raw or {}
    used: set[str] = set()
    for kind in ("positioning", "experiences", "education", "skills", "extras", "confirmed_facts"):
        for item in raw.get(kind) or []:
            if isinstance(item, dict):
                for i in [item.get("id")] + [b.get("id") for b in item.get("bullets") or [] if isinstance(b, dict)]:
                    if i:
                        used.add(str(i))
    claimed: set[str] = set()

    def keep_or_make(item, base: str, fallback: str) -> str:
        own = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
        if own and own not in claimed:
            claimed.add(own)
            return own
        new = _id(base, used | claimed, fallback)
        claimed.add(new)
        return new

    ident = {k: _text((raw.get("identity") or {}).get(k)) for k in ("name", "email", "phone", "location", "linkedin", "github", "website")}
    if ident["linkedin"]:
        ident["linkedin"] = linkedin_url(ident["linkedin"]).replace("https://www.", "") or ident["linkedin"]
    out: dict = {"identity": ident, "positioning": [], "experiences": [], "education": [], "skills": [], "extras": []}
    for p in raw.get("positioning") or []:
        text = _text(p.get("text") if isinstance(p, dict) else p)
        if text:
            out["positioning"].append({"id": keep_or_make(p, "pos-" + " ".join(text.split()[:4]), "pos"), "text": text})
    for e in raw.get("experiences") or []:
        if not isinstance(e, dict) or not (_text(e.get("employer")) or _text(e.get("title"))):
            continue
        eid = keep_or_make(e, _text(e.get("employer")).split(",")[0] or _text(e.get("title")), "job")
        entry = {"id": eid, "employer": _text(e.get("employer")), "title": _text(e.get("title")),
                 "location": _text(e.get("location")), "start": _date(e.get("start")), "end": _date(e.get("end")),
                 "bullets": []}
        for extra in ("note", "optional"):
            if e.get(extra):
                entry[extra] = e[extra]
        for b in e.get("bullets") or []:
            text = _text(b.get("text") if isinstance(b, dict) else b)
            if text:
                entry["bullets"].append({"id": keep_or_make(b, f"{eid}-" + " ".join(text.split()[:3]), f"{eid}-b"),
                                         "text": text})
        out["experiences"].append(entry)
    for ed in raw.get("education") or []:
        if not isinstance(ed, dict) or not (_text(ed.get("institution")) or _text(ed.get("degree"))):
            continue
        out["education"].append({"id": keep_or_make(ed, "edu-" + (_text(ed.get("degree")) or _text(ed.get("institution"))), "edu"),
                                 "institution": _text(ed.get("institution")), "degree": _text(ed.get("degree")),
                                 "field": _text(ed.get("field")), "date": _text(ed.get("date")),
                                 "detail": _text(ed.get("detail"))})
    seen_skill: set[str] = set()
    for s in raw.get("skills") or []:
        name = _text(s.get("name") if isinstance(s, dict) else s)
        if not name or name.lower() in seen_skill:
            continue
        seen_skill.add(name.lower())
        entry = {"id": keep_or_make(s, "sk-" + name, "sk"), "name": name,
                 "category": (_text(s.get("category")).lower() if isinstance(s, dict) else "") or "other"}
        if isinstance(s, dict) and s.get("detail"):
            entry["detail"] = _text(s["detail"])
        out["skills"].append(entry)
    for x in raw.get("extras") or []:
        text = _text(x.get("text") if isinstance(x, dict) else x)
        if text:
            kind = (_text(x.get("kind")).lower() if isinstance(x, dict) else "") or "other"
            out["extras"].append({"id": keep_or_make(x, f"x-{kind}-" + " ".join(text.split()[:3]), "x"), "kind": kind, "text": text})
    source = keep if keep is not None else raw
    out["confirmed_facts"] = [f for f in (source.get("confirmed_facts") or []) if isinstance(f, dict) and f.get("id") and f.get("text")]
    for key in ("never_claim", "never_phrases", "guard_titles", "open_questions"):
        vals = raw.get(key) if raw.get(key) is not None else (keep or {}).get(key)
        out[key] = [_text(v) for v in vals or [] if _text(v)]
    return out


def _same(a: str, b: str) -> bool:
    a, b = " ".join(a.lower().split()), " ".join(b.lower().split())
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.9


def split_questions(raw: dict) -> dict[str, list[str]]:
    """The model gives open questions as {question, choices}; the bank keeps the plain question and the
    choices are kept beside it for the review page. Changes raw in place. → {question: choices}."""
    plain, choices = [], {}
    for q in raw.get("open_questions") or []:
        text = _text(q.get("question") if isinstance(q, dict) else q)
        if not text:
            continue
        plain.append(text)
        opts = [_text(c) for c in (q.get("choices") or [] if isinstance(q, dict) else []) if _text(c)]
        if len(opts) >= 2:
            choices[text] = list(dict.fromkeys(opts))[:5]
    raw["open_questions"] = plain
    return choices


def question_choices() -> dict[str, list[str]]:
    return db.kv_get("setup:question_choices") or {}


def reattach_ids(old: dict, new: dict) -> dict:
    """After a model has rewritten a bank, give back the ids of jobs and lines it left unchanged, so
    packets that cite them keep working. Changed lines get new ids from tidy()."""
    jobs = [e for e in old.get("experiences") or [] if isinstance(e, dict)]
    taken: set[int] = set()
    for e in new.get("experiences") or []:
        for n, o in enumerate(jobs):
            if n in taken or not (_same(_text(o.get("employer")), _text(e.get("employer")))
                                  and (_same(_text(o.get("title")), _text(e.get("title"))) or o.get("start") == e.get("start"))):
                continue
            taken.add(n)
            if o.get("id"):
                e["id"] = o["id"]
            by_text = {_text(b.get("text") if isinstance(b, dict) else b): b for b in o.get("bullets") or []}
            e["bullets"] = [{"id": by_text[_text(b)]["id"], "text": _text(b)}
                            if isinstance(by_text.get(_text(b)), dict) and by_text[_text(b)].get("id") else b
                            for b in (e.get("bullets") or [])]
            break
    for kind, key in (("positioning", "text"), ("extras", "text"), ("education", "institution"), ("skills", "name")):
        ids = {_text(x.get(key)): x.get("id") for x in old.get(kind) or [] if isinstance(x, dict) and x.get("id")}
        for x in new.get(kind) or []:
            if isinstance(x, dict) and ids.get(_text(x.get(key))):
                x["id"] = ids[_text(x.get(key))]
    return new


def _for_model(profile: dict) -> dict:
    """A bank in the shape the model reads and writes (bullets as plain strings, no ids)."""
    out = {k: profile.get(k) for k in ("identity", "positioning", "education", "skills", "extras")}
    out["experiences"] = [{k: v for k, v in e.items() if k not in ("id", "bullets")}
                          | {"bullets": [_text(b.get("text") if isinstance(b, dict) else b) for b in e.get("bullets") or []]}
                          for e in profile.get("experiences") or [] if isinstance(e, dict)]
    out["positioning"] = [{"text": _text(p.get("text") if isinstance(p, dict) else p)} for p in out["positioning"] or []]
    out["extras"] = [{"kind": x.get("kind"), "text": x.get("text")} for x in out["extras"] or [] if isinstance(x, dict)]
    out["skills"] = [{"name": s.get("name"), "category": s.get("category")} for s in out["skills"] or [] if isinstance(s, dict)]
    out["education"] = [{k: v for k, v in d.items() if k != "id"} for d in out["education"] or [] if isinstance(d, dict)]
    out["open_questions"] = [{"question": q, "choices": question_choices().get(q, [])} for q in profile.get("open_questions") or []]
    return out


def settle(engine, cfg: Config, profile: dict, answers: list[dict]) -> dict:
    """Apply the person's answers to open questions. → {"bank", "changes", "choices"}. Nothing is saved
    to profile.yaml here: the result goes back into the review page, where the person checks it."""
    import json
    from .llm import EngineError, provider
    from .prompts_setup import SETTLE_SCHEMA, settle_prompt
    answers = [{"question": _text(a.get("question")), "answer": " ".join(str(a.get("answer") or "").split())[:2000]}
               for a in answers if _text(a.get("question")) and str(a.get("answer") or "").strip()]
    if not answers:
        raise ValueError("Answer at least one question first.")
    if provider(cfg) == "none":
        raise ValueError("No AI is connected, so fix the lines yourself and remove the questions you have settled.")
    asked = {a["question"] for a in answers}
    raw = engine.call("import", settle_prompt(json.dumps(_for_model(profile), ensure_ascii=False, indent=1), answers),
                      SETTLE_SCHEMA, model=cfg["ai"]["models"].get("import", "opus"))
    new = raw.get("bank") or {}
    if not new.get("experiences") and profile.get("experiences"):
        raise EngineError("the AI sent back a bank with no jobs in it, so nothing was changed")
    choices = {q: c for q, c in question_choices().items() if q not in asked}
    choices.update(split_questions(new))
    untouched = [q for q in profile.get("open_questions") or [] if q not in asked]
    new["open_questions"] = list(dict.fromkeys(untouched + [q for q in new["open_questions"] if not any(_same(q, u) for u in untouched)]))
    for key in ("confirmed_facts", "never_claim", "never_phrases", "guard_titles"):
        if profile.get(key) is not None:
            new[key] = profile[key]
    made = tidy(reattach_ids(profile, new))
    db.kv_set("setup:question_choices", choices)
    settled = (db.kv_get("setup:settled") or []) + [{**a, "at": now_iso()} for a in answers]
    db.kv_set("setup:settled", settled[-100:])
    if draft() is not None:
        set_draft(made)
    return {"bank": made, "changes": [_text(c) for c in raw.get("changes") or [] if _text(c)], "choices": choices}


def merge(old: dict, new: dict) -> tuple[dict, int]:
    """Add what `new` has that `old` lacks. Never removes or rewrites a line that is already there, so
    packets that cite the old bank keep working. → (merged bank, lines added)."""
    out = tidy(old)
    new = tidy(new)
    added = 0
    for k, v in new["identity"].items():
        if v and not out["identity"].get(k):
            out["identity"][k] = v
    for p in new["positioning"]:
        if not any(_same(p["text"], q["text"]) for q in out["positioning"]):
            out["positioning"].append({"text": p["text"]})
            added += 1
    for e in new["experiences"]:
        match = next((o for o in out["experiences"]
                      if _same(o["employer"], e["employer"]) and (_same(o["title"], e["title"]) or o.get("start") == e.get("start"))), None)
        if match is None:
            out["experiences"].append({k: v for k, v in e.items() if k != "id"} | {"bullets": [{"text": b["text"]} for b in e["bullets"]]})
            added += 1 + len(e["bullets"])
            continue
        for b in e["bullets"]:
            if not any(_same(b["text"], ob["text"]) for ob in match["bullets"]):
                match["bullets"].append({"text": b["text"]})
                added += 1
    for ed in new["education"]:
        if not any(_same(ed["institution"], o["institution"]) and _same(ed["degree"], o["degree"]) for o in out["education"]):
            out["education"].append({k: v for k, v in ed.items() if k != "id"})
            added += 1
    have = {s["name"].lower() for s in out["skills"]}
    for s in new["skills"]:
        if s["name"].lower() not in have:
            out["skills"].append({"name": s["name"], "category": s["category"]})
            added += 1
    for x in new["extras"]:
        if not any(_same(x["text"], o["text"]) for o in out["extras"]):
            out["extras"].append({"kind": x["kind"], "text": x["text"]})
            added += 1
    for key in ("never_claim", "guard_titles", "open_questions"):
        for v in new.get(key) or []:
            if not any(_same(v, o) for o in out.get(key) or []):
                out.setdefault(key, []).append(v)
    return tidy(out), added


# ---- uploads and the draft, held in the database until the person saves -------------------------

def sources() -> list[dict]:
    return db.kv_get("setup:sources") or []


class Full(ValueError):
    """The person already has as many documents of this kind as Headstart keeps."""


def room_for(kind: str, name: str = "") -> bool:
    """Whether one more document of this kind fits. A file with the same name replaces the old one, so it always fits."""
    cap = MAX_PER_KIND.get(kind)
    if not cap:
        return True
    return sum(1 for s in sources() if s["kind"] == kind and s["name"] != name) < cap


def full_message(kind: str) -> str:
    _, many = KIND_WORDS.get(kind, ("document", "documents"))
    return f"You already have {MAX_PER_KIND[kind]} {many}, the limit. Remove one to add another."


def add_source(kind: str, name: str, text: str) -> None:
    if not room_for(kind, name or "pasted text"):
        raise Full(full_message(kind))
    items = [s for s in sources() if not (s["kind"] == kind and s["name"] == name)]
    items.append({"kind": kind, "name": name or "pasted text", "text": clip(text, 60000), "chars": len(text),
                  "added": now_iso()})
    db.kv_set("setup:sources", items)


def remove_source(index: int) -> None:
    items = sources()
    if 0 <= index < len(items):
        items.pop(index)
        db.kv_set("setup:sources", items)


def clear_sources() -> None:
    db.kv_del("setup:sources")
    db.kv_del("setup:linkedin")


def linkedin_export() -> dict | None:
    return db.kv_get("setup:linkedin")


def set_linkedin_export(li: dict) -> None:
    db.kv_set("setup:linkedin", li)
    db.kv_del("setup:linkedin_requested")          # it arrived: no more reminders


def linkedin_requested() -> dict | None:
    """Set when the person asked LinkedIn for their data export and will add it later: {at}."""
    return None if linkedin_export() else db.kv_get("setup:linkedin_requested")


def set_linkedin_requested(on: bool) -> None:
    if on:
        db.kv_set("setup:linkedin_requested", {"at": now_iso()})
    else:
        db.kv_del("setup:linkedin_requested")


def draft() -> dict | None:
    return db.kv_get("setup:draft")


def set_draft(profile: dict | None) -> None:
    if profile is None:
        db.kv_del("setup:draft")
    else:
        db.kv_set("setup:draft", profile)


def proposal() -> dict:
    """The AI's suggestion for what to search for, with list-shaped answers flattened where the form
    wants a sentence (models sometimes send a JSON list inside a string)."""
    p = dict(db.kv_get("setup:proposal") or {})
    for key in ("interview_themes", "background", "summary", "role"):
        v = p.get(key)
        if isinstance(v, str) and v.strip().startswith("["):
            try:
                import json
                v = json.loads(v)
            except ValueError:
                pass
        if isinstance(v, list):
            v = ", ".join(str(x).strip() for x in v if str(x).strip())
        if v is not None:
            p[key] = " ".join(str(v).split())
    return p


def typed_identity(cfg: Config) -> dict:
    """What the person typed on the first step (it wins over anything a document says)."""
    return {**((load_profile(cfg).get("identity")) or {}), **((draft() or {}).get("identity") or {}),
            **(db.kv_get("setup:identity") or {})}


def set_identity(identity: dict) -> None:
    clean = {k: _text(identity.get(k)) for k in ("name", "email", "phone", "location", "linkedin", "github", "website")}
    if clean["linkedin"]:
        clean["linkedin"] = linkedin_url(clean["linkedin"]) or clean["linkedin"]
    db.kv_set("setup:identity", clean)


def build_draft(engine, cfg: Config) -> dict:
    """Read every uploaded document into a draft bank (and a proposal for what to search for).
    With no AI connected, a LinkedIn export alone still gives a rough draft. Nothing is written to
    config/profile.yaml here."""
    from .llm import EngineError, provider
    from .prompts_setup import BANK_SCHEMA, TARGET_SCHEMA, bank_prompt, target_prompt
    docs = [dict(s) for s in sources()]
    li = linkedin_export()
    if li:
        docs.insert(0, {"kind": "linkedin", "name": "LinkedIn data export", "text": linkedin_text(li)})
    typed = db.kv_get("setup:identity") or {}
    cats = persona.skill_categories(cfg)
    existing = load_profile(cfg)
    notes: list[str] = []
    if not docs:
        raise ValueError("Add your LinkedIn profile, a resume or some pasted text first.")
    made = None
    if provider(cfg) != "none":
        try:
            raw = engine.call("import", bank_prompt(docs, typed, cats), BANK_SCHEMA,
                              model=cfg["ai"]["models"].get("import", "opus"))
            db.kv_set("setup:question_choices", {**question_choices(), **split_questions(raw)})
            made = tidy(raw)
        except EngineError as e:
            if not li:
                raise
            notes.append(f"The AI could not read the documents ({e}), so this draft comes from your LinkedIn export only.")
    if made is None:
        if not li:
            raise ValueError("Connect an AI first (step 2), or upload your LinkedIn data export, which Headstart can read without one.")
        made = bank_from_linkedin(li, cats)
        if provider(cfg) == "none":
            notes.append("No AI is connected yet, so this draft comes from your LinkedIn export only. "
                         "Connect one and press Read again to merge in your resumes.")
    for k, v in typed.items():
        if v:
            made["identity"][k] = v
    if li:
        for k, v in (li.get("identity") or {}).items():
            if v and not made["identity"].get(k):
                made["identity"][k] = v
    added = None
    if existing.get("experiences"):
        made, added = merge(existing, made)
        notes.append(f"Merged with the career bank you already had: {added} new line(s) added, nothing removed.")
    made["open_questions"] = list(dict.fromkeys((made.get("open_questions") or [])))
    set_draft(made)
    prop: dict = {}
    if provider(cfg) != "none":
        letters = "\n\n".join(s["text"] for s in docs if s["kind"] == "letter")
        try:
            prop = engine.call("discover", target_prompt(made, (db.kv_get("setup:wants") or ""), letters), TARGET_SCHEMA,
                               model=cfg["ai"]["models"].get("discover", "sonnet"))
        except EngineError as e:
            notes.append(f"The AI could not suggest what to search for ({e}); fill that step in yourself.")
    db.kv_set("setup:proposal", prop)
    db.kv_set("setup:notes", notes)
    return {"draft": made, "proposal": prop, "notes": notes, "added": added}


def save_bank(cfg: Config, edited: dict) -> dict:
    """Write the reviewed bank to config/profile.yaml. The person has seen every line; removing a line
    is their decision, so this may shrink the bank (the previous file is kept as profile.yaml.bak)."""
    current = load_profile(cfg)
    profile = tidy(edited, keep=current)
    if not profile["guard_titles"]:
        profile.pop("guard_titles")
    target = cfg.path("profile")
    if target.exists():
        import shutil
        shutil.copy(target, target.with_suffix(".yaml.bak"))
    save_profile(cfg, profile, allow_shrink=True)
    _lock_down(target)
    set_draft(None)
    return profile


# ---------------------------------------------------------------------------
# What to search for
# ---------------------------------------------------------------------------

LEVELS = ("entry", "mid", "senior", "lead", "manager")
EXCLUDE_CHOICES = [
    ("intern", "Internships, co-ops and apprenticeships", [r"\bintern(ship)?\b", r"\bco-?op\b", r"\bapprentice"]),
    ("pools", "\"Future opportunities\" and talent-pool listings",
     [r"\bfuture\b.*\bopportunit", r"\btalent (pool|community|network)\b", r"\bgeneral (application|interest)\b"]),
    ("executive", "Director, VP, head-of and C-level roles",
     [r"\bdirector\b", r"\bvice president\b", r"\bs?vp\b", r"\bhead of\b", r"\bchief\b"]),
    ("manager", "People-manager roles (\"manager of…\", team lead)",
     [r"\b(senior|sr\.?) manager\b", r"\bteam lead\b", r"\bmanager of\b", r"\bmanager,"]),
    ("principal", "Principal and distinguished levels", [r"\b(principal|distinguished)\b"]),
    ("senior", "Senior roles", [r"\b(senior|sr\.?)\b"]),
    ("junior", "Junior, associate and entry-level roles", [r"\b(junior|jr\.?|associate|entry[- ]level)\b"]),
    ("contract", "Contract, temporary and part-time roles",
     [r"\bcontract(or)?\b", r"\btemp(orary)?\b", r"\bpart[- ]time\b", r"\bseasonal\b"]),
]


def exclude_state(cfg: Config) -> tuple[set[str], list[str], list[str]]:
    """The current exclude list as (ticked choices, plain words the person added, other patterns)."""
    pats = list(cfg["search"]["titles"].get("exclude") or [])
    ticked = {key for key, _, ps in EXCLUDE_CHOICES if all(p in pats for p in ps)}
    covered = {p for key, _, ps in EXCLUDE_CHOICES if key in ticked for p in ps}
    words, other = [], []
    for p in pats:
        if p in covered:
            continue
        m = re.fullmatch(r"\\b(.+)\\b", p)
        plain = re.sub(r"\\(.)", r"\1", m.group(1)) if m else None
        if plain is not None and re.escape(plain) == m.group(1):
            words.append(plain)
        else:
            other.append(p)
    return ticked, words, other


def build_exclude(ticked: list[str], words: list[str], other: list[str]) -> list[str]:
    out: list[str] = []
    for key, _, pats in EXCLUDE_CHOICES:
        if key in ticked:
            out += pats
    for w in words:
        w = " ".join(str(w).lower().split())
        if w:
            out.append(r"\b" + re.escape(w) + r"\b")
    for p in other:
        try:
            re.compile(p)
        except re.error:
            continue
        out.append(p)
    return list(dict.fromkeys(out))


def _list(v) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[\n,;]+", v)
    return list(dict.fromkeys(" ".join(str(x).split()) for x in v or [] if str(x).strip()))


def _money(v) -> int | None:
    s = str(v or "").lower().replace(",", "").replace("$", "").strip()
    if not s:
        return None
    try:
        n = float(s[:-1]) * 1000 if s.endswith("k") else float(s)
    except ValueError:
        raise ValueError(f"\"{v}\" is not an amount of money")
    if not 10000 <= n <= 2000000:
        raise ValueError(f"\"{v}\" does not look like a yearly salary")
    return int(n)


def parse_areas(text: str) -> list[dict]:
    """One area per line: "Denver area: denver, boulder, aurora, colorado". A line with no colon is an
    area matched by its own name. Towns are separated by commas, or by semicolons when a town carries
    its state ("Springfield area: springfield, il; chatham; rochester, il")."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        name, _, rest = line.partition(":")
        parts = rest.split(";") if ";" in rest else rest.split(",")
        match = list(dict.fromkeys(" ".join(m.lower().split()) for m in parts if m.strip())) or [name.strip().lower()]
        out.append({"name": name.strip(), "match": match})
    return out


def areas_text(areas: list[dict]) -> str:
    lines = []
    for a in areas or []:
        match = [str(m) for m in a.get("match") or []]
        lines.append(f"{a['name']}: " + ("; " if any("," in m for m in match) else ", ").join(match))
    return "\n".join(lines)


def expand_areas(places: list[str], engine, cfg: Config) -> list[dict]:
    """Ask the AI for the towns around each place, so a posting in a suburb still matches."""
    from .prompts_setup import AREA_SCHEMA, area_prompt
    out = engine.call("discover", area_prompt(places), AREA_SCHEMA, model=cfg["ai"]["models"].get("discover", "sonnet"))
    areas = []
    for a in out.get("areas") or []:
        match = [m.lower() for m in _list(a.get("match"))][:25]
        if a.get("name") and match:
            areas.append({"name": " ".join(str(a["name"]).split()), "match": match})
    return areas


def save_target(cfg: Config, form: dict) -> dict:
    """Validate the "what you want" form and write it to config.yaml (and guard titles / never-claim
    lines to the career bank). Raises ValueError with a message for the person."""
    core = [t.lower() for t in _list(form.get("core"))]
    if not core:
        raise ValueError("Add at least one job title to look for.")
    adjacent = [t.lower() for t in _list(form.get("adjacent")) if t.lower() not in core]
    areas = parse_areas(form.get("areas") or "")
    remote = bool(form.get("remote"))
    if not remote and not areas:
        raise ValueError("Tick remote, or add at least one area you would work in.")
    floor, target = _money(form.get("floor")), _money(form.get("pay_target"))
    low, high = _money(form.get("ask_low")), _money(form.get("ask_high"))
    if floor and target and target < floor:
        raise ValueError("The pay you want is below the least you would accept.")
    if low and high and high < low:
        raise ValueError("The top of the range you state is below the bottom.")
    levels = [x for x in _list(form.get("levels")) if x in LEVELS]
    exclude = build_exclude(_list(form.get("exclude_ticked")), _list(form.get("exclude_words")),
                            [p for p in (form.get("exclude_other") or "").splitlines() if p.strip()])
    changes = {
        "target": {"role": _text(form.get("role")), "summary": _text(form.get("summary")).rstrip("."),
                   "no_management": bool(form.get("no_management")), "levels": levels,
                   "background": _text(form.get("background")).rstrip("."),
                   "sectors": _list(form.get("sectors")),
                   "interview_themes": _text(form.get("interview_themes")).rstrip(".")},
        "search": {"titles": {"core": core, "adjacent": adjacent, "exclude": exclude},
                   "remote_us": remote, "areas": areas,
                   "salary": {"floor": floor, "target": target, "ask_low": low, "ask_high": high}},
    }
    save_settings(cfg, changes)
    profile = load_profile(cfg)
    if profile:
        held = " | ".join((e.get("title") or "").lower() for e in profile.get("experiences") or [])
        guard = [t for t in _list(form.get("guard_titles")) if t.lower() not in held]
        never = _list(form.get("never_claim").splitlines() if isinstance(form.get("never_claim"), str) else form.get("never_claim"))
        profile["guard_titles"], profile["never_claim"] = guard, never
        if not guard:
            profile.pop("guard_titles")
        save_profile(cfg, profile, allow_shrink=False)
    return changes


# ---------------------------------------------------------------------------
# Standard answers and writing guidance
# ---------------------------------------------------------------------------

def save_answers(cfg: Config, form: dict) -> dict:
    current = load_answers(cfg)
    out = {k: _text(form.get(k)) for k, _, _ in ANSWER_FIELDS}
    for k, v in current.items():               # keep any answer the form does not know about
        out.setdefault(k, v)
    save_yaml(cfg.path("answers"), out, header=ANSWERS_HEADER)
    _lock_down(cfg.path("answers"))
    return out


GUIDANCE_MARK = "<!-- written by Setup; edit freely, and delete this line to stop Setup rewriting the sections above the notes -->"


def write_guidance(cfg: Config, voice: list[str] | None = None) -> bool:
    """A first guidance.md from the target settings. Only written when there is no guidance file, or
    the one there still carries Setup's marker (a file the person has made their own is left alone)."""
    path = cfg.path("guidance")
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if old.strip() and GUIDANCE_MARK not in old:
        return False
    notes = ""
    if "## Notes saved from reviews" in old:
        notes = old[old.index("## Notes saved from reviews"):]
    t = cfg.get("target") or {}
    who = persona.about(cfg, "The candidate") or "Read the career bank's POSITIONING section for who this is."
    good = []
    if persona.sectors(cfg):
        good.append("- Sector, in order of preference: " + "; ".join(persona.sectors(cfg)) + ".")
    if t.get("levels"):
        good.append("- Level: " + ", ".join(t["levels"]) + ". Say so plainly when a posting asks for more years than the career bank shows.")
    if t.get("no_management"):
        good.append("- Individual-contributor roles only; a role that manages people is a poor fit.")
    good.append("- A hard requirement the career bank cannot support is a gap, not a rounding error. Say so.")
    write = ["- Emphasis follows the posting's priorities, not a default list of strengths.",
             "- Knowledge-forward. Show how the work is done and let that do the selling.",
             "- The cover letter opens on the problem the role exists to solve, then the proof, then (only if "
             "there is one) the gap, addressed once and plainly.",
             "- Resume bullets: strong verb, object, outcome. One page."]
    write += [f"- In their own voice: {v.rstrip('.')}." for v in (voice or []) if str(v).strip()]
    text = f"""# Guidance for scoring and drafting

This file is given to the model with every score and every draft. Edit it freely.
Notes you tick "apply to every future draft" on the dashboard are added at the bottom.
{GUIDANCE_MARK}

## Who this is for

{who}
Never dress the career bank up as experience it does not show.

## What a good role looks like (for scoring)

{chr(10).join(good)}

## How to write

{chr(10).join(write)}

{notes or "## Notes saved from reviews"}
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# The trial run
# ---------------------------------------------------------------------------

def trial_posting(cfg: Config, profile: dict) -> tuple[str, str]:
    """A made-up posting for the person's own target role, built from their own skills plus one
    requirement nobody has, so the trial shows both a match and an honestly reported gap."""
    title = persona.role(cfg) or (cfg["search"]["titles"].get("core") or ["the role"])[0].title()
    skills = [s["name"] for s in profile.get("skills") or []][:6]
    body = (f"Example Co is hiring a {title}. This is a made-up posting that Headstart wrote to try out your AI "
            f"connection; it is not a real job.\n\nWhat you will do\n- Do the day-to-day work of a {title} for our customers and colleagues.\n"
            "- Work with people across the company and explain what you are doing in plain terms.\n"
            "- Keep careful records and spot problems early.\n\nWhat we are looking for\n"
            + "".join(f"- Working experience with {s}.\n" for s in skills)
            + "- At least two years in a similar role.\n- Required: a current Certified Zeppelin Pilot licence.\n\n"
              "Location: Remote, United States. Pay: not stated.")
    return title, body


def clear_trial() -> None:
    old = db.job_by_uid("manual:" + TRIAL_URL)
    if old:
        for table, col in (("packets", "job_id"), ("events", "job_id"), ("tasks", "job_id"), ("jobs", "id")):
            db.x(f"DELETE FROM {table} WHERE {col}=?", (old["id"],))


def run_trial(engine, cfg: Config, progress=None) -> dict:
    """Score, draft and fact-check one sample posting with the connected AI, and say plainly what
    worked. → {"steps": [{name, ok, detail, seconds}], "ok", "job_id", "cost", "tokens", "gap_seen"}."""
    from . import pipeline, scoring, tailor, truth
    from .llm import EngineError
    profile = load_profile(cfg)
    problems = bank.problems(profile)
    if problems:
        raise ValueError("Finish your career bank first: " + "; ".join(problems[:2]))
    clear_trial()
    title, body = trial_posting(cfg, profile)
    job_id = pipeline.add_manual(cfg, TRIAL_URL, "Example Co (trial)", title, "Remote - US", body)
    db.x("DELETE FROM tasks WHERE job_id=?", (job_id,))          # the trial runs here, not in the queue
    first_call = db.scalar("SELECT COALESCE(MAX(id), 0) FROM llm_calls") or 0
    steps: list[dict] = []
    out: dict = {"steps": steps, "ok": False, "job_id": job_id, "gap_seen": False}

    def step(name: str, fn):
        if progress:
            progress(name)
        t0 = time.monotonic()
        try:
            detail = fn()
            steps.append({"name": name, "ok": True, "detail": detail, "seconds": round(time.monotonic() - t0, 1)})
            return True
        except EngineError as e:
            steps.append({"name": name, "ok": False, "detail": str(e), "seconds": round(time.monotonic() - t0, 1)})
        except Exception as e:
            log.exception("trial step %s failed", name)
            steps.append({"name": name, "ok": False, "detail": f"{type(e).__name__}: {e}"[:200],
                          "seconds": round(time.monotonic() - t0, 1)})
        return False

    def do_score():
        fit = scoring.score_job(job_id, engine, cfg)
        gaps = " ".join(str(g) for g in (fit.get("gaps") or []) + [m.get("item", "") for m in fit.get("must_haves") or []
                                                                    if m.get("verdict") == "missing"]).lower()
        out["gap_seen"] = "zeppelin" in gaps
        return (f"Scored the sample {fit.get('score')} out of 100. "
                + ("It noticed the made-up licence you do not have." if out["gap_seen"] else
                   "It did not report the made-up licence as a gap, so read its fit scores with some doubt."))

    def do_draft():
        pid = tailor.draft_packet(job_id, engine, cfg)
        out["packet_id"] = pid
        p = db.packet(pid)
        bullets = sum(len(e.get("bullets") or []) for e in (p.get("resume") or {}).get("experiences") or [])
        return f"Drafted a resume ({bullets} bullets) and a cover letter ({len((p.get('letter') or {}).get('paragraphs') or [])} paragraphs)."

    def do_verify():
        truth.check_packet(out["packet_id"], engine, cfg)
        t = db.packet(out["packet_id"]).get("truth") or {}
        blocks = truth.blocking(t)
        verdicts = t.get("verdicts") or {}
        bad = sum(1 for v in verdicts.values() if v.get("verdict") != "supported")
        return (f"Checked {len(verdicts)} lines against your career bank: {len(verdicts) - bad} supported, {bad} questioned"
                + (f"; {len(blocks)} line(s) are held until you look at them." if blocks else "; nothing held."))

    if step("score", do_score) and step("draft", do_draft):
        step("verify", do_verify)
    calls = db.q("SELECT * FROM llm_calls WHERE id>? ORDER BY id", (first_call,))
    out["tokens"] = [sum(c.get("tokens_in") or 0 for c in calls), sum(c.get("tokens_out") or 0 for c in calls)]
    priced = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
    out["cost"] = round(sum(priced), 4) if priced and len(priced) == len(calls) else None
    out["ok"] = len(steps) == 3 and all(s["ok"] for s in steps)
    out["at"] = now_iso()
    if out["ok"]:
        try:                       # build the files and show it in the Inbox, without a push to the phone
            from . import render
            render.render_packet(out["packet_id"], cfg)
            db.set_status(job_id, "ready", stage=None, ready_at=now_iso())
        except Exception:
            log.exception("could not render the trial packet")
    db.kv_set("setup:trial", out)
    return out
