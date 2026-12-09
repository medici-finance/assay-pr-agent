from bisect import bisect_right
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from cursor_pr import attempt, cli, edit_evidence, engine, source
from cursor_pr.source import local_change


class EditEvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")  # The CRLF cases need their bytes kept as written.
        # The image has no global Git identity: without these, every fixture commit fails in CI.
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        # Tests check what is selected, not how fast: a loaded machine must not cut the 2 s budget short.
        budget = patch.object(edit_evidence, "BUDGET", 120)
        budget.start()
        self.addCleanup(budget.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, files):
        for path, contents in files.items():
            full = self.repo / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(contents)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def blobs(self, base, head):
        return edit_evidence.Blobs(self.repo, base, head)

    def evidence(self, base, head, selected=None, shown=None):
        files = local_change(self.repo, base, head).files
        if selected:
            files = [f for f in files if f.path == selected]
        if shown:
            # Only `shown` fit the prompt; the other changed files reach evidence through the overlay.
            overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
            _, anchors, _, _ = engine.pack([f for f in files if f.path == shown], [])
            return edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors, overlay=overlay)
        _, anchors, _, _ = engine.pack(files, [])
        return edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)

    def test_import_reads_exact_revision_and_skips_ambiguous_modules_and_symlinks(self):
        base = self.commit({
            "app.ts": 'import save from "./old";\n',
            "helpers/api.ts": "export default function save() { return 2; }\n",
            "helpers/unknown.ts": "export const other = 1;\n",
            "helpers/unknown.js": "export const other = 2;\n",
            "private": "outside_regular_source\n",
        })
        (self.repo/"symlink.ts").symlink_to("private")
        head = self.commit({"app.ts": 'import save from "./helpers/api";\n'
                             'import other from "./helpers/unknown";\n'
                             'import symlink from "./symlink";\n'})
        (self.repo/"helpers/api.ts").write_text("uncommitted\n")
        evidence = self.evidence(base, head)
        self.assertEqual(evidence, ["Import target helpers/api.ts:1: export default function save() { return 2; }"])

    def test_pinned_base_index_hits_are_rechecked_and_changed_head_config_is_visible(self):
        base = self.commit({
            "app.py": "def deliver(data):\n    if not data:\n        return\n    return send(data)\n",
            "routes.py": 'route("/previous")\n',
            "deploy.yaml": "prefix: /previous\n",
            "caller.py": "deliver(payload)\n",
            "outdated.py": "deliver(payload)\n",
        })
        head = self.commit({
            "app.py": "def deliver(data):\n    return send(data)\n",
            "routes.py": 'route("/payments")\n',
            "new.yaml": "prefix: /payments\n",
            "outdated.py": "unrelated(payload)\n",
        })

        def lookup(cache, revision, terms, *, kinds):
            if revision == base and "reference" in kinds and "deliver" in terms:
                return [("outdated.py", 1, "reference"), ("caller.py", 1, "reference")]
            return []

        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        # new.yaml did not fit the prompt: its changed line is evidence the model cannot otherwise see.
        _, shown, _, _ = engine.pack([f for f in files if f.path != "new.yaml"], [])
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, shown, overlay=overlay)
            in_prompt = self.evidence(base, head)
        self.assertIn("Possible caller caller.py:1: deliver(payload)", evidence)
        self.assertIn("Route config new.yaml:1: prefix: /payments", evidence)
        self.assertNotIn("outdated.py", str(evidence))
        # When new.yaml is in the prompt, its line is not repeated as evidence.
        self.assertNotIn("new.yaml", str(in_prompt))

    def test_relative_python_import_shows_sibling_module(self):
        base = self.commit({"pkg/use.py": "pass\n", "pkg/__init__.py": "# Package\n",
                            "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"pkg/use.py": "from . import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/helper.py:1: def fetch(): pass"])

    def test_route_config_skips_a_longer_route_with_the_same_suffix(self):
        base = self.commit({"app.py": 'route("/previous")\n'})
        head = self.commit({"app.py": 'route("/orders")\n', "routes.yaml": "path: /old/orders\npath: /orders\n"})
        self.assertEqual(self.evidence(base, head, shown="app.py"), ["Route config routes.yaml:2: path: /orders"])

    def test_nightly_snapshot_older_than_patch_base_locates_the_unchanged_caller(self):
        nightly = self.commit({
            "lib.py": "def deliver(data):\n    if data is None:\n        return\n    return consume(data)\n",
            "call.py": "from lib import deliver\ndeliver(payload)\n",
        })
        cache_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cache_tmp.cleanup)
        cache = Path(cache_tmp.name)
        edit_evidence.repo_index.build(self.repo, nightly, cache)
        base = self.commit({"other": "later change\n"})
        head = self.commit({"lib.py": "def deliver(data):\n    return consume(data)\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        evidence = edit_evidence.select(self.repo, base, head, cache, files, anchors)
        self.assertIn("Possible caller call.py:2: deliver(payload)", evidence)

    def test_regular_first_pass_uses_lookup_without_an_extra_review_call(self):
        base = self.commit({"app.py": "import previous\n", "lib.py": "def calculate(): return 9\n"})
        head = self.commit({"app.py": "from lib import calculate\n"})
        args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head,
                                        "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"])
        with patch.object(attempt, "review", return_value=({"findings": [], "dropped": []}, False)) as model:
            report, code = cli.execute(args)
        self.assertEqual(code, 0)
        self.assertEqual(report["regular_evidence_excerpts"], 1)
        model.assert_called_once()
        prompt, _, anchors, *_ = model.call_args.args
        self.assertIn("Import target lib.py:1: def calculate()", prompt)
        self.assertEqual(set(anchors), {"app.py"})
        self.assertEqual(report["estimated_input_tokens"], engine.tokens(prompt))

    def test_packed_review_keeps_original_anchors_and_never_exceeds_token_ceiling(self):
        base = self.commit({"app.py": "import before\n", "pkg/utils.py": "def calculate(): return 1\n"})
        head = self.commit({"app.py": "from pkg.utils import calculate\n"})
        files = local_change(self.repo, base, head).files
        packed, anchors, _, _ = engine.pack(files, [])
        evidence = self.evidence(base, head)
        self.assertEqual(evidence, ["Import target pkg/utils.py:1: def calculate(): return 1"])
        size = engine.tokens(packed)
        self.assertEqual(edit_evidence.attach(packed, size, size, None, evidence), (packed, size, 0))
        prompt, used, count = edit_evidence.attach(packed, size, 6000, None, evidence)
        self.assertEqual((count, used), (1, engine.tokens(prompt)))
        self.assertLessEqual(used, 6000)
        self.assertEqual(list(anchors), ["app.py"])
        self.assertIn(evidence[0], prompt)
        trusted_sources = prompt.split("\nUse only the supplied ", 1)[1].split("Do not use tools.", 1)[0]
        self.assertIn(", scanner evidence, and related head code.", trusted_sources)

    def test_from_package_import_submodule_shows_the_submodule(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "# Package\n",
                            "pkg/helper.py": "def fetch(): pass\n", "pkg/sub/use.py": "pass\n",
                            "pkg/sub/__init__.py": "\n", "pkg/sub/tool.py": "def run(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n", "pkg/sub/use.py": "from .sub import tool\n"})
        self.assertEqual(self.evidence(base, head, "app.py"), ["Import target pkg/helper.py:1: def fetch(): pass"])
        base = self.commit({"pkg/use.py": "pass\n"})
        head = self.commit({"pkg/use.py": "from .sub import tool\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/sub/tool.py:1: def run(): pass"])

    def test_from_package_import_name_falls_back_to_the_package(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "VALUE = 1\ndef helper(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/__init__.py:2: def helper(): pass"])

    def test_dotted_javascript_specifier_tries_source_extensions(self):
        base = self.commit({"app.ts": "export {};\n", "user.service.ts": "export class UserService {}\n"})
        head = self.commit({"app.ts": 'import { UserService } from "./user.service";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target user.service.ts:1: export class UserService {}"])

    def test_import_target_line_matches_the_whole_imported_name(self):
        base = self.commit({"app.ts": "export {};\n",
                            "api.ts": "export const unsaved = 1;\nexport default function save() {}\n",
                            "util.ts": "export function transform() {}\nexport const ns = 1;\n"})
        head = self.commit({"app.ts": 'import save from "./api";\nimport { ns } from "./util";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target api.ts:2: export default function save() {}",
                                                     "Import target util.ts:2: export const ns = 1;"])

    def test_one_undecodable_blob_does_not_stop_later_evidence(self):
        base = self.commit({"app.ts": "export {};\n", "good.ts": "export const ok = 1;\n"})
        (self.repo/"bad.ts").write_bytes(b"export const bad = '\xff';\n")
        base = self.commit({})
        head = self.commit({"app.ts": 'import { bad } from "./bad";\nimport { ok } from "./good";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target good.ts:1: export const ok = 1;"])

    def test_nearby_guard_is_found_just_below_a_long_hunk(self):
        body = "".join(f"    step{i}(data)\n" for i in range(40))
        tail = "".join(f"    keep{i}(data)\n" for i in range(6)) + "    if not ready(data):\n        return\n"
        base = self.commit({"app.py": "def deliver(data):\n    if not data:\n        return\n" + body + tail})
        changed = "".join(f"    other{i}(data)\n" for i in range(40))
        head = self.commit({"app.py": "def deliver(data):\n" + changed + tail})
        evidence = self.evidence(base, head)
        self.assertIn("Nearby guard app.py:", str(evidence))
        self.assertTrue(any("if not ready(data):" in item for item in evidence), evidence)

    def test_one_missing_blob_does_not_stop_later_evidence(self):
        base = self.commit({"app.ts": "export {};\n", "gone.ts": "export const gone = 1;\n",
                            "good.ts": "export const ok = 1;\n"})
        head = self.commit({"app.ts": 'import { gone } from "./gone";\nimport { ok } from "./good";\n'})
        oid = self.git("rev-parse", f"{head}:gone.ts")
        (self.repo/".git/objects"/oid[:2]/oid[2:]).unlink()
        self.assertEqual(self.evidence(base, head), ["Import target good.ts:1: export const ok = 1;"])

    def test_package_binding_and_submodule_of_the_same_name_are_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "VALUE = 1\ndef helper(): return 1\n",
                            "pkg/helper.py": "OTHER = 2\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_package_reexport_beside_the_submodule_is_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "from .helper import helper\n",
                            "pkg/helper.py": "import os\ndef helper(): return 1\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_filesystem_path_call_is_not_a_route(self):
        base = self.commit({"app.py": "pass\n", "settings.yaml": "dir: /var\n"})
        head = self.commit({"app.py": 'target = os.path.join("/tmp", name)\nurl_for = 1 if x else "/tmp"\n',
                            "settings.yaml": "dir: /tmp\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_route_signal_reads_a_call_and_not_a_key(self):
        base = self.commit({"routes.json": '{"path": "/old"}\n', "app.js": "x\n"})
        head = self.commit({"routes.json": '{"path": "/orders"}\n', "app.js": "router.get('/users', list)\n"})
        files = local_change(self.repo, base, head).files
        found = edit_evidence.signals(files, {"routes.json": {1: ""}, "app.js": {1: ""}}, self.blobs(base, head))
        self.assertNotIn(("route", "routes.json", "/orders", ""), found)
        self.assertIn(("route", "app.js", "/users", ""), found)

    def test_words_in_comments_are_not_declarations(self):
        base = self.commit({
            "lib.py": "def deliver(data):\n    # the fn returns early\n    if data is None:\n        return\n    return consume(data)\n",
            "call.py": "deliver(payload)\n",
        })
        head = self.commit({"lib.py": "def deliver(data):\n    # the fn returns early\n    return consume(data)\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertIn(("guard", "lib.py", "deliver"), [signal[:3] for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))])

    def test_each_name_of_a_multi_name_import_is_looked_up(self):
        base = self.commit({"pkg/__init__.py": "\n", "pkg/use.py": "pass\n", "pkg/context.py": '"""Context."""\n',
                            "pkg/index.py": "import os\ndef lookup(): pass\n", "web/app.ts": "export {};\n",
                            "web/x.ts": "export const a = 1;\nexport function newThing() {}\n"})
        head = self.commit({"pkg/use.py": "from . import context, index\nfrom .index import (lookup)\n",
                            "web/app.ts": 'import { a, newThing } from "./x";\n'})
        evidence = self.evidence(base, head)
        self.assertIn("Import target pkg/index.py:1: import os", evidence)
        self.assertIn("Import target pkg/index.py:2: def lookup(): pass", evidence)
        self.assertIn("Import target web/x.ts:2: export function newThing() {}", evidence)

    def test_import_of_an_undefined_name_shows_nothing(self):
        base = self.commit({"app.py": "pass\n", "lib.py": '"""Library."""\nimport os\n',
                            "app.ts": "export {};\n", "api.ts": "export function save() {}\nexport default function other() {}\n"})
        head = self.commit({"app.py": "from lib import missing\n", "app.ts": 'import save from "./api";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target api.ts:2: export default function other() {}"])

    def test_package_mentioning_the_name_beside_a_submodule_is_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "from .helper import helper  # re-export\n"
                            "__all__ = ['exported', 'helper']\n", "pkg/helper.py": "import os\ndef helper(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_sibling_import_shows_the_package_definition_without_a_submodule(self):
        base = self.commit({"pkg/use.py": "pass\n", "pkg/__init__.py": "def helper(): return 1\n",
                            "pkg/other.py": "pass\n"})
        head = self.commit({"pkg/use.py": "from . import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/__init__.py:1: def helper(): return 1"])
        base = self.commit({"pkg/helper.py": "def helper(): return 2\n"})
        head = self.commit({"pkg/use.py": "from . import helper\nfrom pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_nearby_guard_stops_at_the_next_function(self):
        base = self.commit({"app.py": "def first(data):\n    if not data:\n        return\n    use(data)\n"
                            "    done(data)\n    end(data)\n\n\ndef second(other):\n    if not other:\n        raise ValueError\n"})
        head = self.commit({"app.py": "def first(data):\n    use(data)\n    done(data)\n    end(data)\n\n\n"
                            "def second(other):\n    if not other:\n        raise ValueError\n"})
        self.assertNotIn("Nearby guard", str(self.evidence(base, head)))

    def test_method_guard_gives_no_callers(self):
        body = "".join(f"        x{i} = 1\n" for i in range(8))
        nightly = self.commit({"svc.py": "class Service:\n    def deliver(self, data):\n        def inner():\n"
                               "            pass\n" + body + "        if not data:\n            return\n        return 1\n",
                               "call.py": "service.deliver(payload)\n"})
        cache_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cache_tmp.cleanup)
        edit_evidence.repo_index.build(self.repo, nightly, Path(cache_tmp.name))
        head = self.commit({"svc.py": "class Service:\n    def deliver(self, data):\n        def inner():\n"
                            "            pass\n" + body + "        return 1\n"})
        files = local_change(self.repo, nightly, head).files
        _, anchors, _, _ = engine.pack(files, [])
        # The parser finds the method that encloses the guard: a method gives no guard signal.
        self.assertNotIn("guard", [signal[0] for signal in edit_evidence.signals(files, anchors, self.blobs(nightly, head))])
        evidence = edit_evidence.select(self.repo, nightly, head, Path(cache_tmp.name), files, anchors)
        self.assertNotIn("Possible caller", str(evidence))  # A method's receiver cannot be matched.

    def test_only_names_added_to_an_import_line_are_looked_up(self):
        base = self.commit({"pkg/__init__.py": "\n", "pkg/a.py": "def a(): pass\n", "pkg/b.py": "def b(): pass\n",
                            "pkg/c.py": "def c(): pass\n", "pkg/new.py": "def new(): pass\n",
                            "pkg/use.py": "from . import a, b, c\nfrom .a import (a,\n    b)\n"})
        head = self.commit({"pkg/use.py": "from . import a, b, c, new\nfrom .a import (a, new,\n    b)\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/new.py:1: def new(): pass"])

    def test_call_or_nested_method_is_not_the_imported_definition(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "from .impl import helper\nhelper()\n"
                            "class Box:\n    def helper(self): pass\n",
                            "app.ts": "export {};\n", "api.ts": "export function load() { return save(); }\n"
                            "export function save() {}\n"})
        head = self.commit({"app.py": "from pkg import helper\n", "app.ts": 'import { save } from "./api";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target api.ts:2: export function save() {}"])

    def guards(self, base, head):
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        return [signal[:3] for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))
                if signal[0] == "guard"]

    def test_renamed_function_guard_gives_no_callers(self):
        base = self.commit({"lib.py": "def fetch(x):\n    if not x:\n        return\n    return x\n"})
        head = self.commit({"lib.py": "def fetch_all(x):\n    return x\n"})
        self.assertEqual(self.guards(base, head), [])

    def test_signature_change_keeps_the_guard_and_takes_no_later_function(self):
        base = self.commit({"lib.py": 'def fetch(x):\n    """Doc."""\n    if not x:\n        return\n    return x\n'})
        head = self.commit({"lib.py": 'def fetch(x, y):\n    """Doc."""\n    return x\n\n\ndef helper():\n    pass\n'})
        self.assertEqual(self.guards(base, head), [("guard", "lib.py", "fetch")])

    def test_guard_in_a_renamed_function_is_not_given_to_a_later_one(self):
        base = self.commit({"lib.py": "def old(x):\n    if not x:\n        return\n    return x\n"})
        head = self.commit({"lib.py": "def other(x):\n    return x\n\n\ndef helper():\n    pass\n"})
        self.assertEqual(self.guards(base, head), [])

    def test_guard_header_from_the_preimage_is_not_used(self):
        body = "".join(f"    x{i} = 1\n" for i in range(12))
        base = self.commit({"lib.py": "def old(x):\n" + body + "    if not x:\n        return\n    return x\n"})
        head = self.commit({"lib.py": "def new(x):\n" + body + "    return x\n"})
        files = local_change(self.repo, base, head).files
        headers = [h.section_header for f in files for h in edit_evidence.hunks(f)]
        self.assertTrue(any("def old" in header for header in headers), headers)
        found = self.guards(base, head)
        self.assertNotIn(("guard", "lib.py", "old"), found)
        # The parser reads old() as the guard's function, and a renamed function's callers are not looked up.
        self.assertEqual(found, [])

    def test_guards_are_followed_in_python_only(self):
        base = self.commit({"svc.ts": "class Service {\n  async deliver(data) {\n    if (!data) {\n      return;\n"
                            "    }\n    return send(data);\n  }\n}\n"})
        head = self.commit({"svc.ts": "class Service {\n  async deliver(data) {\n    return send(data);\n  }\n}\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [])

    def test_collapsed_multi_line_import_shows_only_its_new_name(self):
        base = self.commit({"pkg/__init__.py": "\n", "pkg/x.py": "def a(): pass\ndef b(): pass\ndef c(): pass\ndef d(): pass\n",
                            "pkg/use.py": "from .x import (\n    a,\n    b,\n    c,\n)\n",
                            "web/x.ts": "export const a = 1;\nexport const d = 2;\n", "web/app.ts": 'import {\n  a,\n} from "./x";\n'})
        head = self.commit({"pkg/use.py": "from .x import a, b, c, d\n", "web/app.ts": 'import { a, d } from "./x";\n'})
        # The parser reads the whole base import, so only d is new.
        self.assertEqual(self.evidence(base, head), ["Import target pkg/x.py:4: def d(): pass",
                                                     "Import target web/x.ts:2: export const d = 2;"])

    def test_named_javascript_import_needs_that_exact_export(self):
        base = self.commit({"app.ts": "export {};\n",
                            "a.ts": "export default function save() {}\n", "b.ts": "function save() {}\n",
                            "c.ts": "function persist() {}\nexport { persist as save };\n",
                            "d.ts": "function save() {}\nexport { load, save };\n"})
        head = self.commit({"app.ts": 'import { save } from "./a";\nimport { save } from "./b";\n'
                            'import { save } from "./c";\nimport { save } from "./d";\n'})
        # c.ts exports save under that name (an alias of persist): the parser reads the exported name.
        self.assertEqual(self.evidence(base, head), ["Import target c.ts:2: export { persist as save };",
                                                     "Import target d.ts:2: export { load, save };"])

    def test_module_level_guard_is_not_given_to_the_header_function(self):
        body = "".join(f"    x{i} = 1\n" for i in range(6))
        base = self.commit({"main.py": "def run():\n    pass\n" + body + "if sys.version_info < (3, 10):\n"
                            "    raise SystemExit\nrun()\n"})
        head = self.commit({"main.py": "def run():\n    pass\n" + body + "run()\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertIn("def run", local_change(self.repo, base, head).files[0].patch)
        self.assertNotIn(("guard", "main.py", "run"), [signal[:3] for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))])

    def test_nearby_guard_skips_the_previous_function(self):
        base = self.commit({"app.py": "def first(other):\n    if not other:\n        raise ValueError\n\n\n"
                            "def second(data):\n    a(data)\n    b(data)\n    c(data)\n    if not data:\n"
                            "        return\n    use(data)\n"})
        head = self.commit({"app.py": "def first(other):\n    if not other:\n        raise ValueError\n\n\n"
                            "def second(data):\n    a(data)\n    b(data)\n    c(data)\n    use(data)\n"})
        self.assertNotIn("Nearby guard", str(self.evidence(base, head)))

    def test_regular_review_goes_on_without_evidence_when_selection_or_attachment_fails(self):
        base = self.commit({"app.py": "import previous\n", "lib.py": "def calculate(): return 9\n"})
        head = self.commit({"app.py": "from lib import calculate\n"})

        def run():
            args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head,
                                            "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"])
            with patch.object(attempt, "review", return_value=({"findings": [], "dropped": []}, False)) as model, \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                report, code = cli.execute(args)
            return report, code, model, stderr.getvalue()
        with patch.object(edit_evidence, "select", return_value=[]):
            plain, _, plain_model, _ = run()
        for name in ("select", "attach"):
            with self.subTest(name), patch.object(edit_evidence, name, side_effect=ValueError("secret lib.py text")):
                report, code, model, stderr = run()
                self.assertEqual((code, report["state"]), (0, "reviewed"))
                self.assertNotIn("regular_evidence_excerpts", report)
                model.assert_called_once()
                prompt = model.call_args.args[0]
                self.assertEqual(prompt, plain_model.call_args.args[0])
                self.assertNotIn("Import target", prompt)
                self.assertEqual(report["estimated_input_tokens"], plain["estimated_input_tokens"])
                self.assertIn("cursor-review: code evidence skipped: ValueError", stderr)
                self.assertNotIn("secret", stderr)
            with self.subTest(name, interrupt=True), patch.object(edit_evidence, name, side_effect=KeyboardInterrupt), \
                    patch.object(attempt, "review") as model, self.assertRaises(KeyboardInterrupt):
                cli.execute(cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head,
                                                     "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"]))
            model.assert_not_called()

    def test_explicit_path_scope_limits_evidence_reads(self):
        base = self.commit({"app.py": "import os\n", "internal.py": "def secret(): return 1\n",
                            "lib.py": "def calculate(): return 9\n"})
        head = self.commit({"app.py": "from internal import secret\nfrom lib import calculate\n",
                            "internal.py": "def secret(): return 2\n"})
        args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head, "--path", "app.py",
                                        "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"])
        with patch.object(attempt, "review", return_value=({"findings": [], "dropped": []}, False)) as model:
            report, code = cli.execute(args)
        self.assertEqual((code, report["state"], report["omitted"]), (2, "partial", ["internal.py"]))
        self.assertNotIn("regular_evidence_excerpts", report)
        self.assertNotIn("Import target", model.call_args.args[0])
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors,
                                              allowed={"app.py", "lib.py"}),
                         ["Import target lib.py:1: def calculate(): return 9"])

    def test_evidence_keeps_room_for_an_interrupted_retry(self):
        base = self.commit({"app.py": "import previous\n", "lib.py": "def calculate(): return 9\n"})
        head = self.commit({"app.py": "from lib import calculate\n"})

        def estimate(*extra, budget=6000):
            args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head, "--estimate",
                                            "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", str(budget), *extra])
            return cli.execute(args)[0]
        with patch.object(edit_evidence, "select", return_value=[]):
            size = estimate()["estimated_input_tokens"]
        budget = 2 * size + 2
        self.assertEqual(estimate(budget=budget)["regular_evidence_excerpts"], 1)
        retrying = estimate("--retry-interrupted", budget=budget)
        self.assertNotIn("regular_evidence_excerpts", retrying)
        self.assertLessEqual(2 * retrying["estimated_input_tokens"], budget)

    def test_nearby_guard_stays_inside_the_edited_function(self):
        base = self.commit({"app.py": "def last(data):\n    if not data:\n        return\n    use(data)\n\n\n"
                            "if __name__ == '__main__':\n    last(1)\n"})
        head = self.commit({"app.py": "def last(data):\n    use(data)\n\n\nif __name__ == '__main__':\n    last(1)\n"})
        self.assertNotIn("Nearby guard", str(self.evidence(base, head)))
        tail = "".join(f"x{i} = {i}\n" for i in range(5))
        base = self.commit({"mod.py": "def before(x):\n    a(x)\n    if not x:\n        return\n    b(x)\n" + tail
                            + "if VERSION < 3:\n    raise SystemExit\n"})
        head = self.commit({"mod.py": "def before(x):\n    a(x)\n    if not x:\n        return\n    b(x)\n" + tail})
        self.assertNotIn("Nearby guard", str(self.evidence(base, head)))

    def test_paths_and_path_arguments_are_not_routes(self):
        base = self.commit({"app.py": "pass\n", "compose.yaml": "volumes: []\n"})
        head = self.commit({"app.py": 'DATA = Path("/var/data")\nhandle = open(path="/tmp/x")\n',
                            "compose.yaml": "volumes: [/var/data, /tmp/x]\n"})
        files = local_change(self.repo, base, head).files
        self.assertEqual(edit_evidence.signals(files, {"app.py": {1: "", 2: ""}}, self.blobs(base, head)), [])
        self.assertEqual(edit_evidence.routes(edit_evidence.parse("a.ts", '@Get("/users") class A {}\n')), [(1, "/users")])

    def test_backslash_continued_import_skips_its_module(self):
        base = self.commit({"pkg/__init__.py": "\n", "pkg/x.py": "def alpha(): pass\ndef beta(): pass\n",
                            "pkg/use.py": "from .x import alpha, \\\n    beta\n"})
        head = self.commit({"pkg/use.py": "from .x import alpha, beta\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_wrapped_signature_still_encloses_the_guard(self):
        base = self.commit({"lib.py": "def deliver(\n    data,\n) -> None:\n    if not data:\n        return\n    use(data)\n"})
        head = self.commit({"lib.py": "def deliver(\n    data,\n) -> None:\n    use(data)\n"})
        self.assertEqual(self.guards(base, head), [("guard", "lib.py", "deliver")])

    def test_import_target_already_in_the_prompt_is_not_repeated(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calculate(): return 1\n"})
        head = self.commit({"app.py": "from lib import calculate\n", "lib.py": "def calculate(): return 2\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_python_guard_callers_are_python(self):
        base = self.commit({"lib.py": "def deliver(data):\n    if not data:\n        return\n    use(data)\n",
                            "web.ts": "deliver(data);\n", "README.md": "Call deliver(data).\n", "call.py": "deliver(x)\n"})
        head = self.commit({"lib.py": "def deliver(data):\n    use(data)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("README.md", 1, "text"), ("web.ts", 1, "reference"), ("call.py", 1, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertEqual([item for item in evidence if item.startswith("Possible caller")],
                         ["Possible caller call.py:1: deliver(x)"])

    def test_default_import_beside_a_namespace_import_is_checked(self):
        self.assertEqual(edit_evidence.import_signals("a.ts", 'import Foo, * as ns from "./x";'),
                         [("import", "a.ts", "./x", "default"), ("import", "a.ts", "./x", "")])

    def test_guard_under_a_changed_def_gives_no_nearby_guard(self):
        base = self.commit({"app.py": "def first(other):\n    if not other:\n        raise ValueError\n\n\n"
                            "def fetch(x):\n    if not x:\n        return\n    return x\n"})
        head = self.commit({"app.py": "def first(other):\n    if not other:\n        raise ValueError\n\n\n"
                            "def fetch(x, y):\n    return x\n"})
        self.assertNotIn("Nearby guard", str(self.evidence(base, head)))

    def test_submodule_import_shows_the_module_not_a_same_named_function(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "\n",
                            "pkg/parse.py": '"""Parsing."""\nimport re\ndef parse(text, strict=False): pass\n'})
        head = self.commit({"app.py": "from pkg import parse\n"})
        self.assertEqual(self.evidence(base, head), ['Import target pkg/parse.py:1: """Parsing."""'])

    def test_absolute_import_with_a_nearer_module_of_that_name_is_ambiguous(self):
        base = self.commit({"services/billing/app.py": "pass\n", "services/billing/utils.py": "def charge(a, b): pass\n",
                            "utils.py": "def charge(a): pass\n"})
        head = self.commit({"services/billing/app.py": "from utils import charge\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_removed_module_level_assertions_take_linear_work(self):
        size = 3000
        base = self.commit({"gen.py": "".join(f"assert table[{i}] == {i}\n" for i in range(size)), "keep.py": "pass\n"})
        head = self.commit({"gen.py": "pass\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        # Each side of the file is parsed once, and every guard is read from that one tree.
        with patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed:
            found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(parsed.call_count, 2)
        self.assertNotIn("guard", [signal[0] for signal in found])
        # An expired deadline stops a file that would otherwise give signals.
        keep = self.commit({"keep.py": "from gen import table\n"})
        files = local_change(self.repo, head, keep).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertTrue(edit_evidence.signals(files, anchors, self.blobs(head, keep)))
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(head, keep), deadline=0), [])

    def test_submodule_beside_a_module_file_of_the_parent_name_is_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg.py": "VALUE = 1\n", "pkg/helper.py": "def helper(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_empty_submodule_still_makes_a_package_binding_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "def helper(): pass\n", "pkg/helper.py": ""})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_function_callers_are_bare_or_through_its_module(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "a.py": "data = json.load(handle)\n", "b.py": "cfg = config.load(name)\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("a.py", 1, "reference"), ("b.py", 1, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertIn("Possible caller b.py:1: cfg = config.load(name)", evidence)
        self.assertNotIn("a.py", str(evidence))

        def calls(text, source):
            return bool(edit_evidence.call_lines(edit_evidence.parse("x.py", text), "load", source))
        self.assertTrue(calls("load(x)", "config.py"))
        self.assertFalse(calls("json.load(x)", "config.py"))
        self.assertTrue(calls("pkg.config.load(x)", "pkg/config.py"))
        self.assertTrue(calls("pkg.load(x)", "pkg/__init__.py"))
        self.assertFalse(calls("pkg.other.load(x)", "pkg/config.py"))

    def test_from_in_a_javascript_comment_is_not_an_import(self):
        base = self.commit({"app.ts": "export {};\n", "utils.ts": "export default function copy() {}\n"})
        head = self.commit({"app.ts": "// copied from './utils'\nlog(\"loaded from './utils'\");\n"})
        self.assertEqual(self.evidence(base, head), [])
        self.assertEqual(edit_evidence.import_signals("a.ts", 'export * from "./x";'), [("import", "a.ts", "./x", "")])
        self.assertEqual(edit_evidence.import_signals("a.ts", 'const { a } = require("./x");'), [("import", "a.ts", "./x", "a")])

    def test_nested_function_guard_gives_no_callers(self):
        base = self.commit({"lib.py": "def outer(data):\n    def validate():\n        if not data:\n            return\n"
                            "        use(data)\n    validate()\n"})
        head = self.commit({"lib.py": "def outer(data):\n    def validate():\n        use(data)\n    validate()\n"})
        self.assertEqual(self.guards(base, head), [])

    def test_absolute_import_shadowed_beside_the_importer_shows_nothing(self):
        base = self.commit({"pkg/__init__.py": "\n", "pkg/app.py": "pass\n", "pkg/json.py": "def dumps(x): pass\n"})
        head = self.commit({"pkg/app.py": "import json\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_guard_far_below_its_def_in_one_hunk_takes_no_outside_function(self):
        body_old = "".join(f"    old{i}(data)\n" for i in range(450))
        body_new = "".join(f"    new{i}(data)\n" for i in range(450))
        base = self.commit({"lib.py": "def before():\n    pass\n\n\ndef long(data):\n" + body_old
                            + "    if not data:\n        return\n"})
        head = self.commit({"lib.py": "def before():\n    pass\n\n\ndef long(data):\n" + body_new})
        # The parser finds long() however far above the guard its def is.
        self.assertEqual(self.guards(base, head), [("guard", "lib.py", "long")])

    def test_src_layout_absolute_import_is_not_its_own_veto(self):
        base = self.commit({"src/pkg/__init__.py": "\n", "src/pkg/cli.py": "pass\n",
                            "src/pkg/engine.py": "def tokens(text): pass\n"})
        head = self.commit({"src/pkg/cli.py": "from pkg.engine import tokens\n"})
        self.assertEqual(self.evidence(base, head), ["Import target src/pkg/engine.py:1: def tokens(text): pass"])

    def test_path_scope_does_not_hide_a_nearer_module(self):
        base = self.commit({"services/billing/app.py": "pass\n", "services/billing/utils.py": "def charge(a, b): pass\n",
                            "utils.py": "def charge(a): pass\n"})
        head = self.commit({"services/billing/app.py": "from utils import charge\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors,
                                              allowed={"services/billing/app.py", "utils.py"}), [])

    def test_one_unreadable_patch_keeps_other_files_signals(self):
        base = self.commit({"a.py": "pass\n", "b.py": "pass\n", "lib.py": "def calculate(): pass\n"})
        head = self.commit({"a.py": "import os\n", "b.py": "from lib import calculate\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        real = edit_evidence.hunks

        def broken(file):
            if file.path == "a.py":
                raise edit_evidence.ReviewError("Incomplete or unrecognized patch in a.py")
            return real(file)
        with patch.object(edit_evidence, "hunks", side_effect=broken):
            self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)),
                             [("import", "b.py", "lib", "calculate")])

    def test_def_inside_a_string_template_does_not_own_a_guard(self):
        base = self.commit({"gen.py": 'def build(data):\n    template = """\ndef handler(event):\n    pass\n    """\n'
                            "    if not data:\n        return\n    emit(template)\n"})
        head = self.commit({"gen.py": 'def build(data):\n    template = """\ndef handler(event):\n    pass\n    """\n'
                            "    emit(template)\n"})
        self.assertNotIn("handler", str(self.guards(base, head)))

        def lookup(cache, revision, terms, *, kinds):
            return [("use.py", 1, "reference")] if "build" in terms else [("use.py", 2, "reference")]
        self.commit({"use.py": "build(data)\nhandler(event)\n"})
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            head = self.git("rev-parse", "HEAD")
            files = [f for f in local_change(self.repo, base, head).files if f.path == "gen.py"]
            _, anchors, _, _ = engine.pack(files, [])
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)
        self.assertEqual([item for item in evidence if item.startswith("Possible caller")],
                         ["Possible caller use.py:1: build(data)"])

    def test_mentions_in_comments_strings_and_docstrings_are_not_callers(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": '# load(path) returns None\nnote = "call load(path)"\n"""\nload(path) docs\n"""\n'
                            "cfg = config.load(name)\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("other.py", number, "reference") for number in (1, 2, 4, 6)]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertEqual([item for item in evidence if item.startswith("Possible caller")],
                         ["Possible caller other.py:6: cfg = config.load(name)"])

    def test_guard_inside_a_code_template_is_text(self):
        base = self.commit({"gen.py": 'TEMPLATE = """\ndef handler(event):\n    if not event:\n        return\n'
                            '    run(event)\n"""\n', "use.py": "handler(e)\n"})
        head = self.commit({"gen.py": 'TEMPLATE = """\ndef handler(event):\n    run(event)\n"""\n'})

        def lookup(cache, revision, terms, *, kinds):
            return [("use.py", 1, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            self.assertEqual(self.evidence(base, head), [])

    def test_dedented_string_end_does_not_cut_the_owner_walk(self):
        base = self.commit({"db.py": 'def fetch(rows):\n    sql = dedent("""\nSELECT 1\n""")\n    if not rows:\n'
                            "        return\n    run(sql)\n"})
        head = self.commit({"db.py": 'def fetch(rows):\n    sql = dedent("""\nSELECT 1\n""")\n    run(sql)\n',
                            "use.py": "fetch(rows)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("use.py", 1, "reference")] if "fetch" in terms else []
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            files = [f for f in local_change(self.repo, base, head).files if f.path == "db.py"]
            _, anchors, _, _ = engine.pack(files, [])
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)
        self.assertIn("Possible caller use.py:1: fetch(rows)", evidence)

    def test_dotted_import_through_a_module_file_shows_nothing(self):
        base = self.commit({"app.py": "pass\n", "pkg.py": "VALUE = 1\n", "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"app.py": "from pkg.helper import fetch\nimport pkg.helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_package_importing_its_own_submodule_shows_it(self):
        base = self.commit({"pkg/__init__.py": "VALUE = 1\n", "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"pkg/__init__.py": "VALUE = 1\nfrom . import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/helper.py:1: def fetch(): pass"])

    def test_caller_checks_read_python_strings_exactly(self):
        def calls(*lines):
            return edit_evidence.call_lines(edit_evidence.parse("x.py", "\n".join(lines) + "\n"), "load", "config.py")
        self.assertEqual(calls('msg = "can\'t" + load(path)'), {1})
        self.assertEqual(calls('note = "call load(path)"'), set())
        self.assertEqual(calls("x = 1  # load(path)"), set())
        self.assertEqual(calls('def f():', '    """Doc with \'\'\' inside."""', 'load(x)'), {3})
        self.assertEqual(calls('x = """', "it's \'\'\' load(x)", '"""', 'load(x)'), {4})

    def test_repeated_locations_count_once(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "".join(f"# load(path) {i}\n" for i in range(6)) + "cfg = config.load(name)\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n"})

        def lookup(cache, revision, terms, *, kinds):
            # The head index lists only the mentions; the base index lists them again and the real call.
            last = 7 if revision == head else 8
            return [("other.py", number, "reference") for number in range(1, last)]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertIn("Possible caller other.py:7: cfg = config.load(name)", evidence)

    def test_commented_require_and_prose_imports_are_not_imports(self):
        self.assertEqual(edit_evidence.import_signals("a.js", '// const legacy = require("./legacy")'), [])
        self.assertEqual(edit_evidence.import_signals("a.py", "    import errors are reported below"), [])
        self.assertEqual(edit_evidence.import_signals("a.py", "import os.path as osp, sys"),
                         [("import", "a.py", "os.path", ""), ("import", "a.py", "sys", "")])


    # Follow-ups from #188: each was found in regex reading, and is answered by the parser.

    def test_signals_come_only_from_hunks_the_prompt_shows(self):
        middle = "".join(f"x{i} = {i}\n" for i in range(20))
        base = self.commit({"app.py": "import os\n" + middle + "import sys\n", "lib.py": "def calculate(): pass\n",
                            "other.py": "def thing(): pass\n"})
        head = self.commit({"app.py": "from lib import calculate\n" + middle + "from other import thing\n"})
        files = local_change(self.repo, base, head).files
        parsed = edit_evidence.hunks(files[0])
        self.assertEqual(len(parsed), 2)
        # The prompt shows a file's patch whole or not at all. Were only the first hunk shown, the import
        # in the second would be an edit the model cannot see: such a file starts no lookup at all.
        for part in (parsed[:1], parsed[1:]):
            anchors = {"app.py": engine.DiffAnchors(part)}
            self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [])
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors), [])
        whole = {"app.py": engine.DiffAnchors(parsed)}
        self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, whole),
                         ["Import target lib.py:1: def calculate(): pass", "Import target other.py:1: def thing(): pass"])

    def test_module_file_beside_its_package_leaves_the_submodule_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg.py": "VALUE = 1\n", "pkg/__init__.py": "def helper(): pass\n",
                            "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_an_import_moved_to_another_hunk_is_not_new(self):
        middle = "".join(f"x{i} = {i}\n" for i in range(20))
        base = self.commit({"app.py": "from lib import calculate\n" + middle, "lib.py": "def calculate(): pass\n"})
        head = self.commit({"app.py": middle + "from lib import calculate\n"})
        self.assertEqual(len(edit_evidence.hunks(local_change(self.repo, base, head).files[0])), 2)
        self.assertEqual(self.evidence(base, head), [])

    def test_backslash_continued_bare_import_is_read_whole(self):
        base = self.commit({"app.py": "import lib, \\\n    tools\n", "lib.py": "def a(): pass\n",
                            "tools.py": "def b(): pass\n", "helpers.py": "def c(): pass\n"})
        head = self.commit({"app.py": "import lib, tools\n"})
        self.assertEqual(self.evidence(base, head), [])
        head = self.commit({"app.py": "import lib, \\\n    tools, helpers\n"})
        self.assertEqual(self.evidence(self.git("rev-parse", head + "~1"), head), ["Import target helpers.py:1: def c(): pass"])
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        # Without the patch base, a changed file's earlier imports are unknown: it gives no signals.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs("", head)), [])

    def test_route_calls_need_a_router_receiver_or_a_decorator(self):
        base = self.commit({"app.py": "pass\n", "web.ts": "export {};\n"})
        head = self.commit({"app.py": 'sftp.get("/var/log/app.log")\nstorage.delete("/tmp/x")\n'
                                      '@app.get("/users")\ndef users(): pass\n',
                            "web.ts": 'client.get("/tmp/y");\nthis.router.post("/orders", h);\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual([signal for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))
                          if signal[0] == "route"],
                         [("route", "app.py", "/users", ""), ("route", "web.ts", "/orders", "")])

    def test_undecodable_package_or_submodule_is_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/helper.py": "def fetch(): pass\n"})
        (self.repo/"pkg/__init__.py").write_bytes(b"# \xff\n")  # Undecodable, and binds nothing.
        base = self.commit({})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])
        (self.repo/"pkg/__init__.py").write_text("x = 1\n")  # Says nothing of helper: the submodule is what loads.
        (self.repo/"pkg/helper.py").write_bytes(b"# \xff\n")
        base = self.commit({"app.py": "pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])
        base = self.commit({"app.py": "pass\n", "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/helper.py:1: def fetch(): pass"])

    def test_quote_and_hash_literals_do_not_change_how_later_lines_read(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": 'QUOTE = \'"""\'\ncfg = config.load(name)\nCOLOR = "#fff"; DOC = """\n'
                                        'load(path) docs\n"""\n'})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("other.py", number, "reference") for number in (4, 2)]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertEqual([item for item in evidence if item.startswith("Possible caller")],
                         ["Possible caller other.py:2: cfg = config.load(name)"])

    def test_a_module_beside_the_importer_named_like_the_first_component_is_ambiguous(self):
        base = self.commit({"services/billing/app.py": "pass\n", "services/billing/utils.py": "def other(): pass\n",
                            "utils/__init__.py": "\n", "utils/money.py": "def charge(a): pass\n"})
        head = self.commit({"services/billing/app.py": "from utils.money import charge\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_an_if_and_its_raise_give_one_guard_signal(self):
        base = self.commit({"lib.py": "def fetch(x):\n    if not x:\n        raise ValueError(x)\n    return x\n"})
        head = self.commit({"lib.py": "def fetch(x):\n    return x\n"})
        self.assertEqual(self.guards(base, head), [("guard", "lib.py", "fetch")])

    def test_definitions_in_docstrings_and_block_comments_do_not_bind(self):
        base = self.commit({"app.py": "pass\n", "lib.py": '"""Example:\n\ndef helper(): pass\n"""\nVALUE = 1\n',
                            "app.ts": "export {};\n", "x.ts": "/*\nexport function save() {}\n*/\nexport const other = 1;\n"})
        head = self.commit({"app.py": "from lib import helper\n", "app.ts": 'import { save } from "./x";\n'})
        self.assertEqual(self.evidence(base, head), [])

    def test_nearby_guard_is_found_past_a_dedented_string(self):
        base = self.commit({"app.py": 'def deliver(data):\n    if not data:\n        return\n    sql = """\nSELECT 1\n"""\n'
                            "    a(data)\n    b(data)\n    c(data)\n    d(data)\n    if not ready(data):\n        return\n"})
        head = self.commit({"app.py": 'def deliver(data):\n    sql = """\nSELECT 1\n"""\n'
                            "    a(data)\n    b(data)\n    c(data)\n    d(data)\n    if not ready(data):\n        return\n"})
        self.assertIn("Nearby guard app.py:9:     if not ready(data):".replace(":     ", ": "), self.evidence(base, head))

    def test_a_call_in_an_f_string_is_a_caller(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": 'msg = f"{config.load(name)}"\n'})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n"})

        def lookup(cache, revision, terms, *, kinds):
            return [("other.py", 1, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertIn('Possible caller other.py:1: msg = f"{config.load(name)}"', evidence)

    def test_a_file_that_does_not_parse_gives_no_evidence(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calculate(): pass\n"})
        head = self.commit({"app.py": "from lib import calculate\ndef broken(:\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_go_router_call_and_typescript_import_equals_are_read(self):
        base = self.commit({"main.go": "package m\n", "app.ts": "export {};\n", "x.ts": "export const a = 1;\n"})
        head = self.commit({"main.go": 'package m\n\nfunc f() { r.Get("/orders", h) }\n',
                            "app.ts": 'import x = require("./x");\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertIn(("route", "main.go", "/orders", ""), found)
        self.assertIn(("import", "app.ts", "./x", ""), found)

    def test_changed_lines_that_only_contain_the_name_do_not_use_up_candidates(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "pass\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n",
                            "other.py": "".join(f"loader{i} = {i}\n" for i in range(edit_evidence.MAX_CANDIDATES + 2)) + "cfg = config.load(name)\n"})
        self.assertIn(f"Possible caller other.py:{edit_evidence.MAX_CANDIDATES + 3}: cfg = config.load(name)", self.evidence(base, head, shown="config.py"))

    def test_client_calls_annotations_and_a_bom_are_read_as_python_does(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "from typing import Callable\nhelper: Callable\n",
                            "web.ts": "export {};\n"})
        (self.repo/"tools.py").write_bytes(b"\xef\xbb\xbfdef calculate(): pass\n")
        base = self.commit({})
        head = self.commit({"app.py": "from lib import helper\nfrom tools import calculate\n",
                            "web.ts": 'api.get("/orders");\n'})
        self.assertEqual(self.evidence(base, head), ["Import target tools.py:1: def calculate(): pass"])
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertNotIn("route", [signal[0] for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))])

    def test_lines_that_only_mention_a_caller_or_route_word_take_no_candidate_slot(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "pass\n", "app.py": 'route("/v1/previous")\n', "routes.yaml": "x: 1\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n",
                            "other.py": "".join(f"data{i} = json.load(f)  # load\n" for i in range(edit_evidence.MAX_CANDIDATES + 2))
                            + "cfg = config.load(name)\n",
                            "app.py": 'route("/v1/orders")\n',
                            "routes.yaml": "".join(f"orders{i}: v1\n" for i in range(edit_evidence.MAX_CANDIDATES + 2)) + "path: /v1/orders\n"})
        evidence = self.evidence(base, head, shown="config.py")
        self.assertIn(f"Possible caller other.py:{edit_evidence.MAX_CANDIDATES + 3}: cfg = config.load(name)", evidence)
        self.assertEqual(self.evidence(base, head, shown="app.py")[-1:], [f"Route config routes.yaml:{edit_evidence.MAX_CANDIDATES + 3}: path: /v1/orders"])

    def test_a_decorated_export_shows_its_export_line(self):
        base = self.commit({"app.ts": "export {};\n", "x.ts": "@Injectable()\nexport class OrderService {}\n"})
        head = self.commit({"app.ts": 'import { OrderService } from "./x";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target x.ts:2: export class OrderService {}"])

    def test_overloads_star_reexports_and_one_listing_per_group(self):
        base = self.commit({"lib.py": "from typing import overload\n@overload\ndef fetch(x: int) -> int: ...\n"
                            "def fetch(x):\n    if not x:\n        return\n    return x\n",
                            "app.py": "pass\n", "pkg/__init__.py": "from .helper import *\n",
                            "pkg/helper.py": "def helper(): pass\n"})
        head = self.commit({"lib.py": "from typing import overload\n@overload\ndef fetch(x: int) -> int: ...\n"
                            "def fetch(x):\n    return x\n", "app.py": "from pkg import helper\n"})
        self.assertEqual(self.guards(base, head), [("guard", "lib.py", "fetch")])
        self.assertEqual(self.evidence(base, head, "app.py"), [])
        blobs = self.blobs(base, head)
        with patch.object(blobs, "git", wraps=blobs.git) as git:
            blobs.entries(("pkg/helper.py", "pkg/missing.py"))
            blobs.parsed("pkg/helper.py")
            self.assertEqual(blobs.entries(("pkg/missing.py",)), {})
        self.assertEqual([call.args[1] for call in git.call_args_list], ["ls-tree", "cat-file"])

    # Follow-ups from the deployed review of #209.

    def test_many_removed_guards_stop_at_the_signal_cap_and_count_functions_once(self):
        size = 20 * edit_evidence.MAX_SIGNALS
        base = self.commit({"gen.py": "".join(f"def f{i}(x):\n    if not x:\n        return\n    return x\n\n\n"
                                              for i in range(size))})
        head = self.commit({"gen.py": "".join(f"def f{i}(x):\n    return x\n\n\n" for i in range(size))})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        with patch.object(edit_evidence, "function_counts", wraps=edit_evidence.function_counts) as counted, \
             patch.object(edit_evidence, "owner", wraps=edit_evidence.owner) as owned:
            found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(len(found), edit_evidence.MAX_SIGNALS)
        self.assertEqual(counted.call_count, 2)  # Once per side, not once per removed guard.
        self.assertLess(owned.call_count, 2 * edit_evidence.MAX_SIGNALS)  # Streamed: it stops at the cap.

    def test_fastify_routes_are_routes(self):
        base = self.commit({"server.js": "x;\n"})
        head = self.commit({"server.js": 'fastify.get("/orders", h);\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)),
                         [("route", "server.js", "/orders", "")])

    def test_an_import_added_to_another_function_is_new(self):
        base = self.commit({"lib.py": "def calculate(): pass\n",
                            "app.py": "def a():\n    from lib import calculate\n    return calculate()\n\n\n"
                                      "def b():\n    return 1\n"})
        head = self.commit({"app.py": "def a():\n    from lib import calculate\n    return calculate()\n\n\n"
                                      "def b():\n    from lib import calculate\n    return calculate()\n"})
        self.assertEqual(self.evidence(base, head), ["Import target lib.py:1: def calculate(): pass"])

    def test_a_deleted_file_is_not_in_the_prompt_and_gives_no_signals(self):
        base = self.commit({"web.py": 'app.get("/orders")\n', "keep.py": "x = 1\n", "routes.yaml": "path: /orders\n"})
        (self.repo/"web.py").unlink()
        head = self.commit({"keep.py": "x = 2\n"})
        files = local_change(self.repo, base, head).files
        prompt, anchors, omitted, _ = engine.pack(files, [])
        # The prompt leaves a deleted file out, so the model could neither see nor cite its route.
        self.assertEqual((omitted, "app.get" in prompt), (["web.py"], False))
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [])

    def test_client_helpers_and_commented_arguments_are_read_as_calls(self):
        base = self.commit({"web.ts": "export {};\n", "app.py": "pass\n", "x.ts": "export const a = 1;\n"})
        head = self.commit({"web.ts": 'post("/orders", body);\nwhatsapp.post("/messages");\n'
                                      'app.get(/* public */ "/users", h);\nconst x = require(/* keep */ "./x");\n',
                            "app.py": 'post("/orders")\n@get("/items")\ndef items(): pass\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual([signal for signal in found if signal[0] == "route"],
                         [("route", "app.py", "/items", ""), ("route", "web.ts", "/users", "")])
        self.assertIn(("import", "web.ts", "./x", ""), found)

    def test_overloaded_function_keeps_its_nearby_guard(self):
        body = "".join(f"    step{i}(x)\n" for i in range(4))
        base = self.commit({"lib.py": "from typing import overload\n@overload\ndef fetch(x: int) -> int: ...\n"
                            "def fetch(x):\n    if not x:\n        return\n" + body + "    if x < 0:\n        raise ValueError\n"})
        head = self.commit({"lib.py": "from typing import overload\n@overload\ndef fetch(x: int) -> int: ...\n"
                            "def fetch(x):\n" + body + "    if x < 0:\n        raise ValueError\n"})
        self.assertIn("Nearby guard lib.py:9: if x < 0:", self.evidence(base, head))

    def test_a_src_module_file_shadows_a_root_package(self):
        base = self.commit({"src/app.py": "pass\n", "src/utils.py": "def other(): pass\n",
                            "utils/__init__.py": "\n", "utils/money.py": "def charge(a): pass\n"})
        head = self.commit({"src/app.py": "from utils.money import charge\n"})
        self.assertEqual(self.evidence(base, head), [])

    # Follow-ups from the deployed review of #209 revision 1.

    def test_thousands_of_added_imports_are_matched_in_one_pass_with_the_deadline(self):
        size = 3000
        base = self.commit({"app.py": "pass\n"})
        head = self.commit({"app.py": "".join(f"import mod{i}\n" for i in range(size))})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        with patch.object(edit_evidence, "bisect_left", wraps=edit_evidence.bisect_left) as searched:
            found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(len(found), edit_evidence.MAX_SIGNALS)
        self.assertTrue(edit_evidence.MAX_SIGNALS <= searched.call_count <= size)  # At most one per statement.
        # Only this module's clock: the deadline passes after the third reading, inside the import pass.
        readings = []

        def clock():
            readings.append(1)
            return 0 if len(readings) <= 3 else 10**9
        with patch.object(edit_evidence, "time", Mock(monotonic=clock)), \
             patch.object(edit_evidence, "bisect_left", wraps=edit_evidence.bisect_left) as searched:
            self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head), deadline=1), [])
        self.assertTrue(0 < searched.call_count < size, searched.call_count)

    def test_receivers_bound_to_an_app_or_router_are_routers(self):
        base = self.commit({"web.js": "x;\n", "app.py": "pass\n"})
        head = self.commit({"web.js": 'const api = express.Router();\nconst http = axios.create();\n'
                                      'api.get("/orders", h);\nhttp.get("/users");\n',
                            "app.py": 'api = Blueprint("api", __name__)\napi.add_url_rule("/items", view_func=v)\n'
                                      'client = Client()\nclient.get("/tmp/x")\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual([signal for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))
                          if signal[0] == "route"],
                         [("route", "app.py", "/items", ""), ("route", "web.js", "/orders", "")])

    def test_a_require_added_to_another_function_is_new(self):
        base = self.commit({"config.js": "export const a = 1;\n",
                            "app.js": 'function a() {\n  const c = require("./config");\n}\nfunction b() {\n}\n'})
        head = self.commit({"app.js": 'function a() {\n  const c = require("./config");\n}\n'
                                      'function b() {\n  const c = require("./config");\n}\n'})
        self.assertEqual(self.evidence(base, head), ["Import target config.js:1: export const a = 1;"])

    def test_a_keyword_binding_in_the_package_makes_the_submodule_ambiguous(self):
        base = self.commit({"app.py": "pass\n", "pkg/__init__.py": "globals().update(helper=legacy)\n",
                            "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"app.py": "from pkg import helper\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_a_base_that_is_not_the_preimage_gives_no_evidence_and_anonymous_scopes_are_stable(self):
        base = self.commit({"lib.py": "def fetch(x):\n    if not x:\n        return\n    return x\n"})
        head = self.commit({"lib.py": "def fetch(x):\n    return x\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [("guard", "lib.py", "fetch", "")])
        moved = self.commit({"lib.py": "# a line added above\ndef fetch(x):\n    if not x:\n        return\n    return x\n"})
        # The patch is base..head, but the base read is a later tip: its line numbers point elsewhere.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(moved, head)), [])
        crlf = self.commit({"win.py": "def fetch(x):\r\n    if not x:\r\n        return\r\n    return x\r\n"})
        later = self.commit({"win.py": "def fetch(x):\r\n    return x\r\n"})
        files = [f for f in local_change(self.repo, crlf, later).files if f.path == "win.py"]
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(crlf, later)), [("guard", "win.py", "fetch", "")])
        base = self.commit({"db.js": "export const db = 1;\n", "t.js": 'describe("a", () => {\n  const db = require("./db");\n});\n'})
        head = self.commit({"t.js": 'const top = 1;\ndescribe("a", () => {\n  const db = require("./db"); // same\n});\n'})
        self.assertEqual(self.evidence(base, head), [])

    # Adversarial cases on the trickiest paths.

    def test_a_renamed_file_reads_its_base_under_the_old_name(self):
        base = self.commit({"lib.py": "def fetch(x):\n    if not x:\n        return\n    return x\n" + "pass\n" * 10})
        self.git("mv", "lib.py", "core.py")
        (self.repo/"core.py").write_text("def fetch(x):\n    return x\n" + "pass\n" * 10)
        head = self.commit({})
        # A forge reports the rename with its old name; build that file from Git's rename diff.
        diff = self.git("diff", "-M", base, head)
        patch_text = diff[diff.index("@@"):] + "\n"
        files = [source.File("core.py", patch_text, "renamed", previous="lib.py")]
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [("guard", "core.py", "fetch", "")])

    def test_mixed_languages_in_one_change(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n", "web.ts": "export {};\n",
                            "x.ts": "export const a = 1;\n", "main.go": "package m\n", "app.rb": "x = 1\n",
                            "Gemfile": "gem 'x'\n"})
        head = self.commit({"app.py": "from lib import calc\n", "web.ts": 'import { a } from "./x";\n',
                            "main.go": 'package m\n\nfunc f() { r.Get("/orders", h) }\n',
                            "app.rb": 'get "/orders" do\nend\nrequire_relative "./lib"\n', "Gemfile": "gem 'y'\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(sorted(edit_evidence.signals(files, anchors, self.blobs(base, head))),
                         [("import", "app.py", "lib", "calc"), ("import", "web.ts", "./x", "a"),
                          ("route", "main.go", "/orders", "")])

    def test_a_base_that_does_not_parse_gives_no_evidence_for_its_file(self):
        base = self.commit({"app.py": "def broken(:\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n"})
        self.assertEqual(self.evidence(base, head), [])

    def test_a_huge_generated_typescript_hunk_is_capped(self):
        size = 4000
        base = self.commit({"index.ts": "export {};\n", **{f"m{i}.ts": f"export const v{i} = {i};\n" for i in range(20)}})
        head = self.commit({"index.ts": "".join(f'import {{ v{i} }} from "./m{i % 20}";\n' for i in range(size))})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(len(found), edit_evidence.MAX_SIGNALS)
        # Each of the first signals resolves; the excerpts stop at their own cap.
        self.assertEqual(self.evidence(base, head),
                         [f"Import target m{i}.ts:1: export const v{i} = {i};" for i in range(edit_evidence.MAX_PACKETS)])

    def test_a_python_file_holding_a_nul_byte_gives_no_evidence(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        (self.repo/"app.py").write_bytes(b"from lib import calc\nx = '\x00'\n")
        head = self.commit({})
        self.assertEqual(self.evidence(base, head), [])

    # Round 1 of the owner-requested review of revision 2.

    def test_a_missing_base_or_shown_lines_that_do_not_match_the_head_give_no_evidence(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.git("rm", "-q", "app.py")
        empty = self.commit({"other.py": "pass\n"})
        # app.py is modified, but the base read lacks it: that base is not the patch's preimage.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(empty, head)), [])
        moved = self.commit({"app.py": "from lib import calc\nx = 1\n"})
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, moved)),
                         [("import", "app.py", "lib", "calc")])  # The shown line still matches: only those are checked.
        # The shown line number still holds an import of calc, but not the line the prompt shows.
        changed = self.commit({"app.py": "from lib import calc as c\nx = 1\n"})
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, changed)), [])

    def test_names_of_a_long_import_on_lines_the_prompt_does_not_show_are_not_used(self):
        names = [f"n{i}" for i in range(12)]
        body = "".join(f"  {name},\n" for name in names)
        base = self.commit({"old.ts": "", "new.ts": "".join(f"export const {name} = 1;\n" for name in names),
                            "app.ts": "import {\n" + body + '} from "./old";\n'})
        head = self.commit({"app.ts": "import {\n" + body + '} from "./new";\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        # Every name is new from ./new, but the hunk shows only the three beside the changed line.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)),
                         [("import", "app.ts", "./new", name) for name in names[-3:]])

    def test_a_name_added_deep_in_a_long_import_is_looked_up(self):
        names = [f"n{i}" for i in range(12)]
        base = self.commit({"lib.py": "".join(f"def {name}(): pass\n" for name in names + ["extra"]),
                            "lib.ts": "".join(f"export const {name} = 1;\n" for name in names + ["extra"]),
                            "app.py": "from lib import (\n" + "".join(f"    {name},\n" for name in names) + ")\n",
                            "app.ts": "import {\n" + "".join(f"  {name},\n" for name in names) + '} from "./lib";\n'})
        # The module's own line is unchanged and beyond the hunk's context: above the name in Python, below it in TypeScript.
        head = self.commit({"app.py": "from lib import (\n" + "".join(f"    {name},\n" for name in names) + "    extra,\n)\n",
                            "app.ts": "import {\n  extra,\n" + "".join(f"  {name},\n" for name in names) + '} from "./lib";\n'})
        self.assertEqual(self.evidence(base, head), ["Import target lib.py:13: def extra(): pass",
                                                     "Import target lib.ts:13: export const extra = 1;"])

    def test_one_import_statement_gives_at_most_three_names(self):
        base = self.commit({"app.py": "pass\n"})
        head = self.commit({"app.py": "from lib import a, b, c, d, e\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)),
                         [("import", "app.py", "lib", name) for name in "abc"])

    def test_route_and_guard_in_a_hunk_the_prompt_does_not_show_give_nothing(self):
        middle = "".join(f"x{i} = {i}\n" for i in range(20))
        base = self.commit({"app.py": "def f(x):\n    if not x:\n        return\n    return x\n" + middle + "pass\n"})
        head = self.commit({"app.py": "def f(x):\n    return x\n" + middle + 'route("/orders")\n'})
        files = local_change(self.repo, base, head).files
        parsed = edit_evidence.hunks(files[0])
        for part in (parsed[:1], parsed[1:]):  # A file shown in part: neither hunk starts a lookup.
            self.assertEqual(edit_evidence.signals(files, {"app.py": engine.DiffAnchors(part)}, self.blobs(base, head)), [])
        self.assertEqual(edit_evidence.signals(files, {"app.py": engine.DiffAnchors(parsed)}, self.blobs(base, head)),
                         [("guard", "app.py", "f", ""), ("route", "app.py", "/orders", "")])

    def test_index_callers_outside_the_path_scope_are_not_read_and_signals_skip_unselected_files(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "cfg = config.load(name)\n", "x.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n", "x.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])

        def lookup(cache, revision, terms, *, kinds):
            return [("other.py", 1, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            scoped = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors,
                                          allowed={"config.py", "lib.py"})
            unscoped = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)
        self.assertIn("Possible caller other.py:1: cfg = config.load(name)", unscoped)
        self.assertNotIn("other.py", str(scoped))
        self.assertNotIn("lib.py", str(scoped))  # x.py is outside the scope: its import is not read.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head), allowed={"config.py"}),
                         [("guard", "config.py", "load", "")])

    def test_a_method_guard_keeps_its_nearby_guard(self):
        body = "".join(f"        step{i}(x)\n" for i in range(4))
        base = self.commit({"svc.py": "class S:\n    def run(self, x):\n        if not x:\n            return\n" + body
                            + "        if x < 0:\n            raise ValueError\n"})
        head = self.commit({"svc.py": "class S:\n    def run(self, x):\n" + body
                            + "        if x < 0:\n            raise ValueError\n"})
        self.assertIn("Nearby guard svc.py:7: if x < 0:", self.evidence(base, head))

    def test_a_bare_call_of_a_name_the_file_binds_otherwise_is_not_a_caller(self):
        def calls(text, source="config.py"):
            return edit_evidence.call_lines(edit_evidence.parse("x.py", text), "load", source)
        self.assertEqual(calls("from json import load\nload(f)\n"), set())
        self.assertEqual(calls("import load\nload(f)\n"), set())
        self.assertEqual(calls("def load(): pass\nload()\n"), set())
        self.assertEqual(calls("from config import load\nload(f)\n"), {2})
        self.assertEqual(calls("from json import load\nconfig.load(f)\n"), {2})
        self.assertEqual(edit_evidence.call_lines(edit_evidence.parse("config.py", "def load(): pass\nload()\n"),
                                                  "load", "config.py"), {2})

    def test_method_decorator_routes_go_clients_and_test_clients(self):
        def routes(path, text):
            return edit_evidence.routes(edit_evidence.parse(path, text))
        self.assertEqual(routes("c.ts", '@Controller()\nclass C {\n  @Get("/users")\n  list() {}\n}\n'), [(3, "/users")])
        self.assertEqual(routes("m.go", 'package m\n\nfunc f() { http.Get("/x"); client.Get("/y") }\n'), [])
        self.assertEqual(routes("t.py", 'class T:\n    def test(self):\n        self.app.get("/users")\n'), [])
        # An app made inside a factory is an app there; the module-level api is unbound and not named like one.
        self.assertEqual(routes("a.py", 'def make():\n    api = Flask(__name__)\n    api.get("/x")\napi.get("/y")\n'), [(3, "/x")])

    def test_a_git_failure_inside_selection_gives_no_evidence_and_no_error(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        with patch.object(edit_evidence, "run", side_effect=edit_evidence.ReviewError("git cat-file exited 128")):
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors), [])
        with patch.object(edit_evidence, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors), [])

    def test_many_guard_removing_hunks_walk_each_scope_once(self):
        size = 60
        middle = "".join(f"    y{i} = {i}\n" for i in range(8))
        base = self.commit({"gen.py": "".join(f"def f{i}(x):\n    if not x:\n        return\n{middle}    return x\n\n\n"
                                              for i in range(size))})
        head = self.commit({"gen.py": "".join(f"def f{i}(x):\n{middle}    return x\n\n\n" for i in range(size))})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        with patch.object(edit_evidence, "find_scope", wraps=edit_evidence.find_scope) as found, \
             patch.object(edit_evidence, "MAX_SIGNALS", 10**6):
            edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(found.call_count, 2 * size)  # Each function once in the head and once in the base.

    # Round 2 of the owner-requested review of revision 2.

    def test_bare_and_dotted_calls_follow_python_scopes(self):
        def calls(text, source="config.py", path="x.py", name="load"):
            return edit_evidence.call_lines(edit_evidence.parse(path, text), name, source)
        self.assertEqual(calls("def run(items, load):\n    load(items)\n"), set())  # A parameter.
        self.assertEqual(calls("load = make()\nload(1)\n"), set())  # A module assignment.
        self.assertEqual(calls("def f():\n    load = make()\n    load(1)\nload(2)\n"), {4})  # A local only there.
        self.assertEqual(calls("open(path)\n", source="storage.py", name="open"), set())  # The builtin.
        self.assertEqual(calls("from storage import open\nopen(path)\n", source="storage.py", name="open"), {2})
        self.assertEqual(calls("from .config import load\nload(1)\n", source="app/config.py", path="worker/tasks.py"), set())
        self.assertEqual(calls("from .config import load\nload(1)\n", source="app/config.py", path="app/tasks.py"), {2})
        self.assertEqual(calls("from . import load\nload(1)\n", source="pkg/__init__.py", path="pkg/use.py"), {2})
        self.assertEqual(calls("from .store import save\nclass Form:\n    def save(self): pass\nsave(r)\n",
                               source="pkg/store.py", path="pkg/use.py", name="save"), {4})
        self.assertEqual(calls("import json\njson.loads(s)\n", source="utils/json.py", name="loads"), set())
        self.assertEqual(calls("from utils import json\njson.loads(s)\n", source="utils/json.py", name="loads"), {2})
        self.assertEqual(calls("class C:\n    def f(self):\n        self.config.load()\n"), set())
        self.assertEqual(calls("cfg = config.load(name)\n"), {1})  # Unbound, as before.

    def test_route_receivers_follow_their_bindings(self):
        def routes(path, text):
            return edit_evidence.routes(edit_evidence.parse(path, text))
        self.assertEqual(routes("a.py", 'def create_app():\n    api = Flask(__name__)\n    api.add_url_rule("/x", view_func=v)\n'),
                         [(3, "/x")])
        self.assertEqual(routes("a.py", 'routes = {}\nroutes.get("/orders")\nserver = httpx.Client()\nserver.get("/status")\n'), [])
        # A parameter is judged by its name: register_routes(app) registers on an app.
        self.assertEqual(routes("t.py", 'def register(app):\n    app.get("/orders")\n'), [(2, "/orders")])
        self.assertEqual(routes("f.py", 'app = FastAPI()\nrouter = APIRouter()\n@router.get("/a")\ndef a(): pass\n'
                                        'app.post("/b")\nweb = create_app()\nweb.get("/c")\nfrom .main import api\napi.get("/d")\n'),
                         [(3, "/a"), (5, "/b"), (7, "/c")])
        self.assertEqual(routes("s.js", 'const server = Fastify();\nserver.get("/e", h);\n'
                                        'function t() { const app = supertest(server); app.get("/f"); }\n'), [(2, "/e")])
        self.assertEqual(routes("a.js", 'const server = axios.create();\nserver.get("/status");\n'), [])
        self.assertEqual(routes("b.js", 'const app = express();\napp.get("/users", h);\n'), [(2, "/users")])

    def test_type_aliases_tuple_targets_and_aliased_exports_define_names(self):
        define = lambda path, text, name: edit_evidence.defining_line(edit_evidence.parse(path, text), name)
        self.assertEqual(define("t.py", "import x\ntype UserId = int\n", "UserId"), 2)
        self.assertEqual(define("c.py", "load, dump = make_codec()\n", "dump"), 1)
        self.assertEqual(define("i.ts", "function impl() {}\nexport { impl as default };\n", "default"), 2)
        self.assertEqual(define("i.ts", 'export { default } from "./impl";\n', "default"), 1)
        self.assertEqual(define("i.ts", "function impl() {}\nexport { impl as save };\n", "save"), 2)
        self.assertIsNone(define("i.ts", "function save() {}\nexport { save as persist };\n", "save"))

    def test_two_guard_hunks_in_one_function_walk_its_scope_once(self):
        body = "".join(f"    y{i} = {i}\n" for i in range(10))
        base = self.commit({"gen.py": "def f(x):\n    if not x:\n        return\n" + body + "    if x < 0:\n        return\n    return x\n"})
        head = self.commit({"gen.py": "def f(x):\n" + body + "    return x\n"})
        files = local_change(self.repo, base, head).files
        self.assertEqual(len(edit_evidence.hunks(files[0])), 2)
        _, anchors, _, _ = engine.pack(files, [])
        with patch.object(edit_evidence, "find_scope", wraps=edit_evidence.find_scope) as found:
            edit_evidence.signals(files, anchors, self.blobs(base, head))
        self.assertEqual(found.call_count, 2)  # Once in the head and once in the base, for both hunks.

    def test_route_config_outside_the_path_scope_is_not_read(self):
        base = self.commit({"app.py": 'route("/previous")\n', "routes.yaml": "path: /orders\n"})
        head = self.commit({"app.py": 'route("/orders")\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])

        def lookup(cache, revision, terms, *, kinds):
            return [("routes.yaml", 1, "text")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors),
                             ["Route config routes.yaml:1: path: /orders"])
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors,
                                                  allowed={"app.py"}), [])

    def test_a_base_checkout_without_the_base_is_asked_once(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(other)]))
        subprocess.check_call(["git", "-C", str(other), "init", "-q"])
        base = self.commit({"a.py": "pass\n", "b.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"a.py": "from lib import calc\n", "b.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        blobs = edit_evidence.Blobs(self.repo, base, head, base_checkout=other)
        with patch.object(blobs, "git", wraps=blobs.git) as git:
            found = edit_evidence.signals(files, anchors, blobs)
        self.assertEqual(found, [("import", "a.py", "lib", "calc"), ("import", "b.py", "lib", "calc")])
        self.assertEqual(sum(1 for call in git.call_args_list if call.args[0] == other), 1)

    # Round 3 of the owner-requested review of revision 2.

    def test_a_typescript_file_that_does_not_parse_gives_no_evidence(self):
        base = self.commit({"app.ts": "export {};\n", "x.ts": "export const a = 1;\n"})
        head = self.commit({"app.ts": 'import { a } from "./x";\nfunction (\n'})
        self.assertIsNone(edit_evidence.parse("app.ts", 'import { a } from "./x";\nfunction (\n'))
        self.assertEqual(self.evidence(base, head), [])

    def test_loop_with_except_walrus_and_comprehension_names_are_not_callers(self):
        def calls(text, source="config.py", name="load"):
            return edit_evidence.call_lines(edit_evidence.parse("x.py", text), name, source)
        self.assertEqual(calls("for load in loaders:\n    load(x)\n"), set())
        self.assertEqual(calls("with opener() as load:\n    load(x)\n"), set())
        self.assertEqual(calls("try:\n    pass\nexcept E as load:\n    load(x)\n"), set())
        self.assertEqual(calls("if (load := make()):\n    load(x)\n"), set())
        self.assertEqual(calls("[load() for load in loaders]\n"), set())
        self.assertEqual(calls("[plugin.load() for plugin in plugins]\n", source="plugin.py"), set())
        self.assertEqual(calls("[load(x) for x in xs]\n"), {1})  # Only x is the comprehension's own.

    def test_an_import_counts_only_for_its_own_name_and_module(self):
        def calls(text, source, name, path="pkg/use.py"):
            return edit_evidence.call_lines(edit_evidence.parse(path, text), name, source)
        # An object named like its module is not the module: logger.warning() is a method call.
        self.assertEqual(calls("from .logger import logger\nlogger.warning(x)\n", "pkg/logger.py", "warning"), set())
        self.assertEqual(calls("from pkg import logger\nlogger.warning(x)\n", "pkg/logger.py", "warning"), {2})
        # reload imported as load is not load.
        self.assertEqual(calls("from pkg.config import reload as load\nload()\n", "pkg/config.py", "load"), set())
        self.assertEqual(calls("from pkg.config import load\nload()\n", "pkg/config.py", "load"), {2})

    def test_a_guard_the_patch_added_is_not_a_nearby_guard(self):
        middle = "".join(f"    y{i} = {i}\n" for i in range(8))
        base = self.commit({"app.py": "def f(x):\n    if not x:\n        return\n" + middle + "    return x\n"})
        head = self.commit({"app.py": "def f(x):\n" + middle + "    if x is None:\n        return\n    return x\n"})
        files = local_change(self.repo, base, head).files
        parsed = edit_evidence.hunks(files[0])
        self.assertEqual(len(parsed), 2)  # The new guard is in the second hunk, which the prompt shows as well.
        whole = {"app.py": engine.DiffAnchors(parsed)}
        self.assertEqual(edit_evidence.signals(files, whole, self.blobs(base, head)), [("guard", "app.py", "f", "")])

    def test_a_base_no_checkout_has_is_asked_once(self):
        base = self.commit({"a.py": "pass\n", "b.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"a.py": "from lib import calc\n", "b.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        blobs = edit_evidence.Blobs(self.repo, "0" * 40, head)
        with patch.object(blobs, "git", wraps=blobs.git) as git, \
                patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed:
            self.assertEqual(edit_evidence.signals(files, anchors, blobs), [])
        self.assertEqual(sum(1 for call in git.call_args_list if "0" * 40 in call.args), 1)
        parsed.assert_not_called()  # Without its base, a changed file's head is not read either.

    def test_git_reads_during_signals_keep_to_their_share_of_the_budget(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        seen = []
        real = edit_evidence.signals

        def spy(files, anchors, blobs, deadline=None, allowed=None, removed_from=None):
            seen.append((blobs.deadline, deadline))
            return real(files, anchors, blobs, deadline, allowed, removed_from)
        with patch.object(edit_evidence, "signals", side_effect=spy):
            edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0][1])
        self.assertEqual(seen[0][0], seen[0][1])  # Git reads keep to the signals' share as well.

    def test_a_class_with_thousands_of_statements_is_walked_in_linear_time(self):
        size = 4000
        text = "class Table:\n" + "".join(f"    c{i} = {i}\n" for i in range(size)) + "load(x)\n"
        parsed = edit_evidence.parse("big.py", text)
        with patch.object(edit_evidence.ast, "iter_child_nodes", wraps=edit_evidence.ast.iter_child_nodes) as children:
            self.assertEqual(edit_evidence.call_lines(parsed, "load", "config.py"), {size + 2})
        self.assertLess(children.call_count, 10 * size)

    def test_a_changed_caller_outside_the_path_scope_is_not_shown(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "pass\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n",
                            "other.py": "cfg = config.load(name)\n"})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        _, anchors, _, _ = engine.pack([f for f in files if f.path == "config.py"], [])
        args = (self.repo, base, head, self.repo/"cache", files, anchors)
        self.assertIn("Possible caller other.py:1: cfg = config.load(name)", edit_evidence.select(*args, overlay=overlay))
        self.assertEqual(edit_evidence.select(*args, overlay=overlay, allowed={"config.py"}), [])

    # Round 4 of the owner-requested review of revision 2 (fixed after the fourth run).

    def test_scopes_matches_comprehension_iterables_and_star_imports(self):
        def calls(text, source="config.py", path="x.py", name="load"):
            return edit_evidence.call_lines(edit_evidence.parse(path, text), name, source)
        self.assertEqual(calls("from app.config import load\nload()\n", source="backend/app/config.py"), {2})
        self.assertEqual(calls("from app import config\nconfig.load()\n", source="backend/app/config.py"), {2})
        self.assertEqual(calls("[x for load in load()]\n"), {1})  # The first iterable runs outside.
        self.assertEqual(calls("match msg:\n    case {'fn': load}:\n        load()\n"), set())
        self.assertEqual(calls("from json import *\nload(f)\n"), set())
        self.assertEqual(calls("from config import *\nload(f)\n"), {2})
        source = "def load(): pass\ndef reload():\n    def load(p): pass\n    load(1)\nload()\n"
        self.assertEqual(edit_evidence.call_lines(edit_evidence.parse("config.py", source), "load", "config.py"), {5})

    def test_a_javascript_parameter_shadows_an_outer_router(self):
        text = ('const api = express.Router();\napi.get("/a", h);\n'
                'async function load(api) { return api.get("/orders"); }\n')
        self.assertEqual(edit_evidence.routes(edit_evidence.parse("r.js", text)), [(2, "/a")])

    def test_a_name_bound_twice_at_module_level_has_no_defining_line(self):
        define = lambda text, name="charge": edit_evidence.defining_line(edit_evidence.parse("b.py", text), name)
        self.assertIsNone(define("def charge(): pass\nfrom .v2 import charge\n"))
        self.assertIsNone(define("def charge(): pass\ncharge = wrap(charge)\n"))
        self.assertEqual(define("from typing import overload\n@overload\ndef charge(x: int): ...\ndef charge(x): pass\n"), 4)

    def test_a_caller_added_in_a_hidden_hunk_of_a_shown_file_is_not_used(self):
        middle = "".join(f"x{i} = {i}\n" for i in range(20))
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "other.py": "a = 1\n" + middle + "pass\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n",
                            "other.py": "a = 2\n" + middle + "cfg = config.load(name)\n"})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        other = [f for f in files if f.path == "other.py"][0]
        anchors = {"config.py": engine.render_sections(files)["config.py"][1],
                   "other.py": engine.DiffAnchors(edit_evidence.hunks(other)[:1])}
        evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors, overlay=overlay)
        self.assertNotIn("other.py", str(evidence))

        def lookup(cache, revision, terms, *, kinds):  # The index knows that line as well.
            return [("other.py", 22, "reference")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors, overlay=overlay)
        self.assertNotIn("other.py", str(evidence))

    def test_route_candidates_outside_the_path_scope_take_no_slot(self):
        base = self.commit({"app.py": 'route("/previous")\n', "routes.yaml": "path: /orders\n",
                            **{f"web{i}.yaml": "x: 1\n" for i in range(edit_evidence.MAX_CANDIDATES + 2)}})
        head = self.commit({"app.py": 'route("/orders")\n', **{f"web{i}.yaml": "x: /orders\n" for i in range(edit_evidence.MAX_CANDIDATES + 2)}})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        _, anchors, _, _ = engine.pack([f for f in files if f.path == "app.py"], [])

        def lookup(cache, revision, terms, *, kinds):
            return [("routes.yaml", 1, "text")]
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors,
                                            overlay=overlay, allowed={"app.py", "routes.yaml"})
        self.assertEqual(evidence, ["Route config routes.yaml:1: path: /orders"])

    def test_a_python_caller_lookup_does_not_read_other_languages(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "web.ts": "x;\n"})
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n", "web.ts": "load(path);\n"})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        _, anchors, _, _ = engine.pack([f for f in files if f.path == "config.py"], [])
        with patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed:
            edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors, overlay=overlay)
        self.assertNotIn("web.ts", [call.args[0] for call in parsed.call_args_list])

    # Revision 3: an independent review of the whole change, and of the round-4 fixes no run had checked.

    def test_javascript_scopes_are_carried_down_one_walk(self):
        depth, count = 40, 300
        text = ("".join(f"function f{i}() {{\n" for i in range(depth)) + "const r = express.Router();\n"
                + 'const c = require("./a");\nr.get("/a", h);\n' * count + "}\n" * depth)
        parsed = edit_evidence.parse("deep.js", text)
        with patch.object(edit_evidence.Parsed, "node_text", autospec=True,
                          side_effect=edit_evidence.Parsed.node_text) as texts:
            found = edit_evidence.imports(parsed)
            routes = edit_evidence.routes(parsed)
        self.assertEqual((len(found), len(routes)), (count, count))
        self.assertEqual(found[0][4], tuple(f"f{i}" for i in range(depth)))
        # Each enclosing function is named once for the file, not once for every import inside it.
        self.assertLess(texts.call_count, depth * count // 2)

    def test_a_javascript_file_nested_too_deeply_gives_no_evidence(self):
        def nested(depth):
            return "{\n" * depth + 'const c = require("./lib");\napp.get("/orders", h);\n' + "}\n" * depth
        base = self.commit({"deep.js": "x;\n", "fine.js": "x;\n", "lib.js": "export const a = 1;\n"})
        head = self.commit({"deep.js": nested(edit_evidence.MAX_NESTING), "fine.js": nested(edit_evidence.MAX_NESTING - 1)})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        # Walking up from a node costs its depth squared in tree-sitter: a file nested this deep is not read.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)),
                         [("import", "fine.js", "./lib", ""), ("route", "fine.js", "/orders", "")])
        self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors),
                         ["Import target lib.js:1: export const a = 1;"])

    def test_a_name_bound_many_times_is_judged_once_for_all_its_calls(self):
        size = 300
        parsed = edit_evidence.parse("web.py", "app = make()\n" * size + 'app.get("/a")\n' * size)
        with patch.object(edit_evidence, "dotted_tail", wraps=edit_evidence.dotted_tail) as tails:
            self.assertEqual(len(edit_evidence.routes(parsed)), size)
        self.assertLess(tails.call_count, 10 * size)  # Not every binding for every route call.
        parsed = edit_evidence.parse("x.py", "from config import load\nimport config\n" * size
                                     + "load()\nconfig.load()\n" * size)
        with patch.object(edit_evidence, "imported_module", wraps=edit_evidence.imported_module) as modules:
            self.assertEqual(len(edit_evidence.call_lines(parsed, "load", "config.py")), 2 * size)
        self.assertLessEqual(modules.call_count, 4 * size)  # Each import once, not every import for every call.

        class Body(list):
            scans = 0

            def __contains__(self, item):
                Body.scans += 1
                return super().__contains__(item)
        # In the source itself: the module body is not searched again for every call of its function.
        parsed = edit_evidence.parse("config.py", "x = 1\n" * size + "def load(): pass\n" + "load()\n" * size)
        parsed.tree.body = Body(parsed.tree.body)
        self.assertEqual(len(edit_evidence.call_lines(parsed, "load", "config.py")), size)
        self.assertLess(Body.scans, 10)

    def test_each_function_judges_its_own_binding_of_a_receiver(self):
        size = 200
        text = "".join(f"def f{i}():\n    r = {'APIRouter' if i % 2 == 0 else 'Client'}()\n    r.get(\"/a{i}\")\n"
                       for i in range(size))
        # One verdict per binding list must not be found again under the id of a list a finished scope freed.
        self.assertEqual(edit_evidence.routes(edit_evidence.parse("web.py", text)),
                         [(3 * i + 3, f"/a{i}") for i in range(0, size, 2)])

    def test_star_imports_anywhere_and_mapping_captures_shadow_a_call(self):
        def calls(text):
            return edit_evidence.call_lines(edit_evidence.parse("x.py", text), "load", "config.py")
        # A star import in a try or an if is at module level too, and can bind the name or the module's.
        self.assertEqual(calls("try:\n    from compat import *\nexcept ImportError:\n    pass\nload(f)\n"), set())
        self.assertEqual(calls("if FAST:\n    from compat import *\nconfig.load(f)\n"), set())
        self.assertEqual(calls("from compat import *\nconfig.load(f)\n"), set())
        self.assertEqual(calls("try:\n    from config import *\nexcept ImportError:\n    pass\nload(f)\nconfig.load(f)\n"), {5, 6})
        self.assertEqual(calls("match msg:\n    case {'fn': f, **load}:\n        load()\n"), set())

    def test_javascript_arrow_and_loop_names_shadow_an_outer_binding(self):
        def route(text, path="r.ts"):
            return edit_evidence.routes(edit_evidence.parse(path, text))
        outer = "const api = express.Router();\n"
        self.assertEqual(route(outer + 'api.get("/a", h);\n'), [(2, "/a")])
        self.assertEqual(route(outer + 'clients.forEach(api => api.get("/health"));\n'), [])
        self.assertEqual(route(outer + 'clients.forEach(api => { api.get("/health"); });\n'), [])
        self.assertEqual(route(outer + 'clients.forEach((api) => api.get("/health"));\n'), [])
        self.assertEqual(route(outer + 'for (const api of clients) api.get("/health");\n'), [])
        self.assertEqual(route(outer + 'try { run(); } catch (api) { api.get("/health"); }\n'), [])
        # A function type's parameter binds nothing; a real parameter is judged by its own name.
        self.assertEqual(route(outer + 'type Handler = (api: Client) => void;\napi.get("/orders", h);\n'), [(3, "/orders")])
        self.assertEqual(route('const app = axios.create();\nexport default app => app.get("/orders", h);\n', "r.js"),
                         [(2, "/orders")])

    def test_a_top_level_module_under_src_is_called_by_its_bare_name(self):
        def calls(text, source, path="src/other.py"):
            return edit_evidence.call_lines(edit_evidence.parse(path, text), "load", source)
        # from config import load resolves to src/config.py as an import target, so it is a caller too.
        self.assertEqual(calls("from config import load\nload()\n", "src/config.py"), {2})
        self.assertEqual(calls("import config\nconfig.load()\n", "src/config.py"), {2})
        self.assertEqual(calls("from config import load\nload()\n", "lib/config.py"), set())
        # One name can root two chains: each chain is judged on its own.
        self.assertEqual(calls("import pkg.config\nimport pkg.other.config\npkg.config.load()\npkg.other.config.load()\n",
                               "pkg/config.py"), {3})

    def test_nothing_is_read_from_the_trees_once_the_parses_used_the_share(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        readings = []

        def clock():  # The deadline passes after the first reading: while the file's two sides are parsed.
            readings.append(1)
            return 0 if len(readings) <= 1 else 10**9
        with patch.object(edit_evidence, "time", Mock(monotonic=clock)), \
             patch.object(edit_evidence, "imports", wraps=edit_evidence.imports) as read:
            self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head), deadline=1), [])
        self.assertEqual((len(readings), read.call_count), (2, 0))

    def test_no_parse_starts_after_the_deadline(self):
        head = self.commit({"lib.py": "def calc(): pass\n"})
        blobs = edit_evidence.Blobs(self.repo, head, head)
        self.assertEqual(blobs.read("lib.py"), (True, "def calc(): pass\n"))  # Read and kept: no git call below.
        blobs.deadline = edit_evidence.time.monotonic() - 1
        with patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed, self.assertRaises(TimeoutError):
            blobs.parsed("lib.py")
        parsed.assert_not_called()

    def test_changed_lines_of_a_left_out_file_are_scanned_with_one_pattern_and_the_deadline(self):
        size = 5000
        base = self.commit({"app.py": 'route("/previous")\n', "big.yaml": "x: 1\n"})
        head = self.commit({"app.py": 'route("/orders")\n',
                            "big.yaml": "".join(f"key{i}: /other{i}\n" for i in range(size))})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        _, anchors, _, _ = engine.pack([f for f in files if f.path == "app.py"], [])
        args = (self.repo, base, head, self.repo/"cache", files, anchors)
        with patch.object(edit_evidence, "reference_pattern", wraps=edit_evidence.reference_pattern) as compiled:
            self.assertEqual(edit_evidence.select(*args, overlay=overlay), [])
        self.assertLess(compiled.call_count, 10)  # Per route, not per changed line.
        searched = []

        class Pattern:
            def search(self, text):
                searched.append(text)

        real = edit_evidence.time.monotonic
        clock = Mock(monotonic=lambda: 10**9 if len(searched) >= 100 else real())
        with patch.object(edit_evidence, "reference_pattern", return_value=Pattern()), \
             patch.object(edit_evidence, "time", clock):
            self.assertEqual(edit_evidence.select(*args, overlay=overlay), [])
        self.assertEqual(len(searched), 100)  # The deadline passed at the hundredth line: the scan stops there.

    def test_one_signal_checks_at_most_its_cap_of_candidates(self):
        count = 3 * edit_evidence.MAX_CANDIDATES
        base = self.commit({"app.py": 'route("/previous")\n', **{f"c{i:02}.yaml": "x: 1\n" for i in range(count)}})
        head = self.commit({"app.py": 'route("/orders")\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])

        def lookup(cache, revision, terms, *, kinds):  # Stale offsets: none of these lines names the route.
            return [(f"c{i:02}.yaml", 1, "text") for i in range(count)] if revision == head and "orders" in terms else []
        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup), \
             patch.object(edit_evidence.Blobs, "read", autospec=True, side_effect=edit_evidence.Blobs.read) as read:
            self.assertEqual(edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors), [])
        self.assertEqual(read.call_count, edit_evidence.MAX_CANDIDATES)

    def test_an_import_above_the_repository_root_does_not_stop_the_other_lookups(self):
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from ..x.y import z\nfrom lib import calc\n"})
        self.assertEqual(edit_evidence.import_paths("app.py", "..x.y", "z"), [])
        self.assertEqual(self.evidence(base, head), ["Import target lib.py:1: def calc(): pass"])

    def test_a_side_no_checkout_could_list_fails_and_is_never_read_as_absent(self):
        base = self.commit({"app.py": "pass\n"})
        blobs = self.blobs(base, base)
        with patch.object(edit_evidence, "run", side_effect=edit_evidence.ReviewError("git failed")) as ran:
            for path in ("app.py", "lib.py"):
                with self.assertRaises(edit_evidence.ReviewError):
                    blobs.entries((path,))
        self.assertEqual(ran.call_count, 1)

    def test_git_is_given_what_is_left_of_the_deadline(self):
        base = self.commit({"app.py": "pass\n"})
        blobs = edit_evidence.Blobs(self.repo, base, base, deadline=1000)
        with patch.object(edit_evidence, "time", Mock(monotonic=lambda: 400)), \
                patch.object(edit_evidence, "run", wraps=edit_evidence.run) as ran:
            self.assertIn("app.py", blobs.entries(("app.py",)))
            blobs.deadline = 400
            with self.assertRaises(TimeoutError):
                blobs.entries(("lib.py",))
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(ran.call_args.kwargs["timeout"], 600)

    def test_a_name_bound_conditionally_at_module_level_has_no_defining_line(self):
        def line(text):
            return edit_evidence.defining_line(edit_evidence.parse("lib.py", text), "loads")
        self.assertEqual(line("def loads(): pass\n"), 1)
        self.assertEqual(line("if FAST:\n    def loads(): pass\n"), 2)  # Its one binding, wherever it is.
        # The fallback in a try or an if may be what the importer gets.
        self.assertIsNone(line("def loads(): pass\ntry:\n    from ._speedups import loads\nexcept ImportError:\n    pass\n"))
        self.assertIsNone(line("def loads(): pass\nif SANDBOX:\n    loads = fake\n"))
        self.assertIsNone(line("def loads(): pass\nfrom ._speedups import *\n"))
        self.assertEqual(line("from ._base import *\ndef loads(): pass\n"), 2)  # The later def wins.
        # A def that may not run does not replace what the star import bound.
        self.assertIsNone(line("from ._base import *\nif TYPE_CHECKING:\n    def loads(): pass\n"))
        self.assertIsNone(line("loads: Callable\n"))
        self.assertEqual(line("def run():\n    loads = 1\nloads = 2\n"), 3)  # A local of a function is not the module's.

    def test_many_chains_through_one_name_read_its_bindings_once(self):
        size = 300
        text = ("".join(f"import m{i} as a\n" for i in range(size))
                + "".join(f"a.b{i}.config.load()\n" for i in range(size)) + "import pkg\npkg.config.load()\n")
        parsed = edit_evidence.parse("x.py", text)
        with patch.object(edit_evidence, "imported_module", wraps=edit_evidence.imported_module) as modules:
            self.assertEqual(edit_evidence.call_lines(parsed, "load", "pkg/config.py"), {2 * size + 2})
        self.assertLess(modules.call_count, 4 * size)  # Not once per binding for each of the chains.

    def test_a_left_out_file_that_does_not_name_the_function_is_not_read(self):
        base = self.commit({"config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
                            "uses.py": "pass\n", **{f"other{i}.py": "pass\n" for i in range(5)}})
        # reloaded and download hold the letters of load, and do not spell it.
        head = self.commit({"config.py": "def load(path):\n    return read(path)\n", "uses.py": "cfg = config.load(name)\n",
                            **{f"other{i}.py": f"reloaded = download({i})\n" for i in range(5)}})
        files = local_change(self.repo, base, head).files
        overlay = {path: lines for path, (_, lines) in engine.render_sections(files).items()}
        _, anchors, _, _ = engine.pack([f for f in files if f.path == "config.py"], [])
        with patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed, \
                patch.object(edit_evidence, "run", wraps=edit_evidence.run) as ran:
            evidence = edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors, overlay=overlay)
        self.assertEqual(evidence, ["Possible caller uses.py:1: cfg = config.load(name)"])
        self.assertEqual(sorted(call.args[0] for call in parsed.call_args_list), ["config.py", "config.py", "uses.py"])
        self.assertTrue(ran.call_count)
        self.assertNotIn("other0.py", str(ran.call_args_list))  # Not listed either.

    def test_a_module_shown_by_its_first_line_is_not_parsed(self):
        base = self.commit({"app.py": "pass\n", "models.py": "import os\n"})
        head = self.commit({"app.py": "import models\n"})
        with patch.object(edit_evidence, "parse", wraps=edit_evidence.parse) as parsed:
            self.assertEqual(self.evidence(base, head), ["Import target models.py:1: import os"])
        self.assertNotIn("models.py", [call.args[0] for call in parsed.call_args_list])

    def test_a_class_body_is_seen_by_its_decorators_and_defaults_and_by_no_function_inside_it(self):
        def calls(text):
            return edit_evidence.call_lines(edit_evidence.parse("x.py", text), "retry", "utils.py")
        # The class's own retry decorates the method and fills its default; the method's body calls the import.
        self.assertEqual(calls("from utils import retry\nclass A:\n    retry = staticmethod(local)\n    @retry(3)\n"
                               "    def m(self, x=retry(1)):\n        retry(2)\n"), {6})
        # A method under an if, a lambda and a comprehension's element do not see the class's name; its first iterable does.
        self.assertEqual(calls("from utils import retry\nclass A:\n    retry = 1\n    if X:\n        def m(self):\n"
                               "            retry()\n    f = lambda: retry()\n    g = [retry() for i in y]\n"
                               "    h = [i for i in retry()]\n"), {6, 7, 8})

    def test_a_caller_beside_another_module_of_the_same_name_is_not_shown(self):
        guarded = "def load(path):\n    if not path:\n        return\n    return read(path)\n"
        caller = "from app.config import load\ncfg = load(name)\n"
        base = self.commit({"services/a/app/config.py": guarded, "services/b/app/config.py": "def load(path): pass\n",
                            "services/a/y.py": "pass\n", "services/b/x.py": "pass\n",
                            "src/config.py": guarded, "scripts/config.py": "def load(path): pass\n", "scripts/run.py": "pass\n"})
        # services/b imports its own app.config, and scripts/run.py the config.py beside it.
        head = self.commit({"services/a/app/config.py": "def load(path):\n    return read(path)\n", "services/b/x.py": caller})
        self.assertEqual(self.evidence(base, head, shown="services/a/app/config.py"), [])
        again = self.commit({"services/a/y.py": caller})
        self.assertEqual(self.evidence(base, again, shown="services/a/app/config.py"),
                         ["Possible caller services/a/y.py:2: cfg = load(name)"])
        last = self.commit({"src/config.py": "def load(path):\n    return read(path)\n",
                            "scripts/run.py": "from config import load\ncfg = load(name)\n"})
        self.assertEqual(self.evidence(again, last, shown="src/config.py"), [])

    def test_a_module_of_the_same_name_farther_from_the_caller_than_the_source_hides_nothing(self):
        guarded = "def load(path):\n    if not path:\n        return\n    return read(path)\n"
        base = self.commit({"backend/app/config.py": guarded, "app/config.py": "def load(path): pass\n",
                            "backend/y.py": "pass\n", "backend/app/views/z.py": "pass\n"})
        # backend/app/config.py is the first app.config above both callers; the one at the root is farther.
        head = self.commit({"backend/app/config.py": "def load(path):\n    return read(path)\n",
                            "backend/y.py": "from app.config import load\ncfg = load(name)\n"})
        self.assertEqual(self.evidence(base, head, shown="backend/app/config.py"),
                         ["Possible caller backend/y.py:2: cfg = load(name)"])
        last = self.commit({"backend/y.py": "pass\n", "backend/app/views/z.py": "from ..config import load\ncfg = load(name)\n"})
        self.assertEqual(self.evidence(base, last, shown="backend/app/config.py"),
                         ["Possible caller backend/app/views/z.py:2: cfg = load(name)"])

    def test_a_relative_import_above_the_repository_and_a_builtin_root_are_not_the_source(self):
        def calls(text, source, name="load", path="main.py"):
            return edit_evidence.call_lines(edit_evidence.parse(path, text), name, source)
        self.assertEqual(calls("from .config import load\nload()\n", "config.py"), {2})
        self.assertEqual(calls("from ..config import load\nload()\n", "config.py"), set())
        self.assertEqual(calls("from ....config import load\nload()\n", "a/config.py", path="a/b/m.py"), set())
        self.assertEqual(calls("from ..config import *\nload()\n", "config.py"), set())  # It may bind anything.
        self.assertEqual(calls("dict.fromkeys(keys)\nutils.dict.fromkeys(keys)\n", "utils/dict.py", name="fromkeys"), {2})

    def test_the_head_scope_of_a_deeply_nested_guard_is_found_in_one_walk(self):
        depth = 30
        text = "".join("    " * i + f"def f{i}(x):\n" for i in range(depth)) + "    " * depth + "assert x\n"
        base, head = edit_evidence.parse("app.py", text), edit_evidence.parse("app.py", text)
        _, chain, _ = edit_evidence.guards(base)[depth + 1]
        self.assertEqual(len(chain), depth)
        with patch.object(edit_evidence, "statements", wraps=edit_evidence.statements) as walks:
            self.assertEqual(edit_evidence.head_scope(chain, head).name, f"f{depth - 1}")
            self.assertEqual(edit_evidence.head_scope(chain[:3], head).name, "f2")
        self.assertEqual(walks.call_count, 1)  # Not one walk of the subtree for each level of the chain.

    def test_a_function_below_a_dot_directory_still_has_its_caller(self):
        guarded = "def publish(tag):\n    if not tag:\n        return\n    return push(tag)\n"
        base = self.commit({".github/scripts/release.py": guarded, "src.py": guarded, "tools/x.py": "pass\n"})
        head = self.commit({".github/scripts/release.py": "def publish(tag):\n    return push(tag)\n",
                            "tools/x.py": "publish(tag)\n"})
        # .github is a directory, not the start of a dotted name: no path asked of git begins with a slash.
        self.assertEqual(self.evidence(base, head, shown=".github/scripts/release.py"), ["Possible caller tools/x.py:1: publish(tag)"])
        last = self.commit({"src.py": "def publish(tag):\n    return push(tag)\n", "tools/x.py": "publish(tag)  # again\n"})
        self.assertEqual(self.evidence(head, last, shown="src.py"), ["Possible caller tools/x.py:1: publish(tag)  # again"])
        self.assertEqual(edit_evidence.module_stems("src.py"), {"src"})

    def test_a_path_outside_the_tree_is_refused_before_git_and_fails_alone(self):
        head = self.commit({"app.py": "pass\n"})
        blobs = self.blobs(head, head)
        with patch.object(edit_evidence, "run", wraps=edit_evidence.run) as ran:
            for path in ("/app.py", "../app.py", "pkg/../../app.py", ""):
                with self.assertRaises(ValueError):
                    blobs.entries(("app.py", path))
            ran.assert_not_called()
            self.assertIn("app.py", blobs.entries(("app.py",)))  # The side still answers.

    def test_the_deadline_is_checked_between_the_walks_of_the_two_sides(self):
        base = self.commit({"app.py": "pass\n"})
        head = self.commit({"app.py": 'route("/orders")\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        walked, real = [], edit_evidence.routes

        def routes(parsed):
            walked.append(parsed)
            return real(parsed)
        clock = Mock(monotonic=lambda: 10 if walked else 0)  # The head's walk uses up the share.
        with patch.object(edit_evidence, "time", clock), patch.object(edit_evidence, "routes", side_effect=routes):
            self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head), deadline=5), [])
        self.assertEqual(len(walked), 1)

    def test_a_guard_of_the_surviving_def_of_two_of_one_name_is_not_a_nearby_guard(self):
        getter = ("class Account:\n    @property\n    def balance(self):\n        if self.closed:\n            raise Closed()\n"
                  "        a = 1\n        b = 2\n        c = 3\n        return self.amount\n")
        setter = ("\n    @balance.setter\n    def balance(self, value):\n        if value < 0:\n            raise ValueError()\n"
                  "        self.amount = value\n")
        base = self.commit({"app.py": getter + setter})
        head = self.commit({"app.py": getter})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertNotIn(4, anchors["app.py"])
        # The setter and its check are gone; the getter's own check, above the hunk, does not replace it.
        self.assertEqual(edit_evidence.signals(files, anchors, self.blobs(base, head)), [])

    def test_a_source_however_deep_has_few_names_and_a_route_is_short(self):
        deep = "/".join(f"d{i}" for i in range(40)) + "/config.py"
        stems = edit_evidence.module_stems(deep)
        self.assertEqual(len(stems), 8)
        self.assertLessEqual({deep[:-3], "d39/config", "d33/d34/d35/d36/d37/d38/d39/config"}, stems)
        self.assertNotIn("d32/d33/d34/d35/d36/d37/d38/d39/config", stems)
        long = "/" + "a" * 200
        self.assertEqual(edit_evidence.routes(edit_evidence.parse("web.py", f'route("{long}")\nroute("{long}a")\n')), [(1, long)])
        self.assertEqual(edit_evidence.routes(edit_evidence.parse("web.ts", f'route("{long}");\nroute("{long}a");\n')), [(1, long)])

    def test_python_scopes_nested_too_deeply_give_no_evidence(self):
        def text(depth):
            return "import config\nf = " + "lambda: " * depth + 'config.load(route("/orders"))\n'
        within = edit_evidence.parse("app.py", text(edit_evidence.MAX_NESTING))
        self.assertEqual(edit_evidence.routes(within), [(2, "/orders")])
        self.assertEqual(edit_evidence.call_lines(within, "load", "config.py"), {2})
        beyond = edit_evidence.parse("app.py", text(edit_evidence.MAX_NESTING + 1))
        for read in (edit_evidence.routes, lambda parsed: edit_evidence.call_lines(parsed, "load", "config.py")):
            with self.assertRaises(ValueError):
                read(beyond)
        base = self.commit({"app.py": "pass\n", "lib.py": "def calc(): pass\n"})
        head = self.commit({"app.py": "from lib import calc\n" + text(edit_evidence.MAX_NESTING + 1)})
        self.assertEqual(self.evidence(base, head), [])  # Not even the import: the file is dropped.

    def test_blank_and_comment_lines_at_the_edge_of_an_inner_block_do_not_hide_its_guard(self):
        removed = "        if item.deleted:\n            continue\n"
        # The removed guard was the block's first statement, and a blank or comment line follows it.
        for gap in ("\n", "        # Deleted items are pushed as well.\n"):
            body = ("def sync(items):\n" + "    a = 1\n" * 6 + "    for item in items:\n{}" + gap + "        push(item)\n"
                    + "        b = 2\n" * 6 + "        if item.gone:\n            continue\n        c = 3\n")
            base = self.commit({"app.py": body.format(removed)})
            head = self.commit({"app.py": body.format("")})
            self.assertEqual(self.evidence(base, head), ["Nearby guard app.py:17: if item.gone:"])
        # It was the block's last statement, and a blank line stood before it.
        body = ("def sync(items):\n    for item in items:\n        if item.gone:\n            continue\n" + "        b = 2\n" * 6
                + "        push(item)\n\n{}    done()\n")
        base = self.commit({"app.py": body.format(removed)})
        head = self.commit({"app.py": body.format("")})
        self.assertEqual(self.evidence(base, head), ["Nearby guard app.py:3: if item.gone:"])
        # A line of code between is another block's header: the else branch is not where the guard was.
        body = ("def sync(items):\n    for item in items:\n        if item.ready:\n" + "            b = 2\n" * 8
                + "{}        else:\n" + "            # Not ready.\n" * 4 + "            if item.gone:\n                continue\n")
        base = self.commit({"app.py": body.format("            if item.deleted:\n                continue\n")})
        head = self.commit({"app.py": body.format("")})
        self.assertEqual(self.evidence(base, head), [])
        # Nor is a block that ended above the code before the guard.
        body = ("def sync(items):\n    if items.ok:\n        if items.gone:\n            return\n" + "    a = 1\n" * 6
                + "    for item in items:\n{}        push(item)\n" + "        b = 2\n" * 6)
        base = self.commit({"app.py": body.format(removed)})
        head = self.commit({"app.py": body.format("")})
        self.assertEqual(self.evidence(base, head), [])


    # Follow-ups from #209.

    def nearby_guard_work(self, base_text, head_text):
        """(the bytecode instructions run under each call of nearby_guard, signals) for one changed file.
        The instructions are the work itself, which neither a clock nor a helper's name decides."""
        base = self.commit({"gen.py": base_text})
        head = self.commit({"gen.py": head_text})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        real, steps = edit_evidence.nearby_guard, []
        monitoring = sys.monitoring
        tool = next(number for number in range(6) if monitoring.get_tool(number) is None)

        def step(code, offset):
            steps[-1] += 1

        def counted(*args):
            steps.append(0)
            monitoring.set_events(tool, monitoring.events.INSTRUCTION)  # In every frame, so whatever the lookup calls counts.
            try:
                return real(*args)
            finally:
                monitoring.set_events(tool, 0)
        monitoring.use_tool_id(tool, "nearby_guard_work")
        monitoring.register_callback(tool, monitoring.events.INSTRUCTION, step)
        try:
            with patch.object(edit_evidence, "nearby_guard", counted), patch.object(edit_evidence, "MAX_SIGNALS", 10**6):
                found = edit_evidence.signals(files, anchors, self.blobs(base, head))
        finally:
            monitoring.set_events(tool, 0)
            monitoring.register_callback(tool, monitoring.events.INSTRUCTION, None)
            monitoring.free_tool_id(tool)
        return steps, found

    def test_each_guard_removing_hunk_of_a_large_function_looks_only_near_itself(self):
        def filler(indent):  # One statement, long enough to keep two removed guards in two hunks.
            return indent + "y = [\n" + (indent + "    0,\n") * 8 + indent + "]\n"

        def flat(count, guard):  # Every guard directly in the function's body.
            return "def f(x):\n" + "".join((f"    if x == {i}:\n        return {i}\n" if guard else "") + filler("    ")
                                          for i in range(count)) + "    return x\n"

        def loops(count, guard):  # Every guard in a loop of its own: as many blocks at its column as hunks.
            return "def f(items):\n" + "".join(f"    for a{i} in items:\n" + ("        if a == 0:\n            continue\n" if guard else "")
                                              + filler("        ") for i in range(count))

        def kept(count, guard):  # A guard stays beside every removed one: as many guards in the body as hunks.
            return "def f(x):\n" + "".join((f"    if x == {i}:\n        return {i}\n" if guard else "") + filler("    ")
                                          + f"    if x == -{i}:\n        return -{i}\n" + filler("    ") for i in range(count))

        def columns(count, guard):  # Every guard in an if of its own width: as many columns as hunks.
            return "def f(x):\n" + "".join(f"    if x > {i}:\n" + (" " * (i + 5) + "assert x\n" if guard else "")
                                          + " " * (i + 5) + "y = [\n" + "0,\n" * 8 + "]\n" for i in range(count))
        for shape in (flat, loops, kept, columns):
            with self.subTest(shape=shape.__name__):
                work = {}
                for size in (100, 400):
                    work[size], found = self.nearby_guard_work(shape(size, True), shape(size, False))
                    self.assertEqual(len(work[size]), size)  # One lookup per hunk: the one caller signal stops none of them.
                    self.assertEqual(found[0], ("guard", "gen.py", "f", ""))
                    # With no guard left there is nothing near; with one left beside each hunk, each hunk has its own.
                    self.assertEqual([signal[0] for signal in found[1:]], ["nearby guard"] * (size if shape is kept else 0))
                # The first lookup reads the function once, in proportion to its size. Every later one
                # costs the same in a function four times the size: scanning the function's statements,
                # or its blocks, for each hunk makes it four times the work.
                self.assertLess(work[400][0], 5 * work[100][0])
                self.assertLess(max(work[400][1:]), 1.5 * max(work[100][1:]))

    def test_a_deleted_name_is_not_its_definition(self):
        def line(text):
            return edit_evidence.defining_line(edit_evidence.parse("lib.py", text), "helper")
        self.assertIsNone(line("del helper\n"))
        self.assertIsNone(line("helper = make()\ndel helper\n"))
        self.assertEqual(line("def helper(): pass\ndef clean():\n    del helper\n"), 1)  # That one is clean()'s own name.
        # A deletion still makes the name its scope's own: what f() calls is not the imported function.
        calls = edit_evidence.call_lines(edit_evidence.parse("x.py", "from config import load\ndef f():\n    del load\n    load(1)\n"),
                                         "load", "config.py")
        self.assertEqual(calls, set())
        base = self.commit({"app.py": "pass\n", "lib.py": "import os\ndel helper\n"})
        head = self.commit({"app.py": "from lib import helper\n"})
        self.assertEqual(self.evidence(base, head), [])
        # Read once for a module, however many of its names are asked for.
        parsed = edit_evidence.parse("lib.py", "del helper\n" + "other = 1\n" * 50)
        with patch.object(edit_evidence, "scope_bindings", wraps=edit_evidence.scope_bindings) as read:
            self.assertEqual([edit_evidence.defining_line(parsed, name) for name in ("helper", "other", "helper")], [None, None, None])
        self.assertEqual(read.call_count, 1)
        self.assertEqual(parsed.deleted, {"helper"})

    def test_a_nearer_module_of_the_same_name_hides_a_caller_however_it_imports(self):
        # A relative import does not go by the search path, but what it binds can still be something
        # else: a package's own attribute, a later star import, a global another function rebinds, a
        # package beside the module. None of that is worked out, so the nearer module hides the caller.
        guarded = "def load(path):\n    if not path:\n        return\n    return read(path)\n"
        base = self.commit({"pkg/config.py": guarded, "pkg/sub/pkg/config.py": "def load(path): pass\n",
                            "pkg/__init__.py": "from .settings import config\n", "pkg/sub/run.py": "pass\n"})
        callers = ("from .. import config\ncfg = config.load(name)\n",
                   "from ..config import load\ncfg = load(name)\n",
                   "from ..config import load\nfrom .helpers import *\ncfg = load(name)\n",
                   "from ..config import load\ndef patch():\n    global load\n    load = fake\ncfg = load(name)\n",
                   "from pkg.config import load\ncfg = load(name)\n")
        for number, caller in enumerate(callers):
            with self.subTest(caller=caller):
                before = self.commit({"pkg/config.py": guarded, "pkg/sub/run.py": f"pass  # {number}\n"})
                head = self.commit({"pkg/config.py": "def load(path):\n    return read(path)\n", "pkg/sub/run.py": caller})
                self.assertEqual(self.evidence(before, head, shown="pkg/config.py"), [])
        # With no nearer module it is a possible caller, as before.
        before = self.commit({"pkg/config.py": guarded, "pkg/sub/run.py": "pass\n", "pkg/sub/pkg/config.py": "pass\n"})
        self.git("rm", "-q", "pkg/sub/pkg/config.py")
        head = self.commit({"pkg/config.py": "def load(path):\n    return read(path)\n", "pkg/sub/run.py": callers[1]})
        self.assertEqual(self.evidence(before, head, shown="pkg/config.py"), ["Possible caller pkg/sub/run.py:2: cfg = load(name)"])

    def test_a_relative_package_attribute_does_not_prove_a_submodule_caller(self):
        base = self.commit({
            "pkg/__init__.py": "# Package initializer\n",
            "pkg/settings.py": "config = object()\n",
            "pkg/config.py": "def load(path):\n    if not path:\n        return\n    return read(path)\n",
            "pkg/sub/run.py": "pass\n",
        })
        head = self.commit({
            "pkg/__init__.py": "from .settings import config\n",
            "pkg/config.py": "def load(path):\n    return read(path)\n",
            "pkg/sub/run.py": "from .. import config\ncfg = config.load(name)\n",
        })
        self.assertEqual(self.evidence(base, head, shown="pkg/config.py"), [])
        unshadowed = self.commit({"pkg/__init__.py": ""})
        self.assertEqual(self.evidence(base, unshadowed, shown="pkg/config.py"),
                         ["Possible caller pkg/sub/run.py:2: cfg = config.load(name)"])
        for initializer in (
            "from . import config\n",
            "config = None\nimport pkg.config as config\n",
            "from . import config as _config\nconfig = _config\n",
            "from . import config\ndef __getattr__(name): raise AttributeError(name)\n",
        ):
            reexported = self.commit({"pkg/__init__.py": initializer})
            self.assertEqual(self.evidence(base, reexported, shown="pkg/config.py"),
                             ["Possible caller pkg/sub/run.py:2: cfg = config.load(name)"])
        explicit = self.commit({"pkg/sub/run.py": "from ..config import load\ncfg = load(name)\n"})
        self.assertEqual(self.evidence(base, explicit, shown="pkg/config.py"),
                         ["Possible caller pkg/sub/run.py:2: cfg = load(name)"])

    def test_a_receiver_imported_from_another_module_is_judged_by_its_name_and_its_module_is_not_read(self):
        # Whether an imported name is a router is in a module the patch does not show. It is not read:
        # no file is, on the say of a changed line, beyond the changed files themselves.
        names = [f"n{i}" for i in range(40)]
        importers = {"web/a.js": 'const api = require("../routes/cjs");\n',
                     "web/b.js": 'import { api } from "../routes/esm";\nimport v2 from "../routes/esm";\n',
                     "web/c.js": f'import {{ {", ".join(names)} }} from "../routes/esm";\n',
                     "web/d.js": 'import router from "../routes/esm";\nconst { app } = require("../routes/cjs");\n'}
        base = self.commit({"routes/cjs.js": "const api = express.Router();\nmodule.exports = api;\n",
                            "routes/esm.js": "export const api = express.Router();\nexport default api;\n"
                                             + "".join(f"export const {name} = express.Router();\n" for name in names),
                            **importers})
        head = self.commit({"web/a.js": 'const api = require("../routes/cjs");\napi.get("/orders", h);\n',
                            "web/b.js": 'import { api } from "../routes/esm";\nimport v2 from "../routes/esm";\n'
                                        'api.post("/items", h);\nv2.get("/v2/items", h);\n',
                            "web/c.js": f'import {{ {", ".join(names)} }} from "../routes/esm";\n'
                                        + "".join(f'{name}.get("/{name}", h);\n' for name in names),
                            # A name like a router's is taken for one, as it always was.
                            "web/d.js": 'import router from "../routes/esm";\nconst { app } = require("../routes/cjs");\n'
                                        'router.get("/by-name", h);\napp.get("/app", h);\n'})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        blobs = self.blobs(base, head)
        self.assertEqual(edit_evidence.signals(files, anchors, blobs),
                         [("route", "web/d.js", "/by-name", ""), ("route", "web/d.js", "/app", "")])
        self.assertEqual({path for path, _ in blobs.parsed_files}, {"web/a.js", "web/b.js", "web/c.js", "web/d.js"})
        # Removed calls are read the same way.
        without = self.commit(importers)
        blobs = self.blobs(head, without)
        files = local_change(self.repo, head, without).files
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual(edit_evidence.signals(files, anchors, blobs),
                         [("route", "web/d.js", "/by-name", ""), ("route", "web/d.js", "/app", "")])
        self.assertEqual({path for path, _ in blobs.parsed_files}, {"web/a.js", "web/b.js", "web/c.js", "web/d.js"})

    def test_what_a_javascript_name_was_declared_as_stands(self):
        # Where a name is declared again without a value, destructured, or assigned by a loop, the
        # receiver is what it was declared as: a literal or a client is no router by its name.
        def routes(text, path="web.js"):
            return edit_evidence.routes(edit_evidence.parse(path, text))
        for first, expected in (("var app = {};", []), ("var app = axios.create();", []), ("var app = express();", [(3, "/x")])):
            for again in ("var app;", "var { app } = other;", "var [app] = others;"):
                with self.subTest(first=first, again=again):
                    self.assertEqual(routes(f'{first}\n{again}\napp.get("/x", h);\n'), expected)
        loops = 'let api = express.Router();\nfor (%s of list) { api.get("/orders", h); }\n'
        self.assertEqual(routes(loops % "{ api }"), [(2, "/orders")])
        self.assertEqual(routes(loops % "[api]"), [(2, "/orders")])
        self.assertEqual(routes(loops % "const api"), [])  # A loop variable of that name is its own, as before.
        for inner in ("function f({ app }) { app.get(\"/x\", h); }", "function f() { let app; app.get(\"/x\", h); }",
                      "function f() { const { app } = deps; app.get(\"/x\", h); }", "function f(...app) { app.get(\"/x\", h); }"):
            for outer in ("const app = {};", "const app = axios.create();"):
                with self.subTest(outer=outer, inner=inner):
                    self.assertEqual(routes(f"{outer}\n{inner}\n"), [])

    def test_an_import_its_scope_already_had_is_not_new_however_often_it_is_written(self):
        # A line that keeps its imports and gains a name gives the name it gained, though the same
        # patch writes the old names once more in that scope: those are not new, and do not use up
        # the names one statement may give.
        body = "def run(fast):\n    from lib import a, b, c{}\n    a()\n" + "    x = 1\n" * 8 + "{}    return 1\n"
        base = self.commit({"lib.py": "".join(f"def {name}(): pass\n" for name in "abcd"), "app.py": body.format("", "")})
        head = self.commit({"app.py": body.format(", d", "    if fast:\n        from lib import a, b, c\n")})
        self.assertEqual(self.evidence(base, head), ["Import target lib.py:4: def d(): pass"])
        # Nor is a changed line that keeps its import new because the import is written again elsewhere.
        again = self.commit({"app.py": body.format(", d  # kept", "    if fast:\n        from lib import a, b, c\n    from lib import d\n")})
        self.assertEqual(self.evidence(head, again), [])
        # Callbacks have no names and share a scope, as before: what one of them imported is not new in another.
        first = 'describe("a", () => {\n  const db = require("./db");\n  it("x", () => { db.x(); });\n});\n'
        second = 'describe("b", () => {\n%s  it("y", () => {});\n});\n'
        base = self.commit({"db.js": "export const db = 1;\n", "t.js": first + second % ""})
        head = self.commit({"t.js": first + second % '  const db = require("./db");\n'})
        self.assertEqual(self.evidence(base, head), [])
        later = self.commit({"t.js": 'describe("z", () => {});\n' + first + second % '  const db = require("./db"); // same\n'})
        self.assertEqual(self.evidence(head, later), [])
        # Imports written on one line come in the order they are written.
        base = self.commit({"a.js": "export const p = 1;\nexport const q = 2;\n", "b.js": "export const b = 1;\n", "u.js": "x();\n"})
        head = self.commit({"u.js": 'x();\ncb(() => { const { p, q } = require("./a"); }); const { b } = require("./b");\n'})
        self.assertEqual([signal[2:] for signal in edit_evidence.signals(*self.changed(base, head))],
                         [("./a", "p"), ("./a", "q"), ("./b", "b")])

    def changed(self, base, head):
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        return files, anchors, self.blobs(base, head)

    # A require() in an anonymous callback the patch adds whole (#266): a supplement import.

    @staticmethod
    def callback(name, module="./config"):
        return f'describe("{name}", () => {{\n  const c = require("{module}");\n}});\n'

    def test_a_require_in_an_anonymous_callback_added_whole_is_a_supplement_after_every_other_signal(self):
        first, second = self.callback("a"), self.callback("b")
        base = self.commit({"config.js": "export const a = 1;\n", "lib.py": "def calculate(): return 9\n",
                            "app.js": first, "use.py": "import before\n", "web.js": "const h = 1;\n"})
        head = self.commit({"app.js": first + second, "use.py": "from lib import calculate\n",
                            "web.js": "const h = 1;\napp.get('/orders', h);\n"})
        files, anchors, blobs = self.changed(base, head)
        found = edit_evidence.signals(files, anchors, blobs)
        # main's rule, which the supplement file takes no part in: the other files' regular signals.
        regular = edit_evidence.signals([f for f in files if f.path != "app.js"], anchors, blobs)
        self.assertEqual([signal[0] for signal in regular], ["import", "route"])
        self.assertEqual(found[:len(regular)], regular)  # An unchanged prefix, in main's order.
        self.assertEqual(found[len(regular):], [("import", "app.js", "./config", "")])
        self.assertEqual(self.evidence(base, head), ["Import target lib.py:1: def calculate(): return 9",
                                                     "Import target config.js:1: export const a = 1;"])

    def test_a_supplement_takes_only_the_room_left_under_the_cap(self):
        first, second = self.callback("a"), self.callback("b")
        size = edit_evidence.MAX_SIGNALS
        for count in (size - 1, size):
            with self.subTest(imports=count):
                base = self.commit({"app.js": first, "app.py": "pass\n"})
                head = self.commit({"app.js": first + second,
                                    "app.py": "".join(f"import mod{i}\n" for i in range(count))})
                files, anchors, blobs = self.changed(base, head)
                regular = edit_evidence.signals([f for f in files if f.path != "app.js"], anchors, blobs)
                found = edit_evidence.signals(files, anchors, blobs)
                self.assertEqual(len(regular), count)
                self.assertEqual(found[:count], regular)  # None of main's signals is displaced.
                self.assertEqual(found[count:], [("import", "app.js", "./config", "")] if count < size else [])
                self.assertEqual(len(found), size if count == size else count + 1)

    def test_a_moved_or_rewritten_callback_adds_no_supplement(self):
        first, second = self.callback("a"), self.callback("b")
        config = {"config.js": "export const a = 1;\n"}
        # Without a removed line naming the module, the same new callback is a supplement.
        base = self.commit({**config, "app.js": first})
        head = self.commit({**config, "app.js": first + second})
        self.assertEqual([signal[2:] for signal in edit_evidence.signals(*self.changed(base, head))], [("./config", "")])
        self.assertEqual(self.evidence(base, head), ["Import target config.js:1: export const a = 1;"])
        # A removed line naming it as a relative path in quotes, in this file or in any other changed
        # file, is a move or a rewrite: the same callback then adds nothing. Another spelling of the
        # module's path counts too.
        old = 'const c = require("./config");\n'
        for name, before, after in (("same file", {**config, "app.js": old + first}, {**config, "app.js": first + second}),
                                    ("other file", {**config, "app.js": first, "other.js": old},
                                     {**config, "app.js": first + second, "other.js": ""}),
                                    ("spelt with its extension", {**config, "app.js": 'x(require("./config.js"));\n' + first},
                                     {**config, "app.js": first + second})):
            with self.subTest(removed=name):
                base, head = self.commit(before), self.commit(after)
                self.assertEqual(edit_evidence.signals(*self.changed(base, head)), [])
                self.assertEqual(self.evidence(base, head), [])
        # So does a file the patch deletes, which the prompt shows no line of at all; a file of another
        # type, read from its patch text though nothing parses it; backtick quotes; the module spelled
        # as its directory's index; and a file outside an explicit --path, which is still the forge's patch.
        base = self.commit({**config, "app.js": first, "gone.js": old})
        self.git("rm", "-q", "gone.js")
        head = self.commit({"app.js": first + second})
        self.assertEqual(edit_evidence.signals(*self.changed(base, head)), [])
        self.assertEqual(self.evidence(base, head), [])
        for name, before, after in (("notes", {**config, "app.js": first, "NOTES.md": "Moved `./config`.\n"},
                                     {**config, "app.js": first + second, "NOTES.md": "Moved.\n"}),
                                    ("backticks and index", {**config, "app.js": first, "quoted.js": 'x();\nconst c = require(`./config/index.js`);\n'},
                                     {**config, "app.js": first + second, "quoted.js": "x();\n"})):
            with self.subTest(removed=name):
                base, head = self.commit(before), self.commit(after)
                self.assertEqual(edit_evidence.signals(*self.changed(base, head)), [])
        base = self.commit({**config, "app.js": first, "other.js": old})
        head = self.commit({**config, "app.js": first + second, "other.js": ""})
        files, anchors, blobs = self.changed(base, head)
        self.assertEqual(edit_evidence.signals(files, anchors, blobs, allowed={"app.js"}), [])
        # A renamed file's removed lines are resolved from where the file was: old/config is not config,
        # so the new callback's import stays a supplement.
        base = self.commit({**config, "old/t.js": old + first})
        self.git("mv", "old/t.js", "t.js")
        head = self.commit({"t.js": first + second})
        diff = self.git("diff", "-M", base, head)
        files = [source.File("t.js", diff[diff.index("@@"):] + "\n", "renamed", previous="old/t.js")]
        _, anchors, _, _ = engine.pack(files, [])
        self.assertEqual([signal[2:] for signal in edit_evidence.signals(files, anchors, self.blobs(base, head))],
                         [("./config", "")])
        self.assertEqual(edit_evidence.module_keys("a/b.js", "./c/index.ts"), ("a/c",))
        self.assertEqual(edit_evidence.module_keys("a/b.js", "./c"), ("a/c", "a/c.jsx", "a/c.mjs", "a/c.cjs"))
        # .mts is of the .mjs family: it keys as c.mjs, which an extensionless ./c already carries.
        self.assertEqual(edit_evidence.module_keys("a/b.js", "./c.mts"), ("a/c.mjs",))
        self.assertEqual(edit_evidence.import_paths("app.ts", "./User.JS")[0][0][0], "User.JS")  # As written, first.
        # A source extension means its family only: a removed ./c.mts hides no new ./c.js, while a
        # removed ./c.js hides a new ./c.ts, which ./c.js may have loaded. A removed .mts or .cts, which
        # an extensionless specifier may load, hides a new extensionless one.
        for removed_spec, new_spec, dropped in (("./c.mts", "./c.js", False), ("./c.js", "./c.ts", True),
                                                ("./c.cjs", "./c.mjs", False), ("./c.mts", "./c", True),
                                                ("./c.cts", "./c", True)):
            with self.subTest(removed=removed_spec, new=new_spec):
                # An older callback already required the new specifier, so the regular pass skips it.
                older = first + self.callback("seed", new_spec)
                base = self.commit({**config, "app.js": older, "gone.js": f'const c = require("{removed_spec}");\n'})
                head = self.commit({**config, "app.js": older + self.callback("b", new_spec), "gone.js": ""})
                found = edit_evidence.signals(*self.changed(base, head))
                self.assertEqual([signal[2:] for signal in found], [] if dropped else [(new_spec, "")])
        # --- names a file only as the first line of a patch; later, it is a removed SQL or Lua comment.
        header = "--- a/x.js\n+++ b/x.js\n@@ -1,2 +1,2 @@\n context\n--- \"./config\" is gone\n+x\n"
        self.assertIn("config", edit_evidence.removed_modules([source.File("x.sql", header, "modified")]))
        self.assertEqual(edit_evidence.removed_modules([source.File("x.sql", "--- \"./config\" is gone\n@@ -1 +1 @@\n-x\n+y\n", "modified")]),
                         set())

    def test_under_a_path_the_removed_lines_of_an_unselected_file_still_drop_a_supplement(self):
        first, second = self.callback("a", "./util"), self.callback("b", "./util")
        util = "export const u = 1;\n" + "// pad\n" * 9 + "export const v = 2;\n"
        base = self.commit({"app.js": first, "util.js": util, "NOTES.md": "Kept `./util`.\n"})
        head = self.commit({"app.js": first + second, "util.js": util.replace("v = 2", "v = 3"), "NOTES.md": "Kept.\n"})
        files, anchors, blobs = self.changed(base, head)
        self.assertNotIn(1, anchors["util.js"])  # Its first line is not shown, so an excerpt of it would be added.
        selected = [f for f in files if f.path != "NOTES.md"]  # What cli.py hands select() under --path.
        # Given the selected files alone, the supplement would leak; the whole change, passed as
        # removed_from, is what the removed lines are read from.
        self.assertEqual([signal[2:] for signal in edit_evidence.signals(selected, anchors, blobs,
                                                                          allowed={"app.js", "util.js"})], [("./util", "")])
        self.assertEqual(edit_evidence.signals(selected, anchors, blobs, allowed={"app.js", "util.js"}, removed_from=files), [])
        # Through cli: the target is inside the selection, so the leaked supplement would be an
        # excerpt of util.js; select() is handed the whole change to read the removed lines from.
        args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head, "--path", "app.js",
                                        "--path", "util.js", "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"])
        with patch.object(attempt, "review", return_value=({"findings": [], "dropped": []}, False)) as model, \
                patch.object(edit_evidence, "select", wraps=edit_evidence.select) as chosen:
            report, code = cli.execute(args)
        self.assertEqual({f.path for f in chosen.call_args.kwargs["removed_from"]}, {"app.js", "util.js", "NOTES.md"})
        self.assertEqual(chosen.call_args.kwargs["allowed"], {"app.js", "util.js"})
        self.assertEqual((code, report["omitted"]), (2, ["NOTES.md"]))  # An omitted file, as under any --path.
        self.assertNotIn("Import target", model.call_args.args[0])
        self.assertNotIn("regular_evidence_excerpts", report)

    def test_only_a_lf_ends_a_removed_line(self):
        # U+2028, CR and U+2029 end a line for str.splitlines, not for Git or this scan: an added line
        # holding one is not read as a removed line after it.
        added = '+const s = "x\u2028-const c = require(\'./leak\');\u2029-cr\n";\n'
        patch = "@@ -1 +1 @@\n-const c = require(\"./old.js\");\n" + added + "+y\r-z\n"
        self.assertEqual(edit_evidence.removed_modules([source.File("a.js", patch, "modified")]), {"old"})
        self.assertEqual([m.group(0) for m in edit_evidence.REMOVED_LINE.finditer("-a\rb\n-c\u2028d\n")], ["-a\rb", "-c\u2028d"])
        # Only "--- " as the first line names a file. A later one is a removed comment, and a removed
        # line whose own text starts with "- " is read from offset 0 too.
        def removed(text):
            return [m.group(0) for m in edit_evidence.REMOVED_LINE.finditer(text)]
        self.assertEqual(removed("-- item\n--- ./x\n"), ["-- item", "--- ./x"])
        self.assertEqual(removed("--- a/x.js\n-x\n"), ["-x"])

    def test_the_removed_lines_of_one_file_are_read_up_to_a_cap_of_distinct_specifiers(self):
        # Past the cap the rest of the file's removed lines is left unread, so the keys are bounded by
        # the cap times the families however many distinct specifiers one line holds.
        def keys(count):
            return {key for i in range(count) for key in edit_evidence.module_keys("x.js", f"./m{i}")}
        line = "-" + " ".join(f'"./m{i}"' for i in range(200)) + "\n"
        changed = source.File("x.js", "@@ -1 +1 @@\n" + line + "+x\n", "modified")
        self.assertEqual(len(keys(200)), 800)
        self.assertEqual(edit_evidence.removed_modules([changed]), keys(200))
        with patch.object(edit_evidence, "MAX_REMOVED_SPECS", 50):
            self.assertEqual(edit_evidence.removed_modules([changed]), keys(50))
        # One specifier repeated far past the cap is walked match by match to the line's end, never
        # gathered first: it returns, with the one spelling's keys.
        repeated = source.File("x.js", "@@ -1 +1 @@\n-" + '"./a" ' * 50_000 + "\n+x\n", "modified")
        self.assertEqual(edit_evidence.removed_modules([repeated]), {"a", "a.jsx", "a.mjs", "a.cjs"})
        # Under a deadline it stops inside that line too, at the 4096th match: the file start, the
        # line's start, then that match.
        clock = Mock(monotonic=Mock(side_effect=[0, 0, 1]))
        with patch.object(edit_evidence, "time", clock):
            self.assertIsNone(edit_evidence.removed_modules([repeated], deadline=0.5))
        self.assertEqual(clock.monotonic.call_count, 3)

    def test_the_deadline_is_checked_inside_a_long_patch_and_between_files_of_the_supplement_pass(self):
        first, second = self.callback("a"), self.callback("b")
        base = self.commit({"config.js": "export const a = 1;\n", "app.js": first, "use.py": "import before\n"})
        head = self.commit({"app.js": first + second, "use.py": "from lib import calculate\n"})
        files, anchors, blobs = self.changed(base, head)
        big_patch = source.File("big.sql", "@@ -1,5000 +1 @@\n" + "".join(f"-load('./m{i}.js');\n" for i in range(5000))
                                + "+select 1;\n", "modified")
        # Inside one file: every 256 removed lines, not only between files.
        ticks = iter(range(10**6))
        clock = Mock()
        clock.monotonic = Mock(side_effect=lambda: next(ticks))
        with patch.object(edit_evidence, "time", clock):
            self.assertIsNone(edit_evidence.removed_modules([big_patch], deadline=3))
        self.assertLess(clock.monotonic.call_count, 6)  # The file start, then at lines 0, 256, 512 and 768.
        self.assertEqual(len(edit_evidence.removed_modules([big_patch])), 5000)
        # Between files of the supplement pass, through a real crossing: once the first file's
        # supplements are read the clock has passed the deadline, so the pass stops there and the
        # supplements are dropped as a whole, while every file's regular signals, later ones too, stand.
        files = [source.File("z.js", first, "modified"), *files]
        clock, read = Mock(monotonic=lambda: 1 if read else 0), []
        real = edit_evidence.supplements_of
        def crossing(*item):
            read.append(item[0])
            return real(*item)
        with patch.object(edit_evidence, "time", clock), patch.object(edit_evidence, "supplements_of", crossing):
            found = edit_evidence.signals(files, anchors, blobs, deadline=0.5)
        self.assertEqual(read, ["app.js"])
        self.assertEqual(found, [("import", "use.py", "lib", "calculate")])

    def test_a_require_added_whole_at_top_level_or_in_a_named_function_is_not_a_supplement(self):
        first = self.callback("a")
        named = 'function b() {\n  const c = require("./config");\n}\nrequire("./other");\n'
        base = self.commit({"config.js": "export const a = 1;\n", "other.js": "export const b = 2;\n",
                            "app.js": first, "0filler.py": "pass\n"})
        head = self.commit({"app.js": first + named,
                            "0filler.py": "".join(f"import mod{i}\n" for i in range(edit_evidence.MAX_SIGNALS))})
        files, anchors, blobs = self.changed(base, head)
        # The cap is full of other files' signals, so signals() adds nothing from app.js whatever it
        # holds: main's signals, and only those.
        regular = edit_evidence.signals([f for f in files if f.path != "app.js"], anchors, blobs)
        self.assertEqual(len(regular), edit_evidence.MAX_SIGNALS)
        self.assertEqual(edit_evidence.signals(files, anchors, blobs), regular)
        # Read on its own, app.js gives both requires as main's regular signals: a named function is
        # another scope, and so is the top level. Neither is offered as a supplement.
        file = next(f for f in files if f.path == "app.js")
        deferred = []
        self.assertEqual([signal for signal in edit_evidence.signals_of(file, edit_evidence.hunks(file), anchors["app.js"],
                                                                       blobs, None, deferred) if signal is not None],
                         [("import", "app.js", "./config", ""), ("import", "app.js", "./other", "")])
        self.assertEqual(edit_evidence.supplements_of(*deferred[0]), [])

    def test_a_supplement_offers_no_more_names_of_one_statement_than_a_regular_import(self):
        first = 'describe("a", () => {\n  const c = require("./config");\n});\n'
        second = 'describe("b", () => {\n  const { a, b, c, d, e } = require("./config");\n});\n'
        base = self.commit({"config.js": "export const a = 1;\n", "app.js": first})
        head = self.commit({"app.js": first + second})
        self.assertEqual([signal[2:] for signal in edit_evidence.signals(*self.changed(base, head))],
                         [("./config", "a"), ("./config", "b"), ("./config", "c")])

    def test_removed_lines_are_read_lazily_and_supplements_are_dropped_at_the_deadline(self):
        first, second = self.callback("a"), self.callback("b")
        base = self.commit({"config.js": "export const a = 1;\n", "app.js": first, "use.py": "import before\n"})
        head = self.commit({"app.js": first + second, "use.py": "from lib import calculate\n"})
        shown, anchors, blobs = self.changed(base, head)
        # Thousands of changed code files the prompt shows none of are not parsed at all: their removed
        # lines are read from the patch text, and only once a supplement asks.
        unshown = [source.File(f"u{i}.js", "@@ -1 +1 @@\n-const c = require(\"./x\");\n+const c = 1;\n", "modified")
                   for i in range(2000)]
        files = unshown + shown
        with patch.object(edit_evidence, "hunks", wraps=edit_evidence.hunks) as parsed, \
                patch.object(edit_evidence, "removed_modules", wraps=edit_evidence.removed_modules) as scanned:
            found = edit_evidence.signals(files, anchors, blobs)
        self.assertEqual([signal[2:] for signal in found], [("lib", "calculate"), ("./config", "")])
        self.assertEqual(sorted(call.args[0].path for call in parsed.call_args_list), ["app.js", "use.py"])
        self.assertEqual(scanned.call_count, 1)
        # When the deadline passes during that scan, the supplements are dropped and nothing else changes.
        with patch.object(edit_evidence, "removed_modules", return_value=None):
            self.assertEqual([signal[2:] for signal in edit_evidence.signals(files, anchors, blobs)], [("lib", "calculate")])

    def test_thousands_of_sibling_callbacks_cost_one_bisect_each(self):
        size = 2500  # Two one-line callbacks per module: the head stays under the blob size limit.
        # Every module is already imported by an older anonymous callback, so main's pass skips each
        # require() without a bisect, and the supplement pass reads all of them: one bisect per callback.
        seeds = "".join(f'it("s{i}",()=>{{require("./m{i}");}});\n' for i in range(size))
        added = "".join(f'it("t{i}",()=>{{require("./m{i}");}});\n' for i in range(size))
        base = self.commit({"app.js": seeds})
        head = self.commit({"app.js": seeds + added})
        files, anchors, blobs = self.changed(base, head)
        self.assertLess(len((self.repo / "app.js").read_bytes()), 200_000)  # Else the head blob is not read at all.
        with patch.object(edit_evidence, "bisect_left", wraps=edit_evidence.bisect_left) as searched:
            started = edit_evidence.time.monotonic()
            found = edit_evidence.signals(files, anchors, blobs)
            elapsed = edit_evidence.time.monotonic() - started
        self.assertEqual(found, [("import", "app.js", f"./m{i}", "") for i in range(edit_evidence.MAX_SIGNALS)])
        # One bisect per require() in the file. Each of the 2 * size callbacks takes one: the old ones
        # too, since an import the base knows in this scope may still be a new callback's, so only the
        # added-whole check, not a lookup, sets an old callback apart.
        self.assertEqual(searched.call_count, 2 * size)
        self.assertLess(elapsed, 5)  # Loose: a guard against a quadratic walk, not a measurement.

    def test_a_symbolic_link_is_not_taken_for_a_module_by_its_name(self):
        # What a link is depends on its target, which is not read: a link to the package looked for, and
        # one to a shell script, hide nothing.
        base = self.commit({"main.py": "pass\n", "src/utils/__init__.py": "", "src/utils/money.py": "def charge(): pass\n",
                            "bin/job.py": "pass\n", "scripts/tools.sh": "#!/bin/sh\n", "tools.py": "def run(): pass\n"})
        (self.repo/"utils").symlink_to("src/utils")
        (self.repo/"bin/tools").symlink_to("../scripts/tools.sh")
        head = self.commit({"main.py": "from utils.money import charge\n", "bin/job.py": "from tools import run\n"})
        self.assertEqual([self.git("ls-files", "-s", name).split()[0] for name in ("utils", "bin/tools")], ["120000"] * 2)
        self.assertEqual(self.evidence(base, head), ["Import target tools.py:1: def run(): pass",
                                                     "Import target src/utils/money.py:1: def charge(): pass"])
        guarded = "def load(path):\n    if not path:\n        return\n    return read(path)\n"
        base = self.commit({"app/config.py": guarded, "docs/notes.md": "notes\n", "jobs/run.py": "pass\n"})
        (self.repo/"jobs/app").symlink_to("../docs")
        head = self.commit({"app/config.py": "def load(path):\n    return read(path)\n",
                            "jobs/run.py": "from app.config import load\ncfg = load(name)\n"})
        self.assertEqual(self.evidence(base, head, shown="app/config.py"), ["Possible caller jobs/run.py:2: cfg = load(name)"])

    def test_the_block_index_gives_what_a_scan_of_the_blocks_gives(self):
        nearby = edit_evidence.NEARBY

        def scanned(guard, chain, block, base, head, start, end, at, shown):
            """nearby_guard as a scan of every block of the scope for every hunk, which the index replaced."""
            scope = edit_evidence.head_scope(chain, head)
            if scope is None or edit_evidence.head_scope(chain, base) is not (chain[-1] if chain else base.tree):
                return None
            if block is (chain[-1].body if chain else base.tree.body):
                target = scope.body
            else:
                blocks = list({id(holder): holder for item, inner, holder in edit_evidence.statements(scope)
                               if not inner and item.col_offset == guard.col_offset}.values())
                code = [number for number, line in enumerate(head.lines, 1) if line.strip() and not line.lstrip().startswith("#")]
                spot = bisect_right(code, at)
                before, after = code[spot - 1] if spot else 0, code[spot] if spot < len(code) else at + 1
                around = [holder for holder in blocks if holder[0].lineno <= after and before <= holder[-1].end_lineno]
                if not around:
                    return None
                target = min(around, key=lambda holder: holder[-1].end_lineno - holder[0].lineno)
            candidates = [item.lineno for item in target if isinstance(item, edit_evidence.GUARDS)
                          and start - nearby <= item.lineno <= end + nearby and item.lineno not in shown]
            return min(candidates, key=lambda line: (max(start - line, line - end, 0), line), default=None)
        sources = [
            # Loops side by side, one ending on the line before the next starts; a def between them
            # whose body stands at the loops' column; a block inside a block at one column.
            "def f(xs):\n    for a in xs:\n        if a:\n            continue\n        b = 1\n    for c in xs:\n        if c:\n"
            "            break\n        d = 2\n    def inner(y):\n        if y:\n            return 1\n        for e in y:\n"
            "            assert e\n            g = 3\n        return 2\n    while xs:\n        assert xs\n        h = 4\n"
            "        if h:\n            raise ValueError(h)\n        for i in xs:\n            if i:\n                continue\n"
            "        j = 5\n        if j:\n            return j\n",
            # Two guards as far from a line between them, and guards farther from each other than NEARBY.
            "def f(x):\n    for i in x:\n        if i:\n            continue\n" + "        a = 1\n" * 3 + "        assert i\n"
            + "        b = 2\n" * (nearby + 2) + "        if i > 1:\n            break\n" + "        c = 3\n" * (2 * nearby + 3)
            + "        assert x\n",
            # Statement lists over the very same lines, a body that starts on a line that begins like
            # a comment, and blank and comment lines at the edges of blocks.
            'def f(x):\n    for i in x:\n        if x: y = """a\nb\n""";    w = 2\n        assert i\n\n        # note\n'
            '    for j in x:\n        for k in """a\n#bc""": pass\n        assert j\n        # end\n\n    while x:\n'
            '        for m in x: assert m; n = """a\nb\n""";    o = 2\n        assert x\n',
        ]
        calls = answers = 0
        for source in sources:
            base, head = edit_evidence.parse("m.py", source), edit_evidence.parse("m.py", source)
            total = len(head.lines)
            for line, (guard, chain, block) in edit_evidence.guards(base).items():
                for at in range(total + 2):
                    for start, end in ((max(1, at), max(1, at)), (max(1, at - 3), at + 3), (max(1, at - nearby), at + 1)):
                        for shown in (set(), set(range(start, end + 1))):
                            found = edit_evidence.nearby_guard(guard, chain, block, base, head, start, end, at, shown)
                            self.assertEqual(found, scanned(guard, chain, block, base, head, start, end, at, shown),
                                             (source, line, at, start, end))
                            calls, answers = calls + 1, answers + (found is not None)
        self.assertGreater(calls, 3000)
        self.assertGreater(answers, 500)

    def test_two_blocks_at_one_column_over_the_same_lines_give_the_outer_one(self):
        # A one-line compound statement whose body goes on, after a string of several lines and a
        # semicolon, at the statement's own column: its body and the list it is in are two statement
        # lists at one column over the same lines. The guard removed below them stood in the outer one.
        tail = ' y = """a\nb\nc\nd\n""";    w = 2\n{}    return x\n'
        outer = "def f(x):\n    for i in x:\n        if x:" + tail
        base = self.commit({"m.py": outer.format("        assert i\n")})
        head = self.commit({"m.py": outer.format("")})
        self.assertEqual(self.evidence(base, head), ['Nearby guard m.py:3: if x: y = """a'])
        # And the inner one's guard is not near it.
        inner = "def f(x):\n    while x:\n        for i in x: assert i;" + tail
        base = self.commit({"m.py": inner.format("        assert x\n")})
        head = self.commit({"m.py": inner.format("")})
        self.assertEqual(self.evidence(base, head), [])

    def test_the_guards_near_a_hunk_are_those_a_scan_of_the_block_found(self):
        # A guard exactly NEARBY lines above the hunk is near it; one line farther is not.
        def body(filler, removed):
            return ("def f(x):\n    if x.keep:\n        return 0\n" + "    a = 1\n" * filler
                    + ("    if x.gone:\n        return 1\n" if removed else "") + "    b = 2\n" * 6)
        shown = []
        for filler in (edit_evidence.NEARBY + 1, edit_evidence.NEARBY + 2):
            base = self.commit({"app.py": body(filler, True)})
            head = self.commit({"app.py": body(filler, False)})
            start = local_change(self.repo, base, head).files[0]
            shown.append((edit_evidence.hunks(start)[0].target_start - 2, self.evidence(base, head)))
        self.assertEqual(shown, [(edit_evidence.NEARBY, ["Nearby guard app.py:2: if x.keep:"]), (edit_evidence.NEARBY + 1, [])])
        # An elif is no guard of the block its if is in, and the else part that holds it is a block, as before:
        # a removed elif, and a guard removed below a chain, show nothing of the chain or of the block around it.
        chain = "def kind(x):\n    if x.a:\n" + "        a = 1\n" * 5 + "{}    elif x.c:\n        return 3\n"
        base = self.commit({"app.py": chain.format("    elif x.b:\n        return 2\n")})
        head = self.commit({"app.py": chain.format("")})
        self.assertEqual(self.evidence(base, head), [])
        loop = ("def sync(items):\n    for item in items:\n        assert item.ready\n" + "        a = 1\n" * 5
                + "        if item.a:\n            p()\n        elif item.b:\n            q()\n{}" + "        b = 2\n" * 6)
        base = self.commit({"app.py": loop.format("        if item.gone:\n            continue\n")})
        head = self.commit({"app.py": loop.format("")})
        self.assertEqual(self.evidence(base, head), [])
        # A block whose first statement stands on a line that begins like a comment (the end of a
        # string of several lines) is a block all the same, and the smallest around the hunk.
        text = ('def f(x):\n    for i in x:\n        for j in """a\n#bc""": pass\n{}' + "        a = 1\n" * 4 + "        assert x\n")
        base = self.commit({"m.py": text.format("        if i:\n            continue\n")})
        head = self.commit({"m.py": text.format("")})
        self.assertEqual(self.evidence(base, head), [])


if __name__ == "__main__":
    unittest.main()
