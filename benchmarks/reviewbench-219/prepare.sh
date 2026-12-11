#!/bin/sh
# Stage the original code, judge and public corpus in a new disposable directory.
# --tag and --from-pin select the Assay revision; --provider codex|claude and --model select the
# reviewer. Without them the run reviews with Codex Sol, as the published baselines did.
# --provider claude needs --model: the Codex default is not a Claude model.
# --max-input-tokens N freezes the prompt limit each review of the run runs within. Without it a review
# runs within the limit the pinned package reads from its own settings.
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
target=${1:?supply a new run-directory path}
shift
provider=codex
model=gpt-6.2-sol
model_given=0
limit=
# Whether --max-input-tokens was given: an empty value is one to refuse, not the absence of one.
limit_given=0
# The pin options move to the end of the arguments, in order, for the pin script to parse.
seen=0
count=$#
while [ $seen -lt $count ]; do
    case $1 in
        --provider) provider=$2 ;;
        --model) model=$2; model_given=1 ;;
        --max-input-tokens) limit=$2; limit_given=1 ;;
        --tag|--from-pin) set -- "$@" "$1" "$2" ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift 2
    seen=$((seen + 2))
done
if [ "$provider" = claude ] && [ "$model_given" -eq 0 ]; then
    echo "supply --model with --provider claude" >&2
    exit 2
fi
reviewer=$(python3 - "$rig/review_output.py" "$provider" "$model" <<'INNER_PY'
import json, sys
sys.path.insert(0, sys.argv[1].rsplit("/", 1)[0])
import review_output
try:
    print(json.dumps(review_output.validate_reviewer({"provider": sys.argv[2], "model": sys.argv[3]})))
except ValueError as error:
    sys.exit(error)
INNER_PY
)
# The limit is checked before the run directory is created, as the reviewer is. One given empty, as a
# wrapper passes for a variable that is not set, is refused as any other that is not a number of tokens.
if [ "$limit_given" -eq 1 ]; then
    frozen=$(python3 - "$rig/review_output.py" "$limit" <<'INNER_PY'
import json, sys
sys.path.insert(0, sys.argv[1].rsplit("/", 1)[0])
import review_output
try:
    print(json.dumps(review_output.frozen_limit(sys.argv[2])))
except ValueError as error:
    sys.exit(error)
INNER_PY
)
else
    frozen=
fi
mkdir "$target"
work=$(CDPATH='' cd -- "$target" && pwd)
commit=$(python3 "$rig/../assay_pin.py" "$repo" 14d0db62bfb9a418f8ce411446f2f3b769ff63ac "$work/assay-pin.json" "$@")
printf '%s\n' "$repo" > "$work/assay-source-repo"
printf '%s\n' "$reviewer" > "$work/reviewer.json"
if [ -n "$frozen" ]; then
    printf '%s\n' "$frozen" > "$work/prompt-limit.json"
fi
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
