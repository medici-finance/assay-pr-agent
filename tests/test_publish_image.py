"""ci/publish-image.sh: main is the only publisher of sha-<commit>.

A main build pushes sha-<commit>, main and latest. A tag build pushes only the tag's own alias
(vX.Y.Z, or git-ref-<hash> for a name the registry cannot take): never sha-<commit>, so a
release build can never replace the image main published for its commit. Who may create tags
is limited by the repository's tag ruleset. CI streams `ci/` and `.github/workflows` next to
the tests.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ci" / "publish-image.sh"
WORKFLOWS = ROOT / ".github" / "workflows"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPO = "ghcr.io/o/r"
# The workflows that publish an image through ci/publish-image.sh.
IMAGE_WORKFLOWS = ("container.yml", "laya-container.yml", "code-intel-container.yml")


def publish(kind, name, calls_out=None, root=None, env_extra=None, cwd=None, check=True):
    """Runs the script with a docker stub and returns the references it pushed.

    env_extra adds to the script's environment. SMOKE_TEST=smoke runs a stub smoke test that logs
    `smoke <SMOKE_PLATFORM> <image>` beside the docker calls. cwd defaults to the temporary
    directory; the suite (RUN_SUITE=1) needs the repository root, whose files it archives.
    """
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        log = os.path.join(tmp, "docker-calls")
        stub = os.path.join(tmp, "docker")
        with open(stub, "w") as f:
            # The log path comes through the environment, quoted, so spaces in it are safe.
            # `docker info` reports the containerd image store unless STUB_CLASSIC_STORE is set.
            f.write('#!/bin/sh\necho "$*" >> "$DOCKER_STUB_LOG"\n'
                    'if [ "$1" = buildx ] && [ -n "${STUB_MIRROR_MISS:-}" ]; then exit 1; fi\n'
                    'if [ "$1" = info ] && [ -z "${STUB_CLASSIC_STORE:-}" ]; then\n'
                    '  echo \'[["driver-type","io.containerd.snapshotter.v1"]]\'\nfi\n')
        os.chmod(stub, 0o755)
        smoke = os.path.join(tmp, "smoke")
        with open(smoke, "w") as f:
            f.write('#!/bin/sh\necho "smoke $SMOKE_PLATFORM $*" >> "$DOCKER_STUB_LOG"\necho "smoke-pull ${SMOKE_PULL:-unset}" >> "$DOCKER_STUB_LOG"\n')
        os.chmod(smoke, 0o755)
        env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_LOG": log, "IMAGE_REPOSITORY": REPO,
               "SOURCE_URL": "https://example", "COMMIT_SHA": COMMIT, "REF_KIND": kind,
               "REF_NAME": name, "RUN_SUITE": "0"}
        env.update(env_extra or {})
        if env.get("SMOKE_TEST") == "smoke":
            env["SMOKE_TEST"] = smoke
        run = subprocess.run(["sh", str(SCRIPT)], cwd=cwd or tmp, capture_output=True, text=True, env=env)
        calls = Path(log).read_text().splitlines() if os.path.exists(log) else []
    if not check:
        return run, calls
    assert run.returncode == 0, run.stderr
    if calls_out is not None:
        calls_out.extend(calls)
    return [c.split()[1] for c in calls if c.startswith("push ")]


BOTH = {"PLATFORMS": "linux/amd64,linux/arm64"}


def option(call, flag):
    """The value after flag in one logged docker call."""
    words = call.split()
    return words[words.index(flag) + 1]


class PublishedTagsTests(unittest.TestCase):
    def test_only_reviewer_checks_use_the_public_mirror(self):
        for env, mirrored in (({"CHECK_ONLY": "1"}, True), ({}, False),
                              ({"CHECK_ONLY": "1", "BUILD_CONTEXT": "code-intel"}, False)):
            calls = []
            publish("branch", "main", calls, env_extra=env)
            [build] = [line for line in calls if line.startswith("build ")]
            probes = [line.split("/")[-1].split(":")[0] for line in calls if line.startswith("buildx ")]
            self.assertEqual(probes, ["golang", "node", "python"] if mirrored else [])
            self.assertEqual("--build-arg BASE_LIBRARY=mirror.gcr.io/library" in build, mirrored)


    def test_a_missing_mirror_tag_falls_back_to_the_default_registry(self):
        calls = []
        publish("pull_request", "1/merge", calls, env_extra={"CHECK_ONLY": "1", "STUB_MIRROR_MISS": "1"})
        [build] = [line for line in calls if line.startswith("build ")]
        self.assertNotIn("BASE_LIBRARY=", build)

    def test_a_main_build_publishes_the_commit_and_the_branch_aliases(self):
        self.assertEqual(publish("branch", "main"), [REPO + ":sha-" + COMMIT, REPO + ":main", REPO + ":latest"])

    def test_a_release_tag_publishes_only_its_own_name(self):
        self.assertEqual(publish("tag", "v1.2.3"), [REPO + ":v1.2.3"])
        self.assertEqual(publish("tag", "v1.2.3-rc.1"), [REPO + ":v1.2.3-rc.1"])

    def test_a_tag_build_never_touches_the_sha_name(self):
        # Not even as a local handle: on a shared Docker daemon a main build and a tag build of
        # one commit run side by side, and a shared local name would let one push the other's
        # image.
        calls = []
        publish("tag", "v1.2.3", calls)
        self.assertEqual([c for c in calls if "sha-" + COMMIT in c], [])

    def test_a_tag_outside_the_registry_grammar_publishes_only_git_ref(self):
        alias = "git-ref-" + hashlib.sha256(b"release/2026").hexdigest()[:32]
        self.assertEqual(publish("tag", "release/2026"), [REPO + ":" + alias])
        # Reserved names map too, so a tag can never write main, latest or a sha- tag.
        for reserved in ("main", "latest", "sha-" + COMMIT):
            with self.subTest(reserved):
                [pushed] = publish("tag", reserved)
                self.assertRegex(pushed, r":git-ref-[0-9a-f]{32}$")

    def test_the_stub_works_in_a_directory_with_a_space(self):
        # TMPDIR may contain spaces; the stub's log path must still be one word to the shell.
        with tempfile.TemporaryDirectory(prefix="with space ") as root:
            self.assertEqual(publish("tag", "v1.2.3", root=root), [REPO + ":v1.2.3"])

    def test_other_branches_publish_nothing(self):
        self.assertEqual(publish("branch", "feature"), [])


class PlatformTests(unittest.TestCase):
    """PLATFORMS: one multi-platform image, checked on every platform before anything is pushed."""

    def test_without_platforms_the_build_is_amd64_only(self):
        # GitLab's pipeline sets no PLATFORMS and keeps the single-platform build it had.
        calls = []
        publish("branch", "main", calls, env_extra={"SMOKE_TEST": "smoke"})
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), "linux/amd64")
        self.assertEqual([c.split()[1] for c in calls if c.startswith("smoke ")], ["linux/amd64"])

    def test_both_platforms_build_one_image_and_are_each_checked_before_any_push(self):
        calls = []
        publish("branch", "main", calls, cwd=ROOT,
                env_extra={**BOTH, "RUN_SUITE": "1", "SMOKE_TEST": "smoke"})
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), "linux/amd64,linux/arm64")
        image = REPO + ":sha-" + COMMIT
        self.assertEqual(option(build, "-t"), image)
        suites = [c for c in calls if c.startswith("run ")]
        self.assertEqual([option(c, "--platform") for c in suites], ["linux/amd64", "linux/arm64"])
        for suite in suites:
            # The image just built, never one the registry holds under the same name.
            self.assertEqual(option(suite, "--pull"), "never")
            self.assertIn(image, suite.split())
        self.assertEqual([c.split()[1:] for c in calls if c.startswith("smoke ")],
                         [["linux/amd64", image], ["linux/arm64", image]])
        # The smoke test, too, runs the image just built and never pulls one.
        self.assertEqual([c for c in calls if c.startswith("smoke-pull ")], ["smoke-pull never"] * 2)
        first_publish = min(i for i, c in enumerate(calls) if c.startswith(("push ", "tag ")))
        last_check = max(i for i, c in enumerate(calls) if c.startswith(("run ", "smoke ")))
        self.assertLess(last_check, first_publish)

    def test_the_names_pushed_do_not_depend_on_the_platforms(self):
        # One index per name: a tag build still pushes only its own name, main its three.
        self.assertEqual(publish("branch", "main", env_extra=BOTH),
                         [REPO + ":sha-" + COMMIT, REPO + ":main", REPO + ":latest"])
        calls = []
        self.assertEqual(publish("tag", "v1.2.3", calls, env_extra=BOTH), [REPO + ":v1.2.3"])
        self.assertEqual([c for c in calls if "sha-" + COMMIT in c], [])

    def test_platforms_are_deduplicated_and_may_be_space_separated(self):
        calls = []
        publish("tag", "v1", calls, env_extra={"PLATFORMS": " linux/arm64  linux/amd64,linux/arm64,",
                                               "SMOKE_TEST": "smoke"})
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), "linux/amd64,linux/arm64")
        self.assertEqual([c.split()[1] for c in calls if c.startswith("smoke ")], ["linux/amd64", "linux/arm64"])

    def test_an_unsupported_or_empty_platform_list_is_refused_before_any_docker_call(self):
        for platforms in ("linux/amd64,linux/riscv64", "windows/amd64", " , ", "linux/arm64"):
            with self.subTest(platforms):
                run, calls = publish("branch", "main", env_extra={"PLATFORMS": platforms}, check=False)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(calls, [])


    def test_an_unreachable_daemon_is_not_reported_as_the_classic_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = os.path.join(tmp, "docker")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "Cannot connect to the Docker daemon" >&2\nexit 1\n')
            os.chmod(stub, 0o755)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "IMAGE_REPOSITORY": REPO,
                   "SOURCE_URL": "https://example", "COMMIT_SHA": COMMIT, "REF_KIND": "branch",
                   "REF_NAME": "main", **BOTH}
            run = subprocess.run(["sh", str(SCRIPT)], cwd=tmp, capture_output=True, text=True, env=env)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Cannot connect", run.stderr)
        self.assertNotIn("containerd image store", run.stderr)

    def test_several_platforms_on_the_classic_image_store_stop_before_the_build(self):
        run, calls = publish("branch", "main", env_extra={**BOTH, "STUB_CLASSIC_STORE": "1"}, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("containerd image store", run.stderr)
        self.assertEqual([c for c in calls if not c.startswith("info ")], [])
        # One platform needs no check, as on GitLab's classic-store DinD.
        self.assertEqual(publish("tag", "v1", env_extra={"STUB_CLASSIC_STORE": "1"}), [REPO + ":v1"])


class EmulationTests(unittest.TestCase):
    """ci/install-emulation.sh registers QEMU only for the platforms the host does not run."""

    def install(self, host_arch, platforms):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "docker-calls")
            stub = os.path.join(tmp, "docker")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$*" >> "$DOCKER_STUB_LOG"\n'
                        'if [ "$1" = version ]; then echo "$STUB_ARCH"; fi\n')
            os.chmod(stub, 0o755)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_LOG": log,
                   "STUB_ARCH": host_arch, "PLATFORMS": platforms}
            run = subprocess.run(["sh", str(ROOT / "ci" / "install-emulation.sh")], capture_output=True,
                                 text=True, env=env)
            calls = Path(log).read_text().splitlines() if os.path.exists(log) else []
        return run, [c for c in calls if c.startswith("run ")]

    def test_only_the_foreign_platform_is_registered_from_a_digest_pinned_image(self):
        for host, foreign in (("amd64", "arm64"), ("arm64", "amd64")):
            with self.subTest(host):
                run, [call] = self.install(host, "linux/amd64,linux/arm64")
                self.assertEqual(run.returncode, 0, run.stderr)
                words = call.split()
                self.assertIn("--privileged", words)
                self.assertEqual(option(call, "--platform"), "linux/" + host)
                self.assertEqual(words[-2:], ["--install", foreign])
                self.assertRegex(words[-3], r"^tonistiigi/binfmt:[^@]+@sha256:[0-9a-f]{64}$")

    def test_a_native_only_list_registers_nothing_and_an_unknown_one_fails(self):
        run, calls = self.install("amd64", "linux/amd64")
        self.assertEqual((run.returncode, calls), (0, []))
        run, calls = self.install("amd64", "linux/s390x")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(calls, [])


NODE = "/opt/code-intel/node/bin/node"


def code_intel_answers(changes=None):
    """What a passing index-and-query run prints: status, load line, then one answer per query.

    changes replaces answers by query number (1-based), or the status with key 0.
    """
    def at(path, line, **extra):
        return {"path": path, "line": line, "column": 1, **extra}
    main = "scip-python python fixture abc `py.pkg.app`/main()."
    enclosing = {"symbol": main, "range": {"path": "py/pkg/app.py", "line": 4, "column": 1}}
    status = {"state": "ready", "indexers": [{"language": l, "state": "ok"}
                                             for l in ("python", "typescript", "java", "go:gomod", "rust:rust")]}
    answers = {n: {"status": "ok", "symbol": "s", "results": [at(path, line)]}
               for n, (path, line) in enumerate([("py/pkg/util.py", 1), ("web/util.ts", 1), ("gomod/util.go", 3),
                                                 ("java/src/p/Util.java", 4), ("rust/src/lib.rs", 1)], 1)}
    answers[6] = {"status": "ok", "symbol": "s", "results": [at("py/pkg/app.py", 1),
                                                             at("py/pkg/app.py", 5, enclosing=enclosing)]}
    answers[7] = {"status": "ok", "symbol": main, "enclosing": enclosing}
    changes = dict(changes or {})
    status = changes.pop(0, status)
    answers.update(changes)
    lines = ["2026/12/02 00:00:00 a log line", json.dumps(status), json.dumps({"documents": 11, "status": ""})]
    lines += [json.dumps({"ms": 0.1, "result": answers[n]}) for n in sorted(answers)]
    return "\n".join(lines) + "\n"


class CodeIntelSmokeScriptTests(unittest.TestCase):
    """ci/smoke-code-intel.sh needs only Docker on the host, local or remote, and no image but
    the one under test: the fixture is streamed on stdin and the answers are checked by the
    image's own Node."""

    def run_smoke(self, env_extra, output=None):
        """The script's docker calls, each as (arguments, stdin bytes), the fixture's paths and the run.

        output, when given, is what the stub's index-and-query run prints, and the stub then runs
        the script's checker program with the host's node, so the script's verdict is real.
        """
        with tempfile.TemporaryDirectory() as tmp:
            calls = os.path.join(tmp, "calls")
            os.mkdir(calls)
            stub = os.path.join(tmp, "docker")
            with open(stub, "w") as f:
                # Each call's arguments NUL-separated (the in-container script spans lines) and its stdin.
                f.write('#!/bin/sh\nn=$(( $(ls "$DOCKER_STUB_CALLS" | wc -l) / 2 ))\n'
                        'printf "%s\\0" "$@" > "$DOCKER_STUB_CALLS/$n.args"\ncat > "$DOCKER_STUB_CALLS/$n.stdin"\n'
                        '[ -n "${DOCKER_STUB_OUTPUT:-}" ] || exit 0\n'
                        'case " $* " in\n'
                        '  *" --entrypoint NODE "*)\n'
                        '    while [ $# -gt 0 ] && [ "$1" != code-intel:local ]; do shift; done\n'
                        '    [ $# -gt 0 ] || { echo "stub: no image in the checker call" >&2; exit 2; }; shift\n'
                        '    exec node "$@" < "$DOCKER_STUB_CALLS/$n.stdin" ;;\n'
                        '  *) cat "$DOCKER_STUB_OUTPUT" ;;\n'
                        'esac\n'.replace("NODE", NODE))
            os.chmod(stub, 0o755)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_CALLS": calls, **env_extra}
            if output is not None:
                env["DOCKER_STUB_OUTPUT"] = os.path.join(tmp, "output")
                Path(env["DOCKER_STUB_OUTPUT"]).write_text(output)
            # Without output the stub only records the calls: the checker is not run.
            run = subprocess.run(["sh", str(ROOT / "ci" / "smoke-code-intel.sh"), "code-intel:local"],
                                 capture_output=True, text=True, env=env, timeout=60)
            result = []
            for n in range(len(os.listdir(calls)) // 2):
                result.append((Path(calls, "%d.args" % n).read_text().split("\0")[:-1],
                               Path(calls, "%d.stdin" % n).read_bytes()))
            with tarfile.open(os.path.join(calls, "0.stdin")) as archive:
                names = {n.removeprefix("./") for n in archive.getnames()} - {"", "."}
        self.run_result = run
        return result, names

    def test_the_fixture_is_streamed_not_mounted(self):
        calls, names = self.run_smoke({"SMOKE_PLATFORM": "linux/arm64", "SMOKE_PULL": "never"})
        words = calls[0][0]
        call = " ".join(words[:words.index("code-intel:local")])
        self.assertEqual(words[:2], ["run", "-i"])
        self.assertNotIn("-v", words)
        self.assertNotIn("--volume", words)
        self.assertNotIn("--mount", words)
        self.assertEqual((option(call, "--platform"), option(call, "--pull"), option(call, "--network")),
                         ("linux/arm64", "never", "none"))
        self.assertIn("--read-only", words)
        self.assertIn("tar -xf - -C /tmp/repo", words[words.index("code-intel:local") + 2])
        for path in ("py/pkg/app.py", "web/main.ts", "gomod/go.mod", "java/src/p/App.java",
                     "rust/Cargo.toml", "rust/build.rs", "rust/.cargo/config.toml", "rust/rust-analyzer.toml"):
            self.assertIn(path, names)
        self.assertFalse([n for n in names if os.path.basename(n).startswith("._")], names)

    def test_the_answers_are_checked_by_the_image_under_test(self):
        # No second image: a runner that can reach no registry still smoke-tests what it built.
        for env, platform, pull in (({}, None, "never"),
                                    ({"SMOKE_PLATFORM": "linux/arm64", "SMOKE_PULL": "never"}, "linux/arm64", "never")):
            with self.subTest(env=env):
                calls, _ = self.run_smoke(env)
                self.assertEqual(len(calls), 2)
                words, stdin = calls[1]
                self.assertEqual(words[:2], ["run", "-i"])
                image = words.index("code-intel:local")
                options = words[:image]
                self.assertEqual(options[options.index("--entrypoint") + 1], NODE)
                self.assertEqual(options[options.index("--pull") + 1], pull)
                self.assertEqual(options[options.index("--platform") + 1] if "--platform" in options else None,
                                 platform)
                self.assertEqual(options[options.index("--network") + 1], "none")
                self.assertIn("--read-only", options)
                self.assertEqual(words[image + 1], "-e")
                self.assertIn("JSON.parse", words[image + 2])
                self.assertEqual(stdin, b"\n")  # the index run's output, empty from the stub
                # Every call runs the image under test and nothing else.
                for call, _ in calls:
                    self.assertFalse([w for w in call if "python:" in w or "slim" in w], call)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the checker program")
    def test_the_checker_passes_good_answers_and_fails_each_wrong_one(self):
        self.run_smoke({}, output=code_intel_answers())
        self.assertEqual(self.run_result.returncode, 0, self.run_result.stderr)
        failing = {
            "an indexer failed": {0: {"state": "ready", "indexers": [{"language": "go:gomod", "state": "failed"}]}},
            "query 2": {2: {"status": "ok", "results": [{"path": "web/main.ts", "line": 1}]}},
            "query 5": {5: {"status": "not_indexed"}},
            "query 6": {6: {"status": "ok", "results": [{"path": "py/pkg/app.py", "line": 5}]}},
            "query 7": {7: {"status": "ok", "symbol": "other()."}},
        }
        for problem, changes in failing.items():
            with self.subTest(problem):
                self.run_smoke({}, output=code_intel_answers(changes))
                self.assertEqual(self.run_result.returncode, 1)
                self.assertIn("smoke-code-intel: " + problem, self.run_result.stderr)
        with self.subTest("missing answers"):
            self.run_smoke({}, output="\n".join(code_intel_answers().splitlines()[:-2]) + "\n")
            self.assertEqual(self.run_result.returncode, 1)
            self.assertIn("expected 7 answers, got 5", self.run_result.stderr)
        with self.subTest("no output"):
            self.run_smoke({}, output="")
            self.assertEqual(self.run_result.returncode, 1)

    def test_by_hand_it_uses_the_daemon_platform_and_a_local_image(self):
        calls, _ = self.run_smoke({})
        words = calls[0][0]
        self.assertNotIn("--platform", words)
        self.assertEqual(words[words.index("--pull") + 1], "never")


class SmokeScriptTests(unittest.TestCase):
    def run_smoke(self, env_extra):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "docker-calls")
            stub = os.path.join(tmp, "docker")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$*" >> "$DOCKER_STUB_LOG"\n'
                        'if [ "$1" = version ]; then echo arm64; fi\n')
            os.chmod(stub, 0o755)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_LOG": log, **env_extra}
            run = subprocess.run(["sh", str(ROOT / "ci" / "smoke-laya.sh"), "laya:local"], capture_output=True,
                                 text=True, env=env)
            calls = Path(log).read_text().splitlines()
        self.assertEqual(run.returncode, 0, run.stderr)
        [service] = [c for c in calls if c.startswith("run -d ")]
        [checker] = [c for c in calls if c.startswith("run -i ")]
        self.checker = checker
        return service

    def test_by_hand_it_keeps_the_amd64_default_and_may_pull(self):
        # A standalone call on an arm64 daemon (the stub reports arm64) still tests an existing
        # amd64-only image under emulation, as before arm64 images existed. CI passes its platform.
        service = self.run_smoke({})
        self.assertEqual((option(service, "--platform"), option(service, "--pull")), ("linux/amd64", "missing"))

    def test_the_publish_script_settings_win(self):
        service = self.run_smoke({"SMOKE_PLATFORM": "linux/amd64", "SMOKE_PULL": "never"})
        self.assertEqual((option(service, "--platform"), option(service, "--pull")), ("linux/amd64", "never"))

    def test_by_default_the_service_keeps_its_production_deadline(self):
        # The hosted pull-request runs answer in well under a second: they keep the service's own
        # default (no setting passed), so an image too slow for production fails there.
        service = self.run_smoke({})
        self.assertNotIn("LAYA_REQUEST_TIMEOUT_SECONDS", service)
        self.assertEqual(option(self.checker, "-e"), "LAYA_SMOKE_INFERENCE_SECONDS=")

    def test_a_longer_deadline_reaches_the_service_and_the_checker(self):
        # A CPU-limited runner took about 30 s for the classification, the production deadline.
        # The publish job sets a longer one through the service's own setting, on the smoke
        # run's container only, and the checker waits for that deadline rather than its own.
        service = self.run_smoke({"SMOKE_INFERENCE_SECONDS": "300"})
        self.assertEqual(option(service, "-e"), "LAYA_REQUEST_TIMEOUT_SECONDS=300")
        self.assertEqual(option(self.checker, "-e"), "LAYA_SMOKE_INFERENCE_SECONDS=300")

    def test_a_deadline_that_is_not_a_positive_whole_number_is_refused(self):
        for value in ("0", "-5", "30s", "007x", "1 2", "100000", "99999999999999999999"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                log = os.path.join(tmp, "docker-calls")
                stub = os.path.join(tmp, "docker")
                with open(stub, "w") as f:
                    f.write('#!/bin/sh\necho "$*" >> "$DOCKER_STUB_LOG"\n')
                os.chmod(stub, 0o755)
                env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "DOCKER_STUB_LOG": log,
                       "SMOKE_INFERENCE_SECONDS": value}
                run = subprocess.run(["sh", str(ROOT / "ci" / "smoke-laya.sh"), "laya:local"],
                                     capture_output=True, text=True, env=env)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("SMOKE_INFERENCE_SECONDS must be", run.stderr)
                self.assertFalse(os.path.exists(log), "no container may start")


class WorkflowTests(unittest.TestCase):
    def load(self, name):
        return yaml.safe_load((WORKFLOWS / name).read_text())

    def test_both_images_build_on_main_and_tags_and_queue(self):
        for name in IMAGE_WORKFLOWS:
            with self.subTest(name):
                workflow = self.load(name)
                self.assertEqual(workflow[True]["push"], {"branches": ["main"], "tags": ["**"]})
                self.assertNotIn("workflow_dispatch", workflow[True])
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                self.assertFalse(workflow["concurrency"]["cancel-in-progress"])
                self.assertIn("${{ github.ref }}", workflow["concurrency"]["group"])
                publish = workflow["jobs"]["publish"]
                self.assertEqual(publish["permissions"], {"contents": "read", "packages": "write"})

    def test_both_publish_jobs_default_to_amd64_and_take_the_platforms_from_the_variable(self):
        # Unset, IMAGE_PLATFORMS leaves the publish amd64-only, which a classic-store runner can
        # build; the owner opts into arm64 once the runner has the containerd image store.
        for name in IMAGE_WORKFLOWS:
            with self.subTest(name):
                publish = self.load(name)["jobs"]["publish"]
                self.assertEqual(publish["env"]["PLATFORMS"], "${{ vars.IMAGE_PLATFORMS || 'linux/amd64' }}")
                runs = [step.get("run", "") for step in publish["steps"]]
                emulation = next(i for i, r in enumerate(runs) if r.strip() == "ci/install-emulation.sh")
                build = next(i for i, r in enumerate(runs) if "ci/publish-image.sh" in r)
                self.assertLess(emulation, build)
                # The privileged emulation step runs before the registry login, without the token.
                self.assertNotIn("env", publish["steps"][emulation])

    def test_the_default_platform_publishes_on_a_classic_store_runner(self):
        # What the workflows pass with IMAGE_PLATFORMS unset: no store check, as before arm64.
        calls = []
        pushed = publish("branch", "main", calls, env_extra={"PLATFORMS": "linux/amd64", "STUB_CLASSIC_STORE": "1"})
        self.assertEqual(pushed, [REPO + ":sha-" + COMMIT, REPO + ":main", REPO + ":latest"])
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), "linux/amd64")
        self.assertEqual([c for c in calls if c.startswith("info ")], [])

    def test_the_variable_turns_on_both_platforms_and_needs_the_containerd_store(self):
        # The README's opt-in value, as the workflows pass it through. (The README is not in the
        # archive the in-image suite gets, so the value is not read from it here.)
        value = "linux/amd64,linux/arm64"
        calls = []
        publish("branch", "main", calls, env_extra={"PLATFORMS": value})
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), value)
        # Set without the store: the guard's error, and nothing built or pushed.
        run, calls = publish("tag", "v1", env_extra={"PLATFORMS": value, "STUB_CLASSIC_STORE": "1"}, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("containerd image store", run.stderr)
        self.assertEqual([c for c in calls if c.split()[0] in ("build", "push", "tag")], [])

    def test_the_scripts_the_workflows_run_directly_are_executable(self):
        for script in ("publish-image.sh", "install-emulation.sh", "smoke-laya.sh", "smoke-code-intel.sh"):
            with self.subTest(script):
                self.assertTrue(os.access(ROOT / "ci" / script, os.X_OK))

    def test_each_laya_pull_request_job_smoke_tests_the_platform_it_built(self):
        jobs = self.load("laya-container.yml")["jobs"]
        for name, platform in (("test", "linux/amd64"), ("test-arm64", "linux/arm64")):
            with self.subTest(name):
                [step] = [s for s in jobs[name]["steps"] if "run" in s]
                self.assertIn("docker build --platform %s " % platform, step["run"])
                self.assertEqual(step["env"], {"SMOKE_PLATFORM": platform})

    def test_laya_pull_requests_are_also_built_and_smoke_tested_natively_on_arm64(self):
        workflow = self.load("laya-container.yml")
        job = workflow["jobs"]["test-arm64"]
        self.assertEqual(job["if"], "github.event_name == 'pull_request'")
        self.assertEqual(job["runs-on"], "ubuntu-24.04-arm")
        self.assertNotIn("permissions", job)  # inherits contents: read only
        self.assertNotIn("secrets.", yaml.safe_dump(job))
        [step] = [s for s in job["steps"] if "run" in s]
        self.assertIn("docker build --platform linux/arm64 ", step["run"])
        self.assertEqual(step["env"], {"SMOKE_PLATFORM": "linux/arm64"})

    def test_a_pull_request_builds_and_tests_the_review_image_without_pushing(self):
        workflow = self.load("container.yml")
        self.assertIn("pull_request", workflow[True])
        job = workflow["jobs"]["test"]
        self.assertEqual(job["if"], "github.event_name == 'pull_request'")
        self.assertEqual(job["runs-on"], "ubuntu-latest")  # never the publishing runner
        self.assertNotIn("permissions", job)  # inherits contents: read only
        self.assertNotIn("secrets.", yaml.safe_dump(job))
        [step] = [s for s in job["steps"] if "run" in s]
        self.assertEqual(step["run"].strip(), "ci/publish-image.sh")
        self.assertEqual(step["env"]["CHECK_ONLY"], "1")
        self.assertEqual(step["env"]["PLATFORMS"], "linux/amd64")
        # Only pushes to main and tags reach the job that holds packages: write.
        self.assertEqual(workflow["jobs"]["publish"]["if"], "github.event_name == 'push'")

    def test_a_pull_request_also_checks_arm64_whenever_publishing_targets_it(self):
        workflow = self.load("container.yml")
        amd64, arm64 = workflow["jobs"]["test"], workflow["jobs"]["test-arm64"]
        self.assertEqual(arm64["if"],
                         "github.event_name == 'pull_request' && contains(vars.IMAGE_PLATFORMS, 'linux/arm64')")
        self.assertEqual(arm64["runs-on"], "ubuntu-24.04-arm")  # native, no emulation
        self.assertNotIn("permissions", arm64)
        self.assertNotIn("secrets.", yaml.safe_dump(arm64))
        [a], [b] = ([s for s in job["steps"] if "run" in s] for job in (amd64, arm64))
        self.assertEqual(b["run"], a["run"])
        self.assertEqual(b["env"], {**a["env"], "PLATFORMS": "linux/arm64"})

    def test_each_code_intel_pull_request_job_smoke_tests_the_platform_it_built(self):
        workflow = self.load("code-intel-container.yml")
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow[True]), {"push", "pull_request"})
        paths = workflow[True]["pull_request"]["paths"]
        for path in ("code-intel/**", "ci/publish-image.sh", "ci/smoke-code-intel.sh",
                     ".github/workflows/code-intel-container.yml"):
            self.assertIn(path, paths)
        jobs = workflow["jobs"]
        for name, platform, runner in (("test", "linux/amd64", "ubuntu-latest"),
                                       ("test-arm64", "linux/arm64", "ubuntu-24.04-arm")):
            with self.subTest(name):
                job = jobs[name]
                # Hosted runners with the read-only token: pull request code never reaches the
                # publishing runner or packages: write.
                self.assertEqual(job["if"], "github.event_name == 'pull_request'")
                self.assertEqual(job["runs-on"], runner)
                self.assertNotIn("permissions", job)
                self.assertNotIn("secrets.", yaml.safe_dump(job))
                [step] = [s for s in job["steps"] if "run" in s]
                self.assertIn("docker build --platform %s -t code-intel:pr code-intel\n" % platform, step["run"])
                self.assertIn("ci/smoke-code-intel.sh code-intel:pr", step["run"])
                self.assertEqual(step["env"], {"SMOKE_PLATFORM": platform})

    def test_code_intel_publishes_through_publish_image_sh_like_the_reviewer(self):
        code_intel, reviewer = self.load("code-intel-container.yml"), self.load("container.yml")
        self.assertEqual(code_intel["jobs"]["publish"]["if"], "github.event_name == 'push'")
        self.assertEqual(code_intel["jobs"]["publish"]["runs-on"], reviewer["jobs"]["publish"]["runs-on"])
        step = lambda wf: next(s for s in wf["jobs"]["publish"]["steps"] if "ci/publish-image.sh" in s.get("run", ""))
        code_intel_step, reviewer_step = step(code_intel), step(reviewer)
        extra = {"BUILD_CONTEXT": "code-intel", "RUN_SUITE": "0", "SMOKE_TEST": "ci/smoke-code-intel.sh"}
        self.assertEqual(code_intel_step["env"], {**reviewer_step["env"], **extra})
        self.assertEqual(code_intel_step["run"].replace('${GITHUB_REPOSITORY,,}-code-intel"', '${GITHUB_REPOSITORY,,}"'),
                         reviewer_step["run"])
        # Its own concurrency group: queued code-intel runs never replace a pending reviewer or
        # Laya run. (On one shared runner the jobs still wait for each other.)
        groups = {self.load(name)["concurrency"]["group"] for name in IMAGE_WORKFLOWS}
        self.assertEqual(len(groups), len(IMAGE_WORKFLOWS))

    def test_no_promotion_workflows_remain(self):
        self.assertFalse((WORKFLOWS / "promote-release.yml").exists())
        self.assertFalse((WORKFLOWS / "release-tag.yml").exists())
        self.assertNotIn("PUBLISH_MODE", SCRIPT.read_text())

    def test_ci_streams_the_workflow_files_these_tests_read(self):
        script = SCRIPT.read_text()
        archive = script[script.index("tar "):script.index("docker run -i")]
        self.assertRegex(archive, r"\s\.github/workflows\s", "the whole directory, not one file")
        # tests/test_image_platforms.py, tests/test_trusted.py, tests/test_suite_audit.py and the emulation
        # tests read these.
        for path in ("Dockerfile", "laya-service/Dockerfile", "ci/install-emulation.sh", "ci/smoke-laya.sh",
                     "compose.yaml", "compose.shepherd.yaml", "ci/trusted.py", ".gitignore", ".dockerignore",
                     ".env.example", "AGENTS.md", "CONTRIBUTING.md", "README.md", "compose.trusted.yaml",
                     "ci/smoke-code-intel.sh", "ci/suite-audit.py"):
            self.assertRegex(archive, r"\s%s\s" % re.escape(path))


class CheckOnlyTests(unittest.TestCase):
    def test_check_only_builds_and_runs_the_suite_and_pushes_nothing(self):
        calls = []
        pushed = publish("pull_request", "7/merge", calls, cwd=str(ROOT),
                         env_extra={"CHECK_ONLY": "1", "RUN_SUITE": "1", "PLATFORMS": "linux/amd64"})
        self.assertEqual(pushed, [])
        self.assertEqual([c for c in calls if c.split()[0] in ("tag", "push", "login")], [])
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertIn(REPO + ":check-" + COMMIT, build)
        runs = [c for c in calls if c.startswith("run ")]
        self.assertTrue(runs and all("--network none" in c for c in runs))
        self.assertTrue(any("unittest discover" in c for c in runs))

    def test_the_suite_in_the_image_is_not_verbose(self):
        # One line per test filled the publish log; a failure still prints in full without -v.
        calls = []
        publish("pull_request", "7/merge", calls, cwd=str(ROOT),
                env_extra={"CHECK_ONLY": "1", "RUN_SUITE": "1", "PLATFORMS": "linux/amd64"})
        [run] = [c for c in calls if c.startswith("run ")]
        self.assertIn("python -m unittest discover -s /tmp/reviewer-tests/tests", run)
        self.assertNotRegex(run, r"unittest discover[^']* -v\b")

    def test_a_check_may_build_arm64_alone_but_a_publish_may_not(self):
        calls = []
        self.assertEqual(publish("pull_request", "7/merge", calls,
                                 env_extra={"CHECK_ONLY": "1", "PLATFORMS": "linux/arm64"}), [])
        [build] = [c for c in calls if c.startswith("build ")]
        self.assertEqual(option(build, "--platform"), "linux/arm64")
        run, calls = publish("branch", "main", env_extra={"PLATFORMS": "linux/arm64"}, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("must include linux/amd64", run.stderr)
        self.assertEqual([c for c in calls if c.split()[0] in ("build", "push")], [])

    def test_without_check_only_a_pull_request_ref_builds_nothing(self):
        calls = []
        self.assertEqual(publish("pull_request", "7/merge", calls), [])
        self.assertEqual([c for c in calls if c.startswith("build ")], [])


if __name__ == "__main__":
    unittest.main()
