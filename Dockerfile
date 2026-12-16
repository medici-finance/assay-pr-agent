ARG GIT_VERSION=2.56.1
ARG BASE_LIBRARY=docker.io/library
# Published for linux/amd64 and linux/arm64. The Go tools are pure Go (CGO_ENABLED=0), so their
# stages run on the build host and cross-compile for the target, which keeps an emulated arm64
# build from compiling them under QEMU. Everything else runs on the target platform.
FROM --platform=$BUILDPLATFORM ${BASE_LIBRARY}/golang:1.27.4-bookworm AS forge
ARG TARGETOS TARGETARCH
ENV GOTOOLCHAIN=local GOOS=$TARGETOS GOARCH=$TARGETARCH
# Assay v1.0.98, whose forge library adds review-thread operations.
ARG ASSAY_FORGE_COMMIT=a53feb25f75a6c755b13516e26b39bc9e8b64c7f
RUN git init -q /assay \
    && git -C /assay fetch --depth=1 https://github.com/medici-finance/assay.git "$ASSAY_FORGE_COMMIT" \
    && test "$(git -C /assay rev-parse FETCH_HEAD)" = "$ASSAY_FORGE_COMMIT" \
    && git -C /assay checkout --quiet --detach FETCH_HEAD
COPY forge-helper /src/forge-helper
RUN GOWORK=off go -C /assay/tools/desk get golang.org/x/crypto@v0.59.0 golang.org/x/net@v0.62.0 \
    && /src/forge-helper/build.sh /assay /out/pr-agent-forge
# Rebuild qualgen v1.0.96 with patched Go dependencies and its versioned JSON interface.
RUN qualgen_commit=3d25f1e0856cbfa4a294235d5488fb1fbfb938cf \
    && git -C /assay fetch --depth=1 https://github.com/medici-finance/assay.git "$qualgen_commit" \
    && test "$(git -C /assay rev-parse FETCH_HEAD)" = "$qualgen_commit" \
    && git -C /assay worktree add --detach /assay-qualgen "$qualgen_commit" \
    && GOWORK=off go -C /assay-qualgen/qualgen get golang.org/x/crypto@v0.59.0 golang.org/x/net@v0.62.0 \
    && GOWORK=off CGO_ENABLED=0 go -C /assay-qualgen/qualgen build -trimpath \
       -ldflags="-X main.qualgenVersion=v1.0.96" -o /out/qualgen .

# The published binaries still embed affected Go versions or modules.
FROM --platform=$BUILDPLATFORM ${BASE_LIBRARY}/golang:1.27.4-bookworm AS scanners
ARG TARGETOS TARGETARCH
ENV GOTOOLCHAIN=local CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH
WORKDIR /src/scanners
RUN go mod init assay-pr-agent/scanners \
    && go get github.com/google/osv-scanner/v2/cmd/osv-scanner@v2.7.1 \
              golang.org/x/crypto@v0.59.0 go.opentelemetry.io/otel/trace@v1.47.0 \
    && go build -trimpath -o /out/osv-scanner github.com/google/osv-scanner/v2/cmd/osv-scanner
# Keep actionlint's YAML API version independent of the OSV scanner's module graph.
ARG ACTIONLINT_COMMIT=914e7df21a07ef503a81201c76d2b11c789d3fca
RUN git init -q /actionlint \
    && git -C /actionlint fetch --depth=1 https://github.com/rhysd/actionlint.git "$ACTIONLINT_COMMIT" \
    && test "$(git -C /actionlint rev-parse FETCH_HEAD)" = "$ACTIONLINT_COMMIT" \
    && git -C /actionlint checkout --quiet --detach FETCH_HEAD \
    && go -C /actionlint get golang.org/x/crypto@v0.59.0 golang.org/x/net@v0.62.0 \
    && go -C /actionlint build -trimpath -o /out/actionlint ./cmd/actionlint

FROM ghcr.io/astral-sh/uv:0.9.26 AS uv
FROM registry.k8s.io/git-sync/git-sync:v4.8.1@sha256:6eabb33faf08810811756f364a8e2ec9a3a2622363352e469f7bef78cc2294f5 AS sync
FROM ${BASE_LIBRARY}/node:22-bookworm-slim AS models
RUN npm install --prefix /opt/model-clis @openai/codex@0.171.0 @anthropic-ai/claude-code@2.1.331
# Build the pinned upstream release with Debian Git's GnuTLS-backed HTTP transport.
# Built from source on purpose (#56): Debian ships no Git this new, and the upstream tarball is pinned and checksum-verified.
FROM ${BASE_LIBRARY}/python:3.12-slim-trixie AS git-build
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG GIT_VERSION
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential ca-certificates cargo curl gettext libcurl4-gnutls-dev libexpat1-dev \
      libpcre2-dev libssl-dev perl xz-utils zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
RUN curl --fail --silent --show-error --location --retry 3 \
      "https://www.kernel.org/pub/software/scm/git/git-${GIT_VERSION}.tar.xz" -o /tmp/git.tar.xz \
    && echo 'f0b0bf89264b9bd2e1c640363e7529643989da76281600473c50745cd34a607f  /tmp/git.tar.xz' | sha256sum -c - \
    && tar -xJf /tmp/git.tar.xz -C /tmp \
    && CARGO_NET_OFFLINE=true make -C "/tmp/git-${GIT_VERSION}" -j "$(nproc)" \
      prefix=/usr/local sysconfdir=/etc USE_LIBPCRE2=YesPlease NO_TCLTK=YesPlease \
      PYTHON_PATH=/usr/local/bin/python3 INSTALL_SYMLINKS=YesPlease INSTALL_STRIP=-s DESTDIR=/git-root install \
    && install -D -m 0644 "/tmp/git-${GIT_VERSION}/COPYING" /git-root/usr/local/share/doc/git/COPYING

# git-sync uses the Git 2.46+ config subcommands.
FROM ${BASE_LIBRARY}/python:3.12-slim-trixie
# pipefail: a failed download or checksum must fail the RUN, not hide behind a pipe.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG TARGETARCH
ARG GIT_VERSION
RUN case "$TARGETARCH" in amd64|arm64) ;; \
      *) echo 'Assay release requires --platform linux/amd64 or linux/arm64' >&2; exit 1 ;; esac
# System packages track the base image's Debian security updates; the tools whose
# exact versions matter are digest-pinned below.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates curl gettext-base gzip haproxy libcurl3t64-gnutls libexpat1 libpcre2-8-0 \
      libssl3t64 libzstd1 login.defs openssl passwd perl shellcheck tar zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY --from=git-build /git-root/usr/local/ /usr/local/
RUN test "$(git --version)" = "git version ${GIT_VERSION}"
# One SHA-256 per architecture, each the digest the upstream release publishes for that asset:
# Hadolint's checksums.sha256, and the GitHub release asset digests for zizmor and ty.
RUN case "$TARGETARCH" in \
      amd64) hadolint_asset=hadolint-linux-x86_64 \
             hadolint_sha256=c7187db94eeeeca956519a6af171adc31453941a1e777961f6e680f697c8c507 \
             zizmor_target=x86_64-unknown-linux-gnu \
             zizmor_sha256=3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 \
             ty_target=x86_64-unknown-linux-musl \
             ty_sha256=3be5556dde298328e670db4f4088618e8e1a5666acb67ba1c4f48c7c8ffcb6bf ;; \
      arm64) hadolint_asset=hadolint-linux-arm64 \
             hadolint_sha256=f6198ef8090f404dbb771abfee086eb8c48ac177f30da7fd3510aca35b344b5d \
             zizmor_target=aarch64-unknown-linux-gnu \
             zizmor_sha256=aa487c792a7cbbe86e4f8dccd3b66de33b3b51813c090aaa0842d7ea08a3fc35 \
             ty_target=aarch64-unknown-linux-musl \
             ty_sha256=54ff3bf523f798b4204606bd43ca31dccec21eddfa4b36a7da0c7caa8eb36c5f ;; \
    esac \
    && curl -fsSL --retry 3 "https://github.com/hadolint/hadolint/releases/download/v2.15.1/${hadolint_asset}" -o /usr/local/bin/hadolint \
    && echo "${hadolint_sha256}  /usr/local/bin/hadolint" | sha256sum -c - \
    && curl -fsSL --retry 3 "https://github.com/zizmorcore/zizmor/releases/download/v1.33.1/zizmor-${zizmor_target}.tar.gz" -o /tmp/zizmor.tgz \
    && echo "${zizmor_sha256}  /tmp/zizmor.tgz" | sha256sum -c - \
    && tar -xOzf /tmp/zizmor.tgz zizmor > /usr/local/bin/zizmor && rm /tmp/zizmor.tgz \
    && curl -fsSL --retry 3 "https://github.com/astral-sh/ty/releases/download/1.2.0/ty-${ty_target}.tar.gz" -o /tmp/ty.tgz \
    && echo "${ty_sha256}  /tmp/ty.tgz" | sha256sum -c - \
    && tar -xOzf /tmp/ty.tgz "ty-${ty_target}/ty" > /usr/local/bin/ty && rm /tmp/ty.tgz \
    && chmod 0755 /usr/local/bin/hadolint /usr/local/bin/zizmor /usr/local/bin/ty \
    && hadolint --version && zizmor --version \
    && test "$(ty --version | cut -d' ' -f1,2)" = "ty 1.2.0"
COPY --from=forge /out/pr-agent-forge /usr/local/bin/pr-agent-forge
COPY --from=forge /out/qualgen /usr/local/bin/qualgen
COPY --from=scanners /out/actionlint /out/osv-scanner /usr/local/bin/
RUN actionlint --version && osv-scanner --version \
    && test "$(qualgen --version)" = "v1.0.96" \
    && qualgen check --help > /tmp/qualgen-check-help \
    && grep -q -- '--json' /tmp/qualgen-check-help \
    && grep -q -- '--literal-paths' /tmp/qualgen-check-help \
    && rm /tmp/qualgen-check-help
COPY --from=sync /git-sync /usr/local/bin/git-sync
COPY --from=models /usr/local/bin/node /usr/local/bin/node
COPY --from=models /opt/model-clis /opt/model-clis
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/reviewer
COPY pyproject.toml uv.lock LICENSE ./
COPY src ./src
# The runner uses uv to install its locked dependencies and has no need for the base image's pip.
RUN python -m pip uninstall --yes pip \
    && uv sync --frozen --no-dev --no-editable \
    && useradd --create-home --uid 10001 reviewer \
    && install -d -m 700 -o reviewer -g reviewer /state /repos /model-auth /var/lib/assay-ledger /var/lib/assay-journal
# The root filesystem is read-only at runtime, so XDG caches default to the
# /tmp mount rather than $HOME/.cache. The poller passes --cache-dir /state/cache
# for its own reviews; this covers a hand-run `cursor-review` in the container.
ENV HOME=/home/reviewer XDG_CACHE_HOME=/tmp/.cache PATH=/opt/model-clis/node_modules/.bin:/opt/reviewer/.venv/bin:/home/reviewer/.local/bin:$PATH REVIEW_STATE_DIR=/state
USER 10001
# cursor.com/install always fetches the current release, so download that release's
# tarball by version and digest instead, in the layout the installer produces. Each digest is
# the one Cursor publishes beside the tarball (agent-cli-package.tar.gz.sha256).
ARG CURSOR_AGENT_VERSION=2026.11.22-e9042b2
RUN case "$TARGETARCH" in \
      amd64) cursor_arch=x64 cursor_sha256=7663b1c5d1b56e095ef8e23bef38d66df6cfd665c4873470214e0e411f0f97b3 ;; \
      arm64) cursor_arch=arm64 cursor_sha256=7b7dd0020fb9a2a9e1e7e3f39e2f9f512d1dd9577174ecda8aa82ac31dbc9565 ;; \
    esac \
    && curl -fsSL --retry 3 \
        "https://downloads.cursor.com/lab/${CURSOR_AGENT_VERSION}/linux/${cursor_arch}/agent-cli-package.tar.gz" -o /tmp/agent-cli.tgz \
    && echo "${cursor_sha256}  /tmp/agent-cli.tgz" | sha256sum -c - \
    && mkdir -p "$HOME/.local/share/cursor-agent/versions/${CURSOR_AGENT_VERSION}" "$HOME/.local/bin" \
    && tar --strip-components=1 -xzf /tmp/agent-cli.tgz -C "$HOME/.local/share/cursor-agent/versions/${CURSOR_AGENT_VERSION}" \
    && rm /tmp/agent-cli.tgz \
    && ln -s "$HOME/.local/share/cursor-agent/versions/${CURSOR_AGENT_VERSION}/cursor-agent" "$HOME/.local/bin/cursor-agent" \
    && test "$(cursor-agent --version)" = "${CURSOR_AGENT_VERSION}" \
    && claude --version && codex --version && git-sync --version
# Build record written by ci/publish-image.sh; local builds fall back to the build time.
USER 0
ARG REVIEW_BUILD_SHA=
ARG REVIEW_BUILD_TAGS=
ARG REVIEW_BUILD_TIMESTAMP=
RUN printf '{"sha":"%s","tags":"%s","built_at":"%s"}\n' \
        "${REVIEW_BUILD_SHA:-unknown}" "${REVIEW_BUILD_TAGS:-}" \
        "${REVIEW_BUILD_TIMESTAMP:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" > build-info.json \
    && chmod 0644 build-info.json
USER 10001
VOLUME /state
ENTRYPOINT ["cursor-review-container"]
