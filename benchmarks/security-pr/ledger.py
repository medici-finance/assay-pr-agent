"""Export one aggregate CSV row per official Assay run; keep judge spend separate."""
import argparse
import csv
import json
from pathlib import Path
import sys

from secprbench.report.runs import read_run


def summarize(run):
    manifest = json.loads((run / "manifest.json").read_bytes())
    rows = read_run(run)
    introducing = [r for r in rows if r["task_type"] == "buggy"]
    repaired = [r for r in rows if r["task_type"] == "benign"]
    if not introducing or {(r["project"], r["bug_id"]) for r in introducing} != {
        (r["project"], r["bug_id"]) for r in repaired
    } or len(repaired) != len(introducing) or len(rows) != 2 * len(introducing):
        raise ValueError("expected both arms of every assigned pair")
    receipts = []
    for row in rows:
        if row["source"]:
            path = Path(row["source"]) / "assay-usage.json"
            if path.is_file():
                receipts.append(json.loads(path.read_bytes()))
    profile = manifest["harness_spec"]["command"]
    profile = profile[profile.index("--profile") + 1]
    budget = {"basic": 6000, "native-width": 12000, "max-width": 60000}[profile]
    if any(r["profile"] != profile or r["budget"] != budget or r["model"] != manifest["model"] for r in receipts):
        raise ValueError("mixed receipts in run")
    meters = [r["usage"] for r in receipts if isinstance(r["usage"], dict)]
    def total(key):
        counts = [u[key] for u in meters if type(u.get(key)) is int]
        return sum(counts) if counts else None

    hits = sum(r["detected"] for r in introducing)
    return dict(run=run.name, first_receipt_utc=min((r["timestamp"] for r in receipts), default=None),
                model=manifest["model"], experiment=f"diff-only/{profile}", budget_per_call=budget,
                roster_sha256=manifest["roster_sha256"], image=manifest["harness_image_id"],
                assigned=len(rows), receipts=len(receipts), metered=len(meters),
                recorded_calls=sum(r["calls"] for r in receipts) if receipts else None,
                recorded_input=total("input_tokens"), recorded_cached_input=total("cached_input_tokens"),
                recorded_output=total("output_tokens"), pairs=len(introducing),
                judged=sum(r["judged"] for r in rows), pending=sum(r["run_status"] == "pending" for r in rows),
                failed=sum(r["run_status"] not in ("pending", "succeeded", "completed", "success") for r in rows),
                target_hits=hits, target_recall=hits / len(introducing),
                repaired_target_hits=sum(r["detected"] for r in repaired),
                findings=sum(r["reports"] or 0 for r in rows), precision=None, f1=None)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("runs", nargs="+", type=Path)
    args = ap.parse_args()
    records = [summarize(run.resolve()) for run in args.runs]
    writer = csv.DictWriter(sys.stdout, fieldnames=records[0])
    writer.writeheader()
    writer.writerows(records)
