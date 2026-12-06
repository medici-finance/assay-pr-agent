"""First-start settings for polling projects."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit

from .dialog import notice, prompt
from .scanners import ci_config, ty_settings

# Prompt budget when neither REVIEW_MAX_INPUT_TOKENS nor the saved setup supplies one.
DEFAULT_MAX_INPUT_TOKENS = 6000
# A visual review explains the whole change, so its budget is its own. Its instructions are
# far shorter than the review rubric and each hunk is shown once, so twice the budget reads
# several times more of the change.
DEFAULT_VISUAL_MAX_INPUT_TOKENS = 12000
# A security review reads the patch with code context, scanner candidates and the trust boundary in
# one call, so it has a budget of its own too. Only projects with security_review set accept it.
DEFAULT_SECURITY_MAX_INPUT_TOKENS = 12000
# Findings each tier asks the model for, by setting. Twelve compact finding rows of
# four-byte text still fit the 16 KiB forge comment limit with the rest of a summary.
FINDINGS_SETTINGS = {"regular": "REVIEW_MAX_FINDINGS", "mid": "REVIEW_MAX_FINDINGS_MID", "max": "REVIEW_MAX_FINDINGS_MAX"}
REQUESTER_POLICIES = ("allowlist", "forge-write")
# When the first regular review of a change carries a suggested reading order (see walkthrough.py).
WALKTHROUGH_MODES = ("off", "auto", "always")
# What each tier asks for when neither the environment nor the saved setup names a cap. Regular reads one
# prompt and reports once, so its cap is what bounds its recall: it asks for twelve. Mid and max keep six,
# and a max review's two passes each ask for the mid cap.
DEFAULT_MAX_FINDINGS = {"regular": 12, "mid": 6, "max": 6}
MAX_FINDINGS_LIMIT = 12
# The bound of every interval setting: one year of seconds. A longer wait overflows the timers that
# sleep on it, and the poll schedule stores it in SQLite.
MAX_INTERVAL_SECONDS = 365 * 86400
# The bound of every token-count setting: the largest integer SQLite stores.
MAX_TOKENS = 2**63 - 1


def integer_setting(name, value, upper, lower=1, digits_only=False):
    """A setting's value as an integer from lower to upper, or a ValueError naming the setting.

    A string is read with the int() syntax the environment has always accepted, such as "6_000"
    or "+6000", or as plain digits only with digits_only, as the settings page saves it.
    """
    if isinstance(value, str):
        value = value.strip()
        try:
            # Python refuses a very long run of digits with a message of its own; it is out of range here.
            value = int(value) if not digits_only or (value.isascii() and value.isdecimal()) else None
        except ValueError:
            value = None
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer from {lower} to {upper}")
    return value


def environment_integer(name, default, upper, lower=1):
    """An integer setting taken only from the environment, or the default when it is not set."""
    value = os.environ.get(name)
    return default if value is None else integer_setting(name, value, upper, lower)


def shepherd_input_tokens(base):
    """The Shepherd token ceiling: SHEPHERD_MAX_INPUT_TOKENS, or five review budgets up to MAX_TOKENS.

    The poller, the handoff service and the worker all read it here, so one accepts what the others do."""
    return environment_integer("SHEPHERD_MAX_INPUT_TOKENS", min(5 * base, MAX_TOKENS), MAX_TOKENS)


@dataclass(frozen=True)
class AutoReview:
    mode: str = "manual"
    # None when the project lists no contributors: it then takes the trusted list (trusted.py).
    contributors: frozenset[int] | None = None
    target_branches: frozenset[str] = frozenset()
    # "delta" reviews only what changed since the last complete automatic review of the change.
    scope: str = "full"


def auto_review_config(value):
    if not isinstance(value, dict) or set(value) - {"mode", "contributors", "target_branches", "scope"}:
        raise ValueError("auto_review must be an object with only mode, contributors, target_branches and scope")
    scope = value.get("scope", "full")
    if scope not in ("full", "delta"):
        raise ValueError("auto_review scope must be full or delta")
    mode = value.get("mode", "manual")
    if mode not in ("manual", "once-when-ready", "on-push"):
        raise ValueError("auto_review mode must be manual, once-when-ready or on-push")
    contributors = value.get("contributors")
    branches = value.get("target_branches", [])
    if "contributors" in value and (not isinstance(contributors, list)
                                    or any(type(i) is not int or not 0 < i < 2**63 for i in contributors)):
        raise ValueError("auto_review contributors must list positive numeric account IDs")
    if not isinstance(branches, list) or any(not isinstance(b, str) or not b or len(b) > 255
                                             or any(c.isspace() or not c.isprintable() for c in b) for b in branches):
        raise ValueError("auto_review target_branches must list exact branch names")
    # Without a contributors list, automatic reviews take the trusted list (REVIEW_TRUSTED_SUBMITTERS).
    if mode != "manual" and not (branches and contributors != []):
        raise ValueError("automatic modes require target_branches and, when listed, contributors")
    return AutoReview(mode, None if contributors is None else frozenset(contributors), frozenset(branches), scope)


@dataclass(frozen=True)
class Project:
    provider: str
    url: str
    slug: str
    checkout: Path
    requesters: frozenset[int]
    visibility: str = "private"
    go_analysis: str = ""
    managed: bool = False
    scanner_ci: dict = field(default_factory=dict)
    monthly_input_tokens: int | None = None
    auto_review: AutoReview = AutoReview()
    requester_policy: str = "allowlist"
    default_tier: str = "regular"
    security_review: bool = False
    reconcile_threads: bool = False
    walkthrough: str = "off"
    # The forge's default branch, for when the checkout cannot tell (a managed checkout is detached with no
    # origin/HEAD). Empty means not configured. A default-branch read from Assay is requested; once it lands, triage
    # prefers it and keeps this field as an override.
    default_branch: str = ""
    # The opt-in ty type check (see scanners.ty_settings); empty when the project has not opted in.
    ty: dict = field(default_factory=dict)

    @property
    def key(self):
        return self.provider + "/" + self.url.removeprefix("https://")

    def change_url(self, number):
        segment = "/pull/" if self.provider == "github" else "/-/merge_requests/"
        return self.url + segment + str(number)


def https_url(value):
    url = urlsplit(value)
    if (any(c.isspace() or not c.isprintable() for c in value)
            or url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("Expected an HTTPS URL without credentials, query or fragment")
    if url.hostname in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9.:-]+", url.netloc):
        raise ValueError("Invalid project host")
    return value.rstrip("/")


def gitlab_base(value):
    url = https_url(value)
    if url.endswith("/api/v4"):
        url = url[:-7]
    parts = urlsplit(url)
    if not parts.hostname or parts.port == 0 or ":" in parts.hostname:
        raise ValueError("Expected a GitLab hostname and optional HTTPS port")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", segment) or segment in (".", "..")
           for segment in parts.path.split("/")[1:]):
        raise ValueError("Invalid GitLab installation path")
    return url


def project_base(row):
    url = https_url(row["url"])
    base = row.get("gitlab_base") or os.getenv("REVIEW_GITLAB_BASE_URL") or os.getenv("GITLAB_API_BASE")
    return gitlab_base(base or ("https://" + urlsplit(url).netloc))


def safe_branch(name):
    """A branch name Git accepts and no command can read as an option or a revision expression: ASCII letters,
    digits, ".", "_", "-" and "/" separators, at most 200 characters. Not HEAD and not a full ref name: the name as
    the forge reports it."""
    return (isinstance(name, str)
            and re.fullmatch(r"(?!.*\.\.)(?!.*//)(?!.*/[.-])(?!.*\.lock(?:/|$))(?!.*[/.]$)(?!HEAD$)(?!refs/)"
                             r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}",
                             name) is not None)


def project_from(row):
    url = https_url(row["url"])
    slug = urlsplit(url).path.strip("/")
    if row["provider"] == "gitlab":
        prefix = project_base(row) + "/"
        if not url.startswith(prefix):
            raise ValueError("GitLab base URL must match the project URL")
        slug = url[len(prefix):]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
        raise ValueError("Expected an owner/project slug")
    if any(part in (".", "..") for part in slug.split("/")):
        raise ValueError("Invalid project slug")
    if row["provider"] not in ("github", "gitlab"):
        raise ValueError("Provider must be github or gitlab")
    policy = row.get("requester_policy", "allowlist")
    if policy not in REQUESTER_POLICIES:
        raise ValueError("requester_policy must be allowlist or forge-write")
    ids = row["requester_ids"]
    if (not isinstance(ids, list) or (not ids and policy == "allowlist")
            or any(type(i) is not int or i <= 0 for i in ids)):
        raise ValueError("requester_ids must list positive numeric IDs of human reviewers")
    managed = row.get("managed", False)
    if type(managed) is not bool:
        raise ValueError("managed must be true or false")
    checkout = (Path("/repos") / row["provider"] / urlsplit(url).netloc / urlsplit(url).path.strip("/") / "current"
                if managed else Path(row["checkout"]))
    if not checkout.is_absolute() or (not managed and not checkout.is_dir()):
        raise ValueError("checkout must be an existing absolute directory on the poller")
    visibility = row.get("visibility", "private")
    if visibility not in ("private", "internal", "public"):
        raise ValueError("visibility must be private, internal or public")
    producer = row.get("go_analysis", "")
    if not isinstance(producer, str) or len(producer) > 255 or (
            producer and (not producer.isprintable() or producer != producer.strip())):
        raise ValueError("go_analysis must name a CI producer")
    if row["provider"] == "github" and producer and not re.fullmatch(r"[\w.-]+\.ya?ml|[1-9][0-9]*", producer):
        raise ValueError("go_analysis must be a GitHub workflow filename or numeric ID")
    settings = row.get("scanner_ci", {})
    ci_config(settings, row["provider"])
    allocation = row.get("monthly_input_tokens")
    if allocation is not None and (type(allocation) is not int or not 0 < allocation <= MAX_TOKENS):
        raise ValueError("monthly_input_tokens must be a positive SQLite-sized integer")
    default_tier = row.get("default_tier", "regular")
    if not isinstance(default_tier, str) or default_tier not in FINDINGS_SETTINGS:
        raise ValueError("default_tier must be regular, mid or max")
    security = row.get("security_review", False)
    if type(security) is not bool:
        raise ValueError("security_review must be true or false")
    reconcile = row.get("reconcile_threads", False)
    if type(reconcile) is not bool:
        raise ValueError("reconcile_threads must be true or false")
    return Project(row["provider"], url, slug, checkout, frozenset(ids), visibility, producer, managed, settings,
                   monthly_input_tokens=allocation, auto_review=auto_review_config(row.get("auto_review", {})),
                   requester_policy=policy, default_tier=default_tier, security_review=security,
                   reconcile_threads=reconcile)
    walkthrough = row.get("walkthrough", "off")
    if not isinstance(walkthrough, str) or walkthrough not in WALKTHROUGH_MODES:
        raise ValueError("walkthrough must be off, auto or always")
    default_branch = row.get("default_branch", "")
    if "default_branch" in row and not safe_branch(default_branch):
        raise ValueError("default_branch must be a plain branch name, such as main")
    ty = ty_settings(row["ty"]) if row.get("ty") else {}
    return Project(row["provider"], url, slug, checkout, frozenset(ids), visibility, producer, managed, settings,
                   monthly_input_tokens=allocation, auto_review=auto_review_config(row.get("auto_review", {})),
                   requester_policy=policy, default_tier=default_tier, security_review=security,
                   walkthrough=walkthrough, default_branch=default_branch, ty=ty)


def prompt_config(*, visibility=False, default_gitlab=None):
    from .accounts import lookup, requester_id
    rows = []
    while True:
        while (provider := prompt("Forge (github/gitlab): ").strip().lower()) not in ("github", "gitlab"):
            notice("Choose github or gitlab")
        base = ""
        if provider == "gitlab":
            default = default_gitlab or os.getenv("REVIEW_GITLAB_BASE_URL") or os.getenv("GITLAB_API_BASE") or "https://gitlab.com"
            base = gitlab_base(prompt(f"GitLab base URL [{default}]: ").strip() or default)
            default_gitlab = base
            repo = prompt(f"Project path on {base} (group/project or full HTTPS URL): ").strip()
            url = repo if repo.startswith("https://") else base + "/" + repo
        else:
            url = prompt("Full HTTPS project URL: ").strip()
        checkout = prompt("Checkout path inside container (Enter to sync automatically): ").strip()
        while True:
            try:
                ids = [lookup(provider, requester_id(x), base=base or None, notice=notice)
                       for x in prompt("Human requester usernames or numeric IDs (comma-separated): ").split(",")]
            except ValueError as err:
                notice(err)
            else:
                break
        rows.append(dict(provider=provider, url=url, checkout=checkout, requester_ids=ids))
        if base:
            rows[-1]["gitlab_base"] = base
        if not checkout:
            rows[-1]["managed"] = True
        if visibility or "REVIEW_OPERATOR" in os.environ:
            rows[-1]["visibility"] = prompt("Project visibility (private/internal/public) [private]: ").strip() or "private"
        label = "GitHub Actions workflow filename or ID" if provider == "github" else "GitLab CI job name"
        producer = prompt(f"Trusted Go analysis {label} (blank to skip): ").strip()
        if producer:
            rows[-1]["go_analysis"] = producer
        if prompt("Add another project? [y/N] ").strip().lower() not in ("y", "yes"):
            return {"projects": rows}


def check_rows(rows):
    """Refuse a project list whose shape project_from cannot read, naming the project and the field."""
    if isinstance(rows, dict) and "projects" in rows:
        raise ValueError("Expected a list of projects, not an object with a projects key")
    if not isinstance(rows, list):
        raise ValueError("Expected a list of projects")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"projects[{index}] must be an object")
        required = ("provider", "url", "requester_ids") + (() if row.get("managed") else ("checkout",))
        for field in required:
            if row.get(field) is None:
                raise ValueError(f"projects[{index}] has no {field}")
        for field in ("provider", "url", "checkout", "gitlab_base"):
            if row.get(field) is not None and not isinstance(row[field], str):
                raise ValueError(f"projects[{index}] {field} must be a string")
    return rows


def parse_projects(rows):
    projects = {}
    for row in check_rows(rows):
        project = project_from(row)
        if any(p.slug.casefold() == project.slug.casefold() for p in projects.values()):
            raise ValueError("Use an unambiguous owner/project address")
        projects[project.key] = project
    if not projects:
        raise ValueError("Configure at least one project")
    return projects


def load_config(state):
    path = state / "projects.json"
    legacy = state / "hooks.json"
    save = False
    if "REVIEW_PROJECTS" in os.environ:
        rows = json.loads(os.environ["REVIEW_PROJECTS"])
    elif path.exists() or legacy.exists():
        saved = json.loads((path if path.exists() else legacy).read_text())
        if not isinstance(saved, dict) or "projects" not in saved:
            raise ValueError(f"{(path if path.exists() else legacy).name} must be an object with a projects list")
        rows = saved["projects"]
        save = not path.exists()
    elif sys.stdin.isatty():
        from . import accounts
        rows = accounts.resolve(prompt_config()["projects"], token=accounts.saved_token(), notice=notice)
        if accounts.pending(rows):
            raise ValueError("Looking up GitLab usernames needs REVIEW_GITLAB_TOKEN; enter numeric IDs instead")
        save = True
    else:
        raise ValueError("Run cursor-review-setup with a TTY or set REVIEW_PROJECTS")
    projects = parse_projects(rows)
    if save:
        stored_fields = ("provider", "url", "checkout", "requester_ids", "visibility", "go_analysis", "managed",
                         "scanner_ci", "gitlab_base", "monthly_input_tokens", "requester_policy",
                         "default_tier", "auto_review", "security_review", "reconcile_threads",
                         "walkthrough", "default_branch", "ty")
        with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as temp:
            json.dump({"projects": [{key: row[key] for key in stored_fields if key in row} for row in rows]}, temp)
        os.replace(temp.name, path)
    return projects
