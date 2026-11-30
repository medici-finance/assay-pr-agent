"""Exact parent/candidate behavior checks provided by operator-selected CI."""
import json
import re

from .scanners import fence

CONFIG = "SHEPHERD_TARGETED_CHECKS"
EXTERNAL_ID_PREFIX = "assay-regression/v1/"
RESULT_PREFIX = "assay-regression-result/v1/"
GITLAB_ARTIFACT = "assay-regression.json"
PATHS_CONFIG = "SHEPHERD_TARGETED_PATHS"
# CI definitions a repair may never change while targeted checks are on. A directory ends in "/".
CI_DEFINITIONS = (".github/workflows/", ".github/actions/", ".gitlab-ci.yml", ".gitlab/")
NAMES_LIMIT = 512  # Bytes of case names in one receipt sentence.
NAME_LIMIT = 120  # Bytes of one producer or selector name.
STATUS = {
    "pending": "Behavior evidence pending: the targeted CI results on {side} could not all be read in time.",
    "untrusted-config": ("Behavior evidence unavailable: GitLab results on {side} count only from jobs that the "
                         "target branch's CI configuration defines."),
    "untrusted-variables": ("Behavior evidence unavailable: GitLab results on {side} count only when the project "
                            "lets nobody set pipeline variables."),
    "untrusted-age": ("Behavior evidence unavailable: GitLab results on {side} count only from a pipeline "
                      "created after the worker first saw the trusted CI settings."),
    "untrusted-target": ("Behavior evidence unavailable: GitLab results on {side} count only for a merge request "
                         "whose target branch is the one the CI configuration names."),
    "untrusted-source": ("Behavior evidence unavailable: GitLab results on {side} count only from a pipeline that "
                         "a push or a merge request event started."),
}


def protected(path, declared):
    """Whether a repository path defines a targeted check: a declared file or directory, or a CI definition."""
    # An entry also covers what is under it, so a directory named without its slash is still protected.
    return any(path == entry.rstrip("/") or path.startswith(entry.rstrip("/") + "/")
               for entry in (*CI_DEFINITIONS, *declared))


def evidence_paths_setting(raw, targeted, repair_paths):
    """SHEPHERD_TARGETED_PATHS, read only when targeted checks are on: a worker without them ignores it."""
    if not targeted:
        return frozenset()
    try:
        rows = json.loads(raw)
    except ValueError:
        raise ValueError(f"{PATHS_CONFIG} must be a JSON list") from None
    return evidence_paths(rows, targeted, repair_paths)


def evidence_paths(rows, targeted, repair_paths):
    """The files that define the targeted checks. They are required with the checks, and no
    approved repair path may fall among them: a repair must not edit its own evidence."""
    if not targeted:
        return frozenset()
    if (not isinstance(rows, list) or not 0 < len(rows) <= 64
            or any(not isinstance(row, str) or len(row) > 240 or not row.isprintable() or "\\" in row
                   or "*" in row or "?" in row  # A pattern would match no path git reports.
                   or any(part in ("", ".", "..") for part in row.rstrip("/").split("/")) for row in rows)):
        raise ValueError(f"{PATHS_CONFIG} must list the repository files or directories (ending in /) "
                         f"that define the {CONFIG} cases")
    declared = frozenset(rows)
    if any(protected(path, declared) for path in repair_paths):
        raise ValueError(f"SHEPHERD_REPAIR_PATHS must not include a file that defines a targeted check")
    return declared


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


def clip(name):
    raw = name.encode("utf-8")
    return name if len(raw) <= NAME_LIMIT else raw[:NAME_LIMIT - 3].decode("utf-8", "ignore") + "..."


def summary(checks, sentence):
    """Name as many cases as fit, each clipped, and say how many more were left out."""
    if not checks:
        return f" {sentence}"
    names, size = [], 0
    for producer, selector in checks:
        name = f"{fence(clip(producer))} / {fence(clip(selector))}"
        size += len(name.encode("utf-8")) + (2 if names else 0)
        if size > NAMES_LIMIT:
            break
        names.append(name)
    rest = len(checks) - len(names)
    if not names:
        listed = f"{rest} not shown (truncated)"
    else:
        listed = ", ".join(names) + (f", and {rest} more (truncated)" if rest else "")
    return f" {sentence} Matching checks: {listed}."


def selected(configured):
    """The (producer, selector) keys the current setting collects, as observations name them."""
    return {(producer, selector if isinstance(selector, str) else json.dumps(selector, ensure_ascii=False))
            for producer, selector in configured.items()}


def evidence(record, snapshot, configured=None):
    """Evidence belongs to this candidate and target tip, never to just a green pipeline.

    A verdict needs a unique result on both the parent and the candidate for every case the
    current setting selects (configured; without it, every case either side observed). At least
    one must fail on the parent and pass on the candidate, and none may fail on the candidate.
    A missing result on either side gives no verdict, never a positive one."""
    baseline = record.get("behavior_parent")
    if baseline is None:
        return ""
    if snapshot is not None and snapshot.head == baseline["candidate"] and snapshot.base == baseline["base"]:
        # Results that were not read in time, or that untrusted CI produced, give no verdict.
        for status, side in ((baseline.get("status"), f"parent `{baseline['head']}`"),
                             (getattr(snapshot, "behavior_status", ""), f"candidate `{snapshot.head}`")):
            if status:
                return " " + STATUS.get(status, STATUS["pending"]).format(side=side)
        before = unique(baseline["checks"])
        after = unique(snapshot.behavior)
        keys = sorted(selected(configured) if configured is not None else {*before, *after})
        parent, candidate = f"parent `{baseline['head']}`", f"candidate `{snapshot.head}`"
        unread_parent = [key for key in keys if before.get(key) not in ("success", "failure")]
        unread_candidate = [key for key in keys if after.get(key) not in ("success", "failure")]
        failed = [key for key in keys if after.get(key) == "failure"]
        verified = [key for key in keys if before.get(key) == "failure" and after.get(key) == "success"]
        if unread_parent or unread_candidate or failed:
            receipt = " Behavior evidence remains unproven."
            if failed:
                receipt += summary(failed, f"{plural(failed)} failed on {candidate}.")
            for unread, side in ((unread_parent, parent), (unread_candidate, candidate)):
                if unread:
                    receipt += summary(unread, f"{plural(unread)} {'has' if len(unread) == 1 else 'have'} "
                                               f"no unique result on {side}.")
            return receipt
        if verified:
            return " Behavior evidence:" + summary(verified, f"{plural(verified)} failed on {parent} and passed "
                                                             f"on {candidate}.")
    return " Behavior evidence remains unproven. No matching targeted failure and success were established."
