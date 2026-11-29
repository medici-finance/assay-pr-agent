# pr-agent on Kubernetes with Flux

This mirrors `compose.yaml`: one pod with the `setup`, `sync`, and `reviewer`
containers sharing the `state`, `repos`, and `model-auth` volumes. Instead of
compose's attachable manager, the `setup` container runs the browser wizard
directly as a sidecar.

## Deploy

Copy this `k8s/` directory into the root of your GitOps repository, then point
Flux at it:

```sh
kubectl apply -f k8s/flux.yaml
kubectl -n pr-agent get pods
```

Change `sourceRef.name` in `k8s/flux.yaml` if your GitRepository is not named
`flux-system`.

## Configure

The wizard exits after each session and the sidecar restarts it, so the setup
port is always available. Each session generates a random **setup key** and
prints it to the log. Read the current one:

```sh
kubectl -n pr-agent logs deploy/pr-agent -c setup | grep 'Setup key'
```

In a second terminal, forward the setup port, open `http://127.0.0.1:8765/` in
your browser and enter the key. The page keeps it in a session cookie; click
**Print key to console** to have the current key printed to the log again. Keep
the local port at `8765`; the wizard checks the `Host` header.

```sh
kubectl port-forward -n pr-agent svc/pr-agent 8765:8765
```

If you choose provider **login** (Cursor, Claude or Codex), the browser asks you
to continue in the installer terminal when the provider CLI signs in:

```sh
kubectl attach -it -n pr-agent deploy/pr-agent -c setup
```

Finish the sign-in there and detach with **Ctrl-P**, **Ctrl-Q**. `sync` and
`reviewer` wait for the first setup to complete and reload when a configuration
is saved.

After the first save, each session opens on the **settings** page, where one
setting changes at a time and each save reloads `sync` and `reviewer`. Click
**Run the setup wizard** on that page to add or remove projects or to replace
credentials; the page returns when the wizard saves. To switch the provider
account, request a fresh sign-in and end the current session with **Close
settings** in the browser; the next session runs with `--reauth`:

```sh
kubectl exec -n pr-agent deploy/pr-agent -c setup -- touch /state/.reauth
```

## Notes

- Image: `ghcr.io/medici-finance/assay-pr-agent:main` (linux/amd64); `latest` is an
  alias of `main`. Pin a digest or `sha-<commit>` tag for reproducible deployments.
- If the GHCR package is private, uncomment `imagePullSecrets` and create the
  pull secret.
- The three PVCs are `ReadWriteOnce`; the Deployment uses one replica and the
  `Recreate` strategy so the volumes are never attached twice.
- The setup wizard writes credentials to `/state` and `/model-auth`. For
  environment-only credentials, see the Kubernetes Secret example in the main
  `README.md`.
- Each wizard session prints a random setup key to the `setup` container log.
  It is valid until that session ends, so treat container logs as a credential
  and restrict log access.
- The compose `sync` healthcheck is intentionally not a Kubernetes readiness
  probe: it would mark the pod not-ready before setup completes and block the
  setup Service.
- The containers run with a read-only root filesystem and a 1Gi `emptyDir` on
  `/tmp`. Everything that persists lives on the three PVCs.
- `pr-agent-egress` is an egress-only NetworkPolicy: DNS on port 53 to the
  cluster DNS pods by selector, DNS to any other destination (the kube-dns
  Service IP is cluster-specific, some CNIs evaluate egress before Service DNAT
  and NodeLocal DNSCache uses a link-local node address), plus the public
  internet, where the forge, model providers and advisory databases live. Keep
  the selector rule: Cilium and other identity-based CNIs match a destination
  inside the cluster by identity, never by CIDR, so an `ipBlock` rule alone
  drops every lookup and the poller logs `deskmonitor pr exited 2` forever.
  Private ranges (RFC1918, CGNAT `100.64.0.0/10`, link-local including cloud
  metadata) are blocked. If your forge, GitLab instance or proxy is in one of
  them, drop it from `except`. NetworkPolicy cannot restrict traffic from a pod
  to the node it runs on, so a private service listening there is a host-level
  concern, not this policy's.
  Ingress is not restricted, so `kubectl port-forward` works and you can expose
  the setup port with your own Traefik `IngressRoute` (limit it to the Traefik
  namespace).

## Isolated reviewer and shepherd

Use the standalone `k8s/isolated` Kustomization for the separate setup,
reviewer, and shepherd Deployments. It installs into `pr-agent-isolated`.
Render the profile with `kubectl kustomize k8s/isolated`. Keep the existing
Flux path for your running reviewer until you are ready to cut over.

| Identity | Credential and private storage | Access |
| --- | --- | --- |
| `pr-agent-setup` | Its own Kubernetes ServiceAccount token | Get, update and patch the named `pr-agent-shepherd-settings` ConfigMap |
| `pr-agent-reviewer` | `pr-agent-reviewer-credentials`, reviewer state and ledger PVCs | Read change contents, post reviews and configured checks |
| `pr-agent-shepherd` | `pr-agent-shepherd-branch` (file key `token`), `pr-agent-shepherd-model`, worker journal PVC | Read one project's change and CI, update eligible source branches under forge protection |
| Sync container in the reviewer pod | `pr-agent-clone-credentials`, a private temporary directory | Refresh checkouts using a separate clone-only identity. The reviewer mounts the checkout directory read-only. |

The runtime pods have no Kubernetes API token. Setup has no Secret references,
state mounts, or rollout permission. Its settings document is projected into
both runtimes as a read-only directory. Flux seeds the ConfigMap once via
`kustomize.toolkit.fluxcd.io/ssa: IfNotPresent`. Other controllers must also
leave the mutable document under setup's ownership after creation. The isolated
profile uses API-key provider credentials. Keep each runtime's provider key in
its own Secret and provision the credentials through your normal secret
management system.

Before starting the isolated reviewer:

1. Pin the tested image in a site overlay and create the role-specific Secrets
   named in the table. Use the forge/provider environment variable names in the
   [project README](../README.md). The clone Secret needs only the configured
   forge's read-only credentials. Supply the branch token with access to one
   project, without protection bypass. Scope the reviewer credential to
   contents-read, PR comments and any configured status/check publishing.
2. Supply a GitOps-owned `pr-agent-site-policy` ConfigMap in
   `pr-agent-isolated`. Its data keys are startup environment variables.
   Include `REVIEW_PROJECTS` with a managed checkout, HTTPS forge address,
   visibility and numeric requester IDs. Set the worker's `SHEPHERD_PROJECT`
   to that exact project key and supply `SHEPHERD_BRANCH_PREFIX`,
   `SHEPHERD_REQUIRED_CHECKS`, `SHEPHERD_REPAIR_PATHS`,
   `REVIEW_MAX_INPUT_TOKENS`, `SHEPHERD_MAX_INPUT_TOKENS` and
   `SHEPHERD_MAX_ATTEMPTS` as documented in the project README. Keep tokens,
   private keys, filesystem paths to private state, and secret references out
   of shared settings. Update resource limits, network destinations, credentials,
   and hard ceilings in the site overlay.
3. When migrating a project, stop the original poller and worker and let
   in-flight operations settle. Back up the stopped reviewer state, ledger,
   and outstanding worker journals before switching. Restore review queues and
   publication receipts to the new review-state PVC. Remove legacy wizard
   credential bundles from the restored copy and supply new role-specific
   identities. Keep the ledger and journal backups for the handoff API cutover.
   Running two independent pollers against one project can duplicate reviews
   and model spend.
4. Reconcile the isolated profile through Flux or use the manual installer below.
   Confirm that sync populates the managed checkout and one reviewer polls
   the expected project. The setup Deployment serves the projected settings. The
   shepherd starts at zero replicas until the handoff API and private ledger
   cutover are available. Check the ledger and journal
   subdirectories remain owned by UID 10001 with mode 0700 across a pod
   recreation. Prepare the volume roots as described below. Keep the old workloads stopped
   for the duration of the cutover.

### Manual reconciliation

The settings ConfigMap contains live data once setup has saved a revision.
Flux honors the seed annotation in this profile. For manual installation
and every subsequent update, use the helper from the repository root. Point
`kubectl kustomize` at your complete site overlay, including the site policy,
network rules, and, when enabled, the handoff API resources:

```sh
kubectl kustomize path/to/your/site-overlay | uv run --frozen --python 3.12 python k8s/apply-isolated.py
```

The helper checks for exactly one namespaced settings seed in the rendered
manifests, establishes the namespace, and creates the seed only when absent.
It applies NetworkPolicies first, then dependencies and then workloads. A
failed policy apply stops the installation before it submits the workload
batch. Install any site CRDs, wait for their Established condition, and make
their controllers available before installing the profile. Render CRDs in a
separate Kustomization. These steps preserve the operator's
revision and enabled state even during simultaneous first installations.
A direct `kubectl apply -k` of this profile would reapply the seed value.

The helper only creates and updates; it never deletes. NetworkPolicy allows
add up, so a site policy you remove or rename from the overlay stays in force
until you delete it. When you drop or rename one, delete the old object
explicitly, then check that only the intended policies remain:

```sh
kubectl -n pr-agent-isolated delete networkpolicy <old-name>
kubectl -n pr-agent-isolated get networkpolicy
```

### Rolling out startup policy

The `pr-agent-site-policy` ConfigMap supplies environment variables at pod
creation. For GitOps, use a content-hashed ConfigMap in the site overlay.
For example, place the bootstrap settings in `site-policy.env` and add:

```yaml
configMapGenerator:
  - name: pr-agent-site-policy
    envs: [site-policy.env]
```

Keep Kustomize's name suffix hashes enabled for this generator. Render the
overlay and check that the reviewer, sync, and shepherd `envFrom` references
carry the new hash. The site owner reconciles it through Flux or the manual
installer. Changed pod templates trigger replacement of the affected pods.
For site policy changes involving authorization or budget ceilings, use two
reconciliations. In the first, set the shepherd Deployment to `replicas: 0` in
the overlay together with the policy change, so neither Flux nor the manual
installer can restart the worker from a replica count the overlay still
declares. Wait for any in-flight operation to settle and for the reviewer
rollout to finish. Only then restore the shepherd's replica count in a second
reconciliation. Check the applied templates and rollout with:

```sh
kubectl -n pr-agent-isolated rollout status deployment/pr-agent-reviewer
kubectl -n pr-agent-isolated rollout status deployment/pr-agent-shepherd
```

If your site uses a fixed ConfigMap name, include a new site-owned revision
annotation in each affected Deployment's `spec.template.metadata.annotations`
in the same change. The fixed-name `pr-agent-shepherd-settings` document is
separate. The setup service owns its mutable revisions and the shared reload
milestone reads these between jobs.

### Storage preparation

The sync checkout has a 20 GiB ephemeral limit. The reviewer and sync containers
request 24 GiB of node ephemeral storage in total, including temporary files
and room for logs. Size the checkout limit and both requests in your overlay
if a project's full history exceeds this capacity. A pod replacement fetches
the checkouts again.

Prepare each restored volume offline before starting either pod. Use a storage
administrator or the CSI provisioner's restore controls. Set the *root* of each
ledger and journal volume to group 10001 with mode 2770. Kubelet checks the
mount root when the workload requests `OnRootMismatch`. A mismatched group,
missing group rwx, or missing setgid bit can trigger a recursive ownership and
mode change that opens the service's private child and prevents it starting.
On Linux, for a stopped restore mounted at the example paths:

```sh
for root in /restore/ledger /restore/journal; do
    chgrp 10001 "$root" && chmod 2770 "$root" || exit 1
    install -d -o 10001 -g 10001 -m 0700 "$root/private" || exit 1
    chmod g-s "$root/private" || exit 1
    stat -c '%n %u:%g %a' "$root" "$root/private" || exit 1
done
```

The parent should report group 10001 and mode 2770. The child should report
10001:10001 and mode 700. Keep restored database, lock and journal files
readable and writable by UID 10001. Verify both paths after mounting and after
a pod recreation. CSI drivers that apply mount groups themselves can ignore
`fsGroupChangePolicy`. Use a compatible storage class for volumes that rely
on private POSIX modes.

### Site egress rules

The isolated policies deny pod ingress and permit the runtimes to reach the
public HTTPS endpoints and cluster DNS pods. Before deployment, obtain the
actual pod, Service, node, control-plane and metadata CIDRs from your cluster
and network administrators. The runtime's public HTTPS rule excludes the
default private and link-local ranges for both IP families. For every cluster
range outside those exclusions, append its prefix to the matching IP family's
`except` list in your site Kustomization. A separate NetworkPolicy cannot
subtract an existing allow. Replace the example prefixes in this patch and
repeat each `add` for the other site-specific prefixes:

```yaml
patches:
  - target:
      group: networking.k8s.io
      version: v1
      kind: NetworkPolicy
      name: pr-agent-runtime-egress
    patch: |-
      - op: test
        path: /spec/egress/1/to/0/ipBlock/cidr
        value: 0.0.0.0/0
      - op: add
        path: /spec/egress/1/to/0/ipBlock/except/-
        value: 192.0.2.0/24
      - op: test
        path: /spec/egress/1/to/1/ipBlock/cidr
        value: '::/0'
      - op: add
        path: /spec/egress/1/to/1/ipBlock/except/-
        value: '2001:db8::/48'
```

Apply the rules to an isolated canary before enabling adoption. Standard
NetworkPolicy cannot block traffic to the pod's own node in all cases. Use
host-level policy for node services requiring isolation. Configure an explicit
destination rule for any private forge, nonstandard HTTPS port or proxy. If
your CNI evaluates egress before Service translation,
add the exact DNS Service IP on UDP/TCP 53. For NodeLocal DNSCache allow the
node-local resolver address on those same ports.

Before enabling the setup Deployment, include an egress rule for your cluster's
API server. Read its Service IP and the backend addresses and ports:

```sh
kubectl -n default get svc kubernetes -o wide
kubectl -n default get endpointslice -l kubernetes.io/service-name=kubernetes -o wide
```

Replace the two example addresses below with those addresses, include each
actual control-plane backend, and use the advertised backend port. Use /128
for individual IPv6 addresses. Add this policy to the site Kustomization. On
an identity-based CNI, use its API-server identity rule if the endpoint IP
rules cannot select the control plane.

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: setup-to-apiserver
  namespace: pr-agent-isolated
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: pr-agent-setup
  policyTypes: [Egress]
  egress:
    - to:
        - ipBlock: {cidr: 192.0.2.1/32}   # Kubernetes Service IP
      ports:
        - {protocol: TCP, port: 443}
    - to:
        - ipBlock: {cidr: 198.51.100.2/32}   # API endpoint address
      ports:
        - {protocol: TCP, port: 6443}
```

Operators can inspect the setup binding after applying the profile with
`kubectl auth can-i patch configmap/pr-agent-shepherd-settings -n pr-agent-isolated --as=system:serviceaccount:pr-agent-isolated:pr-agent-setup`.
The corresponding Deployment patch and Secret reads should each return `no`.


### Change the operating limits

An operator with port-forward access to the setup Pod can read and replace its
settings. Run the following tunnel in a separate terminal.

```sh
kubectl -n pr-agent-isolated port-forward deployment/pr-agent-setup 8765:8765
```

For example, lower the cumulative input budget to 12,000 tokens. The read
returns the settings and the Kubernetes resource version used for the save.

```sh
curl -fsS http://127.0.0.1:8765/settings > current.json
python3 -c 'import json, sys
body = json.load(sys.stdin)
body["settings"]["revision"] += 1  # exact integer arithmetic, unlike jq doubles
body["settings"]["max_total_tokens"] = 12000
json.dump(body, sys.stdout)' < current.json > next.json
curl --fail-with-body -X PUT -H 'Content-Type: application/json' \
  --data-binary @next.json http://127.0.0.1:8765/settings
```

On HTTP 409, read the latest settings, reconcile the edits and submit the
next revision. Each save must raise the stored revision by at least 1 and at
most 1,000 (`MAX_REVISION_STEP`). The editor refuses any other revision with
HTTP 400, names the allowed range and leaves the ConfigMap unchanged. The step
keeps routine edits far below the revision ceiling of 2^64 - 1. After restoring
an older ConfigMap, use the current resourceVersion and save until the revision
exceeds both runtime checkpoints. A checkpoint is at most the last revision you
saved before the restore. Its exact value is the `revision` in that role's
`shepherd-settings.checkpoint`. If the checkpoints are more than 1,000 ahead,
this takes several saves. Each role stays paused until a save passes its own
checkpoint, and then uses that save, so the two roles can resume at different
saves. Give every stepping save the settings you intend, or `"enabled": false`
until the last one. If GET
returns `"settings": null`, the ConfigMap contains a missing or invalid settings
document. The editor treats it as revision 0. Supply the returned resourceVersion
and a complete, valid document, then step up the same way past the last revision
either runtime accepted. Only the editor enforces the step. A runtime accepts any
higher revision, because a role that was stopped or lagging must accept the total
of the saves it missed. Setup listens on loopback and accepts JSON writes only through
the operator port-forward. The namespace Role limits the Kubernetes PATCH to
the seeded ConfigMap. Known limit: the editor serves one request at a time, so a slow
or stalled upload from one port-forward makes other editor requests wait until
it finishes or the connection drops. Uploads are capped at 128 KiB and hold no
lock while they stall, and anyone who can cause this already has port-forward
access and can write any setting. The revision is a positive increasing integer. Schema
1 requires `enabled` and accepts optional `max_input_tokens` (per model
invocation), `max_total_tokens` (per adoption), `max_attempts` (one to five)
and `requester_ids` (numeric IDs allowed to start a shepherd job). The
requester list intersects each project's bootstrap list. Each effective cap
is the smaller of the bootstrap and projected value. Removing an optional
field restores its bootstrap value. Changing the limits preserves existing
debits in the adoption ledger.

Kubernetes delivers projected updates asynchronously. The reviewer reopens
the file before private review and the worker checks it at job, reservation
and branch admission boundaries. A malformed, missing, or regressed projection
pauses new private model work and pushes. Each role persists the accepted
revision and digest in its private `SHEPHERD_STATE_DIR`. Keep its
`shepherd-settings.checkpoint` with the ledger or worker journal when moving
a volume. A restarted pod rejects an older projection or a changed document
that reuses the accepted revision. Routine review continues,
and authorized stop commands still apply. Disabling shepherding or removing
its requester's access ends active adoptions on the next reviewer cycle.
An operation already admitted can finish. To drain during a cutover, disable
shepherding, wait for both projected files to show the new revision and check
for outstanding admissions before stopping processes. File-based installations
without `SHEPHERD_SETTINGS_FILE` retain their existing setup flow.

### Recover from a revision past the step

A ConfigMap changed outside the editor, for example with `kubectl edit`, is not
held to the step. If a runtime accepted a revision near the ceiling, the editor
cannot save a higher one. A checkpoint far above the stored revision, or above
0 when GET returns `"settings": null`, would need impractically many saves to
pass. In either case, reset the checkpoints to recover. Keep both roles
stopped until the last step. The reset also permanently drops rollback
protection against every settings copy made before it. A ConfigMap backup, a
GitOps manifest or an old edit buffer with a revision above the new one counts
as an advance and would be accepted. Delete or renumber those copies, or reset
to a revision above all of them.

1. Scale `pr-agent-reviewer` and `pr-agent-shepherd` to zero replicas.
2. Replace the settings with a valid document at a low revision. The editor
   refuses a lower revision, so use `kubectl`. The patch also removes a
   `binaryData` copy of the key, which Kubernetes would otherwise reject as a
   duplicate:

   ```sh
   kubectl -n pr-agent-isolated patch configmap pr-agent-shepherd-settings --type merge \
     -p '{"data":{"settings.json":"{\"schema\":1,\"revision\":1,\"enabled\":false}"},"binaryData":{"settings.json":null}}'
   ```

3. From a maintenance Pod that mounts each role's volume, delete
   `shepherd-settings.checkpoint` from its `SHEPHERD_STATE_DIR`. Leave the
   ledger and worker journal in place. Run the Pod as UID and GID 10001, like
   the role Pods. The namespace refuses root, and only the owner can unlink a
   file in the 0700 directory. Omit `fsGroup`, or pair it with
   `fsGroupChangePolicy: OnRootMismatch`. Otherwise kubelet changes the private
   directory's group and mode, and the role refuses it, as described under
   storage preparation.
4. Restore the replicas. Each role records the projected revision as its new
   checkpoint on its first load. Continue with ordinary editor saves.
