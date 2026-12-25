"""Keyword ranking (BM25) for Postgres, whose own ts_rank ignores how rare a word is.

The library only changes when it is reloaded, so each word's score in each passage is
worked out at load time. Postgres stores one row per word (passage numbers and their
scores); a search adds up the rows for the words in the question.

Titles and the old library's titles are indexed twice, in front of the text. On the 40
title questions, combined with vectors (first / top 10 / top 40): 18/32/34, against
10/32/35 for weighted separate fields and 15/32/36 for the database.
"""

import collections, math, re, unicodedata

K1, B = 1.2, 0.75


def words(text):
    text = unicodedata.normalize("NFKD", (text or "").replace("’", "'"))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.findall(r"[a-z0-9]+", text)


def indexed_text(passage):
    titles = " ".join(passage.get(k) or "" for k in ("title", "search_titles"))
    return f"{titles} {titles} {passage['content']}"


def postings(rows):
    """{word: ([passage number], [score])} for rows of (number, text)."""
    counts = [(number, collections.Counter(words(text))) for number, text in rows]
    lengths = [sum(c.values()) for _, c in counts]
    mean = sum(lengths) / max(1, len(lengths)) or 1
    hits = collections.defaultdict(list)
    for (number, count), length in zip(counts, lengths):
        for w, tf in count.items():
            hits[w].append((number, tf / (tf + K1 * (1 - B + B * length / mean))))
    n = len(counts)
    return {w: ([h[0] for h in hs], [math.log(1 + (n - len(hs) + .5) / (len(hs) + .5)) * h[1] for h in hs])
            for w, hs in hits.items()}
