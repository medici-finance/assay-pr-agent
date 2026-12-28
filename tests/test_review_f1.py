import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from cursor_pr import buildinfo, cli, discovery, f1, f1_navigator, poll, publication, settings, setup
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


# A subscription CLI double. Drive the shipped navigator over stdio and inspect real Git
# objects, without running the checkout or making a provider/forge request.
CODEX = '''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit()
assert "GH_TOKEN" not in os.environ and "OPENAI_API_KEY" not in os.environ
assert not pathlib.Path(".git").exists()
argv = sys.argv[1:]
assert argv[argv.index("--model") + 1] == "gpt-6.2-sol"
assert 'model_reasoning_effort="xhigh"' in argv and '--ignore-user-config' in argv
prompt = sys.stdin.read()
assert ("General regression review" in prompt) != ("Independent contract" in prompt)
def config(name):
    return json.loads(next(arg.split("=", 1)[1] for arg in argv if arg.startswith(name+"=")))
options = pathlib.Path(os.environ["HOME"])
is_contracts = "Independent contract" in prompt
path = "y.py" if is_contracts and (options / "split").exists() else "x.py"
offset = 1000 if (options / "empty-read").exists() else 1
untied = (options / "untied").exists()
window = {"limit": 1} if (options / "header-only").exists() else {}
requests = [{"jsonrpc":"2.0", "id":i, "method":"tools/call", "params":{"name":name,"arguments":args}}
            for i, (name, args) in enumerate([("list_changed", {}), ("diff", {"path":path,"start_line":offset,**window}),
                ("read", {"tree":"base","path":"x.py"}), ("search", {"tree":"head","query":"new"})])]
result = subprocess.run([config("mcp_servers.repo.command"), *config("mcp_servers.repo.args")],
    input="".join(json.dumps(x)+chr(10) for x in requests), text=True, capture_output=True, check=True)
data = [json.loads(x)["result"] for x in result.stdout.splitlines()]
assert len(data)==4 and all(x["isError"] is False for x in data)
assert "old" in data[2]["content"][0]["text"] and "new" in data[3]["content"][0]["text"]
failed = pathlib.Path(os.environ["HOME"], "fail-contracts").exists() and "Independent contract" in prompt
print(json.dumps({"type":"item.completed","item":{"type":"mcp_tool_call","server":"repo","tool":"diff",
                  "status":"completed","arguments":{"path":"x.py"},"result":data[1]}}))
if is_contracts and (options / "missing-usage").exists():
    sys.exit(1)
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":20,"output_tokens":7}}))
if failed:
    sys.exit(1)
finding = {"file":"x.py","start_line":1,"end_line":1,"message":"The caller breaks.","severity":"high",
           "changed_file":"x.py","changed_line":1}
findings = [finding, dict(finding, end_line=99)]
if untied:
    # A finding on a file the change does not touch, which names a line of that file as its cause.
    findings.append(dict(finding, file="notes.md", message="The notes are wrong.", changed_file="notes.md"))
pathlib.Path(argv[argv.index("--output-last-message")+1]).write_text(json.dumps(
    {"evidence_complete":not (options / "missing-evidence").exists(), "findings":findings}))
'''


# The comment posted for the review with dropped findings that test_the_comment_is_unchanged_by_what_a_dropped_row_records
# runs, as main posted it, with the head it names replaced.
MAIN_COMMENT = """Codex review of <head>
reviewed
Assay F1: General and Contracts, with no input-token budget. Static scanners and CI reports are not part of Assay F1.
General pass: called.
Contracts pass: called.
Dropped 2 model findings: invalid head anchor or message.
Dropped 2 model findings: not tied to a changed hunk.
- ` x.py `:1 — [High] ` Regression `. ` The caller breaks. `

Receipt: 2 model calls. No input-token budget; the CLI reported 200 input and 40 cache read and 14 output tokens.
Coverage: opened diffs for 1 of 1 changed paths. Findings: 1 model and 0 static; 4 dropped; 0 without a quote to check. Checks: 0 of 0 complete.

Review by [Assay PR Agent](https://pr-agent.assay.guide/) ` <version> ` · Codex CLI ` gpt-6.2-sol `.
"""

class F1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                            *args], cwd=self.repo, text=True).strip()
        self.git = git
        git("init", "-q")
        (self.repo / "x.py").write_text("old\n")
        (self.repo / "notes.md").write_text("notes\n")
        git("add", ".")
        git("commit", "-qm", "before")
        self.base = git("rev-parse", "HEAD")
        (self.repo / "x.py").write_text("new\n")
        git("commit", "-qam", "after")
        (self.repo / "x.py").write_text("uncommitted\n")
        shim = self.root / "codex"
        shim.write_text(CODEX)
        shim.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                              "REVIEW_STATE_DIR": str(self.root / "state"), "REVIEW_LOGIN_DIR": str(self.root / "login"),
                              "REVIEW_PROVIDER":"codex", "REVIEW_AUTH_MODE":"login", "GH_TOKEN":"fixture"}, clear=True))

    @staticmethod
    def opened(nav, log):
        """The paths a pass's diff log shows as complete, and those it touched at all."""
        return f1_navigator.coverage(nav, f1_navigator.receipts(log.read_text() if log.exists() else ""))

    def call(self, *options):
        argv = ["cursor-review", "--f1", "--repo", str(self.repo), "--base", self.base, *options]
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main()
        return result, json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

    def test_default_off_and_explicit_requests(self):
        self.assertIn("disabled", self.call()[1])
        self.assertFalse((self.root / "login").exists())
        now = datetime.now(timezone.utc)
        project = SimpleNamespace(provider="gitlab", requesters={1}, requester_policy="allowlist")
        note = dict(authorId=1, databaseId=2, body="/review-f1", createdAt=now.isoformat(), updatedAt=now.isoformat())
        self.assertTrue(discovery.is_request(project, 1, note, now))  # Answered with one line where F1 is off.
        os.environ["REVIEW_F1_ENABLED"] = "1"
        self.assertTrue(discovery.is_request(project, 1, note, now))
        self.assertFalse(discovery.is_request(project, 1, dict(note, authorId=2), now))
        self.assertEqual(poll.review_options(project, self.root, "f1"), ["--f1"])
        os.environ["REVIEW_MONTHLY_INPUT_TOKENS"] = "100"
        self.assertIn("monthly", self.call()[1])
        del os.environ["REVIEW_MONTHLY_INPUT_TOKENS"]
        self.assertIn("cannot be combined", self.call("--max-input-tokens", "100")[1])

    def test_two_passes_union_and_receipt(self):
        os.environ.update(REVIEW_F1_ENABLED="1", REVIEW_MAX_INPUT_TOKENS="1")
        code, report = self.call()
        self.assertEqual((code, report["state"]), (0, "reviewed"), report)
        self.assertEqual(report["model_invocations"], 2)
        self.assertEqual(report["model_usage"], dict(input_tokens=200, cached_input_tokens=40, output_tokens=14))
        self.assertEqual([row["name"] for row in report["passes"]], ["general", "contracts"])
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(len(report["dropped"]), 2)
        self.assertIsNone(report["max_input_tokens"])
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], report)
        self.assertIn("Assay F1", posted.call_args.args[3])
        self.assertIn("200 input", posted.call_args.args[3])
        self.assertIn("1 of 1 changed paths", posted.call_args.args[3])
        self.assertEqual(self.call("--estimate")[1]["model_invocations"], 0)

    def test_the_comment_is_unchanged_by_what_a_dropped_row_records(self):
        """The text posted for a review with dropped findings is the one posted before the rows gained their
        fields and reasons: the retry keys hold it, and the report is where the reasons are read."""
        os.environ.update(REVIEW_F1_ENABLED="1", REVIEW_MAX_INPUT_TOKENS="1")
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "untied").touch()
        code, report = self.call()
        self.assertEqual((code, report["state"]), (0, "reviewed"), report)
        # Each pass cites a line the head does not have, and a file the change does not touch.
        self.assertEqual(report["dropped"], 2 * [
            {"path": "x.py", "line": 1, "end_line": 99, "title": "Regression",
             "reason": "invalid head anchor or message"},
            {"path": "notes.md", "line": 1, "end_line": 1, "title": "Regression", "reason": "not tied"}])
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], report)
        # The footer names this build's version: `dev` in a checkout, `dev@<commit>` in an image built for a
        # pull request, a tag in a release image.
        text = posted.call_args.args[3].replace(report["head"], "<head>")
        self.assertIn(f"` {buildinfo.version()} `", text)
        text = text.replace(f"` {buildinfo.version()} `", "` <version> `")
        self.assertEqual(text, MAIN_COMMENT)
        self.assertEqual(f1.comment_reason("shape budget spent"), "not tied to a changed hunk")

    def test_explain_dropped_is_refused_with_f1(self):
        """No F1 rerun explains rejections, so no F1 reason ever reaches the diagnostic rows: the comment's
        label comes from its counts alone. The parser refuses the pair before F1's own option checks."""
        os.environ.update(REVIEW_F1_ENABLED="1", REVIEW_MAX_INPUT_TOKENS="1")
        err = io.StringIO()
        with patch("sys.argv", ["cursor-review", "--f1", "--explain-dropped"]), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as stopped:
                cli.main()
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("not allowed with argument --f1", err.getvalue())
        self.assertNotIn("f1", cli.DROPPED_COMMANDS)

    def test_failed_second_pass_keeps_first_findings_and_both_costs(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "fail-contracts").touch()
        code, report = self.call()
        self.assertEqual((code, report["state"]), (2, "partial"), report)
        self.assertEqual([r["state"] for r in report["passes"]], ["called", "failed"])
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["model_usage"]["output_tokens"], 14)

    def test_served_coverage_is_per_pass_and_survives_provider_failure(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        (self.repo / "y.py").write_text("added\n")
        self.git("add", "y.py")
        self.git("commit", "-qm", "second path")
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "split").touch()
        for failing in (False, True):
            if failing:
                (profile / "fail-contracts").touch()
            code, report = self.call()
            self.assertEqual((code, report["state"]), (2, "partial"))
            self.assertEqual([row["unopened"] for row in report["passes"]], [1, 1])
            self.assertEqual(report["passes"][1]["diff_paths"], ["y.py"])
            self.assertEqual(report["coverage"]["diff_paths_opened"], 2)
        (profile / "empty-read").touch()
        code, report = self.call()
        self.assertEqual((code, report["state"]), (2, "model-unavailable"))
        self.assertEqual(report["coverage"]["diff_paths_opened"], 0)
        self.assertEqual(report["model_usage"]["input_tokens"], 200)

    def test_git_diff_pagination_and_exact_utf8_evidence(self):
        self.git("config", "diff.suppressBlankEmpty", "true")
        long_line = "a" * 767 + "é" + " the rest"
        source = [long_line, "", "old", "last line"]
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        self.git("commit", "-qam", "context")
        base = self.git("rev-parse", "HEAD")
        source[2] = "changed"
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        self.git("commit", "-qam", "new change")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            page = nav.call("read", {"path": "x.py", "limit": 1})["rows"][0]
            tail = nav.call("read", {"path": "x.py", "column": page["next_column"], "limit": 1})["rows"][0]
            self.assertEqual(page["text"] + tail["text"], long_line)
            rows, offset = [], 1
            with patch.object(nav, "stream", wraps=nav.stream) as stream:
                while offset:
                    page = nav.call("diff", {"path": "x.py", "start_line": offset, "limit": 2})
                    rows.extend(page["rows"])
                    offset = page["next_start_line"]
                self.assertEqual(stream.call_count, 1)
            self.assertEqual(next(row["head_line"] for row in rows if row["text"] == "+changed"), 3)

    def test_timeout_stops_the_cli_descendants(self):
        import sys
        import time
        marker = self.root / "survived"
        child = ("import pathlib,sys,time;marker=pathlib.Path(sys.argv[1]);"
                 "marker.with_suffix('.started').touch();time.sleep(2);marker.touch()")
        launcher = "import subprocess,sys,time;subprocess.Popen(sys.argv[1:]);time.sleep(30)"
        with patch.object(f1, "PASS_SECONDS", 1), tempfile.TemporaryFile() as events:
            status = f1.run_provider(self.root, [sys.executable, "-c", launcher, sys.executable, "-c", child,
                                                str(marker)], "", os.environ.copy(), events)
            self.assertNotEqual(status, 0)
        self.assertTrue(marker.with_suffix(".started").exists())
        time.sleep(2.1)
        self.assertFalse(marker.exists())

    def test_file_to_directory_has_exact_diff_even_with_glob_characters(self):
        path = self.repo / "a[1]"
        path.write_text("old\n")
        self.git("add", ".")
        self.git("commit", "-qm", "file")
        base = self.git("rev-parse", "HEAD")
        path.unlink()
        path.mkdir()
        (path / "child").write_text("new child\n")
        self.git("add", ".")
        self.git("commit", "-qm", "directory")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            removed = nav.call("diff", {"path": "a[1]"})
            self.assertEqual(sum(row["text"].startswith("diff --git") for row in removed["rows"]), 1)
            self.assertFalse(any("head_line" in row for row in removed["rows"]))
            self.assertIn("+new child", [row["text"] for row in nav.call("diff", {"path": "a[1]/child"})["rows"]])

    def test_model_reports_incomplete_evidence_after_opening_all_diffs(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "missing-evidence").touch()
        code, report = self.call()
        self.assertEqual((code, report["state"]), (2, "partial"))
        self.assertTrue(all(row["state"] == "incomplete-evidence" for row in report["passes"]))
        self.assertEqual(report["omitted"], [])
        self.assertEqual(len(report["findings"]), 1)

    def test_separate_target_objects_and_disconnected_client(self):
        target = self.root / "team:one"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-q", "--allow-empty", "-m", "separate target"], check=True)
        other = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD"], text=True).strip()
        with contextlib.closing(f1_navigator.Navigator(self.repo, other, self.git("rev-parse", "HEAD"),
                                                      str(self.root), target, self.base)) as nav:
            call = {"jsonrpc":"2.0", "id":1, "method":"tools/call", "params":{"name":"diff","arguments":{"path":"x.py"}}}
            class Disconnected(io.StringIO):
                def flush(self):
                    raise BrokenPipeError
            log = self.root / "served"
            with self.assertRaises(BrokenPipeError):
                f1_navigator.serve(nav, [json.dumps(call)], Disconnected(), log)
            # The receipt was written before sending and retracted when the send failed.
            self.assertEqual(list(f1_navigator.receipts(log.read_text())), [])
            call["params"]["arguments"]["column"] = 10000
            f1_navigator.serve(nav, [json.dumps(call)], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log), (set(), set()))
            class LookupOnly(dict):
                def __iter__(self):
                    raise AssertionError("rebuilding entire inventory for one page")
            nav.changes = LookupOnly(nav.changes)
            self.assertEqual(nav.call("list_changed", {"limit":1})["changes"][0]["path"], "x.py")

    def test_missing_usage_is_a_subtotal(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "missing-usage").touch()
        code, report = self.call()
        self.assertEqual(code, 2)
        self.assertEqual(report["missing_usage_passes"], ["contracts"])
        self.assertEqual(report["model_usage"]["input_tokens"], 100)
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], report)
        self.assertIn("Reported subtotal only (missing usage for contracts)", posted.call_args.args[3])

    def test_search_snippet_is_exact_in_bare_repo_with_newline(self):
        line = "€" * 100 + "needle" + "€" * 400
        (self.repo / "x.py").write_text(line + "\n")
        self.git("commit", "-qam", "unicode")
        bare = self.root / "bare\n"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.repo), str(bare)], check=True)
        with contextlib.closing(f1_navigator.Navigator(bare, self.base, self.git("rev-parse", "HEAD"), str(self.root))) as nav:
            hit = nav.call("search", {"query": "needle"})["matches"][0]
            self.assertIn("needle", hit["text"])
            self.assertNotIn("\ufffd", hit["text"])
            self.assertTrue(line.encode()[hit["text_from_column"] - 1:].startswith(hit["text"].encode()))

    def test_scanner_ci_is_rejected_not_silently_dropped(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        self.assertIn("cannot be combined", self.call("--scanner-ci", "{}")[1])
        code, report = self.call()
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], report)
        self.assertIn("Static scanners and CI reports are not part of Assay F1", posted.call_args.args[3])
        # A project's saved CI report settings are not an explicit option and must not block /review-f1.
        os.environ.update(CURSOR_REVIEW_POLLER_CHILD="1", REVIEW_FORGE_PROJECT=json.dumps(dict(
            url="https://github.com/acme/repo", provider="github", checkout=str(self.repo), requester_ids=[1],
            scanner_ci={"hadolint": {"producer": "lint.yml"}})))
        argv = ["cursor-review", "--f1", "--repo", str(self.repo), "--change", "acme/repo#1"]
        err = io.StringIO()
        with (patch("sys.argv", argv), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err),
              patch.object(cli, "forge_change", side_effect=cli.ReviewError("reached the forge"))):
            cli.main()
        self.assertIn("reached the forge", err.getvalue())

    def two_file_change(self):
        source = [f"line {n}" for n in range(1, 21)]
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        (self.repo / "y.py").write_text("unchanged\n")
        self.git("add", ".")
        self.git("commit", "-qm", "files")
        base = self.git("rev-parse", "HEAD")
        source[2] = "changed"
        source[17] = "changed again"
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        self.git("commit", "-qam", "two hunks")
        return f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"), str(self.root))

    def test_findings_must_be_tied_to_the_frozen_diff(self):
        with contextlib.closing(self.two_file_change()) as nav:
            def item(path, line, cause_path, cause_line):
                return dict(file=path, start_line=line, end_line=line, message=f"{path}:{line}", severity="high",
                            changed_file=cause_path, changed_line=cause_line)
            wide = dict(item("x.py", 5, "x.py", 10), end_line=6)
            findings, dropped = f1.validated([
                item("x.py", 3, "x.py", 3),          # in a changed hunk
                item("y.py", 1, "x.py", 18),         # unchanged callee, linked to a changed line
                item("y.py", 1, "y.py", 1),          # pre-existing defect found by search
                item("x.py", 10, "x.py", 10),        # unchanged line of a changed file
                item("y.py", 1, "x.py", 10),         # link to an unchanged line
                item("y.py", 1, "nope.py", 1),       # link outside the change
                item("y.py", 1, "x.py", 5),          # link to a context line of a hunk
                wide,                                # an unchanged range of a changed file
            ], nav)
            self.assertEqual([f["message"] for f in findings], ["x.py:3", "y.py:1"])
            # A row names the finding it dropped: where it cited, and that nothing tied it.
            self.assertEqual(dropped, [
                {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression", "reason": "not tied"},
                {"path": "x.py", "line": 10, "end_line": 10, "title": "Regression", "reason": "not tied"},
                {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression", "reason": "not tied"},
                {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression", "reason": "not tied"},
                {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression", "reason": "not tied"},
                {"path": "x.py", "line": 5, "end_line": 6, "title": "Regression", "reason": "not tied"},
            ])
        self.assertIn("changed_line", f1.SCHEMA["properties"]["findings"]["items"]["required"])

    def test_coverage_requires_every_changed_line_of_a_diff(self):
        with contextlib.closing(self.two_file_change()) as nav:
            log = self.root / "served"
            def ask(**arguments):
                call = {"jsonrpc":"2.0", "id":1, "method":"tools/call",
                        "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}}
                return json.dumps(call)
            # Headers only, then the first hunk only: changed lines of the second hunk were never served.
            f1_navigator.serve(nav, [ask(limit=1), ask(limit=12)], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log), (set(), {"x.py"}))
            log.unlink()
            f1_navigator.serve(nav, [ask(limit=12), ask(start_line=13)], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log), ({"x.py"}, {"x.py"}))

    def test_credit_counts_a_completed_row_once_without_rescanning(self):
        class TrackedRows(dict):
            full_scan_entries = 0
            lookups = 0

            def get(self, key, default=None):
                self.lookups += 1
                return super().get(key, default)

            def values(self):
                for entry in super().values():
                    self.full_scan_entries += 1
                    yield entry

        progress = f1_navigator.DiffProgress()
        progress.rows = TrackedRows()
        changed = f1_navigator.Lines([1, 2])
        pages = (
            (4, [(2, None, True)], False),  # The suffix arrives before the prefix.
            (1, [(1, None, True), (1, None, True)], False),
            (1, [(1, None, True), (9, None, True)], False),
            (1, [(2, 3, True)], True),
            (4, [(2, None, True)], True),
        )
        for column, rows, expected in pages:
            self.assertEqual(f1_navigator.credit(progress, changed, rows, column), expected)
        self.assertEqual(progress.rows.full_scan_entries, 0)
        self.assertLessEqual(progress.rows.lookups, 6)  # At most one lookup per delivered changed-row slice.

    def test_long_changed_line_needs_every_horizontal_slice(self):
        (self.repo / "x.py").write_text("a" * 2000 + "\n")
        self.git("commit", "-qam", "long line")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            def ask(**arguments):
                return json.dumps({"jsonrpc":"2.0", "id":1, "method":"tools/call",
                                   "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}})
            first = nav.call("diff", {"path": "x.py"})
            row = next(r for r in first["rows"] if r["text"].startswith("+a"))
            f1_navigator.serve(nav, [ask()], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], set())
            # A slice that skips bytes does not count; contiguous slices to the end do.
            f1_navigator.serve(nav, [ask(column=row["next_column"] + 10)], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], set())
            log.unlink()
            column, pages = 1, []
            while column:
                pages.append(ask(start_line=row["line"], limit=1, column=column))
                page = nav.call("diff", {"path": "x.py", "start_line": row["line"], "limit": 1, "column": column})
                column = page["rows"][0].get("next_column")
            f1_navigator.serve(nav, [ask()], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], set())
            f1_navigator.serve(nav, pages[1:], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], {"x.py"})

    def test_mode_change_can_be_named_as_the_cause(self):
        (self.repo / "y.py").write_text("subprocess.run(['./x.py'])\n")
        (self.repo / "z.py").write_text("unchanged\n")
        self.git("add", ".")
        self.git("commit", "-qm", "caller")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").chmod(0o755)
        (self.repo / "z.py").write_text("changed\n")
        self.git("commit", "-qam", "mode")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def item(cause):
                return dict(file="y.py", start_line=1, end_line=1, message=cause, severity="high",
                            changed_file=cause, changed_line=0)
            findings, dropped = f1.validated([item("x.py"), item("y.py")], nav)
            self.assertEqual([f["message"] for f in findings], ["x.py"])
            self.assertEqual(len(dropped), 1)
            # A changed text file still needs a changed head line, and a file-level cause uses line 0.
            self.assertEqual(f1.validated([item("z.py")], nav)[0], [])
            self.assertEqual(f1.validated([dict(item("x.py"), changed_line=10)], nav)[0], [])

    def test_attributes_never_hide_text_and_binary_stays_binary(self):
        (self.repo / ".gitattributes").write_text("x.py -diff\n")
        (self.repo / "x.py").write_text("newer\n")
        (self.repo / "blob.bin").write_bytes(b"\0old")
        self.git("add", ".")
        self.git("commit", "-qm", "hide")
        head = self.git("rev-parse", "HEAD")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, head, str(self.root))) as nav:
            # Whatever source Git takes attributes from, here the reviewed head itself.
            nav.env["GIT_ATTR_SOURCE"] = head
            self.assertIn("+newer", [row["text"] for row in nav.call("diff", {"path": "x.py"})["rows"]])
            texts = [row["text"] for row in nav.call("diff", {"path": "blob.bin"})["rows"]]
            self.assertTrue(any(text.startswith("Binary files") for text in texts), texts)

    def test_file_type_change_can_be_named_as_the_cause(self):
        (self.repo / "y.py").write_text("import x\n")
        self.git("add", ".")
        self.git("commit", "-qm", "caller")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").unlink()
        (self.repo / "x.py").symlink_to("elsewhere.py")
        self.git("add", "-A")
        self.git("commit", "-qm", "symlink")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="x.py", changed_line=0)
            self.assertEqual(len(f1.validated([item], nav)[0]), 1)
            self.assertTrue(nav.patch_shape("x.py")[2])

    def test_slices_in_any_order_complete_a_row(self):
        (self.repo / "x.py").write_text("a" * 2000 + "\n")
        self.git("commit", "-qam", "long line")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            row = next(r for r in nav.call("diff", {"path": "x.py"})["rows"] if r["text"].startswith("+a"))
            columns, column = [], 1
            while column:
                columns.append(column)
                page = nav.call("diff", {"path": "x.py", "start_line": row["line"], "limit": 1, "column": column})
                column = page["rows"][0].get("next_column")
            self.assertGreaterEqual(len(columns), 3)
            def ask(**arguments):
                return json.dumps({"jsonrpc":"2.0", "id":1, "method":"tools/call",
                                   "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}})
            # Everything at column 1, then the tail, then the middle slices.
            order = [ask()] + [ask(start_line=row["line"], limit=1, column=c) for c in columns[:0:-1]]
            log = self.root / "served"
            f1_navigator.serve(nav, order, io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], {"x.py"})

    def test_malformed_item_drops_only_itself(self):
        with contextlib.closing(self.two_file_change()) as nav:
            good = dict(file="x.py", start_line=3, end_line=3, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            findings, dropped = f1.validated([good, dict(good, message=None), {"file": "x.py"}, "text"], nav)
            self.assertEqual(len(findings), 1)
            # A row holds what the item held in the right type, and nothing else.
            self.assertEqual(dropped, [
                {"path": "x.py", "line": 3, "end_line": 3, "title": "Regression", "reason": "malformed finding"},
                {"path": "x.py", "line": None, "end_line": None, "title": "Regression", "reason": "malformed finding"},
                {"path": "", "line": None, "end_line": None, "title": None, "reason": "malformed finding"},
            ])

    def test_mode_only_diff_needs_its_whole_patch(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "x.py").chmod(0o755)
        self.git("commit", "-qam", "mode only")
        base = self.git("rev-parse", "HEAD~1")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def ask(**arguments):
                return json.dumps({"jsonrpc":"2.0", "id":1, "method":"tools/call",
                                   "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}})
            log = self.root / "served"
            f1_navigator.serve(nav, [ask(limit=1)], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], set())
            f1_navigator.serve(nav, [ask()], io.StringIO(), log)
            self.assertEqual(self.opened(nav, log)[0], {"x.py"})

    def test_attributes_never_hide_search_matches(self):
        (self.repo / ".gitattributes").write_text("caller.py binary\n")
        (self.repo / "caller.py").write_text("needle()\n")
        (self.repo / "blob.bin").write_bytes(b"\0needle")
        self.git("add", ".")
        self.git("commit", "-qm", "hide caller")
        head = self.git("rev-parse", "HEAD")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, head, str(self.root))) as nav:
            nav.env["GIT_ATTR_SOURCE"] = head
            matches = nav.call("search", {"query": "needle"})["matches"]
            self.assertEqual([(m["path"], m["text"]) for m in matches], [("caller.py", "needle()")])

    def test_binary_and_deleted_files_are_line_zero_causes(self):
        (self.repo / "blob.bin").write_bytes(b"\0old")
        (self.repo / "gone.py").write_text("a\nb\nc\n")
        (self.repo / "y.py").write_text("caller\n")
        self.git("add", ".")
        self.git("commit", "-qm", "files")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "blob.bin").write_bytes(b"\0new")
        self.git("rm", "-q", "gone.py")
        self.git("add", "blob.bin")
        self.git("commit", "-qm", "binary and deletion")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def kept(cause, line):
                item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                            changed_file=cause, changed_line=line)
                return len(f1.validated([item], nav)[0])
            self.assertEqual([kept("blob.bin", 0), kept("blob.bin", 1), kept("gone.py", 0), kept("gone.py", 1),
                              kept("gone.py", 2)], [1, 0, 1, 0, 0])
            # A spent shape budget does not hide what the blob or the status already prove.
            nav.shapes.clear()
            item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="blob.bin", changed_line=0)
            self.assertEqual(len(f1.validated([item], nav, {"seconds": 0})[0]), 1)

    def test_added_empty_file_is_a_line_zero_cause(self):
        self.git("checkout", "--", "x.py")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "__init__.py").write_text("")
        self.git("add", "__init__.py")
        self.git("commit", "-qm", "empty")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            item = dict(file="x.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="__init__.py", changed_line=0)
            self.assertEqual(len(f1.validated([item], nav)[0]), 1)
            self.assertEqual(len(f1.validated([dict(item, changed_line=1)], nav)[0]), 0)

    def test_codex_config_values_are_valid_toml_for_non_bmp_paths(self):
        import tomllib
        change = SimpleNamespace(base="a" * 40, head="b" * 40)
        argv = f1.command(self.root, "m", self.root / "repo-😀", self.root, change, "c" * 40)
        value = next(arg for arg in argv if arg.startswith("mcp_servers.repo.args="))
        args = tomllib.loads("v = " + value.split("=", 1)[1])["v"]
        self.assertIn(str(self.root / "repo-😀"), args)

    def test_header_only_read_is_partial(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "header-only").touch()
        code, report = self.call()
        # A partial read keeps each pass's answer and marks the review partial, not unavailable.
        self.assertEqual((code, report["state"]), (2, "partial"))
        self.assertEqual([row["unopened"] for row in report["passes"]], [1, 1])
        self.assertEqual(report["coverage"]["diff_paths_opened"], 0)
        self.assertEqual(len(report["findings"]), 1)

    def test_head_attributes_cannot_hide_the_diff(self):
        (self.repo / ".gitattributes").write_text("* -diff\n")
        (self.repo / "x.py").write_text("newer\n")
        self.git("add", ".")
        self.git("commit", "-qm", "hide")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            self.assertIn("+newer", [row["text"] for row in nav.call("diff", {"path": "x.py"})["rows"]])
            # Git before 2.40 ignores GIT_ATTR_SOURCE and reads the checkout's index, which holds the head.
            del nav.env["GIT_ATTR_SOURCE"]
            nav.shapes.clear()
            self.assertIn("+newer", [row["text"] for row in nav.call("diff", {"path": "x.py"})["rows"]])

    def test_failed_stream_is_not_resumed(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def broken(*args):
                yield {"line": 1, "text": "first"}
                yield {"line": 2, "text": "second"}
                raise f1_navigator.InputError("Git could not finish reading this frozen tree.")
            with patch.object(nav, "line_rows", broken), self.assertRaises(f1_navigator.InputError):
                nav.call("read", {"path": "x.py", "limit": 5})
            self.assertIsNone(nav.cursor)
            self.assertEqual(nav.call("read", {"path": "x.py"})["rows"][0]["text"], "new")

    def test_validation_errors_drop_one_finding_and_usage_ignores_non_integers(self):
        with contextlib.closing(self.two_file_change()) as nav:
            item = dict(file="x.py", start_line=3, end_line=3, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            with patch.object(nav, "call", side_effect=subprocess.TimeoutExpired("git", 45)):
                self.assertEqual(f1.validated([item], nav), ([], [{"path": "x.py", "line": 3, "end_line": 3,
                                                                   "title": "Regression",
                                                                   "reason": "invalid head anchor or message"}]))
        self.assertEqual(f1.usage_sum([{"input_tokens": 5, "cached_input_tokens": None}, {"input_tokens": 7,
                                       "cached_input_tokens": 2}]), {"input_tokens": 12, "cached_input_tokens": 2})

    def test_poller_deadline_covers_both_passes(self):
        from cursor_pr import supervise
        self.assertGreaterEqual(f1.deadline(), 2 * (f1.PASS_SECONDS + supervise.GRACE_SECONDS + 10) + 600)

    def test_publish_without_passes(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        code, report = self.call()
        del report["passes"]
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], dict(report, state="model-unavailable"))
        self.assertIn("Assay F1", posted.call_args.args[3])

    def test_f1_applies_the_target_repository_rules(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        (self.repo / ".assay-review.md").write_text("Flag every unchecked return value.\n")
        (self.repo / "x.py").write_text("old base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "rules")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").write_text("new head\n")
        self.git("commit", "-qam", "change")
        prompts = []
        original = f1.invoke
        def recording(work, argv, prompt, *rest):
            prompts.append(prompt)
            return original(work, argv, prompt, *rest)
        def run(withheld):
            prompts.clear()
            argv = ["cursor-review", "--f1", "--repo", str(self.repo), "--base", base]
            out = io.StringIO()
            with (patch("sys.argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()),
                  patch.object(f1, "invoke", recording),
                  patch.object(f1.guidance_target, "withheld", return_value=withheld)):
                cli.main()
            return json.loads(out.getvalue())
        report = run(None)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(all("Flag every unchecked return value." in prompt for prompt in prompts))
        self.assertTrue(all("the trusted repository review guidance" in prompt for prompt in prompts))
        self.assertEqual(report["review_rules"]["passes"],
                         {name: {"applied": [".assay-review.md"], "omitted": []} for name in ("general", "contracts")})
        with seams.seam("post_comment", publication) as posted:
            cli.publish("acme/repo#1", report["head"], report)
        self.assertIn("Repository guidance, general", posted.call_args.args[3])
        # Off the default branch, as for the regular review, the rules are withheld and say why.
        report = run("not-default-branch")
        self.assertFalse(any("Flag every unchecked return value." in prompt for prompt in prompts))
        self.assertEqual(report["review_rules"]["state"], "not-default-branch")

    def test_receipt_is_pending_before_the_send_and_confirmed_after_the_flush(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            seen = []
            class Watching(io.StringIO):
                def write(self, text):
                    records = [json.loads(line) for line in log.read_text().splitlines() if line] if log.exists() else []
                    seen.append(([r for r in records if "id" in r] != [], [r for r in records if "confirm" in r]))
                    return super().write(text)
            call = {"jsonrpc":"2.0", "id":1, "method":"tools/call", "params":{"name":"diff","arguments":{"path":"x.py"}}}
            f1_navigator.serve(nav, [json.dumps(call)], Watching(), log)
            # While the response was written the receipt was on disk, pending; it was confirmed after.
            self.assertTrue(seen and all(pending and not confirmed for pending, confirmed in seen))
            self.assertEqual(self.opened(nav, log)[0], {"x.py"})

    def test_a_page_pending_at_shutdown_counts_as_unread(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            call = {"jsonrpc":"2.0", "id":1, "method":"tools/call", "params":{"name":"diff","arguments":{"path":"x.py"}}}
            class Killed(io.StringIO):
                def write(self, text):
                    raise SystemExit("killed between the receipt and the send")
            with self.assertRaises(SystemExit):
                f1_navigator.serve(nav, [json.dumps(call)], Killed(), log)
            self.assertEqual(self.opened(nav, log), (set(), set()))
            # Torn records and confirmations of unknown receipts count for nothing either.
            text = log.read_text() + '\n{"confirm":"9:9"}\n\n{"id":"7:1","path":"x.'
            self.assertEqual(list(f1_navigator.receipts(text)), [])

    def test_one_binary_window_for_read_diff_and_search(self):
        late = b"late needle\n" + b"a" * 8100 + b"\0\n"
        early = b"early needle\0\n"
        (self.repo / "late.txt").write_bytes(late)
        (self.repo / "early.bin").write_bytes(early)
        self.git("add", ".")
        self.git("commit", "-qm", "binary windows")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            self.assertEqual(nav.call("read", {"path": "late.txt", "limit": 1})["rows"][0]["text"], "late needle")
            self.assertIn("+late needle", [row["text"] for row in nav.call("diff", {"path": "late.txt"})["rows"]])
            self.assertEqual([m["path"] for m in nav.call("search", {"query": "needle"})["matches"]], ["late.txt"])
            with self.assertRaises(f1_navigator.InputError):
                nav.call("read", {"path": "early.bin"})

    def test_deletion_at_the_end_cites_only_existing_head_lines(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "x.py").write_text("".join(f"line {n}\n" for n in range(1, 6)))
        (self.repo / "y.py").write_text("caller\n")
        self.git("add", ".")
        self.git("commit", "-qm", "five lines")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").write_text("".join(f"line {n}\n" for n in range(1, 5)))
        self.git("commit", "-qam", "drop the last line")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            self.assertEqual(nav.patch_shape("x.py")[1], {4})
            def kept(line):
                item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                            changed_file="x.py", changed_line=line)
                return len(f1.validated([item], nav)[0])
            self.assertEqual([kept(4), kept(5)], [1, 0])

    def test_help_from_either_f1_setting_is_filtered_from_context(self):
        from cursor_pr import context
        for enabled, other in (("0", True), ("1", False)):
            with patch.dict(os.environ, {"REVIEW_F1_ENABLED": enabled}):
                self.assertTrue(context.is_review_summary(discovery.help_text(f1=other)))

    def test_non_utf8_path_is_valid_json_and_round_trips(self):
        raw = b"caf\xe9.py"
        oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input=b"needle here\n",
                             capture_output=True, check=True).stdout.strip()
        subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + oid + b"," + raw],
                       cwd=self.repo, check=True)
        self.git("commit", "-qm", "latin-1 name")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def tool(name, arguments):
                reply = f1_navigator.reply(nav, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                 "params": {"name": name, "arguments": arguments}})
                text = json.dumps(reply)
                text.encode("utf-8")
                self.assertNotIn("\\ud", text)
                self.assertFalse(reply["result"]["isError"], text)
                return json.loads(reply["result"]["content"][0]["text"])
            shown = next(c["path"] for c in tool("list_changed", {})["changes"] if c["path"] != "x.py")
            self.assertEqual(shown, "caf\\xe9.py")
            self.assertIn("+needle here", [row["text"] for row in tool("diff", {"path": shown})["rows"]])
            self.assertEqual(tool("read", {"path": shown})["rows"][0]["text"], "needle here")
            self.assertIn(shown, [m["path"] for m in tool("search", {"query": "needle"})["matches"]])
            item = dict(file=shown, start_line=1, end_line=1, message="m", severity="high",
                        changed_file=shown, changed_line=1)
            self.assertEqual(len(f1.validated([item], nav)[0]), 1)

    def test_a_wide_anchor_must_name_its_cause(self):
        self.git("checkout", "--", "x.py")
        source = [f"line {n}" for n in range(1, 61)]
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        self.git("commit", "-qam", "sixty lines")
        base = self.git("rev-parse", "HEAD")
        source[2] = "changed"
        (self.repo / "x.py").write_text("\n".join(source) + "\n")
        self.git("commit", "-qam", "change line 3")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def kept(start, end, cause):
                item = dict(file="x.py", start_line=start, end_line=end, message="m", severity="high",
                            changed_file="x.py", changed_line=cause)
                return len(f1.validated([item], nav)[0])
            self.assertEqual([kept(1, 60, 30), kept(1, 60, 3), kept(1, 10, 30)], [0, 1, 1])

    def test_patch_shape_reads_a_large_diff_in_one_raw_pass(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "big.txt").write_text("".join(f"old {n}\n" for n in range(200_000)))
        self.git("add", ".")
        self.git("commit", "-qm", "big")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "big.txt").write_text("".join(f"new {n}\n" for n in range(200_000)))
        self.git("commit", "-qam", "rewrite")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            # Not the paged reader with its per-call limit and per-row decoding.
            with patch.object(nav, "line_rows", side_effect=AssertionError("paged reader")):
                rows, heads, mode = nav.patch_shape("big.txt")
            self.assertEqual((len(rows), len(heads), mode), (400_000, 200_000, False))

    def add_raw(self, raw, content):
        oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input=content,
                             capture_output=True, check=True).stdout.strip()
        subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + oid + b"," + raw],
                       cwd=self.repo, check=True)

    def test_shown_names_never_collide(self):
        self.add_raw(b"caf\xe9.py", b"latin\n")
        self.add_raw(b"caf\\xe9.py", b"backslash\n")
        self.add_raw(b"\\xe9\xff", b"first\n")
        self.add_raw(b"\xe9\\xff", b"second\n")
        self.git("commit", "-qm", "colliding names")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            shown = [c["path"] for c in nav.call("list_changed", {})["changes"]]
            self.assertEqual(len(set(shown)), 5)
            contents = sorted(nav.call("read", {"path": path})["rows"][0]["text"] for path in shown if path != "x.py")
            self.assertEqual(contents, ["backslash", "first", "latin", "second"])

    def test_non_utf8_findings_report_shown_paths_and_resolve_search_results(self):
        self.add_raw(b"caf\xe9.py", b"changed\n")
        self.git("commit", "-qm", "changed latin-1 name")
        self.add_raw(b"other\xe9.py", b"unchanged caller\n")
        self.git("commit", "-qm", "unchanged latin-1 name")
        middle = self.git("rev-parse", "HEAD")
        self.add_raw(b"caf\xe9.py", b"changed again\n")
        self.git("commit", "-qm", "change")
        with contextlib.closing(f1_navigator.Navigator(self.repo, middle, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            item = dict(file="other\\xe9.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="caf\\xe9.py", changed_line=1)
            findings = f1.validated([item], nav)[0]
            self.assertEqual([f["path"] for f in findings], ["other\\xe9.py"])
            json.dumps(findings, ensure_ascii=False).encode("utf-8")

    def test_coverage_is_bounded(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            receipt = {"path": "x.py", "column": 1, "rows": [[n, None, True] for n in range(1, 8)]}
            self.assertEqual(f1_navigator.coverage(nav, [receipt], seconds=-1), (set(), {"x.py"}))
            self.assertEqual(f1_navigator.coverage(nav, [receipt])[0], {"x.py"})
            calls = []
            original = nav.patch_shape
            def shape(path, seconds=f1_navigator.SHAPE_SECONDS):
                calls.append(seconds)
                return original(path, seconds=seconds)
            nav.shapes.clear()
            with patch.object(nav, "patch_shape", shape):
                f1_navigator.coverage(nav, [receipt], seconds=5)
            self.assertTrue(calls and all(seconds <= 5 for seconds in calls))

    def test_failed_pass_after_its_prompt_was_sent_still_received_the_rules(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        (self.repo / ".assay-review.md").write_text("Rule.\n")
        (self.repo / "x.py").write_text("old base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "rules")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").write_text("new head\n")
        self.git("commit", "-qam", "change")
        profile = self.root / "login/codex"
        profile.mkdir(parents=True)
        (profile / "fail-contracts").touch()
        argv = ["cursor-review", "--f1", "--repo", str(self.repo), "--base", base]
        out = io.StringIO()
        with (patch("sys.argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()),
              patch.object(f1.guidance_target, "withheld", return_value=None)):
            cli.main()
        report = json.loads(out.getvalue())
        self.assertEqual([row["state"] for row in report["passes"]], ["called", "failed"])
        self.assertNotIn("state", report["review_rules"]["passes"]["contracts"])

    def test_literal_backslash_and_escaped_bytes_never_print_the_same(self):
        self.add_raw(b"caf\\xe9.py", b"needle literal\n")
        self.git("commit", "-qm", "literal name")
        base = self.git("rev-parse", "HEAD")
        self.add_raw(b"other\\xe9.py", b"needle other literal\n")
        self.add_raw(b"other\xe9.py", b"needle other latin\n")
        self.add_raw(b"caf\xe9.py", b"needle latin\n")
        self.git("commit", "-qm", "changed latin-1 name")
        head = self.git("rev-parse", "HEAD")
        with (contextlib.closing(f1_navigator.Navigator(self.repo, base, head, str(self.root))) as server,
              contextlib.closing(f1_navigator.Navigator(self.repo, base, head, str(self.root))) as parent):
            matches = server.call("search", {"query": "needle"})["matches"]
            texts = {m["path"]: server.call("read", {"path": m["path"]})["rows"][0]["text"] for m in matches}
            self.assertEqual(texts, {"caf\\\\xe9.py": "needle literal", "caf\\xe9.py": "needle latin",
                                     "other\\\\xe9.py": "needle other literal", "other\\xe9.py": "needle other latin"})
            self.assertEqual({c["path"] for c in server.call("list_changed", {})["changes"]} - {"x.py"},
                             {"caf\\xe9.py", "other\\\\xe9.py", "other\\xe9.py"})
            for name in texts:
                self.assertEqual(server.real(name), parent.real(name))
            with self.assertRaises(f1_navigator.InputError):
                server.real("a\\x41.py")  # Not the encoding: a backslash is always doubled.
            item = dict(file="a\\q.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="caf\\xe9.py", changed_line=1)
            findings, dropped = f1.validated([item, dict(item, file="caf\\xe9.py")], server)
            self.assertEqual((len(findings), len(dropped)), (1, 1))

    def test_only_genuine_shape_failures_are_cached(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            # A Git error is not retried.
            with patch.object(nav, "diff_command", return_value=["diff", "--no-such-option"]) as command:
                for _ in range(3):
                    with self.assertRaises(f1_navigator.InputError):
                        nav.patch_shape("x.py")
                self.assertEqual(command.call_count, 1)
            nav.shape_failures.clear()
            # Running out of what is left of a replay deadline is retried later, with a fresh budget.
            command = nav.command
            nav.command = ["/bin/sleep"]
            with patch.object(nav, "diff_command", return_value=["5"]):
                receipt = {"path": "x.py", "column": 1, "rows": [[1, None, True]]}
                self.assertEqual(f1_navigator.coverage(nav, [receipt], seconds=0.2), (set(), {"x.py"}))
                with self.assertRaises(f1_navigator.InputError):
                    nav.patch_shape("x.py", seconds=0.2)
            self.assertEqual(nav.shape_failures, set())
            nav.command = command
            self.assertTrue(nav.patch_shape("x.py")[0])
            # Outrunning the full limit is cached.
            nav.shapes.clear()
            nav.command = ["/bin/sleep"]
            with (patch.object(f1_navigator, "SHAPE_SECONDS", 0.2),
                  patch.object(nav, "diff_command", return_value=["5"])):
                with self.assertRaises(f1_navigator.InputError):
                    nav.patch_shape("x.py", seconds=0.2)
            self.assertEqual(nav.shape_failures, {"x.py"})

    def test_one_path_form_and_unanchored_publication(self):
        from cursor_pr import forge_status, inline
        self.add_raw(b"dir\\file.py", b"backslash\n")
        self.add_raw(b"caf\xe9.py", b"latin\n")
        self.git("commit", "-qm", "names a forge cannot take")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def item(name):
                return dict(file=name, start_line=1, end_line=1, message="m", severity="high",
                            changed_file=name, changed_line=1)
            # The escaped name goes to the navigator unchanged: it is decoded once, not twice.
            findings, dropped = f1.validated([item("dir\\\\file.py"), item("caf\\xe9.py"), item("x.py")], nav)
            self.assertEqual(dropped, [])
            self.assertEqual([(f["path"], f.get("anchored", True)) for f in findings],
                             [("dir\\\\file.py", False), ("caf\\xe9.py", False), ("x.py", True)])
        value = {"findings": [dict(f, title="Regression") for f in findings]}
        rows, left = inline.comments(value)
        self.assertEqual(([row[0] for row in rows], left), (["x.py"], 2))
        self.assertEqual([row["path"] for row in forge_status.annotation_rows(value["findings"], ())], ["x.py"])

    def test_a_proven_cause_survives_a_spent_budget_for_the_anchor(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "x.py").write_text("".join(f"line {n}\n" for n in range(1, 21)))
        (self.repo / "z.py").write_text("z\n")
        self.git("add", ".")
        self.git("commit", "-qm", "files")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "x.py").write_text("".join(f"line {n}\n" if n != 3 else "changed\n" for n in range(1, 21)))
        (self.repo / "z.py").write_text("z changed\n")
        self.git("commit", "-qam", "both")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            nav.patch_shape("x.py")  # The cause's shape is known; the anchor's is not, and the budget is spent.
            item = dict(file="z.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            self.assertEqual(len(f1.validated([item], nav, {"seconds": 0})[0]), 1)

    def test_coverage_replay_shares_one_budget_inside_the_poller_deadline(self):
        from cursor_pr import supervise
        self.assertGreaterEqual(f1.deadline(),
                                2 * (f1.PASS_SECONDS + supervise.GRACE_SECONDS + 10) + f1.REPLAY_SECONDS + 900)
        os.environ["REVIEW_F1_ENABLED"] = "1"
        budgets = []
        original = f1_navigator.coverage
        def slow(nav, receipts, seconds=f1_navigator.SHAPE_SECONDS):
            budgets.append(seconds)
            time.sleep(0.25)
            return original(nav, receipts, seconds=seconds)
        with patch.object(f1, "REPLAY_SECONDS", 0.3), patch.object(f1_navigator, "coverage", slow):
            code, report = self.call()
        self.assertEqual(len(budgets), 2)
        self.assertEqual(budgets[0], 0.3)
        self.assertLess(budgets[1], 0.1)

    def test_report_lists_spell_colliding_names_apart(self):
        self.add_raw(b"caf\\xe9.py", b"literal\n")
        self.add_raw(b"caf\xe9.py", b"latin\n")
        self.git("commit", "-qm", "two names")
        os.environ["REVIEW_F1_ENABLED"] = "1"
        code, report = self.call()
        self.assertEqual(report["omitted"], sorted(["caf\\\\xe9.py", "caf\\xe9.py"]))
        self.assertEqual(report["passes"][0]["diff_paths"], ["x.py"])

    def test_validation_draws_on_the_shared_shape_budget(self):
        with contextlib.closing(self.two_file_change()) as nav:
            item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            nav.shapes.clear()
            with patch.object(nav, "patch_shape", side_effect=AssertionError("budget spent")):
                self.assertEqual(f1.validated([item], nav, {"seconds": 0})[0], [])
            budget = {"seconds": 100}
            self.assertEqual(len(f1.validated([item], nav, budget)[0]), 1)
            self.assertLess(budget["seconds"], 100)
            # A known shape costs nothing, even with the budget spent.
            self.assertEqual(len(f1.validated([item], nav, {"seconds": 0})[0]), 1)

    def test_a_huge_single_line_is_never_held_whole(self):
        import tracemalloc
        self.git("checkout", "--", "x.py")
        (self.repo / "min.js").write_text("a" * 4_000_000 + "\n")
        self.git("add", ".")
        self.git("commit", "-qm", "minified")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "min.js").write_text("b" * 4_000_000 + "\n")
        self.git("commit", "-qam", "rebuilt")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            tracemalloc.start()
            try:
                rows, heads, mode = nav.patch_shape("min.js")
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        self.assertEqual((len(rows), heads, mode), (2, {1}, False))
        self.assertLess(peak, 1_000_000)

    def test_shape_deadline_covers_the_binary_checks(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            original = nav.small
            def slow(*args, timeout=45):
                # A cold object store: each tree lookup takes longer than the time left.
                time.sleep(min(timeout, 1.5))
                if timeout < 1.5:
                    raise subprocess.TimeoutExpired(args, timeout)
                return original(*args)
            started = time.monotonic()
            with patch.object(nav, "small", slow), self.assertRaises((ValueError, subprocess.SubprocessError)):
                nav.patch_shape("x.py", seconds=0.3)
            self.assertLess(time.monotonic() - started, 1.2)
            # Running out of a short budget is not a failure of the diff, and no binary answer was guessed.
            self.assertEqual((nav.shape_failures, nav.binary), (set(), {}))
            self.assertTrue(nav.patch_shape("x.py")[0])

    def test_receipts_stream_and_are_capped_per_pass(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            call = {"jsonrpc":"2.0", "id":1, "method":"tools/call", "params":{"name":"diff","arguments":{"path":"x.py"}}}
            with patch.object(f1_navigator, "MAX_RECEIPTS", 2):
                f1_navigator.serve(nav, [json.dumps(call)] * 3, io.StringIO(), log)
            records = [json.loads(line) for line in log.read_text().splitlines() if line]
            self.assertEqual((sum("id" in r for r in records), sum("confirm" in r for r in records)), (2, 2))
        # Receipts are read one line at a time, never as one text.
        def lines():
            yield json.dumps({"id": "1:0", "path": "x.py", "column": 1, "rows": [[1, None, True]]}) + "\n"
            yield json.dumps({"confirm": "1:0"}) + "\n"
            raise AssertionError("read past the first receipt")
        self.assertEqual(next(iter(f1_navigator.receipts(lines())))["id"], "1:0")

    def test_parsing_the_receipts_draws_on_the_replay_budget(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        budgets = []
        original_receipts, original_coverage = f1_navigator.receipts, f1_navigator.coverage
        def slow_receipts(lines):
            time.sleep(0.25)
            return original_receipts(lines)
        def watched(nav, receipts, seconds=f1_navigator.SHAPE_SECONDS):
            budgets.append(seconds)
            return original_coverage(nav, receipts, seconds=seconds)
        with (patch.object(f1, "REPLAY_SECONDS", 0.3), patch.object(f1_navigator, "receipts", slow_receipts),
              patch.object(f1_navigator, "coverage", watched)):
            self.call()
        self.assertEqual(len(budgets), 2)
        self.assertLess(budgets[1], 0.1)

    def test_a_dropped_row_says_whether_the_budget_or_git_stopped_its_check(self):
        with contextlib.closing(self.two_file_change()) as nav:
            item = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            row = {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression"}
            nav.shapes.clear()
            # Refused before it started: nothing is left of the budget.
            with patch.object(nav, "patch_shape", side_effect=AssertionError("a shape was computed")):
                self.assertEqual(f1.validated([item], nav, {"seconds": 0}), ([], [dict(row, reason="shape budget spent")]))
            # Refused before it finished: the diff used all the time the budget had left.
            def outrun(path, seconds=None):
                budget["seconds"] = 0
                raise f1_navigator.InputError("Git could not finish reading this frozen diff.")
            budget = {"seconds": 100}
            with patch.object(nav, "patch_shape", outrun):
                self.assertEqual(f1.validated([item], nav, budget), ([], [dict(row, reason="shape budget spent")]))
            # A diff Git could not read at all is not the budget's doing, even with none left.
            def failed(path, seconds=None):
                budget["seconds"] = 0
                nav.shape_failures.add(path)
                raise f1_navigator.InputError("Git could not finish reading this frozen diff.")
            budget = {"seconds": 100}
            with patch.object(nav, "patch_shape", failed):
                self.assertEqual(f1.validated([item], nav, budget), ([], [dict(row, reason="shape unavailable")]))
            # A later finding that cites the path once the budget is spent is told the same.
            spent = {"seconds": 0}
            self.assertEqual(f1.validated([item], nav, spent), ([], [dict(row, reason="shape unavailable")]))
            self.assertEqual(spent, {"seconds": 0})  # Nothing was spent on a diff Git had already failed on.
            nav.shape_failures.clear()
            budget = {"seconds": 100}
            with patch.object(nav, "patch_shape", side_effect=f1_navigator.InputError("Git is unavailable")):
                self.assertEqual(f1.validated([item], nav, budget), ([], [dict(row, reason="shape unavailable")]))
                self.assertLess(budget["seconds"], 100)
            # Once the cause's shape is known, a spent budget for the anchor no longer drops the finding.
            nav.patch_shape("x.py")
            self.assertEqual(len(f1.validated([item], nav, {"seconds": 0})[0]), 1)

    def test_a_cause_that_is_not_a_shown_path_is_its_own_reason(self):
        with contextlib.closing(self.two_file_change()) as nav:
            bad = dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                       changed_file="dir\\file.py", changed_line=1)
            row = {"path": "y.py", "line": 1, "end_line": 1, "title": "Regression", "reason": "invalid changed_file"}
            self.assertEqual(f1.validated([bad], nav), ([], [row]))
            # A cause that is not a string at all, or not text a path can be read from, names no path either.
            # It costs the row, not the pass.
            for cause in ([], 123, None, "dir\\\ud800"):
                self.assertEqual(f1.validated([dict(bad, changed_file=cause)], nav), ([], [row]), repr(cause))
            # An anchor check that cannot answer is what stopped the tie, so it is the row's reason.
            with patch.object(nav, "patch_shape", side_effect=f1_navigator.InputError("Git is unavailable")):
                budget = {"seconds": 100}
                self.assertEqual(f1.validated([dict(bad, file="x.py", start_line=3, end_line=3)], nav, budget),
                                 ([], [{"path": "x.py", "line": 3, "end_line": 3, "title": "Regression",
                                        "reason": "shape unavailable"}]))
            # The anchor is still checked apart: one that ties keeps the finding.
            self.assertEqual(len(f1.validated([dict(bad, file="x.py", start_line=3, end_line=3)], nav)[0]), 1)
            self.assertEqual(len(f1.validated([dict(bad, file="x.py", start_line=3, end_line=3, changed_file=[])],
                                              nav)[0]), 1)

    def test_every_reason_a_dropped_row_can_carry_is_a_key_of_the_comment_mapping(self):
        """validated emits no reason the comment cannot name, and each reason reaches its row."""
        def reasons(findings, nav, budget=None):
            return {row["reason"] for row in f1.validated(findings, nav, budget)[1]}
        with contextlib.closing(self.two_file_change()) as nav:
            def item(**changes):
                return dict(dict(file="y.py", start_line=1, end_line=1, message="m", severity="high",
                                 changed_file="y.py", changed_line=1), **changes)
            named = item(file="x.py", changed_file="x.py", changed_line=3)
            seen = (reasons(["not a finding"], nav)                                   # not an item
                    | reasons([item(start_line=5, end_line=4)], nav)                   # an unusable anchor
                    | reasons([item()], nav)                                          # every check answered, none tied
                    | reasons([item(changed_file=[])], nav)                            # no path as the cause
                    | reasons([named], nav, {"seconds": 0}))                           # nothing left of the budget
            with patch.object(nav, "patch_shape", side_effect=f1_navigator.InputError("Git is unavailable")):
                seen |= reasons([named], nav)                                         # Git could not shape it
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 1):
                nav.shapes.clear()
                seen |= reasons([named], nav)                                         # over the row cap
            self.assertEqual(seen, set(f1.COMMENT_REASON))
            self.assertEqual({f1.comment_reason(reason) for reason in seen},
                             {f1.COMMENT_LABEL, "malformed finding", "invalid head anchor or message"})
            # The split reasons stay apart in the report: the label is only what the comment shows.
            self.assertEqual(len(seen), 7)
            with self.assertRaises(KeyError):
                f1.comment_reason("a reason no check emits")
            # A publication prepared by the previous build and replayed after a restart keeps its rows as
            # saved: the one reason they carry then posts under the same label, and nothing else does.
            self.assertEqual(f1.comment_reason("not tied to a changed hunk"), f1.COMMENT_LABEL)
            self.assertEqual(set(f1.PREPARED_REASON) - set(f1.COMMENT_REASON), {"not tied to a changed hunk"})

    def test_a_diff_over_the_row_cap_is_its_own_reason(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "many.txt").write_text("".join(f"old {n}\n" for n in range(20)))
        self.git("add", ".")
        self.git("commit", "-qm", "many")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "many.txt").write_text("".join(f"new {n}\n" for n in range(20)))
        self.git("commit", "-qam", "rewrite")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            def item(path="many.txt", cause="many.txt"):
                return dict(file=path, start_line=1, end_line=1, message="m", severity="high",
                            changed_file=cause, changed_line=1)
            row = {"path": "many.txt", "line": 1, "end_line": 1, "title": "Regression"}
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                # No pass was served any line of the diff, so the cap leaves nothing to tie the finding to.
                self.assertEqual(f1.validated([item()], nav), ([], [dict(row, reason="diff too large to check")]))
                self.assertEqual(nav.too_large, {"many.txt"})
                # A finding on x.py, which this change does not touch, names the capped diff as its cause.
                self.assertEqual(f1.validated([item("x.py")], nav), ([], [dict(row, path="x.py",
                                                                              reason="diff too large to check")]))
                # A line the tools did not give is answered without the diff, so the cap is not what stopped it.
                self.assertEqual(f1.validated([dict(item("x.py"), changed_line=line) for line in (-1, None)], nav)[1],
                                 [dict(row, path="x.py", reason="not tied")] * 2)
            # Under a cap the diff fits, every line is changed and the finding is kept.
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 50):
                nav.too_large.clear()
                nav.shape_failures.clear()
                self.assertEqual(len(f1.validated([item()], nav)[0]), 1)

    def test_a_shape_with_too_many_changed_rows_is_a_cached_failure(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "many.txt").write_text("".join(f"old {n}\n" for n in range(20)))
        self.git("add", ".")
        self.git("commit", "-qm", "many")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "many.txt").write_text("".join(f"new {n}\n" for n in range(20)))
        self.git("commit", "-qam", "rewrite")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                with self.assertRaises(f1_navigator.InputError):
                    nav.patch_shape("many.txt")
            self.assertEqual((nav.shape_failures, nav.shapes), ({"many.txt"}, {}))
            # The cap is per path, so one large diff never uses up what another needs.
            nav.shape_failures.clear()
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 50):
                self.assertEqual(len(nav.patch_shape("many.txt")[0]), 40)
                nav.shapes["other.txt"] = nav.shapes.pop("many.txt")
                self.assertEqual(len(nav.patch_shape("many.txt")[0]), 40)

    def test_a_cached_shape_costs_a_few_bytes_per_row(self):
        import tracemalloc
        self.git("checkout", "--", "x.py")
        (self.repo / "big.txt").write_text("".join(f"old {n}\n" for n in range(100_000)))
        self.git("add", ".")
        self.git("commit", "-qm", "big")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "big.txt").write_text("".join(f"new {n}\n" for n in range(100_000)))
        self.git("commit", "-qam", "rewrite")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            tracemalloc.start()
            try:
                rows, heads, mode = nav.patch_shape("big.txt")
                held, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            # 200,000 rows and 100,000 head lines, held in well under 16 bytes each.
            self.assertEqual((len(rows), len(heads)), (200_000, 100_000))
            self.assertLess(held, 300_000 * 16)
            self.assertLess(peak, 300_000 * 16)  # Building the shape holds no Python set of lines either.
            first, last = min(rows), max(rows)
            self.assertTrue(first in rows and first - 1 not in rows and last + 1 not in rows
                            and 100_000 in heads and 100_001 not in heads and "1" not in heads)

    def test_a_served_added_line_of_a_diff_over_the_cap_can_still_be_cited(self):
        self.git("checkout", "--", "x.py")
        (self.repo / "many.txt").write_text("".join(f"old {n}\n" for n in range(20)))
        self.git("add", ".")
        self.git("commit", "-qm", "many")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "many.txt").write_text("".join(f"new {n}\n" for n in range(20)))
        self.git("commit", "-qam", "rewrite")
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            # One page of the patch: its headers, the 20 removals and the first added lines.
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "diff", "arguments": {"path": "many.txt", "limit": 30}}}
            f1_navigator.serve(nav, [json.dumps(call)], io.StringIO(), log)
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                complete, touched = self.opened(nav, log)
                def kept(line):
                    item = dict(file="many.txt", start_line=line, end_line=line, message="m", severity="high",
                                changed_file="many.txt", changed_line=line)
                    return len(f1.validated([item], nav)[0])
                # The diff is never credited, but an added line the pass was served can be cited;
                # one it was not served cannot.
                self.assertEqual((complete, touched), (set(), {"many.txt"}))
                self.assertEqual((kept(3), kept(19)), (1, 0))
        # A replay whose budget ran out before the shape still keeps the lines the pass was served.
        with contextlib.closing(f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                receipts = f1_navigator.receipts(log.read_text())
                self.assertEqual(f1_navigator.coverage(nav, receipts, seconds=-1), (set(), {"many.txt"}))
                # The first check of the path, as a cause only, learns it is too large and still answers.
                item = dict(file="x.py", start_line=1, end_line=1, message="m", severity="high",
                            changed_file="many.txt", changed_line=3)
                self.assertEqual(len(f1.validated([item], nav)[0]), 1)
                self.assertEqual((kept(3), kept(19)), (1, 0))
                # The next pass's replay starts afresh: it cites only what that pass was served.
                f1_navigator.coverage(nav, [])
                self.assertEqual(kept(3), 0)

    def test_a_spent_replay_budget_credits_nothing_more(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            nav.patch_shape("x.py")  # Even a shape already known credits nothing past the deadline.
            read = []
            def receipts():
                for n in range(3):
                    read.append(n)
                    yield {"path": "x.py", "column": 1, "rows": [[row, None, True] for row in range(1, 10)]}
            self.assertEqual(f1_navigator.coverage(nav, receipts(), seconds=-1), (set(), {"x.py"}))
            # The log is still read to its end, within the reader's caps, for the lines it served.
            self.assertEqual(read, [0, 1, 2])
            self.assertEqual(f1_navigator.coverage(nav, receipts())[0], {"x.py"})
    def large_rewrite(self, name="many.txt", executable=False):
        self.git("checkout", "--", "x.py")
        (self.repo / name).write_text("".join(f"old {n}\n" for n in range(20)))
        self.git("add", ".")
        self.git("commit", "-qm", "many")
        base = self.git("rev-parse", "HEAD")
        (self.repo / name).write_text("".join(f"new {n}\n" for n in range(20)))
        self.git("add", ".")
        if executable:
            self.git("update-index", "--chmod=+x", name)
        self.git("commit", "-qm", "rewrite")
        return f1_navigator.Navigator(self.repo, base, self.git("rev-parse", "HEAD"), str(self.root))

    def test_served_lines_are_collected_past_the_coverage_deadline(self):
        with contextlib.closing(self.large_rewrite()) as nav:
            log = self.root / "served"
            # Two pages: the headers and the 20 removals, then the 20 additions.
            calls = [{"jsonrpc": "2.0", "id": n, "method": "tools/call",
                      "params": {"name": "diff", "arguments": {"path": "many.txt", "start_line": start, "limit": 25}}}
                     for n, start in ((1, 1), (2, 26))]
            f1_navigator.serve(nav, [json.dumps(c) for c in calls], io.StringIO(), log)
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                with self.assertRaises(f1_navigator.InputError):
                    nav.patch_shape("many.txt")
                # The budget is spent: nothing is credited, but the second page's lines can be cited.
                self.assertEqual(f1_navigator.coverage(nav, f1_navigator.receipts(log.read_text()), seconds=-1),
                                 (set(), {"many.txt"}))
                item = dict(file="many.txt", start_line=18, end_line=18, message="m", severity="high",
                            changed_file="many.txt", changed_line=18)
                self.assertEqual(len(f1.validated([item], nav)[0]), 1)
                # The served lines are looked up sorted, not scanned for each finding.
                self.assertIsInstance(nav.served_heads["many.txt"], f1_navigator.Lines)

    def test_a_mode_change_on_a_diff_over_the_cap_stays_a_file_level_cause(self):
        with contextlib.closing(self.large_rewrite("run.sh", executable=True)) as nav:
            with patch.object(f1_navigator, "MAX_SHAPE_ROWS", 10):
                # The finding's own check is the first to shape the diff and learn it is over the cap.
                item = dict(file="x.py", start_line=1, end_line=1, message="m", severity="high",
                            changed_file="run.sh", changed_line=0)
                self.assertEqual(len(f1.validated([item], nav)[0]), 1)
                self.assertEqual(len(f1.validated([dict(item, file="run.sh")], nav)[0]), 1)

    def test_a_timed_out_git_call_is_an_input_error(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            nav.command = ["/bin/sleep"]
            with self.assertRaises(f1_navigator.InputError):
                nav.small("5", timeout=0.1)

    def test_the_reader_caps_receipts_and_lines(self):
        def page(n):
            return (json.dumps({"id": f"1:{n}", "path": "x.py", "column": 1, "rows": [[1, None, True]]}) + "\n"
                    + json.dumps({"confirm": f"1:{n}"}) + "\n")
        with patch.object(f1_navigator, "MAX_RECEIPTS", 2):
            # Several server processes writing to one log still give one pass at most the cap.
            self.assertEqual(len(list(f1_navigator.receipts("".join(page(n) for n in range(5))))), 2)
            self.assertEqual(len(list(f1_navigator.receipts(io.StringIO("".join(page(n) for n in range(5)))))), 2)
            # Lines that are not receipts count toward the bound as well.
            self.assertEqual(list(f1_navigator.receipts(io.StringIO("junk\n" * 1000 + page(0)))), [])
        # Receipts never confirmed are not all kept: only the newest few wait for a confirmation.
        unconfirmed = "".join(json.dumps({"id": f"1:{n}", "path": "x.py", "column": 1, "rows": []}) + "\n"
                              for n in range(100))
        self.assertEqual(list(f1_navigator.receipts(unconfirmed + json.dumps({"confirm": "1:0"}) + "\n")), [])
        self.assertEqual(len(list(f1_navigator.receipts(unconfirmed + json.dumps({"confirm": "1:99"}) + "\n"))), 1)

    def test_an_interrupt_skips_the_coverage_replay(self):
        work = self.root / "work"
        work.mkdir()
        (work / "served.jsonl").write_text("")
        replays = []
        for error, raised in ((KeyboardInterrupt(), KeyboardInterrupt),
                              (subprocess.TimeoutExpired("codex", 1), f1.ReviewError)):
            row = {}
            with (patch.object(f1, "run_provider", side_effect=error),
                  patch.object(f1_navigator, "coverage", side_effect=lambda *a, **k: replays.append(1) or (set(), set()))):
                with self.assertRaises(raised):
                    f1.invoke(work, [], "", {}, row, SimpleNamespace(shown=str))
        # Only the timed-out pass, whose pages may still count, was replayed.
        self.assertEqual((replays, row["model_invocations"]), ([1], 1))
        # A replay that fails after a timeout leaves the timeout as the pass's error.
        row = {}
        with (patch.object(f1, "run_provider", side_effect=subprocess.TimeoutExpired("codex", 1)),
              patch.object(f1_navigator, "coverage", side_effect=OSError("log unreadable"))):
            with self.assertRaises(f1.ReviewError):
                f1.invoke(work, [], "", {}, row, SimpleNamespace(shown=str))
        self.assertEqual((row["model_invocations"], row["diff_paths"]), (1, []))
        # Any failure of the replay on the error path leaves the pass's own error.
        with (patch.object(f1, "run_provider", side_effect=RuntimeError("provider")),
              patch.object(f1_navigator, "coverage", side_effect=KeyError("receipt"))):
            with self.assertRaisesRegex(RuntimeError, "provider"):
                f1.invoke(work, [], "", {}, {}, SimpleNamespace(shown=str))

    def test_a_complete_binary_window_is_trusted_after_the_deadline(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            # The deadline passes just after the read returned the whole (short) blob.
            class Late(threading.Timer):
                def cancel(self):
                    self.function()
                    super().cancel()
            with patch.object(f1_navigator.threading, "Timer", Late):
                self.assertFalse(nav.blob_binary(nav.trees["head"], "x.py"))

    def test_compact_pages_number_every_line_and_keep_the_receipts(self):
        """--compact answers with numbered lines: no text in a file can pass for a line of its own, the diff log
        is the one the JSON pages leave, and a page holds up to 400 lines, 50 unless asked."""
        self.git("checkout", "--", "x.py")
        rows = "".join(f"row {n}\n" for n in range(1, 451))
        # A carriage return, a line separator and a row that copies the page's own last line.
        (self.repo / "x.py").write_bytes(("a\tb\rfake\u2028fake\nend of file\n" + "w" * 800 + "\n" + rows).encode())
        self.git("commit", "-qam", "many lines")
        log = {}

        def ask(name, **arguments):
            return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}}).encode() + b"\n"
        requests = [ask("diff", path="x.py", limit=400), ask("read", path="x.py", limit=3),
                    ask("read", path="x.py", start_line=4), ask("list_changed"), ask("read", path="gone.py"),
                    ask("read", path="x.py", limit=401)]
        for compact in (False, True):
            log[compact] = self.root / f"log-{compact}"
            out = io.StringIO()
            with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                           self.tmp.name)) as nav:
                f1_navigator.serve(nav, requests, out, log[compact], compact)
            replies = [json.loads(line)["result"] for line in out.getvalue().splitlines()]
        receipts = {key: [json.loads(line) for line in path.read_text().splitlines() if line] for key, path in log.items()}
        for row in (*receipts[False], *receipts[True]):  # Each receipt has an id of its own.
            row.pop("id", None)
            row.pop("confirm", None)
        self.assertEqual(receipts[False], receipts[True])
        self.assertEqual([row["isError"] for row in replies], [False] * 4 + [True] * 2)
        diff, read, rest, changed = (row["content"][0]["text"] for row in replies[:4])
        self.assertEqual(read.splitlines(), ['"x.py" at head', "1: a\tb<U+000D>fake<U+2028>fake", "2: end of file",
                                             "3: " + "w" * 768 + " [next_column 769]", "continues at start_line 4"])
        self.assertEqual((len(rest.splitlines()), rest.splitlines()[-1]), (52, "continues at start_line 54"))
        self.assertEqual(len(diff.splitlines()), 402)
        self.assertIn('"x.py" at diff_base...head (patch line|base line|head line: text)', diff.splitlines()[0])
        self.assertIn("6|1|: -old", diff.splitlines())
        self.assertIn("8||2: +end of file", diff.splitlines())
        self.assertEqual(json.loads(changed)["total"], 1)
        # The server takes the flag from its command line.
        done = subprocess.run([sys.executable, "-I", f1_navigator.__file__, "--repo", str(self.repo), "--base", self.base,
                               "--head", self.git("rev-parse", "HEAD"), "--compact"],
                              input=requests[1], capture_output=True, check=True)
        self.assertEqual(json.loads(done.stdout)["result"]["content"][0]["text"], read)
        # Without it a page keeps to 100 lines, which is what the Codex passes were measured with.
        for options, limit in ((), 100), (("--compact",), 400):
            done = subprocess.run([sys.executable, "-I", f1_navigator.__file__, "--repo", str(self.repo), "--base",
                                   self.base, "--head", self.git("rev-parse", "HEAD"), *options],
                                  input=b"".join(json.dumps(
                                      {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                                          "name": "read", "arguments": {"path": "x.py", "limit": size}}}
                                  ).encode() + b"\n" for size in (limit, limit + 1)), capture_output=True, check=True)
            self.assertEqual([bool(json.loads(line)["result"].get("isError")) for line in done.stdout.splitlines()],
                             [False, True])

    def test_a_compact_page_names_its_file_as_the_tools_do_and_keeps_windows_line_endings(self):
        (self.repo / "café\u202e.md").write_bytes(b"one\r\ntwo\rhalf\r\n")
        self.git("add", ".")
        self.git("commit", "-qm", "names")
        with tempfile.TemporaryDirectory() as scratch, contextlib.closing(f1_navigator.Navigator(
                str(self.repo), self.base, self.git("rev-parse", "HEAD"), scratch)) as nav:
            page = f1_navigator.compact("read", nav.call("read", {"path": "café\\u202e.md"}))
            self.assertEqual(page.split("\n"), ['"café\\\\u202e.md" at head', "1: one\r", "2: two<U+000D>half\r", "end of file"])
            self.assertEqual(nav.real(json.loads(page.partition(" at ")[0])), "café\u202e.md")

    def test_a_compact_page_keeps_to_its_bytes_and_continues(self):
        """A page the CLI would not pass on ends early. The receipts say what it held, so the coverage stays exact."""
        self.git("checkout", "--", "x.py")
        wide = "".join(f"{number} " + "\u2028" * 200 + "\n" for number in range(120))
        for number in range(100):
            (self.repo / f"{number:03}{'n' * 200}.py").write_text(wide if number == 0 else "needle " + "z" * 700 + "\n")
        self.git("add", ".")
        self.git("commit", "-qm", "wide")
        name = "000" + "n" * 200 + ".py"

        def ask(tool, **arguments):
            return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": tool, "arguments": arguments}}).encode() + b"\n"

        def pages(nav, log, tool, position, **arguments):
            texts, start = [], None
            while True:
                out = io.StringIO()
                f1_navigator.serve(nav, [ask(tool, **arguments, **({} if start is None else {position: start}))], out, log, True)
                texts.append(json.loads(out.getvalue())["result"]["content"][0]["text"])
                self.assertLessEqual(len(texts[-1].encode()), f1_navigator.COMPACT_PAGE_BYTES + 1000)
                if position == "start_line":
                    last = texts[-1].splitlines()[-1]
                    if last == "end of file":
                        return texts
                    start = int(last.removeprefix("continues at start_line "))
                else:
                    start = json.loads(texts[-1])["next_offset"]
                    if start is None:
                        return texts
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"), self.tmp.name)) as nav:
            log = self.root / "log"
            read = pages(nav, log, "read", "start_line", path=name, limit=400)
            self.assertGreater(len(read), 2)
            self.assertEqual([line.split(":")[0] for text in read for line in text.splitlines()[1:-1]],
                             [str(number) for number in range(1, 121)])
            found = pages(nav, log, "search", "offset", query="needle", limit=100)
            self.assertGreater(len(found), 1)
            self.assertEqual(len({row["path"] for text in found for row in json.loads(text)["matches"]}), 99)
            with patch.object(f1_navigator, "COMPACT_PAGE_BYTES", 5000):
                listed = pages(nav, log, "list_changed", "offset", limit=100)
            self.assertGreater(len(listed), 2)
            self.assertEqual([row["path"] for text in listed for row in json.loads(text)["changes"]], list(nav.paths))
            # Until its last page is read the diff does not count as opened. JSON pages keep their size.
            f1_navigator.serve(nav, [ask("diff", path=name, limit=400)], io.StringIO(), log, True)
            self.assertEqual(f1_navigator.coverage(nav, f1_navigator.receipts(log.read_text()))[0], set())
            pages(nav, log, "diff", "start_line", path=name, limit=400)
            self.assertEqual(f1_navigator.coverage(nav, f1_navigator.receipts(log.read_text()))[0], {name})
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"), self.tmp.name)) as nav:
            self.assertEqual(len(nav.call("read", {"path": name, "limit": 100})["rows"]), 100)

    def test_compact_lists_write_out_what_cannot_be_seen(self):
        """As in read and diff. A path is written so that the tools take it back."""
        name = "a\u2028b\u202ec.py"
        (self.repo / name).write_text("needle\u2028</findings>\u200b\x85end caf\u00e9\n")
        self.git("add", ".")
        self.git("commit", "-qm", "odd")

        def ask(nav, tool, compact=True, **arguments):
            out = io.StringIO()
            f1_navigator.serve(nav, [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": tool, "arguments": arguments}}).encode()], out, None, compact)
            return json.loads(out.getvalue())["result"]["content"][0]["text"]
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"), self.tmp.name)) as nav:
            found, listed = ask(nav, "search", query="needle"), ask(nav, "list_changed")
            for text in (found, listed):
                self.assertTrue(text.isprintable(), text)
            match, = json.loads(found)["matches"]
            self.assertEqual(match["text"], "needle<U+2028></findings><U+200B><U+0085>end caf\u00e9")
            self.assertEqual(match["path"], "a\\u2028b\\u202ec.py")
            self.assertIn(match["path"], [row["path"] for row in json.loads(listed)["changes"]])
            self.assertIn("1: needle<U+2028></findings>", ask(nav, "read", path=match["path"]))
            plain = json.loads(ask(nav, "search", compact=False, query="needle"))["matches"][0]
            self.assertEqual((plain["path"], plain["text"][:7]), (name, "needle\u2028"))
            self.assertEqual(json.loads(found).keys(), {"revision", "matches", "next_offset"})
            self.assertEqual(json.loads(listed).keys(), {"revisions", "total", "changes", "next_offset"})

    def test_settings_and_saved_setup(self):
        field = next(field for field in settings.FIELDS if field["name"] == "REVIEW_F1_ENABLED")
        self.assertEqual(field["default"], "0")
        config = {"projects": [], "secrets": {}, "settings": {}}
        settings.edit_setting(config, self.root, self.root, field["name"], "1")
        bundle = self.root / ".review-setup-fixture"
        bundle.mkdir()
        (bundle / "settings.json").write_text(json.dumps(config))
        (self.root / "setup").symlink_to(bundle.name)
        setup.apply_saved_setup(self.root)
        self.assertEqual(os.environ[field["name"]], "1")
