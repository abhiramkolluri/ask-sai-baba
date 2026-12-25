"""Deterministic Word renderer (python-docx). No LLM, no network.

Title + subtitle, then per section an H1 and per outline "slide" an H2 with its
body paragraph, bullets, and an indented block quote per referenced source
(verbatim text, with a numbered reference marker). Ends with a numbered
"Sources" list with hyperlinks.
"""

import io
from typing import Any, Dict, List

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor, Inches

from .citation import format_attribution

ACCENT = RGBColor(0xB4, 0x5F, 0x06)
MUTED = RGBColor(0x5C, 0x63, 0x70)


def _hyperlink(paragraph, url: str, text: str):
    r_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "1F5FA8")
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rpr.append(color)
    rpr.append(u)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    paragraph._p.append(link)


def _left_border(paragraph):
    ppr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    for k, v in (("w:val", "single"), ("w:sz", "18"), ("w:space", "12"), ("w:color", "B45F06")):
        left.set(qn(k), v)
    borders.append(left)
    ppr.append(borders)


def _quote(doc, src: Dict[str, Any], number: int):
    for q in (src.get("quotes") or [])[:2]:
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Inches(0.5)
        p.paragraph_format.right_indent = Inches(0.3)
        p.paragraph_format.space_before = Pt(6)
        p.paragraph_format.space_after = Pt(2)
        _left_border(p)
        r = p.add_run(f"“{q}”")
        r.italic = True
        r.font.name = "Georgia"
        r.font.size = Pt(12.5)
    a = doc.add_paragraph()
    a.paragraph_format.left_indent = Inches(0.5)
    a.paragraph_format.space_after = Pt(10)
    ar = a.add_run(f"— {format_attribution(src)} [{number}]")
    ar.font.size = Pt(11)
    ar.font.color.rgb = MUTED


def render_docx(outline: Dict[str, Any], sources: List[Dict[str, Any]]) -> bytes:
    doc = Document()
    base = doc.styles["Normal"]
    base.font.name = "Calibri"
    base.font.size = Pt(12)
    for name in ("Title", "Heading 1", "Heading 2"):
        doc.styles[name].font.name = "Georgia"
        doc.styles[name].font.color.rgb = RGBColor(0x1F, 0x23, 0x2B)
    doc.styles["Heading 1"].font.color.rgb = ACCENT

    doc.add_paragraph(outline["title"], style="Title")
    if outline.get("subtitle"):
        sp = doc.add_paragraph(outline["subtitle"])
        sp.runs[0].font.size = Pt(13)
        sp.runs[0].font.color.rgb = MUTED
    meta = doc.add_paragraph("From the discourses of Sathya Sai Baba · compiled with Ask Sai Vidya")
    meta.runs[0].font.size = Pt(9)
    meta.runs[0].font.color.rgb = MUTED

    number = {s["id"]: i + 1 for i, s in enumerate(sources)}
    by_id = {s["id"]: s for s in sources}

    for sec in outline["sections"]:
        if sec.get("heading"):
            doc.add_heading(sec["heading"], level=1)
        for sl in sec["slides"]:
            if sl.get("heading"):
                doc.add_heading(sl["heading"], level=2)
            if sl.get("body"):
                doc.add_paragraph(sl["body"])
            for b in sl.get("bullets") or []:
                doc.add_paragraph(b, style="List Bullet")
            for ref in sl.get("source_refs") or []:
                if ref in by_id:
                    _quote(doc, by_id[ref], number[ref])
            if sl.get("notes"):
                n = doc.add_paragraph(sl["notes"])
                n.runs[0].font.color.rgb = MUTED

    doc.add_heading("Sources", level=1)
    for s in sources:
        p = doc.add_paragraph(style="List Number")
        p.add_run(format_attribution(s))
        if s.get("link"):
            p.add_run(" — ")
            _hyperlink(p, s["link"], s["link"])

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
