"""Name why a review could not finish, in a few fixed categories, from evidence the tool already has.

A category is chosen only on clear evidence: an exit, a status code or a provider message that says
what happened. Anything else is `internal`. The category alone reaches a pull request, in the fixed
words of `PLAIN`; the raw detail goes only to the operator's log and the JSON report, redacted.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx

from . import monthly_budget
from .source import OPAQUE, SECRET_SHAPES, ReviewError

FORGE_UNREACHABLE = "forge-unreachable"
FORGE_AUTH = "forge-auth"
PROVIDER_UNREACHABLE = "provider-unreachable"
PROVIDER_AUTH = "provider-auth"
PROVIDER_QUOTA = "provider-quota"
PROVIDER_RATE_LIMITED = "provider-rate-limited"
PROVIDER_TIMEOUT = "provider-timeout"
MONTHLY_ALLOWANCE = "monthly-allowance"
REPOSITORY_UNAVAILABLE = "repository-unavailable"
INTERNAL = "internal"

# What a pull request is told. Fixed sentences only: never a host, account, token or error text.
PLAIN = {
    FORGE_UNREACHABLE: "Assay PR Agent could not contact the repository host.",
    FORGE_AUTH: "The repository host refused Assay PR Agent's credentials or permissions; "
                "an operator needs to check its access.",
    PROVIDER_UNREACHABLE: "Assay PR Agent could not contact the model provider.",
    PROVIDER_AUTH: "The model provider sign-in or API key is missing, expired or invalid; "
                   "an operator needs to sign in again.",
    PROVIDER_QUOTA: "The model provider reports this account is out of credits or over its usage limit.",
    PROVIDER_RATE_LIMITED: "The model provider is rate limiting this account; try again later.",
    PROVIDER_TIMEOUT: "The model provider did not answer within the time limit.",
    MONTHLY_ALLOWANCE: "This deployment's monthly model allowance is used up.",
    REPOSITORY_UNAVAILABLE: "Assay PR Agent could not fetch the repository's code.",
    INTERNAL: None,
}
CATEGORIES = tuple(PLAIN)
# Categories about the model provider: their log line names the provider, the others the forge.
PROVIDER = frozenset({PROVIDER_UNREACHABLE, PROVIDER_AUTH, PROVIDER_QUOTA, PROVIDER_RATE_LIMITED,
                      PROVIDER_TIMEOUT, MONTHLY_ALLOWANCE})

# Why each failed comment request failed, as one category: the poller's notice names it. The child
# that settles the request writes it; the detail is never stored here.
SCHEMA = ("CREATE TABLE IF NOT EXISTS request_failures (project TEXT NOT NULL, number INTEGER NOT NULL, "
          "comment INTEGER NOT NULL, category TEXT NOT NULL, PRIMARY KEY(project, number, comment))")

DETAIL_CHARS = 800
# Provider keys and generic secret assignments, beside the forge token shapes the forge helper's diagnostics are cleaned of.
EXTRA_SHAPES = tuple(map(re.compile, (
    r"\bsk-[A-Za-z0-9_-]{16,}", r"\bkey_[A-Za-z0-9]{16,}\b", r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}",
    r"(?i)\b(?:api[_-]?key|token|password|secret|private-token)\b([\"']?\s*[:=]\s*[\"']?)[^\s\"',;]{6,}")))


def redact(text, limit=DETAIL_CHARS):
    """One bounded line of diagnostic text with credential shapes removed."""
    kept = []
    for line in str(text).splitlines():
        line = line.strip()
        if not line or OPAQUE.search(line):
            continue
        for shape in (*SECRET_SHAPES, *EXTRA_SHAPES):
            line = shape.sub("<redacted>", line)
        kept.append(line)
    return " | ".join(kept)[:limit]


def status(text, codes, *, after_colon=False):
    """Whether `text` reports one of the HTTP status `codes` as a status, not as some other number.

    A number is a status when a word says so (`status 429`, `HTTP 503`, `Error: 401`) or a reason phrase
    follows it. `after_colon` also takes one right after `: `, the form of the forge helper's API errors
    (`GET <url>: 401 Bad credentials`); provider text is not read that way (`max_tokens: 500`)."""
    alternatives = "|".join(map(str, codes))
    colon = r"|:\s" if after_colon else ""
    return re.search(rf"(?:\b(?:status|code|http|error)[\"'\s:=_-]{{0,12}}{colon})(?:{alternatives})\b"
                     rf"|\b(?:{alternatives})\s+(?:unauthorized|forbidden|too many requests|internal server error"
                     rf"|bad gateway|service unavailable|gateway timeout)", text) is not None


def any_of(text, markers):
    return any(marker in text for marker in markers)


QUOTA = ("credit balance", "out of credits", "insufficient credits", "insufficient_quota", "exceeded your current quota",
         "quota exceeded", "usage limit", "spending limit", "spend limit", "billing", "payment required",
         "purchase more credits", "plan limit")
RATE = ("rate limit", "rate_limit", "rate limited", "too many requests")
AUTH = ("not logged in", "unauthenticated", "authentication_error", "authentication required", "authentication failed",
        "invalid api key", "invalid x-api-key", "invalid_api_key", "incorrect api key", "api key is invalid",
        "unauthorized", "please log in", "please login", "log in again", "login again", "/login", "sign in again",
        "token has expired", "token expired", "session expired", "invalid bearer token")
UNREACHABLE = ("could not resolve host", "name resolution", "getaddrinfo", "enotfound", "no such host",
               "econnrefused", "econnreset", "connection refused", "connection reset", "connection error",
               "connection closed", "network error", "network is unreachable", "failed to connect", "unable to connect",
               "error sending request", "timed out", "etimedout", "socket hang up", "fetch failed", "tls handshake",
               "certificate verify failed", "x509:", "service unavailable", "bad gateway", "gateway timeout",
               "overloaded", "stream disconnected", "dial tcp", "i/o timeout", "deadline exceeded",
               "client.timeout exceeded")


def provider_evidence(backend, stdout, stderr):
    """The error text of a provider CLI that exited non-zero: its stderr and the error its output reports.

    Only error fields are read from structured output, and unstructured output is not read at all, so
    a partial answer about, say, billing code is never taken for a billing error.
    """
    parts = [stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr or "")]
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else str(stdout or "")
    for raw in (text.splitlines() if backend == "codex" else [text]):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            # Not a structured event: it may be part of the model's answer, which is never read as an error.
            continue
        if not isinstance(event, dict):
            continue
        if backend == "codex":
            error = event.get("error")
            message = (event.get("message") if event.get("type") == "error" else
                       error.get("message") if event.get("type") == "turn.failed" and isinstance(error, dict) else None)
        elif event.get("is_error") is True or event.get("subtype") not in (None, "success"):
            message = " ".join(str(event[key]) for key in ("subtype", "result", "error") if event.get(key))
        else:
            message = None
        if isinstance(message, str) and message:
            parts.append(message)
    # Redacted before it is cut, so no cut leaves a credential too short to be recognised.
    return "\n".join(redact(part, 4000) for part in parts if part.strip())


def provider_category(output):
    """The category of a provider CLI that exited non-zero, from its error output (stderr and stdout)."""
    text = (output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)).lower()
    if any_of(text, QUOTA) or status(text, (402,)):
        return PROVIDER_QUOTA
    if any_of(text, RATE) or status(text, (429,)):
        return PROVIDER_RATE_LIMITED
    if any_of(text, AUTH) or status(text, (401, 403)):
        return PROVIDER_AUTH
    if any_of(text, UNREACHABLE) or status(text, (500, 502, 503, 504, 529)):
        return PROVIDER_UNREACHABLE
    return INTERNAL


FORGE_AUTH_MARKERS = ("bad credentials", "unauthorized", "forbidden", "resource not accessible",
                      "requires authentication", "insufficient_scope", "token is expired", "token expired",
                      "invalid token", "revoked")
GIT_FETCH = re.compile(r"^git(?:-sync)?\s+(?:fetch|clone|ls-remote|pull|remote)\b|^git-sync\b")


def forge_category(text):
    """The category of a failed forge read or write, from the helper's or the API's error text."""
    text = text.lower()
    if any_of(text, RATE):
        return INTERNAL  # A forge rate limit is neither unreachable nor a refusal of the credential.
    if any_of(text, UNREACHABLE) or status(text, (500, 502, 503, 504), after_colon=True):
        return FORGE_UNREACHABLE
    if any_of(text, FORGE_AUTH_MARKERS) or status(text, (401, 403), after_colon=True):
        return FORGE_AUTH
    return INTERNAL


def command_name(cmd):
    first = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(cmd or "").split(" ", 1)[0]
    return Path(str(first)).name


def classify(err):
    """(category, detail) for an exception that ended a review, a forge read or a repository sync."""
    category = getattr(err, "category", None)
    if category in PLAIN:
        return category, redact(getattr(err, "detail", None) or err)
    if isinstance(err, monthly_budget.Denied):
        return MONTHLY_ALLOWANCE, redact(err)
    if isinstance(err, httpx.HTTPStatusError):
        code = err.response.status_code
        detail = f"HTTP {code}"  # httpx's text quotes the request URL.
        headers = err.response.headers
        # GitHub's secondary rate limit is a 403 with a retry-after and quota left: a limit, not a refusal.
        limited = "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"
        if code in (401, 403) and not limited:
            return FORGE_AUTH, detail
        return (FORGE_UNREACHABLE if code >= 500 else INTERNAL), detail
    if isinstance(err, httpx.TransportError):
        return FORGE_UNREACHABLE, redact(f"{type(err).__name__}: {err}")
    if isinstance(err, subprocess.TimeoutExpired):
        name = command_name(err.cmd)
        detail = f"{name} exceeded its {err.timeout}-second limit"
        if name == "pr-agent-forge":
            return FORGE_UNREACHABLE, detail
        if name == "git-sync":
            return REPOSITORY_UNAVAILABLE, detail
        return INTERNAL, detail
    if isinstance(err, subprocess.CalledProcessError):
        name = command_name(err.cmd)
        detail = f"{name} exited {err.returncode}"
        return (REPOSITORY_UNAVAILABLE if name == "git-sync" else INTERNAL), detail
    text = str(err)
    if isinstance(err, ReviewError):
        if text.startswith("pr-agent-forge "):
            return forge_category(text), redact(text)
        if GIT_FETCH.match(text) or text == "Automatic review target could not be fetched":
            return REPOSITORY_UNAVAILABLE, redact(text)
        if text.startswith("git ") and any_of(text.lower(), ("could not resolve host", "unable to access",
                                                              "could not read from remote")):
            return REPOSITORY_UNAVAILABLE, redact(text)
    return INTERNAL, redact(f"{type(err).__name__}: {text}" if text else type(err).__name__)


def first(current, new):
    """The failure that stands for a review whose passes failed one after another: the first named one.
    A later pass, refused for another reason once the review had already failed, does not replace it.
    A pass the monthly allowance only skipped gives way to a provider failure that came after it."""
    if current is None or current[0] == INTERNAL:
        return new
    if current[0] == MONTHLY_ALLOWANCE and new[0] not in (INTERNAL, MONTHLY_ALLOWANCE):
        return new
    return current


def record(category, detail):
    """The JSON report's `failure` field."""
    return {"category": category if category in PLAIN else INTERNAL, "detail": redact(detail)}


def sentence(category):
    """The fixed words a pull request is given for `category`, or None when it gets the generic text."""
    return PLAIN.get(category)


def cause(report):
    """The words a model-unavailable comment adds for its failure: a space and the category's sentence,
    or nothing. The monthly allowance has a line of its own in each comment, so it adds nothing here."""
    failure = report.get("failure")
    category = failure.get("category") if isinstance(failure, dict) else None
    words = sentence(category) if category != MONTHLY_ALLOWANCE else None
    return " " + words if words else ""


def line(category, *, provider=None, forge=None, change=None, detail=""):
    """The one greppable console line for a failed review."""
    who = provider if category in PROVIDER else forge
    project, _, number = (change or "").rpartition("#")
    where = f"project={project} change=#{number}" if project and number else f"project={change or 'local'}"
    return (f"review failed: {category}" + (f" ({who})" if who else "") + f" {where}: "
            + (redact(detail) or "no detail"))


def report(category, logger=None, **options):
    """Say the line: on a logger's warning level, or on stderr, which a review child shares with its poller.

    Best effort: a stderr nobody reads any more, or a value it cannot format, never changes what the
    review does next."""
    try:
        text = line(category, **options)
        if logger is not None:
            logger.warning("%s", text)
        else:
            print("cursor-review: " + text, file=sys.stderr, flush=True)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


class Throttle:
    """At most one log line per key and category in each period. A new category, or a failure after
    the key recovered, is said at once."""

    def __init__(self, seconds=900, clock=time.monotonic):
        self.seconds = seconds
        self.clock = clock
        self.said = {}

    def __call__(self, key, category):
        now = self.clock()
        last = self.said.get(key)
        if last is not None and last[0] == category and now - last[1] < self.seconds:
            return False
        self.said[key] = category, now
        return True

    def recovered(self, key):
        """The key worked again: its next failure is said at once."""
        self.said.pop(key, None)
