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


def with_path(values):
    """A cleared environment still needs PATH: Git may live outside os.defpath, as in the image."""
    return {**values, **({"PATH": os.environ["PATH"]} if "PATH" in os.environ else {})}


class WithPathTests(unittest.TestCase):
    def test_path_is_kept_only_when_it_is_set(self):
        with patch.dict(os.environ, {"PATH": "/opt/git/bin"}):
            self.assertEqual(with_path({"A": "1"}), {"A": "1", "PATH": "/opt/git/bin"})
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(with_path({"A": "1"}), {"A": "1"})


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
        repo = {"full_name": "acme/app", "default_branch": "main"}
        event.write_text(json.dumps({"pull_request": {"base": {"ref": "main", "repo": repo, "sha": "a" * 40},
                                                      "head": {"repo": {"full_name": "acme/app"}}}}))
        args = SimpleNamespace(change=None, ci=True, base=None)
        github = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event)}
        with patch.dict(os.environ, with_path(github), clear=True):
            self.assertIsNone(guidance_target.withheld(args, SimpleNamespace(base="a" * 40), self.root))
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "release",
                  "CI_DEFAULT_BRANCH": "main", "CI_PROJECT_ID": "5", "CI_MERGE_REQUEST_PROJECT_ID": "5",
                  "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "5"}
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base="b" * 40), self.root),
                             guidance_target.NOT_DEFAULT)
        with patch.dict(os.environ, with_path({"CI_PIPELINE_SOURCE": "merge_request_event"}), clear=True):
            self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base="b" * 40), self.root),
                             guidance_target.UNKNOWN)

    def test_a_pipeline_across_projects_trusts_no_default_branch(self):
        args = SimpleNamespace(change=None, ci=True, base=None)
        # A fork's pipeline reports the fork's default branch, which may equal the targeted upstream branch.
        fork = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "release",
                "CI_DEFAULT_BRANCH": "release", "CI_PROJECT_ID": "9", "CI_MERGE_REQUEST_PROJECT_ID": "5",
                "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "9"}
        with patch.dict(os.environ, with_path(fork), clear=True):
            self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base="b" * 40), self.root),
                             guidance_target.UNKNOWN)
        event = self.root / "fork.json"
        event.write_text(json.dumps({"pull_request": {
            "base": {"ref": "main", "repo": {"full_name": "acme/app", "default_branch": "main"}},
            "head": {"repo": {"full_name": "someone/app"}}}}))
        github = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event)}
        with patch.dict(os.environ, with_path(github), clear=True):
            self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base="b" * 40), self.root),
                             guidance_target.UNKNOWN)

    def test_a_commit_merged_in_through_a_second_parent_is_not_the_default_branch(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=self.root, text=True).strip()

        git("init", "-qb", "main")
        git("commit", "-q", "--allow-empty", "-m", "start")
        git("switch", "-qc", "side")
        git("commit", "-q", "--allow-empty", "-m", "side rules")
        side = git("rev-parse", "HEAD")
        git("switch", "-q", "main")
        git("commit", "-q", "--allow-empty", "-m", "main work")
        git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        main = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", main)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        args = SimpleNamespace(change=None, ci=False, base="side")
        self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=side), self.root),
                         guidance_target.NOT_DEFAULT)
        self.assertIsNone(guidance_target.withheld(args, SimpleNamespace(base=git("rev-parse", "HEAD^1")),
                                                   self.root))
        # GitLab CI compares against a merge base; one reached through a second parent is refused too.
        ci = SimpleNamespace(change=None, ci=True, base=None)
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
                  "CI_DEFAULT_BRANCH": "main", "CI_PROJECT_ID": "5", "CI_MERGE_REQUEST_PROJECT_ID": "5",
                  "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "5", "CI_MERGE_REQUEST_TARGET_BRANCH_SHA": main}
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=side), self.root),
                             guidance_target.NOT_DEFAULT)
            self.assertIsNone(guidance_target.withheld(ci, SimpleNamespace(base=git("rev-parse", "HEAD^1")),
                                                       self.root))
        gitlab.pop("CI_MERGE_REQUEST_TARGET_BRANCH_SHA")
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            # Without a reported tip and without an origin remote to ask, the target tip is unknown.
            self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=side), self.root),
                             guidance_target.UNKNOWN)
        # A tip that is not a commit ID never reaches Git, where an option such as --all would widen the check.
        gitlab["CI_MERGE_REQUEST_TARGET_BRANCH_SHA"] = "--all"
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=side), self.root),
                             guidance_target.UNKNOWN)
        # History too long to list, or a listing that fails, is unknown rather than another branch.
        start = git("rev-list", "--max-parents=0", "HEAD")
        with patch.object(guidance_target, "FIRST_PARENT_LIMIT", 1):
            self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=start), self.root),
                             guidance_target.UNKNOWN)
        self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=side), self.root.parent),
                         guidance_target.UNKNOWN)

    def test_local_reviews_need_a_base_on_the_history_origin_head_names(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=self.root, text=True).strip()

        git("init", "-qb", "main")
        git("commit", "-q", "--allow-empty", "-m", "start")
        main = git("rev-parse", "HEAD")
        args = SimpleNamespace(change=None, ci=False, base="main")
        self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=main), self.root), guidance_target.UNKNOWN)
        git("update-ref", "refs/remotes/origin/main", "main")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertIsNone(guidance_target.withheld(args, SimpleNamespace(base=main), self.root))
        # A base behind origin/HEAD, as after a fetch, is still on the default branch.
        git("commit", "-q", "--allow-empty", "-m", "fetched")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertIsNone(guidance_target.withheld(args, SimpleNamespace(base=main), self.root))
        # A local main with commits that never reached origin is not the default branch.
        git("commit", "-q", "--allow-empty", "-m", "local only")
        ahead = git("rev-parse", "HEAD")
        self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=ahead), self.root),
                         guidance_target.NOT_DEFAULT)

    def test_a_github_project_on_another_host_never_sends_its_token_to_github_com(self):
        project = SimpleNamespace(provider="github", url="https://ghe.example/acme/app", slug="acme/app",
                                  checkout=str(self.root))
        with patch.object(guidance_target, "reviewer_token", return_value="secret") as token, \
             patch.object(guidance_target.httpx, "get") as get:
            self.assertIsNone(guidance_target.forge_default_branch(project))
        token.assert_not_called()
        get.assert_not_called()

    def test_any_credential_failure_withholds_guidance(self):
        for failure in (subprocess.CalledProcessError(1, ["x"]), KeyError("token"), RuntimeError("helper")):
            with self.subTest(failure=failure), patch.object(guidance_target, "reviewer_token", side_effect=failure):
                self.assertIsNone(guidance_target.forge_default_branch(self.forge("github")))

    def test_a_base_beyond_a_shallow_history_is_unknown(self):
        source = self.root / "source"
        source.mkdir()

        def git(cwd, *args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=cwd, text=True).strip()

        git(source, "init", "-qb", "main")
        for message in ("one", "two", "three"):
            git(source, "commit", "-q", "--allow-empty", "-m", message)
        first = git(source, "rev-list", "--max-parents=0", "HEAD")
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "-q", "--depth=1", f"file://{source}", str(clone)])
        args = SimpleNamespace(change=None, ci=False, base="main")
        self.assertEqual(guidance_target.withheld(args, SimpleNamespace(base=first), clone),
                         guidance_target.UNKNOWN)


    def test_a_detached_gitlab_pipeline_asks_the_project_remote_for_the_target_tip(self):
        source = self.root / "source"
        source.mkdir()

        def git(cwd, *args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=cwd, text=True).strip()

        git(source, "init", "-qb", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "start")
        git(source, "switch", "-qc", "side")
        git(source, "commit", "-q", "--allow-empty", "-m", "side rules")
        side = git(source, "rev-parse", "HEAD")
        git(source, "switch", "-q", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "main work")
        on_main = git(source, "rev-parse", "HEAD")
        git(source, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "-q", f"file://{source}", str(clone)])
        ci = SimpleNamespace(change=None, ci=True, base=None)
        # A detached merge request pipeline: no target tip in the environment.
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
                  "CI_DEFAULT_BRANCH": "main", "CI_PROJECT_ID": "5", "CI_MERGE_REQUEST_PROJECT_ID": "5",
                  "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "5", "PATH": os.environ["PATH"],
                  "CI_PROJECT_URL": f"file://{source}"}
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            self.assertIsNone(guidance_target.withheld(ci, SimpleNamespace(base=on_main), clone))
            self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=side), clone),
                             guidance_target.NOT_DEFAULT)
            # A tip the remote reports but the clone lacks is fetched before the check.
            git(source, "commit", "-q", "--allow-empty", "-m", "after the clone")
            self.assertIsNone(guidance_target.withheld(ci, SimpleNamespace(base=on_main), clone))
            # A remote that cannot be asked gives no tip, even though the tracking ref holds the base. The
            # origin still matches the CI project, so it is the failed ls-remote that decides.
            gone = f"file://{self.root / 'gone'}"
            git(clone, "remote", "set-url", "origin", gone)
            self.assertEqual(git(clone, "merge-base", "--is-ancestor", on_main, "refs/remotes/origin/main"), "")
            with patch.dict(os.environ, {"CI_PROJECT_URL": gone}):
                self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))
                self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=on_main), clone),
                                 guidance_target.UNKNOWN)
            git(clone, "remote", "set-url", "origin", f"file://{source}")
            # Only the name check can refuse these: the clone has a working origin and a main branch.
            self.assertIsNotNone(guidance_target.ci_target_tip(clone, "main"))
            run, asked = guidance_target.git_output, []

            def recorded(root, *args, **options):
                asked.append(args)
                return run(root, *args, **options)

            for name in ("--upload-pack=x", "@{-1}", "a..b"):
                with self.subTest(name=name), patch.object(guidance_target, "git_output", side_effect=recorded):
                    asked.clear()
                    self.assertIsNone(guidance_target.ci_target_tip(clone, name))
                    self.assertFalse(any("ls-remote" in args for args in asked), asked)
            # Only a GitLab merge request pipeline asks the remote, even with a working origin.
            with patch.dict(os.environ, with_path({"PATH": os.environ["PATH"]}), clear=True), \
                 patch.object(guidance_target, "git_output", side_effect=recorded):
                asked.clear()
                self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))
                self.assertEqual(asked, [])
            # The fetch fills in objects only: the runner's tracking ref and tags stay where the runner left them,
            # even with tag pruning configured.
            tracked = git(clone, "rev-parse", "refs/remotes/origin/main")
            git(clone, "tag", "runner-tag", "HEAD")
            git(clone, "config", "fetch.prune", "true")
            git(clone, "config", "fetch.pruneTags", "true")
            git(source, "commit", "-q", "--allow-empty", "-m", "moved again")
            self.assertEqual(guidance_target.ci_target_tip(clone, "main"), git(source, "rev-parse", "HEAD"))
            self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), tracked)
            self.assertEqual(git(clone, "tag", "--list", "runner-tag"), "runner-tag")
            # A checkout without an origin remote never reads a path named origin from the head's tree.
            git(clone, "remote", "remove", "origin")
            git(clone, "update-ref", "refs/remotes/origin/main", on_main)
            self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))

    def test_a_remote_tip_that_cannot_be_had_locally_never_falls_back_to_an_older_ref(self):
        source = self.root / "source"
        source.mkdir()

        def git(cwd, *args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=cwd, text=True).strip()

        git(source, "init", "-qb", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "start")
        git(source, "commit", "-q", "--allow-empty", "-m", "rules later removed by a force-push")
        dropped = git(source, "rev-parse", "HEAD")
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "-q", f"file://{source}", str(clone)])
        # The default branch is force-pushed off that commit; the clone's tracking ref still has it.
        git(source, "reset", "-q", "--hard", "HEAD~1")
        git(source, "commit", "-q", "--allow-empty", "-m", "rewritten main")
        ci = SimpleNamespace(change=None, ci=True, base=None)
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
                  "CI_DEFAULT_BRANCH": "main", "CI_PROJECT_ID": "5", "CI_MERGE_REQUEST_PROJECT_ID": "5",
                  "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "5", "PATH": os.environ["PATH"],
                  "CI_PROJECT_URL": f"file://{source}"}
        run = guidance_target.git_output

        def no_fetch(root, *args, **options):
            return None if "fetch" in args else run(root, *args, **options)

        # As in a shallow checkout or a failed transfer, the new tip cannot be fetched.
        with patch.dict(os.environ, with_path(gitlab), clear=True), patch.object(guidance_target, "git_output", side_effect=no_fetch):
            self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))
            self.assertEqual(guidance_target.withheld(ci, SimpleNamespace(base=dropped), clone),
                             guidance_target.UNKNOWN)
        # A remote with no such branch is an answer too: a leftover tracking ref for it is not used.
        git(clone, "update-ref", "refs/remotes/origin/gone", dropped)
        with patch.dict(os.environ, with_path(gitlab), clear=True):
            self.assertIsNone(guidance_target.ci_target_tip(clone, "gone"))

    def test_an_origin_that_is_not_the_ci_project_supplies_no_tip(self):
        source = self.root / "source"
        source.mkdir()

        def git(cwd, *args):
            return subprocess.check_output(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                                           cwd=cwd, text=True).strip()

        git(source, "init", "-qb", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "start")
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "-q", f"file://{source}", str(clone)])
        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "PATH": os.environ["PATH"]}
        # A mirror or another project behind origin: its branch tip is never trusted.
        for project in ("file:///elsewhere/mirror", "", "not a url"):
            with self.subTest(project=project), patch.dict(os.environ,
                                                           with_path(dict(gitlab, CI_PROJECT_URL=project)), clear=True):
                self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))
        with patch.dict(os.environ, with_path(dict(gitlab, CI_REPOSITORY_URL=f"file://{source}.git/")), clear=True):
            self.assertEqual(guidance_target.ci_target_tip(clone, "main"), git(source, "rev-parse", "HEAD"))
        # The URL Git contacts decides, not the configured text: an insteadOf rewrite to a mirror is refused.
        mirror = self.root / "mirror"
        subprocess.check_call(["git", "clone", "-q", "--bare", f"file://{source}", str(mirror)])
        git(clone, "config", f"url.file://{mirror}.insteadOf", f"file://{source}")
        with patch.dict(os.environ, with_path(dict(gitlab, CI_PROJECT_URL=f"file://{source}")), clear=True):
            self.assertIsNone(guidance_target.ci_target_tip(clone, "main"))

    def test_project_addresses_ignore_credentials_port_case_and_git_suffix(self):
        same = guidance_target.project_address("https://gitlab.example/group/app")
        for url in ("https://gitlab-ci-token:secret@GitLab.Example/group/app.git",
                    "https://gitlab.example/group/app/", "https://gitlab.example:443/group/app.git"):
            with self.subTest(url=url):
                self.assertEqual(guidance_target.project_address(url), same)
        for url in ("https://gitlab.example/group/other", "https://other.example/group/app",
                    "git@gitlab.example:group/app.git", "https://gitlab.example/",
                    "http://gitlab.example/group/app", "https://gitlab.example:8443/group/app"):
            with self.subTest(url=url):
                self.assertNotEqual(guidance_target.project_address(url), same)

    def test_the_remote_is_asked_and_fetched_without_following_redirects(self):
        commit = "a" * 40
        asked = []

        def stub_git(root, *args, **options):
            # A remote that names a tip this checkout lacks, so both the listing and the fetch run.
            asked.append(args)
            if "check-ref-format" in args:
                return "main\n"
            if "get-url" in args:
                return "https://gitlab-ci-token:secret@gitlab.example/group/app.git\n"
            if "ls-remote" in args:
                return f"{commit}\trefs/heads/main\n"
            return None

        gitlab = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_PROJECT_URL": "https://gitlab.example/group/app",
                  "PATH": os.environ["PATH"]}
        with patch.dict(os.environ, with_path(gitlab), clear=True), \
             patch.object(guidance_target, "git_output", side_effect=stub_git), \
             patch.object(guidance_target, "shallow", return_value=False):
            self.assertIsNone(guidance_target.ci_target_tip(self.root, "main"))
        remote = [args for args in asked if "ls-remote" in args or "fetch" in args]
        self.assertEqual({next(arg for arg in args if arg in ("ls-remote", "fetch")) for args in remote},
                         {"ls-remote", "fetch"})
        for args in remote:
            with self.subTest(command=args):
                for setting in ("http.followRedirects=false",
                                "http.https://gitlab-ci-token@gitlab.example/group/app.git.followRedirects=false",
                                "http.https://gitlab.example/group/app.git.followRedirects=false"):
                    self.assertIn(setting, args)
                    self.assertEqual(args[args.index(setting) - 1], "-c")
                self.assertFalse(any("secret" in arg for arg in args))

    def test_the_redirect_options_outrank_a_setting_scoped_to_the_project_url(self):
        subprocess.check_call(["git", "init", "-q", str(self.root)])
        contacted = "https://gitlab-ci-token:secret@gitlab.example/group/app.git"
        options = guidance_target.redirect_options(contacted)
        self.assertFalse(any("secret" in option for option in options))
        # Runner settings that would allow redirects for the host, the .git URL, or the URL with its user.
        for key in ("http.https://gitlab.example.followRedirects", "http.https://gitlab.example/group/app.git.followRedirects",
                    "http.https://gitlab-ci-token@gitlab.example/group/app.git.followRedirects"):
            with self.subTest(key=key):
                subprocess.check_call(["git", "-C", str(self.root), "config", key, "true"])
                effective = subprocess.check_output(
                    ["git", "-C", str(self.root), *options, "config", "--get-urlmatch", "http.followRedirects",
                     "https://gitlab-ci-token@gitlab.example/group/app.git"], text=True).strip()
                self.assertEqual(effective, "false")
        ipv6 = guidance_target.redirect_options("https://[fd00::1]:8443/group/app.git")
        self.assertIn("http.https://[fd00::1]:8443/group/app.git.followRedirects=false", ipv6)

if __name__ == "__main__":
    unittest.main()
