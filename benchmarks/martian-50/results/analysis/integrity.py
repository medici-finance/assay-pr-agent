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

from checks import RESULTS_LOCK, _parse_verified_manifest, key_of, load_case_receipt, receipt_usage, shared_lock, verify_export_reviews

def published_receipt_keys(run, tier, export, manifest_cases):
    """Receipt stems for cases with a published review in the verified export, or None when an older
    minimal export names neither a manifest nor per-case review status."""
    cases_by_key = export.get("cases_by_key")
    without = set(export.get("without_review") or ())
    if manifest_cases is not None:
        manifest_keys = [key_of(c) for c in manifest_cases]
        if isinstance(cases_by_key, dict):
            return [k for k in manifest_keys if k not in without
                    and isinstance(cases_by_key.get(k), dict) and cases_by_key[k].get("state") is not None]
        findings_dir = run / tier / "findings"
        if findings_dir.is_dir() or export.get("reviews_sha256"):
            return [k for k in manifest_keys if k not in without and (findings_dir / f"{k}.json").exists()]
        return [k for k in manifest_keys if k not in without]
    if isinstance(cases_by_key, dict):
        return sorted(k for k, row in cases_by_key.items()
                      if k not in without and isinstance(row, dict) and row.get("state") is not None)
    reviewed = export.get("reviewed")
    if type(reviewed) is int and reviewed == 0:
        return []
    if isinstance(export.get("without_review"), list):
        return [p.stem for p in sorted((run / tier / "receipts").glob("*.json")) if p.stem not in without]
    return None


run = pathlib.Path(sys.argv[1])
with shared_lock(run / RESULTS_LOCK):
    export = json.loads((run / "export.json").read_text())
    bd_bytes = (run / "scoring/results/benchmark_data.json").read_bytes()
    if export.get("data_sha256") is not None and hashlib.sha256(bd_bytes).hexdigest() != export["data_sha256"]:
        sys.exit(f"{run}: scoring/results/benchmark_data.json does not match export.json's data_sha256; run export.py again")
    data = json.loads(bd_bytes)
    manifest_cases = None
    freeze = json.loads((run / "freeze.json").read_text()) if (run / "freeze.json").exists() else None
    has_provenance = (
        export.get("manifest_sha256") is not None
        or export.get("reviews_sha256") is not None
        or (isinstance(freeze, dict) and freeze.get("manifest_sha256") is not None)
    )
    if (run / "manifest.json").exists():
        manifest_cases, _, golden_urls = _parse_verified_manifest(run, str(run), export=export, freeze=freeze)
        verify_export_reviews(run, str(run), export, manifest_cases, bd=data, golden_urls=golden_urls)
    elif has_provenance:
        sys.exit(f"{run}: manifest.json is missing while export.json or freeze.json records provenance digests; "
                 "restore manifest.json before running integrity.py")
    tier = export.get("tier") or os.environ.get("MARTIAN_TIER", "regular")
    receipts_dir = run / tier / "receipts"
    expected_keys = published_receipt_keys(run, tier, export, manifest_cases)
    if expected_keys is not None:
        recs = [load_case_receipt(run, str(run), tier, key, export=export) for key in expected_keys]
    else:
        stems = sorted({p.stem for p in receipts_dir.glob("*.json")}) if receipts_dir.is_dir() else []
        recs = [load_case_receipt(run, str(run), tier, key, export=export) for key in stems]
reviewed = export.get("reviewed")
if not recs and (type(reviewed) is not int or reviewed != 0):
    sys.exit(f"no receipts on the {tier} tier in {run}; the tier is read from the export, and from MARTIAN_TIER where it records none")


def usage(r):
    return receipt_usage(r, include_cache_write=True)
rows = [usage(r) for r in recs]
print("  input %d | cache_read %d | cache_write %d | output %d | reasoning %d" % tuple(sum(x[i] for x in rows) for i in range(5)))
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
