"""The Sai Rhythms library in Postgres: its tables, and passage search over them."""

from functools import lru_cache

from db import article_column, condition, run
from .bm25 import words

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS articles (
    id uuid PRIMARY KEY, title text NOT NULL, content text NOT NULL, link text, location text, occasion text,
    collection_name text, book text, volume int, chapter_index int, year int, date text, date_iso text,
    has_text boolean, alternative boolean, search_titles text, tags text[], old_ids uuid[], blocks jsonb);
CREATE TABLE IF NOT EXISTS passages (
    n int PRIMARY KEY, id uuid UNIQUE NOT NULL, article_id uuid NOT NULL REFERENCES articles(id),
    chunk_index int, heading text, content text NOT NULL);
-- Apart from the text, half precision and never moved out of line, so a full scan stays in memory.
CREATE TABLE IF NOT EXISTS vectors (n int PRIMARY KEY REFERENCES passages(n), embedding halfvec(1024) NOT NULL);
ALTER TABLE vectors ALTER COLUMN embedding SET STORAGE PLAIN;
CREATE TABLE IF NOT EXISTS words (word text PRIMARY KEY, passages int[] NOT NULL, scores real[] NOT NULL);
-- Talks people saved from the old library that Sai Rhythms lacks: opened, never searched.
CREATE TABLE IF NOT EXISTS kept_articles (id uuid PRIMARY KEY, props jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS entities (
    id uuid PRIMARY KEY, name text NOT NULL, aliases text, summary text, entity_type text,
    canonical_article_ids text, in_corpus boolean, embedding halfvec(1024) NOT NULL);
CREATE INDEX IF NOT EXISTS passages_article ON passages (article_id);
CREATE INDEX IF NOT EXISTS articles_old_ids ON articles USING gin (old_ids);
CREATE INDEX IF NOT EXISTS articles_place ON articles (book, volume, chapter_index);
CREATE INDEX IF NOT EXISTS articles_year ON articles (year);
"""

ROW = ("p.id::text AS \"_id\", p.article_id::text, p.chunk_index, p.content, a.title, a.location, a.occasion, a.link, "
       "a.collection_name, a.date AS date_authored, a.book, a.volume, a.chapter_index, a.year")

# No approximate vector index: comparing all 22,000 passages is exact and quick, and
# stays exact when a filter leaves only a few talks.
SEARCH = """
WITH {allowed}
v AS (SELECT n, 1 - (embedding <=> %(vector)s::halfvec) AS s FROM vectors {only}
      ORDER BY embedding <=> %(vector)s::halfvec LIMIT %(k)s),
k AS (SELECT u.n, sum(u.s) AS s FROM words w, unnest(w.passages, w.scores) AS u(n, s) {only}
      WHERE w.word = ANY(%(words)s) GROUP BY u.n ORDER BY 2 DESC LIMIT %(k)s),
vn AS (SELECT n, (s - min(s) OVER ()) / nullif(max(s) OVER () - min(s) OVER (), 0) AS s FROM v),
kn AS (SELECT n, (s - min(s) OVER ()) / nullif(max(s) OVER () - min(s) OVER (), 0) AS s FROM k),
f AS (SELECT n, %(alpha)s * coalesce(vn.s, 0) + (1 - %(alpha)s) * coalesce(kn.s, 0) AS score
      FROM vn FULL JOIN kn USING (n) ORDER BY score DESC LIMIT %(limit)s)
SELECT """ + ROW + """, f.score
FROM f JOIN passages p USING (n) JOIN articles a ON a.id = p.article_id ORDER BY f.score DESC
"""

ALLOWED = "allowed AS MATERIALIZED (SELECT p.n FROM passages p JOIN articles a ON a.id = p.article_id WHERE {}),"
KEYWORD = """
WITH k AS (SELECT u.n, sum(u.s) AS score FROM words w, unnest(w.passages, w.scores) AS u(n, s)
           WHERE w.word = ANY(%(words)s) GROUP BY u.n)
SELECT {row}, k.score FROM k JOIN passages p USING (n) JOIN articles a ON a.id = p.article_id
WHERE {where} ORDER BY k.score DESC LIMIT %(limit)s
"""
CANDIDATES = 400   # from each of meaning and keywords, before they are combined


@lru_cache(maxsize=2000)
def embed_query(text):
    from .config import voyage_client
    r = voyage_client.embed([text], model="voyage-4-large", input_type="query", output_dimension=1024)
    return tuple(r.embeddings[0])


def vector_text(vector):
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def search_sql(where):
    return SEARCH.format(allowed=ALLOWED.format(where) if where else "", only="JOIN allowed USING (n)" if where else "")


def hybrid(query, limit, alpha, filters=None, vector=None):
    """Passages by meaning and keywords together, best first."""
    args = {}
    where = condition(filters, article_column, "a.id", args) if filters is not None else ""
    args.update(vector=vector_text(vector or embed_query(query)), words=list(set(words(query))), alpha=alpha,
                limit=limit, k=max(limit, CANDIDATES))
    return run(search_sql(where), args)


def keyword(query, limit, filters=None):
    args = {}
    where = condition(filters, article_column, "a.id", args)
    args.update(words=list(set(words(query))), limit=limit)
    return run(KEYWORD.format(row=ROW, where=where), args)


def by_ids(ids):
    return run(f"SELECT {ROW}, 0.0 AS score FROM passages p JOIN articles a ON a.id = p.article_id "
               "WHERE p.id = ANY(%s::uuid[])", (list(ids),))


def article_by_slug(slug):
    """A talk's id from the end of its Sai Rhythms address, or from its title written
    as an address. None unless one matches exactly."""
    rows = run("SELECT id FROM articles WHERE link LIKE '%%/discourse/' || %(s)s "
               "OR trim(both '-' from regexp_replace(lower(title), '[^a-z0-9]+', '-', 'g')) = %(s)s "
               "ORDER BY link LIKE '%%/discourse/' || %(s)s DESC LIMIT 1", {"s": slug.strip("-").lower()})
    return rows[0]["id"] if rows else None
