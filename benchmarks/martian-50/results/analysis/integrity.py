"""Receipt token usage and comment-shape checks for one Martian run.

    python3 integrity.py RUN

The receipts are read from the tier the run's `export.json` names, and from the one MARTIAN_TIER names
where an older export records none. An export with no comment is an empty sample, and is reported as
one. A review is at the cap where it holds as many findings as the cap its own receipt records, which
is its tier's: six on the mid tier, and twelve on the regular one.
"""
import hashlib
import json
import os
import pathlib
import statistics
import sys

from checks import RESULTS_LOCK, _parse_verified_manifest, shared_lock, verify_export_reviews

run = pathlib.Path(sys.argv[1])
with shared_lock(run / RESULTS_LOCK):
    export = json.loads((run / "export.json").read_text())
    bd_bytes = (run / "scoring/results/benchmark_data.json").read_bytes()
    if export.get("data_sha256") and hashlib.sha256(bd_bytes).hexdigest() != export["data_sha256"]:
        sys.exit(f"{run}: scoring/results/benchmark_data.json does not match export.json's data_sha256; run export.py again")
    data = json.loads(bd_bytes)
    if (run / "manifest.json").exists():
        freeze = json.loads((run / "freeze.json").read_text()) if (run / "freeze.json").exists() else None
        manifest_cases, _, golden_urls = _parse_verified_manifest(run, str(run), export=export, freeze=freeze)
        verify_export_reviews(run, str(run), export, manifest_cases, bd=data, golden_urls=golden_urls)
tier = export.get("tier") or os.environ.get("MARTIAN_TIER", "regular")
recs = [json.loads(p.read_text()) for p in sorted((run / tier / "receipts").glob("*.json"))]
reviewed = export.get("reviewed")
if not recs and (type(reviewed) is not int or reviewed != 0):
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
# The cap is read from each receipt, and not fixed at twelve: a mid-tier review that reached its cap
# of six is at the cap.
caps = sorted({r["max_findings"] for r in recs if r.get("max_findings")})
at = [sum(len(r.get("findings") or []) >= cap for r in recs if r.get("max_findings") == cap) for cap in caps]
unrecorded = sum(not r.get("max_findings") for r in recs)
if not caps:
    capped = "cases at the cap: no receipt records one"
elif len(caps) == 1:
    capped = f"cases at the {caps[0]}-finding cap: {at[0]}"
else:
    capped = "cases at the cap: " + ", ".join(f"{count} of {cap}" for count, cap in zip(at, caps))
if unrecorded and caps:
    capped += f" ({unrecorded} record{'s' if unrecorded == 1 else ''} none)"
print("  findings dropped by the harness:", sum(len(r.get("dropped") or []) for r in recs), "|", capped)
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
