"""Exercise manual isolated-profile reconciliation without a Kubernetes cluster."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import socket
from subprocess import CalledProcessError, CompletedProcess, run
import sys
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

    def cluster(self, phases=("Succeeded",)):
        """A fake kubectl that keeps objects by kind and name and records each mutation."""
        cluster = {"objects": {}, "events": [], "phases": list(phases), "probe": None}

        def key(doc):
            return doc["kind"], doc["metadata"]["name"]

        def kubectl(args, **kwargs):
            verb = args[1]
            doc = json.loads(kwargs["input"]) if kwargs.get("input") else None
            events, objects = cluster["events"], cluster["objects"]
            if verb == "get" and args[2] == "-f":
                return CompletedProcess(args, 0, stdout="x/y" if key(doc) in objects else "")
            if verb == "get":
                self.assertEqual((args[2], args[3]), ("pod", cluster["probe"]["metadata"]["name"]))
                phase = cluster["phases"].pop(0) if len(cluster["phases"]) > 1 else cluster["phases"][0]
                return CompletedProcess(args, 0, stdout=json.dumps({"status": {"phase": phase}}))
            if verb == "logs":
                self.assertEqual(args[2], cluster["probe"]["metadata"]["name"])
                return CompletedProcess(args, 0, stdout="isolation probe: starting\n"
                                        "isolation probe: blocked destination 10.96.0.1:443 is reachable\n")
            if verb == "delete":
                self.assertEqual((args[2], args[3]), ("pod", cluster["probe"]["metadata"]["name"]))
                if objects.pop(("Pod", args[3]), None):
                    events.append("probe-deleted")
                return CompletedProcess(args, 0)
            if verb == "create":
                if doc["kind"] == "Pod":
                    cluster["probe"] = doc
                    events.append("probe-created")
                elif doc["metadata"]["name"] == installer.SEED:
                    events.append("seed")
                else:
                    events.append(("created", doc["metadata"]["name"], doc["spec"]["replicas"]))
                objects[key(doc)] = doc
                return CompletedProcess(args, 0)
            self.assertEqual(verb, "apply")
            for item in doc.get("items", [doc]):
                objects[key(item)] = item
            if doc["kind"] == "List":
                kinds = {item["kind"] for item in doc["items"]}
                if kinds == {"NetworkPolicy"}:
                    events.append("policies")
                elif kinds == {"Deployment"}:
                    events.append(("workloads", {item["metadata"]["name"]: item["spec"]["replicas"]
                                                 for item in doc["items"]}))
                else:
                    self.assertFalse(kinds & {"NetworkPolicy", "Deployment"})
                    events.append("resources")
                self.assertFalse(any(item["metadata"]["name"] == installer.SEED for item in doc["items"]))
            else:
                self.assertEqual(key(doc), ("Namespace", "pr-agent-isolated"))
                events.append("namespace")
            return CompletedProcess(args, 0)

        cluster["kubectl"] = kubectl
        return cluster

    def install(self, cluster, objects, **kwargs):
        with patch.object(installer.subprocess, "run", side_effect=cluster["kubectl"]), \
                patch.object(installer.time, "sleep"):
            installer.reconcile(yaml.safe_dump_all(objects), **kwargs)

    def test_first_install_and_repeat_preserve_operator_revision(self):
        objects = self.rendered_objects()
        # Additional resources in a site overlay are reconciled in the same pass.
        objects.append({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "handoff"}})
        cluster = self.cluster()
        self.install(cluster, objects)
        seed = cluster["objects"]["ConfigMap", installer.SEED]
        seed["data"]["settings.json"] = '{"schema":1,"revision":15,"enabled":true}'
        self.install(cluster, objects)
        configured = {"pr-agent-setup": 0, "pr-agent-reviewer": 1, "pr-agent-shepherd": 0}
        probe = ["probe-created", "probe-deleted", ("workloads", configured)]
        zero = [("created", name, 0) for name in configured]
        self.assertEqual(cluster["events"], ["namespace", "seed", "policies", "resources", *zero, *probe,
                                             "namespace", "policies", "resources", *probe])
        self.assertEqual(json.loads(seed["data"]["settings.json"])["revision"], 15)

    def test_workloads_scale_up_only_after_the_probe_succeeds(self):
        cluster = self.cluster(phases=("Pending", "Running", "Succeeded"))
        self.install(cluster, self.rendered_objects())
        events = cluster["events"]
        created = events.index("probe-created")
        # Every workload exists at zero replicas before the probe pod starts.
        self.assertEqual([e for e in events[:created] if e[0] == "created"],
                         [("created", name, 0) for name in ("pr-agent-setup", "pr-agent-reviewer",
                                                           "pr-agent-shepherd")])
        self.assertEqual(events[created:], ["probe-created", "probe-deleted", ("workloads", {
            "pr-agent-setup": 0, "pr-agent-reviewer": 1, "pr-agent-shepherd": 0})])
        self.assertEqual(cluster["phases"], ["Succeeded"])

    def test_failed_or_silent_probe_leaves_workloads_at_zero(self):
        for phases, timeout, message in (
                (("Pending", "Running", "Failed"), 60, "blocked destination 10.96.0.1:443 is reachable"),
                (("Pending",), 5, r"no result after 5s \(isolation probe: blocked destination")):
            with self.subTest(phases=phases):
                cluster = self.cluster(phases)
                clock = iter(range(0, 1000, 2))
                with patch.object(installer.time, "monotonic", side_effect=lambda: next(clock)), \
                        self.assertRaisesRegex(RuntimeError, message + ".*remain at zero replicas"):
                    self.install(cluster, self.rendered_objects(), timeout=timeout)
                events = cluster["events"]
                self.assertEqual(events[-2:], ["probe-created", "probe-deleted"])
                self.assertFalse([e for e in events if e[0] == "workloads"])
                self.assertEqual({doc["spec"]["replicas"] for (kind, _), doc in cluster["objects"].items()
                                  if kind == "Deployment"}, {0})
                self.assertFalse([key for key in cluster["objects"] if key[0] == "Pod"])

    def test_probe_create_failure_still_removes_the_probe(self):
        cluster = self.cluster()
        fake = cluster["kubectl"]

        def kubectl(args, **kwargs):
            if args[1] == "create" and json.loads(kwargs["input"])["kind"] == "Pod":
                fake(args, **kwargs)
                raise CalledProcessError(1, args)
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        with self.assertRaises(CalledProcessError):
            self.install(cluster, self.rendered_objects())
        self.assertEqual(cluster["events"][-2:], ["probe-created", "probe-deleted"])
        self.assertFalse([e for e in cluster["events"] if e[0] == "workloads"])

    def test_existing_workloads_are_not_scaled_down_or_updated_before_the_probe(self):
        objects = self.rendered_objects()
        cluster = self.cluster()
        self.install(cluster, objects)
        cluster["events"].clear()
        cluster["phases"] = ["Failed"]
        for doc in objects:
            if doc["kind"] == "Deployment":
                doc["spec"]["template"]["metadata"].setdefault("annotations", {})["site/revision"] = "2"
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects)
        reviewer = cluster["objects"]["Deployment", "pr-agent-reviewer"]
        self.assertEqual(reviewer["spec"]["replicas"], 1)
        self.assertNotIn("annotations", reviewer["spec"]["template"]["metadata"])

    def test_probe_pod_matches_the_reviewer_without_its_credentials(self):
        objects = self.rendered_objects()
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                doc["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.example/reviewer@sha256:" + "a" * 64
                reviewer = doc["spec"]["template"]
        cluster = self.cluster()
        self.install(cluster, objects)
        pod = cluster["probe"]
        self.assertEqual(pod["metadata"]["namespace"], "pr-agent-isolated")
        self.assertEqual(pod["metadata"]["labels"], reviewer["metadata"]["labels"])
        spec = pod["spec"]
        for field in ("serviceAccountName", "securityContext"):
            self.assertEqual(spec[field], reviewer["spec"][field])
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertNotIn("volumes", spec)
        container, = spec["containers"]
        self.assertEqual(container["image"], reviewer["spec"]["containers"][0]["image"])
        self.assertEqual(container["securityContext"], reviewer["spec"]["containers"][0]["securityContext"])
        self.assertNotIn("envFrom", container)
        self.assertNotIn("volumeMounts", container)
        self.assertEqual(container["command"][:2], ["/opt/reviewer/.venv/bin/python", "-c"])

    def test_probe_ignores_reviewer_anti_affinity_and_has_a_name_per_run(self):
        objects = self.rendered_objects()
        anti = {"requiredDuringSchedulingIgnoredDuringExecution": [{
            "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "pr-agent-reviewer"}},
            "topologyKey": "kubernetes.io/hostname"}]}
        nodes = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": "pool", "operator": "In", "values": ["review"]}]}]}}
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                doc["spec"]["template"]["spec"]["affinity"] = {"podAntiAffinity": anti, "nodeAffinity": nodes}
                reviewer = doc
        first, second = installer.probe_pod(reviewer), installer.probe_pod(reviewer)
        self.assertEqual(first["spec"]["affinity"], {"nodeAffinity": nodes})
        self.assertIn("podAntiAffinity", reviewer["spec"]["template"]["spec"]["affinity"])
        self.assertNotEqual(first["metadata"]["name"], second["metadata"]["name"])
        self.assertTrue(first["metadata"]["name"].startswith(installer.PROBE + "-"))

    def test_scale_from_zero_autoscalers_wait_for_the_probe(self):
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "reviewer", "namespace": "pr-agent-isolated"}}
        with patch.object(installer, "ensure_seed"), patch.object(installer, "create_absent"), \
                patch.object(installer, "probe", side_effect=RuntimeError("not enforced")), \
                patch.object(installer, "apply") as apply, self.assertRaises(RuntimeError):
            installer.reconcile(yaml.safe_dump_all(self.rendered_objects() + [scaler]))
        submitted = [item["kind"] for call in apply.call_args_list for item in call.args[0].get("items", [])]
        self.assertNotIn("ScaledObject", submitted)

    def test_probe_requires_one_reviewer_deployment_before_writing(self):
        missing = [doc for doc in self.rendered_objects() if doc["metadata"]["name"] != "pr-agent-reviewer"]
        replicaset = self.rendered_objects()
        for doc in replicaset:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                doc["kind"] = "ReplicaSet"
        for objects in (missing, replicaset):
            with self.subTest(), patch.object(installer.subprocess, "run") as kubectl, \
                    self.assertRaisesRegex(ValueError, "reviewer"):
                installer.reconcile(yaml.safe_dump_all(objects))
            kubectl.assert_not_called()

    def test_probe_keeps_the_reviewer_dns_and_runtime_and_opts_out_of_mesh_sidecars(self):
        reviewer = next(doc for doc in self.rendered_objects()
                        if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"))
        template = reviewer["spec"]["template"]
        template["metadata"]["labels"]["sidecar.istio.io/inject"] = "true"
        template["spec"].update({"dnsPolicy": "None", "dnsConfig": {"nameservers": ["169.254.20.10"]},
                                 "runtimeClassName": "gvisor"})
        pod = installer.probe_pod(reviewer)
        for field in ("dnsPolicy", "dnsConfig", "runtimeClassName"):
            self.assertEqual(pod["spec"][field], template["spec"][field])
        self.assertEqual(pod["metadata"]["labels"]["sidecar.istio.io/inject"], "false")
        self.assertEqual(pod["metadata"]["annotations"]["sidecar.istio.io/inject"], "false")

    def test_transient_status_errors_are_retried(self):
        cluster = self.cluster()
        fake, failures = cluster["kubectl"], [1]

        def kubectl(args, **kwargs):
            if args[1] == "get" and args[2] == "pod" and failures:
                failures.pop()
                return CompletedProcess(args, 1, stdout="", stderr="etcdserver: request timed out")
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        self.install(cluster, self.rendered_objects())
        self.assertEqual(cluster["events"][-1][0], "workloads")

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
        with patch.object(installer, "ensure_seed"), patch.object(installer, "create_absent"), \
                patch.object(installer, "probe"), patch.object(installer, "apply") as apply:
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


class ProbeScriptTests(TestCase):
    """Run the probe pod's script locally against a listening or a closed port."""

    def run_probe(self, port, name="localhost"):
        env = {"KUBERNETES_SERVICE_HOST": "127.0.0.1", "KUBERNETES_SERVICE_PORT": str(port),
               "PROBE_DNS_NAME": name, "PROBE_SECONDS": "0", "PATH": os.environ.get("PATH", "")}
        return run([sys.executable, "-I", "-c", installer.PROBE_SCRIPT], env=env, capture_output=True,
                   text=True, timeout=30)

    def test_blocked_destination_with_working_dns_passes(self):
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        result = self.run_probe(port)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("blocked", result.stdout)

    def test_reachable_destination_fails(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            result = self.run_probe(server.getsockname()[1])
        self.assertEqual(result.returncode, 1)
        self.assertIn("is reachable", result.stdout)

    def test_failed_dns_is_not_read_as_blocked(self):
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        result = self.run_probe(port, name="probe.invalid")
        self.assertEqual(result.returncode, 1)
        self.assertIn("DNS lookup", result.stdout)
