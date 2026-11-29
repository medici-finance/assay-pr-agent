"""Severity for model findings. An unrated finding is separate from a low-severity one."""
from collections import Counter


LEVELS = ("critical", "high", "medium", "low")
UNKNOWN = "unknown"
RANKS = {name: index for index, name in enumerate((*LEVELS, UNKNOWN))}


def value(finding):
    level = finding.get("severity")
    return level if isinstance(level, str) and level in LEVELS else UNKNOWN


def rank(finding):
    return RANKS[value(finding)]


def label(finding):
    level = value(finding)
    return f"[{level.title()}] " if level != UNKNOWN else ""


def counts(findings):
    totals = Counter(value(finding) for finding in findings)
    return {name: totals[name] for name in RANKS}


def summary(report):
    # A prepared publication saved before severity was added retains its original text.
    if "severity_counts" not in report:
        return ""
    totals = report["severity_counts"]
    if totals is None:
        return "Model severity counts are unavailable."
    return "Model severity counts: " + ", ".join(f"{totals[name]} {name}" for name in RANKS) + "."
