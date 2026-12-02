# Code-intel service (spike, issue #235): the code-intel binary and pinned SCIP indexers for
# Python, TypeScript/JavaScript, Go, Java and Rust. Only the fetch container needs
# the network, to fetch code-intel's own clones from the forge.
#
# Build from the repository root:  docker build -f code-intel/Dockerfile -t code-intel code-intel
# Smoke test with the real indexers:  ci/smoke-code-intel.sh code-intel
#
# Every download is checked against a SHA-256 below, npm packages against package-lock.json's
# integrity hashes, and base images are pinned by digest. To move an indexer, change its version
# and checksum together, and the toolset id (and so every index's storage key) changes with it.

ARG SCIP_GO_VERSION=0.2.9
ARG SCIP_GO_SHA256_AMD64=4ec4e45ecdbe6f43055ed555254e049f46f28389ade438db3d59679651fa1292
ARG SCIP_GO_SHA256_ARM64=81a196420b1ee64a8820a59287f4bb9cab1849bc3d4e13c97a3130f75d8540fd
# The release asset is a self-executing jar; scip-plugin.jar, the javac plugin, is inside it.
ARG SCIP_JAVA_VERSION=0.14.1
ARG SCIP_JAVA_SHA256=06be799e2d9914e142ede285bb21c0f077e9ea84b6a835c90893c2fb048eeb53
ARG SCIP_JAVA_PLUGIN_SHA256=5bb0d844f4b96becc25f01d64537832dd13c090c1e231472cfd209c70d988ade
# rust-analyzer publishes no checksums; these are of the release assets as downloaded.
ARG RUST_ANALYZER_VERSION=2026-11-16
ARG RUST_ANALYZER_SHA256_AMD64=4a08727a03094e5114db4438e4bd1d6182cc26eff37d6962115ea1ec1a491ca3
ARG RUST_ANALYZER_SHA256_ARM64=73d8b9b87384b3115a183a8a51db9f7c205ce4c89ea511f3c8c8fea863038a50
ARG SCIP_PYTHON_VERSION=0.6.8
ARG SCIP_TYPESCRIPT_VERSION=0.6.2

FROM golang:1.27.4-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS build
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod ./
COPY *.go ./
# The tests use stub indexers and run with the module proxy turned off.
RUN GOFLAGS=-mod=readonly GOPROXY=off go test ./... \
    && CGO_ENABLED=0 go build -trimpath -o /out/code-intel .

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS fetch
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG TARGETARCH
ARG SCIP_GO_VERSION
ARG SCIP_GO_SHA256_AMD64
ARG SCIP_GO_SHA256_ARM64
ARG SCIP_JAVA_VERSION
ARG SCIP_JAVA_SHA256
ARG SCIP_JAVA_PLUGIN_SHA256
ARG RUST_ANALYZER_VERSION
ARG RUST_ANALYZER_SHA256_AMD64
ARG RUST_ANALYZER_SHA256_ARM64
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /fetch
RUN case "$TARGETARCH" in \
        amd64) go_sum=$SCIP_GO_SHA256_AMD64; ra_sum=$RUST_ANALYZER_SHA256_AMD64; ra_arch=x86_64 ;; \
        arm64) go_sum=$SCIP_GO_SHA256_ARM64; ra_sum=$RUST_ANALYZER_SHA256_ARM64; ra_arch=aarch64 ;; \
        *) echo "unsupported architecture $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl -fsSL --retry 3 -o scip-go.tar.gz \
       "https://github.com/sourcegraph/scip-go/releases/download/v${SCIP_GO_VERSION}/scip-go-linux-${TARGETARCH}.tar.gz" \
    && echo "$go_sum  scip-go.tar.gz" | sha256sum -c - \
    && curl -fsSL --retry 3 -o rust-analyzer.gz \
       "https://github.com/rust-lang/rust-analyzer/releases/download/${RUST_ANALYZER_VERSION}/rust-analyzer-${ra_arch}-unknown-linux-gnu.gz" \
    && echo "$ra_sum  rust-analyzer.gz" | sha256sum -c - \
    && curl -fsSL --retry 3 -o scip-java.jar \
       "https://github.com/sourcegraph/scip-java/releases/download/v${SCIP_JAVA_VERSION}/scip-java-v${SCIP_JAVA_VERSION}" \
    && echo "$SCIP_JAVA_SHA256  scip-java.jar" | sha256sum -c - \
    && mkdir -p /out/bin /out/java \
    && tar -xzf scip-go.tar.gz -C /out/bin scip-go \
    && gunzip -c rust-analyzer.gz > /out/bin/rust-analyzer \
    && chmod 0755 /out/bin/scip-go /out/bin/rust-analyzer \
    && cp scip-java.jar /out/java/scip-java.jar \
    && (unzip -p scip-java.jar scip-plugin.jar > /out/java/scip-plugin.jar || true) \
    && echo "$SCIP_JAVA_PLUGIN_SHA256  /out/java/scip-plugin.jar" | sha256sum -c -

# The Node indexers, installed exactly as package-lock.json pins them, with no install scripts.
FROM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS npm
WORKDIR /opt/code-intel/npm
COPY indexers/package.json indexers/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund --omit=dev

# Cargo alone: rust-analyzer needs it for `cargo metadata`. No rustc is shipped, so nothing in
# the image can compile or run Rust code.
FROM rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS rust
RUN mkdir -p /out && cp "$(rustup which cargo)" /out/cargo

FROM eclipse-temurin:21.0.13.1_2-jdk-noble@sha256:ebc309f37978067412a3c572b0c1ecc9f9ac265ca995013bcbda64d115295600 AS jdk

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
# The toolset step below pipes command output: a failing command must fail the build.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG SCIP_GO_VERSION
ARG SCIP_JAVA_VERSION
ARG RUST_ANALYZER_VERSION
ARG SCIP_PYTHON_VERSION
ARG SCIP_TYPESCRIPT_VERSION
# git fetches code-intel's own clones and reads them for snapshots, pinned to the version the base image's
# bookworm carries (bump it with the base image). Nothing else is installed: in particular no
# Python interpreter, so Pyright cannot run one, and no package manager for any language.
ARG GIT_VERSION=1:2.39.5-0+deb12u3
RUN apt-get update && apt-get install -y --no-install-recommends "git=${GIT_VERSION}" \
    && rm -rf /var/lib/apt/lists/* \
    && ! command -v python3 && ! command -v python && ! command -v pip3
# The fetch container reaches the forge over HTTPS: git's libcurl reads this bundle. Copied from
# the fetch stage rather than installed, so the final stage keeps only the pinned git.
COPY --from=fetch /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=npm /usr/local/bin/node /opt/code-intel/node/bin/node
COPY --from=npm /opt/code-intel/npm /opt/code-intel/npm
COPY --from=fetch /out/bin/ /opt/code-intel/bin/
COPY --from=fetch /out/java/ /opt/code-intel/java/
COPY --from=jdk /opt/java/openjdk /opt/code-intel/jdk
COPY --from=build /usr/local/go /opt/code-intel/go
COPY --from=rust /out/cargo /opt/code-intel/rust/bin/cargo
COPY --from=build /out/code-intel /usr/local/bin/code-intel
# The toolset file names every indexer's version; its hash is part of every index's storage key.
# runtime: what else shapes an index. Bump INDEXING_REVISION when the worker's indexing
# rules change (flags, detection), so indexes made under the old rules are not reused.
ARG INDEXING_REVISION=2
RUN runtime="$(/opt/code-intel/go/bin/go version | cut -d' ' -f3) $(/opt/code-intel/jdk/bin/javac -version 2>&1 | tr ' ' '-')" \
    && runtime="$runtime node-$(/opt/code-intel/node/bin/node --version) $(/opt/code-intel/rust/bin/cargo --version | cut -d' ' -f1-2 | tr ' ' '-')" \
    && runtime="$runtime indexing-$INDEXING_REVISION" \
    && printf '{"runtime":"%s","tools":[{"language":"python","name":"scip-python","version":"%s"},{"language":"typescript","name":"scip-typescript","version":"%s"},{"language":"go","name":"scip-go","version":"%s"},{"language":"java","name":"scip-java","version":"%s"},{"language":"rust","name":"rust-analyzer","version":"%s"}]}\n' \
        "$runtime" "$SCIP_PYTHON_VERSION" "$SCIP_TYPESCRIPT_VERSION" "$SCIP_GO_VERSION" "$SCIP_JAVA_VERSION" "$RUST_ANALYZER_VERSION" \
        > /opt/code-intel/toolset.json \
    && grep -Eq "\"version\": ?\"$SCIP_PYTHON_VERSION\"" /opt/code-intel/npm/node_modules/@sourcegraph/scip-python/package.json \
    && grep -Eq "\"version\": ?\"$SCIP_TYPESCRIPT_VERSION\"" /opt/code-intel/npm/node_modules/@sourcegraph/scip-typescript/package.json
LABEL org.opencontainers.image.title="code-intel"
ENV CODE_INTEL_DATA=/data \
    CODE_INTEL_SCRATCH=/scratch \
    CODE_INTEL_LISTEN=:8080
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/code-intel"]
CMD ["serve"]
