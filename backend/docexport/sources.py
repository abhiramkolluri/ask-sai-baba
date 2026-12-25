"""Resolve a client's source spec into normalized Source dicts read from the library.

The client never supplies quote text that we trust. It names *which* passages,
articles or saved discourses to use, plus an optional quote it saw on screen;
every quote is re-located verbatim (search/ranking.py::_locate_verbatim) in the
text we just fetched, and dropped if it is not there.

Spec shape (any combination, capped at MAX_SOURCES total):

    {
      "search_results": [{"_id": <article uuid>, "passage_id": <uuid>,
                          "best_sentence": <quote shown in the UI>}, ...],
      "article_ids":    [<article uuid>, ...],
      "saved_discourse_ids": [<SavedDiscourse uuid>, ...]   # needs user_email
    }

Source ids are stable, short and positional ("s1", "s2", ...) in spec order, so
an outline produced against a spec can be rendered against the same spec later.
"""

import json
import logging
import re
import uuid as _uuid
from typing import Any, Dict, List, Optional

from db import get_client
from search.retrieval import fetch_passages_by_ids, get_full_article
from search.ranking import _locate_verbatim

MAX_SOURCES = 20
# A fallback excerpt (when no verified quote exists) is cut from the passage at a
# sentence boundary, so it is still verbatim text — just not grader-selected.
_EXCERPT_CHARS = 420
_MAX_HIGHLIGHTS_PER_DISCOURSE = 4


class SourceError(ValueError):
    """Bad or unauthorized source spec — maps to a 4xx."""


def _is_uuid(v) -> bool:
    try:
        _uuid.UUID(str(v))
        return True
    except (ValueError, TypeError):
        return False


def _excerpt(text: str, limit: int = _EXCERPT_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Last sentence end inside the window; else last whitespace.
    m = None
    for m in re.finditer(r"[.!?][\"'”’)]?\s", cut):
        pass
    if m and m.end() > limit * 0.4:
        return cut[:m.end()].strip()
    return cut.rsplit(None, 1)[0].strip() + "…"


def _base(article: Optional[Dict[str, Any]], passage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    a = article or {}
    p = passage or {}
    return {
        "article_id": a.get("_id") or p.get("article_id") or "",
        "passage_id": p.get("_id") or "",
        "title": a.get("title") or p.get("title") or "",
        "book": a.get("book") or p.get("book") or "",
        "volume": a.get("volume") if a.get("volume") is not None else p.get("volume"),
        "chapter_index": (a.get("chapter_index") if a.get("chapter_index") is not None
                          else p.get("chapter_index")),
        "year": a.get("year") if a.get("year") is not None else p.get("year"),
        "date": a.get("date") or p.get("date") or p.get("date_authored") or "",
        "location": a.get("location") or p.get("location") or "",
        "occasion": a.get("occasion") or p.get("occasion") or "",
        "link": a.get("link") or p.get("link") or "",
        "collection": a.get("collection") or p.get("collection_name") or "",
    }


def _quotes_from(candidates: List[str], text: str) -> List[str]:
    out = []
    for c in candidates:
        exact = _locate_verbatim(c, text)
        if exact and exact not in out:
            out.append(exact)
    return out


def _from_search_result(item: Dict[str, Any], passages: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    passage = passages.get(item.get("passage_id") or "")
    article = None
    if passage is None:
        if not _is_uuid(item.get("_id")):
            return None
        article = get_full_article(str(item["_id"]))
        if not article:
            return None
    text = (passage or {}).get("content") or (article or {}).get("content") or ""
    quotes = _quotes_from([item.get("best_sentence") or ""], text)
    src = _base(article, passage)
    src.update({
        "quotes": quotes or [_excerpt(text)],
        "quote_verified": bool(quotes),
        "context": _excerpt(text, 1200),
        "note": "",
    })
    return src


def _from_article(article_id: str) -> Optional[Dict[str, Any]]:
    article = get_full_article(article_id)
    if not article:
        return None
    src = _base(article, None)
    src.update({
        "quotes": [_excerpt(article.get("content", ""))],
        "quote_verified": False,
        "context": _excerpt(article.get("content", ""), 1500),
        "note": "",
    })
    return src


def _from_saved(saved_id: str, user_email: str) -> Optional[Dict[str, Any]]:
    client = get_client()
    saved_col = client.collections.get("SavedDiscourse")
    obj = saved_col.query.fetch_object_by_id(_uuid.UUID(saved_id))
    # Same ownership rule as the /saved-discourses routes: someone else's row is
    # indistinguishable from a missing one.
    if not obj or (obj.properties.get("user_email") or "").lower() != user_email.lower():
        raise SourceError(f"Saved discourse not found: {saved_id}")
    props = obj.properties
    ref = str(props.get("article_uuid") or "")
    # An id, or in older rows the title written as an address; either way an exact match.
    article = get_full_article(ref) if ref and not ref.startswith("saved-") else None
    text = (article or {}).get("content") or props.get("content_preview") or ""

    try:
        highlights = json.loads(props.get("highlights_json") or "[]") or []
    except (json.JSONDecodeError, TypeError):
        highlights = []
    highlights = [h for h in highlights if isinstance(h, dict) and h.get("text")]
    quotes = _quotes_from([h["text"] for h in highlights], text)[:_MAX_HIGHLIGHTS_PER_DISCOURSE]
    # The user's own comments on their highlights — their notes, not Swami's
    # words, so they only ever reach speaker notes / the outline prompt.
    notes = [h["comment"].strip() for h in highlights
             if isinstance(h.get("comment"), str) and h["comment"].strip()]

    src = _base(article, None)
    if not article:
        src.update({"title": props.get("title", ""), "link": props.get("link", ""),
                    "collection": props.get("collection_name", "")})
    src.update({
        "quotes": quotes or [_excerpt(text)],
        # Highlights are verbatim selections from the article; an excerpt is
        # verbatim too, but neither is grader-selected — flag only highlights.
        "quote_verified": bool(quotes),
        "context": _excerpt(text, 1500),
        "note": " | ".join(notes)[:600],
    })
    return src


def resolve_sources(spec: Any, user_email: Optional[str] = None) -> List[Dict[str, Any]]:
    if not isinstance(spec, dict):
        raise SourceError("'sources' must be an object")

    results = spec.get("search_results") or []
    article_ids = spec.get("article_ids") or []
    saved_ids = spec.get("saved_discourse_ids") or []
    if not all(isinstance(x, list) for x in (results, article_ids, saved_ids)):
        raise SourceError("source lists must be arrays")
    results = [r for r in results if isinstance(r, dict)]
    if saved_ids and not user_email:
        raise SourceError("saved_discourse_ids require a signed-in user")
    for sid in list(article_ids) + list(saved_ids):
        if not _is_uuid(sid):
            raise SourceError(f"Invalid id: {sid!r}")
    if len(results) + len(article_ids) + len(saved_ids) > MAX_SOURCES:
        raise SourceError(f"At most {MAX_SOURCES} sources per export")
    if not (results or article_ids or saved_ids):
        raise SourceError("No sources given")

    passage_ids = [r["passage_id"] for r in results if _is_uuid(r.get("passage_id"))]
    passages = fetch_passages_by_ids(passage_ids) if passage_ids else {}

    out: List[Dict[str, Any]] = []
    for r in results:
        s = _from_search_result(r, passages)
        if s:
            out.append(s)
    for aid in article_ids:
        s = _from_article(str(aid))
        if s:
            out.append(s)
    for sid in saved_ids:
        s = _from_saved(str(sid), user_email)
        if s:
            out.append(s)

    if not out:
        raise SourceError("None of the given sources could be found")
    for i, s in enumerate(out, 1):
        s["id"] = f"s{i}"
    logging.info("docexport: resolved %d/%d sources", len(out),
                 len(results) + len(article_ids) + len(saved_ids))
    return out
