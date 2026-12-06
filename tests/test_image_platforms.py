"""Both Dockerfiles build for linux/amd64 and linux/arm64, with a pinned digest per architecture.

CI streams the two Dockerfiles next to the tests (ci/publish-image.sh).
"""
import os
import platform
import re
import shutil
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHES = ["amd64", "arm64"]


def instructions(path):
    """The Dockerfile's instructions, continuation lines joined and comments dropped."""
    lines = [l for l in path.read_text().splitlines() if not l.lstrip().startswith("#")]
    return [i.strip() for i in re.sub(r"\\\n", " ", "\n".join(lines)).splitlines() if i.strip()]


def stages(path):
    """(FROM line, instructions) per build stage."""
    result = []
    for instruction in instructions(path):
        if instruction.startswith("FROM "):
            result.append((instruction, []))
        elif result:
            result[-1][1].append(instruction)
    return result


def arch_cases(run):
    """{arch: {variable: value}} for each `case "$TARGETARCH" in` in one RUN instruction."""
    cases = []
    for body in re.findall(r'case "\$TARGETARCH" in (.*?) esac', run):
        arms = {}
        for arch, assignments in re.findall(r"(\S+)\) (.*?) ;;", body):
            arms[arch] = dict(re.findall(r"(\w+)=(\S+)", assignments))
        cases.append(arms)
    return cases


class ReviewerImageTests(unittest.TestCase):
    def setUp(self):
        self.stages = stages(ROOT / "Dockerfile")
        self.final = self.stages[-1][1]

    def test_the_build_accepts_amd64_and_arm64_only(self):
        [guard] = [i for i in self.final if "Assay release requires" in i]
        self.assertIn('case "$TARGETARCH" in amd64|arm64) ;;', guard)
        self.assertIn("exit 1", guard)
        self.assertNotIn('test "$TARGETARCH" = amd64', "\n".join(self.final))

    def test_every_download_has_an_upstream_sha256_for_each_architecture(self):
        downloads = [i for i in self.final if i.startswith("RUN ") and "curl -f" in i]
        self.assertEqual(len(downloads), 2, "hadolint and zizmor, then the Cursor agent CLI")
        for run in downloads:
            with self.subTest(run[:60]):
                [arms] = arch_cases(run)
                self.assertEqual(sorted(arms), ARCHES)
                self.assertEqual(arms["amd64"].keys(), arms["arm64"].keys())
                digests = [k for k in arms["amd64"] if k.endswith("_sha256")]
                self.assertTrue(digests)
                for arch in ARCHES:
                    for key in digests:
                        self.assertRegex(arms[arch][key], r"^[0-9a-f]{64}$")
                self.assertNotEqual([arms["amd64"][k] for k in digests], [arms["arm64"][k] for k in digests])
                # Each fetched file is checked: as many sha256sum -c as curl, and no
                # architecture-specific name outside the case.
                self.assertEqual(run.count("curl -f"), run.count("sha256sum -c"))
                outside = re.sub(r'case "\$TARGETARCH" in .*? esac', "", run)
                self.assertNotRegex(outside, r"x86_64|aarch64|/x64/|linux-arm64")

    def test_the_cursor_agent_digests_are_the_ones_cursor_publishes(self):
        # downloads.cursor.com/lab/<version>/linux/<arch>/agent-cli-package.tar.gz.sha256
        [run] = [i for i in self.final if "agent-cli-package.tar.gz" in i]
        [arms] = arch_cases(run)
        self.assertEqual({a: arms[a]["cursor_arch"] for a in ARCHES}, {"amd64": "x64", "arm64": "arm64"})
        self.assertEqual(arms["arm64"]["cursor_sha256"],
                         "7b7dd0020fb9a2a9e1e7e3f39e2f9f512d1dd9577174ecda8aa82ac31dbc9565")

    def test_go_stages_on_the_build_host_compile_for_the_target(self):
        # A build-host stage that forgot GOARCH would put build-host binaries in the arm64 image.
        cross = [(line, body) for line, body in self.stages if "--platform=$BUILDPLATFORM" in line]
        self.assertEqual(len(cross), 2)
        for line, body in cross:
            with self.subTest(line):
                self.assertIn("golang:", line)
                env = " ".join(i for i in body if i.startswith("ENV "))
                self.assertIn("GOOS=$TARGETOS", env)
                self.assertIn("GOARCH=$TARGETARCH", env)
                self.assertIn("ARG TARGETOS TARGETARCH", body)
        # Every other stage runs on the target platform.
        for line, _ in self.stages:
            if "--platform=" in line:
                self.assertIn("--platform=$BUILDPLATFORM", line)


# ELF e_machine values: the architecture a binary was built for.
ELF_MACHINE = {"x86_64": 0x3E, "aarch64": 0xB7}
SHIPPED = ["git", "git-sync", "hadolint", "zizmor", "ty", "qualgen", "pr-agent-forge", "osv-scanner",
           "actionlint", "node", "uv", "haproxy", "shellcheck"]


class ShippedBinaryTests(unittest.TestCase):
    """In the image: every shipped tool is built for the platform the image runs as.

    Under QEMU an image of the wrong architecture's binaries would still run, so the suite on
    each platform checks the ELF header rather than relying on the tools starting.
    """

    def setUp(self):
        if not Path("/opt/reviewer/build-info.json").exists():
            self.skipTest("runs inside the published image")
        self.machine = ELF_MACHINE[platform.machine()]

    def assertBuiltForThisMachine(self, path):
        with open(os.path.realpath(path), "rb") as f:
            header = f.read(20)
        self.assertEqual(header[:4], b"\x7fELF", path)
        self.assertEqual(int.from_bytes(header[18:20], "little"), self.machine, path)

    def test_every_shipped_binary_matches_the_running_architecture(self):
        for name in SHIPPED:
            with self.subTest(name):
                path = shutil.which(name)
                self.assertIsNotNone(path, name + " is not on PATH")
                self.assertBuiltForThisMachine(path)

    def test_the_provider_clis_native_executables_match_too(self):
        # Their commands are scripts or wrappers; check what they run. Some bundles also carry
        # other platforms' prebuilds they never load, so this names the executables, not a scan.
        claude = shutil.which("claude")
        cursor = shutil.which("cursor-agent")
        self.assertIsNotNone(claude)
        self.assertIsNotNone(cursor)
        codex = sorted(Path("/opt/model-clis/node_modules/@openai").glob("codex-linux-*/vendor/*/bin/codex"))
        self.assertEqual(len(codex), 1, codex)
        cursor_dir = Path(os.path.realpath(cursor)).parent
        for path in (claude, codex[0], cursor_dir / "node", cursor_dir / "rg"):
            with self.subTest(str(path)):
                self.assertBuiltForThisMachine(path)


class ComposePlatformTests(unittest.TestCase):
    """Compose requests linux/amd64 unless REVIEW_PLATFORM says otherwise, so an arm64 host can
    still pull an amd64-only REVIEW_IMAGE and run it under emulation."""

    def test_every_compose_file_defaults_to_amd64_and_takes_review_platform(self):
        for name in ("compose.yaml", "compose.shepherd.yaml"):
            with self.subTest(name):
                text = (ROOT / name).read_text()
                platforms = re.findall(r"^\s*platform:\s*(.+?)\s*$", text, re.M)
                self.assertTrue(platforms, "no platform: line")
                self.assertEqual(set(platforms), {"${REVIEW_PLATFORM:-linux/amd64}"})


class LayaImageTests(unittest.TestCase):
    def setUp(self):
        self.stages = {line.split()[-1]: (line, body) for line, body in stages(ROOT / "laya-service" / "Dockerfile")[:-1]}
        self.final = stages(ROOT / "laya-service" / "Dockerfile")[-1]

    def test_the_export_runs_once_on_the_build_host(self):
        self.assertIn("--platform=$BUILDPLATFORM", self.stages["export"][0])

    def test_onnx_runtime_and_the_service_are_built_for_the_target(self):
        for name in ("ort", "build"):
            self.assertNotIn("--platform=", self.stages[name][0])
        line, body = self.final
        self.assertRegex(line, r"@sha256:[0-9a-f]{64}$")
        self.assertIn("COPY --from=ort /ort/ /opt/laya/lib/", body)
        self.assertFalse([i for i in body if i.startswith("COPY --from=export /ort")])
        [install] = [i for i in self.stages["ort"][1] if "pip install" in i]
        for flag in ("--require-hashes", "--only-binary=:all:", "--no-deps"):
            self.assertIn(flag, install)


if __name__ == "__main__":
    unittest.main()
