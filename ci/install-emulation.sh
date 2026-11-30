#!/bin/sh
# Registers QEMU emulation on the Docker host for each platform in PLATFORMS other than the
# host's own, so ci/publish-image.sh can build that platform and run its test suite and smoke
# test. Registering an architecture that is already registered is harmless. The registration
# lives in the host kernel until the host reboots, so on a self-hosted runner it outlasts the job.
set -eu
# tonistiigi/binfmt (the image docker/setup-qemu-action runs), pinned by its index digest.
binfmt=tonistiigi/binfmt:qemu-v10.2.3@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0
host=linux/$(docker version --format '{{.Server.Arch}}')
for platform in $(printf '%s\n' "${PLATFORMS:?}" | tr ',' ' '); do
    case "$platform" in
        "$host") echo "$platform: native on this host" ;;
        linux/amd64|linux/arm64)
            echo "$platform: registering QEMU emulation"
            docker run --rm --privileged --platform "$host" "$binfmt" --install "${platform#linux/}" ;;
        *) echo "Unsupported platform: $platform (linux/amd64 and linux/arm64 only)" >&2; exit 1 ;;
    esac
done
