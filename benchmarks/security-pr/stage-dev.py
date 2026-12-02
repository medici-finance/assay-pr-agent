"""Populate just the chosen development task archives in a sparse SecPRBench checkout."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess

from rig import RELEASE, freeze

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("checkout", type=Path)
ap.add_argument("split", choices=("smoke", "pilot", "dev"))
ap.add_argument("--prepare-sources", action="store_true", help="Also fetch the assigned repository revisions for live review")
args = ap.parse_args()
root = args.checkout.resolve()
rev = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip()
if rev != RELEASE:
    ap.error("checkout is not the pinned upstream revision")
_, groups = freeze((root / "data/roster.json").read_bytes())
items = [row[arm] for row in groups[args.split] for arm in ("buggy", "benign")]
patterns = "".join("/data/" + item["path"] + "\n" for item in items)
subprocess.run(["git", "-C", root, "sparse-checkout", "add", "--stdin"],
               input=patterns, text=True, check=True)
for item in items:
    if hashlib.sha256((root / "data" / item["path"]).read_bytes()).hexdigest() != item["sha256"]:
        raise ValueError("development assignment failed hash check")
print(f"Verified {len(items)} pinned {args.split} assignments.")

if args.prepare_sources:
    from secprbench.config import load_project

    for row in groups[args.split]:
        project = load_project(row["project"])
        repo = Path(project["clone_dir"])
        if not repo.exists():
            repo.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", repo], check=True)
        for arm in ("buggy", "benign"):
            task = json.loads((root / "data" / row[arm]["path"]).read_bytes())
            revision = task["commit_sha"]
            if not re.fullmatch(r"[a-f0-9]{40}", revision):
                raise ValueError("invalid pinned source revision")
            probe = ["git", "-C", repo, "cat-file", "-e", revision + "^{commit}"]
            if subprocess.run(probe, stderr=subprocess.DEVNULL).returncode:
                subprocess.run(["git", "-C", repo, "fetch", "--depth=1", "--no-tags",
                                "--", project["repo_url"], revision], check=True)
                subprocess.run(probe, check=True)
