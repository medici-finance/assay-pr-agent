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
# line per query. The checker runs in the image under test, with the Node it ships for the
# TypeScript and Python indexers, so the smoke test needs no other image and no registry: the
# host needs only Docker, local or remote. The program is single-quoted on purpose: the shell
# must not expand it.
# shellcheck disable=SC2016
if ! printf '%s\n' "$out" | docker run -i --rm --pull "${SMOKE_PULL:-never}" ${SMOKE_PLATFORM:+--platform "$SMOKE_PLATFORM"} \
        --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --entrypoint /opt/code-intel/node/bin/node "$image" -e '
const lines = require("fs").readFileSync(0, "utf8").split("\n").filter((l) => l.startsWith("{"));
const status = JSON.parse(lines[0]);
const answers = lines.slice(2).map((l) => JSON.parse(l).result);
const main = "`py.pkg.app`/main().";
const want = [["py/pkg/util.py", 1], ["web/util.ts", 1], ["gomod/util.go", 3], ["java/src/p/Util.java", 4], ["rust/src/lib.rs", 1]];
const show = JSON.stringify;
const problems = [];
if (status.state !== "ready" || status.indexers.some((r) => r.state !== "ok")) {
  problems.push("an indexer failed: " + show(status.indexers.map((r) => [r.language, r.state])));
}
if (answers.length !== 7) {
  problems.push("expected 7 answers, got " + answers.length);
} else {
  want.forEach(([path, line], i) => {
    const answer = answers[i];
    const got = (answer.results || []).map((r) => [r.path, r.line]);
    if (answer.status !== "ok" || show(got) !== show([[path, line]])) {
      problems.push("query " + (i + 1) + ": want " + path + ":" + line + ", got " + answer.status + " " + show(got));
    }
  });
  const calls = (answers[5].results || []).filter((r) => r.path === "py/pkg/app.py" && r.line === 5);
  if (!calls.length || !((calls[0].enclosing || {}).symbol || "").endsWith(main)) {
    problems.push("query 6: the call in main() is missing or has no enclosing main: " + show(answers[5]));
  }
  const seven = answers[6];
  if (seven.status !== "ok" || !(seven.symbol || "").endsWith(main) || seven.enclosing.range.line !== 4) {
    problems.push("query 7: want main() from line 4, got " + show(seven));
  }
}
for (const p of problems) console.error("smoke-code-intel: " + p);
process.exit(problems.length ? 1 : 0);
'; then
    fail=1
fi
if printf '%s\n' "$out" | grep -q '^MARKER'; then
    echo "smoke-code-intel: repository code ran during indexing" >&2
    fail=1
fi
exit $fail
