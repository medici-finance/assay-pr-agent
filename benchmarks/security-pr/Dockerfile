FROM python:3.12-slim-bookworm AS assay
COPY assay /build/assay
RUN pip install --no-cache-dir /build/assay
FROM secprbench-harness:0.1.0
USER root
RUN npm install -g @openai/codex@0.172.0 && codex exec --help | grep -q -- '--ignore-rules'
USER reviewer
COPY --from=assay /usr/local /opt/assay-python
ENV LD_LIBRARY_PATH=/opt/assay-python/lib
COPY adapter.py /opt/assay/adapter.py
COPY codex-bench.sh /opt/assay-cli/codex
ENV PATH=/opt/assay-cli:$PATH
