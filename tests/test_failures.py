"""Operational failures are named in a few fixed categories, and only the category reaches a pull request."""
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import acknowledge, cli, engine, failures, monthly_budget, native_rerun, poll, security, source, sync, visual
from cursor_pr.acknowledge import Acknowledgement
from cursor_pr.config import Project
from cursor_pr.poll import Jobs
from cursor_pr.source import ReviewError

TOKEN = "ghp_" + "A" * 36
KEY = "sk-ant-api03-" + "b" * 30
HOST = "api.github.com"


def provider_failure(backend, stdout=b"", stderr=b"", returncode=1):
    """What engine.invoke raises for a provider CLI that ended this way."""
    env = {"REVIEW_PROVIDER": backend, "CURSOR_API_KEY": "k", "ANTHROPIC_API_KEY": "k", "CODEX_API_KEY": "k",
           "PATH": os.environ.get("PATH", "")}
    done = subprocess.CompletedProcess([backend], returncode, stdout=stdout, stderr=stderr)
    with patch.dict(os.environ, env, clear=True), patch.object(engine.shutil, "which", return_value="/bin/" + backend), \
         patch.object(engine.subprocess, "run", return_value=done):
        try:
            engine.invoke("prompt", None, {})
        except engine.ModelFailure as err:
            return err
    raise AssertionError("invoke did not fail")


class ProviderClassificationTests(unittest.TestCase):
    """Stubbed provider CLI outputs, per provider: each named category only on clear evidence."""

    CASES = {
        "claude": [
            (json.dumps({"type": "result", "subtype": "success", "is_error": True,
                         "result": "Credit balance is too low"}).encode(), b"", failures.PROVIDER_QUOTA),
            (json.dumps({"type": "result", "is_error": True,
                         "result": "Claude AI usage limit reached|1760000000"}).encode(), b"", failures.PROVIDER_QUOTA),
            (json.dumps({"type": "result", "is_error": True, "result": 'API Error: 401 {"type":"error","error":'
                         '{"type":"authentication_error","message":"invalid x-api-key"}}'}).encode(), b"",
             failures.PROVIDER_AUTH),
            (b"", b"Invalid API key \xc2\xb7 Please run /login\n", failures.PROVIDER_AUTH),
            (json.dumps({"type": "result", "is_error": True,
                         "result": "API Error: 429 rate_limit_error"}).encode(), b"", failures.PROVIDER_RATE_LIMITED),
            (json.dumps({"type": "result", "is_error": True,
                         "result": "API Error: Connection error."}).encode(), b"", failures.PROVIDER_UNREACHABLE),
            (json.dumps({"type": "result", "is_error": True,
                         "result": "API Error: 529 overloaded_error"}).encode(), b"", failures.PROVIDER_UNREACHABLE),
            (b"", b"Error: something unexpected happened\n", failures.INTERNAL),
        ],
        "codex": [
            (b'{"type":"thread.started"}\n{"type":"error","message":"You\'ve hit your usage limit. Upgrade to Pro."}\n'
             b'{"type":"turn.failed","error":{"message":"You\'ve hit your usage limit."}}\n', b"", failures.PROVIDER_QUOTA),
            (b'{"type":"turn.failed","error":{"message":"Quota exceeded. Check your plan and billing details."}}\n', b"",
             failures.PROVIDER_QUOTA),
            (b'{"type":"error","message":"exceeded retry limit, last status: 429 Too Many Requests"}\n', b"",
             failures.PROVIDER_RATE_LIMITED),
            (b'{"type":"error","message":"unexpected status 401 Unauthorized: Missing bearer authentication"}\n', b"",
             failures.PROVIDER_AUTH),
            (b'{"type":"error","message":"stream disconnected before completion: error sending request"}\n', b"",
             failures.PROVIDER_UNREACHABLE),
            # A partial answer that talks about billing is the model's text, not the provider's error.
            (b'{"type":"item.completed","item":{"type":"agent_message","text":"This billing code has a quota bug"}}\n',
             b"", failures.INTERNAL),
        ],
        "cursor": [
            (b"", b"Error: You've hit your usage limit for this billing cycle.\n", failures.PROVIDER_QUOTA),
            (b"", b"Authentication required. Please run 'cursor-agent login' first.\n", failures.PROVIDER_AUTH),
            (b"", b"Error: Too many requests, please slow down\n", failures.PROVIDER_RATE_LIMITED),
            (b"", b"ConnectError: getaddrinfo ENOTFOUND api2.cursor.sh\n", failures.PROVIDER_UNREACHABLE),
            (b"", b"Error: Unknown option --frobnicate\n", failures.INTERNAL),
            # Unstructured output may be the model's partial answer: it is never read as the error.
            (b"The billing module returns unauthorized when the rate limit is hit\n", b"", failures.INTERNAL),
            # A number after a colon in provider text is not a status.
            (b"", b"Error: request too large, max_tokens: 500 exceeded\n", failures.INTERNAL),
        ],
    }

    def test_each_provider_s_outputs(self):
        for backend, cases in self.CASES.items():
            for stdout, stderr, category in cases:
                with self.subTest(backend=backend, stdout=stdout[:60], stderr=stderr[:60]):
                    err = provider_failure(backend, stdout, stderr)
                    self.assertEqual(err.category, category)
                    self.assertEqual(failures.classify(err)[0], category)

    def test_the_raw_provider_text_is_kept_for_the_log_redacted(self):
        err = provider_failure("claude", b"", f"401 invalid api key {KEY} for {TOKEN}\n".encode())
        category, detail = failures.classify(err)
        self.assertEqual(category, failures.PROVIDER_AUTH)
        self.assertIn("Provider said: 401 invalid api key", detail)
        self.assertNotIn(KEY, detail)
        self.assertNotIn(TOKEN, detail)
        # The message the report has always carried is unchanged.
        self.assertEqual(str(err), "Claude exited 1: check the CLI credentials and account access. No retry was made.")

    def test_timeout_and_missing_key(self):
        env = {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "PATH": os.environ.get("PATH", "")}
        with patch.dict(os.environ, env, clear=True), patch.object(engine.shutil, "which", return_value="/bin/claude"), \
             patch.object(engine.subprocess, "run", side_effect=subprocess.TimeoutExpired(["claude"], 120)):
            with self.assertRaises(engine.ModelFailure) as caught:
                engine.invoke("prompt", None, {})
        self.assertEqual(caught.exception.category, failures.PROVIDER_TIMEOUT)
        with patch.dict(os.environ, {"REVIEW_PROVIDER": "claude", "PATH": os.environ.get("PATH", "")}, clear=True), \
             patch.object(engine.shutil, "which", return_value="/bin/claude"):
            with self.assertRaises(engine.ModelFailure) as caught:
                engine.invoke("prompt", None, {})
        self.assertEqual(caught.exception.category, failures.PROVIDER_AUTH)

    def test_an_invalid_answer_is_internal(self):
        env = {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "PATH": os.environ.get("PATH", "")}
        done = subprocess.CompletedProcess(["claude"], 0, stdout=b"not json", stderr=b"")
        with patch.dict(os.environ, env, clear=True), patch.object(engine.shutil, "which", return_value="/bin/claude"), \
             patch.object(engine.subprocess, "run", return_value=done):
            with self.assertRaises(engine.ModelFailure) as caught:
                engine.invoke("prompt", None, {})
        self.assertEqual(caught.exception.category, failures.INTERNAL)


class ForgeAndRepositoryClassificationTests(unittest.TestCase):
    def response(self, code, **headers):
        request = httpx.Request("GET", f"https://{HOST}/repos/acme/repo?access_token={TOKEN}")
        return httpx.Response(code, request=request, headers=headers)

    def test_forge_outcomes(self):
        request = httpx.Request("GET", f"https://{HOST}/x")
        cases = [
            (ReviewError("pr-agent-forge change exited 1: Get \"https://api.github.com/repos/a/b/pulls/3\": "
                         "dial tcp: lookup api.github.com: no such host"), failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge open exited 1: GET https://api.github.com/repos/a/b/pulls: 502 Bad Gateway []"),
             failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge change exited 1: GET https://api.github.com/repos/a/b/pulls/3: "
                         "401 Bad credentials []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge comment exited 1: POST https://api.github.com/repos/a/b/issues/3/comments: "
                         "403 Resource not accessible by integration []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge mint exited 1: POST https://api.github.com/app/installations/1/access_tokens: "
                         "401 A JSON web token could not be decoded []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge change exited 1: GET https://gitlab.example/api/v4/projects/1: "
                         "403 You have exceeded a secondary rate limit"), failures.INTERNAL),
            (ReviewError("pr-agent-forge comment exited 1: change is no longer open"), failures.INTERNAL),
            (subprocess.TimeoutExpired(["pr-agent-forge", "change"], 45), failures.FORGE_UNREACHABLE),
            (httpx.HTTPStatusError("x", request=request, response=self.response(401)), failures.FORGE_AUTH),
            (httpx.HTTPStatusError("x", request=request, response=self.response(403, **{"x-ratelimit-remaining": "0"})),
             failures.INTERNAL),
            # GitHub's secondary rate limit: 403 with quota left and a retry-after.
            (httpx.HTTPStatusError("x", request=request, response=self.response(
                403, **{"x-ratelimit-remaining": "4800", "retry-after": "60"})), failures.INTERNAL),
            (httpx.HTTPStatusError("x", request=request, response=self.response(503)), failures.FORGE_UNREACHABLE),
            (httpx.HTTPStatusError("x", request=request, response=self.response(404)), failures.INTERNAL),
            (httpx.ConnectError("[Errno -2] Name or service not known"), failures.FORGE_UNREACHABLE),
            (httpx.ReadTimeout("The forge did not answer in time"), failures.FORGE_UNREACHABLE),
        ]
        for err, category in cases:
            with self.subTest(err=str(err)[:80]):
                self.assertEqual(failures.classify(err)[0], category)

    def test_an_http_status_detail_never_quotes_the_url(self):
        request = httpx.Request("GET", f"https://{HOST}/x?access_token={TOKEN}")
        err = httpx.HTTPStatusError(f"Client error for url https://{HOST}/x?access_token={TOKEN}",
                                    request=request, response=self.response(401))
        self.assertEqual(failures.classify(err), (failures.FORGE_AUTH, "HTTP 401"))

    def test_repository_sync_outcomes(self):
        cases = [
            (subprocess.CalledProcessError(1, ["git-sync", "--one-time"]), failures.REPOSITORY_UNAVAILABLE),
            (subprocess.TimeoutExpired(["git-sync", "--one-time"], 630), failures.REPOSITORY_UNAVAILABLE),
            (ReviewError("git fetch exited 128: fatal: unable to access 'https://github.com/a/b/': "
                         "Could not resolve host: github.com"), failures.REPOSITORY_UNAVAILABLE),
            (ReviewError("Automatic review target could not be fetched"), failures.REPOSITORY_UNAVAILABLE),
            (ReviewError("git cat-file exited 128: fatal: Not a valid object name"), failures.INTERNAL),
            (ValueError("bad"), failures.INTERNAL),
            (monthly_budget.Exhausted("Monthly input-token allowance is exhausted"), failures.MONTHLY_ALLOWANCE),
        ]
        for err, category in cases:
            with self.subTest(err=str(err)[:80]):
                self.assertEqual(failures.classify(err)[0], category)

    def test_snake_case_secrets_are_redacted(self):
        text = failures.redact('refresh failed: access_token=abcdef123456 "client_secret": "s3cr3tvalue" max_tokens=500')
        self.assertNotIn("abcdef123456", text)
        self.assertNotIn("s3cr3tvalue", text)
        self.assertIn("max_tokens=500", text)

    def test_a_rate_limit_that_mentions_billing_is_a_rate_limit(self):
        self.assertEqual(failures.provider_category(
            "Rate limit reached for requests. Add a payment method at https://platform.example/account/billing"),
            failures.PROVIDER_RATE_LIMITED)

    def test_detail_is_redacted(self):
        err = ReviewError(f"pr-agent-forge change exited 1: token={TOKEN} Authorization: Bearer abcdefghijklmnop")
        _, detail = failures.classify(err)
        self.assertNotIn(TOKEN, detail)
        self.assertNotIn("abcdefghijklmnop", detail)


class CommentTests(unittest.TestCase):
    """What a pull request is told: the category in fixed words, never a host, URL, account, token or error text."""

    def test_every_sentence_is_fixed_and_plain(self):
        for category in failures.CATEGORIES:
            words = failures.sentence(category)
            if category == failures.INTERNAL:
                self.assertIsNone(words)
                continue
            for leak in ("http", "://", "@", "`", ".com", "token", "<", "["):
                self.assertNotIn(leak, words.lower(), category)

    def model_unavailable(self, category, detail):
        return {"state": "model-unavailable", "error": detail, "failure": failures.record(category, detail)}

    def test_model_unavailable_comments_name_the_category_and_not_the_detail(self):
        detail = f"Claude exited 1: ... Provider said: Credit balance is too low for {TOKEN} at https://{HOST}/v1"
        report = self.model_unavailable(failures.PROVIDER_QUOTA, detail)
        self.assertEqual(failures.cause(report),
                         " The model provider reports this account is out of credits or over its usage limit.")
        self.assertEqual(failures.cause(self.model_unavailable(failures.INTERNAL, detail)), "")
        self.assertEqual(failures.cause({"state": "model-unavailable"}), "")  # A report from before the field.
        # The allowance has its own line in each comment.
        self.assertEqual(failures.cause(self.model_unavailable(failures.MONTHLY_ALLOWANCE, detail)), "")

    def test_visual_and_security_comments_carry_it(self):
        detail = f"Codex exited 1 Provider said: usage limit {TOKEN} https://{HOST}"
        report = {"provider": "codex", "head": "a" * 40, "state": "model-unavailable", "checks": [], "findings": [],
                  "failure": failures.record(failures.PROVIDER_QUOTA, detail), "error": detail,
                  "model_invocations": 1, "model_usage": None, "estimated_input_tokens": 5, "max_input_tokens": 10,
                  "omitted": [], "coverage": {}}
        sentence = failures.sentence(failures.PROVIDER_QUOTA)
        texts = {"security": "\n".join(security.comment(dict(report, security={"policy": {}, "candidates": [],
                                                                                "assessments": []}))),
                 "visual": "\n".join(visual.comment(dict(report, map=dict(visual.survey([]), shown=[]))))}
        for name, text in texts.items():
            with self.subTest(name):
                self.assertIn("could not complete the" + (" security" if name == "security" else "")
                              + " review. " + sentence, text)
                for leak in (TOKEN, HOST, "Provider said", "usage limit ghp"):
                    self.assertNotIn(leak, text)

    def test_a_review_comment_end_to_end(self):
        added = source.File("app.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")
        no_drift = {"state": "could-not-check", "behind": None, "both": [], "references": []}
        with tempfile.TemporaryDirectory() as tmp:
            args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", tmp, "--cache-dir", str(Path(tmp, "cache")),
                                            "--max-input-tokens", "6000"])
            posts = []
            refusal = engine.ModelFailure("Claude exited 1: check the CLI credentials and account access. No retry was made.",
                                          category=failures.PROVIDER_AUTH,
                                          detail=f"Provider said: OAuth token has expired {TOKEN} at https://{HOST}")
            stderr = io.StringIO()
            with patch.object(cli, "forge_change", return_value=source.Change("a" * 40, [added], "org/repo#1")), \
                 patch.object(cli.drift, "forge", return_value=no_drift), patch.object(cli, "scan_files", return_value=[]), \
                 patch.object(engine, "invoke", side_effect=refusal), patch("sys.stderr", stderr), \
                 patch.object(cli, "post_comment", side_effect=lambda *args, **kwargs: posts.append(args[3])):
                report, code = cli.run_request(args)
                cli.publish("org/repo#1", report["head"], report)
        self.assertEqual((code, report["state"], report["failure"]["category"]), (2, "model-unavailable", "provider-auth"))
        self.assertNotIn(TOKEN, report["failure"]["detail"])
        self.assertIn("OAuth token has expired", report["failure"]["detail"])
        text, = posts
        self.assertIn("could not complete the review. " + failures.sentence(failures.PROVIDER_AUTH), text)
        for leak in (TOKEN, HOST, "OAuth", "Provider said", "exited 1"):
            self.assertNotIn(leak, text)
        self.assertIn("review failed: provider-auth (", stderr.getvalue())
        self.assertIn("project=org/repo change=#1: Provider said: OAuth token has expired <redacted>", stderr.getvalue())


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.gh = Project("github", "https://github.com/acme/repo", "acme/repo", self.state / "checkout",
                          frozenset({7}), visibility="public")
        self.env = patch.dict(os.environ, {"REVIEW_FORGE_DIR": str(self.state)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def notice(self, category, comment=81):
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, comment, acknowledge=True)
        jobs.next((self.gh.key, 3, comment))
        if category is not None:
            with sqlite3.connect(jobs.path) as db:
                db.execute("UPDATE requests SET status='failed' WHERE comment=?", (comment,))
                db.execute("INSERT INTO request_failures VALUES (?,?,?,?)", (self.gh.key, 3, comment, category))
        head = "a" * 40
        with patch.object(acknowledge, "run_forge", return_value=dict(headSha=head)), \
             patch.object(acknowledge, "post_comment") as post, patch.object(acknowledge, "remove"):
            Acknowledgement(jobs, self.state).finished(self.gh, 3, comment, "failed")
        return post, jobs

    def test_the_notice_names_the_category_with_the_same_dedupe_key(self):
        post, _ = self.notice(failures.PROVIDER_QUOTA)
        request = self.gh.change_url(3) + "#issuecomment-81"
        body = post.call_args.args[3]
        self.assertEqual(body, f"The request {request} was not completed. The model provider reports this account "
                               "is out of credits or over its usage limit. Post `/review-regular` to retry it.\n")
        # The keys a notice is recorded under once per head are those of every earlier notice.
        self.assertEqual(post.call_args.kwargs["dedupe_body"], "failure notice " + request)
        self.assertEqual(post.call_args.kwargs["legacy_dedupe_body"],
                         acknowledge.LEGACY_NOTICE.format(command="/review", request=request))

    def test_an_unnamed_failure_keeps_the_existing_notice(self):
        post, _ = self.notice(None)
        request = self.gh.change_url(3) + "#issuecomment-81"
        self.assertEqual(post.call_args.args[3], acknowledge.NOTICE.format(command="/review-regular", request=request))

    def test_a_new_start_forgets_the_earlier_failure(self):
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, 81)
        with sqlite3.connect(jobs.path) as db:
            db.execute("INSERT INTO request_failures VALUES (?,?,?,?)", (self.gh.key, 3, 81, failures.FORGE_AUTH))
        self.assertEqual(jobs.failure((self.gh.key, 3, 81)), failures.FORGE_AUTH)
        jobs.next((self.gh.key, 3, 81))
        self.assertIsNone(jobs.failure((self.gh.key, 3, 81)))

    def test_an_unreadable_category_gives_the_generic_notice(self):
        jobs = Jobs(self.state)
        with patch.object(poll.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")), \
             self.assertLogs("cursor_pr.poll", "WARNING"):
            self.assertIsNone(jobs.failure((self.gh.key, 3, 81)))

    def test_the_notice_is_posted_once_per_head_whatever_its_category(self):
        # The helper's receipt is keyed by the dedupe body, which no category changes.
        jobs = Jobs(self.state)
        keys = []
        for category in (None, failures.FORGE_UNREACHABLE, failures.PROVIDER_AUTH):
            with patch.object(acknowledge, "run_forge", return_value=dict(headSha="a" * 40)), \
                 patch.object(acknowledge, "post_comment") as post:
                acknowledge.notify(self.gh, 3, 81, self.state, category=category)
            keys.append(post.call_args.kwargs["dedupe_body"])
        self.assertEqual(len(set(keys)), 1)

    def test_native_rerun_notice(self):
        text = native_rerun.notice_text("a" * 40, "review", failures.FORGE_AUTH)
        self.assertIn(failures.sentence(failures.FORGE_AUTH), text)
        self.assertEqual(native_rerun.notice_text("a" * 40, "review"), native_rerun.notice_text("a" * 40, "review", None))
        self.assertNotIn(failures.sentence(failures.FORGE_AUTH), native_rerun.notice_text("a" * 40, "moved", failures.FORGE_AUTH))


class LogLineTests(unittest.TestCase):
    def test_the_line(self):
        line = failures.line(failures.PROVIDER_QUOTA, provider="codex", forge="github", change="org/repo#42",
                             detail=f"usage limit {TOKEN}")
        self.assertEqual(line, "review failed: provider-quota (codex) project=org/repo change=#42: usage limit <redacted>")
        self.assertEqual(failures.line(failures.FORGE_UNREACHABLE, provider="codex", forge="gitlab", change="g/r#7",
                                       detail="x"), "review failed: forge-unreachable (gitlab) project=g/r change=#7: x")
        self.assertEqual(failures.line(failures.INTERNAL, detail=""), "review failed: internal project=local: no detail")

    def test_the_first_named_failure_stands(self):
        timeout = (failures.PROVIDER_TIMEOUT, "x")
        allowance = (failures.MONTHLY_ALLOWANCE, "y")
        self.assertEqual(failures.first(failures.first(None, timeout), allowance), timeout)
        self.assertEqual(failures.first((failures.INTERNAL, "z"), allowance), allowance)
        auth = (failures.PROVIDER_AUTH, "a")
        self.assertEqual(failures.first(allowance, auth), auth)  # A skipped pass does not hide the provider's refusal.
        self.assertEqual(failures.first(allowance, (failures.INTERNAL, "z")), allowance)

    def test_a_key_cut_by_the_bound_is_still_redacted(self):
        stderr = ("x" * 3990 + " sk-" + "b" * 30).encode()
        self.assertNotIn("bbbbbbbb", failures.provider_evidence("cursor", b"", stderr))

    def test_a_log_line_that_cannot_be_written_changes_nothing(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            stderr.close()
            failures.report(failures.INTERNAL, change="a/b#1", detail="d")  # Does not raise.

    def test_throttle(self):
        now = [0.0]
        said = failures.Throttle(seconds=900, clock=lambda: now[0])
        self.assertTrue(said("p", failures.FORGE_UNREACHABLE))
        now[0] = 100
        self.assertFalse(said("p", failures.FORGE_UNREACHABLE))
        self.assertTrue(said("p", failures.FORGE_AUTH))  # A new cause is said at once.
        self.assertTrue(said("q", failures.FORGE_AUTH))
        now[0] = 1001
        self.assertTrue(said("p", failures.FORGE_AUTH))  # It lasted: said again.
        said.recovered("q")
        self.assertTrue(said("q", failures.FORGE_AUTH))


class CommandLineTests(unittest.TestCase):
    """The review child: one line on stderr, the failure in its JSON, the category on its queue row."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.jobs = Jobs(self.state)
        self.project = {"provider": "github", "url": "https://github.com/acme/repo", "managed": False,
                        "checkout": str(self.state), "requester_ids": [7], "visibility": "public"}
        self.key = Project("github", "https://github.com/acme/repo", "acme/repo", self.state, frozenset({7})).key
        self.jobs.enqueue(self.key, 3, 81)
        self.jobs.next((self.key, 3, 81))

    def tearDown(self):
        self.tmp.cleanup()

    def run_child(self, error):
        env = dict(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_STATE_DIR=str(self.state), REVIEW_PROVIDER="codex",
                   REVIEW_FORGE_PROJECT=json.dumps(self.project), PATH=os.environ.get("PATH", ""))
        argv = ["cursor-review", "--repo", str(self.state), "--change", "acme/repo#3", "--post",
                "--max-input-tokens", "6000", "--queue", str(self.jobs.path), "--request", self.key, "3", "81"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), patch("sys.stdout", stdout), \
             patch("sys.stderr", stderr), patch.object(cli, "run_request", side_effect=error):
            self.assertEqual(cli.main(), 2)
        return stdout.getvalue(), stderr.getvalue()

    def test_a_forge_failure(self):
        stdout, stderr = self.run_child(ReviewError(
            f"pr-agent-forge change exited 1: GET https://{HOST}/repos/acme/repo/pulls/3: 401 Bad credentials {TOKEN}"))
        line, = [row for row in stderr.splitlines() if "review failed:" in row]
        self.assertTrue(line.startswith("cursor-review: review failed: forge-auth (github) project=acme/repo change=#3: "
                                        "pr-agent-forge change exited 1"), line)
        self.assertNotIn(TOKEN, stderr.split("review failed:", 1)[1])
        self.assertEqual(stdout, "")  # A review that stopped with an error prints no report, as before.
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.FORGE_AUTH)

    def test_an_unnamed_failure_records_internal(self):
        stdout, stderr = self.run_child(ValueError("odd"))
        self.assertIn("review failed: internal", stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.INTERNAL)


class ModelUnavailableReportTests(unittest.TestCase):
    def test_the_report_names_the_last_failed_pass(self):
        class Args:
            change = "acme/repo#3"
            forge_project = None
        args = Args()

        def execute(args):
            args.failure = failures.classify(engine.ModelFailure(
                "Codex exited 1", category=failures.PROVIDER_QUOTA, detail=f"usage limit {TOKEN}"))
            return {"state": "model-unavailable", "error": "Codex exited 1", "provider": "codex"}, 2

        stderr = io.StringIO()
        with patch.object(cli, "execute", side_effect=execute), \
             patch.object(cli, "finish_request", side_effect=lambda args, report, code, **_: (report, code)), \
             patch("sys.stderr", stderr), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW_STATE_DIR", None)
            args.explain_dropped = False
            args.post = False
            report, _ = cli.review_and_publish(args)
        self.assertEqual(report["failure"], {"category": failures.PROVIDER_QUOTA, "detail": "usage limit <redacted>"})
        self.assertIn("review failed: provider-quota (codex) project=acme/repo change=#3: usage limit <redacted>",
                      stderr.getvalue())


class PollerLogTests(unittest.TestCase):
    def test_listing_and_sync_failures_are_said_once_with_their_category(self):
        project = Project("github", "https://github.com/acme/repo", "acme/repo", Path("/nonexistent"), frozenset({7}))
        err = ReviewError("pr-agent-forge open exited 1: dial tcp: lookup api.github.com: no such host")
        poll.LISTING.said.clear()
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            since = {project.key: None}
            with patch.object(poll, "poll_project", side_effect=err), self.assertLogs("cursor_pr.poll", "WARNING") as said:
                poll.cycle({project.key: project}, Path(tmp), jobs, since)
                poll.cycle({project.key: project}, Path(tmp), jobs, since)
                logging.getLogger("cursor_pr.poll").warning("end")
        lines = [row for row in said.output if "forge listing failed" in row]
        self.assertEqual(len(lines), 1)
        self.assertIn("forge listing failed: forge-unreachable (github) project=acme/repo: pr-agent-forge open", lines[0])

    def test_sync_failure_line(self):
        project = Project("github", "https://github.com/acme/repo", "acme/repo", Path("/nonexistent/x/y"),
                          frozenset({7}), managed=True)
        sync.SYNC.said.clear()
        calls = [0]

        class Watch:
            def __init__(self, state):
                pass

            def changed(self):
                calls[0] += 1
                return calls[0] > 2

            def wait(self, seconds):
                pass

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp}), \
             patch.object(sync, "ConfigurationWatch", Watch), patch.object(sync, "apply_saved_setup"), \
             patch.object(sync, "load_config", return_value={project.key: project}), \
             patch.object(sync, "forge_credentials"), \
             patch.object(sync, "sync_project", side_effect=subprocess.CalledProcessError(1, ["git-sync"])), \
             patch.object(sync, "Path", side_effect=lambda *a: Path(tmp, "ready")), \
             self.assertLogs("cursor_pr.sync", "WARNING") as said:
            sync.main()
        self.assertEqual(said.output, [f"WARNING:cursor_pr.sync:Repository sync failed for {project.key}: "
                                       "repository-unavailable (CalledProcessError: Command '['git-sync']' returned non-zero "
                                       "exit status 1.); retrying"])


if __name__ == "__main__":
    unittest.main()
