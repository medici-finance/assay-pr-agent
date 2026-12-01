"""Replay both tiers on frozen public PRs. Each PR has a disposable checkout."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from quota import read_quota

root = Path(__file__).resolve().parent
cases = json.loads((root / "manifest.json").read_text())
assert len(cases) == 219
env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "HOME", "CODEX_HOME", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY") if k in os.environ}
env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1",
           PYTHONPATH=str(root / "reviewer/src"), PYTHONNOUSERSITE="1")
login = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, env=env)
if login.returncode or "logged in using chatgpt" not in (login.stdout+login.stderr).lower():
    sys.exit("Codex ChatGPT subscription login required.")
stop = threading.Event()
quota_lock = threading.Lock()
quota_until = 0

def wait_for_subscription():
    global quota_until
    with quota_lock:
        while time.monotonic() >= quota_until and not stop.is_set():
            snapshot = read_quota()
            windows = [snapshot[k] for k in ("primary", "secondary") if snapshot.get(k)]
            if not windows:
                raise RuntimeError("No included subscription usage window was reported")
            limited = [w for w in windows if w["usedPercent"] >= 98]
            if not limited:
                quota_until = time.monotonic() + 45
                return
            reset = max(w["resetsAt"] for w in limited)
            print(f"Waiting for included subscription usage; reset epoch {reset}", flush=True)
            stop.wait(min(300, max(15, reset-time.time()+5)))

def review(index):
    case = cases[index]
    nwo, base, head = (case[k] for k in ("nwo","base","head"))
    assert re.fullmatch(r"[\w.-]+/[\w.-]+", nwo) and all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base,head))
    key = f"{nwo.replace('/', '_')}_{case['pr_number']}-{head[:8]}"
    tiers = [t for t in ("regular","max") if not (root/t/"findings"/(key+".json")).exists()]
    if not tiers or stop.is_set():
        return
    with TemporaryDirectory(prefix=f"rb-{index}-") as tmp:
        repo = Path(tmp)/"repo"
        repo.mkdir()
        def git(*args, check=True):
            return subprocess.run(["git","-c","core.hooksPath=/dev/null","-C",str(repo),*args], env=env, check=check, capture_output=True, timeout=420)
        git("init","-q")
        for url in (f"https://github.com/review-bench/{nwo.replace('/','_')}.git", f"https://github.com/{nwo}.git"):
            git("remote","remove","origin",check=False)
            git("remote","add","origin",url)
            if git("fetch","--filter=blob:none","--no-tags","origin",base,head,check=False).returncode == 0:
                break
        git("merge-base",base,head)
        git("checkout","-q","--detach",head)
        for tier in tiers:
            wait_for_subscription()
            if stop.is_set():
                return
            print(f"[{index + 1}/219] {key} {tier} Codex GPT-6.2 Sol",flush=True)
            run = subprocess.run([sys.executable, str(root/"review.py"),str(index),tier,str(repo)], env=env, cwd=root, timeout=2000)
            if run.returncode:
                stop.set()
                raise RuntimeError(f"case {index}, tier {tier} failed; see receipt")

indices = list(range(1,len(cases))) if sys.argv[1:]==["--remaining"] else ([int(i) for i in sys.argv[1:]] if len(sys.argv)>1 else list(range(len(cases))))
with ThreadPoolExecutor(max_workers=3) as pool:
    futures = {pool.submit(review,i):i for i in indices}
    for f in as_completed(futures):
        try:
            f.result()
        except Exception as e:
            stop.set()
            print(f"Stopped at case {futures[f]}: {e}",file=sys.stderr,flush=True)
            for other in futures:
                other.cancel()
            raise
