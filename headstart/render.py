"""Turn a packet into files: ATS-safe .docx (single column, no tables or text boxes,
standard headings) and a text-based PDF printed by Chromium from the same data.

Employer names, job titles, dates and education come straight from the career bank,
never from the model.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.text import WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from . import bank, db
from .config import Config, load_profile
from .util import now_iso, safe_name

log = logging.getLogger(__name__)

NAVY = RGBColor(0x1A, 0x27, 0x44)
FONT = "Calibri"
SIZES = (10.5, 10.0, 9.5)        # tried in order until the resume fits one page


# ---- shared view model ---------------------------------------------------

def view(packet: dict, job: dict, profile: dict) -> dict:
    ident = profile.get("identity") or {}
    resume = packet.get("resume") or {}
    skills = bank.skills_by_id(profile)
    drafted = {e.get("id"): e for e in resume.get("experiences") or []}
    exps = []
    for e in bank.experiences(profile):
        d = drafted.get(e["id"])
        if d:
            bullets = [b["text"] for b in d.get("bullets") or [] if b.get("text")]
        elif e.get("optional"):
            continue
        else:   # the draft skipped a job: keep the history gap-free with its first bank bullet
            bullets = [b["text"] for b in (e.get("bullets") or [])[:1]]
        exps.append({"title": e.get("title", ""), "employer": e.get("employer", ""),
                     "location": e.get("location", ""), "dates": bank.date_range(e),
                     "note": e.get("display_note", ""), "bullets": bullets})
    education = []
    for ed in profile.get("education") or []:
        if ed.get("optional"):
            continue
        left = ", ".join(x for x in (ed.get("degree"), ed.get("field")) if x)
        line = " — ".join(x for x in (left, ed.get("institution")) if x)
        education.append({"line": line, "date": str(ed.get("date") or ""), "detail": ed.get("detail") or ""})
    contact = [ident.get(k) for k in ("location", "phone", "email", "linkedin", "website") if ident.get(k)]
    contact = [c.replace("https://", "").replace("http://", "").rstrip("/") for c in contact]
    today = datetime.now()
    return {
        "name": ident.get("name", ""),
        "headline": resume.get("headline", ""),
        "contact": "  |  ".join(contact),
        "summary": (resume.get("summary") or {}).get("text", ""),
        "competencies": [skills[s]["name"] for s in resume.get("competencies") or [] if s in skills],
        "experiences": exps,
        "education": education,
        "company": job.get("company", ""),
        "role": job.get("title", ""),
        "date": f"{today:%B} {today.day}, {today.year}",
        "letter": [p["text"] for p in (packet.get("letter") or {}).get("paragraphs") or [] if p.get("text")],
    }


# ---- docx ----------------------------------------------------------------

def _doc(size: float, margins: tuple[float, float]) -> Document:
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Inches(8.5), Inches(11)
    sec.top_margin = sec.bottom_margin = Inches(margins[0])
    sec.left_margin = sec.right_margin = Inches(margins[1])
    normal = doc.styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(size)
    rpr = normal.element.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.append(fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        fonts.set(qn(attr), FONT)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.space_after = Pt(0)
    normal.paragraph_format.line_spacing = 1.0
    return doc


def _para(doc, text: str = "", bold=False, italic=False, size=None, color=None, after=0.0, before=0.0,
          style=None):
    p = doc.add_paragraph(style=style)
    if text:
        r = p.add_run(text)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        if color:
            r.font.color.rgb = color
    p.paragraph_format.space_after = Pt(after)
    p.paragraph_format.space_before = Pt(before)
    return p


def _heading(doc, text: str, size: float):
    p = doc.add_paragraph()
    # The border goes in first so python-docx orders the spacing element after it.
    ppr = p._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "1A2744")):
        bottom.set(qn(k), v)
    bdr.append(bottom)
    ppr.append(bdr)
    r = p.add_run(text.upper())
    r.bold = True
    r.font.size = Pt(size)
    r.font.color.rgb = NAVY
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.keep_with_next = True
    return p


def resume_docx(v: dict, size: float = SIZES[0]) -> bytes:
    doc = _doc(size, (0.6, 0.75))
    _para(doc, v["name"], bold=True, size=size + 9, color=NAVY)
    if v["headline"]:
        _para(doc, v["headline"], bold=True, after=1)
    if v["contact"]:
        _para(doc, v["contact"], size=size - 0.5, after=2)
    if v["summary"]:
        _heading(doc, "Professional summary", size)
        _para(doc, v["summary"])
    if v["competencies"]:
        _heading(doc, "Core competencies", size)
        _para(doc, "  ·  ".join(v["competencies"]))
    if v["experiences"]:
        _heading(doc, "Professional experience", size)
        for i, e in enumerate(v["experiences"]):
            p = doc.add_paragraph()
            p.paragraph_format.tab_stops.add_tab_stop(Inches(7.0), WD_TAB_ALIGNMENT.RIGHT)
            p.paragraph_format.space_before = Pt(5 if i else 0)
            p.paragraph_format.keep_with_next = True
            p.add_run(e["title"]).bold = True
            p.add_run("\t" + e["dates"])
            org = " — ".join(x for x in (e["employer"], e["location"]) if x)
            if e["note"]:
                org += f" ({e['note']})"
            sub = _para(doc, org, italic=True, after=1)
            sub.paragraph_format.keep_with_next = True
            for b in e["bullets"]:
                bp = doc.add_paragraph(style="List Bullet")
                bp.add_run(b)
                bp.paragraph_format.space_after = Pt(1)
    if v["education"]:
        _heading(doc, "Education", size)
        for ed in v["education"]:
            p = doc.add_paragraph()
            p.paragraph_format.tab_stops.add_tab_stop(Inches(7.0), WD_TAB_ALIGNMENT.RIGHT)
            p.add_run(ed["line"])
            if ed["date"]:
                p.add_run("\t" + ed["date"])
    return _bytes(doc)


def letter_docx(v: dict) -> bytes:
    doc = _doc(11, (1.0, 1.0))
    _para(doc, v["name"], bold=True, size=16, color=NAVY)
    if v["contact"]:
        _para(doc, v["contact"], size=10, after=18)
    _para(doc, v["date"], after=12)
    _para(doc, f"Re: {v['role']}", bold=True, after=12)
    _para(doc, f"Dear {v['company']} hiring team,", after=10)
    for para in v["letter"]:
        p = _para(doc, para, after=10)
        p.paragraph_format.line_spacing = 1.1
    _para(doc, "Sincerely,", before=4, after=14)
    _para(doc, v["name"])
    if v.get("portfolio"):
        _para(doc, f"Portfolio: {v['portfolio']}", size=10)
    return _bytes(doc)


def _bytes(doc) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---- html → pdf ----------------------------------------------------------

_CSS = """
@page { size: Letter; margin: %(mv)s %(mh)s; }
* { box-sizing: border-box; }
body { font-family: Calibri, Carlito, "Helvetica Neue", Arial, sans-serif; font-size: %(size)spt;
       line-height: 1.22; color: #111; margin: 0; }
h1 { font-size: %(h1)spt; color: #1a2744; margin: 0; line-height: 1.1; }
.tag { font-weight: 700; margin: 1pt 0; }
.contact { font-size: 95%%; margin-bottom: 2pt; }
h2 { font-size: 100%%; color: #1a2744; text-transform: uppercase; letter-spacing: .03em;
     border-bottom: .75pt solid #1a2744; margin: 8pt 0 3pt; padding-bottom: 1pt; }
.row { display: flex; justify-content: space-between; gap: 12pt; margin-top: 5pt; break-after: avoid; }
.row:first-of-type { margin-top: 0; }
.row b { font-weight: 700; }
.org { font-style: italic; margin-bottom: 1pt; break-after: avoid; }
ul { margin: 0; padding-left: 14pt; }
li { margin-bottom: 1pt; }
p { margin: 0 0 10pt; }
"""


def _e(s) -> str:
    return html.escape(str(s or ""))


def resume_html(v: dict, size: float = SIZES[0]) -> str:
    out = [f"<!doctype html><html><head><meta charset='utf-8'><style>"
           f"{_CSS % {'mv': '0.6in', 'mh': '0.75in', 'size': size, 'h1': size + 9}}</style></head><body>"]
    out.append(f"<h1>{_e(v['name'])}</h1>")
    if v["headline"]:
        out.append(f"<div class='tag'>{_e(v['headline'])}</div>")
    if v["contact"]:
        out.append(f"<div class='contact'>{_e(v['contact'])}</div>")
    if v["summary"]:
        out.append(f"<h2>Professional summary</h2><div>{_e(v['summary'])}</div>")
    if v["competencies"]:
        out.append("<h2>Core competencies</h2><div>" + "&nbsp; · &nbsp;".join(_e(c) for c in v["competencies"]) + "</div>")
    if v["experiences"]:
        out.append("<h2>Professional experience</h2>")
        for e in v["experiences"]:
            org = " — ".join(x for x in (e["employer"], e["location"]) if x)
            if e["note"]:
                org += f" ({e['note']})"
            out.append(f"<div class='row'><b>{_e(e['title'])}</b><span>{_e(e['dates'])}</span></div>"
                       f"<div class='org'>{_e(org)}</div><ul>"
                       + "".join(f"<li>{_e(b)}</li>" for b in e["bullets"]) + "</ul>")
    if v["education"]:
        out.append("<h2>Education</h2>")
        for ed in v["education"]:
            out.append(f"<div class='row' style='margin-top:0'><span>{_e(ed['line'])}</span>"
                       f"<span>{_e(ed['date'])}</span></div>")
    out.append("</body></html>")
    return "".join(out)


def letter_html(v: dict) -> str:
    css = _CSS % {"mv": "1in", "mh": "1in", "size": 11, "h1": 16}
    body = "".join(f"<p style='line-height:1.35'>{_e(p)}</p>" for p in v["letter"])
    return (f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style></head><body>"
            f"<h1>{_e(v['name'])}</h1><div class='contact' style='margin-bottom:18pt'>{_e(v['contact'])}</div>"
            f"<p>{_e(v['date'])}</p><p><b>Re: {_e(v['role'])}</b></p>"
            f"<p>Dear {_e(v['company'])} hiring team,</p>{body}"
            f"<p style='margin-top:4pt'>Sincerely,</p><p>{_e(v['name'])}</p>"
            + (f"<p style='font-size:10pt'>Portfolio: {_e(v['portfolio'])}</p>" if v.get("portfolio") else "")
            + "</body></html>")


def html_to_pdf(pages: list[str], channel: str = "") -> list[bytes] | None:
    """Print each HTML string to PDF with headless Chromium (or the installed browser named by `channel`,
    e.g. "msedge" on Windows). None if no browser is available.
    Must not be called from a thread that is running an asyncio loop."""
    try:
        from playwright.sync_api import sync_playwright
        out = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()
            try:
                # The documents are static HTML built here; scripts are never needed, so none may run.
                page = browser.new_page(java_script_enabled=False)
                for doc in pages:
                    page.set_content(doc, wait_until="load")
                    out.append(page.pdf(format="Letter", print_background=True, prefer_css_page_size=True))
            finally:
                browser.close()
        return out
    except Exception as e:
        log.warning("PDF rendering unavailable: %s", e)
        return None


def _layout(v: dict, channel: str = "") -> tuple[float, int | None, bytes | None, bytes | None]:
    """Fit the resume to one page if a size allows and print the letter once, all in one browser session
    (a launch costs far more than a print). (size, resume pages, resume PDF, letter PDF); no PDFs without a browser.
    Must not be called from a thread that is running an asyncio loop."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()
            try:
                # The documents are static HTML built here; scripts are never needed, so none may run.
                page = browser.new_page(java_script_enabled=False)

                def pdf(doc: str) -> bytes:
                    page.set_content(doc, wait_until="load")
                    return page.pdf(format="Letter", print_background=True, prefer_css_page_size=True)
                size, pages, resume = SIZES[0], None, None
                for trial in SIZES:
                    resume = pdf(resume_html(v, trial))
                    size, pages = trial, page_count(resume)
                    if pages <= 1:
                        break
                letter = pdf(letter_html(v))
            finally:
                browser.close()
        _probe.update(at=time.monotonic(), ok=True)
        return size, pages, resume, letter
    except Exception as e:
        log.warning("PDF rendering unavailable: %s", e)
        _probe.update(at=time.monotonic(), ok=False)
        return SIZES[0], None, None, None


_probe: dict = {"at": -1e9, "ok": None}


def browser_known_missing() -> bool:
    """True only when it is already known (without launching anything) that no browser can be driven here: the
    browser library is not installed, or the last probe failed within the last ten minutes."""
    import importlib.util
    if importlib.util.find_spec("playwright") is None:
        return True
    return _probe["ok"] is False and time.monotonic() - _probe["at"] < 600


def pdf_ready(channel: str = "", max_age: float = 600) -> bool:
    """Can a browser print PDFs right now? Remembered for ten minutes, so a computer without one is not asked
    again on every page view."""
    if _probe["ok"] is not None and time.monotonic() - _probe["at"] < max_age:
        return bool(_probe["ok"])
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            (pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()).close()
        _probe.update(at=time.monotonic(), ok=True)
    except Exception:
        _probe.update(at=time.monotonic(), ok=False)
    return bool(_probe["ok"])


def page_count(pdf: bytes) -> int:
    from pypdf import PdfReader
    return len(PdfReader(io.BytesIO(pdf)).pages)


# ---- orchestration -------------------------------------------------------

def inputs(packet: dict, job: dict, profile: dict, cfg: Config) -> dict:
    """Everything the files print, as the renderer reads it (the view plus the portfolio link)."""
    v = view(packet, job, profile)
    pf = cfg.get("portfolio") or {}
    if pf.get("url") and pf.get("show_in_letter", True):
        v["portfolio"] = pf["url"].replace("https://", "").replace("http://", "").rstrip("/")
    return v


def inputs_digest(v: dict) -> str:
    """A fingerprint of what the files print. The letter's date line is left out: it follows the calendar."""
    body = {k: val for k, val in v.items() if k != "date"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def render_packet(packet_id: int, cfg: Config) -> dict:
    """Write resume and letter files for a packet; returns the files map."""
    packet = db.packet(packet_id)
    job = db.job(packet["job_id"])
    profile = load_profile(cfg)
    v = inputs(packet, job, profile, cfg)

    out_dir = cfg.data_dir / "packets" / str(job["id"]) / f"v{packet['version']}"
    out_dir.mkdir(parents=True, exist_ok=True)
    person = safe_name(v["name"]) or "Resume"
    company = safe_name(v["company"]) or "Company"
    names = {"resume": f"{person}_Resume_{company}", "letter": f"{person}_CoverLetter_{company}"}

    size, pages, resume_pdf, letter_pdf = _layout(v, (cfg.get("apply") or {}).get("browser_channel") or "")

    files: dict = {"pages": pages, "font_size": size, "rendered_at": now_iso(), "inputs": inputs_digest(v)}
    # Every file is written under a temporary name first and moved into place together, so an interrupted
    # render never leaves a half-written file where the packet says one is.
    staged = []
    try:
        for key, data, ext in (("resume_docx", resume_docx(v, size), "docx"), ("letter_docx", letter_docx(v), "docx"),
                               ("resume_pdf", resume_pdf, "pdf"), ("letter_pdf", letter_pdf, "pdf")):
            if data is None:
                continue
            path = out_dir / f"{names[key.split('_')[0]]}.{ext}"
            tmp = path.with_name(path.name + ".partial")
            tmp.write_bytes(data)
            staged.append((tmp, path))
            files[key] = str(path)
        for tmp, path in staged:
            os.replace(tmp, path)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    db.update("packets", packet_id, {"files": files, "stale": 0})
    db.event(job["id"], "rendered", f"v{packet['version']}, {pages or '?'} page(s) at {size}pt")
    return files


def ensure_rendered(packet_id: int, cfg: Config) -> dict:
    """The packet's files, rebuilt first if its text was edited, a file is missing, or anything the files print
    (career-bank details, contact line, portfolio link) changed since they were built."""
    packet = db.packet(packet_id)
    files = packet.get("files") or {}
    listed = [files[k] for k in ("resume_docx", "letter_docx", "resume_pdf", "letter_pdf") if files.get(k)]
    if packet.get("stale") or not files.get("resume_docx") or not all(Path(f).exists() for f in listed):
        return render_packet(packet_id, cfg)
    if not files.get("resume_pdf") and pdf_ready((cfg.get("apply") or {}).get("browser_channel") or ""):
        return render_packet(packet_id, cfg)       # built without a browser before; one is available now
    current = inputs_digest(inputs(packet, db.job(packet["job_id"]), load_profile(cfg), cfg))
    if files.get("inputs") != current:
        return render_packet(packet_id, cfg)
    return files
