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
from review_output import agent_name, record_review
# A restored source tree can share mtimes with stale bytecode from a different revision.
_bytecode = tempfile.TemporaryDirectory(prefix="assay-imports-")
sys.pycache_prefix = _bytecode.name
sys.dont_write_bytecode = True


pin = load_pin(root / "assay-pin.json")
if pin["tag"] is not None:
    verify_tree((root / "assay-source-repo").read_text().rstrip("\n"), pin)
commit = verify_package(pin)
from cursor_pr import bench, cli, engine
index, tier, repo = sys.argv[1:]
assert tier in ("regular", "max")
case = json.loads((root / "manifest.json").read_text())[int(index)]
model = "gpt-6.2-sol"
agent = agent_name(tier, model)
key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"

# Use the installed Codex CLI's normal ChatGPT login discovery. Its child
# receives the narrow login-mode environment and runs in an empty working tree.
native_home = Path.home()
native_codex = os.environ.get("CODEX_HOME", str(native_home / ".codex"))
def subscription_env(_provider, _directory):
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY") if k in os.environ}
    return dict(env, HOME=str(native_home), CODEX_HOME=native_codex)

state = Path(repo).parent / ("state-" + tier)
os.environ.update(REVIEW_PROVIDER="codex", REVIEW_AUTH_MODE="login", REVIEW_MODEL=model, REVIEW_STATE_DIR=str(state))
args = ["cursor-review", "--repo", repo, "--base", case["base"], "--head", case["head"],
        "--tier", tier, "--model", model, "--cache-dir", str(state / "cache")]
output = io.StringIO()
started = time.monotonic()
with patch.object(sys, "argv", args), patch.object(engine, "login_env", subscription_env), bench.described({"title":case.get("title") or "", "description":case.get("body") or ""}), contextlib.redirect_stdout(output):
    code = cli.main()
report = json.loads(output.getvalue())
report.update(benchmark={"model": model, "provider": "Codex CLI", "authentication": "ChatGPT subscription",
                         "requested_tier": tier, "assay_commit": commit, "assay_tag": pin["tag"], "elapsed_seconds": round(time.monotonic()-started, 2)})
pr = {name: case[name] for name in ("repo", "base", "head")} | {"pr_number": int(case["pr_number"])}
findings = record_review(root / tier, key, report, pr, agent)
status = report.get("state")
if findings is None:
    print(f"{key} {tier}: {status}: {str(report.get('error',''))[:350]}", file=sys.stderr)
    sys.exit(2)
print(f"{key} {tier}: {status}, {findings} findings", flush=True)
