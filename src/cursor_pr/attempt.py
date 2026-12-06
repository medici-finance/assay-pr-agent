"""Running one attempt of a review and the passes of one review: the model calls, what they cost, and whether the head is still the one that was paid for.

Moved unchanged from cli.py (#321). cli.py re-exports every name here."""

import os
import subprocess
import yaml
from .engine import ModelFailure, review
from .source import ReviewError, ci_refs, commit, open_change
from .automatic import confirm_automatic_publication
from .queue import confirm_queued_writer, release_unspent_automatic_attempt, reserve_automatic_attempt
from . import engine, failures, monthly_budget, providers, receipt
from .setup import state_dir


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
