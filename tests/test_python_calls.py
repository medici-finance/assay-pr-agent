import unittest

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

    def test_invalid_source_leaves_syntax_index_available(self):
        for data in (b"def broken(:", b"\xff", b"a\x00b"):
            self.assertEqual(local_calls(data), set())
