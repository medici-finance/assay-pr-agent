"""k8s/laya/calibrate.sh, run under sh with a stub kubectl that logs its arguments.

CI streams k8s/ next to the tests, so the script is there; the tests need only sh.
"""
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "k8s" / "laya" / "calibrate.sh"

# STUB_FAIL fails any call containing it. STUB_JOB is an earlier laya-calibrate-now (absent,
# running, complete, failed); STUB_ACTIVE the CronJob's active jobs; STUB_EXPORT what the exporter
# prints; STUB_CM whether the laya-calibration ConfigMap exists; STUB_FILE what
# /data/calibration.json holds. (Prefixed: the script's own variables would shadow plain names.)
STUB = r"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in *"$STUB_FAIL"*) exit 1;; esac
case "$*" in
  *"cursor-review-laya-examples"*) printf '%s' "$STUB_EXPORT";;
  *"cat /data/calibration.json"*) printf '%s' "${STUB_FILE%"$STUB_CUT"}";;
  *"wc -c < /data/calibration.json"*) printf '%s' "$STUB_FILE" | wc -c;;
  *"get cronjob laya-calibrate"*) echo "$STUB_ACTIVE";;
  *"get job laya-calibrate-now --ignore-not-found -o name"*) [ "$STUB_JOB" = absent ] || echo job.batch/laya-calibrate-now;;
  *"get job laya-calibrate-now"*)
    case "$STUB_JOB" in complete) echo Complete;; failed) echo Failed;; esac;;
  *"get configmap laya-calibration --ignore-not-found -o name"*) [ "$STUB_CM" = absent ] || echo configmap/laya-calibration;;
  *"--dry-run=client -o json"*) echo '{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"laya-calibration"},"data":{}}';;
esac
exit 0
"""


class CalibrateScriptTests(unittest.TestCase):
    def run_script(self, *args, code=0, fail="no-such-call", job="absent", active="", export='{"text": "t"}\n',
                   cm="present", file='{"format": "laya-service-calibration/v1"}', files=(), cut="", env=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            stub = tmp / "bin" / "kubectl"
            stub.parent.mkdir()
            stub.write_text(STUB)
            stub.chmod(0o755)
            for name, text in files:
                (tmp / name).write_text(text)
            done = subprocess.run(
                ["sh", str(SCRIPT), *args], cwd=tmp, capture_output=True, text=True, timeout=30,
                env={**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                     "STUB_FAIL": fail, "STUB_JOB": job, "STUB_ACTIVE": active, "STUB_EXPORT": export, "STUB_CM": cm, "STUB_FILE": file,
                     "STUB_CUT": cut, **(env or {})})
            self.assertEqual(done.returncode, code, done.stderr)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            left = {p.name: (p.read_text(), stat.S_IMODE(p.stat().st_mode)) for p in tmp.iterdir() if p.is_file()
                    and p.name != "calls"}
            return calls, done, left

    @staticmethod
    def index(calls, part, start=0):
        return next(i for i, c in enumerate(calls) if i >= start and part in c)

    @staticmethod
    def helper(calls):
        (run,) = [c for c in calls if " run laya-calibration-files-" in f" {c}"]
        return run.split(" run ", 1)[1].split()[0]

    def test_start_copies_the_examples_then_starts_the_fit(self):
        calls, _, left = self.run_script("start")
        helper = self.helper(calls)
        copy = self.index(calls, f"exec -i {helper}")
        self.assertLess(self.index(calls, "apply -f"), self.index(calls, "cursor-review-laya-examples"))
        self.assertLess(self.index(calls, "cursor-review-laya-examples"), copy)
        # The helper lets go of the ReadWriteOnce volume before the job mounts it.
        self.assertLess(copy, self.index(calls, f"delete pod {helper}"))
        self.assertLess(self.index(calls, f"delete pod {helper}"), self.index(calls, "create job"))
        self.assertIn("create job laya-calibrate-now --from=cronjob/laya-calibrate", calls[self.index(calls, "create job")])
        self.assertEqual(left["examples.jsonl"], ('{"text": "t"}\n', 0o600))

    def test_each_run_has_its_own_helper_and_deletes_only_that_one(self):
        first, _, _ = self.run_script("start")
        second, _, _ = self.run_script("start")
        self.assertNotEqual(self.helper(first), self.helper(second))
        for calls in (first, second):
            deleted = {c.split("delete pod ", 1)[1].split()[0] for c in calls if "delete pod " in c}
            self.assertEqual(deleted, {self.helper(calls)})

    def test_a_running_earlier_or_scheduled_run_stops_start_before_anything_changes(self):
        for kwargs in ({"job": "running"}, {"active": "laya-calibrate-29012345"}):
            calls, done, _ = self.run_script("start", code=1, **kwargs)
            self.assertFalse([c for c in calls if "cursor-review-laya-examples" in c or "create job" in c
                              or "delete job" in c], kwargs)
            self.assertIn("wait for it", done.stderr)

    def test_a_finished_earlier_job_is_removed_only_once_the_new_examples_are_in_place(self):
        for job in ("complete", "failed"):
            calls, _, _ = self.run_script("start", job=job)
            self.assertLess(self.index(calls, "exec -i laya-calibration-files-"),
                            self.index(calls, "delete job laya-calibrate-now --cascade=foreground --wait"), job)
            self.assertLess(self.index(calls, "delete job laya-calibrate-now"), self.index(calls, "create job"), job)
        # A start that fails before then leaves the earlier job, and its result, fetchable.
        for step in ("run laya-calibration-files-", "wait --for=condition=Ready", "exec -i laya-calibration-files-"):
            calls, _, _ = self.run_script("start", code=1, job="complete", fail=step)
            self.assertFalse([c for c in calls if "delete job" in c], step)

    def test_any_failed_step_starts_no_fit_and_removes_its_helper(self):
        for step in ("apply -f", "get job laya-calibrate-now --ignore-not-found", "get cronjob",
                     "cursor-review-laya-examples", "run laya-calibration-files-", "wait --for=condition=Ready",
                     "exec -i laya-calibration-files-"):
            calls, _, left = self.run_script("start", code=1, fail=step)
            self.assertTrue([c for c in calls if step in c], step)  # reached, and failed
            self.assertFalse([c for c in calls if "create job" in c], step)
            self.assertNotIn("examples.jsonl", left, step)  # no half-written export left as the real one
            if [c for c in calls if " run laya-calibration-files-" in f" {c}"]:
                helper = self.helper(calls)
                self.assertIn(f"delete pod {helper} --ignore-not-found", calls[-1], step)

    def test_an_empty_export_replaces_nothing(self):
        calls, _, _ = self.run_script("start", code=1, export="")
        self.assertFalse([c for c in calls if " run " in f" {c}" or "create job" in c])

    def test_fetch_needs_a_completed_job_and_writes_a_private_file(self):
        for job in ("absent", "running", "failed"):
            calls, _, left = self.run_script("fetch", code=1, job=job)
            self.assertNotIn("calibration.json", left, job)
            self.assertFalse([c for c in calls if " run " in f" {c}"], job)
        calls, _, left = self.run_script("fetch", job="complete")
        self.assertEqual(left["calibration.json"], ('{"format": "laya-service-calibration/v1"}', 0o600))
        helper = self.helper(calls)
        self.assertIn(f"delete pod {helper}", calls[-1])
        _, _, left = self.run_script("fetch", code=1, job="complete", file="")
        self.assertNotIn("calibration.json", left)

    def test_install_patches_the_data_key_and_keeps_the_configmaps_metadata(self):
        cal = [("calibration.json", "{}")]
        calls, _, _ = self.run_script("install", files=cal)
        self.assertTrue([c for c in calls if "patch configmap laya-calibration --type merge" in c])
        self.assertFalse([c for c in calls if "replace" in c or "delete configmap" in c or "apply" in c])
        self.assertIn("rollout restart deploy/laya", calls[-1])
        # The first install creates it.
        calls, _, _ = self.run_script("install", files=cal, cm="absent")
        self.assertTrue([c for c in calls if c.startswith("-n pr-agent create -f")])
        self.assertFalse([c for c in calls if "patch" in c])
        self.assertIn("rollout restart deploy/laya", calls[-1])

    def test_install_without_a_file_or_with_a_failed_write_restarts_nothing(self):
        calls, _, _ = self.run_script("install", code=1)
        self.assertEqual(calls, [])
        for step in ("--dry-run=client", "get configmap", "patch configmap"):
            calls, _, _ = self.run_script("install", code=1, fail=step, files=[("calibration.json", "{}")])
            self.assertFalse([c for c in calls if "rollout restart" in c], step)

    def test_a_scheduled_run_is_checked_before_an_earlier_job_is_deleted(self):
        # An unread earlier report is not lost to a start that then refuses.
        calls, _, _ = self.run_script("start", code=1, job="complete", active="laya-calibrate-29012345")
        self.assertFalse([c for c in calls if "delete job" in c])

    def test_fetch_refuses_while_a_scheduled_run_may_be_writing_the_result(self):
        calls, _, left = self.run_script("fetch", code=1, job="complete", active="laya-calibrate-29012345")
        self.assertNotIn("calibration.json", left)
        self.assertFalse([c for c in calls if " run " in f" {c}"])

    def test_a_failed_size_lookup_stops_fetch_at_once(self):
        calls, _, left = self.run_script("fetch", code=1, job="complete", fail="wc -c < /data/calibration.json")
        self.assertNotIn("calibration.json", left)
        self.assertFalse([c for c in calls if "cat /data/calibration.json" in c])

    def test_a_cut_fetch_is_not_saved(self):
        _, done, left = self.run_script("fetch", code=1, job="complete", cut="}")
        self.assertNotIn("calibration.json", left)

    def test_a_hangup_also_removes_the_helper(self):
        self.assertRegex(SCRIPT.read_text(), r"trap 'exit 1[0-9]{2}' (HUP INT TERM|INT TERM HUP)")

    def test_cdpath_does_not_break_finding_the_manifest(self):
        # Called by a relative path while CDPATH names another directory holding k8s/laya, cd
        # would go there, and print it into the captured path.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as elsewhere:
            tmp, elsewhere = Path(tmp), Path(elsewhere)
            (tmp / "k8s" / "laya").mkdir(parents=True)
            (elsewhere / "k8s" / "laya").mkdir(parents=True)
            (tmp / "k8s" / "laya" / "calibrate.sh").write_text(SCRIPT.read_text())
            (tmp / "bin").mkdir()
            (tmp / "bin" / "kubectl").write_text(STUB)
            (tmp / "bin" / "kubectl").chmod(0o755)
            subprocess.run(["sh", "k8s/laya/calibrate.sh", "start"], cwd=tmp, capture_output=True, timeout=30,
                           env={**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                                "CDPATH": str(elsewhere), "STUB_FAIL": "no-such-call", "STUB_JOB": "absent",
                                "STUB_ACTIVE": "", "STUB_EXPORT": "x", "STUB_CM": "present", "STUB_FILE": "x",
                                "STUB_CUT": ""})
            (apply,) = [c for c in (tmp / "calls").read_text().splitlines() if " apply -f " in c]
        self.assertEqual(apply, f"-n pr-agent apply -f {tmp.resolve()}/k8s/laya/calibration-job.yaml")

    def test_unknown_or_missing_action_is_refused(self):
        for args in ((), ("explode",)):
            calls, done, _ = self.run_script(*args, code=2)
            self.assertEqual(calls, [])
            self.assertIn("usage", done.stderr)

    def test_the_readme_points_at_the_script(self):
        readme = (SCRIPT.parent.parent.parent / "laya-service" / "README.md")
        if not readme.is_file():
            self.skipTest("laya-service/ is not next to the tests")
        text = readme.read_text()
        for action in ("start", "fetch", "install"):
            # Run from a directory of the operator's own, not the working tree it would write into.
            self.assertIn(f'"$REPO"/k8s/laya/calibrate.sh {action}', text)
        self.assertNotIn("laya-calibration-files --restart", text)


if __name__ == "__main__":
    unittest.main()
