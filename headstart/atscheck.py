"""ATS readability check: read the rendered files back the way an applicant-tracking system
would (plain text extraction) and confirm the important parts survive."""
from __future__ import annotations

import io
import logging
import re
from pathlib import Path

from . import bank, db, render
from .config import Config, load_profile
from .util import now_iso

log = logging.getLogger(__name__)

HEADINGS = ("Professional summary", "Core competencies", "Professional experience", "Education")


def _norm(s: str) -> str:
    s = (s or "").replace("–", "-").replace("—", "-").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).lower()


def pdf_text(path: str) -> tuple[str, list[str]]:
    from pypdf import PdfReader
    r = PdfReader(path)
    text = "\n".join(p.extract_text() or "" for p in r.pages)
    fonts = set()
    for p in r.pages:
        res = p.get("/Resources") or {}
        for f in (res.get("/Font") or {}).values():
            try:
                name = str(f.get_object().get("/BaseFont") or "")
                fonts.add(re.sub(r"^[A-Z]{6}\+", "", name.lstrip("/")).split("-")[0].split(",")[0])
            except Exception:
                continue
    return text, sorted(x for x in fonts if x)


def docx_info(path: str) -> dict:
    from docx import Document
    d = Document(path)
    header = " ".join(p.text for s in d.sections for p in s.header.paragraphs).strip()
    footer = " ".join(p.text for s in d.sections for p in s.footer.paragraphs).strip()
    return {"text": "\n".join(p.text for p in d.paragraphs), "tables": len(d.tables),
            "header": header, "footer": footer}


def check(packet_id: int, cfg: Config) -> dict:
    packet = db.packet(packet_id)
    job = db.job(packet["job_id"])
    profile = load_profile(cfg)
    files = packet.get("files") or {}
    v = render.view(packet, job, profile)
    checks: list[dict] = []

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    text, fonts, source = "", [], None
    if files.get("resume_pdf") and Path(files["resume_pdf"]).exists():
        try:
            text, fonts = pdf_text(files["resume_pdf"])
            source = "PDF"
        except Exception as e:
            add("PDF text can be extracted", False, f"{type(e).__name__}: {e}"[:120])
    dx = None
    if files.get("resume_docx") and Path(files["resume_docx"]).exists():
        dx = docx_info(files["resume_docx"])
        if not text:
            text, source = dx["text"], "DOCX"
    if not text:
        return {"checked_at": now_iso(), "checks": [{"name": "Files exist", "ok": False, "detail": "no rendered resume"}],
                "passed": 0, "total": 1}
    t = _norm(text)
    add(f"{source} text extracts cleanly", len(t) > 400, f"{len(t)} characters read back")

    ident = profile.get("identity") or {}
    missing = [k for k in ("name", "email") if ident.get(k) and _norm(ident[k]) not in t]
    phone = re.sub(r"\D", "", ident.get("phone") or "")
    if phone and phone[-10:] not in re.sub(r"\D", "", text):
        missing.append("phone")
    add("Name, email and phone are readable", not missing, ("missing: " + ", ".join(missing)) if missing else "")

    heads = [h for h in HEADINGS if h.lower() in t]
    add("Standard section headings", len(heads) >= 3, f"found {', '.join(heads) or 'none'}")

    pos, order_ok, absent = [], True, []
    for e in v["experiences"]:
        i = t.find(_norm(e["employer"]))
        j = t.find(_norm(e["title"]))
        if i < 0 or j < 0:
            absent.append(e["employer"] if i < 0 else e["title"])
            continue
        pos.append(i)
    if pos != sorted(pos):
        order_ok = False
    add("Every employer and job title is readable", not absent, ("missing: " + ", ".join(absent)) if absent else "")
    add("Jobs read back in order", order_ok, "" if order_ok else "the text extracts out of order")

    dates_missing = [e["dates"] for e in v["experiences"] if _norm(e["dates"]).replace(" - ", "-").replace(" ", "")
                     not in t.replace(" - ", "-").replace(" ", "")]
    add("Dates are readable", not dates_missing, ("unreadable: " + ", ".join(dates_missing)) if dates_missing else "")

    kw = packet.get("keywords") or {}
    covered, unused = len(kw.get("covered") or []), len(kw.get("in_bank_unused") or [])
    pct = round(100 * covered / (covered + unused)) if covered + unused else None
    add("Posting terms you can honestly claim are used", pct is None or pct >= 70,
        f"{covered} of {covered + unused} supported terms ({pct}%)" if pct is not None else "no keywords recorded")

    pages = files.get("pages")
    add("One page", pages in (None, 1), f"{pages} page{'s' if pages != 1 else ''}" if pages else "page count unknown")
    if fonts:
        add("Few fonts", len(set(fonts)) <= 3, ", ".join(fonts))
    if dx:
        add("No tables in the DOCX", dx["tables"] == 0, f"{dx['tables']} table(s)")
        add("Nothing important in header or footer", not (dx["header"] or dx["footer"]),
            (dx["header"] + " " + dx["footer"]).strip()[:80])
    name = Path(files.get("resume_pdf") or files.get("resume_docx") or "").name
    add("File name is clear", bool(re.match(r"^[A-Za-z0-9_]+_Resume_[A-Za-z0-9_]+\.(pdf|docx)$", name)), name)

    out = {"checked_at": now_iso(), "checks": checks, "passed": sum(c["ok"] for c in checks), "total": len(checks),
           "sample": text[:700]}
    db.update("packets", packet_id, {"ats": out})
    return out
