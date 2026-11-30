from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr.checks import PYTHON_GRAMMAR
from cursor_pr import review_rules
from cursor_pr.config import Project
from cursor_pr.poll import private_result, publish_recheck_policies, shepherd_reviews
from cursor_pr.shepherd_client import PUSH_ABSENT, PUSH_UNKNOWN, RemoteQueue, Unavailable
from cursor_pr.shepherd_handoff import Rejected, Service, authenticate
from cursor_pr.shepherd_forge import Handoff, Snapshot
from cursor_pr.shepherd_worker import Worker
from cursor_pr.shepherd_queue import ShepherdQueue
from cursor_pr.shepherd_recheck import app_evidence, missing_check, policy, review_parameters
from cursor_pr.shepherd_settings import parse


GUIDANCE = "6" * 64


class HandoffTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.queue = ShepherdQueue(self.root / "ledger")
        self.project = "github/github.com/org/demo"
        self.other = "gitlab/gitlab.com/org/demo"
        self.job = self.project, 73, 11
        self.head, self.next, self.base = "a" * 40, "b" * 40, "e" * 40
        self.projects = {p: Mock(requesters={17}) for p in (self.project, self.other)}
        self.settings = parse({"schema": 1, "revision": 1, "enabled": True, "max_total_tokens": 12})
        self.service = Service(self.queue, self.projects, 10, 100, 2, lambda: self.settings)
        for key in self.projects:
            self.queue.commands(key, 73, [(11, 17, "/shepherd")])
        self.token = "a" * 32
        self.token_file = self.root / "token"
        self.token_file.write_text(self.token)
        self.identities = {self.project: hashlib.sha256(self.token.encode()).hexdigest()}
        self.dropped = {}
        self.busy = {}
        self.after_drop = lambda _: None
        self.worker = self.client("c" * 32)
        self.assertEqual(self.worker.requester(self.job), 17)

    def client(self, holder):
        def dispatch(request):
            # A busy ledger refuses before any transaction begins.
            if self.busy.get(request.url.path[4:], 0):
                self.busy[request.url.path[4:]] -= 1
                return httpx.Response(429)
            try:
                project = authenticate(request.headers["Authorization"], self.identities)
                answer = self.service.handle(project, request.url.path[4:], json.loads(request.content))
            except Rejected as err:
                return httpx.Response(err.status)
            action = request.url.path[4:]
            if self.dropped.get(action, 0):
                self.dropped[action] -= 1
                self.after_drop(action)
                raise httpx.ReadError("response lost after commit", request=request)
            return httpx.Response(200, content=json.dumps(answer).encode())
        client = httpx.Client(base_url="https://handoff", transport=httpx.MockTransport(dispatch))
        self.addCleanup(client.close)
        remote = RemoteQueue(self.project, holder, client, self.token_file)
        remote.bind_settings(self.settings)
        return remote

    def verdict(self, findings=()):
        self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        self.queue.reviewed(self.job, self.head, {"state": "reviewed", "head": self.head, "findings": list(findings)})

    def repair_verdict(self):
        # The poller's actual normalization writes this trusted record to the ledger.
        raw = dict(head=self.head, state="reviewed", findings=[], checks=[
            dict(tool="python-syntax", state="complete", source="local", preimage=self.base,
                 grammar=PYTHON_GRAMMAR, findings=[dict(path="app.py", line=1, rule="python-syntax",
                                                        message="expected ':'")])])
        self.verdict(private_result(json.dumps(raw), self.head)["findings"])

    def reserve(self, head=None, tokens=2):
        return self.worker.reserve(self.job, tokens, head=head or self.head, token_limit=99999, attempt_limit=99999)

    def test_authentication_and_project_and_role_are_server_owned(self):
        for action in ("reviewed", "commands", "start_review", "adopt", "interrupt", "sql"):
            with self.assertRaises(Unavailable):
                self.worker.call(action, self.job)
        with self.assertRaises(Unavailable):
            self.worker.call("active", project=self.other)
        with self.assertRaises(Unavailable):
            self.worker.call("reserve", self.job, tokens=1, head=self.head, token_limit=999)
        self.assertEqual(self.worker.active(), [list(self.job)])
        self.token_file.write_text("missing")
        with self.assertRaises(Unavailable):
            self.worker.active()
        self.assertEqual(self.queue.usage((self.other, 73, 11)), (0, 0))

    def test_token_revoked_while_request_arrives_is_refused_at_admission(self):
        identities = dict(self.identities)
        def revoked():
            identities.clear()
            return authenticate("Bearer " + self.token, identities)
        with self.assertRaises(Rejected) as refused:
            self.service.handle(self.project, "usage", {"holder": "c" * 32, "revision": self.settings.identity,
                                                        "number": 73, "comment": 11}, credential=revoked)
        self.assertEqual(refused.exception.status, 401)

    def test_durable_claim_does_not_transfer_after_client_or_server_restart(self):
        other = self.client("d" * 32)
        self.assertIsNone(other.requester(self.job))
        self.assertEqual(other.active(), [])
        with self.assertRaises(Unavailable):
            other.admit_push(self.job, self.head, self.next, kind="merge")
        self.service.queue = ShepherdQueue(self.root / "ledger")
        self.assertEqual(self.client(self.worker.holder).requester(self.job), 17)

    def test_concurrent_and_replayed_reservations_charge_and_authorize_only_once(self):
        self.repair_verdict()
        with ThreadPoolExecutor(max_workers=4) as threads:
            answers = list(threads.map(lambda _: self.reserve(), range(8)))
        self.assertEqual(answers.count(True), 1)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertFalse(self.worker.settle_push(self.job, self.next))
        self.assertTrue(self.worker.landed(self.job, self.next))
        self.assertFalse(self.reserve(self.next))  # No independent review of the candidate.
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_advisory_result_never_funds_or_admits_remote_repair(self):
        self.verdict([dict(path="app.py", line=1, end_line=1, title="python-syntax", message="expected ':'")])
        self.assertFalse(self.reserve())
        self.assertEqual(self.queue.usage(self.job), (0, 5))
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        # A reservation made by an older sidecar cannot authorize a new push.
        with self.queue.transaction() as ledger:
            self.assertTrue(ledger.reserve_head(self.job, self.head, 2, token_limit=12, attempt_limit=2))
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))

    def test_ready_requires_exact_clean_independent_verdict(self):
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.verdict()
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.next))
        self.assertTrue(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.assertEqual(self.queue.active(), [(self.other, 73, 11)])

    def test_open_policy_finding_blocks_ready(self):
        governance = [{"path": ".assay-review.md", "line": 1, "end_line": 1, "title": "Review policy changed",
                       "message": "A review-policy file changed.", "severity": "high"}]
        clean = dict(head=self.head, state="reviewed", findings=[], checks=[])
        self.assertEqual(private_result(json.dumps(clean), self.head)["policy_findings"], 0)
        result = private_result(json.dumps(clean | {"policy_findings": governance}), self.head)
        self.assertEqual(result["policy_findings"], 1)
        self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        self.queue.reviewed(self.job, self.head, result)
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_open_policy_finding_blocks_repair_funding_beside_a_corroborated_finding(self):
        raw = dict(head=self.head, state="reviewed", findings=[], checks=[
            dict(tool="python-syntax", state="complete", source="local", preimage=self.base,
                 grammar=PYTHON_GRAMMAR, findings=[dict(path="app.py", line=1, rule="python-syntax",
                                                        message="expected ':'")])],
                   policy_findings=[{"path": ".github/workflows/ci.yml", "line": 1, "end_line": 1,
                                     "title": "CI policy changed", "message": "A CI file changed."}])
        self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        self.queue.reviewed(self.job, self.head, private_result(json.dumps(raw), self.head))
        self.assertFalse(self.reserve())
        self.assertEqual(self.worker.usage(self.job), [0, 5])

    def test_targeted_behavior_reaches_the_remote_terminal_receipt(self):
        runtime = self.runtime()
        self.verdict()
        producer, selector, parent = "42/test", "loader/reject", "d"*40
        base = "e"*40
        self.forge.targeted = {producer: selector}
        snapshot = Snapshot(self.head, base, "work/demo", "main", False, (), False,
                            behavior=((producer, selector, "success"),))
        recorded = {"behavior_parent": {"head": parent, "base": base, "candidate": self.head,
                                        "checks": [[producer, selector, "failure"]]}}
        runtime.finish(self.job, recorded, "ready", "Ready for maintainer review.", snapshot)
        self.forge.notice.assert_called_once()
        receipt = self.forge.notice.call_args.args[1]
        self.assertIn(f"failed on parent `{parent}` and passed on candidate `{self.head}`", receipt)
        self.assertIn(f"Observed head `{self.head}`", receipt)
        self.assertEqual(json.loads(runtime.path(self.job).read_text())["state"], "ready")

    def test_server_ceiling_controls_final_admission_even_if_worker_has_more(self):
        self.repair_verdict()
        self.assertFalse(self.reserve(tokens=8))  # Prior reviewer debit of five persists.
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertTrue(self.reserve(tokens=7))
        self.settings = parse({"schema": 1, "revision": 2, "enabled": True, "max_total_tokens": 11})
        with self.assertRaises(Unavailable):
            self.worker.admit_push(self.job, self.head, self.next, kind="repair")
        self.worker.bind_settings(self.settings)
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertEqual(self.queue.usage(self.job), (1, 12))

    def test_stop_and_revocation_refuse_final_admission_and_one_merge_per_adoption(self):
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.assertFalse(self.worker.settle_push(self.job, self.next))
        self.assertTrue(self.worker.landed(self.job, self.next))
        self.assertFalse(self.worker.admit_push(self.job, self.next, "c"*40, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.queue.commands(*self.job[:2], [(13, 17, "/shepherd")])
        job = (*self.job[:2], 13)
        self.assertEqual(self.worker.requester(job), 17)
        self.settings = parse({"schema": 1, "revision": 2, "enabled": True, "requester_ids": [99]})
        self.worker.bind_settings(self.settings)
        self.assertFalse(self.worker.admit_push(job, self.head, self.next, kind="merge"))
        self.assertIsNone(self.queue.requester(job))

    def test_expired_and_legacy_adoptions_preserve_spend_and_require_a_new_command(self):
        self.repair_verdict()
        self.assertTrue(self.reserve())
        with sqlite3.connect(self.queue.path) as db:
            db.execute("UPDATE handoff_runs SET deadline=0 WHERE project=?", (self.project,))
            db.execute("DELETE FROM handoff_runs WHERE project=?", (self.other,))
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertEqual(self.queue.active(), [])
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outcomes").fetchone()[0], 2)


    def test_unconfirmed_push_has_three_persisted_probes_even_when_forge_or_journal_is_unavailable(self):
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        for attempt in range(3):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=1000 + attempt * 60):
                self.assertEqual(self.worker.inactive_pushes(self.project), [[73, 11, self.next]])
                self.assertTrue(self.worker.reserve_probe(self.job, self.next))
                self.assertFalse(self.worker.reserve_probe(self.job, self.next))
                self.assertEqual(self.worker.inactive_pushes(self.project), [])
                self.service.queue = ShepherdQueue(self.root / "ledger")
        self.assertEqual(self.worker.inactive_pushes(self.project), [])
        self.assertFalse(self.worker.reserve_probe(self.job, self.next))
        self.assertEqual(self.queue.inactive_pushes(self.project), [(73, 11, self.next)])
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT attempts,disposition FROM handoff_rechecks").fetchone(),
                             (3, "needs-human"))


    def corroborated_repair_of(self, parent, tokens):
        # A repair needs a corroborated review of its parent before reserve and admission.
        raw = dict(head=parent, state="reviewed", findings=[], checks=[
            dict(tool="python-syntax", state="complete", source="local", preimage=self.base,
                 grammar=PYTHON_GRAMMAR, findings=[dict(path="app.py", line=1, rule="python-syntax",
                                                        message="expected ':'")])])
        self.assertTrue(self.worker.request_review(self.job, parent))
        self.assertTrue(self.queue.start_review(self.job, parent, 5, 12))
        self.queue.reviewed(self.job, parent, private_result(json.dumps(raw), parent))
        self.assertTrue(self.reserve(head=parent, tokens=tokens))
        self.assertTrue(self.worker.admit_push(self.job, parent, self.head, kind="repair"))

    def pending_external_check(self, *, review_state="reviewed", allow=True, exhaust=False, confirmed=True, expire=True,
                               first="merge", policy_findings=0, guidance=GUIDANCE):
        project = Project("github", "https://github.com/org/demo", "org/demo", self.root, frozenset({17}))
        self.projects[self.project] = project
        pinned = "3" * 64
        self.queue.publish_recheck_policies(self.settings.identity, {self.project: pinned})
        app = ("724/app-check", 91, "external-app", "in_progress", None)
        snap = Snapshot(self.head, "e" * 40, "work/demo", "main", True, (), False, app_check=app)
        if confirmed:
            if first == "repair":
                self.corroborated_repair_of("d" * 40, 2 if exhaust else 1)
            else:
                self.assertTrue(self.worker.admit_push(self.job, "d" * 40, self.head, kind="merge"))
            self.assertTrue(self.worker.landed(self.job, self.head))
        else:
            self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        result = {"state": review_state, "head": self.head, "findings": [],
                  "recheck_binding": {"base": snap.base, "revision": self.settings.identity, "policy": pinned, "guidance": GUIDANCE, "default_branch": "main"}}
        if policy_findings:
            result["policy_findings"] = policy_findings
        if guidance is None:
            del result["recheck_binding"]["guidance"]
        self.queue.reviewed(self.job, self.head, result)
        self.forge = Mock(project=project, checks={app[0]})
        self.forge.get.side_effect = lambda path: ([] if path.startswith("/issues/") else
                                                   {"default_branch": "main"} if path == "" else {
            "number": 73, "state": "open", "head": {"sha": snap.head, "ref": snap.branch, "repo": {"full_name": project.slug}},
            "base": {"sha": snap.base, "ref": snap.target, "repo": {"full_name": project.slug}},
        })
        self.forge.snapshot.return_value = snap
        workspace = Mock(side_effect=AssertionError("evidence-only check opened a write workspace"))
        runtime = Worker(self.worker, self.forge, self.root, workspace, 10, 100, 2, {"app.py"})
        with patch("cursor_pr.shepherd_worker.read_settings", return_value=self.settings), \
             patch("cursor_pr.shepherd_worker.ensure_current"):
            runtime.process(self.job)
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT state FROM handoff_evidence").fetchall(),
                             [("observed",)] if allow else [])
            if expire:
                db.execute("UPDATE handoff_runs SET deadline=? WHERE project=?", (time.time()-1, self.project))
        return runtime, snap

    def evidence_only(self, runtime):
        with patch("cursor_pr.shepherd_worker.read_settings", return_value=self.settings), \
             patch("cursor_pr.shepherd_worker.propose") as propose:
            result = runtime.recheck(self.job)
        propose.assert_not_called()
        return result["result"] if result else "unavailable"

    def test_late_required_app_result_is_rechecked_once_with_original_budget(self):
        runtime, snap = self.pending_external_check()
        finished = Snapshot(snap.head, snap.base, snap.branch, snap.target, False, (), False,
                            app_check=(*snap.app_check[:3], "completed", "success"))
        self.forge.snapshot.return_value = finished
        self.forge.snapshot.reset_mock()
        with patch("cursor_pr.shepherd_recheck.setup.max_input_tokens", side_effect=AssertionError("sidecar has no reviewer state")):
            self.assertEqual(self.evidence_only(runtime), "passed")
        self.assertEqual(self.evidence_only(runtime), "historical")
        report = self.worker.take_recheck(self.job)
        self.assertEqual((report["result"], report["historical_result"]), ("historical", "passed"))
        self.assertEqual(report["obligation"]["check"], "724/app-check")
        self.assertEqual(report["obligation"]["app"], "external-app")
        self.assertEqual(report["obligation"]["head"], self.head)
        self.forge.snapshot.assert_called_once_with(73)
        self.assertEqual(self.forge.get.call_count, 5)  # The repository twice, two comment reads and the pull request.
        self.forge.notice.assert_not_called()
        self.assertEqual(self.worker.active(), [])
        self.assertEqual(self.worker.usage(self.job), [0, 5])
        self.assertFalse(self.worker.reserve_probe(self.job, self.next))
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT status FROM runs WHERE project=?", (self.project,)).fetchone(), ("blocked",))

    def test_recorded_pending_check_needs_no_local_journal_write(self):
        runtime, snap = self.pending_external_check(expire=False)
        record = runtime.read_journal(self.job)
        record.pop("check_observation", None)
        runtime.save(self.job, record)
        with patch("cursor_pr.shepherd_worker.read_settings", return_value=self.settings), \
             patch("cursor_pr.shepherd_worker.ensure_current"), \
             patch.object(self.worker, "hold_check", wraps=self.worker.hold_check) as hold, \
             patch.object(runtime, "save", side_effect=OSError("worker volume full")) as save:
            runtime.run_job(self.job)
        hold.assert_called_once_with(self.job, missing_check(snap))
        save.assert_not_called()
        self.assertTrue(self.worker.active())
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT state FROM handoff_evidence").fetchone(), ("observed",))
            db.execute("UPDATE handoff_runs SET deadline=? WHERE project=?", (time.time()-1, self.project))
        self.forge.snapshot.return_value = Snapshot(snap.head, snap.base, snap.branch, snap.target, False, (), False,
                                                    app_check=(*snap.app_check[:3], "completed", "success"))
        self.assertEqual(self.evidence_only(runtime), "passed")

    def test_recheck_uses_newer_confirmed_candidate_without_extending_the_allowance(self):
        runtime, first = self.pending_external_check(expire=False, first="repair")
        with sqlite3.connect(self.queue.path) as db:
            original = db.execute("SELECT watermark,revision,policy,state,expires FROM handoff_evidence").fetchone()
        self.assertTrue(self.worker.hold_check(self.job, missing_check(first)))
        self.assertFalse(self.worker.hold_check(self.job, missing_check(first) | {"run": 900}))
        later = replace(first, head=self.next, app_check=("724/app-check", 92, "external-app", "in_progress", None))
        obligation = missing_check(later)
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.assertFalse(self.worker.hold_check(self.job, obligation))
        self.assertTrue(self.worker.landed(self.job, self.next))
        self.assertTrue(self.queue.start_review(self.job, self.next, 5, 20))
        self.queue.reviewed(self.job, self.next, {"state": "reviewed", "head": self.next, "findings": [],
                            "recheck_binding": {"base": later.base, "revision": self.settings.identity, "policy": "3" * 64, "guidance": GUIDANCE, "default_branch": "main"}})
        record = runtime.read_journal(self.job)
        record["candidate"] = self.next
        runtime.remember_push(self.job, record, self.next, "merge")
        self.forge.snapshot.return_value = later
        with patch("cursor_pr.shepherd_worker.read_settings", return_value=self.settings), \
             patch("cursor_pr.shepherd_worker.ensure_current"):
            runtime.process(self.job)
        self.assertTrue(self.worker.hold_check(self.job, obligation))
        self.assertFalse(self.worker.hold_check(self.job, obligation | {"run": 900}))
        self.assertFalse(self.worker.hold_check(self.job, missing_check(first)))
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT watermark,revision,policy,state,expires FROM handoff_evidence").fetchone(),
                             original)
            self.assertEqual(json.loads(db.execute("SELECT obligation FROM handoff_evidence").fetchone()[0]), obligation)
            db.execute("UPDATE handoff_runs SET deadline=? WHERE project=?", (time.time()-1, self.project))

        finished = replace(later, pending=False, app_check=(*later.app_check[:3], "completed", "success"))
        self.forge.snapshot.return_value = finished
        previous = self.forge.get.side_effect
        def updated_pr(path):
            response = previous(path)
            if path == "/pulls/73":
                response["head"]["sha"] = self.next
            return response
        self.forge.get.side_effect = updated_pr
        self.assertEqual(self.evidence_only(runtime), "passed")
        replay = self.worker.take_recheck(self.job)
        self.assertEqual((replay["result"], replay["historical_result"]), ("historical", "passed"))
        self.assertEqual(replay["obligation"], obligation)
        self.assertEqual(self.worker.usage(self.job), [1, 16])
        self.assertEqual(self.worker.active(), [])

    def test_policy_change_during_adoption_lets_a_later_bound_head_be_observed(self):
        runtime, first = self.pending_external_check(expire=False, first="repair")
        self.queue.publish_recheck_policies(self.settings.identity, {self.project: "4" * 64})
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT state FROM handoff_evidence").fetchone(), ("revoked",))
        later = replace(first, head=self.next, app_check=("724/app-check", 92, "external-app", "in_progress", None))
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.assertTrue(self.worker.landed(self.job, self.next))
        self.assertTrue(self.queue.start_review(self.job, self.next, 5, 20))
        self.queue.reviewed(self.job, self.next, {"state": "reviewed", "head": self.next, "findings": [],
                            "recheck_binding": {"base": later.base, "revision": self.settings.identity, "policy": "4" * 64, "guidance": GUIDANCE, "default_branch": "main"}})
        self.assertTrue(self.worker.hold_check(self.job, missing_check(later)))
        with sqlite3.connect(self.queue.path) as db:
            state, policy, raw = db.execute("SELECT state,policy,obligation FROM handoff_evidence").fetchone()
            db.execute("UPDATE handoff_runs SET deadline=? WHERE project=?", (time.time()-1, self.project))
        self.assertEqual((state, policy, json.loads(raw)), ("observed", "4" * 64, missing_check(later)))
        self.forge.snapshot.return_value = replace(later, pending=False,
                                                   app_check=(*later.app_check[:3], "completed", "success"))
        previous = self.forge.get.side_effect
        def updated_pr(path):
            response = previous(path)
            if path == "/pulls/73":
                response["head"]["sha"] = self.next
            return response
        self.forge.get.side_effect = updated_pr
        self.assertEqual(self.evidence_only(runtime), "passed")

    def test_recheck_requires_an_admitted_and_confirmed_candidate_to_capture(self):
        runtime, _ = self.pending_external_check(allow=False, confirmed=False)
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_recheck_refuses_a_later_unconfirmed_candidate_at_take_complete_and_replay(self):
        runtime, _ = self.pending_external_check()
        with sqlite3.connect(self.queue.path) as db:
            db.execute("INSERT INTO pushes(project,number,comment,head,candidate) VALUES(?,?,?,?,?)",
                       (*self.job, self.head, self.next))
        self.assertIsNone(self.worker.take_recheck(self.job))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("DELETE FROM pushes WHERE candidate=?", (self.next,))
        self.assertIsNotNone(self.worker.take_recheck(self.job))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("INSERT INTO pushes(project,number,comment,head,candidate) VALUES(?,?,?,?,?)",
                       (*self.job, self.head, self.next))
        self.assertIsNone(self.worker.complete_recheck(self.job, "passed"))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("DELETE FROM pushes WHERE candidate=?", (self.next,))
        self.assertEqual(self.worker.complete_recheck(self.job, "passed")["result"], "passed")
        with sqlite3.connect(self.queue.path) as db:
            db.execute("INSERT INTO pushes(project,number,comment,head,candidate) VALUES(?,?,?,?,?)",
                       (*self.job, self.head, self.next))
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_recheck_rejects_changed_base(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = Snapshot(snap.head, "f"*40, snap.branch, snap.target, False, (), False,
                                                    app_check=(*snap.app_check[:3], "completed", "success"))
        self.assertEqual(self.evidence_only(runtime), "moved")

    def test_recheck_does_not_accept_a_different_app_or_run(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = Snapshot(snap.head, snap.base, snap.branch, snap.target, False, (), False,
                                                    app_check=("725/app-check", 92, "other", "completed", "success"))
        self.assertEqual(self.evidence_only(runtime), "unconfirmed")

    def test_incomplete_review_is_never_pinned_for_recheck(self):
        runtime, _ = self.pending_external_check(review_state="partial", allow=False)
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_recheck_honors_a_stop_accepted_after_terminal_handoff(self):
        runtime, _ = self.pending_external_check()
        self.assertEqual(self.worker.active(), [])  # Accept expiry before the stop.
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_recheck_honors_a_fresh_stop_the_poller_has_not_read(self):
        runtime, _ = self.pending_external_check()
        stop = [{"id": 12, "user": {"id": 17, "type": "User"}, "body": "/shepherd stop",
                 "html_url": "https://github.com/org/demo/pull/73#issuecomment-12",
                 "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-01T10:00:00Z"}]
        self.forge.get.side_effect = lambda path: {"default_branch": "main"} if path == "" else stop
        self.assertEqual(self.evidence_only(runtime), "stopped")
        self.assertEqual(self.forge.snapshot.call_count, 1)  # Only the earlier active observation.

    def test_visible_stop_requires_immutable_unedited_command_and_valid_envelope(self):
        from cursor_pr.shepherd_recheck import stopped
        _, _ = self.pending_external_check()
        original = {"id": 12, "user": {"id": 17, "type": "User"}, "body": "/shepherd stop",
                    "html_url": "https://github.com/org/demo/pull/73#issuecomment-12",
                    "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-01T10:00:00Z"}
        self.forge.get.side_effect = None
        self.forge.get.return_value = [original | {"updated_at": "2026-01-01T10:00:01Z"}]
        self.assertFalse(stopped(self.forge, 73, 11))
        for altered in ({"html_url": "https://github.com/org/demo/pull/74#issuecomment-12"}, {"body": None},
                        {"created_at": "invalid"}):
            self.forge.get.return_value = [original | altered]
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                stopped(self.forge, 73, 11)

    def test_recheck_refuses_revocation_or_policy_change(self):
        runtime, _ = self.pending_external_check()
        self.settings = parse({"schema": 1, "revision": 2, "enabled": True, "requester_ids": [99]})
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_final_stop_read_sees_a_stop_posted_during_the_pr_identity_read(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = replace(
            snap, pending=False, app_check=(*snap.app_check[:3], "completed", "success"))
        stop = {"id": 12, "user": {"id": 17, "type": "User"}, "body": "/shepherd stop",
                "html_url": "https://github.com/org/demo/pull/73#issuecomment-12",
                "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-01T10:00:00Z"}
        previous = self.forge.get.side_effect
        posted = False

        def posted_during_read(path):
            nonlocal posted
            if path == "/pulls/73":
                posted = True
            if posted and path.startswith("/issues/"):
                return [stop]
            return previous(path)

        self.forge.get.side_effect = posted_during_read
        self.assertEqual(self.evidence_only(runtime), "stopped")
        self.assertEqual(self.queue.watermark(*self.job[:2]), 11)
        self.assertEqual(self.worker.usage(self.job), [0, 5])
        self.forge.notice.assert_not_called()

    def test_final_stop_read_sees_a_stop_posted_during_the_final_branch_read(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = replace(
            snap, pending=False, app_check=(*snap.app_check[:3], "completed", "success"))
        stop = {"id": 12, "user": {"id": 17, "type": "User"}, "body": "/shepherd stop",
                "html_url": "https://github.com/org/demo/pull/73#issuecomment-12",
                "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-01T10:00:00Z"}
        previous = self.forge.get.side_effect
        branch_reads = 0

        def posted_during_final_branch_read(path):
            nonlocal branch_reads
            if path == "":
                branch_reads += 1
            if branch_reads >= 2 and path.startswith("/issues/"):
                return [stop]
            return previous(path)

        self.forge.get.side_effect = posted_during_final_branch_read
        self.assertEqual(self.evidence_only(runtime), "stopped")
        self.assertEqual(branch_reads, 2)
        self.forge.notice.assert_not_called()

    def test_push_during_the_final_branch_lookup_is_moved(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = replace(
            snap, pending=False, app_check=(*snap.app_check[:3], "completed", "success"))
        previous = self.forge.get.side_effect
        branch_reads = 0

        def pushed_during_final_branch_read(path):
            nonlocal branch_reads
            if path == "":
                branch_reads += 1
            response = previous(path)
            if branch_reads >= 2 and path == "/pulls/73":
                response["head"]["sha"] = self.next  # A push landed while the branch was being read.
            return response

        self.forge.get.side_effect = pushed_during_final_branch_read
        self.assertEqual(self.evidence_only(runtime), "moved")
        self.assertEqual(branch_reads, 2)

    def test_final_ledger_fence_honors_a_concurrent_accepted_stop(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = Snapshot(snap.head, snap.base, snap.branch, snap.target, False, (), False,
                                                    app_check=(*snap.app_check[:3], "completed", "success"))
        previous = self.forge.get.side_effect
        def stopped_during_io(path):
            answer = previous(path)
            if path == "/pulls/73":
                self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
            return answer
        self.forge.get.side_effect = stopped_during_io
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.notice.assert_not_called()
        self.assertEqual(self.worker.usage(self.job), [0, 5])

    def test_recheck_refuses_effective_policy_drift_with_same_admission_revision(self):
        runtime, _ = self.pending_external_check()
        self.queue.publish_recheck_policies(self.settings.identity, {self.project: "4" * 64})
        self.queue.publish_recheck_policies(self.settings.identity, {self.project: "3" * 64})
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_expired_reviewer_projection_cannot_authorize_a_recheck(self):
        runtime, _ = self.pending_external_check()
        self.queue.publish_recheck_policies(self.settings.identity, {self.project: "3" * 64}, ttl=-1)
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_recheck_leaves_an_exhausted_repair_budget_spent(self):
        runtime, snap = self.pending_external_check(exhaust=True, first="repair")
        self.assertEqual(self.worker.usage(self.job), [1, 12])
        self.forge.snapshot.return_value = Snapshot(snap.head, snap.base, snap.branch, snap.target, False, (), False,
                                                    app_check=(*snap.app_check[:3], "completed", "success"))
        self.assertEqual(self.evidence_only(runtime), "passed")
        self.assertEqual(self.worker.usage(self.job), [1, 12])
        self.assertFalse(self.reserve(tokens=1))
        self.assertEqual(self.worker.active(), [])

    def test_accepted_roster_revocation_is_not_erased_by_restoring_the_roster(self):
        runtime, _ = self.pending_external_check()
        old = self.projects[self.project]
        revoked = Project("github", old.url, old.slug, self.root, frozenset({99}))
        self.queue.reconcile({self.project: revoked})
        self.queue.reconcile({self.project: old})
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.get.assert_not_called()

    def test_reviewer_seals_the_actual_immutable_comparison_and_policy(self):
        project = Project("github", "https://github.com/org/demo", "org/demo", self.root, frozenset({17}))
        self.projects[self.project] = project
        self.settings = parse({"schema": 1, "revision": 2, "enabled": True, "max_total_tokens": 12, "max_input_tokens": 5})
        self.worker.bind_settings(self.settings)
        self.assertTrue(self.worker.request_review(self.job, self.head))
        base = "e" * 40
        raw = dict(head=self.head, state="reviewed", findings=[], checks=[],
                   review_revisions={"base": base, "preimage": base, "guidance": GUIDANCE, "default_branch": "main"},
                   **review_parameters(self.root, self.settings))
        no_guidance = raw | {"review_revisions": {"base": base, "preimage": base}}
        self.assertNotIn("review_revisions", private_result(json.dumps(no_guidance), self.head))
        no_preimage = raw | {"review_revisions": {"base": base, "preimage": "f" * 40}}
        self.assertNotIn("review_revisions", private_result(json.dumps(no_preimage), self.head))
        with patch("cursor_pr.poll.locked_settings", side_effect=lambda: nullcontext(self.settings)), \
             patch("cursor_pr.poll.refresh_shepherd_commands", return_value=True), \
             patch("cursor_pr.poll.run_review", return_value=private_result(json.dumps(raw), self.head)):
            shepherd_reviews(self.queue, self.projects, self.root, self.queue.pending_reviews())
        publish_recheck_policies(self.queue, self.projects, self.root, self.settings)
        with self.queue.transaction() as queue:
            self.assertEqual(queue.recheck_policy(self.project, self.settings.identity),
                             policy(project, self.settings, self.root))
        self.assertEqual(self.queue.review_result(self.job, self.head)["recheck_binding"],
                         {"base": base, "revision": self.settings.identity,
                          "policy": policy(project, self.settings, self.root), "guidance": GUIDANCE, "default_branch": "main"})
        self.assertEqual(self.worker.usage(self.job), [0, 5])

    def test_review_with_a_policy_finding_is_never_sealed_held_or_certified(self):
        project = Project("github", "https://github.com/org/demo", "org/demo", self.root, frozenset({17}))
        self.projects[self.project] = project
        self.settings = parse({"schema": 1, "revision": 2, "enabled": True, "max_total_tokens": 12, "max_input_tokens": 5})
        self.worker.bind_settings(self.settings)
        self.assertTrue(self.worker.request_review(self.job, self.head))
        base = "e" * 40
        governance = [{"path": ".assay-review.md", "line": 1, "end_line": 1, "title": "Review policy changed",
                       "message": "A review-policy file changed.", "severity": "high"}]
        raw = dict(head=self.head, state="reviewed", findings=[], checks=[], policy_findings=governance,
                   review_revisions={"base": base, "preimage": base, "guidance": GUIDANCE, "default_branch": "main"},
                   **review_parameters(self.root, self.settings))
        result = private_result(json.dumps(raw), self.head)
        self.assertEqual(result["policy_findings"], 1)
        self.assertIn("review_revisions", private_result(json.dumps(raw | {"policy_findings": []}), self.head))
        with patch("cursor_pr.poll.locked_settings", side_effect=lambda: nullcontext(self.settings)), \
             patch("cursor_pr.poll.refresh_shepherd_commands", return_value=True), \
             patch("cursor_pr.poll.run_review", return_value=result):
            shepherd_reviews(self.queue, self.projects, self.root, self.queue.pending_reviews())
        stored = self.queue.review_result(self.job, self.head)
        self.assertEqual(stored["policy_findings"], 1)
        self.assertNotIn("recheck_binding", stored)

    def test_policy_finding_on_the_review_prevents_holding_the_check(self):
        runtime, _ = self.pending_external_check(allow=False, policy_findings=1)
        self.assertEqual(self.evidence_only(runtime), "unavailable")

    def test_policy_finding_on_the_held_review_refuses_a_pass(self):
        runtime, snap = self.pending_external_check()
        with sqlite3.connect(self.queue.path) as db:
            row, = db.execute("SELECT result FROM reviews WHERE head=?", (self.head,)).fetchone()
            db.execute("UPDATE reviews SET result=? WHERE head=?",
                       (json.dumps(json.loads(row) | {"policy_findings": 1}), self.head))
        self.forge.snapshot.return_value = replace(snap, pending=False,
                                                   app_check=(*snap.app_check[:3], "completed", "success"))
        self.assertEqual(self.evidence_only(runtime), "unconfirmed")

    def test_recorded_policy_covers_both_review_rubrics(self):
        project = Project("github", "https://github.com/org/demo", "org/demo", self.root, frozenset({17}))
        recorded = policy(project, self.settings, self.root)
        with patch("cursor_pr.engine.RUBRIC_ID", "0" * 64):
            self.assertNotEqual(policy(project, self.settings, self.root), recorded)
        with patch("cursor_pr.policy.RUBRIC", "Another governance rubric."):
            self.assertNotEqual(policy(project, self.settings, self.root), recorded)

    def test_review_without_a_guidance_digest_is_never_held(self):
        runtime, _ = self.pending_external_check(allow=False, guidance=None)
        self.assertEqual(self.evidence_only(runtime), "unavailable")

    def test_guidance_digest_follows_rule_content_and_only_a_settled_load(self):
        loaded = {"state": "available", "files": ["src/.assay-review.md"], "omitted": [], "passes": {},
                  "unread_matching_rules": 0, "timed_out": False, "tree_capped": False}
        rules = [review_rules.Rule("src/.assay-review.md", "Flag unchecked retries.")]
        self.assertTrue(review_rules.settled(loaded))
        # An empty rule file was read in full and holds no rules.
        self.assertTrue(review_rules.settled(loaded | {"omitted": [{"path": "docs/.assay-review.md", "reason": "empty"}]}))
        recorded = review_rules.digest(rules, loaded, "main")
        self.assertRegex(recorded, "^[0-9a-f]{64}$")
        self.assertNotEqual(review_rules.digest(rules, loaded, "trunk"), recorded)
        self.assertNotEqual(review_rules.digest([review_rules.Rule(rules[0].path, "Flag nothing.")], loaded, "main"), recorded)
        with patch("cursor_pr.engine.RUBRIC_ID", "0" * 64):
            self.assertNotEqual(review_rules.digest(rules, loaded, "main"), recorded)
        for unsettled in ({"timed_out": True}, {"tree_capped": True}, {"unread_matching_rules": 1},
                          {"omitted": [{"path": "x/.assay-review.md", "reason": "byte limit"}]},
                          {"state": "timed-out"}, {"state": "base-unavailable"}, {"state": "default-branch-unknown"},
                          {"passes": {"deep": {"applied": [], "omitted": [{"path": rules[0].path,
                                                                          "reason": "token budget"}]}}},
                          {"passes": {"deep": {"applied": [rules[0].path], "omitted": [], "state": "not sent"}}}):
            with self.subTest(unsettled=unsettled):
                self.assertFalse(review_rules.settled(loaded | unsettled))

    def test_changed_default_branch_ends_the_recheck_unavailable(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = replace(snap, pending=False,
                                                   app_check=(*snap.app_check[:3], "completed", "success"))
        self.forge.snapshot.reset_mock()
        previous = self.forge.get.side_effect
        self.forge.get.side_effect = lambda path: {"default_branch": "trunk"} if path == "" else previous(path)
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.forge.snapshot.assert_not_called()
        self.forge.get.side_effect = previous
        self.assertEqual(self.evidence_only(runtime), "unavailable")  # The allowance is spent.

    def test_default_branch_changed_during_the_recheck_reads_ends_unavailable(self):
        runtime, snap = self.pending_external_check()
        self.forge.snapshot.return_value = replace(snap, pending=False,
                                                   app_check=(*snap.app_check[:3], "completed", "success"))
        previous = self.forge.get.side_effect
        reads = []

        def renamed_after_first_read(path):
            if path == "":
                reads.append(path)
                return {"default_branch": "main" if len(reads) == 1 else "trunk"}
            return previous(path)

        self.forge.get.side_effect = renamed_after_first_read
        self.assertEqual(self.evidence_only(runtime), "unavailable")
        self.assertEqual(len(reads), 2)

    def test_review_stored_before_the_policy_count_is_never_ready_or_held(self):
        self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        self.queue.reviewed(self.job, self.head, {"state": "reviewed", "head": self.head, "findings": []})
        with sqlite3.connect(self.queue.path) as db:
            db.execute("DROP TABLE ledger_marks")  # The ledger as an earlier version left it.
        upgraded = ShepherdQueue(self.root / "ledger")
        self.assertEqual(upgraded.review_result(self.job, self.head)["policy_findings"], "unrecorded")
        self.service.queue = upgraded
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_review_in_flight_at_the_upgrade_and_finished_after_it_can_be_ready(self):
        self.assertTrue(self.worker.request_review(self.job, self.head))
        self.assertTrue(self.queue.start_review(self.job, self.head, 5, 12))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("DROP TABLE ledger_marks")  # Started by an earlier version, still running.
        upgraded = ShepherdQueue(self.root / "ledger")
        clean = dict(head=self.head, state="reviewed", findings=[], checks=[])
        upgraded.reviewed(self.job, self.head, private_result(json.dumps(clean), self.head))
        self.assertEqual(upgraded.review_result(self.job, self.head)["policy_findings"], 0)
        self.service.queue = upgraded
        self.assertTrue(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_review_recorded_after_the_upgrade_is_read_as_written(self):
        self.verdict()
        self.assertNotIn("policy_findings", self.queue.review_result(self.job, self.head))
        self.assertTrue(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_only_a_fully_covered_review_is_sealed(self):
        base = "e" * 40
        sealed = dict(head=self.head, state="reviewed", findings=[], checks=[],
                      review_revisions={"base": base, "preimage": base, "guidance": GUIDANCE, "default_branch": "main"})
        self.assertIn("review_revisions", private_result(json.dumps(sealed), self.head))
        timed_out = {"tool": "osv-scanner", "path": "uv.lock", "source": "local", "state": "could-not-check",
                     "findings": [], "reason": "static check time budget exhausted"}
        for incomplete in ({"static_checks": [timed_out]}, {"checks": [timed_out]}, {"state": "partial"},
                           {"state": "empty"}):
            with self.subTest(incomplete=incomplete):
                result = private_result(json.dumps(sealed | incomplete), self.head)
                self.assertNotIn("review_revisions", result)
        no_branch = sealed | {"review_revisions": {"base": base, "preimage": base, "guidance": GUIDANCE}}
        self.assertNotIn("review_revisions", private_result(json.dumps(no_branch), self.head))

    def test_recheck_only_observes_one_explicit_external_app(self):
        external = {"id": 91, "status": "in_progress", "app": {"slug": "external-app"}}
        self.assertEqual(app_evidence(external, "724/app-check", {"724/app-check"}),
                         ("724/app-check", 91, "external-app", "in_progress", None))
        self.assertEqual(app_evidence(external, "15368/app-check", {"15368/app-check"}), ())
        self.assertEqual(app_evidence(external, "724/app-check", {"724/app-check", "724/other"}), ())
        snap = Snapshot(self.head, "e"*40, "work/demo", "main", True, (), False)
        self.assertIsNone(missing_check(snap))

    def test_exhausted_forge_reads_publish_one_unknown_receipt_without_more_work(self):
        runtime = self.runtime()
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        runtime.save(self.job, {"commits": [], "candidate": self.next, "kind": "merge"})
        self.forge.last_change_head.side_effect = httpx.ReadTimeout("forge unavailable")

        with patch("cursor_pr.shepherd_worker.propose") as propose:
            for now in (1000, 1060, 1120, 1180, 1240, 1300):
                with patch("cursor_pr.shepherd_queue.time.time", return_value=now):
                    runtime.reconcile_inactive()
                    runtime.deliver_receipts()
            propose.assert_not_called()
        self.assertEqual(self.forge.last_change_head.call_count, 3)
        self.forge.notice.assert_called_once()
        self.assertIn(f"Push outcome was unknown when automatic reconciliation ended for candidate `{self.next}`.",
                      self.forge.notice.call_args.args[1])
        self.assertIn("Maintainer inspection", self.forge.notice.call_args.args[1])
        self.repo.push.assert_not_called()
        self.assertEqual(self.worker.usage(self.job), [0, 0])
        self.assertEqual(self.worker.active(), [])
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT candidate,delivery FROM handoff_recovery_receipts").fetchall(),
                             [(self.next, "delivered")])
            self.assertEqual(db.execute("SELECT confirmed FROM pushes").fetchone(), (0,))

    def test_corrupt_worker_journal_and_restart_preserve_the_exact_unknown_receipt(self):
        runtime = self.runtime()
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        journal = runtime.path(self.job)
        original = b"[" * 10000
        journal.write_bytes(original)
        for now in (1000, 1060):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=now):
                runtime.reconcile_inactive()
        self.forge.last_change_head.assert_not_called()
        self.service.queue = ShepherdQueue(self.root / "ledger")
        runtime = self.runtime()
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1120):
            runtime.reconcile_inactive()
        # A ledger from an older handoff build can already mark the probe exhausted.
        with sqlite3.connect(self.queue.path) as db:
            db.execute("UPDATE handoff_rechecks SET disposition='needs-human'")
        self.service.queue = ShepherdQueue(self.root / "ledger")
        runtime = self.runtime()
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1180):
            pending, = self.worker.pending_receipts()
            self.assertEqual(pending[:3], [73, 11, PUSH_UNKNOWN])
            self.assertEqual(pending[-1], self.next)
            runtime.deliver_receipts()
            runtime.reconcile_inactive()
            runtime.deliver_receipts()
        self.assertEqual(journal.read_bytes(), original)
        self.forge.last_change_head.assert_not_called()
        self.forge.notice.assert_called_once()
        self.assertIn(self.next, self.forge.notice.call_args.args[1])
        self.assertEqual(self.worker.usage(self.job), [0, 0])

    def test_late_confirmation_supersedes_pending_unknown_receipt(self):
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        for now in (1000, 1060, 1120):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=now):
                self.assertTrue(self.worker.reserve_probe(self.job, self.next))
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1180):
            pending, = self.worker.pending_receipts()
            self.assertEqual(pending[2], PUSH_UNKNOWN)
            self.assertTrue(self.worker.landed(self.job, self.next))
            self.assertFalse(self.worker.take_receipt(self.job, f"{PUSH_UNKNOWN}:{self.next}"))
            pending, = self.worker.pending_receipts()
            self.assertEqual(pending[2], "merge")
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT delivery FROM handoff_recovery_receipts").fetchone(), ("superseded",))

    def exhausted_candidate(self):
        runtime = self.runtime()
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        for now in (1000, 1060, 1120):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=now):
                self.assertTrue(self.worker.reserve_probe(self.job, self.next))
        return runtime

    def test_late_landed_observation_fences_a_claimed_unknown_before_notice(self):
        runtime = self.exhausted_candidate()
        take = self.worker.take_receipt

        def settle_after_claim(job, event):
            self.assertEqual(event, f"{PUSH_UNKNOWN}:{self.next}")
            self.assertTrue(take(job, event))
            self.assertTrue(self.worker.landed(job, self.next))
            return True

        with patch.object(self.worker, "take_receipt", side_effect=settle_after_claim):
            runtime.deliver_receipts()
        self.forge.notice.assert_not_called()
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        self.assertIn(f"Pushed merge commit `{self.next}`.", self.forge.notice.call_args.args[1])

    def test_retry_of_lost_prepublication_grant_rechecks_the_outcome(self):
        runtime = self.exhausted_candidate()
        self.dropped["receipt-current"] = 1

        def settle_after_lost_reply(action):
            self.assertEqual(action, "receipt-current")
            self.assertTrue(self.worker.landed(self.job, self.next))

        self.after_drop = settle_after_lost_reply
        runtime.deliver_receipts()
        self.forge.notice.assert_not_called()
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        self.assertIn(f"Pushed merge commit `{self.next}`.", self.forge.notice.call_args.args[1])

    def test_prepublication_grant_refusal_keeps_the_claim_retryable_on_restart(self):
        runtime = self.exhausted_candidate()
        self.busy["receipt-current"] = 1
        with self.assertRaises(Unavailable):
            runtime.deliver_receipts()
        self.forge.notice.assert_not_called()
        restarted = self.runtime()
        restarted.deliver_receipts()
        restarted.deliver_receipts()
        self.forge.notice.assert_called_once()
        self.assertIn(f"`{self.next}`", self.forge.notice.call_args.args[1])

    def test_absent_observation_during_send_delivers_one_authoritative_followup(self):
        runtime = self.exhausted_candidate()

        def settle_in_flight(number, message):
            self.assertIn("was unknown when automatic reconciliation ended", message)
            self.assertIn(self.next, message)
            self.assertTrue(self.worker.settle_push(self.job, self.next))

        self.forge.notice.side_effect = settle_in_flight
        runtime.deliver_receipts()
        self.forge.notice.side_effect = None
        self.assertTrue(self.worker.settle_push(self.job, self.next))  # Replay the same proof.
        row, = self.worker.pending_receipts()
        self.assertEqual(row[2], PUSH_ABSENT)
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.assertEqual(self.forge.notice.call_count, 2)
        self.assertIn(f"The final probe report confirmed candidate `{self.next}` was absent. "
                      "This resolves the earlier unknown outcome.", self.forge.notice.call_args.args[1])
        self.assertEqual(self.worker.usage(self.job), [0, 0])
        self.repo.push.assert_not_called()

    def test_absence_after_lost_prepublication_grant_does_not_claim_an_unposted_notice(self):
        runtime = self.exhausted_candidate()
        self.dropped["receipt-current"] = 1

        def settle_after_lost_reply(action):
            self.assertEqual(action, "receipt-current")
            self.assertTrue(self.worker.settle_push(self.job, self.next))

        self.after_drop = settle_after_lost_reply
        runtime.deliver_receipts()
        self.forge.notice.assert_not_called()
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        message = self.forge.notice.call_args.args[1]
        self.assertIn(f"The final probe report confirmed candidate `{self.next}` was absent", message)
        self.assertNotIn("resolves the earlier unknown outcome", message)
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT kind,delivery FROM handoff_recovery_receipts ORDER BY kind").fetchall(),
                             [(PUSH_ABSENT, "delivered"), (PUSH_UNKNOWN, "uncertain")])
            # The operator guide's outstanding-notice query must not ask for the stale notice.
            guide = (Path(__file__).parents[1] / "k8s/shepherd/README.md").read_text()
            query = guide[guide.index("SELECT project, number, comment, kind ||"):]
            self.assertEqual(db.execute(query[:query.index(";") + 1]).fetchall(), [])

    def test_older_worker_receipt_listing_never_carries_recovery_rows(self):
        self.exhausted_candidate()
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1180):
            self.assertEqual(self.worker.call("receipts"), [])
            row, = self.worker.pending_receipts()
        self.assertEqual(row[2], PUSH_UNKNOWN)

    def test_worker_against_older_handoff_still_lists_terminal_receipts(self):
        self.assertTrue(self.worker.finish(self.job, "blocked", reason="Stopped.", head=None))
        with patch.dict("cursor_pr.shepherd_handoff.VERBS") as verbs:
            del verbs["recovery-receipts"]
            row, = self.worker.pending_receipts()
        self.assertEqual(row[2:4], ["blocked", "Stopped."])

    def test_busy_recovery_listing_does_not_hold_back_terminal_receipts(self):
        self.assertTrue(self.worker.finish(self.job, "blocked", reason="Stopped.", head=None))
        self.busy["recovery-receipts"] = 1
        row, = self.worker.pending_receipts()
        self.assertEqual(row[2:4], ["blocked", "Stopped."])

    def test_reviewer_rechecks_deadline_even_without_worker_or_api_call(self):
        self.assertTrue(self.worker.request_review(self.job, self.head))
        with sqlite3.connect(self.queue.path) as db:
            db.execute("UPDATE handoff_runs SET deadline=0")
        self.assertFalse(self.queue.start_review(self.job, self.head, 5, 12))
        self.assertEqual(self.queue.usage(self.job), (0, 0))

    def test_worker_can_only_enqueue_one_head_before_the_next_admitted_candidate(self):
        self.verdict()
        self.assertFalse(self.worker.request_review(self.job, self.next))
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        # Admitted but not yet observed on the forge: no review of the candidate can be queued.
        self.assertFalse(self.worker.request_review(self.job, self.next))
        self.assertIsNone(self.queue.review_result(self.job, self.next))
        self.assertEqual([row[3] for row in self.queue.pending_reviews()], [])
        self.assertTrue(self.worker.landed(self.job, self.next))
        self.assertEqual([row[3] for row in self.queue.pending_reviews()], [self.next])
        self.assertTrue(self.worker.request_review(self.job, self.next) is not None)
        self.assertFalse(self.worker.request_review(self.job, "e" * 40))
        self.assertFalse(self.reserve(self.head))

    def runtime(self):
        self.settings = None
        self.worker.bind_settings(None)
        self.forge, self.repo = Mock(), Mock()
        self.forge.project.key, self.forge.project.requesters = self.project, {17}
        self.forge.targeted, self.forge.targeted_paths = {}, frozenset()
        self.snap = Snapshot(self.head, self.base, "work/demo", "main", False, (), False)
        self.forge.snapshot.return_value = self.snap
        self.repo.fetch.return_value = self.snap.base
        self.repo.repair_commit.return_value = self.next
        return Worker(self.worker, self.forge, self.root, lambda _: self.repo, 10, 100, 2, {"app.py"})

    def test_lost_reservation_and_admission_responses_charge_invoke_and_push_once(self):
        runtime = self.runtime()
        self.repair_verdict()
        self.dropped.update(reserve=1, admit=1)
        provider = Mock()
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(2))
            provider()
            return Mock(status="proposed", patch=b"diff")
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair):
            runtime.process(self.job)
        provider.assert_called_once()
        self.repo.push.assert_called_once_with(self.snap, self.next)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertEqual(json.loads(runtime.path(self.job).read_text())["commits"], [self.next])

    def test_retried_admission_rechecks_a_stop_before_any_forge_push(self):
        runtime = self.runtime()
        self.repo.fetch.return_value = "f"*40
        self.repo.merge_base_tip.return_value = self.next
        self.dropped["admit"] = 1
        self.after_drop = lambda _: self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        runtime.process(self.job)
        self.repo.push.assert_not_called()
        self.assertIsNone(self.queue.requester(self.job))

    def test_unacknowledged_reservation_hands_off_on_restart_without_inference(self):
        runtime = self.runtime()
        self.repair_verdict()
        self.dropped["reserve"] = 2
        def repair(*args, reserve, **kwargs):
            reserve(2)
            self.fail("Provider must not run with an ambiguous reservation")
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair) as proposal:
            with self.assertRaises(Unavailable):
                runtime.process(self.job)
            self.runtime().process(self.job)
        self.assertEqual(proposal.call_count, 1)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertIn("interrupted", json.loads(runtime.path(self.job).read_text())["reason"])
        self.repo.push.assert_not_called()

    def test_lost_finish_response_and_lost_publication_grant_deliver_one_terminal_receipt(self):
        runtime = self.runtime()
        diagnosis = "原因\x00" * 2000
        self.forge.snapshot.side_effect = Handoff(diagnosis)
        self.dropped.update(finish=1)
        with self.assertRaises(Unavailable):
            runtime.process(self.job)
        self.assertNotIn(list(self.job), self.worker.active())
        self.dropped.update({"take-receipt": 1, "delivered": 1})
        with self.assertRaises(Unavailable):
            runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        record = json.loads(runtime.path(self.job).read_text())
        self.assertEqual(record["diagnosis"], diagnosis)
        self.assertLessEqual(len(record["reason"].encode()), 1024)
        self.assertEqual(record["state"], "blocked")
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT delivery FROM handoff_receipts").fetchone()[0], "delivered")

    def test_ambiguous_forge_receipt_remains_visible_and_never_posts_twice(self):
        runtime = self.runtime()
        self.forge.notice.side_effect = httpx.ReadError("post response lost")
        self.assertTrue(self.worker.finish(self.job, "blocked", reason="inspect", head=self.head))
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT delivery FROM handoff_receipts").fetchone()[0], "uncertain")

    def test_explicit_revision_rejection_restores_unadmitted_journal(self):
        runtime = self.runtime()
        self.repo.fetch.return_value = "f"*40
        self.repo.merge_base_tip.return_value = self.next
        admit = self.worker.admit_push
        def change_before_admission(*args, **kwargs):
            self.settings = parse({"schema": 1, "revision": 2, "enabled": False})
            return admit(*args, **kwargs)
        with patch.object(self.worker, "admit_push", side_effect=change_before_admission):
            with self.assertRaises(Unavailable):
                runtime.process(self.job)
        self.repo.push.assert_not_called()
        record = json.loads(runtime.path(self.job).read_text())
        self.assertNotIn("candidate", record)
        self.assertNotIn("merged", record)

    def test_first_reservation_revision_rejection_clears_only_the_uncharged_marker(self):
        runtime = self.runtime()
        self.repair_verdict()
        original = self.worker.reserve
        def change_revision(*args, **kwargs):
            self.settings = parse({"schema": 1, "revision": 2, "enabled": True})
            return original(*args, **kwargs)
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(2))
            return Mock(status="proposed", patch=b"diff")
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair):
            with patch.object(self.worker, "reserve", side_effect=change_revision), self.assertRaises(Unavailable):
                runtime.process(self.job)
            self.assertEqual(self.queue.usage(self.job), (0, 5))
            self.assertNotIn("inference_head", json.loads(runtime.path(self.job).read_text()))
            self.runtime().process(self.job)
        self.repo.push.assert_called_once()

    def test_busy_ledger_before_reservation_clears_the_marker_and_retries(self):
        runtime = self.runtime()
        self.repair_verdict()
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(2))
            return Mock(status="proposed", patch=b"diff")
        self.busy["reserve"] = 1
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair):
            with self.assertRaises(Unavailable):
                runtime.process(self.job)
            self.assertNotIn("inference_head", json.loads(runtime.path(self.job).read_text()))
            self.runtime().process(self.job)
        self.repo.push.assert_called_once()

    def test_handler_reports_an_uncommitted_failure_distinctly(self):
        from http.server import HTTPServer
        from threading import Thread
        from cursor_pr.shepherd_handoff import Handler
        identities = self.root / "identities.json"
        identities.write_text(json.dumps(self.identities))
        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.identities = identities
        server.service = Mock(projects=self.projects)
        server.service.handle.side_effect = sqlite3.OperationalError("database is locked")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        response = httpx.post(f"http://127.0.0.1:{server.server_port}/v1/usage", json={"x": 1},
                              headers={"Authorization": "Bearer " + self.token,
                                       "X-Assay-Project-SHA256": hashlib.sha256(self.project.encode()).hexdigest()})
        self.assertEqual(response.status_code, 429)

    def test_reservation_response_lost_before_policy_rejection_retains_uncertainty(self):
        runtime = self.runtime()
        self.repair_verdict()
        self.dropped["reserve"] = 1
        def change(_):
            self.settings = parse({"schema": 1, "revision": 2, "enabled": False})
        self.after_drop = change
        def repair(*args, reserve, **kwargs):
            reserve(2)
            self.fail("Uncertain debit must not reach provider")
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair), self.assertRaises(Unavailable):
            runtime.process(self.job)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertEqual(json.loads(runtime.path(self.job).read_text())["inference_head"], self.head)

    def test_reviewer_reconciliation_queues_a_receipt_for_revoked_claimed_jobs(self):
        runtime = self.runtime()
        self.queue.reconcile({})
        self.queue.reconcile({})
        runtime.deliver_receipts()
        self.forge.notice.assert_called_once()
        self.assertIn("revoked", self.forge.notice.call_args.args[1])
        with sqlite3.connect(self.queue.path) as db:
            # Other project has an unclaimed adoption so no worker can receive its outbox entry.
            self.assertEqual(db.execute("SELECT project,delivery FROM handoff_receipts").fetchall(),
                             [(self.project, "delivered")])

    def test_offline_worker_gets_deadline_receipt_after_independent_reviewer_cycle(self):
        runtime = self.runtime()
        with sqlite3.connect(self.queue.path) as db:
            db.execute("UPDATE handoff_runs SET deadline=0")
        self.queue.reconcile(self.projects)
        self.assertNotIn(list(self.job), self.worker.active())
        runtime.deliver_receipts()
        self.assertIn("deadline", self.forge.notice.call_args.args[1])

    def test_lost_push_settlement_reply_delivers_undo_after_stop_and_restart(self):
        runtime = self.runtime()
        self.repo.fetch.return_value = "f"*40
        self.repo.merge_base_tip.return_value = self.next
        self.dropped["landed"] = 1
        self.after_drop = lambda _: self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        with self.assertRaises(Unavailable):
            runtime.process(self.job)
        self.repo.push.assert_called_once()
        self.forge.notice.assert_not_called()
        self.assertEqual(self.worker.active(), [])
        self.assertEqual(self.worker.inactive_pushes(self.project), [])
        restarted = self.runtime()
        restarted.deliver_receipts()
        restarted.deliver_receipts()
        self.forge.notice.assert_called_once()
        self.assertIn("git revert -m 1 " + self.next, self.forge.notice.call_args.args[1])
        record = json.loads(restarted.path(self.job).read_text())
        self.assertEqual(record["expected"], self.next)
        self.assertEqual(record["commits"], [self.next])
        self.assertNotIn("candidate", record)
        self.repo.push.assert_not_called()

    def test_reviewer_holds_revision_lock_through_ledger_commit(self):
        self.service.settings = None
        settings_file = self.root / "settings.json"
        settings_file.write_text(json.dumps({"schema": 1, "revision": 1, "enabled": True, "max_total_tokens": 12}))
        ledger = self.root / "ledger"
        transaction = self.queue.transaction
        def check_lock():
            fd = os.open(ledger, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        @contextmanager
        def observed():
            check_lock()
            with transaction() as queue:
                yield queue
            check_lock()
        with patch.dict(os.environ, SHEPHERD_SETTINGS_FILE=str(settings_file), SHEPHERD_STATE_DIR=str(ledger)), \
             patch.object(self.queue, "transaction", observed):
            self.assertEqual(self.worker.requester(self.job), 17)

    def test_paid_patch_survives_definitive_policy_change_and_never_runs_provider_twice(self):
        runtime = self.runtime()
        self.repair_verdict()
        patch_bytes = b"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y\n"
        original = self.worker.admit_push
        def decline(*args, **kwargs):
            self.settings = parse({"schema": 1, "revision": 2, "enabled": True})
            return original(*args, **kwargs)
        def repair(*args, reserve, **kwargs):
            self.assertTrue(reserve(2))
            return Mock(status="proposed", patch=patch_bytes)
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair) as provider:
            with patch.object(self.worker, "admit_push", side_effect=decline), self.assertRaises(Unavailable):
                runtime.process(self.job)
            self.runtime().process(self.job)
        provider.assert_called_once()
        self.repo.push.assert_not_called()
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        journal = runtime.path(self.job)
        record = json.loads(journal.read_text())
        self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("inference_head", record)
        self.assertEqual(record["proposal"]["patch"].encode(), patch_bytes)
        self.assertEqual((record["proposal"]["head"], record["proposal"]["base"]), (self.head, self.snap.base))
        self.assertIn("Repair inference completed", record["reason"])
        self.assertIn(journal.name, record["reason"])

    def test_receipt_and_failed_job_preserve_corrupt_journal_and_publish_once(self):
        runtime = self.runtime()
        journal = runtime.path(self.job)
        original = b'{"commits":["prior-commit"],"history":"truncated'
        journal.write_bytes(original)
        runtime.run_job(self.job)
        runtime.deliver_receipts()
        runtime.deliver_receipts()
        self.assertEqual(journal.read_bytes(), original)
        self.forge.notice.assert_called_once()
        self.assertIn("journal is unreadable", self.forge.notice.call_args.args[1])

    def test_receipt_preserves_permission_denied_journal_and_still_signals_maintainer(self):
        runtime = self.runtime()
        journal = runtime.path(self.job)
        original = b'{"history":"keep"}'
        journal.write_bytes(original)
        self.worker.finish(self.job, "blocked", reason="inspect", head=None)
        with patch.object(runtime, "read_journal", side_effect=PermissionError):
            runtime.deliver_receipts()
            runtime.deliver_receipts()
        self.assertEqual(journal.read_bytes(), original)
        self.forge.notice.assert_called_once()

    def test_first_credential_failure_or_auth_rejection_does_not_consume_repair(self):
        runtime = self.runtime()
        self.repair_verdict()
        original = self.worker.reserve
        def repair(*args, reserve, **kwargs):
            reserve(2)
            self.fail("Rejected reservation must not reach the provider")
        for mode in ("file", "401", "403"):
            with self.subTest(mode=mode):
                def decline(*args, **kwargs):
                    if mode == "file":
                        self.token_file.unlink()
                    elif mode == "401":
                        self.token_file.write_text("x"*32)
                    else:
                        self.service.projects = {}
                    return original(*args, **kwargs)
                with patch("cursor_pr.shepherd_worker.propose", side_effect=repair), \
                     patch.object(self.worker, "reserve", side_effect=decline), self.assertRaises(Unavailable):
                    runtime.process(self.job)
                self.assertEqual(self.queue.usage(self.job), (0, 5))
                self.assertNotIn("inference_head", json.loads(runtime.path(self.job).read_text()))
                self.token_file.write_text(self.token)
                self.service.projects = self.projects

    def test_token_disappearing_after_committed_debit_preserves_uncertainty(self):
        runtime = self.runtime()
        self.repair_verdict()
        self.dropped["reserve"] = 1
        self.after_drop = lambda _: self.token_file.unlink()
        def repair(*args, reserve, **kwargs):
            reserve(2)
            self.fail("Unacknowledged reservation must not reach the provider")
        with patch("cursor_pr.shepherd_worker.propose", side_effect=repair), self.assertRaises(Unavailable):
            runtime.process(self.job)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertEqual(json.loads(runtime.path(self.job).read_text())["inference_head"], self.head)

    def test_retry_classifies_all_connection_failures_and_keeps_any_dispatched_attempt_uncertain(self):
        from cursor_pr.shepherd_client import NotGranted
        runtime = self.runtime()
        self.repair_verdict()
        original = self.worker.reserve
        def repair(*args, reserve, **kwargs):
            reserve(2)
            self.fail("Unavailable reservation must not reach inference")
        for errors, certain in (((httpx.ConnectError, httpx.ConnectTimeout), True),
                                ((httpx.PoolTimeout, httpx.PoolTimeout), True),
                                ((httpx.ReadTimeout, httpx.ConnectError), False),
                                ((httpx.ConnectTimeout, httpx.WriteTimeout), False)):
            with self.subTest(errors=errors):
                def unreachable(*args, **kwargs):
                    with patch.object(self.worker.client, "post", side_effect=[err("interrupted") for err in errors]):
                        return original(*args, **kwargs)
                with patch("cursor_pr.shepherd_worker.propose", side_effect=repair), \
                     patch.object(self.worker, "reserve", side_effect=unreachable), self.assertRaises(Unavailable) as raised:
                    runtime.process(self.job)
                self.assertEqual(isinstance(raised.exception, NotGranted), certain)
                record = json.loads(runtime.path(self.job).read_text())
                self.assertEqual("inference_head" not in record, certain)
                # Reset the local test fixture between independent transport cases.
                record.pop("inference_head", None)
                runtime.save(self.job, record)

    def final_probe(self, present):
        runtime = self.runtime()
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        runtime.save(self.job, {"commits": [], "candidate": self.next, "kind": "merge", "negative_reads": 2})
        self.forge.last_change_head.return_value = "d"*40
        self.forge.contains_commit.return_value = present
        for seen in (1000, 1060):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=seen):
                self.assertTrue(self.worker.reserve_probe(self.job, self.next))
        return runtime, runtime.observation_path(self.job, self.next)

    def inconclusive_final_probe(self, reads):
        runtime = self.runtime()
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        runtime.save(self.job, {"commits": [], "candidate": self.next, "kind": "merge"})
        self.forge.contains_commit.return_value = False
        self.forge.last_change_head.side_effect = reads
        for seen in (1000, 1060, 1120, 1180, 1240):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=seen), self.assertNoLogs(level="ERROR"):
                runtime.reconcile_inactive()
        return runtime.observation_path(self.job, self.next)

    def test_failed_forge_read_still_leaves_an_observation_for_the_last_probe(self):
        path = self.inconclusive_final_probe([httpx.ReadTimeout("forge"), "d"*40, "e"*40])
        # Two successful negative reads are fewer than the three that settle absence.
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".reported").exists())
        observation = json.loads(path.with_suffix(".needs-human").read_text())
        self.assertEqual((observation["tip"], observation["present"], observation["negative_reads"]),
                         ("e"*40, False, 2))
        self.assertEqual(self.queue.inactive_pushes(self.project), [(73, 11, self.next)])
        self.assertEqual(self.forge.last_change_head.call_count, 3)

    def test_two_failed_probes_then_one_stale_read_does_not_settle_the_push_as_absent(self):
        path = self.inconclusive_final_probe([httpx.ReadTimeout("forge"), httpx.ConnectError("forge"), "d"*40])
        self.assertFalse(path.with_suffix(".reported").exists())
        observation = json.loads(path.with_suffix(".needs-human").read_text())
        self.assertEqual((observation["candidate"], observation["tip"], observation["present"],
                          observation["negative_reads"]), (self.next, "d"*40, False, 1))
        self.assertEqual(self.queue.inactive_pushes(self.project), [(73, 11, self.next)])
        with sqlite3.connect(self.queue.path) as db:
            self.assertEqual(db.execute("SELECT attempts,disposition FROM handoff_rechecks").fetchone(),
                             (3, "needs-human"))

    def test_inconclusive_final_probe_renamed_to_pending_is_not_replayed_into_settlement(self):
        path = self.inconclusive_final_probe([httpx.ReadTimeout("forge"), httpx.ConnectError("forge"), "d"*40])
        self.assertIs(json.loads(path.with_suffix(".needs-human").read_text())["inconclusive"], True)
        path.with_suffix(".needs-human").replace(path)
        runtime = self.runtime()
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1300):
            runtime.reconcile_inactive()
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".reported").exists())
        self.assertTrue(path.with_suffix(".needs-human").is_file())
        self.assertEqual(self.queue.inactive_pushes(self.project), [(73, 11, self.next)])

    def test_ledger_numbers_each_reserved_probe(self):
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="merge"))
        self.queue.commands(*self.job[:2], [(12, 17, "/shepherd stop")])
        for attempt in range(3):
            with patch("cursor_pr.shepherd_queue.time.time", return_value=1000 + attempt * 60):
                self.assertEqual(self.worker.reserve_probe(self.job, self.next), attempt + 1)
        with patch("cursor_pr.shepherd_queue.time.time", return_value=2000):
            self.assertEqual(self.worker.reserve_probe(self.job, self.next), 0)

    def test_final_positive_observation_replays_after_restart_and_reports_undo_without_forge_probe(self):
        runtime, path = self.final_probe(True)
        with patch.object(self.worker, "landed", side_effect=Unavailable), \
             patch("cursor_pr.shepherd_queue.time.time", return_value=1120):
            runtime.reconcile_inactive()
        observation = json.loads(path.read_text())
        self.assertEqual((observation["tip"], observation["present"], observation["reports"]), ("d"*40, True, 1))
        self.forge.last_change_head.assert_called_once()
        restarted = self.runtime()
        self.assertEqual(self.worker.inactive_pushes(self.project), [])
        restarted.reconcile_inactive()
        restarted.deliver_receipts()
        restarted.reconcile_inactive()
        self.forge.last_change_head.assert_not_called()
        self.forge.notice.assert_called_once()
        self.assertIn("git revert -m 1 " + self.next, self.forge.notice.call_args.args[1])
        self.assertTrue(path.with_suffix(".reported").is_file())

    def test_final_negative_observation_replays_lost_settlement_ack_after_server_finished(self):
        runtime, path = self.final_probe(False)
        self.dropped["settle"] = 1
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1120):
            runtime.reconcile_inactive()
        self.assertEqual(self.queue.inactive_pushes(self.project), [])
        self.assertFalse(json.loads(path.read_text())["present"])
        restarted = self.runtime()
        restarted.reconcile_inactive()
        self.forge.last_change_head.assert_not_called()
        self.assertTrue(path.with_suffix(".reported").is_file())
        self.assertFalse(path.exists())
        with patch("cursor_pr.shepherd_queue.time.time", return_value=1300):
            self.assertEqual(self.worker.pending_receipts(), [])

    def test_final_observation_acknowledgement_budget_preserves_manual_evidence(self):
        runtime, path = self.final_probe(True)
        with patch.object(self.worker, "landed", side_effect=Unavailable) as report:
            for step in range(6):
                with patch("cursor_pr.shepherd_queue.time.time", return_value=1120+120*step):
                    runtime.reconcile_inactive()
        self.assertEqual(report.call_count, 3)
        self.forge.last_change_head.assert_called_once()
        observation = json.loads(path.with_suffix(".needs-human").read_text())
        self.assertEqual((observation["reports"], observation["candidate"], observation["present"]), (3, self.next, True))
        self.assertEqual(self.queue.inactive_pushes(self.project), [(73, 11, self.next)])

    def test_terminal_journal_write_failure_blocks_in_ledger_and_other_jobs_still_run(self):
        import errno
        runtime = self.runtime()
        jobs = [self.job]
        for number in (74, 75):
            self.queue.commands(self.project, number, [(11, 17, "/shepherd")])
            jobs.append((self.project, number, 11))
        errors = {jobs[0]: errno.ENOSPC, jobs[1]: errno.EROFS}
        for job in jobs:
            runtime.save(job, {"history": "preserve", "commits": []})
        existing = {job: runtime.path(job).read_bytes() for job in errors}
        save = runtime.save
        def write(job, record):
            if tuple(job) in errors:
                raise OSError(errors[tuple(job)], "storage unavailable")
            save(job, record)
        self.forge.snapshot.side_effect = Handoff("Maintainer action required")
        with patch.object(runtime, "save", side_effect=write):
            for job in self.worker.active():
                runtime.run_job(job)
        self.assertEqual(self.worker.active(), [])
        for job in errors:
            self.assertEqual(runtime.path(job).read_bytes(), existing[job])
        with sqlite3.connect(self.queue.path) as db:
            rows = db.execute("SELECT number,reason FROM outcomes WHERE project=? ORDER BY number", (self.project,)).fetchall()
        self.assertIn("errno " + str(errno.ENOSPC), rows[0][1])
        self.assertIn("errno " + str(errno.EROFS), rows[1][1])
        self.assertEqual(rows[2][1], "Maintainer action required")
        self.assertEqual(self.forge.notice.call_count, 3)
