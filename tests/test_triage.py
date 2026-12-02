import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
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


def commit_from_stdin(repo, message, *options):
    """A commit whose message is read from standard input, as written: a long message never goes through argv."""
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", *options, "-F", "-"], check=True,
                   capture_output=True, input=message.encode(), env={**os.environ, **GIT_ENV})
    return git(repo, "rev-parse", "HEAD")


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


def change(number, title, body="", state="merged", merged_at="2026-11-03T00:00:00Z", base="main"):
    row = {"number": number, "title": title, "body": body, "state": state, "base": base}
    if state == "merged":
        row["mergedAt"] = merged_at
    return row


def serve(forge):
    """A stand-in for source.run_forge that answers the helper's read operations from a FakeForge."""
    def run_forge(verb, project, *, numbers=(), publication=None, review=None, receipts=None, audit_file=None,
                  timeout=45):
        assert publication is None and review is None and receipts is None and audit_file is None
        assert timeout > 0
        if verb == "issues":
            return forge.issues(list(numbers))
        assert not numbers
        if verb == "issues-updated":
            return forge.issues_updated()
        if verb == "changes-updated":
            return forge.changes_updated()
        raise AssertionError(f"review-triage asked the helper for {verb}")
    return run_forge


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
    def test_cited_commits_report_how_far_behind_and_whether_they_are_on_the_default_branch(self):
        cited = commit(self.repo, "Cited")
        commit(self.repo, "After one")
        commit(self.repo, "After two")
        git(self.repo, "checkout", "-q", "-b", "side")
        side = commit(self.repo, "Side work")
        git(self.repo, "checkout", "-q", "main")
        # A short prefix, long enough to hold a hex letter: a run of digits alone is read as a number.
        short = cited[:next(n for n in range(10, 41) if any(c in "abcdef" for c in cited[:n]))]
        body = f"Broken since commit {short}; tried {side} too."
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", body)]))
        rows = {row["commit"]: row for row in report["cited_commits"]}
        self.assertEqual(rows[short], {"commit": short, "resolved": cited, "on_default_branch": True, "behind": 2})
        self.assertFalse(rows[side]["on_default_branch"])
        # A commit off the default branch may be a squash-merged change's own commit: reported, never flagged.
        self.assertNotIn("stale", report)

    def test_a_citation_unknown_to_local_git_is_reported_but_not_flagged(self):
        # It may name another repository's commit, or an ambiguous prefix: unknown is not evidence of staleness.
        missing = "0123456789abcdef0123456789abcdef01234567"
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", f"see {missing}")]))
        self.assertEqual(report["cited_commits"], [{"commit": missing, "resolved": None, "on_default_branch": False,
                                                    "behind": None}])
        self.assertNotIn("stale", report)

    def test_hex_that_is_not_a_commit_citation_is_ignored(self):
        full = "0123456789abcdef0123456789abcdef01234567"
        body = (f"trace 4bf92f3577b3 4d6a3ce9, image sha256:{full}, word defaced, id `1234567`, "
                f"upstream https://github.com/other/lib/commit/{full}, ref {full[:39]}x")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", body)]))
        self.assertEqual(report["cited_commits"], [])

    def test_a_link_to_the_projects_own_commit_is_a_citation(self):
        git(self.repo, "checkout", "-q", "-b", "side")
        side = commit(self.repo, "Side work")
        git(self.repo, "checkout", "-q", "main")
        short = side[:next(n for n in range(10, 41) if any(c in "abcdef" for c in side[:n]))]
        for provider, link in (("github", f"{URLS['github']}/commit/{side}"),
                               ("gitlab", f"{URLS['gitlab']}/-/commit/{short}")):
            with self.subTest(forge=provider):
                report = triage.report_issue(self.project(provider), 5, FakeForge([issue(5, "Bug", f"See {link}")]))
                self.assertEqual([(row["resolved"], row["on_default_branch"]) for row in report["cited_commits"]],
                                 [(side, False)])

    def test_paths_removed_since_and_paths_never_present_are_reported(self):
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
        self.assertNotIn("stale", report)  # Evidence only in this cut.

    def test_an_issue_with_nothing_missing_is_not_stale(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Tidy", "`src/app.py`")]))
        self.assertNotIn("stale", report)
        self.assertFalse(report["delivered"])


class ConfidentialTests(TriageCase):
    def test_a_confidential_target_is_refused_without_reporting_it(self):
        forge = FakeForge([issue(3, "Secret", "hidden", confidential=True)])
        with self.assertRaisesRegex(triage.TriageError, "cannot be reported"):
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
        # A reference to it reads as unreadable, the same as any issue that could not be read.
        self.assertEqual(sweep["issues"][0]["mentions"], [{"kind": "issue", "number": 3, "state": "not shown"}])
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
                patch.object(triage, "apply_saved_setup") as setup, \
                patch.object(triage, "forge_credentials", side_effect=lambda _: contextlib.nullcontext()), \
                patch.object(triage.source, "run_forge", side_effect=serve(forge)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = triage.main(list(argv))
        # Forge credentials only: the provider's key is never loaded.
        setup.assert_called_once()
        self.assertEqual(setup.call_args.kwargs, {"sync_only": True})
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_run_makes_no_model_call_and_no_forge_write(self):
        forge = FakeForge([issue(5, "Widget", "See #9")], [change(9, "Widget work", "Closes #5")])
        commands = []
        real = subprocess.run

        def record(args, *rest, **options):
            commands.append(args)
            return real(args, *rest, **options)

        with patch("subprocess.run", side_effect=record):
            code, out, _ = self.run_main("--issue", "org/repo#5", forge=forge)
            self.assertEqual(code, 0)
            code, out, _ = self.run_main("--sweep", "org/repo", "--json", forge=forge)
            self.assertEqual(code, 0)
        # Every forge call went through the real reader to a helper read operation; nothing else ran but Git.
        self.assertTrue(forge.calls)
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


class ReferenceTests(TriageCase):
    def test_a_closing_keyword_does_not_reach_a_reference_on_another_line(self):
        for provider in self.both():
            forge = FakeForge([issue(5, "Widget")], [change(2, "Other", "Closes #4\n\n#5 is the follow-up")])
            report = triage.report_issue(self.project(provider), 5, forge)
            self.assertFalse(report["delivered"])
            self.assertEqual([row["relation"] for row in report["linked_changes"]], ["mentions"])

    def test_github_closes_only_the_first_reference_after_a_keyword(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Two", "Closes #4, #5")]))
        self.assertFalse(report["delivered"])
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Two", "Closes #4, closes #5")]))
        self.assertTrue(report["delivered"])

    def test_gitlab_closes_a_list_and_its_other_keyword_forms(self):
        for body in ("Closes #4, #5", "Closes #4 and #5", "Fixing #5", "Implements: #5", "Resolving #5"):
            with self.subTest(body=body):
                report = triage.report_issue(self.project("gitlab"), 5, FakeForge(
                    [issue(5, "Widget")], [change(2, "Work", body)]))
                self.assertTrue(report["delivered"], report["linked_changes"])

    def test_a_change_merged_into_another_branch_does_not_deliver_without_a_local_merge_commit(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Backport", "Closes #5", base="release/1")]))
        self.assertFalse(report["delivered"])
        self.assertEqual(report["linked_changes"][0]["base"], "release/1")

    def test_html_entities_and_duplicate_forms_of_one_reference(self):
        forge = FakeForge([issue(5, "Widget", "It&#39;s #9 (https://github.com/org/repo/pull/9) and "
                                              "https://github.com/org/repo/issues/9 again")],
                          [change(9, "Work", state="open")])
        mentions = triage.report_issue(self.project("github"), 5, forge)["mentions"]
        self.assertEqual(mentions, [{"kind": "change", "number": 9, "state": "open"}])

    def test_reference_parsing_stays_linear_on_hostile_bodies(self):
        project = self.project("gitlab")
        for body in ("fixes-" * 10900, "refs/" * 13000, "closes " + "#1, " * 15000, "https:" * 10000):
            with self.subTest(body=body[:12]):
                started = time.monotonic()
                triage.links(project, body)
                self.assertLess(time.monotonic() - started, 1.0)

    def test_an_old_closing_commit_still_delivers_behind_many_newer_references(self):
        closing = commit(self.repo, "Close it\n\nCloses #5")
        for n in range(triage.MAX_COMMITS + 2):
            commit(self.repo, f"Follow-up {n}\n\nRefs #5")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertTrue(report["delivered"])
        self.assertIn(f"commit {closing[:12]} on the default branch closes it", report["evidence"]["delivered"])
        self.assertEqual(len(report["commits"]), triage.MAX_COMMITS)
        # Every naming commit was checked; only the list is shortened, so nothing is incomplete.
        self.assertEqual(report["commits_total"], triage.MAX_COMMITS + 3)
        self.assertEqual(report["incomplete"], [])

    def test_a_squash_commit_is_the_oldest_with_its_suffix(self):
        squash = commit(self.repo, "Deliver the widget (#9)")
        commit(self.repo, "Fix lint after (#9)")
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Deliver", "Closes #5")]))
        self.assertEqual(report["linked_changes"][0]["merge_commit"], squash)


class RoundTwoTests(TriageCase):
    def test_a_detached_checkout_uses_origin_head_for_the_default_branch(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Work", "Closes #5")])
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "checkout", "-q", "--detach")
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["branch"], "main")
        self.assertTrue(report["delivered"])

    def test_a_detached_checkout_with_no_recorded_branch_raises_no_delivered_flag(self):
        # A managed checkout is git-sync's detached fetch of the remote HEAD: no branch and no origin/HEAD.
        merge = commit(self.repo, merge_message("github", 9))
        git(self.repo, "checkout", "-q", "--detach")
        changes = [change(9, "Work", "Closes #5"), change(10, "More", base="main")]
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")], changes))
        self.assertIsNone(report["branch"])
        self.assertNotIn("branch_inferred", report)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], merge)
        self.assertFalse(report["delivered"])
        self.assertIn("the default branch is unknown: no delivered flag is raised", report["incomplete"])

    def test_a_local_merge_commit_delivers_whatever_the_target_branch(self):
        merge = commit(self.repo, merge_message("github", 9))
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Work", "Closes #5", base="develop")]))
        self.assertTrue(report["delivered"])
        self.assertEqual(report["linked_changes"][0]["merge_commit"], merge)

    def test_gitlab_closes_an_issue_word_and_a_space_separated_list(self):
        for body in ("Closes issue #5", "Closes #4 #5", "Closes issues #4, #5"):
            with self.subTest(body=body):
                report = triage.report_issue(self.project("gitlab"), 5, FakeForge(
                    [issue(5, "Widget")], [change(2, "Work", body)]))
                self.assertTrue(report["delivered"])

    def test_a_trailer_after_a_long_commit_body_is_still_read(self):
        merge = commit(self.repo, "Merge branch 'f' into 'main'\n\n" + "x" * (triage.COMMIT_BODY + 6000) + "\n\nCloses #5\n\n"
                       "See merge request org/repo!2")
        report = triage.report_issue(self.project("gitlab"), 5, FakeForge(
            [issue(5, "Widget")], [change(2, "Work", base="other")]))
        self.assertEqual(report["linked_changes"], [])
        self.assertIn(f"commit {merge[:12]} on the default branch closes it", report["evidence"]["delivered"])
        report = triage.report_issue(self.project("gitlab"), 6, FakeForge([issue(6, "Other", "See !2")],
                                                                         [change(2, "Work")]))
        self.assertEqual(report["mentions"][0]["merge_commit"], merge)

    def test_a_bare_filename_is_not_checked_at_the_root(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "See `app.py` and `old.py`")]))
        self.assertEqual(report["paths"], [])
        self.assertEqual(report["identifiers"], [])

    def test_the_same_path_written_several_ways_is_one_row(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Bug", "`src/app.py`, `src/app.py:2` and `./src/app.py#L1`")]))
        self.assertEqual([row["path"] for row in report["paths"]], ["src/app.py"])

    def test_a_reference_missing_from_a_truncated_github_listing_is_not_called_an_issue(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget", "See #77")], changes_incomplete=True))
        self.assertEqual(report["mentions"], [{"kind": "unknown", "number": 77, "state": "not listed"}])

    def test_gitlab_issues_not_shown_look_the_same_whatever_the_reason(self):
        forge = FakeForge([issue(1, "Public", "See #2, #3 and #50"), issue(2, "Hidden", confidential=True),
                           issue(3, "Closed", state="closed")])
        with patch.object(triage, "MAX_ISSUE_READS", 2):
            sweep = triage.sweep(self.project("gitlab"), forge)
        rows = sweep["issues"][0]["mentions"]
        self.assertEqual({row["state"] for row in rows}, {"not shown"})
        # No note tied to one issue: only the run says its read budget ran out.
        self.assertEqual(sweep["issues"][0]["incomplete"], [])
        self.assertIn("the issue read budget is spent: some references and closest titles are not shown",
                      sweep["incomplete"])

    def test_a_slow_call_marks_one_issue_and_the_sweep_goes_on(self):
        forge = FakeForge([issue(n, f"Issue {n}", "since commit abc1234") for n in range(1, 4)])
        real = triage.Git.run

        def run(self, *args, **options):
            if args[0] == "rev-parse" and "--quiet" in args:
                raise triage.CallTimeout("git rev-parse timed out")
            return real(self, *args, **options)

        with patch.object(triage.Git, "run", run):
            sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual([row["number"] for row in sweep["issues"]], [1, 2, 3])
        self.assertFalse(sweep["complete"])

    def test_an_error_in_one_issue_keeps_the_others(self):
        forge = FakeForge([issue(n, f"Issue {n}") for n in range(1, 4)])
        real = triage.facts

        def facts(ctx, target, **options):
            if target["number"] == 2:
                raise triage.source.ReviewError("pr-agent-forge issues exited 1")
            return real(ctx, target, **options)

        with patch.object(triage, "facts", side_effect=facts):
            sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual([row["number"] for row in sweep["issues"]], [1, 3])
        self.assertIn("#2 could not be reported: pr-agent-forge issues exited 1", sweep["incomplete"])
        self.assertEqual((sweep["open_issues"], sweep["reported"]), (3, 2))
        self.assertIn("3 open issues, 2 reported", triage.render_sweep(sweep))

    def test_a_failed_read_batch_is_counted_once_and_not_retried(self):
        class Failing(FakeForge):
            def issues(self, numbers):
                self.calls.append(("issues", tuple(numbers)))
                raise triage.CallTimeout("the forge read issues timed out")
        forge = Failing([issue(n, f"Issue {n}") for n in range(1, 4)])
        sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual(sweep["issues"], [])
        self.assertEqual(sweep["unread"], 3)
        self.assertEqual(sum(verb == "issues" for verb, _ in forge.calls), 1)

    def test_without_saved_projects_the_command_neither_prompts_nor_writes(self):
        state = Path(self.repo).parent / "state"
        state.mkdir()
        (state / "hooks.json").write_text(json.dumps({"projects": []}))
        stderr = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != "REVIEW_PROJECTS"}
        with patch.dict(os.environ, {**env, "REVIEW_STATE_DIR": str(state)}, clear=True), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=AssertionError("prompted")), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(triage.main(["--sweep", "org/repo"]), 1)
        self.assertIn("No configured projects", stderr.getvalue())
        self.assertEqual(sorted(path.name for path in state.iterdir()), ["hooks.json"])


class RoundThreeTests(TriageCase):
    def test_a_reverted_closing_commit_or_change_does_not_deliver(self):
        closing = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f'Revert "Fix widget"\n\nThis reverts commit {closing}.')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertFalse(report["delivered"])
        self.assertEqual(report["commits"][-1]["reverted"], True)
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix", "Closes #5"),
                                                 change(10, 'Revert "Fix"', "Reverts org/repo#9")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertFalse(report["delivered"])
        self.assertTrue(report["linked_changes"][0]["reverted"])
        forge = FakeForge([issue(5, "Widget")], [change(2, "Fix", "Closes #5"),
                                                 change(3, "Revert", "This reverts merge request !2")])
        self.assertFalse(triage.report_issue(self.project("gitlab"), 5, forge)["delivered"])

    def test_a_submodule_path_exists(self):
        sub = Path(self.repo).parent / "sub"
        sub.mkdir()
        git(sub, "init", "-q", "-b", "main")
        commit(sub, "Sub")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/lib")
        git(self.repo, "commit", "-q", "-m", "Add submodule")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`vendor/lib` and `src/`")]))
        self.assertEqual([(row["path"], row["exists"]) for row in report["paths"]],
                         [("vendor/lib", True), ("src", True)])
        self.assertNotIn("stale", report)

    def test_a_ref_named_like_a_prefix_is_not_the_citation(self):
        git(self.repo, "checkout", "-q", "-b", "side")
        side = commit(self.repo, "Side")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "tag", "cafe123", side)
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "since commit cafe123")]))
        self.assertEqual(report["cited_commits"][0]["resolved"], None)

    def test_git_never_fetches_from_the_remote(self):
        env = Path(self.repo).parent
        commit(self.repo, "Content", **{"src/more.py": "def far_name():\n    pass\n"})
        clone = env / "partial"
        git(self.repo, "config", "uploadpack.allowfilter", "true")
        subprocess.run(["git", "-c", "protocol.file.allow=always", "clone", "-q", "--filter=blob:none", "--no-checkout",
                        f"file://{self.repo}", str(clone)], check=True, capture_output=True, env={**os.environ, **GIT_ENV})
        self.assertEqual(git(clone, "config", "remote.origin.partialclonefilter"), "blob:none")
        before = git(clone, "count-objects", "-v")
        project = Project("github", URLS["github"], "org/repo", clone, frozenset({1}))
        report = triage.report_issue(project, 5, FakeForge([issue(5, "Bug", "`far_name` in `src/more.py`")]))
        self.assertEqual(git(clone, "count-objects", "-v"), before)
        self.assertEqual(report["identifiers"], [{"name": "far_name", "exists": None}])

    def test_a_link_to_another_repository_inside_html_is_not_a_reference(self):
        commit(self.repo, 'Bump lib\n\n<a href="https://github.com/up/lib/issues/5">#5</a>')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertEqual(report["commits"], [])

    def test_several_commits_after_one_keyword_are_all_cited(self):
        one = commit(self.repo, "One")
        two = commit(self.repo, "Two")
        short = lambda sha: sha[:next(n for n in range(10, 41) if any(c in "abcdef" for c in sha[:n]))]
        body = f"See commits {short(one)}, {short(two)}. Pinned actions/checkout@{'a' * 40}."
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", body)]))
        self.assertEqual([row["resolved"] for row in report["cited_commits"]], [one, two])

    def test_on_github_a_failed_target_read_falls_back_to_the_listing(self):
        class Failing(FakeForge):
            def issues(self, numbers):
                raise triage.CallTimeout("the forge read issues timed out")
        report = triage.report_issue(self.project("github"), 5, Failing([issue(5, "Widget", "`src/app.py`")]))
        self.assertEqual((report["number"], report["paths"][0]["exists"]), (5, True))

    def test_a_sweep_does_not_grep_for_identifiers(self):
        forge = FakeForge([issue(5, "Widget", "`present_name`")])
        sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual(sweep["issues"][0]["identifiers"], [])

    def test_credentials_are_prepared_for_the_addressed_project_only(self):
        other = Project("github", "https://github.com/org/other", "org/other", self.repo, frozenset({1}))
        projects = {"github/github.com/org/repo": self.project("github"), "github/github.com/org/other": other}
        seen = []
        with patch.dict(os.environ, {"REVIEW_PROJECTS": "[]"}), \
                patch.object(triage, "load_config", return_value=projects), \
                patch.object(triage, "apply_saved_setup"), \
                patch.object(triage, "forge_credentials",
                             side_effect=lambda chosen: seen.append(sorted(chosen)) or contextlib.nullcontext()), \
                patch.object(triage.source, "run_forge", side_effect=serve(FakeForge([issue(5, "Widget")]))), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(triage.main(["--issue", "org/repo#5"]), 0)
        self.assertEqual(seen, [["github/github.com/org/repo"]])


class RoundFourTests(TriageCase):
    def test_a_directory_and_a_file_inside_it_both_exist(self):
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Bug", "The `src/` package; see `src/app.py`")]))
        self.assertEqual([(row["path"], row["exists"]) for row in report["paths"]], [("src", True), ("src/app.py", True)])
        self.assertNotIn("stale", report)

    def test_a_gitlab_revert_undoes_the_merge_commit_too(self):
        commit(self.repo, "Merge branch 'fix' into 'main'\n\nCloses #5\n\nSee merge request org/repo!2")
        forge = FakeForge([issue(5, "Widget")], [change(2, "Fix", "Closes #5"),
                                                 change(3, "Revert", "This reverts merge request !2")])
        self.assertFalse(triage.report_issue(self.project("gitlab"), 5, forge)["delivered"])

    def test_reverting_a_merge_undoes_the_commits_it_brought(self):
        git(self.repo, "checkout", "-q", "-b", "fix")
        commit(self.repo, "Fix crash\n\nFixes #5", **{"src/fix.py": "x\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "fix", "-m",
                        "Merge pull request #9 from org/fix"], check=True, capture_output=True,
                       env={**os.environ, **GIT_ENV})
        merge = git(self.repo, "rev-parse", "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "revert", "--no-edit", "-m", "1", merge], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                         [change(9, "Fix", "Fixes #5")]))
        self.assertFalse(report["delivered"])

    def test_a_sweep_counts_only_the_names_it_checks(self):
        body = " ".join(f"`name_{n}`" for n in range(45)) + " `src/app.py`"
        row = triage.sweep(self.project("github"), FakeForge([issue(5, "Widget", body)]))["issues"][0]
        self.assertEqual(row["incomplete"], [])
        self.assertEqual(row["paths"][0]["exists"], True)

    def test_the_budget_note_needs_a_read_that_was_refused(self):
        forge = FakeForge([issue(1, "One"), issue(2, "Two")])
        with patch.object(triage, "MAX_ISSUE_READS", 2):
            sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual(sweep["incomplete"], [])

    def test_deep_paths_count_against_the_history_cap(self):
        deep = "/".join(f"d{n}" for n in range(30))
        commit(self.repo, "Deep", **{f"t{n}/{deep}/f.txt": "x\n" for n in range(3)})
        with patch.object(triage, "MAX_TOUCHED", 40):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`gone/away.py`")]))
        self.assertEqual(report["paths"][0]["in_history"], None)


class AfterRoundFourTests(TriageCase):
    def test_a_revert_quoting_a_closing_title_does_not_deliver(self):
        fix = commit(self.repo, "Fix widget, closes #5")
        commit(self.repo, f'Revert "Fix widget, closes #5"\n\nThis reverts commit {fix}.')
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fixes #5: widget crash"),
                                                 change(10, 'Revert "Fixes #5: widget crash"', "Reverts org/repo#9")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertFalse(report["delivered"], report["evidence"])

    def test_a_branch_name_shared_with_a_tag_is_still_the_branch(self):
        git(self.repo, "tag", "main")
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Work", "Closes #5")]))
        self.assertEqual(report["branch"], "main")
        self.assertTrue(report["delivered"])


class RevisionTwoTests(TriageCase):
    def run_with(self, projects, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"REVIEW_PROJECTS": "[]"}), \
                patch.object(triage, "load_config", return_value=projects), \
                patch.object(triage, "apply_saved_setup"), \
                patch.object(triage, "forge_credentials", side_effect=lambda chosen: contextlib.nullcontext()), \
                patch.object(triage.source, "run_forge", side_effect=serve(FakeForge([issue(5, "Widget")]))), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = triage.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_slug_on_two_forge_hosts_is_refused_unless_the_host_is_named(self):
        github = self.project("github")
        mirror = Project("gitlab", "https://gitlab.example/org/repo", "org/repo", self.repo, frozenset({1}))
        projects = {github.key: github, mirror.key: mirror}
        code, _, err = self.run_with(projects, "--issue", "org/repo#5")
        self.assertEqual(code, 2)
        self.assertIn("more than one", err)
        code, out, _ = self.run_with(projects, "--issue", "github.com/org/repo#5", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["number"], 5)
        code, _, _ = self.run_with(projects, "--sweep", "gitlab.example/org/repo")
        self.assertEqual(code, 0)
        code, _, err = self.run_with(projects, "--issue", "elsewhere.example/org/repo#5")
        self.assertEqual(code, 2)

    def test_a_closing_keyword_in_code_is_not_a_closing_directive(self):
        for body in ("Docs:\n\n```\nCloses #5\n```\n", "Write `Closes #5` in the description", "~~~md\nFixes #5\n"):
            with self.subTest(body=body):
                report = triage.report_issue(self.project("github"), 5, FakeForge(
                    [issue(5, "Widget")], [change(9, "Docs", body)]))
                self.assertFalse(report["delivered"])
        commit(self.repo, "Docs\n\n```\nCloses #5\n```")
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])

    def test_a_revert_merged_into_another_branch_does_not_clear_a_fix(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix", "Closes #5"),
                                                 change(10, "Revert on release", "Reverts org/repo#9", base="release/1")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertTrue(report["delivered"])
        self.assertFalse(report["linked_changes"][0]["reverted"])

    def test_more_reverted_merges_than_the_cap_drops_the_commit_route_flag(self):
        git(self.repo, "checkout", "-q", "-b", "fix")
        commit(self.repo, "Fix crash\n\nFixes #5", **{"src/fix.py": "x\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "fix", "-m", "Merge pull request #9 from org/fix"],
                       check=True, capture_output=True, env={**os.environ, **GIT_ENV})
        merge = git(self.repo, "rev-parse", "HEAD")
        # Ordinary reverted commits whose IDs might sort ahead of the merge must not use up the cap.
        for n in range(3):
            plain = commit(self.repo, f"Plain {n}")
            commit(self.repo, f'Revert "Plain {n}"\n\nThis reverts commit {plain}.')
        subprocess.run(["git", "-C", str(self.repo), "revert", "--no-edit", "-m", "1", merge], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        with patch.object(triage, "MAX_REVERTED_MERGES", 1):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertFalse(report["delivered"])
        with patch.object(triage, "MAX_REVERTED_MERGES", 0):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertFalse(report["delivered"])
        self.assertIn("some reverted merges were not followed: no delivered flag is raised",
                      report["incomplete"])

    def test_a_path_a_merge_commit_added_counts_as_touched(self):
        git(self.repo, "checkout", "-q", "-b", "side")
        commit(self.repo, "Side", **{"src/side.py": "x\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "--no-commit", "side"], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        (Path(self.repo) / "src" / "resolved.py").write_text("y\n")
        git(self.repo, "add", "src/resolved.py")
        git(self.repo, "commit", "-q", "-m", "Merge side")
        # A second merge removes it while resolving, so no ordinary commit ever touches the path.
        git(self.repo, "checkout", "-q", "-b", "other", "HEAD~1")
        commit(self.repo, "Other", **{"src/other.py": "z\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "--no-commit", "other"], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        git(self.repo, "rm", "-q", "src/resolved.py")
        git(self.repo, "commit", "-q", "-m", "Merge other")
        self.assertNotIn("src/resolved.py", git(self.repo, "log", "--name-only", "--format=", "HEAD"))
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`src/resolved.py`")]))
        self.assertEqual(report["paths"], [{"path": "src/resolved.py", "exists": False, "in_history": True}])
        # Removed by a merge's resolution: evidence, not a stale flag.
        self.assertNotIn("stale", report)


class RevisionTwoFollowUpTests(TriageCase):
    def test_code_stripping_keeps_text_after_a_crlf_or_inline_fence(self):
        project = self.project("github")
        for body in ("Example:\r\n```\r\ncode\r\n```\r\n\r\nCloses #5\r\n", "```quick note```\n\nCloses #5\n"):
            with self.subTest(body=body):
                self.assertEqual(triage.links(project, body), {5: "closes"})

    def test_a_double_backtick_span_is_code(self):
        self.assertEqual(triage.links(self.project("github"), "Write ``Closes #5`` here"), {})

    def test_a_reverted_merge_followed_only_in_part_drops_the_commit_route_flag(self):
        git(self.repo, "checkout", "-q", "-b", "fix")
        commit(self.repo, "Fix crash\n\nFixes #5", **{"src/fix.py": "x\n"})
        commit(self.repo, "Tidy", **{"src/fix.py": "y\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "fix", "-m", "Merge pull request #9 from org/fix"],
                       check=True, capture_output=True, env={**os.environ, **GIT_ENV})
        merge = git(self.repo, "rev-parse", "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "revert", "--no-edit", "-m", "1", merge], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        with patch.object(triage, "MAX_REVERT_FOLLOW", 1):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertFalse(report["delivered"])
        self.assertIn("some reverted merges were not followed: no delivered flag is raised",
                      report["incomplete"])


class ConservativeFlagTests(TriageCase):
    def test_a_path_a_reverted_change_added_is_evidence_not_stale(self):
        added = commit(self.repo, "Add new module", **{"src/new.py": "x\n"})
        commit(self.repo, f'Revert "Add new module"\n\nThis reverts commit {added}.', **{"src/new.py": None})
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Add", "Create `src/new.py`")]))
        self.assertEqual(report["paths"], [{"path": "src/new.py", "exists": False, "in_history": True}])
        self.assertNotIn("stale", report)

    def test_a_path_only_a_merged_branch_had_is_evidence_not_stale(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        commit(self.repo, "Draft", **{"src/draft.py": "x\n"})
        commit(self.repo, "Rename", **{"src/draft.py": None, "src/final.py": "x\n"})
        git(self.repo, "checkout", "-q", "main")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-ff", "feature", "-m", "Merge feature"],
                       check=True, capture_output=True, env={**os.environ, **GIT_ENV})
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Add", "`src/draft.py`")]))
        self.assertNotIn("stale", report)

    def test_indented_code_is_code(self):
        project = self.project("github")
        self.assertEqual(triage.links(project, "Example:\n\n    Closes #5\n"), {})
        self.assertEqual(triage.links(project, "- item\n\n      ```\n      Closes #5\n      ```\n"), {})

    def test_more_reverted_merges_than_the_cap_drops_every_delivered_flag(self):
        merge = commit(self.repo, merge_message("github", 9))
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix", "Closes #5")])
        with patch.object(triage.Git, "revert_merges", lambda self: setattr(self, "revert_capped", True)):
            report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], merge)
        self.assertFalse(report["delivered"])
        self.assertIn("some reverted merges were not followed: no delivered flag is raised", report["incomplete"])


class RoundTwoRevisionTests(TriageCase):
    def test_code_spans_of_many_lengths_stay_linear(self):
        line = "".join("`" * n + "a" for n in range(1, 360))
        started = time.monotonic()
        triage.without_code(line)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(triage.without_code("a ``x`` b `y` c ``` d"), "a \x00 b \x00 c ``` d")

    def test_a_keyword_does_not_reach_a_reference_across_a_code_span(self):
        for provider in self.both():
            for body in ("Fixes `KeyError` #5", "Closes `org/repo` #5", "Closes `x`#5", "Closes #4 `and` #5"):
                with self.subTest(body=body):
                    self.assertNotEqual(triage.links(self.project(provider), body).get(5), "closes")


class EvidenceOnlyTests(TriageCase):
    def test_removed_paths_are_evidence_and_raise_no_flag(self):
        commit(self.repo, "Move it", **{"src/old.py": None, "src/moved.py": "x\n"})
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`src/old.py`")]))
        self.assertEqual(report["paths"], [{"path": "src/old.py", "exists": False, "in_history": True}])
        self.assertNotIn("stale", report)
        self.assertNotIn("stale", report["evidence"])
        line = triage.render_sweep(triage.sweep(self.project("github"), FakeForge([issue(5, "Bug", "`src/old.py`")])))
        self.assertNotIn("stale?", line)

    def test_a_reverted_closing_commit_in_the_evidence_suppresses_delivered(self):
        # A rebase merge: no merge commit or "(#9)" subject ties the change to its commit.
        fix = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f'Revert "Fix widget"\n\nThis reverts commit {fix}.')
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertFalse(report["delivered"])


class RevisionThreeTests(TriageCase):
    def test_a_commit_scan_past_its_byte_limit_notes_it_and_raises_no_delivered_flag(self):
        for n in range(5):
            commit(self.repo, f"Filler {n}\n\n" + "x" * 400)
        commit(self.repo, "Fix widget\n\nCloses #5")
        with patch.object(triage, "MAX_LOG_BYTES", 600):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                             [change(9, "Fix", "Closes #5")]))
        self.assertFalse(report["delivered"])
        self.assertIn("the commit scan stopped at its byte limit: no delivered flag is raised", report["incomplete"])

    def test_a_path_scan_past_its_byte_limit_leaves_history_unknown(self):
        commit(self.repo, "Many", **{f"src/many{n:03}.py": "x\n" for n in range(60)})
        commit(self.repo, "Drop", **{"src/old.py": None})
        with patch.object(triage, "MAX_LOG_BYTES", 200):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`src/never.py`")]))
        # The cut scan cannot rule the path out: unknown, never "never touched".
        self.assertIsNone(report["paths"][0]["in_history"])

    def test_a_later_read_that_times_out_makes_the_sweep_incomplete(self):
        class Flaky(FakeForge):
            def issues(self, numbers):
                if any(call[0] == "issues" for call in self.calls):
                    self.calls.append(("issues", tuple(numbers)))
                    raise triage.CallTimeout("the forge read issues timed out")
                return super().issues(numbers)
        forge = Flaky([issue(1, "Widget plan", "See #3"), issue(3, "Widget plan old", state="closed")])
        sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertFalse(sweep["complete"])
        self.assertIn("some issue reads failed or timed out: what they would show is missing", sweep["incomplete"])
        report = triage.report_issue(self.project("gitlab"), 1, Flaky([issue(1, "Widget plan", "See #3"),
                                                                     issue(3, "Old", state="closed")]))
        self.assertIn("some issue reads failed or timed out: what they would show is missing", report["incomplete"])

    def test_block_quoted_lines_are_not_directives(self):
        project = self.project("github")
        for body in ("> Closes #5", "> ```\n> Closes #5\n> ```", "   > > Fixes #5"):
            with self.subTest(body=body):
                self.assertEqual(triage.links(project, body), {})
        self.assertEqual(triage.links(project, "> quoted\n\nCloses #5"), {5: "closes"})

    def test_only_gits_own_revert_form_reverts_a_commit(self):
        fix = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f"Document reverting\n\nTo undo it, run git revert; it writes:\n\nThis reverts commit {fix}.")
        commit(self.repo, f"Revert \"Something\"\n\nSee below.\n\nThis reverts commit {fix}.")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertTrue(report["delivered"])
        commit(self.repo, f'Revert "Fix widget"\n\nThis reverts commit {fix}.')
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])


class RevisionThreeRoundOneTests(TriageCase):
    def test_a_gitlab_revert_committed_to_the_default_branch_clears_the_change(self):
        commit(self.repo, "Merge branch 'fix' into 'main'\n\nCloses #5\n\nSee merge request org/repo!2")
        commit(self.repo, "Revert \"Merge branch 'fix' into 'main'\"\n\nThis reverts merge request !2")
        report = triage.report_issue(self.project("gitlab"), 5, FakeForge([issue(5, "Widget")], [change(2, "Fix", "Closes #5")]))
        self.assertFalse(report["delivered"])

    def test_a_squashed_github_revert_pull_request_clears_the_change(self):
        commit(self.repo, "Fix widget (#9)\n\nCloses #5")
        commit(self.repo, 'Revert "Fix widget" (#12)\n\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                         [change(9, "Fix widget", "Closes #5")]))
        self.assertTrue(report["linked_changes"][0]["reverted"])
        self.assertFalse(report["delivered"])

    def test_a_revert_text_that_is_not_the_message_opening_clears_nothing(self):
        commit(self.repo, "Fix widget (#9)\n\nCloses #5")
        commit(self.repo, "Docs (#13)\n\nTo undo a pull request, write:\n\nReverts org/repo#9")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                         [change(9, "Fix widget", "Closes #5")]))
        self.assertTrue(report["delivered"])

    def test_a_squashed_revert_with_several_commits_and_a_trailer_is_a_revert(self):
        fix = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f'Revert "Fix widget" (#12)\n\n* Revert "Fix widget"\n\nThis reverts commit {fix}.\n\n* Tidy')
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])
        other = commit(self.repo, "Fix gadget\n\nCloses #6")
        commit(self.repo, f'Revert "Fix gadget"\n\nThis reverts commit {other}\nSigned-off-by: someone')
        self.assertFalse(triage.report_issue(self.project("github"), 6, FakeForge([issue(6, "Gadget")]))["delivered"])

    def test_a_git_that_exits_after_closing_its_output_is_not_killed(self):
        script = Path(self.repo).parent / "slowgit.py"
        script.write_text("import os, sys, time\nsys.stdout.write('ok')\nsys.stdout.flush()\nos.close(1)\ntime.sleep(0.3)\n")
        g = triage.Git(self.repo)
        real = subprocess.Popen

        def popen(command, *rest, **options):
            return real([sys.executable, str(script)], *rest, **options)

        with patch("subprocess.Popen", side_effect=popen):
            self.assertEqual(g.stream("log"), (b"ok", False))


class RevisionThreeCaptureTests(TriageCase):
    def test_a_detached_head_off_the_default_branch_does_not_borrow_its_name(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "checkout", "-q", "-b", "feature")
        commit(self.repo, "Feature work\n\nFixes #5")
        git(self.repo, "checkout", "-q", "--detach")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIsNone(report["branch"])
        self.assertFalse(report["delivered"])

    def test_a_slow_path_scan_leaves_history_unknown(self):
        real = triage.Git.stream

        def stream(self, *args, **options):
            if "--name-only" in args:
                raise triage.CallTimeout("git log timed out")
            return real(self, *args, **options)

        commit(self.repo, "Drop", **{"src/old.py": None})
        with patch.object(triage.Git, "stream", stream):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`src/old.py`")]))
        self.assertIsNone(report["paths"][0]["in_history"])
        self.assertIn("the history of some missing paths is beyond the scanned commits", report["incomplete"])

    def test_a_failed_gitlab_target_read_says_so(self):
        class Failing(FakeForge):
            def issues(self, numbers):
                raise triage.CallTimeout("the forge read issues timed out")
        with self.assertRaises(triage.TriageError) as failed:
            triage.report_issue(self.project("gitlab"), 5, Failing([issue(5, "Widget")]))
        # It says the read may have failed, but in the very words a confidential or missing issue gets: a slow read
        # (which only an existing issue can be) must not tell the two apart.
        self.assertIn("could not be read", str(failed.exception))
        with self.assertRaises(triage.TriageError) as hidden:
            triage.report_issue(self.project("gitlab"), 5, FakeForge([issue(5, "Secret", confidential=True)]))
        self.assertEqual(str(failed.exception), str(hidden.exception))

    def test_the_help_promises_no_stale_verdict(self):
        self.assertNotIn("or stale", triage.__doc__.splitlines()[0])


class DigitBoundTests(TriageCase):
    def test_a_huge_number_in_a_commit_message_does_not_crash_the_run(self):
        for provider, text in (("gitlab", "This reverts merge request !" + "9" * 5000),
                               ("github", "Reverts #" + "9" * 5000)):
            with self.subTest(forge=provider):
                commit(self.repo, f'Revert "x"\n\n{text}')
                commit(self.repo, "Merge pull request #" + "9" * 5000 + " from org/x")
                commit(self.repo, "Squash (#" + "9" * 5000 + ")")
                report = triage.report_issue(self.project(provider), 5, FakeForge([issue(5, "Widget")]))
                self.assertEqual(report["number"], 5)


class RevisionThreeFinalTests(TriageCase):
    def test_a_reverted_closing_change_keeps_delivered_off(self):
        commit(self.repo, "Fix widget\n\nCloses #5")  # rebase-merged: no merge commit, no "(#9)"
        commit(self.repo, 'Revert "Fix widget" (#12)\n\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                         [change(9, "Fix widget", "Closes #5")]))
        self.assertTrue(report["linked_changes"][0]["reverted"])
        self.assertFalse(report["delivered"])

    def test_a_squashed_revert_marks_every_commit_it_reverts(self):
        a = commit(self.repo, "Fix gadget\n\nCloses #6")
        b = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f'Revert "Fix widget" and "Fix gadget" (#12)\n\n* Revert "Fix widget"\n\n'
                          f'This reverts commit {b}.\n\n* Revert "Fix gadget"\n\nThis reverts commit {a}.')
        self.assertFalse(triage.report_issue(self.project("github"), 6, FakeForge([issue(6, "Gadget")]))["delivered"])

    def test_a_revert_pull_requests_merge_commit_does_not_close(self):
        commit(self.repo, 'Merge pull request #50 from org/revert-45-fix\n\nRevert "Fixes #7: crash"')
        self.assertFalse(triage.report_issue(self.project("github"), 7, FakeForge([issue(7, "Crash")]))["delivered"])

    def test_a_failed_path_scan_leaves_history_unknown(self):
        real = triage.Git.stream

        def stream(self, *args, **options):
            if "--name-only" in args:
                raise triage.TriageError("git log exited 128")
            return real(self, *args, **options)

        with patch.object(triage.Git, "stream", stream):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Bug", "`src/never.py`")]))
        self.assertIsNone(report["paths"][0]["in_history"])


class BranchCheckTimeoutTests(TriageCase):
    def test_a_slow_branch_check_leaves_the_branch_unknown(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "checkout", "-q", "--detach")
        real = triage.Git.run

        def run(self, *args, **options):
            if args[0] == "merge-base" and "refs/remotes/origin/HEAD" in args:
                raise triage.CallTimeout("git merge-base timed out")
            return real(self, *args, **options)

        with patch.object(triage.Git, "run", run):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIsNone(report["branch"])


class RevisionFourTests(TriageCase):
    def configured(self, provider, branch):
        return Project(provider, URLS[provider], "org/repo", self.repo, frozenset({1}), default_branch=branch)

    def test_a_configured_default_branch_names_a_managed_checkouts_branch(self):
        git(self.repo, "checkout", "-q", "--detach")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Work", "Closes #5")])
        report = triage.report_issue(self.configured("github", "main"), 5, forge)
        self.assertEqual((report["branch"], report["branch_source"]), ("main", "configuration"))
        self.assertTrue(report["delivered"])
        self.assertNotIn("the default branch is unknown: no delivered flag is raised", report["incomplete"])

    def test_the_configuration_does_not_stand_in_for_a_head_off_the_default_branch(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "checkout", "-q", "-b", "feature")
        commit(self.repo, "Feature work\n\nFixes #5")
        git(self.repo, "checkout", "-q", "--detach")
        report = triage.report_issue(self.configured("github", "main"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIsNone(report["branch"])
        self.assertFalse(report["delivered"])

    def test_the_checkouts_own_answer_wins_over_the_configuration(self):
        report = triage.report_issue(self.configured("github", "develop"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Work", "Closes #5")]))
        self.assertEqual((report["branch"], report["branch_source"]), ("main", "checkout"))
        self.assertTrue(report["delivered"])

    def test_a_revert_quoted_in_code_or_a_block_quote_clears_nothing(self):
        for body in ("Example:\n\n```\nReverts org/repo#9\n```", "> Reverts org/repo#9"):
            with self.subTest(body=body):
                forge = FakeForge([issue(5, "Widget")], [change(9, "Fix", "Closes #5"), change(13, "Docs", body)])
                report = triage.report_issue(self.project("github"), 5, forge)
                self.assertFalse(report["linked_changes"][0]["reverted"])
                self.assertTrue(report["delivered"])

    def test_a_refused_read_that_failed_marks_the_run_incomplete(self):
        class Refusing(FakeForge):
            def __init__(self, *rows, reason, **options):
                super().__init__(*rows, **options)
                self.reason = reason

            def issues(self, numbers):
                answer = super().issues(numbers)
                if any(call[0] == "issues" for call in self.calls[:-1]):
                    answer = {"items": [], "refused": [{"number": n, "reason": self.reason} for n in numbers]}
                return answer
        rows = [issue(1, "Widget plan", "See #3"), issue(3, "Widget plan old", state="closed")]
        failed = triage.sweep(self.project("gitlab"), Refusing(rows, reason="read issue failed (HTTP 429)"))
        self.assertFalse(failed["complete"])
        self.assertIn("some issue reads failed or timed out: what they would show is missing", failed["incomplete"])
        # Not found is an answer, not a failure: a confidential issue the token cannot see is not found either.
        missing = triage.sweep(self.project("gitlab"), Refusing(rows, reason="read issue failed (HTTP 404)"))
        self.assertNotIn("some issue reads failed or timed out: what they would show is missing", missing["incomplete"])
        for reason in ("read issue failed (HTTP 410)", "forge returned a mismatched or incomplete issue"):
            with self.subTest(reason=reason):
                answered = triage.sweep(self.project("gitlab"), Refusing(rows, reason=reason))
                self.assertNotIn("some issue reads failed or timed out: what they would show is missing",
                                 answered["incomplete"])

    def test_a_revert_commit_opening_is_read_from_the_message_as_written(self):
        commit(self.repo, "Fix widget (#9)\n\nCloses #5")
        commit(self.repo, 'Revert "Docs"\n\n> context\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")],
                                                                         [change(9, "Fix widget", "Closes #5")]))
        self.assertFalse(report["linked_changes"][0]["reverted"])


class RevisionFourReviewTests(TriageCase):
    def test_a_code_span_across_a_line_break_is_no_directive(self):
        self.assertEqual(triage.links(self.project("github"), "Use `x\nCloses #5` here"), {})
        self.assertEqual(triage.links(self.project("github"), "Use `x\n\nCloses #5` here"), {5: "closes"})
        # The masked text keeps its lines, so a keyword still never reaches a reference on another line.
        self.assertEqual(triage.without_code("a `b\nc` d\ne").count("\n"), 2)

    def test_a_multiline_code_span_in_a_change_description_delivers_nothing(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Docs", "Write it as `the\nCloses #5` example")])
        self.assertFalse(triage.report_issue(self.project("github"), 5, forge)["delivered"])

    def test_a_revert_in_a_multiline_code_span_clears_nothing(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix", "Closes #5"),
                                                 change(13, "Docs", "Write `x\nReverts org/repo#9` like so")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertFalse(report["linked_changes"][0]["reverted"])
        self.assertTrue(report["delivered"])

    def test_a_revert_text_quoted_as_code_does_not_make_a_change_a_revert(self):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Docs", "Closes #5\n\n```\nThis reverts commit abc\n```")])
        self.assertTrue(triage.report_issue(self.project("github"), 5, forge)["delivered"])

    def test_a_project_url_inside_another_url_is_no_reference(self):
        for provider in ("github", "gitlab"):
            url = URLS[provider] + ("/issues/5" if provider == "github" else "/-/issues/5")
            for text in (f"Closes https://example.com/?next={url}", f"Closes https://example.com/{url}",
                         f"Closes https://example.com/?a=1&b={url}"):
                with self.subTest(forge=provider, text=text):
                    self.assertEqual(triage.links(self.project(provider), text), {})
            with self.subTest(forge=provider):
                self.assertEqual(triage.links(self.project(provider), f"Closes {url}"), {5: "closes"})
                self.assertEqual(triage.links(self.project(provider), f"See [it]({url})"), {5: "mentions"})

    def test_branch_names_are_compared_whole(self):
        long = "b" * 200
        git(self.repo, "checkout", "-q", "-b", long + "x")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Work", "Closes #5", base=long + "y")])
        self.assertFalse(triage.report_issue(self.project("github"), 5, forge)["delivered"])
        same = FakeForge([issue(5, "Widget")], [change(9, "Work", "Closes #5", base=long + "x")])
        self.assertTrue(triage.report_issue(self.project("github"), 5, same)["delivered"])


class RevisionFourCaptureTests(TriageCase):
    def test_gitlab_issue_reads_come_before_the_identifier_searches(self):
        order = []

        class Logging(FakeForge):
            def issues(self, numbers):
                order.append("read")
                return super().issues(numbers)
        real = triage.Git.has_identifier

        def searched(git_self, name):
            order.append("grep")
            return real(git_self, name)
        forge = Logging([issue(5, "Widget plan", "See #3 and `present_name`"), issue(3, "Widget plan old")])
        with patch.object(triage.Git, "has_identifier", searched):
            triage.report_issue(self.project("gitlab"), 5, forge)
        self.assertIn("grep", order)
        self.assertNotIn("read", order[order.index("grep"):])

    def test_path_checks_count_towards_the_git_check_budget(self):
        with patch.object(triage, "MAX_GIT_CHECKS", 0):
            report = triage.report_issue(self.project("github"), 5,
                                         FakeForge([issue(5, "Widget", "See `src/app.py`")]))
        self.assertEqual(report["paths"], [])
        self.assertTrue(any("named paths were not checked" in note for note in report["incomplete"]))


class RevisionFourRoundTwoTests(TriageCase):
    configured = RevisionFourTests.configured

    def test_the_configuration_needs_a_ref_of_that_name_to_contain_the_checkout(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        commit(self.repo, "Feature work\n\nFixes #5")
        git(self.repo, "checkout", "-q", "--detach")
        report = triage.report_issue(self.configured("github", "main"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIsNone(report["branch"])
        self.assertFalse(report["delivered"])
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "branch", "-q", "-D", "main")
        report = triage.report_issue(self.configured("github", "main"), 5, FakeForge([issue(5, "Widget")]))
        self.assertEqual((report["branch"], report["branch_source"]), ("main", "configuration"))

    def test_a_plain_origin_head_that_misses_the_checkout_keeps_the_configuration_out(self):
        git(self.repo, "update-ref", "refs/remotes/origin/HEAD", "HEAD")
        git(self.repo, "branch", "-q", "-m", "main", "trunk")
        commit(self.repo, "Feature work\n\nFixes #5")
        git(self.repo, "checkout", "-q", "--detach")
        report = triage.report_issue(self.configured("github", "main"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIsNone(report["branch"])

    def test_more_urls_inside_other_urls_name_nothing(self):
        url = URLS["github"] + "/issues/5"
        for text in (f"Fixes https://evil.example/x_{url}", f"Fixes https://evil.example/x,{url}",
                     "Fixes https://docs.example/faq?q=#5", "Fixes https://docs.example/faq?repo=org/repo#5"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {})
        self.assertEqual(triage.links(self.project("github"), "Fixes #5, see a=b"), {5: "closes"})

    def test_a_stray_backtick_never_unmasks_a_code_span(self):
        for text in ("- Escape the ` character\n- `Fixes #5` is the syntax", "A \\` then `Closes #5` example",
                     "- a\n    b `c\n  Closes #5 `", "> The old PR said\nCloses #5"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {})
        self.assertEqual(triage.links(self.project("github"), "> quoted\n\nCloses #5"), {5: "closes"})


class RevisionFourRoundThreeTests(TriageCase):
    def test_reads_stop_after_one_times_out(self):
        class Stalling(FakeForge):
            def issues(self, numbers):
                self.calls.append(("issues", tuple(numbers)))
                raise triage.CallTimeout("the forge read issues timed out")
        forge = Stalling([issue(n, f"Widget {n}") for n in range(1, 30)])
        sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual(sum(call[0] == "issues" for call in forge.calls), 1)
        self.assertFalse(sweep["complete"])
        self.assertIn("some issue reads failed or timed out: what they would show is missing", sweep["incomplete"])


class RevisionFourRoundThreeGitLabTests(TriageCase):
    def test_prose_about_a_revert_reverts_nothing_on_gitlab(self):
        forge = FakeForge([issue(5, "Widget"), issue(9, "Other")],
                          [change(2, "Fix", "Closes #5"),
                           change(3, "Rework", "This does not revert merge request !2; it closes #9 differently")])
        report = triage.report_issue(self.project("gitlab"), 5, forge)
        self.assertFalse(report["linked_changes"][0]["reverted"])
        self.assertTrue(report["delivered"])


class RevisionFourRoundTwoCorrectnessTests(TriageCase):
    def test_a_deeper_indented_fence_line_does_not_close_the_fence(self):
        self.assertEqual(triage.links(self.project("github"), "```markdown\nExample:\n    ```\nFixes #5\n```"), {})
        self.assertEqual(triage.links(self.project("github"), "- x\n  ```\n  y\n  ```\nFixes #5"), {5: "closes"})

    def test_a_squash_commit_holding_an_internal_revert_still_closes(self):
        commit(self.repo, 'Fix login (#12)\n\n* Fix login\n\nFixes #5\n\n* Revert "debug"\n\nThis reverts commit '
               + "a" * 40 + ".")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Login")]))
        self.assertTrue(report["delivered"])

    def test_a_whitespace_line_ends_a_block_quote(self):
        self.assertEqual(triage.links(self.project("github"), "> original report\n    \nFixes #5"), {5: "closes"})

    def test_a_subject_never_joins_the_bodys_first_paragraph(self):
        commit(self.repo, "Handle ` in shell args\n\nFixes #5 when `x` is set")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Shell")]))
        self.assertTrue(report["delivered"])

    def test_the_body_cut_never_shortens_a_reference(self):
        head = "x" * (triage.COMMIT_BODY - triage.COMMIT_TAIL - 4) + " #123" + "y" * 20000
        commit(self.repo, "Big\n\n" + head)
        report = triage.report_issue(self.project("github"), 12, FakeForge([issue(12, "Other")]))
        self.assertEqual(report["commits"], [])


class RevisionFourRoundThreePerformanceTests(TriageCase):
    def test_the_body_cut_is_linear(self):
        body = b"x" * (triage.COMMIT_BODY - triage.COMMIT_TAIL - 10) + b" y" + b"z" * 20000
        started = time.monotonic()
        head = triage.without_cut_word(body[:triage.COMMIT_BODY - triage.COMMIT_TAIL], body, end=True)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(head.endswith(b" "))

    def test_a_long_subject_is_cut_without_shortening_a_reference(self):
        commit(self.repo, "x" * (triage.COMMIT_SUBJECT - 4) + " #123" + "y" * 100)
        report = triage.report_issue(self.project("github"), 12, FakeForge([issue(12, "Other")]))
        self.assertEqual(report["commits"], [])


class RevisionFourRoundThreeSafetyTests(TriageCase):
    def test_a_checkout_that_is_no_repository_never_reads_the_one_above(self):
        inner = self.repo / "empty-checkout"
        inner.mkdir()
        project = Project("github", URLS["github"], "org/repo", inner, frozenset({1}))
        with self.assertRaises(triage.TriageError):
            triage.report_issue(project, 5, FakeForge([issue(5, "Widget")]))

    def test_a_fence_closed_shallower_than_it_opened_opens_another(self):
        self.assertEqual(triage.links(self.project("github"), "- item\n\n    ```\n    x\n```\nFixes #5\n```"), {})


class RevisionFourRoundFourTests(TriageCase):
    def test_an_html_comment_holds_no_directive(self):
        for text in ("<!-- e.g. Fixes #123 -->", "<!--\nFixes #123\n-->", "<!-- never closed\nFixes #123"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {})
        self.assertEqual(triage.links(self.project("github"), "<!-- note -->\nFixes #5"), {5: "closes"})
        self.assertEqual(triage.without_code("a<!--x\ny-->b").count("\n"), 1)

    def test_a_fence_on_a_list_marker_line_is_a_fence(self):
        for text in ("- ```sh\n  fixes #5\n  ```", "1. ~~~\n   Closes #5\n   ~~~"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {})
        self.assertEqual(triage.links(self.project("github"), "- ```sh\n  x\n  ```\nFixes #5"), {5: "closes"})

    def test_a_keyword_needs_a_space_or_colon_before_its_reference(self):
        for provider in ("github", "gitlab"):
            with self.subTest(forge=provider):
                self.assertNotEqual(triage.links(self.project(provider), "fixes#5"), {5: "closes"})
                self.assertEqual(triage.links(self.project(provider), "Fixes: #5"), {5: "closes"})

    def test_a_description_at_the_helpers_bound_loses_its_cut_word(self):
        body = "x" * (triage.HELPER_TEXT - 9) + " Fixes #12"
        forge = FakeForge([issue(12, "Other")], [change(9, "Work", body)])
        report = triage.report_issue(self.project("github"), 12, forge)
        self.assertFalse(report["delivered"])


class RevisionFourFinalTests(TriageCase):
    def test_a_revert_with_an_edited_subject_still_marks_its_target(self):
        fix = commit(self.repo, "Fix crash\n\nFixes #5")
        commit(self.repo, f"Back out crash fix: broke login\n\nThis reverts commit {fix}.")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Crash")]))
        self.assertTrue(report["commits"][0]["reverted"])
        self.assertFalse(report["delivered"])


class SweepLimitTests(TriageCase):
    def test_unread_gitlab_issues_are_never_counted_as_open(self):
        forge = FakeForge([issue(1, "Public"), issue(2, "Hidden", confidential=True),
                           issue(3, "Hidden too", confidential=True)])
        with patch.object(triage, "MAX_ISSUE_READS", 1):
            sweep = triage.sweep(self.project("gitlab"), forge)
        self.assertEqual((sweep["open_issues"], sweep["skipped_confidential"], sweep["unread"]), (1, 0, 2))
        self.assertNotIn("reads", sweep)

    def test_a_confidential_and_a_missing_target_get_the_same_answer(self):
        forge = FakeForge([issue(3, "Secret", confidential=True)])
        messages = []
        for number in (3, 4):
            with self.assertRaises(triage.TriageError) as raised:
                triage.report_issue(self.project("gitlab"), number, forge)
            messages.append(str(raised.exception).replace(str(number), "N"))
        self.assertEqual(messages[0], messages[1])

    def test_running_out_of_time_returns_the_issues_reported_so_far(self):
        forge = FakeForge([issue(n, f"Issue {n}") for n in range(1, 5)])
        real = triage.facts
        calls = []

        def facts(ctx, target, **options):
            calls.append(target["number"])
            if len(calls) == 3:
                raise triage.DeadlineError("the run's time budget is spent")
            return real(ctx, target, **options)

        with patch.object(triage, "facts", side_effect=facts):
            sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual([row["number"] for row in sweep["issues"]], [1, 2])
        self.assertFalse(sweep["complete"])
        self.assertIn("2 open issues were not reported: the run's time budget is spent", sweep["incomplete"])

    def test_an_issue_with_its_own_gaps_marks_the_sweep_incomplete(self):
        body = " ".join(f"#{n}" for n in range(100, 100 + triage.MAX_MENTIONS + 5))
        forge = FakeForge([issue(5, "Widget", body)])
        sweep = triage.sweep(self.project("github"), forge)
        self.assertFalse(sweep["complete"])
        self.assertIn("[incomplete]", triage.render_sweep(sweep))

    def test_git_checks_stop_at_their_run_budget(self):
        body = " ".join(f"`name_{n}`" for n in range(30))
        with patch.object(triage, "MAX_GIT_CHECKS", 5):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget", body)]))
        checked = [row for row in report["identifiers"] if row["exists"] is not None]
        self.assertLessEqual(len(checked), 5)
        self.assertTrue(any("budget" in note for note in report["incomplete"]))



class FollowUpTests(TriageCase):
    """Findings left open when #269 merged."""

    def test_a_subject_suffix_alone_does_not_tie_a_change_merged_elsewhere(self):
        # #9 merged into release only; a later main commit cites it in its subject.
        commit(self.repo, "Port the release notes (#9)")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertFalse(report["delivered"])

    def test_a_squash_commit_that_repeats_the_title_ties_a_change_merged_elsewhere(self):
        # The release branch's squash commit reached main (release merged or the commit picked).
        squash = commit(self.repo, "Fix widget (#9)")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], squash)
        self.assertTrue(report["delivered"])

    def test_a_mention_gets_no_merge_commit_from_a_subject_suffix_alone(self):
        commit(self.repo, "Port the release notes (#9)")
        forge = FakeForge([issue(5, "Widget", "See #9")], [change(9, "Fix widget", base="release")])
        mention = triage.report_issue(self.project("github"), 5, forge)["mentions"][0]
        self.assertEqual((mention["number"], mention["merge_commit"]), (9, None))

    def test_a_revert_of_an_unlisted_change_still_marks_its_squash_commit(self):
        # Weaker evidence may still clear a flag: the change listing stopped before #9.
        commit(self.repo, "Fix widget (#9)\n\nCloses #5")
        commit(self.repo, 'Revert "Fix widget (#9)" (#12)\n\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertFalse(report["delivered"])

    def test_a_keyword_at_the_end_of_a_subject_line_does_not_reach_the_next_line(self):
        commit(self.repo, "Rework the parser that Fixes\n#5 mentioned in passing")
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Parser")]))
        self.assertEqual([row["relation"] for row in report["commits"]], ["mentions"])
        self.assertEqual(report["commits"][0]["subject"], "Rework the parser that Fixes #5 mentioned in passing")
        self.assertFalse(report["delivered"])

    def test_a_keyword_on_one_subject_line_still_closes(self):
        commit(self.repo, "Rework the parser\nFixes #5\n\nDetails")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Parser")]))["delivered"])

    def test_a_fenced_revert_line_after_a_real_revert_marks_nothing(self):
        fix = commit(self.repo, "Fix gadget\n\nCloses #6")
        other = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f"Revert \"Fix gadget\"\n\nThis reverts commit {fix}.\n\nTo undo another, git writes:\n\n"
                          f"```\nThis reverts commit {other}.\n```\n\n> This reverts commit {other}.")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])
        self.assertFalse(triage.report_issue(self.project("github"), 6, FakeForge([issue(6, "Gadget")]))["delivered"])

    def test_a_bare_revert_line_further_down_marks_nothing(self):
        fix = commit(self.repo, "Fix gadget\n\nCloses #6")
        other = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f"Revert \"Fix gadget\"\n\nThis reverts commit {fix}.\n\nNot this one:\n"
                          f"This reverts commit {other}.")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])

    def test_an_inline_html_comment_keeps_a_token_boundary(self):
        github = self.project("github")
        self.assertEqual(triage.links(github, "Closes #5<!-- note -->0"), {5: "closes"})
        self.assertEqual(triage.links(github, "Fixes<!-- note -->#5"), {5: "mentions"})
        self.assertEqual(triage.links(github, "Fixes <!-- note -->#5"), {5: "closes"})



class FollowUpLowTests(TriageCase):
    """Low findings #269's last revision left open."""

    def test_a_span_closed_by_an_escaped_looking_backtick_is_masked(self):
        # A backslash escapes nothing inside a code span: "`Fixes #5\\`" is code after a literal "\\`".
        self.assertEqual(triage.links(self.project("github"), "\\`x `Fixes #5\\`"), {})
        self.assertEqual(triage.links(self.project("github"), "\\`x\\` Fixes #5"), {5: "closes"})

    def test_spaces_then_a_tab_indent_a_code_block(self):
        self.assertEqual(triage.links(self.project("github"), "Example:\n\n  \tFixes #5"), {})

    def test_an_unclosed_inline_comment_opener_is_text(self):
        self.assertEqual(triage.links(self.project("github"), "Use a <!-- marker\nFixes #5"), {5: "closes"})
        self.assertEqual(triage.links(self.project("github"), "<!-- never closed\nFixes #5"), {})
        self.assertEqual(triage.links(self.project("github"), "Use a <!-- marker\n<!-- never closed\nFixes #5"), {})

    def test_a_heading_list_item_or_rule_ends_a_block_quote(self):
        for text in ("> quoted\n# Fixes #5", "> quoted\n- Fixes #5", "> quoted\n1. Fixes #5",
                     "> quoted\n---\nFixes #5"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {5: "closes"})
        self.assertEqual(triage.links(self.project("github"), "> quoted\nFixes #5"), {})
        self.assertEqual(triage.links(self.project("github"), "> quoted\n2. Fixes #5"), {})

    def test_git_checks_stop_after_one_times_out(self):
        g = triage.Git(self.repo)
        calls = []

        def slow():
            calls.append(1)
            raise triage.CallTimeout("git grep timed out")

        self.assertIsNone(g.check(("name", "a"), slow))
        self.assertIsNone(g.check(("name", "b"), lambda: calls.append(2) or True))
        self.assertEqual(calls, [1])

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_checkout_path_holding_the_path_separator_never_reads_the_repository_above(self):
        inner = self.repo / "a:b" / "checkout"
        inner.mkdir(parents=True)
        project = Project("github", URLS["github"], "org/repo", inner, frozenset({1}))
        with self.assertRaises(triage.TriageError):
            triage.report_issue(project, 5, FakeForge([issue(5, "Widget")]))

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_checkout_path_holding_the_path_separator_still_works(self):
        moved = self.repo.parent / "x:y" / "repo"
        moved.parent.mkdir()
        self.repo.rename(moved)
        self.repo = moved
        commit(self.repo, "Fix\n\nCloses #5")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])

    def test_the_sweep_header_cleans_the_project_slug(self):
        text = triage.render_sweep({"project": "org/re\x1b[2Jpo", "head": "a" * 40, "open_issues": 0, "reported": 0,
                                    "skipped_confidential": 0, "unread": 0, "incomplete": [], "issues": []})
        self.assertNotIn("\x1b", text)



class FollowUpRoundOneTests(TriageCase):
    def test_a_citing_commit_older_than_the_squash_does_not_hide_it(self):
        commit(self.repo, "Prepare widget backport (#9)")
        squash = commit(self.repo, "Fix widget (#9)")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], squash)
        self.assertTrue(report["delivered"])

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_bare_checkout_under_a_path_holding_the_separator_works(self):
        commit(self.repo, "Fix\n\nCloses #5")
        bare = self.repo.parent / "x:y" / "bare.git"
        bare.parent.mkdir()
        git(self.repo.parent, "clone", "-q", "--bare", str(self.repo), str(bare))
        project = Project("github", URLS["github"], "org/repo", bare, frozenset({1}))
        self.assertTrue(triage.report_issue(project, 5, FakeForge([issue(5, "Widget")]))["delivered"])

    def test_the_revert_scan_never_masks_a_body(self):
        fix = commit(self.repo, "Fix gadget\n\nCloses #6")
        commit(self.repo, f"Revert \"Fix gadget\"\n\nThis reverts commit {fix}.")
        with patch.object(triage, "without_code", wraps=triage.without_code) as masked:
            triage.Git(self.repo).load(self.project("github"))
        self.assertEqual(masked.call_count, 0)


    def test_an_unclosed_comment_after_a_list_marker_or_quote_marker_hides_the_rest(self):
        for text in ("- <!-- note never closed\n  Fixes #5", "1. <!-- x\nFixes #5", "* <!--\nFixes #5"):
            with self.subTest(text=text):
                self.assertEqual(triage.links(self.project("github"), text), {})

    def test_adjacent_comments_keep_the_space_before_them(self):
        github = self.project("github")
        self.assertEqual(triage.links(github, "Fixes <!--a--><!--b-->#5"), {5: "closes"})
        self.assertEqual(triage.links(github, "Closes #5<!--a--><!--b-->0"), {5: "closes"})
        self.assertEqual(triage.links(github, "Fixes<!--a--><!--b-->#5"), {5: "mentions"})



class FollowUpRoundTwoTests(TriageCase):
    def test_the_squash_that_repeats_the_title_wins_over_an_older_citation(self):
        commit(self.repo, "Prep docs for widget (#9)")
        squash = commit(self.repo, "Fix widget (#9)\n\nCloses #5")
        commit(self.repo, f"Revert \"Fix widget (#9)\"\n\nThis reverts commit {squash}.")
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], squash)
        self.assertTrue(report["linked_changes"][0]["reverted"])

    def test_a_timed_out_lookup_stops_only_lookups_of_its_kind(self):
        g = triage.Git(self.repo)

        def slow():
            raise triage.CallTimeout("git grep timed out")

        self.assertIsNone(g.check(("name", "a"), slow))
        self.assertIsNone(g.check(("name", "b"), lambda: True))
        self.assertTrue(g.check(("commit", "abc1234"), lambda: True))

    def test_the_commit_scan_checks_the_deadline(self):
        for n in range(120):
            commit(self.repo, f"Change {n}")
        limits = []
        real = triage.remaining

        def remaining(deadline, limit):
            limits.append(limit)
            return real(deadline, limit)

        with patch.object(triage, "remaining", remaining):
            triage.Git(self.repo, time.monotonic() + 600).load(self.project("github"))
        # Both loops over 120 commits check at 0, 50 and 100: dropping either check fails this.
        self.assertGreaterEqual(limits.count(1), 6)


    def test_later_revert_entries_count_after_unbalanced_text_or_without_bullets(self):
        a = commit(self.repo, "Fix gadget\n\nCloses #6")
        b = commit(self.repo, "Fix widget\n\nCloses #5")
        commit(self.repo, f'Revert two (#12)\n\n* Revert "Fix gadget"\n\nThis reverts commit {a}.\n\nReason: ``` broke CI'
                          f'\n\n* Revert "Fix widget"\n\nThis reverts commit {b}.')
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])
        c = commit(self.repo, "Fix gizmo\n\nCloses #7")
        d = commit(self.repo, "Fix doohickey\n\nCloses #8")
        commit(self.repo, f'Revert "Fix gizmo"\n\nThis reverts commit {c}.\n\nRevert "Fix doohickey"\n\n'
                          f'This reverts commit {d}.')
        self.assertFalse(triage.report_issue(self.project("github"), 8, FakeForge([issue(8, "Doohickey")]))["delivered"])

    def test_a_list_marker_needs_a_space_before_an_unclosed_comment(self):
        self.assertEqual(triage.links(self.project("github"), "-<!-- x\nFixes #5"), {5: "closes"})
        self.assertEqual(triage.links(self.project("github"), "1.<!-- x\nFixes #5"), {5: "closes"})
        self.assertEqual(triage.links(self.project("github"), ">  <!-- x\nFixes #5"), {})

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_checkout_without_a_repository_of_its_own_is_refused_before_git_runs(self):
        inner = self.repo / "a:b" / "checkout"
        inner.mkdir(parents=True)
        g = triage.Git(inner)
        with patch.object(triage.Git, "run", side_effect=AssertionError("git ran")):
            with self.assertRaises(triage.TriageError):
                g.load(self.project("github"))



class FollowUpRoundThreeTests(TriageCase):
    def test_splitting_a_message_of_many_lines_is_fast(self):
        # A Python step per line took several seconds for each of these; the blank runs are now skipped in C.
        for message in (b"\n" * 6000000 + b"Subject\n\nBody", b"S\n" + b" \n" * 6000000 + b"Body"):
            started = time.monotonic()
            first, body = triage.split_message(message)
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertTrue(body.endswith(b"Body"))

    def test_split_message_follows_git(self):
        self.assertEqual(triage.split_message(b"\n \nOne\nTwo \n\t\n\nBody\n\nMore"), (b"One\nTwo ", b"Body\n\nMore"))
        self.assertEqual(triage.split_message(b"Only"), (b"Only", b""))
        self.assertEqual(triage.split_message(b"Subject\n  "), (b"Subject", b""))
        # Git's blank line is spaces, tabs and carriage returns alone: a form feed keeps the paragraph going.
        self.assertEqual(triage.split_message(b"Fix (#9)\n\f\nmore"), (b"Fix (#9)\n\f\nmore", b""))

    def test_squash_candidates_keep_no_second_copy_of_a_subject(self):
        commit(self.repo, "Fix widget (#9)")
        g = triage.Git(self.repo)
        g.load(self.project("github"))
        self.assertTrue(all(isinstance(entry, int) for found in g.squashed.values() for entry in found))


    def test_adjacent_comments_decide_the_boundary_by_the_text_around_both(self):
        github = self.project("github")
        self.assertEqual(triage.links(github, "Fixes<!--a--><!--b--> #5"), {5: "closes"})
        self.assertEqual(triage.links(github, "Fixes<!--a--><!--b-->#5"), {5: "mentions"})

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_bare_looking_layout_without_refs_is_refused_before_git_runs(self):
        inner = self.repo / "a:b" / "checkout"
        (inner / "objects").mkdir(parents=True)
        (inner / "HEAD").write_text("ref: refs/heads/main\n")
        with patch.object(triage.Git, "run", side_effect=AssertionError("git ran")):
            with self.assertRaises(triage.TriageError):
                triage.Git(inner).load(self.project("github"))



class RevisionOneTests(TriageCase):
    """Findings of the deployed review of #287 at a02ea8a0."""

    def test_a_revert_of_a_change_tied_by_its_title_marks_only_its_squash(self):
        commit(self.repo, "Document widget setup (#9)\n\nCloses #5")
        squash = commit(self.repo, "Fix widget (#9)")
        commit(self.repo, f'Revert "Fix widget (#9)" (#12)\n\nReverts org/repo#9')
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual([row["reverted"] for row in report["commits"]], [False])
        self.assertTrue(report["delivered"])
        self.assertNotIn(squash, [row["sha"] for row in report["commits"]])

    def test_a_revert_of_a_change_with_a_merge_commit_marks_only_that_commit(self):
        commit(self.repo, "Document widget setup (#9)\n\nCloses #5")
        commit(self.repo, merge_message("github", 9))
        commit(self.repo, 'Revert "Merge pull request #9"\n\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")], [change(9, "Fix")]))
        self.assertTrue(report["delivered"])

    @unittest.skipUnless(os.pathsep == ":", "a file name cannot hold the path separator here")
    def test_a_checkout_whose_name_ends_in_a_space_is_accepted(self):
        moved = self.repo.parent / "x:y" / "repo "
        moved.parent.mkdir()
        self.repo.rename(moved)
        self.repo = moved
        commit(self.repo, "Fix\n\nCloses #5")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])

    def test_path_lookups_stop_after_one_times_out(self):
        calls = []

        def exists(self, paths):
            calls.append(tuple(paths))
            raise triage.CallTimeout("git ls-tree timed out")

        forge = FakeForge([issue(1, "One", "`src/a.py`"), issue(2, "Two", "`src/b.py`")])
        with patch.object(triage.Git, "exists", exists):
            sweep = triage.sweep(self.project("github"), forge)
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(row["incomplete"] for row in sweep["issues"]))


    def test_a_later_revert_entry_after_a_blank_line_holding_spaces_counts(self):
        a = commit(self.repo, "Fix gadget\n\nCloses #6")
        b = commit(self.repo, "Fix widget\n\nCloses #5")
        # Verbatim, as a tool or editor may leave it: Git's default cleanup would strip the blank line's spaces.
        git(self.repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m",
            f'Revert two (#12)\n\n* Revert "Fix gadget"\n\nThis reverts commit {a}.\n\n'
            f'* Revert "Fix widget"\r\n \t\nThis reverts commit {b}.')
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])


    def test_a_zero_padded_first_item_ends_a_block_quote(self):
        self.assertEqual(triage.links(self.project("github"), "> quoted\n01. Fixes #5"), {5: "closes"})
        self.assertEqual(triage.links(self.project("github"), "> quoted\n02. Fixes #5"), {})


    def test_a_verbatim_crlf_squashed_revert_marks_every_entry(self):
        a = commit(self.repo, "Fix gadget\n\nCloses #6")
        b = commit(self.repo, "Fix widget\n\nCloses #5")
        git(self.repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m",
            f'Revert two (#12)\r\n\r\n* Revert "Fix gadget"\r\n\r\nThis reverts commit {a}.\r\n\r\n'
            f'* Revert "Fix widget"\r\n\r\nThis reverts commit {b}.')
        self.assertFalse(triage.report_issue(self.project("github"), 6, FakeForge([issue(6, "Gadget")]))["delivered"])
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])


    def test_a_squashed_revert_quoting_a_closing_subject_closes_nothing(self):
        fix = commit(self.repo, "Fixes #5 crash")
        commit(self.repo, f'Undo crash work (#12)\n\n* Revert "Fixes #5 crash"\n\nThis reverts commit {fix}.')
        git(self.repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m",
            f'Undo again (#13)\r\n\r\n* Revert "Fixes #5 crash"\r\n\r\nThis reverts commit {fix}.')
        self.assertFalse(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Crash")]))["delivered"])



class RevisionTwoTests(TriageCase):
    """Findings of the deployed review of #287 at ae7eda65: one commit per change."""

    def test_reverting_a_later_citing_commit_leaves_the_change_active(self):
        commit(self.repo, "Custom squash title (#9)")
        docs = commit(self.repo, "Docs for widget (#9)")
        commit(self.repo, f'Revert "Docs for widget (#9)"\n\nThis reverts commit {docs}.')
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Fix widget", "Closes #5")]))
        self.assertFalse(report["linked_changes"][0]["reverted"])
        self.assertTrue(report["delivered"])

    def test_reverting_a_change_leaves_another_commit_citing_its_number_active(self):
        commit(self.repo, "Custom squash title (#9)")
        commit(self.repo, "Fix other thing (#9)\n\nCloses #6")
        commit(self.repo, 'Revert "Custom squash title (#9)" (#12)\n\nReverts org/repo#9')
        report = triage.report_issue(self.project("github"), 6, FakeForge(
            [issue(6, "Other")], [change(9, "Fix widget")]))
        self.assertEqual([row["reverted"] for row in report["commits"]], [False])
        self.assertTrue(report["delivered"])

    def test_the_subject_cap_applies_after_trailing_spaces_are_removed(self):
        git(self.repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m",
            "Rework" + " " * (triage.COMMIT_SUBJECT + 10) + "\nFixes #5\n\nBody")
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Rework")]))["delivered"])


    def test_removing_trailing_whitespace_is_linear_inside_a_line(self):
        # Through standard input: one argument this long passes Linux's per-argument limit.
        commit_from_stdin(self.repo, "a" + " " * 200000 + "b\nFixes #5")
        git = triage.Git(self.repo)
        git.load(self.project("github"))
        self.assertTrue(git.commits[0][1].startswith("a "))
        # Timed in process alone, so a slow Git start on a busy runner never fails it.
        first = b"a" + b" " * 200000 + b"b\nFixes #5"
        started = time.monotonic()
        stripped, length = triage.without_trailing_space(first, triage.COMMIT_SUBJECT)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual((stripped, length), (first, len(first)))


    def test_a_subject_ending_in_a_non_git_space_is_no_squash_candidate(self):
        commit(self.repo, "Fix widget (#9)\x0b\n\nCloses #5")
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")]))
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])


    def test_a_reverted_citing_commit_does_not_revert_a_change_merged_elsewhere(self):
        notes = commit(self.repo, "Port the release notes (#9)")
        commit(self.repo, f'Revert "Port the release notes (#9)"\n\nThis reverts commit {notes}.')
        commit(self.repo, "Fix widget on main\n\nCloses #5")
        report = triage.report_issue(self.project("github"), 5, FakeForge(
            [issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")]))
        self.assertFalse(report["linked_changes"][0]["reverted"])
        self.assertTrue(report["delivered"])


    def test_message_padding_does_not_spend_the_commit_scan_byte_limit(self):
        # Blank lines before the subject and spaces after it are dropped by Git's %s and %b, as base read them.
        commit_from_stdin(self.repo, "\n" * 2500 + "Fix widget" + " " * 2500 + "\n\nCloses #5", "--cleanup=verbatim")
        with patch.object(triage, "MAX_LOG_BYTES", 2000):
            report = triage.report_issue(self.project("github"), 5, FakeForge(
                [issue(5, "Widget")], [change(9, "Fix", "Closes #5")]))
        self.assertTrue(report["delivered"])
        self.assertFalse(any("byte limit" in note for note in report["incomplete"]))

    def test_padding_past_the_raw_read_limit_still_stops_the_commit_scan(self):
        commit_from_stdin(self.repo, "\n" * 20000 + "Fix widget\n\nCloses #5", "--cleanup=verbatim")
        with patch.object(triage, "MAX_LOG_BYTES", 2000):
            report = triage.report_issue(self.project("github"), 5, FakeForge(
                [issue(5, "Widget")], [change(9, "Fix", "Closes #5")]))
        self.assertFalse(report["delivered"])
        self.assertIn("the commit scan stopped at its byte limit: no delivered flag is raised", report["incomplete"])

    def test_a_list_item_opening_with_indented_code_holds_no_directive(self):
        project = self.project("github")
        for text in ("> quoted\n-     Fixes #5", "-     Fixes #5", "Intro\n*      Fixes #5", "1.      Fixes #5",
                     "> quoted\n- \t  Fixes #5"):
            self.assertEqual(triage.links(project, text), {}, text)
        for text in ("> quoted\n-    Fixes #5", "- Fixes #5", "1.  Fixes #5", "-\tFixes #5"):
            self.assertEqual(triage.links(project, text), {5: "closes"}, text)


    def test_a_padded_message_read_in_small_pieces_still_fits(self):
        # However Git's output is split into reads, a record waiting for its end is bounded only by the raw limit.
        commit_from_stdin(self.repo, "\n" * 2500 + "Fix widget" + " " * 2500 + "\n\nCloses #5", "--cleanup=verbatim")
        real = os.read
        with patch.object(triage, "MAX_LOG_BYTES", 2000), \
                patch.object(triage.os, "read", lambda fd, n: real(fd, min(n, 512))):
            report = triage.report_issue(self.project("github"), 5, FakeForge(
                [issue(5, "Widget")], [change(9, "Fix", "Closes #5")]))
        self.assertTrue(report["delivered"])


    def test_an_ordered_item_that_cannot_interrupt_stays_lazy_text(self):
        project = self.project("github")
        self.assertEqual(triage.links(project, "> quoted\n2.     x\nFixes #5"), {})
        self.assertEqual(triage.links(project, "Intro `x\n2.     y\nFixes #5 `"), {})
        # Paragraph text, as GitHub renders it.
        self.assertEqual(triage.links(project, "Intro\n2.     Fixes #5"), {5: "closes"})

    def test_a_record_past_its_raw_limit_stops_the_scan_however_it_is_read(self):
        commit_from_stdin(self.repo, "\n" * 2500 + "Fix widget" + " " * 2500 + "\n\nCloses #5", "--cleanup=verbatim")
        real = os.read
        for size in (512, 1 << 20):
            with self.subTest(size=size), patch.object(triage, "MAX_RECORD_BYTES", 3000, create=True), \
                    patch.object(triage.os, "read", lambda fd, n, size=size: real(fd, min(n, size))):
                report = triage.report_issue(self.project("github"), 5, FakeForge(
                    [issue(5, "Widget")], [change(9, "Fix", "Closes #5")]))
                self.assertFalse(report["delivered"])
                self.assertIn("the commit scan stopped at its byte limit: no delivered flag is raised",
                              report["incomplete"])

    def test_a_first_paragraph_of_many_padded_lines_is_cut_in_bounded_memory(self):
        import tracemalloc
        commit_from_stdin(self.repo, "ab \n" * 2000000 + "\nCloses #5", "--cleanup=verbatim")
        tracemalloc.start()
        try:
            git = triage.Git(self.repo)
            git.load(self.project("github"))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(git.commits[0][1], ("ab\n" * 2000000)[:triage.COMMIT_SUBJECT - 1])
        self.assertLess(peak, 80 << 20)


    def test_a_commit_link_keeps_no_second_copy_of_a_subject(self):
        commit(self.repo, "Fix widget\nacross two lines #5\n\nCloses #5")
        ctx = triage.Context(self.project("github"), FakeForge([issue(5, "Widget")]))
        (_, subject, _), = ctx.commit_links[5]
        self.assertIs(subject, ctx.git.commits[0][1])
        report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertEqual(report["commits"][0]["subject"], "Fix widget across two lines #5")


    def test_a_tab_indented_list_item_is_lazy_text_not_an_interruption(self):
        project = self.project("github")
        self.assertEqual(triage.links(project, "> quoted\n\t-     y\nFixes #5"), {})
        self.assertEqual(triage.links(project, "Intro `x\n\t-     y\nFixes #5 `"), {})


    def test_parsing_the_commit_scan_does_not_spend_gits_own_time_limit(self):
        for n in range(3):
            commit(self.repo, f"Change {n}")
        real = triage.split_message

        def slow(message):
            time.sleep(1.2)
            return real(message)

        # Four records parse in about 5 s, past a 3 s limit that still leaves each Git start-up ample time.
        with patch.object(triage, "GIT_SECONDS", 3), patch.object(triage, "split_message", slow):
            scan = triage.Git(self.repo)
            scan.load(self.project("github"))
        self.assertEqual(len(scan.commits), int(git(self.repo, "rev-list", "--count", "HEAD")))


    def test_parse_time_never_moves_a_wait_past_the_runs_deadline(self):
        for n in range(3):
            commit(self.repo, f"Change {n}")
        real_split, real_select = triage.split_message, triage.selectors.DefaultSelector.select
        deadline = time.monotonic() + 8
        waits = []

        def slow(message):
            time.sleep(0.5)
            return real_split(message)

        def select(selector, timeout=None):
            waits.append(time.monotonic() + timeout)
            return real_select(selector, timeout)

        with patch.object(triage, "split_message", slow), \
                patch.object(triage.selectors.DefaultSelector, "select", select):
            triage.Git(self.repo, deadline).load(self.project("github"))
        self.assertTrue(waits)
        self.assertLessEqual(max(waits), deadline + 0.05)



UNTIED = ("change #9 merged into another branch has a default-branch commit ending in its number that local Git "
          "does not show to be its squash: no merge commit is shown for it")


class FollowUpsFrom287Tests(TriageCase):
    MERGED = "2026-11-03T00:00:00Z"  # change()'s default merge time

    def dated_commit(self, message, when, **files):
        """A commit whose committer time is when, as the forge's squash commit has the merge time."""
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            git(self.repo, "add", name)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", message], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV, "GIT_COMMITTER_DATE": when})
        return git(self.repo, "rev-parse", "HEAD")

    def release_squash(self, subject="Widget fix (#9)", when=MERGED, **files):
        """A squash commit on a release branch that local Git has as origin/release; main is checked out again."""
        git(self.repo, "checkout", "-q", "-b", "release")
        squash = self.dated_commit(subject, when, **(files or {"src/widget.py": "fixed\n"}))
        git(self.repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        return squash

    def widget_report(self, base="release"):
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base=base)])
        return triage.report_issue(self.project("github"), 5, forge)

    def test_a_backported_squash_with_an_edited_subject_ties_its_change(self):
        squash = self.release_squash()
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})  # The pick then gets a parent of its own.
        git(self.repo, "cherry-pick", squash)
        pick = git(self.repo, "rev-parse", "HEAD")
        report = self.widget_report()
        self.assertEqual(report["linked_changes"][0]["merge_commit"], pick)
        self.assertTrue(report["delivered"])
        self.assertNotIn(UNTIED, report["incomplete"])

    def test_a_release_squash_merged_into_main_ties_its_change(self):
        squash = self.release_squash()
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'release'", "release")
        report = self.widget_report()
        self.assertEqual(report["linked_changes"][0]["merge_commit"], squash)
        self.assertTrue(report["delivered"])

    def test_a_citing_commit_is_no_copy_of_the_release_squash(self):
        self.release_squash()
        commit(self.repo, "Port the release notes (#9)", **{"NOTES.md": "notes\n"})
        report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertFalse(report["delivered"])

    def test_a_citing_main_commit_merged_into_release_is_not_its_squash(self):
        self.release_squash()
        commit(self.repo, "Port the release notes (#9)", **{"NOTES.md": "notes\n"})
        git(self.repo, "checkout", "-q", "release")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'main' into release", "main")
        git(self.repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertFalse(report["delivered"])

    def test_a_base_branch_name_that_is_no_plain_branch_reads_no_git(self):
        self.release_squash()
        commit(self.repo, "Widget fix (#9)", **{"src/widget.py": "fixed\n"})
        seen = []
        real_run, real_stream = triage.Git.run, triage.Git.stream

        def run(git_self, *args, **options):
            seen.append(args)
            return real_run(git_self, *args, **options)

        def stream(git_self, *args, **options):
            seen.append(args)
            return real_stream(git_self, *args, **options)

        for base in ("release..main", "-release", "release@{1}", "rel ease", "release^", "release~1", "a:b", "x.lock"):
            with self.subTest(base=base), patch.object(triage.Git, "run", run), \
                    patch.object(triage.Git, "stream", stream):
                seen.clear()
                self.assertIsNone(self.widget_report(base)["linked_changes"][0]["merge_commit"])
                self.assertFalse([args for args in seen if any(base in str(arg) for arg in args)])
        self.assertTrue(triage.branch_name("release+hotfix/über"))

    def test_the_raw_read_limit_keeps_the_same_commits_however_the_output_is_read(self):
        for n in range(20):
            commit_from_stdin(self.repo, "\n" * 300 + f"Change {n}", "--cleanup=verbatim")
        real = os.read
        counts = set()
        for size in (64, 700, 1 << 20):
            with patch.object(triage, "MAX_LOG_BYTES", 1000), \
                    patch.object(triage.os, "read", lambda fd, n, size=size: real(fd, min(n, size))):
                scan = triage.Git(self.repo)
                scan.load(self.project("github"))
            self.assertTrue(scan.log_capped)
            counts.add(len(scan.commits))
        self.assertEqual(len(counts), 1, counts)

    def test_newlines_ending_a_message_count_towards_the_scan_limit_as_base_counted(self):
        commit_from_stdin(self.repo, "Fix widget\n\nCloses #5" + "\n" * 3000, "--cleanup=verbatim")
        with patch.object(triage, "MAX_LOG_BYTES", 2000):
            report = triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))
        self.assertIn("the commit scan stopped at its byte limit: no delivered flag is raised", report["incomplete"])

    def test_a_work_trees_git_directory_under_a_path_holding_the_separator_works(self):
        moved = self.repo.parent / "x:y" / "repo"
        moved.parent.mkdir()
        self.repo.rename(moved)
        commit(moved, "Fix\n\nCloses #5")
        self.repo = moved / ".git"
        self.assertTrue(triage.report_issue(self.project("github"), 5, FakeForge([issue(5, "Widget")]))["delivered"])


    def test_a_citing_release_commit_picked_to_main_is_not_the_squash(self):
        # The release branch holds the squash, then a later changelog commit that cites #9; only that one is picked.
        self.release_squash()
        git(self.repo, "checkout", "-q", "release")
        notes = self.dated_commit("Changelog for widget (#9)", "2026-11-04T00:00:00Z", **{"NOTES.md": "widget\n"})
        git(self.repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", notes)
        report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertFalse(report["delivered"])

    def test_a_path_named_like_the_base_ref_does_not_stop_the_lookup(self):
        squash = self.release_squash()
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", squash)
        pick = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "refs/remotes/origin").mkdir(parents=True)
        (self.repo / "refs/remotes/origin/release").write_text("x\n")
        (self.repo / pick).write_text("x\n")
        self.assertEqual(self.widget_report()["linked_changes"][0]["merge_commit"], pick)

    def test_an_unchecked_base_branch_tie_is_reported(self):
        squash = self.release_squash()
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", squash)
        with patch.object(triage, "MAX_GIT_CHECKS", 0):
            report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertIn(UNTIED, report["incomplete"])


    def test_an_untied_change_merged_elsewhere_says_why_it_shows_no_merge_commit(self):
        # The release branch was deleted after its merge: local Git has no origin/release to read.
        commit(self.repo, "Widget fix (#9)", **{"src/widget.py": "fixed\n"})
        report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertIn(UNTIED, report["incomplete"])

    def test_a_change_no_report_links_costs_no_base_branch_lookup(self):
        squash = self.release_squash()
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", squash)
        forge = FakeForge([issue(5, "Widget"), issue(6, "Other")],
                          [change(9, "Fix widget", "Closes #5", base="release")])
        with patch.object(triage.Git, "base_index", side_effect=AssertionError("looked up")):
            report = triage.report_issue(self.project("github"), 6, forge)
        self.assertEqual(report["linked_changes"], [])

    def test_a_merge_time_without_an_offset_is_utc(self):
        self.assertEqual(triage.epoch("2026-11-03T00:00:00"), triage.epoch("2026-11-03T00:00:00Z"))
        self.assertIsNone(triage.epoch("not a time"))
        self.assertFalse(triage.branch_name("HEAD"))


    def test_only_the_commit_nearest_the_merge_time_stands_for_the_squash(self):
        # An earlier release commit dated into the window reaches main; the real squash, at the merge time, does not.
        git(self.repo, "checkout", "-q", "-b", "release")
        early = self.dated_commit("Prepare widget (#9)", "2026-11-03T00:08:00Z", **{"NOTES.md": "widget\n"})
        git(self.repo, "checkout", "-q", "main")
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'release'", "release")
        git(self.repo, "checkout", "-q", "release")
        self.dated_commit("Widget fix (#9)", self.MERGED, **{"src/widget.py": "fixed\n"})
        git(self.repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        report = self.widget_report()
        self.assertNotEqual(report["linked_changes"][0]["merge_commit"], early)
        self.assertFalse(report["delivered"])


    def test_a_different_binary_edit_is_no_copy_of_the_release_squash(self):
        # The same text hunk on both sides: only the binary file's content tells them apart.
        self.release_squash(**{"src/widget.py": "fixed\n", "assets/logo.png": "\x00release logo\n"})
        commit(self.repo, "Port logo (#9)", **{"src/widget.py": "fixed\n", "assets/logo.png": "\x00another logo\n"})
        self.assertIsNone(self.widget_report()["linked_changes"][0]["merge_commit"])


    def test_a_revert_of_the_change_marks_the_pick_a_report_ties(self):
        squash = self.release_squash("Widget fix (#9)\n\nFixes #5")
        commit(self.repo, "Port the release notes (#9)\n\nFixes #5", **{"NOTES.md": "notes\n"})
        cited = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "cherry-pick", squash)
        pick = git(self.repo, "rev-parse", "HEAD")
        commit(self.repo, 'Revert "Widget fix (#9)"\n\nReverts org/repo#9')
        forge = FakeForge([issue(5, "Widget")], [change(9, "Fix widget", "Closes #5", base="release")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"][0]["merge_commit"], pick)
        self.assertTrue(report["linked_changes"][0]["reverted"])
        marks = {row["sha"]: row["reverted"] for row in report["commits"]}
        self.assertEqual((marks.get(pick), marks.get(cited)), (True, False))

    def test_a_mentioned_change_left_untied_is_explained_too(self):
        commit(self.repo, "Widget fix (#9)", **{"src/widget.py": "fixed\n"})
        forge = FakeForge([issue(5, "Widget", "See #9")], [change(9, "Fix widget", "", base="release")])
        report = triage.report_issue(self.project("github"), 5, forge)
        self.assertEqual(report["linked_changes"], [])
        self.assertIn(UNTIED, report["incomplete"])


    def test_a_pick_on_other_paths_shows_no_patch(self):
        self.release_squash()
        commit(self.repo, "Port notes (#9)", **{"NOTES.md": "notes\n"})
        shown, stream = [], triage.Git.stream

        def recorded(git, *args, **kwargs):
            shown.append(args)
            return stream(git, *args, **kwargs)

        with patch.object(triage.Git, "stream", recorded):
            self.assertIsNone(self.widget_report()["linked_changes"][0]["merge_commit"])
        self.assertTrue(any("--raw" in args for args in shown))
        self.assertFalse(any("-p" in args for args in shown))

    # Revision 1 of #294: whitespace inside a changed line counts, and a stale base ref ties nothing.
    def test_whitespace_inside_a_changed_line_makes_another_patch(self):
        self.release_squash(**{"src/label.py": 'label = "a b"\n'})
        commit(self.repo, "Port label (#9)", **{"src/label.py": 'label = "ab"\n'})
        self.assertIsNone(self.widget_report()["linked_changes"][0]["merge_commit"])

    def test_a_base_ref_fetched_before_the_merge_ties_nothing(self):
        # origin/release was fetched before #9 was squashed: its newest commit is a notes commit citing #9, five
        # minutes before the merge, and that commit was picked to main.
        notes = self.release_squash("Release notes (#9)", "2026-11-02T23:55:00Z", **{"NOTES.md": "notes\n"})
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", notes)
        report = self.widget_report()
        self.assertIsNone(report["linked_changes"][0]["merge_commit"])
        self.assertIn(UNTIED, report["incomplete"])

    def test_a_base_ref_that_reaches_the_merge_time_still_ties(self):
        notes = self.release_squash("Release notes (#9)", "2026-11-02T23:55:00Z", **{"NOTES.md": "notes\n"})
        git(self.repo, "checkout", "-q", "release")
        self.dated_commit("Later release work", "2026-11-03T01:00:00Z", **{"src/later.py": "x\n"})
        git(self.repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        commit(self.repo, "Other work", **{"src/other.py": "x\n"})
        git(self.repo, "cherry-pick", notes)
        self.assertEqual(self.widget_report()["linked_changes"][0]["merge_commit"], git(self.repo, "rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
