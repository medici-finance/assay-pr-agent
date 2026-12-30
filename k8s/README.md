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

- Image: `ghcr.io/medici-finance/assay-pr-agent:main` (linux/amd64; also linux/arm64
  once the `IMAGE_PLATFORMS` repository variable turns arm64 on, see the main README);
  `latest` is an alias of `main`. Pin a digest or `sha-<commit>` tag for reproducible
  deployments. A digest published with arm64 on is a multi-platform index: each node
  pulls the image for its own architecture, so one pin works on amd64 and arm64 nodes.
  Any other digest is amd64-only; keep such a pin on amd64 nodes.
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

## Laya classification service

`k8s/laya/` is an optional, separate Kustomization for the
[Laya service](../laya-service/README.md): typed `choice`, `yesno` and `score`
questions about a text, answered on CPU in the cluster with a probability per
option. It is not listed in `k8s/kustomization.yaml`, so Flux does not apply it
unless you add it. Apply it after `pr-agent.yaml` has created the namespace:

```sh
kubectl apply -k k8s/laya
kubectl -n pr-agent rollout status deploy/laya
```

Other pods in the `pr-agent` namespace call it at:

```
http://laya.pr-agent.svc:8080/v1/classify
```

```sh
kubectl -n pr-agent exec deploy/pr-agent -c reviewer -- curl -s \
  http://laya.pr-agent.svc:8080/v1/classify -H 'Content-Type: application/json' \
  -d '{"state":"cleanup() ignores the error from os.Remove","questions":[{"id":"severity","type":"choice","instructions":"How severe is this review finding?","options":["nit","low","medium","high"]}]}'
```

- Image: `ghcr.io/medici-finance/assay-pr-agent-laya` (public; linux/amd64 and
  linux/arm64 once `IMAGE_PLATFORMS` turns arm64 on, amd64 only otherwise), published by
  `.github/workflows/laya-container.yml` the same way as the reviewer image:
  every push to `main` (`main`, `latest`, `sha-<commit>`) and every Git tag
  (the tag's own name only, never `sha-<commit>`). The weights, ONNX Runtime and the
  exported graph are in the image; the pod downloads nothing.
- The image is pinned once, on the `image:` line in `k8s/laya/deployment.yaml`,
  as a published build's `sha-<commit>` tag plus its digest
  (`…-laya:sha-<commit>@sha256:<digest>`). `kubectl apply -k` and a plain
  `kubectl apply -f` therefore run the same immutable image. A newer build is
  a changed pod template, so applying it rolls the pod. To move to a newer
  build, take its full commit sha and digest (every publish's run log prints
  `sha-<commit>: digest: sha256:…`; the registry has them too), replace that
  line, and apply. Change the tag and the digest together, from the same
  publish: the runtime pulls by digest and ignores the tag, so a new tag on an
  old digest still runs the old build. To run a release, the same tag as the
  reviewer image, pin `…-laya:vX.Y.Z@sha256:<digest>` with the digest that
  tag's own build printed (`vX.Y.Z: digest: sha256:…`). A release tag is a
  separate build of the tagged commit, so its digest differs from that
  commit's `sha-<commit>`. A Git tag that is reserved (`main`, `latest`,
  `sha-…`, `git-ref-…`) or not a valid registry tag is published as
  `git-ref-<hash>` instead; use the name that line prints. The digest is the
  image index, which resolves to the node's own architecture. The build pinned
  now is amd64-only, so the Deployment and the calibration job set
  `nodeSelector: kubernetes.io/arch: amd64`; once the pin names a
  multi-platform build (`docker buildx imagetools inspect` lists both
  platforms), you may remove both selectors to let pods run on arm64 nodes. A tag on a commit
  from before the Laya workflow built tags (whenever the tag is created) runs
  that commit's own workflow, which does not build Laya, so it has no Laya
  image under its name.

  ```sh
  kubectl apply -k k8s/laya
  ```
- No authentication. The `laya` NetworkPolicy admits only pods of the
  `pr-agent` namespace, on port 8080, and denies all egress, DNS included.
  NetworkPolicy does not filter the kubelet's probes from the node.
- `pr-agent-egress` blocks private ranges, which include the pod and Service
  networks, so `pr-agent-to-laya` adds one egress rule for the `pr-agent` pods,
  on port 8080 only. It names the `laya` pods by `podSelector`, which matches
  on CNIs that apply egress policy after Service DNAT (Cilium, Calico). A CNI
  that applies it before DNAT sees the Service's ClusterIP instead, and this
  example ships no rule for that. A rule for a ClusterIP outlives the Service.
  If the Service is deleted and its address is reused by another Service, the
  reviewer pods could reach that Service on 8080. On such a CNI, add your own
  egress rule for the `pr-agent` pods: an `ipBlock` of the laya Service's
  ClusterIP (`/32`, or `/128` for IPv6), on TCP 8080 only. Keep it outside
  this directory, and remove it before you delete or recreate the Service.
  Cilium, which the production cluster runs, does not need it.
  A client in another namespace (for example
  `pr-agent-isolated`) needs a `namespaceSelector` entry in the `laya` ingress
  rule and an egress rule of its own.
- Resources: requests 2 CPU and 3Gi, limits 4 CPU and 4Gi, with
  `LAYA_THREADS=3` (one CPU left for the HTTP server and the probes).
  Measured locally the process holds 1.5 GiB after short
  requests and 2.4 GiB after the largest request the defaults admit. A short
  finding takes well under a second; eight questions over a state that fills
  the 512-token window took up to about 20 seconds. `LAYA_MAX_CONCURRENT=1`
  runs one forward pass at a time; up to `LAYA_MAX_QUEUE=4` more requests wait
  up to `LAYA_REQUEST_TIMEOUT_SECONDS` for it, and any beyond that get `503`
  at once.
- `/healthz` (liveness) answers as soon as the process serves HTTP; `/readyz`
  (readiness) once the model is loaded, about 3 seconds after start. A startup
  probe on `/readyz` gives the load 2 minutes and restarts a container whose
  load hangs.
- `terminationGracePeriodSeconds: 90` covers the 5 s drain plus the longest
  request (10 s body read, slot wait and inference at 30 s each) plus 5 s:
  80 s. Raise it with `LAYA_REQUEST_TIMEOUT_SECONDS`.
- Runs as UID 65532 with a read-only root filesystem, no capabilities and the
  `RuntimeDefault` seccomp profile, within the namespace's `restricted` Pod
  Security level. It needs no writable volume.

## Code-intel service (spike)

`k8s/code-intel/` deploys the [code-intel prototype](../code-intel/README.md) (issue #235): SCIP
definition, references and enclosing queries for one commit of a configured repository. It is a
spike for evaluation. It is not listed in `k8s/kustomization.yaml`, and reviews do not ask it unless you switch that on ("Use it in reviews" below). Pin
an image published to `ghcr.io/medici-finance/assay-pr-agent-code-intel` (or one you built) by
digest on both `image:` lines of `deployment.yaml` and the one in `fetch.yaml`, set the API
server address in `network.yaml`, create the shared secret the worker presents to the fetch
service, then apply. The `pr-agent` namespace must exist first (apply `pr-agent.yaml`): the
secret needs it, and without it the apply creates only its one cluster-wide object, a
ClusterRoleBinding, for which it needs cluster-wide rights.

```sh
kubectl -n pr-agent create secret generic code-intel-fetch-auth \
  --from-literal=secret="$(openssl rand -hex 32)"
kubectl apply -k k8s/code-intel
kubectl -n pr-agent rollout status deploy/code-intel-fetch
kubectl -n pr-agent rollout status deploy/code-intel
```

- **Pulling the image.** GHCR creates a new package as private, so the
  `assay-pr-agent-code-intel` package is private until its owner changes its visibility
  (the package's settings on GitHub). For a private package, as for the reviewer image,
  create a pull secret in the namespace with a token that has `read:packages`, and
  uncomment `imagePullSecrets` in `deployment.yaml`:

  ```sh
  kubectl -n pr-agent create secret docker-registry ghcr-pull --docker-server=ghcr.io \
    --docker-username=<github-user> --docker-password="$GHCR_READ_TOKEN"
  ```

  If `ghcr-pull` already exists for the reviewer image, reuse it: its token reads both
  packages when its account can. The Deployment pulls with that secret; the `code-intel`
  ServiceAccount needs none.

- **Identity.** The pod runs as its own `code-intel` ServiceAccount, bound to
  `system:auth-delegator` only. Its token is a projected volume mounted into the `api`
  container only; `automountServiceAccountToken` is off for the pod.
- **Callers.** A request must carry a projected token with the audience
  `code-intel.assay.medici-finance.dev`. The service checks it with a TokenReview, accepts
  only the `pr-agent` ServiceAccount of its namespace (`CODE_INTEL_CALLER_SERVICEACCOUNT`), then
  asks a SubjectAccessReview whether it may `get` or `create` `indexes` in the
  `code-intel.assay.medici-finance.dev` group, named after the repository. The
  `code-intel-client` Role grants that to the `pr-agent` ServiceAccount only, for the
  repositories its `resourceNames` list: add a repository there when you add it to
  `code-intel-repos`.
  `reviewer-client.yaml`, not applied by the Kustomization, is the patch that runs the
  reviewer pod as `pr-agent` and mounts such a token into the `reviewer` and `sync` containers;
  the `sync` container then asks for each head it syncs to be indexed ahead of review.
- **Admission (opt-in).** By default nothing keeps the `pr-agent` ServiceAccount to the
  reviewer: whoever may create a pod or a token in the namespace can call the service as it.
  `opt-in/admission.yaml`, which the Kustomization does not apply, holds three
  ValidatingAdmissionPolicies that pin the account to the `pr-agent` Deployment. See "Pinning the
  account" below before you apply it.
- **Warming.** The `code-intel-warm` CronJob (`warm.yaml`, applied on its own, not by the
  Kustomization) asks nightly, as `pr-agent`, for
  each managed project's synced head to be indexed ahead of review. Warm requests wait behind
  review-time ones and hold at most half the queue ([details](../code-intel/README.md#warming-indexes)).
- **Network.** The `code-intel` pod: ingress only from the `pr-agent` pods and the
  `code-intel-warm` run, on 8080; egress only to the API server, for the reviews, and to the
  `code-intel-fetch` pods on 8081. No DNS and no internet. The API server's address is
  cluster-specific and the file ships a documentation address (`192.0.2.1`), so until you
  replace it every request is refused with 503. On Cilium a `CiliumNetworkPolicy` with
  `toEntities: [kube-apiserver]` and `toEndpoints` for the `code-intel-fetch` pods says the same
  without an address. The `code-intel-fetch` pod is the only code-intel pod with internet
  egress: ingress only from the `code-intel` pod on 8081; egress to DNS and to public addresses
  on 443 (private ranges excluded). The hosts it needs are the hosts of the `"remote"` URLs in
  `code-intel-repos` and nothing else (for GitHub, `github.com`); on Cilium write that rule as
  `toFQDNs` with those names, plus a DNS rule to kube-dns. `pr-agent-to-code-intel` adds the
  reviewer's one egress rule, like `pr-agent-to-laya`, and `code-intel-warm` lets the nightly
  run reach cluster DNS and code-intel only. A CNI that applies egress policy before Service
  DNAT needs an extra rule for the `code-intel-fetch` Service IP, as for laya.
- **Volumes.** No code-intel pod mounts a volume of the reviewer's, and none follows the
  reviewer to its node. The `code-intel-fetch` pod keeps code-intel's own bare clones on the
  `code-intel-clones` volume and streams the worker a snapshot of the commit it asks for; the
  `code-intel` pod writes indexes to `code-intel-indexes`. `code-intel-repos` lists the
  repositories callers may name and the `https` remote of each.
- **Fetch secrets.** `code-intel-fetch-auth` (required) holds the secret the worker presents to
  the fetch service; the `worker` container and the fetch pod mount it, the `api` container does
  not. For a private repository, put a read-only token in the optional
  `code-intel-fetch-credentials` Secret, one key per token, and name the key as `"token"` in
  `code-intel-repos`. Only the fetch pod mounts it.
  The worker reaches the fetch service over plain HTTP inside the namespace, behind the
  NetworkPolicy, as the reviewer reaches code-intel; TLS for both links is tracked in #244.
- **Upgrading from a deployment that mounted the reviewer's repos volume.** Earlier manifests
  mounted `pr-agent-repos` read-only into the `worker` container and pinned the pod to the
  reviewer's node with a `podAffinity` on `app.kubernetes.io/name: pr-agent`. Both are gone from
  `deployment.yaml`; if you keep your own copy, drop the `repos` volume and its `/repos` mount
  and the `affinity` block. Then:
  1. Replace each `"checkout"` in `code-intel-repos` with the repository's `https` `"remote"`
     (no credentials in the URL), and add `"token"` for a private one. A leftover `"checkout"`
     stops the service at start, with a message pointing here.
  2. Create `code-intel-fetch-auth` (above) and, for private repositories,
     `code-intel-fetch-credentials`.
  3. Apply `k8s/code-intel` again. It adds the `code-intel-fetch` ServiceAccount, Deployment
     and Service (`fetch.yaml`), the `code-intel-clones` volume (`storage.yaml`) and the
     `code-intel-fetch` NetworkPolicy, and puts the `code-intel` pod's egress back to the API
     server plus the fetch service. Indexes are kept; the default-branch one is a tip for
     eviction again once a sync after the upgrade has warmed it. If the `code-intel` pod started before the
     `code-intel-fetch` Service existed, its worker exits asking for a restart:
     `kubectl -n pr-agent rollout restart deploy/code-intel`. The same restart is needed after the
     `code-intel-fetch` Service is deleted and created again: the worker keeps the address it
     started with. Create `code-intel-fetch-auth` before applying: the `code-intel` pod does not
     start without it.
- **Limits.** `api`: 1 CPU, 3Gi, heads decoded in memory up to 1024 MiB of estimated heap
  (`CODE_INTEL_MAX_RESIDENT_MB`) plus one load, `GOMEMLIMIT` 2400MiB, at most 160 MiB of index
  loaded at once (a larger head is loaded Go module by Go module). `worker`: 2 CPU, 4Gi, one
  indexer at a time, 900 s per indexer and 3600 s per commit, an 8Gi scratch volume. `fetch`:
  1 CPU, 1Gi, one fetch per repository at a time, 600 s per fetch and as long again to stream
  its snapshot.
- All containers, in both pods, run as UID 65532 with a read-only root filesystem, no capabilities and the
  `RuntimeDefault` seccomp profile, within the namespace's `restricted` Pod Security level.

**Upgrading an install from before #274.** The `api` container now needs
`CODE_INTEL_CALLER_SERVICEACCOUNT` (`pr-agent` in `deployment.yaml`), and does not start without
it. Change the manifests before, or together with, the image: applying this directory at the
commit the image was built from does both. If you keep your own copy of the Deployment, add the
variable to the `api` container's `env` first, and only then change the image digests (the two
in `deployment.yaml` and the one in `fetch.yaml`). An install from before the separate fetch pod
also needs the steps under "Upgrading from a deployment that mounted the reviewer's repos
volume" above. An
older image ignores the variable, so adding it early is safe. With a new image and no variable
the `api` container restarts in a loop (`CrashLoopBackOff`) and the service is down;
`kubectl -n pr-agent logs deploy/code-intel -c api` ends with
`CODE_INTEL_CALLER_SERVICEACCOUNT is not set: ...`.

Applying this directory at the new commit changes one more thing for an existing install. It
limits the `code-intel-client` Role to the repositories in its `resourceNames`, and the shipped
list names this repository only: list yours there, as in `code-intel-repos`, or the reviewer
answers 403 for them. If you only add the variable to your own Deployment, your Role keeps
working as it is. The admission policies are not part of the apply: they are opt-in ("Pinning
the account" below), and until you apply them `kubectl create token pr-agent` works as before.

The reviewer cannot call the service until it runs as the `pr-agent` ServiceAccount. That is
`reviewer-client.yaml`, which the Kustomization does not apply:

```sh
kubectl -n pr-agent patch deploy pr-agent --patch-file k8s/code-intel/reviewer-client.yaml
kubectl -n pr-agent rollout status deploy/pr-agent --timeout=2m
```

This restarts the reviewer. If you have already applied the admission policies below, this
rollout is the first one they judge: make it under watch as that section says.

**Use it in reviews (off by default).** Reviews do not ask the service until
`REVIEW_CODE_INTEL_CONTEXT` is `1` on the `reviewer` container. The patch above sets it to `0`; change
that value and patch again, or:

```sh
kubectl -n pr-agent set env deploy/pr-agent -c reviewer REVIEW_CODE_INTEL_CONTEXT=1
```

[What it adds to a review](../README.md#code-intelligence-in-reviews-off-by-default) is in the main
README. `kubectl -n pr-agent logs deploy/pr-agent -c reviewer` says `Code-intel context skipped` and
why when a review went on without it.

To take the patch off again:

```sh
kubectl -n pr-agent patch deploy pr-agent --patch-file k8s/code-intel/reviewer-client-remove.yaml
```

Applying `pr-agent.yaml` again does not do that: the account stays. If the cluster is reconciled
from Git, list `reviewer-client.yaml` as a patch there instead of running `kubectl patch`. To take
it off, drop that entry and, once that is reconciled, run the `kubectl patch` with
`reviewer-client-remove.yaml` above once: dropping the entry alone leaves the account on, and so
does listing `reviewer-client-remove.yaml` in its place.

The removal patch puts the reviewer back on the namespace's default account, as `pr-agent.yaml`
ships it. If the reviewer ran as an account of its own before the client patch, copy the file and
write that account's name in place of both `null`s, and patch with the copy: one request then
takes the patch off and sets your account back. Reconciled from Git, set your account in the
Deployment there in the same change that drops the patch entry, and run the copy, not the
original, once that is reconciled.

**Pinning the account (opt-in).** `k8s/code-intel/opt-in/admission.yaml` lets only the pods of
the `pr-agent` Deployment run as the `pr-agent` ServiceAccount, only that Deployment's ReplicaSets
name it, and only a kubelet ask for its token, for a pod. A pod made by hand and
`kubectl create token pr-agent` are refused; a Job or another Deployment that names the account
is accepted and gets no pod, which shows in its events. That includes the nightly warming CronJob
(`warm.yaml`), which runs as the account: use one or the other. It needs Kubernetes 1.30 or
later and cluster-wide rights, and the namespace, the account and the Deployment's name are
written out in the file.

It is opt-in because the policies name the usernames your control plane's controllers act
under. Where those differ, the policies refuse the reviewer's own ReplicaSet or pod, and the
reviewer's Deployment is `Recreate`, so its old pod is already gone. They accept
`system:serviceaccount:kube-system:replicaset-controller` and `...:deployment-controller` (a
control plane run with per-controller credentials, as kubeadm's is) and
`system:kube-controller-manager`. Look before you apply:

```sh
kubectl -n kube-system get serviceaccount replicaset-controller deployment-controller
```

Both listed suggests the controllers have accounts of their own, the first form, but the accounts
stay once created and do not show which name the controllers use today. If they are not listed,
or to be sure, read the name from the API server's audit log, where you have
one: the `user.username` of a `create` of `replicasets` and of `pods` made by a controller. A
name of neither form goes into the two lists in the file before you apply it; if you cannot find
the name out, leave the component off. The token rule names the kubelet too: it accepts a
`system:node:` user of the group `system:nodes`, as kubelets are named where the API server runs
the `Node` authorizer (`--authorization-mode` includes `Node`; kubeadm's does). Where kubelets
act under another name, the reviewer's new pod never gets its token and does not start, and the
running pod's token is not renewed either: its code-intel calls start failing within the hour. Neither
check is proof. Apply `reviewer-client.yaml` (above) first, so that the restart below is a
rollout the policies judge, and if you applied `warm.yaml`, delete it
(`kubectl -n pr-agent delete -f k8s/code-intel/warm.yaml`): its pods would be refused. The reviewer's next rollout is,
so make it under watch:

```sh
kubectl apply -f k8s/code-intel/opt-in/admission.yaml
kubectl -n pr-agent create token pr-agent >/dev/null
kubectl -n pr-agent rollout restart deploy/pr-agent
kubectl -n pr-agent rollout status deploy/pr-agent --timeout=2m
kubectl -n pr-agent get events --field-selector type=Warning --sort-by=.lastTimestamp
```

The second line is expected to fail, with `ValidatingAdmissionPolicy
'pr-agent-serviceaccount-tokens' ... denied request: A token of the pr-agent ServiceAccount is
issued only to a kubelet, for a pod (this request came from ...).` Run these one at a time. The policies take a second or
two to take effect: repeat the second line until it is refused, and only then restart, or the
new pod can be admitted before the policies hold and the rollout proves nothing. Only a refusal
that names `pr-agent-serviceaccount-tokens` counts: any other error, such as a 403 from RBAC
because you may not create tokens there, says nothing about the policies. Each API server loads
the policies on its own, and a reply speaks only for the server that gave it: with several API
servers, wait until the line has been refused several times in a row over half a minute. That
still speaks only for the servers you reached, and the controllers may use another one (on
kubeadm each controller manager talks to its own node's): the watched rollout is good evidence,
not proof. Run the last
line in a second terminal while the status waits, and again until the rollout ends. The restart only
tests anything once the reviewer runs as the account (`reviewer-client.yaml`, above). Its old pod
is stopped first, which can take its 30-second grace period, and nothing is admitted or refused
before it is gone. If a policy then refuses the new one, the reviewer has no running pod until
you act: do not wait for the timeout, the last line shows the refusal as soon as the old pod has
gone, as an event that names a `pr-agent-serviceaccount-` policy and includes
`(this request came from <name>)`. Back out first (below) to bring the reviewer back, and only
then work out the name. A name may go into the file only from two events: a
`FailedCreate` on the reviewer's newest ReplicaSet, for the pod the ReplicaSet controller was
refused (the name goes into the pods list), and a `ReplicaSetCreateError` on the `pr-agent`
Deployment, for the ReplicaSet the Deployment controller was refused (the name goes into the
replicasets list). And only when the name is that controller's: its own account in `kube-system`
or the controller manager's. Whoever may create events in `pr-agent` can write such an event, so
confirm the name in the API server's audit log, or against how your controller manager is run,
before you write it in. A name from any other event, of a person, an add-on or a node, would let
that identity past the policies. A token refusal of a kubelet cannot be fixed by a name: the
rule asks for a `system:node:` user in the group `system:nodes`. A kubelet refused under another
name does not act in that form, and one refused under such a name lacks the group or asked for
something other than a pod; either way, leave the policies off. Events are listed by their last time, oldest first, so look at the last ones: an event from
an earlier try can still be listed, and an event without that time sorts to the top. Anyone who
may read events in `pr-agent` sees these names. To back out:

```sh
kubectl delete -f k8s/code-intel/opt-in/admission.yaml
kubectl -n pr-agent create token pr-agent >/dev/null
kubectl -n pr-agent rollout restart deploy/pr-agent
kubectl -n pr-agent rollout status deploy/pr-agent --timeout=2m
```

Run these one at a time. The delete takes a second or two to take effect, as the apply does:
repeat the second line until it succeeds, and only then restart (with several API servers,
until it has succeeded several times in a row over half a minute). The restart itself is always
accepted, but the ReplicaSet or pod it leads to is refused while the policies still hold, as
before, and the controller that was refused (the ReplicaSet controller for a pod, the Deployment
controller for a ReplicaSet) waits longer before each new try, so the reviewer can then stay down
for a minute or more. Do not leave out the restart when the reviewer has no running pod: the
ReplicaSet controller does try a refused pod again by itself, 22 seconds after a minute of
refusals on a test cluster and later the longer it was refused, but the Deployment controller
gives up on a refused ReplicaSet after a few minutes of tries, and the reviewer then stays at no
pod until something changes the Deployment. When the reviewer is running (you are backing out for
another reason), stop after the second line: there is nothing to restart. If you deleted the
warming CronJob to apply the policies, apply it again now
(`kubectl -n pr-agent apply -f k8s/code-intel/warm.yaml`).

If you may not create tokens in `pr-agent`, the second line fails with a 403 from RBAC, with or
without the policies, so it can tell you nothing: do not wait on it. Check that the bindings are
gone instead, with `kubectl get validatingadmissionpolicybinding
pr-agent-serviceaccount-pods pr-agent-serviceaccount-replicasets pr-agent-serviceaccount-tokens`,
which then answers `NotFound` for all three; wait half a minute more, which is usually enough for
every API server to drop them but not guaranteed, and restart, as above only when the reviewer
has no running pod. The restart itself is always accepted: a refusal shows as before, in the
events and as `rollout status` timing out, and then restart again a little later. If you may not
read the bindings either (they are cluster-wide), check that the delete printed `deleted` for all
six objects, wait a minute, and restart on the same terms. When you apply without token rights, the bindings listed say
only that the objects exist, not that the API servers enforce them: you have no check of your
own that they refuse, so ask someone who may create tokens to run the second line for you, or
accept that a watched rollout made too early can pass without being judged.

Whoever may change the `pr-agent` Deployment, its ReplicaSets or its pods, or
exec into or debug its pods, is not stopped by the policies, and a ReplicaSet, a pod or a token
from before they were applied is not looked at again (such a ReplicaSet still gets new pods).
They trust the username a request carries, so whoever may impersonate a kubelet or one of the
controllers passes them. Nor do they look at Secrets: whoever may create a Secret in `pr-agent` can still have a
long-lived token of the account written into one (type `kubernetes.io/service-account-token`).
Such a token carries no audience of its own, so code-intel refuses it unless the API server's
`--api-audiences` lists the service's audience, but the API server accepts it as `pr-agent`.
And whoever may create a pod in `pr-agent` can still give it the `code-intel` Service's labels,
and be sent the reviewer's requests, token included: the token crosses the pod network over plain
HTTP (code-intel/README.md, known gaps).

To remove the service, take the client patch off the reviewer first (without the account its
next pod would not start), and `kubectl -n pr-agent delete -f k8s/code-intel/warm.yaml --ignore-not-found`
if you applied the warming CronJob (without the account its pods would not start either), then `kubectl delete -k k8s/code-intel`, which also deletes the index
and clones volumes, then the Secrets you created by hand
(`kubectl -n pr-agent delete secret code-intel-fetch-auth code-intel-fetch-credentials
--ignore-not-found`), and `kubectl delete -f k8s/code-intel/opt-in/admission.yaml` if you applied it. Deleting
the namespace alone leaves the cluster-wide objects behind, the ClusterRoleBinding and, if you
applied them, the six admission objects: `kubectl delete -k k8s/code-intel --ignore-not-found`
and the same `delete -f` clear them.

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
batch, and workloads start only after an isolation probe passes (below). Install any site CRDs, wait for their Established condition, and make
their controllers available before installing the profile. Render CRDs in a
separate Kustomization. These steps preserve the operator's
revision and enabled state even during simultaneous first installations.
A direct `kubectl apply -k` of this profile would reapply the seed value.

Kubernetes accepts a NetworkPolicy before the CNI enforces it. So the helper
does not start workloads until it has seen the policies take effect:

1. It creates each new Deployment (or other workload with a replica count)
   with `replicas: 0`. It does not touch workloads that already exist.
2. It starts one probe pod for each isolated runtime it is about to run:
   the reviewer, and the shepherd when the overlay gives it replicas or a
   KEDA scaler or HPA targets it. Both must be in the same namespace. Each
   probe pod has its runtime's labels, ServiceAccount, image, node placement,
   DNS settings, runtime class and security settings, so that runtime's
   policies select it. The runtime's pod affinity and anti-affinity rules
   are left out, so the probe can share a node with a running replica and
   does not wait for a pod that is still at zero replicas. Pull secrets must
   be listed in the pod template's `imagePullSecrets`: the control pod uses
   the namespace's default ServiceAccount. Each runtime must be a
   Deployment or an Argo `Rollout`, whose controllers never adopt a pod
   without their template hash.
3. It also starts a control pod with the reviewer's image, node affinity
   and security settings but none of its labels or its ServiceAccount, together with a
   temporary NetworkPolicy, `pr-agent-isolation-probe-control-<run>`, that
   lets only that pod open TCP connections. No pod has Secrets, volumes or a
   Kubernetes API token, and all of them opt out of Istio and Linkerd sidecars.
   A readiness probe that never runs keeps each pod out of Service
   endpoints, so a Service that selects the reviewer's labels does not send
   traffic to a probe pod (unless it publishes not-ready addresses; see below).
4. It reads every cluster IP and port of the `kubernetes` Service, and the
   API server's real backend addresses and ports from its EndpointSlices,
   for both IP families, in `default`. If it cannot read them, or they list
   no TCP address, it stops here and fails closed.
5. Using `kubectl exec`, it checks each runtime in rounds. In a round the
   control pod must reach the API server at `KUBERNETES_SERVICE_HOST`, at
   every Service IP and at every backend address. Then the runtime's pod must resolve
   `kubernetes.default.svc` through the cluster DNS within 10 seconds (its
   policy allows this), and must fail to connect to the Service address, to
   any other address the name resolves to (such as a dual-stack cluster's
   second API Service IP) and to every backend address (its policy must
   block all of these). A CNI that checks egress before Service translation
   could block the Service IP yet allow a public backend directly; this
   catches it. Then the control pod must reach them all again. The control
   pod skips the DNS lookup, which its policy does not allow. The control
   checks show the API server was up, so a refused connection during a
   control-plane restart is not taken as proof. An inconclusive round is
   retried until the deadline.
6. Only after every runtime passes does the helper apply the workload batch
   at the configured replica counts, together with any KEDA `ScaledObject`
   or `ScaledJob`, which could otherwise scale a workload up from zero by
   itself. It deletes the probe pods, the control pod and the temporary
   policy whether the probe passed or not.

The operator running the helper needs permission to create and delete pods
and NetworkPolicies in the namespace, to `exec` into pods, and to read
the `kubernetes` Service and list `endpointslices` (group
`discovery.k8s.io`) in the `default` namespace. Each kubectl
call during the probe is bounded by the remaining time, and the cleanup
calls by 30 seconds each.

If the probe fails, or it gives no result within `--probe-timeout` seconds
(300 by default, including the image pull), the helper exits non-zero.
New workloads stay at zero replicas and existing workloads keep their
current spec, except that workloads the overlay sets to zero replicas, and
KEDA scalers it pauses at zero, are applied before the probe. A workload that
a KEDA scaler targets is never applied before the probe, even at zero
replicas; only the scaler's pause is, and KEDA then scales the workload down.
HorizontalPodAutoscalers, and KEDA `ScaledJob`s even when paused, are
applied only after the probe. A Deployment that an Argo Rollout names in
`workloadRef` is treated the same way, and gets probed. The helper reads scalers only from the
rendered overlay. A ScaledObject you removed from the overlay stays live in
the cluster (the helper never deletes), and its target is then treated as
unscaled. Delete such a scaler before reconciling: a live scaler that
targets a workload the overlay creates can scale that new workload up from
zero before the probe finishes. The helper also matches an autoscaler to
its target by name only, not by namespace, group or kind. Keep autoscalers
for other namespaces out of this overlay. Otherwise one that targets a
Deployment of the same name elsewhere makes the helper treat the isolated
workload as autoscaled. That workload then misses the early scale-down to
zero when the probe fails. The helper refuses a
runtime that uses `hostNetwork` or a Multus secondary network, which the
probe cannot vouch for. A Service that selects a runtime's labels and sets
`publishNotReadyAddresses: true` lists probe pods as endpoints while the
probe runs, so clients may briefly reach a pod that serves nothing. If a
running reviewer has a required pod anti-affinity rule against its own
labels and there is no other eligible node, the scheduler keeps the probe
pod Pending and the helper fails closed with that reason. Relax the rule or
add a node before reconciling. Each check tries its targets one after
another with a 3-second connect timeout, inside a 30-second limit per
`kubectl exec`. On a CNI that drops packets, a cluster with more than about
eight API backend addresses can exceed that limit, and the probe then fails
closed. A workload that an autoscaler or a Rollout
`workloadRef` targets is created only after the probe, even when it is new.
An Argo Rollout is never created or applied before the probe, even at zero
replicas,
because its preview or canary counts can start pods on their own. The message names the runtime and quotes the last real
observation. If the control pod could not reach the API server, check that
no cluster-wide policy blocks it. A reachable API server usually means the CNI does not enforce
NetworkPolicy, or that the cluster's Service range or the API server's
endpoint address is missing from the egress `except` list (see [Site egress rules](#site-egress-rules)).
On a CNI that applies policy after Service translation, the destination it
checks is the API server's endpoint. A managed cluster with a public
control-plane endpoint on port 443 then needs that address in the `except`
list. Read it from the `kubernetes` EndpointSlice, as shown under Site
egress rules. A failed
DNS lookup usually means the DNS rule does not match your resolver. Correct
the cause and run the helper again. It runs the probe on every reconciliation,
on one node per runtime, so it shows that policies are enforced for those
pods; it cannot show it for every node. The control pod checks the route to
the API server only from its own node. If a runtime's probe pod lands on a
node with broken routing to the API server but working DNS, a CNI that does
not enforce policy there could still pass. Settle this with a canary run on
your CNI before relying on the probe. The setup Deployment is not probed
separately, because its site policy is meant to allow the API server.

Only the built-in workload kinds and the custom resources the helper knows
(Argo `Rollout`, `Workflow` and `CronWorkflow`; Knative `Service`,
`Configuration` and `Revision`; OpenKruise workloads and jobs; OpenShift
`DeploymentConfig`; KEDA scalers and HPAs) wait
for the probe. Any other resource that creates pods, such as a Flux
`HelmRelease`, is applied with the prerequisites before the probe; keep such
resources out of this overlay. Each probe container requests 10m CPU and
32 MiB of memory with a 128 MiB memory limit. If a ResourceQuota in the
namespace requires other limits, give the namespace a LimitRange with
defaults, or the probe pod is rejected and the helper stops.

Flux applies the profile without this probe. For a first installation
through Flux, keep the reviewer at `replicas: 0` in the overlay until you
have confirmed that the policies are enforced, for example by running this
helper once against the same overlay.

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
declares. If a KEDA `ScaledObject` targets the shepherd, also pause it in the
same change with the annotation `autoscaling.keda.sh/paused-replicas: "0"`,
because KEDA would otherwise scale the worker up again when its trigger is
active. Wait for any in-flight operation to settle and for the reviewer
rollout to finish. Only then, in a second reconciliation, restore the
shepherd's replica count and remove the pause annotation. The manual
installer applies the pause before its isolation probe, so KEDA scales the
worker down even if the probe fails. The shepherd's new template waits for the
probe. Check the applied templates and rollout with:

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

An operator with port-forward and exec access to the setup Pod can read and
replace its settings. Run the following tunnel in a separate terminal.

```sh
kubectl -n pr-agent-isolated port-forward deployment/pr-agent-setup 8765:8765
```

Every editor request, read or write, needs the editor token as
`Authorization: Bearer <token>`. Without it, or with a wrong one, the editor
answers HTTP 401 and reads and writes nothing. The setup process writes a new
random token to `/run/pr-agent-setup/editor-token`, an in-memory volume of
its own Pod, each time it starts, and the previous token stops working. The
editor never returns it. Read it with `kubectl exec`, which your Kubernetes
RBAC must allow for the setup Pod. Keep it out of command lines, which other
users of a shared host can list. The commands below write it only to a
header file that only you can read, and pass that file to curl:

```sh
umask 077
EDITOR_DIR="$(mktemp -d)"  # A new private directory (mode 0700) at an unpredictable path.
printf 'Authorization: Bearer %s\n' "$(kubectl -n pr-agent-isolated exec deployment/pr-agent-setup -- \
  cat /run/pr-agent-setup/editor-token)" > "$EDITOR_DIR/auth"
```

Only you can enter `$EDITOR_DIR`, so another user on the host cannot swap the
file or read the token. After the setup Pod restarts, read the token again.
Remove the directory when you are done: `rm -rf "$EDITOR_DIR"`.

For example, lower the cumulative input budget to 12,000 tokens. The read
returns the settings and the Kubernetes resource version used for the save.

```sh
curl -fsS -H @"$EDITOR_DIR/auth" http://127.0.0.1:8765/settings > current.json
python3 -c 'import json, sys
body = json.load(sys.stdin)
body["settings"]["revision"] += 1  # exact integer arithmetic, unlike jq doubles
body["settings"]["max_total_tokens"] = 12000
json.dump(body, sys.stdout)' < current.json > next.json
curl --fail-with-body -X PUT -H @"$EDITOR_DIR/auth" -H 'Content-Type: application/json' \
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
the operator port-forward, with the editor token. The namespace Role limits the Kubernetes PATCH to
the seeded ConfigMap. Known limit: the editor serves one request at a time, so a slow
or stalled upload from one port-forward makes other editor requests wait until
it finishes or the connection drops. Uploads are capped at 128 KiB and hold no
lock while they stall. Only a client that can reach the port-forward can cause
this: on a shared host, any local user who can connect to the loopback port,
even without the token. The revision is a positive increasing integer. Schema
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

### Repository index

For the example `pr-agent.yaml` deployment, add `k8s/repository-index.yaml` to your
Flux resources after setup has written `projects.json` and the reviewer has created
its cache directory. Use the same reviewer image version for both workloads. This
CPU CronJob runs daily at 02:17 UTC alongside the reviewer on the same node. It
reads each configured managed checkout at the commit currently synchronized to
`current`, and publishes to the reviewer's cache PVC. It has no forge or model
credentials. For an operator-mounted checkout or another deployment layout, run
`cursor-review-index --repo /path/to/repo --revision HEAD --cache-dir /state/cache`
with access to the local checkout and the reviewer's cache.

The index stores identifier locations and paths, keyed by exact commit and Git blob.
Tree-sitter extracts syntax-level definitions, imports and references for Python,
Go, Java, JavaScript and TypeScript (including TSX). A text index covers common
configuration and other source formats. A Python compiler symbol-table pass also marks
direct unshadowed calls to supported same-file module-level functions
whose names are not Python builtins. Other references are candidate locations; an
identifier match alone cannot establish which implementation is called. A new
snapshot reuses parsing of unchanged blobs, with a separate parse per language.
Each local repository retains its two most recently indexed complete revisions, the
latest partial one while it is newer than those (see below), and the complete revision the daily job last indexed, so
explicit runs do not evict it: at most four. The lookup can
select the nearest available snapshot on a newer base's first-parent chain (up to 512
commits), restricted to the same Git common directory. Run the command for
a PR's base commit explicitly if it needs a different revision. When a project leaves
`projects.json`, or its path now holds another repository, the next daily run deletes the
old snapshots and the blobs only they used.
Checkouts indexed only by explicit `--repo` runs are not affected.

The daily job shares `--time-limit` (3300 s, below the Job's deadline) between the
repositories, keeping a minute for each one still to come where time allows, so one large
repository cannot use up the run. Once the time is spent, the remaining repositories are
logged as skipped. A repository over the limits, out of time or not yet
cloned is reported in the log and does not fail the Job; any other error does. A second
build waits for the first to release the cache rather than failing: up to 30 minutes for an
explicit run, and until its share of the time limit runs out in the daily job.

The index skips symlinks, submodules, generated directories, unsupported file types,
and files larger than 128 KiB. It records up to 8,192 locations per blob, definitions and imports first, and limits
a snapshot to 25,000 eligible paths, 256 MiB of source and one million locations.
If a snapshot cannot be completed, the last published snapshots remain available.
In a partial clone, blobs Git has not fetched are left out (the index never fetches), and
the snapshot is marked partial. A review never uses a partial snapshot, and any later
build of the same commit indexes it again. A missing blob in a repository that is not a
partial clone is corruption, and that build fails.
Each combination of extraction rules, Python version and grammar versions has its own
database file under `repository-index/`, so images with different rules can share the cache
without reading or overwriting each other's snapshots. The index never deletes another
version's file, since an image still running may have it open: once no image of that version
runs, delete its files (and the `v1*.sqlite3` files of earlier builds) by hand. A snapshot that is no
longer kept stops being served at once; its files and blobs are deleted afterwards, in small
steps after a build has published (at most 30 seconds per build) and in the daily cleanup. A run that reaches its time limit
keeps the steps it finished, and the next run does the rest.
