"""Turn saved Sai Rhythms pages into structured discourse records and passages.

Reads page batches (batch-NNN.tar.gz, kept in Drive) straight from the archive.
Used by embed_sairhythms.py; run directly, it only reports on batches.

No network, no models, no database.

Each block keeps its kind, because they are not all Swami's words: an editor's
note or a section heading was added by the publisher and must never be quoted as
his. Only `speech` blocks go into a passage's `content`, the field quotes are
taken from; headings and notes are kept beside it.

Passages follow the publisher's paragraphs and sections and do not overlap. They
are embedded together per discourse by a contextualized-chunk model, which gives
each passage its surrounding meaning without generated text or repeated text.

Usage: venv/bin/python ingestion/build_sairhythms.py <index.json> <batch.tar.gz>...
"""

import collections, json, os, re, sys, tarfile, uuid

import tiktoken
from bs4 import BeautifulSoup

SITE = "https://saispeaks.sathyasai.org"
TARGET_TOKENS, MAX_TOKENS, MIN_TOKENS = 350, 500, 80
SPEECH = {"para", "poem", "quote"}
ENC = tiktoken.get_encoding("cl100k_base")
_MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september october november december".split())}


def tokens(text):
    return len(ENC.encode(text))


def clean(text):
    text = re.sub(r"[ \t\r\xa0]+", " ", text)
    return re.sub(r" *\n *", "\n", re.sub(r"\n{3,}", "\n\n", text)).strip()


def kind_of(classes):
    if "discourse_section" in classes: return "heading"
    if "discourse_editor_note" in classes: return "note"
    if "discourse_quote_attribute" in classes: return "attribution"
    if "discourse_link" in classes: return "link"
    if "discourse_poem" in classes: return "poem"
    if "discourse_quote" in classes: return "quote"
    if "discourse_para" in classes: return "para"
    return None


def blocks_of(body):
    """The discourse in order, as {kind, text, id}. A block nested in another
    (an attribution inside a quote) is lifted out so it is not repeated."""
    found = []
    for el in body.find_all("div"):
        kind = kind_of(el.get("class") or [])
        # A few verses carry none of the site's labels, only an id or nothing.
        labelled = any(kind_of(up.get("class") or []) for up in el.parents if up is not body and up.name == "div")
        if not kind and not labelled and not any(
                kind_of(i.get("class") or []) in SPEECH | {"heading"} for i in el.find_all("div")):
            kind = "poem"
        if kind:
            found.append((kind, el))
    out = []
    for kind, el in found:
        for inner in el.find_all("div"):
            if kind_of(inner.get("class") or []):
                inner.extract()
        for br in el.find_all("br"):
            br.replace_with("\n")
        text = clean(el.get_text(""))
        if text:
            out.append({"kind": kind, "text": text, "id": el.get("markupid") or ""})
    return out


def parse_date(text):
    """(ISO-like date at the precision given, year)."""
    m = re.match(r"(?:(\d{1,2})\s+)?(?:([A-Za-z]+)\s+)?(\d{4})$", (text or "").strip())
    if not m:
        return "", None
    day, month, year = m.groups()
    parts = [year]
    if month and month.lower() in _MONTHS:
        parts.append(f"{_MONTHS[month.lower()]:02d}")
        if day:
            parts.append(f"{int(day):02d}")
    return "-".join(parts), int(year)


def collection_of(name):
    """(book, volume). Volume is only Sathya Sai Speaks' own numbering."""
    m = re.match(r"Sri Sathya Sai Speaks, Vol (\d+)", name)
    if m: return "Sathya Sai Speaks", int(m.group(1))
    if name.startswith("Summer Showers"): return "Summer Showers", None
    if name.startswith("Unpublished"): return "Unpublished Discourses", None
    return re.sub(r"\s+", " ", name), None


def parse(entry, page):
    soup = BeautifulSoup(page, "html.parser")
    body = soup.select_one("div.discourse-content")
    if body is None:
        raise ValueError("no discourse body")

    def meta(name):
        el = soup.select_one(f".discourse-meta-data-grid.discourse-{name}")
        cells = el.find_all("div", recursive=False) if el else []
        return cells[-1] if len(cells) > 1 else None

    def meta_text(name):
        el = meta(name)
        return clean(el.get_text(" ")) if el else ""

    tags_el, audio = meta("tags"), soup.select_one(".discourse-audio audio source")
    excerpts = [clean(e.get_text(" ")) for e in soup.select("h3.snippet-title")]
    for extra in body.select("script, style, .prev-next-discourse-links, .discourse-snippets-listing"):
        extra.extract()
    letters = lambda t: len(re.sub(r"\W", "", t))
    whole = letters(body.get_text(""))
    blocks = blocks_of(body)
    kept = sum(letters(b["text"]) for b in blocks)
    if kept < whole * 0.995:
        raise ValueError(f"only {kept} of {whole} letters captured")
    collection = entry["col"].split(" Total")[0].strip()
    book, volume = collection_of(collection)
    date, year = parse_date(meta_text("date") or entry["date"])
    speech = [b["text"] for b in blocks if b["kind"] in SPEECH]
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, SITE + entry["url"])),
        "url": SITE + entry["url"], "title": clean(entry["title"]),
        "book": book, "collection": collection, "volume": volume, "number": int(entry["n"]),
        "date": date, "date_text": meta_text("date") or entry["date"], "year": year,
        "place": meta_text("location"), "occasion": meta_text("occasion") or entry["occ"],
        "tags": [clean(a.get_text(" ")) for a in tags_el.find_all("a")] if tags_el else [],
        "excerpts": [e for e in excerpts if e], "audio": audio.get("src") if audio else "",
        "alternative": bool(re.search(r"alternative translation", entry["title"], re.I)),
        "has_text": sum(len(s.split()) for s in speech) >= 60
                    and not re.search(r"listen to the audio recording", " ".join(speech)[:300], re.I),
        "blocks": blocks,
    }


def split_long(text):
    """Sentence-packed pieces of one paragraph that is over the ceiling."""
    pieces, cur = [], ""
    for s in re.split(r"(?<=[.!?][\"”’)]) +|(?<=[.!?]) +(?=[\"“‘(A-Z])", text):
        if cur and tokens(cur + " " + s) > TARGET_TOKENS:
            pieces.append(cur); cur = s
        else:
            cur = f"{cur} {s}".strip()
    return pieces + [cur] if cur else pieces


def passages_of(d):
    """Passages of whole paragraphs, never crossing a section unless the piece
    before the heading is too short to stand alone."""
    out, cur, heading = [], [], ""

    def flush():
        if cur:
            out.append({"heading": cur[0][2], "content": "\n\n".join(t for t, _, _ in cur),
                        "block_ids": [i for _, i, _ in cur if i]})
            cur.clear()

    size = lambda: sum(tokens(t) for t, _, _ in cur)
    for b in d["blocks"]:
        if b["kind"] == "heading":
            if size() >= MIN_TOKENS: flush()
            heading = b["text"]
        elif b["kind"] in SPEECH:
            for piece in (split_long(b["text"]) if tokens(b["text"]) > MAX_TOKENS else [b["text"]]):
                if cur and size() + tokens(piece) > (MAX_TOKENS if size() < MIN_TOKENS else TARGET_TOKENS + 50):
                    flush()
                cur.append((piece, b["id"], heading))
    if out and cur and size() < MIN_TOKENS and tokens(out[-1]["content"]) + size() <= MAX_TOKENS + MIN_TOKENS:
        out[-1]["content"] += "\n\n" + "\n\n".join(t for t, _, _ in cur)
        out[-1]["block_ids"] += [i for _, i, _ in cur if i]
        cur.clear()
    flush()
    for i, p in enumerate(out):
        p.update(id=str(uuid.uuid5(uuid.UUID(d["id"]), str(i))), discourse_id=d["id"], index=i, tokens=tokens(p["content"]))
    return out


def convert(index, pages):
    """(discourse, its passages) for each index entry whose page is in `pages`,
    a dict of slug -> html. Raises on a page that does not convert cleanly."""
    for entry in index:
        slug = entry["url"].split("/")[-1]
        if slug in pages:
            d = parse(entry, pages[slug])
            yield d, passages_of(d) if d["has_text"] else []


def read_batch(path):
    """slug -> html from a batch-NNN.tar.gz, without unpacking it to disk."""
    with tarfile.open(path) as t:
        return {os.path.basename(m.name)[:-5]: t.extractfile(m).read().decode("utf8", "replace")
                for m in t if m.isfile() and m.name.startswith("raw/") and m.name.endswith(".html")}


def main():
    """Report on a batch without writing anything."""
    index, stats, sizes = json.load(open(sys.argv[1])), collections.Counter(), []
    for path in sys.argv[2:]:
        for entry_page in read_batch(path).items():
            try:
                for d, ps in convert(index, dict([entry_page])):
                    stats["pages"] += 1; stats["with text"] += d["has_text"]; stats["passages"] += len(ps)
                    sizes += [p["tokens"] for p in ps]
                    for k in ("date", "place", "occasion", "tags", "audio", "excerpts"): stats["has " + k] += bool(d[k])
            except ValueError as e:
                stats["failed"] += 1; print("FAILED", entry_page[0], e)
    sizes.sort(); print(dict(stats))
    if sizes: print("passage tokens: total", sum(sizes), "min", sizes[0], "median", sizes[len(sizes)//2], "max", sizes[-1])


if __name__ == "__main__":
    main()
