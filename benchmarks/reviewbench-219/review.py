"""Run the pinned Assay reviewer and write one normalized ReviewBench result."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import time
import tempfile
from unittest.mock import patch

root = Path(__file__).resolve().parent
if not (root / "assay-pin.json").exists():
    sys.exit(
        "This run has no assay-pin.json. Resume a historical run with the scripts staged "
        "by its original preparation, or run prepare.sh in a new directory."
    )

from assay_pin import load_pin, verify_package, verify_tree
from review_output import (REVIEWERS, agent_name, check_reviewer, load_reviewer, record_review, review_arguments,
                              review_login, subscription_env)
# A restored source tree can share mtimes with stale bytecode from a different revision.
_bytecode = tempfile.TemporaryDirectory(prefix="assay-imports-")
sys.pycache_prefix = _bytecode.name
sys.dont_write_bytecode = True


pin = load_pin(root / "assay-pin.json")
if pin["tag"] is not None:
    verify_tree((root / "assay-source-repo").read_text().rstrip("\n"), pin)
commit = verify_package(pin)
from cursor_pr import bench, cli, engine
index, tier, repo, *startup = sys.argv[1:]
assert tier in ("regular", "max")
case = json.loads((root / "manifest.json").read_text())[int(index)]
reviewer = load_reviewer(root)
provider, model = reviewer["provider"], reviewer["model"]
agent = agent_name(tier, model)
key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
# Started by the runner of a run, its startup check is the one made; invoked alone, the check is made here.
login = review_login(startup, provider)
if not login:
    sys.exit(f"{REVIEWERS[provider]} subscription login required.")
try:
    check_reviewer(root, reviewer)
except ValueError as error:
    sys.exit(str(error))

# The review runs on the operator's own provider login, not in the per-run login directory
# the engine would otherwise create. Its child receives that narrow environment and runs in
# a disposable checkout.
state = Path(repo).parent / ("state-" + tier)
settings, args = review_arguments(reviewer, tier, state, repo, case)
os.environ.update(settings)
output = io.StringIO()
started = time.monotonic()
with patch.object(sys, "argv", args), patch.object(engine, "login_env", subscription_env), bench.described({"title":case.get("title") or "", "description":case.get("body") or ""}), contextlib.redirect_stdout(output):
    code = cli.main()
report = json.loads(output.getvalue())
report.update(benchmark={"model": model, "provider": REVIEWERS[provider], "authentication": login,
                         "requested_tier": tier, "assay_commit": commit, "assay_tag": pin["tag"], "elapsed_seconds": round(time.monotonic()-started, 2)})
pr = {name: case[name] for name in ("repo", "base", "head")} | {"pr_number": int(case["pr_number"])}
findings = record_review(root / tier, key, report, pr, agent)
status = report.get("state")
if findings is None:
    print(f"{key} {tier}: {status}: {str(report.get('error',''))[:350]}", file=sys.stderr)
    sys.exit(2)
print(f"{key} {tier}: {status}, {findings} findings", flush=True)
