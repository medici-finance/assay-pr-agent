"""Name why a review could not finish, in a few fixed categories, from evidence the tool already has.

A category is chosen only on clear evidence: an exit, a status code or a provider message that says
what happened. Anything else is `internal`. The category alone reaches a pull request, in the fixed
words of `PLAIN`.

The detail that goes to the operator's log and the JSON report is built from an allowlist, never
from the text a provider CLI, the forge helper or a library printed: the command or provider name,
the exit code, the HTTP status, the error's class, a provider's machine error code when it is a short
plain token, and a fixed phrase for what matched. Raw output can carry credentials of any shape (a
proxy's Basic authorization, a URL with userinfo), so it is read to classify and then dropped.
"""
import errno
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

from . import monthly_budget
from .source import ReviewError

FORGE_UNREACHABLE = "forge-unreachable"
FORGE_AUTH = "forge-auth"
FORGE_RATE_LIMITED = "forge-rate-limited"
PROVIDER_UNREACHABLE = "provider-unreachable"
PROVIDER_AUTH = "provider-auth"
PROVIDER_QUOTA = "provider-quota"
PROVIDER_RATE_LIMITED = "provider-rate-limited"
PROVIDER_TIMEOUT = "provider-timeout"
MONTHLY_ALLOWANCE = "monthly-allowance"
REPOSITORY_UNAVAILABLE = "repository-unavailable"
PERSONAL_DATA = "personal-data"
INTERNAL = "internal"

# What a pull request is told. Fixed sentences only: never a host, account, token or error text.
PLAIN = {
    FORGE_UNREACHABLE: "Assay PR Agent could not contact the repository host.",
    FORGE_AUTH: "The repository host refused Assay PR Agent's credentials or permissions; "
                "an operator needs to check its access.",
    FORGE_RATE_LIMITED: "The repository host is rate limiting the reviewer; try again later.",
    PROVIDER_UNREACHABLE: "Assay PR Agent could not contact the model provider.",
    PROVIDER_AUTH: "The model provider sign-in or API key is missing, expired or invalid; "
                   "an operator needs to sign in again.",
    PROVIDER_QUOTA: "The model provider reports this account is out of credits or over its usage limit.",
    PROVIDER_RATE_LIMITED: "The model provider is rate limiting this account; try again later.",
    PROVIDER_TIMEOUT: "The model provider did not answer within the time limit.",
    MONTHLY_ALLOWANCE: "This deployment's monthly model allowance is used up.",
    REPOSITORY_UNAVAILABLE: "Assay PR Agent could not fetch the repository's code.",
    PERSONAL_DATA: "The review held text shaped like personal data, such as an e-mail address or a telephone "
                   "number, which Assay PR Agent does not publish.",
    INTERNAL: None,
}
CATEGORIES = tuple(PLAIN)
# Categories about the model provider: their log line names the provider, the others the forge.
PROVIDER = frozenset({PROVIDER_UNREACHABLE, PROVIDER_AUTH, PROVIDER_QUOTA, PROVIDER_RATE_LIMITED,
                      PROVIDER_TIMEOUT, MONTHLY_ALLOWANCE})

# Why each failed comment request failed, as one category: the poller's notice names it. The child
# that settles the request writes it; the detail is never stored here. `attempt` is the request's
# attempt count when it was written: a category is read only for the attempt that wrote it, so no
# cleanup is needed when a request starts again, and none can hold up that start.
SCHEMA = ("CREATE TABLE IF NOT EXISTS request_failures (project TEXT NOT NULL, number INTEGER NOT NULL, "
          "comment INTEGER NOT NULL, category TEXT NOT NULL, attempt INTEGER, PRIMARY KEY(project, number, comment))")


def ensure_schema(db):
    """The table, with `attempt` added to one an earlier version created. Its rows have none, and so
    are never read: their attempt cannot be shown to be the current one."""
    db.execute(SCHEMA)
    if "attempt" not in {row[1] for row in db.execute("PRAGMA table_info(request_failures)")}:
        try:
            db.execute("ALTER TABLE request_failures ADD COLUMN attempt INTEGER")
        except sqlite3.OperationalError:
            # Another process added it between the check and here: only its absence is an error.
            if "attempt" not in {row[1] for row in db.execute("PRAGMA table_info(request_failures)")}:
                raise

DETAIL_CHARS = 300
# A provider's own machine error code, or a command's name, is kept only when it is a token like this.
TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def token(value):
    return value if isinstance(value, str) and TOKEN.fullmatch(value) else None


def joined(*parts):
    """One detail from allowlisted parts."""
    return "; ".join(part for part in parts if part)[:DETAIL_CHARS]


def status(text, codes, *, after_colon=False):
    return status_code(text, codes, after_colon=after_colon) is not None


def status_code(text, codes, *, after_colon=False):
    """Whether `text` reports one of the HTTP status `codes` as a status, not as some other number.

    A number is a status when a word says so (`status 429`, `HTTP 503`, `Error: 401`) or a reason phrase
    follows it. `after_colon` also takes one right after `: `, the form of the forge helper's API errors
    (`GET <url>: 401 Bad credentials`); provider text is not read that way (`max_tokens: 500`)."""
    alternatives = "|".join(map(str, codes))
    colon = r"|:\s" if after_colon else ""
    found = re.search(rf"(?:\b(?:status|code|http|error)[\"'\s:=_-]{{0,12}}{colon})({alternatives})\b"
                      rf"|\b({alternatives})\s+(?:unauthorized|forbidden|too many requests|internal server error"
                      rf"|bad gateway|service unavailable|gateway timeout)", text)
    return (found.group(1) or found.group(2)) if found else None


def any_of(text, markers):
    return any(marker in text for marker in markers)


QUOTA = ("credit balance", "out of credits", "insufficient credits", "insufficient_quota", "exceeded your current quota",
         "quota exceeded", "usage limit", "spending limit", "spend limit", "payment required",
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
    failed = []  # Codex's fatal `turn.failed` message: when there is one, retry notices before it are noise.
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
            if event.get("type") == "turn.failed" and isinstance(error, dict) and isinstance(error.get("message"), str):
                failed.append(error["message"])
            message = event.get("message") if event.get("type") == "error" else None
        elif event.get("is_error") is True or event.get("subtype") not in (None, "success"):
            message = " ".join(str(event[key]) for key in ("subtype", "result", "error") if event.get(key))
        else:
            message = None
        if isinstance(message, str) and message:
            parts.append(message)
    if failed:
        parts = failed
    # Read to classify only: none of it is kept.
    return "\n".join(part[:4000] for part in parts if part.strip())


# Every 5xx answer, as the direct HTTP path reads it: the service is there but cannot serve.
SERVER_ERRORS = tuple(range(500, 600))
PROVIDER_GROUPS = (
    (PROVIDER_QUOTA, QUOTA, (402,), "usage-limit message"),
    (PROVIDER_RATE_LIMITED, RATE, (429,), "rate-limit message"),
    # A 401 only: a provider's 403 is a refused permission with a valid key (a model the key may not use),
    # which signing in again does not fix.
    (PROVIDER_AUTH, AUTH, (401,), "authentication message"),
    (PROVIDER_UNREACHABLE, UNREACHABLE, SERVER_ERRORS, "network or service error message"),
)


def matched(text, groups, *, after_colon=False):
    """(category, fixed phrase for what matched) for error text, or (INTERNAL, None)."""
    text = (text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)).lower()
    for category, markers, codes, phrase in groups:
        if any_of(text, markers):
            return category, phrase
        if code := status_code(text, codes, after_colon=after_colon):
            return category, f"HTTP {code}"
    return INTERNAL, None


def provider_match(output):
    return matched(output, PROVIDER_GROUPS)


def provider_category(output):
    """The category of a provider CLI that exited non-zero, from its error output (stderr and stdout)."""
    return provider_match(output)[0]


# The machine error codes the providers document. A code is named in a detail only when it is one of these:
# anything else in a code field, which could as well be a token or a key, is "unrecognized code".
MACHINE_CODES = frozenset({
    # Anthropic API error types, which Claude Code passes through.
    "invalid_request_error", "authentication_error", "permission_error", "not_found_error", "request_too_large",
    "rate_limit_error", "api_error", "overloaded_error", "billing_error",
    # Claude Code's own result subtypes for a run that stopped.
    "error_max_turns", "error_during_execution",
    # OpenAI API error codes, which Codex passes through.
    "insufficient_quota", "rate_limit_exceeded", "invalid_api_key", "model_not_found", "context_length_exceeded",
    "server_error",
})
UNRECOGNIZED = "unrecognized code"
# What a documented code says on its own: a provider's structured code is the clearest evidence there is,
# also when its message names nothing. The others (a refused permission, a request too large, a model
# not found) are not operational failures this list names, so their category comes from the text.
CODE_CATEGORIES = {
    "insufficient_quota": PROVIDER_QUOTA, "billing_error": PROVIDER_QUOTA,
    "rate_limit_error": PROVIDER_RATE_LIMITED, "rate_limit_exceeded": PROVIDER_RATE_LIMITED,
    "authentication_error": PROVIDER_AUTH, "invalid_api_key": PROVIDER_AUTH,
    "overloaded_error": PROVIDER_UNREACHABLE, "server_error": PROVIDER_UNREACHABLE, "api_error": PROVIDER_UNREACHABLE,
}
# Only as a value of a `type` or `code` key in the error text, so a code merely mentioned in prose is no evidence.
MACHINE = re.compile(r"[\"'](?:type|code)[\"']\s*:\s*[\"'](" + "|".join(sorted(MACHINE_CODES)) + r")[\"']")


def known_code(value):
    """`value` when it is a documented machine code; a fixed phrase for any other present value."""
    if not isinstance(value, str) or not value or value in ("error", "success"):
        return None
    return value if value in MACHINE_CODES else UNRECOGNIZED


def provider_failure(backend, stdout, stderr):
    """(category, fixed phrase or None, code or None) for a provider CLI that exited non-zero.

    A documented code that names a category decides it; otherwise the error text does."""
    code = provider_code(backend, stdout, stderr)
    if code in CODE_CATEGORIES:
        return CODE_CATEGORIES[code], None, code
    category, phrase = provider_match(provider_evidence(backend, stdout, stderr))
    return category, phrase, code


def provider_code(backend, stdout, stderr=b""):
    """The provider's own machine error code, when it is one the providers document."""
    text = "\n".join(part.decode("utf-8", "replace") if isinstance(part, bytes) else str(part or "")
                     for part in (stderr, stdout))
    unrecognized = None
    found = []
    lines = text.splitlines()
    if backend == "codex":
        # As with the category: the fatal `turn.failed` event names the failure, not a retry before it.
        fatal = [raw for raw in lines if '"turn.failed"' in raw]
        lines = fatal or lines
    for raw in lines:
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            event = None
        # Only an error event's own error object: any other event can carry a transcript, the code under
        # review among it, and a code found there is no evidence of why the call failed.
        if isinstance(event, dict) and (event.get("type") in ("error", "turn.failed") or event.get("is_error") is True):
            error = event.get("error")
            values = [error.get("code"), error.get("type")] if isinstance(error, dict) else []
            if backend == "claude" and event.get("is_error") is True:
                values.append(event.get("subtype"))
            codes = []
            for value in values:
                code = known_code(value)
                if code == UNRECOGNIZED:
                    unrecognized = code
                elif code:
                    codes.append(code)
            if codes:
                # The last error event is the one the run ended on; an earlier one was a retry.
                found = codes
    # Only without an error event's own code, documented codes named inside the error text, such as
    # Claude's `{"type":"authentication_error"}`: a code in the text may be a retry's, not the failure's.
    found = found or MACHINE.findall(provider_evidence(backend, stdout, stderr))
    # Within one source, a code that names a category goes first: OpenAI puts `"type": "invalid_request_error"`
    # beside the `"code": "invalid_api_key"` that says what was wrong.
    return next((code for code in found if code in CODE_CATEGORIES), found[0] if found else unrecognized)


FORGE_AUTH_MARKERS = ("bad credentials", "unauthorized", "forbidden", "resource not accessible",
                      "requires authentication", "insufficient_scope", "token is expired", "token expired",
                      "invalid token", "revoked")
GIT_FETCH = re.compile(r"^git(?:-sync)?\s+(?:fetch|clone|ls-remote|pull)\b|^git-sync\b")


FORGE_GROUPS = (
    # A rate limit first: GitHub's secondary limit answers 403, which would otherwise read as a refusal.
    (FORGE_RATE_LIMITED, RATE + ("secondary rate limit", "abuse detection"), (429,), "rate-limit message"),
    (FORGE_UNREACHABLE, UNREACHABLE, SERVER_ERRORS, "network or service error message"),
    (FORGE_AUTH, FORGE_AUTH_MARKERS, (401, 403), "authentication message"),
)


# A URL up to the space or quote after it, leaving a trailing `:` (`GET <url>: 401`) in place.
URLS = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"']+?(?=:?(?:[\s\"']|$))", re.I)


def forge_match(text):
    # The request URL names the project, whose path may hold any word: only the rest is evidence.
    return matched(URLS.sub("<url>", str(text)), FORGE_GROUPS, after_colon=True)


def forge_category(text):
    """The category of a failed forge read or write, from the helper's or the API's error text."""
    return forge_match(text)[0]


HELPER = re.compile(r"(pr-agent-forge|git|git-sync) ([a-z][a-z-]{0,31}) exited (-?\d{1,4})\b")
# How the forge helper refuses a comment for its personal-data scan (Assay's checkComment): the rule and line only,
# as one whole line of its error output (after the exit, or after a notice it printed first), never echoed text.
PERSONAL_DATA_REFUSAL = re.compile(r"(?:exited -?\d+: | \| )comment body refused by pii\.(?:email|phone) at line \d+"
                                   r"(?= \| |$)")


def response_text(response):
    try:
        return response.text[:4000]
    except (httpx.HTTPError, RuntimeError, UnicodeError):
        return ""  # A streamed body that was not read: no evidence.


def fetch_verb(cmd):
    """The git verb of a command that reads a remote, if `cmd` is one: its options come before it."""
    words = cmd if isinstance(cmd, (list, tuple)) else ()
    return next((word for word in map(str, words) if word in ("fetch", "clone", "ls-remote", "pull")), None)


def command_name(cmd):
    first = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(cmd or "").split(" ", 1)[0]
    return Path(str(first)).name


def classify(err):
    """(category, detail) for an exception that ended a review, a forge read or a repository sync.

    The detail is built from allowlisted parts only: see the module's docstring."""
    category = getattr(err, "category", None)
    kind = type(err).__name__
    if category in PLAIN:
        detail = getattr(err, "detail", None)
        # Built by the engine from the same allowlist; without one, only the class is named.
        return category, detail[:DETAIL_CHARS] if isinstance(detail, str) and detail else kind
    if isinstance(err, monthly_budget.Exhausted):
        return MONTHLY_ALLOWANCE, "the monthly allowance refused the call"
    if isinstance(err, monthly_budget.Denied):
        # A bad setting, an unreadable ledger or a bad estimate: the allowance itself is not used up.
        text = str(err)
        return INTERNAL, text if text in monthly_budget.REFUSALS else "the monthly allowance could not be used"
    if isinstance(err, httpx.HTTPStatusError):
        response = err.response
        code = response.status_code
        headers = response.headers
        detail = f"HTTP {code}"  # httpx's text quotes the request URL; none of it is kept.
        # An exhausted quota counts only on a 403 or 429: a 401 with none left is still a refused credential.
        if code == 429 or (code == 403 and headers.get("x-ratelimit-remaining") == "0") or (
                code == 403 and ("retry-after" in headers or any_of(response_text(response).lower(),
                                                                    ("secondary rate limit", "rate limit")))):
            return FORGE_RATE_LIMITED, joined(detail, "rate-limit answer")
        if code in (401, 403):
            return FORGE_AUTH, detail
        return (FORGE_UNREACHABLE if code >= 500 else INTERNAL), detail
    if isinstance(err, httpx.TransportError):
        cause = err.__cause__ or err.__context__
        detail = kind + (f" ({type(cause).__name__})" if cause is not None else "")
        # Only these mean the host was not reached; an unsupported URL or a malformed header is a local fault.
        reached = (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ProxyError)
        return (FORGE_UNREACHABLE if isinstance(err, reached) else INTERNAL), detail
    if isinstance(err, subprocess.TimeoutExpired):
        name = token(command_name(err.cmd)) or "a command"
        fetching = name == "git" and fetch_verb(err.cmd)
        if fetching:
            return REPOSITORY_UNAVAILABLE, f"git {fetching} exceeded its time limit"
        detail = (f"{name} exceeded its {err.timeout:g}-second limit" if isinstance(err.timeout, (int, float))
                  else f"{name} exceeded its time limit")
        if name == "pr-agent-forge":
            return FORGE_UNREACHABLE, detail
        if name == "git-sync":
            return REPOSITORY_UNAVAILABLE, detail
        return INTERNAL, detail
    if isinstance(err, subprocess.CalledProcessError):
        name = token(command_name(err.cmd)) or "a command"
        fetching = name == "git" and fetch_verb(err.cmd)
        if fetching:
            return REPOSITORY_UNAVAILABLE, f"git {fetching} exited {err.returncode}"
        detail = f"{name} exited {err.returncode}"
        return (REPOSITORY_UNAVAILABLE if name == "git-sync" else INTERNAL), detail
    if isinstance(err, OSError) and isinstance(err.errno, int) and err.errno in errno.errorcode:
        return INTERNAL, f"{kind} ({errno.errorcode[err.errno]})"  # The error's symbol, never its path or text.
    text = str(err)
    if isinstance(err, ReviewError):
        if text == "Automatic review target could not be fetched":
            return REPOSITORY_UNAVAILABLE, text
        helper = HELPER.match(text)
        if helper:
            name, verb, code = helper.groups()
            command = f"{name} {verb} exited {code}"
            if name == "pr-agent-forge" and PERSONAL_DATA_REFUSAL.search(text):
                return PERSONAL_DATA, joined(command, "matched personal-data refusal")
            if name == "pr-agent-forge":
                category, phrase = forge_match(text)
                return category, joined(command, phrase and "matched " + phrase)
            fetched = GIT_FETCH.match(text) or any_of(text.lower(), ("could not resolve host", "unable to access",
                                                                     "could not read from remote"))
            return (REPOSITORY_UNAVAILABLE if fetched else INTERNAL), command
    return INTERNAL, kind


def first(current, new):
    """The failure that stands for a review whose passes failed one after another: the first named one.
    A later pass, refused for another reason once the review had already failed, does not replace it.
    A pass the monthly allowance only skipped stands only when no pass failed otherwise: a pass that ran
    and failed, for whatever reason, is what left the review without an answer."""
    if current is None:
        return new
    if current[0] == MONTHLY_ALLOWANCE and new[0] != MONTHLY_ALLOWANCE:
        return new
    if current[0] == INTERNAL and new[0] not in (INTERNAL, MONTHLY_ALLOWANCE):
        return new
    return current


def record(category, detail):
    """The JSON report's `failure` field."""
    return {"category": category if category in PLAIN else INTERNAL, "detail": str(detail or "")[:DETAIL_CHARS]}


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


def line(category, *, provider=None, forge=None, change=None, detail="", subject="review failed"):
    """The one greppable console line for a failed review; `subject` names another kind of failure
    (a publication, a repair) so that `review failed:` counts reviews only."""
    who = provider if category in PROVIDER else forge
    project, _, number = (change or "").rpartition("#")
    where = f"project={project} change=#{number}" if project and number else f"project={change or 'local'}"
    return (f"{subject}: {category}" + (f" ({who})" if who else "") + f" {where}: "
            + (str(detail or "")[:DETAIL_CHARS] or "no detail"))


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
