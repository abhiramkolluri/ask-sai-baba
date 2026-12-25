"""Copy ASV's app records from Weaviate to Postgres. Weaviate is only read.

Copies every collection in db.RECORDS with its ids, plus the facts lookup (Entity,
re-embedded with the library's model) and the text of any talk people saved that Sai
Rhythms lacks. Highlights whose wording differs on Sai Rhythms are pointed at the same
passage there; the person's original text is kept beside it as `originalText`.

Safe to rerun: each run replaces what the last one copied, in one transaction. Do NOT
rerun once people are using the new database: --write refuses if it holds newer records,
unless --replace-trial says they are only trial data.

Usage: venv/bin/python ingestion/migrate_records.py [--write]     (WEAVIATE_*, DATABASE_*, VOYAGE_API_KEY)
"""

import collections, difflib, json, os, re, sys, uuid
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
from search.bm25 import words
from search.pg_library import vector_text

SKIP = {"PasswordResetToken"}   # they expire within the hour


def is_id(v):
    try: uuid.UUID(str(v)); return True
    except ValueError: return False


def relocate(quote, text):
    """The passage of `text` that says what `quote` says, or None."""
    if re.sub(r"\s+", " ", quote).strip() in re.sub(r"\s+", " ", text): return quote
    spans = [(m.start(), m.end()) for m in re.finditer(r"[A-Za-z0-9]+", text)]
    have, want = [text[a:b].lower() for a, b in spans], [w.lower() for w in re.findall(r"[A-Za-z0-9]+", quote)]
    if len(want) < 3: return None
    n, starts, vocabulary = len(want), collections.Counter(), collections.defaultdict(list)
    for i, w in enumerate(have): vocabulary[w].append(i)
    for j, w in enumerate(want):
        if len(vocabulary[w]) < 60:
            for i in vocabulary[w]: starts[max(0, i - j) // 4 * 4] += 1
    best = (0, None)
    for s, _ in starts.most_common(12):
        for a in range(max(0, s - 6), s + 7, 1):
            window = have[a:a + n]
            r = difflib.SequenceMatcher(None, want, window, autojunk=False).ratio()
            if r > best[0]: best = (r, a)
    if best[0] < .7: return None
    a, window = best[1], have[best[1]:best[1] + n + 8]
    blocks = [b for b in difflib.SequenceMatcher(None, want, window, autojunk=False).get_matching_blocks() if b.size]
    first, last = a + blocks[0].b, a + blocks[-1].b + blocks[-1].size - 1
    first = max(0, first - blocks[0].a); last = min(len(spans) - 1, last + (n - blocks[-1].a - blocks[-1].size))
    end = spans[last][1]
    while end < len(text) and text[end] in ".,;:!?”’\"')": end += 1
    return text[spans[first][0]:end]


def main():
    from weaviate_client import get_client
    old, write = get_client(), "--write" in sys.argv
    rows, report = {}, []
    for name in db.RECORDS:
        if name in SKIP or not old.collections.exists(name): continue
        items = []
        for o in old.collections.get(name).iterator():
            unknown = {k for k, v in o.properties.items() if v is not None} - set(db.FIELDS[name])
            assert not unknown, (name, unknown)
            items.append((str(o.uuid), {k: v for k, v in o.properties.items() if v is not None}))
        rows[name] = items

    # Saved and shared talks: which open, and where each highlight is now.
    articles, moved, keep = old.collections.get("Article"), collections.Counter(), {}
    texts = {}
    def current(uid):
        if uid not in texts:
            o = db.get_client().collections.get("Article").fetch_object_by_id(uid) if is_id(uid) else None
            # A text kept by an earlier run is not on Sai Rhythms, and must be kept again.
            kept = o and db.run("SELECT 1 FROM kept_articles WHERE id = %s", (str(o.uuid),))
            texts[uid] = o.properties if o and not kept else None
        return texts[uid]
    for name in ("SavedDiscourse", "GroupDiscourse"):
        for _, p in rows.get(name, []):
            uid = p.get("article_uuid", "")
            if not is_id(uid):   # an old address: the talk of exactly that title
                plain = "regexp_replace(lower({}), '[^a-z0-9]', '', 'g')"
                found = db.run(f"SELECT id::text FROM articles WHERE {plain.format('title')} = {plain.format('%s')}",
                               (re.sub(r'\s+of\s+".*"$', "", p.get("title", "")),))
                assert len(found) == 1, (p.get("title"), found)
                uid = p["article_uuid"] = found[0]["id"]; moved[f"{name}: address replaced by id"] += 1
            if current(uid): moved[f"{name}: on Sai Rhythms"] += 1
            else:
                o = articles.query.fetch_object_by_id(uid)
                moved[f"{name}: " + ("kept from the old library" if o else "gone from both")] += 1
                if o: keep[uid] = {k: o.properties.get(k) for k in db.ARTICLE_FIELDS}
    talk_of = {i: p.get("article_uuid") for i, p in rows.get("GroupDiscourse", [])}
    def place(text, uid):
        article = current(uid) if is_id(uid) else None
        if not article or not text: return text, "left as it was"
        new = relocate(text, article["content"])
        return (text, "not found in the new text") if new is None else (new, "same words" if new == text else "moved to the new wording")
    unplaced = []
    for _, p in rows.get("SavedDiscourse", []):
        marks = json.loads(p.get("highlights_json") or "[]") or []
        for h in marks:
            if not isinstance(h, dict) or not h.get("text"): continue
            new, how = place(h["text"], p.get("article_uuid")); moved["highlight: " + how] += 1
            if how.startswith("moved"): h["originalText"], h["text"] = h["text"], new
            if how.startswith("not"): unplaced.append((p.get("title", "")[:50], len(h["text"])))
        if marks: p["highlights_json"] = json.dumps(marks)
    for _, p in rows.get("GroupAnnotation", []):
        p["text"], how = place(p.get("text"), talk_of.get(p.get("group_discourse_id"))); moved["group note: " + how] += 1

    entities = [(str(o.uuid), o.properties) for o in old.collections.get("Entity").iterator()]
    print({k: len(v) for k, v in rows.items()}, "entities", len(entities)); print(json.dumps(moved, indent=1)); print("highlights not placed:", unplaced)
    old.close()
    if not write: return

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import voyageai, embed_sairhythms as E
    ledger = E.Ledger(os.environ["EMBEDDING_LEDGER"]); client = voyageai.Client(); vectors = []
    text = ["\n".join(filter(None, (p.get("name"), p.get("aliases"), p.get("summary")))) for _, p in entities]
    for i in range(0, len(text), 200):
        ledger.check(sum(len(t) for t in text[i:i + 200]) // 3)
        r = E.embed(client, text[i:i + 200], "document"); ledger.add(r.total_tokens); vectors += r.embeddings
    with db.pool().connection() as c, c.cursor() as cur:
        newest = max((v for items in rows.values() for _, p in items for v in p.values() if isinstance(v, datetime)), default=None)
        there = cur.execute("SELECT max(greatest(props->>'created_at', props->>'last_updated', props->>'saved_at')::timestamptz) AS t FROM records").fetchone()["t"]
        if there and newest and there > newest and "--replace-trial" not in sys.argv: sys.exit(f"refusing: Postgres has records newer ({there}) than Weaviate ({newest})")
        cur.execute("DELETE FROM records"); cur.execute("TRUNCATE entities, kept_articles")
        cur.executemany("INSERT INTO records (collection, id, props) VALUES (%s, %s, %s::jsonb)",
                        [(n, i, db.get_client().collections.get(n)._encode(p)) for n, items in rows.items() for i, p in items])
        cur.executemany("INSERT INTO kept_articles (id, props) VALUES (%s, %s::jsonb)", [(i, json.dumps(p)) for i, p in keep.items()])
        cur.executemany("INSERT INTO entities VALUES (%s, %s, %s, %s, %s, %s, %s, %s::halfvec)",
                        [(i, *(p.get(k) for k in ("name", "aliases", "summary", "entity_type", "canonical_article_ids", "in_corpus")), vector_text(v))
                         for (i, p), v in zip(entities, vectors)])
    bad = 0
    for n, items in rows.items():
        got = {str(o.uuid): o.properties for o in db.get_client().collections.get(n).fetch_objects().objects}
        same = len(got) == len(items) and all({k: v for k, v in got[i].items() if v is not None} == {
            k: v.replace("\x00", "") if isinstance(v, str) else v for k, v in p.items()} for i, p in items)
        bad += not same; print("  ", n, len(items), "identical" if same else "DIFFERENT")
    print("DONE" if not bad else f"PROBLEM in {bad} collections")


if __name__ == "__main__":
    main()
