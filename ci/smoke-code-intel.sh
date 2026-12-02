#!/bin/sh
# Smoke test of a built code-intel image (code-intel/Dockerfile) with its real indexers: index a
# small repository with one module in each language, inside the hardened runtime with no
# network, and check that a call site in each language resolves to its definition in another
# file. The fixture also carries a Cargo build script, a .cargo/config.toml rustc wrapper and a
# rust-analyzer.toml build-script command that would leave a marker if anything ran them. With
# no rustc in the image and the wrapper variables cleared, these markers guard against a later
# image or rust-analyzer that would run them; the removal of those files is covered by the Go
# unit tests (TestRustPlanDisablesRepositoryCode).
#
# The fixture is streamed into the container on stdin rather than bind-mounted, so this also
# works with a remote Docker daemon (a publishing runner's Docker-in-Docker service), as the
# test suite in ci/publish-image.sh does. ci/publish-image.sh calls it with SMOKE_PLATFORM and
# SMOKE_PULL=never for each platform it builds.
#
# Usage: ci/smoke-code-intel.sh IMAGE
set -eu
image=${1:?usage: ci/smoke-code-intel.sh IMAGE}
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
mkdir -p "$fixture/py/pkg" "$fixture/web" "$fixture/gomod" "$fixture/java/src/p" "$fixture/rust/src" "$fixture/rust/.cargo"
printf 'def helper(x):\n    return x + 1\n' > "$fixture/py/pkg/util.py"
: > "$fixture/py/pkg/__init__.py"
printf 'from pkg.util import helper\n\n\ndef main():\n    return helper(1)\n' > "$fixture/py/pkg/app.py"
printf 'export function add(a: number, b: number): number {\n  return a + b;\n}\n' > "$fixture/web/util.ts"
printf "import { add } from './util';\nexport const x = add(1, 2);\n" > "$fixture/web/main.ts"
printf 'module example.com/m\n\ngo 1.22\n' > "$fixture/gomod/go.mod"
printf 'package m\n\nfunc Helper() int { return 1 }\n' > "$fixture/gomod/util.go"
printf 'package m\n\nfunc Use() int { return Helper() }\n' > "$fixture/gomod/main.go"
printf 'package p;\n\npublic class Util {\n  public static int helper() { return 1; }\n}\n' > "$fixture/java/src/p/Util.java"
printf 'package p;\n\nclass App {\n  int run() { return Util.helper(); }\n}\n' > "$fixture/java/src/p/App.java"
printf '[package]\nname = "r"\nversion = "0.1.0"\nedition = "2021"\n' > "$fixture/rust/Cargo.toml"
printf 'pub fn helper() -> i32 { 1 }\npub fn use_it() -> i32 { helper() }\n' > "$fixture/rust/src/lib.rs"
printf 'fn main() { std::fs::write("/tmp/ran-build-script", "").unwrap(); }\n' > "$fixture/rust/build.rs"
printf '#!/bin/sh\n: > /tmp/ran-rustc-wrapper\nexec "$@"\n' > "$fixture/rust/wrapper.sh"
chmod +x "$fixture/rust/wrapper.sh"
printf '[build]\nrustc-wrapper = "/tmp/repo/rust/wrapper.sh"\n' > "$fixture/rust/.cargo/config.toml"
# rust-analyzer.toml can name a build-script command; it is removed from the snapshot.
printf '[cargo.buildScripts]\nenable = true\noverrideCommand = ["/bin/sh", "-c", ": > /tmp/ran-ra-config"]\n' > "$fixture/rust/rust-analyzer.toml"

queries='{"kind":"definition","path":"py/pkg/app.py","line":5,"column":12}
{"kind":"definition","path":"web/main.ts","line":2,"column":18}
{"kind":"definition","path":"gomod/main.go","line":3,"column":25}
{"kind":"definition","path":"java/src/p/App.java","line":4,"column":27}
{"kind":"definition","path":"rust/src/lib.rs","line":2,"column":26}
{"kind":"references","path":"py/pkg/util.py","line":1,"column":5}
{"kind":"enclosing","path":"py/pkg/app.py","line":5}'

# COPYFILE_DISABLE: macOS tar would otherwise add ._ files for extended attributes.
out=$(COPYFILE_DISABLE=1 tar -C "$fixture" -cf - . | docker run -i --rm --pull "${SMOKE_PULL:-never}" ${SMOKE_PLATFORM:+--platform "$SMOKE_PLATFORM"} \
    --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --tmpfs /tmp:mode=1777,size=1g,exec --entrypoint sh "$image" -ec '
        mkdir /tmp/repo && tar -xf - -C /tmp/repo && cd /tmp/repo
        export HOME=/tmp GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME=s GIT_AUTHOR_EMAIL=s@e GIT_COMMITTER_NAME=s GIT_COMMITTER_EMAIL=s@e
        git init -q . && git add -A && git commit -qm fixture
        sha=$(git rev-parse HEAD)
        mkdir -p /tmp/data /tmp/scratch
        code-intel index --data /tmp/data --repo fixture --checkout /tmp/repo --sha "$sha" --scratch /tmp/scratch
        printf "%s\n" "$0" | code-intel query --data /tmp/data --repo fixture --sha "$sha"
        for marker in /tmp/ran-build-script /tmp/ran-rustc-wrapper /tmp/ran-ra-config; do
            if [ -e "$marker" ]; then echo "MARKER $marker"; fi
        done' "$queries")
printf '%s\n' "$out"
fail=0
# Each answer is checked on its own, in query order: the status line, the load line, then one
# line per query. The program is single-quoted on purpose: the shell must not expand it. It runs
# in a Python container, as ci/smoke-laya.sh's checker does, so the host needs only Docker.
# SMOKE_CHECKER_IMAGE picks that image (by hand the default is pulled when not local).
checker_image=${SMOKE_CHECKER_IMAGE:-python:3.12-slim-trixie}
# shellcheck disable=SC2016
if ! printf '%s\n' "$out" | docker run -i --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true "$checker_image" python -I -c '
import json, sys
lines = [l for l in sys.stdin.read().splitlines() if l.startswith("{")]
status, answers = json.loads(lines[0]), [json.loads(l)["result"] for l in lines[2:]]
main = "`py.pkg.app`/main()."
want = [("py/pkg/util.py", 1), ("web/util.ts", 1), ("gomod/util.go", 3), ("java/src/p/Util.java", 4), ("rust/src/lib.rs", 1)]
problems = []
if status["state"] != "ready" or any(r["state"] != "ok" for r in status["indexers"]):
    problems.append("an indexer failed: %s" % [(r["language"], r["state"]) for r in status["indexers"]])
if len(answers) != 7:
    problems.append("expected 7 answers, got %d" % len(answers))
else:
    for n, (answer, (path, line)) in enumerate(zip(answers, want), 1):
        got = [(r["path"], r["line"]) for r in answer.get("results") or []]
        if answer["status"] != "ok" or got != [(path, line)]:
            problems.append("query %d: want %s:%d, got %s %s" % (n, path, line, answer["status"], got))
    calls = [r for r in answers[5].get("results") or [] if (r["path"], r["line"]) == ("py/pkg/app.py", 5)]
    if not calls or not (calls[0].get("enclosing") or {}).get("symbol", "").endswith(main):
        problems.append("query 6: the call in main() is missing or has no enclosing main: %s" % answers[5])
    if answers[6]["status"] != "ok" or not answers[6].get("symbol", "").endswith(main) \
            or answers[6]["enclosing"]["range"]["line"] != 4:
        problems.append("query 7: want main() from line 4, got %s" % answers[6])
for p in problems:
    print("smoke-code-intel:", p, file=sys.stderr)
sys.exit(1 if problems else 0)
'; then
    fail=1
fi
if printf '%s\n' "$out" | grep -q '^MARKER'; then
    echo "smoke-code-intel: repository code ran during indexing" >&2
    fail=1
fi
exit $fail
