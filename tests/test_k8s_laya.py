"""The Laya example deployment: unauthenticated, so the policy is its only access control.

CI streams `k8s/` next to the tests.
"""
import ipaddress
import re
import textwrap
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

LAYA = Path(__file__).resolve().parent.parent / "k8s" / "laya"
PRE_DNAT = LAYA / "components" / "pre-dnat-egress"


def documents():
    for path in sorted(LAYA.glob("*.yaml")):
        if path.name == "kustomization.yaml":
            continue
        for document in yaml.safe_load_all(path.read_text()):
            if document:
                yield document


class LayaManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = list(documents())
        cls.policies = {d["metadata"]["name"]: d for d in cls.docs if d["kind"] == "NetworkPolicy"}
        cls.deployment = next(d for d in cls.docs if d["kind"] == "Deployment")
        cls.service = next(d for d in cls.docs if d["kind"] == "Service")

    def test_kustomization_lists_every_manifest_and_sets_the_namespace(self):
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        self.assertEqual(kustomization["namespace"], "pr-agent")
        self.assertEqual(sorted(kustomization["resources"]),
                         sorted(p.name for p in LAYA.glob("*.yaml") if p.name != "kustomization.yaml"))

    def test_ingress_only_from_the_namespace_on_the_service_port_and_no_egress(self):
        policy = self.policies["laya"]["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "laya"}})
        self.assertEqual(sorted(policy["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(policy["egress"], [])
        self.assertEqual(policy["ingress"], [{"from": [{"podSelector": {}}],
                                              "ports": [{"protocol": "TCP", "port": 8080}]}])

    def test_the_base_lets_the_reviewer_pods_reach_the_laya_pods_only(self):
        # Identity-based CNIs (Cilium, Calico) match the laya pods after Service DNAT. The base
        # names the pods only, and pins no ClusterIP: clusterIP is immutable on an existing
        # Service and must lie in the cluster's own Service range.
        policy = self.policies["pr-agent-to-laya"]["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "pr-agent"}})
        self.assertEqual(policy["policyTypes"], ["Egress"])
        self.assertEqual(policy["egress"], [{
            "to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "laya"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}]}])
        self.assertNotIn("clusterIP", self.service["spec"])

    def test_the_pre_dnat_component_adds_one_clusterip_rule(self):
        # For a CNI that applies egress before DNAT, the optional component admits laya's
        # ClusterIP as a /32, on the laya port only; the operator fills in the address.
        component = PRE_DNAT / "kustomization.yaml"
        kustomization = yaml.safe_load(component.read_text())
        self.assertEqual(kustomization["kind"], "Component")
        self.assertEqual(kustomization["apiVersion"], "kustomize.config.k8s.io/v1alpha1")
        docs = [d for name in kustomization["resources"]
                for d in yaml.safe_load_all((PRE_DNAT / name).read_text()) if d]
        [policy] = docs
        self.assertEqual(policy["kind"], "NetworkPolicy")
        # A label a one-line delete (or an apply --prune -l) can find it by: the policy outlives
        # the component and the Service unless it is removed explicitly.
        self.assertEqual(policy["metadata"]["labels"], {"app.kubernetes.io/component": "laya-pre-dnat-egress"})
        spec = policy["spec"]
        self.assertEqual(spec["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "pr-agent"}})
        self.assertEqual(spec["policyTypes"], ["Egress"])
        [rule] = spec["egress"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 8080}])
        self.assertGreaterEqual(len(rule["to"]), 1)
        # One entry per ClusterIP (two on a dual-stack Service). Each is either the shipped
        # placeholder, which is not an address (so enabling the component unfilled fails at
        # apply time instead of admitting nothing in silence), or one address an operator
        # filled in: /32 for IPv4, /128 for IPv6, never a range.
        for to in rule["to"]:
            self.assertEqual(list(to), ["ipBlock"])
            self.assertNotIn("except", to["ipBlock"])
            address, _, prefix = to["ipBlock"]["cidr"].partition("/")
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError:
                self.assertEqual(to["ipBlock"]["cidr"], "SET-LAYA-CLUSTERIP/32")
            else:
                self.assertEqual(prefix, str(parsed.max_prefixlen), "a single address, not a range")

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl renders the component")
    def test_enabling_the_component_as_documented_renders_both_rules(self):
        # The documented switch: uncomment the components entry in k8s/laya/kustomization.yaml.
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp, "laya")
            shutil.copytree(LAYA, copy)
            text = (copy / "kustomization.yaml").read_text()
            enabled = text.replace("# components:\n#   - components/pre-dnat-egress\n",
                                   "components:\n  - components/pre-dnat-egress\n")
            self.assertNotEqual(enabled, text, "the commented components entry is missing")
            (copy / "kustomization.yaml").write_text(enabled)
            rendered = subprocess.run(["kubectl", "kustomize", str(copy)],
                                      check=True, capture_output=True, text=True).stdout
        policies = {d["metadata"]["name"]: d for d in yaml.safe_load_all(rendered)
                    if d and d["kind"] == "NetworkPolicy"}
        self.assertEqual(set(policies), {"laya", "pr-agent-to-laya", "pr-agent-to-laya-clusterip"})
        self.assertEqual(policies["pr-agent-to-laya-clusterip"]["metadata"]["namespace"], "pr-agent")

    def test_service_port_matches_the_container(self):
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["ports"], [{"name": "http", "containerPort": 8080}])
        self.assertEqual(self.service["spec"]["ports"], [{"name": "http", "port": 8080, "targetPort": "http"}])
        self.assertEqual(self.service["spec"]["type"], "ClusterIP")

    def test_restricted_pod_security(self):
        pod = self.deployment["spec"]["template"]["spec"]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertNotEqual(pod["securityContext"]["runAsUser"], 0)
        self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertFalse(pod["automountServiceAccountToken"])
        for container in pod["containers"]:
            context = container["securityContext"]
            self.assertFalse(context["allowPrivilegeEscalation"])
            self.assertTrue(context["readOnlyRootFilesystem"])
            self.assertEqual(context["capabilities"], {"drop": ["ALL"]})
            self.assertEqual(container["livenessProbe"]["httpGet"]["path"], "/healthz")
            self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/readyz")
            self.assertIn("limits", container["resources"])

    def test_the_image_is_pinned_to_an_immutable_reference(self):
        # A moving tag such as :main leaves the pod template unchanged after a publish, so a
        # reapply rolls nothing out. The Kustomization pins the published sha-<commit> tag.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        name, _, tag = container["image"].rpartition(":")
        self.assertEqual(name, "ghcr.io/medici-finance/assay-pr-agent-laya")
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        [image] = kustomization["images"]
        self.assertEqual(image["name"], name)
        self.assertRegex(image.get("newTag", ""), r"^sha-[0-9a-f]{40}$")
        self.assertEqual(tag, image["newTag"], "a plain kubectl apply of deployment.yaml pins the same build")
        self.assertEqual(container["imagePullPolicy"], "IfNotPresent")

    def test_the_readme_rollout_commands_run_as_written(self):
        # The documented update, run in a copy of k8s/laya with a stub kubectl: it must parse as
        # shell (no <placeholder> that sh reads as a redirection), move the tag in both
        # kustomization.yaml and deployment.yaml to the commit it names, then apply once.
        readme = (LAYA.parent / "README.md").read_text()
        block = re.search(r"```sh\n(  \(\n    cd k8s/laya .*?)  ```", readme, re.S)
        self.assertIsNotNone(block, "rollout block not found in k8s/README.md")
        script = textwrap.dedent(block.group(1))
        self.assertNotIn("<", script, "a <placeholder> is a redirection in sh")
        commit = re.search(r"^\s*COMMIT=([0-9a-f]{40})\b", script, re.M)
        self.assertIsNotNone(commit, "the block defines COMMIT=<40-hex sha> once")
        self.assertEqual(script.count("COMMIT="), 1)
        # Roll to a sha other than the pinned one, so an unchanged deployment.yaml cannot pass.
        pinned = yaml.safe_load((LAYA / "kustomization.yaml").read_text())["images"][0]["newTag"]
        target = "0123456789abcdef0123456789abcdef01234567"
        self.assertNotEqual("sha-" + target, pinned)
        script = script.replace(commit.group(1), target)
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(LAYA, Path(tmp, "k8s", "laya"))
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            log = Path(tmp, "calls")
            stub = bin_dir / "kubectl"
            stub.write_text('#!/bin/sh\necho "kubectl $*" >> %s\n' % log)
            stub.chmod(0o755)
            subprocess.run(["sh", "-ec", script], cwd=tmp, check=True,
                           env={"PATH": "%s:/usr/bin:/bin" % bin_dir})
            image = "ghcr.io/medici-finance/assay-pr-agent-laya:sha-" + target
            deployment = Path(tmp, "k8s", "laya", "deployment.yaml").read_text()
            self.assertIn(image, deployment)
            self.assertNotIn(pinned, deployment)
            moved = yaml.safe_load(Path(tmp, "k8s", "laya", "kustomization.yaml").read_text())
            self.assertEqual(moved["images"][0]["newTag"], "sha-" + target)
            calls = log.read_text().splitlines()
        self.assertEqual(calls, ["kubectl apply -k ."])

    def rollout(self, tmp, edit=None, commit=None, cwd=None):
        """Run the README rollout block in a copy of k8s/laya with a stub kubectl, under plain sh
        (as pasted into an interactive shell: no set -e). Returns the run, the kubectl calls and
        the file contents before and after."""
        readme = (LAYA.parent / "README.md").read_text()
        script = textwrap.dedent(re.search(r"```sh\n(  \(\n    cd k8s/laya .*?)  ```", readme, re.S).group(1))
        documented = re.search(r"^\s*COMMIT=([0-9a-f]{40})", script, re.M).group(1)
        script = script.replace(documented, commit)
        laya = Path(tmp, "k8s", "laya")
        shutil.copytree(LAYA, laya)
        if edit:
            edit(laya)
        names = ("kustomization.yaml", "deployment.yaml")
        before = {n: (laya / n).read_text() for n in names}
        bin_dir = Path(tmp, "bin")
        bin_dir.mkdir()
        log = Path(tmp, "calls")
        (bin_dir / "kubectl").write_text('#!/bin/sh\necho "kubectl $*" >> %s\n' % log)
        (bin_dir / "kubectl").chmod(0o755)
        run = subprocess.run(["sh", "-c", script], cwd=cwd or tmp, capture_output=True, text=True,
                             env={"PATH": "%s:/usr/bin:/bin" % bin_dir})
        after = {n: (laya / n).read_text() for n in names}
        leftovers = sorted(p.name for p in laya.glob("*.bak"))
        return run, (log.read_text().splitlines() if log.exists() else []), before, after, leftovers

    def test_the_readme_rollout_stops_when_a_file_does_not_change(self):
        # If either substitution ever stops matching, the block must not apply (kubectl apply -k
        # would roll out whatever tag kustomization.yaml holds), must say so, must put both files
        # back as they were and must end non-zero. The target is a sha other than the pinned one,
        # so the file that did match really changed before the guard restored it.
        target = "0123456789abcdef0123456789abcdef01234567"
        for name in ("deployment.yaml", "kustomization.yaml"):
            def unpin(laya, name=name):
                path = laya / name
                path.write_text(re.sub(r"sha-[0-9a-f]{40}", "main", path.read_text()))
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                run, calls, before, after, leftovers = self.rollout(tmp, unpin, target)
                self.assertEqual(calls, [], "kubectl apply ran with %s unchanged" % name)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("nothing applied", run.stderr)
                self.assertEqual(after, before, "both files restored from the .bak copies")
                self.assertEqual(leftovers, [])

    def test_the_readme_rollout_from_the_wrong_directory_stops_cleanly(self):
        # Pasted anywhere but the repository root, the cd fails: the block must stop there,
        # non-zero, without claiming it restored files it never touched. It runs in a subshell,
        # so a successful run does not leave the caller's shell inside k8s/laya either.
        commit = "0123456789abcdef0123456789abcdef01234567"
        with tempfile.TemporaryDirectory() as tmp:
            run, calls, before, after, leftovers = self.rollout(tmp, commit=commit, cwd=Path(tmp, "k8s"))
            self.assertEqual(calls, [])
            self.assertNotEqual(run.returncode, 0)
            self.assertNotIn("restored", run.stderr)
            self.assertEqual(after, before)
        readme = (LAYA.parent / "README.md").read_text()
        self.assertRegex(readme, r"```sh\n  \(\n    cd k8s/laya \|\| exit 1\n")

    def test_the_readme_rollout_refuses_a_short_or_uppercase_sha(self):
        # Every publish pushes sha-<full lowercase commit>; any other spelling names a tag that
        # does not exist, and the rollout would stall in ImagePullBackOff.
        commit = "0123456789abcdef0123456789abcdef01234567"
        for bad in (commit[:7], commit.upper(), commit + "0"):
            with self.subTest(bad), tempfile.TemporaryDirectory() as tmp:
                run, calls, before, after, leftovers = self.rollout(tmp, commit=bad)
                self.assertEqual(calls, [], "kubectl apply ran for COMMIT=%s" % bad)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("full 40-character lowercase sha", run.stderr)
                self.assertEqual(after, before)
                self.assertEqual(leftovers, [])

    def test_the_laya_shell_blocks_carry_no_comments(self):
        # zsh, by default, does not treat # as a comment at the prompt: a pasted COMMIT=<sha> # ...
        # line runs a command named #, and a trailing comment becomes extra arguments.
        readme = (LAYA.parent / "README.md").read_text()
        section = readme[readme.index("## Laya classification service"):]
        section = section[:section.index("\n## ", 1)]
        blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
        self.assertGreaterEqual(len(blocks), 3)
        for block in blocks:
            for line in textwrap.dedent(block).splitlines():
                self.assertNotRegex(line, r"(^|\s)#", "comment in a pasted shell block: %r" % line)

    def test_pods_land_on_amd64_nodes_only(self):
        # The image is published for linux/amd64 only.
        pod = self.deployment["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/arch": "amd64"})

    def test_grace_period_covers_the_drain_and_the_longest_request(self):
        # laya-service/main.go: 5 s drain, then Shutdown waits for a request of up to
        # 10 s body read + slot wait + inference (each LAYA_REQUEST_TIMEOUT_SECONDS) + 5 s.
        pod = self.deployment["spec"]["template"]["spec"]
        env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
        timeout = int(env.get("LAYA_REQUEST_TIMEOUT_SECONDS", "30"))
        self.assertGreater(pod["terminationGracePeriodSeconds"], 5 + 10 + 2 * timeout + 5)

    def test_a_model_load_that_never_finishes_restarts_the_pod(self):
        # Liveness on /healthz passes while the model loads; the startup probe on /readyz bounds
        # the load, and the kubelet restarts the container when it runs out.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        probe = container["startupProbe"]
        self.assertEqual(probe["httpGet"]["path"], "/readyz")
        self.assertLessEqual(probe["periodSeconds"] * probe["failureThreshold"], 300)


if __name__ == "__main__":
    unittest.main()
