from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import cli, edit_evidence, engine
from cursor_pr.source import local_change


class EditEvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, files):
        for path, contents in files.items():
            full = self.repo / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(contents)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def evidence(self, base, head, selected=None):
        files = local_change(self.repo, base, head).files
        if selected:
            files = [f for f in files if f.path == selected]
        _, anchors, _, _ = engine.pack(files, [])
        return edit_evidence.select(self.repo, base, head, self.repo/"cache", files, anchors)

    def test_import_reads_exact_revision_and_skips_ambiguous_modules_and_symlinks(self):
        base = self.commit({
            "app.ts": 'import save from "./old";\n',
            "helpers/api.ts": "export default function save() { return 2; }\n",
            "helpers/unknown.ts": "export const other = 1;\n",
            "helpers/unknown.js": "export const other = 2;\n",
            "private": "outside_regular_source\n",
        })
        (self.repo/"symlink.ts").symlink_to("private")
        head = self.commit({"app.ts": 'import save from "./helpers/api";\n'
                             'import other from "./helpers/unknown";\n'
                             'import symlink from "./symlink";\n'})
        (self.repo/"helpers/api.ts").write_text("uncommitted\n")
        evidence = self.evidence(base, head)
        self.assertEqual(evidence, ["Import target helpers/api.ts:1: export default function save() { return 2; }"])

    def test_pinned_base_index_hits_are_rechecked_and_changed_head_config_is_visible(self):
        base = self.commit({
            "app.py": "def deliver(data):\n    if not data:\n        return\n    return send(data)\n",
            "routes.py": 'route("/previous")\n',
            "deploy.yaml": "prefix: /previous\n",
            "caller.py": "deliver(payload)\n",
            "outdated.py": "deliver(payload)\n",
        })
        head = self.commit({
            "app.py": "def deliver(data):\n    return send(data)\n",
            "routes.py": 'route("/payments")\n',
            "new.yaml": "prefix: /payments\n",
            "outdated.py": "unrelated(payload)\n",
        })

        def lookup(cache, revision, terms, *, kinds):
            if revision == base and "reference" in kinds and "deliver" in terms:
                return [("outdated.py", 1, "reference"), ("caller.py", 1, "reference")]
            return []

        with patch.object(edit_evidence.repo_index, "lookup", side_effect=lookup):
            evidence = self.evidence(base, head)
        self.assertIn("Possible caller caller.py:1: deliver(payload)", evidence)
        self.assertIn("Route config new.yaml:1: prefix: /payments", evidence)
        self.assertNotIn("outdated.py", str(evidence))

    def test_relative_python_import_shows_sibling_module(self):
        base = self.commit({"pkg/use.py": "pass\n", "pkg/__init__.py": "# Package\n",
                            "pkg/helper.py": "def fetch(): pass\n"})
        head = self.commit({"pkg/use.py": "from . import helper\n"})
        self.assertEqual(self.evidence(base, head), ["Import target pkg/helper.py:1: def fetch(): pass"])

    def test_route_config_skips_a_longer_route_with_the_same_suffix(self):
        base = self.commit({"app.py": 'route("/previous")\n'})
        head = self.commit({"app.py": 'route("/orders")\n', "routes.yaml": "path: /old/orders\npath: /orders\n"})
        self.assertEqual(self.evidence(base, head), ["Route config routes.yaml:2: path: /orders"])

    def test_nightly_snapshot_older_than_patch_base_locates_the_unchanged_caller(self):
        nightly = self.commit({
            "lib.py": "def deliver(data):\n    if data is None:\n        return\n    return consume(data)\n",
            "call.py": "from lib import deliver\ndeliver(payload)\n",
        })
        cache_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cache_tmp.cleanup)
        cache = Path(cache_tmp.name)
        edit_evidence.repo_index.build(self.repo, nightly, cache)
        base = self.commit({"other": "later change\n"})
        head = self.commit({"lib.py": "def deliver(data):\n    return consume(data)\n"})
        files = local_change(self.repo, base, head).files
        _, anchors, _, _ = engine.pack(files, [])
        evidence = edit_evidence.select(self.repo, base, head, cache, files, anchors)
        self.assertIn("Possible caller call.py:2: deliver(payload)", evidence)

    def test_regular_first_pass_uses_lookup_without_an_extra_review_call(self):
        base = self.commit({"app.py": "import previous\n", "lib.py": "def calculate(): return 9\n"})
        head = self.commit({"app.py": "from lib import calculate\n"})
        args = cli.parser().parse_args(["--repo", str(self.repo), "--base", base, "--head", head,
                                        "--cache-dir", str(self.repo/"cache"), "--max-input-tokens", "6000"])
        with patch.object(cli, "review", return_value=({"findings": [], "dropped": []}, False)) as model:
            report, code = cli.execute(args)
        self.assertEqual(code, 0)
        self.assertEqual(report["regular_evidence_excerpts"], 1)
        model.assert_called_once()
        prompt, _, anchors, *_ = model.call_args.args
        self.assertIn("Import target lib.py:1: def calculate()", prompt)
        self.assertEqual(set(anchors), {"app.py"})
        self.assertEqual(report["estimated_input_tokens"], engine.tokens(prompt))

    def test_packed_review_keeps_original_anchors_and_never_exceeds_token_ceiling(self):
        base = self.commit({"app.py": "import before\n", "pkg/utils.py": "def calculate(): return 1\n"})
        head = self.commit({"app.py": "from pkg.utils import calculate\n"})
        files = local_change(self.repo, base, head).files
        packed, anchors, _, _ = engine.pack(files, [])
        evidence = self.evidence(base, head)
        self.assertEqual(evidence, ["Import target pkg/utils.py:1: def calculate(): return 1"])
        size = engine.tokens(packed)
        self.assertEqual(edit_evidence.attach(packed, size, size, None, evidence), (packed, size, 0))
        prompt, used, count = edit_evidence.attach(packed, size, 6000, None, evidence)
        self.assertEqual((count, used), (1, engine.tokens(prompt)))
        self.assertLessEqual(used, 6000)
        self.assertEqual(list(anchors), ["app.py"])
        self.assertIn(evidence[0], prompt)
        trusted_sources = prompt.split("\nUse only the supplied ", 1)[1].split("Do not use tools.", 1)[0]
        self.assertIn(", scanner evidence, and related head code.", trusted_sources)


if __name__ == "__main__":
    unittest.main()
