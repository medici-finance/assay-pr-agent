"""Release tags promote the build main already published; they never build.

A tag push runs the workflow file at the tagged commit, so a tag on an unmerged commit could
run any code with the package-write token. Instead the tag's own workflow does nothing and
holds no permission, and a workflow_run workflow, which always runs from the default branch,
checks that the tag's commit is on main and copies the existing sha-<commit> manifest, byte for
byte, to the release tag. CI streams `.github/workflows` and `ci/` next to the tests.
"""
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / "ci" / "publish-image.sh"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


class FakeRegistry:
    """Just enough of the OCI distribution API (and GHCR's token endpoint) for promotion."""

    MANIFEST = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                           "config": {"digest": "sha256:" + "c" * 64, "size": 1}, "layers": []},
                          indent=3).encode()
    TYPE = "application/vnd.docker.distribution.manifest.v2+json"

    def __init__(self, path="medici-finance/assay-pr-agent", missing_polls=0):
        self.path = path
        self.manifests = {}
        self.missing_polls = missing_polls
        self.puts = []
        self.token_requests = 0
        self.deny_manifests = False
        self.drop_content_type = False
        self.transient_failures = 0
        self.transient_status = 503
        self.failing_puts = 0
        self.refuse_tokens = False
        self.on_missing = None
        registry = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", headers=()):
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def authorized(self):
                return self.headers.get("Authorization") == "Bearer push-token"

            def manifest_ref(self):
                match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", self.path)
                if not match or match.group(1) != registry.path:
                    return None
                return match.group(2)

            def do_GET(self):
                if self.path.startswith("/token?"):
                    registry.token_requests += 1
                    if registry.refuse_tokens:
                        return self.reply(403)
                    if self.headers.get("Authorization", "").startswith("Basic "):
                        return self.reply(200, json.dumps({"token": "push-token"}).encode())
                    return self.reply(401)
                ref = self.manifest_ref()
                if ref is None:
                    return self.reply(404, json.dumps({"errors": [{"code": "NAME_UNKNOWN"}]}).encode())
                if not self.authorized():
                    return self.reply(401)
                if registry.deny_manifests:
                    return self.reply(403)
                if registry.transient_failures > 0:
                    registry.transient_failures -= 1
                    return self.reply(registry.transient_status)
                if ref.startswith("sha-") and registry.missing_polls > 0:
                    registry.missing_polls -= 1
                    if registry.on_missing:
                        registry.on_missing()
                    return self.reply(404)
                stored = registry.manifests.get(ref)
                if stored is None:
                    return self.reply(404, json.dumps({"errors": [{"code": "MANIFEST_UNKNOWN"}]}).encode())
                body, kind = stored
                digest = "sha256:" + hashlib.sha256(body).hexdigest()
                headers = [("Docker-Content-Digest", digest)]
                if not registry.drop_content_type:
                    headers.append(("Content-Type", kind))
                return self.reply(200, body, headers)

            do_HEAD = do_GET

            def do_PUT(self):
                ref = self.manifest_ref()
                if ref is None or not self.authorized():
                    return self.reply(401)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if registry.failing_puts > 0:
                    registry.failing_puts -= 1
                    return self.reply(502)
                registry.manifests[ref] = (body, self.headers["Content-Type"])
                registry.puts.append(ref)
                digest = "sha256:" + hashlib.sha256(body).hexdigest()
                return self.reply(201, b"", [("Docker-Content-Digest", digest)])

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


@unittest.skipUnless(shutil.which("curl") and shutil.which("git"), "promotion uses curl and git")
class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # "origin" is a bare repository; the checkout below plays the workflow's checkout of main.
        self.origin = os.path.join(self.tmp.name, "origin.git")
        self.work = os.path.join(self.tmp.name, "work")
        subprocess.run(["git", "init", "-q", "--bare", self.origin], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.work], check=True)
        git(self.work, "commit", "-q", "--allow-empty", "-m", "on main")
        self.on_main = git(self.work, "rev-parse", "HEAD")
        git(self.work, "remote", "add", "origin", self.origin)
        git(self.work, "push", "-q", "origin", "main")
        git(self.work, "checkout", "-q", "-b", "side")
        git(self.work, "commit", "-q", "--allow-empty", "-m", "never merged")
        self.off_main = git(self.work, "rev-parse", "HEAD")
        git(self.work, "tag", "v1.2.3", self.on_main)
        git(self.work, "tag", "v9.9.9", self.off_main)
        git(self.work, "push", "-q", "origin", "side", "v1.2.3", "v9.9.9")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "tag", "-d", "v1.2.3", "v9.9.9")  # the promote step fetches them itself
        self.registry = FakeRegistry()
        self.addCleanup(self.registry.close)

    def promote(self, tag, commit, **extra):
        env = {"PATH": os.environ["PATH"], "PUBLISH_MODE": "promote", "REF_KIND": "tag", "REF_NAME": tag,
               "COMMIT_SHA": commit, "IMAGE_REPOSITORY": "ghcr.io/medici-finance/assay-pr-agent",
               "REGISTRY_URL": self.registry.url, "REGISTRY_USER": "bot", "REGISTRY_TOKEN": "secret",
               "PROMOTE_WAIT_SECONDS": "3", "PROMOTE_POLL_SECONDS": "1", **extra}
        return subprocess.run(["sh", str(SCRIPT)], cwd=self.work, capture_output=True, text=True, env=env)

    def publish_sha(self, commit):
        self.registry.manifests["sha-" + commit] = (FakeRegistry.MANIFEST, FakeRegistry.TYPE)

    def test_a_tag_on_main_gets_the_exact_manifest_of_its_commit(self):
        self.publish_sha(self.on_main)
        run = self.promote("v1.2.3", self.on_main)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.registry.manifests["v1.2.3"], (FakeRegistry.MANIFEST, FakeRegistry.TYPE))
        digest = "sha256:" + hashlib.sha256(FakeRegistry.MANIFEST).hexdigest()
        self.assertIn("v1.2.3: digest: " + digest, run.stdout)
        self.assertEqual(self.registry.puts, ["v1.2.3"], "a tag run publishes nothing else")

    def test_it_waits_for_main_to_publish_the_commit(self):
        self.publish_sha(self.on_main)
        self.registry.missing_polls = 2
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="10")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("v1.2.3", self.registry.manifests)
        # A fresh token for every poll: registry tokens are short-lived, the wait is not.
        self.assertGreaterEqual(self.registry.token_requests, 3)

    def test_a_registry_refusal_fails_at_once(self):
        # "Not found" means main has not published yet; a refusal such as 403 ends the run.
        self.publish_sha(self.on_main)
        self.registry.deny_manifests = True
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="60")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("403", run.stderr)
        self.assertEqual(self.registry.token_requests, 1, "it did not keep polling")

    def test_a_passing_registry_error_is_retried(self):
        # Over a long wait GHCR answers 5xx now and then; a few in a row are retried.
        self.publish_sha(self.on_main)
        self.registry.transient_failures = 2
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="10")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("v1.2.3", self.registry.manifests)

    def test_a_passing_error_on_the_write_is_retried(self):
        self.publish_sha(self.on_main)
        self.registry.failing_puts = 2
        run = self.promote("v1.2.3", self.on_main)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.registry.manifests["v1.2.3"], (FakeRegistry.MANIFEST, FakeRegistry.TYPE))

    def test_a_token_refusal_fails_at_once_with_its_status(self):
        self.publish_sha(self.on_main)
        self.registry.refuse_tokens = True
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="60")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("403", run.stderr)
        self.assertEqual(self.registry.token_requests, 1)

    def test_an_unknown_repository_fails_at_once(self):
        # NAME_UNKNOWN is a wrong repository path, not a build that is still coming.
        self.publish_sha(self.on_main)
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="60",
                           IMAGE_REPOSITORY="ghcr.io/medici-finance/no-such-image")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("NAME_UNKNOWN", run.stderr)
        self.assertEqual(self.registry.token_requests, 1)

    def test_a_rate_limit_is_retried(self):
        self.publish_sha(self.on_main)
        self.registry.transient_failures = 2
        self.registry.transient_status = 429
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="10")
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_a_tag_pushed_before_main_waits_for_main(self):
        # git push origin vX.Y.Z before main: the commit reaches main a moment later.
        self.publish_sha(self.off_main)
        land = threading.Timer(1.5, lambda: subprocess.run(
            ["git", "--git-dir", self.origin, "update-ref", "refs/heads/main", self.off_main],
            check=True, capture_output=True))
        land.start()
        self.addCleanup(land.cancel)
        run = self.promote("v9.9.9", self.off_main, PROMOTE_WAIT_SECONDS="10")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("v9.9.9", self.registry.manifests)

    def test_a_tag_moved_during_the_wait_is_not_promoted(self):
        # The tag is checked again just before the alias is written.
        self.publish_sha(self.on_main)
        self.registry.missing_polls = 1
        self.registry.on_missing = lambda: subprocess.run(
            ["git", "--git-dir", self.origin, "tag", "-f", "v1.2.3", self.off_main], check=True, capture_output=True)
        run = self.promote("v1.2.3", self.on_main, PROMOTE_WAIT_SECONDS="10")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("does not name", run.stderr)
        self.assertEqual(self.registry.puts, [])

    def test_a_manifest_without_a_media_type_is_refused(self):
        self.publish_sha(self.on_main)
        self.registry.drop_content_type = True
        run = self.promote("v1.2.3", self.on_main)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("media type", run.stderr)
        self.assertEqual(self.registry.puts, [])

    def test_an_older_main_commit_promotes_from_a_shallow_checkout(self):
        # actions/checkout clones one commit deep; a tag on an earlier main commit must still
        # be found on main.
        git(self.work, "commit", "-q", "--allow-empty", "-m", "later on main")
        git(self.work, "push", "-q", "origin", "main")
        shallow = os.path.join(self.tmp.name, "shallow")
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--no-tags", "--branch", "main",
                        "file://" + self.origin, shallow], check=True)
        self.work = shallow
        self.publish_sha(self.on_main)
        run = self.promote("v1.2.3", self.on_main)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_it_gives_up_when_main_never_published_the_commit(self):
        run = self.promote("v1.2.3", self.on_main)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.registry.puts, [])

    def test_the_fetch_token_is_sent_only_with_the_fetch(self):
        # FETCH_TOKEN reaches git as a per-command extraheader on the fetches, and on no other
        # git command; nothing is written to the repository's config.
        import base64
        self.publish_sha(self.on_main)
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.mkdir(bin_dir)
        log = os.path.join(self.tmp.name, "git-calls")
        real = shutil.which("git")
        with open(os.path.join(bin_dir, "git"), "w") as wrapper:
            wrapper.write('#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\nexec %s "$@"\n' % (log, real))
        os.chmod(os.path.join(bin_dir, "git"), 0o755)
        run = self.promote("v1.2.3", self.on_main, FETCH_TOKEN="read-token",
                           PATH=bin_dir + os.pathsep + os.environ["PATH"])
        self.assertEqual(run.returncode, 0, run.stderr)
        header = "http.extraheader=AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:read-token").decode()
        calls = open(log).read().splitlines()
        fetches = [c for c in calls if " fetch " in c]
        self.assertTrue(fetches)
        for call in calls:
            self.assertEqual(header in call, call in fetches, call)
        config = subprocess.run(["git", "-C", self.work, "config", "--list"], capture_output=True, text=True).stdout
        self.assertNotIn("extraheader", config)

    def test_a_timeout_names_the_recovery(self):
        run = self.promote("v1.2.3", self.on_main)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("workflow_dispatch", run.stderr)
        self.assertIn("re-run", run.stderr)

    def test_the_image_wait_gets_its_own_deadline(self):
        # A tag pushed long before main must still leave the build time to finish.
        self.publish_sha(self.off_main)
        self.registry.missing_polls = 2
        land = threading.Timer(2.5, lambda: subprocess.run(
            ["git", "--git-dir", self.origin, "update-ref", "refs/heads/main", self.off_main],
            check=True, capture_output=True))
        land.start()
        self.addCleanup(land.cancel)
        run = self.promote("v9.9.9", self.off_main, PROMOTE_WAIT_SECONDS="3")
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_a_tag_off_main_is_refused(self):
        self.publish_sha(self.off_main)
        run = self.promote("v9.9.9", self.off_main)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("not on main", run.stderr)
        self.assertEqual(self.registry.puts, [])

    def test_a_commit_that_is_not_the_tag_is_refused(self):
        # The workflow_run payload names a tag and a commit; both must agree with the repository.
        self.publish_sha(self.on_main)
        run = self.promote("v9.9.9", self.on_main)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.registry.puts, [])

    def test_a_tag_outside_the_registry_grammar_maps_to_git_ref(self):
        git(self.work, "tag", "release/2026", self.on_main)
        git(self.work, "push", "-q", "origin", "release/2026")
        git(self.work, "tag", "-d", "release/2026")
        self.publish_sha(self.on_main)
        run = self.promote("release/2026", self.on_main)
        self.assertEqual(run.returncode, 0, run.stderr)
        alias = "git-ref-" + hashlib.sha256(b"release/2026").hexdigest()[:32]
        self.assertEqual(self.registry.puts, [alias])
        self.assertIn(alias + ": digest:", run.stdout)


class RecoveryBuildTests(unittest.TestCase):
    """A manual build on main never replaces a sha-<commit> that main already published."""

    def run_build(self, published, inspect_error="manifest unknown", main_manifest="same"):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "docker-calls")
            docker = os.path.join(tmp, "docker")
            if published:
                # The stub prints a manifest per reference; :main matches sha-<commit> unless told.
                inspect = ('case "$3" in *:main) echo %s;; *) echo same;; esac; exit 0' % main_manifest)
            else:
                inspect = "echo '%s' >&2; exit 1" % inspect_error
            with open(docker, "w") as stub:
                stub.write('#!/bin/sh\necho "$*" >> %s\nif [ "$1 $2" = "manifest inspect" ]; then %s; fi\nexit 0\n'
                           % (log, inspect))
            os.chmod(docker, 0o755)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "IMAGE_REPOSITORY": "ghcr.io/o/r",
                   "SOURCE_URL": "https://example", "COMMIT_SHA": COMMIT, "REF_KIND": "branch",
                   "REF_NAME": "main", "RUN_SUITE": "0", "SKIP_IF_PUBLISHED": "1"}
            run = subprocess.run(["sh", str(SCRIPT)], cwd=tmp, capture_output=True, text=True, env=env)
            calls = open(log).read().splitlines() if os.path.exists(log) else []
        return run, calls

    def test_an_already_published_commit_is_left_alone(self):
        run, calls = self.run_build(published=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([c for c in calls if c.split()[0] in ("build", "push")], [])
        self.assertIn("already published", run.stdout)

    def test_a_published_commit_whose_main_alias_lags_is_reported(self):
        # sha-<commit> pushed but main/latest not (the run died between): the recovery must not
        # report success while :main still names the previous build.
        run, calls = self.run_build(published=True, main_manifest="older")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(":main", run.stderr)
        self.assertEqual([c for c in calls if c.split()[0] in ("build", "push")], [])

    def test_a_missing_build_is_built(self):
        run, calls = self.run_build(published=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(any(c.startswith("build ") for c in calls))
        self.assertTrue(any(c.startswith("push ghcr.io/o/r:sha-" + COMMIT) for c in calls))

    def test_an_unclear_registry_answer_stops_the_recovery(self):
        # Only "manifest unknown" means there is nothing published; any other error (auth,
        # rate limit, 5xx) must not lead to a rebuild that could replace a published digest.
        for error in ("unauthorized: authentication required", "toomanyrequests", "500 Internal Server Error"):
            with self.subTest(error):
                run, calls = self.run_build(published=False, inspect_error=error)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual([c for c in calls if c.split()[0] in ("build", "push")], [])

    def test_the_dispatch_recovery_skips_published_builds(self):
        for name in ("container.yml", "laya-container.yml"):
            with self.subTest(name):
                [step] = [s for s in load(name)["jobs"]["publish"]["steps"] if "ci/publish-image.sh" in s.get("run", "")]
                self.assertEqual(step["env"]["SKIP_IF_PUBLISHED"],
                                 "${{ github.event_name == 'workflow_dispatch' && '1' || '' }}")


class WorkflowTests(unittest.TestCase):
    def test_build_workflows_publish_from_main_only(self):
        # Tags no longer build: neither image workflow runs on a tag push.
        for name in ("container.yml", "laya-container.yml"):
            with self.subTest(name):
                self.assertEqual(load(name)[True]["push"], {"branches": ["main"]})

    def test_a_deleted_tag_starts_nothing(self):
        [job] = load("release-tag.yml")["jobs"].values()
        self.assertEqual(job["if"], "${{ !github.event.deleted }}")

    def test_the_tag_workflow_holds_nothing(self):
        # It runs from the tagged commit, so it gets no permission, no secret and no checkout;
        # it only exists to trigger the promotion.
        tag = load("release-tag.yml")
        self.assertEqual(tag["name"], "Release tag pushed")
        self.assertEqual(tag[True], {"push": {"tags": ["**"]}})
        self.assertEqual(tag["permissions"], {})
        text = (WORKFLOWS / "release-tag.yml").read_text()
        self.assertNotIn("secrets.", text)
        self.assertNotIn("actions/checkout", text)

    def test_promotion_runs_from_main_and_only_promotes(self):
        promote = load("promote-release.yml")
        # workflow_run always runs the default branch's copy of this file.
        self.assertEqual(promote[True], {"workflow_run": {"workflows": ["Release tag pushed"],
                                                          "types": ["completed"]}})
        self.assertEqual(promote["permissions"], {"contents": "read"})
        # One job per image, each with its own timeout: a hang on one cannot starve the other.
        self.assertEqual(sorted(promote["jobs"]), ["laya", "reviewer"])
        for name, suffix in (("reviewer", ""), ("laya", "-laya")):
            with self.subTest(name):
                job = promote["jobs"][name]
                condition = re.sub(r"\s+", " ", job["if"])
                self.assertIn("github.event.workflow_run.event == 'push'", condition)
                self.assertIn("github.event.workflow_run.conclusion == 'success'", condition)
                self.assertEqual(job["permissions"], {"contents": "read", "packages": "write"})
                # Both waits (the commit reaching main, then main's build) fit, under GitHub's cap.
                self.assertGreaterEqual(job["timeout-minutes"], 2 * 120 + 10)
                self.assertLessEqual(job["timeout-minutes"], 360)
                self.assertNotIn("needs", job)
                checkout = job["steps"][0]
                self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
                self.assertNotIn("ref", checkout["with"], "check out the default branch, never the tag")
                self.assertFalse(checkout["with"]["persist-credentials"])
                self.assertEqual(checkout["with"]["fetch-depth"], 0, "the ancestry check walks main's history")
                [step] = [s for s in job["steps"] if "ci/publish-image.sh" in s.get("run", "")]
                env = step["env"]
                self.assertEqual(env["IMAGE_SUFFIX"], suffix)
                self.assertEqual(env["PUBLISH_MODE"], "promote")
                self.assertEqual(env["REF_NAME"], "${{ github.event.workflow_run.head_branch }}")
                self.assertEqual(env["COMMIT_SHA"], "${{ github.event.workflow_run.head_sha }}")
                # The read token for the script's own fetches, never persisted in the checkout.
                self.assertEqual(env["FETCH_TOKEN"], "${{ github.token }}")
                # Payload values reach the shell only through env, never interpolated into the script.
                self.assertNotIn("${{", step["run"])
                self.assertIn('IMAGE_REPOSITORY="ghcr.io/${GITHUB_REPOSITORY,,}${IMAGE_SUFFIX}" ci/publish-image.sh',
                              step["run"])

    def test_every_registry_request_has_a_timeout(self):
        script = SCRIPT.read_text()
        promote = script[script.index('if [ "$mode" = promote ]'):script.index(': "${SOURCE_URL:?}"')]
        calls = re.findall(r"curl [^\n]*", promote)
        self.assertGreaterEqual(len(calls), 3)
        for call in calls:
            self.assertIn("$curl_limits", call)
        self.assertIn("--connect-timeout", promote)
        self.assertIn("--max-time", promote)

    def test_ci_streams_the_workflow_files_these_tests_read(self):
        script = SCRIPT.read_text()
        self.assertIn(".github/workflows", script[script.index("tar "):script.index("docker run -i")])


if __name__ == "__main__":
    unittest.main()
