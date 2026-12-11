"""Receipt token usage and comment-shape checks for one Martian run.

    python3 integrity.py RUN

The receipts are read from the tier the run's `export.json` names, and from the one MARTIAN_TIER names
where an older export records none. An export with no comment is an empty sample, and is reported as
one.
"""
import json
import os
import pathlib
import statistics
import sys

run = pathlib.Path(sys.argv[1])
export = json.loads((run / "export.json").read_text())
tier = export.get("tier") or os.environ.get("MARTIAN_TIER", "regular")
recs = [json.loads(p.read_text()) for p in sorted((run / tier / "receipts").glob("*.json"))]
if not recs:
    sys.exit(f"no receipts on the {tier} tier in {run}; the tier is read from the export, and from MARTIAN_TIER where it records none")


def usage(r):
    u = r.get("model_usage") or {}
    if "cache_creation_input_tokens" in u or "cache_read_input_tokens" in u:
        total = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
        cached = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
        return total, cached, u.get("output_tokens", 0), (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)
    return (u.get("input_tokens", 0), u.get("cached_input_tokens", 0), u.get("output_tokens", 0), u.get("reasoning_output_tokens", 0))


rows = [usage(r) for r in recs]
print("  input %d | cached %d | output %d | reasoning %d" % tuple(sum(x[i] for x in rows) for i in range(4)))
print("  findings dropped by the harness:", sum(len(r.get("dropped") or []) for r in recs),
      "| cases at the 12-finding cap:", sum(len(r.get("findings") or []) >= 12 for r in recs))
data = json.loads((run / "scoring/results/benchmark_data.json").read_text())
tool = export["tool"]
ends = set(".!?)`\"'_:")
lens, unfinished = [], []
for url, entry in data.items():
    for review in entry["reviews"]:
        if review["tool"] != tool:
            continue
        for c in review["review_comments"]:
            body = c["body"].strip()
            lens.append(len(body))
            if body and body[-1] not in ends:
                unfinished.append(body[-60:])
# A partial export, made before any review is published, holds no comment; one holds one. Quantiles
# are of two at the least.
if not lens:
    shape = "no comment"
elif len(lens) == 1:
    shape = f"chars {lens[0]}"
else:
    q = statistics.quantiles(lens, n=10)
    shape = f"chars median {statistics.median(lens):.0f}, p90 {q[8]:.0f}, max {max(lens)}, min {min(lens)}"
print(f"  comments {len(lens)} | {shape} | not ending in punctuation: {len(unfinished)}")
for tail in unfinished[:3]:
    print("     ...", tail.replace("\n", " "))
