"""Resolve forge usernames to the numeric account IDs the saved configuration keeps."""
import os
import re

import httpx

from .config import project_base
from .credentials import TOKEN, read_secret, validate_operator

GITHUB = "https://api.github.com"
LOGIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}")
cache = {}
INSTEAD = "Enter numeric IDs instead, or username:numeric-id for the operator."


def requester_id(value):
    """Accept a numeric account ID or a forge username, which setup resolves to an ID."""
    value = value.strip()
    if re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    if LOGIN.fullmatch(value) and not (value.isascii() and value.isdigit()):
        return value
    raise ValueError("Enter positive numeric account IDs or forge usernames, separated by commas")


def saved_token():
    """The GitLab reviewer token when the container already supplies one."""
    if TOKEN in os.environ or TOKEN + "_FILE" in os.environ:
        return read_secret(TOKEN)
    return None


def body(response):
    try:
        return response.json()
    except ValueError:
        return None


def unanswered(forge, response):
    """Raise when the forge did not answer the lookup, so it is not mistaken for an unknown user."""
    status = response.status_code
    answer = body(response)
    text = " ".join(str(answer.get(k, "")) for k in ("message", "documentation_url")) if isinstance(answer, dict) else ""
    limited = (response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers
               or "rate limit" in text.lower() or "rate-limit" in text)
    if status == 429 or (status == 403 and limited):
        raise ValueError(f"{forge} is limiting requests, so the username lookup could not be done. {INSTEAD}")
    if status in (401, 403):
        reason = " (the reviewer token was not accepted or lacks access)" if forge == "GitLab" else ""
        raise ValueError(f"{forge} refused the username lookup{reason}. {INSTEAD}")
    if 200 <= status < 300:
        raise ValueError(f"{forge} gave an unexpected answer to the username lookup. {INSTEAD}")
    raise ValueError(f"{forge} could not answer the username lookup (HTTP {status}). {INSTEAD}")


def github_id(login):
    key = ("github", login.lower())
    if key not in cache:
        try:
            response = httpx.get(f"{GITHUB}/users/{login}", timeout=30, follow_redirects=False)
        except httpx.RequestError:
            raise ValueError(f"Could not reach GitHub to look up usernames. {INSTEAD}") from None
        if not response.is_success and response.status_code != 404:
            unanswered("GitHub", response)
        user = body(response)
        if response.is_success and (not isinstance(user, dict) or "type" not in user or
                                    (user["type"] == "User" and type(user.get("id")) is not int)):
            unanswered("GitHub", response)
        if not response.is_success or not isinstance(user, dict) or user.get("type") != "User" or type(user.get("id")) is not int:
            raise ValueError(f"GitHub has no user account named {login!r}")
        cache[key] = user["id"]
    return cache[key]


def gitlab_id(login, base, token, *, verify=True):
    key = ("gitlab", base, login.lower())
    if key not in cache:
        try:
            response = httpx.get(f"{base}/api/v4/users", params={"username": login},
                                 headers={"PRIVATE-TOKEN": token}, verify=verify, timeout=30, follow_redirects=False)
        except httpx.RequestError:
            raise ValueError(f"Could not reach GitLab to look up usernames. {INSTEAD}") from None
        if not response.is_success:
            unanswered("GitLab", response)
        users = body(response)
        if not isinstance(users, list):
            unanswered("GitLab", response)
        matches = [u for u in users if isinstance(u, dict) and str(u.get("username", "")).casefold() == login.casefold()]
        if len(matches) != 1:
            raise ValueError(f"GitLab has no user named {login!r} visible to the reviewer token")
        if type(matches[0].get("id")) is not int:
            unanswered("GitLab", response)
        cache[key] = matches[0]["id"]
    return cache[key]


def shape(rows):
    """Rows with usernames replaced by a placeholder ID, for validation before lookup."""
    if not isinstance(rows, list):
        return rows  # parse_projects names what is wrong with the shape.
    return [{**row, "requester_ids": [1 if isinstance(i, str) else i for i in row["requester_ids"]]}
            if isinstance(row, dict) and isinstance(row.get("requester_ids"), list) else row for row in rows]


def pending(rows):
    return sorted({value for row in rows for value in row["requester_ids"] if isinstance(value, str)})


def lookup(provider, value, *, base=None, token=None, verify=True, notice=None):
    """Resolve one username to an account ID.

    GitHub lookups are public. GitLab lookups need the reviewer token; without
    one a GitLab username stays pending for a second pass once credentials exist."""
    if isinstance(value, int):
        return value
    forge = "GitHub"
    if provider == "github":
        ident = github_id(value)
    elif token:
        forge, ident = "GitLab", gitlab_id(value, base, token, verify=verify)
    else:
        return value
    if notice:
        notice(f"Resolved {forge} user {value} to account {ident}.")
    return ident


def resolve(rows, *, token=None, verify=True, notice=None):
    """Copy rows with every username that can be resolved replaced by its account ID."""
    return [{**row, "requester_ids": [lookup(row["provider"], value,
                                             base=project_base(row) if row["provider"] == "gitlab" else None,
                                             token=token, verify=verify, notice=notice) for value in row["requester_ids"]]}
            for row in rows]


def resolve_operator(value, forges, *, base=None, token=None, verify=True):
    """Return the operator's login:numeric-id, looking up a bare username when its forge is known.

    A bare GitLab username stays unresolved until the reviewer token exists. With
    both forges configured the ID is ambiguous, so the explicit form is required."""
    value = value.strip()
    if ":" in value:
        return validate_operator(value)
    login = value
    if not LOGIN.fullmatch(login):
        raise ValueError("Enter the operator's forge username or username:numeric-id")
    if forges == {"github"}:
        return f"{login}:{github_id(login)}"
    if forges == {"gitlab"}:
        return login if not token else f"{login}:{gitlab_id(login, base, token, verify=verify)}"
    raise ValueError("With GitHub and GitLab configured, enter the operator as username:numeric-id")
