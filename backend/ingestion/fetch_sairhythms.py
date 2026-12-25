"""Fetch every Sai Rhythms collection as its whole-volume PDF, in memory, and write
one compressed file of records: {"discourse": …, "passages": […]} per line.

Waits 10 s between requests (robots.txt Crawl-delay). PDFs are never saved. Talks a
PDF lacks are listed at the end and fetched from their own page.

Usage: venv/bin/python ingestion/fetch_sairhythms.py <index.json> <out library.jsonl.gz>
"""

import collections, gzip, json, os, subprocess, sys, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_sairhythms import SITE, parse, passages_of
from sairhythms_pdf import read_volume

PDFS = SITE + "/sites/default/files/pages/discourses/uploads/pdfs/"


# Talks printed in a volume file but absent from the site's index and without a page
# of their own; they link to the file.
EXTRA = [{"col": "Sri Sathya Sai Speaks, Vol 26 (1993)", "n": "33", "title": "Man and the Divine",
          "date": "23 October 1993", "occ": "Dasara",
          "url": "/sites/default/files/pages/discourses/uploads/pdfs/Sri%20Sathya%20Sai%20Speaks,%20Vol%2026%20(1993).pdf#page=265"}]


def get(url):
    r = subprocess.run(["curl", "-sL", "-m", "120", "-w", "\n%{http_code}", url], capture_output=True)
    time.sleep(10)
    body, _, code = r.stdout.rpartition(b"\n")
    if code in (b"403", b"429"):
        sys.exit(f"stopping: the site refused {url}")
    return body if code == b"200" else None


def main():
    index = json.load(open(sys.argv[1])) + EXTRA
    groups = collections.OrderedDict()
    for e in index:
        name = e["col"].split(" Total")[0].strip()
        if "Sathyam Shivam" in name: continue                                  # a biography
        if name.startswith("Unpublished") and "sankalpa" not in e["title"].lower(): continue   # audio only
        groups.setdefault(name, []).append(e)
    total, single = 0, []
    with gzip.open(sys.argv[2], "wt") as f:
        def keep(d):
            f.write(json.dumps({"discourse": d, "passages": passages_of(d) if d["has_text"] else []}, ensure_ascii=False) + "\n")
        for name, entries in groups.items():
            data = None if name.startswith("Unpublished") else get(PDFS + urllib.parse.quote(name) + ".pdf")
            if not data or not data.startswith(b"%PDF"):
                print("NO PDF", name, len(entries), flush=True); single += entries; continue
            boxes = collections.Counter()
            records, left, extra = read_volume(data, entries, boxes)
            for d in records: keep(d)
            total += len(records); single += left
            print(name, "|", len(records), "of", len(entries), "| not in index:", extra, "| unknown boxes:", dict(boxes),
                  "| no text:", [d["title"] for d in records if not d["has_text"]], flush=True)
        print("fetching singly:", len(single), flush=True)
        for e in single:
            page = get(SITE + e["url"])
            try:
                keep(parse(e, page.decode("utf8", "replace"))); total += 1
            except (ValueError, AttributeError) as err:
                print("FAILED", e["url"], err, flush=True)
    print("DONE", total, "of", sum(map(len, groups.values())))


if __name__ == "__main__":
    main()
