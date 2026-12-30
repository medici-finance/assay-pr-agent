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
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
# The benchmark's copies of two cases, as its published reviews name them, with the tool whose
# reviews were made on each, and the record of the case each was copied from. The first case was
# copied three times, by the date in the copy's name.
COPIES = (("https://github.com/code-review-benchmark/octo-cat__augment__PR1__20260101/pull/1",
           "https://github.com/octo/cat/pull/1", "octo/cat", "augment"),
          ("https://github.com/code-review-benchmark/octo-cat__middle__PR1__20260202/pull/1",
           "https://github.com/octo/cat/pull/1", "octo/cat", "middle-tool"),
          ("https://github.com/code-review-benchmark/octo-cat__tool__PR1__20260303/pull/1",
           "https://github.com/octo/cat/pull/1", "octo/cat", "other"),
          ("https://github.com/code-review-benchmark/octo-cat__PR50__augment__20260101/pull/1", FORK,
           "ai-code-review-evaluation/octo-cat__pr1__20260101", "augment"))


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
                    "reviews": [{"tool": tool, "pr_url": copy} for copy, case_url, _, tool in COPIES if case_url == entry["url"]]}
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
    commit_benchmark(folder)
    return published


_BENCH_GIT_ENV = {
    **{k: v for k, v in os.environ.items() if k not in roster._GIT_ENV_STRIP},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def commit_benchmark(folder):
    """Initialize (if needed) and commit all files in `folder`, returning its HEAD commit SHA."""
    folder = Path(folder)
    if not (folder / ".git").exists():
        subprocess.run(["git", "init", "-q", str(folder)], env=_BENCH_GIT_ENV, check=True)
    subprocess.run(["git", "-C", str(folder), "add", "-A"], env=_BENCH_GIT_ENV, check=True)
    status = subprocess.check_output(["git", "-C", str(folder), "status", "--porcelain"], env=_BENCH_GIT_ENV)
    has_head = subprocess.run(["git", "-C", str(folder), "rev-parse", "--verify", "HEAD"],
                              env=_BENCH_GIT_ENV, capture_output=True).returncode == 0
    if status or not has_head:
        subprocess.run(["git", "-C", str(folder), "commit", "-q", "-m", "fixture"], env=_BENCH_GIT_ENV, check=True)
    return subprocess.check_output(["git", "-C", str(folder), "rev-parse", "HEAD"], env=_BENCH_GIT_ENV).decode().strip()


def fake_pull(nwo, number):
    return {"base": sha(f"base {nwo} {number}"), "head": sha(f"head {nwo} {number}"), "title": f"PR {number}", "body": "Body"}


def github(nwo, number):
    """What GitHub holds for the fixture: a benchmark copy holds what the record it was copied from holds."""
    for copy, _, record, _ in COPIES:
        match = roster.PULL.fullmatch(copy)
        if match[1].lower() == nwo:
            return fake_pull(record, number)
    return fake_pull(nwo, number)


def held(copies, lookup=github):
    """What GitHub holds of copies, as `roster.held` reads them: each one's base and head, or None
    for one it no longer holds."""
    return [{"base": found["base"], "head": found["head"]} if (found := lookup(copy["nwo"], copy["number"])) else None
            for copy in copies]


@contextlib.contextmanager
def on_github(pull=github, lookup=github, martian=None):
    """The fixture's GitHub: what each record holds, as `roster.pull` reads it one by one, and what
    each copy holds, as `roster.held` reads every copy of a case in one request. When `martian` is
    given, commits the synthetic fixture tree and pins `roster.MARTIAN_COMMIT` to its HEAD so real
    Git-tree verification runs against it."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(roster, "pull", pull))
        stack.enter_context(patch.object(roster, "held", lambda copies: held(copies, lookup)))
        commit = None
        if martian is not None:
            commit = commit_benchmark(martian)
            stack.enter_context(patch.object(roster, "MARTIAN_COMMIT", commit))
        yield commit


def lock_holder(test, path):
    """A process holding the lock at `path`, as a scoring command at work holds a judge's. It is killed
    when the test ends."""
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl, sys, time\n"
         "with open(sys.argv[1], 'a') as lock:\n"
         "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
         "    print('held', flush=True)\n"
         "    time.sleep(20)\n", str(path)], stdout=subprocess.PIPE, text=True)
    test.addCleanup(holder.wait)
    test.addCleanup(holder.kill)
    test.assertEqual(holder.stdout.readline().strip(), "held")
    return holder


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
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [other, earlier / "manifest.json"], "regular", ["openai/gpt-5.2"])
            self.assertEqual(freeze["assay_pin_sha256"], hashlib.sha256((run_dir / "assay-pin.json").read_bytes()).hexdigest())
            cases = json.loads((run_dir / "manifest.json").read_text())
            self.assertEqual([case["index"] for case in cases], list(range(50)))
            self.assertEqual(cases[0]["base"], first["base"])
            self.assertEqual(cases[0]["repo"], "https://github.com/octo/cat")
            self.assertEqual(cases[0]["title"], "PR 1")
            self.assertEqual({case["revision_source"] for case in cases}, {"original-pr", "benchmark-copy"})
            self.assertEqual(freeze["revision_sources"], {"benchmark-copy": 2, "original-pr": 48})
            # The benchmark's copies of two cases hold what their records hold.
            self.assertEqual(freeze["records_checked_against_copies"], 2)
            self.assertEqual(freeze["copies"], {"named": 4, "gone": 0, "as_record": 4, "another_head": 0, "another_base": 0,
                                                "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []})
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
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "mid", ["openai/gpt-5.2"], 40000)
            self.assertEqual((freeze["tier"], freeze["max_input_tokens"]), ("mid", 40000))
            self.assertEqual(freeze["reviewer"], {"provider": "claude", "model": "claude-opus-4-5"})
            # A run that froze no limit leaves each review to the pinned package's own. It is another
            # run's freeze: a frozen run is not frozen again in place.
            self.assertEqual(freeze, json.loads((run_dir / "freeze.json").read_text()))
            other = Path(tmp, "other")
            other.mkdir()
            (other / "assay-pin.json").write_text(json.dumps(PIN))
            (other / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-opus-4-5"}))
            with on_github(martian=martian):
                freeze = roster.build(other, martian, [], "regular", ["openai/gpt-5.2"])
            self.assertEqual((freeze["tier"], freeze["max_input_tokens"]), ("regular", None))

    def test_a_frozen_run_is_not_frozen_again_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with on_github(martian=martian):
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            before = {path.name: path.read_bytes() for path in run_dir.iterdir()}
            def asked(*arguments):
                self.fail("GitHub was read for a run that is frozen already")
            # Run again on the frozen directory, with another tier, limit, endpoint judge and
            # subscription judge: refused before anything is read from GitHub or written, so the
            # reviews made under the freeze that stands are never read by a judge fixed after them.
            with patch.object(roster, "pull", asked), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "max", ["openai/gpt-5.2"], 40000, own_judges=["claude-opus-4-5"])
            self.assertEqual(stopped.exception.code,
                             f"{run_dir} holds a freeze already, and its roster is not frozen again in place: a judge or a roster "
                             "named now would be fixed after the reviews made under the freeze that stands. Prepare another run "
                             "directory and freeze the roster there.")
            self.assertEqual({path.name: path.read_bytes() for path in run_dir.iterdir()}, before)
            # The command is refused as the call is, and writes nothing.
            with patch.object(roster, "pull", asked), patch.object(sys, "argv", ["roster.py", str(run_dir), "--tier", "mid", "--judge",
                                                                                 "openai/gpt-5.2", "--own-judge", "claude-opus-4-5"]), \
                    self.assertRaises(SystemExit) as stopped:
                roster.main()
            self.assertEqual(stopped.exception.code, f"{run_dir} holds a freeze already, and its roster is not frozen again in place: "
                             "a judge or a roster named now would be fixed after the reviews made under the freeze that stands. "
                             "Prepare another run directory and freeze the roster there.")
            self.assertEqual({path.name: path.read_bytes() for path in run_dir.iterdir()}, before)
            # A freeze removed by hand leaves the reviews that were made under it: the run is not frozen
            # here either, though it holds no freeze.
            (run_dir / "freeze.json").unlink()
            (run_dir / "max/receipts").mkdir(parents=True)
            (run_dir / "max/receipts/octo_cat_1-aaaaaaaa.json").write_text("{}")
            with patch.object(roster, "pull", asked), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(stopped.exception.code, f"{run_dir} holds reviews on the max tier and no freeze: its roster is not frozen "
                             "here, under reviews that were made under a freeze that stood. Prepare another run directory and freeze "
                             "the roster there.")
            self.assertFalse((run_dir / "freeze.json").exists())
            # A run that holds neither, as one whose freeze stopped before it was written, is frozen.
            shutil.rmtree(run_dir / "max")
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(freeze["cases"], 50)

    def test_a_record_that_differs_from_the_benchmark_s_copies_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            def moved(nwo, number):
                found = github(nwo, number)
                # The record of case 1 was pushed to after the benchmark copied it.
                return dict(found, head=sha("a later push")) if (nwo, number) == ("octo/cat", 1) else found
            with on_github(pull=moved, martian=martian), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(stopped.exception.code,
                             "octo/cat#1, the benchmark's record of a case, holds " + sha("a later push")[:8] + " now, and its "
                             "published reviews were made on a copy holding " + sha("head octo/cat 1")[:8] + ": "
                             "https://github.com/code-review-benchmark/octo-cat__augment__PR1__20260101/pull/1. "
                             "The revisions its golden comments describe cannot be told from these.")
            self.assertFalse((run_dir / "manifest.json").exists())
            # Two judges whose IDs differ only in a slash and an underscore share a folder: refused
            # at the freeze, before anything is read.
            with on_github(martian=martian), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", ["a/b", "a_b"])
            self.assertEqual(stopped.exception.code, "judges share a results folder, so would share saved judgments: a/b and a_b")
            self.assertEqual(roster.judge_names(["openai/gpt-5.2", "anthropic/claude-opus-4-5-20251101"]),
                             ["openai_gpt-5.2", "anthropic_claude-opus-4-5-20251101"])
            # A case was copied more than once, for the tools the benchmark published. A record is
            # checked against its earliest copy and its latest one: one that agrees with the first
            # and not with the second changed between them.
            for copy in (COPIES[0][0], COPIES[2][0]):
                def one_copy_moved(nwo, number, copy=copy):
                    found = github(nwo, number)
                    # A copy is named to GitHub in lower case, as its repository is.
                    return dict(found, head=sha("a later push")) if f"https://github.com/{nwo}/pull/{number}" == copy.lower() else found
                with self.subTest(copy=copy), on_github(lookup=one_copy_moved, martian=martian), self.assertRaises(SystemExit) as stopped:
                    roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
                self.assertIn(f"a copy holding {sha('a later push')[:8]}: {copy}. The revisions", stopped.exception.code)

    def test_every_copy_the_benchmark_made_of_a_case_is_read_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian = Path(tmp, "martian")
            benchmark(martian)
            made = itertools.count()
            def prepared():
                """A run directory ready for its roster to be frozen."""
                run_dir = Path(tmp, f"run{next(made)}")
                run_dir.mkdir()
                (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
                (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
                return run_dir
            def frozen(lookup):
                with on_github(lookup=lookup, martian=martian):
                    return roster.build(prepared(), martian, [], "regular", list(roster.JUDGES))
            counted = ("named", "gone", "as_record", "another_head", "another_base")
            middle = COPIES[1][0]
            def middle_now(change):
                """GitHub as it holds the copies, the middle copy of the first case as `change` leaves it."""
                def lookup(nwo, number):
                    found = github(nwo, number)
                    return change(found) if f"https://github.com/{nwo}/pull/{number}" == middle.lower() else found
                return lookup
            # The case changed while the benchmark collected its tools' reviews: the copy between the
            # earliest and the latest holds another head, and the tool whose reviews name it reviewed
            # that one. The record holds what the earliest and the latest hold, so the case is frozen;
            # the copy is counted, and named in the freeze with its tool.
            freeze = frozen(middle_now(lambda found: dict(found, head=sha("an earlier push"))))
            self.assertEqual(freeze["records_checked_against_copies"], 2)
            self.assertEqual({name: freeze["copies"][name] for name in counted},
                             {"named": 4, "gone": 0, "as_record": 3, "another_head": 1, "another_base": 0})
            self.assertEqual(freeze["copies"]["on_another_head"], [
                {"index": 0, "case": "octo/cat#1", "copy": middle, "base": sha("base octo/cat 1"), "head": sha("an earlier push"),
                 "tools": ["middle-tool"]}])
            self.assertEqual((freeze["copies"]["gone_by_tool"], freeze["copies"]["another_base_by_tool"]), ({}, {}))
            # A copy that holds the record's head on another base was diffed from another base: counted
            # by its tool.
            freeze = frozen(middle_now(lambda found: dict(found, base=sha("another base"))))
            self.assertEqual({name: freeze["copies"][name] for name in counted},
                             {"named": 4, "gone": 0, "as_record": 3, "another_head": 0, "another_base": 1})
            self.assertEqual(freeze["copies"]["another_base_by_tool"], {"middle-tool": 1})
            self.assertEqual(freeze["copies"]["on_another_head"], [])
            # A copy GitHub no longer holds is counted by its tool: the case is still frozen, as the
            # earliest and the latest can be read.
            freeze = frozen(middle_now(lambda found: None))
            self.assertEqual({name: freeze["copies"][name] for name in counted},
                             {"named": 4, "gone": 1, "as_record": 3, "another_head": 0, "another_base": 0})
            self.assertEqual(freeze["copies"]["gone_by_tool"], {"middle-tool": 1})
            # The earliest or the latest gone: nothing can say which revisions the published reviews were
            # made on, so the record is refused, and nothing is written.
            for end in (COPIES[0][0], COPIES[2][0]):
                def end_gone(nwo, number, end=end):
                    return None if f"https://github.com/{nwo}/pull/{number}" == end.lower() else github(nwo, number)
                run_dir = prepared()
                with self.subTest(end=end), on_github(lookup=end_gone, martian=martian), self.assertRaises(SystemExit) as stopped:
                    roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
                self.assertEqual(stopped.exception.code, f"octo/cat#1, the benchmark's record of a case: its copy {end}, on which its "
                                 "published reviews were made, is no longer on GitHub. The revisions those reviews describe cannot be read.")
                self.assertFalse((run_dir / "manifest.json").exists())

    def test_every_copy_is_read_from_github_com_in_one_request(self):
        published = {"https://github.com/octo/cat/pull/1": {"reviews": [
            {"tool": "augment", "pr_url": COPIES[0][0]}, {"tool": "other", "pr_url": COPIES[2][0]},
            {"tool": "augment", "pr_url": COPIES[2][0]}, {"tool": "mine", "pr_url": "https://github.com/octo/cat/pull/1"},
            {"tool": "none", "pr_url": None}]}}
        # Every copy the tools' reviews name, each with the tools that reviewed it; not the record itself.
        copies = roster.copies_of(published, "https://github.com/octo/cat/pull/1", "octo/cat")
        self.assertEqual(copies, [
            {"url": COPIES[0][0], "nwo": "code-review-benchmark/octo-cat__augment__pr1__20260101", "number": 1, "tools": ["augment"]},
            {"url": COPIES[2][0], "nwo": "code-review-benchmark/octo-cat__tool__pr1__20260303", "number": 1, "tools": ["augment", "other"]}])
        calls = []
        def answer(data, errors=()):
            return subprocess.CompletedProcess((), 1, stdout=json.dumps({"data": data} | ({"errors": errors} if errors else {})))
        not_found = {"type": "NOT_FOUND", "path": ["c1"], "message": "Could not resolve to a Repository with the name 'x'."}
        def gh(command, **options):
            calls.append(command)
            # `gh` exits 1 where the answer holds an error, and prints the answer all the same.
            return answer({"c0": {"pullRequest": {"baseRefOid": "a" * 40, "headRefOid": "b" * 40}}, "c1": None}, [not_found])
        with patch.dict(os.environ, {"GH_HOST": "github.example.com"}), patch.object(roster.subprocess, "run", gh):
            self.assertEqual(roster.held(copies), [{"base": "a" * 40, "head": "b" * 40}, None])
        self.assertEqual(calls, [["gh", "api", "--hostname", "github.com", "graphql", "-f",
                                  'query={c0: repository(owner: "code-review-benchmark", name: "octo-cat__augment__pr1__20260101") '
                                  '{ pullRequest(number: 1) { baseRefOid headRefOid } } '
                                  'c1: repository(owner: "code-review-benchmark", name: "octo-cat__tool__pr1__20260303") '
                                  '{ pullRequest(number: 1) { baseRefOid headRefOid } }}']])
        self.assertEqual(roster.held([]), [])
        self.assertEqual(len(calls), 1)
        # A copy GitHub holds nothing under its name is gone, with or without an error; any other
        # error, an answer that is not JSON, and a copy without full revisions each stop.
        not_found = {"type": "NOT_FOUND", "path": ["c1"], "message": "Could not resolve to a Repository with the name 'x'."}
        # An answer, the errors in it, what is read of it, and the sentence it ends with where it ends.
        answers = (({"c0": None}, [not_found], [None, None], None),
                   ({"c0": None}, [{"type": "FORBIDDEN", "path": ["c0"], "message": "Resource not accessible by integration"}], None,
                    "GitHub did not return the benchmark's copies of a case: Resource not accessible by integration"),
                   ({"c0": {"pullRequest": {"baseRefOid": "a" * 40, "headRefOid": "b" * 40}}},
                    [{"message": "Something went wrong while executing your query. Please include `X` when contacting support."}], None,
                    "GitHub did not return the benchmark's copies of a case: Something went wrong while executing your query. Please "
                    "include `X` when contacting support."),
                   ({"c0": {"pullRequest": {"baseRefOid": "a", "headRefOid": "b" * 40}}, "c1": None}, [], None,
                    "the copy code-review-benchmark/octo-cat__augment__pr1__20260101#1 does not name full base and head commits"))
        for data, errors, found, stopped in answers:
            with self.subTest(errors=errors, data=data), patch.object(roster.subprocess, "run", lambda command, **options: answer(data, errors)):
                if found is not None:
                    self.assertEqual(roster.held(copies), found)
                else:
                    with self.assertRaises(SystemExit) as ended:
                        roster.held(copies)
                    self.assertEqual(ended.exception.code, stopped)
        with patch.object(roster.subprocess, "run", lambda command, **options: subprocess.CompletedProcess((), 1, stdout="", stderr="gh: Bad credentials (HTTP 401)")), \
                self.assertRaises(SystemExit) as ended:
            roster.held(copies)
        self.assertEqual(ended.exception.code, "GitHub did not answer for the benchmark's copies of a case: gh: Bad credentials (HTTP 401)")

    def test_the_freeze_names_the_models_that_may_judge_on_a_subscription(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # Two subscription judges whose IDs differ only in a slash and an underscore would share a folder.
            # Refused before anything is read, so the run is left unfrozen by it.
            with self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES), own_judges=["a/b", "a_b"])
            self.assertEqual(stopped.exception.code, "judges share a results folder, so would share saved judgments: a/b and a_b")
            self.assertFalse((run_dir / "freeze.json").exists())
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            # Where none is named, it is the rig's own judge.
            self.assertEqual(freeze["own_judges"], ["claude-sonnet-5-5"])
            # A command naming another subscription judge freezes another run directory: it would be
            # refused on one that holds a freeze.
            other = Path(tmp, "other")
            other.mkdir()
            benchmark(other / "martian")
            (other / "assay-pin.json").write_text(json.dumps(PIN))
            (other / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with on_github(martian=other / "martian") as pinned_commit, patch.object(sys, "argv", ["roster.py", str(other), "--own-judge", "claude-opus-4-5", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                roster.main()
            freeze = json.loads((other / "freeze.json").read_text())
            self.assertEqual((freeze["own_judges"], freeze["judges"]), (["claude-opus-4-5"], ["openai/gpt-5.2"]))
            self.assertEqual(out.getvalue().splitlines(), [
                f"50 cases, 173 golden comments, Martian {pinned_commit[:8]}, reviewer Claude Code claude-sonnet-5-5 on the regular tier",
                "revision sources: {'benchmark-copy': 2, 'original-pr': 48}; 2 records hold what the earliest and the latest of their "
                "published copies hold",
                "published copies: 4 named, 4 as their record, 0 gone from GitHub, 0 on another head, 0 on another base",
                "own judge: claude-opus-4-5; 0 rosters checked; overlap not checked"])
            # An ID that is not a plain model ID is refused before anything is read, for either kind of judge.
            for name in ("--own-judge", "--judge"):
                with self.subTest(name=name), patch.object(sys, "argv", ["roster.py", str(run_dir), name, "not a model ID"]), \
                        contextlib.redirect_stderr(io.StringIO()) as printed, self.assertRaises(SystemExit) as stopped:
                    roster.main()
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn("a judge is a plain model ID", printed.getvalue())

    def test_reserved_and_hidden_judge_directories_are_refused(self):
        analysis_dir = str(Path(__file__).resolve().parent / "results/analysis")
        if analysis_dir not in sys.path:
            sys.path.insert(0, analysis_dir)
            self.addCleanup(sys.path.remove, analysis_dir)
        import checks as analysis_checks
        for bad in (".", "..", "./model", "../model", ".hidden", "",
                    "benchmark_data.json", "Benchmark_Data.json", "benchmark/data.json"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as stopped:
                roster.judge_names([bad])
            self.assertIn("invalid judge model ID", str(stopped.exception))
        for bad in (".", "..", ".hidden", "benchmark_data.json", "Benchmark_Data.json"):
            with self.subTest(analysis_bad=bad), self.assertRaises(SystemExit) as stopped:
                analysis_checks.validate_judge_name(bad)
            self.assertIn("invalid MARTIAN_JUDGE folder name", str(stopped.exception))
        # CLI refuses reserved and hidden directory names on both --judge and --own-judge.
        with tempfile.TemporaryDirectory() as tmp:
            for flag in ("--judge", "--own-judge"):
                for bad in (".", "..", ".hidden", "benchmark_data.json", "benchmark/data.json"):
                    with self.subTest(flag=flag, bad=bad), \
                            patch.object(sys, "argv", ["roster.py", tmp, flag, bad]), \
                            contextlib.redirect_stderr(io.StringIO()) as err, \
                            self.assertRaises(SystemExit) as stopped:
                        roster.main()
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIn("cannot name a hidden or reserved directory", err.getvalue())
            # own_judge.py refuses reserved/hidden model IDs even on legacy runs with no frozen own_judges.
            run_dir, martian, rtool, rdata = Scoring().exported(tmp, own_judges=[])
            fr = json.loads((run_dir / "freeze.json").read_text())
            fr.pop("own_judges", None)
            (run_dir / "freeze.json").write_text(json.dumps(fr))
            for bad in (".", "..", ".hidden", "benchmark_data.json", "benchmark/data.json"):
                with self.subTest(own_judge_bad=bad), \
                        patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore", "--model", bad]), \
                        self.assertRaises(SystemExit) as stopped:
                    own_judge.main()
                self.assertIn("invalid judge model ID", str(stopped.exception))
                with self.subTest(own_judge_direct=bad), self.assertRaises(SystemExit) as stopped:
                    own_judge.judge(run_dir, martian, bad, rtool, rdata, argparse.Namespace(concurrency=1, timeout=5))
                self.assertIn("invalid judge model ID", str(stopped.exception))

    def test_endpoint_and_subscription_judges_cannot_share_a_results_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian = Path(tmp, "martian")
            benchmark(martian)
            for ep, sub in (("claude-sonnet-5-5", "claude-sonnet-5-5"),
                            ("anthropic/claude-sonnet-5-5", "anthropic_claude-sonnet-5-5")):
                run_dir = Path(tmp, f"run-{ep.replace('/', '_')}-{sub}")
                run_dir.mkdir()
                (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
                (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
                with self.assertRaises(SystemExit) as stopped:
                    roster.build(run_dir, martian, [], "regular", [ep], own_judges=[sub])
                self.assertIn("endpoint and subscription judges share a results folder", str(stopped.exception))
                self.assertIn(f"{ep} and {sub}", str(stopped.exception))
                self.assertFalse((run_dir / "freeze.json").exists())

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
                with on_github(martian=martian), self.assertRaises(SystemExit):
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

    def test_concurrent_roster_build_is_serialized_by_freeze_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian, run_dir = Path(tmp, "martian"), Path(tmp, "run")
            benchmark(martian)
            run_dir.mkdir()
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # While another process holds freeze.lock, build refuses immediately without writing anything.
            holder = lock_holder(self, run_dir / roster.FREEZE_LOCK)
            with on_github(martian=martian), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", roster.JUDGES)
            self.assertIn("another command is already freezing", str(stopped.exception))
            self.assertFalse((run_dir / "freeze.json").exists())
            self.assertFalse((run_dir / "manifest.json").exists())
            holder.kill()
            holder.wait()

            # If a review appears in the run directory mid-build (while pulling PR revisions),
            # the recheck before publishing refuses to overwrite the directory.
            dropped = [False]

            def pull_dropping_review(nwo, number):
                if not dropped[0]:
                    dropped[0] = True
                    receipts = run_dir / "regular/receipts"
                    receipts.mkdir(parents=True, exist_ok=True)
                    (receipts / "early.json").write_text("{}")
                return github(nwo, number)

            with on_github(pull=pull_dropping_review, martian=martian), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", roster.JUDGES)
            self.assertIn("holds reviews on the regular tier and no freeze", str(stopped.exception))
            self.assertFalse((run_dir / "manifest.json").exists())
            self.assertFalse((run_dir / "freeze.json").exists())

            # Once clean and unlocked, build succeeds and freezes the directory.
            shutil.rmtree(run_dir / "regular")
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", roster.JUDGES)
            self.assertEqual(freeze["cases"], 50)
            self.assertTrue((run_dir / "freeze.json").exists())
            self.assertTrue((run_dir / "manifest.json").exists())

    def test_roster_build_hashes_and_parses_same_development_roster_bytes(self):
        # Finding 6 (c11): a development roster replaced between parsing and hashing must never pair
        # the replacement digest with overlap results computed from the old rows.
        with tempfile.TemporaryDirectory() as tmp:
            martian, run_dir = Path(tmp, "martian"), Path(tmp, "run")
            benchmark(martian)
            run_dir.mkdir()
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            dev_roster = Path(tmp, "dev-roster.json")
            original_bytes = json.dumps([{"nwo": "octo/cat", "pr_number": 1}]).encode()
            replacement_bytes = json.dumps([{"nwo": "octo/cat", "pr_number": 2}]).encode()
            dev_roster.write_bytes(original_bytes)
            real_parse = roster.parse_roster_cases
            swapped = [False]

            def parse_and_swap(data, p):
                rows = real_parse(data, p)
                if not swapped[0] and Path(p) == dev_roster:
                    swapped[0] = True
                    dev_roster.write_bytes(replacement_bytes)
                return rows

            orig_bd_sha = roster.digest(martian / roster.BENCHMARK_DATA)
            orig_gc_sha = roster.digest(martian / "offline/golden_comments")
            mutated_bench = [False]

            def pull_and_mutate_bench(nwo, number):
                if not mutated_bench[0]:
                    mutated_bench[0] = True
                    (martian / roster.BENCHMARK_DATA).write_text("{}")
                    (martian / "offline/golden_comments/one.json").write_text("[]")
                return github(nwo, number)

            with on_github(pull=pull_and_mutate_bench, martian=martian), patch.object(roster, "parse_roster_cases", side_effect=parse_and_swap):
                freeze = roster.build(run_dir, martian, [dev_roster], "regular", roster.JUDGES)
            self.assertTrue(swapped[0])
            self.assertTrue(mutated_bench[0])
            self.assertEqual(freeze["benchmark_sha256"][roster.BENCHMARK_DATA], orig_bd_sha)
            self.assertEqual(freeze["benchmark_sha256"]["offline/golden_comments"], orig_gc_sha)
            overlap_doc = json.loads((run_dir / "overlap.json").read_text())
            self.assertEqual(overlap_doc["rosters"], [{
                "name": "dev-roster.json",
                "sha256": hashlib.sha256(original_bytes).hexdigest(),
                "cases": 1,
            }])
            self.assertNotEqual(overlap_doc["rosters"][0]["sha256"], hashlib.sha256(replacement_bytes).hexdigest())
            self.assertEqual([row["pr_number"] for row in overlap_doc["overlapping"]], [1])
            # Non-list/non-dict JSON rosters are rejected cleanly with SystemExit.
            for bad in ("string", 123, None):
                dev_roster.write_text(json.dumps(bad))
                with self.assertRaises(SystemExit):
                    roster.roster_cases(dev_roster)


    def test_case_insensitive_judge_folder_collisions_are_refused(self):
        # Finding 5 (c12): case-equivalent judge folders collide on case-insensitive filesystems
        # (e.g. default macOS volumes) and must be rejected both within and across judge lists.
        for bad in (["openai/gpt-5.2", "OpenAI/GPT-5.2"], ["A/B", "a_b"]):
            with self.subTest(models=bad), self.assertRaises(SystemExit) as stopped:
                roster.judge_names(bad)
            self.assertIn("judges share a results folder", str(stopped.exception.code))
        with tempfile.TemporaryDirectory() as tmp:
            for idx, (ep, sub) in enumerate((("OpenAI/GPT-5.2", "openai_gpt-5.2"), ("openai/gpt-5.2", "OpenAI_GPT-5.2"), ("Claude-Sonnet-5-5", "claude-sonnet-5-5"))):
                with self.subTest(endpoint=ep, subscription=sub):
                    run_dir = Path(tmp, f"run-{idx}")
                    martian = run_dir / "martian"
                    run_dir.mkdir()
                    benchmark(martian)
                    (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
                    (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
                    with on_github(martian=martian), self.assertRaises(SystemExit) as stopped:
                        roster.build(run_dir, martian, [], "regular", [ep], own_judges=[sub])
                    self.assertIn("endpoint and subscription judges share a results folder", str(stopped.exception.code))
            # Duplicate case-variant subscription judges are also refused before freezing.
            run_dir = Path(tmp, "run-own-dup")
            martian = run_dir / "martian"
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with on_github(martian=martian), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES),
                             own_judges=["Claude-Opus-4-5", "claude-opus-4-5"])
            self.assertIn("judges share a results folder", str(stopped.exception.code))

    def test_unusable_development_roster_rows_are_refused(self):
        # Finding 5 (c17): development rosters that are empty or contain rows without a usable
        # repository+PR number or 40-hex head commit must be refused rather than recording checked=True.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "dev.json")
            bad_rosters = [
                [],
                {"cases": []},
                [{"url": "https://github.com/octo/cat/pull/1"}],
                {"cases": [{"url": "https://github.com/octo/cat/pull/1"}]},
                [{}],
                [{"nwo": "octo/cat"}],
                [{"pr_number": 1}],
                [{"nwo": "octo/cat", "pr_number": 0}],
                [{"nwo": "octo/cat", "pr_number": -5}],
                [{"nwo": "octo/cat", "pr_number": True}],
                [{"nwo": "octo/cat", "pr_number": False}],
                [{"nwo": "octo/cat", "pr_number": ""}],
                [{"nwo": "octo/cat", "pr_number": "0"}],
                [{"nwo": "octo/cat", "pr_number": "abc"}],
                [{"nwo": "octo/cat", "pr_number": "\u0661"}],
                [{"nwo": "not-a-repo", "pr_number": 1}],
                [{"nwo": "https://github.com/octo/cat/pull/1", "pr_number": 1}],
                [{"nwo": "https://gitlab.com/octo/cat", "pr_number": 1}],
                [{"nwo": 123, "repo": "octo/cat", "pr_number": 1}],
                [{"head": "abcdef1"}],
                [{"head": "a" * 39}],
                [{"head": "a" * 41}],
                [{"head": "a" * 63}],
                [{"head": "a" * 65}],
                [{"head": "z" * 40}],
                [{"head": ""}],
                [{"head": 123}],
                [{"base": "a" * 40}],
                [{"nwo": "octo/cat", "pr_number": 1}, {"url": "https://github.com/octo/cat/pull/2"}],
            ]
            for content in bad_rosters:
                path.write_text(json.dumps(content))
                with self.subTest(content=content), self.assertRaises(SystemExit):
                    roster.roster_cases(path)
            # Error names the offending case index when a later row is unusable.
            path.write_text(json.dumps([{"nwo": "octo/cat", "pr_number": 1}, {"url": "https://github.com/octo/cat/pull/2"}]))
            with self.assertRaises(SystemExit) as stopped:
                roster.roster_cases(path)
            self.assertIn("case 1", str(stopped.exception.code))

            # roster.build refuses an unusable URL-only roster and does NOT publish overlap.json or freeze.json.
            martian, run_dir = Path(tmp, "martian"), Path(tmp, "run")
            benchmark(martian)
            run_dir.mkdir()
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            url_only = Path(tmp, "url-only.json")
            url_only.write_text(json.dumps({"cases": [{"url": "https://github.com/octo/cat/pull/1"}]}))
            with on_github(martian=martian), self.assertRaises(SystemExit):
                roster.build(run_dir, martian, [url_only], "regular", ["openai/gpt-5.2"])
            self.assertFalse((run_dir / "overlap.json").exists())
            self.assertFalse((run_dir / "freeze.json").exists())

            # Valid row forms are accepted and match in overlap().
            head_sha = "a" * 40
            # Non-string object whose str() happens to match owner/repo is still refused by _row_pr_id.
            self.assertIsNone(roster._row_pr_id({"nwo": Path("octo/cat"), "pr_number": 1}))
            valid_rows = [
                {"head": head_sha},
                {"head": head_sha.upper()},
                {"head": "c" * 64},
                {"repo": "HTTPS://GitHub.com/Octo/Cat.GIT", "number": "09"},
                {"nwo": " https://github.com/Octo/Cat/ ", "pr_number": 1},
                {"nwo": "", "repo": "octo/cat", "pr_number": None, "number": 2},
                {"nwo": "octo/cat", "pr_number": 3, "head": "short"},
            ]
            path.write_text(json.dumps({"cases": valid_rows}))
            parsed = roster.roster_cases(path)
            self.assertEqual(parsed, valid_rows)
            case_ref = {"nwo": "octo/cat", "pr_number": 9, "head": head_sha, "original": None}
            self.assertEqual(roster.overlap(case_ref, valid_rows[0]), "commit")
            self.assertEqual(roster.overlap(case_ref, valid_rows[1]), "commit")
            self.assertEqual(roster.overlap(case_ref, valid_rows[3]), "repository and PR number")
            case_p2 = {"nwo": "octo/cat", "pr_number": 2, "head": "b" * 40, "original": None}
            self.assertEqual(roster.overlap(case_p2, valid_rows[5]), "repository and PR number")
            case_sha256 = {"nwo": "other/repo", "pr_number": 99, "head": "c" * 64, "original": None}
            self.assertEqual(roster.overlap(case_sha256, valid_rows[2]), "commit")

    def test_roster_verifies_martian_checkout_against_pinned_git_tree(self):
        # Finding 1 (c18): roster.build must verify martian's Git root, HEAD == MARTIAN_COMMIT,
        # and every frozen scored file, golden_comments tree, and published evaluations file
        # byte-for-byte against MARTIAN_COMMIT's Git tree (--no-replace-objects) on a single read.
        with tempfile.TemporaryDirectory() as tmp:
            martian = Path(tmp, "martian")
            published = benchmark(martian)
            urls = sorted(published)
            eval_dir = martian / "offline/results/openai_gpt-5.2"
            eval_dir.mkdir(parents=True)
            eval_file = eval_dir / "evaluations.json"
            eval_bytes = json.dumps({urls[0]: {"other": {"tp": 1, "fp": 0}}}).encode()
            eval_file.write_bytes(eval_bytes)
            pinned = commit_benchmark(martian)

            def fresh_run(name):
                rd = Path(tmp, name)
                rd.mkdir()
                (rd / "assay-pin.json").write_text(json.dumps(PIN))
                (rd / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
                return rd

            pulled = []
            def track_pull(nwo, number):
                pulled.append((nwo, number))
                return github(nwo, number)

            # 1. Clean checkout at MARTIAN_COMMIT succeeds even when offline/.venv exists (as prepare.sh creates)
            #    and even when ambient GIT_DIR points at an unrelated repository.
            venv_py = martian / "offline/.venv/bin/python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n")
            other_repo = Path(tmp, "other-repo")
            other_repo.mkdir()
            (other_repo / "README").write_text("other\n")
            commit_benchmark(other_repo)
            run_ok = fresh_run("run-ok")
            with patch.object(roster, "MARTIAN_COMMIT", pinned),                     patch.object(roster, "pull", track_pull),                     patch.object(roster, "held", lambda copies: held(copies, github)),                     patch.dict(os.environ, {
                        "GIT_DIR": str(other_repo / ".git"),
                        "GIT_WORK_TREE": str(other_repo),
                        "GIT_CONFIG_PARAMETERS": "bogus",
                        "GIT_CONFIG_COUNT": "not-a-number",
                    }):
                freeze = roster.build(run_ok, martian, [], "regular", ["openai/gpt-5.2", "custom/unpub"])
            self.assertEqual(freeze["martian_commit"], pinned)
            self.assertEqual(freeze["benchmark_sha256"][roster.published_evaluations_file("openai_gpt-5.2")],
                             hashlib.sha256(eval_bytes).hexdigest())
            self.assertIsNone(freeze["benchmark_sha256"][roster.published_evaluations_file("custom_unpub")])

            # Helper to assert refusal BEFORE any GitHub pull happens.
            ref_count = [0]
            def assert_refused(target_martian, expected_msg, judges=None, commit_pin=None):
                pulled.clear()
                ref_count[0] += 1
                rd = fresh_run(f"run-ref-{ref_count[0]}")
                with patch.object(roster, "MARTIAN_COMMIT", commit_pin or pinned),                         patch.object(roster, "pull", track_pull),                         patch.object(roster, "held", lambda copies: held(copies, github)),                         self.assertRaises(SystemExit) as stopped:
                    roster.build(rd, target_martian, [], "regular", judges or ["openai/gpt-5.2", "custom/unpub"])
                self.assertIn(expected_msg, str(stopped.exception))
                self.assertEqual(pulled, [])
                self.assertFalse((rd / "freeze.json").exists())

            # 2. Non-Git directory is refused.
            plain = Path(tmp, "plain-martian")
            shutil.copytree(martian, plain, ignore=shutil.ignore_patterns(".git"))
            assert_refused(plain, "not a valid Git checkout")

            # 3. Directory nested inside an outer Git repo (not its own checkout root) is refused.
            outer = Path(tmp, "outer-repo")
            nested = outer / "sub/martian"
            shutil.copytree(martian, nested, ignore=shutil.ignore_patterns(".git"))
            commit_benchmark(outer)
            assert_refused(nested, "not its own Git checkout root")

            # 4. Git checkout at a different commit than MARTIAN_COMMIT is refused.
            assert_refused(martian, "not the pinned commit", commit_pin="1" * 40)

            # 5. Editing any scored file or published evaluations file after checkout is refused.
            for rel in (roster.STEP_JUDGE, roster.STEP_DEDUP, roster.SCORE_PROFILES, roster.BENCHMARK_DATA,
                        "offline/golden_comments/one.json", roster.published_evaluations_file("openai_gpt-5.2")):
                target = martian / rel
                orig = target.read_bytes()
                try:
                    target.write_bytes(orig + b"\n# edited\n")
                    assert_refused(martian, "differs from pinned commit")
                finally:
                    target.write_bytes(orig)

            # 6. Extra untracked file under offline/golden_comments is refused.
            extra_golden = martian / "offline/golden_comments/extra.json"
            try:
                extra_golden.write_text("[]")
                assert_refused(martian, "differs from pinned commit")
            finally:
                extra_golden.unlink(missing_ok=True)

            # 7. Missing pinned file (both under golden_comments and a single SCORED_FILE) is refused.
            for rel in ("offline/golden_comments/two.json", roster.SCORE_PROFILES,
                        roster.published_evaluations_file("openai_gpt-5.2")):
                target = martian / rel
                orig = target.read_bytes()
                try:
                    target.unlink()
                    assert_refused(martian, "differs from pinned commit" if "golden_comments" in rel else "missing")
                finally:
                    target.write_bytes(orig)

            # 8. Unexpected untracked evaluations file for an unpublished custom judge is refused.
            unpub_file = martian / roster.published_evaluations_file("custom_unpub")
            try:
                unpub_file.parent.mkdir(parents=True, exist_ok=True)
                unpub_file.write_text("{}")
                assert_refused(martian, "unexpected file")
            finally:
                shutil.rmtree(unpub_file.parent, ignore_errors=True)

            # 9. Symlinked file in golden_comments, symlinked scored file, or symlinked parent dir is refused.
            sym_g = martian / "offline/golden_comments/link.json"
            try:
                sym_g.symlink_to(martian / "offline/golden_comments/one.json")
                assert_refused(martian, "symlink")
            finally:
                sym_g.unlink(missing_ok=True)
            step_path = martian / roster.STEP_JUDGE
            orig_step = step_path.read_bytes()
            ext = Path(tmp, "ext_step.py")
            ext.write_bytes(orig_step)
            try:
                step_path.unlink()
                step_path.symlink_to(ext)
                assert_refused(martian, "symlink")
            finally:
                step_path.unlink(missing_ok=True)
                step_path.write_bytes(orig_step)
            analysis_dir = martian / "offline/analysis"
            analysis_backup = Path(tmp, "analysis_backup")
            shutil.move(str(analysis_dir), str(analysis_backup))
            try:
                analysis_dir.symlink_to(analysis_backup)
                assert_refused(martian, "symlink")
            finally:
                analysis_dir.unlink(missing_ok=True)
                shutil.move(str(analysis_backup), str(analysis_dir))

            # 10. Git replace ref attempting to spoof MARTIAN_COMMIT's tree is ignored (--no-replace-objects).
            tampered_repo = Path(tmp, "tampered-replace")
            shutil.copytree(martian, tampered_repo)
            (tampered_repo / roster.STEP_JUDGE).write_text("# tampered via replace\n")
            subprocess.run(["git", "-C", str(tampered_repo), "add", roster.STEP_JUDGE], env=_BENCH_GIT_ENV, check=True)
            subprocess.run(["git", "-C", str(tampered_repo), "commit", "-q", "-m", "tampered"], env=_BENCH_GIT_ENV, check=True)
            tampered_sha = subprocess.check_output(["git", "-C", str(tampered_repo), "rev-parse", "HEAD"], env=_BENCH_GIT_ENV).decode().strip()
            subprocess.run(["git", "-C", str(tampered_repo), "checkout", "-q", "--detach", pinned], env=_BENCH_GIT_ENV, check=True)
            subprocess.run(["git", "-C", str(tampered_repo), "replace", pinned, tampered_sha], env=_BENCH_GIT_ENV, check=True)
            (tampered_repo / roster.STEP_JUDGE).write_text("# tampered via replace\n")
            assert_refused(tampered_repo, "differs from pinned commit")

            # 11. Pinned tree containing a symlink entry (mode 120000) is refused.
            sym_repo = Path(tmp, "sym-tree-repo")
            shutil.copytree(martian, sym_repo, ignore=shutil.ignore_patterns(".git"))
            (sym_repo / roster.STEP_JUDGE).unlink()
            (sym_repo / roster.STEP_JUDGE).symlink_to("step2_5_dedup_candidates.py")
            sym_commit = commit_benchmark(sym_repo)
            assert_refused(sym_repo, "unsupported benchmark tree entry", commit_pin=sym_commit)

            # 9b. Symlink replacing offline/golden_comments directory itself is refused.
            gdir = martian / "offline/golden_comments"
            gdir_backup = Path(tmp, "golden_backup")
            shutil.move(str(gdir), str(gdir_backup))
            try:
                gdir.symlink_to(gdir_backup)
                assert_refused(martian, "symlink")
            finally:
                gdir.unlink(missing_ok=True)
                shutil.move(str(gdir_backup), str(gdir))

            # 9c. Symlinked parent dir for an absent custom-judge eval path is refused.
            custom_dir = martian / "offline/results/custom_unpub"
            empty_ext = Path(tmp, "empty_ext")
            empty_ext.mkdir()
            try:
                custom_dir.symlink_to(empty_ext)
                assert_refused(martian, "symlink", judges=["custom/unpub"])
            finally:
                custom_dir.unlink(missing_ok=True)

            # 12. Pinned commit missing a required SCORED_FILE (even with untracked copy on disk) is refused.
            missing_repo = Path(tmp, "missing-scored-repo")
            shutil.copytree(martian, missing_repo, ignore=shutil.ignore_patterns(".git"))
            saved_sp = (missing_repo / roster.SCORE_PROFILES).read_bytes()
            (missing_repo / roster.SCORE_PROFILES).unlink()
            missing_commit = commit_benchmark(missing_repo)
            (missing_repo / roster.SCORE_PROFILES).write_bytes(saved_sp)
            assert_refused(missing_repo, f"is missing {roster.SCORE_PROFILES}", commit_pin=missing_commit)

            # 13. Pinned commit with no files under offline/golden_comments is refused.
            no_gold_repo = Path(tmp, "no-gold-repo")
            shutil.copytree(martian, no_gold_repo, ignore=shutil.ignore_patterns(".git"))
            shutil.rmtree(no_gold_repo / roster.GOLDEN_COMMENTS_DIR)
            no_gold_commit = commit_benchmark(no_gold_repo)
            assert_refused(no_gold_repo, f"holds no files under {roster.GOLDEN_COMMENTS_DIR}", commit_pin=no_gold_commit)

            # 14. Regular file replacing golden_comments dir or directory replacing a scored/eval file is refused.
            for rel, is_dir_case in ((roster.SCORE_PROFILES, True), (roster.published_evaluations_file("openai_gpt-5.2"), True)):
                target = martian / rel
                orig = target.read_bytes()
                try:
                    target.unlink()
                    target.mkdir()
                    assert_refused(martian, "not a regular file")
                finally:
                    shutil.rmtree(target, ignore_errors=True)
                    target.write_bytes(orig)
            shutil.move(str(gdir), str(gdir_backup))
            try:
                gdir.write_text("not a dir")
                assert_refused(martian, "not a directory")
            finally:
                gdir.unlink(missing_ok=True)
                shutil.move(str(gdir_backup), str(gdir))

            # 15. Broken symlink at absent eval path is refused as a symlink (not merely missing/unexpected).
            broken_eval = martian / roster.published_evaluations_file("custom_unpub")
            broken_eval.parent.mkdir(parents=True, exist_ok=True)
            try:
                broken_eval.symlink_to(Path(tmp, "does-not-exist-target"))
                assert_refused(martian, "uses a symlink", judges=["custom/unpub"])
            finally:
                shutil.rmtree(broken_eval.parent, ignore_errors=True)

            # 16. Non-regular file (FIFO) inside offline/golden_comments is refused.
            fifo_path = martian / "offline/golden_comments/pipe"
            try:
                os.mkfifo(fifo_path)
                assert_refused(martian, "non-regular file")
            finally:
                fifo_path.unlink(missing_ok=True)

            # 17. Pinned repo with a subdirectory + non-JSON file under offline/golden_comments succeeds
            #     and ignores nested/non-JSON entries when loading golden cases while still hashing them.
            sub_repo = Path(tmp, "sub-golden-repo")
            shutil.copytree(martian, sub_repo, ignore=shutil.ignore_patterns(".git"))
            (sub_repo / "offline/golden_comments/README.md").write_text("# notes (not JSON)\n")
            nested_dir = sub_repo / "offline/golden_comments/sub"
            nested_dir.mkdir()
            (nested_dir / "nested.json").write_text("not valid json for top-level loader\n")
            sub_commit = commit_benchmark(sub_repo)
            run_sub = fresh_run("run-sub-golden")
            with patch.object(roster, "MARTIAN_COMMIT", sub_commit),                     patch.object(roster, "pull", track_pull),                     patch.object(roster, "held", lambda copies: held(copies, github)):
                sub_freeze = roster.build(run_sub, sub_repo, [], "regular", ["openai/gpt-5.2"])
            self.assertEqual(sub_freeze["cases"], 50)
            self.assertEqual(sub_freeze["benchmark_sha256"][roster.GOLDEN_COMMENTS_DIR],
                             roster.digest(sub_repo / roster.GOLDEN_COMMENTS_DIR))

            # 18. _martian_git converts OSError to SystemExit, and verify_martian_tree rejects malformed ls-tree rows.
            with patch.object(roster.subprocess, "run", side_effect=OSError("git not executable")),                     self.assertRaises(SystemExit) as git_err:
                roster._martian_git(martian, "rev-parse", "HEAD")
            self.assertIn("could not inspect the Martian benchmark Git checkout", str(git_err.exception))

            for bad_tree, msg in (
                (b"malformed-no-tab\0", "unexpected Git tree entry"),
                (b"100644 blob\toffline/analysis/score_profiles.py\0", "unexpected Git tree metadata"),
                (b"100644 tree " + b"0" * 40 + b"\toffline/analysis/score_profiles.py\0", "unsupported benchmark tree entry"),
            ):
                def fake_git(m, *args, _bad=bad_tree):
                    if args[0] == "rev-parse" and "--show-toplevel" in args:
                        return os.fsencode(martian.resolve()) + b"\n"
                    if args[0] == "rev-parse":
                        return pinned.encode() + b"\n"
                    return _bad
                with patch.object(roster, "MARTIAN_COMMIT", pinned),                         patch.object(roster, "_martian_git", fake_git),                         self.assertRaises(SystemExit) as tree_err:
                    roster.verify_martian_tree(martian, ["openai_gpt-5.2"])
                self.assertIn(msg, str(tree_err.exception))

    def test_roster_gh_and_golden_decoding_uses_utf8_under_ascii_locale(self):
        # Finding 4 (c18): roster.pull(), roster.held(), roster.golden_cases(), roster.publish(),
        # and roster.publish_pair() must explicitly use UTF-8 under LC_ALL=C -X utf8=0.
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            stub_gh = bin_dir / "gh"
            stub_gh.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *graphql*)\n"
                "    cat <<'EOF'\n"
                "{\"data\": {\"c0\": {\"pullRequest\": {\"baseRefOid\": \"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\", \"headRefOid\": \"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}}}, \"errors\": [{\"path\": [\"c1\"], \"type\": \"NOT_FOUND\", \"message\": \"café—gone\"}]}\n"
                "EOF\n"
                "    ;;\n"
                "  *)\n"
                "    cat <<'EOF'\n"
                "{\"base\": {\"sha\": \"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}, \"head\": {\"sha\": \"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}, \"title\": \"Fix café — 日本語\", \"body\": \"Body with 🚀 and naïve\"}\n"
                "EOF\n"
                "    ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            stub_gh.chmod(0o755)
            fake_martian = Path(tmp, "martian")
            gc_dir = fake_martian / "offline/golden_comments"
            gc_dir.mkdir(parents=True)
            (gc_dir / "utf8.json").write_bytes(json.dumps([{
                "url": "https://github.com/octo/cat/pull/1",
                "pr_title": "Café — 日本語",
                "comments": [{"comment": "naïve 🚀", "category": "bug"}],
            }], ensure_ascii=False).encode("utf-8"))
            out_dir = Path(tmp, "out")
            out_dir.mkdir()
            rig_dir = Path(__file__).resolve().parent
            rb_dir = rig_dir.parent / "reviewbench-219"
            script = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path[:0] = [{str(rig_dir)!r}, {str(rb_dir)!r}]\n"
                "import roster\n"
                "pr = roster.pull('octo/cat', 1)\n"
                "assert pr['title'] == 'Fix caf\u00e9 \u2014 \u65e5\u672c\u8a9e', pr\n"
                "assert pr['body'] == 'Body with \U0001f680 and na\u00efve', pr\n"
                "h = roster.held([{'nwo': 'octo/cat', 'number': 1}, {'nwo': 'octo/cat', 'number': 2}])\n"
                "assert h == [{'base': 'a'*40, 'head': 'b'*40}, None], h\n"
                f"gc = roster.golden_cases(Path({str(fake_martian)!r}))\n"
                "assert gc[0]['title'] == 'Caf\u00e9 \u2014 \u65e5\u672c\u8a9e', gc\n"
                f"roster.publish(Path({str(out_dir / 'note.txt')!r}), 'Caf\u00e9 \U0001f680')\n"
                f"roster.publish_pair(Path({str(out_dir)!r}), 'pair', '{{\"t\": \"Caf\u00e9\", \"report_generation\": \"' + '1'*64 + '\"}}', '# Caf\u00e9 \u2014 \U0001f680\\nReport generation: `' + '1'*64 + '`\\n', '1'*64)\n"
                f"rec, md, gen = roster.read_report_pair(Path({str(out_dir / 'pair.json')!r}), Path({str(out_dir / 'pair.md')!r}))\n"
                "assert rec['t'] == 'Caf\u00e9' and '\U0001f680' in md and gen == '1'*64, (rec, md, gen)\n"
                f"assert roster.verify_report_pair(Path({str(out_dir / 'pair.json')!r}), Path({str(out_dir / 'pair.md')!r}), rec) == '1'*64\n"
                f"Path({str(out_dir / 'plain.json')!r}).write_bytes(b'{{\"t\": \"Caf\\xc3\\xa9\", \"report_generation\": \"' + b'2'*64 + b'\"}}')\n"
                f"Path({str(out_dir / 'plain.md')!r}).write_bytes(b'# Caf\\xc3\\xa9 \\xe2\\x80\\x94 \\xf0\\x9f\\x9a\\x80\\nReport generation: `' + b'2'*64 + b'`\\n')\n"
                f"rec2, md2, gen2 = roster.read_report_pair(Path({str(out_dir / 'plain.json')!r}), Path({str(out_dir / 'plain.md')!r}))\n"
                "assert rec2['t'] == 'Caf\u00e9' and '\U0001f680' in md2 and gen2 == '2'*64, (rec2, md2, gen2)\n"
                f"roster.publish_export_pair(Path({str(out_dir)!r}), '{{\"t\": \"Caf\u00e9 \U0001f680\"}}\\n', '{{\"k\": \"Caf\u00e9 \u2014 \U0001f680\"}}\\n', '2'*64)\n"
                "print('UTF8_OK')\n"
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith("LC_") and k not in ("LANG", "PYTHONUTF8")}
            env.update({"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"})
            res = subprocess.run([sys.executable, "-X", "utf8=0", "-c", script], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout!r} stderr={res.stderr!r}")
            self.assertIn("UTF8_OK", res.stdout)
            self.assertEqual((out_dir / "note.txt").read_text(encoding="utf-8"), "Café 🚀")
            self.assertEqual((out_dir / "pair.md").read_text(encoding="utf-8"), f"# Café — 🚀\nReport generation: `{'1'*64}`\n")
            self.assertEqual((out_dir / "export.json").read_text(encoding="utf-8"), '{"t": "Café 🚀"}\n')
            self.assertEqual((out_dir / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), '{"k": "Café — 🚀"}\n')

    def test_refreeze_refused_for_surviving_findings_attempts_and_reviewer_tie(self):
        # Finding 2 (c19): losing freeze.json and convenience receipts/ must not permit a refreeze
        # when published findings/, authoritative attempts/, or reviewer-bound.json survive.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            def asked(*_a, **_kw):
                raise AssertionError("roster.build must refuse before contacting GitHub")

            # 1. Surviving published findings/ without receipts/ or freeze.json (refused before acquiring freeze.lock).
            (run_dir / "mid/findings").mkdir(parents=True)
            (run_dir / "mid/findings/octo_cat_1-aaaaaaaa.json").write_text("{}")
            with patch.object(roster, "pull", asked), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertIn("holds reviews on the mid tier and no freeze", str(stopped.exception.code))
            self.assertFalse((run_dir / "freeze.json").exists())
            self.assertFalse((run_dir / "freeze.lock").exists())
            shutil.rmtree(run_dir / "mid")

            # 2. Surviving authoritative attempts/<key>/<attempt>.json without findings/ or receipts/.
            (run_dir / "regular/attempts/octo_cat_1-aaaaaaaa").mkdir(parents=True)
            (run_dir / "regular/attempts/octo_cat_1-aaaaaaaa/1.json").write_text("{}")
            with patch.object(roster, "pull", asked), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertIn("holds reviews on the regular tier and no freeze", str(stopped.exception.code))
            self.assertFalse((run_dir / "freeze.json").exists())
            shutil.rmtree(run_dir / "regular")

            # 3. Surviving reviewer-bound.json without any tier artifacts or freeze.json.
            (run_dir / "reviewer-bound.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with patch.object(roster, "pull", asked), self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertIn("holds a reviewer tie (`reviewer-bound.json`) and no freeze", str(stopped.exception.code))
            self.assertFalse((run_dir / "freeze.json").exists())
            (run_dir / "reviewer-bound.json").unlink()

            # 4. TOCTOU race: if a review writes findings/ after the pre-lock check and before freezing(run)
            #    completes, _build_locked's second _check_unfrozen inside the lock must still refuse.
            real_freezing = roster.freezing

            @contextlib.contextmanager
            def racing_freezing(target_run):
                with real_freezing(target_run):
                    (target_run / "max/findings").mkdir(parents=True, exist_ok=True)
                    (target_run / "max/findings/race.json").write_text("{}")
                    yield

            with patch.object(roster, "freezing", racing_freezing), patch.object(roster, "pull", asked), \
                    self.assertRaises(SystemExit) as stopped:
                roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertIn("holds reviews on the max tier and no freeze", str(stopped.exception.code))
            self.assertFalse((run_dir / "freeze.json").exists())
            shutil.rmtree(run_dir / "max")

            # 5. Once all review artifacts and reviewer tie are gone, freezing succeeds.
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES))
            self.assertEqual(freeze["cases"], 50)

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
        self.urls = [case["golden_url"] for case in json.loads((self.run / "golden.json").read_text())]
        self.published = {url: {"pr_title": "T", "original_url": None, "source_repo": "cat",
                                "golden_comments": [{"comment": "golden"}], "golden_source_file": "one.json",
                                "az_comment": None, "reviews": [{"tool": "other", "review_comments": []}]} for url in self.urls}
        self.agent = "assay-regular-claude-sonnet-5-5"
        self.key = export.key_of(self.manifest[0])
        (self.run / "overlap.json").write_text(json.dumps({"rosters": [], "overlapping": [], "overlap_free": [0, 1]}) + "\n")
        (self.run / "martian/offline/results").mkdir(parents=True)
        data = self.run / "martian/offline/results/benchmark_data.json"
        data.write_text(json.dumps(self.published))
        # As a prepared run's freeze holds it: with a digest of the benchmark's published data.
        (self.run / "freeze.json").write_text(json.dumps({
            "tier": "regular", "reviewer": {"model": "claude-sonnet-5-5"}, "judges": ["openai/gpt-5.2"],
            "assay_commit": COMMIT, "benchmark_sha256": {roster.BENCHMARK_DATA: hashlib.sha256(data.read_bytes()).hexdigest()},
            "manifest_sha256": sha((self.run / "manifest.json").read_text()), "golden_sha256": sha((self.run / "golden.json").read_text()),
            "overlap_sha256": sha((self.run / "overlap.json").read_text())}))
        self.golden = export.golden_urls(self.run)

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

    def test_each_frozen_file_is_parsed_from_the_bytes_that_were_checked(self):
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 3, "title": "Null", "message": "x is None."}], self.agent)
        reviewed(self.run, export.key_of(self.manifest[1]), [], self.agent)
        # The manifest, golden links, and benchmark data are each hashed and parsed from the same
        # bytes after check_freeze. Each is replaced right after check_freeze by another's content,
        # to be restored before the scorer looked.
        for after, path, refused in ((export.check_freeze, self.run / "manifest.json", "the roster differs from the frozen manifest"),
                                     (export.check_freeze, self.run / "golden.json", "the golden links differ from the freeze"),
                                     (export.check_freeze, self.run / "martian/offline/results/benchmark_data.json",
                                      f"the benchmark file {roster.BENCHMARK_DATA} differs from the freeze")):
            before = path.read_text()
            other = json.loads(before)
            other = other[::-1] if isinstance(other, list) else dict(list(other.items())[:-1])
            def swapped(*args, after=after, path=path, **options):
                found = after(*args, **options)
                path.write_text(json.dumps(other))
                return found
            with self.subTest(file=path.name), patch.object(export, after.__name__, swapped), \
                    patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()) as out, \
                    self.assertRaises(SystemExit) as stopped:
                export.main()
            self.assertEqual(stopped.exception.code, f"cannot export this run: {refused}")
            self.assertEqual(out.getvalue(), "")
            self.assertFalse((self.run / "scoring").exists())
            path.write_text(before)
        # Each back in place, the export is made from the bytes that were checked.
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        report = json.loads((self.run / "export.json").read_text())
        self.assertEqual((report["reviewed"], report["comments"]), (2, 1))
        data = json.loads((self.run / "scoring/results/benchmark_data.json").read_text())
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


    def test_export_refuses_mismatched_assay_pin_and_mismatched_receipt_model(self):
        # Replacement assay-pin.json + matching replacement review from another Assay commit:
        # export must require assay-pin.json to match freeze.json rather than verifying against
        # the replacement pin and labeling the export with the frozen commit.
        other_commit = "9" * 40
        other_pin = {"commit": other_commit, "tag": None, "blobs": {}}
        (self.run / "assay-pin.json").write_text(json.dumps(other_pin))
        for case in self.manifest:
            report = {"state": "reviewed", "findings": [{"path": "src/a.py", "line": 3, "title": "T", "message": "M."}],
                      "benchmark": {"model": "claude-sonnet-5-5", "requested_tier": "regular",
                                    "assay_commit": other_commit, "assay_tag": None}}
            review_output.record_review(self.run / "regular", export.key_of(case), report,
                                        {"repo": "r", "base": "b", "head": "h", "pr_number": 1}, self.agent)
        with self.assertRaisesRegex(ValueError, "not the frozen Assay revision"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        with patch.object(sys, "argv", ["export.py", str(self.run)]), self.assertRaises(SystemExit) as stopped:
            export.main()
        self.assertIn("not the frozen Assay revision", str(stopped.exception))
        # Mismatched assay_tag when freeze records assay_tag is also refused.
        fr = json.loads((self.run / "freeze.json").read_text())
        fr["assay_tag"] = "v0.13.0"
        (self.run / "freeze.json").write_text(json.dumps(fr))
        (self.run / "assay-pin.json").write_text(json.dumps(PIN))  # tag=None != v0.13.0
        with self.assertRaisesRegex(ValueError, "not the frozen Assay tag"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        fr.pop("assay_tag")
        (self.run / "freeze.json").write_text(json.dumps(fr))
        # Receipt from another model at the same Assay commit and tier is also refused.
        opus_agent = "assay-regular-claude-opus-4-5"
        for case in self.manifest:
            report = {"state": "reviewed", "findings": [], "benchmark": {
                "model": "claude-opus-4-5", "requested_tier": "regular", "assay_commit": COMMIT, "assay_tag": None}}
            review_output.record_review(self.run / "regular", export.key_of(case), report,
                                        {"repo": "r", "base": "b", "head": "h", "pr_number": 1}, opus_agent)
        with self.assertRaisesRegex(ValueError, "not the frozen reviewer"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")

    def test_export_serializes_publication_and_refuses_stale_snapshot_under_lock(self):
        # 1. Partial review exists; partial exporter reads snapshot, pauses before publishing(run).
        #    Meanwhile the second review lands and a complete export publishes.
        #    When the partial exporter enters publishing(run), it must refuse and leave the complete
        #    export's benchmark_data.json and export.json intact.
        reviewed(self.run, export.key_of(self.manifest[0]), [{"path": "src/a.py", "line": 3, "title": "A", "message": "One."}], self.agent)
        real_pub = export.publishing
        injected = {"done": False}
        @contextlib.contextmanager
        def racing_pub(run):
            if not injected["done"]:
                injected["done"] = True
                reviewed(self.run, export.key_of(self.manifest[1]), [{"path": "src/b.py", "line": 5, "title": "B", "message": "Two."}], self.agent)
                with patch.object(export, "publishing", real_pub), patch.object(sys, "argv", ["export.py", str(self.run)]),                         contextlib.redirect_stdout(io.StringIO()):
                    export.main()
            with real_pub(run):
                yield
        with patch.object(export, "publishing", racing_pub),                 patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]),                 self.assertRaises(SystemExit) as stopped:
            export.main()
        self.assertIn("reviews changed while this export was being built; nothing was written", str(stopped.exception))
        # The complete export remains intact and consistent.
        summary = json.loads((self.run / "export.json").read_text())
        self.assertEqual((summary["reviewed"], summary["comments"]), (2, 2))
        self.assertEqual(summary["data_sha256"], hashlib.sha256((self.run / "scoring/results/benchmark_data.json").read_bytes()).hexdigest())
        # 2. Holding results.lock blocks a concurrent exporter until released.
        holder = lock_holder(self, self.run / "results.lock")
        done = threading.Event()
        def run_export():
            with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
                export.main()
            done.set()
        worker = threading.Thread(target=run_export)
        worker.start()
        self.addCleanup(worker.join)
        self.assertFalse(done.wait(0.3))
        holder.kill()
        holder.wait()
        self.assertTrue(done.wait(20))

    def test_export_refuses_swap_and_restore_candidate_during_export(self):
        # Finding 1 (c15): reviews_sha256 is computed from the exact candidate bytes passed to
        # verify_candidate, so substituting a valid candidate+receipt during export and restoring
        # the original before the final lock recheck cannot match the digest.
        key2 = export.key_of(self.manifest[1])
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 3, "title": "Orig", "message": "Original finding."}], self.agent)
        reviewed(self.run, key2, [], self.agent)
        findings0 = self.run / "regular/findings" / f"{self.key}.json"
        receipt0 = self.run / "regular/receipts" / f"{self.key}.json"
        orig_findings = findings0.read_bytes()
        orig_receipt = receipt0.read_bytes()

        # Also check return_digest=True matches reviews_digest on complete and partial runs.
        t3 = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5")
        self.assertEqual(len(t3), 3)
        tool, data, states, digest = export.benchmark_data(
            self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", return_digest=True
        )
        self.assertEqual(digest, export.reviews_digest(self.run, "regular"))
        self.assertEqual(tool, t3[0])

        # Create a second valid candidate+receipt pair for case 0 in place, snapshot its bytes, then restore original.
        reviewed(self.run, self.key, [{"path": "src/a.py", "line": 9, "title": "Sub", "message": "Substituted finding."}], self.agent)
        sub_findings = findings0.read_bytes()
        sub_receipt = receipt0.read_bytes()
        self.assertNotEqual(sub_findings, orig_findings)

        # Start export with substitute on disk so benchmark_data reads & verifies the substitute,
        # then restore original before the final under-lock recheck.
        real_verify = export.verify_candidate
        def verify_then_restore(directory, key, raw, pin):
            res = real_verify(directory, key, raw, pin)
            if key == self.key:
                findings0.write_bytes(orig_findings)
                receipt0.write_bytes(orig_receipt)
            return res

        with patch.object(export, "verify_candidate", verify_then_restore), \
                patch.object(sys, "argv", ["export.py", str(self.run)]), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as stopped:
            export.main()
        self.assertIn("reviews changed while this export was being built", str(stopped.exception))
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((self.run / "export.json").exists())
        self.assertFalse((self.run / "scoring/results/benchmark_data.json").exists())

        # Partial run with a missing findings file also matches reviews_digest.
        findings0.unlink()
        _, _, _, partial_digest = export.benchmark_data(
            self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", complete=False, return_digest=True
        )
        self.assertEqual(partial_digest, export.reviews_digest(self.run, "regular"))

    def test_export_passes_original_freeze_snapshot_to_all_frozen_reads(self):
        # Finding 3 (c16): swapping freeze.json together with golden.json, manifest.json, or
        # benchmark_data.json between check_freeze and the read (then restoring before publication)
        # must be refused because every frozen input read validates against the original freeze.
        orig_freeze_bytes = (self.run / "freeze.json").read_bytes()
        orig_golden_bytes = (self.run / "golden.json").read_bytes()
        orig_manifest_bytes = (self.run / "manifest.json").read_bytes()
        bd_path = self.run / "martian/offline/results/benchmark_data.json"
        orig_bd_bytes = bd_path.read_bytes()
        orig_freeze = json.loads(orig_freeze_bytes)

        # 1. Swap freeze.json + golden.json together right after check_freeze, restore before publishing.
        swapped_golden = list(reversed(json.loads(orig_golden_bytes)))
        swapped_golden_bytes = json.dumps(swapped_golden).encode()
        alt_freeze_golden = dict(orig_freeze, golden_sha256=hashlib.sha256(swapped_golden_bytes).hexdigest())
        real_check = export.check_freeze
        real_golden = export.golden_urls
        def swap_after_check(run_dir, martian):
            res = real_check(run_dir, martian)
            (run_dir / "freeze.json").write_text(json.dumps(alt_freeze_golden))
            (run_dir / "golden.json").write_bytes(swapped_golden_bytes)
            return res
        def restore_after_golden(run_dir, freeze=None):
            try:
                return real_golden(run_dir, freeze=freeze)
            finally:
                (run_dir / "freeze.json").write_bytes(orig_freeze_bytes)
                (run_dir / "golden.json").write_bytes(orig_golden_bytes)
        try:
            with patch.object(export, "check_freeze", swap_after_check), \
                    patch.object(export, "golden_urls", restore_after_golden), \
                    patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), \
                    self.assertRaises(SystemExit) as stopped:
                export.main()
            self.assertIn("golden links differ from the freeze", str(stopped.exception))
            self.assertFalse((self.run / "export.json").exists())
        finally:
            (self.run / "freeze.json").write_bytes(orig_freeze_bytes)
            (self.run / "golden.json").write_bytes(orig_golden_bytes)

        # 2. Swap freeze.json + manifest.json together during benchmark_data(), restore after.
        swapped_manifest = list(reversed(json.loads(orig_manifest_bytes)))
        swapped_manifest_bytes = json.dumps(swapped_manifest).encode()
        alt_freeze_manifest = dict(orig_freeze, manifest_sha256=hashlib.sha256(swapped_manifest_bytes).hexdigest())
        try:
            (self.run / "freeze.json").write_text(json.dumps(alt_freeze_manifest))
            (self.run / "manifest.json").write_bytes(swapped_manifest_bytes)
            with self.assertRaisesRegex(ValueError, "roster differs from the frozen manifest"):
                export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5",
                                      freeze=orig_freeze, return_digest=True)
            with self.assertRaisesRegex(ValueError, "roster differs from the frozen manifest"):
                export.reviews_digest(self.run, "regular", freeze=orig_freeze)
        finally:
            (self.run / "freeze.json").write_bytes(orig_freeze_bytes)
            (self.run / "manifest.json").write_bytes(orig_manifest_bytes)

        # 3. Swap freeze.json + benchmark_data.json together after check_freeze -> refused by frozen_json.
        alt_bd = dict(list(json.loads(orig_bd_bytes).items())[:-1])
        alt_bd_bytes = json.dumps(alt_bd).encode()
        alt_bm = dict(orig_freeze["benchmark_sha256"], **{roster.BENCHMARK_DATA: hashlib.sha256(alt_bd_bytes).hexdigest()})
        alt_freeze_bd = dict(orig_freeze, benchmark_sha256=alt_bm)
        def swap_bd_after_check(run_dir, martian):
            res = real_check(run_dir, martian)
            (run_dir / "freeze.json").write_text(json.dumps(alt_freeze_bd))
            bd_path.write_bytes(alt_bd_bytes)
            return res
        try:
            with patch.object(export, "check_freeze", swap_bd_after_check), \
                    patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), \
                    self.assertRaises(SystemExit) as stopped:
                export.main()
            self.assertIn(f"{roster.BENCHMARK_DATA} differs from the freeze", str(stopped.exception))
            self.assertFalse((self.run / "export.json").exists())
        finally:
            (self.run / "freeze.json").write_bytes(orig_freeze_bytes)
            bd_path.write_bytes(orig_bd_bytes)

        # 4. Under publishing(run), swapping freeze.json + manifest.json after fresh=check_freeze is refused.
        calls = [0]
        def swap_on_second_check(run_dir, martian):
            calls[0] += 1
            res = real_check(run_dir, martian)
            if calls[0] == 2:
                (run_dir / "freeze.json").write_text(json.dumps(alt_freeze_manifest))
                (run_dir / "manifest.json").write_bytes(swapped_manifest_bytes)
            return res
        try:
            with patch.object(export, "check_freeze", swap_on_second_check), \
                    patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), \
                    self.assertRaises(SystemExit) as stopped:
                export.main()
            self.assertIn("roster differs from the frozen manifest", str(stopped.exception))
            self.assertFalse((self.run / "export.json").exists())
        finally:
            (self.run / "freeze.json").write_bytes(orig_freeze_bytes)
            (self.run / "manifest.json").write_bytes(orig_manifest_bytes)

    def test_export_and_resume_verify_receipt_prompt_limit_provenance(self):
        # Finding 2 (c18): export.py (and run.verify_existing_candidate on resume) must validate
        # receipt prompt-limit provenance so a review from another prompt limit (e.g. 40k copied into
        # a 6k run) cannot be exported or skipped under the destination run's prompt limit.
        second = export.key_of(self.manifest[1])
        base_freeze = json.loads((self.run / "freeze.json").read_text())

        def set_freeze(tier="regular", limit=None, provider="claude"):
            fr = dict(base_freeze, tier=tier, reviewer={"provider": provider, "model": "claude-sonnet-5-5"})
            if limit is None:
                fr.pop("max_input_tokens", None)
            else:
                fr["max_input_tokens"] = limit
            (self.run / "freeze.json").write_text(json.dumps(fr))
            return fr

        def write_case(key, tier="regular", *, bench_limit=review_output.UNSAID, base_input=review_output.UNSAID,
                       top_max=review_output.UNSAID, top_prompt=review_output.UNSAID, provider="Claude Code"):
            agent = review_output.agent_name(tier, "claude-sonnet-5-5")
            bench = {"model": "claude-sonnet-5-5", "requested_tier": tier, "assay_commit": COMMIT, "assay_tag": None}
            if provider is not None:
                bench["provider"] = provider
            if bench_limit is not review_output.UNSAID:
                bench["prompt_limit"] = bench_limit
            report = {"state": "reviewed", "findings": [], "benchmark": bench}
            if base_input is not review_output.UNSAID:
                report["base_input_tokens"] = base_input
            if top_max is not review_output.UNSAID:
                report["max_input_tokens"] = top_max
            if top_prompt is not review_output.UNSAID:
                report["prompt_limit"] = top_prompt
            review_output.record_review(
                self.run / tier, key, report,
                {"repo": "octo/cat", "base": "a" * 40, "head": "b" * 40, "pr_number": 4}, agent,
            )

        # 1. 40k review (benchmark.prompt_limit=40000) copied into 6k frozen run is refused.
        fr = set_freeze(limit=6000)
        write_case(self.key, bench_limit=6000, base_input=6000)
        write_case(second, bench_limit=40000, base_input=40000)
        with self.assertRaisesRegex(ValueError, "ran within prompt limit 40000, not the frozen limit 6000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr)

        # 2. 40k review (benchmark.prompt_limit=40000) copied into unfrozen default run (max_input_tokens=None) is refused.
        fr_none = set_freeze(limit=None)
        write_case(self.key, bench_limit=None, base_input=6000)
        write_case(second, bench_limit=40000, base_input=40000)
        with self.assertRaisesRegex(ValueError, "ran within prompt limit 40000, not the frozen limit None"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_none)

        # 3. Unfrozen review (benchmark.prompt_limit=None) copied into 40k frozen run is refused.
        fr_40k = set_freeze(limit=40000)
        write_case(self.key, bench_limit=40000, base_input=40000)
        write_case(second, bench_limit=None, base_input=6000)
        with self.assertRaisesRegex(ValueError, "ran within prompt limit None, not the frozen limit 40000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_40k)

        # 4. Legacy 40k receipt (no benchmark.prompt_limit, base_input_tokens=40000) in 6k frozen run is refused.
        fr_6k = set_freeze(limit=6000)
        write_case(self.key, base_input=6000)
        write_case(second, base_input=40000)
        with self.assertRaisesRegex(ValueError, "configured with base prompt limit 40000, not the frozen limit 6000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)

        # 5. Legacy 40k receipt mixed with legacy 6k receipt in unfrozen run (max_input_tokens=None) is refused.
        fr_none = set_freeze(limit=None)
        with self.assertRaisesRegex(ValueError, r"conflicting base prompt limits \[6000, 40000\]"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_none)

        # 6. Partial base prompt limit recording in unfrozen run (one records 6000, other records none) is refused.
        write_case(second)
        with self.assertRaisesRegex(ValueError, "some reviews record base prompt limit 6000 while others record none"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_none)

        # 7. Missing provenance on a frozen-limit run (neither benchmark.prompt_limit nor base_input_tokens) is refused.
        fr_6k = set_freeze(limit=6000)
        with self.assertRaisesRegex(ValueError, "records no prompt-limit provenance"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)

        # 8. Inconsistent receipt where benchmark.prompt_limit matches freeze (6000) but base_input_tokens is 40000 is refused.
        write_case(second, bench_limit=6000, base_input=40000)
        with self.assertRaisesRegex(ValueError, "configured with base prompt limit 40000, not the frozen limit 6000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)

        # 9. Regular-tier fallback to top-level max_input_tokens / prompt_limit rejects mismatches and conflicts, accepts match.
        write_case(self.key, top_max=6000, top_prompt=40000)
        write_case(second, top_max=6000)
        with self.assertRaisesRegex(ValueError, "conflicting max_input_tokens 6000 and prompt_limit 40000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)
        write_case(self.key, top_max=6000, top_prompt=6000)
        tool, _, _ = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)
        self.assertEqual(tool, self.agent)

        # 10. Mid-tier uses base_input_tokens (not doubled max_input_tokens=80000) and refuses missing base_input_tokens.
        fr_mid = set_freeze(tier="mid", limit=40000)
        write_case(self.key, tier="mid", base_input=40000, top_max=80000, top_prompt=70000)
        write_case(second, tier="mid", top_max=40000)
        with self.assertRaisesRegex(ValueError, "records no prompt-limit provenance"):
            export.benchmark_data(self.run, self.published, self.golden, "mid", "claude-sonnet-5-5", freeze=fr_mid)
        write_case(second, tier="mid", base_input=40000, top_max=80000, top_prompt=70000)
        tool_mid, _, _ = export.benchmark_data(self.run, self.published, self.golden, "mid", "claude-sonnet-5-5", freeze=fr_mid)
        self.assertEqual(tool_mid, "assay-mid-claude-sonnet-5-5")

        # 11. Invalid types (bool, 0, negative, str) in freeze or receipt prompt-limit fields are refused.
        for bad in (True, 0, -5, "6000"):
            with self.subTest(bad_freeze=bad), self.assertRaisesRegex(ValueError, "invalid max_input_tokens"):
                roster.verify_receipt_prompt_limit("k", {"benchmark": {}}, "regular", bad)
            with self.subTest(bad_bench=bad), self.assertRaisesRegex(ValueError, "invalid benchmark.prompt_limit"):
                roster.verify_receipt_prompt_limit("k", {"benchmark": {"prompt_limit": bad}}, "regular", 6000)
            with self.subTest(bad_base=bad), self.assertRaisesRegex(ValueError, "invalid base_input_tokens"):
                roster.verify_receipt_prompt_limit("k", {"benchmark": {}, "base_input_tokens": bad}, "regular", 6000)
            with self.subTest(bad_max=bad), self.assertRaisesRegex(ValueError, "invalid max_input_tokens"):
                roster.verify_receipt_prompt_limit("k", {"benchmark": {}, "max_input_tokens": bad}, "regular", 6000)

        # 10b. Max-tier also ignores top-level max_input_tokens/prompt_limit, and regular-tier fallback checks prompt_limit alone and False/float.
        fr_max = set_freeze(tier="max", limit=40000)
        write_case(self.key, tier="max", top_max=40000, top_prompt=40000)
        write_case(second, tier="max", base_input=40000)
        with self.assertRaisesRegex(ValueError, "records no prompt-limit provenance"):
            export.benchmark_data(self.run, self.published, self.golden, "max", "claude-sonnet-5-5", freeze=fr_max)
        fr_6k = set_freeze(limit=6000)
        write_case(self.key, top_prompt=40000)
        write_case(second, top_prompt=6000)
        with self.assertRaisesRegex(ValueError, "configured with base prompt limit 40000, not the frozen limit 6000"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)
        with self.assertRaisesRegex(ValueError, "invalid prompt_limit"):
            roster.verify_receipt_prompt_limit("k", {"benchmark": {}, "prompt_limit": False}, "regular", 6000)
        with self.assertRaisesRegex(ValueError, "invalid max_input_tokens"):
            roster.verify_receipt_prompt_limit("k", {"benchmark": {}}, "regular", 6000.0)

        # 12. Mismatched reviewer provider (including explicit None) is refused by export; allow-incomplete still validates present receipts.
        fr_6k = set_freeze(limit=6000, provider="claude")
        write_case(self.key, bench_limit=6000, base_input=6000, provider="Codex CLI")
        write_case(second, bench_limit=6000, base_input=6000, provider="Claude Code")
        with self.assertRaisesRegex(ValueError, "provider 'Codex CLI', not the frozen reviewer provider 'Claude Code'"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)
        # Explicit None provider is also refused.
        write_case(self.key, bench_limit=6000, base_input=6000, provider="Claude Code")
        raw_r = json.loads((self.run / "regular/receipts" / f"{self.key}.json").read_text())
        raw_r["benchmark"]["provider"] = None
        review_output.record_review(
            self.run / "regular", self.key, raw_r,
            {"repo": "octo/cat", "base": "a" * 40, "head": "b" * 40, "pr_number": 4}, self.agent,
        )
        with self.assertRaisesRegex(ValueError, "provider None, not the frozen reviewer provider 'Claude Code'"):
            export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", complete=False, freeze=fr_6k)

        # 12b. Matching benchmark.prompt_limit with omitted base_input_tokens is accepted (returns None),
        #      and legacy receipts omitting benchmark.provider still export when freeze names a provider.
        self.assertIsNone(roster.verify_receipt_prompt_limit("k", {"benchmark": {"prompt_limit": 6000}}, "regular", 6000))
        write_case(self.key, bench_limit=6000, base_input=6000, provider=None)
        write_case(second, bench_limit=6000, base_input=6000, provider=None)
        tool_legacy_prov, _, _ = export.benchmark_data(self.run, self.published, self.golden, "regular", "claude-sonnet-5-5", freeze=fr_6k)
        self.assertEqual(tool_legacy_prov, self.agent)

        # 13. Matching 6k receipts succeed on export.main(), and run.verify_existing_candidate refuses a 40k copy on 6k resume.
        write_case(self.key, bench_limit=6000, base_input=6000, provider="Claude Code")
        with patch.object(sys, "argv", ["export.py", str(self.run)]), contextlib.redirect_stdout(io.StringIO()):
            export.main()
        self.assertEqual(json.loads((self.run / "export.json").read_text())["max_input_tokens"], 6000)
        write_case(self.key, bench_limit=40000, base_input=40000, provider="Claude Code")
        findings_path = self.run / "regular/findings" / f"{self.key}.json"
        run.stop.clear()
        with patch.object(run, "root", self.run), patch.object(run, "tier", "regular"),                 self.assertRaisesRegex(RuntimeError, "ran within prompt limit 40000, not the frozen limit 6000"):
            run.verify_existing_candidate(0, self.key, findings_path, PIN, "claude-sonnet-5-5", expected_limit=6000)
        self.assertTrue(run.stop.is_set())
        run.stop.clear()

    def test_publish_export_pair_atomic_switch_legacy_migration_and_failure_preservation(self):
        # Finding 3 (c19): export.json and scoring/results/benchmark_data.json must switch atomically
        # through a single .export.current generation symlink so no failure leaves a torn export pair.
        orig_ensure = roster._ensure_symlink
        orig_replace = roster.os.replace

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Fresh first publish interrupted between export.json symlink and benchmark_data.json symlink
            #    leaves neither file readable and cleans up its staged generation.
            d1 = Path(tmp, "fresh")
            d1.mkdir()
            s1, b1 = '{"version": 1}\n', '{"k": 1}\n'
            g1 = hashlib.sha256((s1 + "\n" + b1).encode("utf-8")).hexdigest()

            def fail_on_data_link(link_path, target):
                if Path(link_path).name == "benchmark_data.json":
                    raise KeyboardInterrupt("interrupted after export.json symlink")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_data_link), self.assertRaises(KeyboardInterrupt):
                roster.publish_export_pair(d1, s1, b1, g1)
            self.assertFalse((d1 / "export.json").exists())
            self.assertFalse((d1 / "scoring/results/benchmark_data.json").exists())
            self.assertFalse((d1 / ".export.current").is_symlink())
            self.assertEqual(list((d1 / ".export.generations").iterdir()), [])

            # Retrying installs both public symlinks before flipping .export.current atomically.
            events = []

            def trace_ensure(link_path, target):
                events.append(("ensure", Path(link_path).name))
                return orig_ensure(link_path, target)

            def trace_replace(src, dst):
                if Path(dst).name == ".export.current":
                    events.append(("replace", ".export.current"))
                return orig_replace(src, dst)

            with patch.object(roster, "_ensure_symlink", side_effect=trace_ensure), \
                    patch.object(roster.os, "replace", side_effect=trace_replace):
                roster.publish_export_pair(d1, s1, b1, g1)
            self.assertLess(events.index(("ensure", "benchmark_data.json")), events.index(("replace", ".export.current")))
            self.assertTrue(roster._is_canonical_export_pair(d1))
            self.assertEqual((d1 / "export.json").read_text(encoding="utf-8"), s1)
            self.assertEqual((d1 / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), b1)
            self.assertEqual(len(list((d1 / ".export.generations").iterdir())), 1)

            # 2. Fresh publish with an orphaned stale .export.current symlink unlinks it before installing links.
            d_stale = Path(tmp, "stale")
            d_stale.mkdir()
            old_gen = d_stale / ".export.generations/old-gen"
            old_gen.mkdir(parents=True)
            (old_gen / "export.json").write_text('{"stale": true}\n', encoding="utf-8")
            (old_gen / "benchmark_data.json").write_text('{"stale": true}\n', encoding="utf-8")
            os.symlink(".export.generations/old-gen", d_stale / ".export.current")
            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_data_link), self.assertRaises(KeyboardInterrupt):
                roster.publish_export_pair(d_stale, s1, b1, g1)
            self.assertFalse((d_stale / "export.json").exists())
            self.assertFalse((d_stale / "scoring/results/benchmark_data.json").exists())
            self.assertFalse((d_stale / ".export.current").is_symlink())

            # 3. Legacy regular files: interruption mid-migration or before generation switch preserves
            #    the exact previous pair intact; retry switches atomically and prunes legacy-*.
            d2 = Path(tmp, "legacy")
            (d2 / "scoring/results").mkdir(parents=True)
            old_s, old_b = '{"version": "legacy"}\n', '{"k": "legacy"}\n'
            new_s, new_b = '{"version": "new"}\n', '{"k": "new"}\n'
            new_g = hashlib.sha256((new_s + "\n" + new_b).encode("utf-8")).hexdigest()
            (d2 / "export.json").write_text(old_s, encoding="utf-8")
            (d2 / "scoring/results/benchmark_data.json").write_text(old_b, encoding="utf-8")

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_data_link), self.assertRaises(KeyboardInterrupt):
                roster.publish_export_pair(d2, new_s, new_b, new_g)
            self.assertEqual((d2 / "export.json").read_text(encoding="utf-8"), old_s)
            self.assertEqual((d2 / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), old_b)

            # Half-canonical or wrong-target symlink pairs must NOT be treated as canonical.
            self.assertFalse(roster._is_canonical_export_pair(d2))  # export.json symlink, benchmark_data.json regular
            d_half = Path(tmp, "half-canonical")
            (d_half / "scoring/results").mkdir(parents=True)
            (d_half / "export.json").write_text(old_s, encoding="utf-8")
            os.symlink("../../.export.current/benchmark_data.json", d_half / "scoring/results/benchmark_data.json")
            self.assertFalse(roster._is_canonical_export_pair(d_half))  # export.json regular, benchmark_data.json symlink
            d_bad_exp = Path(tmp, "bad-exp-target")
            (d_bad_exp / "scoring/results").mkdir(parents=True)
            os.symlink("other/export.json", d_bad_exp / "export.json")
            os.symlink("../../.export.current/benchmark_data.json", d_bad_exp / "scoring/results/benchmark_data.json")
            self.assertFalse(roster._is_canonical_export_pair(d_bad_exp))
            d_bad_data = Path(tmp, "bad-data-target")
            (d_bad_data / "scoring/results").mkdir(parents=True)
            os.symlink(".export.current/export.json", d_bad_data / "export.json")
            os.symlink("other/benchmark_data.json", d_bad_data / "scoring/results/benchmark_data.json")
            self.assertFalse(roster._is_canonical_export_pair(d_bad_data))

            # Single-file legacy run (only export.json exists) still migrates and cleans up legacy_stage on pre-switch error.
            d_single = Path(tmp, "single-legacy")
            d_single.mkdir()
            (d_single / "export.json").write_text(old_s, encoding="utf-8")

            def fail_on_current_link(link_path, target):
                if Path(link_path).name == ".export.current":
                    raise OSError("pre-switch migration error")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_current_link), self.assertRaises(OSError):
                roster._migrate_legacy_export_pair(d_single)
            self.assertEqual(list((d_single / ".export.generations").iterdir()), [])
            self.assertTrue(roster._migrate_legacy_export_pair(d_single))
            self.assertTrue(roster._is_canonical_export_pair(d_single))
            self.assertEqual((d_single / "export.json").read_text(encoding="utf-8"), old_s)

            # Failure during publish_export_pair's os.replace(tmp_link, .export.current) AFTER legacy migration
            # completes must preserve BOTH migrated old files (proving legacy benchmark_data.json was snapshotted)
            # and clean up both tmp_link and the unstaged new generation directory.
            def fail_publish_switch(src, dst):
                if Path(dst).name == ".export.current" and Path(src).name.startswith(".export.current."):
                    raise OSError("simulated publish switch failure")
                return orig_replace(src, dst)

            with patch.object(roster.os, "replace", side_effect=fail_publish_switch), self.assertRaises(OSError):
                roster.publish_export_pair(d2, new_s, new_b, new_g)
            self.assertTrue(roster._is_canonical_export_pair(d2))
            self.assertEqual((d2 / "export.json").read_text(encoding="utf-8"), old_s)
            self.assertEqual((d2 / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), old_b)
            self.assertEqual(list(d2.glob(".export.current.*.tmp")), [])
            self.assertFalse(any(p.name.startswith(f"{new_g[:16]}-") for p in (d2 / ".export.generations").iterdir()))

            # Retry completes migration, switches to new pair, and prunes legacy-* directories.
            roster.publish_export_pair(d2, new_s, new_b, new_g)
            self.assertTrue(roster._is_canonical_export_pair(d2))
            self.assertEqual((d2 / "export.json").read_text(encoding="utf-8"), new_s)
            self.assertEqual((d2 / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), new_b)
            gen_dirs = [p.name for p in (d2 / ".export.generations").iterdir()]
            self.assertEqual(len(gen_dirs), 1)
            self.assertFalse(gen_dirs[0].startswith("legacy-"))

            # 4. Updating an already-canonical pair never unlinks .export.current and prunes the old generation.
            s3, b3 = '{"version": "third"}\n', '{"k": "third"}\n'
            g3 = hashlib.sha256((s3 + "\n" + b3).encode("utf-8")).hexdigest()
            orig_unlink = Path.unlink
            unlinked = []

            def spy_unlink(self_path, *a, **kw):
                unlinked.append(self_path.name)
                return orig_unlink(self_path, *a, **kw)

            with patch.object(Path, "unlink", spy_unlink):
                roster.publish_export_pair(d2, s3, b3, g3)
            self.assertNotIn(".export.current", unlinked)
            self.assertEqual((d2 / "export.json").read_text(encoding="utf-8"), s3)
            self.assertEqual((d2 / "scoring/results/benchmark_data.json").read_text(encoding="utf-8"), b3)
            self.assertEqual(len(list((d2 / ".export.generations").iterdir())), 1)

            # 5. End-to-end export.main() publishes canonically under publishing(run) and preserves the
            #    previous consistent pair when a subsequent re-export fails mid-publish.
            reviewed(self.run, self.key, [{"path": "a.py", "line": 1, "severity": "high", "title": "T1", "message": "One."}], self.agent)
            import fcntl
            real_pub_export = export.publish_export_pair
            lock_held = []

            def spy_pub_export(target_run, *args, **kwargs):
                with open(Path(target_run) / roster.REPORTS, "a+") as probe:
                    try:
                        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        lock_held.append(True)
                    else:
                        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                        lock_held.append(False)
                return real_pub_export(target_run, *args, **kwargs)

            with patch.object(export, "publish_export_pair", side_effect=spy_pub_export), \
                    patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                export.main()
            self.assertEqual(lock_held, [True])
            self.assertTrue(roster._is_canonical_export_pair(self.run))
            before_exp = (self.run / "export.json").read_bytes()
            before_bd = (self.run / "scoring/results/benchmark_data.json").read_bytes()
            self.assertEqual(json.loads(before_exp)["data_sha256"], hashlib.sha256(before_bd).hexdigest())

            # Update findings, then fail during the generation switch on re-export: previous pair remains intact & consistent.
            reviewed(self.run, self.key, [{"path": "a.py", "line": 2, "severity": "high", "title": "T2", "message": "Two."}], self.agent)
            with patch.object(roster.os, "replace", side_effect=fail_publish_switch), \
                    patch.object(sys, "argv", ["export.py", str(self.run), "--allow-incomplete"]), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
                export.main()
            self.assertEqual((self.run / "export.json").read_bytes(), before_exp)
            self.assertEqual((self.run / "scoring/results/benchmark_data.json").read_bytes(), before_bd)
            self.assertEqual(list(self.run.glob(".export.current.*.tmp")), [])
            self.assertEqual(json.loads((self.run / "export.json").read_bytes())["data_sha256"],
                             hashlib.sha256((self.run / "scoring/results/benchmark_data.json").read_bytes()).hexdigest())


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
            holder = lock_holder(self, folder / "scoring.lock")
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

    def test_a_step_that_outlives_its_command_holds_the_judge_s_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            (run_dir / "scoring/results").mkdir(parents=True)
            (martian / "offline/golden_comments").mkdir(parents=True)
            (run_dir / "export.json").write_text("{}")
            (run_dir / "scoring/results/benchmark_data.json").write_text("{}")
            # The benchmark's interpreter, as the steps are run by it (a minimal venv so `-m step`
            # resolves from site-packages without needing PYTHONPATH in the stripped judge env).
            venv = martian / "offline/.venv"
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").symlink_to(sys.executable)
            (venv / "pyvenv.cfg").write_text(
                f"home = {Path(sys.executable).parent}\ninclude-system-site-packages = false\n")
            sp = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
            sp.mkdir(parents=True)
            # A pipeline step that goes on writing after the command that ran it has been ended.
            step = run_dir / "scoring/step.pid"
            (sp / "step.py").write_text(
                "import os, pathlib, time\n"
                f"pathlib.Path({str(step)!r}).write_text(str(os.getpid()))\n"
                "while True:\n"
                "    pathlib.Path('results/openai_gpt-5.2/evaluations.json').write_text('{}')\n"
                "    time.sleep(0.05)\n")
            # The command, as a process of its own, so that it can be sent a SIGTERM alone.
            caller = Path(tmp, "caller.py")
            caller.write_text(
                "import sys\n"
                "import score\n"
                "score.STEPS = ('step',)\n"
                "score.judge(sys.argv[1], sys.argv[1] + '/martian', 'openai/gpt-5.2', 'assay-regular-claude-sonnet-5-5', {})\n")
            rig = Path(__file__).resolve().parent
            env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), "PYTHONPATH": os.pathsep.join(
                [str(tmp), str(rig), str(rig.parent / "reviewbench-219")]), "MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}
            command = subprocess.Popen([sys.executable, str(caller), str(run_dir)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True)
            self.addCleanup(command.kill)
            self.addCleanup(command.wait)
            for _ in range(400):
                if step.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(step.exists(), command.stderr.read() if command.poll() is not None else "the step did not start")
            orphan = int(step.read_text())
            def stop():
                try:
                    os.kill(orphan, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.addCleanup(stop)
            # The command alone is ended while its step runs: the step goes on writing, and holds the
            # judge's lock until it stops, so a second command is refused and writes nothing beside it.
            command.terminate()
            self.assertEqual(command.wait(timeout=20), -15)
            def alive():
                try:
                    os.kill(orphan, 0)
                    return True
                except ProcessLookupError:
                    return False
            self.assertTrue(alive())
            seen = []
            with patch.object(score.subprocess, "run", lambda *arguments, **options: seen.append(arguments)), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    self.assertRaises(SystemExit) as stopped:
                score.judge(run_dir, martian, "openai/gpt-5.2", "assay-regular-claude-sonnet-5-5", {})
            self.assertEqual(stopped.exception.code, "another command is scoring openai/gpt-5.2 in this run; wait for it to end and run this again.")
            self.assertEqual(seen, [])
            # The step stopped: the lock is given up, and the call goes on.
            stop()
            for _ in range(400):
                if not alive():
                    break
                time.sleep(0.05)
            self.assertFalse(alive())
            with score.holding(run_dir / "scoring/results/openai_gpt-5.2", "openai/gpt-5.2") as lock:
                self.assertTrue(lock.fileno() > 0)

    def test_the_report_pair_is_written_under_one_lock_and_each_file_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp, "run")
            run_dir.mkdir()
            # A command already writing this run's reports holds the lock: a second, scoring another
            # judge of the run, waits for it rather than writing the pair through it.
            holder = lock_holder(self, run_dir / "results.lock")
            written = threading.Event()
            def publishing():
                with score.publishing(run_dir):
                    written.set()
            waiting = threading.Thread(target=publishing)
            waiting.start()
            self.addCleanup(waiting.join)
            self.assertFalse(written.wait(0.3))
            holder.kill()
            holder.wait()
            self.assertTrue(written.wait(20))
            # Each file is written whole, as a new file renamed over the last: a reader holding the
            # report open reads the one that stood to its end, and no file half written is left beside it.
            path = run_dir / "results.json"
            path.write_text("first")
            with path.open() as opened:
                score.publish(path, "second")
                self.assertEqual(opened.read(), "first")
            self.assertEqual(path.read_text(), "second")
            self.assertEqual(sorted(item.name for item in run_dir.iterdir()), ["results.json", "results.lock"])

    def test_each_command_writes_its_report_under_the_run_s_report_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            judge = "openai/gpt-5.2"
            run_dir, martian, tool, data = self.exported(tmp, judges=[judge])
            urls = sorted(data)
            # Saved judgments of the endpoint judge and of our own, each for two cases of this export.
            for name, model, recorded in ((judge.replace("/", "_"), judge, {"base_url": "https://judge.invalid/v1"}),
                                          ("claude-sonnet-5-5", "claude-sonnet-5-5", {"provider": "claude"})):
                folder = run_dir / "scoring/results" / name
                folder.mkdir()
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
                (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
                (folder / "judge.json").write_text(json.dumps({"model": model} | recorded))
            # Each command publishes its report pair inside the run's publication lock through one
            # atomic generation switch: a write outside the lock is refused here.
            held, written = [], []
            locking, writing_pair, linking_pair = score.publishing, score.publish_pair, score.link_report_pair
            @contextlib.contextmanager
            def publishing(run):
                with locking(run):
                    held.append(run)
                    yield
                    held.pop()
            def publish_pair(directory, stem, json_text, md_text, generation):
                self.assertTrue(held, f"{stem} is published outside the run's report lock")
                written.extend([f"{stem}.json", f"{stem}.md"])
                writing_pair(directory, stem, json_text, md_text, generation)
            def link_report_pair(directory, stem, target_current):
                self.assertTrue(held, f"{stem} is linked outside the run's report lock")
                linking_pair(directory, stem, target_current)
            for script, module, pair in (("score.py", score, {"results.json", "results.md"}),
                                         ("own_judge.py", own_judge, {"own-results.json", "own-results.md"})):
                written.clear()
                ctx = contextlib.ExitStack()
                with self.subTest(command=script), ctx:
                    ctx.enter_context(patch.object(module, "publishing", publishing))
                    ctx.enter_context(patch.object(module, "publish_pair", publish_pair))
                    if hasattr(module, "link_report_pair"):
                        ctx.enter_context(patch.object(module, "link_report_pair", link_report_pair))
                    ctx.enter_context(patch.object(sys, "argv", [script, str(run_dir), "--rescore"]))
                    ctx.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    module.main()
                self.assertEqual(set(written), pair)
                self.assertTrue(all((run_dir / name).exists() for name in pair))

    def test_the_report_parses_the_roster_the_links_and_the_overlap_check_that_it_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            judge = "openai/gpt-5.2"
            exported = score.checked_export(run_dir, score.check_freeze(run_dir, martian))[2]
            checked = score.check_freeze
            for name, refused in (("manifest.json", "the roster differs from the frozen manifest"),
                                  ("golden.json", "the golden links differ from the freeze"),
                                  ("overlap.json", "the overlap check differs from the freeze")):
                path = run_dir / name
                before = path.read_text()
                def swapped(run, martian, path=path, before=before):
                    freeze = checked(run, martian)
                    # The file is replaced after the check, to be restored before anyone looked.
                    other = json.loads(before)
                    path.write_text(json.dumps(other[:-1] if isinstance(other, list) else dict(list(other.items())[:-1])))
                    return freeze
                # A judge the run holds no judgments of: the report reads the frozen files and nothing else.
                with self.subTest(file=name), patch.object(score, "check_freeze", swapped), self.assertRaises(ValueError) as stopped:
                    score.results_for(run_dir, martian, tool, [judge], exported, {judge: None})
                self.assertEqual(str(stopped.exception), refused)
                path.write_text(before)
            self.assertEqual(score.results_for(run_dir, martian, tool, [judge], exported, {judge: None})["judges"]["openai_gpt-5.2"],
                             {"model": judge, "scored": False})

    def test_the_report_is_built_from_the_judgments_read_under_the_judge_s_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            judge = "openai/gpt-5.2"
            folder = run_dir / "scoring/results" / judge.replace("/", "_")
            urls = sorted(data)
            saved = {url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps(saved))
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"model": judge, "base_url": "https://judge.invalid/v1"}))
            read = score.rescored
            def replaced(*args, **options):
                found = read(*args, **options)
                # A second command, judging this judge for another export of the run, replaces the
                # folder's judgments after they were read for this report.
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 5, "fp": 5}} for url in urls}))
                return found
            with patch.object(score, "rescored", replaced), patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            judged = json.loads((run_dir / "results.json").read_text())["judges"]["openai_gpt-5.2"]
            # The report holds the two cases that were read under the lock, and the endpoint they came from.
            self.assertEqual((judged["all_cases"]["cases"], judged["all_cases"]["unjudged"]), (2, 48))
            self.assertEqual((judged["all_cases"]["profiles"]["core"]["tp"], judged["all_cases"]["profiles"]["core"]["fp"]), (2, 2))
            self.assertEqual(judged["endpoint"], "https://judge.invalid/v1")
            self.assertIn("| openai_gpt-5.2 | 2 | 48 | 0 | core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", (run_dir / "results.md").read_text())
            # A command already scoring this judge holds its lock: its saved judgments are not read
            # beside it, and no report is written.
            (folder / "evaluations.json").write_text(json.dumps(saved))
            (run_dir / "results.json").unlink()
            holder = lock_holder(self, folder / "scoring.lock")
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertEqual(stopped.exception.code, f"another command is scoring {judge} in this run; wait for it to end and run this again.")
            self.assertFalse((run_dir / "results.json").exists())
            holder.kill()
            holder.wait()

    def test_a_rescored_report_holds_the_judgments_that_were_checked_and_not_the_folder_read_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            judge = "openai/gpt-5.2"
            folder = run_dir / "scoring/results" / judge.replace("/", "_")
            urls = sorted(data)
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"model": judge, "base_url": "https://judge.invalid/v1"}))
            checked = score.stale_cases
            def replaced(state, saved, fresh, tool):
                # The folder's judgments are written over after they were read and checked against the
                # export's candidates, before the read is given to the report: by whatever writes there,
                # as one may that holds no lock. Judgments made for another export would be scored beside
                # this export's counts, as the check that was just made refuses.
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 5, "fp": 5}} for url in urls}))
                return checked(state, saved, fresh, tool)
            with patch.object(score, "stale_cases", replaced), patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            judged = json.loads((run_dir / "results.json").read_text())["judges"]["openai_gpt-5.2"]
            # The report holds the two cases that were read and checked, and not the fifty written after.
            self.assertEqual((judged["all_cases"]["cases"], judged["all_cases"]["unjudged"]), (2, 48))
            self.assertEqual((judged["all_cases"]["profiles"]["core"]["tp"], judged["all_cases"]["profiles"]["core"]["fp"]), (2, 2))

    def test_a_judged_judge_s_report_holds_what_its_call_read_and_not_the_folder_as_it_stands_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            judge = "openai/gpt-5.2"
            folder = run_dir / "scoring/results" / judge.replace("/", "_")
            urls = sorted(data)
            def steps(command, **options):
                # The pipeline's two steps, which judge two of the cases.
                judged = Path(options["cwd"]).resolve() / "results" / options["env"]["MARTIAN_MODEL"].replace("/", "_")
                (judged / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            read = score.judge
            def judged(*args, **options):
                found = read(*args, **options)
                # A second command, judging this judge for another export of the run, writes its
                # judgments into the folder after the first gave its lock up.
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 5, "fp": 5}} for url in urls}))
                return found
            with patch.object(score, "judge", judged), patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    patch.object(sys, "argv", ["score.py", str(run_dir)]), contextlib.redirect_stdout(io.StringIO()):
                score.main()
            report = json.loads((run_dir / "results.json").read_text())["judges"]["openai_gpt-5.2"]
            # The report holds the two cases the call read under its lock, and not the fifty written after.
            self.assertEqual((report["all_cases"]["cases"], report["all_cases"]["unjudged"]), (2, 48))
            self.assertEqual((report["all_cases"]["profiles"]["core"]["tp"], report["all_cases"]["profiles"]["core"]["fp"]), (2, 2))
            self.assertEqual(report["endpoint"], "https://judge.invalid/v1")

    def test_a_changed_benchmark_or_roster_is_not_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "martian")
            run_dir.mkdir()
            benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "codex", "model": "gpt-6.2-sol"}))
            with on_github(martian=martian):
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
            urls = sorted(published)
            # Published benchmark evaluations exist in the pinned checkout before freeze so roster.build pins them.
            for name in ("openai_gpt-5.2", "anthropic_claude-sonnet-4-5-20250929"):
                theirs = martian / "offline/results" / name
                theirs.mkdir(parents=True)
                (theirs / "evaluations.json").write_text(json.dumps({url: {"other": {"tp": 1, "fp": 0}} for url in urls[:1]}))
            # A development roster that names one case, so that the overlap-free subset is one.
            development = Path(tmp, "dev roster.json")
            development.write_text(json.dumps([{"nwo": "octo/cat", "pr_number": 1}]))
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [development], "regular", list(roster.JUDGES))
            data = {url: {"reviews": [{"tool": "assay-regular-claude-sonnet-5-5", "review_comments": []}]} for url in published}
            out = run_dir / "scoring/results"
            out.mkdir(parents=True)
            (out / "benchmark_data.json").write_text(json.dumps(data))
            (run_dir / "export.json").write_text(json.dumps(
                {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}}
                | record_of(run_dir, freeze, "assay-regular-claude-sonnet-5-5", out / "benchmark_data.json")))
            for name in ("openai_gpt-5.2", "anthropic_claude-sonnet-4-5-20250929"):
                ours = run_dir / "scoring/results" / name
                ours.mkdir()
                (ours / "evaluations.json").write_text(json.dumps({url: {"assay-regular-claude-sonnet-5-5": {"tp": 1, "fp": 1}}
                                                                   for url in urls[:2]}))
                # What the saved judgments were made for, and the groups the pipeline saved with them.
                (ours / "judged.json").write_text(json.dumps(score.candidate_digests(data, "assay-regular-claude-sonnet-5-5")))
                # The endpoint and the model each saved judgment came from: one judge through another
                # gateway, and one as the benchmark calls its own.
                (ours / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"}
                                                             if name == "openai_gpt-5.2" else
                                                             {"model": "anthropic/claude-sonnet-4-5-20250929", "base_url": score.PUBLISHED_GATEWAY}))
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
            # The published tools are compared only for a judge called through the endpoint the benchmark
            # calls its own judges through: the same model ID at another address may be another model.
            # This one was called through another gateway, so nothing is compared, and the report says why.
            self.assertEqual((only["published_core"], only["endpoint"]), ({}, "https://judge.invalid/v1"))
            # The one case the development roster names is left out of the subset.
            self.assertEqual((results["overlap_free_cases"], results["export"]["reviewed"]), (49, 50))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                score.main()
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual({name: judge["scored"] for judge, name in zip(results["judges"].values(), results["judges"])},
                             {"openai_gpt-5.2": True, "anthropic_claude-opus-4-5-20251101": False,
                              "anthropic_claude-sonnet-4-5-20250929": True})
            text = (run_dir / "results.md").read_text()
            self.assertIn("| openai_gpt-5.2 | 2 | 48 | 0 | core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", text)
            self.assertIn("| anthropic_claude-opus-4-5-20251101 | not scored | | | | | | | | | |", text)
            # The judge called as the benchmark calls its own is compared with the published tools, the
            # other is left out with the reason, the report names both endpoints, and the table holds
            # the one judge compared.
            same = results["judges"]["anthropic_claude-sonnet-4-5-20250929"]
            other = results["judges"]["openai_gpt-5.2"]
            published = {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}}
            self.assertEqual((same["published_core"], same["endpoint"], "published_core_omitted" in same),
                             (published, "https://api.withmartian.com/v1", False))
            self.assertEqual((other["published_core"], other["endpoint"]), ({}, "https://judge.invalid/v1"))
            self.assertEqual(other["published_core_omitted"], "the benchmark publishes results for this judge as it is called through "
                             "https://api.withmartian.com/v1, and this run called it through https://judge.invalid/v1")
            compared = text.split("## Published tools, core profile, as the benchmark's own calls of these judges scored them\n\n")[1]
            self.assertEqual(compared.splitlines()[:7], [
                "openai_gpt-5.2: the benchmark publishes results for this judge as it is called through https://api.withmartian.com/v1, "
                "and this run called it through https://judge.invalid/v1.", "",
                "Each judge compared was called through https://api.withmartian.com/v1, where the benchmark made the results it "
                "publishes for it. `results.json` holds each judge's endpoint.", "",
                "| Tool | anthropic_claude-sonnet-4-5-20250929 |", "|---|---|", "| other | 50.0% |"])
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
            # Deleting a pinned published evaluations file is refused; a judge frozen with no published
            # results (pinned as None) is scored with no comparison.
            shutil.rmtree(martian / "offline/results/openai_gpt-5.2")
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                score.main()
            pub_rel = roster.published_evaluations_file("openai_gpt-5.2")
            for fname in ("freeze.json", "export.json"):
                doc = json.loads((run_dir / fname).read_text())
                doc["benchmark_sha256"][pub_rel] = None
                (run_dir / fname).write_text(json.dumps(doc))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            results = json.loads((run_dir / "results.json").read_text())
            self.assertEqual((results["judges"]["openai_gpt-5.2"]["scored"], results["judges"]["openai_gpt-5.2"]["published_core"]), (True, {}))
            # With nothing published for the judge, no comparison is made, and the report says so.
            self.assertNotIn("published_core_omitted", results["judges"]["openai_gpt-5.2"])
            self.assertIn("openai_gpt-5.2: the benchmark publishes no results for this judge.\n", (run_dir / "results.md").read_text())
            self.assertNotIn("| Tool |", (run_dir / "results.md").read_text())
            self.assertIn("| openai_gpt-5.2 | 50 | 0 | 0 | core | 50 | 50 | 0 | 50.0% | 0.0% | 50.0% |", (run_dir / "results.md").read_text())
            self.assertIn("| openai_gpt-5.2 | 49 (overlap-free) | 0 | 0 | core | 49 | 49 | 0 | 50.0% | 0.0% | 50.0% |",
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
    def exported(tmp, judges=None, overlapping=None, own_judges=None):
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
        with on_github(martian=martian):
            freeze = roster.build(run_dir, martian, development, "regular", judges or list(roster.JUDGES), own_judges=own_judges)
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
            run_dir, martian, tool, data = self.exported(tmp, judges=[model], own_judges=[])
            # Simulate a legacy run prepared before own_judges was frozen in freeze.json.
            freeze = json.loads((run_dir / "freeze.json").read_text())
            freeze.pop("own_judges", None)
            (run_dir / "freeze.json").write_text(json.dumps(freeze, indent=2) + "\n")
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

    def test_the_published_tools_are_compared_only_for_a_judge_called_as_the_benchmark_calls_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian = Path(tmp, "martian")
            published = martian / "offline/results/openai_gpt-5.2"
            published.mkdir(parents=True)
            (published / "evaluations.json").write_text(json.dumps({"u": {"other": {"tp": 1, "fp": 0}}}))
            calls = []
            class Scorer:
                def score_tools(self, evaluations, categories, profile, beta):
                    calls.append((profile, beta, sorted(evaluations)))
                    return {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}}
            tools = {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}}
            clean_copies = {"named": 1, "gone": 0, "as_record": 1, "another_head": 0, "another_base": 0,
                            "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []}
            rel = roster.published_evaluations_file("openai_gpt-5.2")
            pinned_sha = {rel: hashlib.sha256((published / "evaluations.json").read_bytes()).hexdigest()}
            # The endpoint the benchmark calls its judges through, with and without a trailing slash,
            # when the freeze carries a verified published-copy audit and pinned evaluation digest.
            for recorded in ({"model": "openai/gpt-5.2", "base_url": score.PUBLISHED_GATEWAY},
                             {"base_url": score.PUBLISHED_GATEWAY + "/"}):
                self.assertEqual(score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, recorded,
                                                      copies=clean_copies, benchmark_sha256=pinned_sha),
                                 (tools, None))
            self.assertEqual(calls, [("core", 1.0, ["u"])] * 2)
            # Legacy freeze without pinned published evaluations omits published_core with explicit reason.
            self.assertEqual(
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, {"base_url": score.PUBLISHED_GATEWAY},
                                     copies=clean_copies),
                ({}, f"this run's freeze did not pin the benchmark's published evaluations ({rel})"),
            )
            # Tampered or missing pinned evaluations file raises ValueError (even if check_freeze passed earlier).
            with self.assertRaisesRegex(ValueError, "differs from the freeze"):
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, {"base_url": score.PUBLISHED_GATEWAY},
                                     copies=clean_copies, benchmark_sha256={rel: "0" * 64})
            with self.assertRaisesRegex(ValueError, "differs from the freeze"):
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, {"base_url": score.PUBLISHED_GATEWAY},
                                     copies=clean_copies, benchmark_sha256={rel: None})
            with self.assertRaisesRegex(ValueError, "differs from the freeze"):
                score.published_core(martian, "openai_gpt-5.1", Scorer(), {}, {"base_url": score.PUBLISHED_GATEWAY},
                                     copies=clean_copies,
                                     benchmark_sha256={roster.published_evaluations_file("openai_gpt-5.1"): "a" * 64})
            # Without a freeze copy audit (e.g. a legacy freeze): omitted with the reason.
            self.assertEqual(
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, {"base_url": score.PUBLISHED_GATEWAY},
                                     benchmark_sha256=pinned_sha),
                ({}, "this run's freeze did not audit the benchmark's published copies against the frozen roster"),
            )
            # Through another address, by our own judge, or with no endpoint recorded: not compared.
            for recorded, called in (({"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"}, "https://judge.invalid/v1"),
                                     ({"provider": "claude", "model": "openai/gpt-5.2"}, "None"),
                                     (None, "None")):
                self.assertEqual(score.published_core(martian, "openai_gpt-5.2", Scorer(), {}, recorded, copies=clean_copies),
                                 ({}, f"the benchmark publishes results for this judge as it is called through {score.PUBLISHED_GATEWAY}, "
                                      f"and this run called it through {called}"))
            # A judge the benchmark publishes no results for.
            self.assertEqual(score.published_core(martian, "openai_gpt-5.1", Scorer(), {}, {}, copies=clean_copies), ({}, None))
            self.assertEqual(len(calls), 2)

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
            def capture(run, freeze):
                found.append(checked(run, freeze))
                return found[-1]
            given = []
            def steps(command, **options):
                # What the judge puts to the pipeline at each of its steps.
                folder = Path(options["cwd"]).resolve() / "results" / judge.replace("/", "_")
                given.append(json.loads((folder / "candidates.json").read_text()))
                if len(given) == 1:
                    # An export published while the judge is running replaces the data and record on disk.
                    (run_dir / "scoring/results/benchmark_data.json").write_text(json.dumps(
                        {url: {"reviews": [{"tool": tool, "review_comments": [{"path": "a", "line": 1, "body": "Later."}]}]} for url in data}))
                    (run_dir / "export.json").write_text(json.dumps(
                        {"cases": 50, "reviewed": 49, "comments": 50, "review_states": {"reviewed": 49}}))
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in data}))
            # A newer export's published report already stands on disk.
            (run_dir / "results.json").write_text(json.dumps({"export": {"reviewed": 49, "comments": 50}}))
            (run_dir / "results.md").write_text("# Newer export\n")
            with patch.object(score, "checked_export", capture), patch.object(score.subprocess, "run", steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    patch.object(sys, "argv", ["score.py", str(run_dir), "--judge", judge]), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertIn("another export was written while this run was being scored", str(stopped.exception))
            # Once the under-lock export check passes and the steps start, the judge still uses the data
            # that passed the check (holding no comments), and under the report lock `main()` refuses to
            # overwrite the newer export's report on disk.
            self.assertEqual(given, [score.candidates(found[0][0], tool)] * 2)
            self.assertEqual(given[0][next(iter(data))][tool], [])
            self.assertEqual(json.loads((run_dir / "scoring/results/openai_gpt-5.2/judged.json").read_text()),
                             score.candidate_digests(found[0][0], tool))
            self.assertEqual(json.loads((run_dir / "export.json").read_text())["reviewed"], 49)
            self.assertEqual(json.loads((run_dir / "results.json").read_text()), {"export": {"reviewed": 49, "comments": 50}})
            self.assertEqual((run_dir / "results.md").read_text(), "# Newer export\n")
            states = {"openai_gpt-5.2": ({url: {tool: {"tp": 1, "fp": 1}} for url in data},
                                         {"model": judge, "base_url": "https://judge.invalid/v1"})}
            built = score.results_for(run_dir, martian, tool, [judge], found[0][2], states)
            self.assertEqual(built["export"], {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}})
            self.assertEqual((built["judges"]["openai_gpt-5.2"]["all_cases"]["cases"],
                              built["judges"]["openai_gpt-5.2"]["all_cases"]["unjudged"]), (50, 0))

    def test_report_pairs_switch_atomically_and_carry_matching_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            judge = "openai/gpt-5.2"
            run_dir, martian, tool, data = self.exported(tmp, judges=[judge], own_judges=["claude-sonnet-5-5"])
            urls = sorted(data)
            ep_folder = run_dir / "scoring/results" / judge.replace("/", "_")
            ep_folder.mkdir()
            (ep_folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (ep_folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (ep_folder / "judge.json").write_text(json.dumps({"model": judge, "base_url": "https://judge.invalid/v1"}))
            own_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            own_folder.mkdir()
            (own_folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 0}} for url in urls[:2]}))
            (own_folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (own_folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # First publish creates symlinks through .results.current and embeds matching generation IDs.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                score.main()
            gen1 = score.verify_report_pair(run_dir / "results.json", run_dir / "results.md")
            self.assertRegex(gen1, r"^[0-9a-f]{64}$")
            self.assertTrue((run_dir / "results.json").is_symlink())
            self.assertTrue((run_dir / "results.md").is_symlink())
            # Second publish (updated evaluations) flips BOTH files with a single os.replace on .results.current.
            (ep_folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 2, "fp": 0}} for url in urls[:2]}))
            replaces = []
            real_replace = os.replace
            def track_replace(src, dst):
                replaces.append(Path(dst).name)
                return real_replace(src, dst)
            with patch.object(os, "replace", track_replace),                     patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]),                     contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(replaces, [".results.current"])
            gen2 = score.verify_report_pair(run_dir / "results.json", run_dir / "results.md")
            self.assertNotEqual(gen1, gen2)
            # An interruption before os.replace switches leaves gen2 untouched on disk.
            (ep_folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 3, "fp": 0}} for url in urls[:2]}))
            def abort_replace(src, dst):
                raise RuntimeError("interrupted before switch")
            with patch.object(os, "replace", abort_replace),                     patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]),                     self.assertRaises(RuntimeError):
                score.main()
            self.assertEqual(score.verify_report_pair(run_dir / "results.json", run_dir / "results.md"), gen2)
            self.assertEqual(len(list((run_dir / ".results.generations").iterdir())), 1)
            # verify_report_pair rejects mixed JSON/MD generations, missing MD, and duplicate generation lines.
            mixed = Path(tmp, "mixed")
            mixed.mkdir()
            (mixed / "results.json").write_text(json.dumps({"report_generation": gen1}))
            (mixed / "results.md").write_text(f"# Old\n\nReport generation: `{gen2}`\n")
            with self.assertRaisesRegex(ValueError, "do not match one report generation"):
                score.verify_report_pair(mixed / "results.json", mixed / "results.md")
            (mixed / "results.md").unlink()
            with self.assertRaisesRegex(ValueError, "do not match one report generation"):
                score.verify_report_pair(mixed / "results.json", mixed / "results.md")
            (mixed / "results.md").write_text(f"Report generation: `{gen1}`\nReport generation: `{gen1}`\n")
            with self.assertRaisesRegex(ValueError, "multiple report generations"):
                score.verify_report_pair(mixed / "results.json", mixed / "results.md")
            # Legacy pair with no generation on either side still passes.
            (mixed / "results.json").write_text(json.dumps({"tool": tool}))
            (mixed / "results.md").write_text("# Legacy\n")
            self.assertIsNone(score.verify_report_pair(mixed / "results.json", mixed / "results.md"))
            # Subscription report (alone=True): second publish switches BOTH folder and run pairs in one rename.
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            own_gen1 = score.verify_report_pair(own_folder / "own-results.json", own_folder / "own-results.md")
            self.assertEqual(score.verify_report_pair(run_dir / "own-results.json", run_dir / "own-results.md"), own_gen1)
            (own_folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 2, "fp": 0}} for url in urls[:2]}))
            replaces.clear()
            with patch.object(os, "replace", track_replace),                     patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]),                     contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            self.assertEqual(replaces, [".own-results.current"])
            own_gen2 = score.verify_report_pair(own_folder / "own-results.json", own_folder / "own-results.md")
            self.assertNotEqual(own_gen1, own_gen2)
            self.assertEqual(score.verify_report_pair(run_dir / "own-results.json", run_dir / "own-results.md"), own_gen2)

    def test_a_stale_scorer_does_not_overwrite_a_newer_export_s_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            judge = "openai/gpt-5.2"
            run_dir, martian, tool, data = self.exported(tmp, judges=[judge])
            urls = sorted(data)
            for name, model, recorded in ((judge.replace("/", "_"), judge, {"base_url": "https://judge.invalid/v1"}),
                                          ("claude-sonnet-5-5", "claude-sonnet-5-5", {"provider": "claude"})):
                folder = run_dir / "scoring/results" / name
                folder.mkdir()
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
                (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
                (folder / "judge.json").write_text(json.dumps({"model": model} | recorded))
            # Pre-existing newer reports at root and in the subscription judge's folder.
            (run_dir / "results.json").write_text('{"fresh": true}\n')
            (run_dir / "results.md").write_text("# Fresh\n")
            own_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            for at in (run_dir, own_folder):
                (at / "own-results.json").write_text('{"fresh": true}\n')
                (at / "own-results.md").write_text("# Fresh\n")
            # A scorer pauses before entering `publishing(run)`, and a second export replaces export.json
            # (or benchmark_data.json) in the meantime. Both score.py and own_judge.py refuse under the
            # report lock and leave the newer reports untouched.
            orig_export = (run_dir / "export.json").read_text()
            orig_bd = (run_dir / "scoring/results/benchmark_data.json").read_bytes()
            for script, module, mode in (("score.py", score, "export"),
                                         ("own_judge.py", own_judge, "export"),
                                         ("own_judge.py", own_judge, "data"),
                                         ("score.py", score, "missing")):
                (run_dir / "export.json").write_text(orig_export)
                (run_dir / "scoring/results/benchmark_data.json").write_bytes(orig_bd)
                locking = score.publishing
                @contextlib.contextmanager
                def publishing_after_new_export(run, _mode=mode):
                    if _mode == "export":
                        exp = json.loads((run / "export.json").read_text())
                        exp["data_sha256"] = "0" * 64
                        (run / "export.json").write_text(json.dumps(exp))
                    elif _mode == "data":
                        (run / "scoring/results/benchmark_data.json").write_text("{}")
                    else:
                        (run / "export.json").unlink()
                    with locking(run):
                        yield
                with self.subTest(command=script, mode=mode), \
                        patch.object(module, "publishing", publishing_after_new_export), \
                        patch.object(sys, "argv", [script, str(run_dir), "--rescore"]), \
                        contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                    module.main()
                self.assertIn("the report was not replaced", str(stopped.exception))
            self.assertEqual((run_dir / "results.json").read_text(), '{"fresh": true}\n')
            self.assertEqual((run_dir / "results.md").read_text(), "# Fresh\n")
            for at in (run_dir, own_folder):
                self.assertEqual((at / "own-results.json").read_text(), '{"fresh": true}\n')
                self.assertEqual((at / "own-results.md").read_text(), "# Fresh\n")

    def test_the_scoring_directory_holds_the_benchmark_s_golden_comments_and_no_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            martian, run_dir = Path(tmp, "martian"), Path(tmp, "run")
            benchmark(martian)
            # Nothing there: the benchmark's files are written.
            score.copy_golden(martian, run_dir)
            copy = run_dir / "scoring/golden_comments"
            self.assertEqual(sorted(path.name for path in copy.iterdir()), ["one.json", "two.json"])
            self.assertEqual((copy / "one.json").read_bytes(), (martian / "offline/golden_comments/one.json").read_bytes())
            # A second command, judging another judge of this run, writes the same files again: a file
            # that is the benchmark's already is not written again.
            wrote = {path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in copy.iterdir()}
            score.copy_golden(martian, run_dir)
            self.assertEqual({path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in copy.iterdir()}, wrote)
            # A file of an earlier copy, under a benchmark file's name, is the benchmark's again. It is
            # replaced whole, by a new file renamed over it: a step of the other judge that has the file
            # open reads the copy that stood to its end, and never a part of each, as the directory
            # holds no file half written.
            (copy / "one.json").write_text("[]")
            seen_inside, staged_parents = [], []
            real_replace = score.os.replace
            def watch_replace(src, dst):
                seen_inside.append(sorted(path.name for path in copy.iterdir()))
                staged_parents.append(Path(src).parent)
                return real_replace(src, dst)
            with (copy / "one.json").open() as opened, patch.object(score.os, "replace", watch_replace):
                score.copy_golden(martian, run_dir)
                self.assertEqual(opened.read(), "[]")
                self.assertEqual(sorted(path.name for path in copy.iterdir()), ["one.json", "two.json"])
            # While copying, `golden_comments` holds no `.copying` file: temporary files are staged outside it.
            self.assertEqual(seen_inside, [["one.json", "two.json"]])
            self.assertEqual(staged_parents, [run_dir / "scoring/.golden-staging"])
            self.assertEqual((copy / "one.json").read_bytes(), (martian / "offline/golden_comments/one.json").read_bytes())
            # An interrupted copy before rename cleans up its staging file and never blocks a retry.
            (copy / "one.json").write_text("[]")
            with patch.object(score.os, "replace", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
                score.copy_golden(martian, run_dir)
            self.assertEqual(list((run_dir / "scoring/.golden-staging").iterdir()), [])
            self.assertEqual(sorted(path.name for path in copy.iterdir()), ["one.json", "two.json"])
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
            seen_cats = []
            real_load = score.load_scorer
            def loading(path, freeze=None):
                module = real_load(path, freeze=freeze)
                def forbid(_results_dir):
                    raise AssertionError("must not re-read golden categories from disk")
                real_score_tools = module.score_tools
                def spy_score_tools(evaluations, categories, profile, beta):
                    if profile == "strict":
                        seen_cats.append(dict(categories))
                    return real_score_tools(evaluations, categories, profile, beta)
                module._load_golden_categories = forbid
                module.score_tools = spy_score_tools
                return module
            with patch.object(score, "load_scorer", loading), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            with patch.object(score, "load_scorer", loading):
                recorded = score.checked_export(run_dir, score.check_freeze(run_dir, martian))[2]
                results = score.results_for(run_dir, martian, tool, [model], recorded,
                                            {model: (json.loads((folder / "evaluations.json").read_text()), {"provider": "claude", "model": model})})
            self.assertEqual(len(seen_cats), 2)
            for cats in seen_cats:
                self.assertEqual(cats["issue 1.0"], "bug")
                self.assertEqual(cats["assembled 0"], "api")
            self.assertEqual((results["judges"][model]["all_cases"]["cases"], results["overlap_free_cases"]), (50, None))

    def test_our_judge_scores_saved_judgments_and_refuses_another_model_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            other_roster = Path(tmp, "dev-no-overlap.json")
            other_roster.write_text(json.dumps([{"nwo": "other/unrelated", "pr_number": 999}]))
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [other_roster], "regular", list(roster.JUDGES))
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
            # The report is the judge's folder's; the run froze one subscription judge, so the same
            # pair is at its root beside the folder.
            for name in ("own-results.json", "own-results.md"):
                self.assertEqual((folder / name).read_bytes(), (run_dir / name).read_bytes())
            self.assertEqual((results["cases"], results["unjudged"]), (2, 48))
            self.assertEqual((results["profiles"]["core"]["tp"], results["profiles"]["core"]["fp"]), (2, 2))
            self.assertEqual(results["judge"], {"provider": "claude", "model": "claude-sonnet-5-5", "frozen": True})
            self.assertIn("The judge is a model the run froze before its first review.", (run_dir / "own-results.md").read_text())
            self.assertIn("| core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |", (run_dir / "own-results.md").read_text())
            # The checked development roster had no overlap, so the overlap-free cases are the whole set:
            # said in one sentence, by one table.
            self.assertEqual(results["overlap_free_cases"], 50)
            self.assertEqual({name: results["overlap_free"][name] for name in ("cases", "unjudged", "with_judge_errors", "profiles")},
                             {name: results[name] for name in ("cases", "unjudged", "with_judge_errors", "profiles")})
            whole_md = (run_dir / "own-results.md").read_text()
            self.assertIn("Overlap-free cases: 50, which is the whole set.", whole_md)
            self.assertNotIn("\n\nOverlap-free cases (", whole_md)
            self.assertEqual(whole_md.count("| Profile | TP |"), 1)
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

    def test_our_judge_s_rescored_report_holds_the_judgments_that_were_checked_and_not_the_folder_read_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            model = "claude-sonnet-5-5"
            urls = sorted(data)
            folder = run_dir / "scoring/results" / model
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (folder / "judged.json").write_text(json.dumps(own_judge.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
            checked = own_judge.stale_cases
            def replaced(state, saved, fresh, tool):
                # The folder's judgments are written over after they were read and checked against the
                # export's candidates, before the read is given to the report, as the endpoint scorer's are.
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 5, "fp": 5}} for url in urls}))
                return checked(state, saved, fresh, tool)
            with patch.object(own_judge, "stale_cases", replaced), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            results = json.loads((run_dir / "own-results.json").read_text())
            # The report holds the two cases that were read and checked, and not the fifty written after.
            self.assertEqual((results["cases"], results["unjudged"]), (2, 48))
            self.assertEqual((results["profiles"]["core"]["tp"], results["profiles"]["core"]["fp"]), (2, 2))

    def test_our_judge_s_report_holds_what_its_call_read_and_not_the_folder_as_it_stands_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            model = "claude-sonnet-5-5"
            urls = sorted(data)
            folder = run_dir / "scoring/results" / model
            def judged(run, martian, model, tool, data, args, exported=None, freeze=None):
                # The judge call: two cases judged, and read under the judge's lock.
                state = {url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}
                folder.mkdir(exist_ok=True)
                (folder / "evaluations.json").write_text(json.dumps(state))
                (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
                (folder / "judged.json").write_text(json.dumps(own_judge.candidate_digests(data, tool)))
                # A second command, judging this judge for another export of the run, writes its
                # judgments into the folder after the first gave its lock up.
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 5, "fp": 5}} for url in urls}))
                return state
            with patch.object(own_judge, "judge", judged), patch.object(sys, "argv", ["own_judge.py", str(run_dir)]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            results = json.loads((run_dir / "own-results.json").read_text())
            # The report holds the two cases the call read under its lock, and not the fifty written after.
            self.assertEqual((results["cases"], results["unjudged"]), (2, 48))
            self.assertEqual((results["profiles"]["core"]["tp"], results["profiles"]["core"]["fp"]), (2, 2))

    def test_each_frozen_judge_s_report_stays_in_its_own_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            models = ["claude-sonnet-5-5", "claude-opus-4-5"]
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            # The run froze two subscription judges.
            freeze = json.loads((run_dir / "freeze.json").read_text())
            freeze["own_judges"] = models
            (run_dir / "freeze.json").write_text(json.dumps(freeze))
            urls, reports = sorted(data), {}
            for number, model in enumerate(models, 1):
                folder = run_dir / "scoring/results" / model
                folder.mkdir()
                (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2 * number]}))
                (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
                (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))
                with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore", "--model", model]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    own_judge.main()
                reports[model] = {name: (folder / name).read_bytes() for name in ("own-results.json", "own-results.md")}
                self.assertEqual(json.loads(reports[model]["own-results.json"].decode())["cases"], 2 * number)
            # Each judge's report is in its own folder. The second judge's is not written over the
            # first's, and the run's root holds no one pair for two judges.
            for model in models:
                self.assertEqual({name: (run_dir / "scoring/results" / model / name).read_bytes() for name in reports[model]}, reports[model])
                self.assertEqual(json.loads(reports[model]["own-results.json"].decode())["judge"]["model"], model)
                self.assertIn(f"judged by Claude Code {model}\n", reports[model]["own-results.md"].decode())
            self.assertEqual(sorted(path.name for path in run_dir.iterdir() if path.name.startswith("own-results")), [])
            self.assertEqual(sorted(path.name for path in (run_dir / "scoring/results" / models[0]).iterdir()),
                             [".own-results.current", ".own-results.generations", "evaluations.json", "judge.json",
                              "judged.json", "own-results.json", "own-results.md", "scoring.lock"])

    def test_our_judge_is_one_the_run_froze_before_its_first_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            self.assertEqual(json.loads((run_dir / "freeze.json").read_text())["own_judges"], ["claude-sonnet-5-5"])
            other = "claude-opus-4-5"
            refused = (f"this run froze claude-sonnet-5-5 to judge its reviews, and this command names {other}. The run is not judged by a "
                       f"model chosen after its reviews: score it with claude-sonnet-5-5, or prepare another run directory, which makes "
                       f"no model call, with --own-judge {other}.")
            # Before the export is read, whether the command would judge or only rescore: a model chosen
            # after the reviews were seen would be chosen for its verdicts.
            with patch.object(own_judge, "checked_export") as read, patch.object(own_judge, "judge") as called:
                for arguments in (["--model", other], ["--model", other, "--rescore"]):
                    with self.subTest(arguments=arguments), patch.object(sys, "argv", ["own_judge.py", str(run_dir), *arguments]), \
                            self.assertRaises(SystemExit) as stopped:
                        own_judge.main()
                    self.assertEqual(stopped.exception.code, refused)
                called.assert_not_called()
                read.assert_not_called()
            # Saved judgments that are not there are not scored.
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertEqual(stopped.exception.code, "this run holds no judgments of claude-sonnet-5-5 to score; run own_judge.py "
                                                     "without --rescore to judge it")
            self.assertFalse((run_dir / "own-results.json").exists())
            urls = sorted(data)
            folder = run_dir / "scoring/results/claude-sonnet-5-5"
            folder.mkdir()
            (folder / "evaluations.json").write_text(json.dumps({url: {tool: {"tp": 1, "fp": 1}} for url in urls[:2]}))
            (folder / "dedup_groups.json").write_text(json.dumps({url: {tool: [[0]]} for url in urls[:2]}))
            (folder / "judged.json").write_text(json.dumps(own_judge.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # A command already scoring this judge holds its lock: its saved judgments are not read
            # beside it, and no report is written.
            holder = lock_holder(self, folder / "scoring.lock")
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertEqual(stopped.exception.code, "another command is scoring claude-sonnet-5-5 in this run; wait for it to end and "
                                                     "run this again.")
            self.assertFalse((run_dir / "own-results.json").exists())
            holder.kill()
            holder.wait()
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            self.assertEqual(json.loads((run_dir / "own-results.json").read_text())["judge"],
                             {"provider": "claude", "model": "claude-sonnet-5-5", "frozen": True})
            self.assertIn("The judge is a model the run froze before its first review.", (run_dir / "own-results.md").read_text())
            # A run prepared before a subscription judge was frozen in it names none: it is judged by
            # the model the command names, and its report says so.
            freeze = json.loads((run_dir / "freeze.json").read_text())
            del freeze["own_judges"]
            (run_dir / "freeze.json").write_text(json.dumps(freeze))
            folder.rename(run_dir / "scoring/results" / other)
            (run_dir / "scoring/results" / other / "judge.json").write_text(json.dumps({"provider": "claude", "model": other}))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore", "--model", other]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            results = json.loads((run_dir / "own-results.json").read_text())
            self.assertEqual((results["judge"], results["cases"]), ({"provider": "claude", "model": other, "frozen": False}, 2))
            report = (run_dir / "own-results.md").read_text()
            self.assertIn("The run's freeze names no subscription judge, as it was prepared before one was frozen in it: this model was "
                          "named with the command.", report)
            self.assertNotIn("froze before its first review", report)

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
            self.assertIn("\n\nOverlap-free cases (1 cases judged, 48 unjudged; cases with judge errors: 0):\n\n"
                          "| Profile | TP | FP | FN | Precision | Recall | F1 |\n"
                          "|---|---|---|---|---|---|---|\n| strict | 1 | 0 | 0 | 100.0% | 0.0% | 50.0% |", text)
            self.assertEqual(text.count("| core | 2 | 2 | 0 | 50.0% | 0.0% | 50.0% |"), 1)
            # When the overlapping case and an overlap-free case both have judge errors, the Markdown
            # header for the overlap-free section must show the subset's own counts (not the full roster's).
            (folder / "evaluations.json").write_text(json.dumps({
                urls[2]: {tool: {"tp": 1, "fp": 2, "errors_count": 1}},
                urls[3]: {tool: {"tp": 1, "fp": 0, "errors_count": 2}},
                urls[4]: {tool: {"tp": 0, "fp": 0, "errors_count": 0}},
            }))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            err_text = (run_dir / "own-results.md").read_text()
            self.assertIn("3 cases judged, 47 unjudged; cases with judge errors: 2.", err_text)
            self.assertIn("\n\nOverlap-free cases (2 cases judged, 47 unjudged; cases with judge errors: 1):\n\n", err_text)
            # When the overlapping case itself is unjudged (skipped), whole-set unjudged (48) differs from subset unjudged (47).
            (folder / "evaluations.json").write_text(json.dumps({
                urls[2]: {tool: {"skipped": True}},
                urls[3]: {tool: {"tp": 1, "fp": 0, "errors_count": 1}},
                urls[4]: {tool: {"tp": 0, "fp": 0, "errors_count": 0}},
            }))
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            skip_text = (run_dir / "own-results.md").read_text()
            self.assertIn("2 cases judged, 48 unjudged; cases with judge errors: 1.", skip_text)
            self.assertIn("\n\nOverlap-free cases (2 cases judged, 47 unjudged; cases with judge errors: 1):\n\n", skip_text)

    def test_our_judge_judges_a_changed_case_again_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with on_github(martian=martian):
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

            dedup, judge_comments = (types.ModuleType(name) for name in (
                "code_review_benchmark.step2_5_dedup_candidates",
                "code_review_benchmark.step3_judge_comments"))
            dedup.DedupLLM = judge_comments.LLMJudge = type("LLM", (), {})
            dedup.main, judge_comments.main = grouped, judged
            self.addCleanup(os.chdir, os.getcwd())
            args = argparse.Namespace(concurrency=2, timeout=5)
            # A scoring command already at work on this judge holds the lock the judge call takes: a second
            # is refused before it drops or writes anything.
            holder = lock_holder(self, folder / "scoring.lock")
            with patch.object(own_judge, "load_pipeline_steps", return_value=(dedup, judge_comments)), \
                    self.assertRaises(SystemExit) as stopped:
                own_judge.judge(run_dir, martian, model, tool, data, args)
            self.assertEqual(stopped.exception.code,
                             f"another command is scoring {model} in this run; wait for it to end and run this again.")
            self.assertEqual(sorted((path.name, path.read_text()) for path in folder.iterdir() if path.name != "scoring.lock"), before)
            holder.kill()
            holder.wait()
            # The first ended: the call goes on, and gives the lock up when it has.
            with patch.object(own_judge, "load_pipeline_steps", return_value=(dedup, judge_comments)), \
                    patch.object(sys, "argv", ["test"]):
                read = own_judge.judge(run_dir, martian, model, tool, data, args)
            # The changed case is grouped and judged again; the other is kept, and is not judged again.
            state = json.loads((folder / "evaluations.json").read_text())
            # The call returns what it read under its lock, for its report to be built from.
            self.assertEqual(read, state)
            self.assertEqual((state[urls[0]][tool], state[urls[1]][tool]), ({"tp": 0, "fp": 0}, {"tp": 1, "fp": 1}))
            self.assertEqual(len(state), 50)
            groups = json.loads((folder / "dedup_groups.json").read_text())
            self.assertEqual((groups[urls[0]][tool], groups[urls[1]][tool]), ([[1]], [[0]]))
            self.assertEqual(json.loads((folder / "judged.json").read_text()), own_judge.candidate_digests(data, tool))

    def test_stale_export_is_refused_under_judge_lock_before_mutating_saved_judgments(self):
        # Finding 2: a scorer paused after checked_export while a newer export is written and judged
        # must revalidate the export under the judge lock BEFORE calling forget_stale or overwriting
        # newer paid judgments, in both score.py and own_judge.py.
        with tempfile.TemporaryDirectory() as tmp:
            judge = "openai/gpt-5.2"
            run_dir, martian, tool, data = self.exported(tmp, judges=[judge], own_judges=["claude-sonnet-5-5"])
            urls = sorted(data)
            ep_folder = run_dir / "scoring/results" / judge.replace("/", "_")
            own_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            newer_bd = {url: {"reviews": [{"tool": tool, "review_comments": [
                {"path": "src/new.py", "line": 7, "body": "Newer export finding."}]}]} for url in urls}
            newer_digests = score.candidate_digests(newer_bd, tool)
            newer_evals = {url: {tool: {"tp": 2, "fp": 0}} for url in urls}
            newer_dedup = {url: {tool: [[0]]} for url in urls}
            for folder, meta in ((ep_folder, {"model": judge, "base_url": "https://judge.invalid/v1"}),
                                 (own_folder, {"provider": "claude", "model": "claude-sonnet-5-5"})):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "evaluations.json").write_text(json.dumps(newer_evals, indent=2))
                (folder / "dedup_groups.json").write_text(json.dumps(newer_dedup, indent=2))
                (folder / "candidates.json").write_text(json.dumps(score.candidates(newer_bd, tool), indent=2))
                (folder / "judged.json").write_text(json.dumps(newer_digests, indent=2))
                (folder / "judge.json").write_text(json.dumps(meta, indent=2))
            orig_export = (run_dir / "export.json").read_text()
            orig_bd = (run_dir / "scoring/results/benchmark_data.json").read_bytes()
            newer_bd_bytes = (json.dumps(newer_bd, indent=2) + "\n").encode()
            newer_export = json.loads(orig_export)
            newer_export["data_sha256"] = hashlib.sha256(newer_bd_bytes).hexdigest()
            newer_export["comments"] = len(urls)

            # 1. Endpoint scorer (score.py): export replaced after checked_export and before holding().
            checked_fn = score.checked_export
            def swap_after_check(run, freeze):
                res = checked_fn(run, freeze)
                (run / "scoring/results/benchmark_data.json").write_bytes(newer_bd_bytes)
                (run / "export.json").write_text(json.dumps(newer_export))
                return res
            called_steps = []
            with patch.object(score, "checked_export", swap_after_check), \
                    patch.object(score.subprocess, "run", lambda *a, **kw: called_steps.append(a)), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    patch.object(sys, "argv", ["score.py", str(run_dir), "--judge", judge]), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertIn("another export was written", str(stopped.exception))
            self.assertEqual(called_steps, [])
            # Newer paid judgments and metadata remain completely untouched.
            self.assertEqual(json.loads((ep_folder / "evaluations.json").read_text()), newer_evals)
            self.assertEqual(json.loads((ep_folder / "dedup_groups.json").read_text()), newer_dedup)
            self.assertEqual(json.loads((ep_folder / "judged.json").read_text()), newer_digests)

            # 2. Restore original export and test own_judge.py with the exact same race.
            (run_dir / "scoring/results/benchmark_data.json").write_bytes(orig_bd)
            (run_dir / "export.json").write_text(orig_export)
            with patch.object(own_judge, "checked_export", swap_after_check), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--model", "claude-sonnet-5-5"]), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped2:
                own_judge.main()
            self.assertIn("another export was written", str(stopped2.exception))
            self.assertEqual(json.loads((own_folder / "evaluations.json").read_text()), newer_evals)
            self.assertEqual(json.loads((own_folder / "dedup_groups.json").read_text()), newer_dedup)
            self.assertEqual(json.loads((own_folder / "judged.json").read_text()), newer_digests)

            # 3. Both --rescore helpers (score.rescored and own_judge.saved) also revalidate under judge lock.
            orig_exported = json.loads(orig_export)
            with self.assertRaises(SystemExit) as stopped3:
                score.rescored(ep_folder, judge, data, tool, run=run_dir, exported=orig_exported)
            self.assertIn("another export was written", str(stopped3.exception))
            with self.assertRaises(SystemExit) as stopped4:
                own_judge.saved(own_folder, "claude-sonnet-5-5", data, tool, run=run_dir, exported=orig_exported)
            self.assertIn("another export was written", str(stopped4.exception))

            # 4. check_current_export also catches review files edited after export without re-exporting.
            (run_dir / "scoring/results/benchmark_data.json").write_bytes(orig_bd)
            (run_dir / "export.json").write_text(orig_export)
            first_case = json.loads((run_dir / "manifest.json").read_text())[0]
            findings_dir = run_dir / orig_exported["tier"] / "findings"
            findings_dir.mkdir(parents=True, exist_ok=True)
            first_finding = findings_dir / (export.key_of(first_case) + ".json")
            first_finding.write_text((first_finding.read_text() if first_finding.exists() else "{}") + " ")
            with self.assertRaises(SystemExit) as stopped5:
                score.check_current_export(run_dir, orig_exported)
            self.assertIn("the run's reviews changed", str(stopped5.exception))

    def test_resume_rewrites_and_judge_metadata_publish_atomically(self):
        # Finding 3: forget_stale, score.judge, and own_judge.judge publish resume and metadata files
        # via atomic temp-file + os.replace so interruption never truncates evaluations.json or leaves
        # temp files behind.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "judge")
            folder.mkdir()
            tool = "assay-regular-claude-sonnet-5-5"
            u1, u2 = "https://github.com/octo/cat/pull/1", "https://github.com/octo/cat/pull/2"
            original = {u1: {tool: {"tp": 1, "fp": 0}}, u2: {tool: {"tp": 2, "fp": 1}}}
            orig_text = json.dumps(original, indent=2)
            (folder / "evaluations.json").write_text(orig_text)
            (folder / "dedup_groups.json").write_text(json.dumps({u1: {tool: [[0]]}, u2: {tool: [[0]]}}))
            saved = {u1: "old-digest", u2: "same-digest"}
            fresh = {u1: "new-digest", u2: "same-digest"}
            # Simulated interruption at os.replace leaves evaluations.json intact and cleans up temp file.
            with patch.object(roster.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                score.forget_stale(folder, saved, fresh, tool)
            self.assertEqual((folder / "evaluations.json").read_text(), orig_text)
            self.assertEqual([p.name for p in folder.iterdir() if p.name.endswith(".tmp")], [])
            # Succeeding call routes through publish() and preserves unchanged case u2 while dropping u1.
            published = []
            real_publish = score.publish
            def track(path, text):
                published.append(Path(path).name)
                return real_publish(path, text)
            with patch.object(score, "publish", track):
                score.forget_stale(folder, saved, fresh, tool)
            self.assertEqual(published, ["evaluations.json", "dedup_groups.json"])
            self.assertEqual(json.loads((folder / "evaluations.json").read_text()), {u2: {tool: {"tp": 2, "fp": 1}}})
            # Also confirm own_judge.judge routes candidates.json, judged.json, judge.json via publish().
            run_parent = Path(tmp, "run_parent")
            run_parent.mkdir()
            run_dir, martian, rtool, rdata = self.exported(run_parent)
            oj_published = []
            def oj_track(path, text):
                oj_published.append(Path(path).name)
                return real_publish(path, text)
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            async def noop_dedup():
                pass
            async def write_evals():
                (oj_folder / "evaluations.json").write_text(json.dumps({u: {rtool: {"tp": 0, "fp": 0}} for u in rdata}))
            dedup, judge_comments = (types.ModuleType(n) for n in (
                "code_review_benchmark.step2_5_dedup_candidates",
                "code_review_benchmark.step3_judge_comments"))
            dedup.DedupLLM = judge_comments.LLMJudge = type("LLM", (), {})
            dedup.main, judge_comments.main = noop_dedup, write_evals
            self.addCleanup(os.chdir, os.getcwd())
            with patch.object(own_judge, "load_pipeline_steps", return_value=(dedup, judge_comments)), \
                    patch.object(own_judge, "publish", oj_track), patch.object(sys, "argv", ["test"]):
                own_judge.judge(run_dir, martian, "claude-sonnet-5-5", rtool, rdata,
                                argparse.Namespace(concurrency=1, timeout=5))
            self.assertEqual(oj_published, ["candidates.json", "judged.json", "judge.json", "judged.json"])
            # And confirm score.judge also routes candidates.json, judged.json, judge.json via publish().
            sc_parent = Path(tmp, "sc_parent")
            sc_parent.mkdir()
            sc_run, sc_martian, sc_tool, sc_data = self.exported(sc_parent)
            sc_published = []
            def sc_track(path, text):
                sc_published.append(Path(path).name)
                return real_publish(path, text)
            sc_folder = sc_run / "scoring/results/openai_gpt-5.2"
            def fake_step(cmd, **kwargs):
                if any("step3_judge_comments" in str(arg) for arg in cmd):
                    (sc_folder / "evaluations.json").write_text(json.dumps({u: {sc_tool: {"tp": 0, "fp": 0}} for u in sc_data}))
                return subprocess.CompletedProcess(cmd, 0)
            with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://api.withmartian.com/v1"}), \
                    patch.object(score, "publish", sc_track), patch.object(score.subprocess, "run", side_effect=fake_step):
                score.judge(sc_run, sc_martian, "openai/gpt-5.2", sc_tool, sc_data)
            self.assertEqual(sc_published, ["candidates.json", "judged.json", "judge.json", "judged.json"])

    def test_report_pair_reads_survive_concurrent_switch_and_pruning(self):
        # Finding 4: reading a report pair resolves .current once for canonical symlink pairs and
        # retries cleanly if publish_pair switches .current and prunes the old generation mid-read,
        # or switches during a legacy-to-symlink transition, while still rejecting static mismatches.
        sys.path.insert(0, str(Analysis.SCRIPTS))
        self.addCleanup(sys.path.remove, str(Analysis.SCRIPTS))
        import checks
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            def make_pair(n):
                rec = {"tool": "t", "cases": n, "judge": {"provider": "claude", "model": "m"}}
                md = f"# Report {n}\n"
                gen = roster.report_generation(rec, md)
                rec["report_generation"] = gen
                return json.dumps(rec, indent=1) + "\n", md + f"\nReport generation: `{gen}`\n", gen
            j1, m1, g1 = make_pair(1)
            j2, m2, g2 = make_pair(2)
            roster.publish_pair(d, "own-results", j1, m1, g1)
            # 1. Canonical symlink race: simulate publish_pair switching & pruning gen1 right after
            #    .current resolves on attempt 1 -> FileNotFoundError triggers retry and returns gen2.
            real_read = Path.read_text
            switched = [False]
            def racing_read(path_self, *a, **kw):
                if not switched[0] and path_self.name == "own-results.md" and g1[:16] in str(path_self):
                    switched[0] = True
                    roster.publish_pair(d, "own-results", j2, m2, g2)
                    raise FileNotFoundError(str(path_self))
                return real_read(path_self, *a, **kw)
            with patch.object(Path, "read_text", racing_read):
                rec, _, gen = roster.read_report_pair(d / "own-results.json", d / "own-results.md")
            self.assertEqual((rec["cases"], gen, switched[0]), (2, g2, True))
            # Same test via checks.read_report_pair (used by compare.py).
            j3, m3, g3 = make_pair(3)
            switched2 = [False]
            def racing_read2(path_self, *a, **kw):
                if not switched2[0] and path_self.name == "own-results.md" and g2[:16] in str(path_self):
                    switched2[0] = True
                    roster.publish_pair(d, "own-results", j3, m3, g3)
                    raise FileNotFoundError(str(path_self))
                return real_read(path_self, *a, **kw)
            with patch.object(Path, "read_text", racing_read2):
                rec2, _ = checks.read_report_pair(d / "own-results.json", d / "own-results.md", "run-x")
            self.assertEqual((rec2["cases"], rec2["report_generation"], switched2[0]), (3, g3, True))
            # 2. Non-symlink transition race: reader sees gen1 JSON, then publish_pair flips to gen2
            #    before reader reads MD -> mismatch triggers retry and succeeds with gen2.
            d2 = Path(tmp, "legacy")
            d2.mkdir()
            (d2 / "own-results.json").write_text(j1)
            (d2 / "own-results.md").write_text(m1)
            migrated = [False]
            def migrate_mid_read(path_self, *a, **kw):
                out = real_read(path_self, *a, **kw)
                if not migrated[0] and path_self == d2 / "own-results.json":
                    migrated[0] = True
                    roster.publish_pair(d2, "own-results", j2, m2, g2)
                return out
            with patch.object(Path, "read_text", migrate_mid_read):
                rec3, _ = checks.read_report_pair(d2 / "own-results.json", d2 / "own-results.md", "run-y")
            self.assertEqual((rec3["cases"], rec3["report_generation"], migrated[0]), (2, g2, True))
            # 3. Genuine static mismatch still fails after retries.
            d3 = Path(tmp, "broken")
            d3.mkdir()
            (d3 / "own-results.json").write_text(j1)
            (d3 / "own-results.md").write_text(m2)
            with self.assertRaises(ValueError):
                roster.read_report_pair(d3 / "own-results.json", d3 / "own-results.md")
            with self.assertRaises(SystemExit) as stopped:
                checks.read_report_pair(d3 / "own-results.json", d3 / "own-results.md", "run-z")
            self.assertIn("do not match one report generation", str(stopped.exception))

    def test_legacy_report_pair_migration_never_tears_on_interruption(self):
        spec = importlib.util.spec_from_file_location(
            "checks", Path(__file__).with_name("results") / "analysis" / "checks.py"
        )
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)
        orig_ensure = roster._ensure_symlink

        with tempfile.TemporaryDirectory() as tmp:
            # Part 1: publish_pair over legacy regular files interrupted between JSON and MD symlink conversion.
            d = Path(tmp, "legacy-pub")
            d.mkdir()
            (d / "own-results.json").write_text(json.dumps({"cases": 1, "version": "old"}))
            (d / "own-results.md").write_text("# Old report\n")

            new_rec = {"cases": 2, "version": "new"}
            new_md_body = "# New report\n"
            new_gen = roster.report_generation(new_rec, new_md_body)
            new_json = json.dumps(new_rec | {"report_generation": new_gen}) + "\n"
            new_md = f"# New report\n\nReport generation: `{new_gen}`\n"

            def fail_on_md(link_path, target):
                if Path(link_path).name == "own-results.md":
                    raise KeyboardInterrupt("interrupted before md symlink")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_md):
                with self.assertRaises(KeyboardInterrupt):
                    roster.publish_pair(d, "own-results", new_json, new_md, new_gen)

            # JSON was converted to a canonical symlink while MD stayed regular, yet both still read the OLD pair.
            self.assertTrue((d / "own-results.json").is_symlink())
            self.assertFalse((d / "own-results.md").is_symlink())
            rec_r, md_r, gen_r = roster.read_report_pair(d / "own-results.json", d / "own-results.md")
            self.assertEqual((rec_r["version"], md_r, gen_r), ("old", "# Old report\n", None))
            rec_c, md_c = checks.read_report_pair(d / "own-results.json", d / "own-results.md", "legacy-pub")
            self.assertEqual((rec_c["version"], md_c), ("old", "# Old report\n"))

            # Retrying publish_pair finishes migration, switches atomically to the new generation, and prunes legacy-*.
            roster.publish_pair(d, "own-results", new_json, new_md, new_gen)
            self.assertTrue((d / "own-results.json").is_symlink())
            self.assertTrue((d / "own-results.md").is_symlink())
            rec_r2, md_r2, gen_r2 = roster.read_report_pair(d / "own-results.json", d / "own-results.md")
            self.assertEqual((rec_r2["version"], gen_r2), ("new", new_gen))
            self.assertIn("# New report", md_r2)
            rec_c2, _ = checks.read_report_pair(d / "own-results.json", d / "own-results.md", "legacy-pub")
            self.assertEqual((rec_c2["version"], rec_c2["report_generation"]), ("new", new_gen))
            self.assertEqual(len(list((d / ".own-results.generations").iterdir())), 1)

            # Part 2: link_report_pair over legacy regular root files interrupted between JSON and MD symlinks.
            root = Path(tmp, "legacy-link")
            jdir = root / "scoring/results/claude-sonnet-5-5"
            jdir.mkdir(parents=True)
            roster.publish_pair(jdir, "own-results", new_json, new_md, new_gen)
            (root / "own-results.json").write_text(json.dumps({"cases": 1, "version": "old"}))
            (root / "own-results.md").write_text("# Old root\n")

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_md):
                with self.assertRaises(KeyboardInterrupt):
                    roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")

            self.assertTrue((root / "own-results.json").is_symlink())
            self.assertFalse((root / "own-results.md").is_symlink())
            rec_lr, md_lr, gen_lr = roster.read_report_pair(root / "own-results.json", root / "own-results.md")
            self.assertEqual((rec_lr["version"], md_lr, gen_lr), ("old", "# Old root\n", None))
            rec_lc, md_lc = checks.read_report_pair(root / "own-results.json", root / "own-results.md", "legacy-link")
            self.assertEqual((rec_lc["version"], md_lc), ("old", "# Old root\n"))

            # Interrupt again right after migration finishes, before .current switches to target_current.
            def fail_on_target_switch(link_path, target):
                if Path(link_path).name == ".own-results.current" and target.startswith("scoring/"):
                    raise KeyboardInterrupt("interrupted before switching root current")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_target_switch):
                with self.assertRaises(KeyboardInterrupt):
                    roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            self.assertTrue((root / ".own-results.generations").exists())
            rec_lr_mid, _, gen_lr_mid = roster.read_report_pair(root / "own-results.json", root / "own-results.md")
            self.assertEqual((rec_lr_mid["version"], gen_lr_mid), ("old", None))

            # Final retry switches to target_current and cleans up root's temporary .own-results.generations.
            roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            rec_lr2, _, gen_lr2 = roster.read_report_pair(root / "own-results.json", root / "own-results.md")
            self.assertEqual((rec_lr2["version"], gen_lr2), ("new", new_gen))
            self.assertFalse((root / ".own-results.generations").exists())

    def test_checked_export_waits_for_concurrent_export_publication_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp, "run")
            (run_dir / "scoring/results").mkdir(parents=True)
            (run_dir / "regular/findings").mkdir(parents=True)
            head = sha("head 1")
            manifest = [{"index": 1, "nwo": "octo/cat", "pr_number": 1, "base": sha("base 1"), "head": head}]
            manifest_text = json.dumps(manifest) + "\n"
            (run_dir / "manifest.json").write_text(manifest_text)
            golden_text = json.dumps([{"index": 1, "golden_url": "https://github.com/octo/cat/pull/1"}]) + "\n"
            (run_dir / "golden.json").write_text(golden_text)
            tool = export.tool_of("regular", "claude-sonnet-5-5")
            key = export.key_of(manifest[0])
            (run_dir / "regular/findings" / f"{key}.json").write_text(json.dumps({"findings": []}))
            freeze = {
                "tier": "regular",
                "reviewer": {"provider": "claude", "model": "claude-sonnet-5-5"},
                "max_input_tokens": None,
                "assay_commit": COMMIT,
                "manifest_sha256": sha(manifest_text),
                "golden_sha256": sha(golden_text),
                "benchmark_sha256": {},
            }
            (run_dir / "freeze.json").write_text(json.dumps(freeze))
            old_data = {"https://github.com/octo/cat/pull/1": {
                "reviews": [{"tool": tool, "review_comments": []}]}}
            bd_path = run_dir / "scoring/results/benchmark_data.json"
            bd_path.write_text(json.dumps(old_data))
            (run_dir / "export.json").write_text(json.dumps(record_of(run_dir, freeze, tool, bd_path)))

            # Hold the exclusive publication lock (as export.py does), write newer benchmark_data.json
            # and findings BEFORE updating export.json, and confirm checked_export blocks instead of
            # seeing the mismatched pair and aborting.
            holder = lock_holder(self, run_dir / roster.REPORTS)
            (run_dir / "regular/findings" / f"{key}.json").write_text(json.dumps({
                "findings": [{"file": "src/a.py", "start_line": 3, "message": "New bug."}]
            }))
            new_data = {"https://github.com/octo/cat/pull/1": {
                "reviews": [{"tool": tool, "review_comments": [{"path": "src/a.py", "line": 3, "body": "New bug."}]}]}}
            bd_path.write_text(json.dumps(new_data))

            result = {}

            def reader():
                try:
                    result["value"] = score.checked_export(run_dir, freeze)
                except BaseException as exc:
                    result["error"] = exc

            t = threading.Thread(target=reader)
            t.start()
            time.sleep(0.15)
            self.assertTrue(t.is_alive(), "checked_export should block on shared results.lock during export publication")
            # Finish the simulated export publication by updating export.json, then release the lock.
            (run_dir / "export.json").write_text(json.dumps(record_of(run_dir, freeze, tool, bd_path)))
            holder.kill()
            holder.wait()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertNotIn("error", result)
            got_data, got_tool, got_exp = result["value"]
            self.assertEqual(got_tool, tool)
            self.assertEqual(got_data, new_data)
            self.assertEqual(got_exp["data_sha256"], sha(bd_path.read_text()))

    def test_our_judge_refuses_a_concurrency_of_none_before_it_reads_the_run(self):
        for name in ("--concurrency", "--timeout"):
            with self.subTest(name=name), patch.object(sys, "argv", ["own_judge.py", "no-such-run", name, "0"]), \
                    contextlib.redirect_stderr(io.StringIO()) as printed, self.assertRaises(SystemExit) as stopped:
                own_judge.main()
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("'0' is a whole number of one at least", printed.getvalue())

    def test_judge_lock_is_held_continuously_through_report_publication(self):
        import fcntl
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, _, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"], own_judges=["claude-sonnet-5-5"])
            urls = sorted(data)
            # Prepare saved judgments for both own_judge and endpoint judge.
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            oj_folder.mkdir(parents=True)
            (oj_folder / "evaluations.json").write_text(json.dumps({urls[0]: {tool: {"tp": 1, "fp": 0}}}))
            (oj_folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            (oj_folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            ep_folder = run_dir / "scoring/results/openai_gpt-5.2"
            ep_folder.mkdir(parents=True)
            (ep_folder / "evaluations.json").write_text(json.dumps({urls[0]: {tool: {"tp": 1, "fp": 0}}}))
            (ep_folder / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": score.PUBLISHED_GATEWAY}))
            (ep_folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))

            def probe_locked(lock_path):
                out = {}
                def worker():
                    with lock_path.open("a") as fh:
                        try:
                            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            out["locked"] = False
                            fcntl.flock(fh, fcntl.LOCK_UN)
                        except BlockingIOError:
                            out["locked"] = True
                t = threading.Thread(target=worker)
                t.start()
                t.join(timeout=5)
                return out["locked"]

            # 1. Re-entrant holding on same thread succeeds; concurrent thread is refused immediately.
            with score.holding(oj_folder, "claude-sonnet-5-5") as outer:
                with score.holding(oj_folder, "claude-sonnet-5-5") as inner:
                    self.assertIs(outer, inner)
                err = {}
                def contender():
                    try:
                        with score.holding(oj_folder, "claude-sonnet-5-5"):
                            pass
                    except SystemExit as exc:
                        err["msg"] = str(exc)
                t = threading.Thread(target=contender)
                t.start()
                t.join(timeout=5)
                self.assertIn("another command is scoring claude-sonnet-5-5", err.get("msg", ""))

            # 2. own_judge.main(--rescore) holds the judge lock continuously into publish_pair (no release gap).
            observed = []
            real_oj_pub = own_judge.publish_pair
            real_saved = own_judge.saved
            def spy_saved(*a, **kw):
                res = real_saved(*a, **kw)
                observed.append(("after_saved", probe_locked(oj_folder / score.LOCK)))
                return res
            def spy_oj_pub(directory, stem, record, page, generation):
                observed.append(("at_publish", probe_locked(oj_folder / score.LOCK)))
                return real_oj_pub(directory, stem, record, page, generation)
            with patch.object(own_judge, "saved", spy_saved), patch.object(own_judge, "publish_pair", spy_oj_pub), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            self.assertEqual(observed, [("after_saved", True), ("at_publish", True)])
            self.assertFalse(probe_locked(oj_folder / score.LOCK))

            # 3. Direct own_judge.score() call also holds the judge lock during publication.
            direct_locked = []
            def spy_direct_pub(directory, stem, record, page, generation):
                direct_locked.append(probe_locked(oj_folder / score.LOCK))
                return real_oj_pub(directory, stem, record, page, generation)
            exported = json.loads((run_dir / "export.json").read_text())
            evals = json.loads((oj_folder / "evaluations.json").read_text())
            with patch.object(own_judge, "publish_pair", spy_direct_pub), contextlib.redirect_stdout(io.StringIO()):
                own_judge.score(run_dir, oj_folder, "claude-sonnet-5-5", tool, evals, True, True, exported)
            self.assertEqual(direct_locked, [True])
            self.assertFalse(probe_locked(oj_folder / score.LOCK))

            # 4. score.main(--rescore) holds the judge lock continuously into publish_pair.
            sc_observed = []
            real_sc_pub = score.publish_pair
            real_rescored = score.rescored
            def spy_rescored(*a, **kw):
                res = real_rescored(*a, **kw)
                sc_observed.append(("after_rescored", probe_locked(ep_folder / score.LOCK)))
                return res
            def spy_sc_pub(directory, stem, record, page, generation):
                sc_observed.append(("at_publish", probe_locked(ep_folder / score.LOCK)))
                return real_sc_pub(directory, stem, record, page, generation)
            with patch.object(score, "rescored", spy_rescored), patch.object(score, "publish_pair", spy_sc_pub), \
                    patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(sc_observed, [("after_rescored", True), ("at_publish", True)])
            self.assertFalse(probe_locked(ep_folder / score.LOCK))

    def test_score_rescore_refuses_report_overwrite_when_judgments_appear_for_uncreated_judge(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, _, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            folder = run_dir / "scoring/results/openai_gpt-5.2"
            # Folder does not exist yet when score.main(--rescore) begins; simulate another command
            # completing judging and writing evaluations.json + fuller report before we publish.
            fuller_report = json.dumps({"tool": tool, "judges": {"openai/gpt-5.2": {"scored": True}}}) + "\n"
            real_results_for = score.results_for
            def appear_while_paused(*args, **kwargs):
                res = real_results_for(*args, **kwargs)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "evaluations.json").write_text(json.dumps({u: {tool: {"tp": 1, "fp": 0}} for u in data}))
                score.publish_pair(run_dir, "results", fuller_report, "# fuller\n", "0" * 64)
                return res
            with patch.object(score, "results_for", appear_while_paused), \
                    patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    self.assertRaises(SystemExit) as stopped:
                score.main()
            self.assertIn("saved judgments appeared while scoring this run; the report was not replaced", str(stopped.exception))
            self.assertEqual((run_dir / "results.json").read_text(), fuller_report)

    def test_judged_digests_keeps_dedup_groups_when_judging_omits_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. own_judge.judge(): dedup saves groups for u1 and u2, judging evaluates u1 only; u3 has neither.
            oj_root = Path(tmp, "oj")
            oj_root.mkdir()
            run_dir, martian, tool, data = self.exported(oj_root)
            urls = sorted(data)
            u1, u2, u3 = urls[0], urls[1], urls[2]
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            async def write_dedup():
                (oj_folder / "dedup_groups.json").write_text(json.dumps({
                    u1: {tool: [[0]]},
                    u2: {tool: [[0]]},
                }))
            async def write_partial_evals():
                (oj_folder / "evaluations.json").write_text(json.dumps({
                    u1: {tool: {"tp": 0, "fp": 0}},
                }))
            dedup, judge_comments = (types.ModuleType(n) for n in (
                "code_review_benchmark.step2_5_dedup_candidates",
                "code_review_benchmark.step3_judge_comments"))
            dedup.DedupLLM = judge_comments.LLMJudge = type("LLM", (), {})
            dedup.main, judge_comments.main = write_dedup, write_partial_evals
            self.addCleanup(os.chdir, os.getcwd())
            with patch.object(own_judge, "load_pipeline_steps", return_value=(dedup, judge_comments)), \
                    patch.object(sys, "argv", ["test"]):
                own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                argparse.Namespace(concurrency=1, timeout=5))
            saved = score.saved_digests(oj_folder)
            fresh = score.candidate_digests(data, tool)
            self.assertEqual(set(saved), {u1, u2})
            self.assertNotIn(u3, saved)
            # Retry with unchanged candidates keeps u2's valid dedup_groups; changed candidates drops u2.
            score.forget_stale(oj_folder, saved, fresh, tool)
            self.assertIn(u2, json.loads((oj_folder / "dedup_groups.json").read_text()))
            changed = dict(fresh, **{u2: "changed-digest"})
            score.forget_stale(oj_folder, saved, changed, tool)
            self.assertNotIn(u2, json.loads((oj_folder / "dedup_groups.json").read_text()))

            # 2. score.judge(): same guarantee for endpoint judge.
            sc_root = Path(tmp, "sc")
            sc_root.mkdir()
            sc_run, sc_martian, sc_tool, sc_data = self.exported(sc_root)
            surls = sorted(sc_data)
            su1, su2, su3 = surls[0], surls[1], surls[2]
            sc_folder = sc_run / "scoring/results/openai_gpt-5.2"
            def fake_step(cmd, **kwargs):
                if any("step2_5_dedup_candidates" in str(a) for a in cmd):
                    (sc_folder / "dedup_groups.json").write_text(json.dumps({
                        su1: {sc_tool: [[0]]},
                        su2: {sc_tool: [[0]]},
                    }))
                elif any("step3_judge_comments" in str(a) for a in cmd):
                    (sc_folder / "evaluations.json").write_text(json.dumps({
                        su1: {sc_tool: {"tp": 0, "fp": 0}},
                    }))
                return subprocess.CompletedProcess(cmd, 0)
            with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": score.PUBLISHED_GATEWAY}), \
                    patch.object(score.subprocess, "run", side_effect=fake_step):
                score.judge(sc_run, sc_martian, "openai/gpt-5.2", sc_tool, sc_data)
            sc_saved = score.saved_digests(sc_folder)
            self.assertEqual(set(sc_saved), {su1, su2})
            self.assertNotIn(su3, sc_saved)
            score.forget_stale(sc_folder, sc_saved, score.candidate_digests(sc_data, sc_tool), sc_tool)
            self.assertIn(su2, json.loads((sc_folder / "dedup_groups.json").read_text()))

    def test_own_judge_preserves_all_messages_and_roles(self):
        # Finding 1 (c11): Completions.create must preserve system instructions, earlier turns, and roles.
        import asyncio
        seen = []
        seen_files = []

        def fake_run(command, **kwargs):
            file_payloads = []
            for arg in command:
                if arg.startswith("--system-prompt-file="):
                    fp = Path(arg.split("=", 1)[1])
                    file_payloads.append((fp, fp.read_text(encoding="utf-8")))
            seen.append((list(command), kwargs["input"]))
            seen_files.append(file_payloads)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"result": '{"ok": true}'}), stderr="")

        client = own_judge.Client("claude-sonnet-5-5", 30, asyncio.Semaphore(2))
        with patch.object(own_judge.subprocess, "run", side_effect=fake_run):
            # 1. Standard [system, user] pair (the shape step2_5 and step3 send): system via --system-prompt, user on stdin.
            resp = asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[
                    {"role": "system", "content": "Always respond with valid JSON only."},
                    {"role": "user", "content": "Evaluate candidate 0."},
                ],
            ))
            self.assertEqual(resp.choices[0].message.content, '{"ok": true}')
            cmd, stdin = seen[-1]
            self.assertIn("--system-prompt=Always respond with valid JSON only.", cmd)
            self.assertEqual(stdin, "Evaluate candidate 0.")

            # 2. Leading system + multi-turn [user, assistant, user]: preserves every turn and role in order.
            asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[
                    {"role": "system", "content": "Rubric A"},
                    {"role": "developer", "content": "Constraint B"},
                    {"role": "user", "content": "First question"},
                    {"role": "assistant", "content": "First answer"},
                    {"role": "user", "content": "Follow-up question"},
                ],
            ))
            cmd, stdin = seen[-1]
            self.assertIn("--system-prompt=Rubric A\n\nConstraint B", cmd)
            self.assertEqual(stdin, "[user]\nFirst question\n\n[assistant]\nFirst answer\n\n[user]\nFollow-up question")

            # 3. Interleaved system message after a user turn stays in chronological order on stdin.
            asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[
                    {"role": "user", "content": "Turn 1"},
                    {"role": "system", "content": "Mid-thread rubric"},
                    {"role": "user", "content": "Turn 2"},
                ],
            ))
            cmd, stdin = seen[-1]
            self.assertFalse(any(a.startswith("--system-prompt=") for a in cmd))
            self.assertEqual(stdin, "[user]\nTurn 1\n\n[system]\nMid-thread rubric\n\n[user]\nTurn 2")

            # 4. Oversized leading system prompt preserves system role via --system-prompt-file (never demoted to stdin).
            big_sys = "S" * (own_judge.MAX_SYSTEM_ARG_BYTES + 10)
            asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[{"role": "system", "content": big_sys}, {"role": "user", "content": "Prompt"}],
            ))
            cmd, stdin = seen[-1]
            self.assertFalse(any(a.startswith("--system-prompt=") for a in cmd))
            self.assertEqual(stdin, "Prompt")
            self.assertEqual(len(seen_files[-1]), 1)
            sys_path, sys_text = seen_files[-1][0]
            self.assertEqual(sys_text, big_sys)
            # Temporary file/dir is cleaned up after subprocess.run completes.
            self.assertFalse(sys_path.exists())
            self.assertFalse(sys_path.parent.exists())
            # Exact UTF-8 boundary (== MAX_SYSTEM_ARG_BYTES) stays on --system-prompt=; multi-byte UTF-8
            # with len(chars) <= limit but len(utf8_bytes) > limit uses --system-prompt-file= with UTF-8.
            exact_sys = "E" * own_judge.MAX_SYSTEM_ARG_BYTES
            asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[{"role": "system", "content": exact_sys}, {"role": "user", "content": "Exact"}],
            ))
            cmd, stdin = seen[-1]
            self.assertIn(f"--system-prompt={exact_sys}", cmd)
            self.assertEqual(seen_files[-1], [])
            self.assertEqual(stdin, "Exact")
            utf8_sys = "é" * (own_judge.MAX_SYSTEM_ARG_BYTES // 2 + 1)
            self.assertLessEqual(len(utf8_sys), own_judge.MAX_SYSTEM_ARG_BYTES)
            self.assertGreater(len(utf8_sys.encode("utf-8")), own_judge.MAX_SYSTEM_ARG_BYTES)
            asyncio.run(client.chat.completions.create(
                model="claude-sonnet-5-5",
                messages=[{"role": "system", "content": utf8_sys}, {"role": "user", "content": "UTF8"}],
            ))
            cmd, stdin = seen[-1]
            self.assertFalse(any(a.startswith("--system-prompt=") for a in cmd))
            self.assertEqual(stdin, "UTF8")
            self.assertEqual(len(seen_files[-1]), 1)
            utf8_path, utf8_text = seen_files[-1][0]
            self.assertEqual(utf8_text, utf8_sys)
            self.assertFalse(utf8_path.exists())
            self.assertFalse(utf8_path.parent.exists())
            # Empty leading system content leaves system_prompt=None rather than passing --system-prompt=.
            self.assertEqual(
                own_judge.render_messages([{"role": "system", "content": ""}, {"role": "user", "content": "Hi"}]),
                (None, "Hi"),
            )
            # NUL byte in leading system prompt fails explicitly rather than demoting to user prompt.
            with self.assertRaises(ValueError):
                own_judge.render_messages([{"role": "system", "content": "rubric\x00tail"}, {"role": "user", "content": "Prompt"}])
            with self.assertRaises(ValueError):
                own_judge.ask("Prompt", "claude-sonnet-5-5", 30, system_prompt="rubric\x00tail")
        # Temporary system-prompt file/dir is cleaned up even when subprocess.run raises (e.g. TimeoutExpired).
        leaked = []
        def boom(command, **kwargs):
            for arg in command:
                if arg.startswith("--system-prompt-file="):
                    leaked.append(Path(arg.split("=", 1)[1]))
            raise subprocess.TimeoutExpired(command, 30)
        with patch.object(own_judge.subprocess, "run", side_effect=boom):
            with self.assertRaises(subprocess.TimeoutExpired):
                own_judge.ask("Prompt", "claude-sonnet-5-5", 30, system_prompt=big_sys)
        self.assertEqual(len(leaked), 1)
        self.assertFalse(leaked[0].exists())
        self.assertFalse(leaked[0].parent.exists())
        with patch.object(own_judge.subprocess, "run", side_effect=fake_run):

            # 5. System-only requests are rejected rather than demoted to user priority; non-user single turn,
            #    leading-dash system prompt, and structured text content parts still work.
            for sys_only in (
                [{"role": "system", "content": "Only rubric"}],
                [{"role": "SYSTEM", "content": "Only upper rubric"}],
                [{"role": "developer", "content": "Only developer rubric"}],
                [{"role": "system", "content": "Part A"}, {"role": "developer", "content": "Part B"}],
            ):
                with self.assertRaisesRegex(ValueError, "system-only chat messages require a non-system turn"):
                    own_judge.render_messages(sys_only)
            # Case-insensitive roles and empty leading system entries skipped cleanly when joining.
            self.assertEqual(
                own_judge.render_messages([
                    {"role": "Developer", "content": ""},
                    {"role": "SYSTEM", "content": "Rule"},
                    {"role": "USER", "content": "Hi"},
                ]),
                ("Rule", "Hi"),
            )
            before_calls = len(seen)
            with self.assertRaisesRegex(ValueError, "system-only chat messages require a non-system turn"):
                asyncio.run(client.chat.completions.create(model="claude-sonnet-5-5", messages=[{"role": "system", "content": "Only rubric"}]))
            self.assertEqual(len(seen), before_calls)
            sys_p, prompt = own_judge.render_messages([{"role": "assistant", "content": "Prior draft"}])
            self.assertIsNone(sys_p)
            self.assertEqual(prompt, "[assistant]\nPrior draft")
            sys_p, prompt = own_judge.render_messages([
                {"role": "system", "content": "-strict-json"},
                {"role": "user", "content": [{"type": "text", "text": "Part 1"}, {"type": "text", "text": "Part 2"}]},
            ])
            self.assertEqual((sys_p, prompt), ("-strict-json", "Part 1\nPart 2"))
            for bad in ([], [{"role": "", "content": "x"}], [{"role": "user", "content": [{"type": "image_url", "url": "x"}]}]):
                with self.assertRaises(ValueError):
                    own_judge.render_messages(bad)

    def test_published_core_gates_unaudited_freezes_and_labels_revision_caveats(self):
        # Finding 3 (c11): published tool comparison must gate freezes lacking a copy audit and
        # explicitly label tools whose published reviews used different bases/heads or unverified copies.
        with tempfile.TemporaryDirectory() as tmp:
            judge = "openai/gpt-5.2"
            run_dir, martian, tool, data = self.exported(tmp, judges=[judge])
            urls = sorted(data)
            # Add published evaluations for clean + affected tools (different head, different base,
            # gone copy, missing PR URL, and an unaudited tool absent from benchmark_data.json).
            pub_dir = martian / "offline/results/openai_gpt-5.2"
            pub_dir.mkdir(parents=True)
            (pub_dir / "evaluations.json").write_text(json.dumps({
                urls[0]: {
                    "augment": {"tp": 1, "fp": 0},
                    "claude-code": {"tp": 1, "fp": 0},
                    "coderabbit": {"tp": 1, "fp": 0},
                    "mra-max": {"tp": 1, "fp": 0},
                    "mystery-tool": {"tp": 1, "fp": 0},
                }
            }))
            # Update benchmark_data.json to include all four known tools, with mra-max also having one missing PR URL.
            bd_path = martian / roster.BENCHMARK_DATA
            bd = json.loads(bd_path.read_text())
            bd[urls[0]]["reviews"].extend([
                {"tool": "claude-code", "pr_url": COPIES[1][0]},
                {"tool": "coderabbit", "pr_url": COPIES[2][0]},
                {"tool": "mra-max", "pr_url": None},
            ])
            bd_bytes = json.dumps(bd).encode()
            bd_path.write_bytes(bd_bytes)
            new_bd_sha = hashlib.sha256(bd_bytes).hexdigest()

            pub_rel = roster.published_evaluations_file("openai_gpt-5.2")
            pub_sha = hashlib.sha256((pub_dir / "evaluations.json").read_bytes()).hexdigest()
            freeze_path = run_dir / "freeze.json"
            freeze = json.loads(freeze_path.read_text())
            freeze["benchmark_sha256"][roster.BENCHMARK_DATA] = new_bd_sha
            freeze["benchmark_sha256"][pub_rel] = pub_sha
            exp_path = run_dir / "export.json"
            exp = json.loads(exp_path.read_text())
            exp["benchmark_sha256"][roster.BENCHMARK_DATA] = new_bd_sha
            exp["benchmark_sha256"][pub_rel] = pub_sha
            exp_path.write_text(json.dumps(exp))

            states = {"openai_gpt-5.2": ({urls[0]: {tool: {"tp": 1, "fp": 0}}},
                                         {"model": judge, "base_url": score.PUBLISHED_GATEWAY})}

            # 1. Legacy freeze with no `copies` audit omits published_core with explicit reason.
            freeze_no_audit = dict(freeze)
            freeze_no_audit.pop("copies", None)
            freeze_path.write_text(json.dumps(freeze_no_audit))
            res_legacy = score.results_for(run_dir, martian, tool, [judge], exp, states)
            j_legacy = res_legacy["judges"]["openai_gpt-5.2"]
            self.assertEqual(j_legacy["published_core"], {})
            self.assertIn("did not audit", j_legacy["published_core_omitted"])
            md_legacy = score.markdown(res_legacy)
            self.assertIn("did not audit", md_legacy)
            self.assertNotIn("| Tool |", md_legacy)

            # 2. Incomplete `copies` audit (e.g. gone > 0 with empty gone_by_tool) is also gated.
            for bad_copies in (
                {"named": 1, "gone": 1, "as_record": 0, "another_head": 0, "another_base": 0,
                 "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []},
                {"named": 1, "gone": 0, "as_record": 0, "another_head": 1, "another_base": 0,
                 "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []},
                {"named": 1, "gone": 0, "as_record": 0, "another_head": 0, "another_base": 1,
                 "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []},
                {"named": True, "gone": 0, "as_record": 0, "another_head": 0, "another_base": 0,
                 "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []},
            ):
                freeze_bad = dict(freeze, copies=bad_copies)
                freeze_path.write_text(json.dumps(freeze_bad))
                res_bad = score.results_for(run_dir, martian, tool, [judge], exp, states)
                self.assertEqual(res_bad["judges"]["openai_gpt-5.2"]["published_core"], {})
                self.assertIn("incomplete published-copy audit", res_bad["judges"]["openai_gpt-5.2"]["published_core_omitted"])

            # 3. Complete `copies` audit labels every affected tool in both results.json and results.md,
            # while leaving clean tools unmarked.
            freeze_audited = dict(freeze, copies={
                "named": 57, "gone": 49, "as_record": 1, "another_head": 2, "another_base": 5,
                "gone_by_tool": {"mra-max": 49},
                "another_base_by_tool": {"coderabbit": 5},
                "on_another_head": [
                    {"index": 34, "case": "keycloak/keycloak#36880", "copy": COPIES[1][0], "base": "a" * 40, "head": "b" * 40, "tools": ["claude-code"]},
                    {"index": 37, "case": "keycloak/keycloak#37634", "copy": COPIES[1][0], "base": "a" * 40, "head": "c" * 40, "tools": ["claude-code"]},
                ],
            })
            freeze_path.write_text(json.dumps(freeze_audited))
            res_ok = score.results_for(run_dir, martian, tool, [judge], exp, states)
            pub = res_ok["judges"]["openai_gpt-5.2"]["published_core"]
            self.assertNotIn("revision_caveats", pub["augment"])
            self.assertEqual(pub["claude-code"]["revision_caveats"], {"another_head": 2})
            self.assertEqual(pub["coderabbit"]["revision_caveats"], {"another_base": 5})
            self.assertEqual(pub["mra-max"]["revision_caveats"], {"gone": 49, "unverified_url": 1})
            self.assertEqual(pub["mystery-tool"]["revision_caveats"], {"unverified_reviews": True})
            md = score.markdown(res_ok)
            self.assertIn("Note: tools labeled below had published reviews on another base or head", md)
            self.assertIn("| augment | 50.0% |", md)
            self.assertIn("| claude-code (2 different head) | 50.0% |", md)
            self.assertIn("| coderabbit (5 different base) | 50.0% |", md)
            self.assertIn("| mra-max (49 unverified copies, 1 missing PR URL) | 50.0% |", md)
            self.assertIn("| mystery-tool (revisions unverified) | 50.0% |", md)


    def test_mixed_exports_isolated_by_staged_snapshot_in_both_judges(self):
        # Finding 1 (c12): a concurrent export.py overwriting scoring/results/benchmark_data.json
        # between deduplication and judging must not leak into step3 in either own_judge.py or score.py.
        with tempfile.TemporaryDirectory() as tmp:
            # 1. own_judge.judge()
            oj_root = Path(tmp, "oj")
            oj_root.mkdir()
            run_dir, martian, tool, data = self.exported(oj_root)
            urls = sorted(data)
            u0 = urls[0]
            data[u0]["reviews"][0]["review_comments"] = [{"path": "a.py", "line": 1, "body": "original comment"}]
            bd_path = run_dir / "scoring/results/benchmark_data.json"
            bd_path.write_text(json.dumps(data, indent=2) + "\n")
            model = "claude-sonnet-5-5"
            seen_in_step3 = {}
            orig_cwd = os.getcwd()
            orig_bd_sentinel = bd_path
            dedup, judge_comments = (types.ModuleType(name) for name in (
                "code_review_benchmark.step2_5_dedup_candidates",
                "code_review_benchmark.step3_judge_comments"))
            dedup.DedupLLM = judge_comments.LLMJudge = type("LLM", (), {})
            judge_comments.BENCHMARK_DATA_FILE = orig_bd_sentinel

            async def fake_dedup():
                # Simulate a concurrent export.py replacing the live benchmark_data.json between stages.
                mutated = json.loads(bd_path.read_text())
                mutated[u0]["reviews"][0]["review_comments"] = [{"path": "a.py", "line": 1, "body": "MUTATED NEW EXPORT"}]
                mutated["https://github.com/octo/cat/pull/9999"] = {"reviews": [{"tool": tool, "review_comments": []}]}
                bd_path.write_text(json.dumps(mutated))
                (Path("results") / model / "dedup_groups.json").write_text(json.dumps({u0: {tool: [[0]]}}))

            async def fake_judge():
                seen_in_step3["via_rel"] = json.loads(Path("results/benchmark_data.json").read_text())
                seen_in_step3["via_attr"] = json.loads(Path(judge_comments.BENCHMARK_DATA_FILE).read_text())
                (Path("results") / model / "evaluations.json").write_text(
                    json.dumps({u: {tool: {"tp": 0, "fp": 0}} for u in urls}))

            dedup.main, judge_comments.main = fake_dedup, fake_judge
            with patch.object(own_judge, "load_pipeline_steps", return_value=(dedup, judge_comments)), \
                    patch.object(sys, "argv", ["test"]):
                own_judge.judge(run_dir, martian, model, tool, data, argparse.Namespace(concurrency=1, timeout=5))
            self.assertEqual(os.getcwd(), orig_cwd)
            self.assertEqual(judge_comments.BENCHMARK_DATA_FILE, orig_bd_sentinel)
            self.assertEqual(seen_in_step3["via_rel"][u0]["reviews"][0]["review_comments"][0]["body"], "original comment")
            self.assertEqual(seen_in_step3["via_attr"][u0]["reviews"][0]["review_comments"][0]["body"], "original comment")
            self.assertNotIn("https://github.com/octo/cat/pull/9999", seen_in_step3["via_rel"])
            self.assertEqual(list((run_dir / "scoring").glob(".stage-*")), [])

            # 2. score.judge()
            sc_root = Path(tmp, "sc")
            sc_root.mkdir()
            sc_run, sc_martian, sc_tool, sc_data = self.exported(sc_root)
            surls = sorted(sc_data)
            su0 = surls[0]
            sc_data[su0]["reviews"][0]["review_comments"] = [{"path": "b.py", "line": 2, "body": "original endpoint"}]
            sc_bd = sc_run / "scoring/results/benchmark_data.json"
            sc_bd.write_text(json.dumps(sc_data, indent=2) + "\n")
            (sc_run / "scoring/.env").write_text("EXTRA_SETTING=staged\n")
            sc_seen = {}

            def fake_sub(cmd, **options):
                stage = Path(options["cwd"])
                if cmd[2].endswith("step2_5_dedup_candidates"):
                    mutated = json.loads(sc_bd.read_text())
                    mutated[su0]["reviews"][0]["review_comments"] = [{"path": "b.py", "line": 2, "body": "MUTATED ENDPOINT"}]
                    sc_bd.write_text(json.dumps(mutated))
                elif cmd[2].endswith("step3_judge_comments"):
                    sc_seen["bd"] = json.loads((stage / "results/benchmark_data.json").read_text())
                    sc_seen["env"] = (stage / ".env").read_text() if (stage / ".env").exists() else None
                    (stage / "results/openai_gpt-5.2/evaluations.json").write_text(
                        json.dumps({u: {sc_tool: {"tp": 0, "fp": 0}} for u in surls}))

            with patch.object(score.subprocess, "run", fake_sub),                     patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                score.judge(sc_run, sc_martian, "openai/gpt-5.2", sc_tool, sc_data)
            self.assertEqual(sc_seen["bd"][su0]["reviews"][0]["review_comments"][0]["body"], "original endpoint")
            self.assertEqual(sc_seen["env"], "EXTRA_SETTING=staged\n")
            self.assertTrue((sc_run / "scoring/results/openai_gpt-5.2/evaluations.json").exists())
            self.assertEqual(list((sc_run / "scoring").glob(".stage-*")), [])

    def test_score_rescore_holds_lock_for_judge_folder_created_after_initial_sweep(self):
        # Finding 3 (c12): if a second judge's folder appears after score.main()'s initial lock sweep
        # but before rescored() reads it, rescored() must keep its lock on the ExitStack through
        # report publication so a concurrent judge cannot race in and get overwritten.
        with tempfile.TemporaryDirectory() as tmp:
            models = ["beta/judge", "alpha/judge"]
            run_dir, martian, tool, data = self.exported(tmp, judges=models)
            urls = sorted(data)
            alpha_dir = run_dir / "scoring/results/alpha_judge"
            beta_dir = run_dir / "scoring/results/beta_judge"
            alpha_dir.mkdir(parents=True)
            (alpha_dir / "evaluations.json").write_text(json.dumps({u: {tool: {"tp": 1, "fp": 0}} for u in urls[:1]}))
            (alpha_dir / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (alpha_dir / "judge.json").write_text(json.dumps({"model": "alpha/judge", "base_url": "https://judge.invalid/v1"}))
            # beta_dir does NOT exist yet at startup!

            real_rescored = score.rescored
            real_publish_pair = score.publish_pair
            probe_results = []
            rescored_order = []

            def racing_rescored(folder, model, *args, **kwargs):
                rescored_order.append(folder.name)
                res = real_rescored(folder, model, *args, **kwargs)
                if folder.name == "alpha_judge" and not beta_dir.exists():
                    # Simulate a concurrent judge creating beta_dir after the initial lock sweep.
                    beta_dir.mkdir(parents=True)
                    (beta_dir / "evaluations.json").write_text(json.dumps({u: {tool: {"tp": 1, "fp": 0}} for u in urls[:1]}))
                    (beta_dir / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
                    (beta_dir / "judge.json").write_text(json.dumps({"model": "beta/judge", "base_url": "https://judge.invalid/v1"}))
                return res

            def try_lock_in_child(lock_path):
                return subprocess.run(
                    [sys.executable, "-c",
                     "import fcntl, sys\n"
                     "f = open(sys.argv[1], 'a')\n"
                     "try:\n"
                     "    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                     "    print('ACQUIRED')\n"
                     "except BlockingIOError:\n"
                     "    print('LOCKED')\n",
                     str(lock_path)],
                    capture_output=True, text=True, check=True,
                ).stdout.strip()

            def checking_publish_pair(*args, **kwargs):
                probe_results.append(try_lock_in_child(beta_dir / "scoring.lock"))
                return real_publish_pair(*args, **kwargs)

            with patch.object(score, "rescored", racing_rescored),                     patch.object(score, "publish_pair", checking_publish_pair),                     patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]),                     contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(rescored_order, ["alpha_judge", "beta_judge"])
            self.assertEqual(probe_results, ["LOCKED"])
            # After score.main() returns, the lock is released.
            self.assertEqual(try_lock_in_child(beta_dir / "scoring.lock"), "ACQUIRED")
            res = json.loads((run_dir / "results.json").read_text())
            self.assertTrue(res["judges"]["beta_judge"]["scored"])

    def test_unchecked_overlap_is_recorded_and_omitted_from_both_scorers(self):
        # Finding 4 (c12): preparing a run without --roster records checked=False and omits
        # overlap_free scores in both score.py and own_judge.py instead of calling the whole set
        # overlap-free. Legacy overlap.json without `checked` treats empty rosters as unchecked and
        # non-empty rosters as checked.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, overlapping=None)
            overlap = json.loads((run_dir / "overlap.json").read_text())
            freeze = json.loads((run_dir / "freeze.json").read_text())
            self.assertEqual(overlap["checked"], False)
            self.assertEqual(overlap["rosters"], [])
            self.assertIsNone(overlap["overlap_free"])
            self.assertEqual(freeze["rosters_checked"], 0)
            self.assertIsNone(freeze["overlapping_cases"])
            urls, free = score.scopes(run_dir)
            self.assertEqual(len(urls), 50)
            self.assertIsNone(free)

            # Endpoint scorer omits overlap_free in both JSON and Markdown.
            evals = {u: {tool: {"tp": 1, "fp": 0}} for u in urls[:2]}
            exported = json.loads((run_dir / "export.json").read_text())
            ep_results = score.results_for(
                run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"})},
            )
            self.assertFalse(ep_results["overlap_checked"])
            self.assertIsNone(ep_results["overlap_free_cases"])
            self.assertNotIn("overlap_free", ep_results["judges"]["openai_gpt-5.2"])
            ep_md = score.markdown(ep_results)
            self.assertIn("Overlap-free cases: not checked (no development roster was passed).", ep_md)
            self.assertNotIn("(overlap-free)", ep_md)

            # Subscription scorer omits overlap_free in both JSON and Markdown.
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            oj_folder.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                own_judge.score(run_dir, oj_folder, "claude-sonnet-5-5", tool, evals, frozen=True, alone=True, exported=exported)
            oj_results = json.loads((run_dir / "own-results.json").read_text())
            oj_md = (run_dir / "own-results.md").read_text()
            self.assertFalse(oj_results["overlap_checked"])
            self.assertIsNone(oj_results["overlap_free_cases"])
            self.assertNotIn("overlap_free", oj_results)
            self.assertIn("Overlap-free cases: not checked (no development roster was passed).", oj_md)
            self.assertNotIn("\n\nOverlap-free cases:\n", oj_md)

            # Legacy overlap.json (without `checked`) and mismatched checked/rosters combinations.
            for legacy, expect_checked in (
                ({"rosters": [], "overlapping": [], "overlap_free": list(range(50))}, False),
                ({"checked": False, "rosters": [{"name": "dev.json", "sha256": sha("d"), "cases": 1}],
                  "overlapping": [], "overlap_free": None}, False),
                ({"checked": True, "rosters": [], "overlapping": [], "overlap_free": list(range(50))}, False),
                ({"rosters": [{"name": "dev.json", "sha256": sha("d"), "cases": 1}], "overlapping": [{"index": 0}],
                  "overlap_free": list(range(1, 50))}, True),
            ):
                raw = json.dumps(legacy, indent=1) + "\n"
                (run_dir / "overlap.json").write_text(raw)
                fr = json.loads((run_dir / "freeze.json").read_text())
                fr["overlap_sha256"] = sha(raw)
                (run_dir / "freeze.json").write_text(json.dumps(fr, indent=1) + "\n")
                _, leg_free = score.scopes(run_dir)
                if expect_checked:
                    self.assertEqual(len(leg_free), 49)
                else:
                    self.assertIsNone(leg_free)

    def test_freeze_pins_published_evaluations_and_refuses_tampering(self):
        # Finding 3 (c13): roster.build pins offline/results/<judge>/evaluations.json for every frozen
        # judge (SHA-256 when present, None when absent); check_freeze and published_core refuse any
        # post-freeze modification, deletion, or unexpected addition, and published_core hashes and
        # parses the same bytes once.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            urls = sorted(published)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            present_dir = martian / "offline/results/openai_gpt-5.2"
            present_dir.mkdir(parents=True)
            present_file = present_dir / "evaluations.json"
            orig_bytes = json.dumps({urls[0]: {"other": {"tp": 1, "fp": 0}}}).encode()
            present_file.write_bytes(orig_bytes)
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", ["openai/gpt-5.2", "custom/no-published"])
            present_rel = roster.published_evaluations_file("openai_gpt-5.2")
            absent_rel = roster.published_evaluations_file("custom_no-published")
            self.assertEqual(freeze["benchmark_sha256"][present_rel], hashlib.sha256(orig_bytes).hexdigest())
            self.assertIsNone(freeze["benchmark_sha256"][absent_rel])
            # Clean check passes.
            self.assertEqual(roster.check_freeze(run_dir, martian)["cases"], 50)
            # 1. Replacing the pinned evaluations file is refused by check_freeze AND published_core.
            present_file.write_text(json.dumps({urls[0]: {"other": {"tp": 9, "fp": 0}}}))
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                roster.check_freeze(run_dir, martian)
            class Scorer:
                def score_tools(self, evaluations, categories, profile, beta):
                    return {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}}
            clean_copies = {"named": 1, "gone": 0, "as_record": 1, "another_head": 0, "another_base": 0,
                            "gone_by_tool": {}, "another_base_by_tool": {}, "on_another_head": []}
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {},
                                     {"base_url": score.PUBLISHED_GATEWAY}, copies=clean_copies,
                                     benchmark_sha256=freeze["benchmark_sha256"])
            # 2. Deleting a pinned evaluations file is refused.
            present_file.unlink()
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                roster.check_freeze(run_dir, martian)
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                score.published_core(martian, "openai_gpt-5.2", Scorer(), {},
                                     {"base_url": score.PUBLISHED_GATEWAY}, copies=clean_copies,
                                     benchmark_sha256=freeze["benchmark_sha256"])
            present_file.write_bytes(orig_bytes)
            # 3. Dropping an evaluations file into a judge frozen as absent (None) is refused.
            absent_dir = martian / "offline/results/custom_no-published"
            absent_dir.mkdir(parents=True)
            (absent_dir / "evaluations.json").write_text(json.dumps({urls[0]: {"other": {"tp": 1, "fp": 0}}}))
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                roster.check_freeze(run_dir, martian)
            with self.assertRaisesRegex(ValueError, "evaluations.json differs from the freeze"):
                score.published_core(martian, "custom_no-published", Scorer(), {},
                                     {"base_url": score.PUBLISHED_GATEWAY}, copies=clean_copies,
                                     benchmark_sha256=freeze["benchmark_sha256"])
            # 4. Single-read TOCTOU: published_core parses the same bytes it hashed (not a second read).
            (absent_dir / "evaluations.json").unlink()
            reads = []
            orig_read_bytes = Path.read_bytes
            tampered_bytes = json.dumps({urls[0]: {"tampered": {"tp": 9, "fp": 0}}}).encode()
            def read_once(path_obj):
                if path_obj == present_file:
                    reads.append(path_obj)
                    return orig_bytes if len(reads) == 1 else tampered_bytes
                return orig_read_bytes(path_obj)
            seen_evals = []
            class CaptureScorer:
                def score_tools(self, evaluations, categories, profile, beta):
                    seen_evals.append(evaluations)
                    return {"other": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "recall": 0.0, "f1": 0.5}}
            with patch.object(Path, "read_bytes", read_once):
                res, omitted = score.published_core(martian, "openai_gpt-5.2", CaptureScorer(), {},
                                                    {"base_url": score.PUBLISHED_GATEWAY}, copies=clean_copies,
                                                    benchmark_sha256=freeze["benchmark_sha256"])
            self.assertEqual((len(reads), omitted), (1, None))
            self.assertIn("other", seen_evals[0][urls[0]])
            self.assertNotIn("tampered", seen_evals[0][urls[0]])
            # 5. Non-dict benchmark_sha256 (e.g. a list containing the path) is treated as unpinned, never crashes.
            res_bad, omitted_bad = score.published_core(martian, "openai_gpt-5.2", CaptureScorer(), {},
                                                        {"base_url": score.PUBLISHED_GATEWAY}, copies=clean_copies,
                                                        benchmark_sha256=[present_rel])
            self.assertEqual(res_bad, {})
            self.assertIn("did not pin", omitted_bad)

    def test_score_filtered_judge_preserves_other_scored_judges_for_same_export(self):
        # Finding 3 (c15): scoring or rescoring one judge with `--judge` preserves previously scored
        # frozen judges in results.json and results.md for the same export, while refusing to merge
        # stale, legacy, deleted, or wrong-provenance rows.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, _, tool, data = self.exported(tmp)
            urls = sorted(data)
            judges = [
                ("openai/gpt-5.2", "openai_gpt-5.2", "https://judge.invalid/v1", 2),
                ("anthropic/claude-sonnet-4-5-20250929", "anthropic_claude-sonnet-4-5-20250929", score.PUBLISHED_GATEWAY, 1),
            ]
            for model, name, base_url, tp in judges:
                folder = run_dir / "scoring/results" / name
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "evaluations.json").write_text(json.dumps({
                    u: {tool: {"tp": tp, "fp": 0, "fn": 0}} for u in urls[:2]
                }))
                (folder / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
                (folder / "judge.json").write_text(json.dumps({"model": model, "base_url": base_url}))

            # 1. Sequential single-judge invocations build up a combined report in freeze["judges"] order.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "anthropic/claude-sonnet-4-5-20250929"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r1 = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(list(r1["judges"]), ["anthropic_claude-sonnet-4-5-20250929"])
            self.assertIn("export_digests", r1)

            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r2 = json.loads((run_dir / "results.json").read_text())
            expected_pair = score.judge_names([m for m in json.loads((run_dir / "freeze.json").read_text())["judges"]
                                               if m in ("openai/gpt-5.2", "anthropic/claude-sonnet-4-5-20250929")])
            self.assertEqual(list(r2["judges"]), expected_pair)
            self.assertTrue(all(row["scored"] for row in r2["judges"].values()))
            md2 = (run_dir / "results.md").read_text()
            self.assertIn("| openai_gpt-5.2 |", md2)
            self.assertIn("| anthropic_claude-sonnet-4-5-20250929 |", md2)

            # 2. Full run writes all three frozen judges (opus unscored); subsequent --judge preserves
            #    other scored judges (sonnet) without resurrecting unscored opus.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r_full = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(list(r_full["judges"]),
                             score.judge_names(json.loads((run_dir / "freeze.json").read_text())["judges"]))
            self.assertFalse(r_full["judges"]["anthropic_claude-opus-4-5-20251101"]["scored"])

            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r_filt = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(list(r_filt["judges"]), expected_pair)
            self.assertEqual(r_filt["judges"]["anthropic_claude-sonnet-4-5-20250929"],
                             r_full["judges"]["anthropic_claude-sonnet-4-5-20250929"])

            # 3. Mismatched export_digests in prev results.json does NOT merge unselected judges.
            stale = dict(r_filt, export_digests={"data_sha256": "0" * 64, "reviews_sha256": r_filt["export_digests"]["reviews_sha256"]})
            score.publish_pair(run_dir, "results", json.dumps(stale) + "\n", "# stale\n", "1" * 64)
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r_stale = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(list(r_stale["judges"]), ["openai_gpt-5.2"])

            # 4. Legacy results.json without export_digests does NOT merge unselected judges.
            legacy = {k: v for k, v in r_filt.items() if k != "export_digests"}
            score.publish_pair(run_dir, "results", json.dumps(legacy) + "\n", "# legacy\n", "2" * 64)
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(list(json.loads((run_dir / "results.json").read_text())["judges"]), ["openai_gpt-5.2"])

            # 5. Restoring full report then tampering with sonnet's judge.json (own_judge provider) drops sonnet on merge.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            sonnet_dir = run_dir / "scoring/results/anthropic_claude-sonnet-4-5-20250929"
            orig_sonnet_meta = (sonnet_dir / "judge.json").read_bytes()
            (sonnet_dir / "judge.json").write_text(json.dumps({"provider": "claude", "model": "anthropic/claude-sonnet-4-5-20250929"}))
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(list(json.loads((run_dir / "results.json").read_text())["judges"]), ["openai_gpt-5.2"])

            # 5b. Unscored prev row (scored=False even when evaluations.json + judge.json exist) is NOT merged.
            (sonnet_dir / "judge.json").write_bytes(orig_sonnet_meta)
            unscored_prev = json.loads(json.dumps(r_filt))
            unscored_prev["judges"]["anthropic_claude-sonnet-4-5-20250929"]["scored"] = False
            score.publish_pair(run_dir, "results", json.dumps(unscored_prev) + "\n", "# unscored\n", "3" * 64)
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(list(json.loads((run_dir / "results.json").read_text())["judges"]), ["openai_gpt-5.2"])

            # 6. Deleting sonnet's evaluations.json also prevents stale merge.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            (sonnet_dir / "evaluations.json").unlink()
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", "openai/gpt-5.2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(list(json.loads((run_dir / "results.json").read_text())["judges"]), ["openai_gpt-5.2"])

    def test_own_judge_and_endpoint_judge_load_verified_step_sources_from_staging(self):
        # Finding 1 (c16): own_judge.judge() must execute verified pipeline step bytes from staging
        # (never importing live files from martian/offline or cached sys.modules), and both judges
        # refuse checkout tampering before mutating folder state or running any paid step.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian = Path(tmp, "run"), Path(tmp, "run/martian")
            run_dir.mkdir()
            published = benchmark(martian)
            marker = Path(tmp, "ran.json")
            dedup_path = martian / roster.STEP_DEDUP
            judge_path = martian / roster.STEP_JUDGE
            # Write real runnable step modules BEFORE freezing so freeze["benchmark_sha256"] pins them.
            dedup_src = (
                "import json\nfrom pathlib import Path\n"
                "class DedupLLM:\n    pass\n"
                "async def main():\n"
                f"    Path({str(judge_path)!r}).write_text('raise RuntimeError(\"tampered live step3\")\\n')\n"
                "    stage_step3 = Path('code_review_benchmark/step3_judge_comments.py')\n"
                "    if stage_step3.exists():\n"
                "        stage_step3.write_text('raise RuntimeError(\"tampered staged step3\")\\n')\n"
                "    (Path('results/claude-sonnet-5-5/dedup_groups.json')).write_text('{}')\n"
                f"    Path({str(marker)!r}).write_text(json.dumps({{'dedup': 'pinned', 'file': __file__, 'staged_exists': Path(__file__).is_file()}}))\n"
            )
            judge_src = (
                "import json\nfrom pathlib import Path\n"
                "BENCHMARK_DATA_FILE = Path('results/benchmark_data.json')\n"
                "class LLMJudge:\n    pass\n"
                "async def main():\n"
                "    bd = json.loads(Path(BENCHMARK_DATA_FILE).read_text())\n"
                "    out = {u: {r['tool']: {'tp': 1, 'fp': 0} for r in e['reviews']} for u, e in bd.items()}\n"
                "    Path('results/claude-sonnet-5-5/evaluations.json').write_text(json.dumps(out))\n"
                f"    prev = json.loads(Path({str(marker)!r}).read_text())\n"
                "    prev['judge'] = 'pinned'\n"
                "    prev['judge_file'] = __file__\n"
                "    prev['judge_staged_exists'] = Path(__file__).is_file()\n"
                f"    Path({str(marker)!r}).write_text(json.dumps(prev))\n"
            )
            dedup_path.write_text(dedup_src)
            judge_path.write_text(judge_src)
            (run_dir / "assay-pin.json").write_text(json.dumps(PIN))
            (run_dir / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            with on_github(martian=martian):
                freeze = roster.build(run_dir, martian, [], "regular", list(roster.JUDGES), own_judges=["claude-sonnet-5-5"])
            tool = "assay-regular-claude-sonnet-5-5"
            data = {url: {"reviews": [{"tool": tool, "review_comments": []}]} for url in published}
            out = run_dir / "scoring/results"
            out.mkdir(parents=True)
            (out / "benchmark_data.json").write_text(json.dumps(data))
            exported = {"cases": 50, "reviewed": 50, "comments": 0, "review_states": {"reviewed": 50}} | record_of(run_dir, freeze, tool, out / "benchmark_data.json")
            (run_dir / "export.json").write_text(json.dumps(exported))

            # Poison sys.modules to ensure own_judge.judge() ignores any pre-imported modules and never adds martian/offline to sys.path.
            poison_pkg = types.ModuleType("code_review_benchmark")
            poison_d = types.ModuleType("code_review_benchmark.step2_5_dedup_candidates")
            poison_j = types.ModuleType("code_review_benchmark.step3_judge_comments")
            poison_d.DedupLLM = poison_j.LLMJudge = type("P", (), {})
            async def fail_poison():
                raise AssertionError("poisoned sys.modules step must never run")
            poison_d.main = poison_j.main = fail_poison
            poison = {"code_review_benchmark": poison_pkg,
                      "code_review_benchmark.step2_5_dedup_candidates": poison_d,
                      "code_review_benchmark.step3_judge_comments": poison_j}
            path_before = list(sys.path)
            with patch.dict(sys.modules, poison), patch.object(sys, "argv", ["test"]):
                evals = own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                        argparse.Namespace(concurrency=1, timeout=5), exported=exported, freeze=freeze)
            self.assertEqual(sys.path, path_before)
            self.assertNotIn(str(martian / "offline"), sys.path)
            self.assertEqual(len(evals), 50)
            ran = json.loads(marker.read_text())
            self.assertEqual((ran["dedup"], ran["judge"]), ("pinned", "pinned"))
            self.assertIn(".stage-claude-sonnet-5-5-", ran["file"])
            self.assertIn(".stage-claude-sonnet-5-5-", ran["judge_file"])
            self.assertTrue(ran["staged_exists"])
            self.assertTrue(ran["judge_staged_exists"])

            # load_pipeline_steps executes verified bytes in memory even if staged disk files are poisoned or absent.
            with tempfile.TemporaryDirectory() as stage_tmp:
                pkg_dir = Path(stage_tmp, "code_review_benchmark")
                pkg_dir.mkdir()
                (pkg_dir / "step2_5_dedup_candidates.py").write_text("raise RuntimeError('disk dedup')\n")
                (pkg_dir / "step3_judge_comments.py").write_text("raise RuntimeError('disk judge')\n")
                step_bytes = {"step2_5_dedup_candidates.py": b"TAG = 'mem-dedup'\n",
                              "step3_judge_comments.py": b"TAG = 'mem-judge'\n"}
                m_dedup, m_judge = own_judge.load_pipeline_steps(Path(stage_tmp), step_bytes)
                self.assertEqual((m_dedup.TAG, m_judge.TAG), ("mem-dedup", "mem-judge"))

            # Tampering with step3 (already tampered by dedup above!) BEFORE judge() refuses before mutating folder.
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            for f in ("candidates.json", "judged.json", "judge.json", "evaluations.json", "dedup_groups.json"):
                (oj_folder / f).unlink(missing_ok=True)
            with self.assertRaisesRegex(ValueError, f"{roster.STEP_JUDGE} differs from the freeze"):
                own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                argparse.Namespace(concurrency=1, timeout=5), exported=exported, freeze=freeze)
            self.assertEqual([p.name for p in oj_folder.iterdir() if p.name != score.LOCK], [])

            # Restore step3 and tamper with step2_5 -> refused before mutating folder.
            judge_path.write_text(judge_src)
            dedup_path.write_text("# tampered\n")
            with self.assertRaisesRegex(ValueError, f"{roster.STEP_DEDUP} differs from the freeze"):
                own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                argparse.Namespace(concurrency=1, timeout=5), exported=exported, freeze=freeze)
            self.assertEqual([p.name for p in oj_folder.iterdir() if p.name != score.LOCK], [])

            # Endpoint score.judge() also refuses tampered step files before mutating folder and stages verified bytes.
            ep_folder = run_dir / "scoring/results/openai_gpt-5.2"
            with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    self.assertRaisesRegex(ValueError, f"{roster.STEP_DEDUP} differs from the freeze"):
                score.judge(run_dir, martian, "openai/gpt-5.2", tool, data, exported=exported, freeze=freeze)
            self.assertEqual([p.name for p in ep_folder.iterdir() if p.name != score.LOCK], [])

            # Restore step2_5: score.judge() stages verified code_review_benchmark/* inside stage.
            dedup_path.write_text(dedup_src)
            staged_seen = {}
            def fake_sub(cmd, **kw):
                stage = Path(kw["cwd"])
                pkg = stage / "code_review_benchmark"
                staged_seen["init"] = (pkg / "__init__.py").exists()
                staged_seen["dedup"] = (pkg / "step2_5_dedup_candidates.py").read_text()
                staged_seen["judge"] = (pkg / "step3_judge_comments.py").read_text()
                if cmd[2].endswith("step3_judge_comments"):
                    (stage / "results/openai_gpt-5.2/evaluations.json").write_text(
                        json.dumps({u: {tool: {"tp": 1, "fp": 0}} for u in data}))
                return subprocess.CompletedProcess(cmd, 0)
            with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    patch.object(score.subprocess, "run", fake_sub):
                _, rec_meta = score.judge(run_dir, martian, "openai/gpt-5.2", tool, data, exported=exported, freeze=freeze)
            self.assertTrue(staged_seen["init"])
            self.assertEqual(staged_seen["dedup"], dedup_src)
            self.assertEqual(staged_seen["judge"], judge_src)
            self.assertEqual(rec_meta["evaluations_sha256"],
                             hashlib.sha256((ep_folder / "evaluations.json").read_bytes()).hexdigest())

            # Tampering with golden_comments is refused by copy_golden, own_judge.judge, and score.judge.
            orig_gc = (martian / "offline/golden_comments/one.json").read_bytes()
            (martian / "offline/golden_comments/one.json").write_text("[]")
            try:
                with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    score.copy_golden(martian, run_dir, freeze=freeze)
                with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                    argparse.Namespace(concurrency=1, timeout=5), exported=exported, freeze=freeze)
                with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                        self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    score.judge(run_dir, martian, "openai/gpt-5.2", tool, data, exported=exported, freeze=freeze)
            finally:
                (martian / "offline/golden_comments/one.json").write_bytes(orig_gc)

            # own_judge.main() passes the verified freeze snapshot to judge() rather than letting judge() re-read freeze.json.
            seen_freeze = {}
            def capture_judge(r, m, mod, t, d, a, exported=None, freeze=None):
                seen_freeze["freeze"] = freeze
                return evals
            def capture_oj_score(*a, **kw):
                seen_freeze["oj_score_freeze"] = kw.get("freeze")
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--model", "claude-sonnet-5-5"]), \
                    patch.object(own_judge, "judge", capture_judge), \
                    patch.object(own_judge, "score", capture_oj_score):
                own_judge.main()
            self.assertEqual(seen_freeze["freeze"], freeze)
            self.assertEqual(seen_freeze["oj_score_freeze"], freeze)

            # score.main() passes the verified freeze snapshot to both judge() and results_for().
            seen_score = {}
            def capture_ep_judge(*a, **kw):
                seen_score["judge_freeze"] = kw.get("freeze")
                return evals, {"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1", "evaluations_sha256": "a" * 64}
            real_results_for = score.results_for
            def capture_results_for(*a, **kw):
                seen_score["results_freeze"] = kw.get("freeze")
                return real_results_for(*a, **kw)
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--judge", "openai/gpt-5.2"]), \
                    patch.object(score, "judge", capture_ep_judge), \
                    patch.object(score, "results_for", capture_results_for), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            self.assertEqual(seen_score["judge_freeze"], freeze)
            self.assertEqual(seen_score["results_freeze"], freeze)

            # Export/freeze benchmark_sha256 mismatch is refused by own_judge.judge() and score.judge().
            bad_freeze = dict(freeze, benchmark_sha256=dict(freeze["benchmark_sha256"], **{roster.STEP_DEDUP: "0" * 64}))
            with self.assertRaisesRegex(ValueError, "benchmark digests do not match the export"):
                own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data,
                                argparse.Namespace(concurrency=1, timeout=5), exported=exported, freeze=bad_freeze)
            with patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}), \
                    self.assertRaisesRegex(ValueError, "benchmark digests do not match the export"):
                score.judge(run_dir, martian, "openai/gpt-5.2", tool, data, exported=exported, freeze=bad_freeze)

    def test_scorers_load_score_profiles_and_categories_from_verified_bytes(self):
        # Finding 4 (c16): both score.results_for() and own_judge.score() must load score_profiles.py
        # and golden_comments categories from single-read verified bytes, never re-reading disk after
        # validation, and refusing any post-check tampering of score_profiles.py or golden_comments.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            freeze = roster.check_freeze(run_dir, martian)
            exported = score.checked_export(run_dir, freeze)[2]
            urls = sorted(data)
            evals = {u: {tool: {"tp": 1, "fp": 0}} for u in urls}
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            oj_folder.mkdir()
            sp_path = martian / roster.SCORE_PROFILES
            gc_path = martian / "offline/golden_comments/one.json"
            orig_sp = sp_path.read_bytes()
            orig_gc = gc_path.read_bytes()

            # 1. Tampering with score_profiles.py after check_freeze is refused by BOTH scorers.
            sp_path.write_text("def score_tools(*a): return {}\n")
            try:
                with self.assertRaisesRegex(ValueError, f"{roster.SCORE_PROFILES} differs from the freeze"):
                    score.results_for(run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                                      {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://j.invalid"})},
                                      freeze=freeze)
                with self.assertRaisesRegex(ValueError, f"{roster.SCORE_PROFILES} differs from the freeze"):
                    own_judge.score(run_dir, oj_folder, "claude-sonnet-5-5", tool, evals, True, True, exported, freeze=freeze)
            finally:
                sp_path.write_bytes(orig_sp)

            # 2. Tampering with golden_comments after check_freeze is refused by BOTH scorers.
            gc_path.write_text("[]")
            try:
                with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    score.results_for(run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                                      {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://j.invalid"})},
                                      freeze=freeze)
                with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    own_judge.score(run_dir, oj_folder, "claude-sonnet-5-5", tool, evals, True, True, exported, freeze=freeze)
            finally:
                gc_path.write_bytes(orig_gc)

            # 3. Replacing score_profiles.py with a directory (short-circuits before read_bytes) or unpinned freeze is refused.
            sp_path.unlink()
            sp_path.mkdir()
            def fail_read_bytes(self_path):
                raise AssertionError(f"read_bytes must not be called on non-file {self_path}")
            try:
                with patch.object(Path, "read_bytes", fail_read_bytes), \
                        self.assertRaisesRegex(ValueError, f"{roster.SCORE_PROFILES} differs from the freeze"):
                    score.load_scorer(martian, freeze=freeze)
            finally:
                sp_path.rmdir()
                sp_path.write_bytes(orig_sp)
            unpinned = dict(freeze, benchmark_sha256={k: v for k, v in freeze["benchmark_sha256"].items() if k != roster.SCORE_PROFILES})
            with self.assertRaisesRegex(ValueError, f"{roster.SCORE_PROFILES} differs from the freeze"):
                score.load_scorer(martian, freeze=unpinned)
            unpinned_gc = dict(freeze, benchmark_sha256={k: v for k, v in freeze["benchmark_sha256"].items() if k != roster.GOLDEN_COMMENTS_DIR})
            with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                roster.frozen_benchmark_directory(martian, roster.GOLDEN_COMMENTS_DIR, unpinned_gc)
            # Crucially, when the directory is missing (snapshot_directory returns None) AND freeze lacks/None-pins it,
            # None == None must still be refused.
            with tempfile.TemporaryDirectory() as missing_martian:
                self.assertEqual(roster.snapshot_directory(Path(missing_martian) / "missing"), (None, []))
                with self.assertRaisesRegex(ValueError, f"{roster.GOLDEN_COMMENTS_DIR} differs from the freeze"):
                    roster.frozen_benchmark_directory(Path(missing_martian), roster.GOLDEN_COMMENTS_DIR, unpinned_gc)

            # 4. Fallback to verified benchmark_data when golden_comments yields no categories (both direct and via run=).
            fallback_cats = roster.parse_golden_categories(
                [(Path("empty.json"), b'["not-a-dict", {"comments": null}]')],
                benchmark_data={"u": {"golden_comments": [{"comment": "c1", "category": "security"}, {"comment": "c2", "category": ""}]}},
            )
            self.assertEqual(fallback_cats, {"c1": "security"})
            gc2_path = martian / "offline/golden_comments/two.json"
            bd_path = martian / roster.BENCHMARK_DATA
            orig_gc2 = gc2_path.read_bytes()
            orig_bd = bd_path.read_bytes()
            gc_path.write_text("[]")
            gc2_path.write_text("[]")
            bd_with_gc = dict(json.loads(orig_bd))
            first_url = next(iter(bd_with_gc))
            bd_with_gc[first_url] = dict(bd_with_gc[first_url], golden_comments=[{"comment": "bd-only", "category": "security"}])
            bd_bytes = json.dumps(bd_with_gc).encode()
            bd_path.write_bytes(bd_bytes)
            try:
                empty_gc_sha, _ = roster.snapshot_directory(martian / roster.GOLDEN_COMMENTS_DIR)
                empty_gc_freeze = dict(freeze, benchmark_sha256=dict(
                    freeze["benchmark_sha256"],
                    **{roster.GOLDEN_COMMENTS_DIR: empty_gc_sha,
                       roster.BENCHMARK_DATA: hashlib.sha256(bd_bytes).hexdigest()}))
                _, loaded_fallback = score.load_verified_scoring(martian, empty_gc_freeze, run=run_dir)
                self.assertEqual(loaded_fallback, {"bd-only": "security"})
                # results_for passes its already-verified benchmark_data to load_verified_scoring for category fallback.
                seen_cats = {}
                orig_sum = score.summarise
                def spy_sum(ev, sc, cats, tl, ur):
                    seen_cats["cats"] = dict(cats)
                    return orig_sum(ev, sc, cats, tl, ur)
                with patch.object(score, "summarise", spy_sum):
                    score.results_for(run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                                      {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://j.invalid"})},
                                      freeze=empty_gc_freeze)
                self.assertEqual(seen_cats["cats"], {"bd-only": "security"})
            finally:
                gc_path.write_bytes(orig_gc)
                gc2_path.write_bytes(orig_gc2)
                bd_path.write_bytes(orig_bd)

            # 5. Swapping freeze.json together with golden.json, overlap.json, or manifest.json does not bypass
            #    scopes(run, freeze=freeze) or own_judge.score(..., freeze=freeze).
            orig_f = (run_dir / "freeze.json").read_bytes()
            orig_g = (run_dir / "golden.json").read_bytes()
            orig_o = (run_dir / "overlap.json").read_bytes()
            orig_m = (run_dir / "manifest.json").read_bytes()
            alt_g = json.dumps(list(reversed(json.loads(orig_g)))).encode()
            alt_f_g = dict(freeze, golden_sha256=hashlib.sha256(alt_g).hexdigest())
            try:
                (run_dir / "freeze.json").write_text(json.dumps(alt_f_g))
                (run_dir / "golden.json").write_bytes(alt_g)
                with self.assertRaisesRegex(ValueError, "golden links differ from the freeze"):
                    score.scopes(run_dir, freeze=freeze)
                with self.assertRaisesRegex(ValueError, "golden links differ from the freeze"):
                    own_judge.score(run_dir, oj_folder, "claude-sonnet-5-5", tool, evals, True, True, exported, freeze=freeze)
                with self.assertRaisesRegex(ValueError, "golden links differ from the freeze"):
                    score.results_for(run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                                      {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://j.invalid"})},
                                      freeze=freeze)
            finally:
                (run_dir / "freeze.json").write_bytes(orig_f)
                (run_dir / "golden.json").write_bytes(orig_g)

            # Swapping freeze.json + benchmark_data.json is refused by results_for(..., freeze=freeze).
            alt_bd_map = dict(list(json.loads(orig_bd).items())[:-1])
            alt_bd_bytes = json.dumps(alt_bd_map).encode()
            alt_f_bd = dict(freeze, benchmark_sha256=dict(freeze["benchmark_sha256"],
                                                          **{roster.BENCHMARK_DATA: hashlib.sha256(alt_bd_bytes).hexdigest()}))
            try:
                (run_dir / "freeze.json").write_text(json.dumps(alt_f_bd))
                bd_path.write_bytes(alt_bd_bytes)
                with self.assertRaisesRegex(ValueError, f"{roster.BENCHMARK_DATA} differs from the freeze"):
                    score.results_for(run_dir, martian, tool, ["openai/gpt-5.2"], exported,
                                      {"openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://j.invalid"})},
                                      freeze=freeze)
            finally:
                (run_dir / "freeze.json").write_bytes(orig_f)
                bd_path.write_bytes(orig_bd)

            alt_o = json.dumps({"checked": True, "rosters": [{"path": "x"}], "overlapping": [{"index": 0}]}).encode()
            alt_f_o = dict(freeze, overlap_sha256=hashlib.sha256(alt_o).hexdigest())
            try:
                (run_dir / "freeze.json").write_text(json.dumps(alt_f_o))
                (run_dir / "overlap.json").write_bytes(alt_o)
                with self.assertRaisesRegex(ValueError, "overlap check differs from the freeze"):
                    score.scopes(run_dir, freeze=freeze)
            finally:
                (run_dir / "freeze.json").write_bytes(orig_f)
                (run_dir / "overlap.json").write_bytes(orig_o)

            alt_m = json.dumps(list(reversed(json.loads(orig_m)))).encode()
            alt_f_m = dict(freeze, manifest_sha256=hashlib.sha256(alt_m).hexdigest())
            try:
                (run_dir / "freeze.json").write_text(json.dumps(alt_f_m))
                (run_dir / "manifest.json").write_bytes(alt_m)
                with self.assertRaisesRegex(ValueError, "roster differs from the frozen manifest"):
                    score.scopes(run_dir, freeze=freeze)
                with self.assertRaisesRegex(ValueError, "roster differs from the frozen manifest"):
                    score.checked_export(run_dir, freeze)
                with self.assertRaises(SystemExit) as stopped_cur:
                    score.check_current_export(run_dir, exported)
                self.assertIn("reviews or freeze changed", str(stopped_cur.exception))
            finally:
                (run_dir / "freeze.json").write_bytes(orig_f)
                (run_dir / "manifest.json").write_bytes(orig_m)

    def test_filtered_judge_merge_refuses_stale_or_unpinned_evaluations(self):
        # Finding 5 (c16): if judge A resumes and saves new evaluations without publishing results.json,
        # scoring judge B with `--judge B` must detect the evaluations_sha256 mismatch and refuse to
        # republish A's stale counts; legacy rows lacking evaluations_sha256 are also never merged.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp)
            urls = sorted(data)
            sonnet = "anthropic/claude-sonnet-4-5-20250929"
            sonnet_name = "anthropic_claude-sonnet-4-5-20250929"
            gpt = "openai/gpt-5.2"
            gpt_name = "openai_gpt-5.2"
            s_dir = run_dir / "scoring/results" / sonnet_name
            g_dir = run_dir / "scoring/results" / gpt_name
            s_dir.mkdir(parents=True)
            g_dir.mkdir(parents=True)
            # Judge A initially finishes 1 case and publishes results.json.
            partial_evals = json.dumps({urls[0]: {tool: {"tp": 1, "fp": 0, "fn": 0}}})
            (s_dir / "evaluations.json").write_text(partial_evals)
            (s_dir / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (s_dir / "judge.json").write_text(json.dumps({"model": sonnet, "base_url": score.PUBLISHED_GATEWAY}))
            (g_dir / "evaluations.json").write_text(json.dumps({u: {tool: {"tp": 2, "fp": 0, "fn": 0}} for u in urls[:2]}))
            (g_dir / "judged.json").write_text(json.dumps(score.candidate_digests(data, tool)))
            (g_dir / "judge.json").write_text(json.dumps({"model": gpt, "base_url": "https://judge.invalid/v1"}))

            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", sonnet]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r1 = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(r1["judges"][sonnet_name]["all_cases"]["cases"], 1)
            self.assertEqual(r1["judges"][sonnet_name]["evaluations_sha256"],
                             hashlib.sha256(partial_evals.encode()).hexdigest())

            # 1. While A's evaluations.json is unchanged, `--judge B` preserves A's row + digest.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", gpt]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r2 = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(set(r2["judges"]), {sonnet_name, gpt_name})
            self.assertEqual(r2["judges"][sonnet_name]["evaluations_sha256"],
                             hashlib.sha256(partial_evals.encode()).hexdigest())

            # 2. Judge A resumes, writes 3 cases to evaluations.json, and crashes before publishing results.json.
            more_evals = json.dumps({u: {tool: {"tp": 1, "fp": 0, "fn": 0}} for u in urls[:3]})
            (s_dir / "evaluations.json").write_text(more_evals)
            # Scoring B now must NOT republish A's stale 1-case row.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", gpt]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            r3 = json.loads((run_dir / "results.json").read_text())
            self.assertEqual(list(r3["judges"]), [gpt_name])

            # 3. Legacy results.json row lacking evaluations_sha256 (or empty/non-str) is refused on merge.
            with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                score.main()
            full_rep_text = (run_dir / "results.json").read_text()
            for bad_val in (None, "", 12345):
                rep_data = json.loads(full_rep_text)
                if bad_val is None:
                    rep_data["judges"][sonnet_name].pop("evaluations_sha256", None)
                else:
                    rep_data["judges"][sonnet_name]["evaluations_sha256"] = bad_val
                (run_dir / "results.json").unlink()
                (run_dir / "results.json").write_text(json.dumps(rep_data))
                with patch.object(sys, "argv", ["score.py", str(run_dir), "--rescore", "--judge", gpt]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    score.main()
                r_bad = json.loads((run_dir / "results.json").read_text())
                self.assertEqual(list(r_bad["judges"]), [gpt_name], f"merged with bad_val={bad_val!r}")

    def test_own_judge_ask_uses_utf8_encoding_under_ascii_locale(self):
        # Finding 2 (c17): own_judge.ask passes encoding="utf-8" to subprocess.run so non-ASCII prompts
        # and CLI outputs work even under an ASCII locale (LC_ALL=C) with UTF-8 mode disabled.
        seen_kwargs = {}

        def fake_run(command, **kwargs):
            seen_kwargs.update(kwargs)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"is_error": False, "result": "ok — café"}), stderr="")

        with patch.object(own_judge.subprocess, "run", side_effect=fake_run):
            out = own_judge.ask("Prompt with café — 日本語", "claude-sonnet-5-5", 30)
        self.assertEqual(out, "ok — café")
        self.assertEqual(seen_kwargs.get("encoding"), "utf-8")
        self.assertTrue(seen_kwargs.get("text"))

        # End-to-end real subprocess under LC_ALL=C + PYTHONUTF8=0 + `-X utf8=0` with a stub `claude`.
        with tempfile.TemporaryDirectory() as tmp:
            stub_dir = Path(tmp, "bin")
            stub_dir.mkdir()
            stub = stub_dir / "claude"
            stub.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "raw = sys.stdin.buffer.read().decode('utf-8')\n"
                "if '--model' in sys.argv and sys.argv[sys.argv.index('--model') + 1] == 'fail-model':\n"
                "    sys.stderr.buffer.write('err: naïve ✗\\n'.encode('utf-8'))\n"
                "    sys.exit(2)\n"
                "sys.stdout.buffer.write(json.dumps({'is_error': False, 'result': 'echo:' + raw}, ensure_ascii=False).encode('utf-8'))\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            rig_dir = Path(__file__).resolve().parent
            rb_dir = rig_dir.parent / "reviewbench-219"
            child_env = {
                "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}",
                "LC_ALL": "C",
                "LANG": "C",
                "LC_CTYPE": "C",
                "PYTHONUTF8": "0",
                "HOME": os.environ.get("HOME", tmp),
            }
            probe = (
                f"import locale, sys; sys.path[:0] = [{str(rig_dir)!r}, {str(rb_dir)!r}]; "
                "assert locale.getpreferredencoding(False).upper() in ('ASCII', 'US-ASCII', 'ANSI_X3.4-1968'), "
                "locale.getpreferredencoding(False); "
                "import own_judge; "
                "out = own_judge.ask('Review café — 日本語 🚀', 'claude-sonnet-5-5', 30, system_prompt='Sys: résumé'); "
                "assert out == 'echo:Review café — 日本語 🚀', repr(out); "
                "big_sys = 'Système 日本語 ' * 3000; "
                "out2 = own_judge.ask('Body café', 'claude-sonnet-5-5', 30, system_prompt=big_sys); "
                "assert out2 == 'echo:Body café', repr(out2)"
            )
            res = subprocess.run([sys.executable, "-X", "utf8=0", "-c", probe], env=child_env, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout!r} stderr={res.stderr!r}")

            # Non-ASCII stderr on failure also decodes cleanly under ASCII locale.
            probe_err = (
                f"import sys; sys.path[:0] = [{str(rig_dir)!r}, {str(rb_dir)!r}]; "
                "import own_judge\n"
                "try:\n"
                "    own_judge.ask('café', 'fail-model', 30)\n"
                "except RuntimeError as e:\n"
                "    assert 'naïve ✗' in str(e), repr(str(e))\n"
                "else:\n"
                "    raise AssertionError('expected RuntimeError')\n"
            )
            res_err = subprocess.run([sys.executable, "-X", "utf8=0", "-c", probe_err], env=child_env, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(res_err.returncode, 0, f"stdout={res_err.stdout!r} stderr={res_err.stderr!r}")

    def test_judges_stage_private_verified_golden_comments_not_symlink(self):
        # Finding 3 (c17): both score.judge and own_judge.judge must write verified golden comment
        # bytes into each judge's private stage directory (never symlinking scoring/golden_comments),
        # so edits to scoring/golden_comments or the checkout after copy_golden cannot alter verdicts.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"], own_judges=["claude-sonnet-5-5"])
            freeze = json.loads((run_dir / "freeze.json").read_text())
            exported = json.loads((run_dir / "export.json").read_text())
            orig_one = (martian / "offline/golden_comments/one.json").read_bytes()
            orig_two = (martian / "offline/golden_comments/two.json").read_bytes()

            # 1. Endpoint judge: tamper with scoring/golden_comments AND martian checkout right after copy_golden,
            #    and even delete scoring/golden_comments between step 1 and step 2.
            real_copy_ep = score.copy_golden

            def copy_then_tamper_ep(m, r, freeze=None):
                entries = real_copy_ep(m, r, freeze=freeze)
                (r / "scoring/golden_comments/one.json").write_text("[]")
                (r / "scoring/golden_comments/rogue.json").write_text("[]")
                (m / "offline/golden_comments/one.json").write_text("[]")
                return entries

            ep_seen = []

            def ep_steps(command, **options):
                stage = Path(options["cwd"])
                gdir = stage / "golden_comments"
                ep_seen.append({
                    "step": command[2],
                    "is_symlink": gdir.is_symlink(),
                    "names": sorted(p.name for p in gdir.iterdir()),
                    "one": (gdir / "one.json").read_bytes(),
                    "two": (gdir / "two.json").read_bytes(),
                })
                if len(ep_seen) == 1:
                    shutil.rmtree(run_dir / "scoring/golden_comments")
                folder = stage.resolve() / "results/openai_gpt-5.2"
                (folder / "evaluations.json").write_text(json.dumps({next(iter(data)): {tool: {"tp": 1, "fp": 0}}}))

            try:
                with patch.object(score, "copy_golden", side_effect=copy_then_tamper_ep), \
                        patch.object(score.subprocess, "run", side_effect=ep_steps), \
                        patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                    score.judge(run_dir, martian, "openai/gpt-5.2", tool, data, exported=exported, freeze=freeze)
            finally:
                (martian / "offline/golden_comments/one.json").write_bytes(orig_one)
            self.assertEqual(len(ep_seen), 2)
            for row in ep_seen:
                self.assertFalse(row["is_symlink"], row)
                self.assertEqual(row["names"], ["one.json", "two.json"])
                self.assertEqual(row["one"], orig_one)
                self.assertEqual(row["two"], orig_two)

            # 2. Subscription judge: tamper right after copy_golden and between dedup and judge_comments.
            (martian / "offline/code_review_benchmark/step2_5_dedup_candidates.py").write_text(
                "import json\nfrom pathlib import Path\n"
                "class DedupLLM: pass\n"
                "async def main():\n"
                "    g = Path('golden_comments')\n"
                "    assert not g.is_symlink(), 'golden_comments must not be a symlink'\n"
                "    assert sorted(p.name for p in g.iterdir()) == ['one.json', 'two.json']\n"
                "    Path('results/claude-sonnet-5-5/step1_seen.bin').write_bytes((g / 'one.json').read_bytes())\n"
            )
            (martian / "offline/code_review_benchmark/step3_judge_comments.py").write_text(
                "import json\nfrom pathlib import Path\n"
                "class LLMJudge: pass\n"
                "BENCHMARK_DATA_FILE = Path('results/benchmark_data.json')\n"
                "async def main():\n"
                "    g = Path('golden_comments')\n"
                "    assert not g.is_symlink(), 'golden_comments must not be a symlink'\n"
                "    assert sorted(p.name for p in g.iterdir()) == ['one.json', 'two.json']\n"
                "    Path('results/claude-sonnet-5-5/step2_seen.bin').write_bytes((g / 'one.json').read_bytes())\n"
                "    Path('results/claude-sonnet-5-5/evaluations.json').write_text('{}')\n"
            )
            # Re-pin step digests in freeze + export for our test step bodies.
            freeze["benchmark_sha256"][roster.STEP_DEDUP] = roster.digest(martian / roster.STEP_DEDUP)
            freeze["benchmark_sha256"][roster.STEP_JUDGE] = roster.digest(martian / roster.STEP_JUDGE)
            (run_dir / "freeze.json").write_text(json.dumps(freeze))
            exported["benchmark_sha256"] = dict(freeze["benchmark_sha256"])
            (run_dir / "export.json").write_text(json.dumps(exported))

            real_copy_oj = own_judge.copy_golden

            def copy_then_tamper_oj(m, r, freeze=None):
                entries = real_copy_oj(m, r, freeze=freeze)
                (r / "scoring/golden_comments/one.json").write_text("[]")
                (r / "scoring/golden_comments/rogue.json").write_text("[]")
                (m / "offline/golden_comments/one.json").write_text("[]")
                return entries

            args = argparse.Namespace(concurrency=2, timeout=5)
            try:
                with patch.object(own_judge, "copy_golden", side_effect=copy_then_tamper_oj):
                    own_judge.judge(run_dir, martian, "claude-sonnet-5-5", tool, data, args, exported=exported, freeze=freeze)
            finally:
                (martian / "offline/golden_comments/one.json").write_bytes(orig_one)
            oj_folder = run_dir / "scoring/results/claude-sonnet-5-5"
            self.assertEqual((oj_folder / "step1_seen.bin").read_bytes(), orig_one)
            self.assertEqual((oj_folder / "step2_seen.bin").read_bytes(), orig_one)

            # 3. staged_export with explicit empty golden_entries=[] creates an empty private dir (never symlinks shared).
            (run_dir / "scoring/golden_comments").mkdir(parents=True, exist_ok=True)
            (run_dir / "scoring/golden_comments/shared.json").write_text("[]")
            with score.staged_export(run_dir, oj_folder, "claude-sonnet-5-5", data, golden_entries=[]) as stage:
                gdir = stage / "golden_comments"
                self.assertFalse(gdir.is_symlink())
                self.assertEqual(list(gdir.iterdir()), [])
            with score.staged_export(run_dir, oj_folder, "claude-sonnet-5-5", data,
                                     golden_entries=[(Path("nested/sub.json"), b"[1]")]) as stage:
                gdir = stage / "golden_comments"
                self.assertFalse(gdir.is_symlink())
                self.assertEqual((gdir / "nested/sub.json").read_bytes(), b"[1]")

            # 4. staged_export with golden_entries=None preserves the legacy symlink fallback.
            with score.staged_export(run_dir, oj_folder, "claude-sonnet-5-5", data) as stage:
                gdir = stage / "golden_comments"
                self.assertTrue(gdir.is_symlink())
                self.assertEqual(gdir.resolve(), (run_dir / "scoring/golden_comments").resolve())

            # 5. score.judge without freeze.json still stages private non-symlink golden_comments.
            legacy_run = Path(tmp, "legacy-run")
            (legacy_run / "scoring/results").mkdir(parents=True)
            (legacy_run / "export.json").write_text("{}")
            leg_seen = []

            def leg_steps(command, **options):
                gdir = Path(options["cwd"]) / "golden_comments"
                leg_seen.append((gdir.is_symlink(), (gdir / "one.json").read_bytes()))
                (Path(options["cwd"]).resolve() / "results/openai_gpt-5.2/evaluations.json").write_text("{}")

            with patch.object(score.subprocess, "run", side_effect=leg_steps), \
                    patch.dict(os.environ, {"MARTIAN_API_KEY": "k", "MARTIAN_BASE_URL": "https://judge.invalid/v1"}):
                score.judge(legacy_run, martian, "openai/gpt-5.2", tool, data, freeze=None)
            self.assertEqual(leg_seen, [(False, orig_one), (False, orig_one)])

            # 6. copy_golden without freeze raises FileNotFoundError if source directory is missing.
            with self.assertRaises(FileNotFoundError):
                score.copy_golden(Path(tmp, "no-martian"), run_dir)

    def test_score_markdown_shows_unjudged_and_judge_errors_per_scope(self):
        # Finding 4 (c17): score.markdown must surface both unjudged counts and judge-error counts
        # beside every scope's metrics (including when 0 cases were judged so profile rows are empty).
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, overlapping=1, judges=["openai/gpt-5.2", "anthropic/claude-sonnet-4-5-20250929"])
            exported = json.loads((run_dir / "export.json").read_text())
            urls, free = score.scopes(run_dir)
            overlapping_url = next(u for u in urls if u not in free)
            free_urls = list(free)
            evals = {}
            for u in urls:
                evals[u] = {tool: {"tp": 1, "fp": 0, "errors_count": 0}}
            # Overlapping case has judge errors (not skipped); one overlap-free case also has judge errors;
            # another overlap-free case is skipped (unjudged).
            evals[overlapping_url][tool]["errors_count"] = 2
            evals[free_urls[0]][tool]["errors_count"] = 1
            evals[free_urls[1]][tool] = {"skipped": True}
            # Second judge skipped every single case -> 0 judged, 50 unjudged (49 overlap-free), empty profiles.
            all_skipped = {u: {tool: {"skipped": True}} for u in urls}
            results = score.results_for(
                run_dir, martian, tool,
                ["openai/gpt-5.2", "anthropic/claude-sonnet-4-5-20250929"],
                exported,
                {
                    "openai_gpt-5.2": (evals, {"model": "openai/gpt-5.2", "base_url": "https://judge.invalid/v1"}),
                    "anthropic_claude-sonnet-4-5-20250929": (all_skipped, {"model": "anthropic/claude-sonnet-4-5-20250929",
                                                                           "base_url": "https://judge.invalid/v1"}),
                },
            )
            md = score.markdown(results)
            self.assertIn("| Judge | Cases | Unjudged | Judge errors | Profile | TP | FP | FN | Precision | Recall | F1 |", md)
            self.assertIn("|---|---|---|---|---|---|---|---|---|---|---|", md)
            # all_cases: 49 judged, 1 unjudged, 2 cases with judge errors.
            self.assertIn("| openai_gpt-5.2 | 49 | 1 | 2 | core |", md)
            # overlap_free: 48 judged, 1 unjudged, 1 case with judge errors (overlapping error excluded).
            self.assertIn("| openai_gpt-5.2 | 48 (overlap-free) | 1 | 1 | core |", md)
            # All-skipped judge reports 0 judged and 50/49 unjudged in both scopes.
            self.assertIn("| anthropic_claude-sonnet-4-5-20250929 | 0 | 50 | 0 | core |", md)
            self.assertIn("| anthropic_claude-sonnet-4-5-20250929 | 0 (overlap-free) | 49 | 0 | core |", md)
            # When real score_tools returns None for every profile (empty subset), markdown still emits
            # the scope's cases/unjudged/errors row instead of dropping the judge from the table.
            empty_profiles = json.loads(json.dumps(results))
            for sc in ("all_cases", "overlap_free"):
                empty_profiles["judges"]["anthropic_claude-sonnet-4-5-20250929"][sc]["profiles"] = {
                    p: None for p in score.PROFILES
                }
            self.assertNotIn("| openai_gpt-5.2 | 49 | 1 | 2 | | | | | | | |", md)
            md_empty = score.markdown(empty_profiles)
            self.assertIn("| anthropic_claude-sonnet-4-5-20250929 | 0 | 50 | 0 | | | | | | | |", md_empty)
            self.assertIn("| anthropic_claude-sonnet-4-5-20250929 | 0 (overlap-free) | 49 | 0 | | | | | | | |", md_empty)
            # Scope missing optional unjudged / with_judge_errors keys (or None) defaults cleanly to 0.
            minimal = json.loads(json.dumps(results))
            minimal["judges"]["openai_gpt-5.2"]["all_cases"].pop("unjudged")
            minimal["judges"]["openai_gpt-5.2"]["all_cases"]["with_judge_errors"] = None
            md_min = score.markdown(minimal)
            self.assertIn("| openai_gpt-5.2 | 49 | 0 | 0 | core |", md_min)

    def test_first_publication_and_link_never_expose_partial_pair(self):
        # Finding 6 (c17): first publish_pair and first link_report_pair must install both public
        # symlinks before creating .<stem>.current, so an interruption between JSON and MD never
        # leaves results.json readable without results.md.
        orig_ensure = roster._ensure_symlink
        orig_replace = roster.os.replace

        with tempfile.TemporaryDirectory() as tmp:
            rec = {"cases": 50, "version": "first"}
            md_body = "# First report\n"
            gen = roster.report_generation(rec, md_body)
            j_text = json.dumps(rec | {"report_generation": gen}) + "\n"
            m_text = f"{md_body}\nReport generation: `{gen}`\n"

            # 1. Fresh publish_pair interrupted after results.json symlink and before results.md symlink.
            d = Path(tmp, "fresh-pub")
            d.mkdir()

            def fail_on_md(link_path, target):
                if Path(link_path).name == "results.md":
                    raise KeyboardInterrupt("interrupted after json symlink")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_md), self.assertRaises(KeyboardInterrupt):
                roster.publish_pair(d, "results", j_text, m_text, gen)
            self.assertFalse((d / "results.json").exists())
            self.assertFalse((d / "results.md").exists())
            self.assertFalse((d / ".results.current").is_symlink())
            self.assertEqual(list((d / ".results.generations").iterdir()), [])
            with self.assertRaises(FileNotFoundError):
                roster.read_report_pair(d / "results.json", d / "results.md")

            # Retrying completes cleanly and exposes both files atomically.
            events = []

            def trace_ensure(link_path, target):
                events.append(("ensure", Path(link_path).name))
                return orig_ensure(link_path, target)

            def trace_replace(src, dst):
                if Path(dst).name == ".results.current":
                    events.append(("replace", ".results.current"))
                return orig_replace(src, dst)

            with patch.object(roster, "_ensure_symlink", side_effect=trace_ensure), \
                    patch.object(roster.os, "replace", side_effect=trace_replace):
                roster.publish_pair(d, "results", j_text, m_text, gen)
            self.assertLess(events.index(("ensure", "results.md")), events.index(("replace", ".results.current")))
            got_rec, got_md, got_gen = roster.read_report_pair(d / "results.json", d / "results.md")
            self.assertEqual((got_rec["version"], got_gen), ("first", gen))
            self.assertIn("# First report", got_md)

            # 2. Fresh publish_pair with an orphaned stale .results.current symlink unlinks it before installing links.
            d_stale = Path(tmp, "stale-current")
            d_stale.mkdir()
            old_dir = d_stale / ".results.generations/old-gen"
            old_dir.mkdir(parents=True)
            (old_dir / "results.json").write_text(json.dumps({"cases": 1, "version": "stale"}))
            (old_dir / "results.md").write_text("# Stale\n")
            os.symlink(".results.generations/old-gen", d_stale / ".results.current")
            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_md), self.assertRaises(KeyboardInterrupt):
                roster.publish_pair(d_stale, "results", j_text, m_text, gen)
            self.assertFalse((d_stale / "results.json").exists())
            self.assertFalse((d_stale / "results.md").exists())
            self.assertFalse((d_stale / ".results.current").is_symlink())

            # 3. Fresh link_report_pair interrupted after own-results.json symlink and before own-results.md symlink.
            root = Path(tmp, "fresh-link")
            jdir = root / "scoring/results/claude-sonnet-5-5"
            jdir.mkdir(parents=True)
            roster.publish_pair(jdir, "own-results", j_text, m_text, gen)

            def fail_on_own_md(link_path, target):
                if Path(link_path).name == "own-results.md":
                    raise KeyboardInterrupt("interrupted after own json symlink")
                return orig_ensure(link_path, target)

            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_own_md), self.assertRaises(KeyboardInterrupt):
                roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            self.assertFalse((root / "own-results.json").exists())
            self.assertFalse((root / "own-results.md").exists())
            self.assertFalse((root / ".own-results.current").is_symlink())

            # Also verify orphaned stale .own-results.current is cleared before first link in a clean root.
            root_stale = Path(tmp, "fresh-link-stale")
            jdir_stale = root_stale / "scoring/results/claude-sonnet-5-5"
            jdir_stale.mkdir(parents=True)
            roster.publish_pair(jdir_stale, "own-results", j_text, m_text, gen)
            os.symlink("scoring/results/claude-sonnet-5-5/.own-results.current", root_stale / ".own-results.current")
            with patch.object(roster, "_ensure_symlink", side_effect=fail_on_own_md), self.assertRaises(KeyboardInterrupt):
                roster.link_report_pair(root_stale, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            self.assertFalse((root_stale / "own-results.json").exists())
            self.assertFalse((root_stale / "own-results.md").exists())
            self.assertFalse((root_stale / ".own-results.current").is_symlink())

            # Retry links both cleanly.
            roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            got_r, _, got_g = roster.read_report_pair(root / "own-results.json", root / "own-results.md")
            self.assertEqual((got_r["version"], got_g), ("first", gen))

            # 4. Updating an already-canonical pair via publish_pair or link_report_pair NEVER unlinks .current.
            rec2 = {"cases": 50, "version": "second"}
            gen2 = roster.report_generation(rec2, "# Second report\n")
            j_text2 = json.dumps(rec2 | {"report_generation": gen2}) + "\n"
            m_text2 = f"# Second report\n\nReport generation: `{gen2}`\n"
            unlinked = []
            orig_unlink = Path.unlink

            def watch_unlink(self_path, *a, **k):
                unlinked.append(self_path.name)
                return orig_unlink(self_path, *a, **k)

            with patch.object(Path, "unlink", watch_unlink):
                roster.publish_pair(d, "results", j_text2, m_text2, gen2)
                roster.link_report_pair(root, "own-results", "scoring/results/claude-sonnet-5-5/.own-results.current")
            self.assertNotIn(".results.current", unlinked)
            self.assertNotIn(".own-results.current", unlinked)

    def test_own_judge_binds_report_to_export_and_evaluations_digests(self):
        # Finding 3 (c20): own_judge.score() binds own-results.json (and report_generation) to the
        # exact evaluations.json bytes scored and export.json digests across both judging and --rescore.
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, martian, tool, data = self.exported(tmp, judges=["openai/gpt-5.2"])
            exp = json.loads((run_dir / "export.json").read_text())
            model = "claude-sonnet-5-5"
            urls = sorted(data)
            folder = run_dir / "scoring/results" / model
            folder.mkdir()
            ev1 = {url: {tool: {"tp": 1, "fp": 0, "fn": 0}} for url in urls}
            ev1_bytes = json.dumps(ev1).encode("utf-8")
            (folder / "evaluations.json").write_bytes(ev1_bytes)
            (folder / "judged.json").write_text(json.dumps(own_judge.candidate_digests(data, tool)))
            (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}))

            # 1. --rescore binds own-results.json to exact evaluations_sha256 and export_digests.
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            rep1 = json.loads((folder / "own-results.json").read_text())
            root_rep1 = json.loads((run_dir / "own-results.json").read_text())
            self.assertEqual(rep1, root_rep1)
            self.assertEqual(rep1["evaluations_sha256"], hashlib.sha256(ev1_bytes).hexdigest())
            self.assertEqual(rep1["export_digests"], {
                "data_sha256": exp["data_sha256"],
                "reviews_sha256": exp["reviews_sha256"],
            })
            gen1 = rep1["report_generation"]

            # 2. Different evaluations.json bytes (even with identical aggregate counts) change evaluations_sha256
            #    and report_generation on rescore.
            ev2_bytes = (json.dumps(ev1, indent=2) + "\n").encode("utf-8")
            self.assertNotEqual(ev2_bytes, ev1_bytes)
            (folder / "evaluations.json").write_bytes(ev2_bytes)
            with patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            rep2 = json.loads((folder / "own-results.json").read_text())
            self.assertEqual(rep2["evaluations_sha256"], hashlib.sha256(ev2_bytes).hexdigest())
            self.assertNotEqual(rep2["evaluations_sha256"], rep1["evaluations_sha256"])
            self.assertNotEqual(rep2["report_generation"], gen1)

            # 3. Single-read binding: if evaluations.json changes after saved() read it, own-results.json
            #    still records the SHA-256 of the exact bytes that were scored.
            orig_stale = own_judge.stale_cases
            ev3_bytes = (json.dumps({url: {tool: {"tp": 0, "fp": 1, "fn": 1}} for url in urls})).encode("utf-8")
            def overwrite_after_read(state, saved_d, fresh_d, t):
                (folder / "evaluations.json").write_bytes(ev3_bytes)
                return orig_stale(state, saved_d, fresh_d, t)
            with patch.object(own_judge, "stale_cases", overwrite_after_read), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir), "--rescore"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            rep3 = json.loads((folder / "own-results.json").read_text())
            self.assertEqual(rep3["evaluations_sha256"], hashlib.sha256(ev2_bytes).hexdigest())
            self.assertNotEqual(rep3["evaluations_sha256"], hashlib.sha256(ev3_bytes).hexdigest())

            # 4. Judging path (non-rescore) also returns _Evaluations carrying exact sha256 and binds report
            #    even if evaluations.json on disk is modified after judge() reads it.
            ev4_bytes = json.dumps({url: {tool: {"tp": 1, "fp": 1, "fn": 0}} for url in urls}).encode("utf-8")
            ev4_post = json.dumps({url: {tool: {"tp": 0, "fp": 0, "fn": 2}} for url in urls}).encode("utf-8")
            (folder / "evaluations.json").write_bytes(ev4_bytes)
            async def noop():
                return None
            dedup_mod = types.SimpleNamespace(DedupLLM=object, main=noop)
            judge_mod = types.SimpleNamespace(LLMJudge=object, main=noop)
            loaded = [dedup_mod, judge_mod]
            orig_judged_digests = own_judge.judged_digests
            def overwrite_after_judge_read(fld, fresh, t):
                (folder / "evaluations.json").write_bytes(ev4_post)
                return orig_judged_digests(fld, fresh, t)
            with patch.object(own_judge, "copy_golden", return_value=[]), \
                    patch.object(own_judge, "verified_pipeline_sources", return_value={"step2_5_dedup_candidates.py": b"", "step3_judge_comments.py": b""}), \
                    patch.object(own_judge, "load_verified_module", side_effect=lambda *a, **k: loaded.pop(0)), \
                    patch.object(own_judge, "judged_digests", overwrite_after_judge_read), \
                    patch.object(sys, "argv", ["own_judge.py", str(run_dir)]), \
                    contextlib.redirect_stdout(io.StringIO()):
                own_judge.main()
            rep4 = json.loads((folder / "own-results.json").read_text())
            self.assertEqual(rep4["evaluations_sha256"], hashlib.sha256(ev4_bytes).hexdigest())
            self.assertNotEqual(rep4["evaluations_sha256"], hashlib.sha256(ev4_post).hexdigest())
            self.assertEqual(rep4["export_digests"], {
                "data_sha256": exp["data_sha256"],
                "reviews_sha256": exp["reviews_sha256"],
            })

            # 5. Direct score() call with evaluations_sha256=None uses _Evaluations.sha256 (not overwritten disk),
            #    and when passed a plain dict falls back to hashing folder/evaluations.json.
            ev_obj = own_judge._Evaluations(json.loads(ev4_bytes))
            ev_obj.sha256 = hashlib.sha256(ev4_bytes).hexdigest()
            ev5_bytes = json.dumps({url: {tool: {"tp": 0, "fp": 0, "fn": 1}} for url in urls}).encode("utf-8")
            (folder / "evaluations.json").write_bytes(ev5_bytes)
            with contextlib.redirect_stdout(io.StringIO()):
                own_judge.score(run_dir, folder, model, tool, ev_obj, False, True, exp)
            rep5 = json.loads((folder / "own-results.json").read_text())
            self.assertEqual(rep5["evaluations_sha256"], hashlib.sha256(ev4_bytes).hexdigest())
            self.assertNotEqual(rep5["evaluations_sha256"], hashlib.sha256(ev5_bytes).hexdigest())
            with contextlib.redirect_stdout(io.StringIO()):
                own_judge.score(run_dir, folder, model, tool, json.loads(ev5_bytes), False, True, exp)
            rep6 = json.loads((folder / "own-results.json").read_text())
            self.assertEqual(rep6["evaluations_sha256"], hashlib.sha256(ev5_bytes).hexdigest())


class PairedTest(unittest.TestCase):
    @staticmethod
    def by_pr():
        """The analysis scripts' test, read as they read it."""
        spec = importlib.util.spec_from_file_location("by_pr", Path(__file__).with_name("results") / "analysis" / "by_pr.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_each_pull_request_s_net_gain_is_flipped_as_a_whole(self):
        by_pr = self.by_pr()
        self.assertFalse(hasattr(by_pr, "sign_test"))
        perm_test = by_pr.sign_flip_permutation_test
        # Of every assignment of a sign to each pull request's net gain, those lying as far from zero as
        # the one observed are counted, against the same count made one assignment at a time.
        random.seed(20261211)
        for _ in range(200):
            nets = [random.randint(-6, 6) for _ in range(random.randint(0, 9))]
            counted = sum(abs(sum(sign * net for sign, net in zip(signs, nets))) >= abs(sum(nets))
                          for signs in itertools.product((1, -1), repeat=len(nets))) / 2 ** len(nets)
            self.assertEqual(perm_test(nets), counted)
        # One pull request losing six golden comments, with no other difference, is one observation: no
        # assignment lies farther from zero than the one observed.
        self.assertEqual(perm_test([-6]), 1.0)
        # Three pull requests gaining one each: of the eight assignments, the two unanimous ones do.
        self.assertEqual(perm_test([1, 1, 1]), 0.25)
        # Signed-magnitude permutation test (not a sign test): nets 3, 1, -1 give 6/8 = 0.75 (not 1.0).
        self.assertEqual(perm_test([3, 1, -1]), 0.75)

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

    def test_sign_flip_permutation_test_accepts_single_pass_iterators(self):
        # Finding 7 (c17): passing a generator/iterator to sign_flip_permutation_test must not
        # exhaust it while computing weights and collapse sum(nets) to 0 (p=1.0).
        perm_test = self.by_pr().sign_flip_permutation_test
        for sample in ([2, 3, 1, 1, 1], [0, 3, 0, 2, 0, 1], [4, -1, 3, 2], [-2, -3, -1, -1, -1], [], [0, 0]):
            expected = perm_test(sample)
            self.assertEqual(perm_test(x for x in sample), expected, sample)
            self.assertEqual(perm_test(iter(sample)), expected, sample)
        self.assertEqual(perm_test(x for x in [2, 3, 1, 1, 1]), 0.0625)
        self.assertEqual(perm_test(x for x in [1, 1, 1]), 0.25)
        self.assertEqual(perm_test(-x for x in [2, 3, 1, 1, 1]), 0.0625)


class Analysis(unittest.TestCase):
    """The scripts that compare recorded runs, each run as its command on runs recorded under a
    temporary MARTIAN_RUNS."""
    SCRIPTS = Path(__file__).with_name("results") / "analysis"

    @staticmethod
    def recorded(root, name, tier, cases, named=True, limit=None, size=None, found=(), assay=None, judge_meta=None, reviewer=None):
        """A recorded run `name` under `root`: its export, a receipt per case on the tier `tier`, the
        judge's saved judgments with every golden comment of each case missed but those in `found`,
        and the benchmark's golden comments. The export records the tier where `named` is true, and
        the prompt limit `limit` and the Assay revision `assay` where they are given; each receipt
        records an estimate of its prompt's size where `size` is given, and the revision otherwise.
        A case is (head, files the review left out of the prompt, golden comments), and its pull
        request is octo/cat's of its number."""
        run = root / name
        tool = f"t-{name}"
        run.mkdir()
        keys = [f"octo_cat_{number}-{head[:8]}" for number, (head, _, _) in enumerate(cases, 1)]
        receipts = run / tier / "receipts"
        receipts.mkdir(parents=True)
        judged, golden, manifest, bd = {}, [], [], {}
        for number, (head, left, missed) in enumerate(cases, 1):
            receipt = {"head": head, "full_input_tokens": 1000 + number, "degraded": left, "findings": [], "verification": {},
                       "max_findings": 6 if tier == "mid" else 12, "model_invocations": 1, "model_usage": {},
                       "benchmark": {"elapsed_seconds": number, "assay_commit": assay}}
            receipt |= {"estimated_input_tokens": size + number, "coverage": {"changed": 1, "text": 1, "reviewed": 1}} if size is not None else {}
            (receipts / f"octo_cat_{number}-{head[:8]}.json").write_text(json.dumps(receipt))
            url = f"https://github.com/octo/cat/pull/{number}"
            judged[url] = {tool: {"true_positives": [{"golden_comment": text, "category": "bug"} for text in missed if text in found],
                                  "false_negatives": [{"golden_comment": text, "category": "bug"} for text in missed if text not in found],
                                  "fp": 0, "total_candidates": 1}}
            golden.append({"url": url, "comments": [{"comment": text, "category": "bug"} for text in missed]})
            manifest.append({"nwo": "octo/cat", "pr_number": number, "base": sha(f"base {number}"), "head": head})
            bd[url] = {"reviews": [{"tool": tool, "review_comments": [{"path": "src/a.py", "line": 1, "body": f"Finding {number}."}]}]}
        (run / "manifest.json").write_text(json.dumps(manifest))
        folder = run / "scoring/results/judge"
        folder.mkdir(parents=True)
        bd_bytes = (json.dumps(bd, indent=2) + "\n").encode()
        (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
        (folder / "candidates.json").write_text(json.dumps(score.candidates(bd, tool), indent=2))
        (folder / "judged.json").write_text(json.dumps(score.candidate_digests(bd, tool), indent=2))
        (folder / "evaluations.json").write_text(json.dumps(judged))
        if judge_meta is not False:
            (folder / "judge.json").write_text(json.dumps(judge_meta or {"provider": "claude", "model": "judge"}))
        if reviewer is not False:
            (run / "reviewer.json").write_text(json.dumps(reviewer or {"provider": "claude", "model": "claude-sonnet-5-5"}))
        export = {"tool": tool, "cases": len(cases), "comments": len(found), "data_sha256": hashlib.sha256(bd_bytes).hexdigest(),
                  "cases_by_key": {key: {"state": "reviewed"} for key in keys}} | ({"tier": tier} if named else {})
        export |= {"max_input_tokens": limit} if limit is not None else {}
        export |= {"assay_commit": assay} if assay else {}
        (run / "export.json").write_text(json.dumps(export))
        comments = run / "martian/offline/golden_comments"
        comments.mkdir(parents=True)
        (comments / "one.json").write_text(json.dumps(golden))
        return run

    @staticmethod
    def own_report_bindings(run, judge="judge"):
        """Return matching `export_digests` and `evaluations_sha256` for a synthetic `own-results.json`."""
        exp = json.loads((run / "export.json").read_text())
        eval_bytes = (run / f"scoring/results/{judge}/evaluations.json").read_bytes()
        return {
            "export_digests": {"data_sha256": exp.get("data_sha256"), "reviews_sha256": exp.get("reviews_sha256")},
            "evaluations_sha256": hashlib.sha256(eval_bytes).hexdigest(),
        }

    @staticmethod
    def command(script, runs, *arguments, **environment):
        """One of the scripts as its command, on the runs under `runs` and with the judge's folder `judge`."""
        env = {"PATH": os.environ["PATH"], "MARTIAN_RUNS": str(runs), "MARTIAN_JUDGE": "judge"} | environment
        return subprocess.run([sys.executable, str(Analysis.SCRIPTS / script), *arguments], env=env,
                              capture_output=True, text=True, timeout=60)


    def test_the_runs_are_compared_on_the_receipts_of_the_tier_each_export_names(self):
        login = "In src/auth/login.py the token is never checked."
        cache = "The cache key in src/cache.py is never cleared."
        # Two cases at heads both runs reviewed. The first run's review of the first case left a file
        # out of the prompt that the second run's showed; of the second case, both left its file out.
        first = [(sha("head 1"), ["src/cache.py", "src/auth/login.py"], [login]), (sha("head 2"), ["src/cache.py"], [cache])]
        second = [(sha("head 1"), ["src/cache.py"], [login]), (sha("head 2"), ["src/cache.py"], [cache])]
        alike = "B" + " " * 10 + " vs A: same head 2/2, same prompt size 2/2, same files left out 1/2"
        short = ("{}: 0 receipts on the {} tier for 2 cases. The tier is read from the run's export, and from MARTIAN_TIER where the "
                 "export records none; nothing is compared of this run.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            self.recorded(root, "a", "regular", first)
            self.recorded(root, "b", "regular", second)
            result = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            # A golden comment found by none is counted where every run's review left its file out, and
            # where some run's did, by each run's own receipts.
            self.assertEqual(result.stdout.splitlines(), [
                alike, "",
                "Strict-profile recall, paired on the same golden comments. The p-value is an exact paired sign-flip",
                "permutation test on each pull request's net gain, taken as one observation: a pull request's comments share one review.",
                "  A alone  0, B alone  0  -> by pull request: 0 with a net gain, 0 with a net loss, p = 1.000", "",
                "Strict golden comments found by none of the 2 runs: 2",
                "  of these, 2 name a file; 1 name a file that every run's review left out of the prompt, and 2 a file that "
                "some run's did (a lower bound: the golden set carries no paths)",
                f"    - octo/cat/pull/1 (left out by A): {login}",
                f"    - octo/cat/pull/2 (left out by A, B): {cache}"])
            # A run with fewer receipts than its cases is refused before anything is reported: two runs
            # read without their receipts would compare as alike. So is one whose receipts are of other
            # cases than the first run's.
            shutil.rmtree(root / "b/regular/receipts")
            refused = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(), short.format("b", "regular"))
            self.recorded(root, "c", "regular", [(sha("head 1"), ["src/cache.py"], [login]), (sha("head 3"), ["src/cache.py"], [cache])])
            refused = self.command("paired.py", root, "A=a", "C=c")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(), "C holds receipts for other cases than A: 2 keys differ. Nothing is compared.")
            # A run recorded on the mid tier is read from it by its export's word, with no MARTIAN_TIER;
            # one whose export, from before the tier was recorded in it, names none is read from MARTIAN_TIER's.
            self.recorded(root, "mid", "mid", second)
            result = self.command("paired.py", root, "A=a", "B=mid")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout.splitlines()[:1], [alike])
            self.recorded(root, "old", "mid", second, named=False)
            refused = self.command("paired.py", root, "A=a", "B=old")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(), short.format("old", "regular"))
            result = self.command("paired.py", root, "A=a", "B=old", MARTIAN_TIER="mid")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout.splitlines()[:1], [alike])

    def test_a_run_that_judged_other_pull_requests_is_refused_and_a_file_is_read_by_its_whole_extension(self):
        tsx = "In src/component.tsx the effect never cleans up."
        py = "In src/component.py the lock is never released."
        # Both runs left each file out. The first is a `.tsx`, which a shorter extension is the start of.
        cases = [(sha("head 1"), ["src/component.tsx"], [tsx]), (sha("head 2"), ["src/component.py"], [py])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            self.recorded(root, "a", "regular", cases)
            self.recorded(root, "b", "regular", cases)
            result = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            # The comment naming `component.tsx` counts as one whose file every run left out.
            self.assertEqual(result.stdout.splitlines()[-4:-2], [
                "Strict golden comments found by none of the 2 runs: 2",
                "  of these, 2 name a file; 2 name a file that every run's review left out of the prompt, and 2 a file that "
                "some run's did (a lower bound: the golden set carries no paths)"])
            # An extension is read to its end: `.pyx` is none of the kinds the golden comments name, and
            # is not read as the `.py` it begins with, so the comment names no file.
            pyx = "In src/component.pyx the buffer overflows."
            self.recorded(root, "e", "regular", [(sha("head 1"), ["src/component.pyx"], [pyx])])
            whole = self.command("paired.py", root, "E=e", "F=e")
            self.assertEqual((whole.returncode, whole.stderr), (0, ""))
            self.assertEqual(whole.stdout.splitlines()[-2:], [
                "Strict golden comments found by none of the 2 runs: 1",
                "  of these, 0 name a file; 0 name a file that every run's review left out of the prompt, and 0 a file that "
                "some run's did (a lower bound: the golden set carries no paths)"])
            # Paths match on complete path components: `config.ts` does not match `src/myconfig.ts`,
            # and `auth/config.ts` does not match `src/myauth/config.ts`, while `config.ts` matches `src/config.ts`.
            sub_only = "In config.ts the flag is inverted."
            dir_sub = "In auth/config.ts the secret leaks."
            exact_comp = "In config.ts the timeout is zero."
            self.recorded(root, "p1", "regular", [
                (sha("head 1"), ["src/myconfig.ts"], [sub_only]),
                (sha("head 2"), ["src/myauth/config.ts"], [dir_sub]),
                (sha("head 3"), ["src/config.ts"], [exact_comp]),
            ])
            comp = self.command("paired.py", root, "P1=p1", "P2=p1")
            self.assertEqual((comp.returncode, comp.stderr), (0, ""), comp.stderr)
            self.assertEqual(comp.stdout.splitlines()[-3:-1], [
                "Strict golden comments found by none of the 2 runs: 3",
                "  of these, 3 name a file; 1 name a file that every run's review left out of the prompt, and 1 a file that "
                "some run's did (a lower bound: the golden set carries no paths)"])
            self.assertIn("octo/cat/pull/3", comp.stdout.splitlines()[-1])
            # A run whose judge skipped a pull request the first run's judged, and left no judgment there.
            # The first run's judge found a strict golden comment in no pull request, and this one's
            # found one in that pull request: read without the check it would be this run's recall alone.
            self.recorded(root, "c", "regular", cases)
            path = root / "c/scoring/results/judge/evaluations.json"
            evaluations = json.loads(path.read_text())
            evaluations["https://github.com/octo/cat/pull/1"]["t-c"] = {
                "skipped": True, "true_positives": [{"golden_comment": tsx, "category": "bug"}], "false_negatives": []}
            path.write_text(json.dumps(evaluations))
            refused = self.command("paired.py", root, "A=a", "C=c")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("c: judge's evaluations cover 1 of 2 exported cases", refused.stderr)
            # One whose judge judged other strict golden comments in their place, a pull request to each.
            self.recorded(root, "d", "regular", cases)
            path = root / "d/martian/offline/golden_comments/one.json"
            comments = json.loads(path.read_text())
            comments[1]["comments"][0]["category"] = "style"
            path.write_text(json.dumps(comments))
            refused = self.command("paired.py", root, "A=a", "D=d")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(),
                             "D: its judge judged 2 pull requests and 1 strict golden comment where A's judged 2 pull requests and "
                             "2 strict golden comments. A hit in a pull request one run never judged would count as the other's alone. "
                             "Nothing is compared.")
            # The first run is read by the same rule: named first, its skipped pull request is refused too.
            refused = self.command("paired.py", root, "C=c", "A=a")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("c: judge's evaluations cover 1 of 2 exported cases", refused.stderr)
            # A pull request with no strict golden comment: skipping it leaves the strict golden comments
            # the same, and the run is still refused because its judge judged fewer pull requests.
            self.recorded(root, "g", "regular", cases)
            self.recorded(root, "h", "regular", cases)
            for name in ("g", "h"):
                gpath = root / name / "martian/offline/golden_comments/one.json"
                gdata = json.loads(gpath.read_text())
                gdata[1]["comments"][0]["category"] = "style"
                gpath.write_text(json.dumps(gdata))
            epath = root / "h/scoring/results/judge/evaluations.json"
            ev = json.loads(epath.read_text())
            ev["https://github.com/octo/cat/pull/2"]["t-h"] = {
                "skipped": True, "true_positives": [], "false_negatives": []}
            epath.write_text(json.dumps(ev))
            refused = self.command("paired.py", root, "G=g", "H=h")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("h: judge's evaluations cover 1 of 2 exported cases", refused.stderr)

    def test_a_comparison_names_its_baseline_and_calls_its_control_what_it_matches(self):
        a, b, c = "In src/auth/login.py the token is never checked.", "The cache key in src/cache.py is never cleared.", "The lock in src/lock.py is never taken."
        cases = [(sha("head 1"), [], [a, b]), (sha("head 2"), [], [c])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            # Three configurations of three runs each: the regular tier at 6,000 and at 40,000, reviewed
            # under one Assay revision, and the mid tier at 40,000 under another.
            revs = ({"provider": "claude", "model": "claude-sonnet-5-5"},
                    {"provider": "claude", "model": "opus"},
                    {"provider": "codex", "model": "gpt-6.2-sol"})
            for name, rev in zip(("a1", "a2", "a3"), revs):
                self.recorded(root, name, "regular", cases, limit=6000, size=1000, assay="1" * 40, reviewer=rev)
            # Older exports record no Assay revision of their own; `limits.py` reads it from their receipts.
            epath = root / "a1/export.json"
            exp = json.loads(epath.read_text())
            exp.pop("assay_commit")
            epath.write_text(json.dumps(exp))
            for name, rev in zip(("b1", "b2", "b3"), revs):
                self.recorded(root, name, "regular", cases, limit=40000, size=2000, found=[a], assay="1" * 40, reviewer=rev)
            for name, rev in zip(("c1", "c2", "c3"), revs):
                self.recorded(root, name, "mid", cases, limit=40000, size=4000, found=[b], assay="2" * 40, reviewer=rev)
            # The second case of the 40,000-token regular runs estimated its prompt as the 6,000-token
            # runs did: the two are alike in size and coverage.
            for name in ("b1", "b2", "b3"):
                path = root / name / "regular/receipts" / f"octo_cat_2-{sha('head 2')[:8]}.json"
                receipt = json.loads(path.read_text())
                receipt["estimated_input_tokens"] = 1000 + 2
                path.write_text(json.dumps(receipt))
            result = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 regular=b1,b2,b3", "40,000 mid=c1,c2,c3")
            self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
            lines = result.stdout.splitlines()
            # A comparison against the regular tier at another limit says so; one against the regular
            # tier at the same limit needs no line, and section F names that baseline under its own.
            self.assertIn("   Both are the regular tier, at 6,000 tokens and at 40,000 tokens: the prompt limit alone differs.", lines)
            self.assertNotIn("both differ", result.stdout)
            f = lines.index("## F. The mid tier's own steps, beside its baseline (receipts)")
            self.assertIn("40,000 mid against 40,000 regular:", lines[f:])
            # Because b1..b3 used Assay revision 11111111 and c1..c3 used 22222222, neither section B nor
            # section F claims the tier alone differs; both name the Assay revision difference alongside.
            self.assertIn("   The baseline is the regular tier at 40,000 tokens and this configuration is the mid tier at 40,000 tokens: "
                          "the tier and the Assay revision differ, and are not told apart here.", lines[f:])
            self.assertIn("   Assay revisions: the runs were reviewed under 11111111 (b1, b2, b3); 22222222 (c1, c2, c3). "
                          "A reviewer change between revisions can also account for differences between these configurations.", lines[f:])
            self.assertNotIn("the tier alone differs", result.stdout)
            self.assertIn("   The strict golden comments the baseline (40,000 regular) found and the mid tier lost, by what the mid review of", lines[f:])
            # The control is a match of estimated size and coverage, which a receipt records, and not of
            # the prompt: said in its heading and its text, and not called the same prompt.
            self.assertIn("## D. Control: the cases whose two reviews are alike in estimated prompt size and coverage", lines)
            self.assertIsNone(re.search(r"same[- ]prompt(?! limit)", result.stdout), result.stdout)
            d = lines[lines.index("## D. Control: the cases whose two reviews are alike in estimated prompt size and coverage"):
                      lines.index("## E. Tokens and time per review, from the receipts")]
            self.assertIn("no hash of the prompt's text: two prompts of one size can differ in wording", "\n".join(d))
            # Each comparison names the Assay revisions its runs were reviewed under: one for all six
            # runs, and two where the configurations were pinned to different ones.
            self.assertIn("   Assay revision: every run compared was reviewed under 11111111.", d)
            self.assertIn("   Assay revisions: the runs were reviewed under 11111111 (b1, b2, b3); 22222222 (c1, c2, c3). A prompt's "
                          "wording can differ between two revisions where its size and coverage match, so the alike cases below do "
                          "not hold the prompt still.", d)
            self.assertIn("alike in size and coverage", result.stdout)
            # When the 40,000 mid runs share 40,000 regular's Assay revision, section F says the tier alone differs.
            for name, rev in zip(("m1", "m2", "m3"), revs):
                self.recorded(root, name, "mid", cases, limit=40000, size=4000, found=[b], assay="1" * 40, reviewer=rev)
            same_rev = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 regular=b1,b2,b3", "40,000 mid=m1,m2,m3")
            self.assertEqual((same_rev.returncode, same_rev.stderr), (0, ""), same_rev.stderr)
            same_f = same_rev.stdout[same_rev.stdout.index("## F."):].splitlines()
            self.assertIn("   The baseline is the regular tier at 40,000 tokens: the tier alone differs.", same_f)
            # Without the regular tier at 40,000, the mid tier's baseline is the first configuration:
            # tier, prompt limit and Assay revision differ, and the comparison names all three.
            confounded = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 mid=c1,c2,c3")
            self.assertEqual((confounded.returncode, confounded.stderr), (0, ""), confounded.stderr)
            said = ("   The baseline is the regular tier at 6,000 tokens and this configuration is the mid tier at 40,000 tokens: the "
                    "tier, the prompt limit and the Assay revision differ, and are not told apart here. A regular-tier run at this "
                    "configuration's limit, named among the configurations, is its baseline instead.")
            self.assertEqual(confounded.stdout.count(said), 2)
            # And when both share the same Assay revision, tier and prompt limit both differ (no Assay revision confound).
            same_confounded = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 mid=m1,m2,m3")
            self.assertEqual((same_confounded.returncode, same_confounded.stderr), (0, ""), same_confounded.stderr)
            said_same = ("   The baseline is the regular tier at 6,000 tokens and this configuration is the mid tier at 40,000 tokens: the "
                         "tier and the prompt limit both differ, and are not told apart here. A regular-tier run at this configuration's "
                         "limit, named among the configurations, is its baseline instead.")
            self.assertEqual(same_confounded.stdout.count(said_same), 2)
            self.assertNotIn("at the same limit", confounded.stdout)
            self.assertIn("   The strict golden comments the baseline (6,000 regular) found and the mid tier lost, by what the mid review of",
                          confounded.stdout)
            # Two configurations on the mid tier under the same Assay revision: the later is read against
            # the earlier, which is on the mid tier, and its rows in F are named by that tier. The first
            # is its own baseline, and F reads it against nothing, as B and D do.
            for name, rev in zip(("d1", "d2", "d3"), revs):
                self.recorded(root, name, "mid", cases, limit=6000, size=1000, assay="2" * 40, reviewer=rev)
            twice = self.command("limits.py", root, "6,000 mid=d1,d2,d3", "40,000 mid=c1,c2,c3")
            self.assertEqual((twice.returncode, twice.stderr), (0, ""), twice.stderr)
            # B, D and F each read it against that one.
            self.assertEqual(twice.stdout.count("40,000 mid against 6,000 mid:"), 3)
            self.assertNotIn("6,000 mid against 6,000 mid:", twice.stdout)
            f = twice.stdout[twice.stdout.index("## F."):].splitlines()
            self.assertIn("   The baseline is the mid tier at 6,000 tokens and this configuration is the mid tier at 40,000 tokens: the "
                          "prompt limit alone differs.", f)
            rows = [line.split() for line in f if line.startswith(("Sonnet", "Opus", "Sol"))]
            # Each reviewer's two rows, the mid configuration's and its baseline's, are on the mid tier.
            self.assertEqual((len(rows), [row.count("mid") for row in rows]), (6, [1] * 6))
            self.assertFalse(any("regular" in row for row in rows))
            # Runs that share PR URLs and golden comments but froze different base or head commits are refused.
            mpath = root / "b1/manifest.json"
            orig_mf = mpath.read_text()
            mf = json.loads(orig_mf)
            mf[0]["base"] = sha("other base")
            mpath.write_text(json.dumps(mf))
            refused = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 regular=b1,b2,b3")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("b1 froze different base or head revisions than a1 on 1 case", refused.stderr)
            # Missing base or head in manifest.json is also refused rather than matched on None.
            mf[0].pop("base")
            mpath.write_text(json.dumps(mf))
            refused = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 regular=b1,b2,b3")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("b1: manifest.json records no base or head revision", refused.stderr)
            mpath.write_text(orig_mf)

    def test_the_comparison_reads_a_run_s_own_judge_s_report_from_its_root_or_the_judge_s_folder(self):
        cases = [(sha("head 1"), [], ["In src/auth/login.py the token is never checked."])]
        scorer = "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n\ndef _load_golden_categories(folder):\n    return {}\n"
        def report_json(run_dir, tool, model="judge", cases_n=1, unjudged=0, fn=1):
            return json.dumps({"tool": tool, "judge": {"provider": "claude", "model": model},
                               "cases": cases_n, "unjudged": unjudged,
                               "profiles": {profile: {"tp": 0, "fp": 0, "fn": fn} for profile in ("strict", "core", "all")}}
                              | self.own_report_bindings(run_dir))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for name in ("a", "b"):
                self.recorded(root, name, "regular", cases)
                (root / name / "martian/offline/analysis").mkdir(parents=True)
                (root / name / "martian/offline/analysis/score_profiles.py").write_text(scorer)
            # A run that froze at most one subscription judge keeps its report at its root, and one that
            # froze several keeps each judge's beside its judgments: the judge's folder is preferred,
            # and the root is read as a fallback only when its recorded model matches MARTIAN_JUDGE.
            (root / "a/own-results.json").write_text(report_json(root / "a", "t-a"))
            (root / "b/scoring/results/judge/own-results.json").write_text(report_json(root / "b", "t-b"))
            # Even when another model overwrote the root report on a legacy run, the selected judge's
            # folder report is preferred and verified.
            (root / "b/own-results.json").write_text(report_json(root / "b", "t-b", model="other-judge", fn=99))
            compared = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((compared.returncode, compared.stderr), (0, ""), compared.stderr)
            self.assertEqual([line.split()[-1] for line in compared.stdout.splitlines() if line.endswith((" ok", " MISMATCH"))], ["ok"] * 6)
            # When the judge folder holds no report, a root report written by another model is refused.
            (root / "b/scoring/results/judge/own-results.json").unlink()
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("own-results.json records judge 'other-judge', not judge", refused.stderr)
            # A run whose report is in neither place is refused before anything is compared.
            (root / "b/own-results.json").unlink()
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(), "b has no own-results.json in the judge folder under scoring/results or at its root; "
                                                     "judge it with own_judge.py")
            # Restore b's report, then test judgment provenance checks against the current export.
            (root / "b/scoring/results/judge/own-results.json").write_text(report_json(root / "b", "t-b"))
            # 1. Re-export changed comments after judging (stale judged.json): refused.
            orig_bd = (root / "b/scoring/results/benchmark_data.json").read_bytes()
            orig_exp = (root / "b/export.json").read_text()
            new_bd = json.loads(orig_bd)
            new_bd["https://github.com/octo/cat/pull/1"]["reviews"][0]["review_comments"].append(
                {"path": "src/b.py", "line": 2, "body": "New finding after partial judge."})
            new_bd_bytes = (json.dumps(new_bd, indent=2) + "\n").encode()
            (root / "b/scoring/results/benchmark_data.json").write_bytes(new_bd_bytes)
            new_exp = json.loads(orig_exp)
            new_exp["data_sha256"] = hashlib.sha256(new_bd_bytes).hexdigest()
            (root / "b/export.json").write_text(json.dumps(new_exp))
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("judged 1 case(s) for another export than the current one", refused.stderr)
            # 2. Restoring export.json while benchmark_data.json stays changed (data_sha256 mismatch): refused.
            (root / "b/export.json").write_text(orig_exp)
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("does not match export.json's data_sha256", refused.stderr)
            (root / "b/scoring/results/benchmark_data.json").write_bytes(orig_bd)
            # 3. Legacy run without judged.json passes if candidates.json matches, refuses if stale.
            orig_judged = (root / "b/scoring/results/judge/judged.json").read_text()
            (root / "b/scoring/results/judge/judged.json").unlink()
            legacy_ok = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((legacy_ok.returncode, legacy_ok.stderr), (0, ""), legacy_ok.stderr)
            orig_cand = (root / "b/scoring/results/judge/candidates.json").read_text()
            (root / "b/scoring/results/judge/candidates.json").write_text("{}")
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("candidates.json does not match the current export", refused.stderr)
            (root / "b/scoring/results/judge/candidates.json").write_text(orig_cand)
            (root / "b/scoring/results/judge/judged.json").write_text(orig_judged)
            # 4. Partial evaluations (skipped PR): refused even if both runs agree on the skipped subset.
            for name in ("a", "b"):
                ep = root / name / "scoring/results/judge/evaluations.json"
                ev = json.loads(ep.read_text())
                ev["https://github.com/octo/cat/pull/1"][f"t-{name}"]["skipped"] = True
                ep.write_text(json.dumps(ev))
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("evaluations cover 0 of 1 exported cases", refused.stderr)
            # 5. Restore evaluations; mismatched frozen base revision is refused.
            for name in ("a", "b"):
                ep = root / name / "scoring/results/judge/evaluations.json"
                ev = json.loads(ep.read_text())
                ev["https://github.com/octo/cat/pull/1"][f"t-{name}"].pop("skipped")
                ep.write_text(json.dumps(ev))
            mf = json.loads((root / "b/manifest.json").read_text())
            mf[0]["base"] = sha("other base")
            (root / "b/manifest.json").write_text(json.dumps(mf))
            refused = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("B froze different base or head revisions than A", refused.stderr)

    def test_bootstrap_requires_full_roster_coverage_and_matching_revisions(self):
        c1, c2 = "In src/a.py the lock is leaked.", "In src/b.py the query is unescaped."
        cases = [(sha("head 1"), [], [c1]), (sha("head 2"), [], [c2])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            self.recorded(root, "a", "regular", cases, found=[c1])
            self.recorded(root, "b", "regular", cases, found=[c2])
            ok = self.command("bootstrap.py", root, "A=a", "B=b")
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), ok.stderr)
            # Reports the actual roster size (2 PRs), never a hardcoded 50.
            self.assertIn("over the 2 PRs (10,000 resamples):", ok.stdout.splitlines()[0])
            self.assertNotIn("50 PRs", ok.stdout)
            # If both runs are missing judgments for the same PR, bootstrap refuses rather than reporting
            # intervals over a partial set.
            for name in ("a", "b"):
                ep = root / name / "scoring/results/judge/evaluations.json"
                ev = json.loads(ep.read_text())
                del ev["https://github.com/octo/cat/pull/2"]
                ep.write_text(json.dumps(ev))
            refused = self.command("bootstrap.py", root, "A=a", "B=b")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("evaluations cover 1 of 2 exported cases (2 in manifest; 1 missing, 0 unexpected)", refused.stderr)
            # Skipped PRs also count as unjudged and are refused.
            self.recorded(root, "c", "regular", cases, found=[c1])
            ep = root / "c/scoring/results/judge/evaluations.json"
            ev = json.loads(ep.read_text())
            ev["https://github.com/octo/cat/pull/2"]["t-c"]["skipped"] = True
            ep.write_text(json.dumps(ev))
            refused = self.command("bootstrap.py", root, "C=c", "C2=c")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("evaluations cover 1 of 2 exported cases (2 in manifest; 1 missing, 0 unexpected)", refused.stderr)
            # Runs frozen on different revisions are refused before bootstrapping.
            self.recorded(root, "d", "regular", cases, found=[c1])
            self.recorded(root, "e", "regular", cases, found=[c2])
            mf = json.loads((root / "e/manifest.json").read_text())
            mf[0]["base"] = sha("different base")
            (root / "e/manifest.json").write_text(json.dumps(mf))
            refused = self.command("bootstrap.py", root, "D=d", "E=e")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("E froze different pull requests or revisions than D", refused.stderr)

    def test_analysis_scripts_reject_stale_judgments_incomplete_coverage_duplicate_labels_and_partial_paths(self):
        a = "In config.ts the flag is inverted."
        b = "In src/component.pyx the buffer overflows."
        c = "In mobile/user.scss the rule is shadowed."
        cases_base = [
            (sha("head 1"), ["src/myconfig.ts", "src/component.pyx", "app/assets/stylesheets/mobile/user.scss"], [a, b, c]),
            (sha("head 2"), ["src/config.ts"], ["In config.ts the timeout is zero."]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            revs = ({"provider": "claude", "model": "claude-sonnet-5-5"},
                    {"provider": "claude", "model": "opus"},
                    {"provider": "codex", "model": "gpt-6.2-sol"})
            for (name, limit, found), rev in zip((
                ("a1", 6000, ()), ("a2", 6000, ()), ("a3", 6000, ()),
                ("b1", 40000, (a, b, c, "In config.ts the timeout is zero.")),
                ("b2", 40000, (a,)), ("b3", 40000, (c,)),
            ), revs * 2):
                self.recorded(root, name, "regular", cases_base, limit=limit, found=found, assay=COMMIT, reviewer=rev)
            # 1. limits.py: file attribution uses complete path components and whole extensions (including .scss)
            #    and prints the actual PR count (not hardcoded 50).
            lim_ok = self.command("limits.py", root, "6k=a1,a2,a3", "40k=b1,b2,b3")
            self.assertEqual((lim_ok.returncode, lim_ok.stderr), (0, ""), lim_ok.stderr)
            self.assertIn("over 2 pull requests.", lim_ok.stdout)
            # For Sonnet (b1 vs a1): 4 gained total; pull/1 has myconfig.ts (NOT matching config.ts),
            # component.pyx (NOT a known extension), mobile/user.scss (MATCHES app/.../mobile/user.scss),
            # and pull/2 has src/config.ts (MATCHES config.ts) -> exactly 2 gained comments name a left-out file.
            gained_tbl = lim_ok.stdout.split("The golden comments gained and lost, and where:")[1].split("## C.")[0]
            sonnet_row = [line for line in gained_tbl.splitlines() if line.strip().startswith("Sonnet 5.5")][0]
            # columns: reviewer(Sonnet 5.5), gained=4, in_left_out=4, alike=0, name_a_left_out_file=2, lost=0, found_again=0 of 0
            cols = sonnet_row.split()
            self.assertEqual(cols[2:7], ["4", "4", "0", "2", "0"], sonnet_row)
            # 2. Duplicate labels rejected BEFORE loading runs across bootstrap.py, compare.py, paired.py, limits.py.
            for script, args in (
                ("bootstrap.py", ("Same=a1", "Same=a2")),
                ("compare.py", ("Same=a1", "Same=a2")),
                ("paired.py", ("Same=a1", "Same=a2")),
                ("limits.py", ("Same=a1,a2,a3", "Same=b1,b2,b3")),
            ):
                dup = self.command(script, root, *args)
                self.assertEqual((dup.returncode, dup.stdout), (1, ""))
                self.assertIn("duplicate", dup.stderr)
            # 3. Reserved/hidden MARTIAN_JUDGE rejected across all four scripts.
            for script, args in (
                ("bootstrap.py", ("A=a1", "B=a2")),
                ("compare.py", ("A=a1", "B=a2")),
                ("paired.py", ("A=a1", "B=a2")),
                ("limits.py", ("6k=a1,a2,a3", "40k=b1,b2,b3")),
            ):
                bad_j = self.command(script, root, *args, MARTIAN_JUDGE="..")
                self.assertEqual((bad_j.returncode, bad_j.stdout), (1, ""))
                self.assertIn("invalid MARTIAN_JUDGE", bad_j.stderr)
            # 4. Stale judgments: re-export b1 with updated comments while leaving evaluations/judged.json stale.
            bd_path = root / "b1/scoring/results/benchmark_data.json"
            bd = json.loads(bd_path.read_text())
            bd["https://github.com/octo/cat/pull/1"]["reviews"][0]["review_comments"][0]["body"] = "Changed finding."
            bd_bytes = (json.dumps(bd, indent=2) + "\n").encode()
            bd_path.write_bytes(bd_bytes)
            exp = json.loads((root / "b1/export.json").read_text())
            exp["data_sha256"] = hashlib.sha256(bd_bytes).hexdigest()
            (root / "b1/export.json").write_text(json.dumps(exp))
            for script, args in (
                ("bootstrap.py", ("A=a1", "B=b1")),
                ("paired.py", ("A=a1", "B=b1")),
                ("limits.py", ("6k=a1,a2,a3", "40k=b1,b2,b3")),
            ):
                stale = self.command(script, root, *args)
                self.assertEqual((stale.returncode, stale.stdout), (1, ""), f"{script} accepted stale judgments")
                self.assertIn("another export than the current one", stale.stderr)
            # integrity.py refuses benchmark_data.json mismatching export.json's data_sha256.
            exp["data_sha256"] = "0" * 64
            (root / "b1/export.json").write_text(json.dumps(exp))
            bad_int = self.command("integrity.py", root, str(root / "b1"))
            self.assertEqual((bad_int.returncode, bad_int.stdout), (1, ""))
            self.assertIn("does not match export.json's data_sha256", bad_int.stderr)
            # 5. Incomplete coverage when EVERY run skips the exact same PR is still refused by limits, bootstrap, paired.
            for name in ("a1", "a2", "a3"):
                ep = root / name / "scoring/results/judge/evaluations.json"
                ev = json.loads(ep.read_text())
                ev["https://github.com/octo/cat/pull/2"][f"t-{name}"]["skipped"] = True
                ep.write_text(json.dumps(ev))
            for script, args in (
                ("limits.py", ("6k=a1,a2,a3",)),
                ("bootstrap.py", ("A=a1", "B=a2")),
                ("paired.py", ("A=a1", "B=a2")),
            ):
                inc = self.command(script, root, *args)
                self.assertEqual((inc.returncode, inc.stdout), (1, ""), f"{script} accepted shared skipped PR")
                self.assertIn("evaluations cover 1 of 2 exported cases", inc.stderr)
            # 6. paired.py refuses differing frozen base revisions even on matching heads/URLs,
            #    and bootstrap.py refuses differing strict golden comments on matching rosters.
            self.recorded(root, "r1", "regular", cases_base)
            self.recorded(root, "r2", "regular", cases_base)
            m = json.loads((root / "r2/manifest.json").read_text())
            m[0]["base"] = sha("other base 1")
            (root / "r2/manifest.json").write_text(json.dumps(m))
            bad_rev = self.command("paired.py", root, "R1=r1", "R2=r2")
            self.assertEqual((bad_rev.returncode, bad_rev.stdout), (1, ""))
            self.assertIn("froze different base or head revisions", bad_rev.stderr)
            self.recorded(root, "g1", "regular", cases_base)
            self.recorded(root, "g2", "regular", [(sha("head 1"), [], ["Other golden."]), (sha("head 2"), [], ["In config.ts the timeout is zero."])])
            bad_g = self.command("bootstrap.py", root, "G1=g1", "G2=g2")
            self.assertEqual((bad_g.returncode, bad_g.stdout), (1, ""))
            self.assertIn("different strict golden comments", bad_g.stderr)
            # 7. compare.py refuses mixed own-results.json / own-results.md report generations.
            self.recorded(root, "c1", "regular", cases_base)
            (root / "c1/martian/offline/analysis").mkdir(parents=True, exist_ok=True)
            (root / "c1/martian/offline/analysis/score_profiles.py").write_text(
                "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                "def _load_golden_categories(p): return {}\n"
            )
            own_rep = {"tool": "t-c1", "judge": {"provider": "claude", "model": "judge"}, "cases": 2, "unjudged": 0,
                       "report_generation": "a" * 64,
                       "profiles": {p: {"tp": 0, "fp": 0, "fn": 4} for p in ("strict", "core", "all")}}
            (root / "c1/scoring/results/judge/own-results.json").write_text(json.dumps(own_rep))
            (root / "c1/scoring/results/judge/own-results.md").write_text(f"# Mixed\n\nReport generation: `{'b' * 64}`\n")
            mixed_c = self.command("compare.py", root, "C1=c1")
            self.assertEqual((mixed_c.returncode, mixed_c.stdout), (1, ""))
            self.assertIn("do not match one report generation", mixed_c.stderr)

    def test_analysis_locks_concurrent_rejudge_verifies_provenance_reviewers_omissions_and_optimize(self):
        # Findings 1, 5, 6, 8, 9:
        # 1. Analysis reads evaluations + provenance under scoring.lock so concurrent rejudging cannot
        #    cause old evaluations to be validated against a newer judged.json digest.
        # 5. Judge provider & endpoint provenance verified with explicit legacy handling (endpoint
        #    folders refused by limits.py/compare.py; different endpoints or mixed providers refused
        #    by paired.py/bootstrap.py; legacy folders without judge.json require unambiguous report).
        # 6. limits.py validates reviewer identity across corresponding runs (swapped Opus/Sonnet refused).
        # 8. compare.py and limits.py keep golden/case/config validation active under python -O.
        # 9. paired.py counts `every` only when at least one single named path is omitted by every run.
        sys.path.insert(0, str(Analysis.SCRIPTS))
        self.addCleanup(sys.path.remove, str(Analysis.SCRIPTS))
        import checks
        import fcntl
        import threading
        scorer = "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\ndef _load_golden_categories(p): return {}\n"
        def own_json(run_dir, tool, model="judge", cases_n=2, fn=2):
            return json.dumps({"tool": tool, "judge": {"provider": "claude", "model": model},
                               "cases": cases_n, "unjudged": 0,
                               "profiles": {p: {"tp": 0, "fp": 0, "fn": fn} for p in ("strict", "core", "all")}}
                              | self.own_report_bindings(run_dir))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            c1 = "In a.py and b.py the shared lock is released early."
            c2 = "In c.py the retry cap is ignored."
            revs = ({"provider": "claude", "model": "claude-sonnet-5-5"},
                    {"provider": "claude", "model": "opus"},
                    {"provider": "codex", "model": "gpt-6.2-sol"})
            # 1. Finding 9: paired.py omission overcount — Run A omits only src/a.py, Run B omits only src/b.py.
            #    No single named path is omitted by BOTH runs -> some=1, every=0.
            cases_a = [(sha("head 1"), ["src/a.py"], [c1]), (sha("head 2"), [], [c2])]
            cases_b = [(sha("head 1"), ["src/b.py"], [c1]), (sha("head 2"), [], [c2])]
            self.recorded(root, "pa", "regular", cases_a)
            self.recorded(root, "pb", "regular", cases_b)
            res_p = self.command("paired.py", root, "A=pa", "B=pb")
            self.assertEqual((res_p.returncode, res_p.stderr), (0, ""), res_p.stderr)
            self.assertIn("0 name a file that every run's review left out of the prompt, and 1 a file that some run's did", res_p.stdout)
            # When Run B ALSO omits src/a.py, a common named path (a.py) is omitted by every run -> every=1, some=1.
            cases_b2 = [(sha("head 1"), ["src/a.py", "src/b.py"], [c1]), (sha("head 2"), [], [c2])]
            self.recorded(root, "pb2", "regular", cases_b2)
            res_p2 = self.command("paired.py", root, "A=pa", "B=pb2")
            self.assertEqual((res_p2.returncode, res_p2.stderr), (0, ""), res_p2.stderr)
            self.assertIn("1 name a file that every run's review left out of the prompt, and 1 a file that some run's did", res_p2.stdout)

            # 2. Finding 5: Judge provider and endpoint provenance.
            ep_a = {"model": "judge", "base_url": "https://api.withmartian.com/v1"}
            ep_b = {"model": "judge", "base_url": "https://other.example/v1"}
            for name, rev in zip(("ea1", "ea2", "ea3"), revs):
                self.recorded(root, name, "regular", cases_a, limit=6000, judge_meta=ep_a, reviewer=rev)
                (root / name / "martian/offline/analysis").mkdir(parents=True)
                (root / name / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                (root / name / "own-results.json").write_text(own_json(root / name, f"t-{name}"))
            self.recorded(root, "eb1", "regular", cases_a, limit=6000, judge_meta=ep_b, reviewer=revs[0])
            # limits.py and compare.py refuse an endpoint judge folder (never mislabel it as Claude Code).
            lim_ep = self.command("limits.py", root, "6k=ea1,ea2,ea3")
            self.assertEqual((lim_ep.returncode, lim_ep.stdout), (1, ""))
            self.assertIn("not Claude Code", lim_ep.stderr)
            cmp_ep = self.command("compare.py", root, "A=ea1", "B=ea2")
            self.assertEqual((cmp_ep.returncode, cmp_ep.stdout), (1, ""))
            self.assertIn("not Claude Code", cmp_ep.stderr)
            # paired.py and bootstrap.py allow matching endpoint provenance, refuse mismatched endpoints or mixed providers.
            for script in ("paired.py", "bootstrap.py"):
                ok_ep = self.command(script, root, "A=ea1", "B=ea2")
                self.assertEqual((ok_ep.returncode, ok_ep.stderr), (0, ""), f"{script}: {ok_ep.stderr}")
                diff_ep = self.command(script, root, "A=ea1", "B=eb1")
                self.assertEqual((diff_ep.returncode, diff_ep.stdout), (1, ""))
                self.assertIn("cannot be pooled", diff_ep.stderr)
                mix_ep = self.command(script, root, "A=pa", "B=ea1")
                self.assertEqual((mix_ep.returncode, mix_ep.stdout), (1, ""))
                self.assertIn("cannot be pooled", mix_ep.stderr)
            # Legacy folder without judge.json: refused without matching report, accepted with unambiguous own-results.json,
            # refused when ambiguous (both own-results.json and results.json).
            self.recorded(root, "leg", "regular", cases_a, judge_meta=False)
            no_prov = self.command("paired.py", root, "A=pa", "B=leg")
            self.assertEqual((no_prov.returncode, no_prov.stdout), (1, ""))
            self.assertIn("no judge.json", no_prov.stderr)
            (root / "leg/own-results.json").write_text(own_json(root / "leg", "t-leg"))
            leg_ok = self.command("paired.py", root, "A=pa", "B=leg")
            self.assertEqual((leg_ok.returncode, leg_ok.stderr), (0, ""), leg_ok.stderr)
            (root / "leg/results.json").write_text(json.dumps({
                "tool": "t-leg", "judges": {"judge": {"scored": True, "model": "judge", "endpoint": "https://api.withmartian.com/v1"}}}))
            ambig = self.command("paired.py", root, "A=pa", "B=leg")
            self.assertEqual((ambig.returncode, ambig.stdout), (1, ""))
            self.assertIn("ambiguous", ambig.stderr)

            # 3. Finding 6: limits.py refuses swapped Opus/Sonnet directories and duplicate reviewers.
            for name, rev in zip(("la1", "la2", "la3"), revs):
                self.recorded(root, name, "regular", cases_a, limit=6000, reviewer=rev)
            for name, rev in zip(("lb1", "lb2", "lb3"), revs):
                self.recorded(root, name, "regular", cases_a, limit=40000, reviewer=rev)
            swapped = self.command("limits.py", root, "6k=la1,la2,la3", "40k=lb2,lb1,lb3")
            self.assertEqual((swapped.returncode, swapped.stdout), (1, ""))
            self.assertIn("was reviewed by claude/opus, not 6k's claude/claude-sonnet-5-5", swapped.stderr)
            dup_rev = self.command("limits.py", root, "6k=la1,la1,la3")
            self.assertEqual((dup_rev.returncode, dup_rev.stdout), (1, ""))
            self.assertIn("lists the same reviewer more than once", dup_rev.stderr)
            all_swapped = self.command("limits.py", root, "6k=la2,la1,la3", "40k=lb2,lb1,lb3")
            self.assertEqual((all_swapped.returncode, all_swapped.stdout), (1, ""))
            self.assertIn("not expected claude/claude-sonnet-5-5", all_swapped.stderr)

            # 4. Finding 8: python -O (PYTHONOPTIMIZE=1) must NOT disable golden/case/config checks.
            for name in ("oa", "ob"):
                self.recorded(root, name, "regular", cases_a if name == "oa" else [(sha("head 1"), [], ["Other golden."]), (sha("head 2"), [], [c2])])
                (root / name / "martian/offline/analysis").mkdir(parents=True)
                (root / name / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                (root / name / "own-results.json").write_text(own_json(root / name, f"t-{name}"))
            opt_env = {"PATH": os.environ["PATH"], "MARTIAN_RUNS": str(root), "MARTIAN_JUDGE": "judge", "PYTHONOPTIMIZE": "1"}
            opt_cmp = subprocess.run([sys.executable, "-O", str(Analysis.SCRIPTS / "compare.py"), "A=oa", "B=ob"],
                                     env=opt_env, capture_output=True, text=True, timeout=60)
            self.assertEqual((opt_cmp.returncode, opt_cmp.stdout), (1, ""))
            self.assertIn("does not judge the same golden comments", opt_cmp.stderr)
            opt_lim = subprocess.run([sys.executable, "-O", str(Analysis.SCRIPTS / "limits.py"), "6k=la1,la2"],
                                     env=opt_env, capture_output=True, text=True, timeout=60)
            self.assertEqual((opt_lim.returncode, opt_lim.stdout), (1, ""))
            self.assertIn("name 3 run directories", opt_lim.stderr)
            self.recorded(root, "lb1_alt", "regular",
                          [(sha("head 1"), [], ["Other golden."]), (sha("head 2"), [], [c2])],
                          limit=40000, reviewer=revs[0])
            opt_lim_gold = subprocess.run([sys.executable, "-O", str(Analysis.SCRIPTS / "limits.py"),
                                           "6k=la1,la2,la3", "40k=lb1_alt,lb2,lb3"],
                                          env=opt_env, capture_output=True, text=True, timeout=60)
            self.assertEqual((opt_lim_gold.returncode, opt_lim_gold.stdout), (1, ""))
            self.assertIn("judges other golden comments", opt_lim_gold.stderr)

            # 5. Finding 1: load_verified_judgments acquires scoring.lock (LOCK_SH) so a concurrent rejudge
            #    holding LOCK_EX completes updating BOTH evaluations.json and judged.json before analysis reads.
            run_dir = root / "pa"
            jdir = run_dir / "scoring/results/judge"
            lock_f = (jdir / "scoring.lock").open("a")
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            # While holding the judge lock, put updated export + updated judged.json on disk BEFORE updating evaluations.json.
            new_bd = json.loads((run_dir / "scoring/results/benchmark_data.json").read_text())
            u1 = "https://github.com/octo/cat/pull/1"
            new_bd[u1]["reviews"][0]["review_comments"] = [{"path": "src/a.py", "line": 9, "body": "Rejudged comment text."}]
            new_bd_bytes = (json.dumps(new_bd, indent=2) + "\n").encode()
            (run_dir / "scoring/results/benchmark_data.json").write_bytes(new_bd_bytes)
            exp = json.loads((run_dir / "export.json").read_text())
            exp["data_sha256"] = hashlib.sha256(new_bd_bytes).hexdigest()
            (run_dir / "export.json").write_text(json.dumps(exp))
            (jdir / "candidates.json").write_text(json.dumps(score.candidates(new_bd, "t-pa"), indent=2))
            (jdir / "judged.json").write_text(json.dumps(score.candidate_digests(new_bd, "t-pa"), indent=2))
            # evaluations.json still has OLD verdicts (0 TPs) while writer holds scoring.lock!
            outcome = {}
            def reader():
                outcome["snap"] = checks.load_verified_judgments(run_dir, "pa", "judge", checks.roster_of(run_dir, "pa"))
            t = threading.Thread(target=reader)
            t.start()
            time.sleep(0.15)
            # Reader MUST still be blocked waiting on scoring.lock (cannot observe old evaluations with new digest).
            self.assertTrue(t.is_alive())
            # Now writer finishes updating evaluations.json (1 TP on u1) and releases scoring.lock.
            ev = json.loads((jdir / "evaluations.json").read_text())
            ev[u1]["t-pa"]["true_positives"] = [{"golden_comment": c1, "category": "bug"}]
            ev[u1]["t-pa"]["false_negatives"] = []
            (jdir / "evaluations.json").write_text(json.dumps(ev))
            fcntl.flock(lock_f, fcntl.LOCK_UN)
            lock_f.close()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(outcome["snap"]["evaluations"][u1]["t-pa"]["true_positives"]), 1)

    def test_analysis_verifies_live_reviews_manifest_digests_benchmark_categories_and_receipt_providers(self):
        spec = importlib.util.spec_from_file_location(
            "checks", Path(__file__).with_name("results") / "analysis" / "checks.py"
        )
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)

        c1 = "In src/auth.py the token is never checked."
        c2 = "In src/cache.py the key leaks across users."
        cases = [(sha("head 1"), [], [c1]), (sha("head 2"), [], [c2])]
        scorer_src = (
            "import json\n"
            "from pathlib import Path\n"
            "PROFILE_CATEGORIES = {'strict': ['bug', 'security'], 'core': ['bug', 'security'], 'all': ['bug', 'security', 'nitpick']}\n"
            "def _load_golden_categories(results_dir):\n"
            "    cats = {}\n"
            "    for f in (Path(results_dir).parent / 'golden_comments').glob('*.json'):\n"
            "        for entry in json.loads(f.read_text()):\n"
            "            for gc in entry.get('comments', []):\n"
            "                cats[gc['comment']] = gc.get('category', '')\n"
            "    return cats\n"
        )

        def make_full_run(root, name, *, reviewer_provider="claude", reviewer_model="claude-sonnet-5-5",
                          receipt_provider="Claude Code", cat2="bug", with_reviews_sha=True,
                          with_benchmark_sha=True, with_freeze=True):
            run_dir = self.recorded(
                root, name, "regular", cases, named=True, found=(c1,),
                reviewer={"provider": reviewer_provider, "model": reviewer_model},
            )
            (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
            (run_dir / "martian/offline/analysis/score_profiles.py").write_text(scorer_src)
            # Set case 2 golden comment category.
            golden_path = run_dir / "martian/offline/golden_comments/one.json"
            gdoc = json.loads(golden_path.read_text())
            gdoc[1]["comments"][0]["category"] = cat2
            golden_path.write_text(json.dumps(gdoc))
            # Match findings files and receipt provider/model metadata.
            manifest = json.loads((run_dir / "manifest.json").read_text())
            (run_dir / "regular/findings").mkdir(parents=True, exist_ok=True)
            for idx, case in enumerate(manifest, 1):
                key = checks.key_of(case)
                (run_dir / "regular/findings" / f"{key}.json").write_text(json.dumps({
                    "findings": [{"file": "src/a.py", "start_line": 1, "message": f"Finding {idx}."}]
                }))
                rpath = run_dir / "regular/receipts" / f"{key}.json"
                rec = json.loads(rpath.read_text())
                rec["benchmark"]["provider"] = receipt_provider
                rec["benchmark"]["model"] = reviewer_model
                rpath.write_text(json.dumps(rec))
            manifest_sha = hashlib.sha256((run_dir / "manifest.json").read_bytes()).hexdigest()
            bm_sha = {
                "offline/golden_comments": checks._path_digest(run_dir / "martian/offline/golden_comments"),
                "offline/analysis/score_profiles.py": checks._path_digest(run_dir / "martian/offline/analysis/score_profiles.py"),
            }
            if with_freeze:
                freeze = {
                    "manifest_sha256": manifest_sha,
                    "reviewer": {"provider": reviewer_provider, "model": reviewer_model},
                }
                if with_benchmark_sha:
                    freeze["benchmark_sha256"] = bm_sha
                (run_dir / "freeze.json").write_text(json.dumps(freeze))
            exp = json.loads((run_dir / "export.json").read_text())
            for case in manifest:
                exp["cases_by_key"][checks.key_of(case)]["comments"] = 1
            exp["without_review"] = []
            exp["manifest_sha256"] = manifest_sha
            if with_benchmark_sha:
                exp["benchmark_sha256"] = bm_sha
            if with_reviews_sha:
                exp["reviews_sha256"] = checks.reviews_digest_of(run_dir, "regular", manifest)
            (run_dir / "export.json").write_text(json.dumps(exp))
            # Write matching own-results.json/md for compare.py after export.json is finalized.
            tool = f"t-{name}"
            strict_fn = 1 if cat2 in ("bug", "security") else 0
            own_rec = {
                "tool": tool, "judge": {"provider": "claude", "model": "judge"},
                "cases": 2, "unjudged": 0,
                "profiles": {
                    "strict": {"tp": 1, "fp": 0, "fn": strict_fn},
                    "core": {"tp": 1, "fp": 0, "fn": strict_fn},
                    "all": {"tp": 1, "fp": 0, "fn": 1},
                },
            } | self.own_report_bindings(run_dir)
            (run_dir / "scoring/results/judge/own-results.json").write_text(json.dumps(own_rec))
            (run_dir / "scoring/results/judge/own-results.md").write_text("# Report\n")
            return run_dir, manifest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            _, m_a = make_full_run(root, "a", reviewer_provider="claude", reviewer_model="claude-sonnet-5-5", receipt_provider="Claude Code")
            run_b, m_b = make_full_run(root, "b", reviewer_provider="claude", reviewer_model="opus", receipt_provider="Claude Code")
            make_full_run(root, "c", reviewer_provider="codex", reviewer_model="gpt-6.2-sol", receipt_provider="Codex CLI")
            k1 = checks.key_of(m_b[0])

            # Baseline: all 5 analysis scripts pass when everything is consistent.
            for script, args in (
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
                ("bootstrap.py", ("A=a", "B=b")),
                ("integrity.py", (str(run_b),)),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 0, f"{script} baseline failed: {res.stderr}")

            # 1a. Stale export with reviews_sha256: live findings modified after export -> all 5 scripts refuse.
            f1_path = run_b / "regular/findings" / f"{k1}.json"
            orig_f1 = f1_path.read_text()
            f1_path.write_text(json.dumps({"findings": [{"file": "src/a.py", "start_line": 1, "message": "Edited after export."}]}))
            for script, args in (
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
                ("bootstrap.py", ("A=a", "B=b")),
                ("integrity.py", (str(run_b),)),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1, f"{script} accepted stale findings")
                self.assertIn("reviews changed since export.json", res.stderr)
            f1_path.write_text(orig_f1)

            # 1b. Legacy export (no reviews_sha256): case marked missing/None in export now has findings -> refused.
            exp_path = run_b / "export.json"
            orig_exp = exp_path.read_text()
            leg_exp = json.loads(orig_exp)
            leg_exp.pop("reviews_sha256", None)
            leg_exp["without_review"] = [k1]
            leg_exp["cases_by_key"][k1]["state"] = None
            exp_path.write_text(json.dumps(leg_exp))
            for script, args in (("compare.py", ("A=a", "B=b")), ("integrity.py", (str(run_b),))):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1)
                self.assertIn("was reviewed after export.json", res.stderr)
            # Legacy export comment body drift (same count, different message) -> refused.
            leg_exp["without_review"] = []
            leg_exp["cases_by_key"][k1]["state"] = "reviewed"
            exp_path.write_text(json.dumps(leg_exp))
            f1_path.write_text(json.dumps({"findings": [{"file": "src/a.py", "start_line": 1, "message": "Drifted body."}]}))
            res = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual(res.returncode, 1)
            self.assertIn("do not match benchmark_data.json", res.stderr)
            # Legacy export comment count drift (cases_by_key disagrees with live findings) -> refused.
            f1_path.write_text(orig_f1)
            leg_exp["cases_by_key"][k1]["comments"] = 2
            exp_path.write_text(json.dumps(leg_exp))
            res = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual(res.returncode, 1)
            self.assertIn("findings for", res.stderr)
            leg_exp["cases_by_key"][k1]["comments"] = 1
            exp_path.write_text(json.dumps(leg_exp))
            # Legacy export missing findings file -> refused (both via cases_by_key and via bd fallback).
            f1_path.unlink()
            res = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual(res.returncode, 1)
            self.assertIn("findings file for exported case", res.stderr)
            with self.assertRaises(SystemExit) as stopped:
                checks.verify_export_reviews(run_b, "b", leg_exp, m_b, bd=None)
            self.assertIn("findings file for exported case", str(stopped.exception))
            bd_b = json.loads((run_b / "scoring/results/benchmark_data.json").read_text())
            no_cbk = {k: v for k, v in leg_exp.items() if k != "cases_by_key"}
            with self.assertRaises(SystemExit) as stopped:
                checks.verify_export_reviews(run_b, "b", no_cbk, m_b, bd=bd_b)
            self.assertIn("findings file for exported case", str(stopped.exception))
            f1_path.write_text(orig_f1)
            exp_path.write_text(orig_exp)

            # 2a. Benchmark category edited on disk after freeze -> refused against frozen benchmark_sha256.
            g_path = run_b / "martian/offline/golden_comments/one.json"
            orig_g = g_path.read_text()
            g_edit = json.loads(orig_g)
            g_edit[1]["comments"][0]["category"] = "nitpick"
            g_path.write_text(json.dumps(g_edit))
            for script, args in (
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
                ("bootstrap.py", ("A=a", "B=b")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1)
                self.assertIn("does not match the frozen benchmark_sha256", res.stderr)
            g_path.write_text(orig_g)

            # 2b. Separately-frozen run with different category:
            # - bug vs nitpick changes strict denominator in compare.py -> refused via frozen benchmark_sha256.
            make_full_run(root, "b_nit", reviewer_provider="claude", reviewer_model="opus",
                          receipt_provider="Claude Code", cat2="nitpick")
            res = self.command("compare.py", root, "A=a", "B=b_nit")
            self.assertEqual(res.returncode, 1)
            self.assertIn("different frozen benchmark_sha256", res.stderr)
            # - bug vs security keeps strict set identical, yet all 4 scripts still refuse via verify_matching_benchmark.
            make_full_run(root, "b_sec", reviewer_provider="claude", reviewer_model="opus",
                          receipt_provider="Claude Code", cat2="security")
            for script, args in (
                ("compare.py", ("A=a", "B=b_sec")),
                ("limits.py", ("Cfg=a,b_sec,c",)),
                ("paired.py", ("A=a", "B=b_sec")),
                ("bootstrap.py", ("A=a", "B=b_sec")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1)
                self.assertIn("different frozen benchmark_sha256", res.stderr)

            # 2c. Legacy runs with no benchmark_sha256 anywhere, differing golden categories -> refused.
            make_full_run(root, "leg_a", reviewer_provider="claude", reviewer_model="claude-sonnet-5-5",
                          receipt_provider="Claude Code", cat2="bug", with_benchmark_sha=False, with_freeze=False)
            make_full_run(root, "leg_b", reviewer_provider="claude", reviewer_model="opus",
                          receipt_provider="Claude Code", cat2="security", with_benchmark_sha=False, with_freeze=False)
            make_full_run(root, "leg_c", reviewer_provider="codex", reviewer_model="gpt-6.2-sol",
                          receipt_provider="Codex CLI", cat2="bug", with_benchmark_sha=False, with_freeze=False)
            for script, args in (
                ("compare.py", ("A=leg_a", "B=leg_b")),
                ("limits.py", ("Cfg=leg_a,leg_b,leg_c",)),
                ("paired.py", ("A=leg_a", "B=leg_b")),
                ("bootstrap.py", ("A=leg_a", "B=leg_b")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1)
                self.assertIn("different golden comments or categories", res.stderr)

            # Legacy runs with matching golden_comments but different score_profiles.py -> refused.
            make_full_run(root, "leg_sp", reviewer_provider="claude", reviewer_model="opus",
                          receipt_provider="Claude Code", cat2="bug", with_benchmark_sha=False, with_freeze=False)
            sp_path = root / "leg_sp/martian/offline/analysis/score_profiles.py"
            sp_path.write_text(sp_path.read_text() + "\n# modified profile\n")
            res = self.command("compare.py", root, "A=leg_a", "B=leg_sp")
            self.assertEqual(res.returncode, 1)
            self.assertIn("different score_profiles.py", res.stderr)

            # 5. Tampered manifest.json base SHA -> refused by roster_of and all 5 analysis scripts.
            m_path = run_b / "manifest.json"
            orig_m = m_path.read_text()
            tampered = json.loads(orig_m)
            tampered[0]["base"] = sha("tampered base")
            m_path.write_text(json.dumps(tampered))
            with self.assertRaises(SystemExit) as stopped:
                checks.roster_of(run_b, "b")
            self.assertIn("manifest.json does not match freeze.json's manifest_sha256", str(stopped.exception))
            for script, args in (
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
                ("bootstrap.py", ("A=a", "B=b")),
                ("integrity.py", (str(run_b),)),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1)
                self.assertIn("manifest.json does not match freeze.json's manifest_sha256", res.stderr)
            m_path.write_text(orig_m)
            # Also verify export.json's manifest_sha256 mismatch is refused even without freeze.json.
            leg_exp_m = json.loads((root / "leg_a/export.json").read_text())
            orig_leg_exp_m = (root / "leg_a/export.json").read_text()
            leg_exp_m["manifest_sha256"] = sha("other manifest")
            (root / "leg_a/export.json").write_text(json.dumps(leg_exp_m))
            with self.assertRaises(SystemExit) as stopped:
                checks.roster_of(root / "leg_a", "leg_a")
            self.assertIn("manifest.json does not match export.json's manifest_sha256", str(stopped.exception))
            (root / "leg_a/export.json").write_text(orig_leg_exp_m)

            # Export stripping manifest_sha256 while freeze.json records one -> refused.
            stripped_exp = json.loads(orig_exp)
            stripped_exp.pop("manifest_sha256", None)
            exp_path.write_text(json.dumps(stripped_exp))
            with self.assertRaises(SystemExit) as stopped:
                checks.roster_of(run_b, "b")
            self.assertIn("export.json's manifest_sha256 does not match freeze.json's", str(stopped.exception))
            exp_path.write_text(orig_exp)

            # 7. Receipt provider mismatch (same model, different provider "Codex CLI" under claude freeze) -> refused.
            saved_recs = {}
            for case in m_b:
                rp = run_b / "regular/receipts" / f"{checks.key_of(case)}.json"
                saved_recs[rp] = rp.read_text()
                rec_mod = json.loads(saved_recs[rp])
                rec_mod["benchmark"]["provider"] = "Codex CLI"
                rp.write_text(json.dumps(rec_mod))
            bad_rec = json.loads((run_b / "regular/receipts" / f"{k1}.json").read_text())
            with self.assertRaises(SystemExit) as stopped:
                checks.reviewer_of(run_b, "b", {k1: bad_rec})
            self.assertIn("receipts record reviewer provider", str(stopped.exception))
            res = self.command("limits.py", root, "Cfg=a,b,c")
            self.assertEqual(res.returncode, 1)
            self.assertIn("receipts record reviewer provider", res.stderr)
            for rp, content in saved_recs.items():
                rp.write_text(content)
            self.assertEqual(len(m_a), 2)

    def test_an_integrity_report_reads_the_receipts_of_the_export_s_tier_and_an_empty_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp, "run")
            run.mkdir()
            (run / "export.json").write_text(json.dumps({"tool": "t", "tier": "mid", "cases": 1}))

            def report(receipt=None, comments=()):
                """The command on this run as it stands, from an environment that names another tier."""
                if receipt is not None:
                    (run / "mid/receipts").mkdir(parents=True, exist_ok=True)
                    (run / "mid/receipts/octo_cat_1-aaaaaaaa.json").write_text(json.dumps(receipt))
                (run / "scoring/results").mkdir(parents=True, exist_ok=True)
                (run / "scoring/results/benchmark_data.json").write_text(json.dumps(
                    {"u": {"reviews": [{"tool": "t", "review_comments": [{"body": body} for body in comments]},
                                       {"tool": "other", "review_comments": [{"body": "Not this run's."}]}]}}))
                return self.command("integrity.py", tmp, str(run), MARTIAN_TIER="regular")
            refused = report()
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr.strip(), f"no receipts on the mid tier in {run}; the tier is read from the export, and from "
                                                     "MARTIAN_TIER where it records none")
            # Claude's usage names what was read from the cache and what was written to it: the input is
            # the three together. Only this run's comments are measured.
            lines = report({"model_usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5}}).stdout.splitlines()
            self.assertEqual(lines, ["  input 100 | cache_read 90 | cache_write 0 | output 5 | reasoning 0",
                                     "  findings dropped by the harness: 0 | cases at the cap: no receipt records one",
                                     "  comments 0 | no comment | not ending in punctuation: 0"])
            self.assertEqual(report({"model_usage": {"input_tokens": 10, "cached_input_tokens": 90, "output_tokens": 5,
                                                     "reasoning_output_tokens": 7}}).stdout.splitlines()[0],
                             "  input 10 | cache_read 90 | cache_write 0 | output 5 | reasoning 7")
            counted = report({"findings": [{"path": "a"}] * 12, "dropped": [{"path": "b"}], "max_findings": 12}).stdout.splitlines()
            self.assertEqual(counted[1], "  findings dropped by the harness: 1 | cases at the 12-finding cap: 1")
            # The cap is each receipt's own: a mid-tier review is at the cap from six findings, and one
            # more than six findings reaches a regular-tier review's cap of twelve and not a cap of six more.
            capped = lambda findings, cap: report({"findings": [{"path": "a"}] * findings, "max_findings": cap}).stdout.splitlines()[1]
            self.assertEqual(capped(6, 6), "  findings dropped by the harness: 0 | cases at the 6-finding cap: 1")
            self.assertEqual(capped(12, 6), "  findings dropped by the harness: 0 | cases at the 6-finding cap: 1")
            self.assertEqual(capped(5, 6), "  findings dropped by the harness: 0 | cases at the 6-finding cap: 0")
            self.assertEqual(capped(11, 12), "  findings dropped by the harness: 0 | cases at the 12-finding cap: 0")
            # Two caps in one run are counted apart, and the receipts that record none are said to.
            receipts = (("octo_cat_1-aaaaaaaa.json", {"findings": [{"path": "a"}] * 6, "max_findings": 6}),
                        ("octo_cat_2-aaaaaaaa.json", {"findings": [{"path": "a"}] * 12, "max_findings": 12}),
                        ("octo_cat_3-aaaaaaaa.json", {"findings": [{"path": "a"}] * 12}),
                        ("octo_cat_4-aaaaaaaa.json", {"findings": []}))
            for name, receipt in receipts:
                (run / "mid/receipts" / name).write_text(json.dumps(receipt))
            self.assertEqual(report().stdout.splitlines()[1],
                             "  findings dropped by the harness: 0 | cases at the cap: 1 of 6, 1 of 12 (2 record none)")
            for name, _ in receipts[1:]:
                (run / "mid/receipts" / name).unlink()
            self.assertEqual(report().stdout.splitlines()[1], "  findings dropped by the harness: 0 | cases at the 6-finding cap: 1")
            # A partial export, made before any review is published, holds no comment, and one that was
            # cut short holds one: quantiles are of two at the least.
            one = report(comments=["Found a race."]).stdout.splitlines()
            self.assertEqual((len(one), one[-1]), (3, "  comments 1 | chars 13 | not ending in punctuation: 0"))
            few = report(comments=["Dangling", "Fine."]).stdout.splitlines()
            self.assertEqual(few[-2:], ["  comments 2 | chars median 6, p90 10, max 8, min 5 | not ending in punctuation: 1",
                                        "     ... Dangling"])
            # An export from before the tier was recorded in one is read from MARTIAN_TIER's.
            (run / "export.json").write_text(json.dumps({"tool": "t", "cases": 1}))
            self.assertEqual(self.command("integrity.py", tmp, str(run), MARTIAN_TIER="regular").returncode, 1)
            from_tier = self.command("integrity.py", tmp, str(run), MARTIAN_TIER="mid")
            self.assertEqual(from_tier.stdout.splitlines()[-2:], few[-2:])

    def test_analysis_preserves_mixed_case_and_trailing_slash_golden_urls(self):
        login = "In src/auth/login.py the token is never checked."
        cache = "The cache key in src/cache.py is never cleared."
        scorer = (f"PROFILE_CATEGORIES = {{'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}}\n\n"
                  f"def _load_golden_categories(folder):\n    return {{{login!r}: 'bug', {cache!r}: 'bug'}}\n")
        revs = ({"provider": "claude", "model": "claude-sonnet-5-5"},
                {"provider": "claude", "model": "opus"},
                {"provider": "codex", "model": "gpt-6.2-sol"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            def make_mixed(name, reviewer, limit=6000, left=()):
                run = root / name
                tool = f"t-{name}"
                run.mkdir()
                (run / "regular/receipts").mkdir(parents=True)
                (run / "regular/findings").mkdir(parents=True)
                manifest = [
                    {"index": 0, "nwo": "octo/cat", "pr_number": 1, "base": sha("b1"), "head": sha("h1")},
                    {"index": 1, "nwo": "octo/cat", "pr_number": 2, "base": sha("b2"), "head": sha("h2")},
                ]
                golden_rows = [
                    {"index": 0, "golden_url": "https://github.com/Octo/Cat/pull/1/"},
                    {"index": 1, "golden_url": "https://github.com/Octo/Cat/pull/2/"},
                ]
                manifest_bytes = json.dumps(manifest).encode()
                golden_bytes = json.dumps(golden_rows).encode()
                (run / "manifest.json").write_bytes(manifest_bytes)
                (run / "golden.json").write_bytes(golden_bytes)
                (run / "reviewer.json").write_text(json.dumps(reviewer))
                judged, bd, gcomments, cases_by_key = {}, {}, [], {}
                for row, case, text in zip(golden_rows, manifest, (login, cache)):
                    url = row["golden_url"]
                    key = f"octo_cat_{case['pr_number']}-{case['head'][:8]}"
                    (run / "regular/receipts" / f"{key}.json").write_text(json.dumps({
                        "head": case["head"], "full_input_tokens": 1000, "base_input_tokens": limit,
                        "max_input_tokens": limit, "degraded": list(left), "findings": [], "verification": {},
                        "max_findings": 12, "model_invocations": 1, "model_usage": {},
                        "benchmark": {"elapsed_seconds": 1, "assay_commit": "1" * 40,
                                      "provider": reviewer["provider"], "model": reviewer["model"]},
                    }))
                    finding = {"path": "src/a.py", "line": 1, "body": f"Note on {case['pr_number']}."}
                    (run / "regular/findings" / f"{key}.json").write_text(json.dumps({
                        "findings": [{"file": finding["path"], "start_line": finding["line"], "message": finding["body"]}],
                    }))
                    judged[url] = {tool: {"true_positives": [], "false_negatives": [{"golden_comment": text, "category": "bug"}],
                                          "fp": 1, "total_candidates": 1}}
                    bd[url] = {"reviews": [{"tool": tool, "review_comments": [finding]}]}
                    gcomments.append({"url": url, "comments": [{"comment": text, "category": "bug"}]})
                    cases_by_key[key] = {"state": "degraded" if left else "reviewed"}
                folder = run / "scoring/results/judge"
                folder.mkdir(parents=True)
                bd_bytes = (json.dumps(bd, indent=2) + "\n").encode()
                (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
                (folder / "candidates.json").write_text(json.dumps(score.candidates(bd, tool)))
                (folder / "judged.json").write_text(json.dumps(score.candidate_digests(bd, tool)))
                (folder / "evaluations.json").write_text(json.dumps(judged))
                (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": "judge"}))
                (run / "martian/offline/golden_comments").mkdir(parents=True)
                (run / "martian/offline/golden_comments/one.json").write_text(json.dumps(gcomments))
                (run / "martian/offline/analysis").mkdir(parents=True)
                (run / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                msha = hashlib.sha256(manifest_bytes).hexdigest()
                gsha = hashlib.sha256(golden_bytes).hexdigest()
                (run / "freeze.json").write_text(json.dumps({"manifest_sha256": msha, "golden_sha256": gsha}))
                (run / "export.json").write_text(json.dumps({
                    "tool": tool, "tier": "regular", "max_input_tokens": limit, "cases": 2, "reviewed": 2,
                    "comments": 0, "assay_commit": "1" * 40, "manifest_sha256": msha, "golden_sha256": gsha,
                    "data_sha256": hashlib.sha256(bd_bytes).hexdigest(), "cases_by_key": cases_by_key,
                }))
                (run / "own-results.json").write_text(json.dumps({
                    "tool": tool, "judge": {"provider": "claude", "model": "judge"}, "cases": 2, "unjudged": 0,
                    "profiles": {p: {"tp": 0, "fp": 2, "fn": 2, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for p in ("strict", "core", "all")},
                } | self.own_report_bindings(run)))
                return run

            for name, rev in zip(("a1", "a2", "a3"), revs):
                make_mixed(name, rev, limit=6000, left=("src/auth/login.py",))
            for name, rev in zip(("b1", "b2", "b3"), revs):
                make_mixed(name, rev, limit=40000, left=())

            # All five analysis scripts succeed when frozen golden URLs carry mixed case and trailing slashes.
            cmp_res = self.command("compare.py", root, "Sonnet 5.5=a1", "Opus=a2", "Sol 6.2=a3")
            self.assertEqual((cmp_res.returncode, cmp_res.stderr), (0, ""), cmp_res.stderr)
            self.assertIn("regular at 6,000", cmp_res.stdout)
            # Section B joins states (from manifest + golden_urls) with rows (from evaluations): must tally all 2 golden comments.
            b_lines = [ln for ln in cmp_res.stdout[cmp_res.stdout.index("## B."):].splitlines() if ln.startswith("degraded")]
            self.assertTrue(b_lines, cmp_res.stdout)
            self.assertEqual(b_lines[0].split()[4:7], ["2", "0", "2"], b_lines[0])
            lim_res = self.command("limits.py", root, "6,000 regular=a1,a2,a3", "40,000 regular=b1,b2,b3")
            self.assertEqual((lim_res.returncode, lim_res.stderr), (0, ""), lim_res.stderr)
            boot_res = self.command("bootstrap.py", root, "A=a1", "B=b1")
            self.assertEqual((boot_res.returncode, boot_res.stderr), (0, ""), boot_res.stderr)
            pair_res = self.command("paired.py", root, "A=a1", "B=b1")
            self.assertEqual((pair_res.returncode, pair_res.stderr), (0, ""), pair_res.stderr)
            # paired.py matches mixed-case/trailing-slash URLs to lowercased receipt filenames for left-out attribution.
            self.assertIn("left out by A", pair_res.stdout)
            self.assertIn("Octo/Cat/pull/1 (left out by A)", pair_res.stdout)
            int_res = self.command("integrity.py", root, str(root / "a1"))
            self.assertEqual((int_res.returncode, int_res.stderr), (0, ""), int_res.stderr)
            # Live findings verification in both compare.py (via verify_judgments) and integrity.py
            # resolves benchmark_data.json entries via the mixed-case/trailing-slash golden URL.
            fpath = root / "a1/regular/findings" / f"octo_cat_1-{sha('h1')[:8]}.json"
            orig_f = fpath.read_text()
            fpath.write_text(json.dumps({"findings": [{"file": "src/a.py", "start_line": 1, "message": "Edited after export."}]}))
            stale_cmp = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(stale_cmp.returncode, 1)
            self.assertIn("do not match benchmark_data.json", stale_cmp.stderr)
            stale_int = self.command("integrity.py", root, str(root / "a1"))
            self.assertEqual(stale_int.returncode, 1)
            self.assertIn("do not match benchmark_data.json", stale_int.stderr)
            fpath.write_text(orig_f)

            # Tampered or missing golden.json is refused against recorded golden_sha256.
            gpath = root / "a1/golden.json"
            orig_golden = gpath.read_bytes()
            gpath.write_text(json.dumps([{"index": 0, "golden_url": "https://github.com/evil/repo/pull/1"}]))
            bad_g = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(bad_g.returncode, 1)
            self.assertIn("golden.json does not match freeze.json's golden_sha256", bad_g.stderr)
            # Also check export golden_sha256 when freeze.json lacks it, and export vs freeze mismatch.
            fr_path = root / "a1/freeze.json"
            orig_fr = fr_path.read_text()
            fr_path.write_text(json.dumps({"manifest_sha256": json.loads(orig_fr)["manifest_sha256"]}))
            bad_exp_g = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(bad_exp_g.returncode, 1)
            self.assertIn("golden.json does not match export.json's golden_sha256", bad_exp_g.stderr)
            gpath.write_bytes(orig_golden)
            fr_path.write_text(orig_fr)
            exp_path = root / "a1/export.json"
            orig_exp = exp_path.read_text()
            exp_obj = json.loads(orig_exp)
            exp_obj["golden_sha256"] = "0" * 64
            exp_path.write_text(json.dumps(exp_obj))
            bad_mismatch = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(bad_mismatch.returncode, 1)
            self.assertIn("golden.json does not match export.json's golden_sha256", bad_mismatch.stderr)
            exp_obj["golden_sha256"] = None
            exp_path.write_text(json.dumps(exp_obj))
            bad_fr_exp = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(bad_fr_exp.returncode, 1)
            self.assertIn("export.json's golden_sha256 does not match freeze.json's", bad_fr_exp.stderr)
            exp_path.write_text(orig_exp)
            # Deleting golden.json while golden_sha256 is recorded is refused.
            gpath.unlink()
            missing_g = self.command("compare.py", root, "Sonnet 5.5=a1")
            self.assertEqual(missing_g.returncode, 1)
            self.assertIn("golden.json is missing while golden_sha256 is recorded", missing_g.stderr)

    def test_limits_flags_assay_revision_confound_and_unrecorded_revisions(self):
        a = "In src/auth/login.py the token is never checked."
        cases = [(sha("head 1"), [], [a])]
        revs = ({"provider": "claude", "model": "claude-sonnet-5-5"},
                {"provider": "claude", "model": "opus"},
                {"provider": "codex", "model": "gpt-6.2-sol"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for name, rev in zip(("r6_1", "r6_2", "r6_3"), revs):
                self.recorded(root, name, "regular", cases, limit=6000, size=1000, assay="1" * 40, reviewer=rev)
            for name, rev in zip(("r40_1", "r40_2", "r40_3"), revs):
                self.recorded(root, name, "regular", cases, limit=40000, size=2000, assay="2" * 40, reviewer=rev)
            for name, rev in zip(("r6b_1", "r6b_2", "r6b_3"), revs):
                self.recorded(root, name, "regular", cases, limit=6000, size=1000, assay="2" * 40, reviewer=rev)
            for name, rev in zip(("u40_1", "u40_2", "u40_3"), revs):
                self.recorded(root, name, "regular", cases, limit=40000, size=2000, assay=None, reviewer=rev)
            for name, rev in zip(("u6_1", "u6_2", "u6_3"), revs):
                self.recorded(root, name, "regular", cases, limit=6000, size=1000, assay=None, reviewer=rev)
            # 1. Two regular-tier runs with different prompt limits AND different Assay revisions.
            res = self.command("limits.py", root, "6,000 regular=r6_1,r6_2,r6_3", "40,000 regular=r40_1,r40_2,r40_3")
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            b_sec = res.stdout[res.stdout.index("## B."):res.stdout.index("## C.")]
            self.assertNotIn("the prompt limit alone differs", b_sec)
            self.assertIn("Both are the regular tier, at 6,000 tokens and at 40,000 tokens, but the prompt limit and the Assay revision "
                          "differ, and are not told apart here.", b_sec)
            self.assertIn("Assay revisions: the runs were reviewed under 11111111 (r6_1, r6_2, r6_3); 22222222 (r40_1, r40_2, r40_3). "
                          "A reviewer change between revisions can also account for differences between these configurations.", b_sec)
            # 2. Same tier and same prompt limit, ONLY the Assay revision differs (singular verb).
            same_lim = self.command("limits.py", root, "6k rev1=r6_1,r6_2,r6_3", "6k rev2=r6b_1,r6b_2,r6b_3")
            self.assertEqual((same_lim.returncode, same_lim.stderr), (0, ""), same_lim.stderr)
            self.assertIn("the Assay revision alone differs.", same_lim.stdout)
            self.assertIn("A reviewer change between revisions can also account for differences between these configurations.", same_lim.stdout)
            # 3. Partly recorded Assay revisions and completely unrecorded Assay revisions never claim "alone differs".
            for label, args in (("partial", ("6k=r6_1,r6_2,r6_3", "40k=u40_1,u40_2,u40_3")),
                                ("none", ("6k=u6_1,u6_2,u6_3", "40k=u40_1,u40_2,u40_3"))):
                with self.subTest(kind=label):
                    unrec = self.command("limits.py", root, *args)
                    self.assertEqual((unrec.returncode, unrec.stderr), (0, ""), unrec.stderr)
                    b_part = unrec.stdout[unrec.stdout.index("## B."):unrec.stdout.index("## C.")]
                    self.assertNotIn("the prompt limit alone differs", b_part)
                    self.assertIn("not every run records its Assay revision, so a reviewer change is not ruled out here.", b_part)

    def test_integrity_allows_zero_receipts_only_for_zero_reviewed_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp, "run")
            (run / "scoring/results").mkdir(parents=True)
            bd_bytes = (json.dumps({"https://github.com/octo/cat/pull/1": {"reviews": [{"tool": "t", "review_comments": []}]}}) + "\n").encode()
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
            dsha = hashlib.sha256(bd_bytes).hexdigest()
            # Export created with --allow-incomplete before any review: reviewed == 0, no receipts directory yet.
            (run / "export.json").write_text(json.dumps({
                "tool": "t", "tier": "regular", "cases": 1, "reviewed": 0, "data_sha256": dsha,
            }))
            ok = self.command("integrity.py", tmp, str(run))
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), ok.stderr)
            self.assertEqual(ok.stdout.splitlines(), [
                "  input 0 | cache_read 0 | cache_write 0 | output 0 | reasoning 0",
                "  findings dropped by the harness: 0 | cases at the cap: no receipt records one",
                "  comments 0 | no comment | not ending in punctuation: 0",
            ])
            # Non-zero, omitted, or boolean False reviewed counts still refuse zero receipts.
            for bad_reviewed in (1, None, False):
                with self.subTest(reviewed=bad_reviewed):
                    exp = {"tool": "t", "tier": "regular", "cases": 1, "data_sha256": dsha}
                    if bad_reviewed is not None:
                        exp["reviewed"] = bad_reviewed
                    (run / "export.json").write_text(json.dumps(exp))
                    refused = self.command("integrity.py", tmp, str(run))
                    self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                    self.assertIn("no receipts on the regular tier", refused.stderr)

    def test_compare_reads_effective_budget_from_receipts_when_export_omits_override(self):
        cases = [(sha("head 1"), [], ["In src/auth/login.py the token is never checked."]),
                 (sha("head 2"), [], ["The cache key in src/cache.py is never cleared."])]
        scorer = "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n\ndef _load_golden_categories(folder):\n    return {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            def setup(name, tier, receipt_budgets):
                run = self.recorded(root, name, tier, cases, named=True, limit=None)
                (run / "martian/offline/analysis").mkdir(parents=True)
                (run / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                (run / "own-results.json").write_text(json.dumps({
                    "tool": f"t-{name}", "judge": {"provider": "claude", "model": "judge"}, "cases": 2, "unjudged": 0,
                    "profiles": {p: {"tp": 0, "fp": 0, "fn": 2, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for p in ("strict", "core", "all")},
                } | self.own_report_bindings(run)))
                exp = json.loads((run / "export.json").read_text())
                exp["max_input_tokens"] = None
                (run / "export.json").write_text(json.dumps(exp))
                for p_rec, extra in zip(sorted((run / tier / "receipts").glob("*.json")), receipt_budgets):
                    rec = json.loads(p_rec.read_text())
                    rec.update(extra)
                    p_rec.write_text(json.dumps(rec))
                return run

            # 1. Legacy 6k regular export (tier="regular", max_input_tokens=None) reads 6,000 from receipts.
            setup("reg6k", "regular", [{"base_input_tokens": 6000, "max_input_tokens": 6000}] * 2)
            # 2. Mid export with max_input_tokens=None prefers base_input_tokens (40,000) over doubled max_input_tokens (80,000).
            setup("mid40k", "mid", [{"base_input_tokens": 40000, "max_input_tokens": 80000}] * 2)
            # 3. Receipt with only max_input_tokens falls back cleanly.
            setup("maxonly", "regular", [{"max_input_tokens": 12000}] * 2)
            # 4. Mixed or incomplete receipt budgets do not fabricate a single limit.
            setup("mixed", "regular", [{"base_input_tokens": 6000}, {"base_input_tokens": 40000}])
            setup("partial", "regular", [{"base_input_tokens": 6000}, {}])

            res = self.command("compare.py", root, "Reg6k=reg6k", "Mid40k=mid40k", "MaxOnly=maxonly",
                               "Mixed=mixed", "Partial=partial")
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            lines = [ln for ln in res.stdout.splitlines() if "strict" in ln]
            by_label = {ln.split()[0]: ln for ln in lines}
            self.assertIn("regular at 6,000", by_label["Reg6k"])
            self.assertIn("mid at 40,000", by_label["Mid40k"])
            self.assertIn("regular at 12,000", by_label["MaxOnly"])
            self.assertNotIn("regular at", by_label["Mixed"])
            self.assertNotIn("regular at", by_label["Partial"])

    def test_paired_requires_exact_manifest_receipt_keys(self):
        # Finding 5 (c11): paired.py must verify every receipt filename matches the verified manifest,
        # not only count >= cases and cross-run set equality (two runs missing the same case with the
        # same leftover receipt must be refused).
        login = "In src/auth/login.py the token is never checked."
        cache = "The cache key in src/cache.py is never cleared."
        cases = [(sha("head 1"), ["src/auth/login.py"], [login]), (sha("head 2"), ["src/cache.py"], [cache])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            self.recorded(root, "a", "regular", cases)
            self.recorded(root, "b", "regular", cases)
            ok = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), ok.stderr)

            # 1. Both runs miss case 2's receipt AND share the exact same leftover receipt -> refused!
            case2_key = f"octo_cat_2-{sha('head 2')[:8]}.json"
            for name in ("a", "b"):
                rdir = root / name / "regular/receipts"
                saved = (rdir / case2_key).read_text()
                (rdir / case2_key).unlink()
                (rdir / "leftover_99-deadbeef.json").write_text(saved)
            bad = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((bad.returncode, bad.stdout), (1, ""))
            self.assertIn("do not match its verified manifest", bad.stderr)
            self.assertIn(case2_key, bad.stderr)
            self.assertIn("leftover_99-deadbeef.json", bad.stderr)

            # 2. Both runs have all manifest receipts PLUS a shared leftover receipt -> refused!
            for name in ("a", "b"):
                rdir = root / name / "regular/receipts"
                (rdir / case2_key).write_text((rdir / "leftover_99-deadbeef.json").read_text())
            extra = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((extra.returncode, extra.stdout), (1, ""))
            self.assertIn("do not match its verified manifest", extra.stderr)
            self.assertIn("leftover_99-deadbeef.json", extra.stderr)

    def test_named_paths_matches_complete_path_tokens(self):
        # Finding 7 (c11): complete path token matching rejects backup/suffixed/nested paths like
        # src/config.ts.bak while still extracting sentence-terminated paths like src/config.ts.
        spec = importlib.util.spec_from_file_location("checks", Path(__file__).with_name("results") / "analysis" / "checks.py")
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)
        self.assertEqual(checks.named_paths("In src/config.ts.bak the secret leaks."), set())
        self.assertEqual(checks.named_paths("See src/config.ts.bak. and src/config.ts.orig and src/config.ts.1."), set())
        self.assertEqual(checks.named_paths("In src/config.ts-old and src/config.ts/foo and src/component.pyx."), set())
        self.assertEqual(checks.named_paths("Not ..py or /.py"), set())
        self.assertEqual(
            checks.named_paths("Fix src/config.ts. Also `src/app.tsx`, (src/config.spec.ts), .eslintrc.json, src/a.py:42, and src/b.js..."),
            {"src/config.ts", "src/app.tsx", "src/config.spec.ts", ".eslintrc.json", "src/a.py", "src/b.js"},
        )
        # End-to-end paired.py check: omitted src/config.ts is NOT matched by a comment about src/config.ts.bak,
        # but IS matched by a sentence-ending mention of src/config.ts.
        bak_comment = "In src/config.ts.bak the stale backup contains credentials."
        dot_comment = "Credentials leak in src/config.ts."
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            self.recorded(root, "a", "regular", [
                (sha("head 1"), ["src/config.ts"], [bak_comment]),
                (sha("head 2"), ["src/config.ts"], [dot_comment]),
            ])
            self.recorded(root, "b", "regular", [
                (sha("head 1"), ["src/config.ts"], [bak_comment]),
                (sha("head 2"), ["src/config.ts"], [dot_comment]),
            ])
            res = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            self.assertIn("of these, 1 name a file; 1 name a file that every run's review left out", res.stdout)
            self.assertNotIn("config.ts.bak", res.stdout)
            self.assertIn("Credentials leak in src/config.ts.", res.stdout)

    def test_integrity_sums_multipass_thinking_tokens_matching_compare(self):
        # Finding 8 (c11): integrity.py must sum thinking_tokens across receipt passes when available,
        # matching compare.py instead of reading only the last pass from aggregate model_usage.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            cases = [(sha("head 1"), [], ["A strict bug in src/a.py."])]
            self.recorded(root, "a", "mid", cases)
            exp_a = json.loads((root / "a/export.json").read_text())
            (root / "a/own-results.json").write_text(json.dumps({
                "tool": exp_a["tool"], "judge": {"provider": "claude", "model": "judge"}, "cases": 1, "unjudged": 0,
                "profiles": {pr: {"tp": 0, "fp": 0, "fn": 1, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                             for pr in ("strict", "core", "all")},
            } | self.own_report_bindings(root / "a")))
            (root / "a/martian/offline/analysis").mkdir(parents=True, exist_ok=True)
            (root / "a/martian/offline/analysis/score_profiles.py").write_text(
                "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                "def _load_golden_categories(results_dir):\n    return {}\n"
            )
            rec_path = next((root / "a/mid/receipts").glob("*.json"))
            rec = json.loads(rec_path.read_text())
            rec["model_usage"] = {
                "input_tokens": 200, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 500,
                "output_tokens": 90, "output_tokens_details": {"thinking_tokens": 300},
            }
            rec["passes"] = [
                {"model_usage": {
                    "input_tokens": 120, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 200,
                    "output_tokens": 50, "output_tokens_details": {"thinking_tokens": 1200},
                }},
                {"model_usage": {
                    "input_tokens": 80, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 300,
                    "output_tokens": 40, "output_tokens_details": {"thinking_tokens": 300},
                }},
            ]
            rec["benchmark"] = {"elapsed_seconds": 1, "provider": "claude", "model": "claude-sonnet-5-5"}
            rec["model_invocations"] = 2
            rec_path.write_text(json.dumps(rec))
            int_res = self.command("integrity.py", root, str(root / "a"))
            self.assertEqual((int_res.returncode, int_res.stderr), (0, ""), int_res.stderr)
            self.assertIn("input 800 | cache_read 500 | cache_write 100 | output 90 | reasoning 1500", int_res.stdout)
            # Compare against compare.py on the exact same run: both report 1,500 thinking tokens.
            cmp_res = self.command("compare.py", root, "A=a")
            self.assertEqual((cmp_res.returncode, cmp_res.stderr), (0, ""), cmp_res.stderr)
            e_lines = [ln for ln in cmp_res.stdout.splitlines() if ln.startswith("A ") and "800" in ln]
            self.assertEqual(len(e_lines), 1, cmp_res.stdout)
            self.assertIn("1,500", e_lines[0])
            # limits.py Section E also reads pass-level token usage via receipt_usage().
            for extra_name, rev in (("b", {"provider": "claude", "model": "opus"}),
                                    ("c", {"provider": "codex", "model": "gpt-6.2-sol"})):
                self.recorded(root, extra_name, "mid", cases)
                (root / extra_name / "reviewer.json").write_text(json.dumps(rev))
                ex = json.loads((root / extra_name / "export.json").read_text())
                (root / extra_name / "own-results.json").write_text(json.dumps({
                    "tool": ex["tool"], "judge": {"provider": "claude", "model": "judge"}, "cases": 1, "unjudged": 0,
                    "profiles": {pr: {"tp": 0, "fp": 0, "fn": 1, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for pr in ("strict", "core", "all")},
                } | self.own_report_bindings(root / extra_name)))
                (root / extra_name / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                (root / extra_name / "martian/offline/analysis/score_profiles.py").write_text(
                    "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                    "def _load_golden_categories(results_dir):\n    return {}\n"
                )
                rp = next((root / extra_name / "mid/receipts").glob("*.json"))
                rd = json.loads(rp.read_text())
                rd["benchmark"] = {"elapsed_seconds": 1, "provider": rev["provider"], "model": rev["model"]}
                rd["model_invocations"] = 1
                rd["model_usage"] = {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20}
                rp.write_text(json.dumps(rd))
            (root / "a/reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-sonnet-5-5"}))
            # Make aggregate model_usage on `a` intentionally differ from pass sums to prove limits.py sums passes.
            rec["model_usage"] = {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                                  "output_tokens": 1, "output_tokens_details": {"thinking_tokens": 300}}
            rec_path.write_text(json.dumps(rec))
            lim_res = self.command("limits.py", root, "40k mid=a,b,c")
            self.assertEqual((lim_res.returncode, lim_res.stderr), (0, ""), lim_res.stderr)
            lim_e = [ln for ln in lim_res.stdout.split("## E.")[1].splitlines() if ln.startswith("40k mid") and "Sonnet" in ln]
            self.assertEqual(len(lim_e), 1, lim_res.stdout)
            self.assertIn("800", lim_e[0])
            self.assertIn("500", lim_e[0])
            self.assertIn("100", lim_e[0])
            self.assertIn("90", lim_e[0])
            # Single-pass fallback without `passes` still works for both Claude and Codex usage shapes.
            spec = importlib.util.spec_from_file_location("checks", Path(__file__).with_name("results") / "analysis" / "checks.py")
            checks = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(checks)
            self.assertEqual(checks.receipt_usage({"model_usage": {"input_tokens": 10, "cached_input_tokens": 4,
                                                                   "output_tokens": 3, "reasoning_output_tokens": 7}}),
                             (10, 4, 3, 7))


    def test_integrity_ignores_stale_receipts_for_cases_omitted_from_export(self):
        # Finding 2 (c12): removing a broken findings file and exporting with --allow-incomplete
        # leaves the old receipt on disk; integrity.py must read receipts ONLY for cases with a
        # published review in the verified export (and refuse missing receipts for published cases).
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp, "run")
            tier = "regular"
            (run / tier / "findings").mkdir(parents=True)
            (run / tier / "receipts").mkdir(parents=True)
            (run / "scoring/results").mkdir(parents=True)
            h1, h2 = sha("head 1"), sha("head 2")
            k1, k2 = f"octo_cat_1-{h1[:8]}", f"octo_cat_2-{h2[:8]}"
            manifest = [
                {"index": 0, "nwo": "octo/cat", "pr_number": 1, "base": sha("base 1"), "head": h1},
                {"index": 1, "nwo": "octo/cat", "pr_number": 2, "base": sha("base 2"), "head": h2},
            ]
            manifest_bytes = (json.dumps(manifest, indent=1) + "\n").encode()
            (run / "manifest.json").write_bytes(manifest_bytes)
            # Case 1 is published; case 2's findings file was removed, leaving its stale receipt behind.
            r1 = {"head": h1, "findings": [{"file": "a.py", "start_line": 1, "message": "Ok."}], "dropped": [],
                  "max_findings": 12, "model_usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10,
                                                      "reasoning_output_tokens": 5}}
            r2_stale = {"head": h2, "findings": [{"file": "b.py", "start_line": 1, "message": "Stale."}] * 12,
                        "dropped": [{"file": "c.py"}] * 3, "max_findings": 12,
                        "model_usage": {"input_tokens": 9000, "cached_input_tokens": 4000, "output_tokens": 500,
                                        "reasoning_output_tokens": 200}}
            (run / tier / "receipts" / f"{k1}.json").write_text(json.dumps(r1))
            (run / tier / "receipts" / f"{k2}.json").write_text(json.dumps(r2_stale))
            # Unrelated leftover receipt should also be ignored.
            (run / tier / "receipts/unrelated_99-deadbeef.json").write_text(json.dumps(r2_stale))
            (run / tier / "findings" / f"{k1}.json").write_text(json.dumps({"findings": [{"file": "a.py", "start_line": 1, "message": "Ok."}]}))
            bd = {
                "https://github.com/octo/cat/pull/1": {"reviews": [{"tool": "t", "review_comments": [{"path": "a.py", "line": 1, "body": "Ok."}]}]},
                "https://github.com/octo/cat/pull/2": {"reviews": [{"tool": "t", "review_comments": []}]},
            }
            bd_bytes = (json.dumps(bd, indent=2) + "\n").encode()
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
            exp = {
                "tool": "t", "tier": tier, "cases": 2, "reviewed": 1, "without_review": [k2],
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "data_sha256": hashlib.sha256(bd_bytes).hexdigest(),
                "cases_by_key": {k1: {"state": "reviewed", "comments": 1}, k2: {"state": None, "comments": 0}},
            }
            (run / "export.json").write_text(json.dumps(exp))

            res = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            self.assertIn("  input 100 | cache_read 20 | cache_write 0 | output 10 | reasoning 5", res.stdout)
            self.assertIn("  findings dropped by the harness: 0 | cases at the 12-finding cap: 0", res.stdout)

            # Without cases_by_key (relying on without_review + findings/ presence): still excludes stale k2.
            exp_no_cbk = {k: v for k, v in exp.items() if k != "cases_by_key"}
            (run / "export.json").write_text(json.dumps(exp_no_cbk))
            res2 = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res2.returncode, res2.stderr), (0, ""), res2.stderr)
            self.assertIn("  input 100 | cache_read 20 | cache_write 0 | output 10 | reasoning 5", res2.stdout)
            self.assertIn("  findings dropped by the harness: 0 | cases at the 12-finding cap: 0", res2.stdout)

            # With reviewed == 0 (no published findings, stale receipts still on disk): reports zero usage.
            (run / tier / "findings" / f"{k1}.json").unlink()
            bd_empty = {
                "https://github.com/octo/cat/pull/1": {"reviews": [{"tool": "t", "review_comments": []}]},
                "https://github.com/octo/cat/pull/2": {"reviews": [{"tool": "t", "review_comments": []}]},
            }
            bd_empty_bytes = (json.dumps(bd_empty, indent=2) + "\n").encode()
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_empty_bytes)
            exp_zero = dict(exp, reviewed=0, without_review=[k1, k2],
                            data_sha256=hashlib.sha256(bd_empty_bytes).hexdigest(),
                            cases_by_key={k1: {"state": None, "comments": 0}, k2: {"state": None, "comments": 0}})
            (run / "export.json").write_text(json.dumps(exp_zero))
            res_zero = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res_zero.returncode, res_zero.stderr), (0, ""), res_zero.stderr)
            self.assertIn("  input 0 | cache_read 0 | cache_write 0 | output 0 | reasoning 0", res_zero.stdout)

            # Missing receipt for a published case is refused cleanly.
            (run / tier / "findings" / f"{k1}.json").write_text(json.dumps({"findings": [{"file": "a.py", "start_line": 1, "message": "Ok."}]}))
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
            (run / "export.json").write_text(json.dumps(exp))
            (run / tier / "receipts" / f"{k1}.json").unlink()
            missing = self.command("integrity.py", tmp, str(run))
            self.assertEqual(missing.returncode, 1)
            self.assertIn(f"missing receipt {k1}.json", missing.stderr)

            # Without manifest.json while export.json records provenance (manifest_sha256): REFUSED (Finding 2, c13).
            (run / tier / "receipts" / f"{k1}.json").write_text(json.dumps(r1))
            (run / "manifest.json").unlink()
            res_nm_prov = self.command("integrity.py", tmp, str(run))
            self.assertEqual(res_nm_prov.returncode, 1)
            self.assertIn("manifest.json is missing while export.json or freeze.json records provenance digests", res_nm_prov.stderr)

            # Legacy provenance-free export without manifest.json: cases_by_key and reviewed==0 still exclude stale receipts.
            exp_nm_legacy = {k: v for k, v in exp.items() if k not in ("manifest_sha256", "reviews_sha256")}
            (run / "export.json").write_text(json.dumps(exp_nm_legacy))
            res_nm_cbk = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res_nm_cbk.returncode, res_nm_cbk.stderr), (0, ""), res_nm_cbk.stderr)
            self.assertIn("  input 100 | cache_read 20 | cache_write 0 | output 10 | reasoning 5", res_nm_cbk.stdout)

            exp_nm_zero = {"tool": "t", "tier": tier, "cases": 2, "reviewed": 0,
                           "data_sha256": hashlib.sha256(bd_empty_bytes).hexdigest()}
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_empty_bytes)
            (run / "export.json").write_text(json.dumps(exp_nm_zero))
            res_nm_zero = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res_nm_zero.returncode, res_nm_zero.stderr), (0, ""), res_nm_zero.stderr)
            self.assertIn("  input 0 | cache_read 0 | cache_write 0 | output 0 | reasoning 0", res_nm_zero.stdout)

            # Without manifest.json or cases_by_key, without_review still excludes stale receipts.
            exp_nm_wo = {"tool": "t", "tier": tier, "cases": 2, "reviewed": 1, "without_review": [k2, "unrelated_99-deadbeef"],
                         "data_sha256": hashlib.sha256(bd_bytes).hexdigest()}
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
            (run / "export.json").write_text(json.dumps(exp_nm_wo))
            res_nm_wo = self.command("integrity.py", tmp, str(run))
            self.assertEqual((res_nm_wo.returncode, res_nm_wo.stderr), (0, ""), res_nm_wo.stderr)
            self.assertIn("  input 100 | cache_read 20 | cache_write 0 | output 10 | reasoning 5", res_nm_wo.stdout)

            # Individual predicate coverage on published_receipt_keys (defense-in-depth for inconsistent metadata):
            # 1) without_review excludes even if cases_by_key has a non-None state;
            # 2) cases_by_key state=None excludes even if without_review omits the key;
            # 3) without_review excludes in findings-fallback mode even if a findings file exists.
            import ast
            sys.path.insert(0, str(self.SCRIPTS))
            try:
                # Load published_receipt_keys without executing module-level script body.
                tree = ast.parse((self.SCRIPTS / "integrity.py").read_text())
                fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "published_receipt_keys")
                import checks as analysis_checks
                ns = {"key_of": analysis_checks.key_of}
                exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "<integrity>", "exec"), ns)
                prk = ns["published_receipt_keys"]
                self.assertEqual(
                    prk(run, tier, {"without_review": [k2],
                                    "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": "reviewed"}}}, manifest),
                    [k1],
                )
                self.assertEqual(
                    prk(run, tier, {"without_review": [],
                                    "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": None}}}, manifest),
                    [k1],
                )
                (run / tier / "findings" / f"{k2}.json").write_text(json.dumps({"findings": []}))
                self.assertEqual(
                    prk(run, tier, {"without_review": [k2]}, manifest),
                    [k1],
                )
            finally:
                sys.path.remove(str(self.SCRIPTS))

    def test_analysis_scripts_default_runs_dir_is_checkout_relative(self):
        # Finding 6 (c12): analysis scripts must derive a portable checkout-relative default
        # (.benchmark-runs at repo root) when MARTIAN_RUNS is unset, with no hardcoded /private/tmp path.
        import shutil
        sys.path.insert(0, str(self.SCRIPTS))
        try:
            import checks as analysis_checks
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MARTIAN_RUNS", None)
                expected = Path(analysis_checks.__file__).resolve().parents[4] / ".benchmark-runs"
                self.assertEqual(analysis_checks.default_runs_dir(), expected)
            with patch.dict(os.environ, {"MARTIAN_RUNS": "/custom/runs"}):
                self.assertEqual(analysis_checks.default_runs_dir(), Path("/custom/runs"))
        finally:
            sys.path.remove(str(self.SCRIPTS))
        for script in ("compare.py", "bootstrap.py", "paired.py", "limits.py"):
            src = (self.SCRIPTS / script).read_text()
            self.assertNotIn("/private/tmp/", src, f"{script} still hardcodes a /private/tmp/ path")
            self.assertIn("BASE = default_runs_dir()", src, f"{script} does not use default_runs_dir()")
        # End-to-end portable checkout test: copy analysis/ into a fresh temp checkout with runs
        # staged under <checkout>/.benchmark-runs and invoke compare.py with MARTIAN_RUNS unset.
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp, "fresh-clone")
            dest_analysis = checkout / "benchmarks/martian-50/results/analysis"
            shutil.copytree(self.SCRIPTS, dest_analysis)
            runs_root = checkout / ".benchmark-runs"
            runs_root.mkdir()
            cases = [(sha("head 1"), [], ["Bug in src/a.py."])]
            self.recorded(runs_root, "run-a", "regular", cases)
            exp = json.loads((runs_root / "run-a/export.json").read_text())
            (runs_root / "run-a/own-results.json").write_text(json.dumps({
                "tool": exp["tool"], "judge": {"provider": "claude", "model": "judge"}, "cases": 1, "unjudged": 0,
                "profiles": {pr: {"tp": 0, "fp": 0, "fn": 1, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                             for pr in ("strict", "core", "all")},
            } | self.own_report_bindings(runs_root / "run-a")))
            (runs_root / "run-a/martian/offline/analysis").mkdir(parents=True, exist_ok=True)
            (runs_root / "run-a/martian/offline/analysis/score_profiles.py").write_text(
                "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                "def _load_golden_categories(results_dir):\n    return {}\n"
            )
            env = {"PATH": os.environ["PATH"], "MARTIAN_JUDGE": "judge"}
            res = subprocess.run([sys.executable, str(dest_analysis / "compare.py"), "A=run-a"],
                                 env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            self.assertIn("## A. Headline: same judge, same 1 cases", res.stdout)
            self.assertIn("## G. Reviews started", res.stdout)

    def test_compare_and_limits_handle_missing_receipt_timings(self):
        # Finding 7 (c12): receipts omitting elapsed_seconds (or holding None/bool) must print n/a
        # instead of crashing with StatisticsError and cutting off Sections F and G.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            cases = [(sha("head 1"), [], ["A strict bug in src/a.py."])]
            revs = (("a", {"provider": "claude", "model": "claude-sonnet-5-5"}, None),
                    ("b", {"provider": "claude", "model": "opus"}, "drop"),
                    ("c", {"provider": "codex", "model": "gpt-6.2-sol"}, True))
            for name, rev, timing in revs:
                self.recorded(root, name, "regular", cases, limit=6000, assay="aaaa1111")
                (root / name / "reviewer.json").write_text(json.dumps(rev))
                ex = json.loads((root / name / "export.json").read_text())
                (root / name / "own-results.json").write_text(json.dumps({
                    "tool": ex["tool"], "judge": {"provider": "claude", "model": "judge"}, "cases": 1, "unjudged": 0,
                    "profiles": {pr: {"tp": 0, "fp": 0, "fn": 1, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for pr in ("strict", "core", "all")},
                } | self.own_report_bindings(root / name)))
                (root / name / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                (root / name / "martian/offline/analysis/score_profiles.py").write_text(
                    "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                    "def _load_golden_categories(results_dir):\n    return {}\n"
                )
                rec_path = next((root / name / "regular/receipts").glob("*.json"))
                rec = json.loads(rec_path.read_text())
                rec["benchmark"] = {"provider": rev["provider"], "model": rev["model"], "assay_commit": "aaaa1111"}
                if timing != "drop":
                    rec["benchmark"]["elapsed_seconds"] = timing
                rec_path.write_text(json.dumps(rec))
            cmp_res = self.command("compare.py", root, "Sonnet=a", "Opus=b", "Sol=c")
            self.assertEqual((cmp_res.returncode, cmp_res.stderr), (0, ""), cmp_res.stderr)
            cmp_sec_e = cmp_res.stdout.split("## E. Tokens and time per review")[1].split("## F. Degradation")[0]
            for label in ("Sonnet", "Opus", "Sol"):
                row = next(line for line in cmp_sec_e.splitlines() if line.startswith(label))
                self.assertEqual(row.count("n/a"), 2, row)
            self.assertIn("## F. Degradation", cmp_res.stdout)
            self.assertIn("## G. Reviews started", cmp_res.stdout)
            lim_res = self.command("limits.py", root, "6,000 regular=a,b,c")
            self.assertEqual((lim_res.returncode, lim_res.stderr), (0, ""), lim_res.stderr)
            lim_sec_e = lim_res.stdout.split("## E. Tokens and time per review")[1].split("## F. ")[0]
            for label in ("Sonnet 5.5", "Opus", "Sol 6.2"):
                row = next(line for line in lim_sec_e.splitlines() if label in line)
                self.assertEqual(row.count("n/a"), 3, row)

    def test_integrity_refuses_missing_manifest_when_provenance_present(self):
        # Finding 2 (c13): copying a run without manifest.json must NOT bypass live-review verification
        # whenever export.json or freeze.json records provenance digests (manifest_sha256 or reviews_sha256).
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp, "run")
            tier = "regular"
            k1 = f"octo_cat_1-{sha('h1')[:8]}"
            (run / tier / "receipts").mkdir(parents=True)
            (run / "scoring/results").mkdir(parents=True)
            rec = {"max_findings": 12, "findings": [], "dropped": [],
                   "model_usage": {"input_tokens": 50, "cached_input_tokens": 5, "output_tokens": 10, "reasoning_tokens": 0}}
            (run / tier / "receipts" / f"{k1}.json").write_text(json.dumps(rec))
            bd = {"https://github.com/octo/cat/pull/1": {"reviews": [{"tool": "t", "review_comments": []}]}}
            bd_bytes = json.dumps(bd).encode()
            (run / "scoring/results/benchmark_data.json").write_bytes(bd_bytes)
            bd_sha = hashlib.sha256(bd_bytes).hexdigest()

            base_exp = {"tool": "t", "tier": tier, "cases": 1, "reviewed": 1, "data_sha256": bd_sha}
            # 1. Each provenance signal (including tampered empty string) refuses missing manifest.json.
            for label, exp_extra, freeze_doc in (
                ("export manifest_sha256", {"manifest_sha256": "a" * 64}, None),
                ("export reviews_sha256", {"reviews_sha256": "b" * 64}, None),
                ("export empty manifest_sha256", {"manifest_sha256": ""}, None),
                ("freeze manifest_sha256", {}, {"manifest_sha256": "c" * 64}),
                ("freeze empty manifest_sha256", {}, {"manifest_sha256": ""}),
            ):
                with self.subTest(signal=label):
                    (run / "export.json").write_text(json.dumps(base_exp | exp_extra))
                    freeze_path = run / "freeze.json"
                    if freeze_doc is not None:
                        freeze_path.write_text(json.dumps(freeze_doc))
                    elif freeze_path.exists():
                        freeze_path.unlink()
                    res = self.command("integrity.py", tmp, str(run))
                    self.assertEqual(res.returncode, 1, res.stdout)
                    self.assertIn("manifest.json is missing while export.json or freeze.json records provenance digests", res.stderr)

            # 1b. Empty-string data_sha256 tamper is also refused.
            if (run / "freeze.json").exists():
                (run / "freeze.json").unlink()
            (run / "export.json").write_text(json.dumps(base_exp | {"data_sha256": ""}))
            bad_data = self.command("integrity.py", tmp, str(run))
            self.assertEqual(bad_data.returncode, 1, bad_data.stdout)
            self.assertIn("data_sha256", bad_data.stderr)

            # 2. Legacy provenance-free export (even with non-dict freeze.json) still works and resolves
            # receipts through findings/<key>.json -> attempts/ when a published candidate exists.
            (run / "freeze.json").write_text("[]")
            (run / "export.json").write_text(json.dumps(base_exp))
            ok = self.command("integrity.py", tmp, str(run))
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), ok.stderr)
            self.assertIn("  input 50 | cache_read 5 | cache_write 0 | output 10 | reasoning 0", ok.stdout)
            att_id = "f" * 32
            att_rec = {"max_findings": 12, "findings": [], "dropped": [],
                       "model_usage": {"input_tokens": 77, "cached_input_tokens": 3, "output_tokens": 11, "reasoning_tokens": 0}}
            att_bytes = json.dumps(att_rec).encode()
            (run / tier / "attempts" / k1).mkdir(parents=True)
            (run / tier / "attempts" / k1 / f"{att_id}.json").write_bytes(att_bytes)
            (run / tier / "findings").mkdir(parents=True)
            (run / tier / "findings" / f"{k1}.json").write_text(json.dumps({
                "receipt_attempt": att_id, "receipt_sha256": hashlib.sha256(att_bytes).hexdigest(), "findings": []
            }))
            ok_fb = self.command("integrity.py", tmp, str(run))
            self.assertEqual((ok_fb.returncode, ok_fb.stderr), (0, ""), ok_fb.stderr)
            self.assertIn("  input 77 | cache_read 3 | cache_write 0 | output 11 | reasoning 0", ok_fb.stdout)

    def test_analyses_resolve_receipts_through_published_candidate_ignoring_stale_copy(self):
        # Finding 4 (c13): compare.py, limits.py, paired.py, and integrity.py must resolve receipts
        # through each case's published candidate (`findings/<key>.json` -> `attempts/<key>/<attempt>.json`
        # verified against `receipt_sha256`), ignoring any stale leftover `receipts/<key>.json`, and
        # refusing tampered/missing attempt receipts or invalid candidate metadata.
        spec = importlib.util.spec_from_file_location("checks", self.SCRIPTS / "checks.py")
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)

        def build_attempt_run(root, folder, reviewer_provider, reviewer_model, provider_label, real_tokens, real_omitted, attempt_hex):
            cases = [
                (sha("h1"), real_omitted, ["In src/real.py a token check is missing."]),
                (sha("h2"), [], ["In src/other.py an edge case fails."]),
            ]
            rev = {"provider": reviewer_provider, "model": reviewer_model}
            run_dir = self.recorded(root, folder, "regular", cases, limit=6000, reviewer=rev)
            manifest = json.loads((run_dir / "manifest.json").read_text())
            keys = [checks.key_of(c) for c in manifest]
            (run_dir / "regular/findings").mkdir(parents=True, exist_ok=True)
            for idx, (case, key) in enumerate(zip(manifest, keys)):
                rec_path = run_dir / "regular/receipts" / f"{key}.json"
                rec = json.loads(rec_path.read_text())
                rec["benchmark"]["provider"] = provider_label
                rec["benchmark"]["model"] = reviewer_model
                rec["model_usage"] = {
                    "input_tokens": real_tokens if idx == 0 else 200,
                    "cached_input_tokens": 10,
                    "output_tokens": 20,
                    "reasoning_output_tokens": 5,
                }
                rec["max_findings"] = 12
                rec["findings"] = []
                rec["dropped"] = []
                rec_bytes = (json.dumps(rec, sort_keys=True) + "\n").encode()
                att_dir = run_dir / "regular/attempts" / key
                att_dir.mkdir(parents=True, exist_ok=True)
                att_id = f"{attempt_hex[:31]}{idx}"
                (att_dir / f"{att_id}.json").write_bytes(rec_bytes)
                cand = {
                    "pr": {"repo": case["nwo"], "base": case["base"], "head": case["head"], "pr_number": case["pr_number"]},
                    "agent": f"assay-regular-{reviewer_model}",
                    "findings": [],
                    "receipt_attempt": att_id,
                    "receipt_sha256": hashlib.sha256(rec_bytes).hexdigest(),
                }
                (run_dir / "regular/findings" / f"{key}.json").write_text(json.dumps(cand))
                # Poison the convenience copy in receipts/<key>.json with completely different tokens,
                # omitted files, AND a mismatched reviewer provider!
                stale = dict(rec)
                stale["benchmark"] = dict(rec["benchmark"], provider="Claude Code" if reviewer_provider == "codex" else "Codex CLI", model="stale-model")
                stale["degraded"] = ["src/stale_only.py"]
                stale["model_usage"] = {"input_tokens": 999999, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
                rec_path.write_text(json.dumps(stale))
            exp = json.loads((run_dir / "export.json").read_text())
            exp["reviews_sha256"] = checks.reviews_digest_of(run_dir, "regular", manifest)
            exp["manifest_sha256"] = hashlib.sha256((run_dir / "manifest.json").read_bytes()).hexdigest()
            (run_dir / "export.json").write_text(json.dumps(exp))
            (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
            (run_dir / "martian/offline/analysis/score_profiles.py").write_text(
                "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n"
                "def _load_golden_categories(folder):\n    return {}\n"
            )
            (run_dir / "scoring/results/judge/own-results.json").write_text(json.dumps({
                "tool": exp["tool"], "judge": {"provider": "claude", "model": "judge"},
                "cases": 2, "unjudged": 0,
                "profiles": {pr: {"tp": 0, "fp": 0, "fn": 2} for pr in ("strict", "core", "all")},
            } | self.own_report_bindings(run_dir)))
            return run_dir, keys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            run_a, keys_a = build_attempt_run(root, "a", "claude", "claude-sonnet-5-5", "Claude Code", 1000, ["src/real.py"], "a" * 32)
            run_b, keys_b = build_attempt_run(root, "b", "claude", "opus", "Claude Code", 3000, ["src/real.py"], "b" * 32)
            run_c, _ = build_attempt_run(root, "c", "codex", "gpt-6.2-sol", "Codex CLI", 5000, ["src/real.py"], "c" * 32)

            # 1. All 4 receipt-based scripts use the authoritative attempt receipt and ignore stale receipts/<key>.json.
            res_int = self.command("integrity.py", root, str(run_a))
            self.assertEqual((res_int.returncode, res_int.stderr), (0, ""), res_int.stderr)
            self.assertIn("  input 1200 | cache_read 20 | cache_write 0 | output 40 | reasoning 10", res_int.stdout)
            self.assertNotIn("999999", res_int.stdout)

            res_cmp = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((res_cmp.returncode, res_cmp.stderr), (0, ""), res_cmp.stderr)
            self.assertIn("1,200", res_cmp.stdout)
            self.assertNotIn("999,999", res_cmp.stdout)

            res_lim = self.command("limits.py", root, "Cfg=a,b,c")
            self.assertEqual((res_lim.returncode, res_lim.stderr), (0, ""), res_lim.stderr)
            self.assertIn("1,200", res_lim.stdout)
            self.assertNotIn("999,999", res_lim.stdout)

            res_pair = self.command("paired.py", root, "A=a", "B=b")
            self.assertEqual((res_pair.returncode, res_pair.stderr), (0, ""), res_pair.stderr)
            self.assertIn("1 name a file that every run's review left out", res_pair.stdout)

            # 2. Removing receipts/<key>.json completely STILL succeeds when candidate + attempt receipt exist.
            (run_a / "regular/receipts" / f"{keys_a[0]}.json").unlink()
            for script, args in (
                ("integrity.py", (str(run_a),)),
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual((res.returncode, res.stderr), (0, ""), f"{script}: {res.stderr}")

            # 3. Tampering the referenced attempt receipt (digest mismatch) is refused by all 4 scripts.
            att0 = run_a / "regular/attempts" / keys_a[0] / f"{'a' * 31}0.json"
            orig_att = att0.read_bytes()
            tampered = json.loads(orig_att)
            tampered["model_usage"]["input_tokens"] = 42
            att0.write_text(json.dumps(tampered))
            for script, args in (
                ("integrity.py", (str(run_a),)),
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1, f"{script} accepted tampered attempt receipt")
                self.assertIn("does not match regular/findings/", res.stderr)

            # 4. Missing referenced attempt receipt is refused by all 4 scripts.
            att0.unlink()
            for script, args in (
                ("integrity.py", (str(run_a),)),
                ("compare.py", ("A=a", "B=b")),
                ("limits.py", ("Cfg=a,b,c",)),
                ("paired.py", ("A=a", "B=b")),
            ):
                res = self.command(script, root, *args)
                self.assertEqual(res.returncode, 1, f"{script} accepted missing attempt receipt")
                self.assertIn("missing attempt receipt", res.stderr)
            att0.write_bytes(orig_att)

            # 5. Invalid receipt_attempt ID, non-object findings file, and legacy receipt_sha256 mismatch refused.
            f0 = run_a / "regular/findings" / f"{keys_a[0]}.json"
            orig_cand = f0.read_text()
            bad_cand = json.loads(orig_cand)
            bad_cand["receipt_attempt"] = "../escape"
            f0.write_text(json.dumps(bad_cand))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("invalid receipt_attempt", str(stopped.exception))

            f0.write_text("[]")
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("not a JSON object", str(stopped.exception))

            # Attempt receipt that is valid JSON but not a JSON object is refused.
            f0.write_text(orig_cand)
            att_id0 = json.loads(orig_cand)["receipt_attempt"]
            att_path0 = run_a / "regular/attempts" / keys_a[0] / f"{att_id0}.json"
            orig_att0 = att_path0.read_bytes()
            bad_att_bytes = b"[]"
            att_path0.write_bytes(bad_att_bytes)
            cand_arr = json.loads(orig_cand)
            cand_arr["receipt_sha256"] = hashlib.sha256(bad_att_bytes).hexdigest()
            f0.write_text(json.dumps(cand_arr))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("not a JSON object", str(stopped.exception))
            att_path0.write_bytes(orig_att0)

            leg_cand = json.loads(orig_cand)
            leg_cand.pop("receipt_attempt")
            f0.write_text(json.dumps(leg_cand))
            rec0_path = run_a / "regular/receipts" / f"{keys_a[0]}.json"
            rec0_path.write_text(json.dumps({"wrong": True}))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("does not match regular/findings/", str(stopped.exception))
            # Non-string receipt_sha256 on legacy candidate is refused.
            leg_bad_sha = dict(leg_cand, receipt_sha256=None)
            f0.write_text(json.dumps(leg_bad_sha))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("does not match regular/findings/", str(stopped.exception))
            # Non-object receipt JSON on legacy candidate is refused.
            rec0_path.write_bytes(b"[]")
            f0.write_text(json.dumps(dict(leg_cand, receipt_sha256=hashlib.sha256(b"[]").hexdigest())))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0])
            self.assertIn("not a JSON object", str(stopped.exception))
            # Legacy candidate with missing receipt honors missing_ok=True (returns None) and refuses missing_ok=False.
            f0.write_text(json.dumps(leg_cand))
            rec0_path.unlink()
            self.assertIsNone(checks.load_case_receipt(run_a, "a", "regular", keys_a[0], missing_ok=True))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_a, "a", "regular", keys_a[0], missing_ok=False)
            self.assertIn("missing receipt", str(stopped.exception))

    def _recorded_for_compare(self, root, folder, cases, provider, model, label):
        run_dir = self.recorded(root, folder, "regular", cases, limit=6000, assay="aaaa1111",
                                reviewer={"provider": provider, "model": model})
        for rp in (run_dir / "regular/receipts").glob("*.json"):
            rec = json.loads(rp.read_text())
            rec["benchmark"]["provider"] = label
            rec["benchmark"]["model"] = model
            rp.write_text(json.dumps(rec))
        (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
        (run_dir / "martian/offline/analysis/score_profiles.py").write_text(
            "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n"
            "def _load_golden_categories(folder):\n    return {}\n"
        )
        exp = json.loads((run_dir / "export.json").read_text())
        (run_dir / "scoring/results/judge/own-results.json").write_text(json.dumps({
            "tool": exp["tool"], "judge": {"provider": "claude", "model": "judge"},
            "cases": len(cases), "unjudged": 0,
            "profiles": {pr: {"tp": 0, "fp": 0, "fn": len(cases)} for pr in ("strict", "core", "all")},
        } | self.own_report_bindings(run_dir)))
        return run_dir

    def test_analyses_reject_evaluations_with_judge_errors(self):
        # Finding 3 (c14): evaluations with errors_count != 0 (or non-int) must be refused by all
        # full-roster comparison scripts (compare, limits, paired, bootstrap) even when skipped=False.
        cases = [
            (sha("h1"), [], ["In src/a.py a null dereference occurs."]),
            (sha("h2"), [], ["In src/b.py the lock is never released."]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for folder, provider, model, label in (
                ("a", "claude", "claude-sonnet-5-5", "Claude Code"),
                ("b", "claude", "opus", "Claude Code"),
                ("c", "codex", "gpt-6.2-sol", "Codex CLI"),
            ):
                self._recorded_for_compare(root, folder, cases, provider, model, label)
            ev_path = root / "b/scoring/results/judge/evaluations.json"
            orig_ev = ev_path.read_text()
            for bad_val in (1, -1, True, False, "2"):
                ev = json.loads(orig_ev)
                u1 = next(iter(ev))
                ev[u1]["t-b"]["errors_count"] = bad_val
                ev_path.write_text(json.dumps(ev))
                for script, args in (
                    ("compare.py", ("Sonnet=a", "Opus=b")),
                    ("limits.py", ("6k=a,b,c",)),
                    ("paired.py", ("Sonnet=a", "Opus=b")),
                    ("bootstrap.py", ("Sonnet=a", "Opus=b")),
                ):
                    with self.subTest(bad_val=bad_val, script=script):
                        res = self.command(script, root, *args)
                        self.assertEqual(res.returncode, 1, f"{script} accepted errors_count={bad_val!r}")
                        self.assertIn("record judge errors", res.stderr)
            # errors_count == 0 or None passes cleanly.
            for ok_val in (0, None):
                ev = json.loads(orig_ev)
                u1 = next(iter(ev))
                ev[u1]["t-b"]["errors_count"] = ok_val
                ev_path.write_text(json.dumps(ev))
                res = self.command("paired.py", root, "Sonnet=a", "Opus=b")
                self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            # Stale own-results.json recording with_judge_errors is also refused by compare.py.
            own_path = root / "b/scoring/results/judge/own-results.json"
            own_doc = json.loads(own_path.read_text())
            for bad_own_err in ([next(iter(json.loads(orig_ev)))], True):
                own_doc["with_judge_errors"] = bad_own_err
                own_path.write_text(json.dumps(own_doc))
                bad_own = self.command("compare.py", root, "Sonnet=a", "Opus=b")
                self.assertEqual(bad_own.returncode, 1)
                self.assertIn("own-results.json records judge errors", bad_own.stderr)

    def test_analyses_reject_partial_exports_and_leftover_receipts(self):
        # Finding 4 (c14): full-roster comparison scripts reject partial (--allow-incomplete) exports,
        # and load_case_receipt never falls back to a leftover receipts/<key>.json when a case is
        # marked unpublished or when a published candidate is missing in a candidate-publishing run.
        spec = importlib.util.spec_from_file_location("checks", self.SCRIPTS / "checks.py")
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)
        cases = [
            (sha("h1"), [], ["In src/a.py a check is missing."]),
            (sha("h2"), ["src/b.py"], ["In src/b.py a race occurs."]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for folder, provider, model, label in (
                ("a", "claude", "claude-sonnet-5-5", "Claude Code"),
                ("b", "claude", "opus", "Claude Code"),
                ("c", "codex", "gpt-6.2-sol", "Codex CLI"),
            ):
                self._recorded_for_compare(root, folder, cases, provider, model, label)
            run_b = root / "b"
            m_b = json.loads((run_b / "manifest.json").read_text())
            k1, k2 = (checks.key_of(c) for c in m_b)
            # Add findings/ so run_b is a candidate-publishing run, then remove k2's findings for recovery
            # while leaving receipts/<k2>.json behind and exporting with --allow-incomplete.
            fdir = run_b / "regular/findings"
            fdir.mkdir(parents=True)
            (fdir / f"{k1}.json").write_text(json.dumps({"findings": []}))
            # Update export.json to reflect an --allow-incomplete export (k2 unreviewed, matching live findings).
            exp_path = run_b / "export.json"
            orig_exp = json.loads(exp_path.read_text())
            partial_exp = dict(
                orig_exp,
                reviewed=1,
                without_review=[k2],
                reviews_sha256=checks.reviews_digest_of(run_b, "regular", m_b),
                cases_by_key={k1: {"state": "reviewed", "comments": 0}, k2: {"state": None, "comments": 0}},
            )
            exp_path.write_text(json.dumps(partial_exp))
            for script, args in (
                ("compare.py", ("Sonnet=a", "Opus=b")),
                ("limits.py", ("6k=a,b,c",)),
                ("paired.py", ("Sonnet=a", "Opus=b")),
                ("bootstrap.py", ("Sonnet=a", "Opus=b")),
            ):
                with self.subTest(script=script):
                    res = self.command(script, root, *args)
                    self.assertEqual(res.returncode, 1, f"{script} accepted partial export with leftover receipt")
                    self.assertIn("export.json", res.stderr)
            # Individual partial-export signals (without_review alone, reviewed<cases, bool reviewed, cases_by_key state=None).
            (fdir / f"{k2}.json").write_text(json.dumps({"findings": []}))
            full_rev_sha = checks.reviews_digest_of(run_b, "regular", m_b)
            # Use bootstrap.py (which reads no receipts) and exact messages to prove verify_judgments catches each signal directly.
            for label, patch_exp, want_msg in (
                ("without_review", {"without_review": [k2], "reviewed": 2, "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": "reviewed"}}}, "export.json is incomplete"),
                ("without_non_list", {"without_review": True, "reviewed": 2, "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": "reviewed"}}}, "export.json is incomplete"),
                ("reviewed_short", {"without_review": [], "reviewed": 1, "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": "reviewed"}}}, "export.json is incomplete"),
                ("reviewed_over", {"without_review": [], "reviewed": 3, "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": "reviewed"}}}, "export.json is incomplete"),
                ("cbk_state_none", {"without_review": [], "reviewed": 2, "cases_by_key": {k1: {"state": "reviewed"}, k2: {"state": None}}}, "without a published review"),
                ("cbk_missing_key", {"without_review": [], "reviewed": 2, "cases_by_key": {k1: {"state": "reviewed"}}}, "without a published review"),
                ("cbk_non_dict", {"without_review": [], "reviewed": 2, "cases_by_key": []}, "cases_by_key must be a JSON object"),
            ):
                with self.subTest(signal=label):
                    exp_path.write_text(json.dumps(dict(orig_exp, reviews_sha256=full_rev_sha, **patch_exp)))
                    res = self.command("bootstrap.py", root, "Sonnet=a", "Opus=b")
                    self.assertEqual(res.returncode, 1, f"bootstrap.py accepted {label}")
                    self.assertIn(want_msg, res.stderr)
            # Single-case run with boolean reviewed=True (True == 1 in Python) must still be refused.
            one_case = [cases[0]]
            self._recorded_for_compare(root, "s1", one_case, "claude", "claude-sonnet-5-5", "Claude Code")
            self._recorded_for_compare(root, "s2", one_case, "claude", "opus", "Claude Code")
            s2_exp_p = root / "s2/export.json"
            s2_exp = json.loads(s2_exp_p.read_text())
            s2_exp["reviewed"] = True
            s2_exp_p.write_text(json.dumps(s2_exp))
            res_bool = self.command("bootstrap.py", root, "Sonnet=s1", "Opus=s2")
            self.assertEqual(res_bool.returncode, 1)
            self.assertIn("export.json is incomplete", res_bool.stderr)
            # Direct load_case_receipt guards: unpublished in export (without_review or state=None) -> refused.
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_b, "b", "regular", k2, export={"without_review": [k2]})
            self.assertIn("no published review", str(stopped.exception))
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_b, "b", "regular", k2, export={"cases_by_key": {k2: {"state": None}}})
            self.assertIn("no published review", str(stopped.exception))
            # Missing findings/<k2>.json in a run with findings/ or reviews_sha256 refuses fallback to leftover receipt.
            (fdir / f"{k2}.json").unlink()
            with self.assertRaises(SystemExit) as stopped:
                checks.load_case_receipt(run_b, "b", "regular", k2, missing_ok=True)
            self.assertIn("missing published candidate", str(stopped.exception))
            shutil.rmtree(fdir)
            for rev_sha in ("a" * 64, ""):
                with self.assertRaises(SystemExit) as stopped:
                    checks.load_case_receipt(run_b, "b", "regular", k2, missing_ok=True, export={"reviews_sha256": rev_sha})
                self.assertIn("missing published candidate", str(stopped.exception))
            # integrity.py passes export=export so missing findings/ with reviews_sha256 never falls back to leftover receipts.
            empty_rev_sha = checks.reviews_digest_of(run_b, "regular", m_b)
            exp_path.write_text(json.dumps(dict(
                orig_exp,
                reviewed=2,
                without_review=[],
                reviews_sha256=empty_rev_sha,
                cases_by_key={k1: {"state": "reviewed", "comments": 0}, k2: {"state": "reviewed", "comments": 0}},
            )))
            int_res = subprocess.run([sys.executable, str(self.SCRIPTS / "integrity.py"), str(run_b)],
                                     capture_output=True, text=True, timeout=60)
            self.assertEqual(int_res.returncode, 1)
            self.assertIn("missing published candidate", int_res.stderr)

    def test_analyses_compare_runs_frozen_with_different_endpoint_judges(self):
        # Finding 5 (c14): runs with identical shared benchmark inputs and the same selected judge remain
        # comparable even if prepared with different endpoint --judge lists, while each run still verifies
        # its own full freeze (including its endpoint judge pins) and differing shared inputs are refused.
        cases = [
            (sha("h1"), [], ["In src/a.py a check is missing."]),
            (sha("h2"), [], ["In src/b.py a lock leaks."]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for folder, provider, model, label in (
                ("a", "claude", "claude-sonnet-5-5", "Claude Code"),
                ("b", "claude", "opus", "Claude Code"),
                ("c", "codex", "gpt-6.2-sol", "Codex CLI"),
            ):
                self._recorded_for_compare(root, folder, cases, provider, model, label)
            # Pin two endpoint judges on run a, one endpoint judge on run b, and none (legacy) on run c.
            ev_openai = b'{"u": {"tool": {"tp": 1}}}'
            ev_opus = b'{"u": {"tool": {"tp": 2}}}'
            for folder, pins in (
                ("a", {"offline/results/openai_gpt-5.2/evaluations.json": ev_openai,
                       "offline/results/anthropic_claude-opus-4-5-20251101/evaluations.json": ev_opus}),
                ("b", {"offline/results/openai_gpt-5.2/evaluations.json": ev_openai}),
                ("c", {}),
            ):
                r = root / folder
                bm_shared = {"offline/analysis/score_profiles.py": hashlib.sha256((r / "martian/offline/analysis/score_profiles.py").read_bytes()).hexdigest()}
                bm_full = dict(bm_shared)
                for rel, raw in pins.items():
                    p = r / "martian" / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(raw)
                    bm_full[rel] = hashlib.sha256(raw).hexdigest()
                fr = (json.loads((r / "freeze.json").read_text()) if (r / "freeze.json").exists()
                      else {"manifest_sha256": hashlib.sha256((r / "manifest.json").read_bytes()).hexdigest()})
                fr["benchmark_sha256"] = bm_full
                (r / "freeze.json").write_text(json.dumps(fr))
                ex = json.loads((r / "export.json").read_text())
                ex["manifest_sha256"] = fr["manifest_sha256"]
                ex["benchmark_sha256"] = bm_full
                (r / "export.json").write_text(json.dumps(ex))
            # All four comparison scripts succeed across differing unrelated endpoint judge pins.
            for script, args in (
                ("compare.py", ("Sonnet=a", "Opus=b")),
                ("limits.py", ("6k=a,b,c",)),
                ("paired.py", ("Sonnet=a", "Opus=b")),
                ("bootstrap.py", ("Sonnet=a", "Opus=b")),
            ):
                with self.subTest(script=script):
                    res = self.command(script, root, *args)
                    self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            # Tampering an endpoint judge's evaluations file inside run a's own freeze is still refused.
            opus_eval = root / "a/martian/offline/results/anthropic_claude-opus-4-5-20251101/evaluations.json"
            opus_eval.write_bytes(b'{"tampered": true}')
            bad_self = self.command("paired.py", root, "Sonnet=a", "Opus=b")
            self.assertEqual(bad_self.returncode, 1)
            self.assertIn("does not match the frozen benchmark_sha256", bad_self.stderr)
            opus_eval.write_bytes(ev_opus)
            # Comparing on the selected endpoint judge itself still catches a differing pin for THAT judge.
            for folder in ("a", "b"):
                src_j = root / folder / "scoring/results/judge"
                dst_j = root / folder / "scoring/results/openai_gpt-5.2"
                shutil.copytree(src_j, dst_j)
                (dst_j / "judge.json").write_text(json.dumps({"model": "openai/gpt-5.2", "base_url": score.PUBLISHED_GATEWAY}))
            # Give run b a different valid pinned openai_gpt-5.2 evaluations file.
            b_openai = root / "b/martian/offline/results/openai_gpt-5.2/evaluations.json"
            b_openai.write_bytes(b'{"u": {"tool": {"tp": 9}}}')
            new_sha = hashlib.sha256(b_openai.read_bytes()).hexdigest()
            for fname in ("freeze.json", "export.json"):
                doc = json.loads((root / "b" / fname).read_text())
                doc["benchmark_sha256"]["offline/results/openai_gpt-5.2/evaluations.json"] = new_sha
                (root / "b" / fname).write_text(json.dumps(doc))
            bad_selected = self.command("paired.py", root, "Sonnet=a", "Opus=b", MARTIAN_JUDGE="openai_gpt-5.2")
            self.assertEqual(bad_selected.returncode, 1)
            self.assertIn("different frozen benchmark_sha256", bad_selected.stderr)
            # Nested path under offline/results/ is NOT treated as an unrelated single-segment judge pin.
            nested_rel = "offline/results/nested/sub/evaluations.json"
            nested_p = root / "a/martian" / nested_rel
            nested_p.parent.mkdir(parents=True, exist_ok=True)
            nested_p.write_bytes(b'{"nested": true}')
            nested_sha = hashlib.sha256(nested_p.read_bytes()).hexdigest()
            for fname in ("freeze.json", "export.json"):
                doc = json.loads((root / "a" / fname).read_text())
                doc["benchmark_sha256"][nested_rel] = nested_sha
                (root / "a" / fname).write_text(json.dumps(doc))
            bad_nested = self.command("paired.py", root, "Sonnet=a", "Opus=b")
            self.assertEqual(bad_nested.returncode, 1)
            self.assertIn("different frozen benchmark_sha256", bad_nested.stderr)
            # judge=None must NOT treat literal 'offline/results/None/evaluations.json' as the selected judge.
            spec = importlib.util.spec_from_file_location("checks", self.SCRIPTS / "checks.py")
            checks = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(checks)
            none_rel = "offline/results/None/evaluations.json"
            none_p = root / "a/martian" / none_rel
            none_p.parent.mkdir(parents=True, exist_ok=True)
            none_p.write_bytes(b'{"none_judge": true}')
            none_sha = hashlib.sha256(none_p.read_bytes()).hexdigest()
            fp_none = checks.verify_benchmark_digests(root / "a", "a", {"benchmark_sha256": {none_rel: none_sha}}, freeze=None, judge=None)
            self.assertEqual(fp_none["benchmark_sha256"], {})
            # Non-dict benchmark_sha256 is refused explicitly instead of silently skipping verification.
            with self.assertRaises(SystemExit) as stopped:
                checks.verify_benchmark_digests(root / "a", "a", {"benchmark_sha256": []}, freeze=None, judge="judge")
            self.assertIn("benchmark_sha256 must be a JSON object", str(stopped.exception))

    def test_analysis_parses_golden_categories_and_score_profiles_from_verified_bytes(self):
        # Finding 2 (c15): bootstrap.py, paired.py, limits.py, and compare.py parse golden categories
        # and score_profiles.py from the exact bytes verified by load_verified_judgments, never
        # re-reading them from disk after verification.
        spec = importlib.util.spec_from_file_location("checks_c15", self.SCRIPTS / "checks.py")
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)

        c1 = "In src/auth.py the token check is bypassed."
        cases = [(sha("head 1"), [], [c1])]
        scorer_src = (
            "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug', 'nitpick']}\n"
            "def _load_golden_categories(results_dir):\n"
            "    raise AssertionError('compare.py must not re-read golden categories from disk')\n"
        )
        revs = (
            ("claude", "claude-sonnet-5-5"),
            ("claude", "opus"),
            ("codex", "gpt-6.2-sol"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            def make_run(name, provider, model, limit=6000, found=(c1,)):
                if (root / name).exists():
                    shutil.rmtree(root / name)
                run_dir = self.recorded(root, name, "regular", cases, named=True, found=found,
                                        limit=limit, reviewer={"provider": provider, "model": model})
                (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                sp_path = run_dir / "martian/offline/analysis/score_profiles.py"
                sp_path.write_text(scorer_src)
                # Pin golden_comments and score_profiles.py digests in export.json + freeze.json.
                bm = {
                    "offline/golden_comments": checks._path_digest(run_dir / "martian/offline/golden_comments"),
                    "offline/analysis/score_profiles.py": checks._path_digest(sp_path),
                }
                msha = hashlib.sha256((run_dir / "manifest.json").read_bytes()).hexdigest()
                for fname in ("export.json", "freeze.json"):
                    fp = run_dir / fname
                    doc = json.loads(fp.read_text()) if fp.exists() else {}
                    doc["manifest_sha256"] = msha
                    doc["benchmark_sha256"] = bm
                    fp.write_text(json.dumps(doc))
                tp_n, fn_n = (1, 0) if found else (0, 1)
                (run_dir / "own-results.json").write_text(json.dumps({
                    "tool": f"t-{name}", "judge": {"provider": "claude", "model": "judge"},
                    "cases": 1, "unjudged": 0,
                    "profiles": {prof: {"tp": tp_n, "fp": 0, "fn": fn_n} for prof in ("strict", "core", "all")},
                } | self.own_report_bindings(run_dir)))
                return run_dir

            # Unit checks on _snapshot_directory, _parse_golden_categories, _verify_benchmark_snapshot,
            # and verify_judgments(include_benchmark_data=True).
            r0 = make_run("s1", *revs[0])
            make_run("o1", *revs[1])
            make_run("x1", *revs[2])
            gsha, entries = checks._snapshot_directory(r0 / "martian/offline/golden_comments")
            self.assertEqual(gsha, checks._path_digest(r0 / "martian/offline/golden_comments"))
            self.assertEqual(checks._parse_golden_categories(entries), {c1: "bug"})
            self.assertEqual(checks._snapshot_directory(r0 / "nonexistent"), (None, []))
            exp0 = json.loads((r0 / "export.json").read_text())
            fr0 = json.loads((r0 / "freeze.json").read_text())
            evals0 = json.loads((r0 / "scoring/results/judge/evaluations.json").read_text())
            roster0 = checks.roster_of(r0, "s1")
            res3 = checks.verify_judgments(r0, "s1", "judge", exp0, evals0, roster0, freeze=fr0)
            res5 = checks.verify_judgments(r0, "s1", "judge", exp0, evals0, roster0, freeze=fr0, include_benchmark_data=True)
            self.assertEqual((len(res3), len(res5)), (3, 5))
            self.assertEqual(res5[3], {c1: "bug"})
            self.assertEqual(res5[4], scorer_src.encode())

            # Mutate golden_comments and score_profiles.py on disk right AFTER load_verified_judgments
            # returns: all four scripts must still use the verified bytes (1 strict TP, not 0).
            driver = (
                "import json, pathlib, runpy, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import checks\n"
                "orig_load = checks.load_verified_judgments\n"
                "def mutate_after(run, *a, **kw):\n"
                "    snap = orig_load(run, *a, **kw)\n"
                "    g = pathlib.Path(run) / 'martian/offline/golden_comments/one.json'\n"
                "    doc = json.loads(g.read_text())\n"
                "    doc[0]['comments'][0]['category'] = 'nitpick'\n"
                "    g.write_text(json.dumps(doc))\n"
                "    (pathlib.Path(run) / 'martian/offline/analysis/score_profiles.py').write_text('raise RuntimeError(999)')\n"
                "    return snap\n"
                "checks.load_verified_judgments = mutate_after\n"
                "script = sys.argv[2]\n"
                "sys.argv = [script] + sys.argv[3:]\n"
                "runpy.run_path(script, run_name='__main__')\n"
            )
            def run_with_post_verify_tamper(script, *args):
                # Restore clean golden_comments + score_profiles.py before each script run.
                # s1 finds c1; o1 and x1 miss c1 so paired.py observes S alone 1, O alone 0.
                for name, (prov, mod), fnd in zip(("s1", "o1", "x1"), revs, ((c1,), (), ())):
                    make_run(name, prov, mod, found=fnd)
                env = {**os.environ, "MARTIAN_RUNS": str(root), "MARTIAN_JUDGE": "judge"}
                return subprocess.run([sys.executable, "-c", driver, str(self.SCRIPTS), str(self.SCRIPTS / script), *args],
                                      capture_output=True, text=True, env=env)

            b_res = run_with_post_verify_tamper("bootstrap.py", "S=s1", "O=o1")
            self.assertEqual((b_res.returncode, b_res.stderr), (0, ""), b_res.stderr)
            self.assertIn("R 100.0%", b_res.stdout)

            p_res = run_with_post_verify_tamper("paired.py", "S=s1", "O=o1")
            self.assertEqual((p_res.returncode, p_res.stderr), (0, ""), p_res.stderr)
            self.assertIn("S alone  1, O alone  0", p_res.stdout)

            c_res = run_with_post_verify_tamper("compare.py", "Sonnet 5.5=s1", "Opus=o1", "Sol 6.2=x1")
            self.assertEqual((c_res.returncode, c_res.stderr), (0, ""), c_res.stderr)
            self.assertEqual([ln.split()[-1] for ln in c_res.stdout.splitlines() if ln.endswith((" ok", " MISMATCH"))], ["ok"] * 9)

            l_res = run_with_post_verify_tamper("limits.py", "6,000 regular=s1,o1,x1")
            self.assertEqual((l_res.returncode, l_res.stderr), (0, ""), l_res.stderr)
            self.assertIn("Strict profile: 1 golden comments", l_res.stdout)

            # Tampering golden_comments OR score_profiles.py BEFORE verification is still refused.
            make_run("s1", *revs[0])
            gpath = root / "s1/martian/offline/golden_comments/one.json"
            gdoc = json.loads(gpath.read_text())
            gdoc[0]["comments"][0]["category"] = "nitpick"
            gpath.write_text(json.dumps(gdoc))
            refused = self.command("bootstrap.py", root, "S=s1")
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("does not match the frozen benchmark_sha256", refused.stderr)

            make_run("s1", *revs[0])
            (root / "s1/martian/offline/analysis/score_profiles.py").write_text("# tampered\n" + scorer_src)
            refused_sp = self.command("bootstrap.py", root, "S=s1")
            self.assertEqual((refused_sp.returncode, refused_sp.stdout), (1, ""))
            self.assertIn("martian/offline/analysis/score_profiles.py does not match the frozen benchmark_sha256", refused_sp.stderr)

            # compare.py without offline/golden_comments falls back to verified benchmark_data.json,
            # never calling scorer._load_golden_categories on disk.
            make_run("s1", *revs[0])
            shutil.rmtree(root / "s1/martian/offline/golden_comments")
            bd_path = root / "s1/scoring/results/benchmark_data.json"
            bd_doc = json.loads(bd_path.read_text())
            for entry in bd_doc.values():
                entry["golden_comments"] = [{"comment": c1, "category": "bug"}]
            bd_bytes = (json.dumps(bd_doc, indent=2) + "\n").encode()
            bd_path.write_bytes(bd_bytes)
            for fname in ("export.json", "freeze.json"):
                fp = root / "s1" / fname
                doc = json.loads(fp.read_text())
                doc["benchmark_sha256"] = {"offline/analysis/score_profiles.py": checks._path_digest(root / "s1/martian/offline/analysis/score_profiles.py")}
                if fname == "export.json":
                    doc["data_sha256"] = hashlib.sha256(bd_bytes).hexdigest()
                fp.write_text(json.dumps(doc))
            own_doc = json.loads((root / "s1/own-results.json").read_text())
            own_doc.update(self.own_report_bindings(root / "s1"))
            (root / "s1/own-results.json").write_text(json.dumps(own_doc))
            c_fallback = self.command("compare.py", root, "Sonnet 5.5=s1")
            self.assertEqual((c_fallback.returncode, c_fallback.stderr), (0, ""), c_fallback.stderr)
            self.assertEqual([ln.split()[-1] for ln in c_fallback.stdout.splitlines() if ln.endswith((" ok", " MISMATCH"))], ["ok"] * 3)

    def test_limits_resolves_effective_prompt_limit_from_receipts_for_baseline_selection(self):
        # Finding 4 (c15): a regular run with export.max_input_tokens=None (package default 6,000)
        # resolves its effective limit from its receipts so a later mid run frozen explicitly at 6,000
        # selects it as baseline instead of falling back to an earlier 40,000 regular configuration.
        c1 = "In src/auth.py the token is never verified."
        cases = [(sha("head 1"), [], [c1]), (sha("head 2"), [], ["In src/db.py the lock leaks."])]
        revs = (
            ("claude", "claude-sonnet-5-5"),
            ("claude", "opus"),
            ("codex", "gpt-6.2-sol"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            def make_cfg(prefix, tier, *, export_limit, receipt_base, receipt_max=None,
                         receipt_prompt=None, bench_prompt=None):
                names = []
                for idx, (prov, mod) in enumerate(revs, 1):
                    name = f"{prefix}{idx}"
                    run_dir = self.recorded(root, name, tier, cases, named=True, found=(c1,),
                                            limit=export_limit, assay="a" * 40, reviewer={"provider": prov, "model": mod})
                    for rpath in (run_dir / tier / "receipts").glob("*.json"):
                        rec = json.loads(rpath.read_text())
                        if receipt_base is None:
                            rec.pop("base_input_tokens", None)
                        else:
                            rec["base_input_tokens"] = receipt_base
                        if receipt_max is None:
                            rec.pop("max_input_tokens", None)
                        else:
                            rec["max_input_tokens"] = receipt_max
                        if receipt_prompt is None:
                            rec.pop("prompt_limit", None)
                        else:
                            rec["prompt_limit"] = receipt_prompt
                        if bench_prompt is not None:
                            rec.setdefault("benchmark", {})["prompt_limit"] = bench_prompt
                        rpath.write_text(json.dumps(rec))
                    names.append(name)
                return ",".join(names)

            r40 = make_cfg("r40_", "regular", export_limit=40000, receipt_base=40000, receipt_max=40000)
            r6 = make_cfg("r6_", "regular", export_limit=None, receipt_base=6000, receipt_max=6000)
            m6 = make_cfg("m6_", "mid", export_limit=6000, receipt_base=6000, receipt_max=12000, receipt_prompt=10500)

            res = self.command("limits.py", root,
                               f"40,000 regular={r40}",
                               f"6,000 regular={r6}",
                               f"6,000 mid={m6}")
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            self.assertIn("6,000 regular against 40,000 regular:", res.stdout)
            self.assertIn("Both are the regular tier, at 40,000 tokens and at 6,000 tokens: the prompt limit alone differs.", res.stdout)
            self.assertIn("6,000 mid against 6,000 regular:", res.stdout)
            self.assertNotIn("6,000 mid against 40,000 regular:", res.stdout)
            self.assertIn("The baseline is the regular tier at 6,000 tokens: the tier alone differs.", res.stdout)
            self.assertIn("`p by PR` is an exact paired sign-flip permutation test on each pull request's net gain", res.stdout)

            # Older regular-tier receipts lacking base_input_tokens fall back to benchmark.prompt_limit
            # or top-level max_input_tokens/prompt_limit; mid-tier does not use tier-budget max_input_tokens.
            r6_legacy = make_cfg("r6leg_", "regular", export_limit=None, receipt_base=None, receipt_max=6000)
            m6_nobase = make_cfg("m6nb_", "mid", export_limit=6000, receipt_base=None, receipt_max=12000, receipt_prompt=10500)
            res_leg = self.command("limits.py", root, f"40,000 regular={r40}", f"6,000 regular={r6_legacy}", f"6,000 mid={m6_nobase}")
            self.assertEqual((res_leg.returncode, res_leg.stderr), (0, ""), res_leg.stderr)
            self.assertIn("6,000 mid against 6,000 regular:", res_leg.stdout)

            r6_bench = make_cfg("r6bp_", "regular", export_limit=None, receipt_base=None, bench_prompt=6000)
            res_bp = self.command("limits.py", root, f"40,000 regular={r40}", f"6,000 regular={r6_bench}", f"6,000 mid={m6}")
            self.assertEqual((res_bp.returncode, res_bp.stderr), (0, ""), res_bp.stderr)
            self.assertIn("6,000 mid against 6,000 regular:", res_bp.stdout)

            # Refusal checks on invalid, conflicting, partial, or mismatched limits.
            def expect_refusal(cfg_arg, expected_msg):
                out = self.command("limits.py", root, cfg_arg)
                self.assertEqual((out.returncode, out.stdout), (1, ""), out.stdout)
                self.assertIn(expected_msg, out.stderr)

            # 1. export.json disagrees with receipt limit.
            bad_mismatch = make_cfg("bmis_", "regular", export_limit=40000, receipt_base=6000)
            expect_refusal(f"bad={bad_mismatch}", "export.json records prompt limit 40000, but receipts record 6000")

            # 2. Invalid export.json max_input_tokens (non-int / bool / <= 0).
            for bad_val in (0, -100, True, "6000"):
                bad_exp = make_cfg(f"bexp_{type(bad_val).__name__}_{bad_val}_", "regular", export_limit=bad_val, receipt_base=6000)
                expect_refusal(f"bad={bad_exp}", "export.json records invalid max_input_tokens")

            # 3. Conflicting receipt limits across cases within one run.
            bad_conf = make_cfg("bconf_", "regular", export_limit=None, receipt_base=6000)
            rpaths = sorted((root / "bconf_1/regular/receipts").glob("*.json"))
            rec2 = json.loads(rpaths[1].read_text())
            rec2["base_input_tokens"] = 40000
            rpaths[1].write_text(json.dumps(rec2))
            expect_refusal(f"bad={bad_conf}", "receipts record conflicting prompt limits [6000, 40000]")

            # 4. Partial receipt limit recording (one case has limit, another has none).
            bad_part = make_cfg("bpart_", "regular", export_limit=None, receipt_base=6000)
            rpaths = sorted((root / "bpart_1/regular/receipts").glob("*.json"))
            rec2 = json.loads(rpaths[1].read_text())
            rec2.pop("base_input_tokens", None)
            rec2.pop("max_input_tokens", None)
            rpaths[1].write_text(json.dumps(rec2))
            expect_refusal(f"bad={bad_part}", "some receipts record prompt limit 6000 while others record none")

            # 5. Invalid receipt base_input_tokens and conflicting base_input_tokens vs benchmark.prompt_limit.
            bad_rec = make_cfg("brec_", "regular", export_limit=None, receipt_base=True)
            expect_refusal(f"bad={bad_rec}", "receipt records invalid base_input_tokens")
            bad_both = make_cfg("bboth_", "regular", export_limit=None, receipt_base=6000, bench_prompt=40000)
            expect_refusal(f"bad={bad_both}", "receipt records conflicting base_input_tokens 6000 and prompt_limit 40000")

    def test_receipt_usage_separates_claude_cache_reads_from_cache_writes(self):
        # Finding 6 (c16): Claude cache_creation_input_tokens (cache writes) must remain in total
        # input and NEVER be counted as cache reads (`cached`), and all reports report cache reads
        # separately from cache writes.
        spec = importlib.util.spec_from_file_location("checks", Path(__file__).with_name("results") / "analysis" / "checks.py")
        checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checks)

        # 1. First Claude request: writes 5,000 cache tokens, reads 0 -> cached must be 0, input 5,010, cache_write 5,000.
        write_only = {"model_usage": {"input_tokens": 10, "cache_creation_input_tokens": 5000,
                                      "cache_read_input_tokens": 0, "output_tokens": 50,
                                      "output_tokens_details": {"thinking_tokens": 20}}}
        self.assertEqual(checks.receipt_usage(write_only), (5010, 0, 50, 20))
        self.assertEqual(checks.receipt_usage(write_only, include_cache_write=True), (5010, 0, 5000, 50, 20))

        # 2. Claude request omitting cache_read_input_tokens or setting it to None.
        omit_read = {"model_usage": {"input_tokens": 10, "cache_creation_input_tokens": 5000, "output_tokens": 50}}
        self.assertEqual(checks.receipt_usage(omit_read, include_cache_write=True), (5010, 0, 5000, 50, 0))
        null_read = {"model_usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
                                     "cache_read_input_tokens": None, "output_tokens": 5}}
        self.assertEqual(checks.receipt_usage(null_read, include_cache_write=True), (110, 0, 100, 5, 0))

        # 3. Multipass Claude receipt sums cache_read and cache_write separately across passes.
        mp = {"passes": [
            {"model_usage": {"input_tokens": 50, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 0,
                             "output_tokens": 20, "output_tokens_details": {"thinking_tokens": 10}}},
            {"model_usage": {"input_tokens": 30, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 3500,
                             "output_tokens": 15, "output_tokens_details": {"thinking_tokens": 25}}},
        ]}
        self.assertEqual(checks.receipt_usage(mp), (8580, 3500, 35, 35))
        self.assertEqual(checks.receipt_usage(mp, include_cache_write=True), (8580, 3500, 5000, 35, 35))

        # 4. Codex receipt reports cached_input_tokens as cache read and 0 cache write.
        codex = {"model_usage": {"input_tokens": 1000, "cached_input_tokens": 300, "output_tokens": 40, "reasoning_output_tokens": 12}}
        self.assertEqual(checks.receipt_usage(codex), (1000, 300, 40, 12))
        self.assertEqual(checks.receipt_usage(codex, include_cache_write=True), (1000, 300, 0, 40, 12))

        # 5. End-to-end: integrity.py, compare.py, and limits.py all report cache read=0 and cache write=5,000 for Claude.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [(sha("head 1"), [], ["Fix bug"])]
            for name, rev, usage in (
                ("s", {"provider": "claude", "model": "claude-sonnet-5-5"}, write_only["model_usage"]),
                ("o", {"provider": "claude", "model": "opus"}, {"input_tokens": 20, "cache_creation_input_tokens": 3000,
                                                                "cache_read_input_tokens": 400, "output_tokens": 60}),
                ("c", {"provider": "codex", "model": "gpt-6.2-sol"}, codex["model_usage"]),
            ):
                self.recorded(root, name, "regular", cases, reviewer=rev)
                ex = json.loads((root / name / "export.json").read_text())
                (root / name / "own-results.json").write_text(json.dumps({
                    "tool": ex["tool"], "judge": {"provider": "claude", "model": "judge"}, "cases": 1, "unjudged": 0,
                    "profiles": {pr: {"tp": 0, "fp": 0, "fn": 1, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for pr in ("strict", "core", "all")},
                } | self.own_report_bindings(root / name)))
                (root / name / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                (root / name / "martian/offline/analysis/score_profiles.py").write_text(
                    "PROFILE_CATEGORIES = {'strict': {'bug'}, 'core': {'bug'}, 'all': {'bug'}}\n"
                    "def _load_golden_categories(results_dir):\n    return {}\n"
                )
                rp = next((root / name / "regular/receipts").glob("*.json"))
                rd = json.loads(rp.read_text())
                rd["benchmark"] = {"elapsed_seconds": 10, "provider": rev["provider"], "model": rev["model"]}
                rd["model_invocations"] = 1
                rd["model_usage"] = usage
                rp.write_text(json.dumps(rd))

            int_s = self.command("integrity.py", root, str(root / "s"))
            self.assertEqual((int_s.returncode, int_s.stderr), (0, ""), int_s.stderr)
            self.assertIn("input 5010 | cache_read 0 | cache_write 5000 | output 50 | reasoning 20", int_s.stdout)

            cmp_res = self.command("compare.py", root, "Sonnet=s", "Opus=o", "Sol=c")
            self.assertEqual((cmp_res.returncode, cmp_res.stderr), (0, ""), cmp_res.stderr)
            sec_e = cmp_res.stdout.split("## E.")[1].split("## F.")[0]
            self.assertIn("cache read", sec_e)
            self.assertIn("cache write", sec_e)
            sonnet_row = next(ln for ln in sec_e.splitlines() if ln.startswith("Sonnet "))
            self.assertEqual(sonnet_row.split()[:5], ["Sonnet", "5,010", "0", "5,000", "50"])
            opus_row = next(ln for ln in sec_e.splitlines() if ln.startswith("Opus "))
            self.assertEqual(opus_row.split()[:5], ["Opus", "3,420", "400", "3,000", "60"])
            sol_row = next(ln for ln in sec_e.splitlines() if ln.startswith("Sol "))
            self.assertEqual(sol_row.split()[:5], ["Sol", "1,000", "300", "0", "40"])

            lim_res = self.command("limits.py", root, "6k regular=s,o,c")
            self.assertEqual((lim_res.returncode, lim_res.stderr), (0, ""), lim_res.stderr)
            lim_e = lim_res.stdout.split("## E.")[1].split("## F.")[0]
            self.assertIn("cache read", lim_e)
            self.assertIn("cache write", lim_e)
            lim_s = next(ln for ln in lim_e.splitlines() if ln.startswith("6k regular") and "Sonnet" in ln)
            self.assertEqual(lim_s.split()[4:8], ["5,010", "0", "5,000", "50"])
            lim_o = next(ln for ln in lim_e.splitlines() if ln.startswith("6k regular") and "Opus" in ln)
            self.assertEqual(lim_o.split()[3:7], ["3,420", "400", "3,000", "60"])
            lim_c = next(ln for ln in lim_e.splitlines() if ln.startswith("6k regular") and "Sol" in ln)
            self.assertEqual(lim_c.split()[4:8], ["1,000", "300", "0", "40"])

    def test_compare_rejects_stale_or_unbound_own_results_report(self):
        # Finding 3 (c20): compare.py / checks.load_verified_judgments must require own-results.json to
        # carry export_digests and evaluations_sha256 matching current export.json and evaluations.json,
        # catching stale reports left when rejudging updates evaluations.json without republishing.
        c1 = "In src/a.py the timeout is ignored."
        c2 = "In src/b.py the mutex leaks."
        cases = [(sha("h1"), [], [c1]), (sha("h2"), [], [c2])]
        scorer = "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n\ndef _load_golden_categories(folder):\n    return {}\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            for name in ("a", "b"):
                run_dir = self.recorded(root, name, "regular", cases, found=(c1,))
                (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                (run_dir / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                exp = json.loads((run_dir / "export.json").read_text())
                exp["reviews_sha256"] = hashlib.sha256(b"fake-reviews").hexdigest()
                # Also write matching findings so verify_export_reviews passes.
                manifest = json.loads((run_dir / "manifest.json").read_text())
                fdir = run_dir / "regular/findings"
                fdir.mkdir(parents=True, exist_ok=True)
                rows = []
                for idx, case in enumerate(manifest, 1):
                    key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
                    fpath = fdir / f"{key}.json"
                    fpath.write_text(json.dumps({"findings": [{"file": "src/a.py", "start_line": 1, "message": f"Finding {idx}."}]}))
                    rows.append(f"{key} {hashlib.sha256(fpath.read_bytes()).hexdigest()}")
                exp["reviews_sha256"] = hashlib.sha256("\n".join(rows).encode()).hexdigest()
                (run_dir / "export.json").write_text(json.dumps(exp))
                own_doc = {
                    "tool": exp["tool"], "judge": {"provider": "claude", "model": "judge"},
                    "cases": 2, "unjudged": 0,
                    "profiles": {p: {"tp": 1, "fp": 0, "fn": 1} for p in ("strict", "core", "all")},
                } | self.own_report_bindings(run_dir)
                target = (run_dir / "scoring/results/judge/own-results.json") if name == "a" else (run_dir / "own-results.json")
                target.write_text(json.dumps(own_doc))

            # Baseline passes for both judge-folder and root-fallback own-results.json.
            ok = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), ok.stderr)

            # 1. Rejudging updates evaluations.json (swapping which case is TP vs FN while keeping exact same
            #    totals, model, tool, and case count!) without republishing own-results.json -> refused!
            ev_path = root / "a/scoring/results/judge/evaluations.json"
            orig_ev = ev_path.read_bytes()
            swapped = json.loads(orig_ev)
            u1, u2 = sorted(swapped)
            swapped[u1]["t-a"]["true_positives"], swapped[u1]["t-a"]["false_negatives"] = [], [{"golden_comment": c1, "category": "bug"}]
            swapped[u2]["t-a"]["true_positives"], swapped[u2]["t-a"]["false_negatives"] = [{"golden_comment": c2, "category": "bug"}], []
            ev_path.write_text(json.dumps(swapped))
            stale = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((stale.returncode, stale.stdout), (1, ""))
            self.assertIn("evaluations_sha256", stale.stderr)
            self.assertIn("rescore with own_judge.py", stale.stderr)
            ev_path.write_bytes(orig_ev)

            # 2. Missing, empty, or non-string evaluations_sha256 -> refused (also tested on root fallback B).
            for own_path in (root / "a/scoring/results/judge/own-results.json", root / "b/own-results.json"):
                orig_own = own_path.read_text()
                for mutate in (
                    lambda d: d.pop("evaluations_sha256"),
                    lambda d: d.__setitem__("evaluations_sha256", ""),
                    lambda d: d.__setitem__("evaluations_sha256", 123),
                ):
                    doc = json.loads(orig_own)
                    mutate(doc)
                    own_path.write_text(json.dumps(doc))
                    bad = self.command("compare.py", root, "A=a", "B=b")
                    self.assertEqual((bad.returncode, bad.stdout), (1, ""))
                    self.assertIn("evaluations_sha256", bad.stderr)
                own_path.write_text(orig_own)

            # 3. Missing/non-dict export_digests, or missing/mismatched data_sha256 / reviews_sha256 -> refused.
            own_a = root / "a/scoring/results/judge/own-results.json"
            orig_own_a = own_a.read_text()
            for mutate, expected_msg in (
                (lambda d: d.pop("export_digests"), "export_digests.data_sha256"),
                (lambda d: d.__setitem__("export_digests", "bad"), "export_digests.data_sha256"),
                (lambda d: d["export_digests"].__setitem__("data_sha256", ""), "export_digests.data_sha256"),
                (lambda d: d["export_digests"].__setitem__("data_sha256", "0" * 64), "export_digests.data_sha256"),
                (lambda d: d["export_digests"].pop("reviews_sha256"), "export_digests.reviews_sha256"),
                (lambda d: d["export_digests"].__setitem__("reviews_sha256", ""), "export_digests.reviews_sha256"),
                (lambda d: d["export_digests"].__setitem__("reviews_sha256", "f" * 64), "export_digests.reviews_sha256"),
            ):
                doc = json.loads(orig_own_a)
                mutate(doc)
                own_a.write_text(json.dumps(doc))
                bad = self.command("compare.py", root, "A=a", "B=b")
                self.assertEqual((bad.returncode, bad.stdout), (1, ""))
                self.assertIn(expected_msg, bad.stderr)
            own_a.write_text(orig_own_a)

            # 4. Legacy export without reviews_sha256: accepted when own-results has reviews_sha256=None,
            #    refused when own-results carries a stray non-null reviews_sha256.
            exp_b_path = root / "b/export.json"
            exp_b = json.loads(exp_b_path.read_text())
            exp_b.pop("reviews_sha256")
            exp_b_path.write_text(json.dumps(exp_b))
            stray = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((stray.returncode, stray.stdout), (1, ""))
            self.assertIn("where export.json records none", stray.stderr)
            own_b_path = root / "b/own-results.json"
            own_b = json.loads(own_b_path.read_text())
            own_b["export_digests"]["reviews_sha256"] = None
            own_b_path.write_text(json.dumps(own_b))
            leg_ok = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((leg_ok.returncode, leg_ok.stderr), (0, ""), leg_ok.stderr)

            # 5. Root-level own-results.json also refuses non-empty with_judge_errors.
            own_b["with_judge_errors"] = ["https://github.com/o/r/pull/1"]
            own_b_path.write_text(json.dumps(own_b))
            err_bad = self.command("compare.py", root, "A=a", "B=b")
            self.assertEqual((err_bad.returncode, err_bad.stdout), (1, ""))
            self.assertIn("records judge errors", err_bad.stderr)

    def test_compare_and_limits_share_base_prompt_limit_resolution(self):
        # Finding 4 (c20): compare.py must share limits.py's base prompt-limit resolution
        # (checks.effective_limit): on mid/max tiers, read benchmark.prompt_limit (and base_input_tokens)
        # rather than misreporting top-level max_input_tokens (the multiplied tier budget).
        c1 = "In src/auth/login.py the token is never checked."
        c2 = "The cache key in src/cache.py is never cleared."
        cases = [(sha("head 1"), [], [c1]), (sha("head 2"), [], [c2])]
        scorer = "PROFILE_CATEGORIES = {'strict': ['bug'], 'core': ['bug'], 'all': ['bug']}\n\ndef _load_golden_categories(folder):\n    return {}\n"
        revs = (
            {"provider": "claude", "model": "claude-sonnet-5-5"},
            {"provider": "claude", "model": "opus"},
            {"provider": "codex", "model": "gpt-6.2-sol"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "runs")
            root.mkdir()
            def setup(name, tier, receipt_extras, *, exp_limit=None, rev=None):
                run_dir = self.recorded(root, name, tier, cases, named=True, limit=exp_limit, reviewer=rev)
                (run_dir / "martian/offline/analysis").mkdir(parents=True, exist_ok=True)
                (run_dir / "martian/offline/analysis/score_profiles.py").write_text(scorer)
                exp = json.loads((run_dir / "export.json").read_text())
                exp["max_input_tokens"] = exp_limit
                (run_dir / "export.json").write_text(json.dumps(exp))
                (run_dir / "own-results.json").write_text(json.dumps({
                    "tool": f"t-{name}", "judge": {"provider": "claude", "model": "judge"}, "cases": 2, "unjudged": 0,
                    "profiles": {p: {"tp": 0, "fp": 0, "fn": 2, "precision": 0.0, "recall": 0.0, "f1": 0.0}
                                 for p in ("strict", "core", "all")},
                } | self.own_report_bindings(run_dir)))
                for p_rec, extra in zip(sorted((run_dir / tier / "receipts").glob("*.json")), receipt_extras):
                    rec = json.loads(p_rec.read_text())
                    bench = dict(rec.get("benchmark") or {})
                    if rev is not None:
                        bench.update(provider=rev["provider"], model=rev["model"])
                    extra_copy = dict(extra)
                    if "benchmark" in extra_copy:
                        bench.update(extra_copy.pop("benchmark"))
                    rec.update(extra_copy)
                    rec["benchmark"] = bench
                    p_rec.write_text(json.dumps(rec))
                return run_dir

            # 1. Legacy mid export (no export limit, no base_input_tokens) with nested benchmark.prompt_limit=40000
            #    and doubled tier budget max_input_tokens=80000 -> labeled "mid at 40,000", NOT "mid at 80,000".
            setup("mid_nested", "mid", [{"max_input_tokens": 80000, "benchmark": {"prompt_limit": 40000}}] * 2)
            # 2. Legacy mid & max exports with ONLY top-level max_input_tokens (tier budget) and no base limit ->
            #    labeled "mid" / "max", NOT "mid at 80,000" / "max at 400,000".
            setup("mid_budget_only", "mid", [{"max_input_tokens": 80000, "prompt_limit": 80000}] * 2)
            setup("max_budget_only", "max", [{"max_input_tokens": 400000}] * 2)
            # 3. Regular tier with nested benchmark.prompt_limit=40000 -> "regular at 40,000".
            setup("reg_nested", "regular", [{"benchmark": {"prompt_limit": 40000}}] * 2)
            # 4. Conflicting base_input_tokens vs benchmark.prompt_limit, conflicting export vs receipt,
            #    conflicting top-level max_input_tokens vs prompt_limit, and bool values -> no fabricated limit.
            setup("conflict_bench", "mid", [{"base_input_tokens": 6000, "benchmark": {"prompt_limit": 40000}}] * 2)
            setup("conflict_exp", "regular", [{"base_input_tokens": 6000}] * 2, exp_limit=40000)
            setup("conflict_top", "regular", [{"max_input_tokens": 6000, "prompt_limit": 40000}] * 2)
            setup("bool_val", "regular", [{"base_input_tokens": True, "max_input_tokens": 6000}] * 2)
            setup("bool_exp", "regular", [{}] * 2, exp_limit=True)
            setup("zero_base", "regular", [{"base_input_tokens": 0}] * 2)
            setup("bool_bench", "mid", [{"benchmark": {"prompt_limit": True}}] * 2)
            setup("zero_bench", "mid", [{"benchmark": {"prompt_limit": 0}}] * 2)
            setup("bad_top_bool", "regular", [{"max_input_tokens": True}] * 2)
            setup("bad_top_zero", "regular", [{"prompt_limit": 0}] * 2)
            setup("bad_exp_good_rec", "regular", [{"base_input_tokens": 6000}] * 2, exp_limit="bad")
            setup("zero_exp_good_rec", "regular", [{"base_input_tokens": 6000}] * 2, exp_limit=0)
            setup("conflict_rec_exp", "regular", [{"base_input_tokens": 6000}, {"base_input_tokens": 40000}], exp_limit=40000)
            setup("partial_rec_exp", "regular", [{"base_input_tokens": 40000}, {}], exp_limit=40000)

            res = self.command(
                "compare.py", root,
                "MidNested=mid_nested", "MidBudget=mid_budget_only", "MaxBudget=max_budget_only",
                "RegNested=reg_nested", "ConflictBench=conflict_bench", "ConflictExp=conflict_exp",
                "ConflictTop=conflict_top", "BoolVal=bool_val", "BoolExp=bool_exp",
                "ZeroBase=zero_base", "BoolBench=bool_bench", "ZeroBench=zero_bench",
                "BadTopBool=bad_top_bool", "BadTopZero=bad_top_zero",
                "BadExpGoodRec=bad_exp_good_rec", "ZeroExpGoodRec=zero_exp_good_rec",
                "ConflictRecExp=conflict_rec_exp", "PartialRecExp=partial_rec_exp",
            )
            self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
            by_label = {ln.split()[0]: ln for ln in res.stdout.splitlines() if "strict" in ln}
            self.assertIn("mid at 40,000", by_label["MidNested"])
            self.assertNotIn("80,000", by_label["MidNested"])
            self.assertNotIn("mid at", by_label["MidBudget"])
            self.assertNotIn("80,000", by_label["MidBudget"])
            self.assertNotIn("max at", by_label["MaxBudget"])
            self.assertNotIn("400,000", by_label["MaxBudget"])
            self.assertIn("regular at 40,000", by_label["RegNested"])
            for no_limit_label, tier_prefix in (
                ("ConflictBench", "mid at"), ("ConflictExp", "regular at"), ("ConflictTop", "regular at"),
                ("BoolVal", "regular at"), ("BoolExp", "regular at"), ("ZeroBase", "regular at"),
                ("BoolBench", "mid at"), ("ZeroBench", "mid at"), ("BadTopBool", "regular at"),
                ("BadTopZero", "regular at"), ("BadExpGoodRec", "regular at"), ("ZeroExpGoodRec", "regular at"),
                ("ConflictRecExp", "regular at"), ("PartialRecExp", "regular at"),
            ):
                self.assertNotIn(tier_prefix, by_label[no_limit_label], f"{no_limit_label}: {by_label[no_limit_label]}")

            # 5. limits.py resolves the exact same nested mid-tier limit (40,000) and matches the 40k regular baseline.
            for idx, rev in enumerate(revs):
                setup(f"r40_{idx}", "regular", [{"base_input_tokens": 40000, "max_input_tokens": 40000}] * 2, rev=rev)
                setup(f"m40_{idx}", "mid", [{"max_input_tokens": 80000, "benchmark": {"prompt_limit": 40000}}] * 2, rev=rev)
            lim = self.command("limits.py", root, "40k regular=r40_0,r40_1,r40_2", "40k mid=m40_0,m40_1,m40_2")
            self.assertEqual((lim.returncode, lim.stderr), (0, ""), lim.stderr)
            self.assertIn("against 40k regular", lim.stdout)
            self.assertNotIn("differs in both tier and limit", lim.stdout)

            # 6. Non-positive receipt limits (0) return None (not 0) under strict=False and exit under strict=True.
            sys.path.insert(0, str(Analysis.SCRIPTS))
            self.addCleanup(sys.path.remove, str(Analysis.SCRIPTS))
            import checks
            for bad_rec, rec_tier in (({"base_input_tokens": 0}, "regular"), ({"benchmark": {"prompt_limit": 0}}, "mid")):
                self.assertIsNone(checks.receipt_limit(bad_rec, rec_tier, "r", strict=False))
                with self.assertRaises(SystemExit):
                    checks.receipt_limit(bad_rec, rec_tier, "r", strict=True)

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
        # The subscription judge is frozen by the preparation, and the command that judges names the same model.
        frozen = re.search(r"--own-judge (\S+)", block).group(1)
        self.assertIn(f'"$run/own_judge.py" "$run" --model {frozen}', block)

    def test_prepare_cleans_up_newly_created_target_on_failure_and_signal_but_preserves_existing(self):
        # Finding 4 (c19): if preparation fails or is interrupted after creating the target directory,
        # prepare.sh removes the newly created target so retrying with the same path succeeds, while
        # a pre-existing target fails at mkdir and is never deleted.
        prepare = Path(run.__file__).with_name("prepare.sh")
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            mode_file = tmp_path / "git_mode"
            ready_file = tmp_path / "ready"

            # Stub git: delegate top-level/archive/init to real git; control fetch/checkout/rev-parse inside martian/.
            stub_git = bin_dir / "git"
            stub_git.write_text(
                "#!/bin/sh\n"
                f"REAL_GIT={real_git!r}\n"
                f"MODE=$(cat {str(mode_file)!r} 2>/dev/null || echo fail)\n"
                f"BENCH={roster.MARTIAN_COMMIT!r}\n"
                "case \"$*\" in\n"
                "    *\"/martian fetch\"*)\n"
                "        if [ \"$MODE\" = fail ]; then\n"
                "            echo 'simulated transient fetch error' >&2\n"
                "            exit 1\n"
                "        elif [ \"$MODE\" = sleep ]; then\n"
                f"            touch {str(ready_file)!r}\n"
                "            sleep 30\n"
                "            exit 1\n"
                "        fi\n"
                "        exit 0\n"
                "        ;;\n"
                "    *\"/martian checkout\"*)\n"
                "        mkdir -p \"$2/offline\"\n"
                "        exit 0\n"
                "        ;;\n"
                "    *\"/martian rev-parse HEAD\"*)\n"
                "        printf '%s\\n' \"$BENCH\"\n"
                "        exit 0\n"
                "        ;;\n"
                "esac\n"
                "exec \"$REAL_GIT\" \"$@\"\n",
                encoding="utf-8",
            )
            stub_git.chmod(0o755)
            uv_mode_file = tmp_path / "uv_mode"
            uv_mode_file.write_text("ok", encoding="utf-8")
            stub_uv = bin_dir / "uv"
            stub_uv.write_text(
                "#!/bin/sh\n"
                f"if [ \"$(cat {str(uv_mode_file)!r} 2>/dev/null || echo ok)\" = fail ]; then\n"
                "    echo 'simulated uv sync error' >&2\n"
                "    exit 1\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub_uv.chmod(0o755)

            sub_env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")
            target = tmp_path / "new-run"

            # 1. Transient failure after mkdir removes the target directory.
            mode_file.write_text("fail", encoding="utf-8")
            res_fail = subprocess.run(
                ["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("simulated transient fetch error", res_fail.stderr)
            self.assertFalse(target.exists(), "failed prepare.sh must remove newly created target")

            # 2. SIGTERM, SIGINT, and SIGHUP after mkdir each remove the target directory and exit 128+sig.
            mode_file.write_text("sleep", encoding="utf-8")
            for sig, expected_rc in ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
                ready_file.unlink(missing_ok=True)
                proc = subprocess.Popen(
                    ["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                    env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 15.0
                    while not ready_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(ready_file.exists(), f"stub git fetch did not start for {sig}")
                    self.assertTrue(target.exists())
                    os.killpg(proc.pid, sig)
                    _, term_err = proc.communicate(timeout=15)
                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5)
                self.assertEqual(proc.returncode, expected_rc, f"sig={sig} stderr={term_err!r}")
                self.assertFalse(target.exists(), f"prepare.sh interrupted by {sig} must remove newly created target")

            # 2b. Failures during uv sync or roster.py (late steps before created= clears) also remove target.
            mode_file.write_text("ok", encoding="utf-8")
            uv_mode_file.write_text("fail", encoding="utf-8")
            res_uv = subprocess.run(
                ["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_uv.returncode, 0)
            self.assertFalse(target.exists(), "uv sync failure must remove newly created target")

            uv_mode_file.write_text("ok", encoding="utf-8")
            res_roster = subprocess.run(
                ["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--not-a-valid-roster-flag"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_roster.returncode, 0)
            self.assertFalse(target.exists(), "roster.py failure must remove newly created target")

            # 3. Retrying with the exact same target path succeeds once transient errors clear,
            #    leaves the completed target directory intact, and supports dash-prefixed relative targets.
            res_ok = subprocess.run(
                ["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertEqual(res_ok.returncode, 0, f"stdout={res_ok.stdout!r} stderr={res_ok.stderr!r}")
            self.assertTrue(target.is_dir())
            self.assertTrue((target / "reviewer.json").is_file())
            self.assertTrue((target / "roster.py").is_file())

            res_dash = subprocess.run(
                ["sh", str(prepare), "-dash-run", "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                cwd=str(tmp_path), env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertEqual(res_dash.returncode, 0, f"stdout={res_dash.stdout!r} stderr={res_dash.stderr!r}")
            self.assertTrue((tmp_path / "-dash-run").is_dir())

            # 4. Pre-existing target fails at mkdir and is never deleted.
            existing = tmp_path / "existing-run"
            existing.mkdir()
            sentinel = existing / "keep.txt"
            sentinel.write_text("precious", encoding="utf-8")
            res_exists = subprocess.run(
                ["sh", str(prepare), str(existing), "--provider", "claude", "--model", "claude-sonnet-5-5"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_exists.returncode, 0)
            self.assertTrue(existing.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "precious")

    def test_prepare_preserves_trailing_newline_path_and_cleans_up_across_mkdir_signal_window(self):
        # Findings 1 & 5 (c20): prepare.sh must preserve trailing newlines in the target path so a sibling
        # without the newline is never written to or deleted on failure, and must track ownership of the
        # newly created target across the mkdir->path-resolution window so signals immediately after mkdir
        # still remove the new directory without ever deleting pre-existing directories or symlinks.
        prepare = Path(run.__file__).with_name("prepare.sh")
        real_git = shutil.which("git")
        real_python = sys.executable
        self.assertIsNotNone(real_git)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            git_mode = tmp_path / "git_mode"
            py_mode = tmp_path / "py_mode"
            ready_file = tmp_path / "ready"

            stub_git = bin_dir / "git"
            stub_git.write_text(
                "#!/bin/sh\n"
                f"REAL_GIT={real_git!r}\n"
                f"MODE=$(cat {str(git_mode)!r} 2>/dev/null || echo fail)\n"
                f"BENCH={roster.MARTIAN_COMMIT!r}\n"
                "case \"$*\" in\n"
                "    *\"/martian fetch\"*)\n"
                "        if [ \"$MODE\" = fail ]; then\n"
                "            echo 'simulated fetch error' >&2\n"
                "            exit 1\n"
                "        fi\n"
                "        exit 0\n"
                "        ;;\n"
                "    *\"/martian checkout\"*)\n"
                "        mkdir -p \"$2/offline\"\n"
                "        exit 0\n"
                "        ;;\n"
                "    *\"/martian rev-parse HEAD\"*)\n"
                "        printf '%s\\n' \"$BENCH\"\n"
                "        exit 0\n"
                "        ;;\n"
                "esac\n"
                "exec \"$REAL_GIT\" \"$@\"\n",
                encoding="utf-8",
            )
            stub_git.chmod(0o755)

            stub_uv = bin_dir / "uv"
            stub_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub_uv.chmod(0o755)

            # Wrapper for python3 that can pause inside RESOLVE_PY (immediately after MKDIR_PY created
            # the directory and BEFORE `created=$work` is assigned) so we can deliver HUP/INT/TERM right
            # in the post-mkdir window.
            stub_py = bin_dir / "python3"
            stub_py.write_text(
                f"#!{real_python}\n"
                "import os, sys, time\n"
                f"mode_path = {str(py_mode)!r}\n"
                f"ready_path = {str(ready_file)!r}\n"
                "mode = open(mode_path).read().strip() if os.path.exists(mode_path) else 'normal'\n"
                "if mode == 'fixed_token' and len(sys.argv) >= 3 and sys.argv[1] == '-c' and 'token_hex' in sys.argv[2]:\n"
                "    print('a1b2c3d4' * 4)\n"
                "    sys.exit(0)\n"
                "if mode == 'pause_resolve' and len(sys.argv) == 3 and sys.argv[1] == '-':\n"
                "    code = sys.stdin.read()\n"
                "    if 'realpath' in code:\n"
                "        open(ready_path, 'w').close()\n"
                "        time.sleep(30)\n"
                "    exec(compile(code, '<stdin>', 'exec'), {'__name__': '__main__'})\n"
                "    sys.exit(0)\n"
                "if mode == 'pause_after_mkdir' and len(sys.argv) == 4 and sys.argv[1] == '-':\n"
                "    code = sys.stdin.read()\n"
                "    if 'os.mkdir' in code:\n"
                "        code = code.replace(\n"
                "            'marker = os.path.join(target, \".assay-prepare-owner\")',\n"
                "            f'open({ready_path!r}, \"w\").close()\\n__import__(\"time\").sleep(0.35)\\nmarker = os.path.join(target, \".assay-prepare-owner\")',\n"
                "            1,\n"
                "        )\n"
                "    sys.argv = sys.argv[1:]\n"
                "    exec(compile(code, '<stdin>', 'exec'), {'__name__': '__main__'})\n"
                "    sys.exit(0)\n"
                "if mode in ('fail_open', 'race_marker') and len(sys.argv) == 4 and sys.argv[1] == '-':\n"
                "    code = sys.stdin.read()\n"
                "    if 'os.mkdir' in code:\n"
                "        if mode == 'fail_open':\n"
                "            hook = 'import os as _os; _orig_open = _os.open\\n'\n"
                "            hook += 'def _bad_open(*a, **k): raise OSError(\"disk full\")\\n'\n"
                "            hook += '_os.open = _bad_open\\n'\n"
                "        else:\n"
                "            hook = 'import os as _os; _orig_mkdir = _os.mkdir\\n'\n"
                "            hook += 'def _raced_mkdir(p):\\n  _orig_mkdir(p)\\n  open(_os.path.join(p, \".assay-prepare-owner\"), \"wb\").write(b\"raced\")\\n'\n"
                "            hook += '_os.mkdir = _raced_mkdir\\n'\n"
                "        code = hook + code\n"
                "    sys.argv = sys.argv[1:]\n"
                "    exec(compile(code, '<stdin>', 'exec'), {'__name__': '__main__'})\n"
                "    sys.exit(0)\n"
                f"os.execv({real_python!r}, [{real_python!r}, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            stub_py.chmod(0o755)

            sub_env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")

            # 1. Finding 1: target name ending in one or two newlines while sibling without newline exists.
            sibling = tmp_path / "run"
            sibling.mkdir()
            keep = sibling / "precious.txt"
            keep.write_text("do-not-delete", encoding="utf-8")

            py_mode.write_text("normal", encoding="utf-8")
            git_mode.write_text("fail", encoding="utf-8")
            for suffix in ("\n", "\n\n"):
                nl_target = tmp_path / f"run{suffix}"
                res_fail = subprocess.run(
                    ["sh", str(prepare), str(nl_target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                    env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                )
                self.assertNotEqual(res_fail.returncode, 0)
                self.assertFalse(nl_target.exists(), f"failed prepare must clean up {nl_target!r}")
                self.assertTrue(sibling.is_dir(), "sibling without trailing newline must never be deleted")
                self.assertEqual(sorted(p.name for p in sibling.iterdir()), ["precious.txt"])
                self.assertEqual(keep.read_text(encoding="utf-8"), "do-not-delete")

            # 2. Finding 1 (success path): target ending in newline writes into exact target and leaves sibling untouched.
            git_mode.write_text("ok", encoding="utf-8")
            nl_ok = tmp_path / "run\n"
            res_ok = subprocess.run(
                ["sh", str(prepare), str(nl_ok), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertTrue((nl_ok / "assay-pin.json").is_file())
            self.assertTrue((nl_ok / "reviewer.json").is_file())
            self.assertFalse((nl_ok / ".assay-prepare-owner").exists(), "ownership marker must be removed once armed")
            self.assertEqual(sorted(p.name for p in sibling.iterdir()), ["precious.txt"])
            shutil.rmtree(nl_ok)

            # 3. Finding 5: HUP/INT/TERM arriving right after MKDIR_PY creates target (during RESOLVE_PY, BEFORE
            #    created=$work is set) AND while MKDIR_PY itself finishes with signals blocked both clean up target
            #    and let an immediate retry at the same path succeed.
            race_target = tmp_path / "race-run"
            seen_tokens = []
            for mode_name in ("pause_resolve", "pause_after_mkdir"):
                py_mode.write_text(mode_name, encoding="utf-8")
                for sig, expected_rc in ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
                    ready_file.unlink(missing_ok=True)
                    proc = subprocess.Popen(
                        ["sh", str(prepare), str(race_target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                        env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    try:
                        deadline = time.monotonic() + 15.0
                        while not ready_file.exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        self.assertTrue(ready_file.exists(), f"did not reach {mode_name} for {sig}")
                        self.assertTrue(race_target.exists())
                        marker_path = race_target / ".assay-prepare-owner"
                        if mode_name == "pause_resolve":
                            self.assertTrue(marker_path.is_file())
                            tok = marker_path.read_text(encoding="ascii")
                            self.assertRegex(tok, r"^[0-9a-f]{32}$")
                            seen_tokens.append(tok)
                        else:
                            self.assertFalse(marker_path.exists())
                        os.killpg(proc.pid, sig)
                        _, err = proc.communicate(timeout=15)
                    finally:
                        if proc.poll() is None:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait(timeout=5)
                    self.assertEqual(proc.returncode, expected_rc, f"mode={mode_name} sig={sig} err={err!r}")
                    self.assertFalse(race_target.exists(), f"target leaked on {mode_name}/{sig}")

            # Retrying at the exact same path succeeds after post-mkdir interruption.
            py_mode.write_text("normal", encoding="utf-8")
            res_retry = subprocess.run(
                ["sh", str(prepare), str(race_target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertEqual(res_retry.returncode, 0, res_retry.stderr)
            self.assertTrue((race_target / "assay-pin.json").is_file())

            # 4. Pre-existing targets (empty dir, dir containing a stale .assay-prepare-owner marker, or symlink
            #    with/without trailing slash) fail at mkdir and are never deleted.
            stale_dir = tmp_path / "preexisting-with-marker"
            stale_dir.mkdir()
            (stale_dir / ".assay-prepare-owner").write_text("old-unrelated-token", encoding="utf-8")
            res_stale = subprocess.run(
                ["sh", str(prepare), str(stale_dir), "--provider", "claude", "--model", "claude-sonnet-5-5"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_stale.returncode, 0)
            self.assertTrue(stale_dir.is_dir())
            self.assertEqual((stale_dir / ".assay-prepare-owner").read_text(encoding="utf-8"), "old-unrelated-token")

            real_dir = tmp_path / "real-target"
            real_dir.mkdir()
            (real_dir / "keep.txt").write_text("safe", encoding="utf-8")
            sym_dir = tmp_path / "sym-target"
            sym_dir.symlink_to(real_dir)
            self.assertEqual(len(set(seen_tokens)), len(seen_tokens), "each invocation must mint a fresh random owner token")
            for sym_arg in (str(sym_dir), f"{sym_dir}/"):
                res_sym = subprocess.run(
                    ["sh", str(prepare), sym_arg, "--provider", "claude", "--model", "claude-sonnet-5-5"],
                    env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                )
                self.assertNotEqual(res_sym.returncode, 0)
                self.assertTrue(sym_dir.is_symlink())
                self.assertTrue((real_dir / "keep.txt").is_file())

            # 5. Binary (non-UTF-8) stale marker never crashes CLEAN_PY with UnicodeDecodeError.
            bin_stale = tmp_path / "binary-marker-dir"
            bin_stale.mkdir()
            (bin_stale / ".assay-prepare-owner").write_bytes(b"\xff\xfe\x00\x80")
            res_bin = subprocess.run(
                ["sh", str(prepare), str(bin_stale), "--provider", "claude", "--model", "claude-sonnet-5-5"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_bin.returncode, 0)
            self.assertTrue(bin_stale.is_dir())
            self.assertNotIn("UnicodeDecodeError", res_bin.stderr)

            # 6. Defense-in-depth symlink checks in CLEAN_PY even if a matching token were present:
            #    symlink target (with or without trailing slash) and symlink .assay-prepare-owner never delete target.
            fixed = "a1b2c3d4" * 4
            py_mode.write_text("fixed_token", encoding="utf-8")
            (real_dir / ".assay-prepare-owner").write_text(fixed, encoding="ascii")
            for sym_arg in (str(sym_dir), f"{sym_dir}/"):
                res_sym_tok = subprocess.run(
                    ["sh", str(prepare), sym_arg, "--provider", "claude", "--model", "claude-sonnet-5-5"],
                    env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                )
                self.assertNotEqual(res_sym_tok.returncode, 0)
                self.assertTrue(sym_dir.is_symlink(), f"symlink {sym_arg!r} must not be deleted")
                self.assertTrue((real_dir / "keep.txt").is_file(), f"target of {sym_arg!r} must not be deleted")

            ext_tok = tmp_path / "external-token.txt"
            ext_tok.write_text(fixed, encoding="ascii")
            marker_sym_dir = tmp_path / "marker-sym-dir"
            marker_sym_dir.mkdir()
            (marker_sym_dir / ".assay-prepare-owner").symlink_to(ext_tok)
            res_msym = subprocess.run(
                ["sh", str(prepare), str(marker_sym_dir), "--provider", "claude", "--model", "claude-sonnet-5-5"],
                env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            self.assertNotEqual(res_msym.returncode, 0)
            self.assertTrue(marker_sym_dir.is_dir(), "O_NOFOLLOW must refuse symlink ownership marker")

            # 7. MKDIR_PY O_EXCL and rollback: marker creation failure or raced pre-existing marker rolls back target.
            git_mode.write_text("ok", encoding="utf-8")
            for fail_mode, name, expected_err in (
                ("fail_open", "rollback-open", "disk full"),
                ("race_marker", "rollback-race", "FileExistsError"),
            ):
                py_mode.write_text(fail_mode, encoding="utf-8")
                rb_target = tmp_path / name
                res_rb = subprocess.run(
                    ["sh", str(prepare), str(rb_target), "--provider", "claude", "--model", "claude-sonnet-5-5", "--", "--help"],
                    env=sub_env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                )
                self.assertNotEqual(res_rb.returncode, 0, f"{fail_mode} must fail")
                self.assertIn(expected_err, res_rb.stderr)
                self.assertFalse(rb_target.exists(), f"{fail_mode} must remove {rb_target} during rollback")


class Runner(unittest.TestCase):
    @staticmethod
    @contextlib.contextmanager
    def patch_runner_procs(handler):
        """Intercept `run.procgroup.start` while keeping `run._run_cancellable`'s `_STOP_LOCK` + `stop` check live."""
        real_start = run.procgroup.start
        real_stop = run.procgroup.stop
        real_forget = run.procgroup.forget

        def real_run(cmd, timeout=None, grace=10.0, **kwargs):
            child = real_start(cmd, **kwargs)
            try:
                return child.wait(timeout)
            finally:
                try:
                    real_stop(child, grace)
                finally:
                    real_forget(child)

        class _FakeChild:
            def __init__(self, cmd, kwargs):
                self._cmd = cmd
                self._kwargs = kwargs

            def wait(self, timeout=None):
                return handler(self._cmd, timeout=timeout, **self._kwargs)

        def fake_start(cmd, **kwargs):
            return _FakeChild(cmd, kwargs)

        def fake_stop(child, grace=10.0):
            if not isinstance(child, _FakeChild):
                return real_stop(child, grace)

        def fake_forget(child):
            if not isinstance(child, _FakeChild):
                return real_forget(child)

        with patch.object(run.procgroup, "start", side_effect=fake_start), \
                patch.object(run.procgroup, "stop", side_effect=fake_stop), \
                patch.object(run.procgroup, "forget", side_effect=fake_forget):
            yield real_run

    def tearDown(self):
        # The runner keeps its roster, its reviewer, tier, limit, pin, and stop flag in module globals.
        run.cases.clear()
        run.stop.clear()
        run.tier = run.limit = run.pin = None

    @staticmethod
    def frozen(folder, reviewer, frozen=None):
        """A run directory frozen for one reviewer, with no review yet."""
        frozen = reviewer if frozen is None else frozen
        pkg_dir = folder / "reviewer/src/cursor_pr"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        init_bytes = b""
        (pkg_dir / "__init__.py").write_bytes(init_bytes)
        init_blob = hashlib.sha1(b"blob 0\0" + init_bytes).hexdigest()
        pin_data = {"commit": "c" * 40, "tag": None, "blobs": {"__init__.py": init_blob}}
        pin_text = json.dumps(pin_data)
        (folder / "assay-pin.json").write_text(pin_text)
        (folder / "manifest.json").write_text(json.dumps([{}] * 50))
        (folder / "golden.json").write_text(json.dumps([]))
        (folder / "overlap.json").write_text(json.dumps({"checked": False, "rosters": [], "overlapping": [], "overlap_free": None}))
        for name, data in (("freeze.json", {"cases": 50, "tier": "regular", "reviewer": frozen, "reviewer_label": "Claude Code",
                                            "assay_pin_sha256": hashlib.sha256(pin_text.encode()).hexdigest(),
                                            "manifest_sha256": hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest(),
                                            "golden_sha256": hashlib.sha256((folder / "golden.json").read_bytes()).hexdigest(),
                                            "overlap_sha256": hashlib.sha256((folder / "overlap.json").read_bytes()).hexdigest(),
                                            "benchmark_sha256": {}}),
                           ("reviewer.json", reviewer)):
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

    def test_a_run_whose_assay_pin_differs_from_the_freeze_is_refused(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), patch.object(run, "review") as review, \
                patch.object(sys, "argv", ["run.py"]):
            self.frozen(Path(tmp), sonnet)
            fr = json.loads((Path(tmp) / "freeze.json").read_text())
            fr["assay_commit"] = "a" * 40
            (Path(tmp) / "freeze.json").write_text(json.dumps(fr))
            with self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertIn("assay-pin.json differs from the frozen Assay revision", str(stopped.exception))
            review.assert_not_called()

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
        git_cmds = []
        environments = []
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        def start(args, **options):
            if args[0] == "git":
                git_cmds.append(args)
                self.assertIs(options["env"], run.env)
            else:
                started.append(args)
                environments.append(options["env"])
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            self.frozen(Path(tmp), sonnet)
            run.stop.clear()
            with patch.object(run, "root", Path(tmp)), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    patch.object(run, "cases", [case]), patch.object(run, "fetch"), \
                    self.patch_runner_procs(start):
                run.review(0)
            self.assertTrue(all(cmd[1:5] == ["-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0"] for cmd in git_cmds))
            self.assertEqual([cmd[7] for cmd in git_cmds], ["init", "merge-base", "worktree", "diff"])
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
            if args[0] == "git":
                return 0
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
                    patch.object(run.procgroup, "exit_on_signals"), self.patch_runner_procs(start), \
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
            freeze["assay_commit"] = "c" * 40
            freeze["manifest_sha256"] = sha((run / "manifest.json").read_text())
            freeze["golden_sha256"] = sha((run / "golden.json").read_text())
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
            return 0
        case = {"nwo": "ai-code-review-evaluation/sentry-greptile", "base": "a" * 40, "head": "b" * 40}
        run.fetch(git, case)
        self.assertEqual(calls, [
            ("remote", "add", "origin", "https://github.com/ai-code-review-evaluation/sentry-greptile.git"),
            ("fetch", "--filter=blob:none", "--no-tags", "origin",
             f"+{'a' * 40}:refs/cache/{'a' * 40}", f"+{'b' * 40}:refs/cache/{'b' * 40}"),
        ])
        # Cached reuse: skips already-present commits and fetches only missing ones.
        cached_calls = []
        def git_cached(*args, check=True):
            cached_calls.append(args)
            rc = 0
            if args[:3] == ("--no-lazy-fetch", "cat-file", "-e"):
                rc = 0 if args[3].startswith("a" * 40) else 1
            if check and rc:
                raise subprocess.CalledProcessError(rc, ("git", *args))
            return rc
        run.fetch(git_cached, case, cached=True)
        self.assertEqual(cached_calls, [
            ("remote", "get-url", "origin"),
            ("remote", "set-url", "origin", "https://github.com/ai-code-review-evaluation/sentry-greptile.git"),
            ("--no-lazy-fetch", "rev-parse", "--git-dir"),
            ("--no-lazy-fetch", "cat-file", "-e", f"{'a' * 40}^{{commit}}"),
            ("--no-lazy-fetch", "cat-file", "-e", f"{'b' * 40}^{{commit}}"),
            ("fetch", "--filter=blob:none", "--no-tags", "origin", f"+{'b' * 40}:refs/cache/{'b' * 40}"),
        ])
        # Older Git lacking --no-lazy-fetch: falls back to offline show-ref refs/cache/<sha> without refetching cached commits.
        old_git_calls = []
        def git_no_flag(*args, check=True):
            old_git_calls.append(args)
            rc = 0
            if args[0] == "--no-lazy-fetch":
                rc = 129
            elif args[:3] == ("show-ref", "--verify", "-q"):
                rc = 0 if args[3].endswith("a" * 40) else 1
            if check and rc:
                raise subprocess.CalledProcessError(rc, ("git", *args))
            return rc
        run.fetch(git_no_flag, case, cached=True)
        self.assertEqual(old_git_calls, [
            ("remote", "get-url", "origin"),
            ("remote", "set-url", "origin", "https://github.com/ai-code-review-evaluation/sentry-greptile.git"),
            ("--no-lazy-fetch", "rev-parse", "--git-dir"),
            ("show-ref", "--verify", "-q", f"refs/cache/{'a' * 40}"),
            ("show-ref", "--verify", "-q", f"refs/cache/{'b' * 40}"),
            ("fetch", "--filter=blob:none", "--no-tags", "origin", f"+{'b' * 40}:refs/cache/{'b' * 40}"),
        ])
        # Identical base and head deduplicates to a single refspec.
        same_calls = []
        run.fetch(lambda *a, check=True: (same_calls.append(a), 0)[1],
                  {"nwo": "ai-code-review-evaluation/sentry-greptile", "base": "c" * 40, "head": "c" * 40})
        self.assertEqual(same_calls[-1],
                         ("fetch", "--filter=blob:none", "--no-tags", "origin", f"+{'c' * 40}:refs/cache/{'c' * 40}"))


    def test_runner_verifies_existing_candidates_before_skipping_on_resume(self):
        # Finding 7 (broken resume) + Finding 8 (explicit validation instead of assert in run.review).
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        agent = review_output.agent_name("regular", sonnet["model"])
        case = {"nwo": "octo/cat", "pr_number": 7, "base": "a" * 40, "head": "b" * 40}
        key = export.key_of(case)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.frozen(folder, sonnet)
            (folder / "manifest.json").write_text(json.dumps([case]))
            (folder / "assay-pin.json").write_text(json.dumps(PIN))
            report = {
                "state": "reviewed",
                "findings": [{"path": "src/a.py", "line": 3, "title": "Bug", "message": "Fix it."}],
                "benchmark": {"assay_commit": PIN["commit"], "assay_tag": PIN["tag"],
                              "model": sonnet["model"], "requested_tier": "regular"},
            }
            review_output.record_review(folder / "regular", key, report,
                                        {"repo": case["nwo"], "base": case["base"], "head": case["head"], "pr_number": 7}, agent)
            findings_path = folder / "regular/findings" / f"{key}.json"
            attempt_id = json.loads(findings_path.read_text())["receipt_attempt"]
            attempt_path = folder / "regular/attempts" / key / f"{attempt_id}.json"

            # 1. Valid existing candidate + receipt is verified and skipped without calling git or review.py.
            run.cases[:] = [case]
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "pin", PIN), \
                    patch.object(run.procgroup, "start") as proc_run, patch.object(run.subprocess, "run") as git_run:
                run.review(0)
            proc_run.assert_not_called()
            git_run.assert_not_called()

            # 2. Deleting the attempt receipt makes resume REFUSE to skip and report both artifact paths.
            saved_attempt = attempt_path.read_bytes()
            attempt_path.unlink()
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "pin", PIN), \
                    patch.object(run.procgroup, "start") as proc_run, self.assertRaises(RuntimeError) as err:
                run.review(0)
            self.assertIn(f"regular/findings/{key}.json", str(err.exception))
            self.assertIn(f"regular/attempts/{key}/{attempt_id}.json", str(err.exception))
            self.assertTrue(run.stop.is_set())
            proc_run.assert_not_called()

            # 3. Corrupted receipt bytes also refuse to skip and name the artifacts needing recovery.
            attempt_path.write_text("{corrupt")
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "pin", PIN), \
                    self.assertRaises(RuntimeError) as err2:
                run.review(0)
            self.assertIn(f"regular/findings/{key}.json", str(err2.exception))
            self.assertIn(f"regular/attempts/{key}/{attempt_id}.json", str(err2.exception))

            # 4. Restored receipt but mismatched frozen reviewer model refuses to skip.
            attempt_path.write_bytes(saved_attempt)
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", {"provider": "claude", "model": "opus"}), \
                    patch.object(run, "tier", "regular"), patch.object(run, "pin", PIN), \
                    self.assertRaises(RuntimeError) as err3:
                run.review(0)
            self.assertIn("not 'opus'", str(err3.exception))

            # 5. Invalid case repository/revision is rejected with ValueError even under python -O
            # and sets run.stop immediately inside the worker.
            bad_case = {"nwo": "bad repo", "pr_number": 7, "base": "not-a-sha", "head": "b" * 40}
            run.cases[:] = [bad_case]
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "pin", PIN), \
                    self.assertRaises(ValueError):
                run.review(0)
            self.assertTrue(run.stop.is_set())
            run.cases.clear()

    def test_runner_cancels_git_via_procgroup_and_sets_stop_on_worker_failure(self):
        # Findings 2 & 4 (c11): git subprocesses run under procgroup (so stop_all kills a slow fetch
        # promptly without waiting 900s), and any worker failure (including git fetch/checkout errors)
        # sets `run.stop` before another queued case can reach a paid review.
        import threading
        import time
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        case0 = {"nwo": "octo/cat", "pr_number": 1, "base": "a" * 40, "head": "b" * 40}
        case1 = {"nwo": "octo/cat", "pr_number": 2, "base": "c" * 40, "head": "d" * 40}

        # 1. Real subprocess interruption: a hanging `git fetch` is stopped promptly by procgroup.stop_all().
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            started_flag = Path(tmp, "fetch-started")
            fake_git = bin_dir / "git"
            fake_git.write_text(
                "#!/bin/sh\n"
                'for arg in "$@"; do\n'
                '  if [ "$arg" = "fetch" ]; then\n'
                f"    echo $$ > {str(started_flag)!r}\n"
                "    exec sleep 30\n"
                "  fi\n"
                "done\n"
                "exit 0\n"
            )
            fake_git.chmod(0o755)
            test_env = dict(run.env, PATH=f"{bin_dir}:{run.env.get('PATH', '')}")
            run.cases[:] = [case0]
            run.stop.clear()
            run.procgroup._closed = False
            errors = []

            def worker():
                try:
                    run.review(0)
                except BaseException as exc:
                    errors.append(exc)

            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    patch.object(run, "env", test_env):
                t = threading.Thread(target=worker)
                t.start()
                deadline = time.monotonic() + 10.0
                while not started_flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started_flag.exists(), "fake git fetch did not start")
                t0 = time.monotonic()
                run.stop.set()
                run.procgroup.stop_all(grace=1.0)
                t.join(timeout=5.0)
                elapsed = time.monotonic() - t0
            run.procgroup._closed = False
            self.assertFalse(t.is_alive(), "worker stayed blocked after procgroup.stop_all()")
            self.assertLess(elapsed, 4.0)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], subprocess.CalledProcessError)

        # 2. A git fetch failure sets `run.stop` inside the worker, preventing queued case 1 from starting.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)
            calls = []

            def fake_procgroup_run(cmd, **kwargs):
                calls.append(cmd)
                # Ensure stderr is NOT a pipe (no child.wait() pipe deadlock).
                if cmd[0] == "git":
                    self.assertNotEqual(kwargs.get("stderr"), subprocess.PIPE)
                    self.assertNotEqual(kwargs.get("stdout"), subprocess.PIPE)
                    if "fetch" in cmd:
                        kwargs["stderr"].write(b"fatal: simulated fetch error\n")
                        kwargs["stderr"].flush()
                        return 128
                return 0

            run.cases[:] = [case0, case1]
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    self.patch_runner_procs(fake_procgroup_run):
                with self.assertRaises(subprocess.CalledProcessError) as err:
                    run.review(0)
                self.assertIn("simulated fetch error", err.exception.stderr)
                self.assertTrue(run.stop.is_set())
                before = len(calls)
                run.review(1)
                self.assertEqual(len(calls), before)

        # 3. A git checkout failure also sets `run.stop` inside the worker before returning.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)

            def fail_checkout(cmd, **kwargs):
                if cmd[0] == "git" and "worktree" in cmd and "add" in cmd:
                    return 1
                return 0

            run.cases[:] = [case0, case1]
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    self.patch_runner_procs(fail_checkout):
                with self.assertRaises(subprocess.CalledProcessError):
                    run.review(0)
                self.assertTrue(run.stop.is_set())

        # 4. If `run.stop` is set mid-fetch by another worker, subsequent git steps and review.py are skipped.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)
            seen_cmds = []

            def stop_on_fetch(cmd, **kwargs):
                seen_cmds.append(cmd)
                if cmd[0] == "git" and "fetch" in cmd:
                    run.stop.set()
                return 0

            run.cases[:] = [case0]
            run.stop.clear()
            with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                    patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                    self.patch_runner_procs(stop_on_fetch):
                run.review(0)
            self.assertFalse(any("merge-base" in cmd or ("worktree" in cmd and "add" in cmd) or cmd[0] == sys.executable for cmd in seen_cmds))
            run.cases.clear()
            run.stop.clear()


    def test_runner_checks_full_freeze_before_launching_any_review(self):
        # Finding 1 (c13): run.main() verifies golden.json, overlap.json, and frozen benchmark files
        # up front (reading freeze.json and manifest.json once each) before login or any review.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.frozen(folder, sonnet)
            bm_file = folder / "martian/offline/analysis/score_profiles.py"
            bm_file.parent.mkdir(parents=True)
            bm_file.write_text("# frozen scorer\n")
            bm_sha = hashlib.sha256(bm_file.read_bytes()).hexdigest()
            fr = json.loads((folder / "freeze.json").read_text())
            fr["benchmark_sha256"] = {"offline/analysis/score_profiles.py": bm_sha}
            (folder / "freeze.json").write_text(json.dumps(fr))

            def run_expect_refusal(expected_substr):
                run.cases.clear()
                with patch.object(run, "root", folder), \
                        patch.object(run, "signed_in") as login, \
                        patch.object(run, "review") as rev, \
                        patch.object(sys, "argv", ["run.py"]), \
                        self.assertRaises(SystemExit) as stopped:
                    run.main()
                self.assertIn("this run's freeze check failed", str(stopped.exception.code))
                self.assertIn(expected_substr, str(stopped.exception.code))
                login.assert_not_called()
                rev.assert_not_called()
                self.assertFalse((folder / "review.lock").exists())

            # 1. Edited golden.json refused before login/review.
            orig_golden = (folder / "golden.json").read_text()
            (folder / "golden.json").write_text(json.dumps([{"index": 0}]))
            run_expect_refusal("golden links differ from the freeze")
            (folder / "golden.json").write_text(orig_golden)

            # 2. Edited overlap.json refused before login/review.
            orig_overlap = (folder / "overlap.json").read_text()
            (folder / "overlap.json").write_text(json.dumps({"checked": True}))
            run_expect_refusal("overlap check differs from the freeze")
            (folder / "overlap.json").write_text(orig_overlap)

            # 3. Edited frozen benchmark file refused before login/review.
            orig_bm = bm_file.read_text()
            bm_file.write_text("# edited scorer\n")
            run_expect_refusal("score_profiles.py differs from the freeze")
            bm_file.unlink()
            run_expect_refusal("score_profiles.py differs from the freeze")
            bm_file.write_text(orig_bm)
            # 3b. Non-dict benchmark_sha256 in freeze.json is refused cleanly before login/review.
            orig_fr = (folder / "freeze.json").read_text()
            (folder / "freeze.json").write_text(json.dumps(dict(fr, benchmark_sha256=None)))
            run_expect_refusal("freeze holds no benchmark digests")
            (folder / "freeze.json").write_text(orig_fr)

            # 4. Restored inputs pass and freeze.json is read only once.
            freeze_reads = []
            orig_read_text = Path.read_text
            def count_freeze(path_obj, *args, **kwargs):
                if path_obj == folder / "freeze.json":
                    freeze_reads.append(path_obj)
                return orig_read_text(path_obj, *args, **kwargs)
            run.cases.clear()
            with patch.object(run, "root", folder), \
                    patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), \
                    patch.object(run, "review") as rev, \
                    patch.object(sys, "argv", ["run.py", "0"]), \
                    patch.object(Path, "read_text", count_freeze):
                run.main()
            self.assertEqual((len(freeze_reads), rev.call_count), (1, 1))

    def test_runner_reuses_per_repo_bare_cache_with_disposable_worktrees(self):
        # Finding 5 (c13): real Git end-to-end test verifying a shared per-repository bare cache under
        # `<run>/.git-cache/`, refs/cache/<sha> anchoring for delta fetches, disposable detached
        # worktrees that pass `checkout_holds`, cleanup even after procgroup shutdown, and slug uniqueness.
        self.assertNotEqual(run.repo_cache_slug("a_b/c"), run.repo_cache_slug("a/b_c"))
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        git_env = {"PATH": os.environ["PATH"], "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp, "origin.git")
            seed = Path(tmp, "seed")
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)
            subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=git_env)
            subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, env=git_env)
            shas = []
            for i in range(6):
                (seed / f"file_{i}.txt").write_text(f"line {i}\n" * 20)
                subprocess.run(["git", "-C", str(seed), "add", "."], check=True, env=git_env)
                subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", f"commit {i}"], check=True, env=git_env)
                shas.append(subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True, env=git_env).strip())
            subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowFilter", "true"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True, env=git_env)

            case0 = {"nwo": "grafana/grafana", "pr_number": 10, "base": shas[1], "head": shas[3]}
            case1 = {"nwo": "grafana/grafana", "pr_number": 11, "base": shas[3], "head": shas[5]}
            observed = []
            fetches = []
            real_run_box = [None]

            def intercept(cmd, **kwargs):
                if cmd[0] == "git":
                    if "fetch" in cmd:
                        fetches.append(cmd)
                    return real_run_box[0](cmd, **kwargs)
                # review.py invocation: inspect the disposable worktree while it is live.
                idx = int(cmd[2])
                wt = Path(cmd[4])
                observed.append({
                    "index": idx,
                    "wt": wt,
                    "dotgit_is_file": (wt / ".git").is_file(),
                    "checkout_holds": review_output.checkout_holds(wt, run.cases[idx]),
                })
                # On case 1, simulate procgroup being closed during review to verify finally cleanup still works.
                if idx == 1:
                    run.procgroup._closed = True
                return 0

            run.cases[:] = [case0, case1]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "repo_url", return_value=f"file://{origin}"), \
                        self.patch_runner_procs(intercept) as real_procgroup_run, \
                        contextlib.redirect_stdout(io.StringIO()):
                    real_run_box[0] = real_procgroup_run
                    run.review(0)
                    # Simulate a stale worktree entry left by a SIGKILL'd worker before case 1 runs.
                    orphan = folder / ".git-cache" / f"{run.repo_cache_slug('grafana/grafana')}.git" / "worktrees" / "stale-worker"
                    orphan.mkdir(parents=True, exist_ok=True)
                    (orphan / "gitdir").write_text(str(Path(tmp) / "gone-worktree/.git") + "\n")
                    (orphan / "HEAD").write_text(shas[3] + "\n")
                    run.review(1)
            finally:
                run.procgroup._closed = False
                run.cases.clear()
                run.stop.clear()

            # Both cases ran in disposable worktrees (`.git` file) that passed `checkout_holds`, then were removed.
            self.assertEqual(len(observed), 2)
            for row in observed:
                self.assertTrue(row["dotgit_is_file"], row)
                self.assertTrue(row["checkout_holds"], row)
                self.assertFalse(row["wt"].exists(), row)
            # One shared bare cache was created and anchored fetched commits under refs/cache/<sha>.
            slug = run.repo_cache_slug("grafana/grafana")
            cache = folder / ".git-cache" / f"{slug}.git"
            self.assertTrue((cache / "HEAD").exists())
            self.assertTrue((cache / "refs/cache" / shas[3]).exists())
            self.assertTrue((cache / "refs/cache" / shas[5]).exists())
            # Case 1 already had shas[3] in cache so its fetch requested ONLY shas[5]!
            self.assertEqual(len(fetches), 2)
            self.assertTrue(any(shas[1] in arg for arg in fetches[0]) and any(shas[3] in arg for arg in fetches[0]))
            self.assertFalse(any(shas[3] in arg for arg in fetches[1]))
            self.assertTrue(any(shas[5] in arg for arg in fetches[1]))
            # Both disposable worktrees were cleanly deregistered from the shared cache (even when procgroup closed).
            wt_dir = cache / "worktrees"
            self.assertEqual(list(wt_dir.iterdir()) if wt_dir.exists() else [], [])


    def test_runner_warm_cache_offline_fallback_without_no_lazy_fetch(self):
        # Finding 2 (c14): on Git versions lacking --no-lazy-fetch, a warm-cache resume falls back to
        # offline show-ref refs/cache/<sha> and succeeds even when the upstream remote is unreachable.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        git_env = {"PATH": os.environ["PATH"], "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp, "origin.git")
            seed = Path(tmp, "seed")
            folder = Path(tmp, "run")
            folder.mkdir()
            self.frozen(folder, sonnet)
            subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=git_env)
            subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, env=git_env)
            shas = []
            for i in range(4):
                (seed / f"file_{i}.txt").write_text(f"line {i}\n" * 10)
                subprocess.run(["git", "-C", str(seed), "add", "."], check=True, env=git_env)
                subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", f"commit {i}"], check=True, env=git_env)
                shas.append(subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True, env=git_env).strip())
            subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowFilter", "true"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True, env=git_env)

            case0 = {"nwo": "grafana/grafana", "pr_number": 10, "base": shas[1], "head": shas[3]}
            simulate_old_git = False
            fetches_phase2 = []
            reviewed_phase2 = []
            real_run_box = [None]

            def intercept(cmd, **kwargs):
                if cmd[0] == "git":
                    if simulate_old_git:
                        if "--no-lazy-fetch" in cmd:
                            return 129
                        if "fetch" in cmd:
                            fetches_phase2.append(cmd)
                    return real_run_box[0](cmd, **kwargs)
                if simulate_old_git:
                    reviewed_phase2.append(review_output.checkout_holds(Path(cmd[4]), case0))
                return 0

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "repo_url", return_value=f"file://{origin}"), \
                        self.patch_runner_procs(intercept) as real_procgroup_run, \
                        contextlib.redirect_stdout(io.StringIO()):
                    real_run_box[0] = real_procgroup_run
                    # Phase 1: warm the per-repo bare cache while origin is reachable.
                    run.review(0)
                    # Phase 2: remove origin completely (network outage) and simulate Git lacking --no-lazy-fetch.
                    shutil.rmtree(origin)
                    simulate_old_git = True
                    run.review(0)
            finally:
                run.cases.clear()
                run.stop.clear()

            self.assertEqual(fetches_phase2, [])
            self.assertEqual(reviewed_phase2, [True])

    def test_runner_sets_stop_before_lock_release_and_worktree_cleanup(self):
        # Finding 2 (c16): if Git fails after creating the worktree's .git file (or review.py raises
        # after checkout), `_review` must set `stop` BEFORE releasing `repo_cache_lock` and BEFORE
        # `finally` worktree cleanup runs, so another worker cannot pick up a queued paid review.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            (folder / "regular/findings").mkdir(parents=True)
            case0 = {"nwo": "octo/cat", "pr_number": 1, "base": "1" * 40, "head": "2" * 40}
            sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}

            # 1. Failure inside repo_cache_lock after worktree .git creation: stop must be set
            # BEFORE lock release AND BEFORE finally cleanup calls subprocess.run.
            lock_release_stop = []
            cleanup_stop = []
            real_lock = run.repo_cache_lock

            @contextlib.contextmanager
            def spy_lock(cache_dir, slug):
                with real_lock(cache_dir, slug):
                    try:
                        yield
                    finally:
                        lock_release_stop.append(run.stop.is_set())

            def fake_procgroup_git_fail(cmd, **kwargs):
                if cmd[0] == "git":
                    if "worktree" in cmd and "add" in cmd:
                        repo_dir = Path(cmd[-2])
                        repo_dir.mkdir(parents=True, exist_ok=True)
                        (repo_dir / ".git").write_text("gitdir: fake\n")
                        return 128
                    return 0
                raise AssertionError("review.py must not start after git failure")

            def spy_cleanup(cmd, **kwargs):
                cleanup_stop.append(run.stop.is_set())
                return subprocess.CompletedProcess(cmd, 0)

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "repo_cache_lock", spy_lock), \
                        self.patch_runner_procs(fake_procgroup_git_fail), \
                        patch.object(run.subprocess, "run", side_effect=spy_cleanup), \
                        self.assertRaises(subprocess.CalledProcessError):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            # First lock exit (during git worktree add failure) AND cleanup both saw stop already set.
            self.assertEqual(lock_release_stop, [True, True])
            self.assertEqual(cleanup_stop, [True])

            # 2. Failure after lock release (e.g. review.py TimeoutExpired): stop must be set BEFORE finally cleanup.
            cleanup_stop2 = []
            def fake_procgroup_review_timeout(cmd, **kwargs):
                if cmd[0] == "git":
                    if "worktree" in cmd and "add" in cmd:
                        repo_dir = Path(cmd[-2])
                        repo_dir.mkdir(parents=True, exist_ok=True)
                        (repo_dir / ".git").write_text("gitdir: fake\n")
                    return 0
                raise subprocess.TimeoutExpired(cmd, 2000)

            def spy_cleanup2(cmd, **kwargs):
                cleanup_stop2.append(run.stop.is_set())
                return subprocess.CompletedProcess(cmd, 0)

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        self.patch_runner_procs(fake_procgroup_review_timeout), \
                        patch.object(run.subprocess, "run", side_effect=spy_cleanup2), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaises(subprocess.TimeoutExpired):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertEqual(cleanup_stop2, [True])

    def test_runner_coordinates_subprocess_launch_with_stop_transition(self):
        # Finding 1 (c17): a sibling setting stop while another worker flushes its progress message
        # or approaches subprocess launch must prevent review.py from launching; launch and stop
        # synchronize on _STOP_LOCK without holding _STOP_LOCK across child.wait().
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "run")
            (folder / "regular/findings").mkdir(parents=True)
            case0 = {"nwo": "octo/cat", "pr_number": 1, "base": "1" * 40, "head": "2" * 40}
            sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}

            # 1. Sibling sets stop while worker is flushing its progress line before review.py launch.
            started_cmds = []
            cleaned_up = []

            class StoppingStdout(io.StringIO):
                def flush(self):
                    super().flush()
                    if self.getvalue():
                        run._signal_stop()

            def fake_proc(cmd, **kwargs):
                started_cmds.append(cmd)
                if cmd[0] == "git" and "worktree" in cmd and "add" in cmd:
                    repo_dir = Path(cmd[-2])
                    repo_dir.mkdir(parents=True, exist_ok=True)
                    (repo_dir / ".git").write_text("gitdir: fake\n")
                return 0

            def spy_cleanup(cmd, **kwargs):
                cleaned_up.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        self.patch_runner_procs(fake_proc), \
                        patch.object(run.subprocess, "run", side_effect=spy_cleanup), \
                        contextlib.redirect_stdout(StoppingStdout()):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertFalse(any(cmd[0] == sys.executable for cmd in started_cmds), started_cmds)
            self.assertEqual(len(cleaned_up), 1)

            # 2. _run_cancellable atomicity: _signal_stop blocks while procgroup.start is inside _STOP_LOCK,
            #    then completes immediately once procgroup.start returns and child.wait() begins.
            entered_start = threading.Event()
            release_start = threading.Event()
            entered_wait = threading.Event()
            release_wait = threading.Event()
            stop_finished = threading.Event()
            stopped_children = []
            forgotten_children = []

            class GatedChild:
                def wait(self, timeout=None):
                    entered_wait.set()
                    release_wait.wait(5.0)
                    return 0

            def gated_start(cmd, **kwargs):
                entered_start.set()
                release_start.wait(5.0)
                return GatedChild()

            def run_signal():
                run._signal_stop()
                stop_finished.set()

            run.stop.clear()
            rc_box = []
            with patch.object(run.procgroup, "start", side_effect=gated_start), \
                    patch.object(run.procgroup, "stop", side_effect=lambda c, *a, **k: stopped_children.append(c)), \
                    patch.object(run.procgroup, "forget", side_effect=lambda c: forgotten_children.append(c)):
                t_launch = threading.Thread(target=lambda: rc_box.append(run._run_cancellable(["echo"], timeout=5)))
                t_launch.start()
                self.assertTrue(entered_start.wait(5.0))
                t_stop = threading.Thread(target=run_signal)
                t_stop.start()
                # While gated_start holds _STOP_LOCK, _signal_stop cannot finish yet.
                self.assertFalse(stop_finished.wait(0.1))
                self.assertFalse(run.stop.is_set())
                # Releasing gated_start lets child.wait begin and releases _STOP_LOCK, so _signal_stop
                # completes immediately even while child.wait is still blocked!
                release_start.set()
                self.assertTrue(entered_wait.wait(5.0))
                self.assertTrue(stop_finished.wait(5.0))
                self.assertTrue(run.stop.is_set())
                release_wait.set()
                t_launch.join(5.0)
                t_stop.join(5.0)
            self.assertEqual(rc_box, [0])
            self.assertEqual(len(stopped_children), 1)
            self.assertEqual(len(forgotten_children), 1)

            # 3. Once stop is set, _run_cancellable returns None without calling procgroup.start.
            with patch.object(run.procgroup, "start") as start_mock:
                self.assertIsNone(run._run_cancellable(["echo"], timeout=5))
            start_mock.assert_not_called()

            # 4. If procgroup.stop raises during cleanup, procgroup.forget still runs.
            run.stop.clear()
            forgotten2 = []

            class FailingWaitChild:
                def wait(self, timeout=None):
                    raise subprocess.TimeoutExpired(["x"], 1)

            with patch.object(run.procgroup, "start", return_value=FailingWaitChild()), \
                    patch.object(run.procgroup, "stop", side_effect=RuntimeError("stop failed")), \
                    patch.object(run.procgroup, "forget", side_effect=lambda c: forgotten2.append(c)), \
                    self.assertRaises(RuntimeError):
                run._run_cancellable(["x"], timeout=1)
            self.assertEqual(len(forgotten2), 1)
            run.stop.clear()

            # 5. git() runs through _run_cancellable (acquires _STOP_LOCK before procgroup.start, forwards
            #    FETCH_SECONDS timeout, and skips launch cleanly if stop is set right before _run_cancellable).
            git_lock_states = []
            wait_timeouts = []

            class SpyChild:
                def __init__(self, cmd):
                    self.cmd = cmd

                def wait(self, timeout=None):
                    wait_timeouts.append((self.cmd[0], timeout))
                    return 0

            def spy_start(cmd, **kwargs):
                git_lock_states.append((cmd[0], run._STOP_LOCK.locked()))
                return SpyChild(cmd)

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run.procgroup, "start", side_effect=spy_start), \
                        patch.object(run.procgroup, "stop"), patch.object(run.procgroup, "forget"), \
                        contextlib.redirect_stdout(io.StringIO()):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertTrue(any(prog == "git" and locked for prog, locked in git_lock_states), git_lock_states)
            self.assertTrue(any(prog == sys.executable and locked for prog, locked in git_lock_states), git_lock_states)
            self.assertTrue(all(t == run.FETCH_SECONDS for prog, t in wait_timeouts if prog == "git"), wait_timeouts)
            self.assertTrue(all(t == 2000 for prog, t in wait_timeouts if prog == sys.executable), wait_timeouts)

            # 6. If stop is set right after git()'s fast check and before _run_cancellable (e.g. while opening
            #    err_path), git does not launch and returns 0 cleanly without raising CalledProcessError.
            orig_open = Path.open
            git_started_after_stop = []

            def open_and_stop(self_path, *a, **k):
                if self_path.name == "git.err":
                    run._signal_stop()
                return orig_open(self_path, *a, **k)

            run.cases[:] = [case0]
            run.stop.clear()
            buf_stopped = io.StringIO()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(Path, "open", open_and_stop), \
                        patch.object(run.procgroup, "start", side_effect=lambda cmd, **k: git_started_after_stop.append(cmd)), \
                        contextlib.redirect_stdout(buf_stopped):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertEqual(git_started_after_stop, [])
            # Because stop was already set before print(), no misleading progress message was printed.
            self.assertEqual(buf_stopped.getvalue(), "")

            # 7. Unreadable assay-pin.json on resume calls _signal_stop before raising RuntimeError.
            key0 = f"{case0['nwo'].replace('/', '_')}_{case0['pr_number']}-{case0['head'][:8]}"
            (folder / "regular/findings" / f"{key0}.json").write_text("{}")
            (folder / "assay-pin.json").write_text("{bad json")
            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "pin", None), \
                        self.assertRaises(RuntimeError):
                    run._review(0)
                self.assertTrue(run.stop.is_set())
            finally:
                run.cases.clear()
                run.stop.clear()

            # 8. Positive non-zero exit from review.py sets stop before finally cleanup and raises RuntimeError.
            (folder / "regular/findings" / f"{key0}.json").unlink()
            cleanup_on_rc = []

            def fail_review_rc(cmd, **kwargs):
                if cmd[0] == "git":
                    if "worktree" in cmd and "add" in cmd:
                        repo_dir = Path(cmd[-2])
                        repo_dir.mkdir(parents=True, exist_ok=True)
                        (repo_dir / ".git").write_text("gitdir: fake\n")
                    return 0
                return 1

            def spy_cleanup_rc(cmd, **kwargs):
                cleanup_on_rc.append(run.stop.is_set())
                return subprocess.CompletedProcess(cmd, 0)

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        self.patch_runner_procs(fail_review_rc), \
                        patch.object(run.subprocess, "run", side_effect=spy_cleanup_rc), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaises(RuntimeError) as err_rc:
                    run._review(0)
                self.assertIn("case 0 failed", str(err_rc.exception))
                self.assertTrue(run.stop.is_set())
                self.assertEqual(cleanup_on_rc, [True])
            finally:
                run.cases.clear()
                run.stop.clear()

            # 9. If stop is set before _review enters, it returns immediately without acquiring repo_cache_lock.
            fresh_folder = Path(tmp, "run-prestopped")
            (fresh_folder / "regular/findings").mkdir(parents=True)
            lock_calls = []

            @contextlib.contextmanager
            def spy_lock_never(cache_dir, slug):
                lock_calls.append(slug)
                yield

            run.cases[:] = [case0]
            run.stop.set()
            try:
                with patch.object(run, "root", fresh_folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "repo_cache_lock", spy_lock_never):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertEqual(lock_calls, [])

            # 10. If stop becomes set while waiting for repo_cache_lock, _review returns inside the lock
            #     without creating the bare cache directory.
            wait_folder = Path(tmp, "run-lockstop")
            (wait_folder / "regular/findings").mkdir(parents=True)

            @contextlib.contextmanager
            def lock_that_stops(cache_dir, slug):
                run._signal_stop()
                yield

            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", wait_folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "repo_cache_lock", lock_that_stops):
                    run._review(0)
            finally:
                run.cases.clear()
                run.stop.clear()
            self.assertFalse((wait_folder / ".git-cache").exists())

    def test_verify_existing_candidate_signals_stop_under_stop_lock(self):
        # Findings 3 & 5 (c18): verify_existing_candidate() must set `stop` via `_signal_stop()`
        # under `_STOP_LOCK` so a sibling inside `_run_cancellable()` cannot race with it and launch
        # a paid review after an invalid existing candidate stops the run.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        case = {"nwo": "octo/cat", "pr_number": 7, "base": "a" * 40, "head": "b" * 40}
        key = export.key_of(case)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.frozen(folder, sonnet)
            (folder / "manifest.json").write_text(json.dumps([case]))
            (folder / "assay-pin.json").write_text(json.dumps(PIN))
            findings_dir = folder / "regular/findings"
            findings_dir.mkdir(parents=True)
            findings_path = findings_dir / f"{key}.json"
            # Corrupt candidate JSON triggers the error path of verify_existing_candidate.
            findings_path.write_text("{corrupt")

            entered_verify = threading.Event()
            worker_done = threading.Event()
            worker_error = []
            orig_verify_candidate = run.verify_candidate

            def trace_verify(*args, **kwargs):
                entered_verify.set()
                return orig_verify_candidate(*args, **kwargs)

            def run_invalid_resume():
                try:
                    run.verify_existing_candidate(0, key, findings_path, PIN, sonnet["model"], expected_limit=None)
                except RuntimeError as err:
                    worker_error.append(err)
                finally:
                    worker_done.set()

            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "tier", "regular"),                         patch.object(run, "verify_candidate", trace_verify):
                    # Hold _STOP_LOCK as a sibling inside _run_cancellable() would.
                    with run._STOP_LOCK:
                        t = threading.Thread(target=run_invalid_resume)
                        t.start()
                        self.assertTrue(entered_verify.wait(timeout=5))
                        # While _STOP_LOCK is held, verify_existing_candidate MUST block before setting stop.
                        self.assertFalse(worker_done.wait(timeout=0.15))
                        self.assertFalse(run.stop.is_set())
                    # Once _STOP_LOCK is released, _signal_stop() sets stop and raises RuntimeError.
                    t.join(timeout=5)
                self.assertTrue(worker_done.is_set())
                self.assertTrue(run.stop.is_set())
                self.assertEqual(len(worker_error), 1)
                self.assertIn(f"regular/findings/{key}.json", str(worker_error[0]))
                # Reverse direction: once verify_existing_candidate has signaled stop, _run_cancellable
                # returns None without ever starting procgroup.start().
                with patch.object(run.procgroup, "start") as start_mock:
                    self.assertIsNone(run._run_cancellable(["true"], timeout=10))
                start_mock.assert_not_called()
            finally:
                run.stop.clear()

            # Also verify _review passes run.limit to verify_existing_candidate (rejects 40k copy on 6k resume).
            agent = review_output.agent_name("regular", sonnet["model"])
            report_40k = {
                "state": "reviewed", "findings": [], "base_input_tokens": 40000,
                "benchmark": {"assay_commit": PIN["commit"], "assay_tag": PIN["tag"],
                              "model": sonnet["model"], "requested_tier": "regular", "prompt_limit": 40000},
            }
            review_output.record_review(
                folder / "regular", key, report_40k,
                {"repo": case["nwo"], "base": case["base"], "head": case["head"], "pr_number": 7}, agent,
            )
            run.cases[:] = [case]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet),                         patch.object(run, "tier", "regular"), patch.object(run, "limit", 6000),                         patch.object(run, "pin", PIN), self.assertRaisesRegex(RuntimeError, "40000.*6000"):
                    run.review(0)
                self.assertTrue(run.stop.is_set())
            finally:
                run.cases.clear()
                run.stop.clear()

            # Verify verify_existing_candidate forwards run.tier (not hardcoded "regular"): a mid-tier
            # receipt with only top-level max_input_tokens=40000 and no base_input_tokens must be refused.
            mid_agent = review_output.agent_name("mid", sonnet["model"])
            report_mid_top_only = {
                "state": "reviewed", "findings": [], "max_input_tokens": 40000,
                "benchmark": {"assay_commit": PIN["commit"], "assay_tag": PIN["tag"],
                              "model": sonnet["model"], "requested_tier": "mid"},
            }
            review_output.record_review(
                folder / "mid", key, report_mid_top_only,
                {"repo": case["nwo"], "base": case["base"], "head": case["head"], "pr_number": 7}, mid_agent,
            )
            mid_findings = folder / "mid/findings" / f"{key}.json"
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "tier", "mid"),                         self.assertRaisesRegex(RuntimeError, "records no prompt-limit provenance"):
                    run.verify_existing_candidate(0, key, mid_findings, PIN, sonnet["model"], expected_limit=40000)
                self.assertTrue(run.stop.is_set())
            finally:
                run.cases.clear()
                run.stop.clear()

            # Verify git() error stderr decoding preserves UTF-8 under LC_ALL=C -X utf8=0.
            bin_dir = Path(tmp, "utf8-git-bin")
            bin_dir.mkdir()
            stub_git = bin_dir / "git"
            stub_git.write_text(
                "#!/bin/sh\n"
                "cat <<'EOF' >&2\n"
                "fatal: café 🚀\n"
                "EOF\n"
                "exit 128\n",
                encoding="utf-8",
            )
            stub_git.chmod(0o755)
            rig_dir = Path(__file__).resolve().parent
            rb_dir = rig_dir.parent / "reviewbench-219"
            script = (
                "import subprocess, sys\n"
                "from pathlib import Path\n"
                f"sys.path[:0] = [{str(rig_dir)!r}, {str(rb_dir)!r}]\n"
                "import run\n"
                f"run.root = Path({str(folder)!r})\n"
                "run.reviewer = {'provider': 'claude', 'model': 'claude-sonnet-5-5'}\n"
                "run.tier = 'regular'\n"
                "run.env = dict(__import__('os').environ)\n"
                f"run.cases[:] = [{case!r}]\n"
                "try:\n"
                "    run._review(0)\n"
                "except subprocess.CalledProcessError as err:\n"
                "    assert 'caf\u00e9 \U0001f680' in err.stderr, repr(err.stderr)\n"
                "    print('GIT_UTF8_OK')\n"
                "else:\n"
                "    raise AssertionError('expected CalledProcessError')\n"
            )
            sub_env = {k: v for k, v in os.environ.items() if not k.startswith("LC_") and k not in ("LANG", "PYTHONUTF8")}
            sub_env.update({"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"})
            # Ensure findings_path does not exist so _review enters git() path.
            findings_path.unlink(missing_ok=True)
            res = subprocess.run([sys.executable, "-X", "utf8=0", "-c", script], env=sub_env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout!r} stderr={res.stderr!r}")
            self.assertIn("GIT_UTF8_OK", res.stdout)

    def test_runner_verifies_staged_reviewer_source_and_assay_pin_before_reviews(self):
        # Finding 2 (c20): run.py must verify staged reviewer/src (and assay-pin.json against freeze's
        # assay_pin_sha256 and assay-source-repo) before checking login or launching reviews, and re-verify
        # before each case so edits between preparation and review (or mid-run) never execute unverified code.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "run"
            folder.mkdir()
            self.frozen(folder, sonnet)
            pin = json.loads((folder / "assay-pin.json").read_text())

            # 1. Valid staged source (including clean .egg-info/.dist-info metadata and __pycache__/*.pyc) passes.
            egg_dir = folder / "reviewer/src/cursor_pr_review.egg-info"
            egg_dir.mkdir(parents=True)
            (egg_dir / "PKG-INFO").write_text("Name: cursor-pr-review\n")
            dist_dir = folder / "reviewer/src/cursor_pr_review-0.1.dist-info"
            dist_dir.mkdir(parents=True)
            (dist_dir / "METADATA").write_text("Name: cursor-pr-review\n")
            pycache = folder / "reviewer/src/cursor_pr/__pycache__"
            pycache.mkdir()
            (pycache / "__init__.cpython-312.pyc").write_bytes(b"\x00\x00")
            self.assertEqual(run.verify_reviewer_source(folder, pin), pin["commit"])

            # 2. Edited file in reviewer/src/cursor_pr -> refused in run.main() before login, lock, or review.
            init_file = folder / "reviewer/src/cursor_pr/__init__.py"
            init_file.write_text("# accidental edit\n")
            with patch.object(run, "root", folder), patch.object(run, "signed_in") as login, \
                    patch.object(run, "review") as rev, patch.object(sys, "argv", ["run.py"]), \
                    self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertIn("staged reviewer source failed verification", str(stopped.exception))
            self.assertIn("differs from pinned commit", str(stopped.exception))
            login.assert_not_called()
            rev.assert_not_called()
            self.assertFalse((folder / "review.lock").exists())

            # 3. Tampering BOTH reviewer/src AND assay-pin.json's blobs (keeping commit & tag unchanged) ->
            #    caught by freeze["assay_pin_sha256"] in both run.main() and export.verified_pin().
            orig_pin_bytes = (folder / "assay-pin.json").read_bytes()
            edited_bytes = init_file.read_bytes()
            tampered_pin = dict(pin, blobs={"__init__.py": hashlib.sha1(b"blob " + str(len(edited_bytes)).encode() + b"\0" + edited_bytes).hexdigest()})
            (folder / "assay-pin.json").write_text(json.dumps(tampered_pin))
            with patch.object(run, "root", folder), patch.object(run, "signed_in") as login, \
                    patch.object(run, "review") as rev, patch.object(sys, "argv", ["run.py"]), \
                    self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertIn("assay-pin.json differs from the frozen Assay revision", str(stopped.exception))
            login.assert_not_called()
            rev.assert_not_called()
            with self.assertRaisesRegex(ValueError, "assay_pin_sha256"):
                export.verified_pin(folder, json.loads((folder / "freeze.json").read_text()))
            # Restore original pin and __init__.py.
            (folder / "assay-pin.json").write_bytes(orig_pin_bytes)
            init_file.write_bytes(b"")
            self.assertEqual(run.verify_reviewer_source(folder, pin), pin["commit"])

            # 4. Extra files, unexpected top-level modules, executable files in .egg-info, non-.pyc in __pycache__,
            #    and symlinks anywhere under reviewer/src are all refused.
            extra_pkg = folder / "reviewer/src/cursor_pr/extra.py"
            extra_pkg.write_text("x = 1\n")
            with self.assertRaisesRegex(ValueError, "differs from pinned commit"):
                run.verify_reviewer_source(folder, pin)
            extra_pkg.unlink()

            sitecust = folder / "reviewer/src/sitecustomize.py"
            sitecust.write_text("print('hijack')\n")
            with self.assertRaisesRegex(ValueError, "unexpected entry in staged reviewer/src"):
                run.verify_reviewer_source(folder, pin)
            sitecust.unlink()

            for bad_name in ("inject.pth", "INJECT.PY"):
                bad_egg = egg_dir / bad_name
                bad_egg.write_text("import os\n")
                with self.assertRaisesRegex(ValueError, "executable Python file"):
                    run.verify_reviewer_source(folder, pin)
                bad_egg.unlink()

            outside = root / "outside.py"
            outside.write_text("")
            sym_in_egg = egg_dir / "link.txt"
            sym_in_egg.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "metadata contains symlink"):
                run.verify_reviewer_source(folder, pin)
            sym_in_egg.unlink()

            bad_cache = pycache / "evil.py"
            bad_cache.write_text("x = 1\n")
            with self.assertRaisesRegex(ValueError, "unexpected file in staged reviewer __pycache__"):
                run.verify_reviewer_source(folder, pin)
            bad_cache.unlink()

            sym_in_pkg = folder / "reviewer/src/cursor_pr/link.py"
            sym_in_pkg.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                run.verify_reviewer_source(folder, pin)
            sym_in_pkg.unlink()

            fifo_in_pkg = folder / "reviewer/src/cursor_pr/pipe"
            os.mkfifo(fifo_in_pkg)
            try:
                with self.assertRaisesRegex(ValueError, "non-regular file"):
                    run.verify_reviewer_source(folder, pin)
            finally:
                fifo_in_pkg.unlink()

            sym_in_src = folder / "reviewer/src/extra_link"
            sym_in_src.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                run.verify_reviewer_source(folder, pin)
            sym_in_src.unlink()

            # Symlinked ancestor directory (reviewer/src/cursor_pr) refused explicitly.
            sym_run = root / "sym-pkg-run"
            (sym_run / "reviewer/src").mkdir(parents=True)
            real_pkg = root / "real-cursor-pr"
            real_pkg.mkdir()
            (real_pkg / "__init__.py").write_bytes(b"")
            (sym_run / "reviewer/src/cursor_pr").symlink_to(real_pkg)
            with self.assertRaisesRegex(ValueError, "uses a symlink"):
                run.verify_reviewer_source(sym_run, pin)

            # Invalid pin structures refused cleanly (matching specific validation messages).
            for bad_pin, pattern in (
                ("not-a-dict", "JSON object"),
                ({"commit": "short", "tag": None, "blobs": {"__init__.py": "0" * 40}}, "invalid commit SHA"),
                ({"commit": "c" * 40, "tag": None, "blobs": {}}, "missing staged reviewer package blobs"),
                ({"commit": "c" * 40, "tag": None, "blobs": {"__init__.py": "0" * 40, "../escape.py": "0" * 40}}, "invalid blob entry"),
                ({"commit": "c" * 40, "tag": None, "blobs": {"__init__.py": "0" * 40, "/abs.py": "0" * 40}}, "invalid blob entry"),
                ({"commit": "c" * 40, "tag": None, "blobs": {"__init__.py": "0" * 40, "a\x00b.py": "0" * 40}}, "invalid blob entry"),
                ({"commit": "c" * 40, "tag": None, "blobs": {"__init__.py": "not-sha1"}}, "invalid blob entry"),
            ):
                with self.assertRaisesRegex(ValueError, pattern):
                    run.verify_reviewer_source(folder, bad_pin)

            # Non-dict assay-pin.json on a legacy freeze (no assay_pin_sha256) refused cleanly in run.main & export.
            legacy_run = root / "legacy-nondict-pin"
            legacy_run.mkdir()
            self.frozen(legacy_run, sonnet)
            legacy_freeze = json.loads((legacy_run / "freeze.json").read_text())
            legacy_freeze.pop("assay_pin_sha256", None)
            (legacy_run / "freeze.json").write_text(json.dumps(legacy_freeze))
            (legacy_run / "assay-pin.json").write_text("[]")
            with patch.object(run, "root", legacy_run), patch.object(run, "signed_in") as login, \
                    patch.object(run, "review") as rev, patch.object(sys, "argv", ["run.py"]), \
                    self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertIn("not a JSON object", str(stopped.exception))
            login.assert_not_called()
            rev.assert_not_called()
            with self.assertRaisesRegex(ValueError, "must be a JSON object"):
                export.verified_pin(legacy_run, legacy_freeze)

            # 5. Tagged and untagged verification against assay-source-repo Git tree.
            src_repo = root / "assay-src"
            src_repo.mkdir()
            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(src_repo), *args],
                    env={"PATH": os.environ["PATH"], "HOME": tmp, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
                    text=True,
                ).strip()
            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.com")
            (src_repo / "src/cursor_pr").mkdir(parents=True)
            (src_repo / "src/cursor_pr/__init__.py").write_text("VERSION = '1'\n")
            git("add", ".")
            git("commit", "-q", "-m", "v1")
            git("tag", "v1")
            c1 = git("rev-parse", "HEAD")

            tagged_run = root / "tagged-run"
            tagged_run.mkdir()
            (tagged_run / "reviewer/src/cursor_pr").mkdir(parents=True)
            (tagged_run / "reviewer/src/cursor_pr/__init__.py").write_text("VERSION = '1'\n")
            real_pin = run.assay_pin.make_pin(src_repo, c1, "v1")
            # Tagged run without assay-source-repo (or with a directory or symlink) is refused.
            with self.assertRaisesRegex(ValueError, "missing assay-source-repo"):
                run.verify_reviewer_source(tagged_run, real_pin)
            (tagged_run / "assay-source-repo").mkdir()
            with self.assertRaisesRegex(ValueError, "missing assay-source-repo"):
                run.verify_reviewer_source(tagged_run, real_pin)
            (tagged_run / "assay-source-repo").rmdir()
            real_source_file = root / "real-source-repo-file"
            real_source_file.write_text(str(src_repo) + "\n")
            (tagged_run / "assay-source-repo").symlink_to(real_source_file)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                run.verify_reviewer_source(tagged_run, real_pin)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                run.verify_reviewer_source(tagged_run, dict(real_pin, tag=None))
            (tagged_run / "assay-source-repo").unlink()
            (tagged_run / "assay-source-repo").write_text(str(src_repo) + "\n")
            self.assertEqual(run.verify_reviewer_source(tagged_run, real_pin), c1)
            # Moving the tag to a new commit is refused by verify_tree.
            (src_repo / "src/cursor_pr/__init__.py").write_text("VERSION = '2'\n")
            git("add", ".")
            git("commit", "-q", "-m", "v2")
            git("tag", "-f", "v1")
            with self.assertRaisesRegex(ValueError, "differs from its Git tree or release tag"):
                run.verify_reviewer_source(tagged_run, real_pin)
            # Untagged pin: verified against local assay-source-repo when present, and standalone when absent.
            untagged_pin = dict(real_pin, tag=None)
            self.assertEqual(run.verify_reviewer_source(tagged_run, untagged_pin), c1)
            tampered_untagged = dict(untagged_pin, blobs={"__init__.py": "f" * 40})
            with self.assertRaisesRegex(ValueError, "differs from its Git tree"):
                run.verify_reviewer_source(tagged_run, tampered_untagged)
            (tagged_run / "assay-source-repo").write_text(str(root / "moved-elsewhere") + "\n")
            self.assertEqual(run.verify_reviewer_source(tagged_run, untagged_pin), c1)

            # 6. Mid-run tamper: editing reviewer/src after run.main() startup and before review.py launches
            #    is caught in _review(), sets stop, and never executes review.py.
            case0 = {"nwo": "octo/cat", "pr_number": 1, "base": "a" * 40, "head": "b" * 40}
            launched_review = []
            def fake_proc(cmd, **kwargs):
                if cmd[0] == "git":
                    if "worktree" in cmd and "add" in cmd:
                        # Tamper reviewer/src during checkout before review.py starts.
                        init_file.write_text("# mid-run edit\n")
                    return 0
                launched_review.append(cmd)
                return 0
            run.cases[:] = [case0]
            run.stop.clear()
            try:
                with patch.object(run, "root", folder), patch.object(run, "reviewer", sonnet), \
                        patch.object(run, "tier", "regular"), patch.object(run, "limit", None), \
                        patch.object(run, "pin", pin), patch.object(run, "fetch"), \
                        self.patch_runner_procs(fake_proc), \
                        self.assertRaisesRegex(RuntimeError, "staged reviewer verification failed before case 0"):
                    run._review(0)
            finally:
                run.cases.clear()
                run.pin = None
            self.assertEqual(launched_review, [])
            self.assertTrue(run.stop.is_set())


if __name__ == "__main__":
    unittest.main()
