"""The receipt at the end of every summary: what a review cost and what it covered. Numbers only."""
import json
import re

from unidiff.errors import UnidiffParseError

from .providers import AGENTS, ATTRIBUTION, CUSTOM, public_model
from .scanners import fence
from .source import ReviewError, hunks

# The footer names at most this many distinct models, each clipped; the rest are counted.
FOOTER_MODELS = 4
MODEL_CHARS = 64
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}")


USAGE_KEYS = (("input", ("input_tokens", "inputTokens")),
              ("cached", ("cache_read_input_tokens", "cached_input_tokens", "cacheReadTokens")),
              ("cache_write", ("cache_creation_input_tokens", "cacheWriteTokens")),
              ("output", ("output_tokens", "outputTokens")))


def count_files(files, selected, reviewable, *, validated):
    """Count confirmed text across the change, including paths outside the selection."""
    counts = dict(changed=len(files), text=0, reviewed=0, skipped=0, failed=0, excluded=0, no_text=0,
                  unavailable=0, counted_only=0)
    for file in files:
        counts["excluded"] += file.path not in selected
        if file.patch_unavailable:
            counts["unavailable"] += 1
            continue
        if file.absent or not file.patch:
            counts["no_text"] += 1
            continue
        if file.path not in validated:
            try:
                hunks(file)
            except (ReviewError, UnidiffParseError):
                counts["unavailable"] += 1
                continue
        counts["text"] += 1
        if file.path in selected and file.path not in reviewable:
            counts["counted_only"] += 1
    return counts


def dedupe_body(body, report):
    """Use stable receipt counts, excluding costs that change on a cached retry."""
    # A pending publication saved before receipts used the original body as its key.
    counts = report.get("coverage")
    if counts is None:
        return body
    value = report["receipt"]
    return json.dumps([body, counts, value["findings"], value["checks"]], sort_keys=True)


def footer(lines=(), value=None):
    """The receipt lines, then the one-line attribution of the receipt `value` (see attribution)."""
    line = attribution(value)
    return ["", *lines, "", line] if lines else ["", line]


# What a call that started a provider CLI with no evidence that a model ran records in place of a name.
INCOMPLETE = object()


def models_record(used):
    """`models` (distinct names in first-use order), `provider_default_model` (some call used the provider's
    default model, whose name was not reported) and `model_call_incomplete` (a provider CLI started, but nothing
    shows that a model ran: no answer, no reported usage or model) from what each call records: a name, None
    for such a default, or INCOMPLETE."""
    used = list(used or ())
    names = []
    for name in used:
        if isinstance(name, str) and name not in names:
            names.append(name)
    return {"models": names, "provider_default_model": any(name is None for name in used),
            "model_call_incomplete": any(name is INCOMPLETE for name in used)}


def attribution(value=None, lead="Review by"):
    """`Review by [Assay PR Agent](...) v0.11.0 · Claude Code `model`.`: the agent version, the provider CLI
    and each distinct model the review's calls used, or what applies when no name is known.

    A receipt saved before these fields existed keeps the plain line it was posted with. Model names come
    from the operator's setting or the provider CLI's report, and are quoted as code all the same."""
    if not isinstance(value, dict) or not isinstance(value.get("agent_version"), str):
        return ATTRIBUTION
    try:
        return attribution_line(value, lead)
    except Exception:  # Attribution never fails a review. The line then says only what the record shows.
        try:
            if value.get("models"):
                what = CUSTOM
            elif value.get("provider_default_model") is True:
                what = "provider default model"
            else:
                what = "model call did not complete" if value.get("model_call_incomplete") is True else "no model call"
        except Exception:
            what = CUSTOM
        return f"{lead}{ATTRIBUTION.removeprefix('Review by').removesuffix('.')} · {what}."


def attribution_line(value, lead):
    # As code too: GitHub would link `main@<sha>` to a fork's commit and a bare short SHA to a commit.
    version = fence(value["agent_version"]) if VERSION.fullmatch(value["agent_version"]) else "unknown version"
    agent = AGENTS.get(value.get("provider"), "an unknown provider")
    # A record written before names were reduced to their public part is reduced here as well. A withheld
    # name shows as plain `custom model`, once however many there were.
    names = []
    models = value.get("models")
    for name in map(public_model, models if isinstance(models, (list, tuple)) else [models]):
        if name and name not in names:
            names.append(name)
    shown = [name if name == CUSTOM else fence(name, MODEL_CHARS) for name in names[:FOOTER_MODELS]]
    if len(names) > FOOTER_MODELS:
        shown.append(f"{len(names) - FOOTER_MODELS} more")
    if value.get("provider_default_model"):
        shown.append("provider default model")
    if names or shown:
        models = f" {', '.join(shown)}" if names else f", {shown[0]}"
    elif value.get("model_call_incomplete"):
        models = ", model call did not complete"
    else:
        models = ", no model call"
    return f"{lead}{ATTRIBUTION.removeprefix('Review by').removesuffix('.')} {version} · {agent}{models}."


def usage_totals(usage):
    """Input, cache and output tokens from any provider CLI's usage object, where it reports them."""
    usage, totals = usage or {}, {}
    for name, keys in USAGE_KEYS:
        for key in keys:
            if type(usage.get(key)) is int and usage[key] >= 0:
                totals[name] = usage[key]
                break
    return totals


def build(report):
    # Decisive spend only: an advisory pass's calls are in the JSON totals and in its own section's line.
    decisive = (report.get("proposed_guidance") or {}).get("decisive_totals") or {}
    coverage = report.get("coverage") or {}
    reviewed, text = coverage.get("reviewed"), coverage.get("text")
    percent = None
    if reviewed is not None and text:
        percent = round(100 * reviewed / text, 1)
        if 0 < reviewed < text:
            percent = min(99.9, max(0.1, percent))
    checks = [*report["checks"], *(report.get("static_checks") or [])]
    prompt_limit = report.get("prompt_limit", report["max_input_tokens"])
    passes = report.get("passes")
    cached_passes = (sum(row["state"] == "cached" for row in passes) if passes is not None
                     else int(bool(report.get("cache_hit"))))
    return {
        "state": report["state"],
        "provider": report.get("provider"),
        "model_calls": decisive.get("model_invocations", report.get("model_invocations")),
        "cache_hit": report.get("cache_hit"),
        "cached_passes": cached_passes,
        **({"missing_usage_passes": report["missing_usage_passes"]} if report.get("missing_usage_passes") else {}),
        "estimated_input_tokens": report["estimated_input_tokens"],
        "max_input_tokens": report["max_input_tokens"],
        "prompt_limit": prompt_limit,
        "first_prompt_limit": report.get("first_prompt_limit", prompt_limit),
        "full_input_tokens": report.get("full_input_tokens"),
        "usage": usage_totals(decisive.get("model_usage", report.get("model_usage")) or {}),
        "coverage": {"reviewed": reviewed, "text": text, "percent": percent},
        **({"diff_paths_opened": coverage["diff_paths_opened"], "changed": coverage["changed"]}
           if "diff_paths_opened" in coverage else {}),
        "skipped": coverage.get("skipped", 0), "no_text": coverage.get("no_text", 0),
        "failed": coverage.get("failed", 0),
        "excluded": coverage.get("excluded", 0), "unavailable": coverage.get("unavailable", 0),
        "counted_only": coverage.get("counted_only", 0),
        "findings": {"model": sum("carried_from" not in f for f in report["findings"]),
                     "carried": sum("carried_from" in f for f in report["findings"]), "static": sum(len(c["findings"]) for c in checks),
                     "policy": len(report.get("policy_findings") or []),
                     "dropped": len(report.get("dropped") or []),
                     "unchecked": sum(f.get("evidence") == "unverified" for f in report["findings"])},
        "checks": {"complete": sum(c["state"] == "complete" for c in checks), "total": len(checks)},
        "advisory": advisory(report),
        # Which build and models produced the review, for the posted attribution line. Absent from a
        # report prepared before they were recorded.
        **{key: report[key] for key in ("agent_version", "models", "provider_default_model", "model_call_incomplete")
           if key in report},
    }


def advisory(report):
    """The advisory pass's own spend, already counted in the model calls and usage totals."""
    row = (report.get("proposed_guidance") or {}).get("pass")
    if row is None or not row.get("model_invocations"):
        return None  # Refused, cached or failed before a call: nothing was spent.
    return {"calls": row["model_invocations"], "input_tokens": row["estimated_input_tokens"]}


def advisory_line(receipt):
    """The advisory pass's own receipt line. It is posted only in the advisory section, from the bytes the
    decisive comment and its receipt leave, so it never shortens them."""
    extra = receipt.get("advisory")
    if not extra:
        return None
    return (f"Advisory receipt: {extra['calls']} call{'s' if extra['calls'] != 1 else ''}, "
            f"{extra['input_tokens']:,} estimated input tokens, in addition to the receipt below; the JSON totals include both.")


def render(receipt):
    calls, usage = receipt["model_calls"], receipt["usage"]
    head = f"Receipt: {calls if calls is not None else 'an unknown number of'} model call{'s' if calls != 1 else ''}"
    if receipt["cache_hit"]:
        head += " (a cached result)"
    elif count := receipt["cached_passes"]:
        head += f" ({count} cached pass{'es' if count != 1 else ''})"
    if receipt["state"] == "estimate":
        head = "Receipt: estimate only, no model call"
    elif receipt["state"] == "over-budget":
        head = "Receipt: over budget, no model call"
    limit = receipt["prompt_limit"] if receipt["state"] == "over-budget" else receipt["max_input_tokens"]
    if limit is None:
        head += ". No input-token budget"
    else:
        head += f". Prompt {receipt['estimated_input_tokens']:,} of {limit:,} estimated input tokens"
    # A budget refusal already reports the full estimate as its prompt size.
    full = receipt["full_input_tokens"]
    if receipt["state"] != "over-budget" and full is not None and full > receipt["first_prompt_limit"]:
        head += f". The first pass was estimated at {full:,} tokens before trimming"
    input_label = "uncached input" if receipt["provider"] == "claude" and ("cached" in usage or "cache_write" in usage) else "input"
    usage_labels = (("input", input_label), ("cached", "cache read"),
                    ("cache_write", "cache write"), ("output", "output"))
    if usage:
        head += "; the CLI reported " + " and ".join(f"{usage[key]:,} {label}" for key, label in usage_labels if key in usage) + " tokens"
    if missing := receipt.get("missing_usage_passes"):
        head += (". Reported subtotal only" if usage else ". Token usage unavailable")
        head += " (missing usage for " + ", ".join(missing) + ")"
    coverage = receipt["coverage"]
    if "diff_paths_opened" in receipt:
        foot = f"Coverage: opened diffs for {receipt['diff_paths_opened']} of {receipt['changed']} changed paths."
    elif coverage["reviewed"] is None:
        foot = "Coverage: counts unavailable for this saved review."
    elif coverage["percent"] is None and receipt["unavailable"]:
        foot = "Coverage: no confirmed text files."
    elif coverage["percent"] is None:
        foot = "Coverage: no text files to review."
    else:
        foot = f"Coverage: {coverage['reviewed']} of {coverage['text']} text files reviewed ({coverage['percent']:g}%)."
    if coverage["reviewed"] is not None:
        foot += (f" Skipped for budget: {receipt['skipped']}. Not reviewable: {receipt['no_text']}. "
                 f"Outside the selection: {receipt['excluded']}.")
        if receipt["failed"]:
            foot += f" Unreviewed after a pass failed: {receipt['failed']}."
        if receipt["unavailable"]:
            foot += f" Unavailable patches: {receipt['unavailable']}."
        if receipt["counted_only"]:
            foot += f" Text counted only: {receipt['counted_only']}."
    findings, checks = receipt["findings"], receipt["checks"]
    policy = f", {findings['policy']} review policy" if findings.get("policy") else ""
    carried = f", {findings['carried']} carried from an earlier review" if findings.get("carried") else ""
    foot += (f" Findings: {findings['model']} model{carried}{policy} and {findings['static']} static; {findings['dropped']} dropped; "
             f"{findings['unchecked']} without a quote to check. Checks: {checks['complete']} of {checks['total']} complete.")
    return [head + ".", foot]
