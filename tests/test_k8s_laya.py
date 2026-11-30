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
IMAGE = "ghcr.io/medici-finance/assay-pr-agent-laya"


def laya_section(readme):
    """The "## Laya classification service" section of k8s/README.md, to the next ## or the end."""
    start = readme.index("## Laya classification service")
    end = readme.find("\n## ", start + 1)
    return readme[start:] if end < 0 else readme[start:end]
# Applied on its own, after the service: not in kustomization.yaml.
OPTIONAL = {"calibration-job.yaml"}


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
        cls.cronjob = next(d for d in cls.docs if d["kind"] == "CronJob")
        cls.service = next(d for d in cls.docs if d["kind"] == "Service")

    def test_kustomization_lists_every_manifest_and_sets_the_namespace(self):
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        self.assertEqual(kustomization["namespace"], "pr-agent")
        self.assertEqual(sorted(kustomization["resources"]),
                         sorted(p.name for p in LAYA.glob("*.yaml") if p.name not in {"kustomization.yaml", *OPTIONAL}))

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

    def test_no_shipped_rule_names_a_cluster_ip(self):
        # An ipBlock for laya's ClusterIP outlives the Service: once the address is reused by
        # another Service, the reviewer pods could reach that one on 8080. Nothing shipped here
        # carries such a rule; k8s/README.md leaves it to an operator whose CNI needs it.
        self.assertFalse((LAYA / "components").exists())
        for path in LAYA.rglob("*.yaml"):
            self.assertNotIn("ipBlock", path.read_text(), path)
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        self.assertNotIn("components", kustomization)
        section = laya_section((LAYA.parent / "README.md").read_text())
        self.assertIn("before DNAT", section)
        self.assertIn("remove it before you delete", section)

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

    def test_the_standalone_manifest_names_a_published_immutable_image(self):
        # kubectl apply -f deployment.yaml must run a real build: a digest is pullable and cannot
        # move (neither :latest, a moving :main under IfNotPresent, nor an unpublished
        # placeholder). The Kustomization's newTag replaces it on apply -k.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertRegex(container["image"], r"^%s@sha256:[0-9a-f]{64}$" % re.escape(IMAGE))
        self.assertEqual(container["imagePullPolicy"], "IfNotPresent")
        # The same build the Kustomization pins: its images: entry carries the tag and the
        # digest, so moving the pin without moving deployment.yaml fails here, and an apply -f
        # never rolls a deployment back to an older build.
        [image] = yaml.safe_load((LAYA / "kustomization.yaml").read_text())["images"]
        self.assertEqual(container["image"], "%s@%s" % (IMAGE, image.get("digest")))

    def test_the_image_is_pinned_by_kustomize(self):
        # The Kustomization's images: entry is the pin apply -k uses: kustomize sets the
        # structured field (never a comment), and a moving tag such as :main would leave the
        # pod template unchanged after a publish, so a reapply would roll nothing out.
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
        digest = yaml.safe_load((LAYA / "kustomization.yaml").read_text())["images"][0]["digest"]
        self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["image"],
                         "%s:%s@%s" % (IMAGE, tag, digest))

    def test_the_readme_rollout_uses_kustomize_not_text_edits(self):
        readme = (LAYA.parent / "README.md").read_text()
        block = re.search(r"```sh\n(  \(cd k8s/laya && kustomize edit .*?)  ```", readme, re.S)
        self.assertIsNotNone(block, "rollout block not found in k8s/README.md")
        lines = textwrap.dedent(block.group(1)).splitlines()
        # Run from the repository root and stay there, like every other block in the section.
        self.assertRegex(lines[0], r"^\(cd k8s/laya && kustomize edit set image %s:sha-[0-9a-f]{40}"
                                   r"@sha256:[0-9a-f]{64}\)$" % re.escape(IMAGE))
        self.assertEqual(lines[1:], ["kubectl apply -k k8s/laya"])
        # The example names the build the manifests pin.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertIn(container["image"].split("@", 1)[1], lines[0])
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
        digest = "sha256:" + "ab" * 32
        edit[-1] = "%s:%s@%s" % (IMAGE, target, digest)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp, "laya")
            shutil.copytree(LAYA, copy)
            subprocess.run(edit, cwd=copy, check=True, capture_output=True)
            text = (copy / "kustomization.yaml").read_text()
        [image] = yaml.safe_load(text)["images"]
        self.assertEqual(image, {"name": IMAGE, "newTag": target, "digest": digest})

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
    def test_the_service_mounts_an_optional_calibration(self):
        pod = self.deployment["spec"]["template"]["spec"]
        (container,) = pod["containers"]
        env = {e["name"]: e["value"] for e in container["env"]}
        (mount,) = container["volumeMounts"]
        self.assertTrue(mount["readOnly"])
        self.assertEqual(env["LAYA_CALIBRATION"], mount["mountPath"] + "/calibration.json")
        (volume,) = pod["volumes"]
        self.assertEqual(volume, {"name": mount["name"], "configMap": {"name": "laya-calibration", "optional": True}})

    def test_the_calibration_job_reaches_only_the_laya_pods(self):
        policy = self.policies["laya-calibrate"]["spec"]
        pod = self.cronjob["spec"]["jobTemplate"]["spec"]["template"]
        self.assertEqual(policy["podSelector"]["matchLabels"], pod["metadata"]["labels"])
        self.assertEqual(sorted(policy["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(policy["ingress"], [])
        self.assertEqual(policy["egress"], [{
            "to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "laya"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}]}])
        # No DNS is allowed, so the endpoint is the Service's cluster IP from service links.
        spec = pod["spec"]
        self.assertTrue(spec["enableServiceLinks"])
        (container,) = spec["containers"]
        env = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(env["LAYA_ENDPOINT"], "http://$(LAYA_SERVICE_HOST):$(LAYA_SERVICE_PORT)")
        self.assertEqual(self.service["metadata"]["name"], "laya")

    def test_the_calibration_job_has_no_api_access_and_a_restricted_pod(self):
        job = self.cronjob["spec"]["jobTemplate"]["spec"]
        spec = job["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertNotIn("serviceAccountName", spec)
        self.assertFalse([d for d in self.docs if d["kind"] in {"Role", "RoleBinding", "ServiceAccount", "ClusterRole"}])
        self.assertTrue(spec["securityContext"]["runAsNonRoot"])
        self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        (container,) = spec["containers"]
        context = container["securityContext"]
        self.assertFalse(context["allowPrivilegeEscalation"])
        self.assertTrue(context["readOnlyRootFilesystem"])
        self.assertEqual(context["capabilities"], {"drop": ["ALL"]})
        self.assertIn("limits", container["resources"])
        self.assertTrue(self.cronjob["spec"]["suspend"])
        self.assertEqual(self.cronjob["spec"]["concurrencyPolicy"], "Forbid")
        # A refusal (exit 2) is not retried.
        (rule,) = job["podFailurePolicy"]["rules"]
        self.assertEqual((rule["action"], rule["onExitCodes"]["values"]), ("FailJob", [2, 3]))
        self.assertEqual(spec["restartPolicy"], "Never")
        mounts = {m["name"]: m for m in container["volumeMounts"]}
        args = dict(a.split("=", 1) for a in container["args"])
        self.assertTrue(args["--examples"].startswith(mounts["data"]["mountPath"] + "/"))
        self.assertTrue(args["--out"].startswith(mounts["data"]["mountPath"] + "/"))
        self.assertTrue(args["--questions"].startswith(mounts["questions"]["mountPath"] + "/"))

    def test_pods_land_on_amd64_nodes_only(self):
        # The image is published for linux/amd64 only.
        pod = self.deployment["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/arch": "amd64"})
        job = self.cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(job["nodeSelector"], {"kubernetes.io/arch": "amd64"})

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
