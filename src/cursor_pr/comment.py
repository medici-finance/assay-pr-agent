"""Laying out the comment a review publishes: the rows of a finding, what each tier shows of it, the policy and verification rows, the proposed guidance, and the evidence.

Moved unchanged from cli.py (#321). cli.py re-exports every name here."""

import hashlib
import sys
from .scanners import fence
from . import auto_delta, contracts, drift, engine, history, history_signals, receipt, scanners, severity, walkthrough
from .engine import tokens


FORGE_COMMENT_BYTES = 16 * 1024
RECEIPT_COST_BYTES = 512
COMPACT_FINDING_MESSAGE = 140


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
    prefix = {"confirmed": "Confirmed ", "plausible": "Plausible ", "unverified": "Unverified "}.get(status, "")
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


def fit_policy_rows(rows, findings, allowance, withheld):
    """Keep the policy signal and fit whole detail rows in the remaining space."""
    full = comment_text(rows)
    if size_of(full) <= allowance:
        return full
    levels = ", ".join(f"{count} {level}" for level, count in severity.counts(findings).items() if count)
    summary = severity.display(f" Severity totals are {levels}.", withheld)
    heading = comment_text([rows[0] + summary])
    details = rows[1:POLICY_ROWS + 1]
    return heading + fit_comment_rows(details, allowance - size_of(heading), "review policy finding details",
                                      already_omitted=len(findings) - len(details))


def fit_tier_comment(header, findings, coverage, extra_coverage, outside, details, footer, *, coverage_label, withheld,
                     policy_at, policy, policy_findings):
    """Keep finding summaries, the policy signal, and coverage counts before fitting details."""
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
    if policy:
        coverage_notice = size_of(omission_notice(len(coverage) + extra_coverage, coverage_label))
        allowance = space - coverage_notice - outside_notice - evidence_notice
        policy_text = fit_policy_rows(policy, policy_findings, allowance, withheld)
        body = comment_text(header[:policy_at]) + policy_text + comment_text(header[policy_at:] + [TIER_SHORTENED])
        space -= size_of(policy_text)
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
    return body + "".join(model) + skipped + outside_text + evidence + end, body.count("\n")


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


WALKTHROUGH_STATES = ("reviewed", "partial", "degraded")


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
