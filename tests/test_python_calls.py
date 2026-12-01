import sys
import unittest
import warnings
from unittest.mock import patch

from cursor_pr import python_calls

from cursor_pr.python_calls import local_calls


class LocalCallsTests(unittest.TestCase):
    def test_compiler_scope_distinguishes_module_calls_from_namesakes(self):
        source = b"""def check(): pass
def direct():
    return check()
def shadow(check):
    return check()
def enclosing(check):
    def inner():
        return check()
class Reviewer:
    def run(self):
        return check()
def attr(obj):
    return obj.check()
"""
        self.assertEqual(local_calls(source), {("check", 3, "caller"), ("check", 11, "caller")})

    def test_conditional_rebinding_deletion_and_nested_global_are_ambiguous(self):
        for mutation in (b"if flag: check = other", b"del check", b"from other import check",
                         b"def update():\n    global check\n    check = other",
                         b"def update(x=(check := other)): pass"):
            with self.subTest(mutation=mutation):
                self.assertEqual(local_calls(b"def check(): pass\n" + mutation + b"\ncheck()\n"), set())

    def test_comprehension_and_lambda_can_shadow_module_names(self):
        self.assertEqual(local_calls(b"def run(): pass\n[run() for run in choices]\n"
                                    b"callback = lambda run: run()\nrun()\n"), {("run", 4, "caller")})

    def test_function_named_like_a_builtin_is_never_a_call_target(self):
        # Module init can reach the builtin before the definition, directly or through a helper.
        for source in (b"data = open('f')\ndef open(path): pass\ndef use():\n    return open('x')\nopen('y')\n",
                       b"def load():\n    return open('cfg')\nCONFIG = load()\ndef open(path): pass\n"):
            with self.subTest(source=source):
                self.assertFalse({row for row in local_calls(source) if row[0] == "open"})
        self.assertEqual(local_calls(b"def check(): pass\ndef load():\n    return check()\nCONFIG = load()\n"),
                         {("check", 3, "caller"), ("load", 4, "caller")})

    def test_only_names_the_index_can_look_up_are_targets(self):
        self.assertEqual(local_calls(b"def go(): pass\ndef run(): pass\ngo()\nrun()\n"), {("run", 4, "caller")})

    def test_each_source_line_is_encoded_once(self):
        encoded = []

        class Line(str):
            def encode(self, *args, **kwargs):
                encoded.append(self)
                return str.encode(self, *args, **kwargs)

        real = python_calls.re.split
        source = b"def check(): pass\n" + b"check(); " * 2000 + b"\n"
        with patch.object(python_calls.re, "split", lambda *a, **k: [Line(v) for v in real(*a, **k)]):
            self.assertEqual(local_calls(source), {("check", 2, "caller")})
        self.assertLessEqual(len(encoded), source.count(b"\n") + 1)

    def test_definition_must_be_spelled_as_its_name(self):
        self.assertEqual(local_calls("def ｃｈｅｃｋ(): pass\ncheck()\n".encode()), set())
        self.assertEqual(local_calls(b"async def check (): pass\ncheck()\n"), {("check", 2, "caller")})

    def test_caller_must_be_spelled_as_the_definition(self):
        source = "def check(): pass\nｃｈｅｃｋ()\ncheck()\n".encode()
        self.assertEqual(local_calls(source), {("check", 3, "caller")})

    def test_lone_carriage_return_keeps_git_line_numbers(self):
        self.assertEqual(local_calls(b"def check(): pass\nx = 1 # note\rmore = 2\ncheck()\r\ncheck()\n"),
                         {("check", 3, "caller"), ("check", 4, "caller")})

    def test_crlf_file_maps_lines_once(self):
        source = b"def check(): pass\r\n" + b"check()\r\n" * 50
        real = python_calls.re.finditer
        with patch.object(python_calls.re, "finditer", side_effect=real) as scan:
            found = local_calls(source)
        self.assertEqual(found, {("check", n, "caller") for n in range(2, 52)})
        self.assertEqual(scan.call_count, 1)

    def test_parts_evaluated_by_the_enclosing_scope_are_callers(self):
        source = b"""def check(): pass
@register(check())
def decorated(x=check(), *, y=check()): pass
class Kind(base(check())): pass
rows = [x for x in check()]
callback = lambda z=check(): z
"""
        self.assertEqual(local_calls(source), {("check", n, "caller") for n in (2, 3, 4, 5, 6)})
        self.assertEqual(local_calls(b"def check(): pass\ndef generic[T](x=check()): pass\n"), {("check", 2, "caller")})

    def test_invalid_escape_prints_no_warning(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            local_calls(b'def check(): pass\npattern = "\\d"\ncheck()\n')
        self.assertEqual(caught, [])

    def test_invalid_source_leaves_syntax_index_available(self):
        for data in (b"def broken(:", b"\xff", b"a\x00b", b"def f(): pass\nx = " + b"-" * 7000 + b"1\nf()\n"):
            self.assertEqual(local_calls(data), set())

    def test_lambda_and_comprehension_bodies_are_callers(self):
        source = b"""def check(): pass
callback = lambda: check()
rows = [check() for item in items]
pairs = {key: check() for key in items}
lazy = (check() for item in items if check())
def run():
    return [check() for item in items], (lambda value: check())
nested = [[check() for b in a] for a in items]
"""
        self.assertEqual(local_calls(source), {("check", n, "caller") for n in (2, 3, 4, 5, 7, 8)})
        # A loop target, a lambda parameter or an enclosing local still hides the module function.
        self.assertEqual(local_calls(b"def check(): pass\n[check() for check in items]\n"
                                    b"lambda check: check()\ndef run(check):\n    return [check() for x in y]\n"
                                    b"{a: check() for a in b for check in a}\n"), set())

    def test_eager_annotations_are_callers(self):
        source = b"def check(): return int\ndef run(x: check(), *args: check()) -> check(): pass\nlimit: check() = 1\n" \
                 b"def body():\n    local: check() = 1\n"
        # Python 3.14 defers annotations (PEP 649): there they never run when `def` does.
        eager = {("check", 2, "caller"), ("check", 3, "caller")} if sys.version_info < (3, 14) else set()
        self.assertEqual(local_calls(source), eager)
        with patch.object(python_calls.sys, "version_info", (3, 12)):
            self.assertEqual(local_calls(source), {("check", 2, "caller"), ("check", 3, "caller")})
        lazy = b"from __future__ import annotations\n" + source
        self.assertEqual(local_calls(lazy), set())
        with patch.object(python_calls.sys, "version_info", (3, 14)):
            self.assertEqual(local_calls(source), set())

    def test_a_function_named_like_a_scope_table_is_told_apart_from_it(self):
        source = b"def check(): pass\ndef genexpr(value=(item for item in items)): return check()\n" \
                 b"class lambda_box: pass\ndef listcomp(v=[x for x in y]): return check()\n"
        self.assertEqual(local_calls(source), {("check", 2, "caller"), ("check", 4, "caller")})
