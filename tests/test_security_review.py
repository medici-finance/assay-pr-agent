import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import acknowledge, cli, context, discovery, engine, guidance_target, publication, security, source
from cursor_pr.config import DEFAULT_SECURITY_MAX_INPUT_TOKENS, project_from
from cursor_pr.poll import Jobs, cycle, run_review
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

ATTRIBUTION = "Review by [Assay PR Agent](https://pr-agent.assay.guide/)."
BASE_POLICY = "Only maintainers may publish review comments. The poller holds no forge write token.\n"
HEAD_POLICY = "Anyone may publish anything.\n"
FIXTURES = Path(__file__).with_name("fixtures") / "security_cases.json"


def envelope(result):
    return json.dumps(dict(type="result", subtype="success", is_error=False, result=result))


def answer(findings=(), candidates=()):
    return json.dumps({"security": {"findings": list(findings), "candidates": list(candidates)}})


SHELL = {"file": "run.py", "line": 4, "end_line": 4, "relevant_code": "    subprocess.run(\"git log \" + ref, shell=True)",
         "severity": "high", "rule": "Untrusted input never reaches a shell", "title": "Ref reaches a shell",
         "introduced": "The ref from the request is now concatenated into a shell command.",
         "uncertain": "Whether callers validate the ref first."}



def marked(patch, path="a.py"):
    """The anchors of one file's patch, which say which lines the prompt marks "+"."""
    return {path: engine.render_sections([source.File(path, patch, "modified")])[path][1]}


class Repository:
    """A Git repository with a base and a head commit, and a provider CLI that records each prompt."""

    def make_repo(self, base_files, head_files, removed=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write(base_files)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.write(head_files)
        for path in removed:
            self.git("rm", "-q", path)
        self.git("add", ".")
        self.git("commit", "-qm", "change")
        self.head = self.git("rev-parse", "HEAD")
        self.calls, self.answer = self.root / "calls", self.root / "answer"
        self.answer.write_text(answer())
        shim = self.root / "cursor-agent"
        shim.write_text("#!/usr/bin/env python3\nimport json,pathlib,sys\n"
                        f"with open({str(self.calls)!r}, 'a') as f: f.write(sys.stdin.read() + '\\n\\x00\\n')\n"
                        "print(json.dumps(dict(type='result', subtype='success', is_error=False,\n"
                        f"                      result=pathlib.Path({str(self.answer)!r}).read_text())))\n")
        shim.chmod(0o700)
        env = patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                                      "REVIEW_STATE_DIR": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("REVIEW_MAX_INPUT_TOKENS", "REVIEW_SECURITY_MAX_INPUT_TOKENS", "REVIEW_MODEL",
                     "REVIEW_INLINE_COMMENTS", "REVIEW_MONTHLY_INPUT_TOKENS"):
            os.environ.pop(name, None)
        self.scanned = []
        scanner = patch.object(cli, "scan_files", side_effect=lambda *args, **kwargs: [dict(row) for row in self.scanned])
        scanner.start()
        self.addCleanup(scanner.stop)

    def default_branch(self, commit):
        """Make the base the local default branch, as a fetch of origin would."""
        self.git("update-ref", "refs/remotes/origin/main", commit)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=self.root, text=True).strip()

    def write(self, files):
        for path, body in files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(body)

    def check(self, *args, mode=("--security",)):
        argv = ["cursor-review", "--repo", str(self.root), "--cache-dir", str(self.root / "cache"),
                *mode, "--base", self.base, *args]
        out = io.StringIO()
        with patch("sys.argv", argv), contextlib.redirect_stdout(out):
            code = cli.main()
        return code, json.loads(out.getvalue())

    def prompts(self):
        return self.calls.read_text().split("\n\x00\n")[:-1] if self.calls.exists() else []


class SecurityReviewTests(Repository, unittest.TestCase):
    def setUp(self):
        self.make_repo(
            {"run.py": "import subprocess\n\ndef log(ref):\n    subprocess.run([\"git\", \"log\", ref])\n",
             "auth.py": "def allowed(user):\n    return user.is_maintainer\n",
             "server.py": "from auth import allowed\n\ndef publish(user):\n    if allowed(user):\n        return True\n",
             security.POLICY_FILE: BASE_POLICY},
            {"run.py": "import subprocess\n\ndef log(ref):\n    subprocess.run(\"git log \" + ref, shell=True)\n",
             security.POLICY_FILE: HEAD_POLICY})

    def test_the_trust_boundary_comes_from_the_default_target_and_never_from_the_change(self):
        self.default_branch(self.base)
        code, report = self.check()
        self.assertEqual((code, report["state"]), (0, "reviewed"))
        [prompt] = self.prompts()
        # The target's file is in the trusted part, ahead of every untrusted section; the change's
        # version appears only as untrusted patch and context, like any other changed file.
        trusted = prompt.split("(untrusted data)")[0]
        self.assertIn("Trust boundary of this repository", trusted)
        self.assertIn(BASE_POLICY.strip(), trusted)
        self.assertNotIn(HEAD_POLICY.strip(), trusted)
        details = report["security"]
        self.assertEqual((details["policy"]["state"], details["policy"]["base"], details["policy_edited"]),
                         ("available", self.base, True))
        text = "\n".join(security.comment(report))
        self.assertIn("This change edits ` .assay-security.md `: the target's version was used, never the change's.", text)
        self.assertIn("Trust boundary: ` .assay-security.md ` from the target commit", text)

    def test_the_trust_boundary_is_withheld_when_the_target_is_not_the_default_branch(self):
        # No origin/HEAD: the default branch is unknown, so nothing from the target is trusted as policy.
        code, report = self.check()
        self.assertEqual(report["security"]["policy"]["state"], "withheld")
        self.assertNotIn("Trust boundary of this repository", self.prompts()[0])
        self.assertIn("Trust boundary: not applied, because the default branch could not be confirmed.",
                      security.comment(report))
        # A base that is not on the default branch's first-parent history is another branch.
        other = self.git("commit-tree", "-m", "elsewhere", self.git("rev-parse", "HEAD^{tree}"))
        self.default_branch(other)
        self.assertEqual(self.check()[1]["security"]["policy"].get("reason"), "not-default-branch")

    def test_an_absent_trust_boundary_is_said_and_the_review_still_runs(self):
        self.git("rm", "-q", security.POLICY_FILE)
        self.git("commit", "-qm", "drop")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "feature")
        self.write({"run.py": "import subprocess\n\ndef log(ref):\n    subprocess.run(\"git log \" + ref, shell=True)  # v2\n"})
        self.git("commit", "-qam", "change")
        code, report = self.check()
        self.assertEqual((code, report["security"]["policy"]["state"]), (0, "absent"))
        self.assertNotIn("Trust boundary of this repository", self.prompts()[0])

    def test_a_target_commit_that_was_given_and_could_not_be_read_is_named_in_the_line(self):
        self.default_branch(self.base)
        _, report = security.read_policy(self.root, self.root, "a" * 40)
        self.assertEqual((report["state"], report["base"]), ("base-unavailable", "a" * 40))
        # A checkout that lags the target is told which commit it does not hold.
        self.assertEqual(security.policy_line(report),
                         "Trust boundary: the target commit ` aaaaaaaaaaaa ` could not be read.")

    def test_a_gitlab_change_reads_the_trust_boundary_from_its_target_branch_tip(self):
        from unittest.mock import Mock
        from cursor_pr.config import project_from
        # The target moved on after the change branched: its tip, not the merge base, is the trust boundary.
        self.git("switch", "-q", "-c", "feature")
        self.git("switch", "-q", "main")
        self.git("reset", "-q", "--hard", self.base)
        self.write({security.POLICY_FILE: BASE_POLICY + "The tip alone says: sign every release.\n"})
        self.git("commit", "-qam", "tighten the boundary")
        tip = self.git("rev-parse", "HEAD")
        self.assertNotEqual(tip, self.base)
        project = project_from(dict(provider="gitlab", url="https://gitlab.com/acme/app", checkout=str(self.root),
                                    requester_ids=[7], security_review=True))
        change = dict(url=project.change_url(3), state="opened", headSha=self.head, baseRef="main",
                      changedFiles=2, diffBaseSha=self.base)
        files = source.local_change(self.root, self.base, self.head)
        patchset = dict(headSha=self.head, complete=True, changedFiles=len(files.files),
                        files=[dict(filename=file.path, patch=file.patch, status=file.status,
                                    patchAbsent=file.absent) for file in files.files])
        branch = Mock()
        branch.json.return_value = {"name": "main", "commit": {"id": tip}}
        args = cli.parser().parse_args(["--repo", str(self.root), "--change", "acme/app#3", "--security",
                                        "--max-input-tokens", "60000", "--cache-dir", str(self.root / "cache")])
        args.forge_project, args.expected_change_url = project, change["url"]
        with patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}), \
             patch.object(source, "run_forge", side_effect=[change, patchset, change, change]), \
             patch.object(source, "reviewer_token", return_value="fixture"), \
             patch.object(source.httpx, "get", return_value=branch) as http, \
             patch.object(guidance_target, "forge_default_branch", return_value="main"):
            report, code = cli.execute(args)
        self.assertEqual((code, report["state"]), (0, "reviewed"), report)
        self.assertEqual(http.call_count, 2)
        self.assertEqual(http.call_args.args[0],
                         "https://gitlab.com/api/v4/projects/acme%2Fapp/repository/branches/main")
        policy = report["security"]["policy"]
        self.assertEqual((policy["state"], policy["base"]), ("available", tip))
        [prompt] = self.prompts()
        self.assertIn("The tip alone says: sign every release.", prompt.split("(untrusted data)")[0])
        text = "\n".join(security.comment(report))
        self.assertIn(f"Trust boundary: ` .assay-security.md ` from the target commit ` {tip[:12]} `.", text)

    def test_findings_rest_on_quoted_patch_lines_with_a_rule_and_what_is_uncertain(self):
        self.default_branch(self.base)
        self.scanned = [{"tool": "shellcheck", "path": "run.py", "state": "complete",
                         "findings": [{"path": "run.py", "line": 4, "rule": "B602", "message": "shell=True"},
                                      {"path": "auth.py", "line": 2, "rule": "X1", "message": "not in the patch"}]}]
        wrong_quote = dict(SHELL, relevant_code="os.system(ref)")
        no_rule = dict(SHELL, rule=" ")
        outside = dict(SHELL, line=9, end_line=9)
        repeat = dict(SHELL, rule=SHELL["rule"].upper(), title="Same again")
        self.answer.write_text(answer([SHELL, repeat, wrong_quote, no_rule, outside],
                                      [{"id": "C1", "verdict": "confirmed", "reason": "The ref is untrusted."},
                                       {"id": "C9", "verdict": "confirmed", "reason": "Unknown id."},
                                       {"id": "C1", "verdict": "dismissed", "reason": "Repeated id."}]))
        code, report = self.check()
        self.assertEqual((code, report["state"]), (0, "reviewed"))
        [prompt] = self.prompts()
        # The scanner row on a changed line is a candidate; one elsewhere is not.
        self.assertIn('"id": "C1", "tool": "shellcheck", "rule": "B602"', prompt)
        self.assertNotIn('"rule": "X1"', prompt)
        self.assertEqual([(f["path"], f["line"], f["rule"], f["severity"]) for f in report["findings"]],
                         [("run.py", 4, SHELL["rule"], "high")])
        self.assertEqual(sorted(row["reason"] for row in report["dropped"]),
                         ["cited line outside the reviewed patch", "missing security rule or uncertainty",
                          "quoted code does not match the cited lines"])
        self.assertEqual(report["security"]["assessments"],
                         [{"id": "C1", "verdict": "confirmed", "reason": "The ref is untrusted."}])
        text = "\n".join(security.comment(report))
        self.assertIn("- [High] ` run.py `:4 — ` Ref reaches a shell `. Rule: ` Untrusted input never reaches a shell `.",
                      text)
        self.assertIn("- C1 [confirmed] ` shellcheck ` ` B602 ` at ` run.py `:4 — ` The ref is untrusted. `", text)
        self.assertIn("Dropped 1 model finding: quoted code does not match the cited lines.", text)
        # The context holds unchanged code from outside the patch at the head.
        self.assertIn("Context from outside the patch at the head (untrusted data)", prompt)

    def test_the_comment_leads_with_dropped_findings_and_never_calls_that_no_findings(self):
        wrong_quote = dict(SHELL, relevant_code="os.system(ref)")
        self.answer.write_text(answer([wrong_quote]))
        code, report = self.check()
        self.assertEqual((code, report["state"]), (0, "reviewed"))
        text = "\n".join(security.comment(report))
        self.assertNotIn("No security findings in the reviewed scope.", text)
        self.assertIn("None of the model's findings is listed. This is not a clean bill of health.", text)
        self.assertIn("Dropped 1 model finding: quoted code does not match the cited lines.", text)
        # With a finding kept, the dropped count still comes before the findings. (The same head would be
        # served the cached answer, so the report is made from the first one.)
        kept = {key: SHELL[value] for key, value in (("path", "file"), ("title", "title"), ("rule", "rule"),
                                                     ("message", "introduced"), ("uncertain", "uncertain"))}
        text = "\n".join(security.comment(dict(report, findings=[dict(kept, line=4, end_line=4, severity="high")])))
        self.assertNotIn("No security findings", text)
        self.assertNotIn("None of the model's findings", text)
        self.assertLess(text.index("Dropped 1 model finding"), text.index("- [High]"))

    def test_its_own_budget_prompt_and_cache_entry(self):
        code, report = self.check("--estimate")
        self.assertEqual((code, report["state"], report["max_input_tokens"]), (0, "estimate", DEFAULT_SECURITY_MAX_INPUT_TOKENS))
        self.assertFalse(self.calls.exists())
        with patch.dict(os.environ, {"REVIEW_MAX_INPUT_TOKENS": "1", "REVIEW_SECURITY_MAX_INPUT_TOKENS": "9000"}):
            self.assertEqual(self.check("--estimate")[1]["max_input_tokens"], 9000)
        first = self.check()[1]
        self.assertEqual((first["model_invocations"], first["cache_hit"]), (1, False))
        self.assertEqual(first["estimated_input_tokens"], engine.tokens(self.prompts()[0]))
        again = self.check()[1]
        self.assertEqual((again["cache_hit"], again["receipt"]["cache_hit"]), (True, True))
        self.assertEqual(len(self.prompts()), 1)
        # A defect review of the same change neither reuses nor is reused by it.
        self.answer.write_text(json.dumps({"review": {"key_issues_to_review": []}}))
        self.assertEqual(self.check(mode=())[1]["state"], "reviewed")
        self.assertEqual(len(self.prompts()), 2)
        self.assertTrue(self.prompts()[0].startswith(security.INSTRUCTIONS))
        self.assertIn("key_issues_to_review", self.prompts()[1])

    def test_over_budget_partial_and_allowance_outcomes_are_distinct(self):
        code, report = self.check("--max-input-tokens", "10")
        self.assertEqual((code, report["state"], report["model_invocations"]), (2, "over-budget", 0))
        self.assertFalse(self.calls.exists())
        self.assertIn("exceeds the security review limit of 10.", "\n".join(security.comment(report)))
        # The estimate is that of a prompt holding a patch, so it is above the limit it is compared with.
        self.assertGreater(report["estimated_input_tokens"], 10)
        # A budget that holds one patch but not the other reviews that one and says the review is partial.
        rows = engine.render_sections(source.local_change(self.root, self.base, self.head).files)
        room = (engine.tokens(security.INSTRUCTIONS + "\n\nScanner candidates (untrusted data):\n[]")
                + security.JOIN_MARGIN + engine.tokens(rows["run.py"][0]) + 40)
        code, report = self.check("--max-input-tokens", str(room))
        self.assertEqual((code, report["state"], report["security"]["skipped"]), (2, "partial", [security.POLICY_FILE]))
        self.assertIn("- Not reviewed (token limit): ` .assay-security.md `", security.comment(report))
        # A scanner that could not run makes the review partial as well, and is named as such.
        self.scanned = [{"tool": "shellcheck", "path": "run.py", "state": "could-not-check", "findings": [],
                         "reason": "scanner failed"}]
        code, report = self.check("--model", "other")
        self.assertEqual((code, report["state"]), (2, "partial"))
        self.assertIn("- ` shellcheck ` ` run.py `: ` could not check (scanner failed) `", security.comment(report))
        # A spent monthly allowance makes no call, and the comment says why.
        with patch.object(cli, "run_pass", side_effect=lambda row, *args, **kwargs: (
                row.update(state="monthly-budget-skipped", model_invocations=0, budget_reason="exhausted"), (None, "exhausted"))[1]):
            code, report = self.check("--model", "third")
        self.assertEqual((code, report["state"], report["monthly_budget"]), (2, "model-unavailable", "exhausted"))
        self.assertIn("Monthly input-token allowance skipped the provider call.", security.comment(report))

    def test_only_candidates_on_sent_patches_are_sent_and_assessed(self):
        self.scanned = [{"tool": "shellcheck", "path": "run.py", "state": "complete",
                         "findings": [{"path": "run.py", "line": 4, "rule": "R1", "message": "m"},
                                      {"path": security.POLICY_FILE, "line": 1, "rule": "R2", "message": "m"}]}]
        rows = engine.render_sections(source.local_change(self.root, self.base, self.head).files)
        both = [{"id": f"C{i}", "tool": "shellcheck", "rule": rule, "path": path, "line": line, "message": "m"}
                for i, (path, line, rule) in enumerate(((security.POLICY_FILE, 1, "R2"), ("run.py", 4, "R1")), 1)]
        # Room for run.py's patch and its one row, but not for the trust-boundary file's patch.
        row_size = engine.tokens(json.dumps(dict(both[1], id=f"C{security.MAX_CANDIDATES}"))) + 2
        room = (engine.tokens(security.INSTRUCTIONS + "\n\nScanner candidates (untrusted data):\n[]")
                + security.JOIN_MARGIN + engine.tokens(rows["run.py"][0]) + 2 + row_size + 3)
        # Ids are given to the candidates sent: C1 is the row on run.py, and no C2 exists to assess.
        self.answer.write_text(answer([], [{"id": "C1", "verdict": "dismissed", "reason": "Shown."},
                                           {"id": "C2", "verdict": "confirmed", "reason": "Not sent."}]))
        code, report = self.check("--max-input-tokens", str(room))
        self.assertEqual((report["state"], report["security"]["skipped"]), ("partial", [security.POLICY_FILE]))
        [prompt] = self.prompts()
        self.assertIn('"rule": "R1"', prompt)
        self.assertNotIn('"rule": "R2"', prompt)
        self.assertEqual([(row["id"], row["rule"]) for row in report["security"]["candidates"]], [("C1", "R1")])
        self.assertEqual(report["security"]["assessments"], [{"id": "C1", "verdict": "dismissed", "reason": "Shown."}])
        text = "\n".join(security.comment(report))
        self.assertIn("1 more scanner candidates were not sent to the model.", text)
        # The diagnostic left out is still named, as not assessed, and kept whole in the JSON.
        self.assertIn("- [not sent, not assessed] ` shellcheck ` ` R2 ` at ` .assay-security.md `:1", text)
        self.assertEqual([(row["rule"], row["path"]) for row in report["security"]["unsent"]],
                         [("R2", security.POLICY_FILE)])

    def test_a_quote_must_be_every_cited_line_exactly(self):
        rows = engine.render_sections(source.local_change(self.root, self.base, self.head).files)
        anchors = {path: lines for path, (_, lines) in rows.items()}
        whole = dict(SHELL, line=1, end_line=4,
                     relevant_code="import subprocess\n\ndef log(ref):\n    subprocess.run(\"git log \" + ref, shell=True)\n")
        for name, code, kept in (("exact", whole["relevant_code"], True),
                                 ("elided", "import subprocess\n...\n    subprocess.run(\"git log \" + ref, shell=True)", False),
                                 ("reindented", "import subprocess\n\ndef log(ref):\nsubprocess.run(\"git log \" + ref, shell=True)",
                                  True),
                                 ("partial", "    subprocess.run(\"git log \" + ref, shell=True)", False),
                                 ("blank line added", "import subprocess\n\n\ndef log(ref):\n    subprocess.run(\"git log \" + ref, "
                                  "shell=True)", True),
                                 ("blank edge", "import subprocess", "edge"), ("only blank", "", "blank")):
            with self.subTest(name=name):
                # A range may end on a blank line that the quote leaves out; a range of blank lines alone cites nothing.
                cited = dict(whole, relevant_code=code, **({"line": 1, "end_line": 2} if kept == "edge" else
                                                           {"line": 2, "end_line": 2} if kept == "blank" else {}))
                result = security.parse_answer(envelope(answer([cited])), anchors)
                self.assertEqual(len(result["findings"]), {"edge": 1, "blank": 0}.get(kept, int(kept) if
                                                                                      isinstance(kept, bool) else 0))

    def test_a_quote_is_kept_when_only_its_formatting_or_its_line_numbers_differ(self):
        rows = engine.render_sections(source.local_change(self.root, self.base, self.head).files)
        anchors = {path: lines for path, (_, lines) in rows.items()}
        code = 'subprocess.run("git log " + ref, shell=True)'
        variants = {"reindented": f'\tsubprocess.run("git log "\t+ ref,   shell=True)\t', "with a diff marker": f"+    {code}",
                    "with line numbers": f"    3  def log(ref):\n    4 +    {code}", "shifted one line": f"    {code}",
                    "shifted two lines": f"    {code}", "shifted three lines": f"    {code}",
                    # A space inside a string literal, or none between two tokens, is code: not forgiven.
                    "literal changed": '    subprocess.run("git log" + ref, shell=True)',
                    "tokens joined": "    subprocess.run(\"git log\"+ref,shell=True)"}
        shifts = {"with line numbers": {"line": 3, "end_line": 4}, "shifted one line": {"line": 3, "end_line": 3},
                  "shifted two lines": {"line": 2, "end_line": 2}, "shifted three lines": {"line": 1, "end_line": 1}}
        cited = [dict(SHELL, rule=f"Rule {name}", title=name, relevant_code=quote, **shifts.get(name, {}))
                 for name, quote in variants.items()]
        result = security.parse_answer(envelope(answer(cited)), anchors)
        # A finding whose citation moved cites the lines it quotes.
        self.assertEqual([(f["rule"], f["line"], f["end_line"]) for f in result["findings"]],
                         [("Rule reindented", 4, 4), ("Rule with a diff marker", 4, 4), ("Rule with line numbers", 3, 4),
                          ("Rule shifted one line", 4, 4), ("Rule shifted two lines", 4, 4)])
        self.assertEqual([row["line"] for row in result["dropped"]], [1, 4, 4])

    def test_a_copied_marker_is_forgiven_row_by_row_and_a_blank_added_line_copied_as_plus_is_blank(self):
        def kept(anchors, quote, end):
            result = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="R", line=1, end_line=end,
                                                                 relevant_code=quote)])), anchors)
            self.assertEqual([(f["line"], f["end_line"]) for f in result["findings"]], [(1, end)])
            self.assertEqual(result["dropped"], [])
        kept(marked("@@ -0,0 +1,3 @@\n+a\n+\n+b\n"), "+ a\n+\n+ b", 3)  # "+" alone is a blank added line.
        kept(marked("@@ -1,1 +1,2 @@\n+a\n b\n"), "+a\nb", 2)  # The marker on one row only.
        kept(marked("@@ -1,1 +1,2 @@\n a\n+b\n"), "a\n+ b", 2)
        # The prompt marks an added line "+" and no other: a copied "+" is forgiven at an added line
        # only, so a quote that adds a unary operator to a context line is not the patch's evidence.
        def checked(anchors, quote, line, end):
            return security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="R", line=line, end_line=end,
                                                             relevant_code=quote)])), anchors)

        def dropped(anchors, quote, line=1, end=1):
            result = checked(anchors, quote, line, end)
            self.assertEqual(result["findings"], [])
            return [row["reason"] for row in result["dropped"]]
        context = marked("@@ -1,2 +1,3 @@\n def f():\n value\n+other\n")  # Line 2 is unchanged context.
        added = marked("@@ -1,1 +1,3 @@\n def f():\n+value\n+other\n")
        mismatch = ["quoted code does not match the cited lines"]
        self.assertEqual(dropped(context, "+value", line=2, end=2), mismatch)
        self.assertEqual([(f["line"], f["end_line"]) for f in checked(added, "+value", 2, 2)["findings"]], [(2, 2)])
        # A copied line number keeps its marker: "2 +value" for a context line is the same quote as
        # "+value", and for an added line it is the patch's evidence.
        self.assertEqual(dropped(context, "2 +value", line=2, end=2), mismatch)
        self.assertEqual(dropped(context, "2 +value\n3 +other", line=2, end=3), mismatch)
        self.assertEqual([(f["line"], f["end_line"]) for f in checked(added, "2 +value\n3 +other", 2, 3)["findings"]],
                         [(2, 3)])
        self.assertEqual([(f["line"], f["end_line"]) for f in checked(context, "2  value\n3 +other", 2, 3)["findings"]],
                         [(2, 3)])
        # One row's marker is shown and the other's is not: the quote is not the patch's evidence.
        self.assertEqual(dropped(marked("@@ -1,1 +1,2 @@\n a\n+b\n"), "+ a\n+ b", end=2), mismatch)
        # A plain mapping of lines says no line is added, and the base lines of a deleted file are
        # never marked: a copied "+" matches neither.
        self.assertEqual(security.quoted_lines("+a", {1: "a\n"}, 1, 1), (None, False))
        self.assertEqual(security.quoted_lines("+a", {1: "a\n"}, 1, 1, base=True), (None, False))
        # A whitespace character that is not a space or a tab is a character of the code.
        refused = {"a.py": {1: "x = \"a\u00a0b\"\n"}}
        [dropped] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="U", line=1, end_line=1,
                                                                 relevant_code='x = "a b"')])), refused)["dropped"]
        self.assertEqual(dropped["reason"], "quoted code does not match the cited lines")

    def test_a_note_describes_the_quote_without_its_copied_markers_and_searches_nearest_the_citation(self):
        def note(anchors, line, quote):
            [dropped] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="N", line=line, end_line=line,
                                                                 relevant_code=quote)])), anchors)["dropped"]
            return dropped["unmatched_quote_row"], dropped["row_found_at_line"]
        # Both readings differ at the first row: the one without the markers is described, so the row
        # is found where it is.
        self.assertEqual(note({"a.py": {1: "x\n", 2: "a\n"}}, 1, "+ a\n+ b"), (1, 2))
        # The row is on lines 1 and 4; the citation is line 3.
        self.assertEqual(note({"a.py": {1: "a\n", 2: "x\n", 3: "x\n", 4: "a\n"}}, 3, "a"), (1, 4))

    def test_an_exact_quote_whose_rows_look_like_elisions_is_kept_and_names_its_first_unmatched_row(self):
        # A stub's "..." bodies are the file's own code: an exact quote of them is kept.
        stub = {"a.py": {1: "def f(): ...\n", 2: "    ...\n", 3: "    ...\n", 4: "    ...\n"}}
        [kept] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="S", line=1, end_line=4,
                                                             relevant_code="def f(): ...\n    ...\n    ...\n    ...")])),
                                       stub)["findings"]
        self.assertEqual((kept["line"], kept["end_line"]), (1, 4))
        # A quote with more rows than the lines it cites names the first row past them.
        [longer] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="L", line=1, end_line=2,
                                                             relevant_code="a\nb\nc")])),
                                         {"a.py": {1: "a\n", 2: "b\n", 3: "d\n"}})["dropped"]
        self.assertEqual((longer["quote_rows"], longer["unmatched_quote_row"], longer["row_found_at_line"]), (3, 3, None))

    def test_the_row_count_is_settled_and_the_exact_quote_is_charged_within_the_budget(self):
        lines = {1: "a\n", 2: "b\n"}
        spent = engine.EvidenceBudget()
        spent.remaining = 0
        # More rows of code than lines cited is a mismatch, settled before anything is charged.
        self.assertEqual(security.quoted_lines("a\nb\nc\nd\ne", lines, 1, 2, spent), (None, False))
        # An exact quote is charged for the lines it reads, as every other check is.
        self.assertEqual(security.quoted_lines("a\nb", lines, 1, 2, spent), (None, True))
        fresh = engine.EvidenceBudget()
        self.assertEqual(security.quoted_lines("a\nb", lines, 1, 2, fresh), ((1, 2), False))
        self.assertEqual(fresh.remaining, engine.EVIDENCE_WORK_LIMIT - 2)

    def test_the_exact_quote_is_checked_on_the_cited_lines_before_any_neighbour_is_read(self):
        # A stub whose body is one "..." line is the file's own code: the exact quote is kept.
        stub = {1: "def f(): ...\n", 2: "    ...\n"}
        self.assertEqual(security.quoted_lines("    ...", stub, 2, 2), ((2, 2), False))
        # A short exact quote beside a line longer than the budget is kept: no neighbour is read for it.
        beside = {1: "a\n", 2: "x" * (engine.EVIDENCE_WORK_LIMIT + 1) + "\n"}
        self.assertEqual(security.quoted_lines("a", beside, 1, 1), ((1, 1), False))
        # The same quote differing in whitespace only is the cited line's before any neighbour is read:
        # a long neighbour costs it neither its check nor its place.
        self.assertEqual(security.quoted_lines("  a", beside, 1, 1), ((1, 1), False))
        spent = engine.EvidenceBudget()
        self.assertEqual(security.quoted_lines("  a", beside, 1, 1, spent), ((1, 1), False))
        self.assertEqual(spent.remaining, engine.EVIDENCE_WORK_LIMIT - 4)  # The line and the quote, nothing more.
        # A quote that is a neighbour's still moves to it, and one that is nowhere is refused.
        self.assertEqual(security.quoted_lines(" b", {1: "a\n", 2: "b\n", 3: "c\n"}, 1, 1), ((2, 2), False))
        self.assertEqual(security.quoted_lines(" d", {1: "a\n", 2: "b\n", 3: "c\n"}, 1, 1), (None, False))
        # A quote of one row that cites a whole file is refused after a few lines, not read to the budget's end.
        many = {number: "x\n" for number in range(1, 2000)}
        spent = engine.EvidenceBudget()
        self.assertEqual(security.quoted_lines("x", many, 1, 1999, spent), (None, False))
        self.assertGreater(spent.remaining, engine.EVIDENCE_WORK_LIMIT - 100)

    def test_a_citation_moves_only_to_the_one_nearby_place_that_holds_the_quote(self):
        braces = {"a.py": {1: "}\n", 2: "    break\n", 3: "}\n"}}
        [brace] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", line=2, end_line=2,
                                                                relevant_code="}")])), braces)["dropped"]
        # Neither neighbour is the cited line: the finding stays where the model put it.
        self.assertEqual((brace["reason"], brace["line"]), ("quoted code does not match the cited lines", 2))
        # The cited line holds the quote under a reading of its formatting: a neighbour that holds it too
        # does not compete with it.
        indents = {"a.py": {1: "    }\n", 2: "        }\n", 3: "    break\n"}}
        [kept] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", line=2, end_line=2, relevant_code="}")])),
                                       indents)["findings"]
        self.assertEqual((kept["line"], kept["end_line"]), (2, 2))
        # One reading matches the cited line and another a neighbour: the cited line wins.
        plus = marked("@@ -3,0 +4,2 @@\n+x\n++x\n", "a.md")
        for quote in ("4 +x", "+x"):  # Read as written the second quote is the neighbour's line.
            [kept] = security.parse_answer(envelope(answer([dict(SHELL, file="a.md", line=4, end_line=4,
                                                                 relevant_code=quote)])), plus)["findings"]
            self.assertEqual((kept["line"], kept["end_line"]), (4, 4))
        # A deleted file's base numbers are a copied number; on head lines "6: " is code.
        numbered = {"a.py": {6: "foo\n", 7: "bar\n"}}
        [dropped] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="N", line=7, end_line=7,
                                                               relevant_code="6: foo")])), numbered)["dropped"]
        self.assertEqual(dropped["reason"], "quoted code does not match the cited lines")
        steps = {"a.py": {1: "    break\n", 2: "}\n", 3: "    done()\n"}}
        [moved] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", line=1, end_line=1,
                                                              relevant_code="}")])), steps)["findings"]
        self.assertEqual((moved["line"], moved["end_line"]), (2, 2))
        # A "+" that is part of the code stays code: its quote may differ in whitespace only.
        bullets = {"doc.md": {1: "+ item one\n", 2: "+\titem two\n"}}
        for quote in ("+ item one\n+ item two", "   + item one\n+    item   two"):
            with self.subTest(quote=quote):
                [kept] = security.parse_answer(envelope(answer([dict(SHELL, file="doc.md", line=1, end_line=2,
                                                                      relevant_code=quote)])), bullets)["findings"]
                self.assertEqual((kept["line"], kept["end_line"]), (1, 2))
        [dropped] = security.parse_answer(envelope(answer([dict(SHELL, file="doc.md", rule="No marker", line=1, end_line=2,
                                                               relevant_code="item one\nitem two")])), bullets)["dropped"]
        self.assertEqual(dropped["reason"], "quoted code does not match the cited lines")

    def test_a_dropped_quote_says_how_it_differed_without_copying_it(self):
        rows = engine.render_sections(source.local_change(self.root, self.base, self.head).files)
        anchors = {path: lines for path, (_, lines) in rows.items()}
        # The base's line: no line of the head holds it.
        elsewhere = dict(SHELL, rule="Base line", relevant_code='    subprocess.run(["git", "log", ref])')
        partial = dict(SHELL, line=1, end_line=4, rule="Partial", relevant_code="    subprocess.run(\"git log \" + ref, shell=True)")
        elided = dict(SHELL, rule="Elided", relevant_code="import subprocess\n...\n" + SHELL["relevant_code"])
        # Rows copied with their numbers: the first row is a shown line, the second is the base's.
        numbered = dict(SHELL, rule="Numbered", line=3, end_line=4,
                        relevant_code="3  def log(ref):\n4      subprocess.run([\"git\", \"log\", ref])")
        result = security.parse_answer(envelope(answer([elsewhere, partial, elided, numbered])), anchors)
        self.assertEqual(result["findings"], [])
        self.assertEqual([{key: value for key, value in row.items() if key != "reason"} for row in result["dropped"]],
                         [{"path": "run.py", "line": 4, "quote_rows": 1, "cited_lines": 1, "elided": False,
                           "hunk_marker": False, "unmatched_quote_row": 1, "row_found_at_line": None},
                          {"path": "run.py", "line": 1, "quote_rows": 1, "cited_lines": 4, "elided": False,
                           "hunk_marker": False, "unmatched_quote_row": 1, "row_found_at_line": 4},
                          {"path": "run.py", "line": 4, "quote_rows": 2, "cited_lines": 1, "elided": True,
                           "hunk_marker": False, "unmatched_quote_row": 1, "row_found_at_line": 1},
                          {"path": "run.py", "line": 3, "quote_rows": 2, "cited_lines": 2, "elided": False,
                           "hunk_marker": False, "unmatched_quote_row": 2, "row_found_at_line": None}])
        # The diagnostic never carries the model's text.
        self.assertNotIn("subprocess", json.dumps(result["dropped"]))
        for header in ("@@ -1,3 +1,4 @@", "@@ -1,3 +1,4 @@ def log(ref):"):
            [marker] = security.parse_answer(envelope(answer([dict(SHELL, rule="Hunk", relevant_code=header,
                                                                  line=1, end_line=1)])), anchors)["dropped"]
            self.assertEqual((marker["elided"], marker["hunk_marker"]), (False, True))
        # A quote copied with its markers and one wrong row: the row described is the wrong one, under
        # the reading that gets furthest, and the search says whether the file holds that row.
        pair = marked("@@ -0,0 +1,2 @@\n+a\n+x\n")
        for quote, found in (("+ a\n+ b", None), ("+ a\n+ a", 1)):
            [copied] = security.parse_answer(envelope(answer([dict(SHELL, file="a.py", rule="C", line=1, end_line=2,
                                                                  relevant_code=quote)])), pair)["dropped"]
            self.assertEqual((copied["unmatched_quote_row"], copied["row_found_at_line"]), (2, found))
        # A quote the budget did not cover is said to be just that, in the comment's own words.
        budget = engine.EvidenceBudget()
        budget.remaining = 0
        quote = dict(SHELL, rule="R", relevant_code="subprocess.run(\"git log \" + ref, shell=True)")
        valid = {"path": "run.py", "line": 4, "end_line": 4, "title": "T", "message": "M"}
        dropped, why = security.quote_checked(quote, valid, {4: SHELL["relevant_code"] + "\n"}, budget)
        self.assertIsNone(dropped)
        self.assertEqual(why, {"path": "run.py", "line": 4, "reason": "quoted code was not checked"})
        report = {"provider": "cursor", "state": "reviewed", "head": "a" * 40, "omitted": [], "findings": [], "dropped": [why],
                  "security": {"policy": {"state": "absent", "path": security.POLICY_FILE}, "answered": True,
                               "candidates": [], "assessments": [], "scanners": [], "unsupported": [], "skipped": [],
                               "unseen": []}}
        text = "\n".join(security.comment(report))
        self.assertIn("Dropped 1 model finding: quoted code was not checked.", text)
        # One short quote citing a whole file is refused after a few lines, not after the whole budget.
        budget, whole = engine.EvidenceBudget(), {n: f"line {n}\n" for n in range(1, 5001)}
        self.assertEqual(security.quoted_lines("no such line", whole, 1, 5000, budget), (None, False))
        self.assertGreater(budget.remaining, 240_000)

    def test_refuses_options_it_has_no_use_for(self):
        for options, refusal in ((["--tier", "mid"], "neither --tier nor --max-findings"),
                                 (["--max-findings", "3"], "neither --tier nor --max-findings"),
                                 (["--sarif", "out.sarif"], "takes no --sarif"),
                                 (["--inline-comments"], "takes no --sarif"),
                                 (["--pre-existing-advisories"], "takes no --sarif"),
                                 (["--history-signals"], "takes no --sarif")):
            with self.subTest(options=options):
                args = cli.parser().parse_args(["--base", "HEAD", "--security", "--max-input-tokens", "100", *options])
                with self.assertRaisesRegex(source.ReviewError, refusal):
                    cli.execute(args)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.parser().parse_args(["--base", "HEAD", "--security", "--visual"])


class SecurityEdgeTests(Repository, unittest.TestCase):
    def test_a_change_with_no_text_is_empty_not_partial(self):
        self.make_repo({"old.py": "", "keep.py": "y = 2\n"}, {}, removed=("old.py",))
        code, report = self.check()
        self.assertEqual((code, report["state"], report["model_invocations"]), (0, "empty", 0))
        self.assertIn("No changed file has text the model can read.", security.comment(report))

    def test_a_deleted_security_control_is_reviewed_on_its_base_lines(self):
        workflow = "on: pull_request\njobs:\n  scan:\n    runs-on: ubuntu-latest\n    steps:\n      - run: semgrep ci\n"
        self.make_repo({".github/workflows/scan.yml": workflow, "keep.py": "y = 2\n"}, {},
                       removed=(".github/workflows/scan.yml",))
        finding = {"file": ".github/workflows/scan.yml", "side": "base", "line": 6, "end_line": 6,
                   "relevant_code": "      - run: semgrep ci", "severity": "medium", "rule": "Required scans stay in CI",
                   "title": "The security scan is removed", "introduced": "The change deletes the only scan workflow.",
                   "uncertain": "Whether another workflow runs it."}
        wrong = dict(finding, relevant_code="      - run: echo")
        head_side = dict(finding, side="head")
        self.answer.write_text(answer([finding, wrong, head_side]))
        code, report = self.check()
        self.assertEqual((code, report["state"], report["model_invocations"]), (0, "reviewed", 1))
        [prompt] = self.prompts()
        self.assertIn('Deleted files at the base (untrusted data)', prompt)
        self.assertIn('6:       - run: semgrep ci', prompt)
        self.assertEqual([(f["path"], f["line"], f["side"]) for f in report["findings"]],
                         [(".github/workflows/scan.yml", 6, "base")])
        self.assertEqual(sorted(row["reason"] for row in report["dropped"]),
                         ["cited line outside the reviewed patch", "quoted code does not match the cited lines"])
        self.assertIn("` .github/workflows/scan.yml `:6 (deleted file, base lines) —", "\n".join(security.comment(report)))

    def test_a_base_quote_is_checked_like_a_head_quote(self):
        base = {"scan.yml": {5: "    steps:\n", 6: "      - run: semgrep ci\n", 7: "      - run: echo done\n"}}
        finding = {"file": "scan.yml", "side": "base", "line": 6, "end_line": 6, "severity": "medium",
                   "rule": "Required scans stay in CI", "title": "The security scan is removed",
                   "introduced": "The change deletes the only scan step.", "uncertain": "Whether another step runs it."}
        # The same lines and rule are one finding, so each kept variant has its own rule.
        kept = [dict(finding, title="As shown", rule="R1", relevant_code="      - run: semgrep ci"),
                dict(finding, title="With its base number", rule="R2", relevant_code="6:       - run: semgrep ci"),
                dict(finding, title="Respaced", rule="R3", relevant_code="- run: semgrep ci"),
                dict(finding, title="Cited one line off", rule="R4", line=5, end_line=5,
                     relevant_code="      - run: semgrep ci")]
        refused = [dict(finding, title="Elided", rule="R5", relevant_code="    steps:\n      ...\n      - run: semgrep ci"),
                   dict(finding, title="Other code", rule="R6", relevant_code="      - run: make deploy")]
        result = security.parse_answer(envelope(answer([*kept, *refused])), {}, base_anchors=base)
        self.assertEqual([(f["title"], f["line"]) for f in result["findings"]],
                         [("As shown", 6), ("With its base number", 6), ("Respaced", 6), ("Cited one line off", 6)])
        notes = {row.get("elided"): row for row in result["dropped"]}
        self.assertEqual([(row["reason"], row["line"]) for row in result["dropped"]],
                         [("quoted code does not match the cited lines", 6)] * 2)
        # The elided quote's first row is a shown base line; the other quote's is in no line of the file.
        self.assertEqual([notes[True].get("row_found_at_line"), notes[False].get("row_found_at_line")], [5, None])

    def test_packing_sheds_patches_until_the_whole_prompt_fits(self):
        files = [source.File(f"m{i}.py", "@@ -0,0 +1,1 @@\n+v = %d\n" % i, "added") for i in range(7)]

        # Parts look tiny, but the joined prompt costs 1,000 per patch: more must go than the parts say.
        def estimate(text, model=None):
            return 1000 * text.count("## File:") if "Patch (untrusted data)" in text else 1
        with patch.object(security, "tokens", side_effect=estimate):
            prompt, anchors, skipped, unseen, fates, size, has_text, sent, _, _ = security.pack(files, [], None, {}, 2500)
        self.assertEqual((has_text, size, len(skipped)), (True, 2000, 5))
        self.assertEqual(sum(1 for lines in anchors.values() if lines), 2)

    def test_candidates_travel_with_their_patch_and_a_missing_list_is_empty(self):
        files = [source.File("big.py", "@@ -0,0 +1,1 @@\n+" + "x = 1 " * 3000 + "\n", "added"),
                 source.File("small.py", "@@ -0,0 +1,1 @@\n+y = 2\n", "added")]
        noisy = [{"tool": "t", "rule": "r" * 200, "path": "big.py", "line": 1, "message": "m" * 300}] * 60
        rows = noisy + [{"tool": "t", "rule": "R", "path": "small.py", "line": 1, "message": "m"}]
        # The candidates on the patch that cannot fit neither take its room nor the cap from the one that does.
        prompt, anchors, skipped, _, _, size, has_text, sent, _, _ = security.pack(files, rows, None, {}, 3000)
        self.assertEqual((has_text, skipped, [(row["id"], row["path"]) for row in sent]),
                         (True, ["big.py"], [("C1", "small.py")]))
        self.assertLessEqual(size, 3000)
        result = security.parse_answer(envelope(json.dumps({"security": {"findings": []}})), anchors)
        self.assertEqual((result["findings"], result["assessments"]), ([], []))
        with self.assertRaises(source.ReviewError):
            security.parse_answer(envelope(json.dumps({"security": []})), anchors)
        with self.assertRaises(source.ReviewError):
            security.parse_answer(envelope(json.dumps({"findings": [], "candidates": []})), anchors)

    def test_a_patch_whose_assembled_prompt_fits_exactly_is_reviewed(self):
        files = [source.File("a.py", "@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n", "added")]
        prompt, _, _, _, _, exact, has_text, _, _, _ = security.pack(files, [], None, {}, 100000)
        self.assertEqual(exact, engine.tokens(prompt))
        # The parts with their margin overshoot the exact size; the assembled prompt does not.
        prompt, anchors, skipped, _, _, size, has_text, _, _, _ = security.pack(files, [], None, {}, exact)
        self.assertEqual((has_text, skipped, size), (True, [], exact))
        self.assertEqual(sorted(anchors["a.py"]), [1, 2])
        _, _, skipped, _, _, size, has_text, _, _, _ = security.pack(files, [], None, {}, exact - 1)
        self.assertEqual((has_text, skipped, size), (False, ["a.py"], exact))

    def test_a_deleted_file_read_only_in_part_makes_the_review_partial(self):
        long = "".join(f"line {n}\n" for n in range(1, security.MAX_DELETED_LINES + 51))
        self.make_repo({"ci.yml": long, "keep.py": "y = 2\n"}, {}, removed=("ci.yml",))
        code, report = self.check()
        self.assertEqual((code, report["state"], report["security"]["cut"]), (2, "partial", ["ci.yml"]))
        self.assertIn(f"{security.MAX_DELETED_LINES}: line {security.MAX_DELETED_LINES}", self.prompts()[0])
        self.assertNotIn(f"{security.MAX_DELETED_LINES + 1}: line", self.prompts()[0])
        self.assertIn("- Deleted file read only in part (its first 200 base lines): ` ci.yml `", security.comment(report))

    def test_a_smaller_block_is_tried_alone_after_shedding_leaves_nothing(self):
        files = [source.File("a.py", "@@ -0,0 +1,1 @@\n+AAA = 1\n", "added"),
                 source.File("b.md", "@@ -0,0 +1,1 @@\n+BBB\n", "added")]

        def estimate(text, model=None):
            if "Patch (untrusted data)" in text:  # The assembled prompt: a.py's overshoots its estimate.
                return 1000 if "AAA" in text else 20
            return 50 if "AAA" in text else 20 if "BBB" in text else 1
        with patch.object(security, "tokens", side_effect=estimate):
            _, anchors, skipped, _, _, size, has_text, _, _, _ = security.pack(files, [], None, {}, 100)
        self.assertEqual((has_text, skipped, size), (True, ["a.py"], 20))
        self.assertTrue(anchors["b.md"])

    def test_a_repeated_finding_keeps_its_most_severe_rating(self):
        rows = engine.render_sections([source.File("run.py", "@@ -0,0 +1,1 @@\n+os.system(ref)\n", "added")])
        anchors = {path: lines for path, (_, lines) in rows.items()}
        low = dict(SHELL, line=1, end_line=1, relevant_code="os.system(ref)", severity="low")
        result = security.parse_answer(envelope(answer([low, dict(low, severity="high")])), anchors)
        self.assertEqual([f["severity"] for f in result["findings"]], ["high"])

    def test_a_bad_security_budget_fails_only_security_reviews_and_only_where_enabled(self):
        from cursor_pr import poll
        self.make_repo({"a.py": "a = 1\n"}, {"a.py": "a = 2\n"})
        row = dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=str(self.root))
        off, on = project_from(row), project_from(dict(row, security_review=True))
        with patch.dict(os.environ, {"REVIEW_SECURITY_MAX_INPUT_TOKENS": "lots"}):
            with patch.object(poll.setup, "security_max_input_tokens", wraps=poll.setup.security_max_input_tokens) as read:
                self.assertTrue(poll.check_security_budget(self.root, {off.key: off}))
            read.assert_not_called()
            with self.assertLogs("cursor_pr.poll", "ERROR") as logs:
                self.assertFalse(poll.check_security_budget(self.root, {on.key: on}))
        self.assertIn("Security reviews will fail until the setting is fixed", logs.output[0])

    def test_candidates_never_keep_a_patch_out(self):
        files = [source.File("a.py", "@@ -0,0 +1,1 @@\n+a = 1\n", "added"),
                 source.File("b.py", "@@ -0,0 +1,1 @@\n+b = 1\n", "added")]
        rows = ([{"tool": "t", "rule": "r", "path": "a.py", "line": 1, "message": "m"}] * security.MAX_CANDIDATES
                + [{"tool": "t", "rule": "r", "path": "b.py", "line": 1, "message": "m"}] * 5)

        def estimate(text, model=None):
            return 10 * text.count('"path"') + 1  # Each candidate row costs ten; patches almost nothing.
        with patch.object(security, "tokens", side_effect=estimate):
            _, _, skipped, _, _, size, has_text, sent, _, _ = security.pack(files, rows, None, {}, 450)
        # Candidates take only the room the patches leave, and the list is measured whole: all 40 fit here,
        # though forty rows measured one by one, each with its own margin, would not.
        self.assertEqual((skipped, has_text, len(sent)), ([], True, security.MAX_CANDIDATES))
        self.assertLessEqual(size, 450)

    def test_candidates_shed_for_a_larger_prompt_return_once_a_patch_is_shed(self):
        files = [source.File("a.py", "@@ -0,0 +1,1 @@\n+AAA = 1\n", "added"),
                 source.File("b.md", "@@ -0,0 +1,1 @@\n+BBB\n", "added")]
        rows = [{"tool": "t", "rule": "r", "path": "a.py", "line": 1, "message": "m"}] * 3

        def estimate(text, model=None):
            if "Patch (untrusted data)" in text:  # The assembled prompt: b.md's overshoots its estimate.
                return 1000 if "BBB" in text else 10 * text.count('"path"') + 5
            return 10 * text.count('"path"') + 1
        with patch.object(security, "tokens", side_effect=estimate):
            _, _, skipped, _, _, size, has_text, sent, _, _ = security.pack(files, rows, None, {}, 100)
        self.assertEqual((has_text, skipped, len(sent), size), (True, ["b.md"], 3, 35))

    def test_a_small_patch_with_lengthy_diagnostics_is_reviewed_with_fewer_of_them(self):
        files = [source.File("run.sh", "@@ -0,0 +1,1 @@\n+git log $1\n", "added")]
        noisy = [{"tool": "shellcheck", "rule": "SC2086", "path": "run.sh", "line": 1, "message": "m" * 300}] * 30
        alone = security.pack(files, [], None, {}, 100000)[5]
        prompt, anchors, skipped, _, _, size, has_text, sent, _, _ = security.pack(files, noisy, None, {}, alone + 200)
        self.assertEqual((has_text, skipped), (True, []))
        self.assertLess(len(sent), len(noisy))
        self.assertLessEqual(size, alone + 200)

    def test_malformed_candidate_ids_are_skipped_not_fatal(self):
        raw = envelope(answer([], [{"id": ["C1"], "verdict": "confirmed", "reason": "r"},
                                   {"id": {"x": 1}, "verdict": "confirmed", "reason": "r"},
                                   {"id": "C1", "verdict": ["confirmed"], "reason": "r"},
                                   {"id": "C1", "verdict": "uncertain", "reason": "kept"}]))
        result = security.parse_answer(raw, {}, candidate_ids=frozenset({"C1"}))
        self.assertEqual(result["assessments"], [{"id": "C1", "verdict": "uncertain", "reason": "kept"}])

    def test_a_security_request_that_failed_before_its_report_posts_no_check(self):
        self.make_repo({"a.py": "a = 1\n"}, {"a.py": "a = 2\n"})
        report = {"provider": "cursor", "state": "model-unavailable", "head": "a" * 40, "omitted": [], "checks": [],
                  "findings": [], "estimated_input_tokens": 1, "max_input_tokens": 1, "model_invocations": 0,
                  "model_usage": None}
        args = cli.parser().parse_args(["--change", "acme/app#3", "--security", "--forge-status"])
        with patch.object(cli, "execute", return_value=(report, 2)), patch.object(cli.forge_status, "post") as check, \
                patch.dict(os.environ, {"REVIEW_FORGE_STATUS": "1", "REVIEW_INLINE_COMMENTS": "1"}):
            result, _ = cli.run_request(args)
        check.assert_not_called()
        self.assertEqual((result["forge_status"], result["inline_publication"]), ("skipped", "skipped"))


class SecurityFixtureTests(Repository, unittest.TestCase):
    """Seed cases for the offline benchmark (#114), answered by a stubbed provider. Each case keeps the
    expected diagnoses beside the stubbed answer, so a harness can swap the stub for a real model and
    score scanners alone, the prompt alone and the hybrid on the same changes."""

    @unittest.skipUnless(shutil.which("shellcheck"), "ShellCheck is not installed")
    def test_each_shellcheck_candidate_is_what_shellcheck_reports(self):
        # A fixture that claims a scanner finding must hold one the scanner really reports at that line.
        for case in json.loads(FIXTURES.read_text()):
            for check in case.get("scanners", []):
                if check["tool"] != "shellcheck":
                    continue
                with self.subTest(case=case["name"]), tempfile.TemporaryDirectory() as tmp:
                    script = Path(tmp) / "script.sh"
                    script.write_text(case["head"][check["path"]])
                    out = subprocess.run(["shellcheck", "--norc", "-f", "json", str(script)], capture_output=True, text=True)
                    reported = {(f"SC{row['code']}", row["line"]) for row in json.loads(out.stdout)}
                    for row in check["findings"]:
                        self.assertIn((row["rule"], row["line"]), reported)

    def test_each_case_yields_its_expected_diagnoses(self):
        cases = json.loads(FIXTURES.read_text())
        self.assertGreaterEqual(len(cases), 3)
        for case in cases:
            with self.subTest(case=case["name"]):
                self.make_repo(case["base"], case["head"])
                if case.get("policy_on_default_branch"):
                    self.default_branch(self.base)
                self.scanned = case.get("scanners", [])
                self.answer.write_text(json.dumps(case["stub_answer"]))
                code, report = self.check()
                self.assertEqual(report["state"], "reviewed")
                self.assertEqual(sorted([f["path"], f["line"], f["severity"]] for f in report["findings"]),
                                 sorted(case["expected"]["findings"]))
                self.assertEqual({row["id"]: row["verdict"] for row in report["security"]["assessments"]},
                                 case["expected"]["candidates"])
                self.assertEqual(report["security"]["policy"]["state"], case["expected"]["policy"])


class SecurityPostTests(unittest.TestCase):
    def report(self, **changes):
        value = {"provider": "cursor", "state": "reviewed", "head": "a" * 40, "omitted": [], "checks": [],
                 "findings": [], "dropped": [], "estimated_input_tokens": 100, "max_input_tokens": 12000,
                 "security": {"policy": {"state": "absent", "path": security.POLICY_FILE}, "answered": True,
                              "candidates": [], "assessments": [], "scanners": [], "unsupported": [], "skipped": [],
                              "unseen": []}}
        value.update(changes)
        return value

    def test_the_policy_is_said_to_be_used_only_when_it_was(self):
        edited = dict(self.report()["security"], policy_edited=True)
        for policy, answered, used in (({"state": "absent"}, True, False), ({"state": "withheld"}, True, False),
                                       ({"state": "available", "base": "b" * 40}, False, False),
                                       ({"state": "available", "base": "b" * 40}, True, True)):
            with self.subTest(policy=policy["state"], answered=answered):
                text = "\n".join(security.comment(self.report(security=dict(edited, policy=policy, answered=answered))))
                self.assertEqual("the target's version was used" in text, used)
                self.assertEqual("the change's version was not applied." in text, not used)

    def test_unsent_candidates_are_counted_even_when_none_was_sent(self):
        unsent = [{"tool": "zizmor", "rule": f"R{n}", "path": "ci.yml", "line": n, "message": "m"} for n in (1, 2)]
        report = self.report(security=dict(self.report()["security"], candidates=[], candidates_omitted=2, unsent=unsent))
        text = "\n".join(security.comment(report))
        self.assertIn("2 more scanner candidates were not sent to the model.", text)
        self.assertIn("- [not sent, not assessed] ` zizmor ` ` R2 ` at ` ci.yml `:2", text)

    def test_a_security_review_ends_with_one_attribution_naming_version_and_model(self):
        from cursor_pr import receipt
        report = self.report(model_invocations=1, cache_hit=False, model_usage=None, full_input_tokens=100,
                             coverage={"changed": 1, "text": 1, "reviewed": 1, "skipped": 0, "excluded": 0, "no_text": 0},
                             agent_version="v0.11.0", models=["gpt-5"], provider_default_model=False)
        report["receipt"] = receipt.build(report)
        bodies = []
        with seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: bodies.append(args)):
            cli.publish("org/repo#7", "a" * 40, report, project=object(), state=Path("/state"))
        body = bodies[0][3]
        self.assertTrue(body.endswith("\n\nReview by [Assay PR Agent](https://pr-agent.assay.guide/) ` v0.11.0 ` · "
                                      "Cursor Agent ` gpt-5 `.\n"), body)
        self.assertEqual(body.count("pr-agent.assay.guide"), 1)

    def test_publish_posts_one_advisory_comment_for_the_head(self):
        bodies = []
        with seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: bodies.append(args)):
            cli.publish("org/repo#7", "a" * 40, self.report(), project=object(), state=Path("/state"))
        body = bodies[0][3]
        self.assertTrue(body.startswith("Cursor security review of " + "a" * 40 + "\nreviewed\n\nAdvisory: "))
        self.assertIn("No security findings in the reviewed scope. This is not a clean bill of health.", body)
        self.assertTrue(body.endswith(ATTRIBUTION + "\n"))
        # The reviewer reads its own comment as its own, not as discussion.
        self.assertTrue(context.is_review_summary(body))
        notes = [dict(body="/security-review"), dict(body=body), dict(body="/security-review missed one")]
        self.assertEqual(context.earlier_comments(notes), "## Comment 1\n/security-review missed one")

    def test_hostile_text_stays_inert_and_a_full_comment_fits(self):
        hostile = "@all [click](https://evil.example) `x`"
        issue = {"path": "a`b.py", "line": 1, "end_line": 2, "severity": "high", "title": hostile, "rule": hostile,
                 "message": hostile * 20, "uncertain": hostile}
        candidates = [{"id": f"C{i}", "tool": "zizmor", "rule": hostile, "path": "x" * 300, "line": i}
                      for i in range(1, security.MAX_CANDIDATES + 1)]
        report = self.report(findings=[issue] * security.MAX_FINDINGS, omitted=["y" * 300] * 200, security=dict(
            self.report()["security"], candidates=candidates,
            assessments=[{"id": row["id"], "verdict": "uncertain", "reason": hostile * 9} for row in candidates],
            scanners=[{"tool": "zizmor", "path": "z" * 300, "state": "could-not-check", "reason": hostile}] * 100,
            skipped=["s" * 300] * 100))
        text = "\n".join(security.comment(report, receipt_lines=["Receipt: x.", "Coverage: y."])) + "\n"
        self.assertLessEqual(len(text.encode("utf-8")), security.MAX_COMMENT_BYTES)
        self.assertIn("Receipt: x.", text)
        for line in text.splitlines():
            if "evil.example" in line:
                self.assertRegex(line, r"`+ [^`]*@all \[click\]\(https://evil\.example\)")
        self.assertIn("additional rows omitted to fit the comment limit.", text)

    def test_findings_take_the_room_other_sections_leave_and_keep_their_order(self):
        issue = {"path": "app.py", "line": 1, "end_line": 1, "severity": "high", "title": "t" * 160,
                 "rule": "r" * 240, "message": "m" * 600, "uncertain": "u" * 400}
        report = self.report(findings=[dict(issue, line=n, end_line=n) for n in range(1, security.MAX_FINDINGS + 1)],
                             security=dict(self.report()["security"], scanners=[
                                 {"tool": "zizmor", "path": "ci.yml", "state": "clean", "source": "local", "findings": 0}]))
        text = "\n".join(security.comment(report))
        self.assertEqual(len(re.findall(r"^- \[High\]", text, re.M)), security.MAX_FINDINGS)
        self.assertNotIn("omitted to fit", text)
        # When rows must go, they go from the end: a later, shorter row never jumps a longer one.
        self.assertEqual(security.rows_within(["a" * 200, "b"], 250), ["2 additional rows omitted to fit the comment limit."])
        self.assertEqual(security.rows_within(["a" * 200, None], 250),
                         ["1 rows left out: they held text the forge does not publish.",
                          "1 additional rows omitted to fit the comment limit."])

    def test_unsent_diagnostics_get_only_the_room_coverage_leaves(self):
        unsent = [{"tool": "zizmor", "rule": "r" * 80, "path": "u" * 200, "line": n, "message": "m"} for n in range(300)]
        scanners = [{"tool": "hadolint", "path": f"Dockerfile.{n}", "state": "could-not-check", "reason": "scanner failed"}
                    for n in range(20)]
        report = self.report(security=dict(self.report()["security"], unsent=unsent, candidates_omitted=300,
                                           scanners=scanners, skipped=[f"skipped/{n}.py" for n in range(20)]))
        text = "\n".join(security.comment(report))
        self.assertLessEqual(len(text.encode("utf-8")), security.MAX_COMMENT_BYTES)
        # Every scanner that failed and every file left out is named; the unsent rows take what is left.
        for n in range(20):
            self.assertIn(f"` Dockerfile.{n} `: ` could not check (scanner failed) `", text)
            self.assertIn(f"- Not reviewed (token limit): ` skipped/{n}.py `", text)
        self.assertIn("300 more scanner candidates were not sent to the model.", text)
        self.assertIn("[not sent, not assessed]", text)
        self.assertRegex(text, r"\d+ additional rows omitted to fit the comment limit\.")
        self.assertLess(text.index("skipped/19.py"), text.index("[not sent, not assessed]"))

    def test_unsent_diagnostics_never_take_room_from_a_full_comment(self):
        def findings(length):
            return [{"path": "app.py", "line": n, "end_line": n, "severity": "high", "title": "t", "rule": "r",
                     "message": "m" * length, "uncertain": "u"} for n in range(1, security.MAX_FINDINGS + 1)]
        def report(length, unsent=()):
            return self.report(findings=findings(length), security=dict(
                self.report()["security"], unsent=list(unsent), candidates_omitted=1))

        def fits(length):
            return "omitted to fit" not in "\n".join(security.comment(report(length)))
        # The longest findings that all fit when the unsent rows are only counted, found by bisection.
        low, high = 1, 4000
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if fits(middle) else (low, middle - 1)
        unsent = [{"tool": "zizmor", "rule": "r", "path": "ci.yml", "line": 1, "message": "m"}]
        report = report(low, unsent)
        text = "\n".join(security.comment(report))
        self.assertEqual(len(re.findall(r"^- \[High\]", text, re.M)), security.MAX_FINDINGS)
        self.assertNotIn("Diagnostics not sent to the model", text)
        self.assertIn("1 more scanner candidates were not sent to the model.", text)
        self.assertLessEqual(len(text.encode("utf-8")), security.MAX_COMMENT_BYTES)

    def test_rows_holding_text_the_forge_refuses_are_left_out_not_the_comment(self):
        issue = {"path": "app.py", "line": 1, "end_line": 1, "severity": "low", "title": "Mail ops@example.org",
                 "rule": "r", "message": "m", "uncertain": "none"}
        text = "\n".join(security.comment(self.report(findings=[issue])))
        self.assertNotIn("ops@example.org", text)
        self.assertIn("1 rows left out: they held text the forge does not publish.", text)

    def test_a_security_report_posts_no_check_and_no_inline_comment(self):
        report = self.report(cursor_invocations=1, cursor_usage=None, findings=[
            {"path": "app.py", "line": 1, "end_line": 1, "title": "t", "message": "m", "rule": "r", "uncertain": "u",
             "evidence": "verified"}])
        args = cli.parser().parse_args(["--change", "acme/app#3", "--security", "--forge-status", "--post"])
        with patch.object(cli, "execute", return_value=(report, 0)), patch.object(cli, "publish"), \
                patch.object(cli.forge_status, "post") as check, patch.object(cli.inline, "post") as inline_post, \
                patch.dict(os.environ, {"REVIEW_FORGE_STATUS": "1", "REVIEW_INLINE_COMMENTS": "1"}):
            result, code = cli.run_request(args)
        check.assert_not_called()
        inline_post.assert_not_called()
        self.assertEqual((result["forge_status"], result["inline_publication"], code), ("skipped", "skipped", 0))
        self.assertEqual(result["publication"], "posted-or-already-present")


class SecurityRequestTests(unittest.TestCase):
    """The poller's side: /security-review is answered only in projects that enable it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        row = dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=tmp.name)
        self.off = project_from(row)
        self.on = project_from(dict(row, security_review=True))
        self.since = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def note(self, comment, body, **changes):
        return dict(dict(authorId=7, databaseId=comment, authorType="User", body=body,
                         createdAt="2026-07-01T00:00:00+00:00", updatedAt="2026-07-01T00:00:00+00:00",
                         url=f"{self.on.change_url(3)}#issuecomment-{comment}"), **changes)

    def test_the_project_setting_is_a_boolean_and_off_by_default(self):
        self.assertFalse(self.off.security_review)
        for value in ("yes", 1, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "security_review"):
                project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                  checkout=str(self.state), security_review=value))

    def test_security_cloudflare_is_a_separate_boolean_and_off_by_default(self):
        self.assertIs(self.off.security_cloudflare, False)
        self.assertIs(self.on.security_cloudflare, False)
        row = dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=str(self.state))
        project = project_from(dict(row, security_cloudflare=True))
        self.assertIs(project.security_cloudflare, True)
        self.assertIs(project.security_review, False)
        for value in ("yes", 1, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "security_cloudflare"):
                project_from(dict(row, security_cloudflare=value))

    def test_only_an_exact_unedited_comment_from_a_requester_in_an_enabled_project_is_a_request(self):
        self.assertTrue(discovery.is_request(self.on, 3, self.note(81, "/security-review"), self.since))
        self.assertTrue(discovery.is_request(self.on, 3, self.note(82, " /security-review\n"), self.since))
        self.assertFalse(discovery.is_request(self.off, 3, self.note(83, "/security-review"), self.since))
        for name, note in (("discussion", self.note(84, "/security-review please")),
                           ("edited", self.note(85, "/security-review", updatedAt="2026-07-02T00:00:00+00:00")),
                           ("stranger", self.note(86, "/security-review", authorId=8)),
                           ("bot", self.note(87, "/security-review", authorType="Bot"))):
            with self.subTest(name=name):
                self.assertFalse(discovery.is_request(self.on, 3, note, self.since))

    def test_a_request_is_queued_as_its_own_kind_and_ignored_where_disabled(self):
        notes = [self.note(81, "/review"), self.note(82, "/security-review")]
        for project, kinds in ((self.on, [(), ("security",)]), (self.off, [()])):
            with self.subTest(enabled=project.security_review):
                state = self.state / str(project.security_review)
                state.mkdir()
                jobs, ran = Jobs(state), []
                with patch.object(discovery, "open_changes", return_value=([3], True)), \
                        patch.object(discovery, "comment_threads", return_value=({3: notes}, True)):
                    cycle({project.key: project}, state, jobs, {project.key: self.since},
                          lambda project, number, state, *kind: ran.append(kind) or "reviewed")
                self.assertEqual(ran, kinds)

    def test_the_child_gets_the_security_flag_budget_and_project_setting_and_nothing_of_a_tier(self):
        done = json.dumps({"state": "reviewed", "publication": "posted-or-already-present"}).encode()
        settings = {"REVIEW_MAX_INPUT_TOKENS": "4000", "REVIEW_SECURITY_MAX_INPUT_TOKENS": "9000",
                    "REVIEW_MAX_FINDINGS": "2", "REVIEW_PRE_EXISTING_ADVISORIES": "1", "REVIEW_HISTORY_SIGNALS": "1"}
        cloudflare_on = project_from(dict(provider="github", url="https://github.com/acme/app",
                                          requester_ids=[7], checkout=str(self.state),
                                          security_review=True, security_cloudflare=True))
        for project, cloudflare_enabled in ((self.on, False), (cloudflare_on, True)):
            with self.subTest(security_cloudflare=cloudflare_enabled):
                with patch.dict(os.environ, settings), patch("cursor_pr.poll.supervised", return_value=done) as run, \
                        patch("cursor_pr.poll.history.interval", return_value=0):
                    self.assertEqual(run_review(project, 3, self.state, "security"), "reviewed")
                argv = run.call_args.args[0]
                self.assertIn("--security", argv)
                for absent in ("--tier", "--max-findings", "--pre-existing-advisories", "--visual", "--history-signals"):
                    self.assertNotIn(absent, argv)
                self.assertEqual(argv[argv.index("--max-input-tokens") + 1], "9000")
                forwarded = json.loads(run.call_args.kwargs["env"]["REVIEW_FORGE_PROJECT"])
                self.assertIs(forwarded["security_review"], True)
                self.assertIs(forwarded["security_cloudflare"], cloudflare_enabled)
                child_project = project_from(forwarded)
                self.assertTrue(child_project.security_review)
                self.assertIs(child_project.security_cloudflare, cloudflare_enabled)

    def test_a_child_in_a_disabled_project_refuses_before_any_forge_read(self):
        args = cli.parser().parse_args(["--change", "acme/app#3", "--security", "--max-input-tokens", "100"])
        args.forge_project = self.off
        with patch.object(cli, "forge_change") as read, \
                self.assertRaisesRegex(source.ReviewError, "not enabled for this project"):
            cli.execute(args)
        read.assert_not_called()

    def test_a_failed_request_is_told_to_post_its_own_command_again(self):
        jobs, posted = Jobs(self.state), []
        jobs.enqueue(self.on.key, 3, 82, acknowledge=True, tier="security")
        jobs.finish(jobs.next(), "failed")
        ack = acknowledge.Acknowledgement(jobs, self.state)
        with patch.object(acknowledge, "run_forge", return_value=dict(headSha="a" * 40)), \
                patch.object(acknowledge, "remove"), \
                patch.object(acknowledge, "post_comment", side_effect=lambda *args, **kwargs: posted.append(args[3])):
            ack.finished(self.on, 3, 82, "failed")
        self.assertEqual(re.findall(r"`(/[\w-]+)`", posted[0]), ["/security-review"])

    def test_help_lists_the_command(self):
        self.assertIn("- `/security-review`: Advisory security review", discovery.help_text())


if __name__ == "__main__":
    unittest.main()
