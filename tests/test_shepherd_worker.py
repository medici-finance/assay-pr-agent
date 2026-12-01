import contextlib
import fcntl
import io
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr.checks import PYTHON_GRAMMAR
from cursor_pr.config import Project
from cursor_pr.poll import private_result
from cursor_pr.shepherd_forge import Forge, Handoff, Pending, Snapshot
from cursor_pr.shepherd_git import Workspace
from cursor_pr.shepherd_queue import ShepherdQueue
from cursor_pr import shepherd_worker
from cursor_pr.shepherd_worker import Worker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.queue = ShepherdQueue(self.root)
        self.project = Project("github", "https://github.com/org/repo", "org/repo", self.root, frozenset({27}), go_analysis="go-lint")
        self.forge = Mock(project=self.project, targeted={}, targeted_paths=frozenset())
        self.repo = Mock()
        self.repo.changed_paths.return_value = ("src/service.py",)
        self.job = (self.project.key, 12, 32)
        self.queue.commands(*self.job[:2], [(32, 27, "/shepherd")])
        self.snap = Snapshot("a"*40, "b"*40, "work/x", "main", False, (), False)
        self.forge.snapshot.return_value = self.snap
        self.repo.fetch.return_value = self.snap.base
        self.worker = Worker(self.queue, self.forge, self.root, lambda _: self.repo, 6000, 30000, 2, frozenset({"src/service.py", "src/other.py"}))

    def reviewed(self, head, findings=(), state="reviewed", **receipt):
        self.queue.request_review(self.job, head)
        self.assertTrue(self.queue.start_review(self.job, head, 6000, 30000))
        self.queue.reviewed(self.job, head, dict(head=head, state=state, findings=list(findings), **receipt))

    def diagnostic(self, head, message="expected ':'", *, path="src/service.py", preimage=None):
        raw = dict(head=head, state="reviewed", findings=[], checks=[
            dict(tool="python-syntax", state="complete", source="local", preimage=preimage or self.snap.base,
                 grammar=PYTHON_GRAMMAR, findings=[dict(path=path, line=8, rule="python-syntax", message=message)])])
        return private_result(json.dumps(raw), head)["findings"][0]

    def record(self):
        return json.loads(self.worker.path(self.job).read_text())

    def setting_repair(self, before, after):
        root = self.root / "objects"
        root.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args], cwd=root).strip()

        git("init", "-q")
        path = root / "src/service.py"
        path.parent.mkdir()
        path.write_text(before)
        git("add", "src/service.py")
        git("commit", "-qm", "before repair")
        original = git("rev-parse", "HEAD").decode()
        path.write_text(after)
        git("add", "src/service.py")
        git("commit", "-qm", "after repair")
        candidate = git("rev-parse", "HEAD").decode()
        self.snap = replace(self.snap, head=original)
        self.forge.snapshot.return_value = self.snap
        self.repo.repo = root
        self.repo.repair_commit.return_value = candidate
        return candidate, git("diff", original, candidate) + b"\n"

    def test_ci_wait_then_independent_review_then_ready(self):
        self.forge.snapshot.return_value = replace(self.snap, pending=True)
        self.worker.process(self.job)
        self.assertEqual(self.queue.pending_reviews(), [])
        self.forge.snapshot.return_value = self.snap
        self.worker.process(self.job)
        self.assertTrue(self.queue.pending_reviews())
        fetched = self.repo.fetch.call_count
        self.worker.process(self.job)
        self.assertEqual(self.repo.fetch.call_count, fetched)
        self.reviewed(self.snap.head)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "ready")
        self.assertEqual(self.record()["adoption"], {"source": "authorized-human", "actor": 27, "comment": 32})
        self.repo.push.assert_not_called()

    def test_open_policy_finding_hands_off_instead_of_ready(self):
        self.reviewed(self.snap.head, policy_findings=1)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")
        self.assertIn("review-policy", self.record()["reason"])
        self.repo.push.assert_not_called()

    def test_partial_review_and_outstanding_human_do_not_establish_readiness(self):
        self.reviewed(self.snap.head, state="partial")
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")
        self.repo.push.assert_not_called()

    def test_ready_requires_absence_of_human_block(self):
        self.reviewed(self.snap.head)
        self.forge.snapshot.return_value = replace(self.snap, human=True)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")

    @patch("cursor_pr.shepherd_worker.propose")
    def test_ready_receipt_cites_targeted_failure_and_success_for_actual_candidate(self, propose):
        check = ("42/targeted", "loader/reject_missing_key")
        self.forge.targeted = {check[0]: check[1]}
        self.snap = replace(self.snap, behavior=((*check, "failure"),))
        self.forge.snapshot.return_value = self.snap
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        candidate = "c"*40
        self.repo.repair_commit.return_value = candidate
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        self.forge.snapshot.return_value = replace(self.snap, head=candidate, behavior=((*check, "success"),))
        self.reviewed(candidate)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "ready")
        self.assertIn(f"failed on parent `{self.snap.head}` and passed on candidate `{candidate}`",
                      self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_second_repair_keeps_the_original_failing_parent_as_baseline(self, propose):
        check = ("42/targeted", "loader/reject_missing_key")
        self.forge.targeted = {check[0]: check[1]}
        parent = self.snap.head
        self.snap = replace(self.snap, behavior=((*check, "failure"),))
        self.forge.snapshot.return_value = self.snap
        self.reviewed(parent, [self.diagnostic(parent)])
        first, second = "c"*40, "e"*40
        self.repo.repair_commit.return_value = first
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        # The first candidate fixes the case, but a reviewer finding asks for another repair.
        self.forge.snapshot.return_value = replace(self.snap, head=first, behavior=((*check, "success"),))
        self.reviewed(first, [self.diagnostic(first, "unexpected indent")])
        self.repo.repair_commit.return_value = second
        self.worker.process(self.job)
        self.assertEqual(self.record()["behavior_parent"]["head"], parent)
        self.forge.snapshot.return_value = replace(self.snap, head=second, behavior=((*check, "success"),))
        self.reviewed(second)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "ready")
        self.assertIn(f"failed on parent `{parent}` and passed on candidate `{second}`", self.record()["reason"])

    def test_receipt_ignores_baseline_cases_the_operator_no_longer_selects(self):
        kept, dropped = ("42/kept", "loader/a"), ("42/dropped", "loader/b")
        self.forge.targeted = {kept[0]: kept[1]}
        record = {"behavior_parent": {"head": "d"*40, "base": self.snap.base, "candidate": self.snap.head,
                                      "checks": [(*kept, "failure"), (*dropped, "success")]}}
        self.worker.finish(self.job, record, "ready", "Ready.", replace(self.snap, behavior=((*kept, "success"),)))
        self.assertIn("Behavior evidence:", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_a_pending_parent_baseline_is_read_once_more_before_the_repair(self, propose):
        check = ("42/targeted", "loader/reject_missing_key")
        self.forge.targeted = {check[0]: check[1]}
        self.snap = replace(self.snap, behavior=((*check, "failure"),))
        pending = replace(self.snap, behavior=(), behavior_status="pending")
        # The consistency checks before the repair see the full read; the baseline read times out once.
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        self.repo.repair_commit.return_value = "c"*40
        propose.return_value = Mock(status="proposed", patch=b"patch")
        reads = []

        def snapshot(number, **options):
            reads.append(options.get("targeted_deadline"))
            return pending if len(reads) == 3 else self.snap  # The third read is the baseline.

        self.forge.snapshot.side_effect = snapshot
        self.worker.process(self.job)
        baseline = self.record()["behavior_parent"]
        self.assertEqual((baseline["checks"], baseline["status"]), ([list((*check, "failure"))], ""))
        # Review of eed31fb (medium, Expired retry): the one extra read has its own fresh budget, once,
        # since the first read usually went pending by spending its own. The total wait stays bounded.
        from cursor_pr.shepherd_forge import Budget
        self.assertIsInstance(reads[2], Budget)
        self.assertIsInstance(reads[3], Budget)
        self.assertIsNot(reads[2], reads[3])
        self.assertIsNone(reads[3].until)  # Not started before the second read's own targeted reads.
        self.assertEqual(len(reads), 4)  # At most one extra read per repair.

    @patch("cursor_pr.shepherd_worker.propose")
    def test_a_kept_baseline_is_not_read_again(self, propose):
        check = ("42/targeted", "loader/reject_missing_key")
        self.forge.targeted = {check[0]: check[1]}
        parent = self.snap.head
        self.snap = replace(self.snap, behavior=((*check, "failure"),))
        self.forge.snapshot.return_value = self.snap
        self.reviewed(parent, [self.diagnostic(parent)])
        first, second = "c"*40, "e"*40
        self.repo.repair_commit.return_value = first
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        # Repairing our own candidate keeps the original baseline, so a pending read of it is not retried.
        self.forge.snapshot.return_value = replace(self.snap, head=first, behavior=(), behavior_status="pending")
        self.reviewed(first, [self.diagnostic(first, "unexpected indent")])
        self.repo.repair_commit.return_value = second
        self.forge.snapshot.reset_mock()
        self.worker.process(self.job)
        self.assertEqual(self.record()["behavior_parent"]["head"], parent)
        self.assertEqual(self.forge.snapshot.call_count, 3)  # Start, before the proposal, before the push.

    def repair_changing(self, propose, changed):
        check = ("42/targeted", "loader/reject_missing_key")
        self.forge.targeted = {check[0]: check[1]}
        self.forge.targeted_paths = frozenset({"src/loader_cases.py"})
        self.snap = replace(self.snap, behavior=((*check, "failure"),))
        self.forge.snapshot.return_value = self.snap
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        self.repo.repair_commit.return_value = "c"*40
        self.repo.changed_paths.return_value = changed
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        self.repo.changed_paths.assert_called_once_with(self.snap.head, "c"*40)
        return self.record()

    @patch("cursor_pr.shepherd_worker.propose")
    def test_repair_that_changes_a_declared_targeted_check_file_is_handed_off(self, propose):
        record = self.repair_changing(propose, ("src/service.py", "src/loader_cases.py"))
        self.assertEqual(record["state"], "blocked")
        self.assertIn("defines a targeted check", record["reason"])
        self.repo.push.assert_not_called()

    @patch("cursor_pr.shepherd_worker.propose")
    def test_repair_that_changes_a_ci_definition_is_handed_off(self, propose):
        record = self.repair_changing(propose, (".github/workflows/ci.yml",))
        self.assertEqual(record["state"], "blocked")
        self.assertIn("defines a targeted check", record["reason"])
        self.repo.push.assert_not_called()

    def test_disabling_targeted_behavior_omits_old_journal_evidence(self):
        record = {"behavior_parent": {"head": "d"*40, "base": self.snap.base,
                                      "candidate": self.snap.head, "checks": []}}
        self.worker.finish(self.job, record, "blocked", "Stopped.", self.snap)
        self.assertEqual(self.record()["reason"], "Stopped.")
        self.assertNotIn("Behavior evidence", self.forge.notice.call_args.args[1])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_repair_records_one_push_and_requests_independent_candidate_review(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        self.repo.repair_commit.return_value = new = "c"*40
        companion = b"--- a/src/other.py\n+++ b/src/other.py\n@@ -1 +1 @@\n-old()\n+new()\n"
        def repair(*args, reserve, **kwargs):
            self.assertEqual(kwargs["allowed_paths"], {"src/service.py", "src/other.py"})
            self.assertEqual(kwargs["trigger_paths"], {"src/service.py"})
            self.assertTrue(reserve(340))
            return Mock(status="proposed", patch=companion)
        propose.side_effect = repair
        self.worker.process(self.job)
        self.repo.repair_commit.assert_called_once_with(self.snap.head, companion)
        self.repo.push.assert_called_once_with(self.snap, new)
        self.assertEqual(self.queue.usage(self.job), (1, 6340))
        self.assertTrue(self.queue.pending_reviews())
        self.assertEqual(self.record()["commits"], [new])
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.reviewed(new)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "ready")

    @patch("cursor_pr.shepherd_worker.propose")
    def test_repeat_setting_group_keeps_shifted_locations_and_hands_off_without_another_edit(self, propose):
        group = dict(id="c" * 64, old="OLD_SETTING", new="NEW_SETTING", incomplete=False,
                     reference_count=3, references=[dict(path="src/service.py", line=line) for line in (3, 4, 5)])
        before = 'import os\n\nos.getenv("OLD_SETTING")\nos.getenv("OLD_SETTING")\nos.getenv("OLD_SETTING")\n'
        new, patch_bytes = self.setting_repair(before, before.replace("OLD_SETTING", "NEW_SETTING", 1))
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, "wrong result")], setting_groups=[group])

        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(340))
            return Mock(status="proposed", path="src/service.py", patch=patch_bytes)

        propose.side_effect = repair
        self.worker.process(self.job)
        self.repo.push.assert_called_once()
        shifted = dict(group, new="new_setting", incomplete=True, reference_count=2,
                       references=[dict(path="src/service.py", line=line) for line in (12, 13)])
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.reviewed(new, [self.diagnostic(new, "remaining issue")], setting_groups=[shifted])
        self.worker.process(self.job)
        record = self.record()
        self.assertEqual(("blocked", [shifted]), (record["state"], record["remaining_setting_groups"]))
        self.assertIn("src/service.py `:12", record["reason"])
        self.assertIn("coverage was incomplete", record["reason"])
        self.assertEqual((1, 12340), self.queue.usage(self.job))
        propose.assert_called_once()

    @patch("cursor_pr.shepherd_worker.propose")
    def test_unrelated_same_line_repair_does_not_claim_a_setting_group(self, propose):
        group = dict(id="c" * 64, old="OLD_SETTING", new="NEW_SETTING", incomplete=False,
                     reference_count=1, references=[dict(path="src/service.py", line=3)])
        before = 'import os\n\nvalue = lookup(os.getenv("OLD_SETTING"), timeout=0)\n'
        new, patch_bytes = self.setting_repair(before, before.replace("timeout=0", "timeout=30"))
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, "unrelated wrong result")], setting_groups=[group])

        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(340))
            return Mock(status="proposed", path="src/service.py", patch=patch_bytes)

        propose.side_effect = repair
        self.worker.process(self.job)
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.reviewed(new, setting_groups=[group])
        self.worker.process(self.job)
        self.assertEqual("ready", self.record()["state"])
        self.assertEqual((1, 12340), self.queue.usage(self.job))
        propose.assert_called_once()

    def test_projection_change_while_checking_head_defers_push_and_preserves_budget(self):
        policy = self.root / "settings.json"
        original = {"schema": 1, "revision": 1, "enabled": True}
        policy.write_text(json.dumps(original))
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        def snapshot(*args):
            if self.forge.snapshot.call_count == 2:
                policy.write_text(json.dumps(original | {"revision": 2, "enabled": False}))
            return self.snap
        self.forge.snapshot.side_effect = snapshot
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.root), SHEPHERD_SETTINGS_FILE=str(policy)):
            self.worker.run_job(self.job)
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.active(), [self.job])
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    @patch("cursor_pr.shepherd_worker.propose")
    def test_reload_during_journal_save_discards_candidate_without_refunding_inference(self, propose):
        policy = self.root / "settings.json"
        value = {"schema": 1, "revision": 1, "enabled": True}
        policy.write_text(json.dumps(value))
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, "fix it")])
        self.repo.repair_commit.return_value = "c"*40
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(40))
            return Mock(status="proposed", patch=b"p")
        propose.side_effect = repair
        save = self.worker.save
        def reload(job, record):
            save(job, record)
            if "candidate" in record:
                policy.write_text(json.dumps(value | {"revision": 2}))
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.root), SHEPHERD_SETTINGS_FILE=str(policy)), \
             patch.object(self.worker, "save", side_effect=reload), patch.object(self.queue, "admit_push") as admit:
            self.worker.run_job(self.job)
            admit.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertNotIn("candidate", self.record())
        self.assertNotIn("repaired_feedback", self.record())
        self.assertEqual(self.queue.active(), [self.job])
        self.assertEqual(self.queue.usage(self.job), (1, 6040))

    @patch("cursor_pr.shepherd_worker.propose")
    def test_reservation_holds_the_settings_revision_lock(self, propose):
        import fcntl
        policy = self.root / "settings.json"
        policy.write_text(json.dumps({"schema": 1, "revision": 1, "enabled": True}))
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, "fix it")])
        held = []
        reserve_ledger = self.queue.reserve
        def ledger(*args, **kwargs):
            descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(descriptor)
            return reserve_ledger(*args, **kwargs)
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(40))
            return Mock(status="needs-human")
        propose.side_effect = repair
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.root), SHEPHERD_SETTINGS_FILE=str(policy)), \
             patch.object(self.queue, "reserve", side_effect=ledger):
            self.worker.run_job(self.job)
        self.assertEqual(held, [True])

    def test_admitted_push_finishes_when_settings_change_after_admission(self):
        settings = self.root / "settings.json"
        original = {"schema": 1, "revision": 1, "enabled": True}
        settings.write_text(json.dumps(original))
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = candidate = "c"*40
        admit = self.queue.admit_push
        def reload(*args, **kwargs):
            # A second process cannot accept a different revision during this admission.
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(directory)
            granted = admit(*args, **kwargs)
            settings.write_text(json.dumps(original | {"revision": 2, "enabled": False}))
            return granted
        with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(self.root), SHEPHERD_SETTINGS_FILE=str(settings)), \
             patch.object(self.queue, "admit_push", side_effect=reload):
            self.worker.run_job(self.job)
        self.repo.push.assert_called_once_with(self.snap, candidate)
        self.assertIn("Readiness requires an independent review", self.forge.notice.call_args.args[-1])
        self.assertNotIn("Independent review requested", self.forge.notice.call_args.args[-1])
        self.assertNotIn("candidate", self.record())
        self.assertEqual(self.record()["commits"], [candidate])

    def test_moved_head_and_uncertain_prior_push(self):
        self.worker.process(self.job)
        self.forge.snapshot.return_value = replace(self.snap, head="c"*40)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")
        self.repo.push.assert_not_called()

    def test_merge_current_rechecks_stop_before_push(self):
        self.reviewed(self.snap.head)
        self.repo.fetch.return_value = "d"*40
        def stop(*args):
            self.queue.commands(*self.job[:2], [(33, 27, "/shepherd stop")])
            return "c"*40
        self.repo.merge_base_tip.side_effect = stop
        self.worker.process(self.job)
        self.repo.push.assert_not_called()
        self.forge.notice.assert_not_called()

    def test_pending_ci_blocks_merge_current(self):
        self.forge.snapshot.return_value = replace(self.snap, pending=True)
        self.repo.fetch.return_value = "d"*40
        self.worker.process(self.job)
        self.repo.merge_base_tip.assert_not_called()
        self.repo.push.assert_not_called()

    def test_busy_handoff_is_retried_instead_of_ending_the_worker(self):
        import sqlite3
        with patch.object(self.queue, "request_review", side_effect=sqlite3.OperationalError("locked")), \
             self.assertLogs("cursor_pr.shepherd_worker", level="WARNING"):
            self.worker.run_job(self.job)
        self.assertEqual(self.queue.active(), [self.job])

    def test_busy_admission_restores_the_journal_and_retries_the_push(self):
        import sqlite3
        self.reviewed(self.snap.head)
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        with patch.object(self.queue, "admit_push", side_effect=sqlite3.OperationalError("locked")), \
             self.assertLogs("cursor_pr.shepherd_worker", level="WARNING"):
            self.worker.run_job(self.job)
        self.assertNotIn("candidate", self.record())
        self.assertNotIn("merged", self.record())
        self.repo.push.assert_not_called()
        self.worker.run_job(self.job)
        self.repo.push.assert_called_once()

    def test_candidate_saved_before_admission_resumes_after_restart(self):
        self.reviewed(self.snap.head)
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        class Crash(Exception):
            pass
        with patch.object(self.queue, "admit_push", side_effect=Crash):
            with self.assertRaises(Crash):
                self.worker.process(self.job)
        self.assertEqual(self.record()["candidate"], "c"*40)
        self.worker.run_job(self.job)
        self.assertEqual(self.queue.active(), [self.job])
        self.repo.push.assert_called_once()

    def test_candidate_admitted_before_a_crash_is_never_pushed_again(self):
        self.reviewed(self.snap.head)
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        class Crash(Exception):
            pass
        self.repo.push.side_effect = Crash
        with self.assertRaises(Crash):
            self.worker.process(self.job)
        self.repo.push.side_effect = None
        self.repo.push.reset_mock()
        self.worker.run_job(self.job)
        self.repo.push.assert_not_called()
        self.assertIn("uncertain", self.record()["reason"])

    def test_unwritable_journal_still_publishes_the_terminal_receipt(self):
        with patch.object(self.worker, "save", side_effect=PermissionError("read-only")), \
             self.assertLogs("cursor_pr.shepherd_worker", level="WARNING"):
            self.worker.finish(self.job, {}, "blocked", "Stopped.", None)
        self.forge.notice.assert_called_once()
        self.assertEqual(self.queue.active(), [])

    def test_busy_usage_read_does_not_lose_the_terminal_state(self):
        import sqlite3
        with patch.object(self.queue, "usage", side_effect=sqlite3.OperationalError("locked")), \
             self.assertLogs("cursor_pr.shepherd_worker", level="WARNING"):
            self.worker.finish(self.job, {}, "blocked", "Stopped.", None)
        self.assertEqual(self.queue.active(), [])

    def test_human_decision_stops_even_with_actionable_evidence(self):
        self.forge.snapshot.return_value = replace(self.snap, human=True, evidence=("failed CI",))
        self.worker.process(self.job)
        self.repo.fetch.assert_not_called()
        self.assertEqual(self.record()["state"], "blocked")

    def test_recorded_stop_during_final_network_read_refuses_admission(self):
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        def snapshots(*unused):
            if self.forge.snapshot.call_count == 2:
                self.queue.commands(*self.job[:2], [(33, 27, "/shepherd stop")])
            return self.snap
        self.forge.snapshot.side_effect = snapshots
        self.worker.process(self.job)
        self.repo.push.assert_not_called()

    def test_unconfirmed_push_is_reconciled_before_fresh_review(self):
        self.repo.fetch.return_value = "d"*40
        new = self.repo.merge_base_tip.return_value = "c"*40
        self.repo.push.side_effect = Handoff("Connection lost.")
        self.worker.process(self.job)
        self.assertEqual(self.record()["candidate"], new)
        self.forge.snapshot.return_value = replace(self.snap, head=new, pending=True)
        self.repo.fetch.return_value = self.snap.base
        self.worker.process(self.job)
        self.assertEqual(self.record()["expected"], new)
        self.assertIn("git revert -m 1", self.record()["undo"])
        self.assertTrue(self.queue.pending_reviews())
        self.repo.push.assert_called_once()

    def test_protected_branch_and_bad_journal_produce_terminal_receipt(self):
        self.forge.snapshot.side_effect = Handoff("A maintainer must update this protected source branch.")
        self.worker.process(self.job)
        self.assertIn("protected", self.forge.notice.call_args.args[-1])
        other = self.job[:2] + (100,)
        self.queue.commands(*self.job[:2], [(100, 27, "/shepherd")])
        self.worker.path(other).write_text("bad json")
        self.worker.run_job(other)
        self.assertEqual(json.loads(self.worker.path(other).read_text())["state"], "blocked")

    @patch("cursor_pr.shepherd_worker.propose")
    def test_stale_forge_head_after_own_push_waits(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        new = self.repo.repair_commit.return_value = "c"*40
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        self.repo.push.assert_called_once()
        # The forge still reports the replaced head for a moment.
        self.worker.process(self.job)
        self.assertEqual(self.queue.active(), [self.job])
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.reviewed(new)
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "ready")
        self.assertNotIn("previous", self.record())

    @patch("cursor_pr.shepherd_worker.propose")
    def test_reset_to_the_replaced_head_after_confirmation_is_another_writer(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        new = self.repo.repair_commit.return_value = "c"*40
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.worker.process(self.job)
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.worker.process(self.job)
        self.forge.snapshot.return_value = self.snap
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")

    @patch("cursor_pr.shepherd_worker.propose")
    def test_raw_ci_summary_and_thread_are_advisory(self, propose):
        self.forge.snapshot.return_value = replace(
            self.snap, evidence=("Failed test cases: Suite/test_x", "Please fix this"), ci_identities=("job-a",))
        self.reviewed(self.snap.head)
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertEqual(self.record()["state"], "blocked")
        self.assertIn("advisory", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_same_finding_without_corroborating_provenance_never_funds_or_pushes(self, propose):
        finding = self.diagnostic(self.snap.head)
        raw = {key: value for key, value in finding.items() if key != "provenance"}
        report = dict(head=self.snap.head, state="reviewed", checks=[],
                      findings=[dict(raw, evidence="verified", verification_status="confirmed")])
        advice, = private_result(json.dumps(report), self.snap.head)["findings"]
        self.assertEqual({key: value for key, value in advice.items() if key != "provenance"}, raw)
        self.reviewed(self.snap.head, [advice])
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertEqual(self.record()["state"], "blocked")
        self.assertIn("advisory", self.record()["reason"])

    def test_corroborated_findings_allow_target_sync_and_re_review(self):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        moved = replace(self.snap, base="d" * 40)
        self.forge.snapshot.return_value = moved
        self.repo.fetch.return_value = self.snap.base
        candidate = self.repo.merge_base_tip.return_value = "c" * 40
        self.worker.process(self.job)
        self.repo.push.assert_called_once_with(moved, candidate)
        self.assertEqual(self.queue.pending_reviews()[0][3], candidate)
        self.assertEqual(self.queue.usage(self.job), (0, 6000))

    def test_known_advisory_cannot_be_bypassed_by_synchronizing_a_behind_branch(self):
        self.reviewed(self.snap.head, ["legacy finding"])
        self.repo.fetch.return_value = "d" * 40
        self.worker.process(self.job)
        self.repo.merge_base_tip.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertEqual(self.record()["state"], "blocked")

    def test_dropped_findings_cannot_be_bypassed_by_target_synchronization(self):
        self.reviewed(self.snap.head, state="findings-dropped")
        self.repo.fetch.return_value = "d" * 40
        self.worker.process(self.job)
        self.repo.merge_base_tip.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertIn("incomplete", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_same_parser_title_and_location_do_not_dismiss_model_advice(self, propose):
        diagnostic = self.diagnostic(self.snap.head)
        advice = {field: value for field, value in diagnostic.items() if field != "provenance"}
        advice["provenance"] = {"source": "model", "head": self.snap.head, "quote_match": "verified"}
        self.reviewed(self.snap.head, [diagnostic, advice])
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertIn("advisory", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_mixed_current_findings_cannot_hide_unresolved_legacy_advice(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head), "legacy finding"])
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertEqual(self.record()["state"], "blocked")

    @patch("cursor_pr.shepherd_worker.propose")
    def test_configured_head_bound_go_producer_cannot_fund_a_repair(self, propose):
        raw = dict(head=self.snap.head, state="reviewed", findings=[], checks=[
            dict(tool="go-analysis", state="complete", evidence_producer="go-lint", findings=[
                dict(path="src/service.py", line=8, rule="lint", message="fix",
                     analyzer="staticcheck", disposition="new")])])
        receipt = private_result(json.dumps(raw), self.snap.head)
        self.assertEqual(receipt["findings"][0]["provenance"]["source"], "ci-reported")
        self.reviewed(self.snap.head, receipt["findings"])
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertIn("advisory", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_corroboration_alone_cannot_widen_permitted_paths(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, path="src/excluded.py")])
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertIn("permitted repair paths", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_moved_head_is_rechecked_before_funding_a_corroborated_finding(self, propose):
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head)])
        self.forge.snapshot.side_effect = [self.snap, replace(self.snap, head="c" * 40)]
        self.worker.process(self.job)
        propose.assert_not_called()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (0, 6000))
        self.assertIn("moved", self.record()["reason"])

    @patch("cursor_pr.shepherd_worker.propose")
    def test_persistent_subset_is_a_handoff(self, propose):
        new = self.repo.repair_commit.return_value = "c"*40
        propose.return_value = Mock(status="proposed", patch=b"patch")
        self.reviewed(self.snap.head, [self.diagnostic(self.snap.head, title) for title in ("one", "two")])
        self.worker.process(self.job)
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.reviewed(new, [self.diagnostic(new, "two")])
        self.worker.process(self.job)
        self.assertEqual(self.record()["state"], "blocked")
        propose.assert_called_once()

    def test_stopped_uncertain_push_reconciles_without_another_review(self):
        self.repo.fetch.return_value = "d"*40
        new = self.repo.merge_base_tip.return_value = "e"*40
        self.repo.push.side_effect = Handoff("Connection lost.")
        self.worker.process(self.job)
        self.queue.commands(*self.job[:2], [(33, 27, "/shepherd stop")])
        self.forge.snapshot.return_value = replace(self.snap, head=new)
        self.forge.last_change_head.return_value = "f"*40
        self.forge.contains_commit.return_value = False
        self.worker.reconcile_inactive()
        self.assertTrue(self.queue.inactive_pushes(self.project.key))
        self.forge.contains_commit.reset_mock()
        self.forge.contains_commit.return_value = True
        with patch("cursor_pr.shepherd_worker.time.time",return_value=self.record()["recheck_after"]+1):
            self.worker.reconcile_inactive()
        self.forge.contains_commit.assert_called_once_with("f"*40, new)
        self.assertIn("Adoption ended", self.forge.notice.call_args.args[-1])
        self.assertIn(new, self.record()["commits"])
        self.assertEqual(self.queue.pending_reviews(), [])
        self.assertEqual(self.queue.inactive_pushes(self.project.key), [])

    def test_invalid_inactive_journal_does_not_stop_the_worker(self):
        self.repo.fetch.return_value = "d"*40
        self.repo.merge_base_tip.return_value = "c"*40
        self.repo.push.side_effect = Handoff("connection lost")
        self.worker.process(self.job)
        self.queue.commands(*self.job[:2], [(90, 27, "/shepherd stop")])
        self.worker.path(self.job).write_text("[]")
        self.worker.reconcile_inactive()
        self.repo.push.assert_called_once()

    def test_invalid_json_type_and_atomic_terminal_reason(self):
        import sqlite3
        self.worker.path(self.job).write_text("[]")
        self.worker.run_job(self.job)
        with sqlite3.connect(self.queue.path) as db:
            reason, status = db.execute("SELECT reason,status FROM outcomes JOIN runs USING(project,number,comment)").fetchone()
        self.assertEqual(status, "blocked")
        self.assertIn("ValueError", reason)


class StartupTests(unittest.TestCase):
    def test_poll_interval_is_checked_before_the_first_cycle(self):
        for value in ("2m", "0", "-5", "", "31536001", str(10**10)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp, "REVIEW_POLL_SECONDS": value}), \
                 patch("sys.argv", ["shepherd_worker"]), patch.object(shepherd_worker, "private_directory") as state, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stopped:
                    shepherd_worker.main()
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(err.getvalue(), "Shepherd configuration: REVIEW_POLL_SECONDS must be an integer from 1 to 31536000\n")
                state.assert_not_called()

    def test_single_poll_and_recheck_do_not_read_the_poll_interval(self):
        class Reached(Exception):
            pass

        for argv in (["--once"], ["--recheck", "12", "34"]):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {"REVIEW_STATE_DIR": tmp, "SHEPHERD_STATE_DIR": tmp,
                                         "REVIEW_POLL_SECONDS": "2m"}), \
                 patch("sys.argv", ["shepherd_worker", *argv]), \
                 patch.object(shepherd_worker, "private_directory", side_effect=Reached):
                with self.assertRaises(Reached):
                    shepherd_worker.main()


class ForgeTests(unittest.TestCase):
    def test_gitlab_verifies_head_pipeline_and_discussion_visibility(self):
        project = Project("gitlab", "https://gitlab.example/group/repo", "group/repo", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "dummy", True, "work/", set())
        self.addCleanup(forge.client.close)
        head = "a"*40
        mr = dict(iid=1, state="opened", source_project_id=12, target_project_id=12, sha=head,
                  source_branch="work/test", target_branch="main", head_pipeline=dict(sha="c"*40, status="success"))
        rows = {"": dict(id=12, visibility="private", default_branch="main"), "/merge_requests/1": mr,
                "/repository/branches/main": dict(commit=dict(id="b"*40)),
                "/repository/branches/work%2Ftest": dict(protected=False, commit=dict(id=head)),
                "/merge_requests/1/reviewers?per_page=100": [],
                "/merge_requests/1/discussions?per_page=100": [dict(notes=[
                    dict(resolvable=True, resolved=False, internal=True, body="private note")])]}
        forge.get = rows.__getitem__
        snap = forge.snapshot(1)
        self.assertTrue(snap.pending)
        self.assertTrue(snap.human)
        self.assertEqual(snap.evidence, ())
        public = dict(resolvable=True,resolved=False,internal=False,system=False,body="handle nil",id=5,
                      position=dict(new_path="f.py",new_line=2))
        rows["/merge_requests/1/discussions?per_page=100"] = [dict(id="thread-A",notes=[public])]
        first = forge.snapshot(1)
        public["position"]["new_path"] = "other.py"
        self.assertNotEqual(first.evidence, forge.snapshot(1).evidence)
        rows["/merge_requests/1/discussions?per_page=100"] = []
        self.assertFalse(forge.snapshot(1).human)
        # A failed pipeline or open discussion is reported first in detailed_merge_status, so a
        # reviewer's requested change is read from the reviewer list too.
        mr["detailed_merge_status"] = "ci_must_pass"
        rows["/merge_requests/1/reviewers?per_page=100"] = [dict(user=dict(id=4), state="requested_changes")]
        self.assertTrue(forge.snapshot(1).human)
        rows["/merge_requests/1/reviewers?per_page=100"] = []
        mr["detailed_merge_status"] = "requested_changes"
        self.assertTrue(forge.snapshot(1).human)
        mr["head_pipeline"]["ref"] = "refs/merge-requests/1/merge"
        with self.assertRaisesRegex(Handoff, "merged-results"):
            forge.snapshot(1)
        mr["state"] = "closed"
        self.assertEqual(forge.last_change_head(1), head)
        old = "e"*40
        rows[f"/repository/merge_base?refs%5B%5D={old}&refs%5B%5D={head}"] = dict(id=old)
        self.assertTrue(forge.contains_commit(head, old))
        mr.update(source_project_id=99)
        with self.assertRaises(Handoff):
            forge.snapshot(1)

    def test_gitlab_targeted_evidence_reads_only_the_exact_job_artifact(self):
        project = Project("gitlab", "https://gitlab.example/g/r", "g/r", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "unused", True, "work/", set(), targeted={"test/focus": ["loader", "reject"]},
                      trust_record=self.trust_record())
        self.addCleanup(forge.client.close)
        head, base = "a"*40, "b"*40
        pipeline = dict(sha=head, id=9, project_id=3, status="success", source="merge_request_event",
                        created_at="2026-06-01T00:00:00.000Z")
        job = dict(id=21, name="focus", stage="test", pipeline={"id": 9}, commit={"id": head},
                   status="success", allow_failure=False)
        path = "/jobs/21/artifacts/assay-regression.json"
        rows = {"/merge_requests/1": dict(iid=1, state="opened", source_project_id=3, target_project_id=3,
                sha=head, target_branch="main", source_branch="work/x", head_pipeline=pipeline),
                "/repository/branches/main": dict(commit={"id": base}),
                "/merge_requests/1/discussions?per_page=100": [],
                "/merge_requests/1/reviewers?per_page=100": [],
                "/pipelines/9/jobs?per_page=100": [job],
                path: dict(schema=1, job_id=21, pipeline_id=9, head=head, target=base,
                           selector=["loader", "reject"], outcome="success")}
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        trusted = {"id": 3, "path_with_namespace": "g/r", "ci_config_path": ".gitlab-ci.yml@g/r:main",
                   "ci_pipeline_variables_minimum_override_role": "no_one_allowed",
                   "restrict_user_defined_variables": True}
        evidence = forge.gitlab_snapshot(1, trusted).behavior
        self.assertEqual(evidence, (("test/focus", '["loader", "reject"]', "success"),))
        self.assertIn(path, [call.args[0] for call in forge.get.call_args_list])
        self.assertFalse(any("test_report" in call.args[0] for call in forge.get.call_args_list))

        forge.get.reset_mock()
        rows["/pipelines/9/jobs?per_page=100"].append(dict(job, id=22, status="running"))
        self.assertEqual(forge.gitlab_snapshot(1, trusted).behavior, ())
        self.assertNotIn(path, [call.args[0] for call in forge.get.call_args_list])

        forge.get.reset_mock()
        pipeline["project_id"] = 4
        self.assertEqual(forge.gitlab_snapshot(1, trusted).behavior, ())
        self.assertNotIn("/pipelines/9/jobs?per_page=100", [call.args[0] for call in forge.get.call_args_list])

    def trust_record(self, since="2026-01-01T00:00:00+00:00"):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory, ignore_errors=True))
        record = directory / "gitlab-trust"
        if since is not None:
            self.observe(record, since)
        return record

    TRUSTED = [".gitlab-ci.yml@g/r:main", "no_one_allowed", True]  # The fixture project's trusted settings.

    def observe(self, record, since, settings=TRUSTED):
        record.write_text(since + "\n" + json.dumps(settings) + "\n")

    def test_gitlab_targeted_evidence_counts_only_pipelines_created_after_trust_was_observed(self):
        # Review of 7647ae7 follow-up (trust check timing): a pipeline that ran before the settings were
        # trusted could have used a source-branch definition or a variable.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        pipeline = rows["/merge_requests/1"]["head_pipeline"]
        self.assertEqual(len(forge.gitlab_snapshot(1, project).behavior), 1)
        for created in ("2025-12-31T23:59:59Z", None, "not a time"):
            with self.subTest(created=created):
                pipeline["created_at"] = created
                snapshot = forge.gitlab_snapshot(1, project)
                self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "untrusted-age"))
        # The worker records when it first sees the trusted settings; earlier pipelines never count.
        forge.trust_record.unlink()
        pipeline["created_at"] = "2026-06-01T00:00:00Z"
        snapshot = forge.gitlab_snapshot(1, project)
        self.assertEqual(snapshot.behavior_status, "untrusted-age")
        self.assertTrue(forge.trust_record.exists())
        # Untrusted settings clear the record, so trusting them again starts a new observation.
        forge.gitlab_snapshot(1, dict(project, ci_config_path=".gitlab-ci.yml"))
        self.assertFalse(forge.trust_record.exists())

    def test_only_project_settings_reset_the_trust_record(self):
        # A manual pipeline on one MR, or an MR targeting another branch, says nothing about the settings.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        recorded = forge.trust_record.read_text()
        rows["/merge_requests/1"]["head_pipeline"]["source"] = "web"
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-source")
        rows["/merge_requests/1"]["head_pipeline"]["source"] = "push"
        rows["/merge_requests/1"]["target_branch"] = "release"
        rows["/repository/branches/release"] = rows["/repository/branches/main"]
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-target")
        self.assertEqual(forge.trust_record.read_text(), recorded)
        rows["/merge_requests/1"]["target_branch"] = "main"
        for settings in (dict(ci_config_path=".gitlab-ci.yml"), dict(restrict_user_defined_variables=False)):
            with self.subTest(settings=settings):
                forge.gitlab_snapshot(1, dict(project, **settings))
                self.assertFalse(forge.trust_record.exists())
                forge.trust_record.write_text(recorded)

    def test_a_trust_record_fault_is_missing_evidence_not_a_failed_snapshot(self):
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        for record in ("not a time", "2026-01-01T00:00:00"):  # Unparsable, or without a time zone.
            with self.subTest(record=record):
                forge.trust_record.write_text(record + "\n" + json.dumps(self.TRUSTED) + "\n")
                self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-age")
                # A damaged record is replaced by a new observation.
                self.assertEqual(datetime.fromisoformat(forge.trust_record.read_text().splitlines()[0]).tzinfo,
                                 timezone.utc)
        forge.trust_record.unlink()
        with patch("cursor_pr.shepherd_forge.durable_private_file", side_effect=OSError("read-only")):
            self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-age")
        with patch.object(Path, "unlink", side_effect=OSError("read-only")):
            self.assertEqual(forge.gitlab_snapshot(1, dict(project, ci_config_path=".gitlab-ci.yml")).behavior_status,
                             "untrusted-config")

    def test_a_pipeline_just_after_the_observation_waits_out_the_clock_margin(self):
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        self.observe(forge.trust_record, "2026-06-01T00:00:00+00:00")
        pipeline = rows["/merge_requests/1"]["head_pipeline"]
        pipeline["created_at"] = "2026-06-01T00:00:30Z"
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-age")
        pipeline["created_at"] = "2026-06-01T00:02:00Z"
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "")

    def test_a_rejection_reason_is_not_masked_by_the_age_check(self):
        # Review of f308111 (low, Masked status): the age check overwrote a manual-pipeline or other-target reason.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        self.observe(forge.trust_record, "2026-07-01T00:00:00+00:00")  # After the pipeline was created.
        pipeline = rows["/merge_requests/1"]["head_pipeline"]
        pipeline["source"] = "web"
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-source")
        pipeline["source"] = "push"
        rows["/merge_requests/1"]["target_branch"] = "release"
        rows["/repository/branches/release"] = rows["/repository/branches/main"]
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-target")
        rows["/merge_requests/1"]["target_branch"] = "main"
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-age")

    def test_the_targeted_budget_starts_after_the_required_reads(self):
        # Review of f308111 (medium, Baseline timeout): slow required reads spent the targeted budget.
        from cursor_pr.shepherd_forge import Budget
        forge, rows, project = self.gitlab_targeted()
        clock = [100.0]

        def get(path, **_):
            if path.endswith("/discussions?per_page=100"):
                clock[0] += 25  # A slow required read.
            return rows[path]

        forge.get = Mock(side_effect=get)
        budget = Budget(forge.TARGETED_SECONDS)
        with patch("cursor_pr.shepherd_forge.time.monotonic", side_effect=lambda: clock[0]):
            snapshot = forge.gitlab_snapshot(1, project, budget)
            self.assertEqual((len(snapshot.behavior), snapshot.behavior_status), (1, ""))
            self.assertEqual(budget.until, 125.0 + forge.TARGETED_SECONDS)
            # A second read of the same head spends what is left of the same budget.
            clock[0] = budget.until + 1
            self.assertEqual(forge.gitlab_snapshot(1, project, budget).behavior_status, "pending")

    def test_a_change_in_the_trusted_settings_starts_a_new_observation(self):
        # Review of f308111 revision (medium, Trust not reset): repointing the pinned ref, even to another
        # branch of this project, and back must not let a pipeline created meanwhile count.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "")
        repointed = dict(project, ci_config_path=".gitlab-ci.yml@g/r:work/x")
        self.assertEqual(forge.gitlab_snapshot(1, repointed).behavior_status, "untrusted-target")
        # Pointed back: the record now dates from this observation, after the pipeline was created.
        self.assertEqual(forge.gitlab_snapshot(1, project).behavior_status, "untrusted-age")

    def test_settings_are_checked_whatever_the_pipeline_state(self):
        # Review of f308111 revision (medium, Settings check gated): a running pipeline, or a merge request
        # that targets another branch, must still let the worker see untrusted settings.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        loose = dict(project, ci_pipeline_variables_minimum_override_role="developer")
        rows["/merge_requests/1"]["head_pipeline"]["status"] = "running"
        forge.gitlab_snapshot(1, loose)
        self.assertFalse(forge.trust_record.exists())
        self.observe(forge.trust_record, "2026-01-01T00:00:00+00:00")
        rows["/merge_requests/1"]["head_pipeline"]["status"] = "success"
        rows["/merge_requests/1"]["target_branch"] = "release"
        rows["/repository/branches/release"] = rows["/repository/branches/main"]
        forge.gitlab_snapshot(1, loose)
        self.assertFalse(forge.trust_record.exists())

    def test_gitlab_targeted_evidence_requires_the_target_branch_ci_configuration(self):
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        self.assertEqual(len(forge.gitlab_snapshot(1, project).behavior), 1)
        # The default, a source-branch ref, another project, or an unreadable setting is not the target branch.
        recorded = forge.trust_record.read_text()
        for config, cause in ((None, "untrusted-config"), ("", "untrusted-config"), (".gitlab-ci.yml", "untrusted-config"),
                              (".gitlab-ci.yml@g/r:work/x", "untrusted-target"),
                              (".gitlab-ci.yml@g/other:main", "untrusted-config"), (".gitlab-ci.yml@g/r", "untrusted-config"),
                              (7, "untrusted-config")):
            with self.subTest(config=config):
                forge.get.reset_mock()
                forge.trust_record.write_text(recorded)
                snapshot = forge.gitlab_snapshot(1, dict(project, ci_config_path=config))
                self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), cause))
                self.assertFalse(any("artifacts" in call.args[0] for call in forge.get.call_args_list))

    def test_gitlab_targeted_evidence_ignores_manually_started_pipelines(self):
        # A pipeline run by hand or through the API can carry variables the trusted job script reads.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        for source in ("push", "merge_request_event"):
            rows["/merge_requests/1"]["head_pipeline"]["source"] = source
            self.assertEqual(len(forge.gitlab_snapshot(1, project).behavior), 1)
        for source in ("web", "api", "trigger", "schedule", "pipeline", None):
            with self.subTest(source=source):
                rows["/merge_requests/1"]["head_pipeline"]["source"] = source
                snapshot = forge.gitlab_snapshot(1, project)
                self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "untrusted-source"))

    def test_gitlab_targeted_evidence_requires_that_nobody_may_set_pipeline_variables(self):
        # git push -o ci.variable=... starts a push pipeline that still carries a variable the job can read.
        forge, rows, project = self.gitlab_targeted()
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        for role in (None, "developer", "maintainer", "owner"):
            with self.subTest(role=role):
                snapshot = forge.gitlab_snapshot(1, dict(project, ci_pipeline_variables_minimum_override_role=role))
                self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "untrusted-variables"))
        # On some GitLab releases the role applies only while user-defined variables are restricted.
        for restricted in (None, False):
            with self.subTest(restricted=restricted):
                snapshot = forge.gitlab_snapshot(1, dict(project, restrict_user_defined_variables=restricted))
                self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "untrusted-variables"))

    def test_no_head_pipeline_is_missing_evidence_not_untrusted(self):
        forge, rows, project = self.gitlab_targeted()
        rows["/merge_requests/1"]["head_pipeline"] = None
        forge.get = Mock(side_effect=lambda path, **_: rows[path])
        snapshot = forge.gitlab_snapshot(1, project)
        self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), ""))

    def test_a_transient_failure_that_repeats_leaves_the_evidence_pending(self):
        forge, rows, project = self.gitlab_targeted()
        path = "/jobs/21/artifacts/assay-regression.json"
        request = httpx.Request("GET", "https://gitlab.example" + path)

        def get(path_, **_):
            if path_ == path:
                raise httpx.HTTPStatusError("busy", request=request, response=httpx.Response(503, request=request))
            return rows[path_]

        forge.get = Mock(side_effect=get)
        snapshot = forge.gitlab_snapshot(1, project)
        self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "pending"))

    def test_gitlab_targeted_reads_share_one_deadline_and_report_pending(self):
        # Follow-up from #104 (medium, Polling Delays): one stalled artifact read after another held a snapshot.
        forge, rows, project = self.gitlab_targeted(("first", "second"))
        clock = [100.0]
        timeouts = []

        def get(path, timeout=None, **_):
            if "artifacts" in path:
                timeouts.append(timeout)
                clock[0] += 30
                raise httpx.ReadTimeout("stalled")
            return rows[path]

        forge.get = Mock(side_effect=get)
        with patch("cursor_pr.shepherd_forge.time.monotonic", side_effect=lambda: clock[0]):
            snapshot = forge.gitlab_snapshot(1, project)
        self.assertEqual((snapshot.behavior, snapshot.behavior_status), ((), "pending"))
        self.assertEqual(len(timeouts), 1)  # The second artifact is not read once the budget is spent.
        self.assertLessEqual(timeouts[0], forge.TARGETED_SECONDS)

    def test_a_transient_targeted_read_is_retried_once(self):
        forge, rows, project = self.gitlab_targeted()
        path = "/jobs/21/artifacts/assay-regression.json"
        request = httpx.Request("GET", "https://gitlab.example" + path)
        for failure, retried in ((httpx.ConnectError("reset", request=request), True),
                                 (httpx.HTTPStatusError("busy", request=request,
                                                        response=httpx.Response(503, request=request)), True),
                                 (httpx.HTTPStatusError("gone", request=request,
                                                        response=httpx.Response(404, request=request)), False)):
            with self.subTest(failure=type(failure).__name__):
                failures = [failure]

                def get(path_, **_):
                    if path_ == path and failures:
                        raise failures.pop()
                    return rows[path_]

                forge.get = Mock(side_effect=get)
                snapshot = forge.gitlab_snapshot(1, project)
                reads = [call.args[0] for call in forge.get.call_args_list].count(path)
                self.assertEqual(reads, 2 if retried else 1)
                self.assertEqual(len(snapshot.behavior), 1 if retried else 0)

    def gitlab_targeted(self, producers=("focus",)):
        project = Project("gitlab", "https://gitlab.example/g/r", "g/r", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "unused", True, "work/", set(),
                      targeted={f"test/{name}": ["loader", name] for name in producers}, trust_record=self.trust_record())
        self.addCleanup(forge.client.close)
        head, base = "a"*40, "b"*40
        pipeline = dict(sha=head, id=9, project_id=3, status="success", source="merge_request_event",
                        created_at="2026-06-01T00:00:00.000Z")
        jobs = [dict(id=21 + index, name=name, stage="test", pipeline={"id": 9}, commit={"id": head},
                     status="success", allow_failure=False) for index, name in enumerate(producers)]
        rows = {"/merge_requests/1": dict(iid=1, state="opened", source_project_id=3, target_project_id=3,
                sha=head, target_branch="main", source_branch="work/x", head_pipeline=pipeline),
                "/repository/branches/main": dict(commit={"id": base}),
                "/merge_requests/1/discussions?per_page=100": [],
                "/merge_requests/1/reviewers?per_page=100": [],
                "/pipelines/9/jobs?per_page=100": jobs}
        for job in jobs:
            rows[f"/jobs/{job['id']}/artifacts/assay-regression.json"] = dict(
                schema=1, job_id=job["id"], pipeline_id=9, head=head, target=base,
                selector=["loader", job["name"]], outcome="success")
        project_row = {"id": 3, "path_with_namespace": "g/r", "ci_config_path": ".gitlab-ci.yml@g/r:main",
                       "ci_pipeline_variables_minimum_override_role": "no_one_allowed",
                       "restrict_user_defined_variables": True}
        return forge, rows, project_row

    def trickling_forge(self, handler):
        """A forge whose targeted reads go to an async transport answering with handler."""
        forge, rows, project = self.gitlab_targeted()
        forge.targeted_client = lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return forge

    def assert_nothing_outlives(self, forge, budget=0.4):
        import threading, time as clock
        threads = threading.active_count()
        started = clock.monotonic()
        with self.assertRaises(Pending):
            forge.targeted_get("/jobs/21/artifacts/assay-regression.json", started + budget)
        # The read was cancelled inside its own event loop: no thread or task is left behind.
        self.assertLess(clock.monotonic() - started, budget + 0.5)
        self.assertLessEqual(threading.active_count(), threads)

    def test_a_trickling_targeted_body_cannot_outlast_the_snapshot_deadline(self):
        # Review of 7647ae7 (medium, Snapshot deadline), and of 45f95f3 (medium, Evidence starvation): a body
        # sent a byte at a time is cancelled at the deadline, not abandoned.
        import asyncio
        served = []

        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(0.05)
                    yield b" "

        async def trickling(request):
            served.append(request)
            return httpx.Response(200, stream=Trickle())

        self.assert_nothing_outlives(self.trickling_forge(trickling))
        self.assertEqual(len(served), 1)  # The trickling body was really served, not a connection failure.

    def test_a_blocking_lookup_in_the_loop_cannot_hold_the_snapshot_past_its_deadline(self):
        # Local review of 8f488a4: name resolution runs in the loop's executor, and asyncio.run waited for it.
        import asyncio, time as clock
        from cursor_pr.shepherd_forge import run_bounded

        async def resolving():
            async with asyncio.timeout(0.2):
                await asyncio.get_running_loop().run_in_executor(None, clock.sleep, 1.5)

        started = clock.monotonic()
        with self.assertRaises(TimeoutError):
            run_bounded(resolving())
        self.assertLess(clock.monotonic() - started, 1.0)

    def test_a_stalled_lookup_does_not_delay_interpreter_exit(self):
        # Review of bc2888e (medium, Shutdown delay): the executor's worker thread was joined at exit.
        import sys, time as clock
        script = """
import asyncio, socket, time
from cursor_pr.bounded import run_bounded
socket.getaddrinfo = lambda *args, **kwargs: time.sleep(60)
async def resolve():
    async with asyncio.timeout(0.2):
        await asyncio.get_running_loop().getaddrinfo("forge.example", 443)
try:
    run_bounded(resolve())
except TimeoutError:
    print("pending", flush=True)
"""
        started = clock.monotonic()
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.strip(), "pending", result.stderr)
        self.assertLess(clock.monotonic() - started, 10)

    def test_a_targeted_client_always_has_a_numeric_timeout(self):
        forge, _, _ = self.gitlab_targeted()
        import asyncio

        async def build():
            async with forge.targeted_client(None) as client:
                return client.timeout.read

        self.assertEqual(asyncio.run(build()), 20)

    def test_trickling_targeted_headers_cannot_outlast_the_snapshot_deadline(self):
        # Review of 45f95f3 (medium, Evidence starvation): a read still waiting for its headers held a thread.
        import asyncio
        served = []

        async def stalling(request):
            served.append(request)
            await asyncio.sleep(30)  # Headers that do not arrive before the deadline.
            return httpx.Response(200, json={})

        forge = self.trickling_forge(stalling)
        for _ in range(6):  # No cap is needed: every read ends at its own deadline.
            self.assert_nothing_outlives(forge, budget=0.2)
        self.assertEqual(len(served), 6)

    def test_distinct_failed_pipeline_jobs_keep_their_run_identity(self):
        project = Project("gitlab", "https://gitlab.example/g/r", "g/r", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "unused", True, "work/", set())
        self.addCleanup(forge.client.close)
        head = "a"*40
        rows = {"/merge_requests/1": dict(iid=1,state="opened",source_project_id=3,target_project_id=3,
                sha=head,target_branch="main",source_branch="work/x",head_pipeline=dict(sha=head,id=9,status="failed")),
                "/repository/branches/main": dict(commit=dict(id="b"*40)), "/merge_requests/1/discussions?per_page=100": [], "/merge_requests/1/reviewers?per_page=100": [],
                "/pipelines/9/test_report": dict(test_suites=[
                    dict(name="tests", build_ids=[11], test_cases=[dict(name="first",status="failed")]),
                    dict(name="lint", build_ids=[20], test_cases=[dict(name="style",status="failed")])]),
                "/pipelines/9/jobs?scope%5B%5D=failed&per_page=100": [dict(name="tests",id=11,allow_failure=False,
                    failure_reason="script_failure")],
                "/pipelines/9/bridges?scope%5B%5D=failed&per_page=100": []}
        forge.get = rows.__getitem__
        suites = rows["/pipelines/9/test_report"]["test_suites"]
        jobs = rows["/pipelines/9/jobs?scope%5B%5D=failed&per_page=100"]
        initial = forge.gitlab_snapshot(1, {"id":3})
        self.assertIn("/first", initial.ci_identities[0])
        # A rerun has a new job id; GitLab lists it behind the same suite.
        jobs[0]["id"] = suites[0]["build_ids"][0] = 12
        repeated = forge.gitlab_snapshot(1, {"id":3})
        self.assertNotEqual(initial.evidence, repeated.evidence)
        self.assertEqual(initial.ci_identities, repeated.ci_identities)
        # A failure reported by another job does not change this job's identity.
        suites[1]["test_cases"][0]["name"] = "other"
        self.assertEqual(initial.ci_identities, forge.gitlab_snapshot(1, {"id":3}).ci_identities)
        suites[0]["test_cases"][0]["name"] = "different"
        self.assertNotEqual(initial.ci_identities, forge.gitlab_snapshot(1, {"id":3}).ci_identities)
        # Parallel shards share a suite: its results are not attributed to one shard, so a
        # sibling shard's changing failure cannot give an unchanged shard a new identity.
        jobs[0]["name"] = "tests 1/2"
        jobs.append(dict(name="tests 2/2", id=13, allow_failure=False, failure_reason="script_failure"))
        suites[0]["build_ids"] = [12, 13]
        sharded = forge.gitlab_snapshot(1, {"id":3}).ci_identities
        suites[0]["test_cases"][0]["name"] = "changed by shard two"
        self.assertEqual(sharded, forge.gitlab_snapshot(1, {"id":3}).ci_identities)
        rows["/pipelines/9/jobs?scope%5B%5D=failed&per_page=100"] = []
        with self.assertRaisesRegex(Handoff, "downstream"):
            forge.gitlab_snapshot(1, {"id":3})

    def test_failed_bridge_beside_a_failed_job_hands_off(self):
        # GitLab's jobs endpoint omits trigger jobs, so a failed downstream pipeline must be
        # read from the bridges endpoint before an ordinary failure counts as repair evidence.
        project = Project("gitlab", "https://gitlab.example/g/r", "g/r", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "unused", True, "work/", set())
        self.addCleanup(forge.client.close)
        head = "a"*40
        bridges = "/pipelines/9/bridges?scope%5B%5D=failed&per_page=100"
        jobs = "/pipelines/9/jobs?scope%5B%5D=failed&per_page=100"
        rows = {"/merge_requests/1": dict(iid=1,state="opened",source_project_id=3,target_project_id=3,
                sha=head,target_branch="main",source_branch="work/x",head_pipeline=dict(sha=head,id=9,status="failed")),
                "/repository/branches/main": dict(commit=dict(id="b"*40)), "/merge_requests/1/discussions?per_page=100": [], "/merge_requests/1/reviewers?per_page=100": [],
                "/pipelines/9/test_report": dict(test_suites=[]),
                jobs: [dict(name="tests",id=11,allow_failure=False,failure_reason="script_failure")],
                bridges: [dict(name="deploy",id=12,allow_failure=False,status="failed")]}
        forge.get = rows.__getitem__
        with self.assertRaisesRegex(Handoff, "downstream"):
            forge.gitlab_snapshot(1, {"id":3})
        rows[bridges][0]["allow_failure"] = True
        self.assertTrue(forge.gitlab_snapshot(1, {"id":3}).evidence)
        rows[bridges] = [dict(name=f"b{i}", id=i, allow_failure=True, status="failed") for i in range(100)]
        with self.assertRaisesRegex(Handoff, "complete set"):
            forge.gitlab_snapshot(1, {"id":3})

    def test_github_checks_bind_app_name_and_sha(self):
        project = Project("github", "https://github.com/org/repo", "org/repo", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "dummy", True, "work/", {"42/tests"})
        self.addCleanup(forge.client.close)
        head, base = "a"*40, "b"*40
        def ref(sha, branch):
            return dict(repo=dict(full_name=project.slug), sha=sha, ref=branch)
        pr = dict(number=1, state="open", head=ref(head, "work/fix"), base=ref(base, "main"))
        check = dict(app=dict(id=42), name="tests", head_sha=head, status="completed", conclusion="success")
        rows = {"": dict(visibility="private", default_branch="main"), "/pulls/1": pr, "/branches/work%2Ffix": dict(protected=False, commit=dict(sha=head)),
                f"/commits/{head}/check-runs?filter=latest&per_page=100": dict(total_count=1, check_runs=[check])}
        forge.get = rows.__getitem__
        review = dict(headRefOid=head, baseRefOid=base, reviewDecision=None,
                      latestOpinionatedReviews=dict(totalCount=0, nodes=[]),
                      reviewThreads=dict(pageInfo=dict(hasNextPage=False), nodes=[]),
                      commits=dict(nodes=[dict(commit=dict(oid=head,statusCheckRollup=dict(state="SUCCESS")))]))
        forge.request = Mock(return_value=dict(data=dict(repository=dict(pullRequest=review))))
        self.assertFalse(forge.snapshot(1).pending)
        check["conclusion"] = "skipped"
        self.assertEqual(forge.snapshot(1).evidence, ())
        review["reviewThreads"]["nodes"] = [dict(isResolved=False, isOutdated=False, path="f.py",
            comments=dict(totalCount=2, nodes=[dict(body="wrong value"), dict(body="looking")]))]
        self.assertEqual(forge.snapshot(1).evidence, ("f.py: wrong value\nlooking",))
        # A correction in a middle reply is part of the evidence, and a truncated thread hands off.
        comments = review["reviewThreads"]["nodes"][0]["comments"]
        comments["nodes"].insert(1, dict(body="actually keep it; fix the null check"))
        comments["totalCount"] = 3
        self.assertEqual(forge.snapshot(1).evidence,
                         ("f.py: wrong value\nactually keep it; fix the null check\nlooking",))
        comments["totalCount"] = 51
        with self.assertRaisesRegex(Handoff, "review thread"):
            forge.snapshot(1)
        comments["totalCount"] = 3
        del comments["nodes"][1]
        comments["totalCount"] = 2
        # reviewDecision is null on a repository without required reviews; a reviewer's
        # latest change request still counts as an outstanding human decision.
        self.assertFalse(forge.snapshot(1).human)
        review["latestOpinionatedReviews"] = dict(totalCount=1, nodes=[dict(state="CHANGES_REQUESTED")])
        self.assertTrue(forge.snapshot(1).human)
        review["latestOpinionatedReviews"] = dict(totalCount=2, nodes=[dict(state="APPROVED")])
        with self.assertRaisesRegex(Handoff, "reviews"):
            forge.snapshot(1)
        review["latestOpinionatedReviews"] = dict(totalCount=0, nodes=[])
        thread = review["reviewThreads"]["nodes"][0]
        review["reviewThreads"]["nodes"].append(dict(thread, path="a.py"))
        first = forge.snapshot(1)
        review["reviewThreads"]["nodes"].reverse()
        self.assertEqual(forge.snapshot(1), first)
        check["app"]["id"] = 7
        self.assertTrue(forge.snapshot(1).pending)
        rows["/branches/work%2Ffix"]["commit"] = {"sha": "e"*40}
        with self.assertRaisesRegex(Handoff, "moved"):
            forge.snapshot(1)
        rows[""]["visibility"] = "public"
        with self.assertRaises(Handoff):
            forge.snapshot(1)


    def test_failed_rollup_needs_a_required_check_run_and_no_other_failure(self):
        project = Project("github", "https://github.com/org/repo", "org/repo", Path("/tmp"), frozenset({1}))
        forge = Forge(project, "dummy", True, "work/", {"42/tests"})
        self.addCleanup(forge.client.close)
        head, base = "a"*40, "b"*40
        def ref(sha, branch):
            return dict(repo=dict(full_name=project.slug), sha=sha, ref=branch)
        pr = dict(number=1, state="open", head=ref(head, "work/fix"), base=ref(base, "main"))
        check = dict(app=dict(id=42), name="tests", head_sha=head, status="completed", conclusion="success")
        statuses = dict(total_count=0, statuses=[])
        rows = {"": dict(visibility="private", default_branch="main"), "/pulls/1": pr,
                "/branches/work%2Ffix": dict(protected=False, commit=dict(sha=head)),
                f"/commits/{head}/check-runs?filter=latest&per_page=100": dict(total_count=1, check_runs=[check]),
                f"/commits/{head}/status?per_page=100": statuses}
        forge.get = rows.__getitem__
        thread = dict(isResolved=False, isOutdated=False, path="Required check spoof",
                      comments=dict(totalCount=1, nodes=[dict(body="x")]))
        review = dict(headRefOid=head, baseRefOid=base, reviewDecision=None,
                      latestOpinionatedReviews=dict(totalCount=0, nodes=[]),
                      reviewThreads=dict(pageInfo=dict(hasNextPage=False), nodes=[thread]),
                      commits=dict(nodes=[dict(commit=dict(oid=head, statusCheckRollup=dict(state="FAILURE")))]))
        forge.request = Mock(return_value=dict(data=dict(repository=dict(pullRequest=review))))
        # A thread whose path reads like required-check evidence does not explain the failure.
        with self.assertRaisesRegex(Handoff, "additional check"):
            forge.snapshot(1)
        review["reviewThreads"]["nodes"] = []
        check["conclusion"] = "failure"
        self.assertEqual(len(forge.snapshot(1).evidence), 1)
        # A failing status context beside the required failure is not hidden by it.
        statuses.update(total_count=1, statuses=[dict(context="deploy", state="failure")])
        with self.assertRaisesRegex(Handoff, "additional check"):
            forge.snapshot(1)
        statuses.update(total_count=0, statuses=[])
        rows[f"/commits/{head}/check-runs?filter=latest&per_page=100"] = dict(total_count=2, check_runs=[
            check, dict(check, app=dict(id=7), name="other")])
        with self.assertRaisesRegex(Handoff, "additional check"):
            forge.snapshot(1)


class GitTests(unittest.TestCase):
    def test_fast_forward_and_rewind_race_against_real_git_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root/"remote"
            repo = root/"objects"
            repo.mkdir()
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
            work = Workspace(repo, str(remote), "unused", True)
            # Hermetic test transport only. Production pins HTTPS and refuses redirects.
            work.env["GIT_ALLOW_PROTOCOL"] = "file"
            tree = work.git("mktree", data=b"")
            base = work.git("commit-tree", tree, "-m", "base")
            head = work.git("commit-tree", tree, "-p", base, "-m", "head")
            new = work.git("commit-tree", tree, "-p", head, "-m", "new")
            snap = Snapshot(head, base, "work/fix", "main", False, (), False)
            work.git("push", str(remote), f"{base}:refs/heads/main", f"{head}:refs/heads/work/fix")
            self.assertEqual(work.fetch(snap), base)
            work.push(snap, new)
            # A stale CAS must fail even when our proposed commit would fast-forward a rewound branch.
            subprocess.run(["git", "-C", str(remote), "update-ref", "refs/heads/work/fix", base], check=True)
            with self.assertRaises(Handoff):
                work.push(snap, new)

    def test_changed_paths_lists_every_path_a_candidate_touches(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)/"objects"
            repo.mkdir()
            work = Workspace(repo, "unused", "unused", True)

            def commit(files, parent=None):
                rows = b"".join(b"100644 blob " + work.git("hash-object", "-w", "--stdin", data=body).encode()
                                + b"\t" + name.encode() + b"\n" for name, body in sorted(files.items()))
                tree = work.git("mktree", data=rows)
                return work.git("commit-tree", tree, *(("-p", parent) if parent else ()), "-m", "c")

            head = commit({"a.py": b"a\n", "old.py": b"same\n", "keep.py": b"k\n"})
            # A rename is listed under both names, so moving a protected file away cannot hide it.
            candidate = commit({"a.py": b"b\n", "new.py": b"same\n", "keep.py": b"k\n"}, head)
            self.assertEqual(sorted(work.changed_paths(head, candidate)), ["a.py", "new.py", "old.py"])

    def test_merge_attribute_on_a_changed_path_hands_off(self):
        # merge=union resolves conflicting lines by keeping both, so merge-tree reports a clean
        # tree that no maintainer chose. Any changed path with a merge attribute is left to a
        # maintainer.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)/"objects"
            repo.mkdir()
            work = Workspace(repo, "unused", "unused", True)
            # Some Git releases read HEAD:.gitattributes in a bare repository by default; pin that
            # behaviour so the union driver really applies here.
            work.env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "attr.tree", "GIT_CONFIG_VALUE_0": "HEAD"}
            def commit(files, parent, message):
                rows = b"".join(b"100644 blob " + work.git("hash-object", "-w", "--stdin", data=body).encode()
                                + b"\t" + name.encode() + b"\n" for name, body in sorted(files.items()))
                return work.git("commit-tree", work.git("mktree", data=rows), *(("-p", parent) if parent else ()),
                                "-m", message)
            attributes = {".gitattributes": b"settings.py merge=union\n"}
            root = commit(attributes | {"settings.py": b"limit = 1\n", "notes.txt": b"a\n"}, None, "root")
            head = commit(attributes | {"settings.py": b"limit = 2\n", "notes.txt": b"a\n"}, root, "head")
            base = commit(attributes | {"settings.py": b"limit = 3\n", "notes.txt": b"a\n"}, root, "base")
            work.git("update-ref", "--no-deref", "HEAD", head)
            snap = Snapshot(head, base, "work/fix", "main", False, (), False)
            with self.assertRaisesRegex(Handoff, "merge attribute"):
                work.merge_base_tip(snap)
            # Without an attribute on a changed path, a clean merge is still made.
            plain = commit({"settings.py": b"limit = 1\n", "notes.txt": b"b\n"}, root, "plain")
            other = commit({"settings.py": b"limit = 1\n", "notes.txt": b"a\n", "new.txt": b"c\n"}, root, "other")
            work.git("update-ref", "--no-deref", "HEAD", plain)
            merged = work.merge_base_tip(Snapshot(plain, other, "work/fix", "main", False, (), False))
            self.assertEqual(work.git("show", f"{merged}:notes.txt"), "b")
            # A path with a merge attribute that only the target changed is not content-merged.
            target_only = commit(attributes | {"settings.py": b"limit = 3\n", "notes.txt": b"a\n"}, root, "target")
            source_only = commit(attributes | {"settings.py": b"limit = 1\n", "notes.txt": b"b\n"}, root, "source")
            work.git("update-ref", "--no-deref", "HEAD", source_only)
            merged = work.merge_base_tip(Snapshot(source_only, target_only, "work/fix", "main", False, (), False))
            self.assertEqual(work.git("show", f"{merged}:settings.py"), "limit = 3")
            # A rename on one side of a path the other side changed still counts.
            moved = commit({".gitattributes": b"*.py merge=union\n", "config.py": b"limit = 1\n",
                            "notes.txt": b"a\n"}, root, "rename")
            work.git("update-ref", "--no-deref", "HEAD", head)
            with self.assertRaisesRegex(Handoff, "merge attribute"):
                work.merge_base_tip(Snapshot(head, moved, "work/fix", "main", False, (), False))
