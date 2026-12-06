"""The checks an automatic review, one its poller queued, reconfirms before it writes: the project it may review, the commands it may settle, and the snapshot it must still hold.

Moved unchanged from cli.py (#321). cli.py re-exports every name here."""

import os
import sqlite3
import subprocess
import sys
import httpx
from .source import AutomaticIneligible, ReviewError, automatic_snapshot
from . import auto_delta, auto_preferences, buildinfo, providers
from .queue import open_queue, request_row
from .discovery import refresh_auto_preferences


def automatic_project(args):
    project = args.forge_project
    _, number, _ = request_row(args)
    try:
        with open_queue(args) as db:
            mode = auto_preferences.mode(db, project, number)
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err
    if mode == "manual":
        raise ReviewError("Automatic review has been disabled for this change")
    return auto_preferences.as_project(project, mode)


def automatic_delta_probe(args):
    """The scope decision of an automatic review in a project that opted into delta reviews, else None."""
    args.automatic_delta = args.automatic_delta_baseline = args.automatic_delta_candidate = None
    project = args.forge_project
    if project.auto_review.scope != "delta" or args.visual or args.security:
        return None
    key, number, _ = request_row(args)
    reviewer = auto_delta.reviewer(args.tier, providers.provider(), args.model, buildinfo.version())
    try:
        with open_queue(args) as db, db:
            baseline = auto_delta.load(db, key, number)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        # A record that cannot be read means a full review, never a failed one.
        return auto_delta.Probe(None, reviewer, unreadable=True)
    return auto_delta.Probe(baseline, reviewer)


def settle_delta_scope(args, probe, change):
    result = probe.result
    if probe.files is None or set(probe.files) != {file.path for file in change.files}:
        # The identities must name exactly the files the patch holds, or the selection could miss one.
        result = auto_delta.full("the changed files could not be matched with the earlier review", probe.baseline)
    args.automatic_delta, args.automatic_delta_baseline = result, probe.baseline
    args.automatic_delta_candidate = probe.candidate(change.head, change.base, change.patch_base)


def record_delta_baseline(args, report):
    """Make a posted, complete automatic review the one the next automatic review is compared with."""
    candidate = getattr(args, "automatic_delta_candidate", None)
    if candidate is None or report.get("head") != candidate["head"] or not auto_delta.complete(report):
        return
    key, number, _ = request_row(args)
    try:
        with open_queue(args) as db, db:
            auto_delta.record(db, key, number, candidate, report["findings"])
    except (sqlite3.Error, OSError, TypeError, ValueError) as err:
        # The review is posted. The next automatic review is then compared with an older one, or is full.
        print(f"cursor-review: could not record the automatic review baseline: {err}", file=sys.stderr)


def check_automatic_commands(args):
    project = args.forge_project
    _, number, _ = request_row(args)
    try:
        with open_queue(args) as db:
            since = auto_preferences.activation(db, project)
            # A command this read records first is acknowledged as the poller would acknowledge it.
            acknowledge = os.environ.get("CURSOR_REVIEW_ACKNOWLEDGE") == "1"
            if since is None or not refresh_auto_preferences(project, number, db, since, acknowledge=acknowledge):
                raise ReviewError("Could not verify automatic review commands for this change")
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err
    automatic_project(args)


def confirm_automatic_snapshot(args, snapshot):
    first, _ = snapshot
    # The review stays bound to the target commit it compared against. A later commit on the same
    # target branch changes no eligibility; a retarget, new author or other repository does.
    # The mode is read once: a change set to manual is a verdict, not a failed read.
    project = automatic_project(args)
    try:
        current, _ = automatic_snapshot(args.change, args.expected_change_url, project, args.expected_head)
    except AutomaticIneligible:
        raise
    except (ReviewError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, httpx.HTTPError):
        # A failed read says nothing about eligibility: read once more before treating it as lost.
        current, _ = automatic_snapshot(args.change, args.expected_change_url, project, args.expected_head)
    if any(first.get(key) != current.get(key) for key in ("baseRef", "authorId", "sourceRepoId", "targetRepoId")):
        raise ReviewError("Automatic review eligibility changed")


def confirm_automatic_publication(args, snapshot):
    confirm_automatic_snapshot(args, snapshot)
    check_automatic_commands(args)
    # Verifying GitLab command notes can take several requests. Recheck the source and
    # target after that read and before writing the evidence for the original comparison.
    confirm_automatic_snapshot(args, snapshot)
