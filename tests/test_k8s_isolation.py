"""Credential and state boundaries of the optional isolated Kubernetes profile."""
import json
from pathlib import Path
import unittest

import yaml


PROFILE = Path(__file__).resolve().parents[1] / "k8s" / "isolated"


class IsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = yaml.safe_load((PROFILE / "kustomization.yaml").read_text())["resources"]
        cls.objects = {}
        for filename in resources:
            for item in yaml.safe_load_all((PROFILE / filename).read_text()):
                key = item["kind"], item["metadata"]["name"]
                if key in cls.objects:
                    raise ValueError(f"Duplicate Kubernetes resource {key}")
                cls.objects[key] = item

    def pod(self, role):
        return self.objects["Deployment", "pr-agent-" + role]["spec"]["template"]["spec"]

    def container(self, role, name):
        return next(c for c in self.pod(role)["containers"] if c["name"] == name)

    def mounts(self, role, name):
        pod = self.pod(role)
        volumes = {v["name"]: v for v in pod.get("volumes", [])}
        return {m["mountPath"]: (m, volumes[m["name"]])
                for m in self.container(role, name).get("volumeMounts", [])}

    def test_python_commands_use_the_image_virtualenv(self):
        for role, name in (("shepherd", "shepherd"), ("setup", "setup")):
            with self.subTest(role=role):
                command = self.container(role, name)["command"]
                self.assertEqual(command[0], "/opt/reviewer/.venv/bin/python")

    def test_shepherd_state_is_the_private_child_of_its_journal_volume(self):
        env = {item["name"]: item.get("value") for item in self.container("shepherd", "shepherd")["env"]}
        mounts = self.mounts("shepherd", "shepherd")
        self.assertEqual(env["SHEPHERD_STATE_DIR"], "/worker/private")
        self.assertEqual(mounts["/worker"][1]["persistentVolumeClaim"]["claimName"], "pr-agent-worker-journal")

    def test_only_setup_can_update_the_named_configmap(self):
        roles = [v for (kind, _), v in self.objects.items() if kind in ("Role", "ClusterRole")]
        self.assertEqual(len(roles), 1)
        role, = roles
        self.assertEqual(role["rules"], [{
            "apiGroups": [""], "resources": ["configmaps"], "resourceNames": ["pr-agent-shepherd-settings"],
            "verbs": ["get", "update", "patch"]}])
        bindings = [v for (kind, _), v in self.objects.items() if kind in ("RoleBinding", "ClusterRoleBinding")]
        self.assertEqual(len(bindings), 1)
        binding, = bindings
        self.assertEqual(binding["roleRef"]["kind"], "Role")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual(binding["subjects"], [{
            "kind": "ServiceAccount", "name": "pr-agent-setup", "namespace": "pr-agent-isolated"}])

    def test_separate_service_accounts_and_runtime_tokens(self):
        for role in ("setup", "reviewer", "shepherd"):
            pod = self.pod(role)
            name = pod["serviceAccountName"]
            self.assertEqual(name, "pr-agent-" + role)
            self.assertFalse(self.objects["ServiceAccount", name]["automountServiceAccountToken"])
            self.assertEqual(pod["automountServiceAccountToken"], role == "setup")
            self.assertTrue(pod["securityContext"]["runAsNonRoot"])
            for container in pod["containers"]:
                self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
                self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(self.objects["Deployment", "pr-agent-setup"]["spec"]["replicas"], 1)
        setup = self.pod("setup")
        # Only the in-memory directory for the editor token: no state, secret or projected volume.
        self.assertEqual(setup.get("volumes"), [{"name": "editor-token",
                                                 "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}])
        self.assertEqual(self.container("setup", "setup")["volumeMounts"],
                         [{"name": "editor-token", "mountPath": "/run/pr-agent-setup"}])
        self.assertFalse(self.container("setup", "setup").get("envFrom"))

    def test_role_private_state_and_credentials(self):
        role_names = (("reviewer", "reviewer"), ("reviewer", "sync"), ("shepherd", "shepherd"))
        secrets = []
        for role, name in role_names:
            mounts = self.mounts(role, name)
            sources = self.container(role, name)["envFrom"]
            role_secrets = {s["secretRef"]["name"] for s in sources if "secretRef" in s}
            role_secrets.update(v["secret"]["secretName"] for m, v in mounts.values() if "secret" in v)
            secrets.append(role_secrets)
        for i, role_secrets in enumerate(secrets):
            self.assertTrue(role_secrets)
            for other in secrets[i + 1:]:
                self.assertFalse(role_secrets & other)

        reviewer, sync, worker = [self.mounts(*item) for item in role_names]
        self.assertEqual(reviewer["/repos"][1]["emptyDir"]["sizeLimit"], "20Gi")
        for name, size in (("reviewer", "2Gi"), ("sync", "22Gi")):
            container = self.container("reviewer", name)
            self.assertEqual(container["resources"]["requests"]["ephemeral-storage"], size)
        for role in ("reviewer", "shepherd"):
            context = self.pod(role)["securityContext"]
            self.assertEqual((context["fsGroup"], context["fsGroupChangePolicy"]), (10001, "OnRootMismatch"))
        self.assertTrue(reviewer["/repos"][0]["readOnly"])
        self.assertFalse(sync["/repos"][0].get("readOnly", False))
        self.assertEqual(reviewer["/repos"][1], sync["/repos"][1])
        self.assertNotEqual(reviewer["/tmp"][1]["name"], sync["/tmp"][1]["name"])
        self.assertFalse(any("persistentVolumeClaim" in vol for _, vol in sync.values()))
        def claims(mounts):
            return {v["persistentVolumeClaim"]["claimName"] for _, v in mounts.values()
                    if "persistentVolumeClaim" in v}
        self.assertEqual(claims(reviewer), {"pr-agent-review-state", "pr-agent-review-ledger"})
        self.assertEqual(claims(worker), {"pr-agent-worker-journal"})

    def test_both_runtimes_receive_directory_projection_and_default_to_no_repairs(self):
        cm = self.objects["ConfigMap", "pr-agent-shepherd-settings"]
        self.assertFalse(json.loads(cm["data"]["settings.json"])["enabled"])
        self.assertEqual(cm["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"], "IfNotPresent")
        for role in ("reviewer", "shepherd"):
            mount, volume = self.mounts(role, role)["/etc/assay/settings"]
            self.assertTrue(mount["readOnly"])
            self.assertNotIn("subPath", mount)
            self.assertEqual(volume["configMap"]["name"], cm["metadata"]["name"])
        self.assertEqual(self.objects["Deployment", "pr-agent-shepherd"]["spec"]["replicas"], 0)

    def test_cluster_api_and_dns_egress_require_specific_destinations(self):
        policies = [v["spec"] for (kind, _), v in self.objects.items() if kind == "NetworkPolicy"]
        deny = self.objects["NetworkPolicy", "pr-agent-default-deny"]["spec"]
        self.assertIn("Egress", deny["policyTypes"])
        self.assertEqual(deny["podSelector"], {})
        self.assertFalse(deny.get("egress"))

        for policy in policies:
            for rule in policy.get("egress", []):
                # Setup starts with zero egress until the site supplies its API address.
                self.assertEqual(policy["podSelector"], {"matchExpressions": [{
                    "key": "app.kubernetes.io/name", "operator": "In",
                    "values": ["pr-agent-reviewer", "pr-agent-shepherd"]}]})
                self.assertTrue(rule.get("to"))
                if any("ipBlock" in to for to in rule["to"]):
                    exclusions = {item["ipBlock"]["cidr"]: set(item["ipBlock"]["except"])
                                  for item in rule["to"]}
                    self.assertEqual(exclusions, {
                        "0.0.0.0/0": {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                      "100.64.0.0/10", "169.254.0.0/16"},
                        "::/0": {"fc00::/7", "fe80::/10"}})
                    self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 443}])
                    continue
                self.assertEqual({(p["port"], p["protocol"]) for p in rule["ports"]},
                                 {(53, "TCP"), (53, "UDP")})
                self.assertEqual(rule["to"], [{
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}])
