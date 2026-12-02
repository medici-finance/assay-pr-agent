#!/bin/sh
# Smoke-test a built Laya service image before it is pushed: start it offline and hardened,
# wait for /readyz, classify one short finding and check the answer is well formed.
# The checker runs in a second container that shares the service's network namespace, so the
# service needs no network of its own and this also works with a remote Docker daemon.
set -eu
image=${1:?image to test}
# The platform to test. CI callers pass theirs; a standalone call defaults to linux/amd64, so an
# existing amd64-only image still runs under emulation on an arm64 daemon. Set
# SMOKE_PLATFORM=linux/arm64 to test an arm64 build.
platform=${SMOKE_PLATFORM:-linux/amd64}
# ci/publish-image.sh sets never: it tests the image it just built, never a registry copy.
# By hand the default pulls an image that is not local yet.
checker_image=${SMOKE_CHECKER_IMAGE:-python:3.12-slim-trixie}
# How long the smoke run lets the classification take, in seconds. The service's own default
# (LAYA_REQUEST_TIMEOUT_SECONDS, 30) is a production latency budget; this checks that the image
# loads and answers correctly, and a CPU-limited runner can take about that long for one short
# request. The setting is passed to this run's container only, and to the checker so that it
# waits for the service's answer rather than giving up first.
inference_seconds=${SMOKE_INFERENCE_SECONDS:-300}
case $inference_seconds in
    *[!0-9]* | 0*) echo "SMOKE_INFERENCE_SECONDS must be a positive whole number of seconds" >&2; exit 2 ;;
esac
here=$(cd "$(dirname "$0")" && pwd)
container=$(docker run -d --pull "${SMOKE_PULL:-missing}" --platform "$platform" --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true -e "LAYA_REQUEST_TIMEOUT_SECONDS=$inference_seconds" "$image")
trap 'docker logs "$container" >&2 || true; docker rm -f "$container" >/dev/null' EXIT
docker run -i --rm --platform "$platform" --network "container:$container" --read-only \
    --cap-drop ALL --security-opt no-new-privileges:true -e "LAYA_SMOKE_INFERENCE_SECONDS=$inference_seconds" \
    "$checker_image" python -I - < "$here/smoke-laya.py"
