#!/bin/sh
# Calibrate laya-service on the reviewer's own findings (laya-service/README.md, "Calibration").
#
#   k8s/laya/calibrate.sh start     export the examples, copy them to the job's volume, start the fit
#   k8s/laya/calibrate.sh fetch     after the job completed: copy the result to ./calibration.json
#   k8s/laya/calibrate.sh install   put ./calibration.json in the laya-calibration ConfigMap, restart laya
#
# Each action stops at its first failed step and changes nothing after it. Files are read from
# and written to the current directory, mode 0600. LAYA_NAMESPACE overrides the namespace.
set -eu

NS=${LAYA_NAMESPACE:-pr-agent}
JOB=laya-calibrate-now
# CDPATH off, so a relative path cannot resolve elsewhere or print the directory into HERE.
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
# The helper pod that mounts the job's volume is this invocation's own: another operator's run
# has another name, and the cleanup deletes only this one.
HELPER="laya-calibration-files-$(date +%s)-$$"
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

job_state() {
	k get job "$JOB" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}'
}

helper_up() {
	HELPER_STARTED=1
	k run "$HELPER" --restart=Never --image=busybox:1.37 \
		--overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":65532,"fsGroup":65532,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"files","image":"busybox:1.37","command":["sleep","3600"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"data","mountPath":"/data"}]}],"volumes":[{"name":"data","persistentVolumeClaim":{"claimName":"laya-calibration"}}]}}'
	k wait --for=condition=Ready "pod/$HELPER" --timeout=120s
}

# The lookups below are plain assignments: under set -e a failed one stops the script, where an
# `if` or `[ ]` around it would read the failure as "nothing there".

# A scheduled run uses the same volume and files, and may be writing /data/calibration.json. Keep
# the CronJob suspended while running by hand.
no_scheduled_run() {
	active=$(k get cronjob laya-calibrate -o jsonpath='{.status.active[*].name}')
	if [ -n "$active" ]; then
		echo "a laya-calibrate run is active ($active): wait for it" >&2
		exit 1
	fi
}

start() {
	k apply -f "$HERE/calibration-job.yaml"
	# Checked first, so a refusal here deletes nothing.
	no_scheduled_run
	# An earlier job's report would read as this run's, and its pod may still hold the volume:
	# remove a finished one; stop, cancelling nothing, while one runs.
	earlier=$(k get job "$JOB" --ignore-not-found -o name)
	if [ -n "$earlier" ]; then
		state=$(job_state)
		case "$state" in
		*Complete* | *Failed*) ;;
		*) echo "$JOB is still running: wait for it, or delete it yourself" >&2; exit 1 ;;
		esac
	fi
	TMP=$(mktemp ./examples.jsonl.XXXXXX)
	k exec deploy/pr-agent -c reviewer -- cursor-review-laya-examples >"$TMP"
	# An empty export would replace the examples on the volume with none.
	test -s "$TMP"
	helper_up
	n=$(wc -c <"$TMP" | tr -d ' ')
	k exec -i "$HELPER" -- sh -c "umask 077 && cat > /data/examples.jsonl.tmp && test \$(wc -c < /data/examples.jsonl.tmp) -eq $n && mv -f /data/examples.jsonl.tmp /data/examples.jsonl" <"$TMP"
	mv -f "$TMP" examples.jsonl
	TMP=""
	# Let go of the volume before the job mounts it: a ReadWriteOnce claim attaches to one node.
	k delete pod "$HELPER" --wait
	# Only now, with the new examples in place, does the finished earlier job (its report, and
	# the result fetch would take) go: a start that failed before here leaves it fetchable.
	[ -z "$earlier" ] || k delete job "$JOB" --cascade=foreground --wait
	k create job "$JOB" --from=cronjob/laya-calibrate
	echo "started $JOB; follow it with: kubectl -n $NS logs -f --pod-running-timeout=5m job/$JOB" >&2
}

fetch() {
	earlier=$(k get job "$JOB" --ignore-not-found -o name)
	state=""
	[ -z "$earlier" ] || state=$(job_state)
	case "$state" in
	*Complete*) ;;
	*) echo "$JOB has not completed: no calibration to fetch (see its log)" >&2; exit 1 ;;
	esac
	no_scheduled_run
	helper_up
	TMP=$(mktemp ./calibration.json.XXXXXX)
	n=$(k exec "$HELPER" -- sh -c 'wc -c < /data/calibration.json')
	n=$(echo $n)
	k exec "$HELPER" -- cat /data/calibration.json >"$TMP"
	# A cut stream would save half a file as the result.
	test -s "$TMP"
	test "$(wc -c <"$TMP" | tr -d ' ')" -eq "$n"
	mv -f "$TMP" calibration.json
	TMP=""
	k delete pod "$HELPER" --wait
}

install() {
	test -s calibration.json || { echo "no ./calibration.json to install (run fetch)" >&2; exit 1; }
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
