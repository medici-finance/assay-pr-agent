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

import procgroup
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

    def test_signalled_judge_stops_children_that_ignore_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "judge-source").mkdir()
            child_pid = run / "child.pid"
            node = run / "bin" / "node"
            node.parent.mkdir()
            node.write_text(f"""#!{sys.executable}
import subprocess, sys, time
from pathlib import Path
code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path({str(child_pid)!r}).write_text(str(child.pid))
time.sleep(60)
""")
            node.chmod(0o755)
            env = dict(os.environ, PATH=str(node.parent) + os.pathsep + os.environ["PATH"])
            judge = subprocess.Popen([sys.executable, str(Path(__file__).with_name("judge.py")), str(run)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 20
            while not child_pid.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.2)
            judge.send_signal(signal.SIGTERM)
            try:
                _, stderr = judge.communicate(timeout=30)
            finally:
                if judge.poll() is None:
                    judge.kill()
            pid = int(child_pid.read_text())
            alive = self._alive(pid)
            if alive:
                self._reap(pid)
            self.assertFalse(alive, "a judge child that ignores SIGTERM outlived the interrupted matcher")
            self.assertEqual(judge.returncode, 128 + signal.SIGTERM, stderr.decode()[-500:])

    def test_quota_deadline_reaches_the_cli_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A launcher whose helper keeps stdout open, as the npm codex wrapper does.
            executable = Path(tmp, "codex")
            executable.write_text(f"#!{sys.executable}\nimport subprocess, sys, time\n"
                                  f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                                  f"time.sleep(30)\n")
            executable.chmod(0o755)
            start = time.monotonic()
            with patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"]), self.assertRaises(RuntimeError):
                read_quota(timeout=0.25)
            self.assertLess(time.monotonic() - start, 10)

    def test_process_group_run_and_shutdown(self):
        self.addCleanup(setattr, procgroup, "_closed", False)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "grandchild.pid")
            script = ("import subprocess, sys, time\n"
                      "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                      f"open({str(marker)!r}, 'w').write(str(c.pid))\n"
                      "time.sleep(30)\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                procgroup.run([sys.executable, "-c", script], timeout=1, grace=2)
            pid = int(marker.read_text())
            alive = self._alive(pid)
            if alive:
                self._reap(pid)
            self.assertFalse(alive, "a timed-out command left its helper running")
            marker.unlink()
            child = procgroup.start([sys.executable, "-c", script])
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            procgroup.stop_all(grace=2)
            self.assertIsNotNone(child.poll())
            pid = int(marker.read_text())
            alive = self._alive(pid)
            if alive:
                self._reap(pid)
            self.assertFalse(alive, "shutdown left a running group behind")
            with self.assertRaises(RuntimeError):
                procgroup.start([sys.executable, "-c", "pass"])

    def test_repeated_stop_sends_no_further_signals(self):
        child = procgroup.start([sys.executable, "-c", "import time; time.sleep(30)"])
        procgroup.stop(child, grace=2)
        procgroup.forget(child)
        with patch.object(procgroup.os, "killpg") as killpg:
            procgroup.stop(child, grace=2)
        killpg.assert_not_called()

    def _interrupt(self, body):
        """Run a wrapper using procgroup, SIGTERM it once its helper is up, and check the helper died."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "helper.pid")
            # The helper ignores SIGTERM before it reports its PID; the command waits for that.
            code = ("import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    f"open({str(marker)!r} + '.tmp', 'w').write(str(os.getpid())); "
                    f"os.rename({str(marker)!r} + '.tmp', {str(marker)!r}); time.sleep(30)")
            helper = ("import os, subprocess, sys, time\n"
                      f"subprocess.Popen([sys.executable, '-c', {code!r}], stdin=subprocess.DEVNULL, "
                      "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                      f"while not os.path.exists({str(marker)!r}): time.sleep(0.02)\n")
            wrapper = Path(tmp, "wrapper.py")
            wrapper.write_text(f"import sys, threading\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                               f"import procgroup\nprocgroup.exit_on_signals()\nHELPER = {helper!r}\n" + body)
            process = subprocess.Popen([sys.executable, str(wrapper)], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE)
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.5)
            process.send_signal(signal.SIGTERM)
            try:
                _, stderr = process.communicate(timeout=20)
            finally:
                if process.poll() is None:
                    process.kill()
            pid = int(marker.read_text())
            alive = self._alive(pid)
            if alive:
                self._reap(pid)
            self.assertFalse(alive, "an interrupted wrapper left a helper running")
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, stderr.decode()[-500:])

    def test_signal_during_group_stop_kills_the_group(self):
        # The command exits at once; its helper ignores SIGTERM, so run() is in stop()'s grace
        # period when the signal arrives.
        self._interrupt("procgroup.run([sys.executable, '-c', HELPER], grace=30)\n")

    def test_signal_while_waiting_for_workers_kills_their_groups(self):
        # As run.py after a case failure: the main thread waits for a worker's review to finish.
        self._interrupt("t = threading.Thread(target=procgroup.run, args=([sys.executable, '-c', HELPER + "
                        "'time.sleep(30)'],))\nt.start()\ntry:\n    raise RuntimeError('case failed')\n"
                        "except RuntimeError:\n    t.join()\n")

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

    def test_unmetered_judge_call_is_not_a_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = "security-pr/runs/2026-12-01-basic-sol62"
            shutil.copytree(verify_results.ROOT / directory, root / directory)
            cases = root / directory / "assignments.csv"
            with cases.open() as stream:
                rows = list(csv.DictReader(stream))
            # One assignment had a timed-out judge call beside a metered one: its cell is blank,
            # while the summary still counts the metered call.
            next(row for row in rows if int(row["judge_calls"]) > 0)["judge_input"] = ""
            with cases.open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
            with patch.object(verify_results, "ROOT", root):
                verify_results.security()
                rows[0]["judge_output"] = str(10 ** 9)
                with cases.open("w") as stream:
                    writer = csv.DictWriter(stream, fieldnames=rows[0])
                    writer.writeheader()
                    writer.writerows(rows)
                with self.assertRaises(ValueError):
                    verify_results.security()

    def test_unreported_reviewer_token_field_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = "security-pr/runs/2026-12-01-basic-sol62"
            shutil.copytree(verify_results.ROOT / directory, root / directory)
            cases = root / directory / "assignments.csv"
            with cases.open() as stream:
                rows = list(csv.DictReader(stream))
            for row in rows:
                row["cached_input_tokens"] = ""
            with cases.open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
            summary = root / directory / "summary.json"
            body = json.loads(summary.read_bytes())
            body["reviewer"]["cached_input_tokens"] = None
            summary.write_text(json.dumps(body))
            with patch.object(verify_results, "ROOT", root):
                verify_results.security()

    def test_blank_cells_on_zero_call_assignments_do_not_loosen_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = "security-pr/runs/2026-12-01-basic-sol62"
            shutil.copytree(verify_results.ROOT / directory, root / directory)
            summary = root / directory / "summary.json"
            body = json.loads(summary.read_bytes())
            # The published OpenSSL repair made no calls and has blank token cells.
            body["reviewer"]["input_tokens"] += 1000
            summary.write_text(json.dumps(body))
            with patch.object(verify_results, "ROOT", root), self.assertRaises(ValueError):
                verify_results.security()

    def test_mirror_timeout_falls_back_to_the_original_repository(self):
        import run
        urls = []

        def git(*args, check=True):
            if args[:2] == ("remote", "add"):
                urls.append(args[3])
            if args[0] == "fetch":
                if "review-bench" in urls[-1]:
                    raise subprocess.TimeoutExpired(["git", *args], 420)
                return subprocess.CompletedProcess(args, 0)
            return subprocess.CompletedProcess(args, 0)
        run.fetch(git, "octo/repo", "a" * 40, "b" * 40)
        self.assertEqual(urls, ["https://github.com/review-bench/octo_repo.git", "https://github.com/octo/repo.git"])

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
