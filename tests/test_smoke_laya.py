"""ci/smoke-laya.py gates the Laya image push; it must refuse a malformed answer."""
import contextlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import re
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
GOOD = {
    "answers": [
        {"id": "severity", "type": "choice", "answer": "low",
         "probabilities": {"nit": 0.1, "low": 0.5, "medium": 0.3, "high": 0.1}},
        {"id": "real", "type": "yesno", "answer": "yes", "probabilities": {"yes": 0.8, "no": 0.2}},
    ],
    "model": {"name": "convaiinnovations/laya", "revision": "abc"},
}


def load_smoke(url, **env):
    spec = importlib.util.spec_from_file_location("smoke_laya", ROOT / "ci" / "smoke-laya.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"LAYA_SMOKE_URL": url, **env}):
        if "LAYA_SMOKE_INFERENCE_SECONDS" not in env:
            os.environ.pop("LAYA_SMOKE_INFERENCE_SECONDS", None)
        spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def service(answer, ready=200, status=200):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply(ready, {"status": "ready"})

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.reply(status, answer)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    # A short poll interval: shutdown() waits for the serving loop to notice, 0.5s per service by default.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


class SmokeTests(unittest.TestCase):
    def run_smoke(self, answer, ready=200):
        with service(answer, ready) as url:
            load_smoke(url).main(ready_seconds=3)

    def test_a_well_formed_answer_passes(self):
        self.run_smoke(GOOD)

    def test_an_answer_tied_for_the_maximum_passes(self):
        body = json.loads(json.dumps(GOOD))
        body["answers"][0]["probabilities"] = {"nit": 0.1, "low": 0.4, "medium": 0.4, "high": 0.1}
        body["answers"][0]["answer"] = "medium"
        self.run_smoke(body)

    def test_malformed_answers_fail(self):
        def changed(edit):
            body = json.loads(json.dumps(GOOD))
            edit(body)
            return body
        cases = {
            "answer not an option": changed(lambda b: b["answers"][0].update(answer="huge")),
            "options out of order": changed(lambda b: b["answers"][0].update(
                probabilities={"low": 0.5, "nit": 0.1, "medium": 0.3, "high": 0.1})),
            "probabilities do not sum to 1": changed(lambda b: b["answers"][1].update(
                probabilities={"yes": 0.8, "no": 0.8})),
            "missing answer": changed(lambda b: b["answers"].pop()),
            "no revision": changed(lambda b: b["model"].pop("revision")),
            "boolean probabilities": changed(lambda b: b["answers"][1].update(
                probabilities={"yes": True, "no": False})),
            "answer is not the most probable option": changed(lambda b: b["answers"][0].update(answer="nit")),
        }
        for name, body in cases.items():
            with self.subTest(name), self.assertRaises(SystemExit):
                self.run_smoke(body)

    def test_never_ready_fails(self):
        # A fake clock that each 2s retry advances: no real waiting, and no dependence on the wall clock.
        now, pauses = [0.0], []

        def sleep(seconds):
            pauses.append(seconds)
            now[0] += seconds

        clock = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
        with service(GOOD, 503) as url:
            smoke = load_smoke(url)
            with mock.patch.object(smoke, "time", clock), \
                 self.assertRaisesRegex(SystemExit, "/readyz did not return 200 in time"):
                smoke.main(ready_seconds=5)
        # Tried at 0, 2 and 4s; the third pause passes the 5s deadline.
        self.assertEqual(pauses, [2, 2, 2])


class DeadlineTests(unittest.TestCase):
    """The smoke run's inference deadline: ci/smoke-laya.sh passes it to the service and here."""

    def classify_timeout(self, **env):
        timeouts = []
        real = urllib.request.urlopen

        def urlopen(request, timeout):
            if not isinstance(request, str):
                timeouts.append(timeout)
            return real(request, timeout=timeout)

        with service(GOOD) as url:
            smoke = load_smoke(url, **env)
            with mock.patch.object(smoke.urllib.request, "urlopen", urlopen), \
                    contextlib.redirect_stdout(io.StringIO()):
                smoke.main(ready_seconds=3)
        [timeout] = timeouts
        return timeout

    def test_the_checker_waits_longer_than_the_service_deadline(self):
        # The service answers 504 itself when its deadline passes; the checker must not give up
        # first, or a slow but working image would fail with a bare socket timeout.
        # It may wait that long for a slot and again for the inference.
        self.assertGreater(self.classify_timeout(LAYA_SMOKE_INFERENCE_SECONDS="300"), 2 * 300)
        self.assertGreater(self.classify_timeout(LAYA_SMOKE_INFERENCE_SECONDS="45"), 2 * 45)

    def test_without_a_setting_it_waits_for_the_service_default(self):
        # Unset, or empty as ci/smoke-laya.sh passes it by default: the service's own 30 s applies.
        self.assertGreater(self.classify_timeout(), 2 * 30)
        self.assertGreater(self.classify_timeout(LAYA_SMOKE_INFERENCE_SECONDS=""), 2 * 30)

    def test_the_pull_request_jobs_keep_the_production_deadline(self):
        laya = yaml.safe_load((ROOT / ".github" / "workflows" / "laya-container.yml").read_text())
        for job in ("test", "test-arm64"):
            self.assertNotIn("SMOKE_INFERENCE_SECONDS", yaml.safe_dump(laya["jobs"][job]))

    def test_a_gateway_timeout_still_fails_and_says_how_long_it_took(self):
        with service({"error": "inference did not finish in time"}, status=504) as url, \
                self.assertRaisesRegex(SystemExit, r"/v1/classify returned 504 after \d+\.\d s"):
            load_smoke(url).main(ready_seconds=3)

    def test_a_checker_timeout_or_lost_connection_fails_and_says_how_long_it_took(self):
        # The checker gave up, or the service died mid-request: a clear failure, not a traceback.
        for error in (TimeoutError("timed out"), ConnectionResetError("reset"),
                      urllib.error.URLError("refused"), http.client.IncompleteRead(b"{")):
            def urlopen(request, timeout):
                if isinstance(request, str):
                    return real(request, timeout=timeout)
                raise error
            real = urllib.request.urlopen
            with self.subTest(error=type(error).__name__), service(GOOD) as url:
                smoke = load_smoke(url)
                with mock.patch.object(smoke.urllib.request, "urlopen", urlopen), \
                        self.assertRaisesRegex(SystemExit, r"/v1/classify failed after \d+\.\d s: "):
                    smoke.main(ready_seconds=3)

    def test_a_pass_reports_how_long_classify_took(self):
        with service(GOOD) as url, contextlib.redirect_stdout(io.StringIO()) as out:
            load_smoke(url).main(ready_seconds=3)
        self.assertRegex(out.getvalue(), r"^smoke test passed in \d+\.\d s: severity=low real=yes$")


class PublishOrderTests(unittest.TestCase):
    def test_the_smoke_test_runs_before_any_push(self):
        script = (ROOT / "ci" / "publish-image.sh").read_text()
        smoke = script.index('"$SMOKE_TEST" "$image"')
        self.assertLess(smoke, script.index("docker push"))
        self.assertLess(smoke, script.index("docker tag"))

    def workflows(self):
        load = lambda name: yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
        return load("laya-container.yml"), load("container.yml")

    def test_laya_publishes_on_the_same_pushes_as_the_reviewer_image(self):
        # Every main commit and every tag, with no paths filter (PyYAML reads `on` as True).
        laya, reviewer = self.workflows()
        self.assertEqual(laya[True]["push"], reviewer[True]["push"])
        self.assertEqual(laya[True]["push"], {"branches": ["main"], "tags": ["**"]})

    def test_only_pushes_to_main_or_a_tag_reach_the_publishing_job(self):
        # The push trigger is main and tags only. Each workflow's pull-request job builds and
        # tests without the write token; only a push reaches the publishing job.
        laya, reviewer = self.workflows()
        for workflow in (laya, reviewer):
            self.assertEqual(workflow["jobs"]["publish"]["if"], "github.event_name == 'push'")
            self.assertEqual(set(workflow[True]), {"push", "pull_request"})
        for workflow in (laya, reviewer):
            self.assertEqual(workflow["permissions"], {"contents": "read"})
            self.assertEqual(workflow["jobs"]["publish"]["permissions"], {"contents": "read", "packages": "write"})

    def test_laya_goes_through_publish_image_sh_like_the_reviewer(self):
        laya, reviewer = self.workflows()
        step = lambda wf: next(s for s in wf["jobs"]["publish"]["steps"] if "ci/publish-image.sh" in s.get("run", ""))
        laya_step, reviewer_step = step(laya), step(reviewer)
        # The publishing runner is CPU-limited; the pull-request jobs keep the production deadline.
        extra = {"BUILD_CONTEXT": "laya-service", "RUN_SUITE": "0", "SMOKE_TEST": "ci/smoke-laya.sh",
                 "SMOKE_INFERENCE_SECONDS": "300"}
        self.assertEqual(laya_step["env"], {**reviewer_step["env"], **extra})
        self.assertEqual(laya_step["run"].replace('${GITHUB_REPOSITORY,,}-laya"', '${GITHUB_REPOSITORY,,}"'),
                         reviewer_step["run"])

    def test_publish_runs_queue_rather_than_cancel(self):
        # A run cancelled inside publish-image.sh's tag/push loop would leave the aliases
        # pointing at different images; Laya's builds are long enough for that to matter.
        # Both images queue per ref: a cancelled main build would never publish its sha-<commit>.
        for workflow in self.workflows():
            self.assertFalse(workflow["concurrency"]["cancel-in-progress"])

    def test_the_pull_request_job_has_no_write_token_or_secret(self):
        text = (ROOT / ".github" / "workflows" / "laya-container.yml").read_text()
        workflow = yaml.safe_load(text)
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        test = workflow["jobs"]["test"]
        self.assertEqual(test["if"], "github.event_name == 'pull_request'")
        self.assertNotIn("permissions", test)  # inherits contents: read only
        self.assertNotIn("secrets.", yaml.safe_dump(test))
        self.assertEqual(test["runs-on"], "ubuntu-latest")

    def test_the_laya_workflow_sets_the_smoke_test(self):
        workflow = (ROOT / ".github" / "workflows" / "laya-container.yml").read_text()
        self.assertRegex(workflow, re.compile(r"^\s+SMOKE_TEST: ci/smoke-laya\.sh$", re.M))


if __name__ == "__main__":
    unittest.main()
