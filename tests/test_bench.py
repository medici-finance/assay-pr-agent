import argparse
import contextlib
import ast
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import attempt, bench, cli, engine, monthly_budget, scanners
from cursor_pr.source import File

ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT = ROOT / "bench" / "development"
SYNTHETIC = ["regular-off-by-one", "regular-benign-rename", "claims-tests-claimed-no-tests", "claims-tests-present",
             "security-argument-injection-flagged-by-a-scanner", "security-scanner-false-alarm-dismissed"]
CANARY = "LABEL-CANARY-7f3c"


def clean_env(**extra):
    """The test's environment without a GIT_DIR, GIT_INDEX_FILE or the like from a hook that runs the tests."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **extra}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.org",
                                    "-c", "commit.gpgsign=false", *args], text=True, env=clean_env()).strip()


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = bench.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def options(**changes):
    values = dict(mode="stub", model=None, max_input_tokens=None, history_signals=False, pre_existing_advisories=False,
                  repositories={}, cache_dir=None)
    values.update(changes)
    return argparse.Namespace(**values)


def write_suite(directory, cases, labels, stubs=(), split="development", version="1"):
    directory = Path(directory)
    for name in ("cases", "labels", "stubs"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    (directory / "suite.json").write_text(json.dumps({"schema": bench.SUITE, "split": split, "version": version}))
    for kind, rows, key in (("cases", cases, "id"), ("labels", labels, "case"), ("stubs", stubs, "case")):
        for row in rows:
            (directory / kind / f"{row[key]}.json").write_text(json.dumps(row))
    return directory


def case(ident, split="development", **changes):
    row = {"schema": bench.CASE, "id": ident, "split": split, "commands": ["regular"],
           "source": {"files": {"base": {"a.py": "x = 1\n"}, "head": {"a.py": "x = 2\n"}}}}
    row.update(changes)
    return row


def label(ident, **changes):
    return {"schema": bench.LABEL, "case": ident, "defects": [], **changes}


class SuiteTests(unittest.TestCase):
    def test_the_development_suite_is_valid_and_wholly_development(self):
        suite = bench.load_suite(DEVELOPMENT)
        self.assertEqual(suite.split, "development")
        self.assertTrue({"security-argument-injection-flagged-by-a-scanner", "regular-off-by-one",
                         "pr-117-follow-up", "pre-existing-and-regression"} <= suite.cases.keys())
        for ident, row in suite.cases.items():
            with self.subTest(case=ident):
                self.assertEqual(row["split"], "development")
                self.assertIn(ident, suite.labels)
                # What only the scorer may read never sits in a case.
                self.assertFalse({"defects", "expected", "labels", "later_fix", "stub_answer", "answers"} & row.keys())
        self.assertEqual(suite.roster(), bench.load_suite(DEVELOPMENT).roster())

    def test_the_schema_files_carry_the_versions_the_loader_checks(self):
        for kind, name in (("case", bench.CASE), ("label", bench.LABEL), ("stub", bench.STUB), ("suite", bench.SUITE)):
            self.assertEqual(bench.schema(kind)["$id"], name)

    def test_a_case_with_a_label_field_or_an_unsafe_path_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(tmp, [case("a", defects=[])], [label("a")])
            with self.assertRaisesRegex(bench.BenchError, "Additional properties"):
                bench.load_suite(tmp)
        for path in ("../escape.py", ".git/config", ".GIT/config", "sub/.Git/HEAD", "/abs.py", "a/../b.py"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                write_suite(tmp, [case("a", source={"files": {"base": {}, "head": {path: "x"}}})], [label("a")])
                with self.assertRaises(bench.BenchError):
                    bench.load_suite(tmp)

    def test_splits_labels_and_stubs_must_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(tmp, [case("a", split="holdout")], [label("a")])
            with self.assertRaisesRegex(bench.BenchError, "marked holdout in a development suite"):
                bench.load_suite(tmp)
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(tmp, [case("a")], [])
            with self.assertRaisesRegex(bench.BenchError, "has no label"):
                bench.load_suite(tmp)
        with tempfile.TemporaryDirectory() as tmp:
            stub = {"schema": bench.STUB, "case": "a", "answers": {"regular": ["x"]}}
            write_suite(tmp, [case("a", split="holdout")], [label("a")], [stub], split="holdout")
            with self.assertRaisesRegex(bench.BenchError, "holdout suite holds no stub"):
                bench.load_suite(tmp)

    def test_a_holdout_is_never_replayed_with_stubs_and_real_mode_needs_a_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(tmp, [case("a", split="holdout")], [label("a")], split="holdout")
            code, _, err = run("run", "--suite", tmp)
            self.assertEqual(code, 2)
            self.assertIn("holdout suite is scored only with --real", err)
            code, _, err = run("run", "--suite", tmp, "--real")
            self.assertEqual(code, 2)
            self.assertIn("--real requires --token-cap", err)


    def test_a_malformed_security_fixture_row_is_a_suite_error(self):
        for row in ({"name": "x", "base": {}, "head": {}, "expected": {"findings": [], "policy": "absent"}},
                    {"name": "x"}, ["not", "a", "row"],
                    {"name": "x", "base": {}, "head": {}, "expected": {"findings": [], "policy": "absent"}, "stub_answer": 5}):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "fixtures.json").write_text(json.dumps([row]))
                (Path(tmp) / "suite.json").write_text(json.dumps({"schema": bench.SUITE, "split": "development", "version": "1",
                    "imports": [{"path": "fixtures.json", "format": "security-fixture/v0"}]}))
                with self.assertRaises(bench.BenchError):
                    bench.load_suite(tmp)


class StubRunTests(unittest.TestCase):
    def test_the_seeded_cases_score_as_their_stubs_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["run", "--suite", str(DEVELOPMENT), "--stub", "--out", tmp]
            for name in SYNTHETIC:
                argv += ["--case", name]
            code, out, _ = run(*argv)
            self.assertEqual(code, 0, out)
            results = json.loads((Path(tmp) / "results.json").read_text())
            self.assertEqual((Path(tmp) / "scorecard.md").read_text(), out)
        card = results["scorecard"]
        self.assertEqual(results["mode"], "stub")
        self.assertEqual((card["regular"]["tp"], card["regular"]["fp"], card["regular"]["fn"]), (1, 0, 0))
        self.assertEqual((card["regular"]["benign_runs"], card["regular"]["benign_runs_with_findings"]), (3, 0))
        self.assertEqual((card["mid"]["tp"], card["max"]["tp"]), (1, 1))
        self.assertEqual((card["security"]["tp"], card["security"]["fp"]), (1, 0))
        self.assertEqual(card["security"]["security_candidates"], {"agreed": 2, "labelled": 2})
        self.assertEqual(card["visual"]["assertions"], {"passed": 4, "failed": 0})
        self.assertEqual({k: card["advisory:claim-checks"][k] for k in ("tp", "fp", "fn", "benign_controls_flagged")},
                         {"tp": 1, "fp": 0, "fn": 0, "benign_controls_flagged": 0})
        for row in results["runs"]:
            with self.subTest(case=row["case"], command=row["command"]):
                self.assertEqual(row["outcome"], "reviewed")
                self.assertEqual(row["cache"], "fresh")
                self.assertEqual(row["scanners"], "frozen")
                self.assertEqual(len(row["calls"]), row["model_invocations"])
                self.assertTrue(row["reported_usage"]["input"] > 0)
        self.assertEqual(card["regular"]["unmetered"], 0)

    def test_the_placeholder_and_scope_cases_score_as_labelled(self):
        # Two advisories expected, each on a change written to raise it, and three benign controls: real
        # functions with a plain TODO note, a TODO note that is text inside a long string, and two areas the
        # description names. The string case is placed by the file at the head: its hunk shows no quote.
        argv = ["run", "--suite", str(DEVELOPMENT), "--stub", "--command", "regular"]
        for name in ("claims-stub-pass-body", "claims-stub-benign", "claims-stub-in-string",
                     "claims-scope-unrelated-area", "claims-scope-benign"):
            argv += ["--case", name]
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run(*argv, "--out", tmp)
            self.assertEqual(code, 0, out)
            results = json.loads((Path(tmp) / "results.json").read_text())
        row = results["scorecard"]["advisory:claim-checks"]
        self.assertEqual((row["expected"], row["tp"], row["fp"], row["fn"]), (2, 2, 0, 0))
        self.assertEqual((row["benign_controls"], row["benign_controls_flagged"]), (3, 0))

    def test_advisories_off_by_default_are_shown_as_not_run_and_scored_when_asked(self):
        argv = ["run", "--suite", str(DEVELOPMENT), "--case", "history-revert-hotspot", "--case",
                "pre-existing-and-regression", "--command", "regular"]
        with tempfile.TemporaryDirectory() as tmp:
            run(*argv, "--out", tmp)
            off = json.loads((Path(tmp) / "results.json").read_text())["scorecard"]
        with tempfile.TemporaryDirectory() as tmp:
            run(*argv, "--history-signals", "--pre-existing-advisories", "--out", tmp)
            on = json.loads((Path(tmp) / "results.json").read_text())["scorecard"]
        for kind in ("advisory:history-signals", "advisory:pre-existing-model"):
            with self.subTest(kind=kind):
                self.assertNotIn(kind, off)  # Not asked for, so not scored as missed.
                self.assertEqual((on[kind]["ran"], on[kind]["tp"], on[kind]["fn"]), (1, 1, 0))
        # The regression beside the pre-existing defect is still the review's finding.
        self.assertEqual((on["regular"]["tp"], on["regular"]["fp"]), (1, 0))

    def test_skipped_and_failed_runs_stay_in_the_denominators(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = case("unmapped", source={"git": {"repository": "elsewhere", "base": "a" * 40, "head": "b" * 40}})
            write_suite(tmp, [missing, case("fine")],
                        [label("unmapped", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1]}]),
                         label("fine", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1]}])])
            code, _, _ = run("run", "--suite", tmp, "--out", str(Path(tmp) / "out"))
            results = json.loads((Path(tmp) / "out" / "results.json").read_text())
        self.assertEqual(code, 0)
        row = results["scorecard"]["regular"]
        self.assertEqual(row["runs"], 2)
        self.assertEqual(row["outcomes"], {"reviewed": 1, "skipped": 1})
        self.assertEqual(row["completed"], 1)
        self.assertEqual((row["defects"], row["tp"], row["fn"], row["recall"]), (2, 0, 2, 0.0))
        skipped = next(r for r in results["runs"] if r["case"] == "unmapped")
        self.assertIn("--repository NAME=PATH", skipped["reason"])

    def test_calls_made_before_a_missing_report_still_count(self):
        suite = bench.load_suite(DEVELOPMENT)
        # The review calls its provider, then its report never reaches standard output.
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "print", create=True, side_effect=lambda *a, **k: None):
            record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"],
                                    suite.stubs["regular-off-by-one"], "regular", options(), tmp, bench.Allowance(None))
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["model_invocations"], 1)
        self.assertEqual(bench.scorecard([record])["regular"]["model_calls"], 1)

    def test_calls_left_out_of_a_report_still_count(self):
        suite = bench.load_suite(DEVELOPMENT)
        real_observed = bench.observed
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                bench, "observed", side_effect=lambda report: dict(real_observed(report), model_invocations=0,
                                                                   estimated_input_tokens=None)):
            record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"],
                                    suite.stubs["regular-off-by-one"], "regular", options(), tmp, bench.Allowance(None))
        self.assertEqual(record["model_invocations"], 1)
        self.assertGreater(record["estimated_input_tokens"], 0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                bench, "observed", side_effect=lambda report: dict(real_observed(report), estimated_input_tokens=None)):
            record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"],
                                    suite.stubs["regular-off-by-one"], "regular", options(), tmp, bench.Allowance(None))
        self.assertGreater(record["estimated_input_tokens"], 0)

    def test_the_token_cap_skips_calls_and_says_so(self):
        suite = bench.load_suite(DEVELOPMENT)
        allowance = bench.Allowance(10)
        with tempfile.TemporaryDirectory() as tmp:
            record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"],
                                    suite.stubs["regular-off-by-one"], "regular", options(), tmp, allowance)
        self.assertEqual(record["outcome"], "model-unavailable")
        self.assertEqual(record["calls"], [])
        self.assertEqual(record["passes"], [{"name": "review", "state": "monthly-budget-skipped"}])
        self.assertEqual((record["score"]["tp"], record["score"]["fn"]), (0, 1))
        self.assertEqual(allowance.spent, 0)


    def test_a_case_that_cannot_be_written_fails_alone(self):
        rows = [case("clash", source={"files": {"base": {"a": "x"}, "head": {"unwritable": "y"}}}), case("fine")]
        real = bench.write_files

        def write_files(repo, files, removed=()):
            if "unwritable" in files:
                raise PermissionError("cannot write")
            return real(repo, files, removed)

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "write_files", side_effect=write_files):
            write_suite(tmp, rows, [label("clash"), label("fine")])
            code, _, _ = run("run", "--suite", tmp, "--out", str(Path(tmp) / "out"))
            results = json.loads((Path(tmp) / "out" / "results.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual(results["scorecard"]["regular"]["outcomes"], {"failed": 1, "reviewed": 1})
        failed = next(r for r in results["runs"] if r["case"] == "clash")
        self.assertIn("could not build the case", failed["reason"])

    def test_paths_that_differ_only_in_case_are_a_suite_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(tmp, [case("a", source={"files": {"base": {"Foo.py": "x"}, "head": {"foo.py": "y"}}})], [label("a")])
            with self.assertRaisesRegex(bench.BenchError, "only in case"):
                bench.load_suite(tmp)

    def test_an_impossible_history_date_is_a_suite_error(self):
        for date in ("2026-02-30T00:00:00Z", "yesterday", "", "1900-01-01T00:00:00", "0001-01-01T00:00:00+01:00",
                     "2100-01-01T01:00:00+05:00", "1969-12-31T22:00:00-05:00",
                     "2020-01-01T00:00:00+05:30:15", "2020-01-01T00:00:00.5Z", "2100-01-01T00:30:00+01:00",
                     "2099-12-31T23:30:00-01:00"):
            files = {"history": [{"message": "m", "files": {"a.py": "x"}, "date": date}], "base": {}, "head": {"b.py": "y"}}
            with self.subTest(date=date), tempfile.TemporaryDirectory() as tmp:
                write_suite(tmp, [case("a", source={"files": files})], [label("a")])
                with self.assertRaisesRegex(bench.BenchError, "date") as raised:
                    bench.load_suite(tmp)
                if date.startswith(("19", "21", "00")):
                    self.assertIn("1970 to 2099", str(raised.exception))

    def test_a_history_date_the_bench_accepts_is_one_git_records(self):
        # Git bounds the year both as written and in UTC: 2099-12-31T23:30-01:00 is 2100 in UTC and Git 2.56 refuses
        # it. Whatever the Git, a date the suite check accepts must be one replay can commit.
        dates = ("2099-12-31T23:30:00-01:00", "2099-12-31T22:30:00-01:00", "2100-01-01T00:30:00+01:00",
                 "1970-01-01T00:30:00+01:00", "1970-01-01T01:30:00+01:00", "2020-06-01T12:00:00-01:00")
        with tempfile.TemporaryDirectory() as tmp:
            # Committed through the bench's own path, as replay commits it: its isolated configuration, no hooks,
            # no signing, and its own way of handing Git the date.
            bench.git(Path(tmp), "init", "-q", "-b", "main")
            for date in dates:
                with self.subTest(date=date):
                    try:
                        when = bench.history_date(date)
                    except ValueError:
                        when = None
                    if when is not None:
                        bench.commit(Path(tmp), "x", when)  # Raises if Git refuses the date.
                        self.assertEqual(int(bench.git(Path(tmp), "log", "-1", "--format=%ct")), int(when.timestamp()))
                    if date in ("2099-12-31T22:30:00-01:00", "1970-01-01T01:30:00+01:00", "2020-06-01T12:00:00-01:00"):
                        self.assertIsNotNone(when)

    def test_the_claim_controls_change_no_behaviour_beyond_the_retry(self):
        # A benign control must be benign: the head retries a fixed number of times and has no new parameter
        # through which a caller could make it return None.
        # The fixture text is data: it is parsed, never run.
        suite = bench.load_suite(DEVELOPMENT)
        for ident in ("claims-tests-claimed-no-tests", "claims-tests-present"):
            with self.subTest(case=ident):
                # The whole module, compared as a syntax tree: no extra handler, finally, default or parameter.
                expected = ("ATTEMPTS = 3\n\n\ndef fetch(client, url):\n    for attempt in range(ATTEMPTS):\n"
                            "        try:\n            return client.get(url)\n        except TimeoutError:\n"
                            "            if attempt == ATTEMPTS - 1:\n                raise\n")
                self.assertEqual(ast.dump(ast.parse(suite.cases[ident]["source"]["files"]["head"]["fetch.py"])),
                                 ast.dump(ast.parse(expected)))

    def test_a_path_that_is_a_file_and_a_directory_is_a_suite_error(self):
        for files in ({"history": [{"message": "m", "files": {"a": "x"}}], "base": {"a/b.py": "y"}, "head": {}},
                      {"base": {"a/x.py": "x"}, "head": {"a": "y"}}):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as tmp:
                write_suite(tmp, [case("a", source={"files": files})], [label("a")])
                with self.assertRaisesRegex(bench.BenchError, "a file and a directory"):
                    bench.load_suite(tmp)

    def test_a_removed_file_that_is_not_there_is_a_suite_error(self):
        for files in ({"base": {"a.py": "x"}, "head": {}, "removed": ["b.py"]},
                      {"base": {"a.py": "x"}, "head": {"a.py": "y"}, "removed": ["a.py"]},
                      {"history": [{"message": "m", "files": {}, "removed": ["a.py"]}], "base": {}, "head": {}}):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as tmp:
                write_suite(tmp, [case("a", source={"files": files})], [label("a")])
                with self.assertRaisesRegex(bench.BenchError, "not there to remove"):
                    bench.load_suite(tmp)

    def test_a_stub_run_works_from_an_interpreter_path_with_a_space(self):
        suite = bench.load_suite(DEVELOPMENT)
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "a python" / "python3"
            link.parent.mkdir()
            link.symlink_to(os.path.realpath(__import__("sys").executable))
            with patch("sys.executable", str(link)):
                record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"],
                                        suite.stubs["regular-off-by-one"], "regular", options(), tmp, bench.Allowance(None))
        self.assertEqual((record["outcome"], record["score"]["tp"]), ("reviewed", 1))

    def test_advisories_are_scored_only_on_defect_reviews(self):
        expected = label("a", advisories={"claim-checks": [{"check": "tests-claimed"}], "history-signals": []})
        for command in ("security", "visual"):
            self.assertNotIn("advisories", bench.score({"command": command}, {"findings": []}, expected))
        lane = {"pre_existing_model_advisories": {"state": "planned", "items": []}}
        self.assertIsNone(bench.advisory_rows(lane, "pre-existing-model"))
        self.assertEqual(bench.advisory_rows({"pre_existing_advisories": {"items": [1]}}, "pre-existing-scanner"), [1])

    def test_removing_a_file_with_glob_characters_removes_only_that_file(self):
        row = case("literal", source={"files": {"base": {"data[1].py": "a\n", "data1.py": "b\n"}, "head": {},
                                                "removed": ["data[1].py"]}})
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, head = bench.materialize(row, tmp, {})
            self.assertEqual(git(repo, "ls-tree", "--name-only", head), "data1.py")

    def test_a_case_ignoring_its_own_file_still_commits_it(self):
        row = case("ignored", source={"files": {"base": {".gitignore": ".env\n"}, "head": {".env": "TOKEN=x\n"}}})
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, head = bench.materialize(row, tmp, {})
            self.assertEqual(git(repo, "ls-tree", "--name-only", head), ".env\n.gitignore")

    def test_a_file_can_become_a_directory(self):
        row = case("nested", source={"files": {"base": {"a": "x\n"}, "head": {"a/b.py": "y\n"}, "removed": ["a"]}})
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, head = bench.materialize(row, tmp, {})
            self.assertEqual(git(repo, "ls-tree", "-r", "--name-only", head), "a/b.py")

    def test_a_dateless_history_and_a_naive_date_give_the_same_commits_everywhere(self):
        row = case("dated", source={"files": {"history": [{"message": "old", "files": {"a.py": "x = 0\n"},
                                                            "date": "2025-12-01T00:00:00"}],
                                              "base": {"a.py": "x = 1\n"}, "head": {"a.py": "x = 2\n"}}})
        heads = []
        for zone in ("UTC", "Pacific/Auckland"):
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TZ": zone}):
                repo, _, head = bench.materialize(row, tmp, {})
                heads.append(head)
                self.assertEqual(git(repo, "log", "-1", "--format=%cI", "HEAD~2"), "2025-12-01T00:00:00Z")
        self.assertEqual(heads[0], heads[1])


class IsolationTests(unittest.TestCase):
    def source_repository(self, tmp):
        source = Path(tmp) / "source"
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        (source / "a.py").write_text("def f(x):\n    return x\n")
        git(source, "add", ".")
        git(source, "commit", "-qm", "base")
        base = git(source, "rev-parse", "HEAD")
        (source / "a.py").write_text("def f(x):\n    return x + 1\n")
        git(source, "commit", "-qam", "change")
        head = git(source, "rev-parse", "HEAD")
        # The later fix, and what was learnt after the review, must stay out of the replay.
        (source / "a.py").write_text(f"def f(x):\n    return x  # {CANARY}\n")
        git(source, "commit", "-qam", f"Fix it {CANARY}")
        git(source, "tag", "later-fix")
        return source, base, head, git(source, "rev-parse", "HEAD")

    def test_the_reviewer_sees_neither_labels_nor_anything_after_the_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, base, head, fix = self.source_repository(tmp)
            row = case("replay", source={"git": {"repository": "origin", "base": base, "head": head}},
                       context={"target_is_default_branch": True}, commands=["regular", "max", "security", "visual"])
            repo, got_base, got_head = bench.materialize(row, Path(tmp) / "replay", {"origin": source})
            self.assertEqual((got_base, got_head), (base, head))
            self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "cat-file", "-e", fix], capture_output=True).returncode, 0)
            self.assertEqual(git(repo, "for-each-ref", "--format=%(refname)"),
                             "refs/remotes/origin/HEAD\nrefs/remotes/origin/main")
            self.assertNotIn(CANARY, git(repo, "log", "--all", "--format=%B"))

            suite = write_suite(Path(tmp) / "suite", [row], [label("replay", defects=[
                {"id": "D1", "path": "a.py", "lines": [2, 2], "note": CANARY}], later_fix={"commit": fix, "why": CANARY})])
            prompts = []
            review = cli.review

            def spy(prompt, *args, **kwargs):
                prompts.append(prompt)
                return review(prompt, *args, **kwargs)

            with patch.object(attempt, "review", side_effect=spy):
                code, _, _ = run("run", "--suite", str(suite), "--repository", f"origin={source}",
                                 "--command", "regular", "--command", "max", "--command", "security",
                                 "--command", "visual")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(prompts), 4)
        for prompt in prompts:
            self.assertNotIn(CANARY, prompt)
            self.assertIn("return x + 1", prompt)

    def test_a_head_that_holds_the_suite_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, base, head, _ = self.source_repository(tmp)
            row = case("late", source={"git": {"repository": "self", "base": base, "head": head}})
            suite = write_suite(source / "bench" / "dev", [row], [label("late", note=CANARY)])
            git(source, "add", "bench")
            git(source, "commit", "-qm", "Add the suite")
            row["source"]["git"]["head"] = git(source, "rev-parse", "HEAD")
            (suite / "cases" / "late.json").write_text(json.dumps(row))
            row["source"]["git"]["repository"] = "mine"
            (suite / "cases" / "late.json").write_text(json.dumps(row))
            outcomes = []
            for n, mapping in enumerate(([], ["--repository", f"mine={source}"])):
                if not mapping:
                    row["source"]["git"]["repository"] = "self"
                    (suite / "cases" / "late.json").write_text(json.dumps(row))
                with patch.dict(os.environ, {"GIT_DIR": str(Path(tmp) / "elsewhere")}):
                    code, _, _ = run("run", "--suite", str(suite), "--out", str(Path(tmp) / f"out{n}"), *mapping)
                self.assertEqual(code, 0)
                outcomes.append(json.loads((Path(tmp) / f"out{n}" / "results.json").read_text())["runs"][0])
                row["source"]["git"]["repository"] = "mine"
                (suite / "cases" / "late.json").write_text(json.dumps(row))
        # Found by itself as self, or mapped explicitly under any name: the head that holds the suite is skipped.
        for result in outcomes:
            self.assertEqual(result["outcome"], "skipped")
            self.assertIn("holds the suite's own directory 'bench/dev/labels'", result["reason"])

    def test_a_case_whose_base_or_history_holds_the_suite_is_not_replayed(self):
        # The change deletes the suite: its head is clean, but its base, and so the diff, hold the labels.
        with tempfile.TemporaryDirectory() as tmp:
            source, _, _, _ = self.source_repository(tmp)
            (source / "bench" / "dev" / "labels").mkdir(parents=True)
            (source / "bench" / "dev" / "labels" / "x.json").write_text(CANARY)
            git(source, "add", "bench")
            git(source, "commit", "-qm", "Add answers")
            base = git(source, "rev-parse", "HEAD")
            git(source, "rm", "-rq", "bench")
            git(source, "commit", "-qm", "Delete answers")
            head = git(source, "rev-parse", "HEAD")
            row = case("deleting", source={"git": {"repository": "mine", "base": base, "head": head}})
            with self.assertRaisesRegex(bench.Unavailable, "holds the suite's own directory"):
                bench.materialize(row, Path(tmp) / "r", {"mine": source}, {"mine": ["bench/dev"]})
            # A side branch that added and dropped the answers before its merge is in the fetched history too.
            git(source, "checkout", "-qb", "side", base + "~1")
            (source / "bench" / "dev" / "labels").mkdir(parents=True)
            (source / "bench" / "dev" / "labels" / "y.json").write_text(CANARY)
            git(source, "add", "bench")
            git(source, "commit", "-qm", "Answers on a side branch")
            git(source, "rm", "-rq", "bench")
            git(source, "commit", "-qm", "Drop them")
            git(source, "checkout", "-q", "main")
            git(source, "reset", "-q", "--hard", base + "~1")
            git(source, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
            (source / "a.py").write_text("changed\n")
            git(source, "commit", "-qam", "change")
            merged = git(source, "rev-parse", "HEAD")
            row = case("merged", source={"git": {"repository": "mine", "base": git(source, "rev-parse", "HEAD~1"),
                                                 "head": merged}})
            with self.assertRaisesRegex(bench.Unavailable, "holds the suite's own directory"):
                bench.materialize(row, Path(tmp) / "m", {"mine": source}, {"mine": ["bench/dev"]})

    def test_a_label_file_anywhere_in_the_history_is_refused_wherever_the_suite_lives(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, base, head, _ = self.source_repository(tmp)
            # A suite outside any repository, whose label was once committed to the source under another name.
            suite = write_suite(Path(tmp) / "loose", [case("x", source={"git": {"repository": "src", "base": base,
                                                                                  "head": head}})],
                                [label("x", note=CANARY)])
            git(source, "checkout", "-q", base)
            (source / "notes.json").write_bytes((suite / "labels" / "x.json").read_bytes())
            git(source, "add", "notes.json")
            git(source, "commit", "-qm", "Keep a copy")
            leaked = git(source, "rev-parse", "HEAD")
            git(source, "checkout", "-q", "main")
            row = case("x", source={"git": {"repository": "src", "base": base, "head": leaked}})
            (suite / "cases" / "x.json").write_text(json.dumps(row))
            code, _, _ = run("run", "--suite", str(suite), "--repository", f"src={source}", "--out", str(Path(tmp) / "o"))
            result = json.loads((Path(tmp) / "o" / "results.json").read_text())["runs"][0]
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "skipped")
        self.assertIn("labels or stubs", result["reason"])

    def test_a_stub_run_takes_no_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run("run", "--suite", str(DEVELOPMENT), "--cache-dir", tmp)
        self.assertEqual(code, 2)
        self.assertIn("--cache-dir is for --real runs", err)

    def test_a_sibling_suites_answers_are_hidden_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q")
            suite = write_suite(root / "bench" / "development", [case("a")], [label("a")])
            write_suite(root / "bench" / "holdout", [case("b", split="holdout")], [label("b")], split="holdout")
            seen = []
            with patch.object(bench, "run_case", side_effect=lambda *a: seen.append(a[4].hidden) or
                              {"case": "a", "command": "regular", "outcome": "reviewed"}):
                run("run", "--suite", str(suite))
        self.assertEqual(seen[0]["self"], ["bench/development/labels", "bench/development/stubs",
                                           "bench/holdout/labels", "bench/holdout/stubs"])

    def test_a_cache_with_unmarked_answers_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "abc.json").write_text("{}")
            code, _, err = run("run", "--suite", str(DEVELOPMENT), "--real", "--token-cap", "10", "--cache-dir", tmp)
        self.assertEqual(code, 2)
        self.assertIn("no bench run marked", err)

    def test_a_reused_cache_serves_only_the_mode_that_filled_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "review-bench-mode").write_text("stub:cursor\n")
            with patch.dict(os.environ, {"REVIEW_PROVIDER": "cursor"}):
                code, _, err = run("run", "--suite", str(DEVELOPMENT), "--real", "--token-cap", "10", "--cache-dir", tmp)
        self.assertEqual(code, 2)
        self.assertIn("holds answers of a stub:cursor run", err)

    def test_labels_are_also_recognised_as_their_repository_stores_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q")
            (root / ".gitattributes").write_text("*.json text eol=crlf\n")
            suite = write_suite(root / "s", [case("a")], [label("a")])
            raw = (suite / "labels" / "a.json").read_bytes()
            (suite / "labels" / "a.json").write_bytes(raw.replace(b"\n", b"\r\n") + b"\r\n")
            stored = git(root, "hash-object", "--", "s/labels/a.json")
            self.assertIn(stored, bench.secret_blobs(bench.load_suite(suite)))

    def test_the_suite_is_hidden_in_every_mapped_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, base, head, _ = self.source_repository(tmp)
            suite = write_suite(source / "bench" / "dev", [case("a")], [label("a")])
            seen = []
            with patch.object(bench, "run_case", side_effect=lambda *a: seen.append(a[4].hidden) or
                              {"case": "a", "command": "regular", "outcome": "reviewed"}):
                run("run", "--suite", str(suite), "--repository", f"clone={Path(tmp) / 'elsewhere'}")
        answers = ["bench/dev/labels", "bench/dev/stubs"]
        self.assertEqual(seen, [{"self": answers, "clone": answers}])

    def test_a_suite_at_the_root_of_its_repository_hides_only_its_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            suite = write_suite(Path(tmp) / "holdout", [case("a")], [label("a")])
            git(suite, "init", "-q")
            seen = []
            with patch.object(bench, "run_case", side_effect=lambda *a: seen.append(a[4].hidden) or
                              {"case": "a", "command": "regular", "outcome": "reviewed"}):
                run("run", "--suite", str(suite))
        self.assertEqual(seen, [{"self": ["labels", "stubs"]}])

    def test_a_replay_without_a_directory_still_counts_for_the_lanes_it_asked_for(self):
        real = tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            if "dir" in kwargs:  # Only the per-run directory inside the run's workdir.
                raise OSError("full")
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench.tempfile, "mkdtemp", side_effect=mkdtemp):
            code, _, _ = run("run", "--suite", str(DEVELOPMENT), "--case", "history-revert-hotspot", "--history-signals",
                             "--out", str(Path(tmp) / "o"))
            results = json.loads((Path(tmp) / "o" / "results.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual(results["runs"][0]["requested"]["history_signals"], True)
        self.assertEqual(results["scorecard"]["advisory:history-signals"]["fn"], 1)

    def test_a_replay_that_cannot_get_a_directory_fails_alone(self):
        calls = []

        def replay(case, *args):
            calls.append(case["id"])
            if len(calls) == 1:
                raise OSError("no space")
            return {"case": case["id"], "command": args[2], "outcome": "reviewed"}

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "run_case", side_effect=replay):
            code, _, _ = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one", "--out", tmp)
            results = json.loads((Path(tmp) / "results.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual([r["outcome"] for r in results["runs"]], ["failed", "reviewed", "reviewed"])

    def test_a_git_case_names_its_commits_by_full_id(self):
        row = case("x", source={"git": {"repository": "src", "base": "--upload-pack=touch /tmp/x", "head": "a" * 40}})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(bench.Unavailable, "full commit ID"):
            bench.materialize(row, tmp, {"src": Path(tmp)})

    def test_a_hook_environment_cannot_point_the_build_at_another_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, base, head, _ = self.source_repository(tmp)
            before = git(source, "for-each-ref")
            index = (source / ".git" / "index").read_bytes()
            row = case("replay", source={"git": {"repository": "origin", "base": base, "head": head}},
                       context={"target_is_default_branch": True})
            with patch.dict(os.environ, {"GIT_DIR": str(source / ".git"), "GIT_INDEX_FILE": str(source / ".git" / "index"),
                                         "GIT_WORK_TREE": str(source)}):
                repo, _, _ = bench.materialize(row, Path(tmp) / "replay", {"origin": source})
                files = bench.materialize(case("files"), Path(tmp) / "files", {})[0]
            self.assertEqual(git(source, "for-each-ref"), before)
            self.assertEqual((source / ".git" / "index").read_bytes(), index)
            # A Git case is checked out at its head, as a file case is.
            self.assertEqual((repo / "a.py").read_text(), "def f(x):\n    return x + 1\n")
            self.assertEqual((files / "a.py").read_text(), "x = 2\n")

    def test_no_forge_credential_or_setting_reaches_a_review(self):
        operator = {"PATH": "/usr/bin", "HOME": "/home/x", "GITHUB_TOKEN": "t", "GH_TOKEN": "t", "GITLAB_TOKEN": "t",
                    "REVIEW_PROJECTS": "[]", "REVIEW_FORGE_PROJECT": "{}", "REVIEW_GITLAB_TOKEN": "t",
                    "REVIEW_GITHUB_PRIVATE_KEY": "k", "CURSOR_REVIEW_POLLER_CHILD": "1", "REVIEW_INLINE_COMMENTS": "1",
                    "REVIEW_HISTORY_SIGNALS": "1", "CURSOR_API_KEY": "c", "ANTHROPIC_API_KEY_FILE": "/k",
                    "REVIEW_PROVIDER": "claude", "REVIEW_MODEL": "m", "REVIEW_STATE_DIR": "/s"}
        stub = bench.review_env("stub", operator, Path("/tmp/state"), Path("/tmp/shim"))
        quiet = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.assertEqual(stub, {"PATH": "/tmp/shim" + os.pathsep + "/usr/bin", "HOME": "/home/x",
                                "REVIEW_PROVIDER": "cursor", "REVIEW_STATE_DIR": "/tmp/state", **quiet})
        real = bench.review_env("real", operator, Path("/tmp/state"), Path("/tmp/shim"))
        # The review's state is the run's fresh one even in real mode; only the login is the operator's.
        self.assertEqual(real, {"PATH": "/usr/bin", "HOME": "/home/x", "CURSOR_API_KEY": "c", "ANTHROPIC_API_KEY_FILE": "/k",
                                "REVIEW_PROVIDER": "claude", "REVIEW_MODEL": "m", "REVIEW_STATE_DIR": "/tmp/state",
                                "REVIEW_LOGIN_DIR": "/s/provider-login", **quiet})
        del operator["REVIEW_STATE_DIR"]
        self.assertEqual(bench.review_env("real", operator, Path("/tmp/state"), Path("/tmp/shim"))["REVIEW_LOGIN_DIR"],
                         "/home/x/.local/state/cursor-review/provider-login")

    def test_a_forge_read_or_write_fails_the_run_instead_of_reaching_a_forge(self):
        suite = bench.load_suite(DEVELOPMENT)

        def execute(args):
            cli.publish("org/repo#1", "a" * 40, {})

        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "execute", side_effect=execute):
            record = bench.run_case(suite.cases["regular-off-by-one"], suite.labels["regular-off-by-one"], None,
                                    "regular", options(), tmp, bench.Allowance(None))
        self.assertEqual(record["outcome"], "failed")
        self.assertIn("never reads from or writes to a forge", record["reason"])


# A stand-in Hadolint: DL3007 on every `FROM ubuntu:latest` line, and a failed run on a file marked BROKEN.
HADOLINT = """import json, sys
path = sys.argv[-1]
text = open(path).read()
if "BROKEN" in text:
    sys.exit(3)
print(json.dumps([dict(file=path, code="DL3007", message="Using latest is prone to errors", line=n)
                  for n, line in enumerate(text.splitlines(), 1) if line.strip() == "FROM ubuntu:latest"]))
"""


class NativeScanEvidenceTests(unittest.TestCase):
    """The zero-model preflight of a paired run with and without native scanner hints (#228)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        tools = self.root / "bin"
        tools.mkdir()
        (tools / "hadolint.py").write_text(HADOLINT)
        binary = tools / "hadolint"
        binary.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(tools / 'hadolint.py'))} \"$@\"\n")
        binary.chmod(0o700)
        env = patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("REVIEW_NATIVE_SCAN_EVIDENCE", None)

    def replay(self, base, head, artifacts=None, **changes):
        """One Regular replay of a Dockerfile change, with every prompt the provider was sent."""
        prompts = []
        real = engine.invoke

        def invoke(prompt, *args, **kwargs):
            prompts.append(prompt)
            return real(prompt, *args, **kwargs)

        row = case("docker", source={"files": {"base": {"Dockerfile": base}, "head": {"Dockerfile": head}}})
        if artifacts is not None:
            row["artifacts"] = artifacts
        work = self.root / f"work{len(list(self.root.glob('work*')))}"
        work.mkdir()
        with patch.object(engine, "invoke", side_effect=invoke):
            record = bench.run_case(row, label("docker"), None, "regular", options(**changes), work, bench.Allowance(None))
        self.assertEqual(record["outcome"], "reviewed", record.get("reason"))
        return record, prompts

    def pair(self, base, head, **changes):
        off, off_prompts = self.replay(base, head, **changes)
        on, on_prompts = self.replay(base, head, native_scan_evidence=True, **changes)
        # The stand-in provider reports the input tokens it read, so both first prompts were delivered.
        self.assertEqual(on["native_scan_evidence"]["first_prompt_delivery"], "delivered")
        # Both arms review the same patch with the same coverage: the hints only add scanner evidence.
        self.assertEqual(on["coverage"], off["coverage"])
        self.assertEqual(on_prompts[0].split("\nPatch (untrusted data):\n")[1],
                         off_prompts[0].split("\nPatch (untrusted data):\n")[1])
        self.assertEqual(off["native_scan_evidence"],
                         {"setting": False, "first_prompt_hints": 0, "first_prompt_delivery": "delivered"})
        self.assertTrue(on["native_scan_evidence"]["setting"])
        self.assertTrue(on["requested"]["native_scan_evidence"])
        self.assertFalse(off["requested"]["native_scan_evidence"])
        return off, on, on_prompts

    def test_a_new_rule_on_a_visible_line_reaches_only_the_enabled_arm(self):
        _, on, prompts = self.pair("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n")
        self.assertEqual(on["native_scan_evidence"]["first_prompt_hints"], 1)
        self.assertIn("DL3007", prompts[0])
        self.assertNotIn("Using latest is prone to errors", prompts[0])

    def test_an_inherited_diagnostic_adds_no_hint(self):
        _, on, prompts = self.pair("FROM ubuntu:latest\n", "FROM ubuntu:latest\nRUN true\n")
        self.assertEqual(on["native_scan_evidence"]["first_prompt_hints"], 0)
        self.assertNotIn("DL3007", prompts[0])

    def test_an_unavailable_baseline_adds_no_hint(self):
        _, on, prompts = self.pair("# BROKEN\nFROM ubuntu:22.04\n", "FROM ubuntu:latest\n")
        self.assertEqual(on["native_scan_evidence"]["first_prompt_hints"], 0)
        self.assertNotIn("DL3007", prompts[0])

    def test_a_hint_that_would_reach_the_input_limit_falls_back_to_the_plain_prompt(self):
        off, _ = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n")
        # At exactly the plain prompt's size, the hint would need room the limit does not leave.
        _, on, prompts = self.pair("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n",
                                   max_input_tokens=off["estimated_input_tokens"])
        self.assertEqual(on["native_scan_evidence"]["first_prompt_hints"], 0)
        self.assertEqual(on["estimated_input_tokens"], off["estimated_input_tokens"])
        self.assertNotIn("DL3007", prompts[0])

    def test_a_frozen_finding_identical_to_a_hint_is_not_counted_as_one(self):
        # A frozen scanner row with exactly the text, rule, path and line a native hint would have.
        twin = {"path": "Dockerfile", "line": 1, "rule": "DL3007",
                "message": "hadolint reports this rule on the head only; check its impact."}
        artifacts = {"scanners": [{"tool": "hadolint", "path": "Dockerfile", "source": "ci", "state": "complete",
                                   "findings": [twin]}]}
        off, off_prompts = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n", artifacts)
        on, on_prompts = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n", artifacts,
                                     native_scan_evidence=True)
        evidence = [json.loads(bench.evidence_of(prompt)[len(bench.EVIDENCE):]) for prompt in (off_prompts[0],
                                                                                            on_prompts[0])]
        # The twin is in both prompts, and the native hint beside it only in the enabled arm.
        self.assertEqual((evidence[0], evidence[1]), ([twin], [twin, twin]))
        self.assertEqual(off["native_scan_evidence"]["first_prompt_hints"], 0)
        self.assertEqual(on["native_scan_evidence"]["first_prompt_hints"], 1)

    def test_the_arm_without_hints_packs_as_before_and_every_enabled_run_has_one_bucket(self):
        with patch.object(bench.NativeRows, "pack") as wrapped, patch.object(bench.NativeRows, "model_checks") as rows:
            off, _ = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n")
        self.assertFalse(wrapped.called or rows.called)
        quiet, _ = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:22.04\nRUN true\n", native_scan_evidence=True)
        hinted, _ = self.replay("FROM ubuntu:22.04\n", "FROM ubuntu:latest\n", native_scan_evidence=True)
        card = bench.scorecard([off, quiet, hinted])["regular"]["scanner_hints"]
        # A delivered first prompt without a hint is still a delivered run.
        self.assertEqual(card, {"enabled_runs": 2, "delivered_runs": 2, "delivered_with_hints": 1, "hints": 1,
                                "delivery_unknown": 0, "not_delivered": 0})

    def test_native_rows_on_a_line_the_prompt_does_not_show_are_not_counted(self):
        rows = bench.NativeRows()
        check = dict(scanners.completed("hadolint", "Dockerfile", "local",
                                        [dict(rule="DL3007", line=1, message="x", change="introduced"),
                                         dict(rule="DL3006", line=9, message="x", change="introduced")]),
                     comparison="complete")
        hints = rows.model_checks(scanners.model_checks)({("hadolint", "Dockerfile"): check})
        files = [File("Dockerfile", "@@ -1 +1 @@\n-FROM a\n+FROM ubuntu:latest\n", "modified")]
        prompt = rows.pack(engine.pack)(files, hints)[0]
        self.assertEqual(rows.count(prompt), 1)
        self.assertEqual(rows.count(rows.pack(engine.pack)(files, [])[0]), 0)
        self.assertEqual(rows.count("a prompt without scanner evidence"), 0)

    def test_the_option_is_carried_through_and_reported_and_a_shell_setting_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = case("docker", commands=["regular", "mid"],
                       source={"files": {"base": {"Dockerfile": "FROM ubuntu:22.04\n"},
                                         "head": {"Dockerfile": "FROM ubuntu:latest\n"}}})
            write_suite(tmp, [row], [label("docker")])
            # Exported in the shell alone, the setting never reaches a replay: both arms would run without it.
            with patch.dict(os.environ, {"REVIEW_NATIVE_SCAN_EVIDENCE": "1"}):
                code, _, err = run("run", "--suite", tmp, "--out", str(Path(tmp) / "off"))
            self.assertEqual(code, 0, err)
            code, out, err = run("run", "--suite", tmp, "--native-scan-evidence", "--out", str(Path(tmp) / "on"))
            self.assertEqual(code, 0, err)
            off = json.loads((Path(tmp) / "off" / "results.json").read_text())
            on = json.loads((Path(tmp) / "on" / "results.json").read_text())
        self.assertEqual((off["options"]["native_scan_evidence"], on["options"]["native_scan_evidence"]), (False, True))
        self.assertEqual(off["scorecard"]["regular"]["scanner_hints"],
                         {"enabled_runs": 0, "delivered_runs": 0, "delivered_with_hints": 0, "hints": 0,
                          "delivery_unknown": 0, "not_delivered": 0})
        self.assertEqual(on["scorecard"]["regular"]["scanner_hints"],
                         {"enabled_runs": 1, "delivered_runs": 1, "delivered_with_hints": 1, "hints": 1,
                          "delivery_unknown": 0, "not_delivered": 0})
        # Mid takes no hints, so the option leaves it as it was.
        self.assertNotIn("scanner_hints", on["scorecard"]["mid"])
        mid = next(r for r in on["runs"] if r["command"] == "mid")
        self.assertFalse(mid["requested"]["native_scan_evidence"])
        self.assertIn("scanner hints on in 1 runs: first prompt delivered in 1 (1 hints, in 1 of them), "
                      "delivery unknown in 0, not delivered in 0", out)
        changes = bench.compare(off, on)
        self.assertEqual(changes["candidate"]["options"]["native_scan_evidence"], True)
        self.assertEqual(changes["changes"]["regular"]["scanner_hints.hints"], {"baseline": 0, "candidate": 1})

    def test_a_first_prompt_past_the_cap_is_not_counted_as_delivered(self):
        record = bench.run_case(case("docker", source={"files": {"base": {"Dockerfile": "FROM ubuntu:22.04\n"},
                                                                 "head": {"Dockerfile": "FROM ubuntu:latest\n"}}}),
                                label("docker"), None, "regular", options(native_scan_evidence=True), self.root,
                                bench.Allowance(1))
        self.assertEqual(record["native_scan_evidence"], {"setting": True, "first_prompt_hints": None, "first_prompt_delivery": None})
        self.assertEqual(bench.scorecard([record])["regular"]["scanner_hints"]["not_delivered"], 1)

    def test_a_cached_review_prompt_is_not_seen_through_a_later_fresh_pass(self):
        def review():
            # The review pass came from a reused cache; only its verification called the provider.
            engine.invoke("verification prompt" + bench.EVIDENCE + "[]", None, {})
            print(json.dumps({"state": "reviewed", "model_invocations": 1,
                              "passes": [{"name": "review", "state": "cached"},
                                         {"name": "verification", "state": "complete"}]}))
            return 0

        def answered(*args, **kwargs):
            engine.started += 1  # The provider CLI started, as engine.invoke counts it.
            return {"findings": [], "model_usage": {"inputTokens": 50}}

        row = case("docker", source={"files": {"base": {"Dockerfile": "FROM a\n"}, "head": {"Dockerfile": "FROM b\n"}}})
        with patch.object(cli, "main", side_effect=review), patch.object(engine, "invoke", side_effect=answered):
            record = bench.run_case(row, label("docker"), None, "regular", options(native_scan_evidence=True),
                                    self.root, bench.Allowance(None))
        self.assertEqual(len(record["calls"]), 1)
        self.assertEqual(record["native_scan_evidence"], {"setting": True, "first_prompt_hints": None, "first_prompt_delivery": None})

    def test_a_later_pass_before_a_crash_is_not_taken_for_the_first_prompt(self):
        def review():
            # The review pass came from a reused cache; its verification called the provider, then the review
            # crashed without printing a report.
            engine.invoke(engine.verification([], []), None, {})
            raise RuntimeError("crashed after verification")

        def answered(*args, **kwargs):
            engine.started += 1
            return {"findings": [], "model_usage": {"inputTokens": 50}}

        row = case("docker", source={"files": {"base": {"Dockerfile": "FROM a\n"}, "head": {"Dockerfile": "FROM b\n"}}})
        with patch.object(cli, "main", side_effect=review), patch.object(engine, "invoke", side_effect=answered):
            record = bench.run_case(row, label("docker"), None, "regular", options(native_scan_evidence=True),
                                    self.root, bench.Allowance(None))
        self.assertEqual((record["outcome"], len(record["calls"])), ("failed", 1))
        self.assertEqual(record["native_scan_evidence"],
                         {"setting": True, "first_prompt_hints": None, "first_prompt_delivery": None})
        # Every review prompt the packer writes, with or without the pre-existing request, is recognised.
        self.assertIn("__MAX_FINDINGS__", engine.RUBRIC)
        files = [File("Dockerfile", "@@ -1 +1 @@\n-FROM a\n+FROM ubuntu:latest\n", "modified")]
        prompt = engine.pack(files, [], max_findings=3)[0]
        self.assertTrue(prompt.startswith(bench.REVIEW_PROMPT))
        self.assertTrue(engine.with_pre_existing(prompt, 2).startswith(bench.REVIEW_PROMPT))
        self.assertFalse(engine.verification([], files).startswith(bench.REVIEW_PROMPT))

    def test_delivery_is_what_a_started_provider_reported_reading(self):
        def missing(*args, **kwargs):
            # Refused before any CLI starts, as a provider that is not installed or has no key is.
            raise engine.ModelFailure("Cursor CLI is not installed")

        def started_then_exited(*args, **kwargs):
            # The CLI launched, then exited before reading anything: no usage, no answer.
            engine.started += 1
            raise engine.ModelFailure("Cursor CLI exited 1: check the CLI credentials and account access.")

        def exited_after_reading_nothing(*args, **kwargs):
            engine.started += 1
            raise engine.ModelFailure("Cursor CLI exited 1", {"inputTokens": 0, "outputTokens": 0})

        def timed_out_after_reading(*args, **kwargs):
            engine.started += 1
            raise engine.ModelFailure("Cursor CLI exceeded the 120-second limit", {"inputTokens": 900}, interrupted=True)

        def answered_with_usage(*args, **kwargs):
            engine.started += 1
            return {"findings": [], "dropped": [], "model_usage": {"input_tokens": 900, "output_tokens": 5}}

        def answered_without_usage(*args, **kwargs):
            engine.started += 1
            return {"findings": [], "dropped": [], "model_usage": None}

        for invoke, hints, state in ((missing, None, None), (started_then_exited, 1, None),
                                     (exited_after_reading_nothing, 1, None),
                                     (timed_out_after_reading, 1, "delivered"),
                                     (answered_with_usage, 1, "delivered"), (answered_without_usage, 1, "unknown")):
            with self.subTest(invoke=invoke.__name__), patch.object(engine, "invoke", side_effect=invoke):
                work = self.root / invoke.__name__
                work.mkdir()
                record = bench.run_case(
                    case("docker", source={"files": {"base": {"Dockerfile": "FROM ubuntu:22.04\n"},
                                                     "head": {"Dockerfile": "FROM ubuntu:latest\n"}}}),
                    label("docker"), None, "regular", options(native_scan_evidence=True), work, bench.Allowance(None))
                self.assertGreaterEqual(len(record["calls"]), 1)
                self.assertEqual(record["native_scan_evidence"],
                                 {"setting": True, "first_prompt_hints": hints, "first_prompt_delivery": state})
                hinted = bench.scorecard([record])["regular"]["scanner_hints"]
                self.assertEqual((hinted["delivered_runs"], hinted["delivery_unknown"], hinted["not_delivered"]),
                                 (int(state == "delivered"), int(state == "unknown"), int(state is None)))

    def test_a_replay_that_cannot_get_a_directory_still_counts_as_enabled(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "run_case", side_effect=OSError("no space")):
            code, _, err = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one", "--command",
                               "regular", "--native-scan-evidence", "--out", tmp)
            results = json.loads((Path(tmp) / "results.json").read_text())
        self.assertEqual(code, 0, err)
        self.assertEqual(results["runs"][0]["native_scan_evidence"], {"setting": True, "first_prompt_hints": None, "first_prompt_delivery": None})
        self.assertEqual(results["scorecard"]["regular"]["scanner_hints"],
                         {"enabled_runs": 1, "delivered_runs": 0, "delivered_with_hints": 0, "hints": 0,
                          "delivery_unknown": 0, "not_delivered": 1})

    def test_the_option_sets_only_the_hints_and_an_offline_advisory_database(self):
        operator = {"PATH": "/usr/bin", "HOME": "/home/x", "REVIEW_NATIVE_SCAN_EVIDENCE": "1",
                    "REVIEW_OSV_DOWNLOAD_DATABASES": "1", "REVIEW_HADOLINT_CONFIG": "/etc/h.yaml"}
        for mode in ("stub", "real"):
            with self.subTest(mode=mode):
                plain = bench.review_env(mode, operator, Path("/tmp/state"), Path("/tmp/shim"))
                hinted = bench.review_env(mode, operator, Path("/tmp/state"), Path("/tmp/shim"), True)
                self.assertFalse({"REVIEW_NATIVE_SCAN_EVIDENCE", "REVIEW_OSV_DOWNLOAD_DATABASES",
                                  "REVIEW_HADOLINT_CONFIG"} & plain.keys())
                self.assertEqual(hinted, {**plain, "REVIEW_NATIVE_SCAN_EVIDENCE": "1",
                                          "REVIEW_OSV_DOWNLOAD_DATABASES": "0"})


class RealModeTests(unittest.TestCase):
    """--real with a provider CLI that only records its prompts: the cap and the monthly allowance hold."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "calls"
        shim = self.root / "bin" / "cursor-agent"
        shim.parent.mkdir()
        answer = json.dumps({"review": {"key_issues_to_review": []}})
        shim.write_text("#!/usr/bin/env python3\nimport json,sys\n"
                        f"open({str(self.calls)!r}, 'a').write(sys.stdin.read()[:20] + '\\n')\n"
                        f"print(json.dumps(dict(type='result', subtype='success', is_error=False, result={answer!r})))\n")
        shim.chmod(0o700)
        self.state = self.root / "state"
        self.state.mkdir()
        env = patch.dict(os.environ, {"PATH": str(shim.parent) + os.pathsep + os.environ["PATH"],
                                      "REVIEW_PROVIDER": "cursor", "REVIEW_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("CURSOR_API_KEY", "REVIEW_AUTH_MODE", "REVIEW_CURSOR_TEAM_ID", monthly_budget.ENV):
            os.environ.pop(name, None)

    def bench(self, *extra):
        out = self.root / f"out{len(list(self.root.glob('out*')))}"
        code, _, err = run("run", "--suite", str(DEVELOPMENT), "--real", "--case", "regular-off-by-one",
                           "--case", "regular-benign-rename", "--command", "regular", "--out", str(out), *extra)
        self.assertEqual(code, 0, err)
        return json.loads((out / "results.json").read_text())

    def calls_made(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_the_cap_stops_calls_and_unmetered_runs_are_counted(self):
        results = self.bench("--token-cap", "2000")
        self.assertEqual(self.calls_made(), 1)
        self.assertEqual(results["scorecard"]["regular"]["outcomes"], {"model-unavailable": 1, "reviewed": 1})
        # The provider reported no usage: the run that called it is unmetered, not left out.
        self.assertEqual(results["scorecard"]["regular"]["unmetered"], 1)
        self.assertLessEqual(results["estimated_input_tokens_sent"], 2000)

    def test_the_monthly_allowance_is_debited_and_respected(self):
        os.environ[monthly_budget.ENV] = "2000"
        self.bench("--token-cap", "100000")
        self.assertEqual(self.calls_made(), 1)
        self.assertTrue((self.state / monthly_budget.NAME).exists())
        # The allowance is spent for the month: a second run makes no call at all.
        results = self.bench("--token-cap", "100000")
        self.assertEqual(self.calls_made(), 1)
        self.assertEqual(results["scorecard"]["regular"]["outcomes"], {"model-unavailable": 2})


    def test_a_monthly_allowance_beyond_sqlite_stops_the_run_before_any_call(self):
        os.environ[monthly_budget.ENV] = str(2**63)
        code, _, err = run("run", "--suite", str(DEVELOPMENT), "--real", "--case", "regular-off-by-one", "--command",
                           "regular", "--out", str(self.root / "out"), "--token-cap", "100000")
        self.assertEqual((code, err), (2, f"review-bench: {monthly_budget.ENV} must be an integer from 1 to {2**63 - 1}\n"))
        self.assertEqual(self.calls_made(), 0)


class ScoringTests(unittest.TestCase):
    def test_a_finding_counts_once_near_its_defect(self):
        defects = [{"id": "D1", "path": "a.py", "lines": [10, 12]}, {"id": "D2", "path": "a.py", "lines": [40, 40]}]
        findings = [{"path": "a.py", "line": 14, "end_line": 14}, {"path": "a.py", "line": 11},
                    {"path": "b.py", "line": 40}, {"path": "a.py", "line": 50}]
        pairs, extra, missed = bench.match(findings, defects)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(len(extra), 3)
        self.assertEqual([d["id"] for d in missed], ["D2"])

    def test_a_finding_on_a_neighbouring_line_needs_evidence_for_the_defect(self):
        suite = bench.load_suite(DEVELOPMENT)
        expected = suite.labels["pre-existing-and-regression"]
        division = {"path": "stats.py", "line": 3, "end_line": 3, "title": "Division by zero",
                    "message": "pass_rate() raises ZeroDivisionError for an empty list."}
        boundary = {"path": "stats.py", "line": 3, "end_line": 3, "title": "Boundary score",
                    "message": "A score of exactly 50 no longer passes."}
        for finding, hit in ((division, 0), (boundary, 1)):
            record = bench.score({"command": "regular"}, {"findings": [finding]}, expected)
            self.assertEqual(record["score"]["tp"], hit, finding["title"])
        # Without terms, two defects in the window go to the nearer one only.
        defects = [{"id": "D1", "path": "a.py", "lines": [10, 10]}, {"id": "D2", "path": "a.py", "lines": [14, 14]}]
        pairs, extra, missed = bench.match([{"path": "a.py", "line": 13}], defects, bench.fits_for(defects))
        self.assertEqual([d["id"] for d, _ in pairs], ["D2"])
        # A rival the finding cannot name does not keep it from the defect without terms.
        named = [{"id": "A", "path": "a.py", "lines": [10, 10]},
                 {"id": "B", "path": "a.py", "lines": [13, 13], "match": ["overflow"]}]
        pairs, _, _ = bench.match([{"path": "a.py", "line": 12, "title": "Off by one"}], named, bench.fits_for(named))
        self.assertEqual([d["id"] for d, _ in pairs], ["A"])
        # At equal distance from two defects without terms, the finding is still paired with one of them.
        pairs, _, _ = bench.match([{"path": "a.py", "line": 12}], defects, bench.fits_for(defects))
        self.assertEqual(len(pairs), 1)
        # A cited range on the defect's own lines always fits.
        self.assertTrue(bench.fits_for(defects)({"path": "a.py", "line": 10}, defects[0]))

    def test_matching_pairs_as_many_defects_as_it_can_in_any_order(self):
        defects = [{"id": "D1", "path": "a.py", "lines": [10, 10]}, {"id": "D2", "path": "a.py", "lines": [14, 14]}]
        findings = [{"path": "a.py", "line": 12}, {"path": "a.py", "line": 8}]
        for order in (findings, findings[::-1]):
            pairs, extra, missed = bench.match(order, defects)
            self.assertEqual((len(pairs), len(extra), len(missed)), (2, 0, 0))

    def test_a_benign_control_that_did_not_run_is_not_counted_as_quiet(self):
        runs = [{"command": "regular", "outcome": "reviewed", "score": {"defects": 0, "tp": 0, "fp": 1, "fn": 0, "severity_agreed": 0}},
                {"command": "regular", "outcome": "failed", "score": {"defects": 0, "tp": 0, "fp": 0, "fn": 0, "severity_agreed": 0}},
                {"command": "regular", "outcome": "skipped", "score": {"defects": 0, "tp": 0, "fp": 0, "fn": 0, "severity_agreed": 0},
                 "advisories": {"claim-checks": {"ran": False, "expected": 0, "tp": 0, "fp": 0, "fn": 0}}}]
        card = bench.scorecard(runs)
        self.assertEqual((card["regular"]["benign_runs"], card["regular"]["benign_runs_with_findings"]), (1, 1))
        self.assertEqual(card["advisory:claim-checks"]["benign_controls"], 0)

    def test_a_boolean_advisory_field_never_matches_a_number(self):
        self.assertEqual(bench.advisory_match([{"reverted": True}], [{"reverted": 1}]), (0, 1, 1))

    def test_a_price_must_be_finite(self):
        for value in ("nan:1", "1:inf", "-1:1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                bench.parse_price(value)

    def test_an_imported_fixture_is_not_a_secret_of_the_replays(self):
        blobs = bench.secret_blobs(bench.load_suite(DEVELOPMENT))
        data = (ROOT / "tests" / "fixtures" / "security_cases.json").read_bytes()
        import hashlib
        self.assertNotIn(hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), blobs)

    def test_advisory_matching_pairs_as_many_rows_as_it_can(self):
        actual = [{"kind": "churn", "path": "a.py"}, {"kind": "churn", "path": "b.py"}]
        expected = [{"kind": "churn"}, {"kind": "churn", "path": "a.py"}]
        self.assertEqual(bench.advisory_match(expected, actual), (2, 0, 0))

    def test_a_finding_on_another_commands_defect_is_neither_hit_nor_noise(self):
        expected = label("a", defects=[{"id": "D1", "path": "a.py", "lines": [3, 3], "commands": ["security"]}])
        record = bench.score({"command": "regular", "outcome": "reviewed"},
                             {"findings": [{"path": "a.py", "line": 3}]}, expected)
        self.assertEqual({k: record["score"][k] for k in ("defects", "tp", "fp", "out_of_scope")},
                         {"defects": 0, "tp": 0, "fp": 0, "out_of_scope": 1})
        card = bench.scorecard([record])["regular"]
        self.assertEqual((card["benign_runs"], card["precision"]), (0, None))

    def test_a_noisy_finding_near_another_commands_defect_stays_noise(self):
        expected = label("a", defects=[{"id": "D1", "path": "a.py", "lines": [3, 3], "commands": ["security"],
                                        "match": ["injection"]}])
        record = bench.score({"command": "regular"}, {"findings": [{"path": "a.py", "line": 5, "title": "Style"}]}, expected)
        self.assertEqual((record["score"]["fp"], record["score"]["out_of_scope"]), (1, 0))

    def test_odd_report_values_never_break_the_scorecard(self):
        report = {"state": None, "model_invocations": "2", "receipt": {"usage": {"input": "1", "output": 3},
                                                                       "coverage": {"percent": "x"}}, "passes": ["x"]}
        record = {"command": "regular", "outcome": report["state"] if isinstance(report["state"], str) else "failed",
                  **bench.observed(report)}
        self.assertEqual((record["model_invocations"], record["reported_usage"], record["coverage"]["percent"]),
                         (0, {"output": 3}, None))
        bench.scorecard([bench.score(record, report, label("a"))])

    def test_assertions_read_dotted_fields(self):
        report = {"state": "reviewed", "map": {"files": [{"path": "a"}, {"path": "b"}]}, "coverage": {"reviewed": 2}}
        self.assertTrue(bench.assertion(report, {"field": "map.files[*].path", "contains": "b"}))
        self.assertFalse(bench.assertion(report, {"field": "map.files[*].path", "contains": "c"}))
        self.assertTrue(bench.assertion(report, {"field": "coverage.reviewed", "at_least": 2}))
        self.assertFalse(bench.assertion(report, {"field": "missing", "equals": None}))
        self.assertFalse(bench.assertion(None, {"field": "state", "at_most": 1}))
        # Every value a bound reads must be a number within it.
        self.assertFalse(bench.assertion({"v": [2, "unavailable"]}, {"field": "v[*]", "at_least": 1}))
        self.assertFalse(bench.assertion({"v": [2, True]}, {"field": "v[*]", "at_most": 5}))
        self.assertTrue(bench.assertion({"v": [2, 3]}, {"field": "v[*]", "at_least": 1}))
        # A number never takes part in a substring check: the assertion fails, the run goes on.
        self.assertFalse(bench.assertion({"state": "reviewed"}, {"field": "state", "contains": 5}))
        self.assertFalse(bench.assertion({"n": 5}, {"field": "n", "contains": "5"}))
        self.assertTrue(bench.assertion({"state": "reviewed"}, {"field": "state", "contains": "view"}))
        self.assertTrue(bench.assertion({"ids": [5, 6]}, {"field": "ids", "contains": 6}))
        self.assertFalse(bench.assertion({"cache_hit": True}, {"field": "cache_hit", "equals": 1}))
        self.assertFalse(bench.assertion({"n": 0}, {"field": "n", "equals": False}))
        self.assertTrue(bench.assertion({"cache_hit": False}, {"field": "cache_hit", "equals": False}))
        self.assertFalse(bench.assertion({"flags": [True]}, {"field": "flags", "contains": 1}))
        self.assertFalse(bench.assertion({"n": 0}, {"field": "n", "contains": False}))

    def test_external_results_are_scored_and_a_missing_case_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(Path(tmp) / "suite", [case("a"), case("b")],
                        [label("a", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1]}]),
                         label("b", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1]}])])
            external = Path(tmp) / "ext"
            external.mkdir()
            (external / "a.json").write_text(json.dumps({"findings": [{"path": "a.py", "line": 1}],
                                                         "usage": {"input": 100, "output": 10}}))
            suite = bench.load_suite(Path(tmp) / "suite")
            runs = bench.external_runs(suite, "other", external, ["regular"])
        card = bench.scorecard(runs)["external:other"]
        self.assertEqual(card["outcomes"], {"missing": 1, "reviewed": 1})
        self.assertEqual((card["tp"], card["fn"], card["recall"], card["reported_tokens_per_metered_review"]),
                         (1, 1, 0.5, 110.0))

    def test_compare_refuses_another_roster_and_reports_changes(self):
        def results(digest, tp, runs=(("a", "regular"),)):
            return {"schema": bench.RESULTS, "suite": {"digest": digest}, "mode": "real", "agent_version": "v",
                    "runs": [{"case": c, "command": m} for c, m in runs],
                    "scorecard": {"regular": {"tp": tp, "fp": 0, "outcomes": {"reviewed": 1}}}}
        with self.assertRaisesRegex(bench.BenchError, "different rosters"):
            bench.compare(results("x", 1), results("y", 1))
        self.assertEqual(bench.compare(results("x", 1), results("x", 2))["changes"],
                         {"regular": {"tp": {"baseline": 1, "candidate": 2}}})
        partial = results("x", 1)
        partial.update(interrupted=True)
        with self.assertRaisesRegex(bench.BenchError, "interrupted or incomplete"):
            bench.compare(partial, results("x", 1))
        short = results("x", 1)
        short.update(planned_runs=2)
        with self.assertRaisesRegex(bench.BenchError, "interrupted or incomplete"):
            bench.compare(results("x", 1), short)
        self.assertTrue(bench.compare(partial, results("x", 1), allow_partial=True)["partial"])
        def run_of(case, tp):
            return {"case": case, "command": "regular", "outcome": "reviewed",
                    "score": {"defects": 1, "tp": tp, "fp": 0, "fn": 1 - tp, "severity_agreed": 0}}
        whole = dict(results("x", 1), runs=[run_of("a", 1), run_of("b", 0)])
        whole["scorecard"] = bench.scorecard(whole["runs"])
        cut = dict(results("x", 1), runs=[run_of("a", 1)], interrupted=True)
        cut["scorecard"] = bench.scorecard(cut["runs"])
        compared = bench.compare(whole, cut, allow_partial=True)
        # Only the replay both made is compared, so a smaller selection shows no change at all.
        self.assertEqual((compared["partial"], compared["shared_runs"], compared["changes"]["regular"]), (True, 1, {}))
        priced = dict(whole, options={"price": [1.0, 2.0]})
        priced_cut = dict(cut, options={"price": [1.0, 2.0]})
        self.assertIn("estimated_usd_per_review",
                      bench.compared(priced, dict(priced_cut, runs=[dict(run_of("a", 1), estimated_input_tokens=10)]),
                                     True)["changes"]["regular"])
        subset = dict(results("x", 1), runs=[run_of("a", 1)])
        subset["scorecard"] = bench.scorecard(subset["runs"])
        self.assertTrue(bench.compare(whole, subset, allow_partial=True)["partial"])
        with self.assertRaisesRegex(bench.BenchError, "different cases or commands"):
            bench.compare(whole, dict(results("x", 1, runs=(("c", "regular"),)), interrupted=True), allow_partial=True)
        stubbed = results("x", 1)
        stubbed.update(mode="stub", stubs_digest="a")
        changed = dict(stubbed, stubs_digest="b")
        with self.assertRaisesRegex(bench.BenchError, "different stub answers"):
            bench.compare(stubbed, changed)
        with self.assertRaisesRegex(bench.BenchError, "different cases or commands"):
            bench.compare(results("x", 1), results("x", 1, runs=(("a", "regular"), ("b", "regular"))))
        old, new = results("x", 1), results("x", 1)
        old["scorecard"]["visual"] = {"assertions": {"passed": 4, "failed": 0}}
        new["scorecard"]["visual"] = {"assertions": {"passed": 3, "failed": 1}}
        new["scorecard"]["regular"]["outcomes"] = {"failed": 1}
        changes = bench.compare(old, new)["changes"]
        self.assertEqual(changes["visual"]["assertions.failed"], {"baseline": 0, "candidate": 1})
        self.assertEqual(changes["regular"]["outcomes.failed"], {"baseline": None, "candidate": 1})

    def test_an_external_reviewer_is_scored_against_the_selected_commands_defects(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(Path(tmp) / "suite", [case("a", commands=["security"])],
                        [label("a", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1], "commands": ["security"]}])])
            external = Path(tmp) / "ext"
            external.mkdir()
            (external / "a.json").write_text(json.dumps({"findings": [{"path": "a.py", "line": 1}]}))
            suite = bench.load_suite(Path(tmp) / "suite")
            runs = bench.external_runs(suite, "other", external, ["security"])
        self.assertEqual((runs[0]["score"]["tp"], runs[0]["score"]["fp"]), (1, 0))

    def test_an_external_reviewer_answers_only_for_the_commands_a_case_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_suite(Path(tmp) / "suite", [case("a", commands=["regular"])],
                        [label("a", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1], "commands": ["security"]}])])
            external = Path(tmp) / "ext"
            external.mkdir()
            (external / "a.json").write_text(json.dumps({"findings": []}))
            runs = bench.external_runs(bench.load_suite(Path(tmp) / "suite"), "other", external, ["regular", "security"])
        # The case is never reviewed for security, so its security-only defect is not the external reviewer's miss.
        self.assertEqual((runs[0]["score"]["defects"], runs[0]["score"]["fn"]), (0, 0))
        # Nor is a finding on it noise: it is out of scope.
        found = bench.score(dict(runs[0], outcome="reviewed"), {"findings": [{"path": "a.py", "line": 1}]},
                            label("a", defects=[{"id": "D1", "path": "a.py", "lines": [1, 1], "commands": ["security"]}]))
        self.assertEqual((found["score"]["fp"], found["score"]["out_of_scope"]), (0, 1))

    def test_external_results_of_unselected_cases_are_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "regular-benign-rename.json").write_text("[]")
            (Path(tmp) / "regular-off-by-one.json").write_text(json.dumps({"findings": []}))
            with patch.object(bench, "run_case", return_value={"case": "regular-off-by-one", "command": "regular",
                                                               "outcome": "reviewed"}):
                code, _, err = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one",
                                   "--command", "regular", "--external", f"other={tmp}")
        self.assertEqual(code, 0, err)

    def test_external_results_are_checked_before_any_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "regular-off-by-one.json").write_text("[]")
            with patch.object(bench, "run_case") as replay:
                code, _, err = run("run", "--suite", str(DEVELOPMENT), "--external", f"other={tmp}")
        self.assertEqual(code, 2)
        self.assertIn("an external result is an object", err)
        replay.assert_not_called()

    def test_external_usage_latency_and_names_are_checked(self):
        for data in ({"findings": [], "usage": {"input": "1200"}}, {"findings": [], "latency_seconds": "3"},
                     {"findings": [], "usage": {"tokens": 3}}, {"findings": ["x"]}):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "regular-off-by-one.json").write_text(json.dumps(data))
                code, _, err = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one", "--external", f"o={tmp}")
                self.assertEqual(code, 2, err)
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run("run", "--suite", str(DEVELOPMENT), "--external", f"o={tmp}", "--external", f"o={tmp}")
        self.assertEqual(code, 2)
        self.assertIn("each --external NAME may be given once", err)

    def test_an_interrupted_run_keeps_the_runs_it_made(self):
        made = []

        def replay(*args):
            if made:
                raise KeyboardInterrupt
            made.append(args)
            return {"case": args[0]["id"], "command": args[3], "outcome": "reviewed"}

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "run_case", side_effect=replay):
            code, out, _ = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one", "--out", tmp)
            results = json.loads((Path(tmp) / "results.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual((results["interrupted"], len(results["runs"]), results["planned_runs"]), (True, 1, 3))
        self.assertIn("Interrupted: 1 of 3 planned runs", out)

    def test_compare_reports_an_incomplete_results_file(self):
        with self.assertRaisesRegex(bench.BenchError, "incomplete"):
            bench.compare({"schema": bench.RESULTS}, {"schema": bench.RESULTS})
        with self.assertRaisesRegex(bench.BenchError, "incomplete"):
            bench.compare([], {})

    def test_a_relative_repository_path_is_read_from_where_the_bench_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path.cwd()
            os.chdir(tmp)
            try:
                self.assertEqual(bench.parse_repository("up=../x"), ("up", (Path(tmp) / "../x").resolve()))
            finally:
                os.chdir(old)

    def test_results_that_cannot_be_written_are_printed(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(bench, "write_out", side_effect=PermissionError("denied")):
            code, out, err = run("run", "--suite", str(DEVELOPMENT), "--case", "regular-off-by-one",
                                 "--command", "regular", "--out", str(Path(tmp) / "new"))
        self.assertEqual(code, 2)
        self.assertIn("the results are printed above", err)
        printed = json.loads(out[out.index("\n{") + 1:])
        self.assertEqual(printed["scorecard"]["regular"]["tp"], 1)

    def test_an_out_directory_with_files_is_refused_before_anything_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "results.json").write_text("{}")
            code, _, err = run("run", "--suite", str(DEVELOPMENT), "--out", tmp)
        self.assertEqual(code, 2)
        self.assertIn("not an empty directory", err)


if __name__ == "__main__":
    unittest.main()
