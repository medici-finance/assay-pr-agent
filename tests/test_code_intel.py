import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from cursor_pr import code_intel, code_intel_warm as warm, context
from cursor_pr.config import Project
from cursor_pr.source import local_change

FILLER = "".join(f"# line {n}\n" for n in range(40))
LIBRARY = f"""{FILLER}
# Returns None when the key is missing.
def find(key):
    return TABLE.get(key)
{FILLER}
TABLE = {{}}
"""
BEFORE = "from library import find\n\n\ndef price(key):\n    return 1\n"
AFTER = "from library import find\n\n\ndef price(key):\n    label = 'é'; return find(key).price\n"
CALLER = f"from app import price\n{FILLER}\ndef total(keys):\n    return sum(price(key) for key in keys)\n"
PRICE, FIND = "scip-python python app 1 app/price().", "scip-python python app 1 library/find()."


def spot(path, line, column=1, end=None, **more):
    return dict(path=path, line=line, column=column, end_line=end or line, end_column=column + 4, **more)


class Fake(BaseHTTPRequestHandler):
    """The service's API over a hand-written index of the fixture."""

    def log_message(self, *args):
        pass

    def reply(self, answer, code=200):
        body = json.dumps(answer).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.seen.append(("GET", self.path, None, self.headers["Authorization"]))
        self.reply({"state": self.server.states.pop(0)})

    def do_POST(self):
        question = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(("POST", self.path, question, self.headers["Authorization"]))
        if self.path == "/v1/index":
            return self.reply({"state": self.server.states.pop(0)}, self.server.code)
        self.reply(self.server.answer(self.path.rsplit("/", 1)[1], question))


class CodeIntelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "repo")
        self.root.mkdir()
        self.token = Path(tmp.name, "token")
        self.token.write_text("secret-token\n")
        self.git("init", "-q")
        self.write("library.py", LIBRARY)
        self.write("caller.py", CALLER)
        self.write("notes.txt", "price list\n")
        self.base = self.commit("app.py", BEFORE)
        self.head = self.commit("app.py", AFTER)
        self.files = local_change(self.root, self.base, self.head).files
        self.defined = LIBRARY.split("\n").index("def find(key):") + 1
        self.called = CALLER.count("\n")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.server.seen, self.server.states, self.server.code = [], ["ready"], 202
        self.server.answer = self.answer
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.env = {code_intel.SWITCH: "1", warm.URL: f"http://127.0.0.1:{self.server.server_port}",
                    warm.TOKEN: str(self.token)}
        for name, value in (("POLL_SECONDS", 0.01), ("ASK_SECONDS", 5)):
            seam = patch.object(code_intel, name, value)
            seam.start()
            self.addCleanup(seam.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, path, text):
        (self.root / path).write_text(text)
        self.git("add", path)

    def commit(self, path, text):
        self.write(path, text)
        self.git("commit", "-qm", path)
        return self.git("rev-parse", "HEAD")

    def answer(self, kind, question):
        if kind == "enclosing":
            if question["path"] == "library.py":
                return {"status": "ok", "symbol": FIND,
                        "enclosing": {"symbol": FIND, "range": spot("library.py", self.defined, end=self.defined + 1)}}
            return {"status": "ok", "symbol": PRICE, "enclosing": {"symbol": PRICE, "range": spot("app.py", 4, end=5)}}
        if kind == "references":
            return {"status": "ok", "symbol": question["symbol"],
                    "results": [spot("caller.py", 1, 17), spot("caller.py", self.called, 16)]}
        if question["path"] == "app.py" and question["line"] == 5 and question["column"] == 25:
            return {"status": "ok", "symbol": FIND, "results": [spot("library.py", self.defined, 5)]}
        return {"status": "not_found"}

    def project(self):
        return Project("github", "https://github.com/acme/repo", "acme/repo", self.root, frozenset({7}), managed=True)

    def gather(self):
        with patch.dict(os.environ, self.env):
            service = code_intel.start(self.project(), self.head)
        return code_intel.gather(service, self.root, self.head, self.files)

    def raw(self, tier="mid", **options):
        change = local_change(self.root, self.base, self.head)
        return context.gather(tier, self.root, self.root, change, self.files, {}, None, **options)

    def test_off_unless_the_switch_and_both_settings_are_given(self):
        for missing in self.env:
            with self.subTest(missing=missing), \
                    patch.dict(os.environ, {k: v for k, v in self.env.items() if k != missing}, clear=True):
                self.assertIsNone(code_intel.start(self.project(), self.head))
        with patch.dict(os.environ, self.env):
            self.assertIsNone(code_intel.start(None, self.head))
        self.assertEqual(self.server.seen, [])
        self.assertNotIn(context.DEFINITIONS, self.raw())
        self.assertEqual(context.names(context.MID, self.raw()), context.MID)

    def test_a_review_asks_for_its_head_in_its_own_right_and_waits_for_it(self):
        self.server.states = ["queued", "running", "ready"]
        found, row = self.gather()
        self.assertEqual(row["state"], "used")
        self.assertIsNotNone(found)
        # Not a warm request: a review goes ahead of those.
        self.assertEqual(self.server.seen[0][:3], ("POST", "/v1/index", {"repo": "github.com/acme/repo", "sha": self.head}))
        self.assertEqual([seen[:2] for seen in self.server.seen[1:3]],
                         [("GET", f"/v1/index/github.com/acme/repo/{self.head}")] * 2)
        self.assertEqual({seen[3] for seen in self.server.seen}, {"Bearer secret-token"})

    def test_the_prompt_gains_the_callers_and_the_definitions_the_change_uses(self):
        found, _ = self.gather()
        raw = self.raw(intel=found, asked=True)
        self.assertIn(f"## Use of price in caller.py at line {self.called}\n", raw["call sites"])
        self.assertIn(f"{self.called}:     return sum(price(key) for key in keys)", raw["call sites"])
        # The name search comes first and in full, so that a small budget cuts nothing a review without the index has.
        search = self.raw()["call sites"]
        self.assertIn(f"caller.py:{self.called}:", search)
        self.assertTrue(raw["call sites"].startswith(search + "\n\n## Use of price"))
        self.assertNotIn("from app import price", raw["call sites"][len(search):])
        # The definition comes with the comment above it, and columns count UTF-16 units past the accent.
        self.assertEqual(raw[context.DEFINITIONS].split("\n")[1:3],
                         [f"{self.defined - 1}: # Returns None when the key is missing.", f"{self.defined}: def find(key):"])
        self.assertIn(f"{self.defined + 1}:     return TABLE.get(key)", raw[context.DEFINITIONS])
        text, fates = context.assemble(context.names(context.MID, raw), raw, 5000)
        self.assertIn("# Definitions used\n## Defined in library.py", text)
        self.assertEqual(fates[-1], {"name": "definitions used", "state": "included"})
        deep = self.raw("max", intel=found, asked=True)
        # There the search shows its code too, and a use in it is not shown again.
        self.assertEqual(deep["call sites in context"], self.raw("max")["call sites in context"])
        self.assertEqual(context.names(context.DEEP, deep)[-1], context.DEFINITIONS)

    def test_neighbouring_constants_share_a_place_and_a_long_body_is_cut(self):
        found, _ = self.gather()
        found.sites = {PRICE: [("library.py", 10), ("library.py", 14), ("library.py", 16)]}
        text = found.call_sites(5)
        self.assertEqual(text.count("## Use of price"), 2)  # Line 14 is in the lines shown around line 10.
        self.assertEqual(found.call_sites(5, {("library.py", line) for line in range(10, 17)}), "")
        found.bodies = [("library.py", 3, 3, 3), ("library.py", 9, 9, 9), ("library.py", 5, 5, 5), ("library.py", 9, 9, 9),
                        ("library.py", 20, 30, 38)]
        parts = found.definitions().split("\n\n")
        self.assertEqual([part.split("\n")[0] for part in parts],
                         [f"## Defined in library.py at line {line}" for line in (3, 9, 20)])
        self.assertEqual(parts[0].split("\n")[1:], ["3: # line 2", "4: # line 3", "5: # line 4"])
        self.assertTrue(parts[2].endswith("30: # line 29\n[8 more lines]"))
        with patch.object(code_intel, "MAX_DEFINITIONS", 1):
            self.assertEqual(found.definitions(), parts[0])

    def test_the_name_search_runs_whatever_the_index_answers(self):
        plain = self.raw()["call sites"]
        for answer in ({"status": "ok", "symbol": PRICE}, {"status": "not_indexed"}, {"status": "not_found"}):
            with self.subTest(answer=answer):
                self.server.states = ["ready"]
                self.server.answer = lambda kind, question: answer if kind == "references" else self.answer(kind, question)
                found, _ = self.gather()
                self.assertEqual(self.raw(intel=found, asked=True)["call sites"], plain)

    def test_without_an_index_the_review_keeps_its_name_search_and_says_so(self):
        plain = self.raw()["call sites"]
        cases = ((["failed"], 202, "indexing failed"), (["queued"], 429, "refused (HTTP 429)"),
                 ([["odd"]], 202, "unreadable answer"), (["queued"] + ["running"] * 500, 202, "index not ready in time"))
        for states, code, reason in cases:
            with self.subTest(reason=reason), patch.object(code_intel, "WAIT_SECONDS", 0.1), \
                    self.assertLogs("cursor_pr.code_intel", "WARNING") as said:
                self.server.states, self.server.code = list(states), code
                found, row = self.gather()
                self.assertIsNone(found)
                self.assertEqual((row["state"], row["reason"]), ("unavailable", reason))
                self.assertNotIn("secret-token", "".join(said.output))
                raw = self.raw(intel=found, asked=True)
                self.assertEqual(raw["call sites"], plain)
                fates = context.assemble(context.names(context.MID, raw), raw, 5000)[1]
                self.assertEqual(fates[-1], {"name": "definitions used", "state": "unavailable"})
        self.env[warm.URL] = "http://127.0.0.1:9"
        with self.assertLogs("cursor_pr.code_intel", "WARNING"):
            self.assertEqual(self.gather()[1]["reason"], "unreachable")
        self.token.unlink()
        with self.assertLogs("cursor_pr.code_intel", "WARNING"):
            self.assertEqual(self.gather()[1]["reason"], "unreachable")

    def test_a_service_that_stops_answering_midway_leaves_the_review_its_name_search(self):
        def stops(kind, question):
            if kind == "references":
                raise ConnectionAbortedError
            return self.answer(kind, question)

        self.server.answer = stops
        self.server.handle_error = lambda *args: None
        with self.assertLogs("cursor_pr.code_intel", "WARNING"):
            found, row = self.gather()
        self.assertEqual((found, row["reason"]), (None, "unreachable"))

    def test_the_wait_is_configurable_within_ten_minutes(self):
        for value, expected in (("", 240), (" 90 ", 90), ("0", 0), ("99999", 600)):
            with self.subTest(value=value), patch.dict(os.environ, {code_intel.WAIT: value}):
                self.assertEqual(code_intel.wait_seconds(), expected)
        for value in ("-1", "soon", "1.5"):
            with self.subTest(value=value), patch.dict(os.environ, {code_intel.WAIT: value}), \
                    self.assertLogs("cursor_pr.code_intel", "WARNING"):
                self.assertEqual(code_intel.wait_seconds(), 240)

    def test_no_error_while_reading_the_change_fails_the_review(self):
        with patch.object(code_intel, "hunks", side_effect=KeyError("secret detail")), \
                self.assertLogs("cursor_pr.code_intel", "WARNING") as said:
            self.assertEqual(self.gather()[1]["reason"], "failed (KeyError)")
        self.assertNotIn("secret detail", "".join(said.output))

    def test_an_index_without_the_changed_files_is_reported_as_unavailable(self):
        for status, reason in (("not_indexed", "the index does not hold the changed files"), ("timeout", "no answer in time")):
            with self.subTest(status=status), patch.object(code_intel, "ASK_SECONDS", 0.3), \
                    self.assertLogs("cursor_pr.code_intel", "WARNING"):
                self.server.states = ["ready"]
                self.server.answer = lambda kind, question: {"status": status}
                self.assertEqual(self.gather()[1]["reason"], reason)

    def change(self, path, before, after):
        base = self.commit(path, before)
        self.head = self.commit(path, after)
        self.files = local_change(self.root, base, self.head).files

    def test_a_name_first_met_in_a_comment_is_asked_about_again_in_the_code(self):
        self.change("app.py", BEFORE, BEFORE + "# find the key first\ndef cost(key):\n    return find(key)\n")

        def answer(kind, question):
            if kind == "definition" and question["path"] == "app.py":
                return ({"status": "ok", "symbol": FIND, "results": [spot("library.py", self.defined, 5)]}
                        if (question["line"], question["column"]) == (8, 12) else nothing)
            return self.answer(kind, question)

        for nothing in ({"status": "not_found"}, {"status": "ok", "symbol": "rust-analyzer cargo app 1 lib/",
                                                  "results": [spot("app.py", 1)]}):
            with self.subTest(nothing=nothing):
                self.server.states = ["ready"]
                self.server.answer = answer
                found, _ = self.gather()
                self.assertIn("## Defined in library.py", found.definitions())

    def test_a_function_that_moved_keeps_the_callers_it_left_behind(self):
        # The index lists a use of the new `price`; a caller of the one that went resolves to nothing.
        self.write("stale.py", "import app\n\n\nprint(app.price(1))\n")
        base = self.commit("app.py", BEFORE)
        self.git("rm", "-q", "app.py")
        self.head = self.commit("prices.py", AFTER)
        self.files = local_change(self.root, base, self.head).files
        found, _ = self.gather()
        uses = self.raw(intel=found, asked=True)["call sites"]
        self.assertIn(f"## Use of price in caller.py at line {self.called}\n", uses)
        self.assertIn("stale.py:4: print(app.price(1))", uses)

    def test_running_out_of_time_is_reported_and_leaves_the_name_search(self):
        for slow, uses in (("references", 0), ("enclosing-body", 1)):
            with self.subTest(slow=slow), patch.object(code_intel, "ASK_SECONDS", 1):
                self.server.states = ["ready"]
                self.server.answer = lambda kind, question: (
                    {"status": "timeout"} if kind == slow or slow == "enclosing-body" and question.get("path") == "library.py"
                    else self.answer(kind, question))
                found, row = self.gather()
                self.assertEqual((row["state"], row["reason"], row["uses"]), ("partial", "not every answer came in time", uses))
                raw = self.raw(intel=found, asked=True)
                self.assertIsNone(raw[context.DEFINITIONS])
                self.assertIn("## Uses of price", raw["call sites"])

    def test_one_name_of_an_import_that_spans_lines_is_no_use(self):
        cases = ((("from app import (", "    price,", ")"), 2, True), (("import {", "  a,", "  price as cost,", "} from './app'"), 3, True),
                 (("use crate::{", "    app::price,", "};"), 2, True), (("total(", "    price,", ")"), 2, False),
                 (("import app from './app'", "", "price"), 3, False), (("from app import (", "    a,", ")", "price"), 4, False),
                 (("import app",), 1, True), (("important = price",), 1, False), (("package = price(1)",), 1, False),
                 (("use(price())",), 1, False), (("pub(crate) use app::price;",), 1, True), (("package app",), 1, True),
                 (("const app = require('./app')",), 1, True), (("const user = auth.require(price)",), 1, False),
                 (("from app import (  # noqa: F401", "    price,", ")"), 2, True),
                 (("from app import first, \\", "    second, \\", "    price"), 3, True))
        for lines, line, expected in cases:
            with self.subTest(lines=lines):
                self.assertEqual(code_intel.in_import(list(lines), line), expected)

    def test_a_deleted_function_does_not_mark_its_neighbour_as_changed(self):
        rest = "def kept(key):\n    return key\n"
        self.change("app.py", "def gone(key):\n    return 1\n\n\n" + rest, rest)
        found, _ = self.gather()
        self.assertEqual(found.names, {})
        # Nor does one that no definition pattern knows: the neighbour starts on the line asked about.
        rust = "pub async fn gone() {}\n\n"
        self.change("app.py", rust + rest, rest)
        self.server.states = ["ready"]
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": PRICE, "enclosing": {"symbol": PRICE, "range": spot("app.py", 1, end=2)}}
            if kind == "enclosing" else {"status": "not_found"})
        self.assertEqual(self.gather()[0].names, {})
        # A line taken out of a function does mark that function.
        self.change("app.py", rest.replace("    return", "    log(key)\n    return"), rest)
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": PRICE, "enclosing": {"symbol": PRICE, "range": spot("app.py", 1, end=2)}}
            if kind == "enclosing" else self.answer(kind, question))
        self.server.states = ["ready"]
        self.assertEqual(list(self.gather()[0].names), [PRICE])

    def test_a_generated_line_costs_no_question(self):
        self.change("app.py", BEFORE, BEFORE + "x = '" + "a.b " * 1000 + "'\n")
        self.gather()
        self.assertEqual([seen for seen in self.server.seen if seen[1] == "/v1/definition"], [])

    def test_only_the_shown_uses_of_a_common_helper_are_read(self):
        # Each file imports the helper first and calls it after.
        many = [spot(f"user{n:02}.py", line) for n in range(50) for line in (1, 3)]
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": PRICE, "results": many} if kind == "references" else self.answer(kind, question))
        with patch.object(code_intel, "blob", side_effect=lambda repo, head, path, *limit: (
                "from app import price\n\nprice(1)\n" if path.startswith("user") else context.blob(repo, head, path))) as read:
            found, _ = self.gather()
        self.assertEqual(sum(call.args[2].startswith("user") for call in read.call_args_list), code_intel.MAX_FILES)
        self.assertEqual(found.call_sites(5).count("at line 3 (it has more uses)"), code_intel.MAX_SITES)

    def test_a_file_too_large_for_the_other_context_still_gets_answers(self):
        pad = "# pad\n" * 40_000
        near = "\n\n\ndef other():\n    return price(1)\n"
        self.change("app.py", BEFORE + near + pad, AFTER + near + pad)
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": PRICE, "results": [spot("app.py", 10)]} if kind == "references"
            else self.answer(kind, question))
        found, _ = self.gather()
        self.assertIn("## Defined in library.py", found.definitions())
        # Its surrounding code is not in the prompt, so a use just below the edit is shown here.
        self.assertIn("## Use of price in app.py at line 10", found.call_sites(5))

    def test_text_in_strings_over_several_lines_is_told_from_code(self):
        lines = ['"""One."""', 'QUERY = """select', "x from y", '"""', "find(key)", 'def f():', '    """Two', "", '    lines."""',
                 "    return 1", "x = '''a'''", "y"]
        self.assertEqual(code_intel.docstrings(lines), {1, 3, 4, 7, 8, 9})

    def test_a_long_run_of_blanks_or_data_is_cheap_and_cut(self):
        began = time.monotonic()
        self.assertEqual(code_intel.statement_end(["X = 1" + " " * 300_000 + "y"], 1), 1)
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(code_intel.excerpt(["a", "b" * 501], 2, 2), f"2: {'b' * 500} [cut]")

    def test_symbols_that_existed_before_are_asked_about_first(self):
        new = "".join(f"def fresh{n}(key):\n    return key\n" for n in range(15))
        self.change("app.py", "x = 1\n\n\ndef price(key):\n    return 1\n",
                    new + "x = 1\n\n\ndef price(key, *more):\n    return 1\n")
        lines = (new + "x\n\n\ndef price(key, *more):\n").splitlines()

        def answer(kind, question):
            if kind == "enclosing" and lines[question["line"] - 1].startswith("def "):
                name = lines[question["line"] - 1][4:].split("(")[0]
                return {"status": "ok", "symbol": f"scip-python python app 1 app/{name}().",
                        "enclosing": {"range": spot("app.py", question["line"], end=question["line"] + 1)}}
            return {"status": "ok", "symbol": question["symbol"]} if kind == "references" else {"status": "not_found"}

        self.server.answer = answer
        found, _ = self.gather()
        self.assertEqual(len(found.names), 16)
        self.assertEqual((list(found.sites)[0], len(found.sites)), (PRICE, code_intel.MAX_SYMBOLS))

    def test_a_changed_constant_used_above_its_definition_is_changed(self):
        rate = "scip-go gomod app 1 app/rate."
        self.change("app.go", "var a = 1\n\n\n\n\n\n\n\n\nconst rate = 3\n", "var a = rate\n\n\n\n\n\n\n\n\nconst rate = 4\n")
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": rate, "results": [spot("app.go", 10, 7)]}
            if (kind, question.get("column")) == ("definition", 9) else {"status": "not_found"})
        found, _ = self.gather()
        self.assertEqual((found.names, found.relied, found.new), ({rate: "rate"}, {}, set()))

    def test_an_edit_inside_a_local_function_belongs_to_the_one_around_it(self):
        self.change("app.ts", "function price() {\n  const f = () => {\n    return 1\n  }\n}\n",
                    "function price() {\n  const f = () => {\n    return 2\n  }\n}\n")
        for end, names in ((5, [PRICE]), (2, [])):
            with self.subTest(end=end):
                self.server.states = ["ready"]
                self.server.answer = lambda kind, question: (
                    {"status": "ok", "symbol": "local 1", "enclosing": {"range": spot("app.ts", 2, end=4)}}
                    if kind == "enclosing" and question["line"] > 1 else
                    {"status": "ok", "symbol": PRICE, "enclosing": {"range": spot("app.ts", 1, end=end)}}
                    if kind == "enclosing" else {"status": "not_found"})
                self.assertEqual(list(self.gather()[0].names), names)

    def test_the_name_search_runs_once_for_each_block(self):
        found, _ = self.gather()
        with patch.object(context, "call_sites", wraps=context.call_sites) as search:
            self.raw("max", intel=found, asked=True)
        self.assertEqual(search.call_count, 2)

    def test_a_failed_name_search_is_not_shown_as_an_empty_one(self):
        found, _ = self.gather()
        with patch.object(context, "call_sites", return_value=None):
            self.assertIn("## Use of price", self.raw(intel=found, asked=True)["call sites"])
            found.sites = {}
            self.assertIsNone(self.raw(intel=found, asked=True)["call sites"])

    def test_a_value_without_a_recorded_range_is_shown_to_its_end(self):
        lines = ["LIMITS = {", "    'a': 1,", "}", "NEXT = 1", "TOTAL = (1 +", "         2)", "X = [", "", "  1",
                 'QUERY = """select', "", "from x", '"""', 'ONE = """a"""', "const T = `", "b`;", "Y = {  # per tier", "  1,", "}"]
        self.assertEqual([code_intel.statement_end(lines, line) for line in (1, 4, 5, 7, 10, 14, 15, 17)],
                         [3, 4, 5, 9, 13, 14, 16, 19])
        self.assertEqual(code_intel.statement_end(lines[:9], 7), 7)  # Never closed.

    def test_prose_and_keywords_cost_no_question(self):
        self.change("app.py", BEFORE, BEFORE + "# explain the lookup\nif not found:\n    return other\n"
                    'def x():\n    """Explain\n    the lookup.\n    """\n')
        found, _ = self.gather()
        asked = sorted({(seen[2]["line"], seen[2]["column"]) for seen in self.server.seen if seen[1] == "/v1/definition"})
        self.assertEqual(asked, [(7, 8), (8, 12), (9, 5)])

    def asked(self, path, line):
        """The columns of the definition questions about one added line of a new file."""
        self.server.seen.clear()
        self.change(path, "x\n", line + "\n")
        self.server.states = ["ready"]
        self.server.answer = lambda kind, question: {"status": "not_found"}
        self.gather()
        return sorted(seen[2]["column"] for seen in self.server.seen if seen[1] == "/v1/definition")

    def test_names_are_told_from_keywords_and_comments_by_language(self):
        self.assertEqual(self.asked("a.rs", "let c = Config::new(new);"), [5, 9, 17])
        self.assertEqual(self.asked("a.ts", "#cache = create();"), [2, 10])
        self.assertEqual(self.asked("a.py", "#cache = create()"), [])
        self.assertEqual(self.asked("a.rs", "// a note"), [])

    def test_columns_count_what_each_index_counts(self):
        for path, column in (("a.java", 10), ("a.ts", 10), ("a.go", 11), ("a.rs", 11)):
            with self.subTest(path=path):
                self.assertEqual(code_intel.column(path, 'f("é") + g()', 9), column)

    def test_a_parameter_or_local_variable_is_no_changed_symbol(self):
        for symbol in (PRICE + "(key)", "scip-typescript npm app 1 `app.ts`/Box#[T]", "local 3"):
            self.assertIsNone(code_intel.symbol_of({"status": "ok", "symbol": symbol}))
        # A name that is a local variable first is asked about again further down.
        self.change("app.py", BEFORE, BEFORE + "find = 1\ndef cost(key):\n    return find(key)\n")
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": "local 1", "results": [spot("app.py", 6)]}
            if kind == "definition" and question.get("line") == 6 else
            {"status": "ok", "symbol": FIND, "results": [spot("library.py", self.defined, 5)]}
            if (kind, question.get("line"), question.get("column")) == ("definition", 8, 12) else self.answer(kind, question))
        self.assertIn(FIND, self.gather()[0].relied)

    def test_a_function_that_lost_its_last_statement_is_changed(self):
        body = "def price(key):\n    db.add(key)\n"
        self.change("app.py", body + "    db.commit()\n\n\nx = 1\n", body + "\n\nx = 1\n")
        self.server.answer = lambda kind, question: (
            {"status": "no_enclosing_ranges"} if kind == "enclosing" and question["line"] > 2 else
            {"status": "ok", "symbol": PRICE, "enclosing": {"symbol": PRICE, "range": spot("app.py", 1, end=2)}}
            if kind == "enclosing" else self.answer(kind, question))
        self.assertEqual(list(self.gather()[0].names), [PRICE])

    def test_an_answer_is_checked_before_a_line_of_the_repository_is_read(self):
        self.assertEqual(code_intel.place(spot("a/b.py", 3, 2)), ("a/b.py", 3, 2, 3))
        for row in (None, "x", spot("/etc/passwd", 1), spot("../x", 1), spot("a/../../x", 1), spot("a\nb", 1), spot("", 1),
                    spot("a", 0), spot("a", True), spot("a", 5, end=4), dict(spot("a", 1), column="1")):
            with self.subTest(row=row):
                self.assertIsNone(code_intel.place(row))
        # A path the head does not hold, or a line past its end, adds nothing.
        self.server.answer = lambda kind, question: (
            {"status": "ok", "symbol": PRICE, "results": [spot("missing.py", 1), spot("caller.py", 9999)]}
            if kind == "references" else self.answer(kind, question))
        found, _ = self.gather()
        self.assertEqual(found.call_sites(5), "")

    def test_a_change_in_no_language_the_index_reads_does_not_wait(self):
        self.files = [file for file in local_change(self.root, self.base, self.commit("notes.txt", "x\n")).files
                      if file.path == "notes.txt"]
        self.server.states = ["queued"]
        with self.assertLogs("cursor_pr.code_intel", "WARNING"):
            found, row = self.gather()
        self.assertEqual((found, row["reason"], len(self.server.seen)), (None, "no file in a language it reads", 1))


if __name__ == "__main__":
    unittest.main()
