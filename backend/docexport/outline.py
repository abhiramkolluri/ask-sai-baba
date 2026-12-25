"""LLM step: turn resolved sources into a structured outline.

The model sees each source's verbatim quotes and surrounding context and returns
headings, bullets and *references* (source ids) — never quote text. The outline
is validated/clamped by validate_outline(), which the render step re-runs on
whatever the client sends back (it may have been edited, or written by an
external tool from scratch).

Outline shape:
    {"title": str, "subtitle": str,
     "sections": [{"heading": str,
                   "slides": [{"heading": str, "body": str, "bullets": [str],
                               "source_refs": ["s1", ...], "notes": str}]}]}

"slides" are slides in a deck and sub-sections in a document; "body" is a short
prose paragraph (documents), "bullets" short points (decks).
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from openai import OpenAI

from search.config import JUDGE_MODEL, openai_api_key, sampling_params
from .citation import format_attribution

EXPORT_OUTLINE_MODEL = os.getenv("EXPORT_OUTLINE_MODEL", JUDGE_MODEL)
_OUTLINE_TIMEOUT_S = float(os.getenv("EXPORT_OUTLINE_TIMEOUT_S", "60"))
_client = OpenAI(api_key=openai_api_key, max_retries=1, timeout=_OUTLINE_TIMEOUT_S)

MAX_SECTIONS = 6
MAX_SLIDES = 14
MAX_BULLETS = 6
MAX_REFS_PER_SLIDE = 2
_LIM = {"title": 120, "subtitle": 200, "heading": 120, "body": 1200,
        "bullet": 220, "notes": 1500}


class OutlineError(ValueError):
    """Outline could not be produced or is unusable — maps to 4xx/5xx."""


def _s(v: Any, limit: int) -> str:
    if not isinstance(v, str):
        return ""
    v = re.sub(r"\s+", " ", v).strip()
    return v[:limit].rstrip()


def validate_outline(outline: Any, source_ids: List[str]) -> Dict[str, Any]:
    """Clamp an outline to the schema and limits; drop refs to unknown sources.

    Raises OutlineError only when nothing usable is left."""
    if not isinstance(outline, dict):
        raise OutlineError("outline must be an object")
    valid = set(source_ids)
    sections_out = []
    slide_budget = MAX_SLIDES
    for sec in (outline.get("sections") or [])[:MAX_SECTIONS]:
        if not isinstance(sec, dict) or slide_budget <= 0:
            continue
        slides_out = []
        for sl in (sec.get("slides") or []):
            if not isinstance(sl, dict) or slide_budget <= 0:
                continue
            refs = []
            for r in (sl.get("source_refs") or []):
                if isinstance(r, str) and r in valid and r not in refs:
                    refs.append(r)
            bullets = [_s(b, _LIM["bullet"]) for b in (sl.get("bullets") or [])]
            slide = {
                "heading": _s(sl.get("heading"), _LIM["heading"]),
                "body": _s(sl.get("body"), _LIM["body"]),
                "bullets": [b for b in bullets if b][:MAX_BULLETS],
                "source_refs": refs[:MAX_REFS_PER_SLIDE],
                "notes": _s(sl.get("notes"), _LIM["notes"]),
            }
            if slide["heading"] or slide["body"] or slide["bullets"] or slide["source_refs"]:
                slides_out.append(slide)
                slide_budget -= 1
        heading = _s(sec.get("heading"), _LIM["heading"])
        if slides_out or heading:
            sections_out.append({"heading": heading, "slides": slides_out})
    if not any(sec["slides"] for sec in sections_out):
        raise OutlineError("outline has no content")
    return {
        "title": _s(outline.get("title"), _LIM["title"]) or "Teachings of Sathya Sai Baba",
        "subtitle": _s(outline.get("subtitle"), _LIM["subtitle"]),
        "sections": sections_out,
    }


_SYSTEM = """You structure presentations and documents built from discourses of Sathya Sai Baba ("Swami").

You receive numbered SOURCES. Each has an id (s1, s2, ...), an attribution, one or more verbatim QUOTES, and CONTEXT around them.

Return JSON only, in this shape:
{"title": str, "subtitle": str,
 "sections": [{"heading": str,
               "slides": [{"heading": str, "body": str, "bullets": [str],
                           "source_refs": [source ids], "notes": str}]}]}

Rules:
- NEVER write quotation text yourself and never put quotation marks around Swami's words. To use a quote, list the source id in "source_refs"; the system inserts the exact quote. A slide may reference at most 2 sources.
- Reference every source once, unless it is clearly off-topic, and never the same source twice.
- Bullets and body paraphrase and connect ideas that are actually present in the sources. Do not add claims, stories, dates or facts that the sources do not support.
- Write respectfully, in plain language; refer to him as "Sathya Sai Baba" or "Swami".
- Order sections so the material builds logically (e.g. principle -> practice -> application).
- "notes" is for speaker notes: 2-4 sentences expanding the slide, grounded in the CONTEXT.
"""

_FORMAT_HINT = {
    "pptx": ("This is a SLIDE DECK. Use 2-5 sections and 6-12 slides total. Each slide: "
             "a short heading, 2-4 bullets of at most 12 words each, leave \"body\" empty. "
             "Fill \"notes\"."),
    "docx": ("This is a DOCUMENT. Use 2-5 sections and 4-10 sub-sections (\"slides\") total. "
             "Each: a heading and a \"body\" of 2-5 sentences; bullets optional (max 4). "
             "Leave \"notes\" empty."),
}


def _sources_block(sources: List[Dict[str, Any]]) -> str:
    parts = []
    for s in sources:
        lines = [f"[{s['id']}] {format_attribution(s)}"]
        for q in s.get("quotes") or []:
            lines.append(f"QUOTE: {q}")
        if s.get("context"):
            lines.append(f"CONTEXT: {s['context']}")
        if s.get("note"):
            lines.append(f"USER'S OWN NOTE (not Swami's words): {s['note']}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def generate_outline(sources: List[Dict[str, Any]], fmt: str, title: Optional[str] = None,
                     audience: Optional[str] = None, topic: Optional[str] = None) -> Dict[str, Any]:
    if fmt not in _FORMAT_HINT:
        raise OutlineError(f"Unsupported format: {fmt}")
    brief = [_FORMAT_HINT[fmt]]
    if topic:
        brief.append(f"Topic / the question that found these sources: {_s(topic, 300)}")
    if title:
        brief.append(f"Use this title: {_s(title, _LIM['title'])}")
    if audience:
        brief.append(f"Audience: {_s(audience, 200)}")
    user = "\n".join(brief) + "\n\nSOURCES:\n\n" + _sources_block(sources)

    try:
        resp = _client.chat.completions.create(
            model=EXPORT_OUTLINE_MODEL,
            messages=[{"role": "system", "content": _SYSTEM},
                      {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            max_completion_tokens=4000,
            **sampling_params(EXPORT_OUTLINE_MODEL, 0.4),
        )
        raw = (resp.choices[0].message.content or "").strip()
        data = json.loads(raw)
    except Exception as e:
        logging.error("docexport: outline generation failed: %s", e)
        raise OutlineError("Could not generate an outline right now") from e

    outline = validate_outline(data, [s["id"] for s in sources])
    if title:
        outline["title"] = _s(title, _LIM["title"])
    return outline
