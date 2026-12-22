#!/usr/bin/env python3
"""What a search does with a question that has no answer.

`tools/locomo_to_memories.py` and `tools/longmemeval_to_memories.py` write an
`evalset-abstention.json` next to the answerable one: LoCoMo category 5 (446
adversarial questions) and LongMemEval's `_abs` instances (30). They cannot
be scored by recall — there is nothing to retrieve — but the payload can be
looked at: does the search come back with any lexical evidence at all, or
only with the vector layer's nearest neighbours, which it labels
`[no word match]`?

That is what this scans, one query at a time, through `mem search --json` so
it sees exactly what `search_memory` ranks:

    python3 tools/abstention_scan.py --db bench.db --evalset bench/evalset-abstention.json

Without a pack the same distinction is visible as empty results: a query
with no lexical evidence returns nothing. With a pack installed it returns
vector-only candidates, every one of them carrying `[no word match]`. So the
two numbers to read are `lexical` (any candidate has at least one matched
word) and `all_no_match` (the payload is only the vector tail).
"""
import argparse
import json
import pathlib
import subprocess
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--evalset", required=True)
    ap.add_argument("--mem", default="target/release/mem")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--out", default="", help="write per-case rows as JSON here")
    a = ap.parse_args()

    cases = json.loads(pathlib.Path(a.evalset).read_text(encoding="utf-8"))["cases"]
    rows = []
    started = time.time()
    for i, c in enumerate(cases, 1):
        out = subprocess.run(
            [a.mem, "--db", a.db, "search", c["query"], "--project", c["project"],
             "--limit", str(a.limit), "--json"],
            capture_output=True, text=True,
        )
        if out.returncode != 0:
            print(f"[{i}/{len(cases)}] {c['id']}: mem failed: {out.stderr[:200]}",
                  file=sys.stderr)
            continue
        data = json.loads(out.stdout)
        results = data.get("results", [])
        lexical = [r for r in results if (r.get("words_total") or 0) > 0
                   and (r.get("words_matched") or 0) > 0]
        rows.append({
            "id": c["id"],
            "kind": c.get("kind"),
            "query": c["query"],
            "project": c["project"],
            "returned": len(results),
            "lexical_candidates": len(lexical),
            "top1_lexical": bool(results and (results[0].get("words_total") or 0) > 0
                                and (results[0].get("words_matched") or 0) > 0),
        })
        if i % 50 == 0:
            print(f"  {i}/{len(cases)} ({time.time() - started:.0f}s)", file=sys.stderr)

    n = len(rows)
    def pct(k: int) -> str:
        return f"{k:>4}/{n} = {100 * k / max(n, 1):5.1f} %"

    print(f"{n} abstention queries, {a.db} ({a.evalset})")
    print(f"  any lexical candidate   {pct(sum(1 for r in rows if r['lexical_candidates'] > 0))}")
    print(f"  top-1 has a matched word {pct(sum(1 for r in rows if r['top1_lexical']))}")
    print(f"  all candidates no match  {pct(sum(1 for r in rows if r['returned'] > 0 and r['lexical_candidates'] == 0))}")
    print(f"  returned nothing          {pct(sum(1 for r in rows if r['returned'] == 0))}")
    cands = sorted(r["returned"] for r in rows)
    if cands:
        print(f"  candidates per query: median {cands[n // 2]}, min {cands[0]}, max {cands[-1]}")
    if a.out:
        pathlib.Path(a.out).write_text(
            json.dumps({"db": a.db, "evalset": a.evalset, "n": n, "rows": rows},
                       ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
