"""The operator's local list of trusted submitters, which automatic reviews and agent loops check.

REVIEW_TRUSTED_SUBMITTERS is a comma-separated list of login:numeric-id@installation entries, for
example ``octocat:583231@github.com,jdoe:12@git.example.com:8443/gitlab``. The installation is the
forge's base URL without its scheme: the host in lowercase, a port other than 443, and any path
prefix the forge is served under. An account ID means something only on its own installation, so
an entry applies only to projects whose URL has the same base. The numeric ID is what is checked;
the login is for people reading the list and for tools that only know a login. The
process environment wins;
otherwise the variable is read from the file named by REVIEW_TRUSTED_FILE (an absolute path), or
from the .env file at the root of a source checkout. The list is operator-side: it is never part
of the repository tree.

An absent list leaves behaviour as it was. A list that is configured but cannot be used (an
unreadable file, a malformed entry) trusts nobody: a failure can only narrow what automation does,
never widen it. The problem is logged once each time it appears, without the entries.

The list is read again on every check, so an edit to the file, or a mounted Secret that Kubernetes
updates, takes effect at the next poll without a restart.

Only the standard library is used, so ci/trusted.py can load this module without the package's
dependencies.
"""
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

NAME = "REVIEW_TRUSTED_SUBMITTERS"
FILE = "REVIEW_TRUSTED_FILE"
# The accounts agent loops run under (AGENTS.md): their /admit never admits, and what they write is data.
# Read from the environment or the list's own file, the same fail-closed way as the list.
LOOPS = "REVIEW_LOOP_ACCOUNTS"
# The .env of a source checkout: src/cursor_pr/trusted.py -> the repository root. An installed
# package has no such file beside it, and the current directory, which may be a reviewed checkout,
# is never read.
DEFAULT_FILE = Path(__file__).resolve().parents[2] / ".env"
# A forge installation as an entry names it: a lowercase DNS name, a port other than the default,
# and a path prefix of plain segments.
HOST = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
INSTALLATION = rf"{HOST}(?::[1-9][0-9]{{0,4}})?(?:/[A-Za-z0-9._~-]+)*"
LOGIN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}"
ENTRY = re.compile(rf"({LOGIN}):([1-9][0-9]{{0,18}})@({INSTALLATION})")
ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")
# A .env larger than this is not a list someone keeps by hand.
MAX_FILE_BYTES = 1 << 20

log = logging.getLogger(__name__)
# The problem last logged, so it is logged once while it lasts and again if it comes back.
_reported = {"last": None}


class TrustError(ValueError):
    """The trusted list is configured but cannot be used. The message never quotes an entry."""


@dataclass(frozen=True)
class Submitter:
    installation: str
    login: str
    id: int


def installation(url):
    """The installation key of a forge base URL: host[:port][/path prefix], as entries write it.

    The host is lowercased, the default HTTPS port dropped and the path kept as it is, without a
    trailing slash. Two forges on one host, told apart by port or by path, are two installations."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return ""
    if not host:
        return ""
    return host + ("" if port in (None, 443) else f":{port}") + parts.path.rstrip("/")


def project_installation(project):
    """The installation a project's URL belongs to: its URL less the owner/project slug."""
    return installation(project.url.removesuffix("/" + project.slug))


def parse(value, name=NAME):
    """The entries of a REVIEW_TRUSTED_SUBMITTERS (or REVIEW_LOOP_ACCOUNTS) value, or TrustError for the
    first malformed one."""
    entries = []
    for position, item in enumerate(value.split(","), 1):
        item = item.strip()
        if "@" not in item and item.count(":") == 2:
            raise TrustError(f"{name} entry {position} is in the older host:login:id form: "
                             "write login:numeric-id@installation, such as login:123@github.com")
        match = ENTRY.fullmatch(item)
        if not match or not int(match[2]) < 2**63:
            raise TrustError(f"{name} entry {position} is not login:numeric-id@installation "
                             "with a lowercase host and no default port")
        if match[3].split("/", 1)[0].endswith(":443") or match[3] != installation("https://" + match[3]):
            raise TrustError(f"{name} entry {position} names its installation in a form other than "
                             "host[:port][/path], with no default port and no trailing slash")
        if re.split(r"[:/]", match[3], maxsplit=1)[0] in ("github", "gitlab"):
            raise TrustError(f"{name} entry {position} names a forge, not its installation: "
                             "write its host, such as login:123@github.com")
        entries.append(Submitter(match[3], match[1], int(match[2])))
    ids = [(entry.installation, entry.id) for entry in entries]
    if len(set(ids)) != len(ids):
        raise TrustError(f"{name} lists one account more than once")
    return frozenset(entries)


def dotenv_value(text, name=NAME):
    """The value of `name` (the list's variable by default) assigned in .env text, or None when it
    assigns none.

    Other lines are left alone: the file may hold other settings. Only this variable's own line is
    read strictly."""
    found = None
    # Lines end at a newline only, as Compose and the shell read them, not at every Unicode separator.
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.strip()
        match = ASSIGNMENT.fullmatch(line)
        if not match or match[1] != name:
            # A line that mentions the variable but does not assign it plainly is a mistake in the list.
            word = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)", line)
            if word and word[1] == name:
                raise TrustError(f"{name} in the trusted file is not a NAME=value line")
            continue
        if found is not None:
            raise TrustError(f"{name} is assigned more than once in the trusted file")
        value = match[2].strip()
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                raise TrustError(f"{name} in the trusted file has unbalanced quotes")
            value = value[1:-1]
        elif "#" in value or any(c in value for c in "'\"\\$`"):
            raise TrustError(f"{name} in the trusted file holds characters a list never has")
        found = value
    return found


# The key under which pinned() keeps one read of the list for several answers.
_PINNED = object()


def pinned(environ=None):
    """One read of the list, as an environment for the functions here: answers derived from it
    agree with each other even when the file changes meanwhile."""
    try:
        return {_PINNED: (source(environ), None)}
    except TrustError as err:
        return {_PINNED: (None, err)}


def source(environ=None):
    """The list's raw value, or None when no list is configured. TrustError when one cannot be read."""
    environ = os.environ if environ is None else environ
    if type(environ) is dict and _PINNED in environ:  # os.environ takes string keys only
        value, error = environ[_PINNED]
        if error is not None:
            raise error
        return value
    if NAME in environ and FILE in environ:
        # Two lists, one of which would silently shadow the other's edits.
        raise TrustError(f"both {NAME} and {FILE} are set; set one")
    if NAME in environ:
        return environ[NAME]
    named = environ.get(FILE)
    text = _file_text(environ)
    if text is None:
        return None
    value = dotenv_value(text)
    if value is None and named is not None:
        # A file named for the list that holds none is a mistake, not an absent list.
        raise TrustError(f"the file {FILE} names does not set {NAME}")
    return value


# The key under which settings() keeps one read of the list's file for both settings.
_TEXT = object()


def _file_text(environ):
    """The text of the list's file (FILE, or the checkout's .env), or None when the default file is absent."""
    if type(environ) is dict and _TEXT in environ:  # os.environ takes string keys only
        return environ[_TEXT]
    named = environ.get(FILE)
    if named is not None and not Path(named).is_absolute():
        raise TrustError(f"{FILE} must be an absolute path")
    path = Path(named) if named is not None else DEFAULT_FILE
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        if named is not None:
            raise TrustError(f"{FILE} names a file that does not exist") from None
        return None
    except OSError as err:
        raise TrustError(f"the trusted file cannot be read ({type(err).__name__})") from None
    if len(data) > MAX_FILE_BYTES:
        raise TrustError("the trusted file is larger than 1 MiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise TrustError("the trusted file is not UTF-8") from None


def loop_accounts(environ=None):
    """The accounts agent loops run under, from where the list comes from: the environment when the list
    is there, else the list's file. An empty set when none are named; TrustError when the setting cannot
    be used, or when the environment sets it beside a list read from a file (one would shadow the other's
    edits, as for the list itself). Read for ci/trusted.py."""
    environ = os.environ if environ is None else environ
    if NAME in environ:
        value = environ.get(LOOPS)
    elif LOOPS in environ:
        raise TrustError(f"{LOOPS} is set in the environment but the list is read from a file; set it there")
    else:
        text = _file_text(environ)
        value = None if text is None else dotenv_value(text, LOOPS)
    if value is None:
        return frozenset()
    if not value.strip():
        raise TrustError(f"{LOOPS} is empty")
    return parse(value, LOOPS)


def settings(environ=None):
    """The trusted submitters (as load()) and the loop accounts (as loop_accounts()) from one read of
    the list's file, so an operator replacing the file between two reads cannot mix an old list with new
    loop accounts. TrustError as either function raises it."""
    environ = os.environ if environ is None else environ
    one = dict(environ)
    if NAME not in environ:  # both come from the file: read it once
        one[_TEXT] = _file_text(environ)
    entries = load(one)
    # Without a list nothing is decided: say that, not what the loop accounts setting lacks.
    return entries, frozenset() if entries is None else loop_accounts(one)


def load(environ=None):
    """The trusted submitters, None when no list is configured, or TrustError."""
    value = source(environ)
    if value is None:
        return None
    if not value.strip():
        raise TrustError(f"{NAME} is empty")
    return parse(value)


def submitters(environ=None):
    """The trusted submitters, or None when no list is configured. A list that cannot be used is
    logged once and trusts nobody."""
    try:
        entries = load(environ)
    except TrustError as err:
        _observed()  # a list that is set but unusable is configured too
        message = f"{err}; nobody is trusted for automatic reviews until it is fixed"
        if _reported["last"] != message:
            _reported["last"] = message
            log.error("%s", message)
        return frozenset()
    if _reported["last"] is not None:
        _reported["last"] = None
        log.warning("%s can be used again" if entries is not None else "%s is no longer configured", NAME)
    if entries is not None:
        _observed()
    return entries


def ids(installation_key, environ=None):
    """The trusted numeric account IDs on one forge installation, or None when no list is configured."""
    entries = submitters(environ)
    return None if entries is None else frozenset(
        e.id for e in entries if installation_key and e.installation == installation_key)


def automatic_contributors(project, environ=None):
    """The authors whose changes this project reviews automatically.

    The project's own contributors list, narrowed to the trusted list when one is configured. A
    project that lists no contributors takes the trusted list of its installation; with neither,
    nobody."""
    listed = project.auto_review.contributors
    trusted = ids(project_installation(project), environ)
    if trusted is None:
        return listed or frozenset()
    return trusted if listed is None else listed & trusted


# Why a project's automatic reviews are paused, as a fixed sentence a comment may carry: never a host.
PAUSES = {
    "no-list": "the project lists no contributors and no trusted list is configured",
    "unusable": "the trusted list cannot be used",
    "no-entry": "the trusted list has no entry for this project's forge",
    "no-contributor": "none of the project's contributors is on the trusted list",
}
# How often a pause that lasts is logged again.
PAUSE_LOG_SECONDS = 3600
_paused = {}


def pause(project, environ=None):
    """The PAUSES key of why this automatic project reviews nobody, or None when it is not paused.

    A paused project still polls and answers manual requests; only its automatic reviews wait."""
    policy = project.auto_review
    if policy.mode == "manual" or not policy.target_branches:
        return None
    entries = submitters(environ)
    if entries is None:
        return "no-list" if policy.contributors is None else None
    if not entries:
        return "unusable"
    if not ids(project_installation(project), environ):
        return "no-entry"
    return None if automatic_contributors(project, environ) else "no-contributor"


def warn_paused(projects, environ=None, *, now=None):
    """Log once for each project whose automatic reviews are paused, again when the reason changes or
    every PAUSE_LOG_SECONDS while it lasts, and once when they resume. Called at startup and each cycle."""
    now = time.monotonic() if now is None else now
    for key, project in projects.items():
        reason = pause(project, environ)
        last = _paused.get(key)
        if reason is None:
            if last is not None:
                del _paused[key]
                log.warning("Automatic reviews of %s resumed", key)
            continue
        if last is None or last[0] != reason or now - last[1] >= PAUSE_LOG_SECONDS:
            _paused[key] = (reason, now)
            detail = f" ({project_installation(project)})" if reason in ("no-entry", "no-contributor") else ""
            log.warning("Automatic reviews of %s are paused: %s%s; manual reviews still work",
                        key, PAUSES[reason], detail)


# Where the poller notes that it ran with a trusted list, to say so when one is gone at a later start.
MARKER = "trusted-list-configured"
# The marker to write when a trust query first sees a list, set at a poller start that had none.
_armed = {"marker": None}


def _observed():
    """A trust query saw a configured list: record it once, for the next start. Never raises."""
    marker, _armed["marker"] = _armed["marker"], None
    if marker is not None:
        try:
            marker.touch()
        except OSError:
            pass  # said at startup if the state directory cannot be written


def note_configuration(state, environ=None):
    """At poller startup: remember that a list is configured, and warn when one was before and is not
    now. Dropping the Compose or Kubernetes opt-in removes the filter, so it should not pass unnoticed."""
    marker = Path(state) / MARKER
    configured = pinned(environ)[_PINNED] != (None, None)
    # Until a list is seen, the first trust query that sees one records it (an eligibility check can
    # apply a list that appeared after a cycle began).
    _armed["marker"] = None if configured else marker
    try:
        if configured:
            marker.touch()
        elif marker.exists():
            log.warning("%s was configured at an earlier start and is not now: automatic reviews are no "
                        "longer filtered by it. If that is intended, nothing else is needed; this is said once", NAME)
            marker.unlink()
    except OSError:
        log.warning("Could not record whether %s is configured", NAME)


def remember_configuration(state, environ=None):
    """Each poll cycle: a list that appeared since startup is applied from now on, so remember it for the
    next start too. Never warns: a list gone while running is noted at the next start. Once the marker
    exists this is one stat. Until then it reads the list once per cycle, as the cycle's own trust
    queries already do."""
    marker = Path(state) / MARKER
    try:
        if not marker.exists() and pinned(environ)[_PINNED] != (None, None):
            marker.touch()
    except OSError:
        pass  # said at startup if it fails there; a cycle is not the place to repeat it
