from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from cursor_pr.shepherd_client import RemoteQueue, Unavailable
from cursor_pr.shepherd_handoff import Rejected, Service, authenticate
from cursor_pr.shepherd_queue import ShepherdQueue
from cursor_pr.shepherd_settings import parse


class HandoffTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.queue = ShepherdQueue(self.root / "ledger")
        self.project = "github/github.com/org/demo"
        self.other = "gitlab/gitlab.com/org/demo"
        self.job = self.project, 73, 11
        self.head, self.next = "a" * 40, "b" * 40
        self.projects = {p: Mock(requesters={17}) for p in (self.project, self.other)}
        self.settings = parse({"schema": 1, "revision": 1, "enabled": True, "max_total_tokens": 12})
        self.service = Service(self.queue, self.projects, 10, 100, 2, lambda: self.settings)
        for key in self.projects:
            self.queue.commands(key, 73, [(11, 17, "/shepherd")])
        self.token = "a" * 32
        self.token_file = self.root / "token"
        self.token_file.write_text(self.token)
        self.identities = {self.project: hashlib.sha256(self.token.encode()).hexdigest()}
        self.worker = self.client("c" * 32)
        self.assertEqual(self.worker.requester(self.job), 17)

    def client(self, holder):
        def dispatch(request):
            try:
                project = authenticate(request.headers["Authorization"], self.identities)
                answer = self.service.handle(project, request.url.path[4:], json.loads(request.content))
            except Rejected as err:
                return httpx.Response(err.status)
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

    def test_durable_claim_does_not_transfer_after_client_or_server_restart(self):
        other = self.client("d" * 32)
        self.assertIsNone(other.requester(self.job))
        self.assertEqual(other.active(), [])
        with self.assertRaises(Unavailable):
            other.admit_push(self.job, self.head, self.next, kind="merge")
        self.service.queue = ShepherdQueue(self.root / "ledger")
        self.assertEqual(self.client(self.worker.holder).requester(self.job), 17)

    def test_concurrent_and_replayed_reservations_charge_and_authorize_only_once(self):
        self.verdict(["diagnostic"])
        with ThreadPoolExecutor(max_workers=4) as threads:
            answers = list(threads.map(lambda _: self.reserve(), range(8)))
        self.assertEqual(answers.count(True), 1)
        self.assertEqual(self.queue.usage(self.job), (1, 7))
        self.assertTrue(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.assertFalse(self.worker.admit_push(self.job, self.head, self.next, kind="repair"))
        self.worker.settle_push(self.job, self.next)
        self.assertFalse(self.reserve(self.next))  # No independent review of the candidate.
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))

    def test_ready_requires_exact_clean_independent_verdict(self):
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.verdict()
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.next))
        self.assertTrue(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.assertFalse(self.worker.finish(self.job, "ready", reason="ready", head=self.head))
        self.assertEqual(self.queue.active(), [(self.other, 73, 11)])

    def test_server_ceiling_controls_final_admission_even_if_worker_has_more(self):
        self.verdict(["fix"])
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
        self.worker.settle_push(self.job, self.next)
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
        self.verdict(["fix"])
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
        self.assertTrue(self.worker.request_review(self.job, self.next))
        self.assertFalse(self.worker.request_review(self.job, "e" * 40))
        self.assertFalse(self.reserve(self.head))
