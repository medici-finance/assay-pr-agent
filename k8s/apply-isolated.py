#!/usr/bin/env python3
"""Apply a rendered isolated profile, preserving the setup-owned settings document."""
import json
import subprocess
import sys

import yaml


SEED = "pr-agent-shepherd-settings"
# Built-in kinds that only prepare for workloads. Everything else, including workload custom
# resources such as an Argo Rollout, is applied last, after its prerequisites succeeded.
DEPENDENCIES = {"ConfigMap", "Secret", "ServiceAccount", "Service", "PersistentVolumeClaim", "Role", "RoleBinding",
                "ClusterRole", "ClusterRoleBinding", "ResourceQuota", "LimitRange", "PodDisruptionBudget",
                "PriorityClass", "StorageClass", "Endpoints", "EndpointSlice"}


def apply(document):
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(document), text=True, check=True)


def ensure_seed(seed):
    namespace = seed["metadata"]["namespace"]
    get = ["kubectl", "get", "configmap", SEED, "-n", namespace, "--ignore-not-found", "-o", "name"]

    def exists():
        return bool(subprocess.run(get, text=True, stdout=subprocess.PIPE, check=True).stdout.strip())

    if exists():
        return
    # POST has create-only semantics even when two initial installations race.
    result = subprocess.run(["kubectl", "create", "-f", "-"], input=json.dumps(seed),
                            text=True, stderr=subprocess.PIPE)
    if result.returncode and not exists():
        raise RuntimeError(result.stderr.strip() or "Could not create the settings ConfigMap")


def reconcile(stream):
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
        elif doc["kind"] in DEPENDENCIES:
            resources.append(doc)
        else:
            workloads.append(doc)
    if len(seeds) != 1 or not seeds[0]["metadata"].get("namespace"):
        raise ValueError("Expected one namespaced pr-agent-shepherd-settings ConfigMap")
    for namespace in namespaces:
        apply(namespace)
    ensure_seed(seeds[0])
    for batch in (policies, resources, workloads):
        if batch:
            apply({"apiVersion": "v1", "kind": "List", "items": batch})


if __name__ == "__main__":
    try:
        reconcile(sys.stdin)
    except (ValueError, RuntimeError, subprocess.CalledProcessError, yaml.YAMLError) as err:
        sys.exit(str(err))
