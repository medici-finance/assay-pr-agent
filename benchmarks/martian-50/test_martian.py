import argparse
import contextlib
import hashlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

# The shared driver helpers sit beside the ReviewBench rig; this directory's own modules come first.
sys.path.append(str(Path(__file__).resolve().parents[1] / "reviewbench-219"))
import review_output
import export
import own_judge
import roster
import run
import score

COMMIT = "c" * 40
PIN = {"commit": COMMIT, "tag": None, "blobs": {}}
FORK = "https://github.com/ai-code-review-evaluation/octo-cat__PR1__20260101/pull/1"
# The benchmark's copies of two cases, as its published reviews name them, and the record of the
# case each was copied from.
COPIES = (("https://github.com/code-review-benchmark/octo-cat__augment__PR1__20260101/pull/1",
           "https://github.com/octo/cat/pull/1", "octo/cat"),
          ("https://github.com/code-review-benchmark/octo-cat__tool__PR1__20260303/pull/1",
           "https://github.com/octo/cat/pull/1", "octo/cat"),
          ("https://github.com/code-review-benchmark/octo-cat__PR50__augment__20260101/pull/1", FORK,
           "ai-code-review-evaluation/octo-cat__pr1__20260101"))


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def benchmark(folder):
    """A benchmark checkout of the expected size: two golden files, published data and the scored files."""
    golden = folder / "offline/golden_comments"
    golden.mkdir(parents=True)
    entries = [{"url": f"https://github.com/octo/cat/pull/{number}", "pr_title": f"PR {number}", "az_comment": None,
                "comments": [{"comment": f"issue {number}.{i}", "severity": "High", "category": "bug"} for i in range(3)]}
               for number in range(1, 49)]
    entries.append({"url": FORK, "original_url": "https://github.com/octo/cat/pull/50", "pr_title": "Copied",
                    "az_comment": "reviewed commit is not in the repo",
                    "comments": [{"comment": f"copied {i}", "category": "bug"} for i in range(3)]})
    (golden / "one.json").write_text(json.dumps(entries))
    (golden / "two.json").write_text(json.dumps([{"url": "https://github.com/ai-code-review-evaluation/octo-cat__PR2__20260101/pull/2",
                                                  "pr_title": "Assembled", "comments": [{"comment": f"assembled {i}", "category": "api"} for i in range(26)]}]))
    published = {entry["url"]: {name: entry.get(name) for name in ("pr_title", "original_url", "golden_comments", "az_comment")}
                 | {"source_repo": "octo-cat", "golden_source_file": "one.json",
                    "reviews": [{"tool": "other", "pr_url": copy} for copy, case_url, _ in COPIES if case_url == entry["url"]]}
                 for entry in entries + json.loads((golden / "two.json").read_text())}
    (folder / "offline/results").mkdir()
    (folder / "offline/results/benchmark_data.json").write_text(json.dumps(published))
    (folder / "offline/analysis").mkdir()
    (folder / "offline/code_review_benchmark").mkdir()
    for name in ("offline/code_review_benchmark/step2_5_dedup_candidates.py", "offline/code_review_benchmark/step3_judge_comments.py"):
        (folder / name).write_text("# pinned\n")
    # A scorer with the benchmark's two functions; it counts what it was given and returns plain fractions.
    (folder / "offline/analysis/score_profiles.py").write_text(
        "def _load_golden_categories(results_dir):\n    return {}\n\n\n"
        "def score_tools(evaluations, categories, profile, beta):\n"
        "    rows = [row for entry in evaluations.values() for row in entry.values()]\n"
        "    tp, fp = sum(row.get('tp', 0) for row in rows), sum(row.get('fp', 0) for row in rows)\n"
        "    return {name: {'tp': tp, 'fp': fp, 'fn': 0, 'precision': tp / (tp + fp) if tp + fp else 0.0, 'recall': 0.0, 'f1': 0.5}\n"
        "            for name in {name for entry in evaluations.values() for name in entry}}\n")
    return published


def fake_pull(nwo, number):
    return {"base": sha(f"base {nwo} {number}"), "head": sha(f"head {nwo} {number}"), "title": f"PR {number}", "body": "Body"}


def github(nwo, number):
    """What GitHub holds for the fixture: a benchmark copy holds what the record it was copied from holds."""
    for copy, _, record in COPIES:
        match = roster.PULL.fullmatch(copy)
        if match[1].lower() == nwo:
            return fake_pull(record, number)
    return fake_pull(nwo, number)


class Roster(unittest.TestCase):
    def test_a_golden_entry_names_the_pull_request_that_holds_its_revisions(self):
        original = {"url": "https://github.com/calcom/cal.com/pull/12", "original_url": None}
        self.assertEqual(roster.locate(original), ("calcom/cal.com", 12, "original-pr", None))
        # A case keyed by a copy in a benchmark organization is read from the copy: the original
        # pull request may hold later revisions, which the benchmark's results do not describe.
        copied = {"url": "https://github.com/ai-code-review-evaluation/sentry-greptile/pull/2",
                  "original_url": "https://github.com/getsentry/sentry/pull/92393"}
        self.assertEqual(roster.locate(copied), ("ai-code-review-evaluation/sentry-greptile", 2, "benchmark-copy",
                                                 {"nwo": "getsentry/sentry", "pr_number": 92393}))
        assembled = {"url": "https://github.com/ai-code-review-evaluation/discourse-graphite/pull/9",
                     "original_url": "https://github.com/discourse/discourse/commit/ecfa17b5"}
        self.assertEqual(roster.locate(assembled), ("ai-code-review-evaluation/discourse-graphite", 9, "benchmark-copy", None))
        with self.assertRaises(ValueError):
            roster.locate({"url": None, "original_url": None})

    def test_the_freeze_holds_every_case_its_revisions_and_the_roster_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            first, last = fake_pull("octo/cat", 1), None
            other = Path(tmp, "dev roster.json")
            other.write_text(json.dumps({"cases": [
                {"nwo": "octo/cat", "pr_number": 1},
                {"repo": "https://github.com/Octo/Cat.git", "number": "9"},
                {"nwo": "someone/else", "pr_number": 5, "head": first["head"]},
                {"nwo": "nobody/nowhere", "pr_number": 7, "head": sha("another")},
                # Another pull request opened against the same base commit.
                {"nwo": "nobody/nowhere", "pr_number": 7, "base": first["base"]},
                # The original pull request of a case whose record is the benchmark's copy of it.
                {"nwo": "octo/cat", "pr_number": 50}]}))
            earlier = Path(tmp, "reviewbench-run")
            earlier.mkdir()
            (earlier / "manifest.json").write_text(json.dumps([{"nwo": "elsewhere/other", "pr_number": 1}]))
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [other, earlier / "manifest.json"], "regular", ["openai/gpt-5.2"])
            cases = json.loads((run_dir / "manifest.json").read_text())
            self.assertEqual([case["index"] for case in cases], list(range(50)))
            self.assertEqual(cases[0]["base"], first["base"])
            self.assertEqual(cases[0]["repo"], "https://github.com/octo/cat")
            self.assertEqual(cases[0]["title"], "PR 1")
            self.assertEqual({case["revision_source"] for case in cases}, {"original-pr", "benchmark-copy"})
            self.assertEqual(freeze["revision_sources"], {"benchmark-copy": 2, "original-pr": 48})
            # The benchmark's copies of two cases hold what their records hold.
            self.assertEqual(freeze["records_checked_against_copies"], 2)
            # A copied case is read from the copy, and names the original pull request for the overlap check.
            self.assertEqual((cases[48]["nwo"], cases[48]["original"]), ("ai-code-review-evaluation/octo-cat__pr1__20260101",
                                                                        {"nwo": "octo/cat", "pr_number": 50}))
            self.assertIsNone(cases[0]["original"])
            self.assertEqual((freeze["cases"], freeze["golden_comments"], freeze["tier"]), (50, 173, "regular"))
            self.assertEqual(freeze["judges"], ["openai/gpt-5.2"])
            self.assertEqual(freeze["manifest_sha256"], sha((run_dir / "manifest.json").read_text()))
            self.assertEqual(freeze["benchmark_sha256"]["offline/results/benchmark_data.json"],
                             hashlib.sha256((martian / "offline/results/benchmark_data.json").read_bytes()).hexdigest())
            # A review reads the manifest alone; the golden links sit in their own file.
            self.assertEqual(set(cases[0]), {"nwo", "pr_number", "revision_source", "original", "title", "body", "base", "head", "index",
                                            "repo"})
            golden = json.loads((run_dir / "golden.json").read_text())
            self.assertEqual(set(published), {row["golden_url"] for row in golden})
            self.assertEqual([row["index"] for row in golden], list(range(50)))
            self.assertEqual(freeze["golden_sha256"], sha((run_dir / "golden.json").read_text()))
            overlap = json.loads((run_dir / "overlap.json").read_text())
            # By repository and number, by head commit under another number, by a commit under the same PR, and by
            # the original pull request of a copied case; not by a base commit another pull request was opened against.
            self.assertEqual([(row["index"], row["roster"], row["how"]) for row in overlap["overlapping"]],
                             [(0, "dev roster.json", "repository and PR number"), (0, "dev roster.json", "commit"),
                              (8, "dev roster.json", "repository and PR number"), (48, "dev roster.json", "repository and PR number")])
            # Cases 0, 8 and 48 touched the development roster; the other 47 did not.
            self.assertEqual(overlap["overlap_free"], [index for index in range(50) if index not in (0, 8, 48)])
            self.assertEqual(overlap["rosters"], [{"name": "dev roster.json", "sha256": sha(other.read_text()), "cases": 6},
                                                 {"name": "reviewbench-run/manifest.json", "cases": 1,
                                                  "sha256": sha((earlier / "manifest.json").read_text())}])
            self.assertEqual((freeze["rosters_checked"], freeze["overlapping_cases"]), (2, 3))
            # The overlap check is frozen with the roster: the overlap-free score is taken over what it leaves.
            self.assertEqual(freeze["overlap_sha256"], sha((run_dir / "overlap.json").read_text()))

    def test_the_freeze_holds_the_tier_and_the_prompt_limit_the_run_was_made_for(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-opus-4-5"}))
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [], "mid", ["openai/gpt-5.2"], 40000)
            self.assertEqual((freeze["tier"], freeze["max_input_tokens"]), ("mid", 40000))
            self.assertEqual(freeze["reviewer"], {"provider": "claude", "model": "claude-opus-4-5"})
            # A run that froze no limit leaves each review to the pinned package's own.
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [], "regular", ["openai/gpt-5.2"])
            self.assertEqual((freeze["tier"], freeze["max_input_tokens"]), ("regular", None))

    def test_a_record_that_differs_from_the_benchmark_s_copies_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            def moved(nwo, number):
                held = github(nwo, number)
                # The record of case 1 was pushed to after the benchmark copied it.
                return dict(held, head=sha("a later push")) if (nwo, number) == ("octo/cat", 1) else held
            with patch.object(roster, "pull", moved), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(stopped.exception.code,
                             "octo/cat#1, the benchmark's record of a case, holds " + sha("a later push")[:8] + " now, and its "
                             "published reviews were made on a copy holding " + sha("head octo/cat 1")[:8] + ": "
                             "https://github.com/code-review-benchmark/octo-cat__augment__PR1__20260101/pull/1. "
                             "The revisions its golden comments describe cannot be told from these.")
            self.assertFalse((run_dir / "manifest.json").exists())
            # Two judges whose IDs differ only in a slash and an underscore share a folder: refused
            # at the freeze, before anything is read.
            with patch.object(roster, "pull", github), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", ["a/b", "a_b"])
            self.assertEqual(stopped.exception.code, "judges share a results folder, so would share saved judgments: a/b and a_b")
            self.assertEqual(roster.judge_names(["openai/gpt-5.2", "anthropic/claude-opus-4-5-20251101"]),
                             ["openai_gpt-5.2", "anthropic_claude-opus-4-5-20251101"])
            # A case was copied more than once, for the tools the benchmark published. A record is
            # checked against its earliest copy and its latest one: one that agrees with the first
            # and not with the second changed between them.
            for copy in (COPIES[0][0], COPIES[1][0]):
                def one_copy_moved(nwo, number, copy=copy):
                    held = github(nwo, number)
                    # A copy is named to GitHub in lower case, as its repository is.
                    return dict(held, head=sha("a later push")) if f"https://github.com/{nwo}/pull/{number}" == copy.lower() else held
                with self.subTest(copy=copy), patch.object(roster, "pull", one_copy_moved), self.assertRaises(SystemExit) as stopped:
                    roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
                self.assertIn(f"a copy holding {sha('a later push')[:8]}: {copy}. The revisions", stopped.exception.code)

    def test_another_benchmark_is_refused(self):
        for change in ("case", "golden"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
                run_dir.mkdir()
                benchmark(martian)
                path = martian / "offline/golden_comments/two.json"
                entries = json.loads(path.read_text())
                if change == "case":
                    entries[0]["comments"].append({"comment": "one more", "category": "bug"})
                else:
                    entries.clear()
                path.write_text(json.dumps(entries))
                with patch.object(roster, "pull", github), self.assertRaises(SystemExit):
                    roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))

    def test_a_roster_of_another_shape_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "roster.json")
            for content in ({"roster": []}, {"cases": [1]}, [1]):
                path.write_text(json.dumps(content))
                with self.subTest(content=content), self.assertRaises(SystemExit):
                    roster.roster_cases(path)
            path.write_text(json.dumps([{"nwo": "octo/cat", "pr_number": 1}]))
            self.assertEqual(roster.roster_cases(path), [{"nwo": "octo/cat", "pr_number": 1}])


    def test_the_roster_asks_github_com_by_name(self):
        calls = []
        def gh(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}))
        # Whatever GH_HOST names: each review fetches its case from github.com, so its revisions and
        # description are read from there.
        with patch.dict(os.environ, {"GH_HOST": "github.example.com"}), patch.object(roster.subprocess, "run", gh):
            self.assertEqual(roster.pull("octo/cat", 1)["head"], "b" * 40)
        self.assertEqual(calls, [["gh", "api", "--hostname", "github.com", "repos/octo/cat/pulls/1"]])


def reviewed(run_dir, key, findings, agent, state="reviewed", tier="regular"):
    report = {"state": state, "findings": findings, "benchmark": {
        "model": "claude-sonnet-5-5", "requested_tier": tier, "assay_commit": COMMIT, "assay_tag": None}}
    review_output.record_review(run_dir / tier, key, report, {"repo": "r", "base": "b", "head": "h", "pr_number": 1}, agent)
    return report


def record_of(run_dir, freeze, tool, data_path):
    """The record of an export of data written by hand, bound to its run as export.py binds one: the
    run's frozen digests and names, and a digest of the reviews it read. Its counts are for the test
    that writes it to add."""
    return ({"tool": tool, "data_sha256": sha(data_path.read_text())}
            | {name: freeze[name] for name in ("manifest_sha256", "golden_sha256", "benchmark_sha256",
                                               "tier", "max_input_tokens", "assay_commit")}
            | {"reviews_sha256": export.reviews_digest(run_dir, freeze["tier"])})


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name, "run")
        self.run.mkdir()
        (self.run / "assay-pin.json").write_text(json.dumps(PIN))
        self.manifest = [{"index": index, "nwo": "octo/cat", "pr_number": number, "head": sha(f"head {number}"),
                          "revision_source": "original-pr"} for index, number in enumerate((4, 9))]
        (self.run / "manifest.json").write_text(json.dumps(self.manifest))
        (self.run / "golden.json").write_text(json.dumps(
            [{"index": case["index"], "golden_url": f"https://github.com/octo/cat/pull/{number}", "az_comment": None}
             for case, number in zip(self.manifest, (4, 9))]))
        self.golden = export.golden_urls(self.run)
        self.urls = list(self.golden.values())
        self.published = {url: {"pr_title": "T", "original_url": None, "source_repo": "cat",
                                "golden_comments": [{"comment": "golden"}], "golden_source_file": "one.json",
                                "az_comment": None, "reviews": [{"tool": "other", "review_comments": []}]} for url in self.urls}
        self.agent = "assay-regular-claude-sonnet-5-5"
        self.key = export.key_of(self.manifest[0])
        (self.run / "overlap.json").write_text(json.dumps({"rosters": [], "overlapping": [], "overlap_free": [0, 1]}) + "\n")
        (self.run / "freeze.json").write_text(json.dumps({
            "tier": "regular", "reviewer": {"model": "claude-sonnet-5-5"}, "benchmark_sha256": {}, "judges": ["openai/gpt-5.2"],
            "assay_commit": COMMIT,
            "manifest_sha256": sha((self.run / "manifest.json").read_text()), "golden_sha256": sha((self.run / "golden.json").read_text()),
            "overlap_sha256": sha((self.run / "overlap.json").read_text())}))
        (self.run / "martian/offline/results").mkdir(parents=True)
        (self.run / "martian/offline/results/benchmark_data.json").write_text(json.dumps(self.published))

    def test_each_finding_is_one_comment_of_the_run_s_own_tool(self):
        findings = [{"path": "src/a.py", "line": 3, "end_line": 4, "title": "Null dereference", "message": "x is None here."},
                    {"path": "src/b.py", "line": 9, "end_line": 9, "title": "Race", "message": "Two writers."}]
        reviewed(self.run, self.key, findings, self.agent)
        reviewed(self.run, export.key_of(self.manifest[1]), [], self.agent)
        tool, data, states = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        self.assertEqual(tool, "assay-regular-claude-sonnet-5-5")
        entry = data[self.urls[0]]
        self.assertEqual(entry["golden_comments"], [{"comment": "golden"}])
        self.assertEqual(entry["reviews"], [{"tool": tool, "repo_name": "octo/cat", "pr_url": "https://github.com/octo/cat/pull/4",
                                             "review_comments": [
                                                 {"path": "src/a.py", "line": 3, "body": "Null dereference. x is None here."},
                                                 {"path": "src/b.py", "line": 9, "body": "Race. Two writers."}]}])
        self.assertEqual([row["comments"] for row in states.values()], [2, 0])
        self.assertEqual([row["state"] for row in states.values()], ["reviewed", "reviewed"])
        # A review the tier could not take is still a published, scoreable review.
        self.assertEqual(export.tool_name("assay-max-gpt-6.2-sol"), "assay-max-gpt-6-2-sol")

    def test_a_case_without_a_review_is_refused_unless_the_run_is_declared_partial(self):
        with self.assertRaisesRegex(ValueError, "2 cases have no published review"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        reviewed(self.run, export.key_of(self.manifest[1]), [], self.agent)
        with self.assertRaisesRegex(ValueError, "1 cases have no published review"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        reviewed(self.run, self.key, [], self.agent)
        tool, data, states = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", complete=False)
        self.assertEqual(data[self.urls[1]]["reviews"], [
            {"tool": tool, "repo_name": "octo/cat", "pr_url": "https://github.com/octo/cat/pull/9", "review_comments": []}])
        with self.assertRaises(KeyError):
            # A case whose golden entry the benchmark does not publish cannot be exported.
            export.benchmark_data(self.run, {self.urls[0]: self.published[self.urls[0]]}, self.golden, "regular", "claude-sonnet-5-5")

    def test_the_command_refuses_an_unfinished_run_unless_it_is_declared_partial(self):
        for extra, refused in (([], True), (["--allow-incomplete"], False)):
            with self.subTest(extra=extra), patch.object(sys, "argv", ["export.py", str(self.run), *extra]), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                if refused:
                    # The exit status carries the reason; nothing is written.
                    with self.assertRaises(SystemExit) as stopped:
                        export.main()
                    self.assertIn("2 cases have no published review", stopped.exception.code)
                    self.assertEqual(out.getvalue(), "")
                else:
                    export.main()
            self.assertEqual((self.run / "export.json").exists(), not refused)
        report = json.loads((self.run / "export.json").read_text())
        self.assertEqual((report["reviewed"], report["without_review"]), (0, sorted(export.key_of(case) for case in self.manifest)))
        # What the export was made from, as it was verified to be: the scorer refuses any other.
        freeze = json.loads((self.run / "freeze.json").read_text())
        self.assertEqual({name: report[name] for name in ("manifest_sha256", "golden_sha256", "benchmark_sha256")},
                         {name: freeze[name] for name in ("manifest_sha256", "golden_sha256", "benchmark_sha256")})
        # And a digest of the data it wrote: the scorer refuses data that differs from it.
        self.assertEqual(report["data_sha256"],
                         hashlib.sha256((self.run / "scoring/results/benchmark_data.json").read_bytes()).hexdigest())
        self.assertEqual(json.loads((self.run / "scoring/results/benchmark_data.json").read_text())[self.urls[0]]["reviews"], [
            {"tool": "assay-regular-claude-sonnet-5-5", "repo_name": "octo/cat", "pr_url": "https://github.com/octo/cat/pull/4",
             "review_comments": []}])

    def test_links_changed_before_an_export_are_refused_before_anything_is_read(self):
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 3, "title": "Null", "message": "x is None."}], self.agent)
        reviewed(self.run, export.key_of(self.manifest[1]), [], self.agent)
        links = json.loads((self.run / "golden.json").read_text())
        # Two links swapped while the run is exported, to be restored before the scorer looked.
        (self.run / "golden.json").write_text(json.dumps([links[1], links[0]]))
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as stopped:
            export.main()
        self.assertEqual(stopped.exception.code, "cannot export this run: the golden links differ from the freeze")
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((self.run / "scoring").exists())
        (self.run / "golden.json").write_text(json.dumps(links))
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        data = json.loads((self.run / "scoring/results/benchmark_data.json").read_text())
        # Each review sits under its own case's golden entry.
        self.assertEqual([len(data[url]["reviews"][0]["review_comments"]) for url in self.urls], [1, 0])

    def test_an_export_cut_short_leaves_a_record_that_is_not_scored_with_the_new_data(self):
        reviewed(self.run, self.key, [], self.agent)
        with patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        data, record = self.run / "scoring/results/benchmark_data.json", self.run / "export.json"
        self.assertEqual((json.loads(record.read_text())["reviewed"], json.loads(record.read_text())["comments"]), (1, 0))
        # The run gains its second review. The export made again replaces the data, and is cut short
        # before it writes its record again.
        reviewed(self.run, export.key_of(self.manifest[1]),
                  [{"path": "src/b.py", "line": 9, "title": "Race", "message": "Two writers."}], self.agent)
        exported, _, _ = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        data.write_text(json.dumps(exported, indent=2) + "\n")
        self.assertEqual(json.loads(record.read_text())["reviewed"], 1)
        # The record's counts are of the export before, so the new data is not scored with them.
        with patch.object(sys, "argv", ["score.py", str(self.run), "--rescore"]), contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as stopped:
            score.main()
        self.assertEqual(stopped.exception.code, "the export's data is not the data its record was made with, as after an "
                                                 "export cut short; run export.py again")
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((self.run / "results.json").exists())
        # The export run again binds its record to the data.
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        report = json.loads(record.read_text())
        self.assertEqual((report["reviewed"], report["comments"]), (2, 1))
        self.assertEqual(report["data_sha256"], hashlib.sha256(data.read_bytes()).hexdigest())
        self.assertEqual((report["tier"], report["max_input_tokens"]), ("regular", None))

    def test_an_export_is_bound_to_the_run_it_was_made_in(self):
        # Two runs of one configuration: the same roster, golden links, benchmark, reviewer, tier and limit.
        other = Path(self.tmp.name, "other")
        shutil.copytree(self.run, other)
        second = export.key_of(self.manifest[1])
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 3, "title": "Null", "message": "x is None."}], self.agent)
        reviewed(self.run, second, [], self.agent)
        reviewed(other, self.key, [{"path": "src/a.py", "line": 3, "title": "Race", "message": "Two writers."}], self.agent)
        reviewed(other, second, [], self.agent)
        for run in (self.run, other):
            with patch.object(sys, "argv", ["export.py", str(run)]), contextlib.redirect_stdout(io.StringIO()):
                export.main()
        freeze = score.check_freeze(self.run, self.run / "martian")
        record_path, data = self.run / "export.json", self.run / "scoring/results/benchmark_data.json"
        record = json.loads(record_path.read_text())
        # The export names the tool, the tier, the prompt limit and the Assay revision of the run it was
        # made in, as the run froze them, and holds a digest of the reviews it read.
        self.assertEqual((record["tool"], record["tier"], record["max_input_tokens"], record["assay_commit"]),
                         (self.agent, "regular", None, COMMIT))
        self.assertEqual(record["reviews_sha256"], export.reviews_digest(self.run, "regular"))
        self.assertEqual(score.checked_export(self.run, freeze)[0][self.urls[0]]["reviews"][0]["review_comments"][0]["body"],
                         "Null. x is None.")
        # Another reviewer's, tier's or limit's export, copied in with its data, passes the checks against the
        # roster, the golden links and the benchmark, which every run of a configuration shares.
        unfrozen = "the export was made for another tool, tier, prompt limit or Assay revision than this run froze; run export.py again"
        for name, value in (("tool", "assay-mid-claude-sonnet-5-5"), ("tier", "mid"), ("max_input_tokens", 40000),
                            ("assay_commit", "0" * 40)):
            record_path.write_text(json.dumps(dict(record, **{name: value})))
            with self.subTest(name=name), self.assertRaises(SystemExit) as stopped:
                score.checked_export(self.run, freeze)
            self.assertEqual(stopped.exception.code, unfrozen)
        record_path.write_text(json.dumps(record))
        # Another run of the same configuration names the same four, and its reviews are its own: its export,
        # copied in with its data, passes every check above and is refused by the digest of the reviews.
        foreign = ("the export was not made from this run's reviews as they stand, as one copied in from another run "
                   "or made before the run's last review; run export.py again")
        own = (record_path.read_text(), data.read_text())
        for path in (record_path, data):
            shutil.copy(other / path.relative_to(self.run), path)
        with self.assertRaises(SystemExit) as stopped:
            score.checked_export(self.run, freeze)
        self.assertEqual(stopped.exception.code, foreign)
        # An export made before the run's last review is refused as that is, until the run is exported again.
        record_path.write_text(own[0])
        data.write_text(own[1])
        reviewed(self.run, second, [{"path": "src/b.py", "line": 9, "title": "Race", "message": "Two writers."}], self.agent)
        with self.assertRaises(SystemExit) as stopped:
            score.checked_export(self.run, freeze)
        self.assertEqual(stopped.exception.code, foreign)
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        self.assertEqual(len(score.checked_export(self.run, freeze)[0][self.urls[1]]["reviews"][0]["review_comments"]), 1)
        # And one from before the digest was recorded.
        record = json.loads(record_path.read_text())
        record_path.write_text(json.dumps({name: value for name, value in record.items() if name != "reviews_sha256"}))
        with self.assertRaises(SystemExit) as stopped:
            score.checked_export(self.run, freeze)
        self.assertEqual(stopped.exception.code, foreign)
        record_path.write_text(json.dumps(record))
        score.checked_export(self.run, freeze)

    def test_an_export_of_a_run_on_another_tier_is_bound_to_it_as_its_own(self):
        mid = Path(self.tmp.name, "mid")
        shutil.copytree(self.run, mid)
        (mid / "freeze.json").write_text(json.dumps(dict(json.loads((mid / "freeze.json").read_text()), tier="mid")))
        second = export.key_of(self.manifest[1])
        reviewed(mid, self.key, [{"path": "src/a.py", "line": 3, "title": "Null", "message": "x is None."}], "assay-mid-claude-sonnet-5-5", tier="mid")
        reviewed(mid, second, [], "assay-mid-claude-sonnet-5-5", tier="mid")
        with patch.object(sys, "argv", ["export.py", str(mid)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        # The tool is the one the run's reviews were published under, the tier's and the model's.
        record = json.loads((mid / "export.json").read_text())
        self.assertEqual((record["tool"], record["tier"]), ("assay-mid-claude-sonnet-5-5", "mid"))
        self.assertEqual(record["reviews_sha256"], export.reviews_digest(mid, "mid"))
        data, tool, _ = score.checked_export(mid, score.check_freeze(mid, mid / "martian"))
        self.assertEqual(tool, "assay-mid-claude-sonnet-5-5")
        # Copied into the regular-tier run, it is refused there: another tier's reviews.
        shutil.copy(mid / "export.json", self.run / "export.json")
        shutil.copytree(mid / "scoring/results", self.run / "scoring/results")
        freeze = score.check_freeze(self.run, self.run / "martian")
        with self.assertRaises(SystemExit) as stopped:
            score.checked_export(self.run, freeze)
        self.assertEqual(stopped.exception.code,
                         "the export was made for another tool, tier, prompt limit or Assay revision than this run froze; run export.py again")

    def test_findings_that_differ_from_their_receipt_are_refused(self):
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 3, "title": "Null", "message": "x is None."}], self.agent)
        path = self.run / "regular/findings" / (self.key + ".json")
        for rewrite in ("message", "agent", "receipt"):
            candidate = json.loads(path.read_text())
            if rewrite == "message":
                candidate["findings"][0]["message"] = "Edited. Never found."
            elif rewrite == "agent":
                candidate["agent"] = "assay-regular-gpt-6.2-sol"
            else:
                candidate["receipt_sha256"] = "0" * 64
            path.write_text(json.dumps(candidate))
            with self.subTest(rewrite=rewrite), self.assertRaises(ValueError):
                export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")


class Scoring(unittest.TestCase):
    def test_findings_go_to_the_judge_as_written(self):
        data = {"u1": {"reviews": [{"tool": "t", "review_comments": [{"path": "a", "line": 1, "body": "First."}]},
                                   {"tool": "other", "review_comments": [{"body": "Not ours."}]}]},
                "u2": {"reviews": [{"tool": "t", "review_comments": []}]}}
        self.assertEqual(score.candidates(data, "t"), {
            "u1": {"t": [{"text": "First.", "path": "a", "line": 1, "source": "direct"}]}, "u2": {"t": []}})

    def test_profiles_are_scored_per_judge_with_the_doubted_cases_named(self):
        class Scorer:
            calls = []

            def score_tools(self, evaluations, categories, profile, beta):
                self.calls.append((profile, beta, sorted(evaluations)))
                rows = [evaluations[url]["t"] for url in evaluations if not evaluations[url]["t"].get("skipped")]
                tp, fp, fn = (sum(row.get(name, 0) for row in rows) for name in ("tp", "fp", "fn"))
                return {"t": {"tp": tp, "fp": fp, "fn": fn, "precision": tp / (tp + fp), "recall": tp / (tp + fn),
                              "f1": profile}, "other": {}}
        evaluations = {"u1": {"t": {"tp": 1, "fp": 1, "fn": 2, "errors_count": 0}},
                       "u2": {"t": {"tp": 0, "fp": 3, "fn": 4, "errors_count": 2}},
                       "u3": {"t": {"skipped": True}}, "u4": {"other": {}}}
        summary = score.summarise(evaluations, Scorer(), {}, "t", ["u1", "u2", "u3", "u4", "u5"])
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["unjudged"], 3)
        self.assertEqual(summary["with_judge_errors"], ["u2"])
        self.assertEqual(summary["profiles"]["core"], {"tp": 1, "fp": 4, "fn": 6, "precision": 0.2, "recall": 1 / 7, "f1": "core"})
        # A skipped review reaches the scorer, which leaves it out itself.
        self.assertEqual(Scorer.calls[0], ("strict", 1.0, ["u1", "u2", "u3"]))

    def test_the_judge_gets_the_key_and_address_from_the_environment_only(self):
        with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1", "GH_TOKEN": "forge",
                                     "HOME": "/Users/operator", "PATH": "/bin"}, clear=True):
            env = score.judge_env("anthropic/claude-sonnet-4-5-20250929")
            os.environ.pop("MARTIAN_BASE_URL")
            with self.assertRaises(SystemExit):
                score.judge_env("anthropic/claude-sonnet-4-5-20250929")
        self.assertEqual({name: env[name] for name in ("PATH", "HOME", "MARTIAN_API_KEY", "MARTIAN_BASE_URL", "MARTIAN_MODEL", "PYTHONNOUSERSITE")},
                         {"PATH": "/bin", "HOME": "/Users/operator", "MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1",
                          "MARTIAN_MODEL": "anthropic/claude-sonnet-4-5-20250929", "PYTHONNOUSERSITE": "1"})
        # No forge token reaches a judge process.
        self.assertNotIn("GH_TOKEN", env)
        # Whatever else the host has in its environment, among them a forge token.
        self.assertEqual(set(env) - {"MARTIAN_API_KEY", "MARTIAN_BASE_URL", "MARTIAN_MODEL", "PYTHONNOUSERSITE"}, {"PATH", "HOME"})

    def test_a_judge_s_saved_judgments_belong_to_the_endpoint_they_came_from(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "openai_gpt-5.2")
            folder.mkdir()
            # Nothing saved: no endpoint has to agree.
            self.assertIsNone(score.check_endpoint(folder, "openai/gpt-5.2", "https://one.invalid/v1"))
            (folder / "evaluations.json").write_text("{}")
            with self.assertRaises(SystemExit) as stopped:
                score.check_endpoint(folder, "openai/gpt-5.2", "https://one.invalid/v1")
            self.assertIn("openai/gpt-5.2 judged part of this run before its endpoint was recorded", stopped.exception.code)
            (folder / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": "https://one.invalid/v1"}))
            self.assertIsNone(score.check_endpoint(folder, "openai/gpt-5.2", "https://one.invalid/v1"))
            with self.assertRaises(SystemExit) as stopped:
                score.check_endpoint(folder, "openai/gpt-5.2", "https://two.invalid/v1")
            self.assertIn("through https://one.invalid/v1, and MARTIAN_BASE_URL now names https://two.invalid/v1", stopped.exception.code)
            # Saved output is what either step left. With the judgments gone and only the groups the first
            # step saved, a call through another endpoint is refused as before.
            (folder / "evaluations.json").unlink()
            (folder / "dedup_groups.json").write_text("{}")
            self.assertIsNone(score.check_endpoint(folder, "openai/gpt-5.2", "https://one.invalid/v1"))
            with self.assertRaises(SystemExit) as stopped:
                score.check_endpoint(folder, "openai/gpt-5.2", "https://two.invalid/v1")
            self.assertIn("through https://one.invalid/v1, and MARTIAN_BASE_URL now names https://two.invalid/v1", stopped.exception.code)
            (folder / "evaluations.json").write_text("{}")
            # The model is bound too: another model's record is not this one's.
            (folder / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.1", "base_url": "https://one.invalid/v1"}))
            with self.assertRaises(SystemExit) as stopped:
                score.check_endpoint(folder, "openai/gpt-5.2", "https://one.invalid/v1")
            self.assertEqual(stopped.exception.code, "openai/gpt-5.1 judged part of this run through https://one.invalid/v1, and this "
                             "judge is now openai/gpt-5.2. The saved judgments are not mixed with a call to another model: remove "
                             f"{folder} to judge every case again with it.")

    def test_a_judge_call_records_its_endpoint_before_its_first_step_runs(self):
        # A step that is interrupted after it saved a judgment leaves the endpoint that judgment
        # came from, so the folder is never one judged before its endpoint was recorded.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            (run_dir / "scoring/results").mkdir(parents=True)
            (martian / "offline/golden_comments").mkdir(parents=True)
            (run_dir / "export.json").write_text("{}")
            (run_dir / "scoring/results/benchmark_data.json").write_text("{}")
            recorded = []
            def steps(command, **options):
                folder = Path(options["cwd"]).resolve() / "results/openai_gpt-5.2"
                recorded.append((folder / "judge.json").exists())
                (folder / "evaluations.json").write_text("{}")
                (folder / "dedup_groups.json").write_text("{}")
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
            self.assertEqual(recorded, [True, True])
            self.assertEqual(json.loads((run_dir / "scoring/results/openai_gpt-5.2/judge.json").read_text()),
                             {"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"})

    def test_a_call_that_stopped_after_its_first_step_is_not_resumed_through_another_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            (run_dir / "scoring/results").mkdir(parents=True)
            (martian / "offline/golden_comments").mkdir(parents=True)
            (run_dir / "export.json").write_text("{}")
            (run_dir / "scoring/results/benchmark_data.json").write_text("{}")
            folder = run_dir / "scoring/results/openai_gpt-5.2"
            folder.mkdir()
            # The first step of a call through one endpoint saved its groups; the second never ran.
            (folder / "dedup_groups.json").write_text("{}")
            (folder / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": "https://one.invalid/v1"}))
            seen = []
            def steps(command, **options):
                seen.append(command[2])
                (folder / "evaluations.json").write_text("{}")
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://two.invalid/v1"}), \
                    self.assertRaises(SystemExit) as stopped:
                score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
            self.assertEqual(seen, [])
            self.assertIn("through https://one.invalid/v1, and MARTIAN_BASE_URL now names https://two.invalid/v1", stopped.exception.code)
            self.assertEqual(json.loads((folder / "judge.json").read_text()),
                             {"model": "openai/gpt-5.2", "base_url": "https://one.invalid/v1"})
            # Through the endpoint the groups came from, the call goes on from them.
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://one.invalid/v1"}):
                score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
            self.assertEqual([step.rsplit(".", 1)[-1] for step in seen], ["step2_5_dedup_candidates", "step3_judge_comments"])

    def test_one_command_at_a_time_scores_a_judge(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            (run_dir / "scoring/results").mkdir(parents=True)
            (martian / "offline/golden_comments").mkdir(parents=True)
            (run_dir / "export.json").write_text("{}")
            (run_dir / "scoring/results/benchmark_data.json").write_text("{}")
            folder = run_dir / "scoring/results/openai_gpt-5.2"
            folder.mkdir()
            # A scoring command already at work on this judge: it holds the lock the judge call takes.
            holder = subprocess.Popen(
                [sys.executable, "-c", "import fcntl, sys, time\n"
                 "with open(sys.argv[1], 'a') as lock:\n"
                 "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
                 "    print('held', flush=True)\n"
                 "    time.sleep(20)\n", str(folder / "scoring.lock")], stdout=subprocess.PIPE, text=True)
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline().strip(), "held")
            seen = []
            def steps(command, **options):
                seen.append(options["env"]["MARTIAN_MODEL"])
                judged = Path(options["cwd"]).resolve() / "results" / options["env"]["MARTIAN_MODEL"].replace("/", "_")
                (judged / "evaluations.json").write_text("{}")
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                # A second command for the same judge is refused, before its endpoint is checked or
                # anything is written.
                with self.assertRaises(SystemExit) as stopped:
                    score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
                self.assertEqual(stopped.exception.code,
                                 "another command is scoring openai/gpt-5.2 in this run; wait for it to end and run this again.")
                self.assertEqual(seen, [])
                self.assertEqual(sorted(path.name for path in folder.iterdir()), ["scoring.lock"])
                # Another judge's folder is not held by it.
                score.judge(run_dir, martian, "anthropic/claude-sonnet-4-5-20250929", "assay-regular-claude-sonnet-5-5", {})
                self.assertEqual(seen, ["anthropic/claude-sonnet-4-5-20250929"] * 2)
            holder.kill()
            holder.wait()
            # The first ended: the same call goes on, and gives the lock up when it has.
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
            self.assertEqual(seen[-2:], ["openai/gpt-5.2"] * 2)
            self.assertEqual(json.loads((folder / "judge.json").read_text())["base_url"], "https://judge.invalid/v1")

    def test_a_changed_benchmark_or_roster_is_not_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "codex", "model": "gpt-6.2-sol"}))
            with patch.object(roster, "pull", github):
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(score.check_freeze(run_dir, martian)["cases"], 50)
            for path in (run_dir / "manifest.json", run_dir / "golden.json", run_dir / "overlap.json",
                         martian / "offline/analysis/score_profiles.py", martian / "offline/golden_comments/two.json"):
                before = path.read_text()
                path.write_text(before + " ")
                with self.subTest(path=path.name), self.assertRaises(ValueError):
                    score.check_freeze(run_dir, martian)
                path.write_text(before)
            # An overlap check from another run of the roster, as another run's copied in, a removed
            # one, and a freeze that records none are each refused by name.
            overlap, frozen = run_dir / "overlap.json", json.loads((run_dir / "freeze.json").read_text())
            before = overlap.read_text()
            for change in ("copied", "removed", "unrecorded"):
                if change == "copied":
                    overlap.write_text(json.dumps({"rosters": [], "overlapping": [], "overlap_free": list(range(50))}))
                elif change == "removed":
                    overlap.unlink()
                else:
                    overlap.write_text(before)
                    (run_dir / "freeze.json").write_text(json.dumps(
                        {name: value for name, value in frozen.items() if name != "overlap_sha256"}))
                with self.subTest(change=change), self.assertRaises(ValueError) as stopped:
                    score.check_freeze(run_dir, martian)
                self.assertEqual(str(stopped.exception), "the overlap check differs from the freeze")
            (run_dir / "freeze.json").write_text(json.dumps(frozen))
            self.assertEqual(score.check_freeze(run_dir, martian)["cases"], 50)


    def test_the_command_scores_saved_judgments_without_a_judge(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The scorer reads the benchmark checkout from where prepare.sh leaves it.
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # A development roster that names one case, so that the overlap-free subset is one.
            development = Path(tmp, "dev roster.json")
            development.write_text(json.dumps([{"nwo": "octo/cat", "pr_number": 1}]))
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [development], "regular", list(roster.JUDGES))
            urls = sorted(published)
            data = {url: {"reviews": [{"tool": "assay-regular-claude-sonnet-5-5", "review_comments": []}]} for url in published}
            out = run_dir / "scoring/results"
            out.mkdir(parents=True)
            (out / "benchmark_data.json").write_text(json.dumps(data))
            (run_dir / "export.json").write_text(json.dumps(
                {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}}
                | record_of(run_dir, freeze, "assay-regular-claude-sonnet-5-5", out / "benchmark_data.json")))
            for name in ("openai_gpt-5.2", "anthropic_claude-sonnet-4-5-20250929"):
                ours = run_dir / "scoring/results" / name
                theirs = martian / "offline/results" / name
                ours.mkdir()
                theirs.mkdir(parents=True)
                (ours / "evaluations.json").write_text(json.dumps({url: {"assay-regular-claude-sonnet-5-5": {"tp": 1, "fp": 1}}
                                                                   for url in urls[:2]}))
                (theirs / "evaluations.json").write_text(json.dumps({url: {"other": {"tp": 1, "fp": 0}} for url in urls[:1]}))
                # What the saved judgments were made for, and the groups the pipeline saved with them.
                (ours / "judged.json").write_text(json.dumps(score.candidate_digests(data, "assay-regular-claude-sonnet-5-5")))
                # The endpoint and the model each saved judgment came from.
                (ours / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"}
                                                            if name == "openai_gpt-5.2" else
                                                            {"model": "anthropic/claude-sonnet-4-5-20250929", "base_url": "https://judge.invalid/v1"}))
                (ours / "dedup_groups.json").write_text(json.dumps({url: {"assay-regular-claude-sonnet-5-5": [[0]]} for url in urls[:2]}))
            # One judge by name; the other frozen judges are reported as not scored.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                score.main()
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual([judge["scored"] for judge in results["judges"].values()], [True])
            only = results["judges"]["openai_gpt-5.2"]
            self.assertEqual((only["all_cases"]["cases"], only["all_cases"]["unjudged"]), (2, 48))
            self.assertEqual((only["all_cases"]["profiles"]["core"]["tp"], only["all_cases"]["profiles"]["core"]["fp"]), (2, 2))
            self.assertEqual(only["overlap_free"]["profiles"]["strict"]["f1"], 0.5)
            self.assertEqual(only["published_core"], {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}})
            # The one case the development roster names is left out of the subset.
            self.assertEqual((results["overlap_free_cases"], results["export"]["reviewed"]), (49, 50))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                score.main()
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual({name: judge["scored"] for judge, name in zip(results["judges"].values(), results["judges"])},
                             {"openai_gpt-5.2": True, "anthropic_claude-opus-4-5-20251101": False,
                              "anthropic_claude-sonnet-4-5-20250929": True})
            text = (run_dir / "results.md").read_text()
            self.assertIn("| openai_gpt-5.2 | 2 | core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", text)
            self.assertIn("| anthropic_claude-opus-4-5-20251101 | not scored | | | | | | | |", text)
            # From a relative run directory too: a judge's paths are built from an absolute one.
            tool = "assay-regular-claude-sonnet-5-5"
            first = run_dir / "scoring/results/openai_gpt-5.2"
            here = os.getcwd()
            os.chdir(tmp)
            try:
                with patch.object(sys, "argv", ["score.py", "run", "--rescore", "--judge", "openai/gpt-5.2"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    score.main()
                # The export gains a review: the saved judgment of that case was made for another.
                data[urls[0]]["reviews"][0]["review_comments"].append({"path": "a", "line": 1, "body": "Late."})
                (out / "benchmark_data.json").write_text(json.dumps(data))
                # A second export cut short after it replaced the data and before it wrote its record again
                # leaves the record of the export before: the new data is not scored with its counts.
                with patch.object(sys, "argv", ["score.py", "run", "--rescore", "--judge", "openai/gpt-5.2"]), \
                        self.assertRaises(SystemExit) as stopped:
                    score.main()
                self.assertIn("the export's data is not the data its record was made with", stopped.exception.code)
                # The export made again records the data it wrote.
                (run_dir / "export.json").write_text(json.dumps(dict(json.loads((run_dir / "export.json").read_text()),
                                                                       data_sha256=sha((out / "benchmark_data.json").read_text()))))
                with patch.object(sys, "argv", ["score.py", "run", "--rescore", "--judge", "openai/gpt-5.2"]), \
                        self.assertRaises(SystemExit) as stopped:
                    score.main()
                self.assertIn("openai/gpt-5.2 judged 1 of this export's cases as they were in another export", stopped.exception.code)
                seen = []
                def steps(command, **options):
                    seen.append((command[0], options["cwd"]))
                    if command[2].endswith("step3_judge_comments"):
                        # What a judge that resumes reports: a case it has saved is not judged again.
                        state = json.loads((first / "evaluations.json").read_text())
                        for url in urls:
                            row = state.get(url, {}).get(tool)
                            state[url] = {tool: dict(row, again=True) if row else {"tp": 1, "fp": 1}}
                        (first / "evaluations.json").write_text(json.dumps(state))
                with patch.object(score.subprocess, "run", steps), \
                        patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                    score.judge(Path("run"), Path("run/martian"), "openai/gpt-5.2", tool, data)
            finally:
                os.chdir(here)
            self.assertTrue(seen[0][0].startswith("/") and seen[0][1].is_absolute())
            # Saved judgments made through another endpoint are not added to: the same model ID at two
            # addresses may be two models, and one report would hold both.
            calls = len(seen)
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://other.invalid/v1"}), \
                    self.assertRaises(SystemExit) as stopped:
                score.judge(run_dir, martian, "openai/gpt-5.2", tool, data)
            self.assertEqual(len(seen), calls)
            self.assertIn("openai/gpt-5.2 judged part of this run through https://judge.invalid/v1, and MARTIAN_BASE_URL now names "
                          "https://other.invalid/v1", stopped.exception.code)
            self.assertIn("remove " + str(first.resolve()) + " to judge every case again", stopped.exception.code)
            state = json.loads((first / "evaluations.json").read_text())
            self.assertEqual((state[urls[0]][tool], state[urls[1]][tool]["again"]), ({"tp": 1, "fp": 1}, True))
            self.assertEqual(json.loads((first / "judge.json").read_text()),
                             {"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"})
            groups = json.loads((first / "dedup_groups.json").read_text())
            self.assertEqual((urls[0] in groups, urls[1] in groups), (False, True))
            judged = json.loads((first / "judged.json").read_text())
            self.assertEqual(judged, score.candidate_digests(data, tool))
            # A frozen judge the benchmark publishes no results for: scored, with no comparison.
            shutil.rmtree(martian / "offline/results/openai_gpt-5.2")
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual((results["judges"]["openai_gpt-5.2"]["scored"], results["judges"]["openai_gpt-5.2"]["published_core"]), (True, {}))
            self.assertIn("| openai_gpt-5.2 | 50 | core | 50 | 50 | 0 | 50.0% | 0.0% | 50.0% |", (run_dir / "results.md").read_text())
            self.assertIn("| openai_gpt-5.2 | 49 (overlap-free) | core | 49 | 49 | 0 | 50.0% | 0.0% | 50.0% |",
                          (run_dir / "results.md").read_text())
            # An export made from another roster, golden links or benchmark, as one copied in from
            # another run, is not scored.
            report = json.loads((run_dir / "export.json").read_text())
            for name in ("manifest_sha256", "golden_sha256", "benchmark_sha256"):
                (run_dir / "export.json").write_text(json.dumps(
                    dict(report, **{name: {} if name == "benchmark_sha256" else "0" * 64})))
                with self.subTest(name=name), patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                        self.assertRaises(SystemExit) as stopped:
                    score.main()
                self.assertIn("the export was not made from this run's frozen roster, golden links and benchmark", stopped.exception.code)
            (run_dir / "export.json").write_text(json.dumps(report))
            # An overlap check from another run of the roster, copied in to leave a case out of the subset.
            overlap = (run_dir / "overlap.json").read_text()
            (run_dir / "overlap.json").write_text(json.dumps({"rosters": [], "overlapping": [], "overlap_free": list(range(50))}))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), self.assertRaises(ValueError) as stopped:
                score.main()
            self.assertEqual(str(stopped.exception), "the overlap check differs from the freeze")
            self.assertEqual(json.loads((run_dir / "results.json").read_text())["overlap_free_cases"], 49)
            (run_dir / "overlap.json").write_text(overlap)
            # Two judges asked for by names that share a results folder: refused before anything is read.
            frozen = json.loads((run_dir / "freeze.json").read_text())
            (run_dir / "freeze.json").write_text(json.dumps(dict(frozen, judges=["a/b", "a_b"])))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertEqual(stopped.exception.code, "judges share a results folder, so would share saved judgments: a/b and a_b")
            (run_dir / "freeze.json").write_text(json.dumps(frozen))
            # A run that was never exported is refused by name.
            (run_dir / "export.json").unlink()
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertIn("no export", stopped.exception.code)

    @staticmethod
    def exported(tmp, judges=None, overlapping=None):
        """A run frozen for the default judges, exported and not yet judged, beside its benchmark
        checkout; a development roster names pull request `overlapping` of octo/cat where one is named."""
        run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
        run_dir.mkdir()
        published = benchmark(martian)
        (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
        (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
        development = []
        if overlapping is not None:
            development.append(Path(tmp, "development roster.json"))
            development[0].write_text(json.dumps([{"nwo": "octo/cat", "pr_number": overlapping}]))
        with patch.object(roster, "pull", github):
            freeze = roster.build(run_dir, martian, development, "regular", judges or list(roster.JUDGES))
        tool = "assay-regular-claude-sonnet-5-5"
        data = {url: {"reviews": [{"tool": tool, "review_comments": []}]} for url in published}
        out = run_dir / "scoring/results"
        out.mkdir(parents=True)
        (out / "benchmark_data.json").write_text(json.dumps(data))
        (run_dir / "export.json").write_text(json.dumps(
            {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}}
            | record_of(run_dir, freeze, tool, out / "benchmark_data.json")))
        return run_dir, martian, tool, data

    def test_our_judge_s_judgments_are_not_scored_as_an_endpoint_judge_s_of_the_same_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = "claude-sonnet-5-5"
            run_dir, martian, tool, data = self.exported(tmp, judges=[model])
            # A judge frozen by the model ID that is our own judge's, and a folder of that name as our
            # own judge leaves it: its judgments made for this export's candidates, its provider recorded.
            folder = run_dir / "scoring/results" / model
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in data}))
            (folder / "dedup_groups.json").write_text("{}")
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertEqual(stopped.exception.code, f"the folder {model} holds judgments that our own judge (Claude Code {model}) made, "
                             f"and no endpoint judge did. They are not reported as {model}'s through a gateway: score them with "
                             "own_judge.py --rescore.")
            self.assertFalse((run_dir / "results.json").exists())
            # Nor mixed with a call through a gateway, nor reported as that judge's.
            seen = []
            with patch.object(score.subprocess, "run", lambda *args, **options: seen.append(args)), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    self.assertRaises(SystemExit) as stopped:
                score.judge(run_dir, martian, model, tool, data)
            self.assertEqual(seen, [])
            self.assertIn(f"the folder {model} holds judgments that our own judge (Claude Code {model}) made, and no endpoint judge "
                          f"did. They are not mixed with a call to {model} through https://judge.invalid/v1, nor reported as that "
                          f"judge's: score them with own_judge.py, or remove {folder.resolve()} to judge every case again through this "
                          "endpoint.",
                          stopped.exception.code)
            # Our own judge's command scores them.
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            self.assertEqual(json.loads((run_dir / "own-results.json").read_text())["cases"], 50)

    def test_saved_judgments_are_not_rescored_as_another_model_s_or_as_no_endpoint_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp)
            folder = run_dir / "scoring/results/openai_gpt-5.2"
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in data}))
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.1", "base_url": "https://judge.invalid/v1"}))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertEqual(stopped.exception.code, "openai/gpt-5.1 judged part of this run through https://judge.invalid/v1, and this "
                             "judge is now openai/gpt-5.2. The saved judgments are not reported as another model's.")
            self.assertFalse((run_dir / "results.json").exists())
            # Judged before the endpoint was recorded: scored as no judge's.
            (folder / "judge.json").unlink()
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertEqual(stopped.exception.code, "openai/gpt-5.2 judged part of this run before its endpoint was recorded. Its saved "
                             "judgments are scored as no judge's: remove " + str(folder.resolve()) + " to judge every case again through it.")
            self.assertFalse((run_dir / "results.json").exists())

    def test_the_judge_and_the_report_hold_the_export_that_was_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp)
            judge = "openai/gpt-5.2"
            checked = score.checked_export
            found = []
            def replaced(run, freeze):
                found.append(checked(run, freeze))
                # An export published after the check replaces the data and the record.
                (run / "scoring/results/benchmark_data.json").write_text(json.dumps(
                    {url: {"reviews": [{"tool": tool, "review_comments": [{"path": "a", "line": 1, "body": "Later."}]}]} for url in data}))
                (run / "export.json").write_text(json.dumps(
                    {"cases": 50, "reviewed": 49, "comments": 50, "review_states": {"reviewed": 49}}))
                return found[-1]
            given = []
            def steps(command, **options):
                # What the judge puts to the pipeline at each of its steps.
                folder = Path(options["cwd"]).resolve() / "results" / judge.replace("/", "_")
                given.append(json.loads((folder / "candidates.json").read_text()))
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in data}))
            with patch.object(score, "checked_export", replaced), patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    patch.object(sys, "argv", ["score.py", str(run_dir), "--judge", judge]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            # The judge is given the data that passed the check, which holds no comments, and the report
            # counts the record that passed with it, though the export on disk says another thing by then.
            self.assertEqual(given, [score.candidates(found[0][0], tool)] * 2)
            self.assertEqual(given[0][next(iter(data))][tool], [])
            self.assertEqual(json.loads((run_dir / "scoring/results/openai_gpt-5.2/judged.json").read_text()),
                             score.candidate_digests(found[0][0], tool))
            self.assertEqual(json.loads((run_dir / "export.json").read_text())["reviewed"], 49)
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(results["export"], {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}})
            self.assertEqual((results["judges"]["openai_gpt-5.2"]["all_cases"]["cases"], results["judges"]["openai_gpt-5.2"]["all_cases"]["unjudged"]),
                             (50, 0))

    def test_the_scoring_directory_holds_the_benchmark_s_golden_comments_and_no_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian, run_dir = Path(tmp, "martian"), Path(tmp, "run")
            benchmark(martian)
            # Nothing there: the benchmark's files are written.
            score.copy_golden(martian, run_dir)
            copy = run_dir / "scoring/golden_comments"
            self.assertEqual(sorted(path.name for path in copy.iterdir()), ["one.json", "two.json"])
            self.assertEqual((copy / "one.json").read_bytes(), (martian / "offline/golden_comments/one.json").read_bytes())
            # A file of an earlier copy, under a benchmark file's name, is the benchmark's again.
            (copy / "one.json").write_text("[]")
            score.copy_golden(martian, run_dir)
            self.assertEqual((copy / "one.json").read_bytes(), (martian / "offline/golden_comments/one.json").read_bytes())
            # One the benchmark does not have is refused, as a file where the directory should be is.
            (copy / "earlier.json").write_text("[]")
            with self.assertRaises(SystemExit) as stopped:
                score.copy_golden(martian, run_dir)
            self.assertEqual(stopped.exception.code, "the run's scoring directory holds golden comment files that the pinned benchmark "
                             "does not, which would be judged and scored with its own: earlier.json. Remove "
                             f"{copy} and run this again to have it written from the benchmark.")
            (copy / "earlier.json").unlink()
            shutil.rmtree(copy)
            copy.write_text("[]")
            with self.assertRaises(SystemExit) as stopped:
                score.copy_golden(martian, run_dir)
            self.assertIn("is not a directory", stopped.exception.code)

    def test_the_judges_refuse_a_scoring_directory_holding_another_s_golden_comments_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            args = argparse.Namespace(concurrency=2, timeout=5)
            # A golden file an earlier scoring left, of another benchmark's.
            stale = run_dir / "scoring/golden_comments/earlier.json"
            stale.parent.mkdir(parents=True)
            stale.write_text("[]")
            seen = []
            judges = (lambda: score.judge(run_dir, martian, "openai/gpt-5.2", tool, data),
                      lambda: own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data, args))
            for judge in judges:
                with patch.object(score.subprocess, "run", lambda *a, **k: seen.append(a)), \
                        patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                        self.assertRaises(SystemExit) as stopped:
                    judge()
                self.assertIn("golden comment files that the pinned benchmark does not, which would be judged and scored with its "
                              "own: earlier.json", stopped.exception.code)
            self.assertEqual(seen, [])
            self.assertEqual(sorted(f"{path.parent.name}/{path.name}" for path in (run_dir / "scoring/results").glob("*/*")),
                             ["claude-sonnet-5-5/scoring.lock", "openai_gpt-5.2/scoring.lock"])
            stale.unlink()
            # Gone: the benchmark's files are there before the pipeline's steps run, over a file an earlier
            # copy left under one of their names.
            (stale.parent / "one.json").write_text("[]")
            read = []
            def steps(command, **options):
                folder = Path(options["cwd"]).resolve() / "results/openai_gpt-5.2"
                read.append((Path(options["cwd"]) / "golden_comments/one.json").read_text())
                (folder / "evaluations.json").write_text("{}")
            with patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                score.judge(run_dir, martian, "openai/gpt-5.2", tool, data)
            self.assertEqual(read, [(martian / "offline/golden_comments/one.json").read_text()] * 2)
            self.assertEqual(sorted(path.name for path in stale.parent.iterdir()), ["one.json", "two.json"])

    def test_the_reports_take_their_categories_from_the_pinned_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp)
            model = "claude-sonnet-5-5"
            folder = run_dir / "scoring/results" / model
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in data}))
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
            # A scoring directory holding a golden file of another's, with another category for a golden comment.
            (run_dir / "scoring/golden_comments").mkdir()
            (run_dir / "scoring/golden_comments/one.json").write_text(json.dumps([{"comments": [{"comment": "issue 1.0", "category": "style"}]}]))
            read = []
            load_scorer = score.load_scorer
            def loading(path):
                module = load_scorer(path)
                original = module._load_golden_categories
                def recording(results_dir):
                    read.append(results_dir)
                    return original(results_dir)
                module._load_golden_categories = recording
                return module
            with patch.object(own_judge, "load_scorer", loading), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            with patch.object(score, "load_scorer", loading):
                results = score.results_for(run_dir, martian, tool, [model], score.checked_export(run_dir, score.check_freeze(run_dir, martian))[2])
            self.assertEqual(read, [martian.resolve() / "offline/results", martian / "offline/results"])
            self.assertEqual((results["judges"][model]["all_cases"]["cases"], results["overlap_free_cases"]), (50, 50))

    def test_our_judge_scores_saved_judgments_and_refuses_another_model_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            urls = sorted(published)
            tool = "assay-regular-claude-sonnet-5-5"
            data = {url: {"reviews": [{"tool": tool, "review_comments": []}]} for url in published}
            out = run_dir / "scoring/results"
            out.mkdir(parents=True)
            (out / "benchmark_data.json").write_text(json.dumps(data))
            (run_dir / "export.json").write_text(json.dumps(
                {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}}
                | record_of(run_dir, freeze, tool, out / "benchmark_data.json")))
            # A judge's folder as our judge leaves it: the model that made its judgments is recorded in it.
            folder = run_dir / "scoring/results/claude-sonnet-5-5"
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (folder / "dedup_groups.json").write_text(json.dumps({url: {tool: [[0]]} for url in urls[:2]}))
            (folder / "judged.json").write_text(json.dumps(own_judge.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                own_judge.main()
            self.assertIn("| core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", printed.getvalue())
            results = json.loads((run_dir / "own-results.json").read_text())
            self.assertEqual((results["cases"], results["unjudged"]), (2, 48))
            self.assertEqual((results["profiles"]["core"]["tp"], results["profiles"]["core"]["fp"]), (2, 2))
            self.assertEqual(results["judge"], {"provider": "claude", "model": "claude-sonnet-5-5"})
            self.assertIn("| core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", (run_dir / "own-results.md").read_text())
            # No development roster was named, so the overlap-free cases are the whole set: said in one
            # sentence, by one table.
            self.assertEqual(results["overlap_free_cases"], 50)
            self.assertEqual({name: results["overlap_free"][name] for name in ("cases", "unjudged", "with_judge_errors", "profiles")},
                             {name: results[name] for name in ("cases", "unjudged", "with_judge_errors", "profiles")})
            self.assertIn("Overlap-free cases: 50, which is the whole set.", (run_dir / "own-results.md").read_text())
            self.assertNotIn("\n\nOverlap-free cases:\n", (run_dir / "own-results.md").read_text())
            # A folder that holds another model's judgments is refused, as an endpoint judge's is.
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-opus-4-5"}))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertIn("this run holds judgments under claude-sonnet-5-5 that another judge made", stopped.exception.code)
            # The export's data is checked as the endpoint scorer checks it.
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            (out / "benchmark_data.json").write_text(json.dumps(data) + " ")
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertIn("the export's data is not the data its record was made with", stopped.exception.code)

    def test_our_judge_reports_the_overlap_free_cases_beside_the_whole_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, overlapping=1)
            urls = sorted(data)
            self.assertEqual([row["index"] for row in json.loads((run_dir / "overlap.json").read_text())["overlapping"]], [0])
            model = "claude-sonnet-5-5"
            folder = run_dir / "scoring/results" / model
            folder.mkdir()
            # Two cases judged, one of them the case the development roster names.
            (folder / "evaluations.json").write_text(json.dumps(
                {urls[2]: {tool: {"tp": 1, "fp": 2}}, urls[3]: {tool: {"tp": 1, "fp": 0}}}))
            (folder / "dedup_groups.json").write_text("{}")
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            results = json.loads((run_dir / "own-results.json").read_text())
            self.assertEqual((results["cases"], results["unjudged"], results["overlap_free_cases"]), (2, 48, 49))
            self.assertEqual((results["profiles"]["core"]["tp"], results["profiles"]["core"]["fp"]), (2, 2))
            # The same frozen selection the endpoint report is read by, with the roster's case left out.
            self.assertEqual((results["overlap_free"]["cases"], results["overlap_free"]["unjudged"]), (1, 48))
            self.assertEqual((results["overlap_free"]["profiles"]["core"]["tp"], results["overlap_free"]["profiles"]["core"]["fp"]), (1, 0))
            text = (run_dir / "own-results.md").read_text()
            self.assertIn("Overlap-free cases: 49 of 50.", text)
            self.assertIn("\n\nOverlap-free cases:\n\n| Profile | TP | FP | FN | Precision | Recall | F1 |\n"
                          "|---|---|---|---|---|---|---|\n| strict | 1 | 0 | 0 | 100.0% | 0.0% | 50.0% |", text)
            self.assertEqual(text.count("| core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |"), 1)

    def test_our_judge_judges_a_changed_case_again_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with patch.object(roster, "pull", github):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            urls = sorted(published)
            model, tool = "claude-sonnet-5-5", "assay-regular-claude-sonnet-5-5"
            data = {url: {"reviews": [{"tool": tool, "review_comments": [{"path": "a", "line": 1, "body": "One."}]}]}
                    for url in published}
            out = run_dir / "scoring/results"
            out.mkdir(parents=True)
            (out / "benchmark_data.json").write_text(json.dumps(data))
            (run_dir / "export.json").write_text(json.dumps(record_of(run_dir, freeze, tool, out / "benchmark_data.json")))
            folder = out / model
            folder.mkdir()
            # An earlier call judged two cases. The export's comments of the first have changed since, and
            # judged.json still says what its judgment was made for.
            judged_for = own_judge.candidate_digests(data, tool)
            judged_for[urls[0]] = sha("the comments of an earlier export")
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (folder / "dedup_groups.json").write_text(json.dumps({url: {tool: [[0]]} for url in urls[:2]}))
            (folder / "judged.json").write_text(json.dumps(judged_for))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
            before = sorted((path.name, path.read_text()) for path in folder.iterdir())

            # The pipeline's two steps as they resume: a case the folder holds a group or a judgment for is
            # not grouped or judged again.
            async def grouped():
                state = json.loads((folder / "dedup_groups.json").read_text())
                for url in json.loads((folder / "candidates.json").read_text()):
                    state.setdefault(url, {}).setdefault(tool, [[1]])
                (folder / "dedup_groups.json").write_text(json.dumps(state))

            async def judged():
                state = json.loads((folder / "evaluations.json").read_text())
                for url in json.loads((folder / "candidates.json").read_text()):
                    state.setdefault(url, {}).setdefault(tool, {"tp": 0, "fp": 0})
                (folder / "evaluations.json").write_text(json.dumps(state))

            package, dedup, judge_comments = (types.ModuleType(name) for name in (
                "code_review_benchmark", "code_review_benchmark.step2_5_dedup_candidates",
                "code_review_benchmark.step3_judge_comments"))
            package.__path__ = []
            dedup.DedupLLM = judge_comments.LLMJudge = type("LLM", (), {})
            dedup.main, judge_comments.main = grouped, judged
            steps = {"code_review_benchmark": package, "code_review_benchmark.step2_5_dedup_candidates": dedup,
                     "code_review_benchmark.step3_judge_comments": judge_comments}
            self.addCleanup(os.chdir, os.getcwd())
            self.addCleanup(sys.path.remove, str(martian / "offline"))
            args = argparse.Namespace(concurrency=2, timeout=5)
            # A scoring command already at work on this judge holds the lock the judge call takes: a second
            # is refused before it drops or writes anything.
            holder = subprocess.Popen(
                [sys.executable, "-c", "import fcntl, sys, time\n"
                 "with open(sys.argv[1], 'a') as lock:\n"
                 "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
                 "    print('held', flush=True)\n"
                 "    time.sleep(20)\n", str(folder / "scoring.lock")], stdout=subprocess.PIPE, text=True)
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline().strip(), "held")
            with patch.dict(sys.modules, steps), self.assertRaises(SystemExit) as stopped:
                own_judge.judge(run_dir, martian, model, tool, data, args)
            self.assertEqual(stopped.exception.code,
                             f"another command is scoring {model} in this run; wait for it to end and run this again.")
            self.assertEqual(sorted((path.name, path.read_text()) for path in folder.iterdir() if path.name != "scoring.lock"), before)
            holder.kill()
            holder.wait()
            # The first ended: the call goes on, and gives the lock up when it has.
            with patch.dict(sys.modules, steps), patch.object(sys, "argv", ["test"]):
                own_judge.judge(run_dir, martian, model, tool, data, args)
            # The changed case is grouped and judged again; the other is kept, and is not judged again.
            state = json.loads((folder / "evaluations.json").read_text())
            self.assertEqual((state[urls[0]][tool], state[urls[1]][tool]), ({"tp": 0, "fp": 0}, {"tp": 1, "fp": 1}))
            self.assertEqual(len(state), 50)
            groups = json.loads((folder / "dedup_groups.json").read_text())
            self.assertEqual((groups[urls[0]][tool], groups[urls[1]][tool]), ([[1]], [[0]]))
            self.assertEqual(json.loads((folder / "judged.json").read_text()), own_judge.candidate_digests(data, tool))

    def test_our_judge_refuses_a_concurrency_of_none_before_it_reads_the_run(self):
        for name in ("--concurrency", "--timeout"):
            with self.subTest(name=name), patch.object(sys, "argv", ["own_judge.py", "no-such-run", name, "0"]), \
                    contextlib.redirect_stderr(io.StringIO()) as printed, self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("'0' is a whole number of one at least", printed.getvalue())


class PairedTest(unittest.TestCase):
    @staticmethod
    def by_pr():
        """The analysis scripts' test, read as they read it."""
        spec = importlib.util.spec_from_file_location("by_pr", Path(__file__).with_name("results") / "analysis" / "by_pr.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_each_pull_request_s_net_gain_is_flipped_as_a_whole(self):
        sign_test = self.by_pr().sign_test
        # Of every assignment of a sign to each pull request's net gain, those lying as far from zero as
        # the one observed are counted, against the same count made one assignment at a time.
        random.seed(20261211)
        for _ in range(200):
            nets = [random.randint(-6, 6) for _ in range(random.randint(0, 9))]
            counted = sum(abs(sum(sign * net for sign, net in zip(signs, nets))) >= abs(sum(nets))
                          for signs in itertools.product((1, -1), repeat=len(nets))) / 2 ** len(nets)
            self.assertEqual(sign_test(nets), counted)
        # One pull request losing six golden comments, with no other difference, is one observation: no
        # assignment lies farther from zero than the one observed.
        self.assertEqual(sign_test([-6]), 1.0)
        # Three pull requests gaining one each: of the eight assignments, the two unanimous ones do.
        self.assertEqual(sign_test([1, 1, 1]), 0.25)

    def test_a_net_gain_is_of_one_pull_request(self):
        by_pull_request = self.by_pr().by_pull_request
        found = {("a", "1"), ("a", "2"), ("a", "3"), ("b", "1"), ("b", "2")}
        other = {("a", "1"), ("b", "2"), ("b", "3"), ("c", "1")}
        # Pull request a gains two, c loses one, and b gains one and loses one, which is no gain.
        self.assertEqual(by_pull_request(found, other), (1, 1, 1.0))
        # Two pull requests gaining, three and one: of the four assignments, the two unanimous ones lie
        # as far from zero as the four observed.
        self.assertEqual(by_pull_request({("a", "1"), ("a", "2"), ("a", "3"), ("b", "1")}, set()), (2, 0, 0.5))
        self.assertEqual(by_pull_request(found, found), (0, 0, 1.0))


class Preparation(unittest.TestCase):
    def test_preparing_a_claude_run_without_a_model_stops_before_creating_anything(self):
        prepare = Path(run.__file__).with_name("prepare.sh")
        for arguments in (["--provider", "claude"], ["--provider", "claude", "--tag", "v0.13.0"],
                          ["--provider", "claude", "--", "--roster", "missing-roster.json"]):
            with self.subTest(arguments=arguments), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp, "run")
                result = subprocess.run(["sh", str(prepare), str(target), *arguments], capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, timeout=60)
                # Before the run directory, the roster and anything fetched.
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("supply --model with --provider claude", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(target.exists())


    def test_the_walkthrough_reads_the_key_unseen(self):
        text = Path(__file__).with_name("README.md").read_text()
        # Written for Bash or zsh, as it says: `read -s` is not POSIX, and fails under dash.
        self.assertIn("The walkthrough is written for Bash or zsh", text)
        self.assertNotIn("```sh\n", text)
        block = re.search(r"```bash\n(.*?)```", text, re.S).group(1)
        self.assertEqual(subprocess.run(["bash", "-n"], input=block, text=True, capture_output=True).returncode, 0)
        # The key is typed unseen, as `read -s` reads it in bash and zsh, and the newline it does not
        # echo is echoed after it.
        self.assertEqual([line for line in block.splitlines() if "read" in line and "MARTIAN_API_KEY" in line],
                         ["printf 'Martian API key: '; read -r -s MARTIAN_API_KEY; echo"])


class Runner(unittest.TestCase):
    def tearDown(self):
        # The runner keeps its roster, its reviewer, tier and limit, and its stop flag in module globals.
        run.cases.clear()
        run.stop.clear()
        run.tier = run.limit = None

    @staticmethod
    def frozen(folder, reviewer, frozen=None):
        """A run directory frozen for one reviewer, with no review yet."""
        frozen = reviewer if frozen is None else frozen
        (folder / "manifest.json").write_text(json.dumps([{}] * 50))
        for name, data in (("freeze.json", {"cases": 50, "tier": "regular", "reviewer": frozen, "reviewer_label": "Claude Code",
                                            "manifest_sha256": hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()}),
                           ("assay-pin.json", {"commit": "c" * 40, "tag": None, "blobs": {}}), ("reviewer.json", reviewer)):
            (folder / name).write_text(json.dumps(data))

    def test_a_manifest_edited_after_preparation_is_refused_before_any_review(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), patch.object(run, "review") as review, \
                patch.object(sys, "argv", ["run.py"]):
            self.frozen(Path(tmp), sonnet)
            cases = json.loads((Path(tmp, "manifest.json")).read_text())
            # The same number of cases, at revisions that were never frozen.
            cases[3]["head"] = "d" * 40
            Path(tmp, "manifest.json").write_text(json.dumps(cases))
            with self.assertRaises(SystemExit) as stopped:
                run.main()
            self.assertEqual(stopped.exception.code, "the manifest differs from the frozen roster. Restore it, or prepare a new run directory.")
            review.assert_not_called()
            self.assertFalse((Path(tmp) / "review.lock").exists())
            # The frozen roster runs.
            self.frozen(Path(tmp), sonnet)
            run.cases.clear()
            run.main()
            self.assertEqual(review.call_count, 50)

    def test_the_cases_reviewed_are_those_of_the_manifest_checked_against_the_freeze(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), patch.object(run, "review") as review, \
                patch.object(sys, "argv", ["run.py"]):
            self.frozen(Path(tmp), sonnet)
            frozen = Path(tmp, "manifest.json").read_bytes()
            # The same number of cases, one at a revision that was never frozen.
            edited = json.loads(frozen)
            edited[3]["head"] = "d" * 40
            edited = json.dumps(edited).encode()
            read_text = Path.read_text
            # The manifest replaced after the runner's first read of it, and one replaced before it and
            # restored after: each read of it is the first, then the later one.
            for first, later in ((frozen, edited), (edited, frozen)):
                reads = []
                def reading(path, *args, **options):
                    if path != Path(tmp, "manifest.json"):
                        return read_text(path, *args, **options)
                    reads.append(path)
                    return (first if len(reads) == 1 else later).decode()
                run.cases.clear()
                review.reset_mock()
                with patch.object(Path, "read_text", reading), patch.object(Path, "read_bytes", lambda path: reading(path).encode()):
                    if first == frozen:
                        run.main()
                        # The frozen roster is reviewed, whatever the file holds by then.
                        self.assertEqual((review.call_count, run.cases), (50, [{}] * 50))
                    else:
                        with self.assertRaises(SystemExit) as stopped:
                            run.main()
                        # An edited manifest is refused, though the frozen one is back before its digest
                        # is taken, and no review of its cases starts.
                        self.assertEqual(stopped.exception.code,
                                         "the manifest differs from the frozen roster. Restore it, or prepare a new run directory.")
                        self.assertEqual((review.call_count, run.cases[3]), (0, {"head": "d" * 40}))

    def test_a_run_frozen_for_one_reviewer_is_not_resumed_by_another(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), \
                patch.object(sys, "argv", ["run.py", "50"]):
            for chosen, refused in ((sonnet, False), ({"provider": "codex", "model": "gpt-6.2-sol"}, True),
                                    ({"provider": "claude", "model": "claude-opus-4-5"}, True)):
                with self.subTest(chosen=chosen):
                    run.cases.clear()
                    self.frozen(Path(tmp), chosen, frozen=sonnet)
                    with self.assertRaises(SystemExit) as stopped:
                        run.main()
                    if refused:
                        # The frozen reviewer, the reviewer named now, and what to do about it.
                        self.assertEqual(stopped.exception.code,
                                         "this run was frozen for Claude Code claude-sonnet-5-5, and its reviewer is now "
                                         f"{run.REVIEWERS[chosen['provider']]} {chosen['model']}. "
                                         "Prepare a new run directory for another reviewer.")
                    else:
                        # Past the freeze; the case asked for is outside the roster.
                        self.assertEqual(stopped.exception.code, "case index outside frozen roster")
            # No login stops the run before any review.
            run.cases.clear()
            self.frozen(Path(tmp), sonnet)
            with patch.object(run, "signed_in", return_value=None), self.assertRaises(SystemExit) as stopped:
                run.main()
            self.assertEqual(stopped.exception.code, "Claude Code subscription login required.")
            self.assertFalse((Path(tmp) / review_output.BOUND).exists())
            run.cases.clear()

    def test_a_run_whose_reviewer_json_is_not_a_reviewer_says_so(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        for bad in ("not json", json.dumps({"provider": "cursor", "model": "m"}), json.dumps({"provider": "claude"})):
            with self.subTest(bad=bad):
                with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                        patch.object(run, "signed_in") as login, \
                        patch.object(sys, "argv", ["run.py"]), self.assertRaises(SystemExit) as stopped:
                    self.frozen(Path(tmp), sonnet)
                    (Path(tmp) / "reviewer.json").write_text(bad)
                    run.main()
                run.cases.clear()
                # One sentence that names the file, and no traceback; no login was asked for. Judged
                # outside the block above: the exception that ends `main` leaves it first.
                self.assertTrue(stopped.exception.code.startswith("reviewer.json in this run is not a reviewer ("),
                                str(stopped.exception.code))
                self.assertTrue(stopped.exception.code.endswith("). Fix it, or prepare a new run directory."))
                login.assert_not_called()

    def test_the_runner_checks_the_tie_and_writes_none(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)") as login, \
                patch.object(run, "review", lambda index: None), patch.object(run.procgroup, "exit_on_signals"):
            self.frozen(Path(tmp), sonnet)
            # A case outside the roster is refused first: no review could start.
            with patch.object(sys, "argv", ["run.py", "50"]), self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertEqual(stopped.exception.code, "case index outside frozen roster")
            # A completed runner leaves its stop flag set for the reviews it started.
            run.stop.clear()
            with patch.object(sys, "argv", ["run.py", "0"]):
                run.main()
            run.cases.clear()
            # The runner writes no tie: each review it starts ties the run once it can review.
            self.assertFalse((Path(tmp) / review_output.BOUND).exists())
            # A run that a review has tied to another reviewer is refused before any checkout, tie
            # untouched, and before the provider is asked for its login.
            sol = {"provider": "codex", "model": "gpt-7.0-sol"}
            # A review of this run tied it while its reviewer was another one.
            (Path(tmp) / "reviewer.json").write_text(json.dumps(sol))
            review_output.bind_reviewer(Path(tmp), sol)
            (Path(tmp) / "reviewer.json").write_text(json.dumps(sonnet))
            run.stop.clear()
            login.reset_mock()
            with patch.object(sys, "argv", ["run.py", "0"]), self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertEqual(stopped.exception.code,
                             "this run is tied to Codex CLI gpt-7.0-sol, and its reviewer is now Claude Code claude-sonnet-5-5. "
                             "Prepare a new run directory for another reviewer.")
            login.assert_not_called()
            # Untouched, the review that tied it still counted as running.
            self.assertEqual(json.loads((Path(tmp) / review_output.BOUND).read_text()), dict(sol, running=1))
            (Path(tmp) / review_output.BOUND).unlink()
            # A second runner with another reviewer is refused with nothing published yet.
            (Path(tmp) / "reviewer.json").write_text(json.dumps({"provider": "codex", "model": "gpt-7.0-sol"}))
            run.stop.clear()
            with patch.object(sys, "argv", ["run.py", "0"]), self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertEqual(stopped.exception.code,
                             "this run was frozen for Claude Code claude-sonnet-5-5, and its reviewer is now "
                             "Codex CLI gpt-7.0-sol. Prepare a new run directory for another reviewer.")

    def test_a_run_tied_or_published_within_another_limit_than_its_freeze_names_is_refused_before_the_login(self):
        # The runner judges the run by the limit its freeze names, as a review it starts judges it by
        # the limit it is given, and before any review or login.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        agent = "assay-regular-claude-sonnet-5-5"
        pr = {"repo": "r", "base": "b", "head": "h", "pr_number": 1}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in") as login, patch.object(run, "review") as review, \
                patch.object(run.procgroup, "exit_on_signals"), patch.object(sys, "argv", ["run.py"]):
            login.return_value = "Claude Code login (claude.ai)"
            folder = Path(tmp)
            self.frozen(folder, sonnet)
            freeze = json.loads((folder / "freeze.json").read_text())
            def frozen_within(limit):
                """Refreeze the run within `limit`, none included, without touching the roster."""
                if limit is None:
                    freeze.pop("max_input_tokens", None)
                else:
                    freeze["max_input_tokens"] = limit
                (folder / "freeze.json").write_text(json.dumps(freeze))
            def refused():
                """Start the runner: the one sentence it ends with, after no login and no review."""
                run.cases.clear()
                run.stop.clear()
                login.reset_mock()
                review.reset_mock()
                with self.assertRaises(SystemExit) as stopped:
                    run.main()
                run.cases.clear()
                login.assert_not_called()
                review.assert_not_called()
                return stopped.exception.code
            # A review tied the run within 6000 tokens; the freeze is edited to name 40000.
            frozen_within(40000)
            review_output.bind_reviewer(folder, sonnet, 6000)
            self.assertEqual(refused(), "this run is tied to a prompt limit of 6000 tokens, and this review would run within "
                                        "40000 tokens. Prepare a new run directory for another limit.")
            # Untouched, the review that tied it still counted as running.
            self.assertEqual(json.loads((folder / review_output.BOUND).read_text()), dict(sonnet, running=1, limit=6000))
            # A run frozen within no limit does not resume one tied to a limit.
            frozen_within(None)
            self.assertEqual(refused(), "this run is tied to a prompt limit of 6000 tokens, and this review would run within the "
                                        "limit the pinned package reads from its own settings. Prepare a new run directory "
                                        "for another limit.")
            self.assertEqual(json.loads((folder / review_output.BOUND).read_text()), dict(sonnet, running=1, limit=6000))
            (folder / review_output.BOUND).unlink()
            # With no tie, a run is known by its published reviews: one was written within 6000 tokens.
            frozen_within(40000)
            report = {"state": "reviewed", "findings": [], "base_input_tokens": 6000, "benchmark": {
                "provider": review_output.REVIEWERS[sonnet["provider"]], "model": sonnet["model"],
                "prompt_limit": 6000, "requested_tier": "regular",
                "assay_commit": COMMIT, "assay_tag": None}}
            review_output.record_review(folder / "regular", "octo_cat_1-" + "b" * 8, report, pr, agent)
            self.assertEqual(refused(), "this run's reviews were written within a prompt limit of 6000 tokens, and this review "
                                        "would run within 40000 tokens. Prepare a new run directory for another limit.")
            # Within the limit its reviews ran within, the run is resumed, and every case is visited.
            frozen_within(6000)
            run.cases.clear()
            run.stop.clear()
            run.main()
            run.cases.clear()
            self.assertEqual(review.call_count, 50)
            login.assert_called_once()
            # The runner still writes no tie.
            self.assertFalse((folder / review_output.BOUND).exists())

    def test_a_run_whose_reviewer_json_cannot_be_read_says_so(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in") as login, patch.object(sys, "argv", ["run.py"]), \
                self.assertRaises(SystemExit) as stopped:
            self.frozen(Path(tmp), sonnet)
            (Path(tmp) / "reviewer.json").unlink()
            (Path(tmp) / "reviewer.json").mkdir()
            run.main()
        run.cases.clear()
        # One sentence that names the file and the system's reason; no traceback, and no login. Judged
        # outside the block above: the exception that ends `main` leaves it first.
        self.assertEqual(stopped.exception.code, "reviewer.json in this run cannot be read (Is a directory). "
                                                 "Fix it, or prepare a new run directory.")
        login.assert_not_called()

    def test_the_runner_starts_a_review_with_the_frozen_reviewer_and_no_login(self):
        case = {"nwo": "ai-code-review-evaluation/octo-cat__PR1__20260101", "pr_number": 1, "base": "a" * 40, "head": "b" * 40}
        started = []
        environments = []
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        def start(args, **options):
            started.append(args)
            environments.append(options["env"])
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            self.frozen(Path(tmp), sonnet)
            with patch.object(run, "root", Path(tmp)), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    patch.object(run, "cases", [case]), patch.object(run, "fetch"), \
                    patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess((), 0)), \
                    patch.object(run.procgroup, "run", side_effect=start):
                run.review(0)
            self.assertEqual(len(started), 1)
            command = started[0]
            self.assertEqual(command[:3], [sys.executable, str(Path(tmp) / "review.py"), "0"])
            self.assertEqual(command[3], "regular")
            self.assertTrue(command[4].endswith("/repo"))
            # A case, a tier and a checkout, then the reviewer this run was frozen for, `none` where
            # the freeze names no limit, and `frozen`, which says the runner read it. No login travels
            # to a review: it asks its provider CLI itself.
            self.assertEqual(command[5:], ["claude", "claude-sonnet-5-5", "none", "frozen"])
            self.assertEqual(len(command), 9)
            self.assertIs(environments[0], run.env)
            self.assertNotIn("login", json.dumps(run.env))
            # The runner's environment is the one a review invoked by hand keeps, and nothing else.
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": "/elsewhere/xdg", "GH_TOKEN": "token", "ANTHROPIC_API_KEY": "key"}):
                environment = run.kept_environment()
            self.assertEqual(environment["XDG_CONFIG_HOME"], "/elsewhere/xdg")
            self.assertFalse({"GH_TOKEN", "ANTHROPIC_API_KEY"} & set(environment))

    def test_a_run_frozen_with_a_prompt_limit_gives_it_to_each_review(self):
        # Through the runner's own start: it reads the tier and the limit once, with the reviewer, and
        # gives them to each review, whatever the freeze says by then.
        cases = [{"nwo": "ai-code-review-evaluation/octo-cat__PR1__20260101", "pr_number": number,
                  "base": sha(f"base {number}")[:40], "head": sha(f"head {number}")[:40]} for number in (1, 2)]
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        started = []
        saved = {}
        real_pool = run.ThreadPoolExecutor
        def start(args, **options):
            started.append(args)
            # The freeze is edited to another tier and another limit once the first review has started.
            if len(started) == 1:
                freeze = json.loads((run.root / "freeze.json").read_text())
                freeze.update(tier="regular", max_input_tokens=6000)
                (run.root / "freeze.json").write_text(json.dumps(freeze))
            return 0
        @contextlib.contextmanager
        def staged(folder, tier, limit):
            """A run of these cases, frozen for Sonnet on the tier and within the limit, started by the
            runner's `main` with one worker, so that the first review starts before the second."""
            started.clear()
            run.cases.clear()
            run.stop.clear()
            self.frozen(folder, sonnet)
            freeze = json.loads((folder / "freeze.json").read_text())
            freeze.update(cases=len(cases), tier=tier, manifest_sha256=sha(json.dumps(cases)))
            if limit is not None:
                freeze["max_input_tokens"] = limit
            (folder / "manifest.json").write_text(json.dumps(cases))
            (folder / "freeze.json").write_text(json.dumps(freeze))
            saved["freeze"] = freeze
            with patch.object(run, "root", folder), patch.object(run, "signed_in") as login, patch.object(run, "fetch"), \
                    patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess((), 0)), \
                    patch.object(run, "ThreadPoolExecutor", lambda max_workers: real_pool(max_workers=1)), \
                    patch.object(run.procgroup, "exit_on_signals"), patch.object(run.procgroup, "run", side_effect=start), \
                    patch.object(sys, "argv", ["run.py"]), contextlib.redirect_stdout(io.StringIO()) as out:
                login.return_value = "Claude Code login (claude.ai)"
                yield out, login
            run.cases.clear()
        given = ["claude", "claude-sonnet-5-5"]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # The tier and the checkout, then the reviewer this run was frozen for, the limit with it
            # and `frozen`. The freeze was edited to another tier and another limit after the first review
            # started: the second is given the ones the runner read at startup.
            with staged(folder, "mid", 40000) as (out, login):
                run.main()
            self.assertEqual([command[2:4] for command in started], [["0", "mid"], ["1", "mid"]])
            self.assertEqual([command[5:] for command in started], [given + ["40000", "frozen"]] * 2)
            self.assertEqual([len(command) for command in started], [9, 9])
            first, second = (sha(f"head {number}")[:8] for number in (1, 2))
            self.assertEqual(out.getvalue().splitlines(), [
                f"[1/2] ai-code-review-evaluation_octo-cat__PR1__20260101_1-{first} mid within 40000 tokens Claude Code claude-sonnet-5-5",
                f"[2/2] ai-code-review-evaluation_octo-cat__PR1__20260101_2-{second} mid within 40000 tokens Claude Code claude-sonnet-5-5"])
            login.assert_called_once()
            # The file is as the edit left it: the runner rewrote nothing.
            self.assertEqual(json.loads((folder / "freeze.json").read_text()),
                             dict(saved["freeze"], tier="regular", max_input_tokens=6000))
            # A run that froze no limit gives each review `none` in its place.
            with staged(folder, "mid", None) as (out, login):
                run.main()
            self.assertEqual([command[5:] for command in started], [given + ["none", "frozen"]] * 2)
            self.assertEqual([len(command) for command in started], [9, 9])
            self.assertEqual([line.split(" ", 2)[2] for line in out.getvalue().splitlines()],
                             [f"mid Claude Code claude-sonnet-5-5"] * 2)
            # A freeze that names no tier or prompt limit a review can run within ends the run in one
            # sentence that names the file, before the provider is asked for its login. The starts
            # above left their lock file in the run; a refused one takes none.
            (folder / "review.lock").unlink()
            for tier, limit in (("huge", None), (None, 40000), ("regular", 0), ("regular", -1), ("regular", "40000"),
                                ("mid", True), ("regular", 6000.5)):
                with self.subTest(tier=tier, limit=limit):
                    with staged(folder, tier, limit) as (out, login), self.assertRaises(SystemExit) as stopped:
                        run.main()
                    self.assertEqual(stopped.exception.code, "freeze.json in this run names a tier or a prompt limit no review "
                                                             "can run within. Prepare a new run directory.")
                    login.assert_not_called()
                    self.assertEqual(started, [])
                    self.assertEqual(out.getvalue(), "")
                    self.assertFalse((folder / "review.lock").exists())

    def test_a_frozen_case_reviewed_by_the_staged_review_is_read_by_the_export(self):
        # The ReviewBench review this rig stages, run from a frozen run with a case of this rig's
        # manifest, as this rig's runner starts it; then the export, on what it wrote. The pinned
        # reviewer and the provider CLI are stand-ins, so no model is called.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            run, repo = Path(tmp, "run"), Path(tmp, "checkout", "repo")
            run.mkdir()
            repo.mkdir(parents=True)
            def git(*arguments):
                return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *arguments],
                                      check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            revisions = []
            for n in range(2):
                (repo / f"file{n}").write_text(str(n))
                git("add", ".")
                git("commit", "-q", "-m", f"revision {n}")
                revisions.append(git("rev-parse", "HEAD"))
            case = {"index": 0, "nwo": "ai-code-review-evaluation/octo-cat__PR1__20260101", "pr_number": 1,
                    "revision_source": "original-pr", "base": revisions[0], "head": revisions[1], "title": "A pull request",
                    "body": "Its description", "repo": "https://github.com/ai-code-review-evaluation/octo-cat__PR1__20260101"}
            self.frozen(run, sonnet)
            (run / "manifest.json").write_text(json.dumps([case]))
            (run / "golden.json").write_text(json.dumps([{"index": 0, "golden_url": FORK, "az_comment": None}]))
            for name in ("review.py", "review_output.py"):
                shutil.copy(Path(__file__).resolve().parents[1] / "reviewbench-219" / name, run / name)
            (run / "assay_pin.py").write_text(
                "import json, sys\n"
                "def load_pin(path):\n"
                "    pin = json.loads(path.read_text()); pin.setdefault('tag', None)\n"
                "    return pin\n"
                "def verify_tree(source, pin):\n"
                "    pass\n"
                "def verify_package(pin):\n"
                "    return pin['commit']\n")
            (run / "cursor_pr").mkdir()
            (run / "cursor_pr" / "bench.py").write_text(
                "import contextlib\n"
                "case = {}\n"
                "def described(description):\n"
                "    case.update(description)\n"
                "    return contextlib.nullcontext()\n")
            (run / "cursor_pr" / "engine.py").write_text("login_env = None\n")
            # What the stand-in reviewer reports is read from outcome.json: a review, or a failed one.
            (run / "cursor_pr" / "cli.py").write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "def main():\n"
                "    outcome = json.loads((Path(__file__).resolve().parents[1] / 'outcome.json').read_text())\n"
                "    print(json.dumps({'state': outcome['state'], 'model_invocations': 1, 'error': outcome.get('error'),\n"
                "                      'findings': [{'path': 'a.py', 'line': 3, 'title': 'Unused import', 'message': 'Remove it.'}] if outcome['state'] == 'reviewed' else []}))\n"
                "    return 0\n")
            provider = Path(tmp, "provider")
            provider.mkdir()
            (provider / "claude").write_text("#!/bin/sh\necho '{\"loggedIn\": true, \"authMethod\": \"claude.ai\"}'\n")
            (provider / "claude").chmod(0o755)
            # Git from where this test found it: on a host that keeps it outside /usr/bin and /bin, the
            # review's checkout check needs it too.
            git_directory = Path(shutil.which("git")).parent
            def review(*chosen):
                return subprocess.run([sys.executable, str(run / "review.py"), "0", "regular", str(repo), *chosen], cwd=tmp,
                                      env={"PATH": f"{provider}:{git_directory}:/usr/bin:/bin", "HOME": tmp}, capture_output=True, text=True,
                                      timeout=120)
            bound = run / review_output.BOUND
            # A misspelt model fails on its first review. That review gives the tie back, and the freeze
            # still names the frozen reviewer: the runner refuses a corrected reviewer.json before any
            # review, and the model is corrected by preparing a new run directory.
            (run / "outcome.json").write_text(json.dumps({"state": "error", "error": "model not found"}))
            failed = review("claude", "claude-sonnet-5-5", "none", "frozen")
            self.assertEqual((failed.returncode, failed.stdout), (2, ""), failed.stderr)
            self.assertIn(f"{export.key_of(case)} regular: error: model not found", failed.stderr)
            self.assertFalse(bound.exists())
            (run / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-opus-4-5"}))
            freeze = json.loads((run / "freeze.json").read_text())
            freeze["cases"] = 1
            freeze["manifest_sha256"] = sha((run / "manifest.json").read_text())
            (run / "freeze.json").write_text(json.dumps(freeze))
            runner = sys.modules["run"]
            with patch.object(runner, "root", run), patch.object(runner, "signed_in", return_value="Claude Code login (claude.ai)"), \
                    patch.object(sys, "argv", ["run.py", "0"]), self.assertRaises(SystemExit) as stopped:
                runner.main()
            runner.cases.clear()
            self.assertEqual(stopped.exception.code,
                             "this run was frozen for Claude Code claude-sonnet-5-5, and its reviewer is now Claude Code "
                             "claude-opus-4-5. Prepare a new run directory for another reviewer.")
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            (run / "outcome.json").write_text(json.dumps({"state": "reviewed"}))
            done = review("claude", "claude-sonnet-5-5", "none", "frozen")
            self.assertEqual((done.returncode, done.stdout.strip()), (0, f"{export.key_of(case)} regular: reviewed, 1 findings"), done.stderr)
            # The tie says the limit the runner gave the review: none.
            self.assertEqual(json.loads((run / review_output.BOUND).read_text()), dict(sonnet, limit=None))
            published = {FORK: {"pr_title": "A pull request", "original_url": None, "source_repo": "cat", "golden_comments": [],
                                "golden_source_file": "one.json", "az_comment": None}}
            tool, data, states = export.benchmark_data(run, published, export.golden_urls(run), "regular", "claude-sonnet-5-5")
            self.assertEqual(data[FORK]["reviews"], [{"tool": "assay-regular-claude-sonnet-5-5", "repo_name": case["nwo"], "pr_url": FORK,
                                                      "review_comments": [{"path": "a.py", "line": 3, "body": "Unused import. Remove it."}]}])
            self.assertEqual([(row["state"], row["comments"]) for row in states.values()], [("reviewed", 1)])

    def test_each_case_is_fetched_from_the_repository_that_holds_its_revisions(self):
        calls = []
        def git(*args, check=True):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)
        case = {"nwo": "ai-code-review-evaluation/sentry-greptile", "base": "a" * 40, "head": "b" * 40}
        run.fetch(git, case)
        self.assertEqual(calls, [("remote", "add", "origin", "https://github.com/ai-code-review-evaluation/sentry-greptile.git"),
                                 ("fetch", "--filter=blob:none", "--no-tags", "origin", "a" * 40, "b" * 40)])


if __name__ == "__main__":
    unittest.main()
