"""Opt-in forge role checks of a review's target project, source and requester."""
import asyncio
from datetime import date, datetime, timezone
import json
import os
import re
import subprocess
import time
from urllib.parse import quote, urlsplit

import httpx

from .config import REQUESTER_POLICIES
from .gitlab_tls import client_options
from .source import ReviewError, reviewer_token

ALLOWLIST, FORGE_WRITE = REQUESTER_POLICIES
MAX_METADATA_BYTES = 512 * 1024
# GitLab allows 1 MiB characters in an MR description. Bound this endpoint separately to
# accommodate 12-byte JSON escape pairs per character and leave room for MR metadata.
MAX_GITLAB_MR_BYTES = 16 * 1024 * 1024
REQUEST_SECONDS = 5
# A token refresh or a credential lock held by another process gets its own time, not the reads'.
TOKEN_SECONDS = 15


class ResponseTooLarge(ValueError):
    """The forge response exceeded the requested byte limit."""


def unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate forge permission metadata")
        result[name] = value
    return result


async def get(client, path, *, limit=MAX_METADATA_BYTES, missing_ok=False, response_type=dict, params=None):
    options = {"params": params} if params is not None else {}
    async with client.stream("GET", path, headers={"Accept-Encoding": "identity"}, **options) as response:
        if missing_ok and response.status_code == 404:
            return None
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("Encoded forge permission metadata")
        body = bytearray()
        async for block in response.aiter_bytes(chunk_size=16 * 1024):
            if len(body) + len(block) > limit:
                raise ResponseTooLarge("Forge permission metadata exceeded its limit")
            body.extend(block)
    value = json.loads(body, object_pairs_hook=unique_fields)
    if not isinstance(value, response_type):
        raise ValueError("Invalid forge metadata response")
    return value


def object_id(value):
    key = value.get("id") if isinstance(value, dict) else None
    return key if type(key) is int and key > 0 else None


def same_url(actual, expected):
    """Whether two forge URLs name the same item. Both forges route owner and project paths without
    regard to case, so only the last segment, the change or comment number, must match exactly."""
    if not isinstance(actual, str):
        return False
    head, sep, last = actual.rpartition("/")
    expected_head, _, expected_last = expected.rpartition("/")
    return bool(sep) and last == expected_last and head.casefold() == expected_head.casefold()


def same_gitlab_change(web_url, project, number):
    """Whether GitLab's own URL names this project's merge request. GitLab builds it from its external
    URL, which may name another host, port or path prefix than the API the service reaches, so only the
    project path and the merge request number are compared, the path without case as GitLab routes it."""
    if not isinstance(web_url, str):
        return False
    head, _, last = urlsplit(web_url).path.rpartition("/")
    return last == str(number) and head.casefold().endswith(f"/{project.slug}/-/merge_requests".casefold())


async def read_change(client, path, project_path, *, limit=MAX_METADATA_BYTES):
    """The change, or False when it is gone: a missing change counts as gone only while the same token
    can still read its project. Anything else raises, which leaves the check unknown."""
    found = await get(client, path, limit=limit, missing_ok=True)
    if found is None:
        await get(client, project_path)
        return False
    return found


async def github_writer(client, project, number, author):
    repo = f"/repos/{project.slug}"
    pr = await read_change(client, f"{repo}/pulls/{number}", repo)
    if pr is False or pr.get("state") != "open" or not same_url(pr.get("html_url"), project.change_url(number)):
        return False
    base = pr["base"]["repo"]
    source = pr["head"]["repo"]
    if object_id(base) is None or object_id(base) != object_id(source):
        return False
    if base.get("full_name", "").casefold() != project.slug.casefold():
        return False
    # The pull request read above proves the token can see the target, so a missing account is a denial.
    account = await get(client, f"/user/{author}", missing_ok=True)
    if account is None:
        return False
    name = account.get("login")
    if (object_id(account) != author or account.get("type") != "User" or not isinstance(name, str)
            or name.casefold() == "ghost" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", name)):
        return False
    role = await get(client, f"{repo}/collaborators/{quote(name, safe='')}/permission")
    permission = role.get("permission")
    if permission not in ("none", "read", "write", "admin"):
        return None
    if permission in ("none", "read"):
        return False
    member = role.get("user")
    if object_id(member) is None or not isinstance(member.get("type"), str):
        return None
    return object_id(member) == author and member["type"] == "User"


async def gitlab_writer(client, project, number, author):
    repo = f"/projects/{quote(project.slug, safe='')}"
    mr = await read_change(client, f"{repo}/merge_requests/{number}", repo, limit=MAX_GITLAB_MR_BYTES)
    if mr is False:
        return False
    target, source, iid = mr.get("target_project_id"), mr.get("source_project_id"), mr.get("iid")
    if mr.get("state") == "locked":
        return None  # A merge in progress can still fail and leave the merge request open.
    if (mr.get("state") != "opened" or not same_gitlab_change(mr.get("web_url"), project, number)
            or type(iid) is not int or iid != number or type(target) is not int or target < 1
            or type(source) is not int or source != target):
        return False
    # The merge request read above proves the token can see the target, so a missing account or
    # membership is a denial rather than an unreliable read.
    account = await get(client, f"/users/{author}", missing_ok=True)
    if account is None:
        return False
    if (object_id(account) != author or account.get("state") != "active" or account.get("bot") is not False
            or account.get("locked") is not False):
        return False
    member = await get(client, f"{repo}/members/all/{author}", missing_ok=True)
    if member is None or "expires_at" not in member or member.get("membership_state", "active") != "active":
        return False
    expires = member["expires_at"]
    if expires is not None and date.fromisoformat(expires) <= datetime.now(timezone.utc).date():
        return False
    return (object_id(member) == author and member.get("state") == "active"
            and type(member.get("access_level")) is int and member["access_level"] in (30, 40, 50))


async def permission(base, headers, options, deadline, check, project, *args):
    async with asyncio.timeout(deadline - time.monotonic()):
        async with httpx.AsyncClient(base_url=base, headers=headers, timeout=REQUEST_SECONDS,
                                     follow_redirects=False, **options) as client:
            return await check(client, project, *args)


async def gitlab_note(url, token, deadline):
    # The note's own time limit applies to each of its HTTP reads too, as on the allowlist path.
    seconds = deadline - time.monotonic()
    async with asyncio.timeout(seconds):
        async with httpx.AsyncClient(headers={"PRIVATE-TOKEN": token}, timeout=max(seconds, 0),
                                     follow_redirects=False, **client_options()) as client:
            note = await get(client, url, limit=MAX_GITLAB_MR_BYTES, missing_ok=True)
    if time.monotonic() >= deadline:
        raise TimeoutError("GitLab note verification timed out")
    return note


async def github_comment_author(client, project, number, comment):
    # Reading the change first shows the token can see the target, so a missing comment is gone.
    if await read_change(client, f"/repos/{project.slug}/pulls/{number}", f"/repos/{project.slug}") is False:
        return False
    note = await get(client, f"/repos/{project.slug}/issues/comments/{comment}", missing_ok=True)
    if note is None:
        return False
    user = note.get("user")
    if (object_id(note) != comment
            or not same_url(note.get("issue_url"), f"https://api.github.com/repos/{project.slug}/issues/{number}")
            or object_id(user) is None or user.get("type") != "User"):
        return False
    return object_id(user)


async def gitlab_comment_author(client, project, number, comment):
    repo = f"/projects/{quote(project.slug, safe='')}"
    if await read_change(client, f"{repo}/merge_requests/{number}", repo, limit=MAX_GITLAB_MR_BYTES) is False:
        return False
    note = await get(client, f"{repo}/merge_requests/{number}/notes/{comment}", limit=MAX_GITLAB_MR_BYTES,
                     missing_ok=True)
    if note is None:
        return False
    author = note.get("author")
    if (object_id(note) != comment or note.get("noteable_iid") != number or note.get("system") is not False
            or object_id(author) is None or author.get("bot")):
        return False
    return object_id(author)


def forge_call(project, github, gitlab, *args):
    """Run one bounded read on the target forge: its value, False when it cannot apply, None when unreliable."""
    try:
        token_deadline = time.monotonic() + TOKEN_SECONDS
        if project.provider == "github":
            if project.url != "https://github.com/" + project.slug:
                return False
            base, check = "https://api.github.com", github
            headers = {"Authorization": "Bearer " + reviewer_token("github", project.slug, project.checkout,
                                                                   deadline=token_deadline),
                       "Accept": "application/vnd.github+json"}
            options = {}
        else:
            base = project.url.removesuffix("/" + project.slug) + "/api/v4"
            if base != os.getenv("GITLAB_API_BASE", "").rstrip("/"):
                return False
            headers = {"PRIVATE-TOKEN": reviewer_token("gitlab", project.slug, project.checkout,
                                                       deadline=token_deadline)}
            options, check = client_options(), gitlab
        deadline = time.monotonic() + REQUEST_SECONDS
        result = asyncio.run(permission(base, headers, options, deadline, check, project, *args))
        return result if time.monotonic() < deadline else None
    except (httpx.HTTPError, ReviewError, OSError, subprocess.SubprocessError, ValueError,
            AttributeError, TypeError, KeyError, RecursionError):
        return None


def allowed(project, number, author):
    """True authorizes, False denies, and None withholds authorization pending a reliable read."""
    if type(author) is not int or author < 1:
        return False
    if project.requester_policy == ALLOWLIST:
        return author in project.requesters
    if project.requester_policy != FORGE_WRITE:
        return False
    return forge_call(project, github_writer, gitlab_writer, number, author)


def comment_author(project, number, comment):
    """The account id that wrote a request comment on this change, False if there is none, None when unknown."""
    if type(comment) is not int or comment < 1:
        return False
    return forge_call(project, github_comment_author, gitlab_comment_author, number, comment)
