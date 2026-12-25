"""The Collections browsing index: the library grouped the way readers browse it.

``get_collections_index`` groups every talk into the Vahinis, Sathya Sai Speaks by
volume and by year, and Summer Showers by year. ``list_collection_chapters`` returns
one collection in reading order, without the text, which the reader page fetches.
The index is cached per process for ``CATALOG_TTL_SECONDS`` and served stale over an
error. (Named to avoid shadowing the stdlib ``collections``.)
"""

import logging
import re
import time
from typing import Any, Dict, List, Optional

from metadata_norm import UNPUBLISHED_BOOK

from .config import CATALOG_TTL_SECONDS
from .catalog import VAHINI_BOOKS
from .citation import citation_fields
from .listing import build_article_filter

SSS_BOOK = "Sathya Sai Speaks"
SERIES_BOOKS = frozenset({"Summer Showers"})
SSSIO_BOOKS = frozenset({"SSIO Guidelines", "Nine Point Code of Conduct"})
_VAHINI_SET = frozenset(VAHINI_BOOKS)

_cache = {"index": None, "ts": 0.0}


def _year(props: Dict[str, Any], cite: Dict[str, Any]) -> Optional[int]:
    """The year of the date shown, which the volume index may have recovered or
    corrected, else the stored year."""
    from metadata_norm import extract_year

    year = extract_year(cite["date"]) if cite["date"] else None
    if year is None and props.get("year") is not None:
        year = int(props["year"])
    return year


def _slug(*parts) -> str:
    joined = " ".join(str(p) for p in parts if p is not None)
    return re.sub(r"[^a-z0-9]+", "-", joined.lower()).strip("-")


def _build_index() -> Dict[str, Any]:
    from db import get_client

    client = get_client()
    articles = client.collections.get("Article")

    vahinis: Dict[str, int] = {}
    sss_years: Dict[int, int] = {}
    sss_undated = 0
    unpublished = 0
    sssio: Dict[str, int] = {}
    sss_volumes: Dict[int, List[Optional[int]]] = {}  # volume -> each discourse's year
    series: Dict[tuple, int] = {}  # (book, year) -> count
    topics: Dict[str, int] = {}
    strays = 0
    total = 0

    for obj in articles.iterator(return_properties=["book", "volume", "year", "date", "link", "tags"]):
        props = obj.properties or {}
        book = (props.get("book") or "").strip()
        total += 1
        for tag in props.get("tags") or []:
            topics[tag] = topics.get(tag, 0) + 1
        if book in _VAHINI_SET:
            vahinis[book] = vahinis.get(book, 0) + 1
        elif book == SSS_BOOK:
            # Browsed by volume or by year; undated ones get their own entry.
            cite = citation_fields(props)
            if cite["volume"] is None:
                continue
            year = _year(props, cite)
            sss_volumes.setdefault(cite["volume"], []).append(year)
            if year is None:
                sss_undated += 1
            else:
                sss_years[int(year)] = sss_years.get(int(year), 0) + 1
        elif book == UNPUBLISHED_BOOK:
            unpublished += 1
        elif book in SSSIO_BOOKS:
            sssio[book] = sssio.get(book, 0) + 1
        elif book in SERIES_BOOKS:
            year = props.get("year")
            if year is None:
                strays += 1
                continue
            key = (book, int(year))
            series[key] = series.get(key, 0) + 1
        else:
            strays += 1

    if strays:
        logging.warning(f"collections index: {strays} articles excluded (unknown book or missing volume/year)")

    sss_entries = [
        {"key": _slug("sss", year), "title": f"Sathya Sai Speaks {year}",
         "book": SSS_BOOK, "year": year, "count": count}
        for year, count in sorted(sss_years.items())
    ]
    if sss_undated:
        sss_entries.append(
            {"key": "sss-undated", "title": "Sathya Sai Speaks — Undated",
             "book": SSS_BOOK, "undated": True, "count": sss_undated}
        )

    volume_entries = []
    for volume, years in sorted(sss_volumes.items()):
        known = [y for y in years if y is not None]
        volume_entries.append({
            "key": f"sss-vol-{volume}", "title": f"{SSS_BOOK}, Volume {volume}",
            "book": SSS_BOOK, "volume": volume, "count": len(years),
            "year_start": min(known, default=None), "year_end": max(known, default=None),
        })

    return {
        # Beside `sections`, not in it, so a client that lists every section
        # does not show each discourse's volume and year as separate books.
        "sathya_sai_speaks_volumes": volume_entries,
        # Sai Rhythms' own topic tags, the most used first. A talk can have several.
        "topics": [{"name": name, "count": count}
                   for name, count in sorted(topics.items(), key=lambda t: (-t[1], t[0].lower()))],
        "sections": {
            "vahinis": [
                {"key": _slug(book), "title": book, "book": book, "count": count}
                for book, count in sorted(vahinis.items())
            ],
            "sathya_sai_speaks": sss_entries,
            "series": [
                {"key": _slug(book, year), "title": f"{book} {year}",
                 "book": book, "year": year, "count": count}
                for (book, year), count in sorted(series.items())
            ],
            "unpublished": (
                [{"key": _slug(UNPUBLISHED_BOOK), "title": UNPUBLISHED_BOOK,
                  "book": UNPUBLISHED_BOOK, "count": unpublished}]
                if unpublished else []
            ),
            "sssio": [{"key": _slug(book), "title": book, "book": book, "count": count}
                      for book, count in sorted(sssio.items(), reverse=True)],
            "chinna_katha": [],   # not on Sai Rhythms; kept for older clients
        },
        "total": total,
    }


def get_collections_index(force: bool = False) -> Dict[str, Any]:
    """The cached grouped index, refreshed at most every CATALOG_TTL_SECONDS.
    Serves a stale cache over an error; raises only when there has never been
    a successful build (the endpoint turns that into a 503)."""
    now = time.time()
    if not force and _cache["index"] is not None and now - _cache["ts"] < CATALOG_TTL_SECONDS:
        return _cache["index"]
    try:
        index = _build_index()
        _cache["index"] = index
        _cache["ts"] = now
        return index
    except Exception as e:
        if _cache["index"] is not None:
            logging.error(f"collections index refresh failed ({e}); serving stale cache")
            return _cache["index"]
        raise


def known_topic(name) -> Optional[str]:
    """A topic as the library spells it, or None."""
    wanted = str(name or "").strip().lower()
    return next((t["name"] for t in get_collections_index()["topics"] if t["name"].lower() == wanted), None)


# One fetch covers the whole corpus with headroom — needed both for the
# no-book search-index path and for Sathya Sai Speaks (500+ rows even for a
# single facet like "undated"); per-collection queries just return fewer rows.
_FETCH_LIMIT = 5000


def _volume_order(chapters: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One volume in its published order: by discourse number, with unnumbered
    discourses placed by date. Volume 32 restarts at 1 halfway, so a volume
    whose numbers repeat months apart goes by date instead."""
    from metadata_norm import date_sort_key

    unknown = date_sort_key("")
    dated = sorted((c["chapter_index"], date_sort_key(c["date"])) for c in chapters
                   if c["date"] and c["chapter_index"] is not None)
    # One or two such repeats are only a wrong date in the source.
    restarts = sum(a[0] == b[0] and abs((b[1][0] - a[1][0]) * 12 + b[1][1] - a[1][1]) > 1
                   for a, b in zip(dated, dated[1:])) >= 3

    def key(c):
        when, number = date_sort_key(c["date"]), c["chapter_index"]
        if restarts:
            if when == unknown and number is not None:
                when = max((d for n, d in dated if n <= number), default=(0, 0, 0))
            return (when, number if number is not None else 10**6, c["title"])
        if number is None:
            number = 10**6 if when == unknown else max((n for n, d in dated if d <= when), default=-1)
            return (number, 1, when, c["title"])
        return (number, 0, when, c["title"])

    return sorted(chapters, key=key)


def list_collection_chapters(book: Optional[str] = None, volume: Optional[int] = None,
                             year: Optional[int] = None,
                             undated: bool = False, topic: Optional[str] = None) -> List[Dict[str, Any]]:
    """Discourses in reading order — metadata only, no content.

    With `book`, one collection's chapters; with `topic`, the talks Sai Rhythms
    gives that tag, from every collection; with neither, the entire corpus
    (lean rows powering the Collections search bar client-side). `undated`
    keeps only rows with no year — the database can't filter on null without
    null-indexing, so the book's rows are fetched and filtered in Python
    (the "Undated" card in the SSS section). Sorted in Python rather than by
    the database: `chapter_index` can be absent on some series articles (falls
    back to date order), and the server can't sort on a property some
    objects lack.

    A Sathya Sai Speaks volume or year is also picked out in Python, because
    many volumes and some dates are known only to the citation index. As in
    the index, its discourses in no published volume are left out.
    """
    from db import get_client
    from metadata_norm import date_sort_key

    filters: Dict[str, Any] = {}
    if book:
        filters["book"] = book
    if topic:
        filters["topic"] = topic
    in_python = book == SSS_BOOK
    if volume is not None and not in_python:
        filters["volume"] = volume
    if year is not None and not in_python:
        filters["year_start"] = filters["year_end"] = year

    client = get_client()
    articles = client.collections.get("Article")
    response = articles.query.fetch_objects(
        filters=build_article_filter(filters),
        limit=_FETCH_LIMIT,
        return_properties=["title", "date", "occasion", "location",
                           "chapter_index", "collection_name",
                           "book", "volume", "year", "link", "tags"],
    )

    def sort_key(obj):
        props = obj.properties or {}
        ch = props.get("chapter_index")
        return (props.get("book") or "",
                int(props.get("volume") or 0),
                int(props.get("year") or 0),
                int(ch) if ch is not None else 10**6,
                date_sort_key(props.get("date", "") or ""), props.get("title") or "")

    objects = response.objects
    if undated and not in_python:
        objects = [o for o in objects if (o.properties or {}).get("year") is None]

    chapters = []
    for obj in sorted(objects, key=sort_key):
        props = obj.properties or {}
        cite = citation_fields(props)
        if cite["book"] == SSS_BOOK and cite["volume"] is None:
            continue
        chapters.append({
            "id": str(obj.uuid),
            "title": props.get("title", ""),
            "occasion": props.get("occasion", "") or "",
            "location": props.get("location", "") or "",
            "collection": props.get("collection_name", "") or "",
            "year": _year(props, cite),
            "topics": props.get("tags") or [],
            **cite,
        })
    if not in_python:
        return chapters
    chapters = [c for c in chapters if c["book"] == book]
    if undated:
        chapters = [c for c in chapters if c["year"] is None]
    if year is not None:
        chapters = sorted((c for c in chapters if c["year"] == year),
                          key=lambda c: date_sort_key(c["date"]))
    if volume is not None:
        chapters = _volume_order([c for c in chapters if c["volume"] == volume])
    return chapters
