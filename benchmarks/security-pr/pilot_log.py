"""Publish aggregate and per-assignment receipts for a terminal 14-pair pilot."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path

from secprbench.config import BackendSpec
from secprbench.harnesses.contract import HarnessSpec
from secprbench.report.runs import read_run
from ledger import summarize
from rig import BACKEND, PILOT_SHA, PROFILES, bind_manifest, harness_spec

TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def read(path):
    return json.loads(path.read_bytes())


def totals(receipts):
    usage = [r["usage"] for r in receipts if isinstance(r.get("usage"), dict)]
    counts = {key: [u[key] for u in usage if type(u.get(key)) is int] for key in TOKEN_KEYS}
    return dict(receipts=len(receipts), metered=len(usage),
                token_field_coverage={key: len(values) for key, values in counts.items()},
                calls=sum(r.get("calls", 1) for r in receipts),
                **{key: sum(values) if values else None for key, values in counts.items()})


def validate_judge(verdict, matched, reports):
    if (verdict.get("eval_model") != "gpt-6.2-sol" or verdict.get("eval_backend") != "codex-chatgpt-sol62-v1"
            or verdict.get("reasoning_effort") != "high" or verdict.get("prompt_version") != "criteria-first-v1"):
        raise ValueError("unexpected judge configuration")
    if any(r.get("model") != "gpt-6.2-sol" or r.get("effort") != "high" or r.get("role") != "judge"
           for r in matched):
        raise ValueError("unexpected judge receipt")
    if reports and not any(r.get("completed") and (r.get("usage") or {}).get("output_tokens", 0) > 0 for r in matched):
        raise ValueError("missing completed Sol judge receipt")
    if not reports and (matched or verdict.get("verification_method") != "empty-output"):
        raise ValueError("invalid empty judgment")


def bind_configuration(meta, check, revision=None):
    """Require the run to use the frozen harness and backend, and the sandbox check to match the run.

    SecPRBench's check report names the backend and harness and records the image ID, but not their
    full specifications, so the check is bound by those three and the run by its full specifications."""
    command = meta["harness_spec"].get("command") or []
    profile = command[command.index("--profile") + 1] if "--profile" in command[:-1] else None
    if profile not in PROFILES:
        raise ValueError("run uses an unknown harness profile")
    harness = dict(vars(HarnessSpec(**harness_spec(profile, revision))), image=meta["harness_image_id"])
    backend = BackendSpec.model_validate(BACKEND).model_dump()
    if (meta["harness_spec"] != harness or meta["backend_spec"] != backend
            or meta["harness"] != harness["name"] or meta["backend"] != backend["name"]
            or meta["model"] != backend["model"] or check.get("harness") != meta["harness"]
            or check.get("backend") != meta["backend"]
            or check["execution"]["image_id"] != meta["harness_image_id"]):
        raise ValueError("run or sandbox check does not use the frozen harness and backend configuration")


def assignment_usage(receipts, key):
    values = [(r.get("usage") or {}).get(key) for r in receipts]
    return sum(values) if all(type(v) is int for v in values) else None


def reviewer_receipt(run, record, judged):
    out = run / record["output_dir"]
    path = out / "assay-usage.json"
    if path.is_file():
        meter = read(path)
        if meter["instance_id"] != record["opaque_id"]:
            raise ValueError("receipt belongs to a different assignment")
        return out, meter
    if judged:
        raise ValueError("missing receipt for a judged assignment")
    return out, {}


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
    ap.add_argument("--roster", type=Path, required=True, help="the frozen pilot.json from rig.py")
    ap.add_argument("--prior-run", type=Path)
    ap.add_argument("--pin", type=Path, help="assay-pin.json from prepare.sh")
    args = ap.parse_args()
    pin = read(args.pin) if args.pin else None
    revision = pin["commit"] if pin and pin["tag"] is not None else None
    run = args.run.resolve()
    check = read(args.check)
    meta = read(run / "manifest.json")
    summary = summarize(run)
    official = read_run(run)
    judge = read(run / "judge_summary.json")
    roster = args.roster.read_bytes()
    if hashlib.sha256(roster).hexdigest() != PILOT_SHA:
        raise ValueError("expected the frozen 14-pair pilot roster")
    bind_manifest(meta, json.loads(roster))
    bind_configuration(meta, check, revision)
    if not (check["passed"] and check["execution"]["image_id"] == meta["harness_image_id"]
            and meta["roster_sha256"] == PILOT_SHA and meta["model"] == "gpt-6.2-sol"
            and summary["assigned"] == len(meta["tasks"]) == 28 and summary["pending"] == 0
            and not judge["errors"] and all(v["completed"] and not v["error"] for v in judge["evals"].values())
            and summary["judged"] + summary["failed"] == 28):
        raise ValueError("incomplete pilot, mismatched sandbox check, or unresolved judgments")
    judge_files = [read(p) for p in (run / "sol-judge-usage").glob("*.json")]
    records = {r["task_id"]: r for r in meta["tasks"]}
    assignments, receipts = [], []
    for task in official:
        record = records[task["task_id"]]
        out, meter = reviewer_receipt(run, record, task["judged"])
        if meter and pin and meter.get("assay_revision") != pin["commit"]:
            raise ValueError("reviewer receipt differs from the requested Assay commit")
        if meter:
            receipts.append(meter)
        usage = meter.get("usage") or {}
        prompt = out / "judge_logs/bench_eval_verifier_prompt.txt"
        judged = []
        if prompt.exists():
            digest = hashlib.sha256(prompt.read_bytes()).hexdigest()
            judged = [m for m in judge_files if m["prompt_sha256"] == digest]
        if task["judged"]:
            validate_judge(judge["evals"][task["task_id"]], judged, task["reports"])
        assignments.append(dict(instance=record["opaque_id"], family=task["project"], arm=task["task_type"],
                                status=record["status"], reviewer_status=meter.get("status", "missing-receipt"), judged=task["judged"],
                                target_hit=task["detected"], findings=meter.get("findings", 0),
                                files=meter.get("changed_files"), omitted=meter.get("omitted_files"),
                                reviewable=meter.get("reviewable"), estimated_input=meter.get("estimated_input"),
                                calls=meter.get("calls"), **{k: usage.get(k) for k in TOKEN_KEYS},
                                judge_calls=len(judged), judge_input=assignment_usage(judged, "input_tokens"),
                                judge_output=assignment_usage(judged, "output_tokens")))
    if sum(r["judge_calls"] for r in assignments) != len(judge_files):
        raise ValueError("judge receipt attribution mismatch")
    report = dict(summary, judge_model=meta["model"], judge_effort="high", judge_rubric=judge["prompt_version"],
                  sandbox_passed=True, sandbox_checks=check["checks"], reviewer=totals(receipts),
                  judge=totals(judge_files))
    # One credit per known defect. Other valid findings can remain unmatched.
    hits, predictions, positives = summary["target_hits"], summary["findings"], summary["pairs"]
    proxy = dict(target_match_precision=hits / predictions if predictions else None,
                 target_match_f1=2 * hits / (predictions + positives))
    if pin:
        if not receipts:
            raise ValueError("no reviewer receipt verifies the requested Assay commit")
        identity = dict(assay_tag=pin["tag"], assay_commit=pin["commit"])
        summary.update(identity)
        report.update(identity)
        for row in assignments:
            row.update(identity)
    report.update(proxy)
    if args.prior_run:
        if args.prior_run.resolve() == run:
            raise ValueError("excluded setup must be a separate run")
        prior_meta = read(args.prior_run / "manifest.json")
        if pin and prior_meta["harness_image_id"] != meta["harness_image_id"]:
            raise ValueError("excluded setup used a different reviewer image")
        if prior_meta["roster_sha256"] != PILOT_SHA or prior_meta["model"] != meta["model"]:
            raise ValueError("excluded setup run does not match the pilot")
        prior = [read(p) for p in args.prior_run.glob("*/out/assay-usage.json")]
        report["excluded_setup_attempt"] = totals(prior)
        prior_records = [read(p) for p in args.prior_run.glob("*/record.json")]
        report["excluded_setup_outcomes"] = dict(Counter(r["status"] for r in prior_records))
        report["excluded_setup_records_without_receipt"] = sum(
            not (args.prior_run / r["output_dir"] / "assay-usage.json").exists() for r in prior_records)
    args.out.mkdir(exist_ok=True, parents=True)
    (args.out / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    write_csv(args.out / "assignments.csv", assignments)
    write_csv(args.out / "ledger.csv", [dict(summary, **proxy, judge_model=meta["model"],
              judge_calls=report["judge"]["calls"], judge_input=report["judge"]["input_tokens"],
              judge_output=report["judge"]["output_tokens"])])


if __name__ == "__main__":
    main()
