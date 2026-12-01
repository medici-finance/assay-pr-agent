import io
import json
import sqlite3
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from cursor_pr import repo_index as index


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
        with sqlite3.connect(self.cache/index.DATABASE) as db:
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
            build.assert_called_once_with(Path("/repos/github/github.com/example/demo/current"), "HEAD", self.cache)

    def test_schedule_uses_the_reviewers_persistent_storage(self):
        root = Path(__file__).resolve().parents[1] / "k8s"
        deployed = next(d for d in yaml.safe_load_all((root/"pr-agent.yaml").read_text()) if d["kind"]=="Deployment")
        cron = yaml.safe_load((root/"repository-index.yaml").read_text())["spec"]
        job = cron["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(cron["concurrencyPolicy"], "Forbid")
        self.assertFalse(job["automountServiceAccountToken"])
        claims = {v["name"]:v["persistentVolumeClaim"]["claimName"] for v in job["volumes"]}
        self.assertEqual(claims, {"state":"pr-agent-state", "repos":"pr-agent-repos"})
        selector = job["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
        self.assertEqual(selector["labelSelector"], deployed["spec"]["selector"])
        self.assertEqual(selector["topologyKey"], "kubernetes.io/hostname")
        mounts = {v["mountPath"]:v for v in job["containers"][0]["volumeMounts"]}
        self.assertEqual(mounts["/cache"]["subPath"], "cache")
        self.assertTrue(mounts["/repos"]["readOnly"])
        self.assertTrue(mounts["/config/projects.json"]["readOnly"])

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
