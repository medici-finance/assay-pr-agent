"""Publish reviewer results and normalize findings for the ReviewBench matcher."""

import hashlib
import json
import os
import uuid


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False) + "\n").encode()


def write_atomic(path, raw, *, immutable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / (".review-" + uuid.uuid4().hex)
    # Exclusive creation has regular file permissions, filtered by the directory and operator umask.
    stream = temporary.open("xb")
    try:
        with stream:
            stream.write(raw)
        if immutable:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def agent_name(tier, model):
    return f"assay-{tier}-{model}"


def candidate_findings(findings, agent):
    return [
        {
            "file": finding["path"],
            "start_line": finding["line"],
            "end_line": finding.get("end_line") or finding["line"],
            "message": finding["title"] + ". " + finding["message"],
            "producer": agent,
        }
        for finding in findings
    ]


def scoreable(report):
    state = report.get("state")
    # A deterministic abstention is a real reviewer outcome.
    return (state in {"reviewed", "partial", "degraded", "empty"}
            or (state == "over-budget" and not report["findings"] and report.get("model_invocations") == 0))


def record_review(directory, key, report, pr, agent):
    """Save every attempt and publish findings only for scoreable review outcomes."""
    raw = json_bytes(report)
    attempt = uuid.uuid4().hex
    write_atomic(directory / "attempts" / key / (attempt + ".json"), raw, immutable=True)
    if not scoreable(report):
        return None
    findings = candidate_findings(report["findings"], agent)
    candidate = dict(pr=pr, agent=agent, findings=findings, receipt_attempt=attempt, receipt_sha256=digest(raw))
    # The candidate commits the publication and identifies the exact receipt.
    # Refresh the convenience copy only after the candidate is visible.
    write_atomic(directory / "findings" / (key + ".json"), json_bytes(candidate))
    try:
        write_atomic(directory / "receipts" / (key + ".json"), raw)
    except OSError:
        # The candidate is committed and can be scored using its attempt receipt.
        pass
    return len(findings)
