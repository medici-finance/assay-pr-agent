import io
import json
import os
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
import sqlite3
import stat
import subprocess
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
                         ("kind", "defect", "ledger:repeated-then-gone"))
        (thread,) = self.thread_of()
        self.assertEqual(example["source"], f"{CHANGE}#{thread}")
        # A labelled state, key facts first, with the cited line and no diff.
        self.assertEqual(example["text"], "Code review finding\nFile: app.py (line 2)\nLanguage: Python\nFinding: Unchecked error\nWhy it matters: os.Remove can fail.\nCited line: suspect()")
        self.assertEqual(counts["skipped:unlabelled"], 1)
        self.assertEqual(counts["without_message"], 0)
        self.assertEqual(counts["dispositions_table"], 0)

    def test_a_clean_review_under_another_spelling_of_the_change_counts(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        # The clean review of head c was recorded under an older spelling of the same change.
        project, number = outcomes.scope(CHANGE)
        legacy = project.replace("https://github.com", "https://GitHub.com:443")
        self.assertEqual(outcomes.canonical(legacy), project)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            db.execute("INSERT INTO reviewed_heads VALUES (?,?,?,?)", (legacy, number, "c" * 40, self.clock + DAY))
            db.commit()
        examples, _ = self.export()
        self.assertEqual([(e["label"], e["evidence"]) for e in examples], [("defect", "ledger:repeated-then-gone")])
        # A sighting recorded under both spellings is one thread, and the change one change.
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            db.execute("INSERT INTO findings SELECT ?, number, head, path, start, \"end\", digest, cited FROM findings "
                       "WHERE head=?", (legacy, "b" * 40))
            db.commit()
        examples, _ = self.export()
        self.assertEqual(len(examples), 1)
        self.assertTrue(examples[0]["source"].startswith(project + "/"))

    def test_a_change_recorded_only_under_an_old_spelling_is_exported(self):
        self.review("a", [finding()])
        self.review("b", [finding()])
        self.review("c", [])
        self.dispose(CHANGE, "fixed")
        project, _ = outcomes.scope(CHANGE)
        legacy = project.replace("https://github.com", "https://GitHub.com:443")
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for table in ("findings", "reviewed_heads", "finding_dispositions"):
                db.execute(f"UPDATE {table} SET project=?", (legacy,))
            db.commit()
        examples, _ = self.export()
        self.assertEqual([(e["label"], e["evidence"]) for e in examples], [("defect", "disposition:fixed")])

    def test_still_open_is_skipped_until_the_change_settles_then_ignored_is_nit(self):
        for head in "abc":
            self.review(head, [finding()])
        lines, counts = laya_examples.export(self.state, now=self.clock + DAY)
        self.assertEqual(lines, [])
        self.assertEqual(counts["skipped:unlabelled"], 1)
        # Same ledger, read 14 days after the last review: the author left it at three heads.
        lines, _ = laya_examples.export(self.state, now=self.clock + laya_examples.SETTLED_DAYS * DAY)
        self.assertEqual([(e["label"], e["evidence"]) for e in map(json.loads, lines)], [("style", "ledger:ignored")])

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
            (OTHER, "defect", "disposition:fixed"), (CHANGE, "style", "disposition:dismissed")])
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
        self.assertNotIn("Why it matters", example["text"])
        self.assertEqual(counts["without_message"], 1)
        self.review("d", [])
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?",
                           (json.dumps(dict(json.loads(raw), message="os.Remove can fail.")), rowid))
            db.commit()
        (example,), counts = self.export()
        self.assertEqual(example["text"], "Code review finding\nFile: app.py (line 2)\nLanguage: Python\nFinding: Unchecked error\nWhy it matters: os.Remove can fail.\nCited line: suspect()")
        self.assertEqual(counts["without_message"], 0)
        (example,), _ = self.export(cited_line=False)
        self.assertNotIn("Cited line", example["text"])
        self.assertNotIn("suspect()", example["text"])

    def test_a_long_message_is_cut(self):
        self.gone("Long", CHANGE)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?",
                           (json.dumps(dict(json.loads(raw), message="x" * 100_000)), rowid))
            db.commit()
        (example,), _ = self.export()
        self.assertEqual(len(example["text"]), laya_examples.MAX_STATE_CHARS)

    def test_the_state_is_capped_at_the_message_never_the_title_or_file(self):
        self.gone("Unchecked error", CHANGE)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?",
                           (json.dumps(dict(json.loads(raw), message="word " * 2000)), rowid))
            db.commit()
        (example,), _ = self.export()
        text = example["text"]
        self.assertLessEqual(len(text), laya_examples.MAX_STATE_CHARS)
        self.assertTrue(text.startswith("Code review finding\nFile: app.py (line 2)\nLanguage: Python\nFinding: Unchecked error\n"))
        self.assertIn("Why it matters: word word", text)
        self.assertTrue(text.endswith("\nCited line: suspect()"))

    def test_a_huge_title_is_cut_too(self):
        self.gone("T" * 5000, CHANGE)
        (example,), _ = self.export()
        self.assertLessEqual(len(example["text"]), laya_examples.MAX_STATE_CHARS)
        self.assertIn("Finding: TTT", example["text"])

    def test_a_lone_surrogate_does_not_stop_the_export(self):
        self.gone("Broken \ud83d emoji", CHANGE)
        out = self.state / "examples.jsonl"
        with redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main(["--out", str(out)]), 0)
        self.assertEqual(len(out.read_text().splitlines()), 1)

    def test_the_export_keeps_the_newest_threads_up_to_the_cap(self):
        self.gone("Older", CHANGE)
        self.gone("Newer", OTHER)
        lines, counts = laya_examples.export(self.state, now=NOW, limit=1)
        (row,) = map(json.loads, lines)
        self.assertIn("Finding: Newer", row["text"])
        self.assertEqual(counts["skipped:over-limit"], 1)

    def test_a_message_crowded_out_counts_as_missing(self):
        self.gone("Unchecked error", CHANGE)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?", (json.dumps(dict(
                    json.loads(raw), summary={"trigger": "t" * 540, "consequence": "c" * 540})), rowid))
            db.commit()
        (example,), counts = self.export(cited_line=False)
        self.assertNotIn("Why it matters", example["text"])
        self.assertEqual(counts["without_message"], 1)

    def test_verification_lines_when_the_ledger_has_them(self):
        self.gone("Unchecked error", CHANGE)
        with closing(sqlite3.connect(self.state / outcomes.NAME)) as db:
            for rowid, raw in db.execute("SELECT rowid, cited FROM findings").fetchall():
                db.execute("UPDATE findings SET cited=? WHERE rowid=?", (json.dumps(dict(
                    json.loads(raw), summary={"trigger": "cleanup runs", "consequence": "a failed delete passes"})), rowid))
            db.commit()
        (example,), _ = self.export()
        self.assertIn("\nTrigger: cleanup runs\nConsequence: a failed delete passes\nCited line:", example["text"])

    def test_language_from_the_extension(self):
        for path, language in (("a/b.go", "Go"), ("x.py", "Python"), ("k.yaml", "YAML"), ("Dockerfile", "Dockerfile"),
                               ("noext", "unknown")):
            self.assertEqual(laya_examples.language(path), language, path)

    def test_laya_train_format(self):
        self.gone("Unchecked error", CHANGE)
        lines, _ = laya_examples.export(self.state, now=NOW, fmt="laya-train")
        (row,) = map(json.loads, lines)
        self.assertEqual(set(row), {"state", "questions", "expected"})
        self.assertEqual(row["expected"], {"kind": "defect"})
        (question,) = row["questions"]
        self.assertEqual(question, {"id": "kind", "type": "choice",
                                    "instructions": laya_examples.KIND_QUESTION["instructions"],
                                    "criteria": laya_examples.KIND_QUESTION["descriptions"]})
        self.assertTrue(row["state"].startswith("Code review finding\n"))
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main(["--format", "laya-train"]), 0)
        self.assertEqual(json.loads(stdout.getvalue()), row)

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
        self.assertIn("1 defect, 0 style", err.getvalue())
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(laya_examples.main([]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["label"], "defect")

    def test_the_example_question_matches_the_calibration_job(self):
        job = Path(__file__).resolve().parent.parent / "k8s" / "laya" / "calibration-job.yaml"
        config = next(d for d in yaml.safe_load_all(job.read_text())
                      if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "laya-calibrate-questions")
        repo = Path(__file__).resolve().parent.parent / "laya-service" / "cmd" / "laya-calibrate" / "questions.json"
        for questions in (json.loads(config["data"]["questions.json"]), json.loads(repo.read_text())):
            self.assertEqual(questions, [laya_examples.KIND_QUESTION])
        self.assertEqual(laya_examples.KIND_QUESTION["type"], "choice")
        self.assertEqual(laya_examples.KIND_QUESTION["options"], [laya_examples.DEFECT, laya_examples.STYLE])


LAYA_README = Path(__file__).resolve().parent.parent / "laya-service" / "README.md"


# CI runs the tests inside the reviewer image, which carries tests/ and k8s/ but not laya-service/.
@unittest.skipUnless(LAYA_README.is_file(), "laya-service/ is not next to the tests")
class ReadmeTests(unittest.TestCase):
    def run_block(self, failing, job="absent", active="", result="Complete", code=None, export='{"text": "t"}'):
        """Run the README's copy-and-fit block under sh with a stub kubectl; return its calls.

        job is an earlier laya-calibrate-now (absent, running, complete, failed), active the
        CronJob's active jobs, result the new job's final condition; code, when given, is the
        exit status the block must end with."""
        readme = LAYA_README.read_text()
        start = readme.index("```sh\n# Apply the job's manifest, put the examples on its volume")
        block = readme[start + len("```sh\n"):readme.index("```", start + 5)]
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "kubectl"
            stub.write_text(f"""#!/bin/sh
echo "$*" >> {tmp}/calls
case "$*" in *"$FAIL"*) exit 1;; esac
case "$*" in
  *"cursor-review-laya-examples"*) printf '%s' "$EXPORT"; exit 0;;
  *"get cronjob laya-calibrate"*) echo "$ACTIVE"; exit 0;;
  *"get job laya-calibrate-now --ignore-not-found -o name"*)
    [ -e created ] || [ "$JOB" != absent ] && echo job.batch/laya-calibrate-now; exit 0;;
  *"get job laya-calibrate-now"*)
    # Before this run's job exists, the earlier one's state; after, the new one's result.
    if [ -e created ]; then echo "$RESULT"; else
      case "$JOB" in running) ;; complete) echo Complete;; failed) echo Failed;; esac; fi
    exit 0;;
  *"create job"*) touch created; exit 0;;
  *"delete job"*) JOB=absent; exit 0;;
esac
exit 0
""")
            stub.chmod(0o755)
            done = subprocess.run(["sh", "-c", block], cwd=tmp, capture_output=True, timeout=30, text=True,
                                  env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FAIL": failing,
                                       "JOB": job, "ACTIVE": active, "RESULT": result, "EXPORT": export})
            if code is not None:
                self.assertEqual(done.returncode, code, done.stderr)
            return (Path(tmp) / "calls").read_text()

    def test_the_job_starts_only_after_every_copy_step_succeeded(self):
        calls = self.run_block(failing="no-such-step", code=0)
        self.assertIn("create job --from=cronjob/laya-calibrate", calls)
        self.assertNotIn("delete job", calls)  # none was there
        # A finished earlier job of the same name is gone before the copy, so its report cannot be
        # read as new; a running one is never cancelled: the block stops before touching anything.
        for state in ("complete", "failed"):
            calls = self.run_block(failing="no-such-step", job=state)
            self.assertLess(calls.index("delete job laya-calibrate-now --cascade=foreground --wait"),
                            calls.index("exec -i laya-calibration-files"), state)
            self.assertIn("create job", calls, state)
        for kwargs in ({"job": "running"}, {"active": "laya-calibrate-29012345"}):
            # A run still going, by hand or on the schedule: nothing is touched, and the block fails.
            calls = self.run_block(failing="no-such-step", code=1, **kwargs)
            self.assertNotIn("delete job", calls, kwargs)
            self.assertNotIn("cursor-review-laya-examples", calls, kwargs)
            self.assertNotIn("create job", calls, kwargs)
        # An export that succeeds with nothing in it never replaces the examples on the volume.
        calls = self.run_block(failing="no-such-step", export="", code=1)
        self.assertNotIn("run laya-calibration-files", calls)
        # The manifest is applied inside the block: a refused apply starts nothing.
        calls = self.run_block(failing="apply -n pr-agent -f k8s/laya/calibration-job.yaml", code=1)
        self.assertNotIn("cursor-review-laya-examples", calls)
        # A failed lookup is not "no earlier job": the block stops.
        calls = self.run_block(failing="get job laya-calibrate-now --ignore-not-found", code=1)
        self.assertNotIn("cursor-review-laya-examples", calls)
        calls = self.run_block(failing="no-such-step")
        # Starting the fit is the last step; only the trap's cleanup follows it.
        self.assertEqual(calls.splitlines()[-2:], ["-n pr-agent create job --from=cronjob/laya-calibrate laya-calibrate-now",
                                                   "-n pr-agent delete pod laya-calibration-files --ignore-not-found"])
        # The helper pod lets go of the volume before the job needs it (a ReadWriteOnce claim
        # cannot attach to two nodes).
        helper_gone = calls.index("delete pod laya-calibration-files", calls.index("exec -i laya-calibration-files"))
        self.assertLess(helper_gone, calls.index("create job"))
        for step in ("cursor-review-laya-examples", "wait --for=condition=Ready", "exec -i laya-calibration-files",
                     "create job"):
            calls = self.run_block(failing=step, code=1)
            self.assertIn(step, calls)  # the step was reached, and failed
            self.assertNotIn("logs -f", calls, step)
            if step != "create job":
                self.assertNotIn("create job", calls, step)
            if step in ("wait --for=condition=Ready", "exec -i laya-calibration-files"):
                self.assertIn("run laya-calibration-files", calls, step)
            self.assertNotIn("rollout restart", calls, step)
            if "run laya-calibration-files" in calls:
                # The trap removes the helper pod after the step that failed.
                self.assertIn("delete pod laya-calibration-files --ignore-not-found",
                              calls[calls.index("run laya-calibration-files"):], step)


    def run_install(self, failing, have_file=True):
        """Run the README's install block under sh with a stub kubectl; return its calls."""
        readme = LAYA_README.read_text()
        start = readme.index("```sh\n", readme.index("then install it"))
        block = readme[start + len("```sh\n"):readme.index("```", start + 5)]
        with tempfile.TemporaryDirectory() as tmp:
            if have_file:
                (Path(tmp) / "calibration.json").write_text("{}")
            stub = Path(tmp) / "kubectl"
            stub.write_text(f"""#!/bin/sh
echo "$*" >> {tmp}/calls
case "$*" in *"$FAIL"*) exit 1;; esac
exit 0
""")
            stub.chmod(0o755)
            subprocess.run(["sh", "-c", block], cwd=tmp, capture_output=True, timeout=30,
                           env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FAIL": failing})
            calls = Path(tmp) / "calls"
            return calls.read_text() if calls.exists() else ""

    def test_the_install_never_removes_the_installed_calibration_first(self):
        calls = self.run_install("no-such-step")
        self.assertNotIn("delete configmap", calls)
        self.assertTrue(calls.rstrip().endswith("rollout restart deploy/laya"), calls)
        # The first install: replace finds nothing, create makes it.
        calls = self.run_install("replace -f")
        self.assertLess(calls.index("replace -f"), calls.index("create -f"))
        self.assertIn("rollout restart", calls)
        # No file to install, or the API refusing: the service is left as it was.
        self.assertEqual(self.run_install("no-such-step", have_file=False), "")
        for step in ("--dry-run=client", "create -f"):
            calls = self.run_install(step if step != "create -f" else "-f calibration-configmap.yaml")
            self.assertNotIn("rollout restart", calls, step)

    def test_the_copy_to_the_volume_is_private_and_replaces_atomically(self):
        readme = LAYA_README.read_text()
        (line,) = [l for l in readme.splitlines() if "/data/examples.jsonl" in l and "kubectl" in l and "exec -i" in l]
        self.assertIn("umask 077", line)
        self.assertIn("examples.jsonl.tmp", line)
        self.assertIn("mv ", line)
        # A short upload must not replace a good file: the byte count is checked before the move.
        self.assertIn("wc -c", line)
        self.assertLess(line.index("wc -c"), line.index("mv "))
        # A failed or cut-off export must stop the steps after it, so it never replaces good examples.
        block = readme[readme.rindex("```sh", 0, readme.index(line)):readme.index(line)]
        self.assertIn("set -e", block)
        self.assertIn("trap 'kubectl -n pr-agent delete pod laya-calibration-files --ignore-not-found' EXIT", block)
        # A signal stops the steps; a trap that only cleaned up would let sh carry on after it.
        self.assertIn("trap 'exit 130' INT TERM", block)
        self.assertNotIn("\nset -e", block)  # in the subshell only, never the reader's own shell



if __name__ == "__main__":
    unittest.main()
