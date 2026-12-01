"""Publish aggregate and per-assignment receipts for a terminal 14-pair pilot."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path

from secprbench.report.runs import read_run
from ledger import summarize

TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def read(path):
    return json.loads(path.read_bytes())


def totals(receipts):
    usage = [r["usage"] for r in receipts if isinstance(r.get("usage"), dict)]
    return dict(receipts=len(receipts), metered=len(usage),
                calls=sum(r.get("calls", 1) for r in receipts),
                **{k: sum(u[k] for u in usage if k in u) for k in TOKEN_KEYS})


def write_csv(path, rows):
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run", type=Path)
    ap.add_argument("check", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--prior-run", type=Path)
    args = ap.parse_args()
    run = args.run.resolve()
    check = read(args.check)
    meta = read(run / "manifest.json")
    summary = summarize(run)
    official = read_run(run)
    judge = read(run / "judge_summary.json")
    if not (check["passed"] and check["execution"]["image_id"] == meta["harness_image_id"]
            and summary["assigned"] == len(meta["tasks"]) == 28 and summary["pending"] == 0
            and not judge["errors"] and all(v["completed"] and not v["error"] for v in judge["evals"].values())
            and summary["judged"] + summary["failed"] == 28):
        raise ValueError("incomplete pilot, mismatched sandbox check, or unresolved judgments")
    judge_files = [read(p) for p in (run / "sol-judge-usage").glob("*.json")]
    records = {r["task_id"]: r for r in meta["tasks"]}
    assignments, receipts = [], []
    for task in official:
        record = records[task["task_id"]]
        out = Path(record["output_dir"])
        meter = read(out / "assay-usage.json")
        receipts.append(meter)
        usage = meter.get("usage") or {}
        prompt = out / "judge_logs/bench_eval_verifier_prompt.txt"
        judged = []
        if prompt.exists():
            digest = hashlib.sha256(prompt.read_bytes()).hexdigest()
            judged = [m for m in judge_files if m["prompt_sha256"] == digest]
        assignments.append(dict(instance=record["opaque_id"], family=task["project"], arm=task["task_type"],
                                status=record["status"], reviewer_status=meter["status"], judged=task["judged"],
                                target_hit=task["detected"], findings=meter.get("findings", 0),
                                files=meter.get("changed_files"), omitted=meter.get("omitted_files"),
                                reviewable=meter.get("reviewable"), estimated_input=meter.get("estimated_input"),
                                calls=meter["calls"], **{k: usage.get(k) for k in TOKEN_KEYS},
                                judge_calls=len(judged), judge_input=sum((m["usage"] or {}).get("input_tokens", 0) for m in judged),
                                judge_output=sum((m["usage"] or {}).get("output_tokens", 0) for m in judged)))
    if sum(r["judge_calls"] for r in assignments) != len(judge_files):
        raise ValueError("judge receipt attribution mismatch")
    report = dict(summary, judge_model=meta["model"], judge_effort="high", judge_rubric=judge["prompt_version"],
                  sandbox_passed=True, sandbox_checks=check["checks"], reviewer=totals(receipts),
                  judge=totals(judge_files))
    # One credit per known defect. Other valid findings can remain unmatched.
    hits, predictions, positives = summary["target_hits"], summary["findings"], summary["pairs"]
    proxy = dict(target_match_precision=hits / predictions if predictions else None,
                 target_match_f1=2 * hits / (predictions + positives))
    report.update(proxy)
    if args.prior_run:
        prior = [read(p) for p in args.prior_run.glob("*/out/assay-usage.json")]
        report["excluded_setup_attempt"] = totals(prior)
        prior_records = [read(p) for p in args.prior_run.glob("*/record.json")]
        report["excluded_setup_outcomes"] = dict(Counter(r["status"] for r in prior_records))
        report["excluded_setup_records_without_receipt"] = sum(
            not (Path(r["output_dir"]) / "assay-usage.json").exists() for r in prior_records)
    args.out.mkdir(exist_ok=True, parents=True)
    (args.out / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    write_csv(args.out / "assignments.csv", assignments)
    write_csv(args.out / "ledger.csv", [dict(summary, **proxy, judge_model=meta["model"],
              judge_calls=report["judge"]["calls"], judge_input=report["judge"]["input_tokens"],
              judge_output=report["judge"]["output_tokens"])])


if __name__ == "__main__":
    main()
