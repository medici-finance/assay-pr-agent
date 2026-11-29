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
IMAGE = "ghcr.io/medici-finance/assay-pr-agent-laya"


def laya_section(readme):
    """The "## Laya classification service" section of k8s/README.md, to the next ## or the end."""
    start = readme.index("## Laya classification service")
    end = readme.find("\n## ", start + 1)
    return readme[start:] if end < 0 else readme[start:end]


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

    def test_the_image_is_pinned_in_one_place_by_kustomize(self):
        # The Kustomization's images: entry is the only pin: kustomize sets the structured field
        # (never a comment), and a moving tag such as :main would leave the pod template
        # unchanged after a publish, so a reapply would roll nothing out.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        # deployment.yaml carries a tag that is never published, so an apply -f instead of -k
        # fails visibly (ImagePullBackOff) rather than running a cached :latest.
        self.assertEqual(container["image"], IMAGE + ":set-by-kustomization")
        self.assertEqual(container["imagePullPolicy"], "IfNotPresent")
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        [image] = kustomization["images"]
        self.assertEqual(image["name"], IMAGE)
        self.assertRegex(image.get("newTag", ""), r"^sha-[0-9a-f]{40}$")

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl renders the Kustomization")
    def test_the_rendered_deployment_runs_the_pinned_build(self):
        rendered = subprocess.run(["kubectl", "kustomize", str(LAYA)], check=True,
                                  capture_output=True, text=True).stdout
        [deployment] = [d for d in yaml.safe_load_all(rendered) if d and d["kind"] == "Deployment"]
        tag = yaml.safe_load((LAYA / "kustomization.yaml").read_text())["images"][0]["newTag"]
        self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["image"],
                         "%s:%s" % (IMAGE, tag))

    def test_the_readme_rollout_uses_kustomize_not_text_edits(self):
        readme = (LAYA.parent / "README.md").read_text()
        block = re.search(r"```sh\n(  \(cd k8s/laya && kustomize edit .*?)  ```", readme, re.S)
        self.assertIsNotNone(block, "rollout block not found in k8s/README.md")
        lines = textwrap.dedent(block.group(1)).splitlines()
        # Run from the repository root and stay there, like every other block in the section.
        self.assertRegex(lines[0], r"^\(cd k8s/laya && kustomize edit set image %s:sha-[0-9a-f]{40}\)$"
                         % re.escape(IMAGE))
        self.assertEqual(lines[1:], ["kubectl apply -k k8s/laya"])
        section = laya_section(readme)
        for block in re.findall(r"```sh\n(.*?)```", section, re.S):
            self.assertNotRegex(block, r"\bsed\b|\.bak\b", "text edits of the manifests in a pasted block")

    @unittest.skipUnless(shutil.which("kustomize"), "the standalone kustomize binary edits the pin")
    def test_the_readme_kustomize_edit_moves_the_pin(self):
        readme = (LAYA.parent / "README.md").read_text()
        match = re.search(r"^  \(cd k8s/laya && (kustomize edit set image [^)\s]+)\)$", readme, re.M)
        self.assertIsNotNone(match, "the documented kustomize edit line is missing from k8s/README.md")
        edit = match.group(1).split()
        target = "sha-0123456789abcdef0123456789abcdef01234567"
        edit[-1] = "%s:%s" % (IMAGE, target)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp, "laya")
            shutil.copytree(LAYA, copy)
            subprocess.run(edit, cwd=copy, check=True, capture_output=True)
            text = (copy / "kustomization.yaml").read_text()
        [image] = yaml.safe_load(text)["images"]
        self.assertEqual(image, {"name": IMAGE, "newTag": target})
        # The documented on/off switch for the pre-DNAT component is a comment; the edit must
        # keep it.
        self.assertIn("# components:\n#   - components/pre-dnat-egress\n", text)

    def test_the_laya_shell_blocks_carry_no_comments(self):
        # zsh, by default, does not treat # as a comment at the prompt: a pasted COMMIT=<sha> # ...
        # line runs a command named #, and a trailing comment becomes extra arguments.
        readme = (LAYA.parent / "README.md").read_text()
        section = laya_section(readme)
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
