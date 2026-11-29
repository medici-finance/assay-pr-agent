#!/usr/bin/env python3
"""Apply a rendered isolated profile, preserving the setup-owned settings document.

Workloads start only after an isolation probe shows that the CNI enforces the profile's
NetworkPolicies: new workloads are created at zero replicas, a one-shot probe pod under the
reviewer's labels must observe a blocked destination, and only then is the workload batch
applied at its configured replicas.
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
PROBE = "pr-agent-isolation-probe"
PROBE_TIMEOUT = 300
WORKLOADS = {"Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController",
             "Job", "CronJob"}
# Workload custom resources a site overlay may use instead of a Deployment, keyed by API group,
# so they also wait for their prerequisites. Other custom resources (policies, secrets,
# certificates) stay with the prerequisites, where a failed apply stops the installation.
WORKLOAD_RESOURCES = {("argoproj.io", "Rollout"), ("serving.knative.dev", "Service"),
                      ("apps.kruise.io", "CloneSet"), ("apps.kruise.io", "StatefulSet"),
                      ("apps.kruise.io", "DaemonSet"),
                      # KEDA scales a target up from zero by itself, so it waits for the probe too.
                      ("keda.sh", "ScaledObject"), ("keda.sh", "ScaledJob")}
# Workloads with a replica count are created at zero before the probe. The others are
# submitted only after it.
SCALABLE = {("apps", "Deployment"), ("apps", "StatefulSet"), ("apps", "ReplicaSet"),
            ("", "ReplicationController"), ("argoproj.io", "Rollout"), ("apps.kruise.io", "CloneSet"),
            ("apps.kruise.io", "StatefulSet")}

# Runs in the probe pod. DNS to the cluster resolver is allowed for the reviewer, so a
# resolved name shows the pod's network works; the API server is not, so a refused or
# timed-out connection in the same round shows the policy is enforced. A reachable API
# server is retried until the probe's own deadline, then reported as a failure. Each failed
# round is printed so that the installer can report the latest one if it gives up first.
PROBE_SCRIPT = r"""
import os, socket, sys, time
name = os.environ.get("PROBE_DNS_NAME", "kubernetes.default.svc")
host = os.environ["KUBERNETES_SERVICE_HOST"]
port = int(os.environ.get("KUBERNETES_SERVICE_PORT", "443"))
deadline = time.monotonic() + float(os.environ.get("PROBE_SECONDS", "90"))
while True:
    try:
        socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
    except OSError as err:
        last = "allowed DNS lookup of %s failed: %s" % (name, err)
    else:
        try:
            socket.create_connection((host, port), timeout=3).close()
        except OSError:
            print("isolation probe: %s:%d blocked, DNS allowed" % (host, port))
            sys.exit(0)
        last = "blocked destination %s:%d is reachable" % (host, port)
    print("isolation probe: " + last, flush=True)
    if time.monotonic() >= deadline:
        sys.exit(1)
    time.sleep(2)
"""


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


def probe_pod(reviewer, timeout=PROBE_TIMEOUT):
    """A credential-free pod under the reviewer's labels, account, image and security settings."""
    template = reviewer["spec"]["template"]
    spec = template["spec"]
    container = next((c for c in spec["containers"] if c.get("name") == "reviewer"), spec["containers"][0])
    pod_spec = {key: copy.deepcopy(spec[key]) for key in (
        "serviceAccountName", "securityContext", "imagePullSecrets", "nodeSelector", "tolerations",
        "affinity", "priorityClassName", "runtimeClassName", "dnsPolicy", "dnsConfig") if key in spec}
    # The probe carries the reviewer's labels, so a one-per-node anti-affinity rule would keep it
    # off the running reviewer's node, and possibly off every node.
    pod_spec.get("affinity", {}).pop("podAntiAffinity", None)
    probe = {"name": "probe", "image": container["image"],
             "command": ["/opt/reviewer/.venv/bin/python", "-c", PROBE_SCRIPT],
             "env": [{"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
                     {"name": "PROBE_SECONDS", "value": f"{timeout:g}"}],
             "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
             "securityContext": copy.deepcopy(container.get("securityContext", {}))}
    if "imagePullPolicy" in container:
        probe["imagePullPolicy"] = container["imagePullPolicy"]
    pod_spec.update({"automountServiceAccountToken": False, "enableServiceLinks": False,
                     "restartPolicy": "Never", "activeDeadlineSeconds": math.ceil(timeout) + 30,
                     "terminationGracePeriodSeconds": 0, "containers": [probe]})
    labels = copy.deepcopy(template.get("metadata", {}).get("labels", {}))
    # An injected mesh sidecar would intercept the connection and keep the pod from finishing.
    if "sidecar.istio.io/inject" in labels:
        labels["sidecar.istio.io/inject"] = "false"
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": f"{PROBE}-{secrets.token_hex(4)}", "namespace": reviewer["metadata"]["namespace"],
                         "labels": labels,
                         "annotations": {"sidecar.istio.io/inject": "false", "linkerd.io/inject": "disabled"}},
            "spec": pod_spec}


def last_line(name, namespace):
    logs = kubectl("logs", name, "-n", namespace, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lines = logs.stdout.strip().splitlines() if logs.returncode == 0 else []
    return lines[-1] if lines else ""


def probe(reviewer, timeout=PROBE_TIMEOUT):
    """Fail closed unless the probe pod proves the reviewer's egress is policed within timeout."""
    pod = probe_pod(reviewer, timeout)
    name, namespace = pod["metadata"]["name"], pod["metadata"]["namespace"]
    # Each run has its own pod name, so concurrent installers never read or delete each other's.
    try:
        kubectl("create", "-f", "-", document=pod, check=True, stdout=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        state = "not yet scheduled"
        while time.monotonic() < deadline:
            found = kubectl("get", "pod", name, "-n", namespace, "-o", "json",
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if found.returncode:
                # A transient API error is retried; a pod that is gone is reported at the deadline.
                state = found.stderr.strip() or "could not read the probe pod"
                time.sleep(2)
                continue
            status = json.loads(found.stdout).get("status", {})
            phase = status.get("phase", "Pending")
            if phase == "Succeeded":
                return
            if phase == "Failed":
                state = last_line(name, namespace) or status.get("reason") or "failed"
                break
            waiting = [c.get("state", {}).get("waiting", {}).get("reason")
                       for c in status.get("containerStatuses", [])]
            state = ", ".join(filter(None, waiting)) or phase
            time.sleep(2)
        else:
            state = f"no result after {timeout:g}s ({last_line(name, namespace) or state})"
        raise RuntimeError(
            "Isolation probe could not prove that NetworkPolicy is enforced: " + state
            + ". New workloads remain at zero replicas and existing workloads were not updated."
            " Check that the CNI enforces NetworkPolicy, that the runtime egress except lists cover the"
            " cluster's Service range and the API server's endpoint addresses, and that the probe pod's"
            " image can run, then run the installer again.")
    finally:
        try:
            kubectl("delete", "pod", name, "-n", namespace, "--ignore-not-found", "--wait=false",
                    check=True, stdout=subprocess.DEVNULL)
        except subprocess.CalledProcessError as err:
            print(f"warning: could not delete pod {name} in {namespace}: {err}", file=sys.stderr)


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
    # The probe pod carries the reviewer's labels. Deployment and Rollout selectors include a
    # pod-template hash, so their controllers never adopt it; a bare ReplicaSet would.
    reviewers = [doc for doc in workloads if doc["metadata"].get("name") == REVIEWER
                 and (group(doc), doc["kind"]) in (("apps", "Deployment"), ("argoproj.io", "Rollout"))
                 and doc["metadata"].get("namespace") and doc.get("spec", {}).get("template")]
    if workloads and len(reviewers) != 1:
        raise ValueError("Expected one namespaced pr-agent-reviewer Deployment or Rollout with a pod template"
                         " for the isolation probe")
    for namespace in namespaces:
        apply(namespace)
    ensure_seed(seeds[0])
    for batch in (policies, resources):
        if batch:
            apply({"apiVersion": "v1", "kind": "List", "items": batch})
    if not workloads:
        return
    for doc in workloads:
        if (group(doc), doc["kind"]) in SCALABLE:
            create_absent(at_zero(doc), "--save-config")
    probe(reviewers[0], timeout)
    apply({"apiVersion": "v1", "kind": "List", "items": workloads})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe-timeout", type=float, default=PROBE_TIMEOUT, metavar="SECONDS",
                        help="how long the isolation probe may take, including the image pull (default %(default)s)")
    options = parser.parse_args()
    if options.probe_timeout <= 0:
        parser.error("--probe-timeout must be positive")
    try:
        reconcile(sys.stdin, options.probe_timeout)
    except (ValueError, RuntimeError, subprocess.CalledProcessError, yaml.YAMLError) as err:
        sys.exit(str(err))
