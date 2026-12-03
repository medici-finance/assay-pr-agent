"""Provider credentials and safe, non-interactive CLI settings."""
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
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
# A Bedrock ARN, also behind a gateway route as in LiteLLM's `bedrock/arn:aws:bedrock:...`: its resource's id.
BEDROCK = re.compile(r"(?:[A-Za-z0-9_-]+/)?arn:aws[a-z-]*:bedrock:[a-z0-9-]*:[0-9]*:[a-z-]+/(?P<id>[^/]+)")
# An AWS account ID: twelve digits on their own.
ACCOUNT = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")
# The only shape a published name may have, as a grammar: a model ID (letters, digits and `._+-`), then at
# most one of a tag (`:0` in Bedrock's `…-v1:0`, `:8b` in an Ollama-style `llama3:8b`) or a numeric version
# (`@20250929` in Vertex AI's `claude-sonnet-4-5@20250929`, `@001`), never both, so neither `user:token@host`
# nor `user@host` can be spelled. A tag of two or more digits alone is a port, not a tag. Optionally one
# namespace segment before it, of letters, digits and `_+-` only (`team-a/reviewer`, `meta-llama/…`), so a
# dotted host cannot be one, and Claude Code's bracketed long-context suffix (`claude-opus-4-6[1m]`).
BASE = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
TAG = r"(?![0-9]{2,}(?![A-Za-z0-9._-]))[A-Za-z0-9._-]{1,32}"
NAMESPACE = r"[A-Za-z0-9][A-Za-z0-9_+-]{0,63}"
PUBLIC = re.compile(rf"(?:{NAMESPACE}/)?{BASE}(?::{TAG}|@[0-9]{{3,8}})?(?:\[[0-9a-z]{{1,8}}\])?")
# What the grammar can still spell that names a place or an organization rather than a model: an IPv4
# address, a dotted host name ending a segment or before a port, and an OpenAI fine-tune (`ft:<base>:...`
# or the legacy `<base>:ft-<org>-...`), which names its organization.
ADDRESS = re.compile(r"(?:^|[^0-9])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:[^0-9]|$)|\.[A-Za-z]{2,}(?::[0-9]+)?(?:/|$)"
                     r"|(?:^|/)ft:|:ft-"
                     # A credential put in the model setting by mistake, by its well-known prefixes.
                     r"|(?:^|[/:])(?:sk-|sk_|AKIA|ASIA|ghp_|gho_|ghs_|github_pat_|glpat-|xox[abpr]-|AIza)"
                     # A key of no known prefix: twenty or more letters and digits without a separator, which
                     # model IDs, made of short words, versions and dates, do not have.
                     r"|[A-Za-z0-9]{20,}", re.IGNORECASE)
# Public vendor and router namespaces (the OpenRouter and Hugging Face style) kept before a model ID. Any other
# namespace cannot be told from a single-label private host (`ollama-gateway/llama3`), so only the model
# segment is published: two custom routes to one model ID then show as one name, which is the accepted
# trade-off, since disclosing a host is worse than an ambiguous attribution.
PUBLIC_NAMESPACES = frozenset({"anthropic", "openai", "google", "meta-llama", "mistralai", "deepseek-ai", "qwen",
                               "cohere", "x-ai", "amazon", "microsoft", "nvidia"})
# What the line shows for a model that ran under a name it may not publish. It has a space, so it never
# matches PUBLIC and can never be a real model's name.
CUSTOM = "custom model"


def public_model(name):
    """The name a model may be published under, None when there is no name, or CUSTOM.

    An allowlist, not a sanitizer: a recognized cloud resource name is first reduced to its model ID (a
    Bedrock ARN, which names a region and an AWS account, and a Vertex AI model name, which names a project
    and region). The result is published only if it has the PUBLIC shape and shows no account ID. Anything
    else, such as a URL, a host, a file path, more than one namespace segment, spaces or empty segments, is
    withheld whole and shown as CUSTOM, never as a fragment. No input can make this raise."""
    try:
        if not isinstance(name, str) or not name.strip():
            return None
        name = name.strip()
        if bedrock := BEDROCK.fullmatch(name):
            name = bedrock["id"]
            for prefix in GEOGRAPHY:
                if name.startswith(prefix):
                    name = name.removeprefix(prefix)
                    break
        elif vertex := VERTEX.fullmatch(name):
            name = vertex["id"]
        elif re.search(r"(?:^|/)arn:", name, re.IGNORECASE):
            return CUSTOM  # An ARN of any other shape: its colon fields name a region and an account.
        if not PUBLIC.fullmatch(name):
            return CUSTOM
        # The checks below run on what would be shown: a namespace that is not shown cannot leak.
        namespace, slash, model = name.partition("/")
        shown = name if not slash or namespace.lower() in PUBLIC_NAMESPACES else model
        return CUSTOM if ACCOUNT.search(shown) or ADDRESS.search(shown) else shown
    except Exception:  # Attribution never fails a review.
        return CUSTOM


def provider(value=None):
    name = os.environ.get("REVIEW_PROVIDER", "cursor") if value is None else value
    if name not in KEYS:
        raise ValueError("Choose cursor, claude, or codex")
    return name


def team_command(args, key, directory, timeout=30):
    """One `cursor-agent team` command. `timeout` bounds the wait, in seconds."""
    executable = shutil.which("cursor-agent") or shutil.which("agent")
    if not executable:
        raise ValueError("Cursor CLI is missing")
    env = {k: os.environ[k] for k in ("PATH", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE") if k in os.environ}
    env.update(HOME=str(directory), XDG_CONFIG_HOME=str(directory / ".config"), CURSOR_CONFIG_DIR=str(directory))
    if key:
        env["CURSOR_API_KEY"] = key
    try:
        run = subprocess.run([executable, "team", *args, "--format", "json"], cwd=directory, env=env,
                             timeout=timeout, capture_output=True, check=True, stdin=subprocess.DEVNULL)
        return json.loads(run.stdout)
    except subprocess.TimeoutExpired:
        raise ValueError("Cursor did not answer in time. Check the network access and try again.") from None
    except (ValueError, OSError, subprocess.SubprocessError):
        raise ValueError("Cursor could not verify team membership. Check the key and network access.") from None


def memberships(key, directory, timeout=30):
    data = team_command(["list"], key, directory, timeout=timeout)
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
