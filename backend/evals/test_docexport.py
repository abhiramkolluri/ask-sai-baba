"""docexport unit tests — renderers, outline validation, citations, and source
resolution, with the library mocked.

  verbatim   every quote in the rendered .pptx/.docx equals the source text exactly
  clamp      unknown source_refs are dropped; oversized outlines are capped
  sources    a client-supplied quote that is not in the passage is never used

Run: venv/bin/python evals/test_docexport.py
"""

import io
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

from dotenv import load_dotenv; load_dotenv()

from docx import Document
from pptx import Presentation

import docexport
from docexport import sources as src_mod
from docexport.citation import format_attribution

fails = []
def check(name, cond):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        fails.append(name)

SOURCES = [
    {"id": "s1", "title": "The Path of Love", "book": "Prema Vahini", "volume": None,
     "chapter_index": 2, "year": 1958, "date": "", "link": "https://example.org/pv3",
     "collection": "Vahinis", "quotes": ["Love is God; live in love."], "quote_verified": True,
     "context": "...", "note": ""},
    {"id": "s2", "title": "Service", "book": "Sathya Sai Speaks", "volume": 14,
     "chapter_index": 9, "year": 1980, "date": "21 Nov 1980", "link": "https://example.org/sss14",
     "collection": "Sathya Sai Speaks", "quotes": ["Hands that serve are holier than lips that pray."],
     "quote_verified": True, "context": "...", "note": "my note"},
]
OUTLINE = {
    "title": "Love and Service", "subtitle": "Two wings",
    "sections": [
        {"heading": "Love", "slides": [
            {"heading": "Love as God", "bullets": ["Love is the core"], "source_refs": ["s1", "s9"],
             "notes": "Speak about love."}]},
        {"heading": "Service", "slides": [
            {"heading": "Seva", "body": "Service purifies.", "bullets": [], "source_refs": ["s2"]}]},
    ],
}

print("clamp")
v = docexport.validate_outline(OUTLINE, ["s1", "s2"])
check("unknown ref s9 dropped", v["sections"][0]["slides"][0]["source_refs"] == ["s1"])
big = {"title": "x", "sections": [{"heading": f"h{i}", "slides": [
    {"heading": f"s{j}", "bullets": ["b"] * 20, "source_refs": []} for j in range(10)]}
    for i in range(10)]}
vb = docexport.validate_outline(big, [])
check("sections capped", len(vb["sections"]) <= docexport.outline.MAX_SECTIONS)
check("slides capped", sum(len(s["slides"]) for s in vb["sections"]) <= docexport.outline.MAX_SLIDES)
check("bullets capped", all(len(sl["bullets"]) <= docexport.outline.MAX_BULLETS
                            for s in vb["sections"] for sl in s["slides"]))
try:
    docexport.validate_outline({"sections": []}, [])
    check("empty outline rejected", False)
except docexport.OutlineError:
    check("empty outline rejected", True)

print("citation")
check("vahini attribution", format_attribution(SOURCES[0]) == "“The Path of Love”, Prema Vahini, Chapter 3 (1958)")
check("sss attribution", format_attribution(SOURCES[1]) == "“Service”, Sathya Sai Speaks, Volume 14, Discourse 10 (21 Nov 1980)")
check("a title that is only the chapter is not repeated", format_attribution({"title": "Chapter 3", "book": "Gita Vahini", "chapter_index": 2}) == "Gita Vahini, Chapter 3")

print("verbatim")
pptx_bytes = docexport.render_pptx(v, SOURCES)
prs = Presentation(io.BytesIO(pptx_bytes))
ptext = "\n".join(sh.text_frame.text for sl in prs.slides for sh in sl.shapes if sh.has_text_frame)
check("pptx slide count (title+2 dividers+2 content+sources)", len(prs.slides) == 6)
check("pptx quote s1 verbatim", "“Love is God; live in love.”" in ptext)
check("pptx quote s2 verbatim", "“Hands that serve are holier than lips that pray.”" in ptext)
check("pptx notes carry source link",
      "https://example.org/pv3" in prs.slides[2].notes_slide.notes_text_frame.text)

docx_bytes = docexport.render_docx(v, SOURCES)
doc = Document(io.BytesIO(docx_bytes))
dtext = "\n".join(p.text for p in doc.paragraphs)
check("docx quote s1 verbatim", "“Love is God; live in love.”" in dtext)
check("docx quote s2 verbatim", "“Hands that serve are holier than lips that pray.”" in dtext)
check("docx has Sources heading", "Sources" in [p.text for p in doc.paragraphs if p.style.name == "Heading 1"])

print("sources")
PASSAGE = {"_id": "11111111-1111-1111-1111-111111111111", "article_id": "a1",
           "content": "Swami said:  Love is\nGod. Live in love. Then more text.",
           "title": "T", "book": "Prema Vahini", "volume": None, "chapter_index": 1, "year": 1958,
           "date_authored": "", "location": "", "occasion": "", "link": "L", "collection_name": "V"}
src_mod.fetch_passages_by_ids = lambda ids: {PASSAGE["_id"]: PASSAGE}
out = src_mod.resolve_sources({"search_results": [
    {"_id": "a1", "passage_id": PASSAGE["_id"], "best_sentence": "Love is God."},
    {"_id": "a1", "passage_id": PASSAGE["_id"], "best_sentence": "Swami never said this."},
]})
check("verbatim quote re-located with passage whitespace", out[0]["quotes"] == ["Love is\nGod."])
check("verified flag set", out[0]["quote_verified"] is True)
check("fabricated quote replaced by passage excerpt", out[1]["quotes"][0].startswith("Swami said:")
      and out[1]["quote_verified"] is False)
check("positional ids", [s["id"] for s in out] == ["s1", "s2"])
for bad, label in (({"saved_discourse_ids": ["11111111-1111-1111-1111-111111111111"]}, "saved w/o user"),
                   ({"article_ids": ["nope"]}, "bad uuid"),
                   ({}, "empty"),
                   ({"article_ids": ["11111111-1111-1111-1111-111111111111"] * 21}, "too many")):
    try:
        src_mod.resolve_sources(bad)
        check(f"rejects {label}", False)
    except src_mod.SourceError:
        check(f"rejects {label}", True)

print("saved")
from types import SimpleNamespace as NS
import json
SAVED = "22222222-2222-2222-2222-222222222222"
row = {"user_email": "owner@example.com", "article_uuid": SAVED, "title": "T",
       "highlights_json": json.dumps([{"text": "Live in love.", "comment": "for class"}, {"text": "Never said."}])}
found = NS(properties=row)
src_mod.get_client = lambda: NS(collections=NS(get=lambda _: NS(query=NS(
    fetch_object_by_id=lambda uid: found if str(uid) == SAVED else None))))
src_mod.get_full_article = lambda _: {"_id": SAVED, "title": "T", "content": PASSAGE["content"], "book": "Gita Vahini"}
mine = src_mod.resolve_sources({"saved_discourse_ids": [SAVED]}, "Owner@example.com")[0]
check("only highlights found in the text are quoted", mine["quotes"] == ["Live in love."] and mine["note"] == "for class")
try:
    src_mod.resolve_sources({"saved_discourse_ids": [SAVED]}, "someone@example.com")
    check("another person's saved discourse is refused", False)
except src_mod.SourceError as e:
    check("another person's saved discourse is refused", "not found" in str(e))

print()
print("FAILED: " + ", ".join(fails) if fails else "all passed")
_sys.exit(1 if fails else 0)
