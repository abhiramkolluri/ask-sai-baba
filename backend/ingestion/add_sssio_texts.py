"""Add the SSSIO texts that are not on Sai Rhythms to the library file: the SSIO
Guidelines (July 2017) and the Nine Point Code of Conduct (SSSIO Canada).

They come from the old library, with their ids, so existing links still open them.
Only line breaks from the PDF pages and the garbled small-capital headings change;
each heading is already in the title.

Usage: venv/bin/python ingestion/add_sssio_texts.py <library.jsonl.gz> <vectors.npz>     (WEAVIATE_*, VOYAGE_API_KEY)
"""

import gzip, json, os, re, sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import embed_sairhythms as E
from build_sairhythms import passages_of

BOOKS = ("SSIO Guidelines", "Nine Point Code of Conduct")
BULLET = re.compile(r"^\s*(?:[•▪◦*–-]\s|\d{1,2}[.)]\s|[a-z][.)]\s)")


def paragraphs(text):
    lines = [l.strip() for l in text.split("\n")]
    while lines and (not lines[0] or re.search(r"[a-z][A-Z]", lines[0]) or (len(lines[0]) < 40 and re.search(r"[A-Z][a-z]*[A-Z]|^organ|^young|^and |^Wel", lines[0]))):
        lines.pop(0)
    out = []
    for l in lines:
        if not l: out.append(""); continue
        new = not out or not out[-1] or BULLET.match(l) or (re.search(r"[.!?:”\"]$", out[-1]) and len(out[-1].split("\n")[-1]) and l[0].isupper() and len(out[-1]) > 350)
        if new: out.append(l)
        else: out[-1] += " " + l
    return [re.sub(r"\s+", " ", p) for p in out if p]


def main():
    from weaviate_client import get_client
    rows = [json.loads(l) for l in gzip.open(sys.argv[1], "rt")]
    rows = [r for r in rows if r["discourse"]["book"] not in BOOKS]
    old, new = get_client(), []
    for o in old.collections.get("Article").iterator():
        p = o.properties
        if p["collection_name"] not in BOOKS: continue
        number = re.search(r"Chapter (\d+)", p["title"])
        paras = paragraphs(p["content"])
        d = {"id": str(o.uuid), "url": p["link"] or "", "title": p["title"].split(" — ")[-1], "book": p["collection_name"],
             "collection": p["collection_name"], "volume": None, "number": int(number[1]) if number else None,
             "date": None, "date_text": p["date"] or "", "year": 2017 if p["date"] else None, "place": "", "occasion": "",
             "tags": [], "excerpts": [], "audio": "", "alternative": False, "has_text": True,
             "blocks": [{"kind": "para", "text": t, "id": ""} for t in paras]}
        d["title"] = re.sub(r"^Chapter \d+: ", "", d["title"])
        squash = lambda t: re.sub(r"\s", "", t)
        dropped = squash(p["content"]).replace(squash("".join(paras)), "", 1)
        print(f"{d['number']} {d['title'][:60]} | {len(paras)} paragraphs | removed: {dropped[:90]!r}")
        assert len(dropped) < 100, "text lost"
        new.append({"discourse": d, "passages": passages_of(d)})
    old.close()
    new.sort(key=lambda r: (r["discourse"]["book"], r["discourse"]["number"] or 0, r["discourse"]["title"]))
    todo = [(p["id"], E.embedded_text(r["discourse"], p)) for r in new for p in r["passages"]]
    print(len(new), "texts", len(todo), "passages")
    if "--write" not in sys.argv: return
    import voyageai
    ledger = E.Ledger(os.environ["EMBEDDING_LEDGER"]); ledger.check(sum(len(t) for _, t in todo) // 3)
    r = E.embed(voyageai.Client(), [t for _, t in todo], "document"); ledger.add(r.total_tokens)
    z = np.load(sys.argv[2]); vectors = dict(zip(z["ids"].tolist(), z["vectors"]))
    vectors.update({i: np.array(v, dtype=z["vectors"].dtype) for (i, _), v in zip(todo, r.embeddings)})
    np.savez(sys.argv[2], model=z["model"], ids=np.array(list(vectors)), vectors=np.stack(list(vectors.values())))
    with gzip.open(sys.argv[1], "wt") as f:
        for row in rows + new: f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print("library now", len(rows) + len(new), "tokens used", r.total_tokens)


if __name__ == "__main__":
    main()
