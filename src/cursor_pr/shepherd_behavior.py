"""Exact parent/candidate behavior checks provided by operator-selected CI."""
from collections import Counter
import json
import re

from .scanners import fence

CONFIG = "SHEPHERD_TARGETED_CHECKS"
EXTERNAL_ID_PREFIX = "assay-regression/v1/"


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
        conclusion = run.get("conclusion")
        if (selector and run.get("head_sha") == head and run.get("status") == "completed"
                and run.get("external_id") == EXTERNAL_ID_PREFIX + base + "/" + selector and conclusion in ("success", "failure")):
            observed.append((producer, selector, conclusion))
    return tuple(sorted(observed))


def gitlab_candidates(jobs, pipeline, head, selectors):
    for job in jobs:
        stage, name = job.get("stage"), job.get("name")
        if not isinstance(stage, str) or "/" in stage or not isinstance(name, str):
            continue  # A stage cannot contain the separator used in configured producer keys.
        producer = f"{stage}/{name}"
        selector = selectors.get(producer)
        if (selector and (job.get("commit") or {}).get("id") == head
                and (job.get("pipeline") or {}).get("id") == pipeline and job.get("allow_failure") is False
                and job.get("status") in ("success", "failed")):
            yield job, producer, selector


def gitlab_checks(jobs, suites, pipeline, head, base, selectors):
    observed = []
    for job, producer, selector in gitlab_candidates(jobs, pipeline, head, selectors):
        cases = [case.get("status") for suite in suites if suite.get("build_ids") == [job["id"]]
                 for case in suite.get("test_cases", [])
                 if case.get("classname") == f"{base}:{selector[0]}" and case.get("name") == selector[1]]
        identifier = json.dumps(selector, ensure_ascii=False)
        if cases == ["success"] and job.get("status") == "success":
            observed.append((producer, identifier, "success"))
        elif len(cases) == 1 and cases[0] in ("failed", "error") and job.get("status") == "failed":
            observed.append((producer, identifier, "failure"))
    return tuple(sorted(observed))


def gitlab_suites(full, summary):
    """Join complete, uniquely named suites with their authoritative job attribution."""
    fields = ("total_count", "success_count", "failed_count", "skipped_count", "error_count")
    details = full["test_suites"]
    attribution = summary["test_suites"]
    counts = {}
    for suite in attribution:
        name = suite["name"]
        counts[name] = None if name in counts else suite
    seen = set()
    repeated = set()
    for suite in details:
        name = suite["name"]
        if name in seen:
            repeated.add(name)
        seen.add(name)
    if repeated or seen != counts.keys():
        return []
    result = []
    for suite in details:
        name = suite["name"]
        owned = counts.get(name)
        outcomes = Counter(case["status"] for case in suite["test_cases"])
        if (not owned or owned.get("suite_error") or not isinstance(owned.get("build_ids"), list)
                or len(suite["test_cases"]) != suite["total_count"]
                or not all(suite[key] == owned[key] for key in fields)
                or any(outcomes[status] != suite[f"{status}_count"] for status in ("success", "failed", "skipped", "error"))):
            return []  # A hidden case could make a visible result ambiguous.
        result.append(dict(suite, build_ids=owned.get("build_ids")))
    return result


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
