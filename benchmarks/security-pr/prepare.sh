#!/bin/sh
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
mkdir "${1:?supply a new run-directory path}"
work=$(CDPATH='' cd -- "$1" && pwd)
shift
commit=$(python3 "$rig/../assay_pin.py" "$repo" 6b932215542b38d846b1fccaff5280f8f1fe375b "$work/assay-pin.json" "$@")
host="$work/secprbench"
mkdir "$work/assay"
git --no-replace-objects -C "$repo" archive "$commit" -- src pyproject.toml LICENSE uv.lock > "$work/assay.tar"
tar xf "$work/assay.tar" -C "$work/assay"
git --no-replace-objects -C "$repo" archive 6b932215542b38d846b1fccaff5280f8f1fe375b -- bench/development tests/fixtures/security_cases.json > "$work/assay.tar"
tar xf "$work/assay.tar" -C "$work/assay"
rm "$work/assay.tar"
git init -q "$host"
git -C "$host" remote add origin https://github.com/secprbench/secprbench.git
git -C "$host" sparse-checkout set --no-cone '/secprbench/' '/configs/' '/pyproject.toml' '/setup.py' '/requirements.lock' '/MANIFEST.in' '/README.md' '/data/roster.json'
git -C "$host" fetch --quiet --filter=blob:none --depth=1 --no-tags origin b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7
git -C "$host" checkout -q --detach FETCH_HEAD
if [ "$(uname -s)" = Darwin ]; then git -C "$host" apply "$rig/docker-desktop-check.patch"; fi
envdir="$work/env"
UV_PROJECT_ENVIRONMENT="$envdir" uv sync --directory "$work/assay" --frozen --python 3.12
uv pip install --python "$envdir/bin/python" "$host"
"$envdir/bin/python" "$rig/rig.py" --roster "$host/data/roster.json" --out "$work/cohorts" --pin "$work/assay-pin.json"
"$envdir/bin/python" "$rig/stage-dev.py" "$host" pilot
"$envdir/bin/python" "$rig/preflight.py" "$host" pilot --out "$work/preflight.json" --pin "$work/assay-pin.json"
