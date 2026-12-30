# code-intel (spike)

A prototype code-intelligence service for issue #235. It indexes one commit of a configured
repository with pinned [SCIP](https://github.com/sourcegraph/scip) indexers and answers
`definition`, `references` and `enclosing` questions from the stored index. Mid and max
reviews ask it when `REVIEW_CODE_INTEL_CONTEXT=1` (off by default, see
[the main README](../README.md#code-intelligence-in-reviews-off-by-default)); `compare.py` runs it locally
against the reviewer's own evidence, and [docs/code-intel-comparison.md](../docs/code-intel-comparison.md) has the results.

| Language | Indexer | Version |
|---|---|---|
| Python | scip-python (Pyright) | 0.6.8 |
| TypeScript, JavaScript | scip-typescript | 0.6.2 |
| Go | scip-go | 0.2.9 |
| Java | scip-java (javac plugin) | 0.14.1 |
| Rust | rust-analyzer `scip` | 2026-11-16 |

The service is one Go binary with no dependencies outside the standard library. It reads the
SCIP protobuf format directly (`scip.go`, the fields of scip.proto v0.10.0 the queries use).

## API

Every `/v1` request needs `Authorization: Bearer <token>`, a projected ServiceAccount token
issued for the audience `code-intel.assay.medici-finance.dev` (see Authentication). Repositories
are named as `repos.json` lists them; a caller never passes a path. `sha` is a full commit id.

| Request | Verb checked | Answer |
|---|---|---|
| `POST /v1/index {"repo","sha"[,"warm"]}` | `create` | 202 and `queued`, or the current status if it is queued, running or ready. A failed head is queued again. 429 when 64 requests wait and none of them is warm (a review-time request takes a warm one's place; a warm head being indexed is not waiting and is not counted). With `"warm": true` (asked ahead of a review, see Warming indexes) the request replaces the repository's older warm entry, waits behind every review-time request and makes way for one when the queue or the repository's share is full, holds at most half the queue, is refused (429) while less than a quarter of the index volume is free, and queues a failed head again only when its failure spent no attempt (the fetch service or the forge was unavailable), after the usual ten minutes. A review-time request for a head waiting warm moves it ahead, in its place; a warm run already started finishes first. |
| `GET /v1/index/{repo}/{sha}` | `get` | `{"state": "not_indexed" \| "queued" \| "running" \| "ready" \| "failed", "indexers": [...]}` with each indexer's time, size, documents and peak memory. |
| `POST /v1/definition {"repo","sha","path","line","column"}` or `{..., "symbol"}` | `get` | The symbol at the position and where it is defined. `external: true` only when the index declares the symbol external (scip-python does; the other pinned indexers declare none, so their dependency symbols answer `ok` with no results). A symbol the head has no trace of, asked for by name, is `not_found`. |
| `POST /v1/references` (same body, optional `limit`) | `get` | Every other occurrence, each with the definition enclosing it (the caller). |
| `POST /v1/enclosing {"repo","sha","path","line"[,"column"]}` | `get` | The innermost function, method or class around the position. |

Lines and columns are one-based. Columns are in the index's position encoding (UTF-16 code
units for scip-typescript, scip-python and scip-java, UTF-8 bytes for the others); for ASCII lines they agree.

Each query has a deadline (`CODE_INTEL_QUERY_TIMEOUT_MS`, 2 s) that includes loading the head's
indexes, and a result cap (`CODE_INTEL_MAX_RESULTS`, 100; a request may ask for fewer, and
`truncated` says when more exist). A query answers `status`:

- `ok`, with results;
- `not_indexed`: the head is not ready, its index could not be loaded (a failed load is
  retried after a minute), or no unit that indexed successfully covers this file;
- `timeout`: the deadline passed (authorization has its own 3 s budget before it). No partial result is returned. A load that outlives the
  request continues, so the next query usually finds the head loaded;
- `not_found`: no occurrence at that position, or no file of that path in the index;
- `no_enclosing_ranges`: `enclosing` on a file whose indexer recorded no enclosing ranges, so
  the service cannot tell a top-level line from one in a function.

When some of a head's units failed (one Go module timed out, say), every answer from that head
lists them in `incomplete`, so a references answer is never mistaken for the complete list.
Such an answer never says `external`: the definition may be in the unit that failed. A source file no
successful unit covers, or for which the indexer emitted nothing (outside `tsconfig.json`'s
`include`, another platform's build constraint, a skipped file), answers `not_indexed`. A failed head is queued again by a new request
after 10 minutes, at most three times in all (a run cut short by a shutdown does not count). A
ready head stays as it is, failed units and all.

The service never falls back to a name search.

## Authentication

`code-intel serve` checks each caller with the Kubernetes API, as an aggregated API server does:

1. **TokenReview** with `spec.audiences: [CODE_INTEL_AUDIENCE]`. The token must be valid for that
   audience. The pod's ordinary API token, issued for the API server's audience, is refused,
   and a code-intel token cannot be used against the API server.
2. **One caller.** The reviewed user must be the ServiceAccount named by
   `CODE_INTEL_CALLER_SERVICEACCOUNT`, in the service's own namespace (`pr-agent` in the shipped
   manifests). Every other subject answers 403 before any access review, so wildcard RBAC rights
   (cluster-admin, some controllers) do not make a caller under its own name. Whoever may get the
   account's token or run a pod as it still can (Known gaps, "Who may run as the reviewer").
   The setting takes an account's name only, and the service does not start without it: it logs
   `CODE_INTEL_CALLER_SERVICEACCOUNT is not set: ...` and exits.
3. **SubjectAccessReview** for that user: verb `get` or `create` on resource `indexes`
   of API group `code-intel.assay.medici-finance.dev`, in the service's namespace, with the
   repository as the resource name. No API server serves that group; RBAC grants it anyway: the
   `code-intel-client` Role does, bound to the reviewer's `pr-agent` ServiceAccount, for the
   repositories its `resourceNames` list. A repository added to `repos.json` answers 403 until it
   is listed there too.

Nothing in the default manifests keeps that account to the reviewer's pods.
`k8s/code-intel/opt-in/admission.yaml` does, when you opt in: admission policies that let only
the pods of the `pr-agent` Deployment run as it, and only a kubelet take its token for a pod,
with the exceptions under Known gaps ("Who may run as the reviewer").

The service's own ServiceAccount is bound to `system:auth-delegator` (create TokenReviews and
SubjectAccessReviews) and nothing else. Decisions are cached for 30 s (allow) and 5 s
(refusal), keyed by a hash of token, verb and repository, so a revoked token can work for up to
30 s. An unreachable API server refuses the request (503); outages are not cached. A TokenReview
that refuses with an error (an expired or wrong-audience token, or a failing authentication
backend) answers 401 and is not cached either.

Each request that misses the cache asks Kubernetes itself, within its own 3 s, and never waits
for another request's review. Requests that miss the same key at the same time each ask. If
one is allowed and another refused, because a permission changed while they ran, neither
answer stays cached, and requests for the key are answered by Kubernetes until a review
begins after the last differing answer and ends without another. An outage, or a refusal
with an error, is not an answer in this sense: it is not cached, and it leaves an allow from
a review beside it in place. The service keeps up to 1024 allows and, apart from them, up to
1024 refusals, and a full one drops only its oldest entry. Refused tokens therefore cannot
flush the allows, and a refusal is cached however many allows there are.

## The sandbox

Two pods. The `code-intel` pod has two containers sharing only the index volume: `api` holds
the ServiceAccount token, reads indexes and never sees a snapshot; `worker` runs the indexers
and holds no token or forge credential. The `code-intel-fetch` pod keeps code-intel's own clones
on their own volume (`code-intel-clones`), holds the optional forge credentials, and is the only
code-intel pod that reaches the internet. All run as UID 65532 with a read-only root filesystem,
no capabilities and the RuntimeDefault seccomp profile. None has model credentials, and none
mounts a volume of the reviewer's. See [k8s/code-intel](../k8s/code-intel) and the
[k8s/README.md section](../k8s/README.md#code-intel-service-spike).

### The fetch service (`fetch.go`, `fetchserve.go`)

code-intel does not read the reviewer's checkouts. Each repository in `repos.json` names an
`https` remote, and the fetch service (`code-intel fetch`) keeps a bare clone of it under
`/clones`, in a directory named by a hash of the repository's name and remote (no name can reach
another directory, and a name pointed at another remote gets a new clone). When the worker takes
a request, it asks the fetch service over HTTP (`POST /v1/snapshot`, port 8081) for that
repository, by name, and that commit. If the clone lacks it, the service fetches exactly that
commit, one commit deep (`git fetch --depth=1 -- <remote> +<sha>:refs/code-intel/last`, no tags,
no submodules). It then streams the commit's tree to the worker as a tar, made by the same code
as a local snapshot, and the worker unpacks it with the same checks as any snapshot (no links,
no absolute or climbing paths, the size and file limits). The forge must serve a commit by its
id: GitHub does for any commit reachable from a branch or a pull request head. A forge that
serves none by id (`unadvertised object`) fails every head alike, uncharged and retried.

- **Who may ask.** The service takes a repository name and a commit id, never a URL: it fetches
  only the remotes its own `repos.json` names. The request also carries the remote the worker
  read, and a service that read another (the ConfigMap changed and only one pod restarted)
  refuses it. The NetworkPolicy admits the `code-intel` pod only, and the service asks for the
  shared secret in `code-intel-fetch-auth`, which the `worker` container holds and the `api`
  container does not. The worker finds the service by the `CODE_INTEL_FETCH_SERVICE_HOST` and
  `_PORT` variables Kubernetes sets (its pod has no DNS), or `CODE_INTEL_FETCH_URL`.
- **Bounded.** One fetch per repository at a time and `CODE_INTEL_FETCH_TIMEOUT_SECONDS` (600)
  per fetch, and as long again to stream the snapshot; a transfer that stays under 1 byte/s for
  two minutes is dropped sooner. git and its helpers run in their own process group, killed at
  the deadline, and `index-pack` runs one thread. A fetch is refused, or killed, when it would
  leave less than 1 GiB free on the clones volume. When a fetch finds the volume inside that
  reserve, or leaves it there, other clones make room first. A name is no proof of ownership: each
  clone the service makes carries a `code-intel-clone` marker file, and its work in progress
  (clones being made or removed) lives in the volume's `.code-intel/` directory, which the service
  makes with a marker of its own; one it did not make is left alone, and no clone is made until
  it is removed. Nothing else on the volume is removed or swept; a clone made before the marker
  existed is removed only by its own repository's requests, never to make room for another's, and one left
  by a repository since dropped stays until removed by hand. What the previous version left at
  the volume's top when a pod stopped mid-way is removed once, at start: a directory named
  exactly as it named them (`.drop-<UnixNano in base 36>`, `.init-<decimal uint32>`), not a
  symbolic link, owned by the service's user. Anything else of those prefixes stays. The service
  logs what it leaves alone at start (one may be what keeps the volume in its reserve), and any
  `.code-intel-new-*` it began but did not finish making (it holds at most an empty marker file
  and is safe to remove). Before rolling back to a version without `.code-intel/`, remove
  `.code-intel/` by hand: that version never looks inside it, so a clone a stopped pod was
  removing there would stay. Marked clones of no repository
  `repos.json` still names (a repository dropped from it, or one whose remote changed) go, oldest
  first, until the volume is out of the reserve. If it is still inside, one request takes at
  most one clone in use: the least recently used idle, marked clone of another repository, or the
  requester's own clone of the other object format. The candidates are tried as listed, least
  recently used first, each judged by its use read again under its repository's lock, the
  requester's own clone too: one used since the listing goes back, and none is taken over a clone
  known to be older. A candidate whose repository is busy (below) is passed over and the next
  one is tried, which may have been used more recently than it: the room is taken now rather than
  left for a clone that cannot be. It takes none while another fetch is
  writing its pack or has yet to clear a failed one's (which may be all that holds the volume
  in the reserve; a fetch that begins or ends as a clone is taken is seen, and the free space
  is read again with the take), none whose
  repository's fetch runs or that a snapshot is being streamed from, and nothing once the
  volume's free space cannot be read, or once the request is gone (its caller hung up or its
  deadline passed); a request whose reclaim stopped so, with candidates not yet tried and the volume
  still in its reserve, keeps its own clone and ends with its context's error, uncharged (a
  fetch that worked keeps its answer; one whose reclaim had tried every candidate is a
  reclaim not enough, below). A request does not wait for another request's
  reclaim: if it cannot tell, or another fetch is writing its pack, it keeps its clone, and is
  answered as a full volume, uncharged (a fetch that worked keeps its answer). If the reclaim is not enough, or the fetch was killed for
  eating into the reserve (then every marked clone of no configured repository goes too, but no clone
  in use: a repository that does not fit beside the others needs a larger volume), that
  repository's own clone is removed whole (removing needs no free space; a clone a snapshot is
  still being streamed from waits for the next request) and the head is answered as a full
  volume, uncharged; the next request clones again. So the volume does not stay full: the cost, once it is near the reserve, is a repository cloned again from
  scratch. A peer that stops sending its request, or stops
  reading the snapshot, loses its connection after 30 s, and the service serves at most four
  requests at once. The locks and partial packs a killed fetch
  leaves are removed before the next fetch of that repository, and when the service starts
  (after an out-of-memory kill, say) in every clone that is its own: marked, or a configured
  repository's. The worker waits at most three times the
  timeout plus two minutes (set the same timeout in both pods), within its per-commit deadline
  (`CODE_INTEL_REQUEST_TIMEOUT_SECONDS`). The fetch stops when the worker hangs up. The worker
  indexes one head at a time, so a slow fetch holds up the queue for that long.
- **Fails closed.** A forge that says it has no such commit (`not our ref` and the like), a
  remote that does not send the commit, a tree the service cannot read (it says so after the
  last entry it sent), or a tree over the snapshot limits fails the head (`fetch: ...` in its
  status; queries answer `not_indexed`) and counts as one of its three attempts. A failure that
  is not the commit's does not: any other failed fetch (DNS, a connection, a forge error, a
  refused or expired token, the fetch deadline), the service unreachable, busy, restarted or cut
  off mid-stream, a repository it is not configured for or has another remote for, a wrong or
  missing shared secret, a missing forge credential, a full clones volume, or a check of the
  fetched commit or a listing of its tree that could not run. A head that keeps failing this way is retried every ten
  minutes for as long as the cause lasts: a fetch that never fits within its timeout is
  retried this way too, holding the worker for the whole timeout each time. A stream that ends early is caught by the entry count the service sends after the last entry. A
  commit whose fetch kills the fetch pod (out of memory) looks like a restart, so it is retried
  every ten minutes without spending attempts; give the pod more memory, or drop the repository.
  Every pack goes through `index-pack`, which moves it into place whole, so a killed fetch never
  leaves a commit without its tree. Nothing falls back to another copy of the repository.
- **Hardened git.** No system or global configuration, no prompt or credential helper, the
  remote's `https` scheme only (`protocol.allow=never`), no redirects (a renamed repository
  needs its new remote in `repos.json`), no hooks, no automatic gc. The remote is validated
  when `repos.json` loads: `https`, a host and a path, and no user, query or fragment. The
  commit id must be a full hex id, and `--` ends git's options before both. A 64-character id
  is fetched into a SHA-256 clone of its own.
- **Credentials.** A public repository needs none, and none is sent. A private one names, in
  `"token"`, a key of the optional `code-intel-fetch-credentials` Secret, which holds a read-only
  token and is mounted into the fetch pod only. The token is read on every fetch (a rotated one
  is used at once) and given to that one git process as an `Authorization` header scoped to the
  remote's URL, through its environment: never in an argument, the clone's configuration, a
  status or the log. The user name sent with it is `x-access-token` for github.com and `oauth2`
  for other hosts (GitLab). A private repository whose key is missing is not fetched.
- **Space.** Clones are never garbage-collected or repacked, so the volume grows with the
  commits fetched, and each fetch adds a pack, which slows object lookups once there are
  thousands. The last commit fetched is kept as a ref, so the next fetch receives only the
  objects that commit lacks. Each commit fetched also stays in the clone's `shallow` list, which
  every later fetch sends to the forge. A clone left by a changed remote, or by a repository
  dropped from `repos.json`, stays until the volume reaches its reserve (above) if it carries
  the service's marker; one made before this version has none and stays until removed by hand.
  Deleting a clone's directory, or the volume, resets it: the next request clones again.
- **Large repositories.** The first fetch of a repository brings its whole tree. One of several
  GB may need a longer `CODE_INTEL_FETCH_TIMEOUT_SECONDS` and more memory for the fetch pod
  than the shipped 600 s and 1Gi; a killed first fetch starts again from nothing. Keep the
  per-commit deadline (`CODE_INTEL_REQUEST_TIMEOUT_SECONDS`) above three fetch timeouts plus two
  minutes, the longest the worker waits for a snapshot, plus the indexing itself: the wait counts
  against the same deadline, and a commit deadline that ends first spends one of the head's
  attempts. A fetch that cannot finish within its timeout is not
  the commit's fault, so it is retried every ten minutes without end, holding the worker for
  the timeout each time.

For each request the worker:

1. Has the fetch service read the commit's tree from code-intel's own clone (`git ls-tree`, then the blobs with
   `git cat-file --batch`) and writes it into its scratch volume. Not `git archive`: that
   applies the commit's own `.gitattributes`, so `export-ignore` could hide files from the
   index. Only regular files and directories are written: symbolic links are left out, so no
   indexer can be pointed outside the snapshot, and so are names holding a control character.
   Limits: 100,000 files (the listing stops there), 2 GiB, 32 MiB per file (larger files are
   skipped unread, and then answer `not_indexed`). A partial clone is refused:
   the pinned git 2.39 cannot be told not to fetch missing objects. The id must name a commit
   (not a tree or tag), and a checkout that borrows objects from other repositories
   (`objects/info/alternates`) is refused, since a commit found there may be another
   repository's.
2. Detects the units to index: Python (`.py`, `.pyi`), TypeScript/JavaScript and Java once per repository;
   each Go module (`go.mod`); each outermost Cargo workspace or crate. `vendor/` and
   `third_party/` hold dependencies, not units.
3. Runs one indexer at a time as a child process in its own process group, with an environment
   built from nothing (no variable is inherited), a deadline per run
   (`CODE_INTEL_INDEX_TIMEOUT_SECONDS`, 900) and per commit (`CODE_INTEL_REQUEST_TIMEOUT_SECONDS`,
   3600). At the deadline the whole group is killed. Memory is capped by the worker container's
   limit (4 GiB), with Node and the JVM given half of it (`CODE_INTEL_MEMORY_MB`, 2048).
   rust-analyzer and scip-go have no heap flag: one that outgrows the limit gets the container
   killed, and on restart the worker marks that head failed instead of running it again. It
   also removes job directories a killed worker left in scratch. Each Go module may hold
   160 MiB and 4 million occurrences of index, and the head's other units share one such
   budget; past it, units are refused one by one. A head's indexes are at most 512 MiB together
   (old heads are never deleted: see Known gaps).
   The api container never loads more than one budget at once (see Large heads). Indexer
   output goes to the
   worker's log only: a status shows callers the exit status, never the indexer's messages.
4. Checks each index decodes and has documents, then publishes it under
   `indexes/<repo>/<sha>/<toolset>/`, where the toolset id hashes every indexer's name and
   version, plus the runtimes they run on (Go toolchain, JDK, Node, Cargo) and a revision of the
   worker's indexing rules: an index is stored by (repository, commit, indexer versions). Queue
   entries an image with another toolset left are moved to this toolset's queue, unless this
   toolset already has that head.

### Eviction

Between requests, at most once an hour (so under steady load too), the worker removes old
heads from the index volume.
A head unused for `CODE_INTEL_EVICT_AFTER_DAYS` (14) is removed. Then, while the heads the worker
can judge hold more than `CODE_INTEL_MAX_INDEX_GIB` (16, of the 20Gi volume), the least recently
used heads are removed. Setting either to 0 turns that rule off. The budget is checked once an
hour, not before each request, so a burst of indexing can take the volume past it until the next
pass. Heads of a repository no longer configured are not counted: remove them by hand. If the refs
(or recorded tip) of a repository with heads of the current toolset cannot be read, the size
rule waits for the next pass and the worker logs why. A head's last use is its latest index or
status write, or the last time the api container served a query from it or answered
an index request for it. The api marks a head each time, at most once a minute. The worker makes
each mark group-writable, and an api that does not own a mark sets it to the current time, which
needs only write permission: the two containers may run as different users that share the
volume's group (`fsGroup`). A mark made before marks were group-writable is widened only by the
pass that reads it, so run the worker for one pass before moving the containers to different users.
If you split them in the same rollout instead, a head the api used but could not mark may be
removed on that first pass: it answers `not_indexed` until it is indexed again.

Eviction fails closed. These heads are always kept:

- a head that is queued (for a review or warm) or running, or that a queue entry names;
- a failed head: its status holds the attempt count that stops a commit which kills the worker
  from being run again;
- the tip of any ref in its repository's checkout: the default branch, and the pull request
  heads the checkout has fetched. If the refs cannot be read, or the checkout has none, every
  head of that repository is kept. This holds for heads of the current toolset only: a copy an
  older toolset built is never served again, so it goes by the other rules. A repository
  fetched from its `"remote"` (every one `repos.json` lists) has no checkout here: its tip is the head its latest warm request named
  (warm requests name the synced default-branch head), recorded under `tips/` on the index
  volume once that head is indexed: until then, and if it never is, the old tip stays kept.
  Only the worker writes it. Each warm request is numbered when it is admitted, the number rides
  on the head's queue entry (a review that moves the entry ahead keeps it), and a tip is replaced
  only by one with a higher number, so runs that end out of order cannot move it back. A warm
  request for a head that is already indexed, queued or running (for a review or an older warm
  request) is noted under `tip-intents/` with its own number instead, for the worker to record
  once the head is indexed; the api never rewrites a queue entry to carry a tip. A note stays
  until a tip with its number or a higher one is recorded, so a newer head that is never indexed
  does not cost an older indexed one its tip. A note waits while its head is queued or running,
  or while its head's status cannot be read (until a week after it was written, then dropped and
  logged). One older than a day is dropped once its head is neither, including an indexed head
  whose tip still cannot be written (a full store volume, say); a note that cannot be parsed is
  dropped at once. Pending notes are bounded like the queue (`MaxQueue`), every note on disk
  counted as it is: one for a head that failed or has no state holds its place until the worker
  drops it (it may become the tip again if the head is queued once more), and so does one a newer
  tip has passed until the worker's next pass. At the bound a note for a head with none is
  refused: a warm request for a head that is not the recorded tip, whose note is what would make
  it the tip, is answered 429, as a full queue refuses an entry, while one for the recorded
  tip's head, which asks for nothing new, is answered 200 with its status and no note written. A
  head with a note gets its newer one in that place. No note is removed to make room.
  Before the first, no head is kept for this; a tip record that cannot be read keeps every head
  of the repository;
- a head used in the last hour. A query or an index request marks its head before it reads the
  head's status. The worker checks that mark just before it renames a head away, and again just
  after, putting the head back if the mark arrived in between, or if it cannot tell. So an index
  request never answers `ready` for a head that is then removed. A request that reads the status
  in that moment may find the head missing even though it is put back: a query then answers
  `not_indexed`, and an index request queues it, which the worker skips once it sees the head
  ready. A load already under way when a head is removed answers `not_indexed`;
- a head whose status cannot be read, or whose repository is no longer configured;
- a head without a use mark. The worker makes the mark when it writes a ready status, so the api
  only has to change its time. A head that has none is kept, and is given one dated at that pass,
  so a head from before marks existed gets the full 14 days before it can be removed.

A pull request head fetched by id is on no ref, so it is kept only while it is used. Asking for
it again (`POST /v1/index`) keeps it. Each head is checked again just before it is removed, then
renamed out of the index tree in one step and deleted. A query that races the removal answers
`not_indexed`, never a wrong result. A removed head answers `not_indexed` from then on, even if
the api still holds it in memory, until a new index request indexes it again. When protected
heads alone exceed the budget, nothing more is removed and the worker logs it, as it logs a head
it failed to remove, a directory it cannot list and a use mark it cannot make. A directory it
cannot list also makes the size rule wait, since the bytes under it cannot be counted. What a deletion
leaves behind stays in the trash until a later pass deletes it. No removal can give those bytes
back, so the size rule never takes a head for them: it weighs the live heads alone against the
budget, and a small remnant does not stop it. A deletion that fails stops the size rule for the
rest of that pass, and while the trash earlier passes left holds more than 1% of the budget, more
than 16 entries, or anything that cannot be listed or measured, the rule waits. Deletions that keep
failing therefore take at most one head a pass out of service through the size rule, and at most
about 16 before the rule waits, fewer when what they leave holds 1% of the budget. When the trash
takes the volume over the budget, the worker logs that. Whenever the tree is over budget, because
of trash, protected heads, or unreadable refs or a directory the size rule waits for, the worker
logs it and why, and says when the figure is an estimate because some bytes could not be counted.
When what it could count fits but some could not be counted, it logs that it cannot tell. Ref tips
are found by peeling every ref through any chain of tags. A tag of a tree or a blob names no head
and is skipped. A ref whose object is missing, a detached HEAD that cannot be read, and any warning
Git prints while listing or peeling the refs (it skips a ref it cannot read), count as unreadable
refs. That includes a harmless one: a dangling `origin/HEAD` left after the upstream default branch
was renamed. Run `git remote set-head origin --auto` in that checkout to clear it.

A head is first renamed as pending to the top of the index tree, under a name that says where it
came from, and marked for deletion only after its last check. Nothing is written and no directory
is made for it, so a full volume can still be evicted. If the worker stops in between, the next pass puts
the pending head back where it came from, whether or not its status can still be read, and
finishes only the deletions that were confirmed. This recovery runs even while both rules are off.
A pending head whose place now holds a ready head of the same commit is removed; one whose place
holds anything else is kept and reported, and as trash past its share of the budget it holds the
size rule until an operator removes it. A pass only ever moves a directory, so a link or a file
under a pending name is never put back: it stays in the trash and is reported, and it never makes
the size rule wait (a file's bytes still show when the worker logs the tree over budget). The trash
directory an earlier version used is drained the same way, except
that an entry there whose `head` is a link or a file is kept with whatever sits beside it: those
files, and a file at `head` itself, count as trash, and past the trash's share of the budget they
hold the size rule until an operator removes the entry. An earlier version never reads the
`indexes/evicting-*` names, so after a rollback, what a stopped pass left there is neither put
back nor deleted: it takes room, unserved, until this version runs again.

Files whose names hold a control character are left out of the snapshot (a newline could
split a name into extra javac arguments in the `@argfile`).

### Known gaps

- **Indexers are the trust boundary.** Indexer processes run in the worker container, which can
  write the index volume and ask the fetch service, with the secret the worker holds, for any
  commit of a configured repository. The pod reaches nothing but the API server and the fetch
  service, so what it reads cannot leave the cluster that way. Nothing here runs
  repository code, but a bug in Pyright, TypeScript, javac, `go list` or rust-analyzer that a
  crafted repository could exploit would reach other repositories' code and indexes. A
  repository's own configuration (a tsconfig `include`, a Pyright `extraPaths`, a go.mod
  `replace`) can already point an indexer at another checkout; the API drops documents outside
  the repository, but the indexer has read them, and an in-repository occurrence of a symbol
  defined there still answers with its SCIP symbol string (names and paths, not code). Before production: run each index job in its
  own pod (a Job with only that checkout, no index volume, its output copied back), or at least
  in a user namespace.
- **Plain HTTP, an accepted limit.** Both links run over plain HTTP inside the namespace, behind
  NetworkPolicy: the reviewer to the API, and the worker to the fetch service. The reviewer's
  tokens are short-lived and valid only for this audience. The worker's shared secret is
  long-lived, and the fetch service sends repository contents back. Whoever can watch that traffic
  (a process on either node) or run a pod labelled `code-intel-fetch` in the namespace could learn
  the secret, or answer in the fetch service's place with another tree. TLS for both links is
  tracked in #244.
  Admission policies do not change this: a pod that took the `code-intel` Service's labels
  would be sent the reviewer's requests, token included.
- **Who may run as the reviewer.** By default nothing keeps the `pr-agent` ServiceAccount to the
  reviewer: whoever may create a pod or a token in the namespace can call the service as it.
  `k8s/code-intel/opt-in/admission.yaml` narrows that with admission policies. It is opt-in
  because the policies name the usernames the cluster's controllers act under, and refuse the
  reviewer's own rollout where those differ (`k8s/README.md`, "Pinning the account"). With it
  applied, whoever may change the `pr-agent` Deployment, its ReplicaSets or its pods, or exec into
  or debug its pods, can still use the reviewer's token, and pods, ReplicaSets and tokens from
  before it was applied are not looked at again. So can whoever may impersonate a kubelet or the
  controllers the policies name, have a token written into a service-account-token Secret (which
  code-intel refuses unless the API server's `--api-audiences` lists its audience), or create a
  pod with the Service's labels (plain HTTP, above).
- **One pod.** A runaway indexer that fills the 8Gi scratch volume gets the whole pod evicted,
  the api container with it. A head is indexed at most three times; a commit that keeps
  killing the worker then stays failed. Each configured repository may hold its share of the
  index queue (all of it when only one is configured), and the worker alternates between
  repositories that have requests waiting. Beyond 64 Go modules, or 64 Cargo workspaces, the
  rest are recorded as one failed unit per language.
- **Shared object stores.** A checkout with `objects/info/alternates` is refused, but the
  commit need not be on a ref (code-intel's clones keep none). A clone fetches from its one
  configured remote only, but a forge that serves another repository's commits through it (a
  fork network on GitHub shares objects) can be asked for such a commit under this repository's
  name.
- **A stray `.js` file** anywhere outside the skipped directories adds a whole-repository
  TypeScript unit (`--infer-tsconfig`), which can spend its 900 s limit on minified bundles.
- **Memory under churn.** An evicted head stays in memory while a query that already holds it
  finishes (up to the 2 s deadline), on top of the heads kept and one load.
- **References to the standard library** in a head loaded module by module search only the
  module asked about: the others are listed in `incomplete` (see Large heads).
- **A cold search across many modules** loads them one at a time and queues only the load in
  progress: when they take longer than the 2 s deadline together, the first queries answer
  `timeout`, each leaving one more module loaded, before one answers.
- **Rust.** Only the outermost Cargo.toml of a tree is indexed, so crates below a root crate that
  are not workspace members (`fuzz/`, `benches/`) are not.

The NetworkPolicy allows the `code-intel` pod egress to the API server's address (for the
reviews) and the fetch service only, and ingress only from the reviewer's pods. The fetch pod
alone has DNS and HTTPS to public addresses, for the forge. The image has no Python interpreter, no package manager
for any language, no `rustc`, and no Gradle or Maven.

### What runs, per language

| Language | What executes | What is prevented | Precision cost |
|---|---|---|---|
| Python | Node running Pyright. | `--environment` names an empty package list and `--project-version` is given, so scip-python runs neither `pip` nor `git`. No Python interpreter exists for Pyright to run (it would otherwise run one, in the repository's directory, to find search paths). | Third-party imports resolve to a declared external symbol, with no location. |
| TypeScript/JS | Node running the TypeScript compiler API. | No package manager; `node_modules` is not installed. TypeScript does not load tsconfig language-service plugins when compiling. | Types from dependencies are missing; calls through them may not resolve. |
| Go | `go list` (through `go/packages`) and the type checker. | `GOTOOLCHAIN=local`, `GOPROXY=off`, `GOFLAGS=-mod=vendor` when the module has `vendor/modules.txt` (else `-mod=mod`), `GOWORK=off`, `GOENV=off`, `CGO_ENABLED=0` (no cgo, so no `pkg-config` or C compiler), an empty module cache. | Dependencies resolve from a checked-in `vendor/` tree; without one their symbols are unresolved. The repository's own packages are indexed. |
| Java | `javac` with `-proc:none` (no annotation processor runs) and the pinned scip javac plugin, over the source files alone; then `scip-java aggregate`. Code is compiled, never run. javac's exit 1 (compile errors, expected without dependency jars) is tolerated; any other exit fails the unit. | No build tool is run or read (no Gradle or Maven: both execute repository code). No dependency jars. | Members of unresolved dependency types are not indexed; Lombok and other annotation-processor output is absent. |
| Rust | `rust-analyzer scip` and `cargo metadata`/`cargo locate-project` (manifest reading only). | Build scripts and proc macros disabled; `CARGO_NET_OFFLINE`; an empty `CARGO_HOME`; `.cargo/config*`, `rust-toolchain*`, `rust-analyzer.toml` and `rust-project.json` files are removed from the snapshot first (they can name a `rustc` wrapper, a toolchain to install, build-script commands, or a sysroot whose `rustc` would run). No `rustc` is shipped, so `cargo metadata` falls back to `--no-deps`. | No dependency crates or standard library. Items generated by proc macros (`#[derive(Serialize)]` impls, `#[tokio::main]` bodies) and by `build.rs` (`include!(concat!(env!("OUT_DIR"), ...))`) are missing. |

`ci/smoke-code-intel.sh` checks this in the built image: a repository with one module per
language, indexed with no network in the hardened runtime, must resolve a call site per
language, and a Cargo build script and `.cargo/config.toml` rustc wrapper that would leave a
marker must not run.

## Upgrading from the reviewer's repos volume

Earlier manifests mounted the reviewer's `pr-agent-repos` volume read-only into the worker and
tied the pod to the reviewer's node. A storage driver that allows one mount per volume refuses
that second mount, and the pod never starts. Now the fetch service keeps code-intel's own clones,
and no code-intel pod mounts a volume of the reviewer's. The steps are in
[k8s/README.md](../k8s/README.md#code-intel-service-spike): replace each `"checkout"` in
`repos.json` with the repository's `"remote"`, create the `code-intel-fetch-auth` Secret, and
apply `k8s/code-intel` again. Indexes are kept: an index is stored by commit, not by where the
commit was read. Until a warm request's head is indexed, though, no default-branch head is a
tip, so with eviction on, the default-branch index lasts only by age and use; trigger a sync
after upgrading to record one. The first request for each repository clones it; later ones fetch only the
commit asked for.

## Warming indexes

Two triggers keep default-branch heads indexed before `/review`. Both send `"warm": true`, and a
warm request waits for every review that is already asking:

- it waits behind every review-time request, and makes way for one (its entry is dropped) when
  the queue or the repository's share is full; warm entries hold at most half the queue;
- it replaces the repository's older warm entry, whose head the new one supersedes, once the new
  entry is written;
- a review asking for a head waiting warm moves it ahead, in its place;
- a warm run, once started, is never stopped for a review. A review that arrives meanwhile, for
  that head or another, waits until the run finishes, as it would behind any running head. This
  is the accepted cost of warming: a review may wait up to one warm indexing run (at most the
  worker's time limit for one head, an hour by default). The running head keeps its queue entry
  until the run ends, as any head does: a newer warm head does not supersede it, and a review
  does not take its place, but it is no longer counted against the queue, the repository's share
  or the warm half. Stopping and re-queuing a warm run instead raced with the
  API, which runs in another container without a shared lock;
- it queues a failed head again only when that failure spent no attempt (the fetch service or
  the forge was unavailable) and ten minutes have passed, so it spends none of a head's three
  attempts on a commit that failed on its own account;
- it is refused while less than a quarter of the index volume is free (or the free space cannot
  be read), and the worker drops a warm head instead of running it when the volume has filled
  since. No warm head starts with less than a quarter free; one run may then write up to one
  head's indexes (160 MiB) past that. Old heads are still never deleted (see Known gaps).

Warming loads nothing into the api container: heads are loaded by queries only, within the same
bounds. Both triggers are off unless configured, and both fail closed: a refused, failed or
unreachable request is logged and dropped, never retried on the spot.

- **On push**: the sync container (with `k8s/code-intel/reviewer-client.yaml` applied) asks for
  each managed project's head after it syncs it, from a thread of its own with 5 seconds for each
  phase of a request, so a slow or absent service never holds the sync loop. A head the service
  accepted is not asked for again; one it refused, or that could not be asked, is asked for again
  on the next sync. At most 16 heads wait to be asked for; more are dropped until the next sync.
- **Nightly**: the `code-intel-warm` CronJob (`k8s/code-intel/warm.yaml`, applied on its own,
  not by the Kustomization; after the repository-index CronJob) runs `cursor-review-code-intel-warm`, which asks once for each managed
  project's synced head. It catches what the sync missed: a full warm queue, a restart, a new
  indexer image (whose toolset has no index for the head yet). Its pod runs as the `pr-agent`
  ServiceAccount, the one caller the service accepts; with the opt-in admission policies applied
  (`k8s/code-intel/opt-in/admission.yaml`) that pod is refused, so use one or the other.

Both read `REVIEW_CODE_INTEL_URL` (the service's base URL; a malformed one turns warming off) and `REVIEW_CODE_INTEL_TOKEN` (the path
of a projected token for the service's audience). A repository is named as `repos.json` lists it,
the host and path of its URL (`github.com/o/r`), so list each managed project under that name.

Pull request heads are not warmed: the triggers ask only for synced default-branch heads. A
review-time request for a pull request head is fetched by its id into code-intel's own clone.
The nightly CronJob still reads the reviewer's state and repos volumes to find the synced heads,
so under a storage driver that allows one mount per volume it cannot start; the sync trigger
needs no volume. The reviewer is meant to query with
a short deadline and treat `not_indexed` and `timeout` as "no evidence".

Manual trigger, from a workstation with access to the namespace:

```sh
TOKEN=$(kubectl -n pr-agent create token pr-agent --audience code-intel.assay.medici-finance.dev --duration 10m)
kubectl -n pr-agent port-forward svc/code-intel 8080:8080 &
curl -sS -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"repo":"github.com/medici-finance/assay-pr-agent","sha":"<full sha>"}' http://127.0.0.1:8080/v1/index
```

`kubectl port-forward` reaches the pod from the node's side, so the ingress rule does not stop
it; the token check still applies. With the opt-in admission policies applied
(`k8s/code-intel/opt-in/admission.yaml`), `kubectl create token pr-agent` is refused: read the
token mounted in the reviewer's pod into the variable instead, again before each use: the
kubelet replaces it before it expires, it is good for at most an hour and no longer than that pod
(`TOKEN=$(kubectl -n pr-agent exec deploy/pr-agent -c reviewer -- cat /var/run/code-intel/token)`).

## Large heads and memory

A head whose indexes together are over 160 MiB or 4 million occurrences is loaded module by
module: each Go module on its own, and the head's other units (Python, TypeScript, Java, Rust)
together. A head under that is loaded whole, as before. With a head loaded module by module:

- a query by position loads the module that holds the file (the deepest `go.mod` above it);
- `definition` of a symbol another module defines loads that module too: scip-go names the
  repository's own modules with the commit as their version, so a symbol reads the same in
  every module. When the two would not fit half the cache together (the same rule as a
  `references` search, below), or half of `CODE_INTEL_MAX_LOADED` is under 2 and the defining
  module is not loaded already, the asking module answers and the defining one is listed in
  `incomplete`: loading it would evict the asking module, and
  every retry would load both again;
- `references` searches the defining module and every module whose `go.mod` requires it, and
  merges their answers in path order. The worker records each module's path and the modules
  its `go.mod` requires or replaces in the head's status (at most 64 per module, each at most
  512 bytes; past that, for a require that does not decode, or when the `go.mod` cannot be
  read, a module is taken to require anything; a `go.mod` whose `go` directive is missing or before 1.17, which need not list
  every module it imports from, is taken to require what it lists and any dependency
  (recorded beside the modules it names, which stay named; a module of the head it must
  still name with a `replace`; a head indexed before this was recorded searches a module
  whose path is unknown whatever it lists, as it did then); a module path over 512 bytes, one that does not
  decode, or one two modules declare, is treated as unknown, so the module may define
  anything). A module taken to require anything is searched too, and so is one whose path is
  unknown when the symbol is of the head's own modules (scip-go gives them the commit as their
  version) and no module has the symbol's module path, or when it records no requires (a head
  indexed before an unreadable `go.mod` was recorded as requiring anything records it so). All
  of these are listed in the status's order: metadata decides which modules are searched, never
  in what order (a `references` search takes those already loaded early, below). References to a dependency no `go.mod` names
  (one that only such modules may require) search the asking module and those, and list the other
  modules in `incomplete`. References to the standard library search the asking module only,
  and list the others: any module may use it, so it would load them all (a module of the head
  that declares its path names its own symbols with the commit, and those are searched as any
  other module's);
- `definition` of a symbol of the head's own modules (scip-go gives them the commit as their
  version) whose module is no module's path, and which the asking module does not define,
  searches the modules whose path is unknown, as many as fit (the same rule as a
  `references` search), and lists the rest in `incomplete`. When one or more of those use the
  symbol and none defines it, the answer is `ok` with no results, as when the asking module
  uses a symbol it neither defines nor declares. A dependency's or the standard
  library's definition is answered by the asking module (or, asked by name, as below); a
  module whose path is unknown is not loaded to look for its definition, but listed (unless,
  asked by name when the asking module does not know the symbol, its `go.mod` names the
  symbol's module: it is then searched, as below);
- a search fits half the cache by its modules' estimated heap and by its entries
  (`CODE_INTEL_MAX_LOADED`), leaving the rest to the head's other queries (a module loaded
  before counts at its measured estimate, one never loaded at 1.5 times its index size, so the
  first search that loads it may overshoot once). A module not loaded when its turn comes is
  loaded only if it still fits; one that does not is skipped and listed in `incomplete`, and
  the search goes on with the next, so a module too large to load never keeps a later one that
  fits from being searched (the budget is still spent in turn). A `references` search takes
  the asking module, then the defining one (weighed beside the asking module alone), then
  every module already loaded (using them loads nothing; their heap counts toward what a load
  must fit beside), then the others in the status's order. So the cache can decide which of two
  modules that do not both fit is searched. Before its first load, a search makes the modules it
  may use that are loaded, and then the asking module, the most recently used, so its loads
  evict other entries first, and the asking module last of those (a
  load is weighed against the heap counted so far, so beside large loaded modules still to
  come it can evict one, which is loaded again at its turn only if it fits);
- a query by symbol starts from the module that defines it, or else the first one that may
  require it (it names it, is taken to require anything, or its path is unknown), or else (the
  standard library, or a dependency no `go.mod` names) the first module, as before modules
  metadata was recorded: that metadata only adds modules to search after the starting one,
  and never moves the start. `references` searches the others that may refer to it too. A
  `definition` by name then searches the modules whose `go.mod` names the symbol's module,
  within the same budget, in the status's order whatever the cache holds. For a dependency's
  symbol it does so only when neither the starting module nor a module searched for its
  definition knows the symbol, and stops at the first that knows it, which answers. For a
  symbol of the head's own modules it does so unless one searched defines it, goes on past any
  that only uses it (the starting module included), and stops only at one that defines it; if
  none does, the first that uses it answers (`ok` with no results);
- `incomplete` is worked out in one place, the same for every query: the modules metadata
  cannot rule out for it, less those it searched. For `references`, those are the search set
  above (and, when no `go.mod` names the symbol's module, every module). For a `definition`,
  those that may define the symbol: none when the asking module defines it or is its module;
  the symbol's module when one has its path; else the modules whose path is unknown and,
  asked by name, every module that may refer to it (one may define even a dependency's
  symbol, through a local replace; for a dependency no `go.mod` names, every module, but for
  a symbol of the head's own modules only one that names its module, or may be it, can define
  it: modules are indexed with `GOWORK=off` and `GOPROXY=off`, so a `go.work` alone resolves no
  import of another module of the head). One rule narrows that: when the asking module knows a
  dependency's symbol it answers, as before, and only modules whose path is unknown are left.

On medici-finance/assay (30 Go modules, 236 MB of index), every one of 19,172 cross-module
references falls inside that search set, and 80 sampled `definition` and `references`
answers were the same as from the whole head loaded at once. A cold query that loaded two
modules took 0.6 s; warm queries under 1 ms.

The api container keeps loaded heads (or modules) by their estimated heap, least recently used
first out, up to `CODE_INTEL_MAX_RESIDENT_MB` (1024) and `CODE_INTEL_MAX_LOADED` (128, above the 64 Go modules a head may have) entries,
and logs each load with its size. Measured with `code-intel query` (its first line reports the
estimate, `resident_bytes`, and the measured `live_heap_bytes`):

| Index | File | Kept after loading | Peak while loading | Load time |
|---|---|---|---|---|
| assay `tools/desk` (3,096 Go files) | 147 MB | 185 MiB (estimate 181 MiB) | 428 MiB | 0.6 s |
| assay `statusgen` | 55 MB | 69 MiB (estimate 74 MiB) | 167 MiB | 0.2 s |
| assay `deskd` | 11 MB | 12 MiB | | 0.03 s |

A loaded head keeps about 1.3 times its index and a load peaks at about 3 times it. So 1024 MiB
of kept heads, one load at the 160 MiB limit (about 500 MiB) and the evicted heads that
running queries still hold (up to the 2 s deadline) fit under the api container's
`GOMEMLIMIT` (2400MiB of its 3Gi limit).
`TestResidentTracksTheLiveHeap` keeps the estimate within 15% below and 30% above the measured
heap.

## Build and test

```sh
cd code-intel && GOPROXY=off go test ./...          # unit tests, stub indexers
docker build -f code-intel/Dockerfile -t code-intel code-intel
ci/smoke-code-intel.sh code-intel                   # the real indexers, no network
```

The image is about 1.1 GB (a JDK, a Go toolchain and Node). It builds for linux/amd64 and
linux/arm64. `.github/workflows/code-intel-container.yml` builds and smoke-tests it on both
platforms for a pull request that touches it, and publishes it to
`ghcr.io/medici-finance/assay-pr-agent-code-intel` through `ci/publish-image.sh` on every push
to `main` (`sha-<commit>`, `main`, `latest`) and every tag, for the platforms the
`IMAGE_PLATFORMS` repository variable lists (linux/amd64 when unset), after the smoke test
passes on each. A tag is published under its own name, except a reserved or
registry-incompatible one (`main`, `latest`, `sha-…`, `git-ref-…`, or a name outside the
registry tag grammar), which becomes `git-ref-<hash>`. The publish log prints each name it
pushed with its digest (`<name>: digest: sha256:…`); pin that digest. See the repository
README's Container CI section.

**Changing the pinned image.** An image built from #274 or later needs
`CODE_INTEL_CALLER_SERVICEACCOUNT` on the `api` container (see Authentication) and exits at
start without it. Take the manifests of `k8s/code-intel/` from the same commit as the image, or
add the variable to your own Deployment before you change the digest. Applying the directory
also limits the `code-intel-client` Role to the repositories its `resourceNames` list: list yours
there first, or they answer 403. An install from before the separate fetch pod also needs the
steps under "Upgrading from the reviewer's repos volume" above. `k8s/README.md` has the steps and
what the failure looks like.

## Local comparison

```sh
go build -o /tmp/code-intel ./code-intel
# CODE_INTEL_TOOLSET and the CODE_INTEL_* indexer paths must name locally installed indexers.
uv run --frozen --python 3.12 python code-intel/compare.py --repo NAME --checkout CLONE \
    --code-intel /tmp/code-intel --data DIR --scratch DIR --cache-dir DIR --out rows.jsonl MERGE...
```
