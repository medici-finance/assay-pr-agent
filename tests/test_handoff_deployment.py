from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


class HandoffDeploymentTests(unittest.TestCase):
    def test_only_reviewer_sidecar_adds_ledger_access_and_server_identity(self):
        root = ROOT / "k8s" / "shepherd"
        spec = yaml.safe_load((root / "reviewer.yaml").read_text())["spec"]["template"]["spec"]
        api = next(c for c in spec["containers"] if c["name"] == "handoff")
        self.assertEqual({"settings", "ledger", "handoff-server", "handoff-tmp"},
                         {v["name"] for v in api["volumeMounts"]})
        self.assertEqual([{"configMapRef": {"name": "pr-agent-site-policy"}}], api["envFrom"])
        worker = yaml.safe_load((root / "worker.yaml").read_text())["spec"]["template"]["spec"]
        self.assertEqual([{"name": "handoff-client", "mountPath": "/run/handoff", "readOnly": True}],
                         worker["containers"][0]["volumeMounts"])
        self.assertEqual("pr-agent-handoff-client", worker["volumes"][0]["secret"]["secretName"])
        service = yaml.safe_load((root / "service.yaml").read_text())["spec"]
        self.assertEqual({"app.kubernetes.io/name": "pr-agent-reviewer"}, service["selector"])
        self.assertEqual("ClusterIP", service["type"])
