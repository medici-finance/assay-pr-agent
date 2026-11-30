"""Exact parent/candidate behavior checks provided by operator-selected CI."""
import json
import re

from .scanners import fence

CONFIG = "SHEPHERD_TARGETED_CHECKS"
EXTERNAL_ID_PREFIX = "assay-regression/v1/"
RESULT_PREFIX = "assay-regression-result/v1/"
GITLAB_ARTIFACT = "assay-regression.json"


def settings(rows, github, required):
    if not isinstance(rows, dict) or len(rows) > 8:
        raise ValueError(f"{CONFIG} must map up to eight trusted producers to exact check selectors")
    for producer, selector in rows.items():
        shape = r"[1-9][0-9]*/.{1,120}" if github else r"[^/]{1,120}/.{1,120}"
        if not isinstance(producer, str) or not re.fullmatch(shape, producer) or not producer.isprintable():
            raise ValueError(f"{CONFIG} has an invalid producer")
        parts = [selector] if github else selector
        if (not isinstance(parts, list) or len(parts) != (1 if github else 2)
                or any(not isinstance(value, str) or not 0 < len(value) <= 120 or not value.isprintable()
                       for value in parts)):
            raise ValueError(f"{CONFIG} has an invalid selector")
        if github and producer not in required:
            raise ValueError(f"{CONFIG} GitHub producers must also be required checks")
    return rows


def github_checks(runs, head, base, selectors):
    observed = []
    for run in runs:
        producer = f'{run["app"]["id"]}/{run["name"]}'
        selector = selectors.get(producer)
        conclusion, run_id = run.get("conclusion"), run.get("id")
        if (not selector or run.get("head_sha") != head or run.get("status") != "completed"
                or run.get("external_id") != EXTERNAL_ID_PREFIX + base + "/" + selector
                or conclusion not in ("success", "failure") or type(run_id) is not int or run_id <= 0):
            continue
        # The check can fail before the selected case starts. Require the app's
        # explicit result for the case in this exact run as well as its conclusion.
        result = f"{RESULT_PREFIX}{head}/{base}/{run_id}/{selector}/{conclusion}"
        output = run.get("output")
        if isinstance(output, dict) and output.get("text") == result:
            observed.append((producer, selector, conclusion))
    return tuple(sorted(observed))


def gitlab_checks(jobs, pipeline, head, base, selectors, read_artifact):
    # Inspect all current job states so a retried, pending or duplicated producer
    # cannot be hidden by selecting only completed jobs.
    by_producer = {}
    for job in jobs:
        stage, name = job.get("stage"), job.get("name")
        if not isinstance(stage, str) or "/" in stage or not isinstance(name, str):
            continue
        producer = f"{stage}/{name}"
        if producer in selectors:
            by_producer[producer] = None if producer in by_producer else job

    observed = []
    for producer, job in by_producer.items():
        if not job:
            continue
        job_id = job.get("id")
        status = {"success": "success", "failed": "failure"}.get(job.get("status"))
        if (type(job_id) is not int or job_id <= 0 or not status or job.get("allow_failure") is not False
                or (job.get("commit") or {}).get("id") != head
                or (job.get("pipeline") or {}).get("id") != pipeline):
            continue
        expected = {"schema": 1, "job_id": job_id, "pipeline_id": pipeline, "head": head, "target": base,
                    "selector": selectors[producer], "outcome": status}
        result = read_artifact(job_id)
        if (isinstance(result, dict) and all(type(result.get(key)) is int for key in ("schema", "job_id", "pipeline_id"))
                and result == expected):
            observed.append((producer, json.dumps(selectors[producer], ensure_ascii=False), status))
    return tuple(sorted(observed))


def unique(rows):
    """Duplicate or conflicting observations cannot establish a check outcome."""
    states = {}
    duplicate = set()
    for producer, selector, state in rows:
        key = producer, selector
        if key in states:
            duplicate.add(key)
        states[key] = state
    return {key: state for key, state in states.items() if key not in duplicate}


def plural(checks):
    return f"{len(checks)} targeted {'check' if len(checks) == 1 else 'checks'}"


def summary(checks, sentence):
    matches = ", ".join(f"{fence(producer)} / {fence(selector)}" for producer, selector in checks)
    return f" {sentence}" + (f" Matching checks: {matches}." if len(matches.encode("utf-8")) <= 512 else "")


def selected(configured):
    """The (producer, selector) keys the current setting collects, as observations name them."""
    return {(producer, selector if isinstance(selector, str) else json.dumps(selector, ensure_ascii=False))
            for producer, selector in configured.items()}


def evidence(record, snapshot, configured=None):
    """Evidence belongs to this candidate and target tip, never to just a green pipeline.

    With configured, the current setting, baseline cases it no longer selects are left out: the
    candidate cannot have a result for them."""
    baseline = record.get("behavior_parent")
    if baseline is None:
        return ""
    if snapshot is not None and snapshot.head == baseline["candidate"] and snapshot.base == baseline["base"]:
        before = unique(baseline["checks"])
        if configured is not None:
            keys = selected(configured)
            before = {key: state for key, state in before.items() if key in keys}
        after = unique(snapshot.behavior)
        verified = [(producer, selector) for (producer, selector), state in before.items()
                    if state == "failure" and after.get((producer, selector)) == "success"]
        # A case that passed on the parent must still pass, not merely lack a failing result: a
        # missing or ambiguous result can hide a case the candidate broke.
        passed = [key for key, state in before.items() if state == "success"]
        broken = [key for key in passed if after.get(key) == "failure"]
        unobserved = [key for key in passed if after.get(key) not in ("success", "failure")]
        if broken or unobserved:
            # A targeted case the candidate broke, or left without a result, outweighs one it fixed.
            receipt = " Behavior evidence remains unproven."
            if broken:
                receipt += summary(broken, f"{plural(broken)} passed on parent `{baseline['head']}` and failed on "
                                           f"candidate `{snapshot.head}`.")
            if unobserved:
                receipt += summary(unobserved, f"{plural(unobserved)} that passed on parent `{baseline['head']}` "
                                               f"{'has' if len(unobserved) == 1 else 'have'} no unique result on "
                                               f"candidate `{snapshot.head}`.")
            return receipt
        if verified:
            count = len(verified)
            return " Behavior evidence:" + summary(verified, f"{count} targeted {'check' if count == 1 else 'checks'} "
                                                   f"failed on parent `{baseline['head']}` and passed on candidate "
                                                   f"`{snapshot.head}`.")
    return " Behavior evidence remains unproven. No matching targeted failure and success were established."
