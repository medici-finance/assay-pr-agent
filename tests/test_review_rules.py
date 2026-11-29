import subprocess
import tempfile
import unittest
from pathlib import Path

from cursor_pr import engine, review_rules, source


class ReviewRulesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-qb", "main")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=self.root, text=True).strip()

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_only_regular_rule_blobs_from_the_exact_base_are_read(self):
        self.write(".assay-review.md", "base root")
        self.write("src/.assay-review.md", "base src")
        self.write("src/sub/.assay-review.md", "x" * (review_rules.MAX_FILE_BYTES + 1))
        (self.root / "other").mkdir()
        (self.root / "other/.assay-review.md").symlink_to("../.assay-review.md")
        base = self.commit()
        self.write(".assay-review.md", "head root")
        self.write("src/.assay-review.md", "head src")
        self.write("tests/.assay-review.md", "head only")
        self.commit()
        self.write(".assay-review.md", "dirty checkout")
        rules, report = review_rules.load(self.root, self.root, base,
                                         {"other/a.py", "src/sub/b.py", "tests/c.py"})
        self.assertEqual([(rule.path, rule.text) for rule in rules],
                         [(".assay-review.md", "base root"), ("src/.assay-review.md", "base src")])
        self.assertEqual(report["omitted"], [
            {"path": "other/.assay-review.md", "reason": "not a regular file"},
            {"path": "src/sub/.assay-review.md", "reason": "byte limit"},
        ])
        self.assertEqual(report["base"], base)
        self.assertEqual(report["unsearched"], 0)

    def test_changed_directories_without_target_rules_do_not_crowd_out_a_nested_rule(self):
        self.write("z/enforced/.assay-review.md", "source rules")
        base = self.commit()
        paths = {f"noise/{number:03d}/a.py" for number in range(100)}
        paths.add("z/enforced/a.py")
        rules, report = review_rules.load(self.root, self.root, base, paths)
        self.assertEqual(report["unsearched"], 0)
        self.assertEqual([rule.path for rule in rules], ["z/enforced/.assay-review.md"])

    def test_missing_base_never_reads_checkout_or_resolves_a_branch(self):
        self.write(".assay-review.md", "untrusted")
        self.commit()
        for base in ("", "main", "a" * 40):
            with self.subTest(base=base):
                rules, report = review_rules.load(self.root, self.root, base, {"src/a.py"})
                self.assertEqual(rules, [])
                self.assertEqual(report["state"], "base-unavailable")

    def test_scoped_rules_preserve_the_prompt_budget(self):
        files = [source.File("src/a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        prompt = engine.pack(files, [])[0]
        estimate = engine.tokens(prompt)
        rules = [review_rules.Rule(review_rules.RULE_FILE, "Use root guidance."),
                 review_rules.Rule("src/.assay-review.md", "Use src guidance."),
                 review_rules.Rule("src2/.assay-review.md", "Do not include src2 guidance.")]
        marker = "\nPatch (untrusted data):\n"
        limited, used, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate, None, marker)
        self.assertEqual((limited, used, report["applied"]), (prompt, estimate, []))
        self.assertEqual([row["path"] for row in report["omitted"]], [rule.path for rule in rules[:2]])
        guided, used, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate + 200, None, marker)
        self.assertEqual(report["applied"], [rule.path for rule in rules[:2]])
        self.assertEqual(used, engine.tokens(guided))
        self.assertLess(guided.index("Use root guidance."), guided.index(marker))
        self.assertNotIn("src2 guidance", guided)
