import argparse
from collections import Counter, defaultdict, deque
import fcntl
import hashlib
from contextlib import ExitStack, closing
from functools import partial
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

import httpx
from unidiff.errors import UnidiffParseError
import yaml

from . import (auto_preferences, claims, context, contracts, drift, edit_evidence, engine, history, monthly_budget, outcomes, policy, providers, receipt,
               requester_access, review_rules, sarif, scanners, setting_references, severity, usage)
from .scanners import fence
from .login import auth_mode, login_directory
from .setup import (locked, apply_saved_setup, load_provider_key, max_findings, max_input_tokens, state_dir,
                    security_max_input_tokens, visual_max_input_tokens)
from .config import (DEFAULT_MAX_FINDINGS, DEFAULT_MAX_INPUT_TOKENS, DEFAULT_SECURITY_MAX_INPUT_TOKENS,
                     DEFAULT_VISUAL_MAX_INPUT_TOKENS, FINDINGS_SETTINGS,
                     MAX_FINDINGS_LIMIT, load_config, project_from)
from .credentials import durable_private_file, forge_credentials, private_file
from .artifacts import forge_go_report
from .checks import blob, go_report, model_proofs, python_syntax_checks, scan_files
from .sync import scan_checkout, target_checkout
from . import forge_status, history_signals, inline, threads
from .forge_status import review_outcome
from .discovery import COMMANDS, DROPPED_COMMANDS, context_comments, help_text, refresh_auto_preferences
from .engine import (MAX_FINDINGS, ModelFailure, fit_verification, merge_findings, pack, prompt_advisories, rank,
                     render_sections, review, token_counts, tokens, visible_advisories)
from .source import (AutomaticIneligible, ForgeCommentError, ReviewError, automatic_git_change, automatic_snapshot,
                     ci_refs, classify_absent, commit, forge_change, local_change, open_change, post_comment,
                     check_publication, posted_marker as source_posted_marker, publication_keys as source_publication_keys, receipt_state, replacement_receipt, valid_sha, withheld_identifiers)
from . import auto_delta, buildinfo, code_intel, failures, guidance_target, more_findings, native_rerun, security, visual, walkthrough, f1
from .fitting import USED, add_history, fit, fit_patch, shown_description, with_context  # noqa: F401  moved out of this file; re-exported for callers
from .queue import WriterRecheckDeferred, request_row, open_queue, claim_head, reserve_automatic_attempt, release_unspent_automatic_attempt, claim_row, remember_published_summary, retarget_request, confirm_queued_writer, prepare_publication, save_prepared, confirm_repository, MOVED, settle_published, settle_failure, confirm_publication, settle  # noqa: F401  moved out of this file; re-exported for callers
from .automatic import automatic_project, automatic_delta_probe, settle_delta_scope, record_delta_baseline, check_automatic_commands, confirm_automatic_snapshot, confirm_automatic_publication  # noqa: F401  moved out of this file; re-exported for callers
from .attempt import run_attempt, configured_model, note_models, attempt_record, run_pass, current_retry_head, total_usage  # noqa: F401  moved out of this file; re-exported for callers
from .comment import FORGE_COMMENT_BYTES, RECEIPT_COST_BYTES, COMPACT_FINDING_MESSAGE, row_head, finding_line, POLICY_ROWS, policy_rows, verification_line, size_of, shortened_finding, bounded_findings, comment_text, omission_notice, fit_comment_rows, lines_notice, fit_leading_rows, fit_section, TIER_SHORTENED, fit_policy_rows, fit_tier_comment, GUIDANCE_UNAVAILABLE, verification_floor, VERIFICATION_FLOOR_TEXT, guidance_rows, PROPOSED_TITLE, PROPOSED_ROWS, proposed_rows, proposed_section, evidence, rejection_rows, render_publication, WALKTHROUGH_STATES, walkthrough_section  # noqa: F401  moved out of this file; re-exported for callers
from .publication import MAX_DEGRADED_ROWS, TIERS, publish, SCREEN_SECONDS, SCREEN_BUDGET_SECONDS, screen_past_cap, REFUSED_BY_HELPER, screen_rows, LEFT_OUT_ROW, without_rows, refused_within_cap, finding_id, past_cap_digest, published_ids, legacy_section_ids, left_out_record, LEFT_OUT, entry_ids, recorded_ids, sync_directory, add_left_out, recorded_left_out, follow_up_record, followed, remember_followed, follow_up_key, post_follow_ups, more_row  # noqa: F401  moved out of this file; re-exported for callers
REQUEST_ERRORS = (ReviewError, OSError, ValueError, TypeError, KeyError, AttributeError,
                  UnidiffParseError, yaml.YAMLError, subprocess.TimeoutExpired)
TIMEOUTS = {"regular": 120, "mid": 900, "max": 480}
VERIFICATION_TIMEOUT = 300
# The first pass of a mid or max review, and verification, think longer than the provider would by itself.
THOROUGH_EFFORT, VERIFICATION_EFFORT = "xhigh", "high"
# Separate caps for the opt-in pre-existing advisories: scanner diagnostics and model-identified defects.
SCANNER_ADVISORY_CAPS = {"regular": 3, "mid": 4, "max": 6}
MODEL_ADVISORY_CAPS = {"regular": 2, "mid": 3, "max": 4}
DEEP_FOCUS = ("Look for what only this wider view shows: a caller the change breaks, behaviour the existing "
              "tests do not cover, and earlier discussion that points to a concrete defect in the shown patch.")


def merged_fates(groups):
    """One row per context block, from a prompt that used it when any did."""
    rows = {}
    for fates in groups:
        for row in fates:
            if row["name"] not in rows or (row["state"] in USED and rows[row["name"]]["state"] not in USED):
                rows[row["name"]] = row
    return rows


def reached(prompts):
    """The tier whose context the (pass name, block fates) prompts contained, each tier holding the one below."""
    used = [(name, row["name"]) for name, fates in prompts for row in fates if row["state"] in USED]
    first = (*context.MID, context.DEFINITIONS)
    if not any(block in first for _, block in used):
        return "regular"
    return "max" if any(name == "deep" and block not in first for name, block in used) else "mid"


def plan_model_advisories(plans, files, tier, budget, limit, reserve, spent, args, cap, *, decisive):
    """Add the request for pre-existing defects to the first review pass when the tier's budget has room.

    The room is what the planned prompts leave after the verification reserve, or the smallest
    verification the passes could need if that is more. A regular review that could retry an
    interrupted pass keeps that retry. Otherwise the lane is omitted with the reason, and no prompt changes.
    """
    lane = dict(cap=MODEL_ADVISORY_CAPS[tier], items=[], omitted=Counter(), state="planned")
    index = next((i for i, (row, *_) in enumerate(plans) if row["name"] == "review"), None)
    if index is None:
        return dict(lane, state="omitted", reason="no first review pass was planned"), None
    row, prompt, locations, blocks = plans[index]
    candidate = engine.with_pre_existing(prompt, lane["cap"])
    if candidate is None:
        return dict(lane, state="omitted", reason="the review prompt has no place for the request"), None
    # Only the request's own tokens are added to whatever the pass's estimate already holds.
    added = tokens(candidate, args.model) - tokens(prompt, args.model)
    size = row["estimated_input_tokens"] + added
    if tier != "regular":
        reserve = max(reserve, verification_floor(plans, files, cap, args.model))
    # The retry admits a second attempt when its cost fits what the decisive passes leave of the budget
    # (run_pass: cost <= budget - estimated_input_tokens). The safeguard uses that same calculation:
    # the proposed-guidance prompt is not part of it.
    cost = row["estimated_input_tokens"]
    retry = (tier == "regular" and args.retry_interrupted and not args.request
             and getattr(args, "expected_head", None) is None and cost <= budget - decisive)
    room = budget - reserve - spent
    if size > limit:
        reason = f"token budget: the first prompt would be {size} input tokens, over its limit of {limit}"
    elif added > room:
        reason = f"token budget: the request needs {added} input tokens and the tier leaves {max(0, room)}"
    elif retry and cost + added > budget - (decisive + added):
        reason = f"token budget: the request's {added} input tokens would leave no room to retry an interrupted pass"
    else:
        reason = None
    if reason:
        return dict(lane, state="omitted", reason=reason), None
    row["estimated_input_tokens"] = size
    plans[index] = row, candidate, locations, blocks
    lane["estimated_input_tokens"] = added
    return lane, row


def plan_proposed(args, root, checkout, change, unguided, rule_report, left, pass_limit, tier, budget,
                  after="the decisive passes", target_withheld=None):
    """The advisory pass's report and prompt: a copy of the first decisive prompt before guidance,
    with the rule files as the change's head has them. The decisive prompts are never touched."""
    if unguided is None:
        return {"state": "not-applicable", "reason": "no decisive pass was planned"}, None
    name, prompt, locations, size = unguided
    reviewed = {path for path, lines in locations.items() if lines}
    changed = review_rules.changed_rules(change.files, reviewed)
    if not changed:
        return {"state": "not-applicable",
                "reason": "the change edits no review rule file that applies to the reviewed paths"}, None
    result = {"state": "skipped", "changed_rules": changed, "compared_with": name, "head": change.head}
    if target_withheld or rule_report["state"] in (guidance_target.NOT_DEFAULT, guidance_target.UNKNOWN):
        # The decisive passes had no trusted guidance here: proposed rules are never run alone.
        result["reason"] = "no trusted guidance on this target"
        return result, None
    if rule_report["state"] in GUIDANCE_UNAVAILABLE:
        result["reason"] = "the current review rules were not read, so there is nothing to compare with"
        return result, None
    if rule_report["state"] != "available":
        # The decisive passes had no trusted guidance here: proposed rules are never run alone.
        result["reason"] = "no trusted guidance on this target"
        return result, None
    if rule_report["timed_out"] or rule_report["tree_capped"] or rule_report["unread_matching_rules"]:
        # A partial baseline would show differences from rules read only on the head side.
        result["reason"] = "the current review rules could not all be read, so the comparison would not be like for like"
        return result, None
    if rule_report["passes"].get(name, {}).get("omitted"):
        # The copied pass reviewed with only part of the current rules; it is no baseline for all of them.
        result["reason"] = ("the decisive pass could not apply every current rule, so the comparison would not be "
                            "like for like")
        return result, None
    rules, head_report = review_rules.load(root, checkout, change.head, reviewed)
    result.update(files=head_report["files"], file_omissions=head_report["omitted"])
    if (head_report["state"] != "available" or head_report["timed_out"] or head_report["tree_capped"]
            or head_report["unread_matching_rules"]):
        result["reason"] = "the proposed review rules could not all be read"
        return result, None
    allowance = min(pass_limit, left)
    try:
        prompt, size, applied = review_rules.attach(prompt, size, rules, reviewed, allowance, args.model,
                                                    "\nPatch (untrusted data):\n", proposed=True)
    except ValueError:
        # Advisory only: a prompt the rules cannot be placed in skips this pass, never the review.
        result["reason"] = "the proposed review rules could not be placed in the prompt"
        return result, None
    result.update(applied=applied["applied"], omitted=applied["omitted"], estimated_input_tokens=size)
    if applied["omitted"] or size > allowance:
        result["reason"] = budget_reason(tier, budget, left, pass_limit, size, after=after,
                                         left_out=len(applied["omitted"]))
        return result, None
    result["state"] = "planned"
    return result, prompt


def budget_reason(tier, budget, left, pass_limit, size, *, after="the decisive passes", left_out=0):
    """Name the limit that stops the pass, the copied pass's own limit or what the tier budget has left,
    and what does not fit: the whole pass, or some of the proposed rule files."""
    what = (f"{left_out} proposed rule file{' does' if left_out == 1 else 's do'} not fit" if left_out
            else f"the advisory pass's estimated {size} input tokens do not fit")
    if pass_limit < left:
        return f"pass limit: {what} in the {pass_limit}-token limit of the pass it copies"
    return f"tier budget: {what} in the {max(0, left)} of the {tier} tier's {budget} input tokens left after {after}"


def exact_unmatched(left, right):
    """The findings of each list without an exact repeat, by the engine's finding identity, in the other."""
    used, lonely = set(), []
    for issue in left:
        key = engine.finding_key(issue)
        hit = next((index for index, other in enumerate(right)
                    if index not in used and engine.finding_key(other) == key), None)
        if hit is None:
            lonely.append(issue)
        else:
            used.add(hit)
    return lonely, [other for index, other in enumerate(right) if index not in used]


def overlap_matching(left, right, preferred=()):
    """One assignment of findings on the same path with overlapping lines: the most pairs, then among
    those the most pairs for the `preferred` left indices, then the closest.

    A minimum-cost assignment whose costs order those three lexicographically: each pair earns more than
    any preference and distance total can, and each preferred pair more than any distance total. Both
    lists are bounded by the findings cap.
    """
    def distance(a, b):
        return abs(a["line"] - b["line"]) + abs(a["end_line"] - b["end_line"])

    def overlaps(a, b):
        return a["path"] == b["path"] and b["line"] <= a["end_line"] and a["line"] <= b["end_line"]

    if not left or not right:
        return []
    size = max(len(left), len(right))
    near = 1 + sum(distance(a, b) for a in left for b in right if overlaps(a, b))
    pair = 1 + (size + 1) * near

    def weight(i, j):
        if i >= len(left) or j >= len(right) or not overlaps(left[i], right[j]):
            return 0
        return distance(left[i], right[j]) - (near if i in preferred else 0) - pair

    cost = [[weight(i, j) for j in range(size)] for i in range(size)]
    # Hungarian method, one-based potentials (e-maxx formulation).
    u, v, match, way = [0] * (size + 1), [0] * (size + 1), [0] * (size + 1), [0] * (size + 1)
    for row in range(1, size + 1):
        match[0], column = row, 0
        least, done = [float("inf")] * (size + 1), [False] * (size + 1)
        while match[column]:
            done[column] = True
            current, delta, nearest = match[column], float("inf"), 0
            for j in range(1, size + 1):
                if not done[j]:
                    reduced = cost[current - 1][j - 1] - u[current] - v[j]
                    if reduced < least[j]:
                        least[j], way[j] = reduced, column
                    if least[j] < delta:
                        delta, nearest = least[j], j
            for j in range(size + 1):
                if done[j]:
                    u[match[j]] += delta
                    v[j] -= delta
                else:
                    least[j] -= delta
            column = nearest
        while column:
            previous = way[column]
            match[column] = match[previous]
            column = previous
    return sorted((match[j] - 1, j - 1) for j in range(1, size + 1)
                  if match[j] - 1 < len(left) and j - 1 < len(right) and overlaps(left[match[j] - 1], right[j - 1]))


def run_proposed(result, prompt, locations, args, source, *, cap, timeout, left, first, deep, decisive, tier,
                 budget, effort=None):
    """Run the advisory pass and compare it with the decisive pass it copies. Only `result` changes."""
    if first is None:
        result.update(state="skipped", reason="the decisive pass it compares with did not complete")
        return
    size = result["estimated_input_tokens"]
    if size > left:
        result.update(state="skipped", reason=budget_reason(tier, budget, left, left, size,
                                                            after="the decisive passes and verification"))
        return
    row = {"name": "proposed-guidance", "estimated_input_tokens": size, "state": "planned"}
    result["pass"] = row
    try:
        run_and_compare(result, row, prompt, locations, args, source, cap=cap, timeout=timeout, first=first,
                        deep=deep, decisive=decisive, effort=effort)
    except (ReviewError, OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as err:
        # An advisory failure is reported in its own field and never ends the review.
        row.setdefault("model_invocations", 0)
        if row["state"] == "planned":
            row["state"] = "failed"
        result.update(state="failed", reason=type(err).__name__)


def run_and_compare(result, row, prompt, locations, args, source, *, cap, timeout, first, deep, decisive, effort=None):
    # The effort of the pass it copies, so that only the rules differ.
    options = {"effort": effort} if effort else {}
    answer, error = run_pass(row, prompt, locations, args, source, cap=cap, timeout=timeout, **options)
    if row["state"] == "monthly-budget-skipped":
        result.update(state="skipped", reason=row["budget_reason"])
        return
    if answer is None:
        result.update(state="failed", reason=error)
        return
    only_with_proposed, only_with_current = compare_passes(first, deep, answer["findings"], decisive)
    result.update(state="completed", findings=answer["findings"], dropped=len(answer.get("dropped", [])),
                  only_with_proposed=only_with_proposed, only_with_current=only_with_current)


def compare_passes(first, deep, advisory, decisive):
    """The advisory findings no decisive pass reported, and the reported findings of the copied pass that
    the advisory pass did not reproduce.

    Advisory findings pair with the raw answers of both decisive passes, the copied one and a max review's
    deep one, so a finding verification or the cap removed still pairs. Exact repeats of either pass are
    taken first. The rest is one overlap assignment over both passes: the most pairs, then the most for the
    copied pass, which the advisory pass is a copy of, then the closest.
    """
    # A pass that repeats a finding reports it once, the advisory pass too, so one counterpart reproduces it.
    first = list({engine.finding_key(issue): issue for issue in first}.values())
    first_keys = {engine.finding_key(issue) for issue in first}
    pool = [*first, *{engine.finding_key(issue): issue for issue in deep
                      if engine.finding_key(issue) not in first_keys}.values()]
    advisory = list({engine.finding_key(issue): issue for issue in advisory}.values())
    lonely, rest = exact_unmatched(pool, advisory)
    preferred = {index for index, issue in enumerate(lonely) if engine.finding_key(issue) in first_keys}
    pairs = overlap_matching(lonely, rest, preferred)
    paired, used = {mine for mine, _ in pairs}, {theirs for _, theirs in pairs}
    # Only the copied pass's own findings can be suppressed by its rules: the deep pass has no advisory copy.
    lost_keys = {engine.finding_key(issue) for index, issue in enumerate(lonely) if index in preferred
                 and index not in paired}
    # Reported decisive findings, after verification and the cap, that the advisory pass did not reproduce.
    return ([issue for index, issue in enumerate(rest) if index not in used],
            [issue for issue in decisive if engine.finding_key(issue) in lost_keys])


def planned_for_verification(pass_findings, cap):
    """The keys of the findings each pass asked for: its `cap` most severe of those not already planned.
    A pass's repeat of a planned finding takes no place, as the passes were asked; its repeat of one an
    earlier pass found past that pass's cap competes as its own, so a severity it raises is verified."""
    planned = set()
    for found in pass_findings:
        new = [issue for issue in found if engine.finding_key(issue) not in planned]
        planned.update(engine.finding_key(issue) for issue in sorted(new, key=severity.rank)[:cap])
    return planned


def deep_ranks(deep_findings):
    """Each deep finding's place in the deep pass's own order, by finding key."""
    order = {}
    for index, issue in enumerate(deep_findings):
        order.setdefault(engine.finding_key(issue), index)
    return order


def mark_left_out(address, head, report, *, project=None, state=None):
    """Mark the findings the posted summary left out, for a replay that does not post it again: they stay out of
    its line comments and check-run annotations."""
    capped = [issue for issue in report.get("findings", ()) if not issue.get("beyond_cap")]
    state = state if state is not None else state_dir()  # As publish reads it.
    for issue in recorded_left_out(left_out_record(project, int(address.rsplit("#", 1)[1]), head, state, capped),
                                   capped) or ():
        issue["refused"] = True


def ty_asked_by_name(args):
    """Whether --ty was given for this command alone. The project's own opt-in is not, whether main applied
    it or the poller handed it to its child on the command line (the poller's command line is not a
    person's): it is the project's on every change, and a change without a Python file gets no row for it.
    main() records whether the option was on the command line before it applies the project's."""
    if os.getenv("CURSOR_REVIEW_POLLER_CHILD") == "1":
        return False
    return getattr(args, "ty_asked", getattr(args, "ty", None) is not None)


def ty_option(value):
    """The --ty opt-in as JSON, checked as a project entry's ty field is."""
    return scanners.ty_settings(json.loads(value))


def findings_option(value):
    """A findings cap as the environment accepts it: int() syntax within the bound."""
    number = int(value)
    if not 1 <= number <= MAX_FINDINGS_LIMIT:
        raise ValueError(f"findings cap must be from 1 to {MAX_FINDINGS_LIMIT}")
    return number


class Stopped(SystemExit):
    pass


# Set once the supervisor has asked this review to stop.
stopping = False


def stopped(number, frame):
    # The supervisor asks before it ends the review. Leaving like any exit removes the temporary
    # files and ends the command being waited on. The row is not settled and stays started.
    global stopping
    if stopping:
        return  # Asked again while already leaving. Raising a second time would cut the cleanup short.
    stopping = True
    raise Stopped("cursor-review: stopped by its supervisor")


def parser():
    p = argparse.ArgumentParser(description="Run one bounded code review and emit a JSON report.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--change", help="Configured GitHub PR or GitLab MR, e.g. 'org/repo#42'")
    mode.add_argument("--base", help="Local base revision to compare against")
    mode.add_argument("--ci", action="store_true", help="Use provider CI event SHAs in the checkout")
    p.add_argument("--expected-head", help="Require this exact forge change head before running checks or inference")
    p.add_argument("--expected-repository-id", type=int,
                   help="Require this immutable GitHub repository ID for the change before review and publication")
    p.add_argument("--shepherd-evidence", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--expected-change-url", help="Require this exact open forge change before reviewing")
    p.add_argument("--queue", type=Path, help="The poller's request queue, with --request")
    p.add_argument("--request", nargs=3, metavar=("PROJECT", "NUMBER", "COMMENT"),
                   help="The queued request under review: its row takes the head and how the review ended")
    p.add_argument("--head", help="Local head revision (default HEAD with --base)")
    p.add_argument("--repo", type=Path, default=Path.cwd(), help="Checkout for local Git and scanners")
    p.add_argument("--path", action="append", default=[], help="Limit review to an exact changed path; repeatable")
    review_mode = p.add_mutually_exclusive_group()
    review_mode.add_argument("--f1", action="store_true",
                             help="Run the opt-in Assay F1 review: Codex or Claude passes with the frozen Git navigator")
    review_mode.add_argument("--visual", action="store_true",
                             help="Map where the diff is worth reading and explain the change, instead of hunting for issues")
    review_mode.add_argument("--security", action="store_true",
                             help="Run the advisory security review: its own prompt, budget, trust boundary from the "
                                  "target commit and comment, never a merge gate")
    review_mode.add_argument("--explain-dropped", action="store_true",
                             help="Run a fresh review and report why findings failed validation")
    p.add_argument("--help-comment", action="store_true",
                   help="Answer --change with the list of comment commands instead of a review, without any model call. "
                        "With --f1, answer that F1 is switched off")
    evidence = p.add_mutually_exclusive_group()
    evidence.add_argument("--go-analysis-producer", help="Trusted CI producer for --expected-change-url")
    evidence.add_argument("--go-report", type=Path, help="Assay go-analysis/v1 JSON for this head")
    p.add_argument("--scanner-ci", type=json.loads, help="Per-tool trusted CI report settings for a forge change")
    p.add_argument("--ty", type=ty_option, help="ty type-check settings for a forge change (the project's own by default)")
    p.add_argument("--qualgen-store", type=Path, help="Read the poller’s mined Qualgen history for this project")
    p.add_argument("--history-signals", action="store_true",
                   help="Add churn, revert and broke-before advisories read from bounded local Git history up to the base commit "
                        "(experimental, off by default)")
    p.add_argument("--model", help="Explicit provider model (otherwise the CLI default)")
    p.add_argument("--max-input-tokens", type=int,
                   help=f"Preflight estimate limit (default {DEFAULT_MAX_INPUT_TOKENS}, or the saved REVIEW_MAX_INPUT_TOKENS setting; "
                        f"{DEFAULT_VISUAL_MAX_INPUT_TOKENS} or REVIEW_VISUAL_MAX_INPUT_TOKENS with --visual; "
                        f"{DEFAULT_SECURITY_MAX_INPUT_TOKENS} or REVIEW_SECURITY_MAX_INPUT_TOKENS with --security)")
    p.add_argument("--max-findings", type=findings_option,
                   help=f"Findings cap of the requested tier, 1 to {MAX_FINDINGS_LIMIT} (default "
                        + ", ".join(f"{cap} for {tier}" for tier, cap in DEFAULT_MAX_FINDINGS.items())
                        + ", or the saved " + ", ".join(FINDINGS_SETTINGS.values()) + " setting for that tier)")
    p.add_argument("--tier", choices=list(TIERS),
                   help="Review depth: mid and max add context beyond the patch at 2 and 10 times the token limit "
                        "(defaults to the configured project depth, or regular)")
    p.add_argument("--retry-interrupted", action="store_true",
                   help="Permit one transient standalone retry when both regular attempts fit the original input budget")
    p.add_argument("--pre-existing-advisories", action="store_true",
                   help="Show bounded pre-existing scanner and model advisories with exact base/head evidence")
    p.add_argument("--proposed-guidance-pass", action="store_true",
                   help="When the change edits an applicable .assay-review.md, run one more, advisory pass with the "
                        "change's own rules and report how its findings differ; it never affects the result")
    p.add_argument("--no-claim-checks", action="store_true",
                   help="Skip the zero-token checks of a change's own claims (also REVIEW_CLAIM_CHECKS=0)")
    p.add_argument("--estimate", action="store_true", help="Prepare the inputs and report cost estimate without calling the model")
    p.add_argument("--cache-dir", type=Path, default=Path(os.getenv("XDG_CACHE_HOME", Path.home()/".cache"))/"cursor-pr-review")
    p.add_argument("--post", action="store_true", help="Publish a head-bound summary with --change")
    p.add_argument("--sarif", type=Path, help="Also write the findings as a SARIF 2.1.0 log at this path")
    p.add_argument("--forge-status", action="store_true",
                   help="Report the review on the reviewed head as a GitHub check run or GitLab commit status")
    p.add_argument("--inline-comments", action="store_true",
                   help="With --post, also comment on the reviewed head's lines for each model finding")
    return p


def execute(args):
    with ExitStack() as verification_resources:
        if not args.explain_dropped:
            return execute_review(args, verification_resources)
        if args.estimate or args.visual:
            raise ReviewError("--explain-dropped requires a review that can call the model and return findings")
        cache_dir = args.cache_dir
        args.cache_dir = Path(verification_resources.enter_context(tempfile.TemporaryDirectory(prefix="review-dropped-")))
        try:
            return execute_review(args, verification_resources)
        finally:
            args.cache_dir = cache_dir


def help_answer(args):
    """The report of a /help request, or of a /review-f1 where F1 is off. Only the head is read from the forge, to bind the comment to it:
    no file, scanner, history, budget or provider takes part, and nothing of the change is reported."""
    if (not args.change or not args.post or args.visual or args.security or args.explain_dropped
            or args.tier not in (None, "regular")
            or args.max_findings is not None
            or args.sarif or args.estimate or args.path or args.head or args.go_report or args.go_analysis_producer
            or args.qualgen_store or args.max_input_tokens is not None or getattr(args, "forge_status", False)
            or getattr(args, "expected_head", None) is not None or args.pre_existing_advisories
            or args.proposed_guidance_pass or args.history_signals):
        raise ReviewError("--help-comment answers a forge change with fixed text: it takes --change with --post "
                          "and no review option")
    if bool(args.queue) != bool(args.request):
        raise ReviewError("--queue and --request go together and require --change")
    _, change = open_change(args.change, args.expected_change_url, getattr(args, "forge_project", None))
    if args.request:
        if not getattr(args, "own_row", False):
            raise ReviewError("The request's row was not checked against the change")
        # A prepared report is not looked for: the answer is the same text every time.
        claim_head(args, change["headSha"])
    return {"provider": providers.provider(), "source": change["url"], "head": change["headSha"], "state": "reviewed",
            "help": sorted(COMMANDS), "findings": [], "model_invocations": 0, "model_usage": None,
            **({"f1_off": True} if getattr(args, "f1", False) else {})}, 0


def execute_review(args, verification_resources):
    shepherd_evidence = getattr(args, "shepherd_evidence", False)
    if shepherd_evidence and (os.getenv("CURSOR_REVIEW_POLLER_CHILD") != "1"
                              or not args.change or not getattr(args, "expected_head", None)
                              or args.request or args.post or args.sarif or args.visual or args.security
                              or args.help_comment or args.forge_status or args.inline_comments):
        raise ReviewError("--shepherd-evidence requires an unpublished, head-pinned private poller review")
    if args.help_comment:
        return help_answer(args)
    if getattr(args, "f1", False):
        f1.check_options(args)
    if (args.max_input_tokens is not None and args.max_input_tokens < 1) or (args.head and not args.base) or (args.post and (not args.change or args.estimate)):
        raise ReviewError("Invalid budget or incompatible --head/--post options")
    if bool(args.queue) != bool(args.request) or (args.request and not args.change):
        raise ReviewError("--queue and --request go together and require --change")
    if args.visual and (args.tier not in (None, "regular") or args.max_findings is not None):
        raise ReviewError("--visual has no tiers and reports no findings: it takes neither --tier nor --max-findings")
    if args.visual and args.sarif:
        raise ReviewError("--visual reports no findings, so there is nothing to write with --sarif")
    if args.visual and args.pre_existing_advisories:
        raise ReviewError("--visual reports no findings, so it shows no --pre-existing-advisories")
    if args.visual and args.proposed_guidance_pass:
        raise ReviewError("--visual reports no findings, so it has no --proposed-guidance-pass to compare")
    if args.security:
        # Its own prompt, budget and answer: none of a review's tier, cap or advisory options apply.
        if args.tier not in (None, "regular") or args.max_findings is not None:
            raise ReviewError("--security has no tiers and its own findings limit: it takes neither --tier nor --max-findings")
        if (args.sarif or args.pre_existing_advisories or args.proposed_guidance_pass or args.inline_comments
                or args.history_signals):
            raise ReviewError("--security posts one advisory comment: it takes no --sarif, --pre-existing-advisories, "
                              "--proposed-guidance-pass, --inline-comments or --history-signals")
        project = getattr(args, "forge_project", None)
        if args.change and not getattr(project, "security_review", False):
            raise ReviewError("Security review is not enabled for this project: set security_review in its entry")
    if args.visual and args.history_signals:
        raise ReviewError("--visual does not take --history-signals")
    if args.tier is None:
        project = getattr(args, "forge_project", None)
        args.tier = (project.default_tier if args.change and project and not args.visual and not args.security
                     else "regular")
    root = args.repo.resolve()
    expected_head = getattr(args, "expected_head", None)
    if expected_head is not None and (not args.change or not valid_sha(expected_head)):
        raise ReviewError("--expected-head requires --change and a full commit SHA")
    if args.expected_change_url and not args.change:
        raise ReviewError("--expected-change-url requires --change")
    if args.go_analysis_producer and not args.expected_change_url:
        raise ReviewError("--go-analysis-producer requires --expected-change-url")
    automatic_checkout, base_checkout = None, root
    if args.change:
        project = getattr(args, "forge_project", None)
        if args.request and request_row(args)[2] == 0:
            if not getattr(args, "own_row", False) or not args.post or expected_head is None:
                raise ReviewError("Automatic review requires a verified queue row and exact head")
            number = args.change.rsplit("#", 1)[1]
            first, target = automatic_snapshot(args.change, args.expected_change_url, automatic_project(args),
                                               expected_head)
            automatic_checkout = verification_resources.enter_context(scan_checkout(
                root, project, number, expected_head, full_history=True))
            base_checkout = verification_resources.enter_context(
                target_checkout(root, automatic_checkout, project, first["baseRef"], target))
            probe = automatic_delta_probe(args)
            change = automatic_git_change(base_checkout, automatic_checkout, first, target, delta=probe)
            if probe is not None:
                settle_delta_scope(args, probe, change)
            # The review takes its place in the change's history when it learns the head.
            args.outcome_seen = time.time()
            args.automatic_review_snapshot = first, target
            confirm_automatic_snapshot(args, args.automatic_review_snapshot)
        else:
            change = forge_change(args.change, args.expected_change_url, project=project, with_description=True)
            # The review takes its place in the change's history when it learns the head.
            args.outcome_seen = time.time()
            if expected_head is not None and change.head != expected_head:
                raise ReviewError(MOVED)
            confirm_repository(args, change.head)
        args.compare_contracts = any(contracts.eligible(file.path) and (not args.path or file.path in args.path)
                                     for file in change.files)
    else:
        base, head = ci_refs() if args.ci else (args.base, args.head or "HEAD")
        change = local_change(root, base, head)
        drift_base = change.base
        github_pr = os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "pull_request"
        if args.ci and not github_pr and os.getenv("CI_PIPELINE_SOURCE") == "merge_request_event":
            target = os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_SHA")
            drift_base = target if valid_sha(target) else None

    if args.request:
        if not getattr(args, "own_row", False):
            raise ReviewError("The request's row was not checked against the change")
        if automatic_checkout is not None:
            check_automatic_commands(args)
        prepared = claim_head(args, change.head, provider=providers.provider)
        if prepared is not None:
            report, code = json.loads(prepared)
            # A replay keeps the version and models it was prepared with, or the plain footer of a report
            # prepared before they were recorded: this process called no model for it.
            args.prepared_replay = True
            return report, code

    if getattr(args, "f1", False):
        project = getattr(args, "forge_project", None)
        checkout = target = root
        if project and project.managed:
            number = args.change.rsplit("#", 1)[1]
            checkout = verification_resources.enter_context(scan_checkout(root, project, number, change.head,
                                                                         full_history=True))
            target = verification_resources.enter_context(target_checkout(root, checkout, project, change.base_ref,
                                                                         change.base))
        return f1.run(args, change, checkout, target, before_call=lambda: confirm_queued_writer(args),
                      note_models=note_models, root=root)

    # A visual review reports no findings, so a cap that is set wrongly is not its problem.
    caps = {} if args.visual or args.security else max_findings(state_dir().resolve(), tier=args.tier, override=args.max_findings)
    paths = {f.path for f in change.files}
    selected = set(args.path) if args.path else paths
    delta = getattr(args, "automatic_delta", None)
    carried = set()
    if delta is not None and delta["scope"] != "full":
        # Only the files changed since the last complete automatic review reach the model. The others keep
        # that review's findings and are listed, not counted as left out.
        selected, carried = set(delta["reviewed"]), set(delta["carried"])
    if not selected <= paths:
        raise ReviewError("--path must name a file changed in this review")
    files = sorted((f for f in change.files if f.path in selected), key=lambda f: f.path)
    all_files = files + [f for f in change.files if f.path not in selected]
    project = getattr(args, "managed_project", None)
    # The scanners cost no tokens, so they still check the files a delta review carries over.
    scanned = files + [f for f in all_files if f.path in carried]
    native_evidence = (args.tier == "regular" and not args.visual and not args.security
                       and os.getenv("REVIEW_NATIVE_SCAN_EVIDENCE") == "1")
    if getattr(args, "ty", None) and not (args.change or native_evidence):
        # Otherwise the opt-in would be accepted and nothing would run, silently.
        raise ReviewError("--ty needs --change, or a local regular review with REVIEW_NATIVE_SCAN_EVIDENCE=1")
    wanted = scanners.inputs(scanned) if args.change or native_evidence else set()
    static = scanners.ci_results(args.expected_change_url, change.head, root, wanted, args.scanner_ci or {})
    missing = sorted(wanted - static.keys())
    with ExitStack() as stack:
        checkout = automatic_checkout or root
        # A managed checkout holds only the default branch: fetch the head for scans and base drift.
        if project and automatic_checkout is None:
            number = args.change.rsplit("#", 1)[1]
            if args.expected_change_url != project.change_url(number):
                raise ReviewError("Managed checkout and reviewed project differ")
            resources = getattr(args, "sarif_resources", stack if args.visual else verification_resources)
            checkout = resources.enter_context(scan_checkout(root, project, number, change.head))
            if hasattr(args, "sarif_resources"):
                args.sarif_checkout = checkout
        patch_base = drift.patch_base(base_checkout, checkout, change)
        intel_row = None
        # Asked before the scans, so that the index is built while they run.
        intel = (code_intel.start(getattr(args, "forge_project", None), change.head)
                 if args.change and args.tier in ("mid", "max") and not args.visual and not args.security else None)
        if args.change:
            all_files = classify_absent(checkout, change.head, all_files, base_root=base_checkout, base=patch_base,
                                        supplied_base=bool(change.patch_base))
            files = all_files[:len(files)]
        advisory = None
        proof = {}
        if args.pre_existing_advisories:
            cap = SCANNER_ADVISORY_CAPS[args.tier]
            advisory = dict(cap=cap, items=[], omitted=Counter())
            proof["advisories"] = advisory
        checks = scan_files(checkout, change.head, scanned, base_root=base_checkout, base=patch_base, **proof)
        if shepherd_evidence:
            checks.extend(python_syntax_checks(checkout, change.head, files, base_root=base_checkout, base=patch_base))
        settings = (None if args.visual or args.security or args.path else
                    setting_references.scan(checkout, change.head, files, base_root=base_checkout, base=patch_base))
        deadline = time.monotonic() + 180
        for tool, path in missing:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                static[tool, path] = scanners.local(checkout, change.head, tool, path, state_dir() / "osv-db",
                                                    timeout=min(90, remaining))
            else:
                static[tool, path] = {"tool": tool, "path": path, "source": "local", "state": "could-not-check",
                                      "findings": [], "reason": "static check time budget exhausted"}
        scanners.compare_base(static, scanned, checkout, base_checkout, patch_base, state_dir() / "osv-db", deadline,
                              head=change.head)
        # The opt-in type check covers a change to a Python file, whole project: an unchanged caller of a
        # changed signature is new evidence, which a scan of the changed files alone could not report.
        if getattr(args, "ty", None) and (args.change or native_evidence):
            if any(f.path.endswith((".py", ".pyi")) for f in scanned):
                static.update(scanners.ty_checks(checkout, change.head, base_checkout, patch_base, args.ty, scanned, deadline))
            elif ty_asked_by_name(args):
                # Asked for by name, with nothing to check: said, where a project's opt-in adds no row.
                static[scanners.TY_TOOL, args.ty["root"]] = scanners.ty_unrun(args.ty)
        if automatic_checkout is not None:
            drifted = drift.check(base_checkout, change.head, change.base, files,
                                  head_repo=None if checkout == base_checkout else checkout)
        elif args.change:
            drifted = drift.forge(root, checkout, change, bool(project), files)
        else:
            drifted = drift.check(root, change.head, drift_base, files)
        notes = None
        if args.tier == "max" and args.change:
            number = int(args.change.rsplit("#", 1)[1])
            try:
                notes = context_comments(args.forge_project, number)
            except (ReviewError, OSError, ValueError, KeyError, TypeError, AttributeError,
                    subprocess.TimeoutExpired, httpx.HTTPError):
                notes = None
        # A managed checkout compares with the default branch in place of the change's target. That is the
        # base comparison only when the forge reports the target as the default branch, and the synced tip
        # is the base commit the forge reported for this change: a sync that lags the target proves nothing.
        default_target = (args.tier != "regular" and drifted.get("state") == "complete"
                          and drifted.get("comparison") == "default branch" and bool(change.base_ref)
                          and bool(change.base) and drifted.get("base") == change.base
                          and guidance_target.forge_default_branch(getattr(args, "forge_project", None)) == change.base_ref)
        if args.security:
            # Unchanged guards and callers at the head, read while the checkout is still open.
            raw = {"surrounding code": context.surrounding(checkout, change.head, files),
                   "call sites": context.call_sites(checkout, change.head, files)}
            # The trust boundary is read from the target commit only, also while the checkouts are open.
            args.security_policy = security.read_policy(base_checkout, checkout, change.base)
        else:
            indexed, intel_row = code_intel.gather(intel, checkout, change.head, files) if intel else (None, None)
            raw = context.gather(args.tier, base_checkout, checkout, change, files, drifted, notes,
                                 default_target=default_target, intel=indexed, asked=intel is not None)
    go = None
    if args.go_report:
        go = go_report(args.go_report, change.head)
    elif args.go_analysis_producer:
        go = forge_go_report(change.identity, args.go_analysis_producer, change.head, root)
    if go is not None:
        if shepherd_evidence and args.go_analysis_producer:
            go["evidence_producer"] = args.go_analysis_producer
        go["findings"] = [row for row in go["findings"] if row["path"] in selected]
        checks.append(go)

    qualgen = history.screen(root, args.qualgen_store, selected, change.head) if args.qualgen_store else None
    advisories = qualgen["advisories"] if qualgen else ()
    # History signals are read from the base, so the change's own commits are not counted as its history.
    signals = history_signals.screen(base_checkout, change.base, selected) if args.history_signals else None
    if signals:
        advisories = [*advisories, *signals["advisories"]]

    if args.visual:
        return visual_review(args, change, files, all_files, checks, static, qualgen, drifted)
    if args.security:
        return security_review(args, change, files, all_files, checks, static, qualgen, drifted, raw, root)

    tier, base = args.tier, args.max_input_tokens
    budget = base * TIERS[tier]
    backend = providers.provider()
    # Mid and max send the same first prompt, so a max review reuses a cached mid result.
    limit = base if tier == "regular" else 2 * base - base // 4
    first_tier = "regular" if tier == "regular" else "mid"
    cap = caps[first_tier]
    rendered = render_sections(files)
    scoped = selected != paths
    if not args.change or not (change.title or change.description):
        description_kind = "history"
    elif change.description_truncated:
        description_kind = "truncated"
    else:
        description_kind = "author" if change.description else "title"
    regular_options = {}
    if tier == "regular":
        regular_options = dict(title=change.title, description=change.description, advisories=advisories,
                               commit_messages=not args.change, description_truncated=change.description_truncated)
    fit_options = dict(rendered=rendered, scoped=scoped, model=args.model, **regular_options)
    first_pack, estimated, full, dropped = fit(files, checks, limit, cap, **fit_options)
    brief, first_limit, unbriefed = "", limit, (first_pack, estimated, full)
    if tier != "regular" and estimated <= limit:
        # The brief never costs coverage: it is left out when it would push a file out of the prompt. It asks for
        # more findings, so the first prompt also leaves room to verify as many as the cap. A max review counts
        # the mid budget too: its first prompt stays the one a mid review sends.
        floor = verification_floor([(None, first_pack[0], first_pack[1], None)], files, cap, args.model)
        briefed_limit = min(limit, TIERS["mid"] * base - floor)
        candidate, size, briefed_full, omitted = fit(files, checks, limit, cap, brief=engine.THOROUGH, **fit_options)
        if size <= briefed_limit and omitted == dropped:
            brief, first_limit = engine.THOROUGH, briefed_limit
            first_pack, estimated, full = candidate, size, briefed_full
    if native_evidence:
        native = scanners.model_checks(static)
        if native:
            candidate, size, native_full, omitted = fit(files, [*checks, *native], limit, cap, **fit_options)
            # Native hints only use spare room: with them the whole prompt, including the patch, author
            # context and history, must still fit untrimmed, so they never displace anything.
            ceiling = limit
            if (args.retry_interrupted and not args.request and getattr(args, "expected_head", None) is None
                    and 2 * estimated <= budget):
                # run_pass admits a retry only if a second attempt fits what the first leaves: keep that room.
                ceiling = min(limit, budget // 2)
            if native_full <= ceiling and candidate[3] and candidate[1] == first_pack[1] and omitted == dropped:
                first_pack, estimated, full = candidate, size, native_full
    prompt, anchors, unseen, has_text = first_pack
    plans = []
    mid_blocks, deep_blocks = context.names(context.MID, raw), context.names(context.DEEP, raw)
    fates = context.assemble(mid_blocks, raw, 0)[1] if tier != "regular" else []
    deep_fates = context.assemble(deep_blocks, raw, 0)[1] if tier == "max" else []
    first_paths = set()
    if has_text and estimated <= limit:
        if tier != "regular":
            context_options = dict(rendered=rendered, scoped=scoped, description_kind=description_kind, model=args.model)
            briefed = with_context(files, checks, first_pack, estimated, dropped, first_limit, cap, mid_blocks, raw,
                                   brief=brief, **context_options)
            if brief and not any(row["state"] in USED for row in briefed[2]):
                # Context is what a mid review adds, so the brief also gives way to the first of it.
                plain = with_context(files, checks, unbriefed[0], unbriefed[1], dropped, limit, cap, mid_blocks, raw,
                                     **context_options)
                if any(row["state"] in USED for row in plain[2]):
                    brief, briefed, full = "", plain, unbriefed[2]
            first_pack, estimated, fates, first_context, first_baseline = briefed
            prompt = first_pack[0]
        plans.append(({"name": "review", "estimated_input_tokens": estimated, "state": "planned"}, prompt, anchors, fates))
        first_paths = {path for path, lines in anchors.items() if lines}

    deep_limit = limit
    if tier == "max" and has_text:
        # The reserve is for planning. Verification may use any tokens left after actual prompts.
        # The brief is not counted against the deep pass, which could otherwise lose a file to it.
        deep_limit = budget - (first_baseline - tokens(brief, args.model) if plans else 0) - base // 2
        deep_pack, deep_size, _, deep_dropped = fit(
            files, checks, deep_limit, cap, focus=DEEP_FOCUS, rendered=rendered, scoped=scoped, model=args.model)
        deep_anchors = deep_pack[1]
        if deep_size <= deep_limit:
            deep_pack, deep_size, deep_fates, deep_context, _ = with_context(
                files, checks, deep_pack, deep_size, deep_dropped, deep_limit, cap, deep_blocks, raw,
                rendered=rendered, focus=DEEP_FOCUS, scoped=scoped, description_kind=description_kind, model=args.model)
            new_paths = any(lines and path not in first_paths for path, lines in deep_anchors.items())
            extra_context = any(row["name"] not in mid_blocks and row["state"] in USED for row in deep_fates)
            if new_paths or extra_context:
                plans.append(({"name": "deep", "estimated_input_tokens": deep_size, "state": "planned"},
                              deep_pack[0], deep_anchors, deep_fates))
            else:
                deep_fates = [dict(row, state="dropped") if row["state"] in USED else row for row in deep_fates]

    if tier != "regular" and advisories:
        # Share the existing context allowance. The original pass sizes bound
        # history-bearing prompts, preserving the patch scope and verification budget.
        history_name = "history advisories (untrusted data)"
        for index, (row, original_prompt, locations, blocks) in enumerate(plans):
            is_deep = row["name"] == "deep"
            names, skipped, original_context = ((deep_blocks, deep_dropped, deep_context) if is_deep
                                                 else (mid_blocks, dropped, first_context))
            notices = prompt_advisories(advisories, locations)
            if not original_context or not notices:
                continue
            history_text = "\n".join(json.dumps(notice, ensure_ascii=False) for notice in notices)
            allowance = tuple(
                context_size + row["estimated_input_tokens"] - prompt_size
                for context_size, prompt_size in zip(token_counts(original_context, args.model),
                                                     token_counts(original_prompt, args.model))
            )
            wider, fates_with_history = context.assemble(
                (*names, history_name), {**raw, history_name: history_text}, allowance, model=args.model)
            replacements = fates_with_history[:-1]
            previous_kind = shown_description(description_kind, blocks)
            replacement_kind = shown_description(description_kind, replacements)
            if previous_kind == "author" and replacement_kind != "author":
                continue
            if fates_with_history[-1]["state"] not in USED or any(
                    old["state"] in USED and new["state"] not in USED
                    for old, new in zip(blocks, replacements, strict=True)):
                continue
            candidate = pack(files, checks, frozenset(skipped), context=wider, max_findings=cap,
                             focus=DEEP_FOCUS if is_deep else "", brief="" if is_deep else brief,
                             rendered=rendered, scoped=scoped, context_description=replacement_kind)[0]
            size = tokens(candidate, args.model)
            if size <= row["estimated_input_tokens"]:
                row["estimated_input_tokens"] = size
                blocks[:] = replacements
                plans[index] = row, candidate, locations, blocks

    passes = [row for row, _, _, _ in plans]
    context_fates = merged_fates([fates, deep_fates])
    planned_tier = reached([(row["name"], blocks) for row, _, _, blocks in plans]) if plans else None
    reviewable = selected - set(unseen)
    counts = receipt.count_files(all_files, selected, reviewable, validated=rendered)
    planned_paths = {path for _, _, locations, _ in plans for path, lines in locations.items() if lines}
    degraded = sorted(reviewable - planned_paths) if plans else []
    # The advisory pass copies the first decisive prompt before any guidance is attached to it.
    unguided = (plans[0][0]["name"], plans[0][1], plans[0][2], plans[0][0]["estimated_input_tokens"]) if plans else None
    guidance, rule_report = review_rules.load(base_checkout, checkout, change.base, planned_paths)
    guidance_tokens = 0  # What guidance added to the finding passes, which verification may take back.
    reserve = {"regular": 0, "mid": base // 4, "max": base // 2}[tier]
    # Only the default branch may supply guidance; the forge is asked only when there are rules to apply.
    # Rules that exist but were skipped are details of the target too, so they are gated the same way.
    found_rules = guidance or rule_report["omitted"] or rule_report["unread_matching_rules"] or rule_report["timed_out"]
    # The advisory pass needs a trusted target as well, even one with no rules yet, so a change that
    # edits applicable rule files asks too. Its answer gates only the advisory pass then: the decisive
    # rule report is changed only for rules the target holds, as without the option.
    proposed_rules = (args.proposed_guidance_pass and not args.explain_dropped and unguided is not None
                      and review_rules.changed_rules(change.files, {path for path, lines in unguided[2].items() if lines}))
    # A private review reads the default branch once: the same value decides the guidance and the seal.
    sealed_default = (guidance_target.forge_default_branch(getattr(args, "forge_project", None))
                      if expected_head is not None and args.change else guidance_target.READ)
    target_withheld = (guidance_target.withheld(args, change, root, sealed_default)
                       if found_rules or proposed_rules else None)
    if found_rules and target_withheld:
        guidance, rule_report = [], review_rules.withheld(rule_report, target_withheld)
    if guidance:
        planned = sum(row["estimated_input_tokens"] for row, *_ in plans)
        if tier != "regular":
            # Verification is required and guidance is not: keep room for the smallest verification
            # prompt the planned passes could need, even when that is more than the tier's reserve.
            reserve = max(reserve, verification_floor(plans, files, caps[first_tier], args.model))
        for index, (row, original, locations, blocks) in enumerate(plans):
            old_size = row["estimated_input_tokens"]
            cap_for_pass = deep_limit if row["name"] == "deep" else limit
            allowance = min(cap_for_pass, budget - planned + old_size - reserve)
            review_paths = {path for path, lines in locations.items() if lines}
            improved, size, applied = review_rules.attach(
                original, old_size, guidance, review_paths, allowance, args.model, "\nPatch (untrusted data):\n")
            row["estimated_input_tokens"] = size
            plans[index] = row, improved, locations, blocks
            rule_report["passes"][row["name"]] = applied
            planned += size - old_size
            guidance_tokens += size - old_size
    regular_evidence = 0
    if tier == "regular" and plans:
        row, prompt, locations, blocks = plans[0]
        ceiling = limit
        retry = args.retry_interrupted and not args.request and expected_head is None
        if retry and 2 * row["estimated_input_tokens"] <= budget:
            # run_pass admits a retry only if a second attempt fits what the first leaves: keep that room.
            ceiling = min(limit, budget // 2)
        if row["estimated_input_tokens"] < ceiling:
            try:
                # An explicit --path is the review's scope: evidence reads no file outside it, as context does not.
                # The whole change still reaches it as patch text, for the removed lines a moved callback left.
                snippets = edit_evidence.select(checkout, patch_base, change.head, args.cache_dir, files, locations,
                                                base_checkout=base_checkout,
                                                overlay={path: lines for path, (_, lines) in rendered.items()},
                                                allowed=selected if args.path else None, removed_from=all_files)
                amended, size, regular_evidence = edit_evidence.attach(
                    prompt, row["estimated_input_tokens"], ceiling, args.model, snippets)
            except Exception as err:  # noqa: BLE001 - evidence is optional; the review goes on with the patch alone.
                # The type only: the message could quote repository content.
                print(f"cursor-review: code evidence skipped: {type(err).__name__}", file=sys.stderr)
                regular_evidence = 0
            else:
                row["estimated_input_tokens"] = size
                plans[0] = row, amended, locations, blocks
    counts["skipped"] = len(degraded) if plans else len(reviewable)
    unavailable = {f.path for f in files if f.patch_unavailable}
    omitted = sorted(unavailable | (paths - selected - carried))
    not_reviewable = sorted(set(unseen) - unavailable)
    report = {"provider": backend, "source": change.identity, "head": change.head, "model": args.model or f"{backend}-default",
              "estimated_input_tokens": sum(row["estimated_input_tokens"] for row in passes),
              "max_input_tokens": budget, "base_input_tokens": base, "prompt_limit": limit,
              "first_prompt_limit": limit, "tier": tier,
              "model_invocations": 0, "cache_hit": False, "omitted": omitted,
              "not_reviewable": not_reviewable, "checks": checks, "coverage": counts,
              "findings": [], "model_usage": None, "full_input_tokens": full, "degraded": degraded,
              "drift": drifted, "passes": passes, "context": list(context_fates.values()),
              "verification": {"state": "not-needed"}, "delivered": planned_tier, "max_findings": caps[tier],
              "severity_counts": None}
    if regular_evidence:
        report["regular_evidence_excerpts"] = regular_evidence
    if intel_row:
        report["code_intel"] = intel_row
    if expected_head is not None and valid_sha(change.base) and valid_sha(patch_base):
        report["review_revisions"] = {"base": change.base, "preimage": patch_base}
    if delta is not None:
        report["delta"] = dict(delta)
    # Made from the patch alone, ahead of any model call: no model, verifier, cap or guidance can drop them.
    # Every changed file is checked, including those outside --path: a narrower scope cannot hide one.
    report["policy_findings"] = policy.findings(all_files)
    if static:
        # Before the walkthrough, which records the checks the review ran at the head as its evidence.
        report["static_checks"] = [static[key] for key in sorted(static)]
    offer_walkthrough(args, report, all_files, change, (checkout, patch_base, base_checkout))
    # The change's own claims, checked the same way: from the diff and description alone, as advisories. The
    # placeholder check also reads each changed Python file at the head, to place its hunks' rows; nothing of
    # it enters the prompt.
    try:
        report["change_claims"] = (claims.disabled(claims_off) if (claims_off := claim_checks_off(args)) else
                                   claims.check(all_files, change.title, change.description, claim_kind(args, change),
                                                head_text=claim_head_text(checkout, change.head)))
    except Exception as error:  # noqa: BLE001 - an advisory never decides whether the review itself runs.
        report["change_claims"] = {"state": "failed", "claims": "failed", "reason": f"the claim checks failed: {type(error).__name__}",
                                   "advisories": []}
    report["review_rules"] = rule_report
    proposed_prompt = None
    if args.proposed_guidance_pass and not args.explain_dropped:
        # Sized after the decisive prompts, from what they leave of the tier budget and its reserve.
        decisive = sum(row["estimated_input_tokens"] for row in passes)
        report["proposed_guidance"], proposed_prompt = plan_proposed(
            args, root, checkout, change, unguided, rule_report, budget - decisive - reserve,
            deep_limit if unguided and unguided[0] == "deep" else limit, tier, budget,
            "the decisive passes and the verification reserve" if reserve else "the decisive passes",
            target_withheld=target_withheld)
    if advisory is not None:
        report["pre_existing_advisories"] = advisory
    lane_row = None
    if args.pre_existing_advisories:
        # Planned last, from what every other planned prompt leaves: it never displaces one of them.
        proposed = report.get("proposed_guidance") or {}
        spent = report["estimated_input_tokens"] + (proposed.get("estimated_input_tokens", 0)
                                                    if proposed.get("state") == "planned" else 0)
        report["pre_existing_model_advisories"], lane_row = plan_model_advisories(
            plans, files, tier, budget, limit, reserve, spent, args, caps[first_tier],
            decisive=report["estimated_input_tokens"])
        if lane_row is not None:
            report["estimated_input_tokens"] += report["pre_existing_model_advisories"]["estimated_input_tokens"]
    if settings is not None:
        report["setting_references"] = settings
    if backend == "cursor" and os.getenv("REVIEW_CURSOR_TEAM_ID"):
        report["cursor_team_id"] = os.environ["REVIEW_CURSOR_TEAM_ID"]
    if qualgen:
        report["qualgen"] = qualgen
    if signals:
        report["history_signals"] = signals
    if has_text and not passes:
        return dict(report, state="over-budget", estimated_input_tokens=full, prompt_limit=deep_limit, delivered=None), 2
    if args.estimate:
        incomplete_estimate = degraded or unavailable or (has_text and planned_tier != tier)
        return dict(report, state="estimate"), 2 if incomplete_estimate else 0

    # Nothing is written to standard error here: a reader that does not drain it could hold the
    # review back before inference. The planned depth and estimate are in the report, and
    # --estimate shows them without a model call.

    completed, coverage, findings, deep_findings, last_error = [], {}, [], [], None
    first_findings = None
    lane_answer = None
    dropped_findings = []
    pass_findings = []  # Each completed pass's own findings, in order: what verification is planned for.
    for row, pass_prompt, locations, blocks in plans:
        depth = "max" if row["name"] == "deep" else first_tier
        pass_options = {"first_pass_keys": {engine.finding_key(issue) for issue in findings}} if depth == "max" else {}
        if depth == "mid":
            pass_options["effort"] = THOROUGH_EFFORT
        if tier == "regular" and args.retry_interrupted and not args.request and args.expected_head is None:
            pass_options.update(retry_head=lambda: current_retry_head(args, change.head),
                                remaining=budget - report["estimated_input_tokens"])
        if row is lane_row:
            pass_options["pre_existing"] = True
        old_size = row["estimated_input_tokens"]
        answer, error = run_pass(row, pass_prompt, locations, args, change.identity, cap=cap,
                                 timeout=TIMEOUTS[depth], **pass_options)
        report["estimated_input_tokens"] += row["estimated_input_tokens"] - old_size
        if answer is None:
            last_error = error
            continue
        completed.append((row["name"], blocks))
        if row is lane_row:
            lane_answer = answer
        if row is plans[0][0]:
            first_findings = answer["findings"]
        for path, lines in locations.items():
            if lines:
                # Every pass uses the same whole-file anchors, including Git's no-newline markers.
                coverage[path] = lines
        if depth == "max":
            deep_findings = answer["findings"]
        pass_findings.append(answer["findings"])
        findings = merge_findings(findings, answer["findings"])
        dropped_findings.extend(answer.get("dropped", []))
    all_findings_dropped = bool(dropped_findings and not findings)
    if lane_row is not None:
        lane = report["pre_existing_model_advisories"]
        # Findings the tier cap left out still belong to the change: an advisory on their lines is not shown.
        capped = [dict(path=row["path"], line=row["line"], end_line=row.get("end_line", row["line"]))
                  for row in dropped_findings if row.get("reason") == engine.OVER_LIMIT and row.get("line")]
        if lane_answer is None:
            lane.update(state="omitted", reason="the first review pass did not complete")
        elif lane_answer.get("pre_existing") is None:
            lane.update(state="omitted", reason="the answer holds no advisory list")
        else:
            # Read beside the findings, never into them: the conclusion and readiness see none of it.
            try:
                model_proofs(lane, lane_answer["pre_existing"], files, [*findings, *capped], checkout, change.head,
                             base_root=base_checkout, base=patch_base)
            except (ReviewError, OSError, ValueError, LookupError, TypeError, AttributeError,
                    subprocess.SubprocessError, UnidiffParseError):
                # Nothing of a partial evaluation stays: neither its items nor its counts.
                lane.update(state="omitted", reason="the base and head evidence could not be read", items=[],
                            omitted=Counter())
            else:
                lane["state"] = "complete"
    for check in checks:
        for item in check["findings"]:
            if item.get("baseline_match") and item["line"] in coverage.get(item["path"], ()):
                item["shown_to_model"] = True
    # Report only what reached the model: a block of a pass that failed was not sent.
    sent = merged_fates(blocks for _, blocks in completed)
    answered = {name for name, _ in completed}
    for name, applied in rule_report["passes"].items():
        if name not in answered:
            applied["state"] = "not sent"
    report["context"] = [sent.get(name) or (dict(row, state="not sent") if row["state"] in USED else row)
                         for name, row in context_fates.items()]
    report["delivered"] = reached(completed) if completed else None
    unchecked = []
    if tier != "regular" and findings:
        before = len(findings)
        left = budget - report["estimated_input_tokens"]
        report["verification"] = {"state": "unavailable", "before": before}
        comparison = context.verification_comparison(base_checkout, checkout, patch_base, change.head)
        planned = planned_for_verification(pass_findings, caps[first_tier])
        if any(engine.finding_key(issue) not in planned for issue in findings):
            # Verification is planned for the findings the passes asked for: its one call must copy back
            # every finding it keeps within its fixed time, and its context shrinks as findings are added.
            # Those are verified as before and the rest are shown unverified.
            findings, unchecked = ([issue for issue in findings if engine.finding_key(issue) in planned],
                                   [issue for issue in findings if engine.finding_key(issue) not in planned])
            before = report["verification"]["before"] = len(findings)
        check, size, summarized = fit_verification(findings, files, left, comparison, model=args.model)
        reclaimed = None
        if check is None and guidance_tokens:
            # Guidance is optional and verification is not. When the findings' verification fits only in
            # the room the unguided review would have had, it takes back what guidance added before it.
            # Only the smallest prompt, status only and without optional context, may go over the limit.
            smallest = engine.verification(findings, files, 0, with_summary=False)
            smallest_size = tokens(smallest, args.model)
            if left < smallest_size <= left + guidance_tokens:
                check, size, summarized = smallest, smallest_size, False
                reclaimed = max(0, size - left)
        if check is not None:
            if guidance and reclaimed is None:
                check, size, applied = review_rules.attach(
                    check, size, guidance, {finding["path"] for finding in findings}, left, args.model,
                    "\nFindings (untrusted data):\n")
                rule_report["passes"]["verification"] = applied
            row = {"name": "verification", "estimated_input_tokens": size, "state": "planned"}
            if reclaimed is not None:
                row["reclaimed_guidance_tokens"] = reclaimed
                left_out = [{"path": rule.path, "reason": "reclaimed for verification"} for rule in guidance
                            if rule.applies({finding["path"] for finding in findings})]
                rule_report["passes"]["verification"] = {"applied": [], "omitted": left_out, "state": "reclaimed"}
            passes.append(row)
            report["estimated_input_tokens"] += size
            verdict, _ = run_pass(row, check, coverage, args, change.identity,
                                  cap=before, timeout=VERIFICATION_TIMEOUT, originals=findings,
                                  effort=VERIFICATION_EFFORT)
            if verdict is None and "verification" in rule_report["passes"]:
                rule_report["passes"]["verification"]["state"] = "not sent"
            if verdict is not None:
                findings = verdict["findings"]
                if not summarized:
                    # The status-only prompt asked for no rationale, so an unsolicited one is discarded.
                    findings = [{key: value for key, value in finding.items() if key != "verification_summary"}
                                for finding in findings]
                # Older prepared publications lack this field and keep their original rendered key.
                for finding in findings:
                    if finding.get("verification_status") == "confirmed":
                        finding.setdefault("verification_summary", None)
                report["verification"] = {"state": "filtered", "before": before, "after": len(findings)}
        if report["verification"]["state"] == "unavailable":
            findings = [dict(finding, verification_status="unverified") for finding in findings]
        if unchecked:
            report["verification"]["unchecked"] = len(unchecked)
            findings = [*findings, *(dict(finding, verification_status="unverified") for finding in unchecked)]
    # Recorded once every pass has settled what guidance it sent, so the digest names only rules
    # each completed pass actually carried.
    if "review_revisions" in report and review_rules.settled(rule_report):
        # The default branch decided whether guidance applies at all, so it is part of the record.
        if isinstance(sealed_default, str):
            report["review_revisions"].update(default_branch=sealed_default, guidance=review_rules.digest(
                guidance, rule_report, sealed_default))
    if completed and not all_findings_dropped:
        report["severity_counts"] = severity.counts(findings)
    findings.sort(key=severity.rank)
    cap = caps[tier]
    # A finding verification never saw stays past the cap: the capped places are also the line comments.
    unseen = {engine.finding_key(issue) for issue in unchecked}
    if len(findings) > cap or unseen:
        deep_order = deep_ranks(deep_findings)
        # Prefer deep findings at the cap when their severity is equal, in the deep pass's own order,
        # so that a repeat of a first-pass finding cannot displace a new one the deep pass ranked first.
        ranked = sorted(findings, key=lambda issue: (engine.finding_key(issue) in unseen, severity.rank(issue),
                                                     deep_order.get(engine.finding_key(issue), len(deep_order))))
        selected_keys = {key for key in [engine.finding_key(issue) for issue in ranked][:cap] if key not in unseen}
        # The rest are shown too, after them: in the summary's "More findings" and its follow-up comments,
        # never as a line comment.
        findings = ([issue for issue in findings if engine.finding_key(issue) in selected_keys]
                    + [dict(issue, beyond_cap=True) for issue in ranked
                       if engine.finding_key(issue) not in selected_keys])
    model_findings = findings
    if carried:
        # Earlier findings on files whose change is byte for byte what that review saw. They follow the
        # findings of this review and are not capped by it: the earlier review applied its own cap.
        earlier = auto_delta.carried_findings(args.automatic_delta_baseline, delta)
        findings = [*findings, *earlier]
        report["delta"]["carried_findings"] = len(earlier)
        if report["severity_counts"] is not None or not plans:
            report["severity_counts"] = severity.counts(findings)
    if proposed_prompt is not None:
        # Advisory only: after every decisive pass, with its own reservation, and writing only its own field.
        # It is compared with the findings the review reports, after verification and the tier's cap.
        name, _, locations, _ = unguided
        run_proposed(report["proposed_guidance"], proposed_prompt, locations, args, change.identity,
                     cap=caps[first_tier], timeout=TIMEOUTS["max" if name == "deep" else first_tier],
                     left=budget - report["estimated_input_tokens"], first=first_findings,
                     deep=deep_findings if name != "deep" else [], decisive=model_findings,
                     tier=tier, budget=budget,
                     effort=THOROUGH_EFFORT if name != "deep" and first_tier == "mid" else None)
    # Totals are real spend, the advisory pass included; it is labelled apart in its field and the receipt.
    spent = [*passes, *([report["proposed_guidance"]["pass"]] if "pass" in report.get("proposed_guidance", {}) else [])]
    report.update(findings=findings, dropped=dropped_findings, model_usage=total_usage(spent),
                  cache_hit=bool(passes) and all(row["state"] == "cached" for row in passes),
                  model_invocations=sum(row["model_invocations"] for row in spent))
    if len(spent) > len(passes):
        # The decisive comment is fitted with a receipt of decisive spend alone; the advisory spend is
        # posted only in the advisory section, from the bytes that comment leaves.
        report["proposed_guidance"]["decisive_totals"] = {
            "model_invocations": sum(row["model_invocations"] for row in passes), "model_usage": total_usage(passes)}
    counts["reviewed"] = len(coverage)
    degraded = sorted(reviewable - coverage.keys())
    failed_coverage = sorted(planned_paths - coverage.keys())
    counts["failed"] = len(failed_coverage)
    report.update(degraded=degraded, failed_coverage=failed_coverage)
    if "walkthrough" in report:
        # The coverage the walkthrough carries is settled only now, with the passes over: it was made before them.
        report["walkthrough"]["coverage"] = walkthrough.coverage_of(report, coverage.keys())
    if has_text and not completed:
        return dict(report, state="model-unavailable", error=last_error), 2
    if report["delivered"] == "max":
        report["prompt_limit"] = deep_limit
    if all_findings_dropped:
        return dict(report, state="findings-dropped"), 2
    # Degraded means less of the change was reviewed than was asked for. A finding the verifier left
    # unverified is labelled so on its own and does not lower the coverage of the review.
    lowered = ((has_text and report["delivered"] != tier) or report["verification"]["state"] == "unavailable"
               or any(row["state"] in ("failed", "monthly-budget-skipped") for row in passes))
    incomplete = bool(omitted or any(c["state"] != "complete" for c in [*checks, *static.values()]))
    if degraded or lowered:
        report["state"] = "degraded"
    else:
        report["state"] = "partial" if incomplete else ("reviewed" if has_text or carried else "empty")
    if report["state"] == "empty":
        report["severity_counts"] = severity.counts(())
    if args.post and not args.explain_dropped and os.getenv("REVIEW_STATE_DIR"):
        # Only successfully completed passes provide evidence about what was shown.
        shown = {path: {line: rendered[path][1][line] for line in lines} for path, lines in coverage.items()}
        complete = {path for path, lines in coverage.items() if set(lines) == rendered[path][1].keys() and path not in unavailable}
        # Carried findings were recorded by the review that found them: only this review's own are sightings.
        args.outcome_evidence = change.identity, change.head, model_findings, shown, complete
    return report, 2 if incomplete or degraded or lowered else 0


def walkthrough_state(args):
    return getattr(args, "forge_state", None) or state_dir()


def offer_walkthrough(args, report, files, change, checkouts=None):
    """Attach the reading order the project asks for to the first regular review of a change.

    It is made from the patch, costs no model tokens, and only ever adds the report's own field: a
    failure here leaves the review as it would have been without the setting. `checkouts` is the review's
    checkout, the patch's base commit and the base checkout: changed Python files are read whole at the
    head and at that base commit, never by a branch name.

    The plan is made from a `walkthrough.StoryInput` bound to the change's head and recording its base that carries the
    review's coverage and the checks it ran at the head, both read from the report as it stands here. The
    passes have not run yet, so the coverage settles after them, where the report's does.
    """
    args.walkthrough_first = False
    project = getattr(args, "forge_project", None)
    mode = getattr(project, "walkthrough", "off")
    if (mode == "off" or not getattr(args, "change", None) or not getattr(args, "post", False)
            or getattr(args, "estimate", False) or getattr(args, "explain_dropped", False)
            or report.get("tier") != "regular" or getattr(args, "shepherd_evidence", False)):
        return
    try:
        first = walkthrough.first_head(walkthrough_state(args), project, args.change.rsplit("#", 1)[1])
        if first is not None and first != change.head:
            return
        # Only a change with a changed line has had its first review: one with no patch to read leaves it.
        # Counted before planning, so a change too large to plan still ends the offer.
        args.walkthrough_first = any(sum(visual.counts(f)[:2]) for f in files)
        read = None
        if checkouts:
            checkout, patch_base, base_checkout = checkouts
            read = walkthrough.reader(checkout, change.head, patch_base, (base_checkout,))
        packet = walkthrough.story_input(files, change.head, change.base or "",
                                         coverage=walkthrough.coverage_of(report),
                                         evidence=walkthrough.evidence_of(report))
        plan = walkthrough.plan(packet, read)
        if walkthrough.decide(mode, plan, first, change.head):
            report["walkthrough"] = dict(plan, mode=mode)
    except walkthrough.Unread as err:
        # Reads that ran out of time may not next time: the next review is offered the walkthrough
        # instead. A git refusal or failure would only repeat, so it ends the offer like any failure.
        args.walkthrough_first = args.walkthrough_first and not err.transient
        print(f"cursor-review: suggested reading order skipped: files unread ({err})", file=sys.stderr)
    except Exception as err:  # Optional: no walkthrough failure may change or block the review.
        print(f"cursor-review: suggested reading order skipped: {type(err).__name__}", file=sys.stderr)


def claim_checks_off(args):
    """Why the claim checks are off, or None. Only `0` turns the setting off; unset or any other value leaves them on."""
    if getattr(args, "no_claim_checks", False):
        return "turned off by --no-claim-checks"
    if os.getenv(claims.SETTING, "1").strip() == "0":
        return f"turned off by {claims.SETTING}=0"
    return None


def claim_head_text(root, head):
    """A reader of a changed file's content at the head, for the placeholder check; None when `head` is not a
    commit. Ten seconds over all reads, as the Python syntax check takes: a file not read by then, one Git
    cannot supply, one over the blob limit or one the time ran out on comes back None, and its hunks are
    placed from the patch alone."""
    if not valid_sha(head):
        return None
    deadline = time.monotonic() + 10

    def read(path):
        content = blob(root, head, path, deadline=deadline)
        return None if content is None else content.decode("utf-8", errors="replace")
    return read


def claim_kind(args, change):
    """How the change's description reached this review, for the claim checks."""
    if not args.change:
        return "history"
    if change.description_truncated:
        return "truncated"
    return "author" if change.description else "missing"


def visual_review(args, change, files, all_files, checks, static, qualgen, drifted):
    """Explain the change in one prompt of its own: no tiers, no context beyond the patch, no findings.

    The scanners, history and drift are the same evidence a review gathers, and none of it enters
    this prompt either.
    """
    prompt, anchors, unseen, has_text = visual.pack(files)
    estimated = tokens(prompt, args.model) if has_text else 0
    selected = {f.path for f in files}
    omitted = sorted(set(unseen) | {f.path for f in all_files if f.path not in selected})
    shown = {f.path for f in files if visual.shows_hunks(f)}
    counts = receipt.count_files(all_files, selected, shown, validated=selected)
    backend = providers.provider()
    limit = args.max_input_tokens
    report = {"provider": backend, "source": change.identity, "head": change.head, "model": args.model or f"{backend}-default",
              "estimated_input_tokens": estimated, "max_input_tokens": limit, "prompt_limit": limit,
              "model_invocations": 0, "cache_hit": False, "omitted": omitted, "checks": checks,
              "findings": [], "model_usage": None, "drift": drifted, "coverage": counts,
              # The map costs no tokens and stays in the report when the model is skipped or fails.
              "map": dict(visual.survey(files), shown=sorted(shown))}
    if static:
        report["static_checks"] = [static[key] for key in sorted(static)]
    if backend == "cursor" and os.getenv("REVIEW_CURSOR_TEAM_ID"):
        report["cursor_team_id"] = os.environ["REVIEW_CURSOR_TEAM_ID"]
    if qualgen:
        report["qualgen"] = qualgen
    if estimated > limit:
        counts["skipped"] = len(shown)
        return dict(report, state="over-budget"), 2
    if args.estimate:
        return dict(report, state="estimate"), 0
    if has_text:
        row = {"name": "visual", "estimated_input_tokens": estimated, "state": "planned"}
        # The visual prompt has its own parser and cache namespace.
        answer, error = run_pass(row, prompt, anchors, args, change.identity, cap=MAX_FINDINGS, timeout=TIMEOUTS["regular"],
                                 parse=visual.parse_answer, version=visual.VERSION)
        report.update(model_invocations=row["model_invocations"], model_usage=row.get("model_usage"))
        if row["state"] == "monthly-budget-skipped":
            report["monthly_budget"] = row["budget_reason"]
        if answer is None:
            # The map and the deterministic evidence are kept even if the model failed.
            counts["failed"] = len(shown)
            return dict(report, state="model-unavailable", error=error), 2
        counts["reviewed"] = len(shown)
        report.update({name: value for name, value in answer.items() if name not in ("model_usage", "cursor_usage", "models")},
                      cache_hit=row["state"] == "cached")
    incomplete = bool(omitted or any(c["state"] != "complete" for c in [*checks, *static.values()]))
    report["state"] = "partial" if incomplete else ("reviewed" if has_text else "empty")
    return report, 2 if incomplete else 0


def security_review(args, change, files, all_files, checks, static, qualgen, drifted, raw, root):
    """One advisory security prompt of its own: the patch, scanner candidates, code context and the
    trust boundary from the trusted target commit. Its findings never reach a check, an inline comment,
    SARIF or the outcome ledger."""
    policy_text, policy_report = args.security_policy
    if policy_text is not None:
        # Only the default branch may supply it, as with review guidance: anyone who can push a branch
        # could write one there and target a change at it.
        reason = guidance_target.withheld(args, change, root)
        if reason:
            policy_text = None
            policy_report = dict(policy_report, state="withheld", reason=reason)
    rendered = render_sections(files)
    anchors_all = {path: lines for path, (_, lines) in rendered.items()}
    candidate_rows = security.candidates(checks, static, anchors_all)
    scans, unsupported = security.coverage(files, checks, static)
    limit = args.max_input_tokens
    prompt, anchors, skipped, unseen, fates, estimated, has_text, sent, base_anchors, cut = security.pack(
        files, candidate_rows, policy_text, raw, limit, args.model)
    # A qualifying diagnostic the prompt left out (its patch was not sent, the cap was reached, or the
    # candidates were shed to fit) is not assessed, and is kept for publication as such.
    left = Counter(json.dumps({key: value for key, value in row.items() if key != "id"}, sort_keys=True)
                   for row in sent)
    unsent = []
    for row in candidate_rows:
        key = json.dumps(row, sort_keys=True)
        if left[key]:
            left[key] -= 1
        else:
            unsent.append(row)
    candidates_omitted = len(unsent)
    candidate_rows = sent
    selected = {f.path for f in files}
    omitted = sorted(f.path for f in all_files if f.path not in selected)
    # A deletion or a binary has no text to review; only a patch the forge did not send is coverage lost.
    lost = sorted(f.path for f in files if f.patch_unavailable)
    reviewable = {path for path, lines in anchors.items() if lines} | set(base_anchors)
    counts = receipt.count_files(all_files, selected, reviewable, validated=rendered)
    backend = providers.provider()
    details = {"policy": policy_report, "policy_edited": security.edits_policy(change.files),
               "candidates": candidate_rows, "candidates_omitted": candidates_omitted, "unsent": unsent,
               "assessments": [],
               "scanners": scans, "unsupported": unsupported, "skipped": skipped, "unseen": unseen,
               "context": fates, "answered": False, "cut": cut}
    report = {"provider": backend, "source": change.identity, "head": change.head, "model": args.model or f"{backend}-default",
              "estimated_input_tokens": estimated, "max_input_tokens": limit, "prompt_limit": limit,
              "model_invocations": 0, "cache_hit": False, "omitted": omitted, "checks": checks,
              "findings": [], "dropped": [], "model_usage": None, "drift": drifted, "coverage": counts,
              "security": details}
    if static:
        report["static_checks"] = [static[key] for key in sorted(static)]
    if backend == "cursor" and os.getenv("REVIEW_CURSOR_TEAM_ID"):
        report["cursor_team_id"] = os.environ["REVIEW_CURSOR_TEAM_ID"]
    if qualgen:
        report["qualgen"] = qualgen
    if has_text and estimated > limit:
        counts["skipped"] = len(skipped) + len(reviewable)
        return dict(report, state="over-budget"), 2
    if not has_text and skipped:
        # Not even one patch fits beside the instructions and evidence.
        counts["skipped"] = len(skipped)
        return dict(report, state="over-budget"), 2
    counts["skipped"] = len(skipped)
    if args.estimate:
        return dict(report, state="estimate"), 0
    if has_text:
        row = {"name": "security", "estimated_input_tokens": estimated, "state": "planned"}
        ids = frozenset(row["id"] for row in candidate_rows)
        # Its own parser and cache version, so neither a review's nor a visual answer is read as this one.
        answer, error = run_pass(row, prompt, anchors, args, change.identity, cap=security.MAX_FINDINGS,
                                 timeout=TIMEOUTS["regular"], parse=partial(security.parse_answer, candidate_ids=ids, base_anchors=base_anchors),
                                 version=security.VERSION)
        report.update(model_invocations=row["model_invocations"], model_usage=row.get("model_usage"))
        if row["state"] == "monthly-budget-skipped":
            report["monthly_budget"] = row["budget_reason"]
        if answer is None:
            counts["failed"] = len(reviewable)
            return dict(report, state="model-unavailable", error=error), 2
        counts["reviewed"] = len(reviewable)
        details.update(answered=True, assessments=answer["assessments"])
        report.update(findings=answer["findings"], dropped=answer["dropped"], cache_hit=row["state"] == "cached",
                      severity_counts=severity.counts(answer["findings"]))
    incomplete = bool(omitted or skipped or lost or cut
                      or any(c["state"] != "complete" for c in [*checks, *static.values()]))
    report["state"] = "partial" if incomplete else ("reviewed" if has_text else "empty")
    return report, 2 if incomplete else 0


def account_review_attempts(result, other):
    """Report request-wide model use while retaining the selected head's receipt and findings."""
    calls = result["model_invocations"] + other["model_invocations"]
    usage = total_usage(attempt for attempt in (result, other) if attempt.get("model_usage") is not None)
    combined = dict(result, model_invocations=calls, model_usage=usage)
    if "agent_version" in result and "models" in other:
        # Request-wide, like the call totals: each posted comment names only its own head's models.
        combined.update(receipt.models_record([
            *result.get("models", ()), *other["models"],
            *([None] if result.get("provider_default_model") or other.get("provider_default_model") else []),
            *([receipt.INCOMPLETE] if result.get("model_call_incomplete") or other.get("model_call_incomplete")
              else [])]))
    if result["provider"] == "cursor":
        combined.update(cursor_invocations=calls, cursor_usage=usage)
    return combined


def has_review_result(report):
    return report["state"] in ("reviewed", "empty", "degraded", "partial")


def replacement_allowed(args):
    return (inline.requested(args) and args.expected_head is None and not args.help_comment and not args.visual
            and not args.security)


def run_request(args):
    report, code = review_and_publish(args)
    if not replacement_allowed(args):
        return report, code
    original_published = report.get("publication") == "posted-or-already-present"
    if original_published:
        interrupted = report.get("inline_publication") == "stale" or report.get("inline_publication_interrupted")
    else:
        interrupted = report.get("publication_failure_stage") == "forge"
    if not interrupted:
        return report, code

    # A refused publication can have many causes. Retarget only when the same open change
    # confirms a different SHA. The forge still checks the SHA of every write independently.
    previous = report["head"]
    keep_original = original_published and has_review_result(report)
    try:
        _, live = open_change(args.change, args.expected_change_url, getattr(args, "forge_project", None))
        head = live["headSha"]
    except REQUEST_ERRORS:
        return report, code
    if head == previous:
        return report, code

    original_checkout = getattr(args, "sarif_checkout", args.repo)
    fresh = None
    try:
        if args.request and not retarget_request(args, previous, head, summary_posted=original_published):
            return report, code
        args.expected_head = head
        args.usage_attempt = None  # The replacement has its own usage record, if admission succeeds.
        fresh, fresh_code = review_and_publish(args, replacement=True, keep_original=keep_original)
    except REQUEST_ERRORS as err:
        if stopping:
            raise
        reason = str(err) or type(err).__name__
    else:
        if fresh["publication"] == "posted-or-already-present":
            if has_review_result(fresh):
                return dict(account_review_attempts(fresh, report), superseded_head=previous), fresh_code
            if not keep_original:
                return account_review_attempts(fresh, report), fresh_code
            reason = fresh["state"]
        elif not original_published:
            return account_review_attempts(fresh, report), fresh_code
        else:
            reason = fresh["publication_error"]
    finally:
        args.expected_head = None

    # Keep the first attempt's report, exit code and SARIF source when no replacement report can take over.
    if args.sarif:
        args.sarif_checkout = original_checkout
    failure = {"head": head, "reason": reason}
    if fresh is not None and "publication_failure_stage" in fresh:
        failure["publication_failure_stage"] = fresh["publication_failure_stage"]
    result = dict(report, replacement_failure=failure)
    return (account_review_attempts(result, fresh) if fresh is not None else result), code


def say_failure(args, failure, provider=None, subject="review failed"):
    """The console line for a review that failed, with the category and its allowlisted detail."""
    project = getattr(args, "forge_project", None)
    try:
        provider = provider or providers.provider()
    except ValueError:
        provider = None
    change = getattr(args, "change", None)
    failures.report(failure["category"], provider=provider, forge=getattr(project, "provider", None),
                    change=change if isinstance(change, str) else None, detail=failure["detail"], subject=subject)


def review_and_publish(args, *, replacement=False, keep_original=False):
    args.outcome_evidence = args.outcome_seen = None
    args.automatic_delta = args.automatic_delta_baseline = args.automatic_delta_candidate = None
    args.models_used, args.prepared_replay, args.walkthrough_first = [], False, False
    args.failure = None  # The first named provider or budget failure of this review's passes.
    args.review_failure = None  # Why the review was left without an answer, once that is known.
    report, code = execute(args)
    if report.get("state") == "model-unavailable" and "failure" not in report:
        # The first named failure of its passes: the one that left the review without an answer.
        # Without one, a fixed phrase: the report's `error` can hold text the detail never may.
        report["failure"] = failures.record(*(args.failure or (failures.INTERNAL, "no failure was recorded")))
        args.review_failure = report["failure"]["category"], report["failure"]["detail"]
        say_failure(args, report["failure"], report.get("provider"))
    # Counts come only from this run's ledger commit after the post.
    report.pop("outcomes", None)
    if not os.getenv("REVIEW_STATE_DIR"):
        report.pop("_outcome_plan", None)
    elif not os.path.isdir(state_dir()):  # False, never an error, when the path cannot even be looked up.
        # Findings are tracked only in an existing directory: say so once, rather than fail after the post.
        report.pop("_outcome_plan", None)
        # Only where a defect review would have tracked its findings, and once for the original and its replacement.
        if args.post and args.outcome_evidence and not getattr(args, "untracked_said", False):
            args.untracked_said = True
            print(f"cursor-review: findings are not tracked: REVIEW_STATE_DIR {str(state_dir())!r} is not a directory "
                  "this review can reach", file=sys.stderr)
    elif args.post and args.outcome_evidence:
        try:
            # The plan reads no ledger. The ledger is touched only after the post.
            report["_outcome_plan"] = outcomes.publication_plan(*args.outcome_evidence, seen=args.outcome_seen)
        except Exception as err:  # Tracking is optional; no ledger failure may block publication.
            print(f"cursor-review: finding ledger plan failed: {type(err).__name__}", file=sys.stderr)
    # A posted diagnostic still describes the new SHA. It cannot replace a usable result
    # in either the live report or restart recovery.
    diagnostic_only = keep_original and not has_review_result(report)
    return finish_request(args, report, code, replacement=replacement, diagnostic_only=diagnostic_only)


def failed_publication(args, report, err):
    """A report whose publication failed, with its failure named and logged. A review that had already
    failed keeps that failure: it is why the request was not completed, the publication only why nobody was told."""
    category, detail = failures.classify(err)
    if "failure" not in report:
        report["failure"] = failures.record(category, detail)
    say_failure(args, failures.record(category, detail), report.get("provider"), subject="publication failed")
    return report


def finish_request(args, report, code, *, replacement=False, diagnostic_only=False):
    if args.explain_dropped:
        report["explain_dropped"] = True
        if args.request:
            report["diagnostic_request"] = request_row(args)[2]
    if args.request and request_row(args)[2] > 0:
        # Only a review asked for by comment can point at another comment command: a poller reads it.
        report["comment_request"] = True
    # Older workers recorded authoritative metrics under the Cursor names. A cached visual
    # answer from a new worker can also have leaked its model_usage into that older report.
    if "model_invocations" not in report:
        report.update(model_invocations=report.get("cursor_invocations"), model_usage=report.get("cursor_usage"))
    if "help" not in report and "agent_version" not in report and not getattr(args, "prepared_replay", False):
        # Saved with a prepared publication, so a restart posts the same footer.
        report.update(agent_version=buildinfo.version(), **receipt.models_record(getattr(args, "models_used", None)))
    preparation_error = None
    if args.post:
        confirm_publication(args, report, code)
    automatic = getattr(args, "automatic_review_snapshot", None)
    before_post = partial(confirm_automatic_publication, args, automatic) if automatic is not None else None
    # An automatic review saves no prepared publication: a restart ends it instead of replaying it.
    if args.request and args.post and automatic is None:
        # Older workers read raw provider metrics from these names when resuming a queued post.
        try:
            prepare_publication(args, dict(report, cursor_invocations=report["model_invocations"],
                                           cursor_usage=report["model_usage"]), code)
        except ReviewError as err:
            preparation_error = err
    elif args.request and getattr(args, "usage_attempt", None):
        # Nothing is published, so the usage record is advisory and a queue error must not cost the result.
        try:
            prepare_publication(args, report, code, publication=False)
        except (ReviewError, OSError, RuntimeError) as err:  # RuntimeError: a symlink loop before Python 3.13.
            print(f"cursor-review: could not record review usage: {err}", file=sys.stderr)
    # Sibling heads can move independently while a model runs or between publication retries.
    if (preparation_error is None and getattr(args, "compare_contracts", False) and not args.estimate
            and not args.explain_dropped and not args.security
            and (project := getattr(args, "forge_project", None)) is not None):
        number = int(args.change.rsplit("#", 1)[1])
        report["sibling_contracts"] = contracts.check(project, number, report["head"], args.path)
    outcome_plan = report.pop("_outcome_plan", None)
    cursor = report["provider"] == "cursor"
    report["cursor_invocations"] = report["model_invocations"] if cursor else 0
    report["cursor_usage"] = report["model_usage"] if cursor else None
    if "help" not in report:
        # The answer to /help reviews nothing, so it has no cost or coverage to account for.
        report["receipt"] = receipt.build(report)
    if preparation_error is not None:
        # The model has already run. Preserve its accounting even when preparing the post failed.
        return failed_publication(args, dict(report, publication="failed", publication_error=str(preparation_error),
                                             publication_failure_stage="queue"), preparation_error), 2
    if args.post:
        options = {}
        recover_replacement = replacement and not diagnostic_only
        if recover_replacement:
            path = replacement_receipt(args.queue.parent, request_row(args), report["head"]) if args.request else None
            args.replacement_receipt = path
            options["recovery"] = (path, report["state"])
        if getattr(args, "confirmed_summary", None) != (report["head"], report["state"]):
            try:
                if before_post is not None:
                    if getattr(args, "automatic_review_denied", False):
                        raise ReviewError("Automatic review eligibility changed before inference")
                    before_post()
                    reserve_automatic_attempt(args, report["head"])
                publish(args.change, report["head"], report, project=getattr(args, "forge_project", None),
                        state=getattr(args, "forge_state", None), before_post=before_post, **options)
            except (ReviewError, OSError, ValueError, subprocess.TimeoutExpired) as err:
                return failed_publication(args, dict(
                    report, publication="failed", publication_error=str(err) or type(err).__name__,
                    publication_failure_stage="forge" if isinstance(err, ForgeCommentError) else "summary"), err), 2
        elif "findings" in report:
            mark_left_out(args.change, report["head"], report, project=getattr(args, "forge_project", None),
                          state=getattr(args, "forge_state", None))
        report["publication"] = "posted-or-already-present"
        if (("walkthrough" in report or getattr(args, "walkthrough_first", False))
                and report.get("state") in WALKTHROUGH_STATES and report.get("tier") == "regular"):
            # Later heads of this change are no longer its first review; this head keeps its walkthrough.
            try:
                walkthrough.remember(walkthrough_state(args), getattr(args, "forge_project", None),
                                     args.change.rsplit("#", 1)[1], report["head"])
            except Exception as err:  # The comment is posted: a lost record only offers the walkthrough again.
                print(f"cursor-review: could not record the walkthrough: {type(err).__name__}", file=sys.stderr)
        if args.request and not diagnostic_only:
            # A prepared report can replay optional work without reposting its confirmed summary.
            # For a replacement, try this checkpoint even when the receipt is readable.
            recorded = remember_published_summary(args, report["head"], report["state"])
            if recover_replacement and not recorded and receipt_state(args.replacement_receipt) != report["state"]:
                # The forge confirmed the summary, so its remaining writes still follow on this SHA. Only a
                # stop before this process settles loses the replacement: recovery then has no local record of it.
                print("cursor-review: the replacement summary was posted but its confirmation was not recorded; "
                      "finishing its remaining writes now", file=sys.stderr)
        if automatic is not None:
            record_delta_baseline(args, report)
        if outcome_plan is not None:
            # Read after the post, so the comment never shows the counts or the accept rate.
            accepted = {}
            try:
                report["outcomes"] = outcomes.commit(state_dir(), outcome_plan, accepted=accepted)
            except Exception as err:  # The comment is already posted.
                print(f"cursor-review: finding ledger update failed: {type(err).__name__}", file=sys.stderr)
            else:
                if accepted:
                    report["dispositions"] = accepted
    # The check says how a review for defects ended, and a visual review is none: posted under the
    # same name it would replace that review's findings, or pass for one that never ran.
    # The answer to /help is no review at all.
    # A security review is advisory and never a merge gate: it posts no check either.
    advisory = "security" in report or getattr(args, "security", False)
    publish_status = ("map" not in report and "help" not in report and not advisory
                      and not getattr(args, "shepherd_evidence", False))
    # Only an automatic review rechecks its eligibility before each derived write.
    automatic_writes = {"before_post": before_post} if before_post is not None else {}
    report["forge_status"] = forge_status.outcome(args, report, **automatic_writes) if publish_status else "skipped"
    args.check_posted = report["forge_status"] == "posted"
    if report["forge_status"] == "failed":
        report["forge_status_certain"] = bool(getattr(args, "forge_status_certain", False))
    if advisory:
        report["inline_publication"] = "skipped"  # Its findings are advisory: no line comment carries one.
        # Nor does an advisory review follow up on or resolve the review's threads.
        report["thread_reconciliation"] = "skipped"
    else:
        report.update(inline.outcome(args, report, **automatic_writes))
        report.update(threads.outcome(args, report, outcome_plan, **automatic_writes))
    if args.request and request_row(args)[2] < 0 and report["forge_status"] != "posted":
        return report, 2
    return report, code


def main():
    options = parser()
    args = options.parse_args()
    args.ty_asked = getattr(args, "ty", None) is not None  # Before the project's opt-in is applied.
    # Refused here, before this process may settle a row: a mistaken call must not end a request
    # that another review is running.
    if bool(args.queue) != bool(args.request) or (args.request and not args.change):
        options.error("--queue and --request go together and require --change")
    if getattr(args, "expected_repository_id", None) is not None and not args.change:
        options.error("--expected-repository-id requires --change")
    if args.request:
        try:
            request_row(args)
        except ValueError:
            options.error("--request takes a project, a change number and a comment number")
    # Load PR-Agent settings only from an empty directory, independent of the target repo.
    args.repo = args.repo.resolve()
    args.cache_dir = args.cache_dir.resolve()
    if args.queue:
        args.queue = args.queue.resolve()  # Before the working directory changes.
    if args.go_report:
        args.go_report = args.go_report.resolve()
    if args.qualgen_store:
        args.qualgen_store = args.qualgen_store.resolve()
    old = Path.cwd()
    global stopping
    stopping = False
    asked = signal.signal(signal.SIGTERM, stopped) if args.request else None
    try:
        with ExitStack() as stack:
            state = state_dir().resolve()
            if args.change and os.getenv("CURSOR_REVIEW_POLLER_CHILD") != "1":
                apply_saved_setup(state)
            elif not args.change and auth_mode(providers.provider()) == "api-key":
                load_provider_key(providers.provider())
            # The answer to /help uses no provider: no login, account or budget is resolved for it.
            if (os.getenv("REVIEW_LOGIN_PROFILE") and not args.help_comment
                    and auth_mode(providers.provider()) == "login"):
                stack.enter_context(locked(login_directory(state), fcntl.LOCK_SH))
            if not args.estimate and not args.help_comment and os.getenv("CURSOR_REVIEW_POLLER_CHILD") != "1":
                stack.enter_context(providers.cursor_account())
            if args.max_input_tokens is None and not args.help_comment and not args.f1:
                args.max_input_tokens = (visual_max_input_tokens(state) if args.visual else
                                         security_max_input_tokens(state) if args.security else max_input_tokens(state))
            if args.model is None:
                args.model = os.getenv("REVIEW_MODEL")
            if args.change:
                if os.getenv("CURSOR_REVIEW_POLLER_CHILD") == "1":
                    project = project_from(json.loads(os.environ["REVIEW_FORGE_PROJECT"]))
                else:
                    state.mkdir(mode=0o700, parents=True, exist_ok=True)
                    projects = load_config(state)
                    slug = args.change.rpartition("#")[0]
                    project = next((p for p in projects.values() if p.slug == slug), None)
                    if project is None:
                        raise ReviewError("Use a --change address from the configured review projects")
                    stack.enter_context(forge_credentials(projects))
                slug, _, number = args.change.rpartition("#")
                if project.slug != slug or not number.isascii() or not number.isdecimal():
                    raise ReviewError("Use a --change address from the configured review projects")
                if args.expected_change_url and args.expected_change_url != project.change_url(number):
                    raise ReviewError("Configured project and expected change URL differ")
                args.expected_change_url = project.change_url(number)
                if args.scanner_ci is None and not args.f1:
                    args.scanner_ci = project.scanner_ci
                if getattr(args, "ty", None) is None and not args.f1:
                    args.ty = project.ty
                if args.request:
                    # The row is this review's own only if it is for this change. Until that is
                    # known, nothing here settles it: it may be the row of another, running review.
                    if request_row(args)[:2] != (project.key, int(number)):
                        raise ReviewError("--request names another change than --change")
                    args.own_row = True
                args.forge_project = project
                args.forge_state = state
                args.managed_project = project if project.managed else None
            os.chdir(args.repo)
            if args.sarif:
                args.sarif_resources = stack
            report, status = run_request(args)
            # The review has its report: a failure in it was logged when it was known, and an error from here on,
            # in the export or the cleanup, is not a failed review.
            args.reported = True
            if args.request:
                # At once, before the cleanup or the report can fail.
                native = request_row(args)[2] < 0
                settle(args, review_outcome(report, require_check=native), head=report.get("head"),
                       require_check=native, failure=(report.get("failure") or {}).get("category"))
            if args.sarif:
                # Print the report first, then export while the reviewed checkout is still available.
                print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
                checkout = getattr(args, "sarif_checkout", args.repo)
                sarif.write(old / args.sarif, report, lambda path: blob(checkout, report["head"], path))
                return status
        print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
        return status
    except WriterRecheckDeferred as err:
        print(f"cursor-review: {err}", file=sys.stderr)
        return 2
    except REQUEST_ERRORS as err:
        if stopping:
            # Something failed while leaving because the supervisor asked. That is still an interrupted
            # review, whose row stays started, not one that ran and failed.
            raise Stopped(f"cursor-review: stopped by its supervisor ({err})") from err
        # A review left without an answer for a named reason keeps it: that is why it was not completed. A pass
        # that failed in a review that went on is not: what ended the request is this error.
        reviewed = getattr(args, "review_failure", None)
        # Any named cause of the review stands, the monthly allowance included; an unnamed one gives way.
        cause = reviewed if reviewed and reviewed[0] != failures.INTERNAL else failures.classify(err)
        failure = failures.record(*cause)
        if args.request:
            # Before the diagnostic, which fails when nobody reads it any more.
            settle_failure(args, err, failure["category"])
        print(f"cursor-review: {err}", file=sys.stderr)
        if cause is not reviewed and not getattr(args, "reported", False):
            say_failure(args, failure)  # The review's own failure was said when it was known.
        return 2
    finally:
        if args.request:
            signal.signal(signal.SIGTERM, asked)
        os.chdir(old)


if __name__ == "__main__":
    sys.exit(main())
