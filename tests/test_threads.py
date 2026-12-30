import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import cli, engine, forge_status, outcomes, publication, source, threads
from cursor_pr.config import project_from
from cursor_pr.scanners import fence

import seams  # noqa: E402

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
SLUG = "org/project"
ADDRESS = SLUG + "#7"
ME, HUMAN = 42, 13
SITES = {"github": "https://github.com/" + SLUG + "/pull/7",
         "gitlab": "https://gitlab.example/" + SLUG + "/-/merge_requests/7"}
FINDING = {"path": "demo.py", "line": 2, "end_line": 2, "title": "Evaluates input", "message": "Parse it instead."}
OLD_PATCH = "@@ -0,0 +1,3 @@\n+a = 1\n+b = unsafe(x)\n+c = 3\n"
NEW_PATCH = "@@ -0,0 +1,3 @@\n+a = 1\n+b = int(x)\n+c = 3\n"
NEW_FILE = "a = 1\nb = int(x)\nc = 3\n"
KEY = "49325b5733b2d72dc0cebed4"  # Of one comment, as the forge library computes it.
GITLAB_API = "https://gitlab.example/api/v4"
GITLAB_PROJECT = GITLAB_API + "/projects/org%2Fproject"


def marker(head, key):
    return f"\n\n<!-- assay:inline-comment key={key} head={head} -->"


def inline_body(finding=FINDING, head=OLD, prefix="[High] "):
    """An inline comment as the library posts it: its key is of the text the reviewer sent, the head, and
    the path and line it was sent for. The prefix is not in the key."""
    text = fence(finding["title"], 255) + "\n\n" + fence(finding["message"], 2000)
    parts = ("assay-inline-v1", head, "", finding["path"], str(finding["line"]), text)
    return prefix + text + marker(head, hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24])


class Forge:
    """A stub of the forge behind the helper. It holds one change's review threads and answers the
    helper's three thread verbs in the shape Assay's forge library reports, deciding as the library
    does from what the forge holds. What is still read from the forge's API directly, the file at
    the head and the reviewer's own account, it answers over HTTP."""

    def __init__(self, test, provider):
        self.test, self.provider = test, provider
        self.threads, self.files, self.requests, self.writes, self.calls = [], {"demo.py": NEW_FILE}, [], [], []
        self.head = NEW
        self.history = {}  # The files at the heads reviewed before, by head.
        self.listed, self.fail_relist = False, False
        # A listing the forge refuses, and one the library refuses because the change left the head.
        self.list_refused, self.list_at_other_head = False, False
        # What the listing says: complete, unless a test cuts it, and `listing` may rewrite the answer.
        self.listing_complete, self.listing = True, None
        # What the library decides and the forge answers for a write.
        self.reply_refused, self.reply_stopped, self.resolve_refused, self.resolve_outcome = set(), set(), False, None
        self.incomplete, self.vanish = set(), set()  # Thread ids.
        self.resolved_in_the_meantime = set()  # Thread ids someone resolves after the re-read, before the forge's own check.
        # What happens on the forge between the list read and the re-read before a resolution.
        self.before_resolve = lambda thread: None
        self.file_status, self.file_answer = 200, None
        self.trace = []  # Every helper verb and forge read, in order.

    def thread(self, *, body=None, author=ME, resolved=False, replies=(), line=2, path="demo.py", unreadable_id=False):
        replies = [dict(id=500 + i, author=r[0], body=r[1], hidden=r[2] if len(r) > 2 else False)
                   for i, r in enumerate(replies)]
        row = dict(id=f"T{len(self.threads) + 1}", resolved=resolved, path=path, line=line, notes=[
            dict(id=0 if unreadable_id else 100 + len(self.threads), author=author, body=body or inline_body(),
                 hidden=False), *replies])
        self.threads.append(row)
        return row

    def write(self, kind, thread, body=None):
        self.writes.append((kind, thread["id"], body))

    def find(self, key, value):
        return next(t for t in self.threads if t[key] == value)

    # The forge's API.

    def respond(self, request):
        self.requests.append(request)
        self.trace.append(str(request.url))
        url = str(request.url)
        if self.provider == "github":
            if url.startswith("https://api.github.com/repos/org/project/issues/7/comments"):
                return httpx.Response(200, json=[{"user": {"id": ME, "type": "Bot"}, "performed_via_github_app": {"id": 85},
                                                  "body": f"Cursor review of {self.head}\nreviewed"}])
            self.test.assertTrue(url.startswith("https://api.github.com/repos/org/project/contents/"))
            path = url.split("/contents/", 1)[1].split("?")[0]
            files = self.at(request.url.params["ref"])
            self.test.assertEqual(request.headers["Accept"], "application/vnd.github.raw+json")
            if self.file_status != 200:
                return httpx.Response(self.file_status, json={})
            if self.file_answer is not None:
                return self.file_answer()
            if path not in files:
                return httpx.Response(404, json={})
            return httpx.Response(200, content=files[path].encode())
        if url == GITLAB_API + "/user":
            return httpx.Response(200, json={"id": ME})
        self.test.assertTrue(url.startswith(GITLAB_PROJECT + "/repository/files/"))
        path = url.split("/files/", 1)[1].split("/raw")[0].replace("%2F", "/")
        files = self.at(request.url.params["ref"])
        return httpx.Response(404, json={}) if path not in files else httpx.Response(200, content=files[path].encode())

    def at(self, head):
        """The files at a head: the change's, or one reviewed before."""
        return self.files if head == self.head else self.history[head]

    # The helper's process.

    def helper(self, args, **options):
        """Stand where pr-agent-forge's process stands: the verb is its argument, the request its input."""
        self.test.assertEqual(args[0], "pr-agent-forge")
        verb, request = args[1], json.loads(options["input"])
        self.test.assertEqual(request["Numbers"], [7])
        self.test.assertEqual(request["Forge"], self.provider)
        self.calls.append(verb)
        self.trace.append(verb)
        answer, code = getattr(self, verb.replace("-", "_"))(request)
        return SimpleNamespace(returncode=code, stdout=json.dumps(answer).encode(), stderr=b"")

    def refused(self, reason):
        return dict(outcome="refused", error=reason), 0

    def review_threads(self, request):
        if request["Head"] != self.head:
            return {"message": "change is not at the reviewed head"}, 1
        if self.list_at_other_head:
            return {"message": "change is not at the reviewed head"}, 1
        if self.list_refused or (self.listed and self.fail_relist):
            return {"message": "forge could not list the review threads"}, 1
        # The library reads the thread again right before a resolution: everything that happened on
        # the forge since the list was read shows in this answer.
        first = not self.listed
        if self.listed:
            for thread in self.threads:
                self.before_resolve(thread)
        self.listed = True
        # A vanished thread was in the first listing, the one the run walks, and is gone from each
        # later read: the one before a resolution.
        rows = [row for thread in self.threads if thread["id"] not in self.vanish or first
                for row in [self.library_row(thread)]]
        answer = dict(complete=self.listing_complete and all(row["complete"] for row in rows), threads=rows)
        if self.listing is not None:
            self.listing(answer)
        return answer, 0

    def library_row(self, thread):
        notes = [dict(id=n["id"], authorId=n["author"], body=n["body"], createdAt="2026-12-06T00:00:00Z")
                 for n in thread["notes"]]
        return dict(id=thread["id"], resolved=thread["resolved"], outdated=False, path=thread["path"],
                    line=thread["line"], first=notes[0], replies=notes[1:], complete=thread["id"] not in self.incomplete)

    def thread_reply(self, request):
        reply = request["ThreadReply"]
        self.test.assertEqual((reply["Head"], reply["Number"], reply["AuthorID"]), (self.head, 7, ME))
        thread = self.find("id", reply["ThreadID"])
        if thread["notes"][0]["id"] < 1:
            return self.refused("forge returned a thread without its first comment's id")
        if thread["id"] in self.reply_stopped:
            return dict(outcome="stopped", error="post thread reply: forge answered 503"), 0
        if thread["id"] in self.reply_refused:
            return self.refused("forge answered 403 Forbidden")
        self.write("reply", thread, reply["Body"])
        # The library ends each reply with its own marker, after the caller's text.
        key = hashlib.sha256(f"{reply['ThreadID']}{reply['Head']}{reply['Body']}".encode()).hexdigest()[:24]
        thread["notes"].append(dict(id=900 + len(thread["notes"]), author=ME, hidden=False,
                                    body=reply["Body"] + f"\n\n<!-- assay:thread-reply key={key} head={reply['Head']} -->"))
        return dict(outcome="posted"), 0

    def thread_resolve(self, request):
        resolve = request["ThreadResolve"]
        thread = self.find("id", resolve["ThreadID"])
        self.test.assertEqual((resolve["Head"], resolve["Number"], resolve["AuthorID"]), (self.head, 7, ME))
        self.test.assertEqual(resolve["SeenReplies"], [n["id"] for n in thread["notes"][1:] if n["author"] == ME])
        # The helper refuses a request field it does not know.
        self.test.assertEqual(set(resolve), {"Number", "Head", "ThreadID", "AuthorID", "MaxVisibility", "SeenReplies"})
        if thread["notes"][0]["id"] < 1:
            return self.refused("forge returned a thread without its first comment's id")
        if thread["id"] in self.resolved_in_the_meantime:
            thread["resolved"] = True  # After the library's re-read: the forge's own check finds it.
        if thread["resolved"]:
            return dict(outcome="already-resolved"), 0
        if thread["id"] in self.incomplete:
            return self.refused("thread has more comments than the library reads")
        if any(n["author"] != ME and n["id"] not in resolve["SeenReplies"] for n in thread["notes"][1:]):
            return self.refused("someone else replied to the thread since it was read")
        if self.resolve_outcome == "failed-before-send":
            # A read before the write failed: nothing was sent.
            return dict(outcome=self.resolve_outcome, error="read review thread: forge answered 503"), 0
        if self.resolve_refused:
            return self.refused("Resource not accessible by integration")
        self.write("resolve", thread)
        thread["resolved"] = True
        if self.resolve_outcome:
            # Sent, and the answer does not confirm it. It landed here, as it may have on the forge.
            return dict(outcome=self.resolve_outcome, error="resolve review thread: no answer"), 0
        return dict(outcome="resolved"), 0


class Harness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.start(patch.dict(os.environ, {"GITLAB_API_BASE": GITLAB_API, "REVIEW_FORGE_APP_ID": "85",
                                           "REVIEW_STATE_DIR": str(self.state)}))
        self.start(patch.object(forge_status, "reviewer_token", return_value="fixture"))
        self.start(patch.object(source, "reviewer_token", return_value="fixture"))
        self.checks = []
        self.start(patch.object(threads, "check_publication",
                                side_effect=lambda project, number, head, body: self.checks.append((number, head, body))))
        client = httpx.Client
        self.forge = None
        transport = httpx.MockTransport(lambda request: self.forge.respond(request))
        self.start(patch.object(forge_status.httpx, "Client", side_effect=lambda **opts: client(transport=transport, **opts)))
        self.start(patch.object(source.subprocess, "run", side_effect=self.process))

    def process(self, args, **options):
        """Only the helper's process runs, and only on the stub forge: nothing real is executed."""
        if args[0] == "pr-agent-forge" and self.forge is not None:
            return self.forge.helper(args, **options)
        raise AssertionError(f"{args[0]} was executed")

    def forge_head(self, sha):
        """The helper answers a refused check with sha as the change's head, or with nothing for None.
        Its other verbs go on to the stub forge."""
        real, asked = threads.run_forge, []

        def run_forge(verb, *args, **kwargs):
            if verb == "change":
                asked.append(verb)
                return {} if sha is None else {"headSha": sha}
            return real(verb, *args, **kwargs)
        return patch.object(threads, "run_forge", side_effect=run_forge), asked

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setup_forge(self, provider, *, reconcile=True):
        self.forge = Forge(self, provider)
        site = SITES[provider].removesuffix("/pull/7" if provider == "github" else "/-/merge_requests/7")
        self.project = project_from(dict(provider=provider, url=site, checkout=str(self.root), requester_ids=[7],
                                         reconcile_threads=reconcile))
        return self.forge

    def record(self, provider, head, findings, patch_text, *, seen):
        """Record a review of head in the ledger, as a posted review does."""
        lines = [line[1:] for line in patch_text.split("\n") if line.startswith("+")]
        shown = {"demo.py": {n: line + "\n" for n, line in enumerate(lines, 1)}}
        if self.forge is not None:
            self.forge.history[head] = {"demo.py": "\n".join(lines) + "\n"}
        plan = outcomes.publication_plan(SITES[provider], head, findings, shown, {"demo.py"}, seen=seen)
        outcomes.commit(self.state, plan)
        return plan, (SITES[provider], head, findings, shown, {"demo.py"})

    def run_twice(self, provider, *, second=(), second_patch=NEW_PATCH, report_state="reviewed"):
        self.record(provider, OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record(provider, NEW, list(second), second_patch, seen=2.0)
        return self.reconcile(provider, plan, evidence, report_state=report_state)

    def reconcile(self, provider, plan, evidence, *, report_state="reviewed", before_post=None, extra=None):
        args = cli.parser().parse_args(["--change", ADDRESS, "--repo", str(self.root), "--post"])
        args.forge_project, args.outcome_evidence = self.project, evidence
        report = {"publication": "posted-or-already-present", "outcomes": {}, "state": report_state,
                  "head": evidence[1], "source": SITES[provider], "provider": "cursor", **(extra or {})}
        return threads.outcome(args, report, plan, before_post=before_post)

class ReconcileTests(Harness):
    def test_ledger_evidence_shape(self):
        # The fixture's shown lines read as the CLI records them: head line number to source text.
        _, evidence = self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        self.assertEqual(evidence[3], {"demo.py": {1: "a = 1\n", 2: "b = unsafe(x)\n", 3: "c = 3\n"}})

    def test_a_fixed_github_thread_gets_one_follow_up_and_is_resolved(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        other = forge.thread(author=HUMAN, body="A human's own comment" + marker(OLD, "d" * 24))
        report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolved"], report["threads_followed_up"]),
                         ("done", 1, 1))
        [(kind, tid, body), resolve] = forge.writes
        self.assertEqual((kind, tid, resolve), ("reply", thread["id"], ("resolve", thread["id"], None)))
        self.assertIn(f"The review of `{NEW}` did not raise this finding again", body)
        self.assertTrue(body.endswith(f"<!-- assay:thread-followup head={NEW} state=fixed -->"))
        self.assertNotIn("participants", body)
        self.assertFalse(other["resolved"])
        # Every write was checked against the current head and the publication policy first.
        self.assertEqual([check[:2] for check in self.checks], [(7, NEW), (7, NEW)])
        self.assertEqual(self.checks[0][2], body)

    def test_a_rerun_and_a_restart_post_nothing_twice(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        self.reconcile("github", plan, evidence)
        self.assertEqual(len(forge.writes), 2)
        # A human reopens the thread: the reviewer neither resolves it again nor follows up again.
        thread["resolved"] = False
        again = self.reconcile("github", plan, evidence)
        self.assertEqual((len(forge.writes), again["threads_followed_up"], again["threads_resolved"]), (2, 0, 0))
        plan_later, evidence_later = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        forge.head = NEWER
        self.reconcile("github", plan_later, evidence_later)
        self.assertEqual(len(forge.writes), 2)
        self.assertFalse(thread["resolved"])

    def test_without_receipts_the_forge_marker_still_stops_a_second_follow_up(self):
        forge = self.setup_forge("github")
        self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        forge.thread()
        forge.resolve_refused = True
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.reconcile("github", plan, evidence)
        for receipt in (self.state / "thread-reconciliation").glob("*.receipts"):
            receipt.unlink()
        forge.resolve_refused = False
        self.reconcile("github", plan, evidence)
        self.assertEqual([w[0] for w in forge.writes], ["reply", "resolve"])

    def test_a_reply_posted_during_the_run_stops_the_resolution(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.before_resolve = lambda t: t["notes"].append(dict(id=777, author=HUMAN, body="Wait.", hidden=False))
        report = self.run_twice("github")
        self.assertEqual((report["threads_resolved"], [w[0] for w in forge.writes]), (0, ["reply"]))
        self.assertFalse(thread["resolved"])

    def test_human_replies_keep_the_thread_open_with_one_follow_up(self):
        forge = self.setup_forge("github")
        thread = forge.thread(replies=[(HUMAN, "I don't think this is a bug.")])
        report = self.run_twice("github")
        self.assertEqual((report["threads_resolved"], report["threads_followed_up"]), (0, 1))
        [(kind, _, body)] = forge.writes
        self.assertEqual(kind, "reply")
        self.assertIn("left open for its participants to resolve", body)
        self.assertFalse(thread["resolved"])
        # The human's reply is untouched, and the next head does not repeat the same follow-up.
        self.assertEqual(thread["notes"][1]["body"], "I don't think this is a bug.")
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        forge.head = NEWER
        self.reconcile("github", plan, evidence)
        self.assertEqual(len(forge.writes), 1)

    def test_a_resolved_thread_is_left_as_it_is(self):
        forge = self.setup_forge("github")
        forge.thread(resolved=True, replies=[(HUMAN, "Won't fix.")])
        report = self.run_twice("github")
        self.assertEqual((forge.writes, report["thread_states"]), ([], {"already-resolved": 1}))

    def test_a_finding_raised_again_stays_open(self):
        forge = self.setup_forge("github")
        forge.thread()
        replied = forge.thread(replies=[(HUMAN, "Fixed now.")])
        moved = dict(FINDING, line=2)
        report = self.run_twice("github", second=[moved], second_patch=OLD_PATCH)
        self.assertEqual(report["threads_resolved"], 0)
        # Only the thread a human replied on is told the finding is still there.
        [(kind, tid, body)] = forge.writes
        self.assertEqual((kind, tid), ("reply", replied["id"]))
        self.assertIn("raised this finding again", body)

    def test_unchanged_moved_and_out_of_scope_code_stays_open(self):
        cases = {
            # The quoted line is still in the file; the review only did not repeat the finding.
            "unchanged": dict(files={"demo.py": "a = 1\nb = unsafe(x)\nc = 3\nd = 4\n"}),
            # The quoted line now shows in another file of the patch.
            "moved": dict(patch_other=True),
            # The file is gone at the head.
            "out-of-scope": dict(files={}),
        }
        for expected, case in cases.items():
            with self.subTest(expected):
                forge = self.setup_forge("github")
                forge.thread()
                if "files" in case:
                    forge.files = case["files"]
                self.state = self.root / ("state-" + expected)
                self.state.mkdir()
                self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                if case.get("patch_other"):
                    evidence[3]["other.py"] = {7: "b = unsafe(x)\n"}
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                self.assertEqual((report["thread_states"], forge.writes), ({expected: 1}, []))

    def test_a_partly_reviewed_file_or_a_new_finding_with_the_same_words_stays_open(self):
        forge = self.setup_forge("github")
        forge.thread()
        self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        partial = (*evidence[:4], set())
        self.assertEqual(self.reconcile("github", plan, partial)["thread_states"], {"ambiguous": 1})
        elsewhere = (*evidence[:2], [dict(FINDING, line=3, end_line=3)], *evidence[3:])
        self.assertEqual(self.reconcile("github", plan, elsewhere)["thread_states"], {"moved": 1})
        self.assertEqual(forge.writes, [])

    def test_a_thread_that_does_not_match_its_finding_is_left_alone(self):
        forge = self.setup_forge("github")
        forge.thread(body=inline_body(dict(FINDING, message="Something else.")))
        # Written for another line, though the forge now shows it on this finding's.
        forge.thread(body=inline_body(dict(FINDING, line=3)), line=2)
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"unmatched": 2}, []))

    def test_a_thread_is_matched_by_the_line_it_was_written_for(self):
        # Two findings with the same words, on lines 1 and 3. Two lines were put above the first, so the
        # forge shows its thread on line 3, where the second was. The second is fixed, the first is not.
        quoted = "@@ -0,0 +1,3 @@\n+first = unsafe(x)\n+b = 2\n+second = unsafe(y)\n"
        first, second = (dict(FINDING, line=n, end_line=n) for n in (1, 3))
        files = "import re\nimport os\nfirst = unsafe(x)\nb = 2\nsecond = int(y)\n"
        for provider in SITES:
            with self.subTest(provider):
                self.state = self.root / ("state-" + provider)
                self.state.mkdir()
                forge = self.setup_forge(provider)
                shifted = forge.thread(body=inline_body(first), line=3)
                fixed = forge.thread(body=inline_body(second), line=5)
                forge.files = {"demo.py": files}
                self.record(provider, OLD, [first, second], quoted, seen=1.0)
                plan, evidence = self.record(
                    provider, NEW, [], "@@ -0,0 +1,5 @@\n" + "".join(f"+{row}\n" for row in files.splitlines()), seen=2.0)
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile(provider, plan, evidence)
                self.assertEqual(report["thread_states"], {"unchanged": 1, "fixed": 1})
                self.assertEqual((shifted["resolved"], fixed["resolved"]), (False, True))

    def test_the_comment_key_is_the_librarys(self):
        # forge-helper/review_comments_test.go holds the library to the same value.
        self.assertEqual(threads.comment_key("a" * 40, "src/a.go", 12, "` title `\n\n` caf\u00e9 `"), KEY)

    def test_an_incomplete_review_or_a_project_that_did_not_opt_in_does_nothing(self):
        forge = self.setup_forge("github", reconcile=False)
        forge.thread()
        self.assertEqual(self.run_twice("github"), {"thread_reconciliation": "skipped"})
        forge = self.setup_forge("github")
        forge.thread()
        self.state = self.root / "state-degraded"
        self.state.mkdir()
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
            self.assertEqual(self.run_twice("github", report_state="degraded"), {"thread_reconciliation": "skipped"})
        self.assertEqual((forge.requests, forge.writes), ([], []))

    def test_a_moved_head_stops_before_any_write(self):
        forge = self.setup_forge("github")
        forge.thread()
        self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)

        def moved():
            raise source.ReviewError("Automatic review eligibility or source head changed")
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.reconcile("github", plan, evidence, before_post=moved)
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("stale", []))

    def test_gitlab_discussions_are_reconciled_the_same_way(self):
        forge = self.setup_forge("gitlab")
        fixed = forge.thread()
        replied = forge.thread(replies=[(HUMAN, "Disagree."), (HUMAN, "added a commit", True)])
        report = self.run_twice("gitlab")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolved"], report["threads_followed_up"]),
                         ("done", 1, 2))
        self.assertEqual([(w[0], w[1]) for w in forge.writes],
                         [("reply", fixed["id"]), ("resolve", fixed["id"]), ("reply", replied["id"])])
        self.assertFalse(replied["resolved"])
        # A rerun at the same head writes nothing more.
        plan, evidence = self.record("gitlab", NEW, [], NEW_PATCH, seen=2.0)
        self.reconcile("gitlab", plan, evidence)
        self.assertEqual(len(forge.writes), 3)

    def test_a_credential_that_cannot_resolve_keeps_the_follow_up_and_goes_on(self):
        forge = self.setup_forge("gitlab")
        forge.resolve_refused = True
        first, second = forge.thread(), forge.thread()
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("gitlab")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"], report["threads_followed_up"]),
                         ("done", 2, 2))
        self.assertEqual([w[0] for w in forge.writes], ["reply", "reply"])
        # Once allowed, the next head resolves without a second follow-up of the same state.
        forge.resolve_refused, forge.head = False, NEWER
        plan, evidence = self.record("gitlab", NEWER, [], NEW_PATCH, seen=3.0)
        self.reconcile("gitlab", plan, evidence)
        self.assertEqual([w[0] for w in forge.writes], ["reply", "reply", "resolve", "resolve"])
        self.assertTrue(first["resolved"] and second["resolved"])


class RefusalTests(Harness):
    def test_one_refused_write_leaves_that_thread_and_goes_on(self):
        forge = self.setup_forge("github")
        locked, open_ = forge.thread(), forge.thread()
        forge.reply_refused = {locked["id"]}
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_reply_refused"], report["threads_resolved"]),
                         ("done", 1, 1))
        # The refused thread is neither followed up nor resolved; the other one is both.
        self.assertEqual([(w[0], w[1]) for w in forge.writes], [("reply", open_["id"]), ("resolve", open_["id"])])
        self.assertFalse(locked["resolved"])


    def test_a_reply_the_helper_stopped_on_ends_the_run(self):
        # A forge operation did not complete, as on a rate limit or a lost connection: every later
        # write would fail the same way, so the run stops before the next thread.
        forge = self.setup_forge("github")
        first, second = forge.thread(), forge.thread()
        forge.reply_stopped = {first["id"]}
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_reply_refused"], forge.writes),
                         ("failed", 0, []))
        self.assertFalse(second["resolved"])
    def test_a_file_that_cannot_be_compared_is_read_once(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        forge.files = {"demo.py": "x" * (threads.FILE_LIMIT + 1)}
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"ambiguous": 2}, []))
        self.assertEqual(sum("/contents/" in str(r.url) for r in forge.requests), 1)

    def test_a_head_that_moved_before_a_write_is_stale(self):
        forge = self.setup_forge("github")
        forge.thread()
        refuse = source.ReviewError("reviewed head differs from current head")
        moved, _ = self.forge_head(NEWER)
        with patch.object(threads, "check_publication", side_effect=refuse), moved, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("stale", []))
        # A policy refusal at the same head leaves only that thread.
        forge.thread()
        same, _ = self.forge_head(NEW)
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("withheld identifier")), same, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
            report = self.reconcile("github", plan, evidence)
        self.assertEqual((report["thread_reconciliation"], report["threads_reply_refused"], forge.writes), ("done", 2, []))


    def test_a_resolution_stopped_before_it_was_sent_ends_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        forge.resolve_outcome = "failed-before-send"
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"]), ("failed", 0))
        self.assertEqual([w[0] for w in forge.writes], ["reply"])
    def test_a_re_indented_quote_is_still_the_same_code(self):
        forge = self.setup_forge("github")
        forge.thread()
        forge.files = {"demo.py": "a = 1\nif ok:\n    b   =   unsafe(x)\n\nc = 3\n"}
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"unchanged": 1}, []))

    def test_a_block_comment_on_a_quoted_line_proves_nothing(self):
        # In C or Java a block comment starts on the quoted line and ends on one of the lines after
        # it, or is the whole quote: only the comment changed in each, which does not tell a fix.
        # (what is expected, the finding, the patch the first review was shown, what the head shows)
        cases = (
            ("ambiguous", {**FINDING, "line": 2, "end_line": 3},
             "@@ -0,0 +1,3 @@\n+int a = 1;\n+unsafe(a); /* check the input\n+ */\n",
             "int a = 1;\nunsafe(a); /* validate the input\n */\n"),
            ("ambiguous", {**FINDING, "line": 2},
             "@@ -0,0 +1,3 @@\n+int a = 1;\n+/* check the input first */\n+unsafe(a);\n",
             "int a = 1;\n/* validate the input first */\nunsafe(a);\n"),
        )
        for n, (expected, finding, old_patch, files) in enumerate(cases):
            with self.subTest(expected):
                self.state = self.root / f"state-block-{n}"
                self.state.mkdir()
                forge = self.setup_forge("github")
                forge.thread()
                forge.files = {"demo.py": files}
                self.record("github", OLD, [finding], old_patch, seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                self.assertEqual((report["thread_states"], forge.writes), ({expected: 1}, []))

    def test_a_short_line_of_the_quote_left_in_the_file_proves_nothing(self):
        # The quote is a setup line and a call too short to be looked for on its own.
        # (what is expected, the patch the first review was shown, what the head shows)
        cases = (
            ("ambiguous", "+setup = load(user_input)\n+eval(x)", "setup = load_checked(user_input)\neval(x)"),
            # The call is gone with the setup line: a fix.
            ("fixed", "+setup = load(user_input)\n+eval(x)", "setup = load_checked(user_input)\nvalue = int(x)"),
            # The call is a line of its own elsewhere in the file: it may be the quoted one.
            ("ambiguous", "+setup = load(user_input)\n+eval(x)",
             "setup = load_checked(user_input)\nvalue = int(x)\nif debug:\n    eval(x)"),
        )
        for n, (expected, added, files) in enumerate(cases):
            with self.subTest(expected, files=files):
                self.state = self.root / f"state-short-{n}"
                self.state.mkdir()
                finding = {**FINDING, "line": 1, "end_line": 2}
                forge = self.setup_forge("github")
                forge.thread(body=inline_body(finding), line=1)
                forge.files = {"demo.py": files + "\n"}
                self.record("github", OLD, [finding], f"@@ -0,0 +1,2 @@\n{added}\n", seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                self.assertEqual(report["thread_states"], {expected: 1})
                self.assertEqual([w[0] for w in forge.writes], ["reply", "resolve"] if expected == "fixed" else [])

    def test_a_line_of_the_quote_still_in_the_file_keeps_the_thread_open(self):
        # The comment is on a line of its own in the quote, or beside the call on the quoted line.
        # (what the head shows, what is expected, the finding, the patch the first review was shown)
        quoted = {
            "above": ({**FINDING, "line": 2, "end_line": 3}, "@@ -0,0 +1,4 @@\n+a = 1\n+# check the input first\n+b = unsafe(x)\nc = 3\n"),
            "beside": ({**FINDING, "line": 2}, "@@ -0,0 +1,3 @@\n+a = 1\n+b = unsafe(x)  # check the input first\nc = 3\n"),
        }
        # Only the comment beside the call changed: the code the thread quoted is still there.
        # The call is gone, and the comment beside it stays: a fix.
        cases = (
            ("unchanged", "above", "a = 1\n# validate the input first\nb = unsafe(x)\nc = 3\n"),
            ("fixed", "above", "a = 1\n# validate the input first\nb = int(x)\nc = 3\n"),
            ("unchanged", "beside", "a = 1\nb = unsafe(x)  # validate first\nc = 3\n"),
            ("fixed", "beside", "a = 1\nb = int(x)  # validate first\nc = 3\n"),
        )
        for n, (expected, where, files) in enumerate(cases):
            with self.subTest(expected=expected, where=where):
                finding, patch_text = quoted[where]
                self.state = self.root / f"state-{n}"
                self.state.mkdir()
                forge = self.setup_forge("github")
                forge.thread()
                forge.files = {"demo.py": files}
                self.record("github", OLD, [finding], patch_text, seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                self.assertEqual(report["thread_states"], {expected: 1})
                self.assertEqual([w[0] for w in forge.writes], [] if expected == "unchanged" else ["reply", "resolve"])

    def test_a_thread_someone_resolved_before_the_forge_checked_is_not_counted_as_the_reviewers(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.resolved_in_the_meantime.add(thread["id"])
        with self.assertLogs("cursor_pr.threads", level="INFO") as said:
            report = self.run_twice("github")
        self.assertEqual((report["threads_resolved"], report["thread_states"], [w[0] for w in forge.writes]),
                         (0, {"fixed": 1}, ["reply"]))  # The follow-up only: the resolution was someone else's.
        self.assertIn("resolved by someone else", "\n".join(said.output))
        name = hashlib.sha256(thread["id"].encode()).hexdigest()[:24]
        [record] = (self.state / "thread-reconciliation").glob("*.resolved")
        self.assertEqual(record.read_text().split(), [name])
        # Remembered as resolved, so a reopen stays theirs: no resolution is sent at a later head.
        thread["resolved"] = False
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 0)
        self.assertNotIn("resolve", [w[0] for w in forge.writes])
        self.assertFalse(thread["resolved"])

    def test_a_resolution_a_stopped_run_began_is_not_sent_again(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        self.assertEqual(self.run_twice("github")["threads_resolved"], 1)
        directory = self.state / "thread-reconciliation"
        name = hashlib.sha256(thread["id"].encode()).hexdigest()[:24]
        [begun] = directory.glob("*.begun")
        [record] = directory.glob("*.resolved")
        # A run stopped around the write and the thread was reopened since. Whether the forge applied
        # the resolution is not known, so it counts as the reviewer's, recorded or not: nothing is sent
        # over the reopen, now or at a later run.
        for recorded in ("\n", name + "\n"):
            with self.subTest(recorded=bool(recorded.strip())):
                thread["resolved"] = False
                begun.write_text(name + "\n")
                record.write_text(recorded)
                writes = len(forge.writes)
                for _ in range(2):
                    self.assertEqual(self.run_twice("github")["threads_resolved"], 0)
                self.assertEqual(len(forge.writes), writes)
                self.assertFalse(thread["resolved"])
                self.assertEqual(begun.read_text().split(), [])
                self.assertEqual(record.read_text().split(), [name])

    def test_a_line_of_the_quote_moved_to_another_shown_file_keeps_the_thread_open(self):
        finding = {**FINDING, "line": 2, "end_line": 3}
        # The call left the file it was quoted in, unchanged, for another file the patch shows, so the
        # thread is open. When the other file holds no line of the quote, the call is gone, but the short
        # line under it is still a line of the quoted file: it may be the quoted one, so nothing is sure.
        for expected, other in (("moved", {7: "    b = unsafe(x)\n", 8: "    return b\n"}),
                                ("ambiguous", {7: "    a = 1\n", 8: "    c = 3\n"})):
            with self.subTest(expected):
                self.state = self.root / ("state-elsewhere-" + expected)
                self.state.mkdir()
                forge = self.setup_forge("github")
                forge.thread()
                self.record("github", OLD, [finding], OLD_PATCH, seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                evidence[3]["other.py"] = other
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                self.assertEqual(report["thread_states"], {expected: 1})
                self.assertEqual(forge.writes, [])

    def test_a_raised_again_finding_corrects_an_earlier_fixed_follow_up(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.resolve_refused = True
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.run_twice("github")
        # The finding comes back at a later head: the thread's last word must not stay "fixed".
        forge.head = NEWER
        plan, evidence = self.record("github", NEWER, [FINDING], OLD_PATCH, seen=3.0)
        self.reconcile("github", plan, evidence)
        self.assertEqual([w[0] for w in forge.writes], ["reply", "reply"])
        self.assertIn("raised this finding again", forge.writes[-1][2])
        self.assertFalse(thread["resolved"])


    def test_a_thread_gone_before_its_resolution_leaves_only_that_thread(self):
        forge = self.setup_forge("github")
        gone, kept = forge.thread(), forge.thread()
        forge.vanish = {gone["id"]}  # Deleted from the forge between the list and the re-read.
        report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolved"]), ("done", 1))
        # The vanished thread was listed, so it got its follow-up; only the kept one was resolved.
        self.assertEqual([(w[0], w[1]) for w in forge.writes], [("reply", gone["id"]), ("reply", kept["id"]), ("resolve", kept["id"])])
        self.assertTrue(kept["resolved"])

    def test_a_quote_too_short_to_look_for_is_ambiguous(self):
        short = {**FINDING, "line": 2}
        old_patch = "@@ -0,0 +1,3 @@\n+a = 1\n+eval(x)  # checked above\n+c = 3\n"
        for name, files in (("comment-edited", "a = 1\neval(x)  # validated above\nc = 3\n"),
                            ("fixed", "a = 1\nint(x)  # checked above\nc = 3\n")):
            with self.subTest(name):
                self.state = self.root / ("state-" + name)
                self.state.mkdir()
                forge = self.setup_forge("github")
                forge.thread()
                forge.files = {"demo.py": files}
                self.record("github", OLD, [short], old_patch, seen=1.0)
                plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    report = self.reconcile("github", plan, evidence)
                # The call is shorter than what is looked for on its own, so an edit to the comment
                # beside it cannot be told from a fix: the thread is left to its participants.
                self.assertEqual((report["thread_states"], report["threads_resolved"]), ({"ambiguous": 1}, 0))
                self.assertEqual(forge.writes, [])
        # The code of a line counts without its comment: this one is long enough to be looked for.
        self.assertGreaterEqual(len("".join(threads.code_of("b = unsafe(x)  # note").split())), threads.CODE_LINE)
        self.assertEqual(threads.code_of('print("#")  # note'), "print(\"#\")  ")
        self.assertEqual(threads.code_of('say("it\\\"s // fine")  # note'), 'say("it\\\"s // fine")  ')

    def test_a_resolution_sent_and_not_confirmed_still_respects_a_reopen(self):
        # The library names an unconfirmed resolution ambiguous; an outcome it does not name is
        # read the same way, since the write may have landed.
        for outcome in ("ambiguous", "settled-later"):
            with self.subTest(outcome=outcome):
                forge = self.setup_forge("github")
                thread = forge.thread()
                forge.resolve_outcome = outcome
                self.state = self.root / f"state-lost-{outcome}"
                self.state.mkdir()
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    with self.assertLogs("cursor_pr.threads", level="WARNING"):
                        self.assertEqual(self.run_twice("github")["thread_reconciliation"], "failed")
                    # It counts as the reviewer's resolution, so a later reopen is respected.
                    self.assertTrue(thread["resolved"])
                    thread["resolved"] = False
                    forge.resolve_outcome, forge.head = None, NEWER
                    plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
                    written = len(forge.writes)
                    self.reconcile("github", plan, evidence)
                    self.assertFalse(thread["resolved"])
                    self.assertEqual(len(forge.writes), written)
    def test_a_quote_of_blank_lines_is_ambiguous(self):
        cited = json.dumps({"source": ["", "  "], "unique": True, "complete": True, "context": ["a", "b"],
                            "anchored": True, "title": "t", "message": "m"})
        verdict = threads.evidence((OLD, "demo.py", 2, 3, "k"), cited, head=NEW, digests=set(),
                                   shown={"demo.py": {1: "a"}}, complete={"demo.py"}, read=lambda path: "a\n")
        self.assertEqual(verdict, "ambiguous")

    def test_a_push_during_the_re_read_stops_the_resolution(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        moved = []
        forge.before_resolve = lambda t: moved.append(True)

        def check(project, number, head, body):
            if moved:
                raise source.ReviewError("reviewed head differs from current head")
        pushed, _ = self.forge_head(NEWER)
        with patch.object(threads, "check_publication", side_effect=check), pushed, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], [w[0] for w in forge.writes]), ("stale", ["reply"]))
        self.assertFalse(thread["resolved"])
        self.assertEqual(list((self.state / "thread-reconciliation").glob("*.resolved")), [])


    def test_a_resolution_that_never_left_is_tried_again(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.resolve_outcome = "failed-before-send"
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.assertEqual(self.run_twice("github")["thread_reconciliation"], "failed")
        self.assertFalse(thread["resolved"])
        forge.resolve_outcome, forge.head = None, NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 1)
        self.assertTrue(thread["resolved"])
    def test_a_thread_last_told_raised_again_is_not_resolved_at_that_head(self):
        forge = self.setup_forge("github")
        said = f"The review of `{NEW}` raised this finding again.\n\n<!-- assay:thread-followup head={NEW} state=raised-again -->"
        thread = forge.thread(replies=[(ME, said)])
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], report["threads_resolved"], forge.writes), ({"fixed": 1}, 0, []))
        self.assertFalse(thread["resolved"])

    def test_a_systemic_failure_reading_a_file_stops_the_run(self):
        for status in (401, 429, 500):
            with self.subTest(status=status):
                forge = self.setup_forge("github")
                forge.thread(), forge.thread()
                forge.file_status = status
                self.state = self.root / f"state-read-{status}"
                self.state.mkdir()
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}), \
                        self.assertLogs("cursor_pr.threads", level="WARNING"):
                    report = self.run_twice("github")
                self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))
        # A refusal of this one file stays local: the threads on it are ambiguous and the run goes on.
        forge = self.setup_forge("github")
        forge.thread()
        forge.file_status = 403
        self.state = self.root / "state-read-403"
        self.state.mkdir()
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["thread_states"]), ("done", {"ambiguous": 1}))


    def test_a_resolution_the_forge_refused_is_tried_again(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.resolve_refused = True  # The library counts a 4xx answer, a rate limit included, as a refusal.
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.assertEqual(self.run_twice("github")["thread_reconciliation"], "done")
        self.assertFalse(thread["resolved"])
        # Not this reviewer's resolution: no record of one holds the thread.
        self.assertEqual([n for r in (self.state / "thread-reconciliation").glob("*.resolved") for n in r.read_text().split()], [])
        # The next head tries again, without a second follow-up.
        forge.resolve_refused, forge.head = False, NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 1)
        self.assertEqual([w[0] for w in forge.writes], ["reply", "resolve"])
        self.assertTrue(thread["resolved"])
    def test_a_secondary_rate_limit_on_a_file_read_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        # Streamed, as the file read is: the body is not read until someone reads it.
        forge.file_answer = lambda: httpx.Response(
            403, stream=httpx.ByteStream(b'{"message": "You have exceeded a secondary rate limit."}'))
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))


    def test_a_fixed_follow_up_already_on_the_thread_is_not_said_twice(self):
        forge = self.setup_forge("github")
        said = (f"The review of `{NEW}` did not raise this finding again.\n\n"
                f"<!-- assay:thread-followup head={NEW} state=fixed -->")
        thread = forge.thread(replies=[(ME, said)])
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], [w[0] for w in forge.writes]), ({"fixed": 1}, ["resolve"]))
        self.assertTrue(thread["resolved"])
    def test_rewrapped_code_is_still_the_same_code(self):
        forge = self.setup_forge("github")
        forge.thread()
        forge.files = {"demo.py": "a = 1\nb = unsafe(\n    x\n)\nc = 3\n"}
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"unchanged": 1}, []))

    def test_a_thread_a_human_resolved_and_reopened_is_not_resolved(self):
        forge = self.setup_forge("github")
        thread = forge.thread(resolved=True)
        self.run_twice("github")
        thread["resolved"] = False  # Reopened by its participants.
        forge.head = NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        report = self.reconcile("github", plan, evidence)
        self.assertEqual(report["threads_resolved"], 0)
        self.assertFalse(thread["resolved"])
        self.assertNotIn("resolve", [w[0] for w in forge.writes])

    def test_a_partial_re_review_does_not_reconcile(self):
        forge = self.setup_forge("github")
        forge.thread()
        self.assertEqual(self.run_twice("github", report_state="partial"), {"thread_reconciliation": "skipped"})
        self.assertEqual(forge.writes, [])

    def test_a_forge_that_cannot_confirm_the_head_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        silent, asked = self.forge_head(None)
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("helper failed")), silent, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], asked, forge.writes), ("failed", ["change"], []))

    def test_a_follow_up_on_a_reopened_thread_says_it_is_left_open(self):
        forge = self.setup_forge("github")
        thread = forge.thread(resolved=True)
        self.run_twice("github")
        thread["resolved"] = False
        forge.head = NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.reconcile("github", plan, evidence)
        [(kind, _, body)] = forge.writes
        self.assertIn("left open for its participants", body)

    def test_a_resolution_seen_on_the_re_read_is_remembered(self):
        forge = self.setup_forge("github")
        thread = forge.thread()

        def resolved_meanwhile(t):
            t["resolved"] = True  # A maintainer resolves it between the list and the re-read.
        forge.before_resolve = resolved_meanwhile
        report = self.run_twice("github")
        self.assertEqual((report["threads_resolved"], [w[0] for w in forge.writes]), (0, ["reply"]))
        thread["resolved"] = False  # Then reopens it.
        forge.before_resolve = lambda t: None
        forge.head = NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 0)
        self.assertFalse(thread["resolved"])

    def test_a_head_that_cannot_be_confirmed_after_a_refused_check_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        nothing, asked = self.forge_head(None)
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("refused")), nothing, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], len(asked), forge.writes), ("failed", 1, []))

    def test_one_follow_up_per_thread_and_head_whatever_the_verdict(self):
        forge = self.setup_forge("github")
        thread = forge.thread(replies=[(HUMAN, "Are you sure?")])
        self.run_twice("github")
        self.assertEqual([w[0] for w in forge.writes], ["reply"])
        thread["notes"].pop()  # Someone deletes the follow-up.
        # A fresh review of the same commit now raises the finding again.
        plan, evidence = self.record("github", NEW, [FINDING], OLD_PATCH, seen=2.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["thread_states"], {"raised-again": 1})
        self.assertEqual([w[0] for w in forge.writes], ["reply"])


    def test_truncated_thread_comments_stop_reconciliation(self):
        forge = self.setup_forge("github")
        unreadable, readable = forge.thread(), forge.thread()
        forge.incomplete = {unreadable["id"]}
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))
        self.assertFalse(readable["resolved"])
        self.assertFalse(unreadable["resolved"])

    def test_a_current_head_thread_seen_resolved_is_remembered(self):
        forge = self.setup_forge("github")
        thread = forge.thread(body=inline_body(head=NEW), resolved=True)
        self.run_twice("github")
        [record] = (self.state / "thread-reconciliation").glob("*.resolved")
        self.assertIn(hashlib.sha256(thread["id"].encode()).hexdigest()[:24], record.read_text())


    def test_a_thread_whose_comment_id_the_library_cannot_read_is_left_alone(self):
        # GitHub's databaseId is a 32-bit Int that comes back empty past 2^31, and the library reads
        # no full id: it refuses to write on the thread, and the refusal counts.
        forge = self.setup_forge("github")
        thread = forge.thread(unreadable_id=True)
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_reply_refused"], report["threads_resolved"]),
                         ("done", 1, 0))
        self.assertEqual(forge.writes, [])
        self.assertFalse(thread["resolved"])

    def test_an_unknown_resolution_or_a_cut_listing_is_not_guessed(self):
        for provider in ("github", "gitlab"):
            with self.subTest(provider=provider):
                forge = self.setup_forge(provider)
                thread = forge.thread()
                self.state = self.root / f"state-unknown-{provider}"
                self.state.mkdir()
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    # Not known whether the thread is resolved: left alone.
                    forge.listing = lambda answer: answer["threads"][0].__setitem__("resolved", None)
                    report = self.run_twice(provider)
                    self.assertEqual((report["thread_states"], forge.writes), ({}, []))
                    self.assertEqual(list((self.state / "thread-reconciliation").glob("*.resolved")), [])
                    unreadable = forge.thread()
                    omitted = forge.thread()

                    def cut_listing(answer):
                        answer["complete"] = False
                        answer["threads"] = [row for row in answer["threads"] if row["id"] != omitted["id"]]
                        for row in answer["threads"]:
                            if row["id"] == unreadable["id"]:
                                row["complete"] = False

                    forge.listing = cut_listing
                    with self.assertLogs("cursor_pr.threads", level="WARNING"):
                        report = self.run_twice(provider)
                    self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))
                    # A listing that does not say whether it is whole.
                    forge.listing = lambda answer: answer.pop("complete")
                    with self.assertLogs("cursor_pr.threads", level="WARNING"):
                        report = self.run_twice(provider)
                    self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))
                    self.assertFalse(thread["resolved"])

    def test_a_head_that_moved_before_the_listing_is_stale(self):
        forge = self.setup_forge("github")
        forge.thread()
        forge.list_at_other_head = True
        moved, asked = self.forge_head(NEWER)
        with moved, self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes, asked), ("stale", [], ["change"]))
        # The listing refused at the same head: a failure, as is a forge that cannot say the head.
        forge.list_at_other_head, forge.list_refused = False, True
        for answer in (NEW, None):
            confirmed, _ = self.forge_head(answer)
            with confirmed, self.assertLogs("cursor_pr.threads", level="WARNING"):
                report = self.run_twice("github")
            self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))

    def test_a_forge_outage_on_the_re_read_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        forge.fail_relist = True
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"]), ("failed", 0))
        self.assertEqual([w[0] for w in forge.writes], ["reply"])
    def test_an_advisory_security_review_reconciles_nothing(self):
        forge = self.setup_forge("github")
        forge.thread()
        self.record("github", OLD, [FINDING], OLD_PATCH, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        report = self.reconcile("github", plan, evidence, extra={"security": {}})
        self.assertEqual((report, forge.requests), ({"thread_reconciliation": "skipped"}, []))

    def test_the_shown_files_are_prepared_once_per_run(self):
        forge = self.setup_forge("github")
        for _ in range(3):
            forge.thread()
        calls = []
        real = threads.prepare
        with patch.object(threads, "prepare", side_effect=lambda shown: calls.append(1) or real(shown)):
            self.run_twice("github")
        self.assertEqual(len(calls), 1)

    def test_a_refused_resolution_counts_and_goes_on(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        forge.resolve_refused = True
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"], report["threads_followed_up"]),
                         ("done", 2, 2))

    def test_lines_are_split_as_git_splits_them(self):
        # A form feed inside the quoted line is part of that line, so the quote is still found.
        finding_patch = "@@ -0,0 +1,3 @@\n+a = 1\n+b = unsafe(x)\x0c# page\n+c = 3\n"
        forge = self.setup_forge("github")
        forge.thread()
        forge.files = {"demo.py": "a = 1\nb = unsafe(x)\x0c# page\nc = 3\nd = 4\n"}
        self.record("github", OLD, [FINDING], finding_patch, seen=1.0)
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        report = self.reconcile("github", plan, evidence)
        self.assertEqual((report["thread_states"], forge.writes), ({"unchanged": 1}, []))
        self.assertEqual(threads.file_lines("a\r\nb\x0cc\n"), {1: "a\r", 2: "b\x0cc"})


class EvidenceTests(unittest.TestCase):
    """What a head shows of a quote, from the file before and after alone."""

    def verdict(self, before, after, start, end=None, *, path="demo.c", other=None):
        end = end or start
        rows = {n: line for n, line in enumerate(before.split("\n"), 1)}
        cited = json.dumps(outcomes.citation(dict(FINDING, line=start, end_line=end), rows, True))
        self.assertTrue(json.loads(cited)["unique"])
        shown = {path: {n: line + "\n" for n, line in enumerate(after.split("\n"), 1)}}
        if other is not None:
            shown["other.c"] = {40 + n: line + "\n" for n, line in enumerate(other.split("\n"))}
        files = {(path, OLD): before, (path, NEW): after}
        return threads.evidence((OLD, path, start, end, "k"), cited, head=NEW, digests=set(), shown=shown,
                                complete=set(shown), read=lambda *place: files.get(place), prepared=threads.prepare(shown))

    def test_a_comment_put_inside_the_quoted_code_does_not_hide_it(self):
        quote = "run_unsafe(first, second);"
        for after in (
            "run_unsafe(first, /* trusted */ second);",
            "run_unsafe(/* a */ first, /* b */ second);",
            "run_unsafe(first, /* over\n * several lines\n */ second);",
            "run_unsafe(first, // trusted\n    second);",
            "run_unsafe(first,  # trusted\n    second);",
            "run_unsafe(first, <!-- trusted --> second);",
            "run_unsafe(first, {/* trusted */} second);",
            "run_unsafe(first, { /* trusted */\n } second);",
            "run_unsafe(first, {# trusted #} second);",
            "run_unsafe(first, <# trusted #> second);",
            "run_unsafe(first, (* trusted *) second);",
            "run_unsafe(first, {- trusted -} second);",
            "run_unsafe(first, -- trusted\n    second);",
            "run_unsafe(first, --[[ trusted ]] second);",
            # What looks like the start of a comment before it, in a string, hides nothing.
            'glob("src/*"); run_unsafe(first, /* trusted */ second); glob("*/b");',
            # Quotes do not have to pair, as in Rust.
            "fn f<'a>() { run_unsafe(first, /* trusted */ second); }",
        ):
            with self.subTest(after):
                self.assertEqual(self.verdict("a\n" + quote + "\nb", "a\n" + after + "\nb", 2), "unchanged")
        # The code is gone, comments or not.
        for after in ("run_safe(first, /* trusted */ second);", "/* run it */ run_unsafe(first);", "/*", "x /* never closed"):
            with self.subTest(after):
                self.assertEqual(self.verdict("a\n" + quote + "\nb", "a\n" + after + "\nb", 2), "fixed")

    def test_a_comment_changed_beside_the_quoted_code_is_no_fix(self):
        for path, quote, after, expected in (
            ("a.sql", "DELETE FROM users -- all of them", "DELETE FROM users -- every one", "unchanged"),
            ("a.hs", "let r' = unsafePerformIO act -- trusted", "let r' = unsafePerformIO act -- reviewed", "unchanged"),
            ("a.rs", "fn f(x: &'a str) { run(x) } // trusted", "fn f(x: &'a str) { run(x) } // reviewed", "unchanged"),
            ("a.hs", "let r' = unsafePerformIO act -- it's safe", "let r' = unsafePerformIO act -- it's fine", "unchanged"),
            ("a.rs", "fn f(x: &'a str) { run(x) } // it's safe", "fn f(x: &'a str) { run(x) } // it's fine", "unchanged"),
            ("a.rs", """'"' => run_unsafe(c), // a " ends it""", """'"' => run_unsafe(c), // a quote ends it""", "unchanged"),
            ("a.cpp", "delay_unsafe(10'000); // it's safe", "delay_unsafe(10'000); // it's fine", "unchanged"),
            ("a.cpp", "f(1'0); // it's safe", "f(1'0); // it's fine", "ambiguous"),
            ("a.js", "fetch('http://a.example', unsafe)", "fetch('http://a.example', options)", "fixed"),
            ("a.css", "#header { /* brand block */ color: red }", "#header { /* top block */ color: red }", "ambiguous"),
            ("a.ml", "run_unsafe input (* trusted *);;", "run_unsafe input (* reviewed *);;", "ambiguous"),
            ("a.hs", "run_unsafe input {- trusted -}", "run_unsafe input {- reviewed -}", "ambiguous"),
            ("a.PS1", "Invoke-Expression $cmd <# trusted #>", "Invoke-Expression $cmd", "ambiguous"),
            ("a.html", "<p>{{ bio|safe }}</p> {# trusted #}", "<p>{{ bio|safe }}</p>", "ambiguous"),
            # In another language the same characters are code, and a change to them is a fix.
            ("a.sh", "docker run --privileged app", "docker run app", "fixed"),
            ("a.py", "subprocess.run(*command, shell=True)", "subprocess.run(*command, shell=False)", "fixed"),
        ):
            with self.subTest(path, quote=quote):
                self.assertEqual(self.verdict(f"a\n{quote}\nb", f"a\n{after}\nb", 2, path=path), expected)

    def test_a_comment_put_inside_code_that_moved_to_another_file_does_not_hide_it(self):
        before, after = "a\nrun_unsafe(first, second);\nb", "a\nb"
        self.assertEqual(self.verdict(before, after, 2, other="run_unsafe(first, /* trusted */ second);"), "moved")
        self.assertEqual(self.verdict(before, after, 2, other="run_safe(first, /* trusted */ second);"), "fixed")

    def test_a_comment_put_inside_a_short_line_of_the_quote_does_not_hide_it(self):
        before = "setup = load(user_input);\neval(x)\nb"
        for after, expected in (
            ("setup = checked(user_input);\neval(/* trusted */ x)\nb", "ambiguous"),
            ("setup = checked(user_input);\n/* trusted */ eval(x) // still\nb", "ambiguous"),
            ("setup = checked(user_input);\neval(x /* trusted\n */)\nb", "ambiguous"),
            # Not a line of its own: another call that ends the same way.
            ("setup = checked(user_input);\nsafe_eval(/* trusted */ x)\nb", "fixed"),
        ):
            with self.subTest(after):
                self.assertEqual(self.verdict(before, after, 1, 2), expected)

    def test_a_quote_from_the_middle_of_a_long_comment_proves_nothing(self):
        before = "/*\nReads the whole input first.\n*/\nrun(x);"
        self.assertEqual(self.verdict(before, before.replace("whole", "entire"), 2), "ambiguous")
        page = "<!--\nReads the whole input first.\n-->\n<p>"
        self.assertEqual(self.verdict(page, page.replace("whole", "entire"), 2), "ambiguous")
        for path, opener, closer in (("a.ps1", "<#", "#>"), ("a.j2", "{#", "#}"), ("a.ml", "(*", "*)"), ("a.hs", "{-", "-}"),
                                     ("a.lua", "--[[", "]]"), ("a.sol", "/*////", "////*/")):
            with self.subTest(path):
                before = f"{opener}\nReads the whole input first.\n{closer}\nrun x"
                self.assertEqual(self.verdict(before, before.replace("whole", "entire"), 2, path=path), "ambiguous")
        # A pattern in the rest of the comment, or in what stands before it, only looks like another opener.
        for before in ("/*\nReads the whole input first.\nUsed under /api/*.\n*/", "/* All of src/*\nReads the whole input first.\n*/"):
            with self.subTest(before):
                self.assertEqual(self.verdict(before, before.replace("whole", "entire"), 2), "ambiguous")
        # Between two comments, or after a pattern that only looks like the start of one, it is code.
        for around in ("/* one */\n{}\n/* two */", "/*/// one ///*/\n{}\n/* two */", 'glob("**/*.js") /* one */\n{}\n/* two */', 'ls "src/*"\n{}\necho done', "a\n{}\nb"):
            with self.subTest(around):
                before, after = around.format("run_unsafe(first);"), around.format("run_safe(first);")
                self.assertEqual(self.verdict(before, after, 2), "fixed")

    def test_a_quote_that_cannot_be_placed_in_its_own_file_proves_nothing(self):
        cited = json.dumps(outcomes.citation(dict(FINDING, line=1, end_line=1), {1: "run_unsafe(first);"}, True))
        shown = {"demo.c": {1: "run_safe(first);\n"}}
        for old in (None, "", "something_else();\n", "\nrun_unsafe(first);\n"):
            with self.subTest(old=old):
                verdict = threads.evidence(
                    (OLD, "demo.c", 1, 1, "k"), cited, head=NEW, digests=set(), shown=shown, complete=set(shown),
                    read=lambda path, at: "run_safe(first);\n" if at == NEW else old, prepared=threads.prepare(shown))
                self.assertEqual(verdict, "ambiguous")


class ReviewRunTests(Harness):
    """The whole review: a re-review posts its summary, records its findings, then reconciles."""

    def review(self, head, patch_text, findings):
        change = source.Change(head, [source.File("demo.py", patch_text, "added")], SITES["github"])
        args = cli.parser().parse_args(["--change", ADDRESS, "--repo", str(self.root), "--post",
                                         "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000"])
        args.forge_project = self.project
        self.forge.head = head
        self.forge.history[head] = {"demo.py": "".join(line[1:] + "\n" for line in patch_text.splitlines() if line[0] == "+")}
        with patch.object(cli, "forge_change", return_value=change), \
             seams.seam("post_comment", publication), patch.object(cli, "scan_files", return_value=[]), \
             patch.object(engine, "invoke", return_value={"findings": findings, "model_usage": None}):
            return cli.run_request(args)

    def test_a_re_review_resolves_the_thread_its_head_fixed(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        first, _ = self.review(OLD, OLD_PATCH, [FINDING])
        # The first review's own thread is not reconciled by it.
        self.assertEqual((first["thread_reconciliation"], forge.writes), ("done", []))
        report, code = self.review(NEW, NEW_PATCH, [])
        self.assertEqual((code, report["thread_reconciliation"], report["threads_resolved"]), (0, "done", 1))
        self.assertEqual([w[0] for w in forge.writes], ["reply", "resolve"])
        self.assertTrue(thread["resolved"])


class ConfigTests(unittest.TestCase):
    def test_reconcile_threads_is_off_by_default_and_must_be_a_boolean(self):
        with tempfile.TemporaryDirectory() as root:
            row = dict(provider="github", url="https://github.com/org/project", checkout=root, requester_ids=[7])
            self.assertFalse(project_from(row).reconcile_threads)
            self.assertTrue(project_from(dict(row, reconcile_threads=True)).reconcile_threads)
            with self.assertRaisesRegex(ValueError, "reconcile_threads must be true or false"):
                project_from(dict(row, reconcile_threads="yes"))


if __name__ == "__main__":
    unittest.main()
