import csv
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from unittest.mock import Mock, patch

import procgroup
from quota import read_quota
import review_output
from review_output import agent_name, candidate_findings, record_review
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

    def test_both_precisions_and_the_accounting_come_from_the_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "reviewbench-219/results"
            shutil.copytree(verify_results.ROOT / "reviewbench-219/results", dest)
            cases = dest / "assignments.csv"
            scores = dest / "results.json"

            def edit(name, change):
                """Change one published value or ledger cell and expect the recomputation to refuse it."""
                directory = root / name / "reviewbench-219/results"
                shutil.copytree(verify_results.ROOT / "reviewbench-219/results", directory)
                change(directory)
                with patch.object(verify_results, "ROOT", root / name), self.assertRaises(ValueError):
                    verify_results.regular()

            def strict_as_grounded(directory):
                body = json.loads((directory / "results.json").read_bytes())
                tier = body["tiers"]["max"]
                tier["accounting"]["strict_precision"] = tier["grounded"]["all"]["micro"]["precision"]
                (directory / "results.json").write_text(json.dumps(body))

            def one_more_dropped(directory):
                path = directory / "assignments.csv"
                with path.open(newline="") as stream:
                    reader = csv.DictReader(stream)
                    fields, rows = reader.fieldnames, list(reader)
                row = next(row for row in rows if row["dropped"] == "0")
                row["dropped"] = "1"
                row["dropped_cited_line_outside_the_reviewed_patch"] = "1"
                with path.open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
                    writer.writeheader()
                    writer.writerows(rows)

            def cap_on_a_receipt_without_the_field(directory):
                path = directory / "assignments.csv"
                with path.open(newline="") as stream:
                    reader = csv.DictReader(stream)
                    fields, rows = reader.fieldnames, list(reader)
                next(row for row in rows if row["tier"] == "regular")["cap_omitted"] = "5"
                with path.open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
                    writer.writeheader()
                    writer.writerows(rows)

            def renamed_reason(directory):
                path = directory / "assignments.csv"
                path.write_text(path.read_text().replace("dropped_quoted_code_does_not_match_the_cited_lines",
                                                         "dropped_some_other_reason", 1))

            def unverified_state(directory):
                path = directory / "assignments.csv"
                path.write_text(path.read_text().replace(",filtered,", ",not-needed,", 1))

            # The committed ledger passes, and its strict precision is TP over findings, below grounded.
            with patch.object(verify_results, "ROOT", root):
                verify_results.regular()
            body = json.loads(scores.read_bytes())
            for tier in body["tiers"].values():
                accounting = tier["accounting"]
                self.assertAlmostEqual(accounting["strict_precision"], accounting["matchedTP"] / accounting["findings"])
                self.assertLess(accounting["strict_precision"], tier["grounded"]["all"]["micro"]["precision"])
                # Unmatched findings are those the judge matched to no reference; strict precision's
                # false positives also include matches to negative references.
                self.assertEqual(accounting["findings"] - tier["grounded"]["all"]["matched"], accounting["unmatched"])
            for name, change in (("strict", strict_as_grounded), ("dropped", one_more_dropped),
                                 ("cap", cap_on_a_receipt_without_the_field), ("reason", renamed_reason),
                                 ("state", unverified_state)):
                shutil.rmtree(root / name, ignore_errors=True)
                edit(name, change)

    def test_atomic_artifacts_follow_regular_file_creation_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            code = """import sys
from pathlib import Path
from review_output import write_atomic
root = Path(sys.argv[1])
(root / "plain.json").write_bytes(b"{}")
write_atomic(root / "candidate.json", b"{}")
write_atomic(root / "attempt.json", b"{}", immutable=True)
"""
            subprocess.run([sys.executable, "-c", code, str(directory)], check=True, umask=0o027,
                           cwd=Path(review_output.__file__).parent)
            modes = {(directory / name).stat().st_mode & 0o777
                     for name in ("plain.json", "candidate.json", "attempt.json")}
            self.assertEqual(modes, {0o640})

    def test_immutable_attempt_publication_works_without_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            report = {"state": "reviewed", "findings": []}
            with patch.object(review_output.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "hardlinks unavailable")):
                self.assertEqual(record_review(directory, "case", report, {}, "agent"), 0)
            candidate = json.loads((directory / "findings/case.json").read_bytes())
            receipt = directory / "attempts/case" / (candidate["receipt_attempt"] + ".json")
            published = receipt.read_bytes()
            self.assertEqual(hashlib.sha256(published).hexdigest(), candidate["receipt_sha256"])
            with self.assertRaises(FileExistsError):
                review_output.write_atomic(receipt, b"replacement", immutable=True)
            self.assertEqual(receipt.read_bytes(), published)

    def test_failed_or_interrupted_rerun_keeps_the_published_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            key = "case"
            report = {"state": "reviewed", "findings": []}
            candidate_path = directory / "findings/case.json"
            receipt_path = directory / "receipts/case.json"
            self.assertEqual(record_review(directory, key, report, {}, "agent"), 0)
            previous_candidate = candidate_path.read_bytes()
            previous_receipt = receipt_path.read_bytes()
            attempt = json.loads(previous_candidate)["receipt_attempt"]
            attempt_path = directory / "attempts" / key / (attempt + ".json")
            self.assertEqual(attempt_path.read_bytes(), previous_receipt)
            self.assertIsNone(record_review(directory, key, {"state": "failed"}, {}, "agent"))
            write_atomic = review_output.write_atomic
            def interrupted_write(path, raw, **kwargs):
                if path == candidate_path:
                    raise OSError("interrupted before publishing candidate")
                return write_atomic(path, raw, **kwargs)
            with patch.object(review_output, "write_atomic", interrupted_write):
                with self.assertRaisesRegex(OSError, "interrupted before publishing candidate"):
                    record_review(directory, key, dict(report, state="partial"), {}, "agent")
            self.assertEqual(candidate_path.read_bytes(), previous_candidate)
            self.assertEqual(receipt_path.read_bytes(), previous_receipt)
            self.assertEqual(attempt_path.read_bytes(), previous_receipt)
            states = {json.loads(path.read_bytes())["state"] for path in attempt_path.parent.glob("*.json")}
            self.assertEqual(states, {"reviewed", "failed", "partial"})

    def test_status_authenticates_the_same_receipt_bytes_it_uses(self):
        import runpy
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp).resolve()
            commit, tag = "1" * 40, "v1"
            (run / "assay-pin.json").write_text(json.dumps({"commit": commit, "tag": tag}))
            cases = [{"nwo": f"owner/repo{index}", "pr_number": index + 1, "head": f"{index + 1:040x}"}
                     for index in range(219)]
            (run / "manifest.json").write_text(json.dumps(cases))
            finding = {"path": "sample.py", "line": 1, "title": "Fixture", "message": "Example finding"}
            strata = {severity: dict(goldenTP=1, coveredTP=0, matched=0, matchedTP=0)
                      for severity in ("all", "high", "medium", "low")}
            authenticated = set()
            for tier in ("regular", "max"):
                model = "fixture-model"
                agent = agent_name(tier, model)
                receipt = {"state": "reviewed", "findings": [finding],
                           "benchmark": {"assay_commit": commit, "assay_tag": tag, "elapsed_seconds": 1,
                                         "model": model, "requested_tier": tier}}
                receipt_raw = json.dumps(receipt).encode()
                candidate_raw = json.dumps({"receipt_sha256": hashlib.sha256(receipt_raw).hexdigest(),
                                            "agent": agent, "findings": candidate_findings([finding], agent)}).encode()
                score_raw = json.dumps({"findings": 1, "unmatched": 1, "strata": strata,
                                        "candidate_sha256": hashlib.sha256(candidate_raw).hexdigest()}).encode()
                for kind, raw in (("receipts", receipt_raw), ("findings", candidate_raw), ("grounded", score_raw)):
                    artifact = run / tier / kind / "owner_repo0_1-00000000.json"
                    artifact.parent.mkdir(parents=True)
                    artifact.write_bytes(raw)
                    if kind in {"receipts", "findings"}:
                        authenticated.add(artifact)
            reads = Counter()
            read_bytes, read_text = Path.read_bytes, Path.read_text
            def count_bytes(path):
                if path in authenticated:
                    reads[path] += 1
                return read_bytes(path)
            def count_text(path, *args, **kwargs):
                if path in authenticated:
                    reads[path] += 1
                return read_text(path, *args, **kwargs)
            status = str(Path(__file__).with_name("status.py"))
            with patch.object(sys, "argv", [status, str(run)]):
                with patch.object(Path, "read_bytes", count_bytes), patch.object(Path, "read_text", count_text):
                    runpy.run_path(status, run_name="status")
                self.assertEqual(reads, Counter({path: 1 for path in authenticated}))
                receipt_path = run / "regular/receipts/owner_repo0_1-00000000.json"
                original_receipt = receipt_path.read_bytes()
                receipt_path.write_bytes(original_receipt + b"\n")
                with self.assertRaisesRegex(ValueError, "score, candidate, and reviewer receipt do not match"):
                    runpy.run_path(status, run_name="status")
                receipt_path.write_bytes(original_receipt)
                candidate_path = run / "regular/findings/owner_repo0_1-00000000.json"
                score_path = run / "regular/grounded/owner_repo0_1-00000000.json"
                candidate = json.loads(candidate_path.read_bytes())
                candidate["findings"][0]["message"] = "Changed fixture"
                candidate_raw = json.dumps(candidate).encode()
                candidate_path.write_bytes(candidate_raw)
                score = json.loads(score_path.read_bytes())
                score["candidate_sha256"] = hashlib.sha256(candidate_raw).hexdigest()
                score_path.write_text(json.dumps(score))
                with self.assertRaisesRegex(ValueError, "candidate findings differ"):
                    runpy.run_path(status, run_name="status")
                # The candidate can commit even if the process stops before updating the convenience copy.
                report = json.loads(original_receipt)
                report["model_invocations"] = 7
                ungraded_key = "owner_repo2_3-00000000"
                ungraded_copy = run / "regular/receipts" / (ungraded_key + ".json")
                write_atomic = review_output.write_atomic
                def interrupted_copy(path, raw, **kwargs):
                    if path in {receipt_path, ungraded_copy}:
                        raise OSError("interrupted before refreshing receipt copy")
                    return write_atomic(path, raw, **kwargs)
                with patch.object(review_output, "write_atomic", interrupted_copy):
                    self.assertEqual(record_review(run / "regular", "owner_repo0_1-00000000",
                                                   report, {}, candidate["agent"]), 1)
                    self.assertEqual(record_review(run / "regular", ungraded_key,
                                                   dict(report, state="degraded"), {}, candidate["agent"]), 1)
                self.assertEqual(receipt_path.read_bytes(), original_receipt)
                self.assertFalse(ungraded_copy.exists())
                failed = dict(report, state="model-unavailable", findings=[])
                self.assertIsNone(record_review(run / "regular", "owner_repo1_2-00000000", failed,
                                                {}, candidate["agent"]))
                self.assertIsNone(record_review(run / "regular", ungraded_key, failed, {}, candidate["agent"]))
                runpy.run_path(status, run_name="status")
                results = json.loads((run / "results.json").read_bytes())
                regular = results["tiers"]["regular"]
                self.assertEqual((results["paired_scored"], regular["completed"], regular["scored"]), (0, 2, 0))
                self.assertEqual(regular["awaiting_judgment"], 2)
                self.assertEqual(regular["failed_without_candidate"], 1)
                self.assertEqual(regular["review_outcomes"], {"reviewed": 1, "degraded": 1, "model-unavailable": 1})
                score["candidate_sha256"] = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
                score_path.write_text(json.dumps(score))
                runpy.run_path(status, run_name="status")
                results = json.loads((run / "results.json").read_bytes())
                self.assertEqual(results["tiers"]["regular"]["awaiting_judgment"], 1)
                self.assertEqual(results["tiers"]["regular"]["paired_model_calls"], 7)
                failed_path, = (run / "regular/attempts/owner_repo1_2-00000000").glob("*.json")
                wrong_tier = json.loads(failed_path.read_bytes())
                wrong_tier["benchmark"]["requested_tier"] = "max"
                failed_path.write_text(json.dumps(wrong_tier))
                with self.assertRaisesRegex(ValueError, "failed reviewer receipt belongs to another tier"):
                    runpy.run_path(status, run_name="status")

    def test_status_leaves_a_missing_receipt_field_blank_and_says_so(self):
        """A synthetic run: regular receipts say nothing about dropped or omitted findings or verification,
        and one max receipt says everything. The ledger blanks what is missing, the summary counts the
        gaps, and the self-check refuses a summary or a ledger that disagrees with the other."""
        import runpy
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            cases = [{"nwo": f"owner/repo{index}", "pr_number": index + 1, "head": f"{index + 1:040x}", "base": "0" * 40}
                     for index in range(219)]
            (run / "manifest.json").write_text(json.dumps(cases))
            reasons = ["cited line outside the reviewed patch", "quoted code does not match the cited lines"]
            for tier in ("regular", "max"):
                for kind in ("grounded", "receipts", "findings"):
                    (run / tier / kind).mkdir(parents=True)
                for index, case in enumerate(cases):
                    key = f"owner_repo{index}_{index + 1}-{case['head'][:8]}"
                    full = tier == "max" and index == 1
                    findings = [{"path": "a.py", "line": 1, "end_line": 1, "title": "t", "message": "m",
                                 "verification_status": "unverified"} for _ in range(2)] if full else []
                    if tier == "regular" and index == 0:
                        findings = [{"path": "a.py", "line": 1, "end_line": 1, "title": "t", "message": "m",
                                     "verification_status": "unverified"},
                                    {"path": "a.py", "line": 1, "end_line": 1, "title": "t", "message": "m"}]
                    receipt = {"state": "degraded" if full else "reviewed", "delivered": tier,
                               "benchmark": {"elapsed_seconds": 1.0, "assay_commit": "14d0db62bfb9"},
                               "model_invocations": 1,
                               "model_usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1},
                               "findings": findings, "degraded": ["b.py"] if full else []}
                    if tier == "max":
                        # Every max receipt records the lists; one PR also records each count.
                        receipt.update(dropped=[], omitted=[], verification={"state": "not-needed"})
                    if full:
                        receipt.update(dropped=[{"path": "a.py", "line": 1, "reason": reason} for reason in reasons],
                                       omitted=["c.png"], verification={"state": "filtered", "before": 5, "after": 3},
                                       omitted_findings=1)
                    (run / tier / "receipts" / f"{key}.json").write_text(json.dumps(receipt))
                    (run / tier / "findings" / f"{key}.json").write_text(json.dumps({"findings": findings}))
                    strata = {severity: {"goldenTP": 4, "coveredTP": int(full), "matched": 2 * int(full),
                                         "matchedTP": int(full)} for severity in ("all", "high", "medium", "low")}
                    (run / tier / "grounded" / f"{key}.json").write_text(json.dumps(
                        {"findings": len(findings), "unmatched": 0, "strata": strata}))
            with patch.object(sys, "argv", ["status.py", str(run)]):
                namespace = runpy.run_path(str(Path(__file__).with_name("status.py")), run_name="status")
            with (run / "assignments.csv").open(newline="") as stream:
                ledger = {(row["tier"], row["case"]): row for row in csv.DictReader(stream)}
            first = ledger["regular", "owner_repo1_2-00000000"]
            second = ledger["max", "owner_repo1_2-00000000"]
            blank = ("dropped", "omitted", "omitted_files", "verification_state", "verification_before",
                     "verification_after", "cap_omitted", "dropped_cited_line_outside_the_reviewed_patch")
            for column in blank:
                self.assertEqual(first[column], "", column)
            self.assertEqual([second[column] for column in ("dropped", "dropped_cited_line_outside_the_reviewed_patch",
                             "dropped_quoted_code_does_not_match_the_cited_lines", "omitted", "omitted_files", "degraded_files",
                             "verification_state", "verification_before", "verification_after", "unverified", "unlabelled", "cap_omitted")],
                             ["2", "1", "1", "1", "c.png", "1", "filtered", "5", "3", "2", "0", "1"])
            # The same PR on the other tier recorded the list but no row of the second reason: zero, not blank.
            self.assertEqual(ledger["max", "owner_repo0_1-00000000"]["dropped_quoted_code_does_not_match_the_cited_lines"], "0")
            # A recorded zero is a recorded value: the verifier refuses a summary that says no receipt has the field.
            column = "dropped_quoted_code_does_not_match_the_cited_lines"
            max_rows = [row for row in csv.DictReader((run / "assignments.csv").open(newline="")) if row["tier"] == "max"]
            with self.assertRaises(ValueError):
                verify_results.verify_recorded(max_rows, column, {"total": None, "without": 219})
            summary = json.loads((run / "results.json").read_bytes())
            nothing = {"total": None, "without": 219}
            regular, max_ = (summary["tiers"][tier]["accounting"] for tier in ("regular", "max"))
            self.assertEqual((regular["dropped"], regular["omitted"], regular["cap_omitted"], regular["dropped_by_reason"][reasons[0]]),
                             (nothing,) * 4)
            self.assertEqual(regular["verification"]["verification_after"], nothing)
            self.assertEqual(regular["unverified"], {"total": 1, "without": 0})
            self.assertEqual(regular["unlabelled"], {"total": 1, "without": 0})
            self.assertNotIn("removed", regular["verification"])
            self.assertEqual(regular["degraded_files"], {"total": 0, "without": 0})
            self.assertEqual(regular["verification"]["states"], {"": 219})
            for key, expected in (("dropped", {"total": 2, "without": 0}), ("omitted", {"total": 1, "without": 0}),
                                  ("cap_omitted", {"total": 1, "without": 218})):
                self.assertEqual(max_[key], expected, key)
            self.assertEqual(max_["dropped_by_reason"][reasons[1]], {"total": 1, "without": 0})
            self.assertEqual(max_["verification"]["verification_after"], {"total": 3, "without": 218})
            self.assertEqual(max_["unverified"], {"total": 2, "without": 0})
            self.assertEqual(max_["unlabelled"], {"total": 0, "without": 0})
            self.assertAlmostEqual(max_["strict_precision"], 1 / 2)
            report = (run / "results.md").read_text()
            self.assertIn("| 5 → 3 on 1 PRs (218 PRs with no verification pass) | 2 | 1 (218 PRs without the field) |", report)
            self.assertIn("| max | 2 | 1 | 0 | 50.0% | 50.0% | 2 | 1 | 1 "
                          "| 5 → 3 on 1 PRs (218 PRs with no verification pass) | 2 | 1 (218 PRs without the field) |", report)
            self.assertIn("| cited line outside the reviewed patch | — | 1 |", report)
            self.assertIn("| quoted code does not match the cited lines | — | 1 |", report)
            self.assertIn("On max, 3 kept by verification less 1 omitted by the cap is the 2 findings scored, and every PR "
                          "carries that count, so the 218 receipts without the field omitted none.", report)
            # Regular's receipts carry no verification state: the row says so and does not read the blank
            # as a pass that did not run, where max's rows name a state. Its one unverified finding is the
            # review model's own label, and its one finding without a status is counted apart.
            self.assertIn("| regular | 2 | 0 | 0 | — | 0.0% | — | — | 0 | — (219 PRs without the field) | 1 (self-labelled; 1 unlabelled) | — |", report)
            # One PR whose cap count does not close against what verification kept and what was scored
            # withdraws the claim for the whole tier.
            receipt = run / "max/receipts/owner_repo1_2-00000000.json"
            body = json.loads(receipt.read_text())
            body["omitted_findings"] = 5
            receipt.write_text(json.dumps(body))
            with patch.object(sys, "argv", ["status.py", str(run)]):
                runpy.run_path(str(Path(__file__).with_name("status.py")), run_name="status")
            report = (run / "results.md").read_text()
            self.assertIn("3 kept by verification, 2 findings scored and 5 cap omissions recorded on 1 receipts; the counts do not "
                          "close on 1 PRs, so a receipt without the field cannot be read as having omitted none.", report)
            self.assertNotIn("omitted none.", report.split("do not close")[0])
            check, summary, reasons_ = namespace["check"], namespace["summary"], namespace["reasons"]
            summary["tiers"]["regular"]["accounting"]["strict_precision"] = 0.9
            with self.assertRaises(ValueError):
                check(summary, reasons_)
            # Back to the value the ledger gives, so the next failure can only be the ledger's own edit.
            summary["tiers"]["regular"]["accounting"]["strict_precision"] = 0.0
            path = run / "assignments.csv"
            before = path.read_text()
            tampered = before.replace("max,owner_repo1_2-00000000,degraded,max,1.0,1,2,0,10,0,1,",
                                      "max,owner_repo1_2-00000000,degraded,max,1.0,1,3,0,10,0,1,", 1)
            self.assertNotEqual(tampered, before)
            path.write_text(tampered)
            with self.assertRaises(ValueError):
                check(summary, reasons_)

            # The historical run has no pin, but a recorded candidate hash still binds the score.
            candidate_path = run / "regular/findings/owner_repo0_1-00000000.json"
            score_path = run / "regular/grounded/owner_repo0_1-00000000.json"
            candidate_raw = candidate_path.read_bytes()
            score = json.loads(score_path.read_bytes())
            score["candidate_sha256"] = hashlib.sha256(candidate_raw).hexdigest()
            score_path.write_text(json.dumps(score))
            with patch.object(sys, "argv", ["status.py", str(run)]):
                runpy.run_path(str(Path(__file__).with_name("status.py")), run_name="status")
                self.assertEqual(json.loads((run / "results.json").read_bytes())["paired_scored"], 219)
                candidate = json.loads(candidate_raw)
                candidate["findings"][0]["message"] = "Replacement fixture"
                candidate_path.write_text(json.dumps(candidate))
                runpy.run_path(str(Path(__file__).with_name("status.py")), run_name="status")
            stale_summary = json.loads((run / "results.json").read_bytes())
            self.assertEqual(stale_summary["paired_scored"], 218)
            self.assertEqual(stale_summary["tiers"]["regular"]["awaiting_judgment"], 1)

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


def tied_reviewer(root):
    """The reviewer a run's tie names. How many of its reviews are running is read beside it."""
    value = json.loads((Path(root) / review_output.BOUND).read_text())
    return {name: value[name] for name in ("provider", "model")}


class ReviewerConfiguration(unittest.TestCase):
    def setUp(self):
        # The runner is one module shared by every test; a run that finished left its stop flag set.
        import run
        run.cases.clear()
        run.stop.clear()

    def test_a_run_without_a_choice_reviews_with_the_historical_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(review_output.load_reviewer(tmp), {"provider": "codex", "model": "gpt-6.2-sol"})
        chosen = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "reviewer.json").write_text(json.dumps(chosen))
            self.assertEqual(review_output.load_reviewer(tmp), chosen)
        # reviewer.json can be removed between the look for it and its read: what is not read is
        # not a choice, so the historical reviewer is used, with no traceback.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "reviewer.json").write_text(json.dumps(chosen))
            with patch.object(review_output.Path, "read_text",
                              side_effect=FileNotFoundError(errno.ENOENT, "removed", "reviewer.json")):
                self.assertEqual(review_output.load_reviewer(tmp), {"provider": "codex", "model": "gpt-6.2-sol"})
            self.assertEqual(review_output.load_reviewer(tmp), chosen)
        # A reviewer.json that is there and cannot be read, as a directory of its name is or a file
        # the operator may not read, is no default choice: it is named with the system's reason.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").mkdir()
            with self.assertRaises(ValueError) as refused:
                review_output.load_reviewer(tmp)
            self.assertEqual(str(refused.exception),
                             f"reviewer.json in this run cannot be read ({self.unreadable(root / 'reviewer.json')})")
            (root / "reviewer.json").rmdir()
            with patch.object(review_output.Path, "read_text",
                              side_effect=PermissionError(errno.EACCES, "Permission denied", "reviewer.json")):
                with self.assertRaises(ValueError) as refused:
                    review_output.load_reviewer(tmp)
            self.assertEqual(str(refused.exception), "reviewer.json in this run cannot be read (Permission denied)")
        # The model reaches agent names, receipts and state directories, so it is a plain ID.
        for bad in ({"provider": "cursor", "model": "m"}, {"provider": "claude", "model": "a/b"},
                    {"provider": "claude", "model": "../m"}, {"provider": "claude", "model": "m model"},
                    {"provider": "claude", "model": ""}, {"provider": "claude", "model": "m", "effort": "high"},
                    {"provider": ["claude"], "model": "m"}, {"provider": "claude", "model": ["m"]},
                    {"provider": None, "model": "m"}, {"provider": "claude", "model": None},
                    ["claude", "m"]):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "reviewer.json").write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    review_output.load_reviewer(tmp)

    def test_a_review_sees_the_operators_login_and_nothing_else(self):
        with patch.dict(os.environ, {"HOME": "/Users/operator", "PATH": "/bin", "CODEX_HOME": "/elsewhere/codex",
                                     "CLAUDE_CONFIG_DIR": "/elsewhere/claude", "USER": "operator",
                                     "ANTHROPIC_API_KEY": "key", "GH_TOKEN": "token", "REVIEW_FORGE_PROJECT": "project"}):
            codex = review_output.subscription_env("codex", None)
            self.assertEqual(codex["CODEX_HOME"], "/elsewhere/codex")
            claude = review_output.subscription_env("claude", None)
            self.assertEqual(claude["CLAUDE_CONFIG_DIR"], "/elsewhere/claude")
            os.environ.pop("CODEX_HOME")
            os.environ.pop("CLAUDE_CONFIG_DIR")
            kept = review_output.kept_environment()
            default_codex = review_output.subscription_env("codex", None)
        # Only the kept settings, the operator's own home and, for each provider, its own configuration.
        self.assertEqual(claude, dict(kept, HOME="/Users/operator", CLAUDE_CONFIG_DIR="/elsewhere/claude"))
        self.assertNotIn("CODEX_HOME", claude)
        self.assertEqual(codex, dict(kept, HOME="/Users/operator", CODEX_HOME="/elsewhere/codex"))
        self.assertNotIn("CLAUDE_CONFIG_DIR", codex)
        self.assertEqual(default_codex, dict(kept, HOME="/Users/operator", CODEX_HOME="/Users/operator/.codex"))
        # No provider key, forge token or project reaches the review, whichever provider it runs on.
        for env in (codex, claude):
            self.assertFalse({"ANTHROPIC_API_KEY", "GH_TOKEN", "REVIEW_FORGE_PROJECT"} & set(env))
        # Nor the login check: with a key or a token exported, the Claude CLI is asked without them,
        # so it reports the login a review would run on, and not the credential it cannot see.
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "key", "CLAUDE_CODE_OAUTH_TOKEN": "token",
                                        "CLAUDE_CONFIG_DIR": "/elsewhere/claude", "USER": "operator"}):
            fake = Path(tmp, "claude")
            fake.write_text(f"#!{sys.executable}\nimport json, os\n"
                            "# A login is kept where the setting says it is, for the user the name says, and nowhere else.\n"
                            "print(json.dumps({'loggedIn': 'ANTHROPIC_API_KEY' not in os.environ and "
                            "'CLAUDE_CODE_OAUTH_TOKEN' not in os.environ and "
                            "os.environ.get('CLAUDE_CONFIG_DIR') == '/elsewhere/claude' and "
                            "os.environ.get('USER') == 'operator', 'authMethod': 'claude.ai'}))\n")
            fake.chmod(0o755)
            path = dict(PATH=tmp + os.pathsep + os.environ["PATH"])
            # The runner's early check and a review's own check, each with the environment it keeps: both
            # find a sign-in kept where `CLAUDE_CONFIG_DIR` says, as they find the one Codex keeps.
            self.assertEqual(review_output.signed_in("claude", dict(review_output.kept_environment(), **path)),
                             "Claude Code login (claude.ai)")
            self.assertEqual(review_output.signed_in("claude", dict(review_output.subscription_env("claude", None), **path)),
                             "Claude Code login (claude.ai)")
            self.assertEqual(review_output.kept_environment()["USER"], "operator")
            # Asked without the setting, the CLI looks where it keeps a login by default, and has none there.
            without = {key: value for key, value in review_output.kept_environment().items() if key != "CLAUDE_CONFIG_DIR"}
            self.assertIsNone(review_output.signed_in("claude", dict(without, **path)))
            # Asked without the user's name, the CLI cannot find the Keychain item its login is kept in,
            # and reports no login: the name is kept for its sake, as the setting above is.
            nameless = {key: value for key, value in review_output.kept_environment().items() if key != "USER"}
            self.assertIsNone(review_output.signed_in("claude", dict(nameless, **path)))
            # Asked with the whole environment, it would not report a subscription login.
            self.assertIsNone(review_output.signed_in("claude", dict(os.environ, **path)))

    def test_a_login_directory_named_relative_is_read_from_where_it_is_first_read(self):
        # A login check and the review it precedes do not run in one directory: the review changes into
        # its checkout before its provider CLI is given its environment. A sign-in kept in a directory
        # named relative to the working one is found by both, as one absolute directory.
        with tempfile.TemporaryDirectory() as tmp:
            start, checkout = Path(tmp, "start"), Path(tmp, "checkout")
            start.mkdir()
            checkout.mkdir()
            (start / "sign-in" / "claude").mkdir(parents=True)
            (start / "sign-in" / "codex").mkdir()
            # Each CLI reports a login where its setting says, read from the directory it runs in.
            (Path(tmp, "claude")).write_text(
                f"#!{sys.executable}\nimport json, os\n"
                "print(json.dumps({'loggedIn': os.path.isdir(os.path.join(os.environ['CLAUDE_CONFIG_DIR'], 'claude')), "
                "'authMethod': 'claude.ai'}))\n")
            (Path(tmp, "codex")).write_text(
                f"#!{sys.executable}\nimport os, sys\n"
                "found = os.path.isdir(os.path.join(os.environ['CODEX_HOME'], 'codex'))\n"
                "print('logged in using chatgpt' if found else 'not logged in')\n"
                "sys.exit(0 if found else 1)\n")
            (Path(tmp, "claude")).chmod(0o755)
            (Path(tmp, "codex")).chmod(0o755)
            settings = {"CLAUDE_CONFIG_DIR": "sign-in", "CODEX_HOME": "sign-in", "USER": "operator",
                        "PATH": tmp + os.pathsep + os.environ["PATH"]}
            previous = os.getcwd()
            os.chdir(start)
            try:
                named = os.getcwd()
                with patch.dict(os.environ, settings):
                    # The login check, where the runner or the review is started: both providers are signed in.
                    checked = review_output.kept_environment()
                    self.assertEqual(review_output.signed_in("claude", checked), "Claude Code login (claude.ai)")
                    self.assertEqual(review_output.signed_in("codex", checked), "ChatGPT subscription")
                    # The review's environment is read once the review has changed into its checkout, where
                    # nothing is kept: it names the directory the check read, and finds the same sign-ins.
                    os.chdir(checkout)
                    claude, codex = review_output.subscription_env("claude", None), review_output.subscription_env("codex", None)
                    self.assertEqual(claude["CLAUDE_CONFIG_DIR"], os.path.join(named, "sign-in"))
                    self.assertEqual(codex["CODEX_HOME"], os.path.join(named, "sign-in"))
                    self.assertEqual(review_output.signed_in("claude", claude), "Claude Code login (claude.ai)")
                    self.assertEqual(review_output.signed_in("codex", codex), "ChatGPT subscription")
                    # Passed on as it was named, the setting would be read from the checkout instead.
                    relative = dict(claude, CLAUDE_CONFIG_DIR="sign-in")
                    self.assertIsNone(review_output.signed_in("claude", relative))
            finally:
                os.chdir(previous)
            # Neither CLI reads `~` as the home directory: each looks for a directory of that name where it
            # runs. So one is read against the home directory, where it is first read, and from another
            # directory names the same sign-ins.
            tilde = dict(settings, HOME=str(start), CLAUDE_CONFIG_DIR="~/sign-in", CODEX_HOME="~/sign-in")
            with patch.dict(os.environ, tilde):
                from_home = review_output.subscription_env("claude", None)
                self.assertEqual(from_home["CLAUDE_CONFIG_DIR"], str(start / "sign-in"))
                self.assertEqual(review_output.subscription_env("codex", None)["CODEX_HOME"], str(start / "sign-in"))
                self.assertEqual(review_output.signed_in("claude", from_home), "Claude Code login (claude.ai)")
                self.assertEqual(review_output.signed_in("codex", review_output.subscription_env("codex", None)),
                                 "ChatGPT subscription")
                # A `~` that names no home directory is passed on as it was named.
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "~ operator/sign-in"}):
                    self.assertEqual(review_output.kept_environment()["CLAUDE_CONFIG_DIR"], "~ operator/sign-in")
                    self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], "~ operator/sign-in")

    def test_login_check_reads_what_the_provider_cli_reports(self):
        for provider, script, expected in (
            ("codex", "print('logged in using chatgpt')", "ChatGPT subscription"),
            ("codex", "import sys; print('not logged in'); sys.exit(1)", None),
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))', "Claude Code login (claude.ai)"),
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "operator@example.com"}))',
             "Claude Code login (claude.ai)"),
            # Signed in, but on something the run does not review with: a token in the environment,
            # a billed API key or a Console account.
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": "oauth_token"}))', None),
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": "api_key"}))', None),
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": "console"}))', None),
            ("claude", 'print(json.dumps({"loggedIn": True}))', None),
            ("claude", 'print(json.dumps({"loggedIn": True, "authMethod": []}))', None),
            ("claude", 'print(json.dumps(["loggedIn", True]))', None),
            ("claude", 'print(json.dumps({"loggedIn": False, "authMethod": "none"}))', None),
            # The method of a subscription login, without a login.
            ("claude", 'print(json.dumps({"loggedIn": False, "authMethod": "claude.ai"}))', None),
            ("claude", 'print(json.dumps({"authMethod": "claude.ai"}))', None),
            ("claude", 'print(json.dumps({"loggedIn": "yes", "authMethod": "claude.ai"}))', None),
            ("claude", 'import sys; print(json.dumps({"loggedIn": True}), file=sys.stderr)', None),
            ("claude", "print('not json')", None),
        ):
            with self.subTest(provider=provider, script=script), tempfile.TemporaryDirectory() as tmp:
                fake = Path(tmp, provider)
                fake.write_text(f"#!{sys.executable}\nimport json, sys\n{script}\n")
                fake.chmod(0o755)
                env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"])
                self.assertEqual(review_output.signed_in(provider, env), expected)

    def test_a_login_check_that_does_not_answer_has_no_login(self):
        # A stuck CLI must not stop the run with a traceback or wait forever.
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider), \
                    patch.object(review_output.subprocess, "run", side_effect=subprocess.TimeoutExpired(["cli"], 60)) as run:
                self.assertIsNone(review_output.signed_in(provider, {}))
                self.assertEqual(run.call_args.kwargs["timeout"], 60)

    def test_preparing_a_claude_run_without_a_model_stops_before_creating_anything(self):
        prepare = Path(review_output.__file__).with_name("prepare.sh")
        for arguments, code, message in (
                (["--provider", "claude"], 2, "supply --model with --provider claude"),
                (["--provider", "claude", "--tag", "v0.12.0"], 2, "supply --model with --provider claude"),
                (["--from-pin", "/elsewhere/assay-pin.json", "--provider", "claude"], 2,
                 "supply --model with --provider claude"),
                (["--effort", "high"], 2, "unknown option: --effort"),
                (["--provider", "cursor", "--model", "m"], 1,
                 "reviewer.json must hold a provider (codex or claude) and a plain model ID"),
                (["--max-input-tokens", "0"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "-5"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "4 000"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "40,000"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "٤٠٠٠٠"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "40000.0"], 1, "a prompt limit is a whole number of tokens, one at the least"),
                # A wrapper that passes an unset budget variable gives an empty value: refused as any
                # other that is not a number of tokens, not read as the absence of one.
                (["--max-input-tokens", ""], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", " "], 1, "a prompt limit is a whole number of tokens, one at the least"),
                (["--max-input-tokens", "40000", "--max-input-tokens", ""], 1,
                 "a prompt limit is a whole number of tokens, one at the least"),
                # The reviewer is checked first: a Claude run without a model is refused before its limit is read.
                (["--max-input-tokens", "40000", "--provider", "claude"], 2, "supply --model with --provider claude")):
            with self.subTest(arguments=arguments), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp, "run")
                result = subprocess.run(["sh", str(prepare), str(target), *arguments], capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, timeout=60)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(message, result.stderr)
                # Each check comes before the run directory and the pin.
                self.assertFalse(target.exists())

    def test_preparing_a_run_freezes_the_prompt_limit_it_was_asked_for(self):
        # The preparation up to its first download, with Git answering from a stand-in: the pin is the
        # stand-in's, and nothing is fetched.
        prepare = Path(review_output.__file__).with_name("prepare.sh")
        with tempfile.TemporaryDirectory() as tmp:
            stand_in = Path(tmp, "bin")
            stand_in.mkdir()
            (stand_in / "python3").symlink_to(sys.executable)
            (stand_in / "git").write_text(
                "#!/bin/sh\n"
                "# Where the repository is, and one commit that holds a package: all the pin asks.\n"
                'for argument in "$@"; do\n'
                '  case $argument in\n'
                '    --show-toplevel) echo "$STAND_IN_REPO" ;;\n'
                '    *"{commit}") echo cccccccccccccccccccccccccccccccccccccccc ;;\n'
                '    ls-tree) printf \'100644 blob bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\\t__init__.py\\0\' ;;\n'
                '    archive) echo "the stand-in Git has no archive" >&2; exit 97 ;;\n'
                '  esac\n'
                'done\n')
            (stand_in / "git").chmod(0o755)
            env = dict(os.environ, PATH=f"{stand_in}:{os.environ['PATH']}", STAND_IN_REPO=str(Path(tmp, "repo")))
            def prepare_run(*options):
                target = Path(tmp, "run")
                shutil.rmtree(target, ignore_errors=True)
                result = subprocess.run(["sh", str(prepare), str(target), "--provider", "claude", "--model", "claude-sonnet-5-5",
                                         *options], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=60)
                # Stopped at its first download, after all it writes before any.
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (97, "", "the stand-in Git has no archive\n"))
                return target
            target = prepare_run("--max-input-tokens", "40000")
            # The limit is written where the runner reads it, beside the reviewer.
            self.assertEqual((target / review_output.LIMIT).read_text(), '{"max_input_tokens": 40000}\n')
            self.assertEqual(review_output.load_limit(target), "40000")
            self.assertEqual(json.loads((target / "reviewer.json").read_text()), {"provider": "claude", "model": "claude-sonnet-5-5"})
            # A run prepared without a limit has none to read.
            target = prepare_run()
            self.assertFalse((target / review_output.LIMIT).exists())
            self.assertIsNone(review_output.load_limit(target))

    def test_a_provider_whose_cli_is_not_installed_has_no_login(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty)
        env = dict(os.environ, PATH=str(empty))
        self.assertIsNone(review_output.signed_in("codex", env))
        self.assertIsNone(review_output.signed_in("claude", env))

    def test_a_run_stops_before_any_review_without_its_providers_login(self):
        import run
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            for provider in ("codex", "claude"):
                reviewer = {"provider": provider, "model": "m"}
                with self.subTest(provider=provider), patch.object(run, "root", root), \
                        patch.object(run, "load_reviewer", return_value=reviewer), \
                        patch.object(run, "signed_in", return_value=None), patch.object(sys, "argv", ["run.py"]), \
                        self.assertRaises(SystemExit) as stopped:
                    run.main()
                run.cases.clear()
                self.assertEqual(stopped.exception.code, f"{review_output.REVIEWERS[provider]} subscription login required.")
                with patch.object(run, "root", root), patch.object(run, "load_reviewer", return_value=reviewer), \
                        patch.object(run, "signed_in", return_value="ChatGPT subscription") as login, patch.object(sys, "argv", ["run.py", "219"]), \
                        self.assertRaises(SystemExit):
                    run.main()
                run.cases.clear()
                login.assert_called_once()
                # The login was read; the case index was refused before any checkout or review.

    @staticmethod
    def published(root, tier="regular", *, legacy=False, provider="Codex CLI", model="gpt-6.2-sol",
                  limit=review_output.UNSAID, base=review_output.UNSAID, key="octo_cat_1-" + "b" * 8):
        """One published review in a run, with the receipt it was scored from. The review was given
        `limit` where one is, as `review.py` records it; a receipt from before that says none. The
        package configured it with `base` where one is, as its report says."""
        benchmark = {"provider": provider, "model": model}
        if limit is not review_output.UNSAID:
            benchmark["prompt_limit"] = limit
        receipt = {"benchmark": benchmark, "findings": [], "state": "empty"}
        if base is not review_output.UNSAID:
            receipt["base_input_tokens"] = base
        raw = json.dumps(receipt)
        if legacy:
            # A publication from before attempts were kept: its receipt is the convenience copy.
            (root / tier / "receipts").mkdir(parents=True)
            (root / tier / "receipts" / (key + ".json")).write_text(raw)
            candidate = dict(agent=f"assay-{tier}-{model}", findings=[], receipt_sha256=review_output.digest(raw.encode()))
        else:
            (root / tier / "attempts" / key).mkdir(parents=True)
            (root / tier / "attempts" / key / ("a" * 32 + ".json")).write_text(raw)
            candidate = dict(agent=f"assay-{tier}-{model}", findings=[], receipt_attempt="a" * 32,
                             receipt_sha256=review_output.digest(raw.encode()))
        (root / tier / "findings").mkdir(parents=True, exist_ok=True)
        (root / tier / "findings" / (key + ".json")).write_text(json.dumps(candidate))

    @staticmethod
    def unreadable(path):
        """What the system says of a file that cannot be read, as a refusal names it."""
        try:
            path.read_text()
        except OSError as error:
            return error.strerror
        raise AssertionError(f"{path} could be read")

    def test_a_run_whose_reviewer_json_is_not_a_reviewer_says_so(self):
        import run
        for bad in ("not json", json.dumps({"provider": "cursor", "model": "m"}), json.dumps({"provider": "claude"})):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "assay-pin.json").write_text("{}")
                (root / "manifest.json").write_text(json.dumps([{}] * 219))
                (root / "reviewer.json").write_text(bad)
                with patch.object(run, "root", root), patch.object(run, "signed_in") as login, \
                        patch.object(sys, "argv", ["run.py"]), self.assertRaises(SystemExit) as stopped:
                    run.main()
                run.cases.clear()
                # One sentence that names the file, and no traceback.
                self.assertTrue(stopped.exception.code.startswith("reviewer.json in this run is not a reviewer ("),
                                str(stopped.exception.code))
                self.assertTrue(stopped.exception.code.endswith("). Fix it, or prepare a new run directory."))
                login.assert_not_called()
        # One that is there and cannot be read, as a directory of its name is, ends the run the same
        # way, with the system's reason in place of what is wrong with it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            (root / "reviewer.json").mkdir()
            with patch.object(run, "root", root), patch.object(run, "signed_in") as login, \
                    patch.object(sys, "argv", ["run.py"]), self.assertRaises(SystemExit) as stopped:
                run.main()
            run.cases.clear()
            self.assertEqual(stopped.exception.code,
                             f"reviewer.json in this run cannot be read ({self.unreadable(root / 'reviewer.json')}). "
                             "Fix it, or prepare a new run directory.")
            login.assert_not_called()

    def test_a_run_with_reviews_is_not_resumed_by_another_reviewer(self):
        import run
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    for tier in review_output.TIERS:
                        shutil.rmtree(root / tier, ignore_errors=True)
                    self.published(root, legacy=legacy)
                    self.published(root, tier="max", provider="Claude Code", model="claude-sonnet-5-5")
                    self.published(root, tier="mid", provider="Claude Code", model="claude-opus-4-5")
                    self.assertEqual(review_output.reviewers_so_far(root),
                                     {("Codex CLI", "gpt-6.2-sol"), ("Claude Code", "claude-sonnet-5-5"),
                                      ("Claude Code", "claude-opus-4-5")})
            # The runner reads its reviewer once, so a run stays with the reviewer it was prepared with.
            for chosen, refused in (({"provider": "claude", "model": "claude-sonnet-5-5"}, True),
                                    ({"provider": "codex", "model": "gpt-6.2-sol"}, True),
                                    ({"provider": "codex", "model": "gpt-7.0-sol"}, True)):
                with self.subTest(chosen=chosen), patch.object(run, "root", root), \
                        patch.object(run, "load_reviewer", return_value=chosen), \
                        patch.object(run, "signed_in", return_value="ChatGPT subscription") as asked, \
                        patch.object(sys, "argv", ["run.py", "0"]), self.assertRaises(SystemExit) as stopped:
                    run.main()
                run.cases.clear()
                # Refused by what the run holds, before the provider's CLI is asked for a login.
                asked.assert_not_called()
                self.assertTrue(refused)
                self.assertTrue(stopped.exception.code.startswith("this run's reviews were written by "), stopped.exception.code)
                self.assertIn("Codex CLI gpt-6.2-sol", stopped.exception.code)
                self.assertIn("Claude Code claude-sonnet-5-5", stopped.exception.code)
            # The reviewer that wrote every review so far resumes the run: its reviews start. Only its
            # review is left in the run.
            shutil.rmtree(root / "max")
            shutil.rmtree(root / "mid")
            shutil.rmtree(root / "regular")
            self.published(root, provider="Claude Code", model="claude-sonnet-5-5")
            worker = Mock(return_value=None)
            run.stop.clear()
            with patch.object(run, "root", root), \
                    patch.object(run, "load_reviewer", return_value={"provider": "claude", "model": "claude-sonnet-5-5"}), \
                    patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)"), \
                    patch.object(run, "review", worker), patch.object(run.procgroup, "exit_on_signals"), \
                    patch.object(sys, "argv", ["run.py", "0", "1"]):
                run.main()
            run.cases.clear()
            self.assertEqual(sorted(call.args[0] for call in worker.call_args_list), [0, 1])
            # The runner checks; the tie is written by a review, and these were stand-ins.
            self.assertFalse((root / review_output.BOUND).exists())

    def test_a_tied_run_that_now_names_another_reviewer_or_limit_is_refused_before_the_provider_is_asked(self):
        import run
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        own = "the limit the pinned package reads from its own settings"
        for chosen, said in ((sonnet, "this run is tied to Codex CLI gpt-6.2-sol, and its reviewer is now Claude Code "
                                      "claude-sonnet-5-5. Prepare a new run directory for another reviewer."),
                             (sol, f"this run is tied to a prompt limit of 40000 tokens, and this review would run within {own}. "
                                   "Prepare a new run directory for another limit.")):
            with self.subTest(reviewer_json=chosen), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "assay-pin.json").write_text("{}")
                (root / "manifest.json").write_text(json.dumps([{}] * 219))
                (root / "reviewer.json").write_text(json.dumps(chosen))
                bound = root / review_output.BOUND
                # A run tied to Codex and to a limit, with a review of its reviewer still counted in it.
                bound.write_text(json.dumps(dict(sol, running=1, limit=40000)))
                for login in (None, "ChatGPT subscription", "Claude Code login (claude.ai)"):
                    with self.subTest(login=login), patch.object(run, "root", root), \
                            patch.object(run, "signed_in", return_value=login) as asked, patch.object(run, "review") as worker, \
                            patch.object(sys, "argv", ["run.py", "0"]), self.assertRaises(SystemExit) as stopped:
                        run.main()
                    run.cases.clear()
                    # Signed in to either provider or to neither, the run ends with the tie's one sentence,
                    # before the provider's CLI is asked and before any review, and writes nothing.
                    self.assertEqual(stopped.exception.code, said)
                    asked.assert_not_called()
                    worker.assert_not_called()
                self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1, limit=40000))

    def test_a_run_is_tied_to_its_first_reviewer_before_any_review(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        import run
        tied = "this run is tied to Claude Code claude-sonnet-5-5, and its reviewer is now Codex CLI gpt-6.2-sol. " \
               "Prepare a new run directory for another reviewer."
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            # An empty run: the first reviewer claims it, and the claim is the file's from then on.
            self.assertFalse((root / review_output.BOUND).exists())
            review_output.bind_reviewer(root, sonnet)
            self.assertEqual(tied_reviewer(root), sonnet)
            review_output.bind_reviewer(root, sonnet)
            # Another reviewer is now the run's choice; the tie refuses it.
            (root / "reviewer.json").write_text(json.dumps(sol))
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol)
            self.assertEqual(str(refused.exception), tied)
            # The runner only checks. It starts reviews without writing a tie, so a run whose every
            # fetch failed is left untied for another reviewer.
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            (root / review_output.BOUND).unlink()
            def start(chosen, *arguments):
                # A completed runner leaves its stop flag set for the reviews it started.
                run.stop.clear()
                outcome = None
                try:
                    with patch.object(run, "root", root), patch.object(run, "load_reviewer", return_value=chosen), \
                            patch.object(run, "signed_in", return_value="ChatGPT subscription"), \
                            patch.object(run, "review", lambda index: None), patch.object(run.procgroup, "exit_on_signals"), \
                            patch.object(sys, "argv", ["run.py", *arguments]):
                        try:
                            run.main()
                        except SystemExit as stopped:
                            outcome = stopped.code
                finally:
                    run.cases.clear()
                return outcome
            # A case outside the roster is refused first, and ties nothing: no review could start.
            self.assertEqual(start(sol, "500"), "case index outside frozen roster")
            self.assertFalse((root / review_output.BOUND).exists())
            self.assertEqual(start(sonnet, "0"), None)
            self.assertFalse((root / review_output.BOUND).exists())
            # A run that a review has tied is refused by another reviewer before any checkout, and the
            # tie is not touched.
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            review_output.bind_reviewer(root, sonnet)
            (root / "reviewer.json").write_text(json.dumps(sol))
            self.assertEqual(start(sol, "0"), tied)
            self.assertEqual(tied_reviewer(root), sonnet)
            # A tie that is not a reviewer is refused, not overwritten.
            (root / review_output.BOUND).write_text("not json")
            with self.assertRaises(ValueError) as refused:
                review_output.check_tie(root, sonnet)
            self.assertEqual(str(refused.exception),
                             "reviewer-bound.json in this run is not a reviewer. Restore it, or prepare a new run directory.")
            # A tie that cannot be read, as a directory of its name is, is refused the same way, and
            # is not replaced.
            (root / review_output.BOUND).unlink()
            (root / review_output.BOUND).mkdir()
            with self.assertRaises(ValueError) as refused:
                review_output.check_tie(root, sonnet)
            self.assertEqual(str(refused.exception),
                             "reviewer-bound.json in this run is not a reviewer. Restore it, or prepare a new run directory.")
            self.assertTrue((root / review_output.BOUND).is_dir())
            (root / review_output.BOUND).rmdir()
            # A claimer killed between writing the tie and publishing it leaves only its staging file.
            (root / ("." + review_output.BOUND + ".pending")).write_text('{"provider": "cl')
            (root / "reviewer.json").write_text(json.dumps(sol))
            review_output.bind_reviewer(root, sol)
            self.assertEqual(tied_reviewer(root), sol)
            self.assertFalse((root / ("." + review_output.BOUND + ".pending")).exists())
        with tempfile.TemporaryDirectory() as tmp:
            # A run directory with reviews from before it could be tied is judged by those reviews.
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            self.published(root, legacy=True)
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sonnet)
            self.assertTrue(str(refused.exception).startswith("this run's reviews were written by Codex CLI gpt-6.2-sol"))
            self.assertFalse((root / review_output.BOUND).exists())
            (root / "reviewer.json").write_text(json.dumps(sol))
            review_output.bind_reviewer(root, sol)
            # A tie that is not a reviewer is refused, not overwritten.
            (root / review_output.BOUND).write_text("not json")
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol)
            self.assertEqual(str(refused.exception),
                             "reviewer-bound.json in this run is not a reviewer. Restore it, or prepare a new run directory.")

    def test_a_published_review_whose_receipt_is_missing_is_named_unless_the_run_is_tied(self):
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.published(root, legacy=legacy)
                # A restored run that kept a published review and lost its receipt: the reviewer that
                # wrote it is unknown, and the run says which review and what to do.
                for gone in ("receipts", "attempts"):
                    shutil.rmtree(root / "regular" / gone, ignore_errors=True)
                with self.assertRaises(ValueError) as refused:
                    review_output.check_run(root, sol)
                self.assertTrue(str(refused.exception).startswith(
                    "the receipt of octo_cat_1-bbbbbbbb under regular is missing or is not the one its findings were scored "
                    "from, so the reviewer that wrote it, and the limit it ran within, are unknown. Restore it, or remove "
                    "that case's findings and attempts to review it again."), str(refused.exception))
                # A tied run is known by its tie, and its receipts are not read.
                (root / review_output.BOUND).write_text(json.dumps(sol))
                with patch.object(review_output, "reviewers_so_far", side_effect=AssertionError("the receipts were read")):
                    review_output.check_run(root, sol)
                    with self.assertRaises(ValueError) as refused:
                        review_output.check_run(root, {"provider": "claude", "model": "claude-sonnet-5-5"})
                self.assertIn("this run is tied to Codex CLI gpt-6.2-sol", str(refused.exception))
        with tempfile.TemporaryDirectory() as tmp:
            # A restored run that pairs a published review with another receipt where its own should be:
            # not the one its findings were scored from, so not evidence of any reviewer.
            root = Path(tmp)
            self.published(root)
            foreign = json.dumps({"benchmark": {"provider": "Claude Code", "model": "claude-sonnet-5-5"}, "findings": [], "state": "empty"})
            (root / "regular" / "attempts" / ("octo_cat_1-" + "b" * 8) / ("a" * 32 + ".json")).write_text(foreign)
            with self.assertRaises(ValueError) as refused:
                review_output.reviewers_so_far(root)
            self.assertTrue(str(refused.exception).startswith("the receipt of octo_cat_1-bbbbbbbb under regular is missing or is not"))
        with tempfile.TemporaryDirectory() as tmp:
            # A restored run whose published review is truncated, names no usable attempt, or is not a
            # review: the same sentence, at startup as in a scan, and not a traceback. An attempt ID has
            # to be the ID: a path that happens to lead to the receipt is refused.
            root = Path(tmp)
            path = root / "regular" / "findings" / ("octo_cat_1-" + "b" * 8 + ".json")
            self.published(root)
            good = json.loads(path.read_text())
            def damaged(value):
                if isinstance(value, str):
                    # Not JSON at all: a publication truncated where it was written or restored.
                    path.write_text(value)
                    return
                path.write_text(json.dumps(value))
            for value in (dict(good, receipt_attempt=None), dict(good, receipt_attempt=5), dict(good, receipt_attempt="short"),
                          dict(good, receipt_attempt="G" * 32), dict(good, receipt_sha256=None), [good], "a review", 5,
                          # One that would resolve to the receipt itself, by a path and not by its ID.
                          dict(good, receipt_attempt="./" + "a" * 32), '{"agent": "assay-regular-gpt-6.2-sol", "findings": ['):
                with self.subTest(value=value):
                    damaged(value)
                    message = "the receipt of octo_cat_1-bbbbbbbb under regular is missing or is not the one its findings were " \
                              "scored from, so the reviewer that wrote it, and the limit it ran within, are unknown. Restore it, " \
                              "or remove that case's findings and attempts to review it again."
                    with self.assertRaises(ValueError) as refused:
                        review_output.reviewers_so_far(root)
                    self.assertEqual(str(refused.exception), message)
                    with self.assertRaises(ValueError) as refused:
                        review_output.check_run(root, {"provider": "codex", "model": "gpt-6.2-sol"})
                    self.assertEqual(str(refused.exception), message)

    def test_a_receipt_that_does_not_name_its_reviewer_in_plain_words_names_its_case(self):
        # Two published reviews, one written by a reviewer whose provider and model are not both
        # plain words: the damaged one is named, as a receipt that cannot be read is, and not a
        # traceback from comparing the two.
        message = ("the receipt of octo_cat_2-cccccccc under regular is missing or is not the one its findings were scored "
                   "from, so the reviewer that wrote it, and the limit it ran within, are unknown. Restore it, or remove "
                   "that case's findings and attempts to review it again.")
        key = "octo_cat_2-" + "c" * 8
        for benchmark in ({"provider": "Codex CLI", "model": None}, {"provider": None, "model": "gpt-6.2-sol"},
                          {"provider": "Codex CLI", "model": 7}, {"provider": "Codex CLI"}, []):
            with self.subTest(benchmark=benchmark), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.published(root)
                raw = json.dumps({"benchmark": benchmark, "findings": [], "state": "empty"})
                (root / "regular" / "attempts" / key).mkdir(parents=True)
                (root / "regular" / "attempts" / key / ("a" * 32 + ".json")).write_text(raw)
                (root / "regular" / "findings" / (key + ".json")).write_text(json.dumps(
                    dict(agent="assay-regular-gpt-6.2-sol", findings=[], receipt_attempt="a" * 32,
                         receipt_sha256=review_output.digest(raw.encode()))))
                with self.assertRaises(ValueError) as refused:
                    review_output.reviewers_so_far(root)
                self.assertEqual(str(refused.exception), message)
                with self.assertRaises(ValueError) as refused:
                    review_output.check_reviewer(root, {"provider": "codex", "model": "gpt-6.2-sol"})
                self.assertEqual(str(refused.exception), message)

    def test_a_run_stays_with_the_prompt_limit_it_is_tied_to(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        own = "the limit the pinned package reads from its own settings"
        tied = "this run is tied to a prompt limit of 40000 tokens, and this review would run within "
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            bound = root / review_output.BOUND
            # An empty run: the first review to claim it ties it to its reviewer and to the limit it
            # runs within, and each review of that reviewer and limit is counted.
            review_output.bind_reviewer(root, sonnet, 40000)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=40000))
            review_output.bind_reviewer(root, sonnet, 40000)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=2, limit=40000))
            # A review that would run within another limit is refused, and the tie is not touched.
            for other, said in ((None, f"{tied}{own}. Prepare a new run directory for another limit."),
                                (20000, f"{tied}20000 tokens. Prepare a new run directory for another limit.")):
                with self.subTest(other=other), self.assertRaises(ValueError) as refused:
                    review_output.bind_reviewer(root, sonnet, other)
                self.assertEqual(str(refused.exception), said)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=2, limit=40000))
            # The read-only checks name the limit where one is given, and a tied run is known by its
            # tie: no receipt is read. A review that does not say a limit is not asked for one.
            receipts = {"side_effect": AssertionError("the receipts were read")}
            with patch.object(review_output, "published_reviews", **receipts):
                self.assertIsNot(review_output.check_tie(root, sonnet), False)
                review_output.check_run(root, sonnet)
                review_output.bind_reviewer(root, sonnet)
                self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=3, limit=40000))
                for check in (review_output.check_tie, review_output.check_run):
                    with self.subTest(check=check.__name__), self.assertRaises(ValueError) as refused:
                        check(root, sonnet, None)
                    self.assertEqual(str(refused.exception), f"{tied}{own}. Prepare a new run directory for another limit.")
                # Another reviewer is still refused first.
                with self.assertRaises(ValueError) as refused:
                    review_output.check_run(root, sol, 40000)
                self.assertTrue(str(refused.exception).startswith("this run is tied to Claude Code claude-sonnet-5-5"))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=3, limit=40000))
            # The account of a review keeps the limit in the tie.
            review_output.end_review(root, sonnet, False)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=2, limit=40000))
            review_output.end_review(root, sonnet, True)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=40000))
            review_output.end_review(root, sonnet, True)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=40000))
            # A run tied to no prompt limit refuses a review that would run within one.
            bound.unlink()
            review_output.bind_reviewer(root, sonnet, None)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sonnet, 40000)
            self.assertEqual(str(refused.exception), "this run is tied to no prompt limit, and this review would run within "
                                                     "40000 tokens. Prepare a new run directory for another limit.")
            review_output.bind_reviewer(root, sonnet, None)
            self.assertEqual(review_output.read_tie(bound), (sonnet, 2, None))
            # A tie whose limit is not one is refused as a tie that is not a reviewer is, and is not
            # overwritten.
            for bad in ("40000", 0, True, [40000]):
                with self.subTest(bad=bad):
                    bound.write_text(json.dumps(dict(sonnet, limit=bad)))
                    with self.assertRaises(ValueError) as refused:
                        review_output.check_tie(root, sonnet)
                    self.assertEqual(str(refused.exception),
                                     "reviewer-bound.json in this run is not a reviewer. Restore it, or prepare a new run directory.")
                    self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=bad))

    def test_a_run_with_reviews_is_not_continued_within_another_limit(self):
        import run
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        own = "the limit the pinned package reads from its own settings"
        written = ("this run's reviews were written within a prompt limit of 40000 tokens, and this review would run within "
                   f"{own}. Prepare a new run directory for another limit.")
        damaged = ("the receipt of octo_cat_1-bbbbbbbb under regular is missing or is not the one its findings were scored "
                   "from, so the reviewer that wrote it, and the limit it ran within, are unknown. Restore it, or remove "
                   "that case's findings and attempts to review it again.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bound = root / review_output.BOUND
            (root / "reviewer.json").write_text(json.dumps(sol))
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            # Reviews published within a limit, in a run that holds no tie: a run directory from
            # before it could be tied, or whose tie was removed by hand. It is judged by them.
            self.published(root, limit=40000)
            self.assertEqual(review_output.limits_so_far(root), {40000})
            self.assertEqual(review_output.reviewers_so_far(root), {("Codex CLI", "gpt-6.2-sol")})
            for other, said in ((20000, "this run's reviews were written within a prompt limit of 40000 tokens, and this review "
                                          "would run within 20000 tokens. Prepare a new run directory for another limit."),
                                (None, written)):
                with self.subTest(other=other):
                    with self.assertRaises(ValueError) as refused:
                        review_output.bind_reviewer(root, sol, other)
                    self.assertEqual(str(refused.exception), said)
                    self.assertFalse(bound.exists())
                    with self.assertRaises(ValueError) as refused:
                        review_output.check_run(root, sol, other)
                    self.assertEqual(str(refused.exception), said)
            # Asked without a limit, a review is judged by who wrote them.
            review_output.check_run(root, sol)
            # The runner reads its limit once with its reviewer, from the file its preparation
            # wrote, and refuses before any checkout: where that file names another limit than the
            # reviews were written within, the run ends with that sentence and starts no review.
            # Within the same one, it starts the review.
            other = ("this run's reviews were written within a prompt limit of 40000 tokens, and this review would run "
                     "within 20000 tokens. Prepare a new run directory for another limit.")
            worker = Mock(return_value=None)
            for limit, outcome, started in (("20000", other, 0), ("40000", None, 1)):
                with self.subTest(limit=limit):
                    # What the runner reads, as its preparation writes it. The runner sets its own
                    # copy from this file at startup, so patching that copy would be undone.
                    (root / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit(limit)) + "\n")
                    with patch.object(run, "root", root), patch.object(run, "load_reviewer", return_value=sol), \
                            patch.object(run, "signed_in", return_value="ChatGPT subscription") as login, \
                            patch.object(run, "review", worker) as review, patch.object(run.procgroup, "exit_on_signals"), \
                            patch.object(sys, "argv", ["run.py", "0"]):
                        review.reset_mock()
                        if outcome is None:
                            run.main()
                            login.assert_called_once()
                        else:
                            with self.assertRaises(SystemExit) as stopped:
                                run.main()
                            self.assertEqual(stopped.exception.code, outcome)
                            # The run's own reviews refuse it, before the provider's CLI is asked.
                            login.assert_not_called()
                        if started:
                            review.assert_called_once_with(0)
                        else:
                            review.assert_not_called()
                    run.cases.clear()
                    run.stop.clear()
                    self.assertFalse(bound.exists())
            (root / review_output.LIMIT).unlink()
            # Within the limit they were written within, the review ties the run to it.
            review_output.bind_reviewer(root, sol, 40000)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1, limit=40000))
            bound.unlink()
            # A review that ran within the pinned package's own limit is one more limit of the run.
            self.published(root, tier="mid", limit=None)
            self.assertEqual(review_output.limits_so_far(root), {40000, None})
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol, 20000)
            self.assertEqual(str(refused.exception), "this run's reviews were written within no prompt limit and a prompt limit "
                                                     "of 40000 tokens, and this review would run within 20000 tokens. "
                                                     "Prepare a new run directory for another limit.")
            self.assertFalse(bound.exists())
            # A receipt whose limit is not one is a damaged one, named as the others are.
            shutil.rmtree(root / "regular")
            shutil.rmtree(root / "mid")
            self.published(root, limit="40000")
            with self.assertRaises(ValueError) as refused:
                review_output.limits_so_far(root)
            self.assertEqual(str(refused.exception), damaged)
            # Receipts from before the limit was recorded do not say, and do not refuse.
            shutil.rmtree(root / "regular")
            self.published(root)
            self.assertEqual(review_output.limits_so_far(root), set())
            review_output.bind_reviewer(root, sol, 40000)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1, limit=40000))
            # One of them that says the limit the package configured its review with ran within it: a
            # review that would run within another limit it is given is refused by it, at its claim and
            # by the runner at startup, and nothing is written.
            bound.unlink()
            shutil.rmtree(root / "regular")
            self.published(root, base=6000)
            self.assertEqual(review_output.limits_so_far(root), set())
            self.assertEqual(review_output.configured_so_far(root), {6000})
            legacy = ("this run's reviews were written within a prompt limit of 6000 tokens, and this review would run "
                      "within 40000 tokens. Prepare a new run directory for another limit.")
            for check in (review_output.check_run, review_output.bind_reviewer):
                with self.subTest(check=check.__name__), self.assertRaises(ValueError) as refused:
                    check(root, sol, 40000)
                self.assertEqual(str(refused.exception), legacy)
                self.assertFalse(bound.exists())
            # Given no limit, it is not refused here: the limit it runs within is known only once it
            # has reviewed, and then it is held to the run, and publishes nothing within another.
            review_output.check_run(root, sol, None)
            review_output.bind_reviewer(root, sol, None)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1, limit=None))
            before = set((root / "regular" / "attempts").glob("*/*.json"))
            with self.assertRaises(ValueError) as refused:
                review_output.publish_review(root, sol, root / "regular", "octo_cat_2-" + "b" * 8,
                                             {"state": "reviewed", "findings": [], "base_input_tokens": 50000}, {}, "agent", None)
            self.assertEqual(str(refused.exception), "this run's reviews were configured with a prompt limit of 6000 tokens, and "
                                                     "this review was configured with 50000 tokens. Prepare a new run directory "
                                                     "for another limit.")
            self.assertEqual(set((root / "regular" / "attempts").glob("*/*.json")), before)
            review_output.end_review(root, sol, False)
            bound.unlink()
            # Within the limit they ran within, a review given it ties the run to it.
            review_output.bind_reviewer(root, sol, 6000)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1, limit=6000))
            # A tie from before ties carried the limit is judged by the published reviews, once, and
            # then says the limit of the review that claimed it.
            bound.unlink()
            shutil.rmtree(root / "regular")
            self.published(root, limit=40000)
            bound.write_text(json.dumps(dict(sol, running=1)))
            # By the runner at startup as by the review that claims it, and the tie is left as it is.
            with self.assertRaises(ValueError) as refused:
                review_output.check_run(root, sol, None)
            self.assertEqual(str(refused.exception), written)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1))
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol, None)
            self.assertEqual(str(refused.exception), written)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=1))
            # Asked without a limit, neither is refused, and the tie still does not say.
            review_output.check_run(root, sol)
            review_output.bind_reviewer(root, sol)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=2))
            review_output.bind_reviewer(root, sol, 40000)
            self.assertEqual(json.loads(bound.read_text()), dict(sol, running=3, limit=40000))

    def test_a_run_that_froze_no_limit_publishes_only_reviews_configured_with_one_limit(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        configured = ("this run's reviews were configured with a prompt limit of {}, and this review was configured with "
                      "{} tokens. Prepare a new run directory for another limit.")
        key = "octo_cat_1-" + "b" * 8
        pr = {"repo": "https://github.com/octo/cat", "base": "a" * 40, "head": "b" * 40, "pr_number": 1}
        def attempts(root):
            return {path for tier in review_output.TIERS for path in (root / tier / "attempts").glob("*/*.json")}
        def publish(root, base, tier="regular", **report):
            # A review that has reviewed: its report names its reviewer and says the limit the package
            # configured it with. One that publishes gives its account, as a review does.
            review = {"state": "reviewed", "findings": [],
                      "benchmark": {"provider": "Claude Code", "model": "claude-sonnet-5-5", "prompt_limit": None}}
            findings = review_output.publish_review(root, sonnet, root / tier, key, dict(review, **report, base_input_tokens=base),
                                                    pr, f"assay-{tier}-claude-sonnet-5-5", None)
            review_output.end_review(root, sonnet, True)
            return findings
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            bound = root / review_output.BOUND
            # A receipt names the limit the package configured its review with; one from before the
            # package said, or one that says nothing that is a limit, says nothing.
            self.assertEqual(review_output.configured_so_far(root), set())
            self.published(root, limit=None, base=6000)
            self.published(root, tier="mid", limit=None, base=40000)
            for number, said in enumerate(("6000", None, 0, True, [6000])):
                with self.subTest(receipt_says=said):
                    self.published(root, tier="max", limit=None, base=said, key=f"octo_cat_1-{number:08x}")
                    self.assertEqual(review_output.configured_so_far(root), {6000, 40000})
            with self.assertRaises(ValueError) as refused:
                review_output.check_configured(root, 6000)
            self.assertEqual(str(refused.exception), configured.format("40000 tokens", 6000))
            for said in (review_output.UNSAID, None, "6000", 0, True, [6000]):
                with self.subTest(report_says=said):
                    review_output.check_configured(root, said)
            for tier in review_output.TIERS:
                shutil.rmtree(root / tier)
            # An empty run: whatever the package configured the first review with is the run's.
            review_output.check_configured(root, 6000)
            review_output.bind_reviewer(root, sonnet, None)
            self.assertEqual(publish(root, 6000), 0)
            self.assertEqual(review_output.configured_so_far(root), {6000})
            self.assertEqual(review_output.limits_so_far(root), {None})
            self.assertEqual(review_output.reviewers_so_far(root), {("Claude Code", "claude-sonnet-5-5")})
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # One the package configured with the same limit publishes beside it, at another tier.
            review_output.bind_reviewer(root, sonnet, None)
            self.assertEqual(publish(root, 6000, tier="mid"), 0)
            self.assertEqual(len(attempts(root)), 2)
            # One started by hand, in an environment that set the package's own limit or over a saved
            # setup, is configured with another: it has reviewed by then, and publishes nothing. It
            # ends with one sentence, and the tie and every attempt are as they were.
            for other in (50000, 40000, 1):
                with self.subTest(configured_with=other):
                    review_output.bind_reviewer(root, sonnet, None)
                    with self.assertRaises(ValueError) as refused:
                        publish(root, other)
                    self.assertEqual(str(refused.exception), configured.format("6000 tokens", other))
                    self.assertEqual(len(attempts(root)), 2)
                    self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
                    review_output.end_review(root, sonnet, False)
            # A report that says nothing that is a limit is not held to one, and still says so.
            review_output.bind_reviewer(root, sonnet, None)
            self.assertEqual(review_output.publish_review(root, sonnet, root / "max", key, {"state": "reviewed", "findings": [],
                                                          "benchmark": {"provider": "Claude Code", "model": "claude-sonnet-5-5",
                                                                        "prompt_limit": None}},
                                                          pr, "assay-max-claude-sonnet-5-5", None), 0)
            self.assertEqual(len(attempts(root)), 3)
            self.assertEqual(review_output.configured_so_far(root), {6000})
            with self.assertRaises(ValueError) as refused:
                publish(root, 50000)
            # A run with no published review and no tie: the check reads nothing and refuses no one.
            for tier in review_output.TIERS:
                shutil.rmtree(root / tier)
            review_output.check_configured(root, 50000)

    def test_the_reviewer_is_read_again_under_the_claim(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            # reviewer.json changed while the first review was starting: the run is tied to neither.
            with patch.object(review_output, "load_reviewer", return_value=sol), self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sonnet)
            self.assertEqual(str(refused.exception),
                             "reviewer.json changed while this review was starting, so its reviews would not all come from "
                             "one reviewer. Start the review again.")
            self.assertFalse((root / review_output.BOUND).exists())
            review_output.bind_reviewer(root, sonnet)
            self.assertEqual(tied_reviewer(root), sonnet)
            # A tied run reads the choice again as well: a review that started on one reviewer and
            # finds another stops here, whatever the tie says.
            (root / "reviewer.json").write_text(json.dumps(sol))
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sonnet)
            self.assertTrue(str(refused.exception).startswith("reviewer.json changed while this review was starting"),
                            str(refused.exception))
            self.assertEqual(tied_reviewer(root), sonnet)
            # A review of the new reviewer itself meets the tie.
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol)
            self.assertIn("this run is tied to Claude Code claude-sonnet-5-5", str(refused.exception))

    def test_a_tie_being_claimed_is_waited_for_and_then_honoured(self):
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sol))
            claiming = threading.Event()
            def claimer():
                with (root / review_output.CLAIM).open("a") as claim:
                    fcntl.flock(claim, fcntl.LOCK_EX)
                    claiming.set()
                    time.sleep(0.3)
                    (root / review_output.BOUND).write_text(json.dumps(sonnet))
            thread = threading.Thread(target=claimer)
            thread.start()
            claiming.wait(5)
            time.sleep(0.05)
            with self.assertRaises(ValueError) as refused:
                review_output.bind_reviewer(root, sol)
            thread.join(5)
            self.assertIn("this run is tied to Claude Code claude-sonnet-5-5", str(refused.exception))

    def test_a_review_checks_its_command_line_reviewer_case_and_login_before_it_ties_the_run(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            (root / "manifest.json").write_text(json.dumps([{"nwo": "octo/cat", "pr_number": 7}, {}]))
            # A case, a tier and a checkout, then the reviewer a run started with, or nothing, after
            # the reviewer the limit its run froze, or nothing, and after the limit the runner's `frozen`,
            # or nothing: any other command line is refused before the review reads its reviewer or asks
            # its provider. A limit is a whole number of tokens.
            for bad in ([], ["0", "regular"], ["0", "regular", "/tmp/repo", "claude"], ["0", "regular", "/tmp/repo", "claude", "m", "x"],
                        ["0", "draft", "/tmp/repo"], ["0", "draft", "/tmp/repo", "claude", "m", "40000"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "0"], ["0", "regular", "/tmp/repo", "claude", "m", "4 000"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "٤٠٠٠٠"], ["0", "regular", "/tmp/repo", "claude", "m", ["40000"]],
                        ["0", "regular", "/tmp/repo", "claude", "m", "40000", "x"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "40000", "Frozen"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "40000", " frozen"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "40000", "frozen "],
                        ["0", "regular", "/tmp/repo", "claude", "m", "none", "frozen", "x"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "none", "frozen", "frozen"],
                        ["0", "regular", "/tmp/repo", "claude", "m", "frozen"], ["0", "regular", "/tmp/repo", "claude", "m", "x", "frozen"],
                        ["0", "regular", "/tmp/repo", "frozen"]):
                with self.subTest(arguments=bad), patch.object(review_output, "load_reviewer") as read, \
                        patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                    review_output.review_setup(root, bad)
                self.assertEqual(str(refused.exception), review_output.USAGE)
                read.assert_not_called()
                asked.assert_not_called()
            # Started by the runner of a run, the review is given that run's reviewer. A reviewer.json
            # changed since is refused before the provider is asked, as is a reviewer that is not one.
            changed = "reviewer.json changed since this run started, so its reviews would not all come from one reviewer. " \
                      "Restore it, or prepare a new run directory for another reviewer."
            for started in (("codex", "gpt-6.2-sol"), ("claude", "claude-opus-4-5")):
                with self.subTest(started=started), patch.object(review_output, "signed_in") as asked, \
                        self.assertRaises(ValueError) as refused:
                    review_output.review_setup(root, ["1", "regular", "/tmp/repo", *started])
                self.assertEqual(str(refused.exception), changed)
                asked.assert_not_called()
            for unknown in (("cursor", "m"), ("claude", "a/b"), ("claude", ["m"])):
                with self.subTest(started=unknown), self.assertRaises(ValueError) as refused:
                    review_output.review_setup(root, ["1", "regular", "/tmp/repo", *unknown])
                self.assertEqual(str(refused.exception), "the runner passed no valid reviewer")
            # A case outside the frozen roster is refused before the provider is asked.
            for outside in ("2", "-1", "x"):
                with self.subTest(index=outside), patch.object(review_output, "signed_in") as asked, \
                        self.assertRaises(ValueError) as refused:
                    review_output.review_setup(root, [outside, "max", "/tmp/repo"])
                self.assertEqual(str(refused.exception), "case index outside frozen roster")
                asked.assert_not_called()
            self.assertFalse((root / review_output.BOUND).exists())
            # Without the provider's subscription login the review is refused, and still nothing is tied.
            with patch.object(review_output, "signed_in", return_value=None) as asked, \
                    self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["0", "max", "/tmp/repo"])
            self.assertEqual(str(refused.exception), "Claude Code subscription login required.")
            asked.assert_called_once_with("claude", review_output.kept_environment())
            self.assertFalse((root / review_output.BOUND).exists())
            # Signed in: the review has its reviewer, its case and the login the CLI reported, and no
            # limit, so it runs within the pinned package's own.
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                self.assertEqual(review_output.review_setup(root, ["1", "regular", "/tmp/repo"]),
                                 (sonnet, {}, "Claude Code login (claude.ai)", "regular", "/tmp/repo", None))
            # The reviewer the run started with is this one: the review goes on.
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                self.assertEqual(review_output.review_setup(root, ["1", "regular", "/tmp/repo", "claude", "claude-sonnet-5-5"]),
                                 (sonnet, {}, "Claude Code login (claude.ai)", "regular", "/tmp/repo", None))
            # Each tier the pinned package reviews at is one, and a limit is read only after the reviewer
            # it follows is the run's.
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                for tier in ("mid", "max"):
                    with self.subTest(tier=tier):
                        self.assertEqual(review_output.review_setup(root, ["1", tier, "/tmp/repo", "claude", "claude-sonnet-5-5", "40000"]),
                                         (sonnet, {}, "Claude Code login (claude.ai)", tier, "/tmp/repo", 40000))
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"), \
                    self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "codex", "gpt-6.2-sol", "40000"])
            self.assertEqual(str(refused.exception), changed)
            # A run that froze a prompt limit has a review started by hand run within it, given on its
            # command line or not. One given that is not the frozen limit is refused before the provider
            # is asked, as is a limit file that is not one; the reviewer is still checked before it.
            (root / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                for by_hand in (["1", "mid", "/tmp/repo"], ["1", "regular", "/tmp/repo", "claude", "claude-sonnet-5-5"],
                                ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "40000"]):
                    with self.subTest(arguments=by_hand):
                        self.assertEqual(review_output.review_setup(root, by_hand),
                                         (sonnet, {}, "Claude Code login (claude.ai)", by_hand[1], "/tmp/repo", 40000))
            conflict = ("this run froze a prompt limit of 40000 tokens and the command line gives 20000, so its reviews "
                        "would not all run within one limit. Start the review without a limit, or prepare a new run "
                        "directory for another.")
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "20000"])
            self.assertEqual(str(refused.exception), conflict)
            asked.assert_not_called()
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "codex", "gpt-6.2-sol", "20000"])
            self.assertEqual(str(refused.exception), changed)
            asked.assert_not_called()
            # The limit file is changed to another limit while the runner goes on. A review the runner
            # started ends with `frozen`, which says the limit is the run's own as the runner read it
            # once at startup: it keeps the limit it was given, or none where the run froze none, and
            # the file is not read for it. The run's tie holds the review to it, as it holds every review.
            (root / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("20000")) + "\n")
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                for marked, limit in ((["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "40000", review_output.FROZEN], 40000),
                                      (["1", "max", "/tmp/repo", "claude", "claude-sonnet-5-5", review_output.NO_LIMIT, review_output.FROZEN], None),
                                      (["1", "regular", "/tmp/repo", "claude", "claude-sonnet-5-5", "20000", review_output.FROZEN], 20000)):
                    with self.subTest(arguments=marked):
                        self.assertEqual(review_output.review_setup(root, marked),
                                         (sonnet, {}, "Claude Code login (claude.ai)", marked[1], "/tmp/repo", limit))
            # The reviewer is still checked before it.
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "codex", "gpt-6.2-sol", "40000", review_output.FROZEN])
            self.assertEqual(str(refused.exception), changed)
            asked.assert_not_called()
            # One started by hand, which gives no such word, reads the file as it stands: it runs within
            # the limit the file now names, and is refused a limit on its command line that is not it.
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                self.assertEqual(review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5"]),
                                 (sonnet, {}, "Claude Code login (claude.ai)", "mid", "/tmp/repo", 20000))
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "40000"])
            self.assertEqual(str(refused.exception),
                             "this run froze a prompt limit of 20000 tokens and the command line gives 40000, so its reviews "
                             "would not all run within one limit. Start the review without a limit, or prepare a new run "
                             "directory for another.")
            asked.assert_not_called()
            (root / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            # The runner says `none` where the run froze none when it started. A limit file in the run
            # by then is refused before the provider is asked; without one the review runs within the
            # pinned package's own limit. The reviewer is still checked first.
            appeared = ("this review was started as one of a run that froze no prompt limit, and the run now holds one of "
                        "40000 tokens, so its reviews would not all run within one limit. Restore the run to how it was "
                        "prepared, or prepare a new run directory.")
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "none"])
            self.assertEqual(str(refused.exception), appeared)
            asked.assert_not_called()
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo", "codex", "gpt-6.2-sol", "none"])
            self.assertEqual(str(refused.exception), changed)
            asked.assert_not_called()
            for bad in ("", "40000", '{"max_input_tokens": "40000"}', '{"max_input_tokens": 0}'):
                with self.subTest(bad=bad):
                    (root / review_output.LIMIT).write_text(bad)
                    with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                        review_output.review_setup(root, ["1", "mid", "/tmp/repo"])
                    self.assertEqual(str(refused.exception),
                                     "prompt-limit.json in this run is not a prompt limit. Fix it, or prepare a new run directory.")
                    with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                        review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", "none"])
                    self.assertEqual(str(refused.exception),
                                     "prompt-limit.json in this run is not a prompt limit. Fix it, or prepare a new run directory.")
                    asked.assert_not_called()
                    # The runner's reading is kept as given: the file is not read for it.
                    with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                        self.assertEqual(review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5",
                                                                          "none", review_output.FROZEN]),
                                         (sonnet, {}, "Claude Code login (claude.ai)", "mid", "/tmp/repo", None))
            # A limit file that cannot be read, as a directory of its name is, ends the review the
            # same way, with the system's reason, and with the provider not asked.
            (root / review_output.LIMIT).unlink()
            (root / review_output.LIMIT).mkdir()
            with patch.object(review_output, "signed_in") as asked, self.assertRaises(ValueError) as refused:
                review_output.review_setup(root, ["1", "mid", "/tmp/repo"])
            self.assertEqual(str(refused.exception),
                             f"prompt-limit.json in this run cannot be read ({self.unreadable(root / review_output.LIMIT)}). "
                             "Fix it, or prepare a new run directory.")
            asked.assert_not_called()
            # The runner read it before it became unreadable: the review keeps what it was given.
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                self.assertEqual(review_output.review_setup(root, ["1", "regular", "/tmp/repo", "claude", "claude-sonnet-5-5", "40000",
                                                                  review_output.FROZEN]),
                                 (sonnet, {}, "Claude Code login (claude.ai)", "regular", "/tmp/repo", 40000))
            (root / review_output.LIMIT).rmdir()
            with patch.object(review_output, "signed_in", return_value="Claude Code login (claude.ai)"):
                for said_none in (["1", "max", "/tmp/repo", "claude", "claude-sonnet-5-5", review_output.NO_LIMIT],
                                  ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", review_output.NO_LIMIT]):
                    with self.subTest(arguments=said_none):
                        self.assertEqual(review_output.review_setup(root, said_none),
                                         (sonnet, {}, "Claude Code login (claude.ai)", said_none[1], "/tmp/repo", None))
            # Only the runner's word is `none`: anything else that is not a number of tokens is no limit.
            for bad in ("None", "NONE", "none ", " none", "nones"):
                with self.subTest(bad=bad), patch.object(review_output, "signed_in") as asked, \
                        self.assertRaises(ValueError) as refused:
                    review_output.review_setup(root, ["1", "mid", "/tmp/repo", "claude", "claude-sonnet-5-5", bad])
                self.assertEqual(str(refused.exception), review_output.USAGE)
                asked.assert_not_called()
            # Nothing is tied yet: the review ties its run after this, once the pinned package is checked.
            self.assertFalse((root / review_output.BOUND).exists())
            # The tie is created once, and a tied run is not scanned for receipts again.
            with patch.object(review_output, "reviewers_so_far") as scan:
                review_output.bind_reviewer(root, sonnet)
                scan.assert_called_once()
                review_output.bind_reviewer(root, sonnet)
                scan.assert_called_once()
            self.assertEqual(tied_reviewer(root), sonnet)

    def test_the_runner_starts_each_review_with_the_reviewer_it_started_with_and_no_login(self):
        import run
        case = {"nwo": "octo/cat", "pr_number": 1, "base": "a" * 40, "head": "b" * 40}
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        started, options_seen = [], []
        def start(args, **options):
            started.append(args)
            options_seen.append(options)
            return 0
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "reviewer", sol), patch.object(run, "cases", [case]), patch.object(run, "fetch"), \
                patch.object(run, "wait_for_subscription"), \
                patch.object(run.subprocess, "run", return_value=type("Done", (), {"returncode": 0})()), \
                patch.object(run.procgroup, "run", side_effect=start):
            run.review(0)
        # A case, a tier and a checkout, then the reviewer this run started with and `none` for the
        # prompt limit, as this run froze none when the runner started. No login travels to a review:
        # it asks its provider CLI itself.
        script = str(Path(tmp) / "review.py")
        self.assertEqual([args[:4] for args in started], [[sys.executable, script, "0", "regular"], [sys.executable, script, "0", "max"]])
        # `frozen` says the limit is the run's own as the runner read it once at startup.
        self.assertEqual([args[5:] for args in started], [["codex", "gpt-6.2-sol", "none", "frozen"]] * 2)
        self.assertTrue(all(len(args) == 9 and args[4].endswith("/repo") for args in started))
        self.assertEqual([options["env"] for options in options_seen], [run.env, run.env])
        self.assertNotIn("login", json.dumps(run.env))

    def test_the_runner_starts_each_review_within_the_prompt_limit_its_run_froze(self):
        import contextlib
        import io
        import run
        case = {"nwo": "octo/cat", "pr_number": 1, "base": "a" * 40, "head": "b" * 40}
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        started, printed = [], io.StringIO()
        def start(args, **options):
            started.append(args)
            return 0
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "root", Path(tmp)), \
                patch.object(run, "reviewer", sonnet), patch.object(run, "cases", [case]), patch.object(run, "fetch"), \
                patch.object(run, "limit", "40000"), patch.object(run.procgroup, "run", side_effect=start), \
                patch.object(run.subprocess, "run", return_value=type("Done", (), {"returncode": 0})()), \
                contextlib.redirect_stdout(printed):
            run.review(0)
        # The reviewer this run started with, then the limit its preparation froze: on both tiers, as
        # the text the review's command line takes it in.
        self.assertEqual([args[5:] for args in started], [["claude", "claude-sonnet-5-5", "40000", "frozen"]] * 2)
        self.assertTrue(all(len(args) == 9 and args[4].endswith("/repo") for args in started))
        # Each review says which limit it runs within.
        self.assertEqual(printed.getvalue().splitlines(),
                         ["[1/1] octo_cat_1-bbbbbbbb regular within 40000 tokens Claude Code claude-sonnet-5-5",
                          "[1/1] octo_cat_1-bbbbbbbb max within 40000 tokens Claude Code claude-sonnet-5-5"])

    def test_a_run_reads_at_startup_the_prompt_limit_it_froze_and_refuses_one_that_is_no_limit(self):
        import contextlib
        import io
        import run
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        refused = "prompt-limit.json in this run is not a prompt limit. Fix it, or prepare a new run directory."
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assay-pin.json").write_text("{}")
            (root / "manifest.json").write_text(json.dumps([{}] * 219))
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            seen = []
            def start():
                # The runner on this run directory, its reviews replaced by a record of the limit each
                # was started with. What the runner read is kept off the other tests, which start
                # reviews without it. It answers with how the run ended and how often the login was asked.
                seen.clear()
                run.stop.clear()
                run.cases.clear()
                outcome = None
                with patch.object(run, "limit", None), patch.object(run, "root", root), \
                        patch.object(run, "signed_in", return_value="Claude Code login (claude.ai)") as login, \
                        patch.object(run, "review", lambda index: seen.append(run.limit)), \
                        patch.object(run.procgroup, "exit_on_signals"), patch.object(sys, "argv", ["run.py", "0"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    try:
                        run.main()
                    except SystemExit as stopped:
                        outcome = stopped.code
                return outcome, login.call_count
            # A run prepared without a limit, as every run prepared before the option existed, leaves
            # each review to the limit the pinned package reads from its own settings.
            self.assertEqual(start(), (None, 1))
            self.assertEqual(seen, [None])
            # What preparation writes is what the runner reads.
            (root / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            self.assertEqual(review_output.load_limit(root), "40000")
            self.assertEqual(start(), (None, 1))
            self.assertEqual(seen, ["40000"])
            # A file that is not a prompt limit ends the run at startup with one sentence that names
            # the file: before the provider is asked for its login, and before any review.
            for bad in ("", "not json", "40000", "[]", "[40000]", "{}", '{"max_input_tokens": "40000"}',
                        '{"max_input_tokens": 40000.0}', '{"max_input_tokens": true}', '{"max_input_tokens": 0}',
                        '{"max_input_tokens": -5}', '{"max_input_tokens": null}', '{"max_input_tokens": 40000, "tier": "mid"}',
                        '{"prompt_limit": 40000}'):
                with self.subTest(bad=bad):
                    (root / review_output.LIMIT).write_text(bad)
                    self.assertEqual(start(), (refused, 0))
                    self.assertEqual(seen, [])
            # A limit file that is there and cannot be read, as a directory of its name is, ends the
            # run the same way, with the system's reason.
            (root / review_output.LIMIT).unlink()
            (root / review_output.LIMIT).mkdir()
            self.assertEqual(start(), (f"prompt-limit.json in this run cannot be read ({self.unreadable(root / review_output.LIMIT)}). "
                                       "Fix it, or prepare a new run directory.", 0))
            self.assertEqual(seen, [])
            (root / review_output.LIMIT).rmdir()
            # A limit is a whole number of tokens, one at the least, in the digits a command line takes.
            for bad in ("", "0", "-5", "+5", "4 000", "40,000", "٤٠٠٠٠", "40000.0", " 40000", "40000\n", None, ["40000"], 40000):
                with self.subTest(bad=bad), self.assertRaises(ValueError) as stopped:
                    review_output.frozen_limit(bad)
                self.assertEqual(str(stopped.exception), "a prompt limit is a whole number of tokens, one at the least")
            self.assertEqual(review_output.frozen_limit("1"), {"max_input_tokens": 1})
            self.assertEqual(review_output.frozen_limit("040000"), {"max_input_tokens": 40000})

    def test_a_review_runs_from_a_staged_run_and_ties_it_only_once_it_can_review(self):
        # `review.py` as the runner starts it, from a staged run. The pinned reviewer and the provider
        # CLI are stand-ins, so this is the whole script without a model call.
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        started = ("claude", "claude-sonnet-5-5")
        with tempfile.TemporaryDirectory() as tmp:
            run, repo = Path(tmp, "run"), Path(tmp, "checkout", "repo")
            run.mkdir()
            repo.mkdir(parents=True)
            def git(*arguments):
                return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *arguments],
                                      check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            revisions = []
            for n in range(2):
                (repo / f"file{n}").write_text(str(n))
                git("add", ".")
                git("commit", "-q", "-m", f"revision {n}")
                revisions.append(git("rev-parse", "HEAD"))
            case = {"nwo": "octo/cat", "pr_number": 7, "repo": "https://github.com/octo/cat", "base": revisions[0],
                    "head": revisions[1], "title": "A pull request", "body": "Its description"}
            key = "octo_cat_7-" + revisions[1][:8]
            for name in ("review.py", "review_output.py"):
                shutil.copy(Path(__file__).resolve().parent / name, run / name)
            (run / "manifest.json").write_text(json.dumps([case]))
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            pin = run / "assay-pin.json"
            pin.write_text("{}")
            (run / "assay_pin.py").write_text(
                "import json, sys\n"
                "def load_pin(path):\n"
                "    pin = json.loads(path.read_text()); pin.setdefault('tag', None)\n"
                "    return pin\n"
                "def verify_tree(source, pin):\n"
                "    pass\n"
                "def verify_package(pin):\n"
                "    if pin.get('broken'):\n"
                "        sys.exit('the installed package is not the pinned one')\n"
                "    return 'c' * 40\n")
            (run / "cursor_pr").mkdir()
            (run / "cursor_pr" / "bench.py").write_text(
                "import contextlib\n"
                "case = {}\n"
                "def described(description):\n"
                "    case.update(description)\n"
                "    return contextlib.nullcontext()\n")
            (run / "cursor_pr" / "engine.py").write_text("login_env = None\n")
            # What the stand-in reviewer reports is read from outcome.json: a review, or a failed one.
            (run / "cursor_pr" / "cli.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "from . import bench\n"
                "def main():\n"
                "    outcome = json.loads((Path(__file__).resolve().parents[1] / 'outcome.json').read_text())\n"
                "    if outcome.get('started'):\n"
                "        Path(outcome['started']).touch()\n"
                "    if outcome.get('wait_for'):\n"
                "        import time\n"
                "        deadline = time.monotonic() + 120\n"
                "        while not Path(outcome['wait_for']).exists() and time.monotonic() < deadline:\n"
                "            time.sleep(0.05)\n"
                "    if outcome.get('untie'):\n"
                "        # The run's tie is removed while this review is reviewing.\n"
                "        (Path(__file__).resolve().parents[1] / 'reviewer-bound.json').unlink()\n"
                "    if outcome.get('retie'):\n"
                "        # The run is tied to another reviewer while this review is reviewing.\n"
                "        (Path(__file__).resolve().parents[1] / 'reviewer-bound.json').write_text(json.dumps(outcome['retie']))\n"
                "    print(json.dumps({'state': outcome['state'], 'model_invocations': 1, 'argv': sys.argv[1:], 'case': bench.case,\n"
                "                      'error': outcome.get('error'),\n"
                "                      'base_input_tokens': outcome['base_input_tokens'] if 'base_input_tokens' in outcome else 6000,\n"
                "                      'settings': {k: os.environ.get(k) for k in ('REVIEW_PROVIDER', 'REVIEW_AUTH_MODE', 'REVIEW_MODEL')},\n"
                "                      'findings': [{'path': 'a.py', 'line': 3, 'title': 'Unused import', 'message': 'Remove it.'}] if outcome['state'] == 'reviewed' else []}))\n"
                "    return 0\n")
            reviewer_cli = (run / "cursor_pr" / "cli.py").read_text()
            outcome = run / "outcome.json"
            def outcome_is(**data):
                outcome.write_text(json.dumps(data))
            outcome_is(state="reviewed")
            # The provider CLI is a stand-in on the review's PATH that reports a subscription login.
            provider = Path(tmp, "provider")
            provider.mkdir()
            (provider / "claude").write_text("#!/bin/sh\necho '{\"loggedIn\": true, \"authMethod\": \"claude.ai\"}'\n")
            (provider / "claude").chmod(0o755)
            # Git from where this test found it: on a host that keeps it outside /usr/bin and /bin, the
            # review's checkout check needs it too.
            git_directory = Path(shutil.which("git")).parent
            def review(signed_in=True, checkout=repo, *chosen):
                path = f"{provider}:{git_directory}:/usr/bin:/bin" if signed_in else f"{git_directory}:/usr/bin:/bin"
                return subprocess.run([sys.executable, str(run / "review.py"), "0", "regular", str(checkout), *chosen], cwd=tmp,
                                      env={"PATH": path, "HOME": tmp}, capture_output=True, text=True, timeout=120)
            def start(signed_in=True, checkout=repo, *chosen):
                # A review whose end the test decides.
                path = f"{provider}:{git_directory}:/usr/bin:/bin" if signed_in else f"{git_directory}:/usr/bin:/bin"
                return subprocess.Popen([sys.executable, str(run / "review.py"), "0", "regular", str(checkout), *chosen], cwd=tmp,
                                        env={"PATH": path, "HOME": tmp}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            def attempts():
                return list((run / "regular" / "attempts").glob("*/*.json"))
            bound = run / review_output.BOUND
            # A staged package that is not the pinned one: refused with nothing written and nothing tied.
            pin.write_text('{"broken": true}')
            refused = review()
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, "the installed package is not the pinned one"))
            pin.write_text("{}")
            # Without the provider's subscription login: the same.
            refused = review(signed_in=False)
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, "Claude Code subscription login required."))
            # A path that is not a working checkout of this case at its head: refused the same way.
            not_checkout = f" is not a working checkout of this case at its head that holds its base"
            empty = Path(tmp, "checkout", "empty")
            empty.mkdir()
            refused = review(True, empty, *started)
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, str(empty) + not_checkout))
            # A bare mirror of the checkout holds both revisions and has no working tree.
            bare = Path(tmp, "checkout", "bare")
            subprocess.run(["git", "clone", "--quiet", "--bare", str(repo), str(bare)], check=True, capture_output=True)
            refused = review(True, bare, *started)
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, str(bare) + not_checkout))
            # A working checkout that is not at the head of the case.
            git("checkout", "-q", "--detach", revisions[0])
            refused = review(True, repo, *started)
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, str(repo) + not_checkout))
            git("checkout", "-q", "--detach", revisions[1])
            # A repository configured as bare has a `.git` directory, resolves both revisions and HEAD,
            # and has no working tree.
            git("config", "core.bare", "true")
            refused = review(True, repo, *started)
            self.assertEqual((refused.returncode, refused.stderr.strip()), (1, str(repo) + not_checkout))
            git("config", "core.bare", "false")
            # Given a reviewer other than the one it was started with, so a reviewer.json changed since.
            refused = review(True, repo, "codex", "gpt-6.2-sol")
            self.assertEqual(refused.returncode, 1)
            self.assertTrue(refused.stderr.startswith("reviewer.json changed since this run started"), refused.stderr)
            self.assertEqual(attempts(), [])
            self.assertFalse(bound.exists())
            # The run is tied to another reviewer while a review is reviewing: it publishes nothing.
            opus = {"provider": "claude", "model": "claude-opus-4-5"}
            outcome_is(state="reviewed", retie=opus)
            refused = review()
            self.assertEqual((refused.returncode, refused.stderr.strip()),
                             (1, "this run is tied to Claude Code claude-opus-4-5, and its reviewer is now Claude Code "
                                 "claude-sonnet-5-5. Prepare a new run directory for another reviewer."))
            self.assertEqual(attempts(), [])
            self.assertEqual(tied_reviewer(run), opus)
            bound.unlink()
            # The tie removed while a review is reviewing: it publishes nothing, and the run stays untied.
            outcome_is(state="reviewed", untie=True)
            refused = review()
            self.assertEqual((refused.returncode, refused.stderr.strip()),
                             (1, "reviewer-bound.json was removed while this review was reviewing, so the run is no longer "
                                 "tied to a reviewer. Restore it, or prepare a new run directory."))
            self.assertEqual(attempts(), [])
            self.assertFalse(bound.exists())
            # A review that ends without one, as the first in a run that holds none: its attempt is
            # kept, and it gives the tie back.
            outcome_is(state="error", error="model not found")
            failed = review()
            self.assertEqual((failed.returncode, failed.stdout.strip(), failed.stderr.strip()),
                             (2, "", f"{key} regular: error: model not found"))
            self.assertEqual(len(attempts()), 1)
            self.assertFalse(bound.exists())
            # So the reviewer can be corrected in reviewer.json and the run started again.
            (run / "reviewer.json").write_text(json.dumps(opus))
            failed = review()
            self.assertEqual((failed.returncode, failed.stderr.strip()), (2, f"{key} regular: error: model not found"))
            self.assertEqual(len(attempts()), 2)
            self.assertFalse(bound.exists())
            # A pinned package that does not import ends the review where it is, once the run is tied:
            # the tie is given back, so the import can be fixed and the run started again.
            cli = run / "cursor_pr" / "cli.py"
            cli.write_text("raise ImportError('no cli')\n")
            broke = review()
            cli.write_text(reviewer_cli)
            self.assertEqual((broke.returncode, broke.stdout), (1, ""))
            self.assertIn("ImportError: no cli", broke.stderr)
            self.assertEqual(len(attempts()), 2)
            self.assertFalse(bound.exists())
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            # A review asked to terminate while it reviews gives its account of the tie back, as one
            # that fails does. Ended where the signal found it, it would keep its count for good, and
            # the empty run could then never be taken by a corrected reviewer.
            end_now, reviewing = Path(tmp, "end-now"), Path(tmp, "reviewing")
            def reviewing_is(process):
                deadline = time.monotonic() + 60
                while not reviewing.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(reviewing.exists(), process.communicate(timeout=120)[1] if process.poll() is not None else "not started")
            kept = len(attempts())
            outcome_is(state="reviewed", wait_for=str(end_now), started=str(reviewing))
            stopped = start()
            reviewing_is(stopped)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            stopped.send_signal(signal.SIGTERM)
            ended = stopped.communicate(timeout=120)
            self.assertEqual((stopped.returncode, ended[0].strip(), ended[1].strip()), (143, "", ""))
            self.assertEqual(len(attempts()), kept)
            self.assertFalse(bound.exists())
            # While another of its reviewer's reviews is reviewing, the tie stays, with the count the
            # terminated review gave up.
            reviewing.unlink()
            slow = start()
            reviewing_is(slow)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            # A review refused at its claim gives no account. With reviewer.json changed while it was
            # starting (the provider CLI is asked between its two reads), the running review's count
            # is not given up on its behalf.
            login = (provider / "claude").read_text()
            (provider / "claude").write_text(
                "#!/bin/sh\necho '{\"loggedIn\": true, \"authMethod\": \"claude.ai\"}'\n"
                "if [ -e \"$HOME/switch\" ]; then rm \"$HOME/switch\"; "
                "printf '%s' '{\"provider\": \"claude\", \"model\": \"claude-opus-4-5\"}' > \"$HOME/run/reviewer.json\"; fi\n")
            Path(tmp, "switch").write_text("")
            refused = review()
            (provider / "claude").write_text(login)
            self.assertEqual((refused.returncode, refused.stderr.strip()),
                             (1, "reviewer.json changed while this review was starting, so its reviews would not all come "
                                 "from one reviewer. Start the review again."))
            self.assertFalse(Path(tmp, "switch").exists())
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            reviewing.unlink()
            stopped = start()
            reviewing_is(stopped)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=2, limit=None))
            stopped.send_signal(signal.SIGTERM)
            ended = stopped.communicate(timeout=120)
            self.assertEqual((stopped.returncode, ended[0].strip(), ended[1].strip()), (143, "", ""))
            self.assertEqual(len(attempts()), kept)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            end_now.touch()
            out, err = slow.communicate(timeout=120)
            self.assertEqual((slow.returncode, out.strip()), (0, f"{key} regular: reviewed, 1 findings"), err)
            self.assertEqual(tied_reviewer(run), sonnet)
            # An empty run again, for the reviews that follow.
            shutil.rmtree(run / "regular")
            bound.unlink()
            # A request that comes before the review holds the claim lock ends it at once: nothing
            # of its own is claimed, so there is no account to give, and a holder that stalls must
            # not make the wait one that cannot be ended. The tie the stalled review holds, with
            # its count, is not touched.
            outcome_is(state="reviewed", wait_for=str(end_now), started=str(reviewing))
            reviewing.unlink()
            for name in ("SIGTERM", "SIGHUP", "SIGINT"):
                bound.write_text(json.dumps(dict(sonnet, running=1)))
                held, release = threading.Event(), threading.Event()
                def holder():
                    with (run / review_output.CLAIM).open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        held.set()
                        release.wait(60)
                thread = threading.Thread(target=holder)
                thread.start()
                self.assertTrue(held.wait(20))
                stopped = start()
                # Blocked on the claim, with no claim of its own.
                time.sleep(1.0)
                self.assertIsNone(stopped.poll())
                stopped.send_signal(getattr(signal, name))
                try:
                    ended = stopped.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    stopped.kill()
                    self.fail(f"{name} while waiting for the claim did not end the review")
                release.set()
                thread.join(20)
                self.assertEqual((stopped.returncode, ended[0].strip(), ended[1].strip()),
                                 (128 + getattr(signal, name), "", ""), name)
                self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1), name)
                self.assertEqual(attempts(), [], name)
            bound.unlink()
            # Ctrl-C while it reviews ends it the same way: with the account given and nothing
            # said, not unwound from wherever it arrived.
            end_now.unlink(missing_ok=True)
            reviewing.unlink(missing_ok=True)
            outcome_is(state="reviewed", wait_for=str(end_now), started=str(reviewing))
            stopped = start()
            reviewing_is(stopped)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            stopped.send_signal(signal.SIGINT)
            ended = stopped.communicate(timeout=120)
            self.assertEqual((stopped.returncode, ended[0].strip(), ended[1].strip()), (130, "", ""))
            self.assertEqual(attempts(), [])
            self.assertFalse(bound.exists())
            # Between the claim and the step that counts the review as claimed, Ctrl-C is kept: the
            # claim is accounted for at once, so the empty run does not keep a count for good. The
            # window is a few steps wide, so the review is started under a driver that sends the
            # request from one of its own steps. The driver notes that the claim was written, so a
            # review that never took one cannot pass for one that gave it back.
            end_now.unlink(missing_ok=True)
            outcome_is(state="reviewed")
            path = f"{provider}:{git_directory}:/usr/bin:/bin"
            def under_a_driver(body, timeout=120):
                # `review.py` as the runner starts it, after the code in `body` ran in its place.
                driver = Path(tmp, "ctrl-c.py")
                driver.write_text(
                    "import importlib.util, os, signal, sys\n"
                    "from pathlib import Path\n"
                    "run = Path(sys.argv[1])\n"
                    "sys.path.insert(0, str(run))\n"
                    "import review_output\n"
                    + body +
                    "spec = importlib.util.spec_from_file_location('review', run / 'review.py')\n"
                    "sys.argv = [str(run / 'review.py'), *sys.argv[2:]]\n"
                    "review = importlib.util.module_from_spec(spec)\n"
                    "spec.loader.exec_module(review)\n")
                return subprocess.run([sys.executable, str(driver), str(run), "0", "regular", str(repo), *started],
                                      cwd=tmp, env={"PATH": path, "HOME": tmp}, capture_output=True, text=True,
                                      timeout=timeout)
            def wrapped(name, asked):
                # The `review_output` step `name` is wrapped so that it asks for the request itself,
                # and gives it time to be answered before the wrapper goes on.
                return f"original = review_output.{name}\n" + asked + f"review_output.{name} = asked\n"
            interrupted = under_a_driver(wrapped("bind_reviewer",
                                         "def asked(root, reviewer, limit):\n"
                                         "    original(root, reviewer, limit)\n"
                                         "    Path(os.environ['HOME'], 'claim-taken').touch()\n"
                                         "    os.kill(os.getpid(), signal.SIGINT)\n"
                                         "    for _ in range(1000):\n"
                                         "        pass\n"))
            self.assertTrue(Path(tmp, "claim-taken").exists())
            Path(tmp, "claim-taken").unlink()
            self.assertEqual((interrupted.returncode, interrupted.stdout, interrupted.stderr), (130, "", ""))
            self.assertEqual(attempts(), [])
            self.assertFalse(bound.exists())
            # One that comes before the review sets out to claim, as its setup runs, ends the review
            # at once too, wherever in the call stack it is answered: nothing of the review's is
            # written or tied.
            early = under_a_driver(wrapped("review_setup",
                                  "def asked(*arguments):\n"
                                  "    os.kill(os.getpid(), signal.SIGTERM)\n"
                                  "    for _ in range(1000):\n"
                                  "        pass\n"
                                  "    return original(*arguments)\n"))
            self.assertEqual((early.returncode, early.stdout, early.stderr), (143, "", ""))
            self.assertEqual(attempts(), [])
            self.assertFalse(bound.exists())
            # A request that comes after the review sets out to claim and before it waits for the
            # lock is answered the same way, and is not carried into the wait: with the claim held
            # by another, the review ends without waiting for it, and the tie is not touched.
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            held, release = threading.Event(), threading.Event()
            def holder():
                with (run / review_output.CLAIM).open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    held.set()
                    release.wait(60)
            thread = threading.Thread(target=holder)
            thread.start()
            self.assertTrue(held.wait(20))
            try:
                stopped = under_a_driver(wrapped("bind_reviewer",
                                      "def asked(root, reviewer, limit):\n"
                                      "    os.kill(os.getpid(), signal.SIGINT)\n"
                                      "    for _ in range(1000):\n"
                                      "        pass\n"
                                      "    return original(root, reviewer, limit)\n"), timeout=20)
            finally:
                release.set()
            thread.join(20)
            self.assertEqual((stopped.returncode, stopped.stdout, stopped.stderr), (130, "", ""))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1))
            self.assertEqual(attempts(), [])
            bound.unlink()
            # A request that comes as an ended review starts to give its account is dropped from
            # the first step of that. Raised into the steps before the account's own shelter is in
            # place, it would end the review with its count kept for good. Each review here had
            # published its findings, so it ends as the review it was, with its count given up.
            for name in ("SIGTERM", "SIGHUP", "SIGINT"):
                shutil.rmtree(run / "regular", ignore_errors=True)
                bound.unlink(missing_ok=True)
                ended = under_a_driver(wrapped("give_account",
                                       "def asked(*arguments):\n"
                                       f"    os.kill(os.getpid(), signal.{name})\n"
                                       "    for _ in range(1000):\n"
                                       "        pass\n"
                                       "    return original(*arguments)\n"))
                self.assertEqual((ended.returncode, ended.stdout.strip(), ended.stderr.strip()),
                                 (0, f"{key} regular: reviewed, 1 findings", ""), name)
                self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None), name)
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            # From the end of its steps to the end of the review, a request is dropped wherever in
            # the call stack it finds the review: the review ends as the review it was, and its
            # account is given first. Where that is safe is read from the call stack itself, so a
            # request answered between any two steps of the script, before the cleanup's first line
            # has run, is safe too. The requests are made from the line event of the first line the
            # cleanup runs, wherever in it that is: by the handler itself, as the interpreter calls
            # it between two steps, and by a real signal, which the interpreter answers at its next
            # point.
            def asked_as_the_cleanup_is_entered(ask):
                return (
                    "lines = (run / 'review.py').read_text().splitlines()\n"
                    "cleanup = next(n for n, text in enumerate(lines, 1) if text.strip() == 'finally:')\n"
                    "answered = []\n"
                    "def trace(frame, event, argument):\n"
                    "    if frame.f_code.co_filename == str(run / 'review.py') and event == 'line' and frame.f_lineno > cleanup "
                    "and not answered:\n"
                    "        answered.append(1)\n"
                    + ask +
                    "    return trace\n"
                    "sys.settrace(trace)\n")
            by_the_handler = asked_as_the_cleanup_is_entered("        review.terminate(signal.SIGINT, frame)\n")
            by_a_signal = asked_as_the_cleanup_is_entered("        os.kill(os.getpid(), signal.SIGINT)\n")
            for driver in (by_the_handler, by_a_signal):
                shutil.rmtree(run / "regular", ignore_errors=True)
                bound.unlink(missing_ok=True)
                ended = under_a_driver(driver)
                self.assertEqual((ended.returncode, ended.stdout, ended.stderr), (0, f"{key} regular: reviewed, 1 findings\n", ""))
                self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # One answered there and another sent while the account is given are both dropped.
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            ended = under_a_driver(by_a_signal + wrapped("give_account",
                                  "def asked(*arguments):\n"
                                  "    os.kill(os.getpid(), signal.SIGTERM)\n"
                                  "    for _ in range(1000):\n"
                                  "        pass\n"
                                  "    return original(*arguments)\n"))
            self.assertEqual((ended.returncode, ended.stdout, ended.stderr), (0, f"{key} regular: reviewed, 1 findings\n", ""))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # Two answered at that line are both dropped, and the account is given once.
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            Path(tmp, "accounts").unlink(missing_ok=True)
            counted = (
                "original = review_output.give_account\n"
                "def counted(*arguments):\n"
                "    Path(os.environ['HOME'], 'accounts').open('a').write('given\\n')\n"
                "    return original(*arguments)\n"
                "review_output.give_account = counted\n")
            ended = under_a_driver(counted + asked_as_the_cleanup_is_entered(
                "        review.terminate(signal.SIGINT, frame)\n"
                "        review.terminate(signal.SIGTERM, frame)\n"))
            self.assertEqual((ended.returncode, ended.stdout, ended.stderr), (0, f"{key} regular: reviewed, 1 findings\n", ""))
            self.assertEqual(Path(tmp, "accounts").read_text(), "given\n")
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # A review ending behind another that holds the claim lock waits for a time set for the
            # test and then ends with one sentence, which says its count is kept and how the run is
            # repaired. A request sent meanwhile cannot end the wait, so the wait ends by itself: it
            # did not have to be killed, which would have kept the count without a word.
            def behind_a_holder_that_holds_for(seconds, asked):
                # The review's account is asked for once another thread of its own process holds
                # the claim lock, for `seconds`.
                return (
                    "import fcntl, threading, time\n"
                    "original = review_output.give_account\n"
                    "held = threading.Event()\n"
                    "def holder():\n"
                    "    with (run / review_output.CLAIM).open('a') as lock:\n"
                    "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
                    "        held.set()\n"
                    f"        time.sleep({seconds})\n"
                    "def asked_for(*arguments):\n"
                    "    threading.Thread(target=holder, daemon=True).start()\n"
                    "    held.wait(20)\n" + asked +
                    "    return original(*arguments)\n"
                    "review_output.give_account = asked_for\n")
            stalled = behind_a_holder_that_holds_for(30, "    os.kill(os.getpid(), signal.SIGTERM)\n")
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            started_at = time.monotonic()
            ended = under_a_driver("review_output.CLAIM_WAIT = 2.0\n" + stalled, timeout=30)
            self.assertLess(time.monotonic() - started_at, 25)
            self.assertEqual((ended.returncode, ended.stdout, ended.stderr.strip()),
                             (1, "", "another review has held this run's claim lock for 2 seconds without letting it go, so this "
                              "review ends with its count kept. Once no Claude Code claude-sonnet-5-5 review is running in the "
                              "run, remove reviewer-bound.json by hand."))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            # A holder that lets go before then is waited for, and the review ends as the review it was.
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            ended = under_a_driver(behind_a_holder_that_holds_for(0.5, ""))
            self.assertEqual((ended.returncode, ended.stdout, ended.stderr), (0, f"{key} regular: reviewed, 1 findings\n", ""))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # A review refused at its claim, while another of its reviewer's reviews is running, has
            # no account to give. A request kept while its claim was being taken is not answered over
            # the refusal: the review ends with the refusal said, and leaves the running review's count
            # alone.
            for driver in (by_the_handler, by_a_signal):
                (run / "reviewer.json").write_text(json.dumps(sonnet))
                bound.write_text(json.dumps(dict(sonnet, running=1)))
                login = (provider / "claude").read_text()
                (provider / "claude").write_text(
                    "#!/bin/sh\necho '{\"loggedIn\": true, \"authMethod\": \"claude.ai\"}'\n"
                    "if [ -e \"$HOME/switch\" ]; then rm \"$HOME/switch\"; "
                    "printf '%s' '{\"provider\": \"claude\", \"model\": \"claude-opus-4-5\"}' > \"$HOME/run/reviewer.json\"; fi\n")
                Path(tmp, "switch").write_text("")
                refused = under_a_driver(driver)
                (provider / "claude").write_text(login)
                self.assertFalse(Path(tmp, "switch").exists())
                self.assertEqual((refused.returncode, refused.stdout, refused.stderr),
                                 (1, "", "reviewer.json changed while this review was starting, so its reviews would not all come "
                                  "from one reviewer. Start the review again.\n"),
                                 "by a signal" if driver is by_a_signal else "by the handler")
                self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1))
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            shutil.rmtree(run / "regular", ignore_errors=True)
            bound.unlink(missing_ok=True)
            # Two reviews of one reviewer start in an empty run and one fails: the tie stays while the
            # other is still reviewing, so another reviewer cannot take the run from it in that time.
            let_go, reading = Path(tmp, "let-go"), Path(tmp, "reading")
            outcome_is(state="reviewed", wait_for=str(let_go), started=str(reading))
            slow = start()
            # The slow review has tied the run and read what it reports; it now waits for let_go.
            deadline = time.monotonic() + 60
            while not reading.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(reading.exists(), slow.communicate(timeout=120)[1] if slow.poll() is not None else "not started")
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            outcome_is(state="error", error="model not found")
            failed = review()
            self.assertEqual(failed.returncode, 2)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1, limit=None))
            (run / "reviewer.json").write_text(json.dumps(opus))
            refused = review()
            self.assertEqual((refused.returncode, refused.stderr.strip()),
                             (1, "this run is tied to Claude Code claude-sonnet-5-5, and its reviewer is now Claude Code "
                                 "claude-opus-4-5. Prepare a new run directory for another reviewer."))
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            let_go.touch()
            out, err = slow.communicate(timeout=120)
            self.assertEqual((slow.returncode, out.strip()), (0, f"{key} regular: reviewed, 1 findings"), err)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            self.assertEqual(len(attempts()), 2)
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            outcome_is(state="reviewed")
            # Reviewed with the configured model on the case's revisions, under the login the CLI reported.
            done = review(True, repo, *started)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"), done.stderr)
            state = repo.parent / "state-regular"
            receipt = json.loads(next(path.read_text() for path in attempts() if json.loads(path.read_text())["state"] == "reviewed"))
            # What the reviewer was asked: the checkout, the case's revisions, the tier and the configured model.
            self.assertEqual(receipt["argv"], ["--repo", str(repo), "--base", revisions[0], "--head", revisions[1],
                                               "--tier", "regular", "--model", "claude-sonnet-5-5", "--cache-dir", str(state / "cache")])
            self.assertEqual((receipt["case"], receipt["settings"]),
                             ({"title": "A pull request", "description": "Its description"},
                              {"REVIEW_PROVIDER": "claude", "REVIEW_AUTH_MODE": "login", "REVIEW_MODEL": "claude-sonnet-5-5"}))
            self.assertEqual({name: receipt["benchmark"][name] for name in
                              ("provider", "model", "authentication", "requested_tier", "assay_commit")},
                             {"provider": "Claude Code", "model": "claude-sonnet-5-5", "authentication": "Claude Code login (claude.ai)",
                              "requested_tier": "regular", "assay_commit": "c" * 40})
            candidate = json.loads((run / "regular" / "findings" / (key + ".json")).read_text())
            self.assertEqual((candidate["agent"], candidate["findings"][0]["producer"]),
                             ("assay-regular-claude-sonnet-5-5", "assay-regular-claude-sonnet-5-5"))
            self.assertEqual(tied_reviewer(run), sonnet)
            # reviewer.json changed once the run is tied: refused before the reviewer runs again.
            (run / "reviewer.json").write_text(json.dumps({"provider": "claude", "model": "claude-opus-4-5"}))
            refused = review()
            self.assertEqual(refused.returncode, 1)
            self.assertIn("this run is tied to Claude Code claude-sonnet-5-5", refused.stderr)
            self.assertEqual(len(attempts()), 3)
            # A run that has published a review keeps its tie when a later review ends without one.
            outcome_is(state="error", error="model not found")
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            failed = review()
            self.assertEqual(failed.returncode, 2)
            self.assertEqual(len(attempts()), 4)
            self.assertEqual(tied_reviewer(run), sonnet)
            outcome_is(state="reviewed")
            # An empty run again, for the reviews that follow.
            shutil.rmtree(run / "regular")
            bound.unlink()
            # A run that froze a prompt limit before its first review. Started as its runner starts a
            # review, with the limit after the reviewer, the review runs at the mid tier within it: its
            # tier's budget is a multiple of that limit, its receipt names the limit, and its
            # publication is read with the reviews of the run. The first review ties the run to the
            # limit, as it does to the reviewer.
            (run / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            mid = subprocess.run([sys.executable, str(run / "review.py"), "0", "mid", str(repo), *started, "40000"], cwd=tmp,
                                 env={"PATH": f"{provider}:{git_directory}:/usr/bin:/bin", "HOME": tmp},
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual((mid.returncode, mid.stdout.strip()), (0, f"{key} mid: reviewed, 1 findings"), mid.stderr)
            receipt = json.loads(next(path.read_text() for path in (run / "mid" / "attempts").glob("*/*.json")
                                      if json.loads(path.read_text())["state"] == "reviewed"))
            self.assertEqual(receipt["argv"][-8:],
                             ["--tier", "mid", "--model", "claude-sonnet-5-5", "--cache-dir", str(repo.parent / "state-mid" / "cache"),
                              "--max-input-tokens", "40000"])
            self.assertEqual((receipt["benchmark"]["requested_tier"], receipt["benchmark"]["prompt_limit"]), ("mid", 40000))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=40000))
            candidate = json.loads((run / "mid" / "findings" / (key + ".json")).read_text())
            self.assertEqual((candidate["agent"], candidate["findings"][0]["producer"]),
                             ("assay-mid-claude-sonnet-5-5", "assay-mid-claude-sonnet-5-5"))
            # A review started by hand, with a case, a tier and a checkout only, runs within the limit
            # the run froze. The same one given on the command line changes nothing.
            for chosen in ((), started, (*started, "40000")):
                with self.subTest(chosen=chosen):
                    before = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
                    by_hand = subprocess.run([sys.executable, str(run / "review.py"), "0", "mid", str(repo), *chosen], cwd=tmp,
                                             env={"PATH": f"{provider}:{git_directory}:/usr/bin:/bin", "HOME": tmp},
                                             capture_output=True, text=True, timeout=120)
                    self.assertEqual((by_hand.returncode, by_hand.stdout.strip()), (0, f"{key} mid: reviewed, 1 findings"),
                                     by_hand.stderr)
                    written = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
                    self.assertEqual(len(written - before), 1)
                    receipt = json.loads(next(iter(written - before)).read_text())
                    self.assertEqual(receipt["argv"][-2:], ["--max-input-tokens", "40000"])
                    self.assertEqual(receipt["benchmark"]["prompt_limit"], 40000)
            # Another limit on the command line is refused before the provider is asked for its login,
            # and nothing is written.
            conflict = ("this run froze a prompt limit of 40000 tokens and the command line gives 20000, so its reviews "
                        "would not all run within one limit. Start the review without a limit, or prepare a new run "
                        "directory for another.")
            before = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
            refused = review(False, repo, *started, "20000")
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()), (1, "", conflict))
            # A limit file that is not one ends a review started by hand the same way.
            (run / review_output.LIMIT).write_text("40000")
            refused = review(False, repo)
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", "prompt-limit.json in this run is not a prompt limit. Fix it, or prepare a new run directory."))
            # A limit file that cannot be read, as a directory of its name is, the same way.
            (run / review_output.LIMIT).unlink()
            (run / review_output.LIMIT).mkdir()
            refused = review(False, repo)
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", f"prompt-limit.json in this run cannot be read ({self.unreadable(run / review_output.LIMIT)}). "
                                     "Fix it, or prepare a new run directory."))
            (run / review_output.LIMIT).rmdir()
            # A reviewer.json that cannot be read ends a review the same way.
            (run / "reviewer.json").unlink()
            (run / "reviewer.json").mkdir()
            refused = review(True, repo)
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", f"reviewer.json in this run cannot be read ({self.unreadable(run / 'reviewer.json')})"))
            (run / "reviewer.json").rmdir()
            (run / "reviewer.json").write_text(json.dumps(sonnet))
            # A limit file that appeared after the runner read none ends the review the runner
            # started, with one sentence and nothing written.
            (run / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            before = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
            refused = review(False, repo, *started, "none")
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", "this review was started as one of a run that froze no prompt limit, and the run now holds "
                                     "one of 40000 tokens, so its reviews would not all run within one limit. Restore the run "
                                     "to how it was prepared, or prepare a new run directory."))
            self.assertEqual(set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json")), before)
            # The limit file is removed while the run goes on. A review the runner started keeps the
            # limit it was given, and publishes within it.
            (run / review_output.LIMIT).unlink()
            before = set(attempts())
            kept = review(True, repo, *started, "40000")
            self.assertEqual((kept.returncode, kept.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"), kept.stderr)
            written = set(attempts())
            self.assertEqual(len(written - before), 1)
            receipt = json.loads(next(iter(written - before)).read_text())
            self.assertEqual((receipt["argv"][-2:], receipt["benchmark"]["prompt_limit"]), (["--max-input-tokens", "40000"], 40000))
            # Changed to another limit while the run goes on. A review the runner started, told that its
            # limit is the run's own as the runner read it, keeps the 40000 it was given and publishes
            # within it. One started by hand then reads the file as it stands, would run within 20000
            # tokens, and is refused by the tie before any model work.
            (run / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("20000")) + "\n")
            before = set(attempts())
            kept = review(True, repo, *started, "40000", review_output.FROZEN)
            self.assertEqual((kept.returncode, kept.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"), kept.stderr)
            written = set(attempts())
            self.assertEqual(len(written - before), 1)
            receipt = json.loads(next(iter(written - before)).read_text())
            self.assertEqual((receipt["argv"][-2:], receipt["benchmark"]["prompt_limit"]), (["--max-input-tokens", "40000"], 40000))
            changed = review(True, repo)
            self.assertEqual((changed.returncode, changed.stdout, changed.stderr.strip()),
                             (1, "", "this run is tied to a prompt limit of 40000 tokens, and this review would run within "
                                     "20000 tokens. Prepare a new run directory for another limit."))
            self.assertEqual(set(attempts()), written)
            (run / review_output.LIMIT).unlink()
            # A review started by hand then has no limit to read, and would run within the pinned
            # package's own limit, as would one the runner started where it read none. The run is tied
            # to another limit: each ends with one sentence before any model work, and writes nothing.
            another = ("this run is tied to a prompt limit of 40000 tokens, and this review would run within the limit the "
                       "pinned package reads from its own settings. Prepare a new run directory for another limit.")
            for chosen in ((), (*started, "none")):
                with self.subTest(chosen=chosen):
                    before = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
                    refused = review(True, repo, *chosen)
                    self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()), (1, "", another))
                    self.assertEqual(set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json")), before)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=40000))
            # The run is tied to another limit while a review is reviewing: it publishes nothing.
            outcome_is(state="reviewed", retie=dict(sonnet, limit=20000))
            before = set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json"))
            refused = review(True, repo, *started, "40000")
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", "this run is tied to a prompt limit of 20000 tokens, and this review would run within "
                                     "40000 tokens. Prepare a new run directory for another limit."))
            self.assertEqual(set(attempts()) | set((run / "mid" / "attempts").glob("*/*.json")), before)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=20000))
            # A run that froze no prompt limit, from its start.
            shutil.rmtree(run / "regular")
            shutil.rmtree(run / "mid")
            bound.unlink()
            outcome_is(state="reviewed")
            before = set(attempts())
            none_frozen = review(True, repo, *started, "none", review_output.FROZEN)
            self.assertEqual((none_frozen.returncode, none_frozen.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"),
                             none_frozen.stderr)
            written = set(attempts())
            self.assertEqual(len(written - before), 1)
            receipt = json.loads(next(iter(written - before)).read_text())
            self.assertNotIn("--max-input-tokens", receipt["argv"])
            self.assertIsNone(receipt["benchmark"]["prompt_limit"])
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            # A review started by hand runs within the pinned package's own limit as well.
            by_hand = review(True, repo)
            self.assertEqual((by_hand.returncode, by_hand.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"),
                             by_hand.stderr)
            # Each was configured by the package with the same limit, which each receipt names. One
            # started by hand in an environment that set the package's own limit is configured with
            # another: it has reviewed by then, and publishes nothing. It ends with one sentence, and
            # leaves the tie and every attempt as they were.
            self.assertEqual({json.loads(path.read_text())["base_input_tokens"] for path in attempts()}, {6000})
            outcome_is(state="reviewed", base_input_tokens=50000)
            before = set(attempts())
            refused = review(True, repo)
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", "this run's reviews were configured with a prompt limit of 6000 tokens, and this review "
                                     "was configured with 50000 tokens. Prepare a new run directory for another limit."))
            self.assertEqual(set(attempts()), before)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            outcome_is(state="reviewed")
            # A limit file added while the runner goes on is not adopted and ends none of its reviews:
            # the next one the runner started, told the run froze none, publishes within the package's
            # own limit as the first did. One started by hand then reads the file, would run within
            # 40000 tokens, and is refused by the tie; one told the run froze none without the runner's
            # word is refused by the file.
            (run / review_output.LIMIT).write_text(json.dumps(review_output.frozen_limit("40000")) + "\n")
            before = set(attempts())
            kept = review(True, repo, *started, "none", review_output.FROZEN)
            self.assertEqual((kept.returncode, kept.stdout.strip()), (0, f"{key} regular: reviewed, 1 findings"), kept.stderr)
            written = set(attempts())
            self.assertEqual(len(written - before), 1)
            receipt = json.loads(next(iter(written - before)).read_text())
            self.assertEqual((receipt["argv"][-6:], receipt["benchmark"]["prompt_limit"]),
                             (["--tier", "regular", "--model", "claude-sonnet-5-5", "--cache-dir", str(repo.parent / "state-regular" / "cache")], None))
            for chosen, said in (((), "this run is tied to no prompt limit, and this review would run within 40000 tokens. Prepare "
                                        "a new run directory for another limit."),
                                 ((*started, "none"), "this review was started as one of a run that froze no prompt limit, and the run "
                                                      "now holds one of 40000 tokens, so its reviews would not all run within one "
                                                      "limit. Restore the run to how it was prepared, or prepare a new run directory.")):
                with self.subTest(chosen=chosen):
                    refused = review(chosen == (), repo, *chosen)
                    self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()), (1, "", said))
            self.assertEqual(set(attempts()), written)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=None))
            (run / review_output.LIMIT).unlink()
            # A limit given beside the reviewer, as another rig's runner gives the limit its own record
            # froze, would run within 40000 tokens in a run tied to none: refused at the claim, with
            # nothing written.
            before = set(attempts())
            refused = review(True, repo, *started, "40000")
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()),
                             (1, "", "this run is tied to no prompt limit, and this review would run within 40000 tokens. "
                                     "Prepare a new run directory for another limit."))
            self.assertEqual(set(attempts()), before)
            # A run of another rig, which gives its reviews the limit its own record froze and keeps
            # no limit file: the first review ties the run to that limit, and a review started by hand
            # then, which would run within the pinned package's own limit, is refused as above.
            shutil.rmtree(run / "regular")
            bound.unlink()
            frozen_elsewhere = review(True, repo, *started, "40000")
            self.assertEqual((frozen_elsewhere.returncode, frozen_elsewhere.stdout.strip()),
                             (0, f"{key} regular: reviewed, 1 findings"), frozen_elsewhere.stderr)
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, limit=40000))
            before = set(attempts())
            refused = review(True, repo)
            self.assertEqual((refused.returncode, refused.stdout, refused.stderr.strip()), (1, "", another))
            self.assertEqual(set(attempts()), before)

    def test_the_last_review_to_end_without_a_published_one_gives_an_empty_run_s_tie_back(self):
        sonnet = {"provider": "claude", "model": "claude-sonnet-5-5"}
        opus = {"provider": "claude", "model": "claude-opus-4-5"}
        report = {"state": "reviewed", "findings": []}
        pr = {"repo": "https://github.com/octo/cat", "base": "a" * 40, "head": "b" * 40, "pr_number": 7}
        def tie():
            return json.loads(bound.read_text())
        def publish(reviewer):
            return review_output.publish_review(root, reviewer, root / "regular", "octo_cat_7-bbbbbbbb", report, pr, "agent")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bound = root / review_output.BOUND
            attempts = root / "regular" / "attempts"
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            # An empty run is claimed by the first review, and counted for each one running in it.
            review_output.bind_reviewer(root, sonnet)
            self.assertEqual(tie(), dict(sonnet, running=1))
            review_output.bind_reviewer(root, sonnet)
            self.assertEqual(tie(), dict(sonnet, running=2))
            # In a run still tied to its reviewer, a review is recorded.
            self.assertEqual(publish(sonnet), 0)
            self.assertEqual(len(list(attempts.glob("*/*.json"))), 1)
            # One whose tie was removed meanwhile takes nothing, in a run that would then be judged empty.
            bound.write_text(json.dumps(sonnet))
            bound.unlink()
            with self.assertRaises(ValueError) as refused:
                publish(sonnet)
            self.assertEqual(str(refused.exception),
                             "reviewer-bound.json was removed while this review was reviewing, so the run is no longer tied to "
                             "a reviewer. Restore it, or prepare a new run directory.")
            self.assertEqual(len(list(attempts.glob("*/*.json"))), 1)
            # One tied to another reviewer meanwhile takes nothing, and its tie is not given back.
            bound.write_text(json.dumps(dict(opus, running=2)))
            with self.assertRaises(ValueError) as refused:
                publish(sonnet)
            self.assertIn("this run is tied to Claude Code claude-opus-4-5", str(refused.exception))
            self.assertEqual(len(list(attempts.glob("*/*.json"))), 1)
            review_output.end_review(root, sonnet, False)
            self.assertEqual(tie(), dict(opus, running=2))
            review_output.end_review(root, opus, False)
            self.assertEqual(tie(), dict(opus, running=1))
            # A review that published gives up its claim and reads no receipt.
            bound.write_text(json.dumps(dict(sonnet, running=2)))
            with patch.object(review_output, "reviewers_so_far") as scan:
                review_output.end_review(root, sonnet, True)
                self.assertEqual(tie(), dict(sonnet, running=1))
                review_output.end_review(root, sonnet, True)
                scan.assert_not_called()
            # The count is in the tie only while some are.
            self.assertEqual(tie(), sonnet)
            # The last review to end without a published one in a run that has published reads that
            # once, and leaves the tie in place.
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            with patch.object(review_output, "reviewers_so_far", return_value={("Claude Code", "claude-sonnet-5-5")}) as scan:
                review_output.end_review(root, sonnet, False)
                scan.assert_called_once_with(root)
            self.assertEqual(tie(), sonnet)
            # A tie that is not a reviewer is left alone, for check_tie to name.
            bound.write_text("not json")
            review_output.end_review(root, sonnet, False)
            self.assertEqual(bound.read_text(), "not json")
            # A count that is not a count makes the tie one that is not a reviewer.
            bound.write_text(json.dumps(dict(sonnet, running="two")))
            with self.assertRaises(ValueError) as refused:
                review_output.check_tie(root, sonnet)
            self.assertEqual(str(refused.exception),
                             "reviewer-bound.json in this run is not a reviewer. Restore it, or prepare a new run directory.")
            # An empty run: a review with no claim to give up changes nothing.
            shutil.rmtree(root / "regular", ignore_errors=True)
            bound.write_text(json.dumps(sonnet))
            review_output.end_review(root, sonnet, False)
            self.assertEqual(tie(), sonnet)
            # While another of the reviewer's reviews is running (or was killed and never ended),
            # the tie stays, so a review started in that time cannot take the run from it.
            bound.write_text(json.dumps(dict(sonnet, running=2)))
            review_output.end_review(root, sonnet, False)
            self.assertEqual(tie(), dict(sonnet, running=1))
            # The last one gives the tie back, so a corrected reviewer takes the run.
            review_output.end_review(root, sonnet, False)
            self.assertFalse(bound.exists())
            (root / "reviewer.json").write_text(json.dumps(opus))
            review_output.bind_reviewer(root, opus)
            self.assertEqual(tie(), dict(opus, running=1))
            review_output.end_review(root, opus, True)
            self.assertEqual(tie(), opus)

            # A published review whose receipt cannot be read: the tie is kept, and the count given
            # up, so a later review that fails is still the last.
            shutil.rmtree(root / "regular", ignore_errors=True)
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            (root / "regular" / "findings").mkdir(parents=True)
            (root / "regular" / "findings" / "octo_cat_7-bbbbbbbb.json").write_text(json.dumps({"receipt_sha256": "0" * 64}))
            review_output.end_review(root, sonnet, False)
            self.assertEqual(tie(), sonnet)

            # A tie removed while it is read is no tie: a review ending, or claiming, or publishing
            # finds nothing to give back, to add to or to be refused by, and a publication needs one.
            (root / "reviewer.json").write_text(json.dumps(sonnet))
            shutil.rmtree(root / "regular", ignore_errors=True)
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            with patch.object(review_output, "read_tie", side_effect=FileNotFoundError):
                review_output.end_review(root, sonnet, False)
                self.assertIs(review_output.check_tie(root, sonnet), False)
                with self.assertRaises(ValueError) as refused:
                    publish(sonnet)
            self.assertTrue(str(refused.exception).startswith("reviewer-bound.json was removed while this review was reviewing"))
            self.assertEqual(json.loads(bound.read_text()), dict(sonnet, running=1))
            bound.write_text(json.dumps(opus))
            read_tie = review_output.read_tie
            reads = []
            def removed_once(path):
                reads.append(path)
                if len(reads) == 1:
                    raise FileNotFoundError(path)
                return read_tie(path)
            with patch.object(review_output, "read_tie", removed_once):
                review_output.bind_reviewer(root, sonnet)
            self.assertEqual(len(reads), 1)
            self.assertIsNot(review_output.check_tie(root, sonnet), False)
            self.assertEqual(tie(), dict(sonnet, running=1))
            # One removed as the last count is given up is already given back.
            with patch.object(Path, "unlink", side_effect=FileNotFoundError):
                review_output.end_review(root, sonnet, False)
            self.assertTrue(bound.exists())
            # The account is given with termination requests ignored, and the handler found in
            # place returns afterwards.
            end_review = review_output.end_review
            # Each request a review answers, Ctrl-C's among them, is ignored while its account is
            # written; the handler found in place, which would end it wherever the request found
            # it, returns afterwards.
            requests = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
            for number in requests:
                seen = []
                bound.write_text(json.dumps(dict(sonnet, running=1)))
                def asked(asked_for, frame):
                    raise SystemExit(128 + asked_for)
                def requested(*arguments):
                    # A request that arrives while the account is written.
                    os.kill(os.getpid(), number)
                    seen.append(signal.getsignal(number))
                    return end_review(root, sonnet, False)
                previous = signal.signal(number, asked)
                try:
                    with patch.object(review_output, "end_review", requested):
                        review_output.give_account(root, sonnet, False)
                    restored = signal.getsignal(number) is asked
                finally:
                    signal.signal(number, previous)
                self.assertEqual((seen, restored), ([signal.SIG_IGN], True), number)
                self.assertFalse(bound.exists(), number)
            # The runner reads a tie without the lock. One given back between the check and the read
            # is no tie: a run that holds nothing passes, and one written by another reviewer is refused.
            shutil.rmtree(root / "regular", ignore_errors=True)
            bound.write_text(json.dumps(sonnet))
            def given_back(path):
                path.unlink()
                raise FileNotFoundError(path)
            with patch.object(review_output, "read_tie", given_back):
                review_output.check_run(root, sonnet)
                self.published(root)
                with self.assertRaises(ValueError) as refused:
                    review_output.check_run(root, sonnet)
            self.assertTrue(str(refused.exception).startswith("this run's reviews were written by Codex CLI gpt-6.2-sol"))

            # Both hold the claim lock while they work: neither gets past a claim another review holds.
            def under_a_claim_held_elsewhere(call, expected):
                held, let_go, finished = threading.Event(), threading.Event(), []
                def claim():
                    with (root / review_output.CLAIM).open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        held.set()
                        let_go.wait(20)
                holder = threading.Thread(target=claim)
                holder.start()
                self.assertTrue(held.wait(20))
                worker = threading.Thread(target=lambda: finished.append(call()))
                worker.start()
                time.sleep(0.5)
                self.assertEqual(finished, [])
                let_go.set()
                holder.join(20)
                worker.join(20)
                self.assertEqual(finished, [expected])
            shutil.rmtree(root / "regular", ignore_errors=True)
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            under_a_claim_held_elsewhere(lambda: review_output.end_review(root, sonnet, False), None)
            self.assertFalse(bound.exists())
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            under_a_claim_held_elsewhere(lambda: publish(sonnet), 0)
            self.assertEqual(tie(), dict(sonnet, running=1))
            # An account that waits no longer than a set time for the claim lock is not given while
            # another review holds the lock past that time, and the count stays. One that lets go in
            # time is waited for, and the account is given.
            def held_for(seconds):
                held = threading.Event()
                def claim():
                    with (root / review_output.CLAIM).open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        held.set()
                        time.sleep(seconds)
                holder = threading.Thread(target=claim)
                holder.start()
                self.assertTrue(held.wait(20))
                return holder
            holder = held_for(1.0)
            started_at = time.monotonic()
            with patch.object(review_output, "CLAIM_WAIT", 0.2):
                self.assertIs(review_output.give_account(root, sonnet, False), False)
            self.assertLess(time.monotonic() - started_at, 0.9)
            self.assertEqual(tie(), dict(sonnet, running=1))
            holder.join(20)
            self.assertIs(review_output.give_account(root, sonnet, False), True)
            self.assertEqual(tie(), sonnet)
            bound.write_text(json.dumps(dict(sonnet, running=1)))
            holder = held_for(0.3)
            started_at = time.monotonic()
            with patch.object(review_output, "CLAIM_WAIT", 5.0):
                self.assertIs(review_output.give_account(root, sonnet, False), True)
            self.assertGreaterEqual(time.monotonic() - started_at, 0.25)
            holder.join(20)
            self.assertEqual(tie(), sonnet)

    def test_the_review_names_the_configured_provider_and_model(self):
        case = {"base": "a" * 40, "head": "b" * 40}
        settings, args = review_output.review_arguments({"provider": "claude", "model": "claude-sonnet-5-5"}, "regular",
                                                        Path("/run/state-regular"), Path("/tmp/repo"), case)
        self.assertEqual(settings, {"REVIEW_PROVIDER": "claude", "REVIEW_AUTH_MODE": "login",
                                    "REVIEW_MODEL": "claude-sonnet-5-5", "REVIEW_STATE_DIR": "/run/state-regular"})
        self.assertEqual(args, ["cursor-review", "--repo", "/tmp/repo", "--base", "a" * 40, "--head", "b" * 40,
                                "--tier", "regular", "--model", "claude-sonnet-5-5",
                                "--cache-dir", "/run/state-regular/cache"])
        # A run that froze a limit has the review pass it to the pinned package, in place of the one
        # that package would read from its settings; each tier keeps its own state directory.
        for tier in ("mid", "max"):
            with self.subTest(tier=tier):
                _, limited = review_output.review_arguments({"provider": "claude", "model": "claude-sonnet-5-5"}, tier,
                                                            Path(f"/run/state-{tier}"), Path("/tmp/repo"), case, 40000)
                self.assertEqual(limited, ["cursor-review", "--repo", "/tmp/repo", "--base", "a" * 40, "--head", "b" * 40,
                                           "--tier", tier, "--model", "claude-sonnet-5-5", "--cache-dir", f"/run/state-{tier}/cache",
                                           "--max-input-tokens", "40000"])

