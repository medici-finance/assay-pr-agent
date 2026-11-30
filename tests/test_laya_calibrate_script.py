"""k8s/laya/calibrate.sh, run under sh with a stub kubectl that logs its arguments.

CI streams k8s/ next to the tests, so the script is there; the tests need only sh.
"""
import os
import shutil
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "k8s" / "laya" / "calibrate.sh"

# STUB_FAIL fails any call containing it. STUB_RUNNING is what the lookup of unfinished calibration
# pods prints; STUB_STATE the true conditions of the job fetch asks about; STUB_EXPORT what the
# exporter prints; STUB_CM whether the laya-calibration ConfigMap exists; STUB_FILE what
# /data/calibration.json holds, STUB_CUT a suffix the copy of it loses. (Prefixed: the script's
# own variables would shadow plain names.)
STUB = r"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in *"$STUB_FAIL"*) exit 1;; esac
case "$*" in
  *"cursor-review-laya-examples"*) printf '%s' "$STUB_EXPORT";;
  *"cat /data/calibration.json"*) printf '%s' "${STUB_FILE%"$STUB_CUT"}";;
  *"wc -c < /data/calibration.json"*) printf '%s' "$STUB_FILE" | wc -c;;
  *"get jobs -l app.kubernetes.io/name=laya-calibrate"*)
    # Unfinished jobs: STUB_RUNNING at once, or STUB_RUNNING_LATE from the second look on.
    if [ -e "$CALLS.looked" ]; then printf '%s' "${STUB_RUNNING_LATE:-$STUB_RUNNING}"; else touch "$CALLS.looked"; printf '%s' "$STUB_RUNNING"; fi;;
  *"get job "*"--ignore-not-found -o name"*) [ "$STUB_GONE" = 1 ] || echo job.batch/x;;
  *"get job "*"startTime"*) printf '%s %s' "$STUB_STARTED" "$STUB_COMPLETED";;
  *"date -u -r /data/calibration.json"*) [ "$STUB_INSIDE" = 1 ] || exit 1;;
  *"get pods -l app.kubernetes.io/name=laya-calibrate"*) printf '%s' "$STUB_PODS";;
  *"get job "*) printf '%s' "$STUB_STATE";;
  *"get configmap laya-calibration --ignore-not-found -o name"*) [ "$STUB_CM" = absent ] || echo configmap/laya-calibration;;
  *"--dry-run=client -o json"*) echo '{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"laya-calibration"},"data":{}}';;
esac
exit 0
"""


class CalibrateScriptTests(unittest.TestCase):
    def run_script(self, *args, code=0, fail="no-such-call", running="", state="Complete", export='{"text": "t"}\n',
                   cm="present", file='{"format": "laya-service-calibration/v1"}', files=(), cut="", env=None,
                   running_late=None, gone="", inside="1", pods="", started="2026-12-01T10:00:00Z"):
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
                env={**{k: v for k, v in os.environ.items() if k != "LAYA_NAMESPACE"}, "PATH": f"{stub.parent}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                     "STUB_FAIL": fail, "STUB_RUNNING": running, "STUB_STATE": state, "STUB_EXPORT": export, "STUB_CM": cm,
                     "STUB_FILE": file, "STUB_GONE": gone, "STUB_INSIDE": inside,
                     "STUB_PODS": pods, "STUB_STARTED": started, "STUB_COMPLETED": "2026-12-01T11:00:00Z",
                     **({"STUB_RUNNING_LATE": running_late} if running_late is not None else {}),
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

    @staticmethod
    def job(calls):
        (create,) = [c for c in calls if " create job " in f" {c}"]
        return create.split(" create job ", 1)[1].split()[0]

    MINE = [("calibration-job", "laya-calibrate-1-1\n")]
    FETCHED = MINE + [("calibration.json", "{}"), ("calibration.json.job", "laya-calibrate-1-1\n")]

    def test_start_copies_the_examples_then_starts_a_fit_of_its_own(self):
        calls, _, left = self.run_script("start")
        helper = self.helper(calls)
        copy = self.index(calls, f"exec -i {helper}")
        self.assertLess(self.index(calls, "apply -f"), self.index(calls, "cursor-review-laya-examples"))
        self.assertLess(self.index(calls, "cursor-review-laya-examples"), copy)
        # The helper lets go of the ReadWriteOnce volume before the job mounts it.
        self.assertLess(copy, self.index(calls, f"delete pod {helper}"))
        self.assertLess(self.index(calls, f"delete pod {helper}"), self.index(calls, "create job"))
        job = self.job(calls)
        self.assertIn(f"create job {job} --from=cronjob/laya-calibrate", calls[self.index(calls, "create job")])
        self.assertEqual(left["examples.jsonl"], ('{"text": "t"}\n', 0o600))
        self.assertEqual(left["calibration-job"], (job + "\n", 0o600))
        # No job is ever deleted, by a name another run might have reused.
        self.assertFalse([c for c in calls if "delete job" in c])

    def test_each_run_has_its_own_helper_and_job(self):
        first, _, _ = self.run_script("start")
        second, _, _ = self.run_script("start")
        self.assertNotEqual(self.helper(first), self.helper(second))
        self.assertNotEqual(self.job(first), self.job(second))
        for calls in (first, second):
            deleted = {c.split("delete pod ", 1)[1].split()[0] for c in calls if "delete pod " in c}
            self.assertEqual(deleted, {self.helper(calls)})

    def test_a_run_in_progress_stops_start_before_anything_changes(self):
        calls, done, left = self.run_script("start", code=1, running="laya-calibrate-29012345")
        self.assertFalse([c for c in calls if "cursor-review-laya-examples" in c or "create job" in c])
        self.assertIn("wait for it", done.stderr)
        self.assertNotIn("calibration-job", left)

    def test_any_failed_step_starts_no_fit_and_removes_its_helper(self):
        for step in ("apply -f", "get jobs -l", "cursor-review-laya-examples", "run laya-calibration-files-",
                     "wait --for=condition=Ready", "exec -i laya-calibration-files-", "create job"):
            calls, _, left = self.run_script("start", code=1, fail=step, files=self.MINE)
            self.assertTrue([c for c in calls if step in c], step)  # reached, and failed
            self.assertEqual(left["calibration-job"][0], "laya-calibrate-1-1\n", step)  # the last fit stays the last
            if step != "create job":
                self.assertFalse([c for c in calls if "create job" in c], step)
                self.assertNotIn("examples.jsonl", left, step)
            if [c for c in calls if " run laya-calibration-files-" in f" {c}"]:
                helper = self.helper(calls)
                self.assertIn(f"delete pod {helper}", calls[-1], step)

    def test_a_run_begun_during_the_copy_stops_start_before_its_job(self):
        calls, _, _ = self.run_script("start", code=1, running_late="laya-calibrate-29012346")
        self.assertFalse([c for c in calls if "create job" in c])

    def test_a_job_still_retrying_counts_as_in_progress(self):
        # The unfinished-job lookup is by job condition: a job between retries has no live pod.
        self.assertIn("get jobs -l app.kubernetes.io/name=laya-calibrate", SCRIPT.read_text())

    def test_finished_jobs_do_not_block_and_an_unfinished_one_does(self):
        finished = "laya-calibrate-a Complete,\nlaya-calibrate-b Failed,\n"
        calls, _, _ = self.run_script("start", running=finished)
        self.assertTrue([c for c in calls if "create job" in c])
        calls, _, _ = self.run_script("start", code=1, running=finished + "laya-calibrate-c \n")
        self.assertFalse([c for c in calls if "cursor-review-laya-examples" in c])

    def test_the_copy_to_the_volume_is_private_checked_and_atomic(self):
        calls, _, _ = self.run_script("start")
        copy = calls[self.index(calls, f"exec -i {self.helper(calls)}")]
        for part in ("umask 077", "cat > /data/examples.jsonl.tmp", "wc -c < /data/examples.jsonl.tmp",
                     "mv -f /data/examples.jsonl.tmp /data/examples.jsonl"):
            self.assertIn(part, copy)
        self.assertLess(copy.index("wc -c"), copy.index("mv -f"))

    def test_a_fetch_that_fails_at_the_end_records_nothing(self):
        calls, _, left = self.run_script("fetch", code=1, files=self.MINE, fail="--wait")
        self.assertNotIn("calibration.json.job", left)

    def test_a_live_calibration_pod_counts_as_in_progress(self):
        # A job made before the manifest labelled its jobs is found by its pods, which always were.
        calls, _, _ = self.run_script("start", code=1, pods="pod/laya-calibrate-old-abcde")
        self.assertFalse([c for c in calls if "cursor-review-laya-examples" in c])

    def test_fetch_says_when_the_recorded_job_is_gone(self):
        _, done, _ = self.run_script("fetch", code=1, files=self.MINE, gone="1")
        self.assertIn("run start again", done.stderr)

    def test_an_empty_export_replaces_nothing(self):
        calls, _, _ = self.run_script("start", code=1, export="")
        self.assertFalse([c for c in calls if " run " in f" {c}" or "create job" in c])

    def test_fetch_takes_the_fit_started_here_once_it_completed(self):
        calls, _, left = self.run_script("fetch", files=self.MINE)
        self.assertIn("get job laya-calibrate-1-1 ", calls[0])
        self.assertEqual(left["calibration.json"], ('{"format": "laya-service-calibration/v1"}', 0o600))
        self.assertEqual(left["calibration.json.job"], ("laya-calibrate-1-1\n", 0o600))
        self.assertIn(f"delete pod {self.helper(calls)}", calls[-1])

    def test_a_failed_fetch_leaves_no_file_for_install(self):
        # An earlier fetch's file is removed first, so none survives a fetch that fails.
        old = self.FETCHED
        for kwargs in ({"state": ""}, {"state": "Failed"}, {"running": "laya-calibrate-x"}, {"inside": ""}, {"started": ""}, {"gone": "1"}, {"file": ""},
                       {"cut": "}"}, {"fail": "wc -c < /data/calibration.json"}):
            calls, _, left = self.run_script("fetch", code=1, files=old, **kwargs)
            self.assertNotIn("calibration.json", left, kwargs)
            self.assertNotIn("calibration.json.job", left, kwargs)
        _, done, left = self.run_script("fetch", code=1)
        self.assertIn("run start here first", done.stderr)

    def test_install_patches_the_data_key_and_keeps_the_configmaps_metadata(self):
        calls, _, _ = self.run_script("install", files=self.FETCHED)
        self.assertTrue([c for c in calls if "patch configmap laya-calibration --type merge" in c])
        self.assertFalse([c for c in calls if "replace" in c or "delete configmap" in c or "apply" in c])
        self.assertIn("rollout restart deploy/laya", calls[-1])
        calls, _, _ = self.run_script("install", files=self.FETCHED, cm="absent")
        self.assertTrue([c for c in calls if c.startswith("-n pr-agent create -f")])
        self.assertFalse([c for c in calls if "patch" in c])
        self.assertIn("rollout restart deploy/laya", calls[-1])

    def test_install_takes_only_the_result_of_the_last_fit_started_here(self):
        stale = [("calibration-job", "laya-calibrate-2-2\n"), ("calibration.json", "{}"),
                 ("calibration.json.job", "laya-calibrate-1-1\n")]
        for files in ((), [("calibration.json", "{}")], stale, self.FETCHED[1:]):
            calls, _, _ = self.run_script("install", code=1, files=files)
            self.assertEqual(calls, [], files)
        for step in ("--dry-run=client", "get configmap", "patch configmap"):
            calls, _, _ = self.run_script("install", code=1, fail=step, files=self.FETCHED)
            self.assertFalse([c for c in calls if "rollout restart" in c], step)

    def test_a_hangup_also_removes_the_helper(self):
        self.assertRegex(SCRIPT.read_text(), r"trap 'exit 1[0-9]{2}' (HUP INT TERM|INT TERM HUP)")

    def test_the_script_is_shellcheck_clean(self):
        shellcheck = shutil.which("shellcheck")
        if not shellcheck:
            self.skipTest("shellcheck is not installed")
        done = subprocess.run([shellcheck, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)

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
                           env={**{k: v for k, v in os.environ.items() if k != "LAYA_NAMESPACE"}, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                                "CDPATH": str(elsewhere), "STUB_FAIL": "no-such-call", "STUB_RUNNING": "",
                                "STUB_STATE": "Complete", "STUB_EXPORT": "x", "STUB_CM": "present",
                                "STUB_FILE": "x", "STUB_CUT": "", "STUB_GONE": "", "STUB_INSIDE": "", "STUB_PODS": "",
                                "STUB_STARTED": "", "STUB_COMPLETED": ""})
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
        # Three steps, not one block to paste: install comes only after the report was read.
        start, fetch = text.index('calibrate.sh start'), text.index('calibrate.sh fetch')
        between = text[start:fetch]
        self.assertIn("```\n", between)  # start's block ends before the report step
        self.assertIn("logs -f", between)
        self.assertIn("Only if the report is good", between)
        self.assertNotIn("laya-calibration-files --restart", text)


if __name__ == "__main__":
    unittest.main()
