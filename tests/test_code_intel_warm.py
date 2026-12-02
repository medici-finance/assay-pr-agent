import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import code_intel_warm as warm, sync
from cursor_pr.config import Project

HEAD = "a" * 40


def project(checkout=Path("/nonexistent")):
    return Project("github", "https://github.com/acme/repo", "acme/repo", checkout, frozenset({7}), managed=True)


def commit_repo(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


class WarmRequestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name, "token")
        self.token.write_text("secret-token\n")
        self.config = ("http://code-intel:8080", self.token)

    def test_off_unless_both_settings_are_given(self):
        for env in ({}, {warm.URL: "http://code-intel:8080"}, {warm.TOKEN: "/t"},
                    {warm.URL: "file:///x", warm.TOKEN: "/t"}, {warm.URL: "http://h/?q=1", warm.TOKEN: "/t"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertIsNone(warm.settings())
        with patch.dict(os.environ, {warm.URL: "http://code-intel:8080/", warm.TOKEN: "/t"}, clear=True):
            self.assertEqual(warm.settings(), ("http://code-intel:8080", Path("/t")))
        with patch.dict(os.environ, {warm.URL: "http://[::1/", warm.TOKEN: "/t"}, clear=True), \
                self.assertLogs("cursor_pr.code_intel_warm", "WARNING"):
            self.assertIsNone(warm.settings())  # malformed: warming off, never an exception

    def test_a_warm_request_names_the_repository_and_carries_the_token(self):
        response = httpx.Response(202, json={"state": "queued"}, request=httpx.Request("POST", "http://x"))
        with patch.object(warm.httpx, "post", return_value=response) as post:
            self.assertEqual(warm.request(self.config, project(), HEAD), "queued")
        args, kwargs = post.call_args
        self.assertEqual(args, ("http://code-intel:8080/v1/index",))
        self.assertEqual(kwargs["json"], {"repo": "github.com/acme/repo", "sha": HEAD, "warm": True})
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer secret-token"})
        self.assertEqual(kwargs["timeout"], warm.SECONDS)
        self.assertFalse(kwargs["follow_redirects"])
        self.assertFalse(kwargs["trust_env"])
        gitlab = Project("gitlab", "https://user@git.example.com/base/group/proj", "group/proj", Path("/x"),
                         frozenset({7}), managed=True)
        self.assertEqual(warm.repo_name(gitlab), "git.example.com/base/group/proj")

    def test_a_refused_or_unreachable_service_is_dropped_without_raising(self):
        warm.SAID.said.clear()
        refused = httpx.Response(429, json={"error": "full"}, request=httpx.Request("POST", "http://x"))
        for effect in (refused, httpx.ConnectError("down"), httpx.ReadTimeout("slow"), httpx.InvalidURL("bad")):
            with self.subTest(effect=effect), \
                    patch.object(warm.httpx, "post", **({"return_value": effect} if isinstance(effect, httpx.Response)
                                                       else {"side_effect": effect})), \
                    self.assertLogs("cursor_pr.code_intel_warm", "WARNING") as said:
                self.assertIsNone(warm.request(self.config, project(), HEAD))
            self.assertNotIn("secret-token", "".join(said.output))
        self.token.unlink()
        with patch.object(warm.httpx, "post") as post, self.assertLogs("cursor_pr.code_intel_warm", "WARNING"):
            self.assertIsNone(warm.request(self.config, project(), HEAD))
        post.assert_not_called()

    def test_a_repeated_refusal_is_said_once(self):
        warm.SAID.said.clear()
        refused = httpx.Response(404, json={"error": "unknown"}, request=httpx.Request("POST", "http://x"))
        with patch.object(warm.httpx, "post", return_value=refused), \
                self.assertLogs("cursor_pr.code_intel_warm", "WARNING") as said:
            for _ in range(5):
                warm.request(self.config, project(), HEAD)
        self.assertEqual(len(said.output), 1)
        undecodable = Path(self.token.parent, "binary")
        undecodable.write_bytes(b"\xff\xfe")
        with patch.object(warm.httpx, "post") as post, self.assertLogs("cursor_pr.code_intel_warm", "WARNING"):
            self.assertIsNone(warm.request(("http://x", undecodable), project(), HEAD))
        post.assert_not_called()

    def test_head_reads_the_synced_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            sha = commit_repo(Path(tmp))
            self.assertEqual(warm.head(Path(tmp)), sha)
            self.assertIsNone(warm.head(Path(tmp, "missing")))


class WarmerTests(unittest.TestCase):
    def test_a_head_is_asked_for_once_and_the_sync_loop_never_waits(self):
        asked, release = [], threading.Event()

        def slow(config, project, sha):
            release.wait(5)
            asked.append(sha)

        with patch.object(warm, "request", side_effect=slow):
            warmer = warm.Warmer(("http://x", Path("/t")))
            for sha in [HEAD, HEAD, "b" * 40, *(c * 40 for c in "cdefghijklmnopqrstuvwxyz")]:
                warmer.submit(project(), sha)  # never blocks, even with the service stuck
            release.set()
            for _ in range(100):
                if len(asked) >= 2 and warmer.waiting.empty():
                    break
                threading.Event().wait(0.05)
        self.assertEqual(asked.count(HEAD), 1)
        self.assertLessEqual(len(asked), warm.WAITING + 1, "more heads than the bound were kept")

    def test_a_head_the_service_did_not_take_is_handed_over_again(self):
        answers = iter([None, "queued"])
        asked = []
        done = threading.Event()

        def answer(config, project, sha):
            asked.append(sha)
            if len(asked) == 2:
                done.set()
            return next(answers)

        with patch.object(warm, "request", side_effect=answer):
            warmer = warm.Warmer(("http://x", Path("/t")))
            warmer.submit(project(), HEAD)
            for _ in range(100):
                if not warmer.pending:
                    break
                threading.Event().wait(0.02)
            warmer.submit(project(), HEAD)  # refused the first time: asked again
            self.assertTrue(done.wait(5))
            for _ in range(100):
                if not warmer.pending:
                    break
                threading.Event().wait(0.02)
            warmer.submit(project(), HEAD)  # accepted: not asked again
            threading.Event().wait(0.1)
        self.assertEqual(asked, [HEAD, HEAD])

    def test_a_failing_request_does_not_stop_the_thread(self):
        done = threading.Event()
        calls = []

        def flaky(config, project, sha):
            calls.append(sha)
            if len(calls) == 1:
                raise RuntimeError("bug")
            done.set()

        with patch.object(warm, "request", side_effect=flaky), \
                self.assertLogs("cursor_pr.code_intel_warm", "WARNING"):
            warmer = warm.Warmer(("http://x", Path("/t")))
            warmer.submit(project(), HEAD)
            warmer.submit(project(), "b" * 40)
            self.assertTrue(done.wait(5))


class SyncWarmingTests(unittest.TestCase):
    def run_sync(self, tmp, warmer, sync_effect=None):
        calls = [0]

        class Watch:
            def __init__(self, state):
                pass

            def changed(self):
                calls[0] += 1
                return calls[0] > 2

            def wait(self, seconds):
                pass

        checkout = Path(tmp, "repo")
        checkout.mkdir()
        sha = commit_repo(checkout)
        p = project(checkout)
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp}), patch.object(sync, "ConfigurationWatch", Watch), \
                patch.object(sync, "apply_saved_setup"), patch.object(sync, "load_config", return_value={p.key: p}), \
                patch.object(sync, "forge_credentials"), patch.object(sync, "sync_project", side_effect=sync_effect), \
                patch.object(sync, "Path", side_effect=lambda *a: Path(tmp, "ready")), \
                patch.object(sync.code_intel_warm, "warmer", return_value=warmer):
            sync.main()
        return p, sha

    def test_the_sync_service_warms_each_synced_head(self):
        class Recorder:
            def __init__(self):
                self.heads = []

            def submit(self, project, sha):
                self.heads.append((project.key, sha))

        recorder = Recorder()
        with tempfile.TemporaryDirectory() as tmp:
            p, sha = self.run_sync(tmp, recorder)
        self.assertEqual(recorder.heads, [(p.key, sha), (p.key, sha)])

    def test_a_failed_sync_warms_nothing(self):
        class Recorder:
            heads = []

            def submit(self, project, sha):
                self.heads.append(sha)

        with tempfile.TemporaryDirectory() as tmp, self.assertLogs("cursor_pr.sync", "WARNING"):
            self.run_sync(tmp, Recorder(), subprocess.CalledProcessError(1, ["git-sync"]))
        self.assertEqual(Recorder.heads, [])

    def test_without_warming_the_sync_service_runs_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_sync(tmp, None)


class NightlyTests(unittest.TestCase):
    def test_the_nightly_run_asks_for_each_managed_head_and_succeeds_when_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp, "repo")
            checkout.mkdir()
            sha = commit_repo(checkout)
            projects = Path(tmp, "projects.json")
            projects.write_text(json.dumps({"projects": [
                {"provider": "github", "url": "https://github.com/acme/repo", "requester_ids": [7], "managed": True},
                {"provider": "github", "url": "https://github.com/acme/other", "requester_ids": [7],
                 "checkout": tmp}]}))
            token = Path(tmp, "token")
            token.write_text("t")
            seen = []
            with patch.dict(os.environ, {warm.URL: "http://code-intel:8080", warm.TOKEN: str(token)}), \
                    patch.object(warm, "head", side_effect=lambda c: sha), \
                    patch.object(warm, "request", side_effect=lambda config, p, s: seen.append((p.slug, s))), \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(warm.main(["--projects", str(projects)]), 0)
        self.assertEqual(seen, [("acme/repo", sha)])

    def test_the_nightly_run_succeeds_with_no_managed_project_and_refuses_a_malformed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp, "projects.json")
            env = {warm.URL: "http://code-intel:8080", warm.TOKEN: str(Path(tmp, "t"))}
            for content, code in ((json.dumps({"projects": [{"provider": "github", "url": "https://github.com/a/b",
                                                             "requester_ids": [7], "checkout": tmp}]}), 0),
                                  (json.dumps({"projects": ["not an object"]}), 0),
                                  (json.dumps({"projects": {"a": 1}}), 0),
                                  ("not json", 2)):
                projects.write_text(content)
                with self.subTest(content=content), patch.dict(os.environ, env), \
                        patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(warm.main(["--projects", str(projects)]), code)

    def test_the_nightly_run_says_when_warming_is_off(self):
        with patch.dict(os.environ, {}, clear=True), patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(warm.main(["--projects", "/nonexistent"]), 2)
        self.assertIn(warm.URL, err.getvalue())


if __name__ == "__main__":
    unittest.main()
