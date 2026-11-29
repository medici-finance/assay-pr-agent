"""The Laya example deployment: unauthenticated, so the policy is its only access control.

CI streams `k8s/` next to the tests.
"""
import ipaddress
from pathlib import Path
import unittest

import yaml

LAYA = Path(__file__).resolve().parent.parent / "k8s" / "laya"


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

    def test_the_reviewer_pods_may_reach_laya_before_and_after_service_dnat(self):
        # Identity-based CNIs (Cilium, Calico) match the laya pods after Service DNAT; a CNI that
        # evaluates egress before DNAT sees the ClusterIP, so laya's own pinned ClusterIP (a /32,
        # never the whole Service range) is allowed too, on the laya port only.
        policy = self.policies["pr-agent-to-laya"]["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "pr-agent"}})
        self.assertEqual(policy["policyTypes"], ["Egress"])
        [rule] = policy["egress"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 8080}])
        selectors = [to for to in rule["to"] if "podSelector" in to]
        blocks = [to["ipBlock"] for to in rule["to"] if "ipBlock" in to]
        self.assertEqual(selectors, [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "laya"}}}])
        self.assertEqual(len(blocks), 1, "one address for the pre-DNAT case")
        # Only laya's own ClusterIP, pinned on the Service: a Service-CIDR block would open
        # port 8080 on every Service (and, post-DNAT, on any host) in that range.
        cluster_ip = self.service["spec"]["clusterIP"]
        self.assertTrue(ipaddress.ip_address(cluster_ip).is_private, cluster_ip)
        self.assertEqual(blocks[0], {"cidr": cluster_ip + "/32"})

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
