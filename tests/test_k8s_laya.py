"""The Laya example deployment: unauthenticated, so the policy is its only access control.

CI streams `k8s/` next to the tests.
"""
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

    def test_the_reviewer_pods_may_reach_laya_and_nothing_else_is_added(self):
        policy = self.policies["pr-agent-to-laya"]["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "pr-agent"}})
        self.assertEqual(policy["policyTypes"], ["Egress"])
        self.assertEqual(policy["egress"], [{
            "to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "laya"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}]}])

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


if __name__ == "__main__":
    unittest.main()
