"""Put Sai Rhythms' topic tags on the library's talks (articles.tags).

Run after fetch_sairhythms_tags.py, and again after load_postgres.py, which replaces the
articles. Talks whose tags did not change are not written.

Usage: DATABASE_URL=... DATABASE_CA=... venv/bin/python ingestion/load_tags.py <tags.json> [--write]
"""

import json, os, sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import pool, run

SITE = "https://saispeaks.sathyasai.org"
# Shown as people would say them. Two spellings of one tag become one.
NAMES = {"SSE": "Sai Spiritual Education", "ehv": "Education in Human Values", "sairam": "Sai Ram", "sai ram": "Sai Ram"}


def display(tag):
    return NAMES.get(tag) or tag[:1].upper() + tag[1:]


def main():
    found = json.load(open(sys.argv[1]))["tags"]
    wanted = defaultdict(set)
    for tag, talks in found.items():
        for path in talks: wanted[SITE + path].add(display(tag))
    rows = run("SELECT id::text, link, tags FROM articles")
    links = {r["link"] for r in rows}
    changes = [(sorted(wanted[r["link"]], key=str.lower), r["id"]) for r in rows
               if r["link"] in wanted and set(r["tags"] or []) != wanted[r["link"]]]
    print(len(found), "tags;", sum(r["link"] in wanted for r in rows), "of", len(rows), "talks have one;",
          len(set(wanted) - links), "tagged pages are not in the library (mostly short extracts);", len(changes), "to change")
    if "--write" not in sys.argv: return print("nothing written; add --write")
    with pool().connection() as c, c.cursor() as cur:
        cur.executemany("UPDATE articles SET tags = %s WHERE id = %s", changes)
    print("written")


if __name__ == "__main__":
    main()
