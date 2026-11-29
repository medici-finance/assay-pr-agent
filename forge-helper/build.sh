#!/bin/sh
set -eu
assay=$(cd "${1:?path to the Assay source checkout}" && pwd)
output=${2:?absolute path to output binary, or --test}
cd "$(dirname "$0")"
workspace=$(mktemp -d)
trap 'rm -rf "$workspace"' EXIT
# Build the display-prefix extension against the pinned Assay source without modifying
# the supplied checkout or its local module replacements.
inline_source=tools/desk/internal/deskkit/standaloneinline.go
mkdir -p "$workspace/$(dirname "$inline_source")"
cp "$assay/$inline_source" "$workspace/$inline_source"
(
    # A caller's repository variables can redirect Git even when given -C.
    repo_variables=$(git rev-parse --local-env-vars)
    for variable in $repo_variables; do
        unset "$variable"
    done
    git -C "$workspace" init --quiet
    git -C "$workspace" apply "$PWD/inline-display-prefix.patch"
)
cat > "$workspace/write-overlay.go" <<'GO'
package main

import (
    "encoding/json"
    "log"
    "os"
)

func main() {
    overlay := map[string]map[string]string{"Replace": {
        os.Getenv("ASSAY_INLINE_ORIGINAL"): os.Getenv("ASSAY_INLINE_REPLACEMENT"),
    }}
    if err := json.NewEncoder(os.Stdout).Encode(overlay); err != nil {
        log.Fatal(err)
    }
}
GO
host_os=$(GOWORK=off go env GOHOSTOS)
host_arch=$(GOWORK=off go env GOHOSTARCH)
ASSAY_INLINE_ORIGINAL="$assay/$inline_source" ASSAY_INLINE_REPLACEMENT="$workspace/$inline_source" \
    GOOS="$host_os" GOARCH="$host_arch" CGO_ENABLED=0 GOWORK=off \
    go run "$workspace/write-overlay.go" > "$workspace/overlay.json"
export GOWORK="$workspace/go.work"
go work init . "$assay/tools/desk"
if [ "$output" = --test ]; then
    GOOS="$host_os" GOARCH="$host_arch" CGO_ENABLED=0 go test -tags assay_inline_prefix \
        -overlay "$workspace/overlay.json" . github.com/medici-finance/assay/tools/desk/forgechange
else
    CGO_ENABLED=0 go build -overlay "$workspace/overlay.json" -trimpath -o "$output" .
fi
