"""Reconcile the reviewer's own inline threads after an independent re-review. Opt-in per project.

After a re-review of a new head has posted its summary and recorded its findings in the ledger,
this lists the change's review threads (GitHub) or discussions (GitLab) through the forge helper,
keeps those the reviewer itself opened with an inline comment, and decides from current-head
evidence what happened to each one's finding:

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
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import quote

import httpx

from . import forge_status, outcomes
from .credentials import private_file
from .inline import reviewer
from .scanners import fence, safe_path
from .setup import state_dir
from .source import ReviewError, check_publication, publication, run_forge, valid_sha

log = logging.getLogger(__name__)
SHA = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
# The library ends each inline comment with this marker (forgechange inlineMarker).
MARKER = re.compile(r"\n\n<!-- assay:inline-comment key=([0-9a-f]{24}) head=(" + SHA + r") -->\Z")
FOLLOWUP = re.compile(r"<!-- assay:thread-followup head=(" + SHA + r") state=(fixed|raised-again) -->")
# Caps the library uses for the two code spans of an inline comment (inline.CAPS).
CAPS = (255, 2000)
FILE_LIMIT = 1 << 20
# A partial review left files out, and moved code could be in one of them.
COMPLETE_STATES = ("reviewed",)
KEPT = ("raised-again", "moved", "out-of-scope", "unchanged", "ambiguous")
# A quoted line with at least this many characters besides spaces is a line of code.
CODE_LINE = 8
# What starts and ends a comment that can span lines, in any language, and in those a file's name tells.
BLOCKS = (("/*", "*/"), ("<!--", "-->"))
OCAML, HASKELL, JINJA, POWERSHELL, LUA = ("(*", "*)"), ("{-", "-}"), ("{#", "#}"), ("<#", "#>"), ("--[[", "]]")
OWN_BLOCKS = {".ml": OCAML, ".mli": OCAML, ".fs": OCAML, ".fsi": OCAML, ".pas": OCAML, ".hs": HASKELL, ".elm": HASKELL,
              ".html": JINJA, ".htm": JINJA, ".jinja": JINJA, ".jinja2": JINJA, ".j2": JINJA, ".twig": JINJA, ".tpl": JINJA,
              ".ps1": POWERSHELL, ".psm1": POWERSHELL, ".lua": LUA}
# Where `--` starts a comment. Elsewhere it is an option or an operator, and part of the code.
DASHED = {".sql", ".lua", ".hs", ".elm"}
# Any comment, by what starts it and what is read again behind it: a line's end is still to be read.
COMMENTS = [(re.compile(start), re.compile(end)) for start, end in (
    *((re.escape(opener), re.escape(closer)) for opener, closer in (*BLOCKS, OCAML, HASKELL, JINJA, POWERSHELL, LUA)),
    (r"\{\s*/\*", r"\*/\s*\}"),  # A comment in JSX, in braces of its own.
    ("//|#|--", r"(?=\n)"))]
OPENS = "/<({#-"

class Stale(ReviewError):
    """The change moved on, so this head's evidence no longer describes it."""


class Systemic(Exception):
    """A forge error during an evidence read that would refuse every later request too."""


class Refused(ReviewError):
    """The library or the forge turned this one write down; the thread is as it was."""


class NotSent(ReviewError):
    """The helper stopped before the resolution was sent, so the thread is as it was."""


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


def blocks(path):
    """What starts and ends a comment that can span lines in the file."""
    own = OWN_BLOCKS.get(PurePosixPath(path).suffix.lower())
    return (*BLOCKS, own) if own else BLOCKS


def line_marks(path):
    """What starts a comment to the end of its line in the file."""
    return ("#", "//", "--") if PurePosixPath(path).suffix.lower() in DASHED else ("#", "//")


def code_of(line, path=""):
    """The code of one line: what stands before a comment that starts outside a string."""
    quote, at, marks = "", 0, line_marks(path)
    while at < len(line):
        char = line[at]
        if quote:
            if char == "\\":
                at += 1  # An escaped character, of an escaped quote especially, is not the string's end.
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif line.startswith(marks, at):
            return line[:at]
        at += 1
    return line


def readings(line, path):
    """The code of one line as code_of() reads it, and as it is if a mark behind a space starts a comment
    whatever quote marks stand before it: a prime in a Haskell name, a lifetime in Rust or a separator in
    a C++ number opens no string. Too short a reading only keeps a thread open."""
    spaced = re.search(r"(?:^|\s)(?:" + "|".join(line_marks(path)) + ")", line)
    return {code_of(line, path), line[:spaced.start()] if spaced else line}


def among_comments(lines, code, short=()):
    """Whether the code is in `lines` ({number: text}) with comments put inside it: "unchanged" when a
    line of `code` is there, "ambiguous" when only one of `short` is, as a line of its own, else None.

    No language's rules are followed: whatever looks like a comment, in a string too, may be skipped
    or may be read as code. A comment put inside a line is found whatever stands before it in the
    file, and a false match only keeps a thread open.

    One pass over the text, whatever it holds. Bit n of `state` says that the text up to here ends
    with the first n + 1 characters of a pattern; the patterns stand one after the other.
    """
    text = "\n" + "\n".join(lines[n].removesuffix("\n") for n in sorted(lines)) + "\n"
    patterns = [("unchanged", "".join(line.split())) for line in code]
    patterns += [("ambiguous", "\n" + line + "\n") for line in short]
    places, starts, ends, size = {}, 0, {"unchanged": 0, "ambiguous": 0}, 0
    for kind, pattern in patterns:
        starts |= 1 << size
        for char in pattern:
            places[char] = places.get(char, 0) | 1 << size
            size += 1
        ends[kind] |= 1 << size - 1
    found, state, after, closing = 0, 0, {}, {}  # `after` holds the states to take up behind a comment.
    for at, char in enumerate(text):
        state |= after.pop(at, 0)
        if state and char in OPENS:
            for opener, closer in COMMENTS:
                if begin := opener.match(text, at):
                    if closer not in closing or closing[closer] and closing[closer].start() < begin.end():
                        closing[closer] = closer.search(text, begin.end())  # Once for each, going forward.
                    if closing[closer]:
                        behind = closing[closer].end()
                        after[behind] = after.get(behind, 0) | state
        if char == "\n":
            state |= (state << 1 | starts) & places.get(char, 0)
        elif not char.isspace():
            state = (state << 1 | starts) & places.get(char, 0)
        found |= state
    return next((kind for kind, last in ends.items() if found & last), None)


def inside_comment(rows, start, path):
    """Whether line `start` of a file is within a comment that began on a line before it: one is opened
    there and none closed since, and one is closed from the line on. What only looks like an opener, a
    glob such as `src/*`, can pass for one. A comment nested in another is not followed."""
    before = "\n".join(rows[n] for n in range(1, start))
    behind = "\n".join(rows[n] for n in range(start, len(rows) + 1))
    for opener, closer in blocks(path):
        at = 0
        while (begin := before.find(opener, at)) >= 0 and (end := before.find(closer, begin + len(opener))) >= 0:
            at = end + len(closer)
        if begin >= 0 and closer in behind:
            return True
    return False


def prepare(shown):
    """Each shown file's text as compared, computed once for a run."""
    return {path: flat(lines) for path, lines in shown.items()}


def evidence(sighting, cited, *, head, digests, shown, complete, read, prepared=None):
    """What the review of `head` shows about the open sighting of a thread."""
    seen_at, path, start, end, digest = sighting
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
    coded = [part for line in wanted for part in readings(line, path)]
    if any(mark in line for line in wanted for marks in blocks(path) for mark in marks):
        # A block comment is on a quoted line, and one line does not tell where it ends: the code
        # of the line after it may be in the comment. Nothing tells an edit to the comment from a
        # fix.
        return "ambiguous"
    # Lines of code the quote has: the code of a line, without a comment beside it, where that is
    # eight or more characters. Short lines such as `try:` or `return` prove nothing, so a fix that
    # leaves them in place still reads as one. What is looked for is the code alone, so a change to
    # the comment beside it does not hide a line that is still there.
    code = [part for part in coded if len("".join(part.split())) >= CODE_LINE]
    if not code:
        # No line of the quote can be looked for on its own, so nothing tells an edit to a comment
        # beside the code from a fix: too short to tell.
        return "ambiguous"
    if any(contains({}, wanted, prepared=text) or any(contains({}, [line], prepared=text) for line in code)
           or among_comments(shown[other], code) for other, text in prepared.items() if other != path):
        # The quote, or a line of code it quoted, is in another file the patch shows: the code the
        # thread quoted is not gone, wherever it went.
        return "moved"
    content = read(path, head)
    if content is None:
        return "out-of-scope"
    lines = file_lines(content)
    text = flat(lines)
    if contains({}, wanted, prepared=text) or any(contains({}, [line], prepared=text) for line in code):
        # The quote, or a line of code it quoted, is still in the file: a change to one line of it,
        # a comment beside the code, does not make the code it quoted gone.
        return "unchanged"
    short = {"".join(part.split()) for part in coded if 0 < len("".join(part.split())) < CODE_LINE}
    if (written := among_comments(lines, code, short)):
        # Still in the file, with a comment put inside it since. Or a line of the quote too short to be
        # looked for is a line of the file. It may be the quoted one, left as it was beside a change to
        # the rest of the quote, so nothing says the quote is gone.
        return written
    old = read(path, seen_at)
    rows = file_lines(old) if old else {}
    if flat({n: rows.get(n, "") for n in range(start, end + 1)}) != "".join(words(wanted)).replace(" ", ""):
        return "ambiguous"  # The quote cannot be placed in the file it was taken from.
    if inside_comment(rows, start, path):
        # The quote is from the middle of a long comment, whose lines carry no mark of it. Only words changed.
        return "ambiguous"
    return "fixed"


def expected_body(cited):
    return "\n\n".join(fence(part, cap) for part, cap in zip((cited.get("title"), cited.get("message")), CAPS))


def comment_key(head, path, line, body):
    """The key the library puts in an inline comment's marker (forgechange InlineCommentKey): a digest of
    the head, the path before a rename, which the reviewer does not send, the path, the line and the text."""
    return hashlib.sha256("\0".join(("assay-inline-v1", head, "", path, str(line), body)).encode()).hexdigest()[:24]


def matches(thread, sighting, cited):
    """Whether a forge thread is the inline comment of this sighting: same head, place and finding text.

    The place is the one in the marker's key, the line the comment was written for. The line the forge
    reports is not used: it can move with the code above it, onto another finding with the same text.
    """
    seen_at, path, start, _, _ = sighting
    if not isinstance(cited, dict) or not isinstance(cited.get("title"), str) or not isinstance(cited.get("message"), str):
        return False
    body, expected = thread["body"], expected_body(cited)
    marker = MARKER.search(body)
    return (seen_at == thread["head"] and path == thread["path"]
            and marker[1] == comment_key(seen_at, path, start, expected)
            and body[:marker.start()].endswith(expected))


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
    if any(at == head for at, _ in posted) or (posted and posted[-1][1] == followup):
        followup = None
    # Resolved only when the reviewer's last word on it is, or is about to be, that it was fixed.
    told = followup == "fixed" or bool(posted and posted[-1][1] == "fixed")
    return followup, state == "fixed" and not replied and told


def unsent(error):
    """Whether a failed resolution certainly did not take effect: the helper stopped before it was
    sent, or the library or the forge turned it down."""
    return isinstance(error, (NotSent, Refused))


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
    """Every forge call reconciliation makes. Helper implements it for both forges.

    Errors: httpx.HTTPStatusError and transport errors as the file read's API answers; ReviewError
    for an answer that cannot be used; Refused for a write turned down; NotSent for a resolution
    stopped before it was sent.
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


def own_thread(first, me):
    """The forge thread's opening comment, when it is this reviewer's inline comment."""
    body, path, line = first.get("body"), first.get("path"), first.get("line")
    if not (isinstance(body, str) and safe_path(path) and type(line) is int and line > 0):
        return None
    marker = MARKER.search(body)
    if not marker or first.get("author") != me:
        return None
    return dict(head=marker[2], path=path, line=line, body=body)


def summarize(thread, notes, me, complete):
    """Replies and follow-ups of a thread: every listed note after the first is visible."""
    thread.update(replied=False, followups=[], complete=complete)
    for note in notes:
        if note["author"] == me:
            # Its own follow-ups count, so none is posted again.
            if found := FOLLOWUP.search(note["body"]):
                thread["followups"].append((found[1], found[2]))
        else:
            thread["replied"] = True
    return thread


def shaped(row, me):
    """One thread of the library's listing in own_thread() and summarize() shape, or None when it is
    not this reviewer's inline comment or cannot be read as a thread: left alone, with nothing posted."""
    if not isinstance(row, dict) or not isinstance(row.get("first"), dict) or not isinstance(row.get("replies"), list):
        return None
    first, replies = row["first"], row["replies"]
    if (not isinstance(row.get("id"), str) or not all(isinstance(note, dict) for note in replies)
            or not all(type(note.get(key)) is int for note in [first, *replies] for key in ("id", "authorId"))
            or not all(isinstance(note.get(key), str) for note in [first, *replies] for key in ("body",))):
        return None
    thread = own_thread(dict(body=first["body"], path=row.get("path"), line=row.get("line"), author=first["authorId"]), me)
    if thread is None or type(row.get("resolved")) is not bool:
        return None  # Not ours, or not known whether it is resolved: left alone.
    thread.update(id=row["id"], resolved=row["resolved"],
                  # What the reviewer read of the replies: the library refuses a resolution on a
                  # reply by anyone else that is not among them.
                  reply_ids=[note["id"] for note in replies if note["authorId"] == me])
    notes = [dict(author=note["authorId"], body=note["body"]) for note in replies]
    return summarize(thread, notes, me, row.get("complete") is True)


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


# ---- Both forges, through the helper ----

class Helper:
    """Every forge call reconciliation makes, through pr-agent-forge. Assay's forge library lists,
    replies to and resolves review threads, with its own checks of the head, the visibility, the
    outbound text and the thread's owner, and leaves the same checks to the caller for the
    publication policy before each write (see guard()). The library has no file read, so a file at
    the head is still read from the forge's API with the reviewer credential.

    What the library reports shapes the threads. It lists visible comments only and says nothing of
    minimized ones, so a reply someone minimized counts as a reply, and the reviewer's own minimized
    follow-up as its last word. On GitHub it reports a thread's line on the current diff, and the line
    it was opened at only once the diff no longer has it, so matches() goes by the marker's key. Its
    comment ids are GitHub's 32-bit `databaseId`, which
    comes back empty past 2^31: the library then refuses to write on the thread, and the refusal counts.

    Errors: ReviewError for an answer that cannot be used, or a reply the helper stopped on, which ends
    the run; Refused for a write turned down; NotSent for a resolution stopped before it was sent;
    Stale for a listing the library refused because the change has left the head, once the forge says so.
    File reads answer with httpx errors, as the forge's API does.
    """

    def __init__(self, project, client, headers, base, number, me, head):
        self.project, self.client, self.headers, self.number, self.me, self.head = project, client, headers, number, me, head
        self.base = base

    def call(self, verb, **fields):
        return run_forge(verb, self.project, numbers=[self.number], extra=dict(Head=self.head, **fields))

    def threads(self):
        try:
            answer = self.call("review-threads")
        except ReviewError:
            # The library refuses to list a change that has left the head. That is the change moving on,
            # which the review of the new head takes up, when the forge says so. Anything else, a listing
            # refused at the same head or a forge that cannot say the head, stops the run as failed.
            if self.moved():
                raise Stale("the change moved on since the review") from None
            raise
        rows = answer.get("threads") if isinstance(answer, dict) else None
        if (not isinstance(rows, list) or type(answer.get("complete")) is not bool
                or not all(isinstance(row, dict) for row in rows)):
            raise ReviewError("Invalid review thread list")
        if not answer["complete"]:
            # The forge uses the same flag for truncated comments and truncated thread pagination.
            # Even when a returned thread has truncated comments, other threads may be missing.
            raise ReviewError("The review thread list is incomplete")
        return [found for row in rows if (found := shaped(row, self.me))]

    def moved(self):
        """True when the forge says the change is at another head. False at this head, and when the forge
        cannot be read: without the head, a refusal cannot be told from a moved change."""
        try:
            current = run_forge("change", self.project, numbers=[self.number]).get("headSha")
        except Exception:
            return False
        return valid_sha(current) and current != self.head

    def current(self, thread):
        """The thread as the forge has it now, or None when the listing no longer has it as ours.
        The library has no read of one thread: the change's threads are listed again."""
        return next((found for found in self.threads() if found["id"] == thread["id"]), None)

    def read(self, path, head):
        if self.project.provider == "github":
            url = f"https://api.github.com/repos/{self.project.slug}/contents/{quote(path)}"
            return read_file(self.client, self.headers, url, {"ref": head}, {"Accept": "application/vnd.github.raw+json"})
        project = f"{self.base}/projects/{quote(self.project.slug, safe='')}"
        return read_file(self.client, self.headers, f"{project}/repository/files/{quote(path, safe='')}/raw", {"ref": head})

    def write(self, verb, field, value):
        answer = self.call(verb, **{field: value})
        if not isinstance(answer, dict) or not isinstance(answer.get("outcome"), str):
            raise ReviewError("Invalid review thread write answer")
        reason = answer.get("error") if isinstance(answer.get("error"), str) else ""
        return answer["outcome"], reason

    def reply(self, thread, body):
        request = {**publication(self.project, self.number, self.head, body), "ThreadID": thread["id"], "AuthorID": self.me}
        outcome, reason = self.write("thread-reply", "ThreadReply", request)
        if outcome == "posted":
            return
        if outcome == "refused":
            raise Refused(reason or "the forge refused the reply")
        # Stopped on a forge operation that did not complete: the reply was not sent or its answer
        # was lost. A later read of the thread tells which, by the library's marker.
        raise ReviewError(f"the reply was not posted ({reason or outcome})")

    def resolve(self, thread):
        request = dict(Number=self.number, Head=self.head, ThreadID=thread["id"], AuthorID=self.me,
                       MaxVisibility=self.project.visibility, SeenReplies=thread["reply_ids"])
        outcome, reason = self.write("thread-resolve", "ThreadResolve", request)
        if outcome in ("resolved", "already-resolved"):
            return outcome  # `already-resolved`: someone resolved it between the read and the write.
        if outcome == "refused":
            raise Refused(reason or "the forge refused the resolution")
        if outcome == "failed-before-send":
            raise NotSent(f"the resolution was not sent ({reason})")
        # Sent and not confirmed: it may have taken effect, and the record of it stays.
        raise ReviewError(f"the resolution was not confirmed ({reason or outcome})")


def gitlab_user(client, headers, base):
    """The GitLab account the token posts as: the library takes it on trust there, so the listing
    needs it from the forge."""
    response = client.get(f"{base}/user", headers=headers)
    response.raise_for_status()
    me = response.json().get("id") if isinstance(response.json(), dict) else None
    if type(me) is not int or me <= 0:
        raise ReviewError("Could not identify the reviewer identity on the change")
    return me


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
        # Resolutions this reviewer began and did not see end, because a run stopped around the write.
        # Whether the forge applied one is not known, so it counts as this reviewer's, as a write that
        # was sent and whose answer was lost does: the thread is not resolved again, and a reopen
        # since is respected. A write the helper stopped before sending is not left here (see below).
        begun = directory / (change + ".begun")
        pending = set(begun.read_text().split()) if begun.is_file() else set()
        if pending:
            resolved |= pending
            private_file(resolutions, "\n".join(sorted(resolved)))
            private_file(begun, "")
            pending = set()
        with forge_status.connection(address, report["source"], project.checkout) as (client, _, _, _, headers):
            me = reviewer(project, address, report) if provider == "github" else gitlab_user(client, headers, base)
            forge = Helper(project, client, headers, base, number, me, head)
            files = {}

            def read(path, at):
                if (path, at) not in files:
                    try:
                        files[path, at] = forge.read(path, at)
                    except (ReviewError, httpx.HTTPError, httpx.StreamError) as error:
                        if systemic(error):
                            raise Systemic() from error
                        files[path, at] = error  # Read once: every thread on this file is then ambiguous.
                if isinstance(files[path, at], Exception):
                    raise ReviewError("The file could not be compared") from files[path, at]
                return files[path, at]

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
                """True when this one write was turned down: by the publication policy, the library or the forge.

                A credential without the right to resolve, as a GitLab Reporter, or a locked
                conversation: that thread stays as it is, the next head tries again, and the
                other threads go on. A server error or a lost connection stops the run.
                """
                try:
                    write()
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
                                or not now["followups"] or now["followups"][-1][1] != "fixed"):
                            return False
                        # The head and policy checks come after that read, right before the write,
                        # so a push during the read stops the resolution.
                        guard(f"Resolved by the review of `{head}`.")
                        def remember():
                            resolved.add(name)
                            private_file(resolutions, "\n".join(sorted(resolved)))

                        # Begun before the write and ended after it, in a record of their own: a run
                        # stopped around the write leaves the thread there, and the next run counts it
                        # among the reviewer's resolutions rather than send it again.
                        pending.add(name)
                        private_file(begun, "\n".join(sorted(pending)))
                        try:
                            # With the replies this read saw, which the library holds the thread to.
                            applied = forge.resolve(now)
                            remember()
                        except Exception as error:
                            if not unsent(error):
                                # Sent and not confirmed: it may have applied, and it counts as this
                                # reviewer's all the same, so a later reopen is respected.
                                remember()
                            # Certainly not applied, stopped before it was sent or turned down: not this
                            # reviewer's, and the next run tries again.
                            raise
                        finally:
                            pending.discard(name)
                            private_file(begun, "\n".join(sorted(pending)))
                        return applied
                    done = []
                    if not refused(lambda: done.append(resolution()), "resolution", "resolve_refused") and done[0]:
                        if done[0] == "already-resolved":
                            # Someone resolved it between the read and the forge's own check: remembered
                            # as resolved, so a reopen stays theirs, and not one of this reviewer's.
                            log.info("A review thread on %s was resolved by someone else before the review's resolution", address)
                        else:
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
