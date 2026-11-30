# Laya classification service: the laya-service binary, ONNX Runtime and the English Laya
# checkpoint exported to ONNX, all baked in at build time. The running container needs no network.
#
# Build from the repository root:  docker build -f laya-service/Dockerfile -t laya-service laya-service
#
# Published for linux/amd64 and linux/arm64. The ONNX export runs on the build host's platform
# (the graph and its weights do not depend on the CPU), so both images carry the same exported
# model and an emulated arm64 build never runs PyTorch under QEMU. ONNX Runtime's library and
# the service binary are built for the target platform.

# Upstream laya source (Apache-2.0): its scripts/export_onnx.py writes the graph laya-go runs.
ARG LAYA_COMMIT=bc8b1011aee51567f0a1c66bee03f1c00e72eb52
# Weights (Apache-2.0): https://huggingface.co/convaiinnovations/laya at this commit, the
# revision laya/revisions.py lists as reviewed. Each file is checked against export/checkpoint.sha256.
ARG LAYA_MODEL_REPO=convaiinnovations/laya
ARG LAYA_MODEL_REVISION=55cf4c4ebb4ebe31b2550e8bdf3bd21b99753851

FROM --platform=$BUILDPLATFORM python:3.12-slim-trixie AS export
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG LAYA_COMMIT
ARG LAYA_MODEL_REPO
ARG LAYA_MODEL_REVISION
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/*
COPY export/requirements.txt export/checkpoint.sha256 /build/
# torch is the +cpu build from the PyTorch index; everything else comes from PyPI. Every wheel is hash-pinned.
RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: \
       --index-url https://pypi.org/simple --extra-index-url https://download.pytorch.org/whl/cpu \
       -r /build/requirements.txt
RUN git init -q /laya \
    && git -C /laya fetch --depth=1 https://github.com/NandhaKishorM/laya.git "$LAYA_COMMIT" \
    && test "$(git -C /laya rev-parse FETCH_HEAD)" = "$LAYA_COMMIT" \
    && git -C /laya checkout --quiet --detach FETCH_HEAD
WORKDIR /checkpoint
RUN awk '{print $2}' /build/checkpoint.sha256 | while read -r f; do \
        mkdir -p "$(dirname "$f")" \
        && curl -fsSL --retry 3 "https://huggingface.co/${LAYA_MODEL_REPO}/resolve/${LAYA_MODEL_REVISION}/${f}" -o "$f"; \
    done \
    && sha256sum -c /build/checkpoint.sha256
# The export loads the checkpoint from disk only, then checks the graph against PyTorch at batch 1-3.
RUN mkdir /onnx \
    && HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONPATH=/laya \
       /venv/bin/python -P /laya/scripts/export_onnx.py --model /checkpoint --output /onnx/laya.onnx \
    && test -s /onnx/laya.onnx.data
# A record of what this build exported, shipped beside the graph.
WORKDIR /onnx
RUN sha256sum laya.onnx laya.onnx.data > SHA256SUMS

# ONNX Runtime's shared library for the target platform, from the onnxruntime wheel that
# requirements.txt pins. Its entry lists the PyPI hash of every platform's wheel, so pip takes
# the target's wheel and refuses any file whose hash is not listed there.
FROM python:3.12-slim-trixie AS ort
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
COPY export/requirements.txt /build/
RUN awk '/^onnxruntime==/ {keep=1; print; next} keep && /^ +--hash=/ {print; next} {keep=0}' \
        /build/requirements.txt > /build/onnxruntime.txt \
    && test "$(grep -c -- '--hash=sha256:' /build/onnxruntime.txt)" -gt 0 \
    && python -m pip install --no-cache-dir --require-hashes --only-binary=:all: --no-deps \
       --index-url https://pypi.org/simple --target /onnxruntime -r /build/onnxruntime.txt \
    && mkdir /ort \
    && cp /onnxruntime/onnxruntime/capi/libonnxruntime.so.* /ort/ \
    && test "$(find /ort -name 'libonnxruntime.so.*' | wc -l)" = 1 \
    && ln -s "$(basename /ort/libonnxruntime.so.*)" /ort/libonnxruntime.so

FROM golang:1.27.4-bookworm AS build
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY *.go ./
COPY calibration/ calibration/
COPY cmd/ cmd/
# The tests use a stub model and run with the module proxy turned off.
RUN GOFLAGS=-mod=readonly GOPROXY=off go test ./... \
    && CGO_ENABLED=1 go build -trimpath -o /out/laya-service . \
    && CGO_ENABLED=0 go build -trimpath -o /out/laya-calibrate ./cmd/laya-calibrate

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:9dac0a79194e45a7da0158a9c6da57b217585af0786db3845d1f0ec1a0dd182f
ARG LAYA_COMMIT
ARG LAYA_MODEL_REPO
ARG LAYA_MODEL_REVISION
LABEL org.opencontainers.image.title="laya-service" \
      org.opencontainers.image.licenses="Apache-2.0" \
      io.laya.model.repo="${LAYA_MODEL_REPO}" \
      io.laya.model.revision="${LAYA_MODEL_REVISION}" \
      io.laya.source.commit="${LAYA_COMMIT}"
COPY --from=ort /ort/ /opt/laya/lib/
COPY --from=export /checkpoint/rl_agent_config.json /opt/laya/checkpoint/
COPY --from=export /checkpoint/tokenizer/ /opt/laya/checkpoint/tokenizer/
COPY --from=export /onnx/ /opt/laya/onnx/
COPY --from=export /laya/LICENSE /usr/share/doc/laya/LICENSE
COPY --from=build /out/laya-service /usr/local/bin/laya-service
# The calibration job (cmd/laya-calibrate) runs from this image too; see README.md.
COPY --from=build /out/laya-calibrate /usr/local/bin/laya-calibrate
ENV LAYA_ONNXRUNTIME_LIBRARY=/opt/laya/lib/libonnxruntime.so \
    LAYA_CHECKPOINT_DIR=/opt/laya/checkpoint \
    LAYA_ONNX_PATH=/opt/laya/onnx/laya.onnx \
    LAYA_MODEL_NAME=${LAYA_MODEL_REPO} \
    LAYA_MODEL_REVISION=${LAYA_MODEL_REVISION} \
    LAYA_LISTEN=:8080
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/laya-service"]
