"""/search/verify cache unit tests — grade_passages_by_id with the network mocked.

The cache exists to skip the judge on a repeated question, so the property that
matters is the inverse: it must never skip the judge when the earlier answer
was degraded. Each case counts real grader calls to prove which runs hit.

  hit       same question + same (passage, facet) list grades once, not twice
  key       a different facet or a different question is a different grade
  failure   a grader outage (fallback), a failed batch ("unverified") or an
            empty result is not stored, so the next asker gets a live run

Run: venv/bin/python evals/test_verify_cache.py
"""

import os as _os, sys as _sys
# This script lives in a subdirectory but imports the backend's top-level
# modules (search, weaviate_client, …), so put the backend root on sys.path
# before those imports. Keeps the script runnable from anywhere.
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

from dotenv import load_dotenv; load_dotenv()

from search import pipeline, cache

fails = []
def check(name, cond):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        fails.append(name)


calls = {"grade": 0}
mode = {"value": "ok"}

def fake_fetch(ids):
    return {pid: {"passage_id": pid, "title": f"T-{pid}", "content": f"text {pid}"} for pid in ids}

def fake_grade(query, passages, trace_out=None):
    calls["grade"] += 1
    if mode["value"] == "fallback":
        trace_out["fallback"] = True
    elif mode["value"] == "unverified":
        trace_out.setdefault("rejected_passages", []).append({"title": "x", "reason": "unverified"})
    elif mode["value"] == "empty":
        return []
    return [dict(p, grade_relevance=0.9, best_sentence=p["content"]) for p in passages]

def fake_aggregate(graded, limit):
    return [{"passage_id": p["passage_id"], "title": p["title"]} for p in graded][:limit]

pipeline.fetch_passages_by_ids = fake_fetch
pipeline.grade_and_quote_passages = fake_grade
pipeline.aggregate_to_discourses = fake_aggregate

def run(query, specs, trace=False):
    return pipeline.grade_passages_by_id(query, specs, limit=10, return_trace=trace)

def reset(m="ok"):
    cache._cache.clear()
    calls["grade"] = 0
    mode["value"] = m

specs = [{"passage_id": "p1", "facet": "what is love"}, {"passage_id": "p2", "facet": "love of god"}]


print("[1] a repeated question grades once")
reset()
first = run("What is love", specs)
second = run("what   is LOVE", specs)                 # normalized like the search cache
check("grader called once", calls["grade"] == 1)
check("repeat returns the same results", first == second and len(first) == 2)

print("[2] trace mode replays the trace tagged cached")
reset()
r1, t1 = run("what is love", specs, trace=True)
r2, t2 = run("what is love", specs, trace=True)
check("grader called once", calls["grade"] == 1)
check("live trace is not tagged", not t1.get("cached"))
check("replayed trace is tagged cached", t2.get("cached") is True and r1 == r2)

print("[3] facets, order and question are all part of the key")
reset()
run("what is love", specs)
run("what is love", [{"passage_id": "p1", "facet": "something else"}, specs[1]])
run("what is love", list(reversed(specs)))
run("what is truth", specs)
check("four distinct inputs, four grader calls", calls["grade"] == 4)

print("[4] degraded or empty grades are never stored")
for m in ("fallback", "unverified", "empty"):
    reset(m)
    run("what is love", specs)
    run("what is love", specs)
    check(f"{m}: grader called on every request", calls["grade"] == 2)

print("[5] a degraded run doesn't poison the next clean one")
reset("fallback")
run("what is love", specs)
mode["value"] = "ok"
run("what is love", specs)
run("what is love", specs)
check("outage, then one live run, then a hit", calls["grade"] == 2)

print("[6] ids that no longer resolve are not cached")
reset()
pipeline.fetch_passages_by_ids = lambda ids: {pid: fake_fetch([pid])[pid] for pid in ids if pid != "p2"}
run("what is love", specs)
run("what is love", specs)
check("partial fetch grades on every request", calls["grade"] == 2)
pipeline.fetch_passages_by_ids = fake_fetch

print("[7] disabled cache grades every time")
reset()
cache.SEMANTIC_CACHE_ENABLED = False
run("what is love", specs)
run("what is love", specs)
cache.SEMANTIC_CACHE_ENABLED = True
check("grader called twice", calls["grade"] == 2)

print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}"))
_sys.exit(1 if fails else 0)
