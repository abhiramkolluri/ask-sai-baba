"""Read a Sai Rhythms whole-volume PDF into the same records as build_sairhythms.

The PDFs are generated from the discourse pages, so their layout carries the
page's markup: headings, verses, quotes and notes sit in boxes of fixed colours,
and paragraphs are separated by a blank line. One request fetches a whole volume.
"""

import collections, difflib, re, uuid

import fitz

from build_sairhythms import SITE, SPEECH, clean, collection_of, parse_date

LINE = 20.8                       # line pitch of body text, in points
BOXES = {                         # fill colour -> block kind
    (249, 235, 235): "heading", (217, 237, 247): "poem", (252, 248, 227): "quote",
}
HIGHLIGHT = (255, 243, 217)       # the site's marker over ordinary sentences


def _colour(fill):
    return tuple(round(c * 255) for c in fill) if fill and len(fill) == 3 else None


def _lines(page):
    """Body lines of a page, top to bottom, with the box each one sits in."""
    boxes = []
    for g in page.get_drawings():
        colour = _colour(g.get("fill"))
        if colour and colour not in ((255, 255, 255), HIGHLIGHT) and g["rect"].height > 12:
            boxes.append((g["rect"], colour))
    rows = {}
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"]]
            if not spans or all(s["font"].endswith(("Helvetica", "Helvetica-Bold")) for s in spans):
                continue          # running header and footer
            x0, y0, x1, y1 = line["bbox"]
            rows.setdefault(round(y1), []).append((x0, x1, y0, y1, spans))
    for _, parts in sorted(rows.items()):
        parts.sort(key=lambda p: p[0])
        spans = sorted((s for p in parts for s in p[4]), key=lambda s: s["bbox"][0])
        text, end = "", None
        for s in spans:           # justified lines can leave the space as a gap
            if end is not None and s["bbox"][0] - end > 1.5 and not text.endswith(" ") and not s["text"].startswith(" "):
                text += " "
            text, end = text + s["text"], s["bbox"][2]
        if not text.strip():
            continue
        x0, y0, x1, y1 = parts[0][0], min(p[2] for p in parts), max(p[1] for p in parts), parts[0][3]
        mid = (y0 + y1) / 2
        inside = [c for r, c in boxes if r.y0 - 2 <= mid <= r.y1 + 2 and r.x0 - 3 <= x0 <= r.x1]
        yield {"text": text, "x0": x0, "x1": x1, "y": y1, "page": page.number,
               "box": inside[0] if inside else None, "size": max(s["size"] for s in spans),
               "bold": all("Bold" in s["font"] for s in spans if s["text"].strip())}


def _blocks(lines, unknown):
    blocks, prev = [], None
    for ln in lines:
        text = ln["text"].strip()
        if ln["box"] and ln["box"] not in BOXES:
            unknown[ln["box"]] += 1
        kind = BOXES.get(ln["box"], "para")
        if re.match(r"[-–—]\s*(Sri Sathya Sai|Bhagawan|Sai Baba)", text) and kind != "para":
            kind = "attribution"
        new = prev is None or kind != blocks[-1]["kind"] or ln["box"] != prev["box"]
        if not new:
            if ln["page"] == prev["page"]:
                new = ln["y"] - prev["y"] > LINE * 1.5
            elif kind == "para":  # over a page break only the sentence can tell
                new = bool(re.search(r"[.!?:][\"”’')\]]*$", prev["text"].strip())) and prev["x1"] < 500
        if new:
            blocks.append({"kind": kind, "text": text, "id": ""})
        else:
            blocks[-1]["text"] += ("\n" if kind in ("poem", "quote") else " ") + text
        prev = ln
    for b in blocks:
        if b["kind"] == "para" and re.match(r"\(?(editor.?s note|while this discourse has not been part|alternative link)", b["text"], re.I):
            b["kind"] = "note"
    return blocks


def _entry_for(title, date, entries):
    """The index entry for a PDF talk. The PDFs number talks differently from
    the site, so only title and date count."""
    key = lambda t: re.sub(r"\W", "", t.lower())
    same = [e for e in entries if key(e["title"]) == key(title)]
    if len(same) > 1 or (same and date and same[0]["date"] and same[0]["date"] != date):
        same = [e for e in same if e["date"] == date] or (same if len(same) == 1 else [])
    if same:
        return same[0]
    close = [(difflib.SequenceMatcher(None, key(title), key(e["title"])).ratio(), n)
             for n, e in enumerate(entries) if e["date"] == date]
    return entries[max(close)[1]] if close and max(close)[0] > 0.8 else None


def read_volume(data, entries, unknown=None):
    """(records, index entries the PDF lacks, PDF talks not in the index)."""
    unknown = collections.Counter() if unknown is None else unknown
    doc = fitz.open(stream=data, filetype="pdf")
    starts = [(clean(m.group(2)), page - 1) for _, title, page in doc.get_toc()
              if (m := re.match(r"\s*(\d+)\.\s+(.*)", title, re.S))]
    left, out, unmatched = list(entries), [], []
    for i, (title, first) in enumerate(starts):
        date = re.search(r"Date:\s*([^/\n]+)", doc[first].get_text())
        entry = _entry_for(title, clean(date.group(1)) if date else "", left)
        if entry is None:
            unmatched.append(title); continue
        left.remove(entry)
        last = starts[i + 1][1] if i + 1 < len(starts) else len(doc)
        lines = [ln for p in range(first, max(last, first + 1)) for ln in _lines(doc[p])]
        while lines and lines[0]["size"] > 15: lines.pop(0)          # the title
        head = ""
        while lines and lines[0]["size"] < 12.4 and lines[0]["page"] == first and len(head) < 400:
            head += " " + lines.pop(0)["text"]
        field = lambda k: clean((re.search(rf"{k}:\s*(.*?)\s*(?:/\s*(?:Date|Location|Occasion):|$)", head) or [0, ""])[1])
        blocks = _blocks(lines, unknown)
        words = [b["text"] for b in blocks if b["kind"] in SPEECH]
        collection = entry["col"].split(" Total")[0].strip()
        book, volume = collection_of(collection)
        date, year = parse_date(field("Date") or entry["date"])
        out.append({
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, SITE + entry["url"])), "url": SITE + entry["url"],
            "title": clean(entry["title"]), "book": book, "collection": collection, "volume": volume,
            "number": int(entry["n"]), "date": date, "date_text": field("Date") or entry["date"], "year": year,
            "place": field("Location"), "occasion": field("Occasion") or entry["occ"], "tags": [], "excerpts": [],
            "audio": "", "alternative": bool(re.search("alternative translation", entry["title"], re.I)),
            "has_text": sum(len(w.split()) for w in words) >= 60
                        and not re.search("listen to the audio recording", " ".join(words)[:300], re.I),
            "blocks": blocks})
    return out, left, unmatched
