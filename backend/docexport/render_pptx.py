"""Deterministic PowerPoint renderer (python-pptx). No LLM, no network.

Layout per outline slide:
  - heading + bullets (left), and when the slide references sources, a quote
    callout per source with its attribution (verbatim text from the Source)
  - speaker notes = outline notes + the source attributions/links
Deck = title slide, a divider per section (when >1 section), content slides,
and a closing "Sources" slide listing every source with its link.
"""

import io
from typing import Any, Dict, List

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Pt

from .citation import format_attribution

W, H = Emu(12192000), Emu(6858000)  # 16:9
MARGIN = Emu(548640)                # 0.6in

INK = RGBColor(0x1F, 0x23, 0x2B)
MUTED = RGBColor(0x5C, 0x63, 0x70)
ACCENT = RGBColor(0xB4, 0x5F, 0x06)   # saffron
PAPER = RGBColor(0xFB, 0xF7, 0xF0)
QUOTE_BG = RGBColor(0xF4, 0xEA, 0xDA)
FONT = "Georgia"
SANS = "Calibri"

_QUOTE_MAX_CHARS = 520


def _bg(slide, color=PAPER):
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = color


def _text(slide, x, y, w, h, text, size, color=INK, bold=False, font=SANS,
          align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP, italic=False):
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = Emu(0)
    p = tf.paragraphs[0]
    p.alignment = align
    r = p.add_run()
    r.text = text
    f = r.font
    f.size, f.bold, f.italic, f.name = Pt(size), bold, italic, font
    f.color.rgb = color
    return box


def _accent_bar(slide, x, y, w=Emu(731520), h=Emu(54864)):
    bar = slide.shapes.add_shape(1, x, y, w, h)  # MSO_SHAPE.RECTANGLE
    bar.fill.solid()
    bar.fill.fore_color.rgb = ACCENT
    bar.line.fill.background()


def _clip(q: str, limit: int = _QUOTE_MAX_CHARS) -> str:
    # Trimming keeps the text verbatim up to the ellipsis — never paraphrased.
    if len(q) <= limit:
        return q
    return q[:limit].rsplit(None, 1)[0] + " …"


def _notes(slide, text: str):
    if text:
        slide.notes_slide.notes_text_frame.text = text


def _title_slide(prs, outline):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _bg(s)
    _accent_bar(s, MARGIN, Emu(2286000))
    _text(s, MARGIN, Emu(2468880), W - 2 * MARGIN, Emu(1371600), outline["title"], 40,
          bold=True, font=FONT, anchor=MSO_ANCHOR.TOP)
    if outline.get("subtitle"):
        _text(s, MARGIN, Emu(3931920), W - 2 * MARGIN, Emu(914400), outline["subtitle"], 20,
              color=MUTED)
    _text(s, MARGIN, H - Emu(822960), W - 2 * MARGIN, Emu(365760),
          "Sources: discourses of Sathya Sai Baba · compiled with Ask Sai Vidya", 12,
          color=MUTED)


def _section_slide(prs, heading, idx):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _bg(s, INK)
    _text(s, MARGIN, Emu(2560320), W - 2 * MARGIN, Emu(457200), f"{idx:02d}", 18,
          color=ACCENT, bold=True)
    _text(s, MARGIN, Emu(3017520), W - 2 * MARGIN, Emu(1280160), heading, 36,
          color=PAPER, bold=True, font=FONT)


def _bullets(slide, x, y, w, h, bullets: List[str], size=26):
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = Emu(0)
    for i, b in enumerate(bullets):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(10)
        # A real bullet, so a wrapped line lines up with the text and editing works as usual.
        props = p._p.get_or_add_pPr()
        props.set("marL", "342900"); props.set("indent", "-342900")
        color = props.makeelement(qn("a:buClr"), {})
        color.append(color.makeelement(qn("a:srgbClr"), {"val": str(ACCENT)}))
        props.append(color)
        props.append(props.makeelement(qn("a:buChar"), {"char": "•"}))
        r2 = p.add_run()
        r2.text = b
        r2.font.size, r2.font.name = Pt(size), SANS
        r2.font.color.rgb = INK


def _quote_card(slide, x, y, w, h, src: Dict[str, Any], alone: bool):
    card = slide.shapes.add_shape(1, x, y, w, h)
    card.fill.solid()
    card.fill.fore_color.rgb = QUOTE_BG
    card.line.fill.background()
    _accent_bar(slide, x, y, Emu(54864), h)

    quote = _clip((src.get("quotes") or [""])[0])
    sizes = (26, 22, 18) if alone else (19, 16, 13)
    size = sizes[0] if len(quote) < 180 else sizes[1] if len(quote) < 340 else sizes[2]
    pad = Emu(228600)
    tf = slide.shapes.add_textbox(x + pad, y + pad, w - 2 * pad, h - 2 * pad).text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    r = p.add_run()
    r.text = f"“{quote}”"
    r.font.size, r.font.italic, r.font.name = Pt(size), True, FONT
    r.font.color.rgb = INK
    p2 = tf.add_paragraph()
    p2.space_before = Pt(10)
    r2 = p2.add_run()
    r2.text = "— " + format_attribution(src)
    r2.font.size, r2.font.name = Pt(16 if alone else 13), SANS
    r2.font.color.rgb = MUTED
    if src.get("link"):
        r2.hyperlink.address = src["link"]


def _content_slide(prs, sl: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _bg(s)
    top = MARGIN
    _text(s, MARGIN, top, W - 2 * MARGIN, Emu(822960), sl.get("heading") or "", 30,
          bold=True, font=FONT, anchor=MSO_ANCHOR.BOTTOM)
    _accent_bar(s, MARGIN, top + Emu(914400))
    body_top = top + Emu(1188720)
    body_h = H - body_top - MARGIN

    refs = [by_id[r] for r in sl.get("source_refs", []) if r in by_id]
    lines = list(sl.get("bullets") or [])
    if not lines and sl.get("body"):
        lines = [sl["body"]]
    inner_w = W - 2 * MARGIN
    gap = Emu(365760)

    if refs and lines:
        left_w = int(inner_w * 0.46)
        _bullets(s, MARGIN, body_top, left_w, body_h, lines, size=24)
        qx, qw = MARGIN + left_w + gap, inner_w - left_w - gap
    elif lines:
        _bullets(s, MARGIN, body_top, inner_w, body_h, lines)
        qx = qw = None
    else:
        qx, qw = MARGIN, inner_w

    if refs and qw:
        n = len(refs)
        ch = int((body_h - gap * (n - 1)) / n)
        for i, src in enumerate(refs):
            _quote_card(s, qx, body_top + i * (ch + gap), qw, ch, src, alone=n == 1)

    note_parts = [sl.get("notes") or ""]
    for src in refs:
        note_parts.append(f"Source: {format_attribution(src)}" + (f" — {src['link']}" if src.get("link") else ""))
    _notes(s, "\n\n".join(p for p in note_parts if p))


def _sources_slide(prs, sources: List[Dict[str, Any]]):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _bg(s)
    _text(s, MARGIN, MARGIN, W - 2 * MARGIN, Emu(731520), "Sources", 30, bold=True, font=FONT)
    box = s.shapes.add_textbox(MARGIN, MARGIN + Emu(1005840), W - 2 * MARGIN,
                               H - 2 * MARGIN - Emu(1005840))
    tf = box.text_frame
    tf.word_wrap = True
    size = 18 if len(sources) <= 8 else 14 if len(sources) <= 14 else 11
    for i, src in enumerate(sources):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(4)
        r = p.add_run()
        r.text = f"{i + 1}. {format_attribution(src)}"
        r.font.size, r.font.name = Pt(size), SANS
        r.font.color.rgb = INK
        if src.get("link"):
            r.hyperlink.address = src["link"]


def render_pptx(outline: Dict[str, Any], sources: List[Dict[str, Any]]) -> bytes:
    prs = Presentation()
    prs.slide_width, prs.slide_height = W, H
    by_id = {s["id"]: s for s in sources}

    _title_slide(prs, outline)
    sections = outline["sections"]
    for i, sec in enumerate(sections, 1):
        if len(sections) > 1 and sec.get("heading"):
            _section_slide(prs, sec["heading"], i)
        for sl in sec["slides"]:
            _content_slide(prs, sl, by_id)
    _sources_slide(prs, sources)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()
