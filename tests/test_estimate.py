import unittest
from collections import Counter
from itertools import combinations
from random import Random
from unittest.mock import patch

from tiktoken import get_encoding

from cursor_pr import cli, context, engine, fitting, source


TEXTS = ["def total(items):", "sum += item  # 🙂", "日本語のテキストです", "x = 1\n" * 50]


def count(name, text):
    return len(get_encoding(name).encode(text, disallowed_special=()))


class EstimateTests(unittest.TestCase):
    def test_indexed_removals_match_brute_force_as_counts_and_priorities_change(self):
        trial = Random(35)
        # Opposing counts, ties, an odd number of leaves, and exhausted priority groups.
        sizes = {f"{index:03}.py": (trial.randrange(1, 10), trial.randrange(1, 10)) for index in range(101)}
        priorities = {path: (bool(trial.randrange(2)), trial.randrange(4)) for path in sizes}
        order = engine.EncodingDropOrder(sizes, priorities)
        remaining = set(sizes)
        while remaining:
            counts = tuple(trial.randrange(25, 45) for _ in range(2))
            expected = min(remaining, key=lambda path: (
                priorities[path], max(total - size for total, size in zip(counts, sizes[path])), path,
            ))
            self.assertEqual(order.pop(counts), expected)
            remaining.remove(expected)

    def test_complementary_pair_matches_brute_force_with_priority_limits(self):
        trial = Random(36)
        sizes = {f"{index:02d}.py": (trial.randrange(-2, 10), trial.randrange(-2, 10)) for index in range(25)}
        priorities = {path: (True, index % 3) for index, path in enumerate(sizes)}
        for quotas in ({}, {(True, 0): 1}, {(True, 0): 2}, {(True, 1): 1, (True, 2): 2}):
            for counts in ((16, 8), (8, 16), (12, 12)):
                with self.subTest(quotas=quotas, counts=counts):
                    pairs = [
                        pair for pair in combinations(sizes, 2)
                        if all(count <= quotas.get(priority, 0)
                               for priority, count in Counter(priorities[path] for path in pair).items())
                    ]
                    expected = min(pairs, key=lambda pair: (
                        max(total - sum(sizes[path][index] for path in pair) for index, total in enumerate(counts)),
                        pair,
                    ), default=())
                    self.assertEqual(engine.complementary_pair(sizes, priorities, quotas, counts), expected)

    def test_the_encoding_follows_the_model(self):
        for model in ("gpt-5-codex", "GPT-4.1-mini", "gpt-4.5-preview", "o3-mini", "o1-preview", "gpt-4o", "o3", "o1"):
            with self.subTest(model=model):
                self.assertEqual(engine.estimate_models(model), ("gpt-4o",))
        for model in ("gpt-4-turbo", "gpt-3.5-turbo", "gpt-35-turbo"):
            with self.subTest(model=model):
                self.assertEqual(engine.estimate_models(model), ("gpt-4",))
        for model in ("claude-sonnet-4-5", "opus", "cursor-default", "gemini-2.5-pro", "gpt2",
                      "not-gpt-4-turbo", "", None):
            with self.subTest(model=model):
                self.assertEqual(engine.estimate_models(model), ("gpt-4", "gpt-4o"))

    def test_the_count_is_the_larger_where_no_encoding_is_known(self):
        self.assertGreater(engine.tokens("Initialize both encoders through PR-Agent"), 0)
        self.assertTrue(any(count("cl100k_base", text) != count("o200k_base", text) for text in TEXTS))
        for text in TEXTS:
            gpt4, gpt4o = count("cl100k_base", text), count("o200k_base", text)
            self.assertEqual((engine.tokens(text, None), engine.tokens(text, "claude-sonnet-4-5")), (max(gpt4, gpt4o),) * 2)
            self.assertEqual((engine.tokens(text, "gpt-4-turbo"), engine.tokens(text, "gpt-5")), (gpt4, gpt4o))

    def test_the_budget_uses_the_selected_model(self):
        files = [source.File("a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added"),
                 source.File("big.py", "@@ -0,0 +1,400 @@\n" + "".join(f"+value_{n} = compute({n})\n" for n in range(400)), "added")]
        with patch.object(engine, "estimate_models", wraps=engine.estimate_models) as counter:
            cli.fit(files[:1], [], 6000, model="gpt-4-turbo")
            # Over the limit, so the per-file sizes, the overhead and the recount are all counted too.
            degraded = cli.fit(files, [], 2500, model="gpt-4-turbo")[3]
        self.assertEqual(degraded, ["big.py"])
        self.assertGreater(len(counter.call_args_list), 4)
        self.assertEqual({call.args[0] for call in counter.call_args_list}, {"gpt-4-turbo"})

    def test_fallback_budget_uses_the_same_encoding_for_overhead_and_each_file(self):
        description = "日本語のテキストです" * 150
        large = source.File("large.py", "@@ -0,0 +1 @@\n+#" + " tiktoken" * 1000 + "\n", "added")
        small = source.File("tests/test_small.py", "@@ -0,0 +1 @@\n+#" + " tiktoken" * 120 + "\n", "added")
        files = [large, small]
        prompt = engine.pack(files, [], frozenset({large.path}), description=description)[0]
        limit = engine.tokens(prompt)
        _, estimated, _, degraded = cli.fit(files, [], limit, description=description)
        self.assertEqual((estimated, degraded), (limit, [large.path]))

    def test_unknown_model_ranks_files_by_reduction_in_the_limiting_count(self):
        files = [
            source.File("a.py", "@@ -0,0 +1 @@\n+#" + "日本語のテキストです" * 220 + "\n", "added"),
            source.File("b.py", "@@ -0,0 +1 @@\n+#" + " tiktoken" * 610 + "\n", "added"),
            source.File("c.py", "@@ -0,0 +1 @@\n+#" + " tiktoken" * 600 + "\n", "added"),
        ]
        expected = engine.pack(files, [], frozenset({"b.py"}))[0]
        limit = engine.tokens(expected)
        self.assertGreater(engine.tokens(engine.pack(files, [], frozenset({"a.py"}))[0]), limit)
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual((packed[0], estimated, degraded), (expected, limit, ["b.py"]))

    def test_unknown_model_keeps_context_that_fits_both_encodings(self):
        files = [source.File("a.py", "@@ -0,0 +1 @@\n+#" + " tiktoken" * 500 + "\n", "added")]
        rendered = engine.render_sections(files)
        packed = engine.pack(files, [], rendered=rendered)
        name = "change description"
        raw = {name: "日本語のテキストです" * 20}
        block = "# Change description\n" + raw[name]
        patch_counts = engine.token_counts(packed[0])
        context_counts = engine.token_counts(block)
        limit = max(patch_size + context_size for patch_size, context_size in zip(patch_counts, context_counts)) + 82
        self.assertGreater(max(patch_counts) + max(context_counts) + 80, limit)
        _, estimated, fates, text, _ = cli.with_context(
            files, [], packed, max(patch_counts), [], limit, engine.MAX_FINDINGS, (name,), raw, rendered=rendered,
        )
        self.assertEqual(fates, [{"name": name, "state": "included"}])
        self.assertEqual(text, block)
        self.assertLessEqual(estimated, limit)

    def test_file_fitting_reconsiders_which_encoding_limits_the_prompt(self):
        patches = (
            "日本語のテキストです" * 220, "日本語のテキストです" * 112,
            " tiktoken" * 450, " hello" * 550, " hello" * 550,
        )
        files = [
            source.File(f"{name}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for name, text in zip("abcde", patches)
        ]
        full_counts = engine.token_counts(engine.pack(files, [])[0])
        reduced_counts = engine.token_counts(engine.pack(files, [], frozenset({"a.py"}))[0])
        self.assertGreater(full_counts[0], full_counts[1])
        self.assertLess(reduced_counts[0], reduced_counts[1])
        expected = engine.pack(files, [], frozenset({"a.py", "c.py"}))[0]
        limit = engine.tokens(expected)
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual((packed[0], estimated, degraded), (expected, limit, ["a.py", "c.py"]))

    def test_short_context_is_measured_against_a_small_positive_allowance(self):
        name = "change description"
        raw = {name: "Fix typo"}
        text, fates = context.assemble((name,), raw, (16, 250))
        self.assertEqual(text, "# Change description\nFix typo")
        self.assertEqual(fates, [{"name": name, "state": "included"}])

    def test_unknown_model_considers_a_file_large_in_both_encodings(self):
        patches = ("日本語のテキストです" * 120, " tiktoken" * 360, " hello" * 1000)
        files = [
            source.File(f"{name}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for name, text in zip("abc", patches)
        ]
        expected = engine.pack(files, [], frozenset({"c.py"}))[0]
        limit = engine.tokens(expected)
        for name in ("a.py", "b.py"):
            self.assertGreater(engine.tokens(engine.pack(files, [], frozenset({name}))[0]), limit)
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual((packed[0], estimated, degraded), (expected, limit, ["c.py"]))

    def test_unknown_model_can_finish_a_batch_with_one_balanced_file(self):
        patches = (
            "日本語のテキストです" * 134, " tiktoken" * 400, " hello" * 1100, " hello" * 1400, " hello" * 200,
        )
        files = [
            source.File(f"{name}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for name, text in zip("abcde", patches)
        ]
        expected = engine.pack(files, [], frozenset({"c.py", "d.py"}))[0]
        limit = engine.tokens(expected)
        for name in ("a.py", "b.py"):
            self.assertGreater(engine.tokens(engine.pack(files, [], frozenset({name, "d.py"}))[0]), limit)
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual(degraded, ["c.py", "d.py"])
        self.assertEqual(estimated, limit)
        self.assertEqual(packed[0], expected)

    def test_unknown_model_restores_a_file_removed_early_in_the_batch(self):
        patches = (
            "नमस्ते दुनिया" * 94, "abcdefghijklmnop" * 600,
            " hello" * 960, " hello" * 120, " hello" * 120,
        )
        files = [
            source.File(f"{name}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for name, text in zip("abcde", patches)
        ]
        expected = engine.pack(files, [], frozenset({"a.py", "b.py"}))
        limit = engine.tokens(expected[0])
        for name in ("a.py", "b.py"):
            self.assertGreater(engine.tokens(engine.pack(files, [], frozenset({name, "c.py"}))[0]), limit)
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual(degraded, ["a.py", "b.py"])
        self.assertEqual(estimated, limit)
        self.assertEqual(packed, expected)

    def test_unknown_model_can_prefer_two_complementary_removals(self):
        patches = (
            "नमस्ते दुनिया" * 80, "abcdefghijklmnop" * 515, " hello" * 550,
            " hello" * 545, " hello" * 520, " hello" * 120,
        )
        files = [
            source.File(f"{name}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for name, text in zip("abcdef", patches)
        ]
        expected = engine.pack(files, [], frozenset({"a.py", "b.py"}))
        limit = engine.tokens(expected[0])
        packed, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual(degraded, ["a.py", "b.py"])
        self.assertEqual(estimated, limit)
        self.assertEqual(packed, expected)

    def test_unknown_model_finds_a_complementary_pair_outside_the_largest_two(self):
        patches = [
            "नमस्ते दुनिया" * 80, "abcdefghijklmnop" * 515, " hello" * 900, " hello" * 560,
            " hello" * 550, "বাংলাদেশ" * 110, "বাংলাদেশ" * 109, " hello" * 120,
        ] + ["abcdefghijklmnop" * 175] * 11
        files = [
            source.File(f"{index:02d}.py", "@@ -0,0 +1 @@\n+#" + text + "\n", "added")
            for index, text in enumerate(patches)
        ]
        expected = engine.pack(files, [], frozenset({"00.py", "01.py"}))
        limit = engine.tokens(expected[0])
        _, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertEqual(len(degraded), 2)
        self.assertLessEqual(estimated, limit)
        self.assertNotEqual(degraded, ["05.py", "06.py"])

    def test_unknown_model_recounts_bulk_restorations_in_batches(self):
        def change(path, words):
            return source.File(path, "@@ -0,0 +1 @@\n+#" + " hello" * words + "\n", "added")

        large = change("large.py", 3000)
        tests = [change(f"tests/test_{index:03}.py", 30) for index in range(80)]
        files = [large, change("small.py", 1500), *tests]
        limit = engine.tokens(engine.pack([large], [])[0]) + 10
        with patch.object(fitting, "pack", wraps=engine.pack) as pack:
            _, estimated, _, degraded = cli.fit(files, [], limit)
        self.assertIn("large.py", degraded)
        self.assertGreater(sum(file.path not in degraded for file in tests), 20)
        self.assertLessEqual(estimated, limit)
        full_packs = sum(len(call.args[0]) == len(files) for call in pack.call_args_list)
        self.assertLess(full_packs, 20)


if __name__ == "__main__":
    unittest.main()
