"""Subscription-only, tool-free semantic matching in a disposable directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from quota import read_quota

query=sys.stdin.read()
env={k:os.environ[k] for k in ("HOME","CODEX_HOME","LANG","LC_ALL","PATH","TMPDIR","HTTPS_PROXY","NO_PROXY","SSL_CERT_FILE") if k in os.environ}
identity=subprocess.run(["codex","login","status"],env=env,capture_output=True,text=True)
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
    p=subprocess.run(args,input=query,env=env,cwd=tmp,text=True,capture_output=True,timeout=200)
    if p.returncode or not answer.exists():
        sys.exit("Subscription judge did not return an answer")
    events=[json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
    turns=[e for e in events if e.get("type")=="turn.completed"]
    if len(turns)!=1:
        sys.exit("Expected one completed judge turn")
    print(json.dumps({"answer":answer.read_text(),"usage":turns[0].get("usage")}))
