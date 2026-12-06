import sys
import contextlib
import io
import json
from collections import defaultdict
from contextlib import closing
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cursor_pr import attempt, cli, comment, engine, outcomes, publication, source
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


CHANGE_URL = "https://github.com/org/repo/pull/7"


def finding(path, line, title="Possible Bug", end=None):
    return {"path": path, "line": line, "end_line": end or line, "title": title, "message": "Why it matters.",
            "evidence": "unverified"}


def anchors(files):
    return {path: {n + 1: text for n, text in enumerate(lines)} for path, lines in files.items()}


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        environment = patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.tmp)})
        environment.start()
        self.addCleanup(environment.stop)

    def record(self, head, findings, shown, address=CHANGE_URL, complete=None):
        plan = outcomes.publication_plan(address, head, findings, shown, set(shown) if complete is None else complete)
        return outcomes.commit(self.tmp, plan)

    def post_args(self):
        """Patch a one-finding review at a new head and return --post arguments for it."""
        head = "d" * 40
        lines = ["before()", "suspect()", "after()"]
        patch_text = "@@ -0,0 +1,3 @@\n" + "".join("+" + line + "\n" for line in lines)
        files = [source.File("app.py", patch_text, "added")]
        for target in (patch.object(cli, "forge_change", return_value=source.Change(head, files, CHANGE_URL)),
                       patch.object(cli, "scan_files", return_value=[]),
                       patch.object(engine, "invoke", return_value={"findings": [finding("app.py", 2)], "dropped": [],
                                                                     "cursor_usage": None}),
                       patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None,
                                                                       "both": [], "references": []})):
            target.start()
            self.addCleanup(target.stop)
        return cli.parser().parse_args(["--change", "org/repo#7", "--repo", str(self.tmp), "--cache-dir",
                                        str(self.tmp / "cache"), "--max-input-tokens", "6000", "--post"])

    def derived(self):
        with outcomes.ledger(self.tmp, persist=False) as db:
            return outcomes.derive(db, *outcomes.scope("https://github.com/org/repo/pull/7"))

    def statuses(self):
        return sorted((identity[0], status) for identity, (status, _) in self.derived().items())

    def threads(self):
        return len({thread for _, thread in self.derived().values()})

    def review(self, head, lines, answer, *flags, fail_post=False, repo=None, patch_text=None, status="added"):
        posts = []
        if patch_text is None and lines:
            patch_text = "@@ -0,0 +1,%d @@\n" % len(lines) + "".join("+" + line + "\n" for line in lines)
        args = cli.parser().parse_args(["--change", "org/repo#7", "--repo", str(repo or self.tmp), "--cache-dir", str(self.tmp / "cache"),
                                        "--max-input-tokens", "6000", *flags])
        files = [source.File("app.py", patch_text, status)] if patch_text else []
        def post(*args, **kwargs):
            if fail_post:
                raise source.ReviewError("Head moved")
            posts.append(args[3])
        with patch.object(cli, "forge_change", return_value=source.Change(head, files, CHANGE_URL)), \
             patch.object(cli, "scan_files", return_value=[]), \
             patch.object(engine, "invoke", return_value={"findings": answer, "dropped": [], "model_usage": None}), \
             patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None, "both": [], "references": []}), \
             seams.seam("post_comment", publication, side_effect=post):
            report, code = cli.run_request(args)
            if not args.post:
                cli.publish("org/repo#7", head, report)
        return report, posts[0] if posts else None

    def test_first_publication_records_one_open_sighting(self):
        tracked = self.record("a", [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}))
        self.assertEqual(tracked, {"open": 1, "repeated": 0})

    def test_ledger_is_private_even_with_a_permissive_umask(self):
        previous = os.umask(0o022)
        try:
            self.record("a", [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}))
        finally:
            os.umask(previous)
        self.assertEqual((self.tmp / outcomes.NAME).stat().st_mode & 0o777, 0o600)

    def test_exact_repeats_share_a_thread_and_remain_idempotent(self):
        shown = anchors({"a.py": ["before()", "suspect()", "after()"]})
        issue = finding("a.py", 2)
        for head in ("a", "b", "c", "c"):
            tracked = self.record(head, [issue], shown)
        self.assertEqual(tracked, {"open": 1, "repeated": 2})
        self.assertEqual(self.threads(), 1)

    def test_force_resets_dont_link_an_already_recorded_head(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        for head in ("a", "b", "a"):
            tracked = self.record(head, [issue], shown)
        self.assertEqual(tracked, {"open": 1, "repeated": 1})

    def test_unique_neighbors_can_follow_a_shift_in_line_numbers(self):
        first = anchors({"a.py": ["before()", "suspect()", "after()"]})
        shifted = anchors({"a.py": ["inserted()", "before()", "suspect()", "after()"]})
        self.record("a", [finding("a.py", 2)], first)
        self.assertEqual(self.record("b", [finding("a.py", 3)], shifted), {"open": 1, "repeated": 1})

    def test_conflicting_context_keeps_an_identical_line_separate(self):
        first = anchors({"a.py": ["before()", "suspect()", "after()"]})
        edited = anchors({"a.py": ["another()", "suspect()", "other()"]})
        self.record("a", [finding("a.py", 2)], first)
        self.assertEqual(self.record("b", [finding("a.py", 2)], edited), {"open": 2, "repeated": 0})

    def test_visible_neighbor_conflict_still_counts_when_another_neighbor_is_unavailable(self):
        first = anchors({"a.py": ["before()", "suspect()", "after()"]})
        edited = anchors({"a.py": ["different()", "suspect()"]})
        self.record("a", [finding("a.py", 2)], first)
        self.assertEqual(self.record("b", [finding("a.py", 2)], edited), {"open": 2, "repeated": 0})

    def test_same_head_same_start_with_different_end_is_two_sightings(self):
        shown = anchors({"a.py": ["before()", "suspect()", "other()", "after()"]})
        self.record("a", [finding("a.py", 2)], shown)
        self.assertEqual(self.record("a", [finding("a.py", 2, end=3)], shown), {"open": 2, "repeated": 0})
        self.assertEqual(self.record("b", [finding("a.py", 2, end=3)], shown), {"open": 2, "repeated": 1})

    def test_the_ledger_refuses_a_symlinked_database(self):
        original = self.tmp / "original.db"
        original.touch()
        (self.tmp / outcomes.NAME).symlink_to(original)
        for persist in (False, True):
            with self.subTest(persist=persist), self.assertRaisesRegex(OSError, "symlink"):
                with outcomes.ledger(self.tmp, persist=persist):
                    self.fail("Opened the target of a symlink")
        self.assertEqual(original.stat().st_size, 0)

    def test_the_ledger_refuses_a_fifo_instead_of_a_database(self):
        os.mkfifo(self.tmp / outcomes.NAME)
        for persist in (False, True):
            with self.subTest(persist=persist), self.assertRaisesRegex(OSError, "regular database file"):
                with outcomes.ledger(self.tmp, persist=persist):
                    self.fail("Opened a FIFO as a database")

    def test_an_edit_and_a_narrower_citation_both_leave_the_original_open(self):
        shown = anchors({"a.py": ["before()", "connect()", "send(secret)", "after()"]})
        edited = anchors({"a.py": ["before()", "connect()", "send(other)", "after()"]})
        self.record("a", [finding("a.py", 2, end=3)], shown)
        self.record("b", [finding("a.py", 2, end=3)], edited)
        tracked = self.record("c", [finding("a.py", 3)], shown)
        self.assertEqual(tracked, {"open": 3, "repeated": 0})

    def test_missing_findings_and_deleted_files_remain_open(self):
        shown = anchors({"a.py": ["suspect()"]})
        self.record("a", [finding("a.py", 1)], shown)
        self.assertEqual(self.record("b", [], shown), {"open": 1, "repeated": 0})
        self.assertEqual(self.record("c", [], {}), {"open": 1, "repeated": 0})

    def test_partial_coverage_does_not_establish_a_unique_occurrence(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown, complete=set())
        self.record("b", [issue], shown, complete=set())
        self.assertEqual(self.record("c", [issue], shown), {"open": 3, "repeated": 0})

    def test_a_complete_same_head_review_upgrades_partial_evidence(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown, complete=set())
        self.assertEqual(self.record("a", [issue], shown), {"open": 1, "repeated": 0})
        self.assertEqual(self.record("b", [issue], shown), {"open": 1, "repeated": 1})

    def test_a_complete_same_head_rerun_links_a_sighting_that_became_unique(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown)
        self.assertEqual(self.record("b", [issue], shown, complete=set()), {"open": 2, "repeated": 0})
        self.assertEqual(self.record("b", [issue], shown), {"open": 1, "repeated": 1})
        self.assertEqual(self.record("b", [issue], shown), {"open": 1, "repeated": 1})
        self.assertEqual(self.record("c", [issue], shown), {"open": 1, "repeated": 2})
        self.assertEqual(self.threads(), 1)

    def test_same_head_upgrades_join_one_thread_as_each_becomes_unique(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown, complete=set())
        self.record("a", [issue], shown)
        self.record("b", [issue], shown, complete=set())
        self.record("b", [issue], shown)
        self.assertEqual(self.record("c", [issue], shown, complete=set()), {"open": 2, "repeated": 1})
        self.assertEqual(self.record("c", [issue], shown), {"open": 1, "repeated": 2})
        self.assertEqual(self.threads(), 1)


    def test_a_rerun_that_makes_an_older_citation_unique_joins_the_newer_sighting(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown, complete=set())
        self.record("b", [issue], shown)
        # A force-reset rerun at a completes a's evidence. a was captured first, so it is the repeat.
        self.assertEqual(self.record("a", [issue], shown), {"open": 1, "repeated": 1})
        self.assertEqual(self.statuses(), [("a", "repeated"), ("b", "open")])
        self.assertEqual(self.record("c", [issue], shown), {"open": 1, "repeated": 2})
        self.assertEqual(self.threads(), 1)

    def test_a_review_of_an_earlier_head_links_in_the_order_heads_were_first_reviewed(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [finding("a.py", 1, title="Other")], shown)
        self.record("b", [issue], shown)
        # After a force-reset to a, a was reviewed before b, so a's new sighting joins b's thread.
        self.assertEqual(self.record("a", [issue], shown), {"open": 2, "repeated": 1})
        self.assertEqual(self.statuses()[:3], [("a", "open"), ("a", "repeated"), ("b", "open")])
        self.assertEqual(self.record("c", [issue], shown), {"open": 2, "repeated": 2})
        self.assertEqual([identity[0] for identity, (status, _) in self.derived().items()
                          if identity[4] == outcomes.digest(issue) and status == "open"], ["c"])

    def test_a_force_reset_rerun_completes_evidence_that_no_newer_sighting_shares(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown, complete=set())
        self.record("b", [finding("a.py", 1, title="Other")], shown)
        self.record("a", [issue], shown)
        self.assertEqual(self.record("c", [issue], shown), {"open": 2, "repeated": 1})

    def test_an_empty_review_still_places_its_head_before_later_heads(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [], shown)
        self.record("b", [issue], shown)
        # After a force-reset to a, a was reviewed first, so its new sighting is the repeat, not b.
        self.assertEqual(self.record("a", [issue], shown), {"open": 1, "repeated": 1})
        self.assertEqual(self.statuses(), [("a", "repeated"), ("b", "open")])
        self.assertEqual(self.record("c", [issue], shown), {"open": 1, "repeated": 2})
        self.assertEqual(self.threads(), 1)

    def test_a_review_that_commits_late_keeps_the_order_it_was_captured_in(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown)
        plan_b = outcomes.publication_plan(CHANGE_URL, "b", [issue], shown, set(shown))
        plan_c = outcomes.publication_plan(CHANGE_URL, "c", [issue], shown, set(shown))
        plan_c["seen"] = plan_b["seen"] + 1
        outcomes.commit(self.tmp, plan_c)
        self.assertEqual(outcomes.commit(self.tmp, plan_b), {"open": 1, "repeated": 2})
        self.assertEqual(self.statuses(), [("a", "repeated"), ("b", "repeated"), ("c", "open")])
        self.assertEqual(self.record("d", [issue], shown), {"open": 1, "repeated": 3})
        self.assertEqual(self.threads(), 1)

    def test_a_late_first_review_reorders_links_already_derived(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        first_a = outcomes.publication_plan(CHANGE_URL, "a", [issue], shown, set(shown))
        b = dict(outcomes.publication_plan(CHANGE_URL, "b", [issue], shown, set(shown)), seen=first_a["seen"] + 1)
        rerun_a = dict(outcomes.publication_plan(CHANGE_URL, "a", [issue], shown, set(shown)), seen=first_a["seen"] + 2)
        outcomes.commit(self.tmp, b)
        outcomes.commit(self.tmp, rerun_a)
        self.assertEqual(self.statuses(), [("a", "open"), ("b", "repeated")])
        # a's first review arrives last and moves a before b. The links follow at once.
        self.assertEqual(outcomes.commit(self.tmp, first_a), {"open": 1, "repeated": 1})
        self.assertEqual(self.statuses(), [("a", "repeated"), ("b", "open")])

    def test_facts_are_kept_when_deriving_links_fails(self):
        shown = anchors({"a.py": ["suspect()"]})
        self.record("a", [finding("a.py", 1)], shown)
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("UPDATE findings SET cited='not json'")
        # A row that cannot be read is left unlinked; the change keeps its counts.
        self.assertEqual(self.record("b", [finding("a.py", 1)], shown), {"open": 2, "repeated": 0})
        # A rerun of the head with the unreadable row still records, and so does one with an unhashable source.
        self.assertEqual(self.record("a", [finding("a.py", 1)], shown), {"open": 2, "repeated": 0})
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("""UPDATE findings SET cited='{"unique": true, "source": [["x"]], "context": [], "anchored": false}'
                          WHERE head='b'""")
        self.assertEqual(self.record("b2", [finding("a.py", 1)], shown), {"open": 3, "repeated": 0})
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("""UPDATE findings SET cited='{"unique": true, "source": ["suspect()"]}' WHERE head='a'""")
        self.assertEqual(self.record("c", [finding("a.py", 1)], shown), {"open": 3, "repeated": 1})
        with patch.object(outcomes, "summary", side_effect=ValueError("broken")), self.assertRaises(ValueError):
            self.record("d", [finding("a.py", 1)], shown)
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertEqual(db.execute("SELECT head FROM findings ORDER BY head").fetchall(),
                             [("a",), ("b",), ("b2",), ("c",), ("d",)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reviewed_heads").fetchone(), (5,))

    def test_a_plan_without_a_finite_start_time_is_placed_now(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown)
        for seen in (float("nan"), float("inf")):
            with self.subTest(seen=seen):
                plan = dict(outcomes.publication_plan(CHANGE_URL, str(seen), [issue], shown, set(shown)), seen=seen)
                outcomes.commit(self.tmp, plan)
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertTrue(all(0 < seen < 1e12 for seen, in db.execute("SELECT seen FROM reviewed_heads")))

    def test_counts_are_read_without_taking_the_write_lock_again(self):
        shown = anchors({"a.py": ["suspect()"]})
        ledger = outcomes.ledger
        opened = []

        def counting(state, *, persist):
            opened.append(persist)
            return ledger(state, persist=persist)

        with patch.object(outcomes, "ledger", side_effect=counting):
            self.record("a", [finding("a.py", 1)], shown)
        self.assertEqual(opened, [True])

    def test_replay_reads_each_sighting_a_bounded_number_of_times(self):
        lines = [f"call_{n}()" for n in range(20)]
        shown = anchors({"a.py": lines})
        with outcomes.ledger(self.tmp, persist=True) as db:
            for head in range(200):
                # Distinct findings at every head keep every sighting open.
                issues = [finding("a.py", n + 1, title=f"Finding {head}-{n}") for n in range(20)]
                outcomes.apply(db, dict(outcomes.publication_plan(CHANGE_URL, f"h{head}", issues, shown, set(shown)),
                                        seen=1000.0 + head))
        reads = []
        linkable = outcomes.linkable

        def counted(raw):
            reads.append(raw)
            return linkable(raw)

        with patch.object(outcomes, "linkable", side_effect=counted), outcomes.ledger(self.tmp, persist=False) as db:
            self.assertEqual(outcomes.summary(db, "https://github.com/org/repo/pull", 7), {"open": 4000, "repeated": 0})
        self.assertLessEqual(len(reads), 2 * 4000)

    def test_complete_reruns_that_disagree_leave_the_citation_unlinkable(self):
        issue = finding("a.py", 1)
        self.record("a", [issue], anchors({"a.py": ["suspect()", "other()"]}))
        # The target branch moved: the same head's patch now shows a second occurrence.
        self.record("a", [issue], anchors({"a.py": ["suspect()", "suspect()"]}))
        self.assertEqual(self.record("b", [issue], anchors({"a.py": ["suspect()", "other()"]})), {"open": 2, "repeated": 0})

    def test_partial_and_complete_reruns_agree_in_either_order(self):
        issue = finding("a.py", 1)
        whole = outcomes.citation(issue, {1: "suspect()", 2: "other()"}, True)
        same = outcomes.citation(issue, {1: "suspect()"}, False)
        for prior, current in ((same, whole), (whole, same)):
            merged = json.loads(outcomes.merge(prior, current))
            self.assertEqual({key: value for key, value in merged.items() if key != "citations"}, whole)
        # A partial review that quoted different code at those lines conflicts in either order.
        other = outcomes.citation(issue, {1: "old()"}, False)
        for prior, current in ((other, whole), (whole, other)):
            merged = json.loads(outcomes.merge(prior, current))
            self.assertEqual((merged["unique"], merged["conflicted"]), (False, True))

    def test_same_head_citations_fold_to_one_result_in_any_order(self):
        import itertools

        issue = finding("a.py", 1)
        empty = outcomes.citation(issue, {2: "other()"}, False)
        partial_a = outcomes.citation(issue, {1: "suspect()"}, False)
        partial_b = outcomes.citation(issue, {1: "old()"}, False)
        complete_a = outcomes.citation(issue, {1: "suspect()", 2: "other()"}, True)

        def fold(order):
            stored = None
            for cited in order:
                if stored is None:
                    stored = json.dumps(cited)
                    continue
                stored = outcomes.merge(json.loads(stored), cited) or stored
            return json.loads(stored)

        anchored_a = outcomes.citation(finding("a.py", 2), {1: "before()", 2: "suspect()", 3: "after()"}, True)
        loose_anchor = outcomes.citation(finding("a.py", 2), {1: "before()", 2: "suspect()", 3: "after()", 4: "before()"}, True)
        self.assertEqual((anchored_a["anchored"], loose_anchor["anchored"]), (True, False))
        for members, conflicted in (((empty, partial_a, partial_b, complete_a), True),
                                    ((anchored_a, loose_anchor), False),
                                    ((empty, partial_a, complete_a), False),
                                    ((empty, partial_b, partial_a), True),
                                    ((empty, partial_a), False)):
            with self.subTest(members=len(members), conflicted=conflicted):
                results = {json.dumps(fold(order), sort_keys=True) for order in itertools.permutations(members)}
                self.assertEqual(len(results), 1)
                result = json.loads(results.pop())
                self.assertEqual(bool(result.get("conflicted")), conflicted)
                if not conflicted and complete_a in members:
                    self.assertEqual((result["unique"], result["source"]), (True, ["suspect()"]))
                if anchored_a in members:
                    # Only `anchored` differed, so the weaker value is kept.
                    self.assertEqual((result["unique"], result["anchored"]), (True, False))

    def test_a_rerun_that_only_loses_unique_neighbours_still_links_at_the_same_line(self):
        issue = finding("a.py", 2)
        self.record("a", [issue], anchors({"a.py": ["before()", "suspect()", "after()"]}))
        # The target branch moved: a neighbour now also appears elsewhere, nothing else changed.
        self.record("a", [issue], anchors({"a.py": ["before()", "suspect()", "after()", "before()"]}))
        self.assertEqual(self.record("b", [issue], anchors({"a.py": ["before()", "suspect()", "after()"]})),
                         {"open": 1, "repeated": 1})

    def test_a_complete_rerun_with_a_different_quote_is_not_a_repeat_of_it(self):
        issue = finding("a.py", 1)
        self.record("a", [issue], {"a.py": {1: "old()"}}, complete=set())
        self.record("a", [issue], anchors({"a.py": ["suspect()", "other()"]}))
        self.assertEqual(self.record("b", [issue], anchors({"a.py": ["suspect()", "other()"]})), {"open": 2, "repeated": 0})

    def test_a_reader_never_sees_tables_without_the_version_that_created_them(self):
        (self.tmp / outcomes.NAME).touch()
        connect, created = sqlite3.connect, []

        class Racing(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith("SELECT COUNT(*) FROM sqlite_master") and not created:
                    created.append(True)
                    # Another run initialises the ledger between the reader's two queries.
                    try:
                        with closing(connect(self.tmp_path, timeout=0)) as writer:
                            writer.execute("BEGIN IMMEDIATE")
                            outcomes.create(writer)
                            writer.commit()
                    except sqlite3.OperationalError:
                        pass  # The reader's snapshot holds the writer off until it is done.
                return super().execute(sql, *args)

        Racing.tmp_path = self.tmp / outcomes.NAME
        with patch.object(outcomes.sqlite3, "connect", side_effect=lambda *a, **k: connect(*a, factory=Racing, **k)):
            with outcomes.ledger(self.tmp, persist=False) as db:
                self.assertEqual(outcomes.derive(db, "https://github.com/org/repo/pull", 7), {})

    def test_a_partial_rerun_never_changes_complete_evidence(self):
        issue = finding("a.py", 1)
        shown = anchors({"a.py": ["suspect()", "other()"]})
        self.record("a", [issue], shown)
        self.record("a", [issue], anchors({"a.py": ["suspect()", "suspect()"]}), complete=set())
        self.assertEqual(self.record("b", [issue], shown), {"open": 1, "repeated": 1})

    def test_a_thread_keeps_the_id_it_was_first_given(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        earlier = outcomes.publication_plan(CHANGE_URL, "b", [issue], shown, set(shown))
        later = dict(outcomes.publication_plan(CHANGE_URL, "c", [issue], shown, set(shown)), seen=earlier["seen"] + 1)
        outcomes.commit(self.tmp, later)
        established = {thread for _, thread in self.derived().values()}
        outcomes.commit(self.tmp, earlier)
        self.assertEqual(self.statuses(), [("b", "repeated"), ("c", "open")])
        self.assertEqual({thread for _, thread in self.derived().values()}, established)

    def test_reading_the_ledger_does_not_hold_up_a_commit(self):
        import threading
        import time

        shown = anchors({"a.py": ["suspect()"]})
        self.record("a", [finding("a.py", 1)], shown)
        done = []
        with outcomes.ledger(self.tmp, persist=False) as db:
            outcomes.derive(db, "https://github.com/org/repo/pull", 7)
            started = time.monotonic()
            writer = threading.Thread(target=lambda: done.append(self.record("b", [finding("a.py", 1)], shown)))
            writer.start()
            writer.join(10)
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(done, [{"open": 1, "repeated": 1}])

    def test_any_arrival_order_of_the_same_facts_derives_the_same_links(self):
        import itertools

        shown = anchors({"a.py": ["before()", "suspect()", "after()"]})
        moved = anchors({"a.py": ["first()", "before()", "suspect()", "after()"]})
        issue, other = finding("a.py", 2), finding("a.py", 2, title="Other")
        plans = [outcomes.publication_plan(CHANGE_URL, head, findings, view, complete)
                 for head, findings, view, complete in (
                     ("a", [issue], shown, set()), ("a", [issue], shown, set(shown)), ("b", [], shown, set(shown)),
                     ("c", [issue, other], shown, set(shown)), ("d", [finding("a.py", 3)], moved, set(moved)))]
        for offset, plan in enumerate(plans):
            plan["seen"] = 1000.0 + offset
        results = set()
        for index, order in enumerate(itertools.permutations(plans)):
            state = self.tmp / str(index)
            state.mkdir()
            for plan in order:
                outcomes.commit(state, plan)
            with outcomes.ledger(state, persist=False) as db:
                links = outcomes.derive(db, "https://github.com/org/repo/pull", 7)
                # Thread ids keep the first recorded id, so compare which sightings share a thread.
                threads = defaultdict(set)
                for identity, (_, thread) in links.items():
                    threads[thread].add(identity)
                results.add((tuple(sorted((identity, status) for identity, (status, _) in links.items())),
                             frozenset(frozenset(members) for members in threads.values())))
        self.assertEqual(len(results), 1)
        statuses, _ = results.pop()
        self.assertEqual(sorted(status for _, status in statuses), ["open", "open", "repeated", "repeated"])

    def test_a_ledger_from_a_pre_release_build_is_set_aside_not_migrated(self):
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("CREATE TABLE findings (project TEXT, number INTEGER, head TEXT, status TEXT, thread TEXT)")
            db.execute("INSERT INTO findings VALUES ('https://github.com/org/repo/pull', 7, 'a', 'open', 't')")
            db.execute("PRAGMA user_version=2")
        with self.assertRaisesRegex(OSError, "unsupported"), outcomes.ledger(self.tmp, persist=False):
            pass
        shown = anchors({"a.py": ["suspect()"]})
        self.assertEqual(self.record("b", [finding("a.py", 1)], shown), {"open": 1, "repeated": 0})
        aside, = self.tmp.glob(outcomes.NAME + ".unsupported-*")
        with closing(sqlite3.connect(aside)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
        with closing(sqlite3.connect(self.tmp / outcomes.NAME)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (outcomes.VERSION,))
        # Posting is never blocked, and the next review uses the fresh ledger.
        report, _ = self.review("c" * 40, ["suspect()"], [finding("app.py", 1)], "--post")
        self.assertEqual(report["publication"], "posted-or-already-present")
        self.assertEqual(report["outcomes"], {"open": 2, "repeated": 0})

    def test_a_ledger_from_a_newer_build_is_refused_not_set_aside(self):
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("CREATE TABLE findings (x)")
            db.execute(f"PRAGMA user_version={outcomes.VERSION + 1}")
        with self.assertRaisesRegex(OSError, "unsupported"):
            self.record("a", [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}))
        self.assertEqual(list(self.tmp.glob(outcomes.NAME + ".unsupported-*")), [])

    def test_a_file_that_is_not_a_database_is_set_aside(self):
        (self.tmp / outcomes.NAME).write_bytes(b"not a database" * 100)
        self.assertEqual(self.record("a", [finding("a.py", 1)], anchors({"a.py": ["suspect()"]})),
                         {"open": 1, "repeated": 0})
        self.assertEqual(len(list(self.tmp.glob(outcomes.NAME + ".unsupported-*"))), 1)

    def test_concurrent_runs_set_an_old_ledger_aside_once_and_keep_each_others_facts(self):
        import threading

        shown = anchors({"a.py": ["suspect()"]})
        for old in ("version 2", "not a database"):
            with self.subTest(old=old):
                for path in self.tmp.glob(outcomes.NAME + "*"):
                    path.unlink()
                if old == "version 2":
                    with sqlite3.connect(self.tmp / outcomes.NAME) as db:
                        db.execute("CREATE TABLE findings (x)")
                        db.execute("PRAGMA user_version=2")
                else:
                    (self.tmp / outcomes.NAME).write_bytes(b"junk" * 1000)
                start = threading.Barrier(4)

                errors = []

                def run(head):
                    start.wait()
                    try:
                        self.record(head, [finding("a.py", 1, title=head)], shown)
                    except Exception as err:  # Reported below with the thread's result.
                        errors.append(repr(err))

                workers = [threading.Thread(target=run, args=(f"h{n}",)) for n in range(4)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(30)
                self.assertEqual(errors, [])
                self.assertEqual(len(list(self.tmp.glob(outcomes.NAME + ".unsupported-*"))), 1)
                with closing(sqlite3.connect(self.tmp / outcomes.NAME)) as db:
                    self.assertEqual(sorted(db.execute("SELECT head FROM reviewed_heads")),
                                     [("h0",), ("h1",), ("h2",), ("h3",)])

    def test_a_stalled_holder_of_the_set_aside_lock_cannot_hold_up_a_commit(self):
        import fcntl
        import time

        self.record("a", [], {})
        held = os.open(self.tmp / (outcomes.NAME + ".lock"), os.O_CREAT | os.O_WRONLY, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        with patch.object(outcomes, "LOCK_WAIT_SECONDS", 0.2), self.assertRaises(TimeoutError):
            self.record("b", [], {})
        self.assertLess(time.monotonic() - started, 5)

    def test_a_posted_review_without_findings_records_its_head(self):
        self.review("a" * 40, ["fine()"], [], "--post")
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertEqual(db.execute("SELECT head FROM reviewed_heads").fetchall(), [("a" * 40,)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM findings").fetchone(), (0,))

    def test_a_complete_same_head_review_can_fill_an_unshown_line(self):
        issue = finding("a.py", 1, end=3)
        first = {"a.py": {1: "start()", 3: "end()"}}
        shown = anchors({"a.py": ["start()", "middle()", "end()"]})
        self.record("a", [issue], first, complete=set())
        self.record("a", [issue], shown)
        self.assertEqual(self.record("b", [issue], shown), {"open": 1, "repeated": 1})

    def test_missing_context_does_not_bridge_conflicting_context_across_heads(self):
        self.record("a", [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()", "old()"]}))
        self.record("b", [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()"]}))
        tracked = self.record("c", [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()", "new()"]}))
        self.assertEqual(tracked, {"open": 3, "repeated": 0})

    def test_duplicate_source_in_the_review_never_identifies_a_repeat(self):
        shown = anchors({"a.py": ["suspect()", "separator()", "suspect()"]})
        self.record("a", [finding("a.py", 1)], shown)
        self.assertEqual(self.record("b", [finding("a.py", 3)], shown), {"open": 2, "repeated": 0})

    def test_overlapping_ranges_do_not_greedily_consume_a_repeat(self):
        shown = anchors({"a.py": [f"unique_{n}()" for n in range(1, 12)]})
        self.record("a", [finding("a.py", 3), finding("a.py", 7)], shown)
        report = self.record("b", [finding("a.py", 1, end=10), finding("a.py", 6, end=8)], shown)
        self.assertEqual(report, {"open": 4, "repeated": 0})

    def test_more_than_one_prior_candidate_keeps_all_sightings_open(self):
        first = anchors({"a.py": ["before()", "suspect()", "after()"]})
        moved = {"a.py": {9: "before()", 10: "suspect()", 11: "after()", 30: "before()"}}
        shifted = {"a.py": {9: "before()", 10: "suspect()", 11: "after()"}}
        self.record("a", [finding("a.py", 2)], first)
        self.record("b", [finding("a.py", 10)], moved)
        self.assertEqual(self.record("c", [finding("a.py", 10)], shifted), {"open": 3, "repeated": 0})

    def test_scope_and_wording_are_part_of_repeat_identity(self):
        shown = anchors({"a.py": ["suspect()"]})
        self.record("a", [finding("a.py", 1)], shown)
        self.record("a", [finding("a.py", 1)], shown, address=CHANGE_URL + "0")
        self.assertEqual(self.record("b", [finding("a.py", 1, "Different")], shown), {"open": 2, "repeated": 0})

    def test_interior_blank_lines_and_indentation_are_part_of_the_exact_quote(self):
        first = anchors({"a.py": ['send("""first', "", 'last""")']})
        edited = anchors({"a.py": ['send("""first', " ", 'last""")']})
        issue = finding("a.py", 1, end=3)
        self.record("a", [issue], first)
        self.assertEqual(self.record("b", [issue], edited), {"open": 2, "repeated": 0})

    def test_unshown_lines_inside_a_citation_are_not_linkable(self):
        shown = {"a.py": {1: "first()", 3: "last()"}}
        issue = finding("a.py", 1, end=3)
        self.record("a", [issue], shown)
        self.assertEqual(self.record("b", [issue], shown), {"open": 2, "repeated": 0})

    def test_a_queued_plan_is_applied_against_the_ledger_at_commit(self):
        shown = anchors({"a.py": ["suspect()"]})
        issue = finding("a.py", 1)
        self.record("a", [issue], shown)
        plan = outcomes.publication_plan(CHANGE_URL, "b", [], {}, set())
        self.record("b", [issue], shown)
        self.assertEqual(outcomes.commit(self.tmp, plan), {"open": 1, "repeated": 1})

    def test_a_prepared_publication_can_be_retried_without_recording_twice(self):
        head = "a" * 40
        plan = outcomes.publication_plan(CHANGE_URL, head, [finding("a.py", 1)],
                                         anchors({"a.py": ["suspect()"]}), {"a.py"})
        prepared = json.dumps({"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
                               "cursor_invocations": 1, "cursor_usage": None, "_outcome_plan": plan})
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
        with patch.object(cli, "execute", side_effect=lambda args: (json.loads(prepared), 0)), \
             patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli, "publish", side_effect=[source.ReviewError("Head moved"), None, None]):
            failed, _ = cli.run_request(args)
            self.assertNotIn("outcomes", failed)
            self.assertFalse((self.tmp / outcomes.NAME).exists())
            posted, code = cli.run_request(args)
            rerun, _ = cli.run_request(args)
        self.assertEqual(code, 0)
        self.assertEqual(posted["outcomes"], {"open": 1, "repeated": 0})
        self.assertEqual(rerun["outcomes"], posted["outcomes"])
        self.assertNotIn("_outcome_plan", posted)

    def test_a_review_is_placed_by_when_it_learned_its_head_not_when_it_finished(self):
        import time

        args = self.post_args()
        execute, finished = cli.execute, []

        def slow(args):
            result = execute(args)
            finished.append(time.time())
            return result

        with patch.object(cli, "execute", side_effect=slow), seams.seam("post_comment", publication), \
             patch.object(outcomes, "commit") as commit:
            cli.run_request(args)
        self.assertLess(commit.call_args.args[1]["seen"], finished[0])

    def test_a_run_that_waits_before_fetching_its_head_is_placed_after_heads_reviewed_meanwhile(self):
        import time

        args = self.post_args()
        fetched = cli.forge_change.return_value

        def wait_then_fetch(*args, **kwargs):
            # Another review of a newer head finishes while this run waits.
            other = outcomes.publication_plan(CHANGE_URL, "e" * 40, [], {}, set())
            outcomes.commit(self.tmp, other)
            time.sleep(0.01)
            return fetched

        with patch.object(cli, "forge_change", side_effect=wait_then_fetch), seams.seam("post_comment", publication):
            cli.run_request(args)
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertEqual([head for head, in db.execute("SELECT head FROM reviewed_heads ORDER BY seen")],
                             ["e" * 40, "d" * 40])

    def test_the_ledger_is_touched_only_after_the_post(self):
        events, ledger = [], outcomes.ledger

        def opened(state, *, persist):
            events.append("ledger")
            return ledger(state, persist=persist)

        def post(*args, **kwargs):
            events.append("post")

        with patch.object(outcomes, "ledger", side_effect=opened), seams.seam("post_comment", publication, side_effect=post):
            report, code = cli.run_request(self.post_args())
        self.assertEqual(events, ["post", "ledger"])
        self.assertEqual(report["outcomes"], {"open": 1, "repeated": 0})

    def test_a_prepared_review_does_not_track_after_the_state_directory_is_cleared(self):
        head = "a" * 40
        plan = outcomes.publication_plan(CHANGE_URL, head, [finding("a.py", 1)],
                                         anchors({"a.py": ["suspect()"]}), {"a.py"})
        report = {"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
                  "cursor_invocations": 1, "cursor_usage": None, "_outcome_plan": plan}
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": ""}), seams.seam("state_dir", attempt, return_value=self.tmp), \
             patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli, "publish") as publish:
            posted, code = cli.run_request(args)
        self.assertEqual(code, 0)
        publish.assert_called_once()
        self.assertNotIn("outcomes", posted)
        self.assertFalse((self.tmp / outcomes.NAME).exists())

    def test_a_malformed_or_out_of_range_prepared_plan_does_not_block_posting(self):
        head = "a" * 40
        for number, rows in ((7, None), (2 ** 64, [])):
            with self.subTest(number=number, rows=rows):
                report = {"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
                          "cursor_invocations": 1, "cursor_usage": None,
                          "_outcome_plan": dict(project="https://github.com/org/repo/pull", number=number, head=head,
                                                rows=rows)}
                args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
                with patch.object(cli, "execute", return_value=(report, 0)), \
                     patch.object(cli.receipt, "build", return_value={}), patch.object(cli, "publish") as publish:
                    posted, code = cli.run_request(args)
                publish.assert_called_once()
                self.assertEqual((posted["publication"], code), ("posted-or-already-present", 0))
                self.assertNotIn("outcomes", posted)

    def test_stale_counts_without_a_plan_are_not_published(self):
        head = "a" * 40
        report = {"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
                  "cursor_invocations": 1, "cursor_usage": None, "outcomes": {"fixed": 1}}
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
        with patch.object(cli, "execute", return_value=(report, 0)), \
             patch.object(cli.receipt, "build", return_value={}), patch.object(cli, "publish") as publish:
            posted, code = cli.run_request(args)
        self.assertNotIn("outcomes", publish.call_args.args[2])
        self.assertEqual((posted["publication"], code), ("posted-or-already-present", 0))

    def test_a_finding_repeated_within_one_review_is_still_one_repeat(self):
        shown = anchors({"a.py": ["before()", "suspect()", "after()"]})
        self.record("a", [finding("a.py", 2)], shown)
        self.assertEqual(self.record("b", [finding("a.py", 2), finding("a.py", 2)], shown), {"open": 1, "repeated": 1})

    def test_outcome_counts_change_neither_the_comment_nor_its_identity(self):
        head = "b" * 40
        report = {"provider": "cursor", "state": "reviewed", "findings": [], "checks": [], "omitted": [],
                  "receipt": {}}
        with patch.object(cli.receipt, "render", return_value=("Cost", "Coverage")), \
             seams.seam("post_comment", publication) as post:
            cli.publish("org/repo#7", head, report)
            cli.publish("org/repo#7", head, dict(report, outcomes={"open": 1, "repeated": 1}))
        first, later = post.call_args_list
        self.assertNotIn("Tracked findings", later.args[3])
        self.assertEqual(first, later)

    def test_outcome_summary_cannot_crowd_out_a_comment_that_otherwise_fits(self):
        head = "b" * 40
        for message in ("Short description.", "Details about the finding. " * 40):
            with self.subTest(message_length=len(message)), \
                 patch.object(cli.receipt, "render", return_value=("Cost", "Coverage")), \
                 seams.seam("RECEIPT_COST_BYTES", comment, new=cli.size_of("Cost")), \
                 seams.seam("post_comment", publication) as post:
                issue = dict(finding("app.py", 1), message=message)
                report = {"provider": "cursor", "state": "reviewed", "findings": [issue],
                          "checks": [], "omitted": [], "receipt": {}}
                cli.publish("org/repo#7", head, report)
                original = post.call_args
                with seams.seam("FORGE_COMMENT_BYTES", comment, publication, new=cli.size_of(original.args[3])):
                    cli.publish("org/repo#7", head, dict(report, outcomes={"open": 1, "repeated": 0}))
                self.assertEqual(original, post.call_args)

    def test_only_the_json_report_carries_committed_counts(self):
        issue = finding("app.py", 2)
        lines = ["before()", "suspect()", "after()"]
        first, body = self.review("a" * 40, lines, [issue], "--post")
        self.assertEqual(first["outcomes"], {"open": 1, "repeated": 0})
        later, body = self.review("b" * 40, lines, [issue], "--post")
        self.assertEqual(later["outcomes"], {"open": 1, "repeated": 1})
        # The ledger records a review after its post, so the comment never states its counts.
        self.assertIn("Possible Bug", body)
        self.assertNotIn("Tracked findings", body)
        self.assertNotIn("repeat sightings", body)

    def test_previewed_counts_never_reach_a_report_before_the_commit(self):
        seen = []

        def publish(address, head, report, **kwargs):
            seen.append(dict(report))
            raise SystemExit("stop after the post")

        with patch.object(cli, "publish", side_effect=publish), self.assertRaises(SystemExit):
            self.review("a" * 40, ["suspect()"], [finding("app.py", 1)], "--post")
        self.assertNotIn("outcomes", seen[0])

    def test_a_busy_ledger_does_not_delay_the_post(self):
        import threading
        import time

        self.record("z", [finding("z.py", 1)], anchors({"z.py": ["other()"]}))
        writer = sqlite3.connect(self.tmp / outcomes.NAME)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        posted, result = [], []

        def post(*args, **kwargs):
            posted.append(time.monotonic())

        def run():
            with seams.seam("post_comment", publication, side_effect=post):
                result.append(cli.run_request(self.post_args()))

        started = time.monotonic()
        worker = threading.Thread(daemon=True, target=run)
        worker.start()
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertLess(posted[0] - started, 3, "the post waited on the ledger")
        report, _ = result[0]
        self.assertEqual(report["publication"], "posted-or-already-present")
        self.assertNotIn("outcomes", report)

    def test_a_state_directory_that_does_not_exist_turns_tracking_off_and_says_so_once(self):
        missing = self.tmp / "missing"
        err = io.StringIO()
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(missing)}), contextlib.redirect_stderr(err):
            report, body = self.review("a" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        self.assertEqual(report["publication"], "posted-or-already-present")
        self.assertIn("Possible Bug", body)
        self.assertNotIn("outcomes", report)
        self.assertFalse(missing.exists())  # The README: findings are tracked only in an existing directory.
        said = err.getvalue()
        self.assertEqual(said.count("findings are not tracked"), 1, said)
        self.assertIn(repr(str(missing)), said)
        self.assertNotIn("ledger update failed", said)

    def test_the_not_tracked_notice_is_said_once_for_a_review_and_its_replacement(self):
        missing = self.tmp / "missing"
        head = "a" * 40
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])

        def execute(args):
            args.outcome_evidence = (CHANGE_URL, head, [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}), {"a.py"})
            return {"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
                    "cursor_invocations": 1, "cursor_usage": None}, 0

        err = io.StringIO()
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(missing)}), patch.object(cli, "execute", side_effect=execute), \
             patch.object(cli.receipt, "build", return_value={}), patch.object(cli, "publish"), \
             contextlib.redirect_stderr(err):
            cli.review_and_publish(args)
            cli.review_and_publish(args, replacement=True)  # As run_request does, with the same arguments.
        self.assertEqual(err.getvalue().count("findings are not tracked"), 1, err.getvalue())

    def test_missing_or_unwritable_state_does_not_prevent_publication(self):
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.tmp / "missing")}):
            report, _ = self.review("a" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        self.assertNotIn("outcomes", report)
        report, _ = self.review("c" * 40, ["x = 2"], [finding("app.py", 1)])
        self.assertNotIn("outcomes", report)
        self.assertFalse((self.tmp / outcomes.NAME).exists())
        # The ledger cannot be opened, or its commit after the post fails: the post stands without counts.
        for head, name, error in (("b" * 40, "ledger", OSError("read-only")),
                                  ("d" * 40, "commit", sqlite3.OperationalError("disk is full"))):
            with self.subTest(failing=name), patch.object(outcomes, name, side_effect=error):
                report, body = self.review(head, ["before()", "suspect()", "after()"], [finding("app.py", 2)], "--post")
                self.assertEqual((report["state"], report["publication"]), ("reviewed", "posted-or-already-present"))
                self.assertIn("Possible Bug", body)
                self.assertNotIn("Tracked findings", body)  # No preview counts in the posted comment.
                self.assertNotIn("outcomes", report)

    def test_failed_publication_does_not_record_or_link_findings(self):
        issue = finding("app.py", 1)
        failed, _ = self.review("a" * 40, ["suspect()"], [issue], "--post", fail_post=True)
        self.assertEqual(failed["publication"], "failed")
        self.assertFalse((self.tmp / outcomes.NAME).exists())
        self.review("b" * 40, ["suspect()"], [issue], "--post")
        failed, _ = self.review("c" * 40, ["suspect()"], [issue], "--post", fail_post=True)
        self.assertNotIn("outcomes", failed)
        observed = outcomes.commit(self.tmp, outcomes.publication_plan(CHANGE_URL, "c" * 40, [], {}, set()))
        self.assertEqual(observed, {"open": 1, "repeated": 0})


if __name__ == "__main__":
    unittest.main()
