"""ci/smoke-laya.py gates the Laya image push; it must refuse a malformed answer."""
import contextlib
import http.server
import importlib.util
import json
import os
import re
import subprocess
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

    def publish_condition(self, event, ref):
        """Evaluates the publish job's `if:` for one event and ref, with GitHub's semantics: ==
        and startsWith compare case-insensitively. The expression may use only
        github.event_name, github.ref, ==, &&, ||, parentheses and startsWith."""
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "laya-container.yml").read_text())
        expression = re.sub(r"\s+", " ", workflow["jobs"]["publish"]["if"]).strip().lower()
        event, ref = event.lower(), ref.lower()
        python = expression.replace("&&", " and ").replace("||", " or ")
        python = re.sub(r"startswith\(", "_starts(", python)
        self.assertRegex(python, r"^[\sA-Za-z_.()'=,/*-]+$", "unexpected syntax in the publish condition")
        names = {"github": type("G", (), {"event_name": event, "ref": ref}),
                 "_starts": lambda text, prefix: text.startswith(prefix)}
        return eval(python, {"__builtins__": {}}, names)

    def test_only_main_and_release_tags_reach_the_publishing_job(self):
        allowed = [("push", "refs/heads/main"), ("workflow_dispatch", "refs/heads/main"),
                   ("push", "refs/tags/v0.10.0"), ("workflow_dispatch", "refs/tags/v0.10.0")]
        refused = [("pull_request", "refs/heads/main"), ("pull_request", "refs/pull/1/merge"),
                   ("push", "refs/heads/feature"), ("workflow_dispatch", "refs/heads/feature"),
                   ("push", "refs/tags/release-1"), ("workflow_dispatch", "refs/tags/x0.1")]
        for event, ref in allowed:
            with self.subTest(event=event, ref=ref):
                self.assertTrue(self.publish_condition(event, ref))
        for event, ref in refused:
            with self.subTest(event=event, ref=ref):
                self.assertFalse(self.publish_condition(event, ref))
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "laya-container.yml").read_text())
        self.assertEqual(workflow["jobs"]["publish"]["permissions"], {"contents": "read", "packages": "write"})

    def test_the_publish_job_refuses_tags_that_are_not_releases(self):
        # The if: admits any refs/tags/v... (and GitHub compares it case-insensitively), so the
        # first step, which holds no secret, refuses every tag but vX.Y.Z before the token is used.
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "laya-container.yml").read_text())
        first = workflow["jobs"]["publish"]["steps"][1]
        self.assertNotIn("secrets.", yaml.safe_dump(first))
        for name, kind, ok in [("v0.10.0", "tag", True), ("v12.3.45", "tag", True), ("main", "branch", True),
                               ("vtest", "tag", False), ("V1.0.0", "tag", False), ("v1.0", "tag", False),
                               ("v1.0.0-rc1", "tag", False), ("very-temp", "tag", False)]:
            with self.subTest(name):
                run = subprocess.run(["bash", "-c", first["run"]], capture_output=True, text=True,
                                     env={"PATH": "/usr/bin:/bin", "REF_NAME": name, "REF_KIND": kind})
                self.assertEqual(run.returncode == 0, ok, run.stderr)

    def test_release_tags_trigger_a_publish(self):
        # GitHub does not apply path filters to tag pushes, so a v* tag always publishes.
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "laya-container.yml").read_text())
        push = workflow[True]["push"]  # PyYAML reads the key `on` as True
        self.assertEqual(push["branches"], ["main"])
        self.assertEqual(push["tags"], ["v[0-9]+.[0-9]+.[0-9]+"])
        self.assertIn("laya-service/**", push["paths"])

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
