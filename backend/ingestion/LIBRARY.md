# The library and its database

The library comes from SSSIO's Sai Rhythms (saispeaks.sathyasai.org), plus the SSIO Guidelines and
the Nine Point Code of Conduct: 2,272 texts in 22,368 passages. It lives in Postgres with pgvector.

**Building it**, in order:
1. `fetch_sairhythms.py` reads the site's volume PDFs and writes `library.jsonl.gz` (needs pymupdf).
2. `embed_sairhythms.py` embeds each passage (title, heading, text) with voyage-4-large.
3. `add_sssio_texts.py` adds the texts that are not on Sai Rhythms.
4. `load_postgres.py` replaces the library tables in one transaction.
5. `load_tags.py` adds Sai Rhythms' topic tags, which `fetch_sairhythms_tags.py` collects (one request every
   10 seconds, as the site asks). Run it again after step 4, which clears them.

**Search** is half meaning, half keywords (`search/pg_library.py`, `search/bm25.py`). Old titles are
searched but never shown. On 300 random-sentence searches the right talk came first 143 times, in the
top 10 247 times (the previous database: 134 and 240).

**Ids.** A talk that matches one in the previous library keeps its id, and others are in
`articles.old_ids`, so old links open. Texts that saved discourses and old chats link to but Sai
Rhythms lacks are in `kept_articles`: they open, but are never searched.

**App records** (accounts, chats, saved discourses, groups) are rows in `records`; see `db.py`.
`migrate_records.py` was the one-time copy from Weaviate. Do not run it again: it replaces every record.

**Backups.** `backup.py` saves `records` to a private bucket daily and keeps 30 days.
`python backup.py restore <file>` puts one back.
