"""Collect Sai Rhythms' discourse tags: {"tags": {name: [talk urls]}, ...}.

The sidebar shows only the first 50 tags, so names come from the search box's
suggestions, which return at most ten tags containing the typed letters: a full
answer is narrowed by one more letter. Each tag's own pages then list its talks.
One request every 10 s (robots.txt Crawl-delay). Saves as it goes; rerun to resume.

Usage: venv/bin/python ingestion/fetch_sairhythms_tags.py <out tags.json>
"""
import html, json, os, re, subprocess, sys, time, urllib.parse

SITE, LIMIT = "https://saispeaks.sathyasai.org", 10
LETTERS, VOWELS = "abcdefghijklmnopqrstuvwxyz", "aeiouy"


def get(url):
    for attempt in range(3):
        r = subprocess.run(["curl", "-sL", "-m", "40", "-w", "\n%{http_code}", url], capture_output=True)
        time.sleep(10)
        body, _, code = r.stdout.decode("utf8", "replace").rpartition("\n")
        if code == "200": return body
        if code in ("403", "429"): sys.exit("stopping: the site refused " + url)
        if code == "404": return None
    sys.exit(f"stopping: {code} for {url}")


def pages(st, save):
    """The talks of every known tag not fetched yet."""
    for name in st["names"]:
        if name in st["tags"]: continue
        slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"\b(a|an|the|of|for|is|in|on|to|and|or|as|at|by|from|with)\b", " ", name.lower().replace("'", ""))).strip("-")
        plain = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "")).strip("-")
        for s in dict.fromkeys([slug, plain]):
            urls, page, body = [], 0, get(f"{SITE}/discourse/tag/{s}")
            if body is None: continue
            total = int((re.search(r"with this Tag:\s*(\d+)", body) or [0, 0])[1])
            while True:
                got = [html.unescape(u) for u in re.findall(r"<h4 class='title'><a href='(/discourse/[^']+)'", body)]
                urls += [u for u in got if u not in urls]; page += 1
                if not got or len(urls) >= total: break
                body = get(f"{SITE}/discourse/tag/{s}?page={page}") or ""
            st["tags"][name], st["totals"][name] = urls, total; save()
            if len(urls) != total: print("COUNT", name, len(urls), "of", total, flush=True)
            break
        else:
            print("NO PAGE", name, flush=True)


def main():
    path = sys.argv[1]
    st = json.load(open(path)) if os.path.exists(path) else {"asked": {}, "names": [], "tags": {}, "totals": {}}
    def save():
        json.dump(st, open(path + ".tmp", "w"), ensure_ascii=False, indent=0); os.replace(path + ".tmp", path)
    pages(st, save)   # the names already known first, so a resumed run is useful early
    # Every tag has a vowel, either first or after some other character.
    queue = list(VOWELS) + [c for c in "0123456789"]
    while queue:
        q = queue.pop(0)
        if q not in st["asked"]:
            body = get(SITE + "/index.php?q=taxonomy/autocomplete/field_discourse_tags/" + urllib.parse.quote(q))
            found = json.loads(body or "[]"); found = list(found) if isinstance(found, dict) else []
            st["asked"][q] = len(found); st["names"] = sorted(set(st["names"]) | set(found)); save()
        if st["asked"][q] >= LIMIT and len(q) < 4:
            queue += [q + c for c in LETTERS] + [c + q for c in LETTERS]
            queue = [x for i, x in enumerate(queue) if x not in queue[:i]
                     # an answer that was not full already covers anything longer
                     and not any(n < LIMIT and a in x for a, n in st["asked"].items())]
    print("tags found", len(st["names"]), "in", len(st["asked"]), "questions", flush=True)
    pages(st, save)
    print("DONE", len(st["tags"]), "tags,", len({u for v in st["tags"].values() for u in v}), "talks")


if __name__ == "__main__":
    main()
