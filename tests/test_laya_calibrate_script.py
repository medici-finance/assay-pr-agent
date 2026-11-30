"""k8s/laya/calibrate.sh, run under sh with a stub kubectl that logs its arguments.

CI streams k8s/ next to the tests, so the script is there; the tests need only sh.
"""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "k8s" / "laya" / "calibrate.sh"

# STUB_FAIL fails any call containing it. STUB_OLD is what the lookup of an existing
# laya-calibrate-now prints ("<uid> <true conditions>", empty for none); STUB_TAKEN fails the
# create of the job, as when another start holds the name; STUB_NEW is the UID the created job
# gets; STUB_UNFINISHED and STUB_PODS what the lookups of unfinished labelled jobs and live
# calibration pods print; STUB_EXPORT what the exporter prints; STUB_CM whether the
# laya-calibration ConfigMap exists; STUB_FILE what /data/<uid>/calibration.json holds, STUB_CUT
# a suffix its copy loses. STUB_MKDIR_ON_CREATE names a directory the create of the job makes in
# the working directory; STUB_DIRS is what the volume lists, STUB_JOB_UIDS the namespace's Jobs.
# (Prefixed: the script's own variables would shadow plain names.)
STUB = r"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in *"$STUB_FAIL"*) exit 1;; esac
case "$*" in
  *"cursor-review-laya-examples"*) printf '%s' "$STUB_EXPORT";;
  *"cat /data/"*"/calibration.json"*) printf '%s' "${STUB_FILE%"$STUB_CUT"}";;
  *"wc -c < /data/"*"/calibration.json"*) printf '%s' "$STUB_FILE" | wc -c;;
  *"get job laya-calibrate-now -o jsonpath={.metadata.uid} {.spec.suspend}"*) printf '%s' "$STUB_AFTER_PATCH";;
  *"get job laya-calibrate-now --ignore-not-found"*)
    # Gone once deleted; before that, STUB_OLD (or STUB_AFTER_CREATE once a create was tried).
    if [ -e "$CALLS.body" ]; then [ "$STUB_LOOKUP_FAILS_AFTER_DELETE" = 1 ] && exit 1; :; elif [ -e "$CALLS.created" ]; then printf '%s' "$STUB_AFTER_CREATE"; else printf '%s' "$STUB_OLD"; fi;;
  *"get cronjob laya-calibrate -o jsonpath={.status.active[*].name}"*) printf '%s' "$STUB_CRON_ACTIVE";;
  *"get cronjob laya-calibrate -o jsonpath={.spec.suspend}"*) printf '%s' "${STUB_CRON_SUSPENDED-true}";;
  *"get jobs -l app.kubernetes.io/name=laya-calibrate"*) printf '%s' "$STUB_UNFINISHED";;
  *"get pods -l app.kubernetes.io/name=laya-calibrate"*) printf '%s' "$STUB_PODS";;
  *"create job laya-calibrate-now --from=cronjob/laya-calibrate --dry-run=client -o json"*) echo '{"kind":"Job"}';;
  *"patch --local"*) echo '{"kind":"Job","spec":{"suspend":true}}';;
  *"-- find /data -mindepth 1 -maxdepth 1 -type d"*) printf '%s' "$STUB_DIRS";;
  *"get jobs -o jsonpath={range .items[*]}{.metadata.uid}"*) printf '%s' "$STUB_JOB_UIDS";;
  *"create -f ./job.json"*) touch "$CALLS.created"; [ -z "$STUB_MKDIR_ON_CREATE" ] || mkdir "$STUB_MKDIR_ON_CREATE"; [ "$STUB_TAKEN" = 1 ] && exit 1; printf '%s' "$STUB_NEW";;
  *"delete --raw"*) [ "$STUB_FAIL_DELETE" = 1 ] && exit 1; for f; do :; done; cat "$f" > "$CALLS.body";;
  *"get configmap laya-calibration --ignore-not-found -o name"*) [ "$STUB_CM" = absent ] || echo configmap/laya-calibration;;
  *"--dry-run=client -o json"*) echo '{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"laya-calibration"},"data":{}}';;
esac
exit 0
"""

MINE = [("calibration-job", "pr-agent uid-new\n")]
FETCHED = MINE + [("calibration.json", "{}"), ("calibration.json.job", "pr-agent uid-new\n")]


class CalibrateScriptTests(unittest.TestCase):
    def run_script(self, *args, code=0, fail="no-such-call", old="", taken="", new="uid-new", unfinished="",
                   pods="", export='{"text": "t"}\n', cm="present", file='{"format": "laya-service-calibration/v1"}',
                   cut="", files=(), env=None, after_create="", after_patch="uid-new true"):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            stub = tmp / "bin" / "kubectl"
            stub.parent.mkdir()
            stub.write_text(STUB)
            stub.chmod(0o755)
            for name, text in files:
                (tmp / name).write_text(text)
            base = {k: v for k, v in os.environ.items() if k != "LAYA_NAMESPACE"}
            done = subprocess.run(
                ["sh", str(SCRIPT), *args], cwd=tmp, capture_output=True, text=True, timeout=30,
                env={**base, "PATH": f"{stub.parent}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                     "STUB_FAIL": fail, "STUB_OLD": old, "STUB_TAKEN": taken, "STUB_NEW": new,
                     "STUB_UNFINISHED": unfinished, "STUB_PODS": pods, "STUB_EXPORT": export, "STUB_CM": cm,
                     "STUB_FILE": file, "STUB_CUT": cut, "STUB_AFTER_CREATE": after_create,
                     "STUB_AFTER_PATCH": after_patch, "STUB_CRON_ACTIVE": "", "STUB_MKDIR_ON_CREATE": "",
                     "STUB_DIRS": "", "STUB_JOB_UIDS": "", **(env or {})})
            self.assertEqual(done.returncode, code, done.stderr)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            left = {p.name: (p.read_text(), stat.S_IMODE(p.stat().st_mode)) for p in tmp.iterdir() if p.is_file()
                    and p.name not in ("calls", "calls.created")}
            self.assertEqual([p.name for p in tmp.glob("calibration-job.*")], [], "a temporary record is left")
            return calls, done, left

    @staticmethod
    def index(calls, part, start=0):
        return next(i for i, c in enumerate(calls) if i >= start and part in c)

    @staticmethod
    def has(calls, part):
        return any(part in c for c in calls)

    @staticmethod
    def helper(calls):
        (run,) = [c for c in calls if " run laya-calibration-files-" in f" {c}"]
        return run.split(" run ", 1)[1].split()[0]

    # start

    def test_start_takes_the_job_name_as_a_lock_then_copies_and_releases_the_fit(self):
        calls, _, left = self.run_script("start")
        helper = self.helper(calls)
        create = self.index(calls, "create -f ./job.json")
        # Created suspended: the name is held before anything on the volume changes.
        self.assertTrue(self.has(calls, '"suspend":true'))
        self.assertLess(self.index(calls, "cursor-review-laya-examples"), create)
        self.assertLess(create, self.index(calls, f"exec -i {helper}"))
        copy = calls[self.index(calls, f"exec -i {helper}")]
        for part in ("umask 077", "cat > /data/examples.jsonl.tmp", "wc -c < /data/examples.jsonl.tmp",
                     "mv -f /data/examples.jsonl.tmp /data/examples.jsonl"):
            self.assertIn(part, copy)
        # The helper lets go of the ReadWriteOnce volume before the job runs, then the job is let go.
        self.assertLess(self.index(calls, f"exec -i {helper}"), self.index(calls, f"delete pod {helper}"))
        self.assertLess(self.index(calls, f"delete pod {helper}"), self.index(calls, '"suspend":false'))
        self.assertEqual(left["examples.jsonl"], ('{"text": "t"}\n', 0o600))
        self.assertEqual(left["calibration-job"], ("pr-agent uid-new\n", 0o600))

    def test_a_second_start_cannot_take_the_name(self):
        calls, _, left = self.run_script("start", code=1, taken="1")
        self.assertFalse(self.has(calls, " run laya-calibration-files-") or self.has(calls, "exec -i"))
        self.assertNotIn("calibration-job", left)

    def test_an_unfinished_job_of_that_name_stops_start_and_is_not_deleted(self):
        for old, says in (("uid-old ", "still running"), ("uid-old Suspended,", "is suspended")):
            calls, done, _ = self.run_script("start", code=1, old=old)
            self.assertFalse(self.has(calls, "delete --raw") or self.has(calls, "create -f ./job.json"), old)
            self.assertIn(says, done.stderr)

    def test_a_finished_job_of_that_name_is_deleted_only_with_its_uid_as_precondition(self):
        for state in ("Complete,", "Failed,"):
            calls, _, left = self.run_script("start", old=f"uid-old {state}")
            body = json.loads(left["calls.body"][0])
            self.assertEqual(body["preconditions"], {"uid": "uid-old"})
            self.assertLess(self.index(calls, "delete --raw /apis/batch/v1/namespaces/pr-agent/jobs/laya-calibrate-now"),
                            self.index(calls, "create -f ./job.json"))
            # Only once the new examples are in hand: a start that fails before keeps the old job.
            self.assertLess(self.index(calls, "cursor-review-laya-examples"), self.index(calls, "delete --raw"))
        calls, _, _ = self.run_script("start", code=1, old="uid-old Complete,", export="")
        self.assertFalse(self.has(calls, "delete --raw"))

    def test_a_scheduled_or_unlabelled_run_in_progress_stops_start(self):
        for kwargs in ({"unfinished": "laya-calibrate-29012345 \n"}, {"pods": "pod/laya-calibrate-old-abcde"}):
            calls, _, _ = self.run_script("start", code=1, **kwargs)
            self.assertFalse(self.has(calls, "cursor-review-laya-examples"), kwargs)
        calls, _, _ = self.run_script("start", unfinished="laya-calibrate-a Complete,\nlaya-calibrate-b Failed,\n")
        self.assertTrue(self.has(calls, "create -f ./job.json"))

    def test_a_failed_step_after_the_lock_deletes_the_held_job_and_the_helper(self):
        for step in ("run laya-calibration-files-", "wait --for=condition=Ready", "exec -i laya-calibration-files-"):
            calls, _, left = self.run_script("start", code=1, fail=step, files=MINE[:0])
            self.assertTrue(self.has(calls, step), step)
            # The suspended job is this start's own: deleted by its UID, so the name is free again.
            self.assertTrue([c for c in calls if c.startswith("-n pr-agent delete --raw")], step)
            self.assertEqual(json.loads(left["calls.body"][0])["preconditions"], {"uid": "uid-new"}, step)
            self.assertNotIn("calibration-job", left, step)
            if self.has(calls, " run laya-calibration-files-"):
                self.assertTrue(self.has(calls, f"delete pod {self.helper(calls)}"), step)

    def test_the_held_job_is_known_from_its_create(self):
        # The UID comes from the create itself: no separate lookup can fail between taking the
        # name and knowing what to give back.
        calls, _, _ = self.run_script("start")
        self.assertTrue(self.has(calls, "create -f ./job.json") and "-o jsonpath={.metadata.uid}" in
                        calls[self.index(calls, "create -f ./job.json")])
        self.assertFalse(self.has(calls, "get job laya-calibrate-now -o jsonpath={.metadata.uid}"))
        # A create that answers no UID gives nothing to hold: refused.
        calls, _, _ = self.run_script("start", code=1, new="")
        self.assertFalse(self.has(calls, "exec -i"))

    def test_the_unsuspend_names_the_held_job_by_uid(self):
        calls, _, _ = self.run_script("start")
        self.assertIn('"metadata":{"uid":"uid-new"}', calls[self.index(calls, '"suspend":false')])

    def test_a_create_that_fails_says_what_holds_the_name(self):
        _, done, _ = self.run_script("start", code=1, taken="1", after_create="uid-x Suspended,")
        self.assertIn("uid-x", done.stderr)
        self.assertIn("Suspended", done.stderr)

    def test_a_deleted_job_is_awaited_by_its_uid_and_its_result_pruned(self):
        calls, _, _ = self.run_script("start", old="uid-old Complete,")
        self.assertFalse(self.has(calls, "wait --for=delete"))
        self.assertTrue(self.has(calls, "rm -rf /data/uid-old"))

    def test_a_failed_unsuspend_never_deletes_and_says_what_to_do(self):
        # Whatever the Job's state looks like afterwards, a failed or timed-out answer does not
        # say whether the patch was applied: nothing is deleted, the state and the command are shown.
        for after in ("uid-new true", "uid-new false", ""):
            calls, done, left = self.run_script("start", code=1, fail='"suspend":false', after_patch=after)
            self.assertFalse([c for c in calls if c.startswith("-n pr-agent delete --raw")], after)
            self.assertIn("kubectl -n pr-agent delete job laya-calibrate-now", done.stderr, after)
            self.assertIn(after or "unknown", done.stderr, after)
            # The record and the examples were kept before the release, so a fit that did start
            # can be fetched and its examples read.
            self.assertEqual(left["calibration-job"][0], "pr-agent uid-new\n", after)
            self.assertEqual(left["examples.jsonl"][0], '{"text": "t"}\n', after)

    def test_a_record_that_cannot_be_written_releases_nothing(self):
        # A directory made where a file goes while the Job is held: mv -f would move into it.
        for name in ("calibration-job", "examples.jsonl"):
            calls, done, left = self.run_script("start", code=1, env={"STUB_MKDIR_ON_CREATE": name},
                                                files=[("examples.jsonl", "earlier\n")] if name != "examples.jsonl" else ())
            self.assertIn(f"./{name} is not a regular file", done.stderr, name)
            # The earlier export stays: it is not replaced by one no Job ran on.
            if name != "examples.jsonl":
                self.assertEqual(left["examples.jsonl"][0], "earlier\n")
            self.assertNotIn("calibration-job", left, name)
            self.assertFalse(self.has(calls, '"suspend":false'), name)
            # The held Job is given back by its UID.
            self.assertTrue([c for c in calls if c.startswith("-n pr-agent delete --raw")], name)

    def test_start_refuses_a_directory_where_a_file_it_replaces_goes(self):
        for name in ("calibration-job", "examples.jsonl"):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / name).mkdir()
                stub = Path(tmp) / "bin" / "kubectl"  # any call to kubectl fails the run with 99
                stub.parent.mkdir()
                stub.write_text("#!/bin/sh\nexit 99\n")
                stub.chmod(0o755)
                done = subprocess.run(["sh", str(SCRIPT), "start"], cwd=tmp, capture_output=True, text=True,
                                      timeout=30, env={**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"})
                self.assertEqual(done.returncode, 1, done.stderr)
                # Refused before kubectl is called at all.
                self.assertIn(f"./{name} is not a regular file", done.stderr)
                self.assertTrue((Path(tmp) / name).is_dir())

    def test_an_active_cronjob_run_stops_start(self):
        # A Job between retries has no live pod and may predate the label; the CronJob lists it.
        calls, _, _ = self.run_script("start", code=1, env={"STUB_CRON_ACTIVE": "laya-calibrate-29012345"})
        self.assertFalse(self.has(calls, "cursor-review-laya-examples"))
        # laya-calibrate-now itself is judged by its own conditions, not by this list.
        calls, _, _ = self.run_script("start", env={"STUB_CRON_ACTIVE": "laya-calibrate-now"})
        self.assertTrue(self.has(calls, "create -f ./job.json"))

    def test_a_failed_lookup_does_not_end_the_wait_for_a_deletion(self):
        # The wait's lookup is a statement: a failure stops the script, rather than reading as gone.
        calls, _, _ = self.run_script("start", code=1, old="uid-old Complete,",
                                      env={"STUB_LOOKUP_FAILS_AFTER_DELETE": "1"})
        self.assertFalse(self.has(calls, "create -f ./job.json"))

    def test_a_suspended_job_of_that_name_gets_the_hand_delete_hint(self):
        # A start that died holding the name leaves a Suspended Job that never runs.
        _, done, _ = self.run_script("start", code=1, old="uid-old Suspended,")
        self.assertIn("kubectl -n pr-agent delete job laya-calibrate-now", done.stderr)

    def test_start_refuses_while_the_cronjob_is_not_suspended(self):
        calls, done, _ = self.run_script("start", code=1, env={"STUB_CRON_SUSPENDED": "false"})
        self.assertFalse(self.has(calls, "cursor-review-laya-examples"))
        self.assertIn("suspend", done.stderr)

    def test_a_cleanup_that_cannot_give_the_name_back_says_so(self):
        _, done, _ = self.run_script("start", code=1, fail="exec -i laya-calibration-files-",
                                     env={"STUB_FAIL_DELETE": "1"})
        self.assertIn("delete job laya-calibrate-now", done.stderr)

    def test_a_failed_render_leaves_no_files(self):
        for step in ("--dry-run=client -o json", "patch --local"):
            _, _, left = self.run_script("start", code=1, fail=step)
            self.assertFalse([n for n in left if n.startswith("job.json")], step)

    def test_a_failed_step_before_the_lock_changes_nothing(self):
        for step in ("apply -f", "get jobs -l", "get pods -l", "cursor-review-laya-examples",
                     "get job laya-calibrate-now --ignore-not-found", "create -f ./job.json"):
            calls, _, left = self.run_script("start", code=1, fail=step, files=MINE)
            self.assertFalse(self.has(calls, "exec -i") or self.has(calls, '"suspend":false'), step)
            self.assertEqual(left["calibration-job"][0], "pr-agent uid-new\n", step)
            self.assertNotIn("examples.jsonl", left, step)

    def test_an_empty_export_replaces_nothing(self):
        calls, _, _ = self.run_script("start", code=1, export="")
        self.assertFalse(self.has(calls, " run ") or self.has(calls, "create -f ./job.json"))

    # fetch

    def test_fetch_reads_exactly_the_result_of_the_job_started_here(self):
        calls, _, left = self.run_script("fetch", old="uid-new Complete,", files=MINE)
        self.assertTrue(self.has(calls, "cat /data/uid-new/calibration.json"))
        self.assertEqual(left["calibration.json"], ('{"format": "laya-service-calibration/v1"}', 0o600))
        self.assertEqual(left["calibration.json.job"], ("pr-agent uid-new\n", 0o600))

    def test_a_failed_fetch_leaves_no_file_for_install(self):
        for kwargs in ({"old": "uid-new "}, {"old": "uid-new Failed,"}, {"old": ""}, {"old": "uid-other Complete,"},
                       {"old": "uid-new Complete,", "file": ""}, {"old": "uid-new Complete,", "cut": "}"},
                       {"old": "uid-new Complete,", "fail": "wc -c < /data/"},
                       {"old": "uid-new Complete,", "fail": "--wait"}):
            _, _, left = self.run_script("fetch", code=1, files=FETCHED, **kwargs)
            self.assertNotIn("calibration.json", left, kwargs)
            self.assertNotIn("calibration.json.job", left, kwargs)
        _, done, _ = self.run_script("fetch", code=1)
        self.assertIn("run start here first", done.stderr)

    def test_fetch_refuses_a_record_from_another_namespace(self):
        _, done, left = self.run_script("fetch", code=1, old="uid-new Complete,", files=[("calibration-job", "other uid-new\n")])
        self.assertIn("namespace", done.stderr)
        self.assertNotIn("calibration.json", left)

    # install

    def test_install_requires_the_recorded_job_in_this_cluster(self):
        # Same namespace name, another cluster (another kube context): the UID is not there.
        for old in ("", "uid-other Complete,"):
            calls, done, _ = self.run_script("install", code=1, files=FETCHED, old=old)
            self.assertFalse(self.has(calls, "patch configmap") or self.has(calls, "rollout"), old)
            self.assertIn("this cluster", done.stderr)

    def test_install_patches_the_data_key_and_keeps_the_configmaps_metadata(self):
        calls, _, _ = self.run_script("install", files=FETCHED, old="uid-new Complete,")
        self.assertTrue(self.has(calls, "patch configmap laya-calibration --type merge"))
        self.assertFalse(self.has(calls, "replace") or self.has(calls, "delete configmap") or self.has(calls, "apply"))
        self.assertIn("rollout restart deploy/laya", calls[-1])
        calls, _, _ = self.run_script("install", files=FETCHED, cm="absent", old="uid-new Complete,")
        self.assertTrue([c for c in calls if c.startswith("-n pr-agent create -f")])
        self.assertFalse(self.has(calls, "patch"))

    def test_install_takes_only_the_last_fit_started_here_in_this_namespace(self):
        stale = [("calibration-job", "pr-agent uid-2\n"), ("calibration.json", "{}"),
                 ("calibration.json.job", "pr-agent uid-1\n")]
        for files in ((), [("calibration.json", "{}")], stale, FETCHED[1:]):
            calls, _, _ = self.run_script("install", code=1, files=files)
            self.assertEqual(calls, [], files)
        calls, done, _ = self.run_script("install", code=1, files=FETCHED, env={"LAYA_NAMESPACE": "other"})
        self.assertEqual(calls, [])
        self.assertIn("namespace", done.stderr)
        for step in ("--dry-run=client", "get configmap", "patch configmap"):
            calls, _, _ = self.run_script("install", code=1, fail=step, files=FETCHED, old="uid-new Complete,")
            self.assertFalse(self.has(calls, "rollout restart"), step)

    # the script as a whole

    def test_a_hangup_also_cleans_up(self):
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
            base = {k: v for k, v in os.environ.items() if k != "LAYA_NAMESPACE"}
            subprocess.run(["sh", "k8s/laya/calibrate.sh", "start"], cwd=tmp, capture_output=True, timeout=30,
                           env={**base, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
                                "CDPATH": str(elsewhere), "STUB_FAIL": "no-such-call", "STUB_EXPORT": "x",
                                "STUB_NEW": "uid-new"})
            (apply,) = [c for c in (tmp / "calls").read_text().splitlines() if " apply -f " in c]
        self.assertEqual(apply, f"-n pr-agent apply -f {tmp.resolve()}/k8s/laya/calibration-job.yaml")

    # prune

    A = "11111111-1111-1111-1111-111111111111"  # a Job still exists
    B = "22222222-2222-2222-2222-222222222222"  # named by the local record
    C = "33333333-3333-3333-3333-333333333333"  # gone: its Job was removed
    D = "44444444-4444-4444-4444-444444444444"  # named by the fetched record

    def prune(self, *args, code=0, fail="no-such-call", records=None):
        dirs = "\n".join(f"/data/{n}" for n in (self.A, self.B, self.C, self.D, "lost+found", "Xyz"))
        files = records if records is not None else [("calibration-job", f"pr-agent {self.B}\n"),
                                                    ("calibration.json.job", f"pr-agent {self.D}\n")]
        return self.run_script("prune", *args, code=code, fail=fail, files=files,
                               env={"STUB_DIRS": dirs + "\n", "STUB_JOB_UIDS": f"{self.A}\nuid-other\n"})

    def removed(self, calls):
        return [c.rsplit("/data/", 1)[1] for c in calls if " -- rm -rf /data/" in c]

    def test_prune_by_default_only_says_what_would_go(self):
        calls, done, _ = self.prune()
        self.assertEqual(self.removed(calls), [])
        self.assertIn(f"would remove /data/{self.C}", done.stderr)
        for kept in (self.A, self.B, self.D, "lost+found", "Xyz"):
            self.assertNotIn(f"/data/{kept}\n", done.stderr.replace(f"/data/{self.C}\n", ""))
        self.assertIn("prune --yes", done.stderr)
        self.assertTrue(self.has(calls, f"delete pod {self.helper(calls)}"))

    def test_prune_yes_removes_only_directories_no_job_or_record_names(self):
        calls, _, _ = self.prune("--yes")
        self.assertEqual(self.removed(calls), [self.C])
        # The volume is listed before the Jobs: a Job made between the two is in the second list.
        self.assertLess(self.index(calls, "find /data"), self.index(calls, "get jobs -o jsonpath="))
        # Every Job in the namespace counts, not only the labelled ones.
        (jobs,) = [c for c in calls if "get jobs -o jsonpath=" in c]
        self.assertNotIn(" -l ", jobs)

    def test_a_record_of_another_namespace_keeps_nothing(self):
        calls, _, _ = self.prune("--yes", records=[("calibration-job", f"elsewhere {self.B}\n")])
        self.assertEqual(sorted(self.removed(calls)), sorted([self.B, self.C, self.D]))

    def test_a_record_that_cannot_be_read_stops_the_prune(self):
        for text in ("", "pr-agent\n"):
            calls, done, _ = self.prune("--yes", code=1, records=[("calibration-job", text)])
            self.assertEqual(self.removed(calls), [], repr(text))
            self.assertIn("./calibration-job cannot be read", done.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "calibration-job").mkdir()
            done = subprocess.run(["sh", str(SCRIPT), "prune", "--yes"], cwd=tmp, capture_output=True, text=True,
                                  timeout=30, env={**os.environ, "PATH": f"{tmp}/none:/usr/bin:/bin"})
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("./calibration-job cannot be read", done.stderr)

    def test_names_from_the_volume_are_not_globbed_or_split_on_spaces(self):
        calls, _, _ = self.run_script(
            "prune", "--yes", files=[("calibration-job", f"pr-agent {self.B}\n")],
            env={"STUB_DIRS": f"/data/*\n/data/x {self.C}\n/data/{self.C}\n", "STUB_JOB_UIDS": ""})
        self.assertEqual(self.removed(calls), [self.C])

    def test_a_failed_job_listing_removes_nothing(self):
        calls, _, _ = self.prune("--yes", code=1, fail="get jobs -o jsonpath=")
        self.assertEqual(self.removed(calls), [])
        # The cleanup still deletes the helper.
        self.assertTrue(self.has(calls, f"delete pod {self.helper(calls)}"))

    def test_unknown_or_missing_action_is_refused(self):
        for args in ((), ("explode",), ("prune", "--no"), ("start", "--yes"), ("prune", "--yes", "x")):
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
        self.assertIn("```\n", between)
        self.assertIn("logs -f", between)
        self.assertIn("Only if the report is good", between)
        self.assertNotIn("laya-calibration-files --restart", text)


if __name__ == "__main__":
    unittest.main()
