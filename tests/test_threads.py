import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import cli, engine, forge_status, outcomes, source, threads
from cursor_pr.config import project_from
from cursor_pr.scanners import fence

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
GITLAB_API = "https://gitlab.example/api/v4"
GITLAB_PROJECT = GITLAB_API + "/projects/org%2Fproject"


def marker(head, key="d" * 24):
    return f"\n\n<!-- assay:inline-comment key={key} head={head} -->"


def inline_body(finding=FINDING, head=OLD, prefix="[High] "):
    return prefix + fence(finding["title"], 255) + "\n\n" + fence(finding["message"], 2000) + marker(head)


class Forge:
    """A stub forge holding one change's review threads, answering GitHub's and GitLab's APIs."""

    def __init__(self, test, provider):
        self.test, self.provider = test, provider
        self.threads, self.files, self.requests, self.writes = [], {"demo.py": NEW_FILE}, [], []
        self.head, self.resolve_status, self.reply_refused, self.graphql_refusal = NEW, 200, set(), False
        self.reply_status, self.reply_headers = 403, {}
        # What happens on the forge between the list read and the re-read before a resolution.
        self.before_resolve = lambda thread: None
        self.file_status = 200

    def thread(self, *, body=None, author=ME, resolved=False, replies=(), line=2, path="demo.py"):
        replies = [dict(id=500 + i, author=r[0], body=r[1], hidden=r[2] if len(r) > 2 else False)
                   for i, r in enumerate(replies)]
        row = dict(id=f"T{len(self.threads) + 1}", resolved=resolved, path=path, line=line,
                   notes=[dict(id=100 + len(self.threads), author=author, body=body or inline_body(), hidden=False), *replies])
        self.threads.append(row)
        return row

    def respond(self, request):
        self.requests.append(request)
        url, method = str(request.url), request.method
        if self.provider == "github":
            return self.github(request, url, method)
        return self.gitlab(request, url, method)

    def write(self, kind, thread, body=None):
        self.writes.append((kind, thread["id"], body))

    def find(self, key, value):
        return next(t for t in self.threads if t[key] == value)

    def github(self, request, url, method):
        if url.startswith("https://api.github.com/repos/org/project/issues/7/comments"):
            return httpx.Response(200, json=[{"user": {"id": ME, "type": "Bot"}, "performed_via_github_app": {"id": 85},
                                              "body": f"Cursor review of {self.head}\nreviewed"}])
        if url.startswith("https://api.github.com/repos/org/project/contents/"):
            path = url.split("/contents/", 1)[1].split("?")[0]
            self.test.assertEqual(request.url.params["ref"], self.head)
            self.test.assertEqual(request.headers["Accept"], "application/vnd.github.raw+json")
            if self.file_status != 200:
                return httpx.Response(self.file_status, json={})
            if path not in self.files:
                return httpx.Response(404, json={})
            return httpx.Response(200, content=self.files[path].encode())
        if method == "POST" and url.endswith("/replies"):
            comment = int(url.split("/comments/")[1].split("/")[0])
            thread = next(t for t in self.threads if t["notes"][0]["id"] == comment)
            if thread["id"] in self.reply_refused:
                return httpx.Response(self.reply_status, json={"message": "conversation locked"},
                                      headers=self.reply_headers)
            body = json.loads(request.content)["body"]
            self.write("reply", thread, body)
            thread["notes"].append(dict(id=900, author=ME, body=body, hidden=False))
            return httpx.Response(201, json={})
        self.test.assertEqual((method, url), ("POST", "https://api.github.com/graphql"))
        payload = json.loads(request.content)
        if payload["query"].startswith("mutation"):
            thread = self.find("id", payload["variables"]["id"])
            if self.graphql_refusal:
                return httpx.Response(200, json={"errors": [{"message": "Resource not accessible by integration"}]})
            if self.resolve_status != 200:
                return httpx.Response(self.resolve_status, json={})
            self.write("resolve", thread)
            thread["resolved"] = True
            return httpx.Response(200, json={"data": {"resolveReviewThread": {"thread": {"id": thread["id"], "isResolved": True}}}})
        if "node(id:" in payload["query"]:
            self.before_resolve(self.find("id", payload["variables"]["id"]))
        nodes = [{"id": t["id"], "isResolved": t["resolved"], "path": t["path"], "comments": {
            "totalCount": len(t["notes"]),
            "nodes": [{"databaseId": n["id"], "body": n["body"], "isMinimized": n["hidden"], "originalLine": t["line"],
                       "path": t["path"], "author": {"__typename": "Bot" if n["author"] == ME else "User",
                                                     "login": "x", "databaseId": n["author"]}}
                      for n in t["notes"]]}} for t in self.threads]
        if "node(id:" in payload["query"]:
            node = next(n for n in nodes if n["id"] == payload["variables"]["id"])
            return httpx.Response(200, json={"data": {"node": node}})
        self.test.assertEqual(payload["variables"]["number"], 7)
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}})

    def gitlab(self, request, url, method):
        self.test.assertEqual(request.headers["PRIVATE-TOKEN"], "fixture")
        if url == GITLAB_API + "/user":
            return httpx.Response(200, json={"id": ME})
        if url.startswith(GITLAB_PROJECT + "/repository/files/"):
            path = url.split("/files/", 1)[1].split("/raw")[0].replace("%2F", "/")
            self.test.assertEqual(request.url.params["ref"], self.head)
            if path not in self.files:
                return httpx.Response(404, json={})
            return httpx.Response(200, content=self.files[path].encode())
        discussions = GITLAB_PROJECT + "/merge_requests/7/discussions"

        def row(t):
            # GitLab moves an active note's position to the latest version and keeps the first.
            return {"id": t["id"].lower().replace("t", "f") * 8, "notes": [
                {"id": n["id"], "body": n["body"], "system": n["hidden"], "author": {"id": n["author"]},
                 "resolvable": True, "resolved": t["resolved"], "type": "DiffNote",
                 "position": {"new_path": t["path"], "new_line": t["line"] + 5, "head_sha": self.head},
                 "original_position": {"new_path": t["path"], "new_line": t["line"], "head_sha": OLD}}
                for n in t["notes"]]}
        if method == "GET" and url.startswith(discussions + "?"):
            rows = [row(t) for t in self.threads] if request.url.params["page"] == "1" else []
            return httpx.Response(200, json=rows)
        discussion = url.removeprefix(discussions + "/").split("/")[0].split("?")[0]
        thread = next(t for t in self.threads if t["id"].lower().replace("t", "f") * 8 == discussion)
        if method == "GET":
            self.before_resolve(thread)
            return httpx.Response(200, json=row(thread))
        if method == "POST" and url.endswith("/notes"):
            body = json.loads(request.content)["body"]
            self.write("reply", thread, body)
            thread["notes"].append(dict(id=900, author=ME, body=body, hidden=False))
            return httpx.Response(201, json={})
        self.test.assertEqual((method, request.url.params["resolved"]), ("PUT", "true"))
        if self.resolve_status != 200:
            return httpx.Response(self.resolve_status, json={})
        self.write("resolve", thread)
        thread["resolved"] = True
        return httpx.Response(200, json={})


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
        self.checks = []
        self.start(patch.object(threads, "check_publication",
                                side_effect=lambda project, number, head, body: self.checks.append((number, head, body))))
        client = httpx.Client
        self.forge = None
        transport = httpx.MockTransport(lambda request: self.forge.respond(request))
        self.start(patch.object(forge_status.httpx, "Client", side_effect=lambda **opts: client(transport=transport, **opts)))
        self.start(patch("cursor_pr.source.subprocess.run", side_effect=AssertionError("a real forge helper was executed")))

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
        other = forge.thread(author=HUMAN, body="A human's own comment" + marker(OLD))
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
        forge.resolve_status = 403
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.reconcile("github", plan, evidence)
        for receipt in (self.state / "thread-reconciliation").glob("*.receipts"):
            receipt.unlink()
        forge.resolve_status = 200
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

    def test_a_minimized_reply_is_not_read(self):
        forge = self.setup_forge("github")
        forge.thread(replies=[(HUMAN, "spam", True)])
        self.assertEqual(self.run_twice("github")["threads_resolved"], 1)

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
        forge.thread(line=3)
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"unmatched": 2}, []))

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
        forge.resolve_status = 403
        first, second = forge.thread(), forge.thread()
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("gitlab")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"], report["threads_followed_up"]),
                         ("done", 2, 2))
        self.assertEqual([w[0] for w in forge.writes], ["reply", "reply"])
        # Once allowed, the next head resolves without a second follow-up of the same state.
        forge.resolve_status, forge.head = 200, NEWER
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

    def test_an_expired_credential_or_a_rate_limit_stops_the_run(self):
        for status, headers in ((401, {}), (429, {}), (403, {"x-ratelimit-remaining": "0"}), (403, {"retry-after": "60"})):
            with self.subTest(status=status, headers=headers):
                forge = self.setup_forge("github")
                first, _ = forge.thread(), forge.thread()
                forge.reply_refused, forge.reply_status, forge.reply_headers = {first["id"]}, status, headers
                self.state = self.root / f"state-{status}-{len(headers) and next(iter(headers))}"
                self.state.mkdir()
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}), \
                        self.assertLogs("cursor_pr.threads", level="WARNING"):
                    report = self.run_twice("github")
                self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))

    def test_a_minimized_follow_up_is_not_posted_again(self):
        forge = self.setup_forge("github")
        thread = forge.thread(replies=[(HUMAN, "Not convinced.")])
        self.run_twice("github")
        thread["notes"][-1]["hidden"] = True
        forge.head = NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.reconcile("github", plan, evidence)
        self.assertEqual([w[0] for w in forge.writes], ["reply"])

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
        with patch.object(threads, "check_publication", side_effect=refuse), \
             patch.object(threads, "run_forge", return_value={"headSha": NEWER}), \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("stale", []))
        # A policy refusal at the same head leaves only that thread.
        forge.thread()
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("withheld identifier")), \
             patch.object(threads, "run_forge", return_value={"headSha": NEW}), \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
            report = self.reconcile("github", plan, evidence)
        self.assertEqual((report["thread_reconciliation"], report["threads_reply_refused"], forge.writes), ("done", 2, []))

    def test_a_thread_with_a_comment_github_could_not_return_is_left_alone(self):
        forge = self.setup_forge("github")
        forge.thread()
        original = forge.github

        def with_null(request, url, method):
            response = original(request, url, method)
            if url.endswith("/graphql") and not json.loads(request.content)["query"].startswith("mutation"):
                data = response.json()
                data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["comments"]["nodes"].append(None)
                return httpx.Response(200, json=data)
            return response
        forge.github = with_null
        report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["thread_states"], forge.writes), ("done", {}, []))

    def test_a_graphql_rate_limit_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        original = forge.github

        def limited(request, url, method):
            if url.endswith("/graphql") and json.loads(request.content)["query"].startswith("mutation"):
                return httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED", "message": "limit"}]})
            return original(request, url, method)
        forge.github = limited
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

    def test_a_raised_again_finding_corrects_an_earlier_fixed_follow_up(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        forge.resolve_status = 403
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
        original = forge.github

        def deleted(request, url, method):
            if url.endswith("/graphql"):
                payload = json.loads(request.content)
                if "node(id:" in payload["query"] and payload["variables"]["id"] == gone["id"]:
                    return httpx.Response(200, json={"errors": [{"type": "NOT_FOUND", "message": "gone"}]})
            return original(request, url, method)
        forge.github = deleted
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"], report["threads_resolved"]),
                         ("done", 1, 1))
        self.assertTrue(kept["resolved"])

    def test_a_resolution_whose_answer_was_lost_still_respects_a_reopen(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        original = forge.github

        def lost(request, url, method):
            response = original(request, url, method)
            if url.endswith("/graphql") and json.loads(request.content)["query"].startswith("mutation"):
                raise httpx.ReadTimeout("lost", request=request)
            return response
        forge.github = lost
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.assertEqual(self.run_twice("github")["thread_reconciliation"], "failed")
        self.assertTrue(thread["resolved"])
        thread["resolved"] = False  # Someone reopens it.
        forge.github, forge.head = original, NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.reconcile("github", plan, evidence)
        self.assertFalse(thread["resolved"])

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
        with patch.object(threads, "check_publication", side_effect=check), \
             patch.object(threads, "run_forge", return_value={"headSha": NEWER}), \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], [w[0] for w in forge.writes]), ("stale", ["reply"]))
        self.assertFalse(thread["resolved"])
        self.assertEqual(list((self.state / "thread-reconciliation").glob("*.resolved")), [])

    def test_a_resolution_that_never_left_is_tried_again(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        original = forge.github

        def unreachable(request, url, method):
            if url.endswith("/graphql") and json.loads(request.content)["query"].startswith("mutation"):
                raise httpx.ConnectError("refused", request=request)
            return original(request, url, method)
        forge.github = unreachable
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.assertEqual(self.run_twice("github")["thread_reconciliation"], "failed")
        self.assertFalse(thread["resolved"])
        forge.github, forge.head = original, NEWER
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

    def test_a_resolution_refused_by_a_rate_limit_is_tried_again(self):
        answers = {"429": lambda request: httpx.Response(429, json={}),
                   "graphql": lambda request: httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]})}
        for kind, answer in answers.items():
            with self.subTest(kind):
                forge = self.setup_forge("github")
                thread = forge.thread()
                original = forge.github

                def limited(request, url, method, answer=answer):
                    if url.endswith("/graphql") and json.loads(request.content)["query"].startswith("mutation"):
                        return answer(request)
                    return original(request, url, method)
                forge.github = limited
                self.state = self.root / f"state-limit-{kind}"
                self.state.mkdir()
                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state)}):
                    with self.assertLogs("cursor_pr.threads", level="WARNING"):
                        self.assertEqual(self.run_twice("github")["thread_reconciliation"], "failed")
                    forge.github, forge.head = original, NEWER
                    plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
                    self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 1)
                self.assertTrue(thread["resolved"])

    def test_a_secondary_rate_limit_without_headers_stops_the_run(self):
        forge = self.setup_forge("github")
        first, _ = forge.thread(), forge.thread()
        forge.reply_refused, forge.reply_status = {first["id"]}, 403
        original = forge.github

        def secondary(request, url, method):
            response = original(request, url, method)
            if response.status_code == 403:
                return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})
            return response
        forge.github = secondary
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))

    def test_a_secondary_rate_limit_on_a_file_read_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        original = forge.github

        def secondary(request, url, method):
            if "/contents/" in url:
                # Streamed, as the file read is: the body is not read until someone reads it.
                return httpx.Response(403, stream=httpx.ByteStream(b'{"message": "You have exceeded a secondary rate limit."}'))
            return original(request, url, method)
        forge.github = secondary
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], forge.writes), ("failed", []))

    def test_a_minimized_fixed_follow_up_is_not_resolved_on(self):
        forge = self.setup_forge("github")
        said = f"The review of `{NEW}` ...\n\n<!-- assay:thread-followup head={NEW} state=fixed -->"
        # Already said at this head, then minimized: not said twice at one head, and not resolved on.
        thread = forge.thread(replies=[(ME, said, True)])
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({"fixed": 1}, []))
        self.assertFalse(thread["resolved"])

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

    def test_an_untyped_graphql_error_keeps_the_resolution_record(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        original = forge.github

        def timed_out(request, url, method):
            response = original(request, url, method)
            if url.endswith("/graphql") and json.loads(request.content)["query"].startswith("mutation"):
                return httpx.Response(200, json={"errors": [{"message": "Something went wrong while executing your query."}]})
            return response
        forge.github = timed_out
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.run_twice("github")
        # The mutation may have applied: it counts as the reviewer's, so a later reopen is respected.
        self.assertTrue(thread["resolved"])
        thread["resolved"] = False
        forge.github, forge.head = original, NEWER
        plan, evidence = self.record("github", NEWER, [], NEW_PATCH, seen=3.0)
        self.assertEqual(self.reconcile("github", plan, evidence)["threads_resolved"], 0)

    def test_a_partial_re_review_does_not_reconcile(self):
        forge = self.setup_forge("github")
        forge.thread()
        self.assertEqual(self.run_twice("github", report_state="partial"), {"thread_reconciliation": "skipped"})
        self.assertEqual(forge.writes, [])

    def test_a_forge_that_cannot_confirm_the_head_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("helper failed")), \
             patch.object(threads, "run_forge", side_effect=source.ReviewError("helper failed")) as head, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], head.call_count, forge.writes), ("failed", 1, []))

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
        with patch.object(threads, "check_publication", side_effect=source.ReviewError("refused")), \
             patch.object(threads, "run_forge", return_value={}) as head, \
             self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], head.call_count, forge.writes), ("failed", 1, []))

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

    def test_partial_graphql_data_skips_only_the_unreadable_thread(self):
        forge = self.setup_forge("github")
        unreadable, readable = forge.thread(), forge.thread()
        original = forge.github

        def partial(request, url, method):
            response = original(request, url, method)
            if url.endswith("/graphql") and "reviewThreads" in json.loads(request.content)["query"]:
                data = response.json()
                data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["comments"]["nodes"].append(None)
                data["errors"] = [{"type": "FORBIDDEN", "message": "Resource not accessible"}]
                return httpx.Response(200, json=data)
            return response
        forge.github = partial
        report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolved"]), ("done", 1))
        self.assertTrue(readable["resolved"])
        self.assertFalse(unreadable["resolved"])

    def test_a_current_head_thread_seen_resolved_is_remembered(self):
        forge = self.setup_forge("github")
        thread = forge.thread(body=inline_body(head=NEW), resolved=True)
        self.run_twice("github")
        [record] = (self.state / "thread-reconciliation").glob("*.resolved")
        self.assertIn(hashlib.sha256(thread["id"].encode()).hexdigest()[:24], record.read_text())

    def test_comment_ids_past_32_bits_are_read_from_the_full_id(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        original = forge.github

        def big(request, url, method):
            if url.endswith("/replies"):
                self.assertEqual(int(url.split("/comments/")[1].split("/")[0]), 2**31 + thread["notes"][0]["id"])
                return original(request, url.replace(str(2**31 + thread["notes"][0]["id"]), str(thread["notes"][0]["id"])), method)
            response = original(request, url, method)
            if url.endswith("/graphql") and "comments(first" in json.loads(request.content)["query"]:
                data = response.json()
                nodes = (data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
                         if "repository" in data["data"] else [data["data"]["node"]])
                for node in nodes:
                    for row in node["comments"]["nodes"]:
                        row["fullDatabaseId"], row["databaseId"] = str(2**31 + row["databaseId"]), None
                return httpx.Response(200, json=data)
            return response
        forge.github = big
        report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolved"]), ("done", 1))

    def test_an_unknown_resolution_or_page_state_is_not_guessed(self):
        forge = self.setup_forge("github")
        thread = forge.thread()
        original = forge.github

        def nulled(field):
            def answer(request, url, method):
                response = original(request, url, method)
                if url.endswith("/graphql") and "reviewThreads" in json.loads(request.content)["query"]:
                    data = response.json()
                    listing = data["data"]["repository"]["pullRequest"]["reviewThreads"]
                    if field == "isResolved":
                        listing["nodes"][0]["isResolved"] = None
                    else:
                        listing["pageInfo"]["hasNextPage"] = None
                    data["errors"] = [{"message": "field error"}]
                    return httpx.Response(200, json=data)
                return response
            return answer
        forge.github = nulled("isResolved")
        report = self.run_twice("github")
        self.assertEqual((report["thread_states"], forge.writes), ({}, []))
        self.assertEqual(list((self.state / "thread-reconciliation").glob("*.resolved")), [])
        forge.github = nulled("hasNextPage")
        plan, evidence = self.record("github", NEW, [], NEW_PATCH, seen=2.0)
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            self.assertEqual(self.reconcile("github", plan, evidence)["thread_reconciliation"], "failed")
        self.assertFalse(thread["resolved"])

    def test_a_gitlab_discussion_of_unknown_resolution_is_left_alone(self):
        forge = self.setup_forge("gitlab")
        forge.thread()
        original = forge.gitlab

        def unknown(request, url, method):
            response = original(request, url, method)
            if method == "GET" and "/discussions?" in url:
                rows = response.json()
                for row in rows:
                    row["notes"][0].pop("resolved")
                return httpx.Response(200, json=rows)
            return response
        forge.gitlab = unknown
        report = self.run_twice("gitlab")
        self.assertEqual((report["thread_states"], forge.writes), ({}, []))
        self.assertEqual(list((self.state / "thread-reconciliation").glob("*.resolved")), [])

    def test_a_gitlab_note_that_cannot_be_read_makes_the_thread_incomplete(self):
        forge = self.setup_forge("gitlab")
        thread = forge.thread()
        original = forge.gitlab

        def unreadable(request, url, method):
            response = original(request, url, method)
            if method == "GET" and "/discussions?" in url:
                rows = response.json()
                for row in rows:
                    row["notes"].append(None)  # A human reply GitLab could not return.
                return httpx.Response(200, json=rows)
            return response
        forge.gitlab = unreadable
        self.run_twice("gitlab")
        self.assertEqual(forge.writes, [])
        self.assertFalse(thread["resolved"])

    def test_a_graphql_outage_on_the_re_read_stops_the_run(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        original = forge.github

        def outage(request, url, method):
            if url.endswith("/graphql") and "node(id:" in json.loads(request.content)["query"]:
                return httpx.Response(200, json={"data": None, "errors": [{"message": "Something went wrong"}]})
            return original(request, url, method)
        forge.github = outage
        with self.assertLogs("cursor_pr.threads", level="WARNING"):
            report = self.run_twice("github")
        self.assertEqual((report["thread_reconciliation"], report["threads_resolve_refused"]), ("failed", 0))
        self.assertEqual([w[0] for w in forge.writes], ["reply"])

    def test_a_minimized_fixed_follow_up_is_said_again_visibly(self):
        forge = self.setup_forge("github")
        said = f"The review of `{OLD}` ...\n\n<!-- assay:thread-followup head={OLD} state=fixed -->"
        thread = forge.thread(replies=[(ME, said, True)])
        report = self.run_twice("github")
        self.assertEqual(([w[0] for w in forge.writes], report["threads_resolved"]), (["reply", "resolve"], 1))
        self.assertTrue(thread["resolved"])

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

    def test_a_graphql_refusal_to_resolve_counts_and_goes_on(self):
        forge = self.setup_forge("github")
        forge.thread(), forge.thread()
        forge.graphql_refusal = True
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


class ReviewRunTests(Harness):
    """The whole review: a re-review posts its summary, records its findings, then reconciles."""

    def review(self, head, patch_text, findings):
        change = source.Change(head, [source.File("demo.py", patch_text, "added")], SITES["github"])
        args = cli.parser().parse_args(["--change", ADDRESS, "--repo", str(self.root), "--post",
                                         "--cache-dir", str(self.root / "cache"), "--max-input-tokens", "6000"])
        args.forge_project = self.project
        self.forge.head = head
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "post_comment"), patch.object(cli, "scan_files", return_value=[]), \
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
