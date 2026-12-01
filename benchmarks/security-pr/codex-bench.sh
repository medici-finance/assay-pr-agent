#!/bin/sh
# Suppress optional CLI startup traffic, using the upstream SecPRBench controls.
# Assay supplies the model, its normal review prompt and the read-only tool policy.
set -eu
if [ "${1-}" = exec ]; then
    shift
    exec /usr/local/bin/codex exec --disable plugins --disable remote_plugin --disable apps \
        --disable skill_search --disable skill_mcp_dependency_install --disable workspace_dependencies \
        -c analytics.enabled=false -c 'otel.metrics_exporter="none"' \
        -c 'otel.trace_exporter="none"' -c 'otel.exporter="none"' "$@"
fi
exec /usr/local/bin/codex "$@"
