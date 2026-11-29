import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import guidance_target
from cursor_pr.config import project_from


class GuidanceTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def forge(self, provider):
        if provider == "github":
            return project_from(dict(provider=provider, url="https://github.com/acme/app", checkout=str(self.root),
                                     requester_ids=[7]))
        return SimpleNamespace(provider="gitlab", url="https://gitlab.com/acme/app", slug="acme/app",
                               checkout=str(self.root))

    def test_forge_changes_need_the_default_branch_the_forge_reports(self):
        project = self.forge("github")
        change = SimpleNamespace(base_ref="main")
        args = SimpleNamespace(change="acme/app#3", forge_project=project, ci=False, base=None)
        for default, base_ref, want in (("main", "main", None),
                                        ("main", "release", guidance_target.NOT_DEFAULT),
                                        (None, "main", guidance_target.UNKNOWN),
                                        ("main", "", guidance_target.UNKNOWN)):
            with self.subTest(default=default, base_ref=base_ref), \
                 patch.object(guidance_target, "forge_default_branch", return_value=default):
                change.base_ref = base_ref
                self.assertEqual(guidance_target.withheld(args, change, self.root), want)

    def test_the_forge_is_asked_with_the_reviewer_credential_and_any_failure_is_unknown(self):
        calls = []

        def get(url, **options):
            calls.append((url, options["headers"]))
            return httpx.Response(200, json={"default_branch": "trunk"}, request=httpx.Request("GET", url))

        with patch.object(guidance_target, "reviewer_token", return_value="secret"), \
             patch.object(guidance_target.httpx, "get", side_effect=get):
            self.assertEqual(guidance_target.forge_default_branch(self.forge("github")), "trunk")
            with patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}):
                self.assertEqual(guidance_target.forge_default_branch(self.forge("gitlab")), "trunk")
            with patch.dict(os.environ, {"GITLAB_API_BASE": "https://elsewhere.example/api/v4"}):
                self.assertIsNone(guidance_target.forge_default_branch(self.forge("gitlab")))
        self.assertEqual(calls, [("https://api.github.com/repos/acme/app",
                                  {"Authorization": "Bearer secret", "Accept": "application/vnd.github+json"}),
                                 ("https://gitlab.com/api/v4/projects/acme%2Fapp", {"PRIVATE-TOKEN": "secret"})])
        failures = (httpx.ConnectError("down"), OSError("no token"),
                    httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/repos/acme/app")),
                    httpx.Response(200, json={"default_branch": 7},
                                   request=httpx.Request("GET", "https://api.github.com/repos/acme/app")))
        for failure in failures:
            effect = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
            with self.subTest(failure=failure), patch.object(guidance_target, "reviewer_token", return_value="t"), \
                 patch.object(guidance_target.httpx, "get", **effect):
                self.assertIsNone(guidance_target.forge_default_branch(self.forge("github")))

    def test_ci_reviews_use_the_branches_the_ci_system_reports(self):
        event = self.root / "event.json"
        event.write_text(json.dumps({"pull_request": {"base": {"ref": "main", "repo": {"default_branch": "main"}}}}))
        args = SimpleNamespace(change=None, ci=True, base=None)
        github = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event)}
        with patch.dict(os.environ, github, clear=True):
            self.assertIsNone(guidance_target.withheld(args, None, self.root))
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "release",
                  "CI_DEFAULT_BRANCH": "main"}
        with patch.dict(os.environ, gitlab, clear=True):
            self.assertEqual(guidance_target.withheld(args, None, self.root), guidance_target.NOT_DEFAULT)
        with patch.dict(os.environ, {"CI_PIPELINE_SOURCE": "merge_request_event"}, clear=True):
            self.assertEqual(guidance_target.withheld(args, None, self.root), guidance_target.UNKNOWN)

    def test_local_reviews_use_origin_head(self):
        def git(*args):
            subprocess.check_call(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                  cwd=self.root, stdout=subprocess.DEVNULL)

        git("init", "-qb", "main")
        git("commit", "-q", "--allow-empty", "-m", "start")
        args = SimpleNamespace(change=None, ci=False, base="main")
        self.assertEqual(guidance_target.withheld(args, None, self.root), guidance_target.UNKNOWN)
        git("update-ref", "refs/remotes/origin/main", "main")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        for base, want in (("main", None), ("origin/main", None), ("refs/heads/main", None),
                           ("release", guidance_target.NOT_DEFAULT), ("HEAD~0", guidance_target.NOT_DEFAULT)):
            with self.subTest(base=base):
                args.base = base
                self.assertEqual(guidance_target.withheld(args, None, self.root), want)


if __name__ == "__main__":
    unittest.main()
