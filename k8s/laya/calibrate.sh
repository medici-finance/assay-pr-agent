#!/bin/sh
# Calibrate laya-service on the reviewer's own findings (laya-service/README.md, "Calibration").
# Run each action on its own, from a directory of your own:
#
#   k8s/laya/calibrate.sh start     export the examples, copy them to the job's volume, start a fit
#   k8s/laya/calibrate.sh fetch     after that fit completed: copy its result to ./calibration.json
#   k8s/laya/calibrate.sh install   put ./calibration.json in the laya-calibration ConfigMap, restart laya
#   k8s/laya/calibrate.sh prune     list the result directories on the volume whose Job is gone
#   k8s/laya/calibrate.sh prune --yes   and remove them
#
# The fit is the Job laya-calibrate-now: one name, so Kubernetes refuses a second while it
# exists, and that refusal is the lock between operators. The Job writes its result under a
# directory named by its own UID, so fetch reads exactly the result of the Job it names.
#
# Each action stops at its first failed step and changes nothing after it. Files are read from
# and written to the current directory, mode 0600:
#   examples.jsonl         the exported findings (start)
#   calibration-job        "<namespace> <uid>" of the Job start created
#   calibration.json       that Job's result (fetch)
#   calibration.json.job   "<namespace> <uid>" it was fetched from; install refuses any other
# LAYA_NAMESPACE overrides the namespace.
set -eu

NS=${LAYA_NAMESPACE:-pr-agent}
JOB=laya-calibrate-now
# CDPATH off, so a relative path cannot resolve elsewhere or print the directory into HERE.
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
# The helper pod that mounts the job's volume is this invocation's own; the cleanup deletes
# only it.
HELPER="laya-calibration-files-$(date +%s)-$$"
TMP=""
RENDERED=""
HELPER_STARTED=""
HELD=""  # the UID of a Job this start created suspended and has not released yet
RELEASING=""  # the UID of the Job being unsuspended, while the patch is in flight
BODY=""
RECORD=""  # the temporary record, until it is renamed into place
HINT="kubectl -n $NS delete job $JOB"

k() { kubectl -n "$NS" "$@"; }

# delete_job UID: delete laya-calibrate-now only if it is still the object with that UID.
delete_job() {
	BODY=$(mktemp ./delete-options.json.XXXXXX)
	printf '{"kind":"DeleteOptions","apiVersion":"v1","propagationPolicy":"Foreground","preconditions":{"uid":"%s"}}\n' "$1" >"$BODY"
	if k delete --raw "/apis/batch/v1/namespaces/$NS/jobs/$JOB" -f "$BODY" >/dev/null; then
		rm -f "$BODY"
		BODY=""
	else
		rm -f "$BODY"
		BODY=""
		return 1
	fi
	# Gone, by its UID: a new Job of the name (another start's) ends the wait too.
	# The lookup is a statement of its own, where set -e stops on a failure; in the loop's
	# condition a failure would read as "gone".
	tries=60
	while :; do
		cur=$(job_now)
		[ "${cur%% *}" = "$1" ] || break
		tries=$((tries - 1))
		[ "$tries" -gt 0 ] || { echo "$JOB ($1) was not deleted within two minutes" >&2; return 1; }
		sleep 2
	done
}

cleanup() {
	[ -z "$HELPER_STARTED" ] || k delete pod "$HELPER" --ignore-not-found >/dev/null 2>&1 || true
	# A start that failed after taking the name gives it back.
	if [ -n "$HELD" ] && ! delete_job "$HELD" >/dev/null 2>&1; then
		echo "could not give back $JOB ($HELD), left Suspended: when no start is running, $HINT" >&2
	fi
	[ -z "$BODY" ] || rm -f "$BODY"
	# Stopped while releasing: whether the Job runs is not known here.
	[ -z "$RELEASING" ] || echo "stopped while starting $JOB ($RELEASING): if it is still Suspended, $HINT" >&2
	[ -z "$TMP" ] || rm -f "$TMP"
	[ -z "$RECORD" ] || rm -f "$RECORD"
	[ -z "$RENDERED" ] || rm -f "$RENDERED" "$RENDERED.suspended"
}

usage() {
	echo "usage: $0 start | fetch | install | prune [--yes]" >&2
	exit 2
}

# regular_or_absent PATH...: refuse a local file this script replaces that is not a regular
# file (a directory, say): mv -f would move the new file into it and leave the old one in place.
regular_or_absent() {
	for f; do
		if [ -e "$f" ] || [ -L "$f" ]; then
			if [ ! -f "$f" ] || [ -L "$f" ]; then
				echo "./$f is not a regular file: move it away first" >&2
				exit 1
			fi
		fi
	done
}

helper_up() {
	HELPER_STARTED=1
	k run "$HELPER" --restart=Never --image=busybox:1.37 \
		--overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":65532,"fsGroup":65532,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"files","image":"busybox:1.37","command":["sleep","3600"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"data","mountPath":"/data"}]}],"volumes":[{"name":"data","persistentVolumeClaim":{"claimName":"laya-calibration"}}]}}'
	k wait --for=condition=Ready "pod/$HELPER" --timeout=120s
}

# "<uid> <true conditions,>" of laya-calibrate-now, empty when there is none. A plain
# assignment at each call: under set -e a failed lookup stops the script, where an `if` around
# it would read the failure as "none".
job_now() {
	k get job "$JOB" --ignore-not-found \
		-o jsonpath='{.metadata.uid}{" "}{range .status.conditions[?(@.status=="True")]}{.type}{","}{end}'
}

# A scheduled run (labelled by the template), or a pod of any calibration Job, uses the same
# volume; keep the CronJob suspended while running by hand. A Job is unfinished until its
# Complete or Failed condition is true, including between retries, when it has no pod.
no_other_run() {
	# A Job the CronJob still counts as active, even between retries with no pod and with no
	# label (from before the manifest set one). laya-calibrate-now is judged by its own state.
	active=$(k get cronjob laya-calibrate -o jsonpath='{.status.active[*].name}')
	for name in $active; do
		if [ "$name" != "$JOB" ]; then
			echo "a scheduled calibration run is active ($name): wait for it" >&2
			exit 1
		fi
	done
	jobs=$(k get jobs -l app.kubernetes.io/name=laya-calibrate \
		-o jsonpath='{range .items[*]}{.metadata.name}{" "}{range .status.conditions[?(@.status=="True")]}{.type}{","}{end}{"\n"}{end}')
	running=$(printf '%s\n' "$jobs" | grep -v -e Complete -e Failed | grep -v -e '^ *$' -e "^$JOB " || true)
	pods=$(k get pods -l app.kubernetes.io/name=laya-calibrate \
		--field-selector=status.phase!=Succeeded,status.phase!=Failed -o name)
	running="$running$pods"
	if [ -n "$running" ]; then
		echo "a calibration run is in progress ($running): wait for it" >&2
		exit 1
	fi
}

start() {
	# Before anything changes: the files start replaces at its end must be replaceable.
	regular_or_absent calibration-job examples.jsonl
	k apply -f "$HERE/calibration-job.yaml"
	# Scheduled runs would share the volume and laya with this one.
	suspended=$(k get cronjob laya-calibrate -o jsonpath='{.spec.suspend}')
	if [ "$suspended" != true ]; then
		echo "the laya-calibrate CronJob is not suspended: suspend it while running by hand" >&2
		exit 1
	fi
	no_other_run
	now=$(job_now)
	case "$now" in
	"" | *Complete* | *Failed*) ;;
	*Suspended*)
		# Held by a start in progress, or left by one that died: it never runs on its own.
		echo "$JOB ($now) is suspended: another start holds it, or one failed mid-way; when no start is running, $HINT" >&2
		exit 1
		;;
	*) echo "$JOB is still running: wait for it, or delete it yourself" >&2; exit 1 ;;
	esac
	TMP=$(mktemp ./examples.jsonl.XXXXXX)
	k exec deploy/pr-agent -c reviewer -- cursor-review-laya-examples >"$TMP"
	# An empty export would replace the examples on the volume with none.
	test -s "$TMP"
	# Only now, with new examples in hand, does a finished earlier Job go, and only the very
	# object looked at above: the UID is the delete's precondition.
	old=""
	[ -z "$now" ] || old=${now%% *}
	[ -z "$old" ] || delete_job "$old"
	# Take the name: created suspended, the Job holds it while the examples are copied, and a
	# second start fails here, before it changes anything.
	# (Through files: a failed step in a pipeline would go unseen without pipefail.)
	RENDERED=$(mktemp ./job.json.XXXXXX)
	k create job "$JOB" --from=cronjob/laya-calibrate --dry-run=client -o json >"$RENDERED"
	k patch --local -f "$RENDERED" --type merge -p '{"spec":{"suspend":true}}' -o json >"$RENDERED.suspended"
	# The UID from the create itself: no lookup can fail between taking the name and knowing
	# what the cleanup gives back.
	if ! HELD=$(k create -f "$RENDERED.suspended" -o jsonpath='{.metadata.uid}'); then
		HELD=""
		holder=$(job_now) || holder="(could not look it up)"
		echo "could not create $JOB; it now is: ${holder:-absent}" >&2
		echo "if it is Suspended and no start is running (one may have failed mid-way), $HINT" >&2
		exit 1
	fi
	if [ -z "$HELD" ]; then
		echo "the create of $JOB answered no UID; delete it by hand if it exists" >&2
		exit 1
	fi
	uid=$HELD
	rm -f "$RENDERED" "$RENDERED.suspended"
	RENDERED=""
	helper_up
	# The deleted Job's result can no longer be fetched: its directory goes with it.
	[ -z "$old" ] || k exec "$HELPER" -- rm -rf "/data/$old"
	n=$(wc -c <"$TMP")
	n=$((n))
	k exec -i "$HELPER" -- sh -c "umask 077 && cat > /data/examples.jsonl.tmp && test \$(wc -c < /data/examples.jsonl.tmp) -eq $n && mv -f /data/examples.jsonl.tmp /data/examples.jsonl" <"$TMP"
	# Let go of the volume before the job mounts it: a ReadWriteOnce claim attaches to one node.
	k delete pod "$HELPER" --wait
	# Released before the patch, so a signal after it cannot have the cleanup delete a running
	# fit; a patch that fails gives the name back here instead.
	# The record first, through a temporary file renamed into place: a fit that runs must be
	# fetchable, and a failed write leaves the earlier record and examples as they were. If it
	# cannot be written, nothing is released, and the cleanup gives the name back. The examples
	# follow, so they are this record's.
	# Checked again here, just before each move: one made a directory meanwhile is refused too.
	if ! RECORD=$(mktemp ./calibration-job.XXXXXX) || ! printf '%s %s\n' "$NS" "$uid" >"$RECORD" ||
		! (regular_or_absent calibration-job examples.jsonl) || ! mv -f "$RECORD" calibration-job; then
		echo "could not write ./calibration-job: $JOB ($uid) not started" >&2
		exit 1
	fi
	RECORD=""
	if ! mv -f "$TMP" examples.jsonl; then
		# The cleanup deletes the held Job: a record left naming it would point at nothing.
		rm -f calibration-job
		echo "could not write ./examples.jsonl: $JOB ($uid) not started" >&2
		exit 1
	fi
	TMP=""
	HELD=""
	RELEASING=$uid
	# The UID in the patch is a precondition: it releases this start's Job and no other.
	if ! k patch job "$JOB" --type merge -p "{\"metadata\":{\"uid\":\"$uid\"},\"spec\":{\"suspend\":false}}"; then
		# A failed or timed-out answer does not say whether the patch was applied: delete
		# nothing, show what the Job looks like now, and leave the decision to the operator.
		state=$(k get job "$JOB" -o jsonpath='{.metadata.uid} {.spec.suspend}') || state=""
		RELEASING=""
		echo "could not confirm $JOB ($uid) was released; it now is: ${state:-unknown} (uid suspended)" >&2
		echo "if it runs, follow its log and fetch when it completes; if it is still suspended, $HINT" >&2
		exit 1
	fi
	RELEASING=""
	echo "started $JOB ($uid); follow it with: kubectl -n $NS logs -f --pod-running-timeout=5m job/$JOB" >&2
}

# The "<namespace> <uid>" in file $1, refused unless it names this namespace.
recorded() {
	test -s "$1" || return 1
	read -r ns uid <"$1"
	if [ "$ns" != "$NS" ]; then
		echo "$1 names namespace $ns, not $NS" >&2
		exit 1
	fi
	printf '%s\n' "$uid"
}

fetch() {
	# A file left from an earlier fetch must not survive a failed one, where install could take it.
	rm -f calibration.json calibration.json.job
	test -s calibration-job || { echo "no ./calibration-job: run start here first" >&2; exit 1; }
	uid=$(recorded calibration-job)
	now=$(job_now)
	case "$now" in
	"$uid "*Complete*) ;;
	"$uid "*) echo "$JOB has not completed: no calibration to fetch (see its log)" >&2; exit 1 ;;
	*) echo "$JOB is not the job started here (gone, or another start's): run start again" >&2; exit 1 ;;
	esac
	helper_up
	TMP=$(mktemp ./calibration.json.XXXXXX)
	# Exactly this Job's result: it writes under its own UID.
	n=$(k exec "$HELPER" -- sh -c "wc -c < /data/$uid/calibration.json")
	n=$((n))
	k exec "$HELPER" -- cat "/data/$uid/calibration.json" >"$TMP"
	# A cut stream would save half a file as the result.
	test -s "$TMP"
	got=$(wc -c <"$TMP")
	test "$((got))" -eq "$n"
	k delete pod "$HELPER" --wait
	# The result and its record last: a fetch that fails before here leaves nothing to install.
	mv -f "$TMP" calibration.json
	TMP=""
	printf '%s %s\n' "$NS" "$uid" >calibration.json.job
}

install() {
	test -s calibration.json || { echo "no ./calibration.json to install (run fetch)" >&2; exit 1; }
	# Only the result of the fit started here last, in this namespace: not a file from an earlier
	# cycle or another cluster's namespace.
	started=$(recorded calibration-job) || started=""
	fetched=$(recorded calibration.json.job) || fetched=""
	if [ -z "$started" ] || [ "$started" != "$fetched" ]; then
		echo "./calibration.json is not the result of the last fit started here (run fetch)" >&2
		exit 1
	fi
	# A namespace of the same name in another cluster (another kube context) has no Job of that
	# UID: install where the fit ran, and before its Job is removed.
	now=$(job_now)
	if [ "${now%% *}" != "$started" ]; then
		echo "$JOB ($started) is not in this cluster's namespace $NS: switch to the context it ran in" >&2
		exit 1
	fi
	TMP=$(mktemp ./calibration-configmap.json.XXXXXX)
	k create configmap laya-calibration --from-file=calibration.json=calibration.json --dry-run=client -o json >"$TMP"
	existing=$(k get configmap laya-calibration --ignore-not-found -o name)
	if [ -n "$existing" ]; then
		# A merge patch changes the data key in place and keeps the labels, annotations and
		# owner the ConfigMap already has; it stores no last-applied copy of the file.
		k patch configmap laya-calibration --type merge --patch-file "$TMP"
	else
		k create -f "$TMP"
	fi
	# laya reads the file only at start.
	k rollout restart deploy/laya
}

# kept_uid FILE: the UID a local record names in this namespace, empty when there is none. A
# record that is there but cannot be read stops the prune: what it protects is not known.
kept_uid() {
	[ -e "$1" ] || [ -L "$1" ] || return 0
	ns="" uid=""
	if [ ! -f "$1" ] || ! { read -r ns uid <"$1" || [ -n "$uid" ]; } || [ -z "$uid" ]; then
		echo "./$1 cannot be read: nothing pruned" >&2
		exit 1
	fi
	[ "$ns" != "$NS" ] || printf '%s\n' "$uid"
}

# Result directories are named by their Job's UID, and a Job is removed some time after it
# finishes (ttlSecondsAfterFinished, in the manifest). A directory goes only when no Job in the
# namespace has its UID and no record here names it; anything not named like a UID stays.
prune() {
	keep=$(kept_uid calibration-job) && keep2=$(kept_uid calibration.json.job) || exit 1
	keep="$keep
$keep2"
	# Names from the volume are split on newlines only and never globbed.
	set -f
	IFS='
'
	helper_up
	# The directories first, then the Jobs: a Job created between the two lookups is in the
	# second, and its directory, if any, in neither.
	dirs=$(k exec "$HELPER" -- find /data -mindepth 1 -maxdepth 1 -type d)
	# Every Job in the namespace, not only the labelled ones: a Job that predates a label keeps
	# its result.
	uids=$(k get jobs -o jsonpath='{range .items[*]}{.metadata.uid}{"\n"}{end}')
	stale=""
	# shellcheck disable=SC2086 # split on the newlines find prints, with globbing off
	for d in $dirs; do
		case "$d" in /data/*) ;; *) continue ;; esac
		name=${d#/data/}
		printf '%s\n' "$name" | grep -Eqx '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' || continue
		printf '%s\n' "$uids" "$keep" | grep -Fqx -e "$name" && continue
		stale="$stale
$name"
	done
	if [ -z "$stale" ]; then
		echo "no result directory without a Job" >&2
	elif [ "$PRUNE" = yes ]; then
		for name in $stale; do
			k exec "$HELPER" -- rm -rf "/data/$name"
			echo "removed /data/$name" >&2
		done
	else
		for name in $stale; do
			echo "would remove /data/$name" >&2
		done
		echo "run prune --yes to remove them" >&2
	fi
	k delete pod "$HELPER" --wait
}

PRUNE=""
case "$#:${1:-}:${2:-}" in
1:start:) ;;
1:fetch:) ;;
1:install:) ;;
1:prune:) ;;
2:prune:--yes) PRUNE=yes ;;
*) usage ;;
esac
umask 077
trap cleanup EXIT
trap 'exit 130' HUP INT TERM
case "$1" in
start) start ;;
fetch) fetch ;;
install) install ;;
prune) prune ;;
esac
