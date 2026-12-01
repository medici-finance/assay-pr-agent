"""Say whether an agent loop may act on an account or a GitHub issue or pull request.

Usage: python3 ci/trusted.py check <provider:login|provider:id:numeric-id>
       python3 ci/trusted.py item <owner/repo#N>

Reads the operator's trusted list, REVIEW_TRUSTED_SUBMITTERS, from the environment or the local
.env (see src/cursor_pr/trusted.py and AGENTS.md). Exits 0 when trusted, 1 when not, and 2 when
there is no usable list or the answer could not be found out. Anything but 0 means: do not act.

`item` accepts an issue or pull request whose author is trusted, or one a trusted account admitted
with a comment made after the item's last change: its creation, a body edit, a title change, and
for a pull request the last force-push and the last change of its base branch. Only a person's
comment admits; a bot's never does. A pull request's admission must also name its full head
commit ID, so any other head needs a new admission. Commit dates are not used: whoever makes a
commit sets them. For a pull request, the accepted head is printed: act on that commit only.

`check github:<login>` asks GitHub for that login's current numeric ID and compares IDs, so a login
that changed hands is not trusted. `check <provider>:id:<n>` names an account by its numeric ID; a
bare value is always a login, even one made of digits. A GitLab account is named by its ID.

The item's code is never fetched, built or run: every fact comes from GitHub's metadata through
the gh CLI, with whatever account the caller has set for it.
"""
import json
from datetime import datetime
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cursor_pr import trusted  # noqa: E402  (standard library only)

ACCOUNT = re.compile(r"(github|gitlab):(?:id:([1-9][0-9]{0,18})|([A-Za-z0-9][A-Za-z0-9._-]{0,254}))")
ITEM = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})")
FULL_SHA = re.compile(r"\b[0-9a-f]{40}\b")
AUTHOR = "author { __typename login ... on User { databaseId } ... on Bot { databaseId } }"
QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue {
        %(author)s createdAt lastEditedAt
        renamed: timelineItems(last: 1, itemTypes: [RENAMED_TITLE_EVENT]) { nodes { ... on RenamedTitleEvent { createdAt } } }
        comments(last: 100) { nodes { %(author)s createdAt body } }
      }
      ... on PullRequest {
        %(author)s createdAt lastEditedAt headRefOid
        renamed: timelineItems(last: 1, itemTypes: [RENAMED_TITLE_EVENT]) { nodes { ... on RenamedTitleEvent { createdAt } } }
        pushed: timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) { nodes { ... on HeadRefForcePushedEvent { createdAt } } }
        retargeted: timelineItems(last: 1, itemTypes: [BASE_REF_CHANGED_EVENT]) { nodes { ... on BaseRefChangedEvent { createdAt } } }
        commits(last: 1) { nodes { commit { oid } } }
        comments(last: 100) { nodes { %(author)s createdAt body } }
      }
    }
  }
}""" % {"author": AUTHOR}
USAGE = "usage: trusted.py check <provider:login|provider:id:N> | trusted.py item <owner/repo#N>"


class Undecided(Exception):
    pass


def instant(value):
    if not isinstance(value, str):
        raise Undecided("GitHub returned a time this script does not recognise")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def trusted_list():
    entries = trusted.load()
    if entries is None:
        raise trusted.TrustError(f"no trusted list is configured: set {trusted.NAME} in the environment, "
                                 f"in the file {trusted.FILE} names, or in the .env at the repository root")
    return entries


def check(entries, account):
    match = ACCOUNT.fullmatch(account)
    if not match:
        raise ValueError("name an account as provider:login or provider:id:numeric-id, with provider github or gitlab")
    provider, number, who = match[1], match[2], match[3]
    if number is None:
        if provider != "github":
            raise ValueError("name a GitLab account as gitlab:id:numeric-id")
        # A login can be renamed and claimed again: compare the ID it belongs to now.
        number = github_id(who)
    found = any(e.provider == provider and e.id == int(number) for e in entries)
    return found, f"{account} is {'' if found else 'not '}on the trusted list"


def github_id(login):
    value = gh(["api", f"users/{login}", "--jq", ".id"], "the account").strip()
    if not value.isascii() or not value.isdecimal():
        raise Undecided("gh returned an answer this script does not recognise")
    return int(value)


def gh(args, what):
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise Undecided(f"gh could not be run ({type(err).__name__})") from None
    if result.returncode != 0:
        raise Undecided(f"gh could not read {what}: " + (result.stderr.strip().splitlines() or ["no message"])[-1][:200])
    return result.stdout


def account_id(actor):
    value = (actor or {}).get("databaseId")
    return value if type(value) is int else None


def query(owner, name, number):
    output = gh(["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                 "-F", f"number={number}"], "the item")
    try:
        node = json.loads(output)["data"]["repository"]["issueOrPullRequest"]
    except (ValueError, KeyError, TypeError):
        raise Undecided("gh returned an answer this script does not recognise") from None
    if not isinstance(node, dict):
        raise Undecided("no issue or pull request has that number")
    return node


def at(head):
    return "" if head is None else f"; act only on head {head}"


def item(entries, address):
    match = ITEM.fullmatch(address)
    if not match:
        raise ValueError("name an item as owner/repo#number")
    node = query(match[1], match[2], int(match[3]))
    ids = {e.id for e in entries if e.provider == "github"}
    kind = "pull request" if node.get("__typename") == "PullRequest" else "issue"
    author = account_id(node.get("author"))
    login = (node.get("author") or {}).get("login") or "a deleted account"
    head = None
    if kind == "pull request":
        head = node.get("headRefOid")
        commits = [n.get("commit") or {} for n in (node.get("commits") or {}).get("nodes") or [] if n]
        if not commits or commits[-1].get("oid") != head or not FULL_SHA.fullmatch(head or ""):
            raise Undecided("GitHub did not report the pull request's head commit")
    if author in ids:
        return True, f"{address}: the {kind} author {login} is trusted{at(head)}"
    changes = [node.get("createdAt"), node.get("lastEditedAt")]
    changes += [n.get("createdAt") for n in (node.get("renamed") or {}).get("nodes") or [] if n]
    if kind == "pull request":
        for timeline in ("pushed", "retargeted"):
            changes += [n.get("createdAt") for n in (node.get(timeline) or {}).get("nodes") or [] if n]
    changed = max(instant(value) for value in changes if value is not None)
    unbound = False
    for comment in (node.get("comments") or {}).get("nodes") or []:
        # Only a person admits: a trusted bot's comment (a review or CI report quoting the commit) does not.
        author_of = (comment or {}).get("author") or {}
        if (author_of.get("__typename") != "User" or account_id(author_of) not in ids
                or instant(comment.get("createdAt")) <= changed):
            continue
        if head is None or head in FULL_SHA.findall(comment.get("body") or ""):
            return True, f"{address}: a trusted account admitted the {kind} by {login} after its last change{at(head)}"
        unbound = True
    if unbound:
        return False, (f"{address}: a trusted comment after the last change does not name the full head commit "
                       f"{head}; the {kind} by {login} is not admitted")
    return False, (f"{address}: the {kind} author {login} is not trusted and no trusted account "
                   "has admitted it since its last change")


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
    print(("trusted: " if allowed else "not trusted: ") + why)
    return 0 if allowed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
