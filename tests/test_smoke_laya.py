"""ci/smoke-laya.py gates the Laya image push; it must refuse a malformed answer."""
import contextlib
import http.server
import importlib.util
import json
import os
import re
import threading
import unittest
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


def load_smoke(url):
    spec = importlib.util.spec_from_file_location("smoke_laya", ROOT / "ci" / "smoke-laya.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"LAYA_SMOKE_URL": url}):
        spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def service(answer, ready=200):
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
            self.reply(200, answer)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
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
        with self.assertRaises(SystemExit):
            self.run_smoke(GOOD, ready=503)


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
        # Every main commit, with no paths filter: :main and :sha-<commit> exist for Laya
        # exactly as for the reviewer; release tags are promoted for both by
        # promote-release.yml (PyYAML reads `on` as True).
        laya, reviewer = self.workflows()
        self.assertEqual(laya[True]["push"], reviewer[True]["push"])
        self.assertEqual(laya[True]["push"], {"branches": ["main"]})

    def test_only_main_reaches_the_publishing_job(self):
        # A push (main only, by the trigger) or a manual run on main, the recovery for a build
        # that was skipped: no pull request and no other branch gets packages: write.
        laya, reviewer = self.workflows()
        for workflow in (laya, reviewer):
            publish = workflow["jobs"]["publish"]
            self.assertEqual(re.sub(r"\s+", " ", publish["if"]).strip(),
                             "github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && "
                             "github.ref == 'refs/heads/main')")
            self.assertEqual(publish["permissions"], {"contents": "read", "packages": "write"})
            self.assertEqual(workflow["permissions"], {"contents": "read"})
            self.assertIn("workflow_dispatch", workflow[True])
        self.assertEqual(set(laya[True]), {"push", "pull_request", "workflow_dispatch"})
        self.assertEqual(set(reviewer[True]), {"push", "workflow_dispatch"})

    def test_laya_goes_through_publish_image_sh_like_the_reviewer(self):
        laya, reviewer = self.workflows()
        step = lambda wf: next(s for s in wf["jobs"]["publish"]["steps"] if "ci/publish-image.sh" in s.get("run", ""))
        laya_step, reviewer_step = step(laya), step(reviewer)
        extra = {"BUILD_CONTEXT": "laya-service", "RUN_SUITE": "0", "SMOKE_TEST": "ci/smoke-laya.sh"}
        self.assertEqual(laya_step["env"], {**reviewer_step["env"], **extra})
        self.assertEqual(laya_step["run"].replace('${GITHUB_REPOSITORY,,}-laya"', '${GITHUB_REPOSITORY,,}"'),
                         reviewer_step["run"])

    def test_publish_runs_queue_rather_than_cancel(self):
        # A run cancelled inside publish-image.sh's tag/push loop would leave the aliases
        # pointing at different images; Laya's builds are long enough for that to matter.
        # Both images queue: a cancelled main build never gets sha-<commit>, so its release tag
        # could not be promoted.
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
