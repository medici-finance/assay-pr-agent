"""Operational failures are named in a few fixed categories, and only the category reaches a pull request."""
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import acknowledge, automatic, cli, engine, failures, monthly_budget, native_rerun, poll, publication, queue, security, source, sync, visual
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402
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
            # A retry notice before a turn that failed for another reason does not name the failure.
            (b'{"type":"error","message":"stream disconnected before completion; Reconnecting... 1/5"}\n'
             b'{"type":"turn.failed","error":{"message":"Your input exceeds the context window of this model."}}\n',
             b"", failures.INTERNAL),
            # A partial answer that talks about billing is the model's text, not the provider's error.
            (b'{"type":"item.completed","item":{"type":"agent_message","text":"This billing code has a quota bug"}}\n',
             b"", failures.INTERNAL),
        ],
        "cursor": [
            (b"", b"Error: You've hit your usage limit for this billing cycle.\n", failures.PROVIDER_QUOTA),
            (b"", b"Authentication required. Please run 'cursor-agent login' first.\n", failures.PROVIDER_AUTH),
            (b"", b"Error: Too many requests, please slow down\n", failures.PROVIDER_RATE_LIMITED),
            (b"", b"ConnectError: getaddrinfo ENOTFOUND api2.cursor.sh\n", failures.PROVIDER_UNREACHABLE),
            (b"", b"Error: request failed with status 507\n", failures.PROVIDER_UNREACHABLE),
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

    def test_the_detail_is_allowlisted(self):
        err = provider_failure("claude", json.dumps({"type": "result", "is_error": True, "result": (
            f'API Error: 401 {{"type":"error","error":{{"type":"authentication_error","message":"invalid x-api-key {KEY}"}}}}')
        }).encode(), f"401 invalid api key {KEY} for {TOKEN}\n".encode())
        category, detail = failures.classify(err)
        self.assertEqual(category, failures.PROVIDER_AUTH)
        self.assertEqual(detail, "Claude exited 1: check the CLI credentials and account access. No retry was made.; "
                                 "provider code authentication_error")  # The documented code decided the category.
        # The message the report has always carried is unchanged.
        self.assertEqual(str(err), "Claude exited 1: check the CLI credentials and account access. No retry was made.")

    def test_only_documented_machine_codes_are_named(self):
        token_shaped = ("ghp_" + "A" * 36, "sk-ant-api03-" + "b" * 30, "AKIAIOSFODNN7EXAMPLE", "a1b2c3d4e5f6.g7h8")
        for value in token_shaped:
            for event in ({"type": "error", "error": {"code": value, "message": "usage limit"}},
                          {"type": "error", "error": {"type": value, "message": "usage limit"}}):
                with self.subTest(value=value, field=next(iter(event["error"]))):
                    stdout = json.dumps(event).encode()
                    self.assertEqual(failures.provider_code("cursor", stdout), failures.UNRECOGNIZED)
                    err = provider_failure("cursor", stdout, b"Error: usage limit reached\n")
                    detail = failures.classify(err)[1]
                    self.assertNotIn(value, detail)
                    self.assertIn("unrecognized provider code", detail)
        # A claude subtype outside the list is not named either.
        stdout = json.dumps({"type": "result", "is_error": True, "subtype": "ghp_" + "C" * 36}).encode()
        self.assertEqual(failures.provider_code("claude", stdout), failures.UNRECOGNIZED)
        # Documented ones are named.
        self.assertEqual(failures.provider_code("codex", json.dumps(
            {"type": "turn.failed", "error": {"code": "insufficient_quota"}}).encode()), "insufficient_quota")
        self.assertEqual(failures.provider_code("claude", b"", b'API Error: 529 {"type":"overloaded_error"}'),
                         "overloaded_error")
        self.assertIsNone(failures.provider_code("cursor", b"", b"plain failure"))
        # Codex: the fatal turn's code, not a retried one before it.
        stdout = (b'{"type":"error","error":{"code":"server_error"}}\n'
                  b'{"type":"turn.failed","error":{"code":"invalid_api_key","message":"Incorrect API key"}}\n')
        self.assertEqual(failures.provider_code("codex", stdout), "invalid_api_key")

    def test_a_refused_permission_is_not_a_sign_in_problem(self):
        self.assertEqual(failures.provider_category(
            'API Error: 403 {"type":"error","error":{"type":"permission_error","message":"not allowed for this model"}}'),
            failures.INTERNAL)

    HOSTILE = ("Proxy-Authorization: Basic dXNlcjpodW50ZXIy", "Authorization: Bearer abc.def.ghi",
               "https://alice:hunter2@proxy.example:8080/v1", "key=AKIAIOSFODNN7EXAMPLE", "token: s3cr3t-value",
               "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlc2ln", "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG",
               KEY, TOKEN)

    def assertClean(self, *texts):
        for text in texts:
            for secret in ("dXNlcjpodW50ZXIy", "abc.def.ghi", "alice", "hunter2", "proxy.example", "AKIAIOSFODNN7EXAMPLE",
                           "s3cr3t-value", "eyJhbGci", "wJalrXUtnFEMI", KEY, TOKEN, "http"):
                self.assertNotIn(secret, text)

    def test_hostile_provider_output_reaches_neither_the_report_nor_the_log(self):
        noise = "\n".join(self.HOSTILE)
        for backend, stdout, stderr in (
                ("claude", json.dumps({"type": "result", "is_error": True,
                                       "result": f"Credit balance is too low\n{noise}"}).encode(), noise.encode()),
                ("codex", json.dumps({"type": "error", "message": f"You've hit your usage limit. {noise}"}).encode(),
                 noise.encode()),
                ("cursor", noise.encode(), f"Error: usage limit reached\n{noise}\n{'x' * 3990} sk-{'b' * 30}".encode())):
            with self.subTest(backend=backend):
                err = provider_failure(backend, stdout, stderr)
                category, detail = failures.classify(err)
                self.assertEqual(category, failures.PROVIDER_QUOTA)
                stderr_text = io.StringIO()
                with patch("sys.stderr", stderr_text):
                    failures.report(category, provider=backend, change="acme/repo#3", detail=detail)
                self.assertClean(detail, json.dumps(failures.record(category, detail)), stderr_text.getvalue())
                self.assertIn("matched usage-limit message", detail)

    def test_hostile_forge_and_library_errors_keep_no_text(self):
        noise = " ".join(self.HOSTILE)
        for err in (ReviewError(f"pr-agent-forge change exited 1: GET https://alice:hunter2@{HOST}/x: 401 Bad credentials {noise}"),
                    ReviewError(f"git fetch exited 128: fatal: unable to access 'https://alice:hunter2@{HOST}/': {noise}"),
                    httpx.ConnectError(f"could not connect to https://alice:hunter2@proxy.example {noise}"),
                    ValueError(noise), ReviewError(noise), OSError(noise)):
            with self.subTest(kind=type(err).__name__):
                category, detail = failures.classify(err)
                self.assertClean(detail)

    def test_a_documented_code_names_the_category_without_a_message(self):
        cases = [
            ("codex", b'{"type":"turn.failed","error":{"code":"insufficient_quota"}}\n', b"", failures.PROVIDER_QUOTA),
            ("codex", b'{"type":"turn.failed","error":{"code":"rate_limit_exceeded"}}\n', b"",
             failures.PROVIDER_RATE_LIMITED),
            ("codex", b'{"type":"turn.failed","error":{"code":"invalid_api_key"}}\n', b"", failures.PROVIDER_AUTH),
            ("codex", b'{"type":"turn.failed","error":{"code":"server_error"}}\n', b"", failures.PROVIDER_UNREACHABLE),
            ("claude", json.dumps({"type": "result", "is_error": True,
                                   "result": 'API Error: {"type":"error","error":{"type":"billing_error"}}'}).encode(),
             b"", failures.PROVIDER_QUOTA),
            ("claude", b"", b'{"type":"error","error":{"type":"overloaded_error"}}', failures.PROVIDER_UNREACHABLE),
            # A code that names no category leaves it to the text.
            ("codex", b'{"type":"turn.failed","error":{"code":"context_length_exceeded"}}\n', b"", failures.INTERNAL),
        ]
        for backend, stdout, stderr, category in cases:
            with self.subTest(backend=backend, stdout=stdout[:70], stderr=stderr[:70]):
                err = provider_failure(backend, stdout, stderr)
                self.assertEqual(err.category, category)
                self.assertIn("provider code ", failures.classify(err)[1])
        # The code that says what was wrong goes before the type beside it.
        stdout = b'{"type":"error","error":{"type":"invalid_request_error","code":"invalid_api_key"}}\n'
        self.assertEqual(provider_failure("codex", stdout).category, failures.PROVIDER_AUTH)
        stdout = b'{"type":"error","error":{"code":"invalid_request_error"},"message":"x"}\n' \
                 b'{"type":"turn.failed","error":{"type":"x","code":"insufficient_quota"}}\n'
        self.assertEqual(failures.provider_code("codex", stdout), "insufficient_quota")
        # The failing event's own code stands over a retry's code in the error text.
        stdout = json.dumps({"type": "result", "is_error": True, "error": {"type": "invalid_request_error"},
                             "result": 'earlier attempt: {"type":"server_error"}; then the request was refused'}).encode()
        err = provider_failure("claude", stdout)
        self.assertEqual((failures.provider_code("claude", stdout), err.category),
                         ("invalid_request_error", failures.INTERNAL))
        # Of several error events, the last one's code stands: an earlier one was a retry.
        stdout = (b'{"type":"error","error":{"code":"rate_limit_exceeded"}}\n'
                  b'{"type":"error","error":{"code":"context_length_exceeded"}}\n')
        self.assertEqual((failures.provider_code("cursor", stdout), provider_failure("cursor", stdout).category),
                         ("context_length_exceeded", failures.INTERNAL))
        # A code in an event that is not an error (a transcript item, a tool result) is no evidence.
        stdout = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                             "error": {"type": "billing_error"}}).encode()
        self.assertIsNone(failures.provider_code("claude", stdout))
        # A code merely named in the error's prose is no evidence, and is not named either.
        err = provider_failure("cursor", b"", b"Error: unknown option; see the docs on server_error handling\n")
        self.assertEqual(err.category, failures.INTERNAL)
        self.assertNotIn("provider code", failures.classify(err)[1])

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
            # Every 5xx, not only the common four.
            (ReviewError("pr-agent-forge open exited 1: GET https://api.github.com/repos/a/b/pulls: 501 Not Implemented"),
             failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge change exited 1: GET https://gitlab.example/api/v4/x: 505 HTTP Version Not "
                         "Supported"), failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge change exited 1: GET https://gitlab.example/api/v4/x: 599 Network Connect "
                         "Timeout"), failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge change exited 1: GET https://api.github.com/repos/a/b/pulls/3: "
                         "401 Bad credentials []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge comment exited 1: POST https://api.github.com/repos/a/b/issues/3/comments: "
                         "403 Resource not accessible by integration []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge mint exited 1: POST https://api.github.com/app/installations/1/access_tokens: "
                         "401 A JSON web token could not be decoded []"), failures.FORGE_AUTH),
            (ReviewError("pr-agent-forge change exited 1: GET https://gitlab.example/api/v4/projects/1: "
                         "403 You have exceeded a secondary rate limit"), failures.FORGE_RATE_LIMITED),
            (ReviewError("pr-agent-forge open exited 1: GET https://api.github.com/repos/a/b/pulls: "
                         "429 Too Many Requests"), failures.FORGE_RATE_LIMITED),
            (ReviewError("pr-agent-forge comment exited 1: change is no longer open"), failures.INTERNAL),
            # A project path is not evidence: these are an outage and a plain not-found.
            (ReviewError("pr-agent-forge change exited 1: GET https://api.github.com/repos/acme/rate_limit/pulls/3: "
                         "502 Bad Gateway []"), failures.FORGE_UNREACHABLE),
            (ReviewError("pr-agent-forge change exited 1: GET https://api.github.com/repos/acme/forbidden-fruit/pulls/3: "
                         "404 Not Found []"), failures.INTERNAL),
            (subprocess.TimeoutExpired(["pr-agent-forge", "change"], 45), failures.FORGE_UNREACHABLE),
            (httpx.HTTPStatusError("x", request=request, response=self.response(401)), failures.FORGE_AUTH),
            (httpx.HTTPStatusError("x", request=request, response=self.response(403, **{"x-ratelimit-remaining": "0"})),
             failures.FORGE_RATE_LIMITED),
            # GitHub's secondary rate limit: 403 with quota left and a retry-after, or only its documented body.
            (httpx.HTTPStatusError("x", request=request, response=self.response(
                403, **{"x-ratelimit-remaining": "4800", "retry-after": "60"})), failures.FORGE_RATE_LIMITED),
            (httpx.HTTPStatusError("x", request=request, response=httpx.Response(
                403, request=request, json={"message": "You have exceeded a secondary rate limit."})),
             failures.FORGE_RATE_LIMITED),
            (httpx.HTTPStatusError("x", request=request, response=self.response(429)), failures.FORGE_RATE_LIMITED),
            # A refused credential whose unauthenticated quota is also spent is still a refusal.
            (httpx.HTTPStatusError("x", request=request, response=self.response(401, **{"x-ratelimit-remaining": "0"})),
             failures.FORGE_AUTH),
            # A local fault, not an unreachable host.
            (httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."), failures.INTERNAL),
            (httpx.LocalProtocolError("Illegal header value"), failures.INTERNAL),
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
            (subprocess.TimeoutExpired(["git", "--literal-pathspecs", "-C", "/r", "fetch", "origin"], 45),
             failures.REPOSITORY_UNAVAILABLE),
            (subprocess.CalledProcessError(128, ["git", "-C", "/r", "clone", "x"]), failures.REPOSITORY_UNAVAILABLE),
            (subprocess.CalledProcessError(128, ["git", "-C", "/r", "cat-file", "-e", "x"]), failures.INTERNAL),
            (ReviewError("git cat-file exited 128: fatal: Not a valid object name"), failures.INTERNAL),
            (ReviewError("git remote exited 3: error: could not lock config file"), failures.INTERNAL),
            (ValueError("bad"), failures.INTERNAL),
            (monthly_budget.Exhausted("Monthly input-token allowance is exhausted"), failures.MONTHLY_ALLOWANCE),
            # Only a reached limit is "used up": a refusal for any other reason is the operator's to fix.
            (monthly_budget.Denied(monthly_budget.INVALID), failures.INTERNAL),
            (monthly_budget.Denied(monthly_budget.UNCHECKED), failures.INTERNAL),
            (monthly_budget.Denied(monthly_budget.UNRESERVABLE), failures.INTERNAL),
        ]
        for err, category in cases:
            with self.subTest(err=str(err)[:80]):
                self.assertEqual(failures.classify(err)[0], category)

    def test_a_rate_limit_that_mentions_billing_is_a_rate_limit(self):
        self.assertEqual(failures.provider_category(
            "Rate limit reached for requests. Add a payment method at https://platform.example/account/billing"),
            failures.PROVIDER_RATE_LIMITED)

    def test_details_are_built_from_allowed_parts(self):
        cases = [
            (ReviewError(f"pr-agent-forge change exited 1: token={TOKEN} GET https://{HOST}/x: 401 Bad credentials"),
             "pr-agent-forge change exited 1; matched authentication message"),
            (ReviewError("pr-agent-forge open exited 1: GET https://api.github.com/x: 502 Bad Gateway"),
             "pr-agent-forge open exited 1; matched network or service error message"),
            (ReviewError("git fetch exited 128: fatal: Could not resolve host: github.com"), "git fetch exited 128"),
            (subprocess.CalledProcessError(1, ["/usr/bin/git-sync", "--password-file", "/x"]), "git-sync exited 1"),
            (subprocess.TimeoutExpired(["pr-agent-forge", "change"], 45), "pr-agent-forge exceeded its 45-second limit"),
            (monthly_budget.Exhausted("Monthly allowance exhausted for acme"), "the monthly allowance refused the call"),
            (monthly_budget.Denied(monthly_budget.INVALID), monthly_budget.INVALID),
            (monthly_budget.Denied(monthly_budget.UNCHECKED), monthly_budget.UNCHECKED),
            (monthly_budget.Denied(monthly_budget.UNRESERVABLE), monthly_budget.UNRESERVABLE),
            (monthly_budget.Denied(f"/state/{TOKEN}"), "the monthly allowance could not be used"),
            (ValueError("anything at all"), "ValueError"),
            (OSError(28, "No space left on device", "/state/secret-path"), "OSError (ENOSPC)"),
            (engine.ModelFailure(f"raw {TOKEN}"), "ModelFailure"),  # No detail given: only its class.
        ]
        for err, detail in cases:
            with self.subTest(detail=detail):
                self.assertEqual(failures.classify(err)[1], detail)
        cause = ConnectionRefusedError("refused")
        err = httpx.ConnectError("x")
        err.__cause__ = cause
        self.assertEqual(failures.classify(err)[1], "ConnectError (ConnectionRefusedError)")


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
            # The provider CLI itself fails, with credentials of shapes no pattern knows in its output.
            refusal = subprocess.CompletedProcess(["claude"], 1, stdout=b"", stderr=(
                f"OAuth token has expired for {TOKEN} via https://alice:hunter2@{HOST}\n"
                "Proxy-Authorization: Basic dXNlcjpodW50ZXIy\n").encode())
            stderr = io.StringIO()
            env = {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "PATH": os.environ.get("PATH", "")}
            with patch.object(cli, "forge_change", return_value=source.Change("a" * 40, [added], "org/repo#1")), \
                 patch.object(cli.drift, "forge", return_value=no_drift), patch.object(cli, "scan_files", return_value=[]), \
                 patch.dict(os.environ, env, clear=True), patch.object(engine.shutil, "which", return_value="/bin/claude"), \
                 patch.object(engine.subprocess, "run", return_value=refusal), patch("sys.stderr", stderr), \
                 seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: posts.append(args[3])):
                report, code = cli.run_request(args)
                cli.publish("org/repo#1", report["head"], report)
        self.assertEqual((code, report["state"], report["failure"]["category"]), (2, "model-unavailable", "provider-auth"))
        self.assertEqual(report["failure"]["detail"], "Claude exited 1: check the CLI credentials and account access. "
                                                      "No retry was made.; matched authentication message")
        text, = posts
        self.assertIn("could not complete the review. " + failures.sentence(failures.PROVIDER_AUTH), text)
        for where in (text, json.dumps(report), stderr.getvalue()):
            for leak in (TOKEN, HOST, "alice", "hunter2", "dXNlcjpodW50ZXIy", "OAuth"):
                self.assertNotIn(leak, where)
        self.assertNotIn("exited 1", text)
        self.assertIn("review failed: provider-auth (claude) project=org/repo change=#1: Claude exited 1", stderr.getvalue())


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
                db.execute("INSERT INTO request_failures VALUES (?,?,?,?,1)", (self.gh.key, 3, comment, category))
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
        jobs.next((self.gh.key, 3, 81))
        with sqlite3.connect(jobs.path) as db:
            db.execute("INSERT INTO request_failures VALUES (?,?,?,?,1)", (self.gh.key, 3, 81, failures.FORGE_AUTH))
            db.execute("UPDATE requests SET status='queued' WHERE comment=81")
        self.assertEqual(jobs.failure((self.gh.key, 3, 81)), failures.FORGE_AUTH)
        jobs.next((self.gh.key, 3, 81))  # The second attempt.
        self.assertIsNone(jobs.failure((self.gh.key, 3, 81)))

    def test_a_refused_cleanup_cannot_block_a_claim(self):
        # The claim no longer touches the failures table at all: a table that refuses every write there
        # (here, through a trigger) leaves the start as it was.
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, 81)
        with sqlite3.connect(jobs.path) as db:
            db.execute("""CREATE TRIGGER refuse BEFORE DELETE ON request_failures
                BEGIN SELECT RAISE(ABORT, 'refused'); END""")
            db.execute("INSERT INTO request_failures VALUES (?,?,?,?,0)", (self.gh.key, 3, 81, failures.FORGE_AUTH))
        self.assertEqual(jobs.next((self.gh.key, 3, 81)), (self.gh.key, 3, 81))
        with sqlite3.connect(jobs.path) as db:
            self.assertEqual(db.execute("SELECT status FROM requests WHERE comment=81").fetchone(), ("started",))
        self.assertIsNone(jobs.failure((self.gh.key, 3, 81)))  # Written under attempt 0: not this one's.

    def test_a_category_is_kept_under_the_attempt_that_settled(self):
        # A start between the settle and the category write must not take this attempt's category.
        jobs = Jobs(self.state)
        jobs.enqueue(self.gh.key, 3, 81)
        jobs.next((self.gh.key, 3, 81))

        class Args:
            own_row = True
            queue = jobs.path
            request = [self.gh.key, "3", "81"]
        real = cli.open_queue
        calls = [0]

        def opening(args):
            calls[0] += 1
            if calls[0] == 2:  # Just before the category is written, the poller starts the request again.
                with sqlite3.connect(jobs.path) as db:
                    db.execute("UPDATE requests SET status='queued' WHERE comment=81")
                jobs.next((self.gh.key, 3, 81))
            return real(args)
        with seams.seam("open_queue", queue, automatic, side_effect=opening):
            cli.settle(Args(), "failed", failure=failures.FORGE_AUTH)
        self.assertIsNone(jobs.failure((self.gh.key, 3, 81)))  # Attempt 2 has no category of its own.

    def test_a_concurrent_migration_is_no_error(self):
        db = sqlite3.connect(":memory:")
        db.execute("""CREATE TABLE request_failures (project TEXT NOT NULL, number INTEGER NOT NULL,
            comment INTEGER NOT NULL, category TEXT NOT NULL, PRIMARY KEY(project, number, comment))""")
        real = db.execute
        seen = [0]

        class Racing:
            def execute(self, sql, *args):
                if sql.startswith("PRAGMA") and seen[0] == 0:
                    seen[0] = 1
                    result = real(sql, *args).fetchall()
                    real("ALTER TABLE request_failures ADD COLUMN attempt INTEGER")  # The other process.
                    return iter(result)
                return real(sql, *args)
        failures.ensure_schema(Racing())
        self.assertIn("attempt", {row[1] for row in db.execute("PRAGMA table_info(request_failures)")})

    def test_a_row_from_an_earlier_version_is_never_read(self):
        old = Path(self.state, "requests.sqlite3")
        with sqlite3.connect(old) as db:
            db.execute("""CREATE TABLE request_failures (project TEXT NOT NULL, number INTEGER NOT NULL,
                comment INTEGER NOT NULL, category TEXT NOT NULL, PRIMARY KEY(project, number, comment))""")
            db.execute("INSERT INTO request_failures VALUES (?,?,?,?)", (self.gh.key, 3, 81, failures.FORGE_AUTH))
        jobs = Jobs(self.state)  # Adds the attempt column.
        jobs.enqueue(self.gh.key, 3, 81)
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
                             detail="Codex exited 1; matched usage-limit message")
        self.assertEqual(line, "review failed: provider-quota (codex) project=org/repo change=#42: "
                               "Codex exited 1; matched usage-limit message")
        self.assertEqual(failures.line(failures.FORGE_UNREACHABLE, provider="codex", forge="gitlab", change="g/r#7",
                                       detail="x"), "review failed: forge-unreachable (gitlab) project=g/r change=#7: x")
        self.assertEqual(failures.line(failures.INTERNAL, detail=""), "review failed: internal project=local: no detail")
        self.assertEqual(failures.line(failures.FORGE_UNREACHABLE, forge="github", change="a/b#1", detail="HTTP 502",
                                       subject="publication failed"),
                         "publication failed: forge-unreachable (github) project=a/b change=#1: HTTP 502")

    def test_the_first_named_failure_stands(self):
        timeout = (failures.PROVIDER_TIMEOUT, "x")
        allowance = (failures.MONTHLY_ALLOWANCE, "y")
        self.assertEqual(failures.first(failures.first(None, timeout), allowance), timeout)
        internal = (failures.INTERNAL, "z")
        # A pass that ran and failed outranks one the allowance only skipped, in either order.
        self.assertEqual(failures.first(internal, allowance), internal)
        self.assertEqual(failures.first(allowance, internal), internal)
        self.assertEqual(failures.first(None, allowance), allowance)
        auth = (failures.PROVIDER_AUTH, "a")
        self.assertEqual(failures.first(allowance, auth), auth)  # A skipped pass does not hide the provider's refusal.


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

    def test_a_named_model_failure_outlives_a_later_error(self):
        def later(args):
            args.review_failure = (failures.PROVIDER_AUTH, "Claude exited 1; matched authentication message")
            raise KeyError("prepared")
        stdout, stderr = self.run_child(later)
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.PROVIDER_AUTH)
        self.assertNotIn("review failed: internal", stderr)  # The review's line was said when it failed.

    def test_the_monthly_allowance_outlives_a_later_error(self):
        def later(args):
            args.review_failure = (failures.MONTHLY_ALLOWANCE, "the monthly allowance refused the call")
            raise ReviewError("pr-agent-forge comment exited 1: GET https://api.github.com/x: 503 Service Unavailable")
        self.run_child(later)
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.MONTHLY_ALLOWANCE)

    def test_a_pass_the_review_survived_does_not_name_a_later_error(self):
        def later(args):
            args.failure = (failures.PROVIDER_RATE_LIMITED, "Codex exited 1; matched rate-limit message")
            raise ReviewError("pr-agent-forge comment exited 1: GET https://api.github.com/x: 401 Bad credentials")
        stdout, stderr = self.run_child(later)
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.FORGE_AUTH)

    def test_an_error_after_the_report_is_not_a_failed_review(self):
        def done(args):
            return {"state": "reviewed", "head": "a" * 40, "publication": "posted-or-already-present"}, 0
        # The first settle, after the report, fails; the failure path's own settle then succeeds.
        with patch.object(cli, "settle", side_effect=[OSError("cleanup failed"), None]):
            stdout, stderr = self.run_child(done)
        self.assertNotIn("review failed:", stderr)

    def test_an_unnamed_failure_records_internal(self):
        stdout, stderr = self.run_child(ValueError("odd"))
        self.assertIn("review failed: internal", stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.jobs.failure((self.key, 3, 81)), failures.INTERNAL)


class ModelUnavailableReportTests(unittest.TestCase):
    def test_without_a_recorded_failure_the_detail_is_fixed(self):
        class Args:
            change = "acme/repo#3"
            forge_project = None
            explain_dropped = False
            post = False

        report = {"state": "model-unavailable", "error": f"pr-agent-forge said {TOKEN}", "provider": "codex"}
        with patch.object(cli, "execute", return_value=(report, 2)), \
             patch.object(cli, "finish_request", side_effect=lambda args, report, code, **_: (report, code)), \
             patch("sys.stderr", io.StringIO()) as stderr, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW_STATE_DIR", None)
            result, _ = cli.review_and_publish(Args())
        self.assertEqual(result["failure"], {"category": "internal", "detail": "no failure was recorded"})
        self.assertNotIn(TOKEN, stderr.getvalue())

    def test_the_report_names_the_last_failed_pass(self):
        class Args:
            change = "acme/repo#3"
            forge_project = None
        args = Args()

        def execute(args):
            args.failure = failures.classify(engine.ModelFailure(
                "Codex exited 1", category=failures.PROVIDER_QUOTA, detail="Codex exited 1; matched usage-limit message"))
            return {"state": "model-unavailable", "error": "Codex exited 1", "provider": "codex"}, 2

        stderr = io.StringIO()
        with patch.object(cli, "execute", side_effect=execute), \
             patch.object(cli, "finish_request", side_effect=lambda args, report, code, **_: (report, code)), \
             patch("sys.stderr", stderr), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW_STATE_DIR", None)
            args.explain_dropped = False
            args.post = False
            report, _ = cli.review_and_publish(args)
        self.assertEqual(report["failure"], {"category": failures.PROVIDER_QUOTA,
                                             "detail": "Codex exited 1; matched usage-limit message"})
        self.assertIn("review failed: provider-quota (codex) project=acme/repo change=#3: Codex exited 1; matched usage-limit message",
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

    def test_a_cause_after_an_internal_failure_is_said_again(self):
        project = Project("github", "https://github.com/acme/repo", "acme/repo", Path("/nonexistent"), frozenset({7}))
        down = ReviewError("pr-agent-forge open exited 1: GET https://api.github.com/x: 503 Service Unavailable")
        poll.LISTING.said.clear()
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            since = {project.key: None}
            with patch.object(poll, "poll_project", side_effect=[down, ValueError("odd"), down]), \
                 self.assertLogs("cursor_pr.poll", "WARNING") as said:
                for _ in range(3):
                    poll.cycle({project.key: project}, Path(tmp), jobs, since)
        self.assertEqual(len([row for row in said.output if "forge listing failed: forge-unreachable" in row]), 2)
        self.assertEqual(len([row for row in said.output if "Poll failed for" in row]), 1)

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
                                       "repository-unavailable (git-sync exited 1); retrying"])

    def test_sync_interval_is_checked_at_startup(self):
        for value in ("2m", "0", "-5", "", "31536001", str(10**10), "9" * 5000):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp, "REVIEW_SYNC_SECONDS": value}), \
                 patch.object(sync, "ConfigurationWatch"), patch.object(sync, "apply_saved_setup") as saved, \
                 patch.object(sync, "Path", side_effect=lambda *a: Path(tmp, "ready")):
                Path(tmp, "ready").touch()
                with patch("sys.stderr", new_callable=io.StringIO) as err:
                    self.assertEqual(sync.main(), 2)
                self.assertEqual(err.getvalue(), "Sync configuration: REVIEW_SYNC_SECONDS must be an integer from 1 to 31536000\n")
                saved.assert_not_called()
                # A stopped sync must not leave an earlier ready marker behind.
                self.assertFalse(Path(tmp, "ready").exists())

    def test_sync_waits_the_configured_interval(self):
        waited = []

        class Watch:
            def __init__(self, state):
                pass

            def changed(self):
                return bool(waited)

            def wait(self, seconds):
                waited.append(seconds)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp, "REVIEW_SYNC_SECONDS": "300"}), \
             patch.object(sync, "ConfigurationWatch", Watch), patch.object(sync, "apply_saved_setup"), \
             patch.object(sync, "load_config", return_value={}), patch.object(sync, "forge_credentials"), \
             patch.object(sync, "Path", side_effect=lambda *a: Path(tmp, "ready")):
            sync.main()
        self.assertEqual(waited, [300])

    def test_sync_reads_its_interval_after_the_watch_starts(self):
        waited = []

        class Watch:
            def __init__(self, state):
                # A save that lands as the watch takes its starting state must be the interval used.
                os.environ["REVIEW_SYNC_SECONDS"] = "300"

            def changed(self):
                return bool(waited)

            def wait(self, seconds):
                waited.append(seconds)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp, "REVIEW_SYNC_SECONDS": "120"}), \
             patch.object(sync, "ConfigurationWatch", Watch), patch.object(sync, "apply_saved_setup"), \
             patch.object(sync, "load_config", return_value={}), patch.object(sync, "forge_credentials"), \
             patch.object(sync, "Path", side_effect=lambda *a: Path(tmp, "ready")):
            sync.main()
        self.assertEqual(waited, [300])


if __name__ == "__main__":
    unittest.main()
