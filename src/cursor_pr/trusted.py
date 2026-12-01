"""The operator's local list of trusted submitters, which automatic reviews and agent loops check.

REVIEW_TRUSTED_SUBMITTERS is a comma-separated list of host:login:numeric-id entries, for example
``github.com:octocat:583231,gitlab.example.com:jdoe:12``. An account ID means something only on its
own forge host, so an entry applies only to projects on that host. The numeric ID is what is
checked; the login is for people reading the list and for tools that only know a login. The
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
from urllib.parse import urlsplit

NAME = "REVIEW_TRUSTED_SUBMITTERS"
FILE = "REVIEW_TRUSTED_FILE"
# The .env of a source checkout: src/cursor_pr/trusted.py -> the repository root. An installed
# package has no such file beside it, and the current directory, which may be a reviewed checkout,
# is never read.
DEFAULT_FILE = Path(__file__).resolve().parents[2] / ".env"
# A DNS name, lowercase. A single label (an internal GitLab called `git`, say) is allowed, except the
# bare forge names an older list used, which parse() refuses with its own message.
HOST = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
ENTRY = re.compile(rf"({HOST}):([A-Za-z0-9][A-Za-z0-9._-]{{0,254}}):([1-9][0-9]{{0,18}})")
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
    host: str
    login: str
    id: int


def parse(value):
    """The entries of a REVIEW_TRUSTED_SUBMITTERS value, or TrustError for the first malformed one."""
    entries = []
    for position, item in enumerate(value.split(","), 1):
        item = item.strip()
        if item.split(":", 1)[0] in ("github", "gitlab"):
            raise TrustError(f"{NAME} entry {position} names a forge, not its host: "
                             "write host:login:numeric-id, such as github.com:login:123")
        match = ENTRY.fullmatch(item)
        if not match or not int(match[3]) < 2**63:
            raise TrustError(f"{NAME} entry {position} is not host:login:numeric-id with a lowercase host")
        entries.append(Submitter(match[1], match[2], int(match[3])))
    ids = [(entry.host, entry.id) for entry in entries]
    if len(set(ids)) != len(ids):
        raise TrustError(f"{NAME} lists one account more than once")
    return frozenset(entries)


def dotenv_value(text):
    """The REVIEW_TRUSTED_SUBMITTERS value assigned in .env text, or None when it assigns none.

    Other lines are left alone: the file may hold other settings. Only this variable's own line is
    read strictly."""
    found = None
    # Lines end at a newline only, as Compose and the shell read them, not at every Unicode separator.
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.strip()
        match = ASSIGNMENT.fullmatch(line)
        if not match or match[1] != NAME:
            # A line that mentions the variable but does not assign it plainly is a mistake in the list.
            name = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)", line)
            if name and name[1] == NAME:
                raise TrustError(f"{NAME} in the trusted file is not a NAME=value line")
            continue
        if found is not None:
            raise TrustError(f"{NAME} is assigned more than once in the trusted file")
        value = match[2].strip()
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                raise TrustError(f"{NAME} in the trusted file has unbalanced quotes")
            value = value[1:-1]
        elif "#" in value or any(c in value for c in "'\"\\$`"):
            raise TrustError(f"{NAME} in the trusted file holds characters a list never has")
        found = value
    return found


def source(environ=None):
    """The list's raw value, or None when no list is configured. TrustError when one cannot be read."""
    environ = os.environ if environ is None else environ
    if NAME in environ:
        return environ[NAME]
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
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TrustError("the trusted file is not UTF-8") from None
    value = dotenv_value(text)
    if value is None and named is not None:
        # A file named for the list that holds none is a mistake, not an absent list.
        raise TrustError(f"the file {FILE} names does not set {NAME}")
    return value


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
        message = f"{err}; nobody is trusted for automatic reviews until it is fixed"
        if _reported["last"] != message:
            _reported["last"] = message
            log.error("%s", message)
        return frozenset()
    if _reported["last"] is not None:
        _reported["last"] = None
        log.warning("%s can be used again" if entries is not None else "%s is no longer configured", NAME)
    return entries


def ids(host, environ=None):
    """The trusted numeric account IDs on one forge host, or None when no list is configured."""
    entries = submitters(environ)
    host = (host or "").lower()
    return None if entries is None else frozenset(e.id for e in entries if host and e.host == host)


def automatic_contributors(project, environ=None):
    """The authors whose changes this project reviews automatically.

    The project's own contributors list, narrowed to the trusted list when one is configured. A
    project that lists no contributors takes the trusted list of its forge host; with neither, nobody."""
    listed = project.auto_review.contributors
    trusted = ids(urlsplit(project.url).hostname, environ)
    if trusted is None:
        return listed or frozenset()
    return trusted if listed is None else listed & trusted
