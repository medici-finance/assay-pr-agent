import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unicodedata
import unittest
from unittest.mock import patch

from cursor_pr import cli, engine, history, history_signals, settings, setup, shepherd_recheck, source
from cursor_pr.config import project_from
from cursor_pr.poll import review_options

DAY = 86400
# The base commit's committer time. History is measured back from it, not from the clock.
BASE_TIME = 1_750_000_000


def takes_since_as_filter():
    """Whether this Git takes --since-as-filter (2.37 and later). An older one leaves signals unavailable,
    and no Git at all skips only the tests that need one."""
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True, env=env, capture_output=True)
            return subprocess.run(["git", "-C", tmp, "rev-list", "--all", "--since-as-filter=2000-01-01 00:00:00 +0000"],
                                  capture_output=True, env=env).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class Repo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        # `init -b` needs Git 2.28: the tests that run on any Git build their repository without it.
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")

    def git(self, *args, author="dev@example.org", when=BASE_TIME):
        stamp = f"@{when} +0000"
        env = dict(os.environ, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_NAME="Dev",
                   GIT_COMMITTER_EMAIL=author, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp,
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(["git", *args], cwd=self.root, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, path, message, *, author="dev@example.org", days_before=1):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as handle:
            handle.write(message + "\n")
        when = BASE_TIME - days_before * DAY
        self.git("add", "--", path, when=when)
        self.git("commit", "-qm", message, author=author, when=when)
        return self.git("rev-parse", "HEAD")


@unittest.skipUnless(takes_since_as_filter(), "this Git does not take --since-as-filter (Git 2.37 or later)")
class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)

    def history(self):
        """hot.py: 8 commits in the window. busy.py: 4 authors. reverted.py: one revert. calm.py: neither."""
        repo = self.repo
        # Old activity, before the window, counts for nothing.
        for n in range(10):
            repo.commit("old.py", f"old change {n}", days_before=history_signals.WINDOW_DAYS + 30 + n)
            repo.commit("calm.py", f'Revert "old change {n}"', days_before=history_signals.WINDOW_DAYS + 30 + n)
        for n in range(8):
            repo.commit("hot.py", f"tweak {n}", days_before=10 + n)
        for n in range(4):
            repo.commit("busy.py", f"edit {n}", author=f"person{n}@example.org", days_before=20 + n)
        repo.commit("reverted.py", "Add the feature", days_before=40)
        revert = repo.commit("reverted.py", 'Revert "Add the feature"', days_before=39)
        repo.commit("calm.py", "one edit", days_before=5)
        base = repo.commit("unrelated.txt", "base", days_before=0)
        return base, revert

    def test_churn_and_reverts_in_the_window_before_the_base(self):
        base, revert = self.history()
        # Commits after the base belong to the change, not its history.
        for n in range(10):
            self.repo.commit("calm.py", f"hotfix: change {n}", days_before=-1)
        result = history_signals.screen(self.repo.root, base, {"hot.py", "busy.py", "reverted.py", "calm.py", "new.py"})
        self.assertEqual(result["state"], "complete")
        self.assertEqual((result["history_head"], result["truncated"], result["unscreened"]), (base, False, []))
        self.assertEqual(result["since"], history_signals.day(BASE_TIME - history_signals.WINDOW_DAYS * DAY))
        kinds = [(a["path"], a["kind"]) for a in result["advisories"]]
        # The revert of reverted.py is named once, as revert history, and not again as broke-before. (That a fix
        # after the base pairs with nothing is f.py's case in the broke-before test.)
        self.assertEqual(kinds, [("reverted.py", "revert-history"), ("busy.py", "churn-hotspot"),
                                 ("hot.py", "churn-hotspot")])
        reverted, busy, hot = (a["detail"] for a in result["advisories"])
        self.assertIn(revert[:12], reverted)
        self.assertIn("1 revert or hot-fix commit(s)", reverted)
        self.assertIn("4 commit(s) by 4 author(s)", busy)
        self.assertIn("8 commit(s) by 1 author(s)", hot)
        # Nothing a commit says reaches the advisory: no subject and no e-mail address.
        text = " ".join(a["detail"] for a in result["advisories"])
        self.assertNotIn("Add the feature", text)
        self.assertNotIn("@", text)

    def test_below_both_thresholds_is_no_hotspot(self):
        for n in range(history_signals.CHURN_COMMITS - 1):
            self.repo.commit("warm.py", f"edit {n}", author=f"p{n % (history_signals.CHURN_AUTHORS - 1)}@example.org")
        base = self.repo.commit("x.txt", "base", days_before=0)
        self.assertEqual(history_signals.screen(self.repo.root, base, {"warm.py"})["advisories"], [])

    def test_hot_fix_subjects_count_and_ordinary_words_do_not(self):
        self.repo.commit("a.py", "hotfix: stop the crash")
        self.repo.commit("a.py", "Hot-fix the parser")
        self.repo.commit("a.py", "Not at the start: prerevert")
        self.repo.commit("b.py", "Document how to revert a deploy")
        for subject in ("revert-button: restyle", "hotfix/1.2 branch cleanup", "revert_handler: rename", "Revertible",
                        "revert.ts: handle nil", "hotfix.yml: bump runner", "Revert,py tidy"):
            self.repo.commit("c.py", subject)
        for subject in ("Reverts #123", "Reverted the parser change", "Hotfixes for login", 'Revert "x"', "hotfix(api): y",
                        "Reverted.", "Revert; see below"):
            self.repo.commit("d.py", subject)
        base = self.repo.commit("x.txt", "base", days_before=0)
        result = history_signals.screen(self.repo.root, base, {"a.py", "b.py", "c.py", "d.py"})
        self.assertEqual([(a["path"], a["kind"]) for a in result["advisories"]],
                         [("a.py", "revert-history"), ("d.py", "revert-history")])
        self.assertIn("2 revert or hot-fix commit(s)", result["advisories"][0]["detail"])
        self.assertIn("7 revert or hot-fix commit(s)", result["advisories"][1]["detail"])

    def test_a_commit_whose_next_commit_to_the_file_fixes_it_soon_broke_before(self):
        repo = self.repo
        change = repo.commit("a.py", "Add the parser", days_before=30)
        fix = repo.commit("a.py", "Fix the parser", days_before=25)
        # Too late: the fix comes after the 14 days.
        repo.commit("b.py", "Add the cache", days_before=40)
        repo.commit("b.py", "fix: cache", days_before=40 - history_signals.FOLLOW_DAYS - 1)
        # A fix of another file does not follow a commit to this one.
        repo.commit("c.py", "Add the thing", days_before=30)
        repo.commit("e.py", "fix: other", days_before=29)
        # Only the commit right before the fix counts, not every commit of the days before it.
        repo.commit("d.py", "edit one", days_before=12)
        second = repo.commit("d.py", "edit two", days_before=11)
        fixed = repo.commit("d.py", "fix(api): edit two", days_before=10)
        # A revert followed this edit: it is named as revert history, not again here. The fix after the next edit is.
        repo.commit("r.py", "edit", days_before=20)
        repo.commit("r.py", 'Revert "edit"', days_before=19)
        undone = repo.commit("r.py", "edit again", days_before=18)
        mended = repo.commit("r.py", "Fixes the edit", days_before=17)
        # A revert is named as revert history only: neither the commit it undid nor the revert itself, which the
        # next fix follows, is paired here.
        repo.commit("t.py", "edit", days_before=9)
        repo.commit("t.py", 'Revert "edit"', days_before=8)
        repo.commit("t.py", "fix: t", days_before=7)
        # Words that only look like a fix.
        for path, subject in (("g.py", "fixup! edit"), ("h.py", "Prefix the names"), ("i.py", "fix-ups for docs")):
            repo.commit(path, "edit", days_before=8)
            repo.commit(path, subject, days_before=7)
        repo.commit("f.py", "change", days_before=3)
        base = repo.commit("x.txt", "base", days_before=0)
        # A fix after the base belongs to the change under review, not its history.
        repo.commit("f.py", "fix: change", days_before=-1)
        paths = {"a.py", "b.py", "c.py", "d.py", "e.py", "f.py", "g.py", "h.py", "i.py", "r.py", "t.py"}
        result = history_signals.screen(repo.root, base, paths)
        self.assertEqual((result["state"], result["follow_days"]), ("complete", history_signals.FOLLOW_DAYS))
        broke = {a["path"]: a["detail"] for a in result["advisories"] if a["kind"] == "broke-before"}
        self.assertEqual(sorted(broke), ["a.py", "d.py", "r.py"])
        self.assertIn("revert-history", [a["kind"] for a in result["advisories"] if a["path"] == "r.py"])
        self.assertIn(f"1 commit(s) to this file were followed, as the next commit to it and within 14 days, by a fix "
                      f"in the 90 days up to base {base[:12]}: {undone[:12]} ", broke["r.py"])
        self.assertIn(f"then {mended[:12]}", broke["r.py"])
        day = history_signals.day
        self.assertIn(f"1 commit(s) to this file were followed, as the next commit to it and within 14 days, by a fix "
                      f"in the 90 days up to base {base[:12]}: {change[:12]} ({day(BASE_TIME - 30 * DAY)}) "
                      f"then {fix[:12]} ({day(BASE_TIME - 25 * DAY)}).", broke["a.py"])
        self.assertIn(f"{second[:12]} ({day(BASE_TIME - 11 * DAY)}) then {fixed[:12]}", broke["d.py"])
        self.assertTrue(broke["d.py"].startswith("1 commit(s)"))
        # Nothing a commit says reaches the advisory: no subject and no e-mail address.
        text = " ".join(broke.values())
        for said in ("parser", "edit", "Revert", "@"):
            self.assertNotIn(said, text)

    def test_the_commit_limit_is_reported_and_counts_become_lower_bounds(self):
        for n in range(6):
            self.repo.commit("hot.py", f"Revert {n}", days_before=n + 1)
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "MAX_COMMITS", 3), patch.object(history_signals, "CHURN_COMMITS", 3):
            result = history_signals.screen(self.repo.root, base, {"hot.py"})
        self.assertEqual((result["commits_read"], result["truncated"]), (3, True))
        self.assertEqual([a["kind"] for a in result["advisories"]], ["revert-history", "churn-hotspot"])
        self.assertTrue(all(a["detail"].startswith("at least 3 ") for a in result["advisories"]))
        self.assertIn("The commit limit was reached", "\n".join(history_signals.summary(result)))

    def test_a_window_that_holds_exactly_the_limit_is_not_cut_short(self):
        for n in range(3):
            self.repo.commit("hot.py", f"edit {n}", days_before=n + 1)
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "MAX_COMMITS", 3), patch.object(history_signals, "CHURN_COMMITS", 3):
            result = history_signals.screen(self.repo.root, base, {"hot.py"})
        self.assertEqual((result["commits_read"], result["truncated"]), (3, False))
        self.assertTrue(result["advisories"][0]["detail"].startswith("3 commit(s)"))

    def test_paths_are_literal_and_never_pathspec_magic(self):
        for n in range(3):
            self.repo.commit("hot.py", f"edit {n}", days_before=n + 1)
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "CHURN_COMMITS", 3):
            result = history_signals.screen(self.repo.root, base, {":(glob)**", ":(nope)x", "hot.py"})
        self.assertEqual((result["state"], result["commits_read"]), ("complete", 3))
        self.assertEqual([a["path"] for a in result["advisories"]], ["hot.py"])

    def test_paths_over_the_limit_or_not_diff_paths_are_not_screened(self):
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "MAX_PATHS", 2):
            result = history_signals.screen(self.repo.root, base, {"a.py", "b.py", "c.py", "../up", "tab\there"})
        self.assertEqual(result["state"], "complete")
        self.assertEqual(result["unscreened"], ["../up", "c.py", "tab\there"])

    def test_a_base_that_is_missing_or_a_shallow_checkout_leaves_signals_unavailable(self):
        base = self.repo.commit("x.txt", "base", days_before=0)
        self.assertEqual(history_signals.screen(self.repo.root, "", {"x.txt"})["reason"], "no base commit")
        self.assertEqual(history_signals.screen(self.repo.root, "f" * 40, {"x.txt"})["reason"],
                         "history could not be read")
        self.repo.commit("x.txt", "after", days_before=-1)
        clone = Path(self.repo.tmp.name) / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo.root}", str(clone)], check=True)
        result = history_signals.screen(clone, self.repo.git("rev-parse", "HEAD"), {"x.txt"})
        self.assertEqual((result["state"], result["reason"]), ("unavailable", "shallow checkout"))
        self.assertEqual(history_signals.screen(self.repo.root, base, {"x.txt"})["state"], "complete")

    def test_a_date_past_the_year_9999_leaves_signals_unavailable_and_does_not_fail_the_review(self):
        base = self.repo.commit("x.txt", "base", days_before=0)
        far = history_signals.LAST_SECOND + 1
        output = f"\0{base}\0{far}\0x@example.org\0Revert it\0\nx.txt\0".encode()
        real = history_signals.run
        with patch.object(history_signals, "run", side_effect=lambda args, **kw:
                          output if "log" in args else real(args, **kw)):
            self.assertEqual(history_signals.screen(self.repo.root, base, {"x.txt"})["reason"],
                             "history could not be read")
        with patch.object(history_signals, "run", side_effect=lambda args, **kw:
                          f"{base}\0{far}".encode() if "show" in args else real(args, **kw)):
            self.assertEqual(history_signals.screen(self.repo.root, base, {"x.txt"})["reason"],
                             "history could not be read")

    def test_a_base_dated_after_2099_has_no_window_git_can_read(self):
        self.repo.commit("a.py", "Revert it", days_before=1)
        late = (history_signals.LAST_BASE_SECOND + 1 - BASE_TIME) // DAY + 1
        base = self.repo.commit("x.txt", "base", days_before=-late)
        self.assertEqual(history_signals.screen(self.repo.root, base, {"a.py"})["reason"],
                         "history could not be read")

    def test_the_walk_stops_a_margin_before_the_window_and_never_fetches(self):
        base = self.repo.commit("a.py", "base", days_before=0)
        calls = []
        real = history_signals.run

        def record(args, **kw):
            calls.append((args, kw))
            return real(args, **kw)
        with patch.object(history_signals, "run", side_effect=record):
            self.assertEqual(history_signals.screen(self.repo.root, base, {"a.py"})["state"], "complete")
        args, kw = calls[-1]
        start = BASE_TIME - history_signals.WINDOW_DAYS * DAY
        self.assertIn(f"--since={history_signals.moment(start - history_signals.WALK_MARGIN_DAYS * DAY)}", args)
        self.assertIn(f"--since-as-filter={history_signals.moment(start)}", args)
        self.assertTrue(all(kw["env"]["GIT_NO_LAZY_FETCH"] == "1" for _, kw in calls))

    def test_a_change_and_its_revert_on_the_side_of_a_merge_are_read(self):
        self.repo.commit("a.py", "start", days_before=10)
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit("a.py", "feature edit", days_before=9)
        self.repo.git("checkout", "-q", "main")
        (self.repo.root / "a.py").write_text("start\nx\n")
        self.repo.git("commit", "-qam", "X", when=BASE_TIME - 8 * DAY)
        reverted = self.repo.git("revert", "--no-edit", "HEAD", when=BASE_TIME - 7 * DAY) and \
            self.repo.git("rev-parse", "HEAD")
        self.repo.git("merge", "-q", "-X", "theirs", "--no-edit", "feature", when=BASE_TIME - 6 * DAY)
        base = self.repo.commit("x.txt", "base", days_before=0)
        result = history_signals.screen(self.repo.root, base, {"a.py"})
        self.assertEqual([a["kind"] for a in result["advisories"]], ["revert-history"])
        self.assertIn(reverted[:12], result["advisories"][0]["detail"])

    def test_old_dated_ancestors_do_not_hide_an_older_commit_dated_in_the_window(self):
        inside = self.repo.commit("a.py", "Revert the parser change", days_before=5)
        # A clock behind by a year on the commits after it: Git's --since would stop walking at them.
        for n in range(8):
            self.repo.commit("x.txt", f"skewed {n}", days_before=400 + n)
        base = self.repo.commit("x.txt", "base", days_before=0)
        result = history_signals.screen(self.repo.root, base, {"a.py"})
        self.assertEqual([a["kind"] for a in result["advisories"]], ["revert-history"])
        self.assertIn(inside[:12], result["advisories"][0]["detail"])

    def test_ancestors_dated_after_the_base_are_outside_the_window(self):
        for n in range(3):
            self.repo.commit("a.py", f"Revert step {n}", days_before=-30 - n)
        kept = self.repo.commit("b.py", "Revert the kept one", days_before=2)
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "MAX_COMMITS", 1):
            result = history_signals.screen(self.repo.root, base, {"a.py", "b.py"})
        self.assertEqual([a["path"] for a in result["advisories"]], ["b.py"])
        self.assertIn(kept[:12], result["advisories"][0]["detail"])
        self.assertEqual((result["commits_read"], result["truncated"]), (1, False))

    def test_a_name_with_a_non_breaking_space_is_screened_and_control_characters_are_not(self):
        name = "notes\u00a0v2.py"
        first = self.repo.commit(name, "Revert the notes", days_before=2)
        base = self.repo.commit("x.txt", "base", days_before=0)
        result = history_signals.screen(self.repo.root, base, {name, "bell\x07.py", "c1\x85.py", "del\x7f.py"})
        self.assertEqual(result["unscreened"], ["bell\x07.py", "c1\x85.py", "del\x7f.py"])
        self.assertEqual([(a["path"], a["kind"]) for a in result["advisories"]], [(name, "revert-history")])
        self.assertIn(first[:12], result["advisories"][0]["detail"])

    def test_checkout_log_settings_do_not_change_what_is_read(self):
        root = self.repo.commit("a.py", "Revert the first commit", days_before=3)
        self.repo.commit("a.py", "edit", days_before=2)
        base = self.repo.commit("x.txt", "base", days_before=0)
        self.repo.git("config", "log.showRoot", "false")
        self.repo.git("config", "log.follow", "true")
        result = history_signals.screen(self.repo.root, base, {"a.py"})
        self.assertEqual((result["state"], result["commits_read"]), ("complete", 2))
        self.assertIn(root[:12], result["advisories"][0]["detail"])

    def test_a_window_that_starts_before_nine_digit_times_is_filtered_by_time(self):
        early = 50_000_000
        for n in range(3):
            self.repo.commit("a.py", f"edit {n}", days_before=(BASE_TIME - early) // DAY + 100 - n)
        inside = self.repo.commit("a.py", "Revert edit", days_before=(BASE_TIME - early) // DAY + 10)
        base = self.repo.commit("x.txt", "base", days_before=(BASE_TIME - early) // DAY)
        result = history_signals.screen(self.repo.root, base, {"a.py"})
        self.assertEqual(result["state"], "complete")
        self.assertEqual([a["kind"] for a in result["advisories"]], ["revert-history"])
        self.assertIn(inside[:12], result["advisories"][0]["detail"])
        self.assertIn("1 revert", result["advisories"][0]["detail"])

    def test_a_date_this_platform_cannot_write_leaves_signals_unavailable(self):
        self.repo.commit("a.py", "Revert it", days_before=1)
        base = self.repo.commit("x.txt", "base", days_before=0)
        real = history_signals.day
        with patch.object(history_signals, "day", side_effect=lambda stamp: real(stamp) if stamp < BASE_TIME - DAY
                          else (_ for _ in ()).throw(OSError("out of range"))):
            self.assertEqual(history_signals.screen(self.repo.root, base, {"a.py"})["reason"],
                             "history could not be read")

    def test_a_slow_read_ends_at_the_deadline(self):
        base = self.repo.commit("x.txt", "base", days_before=0)
        with patch.object(history_signals, "DEADLINE", 0):
            self.assertEqual(history_signals.screen(self.repo.root, base, {"x.txt"})["reason"],
                             "history could not be read")


class OlderGitTests(unittest.TestCase):
    def test_a_git_that_refuses_since_as_filter_leaves_signals_unavailable(self):
        repo = Repo()
        self.addCleanup(repo.tmp.cleanup)
        base = repo.commit("a.py", "Revert it", days_before=0)
        real = history_signals.run

        def older(args, **kw):
            # What Git 2.36 does with an option it does not know.
            if any(arg.startswith("--since-as-filter") for arg in args):
                raise source.ReviewError("git log exited 128: fatal: unrecognized argument: --since-as-filter")
            return real(args, **kw)
        with patch.object(history_signals, "run", side_effect=older):
            result = history_signals.screen(repo.root, base, {"a.py"})
        self.assertEqual((result["state"], result["reason"], result["advisories"]),
                         ("unavailable", "history could not be read", []))


class ParseTests(unittest.TestCase):
    def test_records_are_split_at_the_empty_field(self):
        a, b = "a" * 40, "b" * 40
        output = f"\0{a}\0{BASE_TIME}\0x@example.org\0\0\nlib/one.py\0two.py\0\0{b}\0{BASE_TIME}\0y@example.org\0subject\0\nthree.py\0"
        self.assertEqual(history_signals.commits(output), [
            (a, BASE_TIME, "x@example.org", "", ["lib/one.py", "two.py"]),
            (b, BASE_TIME, "y@example.org", "subject", ["three.py"])])
        self.assertEqual(history_signals.commits(""), [])
        # A commit git lists without paths is followed straight by the next record.
        self.assertEqual(history_signals.commits(f"\0{a}\0{BASE_TIME}\0x\0empty\0\0{b}\0{BASE_TIME}\0y\0s\0\nf\0"),
                         [(a, BASE_TIME, "x", "empty", []), (b, BASE_TIME, "y", "s", ["f"])])
        for broken in ("junk\0", f"\0{a}\0soon\0x\0s\0\nf\0", f"\0{a}\0{BASE_TIME}\0",
                       f"\0{a}\0{history_signals.LAST_SECOND + 1}\0x\0Revert\0\nf\0"):
            with self.subTest(output=broken), self.assertRaises(ValueError):
                history_signals.commits(broken)


class BrokeBeforeTests(unittest.TestCase):
    BASE = "c" * 40

    def advise(self, rows, truncated=False):
        rows = rows + ([("f" * 40, BASE_TIME - 89 * DAY, "a@example.org", "x", ["z.py"])] if truncated else [])
        with patch.object(history_signals, "MAX_COMMITS", len(rows) - 1 if truncated else 500):
            return history_signals.advise({}, self.BASE, ["a.py"], ["a.py"], rows, BASE_TIME - 90 * DAY, BASE_TIME,
                                          "2025-03-17")

    def test_of_two_commits_at_the_same_time_the_one_git_lists_first_is_the_later(self):
        first, second = "1" * 40, "2" * 40
        # git lists `second` first, so it came after `first`: the fix follows the edit.
        rows = [(second, BASE_TIME - DAY, "a@example.org", "fix: it", ["a.py"]),
                (first, BASE_TIME - DAY, "a@example.org", "edit", ["a.py"])]
        detail = self.advise(rows)["advisories"][0]["detail"]
        self.assertIn(f"{first[:12]} (", detail)
        self.assertIn(f"then {second[:12]}", detail)
        # Listed the other way round, the edit came after the fix and nothing broke.
        self.assertEqual(self.advise(rows[::-1])["advisories"], [])

    def test_the_newest_pairs_are_named_and_the_detail_fits_the_prompt_room(self):
        rows = [(f"{n + 1:012x}" + "0" * 28, BASE_TIME - n * 3600, "a@example.org", "fix: x", ["a.py"])
                for n in range(1200)]
        result = self.advise(rows, truncated=True)
        detail = next(a["detail"] for a in result["advisories"] if a["kind"] == "broke-before")
        self.assertTrue(detail.startswith("at least 1199 commit(s)"))
        self.assertIn(f"{2:012x} (", detail)
        self.assertIn(f"{3:012x} (", detail)
        self.assertNotIn(f"{4:012x} (", detail)
        self.assertTrue(detail.endswith(" and 1197 more."))
        self.assertLessEqual(len(detail), 300)

    def test_a_cut_read_pairs_only_commits_no_unread_commit_can_sit_between(self):
        fix, edit, unread = "1" * 40, "2" * 40, "3" * 40
        # git lists the fix, then the edit, then a commit the limit leaves unread, whose skewed time puts it
        # between the two: they are not known to be adjacent, so they are not paired.
        rows = [(fix, BASE_TIME - 5 * DAY, "a@example.org", "fix: it", ["a.py"]),
                (edit, BASE_TIME - 7 * DAY, "a@example.org", "edit", ["a.py"]),
                (unread, BASE_TIME - 6 * DAY, "a@example.org", "edit", ["a.py"])]
        with patch.object(history_signals, "MAX_COMMITS", 2):
            advise = history_signals.advise({}, self.BASE, ["a.py"], ["a.py"], rows, BASE_TIME - 90 * DAY,
                                            BASE_TIME, "2025-03-17")
            self.assertTrue(advise["truncated"])
            self.assertEqual(advise["advisories"], [])
            # A pair newer than every unread commit and than the oldest one read is still named.
            newer = [(fix, BASE_TIME - 2 * DAY, "a@example.org", "fix: it", ["a.py"]),
                     (edit, BASE_TIME - 3 * DAY, "a@example.org", "edit", ["a.py"]),
                     ("4" * 40, BASE_TIME - 4 * DAY, "a@example.org", "edit", ["a.py"]),
                     (unread, BASE_TIME - 6 * DAY, "a@example.org", "edit", ["a.py"])]
            with patch.object(history_signals, "MAX_COMMITS", 3):
                kept = history_signals.advise({}, self.BASE, ["a.py"], ["a.py"], newer, BASE_TIME - 90 * DAY,
                                              BASE_TIME, "2025-03-17")
            detail = next(a["detail"] for a in kept["advisories"] if a["kind"] == "broke-before")
            self.assertTrue(detail.startswith("at least 1 commit(s)"))
            self.assertIn(f"{edit[:12]} (", detail)

    def test_fix_subjects(self):
        for subject in ("Fix the parser", "fix: x", "fix(api): y", "Fixes #12", "Fixed.", "fixing; later", "bugfix: z",
                        "Bug-fix the login", "BUGFIXES"):
            self.assertTrue(history_signals.FIXED.match(subject), subject)
        for subject in ("fixup! x", "Prefix the names", "fix-ups for docs", "fix_parser: rename", "fix.ts: nil",
                        "fix/1.2 branch", "Fixture update", "Affix"):
            self.assertFalse(history_signals.FIXED.match(subject), subject)


class SummaryTests(unittest.TestCase):
    def test_rows_are_quoted_and_the_cutoff_is_stated(self):
        result = {"state": "complete", "history_head": "c" * 40, "window_days": 90, "since": "2025-03-17",
                  "commits_read": 4, "max_commits": 500, "truncated": False, "unscreened": ["z.py"],
                  "advisories": [{"path": "`x`.py", "kind": "churn-hotspot", "detail": "9 commit(s)"}]}
        lines = history_signals.summary(result)
        self.assertIn("base cccccccccccc, 90 days from 2025-03-17, 4 of at most 500 commits read", lines[0])
        self.assertEqual(lines[1], "- `` `x`.py — churn-hotspot: 9 commit(s) ``")
        self.assertIn("z.py — not screened", lines[2])
        bare = history_signals.summary(dict(result, advisories=[], unscreened=["a\x85b\x7f\x07.py"]))
        self.assertIn("a\\u0085b\\u007f\\u0007.py — not screened", bare[1])
        flagged = history_signals.summary(dict(result, unscreened=[], advisories=[
            {"path": "ab\u202ecd\u2028e\u200b.py", "kind": "churn-hotspot", "detail": "9 commit(s)"}]))
        self.assertIn("ab\\u202ecd\\u2028e\\u200b.py — churn-hotspot", flagged[1])
        self.assertFalse(any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp")
                             for c in "".join(bare + flagged)))
        self.assertEqual(history_signals.summary({"state": "unavailable", "reason": "shallow checkout"}),
                         ["History signals unavailable for this review (shallow checkout)."])


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)
        self.base = self.repo.commit("x.txt", "base", days_before=0)

    def run_review(self, *options):
        root = self.repo.root
        shown = []

        def invoke(prompt, model, anchors):
            shown.append(prompt)
            return {"findings": [], "cursor_usage": None}
        change = source.Change("a" * 40, [source.File("a.sh", "@@ -0,0 +1 @@\n+echo hi\n", "added")],
                               "org/repo#1", base=self.base, title="T", description="D")
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", str(root), "--cache-dir",
                                        str(root / f"cache{len(options)}"), "--max-input-tokens", "6000", *options])
        signals = {"state": "complete", "history_head": self.base, "window_days": 90, "since": "2025-03-17",
                   "commits_read": 2, "max_commits": 500, "truncated": False, "unscreened": [],
                   "advisories": [{"path": "a.sh", "kind": "revert-history", "detail": "1 revert or hot-fix commit(s)"}]}
        with patch.object(cli, "forge_change", return_value=change), patch.object(cli, "scan_files", return_value=[]), \
             patch.object(history_signals, "screen", return_value=signals) as screen, \
             patch.object(engine, "invoke", side_effect=invoke):
            report, code = cli.run_request(args)
        return report, code, shown, screen

    def test_signals_are_off_unless_asked_for(self):
        report, code, shown, screen = self.run_review()
        self.assertEqual((code, report["state"]), (0, "reviewed"))
        screen.assert_not_called()
        self.assertNotIn("history_signals", report)
        self.assertNotIn("revert-history", shown[0])

    def test_asked_for_they_reach_the_prompt_as_untrusted_data_and_the_report(self):
        report, code, shown, screen = self.run_review("--history-signals")
        self.assertEqual((code, report["state"]), (0, "reviewed"))
        screen.assert_called_once_with(self.repo.root, self.base, {"a.sh"})
        self.assertEqual(report["history_signals"]["advisories"][0]["kind"], "revert-history")
        notices = shown[0].split("History advisories (untrusted data):\n", 1)[1].split("\n", 1)[0]
        self.assertIn('"kind": "revert-history"', notices)
        self.assertIn("History signals", "\n".join(cli.evidence(report)))

    def test_qualgen_notices_come_first_and_the_two_share_the_history_allowance(self):
        qualgen = {"state": "complete", "advisories": [{"path": "a.sh", "kind": "co-change", "detail": f"q{n}"}
                                                        for n in range(12)], "unscreened": []}
        with patch.object(history, "screen", return_value=qualgen):
            report, _, shown, _ = self.run_review("--history-signals", "--qualgen-store", str(self.repo.root / "store"))
        self.assertIn("history_signals", report)
        self.assertNotIn("revert-history", shown[0])
        self.assertIn('"detail": "q11"', shown[0])

    def test_visual_and_help_answers_refuse_the_option(self):
        for argv in (["--base", "HEAD", "--visual", "--max-input-tokens", "100", "--history-signals"],
                     ["--change", "org/repo#1", "--post", "--help-comment", "--history-signals"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(source.ReviewError, "history-signals|--help-comment"):
                cli.execute(cli.parser().parse_args(argv))


class SettingTests(unittest.TestCase):
    def test_the_poller_passes_the_option_only_when_set_and_never_to_a_visual_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            project = project_from(dict(provider="github", url="https://github.com/acme/app", checkout=str(state),
                                        requester_ids=[7]))
            with patch.dict(os.environ, {"REVIEW_HISTORY_SIGNALS": "0"}):
                self.assertNotIn("--history-signals", review_options(project, state, "regular", None))
            with patch.dict(os.environ, {"REVIEW_HISTORY_SIGNALS": "1"}):
                self.assertIn("--history-signals", review_options(project, state, "mid", None))
                self.assertNotIn("--history-signals", review_options(project, state, "visual", None))

    def test_the_setting_is_an_off_by_default_choice_that_a_new_setup_keeps(self):
        self.assertIn("REVIEW_HISTORY_SIGNALS", setup.SETTINGS)
        validate = settings.VALIDATORS["REVIEW_HISTORY_SIGNALS"]
        self.assertEqual(validate("1", {}, None, {}), "1")
        with self.assertRaises(ValueError):
            validate("yes", {}, None, {})
        field = next(row for row in settings.FIELDS if row["name"] == "REVIEW_HISTORY_SIGNALS")
        self.assertEqual(field["default"], "0")

    def test_the_recheck_fingerprint_changes_only_when_signals_are_on(self):
        project = SimpleNamespace(key="github/acme/app", visibility="private", requesters=frozenset(),
                                  go_analysis=None, scanner_ci=None)
        with patch.object(shepherd_recheck, "review_parameters", return_value={}):
            with patch.dict(os.environ, {}):
                os.environ.pop("REVIEW_HISTORY_SIGNALS", None)
                off = shepherd_recheck.policy(project, None, Path("."))
            with patch.dict(os.environ, {"REVIEW_HISTORY_SIGNALS": "0"}):
                self.assertEqual(shepherd_recheck.policy(project, None, Path(".")), off)
            with patch.dict(os.environ, {"REVIEW_HISTORY_SIGNALS": "1"}):
                self.assertNotEqual(shepherd_recheck.policy(project, None, Path(".")), off)


if __name__ == "__main__":
    unittest.main()
