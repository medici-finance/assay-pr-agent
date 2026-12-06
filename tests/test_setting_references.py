import ast
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from dataclasses import replace
from unittest.mock import patch

from cursor_pr import cli, poll, publication, setting_references
from cursor_pr.source import File, local_change
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


class SettingReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.root = self.temp / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("app.py", 'import os\na = os.getenv("OLD_SETTING")\nb = os.environ["OLD_SETTING"]\n')
        self.write("adapter.py", 'import os\nc = os.environ.get("OLD_SETTING")\n')
        self.write("unrelated.py", 'import os\nlog = "OLD_SETTING"\nvalue = os.getenv("ANOTHER_SETTING")\n')
        self.base = self.commit("base")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.head = self.commit("rename")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=self.root, text=True).strip()

    def write(self, path, text):
        (self.root / path).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def scan(self, head=None):
        change = local_change(self.root, self.base, head or self.head)
        return setting_references.scan(self.root, change.head, change.files, base_root=self.root, base=self.base)

    def test_groups_three_immutable_uses_and_keeps_identity_after_line_shift(self):
        self.write("adapter.py", 'import os\nc = os.environ.get("UNCOMMITTED_SETTING")\n')
        result = self.scan()
        group, = result["groups"]
        self.assertEqual((4, 0, 3), (result["checked"], result["skipped"], group["reference_count"]))
        self.assertEqual([("adapter.py", 2), ("app.py", 2), ("app.py", 3)],
                         [(row["path"], row["line"]) for row in group["references"]])
        self.write("adapter.py", '# Inserted after the first review\nimport os\nc = os.environ.get("OLD_SETTING")\n')
        self.write("settings.py", '# Heading\nimport os\nos.environ.setdefault("new_setting", "off")\n')
        shifted, = self.scan(self.commit("shift lines"))["groups"]
        self.assertEqual(group["id"], shifted["id"])
        self.assertEqual(shifted["new"], "new_setting")
        self.assertEqual((3, 3), (shifted["line"], shifted["references"][0]["line"]))

    def test_reports_bounded_or_ambiguous_files(self):
        self.write("shadowed.py", 'import os\ndef lookup(os):\n    return os.getenv("OLD_SETTING")\n')
        self.write("syntax.py", 'def )\n')
        (self.root / "linked.py").symlink_to("adapter.py")
        head = self.commit("unsupported inputs")
        result = self.scan(head)
        self.assertEqual(["linked.py", "shadowed.py", "syntax.py"],
                         [row["path"] for row in result["skipped_paths"]])
        self.assertEqual(3, result["groups"][0]["reference_count"])

        with patch.object(setting_references, "MAX_FILES", 2), patch.object(setting_references, "MAX_LOCATIONS", 1):
            limited = self.scan(head)
        self.assertEqual((2, 5), (limited["checked"], limited["skipped"]))
        group, = limited["groups"]
        self.assertEqual((3, 1), (group["reference_count"], len(group["references"])))
        self.assertEqual([], setting_references.continuity(limited))

    def test_head_search_limit_is_disclosed_beyond_the_listed_skips(self):
        for index in range(12):
            self.write(f"bad{index:02}.py", "def )\n")
        self.write("zz_late.py", 'import os\nvalue = os.getenv("OLD_SETTING")\n')
        head = self.commit("many unparsable files before the limit")
        with patch.object(setting_references, "MAX_FILES", 13):
            report = self.scan(head)
        self.assertTrue(report["search_limited"])
        self.assertNotIn("file or time limit reached", [row["reason"] for row in report["skipped_paths"]])
        self.assertIn("head search stopped at its file or time limit", "\n".join(setting_references.summary(report)))

    def test_unsearched_competing_default_cannot_block_a_later_repair(self):
        self.write("zz_settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "worker")\n')
        head = self.commit("separate default outside the bounded search")
        with patch.object(setting_references, "MAX_FILES", 4):
            report = self.scan(head)
        self.assertEqual(3, report["groups"][0]["reference_count"])
        self.assertEqual(1, report["skipped"])
        self.assertIn("skipped 1 paths", "\n".join(setting_references.summary(report)))
        self.assertEqual([], setting_references.continuity(report))

    def test_a_different_default_does_not_pair_two_settings(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "on")\n')
        self.assertIsNone(self.scan(self.commit("also change default")))

    def test_nested_and_ambiguous_imports_are_disclosed(self):
        self.write("conditional.py", 'if True:\n    import os\nvalue = os.getenv("OLD_SETTING")\n')
        self.write("inner.py", 'def read():\n    import os\n    return os.getenv("OLD_SETTING")\n')
        self.write("replacement.py", 'import other as os\nvalue = os.getenv("OLD_SETTING")\n')
        report = self.scan(self.commit("out-of-scope import conditions"))
        self.assertEqual(["conditional.py", "inner.py", "replacement.py"],
                         [row["path"] for row in report["skipped_paths"]])
        self.assertEqual(3, report["groups"][0]["reference_count"])

    def test_aliased_environment_imports_are_skipped_not_searched_as_empty(self):
        for name, source in (("aliased.py", 'import os as _os\n_os.environ.setdefault("OLD_SETTING", "worker")\n'),
                             ("from_environ.py", 'from os import environ\nenviron.setdefault("OLD_SETTING", "worker")\n'),
                             ("from_getenv.py", 'from os import getenv\nvalue = getenv("OLD_SETTING")\n')):
            with self.subTest(name=name):
                self.write(name, source)
                report = self.scan(self.commit(f"aliased lookup in {name}"))
                self.assertIn(name, [row["path"] for row in report["skipped_paths"]])
                self.assertEqual([], setting_references.continuity(report))
                (self.root / name).unlink()

    def test_unparsed_declaration_patch_is_disclosed_without_a_group(self):
        change = local_change(self.root, self.base, self.head)
        broken = [File(file.path, "not a patch os.environ.setdefault(", file.status) for file in change.files]
        report = setting_references.scan(self.root, self.head, broken, base_root=self.root, base=self.base)
        self.assertEqual(([], 1), (report["groups"], report["unavailable_patches"]))
        self.assertIn("Could not inspect 1 changed Python patches", "\n".join(setting_references.summary(report)))

    def test_unlisted_head_tree_does_not_report_zero_reads(self):
        with patch.object(setting_references, "command_prefix", return_value=None):
            report = self.scan()
        group, = report["groups"]
        self.assertIn("head tree could not be listed", group["ambiguous"])
        summary = "\n".join(setting_references.summary(report))
        self.assertNotIn("Located 0 direct reads", summary)
        self.assertEqual([], setting_references.continuity(report))

    def test_second_environment_default_leaves_references_ungrouped(self):
        for definition in ('os.environ.setdefault("OLD_SETTING", "off")\n',
                           'value = os.environ.setdefault("OLD_SETTING", "off")\n',
                           'if DEBUG:\n    os.environ.setdefault(key="OLD_SETTING", default="off")\n'):
            with self.subTest(definition=definition):
                self.write("second.py", "import os\n" + definition)
                report = self.scan(self.commit("separate app still uses old setting"))
                group, = report["groups"]
                self.assertEqual((0, []), (group["reference_count"], group["references"]))
                self.assertIn("another default", group["ambiguous"])
                self.assertIn("Reads left ungrouped", "\n".join(setting_references.summary(report)))

    def test_detects_keyword_and_augmented_reads_but_does_not_count_plain_writes(self):
        self.write("extra.py", 'import os\n'
                   'value = os.getenv(key="OLD_SETTING", default="off")\n'
                   'current = os.environ.get(key="OLD_SETTING")\n'
                   'os.environ["OLD_SETTING"] += "-mode"\n'
                   'os.environ["OLD_SETTING"] = "on"\n')
        report = self.scan(self.commit("keyword and read-write lookups"))
        refs = report["groups"][0]["references"]
        self.assertEqual([2, 3, 4], [ref["line"] for ref in refs if ref["path"] == "extra.py"])

    def test_counts_distinct_reads_on_one_line(self):
        line = 'value = (os.getenv("OLD_SETTING"), os.environ["OLD_SETTING"])'
        self.write("app.py", f"import os\n{line}\n")
        report = self.scan(self.commit("place both reads on the same line"))
        group, = report["groups"]
        first = line.index('"OLD_SETTING"')
        second = line.index('"OLD_SETTING"', first + 1)
        columns = [first + 1, second + 1]
        self.assertEqual(3, group["reference_count"])
        self.assertEqual(columns, [ref["column"] for ref in group["references"] if ref["path"] == "app.py"])
        summary = "\n".join(setting_references.summary(report))
        for column in columns:
            self.assertIn(f":2:{column}.", summary)

    def test_same_line_columns_count_characters_after_non_ascii_text(self):
        line = 'note = "\u00e9\u00e9"; value = (os.getenv("OLD_SETTING"), os.environ["OLD_SETTING"])'
        self.write("app.py", f"import os\n{line}\n")
        report = self.scan(self.commit("non-ASCII text before two reads"))
        first = line.index('"OLD_SETTING"')
        second = line.index('"OLD_SETTING"', first + 1)
        self.assertEqual([first + 1, second + 1],
                         [ref["column"] for ref in report["groups"][0]["references"] if ref["path"] == "app.py"])

    def test_many_reads_on_one_line_convert_only_retained_columns(self):
        reads = ", ".join(['os.getenv("OLD_SETTING")'] * 10000 + ['os.getenv("OTHER")'] * 10000)
        self.write("generated.py", f"import os\nvalues = ({reads})\n")
        head = self.commit("generated lookups on one line")
        original = setting_references.character_column
        with patch.object(setting_references, "MAX_BYTES", 1024 * 1024), \
                patch.object(setting_references, "character_column", side_effect=original) as convert:
            report = self.scan(head)
        group, = report["groups"]
        self.assertEqual(10003, group["reference_count"])
        self.assertLessEqual(convert.call_count, setting_references.MAX_LOCATIONS)
        self.assertEqual(len("values = (os.getenv(") + 1,
                         next(ref["column"] for ref in group["references"] if ref["path"] == "generated.py"))

    def test_scan_deadline_fires_inside_a_file_walk(self):
        tree = ast.parse("import os\n" + "value = os.getenv('OLD_SETTING')\n" * 2000)
        self.assertIsNone(setting_references.file_reads(tree.body, {"OLD_SETTING"}, time.monotonic() - 1))
        declared, locations = setting_references.file_reads(tree.body, {"OLD_SETTING"}, time.monotonic() + 60)
        self.assertEqual(2000, len(locations["OLD_SETTING"]))
        with patch.object(setting_references, "file_reads",
                          side_effect=lambda body, keys, deadline: None):
            report = self.scan()
        self.assertTrue(report["skipped_paths"])
        self.assertEqual({"file or time limit reached"}, {row["reason"] for row in report["skipped_paths"]})
        self.assertEqual(0, report["groups"][0]["reference_count"])
        self.assertEqual([], setting_references.continuity(report))

    def test_multiline_key_span_and_literal_only_repair(self):
        self.write("extra.py", 'import os\nvalue = os.getenv(\n    "OLD_"\n    "SETTING",\n)\n')
        head = self.commit("read with a multiline key")
        group, = setting_references.continuity(self.scan(head))
        self.assertIn({"path": "extra.py", "line": 3, "end_line": 4}, group["references"])
        self.assertIn({"path": "app.py", "line": 2}, group["references"])
        self.write("extra.py", 'import os\nvalue = os.getenv(\n    "OLD_"\n    "OTHER",\n)\n')
        repaired = self.commit("replace the second part of the key")
        self.assertEqual({group["id"]},
                         setting_references.resolved_groups([group], self.root, head, repaired, "extra.py"))

    def test_discovery_limits_finish_before_parsing_hunks(self):
        limits = ("MAX_CHANGED_FILES", "MAX_PATCH_BYTES", "MAX_REQUEST_PATCH_BYTES", "SCAN_SECONDS")
        for limit in limits:
            with self.subTest(limit=limit), patch.object(setting_references, limit, 0), \
                    patch.object(setting_references, "hunks") as hunks:
                report = self.scan()
                self.assertIn("limit", report["reason"])
                self.assertEqual([], report["groups"])
                hunks.assert_not_called()

    def test_discovery_limits_stay_silent_without_a_changed_declaration(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("app.py", 'import os\na = os.getenv("OLD_SETTING")\n')
        head = self.commit("change a read only")
        for limit in ("MAX_CHANGED_FILES", "MAX_PATCH_BYTES", "MAX_REQUEST_PATCH_BYTES", "SCAN_SECONDS"):
            with self.subTest(limit=limit), patch.object(setting_references, limit, 0):
                self.assertIsNone(self.scan(head))

    def test_assigned_os_without_an_import_is_skipped(self):
        self.write("assigned.py", 'os = __import__("os")\nos.environ.setdefault("OLD_SETTING", "worker")\n')
        report = self.scan(self.commit("bind os by assignment"))
        self.assertEqual(["assigned.py"], [row["path"] for row in report["skipped_paths"]])
        self.assertEqual([], setting_references.continuity(report))

    def test_verified_text_free_change_is_not_an_unavailable_patch(self):
        change = local_change(self.root, self.base, self.head)
        moved = File("moved.py", "", "renamed", True, previous="adapter.py", known_no_text=True)
        missing = File("lost.py", "", "modified", True)
        report = setting_references.scan(self.root, self.head, [*change.files, moved],
                                         base_root=self.root, base=self.base)
        self.assertNotIn("unavailable_patches", report)
        report = setting_references.scan(self.root, self.head, [*change.files, missing],
                                         base_root=self.root, base=self.base)
        self.assertEqual(1, report["unavailable_patches"])

    def test_unrecognized_change_status_leaves_groups_ungrouped(self):
        change = local_change(self.root, self.base, self.head)
        for status in ("changed", "copied", "T"):
            with self.subTest(status=status):
                other = File("adapter.py", "@@ -1 +1 @@\n-x\n+y\n", status)
                report = setting_references.scan(self.root, self.head, [*change.files, other],
                                                 base_root=self.root, base=self.base)
                group, = report["groups"]
                self.assertEqual(1, report["unavailable_old_sources"])
                self.assertIn("unavailable old Python sources", group["ambiguous"])
                self.assertEqual([], setting_references.continuity(report))

    def test_bom_and_coding_cookie_sources_are_searched(self):
        (self.root / "bom.py").write_bytes(b'\xef\xbb\xbfimport os\nvalue = os.getenv("OLD_SETTING")\n')
        (self.root / "latin.py").write_bytes(b'# -*- coding: latin-1 -*-\nimport os\n'
                                             b'note = "\xe9\xe9"; value = (os.getenv("OLD_SETTING"), os.environ["OLD_SETTING"])\n')
        report = self.scan(self.commit("BOM and latin-1 sources"))
        group, = report["groups"]
        self.assertEqual([], report["skipped_paths"])
        self.assertIn({"path": "bom.py", "line": 2}, group["references"])
        line = 'note = "\u00e9\u00e9"; value = (os.getenv("OLD_SETTING"), os.environ["OLD_SETTING"])'
        first = line.index('"OLD_SETTING"')
        self.assertEqual([first + 1, line.index('"OLD_SETTING"', first + 1) + 1],
                         [ref["column"] for ref in group["references"] if ref["path"] == "latin.py"])
        self.assertEqual(1, len(setting_references.continuity(report)))

    def test_moved_declaration_rename_is_disclosed(self):
        change = local_change(self.root, self.base, self.head)
        moved = [replace(file, status="renamed", previous=file.path) for file in change.files]
        report = setting_references.scan(self.root, self.head, moved, base_root=self.root, base=self.base)
        self.assertEqual(([], 1), (report["groups"], report["moved_declarations"]))
        self.assertIn("Did not group 1 declaration renames in moved Python files",
                      "\n".join(setting_references.summary(report)))

    def test_parser_warnings_neither_leak_nor_skip_a_file(self):
        self.write("pattern.py", 'import os, re\nPATTERN = re.compile("\\d+")\nvalue = os.getenv("OLD_SETTING")\n')
        head = self.commit("invalid escape in a searched file")
        stderr = io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stderr(stderr):
            warnings.simplefilter("error")
            report = self.scan(head)
        self.assertEqual([], report["skipped_paths"])
        self.assertIn({"path": "pattern.py", "line": 3}, report["groups"][0]["references"])
        self.assertEqual("", stderr.getvalue())

    def test_deleted_declaration_is_located_in_the_base_revision(self):
        self.write("other.py", 'import os\nos.environ.setdefault("OTHER_SETTING", "on")\n')
        self.base = self.commit("separate declaration file")
        (self.root / "other.py").unlink()
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        report = self.scan(self.commit("delete a declaration file"))
        self.assertEqual([{"path": "other.py", "line": 1, "base": True}], report["unpaired_locations"])
        self.assertIn("other.py `:1 in the base revision.", "\n".join(setting_references.summary(report)))

    def test_declaration_patch_rows_do_not_leak_parser_warnings(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "\\d+")\n')
        self.base = self.commit("pattern default")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "\\d+")\n')
        head = self.commit("rename pattern default")
        stderr = io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stderr(stderr):
            warnings.simplefilter("error")
            report = self.scan(head)
        self.assertEqual("NEW_SETTING", report["groups"][0]["new"])
        self.assertEqual("", stderr.getvalue())

    def test_parser_stack_overflow_is_a_skip_not_a_failed_review(self):
        nested = "-" * 8000 + "1"
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", "import os\n")
        self.base = self.commit("module that later gains a deep declaration")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.write("deep.py", f"import os\nvalue = {nested}\n")
        self.write("other.py", f'import os\nos.environ.setdefault("A", {nested})\n')
        report = self.scan(self.commit("parser stack overflow in a source and a declaration row"))
        self.assertIn({"path": "deep.py", "reason": "Python source could not be parsed"}, report["skipped_paths"])
        self.assertEqual(3, report["groups"][0]["reference_count"])

    def test_declaration_change_in_an_uncompared_status_is_disclosed(self):
        change = local_change(self.root, self.base, self.head)
        copied = [replace(file, status="copied") for file in change.files]
        report = setting_references.scan(self.root, self.head, copied, base_root=self.root, base=self.base)
        self.assertEqual(([], 1), (report["groups"], report["unavailable_patches"]))
        self.assertIn("Could not inspect 1 changed Python patches", "\n".join(setting_references.summary(report)))

    def test_deadline_spent_on_old_sources_is_reported_before_the_tree_listing(self):
        real, original = time.monotonic, setting_references.file_body
        state = {"calls": 0}

        def body(*args):
            result = original(*args)
            state["calls"] += 1
            return result

        clock = type("Clock", (), {"monotonic": staticmethod(
            lambda: real() + (1000 if state["calls"] >= 2 else 0))})
        with patch.object(setting_references, "time", clock), \
                patch.object(setting_references, "file_body", side_effect=body), \
                patch.object(setting_references, "command_prefix") as listing:
            report = self.scan()
        listing.assert_not_called()
        self.assertIn("time limit", report["reason"])
        self.assertIn("time limit", report["groups"][0]["ambiguous"])
        self.assertNotIn("Located 0", "\n".join(setting_references.summary(report)))

    def test_non_utf8_git_path_is_skipped_not_reported_with_replacements(self):
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, check=True, capture_output=True,
                              input=b'import os\nvalue = os.getenv("OLD_SETTING")\n').stdout.strip()
        subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=self.root, check=True,
                       input=b"100644 " + blob + b"\tbad\xff.py\0")
        # The path exists only in the index, so commit it without `add -A`.
        self.git("commit", "-qm", "tracked path with a non-UTF-8 byte")
        head = self.git("rev-parse", "HEAD")
        # Discovery uses the declaration change; the search reads the later head tree.
        change = local_change(self.root, self.base, self.head)
        report = setting_references.scan(self.root, head, change.files, base_root=self.root, base=self.base)
        group, = report["groups"]
        self.assertEqual(3, group["reference_count"])
        self.assertFalse(any("\ufffd" in ref["path"] for ref in group["references"]))
        self.assertIn({"path": "bad\\xff.py", "reason": "path is not valid UTF-8"}, report["skipped_paths"])
        self.assertEqual([], setting_references.continuity(report))

    def test_dotted_os_import_binds_os_for_the_search(self):
        self.write("dotted.py", 'import os.path\nvalue = os.getenv("OLD_SETTING")\n')
        self.write("both.py", 'import os, os.path\nvalue = os.environ["OLD_SETTING"]\n')
        self.write("rebound.py", 'import os.path as os\nvalue = os.getenv("OLD_SETTING")\n')
        report = self.scan(self.commit("dotted os imports"))
        group, = report["groups"]
        self.assertEqual(["rebound.py"], [row["path"] for row in report["skipped_paths"]])
        self.assertEqual(5, group["reference_count"])
        self.assertIn({"path": "dotted.py", "line": 2}, group["references"])

    def test_large_patch_without_a_declaration_does_not_use_the_patch_budget(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("generated.py", "import os\n" + "value = 1\n" * 50)
        self.base = self.commit("generated module")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.write("generated.py", "import os\n" + "value = 2\n" * 50)
        head = self.commit("regenerate and rename")
        files = local_change(self.root, self.base, head).files
        declaration = next(file for file in files if file.path == "settings.py")
        room = len(declaration.patch.encode("utf-8"))
        with patch.object(setting_references, "MAX_PATCH_BYTES", room), \
                patch.object(setting_references, "MAX_REQUEST_PATCH_BYTES", room):
            report = setting_references.scan(self.root, head, files, base_root=self.root, base=self.base)
        self.assertNotIn("reason", report)
        self.assertEqual(3, report["groups"][0]["reference_count"])

    def test_unrelated_paths_do_not_use_the_changed_python_file_limit(self):
        change = local_change(self.root, self.base, self.head)
        other_files = [File("file1.js", "patch", "M"), File("file2.js", "patch", "M")]
        with patch.object(setting_references, "MAX_CHANGED_FILES", 1):
            unrelated = setting_references.scan(self.root, self.head, other_files,
                                                base_root=self.root, base=self.base)
            combined = setting_references.scan(self.root, self.head, other_files + change.files,
                                               base_root=self.root, base=self.base)
        self.assertIsNone(unrelated)
        self.assertEqual(3, combined["groups"][0]["reference_count"])

    def test_multiple_renames_in_one_hunk_report_unpaired_coverage(self):
        self.write("settings.py", 'import os\n'
                   'os.environ.setdefault("OLD_SETTING", "off")\n'
                   'os.environ.setdefault("OLD_SECOND", "off")\n')
        self.base = self.commit("two potentially related defaults")
        self.write("settings.py", 'import os\n'
                   'os.environ.setdefault("NEW_SETTING", "off")\n'
                   'os.environ.setdefault("NEW_SECOND", "off")\n')
        report = self.scan(self.commit("change both names in one hunk"))
        self.assertEqual(1, report["unpaired_hunks"])
        self.assertEqual([{"path": "settings.py", "line": 1}], report["unpaired_locations"])
        self.assertEqual([], report["groups"])
        self.assertIn("Could not pair changed declarations", "\n".join(setting_references.summary(report)))

    def test_an_unpaired_declaration_hunk_blocks_grouping_otherwise_matching_old_key(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("OLD_SETTING", "on")\n'
                   'os.environ.setdefault("OLD_SECOND", "off")\n')
        self.base = self.commit("same old key in separate modules")
        self.write("settings.py", 'import os\nos.environ.setdefault("new_setting", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("WORKER_SETTING", "on")\n'
                   'os.environ.setdefault("NEW_SECOND", "off")\n')
        report = self.scan(self.commit("change one setting and a competing pair"))
        self.assertEqual(1, report["unpaired_hunks"])
        group, = report["groups"]
        self.assertIn("competing declaration changes", group["ambiguous"])
        self.assertEqual([], setting_references.continuity(report))

    def test_an_unpaired_hunk_blocks_grouping_when_its_old_source_has_no_os_import(self):
        # The old source contributes no counted default, so only the unpaired hunk's keys show the competitor.
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", 'os.environ.setdefault("OLD_SETTING", "on")\n'
                   'os.environ.setdefault("OLD_SECOND", "off")\n')
        self.base = self.commit("competing declarations without a direct os import")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.write("other.py", 'os.environ.setdefault("NEW_B", "on")\n'
                   'os.environ.setdefault("NEW_SECOND", "off")\n')
        report = self.scan(self.commit("rename to competing new keys"))
        self.assertEqual(1, report["unpaired_hunks"])
        group, = report["groups"]
        self.assertIn("competing declaration changes", group["ambiguous"])
        self.assertEqual((0, []), (group["reference_count"], group["references"]))
        self.assertEqual([], setting_references.continuity(report))

    def test_private_receipt_keeps_bounded_group_locations_without_turning_them_into_findings(self):
        result = self.scan()
        payload = dict(head=self.head, state="reviewed", findings=[], checks=[], setting_references=result)
        private = poll.private_result(json.dumps(payload), self.head)
        self.assertEqual([], private["findings"])
        group, = private["setting_groups"]
        self.assertEqual((3, 3), (group["reference_count"], len(group["references"])))

    def test_other_app_removal_or_changed_default_leaves_shared_old_key_ungrouped(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("OLD_SETTING", "worker")\n')
        self.base = self.commit("shared old key")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("WORKER_SETTING", "changed")\n')
        updated = self.scan(self.commit("competing changed default"))
        (self.root / "other.py").unlink()
        deleted = self.scan(self.commit("remove the other declaration"))
        for report in (updated, deleted):
            with self.subTest(report=report):
                group, = report["groups"]
                self.assertIn("competing declaration changes", group["ambiguous"])
                self.assertEqual([], group["references"])

    def test_rebound_environment_api_is_outside_known_lookup_scope(self):
        self.write("fake.py", 'import os\nos.getenv = lambda name: name\nvalue = os.getenv("OLD_SETTING")\n')
        self.write("lost.py", 'import os\ndel os.environ.get\nvalue = os.environ.get("OLD_SETTING")\n')
        report = self.scan(self.commit("replace imported environment helpers"))
        self.assertEqual([("fake.py", "the environment lookup API is reassigned or deleted"),
                          ("lost.py", "the environment lookup API is reassigned or deleted")],
                         [(row["path"], row["reason"]) for row in report["skipped_paths"]])
        self.assertEqual(3, report["groups"][0]["reference_count"])

    def test_moved_file_does_not_hide_a_competing_rename(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("OLD_SETTING", "worker")\n')
        self.base = self.commit("base before independent rename")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        (self.root / "other.py").unlink()
        self.write("worker.py", 'import os\nos.environ.setdefault("NEW_WORKER_SETTING", "worker")\n')
        head = self.commit("competing rename in a moved file")
        modified = next(file for file in local_change(self.root, self.base, head).files if file.path == "settings.py")
        moved = File("worker.py", '@@ -1,2 +1,2 @@\n import os\n-os.environ.setdefault("OLD_SETTING", "worker")\n'
                     '+os.environ.setdefault("NEW_WORKER_SETTING", "worker")\n', "renamed", previous="other.py")
        report = setting_references.scan(self.root, head, [modified, moved], base_root=self.root, base=self.base)
        group, = report["groups"]
        self.assertIn("competing declaration changes", group["ambiguous"])
        self.assertEqual([], group["references"])

    def test_legal_whitespace_does_not_hide_a_competing_declaration(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("worker.py", 'import os\nos . environ . setdefault (key="\\x4fLD_SETTING", value="worker")\n')
        self.base = self.commit("separate app uses the same key")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        self.write("worker.py", 'import os\nos . environ . setdefault (key="WORKER_SETTING", value="worker")\n')
        report = self.scan(self.commit("both apps rename the same key"))
        self.assertEqual(2, len(report["groups"]))
        self.assertTrue(all("ambiguous" in group for group in report["groups"]))
        self.assertEqual([], setting_references.continuity(report))

    def test_removed_assigned_declaration_is_still_a_competitor(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("worker.py", 'import os\nif enabled:\n    value = os.environ.setdefault(\n'
                   '        key="OLD_SETTING", value="worker")\n')
        self.base = self.commit("another app declares the same key in an assignment")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        (self.root / "worker.py").unlink()
        report = self.scan(self.commit("remove the other app declaration"))
        group, = report["groups"]
        self.assertIn("competing declaration changes", group["ambiguous"])
        self.assertEqual([], group["references"])
        self.assertEqual([], setting_references.continuity(report))

    def test_unavailable_old_side_leaves_possible_competing_declarations_unknown(self):
        self.write("settings.py", 'import os\nos.environ.setdefault("OLD_SETTING", "off")\n')
        self.write("other.py", 'import os\nos.environ.setdefault("OLD_SETTING", "worker")\n')
        self.base = self.commit("shared old setting")
        self.write("settings.py", 'import os\nos.environ.setdefault("NEW_SETTING", "off")\n')
        (self.root / "other.py").unlink()
        head = self.commit("remove the competing declaration")
        modified = next(file for file in local_change(self.root, self.base, head).files if file.path == "settings.py")
        for unavailable in (File("other.py", "", "deleted", absent=True),
                            File("worker.py", "", "renamed", absent=True, previous="other.py"),
                            File("other.py", 'os.environ.setdefault("OLD_SETTING", "worker")', "modified")):
            with self.subTest(status=unavailable.status):
                report = setting_references.scan(self.root, head, [modified, unavailable],
                                                 base_root=self.root, base=self.base)
                group, = report["groups"]
                self.assertEqual(1, report["unavailable_patches"])
                self.assertIn("competing declaration changes", group["ambiguous"])
                self.assertEqual([], group["references"])
                self.assertEqual([], setting_references.continuity(report))
                self.assertIn("Could not inspect 1 changed Python patches",
                              "\n".join(setting_references.summary(report)))
        unknown = File("worker.py", "", "renamed", absent=True, previous="missing.py")
        report = setting_references.scan(self.root, head, [modified, unknown], base_root=self.root, base=self.base)
        group, = report["groups"]
        self.assertEqual(1, report["unavailable_old_sources"])
        self.assertIn("unavailable old Python sources", group["ambiguous"])
        self.assertEqual([], setting_references.continuity(report))

    def test_comment_location_is_self_contained_and_normalizes_withheld_text(self):
        self.write("private\npath.py", 'import os\nvalue = os.getenv("OLD_SETTING")\n')
        report = self.scan(self.commit("another reader"))
        with patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": "private path.py"}):
            rows = setting_references.summary(report)
        reader = next(row for row in rows if "a withheld identifier" in row)
        self.assertIn("OLD_SETTING", reader)
        self.assertIn("NEW_SETTING", reader)
        self.assertNotIn("private path.py", "\n".join(rows))
        self.assertTrue(reader.startswith("- "))

    def test_review_and_comment_expose_advisory_without_provider(self):
        argv = ["cursor-review", "--repo", str(self.root), "--base", self.base,
                "--head", self.head, "--estimate"]
        env = {"REVIEW_STATE_DIR": str(self.temp / "state")}
        stream = io.StringIO()
        with patch.dict(os.environ, env), patch("sys.argv", argv), contextlib.redirect_stdout(stream), \
                patch.object(cli.engine, "invoke") as invoke:
            self.assertEqual(0, cli.main())
            invoke.assert_not_called()
        report = json.loads(stream.getvalue())
        self.assertEqual(3, report["setting_references"]["groups"][0]["reference_count"])

        posted = dict(report, state="reviewed")
        with seams.seam("post_comment", publication) as comment:
            cli.publish("group/repo#19", self.head, posted, state=self.temp / "state")
        body = comment.call_args.args[3]
        self.assertIn("Located 3 direct reads of the old name", body)
        self.assertIn("Examined 4 tracked Python files", body)
        self.assertNotIn("unrelated.py", body)

        stream = io.StringIO()
        with patch.dict(os.environ, env), patch("sys.argv", argv + ["--path", "settings.py"]), \
                contextlib.redirect_stdout(stream):
            self.assertEqual(0, cli.main())
        self.assertNotIn("setting_references", json.loads(stream.getvalue()))
