"""ci/publish-image.sh: main is the only publisher of sha-<commit>.

A main build pushes sha-<commit>, main and latest. A tag build pushes only the tag's own alias
(vX.Y.Z, or git-ref-<hash> for a name the registry cannot take): never sha-<commit>, so a
release build can never replace the image main published for its commit. Who may create tags
is limited by the repository's tag ruleset. CI streams `ci/` and `.github/workflows` next to
the tests.
"""
import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ci" / "publish-image.sh"
WORKFLOWS = ROOT / ".github" / "workflows"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPO = "ghcr.io/o/r"


def publish(kind, name, calls_out=None, root=None):
    """Runs the script with a docker stub and returns the references it pushed."""
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        log = os.path.join(tmp, "docker-calls")
        stub = os.path.join(tmp, "docker")
        with open(stub, "w") as f:
            # The log path comes through the environment, quoted, so spaces in it are safe.
            f.write('#!/bin/sh\necho "$*" >> "$DOCKER_STUB_LOG"\n')
        os.chmod(stub, 0o755)
        env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_LOG": log, "IMAGE_REPOSITORY": REPO,
               "SOURCE_URL": "https://example", "COMMIT_SHA": COMMIT, "REF_KIND": kind,
               "REF_NAME": name, "RUN_SUITE": "0"}
        run = subprocess.run(["sh", str(SCRIPT)], cwd=tmp, capture_output=True, text=True, env=env)
        calls = open(log).read().splitlines() if os.path.exists(log) else []
    assert run.returncode == 0, run.stderr
    if calls_out is not None:
        calls_out.extend(calls)
    return [c.split()[1] for c in calls if c.startswith("push ")]


class PublishedTagsTests(unittest.TestCase):
    def test_a_main_build_publishes_the_commit_and_the_branch_aliases(self):
        self.assertEqual(publish("branch", "main"), [REPO + ":sha-" + COMMIT, REPO + ":main", REPO + ":latest"])

    def test_a_release_tag_publishes_only_its_own_name(self):
        self.assertEqual(publish("tag", "v1.2.3"), [REPO + ":v1.2.3"])
        self.assertEqual(publish("tag", "v1.2.3-rc.1"), [REPO + ":v1.2.3-rc.1"])

    def test_a_tag_build_never_touches_the_sha_name(self):
        # Not even as a local handle: on a shared Docker daemon a main build and a tag build of
        # one commit run side by side, and a shared local name would let one push the other's
        # image.
        calls = []
        publish("tag", "v1.2.3", calls)
        self.assertEqual([c for c in calls if "sha-" + COMMIT in c], [])

    def test_a_tag_outside_the_registry_grammar_publishes_only_git_ref(self):
        alias = "git-ref-" + hashlib.sha256(b"release/2026").hexdigest()[:32]
        self.assertEqual(publish("tag", "release/2026"), [REPO + ":" + alias])
        # Reserved names map too, so a tag can never write main, latest or a sha- tag.
        for reserved in ("main", "latest", "sha-" + COMMIT):
            with self.subTest(reserved):
                [pushed] = publish("tag", reserved)
                self.assertRegex(pushed, r":git-ref-[0-9a-f]{32}$")

    def test_the_stub_works_in_a_directory_with_a_space(self):
        # TMPDIR may contain spaces; the stub's log path must still be one word to the shell.
        with tempfile.TemporaryDirectory(prefix="with space ") as root:
            self.assertEqual(publish("tag", "v1.2.3", root=root), [REPO + ":v1.2.3"])

    def test_other_branches_publish_nothing(self):
        self.assertEqual(publish("branch", "feature"), [])


class WorkflowTests(unittest.TestCase):
    def load(self, name):
        return yaml.safe_load((WORKFLOWS / name).read_text())

    def test_both_images_build_on_main_and_tags_and_queue(self):
        for name in ("container.yml", "laya-container.yml"):
            with self.subTest(name):
                workflow = self.load(name)
                self.assertEqual(workflow[True]["push"], {"branches": ["main"], "tags": ["**"]})
                self.assertNotIn("workflow_dispatch", workflow[True])
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                self.assertFalse(workflow["concurrency"]["cancel-in-progress"])
                self.assertIn("${{ github.ref }}", workflow["concurrency"]["group"])
                publish = workflow["jobs"]["publish"]
                self.assertEqual(publish["permissions"], {"contents": "read", "packages": "write"})

    def test_no_promotion_workflows_remain(self):
        self.assertFalse((WORKFLOWS / "promote-release.yml").exists())
        self.assertFalse((WORKFLOWS / "release-tag.yml").exists())
        self.assertNotIn("PUBLISH_MODE", SCRIPT.read_text())

    def test_ci_streams_the_workflow_files_these_tests_read(self):
        script = SCRIPT.read_text()
        archive = script[script.index("tar "):script.index("docker run -i")]
        self.assertRegex(archive, r"\s\.github/workflows\s", "the whole directory, not one file")


if __name__ == "__main__":
    unittest.main()
