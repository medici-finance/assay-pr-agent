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
# The reviewer's ServiceAccount, and the namespace and Deployment the opt-in policies pin it to.
CALLER = "pr-agent"
NAMESPACE = "pr-agent"
REVIEWER_DEPLOYMENT = "pr-agent"
POLICY = "ValidatingAdmissionPolicy"
BINDING = "ValidatingAdmissionPolicyBinding"
# Not applied with the rest: the patch that lets the reviewer call the service, the one that takes
# that back, and the nightly warming run.
OPTIONAL = {"reviewer-client.yaml", "reviewer-client-remove.yaml", "warm.yaml"}
# Not applied with the rest either, and in a directory of its own: the admission policies.
ADMISSION = MANIFESTS / "opt-in" / "admission.yaml"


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
        # No object is written twice: a second copy would be read here in place of the first.
        if len(cls.by) != len(cls.docs):
            raise AssertionError(f"an object is written twice: {sorted((d['kind'], d['metadata']['name']) for d in cls.docs)}")
        cls.pod = cls.by[("Deployment", "code-intel")]["spec"]["template"]["spec"]
        cls.containers = {c["name"]: c for c in cls.pod["containers"]}
        cls.fetch_pod = cls.by[("Deployment", "code-intel-fetch")]["spec"]["template"]["spec"]

    def test_kustomization_lists_every_manifest_but_the_reviewer_patches(self):
        kustomization = yaml.safe_load((MANIFESTS / "kustomization.yaml").read_text())
        # Nothing but the list and the namespace: no patch, prefix or generator changes what the files say.
        self.assertEqual(set(kustomization), {"apiVersion", "kind", "namespace", "resources"})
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
        # Only the repositories the service is configured with, by name: no rule without names.
        repos = [repo["name"] for repo in json.loads(self.by[("ConfigMap", "code-intel-repos")]["data"]["repos.json"])["repos"]]
        self.assertTrue(repos)
        self.assertEqual(role["rules"], [{"apiGroups": [GROUP], "resources": ["indexes"], "resourceNames": repos,
                                          "verbs": ["get", "create"]}])
        binding = self.by[("RoleBinding", "code-intel-client")]
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": CALLER, "namespace": NAMESPACE}])
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "code-intel-client"})
        # No other binding in these manifests gives the client role, or anything, to another subject.
        granted = [d["metadata"]["name"] for d in self.docs if d["kind"] in ("RoleBinding", "ClusterRoleBinding")]
        self.assertEqual(sorted(granted), ["code-intel-auth-delegator", "code-intel-client"])
        api = {e["name"]: e.get("value") for e in self.containers["api"]["env"]}
        self.assertEqual(len(api), len(self.containers["api"]["env"]))  # each setting once
        self.assertEqual(api["CODE_INTEL_AUDIENCE"], AUDIENCE)
        # The service itself accepts that one account and no other subject, whatever RBAC grants.
        # The account is of the service's own namespace, which the pod is told, not a written one.
        self.assertEqual(api["CODE_INTEL_CALLER_SERVICEACCOUNT"], CALLER)
        [namespace] = [e for e in self.containers["api"]["env"] if e["name"] == "CODE_INTEL_NAMESPACE"]
        self.assertEqual(namespace, {"name": "CODE_INTEL_NAMESPACE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}})
        self.assertIn(("ServiceAccount", CALLER), self.by)
        self.assertNotIn("CODE_INTEL_CALLER_SERVICEACCOUNT", {e["name"] for e in self.containers["worker"].get("env", [])})
        for document in self.docs:
            if document["kind"] in ("Role", "ClusterRole"):
                for rule in document["rules"]:
                    self.assertNotIn("*", rule["verbs"] + rule.get("resources", []) + rule.get("apiGroups", []))

    def test_the_admission_policies_are_not_applied_unless_asked_for(self):
        # They name the controllers a control plane acts under, and refuse the reviewer's own
        # rollout where it names them otherwise: an operator opts in after looking.
        self.assertFalse([name for name in self.by if name[0] in (POLICY, BINDING)])
        for path in MANIFESTS.glob("*.yaml"):
            self.assertNotIn("admissionregistration", path.read_text(), path.name)
        kustomization = yaml.safe_load((MANIFESTS / "kustomization.yaml").read_text())
        self.assertFalse([name for name in kustomization["resources"] if "opt-in" in name or "admission" in name])
        # No Kustomization anywhere under k8s/ pulls the file in, the reviewer's own included.
        for path in (ROOT / "k8s").rglob("*"):
            if path.name.lower().startswith("kustomization") and path.suffix in (".yaml", ".yml", ""):
                listed = yaml.safe_load(path.read_text()) or {}
                for name in (listed.get("resources") or []) + [p if isinstance(p, str) else p.get("path", "")
                                                               for p in (listed.get("patches") or []) + (listed.get("components") or [])]:
                    self.assertNotIn("admission", name, path)
                    self.assertNotIn("code-intel/opt-in", name, path)
        # The opt-in directory holds that one manifest, and no kustomization that could pull it in.
        # Other files (an editor's backup, a Finder record) apply nothing and are ignored.
        manifests = [path.name for path in ADMISSION.parent.iterdir()
                     if path.suffix in (".yaml", ".yml", ".json") or path.name.lower().startswith("kustomization")]
        self.assertEqual(manifests, [ADMISSION.name])

    def test_the_opt_in_policies_pin_the_callers_account_to_the_reviewer_deployment(self):
        documents_ = [d for d in yaml.safe_load_all(ADMISSION.read_text()) if d]
        admission = {(d["kind"], d["metadata"]["name"]): d for d in documents_}
        self.assertEqual(len(admission), len(documents_))  # none written twice
        self.assertEqual({kind for kind, _ in admission}, {POLICY, BINDING})
        # The tokens policy and its binding come last: kubectl applies and deletes in file order,
        # so the README's `create token` check stands for all three.
        self.assertEqual([d["metadata"]["name"] for d in documents_[-2:]], [f"{CALLER}-serviceaccount-tokens"] * 2)
        policies = {name: d["spec"] for (kind, name), d in admission.items() if kind == POLICY}
        bindings = {name: d["spec"] for (kind, name), d in admission.items() if kind == BINDING}
        prefix = f"{CALLER}-serviceaccount-"
        self.assertEqual(sorted(policies), [prefix + "pods", prefix + "replicasets", prefix + "tokens"])
        # One binding per policy, of the same name. Each refuses (no warn-only or audit-only), in
        # the reviewer's namespace alone, and takes no parameters.
        self.assertEqual(sorted(bindings), sorted(policies))
        for name, binding in bindings.items():
            with self.subTest(binding=name):
                self.assertEqual(binding, {"policyName": name, "validationActions": ["Deny"], "matchResources": {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}}}})
        for document in admission.values():
            self.assertEqual(document["apiVersion"], "admissionregistration.k8s.io/v1")
            self.assertEqual(set(document["metadata"]), {"name"})  # cluster-wide: no namespace
        rules = {name: policy["matchConstraints"] for name, policy in policies.items()}
        self.assertEqual(rules[prefix + "pods"], {"resourceRules": [
            {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"], "scope": "*"}]})
        self.assertEqual(rules[prefix + "replicasets"], {"resourceRules": [
            {"apiGroups": ["apps"], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["replicasets"],
             "scope": "*"}]})
        self.assertEqual(rules[prefix + "tokens"], {"resourceRules": [
            {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["serviceaccounts/token"],
             "scope": "*"}]})
        for name, policy in policies.items():
            with self.subTest(policy=name):
                # A policy that cannot be evaluated refuses, and every rule of it refuses with 403.
                self.assertEqual(policy["failurePolicy"], "Fail")
                self.assertEqual(set(policy), {"failurePolicy", "matchConstraints", "matchConditions", "validations"})
                for validation in policy["validations"]:
                    self.assertLessEqual({"expression", "message", "reason"}, set(validation))
                    self.assertLessEqual(set(validation), {"expression", "message", "messageExpression", "reason"})
                    self.assertEqual(validation["reason"], "Forbidden")
        # A refusal that depends on who asked names who asked, so that an operator whose control plane
        # names its controllers or kubelets otherwise reads the name to write into the file. Its
        # fixed message, the fallback, is the same text without the name.
        said = {name: [(v["message"], " ".join(v.get("messageExpression", "").split())) for v in policy["validations"]]
                for name, policy in policies.items()}

        def naming(message):
            return (message, "'" + message[:-1] + " (this request came from ' + request.userInfo.username + ').'")
        self.assertEqual(said[prefix + "pods"], [naming(
            "Only the pods of the pr-agent Deployment may run as the pr-agent ServiceAccount.")])
        self.assertEqual(said[prefix + "replicasets"], [
            naming("Only the ReplicaSets of the pr-agent Deployment may run pods as the pr-agent ServiceAccount."),
            ("A ReplicaSet may not be changed to run pods as the pr-agent ServiceAccount.", "")])
        self.assertEqual(said[prefix + "tokens"], [naming(
            "A token of the pr-agent ServiceAccount is issued only to a kubelet, for a pod.")])

        def condition(name):
            [only] = policies[name]["matchConditions"]
            self.assertEqual(set(only), {"name", "expression"})
            return " ".join(only["expression"].split())

        def expressions(name):
            return [" ".join(v["expression"].split()) for v in policies[name]["validations"]]

        def names(spec):
            """Whether a pod spec names the account, by either spelling of the field."""
            return (f'(has({spec}.serviceAccountName) && {spec}.serviceAccountName == "{CALLER}") '
                    f'|| (has({spec}.serviceAccount) && {spec}.serviceAccount == "{CALLER}")')

        def made_by(controller, owner):
            return (f'request.userInfo.username in ["system:serviceaccount:kube-system:{controller}-controller", '
                    '"system:kube-controller-manager"] && has(object.metadata.ownerReferences) '
                    '&& object.metadata.ownerReferences.exists(o, has(o.controller) && o.controller '
                    f'&& o.apiVersion == "apps/v1" && {owner})')
        # Each expression is compared whole: one more `||`, or one `&&` less, lets requests through.
        # A pod is looked at when it names the account, and passes when the ReplicaSet controller
        # made it for a ReplicaSet.
        self.assertEqual(condition(prefix + "pods"), names("object.spec"))
        self.assertEqual(expressions(prefix + "pods"), [made_by("replicaset", 'o.kind == "ReplicaSet"')])
        # A ReplicaSet is looked at when its template names the account. Made new, it passes when
        # the Deployment controller made it for the reviewer's Deployment, by name. Changed, it
        # passes when it named the account before: none is changed into one that does.
        template = "has({0}.spec.template) && has({0}.spec.template.spec) && ({1})"
        self.assertEqual(condition(prefix + "replicasets"), template.format("object", names("object.spec.template.spec")))
        self.assertEqual(expressions(prefix + "replicasets"), [
            'request.operation != "CREATE" || (' + made_by("deployment", f'o.kind == "Deployment" && o.name == "{REVIEWER_DEPLOYMENT}"') + ")",
            'request.operation != "UPDATE" || (' + template.format("oldObject", names("oldObject.spec.template.spec")) + ")"])
        # A token is looked at when it is the account's, and passes for a kubelet, for a pod.
        self.assertEqual(condition(prefix + "tokens"), f'request.name == "{CALLER}"')
        self.assertEqual(expressions(prefix + "tokens"), [
            'request.userInfo.username.startsWith("system:node:") && request.userInfo.groups.exists(g, g == "system:nodes") '
            '&& has(object.spec.boundObjectRef) && has(object.spec.boundObjectRef.kind) '
            '&& object.spec.boundObjectRef.kind == "Pod"'])
        # The Deployment the account is pinned to is the one the client patch gives the account to.
        patch = next(documents({"reviewer-client.yaml"}))
        self.assertEqual((patch["metadata"]["name"], patch["metadata"]["namespace"]), (REVIEWER_DEPLOYMENT, NAMESPACE))
        self.assertEqual(patch["spec"]["template"]["spec"]["serviceAccountName"], CALLER)

    def test_client_patch_mounts_an_audience_token_into_the_reviewer_and_sync_only(self):
        patch = next(documents({"reviewer-client.yaml"}))
        spec = patch["spec"]["template"]["spec"]
        self.assertEqual(spec["serviceAccountName"], "pr-agent")
        self.assertEqual([c["name"] for c in spec["containers"]], ["reviewer", "sync"])
        sync = {e["name"]: e["value"] for e in spec["containers"][1]["env"]}
        self.assertEqual(sync["REVIEW_CODE_INTEL_TOKEN"], "/var/run/code-intel/token")
        self.assertTrue(sync["REVIEW_CODE_INTEL_URL"].startswith("http://code-intel:"))
        reviewer = {e["name"]: e["value"] for e in spec["containers"][0]["env"]}
        # The same service and token, and off until an operator changes the switch.
        self.assertEqual(reviewer, {**sync, "REVIEW_CODE_INTEL_CONTEXT": "0"})
        removed = next(documents({"reviewer-client-remove.yaml"}))["spec"]["template"]["spec"]["containers"]
        self.assertEqual({c["name"]: {e["name"] for e in c["env"]} for c in removed},
                         {"sync": set(sync), "reviewer": set(reviewer)})
        token = spec["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertEqual(token["audience"], AUDIENCE)
        self.assertLessEqual(token["expirationSeconds"], 3600)

    def test_the_readme_tells_an_upgrade_to_add_the_caller_setting_first(self):
        # An install that only changes its image digest gets a service that does not start. The
        # page an operator follows names the setting, the order, and the line the service logs.
        readme = (ROOT / "k8s" / "README.md").read_text()
        section = readme[readme.index("## Code-intel service (spike)"):]
        section = section[:section.index("\n## ", 1)]
        [upgrade] = [paragraph for paragraph in section.split("\n\n") if paragraph.startswith("**Upgrading an install")]
        upgrade = " ".join(upgrade.split())
        setting = "CODE_INTEL_CALLER_SERVICEACCOUNT"
        self.assertIn(f"`{setting}` (`{CALLER}` in `deployment.yaml`)", upgrade)
        self.assertIn("Change the manifests before, or together with, the image", upgrade)
        self.assertIn("add the variable to the `api` container's `env` first, and only then change the image digests (the two in `deployment.yaml` and the one in `fetch.yaml`)", upgrade)
        self.assertIn("An older image ignores the variable", upgrade)
        self.assertIn(f"`kubectl -n {NAMESPACE} logs deploy/code-intel -c api` ends with `{setting} is not set: ...`", upgrade)
        # What it names is what the shipped Deployment sets, on the container it names.
        self.assertIn({"name": setting, "value": CALLER}, self.containers["api"]["env"])
        self.assertEqual(len([c for c in self.containers.values() if "image" in c]), 2)

    def test_the_readme_tells_an_operator_how_to_opt_in_to_the_policies_and_back_out(self):
        readme = (ROOT / "k8s" / "README.md").read_text()
        section = readme[readme.index("## Code-intel service (spike)"):]
        section = section[:section.index("\n## ", 1)]
        flat = " ".join(section.split())
        path = ADMISSION.relative_to(ROOT).as_posix()
        # The install block applies the directory and nothing else, and the upgrade text says so.
        self.assertEqual(re.findall(r"^kubectl apply .*$", section, re.M), ["kubectl apply -k k8s/code-intel", f"kubectl apply -f {path}"])
        self.assertIn('The admission policies are not part of the apply: they are opt-in ("Pinning the account" below)', flat)
        pinning = section[section.index("**Pinning the account (opt-in).**"):]
        blocks = re.findall(r"```sh\n(.*?)```", pinning, re.S)
        # Look first, then apply under watch: the check comes before the apply.
        self.assertEqual(blocks[0], "kubectl -n kube-system get serviceaccount replicaset-controller deployment-controller\n")
        self.assertIn("`user.username`", pinning)
        # The names the page says are accepted are the ones the file accepts.
        for name in ("system:serviceaccount:kube-system:replicaset-controller", "system:kube-controller-manager"):
            self.assertIn(f"`{name}`", pinning)
            self.assertTrue(f'"{name}"' in ADMISSION.read_text(), name)
        restart = [f"kubectl -n {NAMESPACE} rollout restart deploy/{REVIEWER_DEPLOYMENT}\n",
                   f"kubectl -n {NAMESPACE} rollout status deploy/{REVIEWER_DEPLOYMENT} --timeout=2m\n"]
        token = f"kubectl -n {NAMESPACE} create token {CALLER} >/dev/null\n"
        self.assertEqual(blocks[1].splitlines(keepends=True),
                         [f"kubectl apply -f {path}\n", token, *restart, f"kubectl -n {NAMESPACE} get events --field-selector type=Warning --sort-by=.lastTimestamp\n"])
        # Backing out waits for the token to be issued again before it restarts the reviewer.
        self.assertEqual(blocks[2].splitlines(keepends=True), [f"kubectl delete -f {path}\n", token, *restart])
        self.assertIn("repeat the second line until it succeeds, and only then restart", " ".join(pinning.split()))
        flat_pinning = " ".join(pinning.split())
        # An operator who may not create tokens still has a way to know the policies are gone, and
        # its restart does not wait on a check that cannot succeed.
        self.assertIn("If you may not create tokens in `pr-agent`", flat_pinning)
        # Every binding the file declares, by the name it declares: a name the file does not use
        # would answer NotFound with the policies still in force.
        bindings = " ".join(sorted(d["metadata"]["name"] for d in yaml.safe_load_all(ADMISSION.read_text())
                                   if d and d["kind"] == BINDING))
        self.assertEqual(bindings.count(" "), 2)
        self.assertIn(f"`kubectl get validatingadmissionpolicybinding {bindings}`", flat_pinning)
        # A refusal names the username the control plane used.
        self.assertIn("(this request came from <name>)", flat_pinning)
        # The token refusal the page quotes is the one the file gives.
        [tokens] = [d for d in yaml.safe_load_all(ADMISSION.read_text())
                    if d and d["kind"] == POLICY and d["metadata"]["name"].endswith("-tokens")]
        message = tokens["spec"]["validations"][0]["message"]
        self.assertIn(message[:-1] + " (this request came from ...).", flat_pinning)
        # ... and when such a name may go into the file: a controller's, from its own refusal.
        self.assertIn("A name may go into the file only from two events", flat_pinning)
        # The two controllers record a refused create under their own reasons.
        self.assertIn("a `FailedCreate` on the reviewer's newest ReplicaSet", flat_pinning)
        self.assertIn("a `ReplicaSetCreateError` on the `pr-agent` Deployment", flat_pinning)
        self.assertIn("A token refusal of a kubelet cannot be fixed by a name", flat_pinning)
        # Removing the service removes the nightly warming run too: without the account it gets no pod.
        # Backing out puts the warming run back.
        self.assertIn(f"`kubectl -n {NAMESPACE} apply -f k8s/code-intel/warm.yaml`", flat_pinning)
        removal = flat_pinning[flat_pinning.index("To remove the service"):]
        self.assertIn(f"`kubectl -n {NAMESPACE} delete -f k8s/code-intel/warm.yaml --ignore-not-found`", removal)
        # Applying, too, waits for the token to be refused before the restart is the test.
        self.assertIn("repeat the second line until it is refused, and only then restart", " ".join(pinning.split()))
        self.assertIn("Only a refusal that names `pr-agent-serviceaccount-tokens` counts", " ".join(pinning.split()))

    def test_the_removal_patch_takes_back_all_the_client_patch_gives(self):
        # The patch puts the reviewer on the namespace's default account, as pr-agent.yaml ships it.
        # A reviewer that ran as an account of its own before is told how to go back to that one.
        readme = " ".join((ROOT / "k8s" / "README.md").read_text().split())
        self.assertIn("If the reviewer ran as an account of its own before the client patch", readme)
        self.assertIn("If the reviewer ran as an account of its own before the client patch",
                      " ".join((MANIFESTS / "reviewer-client-remove.yaml").read_text().replace("#", " ").split()))
        [given] = documents({"reviewer-client.yaml"})
        [taken] = documents({"reviewer-client-remove.yaml"})
        for patch in (given, taken):
            # Each is a patch of the reviewer's Deployment, and of nothing but its pods' account,
            # volumes and mounts: whatever else one gave, the other would have to take back.
            self.assertEqual({key: patch[key] for key in ("apiVersion", "kind", "metadata")}, {
                "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": REVIEWER_DEPLOYMENT, "namespace": NAMESPACE}})
            self.assertEqual(set(patch), {"apiVersion", "kind", "metadata", "spec"})
            self.assertEqual((set(patch["spec"]), set(patch["spec"]["template"])), ({"template"}, {"spec"}))
            for container in patch["spec"]["template"]["spec"]["containers"]:
                self.assertLessEqual({"name", "volumeMounts"}, set(container))
                self.assertLessEqual(set(container), {"name", "env", "volumeMounts"})
        gives, takes = given["spec"]["template"]["spec"], taken["spec"]["template"]["spec"]
        self.assertEqual(set(gives), {"serviceAccountName", "containers", "volumes"})
        self.assertEqual(set(takes), {"serviceAccountName", "serviceAccount", "containers", "volumes"})
        # Both spellings of the account: the API server keeps either one alive from the other.
        self.assertIsNone(takes["serviceAccountName"])
        self.assertIsNone(takes["serviceAccount"])
        self.assertEqual(takes["volumes"], [{"name": volume["name"], "$patch": "delete"} for volume in gives["volumes"]])
        self.assertEqual({container["name"]: container for container in takes["containers"]}, {container["name"]: {
            "name": container["name"],
            **({"env": [{"name": setting["name"], "$patch": "delete"} for setting in container["env"]]} if "env" in container else {}),
            "volumeMounts": [{"mountPath": mount["mountPath"], "$patch": "delete"} for mount in container["volumeMounts"]]}
            for container in gives["containers"]})
        # A patch puts the containers it names in its own order. The removal names them in the
        # reviewer manifest's order, so the Deployment ends with its containers as that file lists them.
        [reviewer] = [d for d in yaml.safe_load_all((ROOT / "k8s" / "pr-agent.yaml").read_text())
                      if d and (d["kind"], d["metadata"]["name"]) == ("Deployment", REVIEWER_DEPLOYMENT)]
        named = [container["name"] for container in takes["containers"]]
        self.assertEqual(named, [c["name"] for c in reviewer["spec"]["template"]["spec"]["containers"] if c["name"] in named])
        self.assertEqual(len(named), len(gives["containers"]))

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
