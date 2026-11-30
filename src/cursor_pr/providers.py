"""Provider credentials and safe, non-interactive CLI settings."""
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit
import shutil
import subprocess
import tempfile

KEYS = {"cursor": "CURSOR_API_KEY", "claude": "ANTHROPIC_API_KEY", "codex": "CODEX_API_KEY"}
LABELS = {"cursor": "Cursor", "claude": "Claude", "codex": "Codex"}
# The one line every posted review closes with, whichever kind of review it is. What this project
# builds on and takes ideas from is credited in the README, not in each comment.
ATTRIBUTION = "Review by [Assay PR Agent](https://pr-agent.assay.guide/)."
# The provider CLI a review's footer names beside the model it ran.
AGENTS = {"cursor": "Cursor Agent", "claude": "Claude Code", "codex": "Codex CLI"}
# Bedrock's cross-region inference profiles prefix the model with a geography, as in `us.anthropic.…`.
GEOGRAPHY = ("us.", "eu.", "apac.", "jp.", "au.", "ca.", "global.", "us-gov.")
# Vertex AI's model resource names: `projects/<project>/locations/<region>/publishers/<publisher>/models/<id>`,
# `publishers/<publisher>/models/<id>` and `projects/<project>/locations/<region>/models/<id>`.
VERTEX = re.compile(r"(?:projects/[^/]+/locations/[^/]+/)?(?:publishers/[^/]+/)?models/(?P<id>[^/]+)")
# An AWS account ID: twelve digits on their own.
ACCOUNT = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")


def public_model(name):
    """The part of a model name that may be published. A recognized cloud resource name is reduced to its
    model identifier: a Bedrock ARN (`arn:aws:bedrock:<region>:<account>:inference-profile/<id>`) names its
    region and AWS account, and a Vertex AI resource name its project and region. Any other name, such as a
    gateway's `team-a/reviewer`, is kept whole, so two models never collapse into one. Any other Google Cloud
    resource name (`projects/...`, such as an endpoint) and a file path are reduced to their last segment, so
    neither a project, a region nor a local directory is published. Any other ARN is reduced to its resource's
    last segment, and is withheld if that would still show an account ID. None when nothing may be published."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if "://" in name:
        # A URL or URI: never its host, credentials, query or fragment. Its path is decoded first, so an ARN
        # it carries percent-encoded (a Bedrock runtime URL) is reduced like any other ARN below.
        parts = urlsplit(name)
        if parts.path.strip("/"):
            name = unquote(parts.path.rstrip("/"))
        elif re.fullmatch(r"[A-Za-z0-9_-]+", parts.netloc):
            return parts.netloc  # A scheme-style ID such as `ollama://llama3`, not a host.
        else:
            return None
        if not re.search(r"(?:^|/)arn:", name, re.IGNORECASE):
            return re.split(r"[\\/]", name)[-1] or None
    # A gateway can prefix an ARN with its own route, as in LiteLLM's `bedrock/arn:aws:bedrock:...`.
    if arn := re.search(r"(?:^|/)(arn:.*)$", name, re.IGNORECASE):
        name = arn.group(1)
    if name.lower().startswith("arn:"):
        _, slash, tail = name.rpartition("/")
        name = tail if slash else ""
        for prefix in GEOGRAPHY:
            if name.startswith(prefix):
                name = name.removeprefix(prefix)
                break
        return name if name and not ACCOUNT.search(name) else None
    if vertex := VERTEX.fullmatch(name):
        return vertex["id"]
    # A Google Cloud resource name and a POSIX or Windows file path.
    if name.startswith(("projects/", "/", "~/", "./", "../", "\\")) or re.match(r"[A-Za-z]:[\\/]", name):
        name = re.split(r"[\\/]", name.rstrip("/\\"))[-1]
    return name or None


def provider(value=None):
    name = os.environ.get("REVIEW_PROVIDER", "cursor") if value is None else value
    if name not in KEYS:
        raise ValueError("Choose cursor, claude, or codex")
    return name


def team_command(args, key, directory):
    executable = shutil.which("cursor-agent") or shutil.which("agent")
    if not executable:
        raise ValueError("Cursor CLI is missing")
    env = {k: os.environ[k] for k in ("PATH", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE") if k in os.environ}
    env.update(HOME=str(directory), XDG_CONFIG_HOME=str(directory / ".config"), CURSOR_CONFIG_DIR=str(directory))
    if key:
        env["CURSOR_API_KEY"] = key
    try:
        run = subprocess.run([executable, "team", *args, "--format", "json"], cwd=directory, env=env,
                             timeout=30, capture_output=True, check=True, stdin=subprocess.DEVNULL)
        return json.loads(run.stdout)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise ValueError("Cursor could not verify team membership. Check the key and network access.") from None


def memberships(key, directory):
    data = team_command(["list"], key, directory)
    if not isinstance(data, dict) or not isinstance(data.get("teams"), list):
        raise ValueError("Cursor returned an unknown team list")
    teams = {}
    for team in data["teams"]:
        if (not isinstance(team, dict) or type(team.get("id")) is not int
                or not isinstance(team.get("name"), str) or type(team.get("isSelectable")) is not bool):
            raise ValueError("Cursor returned invalid team details")
        if team["isSelectable"]:
            teams[str(team["id"])] = team
    if data["teams"] and not teams:
        raise ValueError("This Cursor account has no eligible team")
    return teams


def eligible_team(key, requested, directory):
    """The team a saved setup may bill, checked without switching the active team."""
    teams = memberships(key, directory)
    if not requested and len(teams) > 1:
        raise ValueError("Multiple Cursor teams. Set REVIEW_CURSOR_TEAM_ID to one of: "
                         + ", ".join(f"{t['name']} ({i})" for i, t in teams.items()))
    if requested and requested not in teams:
        raise ValueError("The selected team ID is not eligible for this Cursor account")
    return requested or next(iter(teams), "")


def select_team(key, requested, directory, pick=None):
    teams = memberships(key, directory)
    if not requested and len(teams) > 1:
        choices = ", ".join(f"{t['name']} ({i})" for i, t in teams.items())
        if not pick:
            raise ValueError("Multiple Cursor teams. Set REVIEW_CURSOR_TEAM_ID to one of: " + choices)
        requested = pick(teams)
    chosen = requested or next(iter(teams), "")
    if chosen:
        if chosen not in teams:
            raise ValueError("The selected team ID is not eligible for this Cursor account")
        switched = team_command(["switch", chosen], key, directory)
        if (switched.get("status") != "switched" or str(switched.get("team", {}).get("id")) != chosen
                or memberships(key, directory).get(chosen, {}).get("isActive") is not True):
            raise ValueError("Cursor did not confirm the selected team")
    return chosen


@contextmanager
def cursor_account():
    if provider() == "cursor" and os.getenv("REVIEW_AUTH_MODE") == "login":
        from .login import login_directory, login_env
        from .setup import state_dir
        directory = Path(login_env("cursor", login_directory(state_dir()))["HOME"])
        select_team(None, os.getenv("REVIEW_CURSOR_TEAM_ID", ""), directory)
        yield
        return
    if provider() != "cursor" or not os.getenv("CURSOR_API_KEY"):
        if provider() == "cursor" and os.getenv("REVIEW_CURSOR_TEAM_ID"):
            raise ValueError("Selecting a Cursor team requires CURSOR_API_KEY")
        yield
        return
    with tempfile.TemporaryDirectory(prefix="review-cursor-account-") as temp:
        chosen = select_team(os.environ["CURSOR_API_KEY"], os.getenv("REVIEW_CURSOR_TEAM_ID", ""), Path(temp))
        updates = {"CURSOR_CONFIG_DIR": temp, "REVIEW_CURSOR_TEAM_ID": chosen}
        previous = {k: os.getenv(k) for k in updates}
        os.environ.update(updates)
        try:
            yield
        finally:
            for k, v in previous.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
