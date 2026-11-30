"""Provenance for private shepherd findings and the conditions for automatic repair."""

from .checks import PYTHON_GRAMMAR, PYTHON_SYNTAX
from .source import valid_sha


FIELDS = ("path", "line", "end_line", "title", "message")
GO_ARTIFACT = "go-analysis"


def model_finding(item, head, verified):
    match = item.get("evidence")
    status = item.get("verification_status")
    provenance = dict(source="model", head=head)
    if match in ("verified", "unverified"):
        provenance["quote_match"] = match
    if verified and status == "confirmed":
        provenance["verification"] = "independently-confirmed"
    elif status == "unverified":
        provenance["verification"] = "unverified"
    return {**{key: item[key] for key in FIELDS}, "provenance": provenance}


def diagnostic_finding(check, row, head):
    tool = check.get("tool")
    provenance = dict(source="scanner", head=head, tool=tool, state=check.get("state"))
    if check.get("source") in ("local", "ci"):
        provenance["scanner_source"] = check["source"]
    if (tool == GO_ARTIFACT and check.get("state") == "complete"
            and isinstance(check.get("evidence_producer"), str) and check["evidence_producer"]
            and row.get("disposition") in ("new", "worsened")
            and isinstance(row.get("analyzer"), str) and row["analyzer"]):
        provenance.update(source="ci-reported", producer=check["evidence_producer"],
                          analyzer=row["analyzer"], disposition=row["disposition"])
    if (tool == PYTHON_SYNTAX and check.get("state") == "complete" and check.get("source") == "local"
            and row.get("rule") == PYTHON_SYNTAX and valid_sha(check.get("preimage"))
            and check.get("grammar") == PYTHON_GRAMMAR):
        provenance.update(source="local-deterministic", preimage=check["preimage"], grammar=check["grammar"])
    line = row.get("line")
    return dict(path=row.get("path") or check["path"], line=line, end_line=line,
                title=row["rule"], message=row.get("message", ""), provenance=provenance)


def corroborated(item, head, base=None):
    # The ledger authenticates the source and head. The worker also supplies the
    # merge-base it independently checked out, for base-relative diagnostics.
    if not isinstance(item, dict) or not isinstance(proof := item.get("provenance"), dict):
        return False
    if (proof.get("head") != head or not isinstance(item.get("path"), str)
            or type(item.get("line")) is not int or type(item.get("end_line")) is not int
            or not 0 < item["line"] <= item["end_line"]
            or not all(isinstance(item.get(key), str) for key in ("title", "message"))):
        return False
    if proof.get("source") == "model":
        return (proof.get("quote_match") == "verified"
                and proof.get("verification") == "independently-confirmed")
    preimage = proof.get("preimage")
    return (proof.get("source") == "local-deterministic" and proof.get("tool") == PYTHON_SYNTAX
            and proof.get("state") == "complete" and proof.get("scanner_source") == "local"
            and proof.get("grammar") == PYTHON_GRAMMAR
            and valid_sha(preimage) and preimage != head and (base is None or preimage == base)
            and item["title"] == PYTHON_SYNTAX and item["path"].endswith(".py"))


def complete_review(review, head):
    return (isinstance(review, dict) and review.get("head") == head
            and review.get("state") in ("reviewed", "empty")
            and isinstance(review.get("findings"), list) and not review.get("omitted_findings"))


def open_policy_findings(review):
    # A governance finding needs a maintainer: it neither leaves a head ready nor funds an edit.
    return isinstance(review, dict) and bool(review.get("policy_findings"))


def corroborated_review(review, head):
    return (complete_review(review, head) and bool(review["findings"]) and not open_policy_findings(review)
            and all(corroborated(item, head) for item in review["findings"]))
