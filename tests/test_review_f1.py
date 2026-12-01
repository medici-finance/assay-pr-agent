import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from cursor_pr import cli, discovery, f1, f1_navigator, poll, settings, setup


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
pathlib.Path(argv[argv.index("--output-last-message")+1]).write_text(json.dumps(
    {"evidence_complete":not (options / "missing-evidence").exists(), "findings":[finding, dict(finding, end_line=99)]}))
'''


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
        self.assertFalse(discovery.is_request(project, 1, note, now))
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
        with patch.object(cli, "post_comment") as posted:
            cli.publish("acme/repo#1", report["head"], report)
        self.assertIn("Assay F1", posted.call_args.args[3])
        self.assertIn("200 input", posted.call_args.args[3])
        self.assertIn("1 of 1 changed paths", posted.call_args.args[3])
        self.assertEqual(self.call("--estimate")[1]["model_invocations"], 0)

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
            self.assertFalse(log.exists())
            call["params"]["arguments"]["column"] = 10000
            f1_navigator.serve(nav, [json.dumps(call)], io.StringIO(), log)
            self.assertFalse(log.exists())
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
        with patch.object(cli, "post_comment") as posted:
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
        with patch.object(cli, "post_comment") as posted:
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
            findings, dropped = f1.validated([
                item("x.py", 3, "x.py", 3),          # in a changed hunk
                item("y.py", 1, "x.py", 18),         # unchanged callee, linked to a changed line
                item("y.py", 1, "y.py", 1),          # pre-existing defect found by search
                item("x.py", 10, "x.py", 10),        # unchanged line of a changed file
                item("y.py", 1, "x.py", 10),         # link to an unchanged line
                item("y.py", 1, "nope.py", 1),       # link outside the change
                item("y.py", 1, "x.py", 5),          # link to a context line of a hunk
            ], nav)
            self.assertEqual([f["message"] for f in findings], ["x.py:3", "y.py:1"])
            self.assertEqual(len(dropped), 5)
            self.assertTrue(all("not tied" in d["reason"] for d in dropped))
        self.assertIn("changed_line", f1.SCHEMA["properties"]["findings"]["items"]["required"])

    def test_coverage_requires_every_changed_line_of_a_diff(self):
        with contextlib.closing(self.two_file_change()) as nav:
            log = self.root / "served"
            def ask(**arguments):
                call = {"jsonrpc":"2.0", "id":1, "method":"tools/call",
                        "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}}
                return json.dumps(call)
            # Headers only, then the first hunk only: changed lines of the second hunk were never served.
            def entries():
                return [json.loads(line) for line in log.read_text().splitlines()]
            f1_navigator.serve(nav, [ask(limit=1), ask(limit=12)], io.StringIO(), log)
            self.assertEqual(entries(), [{"path": "x.py", "complete": False}])
            log.unlink()
            f1_navigator.serve(nav, [ask(limit=12), ask(start_line=13)], io.StringIO(), log)
            self.assertEqual(entries(), [{"path": "x.py", "complete": False}, {"path": "x.py", "complete": True}])

    def test_long_changed_line_needs_every_horizontal_slice(self):
        (self.repo / "x.py").write_text("a" * 2000 + "\n")
        self.git("commit", "-qam", "long line")
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.git("rev-parse", "HEAD"),
                                                      str(self.root))) as nav:
            log = self.root / "served"
            def ask(**arguments):
                return json.dumps({"jsonrpc":"2.0", "id":1, "method":"tools/call",
                                   "params":{"name":"diff","arguments":dict(path="x.py", **arguments)}})
            def complete():
                return [json.loads(line)["complete"] for line in log.read_text().splitlines()]
            first = nav.call("diff", {"path": "x.py"})
            row = next(r for r in first["rows"] if r["text"].startswith("+a"))
            f1_navigator.serve(nav, [ask()], io.StringIO(), log)
            self.assertEqual(complete(), [False])
            # A slice that skips bytes does not count; contiguous slices to the end do.
            f1_navigator.serve(nav, [ask(column=row["next_column"] + 10)], io.StringIO(), log)
            self.assertFalse(any(complete()[1:]))
            log.unlink()
            column, pages = 1, []
            while column:
                pages.append(ask(start_line=row["line"], limit=1, column=column))
                page = nav.call("diff", {"path": "x.py", "start_line": row["line"], "limit": 1, "column": column})
                column = page["rows"][0].get("next_column")
            f1_navigator.serve(nav, [ask()] + pages[1:], io.StringIO(), log)
            self.assertEqual(complete(), [False, True])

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
            self.assertTrue(json.loads(log.read_text().splitlines()[-1])["complete"])

    def test_malformed_item_drops_only_itself(self):
        with contextlib.closing(self.two_file_change()) as nav:
            good = dict(file="x.py", start_line=3, end_line=3, message="m", severity="high",
                        changed_file="x.py", changed_line=3)
            findings, dropped = f1.validated([good, dict(good, message=None), {"file": "x.py"}, "text"], nav)
            self.assertEqual(len(findings), 1)
            self.assertEqual(len(dropped), 3)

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
            self.assertEqual([json.loads(l)["complete"] for l in log.read_text().splitlines()], [False])
            f1_navigator.serve(nav, [ask()], io.StringIO(), log)
            self.assertTrue(json.loads(log.read_text().splitlines()[-1])["complete"])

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
                self.assertEqual(f1.validated([item], nav), ([], [{"reason": "invalid head anchor or message"}]))
        self.assertEqual(f1.usage_sum([{"input_tokens": 5, "cached_input_tokens": None}, {"input_tokens": 7,
                                       "cached_input_tokens": 2}]), {"input_tokens": 12, "cached_input_tokens": 2})

    def test_poller_deadline_covers_both_passes(self):
        from cursor_pr import supervise
        self.assertGreaterEqual(f1.deadline(), 2 * (f1.PASS_SECONDS + supervise.GRACE_SECONDS + 10) + 600)

    def test_publish_without_passes(self):
        os.environ["REVIEW_F1_ENABLED"] = "1"
        code, report = self.call()
        del report["passes"]
        with patch.object(cli, "post_comment") as posted:
            cli.publish("acme/repo#1", report["head"], dict(report, state="model-unavailable"))
        self.assertIn("Assay F1", posted.call_args.args[3])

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
