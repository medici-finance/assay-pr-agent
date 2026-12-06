from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
from dataclasses import replace
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cursor_pr import automatic, cli, engine, source
from cursor_pr.config import AutoReview, load_config, project_from
from cursor_pr.discovery import automatic_head, discover_automatic, poll_project
from cursor_pr.poll import Jobs, cycle, run_automatic, run_review
from cursor_pr.source import ReviewError, automatic_git_change, automatic_snapshot
from cursor_pr.sync import scan_checkout, target_checkout

from cursor_pr.auto_preferences import pause_line as auto_preferences_pause_line

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seams  # noqa: E402  (a helper beside the tests)
import trusted_env  # noqa: E402  (a helper beside the tests)


HEAD = "a" * 40
NEXT = "b" * 40


class AutomaticReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        trusted_env.isolate(self, temp.name)
        self.row = dict(provider="github", url="https://github.com/acme/api", checkout=temp.name,
                        requester_ids=[9], auto_review=dict(mode="on-push", contributors=[7], target_branches=["main"]))
        self.project = project_from(self.row)
        self.jobs = Jobs(self.state)
        self.since = {self.project.key: self.jobs.activated(self.project.key)}

    def detail(self, project=None, **changes):
        project = project or self.project
        detail = dict(headSha=HEAD, baseRef="main", state="open" if project.provider == "github" else "opened",
                      url=project.change_url(3), draft=False, authorId=7, sourceRepoId=31, targetRepoId=31)
        return detail | changes

    def test_config_defaults_validates_and_reads_saved_policy(self):
        self.assertEqual(project_from({k: v for k, v in self.row.items() if k != "auto_review"}).auto_review,
                         AutoReview())
        for invalid in (None, [], {"mode": "always"}, {"mode": "on-push"}, {"contribute": [7]},
                        {"contributors": [True]}, {"target_branches": [" "]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                project_from(self.row | {"auto_review": invalid})
        # Migration from a legacy roster retains optional fields.
        with patch.dict(os.environ, {}, clear=True):
            (self.state / "hooks.json").write_text(json.dumps({"projects": [self.row]}))
            self.assertEqual(load_config(self.state), {self.project.key: self.project})
            (self.state / "hooks.json").unlink()
            self.assertEqual(load_config(self.state), {self.project.key: self.project})

    def test_an_invalid_auto_review_value_is_named_for_what_it_must_be(self):
        # Every field is optional, so the message names the shape and the allowed keys, not required ones.
        for invalid in (None, [], {"contribute": [7]}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                    ValueError, r"^auto_review must be an object with only mode, contributors, target_branches and scope$"):
                project_from(self.row | {"auto_review": invalid})

    def test_policy_denies_forks_drafts_unknown_metadata_and_other_repositories(self):
        gitlab = project_from(self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api"))
        for project in (self.project, gitlab):
            with patch("cursor_pr.discovery.run_forge", return_value=self.detail(project)) as forge:
                self.assertEqual(automatic_head(project, 3), HEAD)
                forge.assert_called_once_with("automatic-review-context", project, numbers=[3], timeout=5)
                for denied in (dict(draft=True), dict(draft=None), dict(authorId=11), dict(sourceRepoId=32),
                               dict(sourceRepoId=None), dict(baseRef="test"), dict(state="closed"),
                               dict(headSha="unknown"), dict(url="https://other.invalid/change/3")):
                    with self.subTest(provider=project.provider, denied=denied):
                        forge.return_value = self.detail(project, **denied)
                        self.assertIsNone(automatic_head(project, 3))
        with patch("cursor_pr.discovery.run_forge") as forge:
            self.assertIsNone(automatic_head(replace(self.project, auto_review=AutoReview()), 3))
            forge.assert_not_called()

    def test_a_trusted_list_narrows_the_contributors_and_fills_them_when_the_project_lists_none(self):
        unlisted = project_from(self.row | {"auto_review": dict(mode="on-push", target_branches=["main"])})
        self.assertIsNone(unlisted.auto_review.contributors)
        # With no trusted list, the project's own contributors decide, and a project without them reviews nobody.
        with patch.dict(os.environ), patch("cursor_pr.trusted.DEFAULT_FILE", self.state / "absent"):
            os.environ.pop("REVIEW_TRUSTED_SUBMITTERS", None)
            os.environ.pop("REVIEW_TRUSTED_FILE", None)
            self.assertTrue(source.eligible_automatic_context(self.project, 3, self.detail()))
            self.assertFalse(source.eligible_automatic_context(unlisted, 3, self.detail()))
        gitlab = project_from(self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api"))
        # An explicit contributors list is narrowed by the entries of its own host only.
        self_hosted = project_from(self.row | dict(provider="gitlab", url="https://gitlab.example.com:8443/acme/api"))
        prefixed = project_from(self.row | dict(provider="gitlab", url="https://gitlab.example.com/gitlab/acme/api",
                                                gitlab_base="https://gitlab.example.com/gitlab"))
        cases = [
            ("alice:7@github.com", self.project, True),
            ("bob:8@github.com", self.project, False),         # listed contributor, not trusted
            ("alice:7@gitlab.com", self.project, False),       # trusted on the other forge only
            ("alice:7@github.com", gitlab, False),
            ("alice:7@gitlab.com", gitlab, True),
            ("alice:7@github.com,bob:8@github.com", unlisted, True),
            ("bob:8@github.com", unlisted, False),
            ("alice:7@github.com,broken", self.project, False),  # a malformed list trusts nobody
            ("github:alice:7", self.project, False),  # a forge name, not a host: the list is refused
            # The same ID on another GitLab host is another account.
            ("alice:7@gitlab.example.com", gitlab, False),
            ("alice:7@gitlab.example.com", self_hosted, False),  # same host, another port
            ("alice:7@gitlab.example.com:8443", self_hosted, True),
            ("alice:7@gitlab.example.com:8443", prefixed, False),
            ("alice:7@gitlab.example.com", prefixed, False),  # same host, another path prefix
            ("alice:7@gitlab.example.com/gitlab", prefixed, True),
            ("alice:7@gitlab.com", self_hosted, False),
            ("", self.project, False),
        ]
        for value, project, eligible in cases:
            with self.subTest(value=value, provider=project.provider), \
                    patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": value}), patch("cursor_pr.trusted._reported", {"last": None}):
                with self.assertLogs("cursor_pr.trusted", "ERROR") if value in ("", "alice:7@github.com,broken", "github:alice:7") else nullcontext():
                    self.assertIs(bool(source.eligible_automatic_context(project, 3, self.detail(project))), eligible)
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "alice:7@github.com"}):
            self.assertEqual(project_from(self.row | {"auto_review": dict(
                mode="on-push", contributors=[7, 8], target_branches=["main"])}).auto_review.contributors, {7, 8})
            with self.assertRaisesRegex(ValueError, "contributors"):
                project_from(self.row | {"auto_review": dict(mode="on-push", contributors=None, target_branches=["main"])})
            # An explicit empty list is still refused: it would review nobody.
            with self.assertRaisesRegex(ValueError, "contributors"):
                project_from(self.row | {"auto_review": dict(mode="on-push", contributors=[], target_branches=["main"])})

    def without_list(self):
        stack = patch.dict(os.environ)
        stack.start()
        self.addCleanup(stack.stop)
        default = patch("cursor_pr.trusted.DEFAULT_FILE", self.state / "absent")
        default.start()
        self.addCleanup(default.stop)
        os.environ.pop("REVIEW_TRUSTED_SUBMITTERS", None)
        os.environ.pop("REVIEW_TRUSTED_FILE", None)
        paused = patch("cursor_pr.trusted._paused", {})
        paused.start()
        self.addCleanup(paused.stop)

    def test_an_automatic_project_that_would_review_nobody_is_paused_and_said_so(self):
        from cursor_pr import trusted
        self.without_list()
        unlisted = project_from(self.row | {"auto_review": dict(mode="on-push", target_branches=["main"])})
        gitlab = project_from(self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api",
                                              auto_review=dict(mode="on-push", target_branches=["main"])))
        manual = project_from(self.row | {"auto_review": dict(mode="manual", target_branches=["main"])})
        self.assertEqual(trusted.pause(unlisted), "no-list")
        self.assertIsNone(trusted.pause(self.project))  # its own contributors, no list: as before
        self.assertIsNone(trusted.pause(manual))
        # The last github.com entry is removed: that project pauses, the GitLab one keeps reviewing.
        os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "alice:7@gitlab.com"
        self.assertEqual(trusted.pause(unlisted), "no-entry")
        self.assertIsNone(trusted.pause(gitlab))
        self.assertTrue(source.eligible_automatic_context(gitlab, 3, self.detail(gitlab)))
        self.assertFalse(source.eligible_automatic_context(unlisted, 3, self.detail(unlisted)))
        # Contributors listed, but the list has nobody for this forge: the forge is what to fix.
        self.assertEqual(trusted.pause(self.project), "no-entry")
        os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "alice:7@gitlab.com,bob:8@github.com"
        self.assertEqual(trusted.pause(self.project), "no-contributor")
        os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "alice:7@gitlab.com"
        os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "broken"
        with patch("cursor_pr.trusted._reported", {"last": None}), self.assertLogs("cursor_pr.trusted", "ERROR"):
            self.assertEqual(trusted.pause(unlisted), "unusable")
        # One warning per paused project, again on a new reason or an hour later, and one on resuming.
        os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "alice:7@gitlab.com"
        projects = {unlisted.key: unlisted, gitlab.key: gitlab}
        with self.assertLogs("cursor_pr.trusted", "WARNING") as logs:
            trusted.warn_paused(projects, now=0)
            trusted.warn_paused(projects, now=10)
            trusted.warn_paused(projects, now=10 + trusted.PAUSE_LOG_SECONDS)
            os.environ["REVIEW_TRUSTED_SUBMITTERS"] = "alice:7@gitlab.com,bob:8@github.com"
            trusted.warn_paused(projects, now=20 + trusted.PAUSE_LOG_SECONDS)
        self.assertEqual(len(logs.output), 3, logs.output)
        self.assertIn("github.com/acme/api are paused: the trusted list has no entry for this project's forge "
                      "(github.com); manual reviews still work", logs.output[0])
        self.assertIn("resumed", logs.output[2])

    def test_the_poller_starts_with_a_paused_project(self):
        from cursor_pr import poll
        self.without_list()
        row = self.row | {"auto_review": dict(mode="on-push", target_branches=["main"])}

        class Started(Exception):
            pass

        import logging
        root = logging.getLogger()
        before = (root.level, list(root.handlers))
        with patch.dict(os.environ, {"REVIEW_PROJECTS": json.dumps([row]), "REVIEW_STATE_DIR": str(self.state)}), \
                patch("sys.argv", ["cursor-review-poll"]), \
                patch("cursor_pr.poll.load_config", return_value={"p": project_from(row)}), \
                patch("cursor_pr.poll.providers.cursor_account", return_value=nullcontext()), \
                patch("cursor_pr.poll.forge_credentials", return_value=nullcontext()), \
                patch("cursor_pr.poll.check_security_budget"), patch("cursor_pr.poll.Jobs", side_effect=Started), \
                patch("cursor_pr.poll.logging.basicConfig") as configured, \
                self.assertLogs("cursor_pr.trusted", "WARNING") as logs, self.assertRaises(Started):
            poll.main()
        self.assertIn("are paused: the project lists no contributors and no trusted list is configured", logs.output[0])
        # The poller's own logging set-up is not run in the test process, where it would print every
        # later test's INFO lines (each HTTP request to the fake servers) for the rest of the run.
        configured.assert_called_once()
        self.assertEqual((root.level, list(root.handlers)), before)

    def test_the_fake_servers_requests_are_not_logged(self):
        # Every test's HTTP requests to the fake servers would otherwise print once INFO logging is on.
        import logging
        for name in ("httpx", "httpcore"):
            # Their own level, not the effective one: the root logger is at WARNING until something
            # (the poller) configures it at INFO.
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING, name)

    def test_status_reads_the_list_once(self):
        from cursor_pr import poll, trusted
        unlisted = project_from(self.row | {"auto_review": dict(mode="on-push", target_branches=["main"])})
        reads = []
        real = trusted.source

        def counted(environ=None):
            reads.append(environ)
            return real(environ)

        jobs = SimpleNamespace(auto_preference=lambda project, number: None, auto_mode=lambda project, number: "manual")
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "alice:7@gitlab.com"}), \
                patch("cursor_pr.trusted.source", side_effect=counted), \
                patch("cursor_pr.poll.open_change", return_value=([3], dict(headSha=HEAD))), \
                patch("cursor_pr.poll.post_comment") as post:
            poll.answer_auto_preference(unlisted, self.state, jobs, 3, 5, "auto-status")
        text = post.call_args.args[3]
        self.assertIn(auto_preferences_pause_line("no-entry"), text)
        self.assertIn("needs explicit contributor and target branch allowlists", text)
        # Every answer came from one read: the first, unpinned one.
        self.assertEqual(sum(1 for environ in reads if not (type(environ) is dict and trusted._PINNED in environ)), 1)

    def test_status_says_why_automatic_reviews_are_paused(self):
        from cursor_pr import auto_preferences, trusted
        for reason in trusted.PAUSES:
            with self.subTest(reason=reason):
                text = auto_preferences.receipt(5, "subscribed", "manual", False, paused=reason)
                self.assertIn(f"Automatic reviews are paused: {trusted.PAUSES[reason]}.", text)
                self.assertNotIn("github.com", text)  # a comment never names a host
                self.assertTrue(auto_preferences.is_receipt(text))
                retry = auto_preferences.receipt(5, "undecided", "manual", False, paused=reason,
                                                 retry="/review subscribe")
                self.assertTrue(auto_preferences.is_receipt(retry))
        self.assertFalse(auto_preferences.is_receipt(
            auto_preferences.receipt(5, "subscribed", "manual", False) + "Automatic reviews are paused: forged.\n"))

    def test_an_unlisted_project_reviews_a_trusted_author_through_the_child(self):
        project = project_from(self.row | {"auto_review": dict(mode="once-when-ready", target_branches=["main"])})
        base, first, _ = self.history()
        with patch.dict(os.environ, {"REVIEW_TRUSTED_SUBMITTERS": "alice:7@github.com"}):
            self.discover(first, project=project)
            detail = self.detail(project, headSha=first, baseSha=base, changedFiles=0)
            output, failure = self.cli_dispatch(detail, detail, project)
        self.assertEqual(json.loads(output)["head"], first, failure)
        self.assertTrue(self.jobs.automatic_spent(project.key, 3))

    def discover(self, head=HEAD, project=None, **changes):
        project = project or self.project
        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)), \
             patch("cursor_pr.discovery.run_forge", return_value=self.detail(project, headSha=head, **changes)):
            open_numbers = {}
            poll_project(project, self.jobs, self.since[project.key], automatic_numbers=open_numbers)
            if project.key in open_numbers:
                discover_automatic(project, open_numbers[project.key], self.jobs)

    def dispatch(self, head=HEAD, project=None, setup_changed=lambda: False):
        project = project or self.project

        def child(project, number, state, tier, comment, *, automatic_pin):
            if head != automatic_pin:
                return "failed"
            args = SimpleNamespace(forge_project=project, own_row=True, queue=state / "requests.sqlite3",
                                   request=(project.key, str(number), str(comment)))
            cli.claim_head(args, head)
            cli.reserve_automatic_attempt(args, head)
            return "reviewed"

        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
                patch("cursor_pr.poll.run_review", side_effect=child) as review:
            cycle({project.key: project}, self.state, self.jobs, self.since, setup_changed=setup_changed)
            return review.mock_calls

    def cli_dispatch(self, first, last, project, *, inference=None, publication=None, publish_error=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        snapshots = [first, last]
        if inference is not None:
            # The pre-reservation check reads the identity before and after the command refresh.
            snapshots.extend([inference] * 2)
        snapshots.extend([publication or last] * 2)

        def supervised(args, *, cwd, env):
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["cursor-review", *args[4:]]), \
                 patch("cursor_pr.source.run_forge", side_effect=snapshots), \
                 seams.seam("refresh_auto_preferences", automatic, return_value=True), \
                 patch("cursor_pr.cli.publish", side_effect=publish_error) as summary, \
                 patch("cursor_pr.cli.forge_status.outcome", return_value="skipped") as status, \
                 patch("cursor_pr.cli.inline.outcome", return_value={}) as inline, \
                 redirect_stdout(stdout), redirect_stderr(stderr):
                cli.main()
            self.publication_calls = summary.call_count, status.call_count, inline.call_count
            return stdout.getvalue()

        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
                patch("cursor_pr.poll.supervised", side_effect=supervised):
            cycle({project.key: project}, self.state, self.jobs, self.since)
        return stdout.getvalue(), stderr.getvalue()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.state), *args], text=True).strip()

    def history(self):
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "first")
        first = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "last")
        return base, first, self.git("rev-parse", "HEAD")

    def test_on_push_dedupes_nonconsecutive_heads_and_restarts(self):
        self.discover()
        self.discover()
        calls = self.dispatch()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args, (self.project, 3, self.state, "regular", 0))
        self.assertEqual(calls[0].kwargs, {"automatic_pin": HEAD})
        self.jobs = Jobs(self.state)
        self.discover()
        self.assertEqual(self.dispatch(), [])
        self.discover(NEXT)
        self.assertEqual(self.dispatch(NEXT)[0].kwargs, {"automatic_pin": NEXT})
        self.discover()
        self.assertEqual(self.dispatch(), [])

    def test_once_waits_for_ready_and_dispatches_at_most_once_across_heads(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        self.discover(project=project, draft=True)
        self.assertEqual(self.dispatch(project=project), [])
        self.discover(project=project)
        self.assertEqual(len(self.dispatch(project=project)), 1)
        self.discover(NEXT, project=project)
        self.assertEqual(self.dispatch(NEXT, project=project), [])

    def test_stale_and_disabled_jobs_can_be_rediscovered_without_spending(self):
        base, first, _ = self.history()
        self.discover(first)
        detail = self.detail(headSha=first, baseSha=base, changedFiles=0)
        _, failure = self.cli_dispatch(detail, detail | {"draft": True}, self.project)
        self.assertIn("eligibility or source head changed", failure)
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        self.discover(NEXT)
        disabled = replace(self.project, auto_review=AutoReview())
        self.assertEqual(self.dispatch(None, project=disabled), [])
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        self.discover(NEXT)
        self.assertEqual(self.dispatch(NEXT, setup_changed=Mock(return_value=True)), [])
        self.discover(NEXT)
        self.assertEqual(len(self.dispatch(NEXT)), 1)

    def test_started_dispatch_with_a_reservation_is_not_replayed(self):
        self.discover()
        job = self.jobs.next()
        args = SimpleNamespace(forge_project=self.project, own_row=True,
                               queue=self.state / "requests.sqlite3", request=job)
        cli.claim_head(args, HEAD)
        cli.reserve_automatic_attempt(args, HEAD)
        self.jobs = Jobs(self.state)
        self.discover()
        self.assertIsNone(self.jobs.next())

    def test_interrupted_scan_without_a_reserved_attempt_can_be_retried(self):
        self.discover()
        job = self.jobs.next()
        cli.claim_head(SimpleNamespace(own_row=True, queue=self.jobs.path, request=job), HEAD)
        self.jobs = Jobs(self.state)
        self.discover()
        self.assertEqual(self.jobs.next(), job)

    def test_cli_pins_and_reserves_only_after_same_head_eligibility(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        base, first, last = self.history()
        self.discover(first, project=project)
        detail = self.detail(project, headSha=first, baseSha=base, changedFiles=0)
        _, failure = self.cli_dispatch(detail, detail | {"baseRef": "outside-policy"}, project)
        self.assertIn("eligibility or source head changed", failure)
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        self.discover(last, project=project)
        detail["headSha"] = last
        output, failure = self.cli_dispatch(detail, detail, project)
        self.assertEqual(json.loads(output)["head"], last, failure)
        self.assertTrue(self.jobs.automatic_spent(project.key, 3))

    def test_patch_compares_the_verified_objects_without_resolving_a_movable_target_ref(self):
        base, _, last = self.history()
        (self.state / "change.py").write_text("source = 1\n")
        self.git("add", "change.py")
        self.git("commit", "-qm", "source content")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", last)
        (self.state / "other.py").write_text("wrong_target = 2\n")
        self.git("add", "other.py")
        self.git("commit", "-qm", "unrelated target content")
        self.git("branch", "-f", "main", "HEAD")
        context = self.detail(headSha=head)
        result = automatic_git_change(self.state, self.state, context, base)
        self.assertEqual((result.head, result.base, result.patch_base), (head, base, base))
        self.assertEqual([file.path for file in result.files], ["change.py"])
        self.assertIn("+source = 1", result.files[0].patch)

    def test_file_directory_transition_keeps_descendant_hunks_on_their_own_path(self):
        self.history()
        path = self.state / "config[old]"
        path.write_text("before = 1\n")
        self.git("add", "--", path.name)
        self.git("commit", "-qm", "file")
        base = self.git("rev-parse", "HEAD")
        path.unlink()
        path.mkdir()
        child = path / "option.py"
        child.write_text("after = 1\n")
        self.git("add", "-A", "--", path.name)
        self.git("commit", "-qm", "directory")
        context = self.detail(headSha=self.git("rev-parse", "HEAD"))
        change = automatic_git_change(self.state, self.state, context, base)
        self.assertEqual([(file.path, file.status) for file in change.files],
                         [(path.name, "D"), (f"{path.name}/{child.name}", "A")])
        before, after = change.files
        self.assertIn("-before = 1", before.patch)
        self.assertNotIn("after = 1", before.patch)
        self.assertIn("+after = 1", after.patch)

    def test_gigantic_source_blobs_are_rejected_before_diffing_them(self):
        base, _, _ = self.history()
        (self.state / "oversize.py").write_text("a" * 1024)
        self.git("add", "oversize.py")
        self.git("commit", "-qm", "large file")
        context = self.detail(headSha=self.git("rev-parse", "HEAD"))
        with patch.object(source, "AUTOMATIC_GIT_READ_BYTES", 512), \
             patch.object(source, "command_prefix", wraps=source.command_prefix) as read:
            with self.assertRaisesRegex(ReviewError, "blob exceeded its byte limit"):
                automatic_git_change(self.state, self.state, context, base)
            self.assertFalse(any("--unified=3" in args[0] for args, _ in read.call_args_list))

    def test_patch_reads_are_capped_individually_and_in_total(self):
        self.history()
        paths = [self.state / f"file-{i}.txt" for i in range(4)]
        for path in paths:
            path.write_text("old" * 70 + "\n")
        self.git("add", *(path.name for path in paths))
        self.git("commit", "-qm", "before")
        base = self.git("rev-parse", "HEAD")
        for path in paths:
            path.write_text("new" * 70 + "\n")
        self.git("add", *(path.name for path in paths))
        self.git("commit", "-qm", "after")
        context = self.detail(headSha=self.git("rev-parse", "HEAD"))
        for per_read, total in [(384, 4096), (1024, 1000)]:
            with self.subTest(per_read=per_read, total=total), \
                 patch.object(source, "AUTOMATIC_GIT_READ_BYTES", per_read), \
                 patch.object(source, "AUTOMATIC_GIT_TOTAL_BYTES", total), \
                 patch.object(source, "command_prefix", wraps=source.command_prefix) as read:
                with self.assertRaisesRegex(ReviewError, "patch read exceeded its byte limit"):
                    automatic_git_change(self.state, self.state, context, base)
                self.assertLessEqual(max(args[1] for args, _ in read.call_args_list), per_read + 1)
                if total < per_read:
                    self.assertTrue(any(args[1] < per_read for args, _ in read.call_args_list))

    def test_mutable_attributes_cannot_hide_automatic_text_patches(self):
        self.history()
        script = self.state / "script.py"
        script.write_text("before = 1\n")
        self.git("add", script.name)
        self.git("commit", "-qm", "before")
        base = self.git("rev-parse", "HEAD")
        script.write_text("after = 1\n")
        binary = self.state / "raw.bin"
        binary.write_bytes(b"\0new")
        self.git("add", script.name, binary.name)
        self.git("commit", "-qm", "after")
        head = self.git("rev-parse", "HEAD")
        (self.state / ".git" / "info" / "attributes").write_text("*.py -diff\n")
        self.assertIn("Binary files", self.git("diff", base, head, "--", script.name))
        change = automatic_git_change(self.state, self.state, self.detail(headSha=head), base)
        files = {file.path: file for file in change.files}
        self.assertIn("+after = 1", files[script.name].patch)
        self.assertTrue(files[binary.name].patch_unavailable)
        self.assertFalse(files[binary.name].known_no_text)

    def commit_with_raw_path(self, raw_path, content):
        """Commit a file whose name is raw bytes, through Git's index: some filesystems refuse such names."""
        blob = subprocess.run(["git", "-C", str(self.state), "hash-object", "-w", "--stdin"], input=content,
                              capture_output=True, check=True).stdout.strip()
        subprocess.run([b"git", b"-C", os.fsencode(self.state), b"update-index", b"--add", b"--cacheinfo",
                        b"100644," + blob + b"," + raw_path], check=True)
        self.git("commit", "-qm", "raw path")
        return self.git("rev-parse", "HEAD")

    def test_a_filename_that_is_not_utf8_is_reported_without_blocking_the_other_files(self):
        self.history()
        base = self.git("rev-parse", "HEAD")
        (self.state / "code.py").write_text("changed = 1\n")
        self.git("add", "code.py")
        self.git("commit", "-qm", "add code")
        head = self.commit_with_raw_path(b"caf\xe9.txt", b"text\n")
        change = automatic_git_change(self.state, self.state, self.detail(headSha=head), base)
        files = {file.path: file for file in change.files}
        self.assertEqual(set(files), {"code.py", "caf\\xe9.txt//(not UTF-8)"})
        self.assertIn("+changed = 1", files["code.py"].patch)
        unnamed = files["caf\\xe9.txt//(not UTF-8)"]
        self.assertEqual((unnamed.patch, unnamed.patch_unavailable), ("", True))

    def test_a_non_utf8_name_never_takes_the_name_of_another_file_in_the_change(self):
        # A real file can be called literally "caf\\xe9.txt", backslash included, beside the raw byte name.
        self.history()
        base = self.git("rev-parse", "HEAD")
        self.commit_with_raw_path(b"caf\\xe9.txt", b"literal\n")
        self.commit_with_raw_path(b"a\\b\xe9", b"one\n")
        head = self.commit_with_raw_path(b"caf\xe9.txt", b"raw\n")
        self.commit_with_raw_path(b"a\\xe9", b"two\n")
        head = self.git("rev-parse", "HEAD")
        change = automatic_git_change(self.state, self.state, self.detail(headSha=head), base)
        files = {file.path: file for file in change.files}
        self.assertEqual(len(files), len(change.files), [file.path for file in change.files])
        self.assertIn("+literal", files["caf\\xe9.txt"].patch)
        self.assertTrue(files["caf\\xe9.txt//(not UTF-8)"].patch_unavailable)
        # Escaped backslashes keep two raw names apart that would otherwise print the same.
        self.assertTrue(files["a\\\\b\\xe9//(not UTF-8)"].patch_unavailable)
        self.assertIn("+two", files["a\\xe9"].patch)

    def test_an_automatic_review_with_a_non_utf8_filename_reviews_the_rest_and_reports_partial(self):
        base, _, _ = self.history()
        (self.state / "code.py").write_text("changed = 1\n")
        self.git("add", "code.py")
        self.git("commit", "-qm", "add code")
        head = self.commit_with_raw_path(b"caf\xe9.txt", b"text\n")
        detail = self.detail(headSha=head, baseSha=base)
        self.discover(head)
        with patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as provider:
            output, failure = self.cli_dispatch(detail, detail, self.project, inference=detail)
        report = json.loads(output)
        self.assertEqual((report["state"], report["publication"]), ("partial", "posted-or-already-present"), failure)
        provider.assert_called()
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))

    def test_a_binary_blob_is_binary_even_where_its_changed_hunk_has_no_nul(self):
        # Git calls a file binary for a NUL anywhere in its first 8000 bytes, not only in the changed lines.
        self.history()
        blob = self.state / "data.bin"
        blob.write_bytes(b"\0header\n" + b"line\n" * 200 + b"old\n")
        self.git("add", blob.name)
        self.git("commit", "-qm", "before")
        base = self.git("rev-parse", "HEAD")
        blob.write_bytes(b"\0header\n" + b"line\n" * 200 + b"new\n")
        self.git("add", blob.name)
        self.git("commit", "-qm", "after")
        head = self.git("rev-parse", "HEAD")
        self.assertNotIn("\0", self.git("diff", "--text", base, head, "--", blob.name))
        change = automatic_git_change(self.state, self.state, self.detail(headSha=head), base)
        [changed] = change.files
        self.assertEqual((changed.patch, changed.patch_unavailable, changed.known_no_text), ("", True, False))

    def test_binary_probes_do_not_count_against_the_patch_total(self):
        # Probes keep only whether a NUL appeared, so many changed files fit when their patches do.
        self.history()
        paths = [self.state / f"file-{i}.txt" for i in range(3)]
        for path in paths:
            path.write_text("line\n" * 1200 + "old\n")
        self.git("add", *(path.name for path in paths))
        self.git("commit", "-qm", "before")
        base = self.git("rev-parse", "HEAD")
        for path in paths:
            path.write_text("line\n" * 1200 + "new\n")
        self.git("add", *(path.name for path in paths))
        self.git("commit", "-qm", "after")
        context = self.detail(headSha=self.git("rev-parse", "HEAD"))
        with patch.object(source, "AUTOMATIC_GIT_TOTAL_BYTES", 20000):
            change = automatic_git_change(self.state, self.state, context, base)
        self.assertEqual([("+new" in file.patch) for file in change.files], [True] * 3)

    def test_gitlab_resolves_the_allowed_target_by_exact_branch_api(self):
        row = self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api")
        row["auto_review"] = row["auto_review"] | {"target_branches": ["release/stable"]}
        project = project_from(row)
        context = self.detail(project, baseRef="release/stable")
        branch = Mock()
        branch.json.return_value = {"name": "release/stable", "commit": {"id": NEXT}}
        url = project.change_url(3)
        with patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}), \
             patch("cursor_pr.source.run_forge", return_value=context), \
             patch("cursor_pr.source.reviewer_token", return_value="fixture"), \
             patch("cursor_pr.source.httpx.get", return_value=branch) as read:
            self.assertEqual(automatic_snapshot("acme/api#3", url, project, HEAD), (context, NEXT))
            self.assertEqual(read.call_args.args[0],
                             "https://gitlab.com/api/v4/projects/acme%2Fapi/repository/branches/release%2Fstable")
            self.assertFalse(read.call_args.kwargs["follow_redirects"])
            branch.json.return_value["name"] = "outside-policy"
            with self.assertRaisesRegex(ReviewError, "no immutable revision"):
                automatic_snapshot("acme/api#3", url, project, HEAD)

    def test_gitlab_rechecks_the_mr_after_looking_up_its_target(self):
        project = project_from(self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api"))
        original = self.detail(project)
        target = Mock()
        target.json.return_value = {"name": "main", "commit": {"id": NEXT}}
        url = project.change_url(3)
        for updated in (original | {"draft": True}, original | {"baseRef": "release/stable"}):
            with self.subTest(updated=updated), \
                 patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}), \
                 patch("cursor_pr.source.run_forge", side_effect=[original, updated]) as metadata, \
                 patch("cursor_pr.source.reviewer_token", return_value="fixture"), \
                 patch("cursor_pr.source.httpx.get", return_value=target):
                with self.assertRaisesRegex(ReviewError, "eligibility changed during the target lookup"):
                    automatic_snapshot("acme/api#3", url, project, HEAD)
                self.assertEqual(metadata.call_count, 2)

    def test_each_uncached_pass_rechecks_automatic_policy_before_billing(self):
        context = self.detail()
        project = replace(self.project, monthly_input_tokens=5000)
        self.discover(project=project)
        job = self.jobs.next()
        args = SimpleNamespace(automatic_review_snapshot=(context, NEXT), explain_dropped=False,
                               model=None, cache_dir=self.state / "cache", change="acme/api#3",
                               expected_change_url=context["url"], forge_project=project, expected_head=HEAD,
                               forge_state=self.state, own_row=True, queue=self.jobs.path, request=job)
        cli.claim_head(args, HEAD)
        first, second = {"estimated_input_tokens": 100}, {"estimated_input_tokens": 200}
        with seams.seam("automatic_snapshot", automatic, side_effect=[(context, NEXT), (context, NEXT), (context | {"baseRef": "outside-policy"}, NEXT)]) as refresh, \
             seams.seam("refresh_auto_preferences", automatic, return_value=True), \
             patch.object(cli.monthly_budget, "reserve_project") as reserve, \
             patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as provider:
            result, error = cli.run_pass(first, "first prompt", {}, args, context["url"], cap=3, timeout=120)
            self.assertEqual((result["findings"], error, first["state"]), ([], None, "called"))
            result, error = cli.run_pass(second, "second prompt", {}, args, context["url"], cap=3, timeout=120)
            self.assertIsNone(result)
            self.assertIn("eligibility changed", error)
            self.assertEqual((second["state"], second["model_invocations"]), ("failed", 0))
            self.assertEqual(refresh.call_count, 3)
            reserve.assert_called_once_with(self.state, project, 100)
            provider.assert_called_once()
            self.assertTrue(self.jobs.automatic_spent(project.key, 3))

    def test_refused_automatic_reservation_never_debits_the_monthly_allowance(self):
        context = self.detail()
        project = replace(self.project, monthly_input_tokens=5000)
        self.discover(project=project)
        job = self.jobs.next()
        args = SimpleNamespace(automatic_review_snapshot=(context, NEXT), explain_dropped=False,
                               model=None, cache_dir=self.state / "cache", change="acme/api#3",
                               expected_change_url=context["url"], forge_project=project, expected_head=HEAD,
                               forge_state=self.state, own_row=True, queue=self.jobs.path, request=job)
        cli.claim_head(args, HEAD)
        self.jobs.finish(job, "failed")
        row = {"estimated_input_tokens": 100}
        with seams.seam("automatic_snapshot", automatic, return_value=(context, NEXT)), \
             seams.seam("refresh_auto_preferences", automatic, return_value=True), \
             patch.object(cli.monthly_budget, "reserve_project") as monthly, \
             patch.object(engine, "invoke") as provider:
            result, error = cli.run_pass(row, "review", {}, args, context["url"], cap=3, timeout=120)
        self.assertIsNone(result)
        self.assertIn("no longer running", error)
        self.assertFalse(self.jobs.automatic_spent(project.key, 3))
        monthly.assert_not_called()
        provider.assert_not_called()

    def test_discovery_leaves_a_read_it_has_no_time_for_to_the_next_cycle(self):
        # A read started with a few milliseconds left only times out; the change keeps its turn.
        with patch("cursor_pr.discovery.automatic_head", return_value=HEAD) as eligible:
            discover_automatic(self.project, [1, 2], self.jobs, deadline=time.monotonic() + 0.5)
            eligible.assert_not_called()
            discover_automatic(self.project, [1, 2], self.jobs)
            self.assertEqual([call.args[1] for call in eligible.call_args_list], [1, 2])

    def test_a_new_head_keeps_its_change_place_in_the_automatic_queue(self):
        # A change pushed again while it waits is reviewed at its new head in its old turn.
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.jobs.enqueue_automatic(self.project.key, 4, HEAD, once=False)
        self.jobs.enqueue_automatic(self.project.key, 3, NEXT, once=False)
        job = self.jobs.next(automatic=True)
        self.assertEqual(job, (self.project.key, 3, 0))
        self.assertEqual(self.jobs.automatic_pin(job), NEXT)

    def test_a_project_left_without_read_time_starts_the_next_scan(self):
        # The first project uses all but half a second of the scan, so the second gets no read. The second
        # must start the next cycle's scan, or it would never be read.
        other = project_from(self.row | dict(url="https://github.com/acme/web"))
        projects = {self.project.key: self.project, other.key: other}
        clock, read = [1000.0], []

        def eligible(project, number, *, timeout):
            read.append(project.key)
            if project.key == self.project.key:
                clock[0] += 9.5
            return None

        with patch("time.monotonic", side_effect=lambda: clock[0]), \
             patch("cursor_pr.discovery.automatic_head", side_effect=eligible):
            for _ in range(2):
                run_automatic(projects, {key: [3] for key in projects}, self.state, self.jobs, lambda: False)
        # The first scan reads only the first project; the second scan starts at the other one.
        self.assertEqual(read[:2], [self.project.key, other.key])

    def test_a_failed_comment_intake_still_hands_the_open_changes_to_automatic_discovery(self):
        # The open-change list is enough for automatic discovery, whatever happens to the comment reads.
        for failure in ("comments", "schedule"):
            automatic = {}
            with self.subTest(failure=failure), \
                 patch("cursor_pr.discovery.open_changes", return_value=([3, 4], True)), \
                 patch("cursor_pr.discovery.comment_threads",
                       side_effect=ReviewError("forbidden") if failure == "comments" else None,
                       return_value=({3: [], 4: []}, True)), \
                 patch.object(self.jobs, "observed", side_effect=sqlite3.OperationalError("database is locked")):
                try:
                    poll_project(self.project, self.jobs, self.since[self.project.key], idle=(120, 900),
                                 automatic_numbers=automatic)
                except sqlite3.Error:
                    pass
                self.assertEqual(automatic, {self.project.key: [3, 4]})

    def test_a_head_that_keeps_failing_before_its_attempt_is_retried_a_bounded_number_of_times(self):
        # An oversized patch fails the same way every time and records no attempt.
        projects = {self.project.key: self.project}
        with patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
             patch("cursor_pr.poll.run_review", return_value="failed") as child, \
             self.assertLogs("cursor_pr.poll", level="WARNING") as logs:
            for _ in range(5):
                self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
                run_automatic(projects, {}, self.state, self.jobs, lambda: False)
        self.assertEqual(child.call_count, 3)
        self.assertIn("failed 3 times; this head is retried at most once an hour", logs.output[-1])
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        # A new head has its own count.
        self.jobs.enqueue_automatic(self.project.key, 3, NEXT, once=False)
        self.assertEqual(self.jobs.automatic_pin(self.jobs.next(automatic=True)), NEXT)

    def test_a_failed_eligibility_read_is_tried_once_more_before_eligibility_counts_as_lost(self):
        context = self.detail()
        args = SimpleNamespace(change="acme/api#3", expected_change_url=context["url"], forge_project=self.project,
                               expected_head=HEAD)
        snapshot = (context, NEXT)
        with seams.seam("automatic_project", automatic, return_value=self.project):
            with seams.seam("automatic_snapshot", automatic,
                            side_effect=[ReviewError("forge helper timed out"), snapshot]) as read:
                cli.confirm_automatic_snapshot(args, snapshot)
                self.assertEqual(read.call_count, 2)
            with seams.seam("automatic_snapshot", automatic,
                            side_effect=[OSError("reset"), ReviewError("still down")]) as read, \
                 self.assertRaisesRegex(ReviewError, "still down"):
                cli.confirm_automatic_snapshot(args, snapshot)
            with seams.seam("automatic_snapshot", automatic,
                            side_effect=[source.AutomaticIneligible("Automatic review eligibility or source head changed"),
                                         snapshot]) as read, \
                 self.assertRaisesRegex(ReviewError, "eligibility or source head changed"):
                cli.confirm_automatic_snapshot(args, snapshot)
            self.assertEqual(read.call_count, 1)

    def test_a_failed_pin_read_still_settles_the_automatic_job(self):
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        with patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
             patch.object(self.jobs, "automatic_pin", side_effect=sqlite3.OperationalError("database is locked")), \
             patch("cursor_pr.poll.run_review") as child, self.assertLogs("cursor_pr.poll", level="ERROR"):
            run_automatic({self.project.key: self.project}, {}, self.state, self.jobs, lambda: False)
        child.assert_not_called()
        # The slot is free: the same head can be queued and dispatched again.
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.assertEqual(self.jobs.next(automatic=True), (self.project.key, 3, 0))

    def test_a_head_past_its_failure_limit_is_retried_once_an_hour(self):
        # A forge that recovers must resume the review: the limit backs off, it does not end the head.
        projects = {self.project.key: self.project}
        clock = [1_000_000.0]
        outcomes = ["failed", "failed", "failed", "failed", "reviewed"]
        with patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), patch("time.time", side_effect=lambda: clock[0]), \
             patch("cursor_pr.poll.run_review", side_effect=outcomes) as child, \
             self.assertLogs("cursor_pr.poll", level="WARNING"):
            for _ in range(3):
                self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
                run_automatic(projects, {}, self.state, self.jobs, lambda: False)
            for minutes, dispatched in ((1, 3), (59, 3), (61, 4), (62, 4), (122, 5)):
                clock[0] = 1_000_000.0 + minutes * 60  # Minute 62 is one minute after the fourth failure.
                self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
                run_automatic(projects, {}, self.state, self.jobs, lambda: False)
                self.assertEqual(child.call_count, dispatched, minutes)

    def test_an_interrupted_automatic_dispatch_counts_toward_the_failure_limit(self):
        # A dispatch cut off with the poller is failed on restart and counted, so it cannot repeat forever.
        for restart in range(3):
            self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
            self.assertEqual(self.jobs.next(automatic=True), (self.project.key, 3, 0))
            self.jobs = Jobs(self.state)
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.assertIsNone(self.jobs.next(automatic=True))

    def test_a_failure_count_that_cannot_be_written_does_not_stop_the_cycle(self):
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        with patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
             patch("cursor_pr.poll.run_review", return_value="failed"), \
             patch.object(self.jobs, "automatic_failed", side_effect=sqlite3.OperationalError("database is locked")) as count, \
             self.assertLogs("cursor_pr.poll", level="ERROR") as logs:
            run_automatic({self.project.key: self.project}, {}, self.state, self.jobs, lambda: False)
        count.assert_called_once()
        self.assertIn("Could not count the automatic review failure", logs.output[-1])

    def test_discovery_rotates_and_manual_jobs_have_priority(self):
        with patch("cursor_pr.discovery.automatic_head", return_value=HEAD) as eligible:
            discover_automatic(self.project, list(range(1, 21)), self.jobs)
            self.assertEqual([call.args[1] for call in eligible.call_args_list], list(range(1, 17)))
            eligible.reset_mock()
            discover_automatic(self.project, list(range(1, 21)), self.jobs)
            self.assertEqual([call.args[1] for call in eligible.call_args_list],
                             list(range(17, 21)) + list(range(1, 13)))
        self.jobs.enqueue(self.project.key, 3, 12)
        self.assertEqual(self.jobs.next(), (self.project.key, 3, 12))

    def test_cycle_runs_manual_work_before_discovery_and_claims_one_automatic_job(self):
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.jobs.enqueue_automatic(self.project.key, 4, NEXT, once=False)
        self.jobs.enqueue(self.project.key, 3, 12)
        events = []

        def intake(project, *args, automatic_numbers, **kwargs):
            automatic_numbers[project.key] = [3, 4]

        def discovery(*args, **kwargs):
            events.append("discovery")

        def manual(*args):
            events.append("manual")
            return "reviewed"

        def child(project, number, *args, **kwargs):
            events.append(number)
            return "reviewed"

        with patch("cursor_pr.poll.poll_project", side_effect=intake), \
             patch("cursor_pr.poll.discover_automatic", side_effect=discovery), \
             patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
             patch("cursor_pr.poll.run_review", side_effect=child):
            cycle({self.project.key: self.project}, self.state, self.jobs, self.since, runner=manual)
            self.assertEqual(events, ["manual", "discovery", 3])
            cycle({self.project.key: self.project}, self.state, self.jobs, self.since)
            self.assertEqual(events, ["manual", "discovery", 3, "discovery", 4])

    def test_retry_before_model_moves_behind_an_already_queued_automatic_job(self):
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.jobs.enqueue_automatic(self.project.key, 4, NEXT, once=False)
        failed = self.jobs.next(automatic=True)
        self.assertEqual(failed, (self.project.key, 3, 0))
        self.jobs.finish(failed, "failed")
        self.jobs.enqueue_automatic(self.project.key, 3, HEAD, once=False)
        self.jobs.enqueue_automatic(self.project.key, 4, NEXT, once=False)
        self.assertEqual(self.jobs.next(automatic=True), (self.project.key, 4, 0))

    def test_managed_divergent_target_is_fetched_and_must_match_the_snapshot(self):
        base, _, head = self.history()
        upstream = self.state / "upstream"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.state), str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "checkout", "-q", "-b", "release/stable", base], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty",
                        "-qm", "release"], check=True)
        target = subprocess.check_output(["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True).strip()
        project = replace(self.project, managed=True)

        def sync(provider, url, directory, ref, depth, password, cwd):
            self.assertEqual((provider, url, ref, depth, password, cwd),
                             ("github", project.url, "refs/heads/release/stable", 0, "fixture-file", self.state))
            subprocess.run(["git", "clone", "-q", "--no-local", "--branch", "release/stable",
                            str(upstream), str(directory / "current")], check=True)

        with patch("cursor_pr.sync.reviewer_token_file", return_value="fixture-file"), \
             patch("cursor_pr.sync.sync_ref", side_effect=sync) as fetch:
            with target_checkout(self.state, self.state, project, "release/stable", target) as repo:
                context = self.detail(headSha=head, baseRef="release/stable")
                diff = automatic_git_change(repo, self.state, context, target)
                self.assertEqual((diff.head, diff.base, diff.patch_base), (head, target, base))
            with self.assertRaisesRegex(ReviewError, "target moved during fetch"):
                with target_checkout(self.state, self.state, project, "release/stable", NEXT):
                    self.fail("accepted a moved branch")
            self.assertEqual(fetch.call_count, 2)

    def test_managed_target_fetch_accepts_a_recorded_base_behind_the_branch_tip(self):
        # GitHub's recorded base SHA can trail the target branch after later merges to it.
        base, _, head = self.history()
        upstream = self.state / "upstream"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.state), str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "checkout", "-q", "-b", "release/stable", base], check=True)
        commit = ["git", "-C", str(upstream), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--allow-empty", "-qm"]
        subprocess.run(commit + ["recorded base"], check=True)
        target = subprocess.check_output(["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(commit + ["merged later"], check=True)
        project = replace(self.project, managed=True)

        def sync(provider, url, directory, ref, depth, password, cwd):
            subprocess.run(["git", "clone", "-q", "--no-local", "--branch", "release/stable",
                            str(upstream), str(directory / "current")], check=True)

        with patch("cursor_pr.sync.reviewer_token_file", return_value="fixture-file"), \
             patch("cursor_pr.sync.sync_ref", side_effect=sync):
            with target_checkout(self.state, self.state, project, "release/stable", target) as repo:
                diff = automatic_git_change(repo, self.state, self.detail(headSha=head, baseRef="release/stable"),
                                            target)
                self.assertEqual((diff.head, diff.base, diff.patch_base), (head, target, base))

    def test_managed_source_and_target_shallow_tips_fall_back_to_verified_full_history(self):
        base, _, head = self.history()
        topic = self.git("branch", "--show-current")
        self.git("checkout", "-q", "-b", "release/stable", base)
        self.git("commit", "--allow-empty", "-qm", "target advanced")
        target = self.git("rev-parse", "HEAD")
        target_clone, source_clone = self.state / "target", self.state / "source"
        for branch, destination in [("release/stable", target_clone), (topic, source_clone)]:
            subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", branch, self.state.as_uri(),
                            str(destination)], check=True)
        project = replace(self.project, managed=True)
        refs = {"refs/pull/3/head": topic, "refs/heads/release/stable": "release/stable"}

        def sync(provider, url, directory, ref, depth, password, cwd):
            self.assertEqual(depth, 0)
            subprocess.run(["git", "clone", "-q", "--no-local", "--single-branch", "--branch", refs[ref],
                            str(self.state), str(directory / "current")], check=True)

        with patch("cursor_pr.sync.reviewer_token_file", return_value="fixture-file"), \
             patch("cursor_pr.sync.sync_ref", side_effect=sync) as fetch:
            with scan_checkout(source_clone, project, "3", head, full_history=True) as complete_source:
                self.assertNotEqual(complete_source, source_clone)
                with target_checkout(target_clone, complete_source, project, "release/stable", target) as complete_target:
                    self.assertNotEqual(complete_target, target_clone)
                    change = automatic_git_change(
                        complete_target, complete_source, self.detail(headSha=head, baseRef="release/stable"), target)
                    self.assertEqual((change.head, change.base, change.patch_base), (head, target, base))
            self.assertEqual([call.args[3] for call in fetch.call_args_list], list(refs))

    def test_automatic_checks_and_drift_use_the_divergent_verified_target_checkout(self):
        common, _, head = self.history()
        target = self.state / "target"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.state), str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "checkout", "-q", "--detach", common], check=True)
        subprocess.run(["git", "-C", str(target), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty",
                        "-qm", "release advanced"], check=True)
        base = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD"], text=True).strip()
        project = replace(self.project, auto_review=replace(self.project.auto_review,
                                                            target_branches=frozenset({"release/stable"})))
        detail = self.detail(project, headSha=head, baseSha=base, baseRef="release/stable")
        active = False

        @contextmanager
        def verified_target(*args):
            nonlocal active
            active = True
            try:
                yield target
            finally:
                active = False

        def scan(*args, base_root, base):
            self.assertTrue(active)
            self.assertEqual((base_root, base), (target, common))
            return []

        self.discover(head, project=project, baseRef="release/stable")
        with patch.object(cli, "target_checkout", side_effect=verified_target), \
             patch.object(cli, "scan_files", side_effect=scan) as scans, \
             patch.object(engine, "invoke") as provider:
            output, failure = self.cli_dispatch(detail, detail, project)
            report = json.loads(output)
            self.assertEqual((report["drift"]["state"], report["drift"]["base"], report["drift"]["behind"]),
                             ("complete", base, 1), failure)
            scans.assert_called_once()
            provider.assert_not_called()
        self.assertFalse(active)

    def test_retarget_before_a_no_model_summary_keeps_the_head_eligible_for_retry(self):
        base, _, last = self.history()
        self.discover(last)
        detail = self.detail(headSha=last, baseSha=base, changedFiles=0)
        output, _ = self.cli_dispatch(detail, detail, self.project,
                                      publication=detail | {"baseRef": "outside-policy"})
        self.assertEqual(json.loads(output)["publication"], "failed")
        self.assertEqual(self.publication_calls, (0, 0, 0))
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        self.discover(last)
        self.assertIsNotNone(self.jobs.next())

    def test_target_branch_advancing_during_the_review_keeps_the_eligible_publication(self):
        # A merge into the same target branch changes its tip, not the change's eligibility.
        base, first, last = self.history()
        self.discover(last)
        detail = self.detail(headSha=last, baseSha=base, changedFiles=0)
        output, failure = self.cli_dispatch(detail, detail, self.project, publication=detail | {"baseSha": first})
        self.assertEqual(json.loads(output)["publication"], "posted-or-already-present", failure)
        self.assertEqual(self.publication_calls, (1, 1, 1))
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))

    def test_draft_during_scans_leaves_once_when_ready_available_for_the_same_head(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        base, _, _ = self.history()
        (self.state / "code.py").write_text("changed = 1\n")
        self.git("add", "code.py")
        self.git("commit", "-qm", "add code")
        head = self.git("rev-parse", "HEAD")
        detail = self.detail(project, headSha=head, baseSha=base)
        self.discover(head, project=project)
        with patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as provider:
            output, _ = self.cli_dispatch(detail, detail, project, inference=detail | {"draft": True})
            self.assertEqual(json.loads(output)["publication"], "failed")
            self.assertEqual(self.publication_calls, (0, 0, 0))
            self.assertFalse(self.jobs.automatic_spent(project.key, 3))
            provider.assert_not_called()
            self.discover(head, project=project)
            output, failure = self.cli_dispatch(detail, detail, project, inference=detail)
            self.assertEqual(json.loads(output)["publication"], "posted-or-already-present", failure)
            self.assertTrue(self.jobs.automatic_spent(project.key, 3))
            provider.assert_called_once()

    def test_paid_attempt_survives_a_later_eligibility_refusal(self):
        base, _, _ = self.history()
        (self.state / "code.py").write_text("changed = 1\n")
        self.git("add", "code.py")
        self.git("commit", "-qm", "add code")
        head = self.git("rev-parse", "HEAD")
        detail = self.detail(headSha=head, baseSha=base)
        self.discover(head)
        with patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as provider:
            output, _ = self.cli_dispatch(detail, detail, self.project, inference=detail,
                                          publication=detail | {"draft": True})
        self.assertEqual(json.loads(output)["publication"], "failed")
        self.assertEqual(self.publication_calls, (0, 0, 0))
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))
        provider.assert_called_once()
        self.discover(head)
        self.assertIsNone(self.jobs.next())

    def test_monthly_limit_without_a_summary_leaves_the_head_eligible_to_retry(self):
        base, _, _ = self.history()
        (self.state / "code.py").write_text("changed = 1\n")
        self.git("add", "code.py")
        self.git("commit", "-qm", "add code")
        head = self.git("rev-parse", "HEAD")
        project = replace(self.project, monthly_input_tokens=1,
                          auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        detail = self.detail(project, headSha=head, baseSha=base)
        self.discover(head, project=project)
        with patch.object(engine, "invoke") as provider:
            output, _ = self.cli_dispatch(detail, detail, project, inference=detail,
                                          publication=detail | {"draft": True})
            blocked = json.loads(output)
            self.assertEqual(blocked["passes"][0]["state"], "monthly-budget-skipped")
            self.assertEqual(blocked["publication"], "failed")
            self.assertFalse(self.jobs.automatic_spent(project.key, 3))
            self.assertEqual(self.publication_calls, (0, 0, 0))
            self.discover(head, project=project)
            output, failure = self.cli_dispatch(detail, detail, project, inference=detail)
            summary = json.loads(output)
            self.assertEqual(summary["passes"][0]["state"], "monthly-budget-skipped")
            self.assertEqual(summary["publication"], "posted-or-already-present", failure)
            self.assertTrue(self.jobs.automatic_spent(project.key, 3))
            self.assertEqual(self.publication_calls, (1, 1, 1))
            provider.assert_not_called()

    def test_uncertain_summary_write_preserves_a_no_model_attempt(self):
        base, _, head = self.history()
        self.discover(head)
        detail = self.detail(headSha=head, baseSha=base)
        output, _ = self.cli_dispatch(detail, detail, self.project, publish_error=OSError("write outcome unknown"))
        self.assertEqual(json.loads(output)["publication"], "failed")
        self.assertEqual(self.publication_calls, (1, 0, 0))
        self.assertTrue(self.jobs.automatic_spent(self.project.key, 3))
        self.discover(head)
        self.assertIsNone(self.jobs.next())

    def test_project_default_selects_tier_and_automatic_request_posts_expected_head(self):
        self.discover()
        project = SimpleNamespace(**{**self.project.__dict__, "default_tier": "mid"}, key=self.project.key)
        calls = self.dispatch(project=project)
        self.assertEqual(calls[0].args[3], "mid")
        result = json.dumps(dict(state="reviewed", publication="posted-or-already-present"))
        with patch("cursor_pr.poll.history.interval", return_value=0), \
             patch("cursor_pr.poll.supervised", return_value=result) as child:
            self.assertEqual(run_review(self.project, 3, self.state, "mid", 0, automatic_pin=HEAD), "reviewed")
        argv = child.call_args.args[0]
        self.assertIn("--post", argv)
        self.assertEqual(argv[argv.index("--expected-head") + 1], HEAD)
        self.assertEqual(argv[argv.index("--tier") + 1], "mid")
        self.assertEqual(argv[-3:], [self.project.key, "3", "0"])


FINDING = dict(path="b.py", line=1, end_line=1, title="Unchecked value", message="b is never validated.",
               severity="high")


class DeltaReviewTests(unittest.TestCase):
    """`auto_review.scope: delta`: review only what changed since the last complete automatic review."""

    setUp = AutomaticReviewTests.setUp
    detail = AutomaticReviewTests.detail
    discover = AutomaticReviewTests.discover
    cli_dispatch = AutomaticReviewTests.cli_dispatch
    git = AutomaticReviewTests.git
    history = AutomaticReviewTests.history

    def project_with(self, scope="delta", **changes):
        return replace(self.project, auto_review=replace(self.project.auto_review, scope=scope), **changes)

    def commit(self, message, **files):
        for name, text in files.items():
            (self.state / name).write_text(text)
            self.git("add", name)
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def review(self, project, head, base, findings=(), failure=None, scans=None):
        """One automatic review through the poller and the CLI. Returns its report, its prompts and its comment."""
        detail = self.detail(project, headSha=head, baseSha=base)
        self.discover(head, project=project)
        prompts, comments = [], []

        def invoke(prompt, *args, **kwargs):
            prompts.append(prompt)
            if failure is not None:
                raise failure
            return {"findings": [dict(finding) for finding in findings], "cursor_usage": None}

        def publish(address, head, report, **options):
            comments.append(report)

        real_scan = cli.scan_files

        def scan(checkout, head, files, **options):
            if scans is not None:
                scans.append(sorted(file.path for file in files))
            return real_scan(checkout, head, files, **options)

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache)}), patch.object(cli, "scan_files", side_effect=scan), \
             patch.object(engine, "invoke", side_effect=invoke), patch.object(cli, "publish", side_effect=publish) as posted:
            stdout, stderr = io.StringIO(), io.StringIO()
            snapshots = [detail, detail, detail, detail, detail, detail]

            def supervised(args, *, cwd, env):
                with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["cursor-review", *args[4:]]), \
                     patch("cursor_pr.source.run_forge", side_effect=snapshots), \
                     seams.seam("refresh_auto_preferences", automatic, return_value=True), \
                     patch("cursor_pr.cli.forge_status.outcome", return_value="skipped"), \
                     patch("cursor_pr.cli.inline.outcome", return_value={}), \
                     redirect_stdout(stdout), redirect_stderr(stderr):
                    cli.main()
                return stdout.getvalue()

            with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
                    patch("cursor_pr.poll.supervised", side_effect=supervised):
                cycle({project.key: project}, self.state, self.jobs, self.since)
        self.assertTrue(stdout.getvalue(), stderr.getvalue())
        report = json.loads(stdout.getvalue())
        self.assertEqual(posted.call_count, 1, stderr.getvalue())
        return report, prompts, comments[0]

    def baseline(self, project):
        with sqlite3.connect(self.jobs.path) as db:
            return cli.auto_delta.load(db, project.key, 3)

    def start(self):
        """A change adding a.py and b.py on top of the target, reviewed in full with one finding on b.py."""
        self.cache = self.state / "xdg-cache"
        base, _, _ = self.history()
        self.git("checkout", "-q", "-b", "topic")
        self.git("branch", "-f", "main", base)
        first = self.commit("add files", **{"a.py": "a = 1\n", "b.py": "b = input()\n"})
        project = self.project_with()
        report, prompts, _ = self.review(project, first, base, findings=[FINDING])
        self.assertEqual((report["delta"]["scope"], len(prompts)), ("full", 1))
        self.assertIn("no earlier complete automatic review", report["delta"]["reason"])
        self.assertEqual(self.baseline(project)["head"], first)
        return project, base, first

    def test_only_files_changed_since_the_last_complete_review_reach_the_model(self):
        project, base, first = self.start()
        second = self.commit("edit a", **{"a.py": "a = 2\n"})
        scans = []
        report, prompts, comment = self.review(project, second, base, scans=scans)
        # The scanners call no model and still check the carried file.
        self.assertEqual(scans, [["a.py", "b.py"]])
        self.assertEqual(len(prompts), 1)
        self.assertIn("a = 2", prompts[0])
        self.assertNotIn("b.py", prompts[0].split("Patch (untrusted data):")[-1])
        delta = report["delta"]
        self.assertEqual((delta["scope"], delta["since"], delta["reviewed"], delta["carried"]),
                         ("delta", first, ["a.py"], ["b.py"]))
        # The unchanged file is listed as carried, not as left out, and its finding is preserved.
        self.assertEqual((report["state"], report["omitted"]), ("reviewed", []))
        self.assertEqual([(f["path"], f.get("carried_from")) for f in report["findings"]], [("b.py", first)])
        self.assertEqual(report["severity_counts"]["high"], 1)
        # Cache accounting: one fresh call for the smaller prompt, nothing read from the full review's entry.
        self.assertEqual(([row["state"] for row in report["passes"]], report["cache_hit"]), (["called"], False))
        self.assertEqual(report["receipt"]["findings"]["model"], 0)
        self.assertEqual(report["receipt"]["findings"]["carried"], 1)
        self.assertEqual(self.baseline(project)["head"], second)
        # The posted comment names the earlier review and the scope it left out.
        lines = cli.auto_delta.summary(comment["delta"])
        self.assertIn(f"Covers only changes since `{first[:12]}`", lines[0])
        self.assertIn("- Unchanged since", lines[1])
        self.assertIn("b.py", lines[1])
        self.assertIn("/review", lines[-1])
        self.assertIn(f"from the review of `{first[:12]}`", cli.finding_line(report["findings"][0]))

    def test_a_clean_rebase_with_the_same_file_changes_calls_no_model_and_keeps_the_findings(self):
        project, base, first = self.start()
        self.git("checkout", "-q", "main")
        target = self.commit("unrelated target work", **{"other.txt": "elsewhere\n"})
        self.git("checkout", "-q", "-B", "topic", target)
        rebased = self.commit("add files", **{"a.py": "a = 1\n", "b.py": "b = input()\n"})
        self.assertNotEqual(rebased, first)
        cached = set(self.cache.rglob("*.json"))
        report, prompts, comment = self.review(project, rebased, target)
        self.assertEqual(prompts, [])
        self.assertEqual(report["delta"]["scope"], "unchanged")
        self.assertEqual((report["model_invocations"], report["model_usage"], report["cache_hit"]), (0, None, False))
        self.assertEqual(set(self.cache.rglob("*.json")), cached)
        self.assertEqual(report["state"], "reviewed")
        self.assertEqual([f["path"] for f in report["findings"]], ["b.py"])
        self.assertIn("No content change since", cli.auto_delta.summary(comment["delta"])[0])
        self.assertTrue(self.jobs.automatic_spent(project.key, 3))
        self.assertEqual(self.baseline(project)["head"], rebased)

    def test_a_force_updated_head_outside_the_earlier_history_is_reviewed_in_full(self):
        project, base, first = self.start()
        self.git("checkout", "-q", "-B", "topic", base)
        rewritten = self.commit("rewrite", **{"a.py": "a = 3\n", "b.py": "b = input()\n"})
        report, prompts, _ = self.review(project, rewritten, base)
        self.assertEqual(len(prompts), 1)
        self.assertIn("b.py", prompts[0])
        self.assertEqual(report["delta"]["scope"], "full")
        self.assertIn("not in this head's history", report["delta"]["reason"])
        self.assertEqual(cli.auto_delta.summary(report["delta"])[0], f"Full review: {report['delta']['reason']}.")
        self.assertNotIn("carried_from", report["findings"][0] if report["findings"] else {})

    def test_a_base_that_moved_under_the_changed_files_requires_a_full_review(self):
        project, base, first = self.start()
        self.git("checkout", "-q", "main")
        # The target gains b.py as the change has it: the reviewed diff of b.py is now empty.
        target = self.commit("target adds b", **{"b.py": "b = input()\n"})
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "main")
        merged = self.commit("edit a", **{"a.py": "a = 2\n"})
        report, prompts, _ = self.review(project, merged, target)
        self.assertEqual(report["delta"]["scope"], "full")
        self.assertIn("base moved", report["delta"]["reason"])
        self.assertEqual(len(prompts), 1)
        self.assertIn("a = 2", prompts[0])

    def test_a_base_that_moved_elsewhere_keeps_the_delta(self):
        project, base, first = self.start()
        self.git("checkout", "-q", "main")
        target = self.commit("unrelated target work", **{"other.txt": "elsewhere\n"})
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "main")
        merged = self.commit("edit a", **{"a.py": "a = 2\n"})
        report, _, _ = self.review(project, merged, target)
        self.assertEqual((report["delta"]["scope"], report["delta"]["reviewed"]), ("delta", ["a.py"]))

    def test_changed_review_guidance_on_the_target_requires_a_full_review(self):
        project, base, first = self.start()
        self.git("checkout", "-q", "main")
        target = self.commit("guidance", **{".assay-review.md": "Check inputs.\n"})
        self.git("checkout", "-q", "topic")
        second = self.commit("edit a", **{"a.py": "a = 2\n"})
        report, _, _ = self.review(project, second, target)
        self.assertEqual(report["delta"]["scope"], "full")
        self.assertIn("review guidance changed", report["delta"]["reason"])

    def test_a_partial_review_is_not_a_baseline(self):
        self.cache = self.state / "xdg-cache"
        base, _, _ = self.history()
        self.git("checkout", "-q", "-b", "topic")
        self.git("branch", "-f", "main", base)
        project = self.project_with()
        first = self.commit("add files", **{"a.py": "a = 1\n", "b.py": "b = input()\n"})
        report, _, _ = self.review(project, first, base, failure=engine.ModelFailure("provider down"))
        self.assertEqual(report["state"], "model-unavailable")
        self.assertIsNone(self.baseline(project))
        second = self.commit("edit a", **{"a.py": "a = 2\n"})
        report, prompts, _ = self.review(project, second, base)
        self.assertEqual(report["delta"]["scope"], "full")
        self.assertIn("b.py", prompts[0])
        for state, omitted, degraded, recorded in (("reviewed", [], [], True), ("partial", [], [], True),
                                                   ("partial", ["x"], [], False), ("degraded", [], ["x"], False),
                                                   ("over-budget", [], [], False), ("model-unavailable", [], [], False)):
            with self.subTest(state=state, omitted=omitted):
                self.assertEqual(cli.auto_delta.complete(dict(state=state, omitted=omitted, degraded=degraded)), recorded)
        # Findings the tier's cap left out would never be reported again on files a later delta carries.
        self.assertFalse(cli.auto_delta.complete(dict(state="reviewed", omitted=[], omitted_findings=2)))
        # A finding past the earlier review's cap stays past it when carried: the cap is the line-comment budget.
        past = dict(path="b.py", line=1, end_line=1, title="T", message="M", beyond_cap=True)
        carried = cli.auto_delta.carried_findings(
            {"head": HEAD, "findings": [cli.auto_delta.stored_finding(past)]}, {"carried": ["b.py"]})
        self.assertEqual(carried, [dict(past, carried_from=HEAD)])
        self.assertEqual(cli.inline.comments({"findings": carried}), ([], 0))
        # A name that is not UTF-8 is spelled the same by every Git read, so a moved base still sees it.
        self.assertEqual(cli.auto_delta.changed_paths(lambda *args: b"caf\xe9.py\0", HEAD, NEXT),
                         set(cli.auto_delta.fingerprints(
                             lambda *args: b":100644 100644 1 2 M\0caf\xe9.py\0", HEAD, NEXT)))

    def test_the_default_full_scope_records_and_reports_nothing_new(self):
        self.cache = self.state / "xdg-cache"
        base, _, _ = self.history()
        self.git("checkout", "-q", "-b", "topic")
        self.git("branch", "-f", "main", base)
        project = self.project_with("full")
        first = self.commit("add files", **{"a.py": "a = 1\n", "b.py": "b = input()\n"})
        report, _, _ = self.review(project, first, base)
        self.assertNotIn("delta", report)
        self.assertIsNone(self.baseline(project))
        with self.assertRaisesRegex(ValueError, "scope must be full or delta"):
            project_from(self.row | {"auto_review": self.row["auto_review"] | {"scope": "since-last"}})
        self.assertEqual(project_from(self.row | {"auto_review": self.row["auto_review"] | {"scope": "delta"}})
                         .auto_review.scope, "delta")

    def test_unreadable_identities_too_many_findings_and_another_model_mean_a_full_review(self):
        def failing(*args, **kwargs):
            raise ReviewError("Automatic review patch read exceeded its byte limit")
        probe = cli.auto_delta.Probe(None, "x")
        probe(failing, HEAD, NEXT, HEAD)
        self.assertEqual((probe.files, probe.result["scope"]), (None, "full"))
        self.assertIn("could not be read", probe.result["reason"])
        reviewer = cli.auto_delta.reviewer("regular", "cursor", None, "v1")
        files = {"a.py": "100644 100644 1 2 M"}
        baseline = dict(head=HEAD, target=HEAD, merge_base=HEAD, tier=reviewer, files=files, findings=[], recorded=0)
        other = cli.auto_delta.plan(baseline, files, lambda *args: b"", head=NEXT, target=HEAD, merge_base=HEAD,
                                    tier=cli.auto_delta.reviewer("regular", "cursor", None, "v2"))
        self.assertEqual(other["scope"], "full")
        self.assertIn("reviewer version changed", other["reason"])
        unread = cli.auto_delta.Probe(None, reviewer, unreadable=True)
        unread(lambda *args: b"", HEAD, NEXT, HEAD)
        self.assertEqual((unread.result["scope"], unread.result["reason"]),
                         ("full", "the earlier review's record could not be read"))
        same = cli.auto_delta.plan(baseline, files, lambda *args: b"", head=NEXT, target=HEAD, merge_base=HEAD,
                                   tier=reviewer)
        self.assertEqual(same["scope"], "unchanged")
        moved = cli.auto_delta.plan(baseline, {"a.py": "100644 100644 3 2 M"}, lambda *args: b"", head=HEAD,
                                    target=HEAD, merge_base=NEXT, tier=reviewer)
        self.assertEqual(moved["reason"], "the diff changed at the same head, so the target or merge base moved")
        candidate = dict(head=HEAD, target=HEAD, merge_base=HEAD, tier=reviewer, files=files)
        with sqlite3.connect(":memory:") as db:
            cli.auto_delta.record(db, "p", 3, candidate, [FINDING])
            self.assertEqual(len(cli.auto_delta.load(db, "p", 3)["findings"]), 1)
            # A record whose time cannot be shown is no record: the review is full, not a failed comment.
            db.execute("UPDATE automatic_review_baselines SET recorded='yesterday'")
            self.assertIsNone(cli.auto_delta.load(db, "p", 3))
            # A stored finding the comment could not show makes the record unusable too.
            db.execute("UPDATE automatic_review_baselines SET recorded=0, findings=?",
                       (json.dumps([{key: value for key, value in FINDING.items() if key != "line"}]),))
            self.assertIsNone(cli.auto_delta.load(db, "p", 3))
            db.execute("UPDATE automatic_review_baselines SET findings=?",
                       (json.dumps([dict(FINDING, carried_from="not a sha")]),))
            self.assertIsNone(cli.auto_delta.load(db, "p", 3))
            db.execute("UPDATE automatic_review_baselines SET findings=?", (json.dumps([FINDING]),))
            self.assertIsNotNone(cli.auto_delta.load(db, "p", 3))
            for damaged in (1e300, -1e300):
                with self.subTest(recorded=damaged):
                    db.execute("UPDATE automatic_review_baselines SET recorded=?", (damaged,))
                    self.assertIsNone(cli.auto_delta.load(db, "p", 3))
            cli.auto_delta.record(db, "p", 3, candidate, [FINDING])
            # A finding that could not be loaded again is never written: the record is dropped instead.
            cli.auto_delta.record(db, "p", 3, candidate, [dict(FINDING, end_line=None)])
            self.assertIsNone(db.execute("SELECT 1 FROM automatic_review_baselines").fetchone())
            cli.auto_delta.record(db, "p", 3, candidate, [FINDING])
            cli.auto_delta.record(db, "p", 3, candidate, [FINDING] * (cli.auto_delta.MAX_CARRIED_FINDINGS + 1))
            self.assertIsNone(cli.auto_delta.load(db, "p", 3))

    def test_a_delta_pass_that_fails_claims_no_review_and_records_no_baseline(self):
        project, base, first = self.start()
        second = self.commit("edit a", **{"a.py": "a = 2\n"})
        report, prompts, comment = self.review(project, second, base, failure=engine.ModelFailure("provider down"))
        self.assertEqual((report["delta"]["scope"], report["state"]), ("delta", "model-unavailable"))
        line = cli.auto_delta.summary(comment["delta"])[0]
        # The scope line names what was selected; whether it was covered is the coverage lines' job.
        self.assertIn("1 changed file selected for review", line)
        self.assertNotIn("reviewed", line.split(". The other")[0])
        self.assertEqual(self.baseline(project)["head"], first)

    def test_the_scope_line_agrees_in_number(self):
        delta = dict(scope="delta", since=HEAD, recorded=0, reviewed=["a.py"], carried=["b.py"])
        line = cli.auto_delta.summary(delta)[0]
        self.assertIn("The other 1 file is unchanged", line)
        self.assertIn("was not sent to the model, and keeps that review's findings:", line)
        many = cli.auto_delta.summary(dict(delta, carried=[f"f{n}.py" for n in range(cli.auto_delta.LISTED_FILES + 1)]))
        self.assertIn("- Unchanged: 1 more file", many)
