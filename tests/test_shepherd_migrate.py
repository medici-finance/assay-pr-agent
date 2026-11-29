import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from cursor_pr.shepherd_migrate import export
from cursor_pr.shepherd_queue import ShepherdQueue


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "old"
        self.dest = self.source.parent / "export"
        self.queue = ShepherdQueue(self.source)
        self.projects = ("github/github.com/a/one", "gitlab/gitlab.com/b/two")
        for project in self.projects:
            self.queue.commands(project, 7, [(41, 9, "/shepherd")])
            job = project, 7, 41
            self.queue.reserve(job, 250, token_limit=300, attempt_limit=1)
            self.journal = self.source / (hashlib.sha256(json.dumps(job).encode()).hexdigest() + ".json")
            self.journal.write_text(json.dumps({"started": 123, "expected": project}))

    def test_split_two_projects_keep_debits_and_journals_and_refuse_overwrite(self):
        report = export(self.source, self.dest)
        self.assertEqual((2, 2), (report["adoptions"], report["journals"]))
        self.assertEqual((2, 0), (report["active_adoptions"], report["adoptions_with_unconfirmed_pushes"]))
        ledger = ShepherdQueue(self.dest / "reviewer")
        for project in self.projects:
            job = project, 7, 41
            self.assertEqual((1, 250), ledger.usage(job))
            self.assertFalse(ledger.reserve(job, 1, token_limit=300, attempt_limit=1))
            directory = self.dest / "workers" / report["project_directories"][project]
            journal, = directory.iterdir()
            self.assertEqual(project, json.loads(journal.read_text())["expected"])
        self.assertEqual([], list((self.dest / "reviewer").glob("*.json")))
        with self.assertRaises(FileExistsError):
            export(self.source, self.dest)

    def test_reject_journal_that_the_runtime_cannot_resume(self):
        for invalid in ("abc123", {"head": "abc123"}):
            with self.subTest(invalid=invalid):
                self.journal.write_text(json.dumps({"commits": invalid}))
                with self.assertRaisesRegex(ValueError, "Invalid shepherd journal"):
                    export(self.source, self.dest)
                self.assertFalse(self.dest.exists())

    def test_missing_charged_journal_and_unattributed_file_abort_without_editing_source(self):
        extra = self.source / "unowned.json"
        extra.write_text("{}")
        with self.assertRaisesRegex(ValueError, "Unattributed"):
            export(self.source, self.dest)
        extra.unlink()
        self.queue.finish((self.projects[-1], 7, 41), "blocked", reason="drained")
        self.journal.unlink()
        with self.assertRaisesRegex(ValueError, "Missing journal"):
            export(self.source, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual(1, len(self.queue.active()))
