from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, engine, publication, source, visual, walkthrough
from cursor_pr.config import project_from
from cursor_pr.source import File
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


STORE = File("src/app/store.py", "@@ -1,2 +1,5 @@\n import os\n+def save_record(x):\n+    return x\n+\n def other():\n",
             "modified")
API = File("src/app/api.py", "@@ -10,2 +10,3 @@\n def handler():\n-    pass\n+    save_record(1)\n+    return 2\n", "modified")
TEST = File("tests/test_store.py", "@@ -0,0 +1,3 @@\n+from app.store import save_record\n+def test_save():\n"
            "+    assert save_record(1) == 1\n", "added")
LOCK = File("uv.lock", "@@ -1 +1 @@\n-a\n+b\n", "modified")
IMAGE = File("img.png", "", "added", absent=True)
DOCS = File("README.md", "@@ -1 +1,2 @@\n x\n+more docs\n", "modified")
GONE = File("src/app/old.py", "@@ -1,2 +0,0 @@\n-def legacy():\n-    return 1\n", "removed")
CHANGE = [TEST, API, LOCK, IMAGE, DOCS, STORE, GONE]
HEAD, OTHER = "a" * 40, "b" * 40


def records(directory):
    """The files a review left in the record directory, apart from the writers' shared lock."""
    return sorted(path.name for path in Path(directory).iterdir() if path.name != ".lock")
ATOMS = walkthrough.atoms
PARSED = walkthrough.parsed


def added_patch(lines):
    return f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def planned(files, head=HEAD, base="", read=None, **extra):
    """`walkthrough.plan` as the tests call it: the story input built from the change's files, with any
    coverage or evidence the test gives."""
    return walkthrough.plan(walkthrough.story_input(files, head, base, **extra), read)


def whole(head, base=None):
    """A `plan` reader over whole files given as lists of lines; it leaves out a file it does not hold."""
    def read(side, paths):
        files = head if side == "head" else base or {}
        return {path: "\n".join(files[path]) + "\n" for path in paths if path in files}
    return read


class PlanTests(unittest.TestCase):
    def test_definitions_come_before_their_users_and_tests_name_what_they_exercise(self):
        plan = planned(CHANGE, HEAD)
        self.assertEqual([(row["path"], row["after"]) for row in plan["steps"]],
                         [("src/app/old.py", []), ("src/app/store.py", []), ("src/app/api.py", ["src/app/store.py"]),
                          ("tests/test_store.py", ["src/app/store.py"]), ("README.md", [])])
        self.assertEqual([row["path"] for row in plan["folded"]], ["uv.lock"])
        self.assertEqual(plan["unavailable"], [{"path": "img.png", "deleted": False, "no_text": False}])
        self.assertTrue(plan["meaningful"])

    def test_every_changed_line_is_in_exactly_one_step(self):
        plan = planned(CHANGE, HEAD)
        placed = [*plan["steps"], *plan["folded"]]
        self.assertEqual(plan["lines"], visual.survey(CHANGE)["lines"])
        self.assertEqual(plan["lines"], sum(hunk["added"] + hunk["removed"] for row in placed for hunk in row["hunks"]))
        ids = [hunk["id"] for row in placed for hunk in row["hunks"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual({row["path"] for row in placed} | {"img.png"}, {f.path for f in CHANGE})

    def test_the_same_input_gives_the_same_walkthrough_in_any_file_order(self):
        first = planned(CHANGE, HEAD, OTHER)
        self.assertEqual(first, planned(list(reversed(CHANGE)), HEAD, OTHER))
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(planned(CHANGE, HEAD, OTHER), sort_keys=True))
        self.assertEqual(first["steps"][1]["hunks"][0]["id"], "src/app/store.py@-1,2+1,5")

    def test_a_cycle_is_broken_by_kind_and_path(self):
        left = File("b.py", "@@ -0,0 +1,2 @@\n+def alpha_one():\n+    beta_two()\n", "added")
        right = File("a.py", "@@ -0,0 +1,2 @@\n+def beta_two():\n+    alpha_one()\n", "added")
        plan = planned([left, right], HEAD)
        self.assertEqual([row["path"] for row in plan["steps"]], ["a.py", "b.py"])

    def test_unrelated_files_are_not_a_cross_file_sequence(self):
        one = File("a.py", "@@ -0,0 +1 @@\n+def alpha_one(): pass\n", "added")
        two = File("b.py", "@@ -0,0 +1 @@\n+def beta_two(): pass\n", "added")
        self.assertFalse(planned([one, two], HEAD)["meaningful"])
        self.assertFalse(planned([STORE], HEAD)["meaningful"])
        # Documentation that names a function does not make a sequence either.
        note = File("docs/guide.md", "@@ -0,0 +1 @@\n+Call save_record to store.\n", "added")
        self.assertFalse(planned([STORE, note], HEAD)["meaningful"])

    def test_a_rename_without_changed_lines_is_not_a_missing_patch(self):
        moved = File("src/app/new_name.py", "", "renamed", previous="src/app/old_name.py")
        plan = planned([STORE, moved, IMAGE], HEAD)
        self.assertEqual([row["path"] for row in plan["unavailable"]], ["img.png"])
        self.assertEqual(plan["unchanged"], [{"path": "src/app/new_name.py", "previous": "src/app/old_name.py",
                                              "status": "renamed"}])
        text = walkthrough.section(plan, 10_000)
        self.assertIn("No changed lines (a rename, a mode change or an empty file): ` src/app/new_name.py `.", text)
        self.assertIn("No patch from the forge, so no lines placed: ` img.png `.", text)

    def test_a_large_change_is_planned_quickly_with_a_bounded_report(self):
        import time
        core = File("src/core.py", "@@ -0,0 +1 @@\n+def shared_helper(): pass\n", "added")
        files = [core] + [File(f"src/m{n:04}.py", "@@ -0,0 +1,2 @@\n+def handler_common():\n+    shared_helper()\n",
                               "added") for n in range(walkthrough.MAX_FILES - 1)]
        started = time.monotonic()
        plan = planned(files, HEAD)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(plan["steps"][0]["path"], "src/core.py")
        # `handler_common` is defined in every module, so it orders none of them after another.
        self.assertTrue(all(row["after"] == ["src/core.py"] for row in plan["steps"][1:]))
        with self.assertRaisesRegex(ValueError, "files to order"):
            planned([*files, File("src/extra.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")], HEAD)

    def test_a_name_every_file_defines_is_no_sequence(self):
        one = File("routes/a.js", "@@ -0,0 +1,2 @@\n+const router = make();\n+router.get(1);\n", "added")
        two = File("routes/b.js", "@@ -0,0 +1,2 @@\n+const router = make();\n+router.get(2);\n", "added")
        plan = planned([one, two], HEAD)
        self.assertEqual([row["after"] for row in plan["steps"]], [[], []])
        self.assertFalse(plan["meaningful"])

    def test_a_cycle_is_broken_on_the_cycle_not_before_a_file_that_uses_it(self):
        user = File("a.py", "@@ -0,0 +1 @@\n+zed_func()\n", "added")
        y = File("y.py", "@@ -0,0 +1,2 @@\n+def why_func():\n+    zed_func()\n", "added")
        z = File("z.py", "@@ -0,0 +1,2 @@\n+def zed_func():\n+    why_func()\n", "added")
        plan = planned([user, y, z], HEAD)
        self.assertEqual([row["path"] for row in plan["steps"]], ["y.py", "z.py", "a.py"])

    def test_an_edge_to_a_later_kind_does_not_reverse_its_own_kind(self):
        a = File("db/a.sql", "@@ -0,0 +1 @@\n+SELECT bee_table;\n", "added")
        b = File("db/b.sql", "@@ -0,0 +1,2 @@\n+CREATE TABLE bee_table;\n+-- calls logic_helper\n", "added")
        logic = File("src/l.py", "@@ -0,0 +1 @@\n+def logic_helper(): pass\n", "added")
        with patch.object(walkthrough, "symbols", side_effect=lambda lines: {
                name for name in ("bee_table", "logic_helper") if any(f"TABLE {name}" in t or f"def {name}" in t
                                                                       for t in lines)}):
            plan = planned([a, b, logic], HEAD)
        self.assertEqual([(row["path"], row["after"]) for row in plan["steps"]],
                         [("db/b.sql", ["src/l.py"]), ("db/a.sql", ["db/b.sql"]), ("src/l.py", [])])

    def test_a_use_shown_only_as_hunk_context_still_orders(self):
        caller = File("src/app/api.py", "@@ -1,3 +1,3 @@\n from app.store import save_record\n-x = 1\n+x = 2\n"
                                       " save_record(x)\n", "modified")
        plan = planned([STORE, caller], HEAD)
        self.assertEqual(plan["steps"][-1]["after"], ["src/app/store.py"])
        self.assertTrue(plan["meaningful"])
        # Context defines nothing: an unchanged def in context does not make a definer.
        other = File("src/other.py", "@@ -1,2 +1,2 @@\n def zeta_func(): pass\n-y = 1\n+y = 2\n", "modified")
        user = File("src/user.py", "@@ -0,0 +1 @@\n+zeta_func()\n", "added")
        self.assertEqual([row["after"] for row in planned([other, user], HEAD)["steps"]], [[], []])

    def test_grouped_files_are_listed_by_path_whatever_the_patch_order(self):
        locks = [File("z/uv.lock", "@@ -1 +1 @@\n-a\n+b\n", "modified"), File("a/uv.lock", "@@ -1 +1 @@\n-a\n+b\n", "modified")]
        missing = [File("z.png", "", "added", absent=True), File("a.png", "", "added", absent=True)]
        moved = [File("z.py", "", "renamed", previous="y.py"), File("a.py", "", "renamed", previous="b.py")]
        plan = planned([*locks, *missing, *moved], HEAD)
        self.assertEqual([row["path"] for row in plan["folded"]], ["a/uv.lock", "z/uv.lock"])
        self.assertEqual([row["path"] for row in plan["unavailable"]], ["a.png", "z.png"])
        self.assertEqual([row["path"] for row in plan["unchanged"]], ["a.py", "z.py"])

    def test_a_dense_change_is_ordered_quickly(self):
        import time
        names = [f"name_{n:03}" for n in range(300)]
        files = [File(f"src/f{n:03}.py", f"@@ -0,0 +1,{1 + 20} @@\n+def {names[n]}(): pass\n"
                      + "".join(f"+{names[(n + k) % 300]}()\n" for k in range(1, 21)), "added") for n in range(300)]
        started = time.monotonic()
        plan = planned(files, HEAD)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(len(plan["steps"]), 300)

    def test_prose_in_a_changed_docstring_defines_nothing(self):
        prose = File("src/doc.py", "@@ -0,0 +1,3 @@\n+    type annotations are read here\n+    let the caller decide\n"
                                    "+    class names follow\n", "added")
        user = File("src/use.py", "@@ -0,0 +1 @@\n+# annotations, caller and names\n", "added")
        self.assertEqual([row["after"] for row in planned([prose, user], HEAD)["steps"]], [[], []])
        for line, name in (("type Config struct {", "Config"), ("export interface Props extends Base {", "Props"),
                           ("class Store(Base):", "Store"), ("const handler = () => 1", "handler"),
                           ("func (s *Server) ServeAll(w http.ResponseWriter) {", "ServeAll"), ("type Alias = int", "Alias")):
            with self.subTest(line=line):
                self.assertEqual(walkthrough.symbols([line]), {name})

    def test_a_module_path_on_an_import_line_is_no_use(self):
        local = File("app/log.py", "@@ -0,0 +1 @@\n+def logging(): pass\n", "added")
        for line in ("import logging", "import logging.handlers as handlers", "from logging import getLogger",
                     "import x from 'logging'", "const y = require(\"logging\")"):
            with self.subTest(line=line):
                user = File("app/api.py", f"@@ -0,0 +1 @@\n+{line}\n", "added")
                self.assertEqual([row["after"] for row in planned([local, user], HEAD)["steps"]], [[], []])
        # The names an import brings in are still uses.
        user = File("app/api.py", "@@ -0,0 +1 @@\n+from app.log import logging\n", "added")
        self.assertEqual(planned([local, user], HEAD)["steps"][-1]["after"], ["app/log.py"])

    def test_a_created_table_orders_the_code_that_queries_it(self):
        ddl = File("db/migrations/0001_orders.sql", "@@ -0,0 +1,2 @@\n+CREATE TABLE IF NOT EXISTS public.customer_orders (\n"
                                                    "+  id integer);\n", "added")
        view = File("db/views.sql", "@@ -0,0 +1 @@\n+create or replace view order_totals as select 1;\n", "added")
        code = File("src/report.py", "@@ -0,0 +1,2 @@\n+QUERY = 'SELECT * FROM customer_orders'\n+TOTALS = 'order_totals'\n",
                    "added")
        plan = planned([code, ddl, view], HEAD)
        self.assertEqual(plan["steps"][-1]["path"], "src/report.py")
        self.assertEqual(plan["steps"][-1]["after"], ["db/migrations/0001_orders.sql", "db/views.sql"])
        self.assertTrue(plan["meaningful"])
        self.assertTrue(walkthrough.decide("auto", plan, None, HEAD))

    def test_an_import_line_uses_the_names_it_binds_and_not_its_module_path(self):
        cases = {
            "import { parseInvoice } from \"../src/invoice\";": {"parseInvoice"},
            "import Foo from './foo'": {"Foo"},
            "} from \"../logging\";": set(),
            # Ordinary code that only holds a string keeps it as a use: a query names its table.
            "    \"SELECT id FROM orders \"": {"SELECT", "id", "FROM", "orders"},
            "export const q = \"select * from orders\"": {"export", "const", "q", "select", "orders"},
            "using (var cmd = new SqlCommand(\"SELECT * FROM Orders\", conn))":
                {"var", "cmd", "new", "SqlCommand", "SELECT", "FROM", "Orders", "conn"},
            "import com.example.UserRepository": {"UserRepository"},
            "import a.b.Repo; // note": {"Repo"},
            "import com.acme.InvoiceService;": {"InvoiceService"},
            "import static com.acme.Util.helperFn;": {"helperFn"},
            "use crate::metrics::record;": {"record"},
            "using System.Text;": {"Text"},
            "import logging": set(),
            "import a.b as alias_name": {"alias_name"},
            "from app.store import save_record, other_name": {"save_record", "other_name"},
            # Strings in ordinary code stay uses: code names a table in a query string.
            "x = load('config.json')": {"x", "load", "config", "json"},
        }
        for line, names in cases.items():
            with self.subTest(line=line):
                found = set(walkthrough.IDENTIFIER.findall(walkthrough.used(line)))
                found -= {"import", "from", "use", "using", "static", "as"}
                self.assertEqual(found, names)

    def test_prose_and_locals_define_nothing(self):
        for line in ("    Create table for each tenant.", "Create view models from rows", "    type hints, defaults",
                     "    function calls, retries", "NOTE: the default timeout = 30s", "TODO: x = y",
                     "    const response = await fetch(url)", "  let total = 0;"):
            with self.subTest(line=line):
                self.assertEqual(walkthrough.symbols([line]), set())
        for line, name in (("CREATE TABLE orders (", "orders"), ("create view totals as select 1", "totals"),
                           ("create table ledger_rows;", "ledger_rows"), ("class Testimonial:", "Testimonial"),
                           ("TESTNET_RPC_URL = 'x'", "TESTNET_RPC_URL"), ("TIMEOUT: int = 30", "TIMEOUT"),
                           ("const response = 1", "response"), ("export let total = 0;", "total")):
            with self.subTest(line=line):
                self.assertEqual(walkthrough.symbols([line]), {name})
        for line in ("def test_save():", "class TestStore:", "def testThing():"):
            with self.subTest(line=line):
                self.assertEqual(walkthrough.symbols([line]), set())

    def test_a_definition_inside_a_string_or_comment_defines_nothing(self):
        docstring = File("src/billing.py", "@@ -1,3 +1,8 @@\n def total():\n+    \"\"\"Sum the lines.\n+\n"
                                          "+    class Invoice:\n+        def render(self): ...\n+    \"\"\"\n     return 1\n"
                                          " # end\n", "modified")
        user = File("src/api.py", "@@ -0,0 +1 @@\n+Invoice().render()\n", "added")
        plan = planned([docstring, user], HEAD)
        self.assertEqual([row["after"] for row in plan["steps"]], [[], []])
        self.assertFalse(plan["meaningful"])
        # The same text outside the string is a definition.
        real = File("src/billing.py", "@@ -0,0 +1,2 @@\n+class Invoice:\n+    pass\n", "added")
        self.assertEqual(planned([real, user], HEAD)["steps"][-1]["after"], ["src/billing.py"])
        # A hunk that opens inside a docstring: the closing quotes come first, the definition after them.
        inside = File("src/late.py", "@@ -10,3 +10,4 @@\n     words in a docstring\n     \"\"\"\n+class Ledger:\n"
                                     "     pass\n", "modified")
        ledger = File("src/use.py", "@@ -0,0 +1 @@\n+Ledger()\n", "added")
        self.assertEqual(planned([inside, ledger], HEAD)["steps"][-1]["after"], ["src/late.py"])
        # A definition between two strings that each open and close is code.
        self.assertEqual(walkthrough.defining_lines("src/ok.py", ["x = \"\"\" a \"\"\"", "class Kept:", "y = 1"]),
                         [True, True, True])
        # Removed lines are read on the base side the same way.
        removed = File("src/gone.py", "@@ -1,4 +1,1 @@\n def f():\n-    \"\"\"\n-    class Invoice:\n-    \"\"\"\n", "modified")
        self.assertEqual([row["after"] for row in planned([removed, user], HEAD)["steps"]], [[], []])

    def test_code_lines_survive_hunks_cut_inside_brackets_and_docstrings(self):
        code = walkthrough.defining_lines
        # A hunk that opens inside a call and ends inside another still reads its definitions.
        self.assertEqual(code("a.py", ["    total=1,", ")", "class Ledger:", "    x = call(a,"]), [True, True, True, True])
        # A hunk wholly inside a long docstring, with no quotes in view, cannot be told from code; its prose
        # still defines nothing, because a definition must be followed by code.
        self.assertEqual(walkthrough.symbols(["    Sum every line of the invoice and", "    class names are listed here",
                                              "    for each tenant in the system."]), set())
        # A hunk that closes one docstring and opens the next: the code between them is code, the second
        # docstring (after a block header) is string; the prose before the first closer reads as code but
        # defines nothing.
        lines = ["    the end of a docstring for the first function.", '    """', "class Ledger:",
                 "    def total(self):", '        """Sum every line.', "        and more words here", '        """']
        self.assertEqual(code("a.py", lines), [True, True, True, True, True, False, False])
        # Strings that open and close on one line, and comments, change nothing.
        self.assertEqual(code("a.py", ["x = 'it''s'  # don't", "class Real:"]), [True, True])

    def test_comment_lines_and_string_literals_do_not_hide_definitions(self):
        code = walkthrough.defining_lines
        # Prose comments above a short definition: the comments are not code, the definition is.
        self.assertEqual(code("a.py", ["# Compute the tenant budget for each", "# region in the plan and", "# return totals",
                                       "def budget(region):", "    return totals[region]"]),
                         [False, False, False, True, True])

    def test_docstring_sections_regex_literals_lifetimes_and_comment_lines(self):
        code = walkthrough.defining_lines
        # A Google-style docstring closing above a definition: the definition is code.
        self.assertEqual(code("a.py", ["        path (str): the file to read.", "    Args:", '    """', "    def load(path):"]),
                         [True, True, True, True])
        # A whole-line comment is never code.
        self.assertEqual(code("a.py", ["# def old_handler(path):", "def handler(path):"]), [False, True])

    def test_a_string_counts_only_where_it_visibly_opens(self):
        code = walkthrough.defining_lines
        # A closer with prose before it, or code after it, opens nothing: what follows is code.
        self.assertEqual(code("a.py", ["    the end of the explanation.\x22\x22\x22", "def after():"]), [True, True])
        self.assertEqual(code("a.py", ["    SELECT 1", '""")', "class After:"]), [True, True, True])
        # A bare closer followed by statements opens nothing either.
        self.assertEqual(code("a.py", ["Module notes here.", '"""', "import re", "def first():"]), [True] * 4)
        # Openers in plain view: a docstring after a header, an assignment, an argument.
        self.assertEqual(code("a.py", ["def f():", '    """', "    class Doc:", '    """', "class Real:"]),
                         [True, True, False, False, True])
        self.assertEqual(code("a.py", ['SQL = """', "class NotCode:", '"""', "class Code:"]), [True, False, False, True])
        self.assertEqual(code("a.py", ['run(f"""', "def not_code():", '""")', "def code():"]), [True, False, False, True])

    def test_other_languages_are_read_line_by_line_without_string_or_comment_state(self):
        # Only Python tracks strings and comments. Elsewhere every line is read as it stands: a definition
        # inside a block comment still counts (a documented limit), and nothing a string or a regular
        # expression holds can hide a later definition.
        code = walkthrough.defining_lines
        self.assertEqual(code("a.ts", ["/*", "class Shadow {", "*/"]), [True, True, True])
        self.assertEqual(code("a.ts", ['const q = "quote: \\" /*";', "export function load() {"]), [True, True])
        self.assertEqual(code("a.ts", ["function ok(value) {", "  return /[*/]/.test(value);", "}"]), [True, True, True])
        self.assertEqual(walkthrough.symbols(["// export function legacyLoad() {"]), set())

    def test_a_cycle_that_waits_on_another_cycle_is_broken_after_it(self):
        def logic(name, defines, uses):
            body = f"+def {defines}():\n" + "".join(f"+    {use}()\n" for use in uses)
            return File(name, f"@@ -0,0 +1,{1 + len(uses)} @@\n" + body, "added")
        files = [logic("a.py", "aaa_f", ["bbb_f", "xxx_f"]), logic("b.py", "bbb_f", ["aaa_f"]),
                 logic("x.py", "xxx_f", ["yyy_f"]), logic("y.py", "yyy_f", ["zzz_f"]), logic("z.py", "zzz_f", ["yyy_f"])]
        plan = planned(files, HEAD)
        order = [row["path"] for row in plan["steps"]]
        # Only the cycle edges (b after a, z after y) are given up; a still follows x, and x follows y.
        self.assertEqual(order, ["b.py", "y.py", "x.py", "a.py", "z.py"])
        self.assertLess(order.index("x.py"), order.index("a.py"))
        self.assertLess(order.index("y.py"), order.index("x.py"))

    def test_a_standard_library_import_is_not_a_use_of_a_changed_module(self):
        local = File("app/logging.py", "@@ -0,0 +1 @@\n+LEVEL = 1\n", "added")
        user = File("app/api.py", "@@ -0,0 +1 @@\n+import logging\n", "added")
        self.assertEqual([row["after"] for row in planned([local, user], HEAD)["steps"]], [[], []])
        qualified = File("app/api.py", "@@ -0,0 +1 @@\n+from email.logging import setup\n", "added")
        self.assertEqual([row["after"] for row in planned([local, qualified], HEAD)["steps"]], [[], []])
        # A name the changed module defines, used by the importer, still orders it.
        uses = File("app/api.py", "@@ -0,0 +1 @@\n+from .logging import LEVEL\n", "added")
        self.assertEqual(planned([local, uses], HEAD)["steps"][-1]["after"], ["app/logging.py"])

    def test_a_removal_is_placed_after_the_line_before_it(self):
        removal = File("src/r.py", "@@ -10,5 +10,2 @@\n c10\n c11\n-gone1\n-gone2\n-gone3\n", "modified")
        top = File("src/t.py", "@@ -1,3 +1,1 @@\n-gone1\n-gone2\n keep\n", "modified")
        text = walkthrough.section(planned([removal, top], HEAD), 10_000)
        self.assertIn("` src/r.py ` (Logic) +0 −3 · removed after head line 11\n", text)
        self.assertIn("` src/t.py ` (Logic) +0 −2 · removed at the top\n", text)
        # A removal the hunk shows nothing before, followed by head line 50, sits after head line 49.
        below = File("src/w.py", "@@ -50,3 +50,1 @@\n-x\n-y\n keep\n", "modified")
        text = walkthrough.section(planned([below], HEAD), 10_000)
        self.assertIn("` src/w.py ` (Logic) +0 −2 · removed after head line 49\n", text)
        # Without context the header names the line before; several removals keep one label.
        bare = File("src/b.py", "@@ -50,2 +49,0 @@\n-x\n-y\n@@ -80,1 +77,0 @@\n-z\n", "modified")
        text = walkthrough.section(planned([bare], HEAD), 10_000)
        self.assertIn("` src/b.py ` (Logic) +0 −3 · removed after head line 49, removed after head line 77\n", text)
        mixed = File("src/m.py", "@@ -5,2 +5,1 @@\n a\n-b\n@@ -20,1 +19,2 @@\n c\n+d\n", "modified")
        text = walkthrough.section(planned([mixed], HEAD), 10_000)
        self.assertIn("` src/m.py ` (Logic) +1 −1 · removed after head line 5, head line 20\n", text)
        added_first = File("src/n.py", "@@ -1,1 +1,3 @@\n a\n+b\n+c\n@@ -20,2 +22,1 @@\n d\n-e\n", "modified")
        text = walkthrough.section(planned([added_first], HEAD), 10_000)
        self.assertIn("· head lines 2–3, removed after head line 22\n", text)

    def test_a_logic_cycle_still_comes_before_docs_and_config(self):
        left = File("b.py", "@@ -0,0 +1,2 @@\n+def alpha_one():\n+    beta_two()\n", "added")
        right = File("a.py", "@@ -0,0 +1,2 @@\n+def beta_two():\n+    alpha_one()\n", "added")
        config = File("app.toml", "@@ -0,0 +1 @@\n+x = 1\n", "added")
        test = File("tests/test_a.py", "@@ -0,0 +1 @@\n+beta_two()\n", "added")
        plan = planned([config, DOCS, test, left, right], HEAD)
        self.assertEqual([row["path"] for row in plan["steps"]], ["a.py", "b.py", "tests/test_a.py", "app.toml", "README.md"])

    def test_the_whole_file_tells_a_docstring_after_a_wrapped_or_commented_header(self):
        # Issue 213: the docstring after these headers was read as code, so `class Invoice:` in it defined
        # a name and ordered totals.py after format.py.
        body = ['    """Format an order.', "", "    Example:", "", "    class Invoice:", "        pass", '    """',
                "    return str(order)"]
        user = File("app/totals.py", added_patch(["from billing import Invoice", "", "def total(invoice: Invoice):",
                                                  "    return invoice.amount"]), "added")
        for header in (["def render(order, *, currency):"], ["def render(order):  # pragma: no cover"],
                       ["def render(", "    order,", "    *,", "    currency,", "):"],
                       ["def render(", "    order: Order,", ") -> dict[str, int]:  # cached"],
                       ["async def render(order,", "                 currency) -> str:"]):
            with self.subTest(header=header):
                lines = header + body
                f = File("app/format.py", added_patch(lines), "added")
                plan = planned([f, user], HEAD, "", whole({"app/format.py": lines}))
                self.assertEqual([row["after"] for row in plan["steps"]], [[], []])
                self.assertFalse(plan["meaningful"])
        # The same change with no whole file to read is read from the hunk alone, as before.
        wrapped = File("app/format.py", added_patch(["def render(", "    order,", "):"] + body), "added")
        self.assertEqual(planned([wrapped, user], HEAD)["steps"][-1]["after"], ["app/format.py"])

    def test_the_whole_file_says_where_a_hunk_that_opens_inside_a_string_starts(self):
        # The review findings on this change: a hunk that starts inside a module docstring holding an
        # example header (commented, plain or wrapped) or keyword prose, with the closing quotes after it at
        # any indent. The class after the closing quotes is code.
        prefix = ['"""Notes.', "", "Example:", ""]
        for example in (["def render():  # example"], ["def render():"], ["def demo(", "    order,", "):"],
                        ["for each order (paid or", "refunded):"], ["if the order (the customer's) is paid"],
                        ["if retries are set (see the guide."]):
            for closer in ('"""', '    """'):
                with self.subTest(example=example, closer=closer):
                    lines = prefix + example + [closer, "", "class Real:", "    pass"]
                    shown = lines[len(prefix):]
                    start = len(prefix) + 1
                    f = File("src/notes.py", f"@@ -{start},{len(shown) - 2} +{start},{len(shown)} @@\n"
                             + "".join(f" {line}\n" for line in shown[:-2])
                             + "".join(f"+{line}\n" for line in shown[-2:]), "modified")
                    user = File("src/use.py", added_patch(["Real()"]), "added")
                    read = whole({"src/notes.py": lines})
                    plan = planned([f, user], HEAD, OTHER, read)
                    self.assertEqual(plan["steps"][-1]["after"], ["src/notes.py"])
        # And an example inside a docstring the hunk starts in defines nothing.
        lines = ['"""Notes.', "", "class Invoice:", "    pass", '"""']
        f = File("src/notes.py", "@@ -2,1 +2,3 @@\n \n+class Invoice:\n+    pass\n", "modified")
        user = File("src/use.py", added_patch(["Invoice()"]), "added")
        plan = planned([f, user], HEAD, OTHER, whole({"src/notes.py": lines}))
        self.assertEqual(plan["steps"][-1]["after"], [])

    def test_string_lines_reads_the_file_with_the_python_tokenizer(self):
        lines = walkthrough.string_lines
        text = ("def f(\n    x,\n):  # note\n    '''Doc.\n    class Doc:\n    '''\nclass Code:\n"
                '    y = f"""\n{x}\n"""\n')
        self.assertEqual(lines(text, {}), [False, False, False, False, True, True, False, False, True, True])
        # One-line strings inside a signature (one holding an apostrophe, a raw one holding `#`) and a
        # multi-line one: only the lines inside the multi-line string start inside a string.
        text = ('def f(\n    a: Annotated[str, """The customer\'s order."""],\n    b=r"""#""",\n'
                '    c="""see note 1)\n    more""",\n) -> str:\n    """Doc.\n    class Doc:\n    """\n')
        self.assertEqual(lines(text, {}), [False, False, False, False, True, False, False, True, True])
        # A file that is not what the patch shows, or that does not tokenize, gives nothing.
        self.assertIsNone(lines("x = 1\n", {1: "x = 2"}))
        self.assertIsNone(lines("x = 1\n", {2: "y = 2"}))
        self.assertIsNone(lines('x = """never closed\n', {}))
        self.assertIsNone(lines("if x:\n    a = 1\n  b = 2\n", {}))
        # A lone carriage return inside a line moves no tokenizer row: the flags stay on their lines.
        self.assertEqual(lines('x = 1  # a\rb\ny = """\nclass A:\n"""\n', {}), [False, False, True, True])
        # A file that starts with a byte-order mark tokenizes like any other.
        self.assertEqual(lines('\ufeffx = """\nclass A:\n"""\n', {}), [False, True, True])
        # Template strings (3.14) and f-strings come in parts; the lines between them are inside.
        self.assertEqual(lines('y = f"""\n{x}\nclass A:\n"""\nclass B:\n', {}), [False, True, True, True, False])

    def test_a_file_that_differs_from_the_patch_or_is_not_python_is_read_from_the_hunk(self):
        body = ["def render(", "    order,", "):", '    """', "    class Invoice:", '    """']
        f = File("app/format.py", added_patch(body), "added")
        user = File("app/totals.py", added_patch(["Invoice()"]), "added")
        self.assertEqual(planned([f, user], HEAD, "", whole({"app/format.py": body}))["steps"][-1]["after"],
                         [])
        stale = whole({"app/format.py": body[:-1] + ["    pass"]})
        self.assertEqual(planned([f, user], HEAD, "", stale)["steps"][-1]["after"], ["app/format.py"])
        calls = []
        planned([File("app/a.ts", added_patch(["export class Ledger {}"]), "added")], HEAD, "",
                         lambda side, paths: calls.append(paths) or {})
        self.assertEqual(calls, [])
        # A reader that fails leaves no walkthrough rather than one read from fewer files.
        def broken(side, paths):
            raise subprocess.TimeoutExpired("git", 30)
        with self.assertRaises(walkthrough.Unread):
            planned([f, user], HEAD, "", broken)

        def refused(side, paths):
            raise source.ReviewError("git cat-file exited 128: fatal: detected dubious ownership")
        # What git said is kept, so the log says what to fix.
        with self.assertRaisesRegex(walkthrough.Unread, "dubious ownership"):
            planned([f, user], HEAD, "", refused)

    def test_removed_lines_are_read_against_the_base_file_at_the_base_commit(self):
        inside = ['"""Notes.', "class Gone:", "    pass", '"""']
        user = File("src/use.py", added_patch(["Gone()"]), "added")
        f = File("src/old.py", "@@ -1,4 +1,2 @@\n \"\"\"Notes.\n-class Gone:\n-    pass\n \"\"\"\n", "modified")
        read = whole({"src/old.py": [inside[0], inside[3]]}, base={"src/old.py": inside})
        self.assertEqual(planned([f, user], HEAD, OTHER, read)["steps"][-1]["after"], [])
        # A deleted file and a renamed one are read at the base by their old path.
        gone = File("src/old.py", "@@ -1,4 +0,0 @@\n" + "".join(f"-{line}\n" for line in inside), "removed")
        self.assertEqual(planned([gone, user], HEAD, OTHER, whole({}, base={"src/old.py": inside}))
                         ["steps"][-1]["after"], [])
        moved = File("src/new.py", "@@ -1,4 +1,2 @@\n \"\"\"Notes.\n-class Gone:\n-    pass\n \"\"\"\n", "renamed",
                     previous="src/old.py")
        read = whole({"src/new.py": [inside[0], inside[3]]}, base={"src/old.py": inside})
        self.assertEqual(planned([moved, user], HEAD, OTHER, read)["steps"][-1]["after"], [])
        # A base the checkouts do not hold (a shallow clone) leaves the removed lines to the hunk alone.
        self.assertEqual(planned([gone, user], HEAD, OTHER, whole({}))["steps"][-1]["after"], ["src/old.py"])

    def test_a_partial_patch_never_rebuilds_a_base(self):
        # The deployed review of b5a086d3: a patch that leaves out an edit keeping the line count. The base
        # is the real file at the base commit, whose docstring is still open there: `class Gone:` is in it.
        base = ['"""Notes.', "", "class Gone:", "    pass", '"""']
        head = ["# Notes.", "", "x = 1", '"""']
        f = File("src/old.py", "@@ -3,2 +3,1 @@\n-class Gone:\n-    pass\n+x = 1\n", "modified")
        user = File("src/use.py", added_patch(["Gone()"]), "added")
        plan = planned([f, user], HEAD, OTHER, whole({"src/old.py": head}, base={"src/old.py": base}))
        self.assertEqual(plan["steps"][-1]["after"], [])

    def test_each_side_is_read_and_tokenized_within_its_own_limits(self):
        # The deployed review of b5a086d3: a head over the read limit dropped the base too. Now the base is
        # read and tokenized on its own.
        inside = ['"""Notes.', "class Gone:", "    pass", '"""']
        f = File("src/old.py", "@@ -1,4 +1,2 @@\n \"\"\"Notes.\n-class Gone:\n-    pass\n \"\"\"\n", "modified")
        user = File("src/use.py", added_patch(["Gone()"]), "added")
        self.assertEqual(planned([f, user], HEAD, OTHER, whole({}, base={"src/old.py": inside}))
                         ["steps"][-1]["after"], [])
        # A base that does not tokenize gives up only the base: the head's docstring is still a string.
        g = File("src/a.py", '@@ -1,1 +1,4 @@\n-y = """\n+y = 1\n+"""Doc.\n+class Invoice:\n+"""\n', "modified")
        uses = File("src/use.py", added_patch(["Invoice()"]), "added")
        read = whole({"src/a.py": ["y = 1", '"""Doc.', "class Invoice:", '"""']}, base={"src/a.py": ['y = """']})
        self.assertEqual(planned([g, uses], HEAD, OTHER, read)["steps"][-1]["after"], [])

    def test_reader_reads_blobs_by_commit_on_each_side(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True,
                                      text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            git("config", "commit.gpgsign", "false")
            Path(tmp, "a.py").write_text("x = 1\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            Path(tmp, "a.py").write_text("x = 2\n")
            Path(tmp, "my module.py").write_text("z = 4\n")
            Path(tmp, "big.py").write_text("#" * (walkthrough.MAX_READ + 1))
            Path(tmp, "bin.py").write_bytes(b"\0")
            Path(tmp, "c.py").write_text("y = 3\n")
            git("add", ".")
            git("commit", "-qm", "head")
            head = git("rev-parse", "HEAD")
            # The base branch moves on: the base is still read at its commit, not at the branch.
            Path(tmp, "a.py").write_text("x = 3\n")
            git("commit", "-qam", "later")
            read = walkthrough.reader(tmp, head, base)
            self.assertEqual(read("head", ["a.py", "big.py", "bin.py", "no ne.py", "my module.py", "a.py"]),
                             {"a.py": "x = 2\n", "my module.py": "z = 4\n"})
            self.assertEqual(read("base", ["a.py", "c.py"]), {"a.py": "x = 1\n"})
            self.assertEqual(walkthrough.reader(tmp, "not-a-sha", base)("head", ["a.py"]), {})
            self.assertEqual(walkthrough.reader(tmp, head, "")("base", ["a.py"]), {})
            self.assertEqual(walkthrough.reader(None, head, base)("head", ["a.py"]), {})
            # A base commit the checkout lacks (a shallow clone) is read from the next root that has it.
            with tempfile.TemporaryDirectory() as shallow:
                subprocess.run(["git", "init", "-q", shallow], check=True)
                self.assertEqual(walkthrough.reader(shallow, head, base)("base", ["a.py"]), {})
                self.assertEqual(walkthrough.reader(shallow, head, base, (tmp,))("base", ["a.py"]), {"a.py": "x = 1\n"})
            # A directory that is no repository gives nothing, read through the real git.
            with tempfile.TemporaryDirectory() as plain:
                self.assertEqual(walkthrough.reader(plain, head, base)("head", ["a.py"]), {})
            # The files of one side share one byte budget, taken in the order asked.
            with patch.object(walkthrough, "READ_TOTAL", 7):
                self.assertEqual(walkthrough.reader(tmp, head, base)("head", ["c.py", "a.py"]), {"c.py": "y = 3\n"})
                self.assertEqual(walkthrough.reader(tmp, head, base)("head", ["a.py", "c.py"]), {"a.py": "x = 2\n"})
            # A git read that times out is not taken for a missing file, through the real `run` too.
            with patch.object(source.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 30)), \
                    self.assertRaises(subprocess.TimeoutExpired):
                walkthrough.reader(tmp, head, base)("head", ["a.py"])

    def test_reader_charges_the_budget_in_the_order_asked_whichever_root_holds_a_file(self):
        sha = "c" * 40
        blobs = {"first": {"b.py": ("2" * 40, b"y = 2\n")},
                 "second": {"a.py": ("1" * 40, b"x = 1\n"), "b.py": ("2" * 40, b"y = 2\n"),
                            "app/my module.py": ("3" * 40, b"z = 4\n")}}

        def git(args, *, data=None, timeout=None, env=None):
            root, mode = args[2], args[4]
            held = blobs[Path(root).name]
            if mode.startswith("--batch-check"):
                rows = []
                for spec in data.decode().splitlines():
                    path = spec.split(":", 1)[1]
                    rows.append(f"{held[path][0]} blob {len(held[path][1])}" if path in held else f"{spec} missing")
                return ("\n".join(rows) + "\n").encode()
            by_oid = {oid: text for oid, text in held.values()}
            return b"".join(f"{oid} blob {len(by_oid[oid])}\n".encode() + by_oid[oid] + b"\n"
                            for oid in data.decode().split())
        with tempfile.TemporaryDirectory() as tmp, patch.object(walkthrough, "run", side_effect=git), \
                patch.object(walkthrough, "READ_TOTAL", 6):
            for name in ("first", "second"):
                Path(tmp, name, ".git").mkdir(parents=True)
            read = walkthrough.reader(Path(tmp, "first"), sha, sha, (Path(tmp, "second"),))
            # a.py comes first and only the second root has it: it takes the budget, not b.py from the first.
            self.assertEqual(read("base", ["a.py", "b.py"]), {"a.py": "x = 1\n"})
            # A path with a space that the first root lacks is looked for in the next.
            self.assertEqual(walkthrough.reader(Path(tmp, "first"), sha, sha, (Path(tmp, "second"),))(
                "base", ["app/my module.py"]), {"app/my module.py": "z = 4\n"})

    def test_reader_raises_when_git_refuses_or_fails_in_a_repository(self):
        with tempfile.TemporaryDirectory() as repo:
            Path(repo, ".git").mkdir()
            for reason in ("fatal: detected dubious ownership in repository at '/r'",
                           "fatal: bad config line 1 in file .git/config",
                           "fatal: not a git repository: /r/.git/worktrees/gone"):
                def git(args, *, data=None, timeout=None, env=None, reason=reason):
                    raise source.ReviewError(f"git cat-file exited 128: {reason}")
                with self.subTest(reason=reason), patch.object(walkthrough, "run", side_effect=git), \
                        self.assertRaises(source.ReviewError):
                    walkthrough.reader(repo, "c" * 40)("head", ["a.py"])
            # No git on the host gives nothing, as no repository does.
            with patch.object(walkthrough, "run", side_effect=FileNotFoundError("git")):
                self.assertEqual(walkthrough.reader(repo, "c" * 40)("head", ["a.py"]), {})
            clock = iter([0, 0, 31])
            ok = lambda args, *, data=None, timeout=None, env=None: b"1111111111111111111111111111111111111111 blob 1\n"
            with patch.object(walkthrough, "run", side_effect=ok), \
                    patch.object(walkthrough.time, "monotonic", side_effect=lambda: next(clock)), \
                    self.assertRaises(subprocess.TimeoutExpired):
                walkthrough.reader(repo, "c" * 40)("head", ["a.py"])
        # Through the real git, in any locale: a `.git` file pointing nowhere is a broken repository.
        with tempfile.TemporaryDirectory() as broken:
            Path(broken, ".git").write_text("gitdir: /nonexistent/.git/worktrees/gone\n")
            with self.assertRaises(source.ReviewError):
                walkthrough.reader(broken, "c" * 40)("head", ["a.py"])

    def test_a_last_line_without_a_newline_is_read_with_the_whole_file(self):
        f = File("src/a.py", "@@ -1,2 +1,2 @@\n x = 1\n-y = 2\n\\ No newline at end of file\n+class Ledger: pass\n"
                             "\\ No newline at end of file\n", "modified")
        user = File("src/use.py", added_patch(["Ledger()"]), "added")
        read = lambda side, paths: {"src/a.py": "x = 1\nclass Ledger: pass"} if side == "head" else {}
        self.assertEqual(planned([f, user], HEAD, OTHER, read)["steps"][-1]["after"], ["src/a.py"])

    def test_a_type_change_with_two_patches_for_one_path_keeps_each_its_own(self):
        removed = File("src/a.py", "@@ -1,2 +0,0 @@\n-x = 1\n-y = 2\n", "removed")
        added = File("src/a.py", "@@ -0,0 +1 @@\n+target.py\n", "added")
        plan = planned([removed, added], HEAD, OTHER, whole({"src/a.py": ["target.py"]}))
        self.assertEqual([(row["added"], row["removed"]) for row in plan["steps"]], [(0, 2), (1, 0)])

    def test_reader_reads_a_checkout_inside_a_repository_and_passes_over_a_host_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True,
                                      text=True).stdout.strip()
            git("init", "-q")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            git("config", "commit.gpgsign", "false")
            Path(tmp, "sub").mkdir()
            Path(tmp, "sub", "a.py").write_text("x = 1\n")
            git("add", ".")
            git("commit", "-qm", "head")
            head = git("rev-parse", "HEAD")
            self.assertEqual(walkthrough.reader(Path(tmp, "sub"), head)("head", ["sub/a.py"]), {"sub/a.py": "x = 1\n"})
            # A symlink to the repository is the repository; a directory git will not search up from
            # (GIT_CEILING_DIRECTORIES) is no repository, whatever lies above it.
            with tempfile.TemporaryDirectory() as links:
                Path(links, "repo").symlink_to(tmp)
                self.assertEqual(walkthrough.reader(Path(links, "repo"), head)("head", ["sub/a.py"]), {"sub/a.py": "x = 1\n"})
            with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(Path(tmp).resolve())}):
                self.assertEqual(walkthrough.reader(Path(tmp, "sub"), head)("head", ["sub/a.py"]), {})
            with patch.object(source.subprocess, "run", side_effect=FileNotFoundError("git")):
                self.assertEqual(walkthrough.reader(tmp, head)("head", ["sub/a.py"]), {})
                # A checkout without its own `.git` asks git to find one: no git means no repository.
                self.assertEqual(walkthrough.reader(Path(tmp, "sub"), head)("head", ["sub/a.py"]), {})
            # A git that cannot start for want of resources is raised, not taken for no git.
            with patch.object(source.subprocess, "run", side_effect=OSError(11, "Resource temporarily unavailable")), \
                    self.assertRaises(OSError):
                walkthrough.reader(tmp, head)("head", ["sub/a.py"])
            # A git that is there but cannot run is no git, for either kind of checkout.
            with patch.object(source.subprocess, "run", side_effect=PermissionError("git")):
                self.assertEqual(walkthrough.reader(tmp, head)("head", ["sub/a.py"]), {})
                self.assertEqual(walkthrough.reader(Path(tmp, "sub"), head)("head", ["sub/a.py"]), {})

    def test_reader_skips_a_blob_gone_between_its_two_reads(self):
        def git(args, *, data=None, timeout=None, env=None):
            if args[4].startswith("--batch-check"):
                return b"1111111111111111111111111111111111111111 blob 6\n2222222222222222222222222222222222222222 blob 6\n"
            return (b"1111111111111111111111111111111111111111 missing\n"
                    b"2222222222222222222222222222222222222222 blob 6\ny = 2\n\n")
        with tempfile.TemporaryDirectory() as repo, patch.object(walkthrough, "run", side_effect=git):
            Path(repo, ".git").mkdir()
            self.assertEqual(walkthrough.reader(repo, "c" * 40)("head", ["a.py", "b.py"]), {"b.py": "y = 2\n"})

    def test_only_files_to_order_are_read_and_none_past_the_file_limit(self):
        asked = []

        def read(side, paths):
            asked.append(list(paths))
            return {}
        generated = File("src/app/schema_pb2.py", added_patch(["# @generated", "class Generated: pass"]), "added")
        planned([STORE, TEST, generated, DOCS], HEAD, "", read)
        self.assertEqual(asked, [["src/app/store.py"]])
        asked.clear()
        with patch.object(walkthrough, "MAX_FILES", 1), self.assertRaises(ValueError):
            planned([STORE, API], HEAD, "", read)
        self.assertEqual(asked, [])

    def test_each_patch_is_parsed_once(self):
        # The deployed review of #220: a TypeScript file was parsed for string flags it never gets.
        calls = []

        def counted(f):
            calls.append(f.path)
            return PARSED(f)
        ts = File("app/a.ts", added_patch(["export class Ledger {}"]), "added")
        with patch.object(walkthrough, "parsed", side_effect=counted):
            planned([ts, STORE, API], HEAD, "", whole({"src/app/store.py": ["import os", "def save_record(x):",
                                                                  "    return x", "", "def other():"]}))
        self.assertEqual(sorted(calls), ["app/a.ts", "src/app/api.py", "src/app/store.py"])

    def test_a_walkthrough_that_misplaces_a_line_is_refused(self):
        with patch.object(walkthrough, "atoms", side_effect=lambda f, strings=None, hunks=None: ATOMS(f) * 2), \
                self.assertRaisesRegex(ValueError, "exactly once"):
            planned([STORE], HEAD)


class StoryInputTests(unittest.TestCase):
    REPORT = {"degraded": ["README.md"], "failed_coverage": ["uv.lock"], "not_reviewable": ["img.png"],
              "omitted": ["docs/gone.md"],
              "checks": [{"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": [{}, {}]}],
              "static_checks": [{"tool": "osv-scanner", "path": "uv.lock", "source": "ci", "state": "could-not-check",
                                 "findings": [], "reason": "stale report"}]}

    def test_the_input_is_one_versioned_record_of_the_change_bound_to_base_and_head_and_of_the_review(self):
        packet = walkthrough.story_input([STORE, API], HEAD, OTHER, coverage=walkthrough.coverage_of(self.REPORT, ["src/app/store.py"]),
                                         evidence=walkthrough.evidence_of(self.REPORT))
        self.assertEqual(asdict(packet), {
            "version": 1, "head": HEAD, "base": OTHER,
            "files": ({"path": "src/app/store.py", "patch": STORE.patch, "status": "modified", "absent": False,
                       "previous": "", "known_no_text": False},
                      {"path": "src/app/api.py", "patch": API.patch, "status": "modified", "absent": False,
                       "previous": "", "known_no_text": False}),
            "coverage": {"shown": ["src/app/store.py"], "degraded": ["README.md"], "failed": ["uv.lock"],
                         "not_reviewable": ["img.png"], "omitted": ["docs/gone.md"]},
            "evidence": {"checks": [{"tool": "osv-scanner", "path": "uv.lock", "source": "ci", "state": "could-not-check",
                                     "findings": 0, "reason": "stale report"},
                                    {"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": 2}],
                         "omitted": 0, "tests": []}})
        # The same review gives the same input, whatever order its groups and checks came in.
        shuffled = dict(self.REPORT, omitted=["docs/gone.md"], failed_coverage=["uv.lock"],
                        static_checks=list(reversed(self.REPORT["static_checks"])))
        self.assertEqual(packet, walkthrough.story_input([STORE, API], HEAD, OTHER,
                                                        coverage=walkthrough.coverage_of(shuffled, ["src/app/store.py"]),
                                                        evidence=walkthrough.evidence_of(shuffled)))

    def test_the_coverage_is_read_from_the_report_in_its_own_groups(self):
        self.assertEqual(walkthrough.coverage_of(self.REPORT), {"shown": [], "degraded": ["README.md"], "failed": ["uv.lock"],
                                                               "not_reviewable": ["img.png"], "omitted": ["docs/gone.md"]})
        self.assertEqual(walkthrough.coverage_of({}), walkthrough.EMPTY_COVERAGE)
        self.assertEqual(walkthrough.evidence_of({}), {"checks": [], "omitted": 0, "tests": []})
        # Without a review the input carries both, empty: never absent.
        packet = walkthrough.story_input(CHANGE, HEAD)
        self.assertEqual((packet.coverage, packet.evidence),
                         (walkthrough.EMPTY_COVERAGE, {"checks": [], "omitted": 0, "tests": []}))
        self.assertEqual(packet, walkthrough.story_input(CHANGE, HEAD))
        self.assertEqual(packet.files, tuple(CHANGE))

    def test_the_coverage_and_evidence_are_copied_in_whole_so_nothing_later_changes_them(self):
        # Neither the defaults nor a plan's record share a list with the report or with another input.
        given = {"shown": ["src/app/store.py"], "degraded": [], "failed": [], "not_reviewable": [], "omitted": []}
        checks = {"checks": [{"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": 1}], "tests": []}
        packet = walkthrough.story_input(CHANGE, HEAD, coverage=given, evidence=checks)
        bare = walkthrough.story_input(CHANGE, HEAD)
        first = walkthrough.plan(packet)
        second = walkthrough.plan(packet)
        given["shown"].append("README.md")
        checks["checks"][0]["findings"] = 5
        packet.coverage["failed"].append("uv.lock")
        packet.evidence["checks"].append({"tool": "x"})
        first["coverage"]["omitted"].append("docs/x.md")
        first["evidence"]["tests"].append("a test")
        bare.coverage["degraded"].append("README.md")
        self.assertEqual(second["coverage"]["shown"], ["src/app/store.py"])
        self.assertEqual((second["coverage"]["failed"], second["evidence"]["checks"][0]["findings"], second["evidence"]["tests"]),
                         ([], 1, []))
        self.assertEqual((bare.coverage["degraded"], bare.evidence["checks"]), (["README.md"], []))

    def test_an_input_is_a_snapshot_of_the_coverage_and_evidence_it_was_built_with(self):
        # The report's lists can change between the input being built and the plan being made; the input cannot.
        given = {"shown": ["src/app/store.py"], "degraded": [], "failed": [], "not_reviewable": [], "omitted": []}
        checks = {"checks": [{"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": 1}], "tests": []}
        packet = walkthrough.story_input(CHANGE, HEAD, coverage=given, evidence=checks)
        given["shown"].append("README.md")
        checks["checks"][0]["findings"] = 5
        plan = walkthrough.plan(packet)
        self.assertEqual((plan["coverage"]["shown"], plan["evidence"]["checks"][0]["findings"]),
                         (["src/app/store.py"], 1))
        self.assertEqual(walkthrough.story_input(CHANGE, HEAD).coverage, walkthrough.EMPTY_COVERAGE)
        self.assertEqual(walkthrough.EMPTY_COVERAGE, {"shown": [], "degraded": [], "failed": [], "not_reviewable": [], "omitted": []})

    def test_a_malformed_check_row_counts_nothing_and_drops_no_walkthrough(self):
        # Findings that are not a list, a row that is not a dict, and a tool or path that is not text.
        report = {"checks": [{"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": 3},
                             {"tool": "go-analysis", "state": "could-not-check"}, "not a row", None,
                             {"tool": 7, "path": ["x"], "state": "complete", "findings": []}],
                  "static_checks": ["not a row", None]}
        evidence = walkthrough.evidence_of(report)
        self.assertEqual(evidence, {"checks": [{"tool": 7, "path": ["x"], "state": "complete", "findings": 0},
                                                {"tool": "go-analysis", "path": None, "state": "could-not-check", "findings": 0},
                                                {"tool": "shellcheck", "path": "deploy.sh", "state": "complete", "findings": 0}],
                                    "omitted": 0, "tests": []})
        plan = planned(CHANGE, HEAD, coverage=walkthrough.coverage_of(report), evidence=evidence)
        self.assertEqual((plan["evidence"], [row["path"] for row in plan["steps"]][0]),
                         (evidence, "src/app/old.py"))

    def test_a_missing_check_list_is_no_row_and_the_cap_breaks_ties_on_state(self):
        # `None` where a list of checks should be, and two rows equal in tool, path and source that
        # differ in state: the one that sorts first is the one kept at the cap.
        self.assertEqual(walkthrough.evidence_of({"checks": None, "static_checks": None}),
                         {"checks": [], "omitted": 0, "tests": []})
        rows = [{"tool": "t", "path": "p", "source": "ci", "state": state} for state in ("could-not-check", "complete")]
        # 499 rows that sort before the two, so the cap falls between them.
        report = {"checks": [{"tool": f"a{i:04}", "path": "p", "source": "ci", "state": "complete"} for i in range(499)] + rows[:1],
                  "static_checks": rows[1:]}
        evidence = walkthrough.evidence_of(report)
        kept = [row["state"] for row in evidence["checks"] if row["tool"] == "t"]
        self.assertEqual((len(evidence["checks"]), evidence["omitted"], kept), (500, 1, ["complete"]))

    def test_at_most_500_check_rows_are_kept_and_the_rest_counted(self):
        rows = [{"tool": "tool", "path": f"src/file{n:04}.py", "state": "complete", "findings": []} for n in range(600)]
        evidence = walkthrough.evidence_of({"static_checks": rows})
        self.assertEqual((len(evidence["checks"]), evidence["omitted"]), (walkthrough.KEPT_CHECKS, 100))
        # Kept in the sorted order, so which rows survive does not depend on the report's.
        self.assertEqual([row["path"] for row in evidence["checks"]][:2], ["src/file0000.py", "src/file0001.py"])
        self.assertEqual(evidence["checks"][-1]["path"], f"src/file{walkthrough.KEPT_CHECKS - 1:04}.py")
        self.assertEqual(evidence["tests"], [])

    def test_an_input_bound_to_no_head_to_another_head_than_its_files_are_read_at_or_to_no_known_version_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no head"):
            walkthrough.plan(walkthrough.story_input(CHANGE, ""))
        # `reader` binds its reads to the head it was given; a plan for another head would read whole
        # files from another revision, so it is refused rather than made from them.
        read = walkthrough.reader(Path("."), OTHER, HEAD)
        self.assertEqual((read.head, read.base), (OTHER, HEAD))
        with self.assertRaisesRegex(ValueError, "not the head"):
            walkthrough.plan(walkthrough.story_input(CHANGE, HEAD), read)
        self.assertEqual([row["path"] for row in walkthrough.plan(walkthrough.story_input(CHANGE, OTHER), read)["steps"]],
                         [row["path"] for row in planned(CHANGE)["steps"]])
        with self.assertRaisesRegex(ValueError, "Unsupported story input version"):
            walkthrough.plan(replace(walkthrough.story_input(CHANGE, HEAD), version=2))

    def test_the_plan_records_the_coverage_and_evidence_and_changes_no_step(self):
        bare = planned(CHANGE)
        self.assertEqual((bare["coverage"], bare["evidence"], bare["input_version"]),
                         (walkthrough.EMPTY_COVERAGE, {"checks": [], "omitted": 0, "tests": []}, 1))
        given = planned(CHANGE, HEAD, "", coverage=walkthrough.coverage_of(self.REPORT, ["src/app/store.py"]),
                     evidence=walkthrough.evidence_of(self.REPORT))
        self.assertEqual(given["coverage"], {"shown": ["src/app/store.py"], "degraded": ["README.md"], "failed": ["uv.lock"],
                                            "not_reviewable": ["img.png"], "omitted": ["docs/gone.md"]})
        self.assertEqual(given["evidence"]["tests"], [])
        self.assertEqual([(row["tool"], row["path"]) for row in given["evidence"]["checks"]],
                         [("osv-scanner", "uv.lock"), ("shellcheck", "deploy.sh")])
        for key in ("steps", "folded", "unavailable", "unchanged", "lines", "files", "meaningful", "head", "base"):
            self.assertEqual(given[key], bare[key], key)


class DecideTests(unittest.TestCase):
    def test_the_three_settings_on_the_first_review(self):
        meaningful = planned(CHANGE, HEAD)
        routine = planned([STORE], HEAD)
        for mode, plan, shown in (("off", meaningful, False), ("auto", meaningful, True), ("auto", routine, False),
                                  ("always", routine, True), ("always", planned([IMAGE], HEAD), False),
                                  ("always", planned([LOCK], HEAD), False)):
            with self.subTest(mode=mode, steps=len(plan["steps"])):
                self.assertIs(walkthrough.decide(mode, plan, None, HEAD), shown)

    def test_only_the_first_reviewed_head_shows_it(self):
        plan = planned(CHANGE, HEAD)
        self.assertTrue(walkthrough.decide("always", plan, HEAD, HEAD))
        self.assertFalse(walkthrough.decide("always", plan, OTHER, HEAD))
        self.assertFalse(walkthrough.decide("always", plan, "", HEAD))

    def test_the_record_is_written_once_and_never_replaced(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(walkthrough.first_head(tmp, project, 3))
            walkthrough.remember(tmp, project, 3, HEAD)
            walkthrough.remember(tmp, project, 3, OTHER)
            self.assertEqual(walkthrough.first_head(tmp, project, "3"), HEAD)
            self.assertIsNone(walkthrough.first_head(tmp, project, 4))
            # Only the record itself is left behind, never a partial or pending file.
            self.assertEqual(len(records(Path(tmp) / "walkthroughs")), 1)

    def test_a_file_system_without_hard_links_still_gets_the_record(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(walkthrough.os, "link", side_effect=PermissionError("no links")):
                walkthrough.remember(tmp, project, 3, HEAD)
                walkthrough.remember(tmp, project, 3, OTHER)
            self.assertEqual(walkthrough.first_head(tmp, project, 3), HEAD)
            self.assertEqual(len(records(Path(tmp) / "walkthroughs")), 1)

    def test_a_failed_write_leaves_no_empty_record(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        real = tempfile.NamedTemporaryFile

        def failing(*args, **kwargs):
            handle = real(*args, **kwargs)
            handle.write = lambda text: (_ for _ in ()).throw(OSError("disk full"))
            return handle
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(walkthrough.tempfile, "NamedTemporaryFile", side_effect=failing):
                walkthrough.remember(tmp, project, 3, HEAD)
            self.assertIsNone(walkthrough.first_head(tmp, project, 3))
            self.assertEqual(records(Path(tmp) / "walkthroughs"), [])

    def test_an_empty_record_left_by_a_crash_is_no_record_and_is_replaced(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        with tempfile.TemporaryDirectory() as tmp:
            path = walkthrough.marker(tmp, project, 3)
            path.parent.mkdir(parents=True)
            path.write_text("")
            self.assertIsNone(walkthrough.first_head(tmp, project, 3))
            walkthrough.remember(tmp, project, 3, HEAD)
            self.assertEqual(walkthrough.first_head(tmp, project, 3), HEAD)
            self.assertEqual(len(records(path.parent)), 1)

    def test_an_empty_record_is_repaired_without_hard_links(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        with tempfile.TemporaryDirectory() as tmp:
            path = walkthrough.marker(tmp, project, 3)
            path.parent.mkdir(parents=True)
            path.write_text("")
            with patch.object(walkthrough.os, "link", side_effect=PermissionError("no links")):
                walkthrough.remember(tmp, project, 3, HEAD)
            self.assertEqual(walkthrough.first_head(tmp, project, 3), HEAD)

    def test_records_are_made_one_at_a_time(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        locks = []
        real_flock = walkthrough.fcntl.flock

        def flock(handle, operation):
            locks.append(operation)
            return real_flock(handle, operation)
        with tempfile.TemporaryDirectory() as tmp, patch.object(walkthrough.fcntl, "flock", side_effect=flock), \
                patch.object(walkthrough.os, "link", side_effect=PermissionError("no links")):
            walkthrough.remember(tmp, project, 3, HEAD)
            self.assertEqual(walkthrough.first_head(tmp, project, 3), HEAD)
        self.assertIn(walkthrough.fcntl.LOCK_EX, locks)

    def test_a_failed_write_leaves_no_record(self):
        project = project_from(dict(provider="github", url="https://github.com/acme/app", requester_ids=[7],
                                    checkout=tempfile.gettempdir()))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(walkthrough.os, "replace", side_effect=OSError("disk full")):
                walkthrough.remember(tmp, project, 3, HEAD)
            self.assertIsNone(walkthrough.first_head(tmp, project, 3))
            self.assertEqual(records(Path(tmp) / "walkthroughs"), [])


class SectionTests(unittest.TestCase):
    def test_paths_are_quoted_and_a_refused_path_is_withheld(self):
        hostile = File("src/`x` @admin [a](http://e).py", "@@ -0,0 +1 @@\n+save_record(2)\n", "added")
        private = File("src/alice@example.com.py", "@@ -0,0 +1 @@\n+save_record(3)\n", "added")
        text = walkthrough.section(planned([STORE, hostile, private], HEAD), 10_000)
        self.assertIn("`` src/`x` @admin [a](http://e).py ``", text)
        self.assertNotIn("alice@example.com", text)
        self.assertIn("a path withheld from this comment", text)
        self.assertTrue(text.startswith("\n<details><summary>Suggested reading order · 3 steps</summary>"))

    def test_leading_steps_fit_with_a_count_of_the_rest_or_nothing(self):
        plan = planned(CHANGE, HEAD)
        full = walkthrough.section(plan, 10_000)
        self.assertNotIn("omitted", full)
        for spare in range(0, len(full.encode()) + 1, 7):
            text = walkthrough.section(plan, spare)
            self.assertLessEqual(len(text.encode()), spare)
            if text and text != full:
                self.assertIn("more steps omitted to fit the comment", text)
                self.assertIn("1. ", text)
        self.assertEqual(walkthrough.section(plan, 50), "")
        self.assertEqual(walkthrough.section(plan, len(full.encode())), full)

    def test_the_lines_after_the_steps_are_their_own_paragraphs(self):
        plan = planned(CHANGE, HEAD)
        for spare in (10_000, 700):
            lines = walkthrough.section(plan, spare).splitlines()
            last = max(index for index, line in enumerate(lines) if line[:1].isdigit() and ". " in line[:5])
            self.assertEqual(lines[last + 1], "")
            for index, line in enumerate(lines):
                if line.startswith(("Folded", "No patch", "Each of", "1 more", "2 more", "3 more")):
                    self.assertEqual(lines[index - 1], "", line)

    def test_the_accounting_line_counts_folded_lines_apart(self):
        text = walkthrough.section(planned(CHANGE, HEAD), 10_000)
        self.assertIn("Each of the 14 lines changed in the patches is in exactly one step or the folded line "
                      "(12 lines in steps).", text)
        alone = walkthrough.section(planned([STORE], HEAD), 10_000)
        self.assertIn("Each of the 3 lines changed in the patches is in exactly one step. ", alone)

    def test_a_step_says_when_the_model_did_not_review_its_file(self):
        text = walkthrough.section(planned(CHANGE, HEAD), 10_000, {"src/app/api.py"})
        row = next(line for line in text.splitlines() if "src/app/api.py ` (Logic)" in line)
        self.assertTrue(row.endswith("not reviewed by the model"))
        self.assertIn("head lines 11–12", row)
        self.assertIn("· deleted", next(line for line in text.splitlines() if "old.py" in line))


def report(findings=(), state="reviewed", **extra):
    return dict({"provider": "cursor", "state": state, "tier": "regular", "findings": list(findings), "checks": [],
                 "omitted": [], "degraded": [], "not_reviewable": [], "failed_coverage": []}, **extra)


def finding(n, message="A finding."):
    return dict(path="src/app/api.py", line=n, end_line=n, title=f"Finding {n}", message=message)


class PublishTests(unittest.TestCase):
    def post(self, value):
        with seams.seam("post_comment", publication) as post:
            cli.publish("acme/app#3", HEAD, value)
        return post.call_args.args[3]

    def test_the_section_follows_the_findings_and_changes_nothing_else(self):
        plan = dict(planned(CHANGE, HEAD), mode="auto")
        without = self.post(report([finding(11)]))
        text = self.post(report([finding(11)], walkthrough=plan))
        section = walkthrough.section(plan, 10_000)
        # Added whole, after the findings and before the closing attribution, and nothing else differs.
        self.assertEqual(text.count(section), 1)
        self.assertEqual(text.replace(section, ""), without)
        self.assertLess(text.index("Finding 11"), text.index(section))
        self.assertLess(text.index(section), text.index("Review by"))

    def test_findings_always_win_the_room(self):
        plan = dict(planned(CHANGE, HEAD), mode="always")
        findings = [finding(n, "x" * 2400) for n in range(1, 7)]
        without = self.post(report(findings))
        text = self.post(report(findings, walkthrough=plan))
        self.assertTrue(without.startswith(text.split("<details><summary>Suggested reading order")[0]))
        self.assertLessEqual(len(text.encode()), cli.FORGE_COMMENT_BYTES)
        self.assertEqual(text.count("x" * 2400), without.count("x" * 2400))

    def test_one_more_hunk_is_singular(self):
        patch_text = "".join(f"@@ -{n * 10},1 +{n * 10},1 @@\n-a{n}\n+b{n}\n" for n in range(1, 6))
        text = walkthrough.section(planned([File("src/x.py", patch_text, "modified")], HEAD), 10_000)
        self.assertIn("head lines 10, 20, 30, 40 +1 more hunk\n", text)
        self.assertNotIn("+1 more hunks", text)

    def test_one_step_is_singular(self):
        text = walkthrough.section(planned([STORE], HEAD), 10_000)
        self.assertIn("Suggested reading order · 1 step</summary>", text)

    def test_a_failure_while_rendering_posts_the_comment_without_it(self):
        plan = dict(planned(CHANGE, HEAD), mode="always")
        without = self.post(report([finding(11)]))
        with patch.object(walkthrough, "section", side_effect=RuntimeError("boom")):
            self.assertEqual(self.post(report([finding(11)], walkthrough=plan)), without)

    def test_a_failed_review_has_no_section(self):
        plan = dict(planned(CHANGE, HEAD), mode="always")
        for state in ("model-unavailable", "findings-dropped", "over-budget", "empty"):
            with self.subTest(state=state):
                value = report(state=state, walkthrough=plan, estimated_input_tokens=1, max_input_tokens=1)
                self.assertNotIn("Suggested reading order", self.post(value))


class SettingTests(unittest.TestCase):
    row = dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=tempfile.gettempdir())

    def test_off_by_default_and_only_three_values(self):
        self.assertEqual(project_from(self.row).walkthrough, "off")
        for mode in walkthrough.MODES:
            self.assertEqual(project_from(dict(self.row, walkthrough=mode)).walkthrough, mode)
        for value in ("on", True, None, ""):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "walkthrough must be"):
                project_from(dict(self.row, walkthrough=value))

    def test_the_poller_forwards_the_setting_to_the_child(self):
        from cursor_pr import poll
        project = project_from(dict(self.row, walkthrough="auto"))
        done = json.dumps({"state": "reviewed", "publication": "posted-or-already-present"}).encode()
        with tempfile.TemporaryDirectory() as tmp, patch("cursor_pr.poll.supervised", return_value=done) as run, \
                patch("cursor_pr.poll.history.interval", return_value=0):
            poll.run_review(project, 3, Path(tmp))
        forwarded = json.loads(run.call_args.kwargs["env"]["REVIEW_FORGE_PROJECT"])
        self.assertEqual(project_from(forwarded).walkthrough, "auto")


class RequestTests(unittest.TestCase):
    """The setting through a whole posted review: first head only, deduplicated, never touching findings."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.row = dict(provider="github", url="https://github.com/acme/app", requester_ids=[7], checkout=tmp.name)

    def review(self, mode, head=HEAD, files=CHANGE, *extra, checks=(), failure=False):
        # A cache of its own per review: a cached answer changes the receipt line.
        self.runs = getattr(self, "runs", 0) + 1
        args = cli.parser().parse_args(["--change", "acme/app#3", "--post", "--repo", str(self.tmp),
                                        "--cache-dir", str(self.tmp / f"cache-{self.runs}"), "--max-input-tokens", "60000", *extra])
        args.forge_project = project_from(dict(self.row, walkthrough=mode))
        args.forge_state = self.tmp / "state"
        answer = {"findings": [{"path": "src/app/api.py", "line": 11, "end_line": 11, "title": "Finding",
                                "message": "A finding."}], "dropped": [], "model_usage": None}
        posts = []
        with patch.dict(os.environ, {"REVIEW_PROVIDER": "cursor"}), \
                patch.object(cli, "forge_change", return_value=source.Change(head, files, "acme/app#3")), \
                patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None,
                                                               "both": [], "references": []}), \
                patch.object(cli, "scan_files", return_value=list(checks)), patch.object(engine, "started", 0), \
                patch.object(engine, "invoke", **({"side_effect": engine.ModelFailure("No answer")} if failure
                                                  else {"return_value": answer})) as model, \
                seams.seam("post_comment", publication, side_effect=lambda *a, **k: posts.append(a[3])), \
                patch.object(cli.forge_status, "outcome", return_value="skipped"), \
                patch.object(cli.inline, "outcome", return_value={}):
            os.environ.pop("REVIEW_STATE_DIR", None)  # The finding ledger is not under test.
            result, code = cli.run_request(args)
        return result, code, posts, model.call_count

    def test_off_adds_nothing_and_auto_adds_it_to_the_first_review_only(self):
        off, off_code, off_posts, _ = self.review("off")
        self.assertNotIn("walkthrough", off)
        self.assertFalse((self.tmp / "state" / "walkthroughs").exists())
        first, code, posts, calls = self.review("auto")
        self.assertEqual(calls, 1)  # The review's own call; the walkthrough makes none.
        self.assertEqual((first["findings"], first["state"], code), (off["findings"], off["state"], off_code))
        self.assertEqual(first["walkthrough"]["mode"], "auto")
        self.assertIn("Suggested reading order", posts[0])
        self.assertTrue(posts[0].startswith(off_posts[0].split("\nReceipt:")[0].rsplit("\n", 1)[0]))
        # The same head again: the same comment, so the publication receipt can suppress it.
        again, _, repeat, _ = self.review("auto")
        self.assertEqual(repeat, posts)
        # A later head is no longer the first review.
        later, _, later_posts, _ = self.review("auto", OTHER)
        self.assertNotIn("walkthrough", later)
        self.assertNotIn("Suggested reading order", later_posts[0])
        self.assertEqual(later["findings"], first["findings"])

    def test_the_review_reads_whole_files_from_its_own_checkout_at_its_head(self):
        made, asked = [], []

        def reader(*args):
            made.append(args)
            return lambda side, paths: asked.append((side, sorted(paths))) or {}
        with patch.object(walkthrough, "reader", side_effect=reader):
            result, _, _, _ = self.review("always")
        self.assertIn("walkthrough", result)
        self.assertEqual([(Path(args[0]).resolve(), args[1]) for args in made], [(self.tmp.resolve(), HEAD)])
        # The Python files whose definitions order others are read once per side: the head where lines
        # were added, the base where lines were removed (a deleted file has only a base).
        self.assertEqual(asked, [("head", ["src/app/api.py", "src/app/store.py"]),
                                 ("base", ["src/app/api.py", "src/app/old.py"])])

    def test_the_walkthrough_records_the_review_s_coverage_and_the_checks_it_ran_at_the_head(self):
        check = {"tool": "shellcheck", "path": "deploy.sh", "state": "could-not-check", "findings": [],
                 "reason": "tool unavailable"}
        result, _, _, _ = self.review("always", checks=[check])
        entry = result["walkthrough"]
        self.assertEqual((entry["input_version"], entry["head"], entry["base"]), (1, HEAD, ""))
        # The review's own static check of the lockfile is there too, by tool and path, ahead of the local one.
        rows = entry["evidence"]["checks"]
        self.assertEqual([(row["tool"], row["path"]) for row in rows], [("osv-scanner", "uv.lock"), ("shellcheck", "deploy.sh")])
        self.assertEqual((rows[1], entry["evidence"]["tests"], entry["evidence"]["omitted"]),
                         (dict(check, findings=0), [], 0))
        # Settled after the passes: every file with a text patch was shown, the binary one without a patch
        # is outside the review, and the deleted file, absent from this checkout, could not be read there.
        self.assertEqual(entry["coverage"], {"shown": ["README.md", "src/app/api.py", "src/app/store.py",
                                                        "tests/test_store.py", "uv.lock"],
                                            "degraded": [], "failed": [], "not_reviewable": ["src/app/old.py"],
                                            "omitted": ["img.png"]})

    def test_the_walkthrough_s_coverage_is_settled_after_the_passes_not_before_them(self):
        # A pass that fails leaves every path it planned (the lockfile with them, only counted) failed and
        # degraded, and those groups are the report's only once the passes are over: a coverage recorded
        # before them would hold neither.
        failed, _, posts, calls = self.review("always", failure=True)
        self.assertEqual((failed["state"], calls), ("model-unavailable", 1))
        coverage = failed["walkthrough"]["coverage"]
        self.assertEqual(coverage["failed"], ["README.md", "src/app/api.py", "src/app/store.py", "tests/test_store.py",
                                              "uv.lock"])
        self.assertEqual(coverage["degraded"], coverage["failed"])
        self.assertEqual((coverage["shown"], coverage["not_reviewable"], coverage["omitted"]),
                         ([], ["src/app/old.py"], ["img.png"]))
        self.assertNotIn("Suggested reading order", posts[0])

    def test_files_that_could_not_be_read_leave_the_offer_for_the_next_review(self):
        def reader(*args):
            def read(side, paths):
                raise subprocess.TimeoutExpired("git", 30)
            return read
        with patch.object(walkthrough, "reader", side_effect=reader):
            unread, _, posts, _ = self.review("always")
        self.assertNotIn("walkthrough", unread)
        self.assertNotIn("Suggested reading order", posts[0])
        # The next review, at a later head, is still offered it.
        later, _, later_posts, _ = self.review("always", OTHER)
        self.assertIn("walkthrough", later)
        self.assertIn("Suggested reading order", later_posts[0])

    def test_a_git_failure_reading_the_files_ends_the_offer_like_any_failure(self):
        def reader(*args):
            def read(side, paths):
                raise source.ReviewError("git cat-file exited 128: fatal: detected dubious ownership")
            return read
        with patch.object(walkthrough, "reader", side_effect=reader):
            failed, _, _, _ = self.review("always")
        self.assertNotIn("walkthrough", failed)
        later, _, _, _ = self.review("always", OTHER)
        self.assertNotIn("walkthrough", later)

    def test_a_routine_first_review_in_auto_mode_ends_the_offer(self):
        result, _, posts, _ = self.review("auto", HEAD, [STORE])
        self.assertNotIn("walkthrough", result)
        later, _, _, _ = self.review("always", OTHER)
        self.assertNotIn("walkthrough", later)

    def test_a_failure_recording_the_first_review_keeps_the_posted_result(self):
        expected, code, _, _ = self.review("off")
        with patch.object(walkthrough, "remember", side_effect=RuntimeError("boom")):
            result, failed_code, posts, _ = self.review("always")
        self.assertEqual((result["publication"], result["findings"], failed_code),
                         ("posted-or-already-present", expected["findings"], code))
        self.assertIn("Suggested reading order", posts[0])

    def test_a_first_review_with_nothing_to_read_does_not_end_the_offer(self):
        binary = File("img.png", "", "added", absent=True, known_no_text=True)
        empty, _, _, _ = self.review("always", HEAD, [binary])
        self.assertEqual(empty["state"], "empty")
        self.assertFalse((self.tmp / "state" / "walkthroughs").exists())
        later, _, posts, _ = self.review("always", OTHER)
        self.assertIn("walkthrough", later)

    def test_a_first_review_with_no_patch_to_order_does_not_end_the_offer(self):
        missing = File("src/app/big.py", "", "modified", absent=True)
        first, _, _, _ = self.review("always", HEAD, [missing, IMAGE])
        self.assertNotIn("walkthrough", first)
        self.assertFalse((self.tmp / "state" / "walkthroughs").exists())
        later, _, _, _ = self.review("always", OTHER)
        self.assertIn("walkthrough", later)

    def test_a_first_review_whose_plan_fails_still_ends_the_offer(self):
        with patch.object(walkthrough, "plan", side_effect=ValueError("Over 400 files to order")):
            first, _, _, _ = self.review("always")
        self.assertNotIn("walkthrough", first)
        self.assertIsNotNone(walkthrough.first_head(self.tmp / "state", project_from(self.row), 3))
        later, _, _, _ = self.review("always", OTHER)
        self.assertNotIn("walkthrough", later)

    def test_mid_and_dropped_reviews_have_none(self):
        for extra in (("--tier", "mid"), ("--explain-dropped",)):
            with self.subTest(extra=extra):
                result, _, posts, _ = self.review("always", HEAD, CHANGE, *extra)
                self.assertNotIn("walkthrough", result)
                self.assertFalse((self.tmp / "state" / "walkthroughs").exists())

    def test_a_failure_while_planning_leaves_the_review_unchanged(self):
        expected, code, posts, _ = self.review("off")
        with patch.object(walkthrough, "plan", side_effect=RuntimeError("boom")):
            result, failed_code, failed_posts, _ = self.review("always")
        self.assertNotIn("walkthrough", result)
        self.assertEqual((result["findings"], result["state"], failed_code), (expected["findings"], expected["state"], code))
        self.assertEqual(failed_posts, posts)


if __name__ == "__main__":
    unittest.main()
