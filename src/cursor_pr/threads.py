"""Reconcile the reviewer's own inline threads after an independent re-review. Opt-in per project.

After a re-review of a new head has posted its summary and recorded its findings in the ledger,
this reads the change's review threads (GitHub) or discussions (GitLab), keeps those the
reviewer itself opened with an inline comment, and decides from current-head evidence what
happened to each one's finding:

- fixed: the finding was not raised again, the file was reviewed in full at this head, and the
  quoted code is no longer in the file at this head nor anywhere else the patch shows;
- raised-again: the re-review of this head raised it again;
- moved, out-of-scope, unchanged or ambiguous: anything else, which is never resolved.

Only a fixed thread with no visible human reply is resolved. A thread with replies is never
resolved here; it gets one follow-up saying what this head shows. A resolved thread is left
alone, and no comment is ever edited or deleted. Each follow-up carries a marker naming the
head and the state, and the state volume keeps a receipt of it, so a restart posts nothing
twice, and a thread gets at most one follow-up per head.
"""
import fcntl
import hashlib
import json
import logging
import re
from typing import Protocol
from urllib.parse import quote

import httpx

from . import forge_status, outcomes
from .credentials import private_file
from .inline import reviewer
from .scanners import fence, safe_path
from .setup import state_dir
from .source import ReviewError, check_publication, run_forge, valid_sha

log = logging.getLogger(__name__)
SHA = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
# The library ends each inline comment with this marker (forgechange inlineMarker).
MARKER = re.compile(r"\n\n<!-- assay:inline-comment key=[0-9a-f]{24} head=(" + SHA + r") -->\Z")
FOLLOWUP = re.compile(r"<!-- assay:thread-followup head=(" + SHA + r") state=(fixed|raised-again) -->")
# Caps the library uses for the two code spans of an inline comment (inline.CAPS).
CAPS = (255, 2000)
PAGES = 10
# GitLab lists every discussion of a merge request, system notes included.
GITLAB_PAGES = 50
FILE_LIMIT = 1 << 20
# A partial review left files out, and moved code could be in one of them.
COMPLETE_STATES = ("reviewed",)
KEPT = ("raised-again", "moved", "out-of-scope", "unchanged", "ambiguous")


class Stale(ReviewError):
    """The change moved on, so this head's evidence no longer describes it."""


class Systemic(Exception):
    """A forge error during an evidence read that would refuse every later request too."""


class Refused(ReviewError):
    """GitHub answered a GraphQL write with errors: the forge turned this one write down."""


def enabled(project):
    return bool(project is not None and getattr(project, "reconcile_threads", False))


def requested(args, report, plan):
    """Only after a posted, tracked, complete re-review of a project that opted in."""
    evidence = getattr(args, "outcome_evidence", None)
    return bool(args.change and args.post and not args.estimate and enabled(getattr(args, "forge_project", None))
                and report.get("publication") == "posted-or-already-present" and plan is not None
                and "outcomes" in report and report.get("state") in COMPLETE_STATES
                and not report.get("omitted_findings") and "map" not in report and "help" not in report
                and "security" not in report  # An advisory security review resolves nothing.
                and evidence and evidence[1] == report["head"])


def words(rows):
    """Lines as compared: indentation, runs of spaces and blank lines left out."""
    return [" ".join(row.split()) for row in rows if row.strip()]


def contains(lines, wanted, *, prepared=None):
    """Whether the run of lines appears in `lines` ({number: text}) in order.

    Indentation, trailing space and blank lines are ignored on both sides, so code that was only
    re-indented, or had a blank line put inside it, still counts as the same code. `prepared` is
    `lines` already passed through words(), when the caller compares one text many times.
    """
    quote = "".join(words(wanted)).replace(" ", "")
    text = prepared if prepared is not None else flat(lines)
    # Compared without any whitespace or line break, so a formatter that rewraps or joins the
    # quoted lines does not make them read as gone. A false match only keeps a thread open.
    return bool(quote) and quote in text


def file_lines(content):
    """The file's lines as Git numbers them: split at LF only, so a CR or form feed stays in its line."""
    return dict(enumerate(content.removesuffix("\n").split("\n"), 1)) if content else {}


def flat(lines):
    """A file's lines ({number: text}) as one string without any whitespace."""
    return "".join(words(lines[n].removesuffix("\n") for n in sorted(lines))).replace(" ", "")


def prepare(shown):
    """Each shown file's text as compared, computed once for a run."""
    return {path: flat(lines) for path, lines in shown.items()}


def evidence(sighting, cited, *, head, digests, shown, complete, read, prepared=None):
    """What the review of `head` shows about the open sighting of a thread."""
    seen_at, path, _, _, digest = sighting
    if seen_at == head:
        return "raised-again"
    if digest in digests:
        return "moved"  # The same wording at another place of this head.
    current = outcomes.linkable(cited)
    if not current or not outcomes.complete(current) or current.get("conflicted"):
        return "ambiguous"
    if path not in shown:
        return "out-of-scope"
    if path not in complete:
        return "ambiguous"
    wanted = list(current["source"])
    if not any(line.strip() for line in wanted):
        return "ambiguous"  # Blank lines prove nothing either way.
    prepared = prepare(shown) if prepared is None else prepared
    if any(contains({}, wanted, prepared=text) for other, text in prepared.items() if other != path):
        return "moved"
    content = read(path)
    if content is None:
        return "out-of-scope"
    if contains(file_lines(content), wanted):
        return "unchanged"
    return "fixed"


def expected_body(cited):
    return "\n\n".join(fence(part, cap) for part, cap in zip((cited.get("title"), cited.get("message")), CAPS))


def matches(thread, sighting, cited):
    """Whether a forge thread is the inline comment of this sighting: same head, place and finding text."""
    seen_at, path, start, _, _ = sighting
    if not isinstance(cited, dict) or not isinstance(cited.get("title"), str) or not isinstance(cited.get("message"), str):
        return False
    body = thread["body"]
    marker = MARKER.search(body)
    return (seen_at == thread["head"] and path == thread["path"] and start == thread["line"]
            and body[:marker.start()].endswith(expected_body(cited)))


def classify(thread, derived, citations, verdict):
    """One state for a forge thread from the latest sighting of each finding it carries."""
    matched = [identity for identity in derived if matches(thread, identity, outcomes.loaded(citations[identity]))]
    if not matched:
        return "unmatched"
    states = []
    for identity in matched:
        chain = derived[identity][1]
        latest = [other for other, (status, thread_id) in derived.items() if thread_id == chain and status == "open"]
        states.append(verdict(latest[0]) if len(latest) == 1 else "ambiguous")
    if "raised-again" in states:
        return "raised-again"
    return "fixed" if all(state == "fixed" for state in states) else next(s for s in states if s != "fixed")


def followup_body(head, path, state, replied):
    if state == "raised-again":
        text = f"The review of `{head}` raised this finding again."
    else:
        text = (f"The review of `{head}` did not raise this finding again, and the quoted code is no longer in "
                f"{fence(path)} at that head.")
        if replied:
            text += " This thread has replies or was reopened, so it is left open for its participants to resolve."
    return f"{text}\n\n<!-- assay:thread-followup head={head} state={state} -->"


def plan_action(thread, state, head):
    """(follow-up state or None, resolve) for a thread. Nothing for a resolved or partly read thread."""
    if thread["resolved"] or not thread["complete"]:
        return None, False
    replied = thread["replied"]
    if state == "fixed":
        followup = "fixed"
    elif state == "raised-again" and (replied or (thread["followups"] and thread["followups"][-1][1] == "fixed")):
        # Told when someone replied, or when the thread's last word from the reviewer was a fix.
        followup = "raised-again"
    else:
        return None, False
    posted = thread["followups"]
    # One follow-up per head, and none that only repeats what the thread was last told.
    # A minimized last word on a thread without replies may be said again, visibly, at a new head, so
    # the thread can still be resolved on it. With replies it only informs, and is not repeated.
    again = thread["hidden_word"] and not replied
    if any(at == head for at, _ in posted) or (posted and posted[-1][1] == followup and not again):
        followup = None
    # Resolved only when the reviewer's last word on it is, or is about to be, that it was fixed.
    told = followup == "fixed" or bool(posted and posted[-1][1] == "fixed" and not thread["hidden_word"])
    return followup, state == "fixed" and not replied and told


def unsent(error):
    """Whether a failed resolution certainly did not take effect: never sent, or answered with a refusal."""
    if isinstance(error, httpx.HTTPStatusError):
        return 400 <= error.response.status_code < 500
    if isinstance(error, ReviewError):
        # An explicit GraphQL refusal, or an answer saying the thread is not resolved.
        return getattr(error, "certain", True)
    return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def systemic(error):
    """Whether a forge error would refuse every later request too: stop the run rather than one thread.

    An expired credential, a rate limit, a server error or a lost connection.
    """
    if isinstance(error, httpx.HTTPStatusError):
        answer = error.response
        limited = answer.headers.get("retry-after") or answer.headers.get("x-ratelimit-remaining") == "0"
        if answer.status_code == 403 and not limited:
            # GitHub's secondary rate limit can answer 403 with neither header, naming itself in the body.
            try:
                limited = "secondary rate limit" in answer.text.lower()
            except httpx.ResponseNotRead:
                limited = False
        return not 400 <= answer.status_code < 500 or answer.status_code in (401, 429) or bool(limited)
    return isinstance(error, (httpx.TransportError, httpx.StreamError))


# ---- The forge interface ----

class Forge(Protocol):
    """Every forge call reconciliation makes. The two classes below implement it with direct API
    calls and the reviewer credential; a forgechange-backed one can replace them here alone.

    Errors: httpx.HTTPStatusError and transport errors as the API answers; ReviewError for an
    answer that cannot be used; Refused for a write the forge turned down.
    """

    def threads(self) -> list:
        """The change's review threads this reviewer opened, as own_thread() and summarize() shape them."""

    def current(self, thread) -> dict | None:
        """One of those threads as the forge has it now, or None when it can no longer be read as ours."""

    def read(self, path, head) -> str | None:
        """A file's text at a commit, None when it is not there."""

    def reply(self, thread, body) -> None:
        """Post one reply in the thread."""

    def resolve(self, thread) -> None:
        """Resolve the thread."""


def connect(provider, client, headers, base, slug, number, me) -> Forge:
    return GitHub(client, headers, slug, number, me) if provider == "github" else GitLab(
        client, headers, base, slug, number)


# ---- GitHub ----

THREAD_FIELDS = """id isResolved path comments(first:100){totalCount nodes{fullDatabaseId databaseId body isMinimized originalLine path
author{__typename login ... on Bot{databaseId} ... on User{databaseId}}}}"""
THREADS_QUERY = """query($owner:String!,$name:String!,$number:Int!,$after:String){
repository(owner:$owner,name:$name){pullRequest(number:$number){
reviewThreads(first:50,after:$after){pageInfo{hasNextPage endCursor}
nodes{""" + THREAD_FIELDS + "}}}}}"
THREAD_QUERY = "query($id:ID!){node(id:$id){... on PullRequestReviewThread{" + THREAD_FIELDS + "}}}"
RESOLVE_MUTATION = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id isResolved}}}"
GRAPHQL = "https://api.github.com/graphql"
REFUSALS = ("FORBIDDEN", "NOT_FOUND", "UNPROCESSABLE", "RATE_LIMITED")


def graphql(client, headers, query, variables, *, refusal=ReviewError, partial=False):
    """The answer's data. A read (`partial`) takes data GitHub returned alongside errors, as for one
    comment it cannot show; the thread holding it is then skipped as unreadable."""
    response = client.post(GRAPHQL, headers=headers, json={"query": query, "variables": variables})
    response.raise_for_status()
    answer = response.json()
    errors = answer.get("errors") if isinstance(answer, dict) else None
    kinds = [e.get("type") if isinstance(e, dict) else None for e in errors] if isinstance(errors, list) else []
    if "RATE_LIMITED" in kinds:
        # Every later request would be refused as well.
        error = ReviewError("GitHub's GraphQL rate limit is exhausted")
        error.certain = True
        raise error
    if partial and isinstance(answer, dict) and isinstance(answer.get("data"), dict):
        return answer["data"]
    if not isinstance(answer, dict) or errors or not isinstance(answer.get("data"), dict):
        error = refusal("GitHub refused the review thread request")
        # Only an explicit refusal certainly applied nothing; an untyped error or an execution
        # timeout may come after a mutation took effect.
        error.certain = bool(kinds) and all(kind in REFUSALS for kind in kinds)
        raise error
    return answer["data"]


def own_thread(first, me):
    """The forge thread's opening comment, when it is this reviewer's inline comment."""
    body, path, line = first.get("body"), first.get("path"), first.get("line")
    if not (isinstance(body, str) and safe_path(path) and type(line) is int and line > 0):
        return None
    marker = MARKER.search(body)
    if not marker or first.get("author") != me:
        return None
    return dict(head=marker[1], path=path, line=line, body=body)


def summarize(thread, notes, me, total):
    """Replies and follow-ups of a thread: notes after the first, visible ones only."""
    thread.update(replied=False, followups=[], complete=total == len(notes) + 1, hidden_word=False)
    for note in notes:
        if note["author"] == me:
            # Its own follow-ups count even when someone minimized them, so none is posted again.
            # A minimized last word is not one the thread can be resolved on.
            if found := FOLLOWUP.search(note["body"]):
                thread["followups"].append((found[1], found[2]))
                thread["hidden_word"] = note["hidden"]
        elif not note["hidden"]:
            thread["replied"] = True
    return thread


def comment_id(row):
    """A review comment's REST id. `databaseId` is a 32-bit Int that GitHub nulls once ids pass
    2^31; `fullDatabaseId` is the BigInt, sent as a decimal string."""
    full = row.get("fullDatabaseId")
    if isinstance(full, (str, int)) and not isinstance(full, bool) and re.fullmatch(r"[1-9][0-9]{0,18}", str(full)):
        return int(full)
    legacy = row.get("databaseId")
    return legacy if type(legacy) is int and legacy > 0 else None


def github_node(node, me):
    """A review thread of this reviewer's own, read from its GraphQL node, or None."""
    comments = (node or {}).get("comments") or {}
    rows = comments.get("nodes")
    if not isinstance(rows, list) or not rows or not isinstance(node.get("id"), str):
        return None
    if not all(isinstance(row, dict) for row in rows):
        return None  # A comment GitHub could not return: the thread cannot be read whole.
    notes = []
    for row in rows:
        author = row.get("author") or {}
        notes.append(dict(author=author.get("databaseId") if author.get("__typename") == "Bot" else None,
                          body=str(row.get("body") or ""), hidden=row.get("isMinimized") is True,
                          path=row.get("path"), line=row.get("originalLine"), id=comment_id(row)))
    if notes[0]["hidden"] or type(notes[0]["id"]) is not int:
        return None
    thread = own_thread(notes[0], me)
    if thread is None:
        return None
    if not isinstance(node.get("isResolved"), bool):
        return None  # Not known whether it is resolved: the thread is left alone.
    thread.update(id=node["id"], reply_to=notes[0]["id"], resolved=node["isResolved"])
    return summarize(thread, notes[1:], me, comments.get("totalCount"))


def github_threads(client, headers, slug, number, me):
    owner, name = slug.split("/")
    after, found = None, []
    for _ in range(PAGES):
        data = graphql(client, headers, THREADS_QUERY, {"owner": owner, "name": name, "number": number, "after": after},
                       partial=True)
        threads = (((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {})
        nodes = threads.get("nodes")
        if not isinstance(nodes, list):
            raise ReviewError("Invalid GitHub review thread list")
        for node in nodes:
            if thread := github_node(node, me):
                found.append(thread)
        info = threads.get("pageInfo") or {}
        if not isinstance(info.get("hasNextPage"), bool):
            raise ReviewError("Invalid GitHub review thread list")  # A list that may go on is not taken as whole.
        if not info["hasNextPage"]:
            return found
        after = info.get("endCursor")
        if not isinstance(after, str):
            raise ReviewError("Invalid GitHub review thread list")
    raise ReviewError("Too many GitHub review threads to reconcile")


def bounded(response):
    if response.is_error:
        response.read()  # An error's body can name a secondary rate limit; see systemic().
    response.raise_for_status()
    data = b""
    for chunk in response.iter_bytes():
        data += chunk
        if len(data) > FILE_LIMIT:
            raise ReviewError("The file is too large to compare")
    return data


def read_file(client, headers, url, params=None, extra=None):
    """A file's text at the head, None when it is not there, or ReviewError when it cannot be compared."""
    with client.stream("GET", url, headers={**headers, **(extra or {})}, params=params) as response:
        if response.status_code == 404:
            return None
        data = bounded(response)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReviewError("The file is not text") from error


class GitHub:
    def __init__(self, client, headers, slug, number, me):
        self.client, self.headers, self.slug, self.number, self.me = client, headers, slug, number, me

    def threads(self):
        return github_threads(self.client, self.headers, self.slug, self.number, self.me)

    def read(self, path, head):
        url = f"https://api.github.com/repos/{self.slug}/contents/{quote(path)}"
        return read_file(self.client, self.headers, url, {"ref": head}, {"Accept": "application/vnd.github.raw+json"})

    def reply(self, thread, body):
        url = f"https://api.github.com/repos/{self.slug}/pulls/{self.number}/comments/{int(thread['reply_to'])}/replies"
        self.client.post(url, headers=self.headers, json={"body": body}).raise_for_status()

    def current(self, thread):
        """The thread as the forge has it now, or None when it can no longer be read as ours."""
        try:
            node = graphql(self.client, self.headers, THREAD_QUERY, {"id": thread["id"]}, refusal=Refused,
                           partial=True).get("node")
        except Refused as error:
            if not error.certain:
                # An untyped error with no data, as an execution timeout: not about this thread.
                raise ReviewError("GitHub could not read the review thread") from error
            raise
        return github_node(node, self.me) if isinstance(node, dict) else None

    def resolve(self, thread):
        data = graphql(self.client, self.headers, RESOLVE_MUTATION, {"id": thread["id"]}, refusal=Refused)
        if (((data.get("resolveReviewThread") or {}).get("thread") or {}).get("isResolved")) is not True:
            raise Refused("GitHub did not resolve the review thread")


# ---- GitLab ----

class GitLab:
    def __init__(self, client, headers, base, slug, number):
        self.client, self.headers, self.number = client, headers, number
        self.project = f"{base}/projects/{quote(slug, safe='')}"
        response = client.get(f"{base}/user", headers=headers)
        response.raise_for_status()
        me = response.json().get("id") if isinstance(response.json(), dict) else None
        if type(me) is not int or me <= 0:
            raise ReviewError("Could not identify the reviewer identity on the change")
        self.me = me

    def discussions(self):
        url = f"{self.project}/merge_requests/{self.number}/discussions"
        for page in range(1, GITLAB_PAGES + 1):
            response = self.client.get(url, headers=self.headers, params={"page": page, "per_page": 100})
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list):
                raise ReviewError("Invalid GitLab discussion list")
            yield from (row for row in rows if isinstance(row, dict))
            if len(rows) < 100:
                return
        raise ReviewError("Too many GitLab discussions to reconcile")

    def threads(self):
        found = []
        for row in self.discussions():
            raw = row.get("notes") if isinstance(row.get("notes"), list) else []
            notes = [note for note in raw if isinstance(note, dict)]
            if not notes or not isinstance(row.get("id"), str) or not re.fullmatch(r"[0-9a-f]{1,64}", row["id"]):
                continue
            if thread := self.parse(row, notes, len(raw)):
                found.append(thread)
        return found

    def parse(self, row, notes, total):
        """`total` counts every note GitLab listed: one it could not return makes the thread incomplete."""
        first = notes[0]
        body = str(first.get("body") or "")
        marker = MARKER.search(body)
        # GitLab moves an active note's `position` to the latest version; the one it was placed
        # at is kept as `original_position`. The ledger knows the line at the marker's head.
        positions = [p for p in (first.get("original_position"), first.get("position")) if isinstance(p, dict)]
        position = next((p for p in positions if marker and p.get("head_sha") == marker[1]), None)
        if position is None:
            return None
        author = (first.get("author") or {}).get("id")
        thread = own_thread(dict(body=body, path=position.get("new_path"), line=position.get("new_line"),
                                 author=author), self.me)
        if thread is None or first.get("resolvable") is not True or not isinstance(first.get("resolved"), bool):
            return None  # Not ours, or not known whether it is resolved: left alone.
        thread.update(id=row["id"], reply_to=row["id"], resolved=first["resolved"])
        replies = [dict(author=(note.get("author") or {}).get("id"), body=str(note.get("body") or ""),
                        hidden=note.get("system") is True) for note in notes[1:]]
        return summarize(thread, replies, self.me, total)

    def current(self, thread):
        """The thread as the forge has it now, or None when it can no longer be read as ours."""
        url = f"{self.project}/merge_requests/{self.number}/discussions/{thread['id']}"
        response = self.client.get(url, headers=self.headers)
        response.raise_for_status()
        row = response.json()
        raw = row.get("notes") if isinstance(row, dict) and isinstance(row.get("notes"), list) else []
        notes = [note for note in raw if isinstance(note, dict)]
        return self.parse(row, notes, len(raw)) if notes and row.get("id") == thread["id"] else None

    def read(self, path, head):
        url = f"{self.project}/repository/files/{quote(path, safe='')}/raw"
        return read_file(self.client, self.headers, url, {"ref": head})

    def reply(self, thread, body):
        url = f"{self.project}/merge_requests/{self.number}/discussions/{thread['id']}/notes"
        self.client.post(url, headers=self.headers, json={"body": body}).raise_for_status()

    def resolve(self, thread):
        url = f"{self.project}/merge_requests/{self.number}/discussions/{thread['id']}"
        response = self.client.put(url, headers=self.headers, params={"resolved": "true"})
        response.raise_for_status()


# ---- The run ----

def ledger_view(state, plan):
    with outcomes.ledger(state, persist=False) as db:
        project, number = plan["project"], plan["number"]
        derived = outcomes.derive(db, project, number)
        citations = outcomes.sightings(db, project, number)[2]
    return derived, citations


def reconcile(address, report, project, plan, evidence_args, state, totals, *, before_post=None):
    _, head, findings, shown, complete = evidence_args
    number = int(address.rsplit("#", 1)[1])
    provider, slug, base = forge_status.change(address, report["source"])
    if project.provider != provider or project.slug != slug or project.change_url(number) != report["source"]:
        raise ReviewError("The thread target is not a configured review project")
    derived, citations = ledger_view(state, plan)
    digests = {outcomes.digest(f) for f in findings}
    prepared = prepare(shown)
    directory = state / "thread-reconciliation"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    change = hashlib.sha256(json.dumps([project.key, number]).encode()).hexdigest()
    key = hashlib.sha256(json.dumps([project.key, number, head]).encode()).hexdigest()
    # One run at a time per change: the receipts of its resolutions are the change's, not a head's.
    with (directory / (change + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        receipts = directory / (key + ".receipts")
        held = set(receipts.read_text().split()) if receipts.is_file() else set()
        # Threads this reviewer resolved. One found open again was reopened by someone, and stays open.
        resolutions = directory / (change + ".resolved")
        resolved = set(resolutions.read_text().split()) if resolutions.is_file() else set()
        me = reviewer(project, address, report) if provider == "github" else None
        with forge_status.connection(address, report["source"], project.checkout) as (client, _, _, _, headers):
            forge = connect(provider, client, headers, base, slug, number, me)
            files = {}

            def read(path):
                if path not in files:
                    try:
                        files[path] = forge.read(path, head)
                    except (ReviewError, httpx.HTTPError, httpx.StreamError) as error:
                        if systemic(error):
                            raise Systemic() from error
                        files[path] = error  # Read once: every thread on this file is then ambiguous.
                if isinstance(files[path], Exception):
                    raise ReviewError("The file at the head could not be compared") from files[path]
                return files[path]

            def verdict(sighting):
                try:
                    return evidence(sighting, citations[sighting], head=head, digests=digests, shown=shown,
                                    complete=complete, read=read, prepared=prepared)
                except Systemic as error:
                    raise error.__cause__ from None  # The run stops as failed, not this thread as ambiguous.
                except (ReviewError, httpx.HTTPError, httpx.StreamError):
                    return "ambiguous"

            def guard(body):
                if before_post is not None:
                    try:
                        before_post()
                    except ReviewError as error:
                        raise Stale(str(error)) from error
                # The library's head, visibility and outbound-text checks, as for the summary.
                try:
                    check_publication(project, number, head, body)
                except ReviewError:
                    try:
                        current = run_forge("change", project, numbers=[number]).get("headSha")
                    except Exception as error:
                        # The forge cannot even be read: every later write would fail the same way.
                        raise ReviewError("the forge could not confirm the head") from error
                    if not valid_sha(current):
                        # Without the head, a refusal cannot be told from a moved change.
                        raise ReviewError("the forge could not confirm the head")
                    if current != head:
                        raise Stale("the change moved on since the review") from None
                    raise Refused("the publication policy refused it") from None

            def refused(write, what, count):
                """True when this one write was turned down: by the publication policy, a 4xx or a GraphQL refusal.

                A credential without the right to resolve, as a GitLab Reporter, or a locked
                conversation: that thread stays as it is, the next head tries again, and the
                other threads go on. A server error or a lost connection stops the run.
                """
                try:
                    write()
                except httpx.HTTPStatusError as error:
                    if systemic(error):
                        raise
                    reason = f"HTTP {error.response.status_code}"
                except Refused as error:
                    reason = str(error)
                else:
                    return False
                log.warning("A review thread %s on %s was refused (%s)", what, address, reason)
                totals[count] = totals.get(count, 0) + 1
                return True

            for thread in forge.threads():
                if thread["resolved"]:
                    # Whoever resolved it, the resolution stands and the thread is not read further.
                    # It is remembered as resolved, so if someone reopens it, it stays theirs.
                    totals["already-resolved"] = totals.get("already-resolved", 0) + 1
                    seen = hashlib.sha256(thread["id"].encode()).hexdigest()[:24]
                    if seen not in resolved:
                        resolved.add(seen)
                        private_file(resolutions, "\n".join(sorted(resolved)))
                    continue
                if thread["head"] == head:
                    continue  # Opened by this head's own review.
                state_now = classify(thread, derived, citations, verdict)
                totals[state_now] = totals.get(state_now, 0) + 1
                followup, resolve = plan_action(thread, state_now, head)
                # One follow-up per thread and head, whatever this run's verdict.
                receipt = hashlib.sha256(thread["id"].encode()).hexdigest()[:24]

                name = hashlib.sha256(thread["id"].encode()).hexdigest()[:24]
                if resolve and name in resolved:
                    resolve = False  # Someone reopened a thread seen resolved: theirs to close.
                if followup and receipt not in held:
                    # A reopened thread is left to its participants, and the follow-up says so.
                    body = followup_body(head, thread["path"], followup, thread["replied"] or name in resolved)

                    def reply():
                        guard(body)
                        forge.reply(thread, body)
                    if not refused(reply, "follow-up", "reply_refused"):
                        totals["followed_up"] = totals.get("followed_up", 0) + 1
                        held.add(receipt)
                        private_file(receipts, "\n".join(sorted(held)))
                    elif resolve:
                        continue  # A thread is resolved only after its follow-up.
                if resolve:
                    def resolution():
                        # Read again just before: a reply or a resolution since the list was read wins,
                        # and the reviewer's last word on the thread must be the fixed follow-up.
                        now = forge.current(thread)
                        if now is not None and now["resolved"] and name not in resolved:
                            # Resolved since the list was read: remembered, so a reopen stays theirs.
                            resolved.add(name)
                            private_file(resolutions, "\n".join(sorted(resolved)))
                        if (now is None or now["resolved"] or now["replied"] or not now["complete"]
                                or not now["followups"] or now["followups"][-1][1] != "fixed" or now["hidden_word"]):
                            return False
                        # The head and policy checks come after that read, right before the write,
                        # so a push during the read stops the resolution.
                        guard(f"Resolved by the review of `{head}`.")
                        # Recorded before the write: a resolution whose answer is lost still counts
                        # as this reviewer's, so a later reopen is respected.
                        resolved.add(name)
                        private_file(resolutions, "\n".join(sorted(resolved)))
                        try:
                            forge.resolve(thread)
                        except Exception as error:
                            # Certainly not applied (never sent, or refused): not this reviewer's
                            # resolution, so the next run tries again. A read timeout or a server
                            # error may have applied it, and the record stays.
                            if unsent(error):
                                resolved.discard(name)
                                private_file(resolutions, "\n".join(sorted(resolved)))
                            raise
                        return True
                    done = []
                    if not refused(lambda: done.append(resolution()), "resolution", "resolve_refused") and done[0]:
                        totals["resolved"] = totals.get("resolved", 0) + 1


def outcome(args, report, plan, *, before_post=None):
    """Keys for the report. Reconciliation never changes the review's own result or exit code."""
    totals = {}
    try:
        if not requested(args, report, plan):
            return {"thread_reconciliation": "skipped"}
        reconcile(args.change, report, args.forge_project, plan, args.outcome_evidence, state_dir(), totals,
                  before_post=before_post)
        result = "done"
    except Stale as error:
        log.warning("Review threads of %s were not reconciled (%s)", args.change, error)
        result = "stale"
    except Exception as error:
        reason = str(error) if isinstance(error, ReviewError) else (
            f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__)
        log.warning("Review thread reconciliation for %s stopped (%s)", args.change, reason)
        result = "failed"
    return {"thread_reconciliation": result, "threads_resolved": totals.pop("resolved", 0),
            "threads_followed_up": totals.pop("followed_up", 0),
            "threads_resolve_refused": totals.pop("resolve_refused", 0),
            "threads_reply_refused": totals.pop("reply_refused", 0), "thread_states": totals}
