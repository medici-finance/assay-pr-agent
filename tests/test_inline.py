import sys
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import attempt, cli, edit_evidence, engine, forge_status, inline, publication, source
from cursor_pr.config import project_from
from cursor_pr.scanners import fence
import cursor_pr.automatic as eligibility  # `automatic` is a variable of a test here
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

HEAD = "a" * 40
SLUG = "org/project"
ADDRESS = SLUG + "#7"
ME = 42
SITES = {"github": "https://github.com/" + SLUG + "/pull/7",
         "gitlab": "https://gitlab.example/" + SLUG + "/-/merge_requests/7"}
HOSTILE = "@all [click](https://evil.example) `x`"
FINDINGS = [{"path": "src/app.py", "line": 3, "end_line": 3, "title": "Unchecked input", "message": "Validate it."},
            {"path": "src/util.py", "line": 9, "end_line": 10, "title": "Off by one", "message": "Start at zero."}]
UNPLACEABLE = [{"path": "/etc/passwd", "line": 3, "end_line": 3, "title": "t", "message": "m"},
               {"path": "../escape.py", "line": 3, "end_line": 3, "title": "t", "message": "m"},
               {"path": "src/app.py", "line": 0, "end_line": 0, "title": "t", "message": "m"}]
SUMMARIES = "https://api.github.com/repos/org/project/issues/7/comments?page=1&per_page=100"
LOG = "cursor_pr.inline"


def outside_code_spans(text):
    """Drop the spans Markdown renders as code; only what remains is live Markdown."""
    return re.sub(r"(`+).*?\1", "", text, flags=re.S)


def summary(head=HEAD, author=ME, kind="Bot", app=85):
    return {"user": {"id": author, "type": kind}, "performed_via_github_app": {"id": app},
            "body": f"Cursor review of {head}\nreviewed\n- Input finding"}


def key(comment):
    """A stand-in for the library's key: what matters here is that the helper names one per comment."""
    return hashlib.sha256(json.dumps([comment["Path"], comment["Line"], comment["Body"]]).encode()).hexdigest()[:24]


class InlineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.start(patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.example/api/v4", "REVIEW_FORGE_APP_ID": "85",
                                           "REVIEW_STATE_DIR": str(self.state), "REVIEW_FORGE_OPERATOR": "alice:13",
                                           "REVIEW_PRIVATE_REPOSITORIES": "org/secret",
                                           "REVIEW_WITHHELD_IDENTIFIERS": "Codename, other"}))
        os.environ.pop("REVIEW_INLINE_COMMENTS", None)
        self.lookup = self.start(patch.object(forge_status, "reviewer_token", return_value="fixture"))
        # Only GitLab's receipts are scoped by the credential; the token itself goes nowhere.
        self.credential = self.start(patch.object(inline, "reviewer_token", return_value="gitlab-fixture"))
        # A scanner finding that must never reach an inline comment.
        scanner = {"tool": "shellcheck", "path": "demo.py", "state": "complete",
                   "findings": [{"path": "demo.py", "rule": "SC2086", "line": 1, "message": "Quote it."}]}
        self.start(patch.object(cli, "scan_files", return_value=[scanner]))
        # Regular's code evidence reads pinned blobs with git, which the guard below forbids; it has its own tests.
        self.evidence = self.start(patch.object(edit_evidence, "select", autospec=True, return_value=[]))
        self.requests, self.events, self.calls = [], [], []
        self.head, self.comments, self.status, self.error = HEAD, [summary()], 200, None
        # What the library does with each comment, by path; posted unless named here.
        self.results, self.library_error, self.answer = {}, None, None
        client = httpx.Client
        transport = httpx.MockTransport(self.respond)
        self.start(patch.object(forge_status.httpx, "Client", side_effect=lambda **opts: client(transport=transport, **opts)))
        self.start(patch.object(inline, "run_forge", side_effect=self.forge))
        # The retry checks the live head separately from the immutable diff supplied by exercise().
        live_head = self.start(patch.object(cli, "open_change", side_effect=lambda *args: ([7], {"headSha": self.head})))
        self.start(patch.object(attempt, "open_change", live_head))
        # No forge helper may run for real, whatever a later change to the mocks.
        self.start(patch("cursor_pr.source.subprocess.run", side_effect=AssertionError("a real forge helper was executed")))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def forge(self, verb, project, *, numbers=(), review=None, receipts=None, audit_file=None, timeout=45):
        self.assertIs(project, self.project)
        self.events.append("forge:" + verb)
        if verb == "change":
            self.assertEqual(list(numbers), [7])
            return {"url": SITES["github"], "state": "open", "headSha": self.head}
        self.assertEqual((verb, list(numbers)), ("review-comments", []))
        if self.automatic:
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, inline.TIMEOUT)
        else:
            self.assertEqual(timeout, inline.TIMEOUT)
        self.calls.append(dict(review=review, receipts=receipts))
        # The caller holds its lock for this change and head while the library writes.
        lock = hashlib.sha256(json.dumps([project.key, 7, HEAD]).encode()).hexdigest()
        with (self.state / "inline-publications" / (lock + ".lock")).open("a") as competing, self.assertRaises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Its own audit file, under the same lock as the change and head it is for.
        self.assertEqual(audit_file, self.state / "inline-publications" / (lock + ".audit.jsonl"))
        for index, comment in enumerate(review["Comments"], 1):
            # As the library refuses a whole call for one body its outbound checks turn away.
            if "codename" in comment["Body"].lower():
                return {"outcomes": [], "audit": [], "error": f"inline comment {index}: comment names a withheld identifier codename"}
        if self.answer is not None:
            if isinstance(self.answer, dict) and isinstance(self.answer.get("audit"), list):
                with audit_file.open("a") as kept:
                    kept.writelines(json.dumps(record) + "\n" for record in self.answer["audit"])
            return self.answer
        outcomes, audit = [], []
        # As the library does: what needs no write is settled first, then what it writes.
        written = [c for c in review["Comments"] if key(c) not in receipts and self.results.get(c["Path"]) != "unplaceable"]
        for comment in [c for c in review["Comments"] if c not in written] + written:
            result = "already-present" if key(comment) in receipts else self.results.get(comment["Path"], "posted")
            if result == "stop":
                break
            outcomes.append({"key": key(comment), "path": comment["Path"], "line": comment["Line"], "result": result,
                             **({"forgeId": 91} if result == "posted" else {})})
            audit.append({"operation": "inline-comment", "repository": SLUG, "number": 7, "head": HEAD,
                          "result": result, "path": comment["Path"], "line": comment["Line"], "key": key(comment)})
        answer = {"outcomes": outcomes, "audit": audit}
        # The helper appends each record to the file as the library makes it.
        with audit_file.open("a") as kept:
            kept.writelines(json.dumps(record) + "\n" for record in audit)
        if self.library_error:
            answer["error"] = self.library_error
        return answer

    def respond(self, request):
        self.requests.append(request)
        self.events.append("http:" + request.method + " " + str(request.url))
        if self.error:
            raise self.error
        page = int(request.url.params["page"])
        self.assertEqual((request.method, str(request.url), request.headers["Authorization"]),
                         ("GET", SUMMARIES.replace("?page=1", f"?page={page}"), "Bearer fixture"))
        pages = getattr(self, "summary_pages", None)
        if pages is None:
            return httpx.Response(self.status, json=self.comments)
        last = {"Link": f'<{SUMMARIES.replace("?page=1", f"?page={max(pages)}")}>; rel="last"'}
        return httpx.Response(200, json=pages.get(page, []), headers=last)

    def exercise(self, provider, *options, findings=FINDINGS, model=None, desk_error=None, cache=None,
                 automatic=False, visibility="private"):
        files = [source.File("demo.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        change = source.Change(HEAD, files, SITES[provider])
        args = cli.parser().parse_args(["--change", ADDRESS, "--repo", str(self.root), *options,
                                         "--cache-dir", str(cache or self.root / "cache"), "--max-input-tokens", "6000"])
        site = SITES[provider].removesuffix("/pull/7" if provider == "github" else "/-/merge_requests/7")
        self.project = project_from(dict(provider=provider, url=site, checkout=str(self.root), requester_ids=[7],
                                         visibility=visibility))
        args.forge_project = self.project
        self.automatic = automatic
        if automatic:
            args.automatic_review_snapshot = object()
        with patch.object(cli, "forge_change", return_value=change), \
             seams.seam("post_comment", publication, side_effect=desk_error or (lambda *call, **kw: self.events.append("summary"))) as desk, \
             patch.object(engine, "invoke", return_value={"findings": findings, "model_usage": None}), \
             (patch.object(attempt, "review", side_effect=model) if model else contextlib.nullcontext()):
            report, code = cli.run_request(args)
        self.summary_body = desk.call_args.args[3] if desk.called else ""
        return report, code, desk.call_count

    def test_automatic_gate_runs_for_each_inline_write_and_keeps_the_posted_summary(self):
        verdicts = [None] * 6 + [source.ReviewError("Automatic review eligibility changed")]
        rated = [dict(FINDINGS[0], severity="high"), dict(FINDINGS[1], severity="low")]
        with seams.seam("confirm_automatic_snapshot", eligibility, side_effect=verdicts) as guard, \
             seams.seam("check_automatic_commands", eligibility) as commands, \
             seams.seam("reserve_automatic_attempt", attempt), \
             self.assertLogs(LOG, level="WARNING"):
            report, code, _ = self.exercise("github", "--post", "--inline-comments", findings=rated, automatic=True)
        self.assertEqual(guard.call_count, 7)  # Two checks for the provider and per allowed write, then refusal.
        self.assertEqual(commands.call_count, 3)  # Review pass and the two authorized publications.
        self.assertEqual(len(self.calls), 1)
        [sent] = self.calls[0]["review"]["Comments"]
        self.assertEqual(sent["DisplayPrefix"], "[High] ")
        self.assertEqual(report["severity_counts"]["high"], 1)
        self.assertEqual((code, report["publication"], self.inline_keys(report)), (
            0, "posted-or-already-present", {"inline_publication": "stale", "inline_posted": 1, "inline_refused": 0}))

    def inline_keys(self, report):
        return {k: v for k, v in report.items() if k.startswith("inline")}

    def audit(self):
        [path] = list((self.state / "inline-publications").glob("*.audit.jsonl")) or [self.state / "none"]
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_github_publishes_through_the_audited_helper(self):
        report, code, posts = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((code, report["publication"], self.inline_keys(report)),
                         (0, "posted-or-already-present", {"inline_publication": "posted", "inline_posted": 2, "inline_refused": 0}))
        rows, _ = inline.comments(report)
        [call] = self.calls
        self.assertEqual(call, dict(receipts=[], review=dict(
            Number=7, Head=HEAD, MaxVisibility="private", AuthorID=ME, HumanLogins=["alice:13"],
            PrivateRepositories=["org/secret"], WithheldIdentifiers=["codename", "other"],
            Comments=[dict(Path=path, Line=line, Body=body) for path, line, body, _ in rows])))
        self.assertEqual([c["Body"] for c in call["review"]["Comments"]],
                         ["` Unchecked input `\n\n` Validate it. `", "` Off by one `\n\n` Start at zero. `"])
        # The summary is posted first; the only request of this module's own is the identity read.
        self.assertEqual(self.events, ["summary", "http:GET " + SUMMARIES, "forge:review-comments"])
        self.assertEqual((posts, self.lookup.call_args.args), (1, ("github", SLUG, self.root)))
        self.assertNotIn("fixture", json.dumps(report))

    def test_gitlab_makes_no_request_of_its_own(self):
        report, code, _ = self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual((code, self.inline_keys(report)), (0, {"inline_publication": "posted", "inline_posted": 2, "inline_refused": 0}))
        # The library reads the account from the token itself, and the old paths from the change.
        self.assertEqual((self.calls[0]["review"]["AuthorID"], self.requests, self.events),
                         (0, [], ["summary", "forge:review-comments"]))
        self.lookup.assert_not_called()

    def test_github_binds_review_identity_to_configured_app(self):
        self.comments = [summary(author=99, app=99), summary(author=7, kind="User"), summary(head="b" * 40, author=8), summary()]
        self.assertEqual(self.exercise("github", "--post", "--inline-comments")[0]["inline_publication"], "posted")
        self.assertEqual(self.calls[0]["review"]["AuthorID"], ME)
        # Without a reviewer identity nothing is sent, rather than a duplicate.
        for comments in ([], [summary(author="42")], [summary(kind="User")], [summary(app=99)], [summary(head="b" * 40)]):
            self.comments, self.calls = comments, []
            with self.assertLogs(LOG, level="WARNING") as logs:
                report, code, posts = self.exercise("github", "--post", "--inline-comments")
            self.assertEqual((code, report["inline_publication"], posts, self.calls), (0, "failed", 1, []))
            self.assertEqual([r.getMessage() for r in logs.records],
                             ["Inline comment publication for org/project#7 stopped (Could not identify the reviewer identity on the change)"])
        self.comments, self.calls = [summary()], []
        with patch.dict(os.environ, {"REVIEW_FORGE_APP_ID": "x"}), self.assertLogs(LOG, level="WARNING"):
            self.assertEqual(self.exercise("github", "--post", "--inline-comments")[0]["inline_publication"], "failed")
        self.assertEqual(self.calls, [])

    def test_a_long_conversation_is_read_from_its_newest_page(self):
        filler = [summary(author=7, kind="User")] * 100
        self.summary_pages = {n: filler for n in range(1, 25)} | {25: [summary()]}
        self.assertEqual(self.exercise("github", "--post", "--inline-comments")[0]["inline_publication"], "posted")
        # The first page names the last; the newest page holds the summary, so the read stops there.
        self.assertEqual([int(r.url.params["page"]) for r in self.requests], [1, 25])
        self.assertEqual(self.calls[0]["review"]["AuthorID"], ME)
        # A summary older than the pages read is not found, and nothing is sent.
        self.summary_pages, self.requests, self.calls = {n: filler for n in range(1, 26)} | {3: [summary()]}, [], []
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((report["inline_publication"], self.calls), ("failed", []))
        self.assertIn("Too many GitHub comments", logs.output[0])
        self.assertEqual([int(r.url.params["page"]) for r in self.requests], [1, *range(25, 5, -1)])

    def test_receipts_belong_to_the_account_that_posted(self):
        self.exercise("github", "--post", "--inline-comments")
        self.comments, self.calls = [summary(author=77, app=86)], []
        with patch.dict(os.environ, {"REVIEW_FORGE_APP_ID": "86"}):
            self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((self.calls[0]["review"]["AuthorID"], self.calls[0]["receipts"]), (77, []))

    def test_gitlab_receipts_belong_to_the_credential(self):
        self.exercise("gitlab", "--post", "--inline-comments")
        self.calls = []
        self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual(len(self.calls[0]["receipts"]), 2)
        self.assertEqual(self.credential.call_args.args, ("gitlab", SLUG, self.root))
        self.credential.return_value, self.calls = "another-account", []
        self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual(self.calls[0]["receipts"], [])
        for path in (self.state / "inline-publications").iterdir():
            self.assertNotIn("fixture", path.name + (path.read_text() if path.is_file() else ""))

    def test_a_helper_stopped_without_an_answer_counts_what_it_recorded(self):
        def stalls(verb, project, *, review=None, receipts=None, audit_file=None, **kw):
            if verb != "review-comments":
                return {"headSha": HEAD}
            first = review["Comments"][0]
            other = {"operation": "inline-comment", "repository": "org/other", "number": 7, "head": HEAD,
                     "result": "posted", "path": "x", "line": 1, "key": "1" * 24}
            with audit_file.open("a") as kept:
                kept.write(json.dumps(other | {"repository": SLUG, "head": "b" * 40}) + "\n" + json.dumps(other) + "\n{torn\n")
                kept.write(json.dumps({"operation": "inline-comment", "repository": SLUG, "number": 7, "head": HEAD,
                                       "result": "posted", "path": first["Path"], "line": first["Line"], "key": key(first)}) + "\n")
            raise source.ReviewError("pr-agent-forge review-comments exited -9")
        inline.run_forge.side_effect = stalls
        with self.assertLogs(LOG, level="WARNING"):
            report, code, _ = self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual((code, self.inline_keys(report)), (0, {"inline_publication": "failed", "inline_posted": 1, "inline_refused": 0}))
        # A failure to save the receipts does not hide the helper's own failure.
        [receipts] = (self.state / "inline-publications").glob("*.receipts")
        saved = receipts.read_text()
        receipts.unlink()
        with patch.object(inline, "private_file", side_effect=OSError("No space left on device")), \
             self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("gitlab", "--post", "--inline-comments", cache=self.root / "full")
        self.assertEqual(report["inline_posted"], 1)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "Inline comment receipts for org/project#7 were not saved (OSError)",
            "Inline comment publication for org/project#7 stopped (pr-agent-forge review-comments exited -9)"])
        receipts.write_text(saved)
        self.assertEqual(receipts.read_text().split(), [key(dict(Path="src/app.py", Line=3, Body=inline.comments({"findings": FINDINGS})[0][0][2]))])

    def test_a_receipt_that_cannot_be_saved_still_counts_what_was_posted(self):
        with patch.object(inline, "private_file", side_effect=OSError("No space left on device")), \
             self.assertLogs(LOG, level="WARNING") as logs:
            report, code, _ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((code, self.inline_keys(report)), (0, {"inline_publication": "failed", "inline_posted": 2, "inline_refused": 0}))
        self.assertIn("stopped (OSError)", logs.output[0])

    def test_unplaceable_and_left_out_findings_are_counted(self):
        self.results = {"src/util.py": "unplaceable"}
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, code, posts = self.exercise("gitlab", "--post", "--inline-comments", findings=FINDINGS + UNPLACEABLE)
        self.assertEqual((code, posts, self.inline_keys(report)),
                         (0, 1, {"inline_publication": "posted", "inline_posted": 1, "inline_refused": 4}))
        # A finding that cannot name a line in the diff is never sent.
        self.assertEqual([c["Path"] for c in self.calls[0]["review"]["Comments"]], ["src/app.py", "src/util.py"])
        self.assertEqual(logs.output, ["WARNING:cursor_pr.inline:Inline comments for org/project#7: 1 posted, 4 refused by the forge or left out"])
        # Findings none of which can be placed are not a run that was off.
        self.calls = []
        with self.assertLogs(LOG, level="WARNING"):
            report, *_ = self.exercise("gitlab", "--post", "--inline-comments", findings=UNPLACEABLE, cache=self.root / "bad-cache")
        self.assertEqual((self.inline_keys(report), self.calls),
                         ({"inline_publication": "failed", "inline_posted": 0, "inline_refused": 3}, []))
        # Nothing placed by this run is not a publication, also when the rest was already there.
        self.results = {"src/app.py": "unplaceable", "src/util.py": "unplaceable"}
        with self.assertLogs(LOG, level="WARNING"):
            report, *_ = self.exercise("gitlab", "--post", "--inline-comments", cache=self.root / "other-cache")
        self.assertEqual(self.inline_keys(report), {"inline_publication": "failed", "inline_posted": 0, "inline_refused": 1})
        self.assertEqual([o["result"] for o in self.audit()][-2:], ["already-present", "unplaceable"])

    def test_outcomes_out_of_input_order_are_matched_by_place(self):
        # The first finding needs a write and the second does not, so the library answers for it first.
        self.results = {"src/util.py": "unplaceable"}
        with self.assertLogs(LOG, level="WARNING"):
            report, *_ = self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual(self.inline_keys(report), {"inline_publication": "posted", "inline_posted": 1, "inline_refused": 1})
        self.assertEqual(len(list((self.state / "inline-publications").glob("*.receipts"))), 1)

    def test_findings_that_read_the_same_on_one_line_are_sent_once(self):
        twin = dict(FINDINGS[0], end_line=5, severity="high")
        long = [dict(FINDINGS[1], title="T" * 300 + suffix) for suffix in ("a", "b")]
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("github", "--post", "--inline-comments", findings=[FINDINGS[0], twin, *long])
        self.assertEqual([c["Path"] for c in self.calls[0]["review"]["Comments"]], ["src/app.py", "src/util.py"])
        self.assertEqual(self.calls[0]["review"]["Comments"][0]["DisplayPrefix"], "[High] ")
        # The exact twin is carried by the comment placed; the title whose tail the cap cut is left out.
        self.assertEqual(self.inline_keys(report), {"inline_publication": "posted", "inline_posted": 2, "inline_refused": 1})
        self.assertIn("2 posted, 1 refused", logs.output[0])
        rows, refused = inline.comments({"findings": [FINDINGS[0], twin, FINDINGS[1]]})
        self.assertEqual((len(rows), refused), (2, 0))
        # A third copy of a cut title is no more left out than the second.
        rows, refused = inline.comments({"findings": [*long, long[1]]})
        self.assertEqual((len(rows), refused), (1, 1))
        rows, refused = inline.comments({"findings": [FINDINGS[0], dict(FINDINGS[0])]})
        self.assertEqual((len(rows), refused), (1, 0))
        # A line break the comment shows as a space leaves nothing out.
        rows, refused = inline.comments({"findings": [FINDINGS[0], dict(FINDINGS[0], title="Unchecked\ninput")]})
        self.assertEqual((len(rows), refused), (1, 0))
        # A folded twin does not hide a finding that is left out.
        rows, refused = inline.comments({"findings": [FINDINGS[0], dict(FINDINGS[0]), UNPLACEABLE[0]]})
        self.assertEqual((len(rows), refused), (1, 1))

    def test_severity_is_display_metadata_and_reuses_legacy_receipts(self):
        for provider in ("github", "gitlab"):
            with self.subTest(provider=provider):
                self.calls = []
                self.exercise(provider, "--post", "--inline-comments")
                legacy = self.calls[0]["review"]["Comments"][0]
                rated = [dict(FINDINGS[0], severity="high"), dict(FINDINGS[1], severity="low")]
                report, *_ = self.exercise(provider, "--post", "--inline-comments", findings=rated,
                                           cache=self.root / "rated")
                self.assertEqual(self.calls[-1]["review"]["Comments"][0], dict(legacy, DisplayPrefix="[High] "))
                self.assertEqual(report["inline_publication"], "already-present")

    def test_public_summary_and_inline_keep_findings_when_a_severity_is_withheld(self):
        rated = [dict(FINDINGS[0], severity="high"), dict(FINDINGS[1], severity="low")]
        with patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": " HIGH "}):
            report, code, _ = self.exercise("github", "--post", "--inline-comments", findings=rated, visibility="public")
        self.assertEqual((code, report["inline_publication"]), (0, "posted"))
        self.assertEqual(report["severity_counts"]["high"], 1)
        with self.subTest(surface="summary"):
            self.assertNotIn("high", self.summary_body.lower())
            self.assertIn("Unchecked input", self.summary_body)
            self.assertIn("[Low]", self.summary_body)
        with self.subTest(surface="inline"):
            first, second = self.calls[0]["review"]["Comments"]
            self.assertNotIn("DisplayPrefix", first)
            self.assertIn("Unchecked input", first["Body"])
            self.assertEqual(second["DisplayPrefix"], "[Low] ")

    def test_a_comment_the_library_refuses_is_left_out_and_the_rest_sent(self):
        secret = dict(FINDINGS[0], line=5, message="Long text. " * 30 + "Ask Codename.")
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("github", "--post", "--inline-comments", findings=[FINDINGS[0], secret, FINDINGS[1]])
        self.assertEqual([len(c["review"]["Comments"]) for c in self.calls], [3, 2])
        self.assertEqual([c["Line"] for c in self.calls[1]["review"]["Comments"]], [3, 9])
        self.assertEqual(self.inline_keys(report), {"inline_publication": "posted", "inline_posted": 2, "inline_refused": 1})
        self.assertEqual(logs.output[0], "WARNING:cursor_pr.inline:Inline comment 2 for org/project#7 was refused by the library's checks and left out")
        # When every comment is refused, each is left out and counted, and nothing is posted.
        self.calls = []
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("github", "--post", "--inline-comments", findings=[secret, dict(secret, line=6)],
                                       cache=self.root / "two")
        self.assertEqual([len(c["review"]["Comments"]) for c in self.calls], [2, 1])
        self.assertEqual(self.inline_keys(report), {"inline_publication": "failed", "inline_posted": 0, "inline_refused": 2})

    def test_an_automatic_refusal_counts_as_in_a_manual_run(self):
        # Automatic publication sends one comment per call. A refused comment is left out and counted, as in
        # a manual run, and does not turn the rest being already present into a failure.
        secret = dict(FINDINGS[0], line=5, message="Ask Codename.")
        self.results = {"src/app.py": "already-present"}
        for automatic in (False, True):
            with self.subTest(automatic=automatic), \
                 seams.seam("confirm_automatic_snapshot", eligibility, return_value=None), \
                 seams.seam("check_automatic_commands", eligibility), \
                 seams.seam("reserve_automatic_attempt", attempt), self.assertLogs(LOG, level="WARNING"):
                report, *_ = self.exercise("github", "--post", "--inline-comments", findings=[FINDINGS[0], secret],
                                           automatic=automatic, cache=self.root / str(automatic))
                self.assertEqual(self.inline_keys(report), {"inline_publication": "already-present",
                                                            "inline_posted": 0, "inline_refused": 1})

    def test_receipts_are_kept_and_handed_back_on_the_next_run(self):
        self.results = {"src/util.py": "unplaceable"}
        with self.assertLogs(LOG, level="WARNING"):
            self.exercise("github", "--post", "--inline-comments")
        first = self.calls[0]["review"]["Comments"]
        # Only what landed has a receipt: a line the forge could not place may be tried again.
        self.results, self.calls = {}, []
        report, *_ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual(self.calls[0]["receipts"], [key(first[0])])
        self.assertEqual(self.inline_keys(report), {"inline_publication": "posted", "inline_posted": 1, "inline_refused": 0})
        self.calls = []
        report, *_ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual(self.calls[0]["receipts"], sorted(key(c) for c in first))
        self.assertEqual(self.inline_keys(report), {"inline_publication": "already-present", "inline_posted": 0, "inline_refused": 0})
        receipts = list((self.state / "inline-publications").glob("*.receipts"))
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in receipts], ["0o600"])

    def test_the_helper_is_told_where_to_keep_the_audit_records(self):
        self.results = {"src/util.py": "unplaceable"}
        with self.assertLogs(LOG, level="WARNING"):
            self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual([(r["result"], r["path"]) for r in self.audit()], [("unplaceable", "src/util.py"), ("posted", "src/app.py")])
        # A refusal is recorded too, and the file only grows.
        self.library_error, self.results = "reviewed head differs from current head", {"src/app.py": "stop"}
        self.answer = {"outcomes": [], "audit": [{"operation": "inline-comment", "result": "refused", "path": "src/app.py"}],
                       "error": "repository visibility exceeds the configured publication scope or could not be verified"}
        with self.assertLogs(LOG, level="WARNING"):
            report, *_ = self.exercise("gitlab", "--post", "--inline-comments")
        self.assertEqual(report["inline_publication"], "failed")
        self.assertEqual([r["result"] for r in self.audit()], ["unplaceable", "posted", "refused"])

    def test_a_failed_write_keeps_the_summary_and_what_landed(self):
        self.results, self.library_error = {"src/util.py": "stop"}, "post inline review: HTTP 502"
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, code, posts = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((code, report["publication"], report["state"], posts), (0, "posted-or-already-present", "reviewed", 1))
        self.assertEqual(self.inline_keys(report), {"inline_publication": "failed", "inline_posted": 1, "inline_refused": 0})
        self.assertEqual(logs.output, ["WARNING:cursor_pr.inline:Inline comment publication for org/project#7 stopped (post inline review: HTTP 502)"])
        # The head did not move, so the failure is not called stale; the one that landed has a receipt.
        self.assertEqual(self.events[-2:], ["forge:review-comments", "forge:change"])
        self.results, self.library_error, self.calls = {}, None, []
        report, *_ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual(len(self.calls[0]["receipts"]), 1)
        self.assertEqual(self.inline_keys(report), {"inline_publication": "posted", "inline_posted": 1, "inline_refused": 0})

    def test_a_moved_head_is_reported_stale(self):
        self.library_error, self.head = "reviewed head %s differs from current head %s" % (HEAD, "b" * 40), "b" * 40
        self.results = {"src/util.py": "stop"}
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, code, _ = self.exercise("gitlab", "--post", "--inline-comments")
        # What was posted before the push is still counted.
        self.assertEqual((code, self.inline_keys(report)), (0, {"inline_publication": "stale", "inline_posted": 1, "inline_refused": 0}))
        self.assertEqual(logs.output, ["WARNING:cursor_pr.inline:Inline comments for org/project#7 were not posted (the change moved on since the review)"])

    def test_a_helper_failure_or_an_invalid_answer_changes_nothing_else(self):
        rows, _ = inline.comments({"findings": FINDINGS})
        good = {"key": "0" * 24, "path": rows[0][0], "line": rows[0][1], "result": "posted"}
        for answer in (source.ReviewError("pr-agent-forge review-comments exited 1: unknown forge operation"), [],
                       {"outcomes": None, "audit": []}, {"outcomes": [good]},
                       {"outcomes": [good | {"result": "failed"}], "audit": []},
                       {"outcomes": [good | {"path": "src/util.py"}], "audit": []},
                       {"outcomes": [good | {"line": 4}], "audit": []}, {"outcomes": [good | {"key": "x"}], "audit": []},
                       {"outcomes": [good, good, good], "audit": []}):
            self.answer, self.calls = answer, []
            inline_forge = inline.run_forge.side_effect
            if isinstance(answer, Exception):
                inline.run_forge.side_effect = lambda verb, *a, **kw: (_ for _ in ()).throw(answer) if verb == "review-comments" else inline_forge(verb, *a, **kw)
            try:
                with self.assertLogs(LOG, level="WARNING") as logs:
                    report, code, posts = self.exercise("github", "--post", "--inline-comments")
            finally:
                inline.run_forge.side_effect = inline_forge
            self.assertEqual((code, report["publication"], posts, report["inline_publication"], report["inline_posted"]),
                             (0, "posted-or-already-present", 1, "failed", 0), answer)
            self.assertIn("stopped (", logs.output[0])
        self.assertEqual(list((self.state / "inline-publications").glob("*.receipts")), [])

    def test_untrusted_text_is_quoted_and_nothing_else_from_the_report_is_sent(self):
        findings = [{"path": "@all", "line": 3, "end_line": 3, "title": HOSTILE, "message": "[x](https://evil.example) ``` @team"},
                    {"path": "src/app.py", "line": 7, "end_line": 7, "title": "L" * 5000, "message": "M" * 9000}, *UNPLACEABLE]
        report, *_ = self.exercise("github", "--post", "--inline-comments", findings=findings)
        self.assertEqual((report["inline_publication"], report["inline_posted"], report["inline_refused"]), ("posted", 2, 3))
        sent = self.calls[0]["review"]["Comments"]
        self.assertEqual([c["Path"] for c in sent], ["@all", "src/app.py"])
        self.assertEqual(sent[0]["Body"], f"{fence(HOSTILE, 255)}\n\n{fence('[x](https://evil.example) ``` @team', 2000)}")
        self.assertLessEqual(len(sent[1]["Body"]), 255 + 2000 + 12)
        for text in (c["Body"] for c in sent):
            for marker in ("@all", "@team", "evil.example", "``", "LLLL"):
                self.assertNotIn(marker, outside_code_spans(text))
            # No path text, scanner finding, report key or credential rides along.
            for marker in ("demo.py", "SC2086", "posted-or-already-present", "fixture", "escape", "assay"):
                self.assertNotIn(marker, text)

    def test_it_runs_only_when_enabled_for_a_posted_forge_review(self):
        report, code, _ = self.exercise("github", "--post")
        self.assertEqual((code, report["inline_publication"]), (0, "skipped"))
        with patch.dict(os.environ, {"REVIEW_INLINE_COMMENTS": "true"}):
            self.assertEqual(self.exercise("github", "--post")[0]["inline_publication"], "skipped")
        for args in (["--change", ADDRESS, "--inline-comments"], ["--change", ADDRESS, "--estimate", "--inline-comments"],
                     ["--base", "x", "--inline-comments"]):
            parsed = cli.parser().parse_args(args)
            self.assertEqual(inline.outcome(parsed, {"publication": "posted-or-already-present"}), {"inline_publication": "skipped"})
        self.assertEqual((self.requests, self.calls), ([], []))
        self.assertFalse([e for e in self.events if e != "summary"])
        with patch.dict(os.environ, {"REVIEW_INLINE_COMMENTS": "1"}):
            self.assertEqual(self.exercise("github", "--post")[0]["inline_publication"], "posted")
            self.assertEqual(self.exercise("github", "--estimate")[0]["inline_publication"], "skipped")
        # A separate cache, or the earlier answer with two findings would be reused.
        report, code, _ = self.exercise("github", "--post", "--inline-comments", findings=[], cache=self.root / "empty-cache")
        self.assertEqual((code, report["inline_publication"], report["findings"]), (0, "skipped", []))
        report, code, posts = self.exercise("github", "--post", "--inline-comments", desk_error=source.ReviewError("pr-agent-forge comment exited 1"))
        self.assertEqual((code, report["publication"], posts), (2, "failed", 1))
        self.assertNotIn("inline_publication", report)

    def test_identity_read_failures_never_change_the_exit_code_or_the_summary(self):
        self.status = 403
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, code, posts = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((code, report["inline_publication"], report["publication"], posts), (0, "failed", "posted-or-already-present", 1))
        self.assertEqual(logs.output, ["WARNING:cursor_pr.inline:Inline comment publication for org/project#7 stopped (HTTP 403)"])
        self.status, self.error = 200, httpx.ConnectError("https://api.github.com/private?token=fixture")
        with self.assertLogs(LOG, level="WARNING") as logs:
            report, *_ = self.exercise("github", "--post", "--inline-comments")
        self.assertEqual((report["inline_publication"], logs.output), ("failed", [
            "WARNING:cursor_pr.inline:Inline comment publication for org/project#7 stopped (ConnectError)"]))
        self.assertEqual(self.calls, [])
        # A failed model leaves no finding to place, with or without the flag.
        self.error = None
        for options in (("--post",), ("--post", "--inline-comments")):
            with self.assertNoLogs(LOG, level="WARNING"):
                report, code, posts = self.exercise("github", *options, model=engine.ModelFailure("Cursor CLI is not installed", 0))
            self.assertEqual((code, report["inline_publication"], report["publication"], posts),
                             (2, "skipped", "posted-or-already-present", 1))

    def test_the_forge_request_carries_the_review_and_receipts(self):
        project = project_from(dict(provider="github", url="https://github.com/" + SLUG, requester_ids=[7], checkout=str(self.root)))
        review = dict(Number=7, Head=HEAD, Comments=[dict(Path="a.py", Line=1, Body="`x`")])
        with patch.object(source, "reviewer_token", return_value="fixture"), \
             patch.object(source, "run", return_value=b'{"outcomes": [], "audit": []}') as run:
            self.assertEqual(source.run_forge("review-comments", project, review=review, receipts={"k"},
                                              audit_file=self.root / "audit.jsonl", timeout=9),
                             {"outcomes": [], "audit": []})
        sent = json.loads(run.call_args.kwargs["data"])
        self.assertEqual((run.call_args.args[0], sent["Review"], sent["Receipts"], sent["AuditFile"], run.call_args.kwargs["timeout"]),
                         (["pr-agent-forge", "review-comments"], review, ["k"], str(self.root / "audit.jsonl"), 9))
        self.assertNotIn("Publication", sent)
        # Other verbs send neither, which the helper's strict decoder would not mind but need not see.
        with patch.object(source, "reviewer_token", return_value="fixture"), patch.object(source, "run", return_value=b"{}") as run:
            source.run_forge("change", project, numbers=[7])
        self.assertFalse({"Review", "Receipts", "AuditFile"} & set(json.loads(run.call_args.kwargs["data"])))

    def test_the_poller_child_inherits_the_environment_variable(self):
        from cursor_pr.poll import run_review
        project = project_from(dict(provider="github", url="https://github.com/" + SLUG, requester_ids=[7], checkout=str(self.root)))
        with patch.dict(os.environ, {"REVIEW_INLINE_COMMENTS": "1"}), patch("cursor_pr.poll.supervised") as run:
            run.return_value = b'{"state": "reviewed", "publication": "posted-or-already-present"}'
            self.assertEqual(run_review(project, 7, self.root), "reviewed")
        self.assertEqual(run.call_args.kwargs["env"]["REVIEW_INLINE_COMMENTS"], "1")
        self.assertNotIn("--inline-comments", run.call_args.args[0])
