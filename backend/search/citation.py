"""Where a discourse was published: book, volume, chapter and date.

Every result builder merges `citation_fields(...)` into its dict so all search
routes give the client the same attribution.
"""

from typing import Any, Dict

from db import Filter


UNNUMBERED = {"Prema Vahini", "Jnana Vahini", "Leela Kaivalya Vahini", "Unpublished Discourses"}


def _int(value):
    return int(value) if value is not None else None


def citation_fields(props: Dict[str, Any]) -> Dict[str, Any]:
    """Attribution for an article's or passage's fields. Unknown parts are None
    (or "" for text), never guessed. `chapter_index` is 0-based, and None for
    a preface or a book whose pieces are not its printed chapters."""
    number = _int(props.get("chapter_index"))
    if number is not None and (number < 0 or props.get("book") in UNNUMBERED):
        number = None
    return {
        "book": props.get("book") or "",
        "volume": _int(props.get("volume")),
        "chapter_index": number,
        "date": props.get("date") or props.get("date_authored") or "",
    }


def chapter_filters(book: str, start: int = None, end: int = None):
    """Conditions for a 1-based range of printed chapters or discourses."""
    if start is None and end is None:
        return []
    if book == "Prema Vahini" and start:   # ten chapters to a piece
        start = (start - 1) // 10 * 10 + 1
    found = [Filter.by_property("chapter_index").greater_or_equal((start or 1) - 1)]
    if end is not None:
        found.append(Filter.by_property("chapter_index").less_or_equal(end - 1))
    return found


def book_filter(book: str):
    return Filter.by_property("book").equal(book)
