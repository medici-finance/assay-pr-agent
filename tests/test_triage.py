import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cursor_pr import triage
from cursor_pr.config import Project

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
URLS = {"github": "https://github.com/org/repo", "gitlab": "https://gitlab.example/org/repo"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          env={**os.environ, **GIT_ENV}).stdout.decode().strip()


def commit(repo, message, **files):
    for name, text in files.items():
        path = Path(repo) / name
        if text is None:
            git(repo, "rm", "-q", name)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", name)
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def merge_message(provider, number):
    if provider == "github":
        return f"Merge pull request #{number} from org/branch\n\nDeliver it"
    return f"Merge branch 'feature' into 'main'\n\nDeliver it\n\nSee merge request org/repo!{number}"


def issue(number, title, body="", state="open", confidential=False):
    return {"number": number, "title": title, "body": body, "state": state, "confidential": confidential}


def change(number, title, body="", state="merged", merged_at="2026-11-03T00:00:00Z"):
    row = {"number": number, "title": title, "body": body, "state": state}
    if state == "merged":
        row["mergedAt"] = merged_at
    return row


class FakeForge:
    """Stubbed forge responses: what the helper's read operations return. Records every call."""

    def __init__(self, issues=(), changes=(), *, issues_incomplete=False, changes_incomplete=False, listed_extra=()):
        self.by_number = {row["number"]: row for row in issues}
        self.changes = list(changes)
        self.issues_incomplete, self.changes_incomplete = issues_incomplete, changes_incomplete
        self.listed_extra = list(listed_extra)
        self.calls = []

    def issues(self, numbers):
        self.calls.append(("issues", tuple(numbers)))
        items = [dict(self.by_number[n]) for n in numbers if n in self.by_number]
        refused = [{"number": n, "reason": "not an issue"} for n in numbers if n not in self.by_number]
        return {"items": items, "refused": refused}

    def issues_updated(self):
        self.calls.append(("issues-updated", ()))
        records = [{k: v for k, v in row.items() if k != "confidential"} for row in self.by_number.values()]
        return {"records": records + self.listed_extra, "incomplete": self.issues_incomplete,
                **({"limitReason": "page-limit"} if self.issues_incomplete else {})}

    def changes_updated(self):
        self.calls.append(("changes-updated", ()))
        return {"records": list(self.changes), "incomplete": self.changes_incomplete,
                **({"limitReason": "byte-limit"} if self.changes_incomplete else {})}


class TriageCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.root = commit(self.repo, "Initial", **{"src/app.py": "def present_name():\n    pass\n", "src/old.py": "x\n"})

    def project(self, provider):
        return Project(provider, URLS[provider], "org/repo", self.repo, frozenset({1}))

    def both(self):
        for provider in ("github", "gitlab"):
            with self.subTest(forge=provider):
                yield provider


class DeliveredTests(TriageCase):
    def test_issue_closed_by_a_merged_change_looks_delivered_with_its_local_merge_commit(self):
        for provider in self.both():
            merge = commit(self.repo, merge_message(provider, 9 if provider == "github" else 2))
            number = 9 if provider == "github" else 2
            forge = FakeForge([issue(5, "Add a widget")], [change(number, "Deliver the widget", "Closes #5")])
            report = triage.report_issue(self.project(provider), 5, forge)
            self.assertTrue(report["delivered"], report)
            linked = report["linked_changes"]
            self.assertEqual([(row["number"], row["relation"], row["merge_commit"]) for row in linked],
                             [(number, "closes", merge)])
            self.assertIn("closes", " ".join(report["evidence"]["delivered"]))

    def test_a_reference_without_a_closing_keyword_is_reported_but_not_delivered(self):
        forge = FakeForge([issue(5, "Add a widget")], [change(9, "Part one", "Addresses part of #5"),
                                                        change(10, "Open work", "Closes #5", state="open")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertFalse(report["delivered"])
        self.assertEqual([(row["number"], row["relation"]) for row in report["linked_changes"]], [(9, "refers")])

    def test_mentioned_changes_and_issues_report_their_state_and_merge_commit(self):
        merge = commit(self.repo, merge_message("github", 9))
        forge = FakeForge([issue(5, "Add a widget", "Needs #9 and #6, and other/repo#7 elsewhere"),
                           issue(6, "Prerequisite", state="closed")], [change(9, "Groundwork")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["mentions"], [
            {"kind": "issue", "number": 6, "state": "closed"},
            {"kind": "change", "number": 9, "state": "merged", "merge_commit": merge},
        ])

    def test_a_merged_change_with_no_local_merge_commit_says_so(self):
        forge = FakeForge([issue(5, "Widget", "See #9")], [change(9, "Squashed elsewhere")])
        mention = triage.report_issue(self.project("github"), 5, forge)["mentions"][0]
        self.assertEqual((mention["state"], mention["merge_commit"]), ("merged", None))

    def test_commits_on_the_default_branch_that_name_the_issue(self):
        for provider in self.both():
            named = commit(self.repo, "Fix the widget\n\nRefs #5")
            unrelated = commit(self.repo, "Unrelated #50")
            report = triage.report_issue(self.project(provider), 5, FakeForge([issue(5, "Widget")]))
            shas = [row["sha"] for row in report["commits"]]
            self.assertIn(named, shas)
            self.assertNotIn(unrelated, shas)
            self.assertFalse(report["delivered"])


class StaleTests(TriageCase):
    def test_cited_commits_report_how_far_behind_and_off_branch_citations_flag_stale(self):
        cited = commit(self.repo, "Cited")
        commit(self.repo, "After one")
        commit(self.repo, "After two")
        git(self.repo, "checkout", "-q", "-b", "side")
        side = commit(self.repo, "Side work")
        git(self.repo, "checkout", "-q", "main")
        # A short prefix, long enough to hold a hex letter: a run of digits alone is read as a number.
        short = cited[:next(n for n in range(10, 41) if any(c in "abcdef" for c in cited[:n]))]
        body = f"Broken since {short}; tried {side} too."
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", body)]))
        rows = {row["commit"]: row for row in report["cited_commits"]}
        self.assertEqual(rows[short], {"commit": short, "resolved": cited, "on_default_branch": True, "behind": 2})
        self.assertFalse(rows[side]["on_default_branch"])
        self.assertTrue(report["stale"])
        self.assertTrue(any(side[:12] in line for line in report["evidence"]["stale"]))

    def test_a_citation_unknown_to_local_git_flags_stale(self):
        missing = "0123456789abcdef0123456789abcdef01234567"
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", f"see {missing}")]))
        self.assertEqual(report["cited_commits"], [{"commit": missing, "resolved": None, "on_default_branch": False,
                                                    "behind": None}])
        self.assertTrue(report["stale"])

    def test_paths_removed_since_flag_stale_and_paths_never_present_do_not(self):
        commit(self.repo, "Remove old", **{"src/old.py": None})
        body = "Touches `src/old.py`, `src/app.py`, `src/planned.py` and `present_name` but not `absent_name`."
        report = triage.report_issue(self.project("gitlab"), 5, FakeForge([issue(5, "Refactor", body)]))
        self.assertEqual(report["paths"], [
            {"path": "src/old.py", "exists": False, "in_history": True},
            {"path": "src/app.py", "exists": True, "in_history": True},
            {"path": "src/planned.py", "exists": False, "in_history": False},
        ])
        self.assertEqual(report["identifiers"], [{"name": "present_name", "exists": True},
                                                 {"name": "absent_name", "exists": False}])
        self.assertTrue(report["stale"])
        self.assertEqual(report["evidence"]["stale"], ["src/old.py existed in history but not at the default branch"])

    def test_an_issue_with_nothing_missing_is_not_stale(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Tidy", "`src/app.py`")]))
        self.assertFalse(report["stale"])
        self.assertFalse(report["delivered"])


class ConfidentialTests(TriageCase):
    def test_a_confidential_target_is_refused_without_reporting_it(self):
        forge = FakeForge([issue(3, "Secret", "hidden", confidential=True)])
        with self.assertRaisesRegex(triage.TriageError, "confidential"):
            triage.report_issue(self.project("gitlab"), 3, forge)

    def test_confidential_issues_are_skipped_counted_and_never_candidates_or_mentions(self):
        forge = FakeForge([issue(3, "Widget secret plan", "hidden", confidential=True),
                           issue(4, "Widget public plan", "Related to #3"),
                           issue(8, "Widget closed plan", state="closed", confidential=True)])
        sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual(sweep["skipped_confidential"], 1)
        self.assertEqual([row["number"] for row in sweep["issues"]], [4])
        text = json.dumps(sweep)
        self.assertNotIn("secret", text)
        self.assertNotIn("closed plan", text)
        self.assertEqual(sweep["issues"][0]["mentions"], [])
        self.assertEqual(sweep["issues"][0]["candidates"], [])


class ListingTests(TriageCase):
    def test_pull_requests_are_never_counted_as_issues(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Widget change", state="open")],
                          listed_extra=[{"number": 9, "title": "Widget change", "body": "", "state": "open"}])
        sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual([row["number"] for row in sweep["issues"]], [5])
        self.assertEqual(sweep["open_issues"], 1)

    def test_an_incomplete_listing_is_reported_and_absence_is_not_claimed(self):
        for provider in self.both():
            forge = FakeForge([issue(5, "Widget")], changes_incomplete=True)
            report = triage.report_issue(self.project(provider), 5, forge)
            self.assertEqual(report["incomplete"], ["change listing stopped early (byte-limit)"])
            self.assertFalse(report["delivered"])
            sweep = triage.sweep(self.project(provider), FakeForge([issue(5, "Widget")], issues_incomplete=True))
            self.assertFalse(sweep["complete"])
            self.assertIn("issue listing stopped early (page-limit)", sweep["incomplete"])

    def test_candidates_are_the_closest_titles_and_exclude_the_issue_itself(self):
        rows = [issue(n, f"Widget colour setting number{n}") for n in range(10, 20)]
        forge = FakeForge([issue(5, "Widget colour setting"), *rows, issue(30, "Unrelated database migration")],
                          [change(40, "Widget colour setting", state="closed")])
        candidates = triage.report_issue(self.project("github"), 5, forge)["candidates"]
        self.assertEqual(len(candidates), 8)
        numbers = [row["number"] for row in candidates]
        self.assertNotIn(5, numbers)
        self.assertNotIn(30, numbers)
        self.assertEqual(numbers[0], 40)
        self.assertEqual(set(candidates[0]), {"kind", "number", "state", "title", "score"})


class BudgetTests(TriageCase):
    def test_the_sweep_stops_reading_at_the_budget_and_reports_what_it_left(self):
        forge = FakeForge([issue(n, f"Issue {n}") for n in range(1, 8)])
        with patch.object(triage, "MAX_ISSUE_READS", 3):
            sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual(len(sweep["issues"]), 3)
        self.assertEqual(sweep["unread"], 4)
        self.assertFalse(sweep["complete"])
        read = sum(len(numbers) for verb, numbers in forge.calls if verb == "issues")
        self.assertLessEqual(read, 3)

    def test_the_github_sweep_reads_no_single_issues(self):
        forge = FakeForge([issue(n, f"Issue {n}") for n in range(1, 8)])
        triage.sweep(self.project("github"), forge)
        self.assertEqual([verb for verb, _ in forge.calls], ["issues-updated", "changes-updated"])


class CommandTests(TriageCase):
    def run_main(self, *argv, forge):
        projects = {"github/github.com/org/repo": self.project("github")}
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"REVIEW_PROJECTS": "[]"}), \
                patch.object(triage, "load_config", return_value=projects), \
                patch.object(triage, "apply_saved_setup"), \
                patch.object(triage, "forge_credentials", side_effect=lambda _: contextlib.nullcontext()), \
                patch.object(triage, "Forge", return_value=forge), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = triage.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_run_makes_no_model_call_and_no_forge_write(self):
        forge = FakeForge([issue(5, "Widget", "See #9")], [change(9, "Widget work", "Closes #5")])
        commands = []
        real = subprocess.run

        def record(args, *rest, **options):
            commands.append(args)
            return real(args, *rest, **options)

        with patch("subprocess.run", side_effect=record), patch.object(triage.source, "run_forge") as forge_call:
            code, out, _ = self.run_main("--issue", "org/repo#5", forge=forge)
            self.assertEqual(code, 0)
            code, out, _ = self.run_main("--sweep", "org/repo", "--json", forge=forge)
            self.assertEqual(code, 0)
        forge_call.assert_not_called()
        self.assertTrue(commands)
        self.assertEqual({Path(args[0]).name for args in commands}, {"git"})
        self.assertLessEqual({verb for verb, _ in forge.calls}, set(triage.READ_VERBS))

    def test_the_forge_reader_uses_only_read_operations(self):
        project = self.project("github")
        with patch.object(triage.source, "run_forge", return_value={"items": [], "refused": [],
                                                                     "records": [], "incomplete": False}) as call:
            reader = triage.Forge(project, deadline=None)
            reader.issues([5])
            reader.issues_updated()
            reader.changes_updated()
        self.assertEqual([c.args[0] for c in call.call_args_list], ["issues", "issues-updated", "changes-updated"])
        self.assertEqual(set(triage.READ_VERBS), {"issues", "issues-updated", "changes-updated"})

    def test_sweep_prints_one_line_per_issue_with_flags_and_a_json_form(self):
        forge = FakeForge([issue(5, "Widget"), issue(6, "Gadget\x1b[31m")], [change(9, "Widget work", "Fixes #5")])
        code, out, _ = self.run_main("--sweep", "org/repo", forge=forge)
        self.assertEqual(code, 0)
        lines = [line for line in out.splitlines() if line.startswith("#")]
        self.assertEqual(len(lines), 2)
        self.assertIn("delivered?", next(line for line in lines if line.startswith("#5 ")))
        self.assertNotIn("\x1b", out)
        code, out, _ = self.run_main("--sweep", "org/repo", "--json", forge=forge)
        data = json.loads(out)
        self.assertEqual({row["number"] for row in data["issues"]}, {5, 6})

    def test_an_issue_report_in_text_names_its_evidence(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Widget work", "Closes #5")])
        code, out, _ = self.run_main("--issue", "org/repo#5", forge=forge)
        self.assertEqual(code, 0)
        self.assertIn("delivered?", out)
        self.assertIn("#9", out)

    def test_an_address_outside_the_configured_projects_is_refused(self):
        for argv in (("--issue", "other/repo#5"), ("--issue", "org/repo#x"), ("--sweep", "other/repo")):
            with self.subTest(argv=argv):
                code, _, err = self.run_main(*argv, forge=FakeForge())
                self.assertEqual(code, 2)
                self.assertIn("configured", err)

    def test_a_forge_failure_exits_one_with_the_reason(self):
        class Failing(FakeForge):
            def issues_updated(self):
                raise triage.source.ReviewError("pr-agent-forge issues-updated exited 1: rate limited")
        code, _, err = self.run_main("--sweep", "org/repo", forge=Failing())
        self.assertEqual(code, 1)
        self.assertIn("rate limited", err)


if __name__ == "__main__":
    unittest.main()
