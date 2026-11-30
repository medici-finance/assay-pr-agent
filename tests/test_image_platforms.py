"""Both Dockerfiles build for linux/amd64 and linux/arm64, with a pinned digest per architecture.

CI streams the two Dockerfiles next to the tests (ci/publish-image.sh).
"""
import re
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
