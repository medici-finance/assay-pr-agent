"""Recompute the two historical baselines from their compact, public assignment ledgers."""
from collections import Counter
import csv
import hashlib
import json
import math
from statistics import mean
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def total(records, field):
    return sum(int(row[field] or 0) for row in records)


def verify_partial(records, field, expected, calls):
    """Check a token column against its published total.

    A blank cell on an assignment that made no calls is zero. A blank cell on an assignment that
    made calls is an unmetered call: the published total still counts every metered call, so the
    known cells give only a lower bound. Without such a cell the total must match exactly."""
    known = sum(int(row[field]) for row in records if row[field])
    unmetered = any(not row[field] and int(row[calls] or 0) > 0 for row in records)
    if expected is None:
        if known:
            raise ValueError(f"{field}: calculated {known}, expected no metered usage")
    elif not unmetered:
        verify(known, expected, field)
    elif known > expected:
        raise ValueError(f"{field}: known assignments exceed the total {expected}")


def verify(actual, expected, label):
    if not math.isclose(actual, expected, rel_tol=1e-12):
        raise ValueError(f"{label}: calculated {actual}, expected {expected}")


def verify_recorded(records, field, expected):
    """Check a count column whose cell is blank where the receipt recorded no such field.

    The published total sums the recorded cells, so it must match exactly, and the blank cells must be
    the published count of receipts without the field. A blank is never read as zero."""
    recorded = sum(bool(row[field]) for row in records)  # A recorded zero is a recorded value.
    known = sum(int(row[field]) for row in records if row[field])
    if expected["total"] is None:
        if recorded:
            raise ValueError(f"{field}: recorded on {recorded} receipts, expected on none")
    else:
        verify(known, expected["total"], field)
    verify(len(records) - recorded, expected["without"], f"{field} without the field")


def verify_dropped(records, accounting):
    """Every dropped-reason column is published, every published reason has its column, and the reasons
    on a row add up to its dropped count."""
    columns = sorted(column for column in records[0] if column.startswith("dropped_"))
    if columns != sorted("dropped_" + reason.replace(" ", "_") for reason in accounting["dropped_by_reason"]):
        raise ValueError(f"dropped reasons: ledger {columns}, expected {sorted(accounting['dropped_by_reason'])}")
    for reason, counts in accounting["dropped_by_reason"].items():
        verify_recorded(records, "dropped_" + reason.replace(" ", "_"), counts)
    for row in records:
        reasons = sum(int(row[column] or 0) for column in columns)
        if row["dropped"]:
            verify(reasons, int(row["dropped"]), "dropped by reason")
        elif reasons:
            raise ValueError("a dropped reason is recorded where the receipt has no dropped list")


def regular():
    path = ROOT / "reviewbench-219/results"
    summary = json.loads((path / "results.json").read_bytes())
    records = rows(path / "assignments.csv")
    cohorts = []
    for tier in ("regular", "max"):
        selected = [row for row in records if row["tier"] == tier]
        cases = {row["case"] for row in selected}
        if len(cases) != 219 or len(selected) != 219:
            raise ValueError(f"incomplete or duplicate {tier} records")
        cohorts.append(cases)
        published = summary["tiers"][tier]
        verify(total(selected, "findings"), published["paired_findings"], "findings")
        verify(total(selected, "calls"), published["paired_model_calls"], "calls")
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            verify(total(selected, key), published["reported_tokens"][key], key)
        for severity in ("all", "high", "medium", "low"):
            scores = published["grounded"][severity]
            for key in ("matchedTP", "matched", "coveredTP", "goldenTP"):
                verify(total(selected, f"{severity}_{key}"), scores[key], key)
            p = scores["matchedTP"] / scores["matched"]
            r = scores["coveredTP"] / scores["goldenTP"]
            f1 = 2 * p * r / (p + r) if p + r else 0
            for key, value in (("precision", p), ("recall", r), ("f1", f1)):
                verify(value, scores["micro"][key], f"{tier}/{severity}/{key}")
            macro_p = mean(int(row[f"{severity}_matchedTP"]) / int(row[f"{severity}_matched"])
                           for row in selected if int(row[f"{severity}_matched"]))
            macro_r = mean(int(row[f"{severity}_coveredTP"]) / int(row[f"{severity}_goldenTP"])
                           for row in selected if int(row[f"{severity}_goldenTP"]))
            macro_f1 = 2 * macro_p * macro_r / (macro_p + macro_r) if macro_p + macro_r else 0
            for key, value in (("precision", macro_p), ("recall", macro_r), ("f1", macro_f1)):
                verify(value, scores["macro"][key], f"{tier}/{severity}/macro/{key}")
        # Strict precision counts an unmatched finding as a false positive: TP over all findings. Both
        # precisions and the unmatched count come from the same ledger cells.
        accounting = published["accounting"]
        findings, tp = total(selected, "findings"), published["grounded"]["all"]["matchedTP"]
        verify(accounting["findings"], findings, "accounting findings")
        verify(accounting["matchedTP"], tp, "accounting TP")
        verify(total(selected, "unmatched"), findings - published["grounded"]["all"]["matched"], "unmatched = findings − matched")
        verify(accounting["unmatched"], total(selected, "unmatched"), "unmatched")
        verify(accounting["strict_precision"], tp / findings, f"{tier}/strict precision")
        for column, expected in (("dropped", accounting["dropped"]), ("omitted", accounting["omitted"]),
                                 ("degraded_files", accounting["degraded_files"]), ("unverified", accounting["unverified"]),
                                 ("unlabelled", accounting["unlabelled"]),
                                 ("cap_omitted", accounting["cap_omitted"]),
                                 ("verification_before", accounting["verification"]["verification_before"]),
                                 ("verification_after", accounting["verification"]["verification_after"])):
            verify_recorded(selected, column, expected)
        if dict(Counter(row["verification_state"] for row in selected)) != accounting["verification"]["states"]:
            raise ValueError(f"{tier}/verification states: ledger {dict(Counter(row['verification_state'] for row in selected))}, "
                             f"expected {accounting['verification']['states']}")
        verify_dropped(selected, accounting)
        print(f"{tier}: 219 PRs, {published['grounded']['all']['micro']['f1']:.2%} grounded F1, "
              f"grounded P {published['grounded']['all']['micro']['precision']:.1%} / strict P {accounting['strict_precision']:.1%}")
    identity = hashlib.sha256("\n".join(sorted(cohorts[0])).encode()).hexdigest()
    if identity != "2244922973e75c87a0b5401f5ed5a9f16a7ad11898a6d359932129d47da83486":
        raise ValueError("regular ledger differs from the frozen case identifiers")
    if cohorts[0] != cohorts[1] or len(records) != 438:
        raise ValueError("Regular and Max must cover the same cases")


def security():
    path = ROOT / "security-pr/runs/2026-12-01-basic-sol62"
    records = rows(path / "assignments.csv")
    summary = json.loads((path / "summary.json").read_bytes())
    ledger, = rows(path / "ledger.csv")
    positives = [r for r in records if r["arm"] == "buggy"]
    if len(records) != 28 or len({r["instance"] for r in records}) != 28 or len(positives) != 14 or sum(r["arm"] == "benign" for r in records) != 14:
        raise ValueError("unexpected security cohort")
    hits = sum(r["target_hit"] == "True" for r in positives)
    findings = total(records, "findings")
    for field, value in (("target_recall", hits / len(positives)),
                         ("target_match_precision", hits / findings),
                         ("target_match_f1", 2 * hits / (findings + len(positives)))):
        verify(value, summary[field], field)
        verify(value, float(ledger[field]), field)
    verify(total(records, "calls"), summary["reviewer"]["calls"], "calls")
    for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
        verify_partial(records, key, summary["reviewer"][key], "calls")
    verify(total(records, "judge_calls"), summary["judge"]["calls"], "judge_calls")
    for col, key in (("judge_input", "input_tokens"), ("judge_output", "output_tokens")):
        verify_partial(records, col, summary["judge"][key], "judge_calls")
    print(f"security: {hits}/14 target hits, {summary['target_match_f1']:.2%} target-match F1")


if __name__ == "__main__":
    regular()
    security()
