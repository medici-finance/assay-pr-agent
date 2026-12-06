import contextlib
import hashlib
import io
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import pilot_log
from pilot_log import assignment_usage, reviewer_receipt, totals, validate_judge
import rig
import sol_judge


class Publication(unittest.TestCase):
    def test_judge_provenance(self):
        verdict = dict(eval_model="gpt-6.2-sol", eval_backend="codex-chatgpt-sol62-v1",
                       reasoning_effort="high", prompt_version="criteria-first-v1")
        paid = dict(model="gpt-6.2-sol", effort="high", role="judge", usage={"output_tokens": 1}, completed=True)
        validate_judge(verdict, [paid], 2)
        validate_judge(dict(verdict, verification_method="empty-output"), [], 0)
        with self.assertRaises(ValueError):
            validate_judge(verdict, [], 2)
        with self.assertRaises(ValueError):
            validate_judge(dict(verdict, eval_model="another-judge"), [paid], 2)

    def test_unknown_usage_is_distinct_from_zero(self):
        usage = totals([{"usage": {"input_tokens": 0}}, {"usage": {}}])
        self.assertIsNone(usage["output_tokens"])
        self.assertEqual(usage["input_tokens"], 0)
        self.assertEqual(usage["token_field_coverage"]["input_tokens"], 1)


    def test_relative_and_missing_reviewer_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            record = {"output_dir": "out", "opaque_id": "a"}
            out, result = reviewer_receipt(run, record, False)
            self.assertEqual((out, result), (run / "out", {}))
            with self.assertRaises(ValueError):
                reviewer_receipt(run, record, True)
            out.mkdir()
            (out / "assay-usage.json").write_text('{"calls": 1, "instance_id": "a"}')
            self.assertEqual(reviewer_receipt(run, record, True)[1]["calls"], 1)
            with self.assertRaises(ValueError):
                reviewer_receipt(run, dict(record, opaque_id="b"), True)


    def test_per_assignment_missing_usage(self):
        self.assertEqual(assignment_usage([], "input_tokens"), 0)
        self.assertIsNone(assignment_usage([{"usage": {"output_tokens": 3}}], "input_tokens"))
        self.assertIsNone(assignment_usage([{"usage": None}, {"usage": {"input_tokens": 1}}], "input_tokens"))


IMAGE_ID = "sha256:" + "5e" * 32
# The harness and backend specifications as SecPRBench records them in a run manifest.
HARNESS_SPEC = {"name": "codex", "image": IMAGE_ID,
                "command": ["/opt/assay-python/bin/python3.12", "-I", "/opt/assay/adapter.py", "--input", "{input}",
                            "--output", "{output}", "--model", "{model}", "--profile", "basic"],
                "timeout_seconds": 360, "max_turns": None, "writable_workspace": False, "converter": "identity",
                "output_path": "/out/findings.json", "env": {}}
BACKEND_SPEC = {"name": "assay-sol62", "display_name": "", "model": "gpt-6.2-sol", "small_model": "",
                "claude_version": "2.1.283", "base_url": "", "api_key_file": "", "api_key_env": "",
                "api_key_target": None, "env": {}, "egress_hosts": ["chatgpt.com", "auth.openai.com"],
                "cutoff_date": None}


def pilot(families=7, pairs=2):
    """A synthetic 14-pair roster and the matching run manifest."""
    entries, assignments = [], []
    for f in range(families):
        for p in range(pairs):
            bug = f"BUG-{f}-{p}"
            row = dict(project=f"family{f}", bug_id=bug)
            for arm, suffix in (("buggy", ""), ("benign", "_benign")):
                row[arm] = dict(path=f"tasks/{bug}{suffix}.json", sha256=hashlib.sha256((bug + arm).encode()).hexdigest(),
                                task_id=f"pr_review_{bug}{suffix}")
                assignments.append(dict(project=row["project"], bug_id=bug, task_type=arm,
                                        task_id=row[arm]["task_id"], task_sha256=row[arm]["sha256"]))
            entries.append(row)
    tasks = [dict(a, status="succeeded", output_dir=a["task_id"], opaque_id=a["task_id"]) for a in assignments]
    manifest = dict(assignments=assignments, tasks=tasks, model="gpt-6.2-sol", backend="assay-sol62", harness="codex",
                    harness_image_id=IMAGE_ID, harness_spec=HARNESS_SPEC, backend_spec=BACKEND_SPEC)
    return dict(entries=entries), manifest


class FrozenRosterJudge(unittest.TestCase):
    def judge(self, roster, manifest):
        """Run sol_judge up to the upstream judge, with the roster hash pinned to the fixture."""
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            raw = json.dumps(roster).encode()
            (run / "roster.json").write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            (run / "manifest.json").write_text(json.dumps(dict(manifest, roster_sha256=digest)))
            login = subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT", b"")
            judged = []
            with patch.object(sol_judge, "PILOT_SHA", digest), \
                    patch.object(sol_judge.subprocess, "run", return_value=login), \
                    patch.object(sol_judge, "judge_run", side_effect=lambda *a, **k: judged.append(a) or
                                 {"evals": {}, "errors": []}), \
                    patch.dict(os.environ, {"SECPRBENCH_CODEX_AUTH_FILE": ""}), \
                    patch.object(sys, "argv", ["sol_judge.py", str(run), "--roster", str(run / "roster.json")]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    sol_judge.main(directory)
                except SystemExit as stop:
                    return stop.code, judged
            return 0, judged

    def test_frozen_manifest_reaches_the_judge(self):
        code, judged = self.judge(*pilot())
        self.assertEqual((code, len(judged)), (0, 1))

    def test_record_without_task_id_is_refused_cleanly(self):
        roster, manifest = pilot()
        del manifest["assignments"][0]["task_id"]
        code, judged = self.judge(roster, manifest)
        self.assertEqual((code, judged), (2, []))

    def test_cli_noise_keeps_the_judge_receipt(self):
        roster, manifest = pilot()
        turn = json.dumps(dict(type="turn.completed", usage=dict(input_tokens=7, output_tokens=3)))

        def codex(cmd, **kwargs):
            if cmd[1] == "login":
                return subprocess.CompletedProcess(cmd, 0, b"Logged in using ChatGPT", b"")
            Path(cmd[cmd.index("--output-last-message") + 1]).write_text("{}")
            return subprocess.CompletedProcess(cmd, 0, "warning: plain text\n\n" + turn + "\n", "")

        def judge_run(run, complete, **options):
            complete("prompt", model="gpt-6.2-sol", paper_tools=False, no_web=True)
            return {"evals": {}, "errors": []}
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            raw = json.dumps(roster).encode()
            (run / "roster.json").write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            (run / "manifest.json").write_text(json.dumps(dict(manifest, roster_sha256=digest)))
            with patch.object(sol_judge, "PILOT_SHA", digest), patch.object(sol_judge.subprocess, "run", codex), \
                    patch.object(sol_judge, "run_group", lambda cmd, message, timeout, **kw: codex(cmd)), \
                    patch.object(sol_judge, "judge_run", judge_run), \
                    patch.dict(os.environ, {"SECPRBENCH_CODEX_AUTH_FILE": ""}), \
                    patch.object(sys, "argv", ["sol_judge.py", directory, "--roster", str(run / "roster.json")]), \
                    contextlib.redirect_stdout(io.StringIO()):
                sol_judge.main(directory)
            receipt, = [json.loads(p.read_text()) for p in (run / "sol-judge-usage").glob("*.json")]
        self.assertTrue(receipt["completed"])
        self.assertEqual(receipt["usage"]["output_tokens"], 3)

    def test_timed_out_judge_turn_keeps_its_usage(self):
        roster, manifest = pilot()
        turn = json.dumps(dict(type="turn.completed", usage=dict(input_tokens=7, output_tokens=3)))
        login = subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT", b"")

        def judge_run(run, complete, **options):
            complete("prompt", model="gpt-6.2-sol", paper_tools=False, no_web=True)
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            # A CLI that reports its completed turn and then stalls past the deadline.
            codex = run / "bin" / "codex"
            codex.parent.mkdir()
            codex.write_text(f"#!{sys.executable}\nimport sys, time\nsys.stdin.read()\n"
                             f"print({turn!r}, flush=True)\ntime.sleep(30)\n")
            codex.chmod(0o755)
            raw = json.dumps(roster).encode()
            (run / "roster.json").write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            (run / "manifest.json").write_text(json.dumps(dict(manifest, roster_sha256=digest)))
            env = {"SECPRBENCH_CODEX_AUTH_FILE": "", "PATH": str(codex.parent) + os.pathsep + os.environ["PATH"]}
            with patch.object(sol_judge, "PILOT_SHA", digest), patch.object(sol_judge, "JUDGE_TIMEOUT", 2), \
                    patch.object(sol_judge.subprocess, "run", return_value=login), \
                    patch.object(sol_judge, "judge_run", judge_run), patch.dict(os.environ, env), \
                    patch.object(sys, "argv", ["sol_judge.py", directory, "--roster", str(run / "roster.json")]), \
                    self.assertRaises(subprocess.TimeoutExpired):
                sol_judge.main(directory)
            receipt, = [json.loads(p.read_text()) for p in (run / "sol-judge-usage").glob("*.json")]
        self.assertFalse(receipt["completed"])
        self.assertEqual(receipt["usage"], {"input_tokens": 7, "output_tokens": 3})

    def test_judge_timeout_stops_the_cli_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory, "helper.pid")
            # A launcher whose native helper would keep running after the launcher is killed.
            script = ("import subprocess, sys, time\n"
                      "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                      "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                      f"open({str(marker)!r}, 'w').write(str(c.pid))\n"
                      "time.sleep(30)\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                sol_judge.run_group([sys.executable, "-c", script], "", 2)
            pid = int(marker.read_text())
            deadline = time.monotonic() + 2
            alive = True
            while alive and time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
            if alive:
                os.kill(pid, signal.SIGKILL)
            self.assertFalse(alive, "the judge CLI's helper outlived the timeout")

    def test_off_roster_task_is_refused_before_judging(self):
        roster, manifest = pilot()
        # Same count and roster hash, but one assignment swapped for a task outside the frozen pilot.
        outsider = dict(project="redis", bug_id="CVE-HOLDOUT", task_type="buggy", task_id="pr_review_CVE-HOLDOUT",
                        task_sha256="0" * 64)
        manifest["assignments"][0] = outsider
        manifest["tasks"][0] = dict(outsider, status="succeeded", output_dir="x", opaque_id="x")
        code, judged = self.judge(roster, manifest)
        self.assertNotEqual(code, 0)
        self.assertEqual(judged, [])

    def test_changed_task_revision_is_refused_before_judging(self):
        roster, manifest = pilot()
        manifest["tasks"][3] = dict(manifest["tasks"][3], task_sha256="f" * 64)
        code, judged = self.judge(roster, manifest)
        self.assertNotEqual(code, 0)
        self.assertEqual(judged, [])


class SandboxCheckBinding(unittest.TestCase):
    def test_explicit_untagged_pin_requires_runtime_verification(self):
        _, meta = pilot()
        check = dict(backend="assay-sol62", harness="codex", execution={"image_id": IMAGE_ID})
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            roster, pin_file = root / "roster.json", root / "pin.json"
            roster.touch()
            for tag, image in ((None, rig.IMAGE), ("v1", "assay-secprbench:" + commit)):
                pin = dict(tag=tag, commit=commit)
                pin_file.write_text(json.dumps(pin))
                out = root / (tag or "untagged")
                argv = ["rig.py", "--roster", str(roster), "--out", str(out), "--pin", str(pin_file)]
                with patch.object(sys, "argv", argv), patch.object(rig, "freeze", return_value=({}, {})):
                    rig.main()
                harness = json.loads((out / "basic.yaml").read_bytes())["harness"]
                self.assertEqual(harness["image"], image)
                self.assertEqual(harness["command"][-2:], ["--expected-revision", commit])
                with self.assertRaisesRegex(ValueError, "frozen harness"):
                    pilot_log.bind_configuration(meta, check, pin)
                pinned = dict(meta, harness_spec=dict(meta["harness_spec"], command=harness["command"]))
                pilot_log.bind_configuration(pinned, check, pin)
            pin_file.write_text("null")
            with self.assertRaisesRegex(ValueError, "invalid Assay commit"):
                rig.read_pin(pin_file)
        pilot_log.bind_configuration(meta, check)

    def publish(self, manifest=None, check=None):
        """Run pilot_log's publication gate on a completed pilot with no assignments to export."""
        roster, base = pilot()
        raw = json.dumps(roster).encode()
        digest = hashlib.sha256(raw).hexdigest()
        manifest = dict(base, roster_sha256=digest, **(manifest or {}))
        check = dict(dict(backend="assay-sol62", harness="codex", passed=True, checks={},
                          execution={"image_id": IMAGE_ID}), **(check or {}))
        summary = dict(assigned=28, pending=0, judged=28, failed=0, target_hits=0, findings=0, pairs=14)
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / "manifest.json").write_text(json.dumps(manifest))
            (run / "judge_summary.json").write_text(json.dumps(dict(errors=[], evals={}, prompt_version="v")))
            (run / "check.json").write_text(json.dumps(check))
            (run / "roster.json").write_bytes(raw)
            argv = ["pilot_log.py", str(run), str(run / "check.json"), str(run / "published"),
                    "--roster", str(run / "roster.json")]
            with patch.object(pilot_log, "summarize", return_value=summary), \
                    patch.object(pilot_log, "PILOT_SHA", digest), \
                    patch.object(pilot_log, "read_run", return_value=[]), \
                    patch.object(pilot_log, "write_csv"), patch.object(sys, "argv", argv):
                pilot_log.main()

    def test_matching_configuration_publishes(self):
        self.publish()

    def test_off_roster_task_is_refused_at_publication(self):
        _, base = pilot()
        tasks = [dict(task) for task in base["tasks"]]
        tasks[5]["task_sha256"] = "e" * 64
        with self.assertRaises(ValueError):
            self.publish(manifest=dict(tasks=tasks))

    def test_check_from_another_backend_is_refused(self):
        with self.assertRaises(ValueError):
            self.publish(check=dict(backend="another-backend"))

    def test_run_with_widened_egress_is_refused(self):
        with self.assertRaises(ValueError):
            self.publish(manifest=dict(backend_spec=dict(BACKEND_SPEC, egress_hosts=["chatgpt.com", "example.com"])))

    def test_run_with_changed_harness_is_refused(self):
        with self.assertRaises(ValueError):
            self.publish(manifest=dict(harness_spec=dict(HARNESS_SPEC, writable_workspace=True)))
        with self.assertRaises(ValueError):
            self.publish(manifest=dict(harness_spec=dict(HARNESS_SPEC, env={"EXTRA": "1"})))
