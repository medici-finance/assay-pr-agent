import json
from dataclasses import replace
from pathlib import Path
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cursor_pr.config import AutoReview, load_config, project_from
from cursor_pr.discovery import automatic_head, poll_project
from cursor_pr.poll import Jobs, cycle, run_review


HEAD = "a" * 40
NEXT = "b" * 40


class AutomaticReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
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

    def test_policy_denies_forks_drafts_unknown_metadata_and_other_repositories(self):
        gitlab = project_from(self.row | dict(provider="gitlab", url="https://gitlab.com/acme/api"))
        for project in (self.project, gitlab):
            with patch("cursor_pr.discovery.run_forge", return_value=self.detail(project)) as forge:
                self.assertEqual(automatic_head(project, 3), HEAD)
                forge.assert_called_once_with("automatic-review-context", project, numbers=[3])
                for denied in (dict(draft=True), dict(draft=None), dict(authorId=11), dict(sourceRepoId=32),
                               dict(sourceRepoId=None), dict(baseRef="test"), dict(state="closed"),
                               dict(headSha="unknown"), dict(url="https://other.invalid/change/3")):
                    with self.subTest(provider=project.provider, denied=denied):
                        forge.return_value = self.detail(project, **denied)
                        self.assertIsNone(automatic_head(project, 3))
        with patch("cursor_pr.discovery.run_forge") as forge:
            self.assertIsNone(automatic_head(replace(self.project, auto_review=AutoReview()), 3))
            forge.assert_not_called()

    def discover(self, head=HEAD, project=None, **changes):
        project = project or self.project
        with patch("cursor_pr.discovery.open_changes", return_value=([3], True)), \
             patch("cursor_pr.discovery.comment_threads", return_value=({3: []}, True)), \
             patch("cursor_pr.discovery.run_forge", return_value=self.detail(project, headSha=head, **changes)):
            poll_project(project, self.jobs, self.since[project.key])

    def dispatch(self, head=HEAD, project=None, setup_changed=lambda: False):
        project = project or self.project
        with patch("cursor_pr.poll.poll_project"), patch("cursor_pr.poll.automatic_head", return_value=head) as fresh, \
             patch("cursor_pr.poll.run_review", return_value="reviewed") as review:
            cycle({project.key: project}, self.state, self.jobs, self.since, setup_changed=setup_changed)
            return review.mock_calls, fresh.mock_calls

    def test_on_push_dedupes_nonconsecutive_heads_and_restarts(self):
        self.discover()
        self.discover()
        calls, _ = self.dispatch()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args, (self.project, 3, self.state, "regular", 0))
        self.assertEqual(calls[0].kwargs, {"automatic_pin": HEAD})
        self.jobs = Jobs(self.state)
        self.discover()
        self.assertEqual(self.dispatch()[0], [])
        self.discover(NEXT)
        self.assertEqual(self.dispatch(NEXT)[0][0].kwargs, {"automatic_pin": NEXT})
        self.discover()
        self.assertEqual(self.dispatch()[0], [])

    def test_once_waits_for_ready_and_dispatches_at_most_once_across_heads(self):
        project = replace(self.project, auto_review=replace(self.project.auto_review, mode="once-when-ready"))
        self.discover(project=project, draft=True)
        self.assertEqual(self.dispatch(project=project)[0], [])
        self.discover(project=project)
        self.assertEqual(len(self.dispatch(project=project)[0]), 1)
        self.discover(NEXT, project=project)
        self.assertEqual(self.dispatch(NEXT, project=project)[0], [])

    def test_stale_and_disabled_jobs_can_be_rediscovered_without_spending(self):
        self.discover()
        self.assertEqual(self.dispatch(NEXT)[0], [])
        self.discover(NEXT)
        disabled = replace(self.project, auto_review=AutoReview())
        self.assertEqual(self.dispatch(None, project=disabled)[0], [])
        self.assertFalse(self.jobs.automatic_spent(self.project.key, 3))
        self.discover(NEXT)
        self.assertEqual(self.dispatch(NEXT, setup_changed=Mock(side_effect=[False, True]))[0], [])
        self.discover(NEXT)
        self.assertEqual(len(self.dispatch(NEXT)[0]), 1)

    def test_started_dispatch_with_a_reservation_is_not_replayed(self):
        self.discover()
        job = self.jobs.next()
        self.assertTrue(self.jobs.reserve_automatic(job, HEAD, once=False))
        self.jobs = Jobs(self.state)
        self.discover()
        self.assertIsNone(self.jobs.next())

    def test_project_default_selects_tier_and_automatic_request_posts_expected_head(self):
        self.discover()
        project = SimpleNamespace(**self.project.__dict__, default_tier="mid", key=self.project.key)
        calls, _ = self.dispatch(project=project)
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
