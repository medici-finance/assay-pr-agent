"""Opt-in forge role checks of a review's target project, source and requester."""
from datetime import date, datetime, timezone
import json
import os
import re
from urllib.parse import quote

import httpx

from .config import REQUESTER_POLICIES
from .gitlab_tls import client_options
from .source import ReviewError, reviewer_token

ALLOWLIST, FORGE_WRITE = REQUESTER_POLICIES
MAX_METADATA_BYTES = 512 * 1024


def get(client, path):
    with client.stream("GET", path, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("Encoded forge permission metadata")
        body = bytearray()
        for block in response.iter_bytes(chunk_size=16 * 1024):
            if len(body) + len(block) > MAX_METADATA_BYTES:
                raise ValueError("Forge permission metadata exceeded its limit")
            body.extend(block)
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Invalid forge permission response")
    return value


def object_id(value):
    key = value.get("id") if isinstance(value, dict) else None
    return key if type(key) is int and key > 0 else None


def github_writer(client, project, number, author):
    repo = f"/repos/{project.slug}"
    pr = get(client, f"{repo}/pulls/{number}")
    if pr.get("state") != "open" or pr.get("html_url") != project.change_url(number):
        return False
    base = pr["base"]["repo"]
    source = pr["head"]["repo"]
    if object_id(base) is None or object_id(base) != object_id(source):
        return False
    if base.get("full_name", "").casefold() != project.slug.casefold():
        return False
    account = get(client, f"/user/{author}")
    name = account.get("login")
    if (object_id(account) != author or account.get("type") != "User" or not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", name)):
        return False
    role = get(client, f"{repo}/collaborators/{quote(name, safe='')}/permission")
    permission = role.get("permission")
    if permission not in ("none", "read", "write", "admin"):
        return None
    if permission in ("none", "read"):
        return False
    member = role.get("user")
    if object_id(member) is None or not isinstance(member.get("type"), str):
        return None
    return object_id(member) == author and member["type"] == "User"


def gitlab_writer(client, project, number, author):
    repo = f"/projects/{quote(project.slug, safe='')}"
    mr = get(client, f"{repo}/merge_requests/{number}")
    target, source, iid = mr.get("target_project_id"), mr.get("source_project_id"), mr.get("iid")
    if (mr.get("state") != "opened" or mr.get("web_url") != project.change_url(number)
            or type(iid) is not int or iid != number or type(target) is not int or target < 1
            or type(source) is not int or source != target):
        return False
    account = get(client, f"/users/{author}")
    if (object_id(account) != author or account.get("state") != "active" or account.get("bot") is not False
            or account.get("locked") is not False):
        return False
    member = get(client, f"{repo}/members/all/{author}")
    if "expires_at" not in member or member.get("membership_state", "active") != "active":
        return False
    expires = member["expires_at"]
    if expires is not None and date.fromisoformat(expires) <= datetime.now(timezone.utc).date():
        return False
    return (object_id(member) == author and member.get("state") == "active"
            and type(member.get("access_level")) is int and member["access_level"] in (30, 40, 50))


def allowed(project, number, author):
    """True authorizes, False denies, and None withholds authorization pending a reliable read."""
    if type(author) is not int or author < 1:
        return False
    if project.requester_policy == ALLOWLIST:
        return author in project.requesters
    if project.requester_policy != FORGE_WRITE:
        return False
    try:
        if project.provider == "github":
            if project.url != "https://github.com/" + project.slug:
                return False
            base, check = "https://api.github.com", github_writer
            headers = {"Authorization": "Bearer " + reviewer_token("github", project.slug, project.checkout),
                       "Accept": "application/vnd.github+json"}
            options = {}
        else:
            base = project.url.removesuffix("/" + project.slug) + "/api/v4"
            if base != os.getenv("GITLAB_API_BASE", "").rstrip("/"):
                return False
            headers = {"PRIVATE-TOKEN": reviewer_token("gitlab", project.slug, project.checkout)}
            options, check = client_options(), gitlab_writer
        with httpx.Client(base_url=base, headers=headers, timeout=5, follow_redirects=False, **options) as client:
            return check(client, project, number, author)
    except (httpx.HTTPError, ReviewError, OSError, ValueError, AttributeError, TypeError, KeyError, RecursionError):
        return None
