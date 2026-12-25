"""Export ASV content as PowerPoint / Word documents.

Two-step flow, both steps stateless:

  1. outline: resolve_sources() -> generate_outline()   (one LLM call)
  2. render:  resolve_sources() -> render_pptx() / render_docx()   (no LLM)

The core rule: the LLM writes *structure* (headings, bullets, which source goes
where), never quote text. Slides reference sources by id, and the renderers
insert quote text verbatim from what resolve_sources() read out of the library.
Sources are always re-resolved server-side on render, so a client can edit the
outline freely but cannot inject text that claims to be a quotation.
"""

from .sources import resolve_sources, SourceError, MAX_SOURCES
from .outline import generate_outline, validate_outline, OutlineError
from .render_pptx import render_pptx
from .render_docx import render_docx

FORMATS = {
    "pptx": {
        "render": render_pptx,
        "mime": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    },
    "docx": {
        "render": render_docx,
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    },
}

__all__ = [
    "resolve_sources", "SourceError", "MAX_SOURCES",
    "generate_outline", "validate_outline", "OutlineError",
    "render_pptx", "render_docx", "FORMATS",
]
