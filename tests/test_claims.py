import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cursor_pr import claims, cli, engine, forge_status, policy, publication, sarif, settings, setup, source
from cursor_pr.config import project_from
from cursor_pr.poll import review_options
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

HEAD = "a" * 40


def added(path, *lines, status="modified"):
    body = "".join(f"+{line}\n" for line in lines)
    return source.File(path, f"@@ -0,0 +1,{len(lines)} @@\n{body}", status)


def stub_kinds(*files):
    return [(row["path"], row["line"], row["kind"]) for row in claims.check(list(files), "", "", "history")["advisories"]]


def stub_kinds_with(file, head_text):
    return [(row["path"], row["line"], row["kind"])
            for row in claims.check([file], "", "", "history", head_text=head_text)["advisories"]]


def checks(result, name):
    return [row for row in result["advisories"] if row["check"] == name]


class TestsClaimedTests(unittest.TestCase):
    def test_a_claim_with_no_test_file_is_an_advisory(self):
        for text in ("Adds regression tests for the retry loop.", "Tests were added for the parser.",
                     "This change adds unit tests for the cache key.", "Updated the tests to cover empty input."):
            with self.subTest(text=text):
                result = claims.check([added("src/app/cache.py", "x = 1")], "Fix cache", text, "author")
                [row] = checks(result, "tests-claimed")
                self.assertEqual(row["claim"], text.rstrip("."))

    def test_tests_inside_a_source_file_or_in_other_layouts_back_the_claim(self):
        for files in ([added("src/tokenizer.rs", "#[cfg(test)]", "mod tests {}")],
                      [added("src/app/order.java", "x"), added("src/it/java/com/acme/OrderIT.java", "x")],
                      [added("src/app/login.py", "x"), added("acceptance/login.robot", "x")],
                      [added("src/app/login.ts", "x"), added("cypress/e2e/login.cy.ts", "x")]):
            with self.subTest(paths=[f.path for f in files]):
                result = claims.check(files, "Add unit tests for the tokenizer", "Adds unit tests.", "author")
                self.assertEqual(checks(result, "tests-claimed"), [])

    def test_a_deleted_test_file_does_not_back_the_claim(self):
        files = [added("src/app/cache.py", "x = 1"),
                 source.File("tests/test_cache.py", "@@ -1 +0,0 @@\n-def test_cache(): pass\n", "removed")]
        result = claims.check(files, "Fix cache", "Adds regression tests.", "author")
        self.assertEqual(len(checks(result, "tests-claimed")), 1)

    def test_a_fence_mentioned_in_prose_does_not_hide_the_rest(self):
        result = claims.check([added("src/app/cache.py", "x = 1")], "Fix cache",
                              "Adds parser tests. The renderer now escapes ``` in titles. No tests cover the renderer yet.",
                              "author")
        self.assertEqual(checks(result, "tests-claimed"), [])

    def test_a_longer_fence_holds_a_shorter_one(self):
        result = claims.check([added("src/app/cache.py", "x = 1")], "Fix cache",
                              "Fixes the retry.\n\n````\n```\nAdds regression tests.\n```\n````\n", "author")
        self.assertEqual(checks(result, "tests-claimed"), [])

    def test_tilde_fenced_blocks_are_not_read(self):
        result = claims.check([added("src/app/cache.py", "x = 1")], "Fix cache",
                              "Fixes the retry.\n~~~\nAdds regression tests.\n~~~", "author")
        self.assertEqual(checks(result, "tests-claimed"), [])

    def test_a_revert_of_a_change_that_added_tests_is_not_a_claim(self):
        files = [added("src/app/parser.py", "x = 1"),
                 source.File("tests/test_parser.py", "@@ -1 +0,0 @@\n-def test_parser(): pass\n", "removed")]
        result = claims.check(files, 'Revert "Add tests for the parser"', "Reverts owner/repo#123", "author")
        self.assertEqual(checks(result, "tests-claimed"), [])

    def test_follow_ups_from_164_only_a_surviving_file_without_a_patch_blocks_the_claim(self):
        # A removed file's patch can only show removals, so its absence leaves no doubt about added tests.
        removed = [added("src/app/cache.py", "x = 1"), source.File("src/app/old.py", "", "removed", absent=True)]
        self.assertEqual(len(checks(claims.check(removed, "Fix cache", "Adds regression tests.", "author"),
                                    "tests-claimed")), 1)
        kept = [added("src/app/cache.py", "x = 1"), source.File("src/app/big.py", "", "modified", absent=True)]
        self.assertEqual(checks(claims.check(kept, "Fix cache", "Adds regression tests.", "author"),
                                "tests-claimed"), [])

    def test_follow_ups_from_164_only_a_test_files_own_name_or_a_source_file_anchors_scope(self):
        for title, description, files in (
                ("Fix flaky expiry", "Includes tests.",
                 [added("tests/test_expiry.py", "x"), added("src/auth/session.py", "x")]),
                ("Fix flaky expiry", "Includes tests.",
                 [added("test/expiry.js", "x"), added("src/auth/session.js", "x")]),
                ("Fix login redirect", "Adds tests.",
                 [added("accounts/tests.py", "x"), added("accounts/views.py", "x"), added("billing/utils.py", "x")]),
                ("Fix session expiry", "Updates test_cache.",
                 [added("src/api/session.py", "x"), added("src/auth/tests/test_session.py", "x"),
                  added("src/auth/helpers.py", "x")]),
                ("Fix flaky expiry", "Includes tests.",
                 [added("__tests__/expiry.js", "x"), added("src/auth/session.js", "x")]),
                ("Update CI workflow", "Small runner fix.",
                 [added(".github/workflows/ci.yml", "x"), added("src/app/run.py", "x")]),
                ("Regenerate protobuf", "Regenerated.",
                 [added("gen/proto/x_pb2.py", "x"), added("src/app/caller.py", "x")]),
        ):
            with self.subTest(title=title):
                result = claims.check(files, title, description, "author")
                self.assertEqual(checks(result, "scope"), [])

    def test_follow_ups_from_176_runs_before_a_known_string_opening_are_read(self):
        # The hunk ends inside a string its last visible row opens: the run above it is known code.
        patch_text = ("@@ -5,2 +5,4 @@\n+def total(items) -> int:\n+    pass\n" + ' HELP = """\n'
                      + "     Usage: total ITEMS\n")
        self.assertEqual(stub_kinds(source.File("app/a.py", patch_text, "modified")),
                         [("app/a.py", 5, "a new function whose whole body is pass")])

    def test_follow_ups_from_176_a_new_file_with_a_prefixed_string_is_read(self):
        new = added("app/b.py", 'PATTERN = r"""', "  [a-z]+", '"""', "", "def total(items) -> int:", "    pass")
        self.assertEqual(stub_kinds(new), [("app/b.py", 5, "a new function whose whole body is pass")])
        prefixed = ("@@ -1,2 +1,4 @@\n" + ' PATTERN = rb"""x"""\n' + "+def total(items) -> int:\n+    pass\n"
                    + " X = 1\n")
        self.assertEqual(stub_kinds(source.File("app/c.py", prefixed, "modified")),
                         [("app/c.py", 2, "a new function whose whole body is pass")])

    def test_follow_ups_from_176_string_context_cases(self):
        D = '"' * 3
        S = "'" * 3

        def hunk(*rows):
            body = "".join(rows)
            return f"@@ -1,{sum(not r.startswith('+') for r in rows)} +1,{sum(not r.startswith('-') for r in rows)} @@\n" + body

        cases = {
            # A bare quote under a def header opens its docstring: the added lines below are text.
            "opener": hunk(" def parse(text):\n", f"     {D}\n", "+    # TODO: implement streaming\n",
                           "+    def f() -> int:\n", "+        pass\n"),
            # The hunk starts inside a template and shows its closer: the added lines above it are text.
            "closer": hunk(" SQL = 1\n", "+def handler() -> int:\n", "+    pass\n", f" {D})\n", " X = 2\n"),
            # A closing line whose prose ends in a keyword-like word still closes.
            "keyword": hunk("+def handler() -> int:\n", "+    pass\n", f"     Raises on error{D}\n", " X = 2\n"),
            # An even count: the hunk starts inside one string, closes it and opens another.
            "even": hunk("+def handler() -> int:\n", "+    pass\n", f"     the end.{D}\n", f" HELP = {D}\n",
                         "     more\n"),
            # A triple quote inside a one-line string does not open anything.
            "stray": hunk(f" emit('doc = {D}')\n", f" HELP = {D}\n", "+def f() -> int:\n", "+    pass\n",
                          f" {D}\n", " X = 1\n"),
            # A template string's t prefix is a string prefix.
            "t-string": hunk(f" PROMPT = t{D}\n", "+def f() -> int:\n", "+    pass\n", f" {D}\n", " X = 1\n"),
            # A closing quote after "50%" cannot be told from an opening one.
            "percent": hunk("+def f() -> int:\n", "+    pass\n", f"     Defaults to 50%{D}\n", " X = 1\n"),
            # A string opened after "or" is not taken for a closer.
            "or": hunk(f' HELP = os.environ.get("HELP_TEXT") or {D}\n', "+def example() -> int:\n", "+    pass\n",
                       f" {D}\n", " X = 1\n"),
            # A first quote inside a comment says nothing about where the hunk starts.
            "comment": hunk(f" # Drop the {D}...{D} wrapper.\n", " def run():\n", f"     {D}\n",
                            "+    # TODO: implement your parser here\n", f"     {D}\n"),
            # Docstring prose may end in "yield" right before its closing quote.
            "yield": hunk("+        # TODO: implement your parser here\n",
                          f"     Each item is what the step should yield{D}\n", " X = 1\n"),
            # A closer of one kind inside a string of the other kind the hunk opened.
            "mixed-kinds": hunk(f" PROMPT = {D}\n", f" Use {S} for code blocks.\n", "+def total(items) -> int:\n",
                                "+    pass\n", f" {D}\n", " X = 1\n"),
            # Docstring prose ending in a lone letter that looks like a string prefix.
            "prefix-prose": hunk("+def f() -> int:\n", "+    pass\n", f"     Returns the channels r, g, b{D}\n",
                                 " X = 1\n"),
            # A docstring under a header that opens with a directive.
            "directive": hunk(" def run():\n", f"     {D}.. deprecated:: 2.0\n", "+def hook() -> int:\n",
                              "+    pass\n", f" {D}\n", " X = 1\n"),
            # An escaped quote does not close the string.
            "escaped": hunk(f" X = {D}\n", f"     write \\{D}\n", "+def f() -> int:\n", "+    pass\n",
                            f" {D}\n", " Y = 1\n"),
        }
        for name, patch_text in cases.items():
            with self.subTest(name=name):
                file = source.File("app/a.py", patch_text, "modified")
                # Each case is a readable patch, so an empty result is the rule's, not a parse failure's.
                self.assertNotIn("stubs_unchecked", claims.check([file], "", "", "history"))
                self.assertEqual(stub_kinds(file), [])

    def test_follow_ups_from_164_mixed_triple_quotes_leave_the_hunk_unread(self):
        patch_text = ('@@ -10,4 +10,6 @@\n     Example:\n+    # TODO: implement parsing\n     """\n'
                      "     x = " + "'" * 3 + "\n+    # TODO: implement more\n     \n")
        self.assertEqual(stub_kinds(source.File("app/doc.py", patch_text, "modified")), [])

    def test_follow_ups_from_164_a_named_test_file_alone_does_not_anchor_the_scope_check(self):
        # Declined finding: a test file anchor gives no source area, so a flaky-test fix would list its helper.
        for files, title in (([added("tests/test_cache.py", "x = 1"), added("ops/deploy.yaml", "replicas: 3")],
                              "Fix cache tests"),
                             ([added("tests/test_scheduler.py", "x"), added("src/app/clock.py", "x")],
                              "Fix flaky test_scheduler")):
            with self.subTest(title=title):
                result = claims.check(files, title, "Updates test_cache.", "author")
                self.assertEqual((result["scope"], checks(result, "scope")), ("skipped", []))

    def test_the_title_can_make_the_claim(self):
        result = claims.check([added("src/app/cache.py", "x = 1")], "Add tests for the cache", "Small fix.", "author")
        self.assertEqual(len(checks(result, "tests-claimed")), 1)

    def test_benign_controls_raise_nothing(self):
        # A claim backed by a changed test file, and descriptions that mention tests without claiming new ones.
        backed = claims.check([added("src/app/cache.py", "x = 1"), added("tests/test_cache.py", "x = 1")],
                              "Fix cache", "Adds regression tests.", "author")
        self.assertEqual(checks(backed, "tests-claimed"), [])
        for text in ("No new tests: the existing tests cover it.", "Ran 98 tests, OK.", "All tests pass.",
                     "Adds a retry. Tests to follow in a later change.", "Adds a retry. I didn't add tests.",
                     "## Test plan\nRun the suite.", "- [ ] Added tests\n- [x] Updated docs",
                     "<!-- Did you add tests? -->\nFixes the retry.", "> Please add tests\nFixes the retry.",
                     "Fixes the retry.\n```\nadd tests here\n```", "Should we add tests for this?",
                     "Adds a retry; tested manually.", "Update the test runner flags.",
                     "Update the lockfile so tests pass on CI.", "Add tests to the CI matrix.",
                     "Adds a new test command to the CLI.", "Add A/B test for the checkout button.",
                     "Add a smoke-test endpoint.", "Add test IDs to buttons.", "Add speed test page.",
                     "Tests added: no", "Tests updated? N/A", "### Tests added/updated\n\nFixes the retry.",
                     "Adds a parser for JUnit test reports.", "Show new test failures in the summary.",
                     "Update mypy config to exclude tests.", "Include tests in the coverage report.",
                     "Remaining work\n- add tests for the error paths", "Tests were added for this in #482.",
                     "Added tests for it in the previous PR.", "I haven't\nadded tests for this yet.",
                     "Bump numpy so the build works with the new tests.", "Updated test and staging hosts.",
                     "Fixes the retry.\n\n- [x] ~~I have added tests that prove my fix~~",
                     "Fixes the retry. <del>I have added tests that prove my fix.</del>",
                     "[x] Docs updated\n[ ] Added regression tests for the parser",
                     "Fix timeout with integration tests.", "Fixes a race exposed by the newly added tests.",
                     "Split out of the PR that added tests.", "Fixes the retry. ~Added unit tests for the parser~",
                     "Tests were added for ~/.a (in #12) and ~/.b"):
            with self.subTest(text=text):
                result = claims.check([added("src/app/cache.py", "x = 1")], "Fix cache", text, "author")
                self.assertEqual(checks(result, "tests-claimed"), [])

    def test_a_truncated_missing_or_history_description_disables_the_claim_checks(self):
        files = [added("src/app/cache.py", "x = 1"), added("k8s/deploy.yaml", "replicas: 3")]
        for kind, description in (("truncated", "Adds tests for the cache."), ("missing", ""),
                                  ("history", "Adds tests for the cache."),
                                  ("author", "Adds tests for the cache" + source.TRUNCATED)):
            with self.subTest(kind=kind, description=description):
                result = claims.check(files, "Fix cache", description, kind)
                self.assertEqual(result["claims"], "skipped")
                self.assertTrue(result["reason"])
                self.assertNotIn("scope", result)
                self.assertEqual(result["advisories"], [])
        truncated = claims.check(files, "Fix cache", "Adds tests" + source.TRUNCATED, "truncated")
        self.assertIn("truncated", truncated["reason"])
        self.assertIn("Claim checks skipped: the description is truncated", "\n".join(claims.summary(truncated)))


class ScopeTests(unittest.TestCase):
    def test_a_file_in_an_area_nothing_names_is_an_advisory(self):
        files = [added("src/app/cache.py", "x = 1"), added("src/app/store.py", "x = 1"),
                 added("k8s/deploy.yaml", "replicas: 3"), added("src/billing/charge.py", "x = 1")]
        result = claims.check(files, "Fix the cache eviction", "The cache evicted live keys.", "author")
        [row] = checks(result, "scope")
        # store.py shares cache.py's area, so only the other areas count.
        self.assertEqual(row["paths"], ["k8s/deploy.yaml", "src/billing/charge.py"])
        self.assertEqual((row["outside"], row["named_areas"]), (2, ["src/app"]))

    def test_benign_controls_raise_nothing(self):
        cache = added("src/app/cache.py", "x = 1")
        cases = (
            # Tests, docs, manifests, root files and dot-directories travel with any change.
            [cache, added("tests/test_cache.py", "x"), added("docs/cache.md", "x"), added("README.md", "x"),
             added("pyproject.toml", "x"), added("uv.lock", "x"), added("Dockerfile", "x"),
             added(".github/workflows/ci.yml", "x"), added("web/package.json", "x")],
            # Same area as a named file.
            [cache, added("src/app/store.py", "x")],
            # A file named by a word or a shared stem, even in another area.
            [cache, added("k8s/deploy.yaml", "x")],
            [cache, added("ops/eviction_policy.sh", "x")],
        )
        for files in cases:
            with self.subTest(paths=[f.path for f in files]):
                result = claims.check(files, "Fix the cache", "Evicts stale keys; deploy note updated.", "author")
                self.assertEqual(checks(result, "scope"), [])

    def test_call_sites_and_neighbours_of_a_named_file_are_in_scope(self):
        rename = [source.File("src/users/store.py", "@@ -1 +1 @@\n-def fetch_user():\n+def load_user():\n", "modified"),
                  source.File("src/jobs/sync.py", "@@ -1 +1 @@\n-x = fetch_user()\n+x = load_user()\n", "modified")]
        result = claims.check(rename, "Rename fetch_user to load_user", "In the users store.", "author")
        self.assertEqual(checks(result, "scope"), [])
        unread = [added("src/users/store.py", "x"), source.File("src/jobs/sync.py", "", "modified", absent=True)]
        result = claims.check(unread, "Rename fetch_user", "In the users store.", "author")
        self.assertEqual(checks(result, "scope"), [])
        camel = [added("src/profile/EditForm.tsx", "x"),
                 added("src/hooks/useQueryCache.ts", "client.invalidateQueries(userKey)")]
        result = claims.check(camel, "Fix stale invalidation on profile edits", "Profile edits kept old data.", "author")
        self.assertEqual(checks(result, "scope"), [])
        plural = [added("src/uploads/sender.py", "x"), added("src/jobs/worker.py", "max_attempts = 3"),
                  added("src/queries/cache.py", "x")]
        result = claims.check(plural, "Retry failed job uploads", "Each query is retried.", "author")
        self.assertEqual(checks(result, "scope"), [])
        beside = [added("src/fetch/latest.py", "x"), added("src/fetch/http.py", "x"), added("src/ui/lookup_view.py", "x")]
        result = claims.check(beside, "Fix latest lookup", "The lookup view showed stale data.", "author")
        self.assertEqual(checks(result, "scope"), [])

    def test_a_description_naming_no_changed_file_skips_the_check(self):
        files = [added("src/app/cache.py", "x = 1"), added("k8s/deploy.yaml", "x")]
        result = claims.check(files, "Various fixes", "Assorted cleanups.", "author")
        self.assertEqual((result["scope"], checks(result, "scope")), ("skipped", []))
        self.assertIn("name none", result["scope_reason"])


class StubTests(unittest.TestCase):
    def test_placeholder_bodies_are_reported(self):
        self.assertEqual(stub_kinds(
            added("app/a.py", "def total(items) -> int:", "    pass"),
            added("app/b.py", "def total(items):", '    """Sum them."""', "    raise NotImplementedError"),
            added("app/c.py", "def total(items):", "    # TODO: implement", "    pass"),
            added("app/d.py", "def load():", "    raise ValueError('TODO: read the file')"),
            added("app/e.py", "x = compute()  # TODO: implement caching"),
            added("app/f.rs", "fn load() -> u8 {", "    todo!()", "}"),
            added("app/g.py", "def total(items) -> int:  # stub", "    pass"),
            added("app/h.go", "func Load() int {", "\tpanic(\"not implemented\")", "}"),
            added("app/i.kt", "fun load(): Int = TODO()"),
        ), [("app/a.py", 1, "a new function whose whole body is pass"),
            ("app/b.py", 1, "a new function whose whole body raises NotImplementedError"),
            ("app/c.py", 1, "a new function whose whole body is pass"),
            ("app/c.py", 2, "a comment marking unfinished work"),
            ("app/d.py", 2, "an error raised as a placeholder"),
            ("app/e.py", 1, "a comment marking unfinished work"),
            ("app/f.rs", 2, "a Rust todo macro"),
            ("app/g.py", 1, "a new function whose whole body is pass"),
            ("app/h.go", 2, "an error saying the code is not implemented"),
            ("app/i.kt", 1, "a Kotlin TODO() call")])

    def test_benign_controls_raise_nothing(self):
        self.assertEqual(stub_kinds(
            # Ordinary pass: exception classes, no-op hooks, except blocks, loops.
            added("app/a.py", "class Missing(Exception):", "    pass"),
            added("app/b.py", "def log_message(self, *args):", "    pass"),
            added("app/c.py", "try:", "    run()", "except OSError:", "    pass"),
            # NotImplementedError for an abstract method, an override hook or an unsupported branch.
            added("app/d.py", "class Base:", "    @abstractmethod", "    def load(self):",
                  "        raise NotImplementedError"),
            added("app/e.py", "class Store(ABC):", "    def load(self):", "        raise NotImplementedError"),
            added("app/f.py", "def load(kind):", "    raise NotImplementedError('subclasses must override load')"),
            added("app/g.py", "def load(kind):", "    if kind == 'x':", "        return 1",
                  "    raise NotImplementedError(kind)"),
            added("app/h.py", "    def load(self):", "        raise NotImplementedError"),
            added("app/i.py", "@overload", "def load(x: int) -> int:", "    pass"),
            added("app/j.py", "def total(items) -> None:", "    pass"),
            # Return NotImplemented from an operator, TODO words in strings and plain TODO notes.
            added("app/k.py", "def __eq__(self, other):", "    return NotImplemented"),
            added("app/l.py", 'PATTERN = "# TODO: implement"', "# TODO: rename this later"),
            added("app/m.ts", "throw new Error(`unknown todo item ${id}`);"),
            added("app/n.py", "raise NotImplementedError('not implemented')"),
            # Test, documentation, vendored and stub files are not checked.
            added("tests/test_a.py", "def total(items) -> int:", "    pass"),
            added("docs/a.md", "raise NotImplementedError('TODO')"),
            added("vendor/x/a.go", "panic(\"not implemented\")"),
            added("app/types.pyi", "def total(items) -> int: ..."),
            added("app/o.rs", "let s = \"todo!(\";"),
            added("app/p.py", 'x = "unimplemented!()"', 'y = "TODO()"'),
            # A JavaScript abstract method, a 501 response and domain errors that start with a placeholder word.
            added("app/q.ts", "class Shape {", "  area() { throw new Error('Not implemented'); }", "}"),
            added("app/r.cs", 'throw new HttpError(501, "Not Implemented");'),
            added("app/s.py", 'raise HTTPException(404, "todo not found")',
                  'raise ValueError("placeholder count does not match")'),
            # A hook documented as one, in an ordinary class.
            added("app/u.py", "raise FileNotFoundError('todo.json not found')",
                  "raise ValueError('placeholder: must be a string')"),
            added("app/v.ts", "throw new Error('placeholder-image missing');"),
            added("app/w.py", "x = 1  # TODO: remove this shim once upstream implements retries"),
            added("app/x.py", "class ReadOnlyStore(Store):", "    def write(self, data):",
                  "        raise NotImplementedError('read-only store')"),
            added("app/y.py", "class Repository(", "    ABC,", "):", "    def load(self):",
                  "        raise NotImplementedError"),
            added("app/ab.rs", "#[cfg(test)]", "mod tests {", "    fn unused(&self) { unimplemented!() }", "}"),
            added("app/ac.py", "@singledispatch", "def render(obj):", "    raise NotImplementedError"),
            added("app/ad.py", "def setup_legacy_hooks():", "    # TODO: remove after 2.0", "    pass"),
            added("app/ae.py", "def on_event(evt):  # callback -> bool expected by caller", "    pass"),
            added("app/af.py", 'raise ValidationError("todo: title is required")'),
            # Methods are left alone: an informal interface or a refused operation looks the same.
            added("app/k.py", "class Store:", "    def load(self):", "        raise NotImplementedError()"),
            added("app/z.py", "class Exporter:", "    def export(self, data) -> bytes:", "        pass"),
            # Placeholders on purpose in templates, and a throw followed by a status literal.
            added("templates/handler.py", "def handle(event) -> dict:", "    # TODO: implement", "    pass"),
            added("app/aa.ts", 'if (!task) throw notFound(); setStatus("todo")'),
            added("app/t.py", "class Exporter:", "    def write(self):", '        """Subclasses must implement this."""',
                  "        raise NotImplementedError"),
        ), [])

    def test_review_mid_findings_on_f65f75f(self):
        # A pass that only opens a body which goes on to return a value, and a raise quoted in a string.
        self.assertEqual(stub_kinds(
            added("app/a.py", "def total(items) -> int:", "    pass", "    return sum(items)"),
            added("app/b.py", "snippet = \"raise ValueError('TODO')\""),
            # Revision 1 local review: a deliberate "not yet implemented", and a URL holding todo-implementation.
            added("app/d.py", "raise NotImplementedError('Not yet implemented for read-only stores')"),
            added("app/e.ts", "throw new Error('Not yet implemented');"),
            added("app/f.yaml", "docs: https://example.com/guides/todo-implementation"),
            added("app/h.tsx", "// Todo placeholder shown when the list is empty",
                  "# TODO: implementation detail, do not rely on ordering"),
            # Final local run: deliberate unsupported members and a mock added deep in an existing test module.
            added("app/m.cs", "public object ConvertBack(object v) { throw new NotImplementedException(); }"),
            added("app/n.rs", "impl Store for ReadOnly {", "    fn write(&self) { unimplemented!() }", "}"),
            added("app/j.vue", '// throw new Error("TODO: wire up")'),
            added("app/k.py", 'def render(sep: str = "->x"):', "    pass"),
            added("app/l.rs", "fn name<'a>(&'a self) -> &'a str { self.name } // replaced the old todo!() stub"),
            added("app/i.rs", "#[cfg(test)]", "mod tests {", '    fn save(&self) { panic!("TODO") }',
                  "    // TODO: implement", "}"),
            added("app/g.sh", "curl https://example.com/page#todo-implementation"),
        ), [])
        # The body still counts when nothing follows the pass in it.
        self.assertEqual(stub_kinds(added("app/c.py", "def total(items) -> int:", "    pass", "", "x = 1")),
                         [("app/c.py", 1, "a new function whose whole body is pass")])

    def test_a_decorator_above_a_removed_definition_still_counts(self):
        patch = ("@@ -1,3 +1,3 @@\n @singledispatch\n-def to_json(value):\n-    raise TypeError(value)\n"
                 "+def to_json(value) -> str:\n+    raise NotImplementedError\n")
        self.assertEqual(stub_kinds(source.File("app/a.py", patch, "modified")), [])

    def test_a_renamed_short_name_marks_its_call_sites_in_scope(self):
        files = [added("storage/io.py", "def read(): pass"),
                 source.File("cli/main.py", "@@ -1 +1 @@\n-from store.io import load\n+from store.io import read\n",
                             "modified")]
        result = claims.check(files, "Rename load to read", "Storage module.", "author")
        self.assertEqual(checks(result, "scope"), [])

    def test_a_long_label_check_is_linear(self):
        description = "Fixes the retry " + "tests " * 20000
        start = time.monotonic()
        claims.check([added("src/app/cache.py", "x = 1")], "Fix cache", description, "author")
        self.assertLess(time.monotonic() - start, 5)

    def test_a_long_patch_beyond_the_bound_counts_as_in_scope(self):
        lines = [f"value_{n} = compute_{n}()" for n in range(3000)] + ["x = load_user()"]
        files = [added("src/users/store.py", "x"), added("src/jobs/sync.py", *lines)]
        result = claims.check(files, "Rename fetch_user to load_user", "In the users store.", "author")
        self.assertEqual(checks(result, "scope"), [])

    def test_a_change_past_the_scope_bound_skips_the_check(self):
        files = [added(f"src/area{n}/mod.py", "x") for n in range(claims.SCOPE_FILES + 1)]
        result = claims.check(files, "Fix area0", "Fixes area0.", "author")
        self.assertEqual((result["scope"], checks(result, "scope")), ("skipped", []))
        self.assertIn("bound", result["scope_reason"])

    def test_a_large_patch_is_compared_in_bounded_time(self):
        lines = [f"value_{n} = compute_{n}()" for n in range(4000)]
        files = [added("src/app/cache.py", "x")] + [added(f"src/area{n}/mod.py", *lines) for n in range(8)]
        description = " ".join(f"word{n}abcdef" for n in range(300))
        start = time.monotonic()
        claims.check(files, "Fix cache", description, "author")
        self.assertLess(time.monotonic() - start, 20)

    def test_a_lockfile_without_a_patch_is_not_reported_unchecked(self):
        result = claims.check([source.File("package-lock.json", "", "modified", absent=True)], "", "", "history")
        self.assertNotIn("stubs_unchecked", result)
        self.assertEqual(claims.summary(result), [])

    def test_review_mid_findings_on_6a91225(self):
        # Many short functions in one hunk are read in one parse, not once per function.
        many = added("app/many.py", *[f"def f{n}(): return {n}" for n in range(5000)])
        start = time.monotonic()
        self.assertEqual(stub_kinds(many), [])
        self.assertLess(time.monotonic() - start, 10)
        # A Go raw string that holds a panic is data.
        self.assertEqual(stub_kinds(added("app/a.go", 'msg := `panic("not implemented")`')), [])
        self.assertEqual(stub_kinds(added("app/b.go", 'panic("not implemented")')),
                         [("app/b.go", 1, "an error saying the code is not implemented")])

    def test_revision_2_local_review(self):
        # Lines added inside a template string, a block comment or a template literal are text.
        template = source.File("app/gen.py", '@@ -1,2 +1,4 @@\n TEMPLATE = """\n+def handler(event) -> Response:\n+    pass\n """\n',
                               "modified")
        comment = source.File("app/a.ts", "@@ -1,2 +1,3 @@\n /*\n+throw new Error('TODO');\n */\n", "modified")
        literal = source.File("app/b.go", '@@ -1,2 +1,3 @@\n src := `\n+func F() { panic("not implemented") }\n `\n',
                              "modified")
        self.assertEqual(stub_kinds(template, comment, literal), [])
        # A return annotation that admits None makes no promise.
        self.assertEqual(stub_kinds(added("app/c.py", "def default_filter(record) -> Optional[Reply]:", "    pass"),
                                    added("app/d.py", "def hook(x) -> str | None:", "    pass"),
                                    added("app/e.py", "def hook(x) -> 'Reply':", "    pass")), [])

    def test_lines_the_change_moves_or_reindents_are_not_new_placeholders(self):
        moved = source.File("app/a.py", "@@ -1,2 +1,3 @@\n-x = load()  # TODO: implement caching\n-y = 1\n"
                                        "+with lock:\n+    x = load()  # TODO: implement caching\n+    y = 1\n", "modified")
        old = source.File("app/old.go", '@@ -1 +0,0 @@\n-\tpanic("not implemented")\n', "removed")
        new = added("app/new.go", "func F() {", '\tpanic("not implemented")', "}")
        self.assertEqual(stub_kinds(moved, old, new), [])

    def test_code_moved_out_of_an_unread_file_is_not_reported(self):
        gone = source.File("app/big.py", "", "removed", absent=True)
        result = claims.check([gone, added("app/new.py", "x = load()  # TODO: implement caching")], "", "", "history")
        self.assertEqual((checks(result, "stub"), result["stubs_unchecked"]), ([], ["app/big.py"]))

    def test_a_triple_quote_inside_a_string_stops_the_reading(self):
        patch = ("@@ -1,3 +1,5 @@\n PATTERN = re.compile(r'\"\"\"')\n def f():\n     \"\"\"\n"
                 "+    # TODO: implement parsing\n+    raise ValueError('TODO')\n")
        self.assertEqual(stub_kinds(source.File("app/doc.py", patch, "modified")), [])

    def test_a_deep_decorator_does_not_fail_the_checks(self):
        deep = "@" + "+".join(["a"] * 3000)
        result = claims.check([added("app/a.py", deep, "def f() -> int:", "    pass"),
                               added("app/b.py", "x = 1  # TODO: implement")], "", "", "history")
        self.assertEqual(result["state"], "checked")

    def test_stem_matching_compares_only_words_that_share_a_start(self):
        calls = []
        original = claims.same_stem
        with patch.object(claims, "same_stem", side_effect=lambda *a: calls.append(a) or original(*a)):
            lines = [f"value_{n} = compute_{n}()" for n in range(500)]
            files = [added("src/app/cache.py", "x"), added("src/other/mod.py", *lines)]
            claims.check(files, "Fix cache", " ".join(f"zz{n}word" for n in range(250)), "author")
        self.assertLess(len(calls), 1000)

    def test_python_that_does_not_parse_gives_no_advisory(self):
        self.assertEqual(stub_kinds(added("app/a.py", "def total(items) -> int:", "    pass", "    x = (")), [])
        # Lines added inside a function parse once dedented, for their comments and raised errors only.
        self.assertEqual(stub_kinds(source.File("app/b.py", "@@ -1,2 +1,3 @@\n def f():\n+    # TODO: implement\n     x = 1\n",
                                                "modified")),
                         [("app/b.py", 2, "a comment marking unfinished work")])

    def test_follow_ups_from_164_comment_lookup_is_per_function(self):
        # Many short commented functions: each reads only its own comments, so the work stays linear.
        reads = []

        class Counted(dict):
            def items(self):
                for item in super().items():
                    reads.append(1)
                    yield item

            def get(self, key, default=None):
                reads.append(1)
                return super().get(key, default)

        original = claims.parsed

        def counted(source_text):
            found = original(source_text)
            return found and (found[0], Counted(found[1]), found[2])

        lines = []
        for n in range(2000):
            lines += [f"def f{n}():  # note {n}", f"    return {n}"]
        with patch.object(claims, "parsed", side_effect=counted):
            self.assertEqual(stub_kinds(added("app/many.py", *lines)), [])
        self.assertLess(len(reads), 50000)

    def test_follow_ups_from_164_a_hunk_starting_inside_a_string_is_not_read(self):
        # The hunk opens inside a docstring that a visible closing quote ends: the example is text.
        patch_text = ('@@ -10,3 +10,5 @@\n     Example:\n+    # TODO: implement parsing\n'
                      "+    raise ValueError('TODO')\n     \"\"\"\n     return 1\n")
        self.assertEqual(stub_kinds(source.File("app/doc.py", patch_text, "modified")), [])

    def test_unreadable_patches_are_disclosed(self):
        missing = source.File("app/a.py", "", "modified", absent=True)
        broken = source.File("app/b.py", "not a patch", "modified")
        result = claims.check([missing, broken], "", "", "history")
        self.assertEqual(result["stubs_unchecked"], ["app/a.py", "app/b.py"])
        self.assertIn("2 changed file patches could not be read", "\n".join(claims.summary(result)))

    def test_rows_are_bounded(self):
        many = added("app/a.py", *[f"x{n} = 1  # TODO implement" for n in range(30)])
        result = claims.check([many], "", "", "history")
        self.assertEqual((len(result["advisories"]), result["stubs_omitted"]), (claims.STUB_ROWS, 10))
        rows = claims.summary(result)
        self.assertEqual(sum(row.startswith("- Placeholder") for row in rows), claims.COMMENT_STUBS)
        self.assertIn("- 22 more placeholder rows not shown; the JSON report lists 12 of them.", rows)


class HeadPlacementTests(unittest.TestCase):
    """A hunk of an existing file is placed by the file at the head, read with Python's own tokenizer; without
    it the hunk alone places its rows, with the limits the README states."""

    def placed(self, head, patch_text):
        """(what the head's text gives, what the hunk gives alone)."""
        file = source.File("app/a.py", patch_text, "modified")

        def kinds(head_text):
            report = claims.check([file], "", "", "history", head_text=head_text)
            self.assertNotIn("stubs_unchecked", report)
            return [(row["path"], row["line"], row["kind"]) for row in report["advisories"]]
        return kinds(lambda path: head), kinds(None)

    def test_rows_added_inside_a_long_string_are_text(self):
        # The hunk shows no quote of the string's kind, so the hunk alone reads its rows as code.
        head = 'HELP = """\ndef render(items):\n    # TODO: implement streaming\n    pass\n"""\n'
        patch_text = "@@ -2,2 +2,3 @@\n def render(items):\n+    # TODO: implement streaming\n     pass\n"
        self.assertEqual(self.placed(head, patch_text),
                         ([], [("app/a.py", 3, "a comment marking unfinished work")]))

    def test_rows_added_inside_a_multi_line_f_string_are_text(self):
        head = 'PROMPT = f"""Review:\n{x}\n    # TODO: implement the review\n"""\n'
        patch_text = "@@ -2,1 +2,2 @@\n {x}\n+    # TODO: implement the review\n"
        self.assertEqual(self.placed(head, patch_text),
                         ([], [("app/a.py", 3, "a comment marking unfinished work")]))

    def test_a_string_continued_with_a_backslash_does_not_stop_the_reading(self):
        # The hunk opens on a one-line string left open, which the hunk alone cannot follow.
        head = 'PROMPT = "Review the \\\nchange carefully."\n\ndef total(items) -> int:\n    pass\nX = 1\n'
        patch_text = ('@@ -1,4 +1,6 @@\n PROMPT = "Review the \\\n change carefully."\n \n'
                      "+def total(items) -> int:\n+    pass\n X = 1\n")
        self.assertEqual(self.placed(head, patch_text),
                         ([("app/a.py", 4, "a new function whose whole body is pass")], []))

    def test_a_hunk_that_opens_at_a_docstrings_first_quote_is_read(self):
        # A bare quote alone on the hunk's first row could open or close the docstring.
        head = 'def load():\n    """\n    Load the file.\n    """\n\ndef save() -> bool:\n    pass\nX = 1\n'
        patch_text = '@@ -2,5 +2,7 @@\n     """\n     Load the file.\n     """\n \n+def save() -> bool:\n+    pass\n X = 1\n'
        self.assertEqual(self.placed(head, patch_text),
                         ([("app/a.py", 6, "a new function whose whole body is pass")], []))

    def test_a_function_before_a_string_its_run_opens_is_read_with_the_string(self):
        # The rows inside the string stay in the run before them. Cut off at the string's opening row, the
        # function would end a run of its own with an indented row after it, and its body would be in doubt.
        head = ('X = 1\n\ndef total(items) -> int:\n    pass\nTEXT = textwrap.dedent("""\\\n    text\n'
                '    """).strip()\nY = 2\n')
        patch_text = ('@@ -1,3 +1,8 @@\n X = 1\n \n+def total(items) -> int:\n+    pass\n'
                      '+TEXT = textwrap.dedent("""\\\n+    text\n+    """).strip()\n Y = 2\n')
        self.assertEqual(self.placed(head, patch_text),
                         ([("app/a.py", 3, "a new function whose whole body is pass")],
                          [("app/a.py", 3, "a new function whose whole body is pass")]))

    def test_a_comment_inside_an_f_strings_replacement_field_is_code(self):
        # From 3.12 the tokenizer separates an f-string's text from its fields: the field is code.
        head = 'PROMPT = f"""Review:\n{\n    total(items)  # TODO: implement the sum\n}\n"""\nX = 1\n'
        patch_text = '@@ -2,2 +2,3 @@\n {\n+    total(items)  # TODO: implement the sum\n }\n'
        found = [("app/a.py", 3, "a comment marking unfinished work")]
        self.assertEqual(self.placed(head, patch_text), (found, found))

    def test_a_string_closed_on_its_own_row_then_code_is_placed(self):
        # The hunk opens inside an f-string's text, shows its closing quote on a row of its own, then code.
        head = 'PROMPT = f"""Review:\n{x}\n    more text\n    """\n\ndef total() -> int:\n    pass\nX = 1\n'
        patch_text = ('@@ -2,4 +2,7 @@\n {x}\n+    more text\n     """\n \n+def total() -> int:\n+    pass\n'
                      ' X = 1\n')
        found = [("app/a.py", 6, "a new function whose whole body is pass")]
        self.assertEqual(self.placed(head, patch_text), (found, []))  # From the hunk alone the opening is in doubt.

    def test_added_rows_are_placed_by_their_number_on_the_patch_new_side(self):
        # The string the first rows add moves the head's lines past the hunk's old ones: a note added in code
        # after it is read as code, where its number on the old side would fall inside the string.
        head = 'X = 1\nHELP = """\nUse this.\n"""\nY = 2\n# TODO: implement the rest\nZ = 3\n'
        patch_text = ('@@ -1,3 +1,7 @@\n X = 1\n+HELP = """\n+Use this.\n+"""\n Y = 2\n+# TODO: implement the rest\n Z = 3\n')
        found = [("app/a.py", 6, "a comment marking unfinished work")]
        self.assertEqual(self.placed(head, patch_text), (found, found))

    def test_a_row_that_replaces_another_is_still_read(self):
        # A removed row has no line in the head: the hunk is placed by its other rows, not left unread.
        head = 'def total(items):\n    raise ValueError("TODO")\n'
        patch_text = '@@ -1,2 +1,2 @@\n def total(items):\n-    return sum(items)\n+    raise ValueError("TODO")\n'
        found = [("app/a.py", 2, "an error raised as a placeholder")]
        self.assertEqual(self.placed(head, patch_text), (found, found))

    def test_rows_added_at_the_end_of_the_file_are_placed_in_code(self):
        # Nothing follows them in the head: their run is the end of the file, so a function in it is whole.
        head = 'X = 1\ndef total() -> int:\n    pass\n'
        patch_text = '@@ -1,1 +1,3 @@\n X = 1\n+def total() -> int:\n+    pass\n'
        found = [("app/a.py", 2, "a new function whose whole body is pass")]
        self.assertEqual(self.placed(head, patch_text), (found, []))

    def test_a_hunk_with_no_context_rows_is_placed_by_the_head(self):
        # A diff with no context names only the line its rows follow; the head says what is around them.
        head = 'HELP = """\nUse this.\n    # TODO: implement the rest\n"""\nX = 1\n'
        patch_text = '@@ -2,0 +3,1 @@\n+    # TODO: implement the rest\n'
        note = ("app/a.py", 3, "a comment marking unfinished work")
        self.assertEqual(self.placed(head, patch_text), ([], [note]))
        head = 'X = 1\n# TODO: implement the rest\nY = 2\n'
        found = [("app/a.py", 2, "a comment marking unfinished work")]
        self.assertEqual(self.placed(head, '@@ -1,0 +2,1 @@\n+# TODO: implement the rest\n'), (found, found))

    def test_a_context_row_the_head_does_not_have_places_the_hunk_alone(self):
        # The head text is not the file this patch was made from, so its lines are no guide. The hunk alone
        # cannot say whether its first quote opens or closes, so nothing is read where the head would have read a note.
        head = 'X = 1\n'
        patch_text = '@@ -5,2 +5,3 @@\n """\n+    # TODO: implement the rest\n HELP = """\n'
        self.assertEqual(self.placed(head, patch_text), ([], []))

    def test_a_patch_from_another_state_of_the_file_is_placed_from_the_patch_alone(self):
        # Every row is in range, but the head's line at the context row's number is not that row: the patch was
        # not made from this file, so its line numbers say nothing, and a note the head would call string text is read.
        head = 'HELP = """\nUse this.\n"""\nX = 1\n'
        patch_text = '@@ -1,2 +1,3 @@\n X = 1\n+# TODO: implement the rest\n Y = 2\n'
        found = [("app/a.py", 2, "a comment marking unfinished work")]
        self.assertEqual(self.placed(head, patch_text), (found, found))

    def test_a_file_without_a_final_newline_is_placed_by_the_head(self):
        # Git marks the last row of such a file with a row of its own, which is neither added nor kept.
        head = 'PROMPT = "Review the \\\nchange carefully."\n\ndef total(items) -> int:\n    pass'
        patch_text = ('@@ -1,2 +1,5 @@\n PROMPT = "Review the \\\n change carefully."\n+\n+def total(items) -> int:\n'
                      '+    pass\n\\\\ No newline at end of file\n')
        found = [("app/a.py", 4, "a new function whose whole body is pass")]
        self.assertEqual(self.placed(head, patch_text), (found, []))

    def test_only_python_files_are_read_at_the_head(self):
        asked = []
        changed = source.File("app/b.py", "@@ -1,1 +1,2 @@\n x = 1\n+y = 2\n", "modified")
        files = [added("app/a.ts", "throw new Error('TODO')"), changed, added("app/c.py", "z = 1")]
        claims.check(files, "", "", "history", head_text=lambda path: asked.append(path) or "x = 1\n")
        self.assertEqual(asked, ["app/b.py"])  # A file the patch adds whole needs no head.

    def test_a_function_is_read_whole_with_its_docstring(self):
        # The rows in code after the docstring are its body: cut off there, the body would be in doubt.
        head = 'X = 1\n\ndef save() -> bool:\n    """Save the file.\n\n    Returns True when written.\n    """\n    pass\nY = 2\n'
        patch_text = ('@@ -1,3 +1,9 @@\n X = 1\n \n+def save() -> bool:\n+    """Save the file.\n+\n'
                      '+    Returns True when written.\n+    """\n+    pass\n Y = 2\n')
        found = [("app/a.py", 3, "a new function whose whole body is pass")]
        self.assertEqual(self.placed(head, patch_text), (found, found))

    def test_a_run_that_begins_inside_a_string_ends_where_code_follows(self):
        # Without the cut, the string's rows and the function after them are not one text to parse.
        head = 'HELP = """\nUse this.\n"""\n\ndef total() -> int:\n    pass\nX = 1\n'
        patch_text = '@@ -2,4 +2,6 @@\n Use this.\n """\n \n+def total() -> int:\n+    pass\n X = 1\n'
        found = [("app/a.py", 5, "a new function whose whole body is pass")]
        self.assertEqual(self.placed(head, patch_text), (found, []))  # From the hunk alone the quote leaves the start in doubt.

    def test_a_head_that_cannot_be_read_or_tokenized_leaves_the_hunk_alone(self):
        head = 'HELP = """\ndef render(items):\n    # TODO: implement streaming\n    pass\n"""\n'
        patch_text = "@@ -2,2 +2,3 @@\n+    # TODO: implement streaming\n def render(items):\n     pass\n"
        file = source.File("app/a.py", patch_text, "modified")
        alone = stub_kinds_with(file, None)
        self.assertEqual(alone, [("app/a.py", 2, "a comment marking unfinished work")])
        # Not under the reviewer's Python; a row past the file's last line; a path the reader cannot supply.
        for text in ("def broken(:\n", "x = 1\n", None):
            with self.subTest(text=text):
                self.assertEqual(stub_kinds_with(file, lambda path: text), alone)


class SummaryTests(unittest.TestCase):
    def test_a_clean_result_adds_nothing_to_the_comment(self):
        self.assertEqual(claims.summary(claims.check([added("app/a.py", "x = 1")], "Fix a", "Fixes a.", "author")), [])
        self.assertEqual(claims.summary(claims.check([added("app/a.py", "x = 1")], "Fix a", "", "missing")), [])
        self.assertEqual(claims.summary(None), [])

    def test_withheld_paths_are_not_published(self):
        with patch.dict(os.environ, {"REVIEW_WITHHELD_IDENTIFIERS": "secretproj"}):
            rows = claims.summary(claims.check([added("secretproj/a.py", "x = 1  # TODO implement")], "", "", "history"))
        self.assertIn("a withheld identifier", "\n".join(rows))
        self.assertNotIn("secretproj", "\n".join(rows))


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(policy.SETTING, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def review(self, change, model_findings=(), extra=()):
        args = cli.parser().parse_args(["--repo", self.root, "--cache-dir", str(Path(self.root) / "cache"),
                                        "--change", "org/repo#1", "--max-input-tokens", "6000", *extra])
        prompts = []

        def invoke(prompt, model, anchors, limit=engine.MAX_FINDINGS, **kwargs):
            prompts.append(prompt)
            return {"findings": list(model_findings), "dropped": [], "cursor_usage": None}

        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", side_effect=invoke), \
             seams.seam("post_comment", publication) as post:
            report, code = cli.run_request(args)
        return report, code, prompts, post

    def change(self, description="Adds regression tests for the cache.", truncated=False):
        files = [added("src/app/cache.py", "def evict(key) -> bool:", "    pass"),
                 added("src/billing/charge.py", "x = 1")]
        return source.Change(HEAD, files, "org/repo#1", title="Fix cache eviction", description=description,
                             description_truncated=truncated)

    def test_advisories_stay_out_of_the_prompt_the_cap_and_the_conclusion(self):
        model = [{"path": "src/app/cache.py", "line": 1, "end_line": 1, "title": "Bug", "message": "Broken.",
                  "severity": "high"}]
        report, code, prompts, post = self.review(self.change(), model, extra=["--post", "--max-findings", "1"])
        result = report["change_claims"]
        self.assertEqual([row["check"] for row in result["advisories"]], ["tests-claimed", "scope", "stub"])
        self.assertEqual(code, 0)
        self.assertEqual(report["state"], "reviewed")
        self.assertEqual(len(report["findings"]), 1)
        self.assertFalse(any("Placeholder" in prompt or "tests-claimed" in prompt for prompt in prompts))
        # The check run counts and annotations are those of the model finding alone.
        self.assertEqual(forge_status.annotations(report), forge_status.annotations(dict(report, change_claims={})))
        self.assertEqual(forge_status.facts(report), forge_status.facts(dict(report, change_claims={})))
        self.assertEqual(sarif.log(report), sarif.log(dict(report, change_claims={})))
        body = post.call_args.args[3]
        self.assertIn("Change claim advisories", body)
        self.assertIn("- Tests claimed: the title or description says", body)
        self.assertIn("- Scope: 1 changed file outside the areas the title and description name: "
                      "` src/billing/charge.py `.", body)
        self.assertIn("- Placeholder code at ` src/app/cache.py `:1 — a new function whose whole body is pass.", body)

    def test_the_review_reads_each_changed_python_file_at_the_head(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), "-c", "user.name=Fixture",
                                            "-c", "user.email=test@example.invalid", *args], text=True).strip()
        git("init", "-q")
        (Path(self.root) / "app").mkdir()
        (Path(self.root) / "app" / "a.py").write_text(
            'HELP = """\ndef render(items):\n    # TODO: implement streaming\n    pass\n"""\n')
        git("add", "app/a.py")
        git("commit", "-qm", "Render")
        patch_text = "@@ -2,2 +2,3 @@\n def render(items):\n+    # TODO: implement streaming\n     pass\n"
        file = source.File("app/a.py", patch_text, "modified")
        # With the head the checkout holds, and with a head it does not: the hunk is then placed alone.
        for seen, expected in ((git("rev-parse", "HEAD"), []),
                               ("a" * 40, [("app/a.py", 3, "a comment marking unfinished work")])):
            with self.subTest(head=seen[:7]):
                change = source.Change(seen, [file], "org/repo#1", title="Render items", description="Renders.")
                report, code, _, _ = self.review(change)
                self.assertEqual(report["change_claims"]["state"], "checked")
                self.assertNotIn("stubs_unchecked", report["change_claims"])
                self.assertEqual([(row["path"], row["line"], row["kind"])
                                  for row in report["change_claims"]["advisories"]], expected)
                self.assertEqual(code, 0)

    def test_a_truncated_description_states_why_the_claim_checks_did_not_run(self):
        report, code, _, post = self.review(self.change("Adds regression tests" + source.TRUNCATED, truncated=True),
                                            extra=["--post"])
        result = report["change_claims"]
        self.assertEqual(result["claims"], "skipped")
        self.assertEqual([row["check"] for row in result["advisories"]], ["stub"])
        self.assertIn("Claim checks skipped: the description is truncated", post.call_args.args[3])
        self.assertEqual(code, 0)

    def test_a_failing_check_leaves_the_review_and_its_result_alone(self):
        with patch.object(claims, "stubs", side_effect=RuntimeError("boom")):
            report, code, _, post = self.review(self.change(), extra=["--post"])
        self.assertEqual((report["state"], code), ("reviewed", 0))
        self.assertEqual(report["change_claims"]["claims"], "failed")
        self.assertIn("Claim checks did not finish", post.call_args.args[3])

    def test_the_checks_are_on_by_default(self):
        os.environ.pop(claims.SETTING, None)
        report, _, _, _ = self.review(self.change())
        self.assertEqual(report["change_claims"]["state"], "checked")
        self.assertEqual(len(report["change_claims"]["advisories"]), 3)

    def test_the_setting_or_the_flag_turns_them_off(self):
        for env, extra, reason in (("0", [], "turned off by REVIEW_CLAIM_CHECKS=0"),
                                   (" 0 ", [], "turned off by REVIEW_CLAIM_CHECKS=0"),
                                   ("1", ["--no-claim-checks"], "turned off by --no-claim-checks")):
            with self.subTest(env=env, extra=extra), patch.dict(os.environ, {claims.SETTING: env}):
                report, code, _, post = self.review(self.change(), extra=["--post", *extra])
                self.assertEqual(report["change_claims"], {"state": "disabled", "reason": reason, "advisories": []})
                self.assertNotIn("Change claim advisories", post.call_args.args[3])
                self.assertEqual(code, 0)

    def test_a_value_other_than_0_leaves_them_on(self):
        for value in ("1", "", "yes", "off", "false"):
            with self.subTest(value=value), patch.dict(os.environ, {claims.SETTING: value}):
                report, _, _, _ = self.review(self.change())
                self.assertEqual(report["change_claims"]["state"], "checked")

    def test_an_estimate_reports_the_advisories_without_a_model_call(self):
        report, code, prompts, _ = self.review(self.change(), extra=["--estimate"])
        self.assertEqual(prompts, [])
        self.assertEqual(len(report["change_claims"]["advisories"]), 3)


class SettingTests(unittest.TestCase):
    def test_the_setting_is_saved_as_an_on_or_off_choice_defaulting_on(self):
        self.assertIn(claims.SETTING, setup.SETTINGS)
        validate = settings.VALIDATORS[claims.SETTING]
        self.assertEqual((validate("1", {}, None, {}), validate("0", {}, None, {})), ("1", "0"))
        for value in ("yes", "", "off", "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate(value, {}, None, {})
        field = next(row for row in settings.FIELDS if row["name"] == claims.SETTING)
        self.assertEqual((field["default"], field["kind"]), ("1", "choice"))

    def test_the_poller_passes_the_flag_only_when_the_setting_is_0(self):
        with tempfile.TemporaryDirectory() as root:
            project = project_from(dict(provider="github", url="https://github.com/acme/app", checkout=root,
                                        requester_ids=[7]))
            with patch.dict(os.environ):
                os.environ.pop(claims.SETTING, None)
                self.assertNotIn("--no-claim-checks", review_options(project, Path(root), "regular", None))
                for value, expected in (("1", False), ("yes", False), ("0", True)):
                    os.environ[claims.SETTING] = value
                    for tier in ("regular", "mid", "max"):
                        self.assertEqual("--no-claim-checks" in review_options(project, Path(root), tier, None), expected)
                    self.assertNotIn("--no-claim-checks", review_options(project, Path(root), "visual", None))
                    self.assertNotIn("--no-claim-checks", review_options(project, Path(root), "security", None))


if __name__ == "__main__":
    unittest.main()
