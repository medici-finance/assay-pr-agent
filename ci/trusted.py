"""Say whether an agent loop may act on an account or a GitHub issue or pull request.

Usage: python3 ci/trusted.py check <host:login|host:id:numeric-id>
       python3 ci/trusted.py item <owner/repo#N>

Reads the operator's trusted list, REVIEW_TRUSTED_SUBMITTERS, from the environment or the local
.env (see src/cursor_pr/trusted.py and AGENTS.md). Exits 0 when trusted, 1 when not, and 2 when
there is no usable list or the answer could not be found out. Anything but 0 means: do not act.

`check github.com:<login>` asks GitHub for that login's current numeric ID and compares IDs, so a
login that changed hands is not trusted. `check <host>:id:<n>` names an account by its ID; a bare
value is always a login, even one made of digits. Accounts on other hosts are named by ID.

`item` (github.com) accepts an issue or pull request whose author is trusted (for a pull request,
from a branch in the base repository or in the author's own fork), or one a trusted
person admitted with a comment that is exactly `/admit`, never edited, posted after the item's last
change: its creation or reopening, a body edit, a title change, and for a pull request a
force-push, a deleted or restored head branch, or a new base branch. A bot's comment never admits.
For a pull request the admission covers only the head it was given for, and the accepted head is
printed: act on that commit only. That head is
  - the commit named in `/admit <full 40-character commit ID>`, or
  - the commit GitHub recorded for an `/admit` review, or
  - for a plain `/admit` comment, the commit a force-push before it left as the head, when no other
    force-push came between. That is the only record GitHub keeps, per pull request and in its own
    time, of which commit was the head at a given moment: an ordinary push records no event, and
    commit dates are set by whoever makes the commit. Otherwise the plain `/admit` is refused, and
    the output says to post `/admit <full 40-character commit ID>` or to submit `/admit` as a
    review, which GitHub records against the head it was made on. A reopening or a deleted or
    restored head branch after that force-push voids it.
Every comment, review and event is read, page by page. The item's code is never fetched, built or
run: every fact comes from GitHub's metadata through the gh CLI, with whatever account the caller
has set for it.
"""
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cursor_pr import trusted  # noqa: E402  (standard library only)

HOST = "github.com"
ACCOUNT = re.compile(rf"({trusted.HOST}):(?:id:([1-9][0-9]{{0,18}})|([A-Za-z0-9][A-Za-z0-9._-]{{0,254}}))")
ITEM = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
ADMIT = re.compile(r"/admit(?:[ \t]+([0-9a-f]{40}))?")
AUTHOR = "author { __typename login ... on User { databaseId } ... on Bot { databaseId } }"
META = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue { %(author)s createdAt lastEditedAt editor { __typename ... on User { databaseId } ... on Bot { databaseId } } }
      ... on PullRequest {
        %(author)s createdAt lastEditedAt editor { __typename ... on User { databaseId } ... on Bot { databaseId } } headRefOid headRefName headRepository { nameWithOwner }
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
          %(more)s
        }
      }
    }
  }
}"""
PULL_EVENTS = """... on HeadRefForcePushedEvent { createdAt afterCommit { oid } }
          ... on BaseRefChangedEvent { createdAt }
          ... on AutomaticBaseChangeSucceededEvent { createdAt }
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
USAGE = "usage: trusted.py check <host:login|host:id:N> | trusted.py item <owner/repo#N>"


class Undecided(Exception):
    pass


def instant(value):
    if not isinstance(value, str):
        raise Undecided("GitHub returned a time this script does not recognise")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Undecided("GitHub returned a time this script does not recognise") from None


def trusted_list():
    entries = trusted.load()
    if entries is None:
        raise trusted.TrustError(f"no trusted list is configured: set {trusted.NAME} in the environment, "
                                 f"in the file {trusted.FILE} names, or in the .env at the repository root")
    return entries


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


def check(entries, account):
    match = ACCOUNT.fullmatch(account)
    if not match:
        raise ValueError("name an account as host:login or host:id:numeric-id, such as github.com:octocat")
    host, number, login = match[1], match[2], match[3]
    if number is None:
        if host != HOST:
            raise ValueError(f"name an account on {host} as {host}:id:numeric-id")
        # A login can be renamed and claimed again: compare the ID it belongs to now.
        value = gh(["api", f"users/{login}", "--jq", ".id"], "the account").strip()
        if not value.isascii() or not value.isdecimal():
            raise Undecided("gh returned an answer this script does not recognise")
        number = value
    found = any(e.host == host and e.id == int(number) for e in entries)
    return found, f"{account} is {'' if found else 'not '}on the trusted list"


def account_id(actor):
    value = (actor or {}).get("databaseId")
    return value if type(value) is int else None


def meta(owner, name, number):
    output = gh(["api", "graphql", "-f", f"query={META}", "-f", f"owner={owner}", "-f", f"name={name}",
                 "-F", f"number={number}"], "the item")
    try:
        node = json.loads(output)["data"]["repository"]["issueOrPullRequest"]
    except (ValueError, KeyError, TypeError):
        raise Undecided("gh returned an answer this script does not recognise") from None
    if not isinstance(node, dict):
        raise Undecided("no issue or pull request has that number")
    return node


def events(owner, name, number, pull):
    field = "pullRequest" if pull else "issue"
    types = "RENAMED_TITLE_EVENT, REOPENED_EVENT" + (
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


def edited_by_others(node, timeline, ids):
    """Whether someone not on the list last edited the body, or renamed the title. Anyone with write
    access can do either, so the text is no longer only what the trusted author wrote."""
    if node.get("lastEditedAt") is not None and account_id(node.get("editor")) not in ids:
        return True
    return any(e.get("__typename") == "RenamedTitleEvent" and account_id(e.get("actor")) not in ids
               for e in timeline)


def why_not(author, ids, own):
    login = author.get("login") or "a deleted account"
    if account_id(author) not in ids:
        return f"the author {login} is not trusted"
    if not own:
        return f"the author {login} is trusted, but the branch is in someone else's fork"
    return f"the author {login} is trusted, but someone not on the list edited its text"


def at(head):
    return "" if head is None else f"; act only on head {head}"


def item(entries, address):
    match = ITEM.fullmatch(address)
    if not match:
        raise ValueError("name an item as owner/repo#number")
    owner, name, number = match[1], match[2], int(match[3])
    repo = f"{owner}/{name}"
    node = meta(owner, name, number)
    ids = {e.id for e in entries if e.host == HOST}
    pull = node.get("__typename") == "PullRequest"
    kind = "pull request" if pull else "issue"
    author = node.get("author") or {}
    login = author.get("login") or "a deleted account"
    head = None
    if pull:
        head = node.get("headRefOid")
        if not FULL_SHA.fullmatch(head or ""):
            raise Undecided("GitHub did not report the pull request's head commit")
    # A trusted author vouches for a branch in the base repository or in their own fork. A branch in
    # someone else's fork can be pushed to by its owner, so it needs an admission like any other item.
    source = (node.get("headRepository") or {}).get("nameWithOwner") or ""
    own = not pull or source.lower() == repo.lower() or source.split("/")[0].lower() == login.lower()
    timeline = events(owner, name, number, pull)
    if account_id(author) in ids and own and not edited_by_others(node, timeline, ids):
        return True, f"{address}: the {kind} author {login} is trusted{at(head)}"
    changes = [node.get("createdAt"), node.get("lastEditedAt")] + [e.get("createdAt") for e in timeline]
    changed = max(instant(value) for value in changes if value is not None)
    field = "pullRequest" if pull else "issue"
    commands = [(row, command) for row in comments(owner, name, number, field)
                if (command := admits(row, ids, changed))]
    if not pull:
        if any(command[1] is None for _, command in commands):
            return True, f"{address}: a trusted person admitted the issue by {login} after its last change"
        return False, (f"{address}: {why_not(author, ids, own=True)} and no trusted person has posted /admit "
                       "since its last change")
    if any(command[1] == head for _, command in commands):
        return True, f"{address}: a trusted person admitted the pull request by {login} at its head{at(head)}"
    for row in reviews(owner, name, number):
        command = admits(row, ids, changed)
        if command and row.get("commit") == head and command[1] in (None, head):
            return True, f"{address}: a trusted person's /admit review of the head admitted it{at(head)}"
    plain = [instant(row["at"]) for row, command in commands if command[1] is None]
    if plain and forced_head_at_any(timeline, head, plain):
        return True, (f"{address}: a trusted person admitted the pull request by {login} while a force-push "
                      f"had made this its head{at(head)}")
    if plain:
        return False, (f"{address}: GitHub keeps no record of which commit was the head when /admit was "
                       f"posted; the pull request by {login} is not admitted. Post `/admit {head}` or submit "
                       "/admit as a review")
    if commands:
        return False, (f"{address}: /admit after the last change names another commit than the head {head}; "
                       f"the pull request by {login} is not admitted")
    return False, (f"{address}: {why_not(author, ids, own)} and no trusted person has posted /admit "
                   "since its last change")


def forced_head_at_any(timeline, head, times):
    """Whether, at one of these times, the last force-push before it had left `head` as the head.

    A reopening or a deleted or restored head branch between that force-push and the time may have
    moved the head without a force-push of its own, so it voids the record."""
    # Sorted by time alone: pushes in the same second keep the order GitHub lists them in.
    forced = sorted(((instant(e["createdAt"]), (e.get("afterCommit") or {}).get("oid"))
                     for e in timeline if e.get("__typename") == "HeadRefForcePushedEvent"), key=lambda event: event[0])
    resets = [instant(e["createdAt"]) for e in timeline
              if e.get("__typename") in ("ReopenedEvent", "HeadRefDeletedEvent", "HeadRefRestoredEvent")]
    for moment in times:
        before = [event for event in forced if event[0] < moment]
        if (before and before[-1][1] == head
                and not any(before[-1][0] <= reset < moment for reset in resets)):
            return True
    return False


def main(argv):
    if len(argv) != 3 or argv[1] not in ("check", "item") or argv[2].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        entries = trusted_list()
        allowed, why = (check if argv[1] == "check" else item)(entries, argv[2])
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
