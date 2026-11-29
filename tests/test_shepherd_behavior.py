from dataclasses import replace
import unittest

from cursor_pr import shepherd_behavior as behavior
from cursor_pr.shepherd_forge import Snapshot


class ShepherdBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.parent, self.candidate, self.base = "a"*40, "b"*40, "c"*40
        self.snap = Snapshot(self.candidate, self.base, "work/repair", "main", False, (), False)

    def test_exact_github_regression_check_distinguishes_effective_and_ineffective_repair(self):
        selector = "loader/reject_missing_key"
        configured = {"42/targeted regression": selector}
        run = dict(app={"id": 42}, name="targeted regression", status="completed",
                   external_id=behavior.EXTERNAL_ID_PREFIX + self.base + "/" + selector)
        before = behavior.github_checks([dict(run, head_sha=self.parent, conclusion="failure")], self.parent, self.base, configured)
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate, checks=before)}
        passed = dict(run, head_sha=self.candidate, conclusion="success")
        after = behavior.github_checks([passed], self.candidate, self.base, configured)
        verified = behavior.evidence(record, replace(self.snap, behavior=after))
        self.assertIn(f"failed on parent `{self.parent}` and passed on candidate `{self.candidate}`", verified)
        for irrelevant in (dict(passed, external_id="unrelated"), dict(passed, conclusion="skipped"),
                           dict(passed, head_sha=self.parent), dict(passed, app={"id": 44}),
                           dict(passed, external_id=behavior.EXTERNAL_ID_PREFIX + "e"*40 + "/" + selector)):
            with self.subTest(irrelevant=irrelevant):
                result = behavior.github_checks([irrelevant], self.candidate, self.base, configured)
                self.assertIn("unproven", behavior.evidence(record, replace(self.snap, behavior=result)))
        self.assertIn("unproven", behavior.evidence(record, replace(self.snap, base="d"*40, behavior=after)))

    def test_gitlab_requires_single_attributed_case_and_exact_pipeline_head(self):
        configured = {"test/focus": ["loader", "reject_missing_key"]}
        job = dict(stage="test", name="focus", id=21, pipeline={"id": 9},
                   commit={"id": self.candidate}, allow_failure=False, status="success")
        case = dict(classname=f"{self.base}:loader", name="reject_missing_key", status="success")
        suite = dict(build_ids=[21], test_cases=[case])
        self.assertEqual(behavior.gitlab_checks([job], [suite], 9, self.candidate, self.base, configured),
                         (("test/focus", '["loader", "reject_missing_key"]', "success"),))
        for items, suites, pipeline in (([job], [dict(suite, build_ids=[21, 22])], 9),
                                        ([job], [dict(suite, test_cases=[case, case])], 9),
                                        ([job], [suite], 10),
                                        ([dict(job, status="skipped")], [suite], 9),
                                        ([job], [dict(suite, test_cases=[dict(case, classname=f"{self.base}:loader/reject",
                                                                            name="missing_key")])], 9)):
            self.assertEqual(behavior.gitlab_checks(items, suites, pipeline, self.candidate, self.base, configured), ())

    def test_gitlab_report_and_summary_need_complete_unambiguous_attribution(self):
        counts = dict(name="focus", total_count=1, success_count=1, failed_count=0, skipped_count=0, error_count=0)
        full = {"test_suites": [dict(counts, test_cases=[{"status": "success"}])]}
        summary = {"test_suites": [dict(counts, build_ids=[21], suite_error=None)]}
        self.assertEqual(behavior.gitlab_suites(full, summary)[0]["build_ids"], [21])
        contradictory = {"test_suites": [dict(counts, test_cases=[{"status": "failed"}])]}
        self.assertEqual(behavior.gitlab_suites(contradictory, summary), [])
        self.assertEqual(behavior.gitlab_suites(full, {"test_suites": summary["test_suites"] * 2}), [])
        self.assertEqual(behavior.gitlab_suites(full, {"test_suites": [dict(counts, total_count=2)]}), [])
        truncated = dict(counts, name="truncated", total_count=2, test_cases=[{"status": "success"}])
        owned = dict(counts, name="truncated", total_count=2, build_ids=[21], suite_error=None)
        self.assertEqual(behavior.gitlab_suites({"test_suites": [*full["test_suites"], truncated]},
                                                {"test_suites": [*summary["test_suites"], owned]}), [])

    def test_gitlab_stage_and_job_names_do_not_alias_another_producer(self):
        selectors = {"integration tests/api/regression": ["loader", "same"]}
        self.assertEqual(behavior.settings(selectors, False, set()), selectors)
        job = dict(stage="integration tests/api", name="regression", id=21, pipeline={"id": 9},
                   commit={"id": self.candidate}, allow_failure=False, status="success")
        suite = dict(build_ids=[21], test_cases=[dict(classname=f"{self.base}:loader", name="same", status="success")])
        self.assertEqual(behavior.gitlab_checks([job], [suite], 9, self.candidate, self.base, selectors), ())

    def test_operator_must_explicitly_approve_a_required_github_producer(self):
        with self.assertRaisesRegex(ValueError, "required checks"):
            behavior.settings({"42/check": "exact-case"}, True, {"43/check"})
        self.assertEqual(behavior.settings({"42/check": "exact-case"}, True, {"42/check"}),
                         {"42/check": "exact-case"})
