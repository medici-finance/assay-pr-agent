import csv
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from quota import read_quota
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import verify_results


class OfflineRegressions(unittest.TestCase):
    def test_killed_matcher_takes_its_judge_children_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "judge-source").mkdir()
            child_pid = run / "child.pid"
            # A stand-in for Node: start a judge child that would outlive it, then die by SIGKILL.
            node = run / "bin" / "node"
            node.parent.mkdir()
            node.write_text(f"""#!{sys.executable}
import os, signal, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path({str(child_pid)!r}).write_text(str(child.pid))
os.kill(os.getpid(), signal.SIGKILL)
""")
            node.chmod(0o755)
            env = dict(os.environ, PATH=str(node.parent) + os.pathsep + os.environ["PATH"])
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("judge.py")), str(run)],
                                    env=env, capture_output=True, timeout=60)
            pid = int(child_pid.read_text())
            alive = self._alive(pid)
            if alive:
                self._reap(pid)
            self.assertFalse(alive, "a judge child outlived the killed matcher")
            self.assertNotEqual(result.returncode, 0)

    @staticmethod
    def _alive(pid, wait=2.0):
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            time.sleep(0.05)
        return True

    @staticmethod
    def _reap(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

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
