#!/bin/sh
set -eu
: "${IMAGE_REPOSITORY:?}" "${COMMIT_SHA:?}" "${REF_KIND:?}" "${REF_NAME:?}"
# Two modes, one tag naming.
#   build (default): build, test and push IMAGE:sha-<commit> plus the ref's aliases. GitHub
#     runs it for main only; the GitLab pipeline still runs it for tags too.
#   promote (PUBLISH_MODE=promote, for a tag): build nothing. Check that the tag names
#     COMMIT_SHA and that the commit is on origin/main, wait for main's IMAGE:sha-<commit>,
#     and copy that manifest byte for byte to the tag's alias, so the release tag has the
#     digest main published and sha-<commit> has a single publisher.
# The Laya service image (laya-service/) reuses this script with BUILD_CONTEXT=laya-service,
# RUN_SUITE=0 (its Go tests run inside its own Dockerfile) and SMOKE_TEST=ci/smoke-laya.sh.
mode=${PUBLISH_MODE:-build}
build_context=${BUILD_CONTEXT:-.}
run_suite=${RUN_SUITE:-1}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi
}

case "$REF_KIND:$REF_NAME" in
    branch:main) aliases="main latest" ;;
    tag:*)
        alias=$REF_NAME
        # Git permits characters and lengths outside the registry tag grammar.
        # Keep main, latest and the SHA tag namespace owned by the branch/commit paths.
        if ! printf '%s\n' "$alias" | LC_ALL=C grep -Eq '^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$' ||
           [ "$alias" = main ] || [ "$alias" = latest ] || [ "${alias#sha-}" != "$alias" ] || [ "${alias#git-ref-}" != "$alias" ]; then
            alias="git-ref-$(printf '%s' "$REF_NAME" | sha256 | cut -c1-32)"
        fi
        aliases=$alias ;;
    *) echo "No container publication for this ref"; exit 0 ;;
esac

if [ "$mode" = promote ]; then
    : "${REGISTRY_USER:?}" "${REGISTRY_TOKEN:?}"
    [ "$REF_KIND" = tag ] || { echo "promote is for tags only" >&2; exit 1; }
    printf '%s\n' "$COMMIT_SHA" | LC_ALL=C grep -Eqx '[0-9a-f]{40}' || { echo "not a commit sha: $COMMIT_SHA" >&2; exit 1; }
    git check-ref-format "refs/tags/$REF_NAME" || { echo "not a tag name: $REF_NAME" >&2; exit 1; }
    # Explicit refspecs: this checkout's own main, and only the tag being promoted. A shallow
    # checkout (actions/checkout's default) cannot show that an older commit is on main.
    deadline=$(( $(date +%s) + ${PROMOTE_WAIT_SECONDS:-7200} ))
    # Every registry request is bounded, so one hung connection cannot use up the deadline.
    curl_limits="--connect-timeout 10 --max-time 60"
    # FETCH_TOKEN (the job's read token) goes to git as a header for these fetches only;
    # nothing is written to the repository's config.
    fetch_auth=
    if [ -n "${FETCH_TOKEN:-}" ]; then
        fetch_auth="http.extraheader=AUTHORIZATION: basic $(printf 'x-access-token:%s' "$FETCH_TOKEN" | base64 | tr -d '\n')"
    fi
    # Fetch main and the one tag (three tries: a passing network error is not a verdict).
    fetch_refs() {
        for attempt in 1 2 3; do
            # Re-read each time: a failed attempt may still have completed the history.
            unshallow=
            [ "$(git rev-parse --is-shallow-repository)" = true ] && unshallow=--unshallow
            if [ -n "$fetch_auth" ]; then
                set -- -c "$fetch_auth"
            else
                set --
            fi
            # shellcheck disable=SC2086  # $unshallow is empty or one flag
            git "$@" fetch --quiet --no-tags $unshallow origin "+refs/heads/main:refs/remotes/origin/main" \
                "+refs/tags/$REF_NAME:refs/promote/tag" && return 0
            [ "$attempt" = 3 ] || sleep "${PROMOTE_POLL_SECONDS:-30}"
        done
        echo "cannot fetch main and tag $REF_NAME; nothing promoted" >&2
        exit 1
    }
    # Checked before the wait and again just before the alias is written: the tag may move.
    # The tag must name COMMIT_SHA, and COMMIT_SHA must be on main; a tag pushed just before
    # main waits for main, up to the deadline.
    check_tag() {
        while :; do
            fetch_refs
            if [ "$(git rev-parse --verify --quiet 'refs/promote/tag^{commit}')" != "$COMMIT_SHA" ]; then
                echo "tag $REF_NAME does not name $COMMIT_SHA; nothing promoted" >&2
                exit 1
            fi
            git merge-base --is-ancestor "$COMMIT_SHA" refs/remotes/origin/main && return 0
            if [ "$(date +%s)" -ge "$deadline" ]; then
                echo "tag $REF_NAME ($COMMIT_SHA) is not on main; nothing promoted" >&2
                exit 1
            fi
            sleep "${PROMOTE_POLL_SECONDS:-30}"
        done
    }
    check_tag
    # The image wait starts its own deadline once the commit is on main: main's build of it
    # only starts then.
    deadline=$(( $(date +%s) + ${PROMOTE_WAIT_SECONDS:-7200} ))

    host=${IMAGE_REPOSITORY%%/*}
    path=${IMAGE_REPOSITORY#*/}
    registry=${REGISTRY_URL:-https://$host}
    # Registry tokens are short-lived and the wait can be long: a fresh one for each request.
    # A refusal (401/403) from the token endpoint ends the run with its status; any other
    # failure leaves the token empty, which is retried like a 5xx below.
    fresh_token() {
        token=
        # shellcheck disable=SC2086  # $curl_limits is two fixed options
        token_status=$(curl $curl_limits -sS -u "$REGISTRY_USER:$REGISTRY_TOKEN" -o "$work/token" \
            -w '%{http_code}' "$registry/token?service=$host&scope=repository:$path:pull,push" 2>/dev/null) ||
            token_status=000
        case $token_status in
            2??) token=$(sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$work/token") ;;
            401|403) echo "the registry refused a token for $path ($token_status); check the package's" >&2
                     echo "Actions access for this repository. Nothing promoted." >&2
                     exit 1 ;;
        esac
    }
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    accept="application/vnd.oci.image.index.v1+json,application/vnd.oci.image.manifest.v1+json"
    accept="$accept,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.docker.distribution.manifest.v2+json"

    # main's run may still be building the commit: wait while the registry says "not found".
    # A refusal (4xx) ends the run at once; a passing error (408, 429, 5xx, no connection,
    # no token) is retried up to five times in a row.
    transient=0
    while :; do
        fresh_token
        if [ -n "$token" ]; then
            # shellcheck disable=SC2086
            status=$(curl $curl_limits -sS -H "Authorization: Bearer $token" -H "Accept: $accept" -D "$work/headers" \
                -o "$work/manifest" -w '%{http_code}' "$registry/v2/$path/manifests/sha-$COMMIT_SHA") || status=000
        else
            status=000
        fi
        [ "$status" = 200 ] && break
        case $status in
            404) if grep -q NAME_UNKNOWN "$work/manifest" 2>/dev/null; then
                     echo "registry answered 404 NAME_UNKNOWN: $IMAGE_REPOSITORY does not exist; nothing promoted" >&2
                     exit 1
                 fi
                 transient=0 ;;
            408|429) transient=$((transient + 1)) ;;
            4??) echo "registry answered $status for $IMAGE_REPOSITORY:sha-$COMMIT_SHA; nothing promoted" >&2
                 exit 1 ;;
            *) transient=$((transient + 1)) ;;
        esac
        if [ "$transient" -gt 5 ]; then
            echo "registry answered $status for $IMAGE_REPOSITORY:sha-$COMMIT_SHA six times in a row; nothing promoted" >&2
            exit 1
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "$IMAGE_REPOSITORY:sha-$COMMIT_SHA was not published by main in time; nothing promoted." >&2
            echo "Recovery: if $COMMIT_SHA is main's head, run the image's publish workflow on main" >&2
            echo "(workflow_dispatch: 'Publish review container' or 'Publish Laya service container')," >&2
            echo "then re-run this promotion. Otherwise main skipped this commit; tag one whose" >&2
            echo "sha-<commit> image exists." >&2
            exit 1
        fi
        sleep "${PROMOTE_POLL_SECONDS:-30}"
    done
    digest="sha256:$(sha256 < "$work/manifest")"
    served=$(tr -d '\r' < "$work/headers" | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest:[[:space:]]*//p')
    if [ -n "$served" ] && [ "$served" != "$digest" ]; then
        echo "registry served sha-$COMMIT_SHA as $served but its bytes hash to $digest" >&2
        exit 1
    fi
    kind=$(tr -d '\r' < "$work/headers" | sed -n 's/^[Cc]ontent-[Tt]ype:[[:space:]]*//p' | tail -n 1)
    [ -n "$kind" ] || { echo "registry sent sha-$COMMIT_SHA without a media type; nothing promoted" >&2; exit 1; }
    check_tag
    # The same bytes under the alias: the digest cannot change. A passing error (408, 429,
    # 5xx, no connection, no token) is retried, five tries in all.
    for attempt in 1 2 3 4 5; do
        fresh_token
        status=000
        if [ -n "$token" ]; then
            # shellcheck disable=SC2086
            status=$(curl $curl_limits -sS -X PUT -H "Authorization: Bearer $token" -H "Content-Type: $kind" \
                --data-binary "@$work/manifest" -D "$work/put" -o /dev/null -w '%{http_code}' \
                "$registry/v2/$path/manifests/$alias") || status=000
        fi
        case $status in
            2??) break ;;
            408|429|5??|000) [ "$attempt" = 5 ] || { sleep "${PROMOTE_POLL_SECONDS:-30}"; continue; } ;;
        esac
        echo "registry answered $status writing $IMAGE_REPOSITORY:$alias; nothing promoted (re-run this promotion)" >&2
        exit 1
    done
    stored=$(tr -d '\r' < "$work/put" | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest:[[:space:]]*//p')
    if [ "$stored" != "$digest" ]; then
        echo "registry stored $alias as ${stored:-an unreported digest}, not $digest" >&2
        exit 1
    fi
    echo "$alias: digest: $digest (promoted from sha-$COMMIT_SHA)"
    exit 0
fi

: "${SOURCE_URL:?}"

# A manual recovery build (SKIP_IF_PUBLISHED=1) never replaces a sha-<commit> main already
# published: a rebuild gets a new digest, and release tags promoted from it would stop matching.
# Only a confirmed "manifest unknown" leads to a build; any other answer stops the run.
if [ -n "${SKIP_IF_PUBLISHED:-}" ]; then
    if published=$(docker manifest inspect "$IMAGE_REPOSITORY:sha-$COMMIT_SHA" 2>/dev/null); then
        # Published; main's alias must name the same manifest, or the run that pushed
        # sha-<commit> died before its aliases and :main still names an older build.
        if [ "$(docker manifest inspect "$IMAGE_REPOSITORY:main" 2>/dev/null)" = "$published" ]; then
            echo "$IMAGE_REPOSITORY:sha-$COMMIT_SHA is already published; nothing to recover"
            exit 0
        fi
        echo "$IMAGE_REPOSITORY:sha-$COMMIT_SHA is published but $IMAGE_REPOSITORY:main is not that build;" >&2
        echo "not rebuilding (that would change sha-<commit>'s digest). Point :main and :latest at it by hand." >&2
        exit 1
    fi
    inspect=$(docker manifest inspect "$IMAGE_REPOSITORY:sha-$COMMIT_SHA" 2>&1 >/dev/null) || true
    case $inspect in
        *"manifest unknown"*|*"no such manifest"*) ;;
        *) echo "cannot tell whether $IMAGE_REPOSITORY:sha-$COMMIT_SHA is published: $inspect" >&2
           exit 1 ;;
    esac
fi

# Baked into the image so the container can report its commit, tags and build time.
built_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
image="$IMAGE_REPOSITORY:sha-$COMMIT_SHA"
docker build --platform linux/amd64 \
    --label "org.opencontainers.image.source=$SOURCE_URL" \
    --label "org.opencontainers.image.revision=$COMMIT_SHA" \
    --label "org.opencontainers.image.created=$built_at" \
    --build-arg "REVIEW_BUILD_SHA=$COMMIT_SHA" \
    --build-arg "REVIEW_BUILD_TAGS=$aliases" \
    --build-arg "REVIEW_BUILD_TIMESTAMP=$built_at" \
    -t "$image" "$build_context"
if [ "$run_suite" = 1 ]; then
    # Stream the tests, the k8s manifest and the CI files they exercise into the
    # running image so this also works with a remote Docker daemon.
    test_archive=$(mktemp)
    trap 'rm -f "$test_archive"' EXIT
    tar --exclude='__pycache__' -cf "$test_archive" tests k8s ci/capture-prompt.py \
        ci/smoke-laya.py ci/publish-image.sh .github/workflows \
        laya-service/cmd/laya-calibrate/questions.json
    # Test the hardened runtime with networking disabled. Forge fixtures use loopback.
    docker run -i --rm --platform linux/amd64 --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --tmpfs /tmp:mode=1777,size=1g,exec \
        --entrypoint sh "$image" \
        -ec 'mkdir -p /tmp/reviewer-tests && tar -xf - -C /tmp/reviewer-tests && python -m unittest discover -s /tmp/reviewer-tests/tests -v' < "$test_archive"
fi
# An image-specific check of the built image (the Laya service: ci/smoke-laya.sh), before any push.
if [ -n "${SMOKE_TEST:-}" ]; then
    "$SMOKE_TEST" "$image"
fi
# shellcheck disable=SC2086  # aliases are space-separated registry tags
for alias in $aliases; do
    docker tag "$image" "$IMAGE_REPOSITORY:$alias"
done
docker push "$image"
# shellcheck disable=SC2086
for alias in $aliases; do
    docker push "$IMAGE_REPOSITORY:$alias"
done
