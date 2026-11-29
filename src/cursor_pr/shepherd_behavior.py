"""Exact parent/candidate behavior checks provided by operator-selected CI."""
import re

from .scanners import fence

CONFIG = "SHEPHERD_TARGETED_CHECKS"
EXTERNAL_ID_PREFIX = "assay-regression/v1/"


def settings(rows, github, required):
    if not isinstance(rows, dict) or len(rows) > 8:
        raise ValueError(f"{CONFIG} must map up to eight trusted producers to exact check selectors")
    for producer, selector in rows.items():
        if (not isinstance(producer, str) or not isinstance(selector, str) or not re.fullmatch(r"[A-Za-z0-9_./:# -]{1,160}", selector)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]+/.{1,120}", producer) or not producer.isprintable()):
            raise ValueError(f"{CONFIG} has an invalid producer or selector")
        if github and producer not in required:
            raise ValueError(f"{CONFIG} GitHub producers must also be required checks")
    return rows


def github_checks(runs, head, selectors):
    observed = []
    for run in runs:
        producer = f'{run["app"]["id"]}/{run["name"]}'
        selector = selectors.get(producer)
        conclusion = run.get("conclusion")
        if (selector and run.get("head_sha") == head and run.get("status") == "completed"
                and run.get("external_id") == EXTERNAL_ID_PREFIX + selector and conclusion in ("success", "failure")):
            observed.append((producer, selector, conclusion))
    return tuple(sorted(observed))


def gitlab_checks(jobs, suites, pipeline, head, selectors):
    observed = []
    for job in jobs:
        producer = f'{job.get("stage")}/{job.get("name")}'
        selector = selectors.get(producer)
        if (not selector or (job.get("commit") or {}).get("id") != head
                or (job.get("pipeline") or {}).get("id") != pipeline or job.get("allow_failure") is not False):
            continue
        cases = [case.get("status") for suite in suites if suite.get("build_ids") == [job["id"]]
                 for case in suite.get("test_cases", [])
                 if f'{case.get("classname") or ""}/{case.get("name") or ""}' == selector]
        if cases == ["success"] and job.get("status") == "success":
            observed.append((producer, selector, "success"))
        elif len(cases) == 1 and cases[0] in ("failed", "error") and job.get("status") == "failed":
            observed.append((producer, selector, "failure"))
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


def evidence(record, snapshot):
    """Evidence belongs to this candidate and target tip, never to just a green pipeline."""
    baseline = record.get("behavior_parent")
    if baseline is None:
        return ""
    if snapshot is not None and snapshot.head == baseline["candidate"] and snapshot.base == baseline["base"]:
        before = unique(baseline["checks"])
        after = unique(snapshot.behavior)
        verified = [(producer, selector) for (producer, selector), state in before.items()
                    if state == "failure" and after.get((producer, selector)) == "success"]
        if verified:
            matches = ", ".join(f"{fence(producer)} / {fence(selector)}" for producer, selector in verified)
            return (f" Behavior evidence: {matches} failed on parent `{baseline['head']}` and passed on "
                    f"candidate `{snapshot.head}`.")
    return " Behavior evidence remains unproven. No matching targeted failure and success were established."
