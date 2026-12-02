"""Resolve a local release tag once and verify the Assay package used by a benchmark."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess


def git(repo, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(repo), *args])


def make_pin(repo, default, tag):
    ref = default
    if tag is not None:
        ref = "refs/tags/" + tag
        git(repo, "check-ref-format", ref)
        ref = git(repo, "show-ref", "--verify", "--hash", ref).decode().strip()
    commit = git(repo, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
    tree = git(repo, "ls-tree", "-rz", commit + ":src/cursor_pr")
    blobs = {}
    for entry in tree.split(b"\0"):
        if entry:
            info, name = entry.split(b"\t", 1)
            mode, kind, oid = info.split()
            if mode not in (b"100644", b"100755") or kind != b"blob":
                raise ValueError("unsupported reviewer source entry")
            blobs[name.decode()] = oid.decode()
    if "__init__.py" not in blobs:
        raise ValueError("no Assay package in selected revision")
    return dict(tag=tag, commit=commit, blobs=blobs)


def load_pin(path):
    pin = json.loads(Path(path).read_bytes())
    if not re.fullmatch("[a-f0-9]{40}", pin["commit"]):
        raise ValueError("invalid Assay commit")
    return pin


def verify_tree(repo, pin):
    if dict(pin, tag=None) != make_pin(repo, pin["commit"], None):
        raise ValueError("saved pin differs from its Git tree")


def verify_package(pin):
    spec = importlib.util.find_spec("cursor_pr")
    if spec is None or not spec.origin:
        raise ValueError("Assay package unavailable")
    package = Path(spec.origin).resolve().parent
    actual = {}
    for path in package.rglob("*"):
        relative = path.relative_to(package)
        if "__pycache__" in relative.parts or not path.is_file():
            continue
        data = path.read_bytes()
        actual[relative.as_posix()] = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    if actual != pin["blobs"]:
        raise ValueError(f"installed Assay package at {package} differs from {pin['commit']}")
    return pin["commit"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("default_commit")
    parser.add_argument("output", type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--tag")
    source.add_argument("--from-pin", type=Path)
    args = parser.parse_args()
    if args.from_pin:
        result = load_pin(args.from_pin)
        verify_tree(args.repo, result)
        if result["tag"] is None and result["commit"] != args.default_commit:
            parser.error("unexpected untagged historical commit")
    else:
        result = make_pin(args.repo, args.default_commit, args.tag)
    with args.output.open("x") as stream:
        json.dump(result, stream, sort_keys=True)
        stream.write("\n")
    print(result["commit"])
