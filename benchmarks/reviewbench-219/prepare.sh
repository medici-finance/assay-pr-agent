#!/bin/sh
# Stage the original code, judge and public corpus in a new disposable directory.
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
mkdir "${1:?supply a new run-directory path}"
work=$(CDPATH='' cd -- "$1" && pwd)
shift
commit=$(python3 "$rig/../assay_pin.py" "$repo" 14d0db62bfb9a418f8ce411446f2f3b769ff63ac "$work/assay-pin.json" "$@")
printf '%s\n' "$repo" > "$work/assay-source-repo"
mkdir "$work/reviewer"
git --no-replace-objects -C "$repo" archive "$commit" -- src LICENSE README.md pyproject.toml uv.lock > "$work/assay.tar"
tar xf "$work/assay.tar" -C "$work/reviewer"
rm "$work/assay.tar"
git init -q "$work/judge-source"
git -C "$work/judge-source" fetch --quiet --depth=1 --no-tags https://github.com/review-bench/ReviewBench.git 86b8fd643e7bbcf41d1cdddd54cc450a420075d1
git -C "$work/judge-source" checkout -q --detach FETCH_HEAD
cp "$work/judge-source/corpus/manifest.json" "$work/manifest.json"
python3 - "$work/manifest.json" <<'PY'
import hashlib, json, sys
from pathlib import Path
raw = Path(sys.argv[1]).read_bytes()
if hashlib.sha256(raw).hexdigest() != "e74656b8c1c4bbab5ce85f1fcb742a7aaad550a4d7bd46e1f83a0746807bfa02" or len(json.loads(raw)) != 219:
    raise SystemExit("unexpected ReviewBench manifest")
PY
cp "$rig/../assay_pin.py" "$rig/run.py" "$rig/review.py" "$rig/review_output.py" "$rig/quota.py" "$rig/judge_call.py" "$rig/judge.py" "$rig/status.py" "$rig/procgroup.py" "$work/"
cp "$rig/grounded-local.ts" "$work/judge-source/"
(cd "$work/reviewer" && uv sync --frozen --python 3.12)
(cd "$work/judge-source" && npm ci --ignore-scripts --no-fund --no-audit && node --import tsx grounded-local.ts "$work" --check)
