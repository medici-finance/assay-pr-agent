import io
import os
import json
import re
import sqlite3
import sys
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml

from cursor_pr import repo_index as index

REAL_RUN = subprocess.run


class RepositoryIndexTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.repo = Path(area.name) / "repo"
        self.repo.mkdir()
        self.cache = Path(area.name) / "cache"
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

    def commit(self, **files):
        for name, data in files.items():
            (self.repo / name).write_text(data)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_scoped_queries_and_reuse(self):
        base = self.commit(**{"a.py": "from service import payout\ndef dispatch():\n    return payout()\n",
                              "route.yaml": "route: dispatch\n"})
        self.assertFalse(index.lookup(self.cache, base, ["dispatch"]))
        self.assertFalse(self.cache.exists())
        self.assertEqual(index.build(self.repo, "HEAD", self.cache), (base, 2, 2))
        self.assertEqual(index.lookup(self.cache, base, ["dispatch"]),
                         [("a.py", 2, "definition"), ("route.yaml", 1, "text")])
        self.assertEqual(index.lookup(self.cache, base, ["payout"], kinds=["reference"]), [("a.py", 3, "reference")])
        self.assertEqual(index.lookup(self.cache, base, ["payout"], kinds=["import"]), [("a.py", 1, "import")])
        self.assertEqual(index.build(self.repo, base, self.cache)[2], 0)
        head = self.commit(**{"route.yaml": "route: other_route\n"})
        self.assertEqual(index.build(self.repo, head, self.cache)[2], 1)
        self.assertEqual(index.lookup(self.cache, head, ["dispatch"]), [("a.py", 2, "definition")])
        self.assertEqual(index.lookup(self.cache, base, ["dispatch"], kinds=["text"]), [("route.yaml", 1, "text")])
        final = self.commit(**{"route.yaml": "route: final_route\n"})
        index.build(self.repo, final, self.cache)
        self.assertFalse(index.lookup(self.cache, base, ["dispatch"]))
        with sqlite3.connect(self.cache/index.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM blobs").fetchone()[0], 3)

    def test_indexed_ancestor_stays_on_this_repository_and_history(self):
        base = self.commit(**{"app.py": "def execute(): pass"})
        index.build(self.repo, base, self.cache)
        self.git("checkout", "-qb", "side")
        side = self.commit(**{"other.py": "def other(): pass"})
        index.build(self.repo, side, self.cache)
        self.git("checkout", "-q", "--detach", base)
        head = self.commit(**{"config.yml": "action: execute"})
        self.assertEqual(index.indexed_ancestor(self.cache, self.repo, head), base)
        self.assertEqual(index.indexed_ancestor(self.cache, self.repo, side), side)
        clone = self.repo.parent / "other_checkout"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], check=True, stderr=subprocess.DEVNULL)
        self.assertIsNone(index.indexed_ancestor(self.cache, clone, head))

    def test_reads_git_objects_and_rollback(self):
        (self.repo/"linked.yaml").symlink_to(self.repo/"a.py")
        old = self.commit(**{"a.py": "def saved(): pass"})
        (self.repo/"a.py").write_text("def dirty(): pass")
        self.assertEqual(index.build(self.repo, old, self.cache)[1], 1)
        head = self.commit(**{"a.py": "def candidate(): pass"})
        with patch.object(index, "MAX_POSTINGS", 0), self.assertRaises(index.ReviewError):
            index.build(self.repo, head, self.cache)
        self.assertFalse(index.lookup(self.cache, head, ["candidate"]))
        self.assertEqual(index.lookup(self.cache, old, ["saved"]), [("a.py", 1, "definition")])

    def test_cli_skips_operator_mounted_checkouts(self):
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": [{"managed": False}]}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache)]
        with patch.object(sys, "argv", argv), patch.object(index, "build") as build:
            self.assertEqual(index.main(), 0)
            build.assert_not_called()
        projects.write_text(json.dumps({"projects": [{"managed": True, "provider": "github",
            "url": "https://github.com/example/demo", "requester_ids": [17]}]}))
        with patch.object(sys, "argv", argv), patch.object(index, "build", return_value=("f" * 40, 5, 2)) as build, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(index.main(), 0)
            build.assert_called_once_with(Path("/repos/github/github.com/example/demo/current"), "HEAD", self.cache,
                                          scheduled=True)

    def test_schedule_uses_the_reviewers_persistent_storage(self):
        root = Path(__file__).resolve().parents[1] / "k8s"
        deployed = next(d for d in yaml.safe_load_all((root/"pr-agent.yaml").read_text()) if d["kind"]=="Deployment")
        cron = yaml.safe_load((root/"repository-index.yaml").read_text())["spec"]
        job = cron["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(cron["concurrencyPolicy"], "Forbid")
        self.assertFalse(job["automountServiceAccountToken"])
        claims = {v["name"]:v["persistentVolumeClaim"]["claimName"] for v in job["volumes"] if "emptyDir" not in v}
        self.assertEqual(claims, {"state":"pr-agent-state", "repos":"pr-agent-repos"})
        selector = job["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
        self.assertEqual(selector["labelSelector"], deployed["spec"]["selector"])
        self.assertEqual(selector["topologyKey"], "kubernetes.io/hostname")
        mounts = {v["mountPath"]:v for v in job["containers"][0]["volumeMounts"]}
        self.assertEqual(mounts["/cache"]["subPath"], "cache")
        self.assertTrue(mounts["/repos"]["readOnly"])
        self.assertTrue(mounts["/config/projects.json"]["readOnly"])
        args = job["containers"][0]["args"]
        self.assertLess(float(args[args.index("--time-limit") + 1]), cron["jobTemplate"]["spec"]["activeDeadlineSeconds"])

    def test_index_job_has_writable_tmp_for_sqlite_temporary_files(self):
        root = Path(__file__).resolve().parents[1] / "k8s"
        job = yaml.safe_load((root/"repository-index.yaml").read_text())["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        container = job["containers"][0]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        mounts = {v["mountPath"]: v["name"] for v in container["volumeMounts"]}
        volumes = {v["name"]: v for v in job["volumes"]}
        self.assertIn("/tmp", mounts)
        self.assertIn("emptyDir", volumes[mounts["/tmp"]])

    def test_syntax_identifiers_match_whole_tokens(self):
        values = index.postings("javascript", b"const $total = 1;\nlet total$net = 2;\nconst total = 3;\n"
                                              b"class Box { #count = 0; }\n")
        self.assertEqual({row for row in values if row[0] in {"total", "net", "count"}},
                         {("total", 3, "definition")})

    def test_non_ascii_bytes_are_not_word_boundaries(self):
        values = index.postings("text", "résumé naïveté total_naïve total".encode())
        self.assertEqual(values, {("total", 1, "text")})

    def test_call_heavy_python_file_keeps_definitions(self):
        data = b"def check(): pass\n" + b"check()\n" * index.MAX_RECORDS
        values = index.postings("python", data)
        self.assertIn(("check", 1, "definition"), values)
        self.assertLessEqual(len(values), index.MAX_RECORDS)

    def test_checkout_key_is_lossless_for_non_utf8_paths(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"/nonexistent-index-test/\xff/.git\n")
        with patch.object(index.subprocess, "run", return_value=done):
            key = index.repository_key(["git"], {})
        self.assertEqual(key, b"/nonexistent-index-test/\xff/.git")
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(index.SCHEMA)
            db.execute("INSERT INTO owners(checkout,revision) VALUES(?,?)", (key, "f" * 40))
            self.assertEqual(db.execute("SELECT revision FROM owners WHERE checkout=?", (key,)).fetchone(), ("f" * 40,))

    def test_checkout_key_keeps_a_trailing_newline_in_the_path(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"/nonexistent-index-test/name\n\n")
        with patch.object(index.subprocess, "run", return_value=done):
            self.assertEqual(index.repository_key(["git"], {}), b"/nonexistent-index-test/name\n")

    def test_javascript_var_in_a_top_level_block_is_a_definition(self):
        values = index.postings("javascript", b"if (browser) { var payout = 1; let scoped = 2; }\n"
                                              b"function run() { if (x) { var inner = 3; } }\n")
        definitions = {term for term, _, kind in values if kind == "definition"}
        self.assertIn("payout", definitions)
        self.assertFalse({"scoped", "inner"} & definitions)

    def test_non_utf8_checkout_directory_is_indexed(self):
        odd = os.fsencode(self.repo.parent) + b"/odd\xff"
        try:
            os.mkdir(odd)
        except OSError:
            self.skipTest("file system requires UTF-8 names")
        base = self.commit(**{"a.py": "def payable(): pass\n"})
        repo = Path(os.fsdecode(odd)) / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(repo)], check=True, stderr=subprocess.DEVNULL)
        self.assertEqual(index.build(repo, "HEAD", self.cache)[0], base)
        self.assertEqual(index.indexed_ancestor(self.cache, repo, base), base)

    def test_lookup_shares_the_limit_between_terms_and_ranks_definitions_first(self):
        files = {f"a{n:02}.py": "from service import payout\nconfig = payout()\n" for n in range(30)}
        files["z.py"] = "def payout(): pass\ndef validate_payout(): pass\n"
        head = self.commit(**files)
        index.build(self.repo, head, self.cache)
        self.assertIn(("z.py", 2, "definition"), index.lookup(self.cache, head, ["config", "validate_payout"]))
        self.assertIn(("z.py", 1, "definition"), index.lookup(self.cache, head, ["payout"]))
        found = index.lookup(self.cache, head, ["config", "validate_payout"], limit=4)
        self.assertEqual(found, sorted(found))
        self.assertEqual(len(found), 4)
        many = ["validate_payout"] + [f"aaa_{n:02}" for n in range(40)]
        self.assertEqual(index.lookup(self.cache, head, many), [("z.py", 2, "definition")])

    def test_python_module_and_class_assignments_are_definitions(self):
        values = index.postings("python", b"TIMEOUT = 30\nfirst, second = 1, 2\nclass Config:\n    limit = 5\n"
                                          b"def run():\n    local = 1\nobj.attr = 3\nif flag:\n    maybe = 1\n")
        self.assertTrue({("TIMEOUT", 1, "definition"), ("first", 2, "definition"), ("second", 2, "definition"),
                         ("limit", 4, "definition")} <= values)
        for reference in (("local", 6), ("obj", 7), ("attr", 7), ("maybe", 9)):
            self.assertIn((*reference, "reference"), values)

    def test_python_caller_replaces_reference_at_the_same_place(self):
        values = index.postings("python", b"def check(): pass\ncheck()\nhandler = check\n")
        self.assertIn(("check", 2, "caller"), values)
        self.assertNotIn(("check", 2, "reference"), values)
        self.assertIn(("check", 3, "reference"), values)

    def test_function_local_variables_are_not_definitions(self):
        cases = {"javascript": b"const payout = 1;\nfunction run() {\n  const result = 2;\n  const f = () => { let other = 3; };\n}\n",
                 "typescript": b"export const payout = 1;\nclass A { run(): void { const result = 2; let other = 3; } }\n",
                 "go": b"package p\nvar payout = 1\nfunc run() {\n  var result = 2\n  f := func() { const other = 3 }\n}\n",
                 "java": b"class A {\n  int payout = 1;\n  void run() { int result = 2; Runnable r = () -> { int other = 3; }; }\n}\n"}
        for lang, data in cases.items():
            with self.subTest(lang=lang):
                definitions = {term for term, _, kind in index.postings(lang, data) if kind == "definition"}
                self.assertIn("payout", definitions)
                self.assertFalse({"result", "other"} & definitions)

    def test_build_survives_worktree_replaced_during_the_build(self):
        base = self.commit(**{"a.py": "def payable(): pass\n"})
        worktree = self.repo.parent / "worktree"
        self.git("worktree", "add", "-q", "--detach", str(worktree), base)
        real = index.resolve

        def resolve_then_remove(args, env, revision, *rest):
            commit = real(args, env, revision, *rest)
            subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", "--force", str(worktree)], check=True)
            return commit

        with patch.object(index, "resolve", resolve_then_remove):
            self.assertEqual(index.build(worktree, "HEAD", self.cache)[:2], (base, 1))
        self.assertEqual(index.lookup(self.cache, base, ["payable"]), [("a.py", 1, "definition")])

    def test_lookup_skips_terms_that_are_not_ascii_text(self):
        base = self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, base, self.cache)
        self.assertEqual(index.lookup(self.cache, base, ["bad\udcff", "payable"]), [("a.py", 1, "definition")])

    def test_late_definitions_survive_a_file_over_the_row_limit(self):
        body = b"".join(b"    other_%05d(value_%05d)\n" % (n, n) for n in range(index.MAX_RECORDS))
        values = index.postings("python", b"def run():\n" + body + b"def payable(): pass\n")
        self.assertEqual(len(values), index.MAX_RECORDS)
        self.assertIn(("run", 1, "definition"), values)
        self.assertIn(("payable", index.MAX_RECORDS + 2, "definition"), values)

    def test_blobless_clone_publishes_a_partial_snapshot_that_a_later_build_completes(self):
        base = self.commit(**{"a.py": "def payable(): pass\n", "big.py": "x = 1\n" * (index.MAX_FILE // 5)})
        self.git("config", "uploadpack.allowFilter", "true")
        clone = self.repo.parent / "blobless"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", self.repo.as_uri(), str(clone)],
                       check=True, stderr=subprocess.DEVNULL)
        # Unfetched blobs, even one over the size limit, are left out; the index never fetches.
        self.assertEqual(index.build(clone, "HEAD", self.cache), (base, 0, 0))
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT revision FROM partial").fetchall(), [(base,)])
        # Its misses would read as absent code, so the review never picks a partial snapshot.
        self.assertIsNone(index.indexed_ancestor(self.cache, clone, base))
        self.assertEqual(index.lookup(self.cache, base, ["payable"]), [])
        # A build of the same commit where its blobs are present completes the snapshot.
        self.assertEqual(index.build(self.repo, base, self.cache), (base, 1, 1))
        self.assertEqual(index.lookup(self.cache, base, ["payable"]), [("a.py", 1, "definition")])
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertFalse(db.execute("SELECT revision FROM partial").fetchall())
        # An unfetched blob at a path the index would skip anyway (an unsupported type) does not matter.
        head = self.commit(**{"image.png": "x" * (index.MAX_FILE + 1)})
        limited = self.repo.parent / "limited"
        subprocess.run(["git", "clone", "-q", f"--filter=blob:limit={index.MAX_FILE}", "--no-checkout",
                        self.repo.as_uri(), str(limited)], check=True, stderr=subprocess.DEVNULL)
        self.assertEqual(index.build(limited, "HEAD", self.cache)[:2], (head, 1))

    def test_cli_continues_after_any_error_in_one_repository(self):
        argv = ["cursor-review-index", "--repo", str(self.repo), "--cache-dir", str(self.cache)]
        with patch.object(sys, "argv", argv), patch.object(index, "build", side_effect=ValueError("bad")), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(index.main(), 1)
        self.assertIn("index unavailable (ValueError)", out.getvalue())

    def test_block_locals_bom_chained_assignment_and_typescript_module_files(self):
        java = index.postings("java", b"class Box { int payout = 1; static { int count = 0; } { int other = 1; } }\n")
        script = index.postings("javascript", b"class Box { static { const res = 1; } }\nfor (let idx = 0;;) {}\n"
                                              b"if (flag) { const tmp = 1; }\nconst payout = 1;\n")
        space = index.postings("typescript", b"namespace Api { export const payout = 1; }\n")
        for values in (java, script, space):
            definitions = {term for term, _, kind in values if kind == "definition"}
            self.assertIn("payout", definitions)
            self.assertFalse({"count", "other", "res", "idx", "tmp"} & definitions)
        self.assertEqual(index.postings("text", b"\xef\xbb\xbfroute: dispatch\n"),
                         {("route", 1, "text"), ("dispatch", 1, "text")})
        self.assertTrue({("FIRST", 1, "definition"), ("SECOND", 1, "definition")} <=
                        index.postings("python", b"FIRST = SECOND = None\n"))
        head = self.commit(**{"api.mts": "export function payable() {}\n", "cjs.cts": "export function settle() {}\n"})
        index.build(self.repo, head, self.cache)
        self.assertEqual(index.lookup(self.cache, head, ["payable", "settle"], kinds=["definition"]),
                         [("api.mts", 1, "definition"), ("cjs.cts", 1, "definition")])

    def test_callers_over_the_row_limit_are_kept_in_file_order(self):
        data = b"def check(): pass\n" + b"check()\n" * (index.MAX_RECORDS + 500)
        values = index.postings("python", data)
        callers = sorted(line for _, line, kind in values if kind == "caller")
        self.assertEqual(callers, list(range(2, index.MAX_RECORDS + 1)))

    def test_computed_method_key_is_a_reference(self):
        values = index.postings("javascript", b"class Box { [methodKey]() {} }\n")
        self.assertIn(("methodKey", 1, "reference"), values)
        self.assertNotIn(("methodKey", 1, "definition"), values)

    def test_python_caller_keeps_another_use_on_the_same_line(self):
        values = index.postings("python", b"def check(): pass\nhandlers.append(check); check()\ncheck()\n")
        self.assertTrue({("check", 2, "caller"), ("check", 2, "reference"), ("check", 3, "caller")} <= values)
        self.assertNotIn(("check", 3, "reference"), values)

    def test_destructured_and_dotted_names_are_definitions(self):
        values = index.postings("javascript", b"const { payout, rename: alias_name, deflt = fallback_value } = load();\n")
        self.assertTrue({("payout", 1, "definition"), ("alias_name", 1, "definition"),
                         ("deflt", 1, "definition")} <= values)
        self.assertIn(("rename", 1, "reference"), values)
        self.assertIn(("fallback_value", 1, "reference"), values)
        self.assertIn(("Payable", 1, "definition"), index.postings("typescript", b"namespace Outer.Payable {}\n"))

    def test_lookup_keeps_rare_terms_when_a_common_term_runs_out_of_time(self):
        revision = "a" * 40
        path = self.cache / index.database()
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(index.SCHEMA)
            db.executemany("INSERT INTO files VALUES(?,?,?,?)",
                           ((revision, f"f{n}.py", "python", f"{n:040x}") for n in range(1000)))
            db.executemany("INSERT INTO postings VALUES(?,?,?,?,?)",
                           (("python", f"{n:040x}", "self", line, "reference") for n in range(1000) for line in range(1, 101)))
            db.execute("INSERT INTO postings VALUES('python',?,'zz_rare',9,'definition')", (f"{998:040x}",))
            db.execute("INSERT INTO postings VALUES('python',?,'self',7,'definition')", (f"{999:040x}",))
        ticks = iter(range(10**9))
        with patch.object(index.time, "monotonic", lambda: next(ticks) / 1000):
            self.assertIn(("f999.py", 7, "definition"), index.lookup(self.cache, revision, ["self"]))
            found = index.lookup(self.cache, revision, ["self", "zz_rare"], kinds=["definition", "reference"])
        # Each term's own location: `self` defined in f999.py, the rare term in f998.py.
        self.assertIn(("f999.py", 7, "definition"), found)
        self.assertIn(("f998.py", 9, "definition"), found)

    def test_exact_identifier_and_multiline_import_anchors(self):
        name = b"x" * 96
        for language in ("text", "python"):
            values = index.postings(language, name + b"y()")
            self.assertFalse(any(term == name.decode() for term, _, _ in values))
        values = index.postings("go", b"package client\nimport `first\nsecond`")
        self.assertIn(("second", 3, "import"), values)
        self.assertNotIn(("second", 2, "import"), values)

    def test_grammars(self):
        for lang, data in {"go": b"package main\nfunc Payable() {}",
                           "java": b"class Test { public void Payable() {} }",
                           "javascript": b"export function Payable() {}",
                           "typescript": b"export function Payable(): void {}",
                           "tsx": b"export function Payable() { return <p/> }"}.items():
            with self.subTest(lang=lang):
                self.assertTrue(any(s == "Payable" and k == "definition" for s, n, k in index.postings(lang, data)))

    def test_declarations_beyond_functions_and_classes(self):
        for lang, data in {"typescript": [b"abstract class Payable {}", b"function Payable(): void;",
                                          b"interface Api { Payable(): void }",
                                          b"abstract class Base { abstract Payable(): void }",
                                          b"namespace Payable {}", b"module Payable {}",
                                          b"class Box { public Payable = 1; }", b"interface Api { Payable: number }"],
                           "javascript": [b"function* Payable() {}", b"class Box { Payable = 1; }"],
                           "java": [b"record Payable(int amount) {}", b"@interface Payable {}",
                                    b"enum Kind { Payable }"],
                           "go": [b"package main\nconst Payable = 1", b"package main\nvar Other, Payable int",
                                  b"package main\ntype Payable = Base", b"package main\ntype Api interface { Payable() }"]}.items():
            for source in data:
                with self.subTest(lang=lang, source=source):
                    self.assertTrue(any(s == "Payable" and k == "definition"
                                        for s, n, k in index.postings(lang, source)))

    def second_repository(self, name="second"):
        other = self.repo.parent / name
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True)
        for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.test")):
            subprocess.run(["git", "-C", str(other), "config", key, value], check=True)
        return other

    def commit_in(self, repo, **files):
        for name, data in files.items():
            (repo / name).write_text(data)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]).decode().strip()

    def counts(self):
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("owners", "files", "blobs", "postings")}

    def test_snapshots_of_projects_removed_from_the_configuration_are_released(self):
        shared = "def shared_helper(): pass\n"
        kept = self.commit(**{"a.py": "def payable(): pass\n", "s.py": shared})
        removed_repo = self.second_repository()
        removed = self.commit_in(removed_repo, **{"b.py": "def refundable(): pass\n", "s.py": shared})
        explicit_repo = self.second_repository("explicit")
        explicit = self.commit_in(explicit_repo, **{"c.py": "def operator_only(): pass\n"})
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        index.build(removed_repo, "HEAD", self.cache, scheduled=True)
        index.build(explicit_repo, "HEAD", self.cache)
        self.assertEqual(index.reconcile(self.cache, [self.repo]), 1)
        self.assertFalse(index.lookup(self.cache, removed, ["refundable"]))
        self.assertEqual(index.lookup(self.cache, kept, ["payable", "shared_helper"]),
                         [("a.py", 1, "definition"), ("s.py", 1, "definition")])
        self.assertEqual(index.lookup(self.cache, explicit, ["operator_only"]), [("c.py", 1, "definition")])
        # Only the removed checkout's unique blob (b.py) is gone; the shared s.py blob stays.
        self.assertEqual(self.counts()["blobs"], 3)
        self.assertEqual(index.reconcile(self.cache, [self.repo]), 0)
        # The daily Job reconciles after its builds.
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": []}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache)]
        with patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(index.main(), 0)
        self.assertFalse(index.lookup(self.cache, kept, ["payable"]))
        self.assertEqual(self.counts(), {"owners": 1, "files": 1, "blobs": 1, "postings": 1})

    def test_a_configured_path_that_now_holds_another_repository_releases_the_old_one(self):
        old = self.commit(**{"a.py": "def payable(): pass\n"})
        other = self.second_repository()
        new = self.commit_in(other, **{"b.py": "def refundable(): pass\n"})
        configured = self.repo.parent / "current"
        configured.symlink_to(self.repo)
        index.build(configured, "HEAD", self.cache, scheduled=True)
        configured.unlink()
        configured.symlink_to(other)
        index.build(configured, "HEAD", self.cache, scheduled=True)
        # The build does not release the old repository inside its own transaction, where a
        # large release could run past its deadline and roll the build back every day.
        self.assertEqual(index.lookup(self.cache, old, ["payable"]), [("a.py", 1, "definition")])
        index.reconcile(self.cache, [configured])
        self.assertFalse(index.lookup(self.cache, old, ["payable"]))
        self.assertEqual(index.lookup(self.cache, new, ["refundable"]), [("b.py", 1, "definition")])

    def test_release_queries_are_keyed_by_what_they_release(self):
        statements = []
        real = sqlite3.connect

        def traced(*args, **kwargs):
            db = real(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        other = self.second_repository()
        self.commit_in(other, **{"b.py": "def refundable(): pass\n"})
        with patch.object(index.sqlite3, "connect", traced):
            index.build(other, "HEAD", self.cache, scheduled=True)
            for n in range(3):
                self.commit(**{"a.py": f"def payable_{n}(): pass\n"})
                index.build(self.repo, "HEAD", self.cache, scheduled=True)
            self.assertEqual(index.reconcile(self.cache, [self.repo]), 1)
        self.assertEqual(self.counts()["owners"], 2)
        plans = []
        with closing(real(self.cache / index.database())) as db:
            for statement in statements:
                if statement.lstrip().upper().startswith(("SELECT", "DELETE")):
                    plans += [row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
        self.assertTrue(any("postings" in plan for plan in plans))
        # The queues (`expired`, `dead_blobs`) are read one row at a time; the large tables never scanned.
        # SQLite before 3.36 writes `SCAN TABLE postings`.
        self.assertFalse([plan for plan in plans if re.match(r"SCAN (TABLE )?(postings|blobs|files)\b", plan)])

    def test_explicit_base_runs_keep_the_scheduled_snapshot(self):
        daily = self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        for n in range(2):
            base = self.commit(**{"b.py": f"def base_{n}(): pass\n"})
            index.build(self.repo, base, self.cache)
        self.assertEqual(index.lookup(self.cache, daily, ["payable"]), [("a.py", 1, "definition")])
        self.assertEqual(index.indexed_ancestor(self.cache, self.repo, daily), daily)
        # The next scheduled build replaces it; the snapshot count stays bounded.
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        self.assertFalse(index.lookup(self.cache, daily, ["payable"]))
        self.assertEqual(self.counts()["owners"], 2)

    def test_time_limit_leaves_time_for_later_repositories(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        with self.assertRaisesRegex(index.ReviewError, "time limit"):
            index.build(self.repo, "HEAD", self.cache, deadline=index.time.monotonic() - 1)
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": [
            {"managed": True, "provider": "github", "url": f"https://github.com/example/{name}", "requester_ids": [17]}
            for name in ("first", "second", "third")]}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache),
                "--time-limit", "1000"]
        deadlines = []

        def build(repo, revision, cache, *, scheduled, deadline):
            deadlines.append(deadline - index.time.monotonic())
            raise index.IndexLimit("Repository index time limit reached")

        with patch.object(sys, "argv", argv), patch.object(index, "build", build), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(index.main(), 0)
        self.assertLess(deadlines[0], 1000 - 2 * index.RESERVE_SECONDS + 1)
        self.assertGreater(deadlines[2], 1000 - 5)
        self.assertIn("index unavailable (Repository index time limit reached)", out.getvalue())
        # Releasing removed projects keeps to the run's time too.
        index.build(self.repo, "HEAD", self.cache)
        waits = []
        real = sqlite3.connect
        with patch.object(index.sqlite3, "connect", lambda *a, timeout, **k: waits.append(timeout) or real(*a, **k)):
            index.reconcile(self.cache, [], index.time.monotonic() + 5)
        self.assertLessEqual(waits[0], 5)

    def test_a_scheduled_run_does_not_fail_on_expected_refusals(self):
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": [{"managed": True, "provider": "github",
            "url": "https://github.com/example/demo", "requester_ids": [17]}]}))
        scheduled = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache)]
        explicit = ["cursor-review-index", "--repo", str(self.repo), "--cache-dir", str(self.cache)]
        for argv, error, code in ((scheduled, index.IndexLimit("Indexable source exceeds repository index limit"), 0),
                                  # Any other refusal, such as a corrupt checkout, still fails the Job.
                                  (scheduled, index.ReviewError("Repository tree unavailable"), 1),
                                  (scheduled, FileNotFoundError(2, "missing"), 0),
                                  (scheduled, ValueError("bad"), 1),
                                  # `git` missing from the image: the checkout exists, so it is not expected.
                                  (["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache)],
                                   FileNotFoundError(2, "git"), "exists"),
                                  (explicit, index.ReviewError("Indexable source exceeds repository index limit"), 1)):
            exists = code == "exists"
            with self.subTest(argv=argv[1], error=error), patch.object(sys, "argv", argv), \
                    patch.object(index, "build", side_effect=error), patch("sys.stdout", new_callable=io.StringIO), \
                    patch.object(index.os.path, "exists", return_value=exists):
                self.assertEqual(index.main(), 1 if exists else code)

    def test_a_second_writer_waits_for_the_first(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache)
        head = self.commit(**{"a.py": "def refundable(): pass\n"})
        waits = []
        real = sqlite3.connect

        def connect(*args, timeout=5.0, **kwargs):
            waits.append(timeout)
            return real(*args, timeout=timeout, **kwargs)

        holder = real(self.cache / index.database(), isolation_level=None, check_same_thread=False)
        holder.execute("BEGIN IMMEDIATE")
        timer = threading.Timer(0.5, holder.execute, ("COMMIT",))
        timer.start()
        self.addCleanup(holder.close)
        self.addCleanup(timer.join)
        with patch.object(index.sqlite3, "connect", connect):
            self.assertEqual(index.build(self.repo, "HEAD", self.cache)[:2], (head, 1))
        self.assertGreaterEqual(waits[0], 1800)

    def test_nested_declarations_are_locals(self):
        cases = {"python": b"def payable():\n    def inner(): pass\n    class Local: pass\n    type Alias = int\n",
                 "javascript": b"function payable() { function inner() {} class Local {} }\n",
                 "typescript": b"export function payable() { interface Local {} function inner(): void {} }\n",
                 "go": b"package p\nfunc payable() { type Local struct{ inner int } }\n",
                 "java": b"class A { void payable() { class Local { void inner() {} } } }\n"}
        for lang, data in cases.items():
            with self.subTest(lang=lang):
                definitions = {term for term, _, kind in index.postings(lang, data) if kind == "definition"}
                self.assertIn("payable", definitions)
                self.assertFalse({"inner", "Local", "Alias"} & definitions)
        values = index.postings("python", b"class Outer:\n    def method(self): pass\n    class Inner: pass\n")
        self.assertTrue({("Outer", 1, "definition"), ("method", 2, "definition"), ("Inner", 3, "definition")} <= values)

    def test_more_declaration_forms(self):
        for lang, data in {"typescript": [b"declare global { interface Payable {} }",
                                          b"declare global { const Payable: number; }",
                                          b"enum Kind { Payable }", b"enum Kind { Other, Payable = 2 }"],
                           "go": [b"package p\ntype S struct { Payable int }", b"package p\ntype S struct { a, Payable string }"],
                           "python": [b"type Payable = int\n", b"type Payable[T] = list[T]\n",
                                      b"class Box:\n    type Payable = int\n"]}.items():
            for source in data:
                with self.subTest(lang=lang, source=source):
                    self.assertTrue(any(s == "Payable" and k == "definition"
                                        for s, n, k in index.postings(lang, source)))
        values = index.postings("python", b"type Payable[Param] = list[Param]\n")
        self.assertNotIn(("Param", 1, "definition"), values)

    def test_indexed_ancestor_reads_a_cache_without_the_newer_tables(self):
        base = self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, base, self.cache)
        with closing(sqlite3.connect(self.cache / index.database())) as db, db:
            db.execute("DROP TABLE partial")
            db.execute("DROP TABLE scheduled")
        self.assertEqual(index.indexed_ancestor(self.cache, self.repo, base), base)

    def test_a_dangling_checkout_link_is_a_checkout_not_cloned_yet(self):
        link = self.repo.parent / "current"
        link.symlink_to(self.repo.parent / "not-yet")
        argv = ["cursor-review-index", "--repo", str(link), "--cache-dir", str(self.cache)]
        with patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out:
            index.main()
        self.assertIn("index unavailable (checkout not found)", out.getvalue())

    def test_partial_snapshots_do_not_evict_complete_ones(self):
        complete = self.commit(**{"a.py": "def payable(): pass\n"})
        self.git("config", "uploadpack.allowFilter", "true")
        clone = self.repo.parent / "blobless"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", self.repo.as_uri(), str(clone)],
                       check=True, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(clone), "checkout", "-q"], check=True, stderr=subprocess.DEVNULL)
        index.build(clone, "HEAD", self.cache, scheduled=True)
        for n in range(3):
            self.commit(**{f"b{n}.py": f"def later_{n}(): pass\n"})
            subprocess.run(["git", "-C", str(clone), "fetch", "-q", "origin"], check=True, stderr=subprocess.DEVNULL)
            partial = index.build(clone, "origin/HEAD", self.cache, scheduled=True)[0]
        self.assertEqual(index.indexed_ancestor(self.cache, clone, complete), complete)
        # a.py's blob is present, but a lookup does not answer from a partial snapshot either.
        self.assertEqual(index.lookup(self.cache, partial, ["payable"]), [])
        self.assertEqual(self.counts()["owners"], 2)

    def test_a_lock_held_past_the_deadline_is_an_expected_refusal(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache)
        head = self.commit(**{"a.py": "def refundable(): pass\n"})
        holder = sqlite3.connect(self.cache / index.database(), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        with self.assertRaises(index.IndexLimit):
            index.build(self.repo, head, self.cache, deadline=index.time.monotonic() + 0.2)

    def test_a_partial_scheduled_checkout_is_still_released(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        self.git("config", "uploadpack.allowFilter", "true")
        clone = self.repo.parent / "blobless"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", self.repo.as_uri(), str(clone)],
                       check=True, stderr=subprocess.DEVNULL)
        index.build(clone, "HEAD", self.cache, scheduled=True)
        self.assertEqual(self.counts()["owners"], 1)
        self.assertEqual(index.reconcile(self.cache, []), 1)
        self.assertEqual(self.counts()["owners"], 0)

    def test_cleanup_held_up_by_another_build_does_not_fail_the_scheduled_run(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        holder = sqlite3.connect(self.cache / index.database(), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        with self.assertRaises(index.IndexLimit):
            index.reconcile(self.cache, [], index.time.monotonic())
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": []}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache), "--time-limit", "0"]
        with patch.object(sys, "argv", argv), patch.object(index, "RESERVE_SECONDS", 0), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(index.main(), 0)
        self.assertIn("index cleanup deferred", out.getvalue())

    def test_writers_with_other_extraction_rules_keep_their_own_cache(self):
        base = self.commit(**{"a.py": "def payable(): pass\n"})
        self.assertEqual(index.build(self.repo, base, self.cache, scheduled=True)[2], 1)
        other = patch.object(index, "EXTRACTOR", index.EXTRACTOR + 1)
        with other:
            # Rows built by other rules are never served.
            self.assertIsNone(index.indexed_ancestor(self.cache, self.repo, base))
            self.assertEqual(index.lookup(self.cache, base, ["payable"]), [])
            self.assertEqual(index.build(self.repo, base, self.cache, scheduled=True), (base, 1, 1))
        # Alternating writers each keep their own snapshot; neither wipes the other.
        for _ in range(2):
            self.assertEqual(index.build(self.repo, base, self.cache, scheduled=True), (base, 1, 0))
            self.assertEqual(index.lookup(self.cache, base, ["payable"]), [("a.py", 1, "definition")])
            with other:
                self.assertEqual(index.build(self.repo, base, self.cache, scheduled=True), (base, 1, 0))
                self.assertEqual(index.indexed_ancestor(self.cache, self.repo, base), base)
        self.assertEqual(len(list((self.cache / index.DATABASE_DIR).glob("*.sqlite3"))), 2)
        # A new Python version or grammar package is another key too.
        self.assertIn(";3.", index.extractor_key())
        own = index.database()
        for change in (patch.object(index.sys, "version_info", (3, 99, 0)),
                       patch.object(index, "GRAMMAR_PACKAGES", index.GRAMMAR_PACKAGES + ("not-a-grammar",))):
            with self.subTest(change=change), change:
                self.assertNotEqual(index.database(), own)
                self.assertEqual(index.lookup(self.cache, base, ["payable"]), [])

    def test_a_build_never_deletes_another_keys_database(self):
        # An image still running may have it open, however old it looks.
        folder = self.cache / index.DATABASE_DIR
        folder.mkdir(parents=True)
        old = folder / "v1.sqlite3"
        old.write_bytes(b"")
        stale = index.time.time() - 365 * 86400
        os.utime(old, (stale, stale))
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache)
        self.assertTrue(old.exists())

    def test_cleanup_stops_at_its_deadline_and_keeps_what_it_released(self):
        other = self.second_repository()
        self.commit_in(other, **{f"m{n}.py": f"def refundable_{n}(): pass\n" for n in range(4)})
        index.build(other, "HEAD", self.cache, scheduled=True)
        now, clock = index.time.monotonic(), [0]
        real = index.release_blobs

        def slow(*args):
            real(*args)
            clock[0] += 10  # each step of the release takes a while

        with patch.object(index, "DRAIN_ROWS", 1), patch.object(index, "release_blobs", slow), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]), \
                self.assertRaises(index.IndexLimit):
            index.reconcile(self.cache, [], now + 25)
        # The snapshot is no longer served, and the steps done before the deadline were kept.
        self.assertEqual(self.counts()["owners"], 0)
        self.assertEqual(self.counts()["files"], 1)
        self.assertEqual(index.reconcile(self.cache, []), 0)
        self.assertEqual(self.counts(), {"owners": 0, "files": 0, "blobs": 0, "postings": 0})
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM orphans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM expired").fetchone()[0], 0)

    def test_a_build_publishes_before_it_deletes_what_expired(self):
        # Deleting an expired snapshot is never part of the build's transaction: a build that
        # runs out of time while deleting keeps its snapshot, and the next run deletes the rest.
        self.commit(**{f"m{n}.py": f"def payable_{n}(): pass\n" for n in range(4)})
        index.build(self.repo, "HEAD", self.cache)
        for n in range(2):
            self.commit(**{"z.py": f"def later_{n}(): pass\n"})
            index.build(self.repo, "HEAD", self.cache)
        head = self.commit(**{"z.py": "def refundable(): pass\n"})
        now, clock = index.time.monotonic(), [0]
        real = index.release_blobs

        def slow(*args):
            real(*args)
            clock[0] += 10

        with patch.object(index, "DRAIN_ROWS", 1), patch.object(index, "release_blobs", slow), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]):
            self.assertEqual(index.build(self.repo, head, self.cache, deadline=now + 25)[0], head)
        self.assertEqual(index.lookup(self.cache, head, ["refundable"]), [("z.py", 1, "definition")])
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM expired").fetchone()[0], 1)
        index.build(self.repo, head, self.cache)
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM expired").fetchone()[0], 0)

    def test_no_build_starts_once_the_time_limit_is_spent(self):
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": [
            {"managed": True, "provider": "github", "url": f"https://github.com/example/{name}", "requester_ids": [17]}
            for name in ("first", "second")]}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache),
                "--time-limit", "10"]
        now = index.time.monotonic()
        clock = [0]
        calls = []

        def build(repo, revision, cache, *, scheduled, deadline):
            calls.append(repo)
            clock[0] = 20
            raise index.IndexLimit("Repository index time limit reached")

        with patch.object(sys, "argv", argv), patch.object(index, "build", build), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(index.main(), 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("second/current: index skipped (time limit reached)", out.getvalue())
        # Resolving the revision is cut to the time left too.
        self.commit(**{"a.py": "def payable(): pass\n"})
        seen = []

        def run(args, **kwargs):
            if "rev-parse" in args and "--verify" in args:
                seen.append(kwargs["timeout"])
            return REAL_RUN(args, **kwargs)

        with patch.object(index.subprocess, "run", run):
            index.build(self.repo, "HEAD", self.cache, deadline=index.time.monotonic() + 3)
        self.assertLessEqual(seen[0], 3)

    def test_git_calls_are_cut_to_the_time_left(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        timeouts = {}
        real_run, real_prefix = index.subprocess.run, index.command_prefix

        def run(args, **kwargs):
            if "cat-file" in args:
                timeouts["cat-file"] = kwargs["timeout"]
            return real_run(args, **kwargs)

        def prefix(args, limit, *, timeout, env):
            timeouts["ls-tree"] = timeout
            return real_prefix(args, limit, timeout=timeout, env=env)

        with patch.object(index.subprocess, "run", run), patch.object(index, "command_prefix", prefix):
            index.build(self.repo, "HEAD", self.cache, deadline=index.time.monotonic() + 5)
        self.assertLessEqual(timeouts["cat-file"], 5)
        self.assertLessEqual(timeouts["ls-tree"], 5)
        # A Git call cut off by the deadline is a time limit, not another error.
        head = self.commit(**{"a.py": "def refundable(): pass\n"})
        now, self.clock = index.time.monotonic(), 0
        with patch.object(index.subprocess, "run", side_effect=self.expire), \
                patch.object(index.time, "monotonic", lambda: now + self.clock), \
                self.assertRaises(index.IndexLimit):
            index.build(self.repo, head, self.cache, deadline=now + 30)

    def expire(self, args, **kwargs):
        if "cat-file" not in args:
            return REAL_RUN(args, **kwargs)
        self.clock += 60
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    def test_nothing_is_published_past_the_deadline(self):
        head = self.commit(**{"a.py": "def payable(): pass\n"})
        real = index.index_blobs
        now = index.time.monotonic()

        def slow(*args):
            parsed = real(*args)
            self.clock += 60
            return parsed

        self.clock = 0
        with patch.object(index, "index_blobs", slow), \
                patch.object(index.time, "monotonic", lambda: now + self.clock), \
                self.assertRaises(index.IndexLimit):
            index.build(self.repo, head, self.cache, deadline=now + 30)
        self.assertEqual(index.lookup(self.cache, head, ["payable"]), [])
        self.assertIsNone(index.indexed_ancestor(self.cache, self.repo, head))

    def test_a_partial_snapshot_goes_once_a_complete_one_is_newer(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        self.git("config", "uploadpack.allowFilter", "true")
        clone = self.repo.parent / "blobless"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", self.repo.as_uri(), str(clone)],
                       check=True, stderr=subprocess.DEVNULL)
        partial = index.build(clone, "HEAD", self.cache)[0]
        subprocess.run(["git", "-C", str(clone), "checkout", "-q"], check=True, stderr=subprocess.DEVNULL)
        self.commit(**{"b.py": "def later(): pass\n"})
        subprocess.run(["git", "-C", str(clone), "fetch", "-q", "origin"], check=True, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(clone), "checkout", "-q", "origin/HEAD"], check=True, stderr=subprocess.DEVNULL)
        index.build(clone, "HEAD", self.cache)
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertFalse(db.execute("SELECT 1 FROM owners WHERE revision=?", (partial,)).fetchone())

    def test_each_cleanup_batch_waits_only_for_the_time_left(self):
        other = self.second_repository()
        for n in range(2):
            self.commit_in(other, **{"b.py": f"def refundable_{n}(): pass\n"})
            index.build(other, "HEAD", self.cache, scheduled=True)
        now, clock, statements = index.time.monotonic(), [0], []
        real_drop, real_connect = index.drop_owners, sqlite3.connect

        def slow(*args):
            dropped = real_drop(*args)
            clock[0] += 1000
            return dropped

        def traced(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(index, "drop_owners", slow), patch.object(index.sqlite3, "connect", traced), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]):
            index.reconcile(self.cache, [], now + 3000)
        waits = [int(s.split("=")[1]) for s in statements if s.startswith("PRAGMA busy_timeout")]
        # Each batch waits for the lock only as long as the run has left: 3000 s, then 2000 s, ...
        # The clock is a float near the real monotonic value, so a remaining time can round down
        # by a millisecond (1999999 for 2000000): compare to the millisecond.
        self.assertTrue(any(abs(w - 2_000_000) <= 1 for w in waits), waits)
        self.assertEqual(waits, sorted(waits, reverse=True))
        self.assertLessEqual(abs(waits[0] - 3_000_000), 1, waits)

    def test_cleanup_leaves_a_path_a_build_has_repointed(self):
        old = self.second_repository()
        self.commit_in(old, **{"b.py": "def refundable(): pass\n"})
        configured = self.repo.parent / "current"
        configured.symlink_to(old)
        index.build(configured, "HEAD", self.cache, scheduled=True)
        new_key = index.repository_key(*index.local_git(self.repo.resolve()))
        real = index.drop_owners

        where = os.fsencode(os.path.abspath(configured))

        def drop_then_repoint(db, *args):
            dropped = real(db, *args)
            # Meanwhile a scheduled build points the same path at another repository.
            db.execute("INSERT OR REPLACE INTO scheduled VALUES(?,?,NULL)", (where, new_key))
            return dropped

        with patch.object(index, "drop_owners", drop_then_repoint):
            index.reconcile(self.cache, [])
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT checkout FROM scheduled").fetchall(), [(new_key,)])

    def test_pruning_past_the_deadline_publishes_nothing(self):
        for n in range(2):
            self.commit(**{"a.py": f"def payable_{n}(): pass\n"})
            index.build(self.repo, "HEAD", self.cache)
        head = self.commit(**{"a.py": "def refundable(): pass\n"})
        now, clock = index.time.monotonic(), [0]
        real = index.drop_owners

        def slow(*args):
            clock[0] += 100  # retention runs past the deadline
            return real(*args)

        with patch.object(index, "drop_owners", slow), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]), \
                self.assertRaises(index.IndexLimit):
            index.build(self.repo, head, self.cache, deadline=now + 90)
        self.assertEqual(index.lookup(self.cache, head, ["refundable"]), [])
        self.assertEqual(self.counts()["owners"], 2)

    def test_a_missing_blob_outside_a_partial_clone_fails_the_build(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        oid = self.git("rev-parse", "HEAD:a.py")
        (self.repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
        with self.assertRaises(index.ReviewError) as caught:
            index.build(self.repo, "HEAD", self.cache)
        self.assertNotIsInstance(caught.exception, index.IndexLimit)
        self.assertEqual(self.counts()["owners"], 0)

    def test_promisor_settings_are_read_as_git_reads_booleans(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        args, env = index.local_git(self.repo)
        self.assertFalse(index.partial_clone(args, env))
        for value in ("yes", "on", "1", "TRUE", "+1", "1k"):
            with self.subTest(value=value):
                self.git("config", "remote.my remote.promisor", value)
                self.assertTrue(index.partial_clone(args, env))
        for value in ("false", "--1"):  # Git rejects a malformed value; it is not true
            self.git("config", "remote.my remote.promisor", value)
            self.assertFalse(index.partial_clone(args, env))
        with open(self.repo / ".git" / "config", "a") as config:
            config.write('[remote "bare"]\n\tpromisor\n')
        self.assertTrue(index.partial_clone(args, env))

    def test_a_build_spends_little_time_on_cleanup_and_never_fails_on_it(self):
        first = self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache)
        for n in range(2):
            self.commit(**{"a.py": f"def later_{n}(): pass\n"})
            # A backlog is left for the daily cleanup, not drained in the build's own time.
            with patch.object(index, "BUILD_DRAIN_SECONDS", 0):
                index.build(self.repo, "HEAD", self.cache, deadline=index.time.monotonic() + 3000)
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT revision FROM expired").fetchall(), [(first,)])
        # An expired snapshot is not served while its files wait to be deleted.
        self.assertEqual(index.lookup(self.cache, first, ["payable"]), [])
        head = self.commit(**{"a.py": "def refundable(): pass\n"})
        with patch.object(index, "drain", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(index.build(self.repo, head, self.cache)[0], head)
        self.assertEqual(index.lookup(self.cache, head, ["refundable"]), [("a.py", 1, "definition")])
        # With nothing left to do, a cleanup whose time is spent is not a failure.
        self.assertEqual(index.reconcile(self.cache, [], None), 0)
        self.assertEqual(index.reconcile(self.cache, [], index.time.monotonic() - 1), 0)

    def test_a_git_config_timeout_is_a_refusal(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        args, env = index.local_git(self.repo)
        with patch.object(index.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 10)), \
                self.assertRaises(index.ReviewError):
            index.partial_clone(args, env)

    def test_lookup_reads_one_snapshot_of_the_cache(self):
        head = self.commit(**{"a.py": "def payable(): pass\n", "b.py": "def payable_too(): pass\n"})
        index.build(self.repo, head, self.cache)
        real = sqlite3.connect

        def connect(*args, **kwargs):
            db = real(*args, **kwargs)
            # A build expires and drains the revision while the lookup runs.
            writer = real(self.cache / index.database(), isolation_level=None)
            db.set_trace_callback(lambda sql: sql.lstrip().startswith("SELECT DISTINCT") and expire(writer))
            return db

        def expire(writer):
            writer.execute("INSERT OR IGNORE INTO expired VALUES(?)", (head,))
            writer.execute("DELETE FROM files WHERE revision=? AND path='b.py'", (head,))

        with patch.object(index.sqlite3, "connect", connect):
            found = index.lookup(self.cache, head, ["payable", "payable_too"])
        self.assertEqual(found, [("a.py", 1, "definition"), ("b.py", 1, "definition")])

    def test_the_partial_clone_extension_counts_only_from_the_repositorys_own_config(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        args, env = index.local_git(self.repo)
        # Git honours it in a format-0 repository too (older Git wrote it there).
        self.git("config", "core.repositoryformatversion", "0")
        self.git("config", "extensions.partialclone", "origin")
        self.assertTrue(index.partial_clone(args, env))
        self.git("config", "--unset", "extensions.partialclone")
        # A user-level setting is not the repository's.
        user = self.repo.parent / "user.gitconfig"
        user.write_text("[extensions]\n\tpartialclone = origin\n")
        self.assertFalse(index.partial_clone(args, env | {"GIT_CONFIG_GLOBAL": str(user)}))

    def test_a_null_checkout_is_never_queued_for_release(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        with closing(sqlite3.connect(self.cache / index.database())) as db, db:
            db.execute("UPDATE scheduled SET checkout=NULL")
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM orphans").fetchone()[0], 0)
        self.assertEqual(index.reconcile(self.cache, [], index.time.monotonic() + 5), 1)  # ends, and releases it

    def test_an_explicit_snapshot_built_after_queueing_survives_the_release(self):
        old = self.second_repository()
        self.commit_in(old, **{"b.py": "def refundable(): pass\n"})
        configured = self.repo.parent / "current"
        configured.symlink_to(old)
        index.build(configured, "HEAD", self.cache, scheduled=True)
        self.commit(**{"a.py": "def payable(): pass\n"})
        configured.unlink()
        configured.symlink_to(self.repo)
        index.build(configured, "HEAD", self.cache, scheduled=True)  # queues the old checkout
        later = self.commit_in(old, **{"b.py": "def refund_base(): pass\n"})
        index.build(old, "HEAD", self.cache)  # an explicit run for a PR base, after queueing
        index.reconcile(self.cache, [configured])
        self.assertEqual(index.indexed_ancestor(self.cache, old, later), later)
        self.assertEqual(index.lookup(self.cache, later, ["refund_base"]), [("b.py", 1, "definition")])

    def test_any_true_promisor_entry_counts(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        args, env = index.local_git(self.repo)
        self.git("config", "--add", "remote.origin.promisor", "true")
        self.git("config", "--add", "remote.origin.promisor", "false")
        self.assertTrue(index.partial_clone(args, env))

    def test_an_empty_drain_never_waits_for_the_write_lock(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache)
        holder = sqlite3.connect(self.cache / index.database(), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(self.cache / index.database(), timeout=0.5, isolation_level=None)) as db:
            self.assertTrue(index.drain(db))

    def test_each_cleanup_step_deletes_a_bounded_number_of_postings(self):
        names = " ".join(f"name_{n:05}" for n in range(3000))
        self.commit(**{"words.txt": names + "\n"})
        index.build(self.repo, "HEAD", self.cache)
        for n in range(2):
            self.commit(**{"words.txt": f"other_{n}\n"})
            with patch.object(index, "BUILD_DRAIN_SECONDS", 0):
                index.build(self.repo, "HEAD", self.cache)
        self.assertGreater(self.counts()["postings"], 3000)
        steps = []
        real = index.drain_step

        def counted(db):
            before = db.execute("SELECT count(*) FROM postings").fetchone()[0]
            more = real(db)
            steps.append(before - db.execute("SELECT count(*) FROM postings").fetchone()[0])
            return more

        with patch.object(index, "POSTINGS_PER_STEP", 100), patch.object(index, "drain_step", counted):
            self.assertEqual(index.reconcile(self.cache, []), 0)
        self.assertLessEqual(max(steps), 100)
        self.assertGreaterEqual(len(steps), 30)
        self.assertEqual(self.counts()["postings"], 2)
        # A blob parsed again while its old postings wait is indexed afresh.
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dead_blobs").fetchone()[0], 0)

    def test_an_idle_cleanup_does_not_wait_behind_a_build(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        index.build(self.repo, "HEAD", self.cache, scheduled=True)
        holder = sqlite3.connect(self.cache / index.database(), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")  # a build holds the write lock
        started = index.time.monotonic()
        self.assertEqual(index.reconcile(self.cache, [self.repo], started + 60), 0)
        self.assertLess(index.time.monotonic() - started, 10)

    def test_a_retired_blob_parsed_again_is_indexed_afresh(self):
        self.commit(**{"a.py": "def payable(): pass\nCONSTANT = 1\n"})
        index.build(self.repo, "HEAD", self.cache)
        oid = self.git("rev-parse", "HEAD:a.py")
        with closing(sqlite3.connect(self.cache / index.database())) as db, db:
            # Retired, with one of its postings already deleted and the other still waiting.
            db.execute("DELETE FROM owners")
            db.execute("DELETE FROM files")
            db.execute("DELETE FROM blobs")
            db.execute("INSERT INTO dead_blobs VALUES('python', ?)", (oid,))
            db.execute("DELETE FROM postings WHERE term='CONSTANT'")
        head = self.commit(**{"b.py": "x = 1\n"})
        index.build(self.repo, head, self.cache)
        self.assertEqual(index.lookup(self.cache, head, ["payable", "CONSTANT"]),
                         [("a.py", 1, "definition"), ("a.py", 2, "definition")])

    def test_a_partial_clone_filter_makes_a_promisor(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        args, env = index.local_git(self.repo)
        self.git("config", "remote.origin.partialclonefilter", "blob:none")
        self.assertTrue(index.partial_clone(args, env))

    def test_a_cleanup_stopped_by_time_still_reports_what_it_released(self):
        other = self.second_repository()
        self.commit_in(other, **{f"m{n}.py": f"def refundable_{n}(): pass\n" for n in range(3)})
        index.build(other, "HEAD", self.cache, scheduled=True)
        projects = self.repo.parent / "projects.json"
        projects.write_text(json.dumps({"projects": []}))
        argv = ["cursor-review-index", "--projects", str(projects), "--cache-dir", str(self.cache), "--time-limit", "100"]
        now, clock = index.time.monotonic(), [0]
        real = index.drop_owners

        def slow(*args):
            dropped = real(*args)
            clock[0] += 1000  # the release is committed; the time is then spent
            return dropped

        with patch.object(sys, "argv", argv), patch.object(index, "RESERVE_SECONDS", 0), \
                patch.object(index, "drop_owners", slow), patch.object(index.time, "monotonic", lambda: now + clock[0]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(index.main(), 0)
        self.assertIn("released the snapshots of 1 checkouts", out.getvalue())
        self.assertIn("index cleanup deferred", out.getvalue())

    def retire_with_postings(self, source):
        """Index `source` as a.py, then retire its blob with its postings still queued."""
        self.commit(**{"a.py": source})
        index.build(self.repo, "HEAD", self.cache)
        oid = self.git("rev-parse", "HEAD:a.py")
        with closing(sqlite3.connect(self.cache / index.database())) as db, db:
            db.execute("DELETE FROM owners")
            db.execute("DELETE FROM files")
            db.execute("DELETE FROM blobs")
            db.execute("INSERT INTO dead_blobs VALUES('python', ?)", (oid,))
        return oid

    def test_a_build_clears_a_needed_retired_blob_before_publishing(self):
        source = "".join(f"name_{n:04} = {n}\n" for n in range(1000))
        self.retire_with_postings(source)
        head = self.commit(**{"b.py": "x = 1\n"})
        steps, real_delete, real_publish = [], index.delete_dead_postings, index.publish

        def counted(db, blob):
            before = db.execute("SELECT count(*) FROM postings").fetchone()[0]
            real_delete(db, blob)
            steps.append(before - db.execute("SELECT count(*) FROM postings").fetchone()[0])

        def checked(db, *args):
            # The publication itself never deletes postings: nothing is queued when it starts.
            self.assertIsNone(db.execute("SELECT 1 FROM dead_blobs").fetchone())
            return real_publish(db, *args)

        with patch.object(index, "POSTINGS_PER_STEP", 100), patch.object(index, "delete_dead_postings", counted), \
                patch.object(index, "publish", checked):
            self.assertEqual(index.build(self.repo, head, self.cache)[0], head)
        self.assertLessEqual(max(steps), 100)
        self.assertGreaterEqual(len(steps), 10)
        self.assertEqual(index.lookup(self.cache, head, ["name_0999"]), [("a.py", 1000, "definition")])

    def test_a_build_out_of_time_while_clearing_publishes_nothing_and_keeps_progress(self):
        source = "".join(f"name_{n:04} = {n}\n" for n in range(1000))
        self.retire_with_postings(source)
        head = self.commit(**{"b.py": "x = 1\n"})
        before = self.counts()["postings"]
        now, clock = index.time.monotonic(), [0]
        real = index.delete_dead_postings

        def slow(db, blob):
            real(db, blob)
            clock[0] += 10

        with patch.object(index, "POSTINGS_PER_STEP", 100), patch.object(index, "delete_dead_postings", slow), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]), self.assertRaises(index.IndexLimit):
            index.build(self.repo, head, self.cache, deadline=now + 35)
        self.assertEqual(index.lookup(self.cache, head, ["name_0999"]), [])
        self.assertLess(self.counts()["postings"], before)  # committed steps are kept
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dead_blobs").fetchone()[0], 1)
        self.assertEqual(index.build(self.repo, head, self.cache)[0], head)
        self.assertEqual(index.lookup(self.cache, head, ["name_0999"]), [("a.py", 1000, "definition")])

    def test_a_cleanup_stopped_between_orphans_reports_what_it_released(self):
        for name in ("first", "second"):
            other = self.second_repository(name)
            self.commit_in(other, **{"b.py": f"def {name}_refund(): pass\n"})
            index.build(other, "HEAD", self.cache, scheduled=True)
        now, clock = index.time.monotonic(), [0]
        real = index.drop_owners

        def slow(*args):
            dropped = real(*args)
            clock[0] += 1000  # the first release commits; then the time is spent
            return dropped

        with patch.object(index, "drop_owners", slow), patch.object(index.time, "monotonic", lambda: now + clock[0]), \
                self.assertRaises(index.IndexLimit) as stopped:
            index.reconcile(self.cache, [], now + 100)
        self.assertEqual(stopped.exception.released, 1)

    def test_a_build_restarts_rather_than_parse_a_blob_retired_meanwhile(self):
        oid = self.retire_with_postings("def payable(): pass\n")
        head = self.commit(**{"b.py": "x = 1\n"})
        real = index.publish
        calls = []

        def retire_again(db, *args):
            calls.append(1)
            if len(calls) == 1:  # a cleanup retires the blob between revive and publication
                db.execute("INSERT OR IGNORE INTO dead_blobs VALUES('python', ?)", (oid,))
                db.commit()
            return real(db, *args)

        with patch.object(index, "publish", retire_again), patch.object(index, "index_blobs") as parse:
            parse.side_effect = AssertionError("parsed under the lock while the blob was retired")
            with self.assertRaises(AssertionError):
                index.build(self.repo, head, self.cache)
        self.assertEqual(len(calls), 2)  # restarted before parsing

    def test_revive_never_deletes_the_postings_of_a_blob_republished_meanwhile(self):
        oid = self.retire_with_postings("def payable(): pass\n")
        with closing(sqlite3.connect(self.cache / index.database(), isolation_level=None)) as db:
            real = index.check_deadline
            calls = []

            def republish_first(deadline):
                if not calls:
                    # Between revive's look at the marker and its lock, another build clears the
                    # marker and publishes the blob again with fresh postings.
                    other = sqlite3.connect(self.cache / index.database(), isolation_level=None)
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("DELETE FROM dead_blobs")
                    other.execute("DELETE FROM postings")
                    other.execute("INSERT INTO blobs VALUES('python', ?, 1)", (oid,))
                    other.execute("INSERT INTO postings VALUES('python', ?, 'payable', 1, 'definition')", (oid,))
                    other.execute("COMMIT")
                    other.close()
                calls.append(1)
                return real(deadline)

            with patch.object(index, "check_deadline", republish_first):
                index.revive(db, {oid: {"python": 20}}, None)
            self.assertEqual(db.execute("SELECT term FROM postings").fetchall(), [("payable",)])
            # A marker left on a blob that is in use again is dropped, and nothing is deleted.
            db.execute("INSERT INTO dead_blobs VALUES('python', ?)", (oid,))
            with index.release_batch(db, None):
                index.delete_dead_postings(db, ("python", oid))
            self.assertEqual(db.execute("SELECT term FROM postings").fetchall(), [("payable",)])
            self.assertIsNone(db.execute("SELECT 1 FROM dead_blobs").fetchone())

    def test_the_publication_waits_for_the_lock_only_for_the_time_left(self):
        self.commit(**{"a.py": "def payable(): pass\n"})
        now, clock, statements = index.time.monotonic(), [0], []
        real_inventory, real_connect = index.inventory, sqlite3.connect

        def slow_inventory(*args):
            clock[0] += 600  # reading the tree takes most of the time
            return real_inventory(*args)

        def traced(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(index, "inventory", slow_inventory), patch.object(index.sqlite3, "connect", traced), \
                patch.object(index.time, "monotonic", lambda: now + clock[0]):
            index.build(self.repo, "HEAD", self.cache, deadline=now + 1000)
        # The publication's transaction: the last BEGIN IMMEDIATE before its files are written.
        first_insert = next(n for n, sql in enumerate(statements) if sql.startswith("INSERT INTO files"))
        begin = max(n for n, sql in enumerate(statements[:first_insert]) if sql == "BEGIN IMMEDIATE")
        waits = [int(s.split("=")[1]) for s in statements[:begin] if s.startswith("PRAGMA busy_timeout")]
        # 1000 s less the 600 s spent, not the wait set at connect. Within 1 ms, because the clock base is a
        # real float and int() truncates, so 400.0 can come out as 399.9999... s.
        self.assertLessEqual(abs(waits[-1] - 400_000), 1, waits)

    def test_a_build_racing_another_revival_still_publishes_the_blob_once(self):
        oid = self.retire_with_postings("def payable(): pass\n")
        head = self.commit(**{"b.py": "x = 1\n"})
        real = index.release_batch
        calls = []

        def racing(db, deadline):
            if not calls:  # revive has read the marker; another build republishes before this one locks
                other = sqlite3.connect(self.cache / index.database(), isolation_level=None)
                other.execute("BEGIN IMMEDIATE")
                other.execute("DELETE FROM dead_blobs")
                other.execute("DELETE FROM postings")
                other.execute("INSERT INTO blobs VALUES('python', ?, 1)", (oid,))
                other.execute("INSERT INTO postings VALUES('python', ?, 'payable', 1, 'definition')", (oid,))
                other.execute("COMMIT")
                other.close()
            calls.append(1)
            return real(db, deadline)

        with patch.object(index, "release_batch", racing):
            self.assertEqual(index.build(self.repo, head, self.cache)[0], head)
        self.assertEqual(index.lookup(self.cache, head, ["payable"]), [("a.py", 1, "definition")])
        with closing(sqlite3.connect(self.cache / index.database())) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM postings WHERE term='payable'").fetchone()[0], 1)
