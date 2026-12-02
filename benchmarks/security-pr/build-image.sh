#!/bin/sh
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
commit=$(python3 "$rig/../assay_pin.py" "$repo" 6b932215542b38d846b1fccaff5280f8f1fe375b "$ctx/assay-pin.json" "$@")
image=assay-secprbench:6b932215-v2
if python3 -c 'import json,sys; sys.exit(json.load(open(sys.argv[1]))["tag"] is None)' "$ctx/assay-pin.json"; then
    image="assay-secprbench:$commit"
fi
cp "$rig/../assay_pin.py" "$ctx/"
mkdir "$ctx/assay"
git --no-replace-objects -C "$repo" archive "$commit" -- src pyproject.toml LICENSE > "$ctx/source.tar"
tar xf "$ctx/source.tar" -C "$ctx/assay"
rm "$ctx/source.tar"
cp "$rig/adapter.py" "$rig/codex-bench.sh" "$ctx/"
docker build -f "$rig/Dockerfile" --label "org.opencontainers.image.revision=$commit" -t "$image" "$ctx"
