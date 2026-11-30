"""Export one review report as a SARIF 2.1.0 log. Every value in it is inert JSON data."""
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from urllib.parse import quote

from . import severity
from .scanners import safe_path

TOOL = "assay-pr-agent"
PROJECT = "https://github.com/medici-finance/assay-pr-agent"
MESSAGE_LIMIT = 1000
# Scanner severity follows the existing source mapping. Unrated model findings stay warnings.
WARNINGS = {"model", "osv-scanner"}
MODEL_LEVELS = {"critical": "error", "high": "error", "medium": "warning", "low": "note"}
COMPLETE = {"reviewed", "empty", "estimate"}
BLOCK = 100
BASE = 37
MASK = (1 << 64) - 1
LEAVING = pow(BASE, BLOCK, 1 << 64)


def release():
    try:
        return version("cursor-pr-review")
    except PackageNotFoundError:
        return "unknown"


def findings(report):
    """(tool, rule, path, start, end, text, model severity) for every finding."""
    rows = [("model", "model-finding", f["path"], f["line"], f.get("end_line"),
             f"{f['title']}. {f['message']}", severity.value(f))
            for f in sorted(report["findings"], key=severity.rank)]
    # Review policy findings come from the patch, not the model, under a rule of their own.
    rows += [("review-policy", f["rule"], f["path"], f["line"], f.get("end_line"), f"{f['title']}. {f['message']}",
              severity.value(f)) for f in report.get("policy_findings", [])]
    for check in report["checks"]:
        # A go-analysis row carries an analyzer and a disposition where the others carry a message.
        rows += [(check["tool"], f["rule"], f["path"], f["line"], None,
                  f"{f['analyzer']} reported this as {f['disposition']}." if "analyzer" in f else f["message"], None)
                 for f in check["findings"]]
    for check in report.get("static_checks", []):
        rows += [(check["tool"], f["rule"], check["path"], f["line"], None, f["message"], None)
                 for f in check["findings"]]
    return rows


def describe(tool, name):
    # The rule name and description are limited to 255 and 1,024 characters on both forges.
    if tool == "model":
        return {"id": name, "name": "Model finding", "shortDescription": {"text": "A finding reported by the review model."}}
    if tool == "review-policy":
        return {"id": name, "name": "Review policy change",
                "shortDescription": {"text": "A change to a file that governs how changes are checked."}}
    return {"id": name, "name": name[:255], "shortDescription": {"text": f"A finding reported by {tool}."}}


def line_hashes(blob, wanted=None):
    """Line number to primaryLocationLineHash, computed as github/codeql-action's src/fingerprints.ts
    does: a rolling hash of the 100 characters counted from the line's start, ignoring spaces and
    tabs, so the text after the line is part of the value; then that value's number of occurrences in
    the file. No line number is hashed, and lines with the same text stay distinct."""
    window, starts = [0] * BLOCK, [-1] * BLOCK
    seen, prints = {}, {}
    value = index = number = 0
    line_start, after_cr = True, False

    def emit():
        nonlocal value
        text = format(value, "x")
        seen[text] = seen.get(text, 0) + 1
        if wanted is None or starts[index] in wanted:
            prints[starts[index]] = f"{text}:{seen[text]}"
        starts[index] = -1

    def push(current):
        nonlocal value, index
        value = (value * BASE + current - LEAVING * window[index]) & MASK
        window[index] = current
        index = (index + 1) % BLOCK

    def feed(current):
        nonlocal number, line_start, after_cr
        # Spaces and tabs are not hashed. A CR is an LF, and so is the LF that follows a CR.
        if current in (32, 9) or (after_cr and current == 10):
            after_cr = False
            return
        after_cr = current == 13
        if after_cr:
            current = 10
        if starts[index] != -1:
            emit()
        if line_start:
            line_start, number = False, number + 1
            starts[index] = number
        line_start = current == 10
        push(current)

    # The reference reads UTF-16 code units and closes the input with U+FFFF. When that marker
    # starts a line of its own, the line is not in the file and is dropped.
    units = blob.decode("utf8", "replace").encode("utf-16-le")
    for (unit,) in struct.iter_unpack("<H", units):
        feed(unit)
    marker_starts_line = line_start
    feed(0xFFFF)
    for _ in range(BLOCK):
        if starts[index] != -1:
            emit()
        push(0)
    if marker_starts_line:
        prints.pop(number, None)
    return prints


def log(report, source=None):
    """source(path) is the content of a path at the reviewed head, or None when Git cannot supply it."""
    rows = [row for row in findings(report) if safe_path(row[2]) and isinstance(row[1], str)
            and row[1].strip() and isinstance(row[5], str) and row[5].strip()]
    requested = {}
    for _, _, path, line, _, _, _ in rows:
        if type(line) is int and line > 0:
            requested.setdefault(path, set()).add(line)
    results, rules, lines = [], {}, {}
    for tool, name, path, line, end, text, rating in rows:
        # Six scanners share one driver, so the message names the tool that reported the line.
        text = text if tool in ("model", "review-policy") else f"{tool}: {text}"
        # A URI reference: a '#' or '%' in a path must not read as a fragment or an escape.
        location = {"artifactLocation": {"uri": quote(path, safe="/")}}
        default_level = "warning" if tool in WARNINGS else "note"
        result = {"ruleId": name, "level": MODEL_LEVELS.get(rating, default_level),
                  "message": {"text": text[:MESSAGE_LIMIT]}, "locations": [{"physicalLocation": location}]}
        if rating in MODEL_LEVELS:
            result["properties"] = {"severity": rating}
        if type(line) is int and line > 0:
            extent = end if type(end) is int and end >= line else None
            location["region"] = {"startLine": line, **({"endLine": extent} if extent is not None else {})}
            # Prefer source context and its occurrence count to the absolute line offset.
            if path not in lines:
                blob = source(path) if source else None
                lines[path] = line_hashes(blob, requested[path]) if blob is not None else {}
            source_key = lines[path].get(line, f"line:{line}")
            # Preserve distinct results even when the required source line is unavailable.
            span = extent - line if extent is not None else None
            key = hashlib.sha256(json.dumps([span, text]).encode()).hexdigest()
            fingerprint = f"{source_key}:{key}"
        else:
            # An OSV-Scanner vulnerability has only the path, rule and message to identify it.
            fingerprint = hashlib.sha256(json.dumps([path, name, text]).encode()).hexdigest()
        result["partialFingerprints"] = {"primaryLocationLineHash": fingerprint}
        rules.setdefault(name, describe(tool, name))
        results.append(result)
    run = {
        "tool": {"driver": {"name": TOOL, "version": release(), "informationUri": PROJECT,
                            "rules": list(rules.values())}},
        "invocations": [{"executionSuccessful": report["state"] in COMPLETE}], "results": results,
    }
    if "severity_counts" in report:
        run["properties"] = {"severity_counts": report["severity_counts"]}
    return {"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0", "runs": [run]}


def write(path, report, source=None):
    path = Path(path)
    if path.is_symlink():
        raise OSError(f"Cannot write SARIF to a symbolic link: {path}")
    # Publish the completed log atomically. Replacement never follows a link at the destination.
    with TemporaryDirectory(dir=path.parent, prefix=".sarif-") as directory:
        temporary = Path(directory) / "report.sarif"
        temporary.touch(mode=0o600)
        temporary.write_text(json.dumps(log(report, source), ensure_ascii=True, indent=2) + "\n", encoding="utf8")
        temporary.replace(path)
