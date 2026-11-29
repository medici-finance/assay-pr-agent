"""Exercise manual isolated-profile reconciliation without a Kubernetes cluster."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest import TestCase
from unittest.mock import patch

import yaml

K8S = Path(__file__).resolve().parents[1] / "k8s"
spec = spec_from_file_location("apply_isolated", K8S / "apply-isolated.py")
installer = module_from_spec(spec)
spec.loader.exec_module(installer)


class ManualInstallTests(TestCase):
    @staticmethod
    def rendered_objects():
        objects = []
        profile = K8S / "isolated"
        for filename in yaml.safe_load((profile / "kustomization.yaml").read_text())["resources"]:
            for doc in yaml.safe_load_all((profile / filename).read_text()):
                if doc["kind"] != "Namespace":
                    doc["metadata"]["namespace"] = "pr-agent-isolated"
                objects.append(doc)
        return objects

    def test_first_install_and_repeat_preserve_operator_revision(self):
        objects = self.rendered_objects()
        # Additional resources in a site overlay are reconciled in the same pass.
        objects.append({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "handoff"}})
        stream = yaml.safe_dump_all(objects)
        config = {}
        calls = []

        def kubectl(args, **kwargs):
            verb = args[1]
            calls.append(verb)
            if verb == "get":
                return CompletedProcess(args, 0, stdout=installer.SEED if config else "")
            doc = json.loads(kwargs["input"])
            if verb == "create":
                self.assertFalse(config)
                self.assertEqual(doc["metadata"]["name"], installer.SEED)
                config.update(doc["data"])
            elif doc["kind"] == "List":
                self.assertTrue(config)
                kinds = {item["kind"] for item in doc["items"]}
                if kinds == {"NetworkPolicy"}:
                    calls[-1] = "policies"
                elif kinds == {"Deployment"}:
                    calls[-1] = "workloads"
                else:
                    self.assertIn(objects[-1], doc["items"])
                    self.assertFalse(kinds & {"NetworkPolicy", "Deployment"})
                    calls[-1] = "resources"
                self.assertFalse(any(item["metadata"]["name"] == installer.SEED for item in doc["items"]))
            else:
                self.assertEqual((doc["kind"], doc["metadata"]["name"]), ("Namespace", "pr-agent-isolated"))
            return CompletedProcess(args, 0)

        with patch.object(installer.subprocess, "run", side_effect=kubectl):
            installer.reconcile(stream)
            config["settings.json"] = '{"schema":1,"revision":15,"enabled":true}'
            installer.reconcile(stream)
        batches = ["policies", "resources", "workloads"]
        self.assertEqual(calls, ["apply", "get", "create", *batches, "apply", "get", *batches])
        self.assertEqual(json.loads(config["settings.json"])["revision"], 15)

    def test_failed_policy_apply_never_submits_workloads(self):
        objects = self.rendered_objects()
        with patch.object(installer, "ensure_seed"), patch.object(installer, "apply") as apply:
            apply.side_effect = [None, CalledProcessError(1, "kubectl")]
            with self.assertRaises(CalledProcessError):
                installer.reconcile(yaml.safe_dump_all(objects))
        staged = [call.args[0] for call in apply.call_args_list]
        self.assertEqual(staged[0]["kind"], "Namespace")
        self.assertEqual({item["kind"] for item in staged[1]["items"]}, {"NetworkPolicy"})

    def test_workload_custom_resources_wait_for_their_prerequisites(self):
        objects = self.rendered_objects() + [{"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
                                              "metadata": {"name": "pr-agent-reviewer", "namespace": "pr-agent-isolated"}}]
        with patch.object(installer, "ensure_seed"), patch.object(installer, "apply") as apply:
            apply.side_effect = [None, None, CalledProcessError(1, "kubectl")]
            with self.assertRaises(CalledProcessError):
                installer.reconcile(yaml.safe_dump_all(objects))
        submitted = [item["kind"] for call in apply.call_args_list for item in call.args[0].get("items", [])]
        self.assertNotIn("Rollout", submitted)
        self.assertNotIn("Deployment", submitted)

    def test_site_policy_and_secret_resources_stay_before_workloads(self):
        extra = [{"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy",
                  "metadata": {"name": "site-egress", "namespace": "pr-agent-isolated"}},
                 {"apiVersion": "external-secrets.io/v1beta1", "kind": "ExternalSecret",
                  "metadata": {"name": "forge", "namespace": "pr-agent-isolated"}}]
        with patch.object(installer, "ensure_seed"), patch.object(installer, "apply") as apply:
            installer.reconcile(yaml.safe_dump_all(self.rendered_objects() + extra))
        batches = [{item["kind"] for item in call.args[0].get("items", [])} for call in apply.call_args_list]
        middle = next(batch for batch in batches if "CiliumNetworkPolicy" in batch)
        self.assertIn("ExternalSecret", middle)
        self.assertNotIn("Deployment", middle)
        self.assertEqual(batches[-1], {"Deployment"})

    def test_concurrent_create_and_failed_create(self):
        seed = {"metadata": {"name": installer.SEED, "namespace": "example"}}
        missing = CompletedProcess([], 0, stdout="")
        failed = CompletedProcess([], 1, stderr="create failed")
        with patch.object(installer.subprocess, "run", side_effect=[
                missing, failed, CompletedProcess([], 0, stdout="configmap/" + installer.SEED)]):
            installer.ensure_seed(seed)
        with patch.object(installer.subprocess, "run", side_effect=[missing, failed, missing]):
            with self.assertRaisesRegex(RuntimeError, "create failed"):
                installer.ensure_seed(seed)

    def test_reject_missing_duplicate_or_nested_seed_before_writing(self):
        seed = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "name": installer.SEED, "namespace": "example"}}
        for docs in ([], [seed, seed], [seed, {"apiVersion": "v1", "kind": "List", "items": [seed]}],
                     [seed, {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition"}]):
            with self.subTest(docs=docs), patch.object(installer.subprocess, "run") as kubectl:
                with self.assertRaises(ValueError):
                    installer.reconcile(yaml.safe_dump_all(docs))
                kubectl.assert_not_called()
