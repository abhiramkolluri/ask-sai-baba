"""Load the Sai Rhythms library into NEW Weaviate collections beside the live ones.

  SairhythmsArticle   one talk or chapter (no vector)
  SairhythmsPassage   its passages, with the voyage-4-large vectors

Field names match Article/Passage, so the search code can switch by collection name.
Nothing here reads or writes Article, Passage or any user data. Ids are fixed, so a
rerun overwrites the same objects.

A talk that clearly matches one in the old library keeps that id, so saved discourses
and links still open it; every old id that maps to it is in `old_ids`, and the old
titles are in `search_titles` (searched, never shown).

Usage: venv/bin/python ingestion/load_sairhythms.py <library.jsonl.gz> <vectors.npz> <match.json> [--write]
Without --write it only checks and reports.
"""

import collections, gzip, json, os, re, sys

import numpy as np

ARTICLES, PASSAGES = "SairhythmsArticle", "SairhythmsPassage"


def accepted(best):
    """Same text, or enough shared text under nearly the same title."""
    return best[0] >= .3 or (best[0] >= .12 and best[1] > .75)


def old_ids(match):
    """new id -> [(shared text, title likeness, old id, old title)], best first."""
    out = collections.defaultdict(list)
    for old, m in match.items():
        if m["best"] and accepted(m["best"][0]):
            share, title, new = m["best"][0][:3]
            out[new].append((share, title, old, m["title"]))
    return {k: sorted(v, reverse=True) for k, v in out.items()}


# Prefaces and notes to the reader: before chapter 1, so not counted as one.
FRONT_MATTER = {"Preface", "Dear Reader", "Dear Seeker!", "A Word To The Reader", "The Inner Meaning", "This Book"}


def chapter_index(d):
    """0-based chapter or discourse number, as the book prints it. Front matter is
    negative, which keeps its place in the book and is never shown as a number."""
    if not d["number"]: return None
    if d["book"] == "Prema Vahini":   # the site joins its chapters in tens: Part 1, 2, 3a, 3b, 4…
        part = re.search(r"Part (\d)(b?)", d["title"])
        if not part: return -1
        n = int(part[1]) + (1 if part[2] or int(part[1]) > 3 else 0)
        return (n - 1) * 10
    front = {"Ramakatha Rasa Vahini, Vol 1": 2, "Ramakatha Rasa Vahini, Vol 2": 2}.get(d["book"])
    if front is None: front = int(d["book"] in OPENS_WITH_FRONT_MATTER)
    if d["number"] <= front:
        assert d["title"] in FRONT_MATTER or d["title"] == "The Answer", (d["book"], d["title"])
    return d["number"] - 1 - front


OPENS_WITH_FRONT_MATTER = {
    "Bhagavatha Vahini", "Dharma Vahini", "Dhyana Vahini", "Gita Vahini", "Prasnothara Vahini", "Sandeha Nivarini",
    "Sri Sathya Sai Vahini", "Sutra Vahini", "Upanishad Vahini", "Vidya Vahini"}


def objects(rows, match):
    olds, taken = old_ids(match), set()
    for r in rows:
        d, prior = r["discourse"], olds.get(r["discourse"]["id"], [])
        clear = [o for o in prior if o[0] >= .6]
        uid = clear[0][2] if clear else d["id"]
        assert uid not in taken, uid
        taken.add(uid)
        key = lambda t: re.sub(r"\W", "", t.lower())
        aliases = list({key(o[3]): o[3] for o in prior if o[3] and key(o[3]) != key(d["title"])}.values())
        shared = {
            "title": d["title"], "link": d["url"], "location": d["place"], "occasion": d["occasion"],
            "collection_name": d["collection"], "book": d["book"], "volume": d["volume"],
            "chapter_index": chapter_index(d), "year": d["year"],
            "search_titles": " | ".join(aliases), "tags": d["tags"],
        }
        shared = {k: v for k, v in shared.items() if v not in (None, "", [])}
        article = {**shared, "content": "\n\n".join(b["text"] for b in d["blocks"]), "date": d["date_text"],
                   "date_iso": d["date"] or "", "has_text": d["has_text"], "alternative": d["alternative"],
                   "old_ids": [o[2] for o in prior], "blocks_json": json.dumps(d["blocks"], ensure_ascii=False)}
        yield uid, article, [(p["id"], {**shared, "content": p["content"], "heading": p["heading"], "article_id": uid,
                                        "chunk_index": p["index"], "date_authored": d["date_text"]}) for p in r["passages"]]


def create(client):
    import weaviate.classes.config as wc
    T, P, F = wc.DataType, wc.Property, wc.Tokenization.FIELD
    shared = [P(name=n, data_type=T.TEXT) for n in ("title", "content", "location", "occasion", "collection_name", "search_titles")]
    shared += [P(name="link", data_type=T.TEXT, tokenization=F), P(name="book", data_type=T.TEXT, tokenization=F),
               P(name="tags", data_type=T.TEXT_ARRAY, tokenization=F)]
    shared += [P(name=n, data_type=T.INT) for n in ("volume", "chapter_index", "year")]
    plain = lambda n: P(name=n, data_type=T.TEXT, index_searchable=False, index_filterable=False)
    if not client.collections.exists(ARTICLES):
        client.collections.create(ARTICLES, vectorizer_config=wc.Configure.Vectorizer.none(), properties=shared + [
            P(name="date", data_type=T.TEXT), P(name="date_iso", data_type=T.TEXT, tokenization=F),
            P(name="has_text", data_type=T.BOOL), P(name="alternative", data_type=T.BOOL),
            P(name="old_ids", data_type=T.TEXT_ARRAY, tokenization=F), plain("blocks_json")])
    if not client.collections.exists(PASSAGES):
        client.collections.create(PASSAGES, vectorizer_config=wc.Configure.Vectorizer.none(), properties=shared + [
            P(name="heading", data_type=T.TEXT), P(name="article_id", data_type=T.TEXT, tokenization=F),
            P(name="chunk_index", data_type=T.INT), P(name="date_authored", data_type=T.TEXT)])


def main():
    rows = [json.loads(l) for l in gzip.open(sys.argv[1], "rt")]
    z = np.load(sys.argv[2]); vectors = dict(zip(z["ids"].tolist(), z["vectors"].astype(np.float32)))
    objs = list(objects(rows, json.load(open(sys.argv[3]))))
    passages = [p for _, _, ps in objs for p in ps]
    squash = lambda t: re.sub(r"\s+", " ", t)
    stray = sum(squash(p["content"]) not in squash(a["content"]) for _, a, ps in objs for _, p in ps)
    kept = sum(u != r["discourse"]["id"] for (u, _, _), r in zip(objs, rows))
    print(f"{len(objs)} talks ({kept} keep their old id, {sum(bool(a['old_ids']) for _, a, _ in objs)} linked to old ones), "
          f"{len(passages)} passages, {sum(i not in vectors for i, _ in passages)} without a vector, {stray} not found word for word in their talk")
    if "--write" not in sys.argv: return
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from weaviate_client import get_client
    client = get_client(); create(client)
    for name, items in ((ARTICLES, [(u, a, None) for u, a, _ in objs]), (PASSAGES, [(i, p, vectors[i].tolist()) for i, p in passages])):
        col = client.collections.get(name)
        with col.batch.fixed_size(batch_size=200, concurrent_requests=4) as batch:
            for uid, props, vector in items:
                batch.add_object(uuid=uid, properties=props, vector=vector)
        failed = col.batch.failed_objects
        print(name, "sent", len(items), "failed", len(failed), "stored", col.aggregate.over_all(total_count=True).total_count, flush=True)
        for f in failed[:3]: print("  ", f.message[:300])
    client.close()


if __name__ == "__main__":
    main()
