import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cursor_pr import cli, engine, outcomes, source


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

    def record(self, head, findings, shown, address=CHANGE_URL, changed_paths=None):
        _, plan = outcomes.prepare(self.tmp, address, head, findings, shown, changed_paths)
        return outcomes.commit(self.tmp, plan)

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
             patch.object(engine, "invoke", return_value={"findings": answer, "dropped": [], "cursor_usage": None}), \
             patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None, "both": [], "references": []}), \
             patch.object(cli, "post_comment", side_effect=post):
            report, code = cli.run_request(args)
            if not args.post:
                cli.publish("org/repo#7", head, report)
        return report, posts[0] if posts else None

    def test_a_first_review_only_opens_findings(self):
        first = self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["x = 1", "y = 2"]}))
        self.assertEqual(first, {"fixed": 0, "unaddressed": 0, "gone": 0, "repeated": 0, "open": 1, "accept_rate": None})

    def test_the_ledger_is_private_even_with_a_permissive_umask(self):
        previous = os.umask(0o022)
        try:
            self.record("a" * 40, [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}))
        finally:
            os.umask(previous)
        self.assertEqual((self.tmp / outcomes.NAME).stat().st_mode & 0o777, 0o600)

    def test_a_later_review_resolves_each_earlier_finding(self):
        self.record("a" * 40, [finding("a.py", 3), finding("a.py", 1, "Other"), finding("b.py", 1, "Elsewhere"),
                               finding("c.py", 1, "Skipped")],
                    anchors({"a.py": ["x = 1", "between()", "y = 2"], "b.py": ["z = 3"], "c.py": ["q = 4"]}))
        # "Other" is raised again; "Possible Bug" is not and its line changed; b.py is unchanged; c.py is out of scope.
        later = self.record("b" * 40, [finding("a.py", 1, "Other")], anchors({
            "a.py": ["x = 1", "between()", "y = (2)"], "b.py": ["z = 3"],
        }))
        self.assertEqual(later, {"fixed": 1, "unaddressed": 1, "gone": 0, "repeated": 1, "open": 2, "accept_rate": 50})

    def test_the_same_head_and_another_change_resolve_nothing(self):
        shown = anchors({"a.py": ["x = 1", "y = 2"]})
        self.record("a" * 40, [finding("a.py", 2)], shown)
        self.assertEqual(self.record("a" * 40, [], shown)["open"], 1)
        self.assertEqual(self.record("b" * 40, [], shown, address="https://gitlab.com/org/repo/-/merge_requests/7"),
                         {"fixed": 0, "unaddressed": 0, "gone": 0, "repeated": 0, "open": 0, "accept_rate": None})

    def test_a_finding_raised_again_is_counted_once_when_fixed(self):
        shown = anchors({"a.py": ["x = 1", "y = 2"]})
        self.record("a" * 40, [finding("a.py", 2)], shown)
        self.record("b" * 40, [finding("a.py", 2)], shown)
        later = self.record("c" * 40, [], anchors({"a.py": ["x = 1", "y = (2)"]}))
        self.assertEqual(later, {"fixed": 1, "unaddressed": 0, "gone": 0, "repeated": 1, "open": 0, "accept_rate": 100})

    def test_an_unaddressed_finding_fixed_at_a_later_head_is_fixed(self):
        shown = anchors({"a.py": ["x = 1", "y = 2"]})
        self.record("a" * 40, [finding("a.py", 2)], shown)
        self.assertEqual(self.record("b" * 40, [], shown)["unaddressed"], 1)
        later = self.record("c" * 40, [], anchors({"a.py": ["x = 1", "y = (2)"]}))
        self.assertEqual((later["fixed"], later["unaddressed"]), (1, 0))

    def test_a_file_left_out_of_the_prompt_resolves_nothing(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["x = 1", "y = 2"]}))
        # Left out for the budget, or served with no text: the file has no anchors at this head.
        later = self.record("b" * 40, [], {"a.py": {}})
        self.assertEqual((later["fixed"], later["open"]), (0, 1))

    def test_reverting_the_whole_change_to_a_file_is_gone_not_fixed(self):
        self.review("a" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        later, body = self.review("b" * 40, [], [], "--post")
        self.assertEqual((later["state"], later["outcomes"]["fixed"], later["outcomes"]["gone"]), ("empty", 0, 1))
        self.assertIsNone(later["outcomes"]["accept_rate"])
        self.assertIn("0 fixed and 0 left unchanged at a later review (accept rate not available). "
                      "1 gone from the change with no sign of a fix", body)

    def test_a_hunk_that_left_the_diff_is_gone_not_fixed(self):
        # Reverted to the base, or rebased into it: the diff no longer shows the place at all.
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()", "after()"]}))
        later = self.record("b" * 40, [], {"a.py": {20: "other_change()"}}, changed_paths={"a.py"})
        self.assertEqual((later["fixed"], later["gone"], later["open"], later["accept_rate"]), (0, 1, 0, None))

    def test_a_changed_line_next_to_either_recorded_neighbor_is_fixed(self):
        for shown in ({1: "before()", 2: "safe()", 30: "elsewhere()"}, {7: "other()", 8: "after()"},
                      {1: "before()", 2: "", 3: "after()"}):
            with self.subTest(shown=shown):
                (self.tmp / outcomes.NAME).unlink(missing_ok=True)
                self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()", "after()"]}))
                later = self.record("b" * 40, [], {"a.py": shown}, changed_paths={"a.py"})
                self.assertEqual((later["fixed"], later["gone"], later["accept_rate"]), (1, 0, 100))

    def test_a_line_number_or_a_neighbor_elsewhere_is_no_evidence_of_a_fix(self):
        # The cited lines were all that was shown; a rebase puts other code at the same line number.
        self.record("a" * 40, [finding("a.py", 2, end=3)], {"a.py": {2: "suspect()", 3: "more()"}})
        later = self.record("b" * 40, [], {"a.py": {2: "unrelated()"}}, changed_paths={"a.py"})
        self.assertEqual((later["fixed"], later["gone"]), (0, 1))
        # A neighbor from another hunk says nothing about the cited place.
        (self.tmp / outcomes.NAME).unlink()
        self.record("a" * 40, [finding("a.py", 9)], {"a.py": {1: "before()", 9: "suspect()"}})
        later = self.record("b" * 40, [], {"a.py": {1: "before()", 2: "other()"}}, changed_paths={"a.py"})
        self.assertEqual((later["fixed"], later["gone"]), (0, 1))
        # Nor does a neighbor that now occurs twice.
        (self.tmp / outcomes.NAME).unlink()
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["}", "suspect()"]}))
        later = self.record("b" * 40, [], anchors({"a.py": ["}", "other()", "}", "more()"]}), changed_paths={"a.py"})
        self.assertEqual((later["fixed"], later["gone"]), (0, 1))

    def test_rows_fixed_under_the_old_rule_become_gone(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["x = 1", "y = 2"]}))
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("UPDATE findings SET status='fixed', later_head=?", ("b" * 40,))
            db.execute("PRAGMA user_version=0")
        later = self.record("c" * 40, [], anchors({"a.py": ["x = 1"]}))
        self.assertEqual((later["fixed"], later["gone"], later["accept_rate"]), (0, 1, None))
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        # A row fixed under the new rule stays fixed.
        self.record("d" * 40, [finding("a.py", 1, "New")], anchors({"a.py": ["x = 1", "y = 3"]}))
        self.assertEqual(self.record("e" * 40, [], anchors({"a.py": ["x = 2", "y = 3"]}))["fixed"], 1)

    def test_another_identical_line_does_not_stand_in_for_the_fixed_occurrence(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({
            "a.py": ["before_first()", "suspect()", "after_first()", "before_second()", "suspect()", "after_second()"]}))
        later = self.record("b" * 40, [], anchors({
            "a.py": ["before_first()", "corrected()", "after_first()", "before_second()", "suspect()", "after_second()"]}))
        self.assertEqual((later["fixed"], later["unaddressed"]), (1, 0))

    def test_different_messages_at_the_same_place_remain_distinct(self):
        self.review("a" * 40, ["starter()", "suspect()"], [finding("app.py", 2)], "--post")
        later, body = self.review("b" * 40, ["starter()", "suspect()", "extra()"],
                                  [finding("app.py", 2, "Reworded finding")], "--post")
        self.assertEqual((later["outcomes"]["repeated"], later["outcomes"]["unaddressed"]), (0, 1))
        self.assertIn("accept rate 0%", body)

    def test_interior_whitespace_is_part_of_the_cited_code(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", 'x = "a  b"']}))
        later = self.record("b" * 40, [], anchors({"a.py": ["before()", 'x = "a b"']}))
        self.assertEqual((later["fixed"], later["unaddressed"]), (1, 0))

    def test_indenting_the_cited_code_is_a_change(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["if allowed:", "suspect()"]}))
        later = self.record("b" * 40, [], anchors({"a.py": ["if allowed:", "    suspect()"]}))
        self.assertEqual((later["fixed"], later["unaddressed"]), (1, 0))

    def test_edit_inside_a_citation_is_a_fix(self):
        self.record("a" * 40, [finding("a.py", 2, end=4)], anchors({
            "a.py": ["before()", "start()", "suspect()", "end()", "after()"],
        }))
        later = self.record("b" * 40, [], anchors({
            "a.py": ["before()", "start()", "corrected()", "end()", "after()"],
        }))
        self.assertEqual((later["fixed"], later["gone"]), (1, 0))

    def test_inserting_code_before_an_unchanged_citation_is_not_a_fix(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()"]}))
        later = self.record("b" * 40, [], anchors({"a.py": ["before()", "inserted()", "suspect()"]}))
        self.assertEqual((later["fixed"], later["gone"]), (0, 1))

    def test_the_same_finding_can_repeat_after_an_edit_at_its_location(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect(a)", "after()"]}))
        later = self.record("b" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect(b)", "after()"]}))
        self.assertEqual((later["fixed"], later["repeated"]), (0, 1))

    def test_an_incomplete_file_does_not_close_an_unshown_citation(self):
        self.record("a" * 40, [finding("a.py", 2)], anchors({"a.py": ["before()", "suspect()"]}))
        summary, _ = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [], {"a.py": {20: "other()"}},
                                      changed_paths={"a.py"}, complete_paths=set())
        self.assertEqual((summary["open"], summary["gone"]), (1, 0))

    def test_a_confirmed_repeat_links_even_when_the_file_is_incomplete(self):
        shown = anchors({"a.py": ["before()", "suspect()", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], shown)
        _, plan = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [issue], shown, {"a.py"}, set())
        summary = outcomes.commit(self.tmp, plan)
        self.assertEqual((summary["open"], summary["repeated"]), (1, 1))

    def test_repeat_at_the_same_reviewed_head_supersedes_an_inferred_fix(self):
        first = anchors({"a.py": ["before()", "suspect(a)", "after()"]})
        edited = anchors({"a.py": ["before()", "suspect(b)", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], first)
        self.assertEqual(self.record("b" * 40, [], edited)["fixed"], 1)
        summary = self.record("b" * 40, [issue], edited)
        self.assertEqual((summary["fixed"], summary["repeated"]), (0, 1))

    def test_prepared_repeat_supersedes_an_intervening_same_head_fix(self):
        first = anchors({"a.py": ["before()", "suspect(a)", "after()"]})
        edited = anchors({"a.py": ["before()", "suspect(b)", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], first)
        _, plan = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [issue], edited)
        self.assertEqual(self.record("b" * 40, [], edited)["fixed"], 1)
        summary = outcomes.commit(self.tmp, plan)
        self.assertEqual((summary["fixed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_same_head_reviews_enrich_an_existing_citation(self):
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], {"a.py": {2: "suspect()"}})
        broader = anchors({"a.py": ["before()", "suspect()", "after()"]})
        self.assertEqual(self.record("a" * 40, [issue], broader)["open"], 1)
        self.record("a" * 40, [issue], {"a.py": {2: "suspect()"}})
        edited = anchors({"a.py": ["before()", "fixed()", "after()"]})
        summary = self.record("b" * 40, [], edited)
        self.assertEqual((summary["fixed"], summary["gone"], summary["open"]), (1, 0, 0))

    def test_same_head_reviews_keep_a_wider_citation(self):
        source = anchors({"a.py": ["before()", "send(", "    secret)", "after()"]})
        narrow, wide = finding("a.py", 2), finding("a.py", 2, end=3)
        for issue in (narrow, wide, narrow):
            self.assertEqual(self.record("a" * 40, [issue], source)["open"], 1)
        edited = anchors({"a.py": ["before()", "send(", "    public)", "after()"]})
        summary = self.record("b" * 40, [], edited)
        self.assertEqual((summary["fixed"], summary["unaddressed"]), (1, 0))

    def test_repeat_can_expand_its_citation_to_include_a_neighbor(self):
        first = anchors({"a.py": ["before()", "suspect(a)", "after()"]})
        edited = anchors({"a.py": ["before()", "suspect(b)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2)], first)
        summary = self.record("b" * 40, [finding("a.py", 2, end=3)], edited)
        self.assertEqual((summary["fixed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_repeat_can_narrow_to_part_of_a_uniquely_located_citation(self):
        shown = anchors({"a.py": ["before()", "send(", "    secret)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=3)], shown)
        summary = self.record("b" * 40, [finding("a.py", 3)], shown)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_repeat_can_cite_an_unchanged_line_in_an_edited_region(self):
        first = anchors({"a.py": ["before()", "send(topic_a,", "    secret)", "after()"]})
        edited = anchors({"a.py": ["before()", "send(topic_b,", "    secret)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=3)], first)
        summary = self.record("b" * 40, [finding("a.py", 3)], edited)
        self.assertEqual((summary["fixed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_repeat_can_cite_an_unchanged_line_after_an_insertion_in_the_region(self):
        first = anchors({"a.py": ["before()", "send(topic_a,", "    secret)", "after()"]})
        edited = anchors({"a.py": ["before()", "send(topic_b,", "    timeout=5,", "    secret)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=3)], first)
        summary = self.record("b" * 40, [finding("a.py", 4)], edited)
        self.assertEqual((summary["fixed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_new_warning_inside_old_range_needs_shared_cited_source_to_be_a_repeat(self):
        first = anchors({"a.py": ["before()", "log(secret_a)", "cleanup()", "finish()", "after()"]})
        edited = anchors({"a.py": ["before()", "log(secret_a)", "log(secret_b)", "finish()", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=4)], first)
        summary = self.record("b" * 40, [finding("a.py", 3)], edited)
        self.assertEqual((summary["repeated"], summary["open"]), (0, 1))

    def test_a_narrow_citation_needs_evidence_that_a_replaced_region_is_the_same_location(self):
        first = anchors({"a.py": ["before()", "connect(a)", "send(secret_a)", "after()"]})
        edited = anchors({"a.py": ["before()", "disconnect(a)", "send(secret_b)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=3)], first)
        summary = self.record("b" * 40, [finding("a.py", 3)], edited)
        self.assertEqual((summary["fixed"], summary["repeated"], summary["open"]), (1, 0, 1))

    def test_wider_repeat_can_cover_the_whole_original_region_and_both_neighbors(self):
        shown = anchors({"a.py": ["begin()", "before()", "send(secret)", "after()", "end()"]})
        self.record("a" * 40, [finding("a.py", 3)], shown)
        summary = self.record("b" * 40, [finding("a.py", 1, end=5)], shown)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_a_precise_repeat_is_matched_before_a_range_covering_both_findings(self):
        shown = anchors({"a.py": ["one()", "send(secret_a)", "two()", "separator()",
                                   "three()", "send(secret_b)", "four()"]})
        self.record("a" * 40, [finding("a.py", 2), finding("a.py", 6)], shown)
        summary = self.record("b" * 40, [finding("a.py", 1, end=7), finding("a.py", 6)], shown)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (0, 2, 2))

    def test_an_overlapping_old_citation_cannot_claim_an_exact_repeat_or_its_retry(self):
        shown = anchors({"a.py": ["before()", "prepare()", "send(secret_a)", "ping()",
                                   "send(secret_b)", "after()"]})
        precise = finding("a.py", 3)
        self.record("a" * 40, [precise, finding("a.py", 2, end=5)], shown)
        for _ in range(2):
            summary = self.record("b" * 40, [precise], shown)
            self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (1, 1, 1))
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            self.assertEqual(db.execute("SELECT start FROM findings WHERE status='repeated'").fetchall(), [(3,)])

    def test_a_narrowed_repeat_can_match_a_unique_sequence_of_common_lines(self):
        old_lines = ["before()", "setup(a)", "read()", "send()", "read()", "filter()", "send()", "after()"]
        new_lines = old_lines.copy()
        new_lines[1] = "setup(b)"
        self.record("a" * 40, [finding("a.py", 2, end=7)], anchors({"a.py": old_lines}))
        summary = self.record("b" * 40, [finding("a.py", 3, end=4)], anchors({"a.py": new_lines}))
        self.assertEqual((summary["fixed"], summary["repeated"]), (0, 1))

    def test_a_narrowed_quote_with_an_edited_blank_line_is_not_unchanged_source(self):
        old_lines = ["before()", "setup(a)", 'text = """first', "", 'last"""', "send(text)", "after()"]
        new_lines = ["before()", "setup(b)", 'text = """first', 'last"""', "send(text)", "after()"]
        self.record("a" * 40, [finding("a.py", 2, end=6)], anchors({"a.py": old_lines}))
        summary = self.record("b" * 40, [finding("a.py", 3, end=4)], anchors({"a.py": new_lines}))
        self.assertEqual((summary["fixed"], summary["repeated"]), (1, 0))

    def test_a_replacement_shorter_than_the_original_quote_needs_shared_source(self):
        old_lines = ["before()", "log(secret_a)", "cleanup()", "finish()", "after()"]
        new_lines = ["before()", "log(secret_b)", "after()"]
        self.record("a" * 40, [finding("a.py", 2, end=4)], anchors({"a.py": old_lines}))
        summary = self.record("b" * 40, [finding("a.py", 1, end=2)], anchors({"a.py": new_lines}))
        self.assertEqual((summary["fixed"], summary["repeated"]), (1, 0))

    def test_an_inserted_call_with_different_interior_whitespace_is_a_separate_warning(self):
        original = ['send("""first', "", 'last""")']
        inserted = ['send("""first', 'last""")']
        first = anchors({"a.py": ["before()", *original, "after()"]})
        edited = anchors({"a.py": ["before()", *inserted, *original, "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=4)], first)
        summary = self.record("b" * 40, [finding("a.py", 2, end=3)], edited)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (1, 0, 1))

    def test_a_narrowed_repeat_must_be_unique_even_if_the_full_quote_is_unique(self):
        shown = anchors({"a.py": ["before()", "log(secret)", "cleanup()", "log(secret)", "after()"]})
        self.record("a" * 40, [finding("a.py", 2, end=4)], shown)
        summary = self.record("b" * 40, [finding("a.py", 4)], shown)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (1, 0, 1))

    def test_a_narrowed_match_can_take_precedence_over_a_widened_match(self):
        shown = anchors({"a.py": ["one()", "send(secret_a)", "two()", "separator()",
                                   "three()", "send(", "    secret_b)", "four()"]})
        self.record("a" * 40, [finding("a.py", 2), finding("a.py", 6, end=7)], shown)
        summary = self.record("b" * 40, [finding("a.py", 1, end=8), finding("a.py", 7)], shown)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (0, 2, 2))

    def test_same_head_repeat_supersedes_a_gone_classification(self):
        issue = finding("a.py", 2)
        first = anchors({"a.py": ["before()", "suspect()", "after()"]})
        split = {"a.py": {1: "before()", 2: "suspect()", 50: "after()"}}
        self.record("a" * 40, [issue], first)
        _, repeat = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [issue], split)
        self.assertEqual(self.record("b" * 40, [], split)["gone"], 1)
        self.assertEqual(outcomes.preview(self.tmp, repeat)["repeated"], 1)
        summary = self.record("b" * 40, [issue], split)
        self.assertEqual((summary["gone"], summary["repeated"], summary["open"]), (0, 1, 1))

    def test_warning_on_an_inserted_call_does_not_replace_the_original_warning(self):
        first = anchors({"a.py": ["before()", "log(secret_a)", "after()"]})
        edited = anchors({"a.py": ["before()", "log(secret_b)", "log(secret_a)", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], first)
        summary = self.record("b" * 40, [issue], edited)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (1, 0, 1))

    def test_a_single_neighbor_does_not_disambiguate_identical_calls(self):
        first = anchors({"a.py": ["before()", "log(secret)", "after()"]})
        edited = anchors({"a.py": ["before()", "log(secret)", "log(secret)", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], first)
        summary = self.record("b" * 40, [issue], edited)
        self.assertEqual((summary["unaddressed"], summary["repeated"], summary["open"]), (1, 0, 1))

    def test_cited_lines_cannot_match_across_unshown_lines(self):
        self.record("a" * 40, [finding("a.py", 1, end=2)], {"a.py": {1: "first()", 2: "last()"}})
        later = self.record("b" * 40, [], {"a.py": {4: "first()", 90: "last()"}})
        self.assertEqual((later["gone"], later["unaddressed"]), (1, 0))

    def test_same_message_at_an_unrelated_location_does_not_resolve_as_repeated(self):
        self.record("a" * 40, [finding("a.py", 2)], {"a.py": {1: "first()", 2: "old_call()"}})
        later = self.record("b" * 40, [finding("a.py", 30)], {"a.py": {
            1: "first()", 2: "fixed_call()", 29: "second()", 30: "new_call()",
        }})
        self.assertEqual((later["fixed"], later["repeated"], later["open"]), (1, 0, 1))

    def test_prepared_retry_does_not_overwrite_a_newer_outcome(self):
        previous = anchors({"a.py": ["before()", "suspect()"]})
        fixed = anchors({"a.py": ["before()", "fixed()"]})
        self.record("a" * 40, [finding("a.py", 2)], previous)
        _, plan = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [], previous)
        self.assertEqual(self.record("c" * 40, [], fixed)["fixed"], 1)
        retry = outcomes.commit(self.tmp, json.loads(json.dumps(plan)))
        self.assertEqual((retry["fixed"], retry["unaddressed"]), (1, 0))

    def test_same_head_repeat_takes_precedence_over_an_unchanged_preview(self):
        shown = anchors({"a.py": ["before()", "suspect()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], shown)
        _, unchanged = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [], shown)
        _, repeated = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [issue], shown)
        outcomes.commit(self.tmp, unchanged)
        latest = outcomes.commit(self.tmp, repeated)
        self.assertEqual((latest["repeated"], latest["unaddressed"], latest["open"]), (1, 0, 1))

    def test_identical_new_code_elsewhere_does_not_hide_a_fix(self):
        self.record("a" * 40, [finding("a.py", 2)], {"a.py": {1: "before()", 2: "suspect()"}})
        later = self.record("b" * 40, [], {"a.py": {1: "before()", 2: "fixed()", 30: "suspect()"}})
        self.assertEqual((later["fixed"], later["unaddressed"]), (1, 0))

    def test_nonunique_original_neighbor_does_not_prove_a_fix(self):
        self.record("a" * 40, [finding("a.py", 2)], {"a.py": {
            1: "shared()", 2: "suspect()", 21: "shared()", 22: "different()",
        }})
        later = self.record("b" * 40, [], {"a.py": {21: "shared()", 22: "different()"}})
        self.assertEqual((later["fixed"], later["gone"]), (0, 1))

    def test_legacy_single_line_can_remain_unchanged(self):
        shown = anchors({"a.py": ["suspect()"]})
        self.record("a" * 40, [finding("a.py", 1)], shown)
        with sqlite3.connect(self.tmp / outcomes.NAME) as db:
            db.execute("UPDATE findings SET cited=?", (json.dumps(["suspect()"]),))
        later = self.record("b" * 40, [], shown)
        self.assertEqual((later["unaddressed"], later["gone"]), (1, 0))

    def test_empty_citation_leaves_pending_count_if_file_is_reverted(self):
        self.record("a" * 40, [finding("a.py", 1)], {"a.py": {1: "\n"}})
        later = self.record("b" * 40, [], {}, changed_paths=set())
        self.assertEqual((later["gone"], later["open"]), (1, 0))

    def test_prepared_publication_commits_outcomes_on_retry(self):
        head = "a" * 40
        tracked, plan = outcomes.prepare(
            self.tmp, CHANGE_URL, head, [finding("a.py", 1)], anchors({"a.py": ["suspect()"]}),
        )
        prepared = json.dumps({"provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head, "cursor_invocations": 1,
                               "cursor_usage": None, "outcomes": tracked, "_outcome_plan": plan})
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
        with patch.object(cli, "execute", side_effect=lambda args: (json.loads(prepared), 0)), \
             patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli, "publish", side_effect=[source.ReviewError("Head moved"), None]):
            failed, _ = cli.run_request(args)
            self.assertNotIn("outcomes", failed)
            self.assertFalse((self.tmp / outcomes.NAME).exists())
            posted, _ = cli.run_request(args)
        self.assertEqual(posted["outcomes"]["open"], 1)
        self.assertNotIn("_outcome_plan", posted)

    def test_prepared_retry_refreshes_comment_counts_and_preserves_dedupe_bodies(self):
        head = "b" * 40
        shown = anchors({"a.py": ["before()", "suspect()", "after()"]})
        issue = finding("a.py", 2)
        self.record("a" * 40, [issue], shown)
        tracked, plan = outcomes.prepare(self.tmp, CHANGE_URL, head, [], shown)
        prepared = json.dumps({
            "provider": "cursor", "source": CHANGE_URL, "state": "reviewed", "head": head,
            "cursor_invocations": 1, "cursor_usage": None, "outcomes": tracked, "_outcome_plan": plan,
            "findings": [], "checks": [], "omitted": [],
        })
        args = cli.parser().parse_args(["--change", "org/repo#7", "--post"])
        with patch.object(cli, "execute", side_effect=lambda args: (json.loads(prepared), 0)), \
             patch.object(cli.receipt, "build", return_value={}), \
             patch.object(cli.receipt, "render", return_value=("Cost", "Coverage")), \
             patch.object(cli, "post_comment", side_effect=[source.ReviewError("Head moved"), None]) as post:
            cli.run_request(args)
            self.record(head, [issue], shown)
            result, _ = cli.run_request(args)
        original, retry = post.call_args_list
        self.assertIn("1 left unchanged", original.args[3])
        self.assertIn("0 left unchanged", retry.args[3])
        self.assertIn("1 raised again", retry.args[3])
        self.assertEqual(original.kwargs, retry.kwargs)
        self.assertEqual(result["outcomes"]["repeated"], 1)

    def test_outcome_counts_do_not_change_the_identity_of_a_fresh_publication(self):
        head = "b" * 40
        report = {"provider": "cursor", "state": "reviewed", "findings": [], "checks": [], "omitted": [],
                  "receipt": {}}
        tracked = {"fixed": 1, "unaddressed": 0, "gone": 0, "repeated": 0, "open": 0, "accept_rate": 100}
        with patch.object(cli.receipt, "render", return_value=("Cost", "Coverage")), \
             patch.object(cli, "post_comment") as post:
            cli.publish("org/repo#7", head, report)
            cli.publish("org/repo#7", head, dict(report, outcomes=tracked))
        original, later = post.call_args_list
        self.assertNotIn("Tracked findings", original.args[3])
        self.assertIn("Tracked findings", later.args[3])
        self.assertEqual(original.kwargs, later.kwargs)

    def test_blank_cited_lines_do_not_count_as_a_change(self):
        self.record("a" * 40, [finding("a.py", 1, end=2)], anchors({"a.py": ["", "y = 2"]}))
        later = self.record("b" * 40, [], anchors({"a.py": ["y = 2"]}))
        self.assertEqual((later["unaddressed"], later["fixed"]), (1, 0))

    def test_whitespace_only_lines_inside_a_citation_are_source(self):
        self.record("a" * 40, [finding("a.py", 2, end=4)], anchors({
            "a.py": ["before()", 'script = """first', "    ", 'last"""', "after()"],
        }))
        later = self.record("b" * 40, [], anchors({
            "a.py": ["before()", 'script = """first', 'last"""', "after()"],
        }))
        self.assertEqual((later["unaddressed"], later["fixed"]), (0, 1))

    def test_reviews_of_one_change_track_what_happens_to_findings(self):
        first, body = self.review("a" * 40, ["x = 1", "y = 2"], [finding("app.py", 2)], "--post")
        self.assertEqual((first["outcomes"]["open"], "Tracked findings" in body), (1, False))
        second, body = self.review("b" * 40, ["x = 1", "y = (2)"], [], "--post")
        self.assertEqual((second["state"], second["outcomes"]["accept_rate"]), ("reviewed", 100))
        self.assertIn("Tracked findings for this change: 1 fixed and 0 left unchanged at a later review "
                      "(accept rate 100%). 0 gone from the change with no sign of a fix. 0 raised again. "
                      "0 awaiting a later review.", body)
        # A different patch, so the model is asked again rather than the cached answer reused.
        third, body = self.review("c" * 40, ["x = 1", "y = (2)", "z = 3"], [finding("app.py", 3, "New")], "--post")
        self.assertEqual(third["outcomes"], {"fixed": 1, "unaddressed": 0, "gone": 0, "repeated": 0, "open": 1, "accept_rate": 100})
        self.assertIn("1 fixed and 0 left unchanged", body)

    def test_a_deleted_file_retires_its_open_findings(self):
        self.review("a" * 40, ["suspect()"], [finding("app.py", 1)], "--post")
        report, _ = self.review("b" * 40, [], [], "--post", status="removed",
                                patch_text="@@ -1 +0,0 @@\n-suspect()\n")
        self.assertEqual((report["outcomes"]["gone"], report["outcomes"]["open"]), (1, 0))

    def test_nothing_is_tracked_without_a_state_directory_or_when_it_cannot_be_written(self):
        with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(self.tmp / "missing")}):
            report, _ = self.review("a" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        self.assertNotIn("outcomes", report)
        # A review that posts nothing records nothing: the author never saw its findings.
        report, _ = self.review("c" * 40, ["x = 2"], [finding("app.py", 1)])
        self.assertNotIn("outcomes", report)
        self.assertFalse((self.tmp / outcomes.NAME).exists())
        with patch.object(outcomes, "prepare", side_effect=OSError("read-only")):
            report, _ = self.review("b" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        self.assertEqual((report["state"], "outcomes" in report), ("reviewed", False))

    def test_a_failed_publication_does_not_record_or_resolve_a_finding(self):
        failed, _ = self.review("a" * 40, ["x = 1"], [finding("app.py", 1)], "--post", fail_post=True)
        self.assertEqual(failed["publication"], "failed")
        self.assertFalse((self.tmp / outcomes.NAME).exists())
        self.review("b" * 40, ["x = 1"], [finding("app.py", 1)], "--post")
        failed, _ = self.review("c" * 40, ["x = 2"], [], "--post", fail_post=True)
        self.assertNotIn("outcomes", failed)
        observed, _ = outcomes.prepare(self.tmp, CHANGE_URL, "b" * 40, [], {})
        self.assertEqual((observed["open"], observed["fixed"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
