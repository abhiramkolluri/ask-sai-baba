"""Embed the Sai Rhythms library with voyage-4-large, one passage at a time.

Each passage is embedded with its talk's title and section heading in front, which
never go into `content`, where quotes come from. voyage-context-4 (all of a talk's
passages embedded together) was tried first and dropped: passages of one talk came
out nearly identical (0.85 mean similarity), and on the same 1,818 passages an exact
sentence found its talk first 43% of the time against 60% for this.

Spending: every token is priced as if the free allowance were used up and added to a
ledger; a request that could take the total past CAP_USD is refused.

Reads library.jsonl.gz (fetch_sairhythms.py); writes one .npz of ids and vectors.
Resumable: passages already in the output are kept.

Usage: venv/bin/python ingestion/embed_sairhythms.py <library.jsonl.gz> <vectors.npz> <ledger.json>
"""

import gzip, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MODEL, DIMENSIONS = "voyage-4-large", 1024
USD_PER_TOKEN, CAP_USD = 0.12 / 1e6, 5.00
REQUEST_TOKENS, PARALLEL = 60_000, 4


class Ledger:
    def __init__(self, path):
        self.path = path
        self.tokens = json.load(open(path))["tokens"] if os.path.exists(path) else 0

    def check(self, estimate):
        if (self.tokens + estimate) * USD_PER_TOKEN > CAP_USD:
            raise SystemExit(f"spending cap: {self.tokens} tokens used, {estimate} more would pass ${CAP_USD:.2f}")

    def add(self, used):
        self.tokens += used
        tmp = self.path + ".tmp"
        json.dump({"tokens": self.tokens, "usd_if_not_free": round(self.tokens * USD_PER_TOKEN, 4)}, open(tmp, "w"))
        os.replace(tmp, self.path)


def embedded_text(discourse, p):
    return "\n\n".join(x for x in (discourse["title"], p["heading"], p["content"]) if x)


def embed(client, texts, input_type):
    for attempt in range(5):
        try:
            return client.embed(texts, model=MODEL, input_type=input_type, output_dimension=DIMENSIONS, truncation=False)
        except Exception as e:
            if attempt == 4 or not re.search(r"rate|limit|timeout|temporar|connection|50\d", str(e), re.I): raise
            time.sleep(15 * (attempt + 1))


def main():
    import voyageai
    from dotenv import load_dotenv
    load_dotenv(os.environ.get("ASV_ENV", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")))
    library, out, ledger_path = sys.argv[1:4]
    ledger, client = Ledger(ledger_path), voyageai.Client()
    rows = [json.loads(line) for line in gzip.open(library, "rt")]
    items = [(p["id"], embedded_text(r["discourse"], p), p["tokens"] + 40) for r in rows for p in r["passages"]]
    assert len(items) == len({i for i, _, _ in items}), "duplicate passage ids"
    done = {}
    if os.path.exists(out):
        old = np.load(out)
        if str(old["model"]) != MODEL: sys.exit(f"{out} was made with {old['model']}")
        done = dict(zip(old["ids"].tolist(), old["vectors"]))
    batches, cur, size = [], [], 0
    for item in (x for x in items if x[0] not in done):
        if cur and (size + item[2] > REQUEST_TOKENS or len(cur) >= 500):
            batches.append(cur); cur, size = [], 0
        cur.append(item); size += item[2]
    if cur: batches.append(cur)
    print(len(items), "passages,", len(done), "already done,", len(batches), "requests", flush=True)

    def save():
        ids = [i for i, _, _ in items if i in done]
        np.savez(out + ".tmp.npz", model=MODEL, ids=np.array(ids), vectors=np.array([done[i] for i in ids], dtype=np.float16))
        os.replace(out + ".tmp.npz", out)

    with ThreadPoolExecutor(PARALLEL) as pool:
        for at in range(0, len(batches), PARALLEL):
            group = batches[at:at + PARALLEL]
            ledger.check(int(sum(x[2] for b in group for x in b) * 1.2))
            for batch, r in zip(group, pool.map(lambda b: embed(client, [x[1] for x in b], "document"), group)):
                ledger.add(r.total_tokens)
                assert len(r.embeddings) == len(batch)
                done.update({x[0]: np.array(v, dtype=np.float16) for x, v in zip(batch, r.embeddings)})
            if at // PARALLEL % 5 == 4: save(); print(len(done), "of", len(items), flush=True)
    save()
    print(f"DONE {len(done)} passages; total so far {ledger.tokens} tokens, ${ledger.tokens * USD_PER_TOKEN:.2f} if none were free")


if __name__ == "__main__":
    main()
