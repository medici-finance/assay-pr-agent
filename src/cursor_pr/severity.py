"""Severity for model findings. An unrated finding is separate from a low-severity one."""
from collections import Counter
import re


LEVELS = ("critical", "high", "medium", "low")
UNKNOWN = "unknown"
RANKS = {name: index for index, name in enumerate((*LEVELS, UNKNOWN))}


def normalized(level):
    """The canonical rating for a model's answer, which may differ from the schema only in case or spacing."""
    if isinstance(level, str) and (level := level.strip().lower()) in LEVELS:
        return level
    return UNKNOWN


def value(finding):
    return normalized(finding.get("severity"))


def rank(finding):
    return RANKS[value(finding)]


def display(text, withheld):
    # The forge helper still checks the complete publication. Avoid adding a withheld
    # identifier in optional reviewer-generated text, using the library's token boundaries.
    lowered = text.lower()
    if any(re.search(rf"(?<![a-z0-9_-]){re.escape(identifier)}(?![a-z0-9_-])", lowered)
           for identifier in withheld):
        return ""
    return text


def label(finding, *, withheld=()):
    level = value(finding)
    return display(f"[{level.title()}] ", withheld) if level != UNKNOWN else ""


def counts(findings):
    totals = Counter(value(finding) for finding in findings)
    return {name: totals[name] for name in RANKS}


def summary(report, *, withheld=()):
    # A prepared publication saved before severity was added retains its original text.
    if "severity_counts" not in report:
        return ""
    totals = report["severity_counts"]
    if totals is None:
        return display("Model severity counts are unavailable.", withheld)
    return display("Model severity counts: " + ", ".join(f"{totals[name]} {name}" for name in RANKS) + ".", withheld)
