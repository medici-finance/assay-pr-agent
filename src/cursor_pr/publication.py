"""Publishing the comment: what is left out to fit the forge's limit, how what was left out and refused is recorded and followed up, and the writes themselves.

Moved unchanged from cli.py (#321). cli.py re-exports every name here."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from .scanners import fence
from .credentials import durable_private_file, private_file
from . import auto_delta, claims, contracts, deep, drift, f1, failures, history, history_signals, more_findings, providers, receipt, scanners, security, setting_references, severity, visual
from .fitting import USED
from .comment import FORGE_COMMENT_BYTES, bounded_findings, comment_text, evidence, finding_line, fit_comment_rows, fit_section, fit_tier_comment, guidance_rows, omission_notice, policy_rows, proposed_section, rejection_rows, render_publication, shortened_finding, size_of, verification_line, walkthrough_section
from .discovery import DROPPED_COMMANDS, F1_OFF, help_text
from .source import ForgeCommentError, ReviewError, check_publication, post_comment, posted_marker as source_posted_marker, publication_keys as source_publication_keys, withheld_identifiers
from .setup import state_dir


MAX_DEGRADED_ROWS = 50
# Each tier's whole budget is this multiple of the configured input-token limit.
TIERS = {"regular": 1, "mid": 2, "max": 10}


def publish(address, head, report, *, project=None, state=None, recovery=None, before_post=None):
    _, number = address.rsplit("#", 1)
    state = state if state is not None else state_dir()
    if "help" in report:
        # Fixed text. A repeat at the same head finds it already posted.
        post_comment(project, int(number), head, F1_OFF if report.get("f1_off") else help_text(), state)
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
    if tier == "f1" and report.get("provider") == "claude":
        body.extend(deep.summary(report))
    elif tier == "f1":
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
    policy_at = len(header)
    policy = policy_rows(report, withheld=withheld)
    policy_findings = report.get("policy_findings") or []
    # Findings past the cap follow the others, under "More findings" and in follow-up comments.
    # Named apart from the other locals: format_comment reads them only when it runs.
    capped = [issue for issue in report["findings"] if not issue.get("beyond_cap")]
    past_cap = [issue for issue in report["findings"] if issue.get("beyond_cap")]
    # None for a row holding text the forge helper refuses: it would make it refuse the whole comment.
    all_more_rows = [more_row(issue, withheld) for issue in past_cap]
    items = [(finding_id(issue), row) for issue, row in zip(past_cap, all_more_rows) if row is not None]
    more_rows = [row for _, row in items]
    held = {}  # How many of them the posted rendering's section holds.
    # A Claude F1 review lists by worth as well as by count, and says so in its own words.
    cap = report.get("more_findings") or report.get("max_findings", len(capped))
    findings = [finding_line(issue, withheld=withheld) for issue in capped]
    # In the header, which every shortened form of the comment keeps, even one with no room for the section.
    # The retry keys hold a digest of every finding past the cap instead: what the forge refused can differ.
    past_header = [more_findings.pointer(len(more_rows), cap)] if more_rows else []
    if refused_more := len(all_more_rows) - len(more_rows):
        beyond = cap if isinstance(cap, str) else "past the cap"  # Without the number: the line before it has it.
        past_header.append(f"{refused_more} more finding{'s' if refused_more > 1 else ''} {beyond} left out: "
                           "they could not be cleared for publication.")
    # Only the findings within the cap: the section is the one place a finding past the cap appears in the
    # summary, and only with the rows the forge helper accepted (see screen_past_cap).
    checked = [(issue, verification_line(issue, position)) for position, issue in enumerate(capped, 1)
               if "verification_summary" in issue]
    verification = [line for _, line in checked]
    # Keep the counts even when the comment needs to shorten its evidence.
    # F1's report splits why a finding was not tied; the comment keeps the one label it has always shown. Its
    # mapping has no fallback, so a regular review's own reasons are counted as they are.
    dropped_counts = Counter(f1.comment_reason(item["reason"]) if tier == "f1" else item["reason"]
                             for item in report.get("dropped", []))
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
        full_header = header[:policy_at] + policy + header[policy_at:]
        # Each entry is one line of the comment (comment_text), so the rows within the cap start right after
        # the lines before them, in every form below, and nothing later is inserted ahead of them.
        lead = comment_text(intro + coverage + extra + full_header)
        text = lead + comment_text(findings + body + outside + footer)
        first = lead.count("\n")
        # The forge helper refuses a body over 16 KiB: shorten rather than lose the whole comment.
        if tier == "regular" and findings and size_of(text) > FORGE_COMMENT_BYTES:
            before = comment_text(intro + coverage + extra + full_header
                                  + ["Some findings were shortened to fit the forge comment."])
            after = comment_text(body + outside + footer)
            rows = bounded_findings(capped, FORGE_COMMENT_BYTES - size_of(before + after), withheld)
            if rows is not None:
                text, first = before + "".join(rows) + after, before.count("\n")
        if size_of(text) > FORGE_COMMENT_BYTES:
            text, first = fit_tier_comment(intro + header, capped, coverage, extra_coverage, outside, body, footer,
                                           coverage_label=coverage_label, withheld=withheld,
                                           policy_at=len(intro) + policy_at, policy=policy,
                                           policy_findings=policy_findings)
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
        # Recorded durably before the post, and only ever added to: a replay that skips the posted summary reads
        # them, and a replacement's recovery can take the summary as posted from its receipt alone. A run that
        # fails, or runs beside another, never takes back what a posted summary left out. An entry stays even when
        # its post then fails: the findings stay out of line comments and annotations at this head, the safe side.
        # A replay of known omissions (screened is False: its findings were read from the summary's own record in
        # this run, and the summary is posted already) writes only to a record that does not already leave them
        # out. That write is its best effort: one that fails is logged, and the replay goes on with what it knows.
        # A new refusal is not posted without its records.
        if project is not None and state is not None:
            for path in (summary_paths()[0], left_out_record(project, int(number), head, state, capped)):
                if not (screened or path is not None
                        and set(map(finding_id, left_out)) - set(recorded_ids(path) or ())):
                    continue
                try:
                    add_left_out(path, left_out)
                except OSError as error:
                    if screened:
                        for issue in left_out:
                            issue.pop("refused", None)
                        raise ReviewError("The findings left out of the summary could not be recorded "
                                          f"({type(error).__name__})") from error
                    print("cursor-review: the findings a posted summary left out could not be recorded again "
                          f"({type(error).__name__}); a replay that skips that summary may not know them",
                          file=sys.stderr)
        try:
            recorded = post_comment(project, int(number), head, text, state, **options)
        except BaseException:
            for issue in left_out:  # Nothing was published: the report keeps no mark of a summary that never was.
                issue.pop("refused", None)
            raise
        return recorded, text, options, mine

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
            recorded = post_comment(project, int(number), head, text, state, **options)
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


def entry_ids(path):
    """The finding identities one entry holds, or ()."""
    try:
        ids = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return ids if isinstance(ids, list) and all(isinstance(value, str) for value in ids) else ()


def recorded_ids(path):
    """Every finding identity the record at `path` holds, from all its entries, or None. Every entry counts once
    written, even when the post it was written for then failed. The single file an earlier build of this record
    kept, at the same name without the directory suffix, counts as one entry."""
    if path is None:
        return None
    try:
        entries = [entry for entry in path.iterdir() if entry.suffix == ".json"]
    except OSError:
        entries = []
    ids = {value for entry in [*entries, path.with_name(path.name.removesuffix(".d"))]
           for value in entry_ids(entry)}
    return sorted(ids) or None


def sync_directory(path):
    """Make the entries of the directory `path` survive a crash."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def add_left_out(path, left_out):
    """Add a durable entry for the findings in `left_out` to the record at `path`, named by them and never read
    first. An entry already there is not written again. Raises OSError."""
    ids = sorted({finding_id(issue) for issue in left_out})
    entry = path / (hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:32] + ".json")
    path.mkdir(mode=0o700, exist_ok=True)
    # The record itself survives a crash too, even when an earlier attempt or another writer made it and could
    # not sync it, or has not yet.
    sync_directory(path.parent)
    if list(entry_ids(entry)) == ids:  # Written whole before; its name may not be synced yet.
        sync_directory(path)
    else:  # Missing, or left unreadable by an earlier build's write that was never synced.
        durable_private_file(entry, json.dumps(ids))


def recorded_left_out(path, capped):
    """The findings of `capped` the record at `path` names. A summary's own record can also name a finding that
    rendered the same row in an earlier run; it stands for nothing here."""
    ids = set(recorded_ids(path) or ())
    return [issue for issue in capped if finding_id(issue) in ids] or None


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
