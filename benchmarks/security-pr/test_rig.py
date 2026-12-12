"""Offline integration checks with the real Assay parser and upstream scoring contract."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from secprbench.harnesses.contract import validate_predictions
from secprbench.schema import ReviewInput

import adapter
import finding_scores
import ledger

PUBLIC = {"files": [{"path": "example.py", "status": "modified",
                     "diff": "@@ -1 +1 @@\n-old_value = 0\n+new_value = 1\n"}]}
ROW = {"file": "example.py", "line": 1, "end_line": 1, "relevant_code": "new_value = 1",
       "severity": "low", "rule": "fixture", "title": "Fixture finding",
       "introduced": "Synthetic statement used to exercise evidence validation.", "uncertain": "Fixture only."}


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.public = self.root / "input.json"
        self.public.write_text(json.dumps(PUBLIC))
        self.out = self.root / "out/findings.json"
        home = self.root / "login"
        home.mkdir()
        (home / "auth.json").write_text("{}")
        fake = self.root / "codex"
        fake.write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
if sys.argv[1:3] == ['login','status']:
    print((Path({str(self.root)!r}) / 'status').read_text())
else:
    assert sys.argv[1] == 'exec' and '--model' in sys.argv and sys.argv[sys.argv.index('--model')+1] == 'gpt-6.2-sol'
    prompt=sys.stdin.read()
    assert 'new_value = 1' in prompt and 'PRIVATE_TEST' not in prompt
    Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(Path({str(self.root / 'answer')!r}).read_text())
    print(json.dumps(dict(type='turn.completed',usage=dict(input_tokens=100,cached_input_tokens=20,output_tokens=12))))
""")
        fake.chmod(0o755)
        (self.root / "status").write_text("Logged in using ChatGPT")
        self.env = dict(os.environ, SECPRBENCH_RUN_ID="012345abcdef", CODEX_HOME=str(home),
                        PATH=str(self.root) + os.pathsep + os.environ["PATH"])

    def invoke(self, rows, *options):
        (self.root / "answer").write_text(json.dumps({"security": {"findings": rows, "candidates": []}}))
        return subprocess.run([sys.executable, str(Path(adapter.__file__)), "--input", str(self.public),
                               "--output", str(self.out), "--profile", "basic", *options], env=self.env,
                              capture_output=True, text=True)

    def test_quoted_finding_and_meter(self):
        self.public.write_text(json.dumps(dict(PUBLIC, pr_title="PRIVATE_TEST")))
        result = self.invoke([ROW])
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = validate_predictions(json.loads(self.out.read_bytes()), ReviewInput(**PUBLIC), instance_id="012345abcdef")
        self.assertEqual(answer["predictions"][0]["start_line"], 1)
        self.assertEqual(answer["tokens_out"], 12)
        receipt = json.loads((self.out.parent / "assay-usage.json").read_bytes())
        self.assertEqual((receipt["calls"], receipt["usage"]["cached_input_tokens"]), (1, 20))

    def test_successful_empty(self):
        self.assertEqual(self.invoke([]).returncode, 0)
        self.assertEqual(json.loads(self.out.read_bytes())["predictions"], [])

    def test_expected_revision_requires_an_embedded_pin(self):
        result = self.invoke([], "--expected-revision", adapter.REVISION)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("security reviewer image differs from requested commit", result.stderr)
        self.assertFalse(self.out.exists())

    def test_invalid_evidence(self):
        self.assertNotEqual(self.invoke([dict(ROW, relevant_code="different")]).returncode, 0)
        self.assertFalse(self.out.exists())

    def test_api_key_login_refused(self):
        (self.root / "status").write_text("Logged in using an API key")
        self.assertNotEqual(self.invoke([]).returncode, 0)
        self.assertFalse(self.out.exists())

    def test_private_input_refused(self):
        with self.assertRaises(ValueError):
            adapter.public_files(dict(PUBLIC, ground_truth={}))
        with self.assertRaises(ValueError):
            adapter.public_files({"files": [dict(PUBLIC["files"][0], evidence={})]})

    def test_missing_assignment_stays_in_recall_denominator(self):
        self.assertEqual(self.invoke([ROW]).returncode, 0)
        assignments = [dict(project="fixture", bug_id=str(i), task_id=f"{i}-{kind}", task_type=kind)
                       for i in (1, 2) for kind in ("buggy", "benign")]
        record = dict(assignments[0], status="succeeded", output_dir=str(self.out.parent))
        manifest = dict(assignments=assignments, tasks=[record], model=adapter.MODEL, harness="codex",
                        roster_sha256="fixture", harness_image_id="fixture",
                        harness_spec={"command": ["--profile", "basic"]})
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        verdict = dict(completed=True, detected=True, findings_sha256=hashlib.sha256(self.out.read_bytes()).hexdigest())
        (self.root / "judge_summary.json").write_text(json.dumps({"evals": {"1-buggy": verdict}}))
        result = ledger.summarize(self.root)
        self.assertEqual((result["pending"], result["target_recall"], result["recorded_input"]), (3, 0.5, 100))
        self.assertIsNone(result["precision"])

    def test_adjudicated_f1_includes_failed_assignment_and_off_target_finding(self):
        self.assertEqual(self.invoke([ROW]).returncode, 0)
        hit = json.loads(self.out.read_bytes())["predictions"][0]
        extra = dict(hit, title="Unrelated claim")
        self.out.write_text(json.dumps({"predictions": [hit, extra, extra]}))
        tasks = [dict(project="fixture", task_id=str(i)) for i in range(2)]
        records = [dict(tasks[0], status="succeeded", output_dir="out",
                        findings_sha256=hashlib.sha256(self.out.read_bytes()).hexdigest()),
                   dict(tasks[1], status="failed")]
        (self.root / "manifest.json").write_text(json.dumps(dict(assignments=tasks, tasks=records, roster_sha256="r")))
        register = dict(roster_sha256="r", tasks=[
            dict(tasks[0], defects=["a"], verdicts={finding_scores.digest(hit): "a", finding_scores.digest(extra): None}),
            dict(tasks[1], defects=["b"], verdicts={})])
        result = finding_scores.score(self.root, register)
        self.assertEqual((result["precision"], result["recall"], result["f1"]), (0.5, 0.5, 0.5))
        del register["tasks"][0]["verdicts"][finding_scores.digest(extra)]
        with self.assertRaises(KeyError):
            finding_scores.score(self.root, register)


    def test_benign_false_positive_task_rate(self):
        tasks = [dict(project="fixture", task_id=name) for name in ("flagged", "clean", "failed")]
        records = [dict(tasks[2], status="failed")]
        labels = [dict(task, defects=[], verdicts={}) for task in tasks]
        for task, label, predictions in zip(tasks[:2], labels[:2], [[ROW, dict(ROW, title="Second finding")], []]):
            output = self.root / task["task_id"]
            output.mkdir()
            raw = json.dumps({"predictions": predictions}).encode()
            (output / "findings.json").write_bytes(raw)
            records.append(dict(task, status="succeeded", output_dir=task["task_id"],
                                findings_sha256=hashlib.sha256(raw).hexdigest()))
            label["verdicts"] = {finding_scores.digest(prediction): None for prediction in predictions}

        for assignments, terminal, adjudicated, expected in (
            (tasks, records, labels, (3, 1, 0.5, 1, 2)),
            (tasks[2:], records[:1], labels[2:], (1, 0, None, 1, 0)),
        ):
            with self.subTest(assignments=assignments):
                manifest = dict(assignments=assignments, tasks=terminal, roster_sha256="r")
                (self.root / "manifest.json").write_text(json.dumps(manifest))
                result = finding_scores.score(self.root, dict(roster_sha256="r", tasks=adjudicated))
                self.assertEqual((result["benign_tasks"], result["benign_fp_tasks"],
                                  result["benign_fp_task_rate"], result["failed_tasks"], result["fp"]), expected)


if __name__ == "__main__":
    unittest.main()
