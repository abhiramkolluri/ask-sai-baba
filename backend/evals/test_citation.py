"""Citation-field unit tests — book/volume/chapter/date resolution, no network.

Run: venv/bin/python evals/test_citation.py
"""

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

from dotenv import load_dotenv; load_dotenv()

from search.citation import _SSS_INDEX, citation_fields
from search.ranking import aggregate_to_discourses

fails = []
def check(name, cond):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        fails.append(name)


CHRIST = {"link": "https://www.ssssahitya.org/discourses/1972/he-whom-christ-announced",
          "book": "Sathya Sai Speaks", "date_authored": "Dec 24, 1972"}

print("[1] resolution")
check("volume, number and date for an indexed discourse", citation_fields(CHRIST) == {
    "book": "Sathya Sai Speaks", "volume": 11, "chapter_index": 53, "date": "Dec 24, 1972"})
check("stored volume and number win over the index", citation_fields(
    {**CHRIST, "volume": 14, "chapter_index": 9})["volume"] == 14)
check("chapter 1 (index 0) survives", citation_fields({"chapter_index": 0})["chapter_index"] == 0)
check("unknown parts stay empty", citation_fields({"link": "x"}) == {
    "book": "", "volume": None, "chapter_index": None, "date": ""})

print("[2] index file")
check("volumes are 1-42", all(1 <= e.get("volume", 1) <= 42 for e in _SSS_INDEX.values()))
check("every entry says something", all("volume" in e or "date" in e for e in _SSS_INDEX.values()))

print("[3] fields reach the search result")
passage = {"_id": "p", "article_id": "a", "content": "text", "title": "t", "score": 1.0,
           "rerank_score": 1.0, **citation_fields(CHRIST)}
result = aggregate_to_discourses([passage], limit=5)[0]
check("aggregate_to_discourses keeps them",
      (result["volume"], result["chapter_index"], result["date"]) == (11, 53, "Dec 24, 1972"))

print(f"\n{'FAILED: ' + ', '.join(fails) if fails else 'All passed'}")
_sys.exit(1 if fails else 0)
