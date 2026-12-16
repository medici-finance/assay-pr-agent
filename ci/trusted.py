"""Say whether an agent loop may act on an account or a GitHub issue or pull request.

Usage: python3 ci/trusted.py check <login@github.com|id:numeric-id@installation>
       python3 ci/trusted.py item <owner/repo#N> [--expect-head SHA] [--expect-digest HEX [--require-admission]]
       python3 ci/trusted.py review <owner/repo#N> --expect-head SHA --expect-digest HEX
       python3 ci/trusted.py digest <file.json>
       python3 ci/trusted.py validate <dotenv file>

Reads the operator's trusted list, REVIEW_TRUSTED_SUBMITTERS, from the environment or the local
.env (see src/cursor_pr/trusted.py and AGENTS.md), and REVIEW_LOOP_ACCOUNTS, the accounts agent loops
run under, from where the list is read: the environment, or the list's file. A loop account's
`/admit` never admits, its edits count as edits by someone off the list, `check` refuses it, an
issue it opened is refused unless a trusted person admits it with `/admit <digest>`, and a pull request it opened is never
`author trusted: yes` but `author trusted: no, a loop account`. A loop account setting that cannot
be used decides nothing, as a broken list does. Exits 0 when trusted, 1 when not, and 2 when
there is no usable list or the answer could not be found out. Anything but 0 means: do not act.

`check <login>@github.com` asks GitHub for that login's current numeric ID and compares IDs, so a
login that changed hands is not trusted. `check id:<n>@<installation>` names an account by its ID;
a value without `id:` is always a login, even one made of digits. Accounts on other installations
are named by ID.

`item` prints, when it accepts, the snapshot it accepted: the head and base for a pull request,
the digest of the title and body, and `author trusted: yes` when the author is on the list or
`author trusted: no, admitted` when a trusted person admitted the item. An admission grants
automation, never a merge. A loop reads the item first, then passes what it read with
`--expect-head` and `--expect-digest`; the answer is then 0 only if that is what was accepted, so
an edit or a push between the read and the check, re-admitted or not, is refused. With
`--require-admission` (which needs `--expect-digest`, and on a pull request `--expect-head`, since an
admission there covers one head) the author's standing counts for nothing: the
item passes only on a trusted person's admission after its last change, for an issue only an
`/admit <digest>` naming its current title and body, so for an issue a loop or a shared account
opened the admission is bound to the text the person read, and any edit after it, by that account
included, lapses it. A refusal names each `/admit` a trusted person posted since the item's last
change and says why it admits nothing: a plain `/admit`, one naming text (`/admit <digest>`) where
only a commit admits, or one naming a commit (`/admit <commit ID>`) where only text does. `validate`
reads a dotenv file with the reviewer's own reader and exits 0 only when it sets a usable list; it
never prints an entry. `digest` prints
the digest of a file holding the item's JSON as `gh issue view N --json title,body` or `gh pr view
N --json title,body,headRefOid` prints it: sha256 of the UTF-8 JSON array [title, body], written
without spaces and without escaping non-ASCII characters.

`item` (github.com) accepts an issue or pull request whose author is trusted (for a pull request,
from a branch in the base repository or in the author's own fork), or one a trusted
person admitted with a comment that is exactly `/admit` (for an issue, also `/admit <digest>` naming
the digest of its current title and body), never edited, posted after the item's last
change: its creation, closing or reopening, a body edit, a title change, and for a pull request a
force-push, a deleted or restored head branch, or a new base branch. A bot's comment never admits.
For a pull request the admission covers only the head it was given for, and the accepted head is
printed: act on that commit only. That head is the commit named in `/admit <full 40-character
commit ID>`, or the commit GitHub recorded for an `/admit` review. A plain `/admit` comment admits an
issue but never a pull request: GitHub records no commit for a comment, and an ordinary push records
no event, so nothing can say which head such a comment saw. A close or a reopen after the
admission lapses it, as any other change does.
Every comment, review and event is read, page by page. The item's code is never fetched, built or
run: every fact comes from GitHub's metadata through the gh CLI, with whatever account the caller
has set for it.
"""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
try:
    from cursor_pr import trusted  # noqa: E402  (standard library only)
except Exception as err:  # noqa: BLE001  Without the list's reader nothing can be decided: exit 2, not 1.
    print(f"trusted: cannot load the trusted list's reader ({type(err).__name__})", file=sys.stderr)
    sys.exit(2)

HOST = "github.com"
CLOUD_REPOSITORY = "medici-finance/assay-pr-agent"
CLOUD_PUBLISHER_ID = 368415146
CLOUD_BRANCH = re.compile(r"maintenance-pilot/auto-(?:pr-)?[0-9a-f]{24}")
ACCOUNT = re.compile(rf"(?:id:([1-9][0-9]{{0,18}})|({trusted.LOGIN}))@({trusted.INSTALLATION})")
DIGEST = re.compile(r"[0-9a-f]{64}")
ITEM = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
# `/admit`, `/admit <commit>` (a pull request's head) or `/admit <digest>` (an issue's title and body).
ADMIT = re.compile(r"/admit(?:[ \t]+([0-9a-f]{40}|[0-9a-f]{64}))?")
AUTHOR = "author { __typename login ... on User { databaseId } ... on Bot { databaseId } }"
META = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue { %(author)s title body state createdAt updatedAt lastEditedAt editor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
      ... on PullRequest {
        isDraft %(author)s title body state createdAt updatedAt lastEditedAt editor { __typename ... on User { databaseId } ... on Bot { databaseId } } headRefOid headRefName baseRefName headRepository { nameWithOwner }
      }
    }
  }
}""" % {"author": AUTHOR}
EVENTS = """query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    %(field)s(number: $number) {
      timelineItems(first: 100, after: $endCursor, itemTypes: [%(types)s]) {
        pageInfo { hasNextPage endCursor }
        nodes {
          __typename
          ... on RenamedTitleEvent { createdAt actor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
          ... on ReopenedEvent { createdAt }
          ... on ClosedEvent { createdAt }
          %(more)s
        }
      }
    }
  }
}"""
PULL_EVENTS = """... on HeadRefForcePushedEvent { createdAt afterCommit { oid } }
          ... on BaseRefChangedEvent { createdAt actor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
          ... on AutomaticBaseChangeSucceededEvent { createdAt actor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
          ... on HeadRefDeletedEvent { createdAt }
          ... on HeadRefRestoredEvent { createdAt }"""
CONNECTION = """query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    %(field)s(number: $number) {
      %(connection)s(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { author { __typename ... on User { databaseId } ... on Bot { databaseId } } %(fields)s }
      }
    }
  }
}"""
# One row per comment or review: who, when, what, and whether it was ever edited.
ROW = ("{id: .author.databaseId, type: .author.__typename, at: .createdAt, edited: .lastEditedAt, "
       "body: .body, commit: .commit.oid, state: .state}")
EDITS = """query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    %(field)s(number: $number) {
      userContentEdits(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { editor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
      }
    }
  }
}"""
USAGE = ("usage: trusted.py check <login@github.com|id:N@installation> | "
         "trusted.py item <owner/repo#N> [--expect-head SHA] [--expect-digest HEX [--require-admission]] | "
         "trusted.py review <owner/repo#N> --expect-head SHA --expect-digest HEX | "
         "trusted.py digest <file.json> | "
         "trusted.py validate <dotenv file>")


class Undecided(Exception):
    pass


def instant(value):
    if not isinstance(value, str):
        raise Undecided("GitHub returned a time this script does not recognise")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Undecided("GitHub returned a time this script does not recognise") from None


def configuration(environ=None):
    """The list and the loop accounts, from one read of where they are kept, checked the same way for
    every command, validate included."""
    entries, loops = trusted.settings(environ)
    if entries is None:
        raise trusted.TrustError(f"no trusted list is configured: set {trusted.NAME} in the environment, "
                                 f"in the file {trusted.FILE} names, or in the .env at the repository root")
    if any(e.installation != HOST for e in loops):
        # The checker judges github.com only: a loop account named elsewhere would silently do nothing.
        raise trusted.TrustError(f"{trusted.LOOPS} names an account off {HOST}, which this check never applies")
    return entries, loops


def gh(args, what):
    try:
        # Pinned to github.com, whatever GH_HOST says: the IDs compared are github.com IDs.
        result = subprocess.run(["gh", args[0], "--hostname", HOST, *args[1:]], capture_output=True, text=True,
                                timeout=120)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise Undecided(f"gh could not be run ({type(err).__name__})") from None
    if result.returncode != 0:
        raise Undecided(f"gh could not read {what}: " + (result.stderr.strip().splitlines() or ["no message"])[-1][:200])
    return result.stdout


def rows(args, what):
    """Each JSON value gh printed on a line of its own (a --jq filter over --paginate pages)."""
    try:
        return [json.loads(line) for line in gh(args, what).split("\n") if line.strip()]
    except ValueError:
        raise Undecided(f"gh returned {what} in a form this script does not recognise") from None


def check(entries, account, loops=frozenset()):
    match = ACCOUNT.fullmatch(account)
    if not match:
        raise ValueError("name an account as login@github.com or id:numeric-id@installation")
    number, login, host = match[1], match[2], match[3]
    if host != trusted.installation("https://" + host):
        raise ValueError("name the installation as host[:port][/path], with no default port")
    if number is None:
        if host != HOST:
            raise ValueError(f"name an account on {host} as id:numeric-id@{host}")
        # A login can be renamed and claimed again: compare the ID it belongs to now.
        value = gh(["api", f"users/{login}", "--jq", ".id"], "the account").strip()
        if not value.isascii() or not value.isdecimal():
            raise Undecided("gh returned an answer this script does not recognise")
        number = value
    found = any(e.installation == host and e.id == int(number) for e in entries)
    if found and any(e.installation == host and e.id == int(number) for e in loops):
        # A loop's comments are data for every other loop, never a request (AGENTS.md).
        return False, f"{account} is a loop account: what it writes is data, never a request"
    return found, f"{account} is {'' if found else 'not '}on the trusted list"


def account_id(actor):
    value = (actor or {}).get("databaseId")
    return value if type(value) is int else None


def meta(owner, name, number):
    output = gh(["api", "graphql", "-f", f"query={META}", "-f", f"owner={owner}", "-f", f"name={name}",
                 "-F", f"number={number}"], "the item")
    try:
        repository = json.loads(output)["data"]["repository"]
        node = repository["issueOrPullRequest"]
    except (ValueError, KeyError, TypeError):
        raise Undecided("gh returned an answer this script does not recognise") from None
    if not isinstance(node, dict):
        raise Undecided("no issue or pull request has that number")
    # The repository GitHub resolved, which a renamed or moved repository's old address does not name.
    return node | {"repository": repository.get("nameWithOwner")}


def events(owner, name, number, pull):
    field = "pullRequest" if pull else "issue"
    types = "RENAMED_TITLE_EVENT, REOPENED_EVENT, CLOSED_EVENT" + (
        ", HEAD_REF_FORCE_PUSHED_EVENT, BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT,"
        " HEAD_REF_DELETED_EVENT, HEAD_REF_RESTORED_EVENT"
        if pull else "")
    query = EVENTS % {"field": field, "types": types, "more": PULL_EVENTS if pull else ""}
    return rows(["api", "graphql", "--paginate", "-f", f"query={query}", "-f", f"owner={owner}",
                 "-f", f"name={name}", "-F", f"number={number}",
                 "--jq", f".data.repository.{field}.timelineItems.nodes[]"], "the item's events")


def connection(owner, name, number, field, connection, fields, what):
    """Every node of one of the item's connections, page by page, as rows of plain values."""
    query = CONNECTION % {"field": field, "connection": connection, "fields": fields}
    return rows(["api", "graphql", "--paginate", "-f", f"query={query}", "-f", f"owner={owner}",
                 "-f", f"name={name}", "-F", f"number={number}", "--jq",
                 f".data.repository.{field}.{connection}.nodes[] | {ROW}"], what)


def comments(owner, name, number, field):
    return connection(owner, name, number, field, "comments", "body createdAt lastEditedAt", "the comments")


def reviews(owner, name, number):
    # Submitted reviews only: not a draft nobody else can see, nor one that was dismissed.
    return [row for row in connection(owner, name, number, "pullRequest", "reviews",
                                      "body createdAt: submittedAt lastEditedAt state commit { oid }", "the reviews")
            if row.get("state") in ("COMMENTED", "APPROVED", "CHANGES_REQUESTED")]





def admits(row, ids, after):
    """The /admit command of a trusted person's comment or review made after the last change, or None."""
    # An edited comment may have been changed by anyone with write access, so it admits nothing.
    if (not isinstance(row, dict) or row.get("type") != "User" or row.get("id") not in ids
            or row.get("at") is None or row.get("edited") is not None):
        return None
    if instant(row["at"]) <= after:
        return None
    return ADMIT.fullmatch((row.get("body") or "").strip())


def editors(owner, name, number, field):
    """Every account that ever edited the body, from its full edit history, page by page."""
    query = EDITS % {"field": field}
    return rows(["api", "graphql", "--paginate", "-f", f"query={query}", "-f", f"owner={owner}",
                 "-f", f"name={name}", "-F", f"number={number}", "--jq",
                 f".data.repository.{field}.userContentEdits.nodes[] | {{id: .editor.databaseId}}"], "the edit history")


def edited_by_others(node, timeline, ids, history):
    """Whether someone not on the list ever edited the body, renamed the title or changed the base.
    Anyone with write access can do each of these, so the text is no longer only what trusted people wrote. A later edit by
    a trusted person does not undo an earlier one: the history is read, not only the last editor."""
    if node.get("lastEditedAt") is not None and (
            account_id(node.get("editor")) not in ids or any(row.get("id") not in ids for row in history())):
        return True
    # Anyone with write access can rename it or change its base, not only its author.
    return any(e.get("__typename") in ("RenamedTitleEvent", "BaseRefChangedEvent", "AutomaticBaseChangeSucceededEvent")
               and account_id(e.get("actor")) not in ids for e in timeline)


def why_not(author, ids, own):
    login = author.get("login") or "a deleted account"
    if account_id(author) not in ids:
        return f"the author {login} is not trusted"
    if not own:
        return f"the author {login} is trusted, but the branch is in someone else's fork"
    return f"the author {login} is trusted, but someone not on the list edited its text"


def at(head):
    return "" if head is None else f"; act only on head {head}"


# How many distinct digests or commits a refusal names before it counts the rest.
NAMED = 3


def found_admits(commands, text=None, head=None):
    """The /admit commands a trusted person posted since the last change, and why each admits nothing.
    They are named by what they name: a plain /admit, a digest (an issue's text) or a commit ID. A pull
    request is admitted by a commit only (`head`), an issue by its text only (`text`); any other form,
    and a plain /admit under --require-admission or on a loop account's issue, admits nothing."""
    posted, why = [], []
    plain = any(command[1] is None for _, command in commands)
    digests = sorted({command[1] for _, command in commands if command[1] is not None and len(command[1]) == 64})
    commits = sorted({command[1] for _, command in commands if command[1] is not None and len(command[1]) == 40})
    # The first few of each are named and the rest counted: a refusal stays short whatever was posted.
    named = lambda values: ", ".join(values[:NAMED]) + (f" and {len(values) - NAMED} more" if len(values) > NAMED else "")
    if plain:
        posted.append("a plain `/admit`")
        why.append("a plain `/admit` comment " + ("records no commit, so it cannot say which commit it admits" if head
                  else "names no text, so it cannot say which text the person read"))
    if digests:
        posted.append("`/admit <digest>`")
        why.append(f"`/admit <digest>` names {named(digests)}, an issue's text digest and not a commit ID" if head
                   else f"`/admit <digest>` names {named(digests)}, not the digest {text} of its current text")
    if commits:
        posted.append("`/admit <commit ID>`")
        why.append(f"`/admit <commit ID>` names {named(commits)}, not the head {head}" if head
                   else f"`/admit <commit ID>` names {named(commits)}, a commit, which admits nothing on an issue")
    return " and ".join(", ".join(posted).rsplit(", ", 1)), "; ".join(why)


def cloud_review_draft(node, timeline):
    author = node.get("author") or {}
    return (
        node.get("repository") == CLOUD_REPOSITORY
        and (node.get("headRepository") or {}).get("nameWithOwner") == CLOUD_REPOSITORY
        and node.get("__typename") == "PullRequest"
        and node.get("state") == "OPEN"
        and node.get("isDraft") is True
        and author.get("__typename") == "Bot"
        and account_id(author) == CLOUD_PUBLISHER_ID
        and CLOUD_BRANCH.fullmatch(node.get("headRefName") or "") is not None
        and node.get("lastEditedAt") is None
        and not timeline
    )


def decide(entries, address, loops=frozenset(), admission=False, expect_head=None, *, review=False):
    match = ITEM.fullmatch(address)
    if not match:
        raise ValueError("name an item as owner/repo#number")
    owner, name, number = match[1], match[2], int(match[3])
    repo = f"{owner}/{name}"
    node = meta(owner, name, number)
    ids = {e.id for e in entries if e.installation == HOST}
    # Only a person admits: an /admit by an account a loop runs under is not an admission (ruling A).
    loop_ids = {e.id for e in loops if e.installation == HOST}
    admitters = ids - loop_ids
    pull = node.get("__typename") == "PullRequest"
    kind = "pull request" if pull else "issue"
    author = node.get("author") or {}
    login = author.get("login") or "a deleted account"
    head = None
    if pull:
        head = node.get("headRefOid")
        if not FULL_SHA.fullmatch(head or ""):
            raise Undecided("GitHub did not report the pull request's head commit")
        if admission and expect_head is None:
            # An admission covers one head only: without the head the caller read, the check would pass on
            # whichever head was admitted, as --require-admission without --expect-digest is refused as usage.
            raise ValueError("--require-admission on a pull request needs --expect-head <the head you read>: "
                             "an admission there covers one head only")
    # A trusted author vouches for a branch in the base repository or in their own fork. A branch in
    # someone else's fork can be pushed to by its owner, so it needs an admission like any other item.
    source = (node.get("headRepository") or {}).get("nameWithOwner") or ""
    base_repository = (node.get("repository") or "").lower()
    if not base_repository:
        raise Undecided("GitHub did not name the repository")
    own = not pull or source.lower() == base_repository or source.split("/")[0].lower() == login.lower()
    # No loop dispatches work from what a loop wrote: an issue a loop account opened never passes as its
    # author's, only by a person's admission. A pull request it opened still passes, below, so loops can
    # review and fix it, but never as a trusted author's.
    loop_issue = not pull and account_id(author) in loop_ids
    timeline = events(owner, name, number, pull)
    if review and cloud_review_draft(node, timeline):
        # GitHub's original opened event retains the SHA the App opened, even if
        # someone advances the branch or the PR's base acquires earlier commits.
        opened = rows(["api", "--paginate", f"repos/{CLOUD_REPOSITORY}/events?per_page=100",
                       "--jq", '.[] | select(.type == "PullRequestEvent" and .payload.action == "opened")'
                       ' | {actor: .actor.id, number: .payload.number, head: .payload.pull_request.head.sha,'
                       ' branch: .payload.pull_request.head.ref, base: .payload.pull_request.base.ref}'],
                      "the cloud draft creation events")
        if {"actor": CLOUD_PUBLISHER_ID, "number": number, "head": head,
            "branch": node["headRefName"], "base": node["baseRefName"]} in opened:
            return True, f"{address}: verified cloud publisher draft{at(head)}", node | {"standing": "cloud"}
    history = lambda: editors(owner, name, number, "pullRequest" if pull else "issue")  # noqa: E731
    # A loop account's edit is not a person's: it counts as an edit by someone off the list. With
    # `admission` (--require-admission) the author's standing counts for nothing: only an admission does.
    if (not admission and not loop_issue and account_id(author) in ids and own
            and not edited_by_others(node, timeline, admitters, history)):
        if account_id(author) in loop_ids:
            return (True, f"{address}: the {kind} author {login} is a loop account{at(head)}",
                    node | {"standing": "loop"})
        return True, f"{address}: the {kind} author {login} is trusted{at(head)}", node | {"standing": "author"}
    changes = [node.get("createdAt"), node.get("lastEditedAt")] + [e.get("createdAt") for e in timeline]
    changed = max(instant(value) for value in changes if value is not None)
    field = "pullRequest" if pull else "issue"
    commands = [(row, command) for row in comments(owner, name, number, field)
                if (command := admits(row, admitters, changed))]
    if not pull:
        # `/admit <digest>` binds the text the person read; with `admission`, only that form admits, so an
        # edit between the person's read and their /admit is refused too.
        text = digest(node.get("title"), node.get("body"))
        # A loop account's issue is admitted only that way too, whatever the caller asked for.
        bound = admission or loop_issue
        if any(command[1] == text or (command[1] is None and not bound) for _, command in commands):
            return (True, f"{address}: a trusted person admitted the issue by {login} after its last change",
                    node | {"standing": "admitted"})
        found = found_admits(commands, text=text) if commands else None
        if admission:
            if found:
                return False, (f"{address}: an admission is required, and a trusted person posted {found[0]} "
                               f"since its last change, none of which admits it: {found[1]}. Only `/admit <digest>` "
                               "naming its current text admits it, and none naming it was posted since its last "
                               "change"), node
            return False, (f"{address}: an admission is required, and no trusted person has posted /admit "
                           "<digest> naming its current text since its last change"), node
        if loop_issue:
            if found:
                return False, (f"{address}: the issue was opened by a loop account {login}, and a trusted "
                               f"person posted {found[0]} since its last change, none of which admits it: {found[1]}. "
                               "What it wrote is data until a trusted person posts /admit <digest> naming its "
                               "current text"), node
            return False, (f"{address}: the issue was opened by a loop account {login}; what it wrote is data "
                           "until a trusted person posts /admit <digest> naming its current text"), node
        if found:
            return False, (f"{address}: {why_not(author, ids, own=True)}, and a trusted person posted {found[0]} "
                           f"since its last change, none of which admits it: {found[1]}. A plain /admit would "
                           "admit it too, bound to no text"), node
        return False, (f"{address}: {why_not(author, ids, own=True)} and no trusted person has posted /admit "
                       "since its last change"), node
    if any(command[1] == head for _, command in commands):
        return (True, f"{address}: a trusted person admitted the pull request by {login} at its head{at(head)}",
                node | {"standing": "admitted"})
    for row in reviews(owner, name, number):
        command = admits(row, admitters, changed)
        if command and row.get("commit") == head and command[1] in (None, head):
            return (True, f"{address}: a trusted person's /admit review of the head admitted it{at(head)}",
                    node | {"standing": "admitted"})
    # Nothing found admits this head: a plain /admit comment names no commit and GitHub records none for a
    # comment, /admit <digest> names an issue's text, and /admit <sha> names another commit. Only a review
    # (GitHub records its commit) or /admit <sha> naming the head binds a head.
    if commands:
        found = found_admits(commands, head=head)
        return False, (f"{address}: a trusted person posted {found[0]} since the last change, and none of it "
                       f"admits the pull request by {login}: {found[1]}. Submit /admit as a review, or post "
                       f"`/admit {head}`"), node
    if admission:
        return False, (f"{address}: an admission is required, and no trusted person has admitted the head {head} "
                       "since the last change"), node
    return False, (f"{address}: {why_not(author, ids, own)} and no trusted person has posted /admit "
                   "since its last change"), node


# What must not change between the first read of an item and the read after its admission evidence.
# updatedAt moves with any event too (a close and reopen, a rename and back), and with any new comment,
# which then only makes the check run again.
SNAPSHOT = ("repository", "__typename", "state", "isDraft", "updatedAt", "title", "body", "lastEditedAt", "editor", "headRefOid", "headRefName", "baseRefName",
            "headRepository", "author")


def digest(title, body):
    """The digest of an item's text: sha256 of the UTF-8 JSON array [title, body], compact."""
    text = json.dumps([title or "", body or ""], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def item(entries, address, expect_head=None, expect_digest=None, loops=frozenset(), admission=False, *, review=False):
    """decide(), bound to the snapshot it judged: the head and the digest of the title and body."""
    if review and (admission or expect_head is None or expect_digest is None):
        raise ValueError("review needs both --expect-head and --expect-digest")
    allowed, why, node = decide(entries, address, loops, admission, expect_head, review=review)
    if not allowed:
        return False, why
    # The item, its events, comments and reviews are separate reads. An edit or push between the
    # first and an admission read after it would pass for the text first read, so the item is read
    # again and must be the same: the snapshot judged is the snapshot reported.
    match = ITEM.fullmatch(address)
    again = meta(match[1], match[2], int(match[3]))
    if any(again.get(key) != node.get(key) for key in SNAPSHOT):
        raise Undecided(f"{address} changed while it was being checked; read it again")
    head = node.get("headRefOid") if node.get("__typename") == "PullRequest" else None
    text = digest(node.get("title"), node.get("body"))
    if expect_head is not None and expect_head != head:
        seen = f"the head is {head}, not" if head is not None else "it has no head, so not"
        return False, (f"{address}: {seen} {expect_head}, which you expected; read the item again, or, right "
                       "after your own push, follow AGENTS.md step 4")
    if expect_digest is not None and expect_digest != text:
        return False, (f"{address}: the title or body is not what you expected; read the item again, or, right "
                       "after your own push, follow AGENTS.md step 4")
    if node.get("standing") == "cloud":
        return True, f"{why}; digest {text}; cloud trusted for review only; author trusted: no"
    base = f"; base {node.get('baseRefName')}" if head is not None else ""
    # Whether the author is on the list, not merely admitted: an admission grants automation, never a
    # merge, so a loop merges only an item whose author is trusted (AGENTS.md).
    standing = {"author": "yes", "loop": "no, a loop account"}.get(node.get("standing"), "no, admitted")
    if account_id(node.get("author")) in {e.id for e in loops if e.installation == HOST}:
        standing = "no, a loop account"  # admitted or not, a loop wrote it
    return True, f"{why}{base}; digest {text}; author trusted: {standing}"


def digest_file(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ValueError(f"cannot read {path} as JSON ({type(err).__name__})") from None
    if not isinstance(data, dict) or not isinstance(data.get("title"), str) or \
            not isinstance(data.get("body", ""), (str, type(None))):
        raise ValueError("the file must hold a JSON object with a title and a body, as gh prints them")
    return digest(data["title"], data.get("body"))


def options(argv):
    """The item command's address and expectations, or None for anything else."""
    if len(argv) < 3 or argv[2].startswith("-"):
        return None
    expected = {}
    rest = argv[3:]
    while rest:
        if rest[0] == "--require-admission" and rest[0] not in expected:
            expected[rest[0]] = True
            rest = rest[1:]
            continue
        if len(rest) < 2 or rest[0] not in ("--expect-head", "--expect-digest") or rest[0] in expected:
            return None
        expected[rest[0]] = rest[1]
        rest = rest[2:]
    head, text = expected.get("--expect-head"), expected.get("--expect-digest")
    if (head is not None and not FULL_SHA.fullmatch(head)) or (text is not None and not DIGEST.fullmatch(text)):
        return None
    admission = expected.get("--require-admission", False)
    if admission and text is None:
        # An admission is bound to the text it admitted only through the digest of what was read.
        return None
    return argv[2], head, text, admission


def main(argv):
    parsed = options(argv) if len(argv) >= 3 and argv[1] in ("item", "review") else None
    if not (parsed or (len(argv) == 3 and argv[1] in ("check", "digest", "validate") and not argv[2].startswith("-"))):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if argv[1] == "digest":
            print(digest_file(argv[2]))
            return 0
        if argv[1] == "validate":
            # The reviewer's own reader, on the file as it is: a recipe that copies the list elsewhere
            # validates it first, so a duplicate or a malformed entry stops it.
            entries, loops = configuration({trusted.FILE: str(Path(argv[2]).resolve())})
            print(f"valid: {len(entries)} entries, {len(loops)} loop account{'' if len(loops) == 1 else 's'}")
            return 0
        entries, loops = configuration()
        if argv[1] == "check":
            allowed, why = check(entries, argv[2], loops)
        else:
            allowed, why = item(entries, *parsed[:3], loops=loops, admission=parsed[3],
                                review=argv[1] == "review")
    except (trusted.TrustError, Undecided, ValueError) as err:
        print(f"trusted: {err}", file=sys.stderr)
        return 2
    except Exception as err:  # noqa: BLE001  An answer GitHub gave in an unexpected shape decides nothing.
        print(f"trusted: could not decide ({type(err).__name__})", file=sys.stderr)
        return 2
    print(("trusted: " if allowed else "not trusted: ") + why)
    return 0 if allowed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
