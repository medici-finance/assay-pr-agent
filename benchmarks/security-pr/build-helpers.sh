#!/bin/sh
# Build the two upstream Dockerfiles with the pinned Linux binary on a Mac or Linux host.
set -eu
release=$(CDPATH='' cd -- "${1:?supply pinned SecPRBench checkout}" && pwd)
rev=b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7
test "$(git -C "$release" rev-parse HEAD)" = "$rev"
ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
mkdir "$ctx/package"
git -C "$release" archive "$rev" -- pyproject.toml setup.py MANIFEST.in requirements.lock secprbench configs > "$ctx/pkg.tar"
tar xf "$ctx/pkg.tar" -C "$ctx/package"
rm "$ctx/pkg.tar"
case "$(docker version --format '{{.Server.Arch}}')" in
  arm64) arch=arm64 ;;
  amd64) arch=x64 ;;
  *) echo 'Unsupported Docker architecture' >&2; exit 1 ;;
esac
tarball=$(npm pack --silent --pack-destination "$ctx" "@anthropic-ai/claude-code-linux-$arch@2.1.283")
tar -xOf "$ctx/$tarball" package/claude > "$ctx/claude"
rm "$ctx/$tarball"
docker build -t secprbench-harness:0.1.0 -f "$ctx/package/secprbench/sandbox/Dockerfile" "$ctx"
docker build -t secprbench-egress:1 -f "$ctx/package/secprbench/sandbox/Dockerfile.proxy" "$ctx/package/secprbench/sandbox"
