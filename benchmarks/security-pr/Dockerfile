FROM python:3.12-slim-bookworm AS assay
COPY assay /build/assay
RUN pip install --no-cache-dir /build/assay
FROM secprbench-harness:0.1.0
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# root, then the base image's reviewer account (uid and gid 1000)
USER 0
RUN npm install -g @openai/codex@0.172.0 && codex exec --help | grep -- '--ignore-rules' >/dev/null
USER 1000:1000
COPY --from=assay /usr/local /opt/assay-python
ENV LD_LIBRARY_PATH=/opt/assay-python/lib
COPY assay_pin.py /opt/assay-python/lib/python3.12/site-packages/assay_pin.py
COPY assay-pin.json /opt/assay/assay-pin.json
COPY adapter.py /opt/assay/adapter.py
COPY codex-bench.sh /opt/assay-cli/codex
ENV PATH=/opt/assay-cli:$PATH
