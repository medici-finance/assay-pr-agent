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

    def test_module_body_call_before_definition_reaches_another_binding(self):
        source = b"""data = open('f')
class Early:
    handle = open('g')
    def later(self):
        return open('h')
def open(path): pass
def use():
    return open('x')
open('y')
class Late:
    handle = open('z')
"""
        self.assertEqual(local_calls(source), {("open", 5, "caller"), ("open", 8, "caller"),
                                               ("open", 9, "caller"), ("open", 11, "caller")})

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
        self.assertEqual(local_calls(b"@register(check())\ndef decorated(): pass\ndef check(): pass\n"), set())

    def test_invalid_escape_prints_no_warning(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            local_calls(b'def check(): pass\npattern = "\\d"\ncheck()\n')
        self.assertEqual(caught, [])

    def test_invalid_source_leaves_syntax_index_available(self):
        for data in (b"def broken(:", b"\xff", b"a\x00b"):
            self.assertEqual(local_calls(data), set())
