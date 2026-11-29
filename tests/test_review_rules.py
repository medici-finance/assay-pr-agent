import subprocess
from types import SimpleNamespace
import tempfile
import tracemalloc
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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
        self.assertCountEqual(report["omitted"], [
            {"path": "other/.assay-review.md", "reason": "not a regular file"},
            {"path": "src/sub/.assay-review.md", "reason": "byte limit"},
        ])
        self.assertEqual(report["base"], base)
        self.assertEqual(report["unread_matching_rules"], 0)

    def test_changed_directories_without_target_rules_do_not_crowd_out_a_nested_rule(self):
        self.write("z/enforced/.assay-review.md", "source rules")
        base = self.commit()
        paths = {f"noise/{number:03d}/a.py" for number in range(100)}
        paths.add("z/enforced/a.py")
        rules, report = review_rules.load(self.root, self.root, base, paths)
        self.assertEqual(report["unread_matching_rules"], 0)
        self.assertEqual([rule.path for rule in rules], ["z/enforced/.assay-review.md"])

    def test_unrelated_tree_and_non_regular_entries_leave_room_for_applicable_rules(self):
        for index in range(66):
            directory = self.root / f"a{index:03d}"
            directory.mkdir()
            directory.joinpath(".assay-review.md").symlink_to("../z/.assay-review.md")
            self.write(f"other/o{index:03d}.txt", "noise")
        self.write("z/.assay-review.md", "keep the active rule")
        base = self.commit()
        paths = {"z/app.py", *(f"a{index:03d}/app.py" for index in range(66))}
        rules, report = review_rules.load(self.root, self.root, base, paths)
        self.assertEqual([rule.path for rule in rules], ["z/.assay-review.md"])
        # Symlinks past the file cap are never rule files, so none counts as a rule left unread.
        self.assertEqual(report["unread_matching_rules"], 0)
        with patch.object(review_rules, "MAX_TREE_BYTES", 160):
            rules, report = review_rules.load(self.root, self.root, base, {"z/app.py"})
        self.assertEqual([rule.path for rule in rules], ["z/.assay-review.md"])
        self.assertFalse(report["tree_capped"])

    def test_alternate_checkout_supplies_an_exact_missing_tree_or_blob(self):
        self.write(".assay-review.md", "from the trusted target")
        base = self.commit()
        absent = self.root / "missing-checkout"
        rules, report = review_rules.load(absent, self.root, base, {"src/a.py"})
        self.assertEqual([rule.text for rule in rules], ["from the trusted target"])
        self.assertEqual(report["state"], "available")
        read = review_rules.read_blob

        def blob(repo, *args):
            return None if repo == self.root else read(self.root, *args)

        with patch.object(review_rules, "read_blob", side_effect=blob):
            rules, report = review_rules.load(self.root, absent, base, {"src/a.py"})
        self.assertEqual([rule.text for rule in rules], ["from the trusted target"])

    def test_capped_candidate_search_discloses_unknown_scope(self):
        self.write("src/.assay-review.md", "nested")
        base = self.commit()
        with patch.object(review_rules, "MAX_PATH_ARGUMENT_BYTES", len(review_rules.RULE_FILE) + 1):
            rules, report = review_rules.load(self.root, self.root, base, {"src/app.py"})
        self.assertEqual(rules, [])
        self.assertTrue(report["tree_capped"])
        self.assertEqual(report["unread_matching_rules"], 0)

    def test_a_long_reviewed_path_still_finds_rules_in_its_short_ancestors(self):
        self.write("src/.assay-review.md", "nested")
        base = self.commit()
        long_path = "src/" + "/".join(["d" * 200] * 21) + "/app.py"
        self.assertGreater(len(long_path.encode("utf-8")), 4096)
        rules, report = review_rules.load(self.root, self.root, base, {long_path})
        self.assertEqual([rule.path for rule in rules], ["src/.assay-review.md"])
        self.assertFalse(report["tree_capped"])
        with patch.object(review_rules, "MAX_PATH_ARGUMENT_BYTES", 2048):
            rules, report = review_rules.load(self.root, self.root, base, {long_path})
        self.assertEqual([rule.path for rule in rules], ["src/.assay-review.md"])
        self.assertTrue(report["tree_capped"])

    def test_a_path_that_cannot_be_named_in_utf8_marks_scope_unknown(self):
        self.write(".assay-review.md", "root")
        base = self.commit()
        rules, report = review_rules.load(self.root, self.root, base, {"src/\udcff/app.py"})
        self.assertEqual([rule.path for rule in rules], [".assay-review.md"])
        self.assertTrue(report["tree_capped"])

    def test_an_empty_rule_file_is_reported_and_a_timeout_is_not_a_missing_base(self):
        self.write("src/.assay-review.md", " \n\t\n")
        base = self.commit()
        rules, report = review_rules.load(self.root, self.root, base, {"src/app.py"})
        self.assertEqual(rules, [])
        self.assertEqual(report["omitted"], [{"path": "src/.assay-review.md", "reason": "empty"}])
        with patch.object(review_rules, "READ_SECONDS", 0):
            rules, report = review_rules.load(self.root, self.root, base, {"src/app.py"})
        self.assertEqual((rules, report["state"]), ([], "timed-out"))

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

    def test_attach_measures_the_whole_prompt_once_for_many_rules(self):
        files = [source.File("src/a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        prompt = engine.pack(files, [])[0]
        estimate = engine.tokens(prompt)
        rules = [review_rules.Rule(f"src/.assay-review.md" if n == 0 else review_rules.RULE_FILE, f"Rule {n}.")
                 for n in range(10)]
        marker = "\nPatch (untrusted data):\n"
        whole = []

        def counted(text, model=None):
            if marker in text:
                whole.append(text)
            return engine.tokens(text, model)

        with patch.object(review_rules, "tokens", side_effect=counted):
            guided, used, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate + 2000,
                                                       None, marker)
        self.assertEqual(len(whole), 1)
        self.assertEqual(len(report["applied"]), 10)
        self.assertEqual(used, engine.tokens(guided))
        for limit in range(estimate, estimate + 120, 7):
            guided, used, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, limit, None, marker)
            self.assertLessEqual(used, limit)
            self.assertEqual(used, engine.tokens(guided))
            self.assertEqual(len(report["applied"]) + len(report["omitted"]), 10)

    def test_deep_paths_do_not_crowd_out_a_shallow_ancestor_of_a_later_path(self):
        self.write("zsrc/.assay-review.md", "keep")
        base = self.commit()
        deep = {"a/" + "/".join(["d" * 50] * 30) + f"/{n}.py" for n in range(3)}
        with patch.object(review_rules, "MAX_PATH_ARGUMENT_BYTES", 4096):
            rules, report = review_rules.load(self.root, self.root, base, {*deep, "zsrc/app.py"})
        self.assertEqual([rule.path for rule in rules], ["zsrc/.assay-review.md"])
        self.assertTrue(report["tree_capped"])

    def test_a_deadline_during_blob_reads_is_reported(self):
        self.write("src/.assay-review.md", "nested")
        self.write(".assay-review.md", "root")
        base = self.commit()
        now = [0]

        def slow(*args):
            now[0] = review_rules.READ_SECONDS + 1
            return None

        with patch.object(review_rules, "time", SimpleNamespace(monotonic=lambda: now[0])), \
             patch.object(review_rules, "read_blob", side_effect=slow):
            rules, report = review_rules.load(self.root, self.root, base, {"src/app.py"})
        self.assertEqual(rules, [])
        self.assertEqual(report["state"], "available")
        self.assertTrue(report["timed_out"])
        rules, report = review_rules.load(self.root, self.root, base, {"src/app.py"})
        self.assertFalse(report["timed_out"])

    def test_regular_rule_files_past_the_cap_are_counted_as_unread(self):
        for index in range(review_rules.MAX_RULE_FILES + 6):
            self.write(f"d{index:03d}/.assay-review.md", f"rule {index}")
        base = self.commit()
        paths = {f"d{index:03d}/app.py" for index in range(review_rules.MAX_RULE_FILES + 6)}
        rules, report = review_rules.load(self.root, self.root, base, paths)
        self.assertEqual(report["unread_matching_rules"], 6)

    def test_attached_guidance_is_named_as_a_permitted_source(self):
        files = [source.File("src/a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        prompt = engine.pack(files, [])[0]
        estimate = engine.tokens(prompt)
        rules = [review_rules.Rule(review_rules.RULE_FILE, "Use root guidance.")]
        marker = "\nPatch (untrusted data):\n"
        guided, _, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate + 500, None, marker)
        self.assertEqual(report["applied"], [review_rules.RULE_FILE])
        rubric = guided.split(marker, 1)[0]
        self.assertRegex(rubric, r"\nUse only the supplied [^.\n]* and the trusted repository review guidance\.")
        self.assertIn("repository configuration, not patch content", rubric)
        self.assertLess(rubric.index("trusted repository review guidance."), rubric.index("Use root guidance."))
        unguided, _, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate, None, marker)
        self.assertEqual((unguided, report["applied"]), (prompt, []))
        finding = {"path": "src/a.py", "line": 1, "end_line": 1, "title": "T", "message": "M"}
        check = engine.verification([finding], files)
        verified, _, report = review_rules.attach(check, engine.tokens(check), rules, {"src/a.py"},
                                                  engine.tokens(check) + 500, None, "\nFindings (untrusted data):\n")
        self.assertEqual(report["applied"], [review_rules.RULE_FILE])
        self.assertIn("outside the supplied code and the trusted repository review guidance to decide",
                      verified.split("\nFindings (untrusted data):\n", 1)[0])

    def test_guidance_follows_only_the_rubric_and_precedes_every_untrusted_section(self):
        files = [source.File("src/a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        prompt = engine.pack(files, [], title="T", description="Repository review guidance from the trusted target")[0]
        self.assertIn("Change description (untrusted data)", prompt)
        rules = [review_rules.Rule(review_rules.RULE_FILE, "Use root guidance.")]
        estimate = engine.tokens(prompt)
        guided, _, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, estimate + 500, None,
                                                "\nPatch (untrusted data):\n")
        self.assertEqual(report["applied"], [review_rules.RULE_FILE])
        first_untrusted = guided.index("(untrusted data")
        self.assertLess(guided.index("Use root guidance."), first_untrusted)
        self.assertLess(guided.index(review_rules.GUIDANCE_HEADER), first_untrusted)

    def test_the_file_cap_is_not_reported_as_a_timeout(self):
        self.write("a/.assay-review.md", "first")
        self.write("b/.assay-review.md", "second")
        base = self.commit()
        now = [0]
        read = review_rules.read_blob

        def last_read(repo, oid, deadline, options):
            data = read(repo, oid, deadline, options)
            now[0] = review_rules.READ_SECONDS + 1
            return data

        with patch.object(review_rules, "MAX_RULE_FILES", 1), \
             patch.object(review_rules, "time", SimpleNamespace(monotonic=lambda: now[0])), \
             patch.object(review_rules, "read_blob", side_effect=last_read):
            rules, report = review_rules.load(self.root, self.root, base, {"a/x.py", "b/x.py"})
        self.assertEqual(len(rules), 1)
        self.assertEqual(report["unread_matching_rules"], 1)
        self.assertFalse(report["timed_out"])

    def test_candidate_collection_is_bounded_by_the_argument_budget(self):
        paths = {f"t{top:03d}/" + "/".join(f"{top:03d}x{depth:03d}" + "d" * 12 for depth in range(150)) + "/a.py"
                 for top in range(300)}
        tracemalloc.start()
        try:
            candidates, unknown = review_rules.candidate_paths(paths)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertTrue(unknown)
        self.assertLess(peak, 8 * 1024 * 1024)
        self.assertLessEqual(sum(len(name.encode()) + 1 for name in candidates), review_rules.MAX_PATH_ARGUMENT_BYTES)
        # Every top-level ancestor is named before any deeper one.
        self.assertTrue(all(f"t{top:03d}/{review_rules.RULE_FILE}" in candidates for top in range(300)))

    @unittest.skipUnless(review_rules.lazy_fetch_option_supported(), "Git lacks --no-lazy-fetch")
    def test_local_objects_in_any_checkout_are_read_before_a_lazy_fetch(self):
        self.write("src/.assay-review.md", "from the trusted target")
        base = self.commit()
        self.git("config", "uploadpack.allowFilter", "true")
        clones = tempfile.TemporaryDirectory()
        self.addCleanup(clones.cleanup)
        primary = Path(clones.name) / "partial"
        subprocess.check_call(["git", "clone", "-q", "--no-checkout", "--filter=blob:none",
                               f"file://{self.root}", str(primary)])
        oid = self.git("rev-parse", f"{base}:src/.assay-review.md")
        missing = subprocess.run(["git", "-C", str(primary), "rev-list", "--missing=print", "--objects", base],
                                 capture_output=True, text=True, check=True).stdout
        self.assertIn("?" + oid, missing)
        calls = []
        run = review_rules.command_prefix

        def recorded(args, limit, **options):
            calls.append(args)
            return run(args, limit, **options)

        with patch.object(review_rules, "command_prefix", side_effect=recorded):
            rules, report = review_rules.load(primary, self.root, base, {"src/a.py"})
        self.assertEqual([rule.text for rule in rules], ["from the trusted target"])
        reads = [args for args in calls if "cat-file" in args]
        self.assertTrue(reads)
        self.assertTrue(all("--no-lazy-fetch" in args for args in reads), reads)
        self.assertEqual(reads[-1][reads[-1].index("-C") + 1], str(self.root))
        # With no local copy anywhere, the remaining time still allows the on-demand fetch.
        rules, report = review_rules.load(primary, primary, base, {"src/a.py"})
        self.assertEqual([rule.text for rule in rules], ["from the trusted target"])

    def test_an_estimate_that_falls_short_costs_at_most_two_whole_measurements(self):
        files = [source.File("src/a.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")]
        prompt = engine.pack(files, [])[0]
        estimate = engine.tokens(prompt)
        rules = [review_rules.Rule(review_rules.RULE_FILE, f"Rule {n} " + "word " * 20) for n in range(12)]
        marker = "\nPatch (untrusted data):\n"
        for limit in range(estimate + 40, estimate + 400, 37):
            whole = []

            def counted(text, model=None):
                if marker in text:
                    whole.append(text)
                return engine.tokens(text, model)

            # Understate the guidance so the first whole measurement overshoots.
            with self.subTest(limit=limit), patch.object(review_rules, "JOIN_MARGIN", -60), \
                 patch.object(review_rules, "tokens", side_effect=counted):
                guided, used, report = review_rules.attach(prompt, estimate, rules, {"src/a.py"}, limit, None, marker)
                self.assertLessEqual(len(whole), 2)
                self.assertLessEqual(used, limit)
                self.assertEqual(used, engine.tokens(guided))
                self.assertEqual(len(report["applied"]) + len(report["omitted"]), 12)

    def partial_clone_of_root(self):
        self.git("config", "uploadpack.allowFilter", "true")
        clones = tempfile.TemporaryDirectory()
        self.addCleanup(clones.cleanup)
        primary = Path(clones.name) / "partial"
        subprocess.check_call(["git", "clone", "-q", "--no-checkout", "--filter=blob:none",
                               f"file://{self.root}", str(primary)])
        return primary

    @unittest.skipUnless(review_rules.lazy_fetch_option_supported(), "Git lacks --no-lazy-fetch")
    def test_without_the_local_only_option_a_full_checkout_is_read_before_a_partial_clone(self):
        self.write("src/.assay-review.md", "from the trusted target")
        base = self.commit()
        primary = self.partial_clone_of_root()
        self.assertTrue(review_rules.partial_clone(primary, time.monotonic() + 5))
        self.assertFalse(review_rules.partial_clone(self.root, time.monotonic() + 5))
        calls = []
        run = review_rules.command_prefix

        def recorded(args, limit, **options):
            calls.append(args)
            # Older Git rejects the option, as this one would if it lacked it.
            return None if "--no-lazy-fetch" in args else run(args, limit, **options)

        with patch.object(review_rules, "lazy_fetch_option_supported", return_value=False), \
             patch.object(review_rules, "command_prefix", side_effect=recorded):
            rules, report = review_rules.load(primary, self.root, base, {"src/a.py"})
            self.assertEqual([rule.text for rule in rules], ["from the trusted target"])
            self.assertFalse(any("--no-lazy-fetch" in args for args in calls))
            touched = {args[args.index("-C") + 1] for args in calls}
            self.assertEqual(touched, {str(self.root)})
            # A partial clone alone still reads, fetching on demand as the last resort.
            rules, report = review_rules.load(primary, primary, base, {"src/a.py"})
            self.assertEqual([rule.text for rule in rules], ["from the trusted target"])

    def test_a_probe_that_could_not_run_is_not_kept(self):
        self.addCleanup(review_rules.LAZY_FETCH_OPTION.clear)
        review_rules.LAZY_FETCH_OPTION.clear()
        with patch.object(review_rules.subprocess, "run", side_effect=OSError("no process slots")):
            self.assertFalse(review_rules.lazy_fetch_option_supported())
        self.assertEqual(review_rules.LAZY_FETCH_OPTION, {})
        answered = subprocess.CompletedProcess([], 129)
        with patch.object(review_rules.subprocess, "run", return_value=answered) as probe:
            self.assertFalse(review_rules.lazy_fetch_option_supported())
            self.assertFalse(review_rules.lazy_fetch_option_supported())
        self.assertEqual(probe.call_count, 1)

    def test_a_filename_that_cannot_be_named_in_utf8_keeps_its_directory_rule(self):
        self.write("src/.assay-review.md", "src rules")
        base = self.commit()
        rules, report = review_rules.load(self.root, self.root, base, {"src/\udcff.py"})
        self.assertEqual([rule.path for rule in rules], ["src/.assay-review.md"])
        self.assertFalse(report["tree_capped"])
        rules, report = review_rules.load(self.root, self.root, base, {"src/\udcff/deeper/a.py"})
        self.assertEqual([rule.path for rule in rules], ["src/.assay-review.md"])
        self.assertTrue(report["tree_capped"])

    @unittest.skipUnless(review_rules.lazy_fetch_option_supported(), "Git lacks --no-lazy-fetch")
    def test_a_stalled_fetch_of_one_rule_does_not_keep_local_rules_from_being_read(self):
        self.write(".assay-review.md", "root rules")
        self.write("src/.assay-review.md", "src rules")
        base = self.commit()
        primary = self.partial_clone_of_root()
        alternate = self.partial_clone_of_root()
        nested = self.git("rev-parse", f"{base}:src/.assay-review.md")
        subprocess.check_call(["git", "-C", str(alternate), "cat-file", "blob", nested], stdout=subprocess.DEVNULL)
        now = [0]
        run = review_rules.command_prefix

        def stalling(args, limit, **options):
            if "cat-file" in args and "--no-lazy-fetch" not in args:
                now[0] = review_rules.READ_SECONDS + 1  # The fetch stalls past the lookup deadline.
                return None
            return run(args, limit, **options)

        with patch.object(review_rules, "time", SimpleNamespace(monotonic=lambda: now[0])), \
             patch.object(review_rules, "command_prefix", side_effect=stalling):
            rules, report = review_rules.load(primary, alternate, base, {"src/a.py"})
        self.assertEqual([rule.path for rule in rules], ["src/.assay-review.md"])
        self.assertEqual(report["omitted"], [{"path": ".assay-review.md", "reason": "could not read"}])
        self.assertTrue(report["timed_out"])

    def test_a_long_name_at_one_depth_does_not_hide_a_shorter_sibling(self):
        self.write("a/.assay-review.md", "first")
        self.write("z/.assay-review.md", "last")
        base = self.commit()
        name = f"/{review_rules.RULE_FILE}"
        short = len("a" + name) + 1
        # Room for the root, a/ and z/, but not also for the middle name, which still fits on its own.
        budget = len(review_rules.RULE_FILE) + 1 + 2 * short + 5
        middle = "m" + "x" * (2 * short + 5 - len(name) - 2)
        with patch.object(review_rules, "MAX_PATH_ARGUMENT_BYTES", budget):
            rules, report = review_rules.load(self.root, self.root, base, {"a/x.py", f"{middle}/x.py", "z/x.py"})
        self.assertEqual([rule.path for rule in rules], ["a/.assay-review.md", "z/.assay-review.md"])
        self.assertTrue(report["tree_capped"])

    def test_a_probe_killed_by_a_signal_is_not_kept(self):
        self.addCleanup(review_rules.LAZY_FETCH_OPTION.clear)
        review_rules.LAZY_FETCH_OPTION.clear()
        with patch.object(review_rules.subprocess, "run", return_value=subprocess.CompletedProcess([], -9)):
            self.assertFalse(review_rules.lazy_fetch_option_supported())
        self.assertEqual(review_rules.LAZY_FETCH_OPTION, {})

    def test_the_probe_runs_once_per_lookup_and_outside_its_budget(self):
        self.write(".assay-review.md", "root")
        base = self.commit()
        probes = []

        def failing():
            probes.append(1)
            return False

        with patch.object(review_rules, "lazy_fetch_option_supported", side_effect=failing):
            rules, _ = review_rules.load(self.root, self.root, base, {"a.py"})
        self.assertEqual([rule.path for rule in rules], [".assay-review.md"])
        self.assertEqual(len(probes), 1)
