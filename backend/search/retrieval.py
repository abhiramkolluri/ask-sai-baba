"""Stage 2 of the pipeline — read from the database and fuse ranked lists.

Everything that actually *fetches* from the vector store lives here: the hybrid
(keywords + meaning) passage search that feeds the pipeline, the legacy ``Article``
near_text/exact-match helpers, single-article fetch for the blog view, the OpenAI
embedding helper, the store-health check, and the Reciprocal Rank Fusion used to
merge per-facet result lists.

Reranking, grading, and aggregation happen *downstream* in ``ranking.py`` — this
module only reads and fuses; it does not judge relevance.

NOTE on ``HYBRID_ALPHA``: it is imported into this module's namespace and read by
``search_passages`` at call time. The ``eval_transliteration.py`` tuning harness
sweeps alpha by patching ``retrieval.HYBRID_ALPHA`` — that is the binding this
function actually reads.
"""

import re
import logging
from typing import List, Dict, Any

from db import Filter, get_client
from . import pg_library

from .citation import book_filter, citation_fields, chapter_filters
from .config import (openai_client, HYBRID_ALPHA, PASSAGE_OVERFETCH, EXCLUDED_COLLECTIONS,
                     DATABASE_RETRY_ATTEMPTS, KEYWORD_OVERFETCH)
from .resilience import with_retries


# ===========================================================================
# Store health & embeddings
# ===========================================================================

def check_vector_store_health():
    """Whether the database answers and holds passages."""
    try:
        return bool(pg_library.run("SELECT 1 FROM vectors LIMIT 1"))
    except Exception as e:
        logging.error(f"Database health check failed: {e}")
        return False


# ===========================================================================
# Hybrid passage search & rank fusion
# ===========================================================================

def _passage_filters(occasion: str = None, metadata_filter=None):
    """Build the database filter for passage search.

    Always excludes EXCLUDED_COLLECTIONS (administrative documents, not
    discourses). When `occasion` is given (from the planner's occasion routing,
    e.g. "Dasara"), additionally restrict to passages whose occasion metadata
    contains it — wildcards make "Summer Course" match the corpus's longer
    "Summer Course in Indian Culture and Spirituality".

    `metadata_filter` is an already-composed Filter from build_passage_filter
    (book / volume / chapter / year / location / occasion). It is ANDed in
    rather than replacing anything: the collection exclusions are a correctness
    invariant, not a preference, and must survive every structured filter.
    """
    combined = None
    for name in EXCLUDED_COLLECTIONS:
        f = Filter.by_property("collection_name").not_equal(name)
        combined = f if combined is None else combined & f
    if occasion:
        f = Filter.by_property("occasion").like(f"*{occasion.lower()}*")
        combined = f if combined is None else combined & f
    if metadata_filter is not None:
        combined = metadata_filter if combined is None else combined & metadata_filter
    return combined


def build_passage_filter(filters: Dict[str, Any]):
    """Compose a database Filter from the router's validated `filters` dict, or
    None when there is nothing to filter on.

    Reads the normalized metadata backfilled by the ingestion scripts:
    `book` is FIELD-tokenized so equality is whole-name exact; `chapter_index`
    is stored 0-based while the router speaks 1-based chapters (converted here);
    location/occasion match word tokens case-insensitively, which tolerates
    the corpus's messy values ('Brindavan, KA', 'Dasara, Vijayadasami').
    """
    if not filters:
        return None
    clauses = []
    if filters.get("book"):
        clauses.append(book_filter(filters["book"]))
    if filters.get("volume") is not None:
        clauses.append(Filter.by_property("volume").equal(filters["volume"]))
    clauses += chapter_filters(filters.get("book"), filters.get("chapter_start"), filters.get("chapter_end"))
    if filters.get("year_start") is not None:
        clauses.append(Filter.by_property("year").greater_or_equal(filters["year_start"]))
    if filters.get("year_end") is not None:
        clauses.append(Filter.by_property("year").less_or_equal(filters["year_end"]))
    for prop in ("location", "occasion"):
        if filters.get(prop):
            clauses.append(Filter.by_property(prop).contains_all(filters[prop].split()))
    if filters.get("topic"):
        clauses.append(Filter.by_property("tags").has(filters["topic"]))
    if not clauses:
        return None
    combined = clauses[0]
    for clause in clauses[1:]:
        combined = combined & clause
    return combined


def search_passages(query: str, overfetch: int = PASSAGE_OVERFETCH, occasion: str = None,
                    filters=None) -> List[Dict[str, Any]]:
    """Hybrid (BM25 + vector) search over the Passage collection.

    The query is expected to be already prepared (glossed/distilled) by
    `plan_queries`; this function does not re-expand it. `occasion` optionally
    restricts results to a given occasion/festival via metadata filter, and
    `filters` is an optional composed Filter (see build_passage_filter) that
    constrains the candidate set by book/chapter/year/location metadata.

    Transient the database connection failures are retried; if they persist this
    raises ``PipelineServiceError`` rather than returning ``[]`` — an empty list
    means "the corpus had no matches", a raised error means "we couldn't reach
    the search service", and the two must not be conflated (a blip previously
    surfaced to users as a false "no discourses found").
    """
    def _query():
        return [_passage_row(r) for r in pg_library.hybrid(query, overfetch, HYBRID_ALPHA, _passage_filters(occasion, filters))]

    # Raises PipelineServiceError when retries are exhausted; the caller
    # (search_browse) distinguishes this from a genuinely empty result.
    return with_retries(_query, attempts=DATABASE_RETRY_ATTEMPTS, what="Passage hybrid search")


def search_passages_keyword(term: str, overfetch: int = KEYWORD_OVERFETCH,
                            filters=None) -> List[Dict[str, Any]]:
    """Pure lexical (BM25) search over the Passage collection.

    The keyword route (see search/keyword.py) for bare 1-2 word topic queries.
    Uses the database's ``bm25`` primitive rather than ``hybrid(alpha=0)`` on purpose:
    bm25 never vectorizes the query, so this route makes **zero** embedding calls
    and no LLM calls at all.

    BM25 is TOKEN-based and will happily rank a passage that matches one word of
    a two-word term, so callers must verify with ``phrase_in_text`` before
    claiming a literal match — the same promise the exact-phrase branch keeps.

    Shares ``_passage_filters`` with the hybrid path, which is what keeps the
    EXCLUDED_COLLECTIONS exclusion ANDed in. Retries like the hybrid path so a
    transient the database failure raises rather than reading as "no matches".
    """
    def _query():
        return [_passage_row(r) for r in pg_library.keyword(term, overfetch, _passage_filters(None, filters))]

    return with_retries(_query, attempts=DATABASE_RETRY_ATTEMPTS, what="Passage BM25 search")


def _passage_row(row) -> Dict[str, Any]:
    """One database row as the pipeline's passage dict. Shared by every read of
    the library so the hybrid and lexical paths cannot drift in shape."""
    text = ("article_id", "content", "title", "location", "occasion", "link", "collection_name", "date_authored")
    return {
        "_id": row["_id"],
        "chunk_index": row["chunk_index"],
        **{k: row[k] or "" for k in text},
        **citation_fields(row),
        "score": float(row["score"] or 0.0),
    }

def fetch_passages_by_ids(passage_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetch passages by the database UUID, returned as {passage_id: passage_dict}.

    This is what keeps the two-phase search stateless: phase 1 hands the client a
    set of passage ids, and phase 2 re-reads exactly those passages instead of
    relying on server-side memory that would not survive a second EB instance (or
    a restart) between the two calls.

    One round trip via an id filter rather than N fetch_object_by_id calls — at
    ~15 passages the per-call latency would otherwise dominate phase 2.
    """
    if not passage_ids:
        return {}

    def _query():
        return {r["_id"]: _passage_row(r) for r in pg_library.by_ids(passage_ids)}

    return with_retries(_query, attempts=DATABASE_RETRY_ATTEMPTS, what="Passage fetch by id")


def _rrf_merge(ranked_lists, k: int = 60) -> List[Dict[str, Any]]:
    """Reciprocal Rank Fusion over several best-first passage lists. Dedupes by
    passage `_id`; each kept passage retains the `source_query` from its best-ranked
    appearance. Returns one list ordered by fused score."""
    scores = {}
    best = {}  # _id -> (best_rank, passage)
    for lst in ranked_lists:
        for rank, p in enumerate(lst):
            pid = p.get("_id")
            if not pid:
                continue
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (k + rank)
            if pid not in best or rank < best[pid][0]:
                best[pid] = (rank, p)
    return [best[pid][1] for pid in sorted(scores, key=lambda pid: (-scores[pid], pid))]


# ===========================================================================
# Legacy Article reads — exact match, near_text, single-article fetch
# ===========================================================================

def phrase_in_text(phrase: str, text: str) -> bool:
    """True when `phrase` appears in `text` as a contiguous phrase, ignoring
    case and punctuation/whitespace between words (so 'love all serve all'
    matches the title 'Love all: Serve all').

    Exists because search_exact's the database filters are TOKEN-based — they can
    return bag-of-words matches that never contain the phrase. This verifies
    the promise the exact-phrase feature makes to the user. It is deliberately
    looser than ranking._locate_verbatim (which tolerates only whitespace):
    quote extraction must be verbatim, but a user-typed phrase shouldn't fail
    on a colon or comma the corpus happens to use.
    """
    if not phrase or not text:
        return False
    tokens = [t.strip(",.:;!?\"'") for t in phrase.split()]
    tokens = [t for t in tokens if t]  # drop tokens that were pure punctuation
    if not tokens:
        return False
    pattern = r"[^\w]+".join(re.escape(t) for t in tokens)
    return re.search(pattern, text, re.IGNORECASE) is not None


def search_exact(
    query: str,
    limit: int = 5,
    full_match_score: float = 1.0,
    partial_match_score: float = 0.9
) -> List[Dict[str, Any]]:
    """Search articles using exact string matching in title or content."""
    try:
        client = get_client()
        if not client:
            logging.error("Database not available for exact search.")
            return []

        articles = client.collections.get("Article")
        # First try exact match in title
        response = articles.query.fetch_objects(
            filters=Filter.by_property("title").equal(query),
            limit=limit
        )

        results = []
        for obj in response.objects:
            results.append({
                "_id": str(obj.uuid),
                "title": obj.properties.get("title", "Untitled"),
                "content": obj.properties.get("content", ""),
                "score": full_match_score,  # Exact match gets perfect score
                "location": obj.properties.get("location", ""),
                "occasion": obj.properties.get("occasion", ""),
                "link": obj.properties.get("link", ""),
                "collection": obj.properties.get("collection_name", ""),
                **citation_fields(obj.properties),
            })

        # If no exact title matches, search for substring in content
        if not results:
            response = articles.query.fetch_objects(
                filters=Filter.by_property("content").contains_any([query]),
                limit=limit
            )

            for obj in response.objects:
                results.append({
                    "_id": str(obj.uuid),
                    "title": obj.properties.get("title", "Untitled"),
                    "content": obj.properties.get("content", ""),
                    "score": partial_match_score,  # Substring match gets high score
                    "location": obj.properties.get("location", ""),
                    "occasion": obj.properties.get("occasion", ""),
                    "link": obj.properties.get("link", ""),
                    "collection": obj.properties.get("collection_name", ""),
                    **citation_fields(obj.properties),
                })

        return results[:limit]  # Ensure we don't exceed limit
    except Exception as e:
        logging.error(f"the database exact search failed: {e}")
        return []

def get_full_article(id, collection=None):
    """Retrieve full article by UUID or slug."""
    try:
        client = get_client()
        articles = client.collections.get("Article")

        obj = None
        # Try UUID lookup first
        try:
            import uuid
            uuid_obj = uuid.UUID(id)
            obj = articles.query.fetch_object_by_id(uuid_obj)
        except ValueError:
            # Older saved rows and links use the title written as an address.
            found = pg_library.article_by_slug(id)
            obj = articles.query.fetch_object_by_id(found) if found else None

        if not obj:
            return None

        props = obj.properties or {}
        year = props.get("year")
        article = {
            "_id": str(obj.uuid),
            "title": props.get("title", ""),
            "content": props.get("content", ""),
            "location": props.get("location", ""),
            "occasion": props.get("occasion", ""),
            "link": props.get("link", ""),
            "collection": props.get("collection_name", ""),
            # book, volume, chapter_index and date, for the reader's citation line.
            **citation_fields(props),
            "topics": props.get("tags") or [],
            "year": int(year) if year is not None else None,
        }

        # Convert to markdown format
        markdown_article = f"# {article['title']}\n\n"
        markdown_article += f"**Location:** {article['location']}\n\n"
        markdown_article += f"**Occasion:** {article['occasion']}\n\n"
        markdown_article += f"**Collection:** {article['collection']}\n\n"
        markdown_article += f"**Link:** [{article['link']}]({article['link']})\n\n"
        markdown_article += f"## Content:\n\n{article['content']}\n"
        article['markdown_format'] = markdown_article

        return article
    except Exception as e:
        logging.error(f"Error fetching article by id: {e}")
        return None
