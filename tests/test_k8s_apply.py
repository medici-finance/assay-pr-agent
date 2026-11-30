"""Exercise manual isolated-profile reconciliation without a Kubernetes cluster."""
import contextlib
import errno
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import socket
from itertools import count
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired, run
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

    def cluster(self, reach=None, dns=None, phases=None):
        """A fake kubectl that keeps objects by kind and name and records each mutation.

        `reach` and `dns` map a pod's app name to what its checks report: a bool, or a list
        consumed one check at a time (the last value repeats). `phases` does the same for pod phases.
        """
        reach = {"pr-agent-isolation-control": True, "pr-agent-reviewer": False,
                 "pr-agent-shepherd": False, **(reach or {})}
        cluster = {"objects": {}, "events": [], "checks": [], "calls": [], "reach": reach,
                   "dns": dns or {}, "phases": phases or {}, "pods": {}, "targets": [],
                   "service": {"spec": {"clusterIP": "10.96.0.1", "clusterIPs": ["10.96.0.1", "fd00:10:96::1"],
                                        "ports": [{"name": "https", "port": 443, "protocol": "TCP"}]}},
                   "slices": {"items": [
                       {"addressType": "IPv4", "ports": [{"name": "https", "port": 6443, "protocol": "TCP"}],
                        "endpoints": [{"addresses": ["203.0.113.10"]}, {"addresses": ["203.0.113.11"]}]},
                       {"addressType": "IPv6", "ports": [{"name": "https", "port": 6443, "protocol": "TCP"}],
                        "endpoints": [{"addresses": ["2001:db8::10"]}]}]}}

        def key(doc):
            return doc["kind"], doc["metadata"]["name"]

        def take(table, role, default):
            value = table.get(role, default)
            if isinstance(value, list):
                return value.pop(0) if len(value) > 1 else value[0]
            return value

        def kubectl(args, **kwargs):
            cluster["calls"].append((args, kwargs))
            args = [arg for arg in args if not arg.startswith("--request-timeout=")]
            verb = args[1]
            doc = json.loads(kwargs["input"]) if kwargs.get("input") else None
            events, objects = cluster["events"], cluster["objects"]
            if verb == "get" and args[2] == "-f":
                return CompletedProcess(args, 0, stdout="x/y" if key(doc) in objects else "")
            if verb == "get" and args[2] == "service":
                self.assertEqual(args[3:6], ["kubernetes", "-n", "default"])
                if cluster["service"] is None:
                    return CompletedProcess(args, 1, stdout="", stderr="services is forbidden")
                return CompletedProcess(args, 0, stdout=json.dumps(cluster["service"]), stderr="")
            if verb == "get" and args[2] == "endpointslices":
                self.assertEqual(args[3:7], ["-n", "default", "-l", "kubernetes.io/service-name=kubernetes"])
                if cluster["slices"] is None:
                    return CompletedProcess(args, 1, stdout="", stderr="endpointslices is forbidden")
                return CompletedProcess(args, 0, stdout=json.dumps(cluster["slices"]), stderr="")
            if verb == "get":
                self.assertEqual(args[2], "pod")
                role = cluster["pods"][args[3]]["metadata"]["labels"]["app.kubernetes.io/name"]
                phase = take(cluster["phases"], role, "Running")
                return CompletedProcess(args, 0, stdout=json.dumps({"status": {"phase": phase}}), stderr="")
            if verb == "exec":
                role = cluster["pods"][args[2]]["metadata"]["labels"]["app.kubernetes.io/name"]
                command = args[args.index("--") + 1:]
                self.assertEqual(command[:2], [installer.PYTHON, "-c"])
                # Only the control pod skips the DNS lookup, which its policy does not allow.
                self.assertEqual(command[3], "control" if role == "pr-agent-isolation-control" else "runtime")
                cluster["targets"].append(json.loads(command[4]))
                cluster["checks"].append(role)
                result = {"target": "10.96.0.1:443", "dns": take(cluster["dns"], role, True),
                          "reach": take(cluster["reach"], role, True)}
                return CompletedProcess(args, 0, stdout=json.dumps(result) + "\n", stderr="")
            if verb == "delete":
                kind = {"pod": "Pod", "networkpolicy": "NetworkPolicy"}[args[2]]
                if objects.pop((kind, args[3]), None):
                    events.append(("deleted", kind))
                return CompletedProcess(args, 0)
            if verb == "create":
                if doc["kind"] == "Pod":
                    cluster["pods"][doc["metadata"]["name"]] = doc
                    events.append(("pod", doc["metadata"]["labels"]["app.kubernetes.io/name"]))
                elif doc["kind"] == "NetworkPolicy":
                    cluster["policy"] = doc
                    events.append("control-policy")
                elif doc["metadata"]["name"] == installer.SEED:
                    events.append("seed")
                else:
                    events.append(("created", doc["metadata"]["name"], doc["spec"]["replicas"]))
                objects[key(doc)] = doc
                return CompletedProcess(args, 0, stdout="", stderr="")
            self.assertEqual(verb, "apply")
            for item in doc.get("items", [doc]):
                objects[key(item)] = item
            if doc["kind"] == "List":
                kinds = {item["kind"] for item in doc["items"]}
                if kinds == {"NetworkPolicy"}:
                    events.append("policies")
                elif "Deployment" in kinds and kinds <= {"Deployment", "ScaledObject", "HorizontalPodAutoscaler",
                                                         "Rollout"}:
                    events.append(("workloads", {item["metadata"]["name"]: item["spec"]["replicas"]
                                                 for item in doc["items"] if item["kind"] == "Deployment"}))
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

    def install(self, cluster, objects, clock=None, **kwargs):
        with patch.object(installer.subprocess, "run", side_effect=cluster["kubectl"]), \
                patch.object(installer.time, "sleep"), \
                patch.object(installer.time, "monotonic", side_effect=clock or count(0, 0.01).__next__):
            installer.reconcile(yaml.safe_dump_all(objects), **kwargs)

    def fail_install(self, cluster, objects, message, timeout=20):
        with self.assertRaisesRegex(RuntimeError, message + ".*remain at zero replicas.*apart from scale-downs"):
            self.install(cluster, objects, clock=count(0, 1).__next__, timeout=timeout)
        self.assertFalse([e for e in cluster["events"] if e[0] == "workloads" and any(e[1].values())])
        self.assertEqual({doc["spec"]["replicas"] for (kind, _), doc in cluster["objects"].items()
                          if kind == "Deployment"}, {0})
        self.assertFalse([k for k in cluster["objects"] if k[0] == "Pod" or k[1].startswith(installer.PROBE)])

    @staticmethod
    def with_shepherd(objects, replicas=1):
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"):
                doc["spec"]["replicas"] = replicas
        return objects

    PROBED = ["control-policy", ("pod", "pr-agent-isolation-control"), ("pod", "pr-agent-reviewer")]
    CLEANED = [("deleted", "Pod"), ("deleted", "Pod"), ("deleted", "NetworkPolicy")]

    def test_first_install_and_repeat_preserve_operator_revision(self):
        objects = self.rendered_objects()
        # Additional resources in a site overlay are reconciled in the same pass.
        objects.append({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "handoff"}})
        cluster = self.cluster()
        self.install(cluster, objects)
        seed = cluster["objects"]["ConfigMap", installer.SEED]
        seed["data"]["settings.json"] = '{"schema":1,"revision":15,"enabled":true}'
        self.install(cluster, objects)
        # The settings editor is not a probed runtime, but it is created at zero and starts only
        # after the probe, with the reviewer.
        configured = {"pr-agent-setup": 1, "pr-agent-reviewer": 1, "pr-agent-shepherd": 0}
        quiesce = ("workloads", {"pr-agent-shepherd": 0})
        probe = [quiesce, *self.PROBED, *self.CLEANED, ("workloads", configured)]
        zero = [("created", name, 0) for name in configured]
        self.assertEqual(cluster["events"], ["namespace", "seed", "policies", "resources", *zero, *probe,
                                             "namespace", "policies", "resources", *probe])
        self.assertEqual(json.loads(seed["data"]["settings.json"])["revision"], 15)

    def test_workloads_scale_up_only_after_the_probe_succeeds(self):
        cluster = self.cluster(phases={"pr-agent-reviewer": ["Pending", "Pending", "Running"]})
        self.install(cluster, self.rendered_objects())
        events = cluster["events"]
        first = events.index("control-policy")
        # Every workload exists at zero replicas before the probe starts.
        self.assertEqual([e for e in events[:first] if e[0] == "created"],
                         [("created", name, 0) for name in ("pr-agent-setup", "pr-agent-reviewer",
                                                           "pr-agent-shepherd")])
        self.assertEqual(events[first:], [*self.PROBED, *self.CLEANED, ("workloads", {
            "pr-agent-setup": 1, "pr-agent-reviewer": 1, "pr-agent-shepherd": 0})])
        # Only zero-replica workloads were applied before the probe.
        self.assertEqual(events[first - 1], ("workloads", {"pr-agent-shepherd": 0}))
        # The control reaches the API server just before and just after the runtime's check.
        self.assertEqual(cluster["checks"], ["pr-agent-isolation-control", "pr-agent-reviewer",
                                             "pr-agent-isolation-control"])

    def test_every_api_backend_is_passed_to_every_check(self):
        cluster = self.cluster()
        self.install(cluster, self.rendered_objects())
        # Both Service IPs and every backend go to the control as well as the runtime.
        expected = [["10.96.0.1", 443], ["fd00:10:96::1", 443],
                    ["203.0.113.10", 6443], ["203.0.113.11", 6443], ["2001:db8::10", 6443]]
        self.assertEqual(cluster["targets"], [expected] * 3)

    def test_unreadable_api_service_fails_closed(self):
        cluster = self.cluster()
        cluster["service"] = None
        self.fail_install(cluster, self.rendered_objects(), "could not read the kubernetes Service.*forbidden")
        self.assertEqual(cluster["checks"], [])

    def test_a_zero_replica_shepherd_rollout_is_probed(self):
        objects = [doc for doc in self.rendered_objects()
                   if (doc["kind"], doc["metadata"]["name"]) != ("Deployment", "pr-agent-shepherd")]
        shepherd = next(doc for doc in self.rendered_objects()
                        if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"))
        shepherd.update(apiVersion="argoproj.io/v1alpha1", kind="Rollout")
        shepherd["spec"]["strategy"] = {"blueGreen": {"previewReplicaCount": 1}}
        cluster = self.cluster(reach={"pr-agent-shepherd": True})
        self.fail_install(cluster, objects + [shepherd], "pr-agent-shepherd: .*reachable")

    def test_a_new_rollout_is_not_created_before_the_probe(self):
        rollout = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
                   "metadata": {"name": "canary", "namespace": "pr-agent-isolated"},
                   "spec": {"replicas": 1, "strategy": {"blueGreen": {"previewReplicaCount": 1}},
                            "template": {"metadata": {"labels": {"app": "canary"}}, "spec": {}}}}
        cluster = self.cluster(reach={"pr-agent-reviewer": True})
        with self.assertRaises(RuntimeError):
            self.install(cluster, self.rendered_objects() + [rollout], clock=count(0, 1).__next__, timeout=20)
        self.assertNotIn(("Rollout", "canary"), cluster["objects"])

    def test_unreadable_or_empty_api_endpoint_slices_fail_closed(self):
        for slices, message in ((None, "could not read the API server's EndpointSlices.*forbidden"),
                                ({"items": []}, "list no TCP backend")):
            with self.subTest(slices=slices):
                cluster = self.cluster()
                cluster["slices"] = slices
                self.fail_install(cluster, self.rendered_objects(), message)
                self.assertEqual(cluster["checks"], [])

    def test_blocked_result_counts_only_while_the_control_reaches_the_api_server(self):
        # An unenforcing cluster during an API server restart: the reviewer's connection is
        # refused, but so is the control's, which proves nothing.
        cluster = self.cluster(reach={"pr-agent-isolation-control": False})
        self.fail_install(cluster, self.rendered_objects(), "control pod could not reach")
        # Reachable before the runtime's check but not after it, every round.
        cluster = self.cluster(reach={"pr-agent-isolation-control": [True, False] * 50})
        self.fail_install(cluster, self.rendered_objects(), "control pod could not reach")
        # Once the control reaches it on both sides of the check, the blocked result counts.
        cluster = self.cluster(reach={"pr-agent-isolation-control": [False, True, True, True, True]})
        self.install(cluster, self.rendered_objects())
        self.assertEqual(cluster["events"][-1][0], "workloads")
        self.assertEqual(cluster["checks"].count("pr-agent-reviewer"), 2)

    def test_reachable_api_failed_dns_or_stuck_pod_leaves_workloads_at_zero(self):
        for kwargs, message in (({"reach": {"pr-agent-reviewer": True}}, "blocked destination 10.96.0.1:443 is reachable"),
                                ({"dns": {"pr-agent-reviewer": False}}, "allowed DNS lookup failed"),
                                ({"phases": {"pr-agent-reviewer": "Pending"}}, "is still Pending"),
                                ({"phases": {"pr-agent-isolation-control": "Failed"}}, "stopped")):
            with self.subTest(kwargs=kwargs):
                self.fail_install(self.cluster(**kwargs), self.rendered_objects(), message)

    def test_enabled_shepherd_is_probed_under_its_own_labels(self):
        cluster = self.cluster()
        self.install(cluster, self.with_shepherd(self.rendered_objects()))
        self.assertEqual(cluster["checks"], ["pr-agent-isolation-control", "pr-agent-reviewer",
                                             "pr-agent-isolation-control"] * 1
                         + ["pr-agent-isolation-control", "pr-agent-shepherd", "pr-agent-isolation-control"])
        shepherd = next(pod for pod in cluster["pods"].values()
                        if pod["metadata"]["labels"]["app.kubernetes.io/name"] == "pr-agent-shepherd")
        self.assertEqual(shepherd["spec"]["serviceAccountName"], "pr-agent-shepherd")
        # A site rule that lets only the shepherd reach the API server stops the install.
        cluster = self.cluster(reach={"pr-agent-shepherd": True})
        self.fail_install(cluster, self.with_shepherd(self.rendered_objects()), "pr-agent-shepherd: .*reachable")
        # A disabled shepherd gets no probe pod.
        cluster = self.cluster()
        self.install(cluster, self.rendered_objects())
        self.assertNotIn("pr-agent-shepherd", cluster["checks"])
        # A KEDA scaler could start a zero-replica shepherd, so it is probed too.
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "shepherd", "namespace": "pr-agent-isolated"},
                  "spec": {"scaleTargetRef": {"name": "pr-agent-shepherd"}}}
        cluster = self.cluster(reach={"pr-agent-shepherd": True})
        self.fail_install(cluster, self.rendered_objects() + [scaler], "pr-agent-shepherd: .*reachable")

    def test_a_failed_probe_still_takes_a_worker_offline(self):
        objects = self.with_shepherd(self.rendered_objects())
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "shepherd", "namespace": "pr-agent-isolated"},
                  "spec": {"scaleTargetRef": {"name": "pr-agent-shepherd"}}}
        cluster = self.cluster()
        self.install(cluster, objects + [scaler])
        self.assertEqual(cluster["objects"]["Deployment", "pr-agent-shepherd"]["spec"]["replicas"], 1)
        # The overlay takes the shepherd offline and pauses its scaler; the probe then fails.
        objects = self.with_shepherd(objects, replicas=0)
        scaler["metadata"]["annotations"] = {"autoscaling.keda.sh/paused-replicas": "0"}
        cluster["reach"]["pr-agent-reviewer"] = True
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects + [scaler], clock=count(0, 1).__next__, timeout=20)
        # Only the pause goes out before the probe; KEDA then scales the shepherd to zero itself.
        self.assertEqual(cluster["objects"]["ScaledObject", "shepherd"], scaler)
        self.assertEqual(cluster["objects"]["Deployment", "pr-agent-reviewer"]["spec"]["replicas"], 1)

    def test_a_paused_scaler_target_waits_for_the_probe(self):
        objects = self.with_shepherd(self.rendered_objects())
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "shepherd", "namespace": "pr-agent-isolated"},
                  "spec": {"scaleTargetRef": {"name": "pr-agent-shepherd"}}}
        cluster = self.cluster()
        self.install(cluster, objects + [scaler])
        # One reconciliation pauses the scaler and changes the shepherd template; the probe fails.
        objects = self.with_shepherd(objects, replicas=0)
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"):
                doc["spec"]["template"]["metadata"]["annotations"] = {"site/revision": "2"}
        scaler["metadata"]["annotations"] = {"autoscaling.keda.sh/paused-replicas": "0"}
        cluster["reach"]["pr-agent-reviewer"] = True
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects + [scaler], clock=count(0, 1).__next__, timeout=20)
        shepherd = cluster["objects"]["Deployment", "pr-agent-shepherd"]
        self.assertNotIn("annotations", shepherd["spec"]["template"]["metadata"])
        self.assertEqual(cluster["objects"]["ScaledObject", "shepherd"], scaler)

    def test_a_paused_scaled_job_waits_for_the_probe(self):
        job = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledJob",
               "metadata": {"name": "batch", "namespace": "pr-agent-isolated",
                            "annotations": {"autoscaling.keda.sh/paused-replicas": "0"}}, "spec": {}}
        cluster = self.cluster(reach={"pr-agent-reviewer": True})
        with self.assertRaises(RuntimeError):
            self.install(cluster, self.rendered_objects() + [job], clock=count(0, 1).__next__, timeout=20)
        self.assertNotIn(("ScaledJob", "batch"), cluster["objects"])

    def test_host_or_secondary_network_runtimes_are_refused_before_writing(self):
        for change in ({"hostNetwork": True}, "annotation"):
            objects = self.rendered_objects()
            for doc in objects:
                if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                    template = doc["spec"]["template"]
                    if change == "annotation":
                        template["metadata"]["annotations"] = {"k8s.v1.cni.cncf.io/networks": "macvlan"}
                    else:
                        template["spec"].update(change)
            with self.subTest(change=change), patch.object(installer.subprocess, "run") as kubectl, \
                    self.assertRaisesRegex(ValueError, "host network or a secondary network"):
                installer.reconcile(yaml.safe_dump_all(objects))
            kubectl.assert_not_called()

    def test_probe_tolerates_null_affinity_and_the_deprecated_account_field(self):
        reviewer = next(doc for doc in self.rendered_objects()
                        if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"))
        spec = reviewer["spec"]["template"]["spec"]
        spec["affinity"] = None
        spec["serviceAccount"] = spec.pop("serviceAccountName")
        pod = installer.probe_pod(reviewer, 60)
        self.assertEqual(pod["spec"]["serviceAccountName"], "pr-agent-reviewer")
        self.assertNotIn("affinity", pod["spec"])
        control = installer.probe_pod(reviewer, 60, {"app.kubernetes.io/name": "pr-agent-isolation-control"})
        self.assertNotIn("serviceAccountName", control["spec"])

    def test_an_hpa_targeting_the_shepherd_gets_it_probed(self):
        hpa = {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
               "metadata": {"name": "pr-agent-shepherd", "namespace": "pr-agent-isolated"},
               "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment",
                                           "name": "pr-agent-shepherd"}, "minReplicas": 0, "maxReplicas": 1}}
        cluster = self.cluster(reach={"pr-agent-shepherd": True})
        self.fail_install(cluster, self.rendered_objects() + [hpa], "pr-agent-shepherd: .*reachable")
        self.assertNotIn(("HorizontalPodAutoscaler", "pr-agent-shepherd"), cluster["objects"])

    def test_a_rollout_workload_ref_counts_as_running_its_deployment(self):
        rollout = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
                   "metadata": {"name": "shepherd-rollout", "namespace": "pr-agent-isolated"},
                   "spec": {"replicas": 1, "workloadRef": {"apiVersion": "apps/v1", "kind": "Deployment",
                                                           "name": "pr-agent-shepherd"}}}
        objects = self.rendered_objects() + [rollout]
        cluster = self.cluster()
        self.install(cluster, objects)
        self.assertIn("pr-agent-shepherd", cluster["checks"])
        # A changed template for the referenced Deployment waits for the probe.
        cluster["events"].clear()
        cluster["reach"]["pr-agent-shepherd"] = True
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"):
                doc["spec"]["template"]["metadata"]["annotations"] = {"site/revision": "2"}
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects, clock=count(0, 1).__next__, timeout=20)
        shepherd = cluster["objects"]["Deployment", "pr-agent-shepherd"]
        self.assertNotIn("annotations", shepherd["spec"]["template"]["metadata"])

    def test_a_missing_autoscaled_target_is_not_recreated_before_the_probe(self):
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "shepherd", "namespace": "pr-agent-isolated"},
                  "spec": {"scaleTargetRef": {"name": "pr-agent-shepherd"}}}
        cluster = self.cluster(reach={"pr-agent-reviewer": True})
        with self.assertRaises(RuntimeError):
            self.install(cluster, self.rendered_objects() + [scaler], clock=count(0, 1).__next__, timeout=20)
        self.assertNotIn(("Deployment", "pr-agent-shepherd"), cluster["objects"])
        self.assertIn(("Deployment", "pr-agent-reviewer"), cluster["objects"])

    def test_a_zero_replica_rollout_waits_for_the_probe(self):
        rollout = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
                   "metadata": {"name": "canary", "namespace": "pr-agent-isolated"},
                   "spec": {"replicas": 0, "strategy": {"blueGreen": {"previewReplicaCount": 1}},
                            "template": {"metadata": {"labels": {"app": "canary"}}, "spec": {}}}}
        with patch.object(installer, "ensure_seed"), patch.object(installer, "create_absent"), \
                patch.object(installer, "probe", side_effect=RuntimeError("not enforced")), \
                patch.object(installer, "apply") as apply, self.assertRaises(RuntimeError):
            installer.reconcile(yaml.safe_dump_all(self.rendered_objects() + [rollout]))
        submitted = [item["kind"] for call in apply.call_args_list for item in call.args[0].get("items", [])]
        self.assertNotIn("Rollout", submitted)
        self.assertIn("Deployment", submitted)

    def test_horizontal_pod_autoscalers_wait_for_the_probe(self):
        hpa = {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
               "metadata": {"name": "pr-agent-reviewer", "namespace": "pr-agent-isolated"},
               "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment",
                                           "name": "pr-agent-reviewer"}, "minReplicas": 1, "maxReplicas": 3}}
        cluster = self.cluster(reach={"pr-agent-reviewer": True})
        with self.assertRaises(RuntimeError):
            self.install(cluster, self.rendered_objects() + [hpa], clock=count(0, 1).__next__, timeout=20)
        self.assertNotIn(("HorizontalPodAutoscaler", "pr-agent-reviewer"), cluster["objects"])
        cluster = self.cluster()
        self.install(cluster, self.rendered_objects() + [hpa])
        self.assertIn(("HorizontalPodAutoscaler", "pr-agent-reviewer"), cluster["objects"])

    def test_a_workload_with_a_live_scaler_waits_for_the_probe(self):
        # A scaler named after its target, as KEDA users often do, is not mistaken for the runtime.
        scaler = {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
                  "metadata": {"name": "pr-agent-shepherd", "namespace": "pr-agent-isolated"},
                  "spec": {"scaleTargetRef": {"name": "pr-agent-shepherd"}}}
        objects = self.rendered_objects() + [scaler]
        cluster = self.cluster()
        self.install(cluster, objects)
        cluster["events"].clear()
        cluster["reach"]["pr-agent-reviewer"] = True
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"):
                doc["spec"]["template"]["metadata"]["annotations"] = {"site/revision": "2"}
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects, clock=count(0, 1).__next__, timeout=20)
        shepherd = cluster["objects"]["Deployment", "pr-agent-shepherd"]
        self.assertNotIn("annotations", shepherd["spec"]["template"]["metadata"])
        # The scaled shepherd is not in an early zero-replica batch either.
        self.assertFalse([e for e in cluster["events"] if e[0] == "workloads" and "pr-agent-shepherd" in e[1]])

    def test_a_timed_out_call_does_not_hide_an_earlier_observation(self):
        cluster = self.cluster(dns={"pr-agent-reviewer": False})
        fake, checks = cluster["kubectl"], []

        def kubectl(args, **kwargs):
            if "exec" in args:
                checks.append(1)
                if len(checks) > 3:
                    raise TimeoutExpired(args, kwargs["timeout"])
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        self.fail_install(cluster, self.rendered_objects(), "allowed DNS lookup failed")

    def test_a_pod_that_never_starts_is_reported_with_its_waiting_reason(self):
        cluster = self.cluster()
        fake = cluster["kubectl"]

        def kubectl(args, **kwargs):
            if "get" in args and "pod" in args and "-reviewer-" in " ".join(args):
                status = {"phase": "Pending", "containerStatuses": [
                    {"state": {"waiting": {"reason": "ImagePullBackOff"}}}]}
                return CompletedProcess(args, 0, stdout=json.dumps({"status": status}), stderr="")
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        self.fail_install(cluster, self.rendered_objects(), "still ImagePullBackOff")

    def test_runtimes_in_different_namespaces_are_refused_before_writing(self):
        objects = self.with_shepherd(self.rendered_objects())
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-shepherd"):
                doc["metadata"]["namespace"] = "elsewhere"
        with patch.object(installer.subprocess, "run") as kubectl, self.assertRaisesRegex(ValueError, "namespace"):
            installer.reconcile(yaml.safe_dump_all(objects))
        kubectl.assert_not_called()

    def test_control_pod_keeps_the_runtime_node_pool_only(self):
        reviewer = next(doc for doc in self.rendered_objects()
                        if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"))
        nodes = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": "kubernetes.io/arch", "operator": "In", "values": ["arm64"]}]}]}}
        reviewer["spec"]["template"]["spec"]["affinity"] = {"nodeAffinity": nodes, "podAffinity": {"x": 1}}
        control = installer.probe_pod(reviewer, 60, {"app.kubernetes.io/name": "pr-agent-isolation-control"})
        self.assertEqual(control["spec"]["affinity"], {"nodeAffinity": nodes})

    def test_every_probe_call_is_bounded_by_the_deadline(self):
        cluster = self.cluster()
        fake, stalled = cluster["kubectl"], [1]

        def kubectl(args, **kwargs):
            if "get" in args and "pod" in args and stalled:
                stalled.pop()
                raise TimeoutExpired(args, kwargs["timeout"])
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        self.install(cluster, self.rendered_objects(), timeout=20)
        probe_calls = [(args, kwargs) for args, kwargs in cluster["calls"]
                       if any(verb in args for verb in ("exec", "delete"))
                       or "get" in args and ("pod" in args or "endpointslices" in args or "service" in args) or "create" in args and installer.PROBE in kwargs.get("input", "")]
        self.assertEqual(sum("create" in args for args, _ in probe_calls), 3)
        self.assertTrue(probe_calls)
        for args, kwargs in probe_calls:
            with self.subTest(args=args[:4]):
                # Cleanup has its own bound, so it still runs after the probe's deadline.
                self.assertLessEqual(kwargs["timeout"], installer.CALL_TIMEOUT if "delete" in args else 20)
                if "exec" not in args:
                    self.assertTrue(any(arg.startswith("--request-timeout=") for arg in args))
        self.assertEqual(cluster["events"][-1][0], "workloads")

    def test_cleanup_is_bounded_and_keeps_the_probe_error(self):
        cluster = self.cluster(reach={"pr-agent-reviewer": True})
        fake = cluster["kubectl"]

        def kubectl(args, **kwargs):
            if "delete" in args:
                self.assertEqual(kwargs["timeout"], installer.CALL_TIMEOUT)
                raise TimeoutExpired(args, kwargs["timeout"])
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        with patch.object(installer.sys, "stderr") as stderr, \
                self.assertRaisesRegex(RuntimeError, "is reachable"):
            self.install(cluster, self.rendered_objects(), clock=count(0, 1).__next__, timeout=20)
        self.assertIn("could not delete", "".join(c.args[0] for c in stderr.write.call_args_list))

    def test_probe_create_failure_still_removes_what_was_created(self):
        cluster = self.cluster()
        fake = cluster["kubectl"]

        def kubectl(args, **kwargs):
            if "create" in args and json.loads(kwargs["input"])["kind"] == "Pod" and json.loads(
                    kwargs["input"])["metadata"]["labels"]["app.kubernetes.io/name"] == "pr-agent-reviewer":
                return CompletedProcess(args, 1, stdout="", stderr="exceeded quota: compute")
            return fake(args, **kwargs)

        cluster["kubectl"] = kubectl
        self.fail_install(cluster, self.rendered_objects(), "exceeded quota")
        self.assertEqual(cluster["events"][-2:], [("deleted", "Pod"), ("deleted", "NetworkPolicy")])

    def test_existing_workloads_are_not_scaled_down_or_updated_before_the_probe(self):
        objects = self.rendered_objects()
        cluster = self.cluster()
        self.install(cluster, objects)
        cluster["events"].clear()
        cluster["reach"]["pr-agent-reviewer"] = True
        for doc in objects:
            if doc["kind"] == "Deployment":
                doc["spec"]["template"]["metadata"].setdefault("annotations", {})["site/revision"] = "2"
        with self.assertRaises(RuntimeError):
            self.install(cluster, objects, clock=count(0, 1).__next__, timeout=20)
        reviewer = cluster["objects"]["Deployment", "pr-agent-reviewer"]
        self.assertEqual(reviewer["spec"]["replicas"], 1)
        self.assertNotIn("annotations", reviewer["spec"]["template"]["metadata"])

    def test_probe_and_control_pods_carry_no_credentials(self):
        objects = self.rendered_objects()
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                doc["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.example/reviewer@sha256:" + "a" * 64
                reviewer = doc["spec"]["template"]
        cluster = self.cluster()
        self.install(cluster, objects)
        pods = {pod["metadata"]["labels"]["app.kubernetes.io/name"]: pod for pod in cluster["pods"].values()}
        probe, control = pods["pr-agent-reviewer"], pods["pr-agent-isolation-control"]
        self.assertEqual(probe["metadata"]["labels"],
                         {**reviewer["metadata"]["labels"], "pod-template-hash": "isolation-probe"})
        self.assertEqual(probe["spec"]["serviceAccountName"], reviewer["spec"]["serviceAccountName"])
        # The control pod is selected by the runtime policies' default deny and its own allow only.
        self.assertNotIn("serviceAccountName", control["spec"])
        run = control["metadata"]["labels"][installer.CONTROL_LABEL]
        self.assertEqual(cluster["policy"]["spec"]["podSelector"], {"matchLabels": {installer.CONTROL_LABEL: run}})
        self.assertNotIn(installer.CONTROL_LABEL, probe["metadata"]["labels"])
        for pod in (probe, control):
            spec = pod["spec"]
            self.assertEqual(pod["metadata"]["namespace"], "pr-agent-isolated")
            self.assertEqual(spec["securityContext"], reviewer["spec"]["securityContext"])
            self.assertIs(spec["automountServiceAccountToken"], False)
            self.assertEqual(spec["restartPolicy"], "Never")
            self.assertNotIn("volumes", spec)
            container, = spec["containers"]
            self.assertEqual(container["image"], reviewer["spec"]["containers"][0]["image"])
            self.assertEqual(container["securityContext"], reviewer["spec"]["containers"][0]["securityContext"])
            self.assertNotIn("envFrom", container)
            self.assertNotIn("volumeMounts", container)
            # Never Ready, so never an endpoint of a Service that selects the runtime's labels.
            self.assertGreater(container["readinessProbe"]["initialDelaySeconds"], spec["activeDeadlineSeconds"])

    def test_probe_ignores_reviewer_anti_affinity_and_has_a_name_per_run(self):
        objects = self.rendered_objects()
        anti = {"requiredDuringSchedulingIgnoredDuringExecution": [{
            "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "pr-agent-reviewer"}},
            "topologyKey": "kubernetes.io/hostname"}]}
        nodes = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": "pool", "operator": "In", "values": ["review"]}]}]}}
        for doc in objects:
            if (doc["kind"], doc["metadata"]["name"]) == ("Deployment", "pr-agent-reviewer"):
                doc["spec"]["template"]["spec"]["affinity"] = {"podAntiAffinity": anti, "nodeAffinity": nodes,
                                                               "podAffinity": anti}
                reviewer = doc
        first, second = installer.probe_pod(reviewer, 60), installer.probe_pod(reviewer, 60)
        self.assertEqual(first["spec"]["affinity"], {"nodeAffinity": nodes})
        self.assertIn("podAntiAffinity", reviewer["spec"]["template"]["spec"]["affinity"])
        self.assertNotEqual(first["metadata"]["name"], second["metadata"]["name"])
        self.assertTrue(first["metadata"]["name"].startswith(installer.PROBE + "-"))

    def test_other_pod_creating_resources_wait_for_the_probe(self):
        extra = [{"apiVersion": api, "kind": kind, "metadata": {"name": f"x{i}", "namespace": "pr-agent-isolated"}}
                 for i, (api, kind) in enumerate((("serving.knative.dev/v1", "Configuration"),
                                                  ("apps.kruise.io/v1alpha1", "BroadcastJob"),
                                                  ("argoproj.io/v1alpha1", "Workflow"),
                                                  ("apps.openshift.io/v1", "DeploymentConfig")))]
        with patch.object(installer, "ensure_seed"), patch.object(installer, "create_absent"), \
                patch.object(installer, "probe", side_effect=RuntimeError("not enforced")), \
                patch.object(installer, "apply") as apply, self.assertRaises(RuntimeError):
            installer.reconcile(yaml.safe_dump_all(self.rendered_objects() + extra))
        submitted = {item["kind"] for call in apply.call_args_list for item in call.args[0].get("items", [])}
        self.assertFalse(submitted & {"Configuration", "BroadcastJob", "Workflow", "DeploymentConfig"})

    def test_probe_timeout_must_be_finite(self):
        for value in ("inf", "nan", "0", "100000"):
            with self.subTest(value=value):
                result = run([sys.executable, "-I", str(K8S / "apply-isolated.py"), "--probe-timeout", value],
                             input="", capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("--probe-timeout must be", result.stderr)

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
        pod = installer.probe_pod(reviewer, 60)
        for field in ("dnsPolicy", "dnsConfig", "runtimeClassName"):
            self.assertEqual(pod["spec"][field], template["spec"][field])
        self.assertEqual(pod["metadata"]["labels"]["sidecar.istio.io/inject"], "false")
        self.assertEqual(pod["metadata"]["annotations"]["sidecar.istio.io/inject"], "false")

    def test_transient_status_errors_are_retried(self):
        cluster = self.cluster()
        fake, failures = cluster["kubectl"], [1]

        def kubectl(args, **kwargs):
            if "get" in args and "pod" in args and failures:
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
                                              "metadata": {"name": "pr-agent-canary", "namespace": "pr-agent-isolated"}}]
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


class CheckScriptTests(TestCase):
    """Run the probe pods' check script locally against a listening or a closed port."""

    def check(self, port, name="localhost", *options):
        env = {"KUBERNETES_SERVICE_HOST": "127.0.0.1", "KUBERNETES_SERVICE_PORT": str(port),
               "PROBE_DNS_NAME": name, "PATH": os.environ.get("PATH", "")}
        result = run([sys.executable, "-I", "-c", installer.CHECK_SCRIPT, *options], env=env,
                     capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    @staticmethod
    def closed_port():
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            return closed.getsockname()[1]

    def test_closed_port_with_working_dns(self):
        result = self.check(self.closed_port())
        self.assertEqual((result["dns"], result["reach"]), (True, False))

    def test_listening_port_is_reachable(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            result = self.check(server.getsockname()[1])
        self.assertTrue(result["reach"])

    def test_failed_dns_is_reported(self):
        result = self.check(self.closed_port(), name="probe.invalid")
        self.assertFalse(result["dns"])

    @staticmethod
    @contextlib.contextmanager
    def listener_with_a_refused_ipv6_twin():
        """A listener on 127.0.0.1 whose port this test holds on ::1, bound but not listening, so it is refused.

        Linux refuses a connect to a bound socket that is not listening, so the port stays held for the whole
        test and nothing else can listen there. macOS drops such a connect instead, which would wait out the
        script's connect timeout, so there the port is let go just before the check runs: another process
        would have to bind that one ephemeral port on ::1 within the moment a subprocess takes to start.
        Without IPv6 a connect to ::1 fails at once, and nothing can listen there either.
        """
        for _ in range(20):
            try:
                held = socket.socket(socket.AF_INET6)
            except OSError:
                held = None
            if held:
                try:
                    held.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    held.bind(("::1", 0))
                except OSError:  # No IPv6 loopback address.
                    held.close()
                    held = None
            server = socket.socket()
            try:
                server.bind(("127.0.0.1", held.getsockname()[1] if held else 0))
            except OSError as err:
                server.close()
                if held:
                    held.close()
                if err.errno == errno.EADDRINUSE:
                    continue
                raise
            with server, contextlib.closing(held) if held else contextlib.nullcontext():
                server.listen()
                if held and sys.platform == "darwin":
                    held.close()
                yield server
            return
        raise AssertionError("no port free on both 127.0.0.1 and ::1")

    def test_every_resolved_api_address_must_be_blocked(self):
        # The primary address is blocked, but another address the name resolves to is reachable,
        # as with a dual-stack cluster's second API Service IP.
        # The primary is ::1 on the listener's port, which this test holds there so that it is refused at once:
        # an address that never answers would wait out the script's whole connect timeout.
        with self.listener_with_a_refused_ipv6_twin() as server:
            port = server.getsockname()[1]
            env = {"KUBERNETES_SERVICE_HOST": "::1", "KUBERNETES_SERVICE_PORT": str(port),
                   "PROBE_DNS_NAME": "127.0.0.1", "PATH": os.environ.get("PATH", "")}
            result = run([sys.executable, "-I", "-c", installer.CHECK_SCRIPT], env=env, capture_output=True,
                         text=True, timeout=30)
        result = json.loads(result.stdout)
        self.assertTrue(result["reach"])
        self.assertEqual(result["target"], f"127.0.0.1:{port}")
        self.assertTrue(result["error"].startswith(f"[::1]:{port}: "), result)  # The primary was tried, and failed.

    def run_check(self, mode, endpoints, host="192.0.2.1", port=9):
        env = {"KUBERNETES_SERVICE_HOST": host, "KUBERNETES_SERVICE_PORT": str(port),
               "PROBE_DNS_NAME": "localhost", "PATH": os.environ.get("PATH", "")}
        result = run([sys.executable, "-I", "-c", installer.CHECK_SCRIPT, mode, json.dumps(endpoints)], env=env,
                     capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_reachable_api_backend_fails_the_runtime_check(self):
        # The Service address is blocked, but a backend the CNI would reach directly is not.
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            backend = server.getsockname()[1]
            result = self.run_check("runtime", [["127.0.0.1", backend]], host="127.0.0.1",
                                    port=self.closed_port())
        self.assertTrue(result["reach"])
        self.assertEqual(result["target"], f"127.0.0.1:{backend}")

    def test_the_control_must_reach_every_api_backend(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            service = server.getsockname()[1]
            closed = self.closed_port()
            result = self.run_check("control", [["127.0.0.1", closed]], host="127.0.0.1", port=service)
        self.assertFalse(result["reach"])
        self.assertEqual(result["target"], f"127.0.0.1:{closed}")

    def test_control_skips_the_dns_lookup(self):
        self.assertTrue(self.check(self.closed_port(), "probe.invalid", "control")["dns"])

    def test_a_lookup_that_hangs_is_cut_off_and_reported(self):
        script = installer.CHECK_SCRIPT.replace("socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)",
                                                "__import__('time').sleep(60)")
        script = script.replace("worker.join(10)", "worker.join(0.2)")
        env = {"KUBERNETES_SERVICE_HOST": "127.0.0.1", "KUBERNETES_SERVICE_PORT": str(self.closed_port()),
               "PATH": os.environ.get("PATH", "")}
        self.assertIn("worker.join(0.2)", script)
        result = run([sys.executable, "-I", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(result.stdout)["dns_error"], "timed out after 10s", result.stderr)
