"""Turn a packet into files: ATS-safe .docx (single column, no tables or text boxes,
standard headings) and a text-based PDF printed by Chromium from the same data.

Employer names, job titles, dates and education come straight from the career bank,
never from the model.
"""
from __future__ import annotations

import html
import io
import logging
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


def page_count(pdf: bytes) -> int:
    from pypdf import PdfReader
    return len(PdfReader(io.BytesIO(pdf)).pages)


# ---- orchestration -------------------------------------------------------

def render_packet(packet_id: int, cfg: Config) -> dict:
    """Write resume and letter files for a packet; returns the files map."""
    packet = db.packet(packet_id)
    job = db.job(packet["job_id"])
    profile = load_profile(cfg)
    v = view(packet, job, profile)
    pf = cfg.get("portfolio") or {}
    if pf.get("url") and pf.get("show_in_letter", True):
        v["portfolio"] = pf["url"].replace("https://", "").replace("http://", "").rstrip("/")

    out_dir = cfg.data_dir / "packets" / str(job["id"]) / f"v{packet['version']}"
    out_dir.mkdir(parents=True, exist_ok=True)
    person = safe_name(v["name"]) or "Resume"
    company = safe_name(v["company"]) or "Company"
    names = {"resume": f"{person}_Resume_{company}", "letter": f"{person}_CoverLetter_{company}"}

    size, pages, resume_pdf, letter_pdf = SIZES[0], None, None, None
    for trial in SIZES:
        pdfs = html_to_pdf([resume_html(v, trial), letter_html(v)], (cfg.get("apply") or {}).get("browser_channel") or "")
        if pdfs is None:
            break
        resume_pdf, letter_pdf = pdfs
        size, pages = trial, page_count(resume_pdf)
        if pages <= 1:
            break

    files: dict = {"pages": pages, "font_size": size, "rendered_at": now_iso()}
    for key, data, ext in (("resume_docx", resume_docx(v, size), "docx"), ("letter_docx", letter_docx(v), "docx"),
                           ("resume_pdf", resume_pdf, "pdf"), ("letter_pdf", letter_pdf, "pdf")):
        if data is None:
            continue
        path = out_dir / f"{names[key.split('_')[0]]}.{ext}"
        path.write_bytes(data)
        files[key] = str(path)
    db.update("packets", packet_id, {"files": files, "stale": 0})
    db.event(job["id"], "rendered", f"v{packet['version']}, {pages or '?'} page(s) at {size}pt")
    return files


def ensure_rendered(packet_id: int, cfg: Config) -> dict:
    packet = db.packet(packet_id)
    files = packet.get("files") or {}
    if packet.get("stale") or not files.get("resume_docx") or not Path(files["resume_docx"]).exists():
        return render_packet(packet_id, cfg)
    return files
