import csv
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from quota import read_quota
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import verify_results


class OfflineRegressions(unittest.TestCase):
    def test_quota_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp, "codex")
            executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
            executable.chmod(0o755)
            with patch.dict(os.environ, PATH=tmp), self.assertRaises(RuntimeError):
                read_quota(timeout=0.25)

    def test_changed_macro_and_control_fail_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("reviewbench-219/results", "security-pr/runs/2026-12-01-basic-sol62"):
                shutil.copytree(verify_results.ROOT / directory, root / directory)
            scores = root / "reviewbench-219/results/results.json"
            body = json.loads(scores.read_bytes())
            body["tiers"]["regular"]["grounded"]["all"]["macro"]["f1"] = -1
            scores.write_text(json.dumps(body))
            cases = root / "security-pr/runs/2026-12-01-basic-sol62/assignments.csv"
            with cases.open() as stream:
                rows = list(csv.DictReader(stream))
            next(row for row in rows if row["arm"] == "benign")["arm"] = "unknown"
            with cases.open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
            with patch.object(verify_results, "ROOT", root):
                with self.assertRaises(ValueError):
                    verify_results.regular()
                with self.assertRaises(ValueError):
                    verify_results.security()

    def test_missing_published_token_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "reviewbench-219/results"
            shutil.copytree(verify_results.ROOT / "reviewbench-219/results", dest)
            scores = dest / "results.json"
            body = json.loads(scores.read_bytes())
            del body["tiers"]["regular"]["reported_tokens"]["output_tokens"]
            scores.write_text(json.dumps(body))
            with patch.object(verify_results, "ROOT", root), self.assertRaises(KeyError):
                verify_results.regular()
