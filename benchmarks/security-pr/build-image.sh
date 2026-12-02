#!/bin/sh
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
mkdir "$ctx/assay"
git -C "$repo" archive 6b932215542b38d846b1fccaff5280f8f1fe375b -- src pyproject.toml LICENSE > "$ctx/source.tar"
tar xf "$ctx/source.tar" -C "$ctx/assay"
rm "$ctx/source.tar"
cp "$rig/adapter.py" "$rig/codex-bench.sh" "$ctx/"
docker build -f "$rig/Dockerfile" -t assay-secprbench:6b932215-v2 "$ctx"
