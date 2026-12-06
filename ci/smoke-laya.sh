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
# SMOKE_INFERENCE_SECONDS, if set, replaces the service's request deadline
# (LAYA_REQUEST_TIMEOUT_SECONDS, 30 s by default) for this run's container only, and tells the
# checker to wait for it. The publish job sets it: its CPU-limited runner can take about 30 s for
# one short request. Unset, the service keeps its production deadline, so a run on a hosted
# runner still fails an image too slow for production.
set --
if [ -n "${SMOKE_INFERENCE_SECONDS:-}" ]; then
    # At most five digits: a longer value would overflow the checker's socket timeout.
    case $SMOKE_INFERENCE_SECONDS in
        *[!0-9]* | 0* | ??????*)
            echo "SMOKE_INFERENCE_SECONDS must be a positive whole number of seconds, below 100000" >&2
            exit 2 ;;
    esac
    set -- -e "LAYA_REQUEST_TIMEOUT_SECONDS=$SMOKE_INFERENCE_SECONDS"
fi
here=$(cd "$(dirname "$0")" && pwd)
container=$(docker run -d --pull "${SMOKE_PULL:-missing}" --platform "$platform" --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true "$@" "$image")
trap 'docker logs "$container" >&2 || true; docker rm -f "$container" >/dev/null' EXIT
docker run -i --rm --platform "$platform" --network "container:$container" --read-only \
    --cap-drop ALL --security-opt no-new-privileges:true -e "LAYA_SMOKE_INFERENCE_SECONDS=${SMOKE_INFERENCE_SECONDS:-}" \
    "$checker_image" python -I - < "$here/smoke-laya.py"
