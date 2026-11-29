import io
import json
import os
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

import yaml

from cursor_pr import laya_examples, outcomes

CHANGE = "https://github.com/org/repo/pull/7"
OTHER = "https://github.com/org/other/pull/3"
DAY = 86400
NOW = 1_800_000_000.0
LINES = ["before()", "suspect()", "after()"]


def finding(title="Unchecked error", message="os.Remove can fail."):
    return {"path": "app.py", "line": 2, "end_line": 2, "title": title, "message": message}


class LayaExamplesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        environment = patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.state), "REVIEW_WITHHELD_IDENTIFIERS": "",
                                              "REVIEW_PRIVATE_REPOSITORIES": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = NOW - 60 * DAY

    def review(self, head, findings, address=CHANGE, days_later=1):
        self.clock += days_later * DAY
        plan = outcomes.publication_plan(address, head * 40, findings, {"app.py": dict(enumerate(LINES, 1))},
                                         {"app.py"}, seen=self.clock)
        outcomes.commit(self.state, plan)

    def export(self, **kwargs):
        lines, counts = laya_examples.export(self.state, now=NOW, **kwargs)
        return [json.loads(line) for line in lines], counts

    def thread_of(self, address=CHANGE):
        with outcomes.ledger(self.state, persist=False) as db:
            return {thread for _, thread in outcomes.derive(db, *outcomes.scope(address)).values()}

    def dispose(self, address, disposition):
        """Record a disposition of the change's open sighting through the ledger's own API."""
        project, number = outcomes.scope(address)
        with outcomes.ledger(self.state, persist=True) as db:
            (identity,) = [i for i, (status, _) in outcomes.derive(db, project, number).items() if status == "open"]
            outcomes.record_disposition(db, project, number, outcomes.thread_id(*identity), identity[0],
                                        disposition, "operator", "2026-11-29T12:00:00Z")

    def test_repeated_then_gone_is_real_and_a_single_sighting_then_gone_is_skipped(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        self.review("a", [finding("Other thing")], address=OTHER)
        self.review("b", [], address=OTHER)
        examples, counts = self.export()
        self.assertEqual(len(examples), 1)
        example = examples[0]
        self.assertEqual(set(example), {"text", "question", "label", "source", "evidence"})
        self.assertEqual((example["question"], example["label"], example["evidence"]),
                         ("real", "real", "ledger:repeated-then-gone"))
        (thread,) = self.thread_of()
        self.assertEqual(example["source"], f"{CHANGE}#{thread}")
        # The posted title and message, never the source by default.
        self.assertEqual(example["text"], "Unchecked error\n\nos.Remove can fail.")
        self.assertNotIn("suspect()", example["text"])
        self.assertEqual(counts["skipped:unlabelled"], 1)
        self.assertEqual(counts["without_message"], 0)
        self.assertEqual(counts["dispositions_table"], 0)

    def test_still_open_is_skipped_until_the_change_settles_then_ignored_is_nit(self):
        for head in "abc":
            self.review(head, [finding()])
        lines, counts = laya_examples.export(self.state, now=self.clock + DAY)
        self.assertEqual(lines, [])
        self.assertEqual(counts["skipped:unlabelled"], 1)
        # Same ledger, read 14 days after the last review: the author left it at three heads.
        lines, _ = laya_examples.export(self.state, now=self.clock + laya_examples.SETTLED_DAYS * DAY)
        self.assertEqual([(e["label"], e["evidence"]) for e in map(json.loads, lines)], [("nit", "ledger:ignored")])

    def test_two_heads_still_open_is_not_ignored(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        examples, _ = self.export()
        self.assertEqual(examples, [])

    def test_recorded_dispositions_win_and_a_stale_one_falls_back(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("a", [finding("Style nit")], address=OTHER)
        self.dispose(CHANGE, "dismissed")
        self.dispose(OTHER, "fixed")
        examples, counts = self.export()
        self.assertEqual(sorted((e["source"].split("#")[0], e["label"], e["evidence"]) for e in examples), [
            (OTHER, "real", "disposition:fixed"), (CHANGE, "nit", "disposition:dismissed")])
        self.assertEqual(counts["dispositions_table"], 1)
        # A finding raised again after its confirmation needs a fresh one.
        self.review("c", [finding()])
        self.review("d", [])
        examples, counts = self.export()
        # The dismissal is stale, and the sightings may not overrule it: no example.
        self.assertEqual([e for e in examples if e["source"].startswith(CHANGE)], [])
        self.assertEqual(counts["skipped:stale-disposition"], 1)
        examples, counts = self.export(derived=False)
        self.assertEqual([e["evidence"] for e in examples], ["disposition:fixed"])
        self.assertEqual(counts["skipped:stale-disposition"], 1)

    def test_confirmed_only_without_the_table_gives_nothing(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        examples, counts = self.export(derived=False)
        self.assertEqual(examples, [])
        self.assertEqual(counts["skipped:no-disposition"], 1)
        self.assertIn("No disposition table", laya_examples.summary(counts, False))

    def gone(self, title, address):
        self.review("a", [finding(title)], address=address)
        self.review("b", [finding(title)], address=address)
        self.review("c", [], address=address)

    def test_withheld_identifiers_and_private_repositories_are_left_out(self):
        self.gone("Leaks the acme-internal token", CHANGE)
        self.gone("Same bug as in org/secret-repo", OTHER)
        self.gone("Mail admin@example.com about it", "https://github.com/org/third/pull/1")
        self.gone("Plain finding", "https://github.com/codename-x/app/pull/2")
        self.gone("Plain finding", "https://github.com/org/secret-repo/pull/4")
        with patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": "ACME-INTERNAL, codename-x",
                                     "REVIEW_PRIVATE_REPOSITORIES": "org/secret-repo"}):
            examples, counts = self.export()
        # A private repository's own finding stays, under its own name; text naming it does not.
        self.assertEqual([e["source"].split("#")[0] for e in examples], ["https://github.com/org/secret-repo/pull/4"])
        self.assertEqual(counts["skipped:withheld"], 4)
        examples, _ = self.export()
        self.assertEqual(len(examples), 4)  # the e-mail address is refused everywhere

    def test_private_repositories_come_from_the_project_configuration(self):
        self.gone("Same bug as in org/secret-repo", CHANGE)
        rows = [{"provider": "github", "url": "https://github.com/org/secret-repo", "checkout": str(self.state),
                 "requester_ids": [1], "visibility": "private"},
                {"provider": "github", "url": "https://github.com/org/repo", "checkout": str(self.state),
                 "requester_ids": [1], "visibility": "public"}]
        (self.state / "projects.json").write_text(json.dumps({"projects": rows}))
        del os.environ["REVIEW_PRIVATE_REPOSITORIES"]
        self.addCleanup(os.environ.pop, "REVIEW_PRIVATE_REPOSITORIES", None)
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main([]), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(os.environ["REVIEW_PRIVATE_REPOSITORIES"], "org/secret-repo")
        (self.state / "projects.json").unlink()
        del os.environ["REVIEW_PRIVATE_REPOSITORIES"]
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(laya_examples.main([]), 1)
        self.assertIn("REVIEW_PRIVATE_REPOSITORIES", err.getvalue())

    def test_message_and_cited_line_when_present(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        # A sighting recorded before the ledger kept messages has the title only.
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                cited = json.loads(raw)
                cited.pop("message", None)
                db.execute("UPDATE findings SET cited=? WHERE rowid=?", (json.dumps(cited), rowid))
            db.commit()
        (example,), counts = self.export()
        self.assertEqual(example["text"], "Unchecked error")
        self.assertEqual(counts["without_message"], 1)
        self.review("d", [])
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?",
                           (json.dumps(dict(json.loads(raw), message="os.Remove can fail.")), rowid))
            db.commit()
        (example,), counts = self.export()
        self.assertEqual(example["text"], "Unchecked error\n\nos.Remove can fail.")
        self.assertEqual(counts["without_message"], 0)
        (example,), _ = self.export(with_cited_line=True)
        self.assertEqual(example["text"], "Unchecked error\n\nos.Remove can fail.\n\nCited line: suspect()")

    def test_a_long_message_is_cut(self):
        self.gone("Long", CHANGE)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?",
                           (json.dumps(dict(json.loads(raw), message="x" * 100_000)), rowid))
            db.commit()
        (example,), _ = self.export()
        self.assertEqual(len(example["text"]), laya_examples.MAX_TEXT_CHARS)

    def test_the_ledger_is_only_read(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        database = self.state / outcomes.NAME
        before = database.read_bytes(), sorted(p.name for p in self.state.iterdir())
        self.export()
        self.assertEqual((database.read_bytes(), sorted(p.name for p in self.state.iterdir())), before)
        # The connection itself refuses a write.
        with closing(laya_examples.open_read_only(self.state)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM findings")

    def test_no_ledger_or_another_version_is_an_error_and_creates_nothing(self):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(laya_examples.main(["--state", str(self.state)]), 1)
        self.assertIn("No finding ledger", err.getvalue())
        self.assertEqual(list(self.state.iterdir()), [])
        self.review("a", [finding()])
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            db.execute(f"PRAGMA user_version={outcomes.VERSION + 1}")
            db.commit()
        out = self.state / "examples.jsonl"
        out.write_text("earlier export\n")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(laya_examples.main(["--state", str(self.state), "--out", str(out)]), 1)
        self.assertIn("version", err.getvalue())
        self.assertEqual(out.read_text(), "earlier export\n")

    def test_out_may_not_be_the_ledger(self):
        self.gone("Finding", CHANGE)
        database = self.state / outcomes.NAME
        before = database.read_bytes()
        os.symlink(database, self.state / "link.jsonl")
        os.link(database, self.state / "hard.jsonl")
        for out in (database, self.state / "link.jsonl", self.state / "hard.jsonl",
                    self.state / "." / outcomes.NAME, self.state / f"{outcomes.NAME}-journal"):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(laya_examples.main(["--out", str(out)]), 1, out)
            self.assertIn("ledger", err.getvalue())
            self.assertEqual(database.read_bytes(), before)

    def test_an_existing_stricter_mode_is_kept(self):
        self.gone("Finding", CHANGE)
        out = self.state / "examples.jsonl"
        out.write_text("")
        out.chmod(0o400)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main(["--out", str(out)]), 0)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o400)
        self.assertEqual(len(out.read_text().splitlines()), 1)

    def test_main_writes_a_private_file_and_a_summary(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        out = self.state / "examples.jsonl"
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(laya_examples.main(["--out", str(out)]), 0)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.state.iterdir() if p.name.endswith(".tmp")], [])
        out.chmod(0o644)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main(["--out", str(out)]), 0)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual(len(out.read_text().splitlines()), 1)
        self.assertIn("1 real, 0 nit", err.getvalue())
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main([]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["label"], "real")

    def test_the_example_question_matches_the_calibration_job(self):
        job = Path(__file__).resolve().parent.parent / "k8s" / "laya" / "calibration-job.yaml"
        config = next(d for d in yaml.safe_load_all(job.read_text())
                      if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "laya-calibrate-questions")
        (question,) = json.loads(config["data"]["questions.json"])
        self.assertEqual((question["id"], question["type"], question["options"]),
                         (laya_examples.QUESTION, "yesno", [laya_examples.REAL, laya_examples.NIT]))


if __name__ == "__main__":
    unittest.main()
