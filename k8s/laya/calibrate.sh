#!/bin/sh
# Calibrate laya-service on the reviewer's own findings (laya-service/README.md, "Calibration").
# Run each action on its own, from a directory of your own:
#
#   k8s/laya/calibrate.sh start     export the examples, copy them to the job's volume, start a fit
#   k8s/laya/calibrate.sh fetch     after that fit completed: copy its result to ./calibration.json
#   k8s/laya/calibrate.sh install   put ./calibration.json in the laya-calibration ConfigMap, restart laya
#
# Each action stops at its first failed step and changes nothing after it. Files are read from
# and written to the current directory, mode 0600:
#   examples.jsonl         the exported findings (start)
#   calibration-job        the name of the job start created
#   calibration.json       the result fetched from that job (fetch)
#   calibration.json.job   the job it was fetched from; install refuses a file from another job
# LAYA_NAMESPACE overrides the namespace.
set -eu

NS=${LAYA_NAMESPACE:-pr-agent}
# CDPATH off, so a relative path cannot resolve elsewhere or print the directory into HERE.
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
# The helper pod that mounts the job's volume, and the job start creates, are this invocation's
# own: another run has other names, the cleanup deletes only this helper, and nothing is ever
# deleted by a name another run may have reused.
RUN="$(date +%s)-$$"
HELPER="laya-calibration-files-$RUN"
TMP=""
HELPER_STARTED=""

k() { kubectl -n "$NS" "$@"; }

cleanup() {
	[ -z "$HELPER_STARTED" ] || k delete pod "$HELPER" --ignore-not-found >/dev/null 2>&1 || true
	[ -z "$TMP" ] || rm -f "$TMP"
}

usage() {
	echo "usage: $0 start | fetch | install" >&2
	exit 2
}

helper_up() {
	HELPER_STARTED=1
	k run "$HELPER" --restart=Never --image=busybox:1.37 \
		--overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":65532,"fsGroup":65532,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"files","image":"busybox:1.37","command":["sleep","3600"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"data","mountPath":"/data"}]}],"volumes":[{"name":"data","persistentVolumeClaim":{"claimName":"laya-calibration"}}]}}'
	k wait --for=condition=Ready "pod/$HELPER" --timeout=120s
}

# The lookups below are plain assignments: under set -e a failed one stops the script, where an
# `if` or `[ ]` around it would read the failure as "nothing there".

# Any calibration run still going, by hand or on the schedule, uses the same volume and files. A
# job is unfinished until its Complete or Failed condition is true, including between retries,
# when it has no live pod.
no_run_in_progress() {
	jobs=$(k get jobs -l app.kubernetes.io/name=laya-calibrate \
		-o jsonpath='{range .items[*]}{.metadata.name}{" "}{range .status.conditions[?(@.status=="True")]}{.type}{","}{end}{"\n"}{end}')
	running=$(printf '%s\n' "$jobs" | grep -v -e Complete -e Failed | grep -v '^ *$' || true)
	# A job made before the manifest labelled its jobs is found by its pods, which always were.
	pods=$(k get pods -l app.kubernetes.io/name=laya-calibrate \
		--field-selector=status.phase!=Succeeded,status.phase!=Failed -o name)
	running="$running$pods"
	if [ -n "$running" ]; then
		echo "a calibration run is in progress ($running): wait for it" >&2
		exit 1
	fi
}

start() {
	k apply -f "$HERE/calibration-job.yaml"
	no_run_in_progress
	TMP=$(mktemp ./examples.jsonl.XXXXXX)
	k exec deploy/pr-agent -c reviewer -- cursor-review-laya-examples >"$TMP"
	# An empty export would replace the examples on the volume with none.
	test -s "$TMP"
	helper_up
	n=$(wc -c <"$TMP")
	n=$((n))
	k exec -i "$HELPER" -- sh -c "umask 077 && cat > /data/examples.jsonl.tmp && test \$(wc -c < /data/examples.jsonl.tmp) -eq $n && mv -f /data/examples.jsonl.tmp /data/examples.jsonl" <"$TMP"
	mv -f "$TMP" examples.jsonl
	TMP=""
	# Let go of the volume before the job mounts it: a ReadWriteOnce claim attaches to one node.
	k delete pod "$HELPER" --wait
	# Again: a run begun while the examples were copied would share the volume with this one.
	no_run_in_progress
	# A new name each time: no earlier job is deleted or mistaken for this one. Finished jobs go
	# after the template's ttlSecondsAfterFinished.
	job="laya-calibrate-$RUN"
	k create job "$job" --from=cronjob/laya-calibrate
	printf '%s\n' "$job" >calibration-job
	echo "started $job; follow it with: kubectl -n $NS logs -f --pod-running-timeout=5m job/$job" >&2
}

fetch() {
	# A file left from an earlier fetch must not survive a failed one, where install could take it.
	rm -f calibration.json calibration.json.job
	test -s calibration-job || { echo "no ./calibration-job: run start here first" >&2; exit 1; }
	job=$(cat calibration-job)
	there=$(k get job "$job" --ignore-not-found -o name)
	if [ -z "$there" ]; then
		echo "$job is gone (finished jobs are removed after a week, or past the CronJob's history limit): run start again" >&2
		exit 1
	fi
	state=$(k get job "$job" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}')
	case "$state" in
	*Complete*) ;;
	*) echo "$job has not completed: no calibration to fetch (see its log)" >&2; exit 1 ;;
	esac
	# Another run may be writing /data/calibration.json.
	no_run_in_progress
	helper_up
	TMP=$(mktemp ./calibration.json.XXXXXX)
	n=$(k exec "$HELPER" -- sh -c 'wc -c < /data/calibration.json')
	n=$((n))
	# The file must be this job's: written between its start and its completion, not by a run
	# that came after. The helper compares the times (the node's clock against the control
	# plane's, so with a minute's tolerance each side).
	times=$(k get job "$job" -o jsonpath='{.status.startTime} {.status.completionTime}')
	started=${times% *}
	completed=${times#* }
	if [ -z "$started" ] || [ -z "$completed" ] || [ "$started" = "$times" ]; then
		echo "$job reports no start or completion time" >&2
		exit 1
	fi
	# shellcheck disable=SC2016 # expanded by the helper's shell, not this one
	if ! k exec "$HELPER" -- sh -c 'w=$(date -u -r /data/calibration.json +%s) &&
		s=$(date -u -D %Y-%m-%dT%H:%M:%SZ -d "$1" +%s) && c=$(date -u -D %Y-%m-%dT%H:%M:%SZ -d "$2" +%s) &&
		[ "$w" -ge $((s - 60)) ] && [ "$w" -le $((c + 60)) ]' sh "$started" "$completed"; then
		echo "could not confirm /data/calibration.json was written during $job ($started to $completed):" \
			"either it was not, or the check itself failed (see any error above)" >&2
		exit 1
	fi
	k exec "$HELPER" -- cat /data/calibration.json >"$TMP"
	# A cut stream would save half a file as the result.
	test -s "$TMP"
	got=$(wc -c <"$TMP")
	test "$((got))" -eq "$n"
	k delete pod "$HELPER" --wait
	# The result and its record last: a fetch that fails before here leaves nothing to install.
	mv -f "$TMP" calibration.json
	TMP=""
	printf '%s\n' "$job" >calibration.json.job
}

install() {
	test -s calibration.json || { echo "no ./calibration.json to install (run fetch)" >&2; exit 1; }
	# Only the result of the fit started here last: not a file from an earlier cycle.
	if ! test -s calibration-job || ! test -s calibration.json.job ||
		[ "$(cat calibration.json.job)" != "$(cat calibration-job)" ]; then
		echo "./calibration.json is not the result of the last fit started here (run fetch)" >&2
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

[ $# -eq 1 ] || usage
umask 077
trap cleanup EXIT
trap 'exit 130' HUP INT TERM
case "$1" in
start) start ;;
fetch) fetch ;;
install) install ;;
*) usage ;;
esac
