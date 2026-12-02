"""Measure diff coverage and prompt sizes offline for a frozen development cohort."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from secprbench.materialize.review_input import build_review_input

from rig import freeze


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("checkout", type=Path)
    ap.add_argument("split", choices=("pilot", "smoke", "dev"))
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--pin", type=Path)
    args = ap.parse_args()
    if args.pin:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from assay_pin import load_pin, verify_package
        revision = verify_package(load_pin(args.pin))
    import adapter
    revision = revision if args.pin else adapter.REVISION
    data = args.checkout / "data"
    _, cohorts = freeze((data / "roster.json").read_bytes())
    rows = cohorts[args.split]
    stats = {name: Counter() for name in adapter.CAPS}
    for row in rows:
        for arm in ("buggy", "benign"):
            item = row[arm]
            raw = (data / item["path"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != item["sha256"]:
                raise ValueError("task does not match frozen roster")
            public = build_review_input(json.loads(raw)).model_dump()
            for profile, counts in stats.items():
                receipt = {}
                adapter.review(public, profile, receipt, estimate=True)
                counts["assignments"] += 1
                counts["with_reviewable_text"] += int(receipt["reviewable"])
                counts["all_files_fit"] += int(receipt["reviewable"] and not any(
                    receipt[key] for key in ("omitted_files", "unavailable_files", "truncated_files")))
                counts["sum_estimated_input_if_sent"] += receipt["estimated_input"] if receipt["reviewable"] else 0
    result = dict(cohort=args.split, pairs=len(rows), model=adapter.MODEL, assay_revision=revision,
                  caps=adapter.CAPS, actual_model_calls=0, coverage=stats)
    with args.out.open("x") as output:
        json.dump(result, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()
