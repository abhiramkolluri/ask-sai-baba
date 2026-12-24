"""Build search/sss_index.json: which volume each Sathya Sai Speaks discourse is in.

Most of our Sathya Sai Speaks articles come from ssssahitya.org, which has no
volume structure, so they carry no volume or discourse number. The publisher's
per-volume index pages (sssbpt.info/english/sssvolNN.html) do. This matches the
two and writes {article link: {volume, discourse?, date?}}.

A discourse is only given what its match supports; anything unsure is omitted:
  - same date, similar title      -> volume + discourse number
  - near-identical title, date within a few days, or same year when either side
    has only a month/year         -> volume + discourse number
  - same date, different title    -> volume only (volumes are chronological)
Articles that already have a volume gain only a missing date, and only when the
title, volume and number all agree.

Usage (read-only against Weaviate):
    venv/bin/python tools/build_sss_index.py <dir with 01.html .. 42.html>
"""

import collections, difflib, html, json, os, re, sys
from datetime import date

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from metadata_norm import SSS_BOOK, date_sort_key, extract_year

OUT = os.path.join(_ROOT, "search", "sss_index.json")
VOLUMES = range(1, 43)
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def parse_index(directory):
    """Every discourse on the index pages: volume, number, date, title."""
    entries = []
    for volume in VOLUMES:
        with open(os.path.join(directory, f"{volume:02d}.html"), encoding="latin-1") as f:
            page = f.read()
        by_pdf = collections.OrderedDict()
        for href, text in re.findall(
                r'<a[^>]+href="([^"]*volume[^"]*\.pdf)"[^>]*>(.*?)</a>', page, re.S | re.I):
            text = " ".join(html.unescape(re.sub("<[^>]+>", " ", text)).split())
            by_pdf.setdefault(href, []).append(text)
        for texts in by_pdf.values():
            entry = {"volume": volume, "number": None, "date": None, "title": ""}
            for text in texts:
                m = re.match(r"(\d+)\s*[.,]?\s*(?:(\d\d?)/(\d\d?)/(\d\d(?:\d\d)?))?", text)
                if m and (m.group(2) or (not entry["title"] and len(text) < 14)):
                    entry["number"] = int(m.group(1))
                    if m.group(2):
                        year = int(m.group(4))
                        if year < 100:
                            year += 1900 if year >= 50 else 2000
                        try:
                            entry["date"] = date(year, int(m.group(3)), int(m.group(2)))
                        except ValueError:
                            pass
                else:
                    entry["title"] = text
            entry["key"] = _norm(entry["title"])
            entries.append(entry)
    return entries


def _norm(title):
    return " ".join(re.findall("[a-z0-9]+", re.sub("['’]", "", (title or "").lower())))


def _full_date(text):
    """A date only when day, month and year are all known."""
    try:
        return date(*date_sort_key(text))
    except ValueError:
        return None


def _similarity(a, b, floor=0.0):
    m = difflib.SequenceMatcher(None, a, b)
    if m.real_quick_ratio() < floor or m.quick_ratio() < floor:
        return 0.0
    return m.ratio()


def match(article, entries, by_date):
    """The index fields this article's best match supports, or None."""
    key, when = _norm(article["title"]), _full_date(article.get("date"))
    same_day = by_date.get(when, []) if when else []
    if same_day:
        score, best = max(((_similarity(key, e["key"]), e) for e in same_day), key=lambda x: x[0])
        if score > 0.5:
            return best, True
    year = extract_year(article.get("date"))
    titled = []
    for e in entries:
        score = _similarity(key, e["key"], 0.88)
        if score <= 0.88:
            continue
        if when and e["date"]:
            ok = abs((e["date"] - when).days) <= 3
        elif e["date"]:
            ok = e["date"].year == year
        else:
            ok = year in e["years"]
        if ok:
            titled.append((score, e))
    if titled:
        return max(titled, key=lambda x: x[0])[1], True
    if same_day and len({e["volume"] for e in same_day}) == 1:
        return same_day[0], False
    return None, False


def build(articles, entries):
    years = collections.defaultdict(set)
    by_date = collections.defaultdict(list)
    for e in entries:
        if e["date"]:
            years[e["volume"]].add(e["date"].year)
            by_date[e["date"]].append(e)
    for e in entries:
        e["years"] = years[e["volume"]]
    by_position = {(e["volume"], e["number"]): e for e in entries}

    out, stats = {}, collections.Counter()
    for a in articles:
        if a.get("volume") is not None:
            if a.get("date") or a.get("chapter_index") is None:
                continue
            e = by_position.get((int(a["volume"]), int(a["chapter_index"]) + 1))
            if e and e["date"] and _similarity(_norm(a["title"]), e["key"]) > 0.85:
                d = e["date"]
                out[a["link"]] = {"date": f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"}
                stats["date recovered"] += 1
            else:
                stats["still undated"] += 1
            continue
        e, sure = match(a, entries, by_date)
        if not e:
            stats["no match"] += 1
            continue
        out[a["link"]] = {"volume": e["volume"]}
        if sure and e["number"]:
            out[a["link"]]["discourse"] = e["number"]
            stats["volume + number"] += 1
        else:
            stats["volume only"] += 1
    return out, stats


def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_ROOT, ".env"))
    from weaviate.classes.query import Filter
    from weaviate_client import get_client
    client = get_client()
    try:
        response = client.collections.get("Article").query.fetch_objects(
            filters=Filter.by_property("book").equal(SSS_BOOK), limit=4000,
            return_properties=["title", "date", "link", "volume", "chapter_index"])
        articles = [o.properties for o in response.objects]
    finally:
        client.close()
    out, stats = build(articles, parse_index(sys.argv[1]))
    with open(OUT, "w") as f:
        f.write("{\n" + ",\n".join(
            f"{json.dumps(k)}: {json.dumps(v)}" for k, v in sorted(out.items())) + "\n}\n")
    print(f"{len(articles)} articles -> {len(out)} entries", dict(stats))


if __name__ == "__main__":
    main()
