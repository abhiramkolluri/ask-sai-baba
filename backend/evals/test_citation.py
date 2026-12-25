"""Attribution, Collections and article reading, against the live Postgres library (read only).

Run: venv/bin/python evals/test_citation.py     (DATABASE_URL, DATABASE_CA, OPENAI_API_KEY, VOYAGE_API_KEY)
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv; load_dotenv()

import db
from search.citation import citation_fields
from search.collections_index import get_collections_index, known_topic, list_collection_chapters
from search.listing import build_article_filter, list_discourses
from search.retrieval import (build_passage_filter, fetch_passages_by_ids, get_full_article, phrase_in_text, search_exact,
                              search_passages, search_passages_keyword)

fails = []
def check(name, ok):
    print(("  PASS  " if ok else "  FAIL  ") + name)
    if not ok: fails.append(name)

check("unknown parts are None", citation_fields({}) == {"book": "", "volume": None, "chapter_index": None, "date": ""})
A = db.get_client().collections.get("Article")
rows = A.fetch_objects(return_properties=["title", "link", "book", "volume", "chapter_index", "collection_name"]).objects
check("every talk names its book and source", all(o.properties["book"] and ((o.properties["link"] or "").startswith("https://saispeaks.sathyasai.org/") or o.properties["book"] in ("SSIO Guidelines", "Nine Point Code of Conduct")) for o in rows))
sss = [o.properties for o in rows if o.properties["book"] == "Sathya Sai Speaks"]
check("every Sathya Sai Speaks talk has a volume and number", all(p["volume"] and p["chapter_index"] is not None for p in sss))
check("no Sahitya source left", not any("sahitya" in str(o.properties).lower() for o in rows))

index = get_collections_index()
volumes = index["sathya_sai_speaks_volumes"]
check("volumes 1 to 43", [v["volume"] for v in volumes] == list(range(1, 44)))
check("volume counts add up", sum(v["count"] for v in volumes) == len(sss))
counted = sum(e["count"] for k, s in index["sections"].items() if k != "sathya_sai_speaks" for e in s) + len(sss)
check("every talk is in one collection", counted == len(rows) == index["total"])
seven = list_collection_chapters("Sathya Sai Speaks", volume=7)
check("a volume lists its talks in order", len(seven) == volumes[6]["count"] and [c["chapter_index"] for c in seven] == sorted(c["chapter_index"] for c in seven))
check("volume filter with a range", len(A.fetch_objects(filters=build_article_filter({"book": "Sathya Sai Speaks", "volume": 7, "chapter_start": 1, "chapter_end": 5})).objects) == 5)
listed = list_discourses({"book": "Geeta Vahini", "chapter_start": 1, "chapter_end": 3})
check("an old spelling of a book still lists it", listed["book"] == "Gita Vahini" and [r["title"] for r in listed["results"]] == ["Chapter 1", "Chapter 2", "Chapter 3"])
prema = list_discourses({"book": "Prema Vahini", "chapter_start": 35, "chapter_end": 35})["results"]
check("a Prema Vahini chapter opens the part that holds it", [r["title"] for r in prema] == ["Prema Vahini - Part 3b"])
parts = [c["title"][-2:] for c in list_collection_chapters("Prema Vahini")[1:]]
check("Prema Vahini parts are in order", parts == [" 1", " 2", "3a", "3b", " 4", " 5", " 6"])
preface = list_collection_chapters("Gita Vahini")[0]
check("a preface comes first and has no number", preface["title"] == "Preface" and preface["chapter_index"] is None)
check("SSSIO texts are listed", [e["count"] for e in index["sections"]["sssio"]] == [11, 1])

topics = index["topics"]
top = topics[0]
on_topic = list_collection_chapters(topic=top["name"])
check("a topic lists exactly its talks", len(on_topic) == top["count"] and all(top["name"] in c["topics"] for c in on_topic))
check("topics are matched in any case, and only whole", known_topic(top["name"].upper()) == top["name"] and known_topic(top["name"][:-1]) is None)
inside = search_passages("God", 20, filters=build_passage_filter({"topic": top["name"]}))
check("a search inside a topic stays inside it", inside and {h["article_id"] for h in inside} <= {c["id"] for c in on_topic})
check("an unknown topic finds nothing", not search_passages("God", 5, filters=build_passage_filter({"topic": "no such topic"})))

hits = search_passages_keyword("karma", 10)
check("keyword search", len(hits) == 10 and all("karma" in (h["content"] + h["title"]).lower() for h in hits))
ids = [h["_id"] for h in hits[:3]]
check("passages by id", set(fetch_passages_by_ids(ids)) == set(ids))
check("exact phrase", all(phrase_in_text("wander fearlessly like a lion", r["content"]) for r in search_exact("wander fearlessly like a lion") or [{"content": ""}]))
moved = db.run("SELECT id::text, old_ids[1]::text AS old FROM articles WHERE cardinality(old_ids) > 1 AND old_ids[1] <> id LIMIT 1") or \
        db.run("SELECT id::text, old_ids[2]::text AS old FROM articles WHERE cardinality(old_ids) > 1 LIMIT 1")
check("an old id opens the talk it became", get_full_article(moved[0]["old"])["_id"] == moved[0]["id"])
kept = db.run("SELECT id::text FROM kept_articles LIMIT 1")
check("a saved talk that Sai Rhythms lacks still opens", all(get_full_article(k["id"])["content"] for k in kept))
from uuid import UUID
def is_id(v):
    try: return bool(UUID(v))
    except ValueError: return False
saved = {o.properties["article_uuid"] for c in ("SavedDiscourse", "GroupDiscourse") for o in db.get_client().collections.get(c).iterator()}
check("every discourse saved by id opens", all(A.fetch_object_by_id(u) for u in saved if is_id(u)))
check("an unknown id opens nothing", get_full_article("00000000-0000-0000-0000-000000000000") is None)
try: A.fetch_objects(filters=db.Filter.by_property("title; DROP TABLE x").equal("a")); check("unknown fields are refused", False)
except ValueError: check("unknown fields are refused", True)

print("\nall passed" if not fails else f"\n{len(fails)} FAILED"); sys.exit(bool(fails))
