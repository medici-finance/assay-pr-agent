#!/bin/sh
# Stage the pinned reviewer, the benchmark and a frozen roster in a new disposable directory.
# --tag selects the Assay revision; --provider codex|claude and --model select the reviewer.
# --provider claude needs --model: the Codex default is not a Claude model.
# What follows `--` is passed to roster.py, for development rosters, the tier and the judges.
set -eu
rig=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$rig" rev-parse --show-toplevel)
target=${1:?supply a new run-directory path}
shift
provider=codex
model=gpt-6.2-sol
model_given=0
tag=
while [ $# -gt 0 ] && [ "$1" != -- ]; do
    case $1 in
        --provider) provider=$2 ;;
        --model) model=$2; model_given=1 ;;
        --tag) tag=$2 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift 2
done
[ "${1:-}" = -- ] && shift
if [ "$provider" = claude ] && [ "$model_given" -eq 0 ]; then
    echo "supply --model with --provider claude" >&2
    exit 2
fi
# A roster that cannot be read is refused before anything is fetched.
previous=
for argument in "$@"; do
    if [ "$previous" = --roster ]; then
        [ -f "$argument" ] || { echo "no roster at $argument" >&2; exit 2; }
    fi
    previous=$argument
done
reviewer=$(python3 - "$rig/../reviewbench-219/review_output.py" "$provider" "$model" <<'INNER_PY'
import json, sys
sys.path.insert(0, sys.argv[1].rsplit("/", 1)[0])
import review_output
try:
    print(json.dumps(review_output.validate_reviewer({"provider": sys.argv[2], "model": sys.argv[3]})))
except ValueError as error:
    sys.exit(error)
INNER_PY
)
# roster.py shares the ReviewBench helpers, which sit beside this rig.
benchmark=$(python3 -c 'import sys; sys.path[:0] = sys.argv[1:3]; import roster; print(roster.MARTIAN_COMMIT)' \
    "$rig" "$rig/../reviewbench-219")
# Remove the newly created target directory if any preparation step fails or is interrupted so
# retrying with the same path succeeds cleanly without ever touching a pre-existing target or
# sibling path. Directory creation runs with HUP/INT/TERM blocked and stamps a per-invocation
# ownership marker inside the new directory, so cleanup can distinguish a directory we created
# from a pre-existing target even if a signal lands right after mkdir. Path resolution preserves
# exact bytes (including any trailing newline, which command substitution would strip from `pwd`).
# We run `uv sync` in the final target path rather than relocating afterwards because editable
# `.pth` files and `.venv/bin/*` shebangs embed the absolute target directory path.
owner_token=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
created=
cleanup_target=
cleanup() {
    rc=$?
    trap '' HUP INT TERM
    trap - EXIT
    if [ -n "$created" ]; then
        rm -rf -- "$created" || true
    elif [ -n "$cleanup_target" ]; then
        python3 - "$cleanup_target" "$owner_token" <<'CLEAN_PY' || true
import os, shutil, sys
target, token = sys.argv[1], sys.argv[2]
stripped = target.rstrip("/")
marker = os.path.join(target, ".assay-prepare-owner")
try:
    if stripped and os.path.islink(stripped):
        sys.exit(0)
    fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        if handle.read() == token.encode("ascii"):
            shutil.rmtree(target)
except OSError:
    pass
CLEAN_PY
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
cleanup_target=$target
python3 - "$target" "$owner_token" <<'MKDIR_PY'
import os, signal, sys
target, token = sys.argv[1], sys.argv[2]
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGINT, signal.SIGTERM})
try:
    os.mkdir(target)
except OSError as error:
    sys.exit(f"mkdir: {target}: {error.strerror or error}")
marker = os.path.join(target, ".assay-prepare-owner")
try:
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(token.encode("ascii"))
except BaseException:
    try:
        os.unlink(marker)
    except OSError:
        pass
    try:
        os.rmdir(target)
    except OSError:
        pass
    raise
MKDIR_PY
work_x=$(python3 - "$target" <<'RESOLVE_PY'
import os, sys
sys.stdout.write(os.path.realpath(sys.argv[1]) + "x")
RESOLVE_PY
)
work=${work_x%x}
created=$work
rm -f -- "$work/.assay-prepare-owner"
cleanup_target=
if [ -n "$tag" ]; then
    commit=$(python3 "$rig/../assay_pin.py" "$repo" HEAD "$work/assay-pin.json" --tag "$tag")
else
    commit=$(python3 "$rig/../assay_pin.py" "$repo" HEAD "$work/assay-pin.json")
fi
printf '%s\n' "$repo" > "$work/assay-source-repo"
printf '%s\n' "$reviewer" > "$work/reviewer.json"
mkdir -- "$work/reviewer"
git --no-replace-objects -C "$repo" archive "$commit" -- src LICENSE README.md pyproject.toml uv.lock > "$work/assay.tar"
tar xf "$work/assay.tar" -C "$work/reviewer"
rm -- "$work/assay.tar"
git init -q "$work/martian"
git -C "$work/martian" fetch --quiet --depth=1 --no-tags https://github.com/withmartian/code-review-benchmark.git "$benchmark"
git -C "$work/martian" checkout -q --detach FETCH_HEAD
[ "$(git -C "$work/martian" rev-parse HEAD)" = "$benchmark" ] || { echo "the benchmark is not at its pinned commit" >&2; exit 1; }
cp "$rig/../assay_pin.py" "$rig/../reviewbench-219/review.py" "$rig/../reviewbench-219/review_output.py" \
   "$rig/../reviewbench-219/procgroup.py" "$rig/../reviewbench-219/quota.py" "$work/"
cp "$rig/roster.py" "$rig/run.py" "$rig/export.py" "$rig/score.py" "$rig/own_judge.py" "$work/"
(cd -- "$work/reviewer" && uv sync --frozen --python 3.12)
(cd -- "$work/martian/offline" && uv sync --frozen --python 3.12)
python3 "$work/roster.py" "$work" "$@"
created=
