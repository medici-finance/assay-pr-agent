#!/usr/bin/env python3
"""Apply a rendered isolated profile, preserving the setup-owned settings document.

Workloads start only after an isolation probe shows that the CNI enforces the profile's
NetworkPolicies: new workloads are created at zero replicas, a probe pod under each enabled
runtime's labels must fail to reach the API server while a control pod reaches it, and only
then is the workload batch applied at its configured replicas.
"""
import argparse
import copy
import json
import math
import secrets
import subprocess
import sys
import time

import yaml


SEED = "pr-agent-shepherd-settings"
REVIEWER = "pr-agent-reviewer"
SHEPHERD = "pr-agent-shepherd"
PROBE = "pr-agent-isolation-probe"
PROBE_TIMEOUT = 300
WORKLOADS = {"Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController",
             "Job", "CronJob"}
# Workload custom resources a site overlay may use instead of a Deployment, keyed by API group,
# so they also wait for their prerequisites. Other custom resources (policies, secrets,
# certificates) stay with the prerequisites, where a failed apply stops the installation.
WORKLOAD_RESOURCES = {("argoproj.io", "Rollout"), ("serving.knative.dev", "Service"),
                      ("apps.kruise.io", "CloneSet"), ("apps.kruise.io", "StatefulSet"),
                      ("apps.kruise.io", "DaemonSet"), ("apps.kruise.io", "BroadcastJob"),
                      ("apps.kruise.io", "AdvancedCronJob"), ("apps.kruise.io", "UnitedDeployment"),
                      ("serving.knative.dev", "Configuration"), ("serving.knative.dev", "Revision"),
                      ("argoproj.io", "Workflow"), ("argoproj.io", "CronWorkflow"),
                      ("apps.openshift.io", "DeploymentConfig"),
                      # KEDA scales a target up from zero by itself, so it waits for the probe too.
                      ("keda.sh", "ScaledObject"), ("keda.sh", "ScaledJob"),
                      # An HPA can add replicas to a running workload, so it waits for the probe too.
                      ("autoscaling", "HorizontalPodAutoscaler")}
# Workloads with a replica count are created at zero before the probe. The others are
# submitted only after it.
SCALABLE = {("apps", "Deployment"), ("apps", "StatefulSet"), ("apps", "ReplicaSet"),
            ("", "ReplicationController"), ("argoproj.io", "Rollout"), ("apps.kruise.io", "CloneSet"),
            ("apps.kruise.io", "StatefulSet")}

# Run by `kubectl exec` in each probe pod as `CHECK_SCRIPT <mode> <endpoints>`, where endpoints
# is a JSON list of [address, port] for the API server's real backends (from its EndpointSlices).
# A runtime's pod must resolve the Service name (its policy allows DNS, so its network works) and
# must reach none of: the Service address, any address the name resolves to (a dual-stack
# cluster's other family), and every backend. A CNI that checks egress before Service translation
# could block the Service IP yet allow a public backend directly. The control pod, under a
# temporary allow policy, must reach the Service address and every backend just before and just
# after, which shows they were all up during the check. "reach" means: for the control, every
# target was reached; for a runtime, any target was. "target" names the one that decided it.
CHECK_SCRIPT = r"""
import json, os, socket, sys, threading
host = os.environ["KUBERNETES_SERVICE_HOST"]
port = int(os.environ.get("KUBERNETES_SERVICE_PORT", "443"))
name = os.environ.get("PROBE_DNS_NAME", "kubernetes.default.svc")
mode = sys.argv[1] if len(sys.argv) > 1 else "runtime"
endpoints = [(a, int(p)) for a, p in json.loads(sys.argv[2])] if len(sys.argv) > 2 else []
result = {"dns": True}
def lookup():
    try:
        found = socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
        lookup.addresses = sorted({info[4][0] for info in found or []})
        lookup.ok = True
    except OSError as err:
        lookup.error = str(err)
lookup.ok, lookup.error, lookup.addresses = False, "timed out after 10s", []
# The control pod has no DNS rule, so it skips the lookup. A dropped lookup is cut off at 10s,
# well inside the installer's per-call bound, so it is reported rather than timing out the call.
if mode != "control":
    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(10)
    if not lookup.ok:
        result.update(dns=False, dns_error=lookup.error)
targets = [(host, port)] + [(a, port) for a in lookup.addresses] + endpoints
targets = list(dict.fromkeys(targets))
def show(target):
    address, number = target
    return ("[%s]:%d" if ":" in address else "%s:%d") % (address, number)
reached, blocked = [], []
for target in targets:
    try:
        socket.create_connection(target, timeout=3).close()
    except OSError as err:
        blocked.append(target)
        result.setdefault("error", "%s: %s" % (show(target), err))
    else:
        reached.append(target)
if mode == "control":
    result.update(reach=not blocked, target=show(blocked[0] if blocked else targets[0]))
else:
    result.update(reach=bool(reached), target=show(reached[0] if reached else targets[0]))
print(json.dumps(result))
"""
PYTHON = "/opt/reviewer/.venv/bin/python"
CALL_TIMEOUT = 30

def group(doc):
    return str(doc.get("apiVersion", "")).rpartition("/")[0]


def workload(doc):
    if (group(doc), doc["kind"]) in WORKLOAD_RESOURCES:
        return True
    # Built-in workload kinds live in the core and apps/batch groups.
    return doc["kind"] in WORKLOADS and group(doc) in ("", "apps", "batch")


def kubectl(*args, document=None, **kwargs):
    return subprocess.run(["kubectl", *args], input=None if document is None else json.dumps(document),
                          text=True, **kwargs)


def apply(document):
    kubectl("apply", "-f", "-", document=document, check=True)


def exists(document):
    found = kubectl("get", "-f", "-", "--ignore-not-found", "-o", "name", document=document,
                    stdout=subprocess.PIPE, check=True)
    return bool(found.stdout.strip())


def create_absent(document, *options):
    """Create the object unless it exists. POST is create-only even when two installations race."""
    if exists(document):
        return
    result = kubectl("create", *options, "-f", "-", document=document, stderr=subprocess.PIPE)
    if result.returncode and not exists(document):
        meta = document["metadata"]
        raise RuntimeError(result.stderr.strip() or f"Could not create {document['kind']} {meta['name']}")


def ensure_seed(seed):
    create_absent(seed)


def at_zero(doc):
    scaled = copy.deepcopy(doc)
    scaled.setdefault("spec", {})["replicas"] = 0
    return scaled


def probe_pod(runtime, timeout, labels=None, run=None):
    """A credential-free pod with a runtime's image, placement and security settings.

    Without `labels` it also takes the runtime's labels and ServiceAccount, so the runtime's
    policies select it. With `labels` it is the control pod, selected only by its allow policy.
    """
    template = runtime["spec"]["template"]
    spec = template["spec"]
    role = runtime["metadata"]["name"].removeprefix("pr-agent-")
    container = next((c for c in spec["containers"] if c.get("name") == role), spec["containers"][0])
    fields = ["securityContext", "imagePullSecrets", "nodeSelector", "tolerations", "priorityClassName",
              "runtimeClassName"]
    labels_copied = labels is None
    if labels is None:
        fields += ["serviceAccountName", "affinity", "dnsPolicy", "dnsConfig"]
        labels = copy.deepcopy(template.get("metadata", {}).get("labels", {}))
        # The runtime's pods also carry their controller's template-hash label, which a policy
        # may select on. A value no ReplicaSet uses keeps the probe from being adopted.
        hash_label = "rollouts-pod-template-hash" if runtime["kind"] == "Rollout" else "pod-template-hash"
        labels.setdefault(hash_label, "isolation-probe")
        # An injected mesh sidecar would intercept the connection.
        if "sidecar.istio.io/inject" in labels:
            labels["sidecar.istio.io/inject"] = "false"
    pod_spec = {key: copy.deepcopy(spec[key]) for key in fields if key in spec}
    if "affinity" not in fields and "nodeAffinity" in (spec.get("affinity") or {}):
        # The control pod stays in the runtime's node pool, where its image is known to run.
        pod_spec["affinity"] = {"nodeAffinity": copy.deepcopy(spec["affinity"]["nodeAffinity"])}
    # The probe carries the runtime's labels, so a one-per-node anti-affinity rule would keep it
    # off the running runtime's node, and possibly off every node.
    # Required co-location with another pod could also never be met while workloads are at zero.
    if pod_spec.get("affinity"):
        pod_spec["affinity"].pop("podAntiAffinity", None)
        pod_spec["affinity"].pop("podAffinity", None)
    else:
        pod_spec.pop("affinity", None)
    if labels_copied and "serviceAccountName" not in pod_spec and spec.get("serviceAccount"):
        # The deprecated field names the same account.
        pod_spec["serviceAccountName"] = spec["serviceAccount"]
    lifetime = math.ceil(timeout) + 30
    probe = {"name": "probe", "image": container["image"],
             "command": [PYTHON, "-c", f"import time; time.sleep({lifetime})"],
             "env": [{"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}],
             "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
             "securityContext": copy.deepcopy(container.get("securityContext", {}))}
    if "imagePullPolicy" in container:
        probe["imagePullPolicy"] = container["imagePullPolicy"]
    # The probe carries the runtime's labels, so a Service selecting them would route to it once
    # Ready. This readiness check first runs after the pod's deadline, so the pod never becomes
    # Ready and is never a Service endpoint.
    probe["readinessProbe"] = {"exec": {"command": [PYTHON, "-c", "raise SystemExit(1)"]},
                               "initialDelaySeconds": lifetime + 60, "periodSeconds": 3600}
    pod_spec.update({"automountServiceAccountToken": False, "enableServiceLinks": False,
                     "restartPolicy": "Never", "activeDeadlineSeconds": lifetime + 30,
                     "terminationGracePeriodSeconds": 0, "containers": [probe]})
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": f"{PROBE}-{role}-{run or secrets.token_hex(4)}",
                         "namespace": runtime["metadata"]["namespace"], "labels": labels,
                         "annotations": {"sidecar.istio.io/inject": "false", "linkerd.io/inject": "disabled"}},
            "spec": pod_spec}


def control_policy(namespace, run):
    """Let the control pod open TCP connections anywhere, so it can show the API server is up."""
    return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": f"{PROBE}-control-{run}", "namespace": namespace},
            "spec": {"podSelector": {"matchLabels": {CONTROL_LABEL: run}}, "policyTypes": ["Egress"],
                     "egress": [{"ports": [{"protocol": "TCP"}]}]}}


CONTROL_LABEL = "pr-agent.assay.guide/isolation-control"


class Inconclusive(Exception):
    pass


class DeadlineReached(Inconclusive):
    pass


class Stalled(Inconclusive):
    """A kubectl call that timed out. It says less than an earlier observation, so it never replaces one."""


def observe(reason, err, initial):
    if isinstance(err, DeadlineReached) or isinstance(err, Stalled) and reason != initial:
        return reason
    return str(err)


def bounded(deadline, *args, **kwargs):
    """Run kubectl with a timeout no later than the deadline. Time-outs and errors are inconclusive."""
    remaining = min(deadline - time.monotonic(), CALL_TIMEOUT)
    if remaining <= 0:
        raise DeadlineReached("deadline reached")
    if args[0] != "exec":
        args = (f"--request-timeout={math.ceil(remaining)}s", *args)
    try:
        result = kubectl(*args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=remaining, **kwargs)
    except subprocess.TimeoutExpired:
        raise Stalled(f"kubectl {args[0] if args[0] == 'exec' else args[1]} timed out") from None
    if result.returncode:
        raise Inconclusive(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "kubectl failed")
    return result.stdout


def wait_running(name, namespace, deadline):
    initial = reason = "not yet read"
    while True:
        try:
            status = json.loads(bounded(deadline, "get", "pod", name, "-n", namespace, "-o", "json"))["status"]
        except Inconclusive as err:
            reason = observe(reason, err, initial)
        else:
            phase = status.get("phase", "Pending")
            if phase == "Running":
                return
            if phase in ("Succeeded", "Failed"):
                raise Inconclusive(f"pod {name} stopped: {status.get('reason') or phase}")
            waiting = [c.get("state", {}).get("waiting", {}).get("reason")
                       for c in status.get("containerStatuses", [])]
            reason = "is still " + (", ".join(filter(None, waiting)) or phase)
        if time.monotonic() >= deadline:
            raise Inconclusive(f"pod {name} {reason}" if reason.startswith("is still") else f"pod {name}: {reason}")
        time.sleep(2)


def api_endpoints(deadline):
    """Every API Service IP and port, and every backend address and port from its EndpointSlices.

    Both the control and the runtime check all of them, so a dual-stack cluster's second Service
    IP is proven reachable by the control before the runtime's failure to reach it counts.
    """
    try:
        service = json.loads(bounded(deadline, "get", "service", "kubernetes", "-n", "default", "-o", "json"))
    except (Inconclusive, ValueError) as err:
        fail(f"could not read the kubernetes Service in namespace default ({err})")
    spec = service.get("spec") or {}
    addresses = spec.get("clusterIPs") or [spec.get("clusterIP")]
    ports = [p["port"] for p in spec.get("ports") or [] if p.get("protocol", "TCP") == "TCP" and p.get("port")]
    endpoints = [[address, port] for address in addresses if address and address != "None" for port in ports]
    if not endpoints:
        fail("the kubernetes Service in namespace default has no cluster IP and TCP port")
    try:
        found = json.loads(bounded(deadline, "get", "endpointslices", "-n", "default", "-l",
                                   "kubernetes.io/service-name=kubernetes", "-o", "json"))
    except (Inconclusive, ValueError) as err:
        fail(f"could not read the API server's EndpointSlices in namespace default ({err})")
    backends = []
    for item in found.get("items") or []:
        ports = [p["port"] for p in item.get("ports") or [] if p.get("protocol", "TCP") == "TCP" and p.get("port")]
        for endpoint in item.get("endpoints") or []:
            backends += [[address, port] for address in endpoint.get("addresses") or [] for port in ports]
    if not backends:
        fail("the API server's EndpointSlices in namespace default list no TCP backend")
    return endpoints + backends


def check(name, namespace, deadline, *options):
    out = bounded(deadline, "exec", name, "-n", namespace, "-c", "probe", "--", PYTHON, "-c", CHECK_SCRIPT,
                  *options)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Inconclusive(f"pod {name} printed no result") from None


def isolated(probe_name, control_name, namespace, deadline, endpoints):
    """One round: control reaches the API server, the runtime cannot, the control still can."""
    targets = json.dumps(endpoints)
    before = check(control_name, namespace, deadline, "control", targets)
    seen = check(probe_name, namespace, deadline, "runtime", targets)
    after = check(control_name, namespace, deadline, "control", targets)
    for control in (before, after):
        if not control["reach"]:
            raise Inconclusive(f"the control pod could not reach {control['target']} ({control.get('error')}),"
                               " so a blocked connection proves nothing")
    if not seen["dns"]:
        raise Inconclusive(f"allowed DNS lookup failed: {seen.get('dns_error')}")
    if seen["reach"]:
        raise Inconclusive(f"blocked destination {seen['target']} is reachable")


def probe(runtimes, timeout=PROBE_TIMEOUT):
    """Fail closed unless each runtime's probe pod is shown to be policed within timeout."""
    deadline = time.monotonic() + timeout
    run = secrets.token_hex(4)
    namespace = runtimes[0]["metadata"]["namespace"]
    # Per-run names, so concurrent installers never read or delete each other's pods.
    control = probe_pod(runtimes[0], timeout, {"app.kubernetes.io/name": "pr-agent-isolation-control",
                                               CONTROL_LABEL: run}, run)
    control["metadata"]["name"] = f"{PROBE}-control-{run}"
    pods = [probe_pod(runtime, timeout, run=run) for runtime in runtimes]
    created = []
    try:
        try:
            for document in (control_policy(namespace, run), control, *pods):
                created.append(document)
                bounded(deadline, "create", "-f", "-", document=document)
            for pod in (control, *pods):
                wait_running(pod["metadata"]["name"], namespace, deadline)
        except Inconclusive as err:
            fail(str(err))
        endpoints = api_endpoints(deadline)
        for pod, runtime in zip(pods, runtimes):
            initial = reason = "no check completed"
            while True:
                try:
                    isolated(pod["metadata"]["name"], control["metadata"]["name"], namespace, deadline, endpoints)
                    break
                except Inconclusive as err:
                    # Report the last real observation, not the deadline that ended the retries.
                    reason = observe(reason, err, initial)
                    if time.monotonic() >= deadline:
                        fail(f"{runtime['metadata']['name']}: no proof after {timeout:g}s ({reason})")
                    time.sleep(2)
    finally:
        for document in reversed(created):
            meta = document["metadata"]
            try:
                kubectl("delete", document["kind"].lower(), meta["name"], "-n", namespace, "--ignore-not-found",
                        "--wait=false", f"--request-timeout={CALL_TIMEOUT}s", check=True,
                        stdout=subprocess.DEVNULL, timeout=CALL_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
                print(f"warning: could not delete {document['kind']} {meta['name']} in {namespace}: {err}",
                      file=sys.stderr)


def fail(state):
    raise RuntimeError(
        "Isolation probe could not prove that NetworkPolicy is enforced: " + state
        + ". New workloads remain at zero replicas and existing workloads were not updated,"
        " apart from scale-downs to zero."
        " Check that the CNI enforces NetworkPolicy, that the runtime egress except lists cover the"
        " cluster's Service range and the API server's endpoint addresses, and that the probe pod's"
        " image can run, then run the installer again.")


def reconcile(stream, timeout=PROBE_TIMEOUT):
    namespaces, seeds, policies, resources, workloads = [], [], [], [], []
    for doc in yaml.safe_load_all(stream):
        if doc is None:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("kind"), str) or doc["kind"].endswith("List"):
            raise ValueError("Supply individual YAML objects from kubectl kustomize")
        if doc["kind"] == "CustomResourceDefinition":
            raise ValueError("Install CRDs separately and wait for Established before running this installer")
        if doc.get("apiVersion") == "v1" and doc["kind"] == "Namespace":
            namespaces.append(doc)
        elif (doc.get("apiVersion") == "v1" and doc["kind"] == "ConfigMap"
              and doc.get("metadata", {}).get("name") == SEED):
            seeds.append(doc)
        elif doc["kind"] == "NetworkPolicy":
            policies.append(doc)
        elif workload(doc):
            workloads.append(doc)
        else:
            resources.append(doc)
    if len(seeds) != 1 or not seeds[0]["metadata"].get("namespace"):
        raise ValueError("Expected one namespaced pr-agent-shepherd-settings ConfigMap")
    # A probe pod carries its runtime's labels. Deployment and Rollout selectors include a
    # pod-template hash, so their controllers never adopt it; a bare ReplicaSet would.
    def runtime(name):
        # An autoscaler is often named after its target, so it is not a candidate.
        found = [doc for doc in workloads if doc["metadata"].get("name") == name
                 and group(doc) not in ("keda.sh", "autoscaling")]
        if len(found) > 1 or found and not (
                (group(found[0]), found[0]["kind"]) in (("apps", "Deployment"), ("argoproj.io", "Rollout"))
                and found[0]["metadata"].get("namespace") and found[0].get("spec", {}).get("template")):
            raise ValueError(f"Expected {name} to be one namespaced Deployment or Rollout with a pod template"
                             " for the isolation probe")
        return found[0] if found else None

    reviewer, shepherd = runtime(REVIEWER), runtime(SHEPHERD)
    for doc in filter(None, (reviewer, shepherd)):
        template = doc["spec"]["template"]
        # A probe on the pod network says nothing about a pod on the host network or an extra
        # interface that NetworkPolicy does not police.
        if template["spec"].get("hostNetwork") or "k8s.v1.cni.cncf.io/networks" in (
                (template.get("metadata") or {}).get("annotations") or {}):
            raise ValueError(f"{doc['metadata']['name']} uses the host network or a secondary network,"
                             " which the isolation probe cannot vouch for")
    if workloads and reviewer is None:
        raise ValueError(f"Expected one namespaced {REVIEWER} Deployment or Rollout for the isolation probe")
    if reviewer and shepherd and shepherd["metadata"]["namespace"] != reviewer["metadata"]["namespace"]:
        raise ValueError(f"Expected {SHEPHERD} in the same namespace as {REVIEWER}")
    # Each isolated runtime is probed under its own labels; the shepherd only when it is enabled,
    # by its replica count or by an autoscaler that could start it.
    def paused(doc):
        # KEDA honours paused-replicas on a ScaledObject; a ScaledJob pauses differently, so it waits.
        return doc["kind"] == "ScaledObject" and (doc["metadata"].get("annotations") or {}).get(
            "autoscaling.keda.sh/paused-replicas") == "0"

    # KEDA scalers and HPAs (which can scale from zero where HPAScaleToZero is enabled).
    scaled = {doc.get("spec", {}).get("scaleTargetRef", {}).get("name") for doc in workloads
              if group(doc) in ("keda.sh", "autoscaling")}
    # An Argo Rollout with a workloadRef runs pods from a zero-replica Deployment's template, so
    # that Deployment counts as scaled: it is probed and never applied before the probe.
    scaled |= {(doc.get("spec") or {}).get("workloadRef", {}).get("name") for doc in workloads
               if (group(doc), doc["kind"]) == ("argoproj.io", "Rollout")}
    # A Rollout can start preview or canary pods at replicas 0, so it always counts as enabled.
    enabled = shepherd and (shepherd["spec"].get("replicas", 1) != 0 or SHEPHERD in scaled
                            or shepherd["kind"] == "Rollout")
    runtimes = [reviewer] + ([shepherd] if enabled else [])
    for namespace in namespaces:
        apply(namespace)
    ensure_seed(seeds[0])
    for batch in (policies, resources):
        if batch:
            apply({"apiVersion": "v1", "kind": "List", "items": batch})
    if not workloads:
        return
    for doc in workloads:
        # An autoscaler that is still live could scale a recreated target up at once, so a
        # target of one is created only with the workload batch, after the probe.
        # An Argo Rollout is created only after the probe too: its preview or canary counts can
        # start pods even at zero replicas.
        if ((group(doc), doc["kind"]) in SCALABLE - {("argoproj.io", "Rollout")}
                and doc["metadata"]["name"] not in scaled):
            create_absent(at_zero(doc), "--save-config")
    # Scaling a workload down, or pausing its KEDA scaler at zero, starts no pod, so it is applied
    # before the probe. A failed probe then still stops a worker the overlay is taking offline.
    # A workload that any KEDA scaler targets is left out, paused or not: a scaler that has not yet
    # acted on its pause could start the new template. Only the pause goes early; with
    # paused-replicas "0" KEDA itself scales the target down.
    quiesce = [doc for doc in workloads
               # An Argo Rollout can size a preview or canary ReplicaSet from its own counts even at
               # replicas 0, so it is never applied early.
               if (group(doc), doc["kind"]) in SCALABLE - {("argoproj.io", "Rollout")}
               and doc.get("spec", {}).get("replicas", 1) == 0 and doc["metadata"]["name"] not in scaled
               or group(doc) == "keda.sh" and paused(doc)]
    if quiesce:
        apply({"apiVersion": "v1", "kind": "List", "items": quiesce})
    probe(runtimes, timeout)
    apply({"apiVersion": "v1", "kind": "List", "items": workloads})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe-timeout", type=float, default=PROBE_TIMEOUT, metavar="SECONDS",
                        help="how long the isolation probe may take, including the image pull (default %(default)s)")
    options = parser.parse_args()
    if not 0 < options.probe_timeout <= 86400:
        parser.error("--probe-timeout must be a positive number of seconds, at most 86400")
    try:
        reconcile(sys.stdin, options.probe_timeout)
    except (ValueError, RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired,
            yaml.YAMLError) as err:
        sys.exit(str(err))
