"""Subscription-only, tool-free semantic matching in a disposable directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import procgroup
from quota import read_quota

# A stop of the matcher's group reaches this process first: exit through cleanup so the quota
# reader's own group is stopped too.
procgroup.exit_on_signals()

query=sys.stdin.read()
env={k:os.environ[k] for k in ("HOME","CODEX_HOME","LANG","LC_ALL","PATH","TMPDIR","HTTPS_PROXY","NO_PROXY","SSL_CERT_FILE") if k in os.environ}
identity=subprocess.run(["codex","login","status"],env=env,capture_output=True,text=True,timeout=60)
if identity.returncode or "logged in using chatgpt" not in (identity.stdout+identity.stderr).lower():
    sys.exit("Subscription login unavailable")
while True:
    limits=read_quota()
    windows=[limits[k] for k in ("primary","secondary") if limits.get(k)]
    if not windows:
        sys.exit("No included usage window")
    if all(w["usedPercent"] < 98 for w in windows):
        break
    time.sleep(60)
with tempfile.TemporaryDirectory(prefix="reviewbench-judge-") as tmp:
    answer=Path(tmp)/"answer"
    args=["codex","exec","--model","gpt-6.2-sol","--ephemeral","--json","--skip-git-repo-check",
          "--ignore-user-config","--ignore-rules","--sandbox","read-only",
          "--disable","shell_tool","--disable","unified_exec","--disable","multi_agent","--disable","apps",
          "-c",'approval_policy="never"',"-c",'web_search="disabled"',"-c",'model_reasoning_effort="low"',
          "--output-last-message",str(answer),"-"]
    try:
        p = subprocess.run(args, input=query, env=env, cwd=tmp, text=True, capture_output=True, timeout=200)
        stdout, failed = p.stdout, bool(p.returncode)
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"")
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        failed = True
    turns = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "turn.completed":
            turns.append(event)
    failed = failed or len(turns) != 1 or not answer.is_file()
    usage = turns[0].get("usage") if len(turns) == 1 else None
    print(json.dumps({"answer": "" if failed else answer.read_text(), "usage": usage, "failed": failed}))
