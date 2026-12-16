#!/bin/sh
set -eu
: "${IMAGE_REPOSITORY:?}" "${SOURCE_URL:?}" "${COMMIT_SHA:?}" "${REF_KIND:?}" "${REF_NAME:?}"
# The Laya service image (laya-service/) reuses this script with BUILD_CONTEXT=laya-service,
# RUN_SUITE=0 (its Go tests run inside its own Dockerfile) and SMOKE_TEST=ci/smoke-laya.sh; the
# code-intel image (code-intel/) the same way, with SMOKE_TEST=ci/smoke-code-intel.sh.
build_context=${BUILD_CONTEXT:-.}
run_suite=${RUN_SUITE:-1}
# PLATFORMS: the platforms to publish, comma- or space-separated. The GitHub workflows pass the
# IMAGE_PLATFORMS repository variable, linux/amd64 when it is unset (README). More than one builds one multi-platform image, which needs a Docker
# daemon with the containerd image store and the ability to run every listed platform, natively
# or through QEMU; the check below stops on the classic store, before the build. The
# suite and the smoke test run once per platform, and the push publishes one image index per
# name, so a pinned index digest resolves to the right image on each architecture.
platforms=$(printf '%s\n' "${PLATFORMS:-linux/amd64}" | tr ',' ' ' |
    awk '{ for (i = 1; i <= NF; i++) print $i }' | LC_ALL=C sort -u | paste -sd ' ' -)
if [ -z "$platforms" ]; then
    echo "PLATFORMS names no platform" >&2
    exit 1
fi
for platform in $platforms; do
    case "$platform" in
        linux/amd64|linux/arm64) ;;
        *) echo "Unsupported platform: $platform (linux/amd64 and linux/arm64 only)" >&2; exit 1 ;;
    esac
done
# CHECK_ONLY=1 (a pull request): build, run the suite and the smoke test, push nothing.
check_only=${CHECK_ONLY:-0}
# Every published name has always carried amd64; a list without it would replace main and
# latest with images amd64 hosts cannot run. A check pushes nothing, so it may test one
# platform alone (the native arm64 pull request job).
if [ "$check_only" != 1 ]; then
    case " $platforms " in
        *" linux/amd64 "*) ;;
        *) echo "PLATFORMS must include linux/amd64 (got: $platforms)" >&2; exit 1 ;;
    esac
fi
build_platforms=$(printf '%s' "$platforms" | tr ' ' ',')
# Say why up front rather than leave it to the build's own refusal.
case "$build_platforms" in
    *,*)
        # A separate step, so an unreachable daemon fails here (set -e) with its own error.
        driver_status=$(docker info --format '{{json .DriverStatus}}')
        if ! printf '%s\n' "$driver_status" | grep -q 'io.containerd.snapshotter'; then
            echo "Building $build_platforms needs the Docker daemon's containerd image store" \
                "(https://docs.docker.com/engine/storage/containerd/); set PLATFORMS to one platform" \
                "to build without it." >&2
            exit 1
        fi ;;
esac

case "$check_only:$REF_KIND:$REF_NAME" in
    1:*) aliases= ;;
    0:branch:main) aliases="main latest" ;;
    0:tag:*)
        alias=$REF_NAME
        # Git permits characters and lengths outside the registry tag grammar.
        # Keep main, latest and the SHA tag namespace owned by the branch/commit paths.
        if ! printf '%s\n' "$alias" | LC_ALL=C grep -Eq '^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$' ||
           [ "$alias" = main ] || [ "$alias" = latest ] || [ "${alias#sha-}" != "$alias" ] || [ "${alias#git-ref-}" != "$alias" ]; then
            alias="git-ref-$(printf '%s' "$REF_NAME" | sha256sum | cut -c1-32)"
        fi
        aliases=$alias ;;
    *) echo "No container publication for this ref"; exit 0 ;;
esac

# Baked into the image so the container can report its commit, tags and build time.
built_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# The local name the build is made under. A tag build uses its own alias, never the sha- name:
# on a shared Docker daemon a main build and a tag build of one commit can run side by side,
# and a shared local name would let one push the other's image.
image="$IMAGE_REPOSITORY:sha-$COMMIT_SHA"
if [ "$check_only" = 1 ]; then
    image="$IMAGE_REPOSITORY:check-$COMMIT_SHA"
elif [ "$REF_KIND" = tag ]; then
    image="$IMAGE_REPOSITORY:$aliases"
fi
# Hosted PR jobs can hit Docker Hub's shared login limit. Keep release and
# sibling image builds on their default registries.
set --
if [ "$check_only" = 1 ] && [ "$build_context" = . ]; then
    # The mirror caches a subset of tags. Probe the actual Dockerfile inputs
    # before selecting it, falling back to the default on any miss.
    bases=$(sed -n 's|^FROM .*[$]{BASE_LIBRARY}/\([^ ]*\).*|\1|p' "$(dirname "$0")/../Dockerfile" | sort -u)
    if [ -n "$bases" ]; then
        set -- --build-arg BASE_LIBRARY=mirror.gcr.io/library
        while IFS= read -r base; do
            if ! docker buildx imagetools inspect "mirror.gcr.io/library/$base" >/dev/null 2>&1; then
                set --
                break
            fi
        done <<EOF
$bases
EOF
    fi
fi
docker build --platform "$build_platforms" "$@" \
    --label "org.opencontainers.image.source=$SOURCE_URL" \
    --label "org.opencontainers.image.revision=$COMMIT_SHA" \
    --label "org.opencontainers.image.created=$built_at" \
    --build-arg "REVIEW_BUILD_SHA=$COMMIT_SHA" \
    --build-arg "REVIEW_BUILD_TAGS=$aliases" \
    --build-arg "REVIEW_BUILD_TIMESTAMP=$built_at" \
    -t "$image" "$build_context"
if [ "$run_suite" = 1 ]; then
    # Stream the tests, the bench suite, the k8s manifest and the CI files they exercise into the
    # running image so this also works with a remote Docker daemon.
    test_archive=$(mktemp)
    trap 'rm -f "$test_archive"' EXIT
    tar --exclude='__pycache__' -cf "$test_archive" tests bench k8s ci/capture-prompt.py ci/trusted.py ci/suite-audit.py \
        ci/smoke-laya.py ci/smoke-laya.sh ci/smoke-code-intel.sh ci/publish-image.sh ci/install-emulation.sh \
        ci/ty_check.py ci/ty-baseline.txt pyproject.toml .github/workflows \
        Dockerfile laya-service/Dockerfile code-intel/Dockerfile code-intel/indexers/package.json code-intel/compare.py \
        compose.yaml compose.shepherd.yaml compose.trusted.yaml \
        laya-service/cmd/laya-calibrate/questions.json .gitignore .dockerignore .env.example AGENTS.md CONTRIBUTING.md README.md
fi
# Every check runs on every platform the push will publish, before any push. --pull never: the
# platform's image must be the one just built, never a copy the registry already holds under
# this name (a re-run main build's sha-<commit>).
for platform in $platforms; do
    if [ "$run_suite" = 1 ]; then
        echo "Running the test suite on $platform"
        # Test the hardened runtime with networking disabled. Forge fixtures use loopback.
        docker run -i --rm --pull never --platform "$platform" --network none --read-only --cap-drop ALL \
            --security-opt no-new-privileges:true --tmpfs /tmp:mode=1777,size=1g,exec \
            --entrypoint sh "$image" \
            -ec 'mkdir -p /tmp/reviewer-tests && tar -xf - -C /tmp/reviewer-tests && python -m unittest discover -s /tmp/reviewer-tests/tests' < "$test_archive"
    fi
    # An image-specific check of the built image (the Laya service: ci/smoke-laya.sh), before any push.
    if [ -n "${SMOKE_TEST:-}" ]; then
        echo "Smoke-testing $platform"
        SMOKE_PLATFORM=$platform SMOKE_PULL=never "$SMOKE_TEST" "$image"
    fi
done
if [ "$check_only" = 1 ]; then
    echo "Checked $image; nothing pushed"
    exit 0
fi
# shellcheck disable=SC2086  # aliases are space-separated registry tags
for alias in $aliases; do
    docker tag "$image" "$IMAGE_REPOSITORY:$alias"
done
# Only main publishes sha-<commit>: a tag build pushes its own alias alone, so a release can
# never replace the image main published for the commit.
if [ "$REF_KIND" = branch ]; then
    docker push "$image"
fi
# shellcheck disable=SC2086
for alias in $aliases; do
    docker push "$IMAGE_REPOSITORY:$alias"
done
