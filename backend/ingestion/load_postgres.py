"""Load the Sai Rhythms library into Postgres (tables: articles, passages, vectors, words).

Replaces those tables' rows in one transaction: a failed load leaves the old ones.

Usage: DATABASE_URL=... DATABASE_CA=... venv/bin/python ingestion/load_postgres.py <library.jsonl.gz> <vectors.npz> <match.json>
"""

import gzip, json, os, sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
from load_sairhythms import objects
from search.bm25 import indexed_text, postings
from db import RECORD_SCHEMA, connect_args
from search.pg_library import SCHEMA

ARTICLE = ("title content link location occasion collection_name book volume chapter_index year date date_iso "
           "has_text alternative search_titles tags old_ids").split()


def main():
    import psycopg
    from psycopg.types.json import Jsonb
    rows = [json.loads(l) for l in gzip.open(sys.argv[1], "rt")]
    z = np.load(sys.argv[2]); vectors = dict(zip(z["ids"].tolist(), z["vectors"].astype(np.float32)))
    objs = list(objects(rows, json.load(open(sys.argv[3]))))
    passages = [p for _, _, ps in objs for p in ps]
    index = postings((n, indexed_text(p)) for n, (_, p) in enumerate(passages))
    with psycopg.connect(os.environ["DATABASE_URL"], **connect_args()) as c, c.cursor() as cur:
        cur.execute(SCHEMA + RECORD_SCHEMA)
        cur.execute("TRUNCATE words, vectors, passages, articles")
        with cur.copy(f"COPY articles (id, {', '.join(ARTICLE)}, blocks) FROM STDIN") as copy:
            for uid, a, _ in objs:
                copy.write_row([uid] + [a.get(k) for k in ARTICLE] + [Jsonb(json.loads(a["blocks_json"]))])
        with cur.copy("COPY passages (n, id, article_id, chunk_index, heading, content) FROM STDIN") as copy:
            for n, (pid, p) in enumerate(passages):
                copy.write_row([n, pid, p["article_id"], p["chunk_index"], p["heading"], p["content"]])
        with cur.copy("COPY vectors (n, embedding) FROM STDIN") as copy:
            for n, (pid, _) in enumerate(passages):
                copy.write_row([n, "[" + ",".join(f"{x:.6f}" for x in vectors[pid]) + "]"])
        with cur.copy("COPY words (word, passages, scores) FROM STDIN") as copy:
            for w, (ns, ss) in index.items(): copy.write_row([w, ns, ss])
        got = [cur.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("articles", "passages", "vectors", "words")]
        assert got == [len(objs), len(passages), len(passages), len(index)], got
    with psycopg.connect(os.environ["DATABASE_URL"], **connect_args(), autocommit=True) as c:
        c.execute("ANALYZE")
        print("loaded", got, "size", c.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0])


if __name__ == "__main__":
    main()
