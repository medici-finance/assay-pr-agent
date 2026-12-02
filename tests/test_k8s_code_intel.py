"""The code-intel spike's deployment (k8s/code-intel) and image pins (code-intel/Dockerfile).

The service authenticates callers through the Kubernetes API, so these check what keeps it
locked down: who holds which token, what each container mounts, and where the pod may connect.
CI streams `k8s/` and the code-intel Dockerfile and npm manifest next to the tests.
"""
import json
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = ROOT / "k8s" / "code-intel"
DOCKERFILE = ROOT / "code-intel" / "Dockerfile"
NPM = ROOT / "code-intel" / "indexers" / "package.json"
GROUP = "code-intel.assay.medici-finance.dev"
AUDIENCE = "code-intel.assay.medici-finance.dev"
# Not applied with the rest: the patch that lets the reviewer call the service.
OPTIONAL = {"reviewer-client.yaml", "warm.yaml"}


def documents(names=None):
    for path in sorted(MANIFESTS.glob("*.yaml")):
        if path.name == "kustomization.yaml" or (names is not None and path.name not in names):
            continue
        for document in yaml.safe_load_all(path.read_text()):
            if document:
                yield document


class CodeIntelManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        applied = {p.name for p in MANIFESTS.glob("*.yaml")} - OPTIONAL
        cls.docs = list(documents(applied))
        cls.by = {(d["kind"], d["metadata"]["name"]): d for d in cls.docs}
        cls.pod = cls.by[("Deployment", "code-intel")]["spec"]["template"]["spec"]
        cls.containers = {c["name"]: c for c in cls.pod["containers"]}
        cls.fetch_pod = cls.by[("Deployment", "code-intel-fetch")]["spec"]["template"]["spec"]

    def test_kustomization_lists_every_manifest_but_the_client_patch(self):
        kustomization = yaml.safe_load((MANIFESTS / "kustomization.yaml").read_text())
        self.assertEqual(kustomization["namespace"], "pr-agent")
        self.assertEqual(sorted(kustomization["resources"]),
                         sorted(p.name for p in MANIFESTS.glob("*.yaml") if p.name not in {"kustomization.yaml", *OPTIONAL}))

    def test_pods_are_restricted(self):
        for pod in (self.pod, self.fetch_pod):
            security = pod["securityContext"]
            self.assertTrue(security["runAsNonRoot"])
            self.assertNotEqual(security["runAsUser"], 0)
            self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})
            self.assertIs(pod["automountServiceAccountToken"], False)
            self.assertIs(pod.get("shareProcessNamespace", False), False)
        self.assertEqual(self.pod["serviceAccountName"], "code-intel")
        # Its own identity, with no binding and no token.
        self.assertEqual(self.fetch_pod["serviceAccountName"], "code-intel-fetch")
        self.assertIs(self.by[("ServiceAccount", "code-intel-fetch")]["automountServiceAccountToken"], False)
        self.assertEqual(self.fetch_pod["securityContext"]["fsGroupChangePolicy"], "OnRootMismatch")
        containers = {**self.containers, **{"fetch": c for c in self.fetch_pod["containers"]}}
        self.assertEqual(len(self.fetch_pod["containers"]), 1)
        for name, container in containers.items():
            with self.subTest(container=name):
                context = container["securityContext"]
                self.assertIs(context["allowPrivilegeEscalation"], False)
                self.assertIs(context["readOnlyRootFilesystem"], True)
                self.assertEqual(context["capabilities"], {"drop": ["ALL"]})
                self.assertIn("cpu", container["resources"]["limits"])
                self.assertIn("memory", container["resources"]["limits"])
                for env in container.get("env", []):
                    self.assertNotRegex(env["name"], r"TOKEN|KEY|SECRET|PASSWORD|CURSOR|GITHUB|GITLAB")

    def test_only_the_api_container_holds_a_token_and_only_the_fetch_pod_holds_clones(self):
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        token = volumes["api-token"]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertNotIn("audience", token)  # the API server's own: it calls TokenReview with it
        mounts = {name: {m["name"]: m for m in c["volumeMounts"]} for name, c in self.containers.items()}
        self.assertEqual(sorted(self.containers), ["api", "worker"])
        self.assertIn("api-token", mounts["api"])
        self.assertNotIn("api-token", mounts["worker"])
        self.assertEqual(volumes["indexes"]["persistentVolumeClaim"]["claimName"], "code-intel-indexes")
        # The shared secret the fetch service asks for: the worker holds it, the api container not.
        secrets = [v for v in self.pod["volumes"] if "secret" in v]
        self.assertEqual([v["secret"]["secretName"] for v in secrets], ["code-intel-fetch-auth"])
        self.assertTrue(mounts["worker"][secrets[0]["name"]]["readOnly"])
        self.assertNotIn(secrets[0]["name"], mounts["api"])
        # No DNS in this pod: the worker finds the fetch service by its Service's variables.
        self.assertIs(self.pod["enableServiceLinks"], True)
        for container in self.containers.values():
            self.assertFalse(container.get("envFrom"))

        [fetch] = self.fetch_pod["containers"]
        self.assertEqual(fetch["args"], ["fetch"])
        fetch_volumes = {v["name"]: v for v in self.fetch_pod["volumes"]}
        fetch_mounts = {m["name"]: m for m in fetch["volumeMounts"]}
        self.assertEqual(fetch_volumes["clones"]["persistentVolumeClaim"]["claimName"], "code-intel-clones")
        self.assertFalse(fetch_mounts["clones"].get("readOnly", False))
        secrets = {v["secret"]["secretName"]: v for v in self.fetch_pod["volumes"] if "secret" in v}
        self.assertEqual(sorted(secrets), ["code-intel-fetch-auth", "code-intel-fetch-credentials"])
        self.assertIs(secrets["code-intel-fetch-credentials"]["secret"]["optional"], True)
        for v in secrets.values():
            self.assertTrue(fetch_mounts[v["name"]]["readOnly"])
        self.assertFalse(fetch.get("envFrom"))
        service = self.by[("Service", "code-intel-fetch")]["spec"]
        self.assertEqual(service["selector"], {"app.kubernetes.io/name": "code-intel-fetch"})
        self.assertEqual([p["port"] for p in service["ports"]], [8081])

    def test_the_reviewer_volume_and_its_node_coupling_are_gone(self):
        # A storage driver that allows one mount per volume refuses a second mount of the
        # reviewer's ReadWriteOnce volume, so no pod may mount it or follow it to its node.
        def claims(pod):
            return sorted(v["persistentVolumeClaim"]["claimName"] for v in pod["volumes"] if "persistentVolumeClaim" in v)
        self.assertEqual(claims(self.pod), ["code-intel-indexes"])
        self.assertEqual(claims(self.fetch_pod), ["code-intel-clones"])
        for pod in (self.pod, self.fetch_pod):
            self.assertNotIn("affinity", pod)
            for container in pod["containers"]:
                self.assertNotIn("/repos", [m["mountPath"] for m in container["volumeMounts"]])
        for claim in ("code-intel-indexes", "code-intel-clones"):
            pvc = self.by[("PersistentVolumeClaim", claim)]
            self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])

    def test_service_identity_can_only_review(self):
        binding = self.by[("ClusterRoleBinding", "code-intel-auth-delegator")]
        self.assertEqual(binding["roleRef"]["name"], "system:auth-delegator")
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "code-intel", "namespace": "pr-agent"}])
        bound = [d for d in self.docs if d["kind"] in ("RoleBinding", "ClusterRoleBinding")
                 and any(s.get("name") == "code-intel" for s in d["subjects"])]
        self.assertEqual(bound, [binding])

    def test_only_the_reviewer_identity_may_call(self):
        role = self.by[("Role", "code-intel-client")]
        self.assertEqual(role["rules"], [{"apiGroups": [GROUP], "resources": ["indexes"], "verbs": ["get", "create"]}])
        binding = self.by[("RoleBinding", "code-intel-client")]
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "pr-agent", "namespace": "pr-agent"}])
        api = {e["name"]: e.get("value") for e in self.containers["api"]["env"]}
        self.assertEqual(api["CODE_INTEL_AUDIENCE"], AUDIENCE)
        for document in self.docs:
            if document["kind"] in ("Role", "ClusterRole"):
                for rule in document["rules"]:
                    self.assertNotIn("*", rule["verbs"] + rule.get("resources", []) + rule.get("apiGroups", []))

    def test_client_patch_mounts_an_audience_token_into_the_reviewer_and_sync_only(self):
        patch = next(documents({"reviewer-client.yaml"}))
        spec = patch["spec"]["template"]["spec"]
        self.assertEqual(spec["serviceAccountName"], "pr-agent")
        self.assertEqual([c["name"] for c in spec["containers"]], ["reviewer", "sync"])
        sync = {e["name"]: e["value"] for e in spec["containers"][1]["env"]}
        self.assertEqual(sync["REVIEW_CODE_INTEL_TOKEN"], "/var/run/code-intel/token")
        self.assertTrue(sync["REVIEW_CODE_INTEL_URL"].startswith("http://code-intel:"))
        token = spec["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertEqual(token["audience"], AUDIENCE)
        self.assertLessEqual(token["expirationSeconds"], 3600)

    def test_network_policy(self):
        policy = self.by[("NetworkPolicy", "code-intel")]["spec"]
        self.assertEqual(sorted(policy["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(policy["ingress"], [{"from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "pr-agent"}}},
                                                       {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "code-intel-warm"}}}],
                                              "ports": [{"protocol": "TCP", "port": 8080}]}])
        warm = self.by[("NetworkPolicy", "code-intel-warm")]["spec"]
        self.assertEqual(sorted(warm["policyTypes"]), ["Egress", "Ingress"])
        self.assertNotIn("ingress", warm)
        self.assertEqual(warm["egress"][-1], {"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "code-intel"}}}],
                                              "ports": [{"protocol": "TCP", "port": 8080}]})
        # Otherwise DNS only.
        for rule in warm["egress"][:-1]:
            self.assertEqual(sorted(p["port"] for p in rule["ports"]), [53, 53])
        self.assertEqual(len(warm["egress"]), 3)
        # The API server: a single address, on the API server's ports. Then the fetch service
        # on its port, and nothing else: no DNS, no internet.
        api, fetch = policy["egress"]
        [destination] = api["to"]
        self.assertTrue(destination["ipBlock"]["cidr"].endswith("/32"))
        self.assertNotIn("except", destination["ipBlock"])
        self.assertEqual(sorted(p["port"] for p in api["ports"]), [443, 6443])
        self.assertEqual(fetch, {"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "code-intel-fetch"}}}],
                                 "ports": [{"protocol": "TCP", "port": 8081}]})
        # The fetch pod: reached from the code-intel pod only; DNS, then the forge over HTTPS on
        # public addresses only.
        fetch_policy = self.by[("NetworkPolicy", "code-intel-fetch")]["spec"]
        self.assertEqual(fetch_policy["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "code-intel-fetch"}})
        self.assertEqual(sorted(fetch_policy["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(fetch_policy["ingress"], [{"from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "code-intel"}}}],
                                                    "ports": [{"protocol": "TCP", "port": 8081}]}])
        dns, dns_any, forge = fetch_policy["egress"]
        for rule in (dns, dns_any):
            self.assertEqual(sorted(p["port"] for p in rule["ports"]), [53, 53])
        self.assertEqual(forge["ports"], [{"protocol": "TCP", "port": 443}])
        blocked = {cidr for block in forge["to"] for cidr in block["ipBlock"]["except"]}
        self.assertLessEqual({"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
                              "fc00::/7", "fe80::/10"}, blocked)
        # No other policy selects the fetch pod or opens a way to it.
        for name, doc in self.by.items():
            if name[0] == "NetworkPolicy" and name[1] != "code-intel-fetch":
                self.assertNotEqual(doc["spec"]["podSelector"].get("matchLabels"), {"app.kubernetes.io/name": "code-intel-fetch"})
        client = self.by[("NetworkPolicy", "pr-agent-to-code-intel")]["spec"]
        self.assertEqual(client["egress"], [{"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "code-intel"}}}],
                                             "ports": [{"protocol": "TCP", "port": 8080}]}])

    def test_the_nightly_warming_run_is_restricted(self):
        job = next(documents({"warm.yaml"}))["spec"]
        self.assertEqual(job["concurrencyPolicy"], "Forbid")
        template = job["jobTemplate"]["spec"]["template"]
        # Its own label: the reviewer's Service and policies, which select pr-agent, never reach it.
        self.assertEqual(template["metadata"]["labels"], {"app.kubernetes.io/name": "code-intel-warm"})
        pod = template["spec"]
        self.assertEqual(pod["serviceAccountName"], "pr-agent")
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        [container] = pod["containers"]
        self.assertEqual(container["command"], ["cursor-review-code-intel-warm"])
        context = container["securityContext"]
        self.assertIs(context["allowPrivilegeEscalation"], False)
        self.assertIs(context["readOnlyRootFilesystem"], True)
        self.assertEqual(context["capabilities"], {"drop": ["ALL"]})
        self.assertTrue(all(m["readOnly"] for m in container["volumeMounts"]))
        volumes = {v["name"]: v for v in pod["volumes"]}
        self.assertFalse([v for v in pod["volumes"] if "secret" in v])
        self.assertTrue(volumes["state"]["persistentVolumeClaim"]["readOnly"])
        self.assertTrue(volumes["repos"]["persistentVolumeClaim"]["readOnly"])
        token = volumes["code-intel-token"]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertEqual(token["audience"], AUDIENCE)
        self.assertLessEqual(token["expirationSeconds"], 3600)

    def test_repos_config_is_valid(self):
        config = json.loads(self.by[("ConfigMap", "code-intel-repos")]["data"]["repos.json"])
        for repo in config["repos"]:
            # Fetched into code-intel's own clone, from an https remote with no credential in it.
            self.assertNotIn("checkout", repo)
            self.assertRegex(repo["remote"], r"^https://[^/@?#]+/[^@?#]+$")


class CodeIntelImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOCKERFILE.read_text()

    def test_base_images_are_pinned_by_digest(self):
        for line in self.text.splitlines():
            if line.startswith("FROM "):
                self.assertRegex(line.split()[1], r"@sha256:[0-9a-f]{64}$", line)

    def test_every_download_is_checked(self):
        downloads = re.findall(r"curl [^\n]*?-o (\S+)", self.text)
        self.assertEqual(sorted(downloads), ["rust-analyzer.gz", "scip-go.tar.gz", "scip-java.jar"])
        for name in downloads:
            self.assertIn(f"  {name}\" | sha256sum -c -", self.text)
        for arg in re.findall(r"^ARG (\w*SHA256\w*)=(\S+)$", self.text, re.M):
            self.assertRegex(arg[1], r"^[0-9a-f]{64}$", arg[0])

    def test_npm_indexers_are_exact_and_installed_without_scripts(self):
        self.assertIn("npm ci --ignore-scripts", self.text)
        dependencies = json.loads(NPM.read_text())["dependencies"]
        self.assertEqual(set(dependencies), {"@sourcegraph/scip-python", "@sourcegraph/scip-typescript"})
        for name, version in dependencies.items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", name)
        args = dict(re.findall(r"^ARG (SCIP_\w+_VERSION)=(\S+)$", self.text, re.M))
        self.assertEqual(args["SCIP_PYTHON_VERSION"], dependencies["@sourcegraph/scip-python"])
        self.assertEqual(args["SCIP_TYPESCRIPT_VERSION"], dependencies["@sourcegraph/scip-typescript"])

    def test_runtime_has_no_interpreter_or_build_tool(self):
        final = self.text[self.text.rindex("\nFROM "):]
        self.assertIn("! command -v python3", final)
        self.assertNotRegex(final, r"\b(gradle|maven|mvn|pip|rustc)\b")
        self.assertIn("USER 65532:65532", final)


if __name__ == "__main__":
    unittest.main()
