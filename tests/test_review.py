import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from markdown_it import MarkdownIt

from cursor_pr import checks, cli, engine, publication, source
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        (self.root/"example.sh").write_text('#!/bin/sh\necho $argument\n')
        self.git("add", "example.sh")
        self.git("commit", "-qm", "change")
        self.head = self.git("rev-parse", "HEAD")
        self.calls = self.root/"calls"
        self.shim = self.root/"cursor-agent"
        issues = [{"relevant_file":"example.sh","start_line":2,"end_line":2,
                   "issue_header":"Argument splitting","issue_content":"Whitespace splits the argument."}]
        envelope = {"type":"result","subtype":"success","is_error":False,
                    "result":json.dumps({"review":{"key_issues_to_review":issues}})}
        self.shim.write_text("#!/usr/bin/env python3\nimport json,os,pathlib,sys\n"
            "assert sys.argv[1:5]==['-p','--mode=ask','--output-format','json']\n"
            "assert json.loads(pathlib.Path('.cursor/cli.json').read_text())['permissions']['allow']==[]\n"
            "prompt = sys.stdin.read()\n"
            "assert sys.argv[5:] in ([], ['--trust'], ['--trust', '--model', sys.argv[-1]])\n"
            "assert 'SC2086' in prompt and 'example.sh' in prompt\n"
            "assert 'GH_TOKEN' not in os.environ and not pathlib.Path('.git').exists()\n"
            f"with open({str(self.calls)!r}, 'a') as f: f.write('call\\n')\n"
            f"print({json.dumps(envelope)!r})\n")
        self.shim.chmod(0o700)
        env = patch.dict(os.environ, {"PATH":str(self.root)+os.pathsep+os.environ["PATH"],"GH_TOKEN":"fixture",
                                      "REVIEW_STATE_DIR":str(self.root/"state")})
        env.start()
        self.addCleanup(env.stop)
        # Tests exercise the saved and default budgets; a shell REVIEW_MAX_INPUT_TOKENS would win over both.
        for name in ("REVIEW_MAX_INPUT_TOKENS", *cli.FINDINGS_SETTINGS.values()):
            os.environ.pop(name, None)

    def git(self, *args):
        return subprocess.check_output(["git","-c","user.name=Test","-c","user.email=test@example.org",
                                        *args],cwd=self.root,text=True).strip()

    def check(self,*args):
        argv = ["cursor-review","--repo",str(self.root),"--cache-dir",str(self.root/"cache"),*args]
        out = io.StringIO()
        with patch("sys.argv",argv),contextlib.redirect_stdout(out):
            code = cli.main()
        return code,json.loads(out.getvalue())

    def test_published_qualgen_actions_and_coverage_keep_repository_text_literal(self):
        path = "src/[@owner]`draft`.py"
        detail = "often changed alongside **notes** @maintainer\n[cited evidence](https://example.test)"
        advisory = {"path": path, "kind": "coupling-partner", "detail": detail}
        mined = "a" * 40
        result = {"state": "partial", "history_head": mined, "advisories": [advisory],
                  "unscreened": ["new.py", "generated.py"]}
        with patch.object(cli.history, "screen", return_value=result):
            code, report = self.check("--base", self.base, "--estimate", "--qualgen-store", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(report["qualgen"], result)

        def publish(history_result):
            with seams.seam("post_comment", publication) as post:
                cli.publish("example/repo#1", self.head, dict(report, qualgen=history_result))
            return MarkdownIt("commonmark").render(post.call_args.args[3])

        comment = publish(result)
        self.assertIn("mined commit " + mined[:12], comment)
        self.assertEqual(comment.count("History screening was partial."), 1)
        self.assertIn("could not screen 2 selected files", comment)
        self.assertNotIn("generated.py", comment)
        self.assertIn("<strong>Check related files.</strong>", comment)
        self.assertIn(f"<code>{path}</code>", comment)
        self.assertIn(f"<code>{' '.join(detail.splitlines())}</code>", comment)
        self.assertNotIn('<a href="https://example.test">', comment)
        self.assertEqual(report["qualgen"], result)

        unavailable = dict(result, state="unavailable", advisories=[], unscreened=[])
        comment = publish(unavailable)
        self.assertIn("Qualgen history unavailable for this review.", comment)
        self.assertIn("mined commit " + mined[:12], comment)
        clean = dict(unavailable, state="complete")
        self.assertIn("History screening completed with no advisories", publish(clean))

    def test_budget_and_reuse(self):
        args = ["--base",self.base]
        self.assertEqual(self.check(*args,"--estimate")[1]["state"],"estimate")
        self.assertEqual(self.check(*args,"--max-input-tokens","1")[1]["state"],"over-budget")
        self.assertFalse(self.calls.exists())
        code,result = self.check(*args)
        self.assertEqual(code,0,result)
        self.assertEqual(result["findings"][0]["line"],2)
        self.assertTrue(self.check(*args)[1]["cache_hit"])
        self.assertEqual(self.calls.read_text().splitlines(),["call"])
        # The messages are part of the prompt: a new head with the same patch and message
        # reuses the result, and a different message would be a different review.
        self.git("commit", "--amend", "--no-edit", "-q", "--date", "2001-02-03T04:05:06Z")
        self.assertTrue(self.check(*args)[1]["cache_hit"])
        self.assertFalse(self.check(*args, "--model", "another-model")[1]["cache_hit"])
        self.assertEqual(self.calls.read_text().splitlines(), ["call", "call"])

    def test_scanner_marks_an_equivalent_shifted_warning_without_hiding_it(self):
        script = self.root / "example.sh"
        tail = "# Padding outside the changed hunk.\n" * 20 + "echo $later\n"
        old_source = "#!/bin/sh\necho $argument\n" + tail
        script.write_text(old_source)
        self.git("add", "example.sh")
        self.git("commit", "-qm", "Add a distant scanner warning")
        old_head = self.git("rev-parse", "HEAD")
        script.write_text("#!/bin/sh\n# The existing warning moves.\necho $argument\necho $new\n" + tail)
        self.git("add", "example.sh")
        self.git("commit", "-qm", "Add another argument")
        warning = {"code": 2086, "column": 6, "endColumn": 8, "level": "info", "message": "Quote the argument."}
        shifted = dict(warning, line=3, endLine=3)
        new = dict(warning, line=4, endLine=4)
        previous = dict(warning, line=2, endLine=2)
        distant = dict(warning, line=25, endLine=25)
        distant_previous = dict(warning, line=23, endLine=23)
        for old, expected in (([previous], [3]), ([dict(previous, level="style")], [])):
            with self.subTest(previous=old):
                with patch.object(checks.shutil, "which", return_value="/scanner"), \
                     patch.object(checks, "scan_blob", side_effect=[[shifted, new, distant], [*old, distant_previous]]) as scan, \
                     patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}):
                    code, report = self.check("--base", old_head)
                check, = report["checks"]
                self.assertEqual(code, 0)
                self.assertEqual([row["line"] for row in check["findings"]], [3, 4, 25])
                self.assertEqual([row["line"] for row in check["findings"] if row.get("baseline_match")], [*expected, 25])
                self.assertEqual([row["line"] for row in check["findings"] if row.get("shown_to_model")], expected)
                self.assertEqual(check["existing_findings"], 1 + len(expected))
                self.assertEqual([call.args[2] for call in scan.call_args_list],
                                 [script.read_bytes(), old_source.encode()])
                if expected:
                    change = source.local_change(self.root, old_head, "HEAD")
                    self.assertIn('"baseline_match": true', engine.pack(change.files, [check])[0])
                    with seams.seam("post_comment", publication) as post:
                        cli.publish("example/repo#1", change.head, report)
                    body = post.call_args.args[3]
                    self.assertIn("Scanner diagnostics also reported on the base: 1.", body)
                    self.assertIn(":4 ", body)
                    self.assertIn(":25 ", body)
                    self.assertNotIn(":3 ", body)
                    with seams.seam("post_comment", publication) as post:
                        cli.publish("example/repo#1", change.head, dict(report, state="degraded"))
                    self.assertIn(":3 ", post.call_args.args[3])
        with patch.object(checks.shutil, "which", return_value="/scanner"), \
             patch.object(checks, "scan_blob", side_effect=[[shifted, new], source.ReviewError("base unavailable")]):
            code, report = self.check("--base", old_head, "--estimate")
        self.assertEqual(code, 0)
        self.assertEqual([row["line"] for row in report["checks"][0]["findings"]], [3, 4])
        self.assertNotIn("existing_findings", report["checks"][0])

    def test_opt_in_advisory_separates_identical_base_issue_from_a_new_regression(self):
        script = self.root / "example.sh"
        script.write_text("#!/bin/sh\n# Shift the existing diagnostic.\necho $argument\necho $new\n")
        self.git("add", "example.sh")
        self.git("commit", "-qm", "Introduce another unquoted argument")
        head = self.git("rev-parse", "HEAD")
        old = dict(code=2086, column=6, endColumn=8, level="info", message="Quote the argument.", line=2, endLine=2)
        current = [dict(old, line=3, endLine=3), dict(old, line=4, endLine=4)]

        def estimate(*options, old_results=(old,)):
            with patch.object(checks.shutil, "which", return_value="/scanner"), \
                 patch.object(checks, "scan_blob", side_effect=[current, old_results]), \
                 patch.object(engine, "invoke") as invoke:
                code, report = self.check("--base", self.head, "--estimate", *options)
                self.assertEqual(code, 0)
                invoke.assert_not_called()
                return report

        original = estimate()
        result = estimate("--pre-existing-advisories")
        # The scanner advisories add no model tokens: the only addition is the model lane's own request.
        model_lane = result["pre_existing_model_advisories"]
        self.assertEqual(model_lane["state"], "planned")
        self.assertEqual(original["estimated_input_tokens"] + model_lane["estimated_input_tokens"],
                         result["estimated_input_tokens"])
        self.assertEqual(original["checks"], result["checks"])
        lane = result["pre_existing_advisories"]
        self.assertEqual(lane["omitted"], {})
        item, = lane["items"]
        self.assertEqual(item["exact_source"], "echo $argument")
        self.assertEqual(item["base"], {"commit": self.head, "line": 2, "end_line": 2})
        self.assertEqual(item["head"], {"commit": head, "line": 3, "end_line": 3})
        self.assertFalse(result["checks"][0]["findings"][1].get("baseline_match"))
        with seams.seam("post_comment", publication) as post:
            cli.publish("example/repo#1", head, result)
        self.assertIn("Pre-existing scanner advisories: 1", post.call_args.args[3])
        self.assertIn("at base line 2 and head line 3", post.call_args.args[3])
        self.assertNotIn("echo $argument", post.call_args.args[3])
        unavailable = estimate("--pre-existing-advisories", old_results=source.ReviewError("base check failed"))
        self.assertEqual(unavailable["pre_existing_advisories"]["omitted"], {"baseline comparison unavailable": 1})

    def test_a_base_scanner_timeout_counts_as_one_advisory_omission(self):
        file = source.File("script.sh", "@@ -1 +1,2 @@\n+#!/bin/sh\n echo $value\n", "modified")
        baseline, head = b"echo $value\n", b"#!/bin/sh\necho $value\n"
        elapsed = 0

        def scan(tool, args, content, timeout=20):
            nonlocal elapsed
            if content == baseline:
                elapsed += timeout
                raise subprocess.TimeoutExpired(tool, timeout)
            return [{"code": 2086, "line": 2, "message": "Quote the argument."}]

        result = {"items": [], "cap": 3, "omitted": cli.Counter()}
        with patch.object(checks.time, "monotonic", side_effect=lambda: elapsed), \
             patch.object(checks, "BASE_SCAN_SECONDS", 5), \
             patch.object(checks.shutil, "which", return_value="/scanner"), \
             patch.object(checks, "blob", side_effect=[head, baseline]), \
             patch.object(checks, "scan_blob", side_effect=scan):
            checks.scan_files(self.root, "head", [file], base="base", advisories=result)
        self.assertEqual(result["omitted"], {"baseline scanner timeout": 1})

    def test_unavailable_head_comparison_is_disclosed(self):
        file = source.File("script.sh", "@@ -1 +1 @@\n-true\n+false\n", "modified")
        result = {"items": [], "cap": 3, "omitted": cli.Counter()}
        with patch.object(checks.shutil, "which", return_value="/scanner"), patch.object(checks, "blob", return_value=None):
            checks.scan_files(self.root, "head", [file], base="base", advisories=result)
        self.assertEqual(result["omitted"], {"unavailable head comparison": 1})

    def test_omitted_patch_is_reported_even_if_head_scanner_can_run(self):
        selected = [source.File("script.sh", "", "modified", absent=absent) for absent in (True, False)]
        for file in selected:
            result = {"items": [], "cap": 3, "omitted": cli.Counter()}
            with patch.object(checks.shutil, "which", return_value="/scanner"), \
                 patch.object(checks, "blob", return_value=b"echo $value\n"), \
                 patch.object(checks, "scan_blob", return_value=[{"code": 2086, "line": 1, "message": "Quote."}]):
                checks.scan_files(self.root, "head", [file], base="base", advisories=result)
            self.assertEqual(result["omitted"], {"unavailable patch": 1})

    def test_baseline_budget_excludes_time_spent_scanning_head(self):
        diff = "@@ -1 +1,2 @@\n+#!/bin/sh\n echo $value\n"
        files = [source.File(path, diff, "modified") for path in ("first.sh", "second.sh")]
        old, head = b"echo $value\n", b"#!/bin/sh\necho $value\n"
        elapsed = 0
        calls = []

        def scan(tool, args, content, timeout=20):
            nonlocal elapsed
            calls.append(content)
            elapsed += 16 if content == head else 3
            return [{"line": 2 if content == head else 1, "code": 2086, "message": "Quote the argument."}]

        with patch.object(checks.time, "monotonic", side_effect=lambda: elapsed), \
             patch.object(checks.shutil, "which", return_value="/scanner"), \
             patch.object(checks, "blob", side_effect=[head, old, head, old]), \
             patch.object(checks, "scan_blob", side_effect=scan):
            results = checks.scan_files(self.root, "head", files, base="base")
        self.assertEqual(calls, [head, old, head, old])
        self.assertEqual([check["existing_findings"] for check in results], [1, 1])

    def test_baseline_stops_preparing_candidates_at_the_deadline(self):
        file = source.File("script.sh", "@@ -1 +1,2 @@\n+#!/bin/sh\n echo $value\n", "modified")
        warning = {"line": 2, "code": 2086, "message": "Quote the argument."}
        elapsed = 0

        def map_line(*args):
            nonlocal elapsed
            elapsed += 2
            return 1

        with patch.object(checks.time, "monotonic", side_effect=lambda: elapsed), \
             patch.object(checks, "base_line", side_effect=map_line) as mapping, \
             patch.object(checks, "scan_blob") as scan:
            matches = checks.baseline_matches(file, [warning] * 10, b"#!/bin/sh\necho $value\n",
                                              b"echo $value\n", "shellcheck", [], 3)
        self.assertFalse(matches)
        self.assertEqual(mapping.call_count, 2)
        scan.assert_not_called()

    def test_baseline_git_reads_share_the_remaining_budget(self):
        with patch.object(checks.time, "monotonic", side_effect=[0, 3]), \
             patch.object(checks, "git", side_effect=[b"4", b"text"]) as git:
            self.assertEqual(checks.blob(self.root, "base", "file.sh", deadline=5), b"text")
        self.assertEqual([call.kwargs["timeout"] for call in git.call_args_list], [5, 2])

    def test_actionlint_baseline_maps_related_locations(self):
        old = b"jobs:\n  build: {}\n  build: {}\n"
        head = b"# Shift the whole file\n" + old
        file = source.File(".github/workflows/ci.yml", "@@ -1,3 +1,4 @@\n+# Shift the whole file\n"
                           " jobs:\n   build: {}\n   build: {}\n", "modified")
        existing = {"line": 3, "column": 3, "kind": "syntax", "message": "previously defined at line:2,col:3"}
        shifted = dict(existing, line=4, message="previously defined at line:3,col:3")
        with patch.object(checks, "scan_blob", return_value=[existing]):
            self.assertEqual(checks.baseline_matches(file, [shifted], head, old, "actionlint", [], float("inf")), {0})

    def test_budget_comes_from_saved_setup_unless_overridden(self):
        bundle = self.root/"state/.review-setup-fixture"
        bundle.mkdir(parents=True)
        settings = bundle/"settings.json"
        settings.write_text(json.dumps({"settings": {"REVIEW_MAX_INPUT_TOKENS": "1"}, "projects": [], "secrets": {}}))
        (self.root/"state/setup").symlink_to(bundle.name)
        args = ["--base", self.base]
        self.assertEqual(self.check(*args)[1]["state"], "over-budget")
        self.assertEqual(self.check(*args, "--max-input-tokens", "1000000", "--estimate")[1]["state"], "estimate")
        with patch.dict(os.environ, {"REVIEW_MAX_INPUT_TOKENS": "1000000"}):
            self.assertEqual(self.check(*args, "--estimate")[1]["state"], "estimate")
        settings.write_text(json.dumps({"settings": {}, "projects": [], "secrets": {}}))
        self.assertEqual(self.check(*args, "--estimate")[1]["max_input_tokens"], 6000)
        settings.write_text(json.dumps({"settings": {"REVIEW_MAX_INPUT_TOKENS": "bad"}, "projects": [], "secrets": {}}))
        out = io.StringIO()
        with patch("sys.argv", ["cursor-review", "--repo", str(self.root), "--base", self.base]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(), 2)
        self.assertIn("REVIEW_MAX_INPUT_TOKENS must be an integer from 1 to 9223372036854775807", out.getvalue())

    def test_go_coverage_and_gate(self):
        report = self.root/"go.json"
        row = dict(path="example.go", line=4, rule="unused", analyzer="lint", disposition="new")
        value = dict(schema="go-analysis/v1", source_sha=self.head, state="complete", errors=[],
                     coverage=[{"state": "complete"}], expected_scans=1, findings=[row],
                     totals=dict(new=1, worsened=0, existing=0, resolved=0), gate="fail", exit_code=1)
        report.write_text(json.dumps(value))
        self.assertEqual(cli.go_report(report, self.head)["findings"], [row])
        for mismatched in [dict(expected_scans=2), dict(exit_code=0), dict(coverage=[{"state":"could-not-check"}])]:
            report.write_text(json.dumps(dict(value, **mismatched)))
            self.assertEqual(cli.go_report(report, self.head)["state"], "could-not-check")

    def test_malformed_go_report_is_could_not_check(self):
        report = self.root/"go.json"
        row = dict(path="example.go", line=4, rule="unused", analyzer="lint", disposition="new")
        value = dict(schema="go-analysis/v1", source_sha=self.head, state="complete", errors=[],
                     coverage=[{"state": "complete"}], expected_scans=1, findings=[row],
                     totals=dict(new=1, worsened=0, existing=0, resolved=0), gate="fail", exit_code=1)
        unchecked = {"tool": "go-analysis", "state": "could-not-check", "findings": [],
                     "reason": "Could not read a valid Go analysis report"}
        no_line = {k: v for k, v in row.items() if k != "line"}
        for malformed in [[value], "report", dict(value, findings=["x"]), dict(value, findings=[no_line]),
                          dict(value, findings=[no_line], totals={}),
                          dict(value, findings=[dict(row, disposition=["new"])]), dict(value, findings={"x": 1}),
                          dict(value, coverage=["s"]), dict(value, expected_scans="1"),
                          {k: v for k, v in dict(value, findings=[no_line]).items() if k != "expected_scans"}]:
            with self.subTest(malformed=malformed):
                report.write_text(json.dumps(malformed))
                self.assertEqual(cli.go_report(report, self.head), unchecked)
        for malformed in [b"{", b"\xff", b"[" * 100_000, json.dumps(dict(value, findings=[
                dict(row, disposition="bogus"), dict(row, disposition=5)])).encode()]:
            with self.subTest(malformed=malformed[:20]):
                report.write_bytes(malformed)
                self.assertEqual(cli.go_report(report, self.head), unchecked)
        # A failed or partial run is incomplete, not malformed, whatever it left in its findings.
        incomplete = {k: v for k, v in unchecked.items() if k != "reason"}
        for partial in [dict(value, state="failed", findings=None, coverage=None),
                        dict(value, expected_scans=2, findings=[no_line]),
                        dict(value, coverage=[{"state": "failed"}], findings=["x"])]:
            with self.subTest(partial=partial):
                report.write_text(json.dumps(partial))
                self.assertEqual(cli.go_report(report, self.head), incomplete)
        report.write_text(json.dumps(dict(value, findings=[no_line])))
        code, result = self.check("--base", self.base, "--go-report", str(report))
        self.assertIn(unchecked, result["checks"], result)

    def test_ci_refs(self):
        event = self.root/"event"
        event.write_text(json.dumps({"pull_request":{"head":{"sha":self.head},"base":{"sha":self.base}}}))
        for env in [{"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"pull_request","GITHUB_EVENT_PATH":str(event)},
                    {"CI_PIPELINE_SOURCE":"merge_request_event","CI_MERGE_REQUEST_DIFF_BASE_SHA":self.base,
                     "CI_COMMIT_SHA":self.head},
                    {"CI_PIPELINE_SOURCE":"merge_request_event","CI_MERGE_REQUEST_DIFF_BASE_SHA":self.base,
                     "CI_MERGE_REQUEST_EVENT_TYPE":"merged_result","CI_COMMIT_SHA":"0"*40,
                     "CI_MERGE_REQUEST_SOURCE_BRANCH_SHA":self.head}]:
            with patch.dict(os.environ,env):
                code,report = self.check("--ci")
                self.assertEqual((code,report["head"]),(0,self.head),report)
        self.assertEqual(len(self.calls.read_text().splitlines()),1)

    def test_a_file_that_becomes_a_directory_is_reviewed_locally_and_in_ci(self):
        # The file's own patch must not take in the diff of the files under the new directory.
        path = self.root/"config[old]"
        path.write_text("before = 1\n")
        self.git("add", "--", path.name)
        self.git("commit", "-qm", "file")
        base = self.git("rev-parse", "HEAD")
        path.unlink()
        path.mkdir()
        (path/"option.py").write_text("after = 1\n")
        self.git("add", "-A", "--", path.name)
        self.git("commit", "-qm", "directory")
        head = self.git("rev-parse", "HEAD")
        # Git settings in the environment must not turn the exact pathspecs back into plain names.
        for env in ({}, {"GIT_LITERAL_PATHSPECS": "1"}, {"GIT_ICASE_PATHSPECS": "1"}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                files = source.local_change(self.root, base, head).files
                self.assertEqual([(f.path, f.status) for f in files],
                                 [(path.name, "D"), (f"{path.name}/option.py", "A")])
                self.assertIn("-before = 1", files[0].patch)
                self.assertNotIn("after = 1", files[0].patch)
                self.assertIn("+after = 1", files[1].patch)
        event = self.root/"event"
        event.write_text(json.dumps({"pull_request":{"head":{"sha":head},"base":{"sha":base}}}))
        ci = {"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"pull_request","GITHUB_EVENT_PATH":str(event)}
        for args, env in ((["--base", base, "--head", head], {}), (["--ci"], ci)):
            with self.subTest(args=args), patch.dict(os.environ, env):
                code, report = self.check(*args, "--estimate")
                self.assertEqual((code, report["state"]), (0, "estimate"), report)

    def forge_fixture(self, provider):
        from cursor_pr.config import project_from
        project = project_from(dict(provider=provider, url=f"https://{provider}.com/org/repo",
                                    checkout=str(self.root), requester_ids=[1]))
        files = {"headSha": self.head, "complete": True, "changedFiles": 1, "files": [{
            "filename": "example.sh", "patchAbsent": False, "status": "added",
            "patch": "@@ -0,0 +1,2 @@\n+#!/bin/sh\n+echo $argument\n"}]}
        detail = {"url": project.change_url(1), "headSha": self.head, "state": "open",
                  "baseRef": "main", "changedFiles": 1}
        return project, [detail, files, detail]

    def test_forge_read_and_post_arguments(self):
        from unittest.mock import Mock
        branch = Mock()
        branch.json.return_value = {"name": "main", "commit": {"id": "b" * 40}}
        for provider in ("github", "gitlab"):
            project, reads = self.forge_fixture(provider)
            with patch.object(cli, "load_config", return_value={project.key: project}), \
                 patch.object(cli, "forge_credentials"), \
                 patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}), \
                 patch.object(source, "run_forge", side_effect=reads) as read, \
                 patch.object(source, "reviewer_token", return_value="fixture"), \
                 patch.object(source.httpx, "get", return_value=branch) as http, \
                 seams.seam("post_comment", publication) as post:
                code, result = self.check("--change", "org/repo#1", "--post")
            self.assertEqual(code, 0, result)
            self.assertEqual(result["source"], project.change_url(1))
            self.assertEqual([call.args[0] for call in read.call_args_list],
                             ["change", "change-files", "change-with-description"])
            self.assertTrue(all(call.args[1] == project and call.kwargs["numbers"] == [1]
                                for call in read.call_args_list))
            self.assertEqual(post.call_args.args[:3], (project, 1, self.head))
            # Only a merge request needs its target branch read for the base commit.
            self.assertEqual(http.call_count, 2 if provider == "gitlab" else 0)

    def test_forge_summary_includes_sibling_contract_evidence_without_model_context(self):
        project, (first, files, last) = self.forge_fixture("github")
        config = cli.contracts.CONFIG
        files["files"].append({"filename": config, "patchAbsent": False, "status": "added",
                               "patch": '@@ -0,0 +1 @@\n+{"properties": {}}\n'})
        for row in (first, files, last):
            row["changedFiles"] = 2
        sibling_head = "b" * 40
        consumer_path = "service.schema.json"
        contracts_result = {
            "advisories": [{"producer": 1, "producer_head": self.head, "consumer": 2, "consumer_head": sibling_head,
                            "key": "region", "consumer_path": consumer_path, "consumer_pointer": "/$ref"}],
            "stale": 0, "unavailable": 0, "capped": False,
        }
        with patch.object(cli, "load_config", return_value={project.key: project}), \
             patch.object(cli, "forge_credentials"), \
             patch.object(source, "run_forge", side_effect=[first, files, last]), \
             patch.object(cli.contracts, "check", return_value=contracts_result) as compare, \
             patch.object(engine, "invoke", return_value={"findings": [], "cursor_usage": None}) as invoke, \
             seams.seam("post_comment", publication) as post:
            code, report = self.check("--change", "org/repo#1", "--post")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["sibling_contracts"], contracts_result)
        self.assertEqual(report["state"], "reviewed")
        compare.assert_called_once_with(project, 1, self.head, [])
        invoke.assert_called_once()
        self.assertNotIn(consumer_path, invoke.call_args.args[0])
        self.assertIn(consumer_path, post.call_args.args[3])
        self.assertIn(sibling_head, post.call_args.args[3])

    def test_forge_read_rejects_missing_or_mismatched_file_head(self):
        project, (first, files, last) = self.forge_fixture("github")
        for file_head in ("b" * 40, None):
            with self.subTest(file_head=file_head):
                result = files.copy()
                if file_head is None:
                    del result["headSha"]
                else:
                    result["headSha"] = file_head
                with patch.object(source, "run_forge", side_effect=[first, result, last]):
                    with self.assertRaisesRegex(source.ReviewError, "Forge files do not match the reviewed head"):
                        source.forge_change("org/repo#1", project=project)

    def test_optional_forge_description_is_head_bound_and_best_effort(self):
        project, (first, files, last) = self.forge_fixture("github")
        described = dict(last, title=" Verify acceptance criteria ", body=" The new state is visible. ")
        with patch.object(source, "run_forge", side_effect=[first, files, described]) as read:
            change = source.forge_change("org/repo#1", project=project, with_description=True)
        self.assertEqual((change.title, change.description),
                         ("Verify acceptance criteria", "The new state is visible."))
        self.assertEqual(read.call_args.args[0], "change-with-description")

        with patch.object(source, "run_forge", side_effect=[first, files, source.ReviewError("unsupported"), last]):
            change = source.forge_change("org/repo#1", project=project, with_description=True)
        self.assertEqual(change.description, "")

        moved = dict(described, headSha="b" * 40)
        with patch.object(source, "run_forge", side_effect=[first, files, moved]):
            with self.assertRaisesRegex(source.ReviewError, "Change moved during the forge read"):
                source.forge_change("org/repo#1", project=project, with_description=True)

    def test_gitlab_base_is_the_target_branch_tip_read_around_the_other_reads(self):
        from unittest.mock import Mock
        tip, merge_base = "c" * 40, "d" * 40
        for provider in ("github", "gitlab"):
            project, (first, files, last) = self.forge_fixture(provider)
            # A merge request reports its merge base as baseSha; GitHub's base is the target tip.
            reported = tip if provider == "github" else merge_base
            first = dict(first, baseRef="release/stable", baseSha=reported, diffBaseSha=merge_base)
            last = dict(last, baseRef="release/stable", baseSha=reported, diffBaseSha=merge_base)
            branch = Mock()
            branch.json.return_value = {"name": "release/stable", "commit": {"id": tip}}
            reads, events = [first, files, last, last], []

            def forge_read(verb, *args, **kwargs):
                events.append(verb)
                return reads.pop(0)

            def branch_read(*args, **kwargs):
                events.append("branch")
                return branch

            with self.subTest(provider=provider), \
                 patch.dict(os.environ, {"GITLAB_API_BASE": "https://gitlab.com/api/v4"}), \
                 patch.object(source, "run_forge", side_effect=forge_read), \
                 patch.object(source, "reviewer_token", return_value="fixture"), \
                 patch.object(source.httpx, "get", side_effect=branch_read) as http:
                change = source.forge_change("org/repo#1", project=project, with_description=True)
                self.assertEqual((change.base, change.base_ref, change.patch_base),
                                 (tip, "release/stable", merge_base))
                if provider == "github":
                    self.assertEqual(events, ["change", "change-files", "change-with-description"])
                    self.assertEqual(http.call_count, 0)
                    continue
                # The merge request names no target tip: the branch is read before the files and after
                # the last merge request read, and only a tip both reads give is used.
                self.assertEqual(events, ["change", "branch", "change-files", "change-with-description", "branch"])
                self.assertEqual(http.call_count, 2)
                self.assertEqual(http.call_args.args[0],
                                 "https://gitlab.com/api/v4/projects/org%2Frepo/repository/branches/release%2Fstable")
                self.assertEqual(http.call_args.kwargs["headers"], {"PRIVATE-TOKEN": "fixture"})
                self.assertFalse(http.call_args.kwargs["follow_redirects"])
                moved = Mock()
                moved.json.return_value = {"name": "release/stable", "commit": {"id": "e" * 40}}
                for later in (moved, source.httpx.ConnectError("down")):
                    with self.subTest(later=later), \
                         patch.object(source, "run_forge", side_effect=[first, files, last, last]), \
                         patch.object(source.httpx, "get", side_effect=[branch, later]):
                        change = source.forge_change("org/repo#1", project=project, with_description=True)
                    # A tip that moved during the read, or a branch that could not be read, is no
                    # evidence; the merge base the forge reported still is.
                    self.assertEqual((change.base, change.patch_base, change.head), ("", merge_base, self.head))
        # A merge request that names no target branch has no target commit: its merge base is not one.
        project, (first, files, last) = self.forge_fixture("gitlab")
        first = dict(first, baseRef=None, baseSha="d" * 40, diffBaseSha="d" * 40)
        last = dict(last, baseRef=None, baseSha="d" * 40, diffBaseSha="d" * 40)
        with patch.object(source, "run_forge", side_effect=[first, files, last]), \
             patch.object(source.httpx, "get") as http:
            change = source.forge_change("org/repo#1", project=project)
        self.assertEqual((change.base, change.base_ref, change.patch_base), ("", "", "d" * 40))
        self.assertEqual(http.call_count, 0)

    def test_force_push_rebuilds_the_diff_before_posting_inline(self):
        from cursor_pr import inline, poll
        from cursor_pr.config import project_from

        remote = self.root / "forge.git"
        self.git("init", "--bare", "-q", str(remote))
        ref = "refs/heads/review"
        self.git("checkout", "--detach", "-q", self.base)
        (self.root / "example.sh").write_text("#!/bin/sh\nprintf 'unrelated\\n'\n# moved\necho $replacement\n")
        self.git("add", "example.sh")
        self.git("commit", "-qm", "Rewritten change")
        revised = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("merge-base", self.head, revised), self.base)

        for when in ("model", "inline", "inline-timeout", "inline-unplaceable", "summary-local-failure", "twice", "pinned",
                     "retry-post-failed", "retry-read-failed", "retry-unpublished-read-failed",
                     "retry-queue-failed", "writer-revoked"):
            with self.subTest(when=when):
                self.git("push", "-q", "--force", str(remote), f"{self.head}:{ref}")
                state = self.root / when
                state.mkdir()
                if when == "summary-local-failure":
                    (state / "publications").touch()
                project = project_from(dict(provider="github", url=f"https://github.com/org/{when}",
                                            checkout=str(self.root), requester_ids=[1],
                                            requester_policy="forge-write" if when == "writer-revoked" else "allowlist"))
                url = project.change_url(1)
                args = cli.parser().parse_args(["--change", f"{project.slug}#1", "--expected-change-url", url,
                                               "--inline-comments", "--post", "--max-input-tokens", "6000",
                                               "--cache-dir", str(state / "cache"), "--repo", str(self.root),
                                               "--queue", str(state / "requests.sqlite3"),
                                               "--request", project.key, "1", "81"])
                args.forge_project, args.forge_state, args.own_row = project, state, True
                if when == "pinned":
                    args.expected_head = self.head
                jobs = poll.Jobs(state)
                job = (project.key, 1, 81)
                jobs.enqueue(*job, author=1)
                self.assertEqual(jobs.next(), job)
                prompts, summaries, notes = [], [], []
                unpublished = when == "retry-unpublished-read-failed"
                read_failed = when in ("retry-read-failed", "retry-unpublished-read-failed")
                retry_failure = {
                    "retry-post-failed": "forge refused replacement summary",
                    "retry-read-failed": "forge refused replacement diff",
                    "retry-unpublished-read-failed": "forge refused replacement diff",
                    "retry-queue-failed": "queue unavailable before replacement publication",
                    "writer-revoked": "The requester could not be authorized before inference",
                }.get(when)
                push_at_inline = not unpublished and (
                    when in ("inline", "inline-timeout", "inline-unplaceable") or retry_failure is not None)

                def head():
                    return self.git(f"--git-dir={remote}", "rev-parse", ref)

                def force_push(previous=self.head, replacement=revised):
                    self.git("push", "-q", f"--force-with-lease={ref}:{previous}", str(remote), f"{replacement}:{ref}")
                    self.assertEqual(head(), replacement)

                def provider(prompt, *unused, **options):
                    prompts.append(prompt)
                    engine.started += 1
                    first = len(prompts) == 1
                    if first and not push_at_inline:
                        force_push()
                    elif not first and when == "twice":
                        force_push(revised, self.head)
                    line = 2 if first else 4
                    return {"findings": [{"path": "example.sh", "line": line, "end_line": line,
                                          "title": "Old finding" if first else "Fresh finding",
                                          "message": "Review the changed argument."}],
                            "cursor_usage": {"input_tokens": 11 if first else 17, "output_tokens": 2 if first else 3}}

                def forge(verb, *unused, publication=None, review=None, **options):
                    if verb == "review-comments":
                        if push_at_inline and head() == self.head:
                            force_push()
                            if when == "inline-timeout":
                                raise subprocess.TimeoutExpired("fixture forge helper", 1)
                            if when == "inline-unplaceable":
                                [comment] = review["Comments"]
                                return dict(outcomes=[dict(key="a" * 24, path=comment["Path"], line=comment["Line"],
                                                           result="unplaceable")], audit=[])
                        if review["Head"] != head():
                            return dict(outcomes=[], audit=[], error="reviewed head differs from current head")
                        [comment] = review["Comments"]
                        notes.append((review["Head"], comment["Line"], comment["Body"]))
                        return dict(outcomes=[dict(key="a" * 24, path=comment["Path"], line=comment["Line"],
                                                   result="posted")], audit=[])
                    if verb == "comment":
                        if publication["Head"] != head():
                            raise source.ReviewError("reviewed head differs from current head")
                        if when == "retry-post-failed" and publication["Head"] == revised:
                            raise source.ReviewError(retry_failure)
                        summaries.append((publication["Head"], publication["Body"]))
                        return
                    current = head()
                    if verb == "change-files":
                        if read_failed and current == revised:
                            raise source.ReviewError(retry_failure)
                        [file] = source.local_change(self.root, self.base, current).files
                        return dict(headSha=current, complete=True, changedFiles=1,
                                    files=[dict(filename=file.path, patch=file.patch, status="added", patchAbsent=False)])
                    self.assertIn(verb, ("change", "change-with-description"))
                    return dict(url=url, state="open", headSha=current, changedFiles=1, baseRef="main")

                prepare = cli.prepare_publication

                def prepare_reports(review_args, report, result):
                    if when == "retry-queue-failed" and report["head"] == revised:
                        raise source.ReviewError(retry_failure)
                    return prepare(review_args, report, result)

                with patch.dict(os.environ, {"REVIEW_STATE_DIR": str(state)}), \
                     patch.object(source, "run_forge", side_effect=forge), \
                     patch.object(cli, "prepare_publication", side_effect=prepare_reports), \
                     patch.object(inline, "run_forge", side_effect=forge), \
                     patch.object(inline, "reviewer", return_value=17), \
                     patch.object(cli.requester_access, "allowed", side_effect=[True, False]) as allowed, \
                     patch.object(cli, "scan_files", return_value=[]), \
                     patch.object(engine, "started", 0), \
                     patch.object(engine, "invoke", side_effect=provider):
                    report, code = cli.run_request(args)
                if when == "writer-revoked":
                    self.assertEqual([entry.args for entry in allowed.call_args_list], [(project, 1, 1)] * 2)
                unchanged_report = when in ("inline-unplaceable", "summary-local-failure")
                calls = 1 if read_failed or unchanged_report or when in ("pinned", "writer-revoked") else 2
                usage = {"input_tokens": 11, "output_tokens": 2} if calls == 1 else {"input_tokens": 28, "output_tokens": 5}
                self.assertEqual((report["model_invocations"], report["model_usage"]), (calls, usage))
                self.assertEqual((report["cursor_invocations"], report["cursor_usage"]), (calls, usage))
                self.assertEqual(report["receipt"]["model_calls"], 1)
                ledger = state / cli.outcomes.NAME
                if summaries:
                    with contextlib.closing(sqlite3.connect(ledger)) as db:
                        recorded = db.execute("SELECT head FROM reviewed_heads ORDER BY rowid").fetchall()
                    self.assertEqual(recorded, [(sha,) for sha, _ in summaries])
                else:
                    self.assertFalse(ledger.exists())
                cli.settle(args, cli.review_outcome(report), head=report["head"])
                attempts, final_head, status = (1, self.head, "failed") if when == "pinned" else (2, revised, "reviewed")
                if unchanged_report:
                    attempts, final_head = 1, self.head
                    if when == "inline-unplaceable":
                        self.assertEqual((code, report["inline_publication"], report["inline_refused"]), (0, "failed", 1))
                        self.assertEqual([sha for sha, _ in summaries], [self.head])
                    else:
                        status = "failed"
                        self.assertEqual((code, report["publication_failure_stage"], summaries), (2, "summary", []))
                    self.assertNotIn("superseded_head", report)
                    self.assertEqual(notes, [])
                if when == "twice":
                    status = "failed"
                if retry_failure:
                    final_head = self.head
                    if unpublished:
                        status = "failed"
                        self.assertEqual((code, report["head"], report["publication"]), (2, self.head, "failed"))
                        self.assertEqual(report["publication_error"], "reviewed head differs from current head")
                        self.assertEqual(report["findings"][0]["title"], "Old finding")
                    else:
                        self.assertEqual((code, report["head"], report["publication"], report["inline_publication"]),
                                         (0, self.head, "posted-or-already-present", "stale"))
                    failure = dict(head=revised, reason=retry_failure)
                    if when == "retry-queue-failed":
                        failure["publication_failure_stage"] = "queue"
                    elif when == "retry-post-failed":
                        failure["publication_failure_stage"] = "forge"
                    self.assertEqual(report["replacement_failure"], failure)
                    self.assertEqual([sha for sha, _ in summaries], [] if unpublished else [self.head])
                    self.assertEqual(notes, [])
                with contextlib.closing(sqlite3.connect(jobs.path)) as db:
                    self.assertEqual(db.execute("SELECT status, attempts, head, prepared FROM requests").fetchone(),
                                     (status, attempts, final_head, None))
                if retry_failure or unchanged_report:
                    continue
                if when in ("pinned", "twice"):
                    self.assertEqual((code, report["head"], report["publication"]), (2, final_head, "failed"))
                    self.assertEqual((len(prompts), summaries, notes), (attempts, [], []))
                    self.assertNotIn("superseded_head", report)
                    continue
                self.assertEqual((code, report["head"], report["inline_publication"]), (0, revised, "posted"))
                self.assertEqual(report["superseded_head"], self.head)
                old, fresh = prompts
                self.assertIn("echo $argument", old)
                self.assertNotIn("echo $argument", fresh)
                self.assertIn("echo $replacement", fresh)
                self.assertEqual([sha for sha, _ in summaries], [revised] if when == "model" else [self.head, revised])
                self.assertEqual([(sha, line) for sha, line, _ in notes], [(revised, 4)])
                self.assertIn("Fresh finding", notes[0][2])

    def test_failed_post_reports_reason(self):
        project, reads = self.forge_fixture("github")
        reason = "pr-agent-forge comment exited 1: reviewed head differs from current head"
        with patch.object(cli, "load_config", return_value={project.key: project}), \
             patch.object(cli, "forge_credentials"), \
             patch.object(source, "run_forge", side_effect=reads), \
             seams.seam("post_comment", publication, side_effect=source.ReviewError(reason)):
            code, report = self.check("--change", "org/repo#1", "--post")
        self.assertEqual((code, report["publication"]), (2, "failed"))
        self.assertEqual(report["publication_error"], reason)

    def test_failed_cursor_keeps_scans(self):
        self.shim.write_text("#!/bin/sh\nexit 2\n")
        code,report = self.check("--base",self.base)
        self.assertEqual((code,report["state"]),(2,"model-unavailable"))
        self.assertEqual(report["model_invocations"],1)
        self.assertTrue(report["checks"][0]["findings"])
        self.assertFalse(list((self.root/"cache").glob("*.json")))

    def test_missing_patch_and_stale_artifact(self):
        change = source.Change(self.head,[source.File("image","", "added",True)],"org/repo#1")
        project, _ = self.forge_fixture("github")
        with patch.object(cli, "load_config", return_value={project.key: project}), \
             patch.object(cli, "forge_credentials"), patch.object(cli, "forge_change", return_value=change):
            code,report = self.check("--change","org/repo#1")
        self.assertEqual((code, report["state"], report["omitted"], report["not_reviewable"]), (2, "partial", ["image"], []))
        self.assertFalse(self.calls.exists())
        report = self.root/"go.json"
        report.write_text(json.dumps({"schema":"go-analysis/v1","source_sha":self.base}))
        with self.assertRaises(source.ReviewError):
            cli.go_report(report,self.head)

    def test_invalid_location(self):
        info = {"review":{"key_issues_to_review":[{"relevant_file":"x","start_line":17,"end_line":17}]}}
        # One bad citation is dropped, not a failed review; the rest of the answer stands.
        self.assertEqual(engine.parse_answer(json.dumps({"type":"result","subtype":"success","is_error":False,
                                           "result":json.dumps(info)}),{"x":{1}}),
                         {"findings": [], "dropped": [{"path": "x", "line": 17, "reason": "cited line outside the reviewed patch"}],
                          "model_usage": None})

    def test_auto_routing_preamble(self):
        result = '> Auto routed to Example Model\n\n{"review":{"key_issues_to_review":[]}}'
        usage = {"inputTokens": 4, "cacheReadTokens": 66}
        raw = json.dumps(dict(type="result", subtype="success", is_error=False, result=result, usage=usage))
        self.assertEqual(engine.parse_answer(raw, {}), {"findings": [], "dropped": [], "model_usage": usage})
