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
from . import forge_status, history_signals, inline
from .forge_status import review_outcome
from .discovery import COMMANDS, DROPPED_COMMANDS, context_comments, help_text, refresh_auto_preferences
from .engine import (MAX_FINDINGS, ModelFailure, fit_verification, merge_findings, pack, prompt_advisories, rank,
                     render_sections, review, token_counts, tokens, visible_advisories)
from .source import (AutomaticIneligible, ForgeCommentError, ReviewError, automatic_git_change, automatic_snapshot,
                     ci_refs, classify_absent, commit, forge_change, local_change, open_change, post_comment,
                     check_publication, posted_marker as source_posted_marker, publication_keys as source_publication_keys, receipt_state, replacement_receipt, valid_sha, withheld_identifiers)
from . import auto_delta, buildinfo, failures, guidance_target, more_findings, native_rerun, security, visual, walkthrough, f1


MAX_DEGRADED_ROWS = 50
FORGE_COMMENT_BYTES = 16 * 1024
RECEIPT_COST_BYTES = 512
COMPACT_FINDING_MESSAGE = 140
REQUEST_ERRORS = (ReviewError, OSError, ValueError, TypeError, KeyError, AttributeError,
                  UnidiffParseError, yaml.YAMLError, subprocess.TimeoutExpired)
# Each tier's whole budget is this multiple of the configured input-token limit.
TIERS = {"regular": 1, "mid": 2, "max": 10}
TIMEOUTS = {"regular": 120, "mid": 240, "max": 480}
# Separate caps for the opt-in pre-existing advisories: scanner diagnostics and model-identified defects.
SCANNER_ADVISORY_CAPS = {"regular": 3, "mid": 4, "max": 6}
MODEL_ADVISORY_CAPS = {"regular": 2, "mid": 3, "max": 4}
DEEP_FOCUS = ("Look for what only this wider view shows: a caller the change breaks, behaviour the existing "
              "tests do not cover, and earlier discussion that points to a concrete defect in the shown patch.")
USED = ("included", "truncated")


def add_history(files, checks, packed, estimate, limit, dropped, advisories, *, model=None, **options):
    """Fit a prefix of the notices without changing the chosen patch scope or tier context."""
    if estimate >= limit:
        return packed, estimate
    notices = visible_advisories(advisories, packed[1])
    skipped = frozenset(dropped)
    smallest, largest = 1, len(notices)
    while smallest <= largest:
        count = (smallest + largest) // 2
        candidate = pack(files, checks, skipped, advisories=notices[:count], **options)
        candidate_size = tokens(candidate[0], model)
        if candidate_size <= limit:
            packed, estimate = candidate, candidate_size
            smallest = count + 1
        else:
            largest = count - 1
    return packed, estimate


def fit(files, checks, limit, cap=MAX_FINDINGS, *, title="", description="", focus="", advisories=(), rendered=None,
        scoped=False, commit_messages=False, description_truncated=False, model=None):
    """Fill the prompt with reviewable patches first and use spare space for history."""
    if rendered is None:
        rendered = render_sections(files)
    options = dict(max_findings=cap, focus=focus, rendered=rendered, scoped=scoped,
                   commit_messages=commit_messages, description_truncated=description_truncated)
    if advisories:
        original = pack(files, checks, title=title, description=description, advisories=advisories, **options)
        original_size = tokens(original[0], model) if original[3] else 0
        if original_size <= limit:
            return original, original_size, original_size, []

    packed, estimate, full, dropped, has_metadata = fit_patch(files, checks, limit, title, description, model=model, **options)
    if not advisories:
        return packed, estimate, full, dropped
    if estimate > limit:
        return original, original_size, original_size, []
    if not has_metadata:
        title = description = ""
    packed, estimate = add_history(files, checks, packed, estimate, limit, dropped, advisories,
                                   title=title, description=description, model=model, **options)
    return packed, estimate, original_size, dropped


def fit_patch(files, checks, limit, title, description, *, model=None, **options):
    """Pack the prompt, leaving out whole files until it fits the input budget.

    Returns the prompt, token estimates, skipped paths and whether author context was kept.
    """
    full_pack = pack(files, checks, title=title, description=description, **options)
    counts = token_counts(full_pack[0], model) if full_pack[3] else (0,)
    full_counts = counts
    full = max(counts)
    if full <= limit:
        return full_pack, full, full, [], bool(title or description)
    if title or description:
        plain = pack(files, checks, **options)
        plain_estimate = tokens(plain[0], model)
        if plain_estimate <= limit:
            return plain, plain_estimate, full, [], False
    # Measure each file with its scanner evidence before choosing what to leave out.
    # A file that cannot fit alone leaves first, so a smaller file can still be reviewed.
    findings_by_path = defaultdict(list)
    for check in checks:
        for finding in check["findings"]:
            findings_by_path[finding["path"]].append(finding)
    singleton = dict(options, scoped=options["scoped"] or len(files) > 1)
    overhead = token_counts(pack([], [], title=title, description=description, **singleton)[0], model)
    sizes = {}
    fits_alone = set()
    for file in files:
        if options["rendered"][file.path][0] is not None:
            file_checks = [{"findings": findings_by_path.get(file.path, ())}]
            standalone, _, _, _ = pack([file], file_checks, title=title, description=description, **singleton)
            standalone_counts = token_counts(standalone, model)
            if max(standalone_counts) <= limit:
                fits_alone.add(file.path)
            sizes[file.path] = tuple(size - shared for size, shared in zip(standalone_counts, overhead))
    priorities = {path: (path in fits_alone, rank(path)) for path in sizes}
    if len(overhead) == 1:
        queue = deque(sorted(sizes, key=lambda path: (priorities[path], -sizes[path][0], path)))

        def next_path(_counts):
            return queue.popleft()
    else:
        next_path = engine.EncodingDropOrder(sizes, priorities).pop

    def pack_scope(skipped):
        return pack(files, checks, frozenset(skipped), title, description, **options)

    def narrow_prefix(order, first, packed, counted, fixed=frozenset()):
        # Check exact counts because standalone and combined token boundaries differ.
        last = len(order)
        while max(counted) <= limit and first < last:
            length = (first + last) // 2
            candidate = pack_scope(fixed.union(order[:length]))
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counted, last = candidate, candidate_counts, length
            else:
                first = length + 1
        return packed, counted, order[:last]

    packed = full_pack
    dropped = []
    skipped = set()
    batch_start = 0
    while max(counts) > limit and len(skipped) < len(sizes):
        batch_start = len(dropped)
        # The estimates are approximate, so recount before removing the last file.
        while len(dropped) == batch_start or (len(skipped) < len(sizes) - 1 and max(counts) > limit):
            path = next_path(counts)
            counts = tuple(total - size for total, size in zip(counts, sizes[path]))
            skipped.add(path)
            dropped.append(path)
        packed = pack_scope(skipped)
        counts = token_counts(packed[0], model) if packed[3] else (0,)
    packed, counts, dropped = narrow_prefix(dropped, batch_start + 1, packed, counts)
    skipped = set(dropped)
    fits = packed[3] and max(counts) <= limit
    if fits and len(overhead) > 1 and len(skipped) > 1:
        # An earlier greedy choice can become unnecessary after later removals.
        # Plan restorations together and recount once, then trim the batch if needed.
        restored = []
        projected = counts
        for path in reversed(dropped):
            if len(restored) == len(skipped) - 1:
                break  # The full prompt is already known to be over budget.
            added = tuple(total + size for total, size in zip(projected, sizes[path]))
            if path in fits_alone and max(added) <= limit:
                restored.append(path)
                projected = added
        if restored:
            fixed = skipped.difference(restored)
            candidate = pack_scope(fixed)
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counts = candidate, candidate_counts
                skipped = fixed
            else:
                packed, counts, omitted = narrow_prefix(restored[::-1], 1, packed, counts, fixed)
                skipped = fixed.union(omitted)
        if len(skipped) > 2:
            quotas = Counter(priorities[path] for path in skipped)
            pair = engine.complementary_pair(sizes, priorities, quotas, full_counts)
            if pair:
                candidate = pack_scope(pair)
                candidate_counts = token_counts(candidate[0], model)
                if max(candidate_counts) <= limit:
                    packed, counts, pair = narrow_prefix(pair, 1, candidate, candidate_counts)
                    skipped = set(pair)
        if len(skipped) > 1:
            # Large reductions in opposite encodings can work together even when
            # each looks weak on its own. Try one alternate order within the
            # number of removals already made at each priority.
            remaining = Counter(priorities[path] for path in skipped)
            alternate = []
            for path in sorted(sizes, key=lambda path: (priorities[path], -max(sizes[path]), path)):
                priority = priorities[path]
                if remaining[priority]:
                    alternate.append(path)
                    remaining[priority] -= 1
                    if len(alternate) == len(skipped) - 1:
                        break
            candidate = pack_scope(alternate)
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counts, alternate = narrow_prefix(alternate, 1, candidate, candidate_counts)
                skipped = set(alternate)
    if (title or description) and (not fits or len(skipped) > 1):
        fitted, estimate, _, without_metadata, _ = fit_patch(files, checks, limit, "", "", model=model, **options)
        if fitted[3] and estimate <= limit and (not fits or len(without_metadata) < len(skipped)):
            return fitted, estimate, full, without_metadata, False
    if not fits:
        return full_pack, full, full, [], bool(title or description)
    return packed, max(counts), full, sorted(skipped), bool(title or description)


def shown_description(kind, fates):
    state = next((row["state"] for row in fates if row["name"] == "change description"), "empty")
    if state not in USED:
        return ""
    return "truncated" if kind == "author" and state == "truncated" else kind


def with_context(files, checks, packed, estimated, dropped, limit, cap, names, raw, *, rendered, focus="",
                 scoped=False, description_kind="", model=None):
    """Fit tier-specific context to an already selected scope."""
    room = limit - (120 if focus else 80)
    allowance = tuple(room - count for count in token_counts(packed[0], model))
    text, fates = context.assemble(names, raw, allowance, model=model)
    options = dict(max_findings=cap, focus=focus, rendered=rendered, scoped=scoped)
    baseline = estimated
    if text:
        skipped = frozenset(dropped)
        wider = pack(files, checks, skipped, context=text, **options)
        size = tokens(wider[0], model)
        if size <= limit:
            packed, estimated, baseline = wider, size, size
            kind = shown_description(description_kind, fates)
            if kind:
                guided = pack(files, checks, skipped, context=text, context_description=kind, **options)
                guided_size = tokens(guided[0], model)
                if guided_size <= baseline:
                    packed, estimated = guided, guided_size
        else:
            fates = [dict(row, state="dropped") if row["state"] in USED else row for row in fates]
            text = ""
    return packed, estimated, fates, text, baseline


def run_attempt(row, prompt, anchors, args, source, *, cap, timeout, originals=None, **options):
    """Run one pass and record billing data only for fresh provider calls."""
    confirm_queued_writer(args)
    before = engine.started
    if args.explain_dropped and originals is None:
        options["explain_dropped"] = True
    automatic = getattr(args, "automatic_review_snapshot", None)
    project = getattr(args, "forge_project", None)
    monthly = project is not None and (project.monthly_input_tokens is not None or monthly_budget.ENV in os.environ)
    if monthly or automatic is not None:
        def reserve_input():
            reserved = False
            if automatic is not None:
                if getattr(args, "automatic_review_denied", False):
                    raise ReviewError("Automatic review eligibility changed")
                args.automatic_review_denied = True
                # Identity, commands, then identity again: a stop posted during the first identity read
                # and a retarget during the command read are both seen before any token is spent.
                confirm_automatic_publication(args, automatic)
                reserved = reserve_automatic_attempt(args, args.expected_head)
                args.automatic_review_denied = False
            if monthly:
                state = getattr(args, "forge_state", None) or state_dir().resolve()
                try:
                    monthly_budget.reserve_project(state, project, row["estimated_input_tokens"])
                except monthly_budget.Exhausted:
                    # No debit or provider call was possible. A later eligible summary
                    # can take its own reservation, while an earlier effect stays recorded.
                    if reserved:
                        release_unspent_automatic_attempt(args)
                    raise

        options["reserve_input"] = reserve_input
    try:
        answer, cached = review(prompt, args.model, anchors, args.cache_dir, source,
                                limit=cap, timeout=timeout, originals=originals, **options)
    except monthly_budget.Denied as err:
        row.update(state="monthly-budget-skipped", model_invocations=0, budget_reason=str(err))
        args.failure = failures.first(getattr(args, "failure", None), failures.classify(err))
        return None, str(err), False
    except ModelFailure as err:
        row.update(state="failed", model_invocations=engine.started - before)
        if row["model_invocations"] and err.usage is not None:
            row["model_usage"] = err.usage
        note_models(args, row, None, failure=err)
        args.failure = failures.first(getattr(args, "failure", None), failures.classify(err))
        return None, str(err), err.interrupted
    except (ReviewError, OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired, yaml.YAMLError) as err:
        row.update(state="failed", model_invocations=engine.started - before)
        note_models(args, row, None, failure=err)
        args.failure = failures.first(getattr(args, "failure", None), failures.classify(err))
        return None, str(err) if isinstance(err, ReviewError) else type(err).__name__, False
    row.update(state="cached" if cached else "called", model_invocations=engine.started - before)
    note_models(args, row, answer)
    usage = answer.get("model_usage", answer.get("cursor_usage"))
    if not cached and usage is not None:
        row["model_usage"] = usage
    return answer, None, False


def configured_model(args):
    """The model named in the settings, or None for the provider's default (`auto` included)."""
    model = providers.public_model(getattr(args, "model", None) or "")
    return model if model and model.lower() != "auto" else None


def note_models(args, row, answer, failure=None):
    """Record the models an attempt used on its row and for the request: the names the provider reported for
    the answer (kept with a cached answer), else the configured model, else the provider's unnamed default.
    An attempt that called no provider and reused no answer used no model. A failed attempt names a model only
    on evidence that one ran: names the provider reported, usage that spent tokens, or an answer that was
    refused or could not be saved. One that started the CLI without such evidence, as when the CLI refuses its
    credentials, is recorded as a model call that did not complete. Attribution never fails a review: if
    recording raises, the attempt is recorded as a custom model."""
    if not (row.get("model_invocations") or row.get("state") in ("called", "cached")):
        return
    try:
        reported = [name for source in ((answer or {}).get("models"), getattr(failure, "models", None))
                    for name in (source if isinstance(source, (list, tuple)) else [source])]
        # Vetted again: an answer cached by an earlier build carries names its rules allowed.
        names = []
        for name in map(providers.public_model, reported):
            if name and name not in names:
                names.append(name)
        # Usage counts only when it spent tokens: a CLI that refuses its credentials can still print zeroed usage.
        try:
            spent = any(receipt.usage_totals(getattr(failure, "usage", None)).values())
        except Exception:
            spent = False  # Unreadable usage is no evidence either way; reported names still count.
        inferred = answer is not None or bool(names) or spent or getattr(failure, "answered", False) is True
        if not inferred:
            row["models"] = []
            row["model_call_incomplete"] = True
            recorded = [receipt.INCOMPLETE]
        else:
            if not names and (configured := configured_model(args)):
                names = [configured]
            row["models"] = names
            recorded = names or [None]
    except Exception:
        # Never claim a model ran without an answer to show for it.
        if answer is not None:
            row["models"] = recorded = [providers.CUSTOM]
        else:
            row["models"], row["model_call_incomplete"], recorded = [], True, [receipt.INCOMPLETE]
    used = getattr(args, "models_used", None)
    if used is None:
        used = args.models_used = []
    used.extend(recorded)


def attempt_record(row):
    totals = receipt.usage_totals(row.get("model_usage"))
    return {"model_invocations": row["model_invocations"], "usage_complete": {"input", "output"} <= totals.keys()}


def run_pass(row, prompt, anchors, args, source, *, cap, timeout, originals=None, retry_head=None, remaining=0, **options):
    answer, error, interrupted = run_attempt(
        row, prompt, anchors, args, source, cap=cap, timeout=timeout, originals=originals, **options)
    if not (retry_head and interrupted and row["model_invocations"]):
        return answer, error
    cost = row["estimated_input_tokens"]
    decision = retry_head() if cost <= remaining else "budget-unavailable"
    row["retry"] = {"state": decision, "first_usage_reported": "model_usage" in row}
    # Per provider attempt: whether it called the provider and reported both input and output.
    attempts = [attempt_record(row)]
    if decision != "admitted":
        return answer, error

    # The second attempt reserves its own prompt against any monthly allowance.
    second = {"estimated_input_tokens": cost}
    retried, retry_error, _ = run_attempt(second, prompt, anchors, args, source, cap=cap, timeout=timeout, **options)
    row["retry"].update(state=second["state"], second_usage_reported="model_usage" in second,
                        attempts=[*attempts, attempt_record(second)])
    if second["state"] == "monthly-budget-skipped":
        # Nothing was reserved or called, so the pass keeps its first estimate and the timeout error.
        row["budget_reason"] = second["budget_reason"]
        return answer, error
    answer, error = retried, retry_error
    if second["model_invocations"]:
        # A cache hit or a failure before the provider started reserved nothing for the retry.
        row["estimated_input_tokens"] += cost
    row["state"] = "called" if answer is not None else "failed"
    row["model_invocations"] += second["model_invocations"]
    usage = total_usage([row, second])
    if usage is not None:
        row["model_usage"] = usage
    return answer, error


def current_retry_head(args, head):
    """Check the same source identity again before paying for an interrupted review."""
    try:
        if args.change:
            _, change = open_change(args.change, args.expected_change_url, getattr(args, "forge_project", None))
            current = change["headSha"]
        else:
            current = commit(args.repo, ci_refs()[1] if args.ci else (args.head or "HEAD"))
    except (ReviewError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return "head-unavailable"
    return "admitted" if current == head else "head-moved"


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
    if not any(block in context.MID for _, block in used):
        return "regular"
    return "max" if any(name == "deep" and block not in context.MID for name, block in used) else "mid"


def total_usage(passes):
    """Preserve a single usage record and sum additive counters across fresh passes."""
    samples = [row["model_usage"] for row in passes if "model_usage" in row]
    if len(samples) <= 1:
        return next(iter(samples), None)
    totals = {}
    for sample in samples:
        for key, value in sample.items():
            if type(value) in (int, float):
                totals[key] = totals.get(key, 0) + value
    return totals or None


def row_head(issue, *, compact=False, shorten_path=False, withheld=()):
    """A finding's row up to its message: path, line, severity and title."""
    # Fence displayed text after clipping so the shortened value stays literal. The path is the change author's
    # and is redacted like the model's text, whole before it is abbreviated: a file named with an address shape
    # must neither make the helper refuse the summary nor hide the finding.
    path = scanners.redact(issue["path"], withheld)
    if shorten_path and len(path) > 80:
        tag = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]  # Of the path as shown: no digest of a redacted span.
        path = f"…/{path[-80:]} [{tag}]"
    status = issue.get("verification_status")
    prefix = {"confirmed": "Confirmed ", "unverified": "Unverified "}.get(status, "")
    # Redacted whole, before clipping: a refused span cut at the limit would no longer match.
    title = fence(scanners.redact(prefix + issue["title"], withheld), 60 if compact else None)
    return f"- {fence(path)}:{issue['line']} — {severity.label(issue, withheld=withheld)}{title}. "


def finding_line(issue, *, compact=False, shorten_path=False, clip=None, withheld=()):
    message = fence(scanners.redact(issue["message"], withheld), COMPACT_FINDING_MESSAGE if compact else clip)
    earlier = issue.get("carried_from")
    return (row_head(issue, compact=compact, shorten_path=shorten_path, withheld=withheld) + message
            + (" (shortened)" if clip else "")
            + (f" (from the review of `{auto_delta.short(earlier)}`, file unchanged since)" if earlier else ""))


POLICY_ROWS = 8


def policy_rows(report, *, withheld=()):
    """Review policy findings, ahead of the model's. Paths come from the change, so they are quoted as code."""
    issues = report.get("policy_findings") or []
    if not issues:
        return []
    rows = [f"Review policy findings: {len(issues)}. They are made from the patch, not by the model, "
            "and repository guidance cannot remove them."]
    for issue in issues[:POLICY_ROWS]:
        where = fence(issue["path"], 120)
        if issue["line"] is not None:
            where += f":{issue['line']}"
        elif issue.get("base_line") is not None:
            where += f" (base line {issue['base_line']})"
        rows.append(f"- {where} — {severity.label(issue, withheld=withheld)}{fence(issue['title'])}. "
                    f"{fence(issue['message'], 320)}")
    if len(issues) > POLICY_ROWS:
        rows.append(f"{len(issues) - POLICY_ROWS} more review policy findings omitted from this comment.")
    return rows


def verification_line(issue, position):
    summary = issue.get("verification_summary")
    if summary and not any(scanners.withheld(summary[key]) for key in ("trigger", "consequence")):
        return (f"- Verification details for finding {position} (head line {summary['line']}). "
                f"Trigger {fence(summary['trigger'])}. Consequence {fence(summary['consequence'])}.")
    return f"- Verification details unavailable for finding {position}."


def size_of(text):
    return len(text.encode("utf-8"))


def shortened_finding(issue, allowance, withheld):
    """The finding row with the longest message that fits, keeping at least the compact 140 characters."""
    low, high, best = COMPACT_FINDING_MESSAGE, len(issue["message"]), None
    while low <= high:
        middle = (low + high) // 2
        row = comment_text([finding_line(issue, clip=middle, withheld=withheld)])
        if size_of(row) <= allowance:
            best, low = row, middle + 1
        else:
            high = middle - 1
    return best


def bounded_findings(issues, space, withheld):
    """Reserve the minimum for each row before sharing space for additional detail."""
    full = [comment_text([finding_line(issue, withheld=withheld)]) for issue in issues]
    rows = full.copy()
    for index, issue in enumerate(issues):
        if len(issue["message"]) > COMPACT_FINDING_MESSAGE:
            shortened = comment_text([finding_line(issue, clip=COMPACT_FINDING_MESSAGE, withheld=withheld)])
            rows[index] = min((full[index], shortened), key=size_of)
    minimum_sizes = [size_of(row) for row in rows]
    remaining = space - sum(minimum_sizes)
    if remaining < 0:
        return None

    order = sorted(range(len(issues)), key=lambda index: size_of(full[index]))
    for position, index in enumerate(order):
        allowance = minimum_sizes[index] + remaining // (len(order) - position)
        if size_of(full[index]) <= allowance:
            rows[index] = full[index]
        else:
            rows[index] = shortened_finding(issues[index], allowance, withheld) or rows[index]
        remaining -= size_of(rows[index]) - minimum_sizes[index]
    return rows


def comment_text(rows):
    # A finding may quote multiline source, including forge quick actions.
    return "\n".join(" ".join(line.splitlines()) for line in rows) + "\n"


def omission_notice(count, label):
    return f"{count} {label} omitted from this comment.\n" if count else ""


def fit_comment_rows(rows, allowance, label, *, already_omitted=0):
    """Fit whole rows and count entries that could not be shown."""
    rendered = [comment_text([row]) for row in rows]
    sizes = [len(row.encode("utf-8")) for row in rendered]
    notice = omission_notice(already_omitted, label)
    if sum(sizes) + len(notice.encode("utf-8")) <= allowance:
        return "".join(rendered) + notice
    omitted = already_omitted + len(rows)
    remaining = allowance - len(omission_notice(omitted, label).encode("utf-8"))
    included = []
    for row, size in zip(rendered, sizes, strict=True):
        if size <= remaining:
            included.append(row)
            remaining -= size
            omitted -= 1
    return "".join(included) + omission_notice(omitted, label)


def lines_notice(count, label):
    """An omission notice whose label is a plural that starts with "lines": one omitted row reads "1 line"."""
    return omission_notice(count, label.replace("lines", "line", 1) if count == 1 else label)


def fit_leading_rows(rows, allowance, label):
    """Fit the leading rows that fit, in order, and count the rest: a later row never shows without those before it."""
    def notice(count):
        return lines_notice(count, label)

    rendered = [comment_text([row]) for row in rows]
    if sum(size_of(row) for row in rendered) <= allowance:
        return "".join(rendered)
    included = []
    for row in rendered:
        if size_of("".join(included) + row + notice(len(rows) - len(included) - 1)) > allowance:
            break
        included.append(row)
    return "".join(included) + notice(len(rows) - len(included))


def fit_section(rows, allowance, label):
    """The section's text within the allowance: all of it when it fits, otherwise its leading rows and a
    count of the rest, or nothing when not even that count fits."""
    fitted = fit_leading_rows(rows, allowance, label) if rows else ""
    return fitted if size_of(fitted) <= allowance else ""


TIER_SHORTENED = "Some review details were shortened to fit the forge comment."


def fit_tier_comment(header, findings, coverage, extra_coverage, outside, details, footer, *, coverage_label, withheld):
    """Keep finding summaries and coverage before spending space on optional evidence."""
    body = comment_text(header + [TIER_SHORTENED])  # The rows follow it: publish counts on that.
    end = comment_text(footer)
    space = FORGE_COMMENT_BYTES - len((body + end).encode("utf-8"))

    exact = [comment_text([finding_line(issue, compact=True, withheld=withheld)]) for issue in findings]
    abbreviated = [comment_text([finding_line(issue, compact=True, shorten_path=True, withheld=withheld)])
                   for issue in findings]
    model = [min((full, short), key=lambda row: len(row.encode("utf-8")))
             for full, short in zip(exact, abbreviated, strict=True)]
    space -= sum(len(row.encode("utf-8")) for row in model)

    evidence_label = "check and history rows"
    outside_label = "files outside review coverage"
    evidence_notice = len(omission_notice(len(details), evidence_label).encode("utf-8"))
    outside_notice = len(omission_notice(len(outside), outside_label).encode("utf-8"))
    skipped = fit_comment_rows(coverage, space - evidence_notice - outside_notice,
                               coverage_label, already_omitted=extra_coverage)
    space -= len(skipped.encode("utf-8"))
    outside_text = fit_comment_rows(outside, space - evidence_notice, outside_label)
    space -= len(outside_text.encode("utf-8"))

    for index, full in enumerate(exact):
        cost = len(full.encode("utf-8")) - len(model[index].encode("utf-8"))
        if cost <= space - evidence_notice:
            model[index] = full
            space -= cost
    evidence = fit_comment_rows(details, space, evidence_label)
    return body + "".join(model) + skipped + outside_text + evidence + end


GUIDANCE_UNAVAILABLE = {
    "not-default-branch": "Repository guidance not applied: the change does not target the default branch.",
    "default-branch-unknown": "Repository guidance not applied: the default branch could not be determined.",
    "timed-out": "Repository guidance was not read: the lookup ran out of time.",
    "base-unavailable": "Repository guidance was not read: the target commit could not be resolved or listed."}


def verification_floor(plans, files, cap, model):
    """Tokens of a status-only verification prompt for as many findings as the passes may return.

    Findings are unknown until the passes answer, so each stands in as a finding on a planned line
    with a title and message of VERIFICATION_FLOOR_TEXT characters, cited without surrounding lines.
    """
    lines = [(path, line) for _, _, locations, _ in plans for path, rows in sorted(locations.items())
             for line in sorted(rows)[:1]]
    if not lines:
        return 0
    count = cap * len(plans)
    # Distinct numbers tokenize densely, unlike a run of one character, so the floor is not understated.
    text = " ".join(str(number) for number in range(VERIFICATION_FLOOR_TEXT))
    stand_ins = [{"path": path, "line": line, "end_line": line, "title": text[:60],
                  "message": text[:VERIFICATION_FLOOR_TEXT]} for path, line in (lines * count)[:count]]
    return tokens(engine.verification(stand_ins, files, 0, with_summary=False), model)


VERIFICATION_FLOOR_TEXT = 600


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

def guidance_rows(rule_report):
    """Summary rows for repository guidance. A pass that failed before an answer did not apply its rules."""
    if not rule_report:
        return []
    body = []
    for name, details in rule_report["passes"].items():
        if details.get("state") == "not sent":
            if details["applied"]:
                body.append(f"Repository guidance, {name}: not sent, the pass did not complete.")
            continue
        if details.get("state") == "reclaimed":
            body.append(f"Repository guidance, {name}: none; verification took back the finding passes' guidance "
                        f"tokens to fit its findings. Applicable rule files left out: {len(details.get('omitted', []))}.")
            continue
        names = ", ".join(fence(path, 96) for path in details["applied"][:3])
        remaining = max(0, len(details["applied"]) - 3)
        if remaining:
            names += f" and {remaining} more"
        if names or details["omitted"]:
            body.append(f"Repository guidance, {name}: {names or 'none applied'}. "
                        f"{len(details['omitted'])} omitted for token budget.")
    if rule_report["state"] in GUIDANCE_UNAVAILABLE:
        body.append(GUIDANCE_UNAVAILABLE[rule_report["state"]])
    if rule_report.get("timed_out"):
        body.append("Repository guidance lookup ran out of time. Later rule files were not read.")
    if rule_report["tree_capped"]:
        body.append("Repository guidance discovery could not cover every reviewed path. Remaining paths are unknown.")
    if rule_report["omitted"] or rule_report["unread_matching_rules"]:
        body.append(f"Repository guidance files skipped: {len(rule_report['omitted'])}. "
                    f"Matching rule files left unread: {rule_report['unread_matching_rules']}.")
    return body


PROPOSED_TITLE = "With this change's proposed review rules (advisory, does not affect the result)"
PROPOSED_ROWS = 10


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
                 budget):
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
                        deep=deep, decisive=decisive)
    except (ReviewError, OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as err:
        # An advisory failure is reported in its own field and never ends the review.
        row.setdefault("model_invocations", 0)
        if row["state"] == "planned":
            row["state"] = "failed"
        result.update(state="failed", reason=type(err).__name__)


def run_and_compare(result, row, prompt, locations, args, source, *, cap, timeout, first, deep, decisive):
    answer, error = run_pass(row, prompt, locations, args, source, cap=cap, timeout=timeout)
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


def proposed_rows(result, withheld=()):
    """The advisory section's rows. Its findings are never part of the decisive result."""
    if not result or result["state"] == "not-applicable":
        return []
    rows = [f"Rule files changed: {', '.join(fence(path, 96) for path in result['changed_rules'][:3])}"
            + (f" and {len(result['changed_rules']) - 3} more" if len(result["changed_rules"]) > 3 else "") + "."]
    if result["state"] != "completed":
        reason = result.get("reason") or "the pass did not run"
        return [*rows, f"Advisory pass {'failed' if result['state'] == 'failed' else 'not run'}: {fence(reason, 200)}."]
    suppressed, added = result["only_with_current"], result["only_with_proposed"]
    rows.append(f"Proposed rules applied: {', '.join(fence(path, 96) for path in result['applied'][:3]) or 'none'}"
                + (f" and {len(result['applied']) - 3} more" if len(result["applied"]) > 3 else "")
                + f". Advisory findings: {len(result['findings'])}, estimated {result['estimated_input_tokens']} "
                  "input tokens.")
    rows.append(f"Decisive findings the proposed rules did not reproduce, so they may weaken review: {len(suppressed)}.")
    rows.extend(finding_line(issue, compact=True, withheld=withheld) for issue in suppressed[:PROPOSED_ROWS])
    rows.append(f"Findings only with the proposed rules: {len(added)}.")
    rows.extend(finding_line(issue, compact=True, withheld=withheld) for issue in added[:PROPOSED_ROWS])
    if len(suppressed) > PROPOSED_ROWS or len(added) > PROPOSED_ROWS:
        rows.append("More differences are in the JSON report.")
    rows.append("Two model runs vary, so these differences are indicative, not proof.")
    return rows


def proposed_section(result, spare, withheld=(), receipt_line=None):
    """A collapsed section, with the advisory pass's receipt line, that fits in `spare` bytes, or nothing.

    The decisive comment and its receipt are fitted first, so neither ever gives way to this section.
    """
    rows = proposed_rows(result, withheld)
    if not rows:
        return ""
    if receipt_line:
        rows = [receipt_line, *rows]
    opening = comment_text(["", f"<details><summary>{PROPOSED_TITLE}</summary>", ""])
    closing = comment_text(["", "</details>"])
    short = rows[:2] if receipt_line else rows[:1]
    for candidate in (rows, [*short, "Advisory details did not fit this comment; they are in the JSON report."]):
        text = opening + comment_text(candidate) + closing
        if size_of(text) <= spare:
            return text
    return ""


def evidence(report):
    """Scanner, history and drift rows. None of it comes from the model or enters a prompt."""
    body = []
    for check in report["checks"]:
        if check["state"] != "complete":
            body.append(f"- {check['tool']}: could not check {fence(check.get('path') or check.get('reason', ''))}")
        for item in check["findings"]:
            detail = " ".join(part for part in (fence(item["rule"]), fence(item.get("message", ""))) if part)
            body.append(f"- {fence(item['path'])}:{item['line']} — {detail}")
    if report.get("static_checks"):
        body.extend(["", *scanners.summary(report["static_checks"]), ""])
    if "qualgen" in report:
        body.extend(["", *history.summary(report["qualgen"]), ""])
    if "history_signals" in report:
        body.extend(["", *history_signals.summary(report["history_signals"]), ""])
    if "drift" in report:
        body.extend(["", *drift.summary(report["drift"]), ""])
    if "sibling_contracts" in report:
        if rows := contracts.summary(report["sibling_contracts"]):
            body.extend(["", *rows, ""])
    body.extend(guidance_rows(report.get("review_rules")))
    return body


def rejection_rows(dropped):
    """Locations of the findings the checks rejected. An over-limit finding passed them, so only its count shows."""
    # A reply can repeat one finding through YAML aliases; one row per distinct rejection.
    # Rows are kept apart by what they show, the same key the engine spends its detail slots on.
    distinct = {}
    for item in dropped:
        if item["reason"] != engine.OVER_LIMIT:
            distinct.setdefault(engine.detail_key(item), item)
    rejected = list(distinct.values())
    rows = []
    for item in rejected[:engine.REJECTION_DETAILS]:
        where = fence(item["path"], 100) or "Unknown path"
        if (start := item["line"]) is not None:
            where += f" at line {start}"
            if (end := item.get("end_line", start)) != start:
                where += f" through {end}"
        row = f"- {where} — {item['reason']}."
        if item.get("diff_markers"):
            row += " Removing copied diff markers (such as a leading `+` or space) makes the quote match the cited source."
        elif unmatched := item.get("unmatched_quote_row"):
            row += f" The first unmatched code row is line {unmatched} of the quoted snippet."
        rows.append(row)
    if len(rejected) > len(rows):
        rows.append(f"{len(rejected) - len(rows)} additional rejections omitted from these details.")
    return rows


def render_publication(format_summary, report, max_bytes):
    """Fit the posted content and use it for retry identity without the variable costs."""
    if "receipt" not in report:
        return format_summary([], True), {}

    cost, coverage = receipt.render(report["receipt"])

    def fitted(value):
        """The content fitted ahead of the footer whose attribution `value` renders (None: the plain line)."""
        # Different billing text must leave the same room for evidence on a cached retry.
        fitted_cost = cost + " " * max(0, RECEIPT_COST_BYTES - size_of(cost))
        text = format_summary([fitted_cost, coverage], value is not None)
        if size_of(text) > max_bytes:
            # A very full comment might only fit with the actual cost line.
            fitted_cost = cost
            text = format_summary([cost, coverage], value is not None)
        return text.removesuffix(comment_text(receipt.footer([fitted_cost, coverage], value)))

    text = fitted(report["receipt"]) + comment_text(receipt.footer([cost, coverage], report["receipt"]))
    # The retry keys are fitted on their own with the plain attribution line, so neither the version nor the
    # model names, whose length can change what else fits, change them: a repeat of the same review at the
    # same head after an upgrade is still recognized as already posted.
    legacy_body = receipt.dedupe_body(format_summary([], False), report)
    visible = fitted(None) + comment_text(receipt.footer([coverage]))
    return text, {"dedupe_body": visible, "legacy_dedupe_body": legacy_body}


def publish(address, head, report, *, project=None, state=None, recovery=None, before_post=None):
    _, number = address.rsplit("#", 1)
    state = state if state is not None else state_dir()
    if "help" in report:
        # Fixed text from the command table. A repeat at the same head finds it already posted.
        post_comment(project, int(number), head, help_text(), state)
        return
    if "map" in report:
        # A visual review is a comment of its own shape, laid out and bounded by its module.
        details = evidence(report)
        def format_visual(lines, attribution):
            return "\n".join(visual.comment(report, details, receipt_lines=lines, attribution=attribution)) + "\n"

        text, options = render_publication(format_visual, report, visual.MAX_COMMENT_BYTES)
        if len(text.encode("utf-8")) > visual.MAX_COMMENT_BYTES:
            raise ReviewError("Visual review exceeded the forge comment limit")
        post_comment(project, int(number), head, text, state, **options)
        return
    if "security" in report:
        # An advisory security review is a comment of its own shape, laid out and bounded by its module.
        if screen_past_cap(project, int(number), head, report) and before_post is not None:
            before_post()  # Screening took time since the last eligibility check: an automatic review checks again.
        past = [issue for issue in report["findings"] if issue.get("beyond_cap")]
        items = [(finding_id(issue), row) for issue, row in zip(past, security.more_rows(report)) if row is not None]
        held = {}

        def format_security(lines, attribution):
            # The retry keys (attribution=False) name the findings past the cap by a digest instead.
            if attribution:
                held["shown"] = 0  # Set again by the section this rendering fits, if it fits one.
            text = "\n".join(security.comment(report, receipt_lines=lines, attribution=attribution,
                                               past_cap=attribution, held=held if attribution else None)) + "\n"
            return text if attribution else past_cap_digest(report) + text

        text, options = render_publication(format_security, report, security.MAX_COMMENT_BYTES)
        if len(text.encode("utf-8")) > security.MAX_COMMENT_BYTES:
            raise ReviewError("Security review exceeded the forge comment limit")
        mine = [key for key, _ in items[:held.get("shown", 0)]]
        if past:
            options["keep"] = json.dumps(mine)
        recorded = post_comment(project, int(number), head, text, state, **options)
        label = providers.LABELS[report.get("provider", "cursor")]
        record = follow_up_record(project, int(number), head, state, text, options) if past else None
        # A released-build body is matched against every finding past the cap, whatever this run's screening.
        every = [(finding_id(issue), row) for issue in past if (row := security.finding_row(issue)) is not None]
        post_follow_ups(project, int(number), head, state, f"{label} security review of {head}",
                        published_ids(recorded, mine, every, record), items, security.MAX_FINDINGS,
                        record=record, report=report, before_post=before_post)
        return
    label = providers.LABELS[report.get("provider", "cursor")]
    body = [f"{label} review of {head}", report["state"], *auto_delta.summary(report.get("delta"))]
    degraded = report.get("degraded") or []
    failed_coverage = set(report.get("failed_coverage", ()))
    coverage_label = "unreviewed files" if failed_coverage else "files skipped by the token limit"
    extra_coverage = max(0, len(degraded) - MAX_DEGRADED_ROWS)
    if any(path not in failed_coverage for path in degraded):
        body.append(f"Degraded review: the full prompt is an estimated {report['full_input_tokens']} tokens, "
                    f"over the limit of {report.get('prompt_limit', report['max_input_tokens'])}. "
                    f"{label} did not review these files:")
    elif degraded:
        body.append(f"{label} could not cover these files because a review pass failed.")
    coverage = [f"- Not reviewed ({'pass failed' if path in failed_coverage else 'token limit'}): {fence(path)}"
                for path in degraded[:MAX_DEGRADED_ROWS]]

    intro, body = body, []
    tier = report.get("tier", "regular")
    explain_dropped = report.get("explain_dropped")
    if any(row["state"] == "monthly-budget-skipped" for row in report.get("passes", ())):
        body.append("Monthly input-token allowance skipped one or more provider calls.")
    if explain_dropped:
        request = report.get("diagnostic_request")
        intro.append(f"Rejection details for request {request}." if request is not None else "Rejection details.")
    if tier == "f1":
        body.append("Assay F1: General and Contracts, with no input-token budget. "
                    "Static scanners and CI reports are not part of Assay F1.")
        for row in report.get("passes", ()):
            missing = f" Unopened diffs: {row['unopened']}." if row.get("unopened") else ""
            body.append(f"{row['name'].capitalize()} pass: {row['state']}.{missing}")
    elif tier != "regular" and report.get("delivered") is None:
        # Nothing reached the model: the state line below says why, and no tier or context was delivered.
        body.append(f"Tier {tier}: budget {report['max_input_tokens']} tokens ({TIERS[tier]}× the configured "
                    f"{report['base_input_tokens']}).")
    elif tier != "regular":
        body.append(f"Tier {tier}: budget {report['max_input_tokens']} tokens ({TIERS[tier]}× the configured "
                    f"{report['base_input_tokens']}), estimated use {report['estimated_input_tokens']}.")
        if report["delivered"] is not None and report["delivered"] != tier:
            body.append(f"Degraded review: {tier} was requested and {report['delivered']} was delivered.")
        blocks = {row["name"]: row["state"] for row in report["context"]}
        used = [name + (" (truncated)" if state == "truncated" else "") for name, state in blocks.items() if state in USED]
        body.append("Context beyond the patch: " + (", ".join(used) or "none") + ".")
        missing = [f"{name} ({state})" for name, state in blocks.items() if state not in USED and state != "empty"]
        if missing:
            body.append("Not included: " + ", ".join(missing) + ".")
        for row in report["passes"]:
            if row["state"] == "failed":
                body.append(f"The {row['name']} pass did not complete.")
        check = report["verification"]
        if check["state"] == "unavailable":
            body.append("The findings could not be verified by a second pass.")
        elif check["state"] == "filtered":
            body.append(f"A verification pass kept {check['after']} of {check['before']} findings.")
            if unchecked := check.get("unchecked"):
                body.append(f"{unchecked} more finding{'s were' if unchecked > 1 else ' was'} not verified: "
                            "verification checks only the findings each review pass was asked for.")
            if any(finding.get("verification_status") == "unverified" for finding in report["findings"]):
                body.append("Some retained findings are unverified.")
        if omitted_findings := report.get("omitted_findings"):
            noun = "finding" if omitted_findings == 1 else "findings"
            # A prepared report from an older worker recorded the omitted count and the capped list.
            finding_cap = report.get("max_findings", len(report["findings"]))
            body.append(f"{omitted_findings} {noun} omitted by the {finding_cap}-finding tier limit.")
    # Paths come from the PR and titles/messages from the model: quote them as code
    # so the reviewer identity never posts a Markdown link or @mention for an attacker.
    header, body = body, []
    top = header  # The header without the lines on findings past the cap, which format_comment adds.
    withheld = withheld_identifiers(project.visibility) if project else ()
    if screen_past_cap(project, int(number), head, report, withheld) and before_post is not None:
        before_post()  # Screening took time since the last eligibility check: an automatic review checks again.
    if severity_summary := severity.summary(report, withheld=withheld):
        header.append(severity_summary)
    header.extend(policy_rows(report, withheld=withheld))
    # Findings past the cap follow the others, under "More findings" and in follow-up comments.
    # Named apart from the other locals: format_comment reads them only when it runs.
    capped = [issue for issue in report["findings"] if not issue.get("beyond_cap")]
    past_cap = [issue for issue in report["findings"] if issue.get("beyond_cap")]
    # None for a row holding text the forge helper refuses: it would make it refuse the whole comment.
    all_more_rows = [more_row(issue, withheld) for issue in past_cap]
    items = [(finding_id(issue), row) for issue, row in zip(past_cap, all_more_rows) if row is not None]
    more_rows = [row for _, row in items]
    held = {}  # How many of them the posted rendering's section holds.
    cap = report.get("max_findings", len(capped))
    findings = [finding_line(issue, withheld=withheld) for issue in capped]
    # In the header, which every shortened form of the comment keeps, even one with no room for the section.
    # The retry keys hold a digest of every finding past the cap instead: what the forge refused can differ.
    past_header = [more_findings.pointer(len(more_rows), cap)] if more_rows else []
    if refused_more := len(all_more_rows) - len(more_rows):
        past_header.append(f"{refused_more} more finding{'s' if refused_more > 1 else ''} past the cap left out: "
                           "they could not be cleared for publication.")
    # Only the findings within the cap: the section is the one place a finding past the cap appears in the
    # summary, and only with the rows the forge helper accepted (see screen_past_cap).
    checked = [(issue, verification_line(issue, position)) for position, issue in enumerate(capped, 1)
               if "verification_summary" in issue]
    verification = [line for _, line in checked]
    # Keep the counts even when the comment needs to shorten its evidence.
    dropped_counts = Counter(item["reason"] for item in report.get("dropped", []))
    for reason, count in sorted(dropped_counts.items()):
        header.append(f"Dropped {count} model finding{'s' if count > 1 else ''}: {reason}.")
    if explain_dropped:
        if rows := rejection_rows(report.get("dropped", [])):
            first, *more = rows
            header.append(first)  # Keep one actionable detail even when other evidence has to be shortened.
            body.extend(more)
        elif any(row["state"] == "called" for row in report.get("passes", ())):
            body.append("No findings failed the citation or quote checks in this rerun.")
    unchecked = sum(entry.get("evidence") == "unverified" for entry in report["findings"])
    if unchecked:
        header.append(f"Could not verify quoted code for {unchecked} model finding{'s' if unchecked > 1 else ''}.")
    if report["state"] == "over-budget":
        body.append(f"Skipped {label}. Estimated prompt {report['estimated_input_tokens']} tokens "
                    f"exceeds the limit of {report.get('prompt_limit', report['max_input_tokens'])}.")
    elif report["state"] == "model-unavailable":
        body.append(f"{label} could not complete the review." + failures.cause(report))
    elif report["state"] == "findings-dropped":
        body.append("No model finding passed the checks.")
        if not explain_dropped and tier in DROPPED_COMMANDS and report.get("comment_request"):
            header.append(f"Post `{DROPPED_COMMANDS[tier]}` to rerun this tier and see the rejection details.")
    elif not report["findings"]:
        body.append("No model findings remained after verification."
                    if report.get("verification", {}).get("state") == "filtered"
                    else "No model findings in the reviewed scope.")
    summarize_matches = report["state"] == "reviewed"
    summarized = 0
    for check in report["checks"]:
        if check["state"] != "complete":
            body.append(f"- {check['tool']}: could not check {fence(check.get('path') or check.get('reason', ''))}")
        for item in check["findings"]:
            if summarize_matches and item.get("baseline_match") and item.get("shown_to_model"):
                summarized += 1
                continue
            detail = " ".join(part for part in (fence(item["rule"]), fence(item.get("message", ""))) if part)
            body.append(f"- {fence(item['path'])}:{item['line']} — {detail}")
    if summarized:
        body.append(f"Scanner diagnostics also reported on the base: {summarized}.")
    # Advisories are not about the change: they take only the bytes the decisive comment leaves.
    pre_existing = scanner_advisories = []
    if advisory := report.get("pre_existing_advisories"):
        pre_existing.append(f"Pre-existing scanner advisories: {len(advisory['items'])} (limit {advisory['cap']}).")
        for item in advisory["items"]:
            pre_existing.append(f"- {fence(item['path'], 120)}: {fence(item['rule'], 32)} at "
                                f"base line {item['base']['line']} and head line {item['head']['line']}.")
        for reason, count in sorted(advisory["omitted"].items()):
            pre_existing.append(f"- Omitted due to {reason}: {count}.")
    pre_existing = model_advisories = []
    if lane := report.get("pre_existing_model_advisories"):
        if lane["state"] == "omitted":
            pre_existing.append(f"Pre-existing model advisories omitted: {lane['reason']}.")
        elif lane["state"] != "complete":
            pre_existing.append("Pre-existing model advisories were not evaluated.")
        else:
            pre_existing.append(f"Pre-existing model advisories: {len(lane['items'])} (limit {lane['cap']}). "
                        "The model judged these to predate the change. Their cited lines are unchanged, "
                        "which does not rule out that the change made them reachable.")
            for item in lane["items"]:
                pre_existing.append(f"- {fence(item['path'], 120)}: {severity.label(item, withheld=withheld)}"
                                    f"{fence(item['title'], 60)} at base line {item['base']['line']} and head line "
                                    f"{item['head']['line']}. {fence(item['message'], 300)}")
            for reason, count in sorted(lane["omitted"].items()):
                pre_existing.append(f"- Omitted due to {reason}: {count}.")
    if report.get("static_checks"):
        body.extend(["", *scanners.summary(report["static_checks"]), ""])
    if "qualgen" in report:
        body.extend(["", *history.summary(report["qualgen"]), ""])
    if "history_signals" in report:
        body.extend(["", *history_signals.summary(report["history_signals"]), ""])
    if "drift" in report:
        body.extend(["", *drift.summary(report["drift"]), ""])
    if "sibling_contracts" in report:
        if rows := contracts.summary(report["sibling_contracts"]):
            body.extend(["", *rows, ""])
    body.extend(guidance_rows(report.get("review_rules")))
    if "setting_references" in report:
        body.extend(setting_references.summary(report["setting_references"]))
    if rows := claims.summary(report.get("change_claims")):
        body.extend(["", *rows, ""])
    if not_reviewable := report.get("not_reviewable"):
        listed = ", ".join(fence(path, 200) for path in not_reviewable[:20])
        extra_files = len(not_reviewable) - 20
        more = f" and {extra_files} more" if extra_files > 0 else ""
        body.append(f"- Not reviewed, no text to review: {listed}{more}.")
    outside = [f"- Outside review coverage: {fence(path)}" for path in report["omitted"]]
    extra_label = "Not reviewed" if failed_coverage else "Not reviewed (token limit)"
    extra = [f"- {extra_label}: {extra_coverage} more files"] if extra_coverage else []
    def format_comment(lines, attribution):
        if attribution:
            held["shown"] = 0  # Set again by the section this rendering fits, if it fits one.
        footer = receipt.footer(lines, report.get("receipt") if attribution else None)
        header = top + (past_header if attribution else
                        [line for line in [past_cap_digest(report).rstrip("\n")] if line])
        # Each entry is one line of the comment (comment_text), so the rows within the cap start right after
        # the lines before them, in every form below, and nothing later is inserted ahead of them.
        lead = comment_text(intro + coverage + extra + header)
        text = lead + comment_text(findings + body + outside + footer)
        first = lead.count("\n")
        # The forge helper refuses a body over 16 KiB: shorten rather than lose the whole comment.
        if tier == "regular" and findings and size_of(text) > FORGE_COMMENT_BYTES:
            before = comment_text(intro + coverage + extra + header + ["Some findings were shortened to fit the forge comment."])
            after = comment_text(body + outside + footer)
            rows = bounded_findings(capped, FORGE_COMMENT_BYTES - size_of(before + after), withheld)
            if rows is not None:
                text, first = before + "".join(rows) + after, before.count("\n")
        if size_of(text) > FORGE_COMMENT_BYTES:
            text = fit_tier_comment(intro + header, capped, coverage, extra_coverage, outside, body, footer,
                                    coverage_label=coverage_label, withheld=withheld)
            first = comment_text(intro + header + [TIER_SHORTENED]).count("\n")
        if attribution:  # The published rendering: where its rows are, for a summary the helper refuses.
            layout.clear()
            layout["rows"] = [(issue, first + index) for index, issue in enumerate(capped)]
        # Verification details use spare bytes after the original comment has been fitted.
        spare = FORGE_COMMENT_BYTES - size_of(text)
        label = "verification rows"
        ending = comment_text(footer)
        if verification and spare >= size_of(omission_notice(len(verification), label)):
            start = text.removesuffix(ending).count("\n")
            shown = fit_comment_rows(verification, spare, label)
            text = text.removesuffix(ending) + shown + ending
            if attribution:  # Whole rows in order, then perhaps a count: each is told apart within its block.
                block = shown.split("\n")
                layout["details"] = [(issue, start + block.index(comment_text([line]).rstrip("\n")))
                                     for issue, line in checked if comment_text([line]).rstrip("\n") in block]
        # Pre-existing advisories come next, from what is left: they never shorten a finding or verification row.
        # Each section keeps its order, so an item never shows without the heading that qualifies it.
        # The count is of lines (heading, items and omission reasons), not of advisories.
        for rows, label in ((scanner_advisories, "lines of the pre-existing scanner advisory section"),
                            (model_advisories, "lines of the pre-existing model advisory section")):
            section = fit_section(rows, FORGE_COMMENT_BYTES - size_of(text), label)
            text = text.removesuffix(ending) + section + ending
        # The advisory section takes only what the decisive comment leaves.
        advisory = proposed_section(report.get("proposed_guidance"), FORGE_COMMENT_BYTES - size_of(text), withheld,
                                    receipt.advisory_line(report.get("receipt") or {}))
        text = text.removesuffix(ending) + advisory + ending
        # The suggested reading order is last and takes what the sections above leave. The findings past the
        # cap come before it and take what it leaves: every section above has no other place to go, and what
        # does not fit here follows in the follow-up comments.
        reading = walkthrough_section(report, FORGE_COMMENT_BYTES - size_of(text))
        section = more_findings.fitted_section(more_rows if attribution else [], cap,
                                               FORGE_COMMENT_BYTES - size_of(text) - size_of(reading),
                                               held=held if attribution else None)
        return text.removesuffix(ending) + more_findings.text(section) + reading + ending

    def render_summary():
        # Ledger counts stay out of the comment: the ledger records this review only after the post.
        text, options = render_publication(format_comment, report, FORGE_COMMENT_BYTES)
        if size_of(text) > FORGE_COMMENT_BYTES:
            raise ReviewError("Review exceeded the forge comment limit")
        if recovery is not None:
            options["recovery"] = recovery
        # Kept whenever there are findings past the cap, accepted or not, so the record is always this summary's.
        mine = [key for key, _ in items[:held.get("shown", 0)]]
        if past_cap:
            options["keep"] = json.dumps(mine)
        attempted.update(text=text, options=options, mine=mine)

    attempted, layout = {}, {}

    def post_without(err, left_out, *, screened):
        """Post the refused summary without the rows of `left_out`, every other line exactly as it was rendered
        and screened: laid out again, the room they leave could show text the helper was never asked about.
        It keeps the refused summary's retry keys, so a later run that clears those findings finds it posted;
        which findings it left out is recorded apart (left_out_record)."""
        text = without_rows(attempted["text"], layout, left_out)
        if size_of(text) > FORGE_COMMENT_BYTES:
            raise err or ReviewError("Review exceeded the forge comment limit")
        options, mine = dict(attempted["options"]), attempted["mine"]
        options.setdefault("dedupe_body", attempted["text"])
        for issue in left_out:
            issue["refused"] = True  # Left out of the line comments and check-run annotations as well.
        if screened and recovery is not None and recovery[0] is not None and recovery[0].is_symlink() \
                and not recovery[0].exists():
            # The refused attempt linked the replacement receipt to its own body's marker, which was never written.
            # A link to a marker that exists records a summary that was posted: it is kept.
            recovery[0].unlink(missing_ok=True)
        # Recorded before the post, as an entry of this body: a replay can take the summary as posted from its
        # receipt alone, as soon as the forge has it. An entry is pending until its post fails (mark_failed); once
        # another body of the summary is posted, it is confirmed (confirm_posted), and only failed entries listed
        # before that post stop counting. A replay of known omissions writes an entry only where a record does
        # not already leave those findings out through entries of this very body (lasting_ids): those complete it.
        written = []
        if project is not None and state is not None:
            summary, body = summary_paths()[1][0], body_digest(text)
            try:
                for path in record_paths():
                    if screened or path is not None and set(map(finding_id, left_out)) - set(
                            lasting_ids(path, summary, body)):
                        written.append((path, add_left_out(path, left_out, summary, body)))
            except OSError as error:
                for issue in left_out:
                    issue.pop("refused", None)
                for path, name in written:  # Nothing is posted: an entry already written is of a body never posted.
                    mark_failed(path, name)
                raise ReviewError("The findings left out of the summary could not be recorded "
                                  f"({type(error).__name__})") from error
        created = []
        try:
            before = superseded_now(text)
            recorded = post_comment(project, int(number), head, text, state, created=created, **options)
        except BaseException as error:
            for issue in left_out:  # Nothing was published: the report keeps no mark of a summary that never was.
                issue.pop("refused", None)
            if isinstance(error, ForgeCommentError):  # The post failed. Even if a timed-out one was taken, the
                # body that supersedes it passed the helper's scan with these findings in it.
                for path, name in written:
                    mark_failed(path, name)
            raise
        confirm(text, created, before)
        return recorded, text, options, mine

    def record_paths():
        """This summary's own left-out record and the one by its findings."""
        return summary_paths()[0], left_out_record(project, int(number), head, state, capped)

    def superseded_now(text):
        """For each left-out record, the entries of this summary's other bodies, listed before posting `text`."""
        if project is None or state is None:
            return ()
        return tuple(other_bodies(path, summary_paths()[1][0], body_digest(text)) for path in record_paths())

    def confirm(text, created, before):
        """Record that the forge has taken `text` as this summary, in each left-out record that exists, when the
        post created the comment. A body the forge only checked against one posted earlier is not the one it
        shows: confirming it would stop counting the entry of the body that was posted."""
        if created == [True] and project is not None and state is not None:
            for path, superseded in zip(record_paths(), before):
                confirm_posted(path, summary_paths()[1][0], body_digest(text), superseded)

    def summary_paths():
        """This summary's own left-out record, beside its receipt, and its receipt's markers (fitted, legacy)."""
        options = attempted["options"]
        keys = source_publication_keys(project, int(number), head, attempted["text"],
                                       options.get("dedupe_body"), options.get("legacy_dedupe_body"))
        directory = state / "publications"
        return directory / (keys[0] + LEFT_OUT), keys, directory

    def posted_before():
        """Whether this very summary was posted earlier, as post_comment tells it: only then are the findings its
        own record names left out without asking. Another summary with the same findings asks about each row."""
        if project is None or state is None:
            return False
        _, keys, directory = summary_paths()
        if source_posted_marker(directory / (keys[0] + ".posted"), keys[0], keys[0])[0]:
            return True
        return (len(keys) == 2 and keys[0] != keys[1]
                and source_posted_marker(directory / (keys[1] + ".posted"), keys[0], keys[1])[0])

    render_summary()
    try:
        if known := (recorded_left_out(summary_paths()[0], capped) if posted_before() else None):
            # Posted already, without these: the same summary is checked again, with no new asks.
            recorded, text, options, mine = post_without(None, known, screened=False)
        else:
            text, options, mine = attempted["text"], attempted["options"], attempted["mine"]
            created, before = [], superseded_now(text)
            recorded = post_comment(project, int(number), head, text, state, created=created, **options)
            confirm(text, created, before)  # An entry of a body without some findings that never posted counts no more.
    except ForgeCommentError as err:
        # Refused, even without the findings an earlier run left out (the helper's rules can change): every row
        # is asked about again, as with no record. The summary posted earlier is kept by its keys either way.
        # Redaction mirrors only part of the helper's rules. When it refuses the summary for its content anyway,
        # the findings within the cap it refuses are left out and counted, and the rest is posted.
        lines = attempted.get("text", "").split("\n")
        # Each row is asked about with its verification line, which the retry leaves out with it.
        details = {id(issue): lines[index] for issue, index in layout.get("details", ())}
        rows = [(issue, "\n".join([lines[index], *([details[id(issue)]] if id(issue) in details else [])]))
                for issue, index in layout.get("rows", ())]
        left_out = refused_within_cap(err, project, int(number), head, rows)
        if known:  # Those recorded stay out: the summary posted earlier left them out.
            if all(any(issue is out for out in known) for issue in left_out):
                raise  # Nothing new explains the refusal: leaving out the same findings again cannot clear it.
            left_out = [issue for issue in capped if any(issue is out for out in [*known, *left_out])]
        if not left_out:
            raise
        if before_post is not None:
            before_post()  # Screening took time since the last eligibility check: an automatic review checks again.
        recorded, text, options, mine = post_without(err, left_out, screened=True)
    record = follow_up_record(project, int(number), head, state, text, options) if past_cap else None
    # A released-build body is matched against every finding past the cap, whatever this run's screening.
    every = [(finding_id(issue), row) for issue in past_cap
             if (row := more_row(dict(issue, refused=False), withheld)) is not None]
    post_follow_ups(project, int(number), head, state, f"{label} review of {head}",
                    published_ids(recorded, mine, every, record), items, cap,
                    record=record, report=report, before_post=before_post)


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


# A finding past the cap reaches a forge only once the forge helper has accepted its row. The screening asks the
# helper about rows together and splits a refused group in halves, each ask at most this long and all of them
# within this many seconds.
SCREEN_SECONDS = 15
SCREEN_BUDGET_SECONDS = 60


def screen_past_cap(project, number, head, report, withheld=()):
    """Ask the forge helper about each finding past the cap, once, before any of them is published.

    A refused finding is marked `refused` and left out of the summary, its follow-ups and the check-run
    annotations, and counted as base counted the findings it dropped at the cap. A finding the helper could not
    be asked about (no answer in time, or past the bound on asks) is left out the same way: no finding past the
    cap can sink a whole publication."""
    if project is None or report.get("past_cap_screened"):
        return 0
    report["past_cap_screened"] = True
    security_review = "security" in report
    pending = []
    for issue in report["findings"]:
        if issue.get("beyond_cap") and not issue.get("refused"):
            row = security.finding_row(issue) if security_review else more_row(issue, withheld)
            if row is None:
                issue["refused"] = True  # The local check refused it: left out everywhere as well.
            else:
                pending.append((issue, row))

    def refuse(group, why):
        for issue, _ in group:
            issue["refused"] = True
        print(f"cursor-review: {len(group)} finding{'s' if len(group) > 1 else ''} past the cap left out: {why}",
              file=sys.stderr)

    return screen_rows(project, number, head, pending, refuse)


REFUSED_BY_HELPER = "the forge helper refused it"


def screen_rows(project, number, head, pending, refuse, refusal=None):
    """Ask the forge helper about the (finding, row) pairs of `pending`, and call `refuse(group, why)` with those
    it refuses or could not be asked about. Returns how many asks were made. Any error from an ask counts as a
    refusal, unless `refusal(error)` is given and says it is not one: the rows are then not asked about."""
    state = {"asks": 0, "stopped": False, "until": time.monotonic() + SCREEN_BUDGET_SECONDS}

    def screen(group):
        left = state["until"] - time.monotonic()
        if state["stopped"] or left < 1:
            refuse(group, "the forge helper could not be asked")
            return
        state["asks"] += 1
        try:
            check_publication(project, number, head, "".join(row + "\n" for _, row in group),
                              timeout=min(SCREEN_SECONDS, left))
            return
        except (subprocess.TimeoutExpired, OSError):
            state["stopped"] = True  # No answer: asking again would only spend the review's time.
            refuse(group, "the forge helper did not answer")
            return
        except Exception as error:  # noqa: BLE001  A refusal, or an error the helper reported: the rows must not go out.
            if refusal is not None and not refusal(error):
                state["stopped"] = True
                refuse(group, "the forge helper could not be asked")
                return
        if len(group) == 1:
            refuse(group, REFUSED_BY_HELPER)
            return
        half = len(group) // 2
        screen(group[:half])
        screen(group[half:])

    # Asked in groups that fit one comment, so the helper's size limit never reads as a refusal of the rows.
    group, size = [], 0
    for item in pending:
        row_size = size_of(item[1]) + 1
        if group and size + row_size > more_findings.COMMENT_BYTES - more_findings.FOLLOW_UP_RESERVE:
            screen(group)
            group, size = [], 0
        group.append(item)
        size += row_size
    if group:
        screen(group)
    return state["asks"]


LEFT_OUT_ROW = "- Finding left out: it could not be cleared for publication."


def without_rows(text, layout, left_out):
    """`text` with the row of each finding in `left_out` replaced by a fixed line, which keeps the positions the
    verification lines name, those findings' verification lines dropped, and one line counting them before the
    first row. `layout` holds where the rendering of `text` put each row and verification line: nothing is
    found by searching the text."""
    lines = text.split("\n")
    out = [index for issue, index in layout["rows"] if any(issue is gone for gone in left_out)]
    details = {index for issue, index in layout.get("details", ()) if any(issue is gone for gone in left_out)}
    for index in out:
        lines[index] = LEFT_OUT_ROW
    lines = [line for index, line in enumerate(lines) if index not in details]
    count = len(left_out)
    lines.insert(layout["rows"][0][1], f"{count} finding{'s' if count > 1 else ''} left out: "
                                       f"{'they' if count > 1 else 'it'} could not be cleared for publication.")
    return "\n".join(lines)


def refused_within_cap(err, project, number, head, rows):
    """The findings within the cap whose rows the forge helper refuses, after it refused a summary for its
    personal-data scan, asked about each finding's row as that summary held it. Empty when the refusal was another,
    when no finding explains it, or when any row could not be asked about: a finding the helper never refused is
    not left out, and the summary then cannot be posted."""
    if (project is None or not rows or not isinstance(err, ForgeCommentError)
            or not failures.PERSONAL_DATA_REFUSAL.search(str(err))):
        return []
    refused, unasked = [], []

    def refuse(group, why):
        (refused if why == REFUSED_BY_HELPER else unasked).extend(issue for issue, _ in group)

    # Only a personal-data refusal names a row: any other error of an ask, another content rule included, leaves
    # its rows not asked about, and the publication fails as before.
    screen_rows(project, number, head, rows, refuse,
                refusal=lambda error: bool(failures.PERSONAL_DATA_REFUSAL.search(str(error))))
    if unasked:
        print(f"cursor-review: the summary was refused and {len(unasked)} of its findings could not be screened",
              file=sys.stderr)
        return []
    if refused:
        print(f"cursor-review: {len(refused)} finding{'s' if len(refused) > 1 else ''} left out of the summary: "
              f"{REFUSED_BY_HELPER}", file=sys.stderr)
    return refused


def finding_id(issue):
    """A finding's stable identity across runs, as the publication records hold it: every field either review
    keeps two findings apart by (a security finding also by its side and rule)."""
    return hashlib.sha256(json.dumps([issue.get(key) for key in ("path", "side", "line", "end_line", "rule",
                                                                 "title", "message")])
                          .encode("utf-8")).hexdigest()[:32]


def past_cap_digest(report):
    """The line that stands for the findings past the cap in a summary's retry keys: every one of them, whatever
    the forge accepted, so a summary is recognised as posted however the screening went, and one with other
    findings past the cap is not."""
    # The fields the released build digested, so its summaries keep their keys. Findings apart only by side or
    # rule share a digest line here; the publication records still tell them apart.
    rows = [json.dumps([issue.get(key) for key in ("path", "line", "end_line", "title", "message")])
            for issue in report["findings"] if issue.get("beyond_cap")]
    if not rows:
        return ""
    return f"{more_findings.TITLE}: {hashlib.sha256(chr(10).join(rows).encode('utf-8')).hexdigest()}\n"


def published_ids(recorded, mine, items=(), record=None):
    """The findings past the cap the posted summary holds, from post_comment's record. A summary posted with no
    record holds none as far as this run knows; a stand-in that returns no record posted this run's.

    A summary the released build posted has its whole body kept instead of a record. It is read once, here: the
    rows its "More findings" section holds, between the section's own delimiter lines, give the identities,
    which are recorded beside its receipt, and the body is removed."""
    if not isinstance(recorded, str):
        return set(mine)
    try:
        value = json.loads(recorded) if recorded else []
    except ValueError:
        return set()
    if isinstance(value, dict) and isinstance(value.get("legacy_body"), str):
        shown = legacy_section_ids(value["legacy_body"], items)
        if record is not None:
            try:
                private_file(record.with_suffix(".shown"), json.dumps(sorted(shown)))
                record.with_suffix(".body").unlink(missing_ok=True)
            except OSError as err:  # Without the record, the next run reads the body again.
                print(f"cursor-review: could not record the earlier summary's findings: {type(err).__name__}",
                      file=sys.stderr)
        return shown
    return {key for key in value if isinstance(key, str)} if isinstance(value, list) else set()


def legacy_section_ids(body, items):
    """The identities of `items` whose rows a summary body's "More findings" section holds, matched as whole
    lines between the section's opening line and its closing `</details>` line."""
    lines, inside, held = body.split("\n"), False, Counter()
    for line in lines:
        if not inside:
            inside = line.startswith(f"<details><summary>{more_findings.TITLE}: ")
        elif line == "</details>":
            break
        else:
            held[line] += 1
    shown = set()
    for key, row in items:  # One line per finding: two whose rows read alike need two lines.
        if held[row] > 0:
            held[row] -= 1
            shown.add(key)
    return shown


def left_out_record(project, number, head, state, capped):
    """Where the findings within the cap that any summary of these findings left out are recorded together: by
    the change, its head and those findings, so a replay that skips the posted summary reads it without
    rendering it (mark_left_out). Each summary also keeps its own record, beside its receipt."""
    if project is None or state is None or not capped:
        return None
    key = hashlib.sha256(json.dumps([project.key, number, head, sorted(finding_id(issue) for issue in capped)])
                         .encode()).hexdigest()
    return state / "publications" / (key + LEFT_OUT)


# A left-out record is a directory of entries, one for each set of findings a write left out, named by that set:
# a write only adds its own entry and never reads, so writers running at once never lose one another's.
LEFT_OUT = ".left-out.d"


def body_digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def record_files(path, suffix):
    """The names and JSON objects or lists of the files of the record at `path` with `suffix`, skipping any
    unreadable."""
    try:
        files = [entry for entry in path.iterdir() if entry.suffix == suffix]
    except OSError:
        return []
    items = []
    for entry in files:
        try:
            items.append((entry.name, json.loads(entry.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    return items


def record_items(path, suffix):
    """The JSON objects or lists the files of the record at `path` with `suffix` hold, skipping any unreadable."""
    return [item for _, item in record_files(path, suffix)]


def recorded_ids(path, only=None):
    """Every finding identity the record at `path` holds, or None; with `only`, a (summary, body), just those of
    the entries of that very body and of an earlier build.
    Each entry names the summary (its fitted retry key) and the body it was written for, before that body was
    posted. A confirmation that a body was posted names the entries of other bodies of its summary whose post
    had failed before it: those bodies never reached the forge and left nothing out, so those entries stop
    counting unless their own body is confirmed as well. Every other entry counts: with no body confirmed, as
    after a stop between the post and its confirmation, a pending entry, and any entry written after the
    confirmation. The entries of an earlier build (a plain list) and its single file, at the same name without
    the directory suffix, count always."""
    if path is None:
        return None
    entries = record_files(path, ".json")
    try:
        entries.append((None, json.loads(path.with_name(path.name.removesuffix(".d")).read_text(encoding="utf-8"))))
    except (OSError, ValueError):
        pass
    confirmations = [item for item in record_items(path, ".posted") if isinstance(item, dict)]
    confirmed = {(item.get("summary"), item.get("body")) for item in confirmations}
    superseded = {name for item in confirmations if isinstance(item.get("superseded"), list)
                  for name in item["superseded"] if isinstance(name, str)}
    ids = set()
    for name, entry in entries:
        if isinstance(entry, list):
            entry = {"ids": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("ids"), list):
            continue
        key = (entry.get("summary"), entry.get("body"))
        if only is not None and key[0] is not None and (
                key != tuple(only) or name is None or (path / (name.removesuffix(".json") + ".failed")).is_file()):
            continue
        if name in superseded and key not in confirmed:
            continue
        ids.update(value for value in entry["ids"] if isinstance(value, str))
    return sorted(ids) or None


def lasting_ids(path, summary, body):
    """The finding identities in the record at `path` that no confirmation can take back from the body `body` of
    the summary `summary`: those of its own entries not marked failed, and of an earlier build's. A confirmation
    supersedes failed entries of another body of its summary, so a failed entry, even of this body (another
    run's confirmation can name it), an entry of another body (pending or failed) or of another summary can
    still stop counting; such entries never complete a replay of known omissions."""
    return recorded_ids(path, only=(summary, body)) or []


def sync_directory(path):
    """Make the entries of the directory `path` survive a crash."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def add_left_out(path, left_out, summary, body):
    """Add a durable entry for the findings in `left_out` of the body `body` of the summary `summary` to the
    record at `path`, and never read first. Each call adds an entry of its own, under a name no other attempt
    has: a confirmation that superseded an earlier attempt at the same body never names a renewed refusal.
    Raises OSError."""
    item = {"ids": sorted({finding_id(issue) for issue in left_out}), "summary": summary, "body": body}
    path.mkdir(mode=0o700, exist_ok=True)
    # The record itself survives a crash too, even when an earlier attempt or another writer made it and could
    # not sync it, or has not yet. Synced first, so a sync that fails leaves no entry behind for a body never posted.
    sync_directory(path.parent)
    name = os.urandom(16).hex()
    durable_private_file(path / (name + ".json"), json.dumps(item, sort_keys=True))
    return name


def mark_failed(path, name):
    """Record in the record at `path` that the post of the body the entry `name` was written for has failed.
    Only such an entry can be superseded by a confirmation; one that cannot be marked stays pending and counts."""
    try:
        private_file(path / (name + ".failed"), "")
    except OSError as error:
        print(f"cursor-review: could not record the failed post ({type(error).__name__})", file=sys.stderr)


def other_bodies(path, summary, body):
    """The names of the entries in the record at `path` of the summary `summary` for a body other than `body`
    whose post has failed. An entry whose post is pending, or ended without a mark, is never among them."""
    if path is None:
        return []
    return sorted(name for name, entry in record_files(path, ".json") if isinstance(entry, dict)
                  and entry.get("summary") == summary and entry.get("body") != body
                  and (path / (name.removesuffix(".json") + ".failed")).is_file())


def confirm_posted(path, summary, body, superseded=None):
    """Record in the record at `path`, when there is one, that the forge has taken the body `body` of the summary
    `summary`, naming the entries of its other bodies in `superseded`: those listed before the post, so an entry
    another run writes during it keeps counting (all there now when not given). A confirmation that cannot be
    written only leaves those entries counting."""
    if path is None or not path.is_dir():
        return
    if superseded is None:
        superseded = other_bodies(path, summary, body)
    item = {"summary": summary, "body": body, "superseded": sorted(superseded)}
    name = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()[:32] + ".posted"
    try:
        private_file(path / name, json.dumps(item, sort_keys=True))
    except OSError as error:
        print(f"cursor-review: could not confirm the posted summary ({type(error).__name__})", file=sys.stderr)


def recorded_left_out(path, capped):
    """The findings of `capped` the record at `path` names. A summary's own record can also name a finding that
    rendered the same row in an earlier run; it stands for nothing here."""
    ids = set(recorded_ids(path) or ())
    return [issue for issue in capped if finding_id(issue) in ids] or None


def mark_left_out(address, head, report, *, project=None, state=None):
    """Mark the findings the posted summary left out, for a replay that does not post it again: they stay out of
    its line comments and check-run annotations."""
    capped = [issue for issue in report.get("findings", ()) if not issue.get("beyond_cap")]
    state = state if state is not None else state_dir()  # As publish reads it.
    for issue in recorded_left_out(left_out_record(project, int(address.rsplit("#", 1)[1]), head, state, capped),
                                   capped) or ():
        issue["refused"] = True


def follow_up_record(project, number, head, state, summary, options):
    """Where the findings past the cap that follow-up comments carried are recorded, beside the summary's receipt."""
    if project is None or state is None:
        return None
    key = source_publication_keys(project, number, head, summary, options.get("dedupe_body"),
                                  options.get("legacy_dedupe_body"))[0]
    return state / "publications" / (key + ".followed")


def followed(record):
    """(identities the follow-ups carried or held back, follow-ups posted) from the record beside the summary.
    The follow-ups posted are counted as the distinct content keys recorded, so two runs that post the same
    follow-up count it once."""
    try:
        value = json.loads(record.read_text(encoding="utf-8")) if record is not None else {}
    except (OSError, ValueError):
        return set(), 0
    if not isinstance(value, dict):
        return set(), 0
    ids, keys = value.get("ids"), value.get("keys")
    return ({key for key in ids if isinstance(key, str)} if isinstance(ids, list) else set(),
            len({key for key in keys if isinstance(key, str)}) if isinstance(keys, list) else 0)


def remember_followed(record, ids, key):
    """Add the findings a follow-up carried (or the last one held back) and its content key to the record, under a
    lock, so no later run posts them again or goes past the summary's limit of follow-ups."""
    if record is None:
        return
    try:
        record.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (record.parent / (record.name + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                value = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                value = {}
            value = value if isinstance(value, dict) else {}
            done = {item for item in value.get("ids") or () if isinstance(item, str)}
            keys = {item for item in value.get("keys") or () if isinstance(item, str)}
            private_file(record, json.dumps({"ids": sorted(done | set(ids)), "keys": sorted(keys | {key})}))
    except OSError as err:  # A later run may then post them again: twice, never nowhere.
        print(f"cursor-review: could not record a posted follow-up: {type(err).__name__}", file=sys.stderr)


def follow_up_key(heading, carried, summary=None):
    """A follow-up's receipt key: the summary it follows and the findings it carries, not its number or its
    rendered text, so a retry that renumbers or rewords it recognises it as posted."""
    return json.dumps(["follow-up", heading, summary, sorted(key for key, _ in carried)])


def post_follow_ups(project, number, head, state, heading, shown_ids, items, cap, *, record=None, report=None,
                    before_post=None):
    """Post the findings past the cap that neither the published summary nor an earlier follow-up holds.

    `items` are (identity, row) pairs. What was published is known by identity, from the records kept beside
    the summary's receipt (the summary's under its publication lock, the follow-ups' after each post), never by
    reading a body: a retry whose screening or layout differs skips every finding already posted. The summary
    is already public, so a follow-up that fails stops the rest and is recorded in the report, never turning
    the summary's publication into a failure. An automatic review rechecks its eligibility before each one."""
    done, earlier = followed(record)
    done |= set(shown_ids)
    left = [(key, row) for key, row in items if key not in done]
    rows = [row for _, row in items]
    shown = len(items) - len(left)
    chunks = more_findings.follow_up_chunks(heading, [row for _, row in left], first=shown + 1, total=len(rows),
                                            cap=cap, limit=more_findings.MAX_FOLLOW_UPS - earlier)
    bodies = [body for body, _ in chunks]
    if left and not bodies:
        # Earlier runs used every follow-up this summary may have: no comment can count these, so the report does.
        print(f"cursor-review: {len(left)} findings past the cap not posted: the summary has its "
              f"{more_findings.MAX_FOLLOW_UPS} follow-ups", file=sys.stderr)
        if report is not None:
            report["follow_ups"] = {"state": "limit-reached", "posted": 0, "planned": 0, "not_posted": len(left)}
        return
    posted = 0
    try:
        for body in bodies:
            if size_of(body) > FORGE_COMMENT_BYTES:
                raise ReviewError("A follow-up comment exceeded the forge comment limit")
            if before_post is not None:
                before_post()
            start = sum(count for _, count in chunks[:posted])
            own = left[start:start + chunks[posted][1]]  # The findings this follow-up carries, in order.
            # The last one also settles the findings it counts as not posted, and is keyed on all it settles: one
            # that counted none is not taken for one that counts some.
            carried = left[start:] if posted == len(bodies) - 1 else own
            content = follow_up_key(heading, carried, record.name if record is not None else None)
            # The body as well, as the receipt's earlier key: a follow-up the released build posted under it is
            # recognised too.
            post_comment(project, number, head, body, state, dedupe_body=content, legacy_dedupe_body=body)
            posted += 1
            remember_followed(record, [key for key, _ in carried], content)
    except Exception as err:  # noqa: BLE001  The summary is public: nothing here may undo its publication.
        print(f"cursor-review: follow-up comment {posted + 1} of {len(bodies)} was not posted: "
              f"{type(err).__name__}", file=sys.stderr)
        if report is not None:
            report["follow_ups"] = {"state": "failed", "posted": posted, "planned": len(bodies),
                                    "error": str(err) or type(err).__name__}
        return
    if bodies and report is not None:
        report["follow_ups"] = {"state": "posted-or-already-present", "posted": posted, "planned": len(bodies)}


def more_row(issue, withheld):
    """One finding past the cap, whole when it fits a follow-up comment with room to spare, or None when it
    holds text the forge helper refuses: that would make it refuse the whole comment the row is in. Its path, title
    and message are redacted as within the cap, so only text redaction does not mirror can."""
    if issue.get("refused"):
        return None
    row = comment_text([finding_line(issue, withheld=withheld)])
    if size_of(row) > more_findings.ROW_BYTES:
        row = (shortened_finding(issue, more_findings.ROW_BYTES, withheld)
               or comment_text([finding_line(issue, compact=True, shorten_path=True, withheld=withheld)]))
    # The forge helper's outbound-text rules: the shapes and names it refuses, and the identifiers the
    # project's visibility withholds, given here as the summary is published with them.
    lowered = row.lower()
    if scanners.withheld(row) or any(name and name.lower() in lowered for name in withheld):
        return None
    return row.removesuffix("\n")


def findings_option(value):
    """A findings cap as the environment accepts it: int() syntax within the bound."""
    number = int(value)
    if not 1 <= number <= MAX_FINDINGS_LIMIT:
        raise ValueError(f"findings cap must be from 1 to {MAX_FINDINGS_LIMIT}")
    return number


class Stopped(SystemExit):
    pass


class WriterRecheckDeferred(ReviewError):
    """The first unpaid writer permission check was inconclusive and the request is back in the queue."""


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


def request_row(args):
    project, number, comment = args.request
    return project, int(number), int(comment)


def open_queue(args):
    # The poller's queue as it is. A wrong path is an error, not a new empty database.
    return closing(sqlite3.connect(args.queue.resolve().as_uri() + "?mode=rw", uri=True))


def claim_head(args, head, provider=None):
    # The row of the request under review takes the head before any other work. A repeat of the
    # request finds the head of its interrupted start there and is refused at another. Read and
    # written in one transaction on the row the poller reads, so the two cannot disagree.
    try:
        try:
            return claim_row(args, head, provider)
        except usage.TransactionEnded as err:
            # The usage write ended the transaction. The claim does not depend on it: claim again without it.
            print(f"cursor-review: review usage was not recorded: {err}", file=sys.stderr)
            return claim_row(args, head, None)
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def reserve_automatic_attempt(args, head):
    """Commit the automatic review's exact head just before its first model call or summary."""
    project, number, comment = request_row(args)
    attempt = project, number, head
    if comment != 0 or not getattr(args, "own_row", False):
        raise ReviewError("Automatic review was disabled or did not own its queued request")
    try:
        with open_queue(args) as db, db:
            db.execute("BEGIN IMMEDIATE")
            mode = auto_preferences.mode(db, args.forge_project, number)
            if mode == "manual":
                raise ReviewError("Automatic review was disabled before reservation")
            if getattr(args, "automatic_attempt_reserved", None) == attempt:
                return False
            inserted = db.execute("""INSERT OR IGNORE INTO automatic_review_attempts
                SELECT ?1, ?2, ?3 WHERE EXISTS (
                    SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=0
                    AND head=?3 AND status='started')
                AND (NOT ?4 OR NOT EXISTS (
                    SELECT 1 FROM automatic_review_attempts WHERE project=?1 AND number=?2))""",
                (*attempt, mode == "once-when-ready"))
            if not inserted.rowcount:
                raise ReviewError("Automatic review is no longer running or was already attempted")
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err
    args.automatic_attempt_reserved = attempt
    return True


def release_unspent_automatic_attempt(args):
    attempt = args.automatic_attempt_reserved
    try:
        with open_queue(args) as db, db:
            deleted = db.execute("""DELETE FROM automatic_review_attempts
                WHERE project=?1 AND number=?2 AND head=?3
                AND EXISTS (SELECT 1 FROM requests WHERE project=?1 AND number=?2 AND comment=0
                    AND head=?3 AND status='started')""", attempt)
        if deleted.rowcount:
            args.automatic_attempt_reserved = None
    except sqlite3.Error:
        # Keep the attempt if release cannot be confirmed. The original allowance
        # finding must still reach the report.
        pass


def claim_row(args, head, provider):
    with open_queue(args) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT head, prepared, fallback_head, fallback_status FROM requests
            WHERE project=? AND number=? AND comment=?
            AND status='started'""", request_row(args)).fetchone()
        if row is None:
            raise ReviewError("The queue has no running request for this review")
        if row[0] and row[0] != head:
            raise ReviewError(f"Change is at {head}, not at {row[0]}, the head of its interrupted start")
        if request_row(args)[2] == 0 and row[0] != head:
            raise ReviewError("Automatic review has no queued source head")
        args.confirmed_summary = (row[2], row[3]) if row[1] is not None else None
        db.execute("UPDATE requests SET head=? WHERE project=? AND number=? AND comment=?",
                   (head, *request_row(args)))
        if provider is not None and row[1] is None:
            # A fresh execution is admitted with the head it claims. A prepared replay keeps its own
            # and never consults the provider setting.
            try:
                name = provider()
            except ValueError:
                name = None  # The review reports the setting itself; the claim stands without usage.
            if name is not None and (attempt := usage.start(db, request_row(args), name)) is not None:
                args.usage_attempt = attempt
        return row[1]


def remember_published_summary(args, head, state):
    """Keep the latest confirmed summary for recovery if the replacement is interrupted."""
    try:
        with open_queue(args) as db, db:
            updated = db.execute("""UPDATE requests SET fallback_head=?, fallback_status=?
                WHERE project=? AND number=? AND comment=? AND status='started' AND head=?""",
                                 (head, state, *request_row(args), head))
            return updated.rowcount == 1
    except sqlite3.Error as err:
        print(f"cursor-review: could not record the published summary for replacement: {err}", file=sys.stderr)
        return False


def retarget_request(args, previous, head, *, summary_posted=False):
    """Use the request's remaining attempt to replace its head and discard its prepared report."""
    try:
        with open_queue(args) as db, db:
            # The superseded head marks the row as a replacement, which recovery may replay once on its own head.
            updated = db.execute("""UPDATE requests SET head=?, prepared=NULL, attempts=attempts+1, replaced_head=head
                WHERE project=? AND number=? AND comment=? AND status='started' AND head=? AND attempts=1
                AND (NOT ? OR (fallback_head=head AND fallback_status IS NOT NULL))""",
                                 (head, *request_row(args), previous, summary_posted))
            return updated.rowcount == 1
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def confirm_queued_writer(args):
    project = getattr(args, "forge_project", None)
    if not getattr(args, "request", None) or project is None or project.requester_policy != requester_access.FORGE_WRITE:
        return
    job = request_row(args)
    with open_queue(args) as db:
        row = db.execute("""SELECT requester FROM requests WHERE project=? AND number=? AND comment=?
            AND status='started'""", job).fetchone()
    decision = requester_access.allowed(project, job[1], row[0]) if row is not None else False
    if decision is True:
        # Once a pass has been authorized, it may have reserved tokens even if it produced no result.
        args.writer_pass_authorized = True
        return
    if (decision is None and job[2] > 0 and getattr(args, "own_row", False)
            and not getattr(args, "writer_pass_authorized", False)):
        with open_queue(args) as db, db:
            # A prior interrupted start can also have spent. Restore the attempt counter only on
            # this process's first definitely unpaid start, and record the deferral across restarts.
            deferred = db.execute("""UPDATE requests SET status='queued', attempts=attempts-1,
                writer_recheck_deferred=1 WHERE project=? AND number=? AND comment=? AND status='started'
                AND requester=? AND attempts=1 AND head!='' AND prepared IS NULL AND writer_recheck_deferred=0""",
                                  (*job, row[0])).rowcount
        if deferred:
            raise WriterRecheckDeferred("The requester's permission check was unavailable. The request was queued again.")
    raise ReviewError("The requester could not be authorized before inference")


def prepare_publication(args, report, code, *, publication=True):
    # A restart can retry the same publication without repeating a model call or changing its text.
    # The execution's usage settles in the same transaction, so a saved publication is never unaccounted.
    try:
        try:
            save_prepared(args, report, code, publication, getattr(args, "usage_attempt", None))
        except usage.TransactionEnded as err:
            # The usage write ended the transaction. The publication does not depend on it: save it without usage.
            print(f"cursor-review: review usage was not recorded: {err}", file=sys.stderr)
            if publication:
                save_prepared(args, report, code, publication, None)
    except sqlite3.Error as err:
        raise ReviewError(f"Review queue: {err}") from err


def save_prepared(args, report, code, publication, attempt):
    with open_queue(args) as db, db:
        if publication:
            db.execute("""UPDATE requests SET prepared=? WHERE project=? AND number=? AND comment=?
                AND status='started' AND head=? AND prepared IS NULL""",
                       (json.dumps([report, code]), *request_row(args), report["head"]))
        # Only a fresh execution carries an attempt. A replay's usage was settled with its publication.
        if attempt:
            usage.record(db, request_row(args), attempt, report)


def confirm_repository(args, head):
    """A signed rerun acts only on the repository it was signed for: a same-named replacement with the
    same pull request number and head is refused."""
    expected = getattr(args, "expected_repository_id", None)
    if expected is None:
        return
    project = getattr(args, "forge_project", None)
    if project is None or project.provider != "github":
        raise ReviewError("--expected-repository-id requires a configured GitHub change")
    try:
        binding = native_rerun.pull_binding(project, int(args.change.rsplit("#", 1)[1]), expected)
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError) as err:
        raise ReviewError("The change's repository could not be confirmed") from err
    if binding[0] != expected:
        raise ReviewError("The change's repository is not the one the rerun was signed for")
    if binding[1] != head:
        raise ReviewError(MOVED)


MOVED = "Forge change moved from the requested head"


def settle_published(args):
    if not getattr(args, "own_row", False):
        return
    try:
        with open_queue(args) as db, db:
            db.execute("""UPDATE requests SET status=fallback_status, head=fallback_head, prepared=NULL,
                fallback_head=NULL, fallback_status=NULL
                WHERE project=? AND number=? AND comment=? AND status='started' AND fallback_status IS NOT NULL""",
                       request_row(args))
    except (sqlite3.Error, ValueError, OSError) as err:
        print(f"cursor-review: could not record how the review ended: {err}", file=sys.stderr)


def settle_failure(args, error=None, category=None):
    """Record a failed review. A native rerun whose replacement check already posted keeps a published
    summary, as a comment request does; one that posted no check says on the pull request that it failed."""
    native = request_row(args)[2] < 0
    posted = getattr(args, "check_posted", False)
    if native and posted:
        # Its check is on the pull request: settle to the published summary now, so a poller that gets no
        # report from this process cannot mark the rerun failed.
        settle_published(args)
    settle(args, "failed", require_check=native and not posted, failure=category)
    if native and getattr(args, "own_row", False) and not posted:
        # Only this process knows it posted no check.
        native_rerun.notify_failure(args.queue, getattr(args, "forge_project", None), request_row(args),
                                    "moved" if str(error) == MOVED else "review",
                                    verify=getattr(args, "forge_status_certain", None) is False, category=category)


def confirm_publication(args, report, code):
    """The repository may have been replaced under its name while the review ran. Only a rerun pinned to
    a repository is checked; a /help answer or a map report has no head to check."""
    if getattr(args, "expected_repository_id", None) is None or report.get("head") is None:
        return  # A report without a head publishes nothing to check.
    try:
        confirm_repository(args, report["head"])
    except ReviewError:
        # The review ran: its spend counts even though nothing is published.
        if args.request and getattr(args, "usage_attempt", None):
            try:
                prepare_publication(args, report, code, publication=False)
            except (ReviewError, OSError, RuntimeError, sqlite3.Error) as err:  # RuntimeError: a symlink loop.
                print(f"cursor-review: could not record review usage: {err}", file=sys.stderr)
        raise


def settle(args, status, *, head=None, require_check=False, failure=None):
    # How the review ended, on the request's row and before the lock is released, so that a poller
    # that has stopped reading finds it there. The first one stands: a report that only failed to
    # print did not fail. If a replay or replacement fails, the poller can recover a confirmed
    # summary before settling, except for a native rerun (require_check), which a summary alone does not
    # complete. Never raises, because it also runs while a failure is being reported.
    if not getattr(args, "own_row", False):
        return  # Not shown to be this review's row. The failure being reported is what stands.
    try:
        with open_queue(args) as db, db:
            updated = db.execute("""UPDATE requests SET status=?, head=COALESCE(?, head), prepared=NULL,
                fallback_head=NULL, fallback_status=NULL
                WHERE project=? AND number=? AND comment=? AND status='started'
                AND (? != 'failed' OR fallback_status IS NULL OR ?)""",
                                 (status, head, *request_row(args), status, require_check))
            settled = db.execute("SELECT head, attempts FROM requests WHERE project=? AND number=? AND comment=?",
                                 request_row(args)).fetchone() if updated.rowcount == 1 else None
            settled_head = settled and settled[:1]
        if updated.rowcount == 1 and status == "failed" and failure in failures.PLAIN:
            # Read by the poller for the failure notice: the category only, never the detail. A transaction
            # of its own, so that no failure to keep it can undo how the review ended.
            try:
                with open_queue(args) as db, db:
                    failures.ensure_schema(db)
                    # Under the attempt this process settled, read in the settling transaction: a start the poller
                    # makes in between has its own count, under which this category is never read.
                    db.execute("""INSERT OR REPLACE INTO request_failures (project, number, comment, category, attempt)
                        VALUES (?,?,?,?,?)""", (*request_row(args), failure, settled[1]))
            except (sqlite3.Error, ValueError, OSError) as err:
                print(f"cursor-review: could not record why the review failed: {err}", file=sys.stderr)
        if updated.rowcount == 1 and (attempt_receipt := getattr(args, "replacement_receipt", None)):
            attempt_receipt.unlink(missing_ok=True)
        if require_check and settled_head and settled_head[0]:
            # A native rerun that failed before publication has not recorded its receipt path yet.
            replacement_receipt(args.queue.parent, request_row(args), settled_head[0]).unlink(missing_ok=True)
    except (sqlite3.Error, ValueError, OSError) as err:
        print(f"cursor-review: could not record how the review ended: {err}", file=sys.stderr)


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
                             help="Run opt-in Assay F1 General and Contracts passes with the frozen Git navigator")
    review_mode.add_argument("--visual", action="store_true",
                             help="Map where the diff is worth reading and explain the change, instead of hunting for issues")
    review_mode.add_argument("--security", action="store_true",
                             help="Run the advisory security review: its own prompt, budget, trust boundary from the "
                                  "target commit and comment, never a merge gate")
    review_mode.add_argument("--explain-dropped", action="store_true",
                             help="Run a fresh review and report why findings failed validation")
    p.add_argument("--help-comment", action="store_true",
                   help="Answer --change with the list of comment commands instead of a review, without any model call")
    evidence = p.add_mutually_exclusive_group()
    evidence.add_argument("--go-analysis-producer", help="Trusted CI producer for --expected-change-url")
    evidence.add_argument("--go-report", type=Path, help="Assay go-analysis/v1 JSON for this head")
    p.add_argument("--scanner-ci", type=json.loads, help="Per-tool trusted CI report settings for a forge change")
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
                   help=f"Findings cap of the requested tier, 1 to {MAX_FINDINGS_LIMIT} (default {DEFAULT_MAX_FINDINGS}, or the "
                        "saved " + ", ".join(FINDINGS_SETTINGS.values()) + " setting for that tier)")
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
    """The report of a /help request. Only the head is read from the forge, to bind the comment to it:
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
            "help": sorted(COMMANDS), "findings": [], "model_invocations": 0, "model_usage": None}, 0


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


def execute_review(args, verification_resources):
    shepherd_evidence = getattr(args, "shepherd_evidence", False)
    if shepherd_evidence and (os.getenv("CURSOR_REVIEW_POLLER_CHILD") != "1"
                              or not args.change or not getattr(args, "expected_head", None)
                              or args.request or args.post or args.sarif or args.visual or args.security
                              or args.help_comment or args.forge_status or args.inline_comments):
        raise ReviewError("--shepherd-evidence requires an unpublished, head-pinned private poller review")
    if getattr(args, "f1", False):
        f1.check_options(args)
    if args.help_comment:
        return help_answer(args)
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
            raw = context.gather(args.tier, base_checkout, checkout, change, files, drifted, notes,
                                 default_target=default_target)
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
    fates = context.assemble(context.MID, raw, 0)[1] if tier != "regular" else []
    deep_fates = context.assemble(context.DEEP, raw, 0)[1] if tier == "max" else []
    first_paths = set()
    if has_text and estimated <= limit:
        if tier != "regular":
            first_pack, estimated, fates, first_context, first_baseline = with_context(
                files, checks, first_pack, estimated, dropped, limit, cap, context.MID, raw,
                rendered=rendered, scoped=scoped, description_kind=description_kind, model=args.model)
            prompt = first_pack[0]
        plans.append(({"name": "review", "estimated_input_tokens": estimated, "state": "planned"}, prompt, anchors, fates))
        first_paths = {path for path, lines in anchors.items() if lines}

    deep_limit = limit
    if tier == "max" and has_text:
        # The reserve is for planning. Verification may use any tokens left after actual prompts.
        deep_limit = budget - (first_baseline if plans else 0) - base // 2
        deep_pack, deep_size, _, deep_dropped = fit(
            files, checks, deep_limit, cap, focus=DEEP_FOCUS, rendered=rendered, scoped=scoped, model=args.model)
        deep_anchors = deep_pack[1]
        if deep_size <= deep_limit:
            deep_pack, deep_size, deep_fates, deep_context, _ = with_context(
                files, checks, deep_pack, deep_size, deep_dropped, deep_limit, cap, context.DEEP, raw,
                rendered=rendered, focus=DEEP_FOCUS, scoped=scoped, description_kind=description_kind, model=args.model)
            new_paths = any(lines and path not in first_paths for path, lines in deep_anchors.items())
            extra_context = any(row["name"] not in context.MID and row["state"] in USED for row in deep_fates)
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
            names, skipped, original_context = ((context.DEEP, deep_dropped, deep_context) if is_deep
                                                 else (context.MID, dropped, first_context))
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
                             focus=DEEP_FOCUS if is_deep else "", rendered=rendered, scoped=scoped,
                             context_description=replacement_kind)[0]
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
                snippets = edit_evidence.select(checkout, patch_base, change.head, args.cache_dir, files, locations,
                                                base_checkout=base_checkout,
                                                overlay={path: lines for path, (_, lines) in rendered.items()},
                                                allowed=selected if args.path else None)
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
    if expected_head is not None and valid_sha(change.base) and valid_sha(patch_base):
        report["review_revisions"] = {"base": change.base, "preimage": patch_base}
    if delta is not None:
        report["delta"] = dict(delta)
    # Made from the patch alone, ahead of any model call: no model, verifier, cap or guidance can drop them.
    # Every changed file is checked, including those outside --path: a narrower scope cannot hide one.
    report["policy_findings"] = policy.findings(all_files)
    offer_walkthrough(args, report, all_files, change, (checkout, patch_base, base_checkout))
    # The change's own claims, checked the same way: from the diff and description alone, as advisories.
    try:
        report["change_claims"] = (claims.disabled(claims_off) if (claims_off := claim_checks_off(args)) else
                                   claims.check(all_files, change.title, change.description, claim_kind(args, change)))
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
    if static:
        report["static_checks"] = [static[key] for key in sorted(static)]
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
                                  cap=before, timeout=120, originals=findings)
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
                     tier=tier, budget=budget)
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


WALKTHROUGH_STATES = ("reviewed", "partial", "degraded")


def walkthrough_state(args):
    return getattr(args, "forge_state", None) or state_dir()


def offer_walkthrough(args, report, files, change, checkouts=None):
    """Attach the reading order the project asks for to the first regular review of a change.

    It is made from the patch, costs no model tokens, and only ever adds the report's own field: a
    failure here leaves the review as it would have been without the setting. `checkouts` is the review's
    checkout, the patch's base commit and the base checkout: changed Python files are read whole at the
    head and at that base commit, never by a branch name.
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
        plan = walkthrough.plan(files, change.head, change.base or "", read)
        if walkthrough.decide(mode, plan, first, change.head):
            report["walkthrough"] = dict(plan, mode=mode)
    except walkthrough.Unread as err:
        # Reads that ran out of time may not next time: the next review is offered the walkthrough
        # instead. A git refusal or failure would only repeat, so it ends the offer like any failure.
        args.walkthrough_first = args.walkthrough_first and not err.transient
        print(f"cursor-review: suggested reading order skipped: files unread ({err})", file=sys.stderr)
    except Exception as err:  # Optional: no walkthrough failure may change or block the review.
        print(f"cursor-review: suggested reading order skipped: {type(err).__name__}", file=sys.stderr)


def walkthrough_section(report, spare):
    """The suggested reading order in the bytes the rest of the comment leaves, or nothing."""
    plan = report.get("walkthrough")
    if not plan or report.get("state") not in WALKTHROUGH_STATES:
        return ""
    try:
        unreviewed = {*report.get("omitted", ()), *report.get("degraded", ()), *report.get("not_reviewable", ()),
                      *report.get("failed_coverage", ())}
        return walkthrough.section(plan, spare, unreviewed)
    except Exception as err:  # Optional: the comment posts without it rather than not at all.
        print(f"cursor-review: suggested reading order not rendered: {type(err).__name__}", file=sys.stderr)
        return ""


def claim_checks_off(args):
    """Why the claim checks are off, or None. Only `0` turns the setting off; unset or any other value leaves them on."""
    if getattr(args, "no_claim_checks", False):
        return "turned off by --no-claim-checks"
    if os.getenv(claims.SETTING, "1").strip() == "0":
        return f"turned off by {claims.SETTING}=0"
    return None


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
    else:
        report.update(inline.outcome(args, report, **automatic_writes))
    if args.request and request_row(args)[2] < 0 and report["forge_status"] != "posted":
        return report, 2
    return report, code


def main():
    options = parser()
    args = options.parse_args()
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
