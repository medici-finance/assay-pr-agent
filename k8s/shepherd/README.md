# Run a shepherd with a private reviewer ledger

Use `k8s/shepherd` as the isolated installation's Kustomize path. It includes the [separate workloads and their prerequisites](../README.md), adds an internal TLS Service on port 8443 and leaves the worker at zero replicas. Build all containers from the same reviewed revision. Set the same image digest for the handoff sidecar as for the reviewer. The API requires neither a forge credential nor a model credential.

## Provision the handoff

Supply a non-secret `pr-agent-site-policy` ConfigMap as specified for the isolated installation. Set `REVIEW_PROJECTS`, `REVIEW_MAX_INPUT_TOKENS`, `SHEPHERD_MAX_INPUT_TOKENS` and `SHEPHERD_MAX_ATTEMPTS` explicitly for consistent upper bounds across all three processes. Only the worker needs `SHEPHERD_PROJECT`, its branch prefix, allowed repair paths and required check identities. Keep API keys, login material and tokens out of both ConfigMaps.

In the installation namespace provision these additional Secrets through your existing secret delivery system.

| Secret | Mounted by | Contents |
| --- | --- | --- |
| `pr-agent-handoff-server` | Handoff sidecar | `tls.key` and `tls.crt` for DNS SAN `pr-agent-handoff`, and `identities.json` mapping each canonical project key to the lowercase SHA-256 digest of its distinct worker bearer token |
| `pr-agent-handoff-client` | One project's worker | `ca.crt` for the handoff CA and `token` containing a cryptographically random secret for that project |
| `pr-agent-shepherd-branch` | One project's worker | Its separate scoped forge token, under key `token` |

Generate at least 32 random bytes per handoff identity, encode as hex and hash the encoded token without its trailing newline. Use private files throughout. For example, in a restricted temporary directory:

```sh
umask 077
openssl rand -hex 32 > token
python -c 'import hashlib,json,pathlib,sys; t=pathlib.Path("token").read_text().strip(); print(json.dumps({sys.argv[1]:hashlib.sha256(t.encode()).hexdigest()}))' github/github.com/example/service > identities.json
```

A second project requires its own worker identity, secret, journal PVC and project-scoped branch permissions. Keep the reviewer and handoff sidecar on the same private ledger claim. No other workload mounts it. Give the worker its journal claim only. The worker keeps the branch lease and journal locked to one active process per project. NetworkPolicy applies to pods, including the reviewer's sidecars. TLS and the per-project identity constrain the handoff endpoint inside that pod boundary.

## Cut over from the shared directory

1. Keep the new settings disabled and the new worker at zero replicas. In the old installation drain the active queue, including in-flight pushes. Inspect outstanding requests and receipts. Stop the old worker and poller, plus any writer against the ledger, before copying files. Ensure there are no new commands during the transition. Take a restorable snapshot of the old directory and ordinary reviewer state.
2. In an offline trusted shell with the stopped source mounted read-only run `python -m cursor_pr.shepherd_migrate /old/private /staging/new-export`. The destination must be new. This copies SQLite through its backup API, checks integrity and splits known worker journals by authenticated project key. It rejects unattributed journals and missing evidence for charged or in-flight work. Keep the printed project-to-directory mapping with the migration record. Proceed to activation only with zero active adoptions and zero adoptions with unconfirmed pushes. If either count is positive, reconcile the change on the stopped source and repeat the export to a new directory.
3. Install the contents of `new-export/reviewer/` at `/ledger/private/` on the reviewer PVC. Install only the matching `new-export/workers/<project digest>/` contents at `/worker/private/` on that project's PVC. A project without an existing journal starts with an empty private directory. Make the private directories mode 0700 and owned by UID 10001. Restore the ordinary reviewer state separately. Compare adoption IDs, statuses, attempts, tokens and open push receipts with the stopped source before starting either runtime. Preserve existing debits and never restart an adoption by replaying its command.
4. Start one reviewer with the API, verify its TLS name and readiness, then enable settings and scale the worker to one through the deployment owner. Use a private canary. Confirm exact-head review, one charged reservation across a retry and cancellation before the next admission. A stop racing an already admitted push requires reconciling the existing candidate.
5. To roll back before any new writes, stop the new installation and restore the consistent stopped snapshot. After a new charge, admission or forge write, keep the updated ledger and journals. Disable further work and reconcile the current candidate and counters before attempting a downgrade. Replaying an older snapshot at that point could renew an allowance or duplicate a push.

The handoff ledger bounds inconclusive reconciliation to three probes. With a read-only copy of the ledger, list candidates that need a maintainer to check the forge:

```sql
SELECT project, number, comment, candidate, disposition
FROM handoff_rechecks
WHERE disposition = 'needs-human';
```

The private worker journal also keeps the final observed tip, candidate and ancestry result in a `probe-*.pending` file. The worker can report that observation up to three times across restarts without reading the forge again. A `.reported` suffix records an acknowledged handoff. After three unacknowledged attempts the worker preserves the observation as `.needs-human`. The worker reports absence only after three successful negative forge reads. If any earlier probe left no recorded negative read (a failed forge read, an unreadable or unwritable journal, or a lost probe-reservation response), the last permitted probe writes its observation straight to `.needs-human` with `"inconclusive": true` and its `negative_reads` count, and the push stays unconfirmed. Renaming that file to `.pending` does not replay it: the worker refuses an inconclusive observation and returns it to `.needs-human`. If the forge read or the journal read fails on the last probe itself, the worker writes no file, and only the ledger query above shows the candidate. Compare it with the reviewer ledger and forge before intervening.

A terminal decision survives a lost worker response. The reviewer stores a pending receipt and the same worker claims its delivery. Inspect ambiguous or queued notices with:

```sql
SELECT project, number, comment, 'terminal' AS event, delivery
FROM handoff_receipts WHERE delivery <> 'delivered'
UNION ALL
SELECT project, number, comment, candidate AS event, delivery
FROM handoff_push_receipts WHERE delivery <> 'delivered'
UNION ALL
SELECT project, number, comment, kind || ':' || candidate AS event, delivery
FROM handoff_recovery_receipts JOIN pushes USING (project, number, comment, candidate)
WHERE delivery NOT IN ('delivered', 'superseded') AND NOT (kind = 'push-unknown' AND confirmed = 1);
```

The query leaves out an unknown-outcome notice once its push is confirmed. Its row can stay
`uncertain`, but the landed or absence receipt replaces it: do not post it by hand.

Recovery receipts (`push-unknown` and `push-absent`) have their own listing, so a worker from
before them never receives one. Either service can be upgraded first: a newer worker against an
older handoff delivers only the older receipts.

For an uncertain delivery, check the PR or MR for the original notice before manually posting it. A repair reservation or push admission whose response is lost can be retried once with the same operation ID and a fresh policy check. A process crash preserves uncertainty for reconciliation and keeps the original debit.

Pre-API active rows lack a trustworthy server deadline. The new service records a blocked outcome for them and preserves their historical spend. Resolve any old outstanding push against the forge before a human explicitly adopts the change again. If a worker loses its journal or holder ID, preserve the reviewer ledger and restore that project's journal backup before restarting it.

## Local Compose

Keep the normal setup wizard for the base review installation. For an opt-in handoff, add `-f compose.shepherd.yaml` after `-f compose.yaml`. Point `SHEPHERD_SITE` at an absolute directory with:

- `site.env` for the non-secret immutable project configuration and ceilings described above.
- `worker.env` for the worker's immutable branch scope, required checks and its private provider configuration.
- `settings/settings.json` for the shared settings document, initially `{"schema":1,"revision":1,"enabled":false}`. Mount the directory and replace a validated file atomically with an incremented revision.
- `server/{tls.crt,tls.key,identities.json}` with the Compose Service DNS SAN `handoff`.
- `worker/{handoff-ca.crt,handoff-token,forge-token}` for one worker. Set ownership and permissions so container UID 10001 can read the files.

Run `docker compose -f compose.yaml -f compose.shepherd.yaml config --quiet` to validate. Start the review stack first; add `--profile shepherd` when ready to start the worker. The handoff service has no published host port. The base setup and sync services retain the legacy local setup behavior and cannot mount the handoff ledger or worker journal.
