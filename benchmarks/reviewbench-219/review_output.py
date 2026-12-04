"""Publish reviewer results and normalize findings for the ReviewBench matcher."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False) + "\n").encode()


def write_atomic(path, raw, *, immutable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Writers to the same immutable attempt must claim the same staging name.
    name = "." + path.name + ".pending" if immutable else ".review-" + uuid.uuid4().hex
    temporary = path.with_name(name)
    # Exclusive creation has regular file permissions, filtered by the directory and operator umask.
    stream = temporary.open("xb")
    try:
        with stream:
            if immutable and os.path.lexists(path):
                raise FileExistsError(path)
            stream.write(raw)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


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


def verify_receipt_pin(receipt, pin):
    meta = receipt["benchmark"]
    if meta["assay_commit"] != pin["commit"] or meta.get("assay_tag") != pin["tag"]:
        raise ValueError("review receipt differs from run's Assay pin")


def candidate_receipt(directory, key, candidate, legacy_receipt):
    receipt_hash = candidate.get("receipt_sha256")
    if "receipt_attempt" not in candidate:
        path = directory / "receipts" / (key + ".json")
        if legacy_receipt is None:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raise ValueError("reviewer receipt is missing") from None
            legacy_receipt = (json.loads(raw), digest(raw))
        receipt, recorded_hash = legacy_receipt
        if recorded_hash == receipt_hash:
            return receipt, path
    else:
        attempt = candidate["receipt_attempt"]
        if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{32}", attempt):
            raise ValueError("invalid reviewer receipt attempt ID")
        path = directory / "attempts" / key / (attempt + ".json")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ValueError("reviewer receipt attempt is missing") from None
        if digest(raw) == receipt_hash:
            return json.loads(raw), path
    raise ValueError("score, candidate, and reviewer receipt do not match")


def verify_candidate(directory, key, raw, pin, legacy_receipt=None):
    candidate = json.loads(raw)
    receipt, path = candidate_receipt(directory, key, candidate, legacy_receipt)
    verify_receipt_pin(receipt, pin)
    tier = directory.name
    agent = agent_name(tier, receipt["benchmark"]["model"])
    expected_findings = candidate_findings(receipt["findings"], agent)
    if (not scoreable(receipt) or receipt["benchmark"]["requested_tier"] != tier or candidate.get("agent") != agent
            or json.dumps(candidate.get("findings"), sort_keys=True) != json.dumps(expected_findings, sort_keys=True)):
        raise ValueError("candidate findings differ from the normalized reviewer receipt")
    return receipt, path, candidate["receipt_sha256"]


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


if __name__ == "__main__":
    root, tier, key = sys.argv[1:]
    root = Path(root)
    raw_pin = (root / "assay-pin.json").read_bytes()
    pin = json.loads(raw_pin)
    raw = sys.stdin.buffer.read()
    _, receipt_path, receipt_hash = verify_candidate(root / tier, key, raw, pin)
    print(json.dumps(dict(candidateHash=digest(raw), pinHash=digest(raw_pin),
                          receiptPath=str(receipt_path), receiptHash=receipt_hash)))
