import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import assay_pin


class TestReleasePin(unittest.TestCase):
    def test_tag_namespace_and_checked_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            package = repo / "src/cursor_pr"
            package.mkdir(parents=True)
            init = package / "__init__.py"
            init.write_bytes(b"")
            def git(*args):
                return subprocess.check_output(["git", "-C", temp, *args], stderr=subprocess.DEVNULL).decode().strip()
            git("init", "-q")
            git("add", "src")
            git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
            git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "tag", "-am", "release", "v1")
            git("branch", "refs/tags/v2")
            pin = assay_pin.make_pin(repo, "", "v1")
            self.assertEqual(pin["commit"], git("rev-parse", "HEAD"))
            assay_pin.verify_tree(repo, pin)
            with self.assertRaises(subprocess.CalledProcessError):
                assay_pin.make_pin(repo, "", "v2")
            init.write_text("replacement = True")
            git("add", "src")
            git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-qm", "replacement")
            with self.assertRaisesRegex(ValueError, "differs from its Git tree"):
                assay_pin.verify_tree(repo, dict(pin, commit=git("rev-parse", "HEAD")))
            git("replace", pin["commit"], git("rev-parse", "HEAD"))
            self.assertEqual(assay_pin.make_pin(repo, "", "v1"), pin)
            git("tag", "new")
            with self.assertRaisesRegex(ValueError, "release tag"):
                assay_pin.verify_tree(repo, dict(pin, tag="new"))
            git("tag", "--force", "v1")
            with self.assertRaisesRegex(ValueError, "release tag"):
                assay_pin.verify_tree(repo, pin)
            init.write_bytes(b"")
            spec = importlib.util.spec_from_file_location("cursor_pr", init)
            with patch.object(assay_pin.importlib.util, "find_spec", return_value=spec):
                self.assertEqual(assay_pin.verify_package(pin), pin["commit"])
                spec.submodule_search_locations.append(str(repo))
                with self.assertRaisesRegex(ValueError, "unexpected import paths"):
                    assay_pin.verify_package(pin)
                spec.submodule_search_locations.pop()
                alias = package / "alias"
                alias.symlink_to(repo, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, "contains symlink"):
                    assay_pin.verify_package(pin)
                alias.unlink()
                init.write_text("different = True")
                with self.assertRaisesRegex(ValueError, "differs"):
                    assay_pin.verify_package(pin)
