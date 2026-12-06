import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from cursor_pr import shepherd_repair as repair


class RepairTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        self.repo.joinpath("value.py").write_text("def value():\n    return 0\n")
        self.git("add", "value.py")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        self.repo.joinpath("value.py").write_text("def value():\n    return 1\n")
        self.git("commit", "-qam", "change")
        self.head = self.git("rev-parse", "HEAD").decode().strip()
        self.edit = dict(path="value.py", before="    return 1\n", after="    return 42\n")
        self.reserve = Mock(return_value=True)

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def propose(self, edit=None, *, reported=None, **kwargs):
        raw = json.dumps(dict(type="result", subtype="success", is_error=False,
                              result=json.dumps(self.edit if edit is None else edit), usage={"input_tokens": 99},
                              **({"modelUsage": reported} if reported else {})))

        def answer(prompt, model, anchors, *, timeout, parse):
            self.assertIn("return 1", prompt)
            self.assertEqual(timeout, 120)
            self.reserve.assert_called_once()
            return parse(raw, anchors)

        options = dict(base=self.base, head=self.head, evidence="Expected 42, got 1",
                       model="fixture", max_input_tokens=6000, reserve=self.reserve, allowed_paths=["value.py"])
        options.update(kwargs)
        with patch.object(repair.engine, "invoke", side_effect=answer) as self.invoke, \
                patch.object(repair.providers, "cursor_account"), patch.object(repair.engine, "tokens", return_value=200):
            return repair.propose(self.repo, **options)

    def test_proposal_applies_to_head_without_checkout_write(self):
        result = self.propose()
        self.assertEqual(("proposed", "value.py", 200, {"input_tokens": 99}),
                         (result.status, result.path, result.input_tokens, result.usage))
        self.assertIn(b"return 42\n", result.content)
        self.git("apply", "--check", "-", data=result.patch)
        self.assertEqual(b"", self.git("status", "--porcelain"))
        self.reserve.assert_called_once_with(200)

    def test_an_unavailable_provider_names_its_category(self):
        refusal = repair.engine.ModelFailure("Codex exited 1", category="provider-quota", detail="usage limit")
        options = dict(base=self.base, head=self.head, evidence="Expected 42, got 1",
                       model="fixture", max_input_tokens=6000, reserve=self.reserve, allowed_paths=["value.py"])
        with patch.object(repair.engine, "invoke", side_effect=refusal), \
                patch.object(repair.providers, "cursor_account"), patch.object(repair.engine, "tokens", return_value=200):
            result = repair.propose(self.repo, **options)
        self.assertEqual((result.status, result.failure), ("unavailable", ("provider-quota", "usage limit")))

    def test_a_proposal_names_the_models_the_provider_reported(self):
        self.assertEqual(self.propose().models, ())
        self.reserve.reset_mock()
        # Claude Code reports models in `modelUsage`; the provider is Claude for that call.
        with patch.dict("os.environ", {"REVIEW_PROVIDER": "claude"}):
            result = self.propose(reported={"claude-sonnet-5-5": {"inputTokens": 99}, "`bad`": {}})
        # A name that may not be published still ran: it is withheld whole as a custom model.
        self.assertEqual((result.status, result.models), ("proposed", ("claude-sonnet-5-5", "custom model")))

    def test_excluded_trigger_cannot_fund_edit_to_captured_companion(self):
        self.git("config", "core.filemode", "true")
        executable = self.repo / "entrypoint.py"
        executable.write_text("if changed\n    pass\n")
        executable.chmod(0o755)
        self.git("add", "entrypoint.py")
        self.git("commit", "-qm", "executable syntax error")
        self.head = self.git("rev-parse", "HEAD").decode().strip()
        opts = dict(allowed_paths=["entrypoint.py", "value.py"])

        sources, _ = repair.capture(self.repo, self.base, self.head, opts["allowed_paths"])
        self.assertEqual(set(sources), {"value.py"})
        result = self.propose(trigger_paths={"entrypoint.py"}, **opts)
        self.assertEqual(result.status, "needs-human")
        self.reserve.assert_not_called()
        self.invoke.assert_not_called()

        self.assertEqual(self.propose(trigger_paths={"value.py"}, **opts).status, "proposed")
        self.reserve.assert_called_once()

    def test_over_limit_and_exhausted_cumulative_budget(self):
        self.assertEqual("over-budget", self.propose(max_input_tokens=199).status)
        self.reserve.assert_not_called()
        self.invoke.assert_not_called()
        self.reserve.return_value = False
        self.assertEqual("over-budget", self.propose().status)
        self.reserve.assert_called_once_with(200)
        self.invoke.assert_not_called()

    def test_repetitive_source_produces_one_small_hunk(self):
        lines = ["def f():\n"] + ['    print("long repeating line for test")\n'] * 1080
        edit = dict(path="value.py", before=lines[0], after="def g():\n")
        result = repair.render(edit, {"value.py": (lines, [lines[0]])}, 200, None)
        self.assertEqual("proposed", result.status)
        self.assertLess(len(result.patch), 512)
        self.repo.joinpath("value.py").write_text("".join(lines))
        self.git("apply", "--check", "-", data=result.patch)

    def test_repetitive_source_fits_the_input_diff_limit(self):
        path = self.repo / "value.py"
        repeated = '    print("long repeating line for test")\n' * 1080
        path.write_text("def f():\n" + repeated)
        self.git("commit", "-qam", "long base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        path.write_text("def g():\n" + repeated)
        self.git("commit", "-qam", "change first line")
        head = self.git("rev-parse", "HEAD").decode().strip()
        _, patches = repair.capture(self.repo, base, head, ["value.py"])
        self.assertLess(len(patches["value.py"]), 512)

    def test_reads_bare_worker_checkout(self):
        bare = self.repo / "mirror.git"
        self.git("clone", "--bare", "--quiet", str(self.repo), str(bare))
        sources, _ = repair.capture(bare, self.base, self.head, ["value.py"])
        self.assertIn("value.py", sources)

    def test_result_stays_within_capture_limits(self):
        for lines in (["a\n"] + ["b\n"] * (repair.MAX_LINES - 1),
                      ["a\n", "b" * (repair.MAX_BLOB - 3) + "\n"]):
            with self.subTest(length=len(lines)):
                edit = dict(path="value.py", before="a\n", after="a\nc\n")
                result = repair.render(edit, {"value.py": (lines, [lines[0]])}, 20, None)
                self.assertEqual("needs-human", result.status)

    def test_capture_limits_multibyte_diff_by_bytes(self):
        for name in ("one.py", "two.py"):
            (self.repo / name).write_text("# " + "猫" * 9000 + "\n")
        self.git("add", "one.py", "two.py")
        self.git("commit", "-qm", "multi-file change")
        head = self.git("rev-parse", "HEAD").decode().strip()
        self.assertIsNone(repair.capture(self.repo, self.base, head, ["one.py", "two.py", "value.py"]))

    def test_unrelated_changes_cannot_exhaust_capture_limits(self):
        for index in range(40):
            (self.repo / f"other{index}.py").write_text(f"VALUE = {index}\n")
        self.repo.joinpath("value.py").write_text("def value():\n    return 2\n")
        self.git("add", ".")
        self.git("commit", "-qm", "wide change")
        head = self.git("rev-parse", "HEAD").decode().strip()
        sources, patches = repair.capture(self.repo, self.base, head, ["value.py"])
        self.assertEqual(list(sources), ["value.py"])
        self.assertEqual(list(patches), ["value.py"])

    def test_a_very_large_directory_replacing_an_allowlisted_file_cannot_block_another(self):
        (self.repo / "other.py").write_text("OTHER = 0\n")
        self.git("add", "other.py")
        self.git("commit", "-qm", "other")
        base = self.git("rev-parse", "HEAD").decode().strip()
        blob = self.git("hash-object", "-w", "--stdin", data=b"PART = 0\n").decode().strip()
        # More than 1 MiB of descendant names, built from objects without touching the filesystem.
        rows = "".join(f"100644 blob {blob}\tpart{index:06d}{'x' * 40}.py\n" for index in range(25_000))
        package = self.git("mktree", data=rows.encode()).decode().strip()
        other = self.git("hash-object", "-w", "--stdin", data=b"OTHER = 1\n").decode().strip()
        root = self.git("mktree", data=f"100644 blob {other}\tother.py\n040000 tree {package}\tvalue.py\n".encode())
        head = self.git("commit-tree", root.decode().strip(), "-p", base, "-m", "huge directory").decode().strip()
        self.git("update-ref", "HEAD", head)
        sources, patches = repair.capture(self.repo, base, head, ["value.py", "other.py"])
        self.assertEqual(list(sources), ["other.py"])
        self.assertEqual(list(patches), ["other.py"])

    def test_a_tree_with_duplicate_entries_fails_closed(self):
        first = bytes.fromhex(self.git("hash-object", "-w", "--stdin", data=b"A = 1\n").decode().strip())
        second = bytes.fromhex(self.git("hash-object", "-w", "--stdin", data=b"A = 2\n").decode().strip())
        raw = b"100644 value.py\0" + first + b"100644 value.py\0" + second
        tree = self.git("hash-object", "-t", "tree", "-w", "--literally", "--stdin", data=raw).decode().strip()
        head = self.git("commit-tree", tree, "-p", self.head, "-m", "duplicate").decode().strip()
        self.git("update-ref", "HEAD", head)
        self.assertIsNone(repair.capture(self.repo, self.base, head, ["value.py", "other.py"]))

    def test_a_file_that_loses_its_executable_bit_and_changes_stays_repairable(self):
        self.git("update-index", "--chmod=+x", "value.py")
        self.git("commit", "-qm", "executable")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.repo.joinpath("value.py").write_text("def value():\n    return 5\n")
        self.git("add", "value.py")
        self.git("update-index", "--chmod=-x", "value.py")
        self.git("commit", "-qm", "regular again")
        head = self.git("rev-parse", "HEAD").decode().strip()
        sources, patches = repair.capture(self.repo, base, head, ["value.py"])
        self.assertEqual(list(sources), ["value.py"])
        self.assertIn("+    return 5", patches["value.py"])

    def test_environment_pathspec_settings_do_not_change_the_capture(self):
        # The other settings already make ls-tree refuse its pathspec, which fails closed.
        for name in ("GIT_LITERAL_PATHSPECS", "GIT_NOGLOB_PATHSPECS"):
            with self.subTest(setting=name), patch.dict("os.environ", {name: "1"}):
                sources, patches = repair.capture(self.repo, self.base, self.head, ["value.py"])
                self.assertEqual(list(sources), ["value.py"])

    def test_directory_replaced_by_a_file_keeps_only_that_file_in_its_diff(self):
        self.git("rm", "-q", "value.py")
        (self.repo / "value.py").mkdir()
        for index in range(3):
            (self.repo / "value.py" / f"part{index}.py").write_text(f"PART = {index}\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "directory")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("rm", "-rq", "value.py")
        (self.repo / "value.py").write_text("def value():\n    return 3\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "file again")
        head = self.git("rev-parse", "HEAD").decode().strip()
        sources, patches = repair.capture(self.repo, base, head, ["value.py"])
        self.assertEqual(list(sources), ["value.py"])
        self.assertNotIn("part0", patches["value.py"])

    def test_allowlisted_file_inside_an_allowlisted_name_is_not_excluded(self):
        self.git("rm", "-q", "value.py")
        (self.repo / "value.py").mkdir()
        (self.repo / "value.py" / "mod.py").write_text("MOD = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "package")
        head = self.git("rev-parse", "HEAD").decode().strip()
        sources, _ = repair.capture(self.repo, self.base, head, ["value.py", "value.py/mod.py"])
        self.assertEqual(list(sources), ["value.py/mod.py"])

    def test_nested_allowlist_neither_leaks_siblings_nor_lets_descendants_fill_limits(self):
        allow = ["value.py", "value.py/mod.py"]
        self.git("rm", "-q", "value.py")
        (self.repo / "value.py").mkdir()
        (self.repo / "value.py" / "mod.py").write_text("MOD = 1\n")
        for index in range(40):
            (self.repo / "value.py" / f"secret{index}.py").write_text(f"SECRET = {index}\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "package")
        package = self.git("rev-parse", "HEAD").decode().strip()
        sources, _ = repair.capture(self.repo, self.base, package, allow)
        self.assertEqual(list(sources), ["value.py/mod.py"])
        self.git("rm", "-rq", "value.py")
        (self.repo / "value.py").write_text("def value():\n    return 4\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "module again")
        module = self.git("rev-parse", "HEAD").decode().strip()
        sources, patches = repair.capture(self.repo, package, module, allow)
        self.assertEqual(list(sources), ["value.py"])
        self.assertNotIn("SECRET", patches["value.py"])

    def test_explicit_source_allowlist_is_required(self):
        for allowed_paths in ([], ["other.py"], ["*.py"], "value.py", None):
            self.assertEqual("needs-human", self.propose(allowed_paths=allowed_paths).status)
            self.invoke.assert_not_called()
            self.reserve.assert_not_called()

    def test_blank_context_cannot_target_an_unshown_occurrence(self):
        self.git("config", "diff.suppressBlankEmpty", "true")
        source = self.repo / "value.py"
        content = "first()\n\nsecond()\nthird()\n" + "more()\n" * 11 + "first()\nsecond()\n"
        source.write_text(content)
        self.git("commit", "-qam", "base with blank context")
        base = self.git("rev-parse", "HEAD").decode().strip()
        source.write_text(content.replace("third()", "new()"))
        self.git("commit", "-qam", "change")
        head = self.git("rev-parse", "HEAD").decode().strip()
        sources, _ = repair.capture(self.repo, base, head, ["value.py"])
        edit = dict(path="value.py", before="first()\nsecond()\n", after="elsewhere()\n")
        self.assertEqual("needs-human", repair.render(edit, sources, 20, None).status)

    def test_wrong_head_does_not_spend(self):
        self.assertEqual("needs-human", self.propose(head=self.base).status)
        self.reserve.assert_not_called()
        self.invoke.assert_not_called()

    def test_can_only_replace_unique_visible_whole_lines(self):
        for update in (dict(before="return 1\n"), dict(path="../value.py"),
                       dict(before="    return 0\n"), dict(after="oops\0\n"), dict(after="oops")):
            with self.subTest(update=update):
                self.reserve.reset_mock()
                result = self.propose(self.edit | update)
                self.assertEqual(("needs-human", b""), (result.status, result.patch))
        edit = self.edit | dict(before="    return 1\n")
        before = "    return 1\n" * 2
        outside = repair.render(edit, {"value.py": (before.splitlines(True), [before])}, 10, None)
        self.assertEqual("needs-human", outside.status)
        outside = repair.render(edit, {"value.py": ([edit["before"]], ["elsewhere\n"])}, 10, None)
        self.assertEqual("needs-human", outside.status)

    def test_rejected_paths_never_reach_model(self):
        for path in (".github/workflows/job.py", ".git/config", "test_value.py", "value.lock",
                     "ci/tasks.py", "setup.py", "crate/build.rs", "hatch_build.py", "vite.config.ts", "gatsby-node.js",
                     "cypress/e2e/checkout.cy.ts", "value\n.py", "-value.py"):
            self.assertFalse(repair.eligible(path), path)

    def test_symlink_and_binary_and_executable_are_excluded(self):
        for kind in ("link", "executable", "binary"):
            with self.subTest(kind=kind):
                path = self.repo / "value.py"
                self.git("checkout", "-qf", self.head)
                if kind == "link":
                    path.unlink()
                    path.symlink_to("/some/private/path")
                elif kind == "executable":
                    path.chmod(0o755)
                else:
                    path.write_bytes(b"a\0b\n")
                self.git("add", "value.py")
                self.git("commit", "-qm", kind)
                head = self.git("rev-parse", "HEAD").decode().strip()
                self.assertEqual("needs-human", self.propose(head=head).status)
                self.invoke.assert_not_called()
                self.reserve.assert_not_called()

    def test_worktree_changes_are_never_model_input(self):
        self.repo.joinpath("value.py").write_text("private work in progress\n")
        result = self.propose()
        self.assertEqual(b"def value():\n    return 42\n", result.content)
        self.assertEqual("private work in progress\n", self.repo.joinpath("value.py").read_text())
