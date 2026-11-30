"""The Laya example deployment: unauthenticated, so the policy is its only access control.

CI streams `k8s/` next to the tests.
"""
import re
import textwrap
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml

LAYA = Path(__file__).resolve().parent.parent / "k8s" / "laya"
IMAGE = "ghcr.io/medici-finance/assay-pr-agent-laya"
# A published build, always with its digest. Any name ci/publish-image.sh pushes: the same
# registry tag grammar the script enforces before it maps other names to git-ref-<hash>.
PINNED = r"^%s:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}@sha256:[0-9a-f]{64}$" % re.escape(IMAGE)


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

    def test_the_image_is_pinned_once_in_deployment_yaml(self):
        # One pin, in deployment.yaml: the published sha-<commit> tag plus its digest. A plain
        # kubectl apply -f and kubectl apply -k then run the same immutable build with the same
        # pod template (no rollback, no spurious restart), and nothing else has to be kept in
        # step. Neither :latest, a moving :main under IfNotPresent, nor an unpublished
        # placeholder.
        container = self.deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertRegex(container["image"], PINNED)
        self.assertEqual(container["imagePullPolicy"], "IfNotPresent")
        kustomization = yaml.safe_load((LAYA / "kustomization.yaml").read_text())
        self.assertNotIn("images", kustomization, "a second pin would drift from deployment.yaml")

    def test_the_pin_pattern_accepts_every_published_alias(self):
        digest = "@sha256:" + "a" * 64
        # Every name ci/publish-image.sh can push is valid (it maps anything else to git-ref-<hash>),
        # so the check is the registry tag grammar itself, plus the digest.
        for alias in ("sha-" + "0" * 40, "v0.10.0", "v1.2.3-rc.1", "v2.0.0-beta_2", "git-ref-" + "b" * 32,
                      "release-2026", "1.2.3", "main", "a" * 128):
            with self.subTest(alias):
                self.assertRegex("%s:%s%s" % (IMAGE, alias, digest), PINNED)
        for bad in (".hidden", "-dash", "release/2026", "a" * 129, ""):
            with self.subTest(bad):
                self.assertNotRegex("%s:%s%s" % (IMAGE, bad, digest), PINNED)
        self.assertNotRegex("%s:v1.2.3" % IMAGE, PINNED, "a pin always carries the digest")
        # The same grammar the publisher enforces, so the two cannot drift apart.
        script = (LAYA.parent.parent / "ci" / "publish-image.sh").read_text()
        self.assertIn("^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$", script)
        self.assertIn("[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}@sha256:", PINNED)

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl renders the Kustomization")
    def test_the_rendered_deployment_runs_the_pinned_build(self):
        rendered = subprocess.run(["kubectl", "kustomize", str(LAYA)], check=True,
                                  capture_output=True, text=True).stdout
        [deployment] = [d for d in yaml.safe_load_all(rendered) if d and d["kind"] == "Deployment"]
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertRegex(image, PINNED)
        self.assertEqual(image, self.deployment["spec"]["template"]["spec"]["containers"][0]["image"])

    def test_the_laya_shell_blocks_carry_no_comments(self):
        # zsh, by default, does not treat # as a comment at the prompt: a pasted COMMIT=<sha> # ...
        # line runs a command named #, and a trailing comment becomes extra arguments.
        readme = (LAYA.parent / "README.md").read_text()
        section = laya_section(readme)
        blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
        self.assertGreaterEqual(len(blocks), 3)
        # The rollout applies the kustomization, and the image is pinned once
        # (test_the_image_is_pinned_once_in_deployment_yaml): no block edits it in place or adds a second pin.
        self.assertTrue(any(re.search(r"^\s*kubectl apply -k k8s/laya\s*$", block, re.M) for block in blocks))
        # A release pins its own tag with that build's digest, the same tag as the reviewer image.
        self.assertIn(":vX.Y.Z@sha256:<digest>", section)
        for block in blocks:
            self.assertNotRegex(block, r"\bsed\b|\.bak\b|\bkustomize edit\b", "edits of the manifests in a pasted block")
            for line in textwrap.dedent(block).splitlines():
                self.assertNotRegex(line, r"(^|\s)#", "comment in a pasted shell block: %r" % line)

    def test_the_service_mounts_an_optional_calibration(self):
        pod = self.deployment["spec"]["template"]["spec"]
        (container,) = pod["containers"]
        env = {e["name"]: e.get("value") for e in container["env"]}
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
        env = {e["name"]: e.get("value") for e in container["env"]}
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
        # Each job writes under a directory named by its own UID, so a fetch reads exactly its result.
        self.assertEqual(args["--out"], mounts["data"]["mountPath"] + "/$(JOB_UID)/calibration.json")
        (uid,) = [e for e in container["env"] if e["name"] == "JOB_UID"]
        self.assertEqual(uid["valueFrom"]["fieldRef"]["fieldPath"],
                         "metadata.labels['batch.kubernetes.io/controller-uid']")

        self.assertTrue(args["--questions"].startswith(mounts["questions"]["mountPath"] + "/"))

    def test_pods_land_on_amd64_nodes_only(self):
        # The build deployment.yaml pins is amd64-only; the selector goes with a multi-platform pin.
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
