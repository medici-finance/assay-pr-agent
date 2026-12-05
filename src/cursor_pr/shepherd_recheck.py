"""Exact snapshots and policy for one evidence-only check after handoff."""
from datetime import datetime, timezone
import hashlib
import json
import os
import re

from . import history, providers, setup
from .discovery import is_request
from .source import valid_sha


CHECK = re.compile(r"[1-9][0-9]{0,18}/[^\x00-\x1f\x7f]{1,160}")
APP = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
RESULTS = ("passed", "unconfirmed", "moved", "stopped")


def positive(value):
    return type(value) is int and 0 < value < 2**63


def review_parameters(state, settings):
    budget = setup.max_input_tokens(state)
    provider = providers.provider()
    return {
        "max_input_tokens": settings.limits(budget, budget, 1)[0],
        "max_findings": setup.max_findings(state, tier="regular")["regular"],
        "provider": provider,
        "model": os.getenv("REVIEW_MODEL") or f"{provider}-default",
    }


def policy(project, settings, state=None):
    """Fingerprint the effective nonsecret inputs to the private regular review."""
    from . import engine, policy as governance  # Reviewer-only: the worker and handoff never compute this.
    state = state if state is not None else setup.state_dir()
    ty = getattr(project, "ty", None)
    return hashlib.sha256(json.dumps([
        "shepherd-recheck/v2", project.key, project.visibility, sorted(project.requesters),
        project.go_analysis, project.scanner_ci, bool(history.interval()), review_parameters(state, settings),
        engine.RUBRIC_ID, hashlib.sha256(governance.RUBRIC.encode()).hexdigest(),
        # The opt-in history signals change the prompt. Off, the fingerprint is the one it was before them.
        *(["history-signals"] if os.getenv("REVIEW_HISTORY_SIGNALS") == "1" else []),
        # So too the opt-in ty check, whose diagnostics the summary carries.
        *(["ty", ty] if ty else []),
    ], sort_keys=True).encode()).hexdigest()


def valid_obligation(value):
    return (isinstance(value, dict) and set(value) == {"head", "base", "branch", "target", "check", "run", "app"}
            and valid_sha(value["head"]) and valid_sha(value["base"])
            and all(isinstance(value[k], str) and 0 < len(value[k]) <= 240 and value[k].isprintable()
                    for k in ("branch", "target"))
            and isinstance(value["check"], str) and CHECK.fullmatch(value["check"])
            and isinstance(value["app"], str) and APP.fullmatch(value["app"])
            and value["app"] != "github-actions" and not value["check"].startswith("15368/")
            and positive(value["run"]))


def app_evidence(run, key, configured):
    """Only one configured external App's own check run supplies the observation."""
    app = run["app"].get("slug")
    run_id = run.get("id")
    if (len(configured) != 1 or not positive(run_id) or not isinstance(app, str) or not APP.fullmatch(app)
            or app == "github-actions" or key.startswith("15368/") or not CHECK.fullmatch(key)):
        return ()
    return key, run_id, app, run["status"], run.get("conclusion")


def missing_check(snapshot):
    if snapshot.human or snapshot.evidence or not snapshot.pending or not snapshot.app_check:
        return None
    key, run, app, status, _ = snapshot.app_check
    if status not in ("queued", "in_progress"):
        return None
    return dict(head=snapshot.head, base=snapshot.base, branch=snapshot.branch, target=snapshot.target,
                check=key, run=run, app=app)


def stopped(forge, number, since_comment):
    # A full page or a malformed newly visible authorized comment fails closed. The ledger
    # separately fences stop commands already accepted by the poller, including deleted ones.
    notes = forge.get(f"/issues/{number}/comments?per_page=100")
    if not isinstance(notes, list) or len(notes) >= 100:
        raise ValueError("Could not read the complete recheck comment window")
    for note in notes:
        if not isinstance(note, dict) or not positive(note.get("id")):
            raise ValueError("Invalid GitHub comment identity")
        if note["id"] <= since_comment:
            continue
        author = note.get("user")
        if not isinstance(author, dict) or type(author.get("id")) is not int:
            raise ValueError("Invalid GitHub comment author")
        if author.get("type") != "User" or author["id"] not in forge.project.requesters:
            continue
        body, url = note.get("body"), note.get("html_url")
        if not isinstance(body, str) or url != f"{forge.project.change_url(number)}#issuecomment-{note['id']}":
            raise ValueError("Malformed GitHub comment URL or body")
        created, updated = note.get("created_at"), note.get("updated_at")
        if (not isinstance(created, str) or not isinstance(updated, str)
                or datetime.fromisoformat(created).tzinfo is None or datetime.fromisoformat(updated).tzinfo is None):
            raise ValueError("Invalid GitHub comment timestamps")
        normalized = dict(databaseId=note["id"], authorId=author["id"], authorType=author["type"],
                          body=body, url=url, createdAt=created, updatedAt=updated)
        if is_request(forge.project, number, normalized, datetime.min.replace(tzinfo=timezone.utc), {"/shepherd stop"}):
            return True
    return False


class GuidanceMoved(Exception):
    """The default branch that decided the review's guidance has changed: nothing can be confirmed."""


def check_once(forge, number, observation):
    obligation = observation["obligation"]
    watermark = observation["watermark"]
    recorded = observation.get("default_branch")
    if not isinstance(recorded, str) or forge.get("").get("default_branch") != recorded:
        raise GuidanceMoved()
    if forge.checks != {obligation["check"]}:
        return "moved"
    if stopped(forge, number, watermark):
        return "stopped"
    snapshot = forge.snapshot(number)
    if any(getattr(snapshot, key) != obligation[key] for key in ("head", "base", "branch", "target")):
        return "moved"
    expected = (obligation["check"], obligation["run"], obligation["app"], "completed", "success")
    if snapshot.pending or snapshot.evidence or snapshot.human or snapshot.app_check != expected:
        return "unconfirmed"
    return final_confirmation(forge, number, obligation, recorded, watermark)


def final_confirmation(forge, number, obligation, recorded, watermark):
    """Run after every other read, so nothing the decision used can change behind it: the
    default branch, then the pull request's head, base and target, then the stop state."""
    if forge.get("").get("default_branch") != recorded:
        raise GuidanceMoved()
    live = forge.get(f"/pulls/{number}")
    if live.get("state") != "open" or live.get("number") != number:
        return "moved"
    for side, branch in (("head", "branch"), ("base", "target")):
        if (live[side]["sha"] != obligation[side] or live[side]["ref"] != obligation[branch]
                or (live[side].get("repo") or {}).get("full_name") != forge.project.slug):
            return "moved"
    if stopped(forge, number, watermark):
        return "stopped"
    return "passed"
