"""The attribution line under a quote, shared by the PowerPoint and Word files, worded
like the citation on the site: "“Title”, Sathya Sai Speaks, Volume 14, Discourse 10 (Nov 21, 1980)"."""

from typing import Any, Dict


def format_attribution(src: Dict[str, Any]) -> str:
    title, volume, number = (src.get("title") or "").strip(), src.get("volume"), src.get("chapter_index")
    book = (src.get("book") or src.get("collection") or "").strip()
    chapter = f"{'Discourse' if volume else 'Chapter'} {number + 1}" if number is not None else ""
    # Many Vahini chapters are titled only "Chapter 3", and some books are one text.
    named = f"“{title}”" if title and title not in (book, chapter) else ""
    line = ", ".join(p for p in (named, book, f"Volume {volume}" if volume else "", chapter) if p)
    when = (src.get("date") or "").strip() or (str(src["year"]) if src.get("year") else "")
    return f"{line} ({when})" if line and when else line or when or "Sathya Sai Baba"
