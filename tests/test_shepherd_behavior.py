from dataclasses import replace
import unittest
from unittest.mock import Mock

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

        def check(head, run_id, outcome):
            marker = f"assay-regression-result/v1/{head}/{self.base}/{run_id}/{selector}/{outcome}"
            return dict(run, id=run_id, head_sha=head, conclusion=outcome, output={"text": marker})

        failed = check(self.parent, 81, "failure")
        before = behavior.github_checks([failed], self.parent, self.base, configured)
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate, checks=before)}
        passed = check(self.candidate, 82, "success")
        after = behavior.github_checks([passed], self.candidate, self.base, configured)
        candidate = replace(self.snap, behavior=after)
        verified = behavior.evidence(record, candidate)
        self.assertIn(f"failed on parent `{self.parent}` and passed on candidate `{self.candidate}`", verified)

        setup_failure = dict(failed, output={"text": "Failed to provision runner."})
        unexecuted = behavior.github_checks([setup_failure], self.parent, self.base, configured)
        record["behavior_parent"]["checks"] = unexecuted
        self.assertIn("unproven", behavior.evidence(record, candidate))
        record["behavior_parent"]["checks"] = before

        for irrelevant in (dict(passed, external_id="unrelated"), dict(passed, conclusion="skipped"),
                           dict(passed, output=failed["output"]), dict(passed, id=83),
                           dict(passed, head_sha=self.parent), dict(passed, app={"id": 44}),
                           dict(passed, external_id=behavior.EXTERNAL_ID_PREFIX + "e"*40 + "/" + selector)):
            with self.subTest(irrelevant=irrelevant):
                result = behavior.github_checks([irrelevant], self.candidate, self.base, configured)
                self.assertIn("unproven", behavior.evidence(record, replace(self.snap, behavior=result)))
        self.assertIn("unproven", behavior.evidence(record, replace(self.snap, base="d"*40, behavior=after)))

    def test_a_targeted_case_that_newly_fails_on_the_candidate_withholds_evidence(self):
        fixed, broken = ("42/first", "loader/a"), ("42/second", "loader/b")
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate,
                                          checks=[(*fixed, "failure"), (*broken, "success")])}
        after = replace(self.snap, behavior=((*fixed, "success"), (*broken, "failure")))
        receipt = behavior.evidence(record, after)
        self.assertNotIn("Behavior evidence:", receipt)
        self.assertIn("failed on candidate", receipt)
        self.assertIn("loader/b", receipt)
        # A passing case that has no usable result on the candidate, missing or ambiguous, cannot be cleared,
        # and the receipt says it was not observed rather than that the candidate broke it.
        for unknown in (((*fixed, "success"),), ((*fixed, "success"), (*broken, "success"), (*broken, "failure"))):
            with self.subTest(unknown=unknown):
                receipt = behavior.evidence(record, replace(self.snap, behavior=unknown))
                self.assertNotIn("Behavior evidence:", receipt)
                self.assertIn("loader/b", receipt)
                self.assertIn("no unique result on candidate", receipt)
                self.assertNotIn("failed on candidate", receipt)
        # A case the operator no longer selects does not count against the cases still configured.
        receipt = behavior.evidence(record, replace(self.snap, behavior=((*fixed, "success"),)),
                                    configured={fixed[0]: fixed[1]})
        self.assertIn("Behavior evidence:", receipt)
        self.assertNotIn("loader/b", receipt)

    def test_no_verdict_unless_every_configured_case_has_a_parent_and_a_candidate_result(self):
        fixed, unread = ("42/first", "loader/a"), ("42/second", "loader/b")
        configured = {fixed[0]: fixed[1], unread[0]: unread[1]}
        # B's parent result is missing, for example its artifact could not be read.
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate,
                                          checks=[(*fixed, "failure")])}
        for candidate in ("failure", "success"):
            with self.subTest(candidate=candidate):
                after = replace(self.snap, behavior=((*fixed, "success"), (*unread, candidate)))
                receipt = behavior.evidence(record, after, configured)
                self.assertNotIn("Behavior evidence:", receipt)
                self.assertIn("no unique result on parent", receipt)
                self.assertIn("loader/b", receipt)
        # A case that fails on both sides was not fixed, so another fixed case cannot stand for it.
        record["behavior_parent"]["checks"] = [(*fixed, "failure"), (*unread, "failure")]
        after = replace(self.snap, behavior=((*fixed, "success"), (*unread, "failure")))
        self.assertNotIn("Behavior evidence:", behavior.evidence(record, after, configured))

    def test_gitlab_requires_a_matching_receipt_from_one_exact_pipeline_job(self):
        selector = ["loader", "reject_missing_key"]
        configured = {"test/focus": selector}
        job = dict(stage="test", name="focus", id=21, pipeline={"id": 9},
                   commit={"id": self.candidate}, allow_failure=False, status="success")
        receipt = dict(schema=1, job_id=21, pipeline_id=9, head=self.candidate, target=self.base,
                       selector=selector, outcome="success")
        read = Mock(return_value=receipt)
        checks = behavior.gitlab_checks([job], 9, self.candidate, self.base, configured, read)
        self.assertEqual(checks, (("test/focus", '["loader", "reject_missing_key"]', "success"),))
        read.assert_called_once_with(21)
        for items in ([job, dict(job, id=22, status="running")], [job, job],
                      [dict(job, status="skipped")], [dict(job, allow_failure=True)],
                      [dict(job, stage="test/focus", name="")], [dict(job, commit={"id": self.parent})],
                      [dict(job, pipeline={"id": 10})]):
            with self.subTest(items=items):
                read.reset_mock()
                self.assertEqual(behavior.gitlab_checks(items, 9, self.candidate, self.base, configured, read), ())
                read.assert_not_called()

        for wrong in (None, dict(receipt, outcome="failure"), dict(receipt, target="d"*40),
                      dict(receipt, selector=["loader/reject", "missing_key"]),
                      dict(receipt, job_id=20), dict(receipt, pipeline_id=10), dict(receipt, schema=True)):
            with self.subTest(receipt=wrong):
                read.return_value = wrong
                self.assertEqual(behavior.gitlab_checks([job], 9, self.candidate, self.base, configured, read), ())

        parent_job = dict(job, id=18, commit={"id": self.parent}, status="failed")
        read.return_value = dict(receipt, job_id=18, head=self.parent, outcome="failure")
        before = behavior.gitlab_checks([parent_job], 9, self.parent, self.base, configured, read)
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate, checks=before)}
        self.assertIn("failed on parent", behavior.evidence(record, replace(self.snap, behavior=checks)))
        self.assertIn("unproven", behavior.evidence(record, self.snap))

    def test_operator_must_explicitly_approve_a_required_github_producer(self):
        with self.assertRaisesRegex(ValueError, "required checks"):
            behavior.settings({"42/check": "exact-case"}, True, {"43/check"})
        self.assertEqual(behavior.settings({"42/check": "exact-case"}, True, {"42/check"}),
                         {"42/check": "exact-case"})

    def test_targeted_paths_are_read_only_when_targeted_checks_are_on(self):
        # Review of 52a0ea2 (low, Disabled configuration): a malformed value stopped a worker that does not use it.
        self.assertEqual(behavior.evidence_paths_setting("not json", {}, ["src/service.py"]), frozenset())
        with self.assertRaises(ValueError):
            behavior.evidence_paths_setting("not json", {"42/c": "x"}, ["src/service.py"])
        self.assertEqual(behavior.evidence_paths_setting('["tests/cases.py"]', {"42/c": "x"}, ["src/service.py"]),
                         frozenset({"tests/cases.py"}))

    def test_long_case_names_are_truncated_with_a_marker_not_dropped(self):
        # Follow-up from #104 (low): names over 512 bytes left the receipt without any case.
        cases = [(f"42/{'p' * 110}{index}", "é" * 120) for index in range(8)]
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate,
                                          checks=[(*case, "failure") for case in cases])}
        receipt = behavior.evidence(record, replace(self.snap, behavior=tuple((*case, "success") for case in cases)))
        self.assertIn("Behavior evidence: 8 targeted checks", receipt)
        self.assertIn("Matching checks: ", receipt)
        self.assertIn("p" * 50, receipt)
        self.assertIn("more (truncated)", receipt)
        listed = receipt.split("Matching checks: ", 1)[1]
        self.assertLessEqual(len(listed.encode("utf-8")), 600)
        self.assertEqual(listed.count("`") % 2, 0)  # Every code span is closed.
        self.assertEqual(behavior.summary([], "S."), " S.")  # No cases, and nothing claimed truncated.
        # A single name that cannot fit is counted, without an empty list before it.
        self.assertEqual(behavior.summary([("42/" + "`" * 200, "`" * 200)], "S."), " S. Matching checks: 1 not shown (truncated).")

    def test_pending_or_untrusted_targeted_results_give_no_verdict(self):
        case = ("test/focus", '["loader", "reject"]')
        record = {"behavior_parent": dict(head=self.parent, base=self.base, candidate=self.candidate,
                                          checks=[(*case, "failure")])}
        after = replace(self.snap, behavior=((*case, "success"),))
        self.assertIn("Behavior evidence:", behavior.evidence(record, after))
        for status, text in (("pending", "pending"), ("untrusted-config", "target branch"),
                             ("untrusted-variables", "pipeline variables"), ("untrusted-source", "push or a merge"),
                             ("untrusted-age", "created after"), ("untrusted-target", "target branch")):
            with self.subTest(candidate=status):
                receipt = behavior.evidence(record, replace(after, behavior_status=status))
                self.assertNotIn("Behavior evidence:", receipt)
                self.assertIn(text, receipt)
            with self.subTest(parent=status):
                stale = {"behavior_parent": dict(record["behavior_parent"], status=status)}
                receipt = behavior.evidence(stale, after)
                self.assertNotIn("Behavior evidence:", receipt)
                self.assertIn(text, receipt)

    def test_files_defining_targeted_checks_are_protected_from_repairs(self):
        declared = behavior.evidence_paths(["src/loader_cases.py", "spec/regression/"], {"42/c": "x"},
                                           ["src/service.py"])
        for path in ("src/loader_cases.py", "spec/regression/data.py", ".github/workflows/ci.yml",
                     ".github/actions/run/action.yml", ".gitlab-ci.yml", ".gitlab/ci/test.yml"):
            with self.subTest(path=path):
                self.assertTrue(behavior.protected(path, declared))
        self.assertFalse(behavior.protected("src/service.py", declared))
        self.assertFalse(behavior.protected("src/loader_cases.pyc", declared))
        # Targeted checks need the files that define them, and a repair may not be allowed to edit them.
        with self.assertRaisesRegex(ValueError, "SHEPHERD_TARGETED_PATHS"):
            behavior.evidence_paths([], {"42/c": "x"}, ["src/service.py"])
        with self.assertRaisesRegex(ValueError, "SHEPHERD_REPAIR_PATHS"):
            behavior.evidence_paths(["src/service.py"], {"42/c": "x"}, ["src/service.py"])
        with self.assertRaisesRegex(ValueError, "SHEPHERD_REPAIR_PATHS"):
            behavior.evidence_paths(["src/"], {"42/c": "x"}, ["src/service.py"])
        # Route folders, scoped fixtures and other printable names can be declared.
        for path in ("app/[id]/page.test.tsx", "tests/@fixtures/", "spec/c++/cases.cc", "tests/two words.py"):
            with self.subTest(path=path):
                self.assertTrue(behavior.protected(path, behavior.evidence_paths([path], {"42/c": "x"}, [])))
        # A directory named without its slash still protects what is under it.
        self.assertTrue(behavior.protected("spec/regression/data.py",
                                           behavior.evidence_paths(["spec/regression"], {"42/c": "x"}, [])))
        for invalid in (["/etc/passwd"], ["../x.py"], ["a//b"], "src/x.py", [""], ["./tests/cases.py"],
                        ["tests/./cases.py"], ["tests/../src/x.py"], ["tests/\nx.py"], ["tests\\x.py"],
                        ["tests/test_*.py"], ["spec/**"], ["tests/case?.py"]):  # Patterns match no path.
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                behavior.evidence_paths(invalid, {"42/c": "x"}, [])
        self.assertEqual(behavior.evidence_paths([], {}, ["src/service.py"]), frozenset())
